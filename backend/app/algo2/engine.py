"""Algo 2 - quantitative breakout engine (CALL and PUT, mirrored rules).

Reuses the Algo 1 execution core (``AlgoEngine``): order placement, broker
reconcile, protective SL, Telegram notifications, journal, crash recovery and
Master/Child dispatch. Only the *signal* and the *trade management* differ:

Entry (CALL; PUT is the mirror image), every ENABLED condition must pass:
  news freeze off, inside a trade window, PCR outside the chop band,
  net delta rising, net GEX negative, PE OI velocity > spike, CE OI unwinding,
  HSMI > 0, RELIANCE+HDFCBANK+ICICIBANK in sync, no heavyweight divergence,
  futures above VWAP+1.5sd and above the value-area high, basis not in
  discount, India VIX not spiking.
Trigger: spot breaks the last closed 5-minute candle high + buffer.
Contract: ITM strike with |delta| closest to 0.70 (live chain greeks).
Stop: breakout candle low, capped so the loss <= max_stop_loss_pct of balance.
T1: highest-OI call wall (1:2 R:R when the wall is missing/too close):
    book t1_pct of the lots, stop -> cost, rest trails VWAP towards 2R.
    One lot: full exit at T1.
Exits: data SL (CE OI velocity overtakes PE), 20-minute stagnation exit,
time exit, rupee exits, Dhan-parked protective SL.

Algo 2 always trades the INTRADAY product; Algo 1 trades MARGIN. Broker
reconcile filters by product, so the two algos never adopt each other's qty.

v5 (default since config version 5, see score_v5.py): NIFTY only, gates =
trade window + VIX + expiry-day 10:45-11:45 block, 24-feature score >= 17,
first touch per 5-min candle, stop = last closed 15-min candle, target 2R,
max lots with an ITM -> ATM fallback when funds fall short.
v6: no entries on the trading day before expiry; target 1R on expiry day (2R otherwise).
v7 (default since config version 7): same data, gates and trade management as v5/v6, but the score
is the 7 conditions that held up in the 2-year study (score_v5.V7_POS/V7_NEG, VIX inverted), need 5/7.
v8 (default since config version 8): v7 + "ATM IV not falling over 15 min" (score_v5.x_iv_rising), need 6/8.
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import time
import uuid
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

from fastapi import HTTPException

from .. import algo as base, runtime
from ..accounts import ACCOUNT_IDS, AccountId, account_credentials, account_scope
from ..algo import (
    IST, MAX_PRICE_AGE, TERMINAL_ORDERS, AlgoConfig, AlgoEngine, DayLeg, Position,
    _as_float, _as_int, now_ist, session_for,
)
from ..algo_store import AlgoStore, base_dir
from ..config import get_settings
from ..dhan_client import DhanAPIError
from ..feed import feed
from ..instruments import get_index, lot_size_for
from ..market_calendar import next_trading_day
from . import calculations as calc
from . import score_v5 as v5
from .daily_cache import Algo2DailyCache
from .market_data import BANKNIFTY_ID, HEAVYWEIGHT_IDS, INDIA_VIX_ID, VELOCITY_WINDOW, Algo2MarketData
from .microstructure import MicrostructureRecorder
from .news_events import NewsEventFetcher

logger = logging.getLogger("dhan.algo2")

DATA_DIR = os.path.join(os.path.dirname(base_dir()), "algo2")
SIGNAL_LOOP_SECONDS = 1.0
FAST_POLL_SECONDS = 0.1        # between full ticks: wake at once on a trigger cross or a due candle
STATUS_MAX_WAIT_SECONDS = 20   # 5-min report waits for the just-closed candle at most this long

CONDITIONS: List[Tuple[str, str]] = [
    ("news", "No news/event freeze (+/-15 min)"),
    ("time_window", "Inside a trade window"),
    ("pcr_filter", "PCR outside chop band"),
    ("net_delta", "Net delta trending with the trade (5 min)"),
    ("gex_negative", "Net GEX negative (expansion zone)"),
    ("oi_velocity", "Opposite-side OI velocity > spike (5 min)"),
    ("oi_unwinding", "Same-side OI unwinding (5 min)"),
    ("hsmi", "Heavyweight momentum (HSMI) with the trade"),
    ("trio_sync", "RELIANCE + HDFCBANK + ICICIBANK in sync"),
    ("heavyweight_divergence", "No heavyweight divergence"),
    ("vwap_band", "Futures beyond VWAP +/-1.5 sd band"),
    ("market_profile", "Futures beyond value area (VAH/VAL)"),
    ("basis", "Futures basis confirms (no discount divergence)"),
    ("vix", "India VIX stable (< 3% intraday move against)"),
]
GATE_CONDITIONS = frozenset({"news", "time_window", "heavyweight_divergence", "vix"})   # always required (classic)
CONFIG_VERSION = 14  # v2: gate + score entry, OI velocity 10%, VWAP band 1.0 sd
#                      v3: score >= 7, 09:45-15:00, 2R full exit, optional rules off
#                      v4: software-only stop; Dhan mishandled Algo 2 protective SL-M orders
#                      v5: NIFTY-only 24-feature score >= 17, VIX gate, expiry 10:45-11:45 block,
#                          15-min candle SL, first touch only, ITM -> ATM fallback
#                      v6: skip the day before expiry, 1R target on expiry day
#                      v7: lean 7-condition score >= 5 (VIX inverted), paper mode once on upgrade
#                      v8: v7 + ATM IV point, score >= 6/8, paper mode once on upgrade
#                      v9: overlap + first-3 rule + Rs 40k virtual budget, TBS only, ATM 1 lot (2026-11-29)
#                      v10: lots per day from the opening balance (max 3)
#                      v11: no new entries from 14:00; exits unchanged (stop / target / 15:15)
#                      v12: first 3 trades always PAPER; budget books from the opening balance, max 10 lots
#                      v13: first 3 trades REAL (PAPER only if the budget can't fund them), no flip,
#                           decision only after the first 3 trades have closed
#                      v14: v13 with flip back on and no wait (decide at the 4th signal, first 3 may be open)
ENTRY_WINDOW_V11 = ("09:45-14:00", "14:00")   # (trade_windows, entry_cutoff)
V12_FIELDS = {"first3_paper": True, "budget_tiers": True, "max_day_lots": 10}
V13_FIELDS = {"first3_paper": False, "first3_flip": False, "first3_wait_close": True, "allow_overlap": True}
V14_FIELDS = {"first3_flip": True, "first3_wait_close": False}
BOOK_TIERS = (50000.0, 40000.0, 30000.0, 20000.0, 10000.0)   # budget_tiers: book sizes, biggest first
BOOK_BUFFER = 2000.0                                          # a book needs its size + this much balance


def balance_books(balance: float, max_books: int) -> List[float]:
    """Opening balance -> budget books: each full Rs52k is a Rs50k book, the rest the biggest tier it covers
    with Rs2k spare (42k+ -> 40k ... 12k+ -> 10k). 61k -> [50k]; 1L -> [50k, 40k]; 1.56L -> 3 x 50k."""
    books: List[float] = []
    rest = float(balance)
    while rest >= BOOK_TIERS[0] + BOOK_BUFFER and len(books) < max_books:
        books.append(BOOK_TIERS[0])
        rest -= BOOK_TIERS[0] + BOOK_BUFFER
    tier = next((t for t in BOOK_TIERS[1:] if rest >= t + BOOK_BUFFER), None)
    if tier is not None and len(books) < max_books:
        books.append(tier)
    return books
#                      v10: lots per day from the opening balance, 1 per Rs 40k, max 3 (2026-11-29)
SCORE_MODELS = ("classic", "v5", "v7", "v8")
FEATURE_MODELS = ("v5", "v7", "v8")   # models built on score_v5 features, gates and the 15-min candle stop
DAILY_RESET_START, DAILY_RESET_END = 9 * 60, 9 * 60 + 15   # 09:00-09:15 IST: restore the saved default
ARM_RETRY_SECONDS, ARM_RETRY_LAST = 60, 9 * 60 + 14           # failed 09:00 arm: retry each minute to 09:14
EOD_START, EOD_END = 15 * 60 + 35, 16 * 60 + 30               # daily Algo 2 P/L summary on Telegram
MAX_SLOTS = 10        # open positions per account when allow_overlap is on (one engine per position)
FIRST3_TRADES = 3     # trades that are always taken and decide the rest of the day (first3_rule)
OPPOSITE = {"CALL": "PUT", "PUT": "CALL"}


def est_charges(entry: float, exit_: float, qty: int) -> float:
    """Round-trip option charges (brokerage 2x20, exchange, GST, STT on sell, stamp, SEBI), as backtested."""
    buy, sell = entry * qty, exit_ * qty
    brokerage, txn = 40.0, (buy + sell) * 0.0003503
    return brokerage + txn + 0.18 * (brokerage + txn) + sell * 0.001 + buy * 0.00003 + (buy + sell) * 0.000001


def model_conditions(model: str) -> List[Tuple[str, str]]:
    if model in FEATURE_MODELS:
        return [(k, v5.LABELS[k]) for k in v5.GATES] + [(k, v5.model_label(k, model))
                                                        for k in v5.model_features(model)]
    return CONDITIONS


def model_gates(model: str) -> frozenset:
    return frozenset(v5.GATES) if model in FEATURE_MODELS else GATE_CONDITIONS
TRIO = ("RELIANCE", "HDFCBANK", "ICICIBANK")
SL_REASONS = {"STOP", "DATA_SL", "PROTECTIVE_SL", "PROTECTIVE_LEVEL", "LOSS_RS"}
GROUP_PHASES = ("scanning", "waiting_window", "news_freeze", "trades_done", "sl_stop", "market_closed")
PRIORITY_EXIT_SECONDS = 6.0     # max wait for Algo 1's SELL fill before giving up the Algo 2 entry
PRIORITY_POLL_SECONDS = 0.1
PRIORITY_EVENT_WAIT = 0.25      # order-stream alert normally wakes the fill check well before this
PRIORITY_ENTRY_TRIES = 5        # broker funds can lag the SELL fill by a few hundred ms
_BACKGROUND: set = set()


def _default_conditions() -> Dict[str, bool]:
    return {key: True for key, _ in CONDITIONS}


@dataclass
class Algo2Config(AlgoConfig):
    target_only: bool = False
    indices: List[str] = field(default_factory=lambda: ["NIFTY"])
    product_type: str = "INTRADAY"
    max_affordable: bool = True
    entry_cutoff: str = "14:00"
    exit_time: str = "15:15"
    max_trades: int = 2
    trade_limit: bool = False         # False = no daily trade cap (max_trades ignored)
    protective_sl: bool = False
    protective_sl_mult: float = 2.0
    conditions: Dict[str, bool] = field(default_factory=_default_conditions)
    trade_windows: str = "09:45-14:00"
    entry_buffer: Dict[str, float] = field(default_factory=lambda: {"NIFTY": 0.5, "SENSEX": 1.5})
    max_stop_loss_pct: float = 0.75
    capital_sl_cap: bool = False      # operator choice: SL = breakout candle low/high only
    stop_after_sl: bool = False       # True: no more entries today once a trade exits on a stop
    stop_after_loss: bool = False     # True: no more entries today once any trade closes at a loss
    priority_over_algo1: bool = True  # LIVE: exit Algo 1's position when its margin blocks an Algo 2 entry
    status_report_minutes: int = 5
    max_hold_minutes: int = 0         # 0 = off; else exit if T1 not reached within this many minutes
    oi_velocity_spike: float = 10.0
    min_score: int = 6                # entry needs every gate + at least this many score conditions
    score_model: str = "v8"           # "v8" = v7 + ATM IV point (Greek study); "v7" = lean 7; "v5" = 24; "classic"
    sl_candle_minutes: int = 15       # stop = low/high of the last closed N-min candle (aligned 09:15)
    expiry_block: str = "10:45-11:45"  # v5 gate: no entries in these windows on expiry day ("" = off)
    skip_expiry_eve: bool = True      # v6 gate: no entries on the trading day before expiry
    tbs_gate: bool = False            # gate: futures totalBuyQty vs totalSellQty must agree with the side
    depth200_gate: bool = False       # gate: all 200 futures bid/ask levels must agree with the side
    target_r: float = 2.0             # target = target_r x stop distance
    expiry_target_r: float = 1.0      # target on expiry day
    first_touch_only: bool = True     # evaluate each 5-min candle breakout once per side (as backtested)
    allow_overlap: bool = False       # True: a new signal may enter while earlier trades are still open
    first3_rule: bool = False         # first 3 trades decide the day: same side + avg>=0 only that side, avg<0 flip
    first3_paper: bool = False        # LIVE: the first 3 trades are always PAPER (decision only, no money)
    first3_flip: bool = True          # same side + avg<0: True = flip every signal, False = trade signals as they come
    first3_wait_close: bool = False   # True: decide (and take trade 4+) only after the first 3 trades have closed
    # With max_day_lots: lots/budget from balance_books() (52k -> 50k book ...) instead of balance // virtual_capital
    budget_tiers: bool = False
    virtual_capital: float = 0.0      # >0: after the first 3 trades, entry needs this + today's net - open premium
    fixed_lots: int = 0               # >0: always exactly this many lots (real balance must cover 100% of premium)
    # >0 (with virtual_capital): lots per trade for the whole day = Dhan balance at the open // virtual_capital,
    # at least 1 and at most this; the budget becomes lots x virtual_capital. Overrides fixed_lots.
    max_day_lots: int = 0
    atm_fallback: bool = True         # ITM unaffordable / funds-rejected -> buy the ATM strike at once
    strike_mode: str = "itm"          # "itm" = strike nearest target_delta; "atm" = strike nearest spot
    config_version: int = 3
    data_sl: bool = False
    data_sl_gap_pct: float = 10.0
    oi_wall_target: bool = False      # False: target = target_r; True: highest-OI wall if >= target_r away
    event_window_minutes: int = 15
    target_delta: float = 0.70
    partial_booking: bool = False
    t1_pct: float = 70.0
    pcr_chop_low: float = 0.85
    pcr_chop_high: float = 1.10
    vix_spike_pct: float = 3.0
    oi_strikes: int = 5
    vwap_band_sd: float = 1.0
    profile_bin: Dict[str, float] = field(default_factory=lambda: {"NIFTY": 5.0, "SENSEX": 10.0})
    nifty_weights: Dict[str, float] = field(default_factory=lambda: {
        "RELIANCE": 0.101, "HDFCBANK": 0.062, "BHARTIARTL": 0.060,
        "SBIN": 0.050, "ICICIBANK": 0.048, "TCS": 0.047})
    sensex_weights: Dict[str, float] = field(default_factory=lambda: {
        "RELIANCE": 0.111, "BHARTIARTL": 0.081, "HDFCBANK": 0.075,
        "ICICIBANK": 0.070, "SBIN": 0.058})


@dataclass
class Algo2Position(Position):
    t1_spot: float = 0.0
    t1_done: bool = False
    t1_pending: bool = False
    t1_qty: int = 0
    t1_premium: Optional[float] = None
    t1_order_id: Optional[str] = None
    t1_correlation_id: Optional[str] = None
    t1_time: str = ""
    next_t1_try_at: float = 0.0


def parse_windows(text: str) -> List[Tuple[int, int]]:
    out: List[Tuple[int, int]] = []
    for part in (text or "").split(","):
        part = part.strip()
        if not part:
            continue
        try:
            a, b = part.split("-")
            start = datetime.strptime(a.strip(), "%H:%M")
            end = datetime.strptime(b.strip(), "%H:%M")
        except ValueError as exc:
            raise ValueError(f"Bad trade window '{part}' (use HH:MM-HH:MM)") from exc
        s, e = start.hour * 60 + start.minute, end.hour * 60 + end.minute
        if e <= s:
            raise ValueError(f"Trade window '{part}' ends before it starts")
        out.append((s, e))
    return out


class Algo2Store(AlgoStore):
    """Algo 2 journals are research data: kept forever (Algo 1 keeps 7 days)."""

    def prune_journals(self, keep_days: int = 0) -> int:
        return 0


class Algo2Engine(AlgoEngine):
    ALGO_LABEL = "Algo 2"
    ORDER_TAG = "AL2"
    POSITION_CLS = Algo2Position
    # The touch already passed the score at the trigger; a tick back inside must not cancel it (backtest).
    RECHECK_BREAKOUT_ON_ENTRY = False

    def __init__(self, group: "Algo2Group", account_id: AccountId, slot: int = 0) -> None:
        self._group_ref = group
        self.slot = slot
        if slot:
            self.ALGO_LABEL = f"Algo 2 #{slot + 1}"
        self._store_ref = Algo2Store(group.dir if account_id == "master" else os.path.join(group.dir, account_id),
                                     state_file="state.json" if slot == 0 else f"state-slot{slot}.json")
        super().__init__(account_id)
        self.cfg = Algo2Config()
        self._paper_entry = False   # True only while placing a first-3 PAPER trade in LIVE mode

    # ------------------------------------------------------------ hooks
    def _is_dry(self) -> bool:
        return self._group_ref.dry_run or self._paper_entry

    def _siblings(self) -> List["Algo2Engine"]:
        slots = getattr(self._group_ref, "slots", None) or {}
        return [e for e in slots.get(self.account_id, [self]) if e is not self]

    def _managed_elsewhere(self, security_id: str) -> bool:
        return any(e._position is not None and str(e._position.security_id) == str(security_id)
                   for e in self._siblings())

    def _today_pnl(self) -> Tuple[float, int]:
        """Real (money) P&L over all slots; first-3 PAPER trades taken in LIVE mode are excluded."""
        total, count = 0.0, 0
        for e in [self, *self._siblings()]:
            for t in e._today_trades:
                if str(t.get("date") or e._day) == str(e._day) and not self._group_ref.is_paper_trade(t):
                    total, count = total + float(t.get("premiumPnl") or 0), count + 1
        return total, count

    def _log(self, msg: str, level: str = "info", notification: str = "algo_update", **extra: Any) -> None:
        extra.setdefault("ts", time.time())
        if self.slot and "slot" not in extra:
            extra["slot"] = self.slot + 1
        super()._log(msg, level, notification, **extra)

    async def _size_position(self, leg: DayLeg, balance: Optional[float] = None) -> Dict[str, Any]:
        lots = self._group_ref.trade_lots(self.account_id)
        if lots <= 0:
            return await super()._size_position(leg, balance)
        lot = lot_size_for(leg.index_key)
        premium = leg.option_ltp or 0.0
        balance = await self._balance() if balance is None else balance
        need = premium * lot * lots
        ok = premium > 0 and balance >= need
        source = "today's lots" if self.cfg.max_day_lots > 0 and self.cfg.virtual_capital > 0 else "fixed"
        return {
            "lots": lots if ok else 0, "quantity": lots * lot if ok else 0, "lotSize": lot,
            "premiumPerLot": round(premium * lot, 2), "riskPerLot": round(premium * lot, 2),
            "balance": round(balance, 2), "riskLots": lots, "cashLots": lots,
            "reason": (f"{source} {lots} lot(s): premium Rs{need:,.0f}, broker balance Rs{balance:,.0f}" if ok else
                       f"insufficient balance: Rs{balance:,.0f} available, {lots} lot(s) of premium "
                       f"cost Rs{need:,.0f}"),
        }

    @property
    def _store(self):
        return self._store_ref

    @property
    def _group(self):
        return self._group_ref

    async def _maybe_compute_or(self, force: bool = False) -> None:
        return None

    def _maybe_open_next_trade(self, today: str, minute: int) -> None:
        return None

    async def _look_for_entry(self) -> None:
        return None   # entries come only from Algo2Group's signal loop

    async def _tick_supervisor_locked(self) -> None:
        await super()._tick_supervisor_locked()
        if self._position is None and self.enabled and self.phase in {
                "watching", "building_or", "day_done", *GROUP_PHASES}:
            self.phase = self._group_ref.flat_phase()

    def _phase_label(self) -> str:
        return {
            "scanning": "Scanning - every enabled condition is checked each second",
            "waiting_window": "Outside the trade windows - waiting",
            "news_freeze": "News/event freeze active - no entries",
            "trades_done": "Max trades for today done",
            "sl_stop": "Stop-loss / losing trade today - no more entries today",
            "market_closed": "Market closed",
            "in_trade": "In a trade - managing stop, target and enabled exit rules",
        }.get(self.phase) or super()._phase_label()

    def _next_actions(self) -> List[str]:
        p = self._position
        if p is None or p.execution_state in {"entry_pending", "exit_pending"}:
            if p is None and self.enabled:
                return self._group_ref.snapshot_lines()
            return super()._next_actions()
        sign = "above" if p.option_type == "CALL" else "below"
        out = [f"Software spot stop {p.stop_spot:,.1f} | "
               f"{'T2' if p.t1_done else 'T1'} {p.target_spot:,.1f} ({sign} entry)."]
        if not p.t1_done:
            if self.cfg.max_hold_minutes > 0:
                left = self.cfg.max_hold_minutes * 60 - (time.time() - (p.entry_confirmed_ts or p.entry_ts))
                out.append(f"{self.cfg.max_hold_minutes}-minute rule: exit if T1 not hit in "
                           f"{max(0, left) / 60:.1f} min.")
        else:
            out.append(f"T1 booked {p.t1_qty} @ {p.t1_premium}; stop at cost/VWAP trail.")
        out.append(f"Forced square-off at {self._sess_val('exit_time')}.")
        return out

    async def arm(self) -> Dict[str, Any]:
        algo1 = base.engines.items.get(self.account_id)
        if algo1 is not None and algo1.cfg.product_type == "INTRADAY":
            msg = ("ARM REFUSED: Algo 1 is also set to INTRADAY on this account. Algo 2 trades INTRADAY and "
                   "Algo 1 must stay on MARGIN so broker positions of the two algos never mix.")
            self._log(msg, level="error")
            return {**self.status(), "armed": False, "armError": {"reason": msg}}
        return await super().arm()

    # ----------------------------------------------------------- config
    def _restore(self) -> None:
        saved = (self._store.load_state() or {}).get("config") or {}
        super()._restore()
        version = int(saved.get("config_version") or 1) if saved else CONFIG_VERSION
        if version < 2:
            # One-time move to the gate + score rules; later operator edits are kept.
            self.cfg.oi_velocity_spike, self.cfg.vwap_band_sd = 10.0, 1.0
            self.cfg.conditions = {**_default_conditions(), **(self.cfg.conditions or {}),
                                   **{k: True for k in GATE_CONDITIONS}}
        if version < 3:
            # One-time move to the 2R rules backtested on 2026-11-11.
            self.cfg.min_score, self.cfg.trade_windows = 7, "09:45-15:00"
            self.cfg.entry_cutoff, self.cfg.exit_time = "15:00", "15:15"
            self.cfg.data_sl = self.cfg.stop_after_sl = self.cfg.trade_limit = False
            self.cfg.oi_wall_target = self.cfg.partial_booking = False
            self.cfg.max_hold_minutes = 0
            self.cfg.config_version = CONFIG_VERSION
            self._persist()
        if version < 4 or self.cfg.protective_sl:
            self.cfg.protective_sl = False
            self.cfg.config_version = CONFIG_VERSION
            self._persist()
        if version < 5:
            # One-time move to the v5 rules chosen on 2026-11-16 (6-month backtest, live by owner request).
            self.cfg.indices, self.cfg.score_model, self.cfg.min_score = ["NIFTY"], "v5", 17
            self.cfg.sl_candle_minutes, self.cfg.expiry_block = 15, "10:45-11:45"
            self.cfg.first_touch_only = self.cfg.atm_fallback = self.cfg.max_affordable = True
            self.cfg.trade_windows, self.cfg.entry_cutoff, self.cfg.exit_time = "09:45-15:00", "15:00", "15:15"
            self.cfg.oi_wall_target = self.cfg.partial_booking = self.cfg.capital_sl_cap = False
            self.cfg.stop_after_sl = self.cfg.trade_limit = self.cfg.data_sl = False
            self.cfg.max_hold_minutes = 0
            self.cfg.conditions = {**(self.cfg.conditions or {}), **{k: True for k in v5.FEATURES}}
            self.cfg.config_version = CONFIG_VERSION
            self._persist()
        if version < 6:
            # One-time move to the plan chosen on 2026-11-16 (6-month backtest, owner approved).
            self.cfg.skip_expiry_eve, self.cfg.target_r, self.cfg.expiry_target_r = True, 2.0, 1.0
            self.cfg.config_version = CONFIG_VERSION
            self._persist()
        if version < 7:
            # One-time move to the lean score chosen on 2026-11-22 (2-year study, owner approved).
            self.cfg.score_model, self.cfg.min_score = "v7", 5
            self.cfg.conditions = {**(self.cfg.conditions or {}), **{k: True for k in v5.model_features("v7")}}
            self.cfg.config_version = CONFIG_VERSION
            self._persist()
        if version < 8:
            # One-time move to v7 + the ATM IV point chosen on 2026-11-23 (2-year Greek study, owner request).
            self.cfg.score_model, self.cfg.min_score = "v8", 6
            self.cfg.conditions = {**(self.cfg.conditions or {}), **{k: True for k in v5.model_features("v8")}}
            self.cfg.config_version = CONFIG_VERSION
            self._persist()
        if version < 9 and self.slot == 0:
            # One-time move to the overlap + first-3 + Rs 40k plan chosen on 2026-11-29 (owner request, LIVE).
            self.cfg.allow_overlap = self.cfg.first3_rule = True
            self.cfg.virtual_capital, self.cfg.fixed_lots, self.cfg.strike_mode = 40000.0, 1, "atm"
            self.cfg.tbs_gate, self.cfg.depth200_gate, self.cfg.max_hold_minutes = True, False, 0
            self.cfg.trade_limit = self.cfg.stop_after_sl = self.cfg.stop_after_loss = False
            self.cfg.max_affordable = False
            self.cfg.config_version = CONFIG_VERSION
            self._persist()
        if version < 10 and self.slot == 0:
            # One-time: lots per day from the opening balance, 1 lot per Rs 40k, max 3 (owner request 2026-11-29).
            self.cfg.max_day_lots = 3
            self.cfg.config_version = CONFIG_VERSION
            self._persist()
        if version < 11 and self.slot == 0:
            # One-time: no new entries from 14:00 (owner request 2026-12-04, 12-day backtest); exits unchanged.
            self.cfg.trade_windows, self.cfg.entry_cutoff = ENTRY_WINDOW_V11
            self.cfg.config_version = CONFIG_VERSION
            self._persist()
        if version < 12 and self.slot == 0:
            # One-time: first 3 PAPER + budget books, max 10 lots (owner request 2026-12-08, live-log backtest).
            for k, v in V12_FIELDS.items():
                setattr(self.cfg, k, v)
            self.cfg.config_version = CONFIG_VERSION
            self._persist()
        if version < 13 and self.slot == 0:
            # One-time: first 3 REAL, no flip, decide after the first 3 close (owner request 2026-12-13).
            for k, v in V13_FIELDS.items():
                setattr(self.cfg, k, v)
            self.cfg.config_version = CONFIG_VERSION
            self._persist()
        if version < 14 and self.slot == 0:
            # One-time: flip back on, decide at the 4th signal without waiting (owner request 2026-12-13).
            for k, v in V14_FIELDS.items():
                setattr(self.cfg, k, v)
            self.cfg.config_version = CONFIG_VERSION
            self._persist()

    def set_config(self, patch: Dict[str, Any]) -> Dict[str, Any]:
        patch = dict(patch or {})
        patch["product_type"] = "INTRADAY"
        patch["target_only"] = False
        # Until Dhan's SL-M handling is verified, Algo 2 exits only via its software spot stop.
        patch["protective_sl"] = False
        patch["config_version"] = CONFIG_VERSION
        if isinstance(patch.get("conditions"), dict):
            model = patch.get("score_model") or self.cfg.score_model
            patch["conditions"] = {**patch["conditions"], **{k: True for k in model_gates(model)}}
        merged = {**asdict(self.cfg), **{k: v for k, v in patch.items() if v is not None}}
        validate_algo2_config(merged)
        return super().set_config(patch)

    # --------------------------------------------------------- contract
    async def _prepare_contract(self, leg: DayLeg, direction: Optional[str] = None,
                                exclude: Optional[set] = None) -> None:
        """ITM contract whose |delta| is closest to target_delta (CALL below spot, PUT above).

        ``exclude``: security ids already held by an open Algo 2 position; the next-nearest strike is used
        instead, so every open position owns a distinct contract (broker reconcile is per contract)."""
        inst = get_index(leg.index_key)
        snap = base.chain_engine.snapshot(leg.index_key)
        if not snap or not snap.get("rows"):
            try:
                await base.chain_engine.warm(leg.index_key)
            except Exception:  # noqa: BLE001
                pass
            snap = base.chain_engine.snapshot(leg.index_key)
        if not snap or not snap.get("rows") or inst is None:
            leg.note = "option chain not ready"
            return
        spot = leg.spot or float(snap.get("underlyingLtp") or 0)
        if not spot:
            leg.note = "no spot"
            return
        leg.expiry = snap.get("expiry")
        sides = (direction,) if direction in ("CALL", "PUT") else ("CALL", "PUT")
        atm = self.cfg.strike_mode == "atm"
        for side in sides:
            node_key = "ce" if side == "CALL" else "pe"
            rows = [r for r in snap["rows"]
                    if not exclude or _as_int((r.get(node_key) or {}).get("securityId")) not in exclude]
            if atm:
                priced = [r for r in rows if _as_int((r.get(node_key) or {}).get("securityId"))]
                row = min(priced, key=lambda r: abs(float(r["strike"]) - spot)) if priced else None
            else:
                row = calc.pick_delta_strike(rows, spot, side, self.cfg.target_delta)
            if row is None:
                leg.note = (f"no ATM {side} strike" if atm
                            else f"no ITM {side} strike with delta near {self.cfg.target_delta}")
                continue
            node = row["ce" if side == "CALL" else "pe"] or {}
            sec = _as_int(node.get("securityId"))
            if not sec:
                continue
            feed.subscribe(sec, inst.derivative_segment)
            if direction is None:
                continue
            leg.strike = float(row["strike"])
            leg.security_id = sec
            leg.option_ltp = _as_float(node.get("ltp"))
            leg.prepared_side = side
            delta = abs(_as_float((node.get("greeks") or {}).get("delta")) or 0)
            self._log(f"{leg.index_key} contract ready: {int(leg.strike)} {'CE' if side == 'CALL' else 'PE'} "
                      f"({'ATM' if atm else 'ITM'}, delta {delta:.2f}) premium ~{leg.option_ltp}",
                      level="info", notification="journal", index=leg.index_key, side=side, strike=leg.strike)
            return

    # ----------------------------------------------------------- levels
    def _levels(self, leg: DayLeg, direction: str, spot: float, rng: float,
                sizing: Dict[str, Any]) -> tuple:
        sign = 1 if direction == "CALL" else -1
        ctx = self._group_ref.signal_ctx.get(leg.index_key) or {}
        candle_stop = ctx.get("candleLow") if direction == "CALL" else ctx.get("candleHigh")
        if ctx.get("flipDist") and ctx.get("buySide") == direction:
            # first-3 flip: the signal's stop distance, mirrored onto the bought side (as backtested)
            candle_stop = spot - sign * float(ctx["flipDist"])
        if not candle_stop or sign * (spot - candle_stop) <= 0:
            candle_stop = spot - sign * rng
        dist = abs(spot - candle_stop)
        delta = self._delta_for(leg, direction) or self.cfg.target_delta
        qty, balance = int(sizing.get("quantity") or 0), float(sizing.get("balance") or 0)
        if self.cfg.capital_sl_cap and qty > 0 and balance > 0 and delta > 0:
            cap = balance * self.cfg.max_stop_loss_pct / 100.0 / (delta * qty)
            if cap < dist:
                self._log(f"{leg.index_key}: candle stop {dist:,.1f} pts capped to {cap:,.1f} pts "
                          f"({self.cfg.max_stop_loss_pct}% of Rs{balance:,.0f} at delta {delta:.2f} x{qty})",
                          index=leg.index_key)
                dist = cap
        dist = max(dist, 0.05)
        r = self._group_ref.target_r_for(leg.index_key, now_ist())
        wall = ctx.get("wall") if self.cfg.oi_wall_target else None
        t1 = wall if wall and sign * (wall - spot) >= r * dist else spot + sign * r * dist
        return round(t1, 2), round(spot - sign * dist, 2)

    async def _enter(self, leg: DayLeg, direction: str) -> None:
        await super()._enter(leg, direction)
        pos = self._position
        if isinstance(pos, Algo2Position) and not pos.t1_spot:
            pos.t1_spot = pos.target_spot
            self._persist()

    # ------------------------------------------------------ ITM -> ATM fallback
    @staticmethod
    def funds_problem(leg: DayLeg) -> Optional[str]:
        """Why the ITM entry failed for money (sizing or broker funds rejection), else None."""
        note, error = leg.note or "", leg.error or ""
        if leg.status == "skipped" and "insufficient balance" in note:
            return note
        if leg.status in ("watching", "error") and base._FUNDS_REJECT.search(f"{error} {note}"):
            return error or note
        return None

    async def _prepare_atm_contract(self, leg: DayLeg, direction: str) -> bool:
        """Switch ``leg`` to the strike nearest to spot (same side) and wait briefly for its premium."""
        inst = get_index(leg.index_key)
        snap = base.chain_engine.snapshot(leg.index_key) or {}
        rows = [r for r in snap.get("rows") or [] if _as_int((r.get("ce" if direction == "CALL" else "pe")
                                                               or {}).get("securityId"))]
        spot = self._group_ref.data.spot(leg.index_key) or leg.spot or float(snap.get("underlyingLtp") or 0)
        if inst is None or not rows or not spot:
            leg.note = "ATM fallback: option chain/spot not ready"
            return False
        row = min(rows, key=lambda r: abs(float(r["strike"]) - spot))
        if leg.strike is not None and abs(float(row["strike"]) - float(leg.strike)) < 1e-6:
            leg.note = "ATM fallback: ATM strike is the same contract"
            return False
        node = row["ce" if direction == "CALL" else "pe"]
        sec = _as_int(node.get("securityId"))
        segment = self._segment_for(leg.index_key)
        feed.subscribe(sec, inst.derivative_segment)
        leg.strike, leg.security_id, leg.prepared_side = float(row["strike"]), sec, direction
        leg.option_ltp = _as_float(node.get("ltp"))
        for _ in range(30):
            age = feed.age(sec, segment)
            if feed.price(sec, segment) is not None and age is not None and age <= MAX_PRICE_AGE:
                return True
            await asyncio.sleep(0.1)
        return True   # _enter reports the stale premium itself

    async def enter_atm(self, leg: DayLeg, direction: str, reason: str) -> bool:
        """ITM could not be bought for lack of funds: buy max lots of the ATM strike right away."""
        if (not self.cfg.atm_fallback or self.cfg.strike_mode == "atm" or self._position is not None
                or getattr(leg, "_atm_tried", False)):
            return False
        object.__setattr__(leg, "_atm_tried", True)
        itm = int(leg.strike or 0)
        if not await self._prepare_atm_contract(leg, direction):
            self._log(f"{leg.index_key} {direction}: ITM {itm} unaffordable and {leg.note}", level="warn")
            return False
        leg.status, leg.note, leg.error, leg.signal, leg.lot_cap = "watching", "", "", None, None
        leg.funds_retries = max(1, leg.funds_retries)   # accepted signal: no breakout recheck
        self._log(f"{leg.index_key} {direction}: ITM {itm} not affordable ({reason.strip()[:140]}) -> "
                  f"buying ATM {int(leg.strike)} {'CE' if direction == 'CALL' else 'PE'} now (max lots)",
                  level="warn", index=leg.index_key,
                  telegram=(f"🔁 ITM {itm} not affordable → switching to ATM {int(leg.strike)} "
                            f"{'CE' if direction == 'CALL' else 'PE'} (max lots)\n"
                            f"Reason: {reason.strip()[:200]}"))
        await self._enter(leg, direction)
        return True

    async def enter_paper(self, leg: DayLeg, direction: str, reason: str) -> bool:
        """First-3 phase in LIVE mode: take the trade as PAPER (no money, or first3_paper always).

        It only counts for today's first-3 decision; budget and real P&L ignore it."""
        if self._position is not None or self._is_dry():
            return False
        leg.status, leg.note, leg.error, leg.signal, leg.lot_cap = "watching", "", "", None, None
        leg.funds_retries = max(1, leg.funds_retries)   # accepted signal: no breakout recheck
        ce_pe = "CE" if direction == "CALL" else "PE"
        self._log(f"{leg.index_key} {direction}: first-3 phase ({reason.strip()[:140]}) -> "
                  f"PAPER {int(leg.strike or 0)} {ce_pe} (counts for the first-3 decision only)",
                  level="warn", index=leg.index_key,
                  telegram=(f"📝 PAPER trade (first-3 phase): {leg.index_key} {int(leg.strike or 0)} {ce_pe}\n"
                            f"Reason: {reason.strip()[:200]}\nCounts only for the first-3 decision, no money."))
        self._paper_entry = True
        try:
            await self._enter(leg, direction)
        finally:
            self._paper_entry = False
        return self._position is not None

    def _contract_tag(self, leg: Any) -> str:
        return "ATM" if self.cfg.strike_mode == "atm" or getattr(leg, "_atm_tried", False) else "ITM"

    async def _retry_after_delayed_reject(self, pos: Position) -> bool:
        if await super()._retry_after_delayed_reject(pos):
            return True
        leg = self._legs.get(pos.index_key)
        if leg is None or leg.status != "error" or not self.enabled or pos.dry_run or self._position is not None:
            return False
        now = now_ist()
        if (now.hour * 60 + now.minute >= self._cutoff_min(now) or not base._FUNDS_REJECT.search(leg.note or "")
                or time.time() - (pos.entry_ts or 0) > base.FUNDS_RETRY_WINDOW):
            return False
        if await self.enter_atm(leg, pos.option_type, leg.note):
            return True
        if self._group_ref.first3_paper_ok(self.account_id, now.date().isoformat()):
            return await self.enter_paper(leg, pos.option_type, leg.note)
        return False

    # ------------------------------------------------- priority over Algo 1
    def _algo1_blocking_position(self) -> Optional[Position]:
        """Algo 1's live position on this account that Algo 2 may close to free margin."""
        if not self.cfg.priority_over_algo1 or self._is_dry():
            return None
        algo1 = base.engines.items.get(self.account_id)
        pos = getattr(algo1, "_position", None)
        # "attention" = still held at Dhan but e.g. its broker SL was rejected; the safe exit re-checks qty.
        if pos is None or pos.dry_run or pos.execution_state not in {"open", "exit_pending", "attention"}:
            return None
        return pos

    async def _convert_algo1_stop_to_market(self, algo1: Any, pos: Position) -> bool:
        """One broker call: turn Algo 1's parked SL-M SELL into a MARKET SELL.

        Same order, so there is never a second SELL (no cancel/confirm/re-read/new-order
        round trips). Any failure restores the protective state and the caller falls back
        to the normal safe exit, which re-verifies that order first."""
        oid = pos.protective_order_id
        if (not oid or str(oid).startswith("DRY-") or pos.exit_order_id or pos.exit_correlation_id
                or pos.protective_cancel_requested or pos.partial_exit or pos.execution_state != "open"):
            return False
        saved = (pos.protective_order_id, pos.protective_correlation_id, pos.exit_reason)
        pos.exit_reason, pos.execution_state, pos.exit_order_id = "ALGO2_PRIORITY", "exit_pending", str(oid)
        pos.protective_order_id = pos.protective_correlation_id = None
        algo1._persist()
        try:
            await base.get_dhan_client().modify_order(str(oid), {
                "orderType": "MARKET", "legName": "", "quantity": int(pos.quantity), "price": 0,
                "disclosedQuantity": 0, "triggerPrice": 0, "validity": "DAY"})
            return True
        except DhanAPIError as exc:
            pos.protective_order_id, pos.protective_correlation_id, pos.exit_reason = saved
            pos.execution_state, pos.exit_order_id = "open", None
            algo1._persist()
            self._log(f"PRIORITY: fast SL->MARKET modify failed ({exc.error_message}); using safe exit",
                      level="warn", index=pos.index_key)
            return False

    async def _await_order_change(self, wait: float) -> None:
        waiter = getattr(base.get_dhan_client(), "wait_order_event", None)
        if asyncio.iscoroutinefunction(waiter):
            await waiter(wait)
        else:
            await asyncio.sleep(PRIORITY_POLL_SECONDS)

    async def free_margin_from_algo1(self, key: str) -> bool:
        """Exit Algo 1 now; True once its SELL is filled (funds free) or it is already flat."""
        pos = self._algo1_blocking_position()
        if pos is None:
            return False
        algo1 = base.engines.items[self.account_id]
        client = base.get_dhan_client()
        clear = getattr(client, "clear_order_event", None)
        t0 = time.perf_counter()
        self._log(f"PRIORITY: {key} signal needs the margin held by Algo 1 ({pos.index_key} {pos.option_type} "
                  f"{int(pos.strike)} x{pos.quantity}) -> exiting Algo 1 now", level="warn", index=key)
        algo1._log("Exit requested by Algo 2 priority (Algo 2 signal needs the margin)", level="warn")
        filled, fast, sent_ms = False, False, None
        async with algo1._execution_lock:
            deadline = time.monotonic() + PRIORITY_EXIT_SECONDS
            while time.monotonic() < deadline and algo1._position is pos:
                if callable(clear):
                    clear()
                if not (pos.exit_order_id or pos.exit_correlation_id):
                    fast = await self._convert_algo1_stop_to_market(algo1, pos)
                    if not fast:
                        await algo1._exit_position_locked(pos, "ALGO2_PRIORITY")
                    sent_ms = (time.perf_counter() - t0) * 1000
                    if algo1._position is not pos:
                        break
                    if not (pos.exit_order_id or pos.exit_correlation_id):
                        await asyncio.sleep(PRIORITY_POLL_SECONDS)
                        continue
                try:
                    order = await algo1._order_state(pos.exit_order_id, pos.exit_correlation_id)
                except DhanAPIError:
                    order = {}
                status = str(order.get("orderStatus") or "").upper()
                if status == "TRADED":
                    filled = True
                    break
                if status in TERMINAL_ORDERS:
                    if fast and pos.exit_order_id:
                        # Modified stop died without a fill: give Algo 1's normal exit a clean retry.
                        pos.exit_order_id, pos.execution_state, fast = None, "open", False
                        continue
                    break
                await self._await_order_change(PRIORITY_EVENT_WAIT)
            filled = filled or algo1._position is not pos
        # Algo 1's books are settled after Algo 2 is in, off the critical path.
        task = asyncio.create_task(self._reconcile_algo1_later(algo1), name=f"{self.account_id}-algo1-after-priority")
        _BACKGROUND.add(task)
        task.add_done_callback(_BACKGROUND.discard)
        ms = (time.perf_counter() - t0) * 1000
        if not filled:
            self._log(f"PRIORITY: Algo 1 exit not filled within {PRIORITY_EXIT_SECONDS:g}s - Algo 2 {key} entry "
                      f"skipped. Check Dhan.", level="error", index=key)
            return False
        how = "SL order modified to MARKET" if fast else "safe exit (cancel SL + MARKET SELL)"
        self._log(f"PRIORITY: Algo 1 exit filled in {ms:.0f} ms ({how}; sent at {sent_ms or 0:.0f} ms) "
                  f"-> entering Algo 2 now", level="success", index=key)
        return True

    async def _reconcile_algo1_later(self, algo1: Any) -> None:
        try:
            with account_scope(self.account_id):
                async with algo1._execution_lock:
                    await algo1._reconcile_locked()
        except Exception:  # noqa: BLE001
            logger.exception("account=%s Algo 1 reconcile after priority exit failed", self.account_id)

    # ------------------------------------------------------- management
    def _t1_lots(self, pos: Algo2Position) -> int:
        if not self.cfg.partial_booking or pos.lots < 2:
            return 0
        return min(pos.lots - 1, max(1, int(math.floor(pos.lots * self.cfg.t1_pct / 100.0 + 1e-9))))

    async def _exit_on_hold_limit(self, pos: Algo2Position) -> bool:
        held_for = time.time() - (pos.entry_confirmed_ts or pos.entry_ts)
        if pos.t1_done or self.cfg.max_hold_minutes <= 0 or held_for < self.cfg.max_hold_minutes * 60:
            return False
        self._log(f"{pos.index_key}: {self.cfg.max_hold_minutes}-minute rule - T1 not reached "
                  f"(held {held_for:.0f}s) -> market exit", level="warn", index=pos.index_key)
        await self._exit_position_locked(pos, f"HOLD_{self.cfg.max_hold_minutes}M")
        return True

    async def _manage_position(self) -> None:
        pos = self._position
        if await self._maybe_rupee_exit_locked():
            return
        if not isinstance(pos, Algo2Position) or pos.execution_state not in {"open", "attention"}:
            return
        if pos.t1_pending:
            await self._resolve_t1(pos)
            if self._position is not pos or pos.t1_pending:
                return
        inst = get_index(pos.index_key)
        age = feed.age(inst.sec_id, "IDX_I") if inst else None
        if pos.spot is None or age is None or age > MAX_PRICE_AGE:
            await self._exit_on_hold_limit(pos)
            return
        sign = 1 if pos.option_type == "CALL" else -1
        moved = sign * (pos.spot - pos.entry_spot)
        pos.mfe, pos.mae = max(pos.mfe, moved), min(pos.mae, moved)

        if self.cfg.data_sl:
            vel = self._group_ref.data.oi_velocity(pos.index_key)
            same, other = (vel.get("ce"), vel.get("pe")) if pos.option_type == "CALL" else (vel.get("pe"), vel.get("ce"))
            if same is not None and other is not None and same > 0 and same - other >= self.cfg.data_sl_gap_pct:
                self._log(f"{pos.index_key}: DATA SL - {'CE' if sign > 0 else 'PE'} OI velocity {same:+.1f}% "
                          f"overtook {'PE' if sign > 0 else 'CE'} {other:+.1f}% (trap) -> exit",
                          level="warn", index=pos.index_key)
                await self._exit_position_locked(pos, "DATA_SL")
                return

        if await self._exit_on_hold_limit(pos):
            return

        if pos.t1_done:
            vwap_spot = self._group_ref.vwap_spot(pos.index_key)
            if vwap_spot is not None and sign * (vwap_spot - pos.stop_spot) > 0 and sign * (pos.spot - vwap_spot) > 0:
                pos.stop_spot = round(vwap_spot, 2)

        if sign * (pos.spot - pos.stop_spot) <= 0:
            reason = "COST_STOP" if pos.t1_done and abs(pos.stop_spot - pos.entry_spot) < 1e-6 else (
                "TRAIL_STOP" if pos.t1_done else "STOP")
            await self._exit_position_locked(pos, reason)
            return
        if sign * (pos.spot - pos.target_spot) >= 0:
            if pos.t1_done or self._t1_lots(pos) == 0:
                await self._exit_position_locked(pos, "TARGET" if pos.t1_done else "T1_FULL")
            elif time.time() >= pos.next_t1_try_at:
                await self._book_t1(pos)

    async def _book_t1(self, pos: Algo2Position) -> None:
        lots = self._t1_lots(pos)
        lot = max(1, pos.quantity // max(pos.lots, 1))
        qty = lots * lot
        if qty <= 0 or qty >= pos.quantity:
            await self._exit_position_locked(pos, "T1_FULL")
            return
        if not await self._cancel_protective(pos):
            return
        if self._position is not pos or pos.exit_order_id or pos.execution_state == "exit_pending":
            return
        pos.t1_qty = qty
        pos.t1_pending = True
        pos.t1_correlation_id = f"{self.ORDER_TAG}-T-{uuid.uuid4().hex[:18]}"
        self._persist()
        self._log(f"{pos.index_key}: T1 {pos.target_spot:,.1f} hit -> booking {lots} lot(s) x{qty} "
                  f"({self.cfg.t1_pct:g}%)", level="success", index=pos.index_key)
        res = await self._send_order(
            side="SELL", security_id=pos.security_id, qty=qty,
            segment=self._segment_for(pos.index_key), order_type="MARKET",
            correlation_id=pos.t1_correlation_id, tag="t1", dry_run=pos.dry_run,
        )
        if not res.get("ok"):
            if res.get("uncertain"):
                pos.execution_error = "T1 SELL outcome unknown; resolving by correlation ID (no repeat SELL)."
                self._persist()
                return
            pos.t1_pending = False
            pos.t1_correlation_id = None
            pos.next_t1_try_at = time.time() + 5.0
            pos.execution_error = f"T1 SELL rejected: {res.get('error')}"
            self._log(pos.execution_error, level="error", index=pos.index_key)
            if self.cfg.protective_sl:
                await self._place_protective_sl(pos)
            self._persist()
            return
        pos.t1_order_id = res.get("orderId")
        if pos.dry_run:
            self._apply_t1_fill(pos, qty, pos.premium or pos.entry_premium)
        else:
            await self._resolve_t1(pos)

    async def _resolve_t1(self, pos: Algo2Position) -> None:
        if pos.dry_run:
            return
        try:
            order = await self._order_state(pos.t1_order_id, pos.t1_correlation_id)
        except DhanAPIError as exc:
            pos.execution_error = f"T1 order status unknown: {exc.error_message}"
            return
        pos.t1_order_id = str(order.get("orderId") or pos.t1_order_id or "") or None
        status = str(order.get("orderStatus") or "").upper()
        if status not in TERMINAL_ORDERS:
            return
        filled = int(order.get("filledQty") or (pos.t1_qty if status == "TRADED" else 0))
        if filled > 0:
            self._apply_t1_fill(pos, filled, _as_float(order.get("averageTradedPrice")) or pos.premium or pos.entry_premium)
            return
        pos.t1_pending = False
        pos.t1_correlation_id = pos.t1_order_id = None
        pos.next_t1_try_at = time.time() + 5.0
        pos.execution_error = f"T1 SELL {status}: {order.get('omsErrorDescription') or 'no fill'}"
        self._log(pos.execution_error, level="error", index=pos.index_key)
        if self.cfg.protective_sl:
            await self._place_protective_sl(pos)
        self._persist()

    def _apply_t1_fill(self, pos: Algo2Position, qty: int, price: float) -> None:
        lot = max(1, pos.quantity // max(pos.lots, 1))
        pos.entry_quantity = pos.entry_quantity or pos.quantity
        pos.quantity = max(0, pos.quantity - qty)
        pos.lots = max(0, pos.quantity // lot)
        pos.t1_qty, pos.t1_premium = qty, round(price, 2)
        pos.t1_done, pos.t1_pending = True, False
        pos.t1_time = now_ist().strftime("%H:%M:%S")
        pos.execution_error = ""
        sign = 1 if pos.option_type == "CALL" else -1
        risk = pos.risk_points
        pos.stop_spot = pos.entry_spot
        pos.target_spot = round(pos.entry_spot + sign * max(2 * risk, sign * (pos.t1_spot - pos.entry_spot) + risk), 2)
        pnl = (price - pos.entry_premium) * qty
        booked, _ = self._today_pnl()
        self._log(f"T1 BOOKED {pos.index_key} {pos.option_type} {int(pos.strike)} x{qty} @ {price:.2f} "
                  f"(Rs{pnl:,.0f}); {pos.quantity} left, stop -> cost "
                  f"{pos.stop_spot:,.1f}, T2 {pos.target_spot:,.1f}",
                  level="success", notification="algo_exit", index=pos.index_key,
                  telegram=(f"🎯 T1 BOOKED: {pos.index_key} {int(pos.strike)} "
                            f"{'CE' if pos.option_type == 'CALL' else 'PE'}\n"
                            f"Sold {qty} @ {price:.2f} (buy {pos.entry_premium:.2f}) | P/L {base._rs(pnl)}\n"
                            f"Running: {pos.quantity} qty | SL → cost {pos.stop_spot:,.1f} | "
                            f"T2 {pos.target_spot:,.1f} (spot)\n"
                            f"💰 Today booked P/L: {base._rs(booked + pnl)}"))
        self._persist()
        if pos.quantity > 0 and self.cfg.protective_sl:
            asyncio.ensure_future(self._place_protective_after_t1(pos))

    async def _place_protective_after_t1(self, pos: Algo2Position) -> None:
        async with self._execution_lock:
            if self._position is pos and not pos.protective_order_id and not pos.protective_correlation_id:
                await self._place_protective_sl(pos)

    async def _reconcile_locked(self) -> Dict[str, Any]:
        pos = self._position
        if isinstance(pos, Algo2Position) and pos.t1_pending and not pos.dry_run:
            await self._resolve_t1(pos)
            if pos.t1_pending:
                return {"checkedAt": now_ist().strftime("%H:%M:%S"), "t1Pending": True}
        return await super()._reconcile_locked()

    async def _exit_position_locked(self, pos: Position, reason: str) -> None:
        if isinstance(pos, Algo2Position) and pos.t1_pending and not pos.dry_run:
            await self._resolve_t1(pos)
            if pos.t1_pending:
                return
        await super()._exit_position_locked(pos, reason)

    def _trade_pnl(self, pos: Position, exit_premium: float) -> float:
        if isinstance(pos, Algo2Position) and pos.t1_done and pos.t1_premium is not None:
            return ((pos.t1_premium - pos.entry_premium) * pos.t1_qty
                    + (exit_premium - pos.entry_premium) * pos.quantity)
        return super()._trade_pnl(pos, exit_premium)

    def _position_dict(self) -> Optional[Dict[str, Any]]:
        out = super()._position_dict()
        p = self._position
        if out is None or not isinstance(p, Algo2Position):
            return out
        held = time.time() - (p.entry_confirmed_ts or p.entry_ts)
        out.update({
            "t1Spot": p.t1_spot, "t1Done": p.t1_done, "t1Pending": p.t1_pending, "t1Qty": p.t1_qty,
            "t1Premium": p.t1_premium, "t1Time": p.t1_time,
            "heldSeconds": round(held), "holdLimitSeconds": self.cfg.max_hold_minutes * 60,
            "premiumPnl": round(self._trade_pnl(p, p.premium or p.entry_premium), 0),
            "slot": self.slot + 1,
        })
        return out


def validate_algo2_config(cfg: Dict[str, Any]) -> None:
    def positive(name: str, upper: Optional[float] = None) -> None:
        value = cfg.get(name)
        if not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0 or (upper and value > upper):
            raise HTTPException(400, f"{name} must be a positive number{f' <= {upper}' if upper else ''}")
    for name, upper in (("max_stop_loss_pct", 10), ("oi_velocity_spike", 1000), ("data_sl_gap_pct", 1000),
                        ("target_delta", 0.99), ("t1_pct", 99), ("pcr_chop_low", 10), ("pcr_chop_high", 10),
                        ("vix_spike_pct", 100), ("vwap_band_sd", 10)):
        positive(name, upper)
    if cfg["pcr_chop_low"] >= cfg["pcr_chop_high"]:
        raise HTTPException(400, "pcr_chop_low must be below pcr_chop_high")
    for name in ("capital_sl_cap", "stop_after_sl", "stop_after_loss", "data_sl", "partial_booking", "trade_limit",
                 "oi_wall_target"):
        if not isinstance(cfg.get(name), bool):
            raise HTTPException(400, f"{name} must be true/false")
    for name, low, high in (("max_hold_minutes", 0, 375), ("event_window_minutes", 0, 240), ("oi_strikes", 1, 40),
                            ("status_report_minutes", 0, 60)):
        if not isinstance(cfg.get(name), int) or not low <= cfg[name] <= high:
            raise HTTPException(400, f"{name} must be an integer between {low} and {high}")
    score_total = len(model_conditions(cfg.get("score_model"))) - len(model_gates(cfg.get("score_model")))
    if cfg.get("score_model") not in SCORE_MODELS:
        raise HTTPException(400, f"score_model must be one of {SCORE_MODELS}")
    if cfg.get("strike_mode") not in ("itm", "atm"):
        raise HTTPException(400, "strike_mode must be 'itm' or 'atm'")
    if cfg.get("sl_candle_minutes") not in (5, 10, 15):
        raise HTTPException(400, "sl_candle_minutes must be 5, 10 or 15")
    for name in ("first_touch_only", "atm_fallback", "skip_expiry_eve", "tbs_gate", "depth200_gate",
                 "allow_overlap", "first3_rule", "first3_paper", "first3_flip", "first3_wait_close",
                 "budget_tiers"):
        if not isinstance(cfg.get(name), bool):
            raise HTTPException(400, f"{name} must be true/false")
    vc = cfg.get("virtual_capital")
    if isinstance(vc, bool) or not isinstance(vc, (int, float)) or not math.isfinite(vc) or not 0 <= vc <= 1e8:
        raise HTTPException(400, "virtual_capital must be a number >= 0 (0 = off)")
    fl = cfg.get("fixed_lots")
    if isinstance(fl, bool) or not isinstance(fl, int) or not 0 <= fl <= 50:
        raise HTTPException(400, "fixed_lots must be an integer between 0 (off) and 50")
    dl = cfg.get("max_day_lots")
    if isinstance(dl, bool) or not isinstance(dl, int) or not 0 <= dl <= 50:
        raise HTTPException(400, "max_day_lots must be an integer between 0 (off) and 50")
    for name in ("target_r", "expiry_target_r"):
        positive(name, 10)
    try:
        parse_windows(cfg.get("expiry_block") or "")
    except ValueError as exc:
        raise HTTPException(400, f"expiry_block: {exc}") from exc
    if not isinstance(cfg.get("min_score"), int) or isinstance(cfg.get("min_score"), bool) \
            or not 0 <= cfg["min_score"] <= score_total:
        raise HTTPException(400, f"min_score must be an integer between 0 and {score_total}")
    if not isinstance(cfg.get("conditions"), dict) or any(not isinstance(v, bool) for v in cfg["conditions"].values()):
        raise HTTPException(400, "conditions must map condition keys to true/false")
    for name in ("entry_buffer", "profile_bin", "nifty_weights", "sensex_weights"):
        values = cfg.get(name)
        if not isinstance(values, dict) or any(
                not isinstance(v, (int, float)) or not math.isfinite(v) or v < 0 for v in values.values()):
            raise HTTPException(400, f"{name} must map names to non-negative numbers")
    for name in ("nifty_weights", "sensex_weights"):
        unknown = set(cfg[name]) - set(HEAVYWEIGHT_IDS)
        if unknown:
            raise HTTPException(400, f"{name}: unsupported stocks {sorted(unknown)} (supported {sorted(HEAVYWEIGHT_IDS)})")
    try:
        parse_windows(cfg.get("trade_windows") or "")
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


# --------------------------------------------------------------------------- #
#  Permanent research log (never pruned): history/YYYY-MM-DD/*.jsonl
# --------------------------------------------------------------------------- #
class Algo2History:
    """Append-only daily cache of Algo 2 data for future rule tuning.

    reports.jsonl   - every 5-min situation report with per-index metrics
    metrics.jsonl   - one metrics row per index per minute
    chain.jsonl     - raw option chain (ATM +/-10: OI, LTP, IV, greeks) per index per minute
    breakouts.jsonl - every breakout (taken or skipped) with gates/score, plus a
                      follow-up "outcome" row 20 min later (move, MFE/MAE, 2R/stop hit first)
    candles/ + day_summary.json - end-of-day 1-min candles and summary (see daily_cache.py)
    """

    OUTCOME_MINUTES = 20
    CHAIN_STRIKES = 10

    def __init__(self, directory: str) -> None:
        self.dir = directory
        self._last_minute: Dict[str, str] = {}
        self._last_chain_minute: Dict[str, str] = {}
        self._seen: Dict[Tuple[str, float, str], bool] = {}
        self._pending: List[Dict[str, Any]] = []

    def chain_snapshot(self, now: datetime, key: str, spot: Optional[float], futures: Optional[float],
                       expiry: Optional[str], rows: List[Dict[str, Any]]) -> None:
        """Raw option chain (ATM +/-10) once per minute - Dhan has no historical chain/greeks."""
        minute = now.strftime("%Y-%m-%d %H:%M")
        if not rows or not spot or self._last_chain_minute.get(key) == minute:
            return
        self._last_chain_minute[key] = minute

        def leg(row: Dict[str, Any], side: str) -> Dict[str, Any]:
            lg = row.get(side) or {}
            g = lg.get("greeks") or {}
            return {"ltp": lg.get("ltp"), "oi": lg.get("oi"), "prevOi": lg.get("prevOi"),
                    "vol": lg.get("volume"), "iv": lg.get("iv"), "d": g.get("delta"), "g": g.get("gamma"),
                    "t": g.get("theta"), "v": g.get("vega")}
        strikes = [{"k": r.get("strike"), "ce": leg(r, "ce"), "pe": leg(r, "pe")}
                   for r in calc.near_rows(rows, spot, self.CHAIN_STRIKES)]
        self.append(now, "chain", {"time": now.isoformat(timespec="seconds"), "index": key, "spot": spot,
                                   "futures": futures, "expiry": expiry, "strikes": strikes})

    def append(self, now: datetime, name: str, row: Dict[str, Any]) -> None:
        try:
            folder = os.path.join(self.dir, now.date().isoformat())
            os.makedirs(folder, exist_ok=True)
            with open(os.path.join(folder, f"{name}.jsonl"), "a", encoding="utf-8") as fh:
                fh.write(json.dumps(row, default=str, separators=(",", ":")) + "\n")
        except (OSError, TypeError, ValueError):
            logger.warning("Algo 2 history write failed (%s)", name, exc_info=True)

    @staticmethod
    def metrics_row(m: Dict[str, Any]) -> Dict[str, Any]:
        def checks(side: str) -> Dict[str, Any]:
            return {c["key"]: {"pass": c["pass"], "on": c["enabled"], "v": c.get("value")}
                    for c in (m.get("checks") or {}).get(side, [])}
        return {**{k: m.get(k) for k in ("spot", "candle", "triggerUp", "triggerDown", "breakout", "netDelta",
                                         "netDeltaPrev", "netGex", "pcr", "oiVelocity", "hsmi", "heavyweights",
                                         "vwap", "profile", "futures", "basis", "vixMovePct", "chainRows")},
                "score": m.get("score"), "checks": {s: checks(s) for s in ("CALL", "PUT")},
                "v5": {k: v for k, v in (m.get("v5") or {}).items() if k != "features"} or None}

    def breakout(self, now: datetime, key: str, side: str, m: Dict[str, Any], taken: bool,
                 blockers: List[str]) -> None:
        bar = float((m.get("candle") or {}).get("t") or 0)
        ident = (key, bar, side)
        if ident in self._seen and (not taken or self._seen[ident]):
            return
        self._seen[ident] = taken
        if len(self._seen) > 500:
            self._seen = dict(list(self._seen.items())[-200:])
        candle, spot = m.get("candle") or {}, m.get("spot")
        self.append(now, "breakouts", {"type": "breakout", "time": now.isoformat(timespec="seconds"),
                                       "index": key, "side": side, "taken": taken, "blockers": blockers,
                                       **self.metrics_row(m)})
        if not spot or not candle or any(p["id"] == ident for p in self._pending):
            return
        stop = float(candle["low"] if side == "CALL" else candle["high"])
        risk = abs(float(spot) - stop) or None
        sign = 1 if side == "CALL" else -1
        self._pending.append({"id": ident, "index": key, "side": side, "taken": taken, "start": now,
                              "entry": float(spot), "stop": stop,
                              "target": float(spot) + sign * 2 * risk if risk else None,
                              "best": 0.0, "worst": 0.0, "first": None})

    def on_tick(self, now: datetime, metrics: Dict[str, Dict[str, Any]]) -> None:
        minute = now.strftime("%Y-%m-%d %H:%M")
        for key, m in metrics.items():
            if self._last_minute.get(key) != minute:
                self._last_minute[key] = minute
                self.append(now, "metrics", {"time": now.isoformat(timespec="seconds"), "index": key,
                                             **self.metrics_row(m)})
        keep = []
        for p in self._pending:
            spot = (metrics.get(p["index"]) or {}).get("spot")
            move = None
            if spot:
                move = (float(spot) - p["entry"]) * (1 if p["side"] == "CALL" else -1)
                p["best"], p["worst"] = max(p["best"], move), min(p["worst"], move)
                if p["first"] is None:
                    if (p["side"] == "CALL" and spot <= p["stop"]) or (p["side"] == "PUT" and spot >= p["stop"]):
                        p["first"] = "stop"
                    elif p["target"] is not None and ((p["side"] == "CALL" and spot >= p["target"])
                                                      or (p["side"] == "PUT" and spot <= p["target"])):
                        p["first"] = "target_2R"
            if (now - p["start"]).total_seconds() < self.OUTCOME_MINUTES * 60:
                keep.append(p)
                continue
            self.append(p["start"], "breakouts", {
                "type": "outcome", "time": now.isoformat(timespec="seconds"), "index": p["index"],
                "side": p["side"], "taken": p["taken"], "breakoutTime": p["start"].isoformat(timespec="seconds"),
                "entrySpot": p["entry"], "stopSpot": p["stop"], "targetSpot": p["target"],
                "lastSpot": spot, "movePts": round(move, 2) if move is not None else None,
                "maxFavourablePts": round(p["best"], 2), "maxAdversePts": round(p["worst"], 2),
                "firstHit": p["first"] or "none"})
        self._pending = keep


# --------------------------------------------------------------------------- #
#  Group: settings, data, signal loop, dispatch to Master/Child
# --------------------------------------------------------------------------- #
class Algo2Group:
    def __init__(self, directory: str = DATA_DIR) -> None:
        self.dir = directory
        os.makedirs(directory, exist_ok=True)
        self.settings_path = os.path.join(directory, "group.json")
        self.dry_run = runtime.paper_only()
        self.saved_enabled = True
        defaults = tuple(a for a in ACCOUNT_IDS if a in get_settings().trading_default_accounts)
        self.entry_accounts: Tuple[AccountId, ...] = defaults or ("master",)
        self.signal_day: Optional[str] = None
        self.signal_count = 0
        self.first3: Optional[Dict[str, Any]] = None   # today's first-3 decision (first3_rule)
        self.day_plan: Optional[Dict[str, Any]] = None  # today's opening balance -> lots per account (max_day_lots)
        self._plan_retry_at = 0.0
        self.reset_day: Optional[str] = None            # last day the 09:00 default reset ran
        self.eod_day: Optional[str] = None              # last day the 15:35 EOD summary was sent
        self._arm_retry: Optional[Dict[str, Any]] = None  # 09:00 arm failed: retry every minute until 09:14
        self.last_reset: Optional[Dict[str, Any]] = None
        self.baseline_path = os.path.join(directory, "baseline.json")
        self.baseline: Optional[Dict[str, Any]] = self._load_baseline()
        self._load_settings()
        self.items: Dict[AccountId, Algo2Engine] = {a: Algo2Engine(self, a) for a in ACCOUNT_IDS}
        # items[a] is slot 1; extra slots each hold one more overlapping position (allow_overlap).
        self.slots: Dict[AccountId, List[Algo2Engine]] = {
            a: [self.items[a]] + [Algo2Engine(self, a, i) for i in range(1, MAX_SLOTS)] for a in ACCOUNT_IDS}
        self.news = NewsEventFetcher(directory)
        self.data = Algo2MarketData(directory)
        self.micro = MicrostructureRecorder(os.path.join(directory, "microstructure"), self.data)
        self.signal_ctx: Dict[str, Dict[str, Any]] = {}
        self.metrics: Dict[str, Dict[str, Any]] = {}
        self.last_signal: Optional[Dict[str, Any]] = None
        self._attempted: Dict[str, Tuple[float, str]] = {}
        self._touched: Dict[str, set] = {}
        self._touched_day: Optional[str] = None
        self._fast_woke: set = set()
        self._maxpain: Dict[Tuple[str, str], float] = {}
        self._presubscribed_at = 0.0
        self.v5ctx = v5.DailyContext(os.path.join(directory, "v5_context"))
        self._task: Optional[asyncio.Task] = None
        self._running = False
        self._dispatching = False
        self.loop_error: Optional[str] = None
        self.reports: List[Dict[str, str]] = []
        self._last_report_slot: Optional[str] = None
        self._blocked_logged: Dict[str, Tuple[float, str]] = {}
        self._blocked_recent: List[str] = []
        self.history = Algo2History(os.path.join(directory, "history"))
        self.cache = Algo2DailyCache(self.history.dir, self.data,
                                     lambda: {a: e._store for a, e in self.items.items()})
        # "What happens next" is refreshed only on the 5-min slot or on entry/exit, never every second.
        self.snapshot: Dict[str, Any] = {"time": None, "lines": []}
        self._snapshot_holding: Optional[bool] = None

    # ------------------------------------------------------- persistence
    def _load_settings(self) -> None:
        try:
            with open(self.settings_path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            return
        self.dry_run = runtime.paper_only() or bool(data.get("dryRun", False))
        if int(data.get("configVersion") or 0) < 8:
            # A new score model (v7 2026-11-22, v8 2026-11-23) starts in PAPER (owner request) until the next
            # save records the current version, e.g. the operator switching to LIVE.
            self.dry_run = True
        # A manual OFF lasts only for the day it was saved; the next day's server start arms Algo 2 again.
        same_day = data.get("savedDay") == base.now_ist().date().isoformat()
        self.saved_enabled = bool(data.get("enabled", True)) or not same_day
        accounts = tuple(a for a in data.get("accounts") or self.entry_accounts if a in ACCOUNT_IDS)
        self.entry_accounts = accounts or ("master",)
        self.signal_day = data.get("signalDay")
        self.signal_count = int(data.get("signalCount") or 0)
        first3 = data.get("first3")
        self.first3 = first3 if isinstance(first3, dict) and first3.get("day") else None
        plan = data.get("dayPlan")
        self.day_plan = (plan if isinstance(plan, dict) and plan.get("day")
                         and bool(plan.get("paperOnly")) == runtime.paper_only() else None)
        self.reset_day = data.get("resetDay")
        self.eod_day = data.get("eodDay")
        reset = data.get("lastReset")
        self.last_reset = reset if isinstance(reset, dict) else None

    def save_settings(self) -> None:
        tmp = self.settings_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"dryRun": self.dry_run, "enabled": self.enabled, "accounts": list(self.entry_accounts),
                       "signalDay": self.signal_day, "signalCount": self.signal_count, "first3": self.first3,
                       "dayPlan": self.day_plan, "resetDay": self.reset_day, "lastReset": self.last_reset,
                       "eodDay": self.eod_day,
                       "savedDay": base.now_ist().date().isoformat(), "configVersion": CONFIG_VERSION}, fh, indent=2)
        os.replace(tmp, self.settings_path)

    @property
    def master(self) -> Algo2Engine:
        return self.items["master"]

    @property
    def cfg(self) -> Algo2Config:
        return self.master.cfg

    @property
    def enabled(self) -> bool:
        return any(self.items[a].enabled for a in self.entry_accounts)

    def all_engines(self) -> List[Tuple[AccountId, "Algo2Engine"]]:
        return [(a, e) for a, engines in self.slots.items() for e in engines]

    def has_position(self) -> bool:
        return any(e._position is not None for _, e in self.all_engines())

    def _position_blocks_entry(self) -> bool:
        """Without overlap an open position blocks new entries; with overlap only a full set of slots does."""
        if not self.cfg.allow_overlap:
            return self.has_position()
        return all(all(e._position is not None for e in self.slots[a]) for a in self.entry_accounts)

    def held_securities(self) -> set:
        return {_as_int(e._position.security_id) for _, e in self.all_engines() if e._position is not None}

    def sync_slots(self, account: Optional[AccountId] = None) -> None:
        """Extra slots follow slot 1: same config and ON/OFF (they never arm or preflight on their own)."""
        for acc in ([account] if account else list(self.slots)):
            primary = self.items[acc]
            for engine in self.slots[acc][1:]:
                engine.enabled = primary.enabled
                if engine._position is None and not engine._execution_lock.locked():
                    engine.cfg = Algo2Config(**json.loads(json.dumps(asdict(primary.cfg))))

    def exited_this_minute(self, now: datetime) -> bool:
        """True while the clock is still in the minute of today's last exit (no re-entry in that minute)."""
        today, minute = now.date().isoformat(), now.strftime("%H:%M")
        return any(str(t.get("date") or today) == today and str(t.get("exitTime") or "")[:5] == minute
                   for _, engine in self.all_engines() for t in engine._today_trades)

    def signals_used(self, today: str) -> int:
        return self.signal_count if self.signal_day == today else 0

    # --------------------------------------------------------- lifecycle
    async def start(self) -> None:
        if self._running:
            return
        self._running = True
        for account, engine in self.all_engines():
            with account_scope(account):
                await engine.start()
                engine.enabled = False
                engine._persist()
        if self.master.cfg.product_type != "INTRADAY":
            self.master.cfg.product_type = "INTRADAY"
        self.sync_slots()
        if self.baseline is None:
            self.save_baseline(reason="first start: current settings")
        feed.add_listener(self.on_tick)
        if self.saved_enabled:
            await self._rearm_after_restart()
        self.sync_slots()
        self._task = asyncio.create_task(self._signal_loop(), name="algo2-signal")
        try:
            await self.micro.start()
        except Exception:  # noqa: BLE001 - research recorder must never block trading start-up
            logger.warning("Microstructure recorder failed to start", exc_info=True)
        logger.info("Algo 2 started (paper=%s, accounts=%s)", self.dry_run, ",".join(self.entry_accounts))
        self._announce_startup()

    def _announce_startup(self) -> None:
        on = self.enabled
        armed = ",".join(a for a in self.entry_accounts if self.items[a].enabled) or "none"
        msg = (f"Algo 2 {'ON' if on else 'OFF'} - {'PAPER' if self.dry_run else 'LIVE'} after server start | "
               f"accounts {armed} | priority over Algo 1 {'ON' if self.cfg.priority_over_algo1 else 'OFF'}")
        if self.saved_enabled and not on:
            msg += " | ARM FAILED: Algo 2 will NOT trade, check the Algo 2 tab"
        event = "auto_armed" if on else ("auto_arm_failed" if self.saved_enabled else "algo_disarmed")
        now = now_ist()
        sess = session_for(now)
        # Scheduled restarts (18:05, 08:30 boot) are routine: journal only. Outside market hours Dhan also
        # refuses the static-IP check, so the 09:00 reset arms (with retries) and alerts only on failure.
        if not (sess.trading_day and DAILY_RESET_START <= now.hour * 60 + now.minute < sess.close_min):
            event = "none"
        with account_scope("master"):
            self.master._log(msg, level="success" if on else ("error" if self.saved_enabled else "warn"),
                             notification=event, shared=True)

    async def _rearm_after_restart(self) -> None:
        for account in self.entry_accounts:
            if account != "master" and not all(account_credentials(account)):
                continue
            with account_scope(account):
                try:
                    await self.items[account].arm()
                    self.items[account]._log("Algo 2 re-armed after restart (it was ON before).",
                                             level="info")
                except Exception as exc:  # noqa: BLE001
                    logger.exception("Algo 2 re-arm failed for %s", account)
                    self.items[account]._last_error = f"Re-arm after restart failed: {exc}"

    async def stop(self) -> None:
        self._running = False
        feed.remove_listener(self.on_tick)
        await self.micro.stop()
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
            self._task = None
        await self.cache.cancel()
        for account, engine in self.all_engines():
            with account_scope(account):
                await engine.stop()

    def on_tick(self, sid: int, price: float, segment: str) -> None:
        for account, engine in self.all_engines():
            # A flat extra slot has nothing to evaluate (entries come only from the signal loop).
            if engine.slot and engine._position is None:
                continue
            with account_scope(account):
                engine._on_tick(sid, price, segment)

    # --------------------------------------------------------- operator
    async def set_enabled(self, on: bool) -> Dict[str, Any]:
        if on:
            for account in self.entry_accounts:
                if account != "master" and not all(account_credentials(account)):
                    raise HTTPException(400, f"{account} account has no Dhan credentials")
            for account in self.entry_accounts:
                with account_scope(account):
                    result = await self.items[account].arm()
                if not result.get("enabled"):
                    for other, engine in self.items.items():
                        if engine.enabled:
                            with account_scope(other):
                                engine.disarm(f"{account} arm refused")
                    self.save_settings()
                    error = result.get("armError") or {}
                    self.sync_slots()
                    raise HTTPException(409, f"{account}: arm refused - {error.get('reason') or 'see journal'}")
        else:
            self._arm_retry = None
            for account, engine in self.items.items():
                if engine.enabled:
                    with account_scope(account):
                        engine.disarm("operator")
        self.sync_slots()
        self.save_settings()
        return self.status()

    def set_mode(self, dry_run: bool) -> Dict[str, Any]:
        runtime.check_trading_mode(dry_run)
        if self.has_position():
            raise HTTPException(409, "Exit the open Algo 2 position before switching Paper/Live.")
        if self.enabled:
            raise HTTPException(409, "Turn Algo 2 OFF before switching Paper/Live.")
        self.dry_run = bool(dry_run)
        self.master._log(f"Algo 2 mode -> {'PAPER (dry-run)' if self.dry_run else 'LIVE'}",
                         level="warn", notification="mode_changed", shared=True)
        self.save_settings()
        return self.status()

    def set_accounts(self, accounts: List[str]) -> Dict[str, Any]:
        chosen = tuple(a for a in ACCOUNT_IDS if a in set(accounts or []))
        if not chosen:
            raise HTTPException(400, "Select at least one account")
        if self.has_position() or self.enabled:
            raise HTTPException(409, "Turn Algo 2 OFF (and be flat) before changing accounts.")
        for account in chosen:
            if account != "master" and not all(account_credentials(account)):
                raise HTTPException(400, f"{account} account has no Dhan credentials")
        self.entry_accounts = chosen
        self.save_settings()
        return self.status()

    def set_config(self, patch: Dict[str, Any]) -> Dict[str, Any]:
        if self.has_position():
            raise HTTPException(409, "Cannot change Algo 2 configuration while a position is open.")
        for account, engine in self.items.items():
            with account_scope(account):
                engine.set_config(patch)
        self.sync_slots()
        self.news.window_minutes = self.cfg.event_window_minutes
        return self.status()

    # ------------------------------------------------- saved default (09:00 reset)
    def _load_baseline(self) -> Optional[Dict[str, Any]]:
        try:
            with open(self.baseline_path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            return None
        if not isinstance(data, dict) or not isinstance(data.get("configs"), dict):
            return None
        saved_version = int(data.get("configVersion") or 0)
        if saved_version in (10, 11, 12, 13):
            # The saved 09:00 default moves to the v11 entry window, v12 budget books and v13/v14 first-3 rules;
            # everything else is kept.
            for cfg in data["configs"].values():
                if isinstance(cfg, dict):
                    if saved_version == 10:
                        cfg["trade_windows"], cfg["entry_cutoff"] = ENTRY_WINDOW_V11
                    if saved_version < 12:
                        cfg.update(V12_FIELDS)
                    if saved_version < 13:
                        cfg.update(V13_FIELDS)
                    cfg.update(V14_FIELDS)
                    cfg["config_version"] = CONFIG_VERSION
            data["configVersion"] = CONFIG_VERSION
            try:
                tmp = self.baseline_path + ".tmp"
                with open(tmp, "w", encoding="utf-8") as fh:
                    json.dump(data, fh, indent=2)
                os.replace(tmp, self.baseline_path)
            except OSError:
                pass
        return data

    def save_baseline(self, reason: str = "operator") -> Dict[str, Any]:
        """Current config (per account) + selected accounts become the default restored at 09:00 IST."""
        data = {"savedAt": now_ist().strftime("%Y-%m-%d %H:%M:%S"), "configVersion": CONFIG_VERSION,
                "accounts": list(self.entry_accounts),
                "configs": {a: asdict(self.items[a].cfg) for a in ACCOUNT_IDS}}
        tmp = self.baseline_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2)
        os.replace(tmp, self.baseline_path)
        self.baseline = data
        with account_scope("master"):
            self.master._log(f"Algo 2 default settings saved ({reason}); restored daily at 09:00 IST "
                             f"with {'PAPER' if runtime.paper_only() else 'LIVE'} + ON for "
                             f"{', '.join(data['accounts'])}.", level="info", shared=True)
        return self.status()

    def baseline_diff(self) -> List[str]:
        """What differs from the saved default (config per account, accounts, mode)."""
        base_ = self.baseline
        if not base_:
            return []
        out: List[str] = []
        if int(base_.get("configVersion") or 0) == CONFIG_VERSION:
            for account in ACCOUNT_IDS:
                want = base_["configs"].get(account) or {}
                have = asdict(self.items[account].cfg)
                keys = sorted(k for k in want if k in have and k != "config_version" and want[k] != have[k])
                out += [f"{account}.{k}: {have[k]} -> {want[k]}" for k in keys]
        accounts = self._baseline_accounts()
        if accounts != self.entry_accounts:
            out.append(f"accounts: {','.join(self.entry_accounts)} -> {','.join(accounts)}")
        if self.dry_run != runtime.paper_only():
            out.append("mode: LIVE -> PAPER" if runtime.paper_only() else "mode: PAPER -> LIVE")
        return out

    def _baseline_accounts(self) -> Tuple[AccountId, ...]:
        wanted = set((self.baseline or {}).get("accounts") or self.entry_accounts)
        chosen = tuple(a for a in ACCOUNT_IDS if a in wanted and (a == "master" or all(account_credentials(a))))
        return chosen or ("master",)

    def _baseline_status(self) -> Dict[str, Any]:
        base_ = self.baseline or {}
        return {"savedAt": base_.get("savedAt"), "accounts": base_.get("accounts"),
                "outdated": bool(base_) and int(base_.get("configVersion") or 0) != CONFIG_VERSION,
                "diff": self.baseline_diff(), "resetDay": self.reset_day, "lastReset": self.last_reset,
                "paperOnly": runtime.paper_only(),
                "resetAt": f"{DAILY_RESET_START // 60:02d}:{DAILY_RESET_START % 60:02d}"}

    async def daily_reset(self, now: datetime) -> None:
        """Once per trading day at 09:00-09:15 IST: restore defaults and arm the default accounts.
        Changes made after this run stay for the rest of the day."""
        today = now.date().isoformat()
        minute = now.hour * 60 + now.minute
        if self.reset_day == today or not DAILY_RESET_START <= minute < DAILY_RESET_END:
            return
        if not session_for(now).trading_day:
            return
        self.reset_day = today
        result: Dict[str, Any] = {"day": today, "time": now.strftime("%H:%M:%S"), "changes": [], "ok": True}
        self.last_reset = result
        self.save_settings()
        log = self.master._log
        if not self.baseline:
            result.update(ok=False, error="no saved default")
            self.save_settings()
            with account_scope("master"):
                log("Algo 2 09:00 reset skipped: no saved default settings.", level="warn", shared=True)
            return
        if self.has_position():
            result.update(ok=False, error="Algo 2 position open")
            self.save_settings()
            with account_scope("master"):
                log("Algo 2 09:00 reset skipped: an Algo 2 position is open.", level="error", shared=True)
            return
        changes = self.baseline_diff()
        result["changes"] = changes
        if changes:
            for account, engine in self.items.items():
                if engine.enabled:
                    with account_scope(account):
                        engine.disarm("daily 09:00 default reset")
            if int(self.baseline.get("configVersion") or 0) == CONFIG_VERSION:
                for account in ACCOUNT_IDS:
                    want = self.baseline["configs"].get(account)
                    if want:
                        with account_scope(account):
                            try:
                                self.items[account].set_config(dict(want))
                            except HTTPException as exc:
                                result["warning"] = f"{account} config not restored: {exc.detail}"
            self.sync_slots()
            self.news.window_minutes = self.cfg.event_window_minutes
            self.dry_run = runtime.paper_only()
            self.entry_accounts = self._baseline_accounts()
            self.save_settings()
        if int(self.baseline.get("configVersion") or 0) != CONFIG_VERSION:
            result["warning"] = "default saved by an older version: config not restored, save default again"
        try:
            if not all(self.items[a].enabled for a in self.entry_accounts):
                await self.set_enabled(True)
        except HTTPException as exc:
            result.update(ok=False, error=f"arm failed: {exc.detail}")
            if minute < ARM_RETRY_LAST:
                self._arm_retry = {"day": today, "attempt": 1, "at": time.monotonic() + ARM_RETRY_SECONDS}
                result["retrying"] = True
        self.save_settings()
        msg = (f"Algo 2 09:00 default reset: {'PAPER' if self.dry_run else 'LIVE'}, accounts "
               f"{','.join(self.entry_accounts)}, "
               f"{'ON' if result['ok'] else 'ARM FAILED - ' + str(result.get('error'))}. "
               + (f"Restored {len(changes)} change(s): " + "; ".join(changes[:20]) if changes
                  else "Settings already matched the default.")
               + (f" WARNING: {result['warning']}." if result.get("warning") else "")
               + (" | Retrying the arm every minute until 09:14." if result.get("retrying") else ""))
        level = "success" if result["ok"] and not result.get("warning") else (
            "error" if not result["ok"] else "warn")
        # A failed arm that will be retried is journal-only; Telegram hears about it only if it stays failed.
        event = "algo_update" if result["ok"] else ("none" if result.get("retrying") else "auto_arm_failed")
        with account_scope("master"):
            log(msg, level=level, notification=event, shared=True)

    async def retry_arm(self, now: datetime) -> None:
        """After a failed 09:00 arm: try again every minute; alert once if still failing at 09:14."""
        retry = self._arm_retry
        if not retry or time.monotonic() < retry["at"]:
            return
        today = now.date().isoformat()
        minute = now.hour * 60 + now.minute
        if retry["day"] != today or all(self.items[a].enabled for a in self.entry_accounts):
            self._arm_retry = None
            return
        retry["attempt"] += 1
        try:
            await self.set_enabled(True)
        except HTTPException as exc:
            if minute < ARM_RETRY_LAST:
                retry["at"] = time.monotonic() + ARM_RETRY_SECONDS
                logger.info("Algo 2 arm retry %d failed: %s", retry["attempt"], exc.detail)
                return
            self._arm_retry = None
            if self.last_reset and self.last_reset.get("day") == today:
                self.last_reset.update(ok=False, error=f"arm failed: {exc.detail}", retrying=False)
            self.save_settings()
            with account_scope("master"):
                self.master._log(
                    f"Algo 2 ARM FAILED after {retry['attempt']} attempts (09:00-{now.strftime('%H:%M')}): "
                    f"{exc.detail}. Algo 2 will NOT trade - check the Algo 2 tab.",
                    level="error", notification="auto_arm_failed", shared=True)
            return
        self._arm_retry = None
        if self.last_reset and self.last_reset.get("day") == today:
            self.last_reset.update(ok=True, error=None, retrying=False)
        self.save_settings()
        with account_scope("master"):
            self.master._log(f"Algo 2 armed on retry {retry['attempt']} at {now.strftime('%H:%M')}: "
                             f"{'PAPER' if self.dry_run else 'LIVE'}, accounts {','.join(self.entry_accounts)}.",
                             level="success", notification="auto_armed", shared=True)

    def eod_summary(self, now: datetime) -> None:
        """Once per trading day at 15:35-16:30 IST: Telegram each account's Algo 2 P/L (real and paper)."""
        today = now.date().isoformat()
        minute = now.hour * 60 + now.minute
        if self.eod_day == today or not EOD_START <= minute < EOD_END or not session_for(now).trading_day:
            return
        self.eod_day = today
        self.save_settings()
        lines = [f"📊 Algo 2 EOD {now.strftime('%d-%b %a')} ({'PAPER' if self.dry_run else 'LIVE'})"]
        total = 0.0
        for account in self.entry_accounts:
            trades = self.account_trades_today(account, today)
            real = [t for t in trades if not t["paper"]]
            paper = [t for t in trades if t["paper"]]
            net = sum(t["net"] for t in real)
            total += net
            line = f"{account.upper()}: {len(real)} trade(s) net ₹{net:+,.0f}"
            if paper:
                line += f" | paper {len(paper)} ₹{sum(t['net'] for t in paper):+,.0f}"
            if any(t["state"] != "closed" for t in trades):
                line += " | ⚠️ position still open"
            lines.append(line)
        if len(self.entry_accounts) > 1:
            lines.append(f"TOTAL net ₹{total:+,.0f} (after est. charges)")
        with account_scope("master"):
            self.master._log("\n".join(lines), level="info", shared=True)

    async def panic_exit(self) -> Dict[str, Any]:
        for account, engine in self.all_engines():
            if engine._position is not None:
                with account_scope(account):
                    await engine.panic_exit("Algo 2 PANIC button")
        return self.status()

    # ------------------------------------------------------ signal loop
    def _windows(self) -> List[Tuple[int, int]]:
        try:
            return parse_windows(self.cfg.trade_windows)
        except ValueError:
            return []

    def in_window(self, minute: int) -> bool:
        return any(s <= minute < e for s, e in self._windows())

    def flat_phase(self) -> str:
        now = now_ist()
        minute = now.hour * 60 + now.minute
        sess = session_for(now)
        if not sess.trading_day or not sess.open_min <= minute < sess.close_min:
            return "market_closed"
        if self.sl_hit_today(now.date().isoformat()):
            return "sl_stop"
        if self.trades_done(now.date().isoformat()):
            return "trades_done"
        if self.news.is_news_freeze_active(now)[0]:
            return "news_freeze"
        if not self.in_window(minute) or minute >= self.master._cutoff_min(now):
            return "waiting_window"
        return "scanning"

    def trades_done(self, today: str) -> bool:
        return self.cfg.trade_limit and self.signals_used(today) >= self.cfg.max_trades

    def sl_hit_today(self, today: str) -> Optional[str]:
        """Text of today's first stop-loss exit (``stop_after_sl``) or losing trade (``stop_after_loss``), else None."""
        if not (self.cfg.stop_after_sl or self.cfg.stop_after_loss):
            return None
        for _, engine in self.all_engines():
            for t in engine._today_trades:
                if str(t.get("date") or today) != today:
                    continue
                stop = self.cfg.stop_after_sl and str(t.get("exitReason")) in SL_REASONS
                loss = self.cfg.stop_after_loss and float(t.get("premiumPnl") or 0) < 0
                if stop or loss:
                    return (f"{t.get('index')} {t.get('direction')} exited {t.get('exitReason')} at "
                            f"{t.get('exitTime')}" + (f", P/L {t.get('premiumPnl')}" if loss else ""))
        return None

    def _next_window_text(self, minute: int) -> str:
        cutoff = self.master._cutoff_min(now_ist())
        for start, end in self._windows():
            if minute < start and start < cutoff:
                return f"next window opens {start // 60:02d}:{start % 60:02d}"
            if start <= minute < min(end, cutoff):
                return f"window open till {min(end, cutoff) // 60:02d}:{min(end, cutoff) % 60:02d}"
        return "no more trade windows today"

    def next_action_text(self) -> str:
        now = now_ist()
        phase = self.flat_phase()
        minute = now.hour * 60 + now.minute
        if phase == "market_closed":
            return "Market closed - scanning resumes in the first trade window of the next trading day."
        if phase == "sl_stop":
            return f"Stop-loss / loss today ({self.sl_hit_today(now.date().isoformat())}) - no more trades today."
        if phase == "trades_done":
            return f"{self.cfg.max_trades} trade(s) done today - no more entries."
        if phase == "news_freeze":
            return f"News freeze: {self.news.is_news_freeze_active(now)[1]} - no entries until it clears."
        if phase == "waiting_window":
            return f"No trade at this time ({self.cfg.trade_windows}); {self._next_window_text(minute)}."
        gates = len(model_gates(self.cfg.score_model))
        total = len(model_conditions(self.cfg.score_model)) - gates
        return (f"Scanning: entry when spot breaks the last 5-min candle, all {gates} gates pass and the score is at "
                f"least {self.cfg.min_score}/{total}; {self._next_window_text(minute)}.")

    def _labels(self) -> Dict[str, str]:
        return dict(model_conditions(self.cfg.score_model))

    def _fail_text(self, key: str) -> str:
        """Readable reason for a FAILED condition (labels describe the passing state)."""
        if key == "time_window":
            return f"outside entry time ({self.cfg.trade_windows})"
        if key == "expiry_block":
            return f"expiry-day no-trade time ({self.cfg.expiry_block})"
        if key == "expiry_eve":
            return "day before expiry - no trades"
        if key == "vix":
            return "India VIX moving against"
        if key == "fut_book":
            return "futures buy/sell qty against the trade"
        if key == "fut_depth200":
            return "futures 200-level imbalance missing or against the trade"
        if key == "news":
            return "news freeze"
        return self._labels().get(key, key).split(" (")[0]

    def _index_line(self, key: str) -> Optional[str]:
        m = self.metrics.get(key)
        if not m:
            return None
        parts = [f"{key} {m['spot']:,.1f}" if m.get("spot") else key]
        if m.get("triggerUp") is not None:
            parts.append(f"CALL above {m['triggerUp']:,.1f} / PUT below {m['triggerDown']:,.1f}")
        for side in ("CALL", "PUT"):
            s = self.score_summary(m["checks"][side], self.cfg.min_score)
            gates = ("gates OK" if s["gatesOk"] else "blocked: "
                     + ", ".join(self._fail_text(g) for g in s["gatesFailed"]))
            parts.append(f"{side} {gates}, score {s['passed']}/{s['total']} (need {s['need']})"
                         + (" - READY" if s["ready"] else ""))
        return " | ".join(parts)

    def _status_telegram(self) -> str:
        lines = [f"📊 5-min status", self.next_action_text()]
        for key in self.cfg.indices:
            m = self.metrics.get(key)
            if not m:
                continue
            lines += ["", f"{key} {m['spot']:,.1f}" if m.get("spot") else key]
            c = m.get("candle") or {}
            if c.get("t"):
                start = datetime.fromtimestamp(c["t"], IST)
                lines.append(f"5-min candle {start:%H:%M}-{start + timedelta(minutes=5):%H:%M}: "
                             f"H {c['high']:,.1f} / L {c['low']:,.1f}")
            if m.get("triggerUp") is not None:
                lines.append(f"CE buy above {m['triggerUp']:,.1f} | PE buy below {m['triggerDown']:,.1f}")
            for side, tag in (("CALL", "CE"), ("PUT", "PE")):
                s = self.score_summary(m["checks"][side], self.cfg.min_score)
                gates = ("gates OK" if s["gatesOk"] else "❌ " + ", ".join(self._fail_text(g) for g in s["gatesFailed"]))
                lines.append(f"{tag}: {gates} | score {s['passed']}/{s['total']} (need {s['need']})"
                             + (" ✅ READY" if s["ready"] else ""))
        if self._blocked_recent:
            lines += ["", "Skipped breakouts:"] + [f"• {b}" for b in self._blocked_recent]
        return "\n".join(lines)

    @staticmethod
    def _holding_telegram(engine: "Algo2Engine") -> Optional[str]:
        p = engine._position
        if p is None:
            return None
        ltp = p.premium or p.entry_premium
        live = engine._trade_pnl(p, ltp)
        booked, _ = engine._today_pnl()
        live_all = live + sum(e._trade_pnl(e._position, e._position.premium or e._position.entry_premium)
                              for e in engine._siblings() if e._position is not None)
        return (f"📍 Holding {p.index_key} {int(p.strike)} {'CE' if p.option_type == 'CALL' else 'PE'} "
                f"| qty {p.quantity}\n"
                f"Buy {p.entry_premium:.2f} | LTP {ltp:.2f} | Open P/L {base._rs(live)}\n"
                f"SL {p.stop_spot:,.1f} | {'T2' if getattr(p, 't1_done', False) else 'T1'} "
                f"{p.target_spot:,.1f} (spot)\n"
                f"💰 Today total P/L: {base._rs(booked + live_all)} (booked {base._rs(booked)})")

    def next_actions(self) -> List[str]:
        out = [self.next_action_text()]
        if self.flat_phase() not in ("market_closed",):
            out += [line for line in (self._index_line(k) for k in self.cfg.indices) if line]
        return out

    def _situation_text(self) -> str:
        lines = [f"5-min status ({'PAPER' if self.dry_run else 'LIVE'}): {self.next_action_text()}"]
        for account, engine in self.all_engines():
            p = engine._position
            if p is not None:
                lines.append(f"{account}{f' #{engine.slot + 1}' if engine.slot else ''}: holding {p.index_key} "
                             f"{int(p.strike)} {'CE' if p.option_type == 'CALL' else 'PE'}"
                             f" x{p.quantity} entry {p.entry_premium} ltp {p.premium} SL {p.stop_spot:,.1f} "
                             f"{'T2' if getattr(p, 't1_done', False) else 'T1'} {p.target_spot:,.1f}")
        lines += [line for line in (self._index_line(k) for k in self.cfg.indices) if line]
        if self._blocked_recent:
            lines.append("Skipped breakouts: " + "; ".join(self._blocked_recent))
        return " || ".join(lines)

    def _take_snapshot(self, now: datetime) -> None:
        self.snapshot = {"time": now.strftime("%H:%M:%S"), "lines": self.next_actions()}
        self._snapshot_holding = self.has_position()

    def snapshot_lines(self) -> List[str]:
        return list(self.snapshot["lines"]) or self.next_actions()

    def _notify_updates(self, now: datetime) -> None:
        """Quiet by design: one situation report per N-min slot (journal + Telegram).

        Entry/exit messages are sent instantly by the engines themselves; here they only
        refresh the "what happens next" snapshot. Nothing else is logged in between.
        """
        if not self.enabled and not self.has_position():
            self._snapshot_holding = None
            self.snapshot = {"time": None, "lines": []}
            self._blocked_recent = []
            return
        if self._snapshot_holding is None or self.has_position() != self._snapshot_holding:
            self._take_snapshot(now)
        every = int(self.cfg.status_report_minutes or 0)
        if every <= 0:
            return
        slot_start = now.replace(second=0, microsecond=0)
        slot_start -= timedelta(minutes=slot_start.minute % every)
        slot = slot_start.strftime("%Y-%m-%d %H:%M")
        elapsed = (now - slot_start).total_seconds()
        if slot == self._last_report_slot or elapsed >= 60:
            return
        # Report the candle that just closed: wait until Dhan publishes it (never past STATUS_MAX_WAIT_SECONDS).
        indices = [k for k in self.cfg.indices if get_index(k)]
        ready = all(self.data.candles_for.get(k) == slot_start.timestamp() for k in indices)
        if not ready and elapsed < STATUS_MAX_WAIT_SECONDS:
            return
        self._last_report_slot = slot
        text = self._situation_text()
        self._blocked_recent = []
        self.reports.append({"time": now.strftime("%H:%M"), "text": text})
        self.reports = self.reports[-80:]
        self.history.append(now, "reports", {
            "time": now.isoformat(timespec="seconds"), "mode": "PAPER" if self.dry_run else "LIVE", "text": text,
            "indices": {k: self.history.metrics_row(m) for k, m in self.metrics.items()}})
        self.master._log(text, level="info", shared=True, telegram=self._status_telegram())
        for account, engine in self.all_engines():
            holding = self._holding_telegram(engine)
            if holding:
                engine._notify(f"account={account} 5-min holding status", holding)
        self._take_snapshot(now)

    def _note_blocked(self, key: str, side: str, bar: float, blockers: List[str], m: Dict[str, Any]) -> None:
        """Remember a blocked breakout for the next 5-min report (no instant message)."""
        if self._blocked_logged.get(key) == (bar, side):
            return
        self._blocked_logged[key] = (bar, side)
        failing = ", ".join(self._fail_text(b) for b in blockers[:4])
        more = f" +{len(blockers) - 4}" if len(blockers) > 4 else ""
        self._blocked_recent.append(f"{key} {side} @ {m.get('spot') or 0:,.1f} (fail: {failing}{more})")
        self._blocked_recent = self._blocked_recent[-6:]
        self.history.breakout(now_ist(), key, side, m, taken=False, blockers=blockers)

    def _data_needed(self, now: datetime) -> bool:
        sess = session_for(now)
        minute = now.hour * 60 + now.minute
        if not sess.trading_day or not sess.open_min <= minute < sess.close_min:
            return False
        return self.enabled or self.has_position()

    async def _signal_loop(self) -> None:
        while self._running:
            try:
                await self.daily_reset(now_ist())
            except Exception:  # noqa: BLE001 - the default reset must never stop the signal loop
                logger.exception("Algo 2 daily default reset failed")
            try:
                await self.retry_arm(now_ist())
            except Exception:  # noqa: BLE001 - the arm retry must never stop the signal loop
                logger.exception("Algo 2 arm retry failed")
            try:
                self.eod_summary(now_ist())
            except Exception:  # noqa: BLE001 - the EOD message must never stop the signal loop
                logger.exception("Algo 2 EOD summary failed")
            try:
                self.cache.schedule(now_ist(), [k for k in self.cfg.indices if get_index(k)])
                await self.tick()
                self.loop_error = None
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                self.loop_error = str(exc)
                logger.exception("Algo 2 signal loop error")
            await self._wait_next_tick()

    async def _wait_next_tick(self) -> None:
        end = time.monotonic() + SIGNAL_LOOP_SECONDS
        while self._running:
            left = end - time.monotonic()
            if left <= 0:
                return
            await asyncio.sleep(min(FAST_POLL_SECONDS, left))
            try:
                if self._tick_needed_now(now_ist()):
                    return
            except Exception:  # noqa: BLE001 - the 1 s tick still runs
                logger.exception("Algo 2 fast wake check failed")
                return

    def _tick_needed_now(self, now: datetime) -> bool:
        """Cheap check between ticks: an untouched trigger was crossed or a closed candle can be fetched."""
        if not self._data_needed(now):
            return False
        bar_start = now.replace(second=0, microsecond=0)
        bar_start -= timedelta(minutes=bar_start.minute % 5)
        for key in self.cfg.indices:
            if self.data.candle_due(key, now):
                return True
            m = self.metrics.get(key) or {}
            candle, up, down = m.get("candle") or {}, m.get("triggerUp"), m.get("triggerDown")
            if up is None or down is None or not candle or candle["t"] + 300 < bar_start.timestamp():
                continue
            if not self.enabled or self._position_blocks_entry() or self._dispatching:
                continue
            spot = self.data.spot(key)
            side = "CALL" if spot and spot > up else "PUT" if spot and spot < down else None
            touch = (key, float(candle["t"]), side)
            if side and touch not in self._fast_woke and (touch[1], side) not in self._touched.get(key, set()):
                self._fast_woke = {w for w in self._fast_woke if w[1] >= touch[1]} | {touch}   # once per touch
                return True
        return False

    async def tick(self) -> None:
        now = now_ist()
        if not self._data_needed(now):
            return
        today = now.date()
        try:
            await self.plan_day(now)
        except Exception:  # noqa: BLE001 - the day plan must never stop the signal loop
            logger.exception("Algo 2 day plan failed")
        indices = [k for k in self.cfg.indices if get_index(k)]
        for key in indices:
            feed.subscribe(get_index(key).sec_id, "IDX_I")
        await self.data.ensure_futures(today)
        await self.news.refresh_nse(HEAVYWEIGHT_IDS.keys(), today)
        await self.data.poll_quotes(indices)
        v5_on = self.cfg.score_model in FEATURE_MODELS
        if v5_on:
            self.v5ctx.schedule(now)
            warn = self.v5ctx.warning(now)
            if warn:
                self.master._log(warn, level="warn", shared=True)
        for key in indices:
            await self.data.refresh_candles(key, now)
            if v5_on:
                await self.data.refresh_fut_1m(key, now)
            self.data.sample_chain(key, self.data.spot(key), self.cfg.oi_strikes)
            self.metrics[key] = self.compute_metrics(key, now)
            self.history.chain_snapshot(now, key, self.data.spot(key), self.data.futures_price(key),
                                        self.data.chain_expiry(key), self.data.chain_rows(key))
        self.history.on_tick(now, self.metrics)
        self._notify_updates(now)
        self._presubscribe(indices)
        if self._touched_day != today.isoformat():
            self._touched, self._touched_day = {}, today.isoformat()
        busy = (self._position_blocks_entry() or not self.enabled or self._dispatching
                or self.exited_this_minute(now)
                or self.trades_done(today.isoformat()) or bool(self.sl_hit_today(today.isoformat())))
        first_touch = v5_on and self.cfg.first_touch_only
        if busy and not first_touch:
            return
        for key in indices:
            m = self.metrics.get(key) or {}
            side = m.get("breakout")
            if not side:
                continue
            bar = float((m.get("candle") or {}).get("t") or 0)
            touched = self._touched.setdefault(key, set())
            if first_touch:
                if (bar, side) in touched:
                    continue
                if busy:
                    touched.add((bar, side))   # backtest: one position at a time, touches meanwhile are spent
                    continue
            if self._attempted.get(key) == (bar, side):
                continue
            if v5_on and (m.get("v5") or {}).get("stopCandle") is None:
                continue   # the closing 15-min candle is not published yet: evaluate on the next second
            blockers = self.entry_blockers(m, side, self.cfg.min_score)
            if v5_on and not blockers and (m["v5"].get("stopDist") or {}).get(side, 0) <= 0:
                blockers = [f"{self.cfg.sl_candle_minutes}-min SL candle on the wrong side"]
            if first_touch:
                touched.add((bar, side))
            if blockers:
                self._note_blocked(key, side, bar, blockers, m)
                continue
            self._attempted[key] = (bar, side)
            await self.dispatch(key, side, m)
            if self._attempted.get(key) is None:
                touched.discard((bar, side))   # premium not ready: same touch is retried next second
            return

    def _presubscribe(self, indices: List[str]) -> None:
        """Keep ITM (target delta) and ATM option ticks warm for both sides so entries never wait."""
        if time.time() - self._presubscribed_at < 30:
            return
        self._presubscribed_at = time.time()
        for key in indices:
            inst, rows, spot = get_index(key), self.data.chain_rows(key), self.data.spot(key)
            if inst is None or not rows or not spot:
                continue
            for side, leg in (("CALL", "ce"), ("PUT", "pe")):
                near = sorted(rows, key=lambda r: abs(float(r["strike"]) - spot))
                # ATM +/- 2: an overlapping entry takes the next strike when ATM is already held.
                picks = [calc.pick_delta_strike(rows, spot, side, self.cfg.target_delta), *near[:5]]
                for row in picks:
                    sec = _as_int(((row or {}).get(leg) or {}).get("securityId"))
                    if sec:
                        feed.subscribe(sec, inst.derivative_segment)

    @staticmethod
    def entry_blockers(m: Dict[str, Any], side: str, min_score: Optional[int] = None) -> List[str]:
        """Why ``side`` cannot enter: failed gates, then a score shortfall (empty = entry allowed)."""
        checks = (m.get("checks") or {}).get(side, [])
        s = Algo2Group.score_summary(checks, len(checks) if min_score is None else min_score)
        out = list(s["gatesFailed"])
        if s["passed"] < s["need"]:
            out.append(f"score {s['passed']}/{s['total']} < {s['need']}")
        return out

    # ---------------------------------------------------------- metrics
    def vwap_spot(self, key: str) -> Optional[float]:
        m = self.metrics.get(key) or {}
        vwap, basis = (m.get("vwap") or {}).get("vwap"), m.get("basis")
        if vwap is None:
            return None
        return vwap - (basis or 0.0)

    def compute_metrics(self, key: str, now: datetime) -> Dict[str, Any]:
        cfg = self.cfg
        inst = get_index(key)
        spot = self.data.spot(key)
        rows = self.data.chain_rows(key)
        near = calc.near_rows(rows, spot or 0, cfg.oi_strikes) if rows else []
        net_delta = calc.compute_net_delta(near) if near else None
        delta_series = self.data.delta_series.get(key)
        delta_prev = delta_series.ago(VELOCITY_WINDOW) if delta_series else None
        gex = calc.compute_net_gex(near) if near else None
        pcr = calc.compute_pcr(near) if near else None
        vel = self.data.oi_velocity(key)
        weights = cfg.nifty_weights if key == "NIFTY" else cfg.sensex_weights
        changes = {s: self.data.change_pct("NSE_EQ", HEAVYWEIGHT_IDS[s]) for s in HEAVYWEIGHT_IDS}
        hsmi = calc.compute_hsmi(changes, weights)
        fut_candles = self.data.fut_candles.get(key) or []
        vwap = calc.compute_vwap_bands(fut_candles, cfg.vwap_band_sd)
        profile = calc.compute_market_profile(fut_candles, float(cfg.profile_bin.get(key) or 5.0))
        fut_ltp = self.data.futures_price(key)
        basis = calc.compute_basis(spot, fut_ltp)
        basis_series = self.data.basis_series.get(key)
        basis_prev = basis_series.ago(VELOCITY_WINDOW) if basis_series else None
        vix = self.data.quote("IDX_I", INDIA_VIX_ID)
        vix_move = ((vix["ltp"] - vix["open"]) / vix["open"] * 100.0) if vix and vix.get("open") else None
        candle = self.data.last_closed_candle(key)
        spot_candles = self.data.spot_candles.get(key) or []
        day_high = max((c["high"] for c in spot_candles), default=None)
        day_low = min((c["low"] for c in spot_candles), default=None)
        buffer = float(cfg.entry_buffer.get(key) or 0.0)
        trigger_up = candle["high"] + buffer if candle else None
        trigger_down = candle["low"] - buffer if candle else None
        bar_start = now.replace(second=0, microsecond=0)
        bar_start -= timedelta(minutes=bar_start.minute % 5)
        # Until Dhan publishes the just-closed bar, candle is two bars old: never trigger on it.
        candle_fresh = bool(candle) and candle["t"] + 300 >= bar_start.timestamp()
        breakout = None
        if spot and candle_fresh:
            breakout = "CALL" if spot > trigger_up else "PUT" if spot < trigger_down else None
        freeze, freeze_name = self.news.is_news_freeze_active(now)
        minute = now.hour * 60 + now.minute
        in_window = self.in_window(minute) and minute < self.master._cutoff_min(now)

        def check(name: str, ok: Optional[bool], value: str) -> Dict[str, Any]:
            gate = name in GATE_CONDITIONS
            return {"key": name, "label": dict(CONDITIONS)[name], "gate": gate,
                    "enabled": gate or bool(cfg.conditions.get(name, True)), "pass": bool(ok), "value": value}

        def fmt(v: Optional[float], digits: int = 2, suffix: str = "") -> str:
            return "n/a" if v is None else f"{v:,.{digits}f}{suffix}"

        checks: Dict[str, List[Dict[str, Any]]] = {}
        for side in ("CALL", "PUT"):
            sign = 1 if side == "CALL" else -1
            same, other = ("ce", "pe") if side == "CALL" else ("pe", "ce")
            trio = [changes.get(s) for s in TRIO]
            weighted_against = sum(w for s, w in weights.items()
                                   if changes.get(s) is not None and sign * changes[s] < 0)
            weighted_known = sum(w for s, w in weights.items() if changes.get(s) is not None)
            band = (vwap or {}).get("upper" if side == "CALL" else "lower")
            area = (profile or {}).get("vah" if side == "CALL" else "val")
            new_extreme = bool(spot and day_high and spot > day_high) if side == "CALL" else bool(
                spot and day_low and spot < day_low)
            checks[side] = [
                check("news", not freeze, freeze_name or "clear"),
                check("time_window", in_window, cfg.trade_windows),
                check("pcr_filter", pcr is not None and not cfg.pcr_chop_low <= pcr <= cfg.pcr_chop_high,
                      fmt(pcr)),
                check("net_delta", net_delta is not None and delta_prev is not None
                      and sign * (net_delta - delta_prev) > 0, f"{fmt(net_delta, 0)} vs {fmt(delta_prev, 0)}"),
                check("gex_negative", gex is not None and gex < 0, fmt(gex, 0)),
                check("oi_velocity", calc.oi_velocity_spike(vel, other, cfg.oi_velocity_spike),
                      f"{other.upper()} {fmt(vel.get(other), 1, '%')}"),
                check("oi_unwinding", vel.get(same) is not None and vel[same] < 0,
                      f"{same.upper()} {fmt(vel.get(same), 1, '%')}"),
                check("hsmi", hsmi is not None and sign * hsmi > 0, fmt(hsmi, 3, "%")),
                check("trio_sync", all(v is not None and sign * v > 0 for v in trio),
                      " ".join(f"{s[:4]} {fmt(changes.get(s), 2, '%')}" for s in TRIO)),
                check("heavyweight_divergence", weighted_known > 0 and weighted_against <= weighted_known / 2,
                      f"{weighted_against / weighted_known * 100:.0f}% weight against" if weighted_known else "n/a"),
                check("vwap_band", fut_ltp is not None and band is not None and sign * (fut_ltp - band) > 0,
                      f"fut {fmt(fut_ltp, 1)} vs {fmt(band, 1)}"),
                check("market_profile", fut_ltp is not None and area is not None and sign * (fut_ltp - area) > 0,
                      f"fut {fmt(fut_ltp, 1)} vs {'VAH' if side == 'CALL' else 'VAL'} {fmt(area, 1)}"),
                check("basis", basis is not None and (
                    (basis >= 0 and not calc.basis_divergence(new_extreme, basis)) if side == "CALL"
                    else basis_prev is not None and basis <= basis_prev),
                    f"{fmt(basis, 1)} (5m ago {fmt(basis_prev, 1)})"),
                check("vix", vix_move is not None and (vix_move < cfg.vix_spike_pct if side == "CALL"
                                                       else vix_move > -cfg.vix_spike_pct),
                      fmt(vix_move, 2, "%")),
            ]
        v5_info = None
        if cfg.score_model in FEATURE_MODELS:
            # Tri-state (None = input missing -> no point), unlike the classic pass/fail booleans.
            base_checks: Dict[str, Dict[str, Optional[bool]]] = {}
            for side in ("CALL", "PUT"):
                sign = 1 if side == "CALL" else -1
                same = "ce" if side == "CALL" else "pe"
                band = (vwap or {}).get("upper" if side == "CALL" else "lower")
                new_extreme = bool(spot and day_high and spot > day_high) if side == "CALL" else bool(
                    spot and day_low and spot < day_low)
                if side == "CALL":
                    basis_ok = None if basis is None else basis >= 0 and not calc.basis_divergence(new_extreme, basis)
                else:
                    basis_ok = None if basis is None or basis_prev is None else basis <= basis_prev
                base_checks[side] = {
                    "oi_unwinding": None if vel.get(same) is None else vel[same] < 0,
                    "vwap_band": None if fut_ltp is None or band is None else sign * (fut_ltp - band) > 0,
                    "basis": basis_ok,
                }
            v5_info, checks = self._v5_checks(key, now, spot, candle, spot_candles, fut_ltp, vwap, rows, near,
                                              vix, vix_move, in_window, base_checks, fmt)
        score = {s: self.score_summary(checks[s], cfg.min_score) for s in checks}
        return {
            "index": key, "name": inst.name if inst else key, "spot": spot,
            "candle": candle, "triggerUp": trigger_up, "triggerDown": trigger_down, "breakout": breakout,
            "netDelta": net_delta, "netDeltaPrev": delta_prev, "netGex": gex, "pcr": pcr,
            "oiVelocity": vel, "hsmi": hsmi, "heavyweights": changes, "vwap": vwap, "profile": profile,
            "futures": fut_ltp, "basis": basis, "basisPrev": basis_prev, "vixMovePct": vix_move,
            "chainRows": len(rows), "candles": len(spot_candles), "futCandles": len(fut_candles),
            "checks": checks, "score": score, "v5": v5_info,
            "allPass": {s: score[s]["ready"] for s in checks},
        }

    def chain_expiry_date(self, key: str) -> Optional[date]:
        try:
            return date.fromisoformat(str(self.data.chain_expiry(key) or "")[:10])
        except ValueError:
            return None

    def is_expiry_eve(self, expiry: Optional[date], today: date) -> bool:
        return bool(self.cfg.skip_expiry_eve and expiry is not None and expiry > today
                    and next_trading_day(today) == expiry)

    def target_r_for(self, key: str, now: datetime) -> float:
        expiry = self.chain_expiry_date(key)
        return float(self.cfg.expiry_target_r if expiry == now.date() else self.cfg.target_r)

    def expiry_blocked(self, expiry: Optional[date], now: datetime) -> bool:
        if expiry is None or expiry != now.date():
            return False
        minute = now.hour * 60 + now.minute
        try:
            return any(s <= minute < e for s, e in parse_windows(self.cfg.expiry_block or ""))
        except ValueError:
            return False

    def _v5_checks(self, key: str, now: datetime, spot: Optional[float], candle: Optional[Dict[str, float]],
                   spot_candles: List[Dict[str, float]], fut_ltp: Optional[float], vwap: Optional[Dict[str, Any]],
                   rows: List[Dict[str, Any]], near: List[Dict[str, Any]], vix: Optional[Dict[str, float]],
                   vix_move: Optional[float], in_window: bool, base_checks: Dict[str, Dict[str, Optional[bool]]],
                   fmt: Any) -> Tuple[Dict[str, Any], Dict[str, List[Dict[str, Any]]]]:
        """v5/v7: gates + the model's scored features; a feature 'passes' when it earns its point."""
        cfg = self.cfg
        expiry = self.chain_expiry_date(key)
        if rows and expiry is not None:
            mp_key = (now.date().isoformat(), expiry.isoformat())
            if mp_key not in self._maxpain:
                mp = v5.max_pain(rows)
                if mp is not None:
                    self._maxpain = {mp_key: mp}
        maxpain = self._maxpain.get((now.date().isoformat(), expiry.isoformat())) if expiry else None
        ctx = self.v5ctx.data if self.v5ctx.day == now.date().isoformat() else {}
        stop = v5.last_closed_candle(spot_candles, now, int(cfg.sl_candle_minutes)) if spot_candles else None
        blocked = self.expiry_blocked(expiry, now)
        eve = self.is_expiry_eve(expiry, now.date())
        freeze, freeze_name = self.news.is_news_freeze_active(now)
        tbs = self.micro.tbs(key)
        depth200 = self.micro.depth200_imbalance(key)
        oi_before = self.data.strike_oi_ago(key, VELOCITY_WINDOW)
        bank_now = self.data.series_value("IDX_I", BANKNIFTY_ID)
        bank_15 = self.data.series_value("IDX_I", BANKNIFTY_ID, 900)
        iv_series = self.data.iv_series.get(key)
        iv_now = iv_series.latest() if iv_series else None
        iv_before = iv_series.ago(v5.IV_WINDOW_SECONDS) if iv_series else None
        fut1m = self.data.fut_1m.get(key) or []
        model = cfg.score_model
        labels = dict(model_conditions(model))
        checks: Dict[str, List[Dict[str, Any]]] = {}
        features: Dict[str, Dict[str, Optional[bool]]] = {}
        stop_dist: Dict[str, float] = {}
        buffer = float(cfg.entry_buffer.get(key) or 0.0)
        for side in ("CALL", "PUT"):
            # Score at the breakout level (as backtested), not the later tick price that crossed it.
            trigger = (candle["high"] + buffer if side == "CALL" else candle["low"] - buffer) if candle else None
            entry = trigger or spot or 0.0
            if stop and entry:
                stop_dist[side] = round(entry - stop["low"] if side == "CALL" else stop["high"] - entry, 2)
            feats = v5.compute_features(
                side, now=now, entry=entry, spot=spot or entry, ctx=ctx, candle5=candle, spot_candles=spot_candles,
                fut1m=fut1m, fut_ltp=fut_ltp, vwap5=vwap, rows=rows, near=near, oi_before=oi_before,
                maxpain=maxpain, expiry=expiry, vix_open=(vix or {}).get("open") or None, bank_now=bank_now,
                bank_15=bank_15, base_checks=base_checks[side], iv_now=iv_now, iv_before=iv_before,
            ) if spot else {k: None for k in v5.FEATURES}
            features[side] = feats

            def gate(name: str, ok: bool, value: str) -> Dict[str, Any]:
                return {"key": name, "label": labels[name], "gate": True, "enabled": True, "pass": bool(ok),
                        "value": value}
            side_checks = [
                gate("news", not freeze, freeze_name or "clear"),
                gate("time_window", in_window, cfg.trade_windows),
                gate("vix", vix_move is not None and (vix_move < cfg.vix_spike_pct if side == "CALL"
                                                      else vix_move > -cfg.vix_spike_pct), fmt(vix_move, 2, "%")),
                gate("expiry_block", not blocked,
                     f"expiry {expiry.isoformat() if expiry else 'n/a'} block {cfg.expiry_block or 'off'}"),
                gate("expiry_eve", not eve,
                     f"expiry {expiry.isoformat() if expiry else 'n/a'}"
                     f"{' - day before expiry, no entries' if eve else ''}"
                     f"{'' if cfg.skip_expiry_eve else ' (rule off)'}"),
                gate("fut_book", not cfg.tbs_gate or (tbs is not None and (tbs > 0 if side == "CALL" else tbs < 0)),
                     f"{'n/a' if tbs is None else f'{tbs:+.3f}'}{'' if cfg.tbs_gate else ' (rule off)'}"),
                gate("fut_depth200", not cfg.depth200_gate or (
                    depth200 is not None and (depth200 > 0 if side == "CALL" else depth200 < 0)),
                     f"{'n/a' if depth200 is None else f'{depth200:+.3f}'}"
                     f"{'' if cfg.depth200_gate else ' (rule off)'}"),
            ]
            for k in v5.model_features(model):
                raw = feats.get(k)
                want = "want yes" if k in v5.MODELS[model][0] else "want no"
                side_checks.append({"key": k, "label": labels[k], "gate": False,
                                    "enabled": bool(cfg.conditions.get(k, True)), "pass": v5.earned(k, raw, model),
                                    "value": f"{'n/a' if raw is None else 'yes' if raw else 'no'} ({want})"})
            checks[side] = side_checks
        info = {"stopCandle": stop, "stopDist": stop_dist, "slMinutes": cfg.sl_candle_minutes,
                "maxPain": maxpain, "expiry": expiry.isoformat() if expiry else None, "expiryBlocked": blocked,
                "expiryEve": eve, "targetR": self.target_r_for(key, now),
                "contextComplete": self.v5ctx.complete() if ctx else False,
                "points": {s: v5.points(features[s], model) for s in features}, "features": features}
        return info, checks

    @staticmethod
    def score_summary(checks: List[Dict[str, Any]], min_score: int) -> Dict[str, Any]:
        gates = [c for c in checks if c.get("gate")]
        scored = [c for c in checks if not c.get("gate") and c["enabled"]]
        passed = sum(1 for c in scored if c["pass"])
        need = min(int(min_score), len(scored))
        gates_ok = all(c["pass"] for c in gates)
        return {"gatesOk": gates_ok, "gatesFailed": [c["key"] for c in gates if not c["pass"]],
                "passed": passed, "total": len(scored), "need": need,
                "ready": gates_ok and passed >= need}

    # --------------------------------------------------------- dispatch
    async def dispatch(self, key: str, side: str, m: Dict[str, Any]) -> None:
        """Send one signal to every selected account (mirrors Algo 1's shared-signal flow)."""
        self._dispatching = True
        try:
            await self._dispatch(key, side, m)
        finally:
            self._dispatching = False

    # ------------------------------------------- first-3 rule / virtual budget
    def account_trades_today(self, account: AccountId, today: str) -> List[Dict[str, Any]]:
        """Today's trades of ``account`` over all slots (closed + open), oldest entry first.

        ``net`` = premium P/L minus estimated charges (open trades marked at the live premium);
        ``locked`` = premium paid for a still-open trade."""
        out: List[Dict[str, Any]] = []
        for e in self.slots[account]:
            for t in e._today_trades:
                if str(t.get("date") or today) != today:
                    continue
                gross = float(t.get("premiumPnl") or 0)
                fees = est_charges(float(t.get("entryPremium") or 0), float(t.get("exitPremium") or 0),
                                   int(t.get("quantity") or 0))
                out.append({"entryTime": str(t.get("entryTime") or ""), "side": t.get("direction"),
                            "strike": t.get("strike"), "state": "closed", "gross": round(gross, 2),
                            "net": round(gross - fees, 2), "locked": 0.0, "paper": self.is_paper_trade(t)})
            p = e._position
            if p is not None and e._day == today:
                qty, ltp = int(p.quantity or 0), float(p.premium or p.entry_premium or 0)
                gross = e._trade_pnl(p, ltp) if p.entry_premium else 0.0
                out.append({"entryTime": str(p.entry_time or ""), "side": p.option_type, "strike": p.strike,
                            "state": p.execution_state, "gross": round(gross, 2),
                            "net": round(gross - est_charges(float(p.entry_premium or 0), ltp, qty), 2),
                            "locked": round(float(p.entry_premium or 0) * qty, 2),
                            "paper": self.is_paper_trade({"dryRun": p.dry_run})})
        out.sort(key=lambda t: t["entryTime"])
        return out

    def is_paper_trade(self, trade: Dict[str, Any]) -> bool:
        """A first-3 PAPER trade taken while Algo 2 is LIVE (no money; decision only)."""
        return bool(trade.get("dryRun")) and not self.dry_run

    def first3_paper_ok(self, account: AccountId, today: str) -> bool:
        """LIVE first-3 phase: a signal without money is still taken, as a PAPER trade."""
        return (bool(self.cfg.first3_rule) and not self.dry_run
                and len(self.account_trades_today(account, today)) < FIRST3_TRADES)

    # ------------------------------------------------ lots per day (max_day_lots)
    def balance_lots_on(self) -> bool:
        return float(self.cfg.virtual_capital or 0) > 0 and int(self.cfg.max_day_lots or 0) > 0

    def _plan_row(self, account: AccountId) -> Optional[Dict[str, Any]]:
        plan = self.day_plan or {}
        if plan.get("day") != now_ist().date().isoformat():
            return None
        return (plan.get("accounts") or {}).get(account)

    def day_books(self, account: AccountId) -> Optional[List[float]]:
        """budget_tiers: today's budget books from the opening balance (None = off or balance not read)."""
        if not (self.balance_lots_on() and self.cfg.budget_tiers):
            return None
        bal = (self._plan_row(account) or {}).get("balance")
        return None if bal is None else balance_books(float(bal), int(self.cfg.max_day_lots))

    def trade_lots(self, account: AccountId) -> int:
        """Lots per trade today: opening balance // virtual_capital (1..max_day_lots), else fixed_lots (0 = auto).
        budget_tiers: one lot per budget book (at least 1, so PAPER first-3 trades can still be sized)."""
        if not self.balance_lots_on():
            return int(self.cfg.fixed_lots or 0)
        books = self.day_books(account)
        if books is not None:
            return max(1, len(books))
        row = self._plan_row(account) or {}
        return max(1, min(int(self.cfg.max_day_lots), int(row.get("byBalance") or 1)))

    def budget_capital(self, account: AccountId) -> float:
        cap = float(self.cfg.virtual_capital or 0)
        books = self.day_books(account)
        if books is not None:
            return sum(books)   # 0 below Rs12k: no real trades today
        return cap * self.trade_lots(account) if self.balance_lots_on() else cap

    async def plan_day(self, now: datetime) -> None:
        """Once a day at the first tick (09:15): fix today's lots from the opening funds."""
        if not self.balance_lots_on():
            return
        today = now.date().isoformat()
        fresh = not self.day_plan or self.day_plan.get("day") != today
        if fresh:
            self.day_plan = {"day": today, "time": now.strftime("%H:%M:%S"), "accounts": {},
                             "paperOnly": runtime.paper_only()}
        rows = self.day_plan["accounts"]
        todo = [a for a in self.entry_accounts if (a == "master" or all(account_credentials(a)))
                and (rows.get(a) or {}).get("balance") is None]
        if not todo or (not fresh and time.time() < self._plan_retry_at):
            return
        cap = float(self.cfg.virtual_capital)
        for account in todo:
            with account_scope(account):
                try:
                    balance: Optional[float] = (runtime.PAPER_START_BALANCE if runtime.paper_only()
                                                else await self.items[account]._balance())
                except Exception:  # noqa: BLE001 - 1 lot until the balance can be read
                    balance = None
            had = rows.get(account)
            rows[account] = {"balance": None if balance is None else round(balance, 2),
                             "byBalance": max(1, int(balance // cap)) if balance is not None else 1}
            if had is not None and balance is not None:
                self.master._log(f"Day plan: {account} balance now read Rs{balance:,.0f} -> "
                                 f"{self.trade_lots(account)} lot(s) per trade today", level="warn", shared=True)
        self._plan_retry_at = time.time() + 60
        self.save_settings()
        if fresh:
            self.master._log(self.day_plan_text(now), level="info", shared=True)

    def day_plan_text(self, now: datetime) -> str:
        c = self.cfg
        cap = float(c.virtual_capital or 0)
        tag = {"master": "Master", "child": "Child"}

        def rs(x: float) -> str:
            return f"Rs{x:,.0f}"
        lines = [f"🌅 Algo 2 day plan {now.strftime('%d-%b')} ({'PAPER' if self.dry_run else 'LIVE'})"]
        for account in self.entry_accounts:
            row = self._plan_row(account)
            if row is None:
                continue
            bal, lots = row.get("balance"), self.trade_lots(account)
            books = self.day_books(account)
            if books is not None:
                parts = " + ".join(f"{b / 1000:g}k" for b in books) or "none"
                low = " (below Rs12k: first 3 PAPER only, no real trades)" if not books else ""
                lines.append(f"{tag.get(account, account)}: balance {rs(bal)} -> books {parts} -> "
                             f"{len(books)} lot | budget {rs(sum(books))}{low}")
                continue
            if c.budget_tiers and bal is None:
                lines.append(f"{tag.get(account, account)}: balance NOT READ -> real entries paused "
                             "(first 3 PAPER only) until the balance is read")
                continue
            low = f" (below {rs(cap)}: trade only if premium fits)" if bal is not None and bal < cap else ""
            lines.append(f"{tag.get(account, account)}: balance {rs(bal) if bal is not None else 'NOT READ'} "
                         f"-> {lots} lot | budget {rs(self.budget_capital(account))}{low}")
        key = next((k for k in c.indices if get_index(k)), "NIFTY")
        gates = " + ".join(g for g, on in (("TBS", c.tbs_gate), ("200-depth", c.depth200_gate)) if on) or "no gate"
        lines += [
            (f"Budget books: every Rs52k -> Rs50k book, rest 42k+ -> 40k, 32k+ -> 30k, 22k+ -> 20k, 12k+ -> 10k; "
             f"1 lot per book, max {c.max_day_lots} (fixed for the day)" if c.budget_tiers else
             f"Lots: 1 per {rs(cap)} of opening balance, max {c.max_day_lots} (fixed for the day)"),
            f"Entry: {key} 5-min breakout + {gates} | {c.strike_mode.upper()} | "
            f"overlap {'ON (max ' + str(MAX_SLOTS) + '/account)' if c.allow_overlap else 'OFF'}",
            f"Time: entries {c.trade_windows} | expiry block {c.expiry_block or 'OFF'} | exit {c.exit_time}",
            f"Exit: SL {c.sl_candle_minutes}-min candle | target {self.target_r_for(key, now):g}R today"
            + (f" | hold {c.max_hold_minutes} min" if c.max_hold_minutes else ""),
        ]
        if c.first3_rule:
            lines.append(("First-3: first 3 trades always PAPER (no money, decision only)" if c.first3_paper else
                          "First-3: first 3 trades REAL (budget can't fund -> PAPER)")
                         + ("; decide after all 3 close" if c.first3_wait_close else "; decide at the next signal")
                         + f": all same side avg>=0 -> only that side, avg<0 -> {'flip' if c.first3_flip else 'normal'}"
                         + ", mixed -> normal")
        lines.append("After 3: trade only if budget + Dhan balance cover the lots, else skip till an exit frees money")
        stops = [n for n, on in (("trade limit", c.trade_limit), ("stop after SL", c.stop_after_sl),
                                 ("stop after loss", c.stop_after_loss)) if on]
        lines.append(f"Day stops: {', '.join(stops) if stops else 'none (trades all day)'}")
        return "\n".join(lines)

    def budget(self, account: AccountId, today: str) -> Dict[str, Any]:
        trades = self.account_trades_today(account, today)
        cap = self.budget_capital(account)
        real = [t for t in trades if not t["paper"]]
        realised = sum(t["net"] for t in real if t["state"] == "closed")
        locked = sum(t["locked"] for t in real if t["state"] != "closed")
        row = self._plan_row(account) if self.balance_lots_on() else None
        books = self.day_books(account)
        return {"capital": cap, "trades": len(trades), "open": sum(t["state"] != "closed" for t in trades),
                "paper": len(trades) - len(real), "lots": self.trade_lots(account) or 1,
                "openingBalance": (row or {}).get("balance"), "books": books,
                "realisedNet": round(realised, 2), "locked": round(locked, 2),
                "free": round(cap + realised - locked, 2),
                "active": (cap > 0 or books is not None) and len(trades) >= FIRST3_TRADES}

    def first3_decision(self, today: str, now: datetime) -> Optional[Dict[str, Any]]:
        """Today's first-3 decision, made once at the first signal after 3 trades (None = still deciding)."""
        if not self.cfg.first3_rule:
            return None
        if self.first3 and self.first3.get("day") == today:
            return self.first3
        lead, trades = None, []
        for account in self.entry_accounts:
            rows = self.account_trades_today(account, today)
            if len(rows) > len(trades):
                lead, trades = account, rows
        first = trades[:FIRST3_TRADES]
        if len(first) < FIRST3_TRADES or any(t["state"] == "entry_pending" for t in first):
            return None
        if self.cfg.first3_wait_close and any(t["state"] != "closed" for t in first):
            return None
        avg = sum(t["net"] for t in first) / FIRST3_TRADES
        sides = {t["side"] for t in first}
        if len(sides) > 1:
            mode, buy = "normal", None
        elif avg >= 0:
            mode, buy = "only", sides.pop()
        elif self.cfg.first3_flip:
            mode, buy = "flip", OPPOSITE[sides.pop()]
        else:
            mode, buy = "normal", None
        self.first3 = {"day": today, "time": now.strftime("%H:%M:%S"), "account": lead, "avg": round(avg, 2),
                       "mode": mode, "side": buy,
                       "trades": [{k: v for k, v in t.items() if k != "locked"} for t in first]}
        tag = {"CALL": "CE", "PUT": "PE"}
        rule = {"normal": ("mixed CE/PE" if len({t["side"] for t in first}) > 1 else
                           f"all {tag.get(first[0]['side'])} and avg < 0 (flip off)")
                          + " -> normal: every signal trades its own side",
                "only": f"all {tag.get(buy)} and avg >= 0 -> rest of day ONLY {tag.get(buy)} signals",
                "flip": f"all {tag.get(OPPOSITE.get(buy))} and avg < 0 -> rest of day EVERY signal buys "
                        f"{tag.get(buy)}"}[mode]
        legs = ", ".join(f"{tag.get(t['side'])} {t['entryTime'][:5]} {t['net']:+,.0f} "
                         f"({t['state']}{', PAPER' if t['paper'] else ''})" for t in first)
        self.master._log(f"FIRST-3 RULE ({lead}): avg net Rs{avg:,.2f} [{legs}] -> {rule}", level="warn",
                         shared=True, telegram=(f"🧭 First-3 decision ({lead})\n{legs}\n"
                                                f"Avg net: {base._rs(avg)}\n👉 {rule}"))
        self.save_settings()
        return self.first3

    def first3_waiting(self, today: str) -> bool:
        """first3_wait_close: the first 3 trades exist but are not all closed yet - no trade 4 until they are."""
        return bool(self.cfg.first3_rule and self.cfg.first3_wait_close) and any(
            len(self.account_trades_today(a, today)) >= FIRST3_TRADES for a in self.entry_accounts)

    def first3_paper_reason(self, account: AccountId, today: str, need: float) -> Optional[str]:
        """Why a first-3 trade goes PAPER instead of real money (None = take it real)."""
        if not self.first3_paper_ok(account, today):
            return None
        if self.cfg.first3_paper:
            return "first-3 rule: first 3 trades are PAPER"
        if self.cfg.virtual_capital <= 0:
            return None
        b = self.budget(account, today)
        if self.cfg.budget_tiers and b["books"] is None:
            return "first-3 rule: opening balance not read yet -> PAPER"
        if b["books"] == []:
            return f"first-3 rule: opening balance Rs{b['openingBalance']:,.0f} < Rs12k (no budget book) -> PAPER"
        if need > b["free"]:
            return (f"first-3 rule: Rs{b['capital']:,.0f} budget - free Rs{b['free']:,.0f} < need Rs{need:,.0f} "
                    "-> PAPER")
        return None

    def _pick_slot(self, account: AccountId) -> Optional["Algo2Engine"]:
        engines = self.slots[account] if self.cfg.allow_overlap else self.slots[account][:1]
        return next((e for e in engines if e._position is None), None)

    def _skip(self, key: str, side: str, m: Dict[str, Any], why: str, account: Optional[AccountId] = None) -> None:
        """A passing signal not traded by a day rule (first-3 / budget / slots): journal + 5-min report."""
        engine = self.items[account] if account else self.master
        with account_scope(account or "master"):
            engine._log(f"{key} {side} signal not traded: {why}", level="info", notification="journal",
                        index=key, shared=account is None)
        self._blocked_recent.append(f"{key} {side} @ {m.get('spot') or 0:,.1f} ({account + ': ' if account else ''}{why})")
        self._blocked_recent = self._blocked_recent[-6:]

    async def _dispatch(self, key: str, side: str, m: Dict[str, Any]) -> None:
        master = self.master
        candle = m["candle"]
        spot = m["spot"]
        now = now_ist()
        today = now.date().isoformat()
        decision = self.first3_decision(today, now)
        if decision is None and self.first3_waiting(today):
            self.history.breakout(now, key, side, m, taken=False, blockers=["first3_wait"])
            self._skip(key, side, m, "first-3 rule - waiting for the first 3 trades to close before trade 4")
            return
        if decision and decision["mode"] == "only" and side != decision["side"]:
            self.history.breakout(now, key, side, m, taken=False, blockers=["first3_only"])
            self._skip(key, side, m, f"first-3 rule - only {'CE' if decision['side'] == 'CALL' else 'PE'} "
                                     f"signals today (avg Rs{decision['avg']:,.0f})")
            return
        buy = decision["side"] if decision and decision["mode"] == "flip" else side
        leg = DayLeg(key, status="watching", or_high=round(m["triggerUp"], 2), or_low=round(m["triggerDown"], 2),
                     spot=round(spot, 2))
        rows = self.data.chain_rows(key)
        stop_candle = (m.get("v5") or {}).get("stopCandle") if self.cfg.score_model in FEATURE_MODELS else None
        sl_from = stop_candle or candle
        sl_signal = sl_from['low'] if side == 'CALL' else sl_from['high']
        dist = abs(spot - sl_signal)
        wall_strike = calc.oi_wall(rows, spot, buy, self.cfg.oi_strikes * 2)
        self.signal_ctx[key] = {"candleHigh": sl_from["high"], "candleLow": sl_from["low"], "wall": wall_strike,
                                "buySide": buy, "flipDist": dist if buy != side else None}
        with account_scope("master"):
            await master._prepare_contract(leg, buy, exclude=self.held_securities() if self.cfg.allow_overlap else None)
        if leg.prepared_side != buy or not leg.security_id:
            master._log(f"{key} {buy} signal skipped: {leg.note or 'contract not ready'}", level="warn", index=key,
                        shared=True)
            return
        segment = master._segment_for(key)
        age = feed.age(leg.security_id, segment)
        if feed.price(leg.security_id, segment) is None or age is None or age > MAX_PRICE_AGE:
            self._attempted.pop(key, None)   # premium tick not here yet: retry next second
            return
        premium_now = float(feed.price(leg.security_id, segment) or leg.option_ltp or 0)
        trade_no = self.signals_used(today) + 1
        s = self.score_summary(m["checks"][side], self.cfg.min_score)
        passed = ", ".join(c["key"] for c in m["checks"][side] if c["enabled"] and c["pass"] and not c.get("gate"))
        self.history.breakout(now, key, side, m, taken=True, blockers=[])
        limit = f"/{self.cfg.max_trades}" if self.cfg.trade_limit else ""
        sign = 1 if buy == "CALL" else -1
        sl_level = sl_signal if buy == side else spot - sign * dist
        sl_text = (f"SL {self.cfg.sl_candle_minutes}-min candle {'low' if side == 'CALL' else 'high'} {sl_level:,.1f}"
                   if buy == side else f"SL {sl_level:,.1f} (signal stop distance {dist:,.1f} pts mirrored)")
        r = self.target_r_for(key, now)
        r_text = f"{r:g}R"
        wall_ok = bool(self.cfg.oi_wall_target and wall_strike and sign * (wall_strike - spot) >= r * dist)
        t1_level = wall_strike if wall_ok else spot + sign * r * dist
        ce_pe = "CE" if buy == "CALL" else "PE"
        trade_text = f"trade {trade_no}{limit}"
        if decision is None and self.cfg.first3_rule:
            rule_text = "first-3 phase (always taken)"
        elif decision:
            rule_text = {"normal": "first-3 mixed: normal", "only": f"first-3: only {ce_pe}",
                         "flip": f"first-3 FLIP: {'CE' if side == 'CALL' else 'PE'} signal -> buy {ce_pe}"}[
                decision["mode"]]
        else:
            rule_text = ""
        master._log(f"SIGNAL {key} {side} ({trade_text}): spot {spot:,.1f} broke 5-min "
                    f"candle {'high' if side == 'CALL' else 'low'} {leg.or_high if side == 'CALL' else leg.or_low:,.1f}; "
                    f"BUY {ce_pe}{f' [{rule_text}]' if rule_text else ''}; "
                    f"{sl_text}; T1 {f'wall {wall_strike:,.0f}' if wall_ok else f'{t1_level:,.1f} ({r_text})'}; "
                    f"gates OK, score {s['passed']}/{s['total']} "
                    f"(need {s['need']}) [{passed}] -> "
                    f"{','.join(self.entry_accounts)}", level="success", index=key, shared=True,
                    telegram=(
                        f"🚀 {key} {side} BREAKOUT ({trade_text})\n"
                        f"Spot {spot:,.1f} broke 5-min {'high' if side == 'CALL' else 'low'}\n"
                        f"5-min candle H {candle['high']:,.1f} / L {candle['low']:,.1f}\n"
                        f"CE buy above {m['triggerUp']:,.1f} | PE buy below {m['triggerDown']:,.1f}\n"
                        f"Score {s['passed']}/{s['total']} (need {s['need']}) | gates OK\n"
                        + (f"Rule: {rule_text}\n" if rule_text else "")
                        + f"SL {sl_level:,.1f} | T1 {t1_level:,.1f} ({'OI wall' if wall_ok else r_text})\n"
                        f"Contract: {int(leg.strike)} {ce_pe} ({master._contract_tag(leg)}) ~{premium_now}\n"
                        f"Orders → {', '.join(a.upper() for a in self.entry_accounts)}"))
        signal = asdict(leg)
        consumed = False

        async def enter(account: AccountId) -> None:
            nonlocal consumed
            self.sync_slots(account)
            engine = self._pick_slot(account)
            if engine is None:
                if self.cfg.allow_overlap:
                    self._skip(key, buy, m, f"all {MAX_SLOTS} position slots are in use", account)
                return
            lots = self.trade_lots(account) or 1
            need = premium_now * lot_size_for(key) * lots
            paper_reason = self.first3_paper_reason(account, today, need)
            if paper_reason:
                with account_scope(account):
                    try:
                        async with engine._execution_lock:
                            if not engine.enabled or engine._position is not None:
                                return
                            local = DayLeg(**signal)
                            engine._legs[key] = local
                            engine._signal_t0 = time.perf_counter()
                            if await engine.enter_paper(local, buy, paper_reason):
                                consumed = True
                    except Exception as exc:  # noqa: BLE001
                        consumed = True
                        engine._log(f"Algo 2 paper signal failed: {exc}", level="error")
                        logger.exception("account=%s algo2 first-3 paper failed", account)
                    finally:
                        try:
                            engine._persist()
                        except OSError:
                            logger.exception("account=%s algo2 persist failed", account)
                return
            if self.cfg.virtual_capital > 0:
                b = self.budget(account, today)
                if self.cfg.budget_tiers and b["books"] is None and b["trades"] >= FIRST3_TRADES:
                    # Fail closed: no real money without a read balance (plan_day retries every minute).
                    self._skip(key, buy, m, "opening balance not read yet: real entries paused "
                                            "(budget books need the Dhan balance)", account)
                    return
                if b["active"] and b["books"] == []:
                    self._skip(key, buy, m, f"opening balance Rs{b['openingBalance']:,.0f} < Rs12k: "
                                            "no budget book today (first 3 PAPER only)", account)
                    return
                if b["active"] and need > b["free"]:
                    self._skip(key, buy, m, f"Rs{b['capital']:,.0f} budget - free Rs{b['free']:,.0f} "
                                            f"(today net Rs{b['realisedNet']:,.0f}, open premium Rs{b['locked']:,.0f}) "
                                            f"< need Rs{need:,.0f}", account)
                    return
            with account_scope(account):
                try:
                    async with engine._execution_lock:
                        if not engine.enabled or engine._position is not None:
                            return
                        local = DayLeg(**signal)
                        engine._legs[key] = local
                        engine._signal_t0 = time.perf_counter()
                        await engine._enter(local, buy)
                        if (engine._position is None and local.status == "skipped"
                                and "insufficient balance" in (local.note or "")
                                and await engine.free_margin_from_algo1(key)):
                            consumed = True
                            for _ in range(PRIORITY_ENTRY_TRIES):
                                # Already-accepted signal: re-send without a breakout recheck.
                                local.status, local.note, local.funds_retries = "watching", "", 1
                                await engine._enter(local, buy)
                                if engine._position is not None or "insufficient balance" not in (local.note or ""):
                                    break
                                await asyncio.sleep(PRIORITY_POLL_SECONDS)
                        if engine._position is None and engine.funds_problem(local):
                            reason = engine.funds_problem(local) or ""
                            if await engine.enter_atm(local, buy, reason):
                                consumed = True
                        if (engine._position is None and engine.funds_problem(local)
                                and self.first3_paper_ok(account, today)):
                            if await engine.enter_paper(local, buy, engine.funds_problem(local) or ""):
                                consumed = True
                        if engine._position is not None or local.entry_attempts > 0:
                            consumed = True
                        elif local.note:
                            engine._log(f"{key} {buy} not entered: {local.note}", level="warn", index=key)
                except Exception as exc:  # noqa: BLE001
                    consumed = True
                    engine._last_error = str(exc)
                    engine._log(f"Algo 2 signal failed: {exc}", level="error")
                    logger.exception("account=%s algo2 signal failed", account)
                finally:
                    try:
                        engine._persist()
                    except OSError:
                        logger.exception("account=%s algo2 persist failed", account)

        await asyncio.gather(*(enter(a) for a in self.entry_accounts))
        self.last_signal = {"index": key, "side": side, "buy": buy, "spot": spot, "at": now_ist().strftime("%H:%M:%S"),
                            "consumed": consumed, "wall": wall_strike}
        if consumed:
            self.signal_day, self.signal_count = today, trade_no
            self.save_settings()

    # ----------------------------------------------------------- status
    def status(self) -> Dict[str, Any]:
        now = now_ist()
        today = now.date().isoformat()
        accounts = {}
        for account, engine in self.items.items():
            with account_scope(account):
                st = engine.status()
            accounts[account] = {k: st.get(k) for k in (
                "enabled", "phase", "phaseLabel", "position", "nextActions", "todayTrades", "stats",
                "lastError", "brokerSyncAt", "brokerSyncError", "brokerNetQty", "brokerPositionPnl",
                "paperBalance", "events")}
            extra = [e for e in self.slots[account][1:]]
            positions = [d for d in (e._position_dict() for e in self.slots[account]) if d]
            trades = sorted((t for e in self.slots[account] for t in e._today_trades),
                            key=lambda t: str(t.get("exitTime") or ""))
            events = sorted((ev for e in self.slots[account] for ev in e._events),
                            key=lambda ev: float(ev.get("ts") or 0))[-60:]
            stats = dict(st.get("stats") or {})
            real = [t for t in trades if not self.is_paper_trade(t)]
            stats.update({"todayTrades": len(real), "todayPaperTrades": len(trades) - len(real),
                          "todayPnl": round(sum(float(t.get("premiumPnl") or 0) for t in real), 0),
                          "todayR": round(sum(float(t.get("rMultiple") or 0) for t in real), 2),
                          "todayWins": sum(1 for t in real if float(t.get("premiumPnl") or 0) > 0)})
            accounts[account].update({
                "position": positions[0] if positions else None, "positions": positions,
                "todayTrades": trades, "stats": stats, "events": events,
                "lastError": st.get("lastError") or next((e._last_error for e in extra if e._last_error), None),
                "budget": self.budget(account, today) if self.cfg.virtual_capital > 0 else None,
            })
            accounts[account]["configured"] = account == "master" or all(account_credentials(account))
            accounts[account]["selected"] = account in self.entry_accounts
        return {
            "algo": "Algo 2",
            "enabled": self.enabled,
            "dryRun": self.dry_run,
            "entryAccounts": list(self.entry_accounts),
            "serverTime": now.strftime("%Y-%m-%d %H:%M:%S"),
            "phase": self.master.phase if self.master.enabled or self.master._position else (
                self.flat_phase() if self.enabled else "off"),
            "config": asdict(self.cfg),
            "conditionCatalog": [{"key": k, "label": label, "gate": k in model_gates(self.cfg.score_model)}
                                 for k, label in model_conditions(self.cfg.score_model)],
            "v5Context": self.v5ctx.status(),
            "metrics": self.metrics,
            "news": self.news.status(now),
            "data": self.data.status(),
            "microstructure": self.micro.status(),
            "dailyCache": self.cache.status(),
            "signals": {"day": self.signal_day, "count": self.signals_used(now.date().isoformat()),
                        "max": self.cfg.max_trades if self.cfg.trade_limit else None,
                        "last": self.last_signal},
            "loopError": self.loop_error,
            "nextActions": self.snapshot_lines(),
            "nextActionsAt": self.snapshot["time"],
            "reports": list(reversed(self.reports[-30:])),
            "slStop": self.sl_hit_today(now.date().isoformat()),
            "first3": self._first3_status(today),
            "baseline": self._baseline_status(),
            "accounts": accounts,
        }

    def _first3_status(self, today: str) -> Optional[Dict[str, Any]]:
        if not self.cfg.first3_rule:
            return None
        if self.first3 and self.first3.get("day") == today:
            return {**self.first3, "decided": True}
        taken = max((len(self.account_trades_today(a, today)) for a in self.entry_accounts), default=0)
        return {"day": today, "decided": False, "taken": min(taken, FIRST3_TRADES), "need": FIRST3_TRADES}


group = Algo2Group()
