"""Daily 08:30 background checks and ONE 08:50 Telegram report (the channel is errors-only otherwise).

08:30  news fetch (NSE event calendar, ForexFactory high-impact USD/INR, RSS headlines) and a
       reachability test of every outside service the app depends on (Dhan REST + WebSockets, NSE,
       Yahoo, ForexFactory, RSS, S3 archive).
08:50  one message: services (all OK or which failed), Dhan token validity, today's news + freeze
       windows, and whether today is a trading day. Runs every day (weekends/holidays say "no trading").

EC2 boots at 08:30, so the checks run as soon as the backend is up. A server started later runs them
at once; the report is sent until 09:15 at the latest.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import ssl
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

import httpx

from .accounts import account_credentials, account_scope
from .config import get_settings
from .market_calendar import is_trading_day

logger = logging.getLogger("dhan.morning")

IST = timezone(timedelta(hours=5, minutes=30))
CHECK_AT, REPORT_AT, REPORT_UNTIL = 8 * 60 + 30, 8 * 60 + 50, 9 * 60 + 15
LOOP_SECONDS = 20
PROBE_TIMEOUT = 10.0
STATE_FILE = Path(__file__).resolve().parent.parent / "data" / "morning_check.json"
_UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
                     "Chrome/124.0 Safari/537.36", "Accept": "*/*"}
DHAN_SOCKETS = (("Dhan market feed", "api-feed.dhan.co"), ("Dhan order updates", "api-order-update.dhan.co"),
                ("Dhan 20-depth", "depth-api-feed.dhan.co"), ("Dhan 200-depth", "full-depth-api.dhan.co"))

Probe = Tuple[str, bool, str]   # (service, ok, detail)


def previous_trading_day(day: date) -> date:
    prev = day - timedelta(days=1)
    while not is_trading_day(prev):
        prev -= timedelta(days=1)
    return prev


async def probe_http(client: httpx.AsyncClient, name: str, url: str, *, method: str = "GET",
                     headers: Optional[Dict[str, str]] = None) -> Probe:
    try:
        resp = await client.request(method, url, headers=headers or _UA)
    except httpx.HTTPError as exc:
        return name, False, type(exc).__name__
    # 404 = the host answered (e.g. a file not published yet); 401/403/429/5xx = blocked or down.
    ok = resp.status_code < 400 or resp.status_code == 404
    return name, ok, f"HTTP {resp.status_code}"


async def probe_tls(name: str, host: str, port: int = 443) -> Probe:
    try:
        _, writer = await asyncio.wait_for(
            asyncio.open_connection(host, port, ssl=ssl.create_default_context(), server_hostname=host),
            PROBE_TIMEOUT)
    except (OSError, asyncio.TimeoutError, ssl.SSLError) as exc:
        return name, False, type(exc).__name__
    writer.close()
    try:
        await writer.wait_closed()
    except (OSError, ssl.SSLError):
        pass
    return name, True, "TLS ok"


async def probe_dhan(account: str) -> Optional[Probe]:
    """A real authenticated call (GET /profile) on the account's static IP: proves token + IP + API."""
    from .dhan_client import DhanAPIError, get_trading_client
    if account != "master" and not all(account_credentials(account)):
        return None
    name = f"Dhan API {account}"
    with account_scope(account):
        try:
            await asyncio.wait_for(get_trading_client().get_profile(), PROBE_TIMEOUT)
        except DhanAPIError as exc:
            return name, False, f"{exc.error_code or exc.status_code}: {exc.error_message}"[:120]
        except (asyncio.TimeoutError, httpx.HTTPError, OSError) as exc:
            return name, False, type(exc).__name__
    return name, True, "profile ok"


async def probe_s3() -> Optional[Probe]:
    bucket = get_settings().archive_bucket.strip()
    if not bucket:
        return None
    from .archive import _aws
    code, out = await _aws("s3api", "head-bucket", "--bucket", bucket)
    return "S3 archive", code == 0, "ok" if code == 0 else out[-120:]


def token_lines(now: datetime) -> List[str]:
    from .token_watch import account_tokens, token_expiry
    lines = []
    for account, token in account_tokens(get_settings()).items():
        exp = token_expiry(token)
        if exp is None:
            lines.append(f"⚠️ {account}: expiry unreadable")
            continue
        hours = (exp - now).total_seconds() / 3600
        icon = "✅" if hours >= 8 else "⚠️"
        lines.append(f"{icon} {account}: valid till {exp:%d-%b %H:%M} ({hours:.1f}h)")
    return lines


class MorningCheck:
    def __init__(self, state_file: Path = STATE_FILE, news: Any = None) -> None:
        self.state_file = state_file
        self._news = news
        self.results: List[Probe] = []
        self.news_errors: List[str] = []
        self.headlines: List[str] = []
        self.ff_count = 0
        self.checked_at: Optional[str] = None
        self.check_day: Optional[str] = None
        self.report_day: Optional[str] = None
        self._load()

    @property
    def news(self) -> Any:
        if self._news is None:
            from .algo2.engine import group
            self._news = group.news
        return self._news

    def _load(self) -> None:
        try:
            data = json.loads(self.state_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        self.report_day = data.get("reportDay")

    def _save(self) -> None:
        try:
            self.state_file.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.state_file.with_suffix(".tmp")
            tmp.write_text(json.dumps({"reportDay": self.report_day, "checkDay": self.check_day,
                                       "checkedAt": self.checked_at,
                                       "results": [list(r) for r in self.results],
                                       "newsErrors": self.news_errors}, indent=2), encoding="utf-8")
            os.replace(tmp, self.state_file)
        except OSError as exc:
            logger.warning("Morning check state not saved: %s", exc)

    # ------------------------------------------------------------------ checks
    async def _fetch_news(self, today: date) -> List[Probe]:
        from .algo2.engine import HEAVYWEIGHT_IDS
        from .news import DEFAULT_FEEDS, fetch_news
        probes: List[Probe] = []
        self.news_errors = []
        nse_error = await self.news.force_refresh_nse(HEAVYWEIGHT_IDS.keys(), today)
        probes.append(("NSE event calendar", nse_error is None, nse_error or "ok"))
        self.ff_count, ff_error = await self.news.refresh_ff()
        probes.append(("ForexFactory calendar", ff_error is None, ff_error or f"{self.ff_count} high-impact"))
        self.news_errors = [e for e in (nse_error, ff_error) if e]
        try:
            feed = await fetch_news(force=True)
        except Exception as exc:  # noqa: BLE001 - headlines are optional
            feed = {"items": [], "error": str(exc)}
        items = feed.get("items") or []
        sources = {i.get("source") for i in items}
        # Moneycontrol/Business Standard 403 AWS IPs permanently; headlines are fine while any feed works.
        working = [name for name, _url in DEFAULT_FEEDS if name in sources]
        probes.append(("RSS headlines", bool(working), f"{len(working)}/{len(DEFAULT_FEEDS)} feeds"))
        high = [i for i in items if (i.get("sentiment") or {}).get("impact") == "high"]
        self.headlines = [str(i.get("title"))[:140] for i in high[:3]]
        return probes

    async def run_checks(self, now: datetime) -> List[Probe]:
        today = now.date()
        jobs: List[Awaitable[Any]] = [probe_dhan("master"), probe_dhan("child"), probe_s3()]
        jobs += [probe_tls(name, host) for name, host in DHAN_SOCKETS]
        async with httpx.AsyncClient(timeout=PROBE_TIMEOUT, follow_redirects=True) as client:
            prev = previous_trading_day(today)
            jobs += [
                probe_http(client, "Dhan scrip master", "https://images.dhan.co/api-data/api-scrip-master.csv",
                           method="HEAD"),
                # NSE's home page 403s bare clients; the NSE event-calendar fetch below is the real NSE check.
                probe_http(client, "NSE archives (FII OI)", "https://nsearchives.nseindia.com/content/nsccl/"
                           f"fao_participant_oi_{prev:%d%m%Y}.csv",
                           headers={**_UA, "Referer": "https://www.nseindia.com/"}),
                probe_http(client, "Yahoo Finance", "https://query1.finance.yahoo.com/v8/finance/chart/%5ENSEI"
                           "?range=1d&interval=1d"),
            ]
            gathered = await asyncio.gather(*jobs, return_exceptions=True)
        results: List[Probe] = []
        for item in gathered:
            if isinstance(item, BaseException):
                results.append(("probe", False, type(item).__name__))
            elif item is not None:
                results.append(item)
        try:
            results += await self._fetch_news(today)
        except Exception as exc:  # noqa: BLE001 - the report must still go out
            logger.exception("Morning news fetch failed")
            results.append(("News fetch", False, type(exc).__name__))
        self.results = results
        self.check_day = today.isoformat()
        self.checked_at = now.strftime("%H:%M:%S")
        self._save()
        failed = [r for r in results if not r[1]]
        logger.info("Morning check %s: %d services, %d failed%s", self.check_day, len(results), len(failed),
                    "".join(f" | {n}: {d}" for n, _, d in failed))
        return results

    # ------------------------------------------------------------------ report
    def report(self, now: datetime) -> str:
        today = now.date()
        trading = is_trading_day(today)
        lines = [f"🌅 Morning check {today:%d-%b %a} (tested {self.checked_at or '-'})"]
        lines.append("📈 Trading day: Algo 2 arms at 09:00" if trading
                     else "🛌 No trading today (weekend/NSE holiday) - server stays on")
        failed = [r for r in self.results if not r[1]]
        if not failed:
            lines.append(f"✅ All OK: {len(self.results)} services/URLs reachable")
        else:
            lines.append(f"🚨 {len(failed)} of {len(self.results)} NOT working:")
            lines += [f"• {name}: {detail}" for name, _, detail in failed]
        lines.append("🔑 Tokens: " + " | ".join(token_lines(now)))
        lines.append("")
        lines.append(self.news.day_brief(today))
        if self.ff_count:
            lines.append(f"(ForexFactory: {self.ff_count} high-impact USD event(s) this week)")
        if self.headlines:
            lines.append("🗞 High-impact headlines:")
            lines += [f"• {h}" for h in self.headlines]
        return "\n".join(lines)

    def send_report(self, now: datetime) -> None:
        text = self.report(now)
        failed = any(not r[1] for r in self.results)
        level = "error" if any(not r[1] and r[0].startswith("Dhan API") for r in self.results) else \
            "warn" if failed else "info"
        self.report_day = now.date().isoformat()
        self._save()
        # algo_update + shared = one channel message (with its own emoji header), never grouped away.
        log = {"error": logger.error, "warn": logger.warning}.get(level, logger.info)
        log(text.replace("\n", " | "), extra={"telegram_event": "algo_update", "telegram_detail": text,
                                              "telegram_level": level, "telegram_account": ""})

    async def tick(self, now: datetime) -> None:
        today = now.date().isoformat()
        minute = now.hour * 60 + now.minute
        if not CHECK_AT <= minute < REPORT_UNTIL or self.report_day == today:
            return
        if self.check_day != today:
            await self.run_checks(now)
        if minute >= REPORT_AT:
            self.send_report(now)


checker = MorningCheck()


async def morning_check_loop(clock: Callable[[], datetime] = lambda: datetime.now(IST)) -> None:
    while True:
        try:
            await checker.tick(clock())
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - the morning report must never take the app down
            logger.exception("Morning check failed")
            await asyncio.sleep(120)
        await asyncio.sleep(LOOP_SECONDS)
