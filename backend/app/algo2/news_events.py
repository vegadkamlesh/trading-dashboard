"""Scheduled high-impact event calendar + the +/- N minute news freeze.

Sources
-------
* ``backend/data/algo2/events_calendar.json`` - the authoritative list. Seeded
  with verified RBI MPC decision days (rbi.org.in, 23-Mar-2026 release) and the
  Union Budget; the operator adds/removes events from the Algo 2 page.
* NSE corporate event calendar (board meetings / results of the heavyweight
  stocks), refreshed once a day. NSE publishes the DATE only, so these entries
  are informational unless ``block_untimed`` is switched on.
* ForexFactory weekly calendar: high-impact USD (and INR, if listed) releases with
  exact times, fetched by the 08:35 morning check and cached in ``ff_calendar.json``.
  Most land after the Indian close (info only); one inside market hours freezes entries.

There is no reliable free public API for Indian macro events with exact times,
so timed Indian events (RBI policy, Budget, CPI) come from the JSON file.
"""
from __future__ import annotations

import json
import logging
import os
import re
import time
import uuid
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional, Tuple

import httpx

logger = logging.getLogger("dhan.algo2.news")

NSE_HOME = "https://www.nseindia.com/companies-listing/corporate-filings-event-calendar"
NSE_EVENTS_API = "https://www.nseindia.com/api/event-calendar"
NSE_RETRY_SECONDS = 30 * 60
# ForexFactory's public weekly calendar (no key). It has no INR rows today; INR is kept in case it appears.
FF_URL = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"
FF_CURRENCIES = ("USD", "INR")
MARKET_OPEN, MARKET_CLOSE = (9, 15), (15, 30)
IST = timezone(timedelta(hours=5, minutes=30))
_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0 Safari/537.36",
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
}
_TIME = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")

SEED_EVENTS: List[Dict[str, Any]] = [
    {"date": "2026-12-04", "time": "10:00", "name": "RBI Monetary Policy decision", "impact": "high"},
    {"date": "2027-02-01", "time": "11:00", "name": "Union Budget 2027-28", "impact": "high"},
    {"date": "2027-02-05", "time": "10:00", "name": "RBI Monetary Policy decision", "impact": "high"},
]


def _valid_event(ev: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    try:
        day = date.fromisoformat(str(ev.get("date"))).isoformat()
    except ValueError:
        return None
    time_value = ev.get("time")
    if time_value in ("", None):
        time_value = None
    elif not _TIME.match(str(time_value)):
        return None
    name = str(ev.get("name") or "").strip()[:120]
    if not name:
        return None
    return {
        "id": str(ev.get("id") or uuid.uuid4().hex[:10]),
        "date": day,
        "time": time_value,
        "name": name,
        "impact": str(ev.get("impact") or "high"),
        "source": str(ev.get("source") or "manual"),
    }


class NewsEventFetcher:
    def __init__(self, directory: str, window_minutes: int = 15) -> None:
        self.path = os.path.join(directory, "events_calendar.json")
        self.ff_path = os.path.join(directory, "ff_calendar.json")
        self.window_minutes = window_minutes
        self.block_untimed = False
        self._events: List[Dict[str, Any]] = []
        self._nse_events: List[Dict[str, Any]] = []
        self._ff_events: List[Dict[str, Any]] = []
        self._nse_day: Optional[str] = None
        self._nse_error: Optional[str] = None
        self._nse_retry_at = 0.0
        self._nse_warned_day: Optional[str] = None
        self.load()
        self._load_ff()

    # ----------------------------------------------------------- storage
    def load(self) -> None:
        events: Iterable[Dict[str, Any]] = []
        try:
            with open(self.path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            events = data.get("events", []) if isinstance(data, dict) else []
        except FileNotFoundError:
            events = [dict(ev, source="seed") for ev in SEED_EVENTS]
            self._events = [e for e in (_valid_event(ev) for ev in events) if e]
            self._save()
            return
        except (OSError, ValueError) as exc:
            logger.error("events_calendar.json unreadable (%s); using seed events", exc)
            events = [dict(ev, source="seed") for ev in SEED_EVENTS]
        self._events = [e for e in (_valid_event(ev) for ev in events if isinstance(ev, dict)) if e]

    def _save(self) -> None:
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"events": self._events}, fh, indent=2)
        os.replace(tmp, self.path)

    def add(self, ev: Dict[str, Any]) -> Dict[str, Any]:
        valid = _valid_event({**ev, "id": None, "source": "manual"})
        if valid is None:
            raise ValueError("Event needs date YYYY-MM-DD, optional time HH:MM and a name")
        self._events.append(valid)
        self._events.sort(key=lambda e: (e["date"], e["time"] or ""))
        self._save()
        return valid

    def remove(self, event_id: str) -> bool:
        before = len(self._events)
        self._events = [e for e in self._events if e["id"] != event_id]
        if len(self._events) == before:
            return False
        self._save()
        return True

    # -------------------------------------------------------------- NSE
    async def refresh_nse(self, symbols: Iterable[str], today: date) -> None:
        """Pull heavyweight board-meeting / results dates from NSE once per day (date only)."""
        if self._nse_day == today.isoformat() or time.monotonic() < self._nse_retry_at:
            return
        wanted = {s.upper() for s in symbols}
        try:
            async with httpx.AsyncClient(headers=_HEADERS, timeout=15, follow_redirects=True) as client:
                await client.get(NSE_HOME)
                resp = await client.get(NSE_EVENTS_API)
                resp.raise_for_status()
                rows = resp.json()
        except (httpx.HTTPError, ValueError) as exc:
            # Called from the signal loop: back off so a blocked NSE site neither slows ticks nor floods alerts.
            self._nse_retry_at = time.monotonic() + NSE_RETRY_SECONDS
            self._nse_error = f"NSE event calendar unavailable: {exc}"
            if self._nse_warned_day != today.isoformat():
                self._nse_warned_day = today.isoformat()
                logger.warning(f"{self._nse_error} (retry every {NSE_RETRY_SECONDS // 60} min, informational only)")
            else:
                logger.info(self._nse_error)
            return
        events: List[Dict[str, Any]] = []
        for row in rows if isinstance(rows, list) else []:
            symbol = str(row.get("symbol") or "").upper()
            if symbol not in wanted:
                continue
            try:
                day = datetime.strptime(str(row.get("date")), "%d-%b-%Y").date()
            except ValueError:
                continue
            if day < today or day > today + timedelta(days=60):
                continue
            purpose = str(row.get("purpose") or row.get("bm_desc") or "Board meeting")[:80]
            events.append({"id": f"nse-{symbol}-{day.isoformat()}", "date": day.isoformat(), "time": None,
                           "name": f"{symbol}: {purpose}", "impact": "medium", "source": "nse"})
        self._nse_events = sorted(events, key=lambda e: e["date"])
        self._nse_day = today.isoformat()
        self._nse_error = None

    async def force_refresh_nse(self, symbols: Iterable[str], today: date) -> Optional[str]:
        """Morning check: fetch now (ignoring today's cache/back-off); returns the error, if any."""
        self._nse_day, self._nse_retry_at = None, 0.0
        await self.refresh_nse(symbols, today)
        return self._nse_error

    # ------------------------------------------------------- ForexFactory
    def _load_ff(self) -> None:
        try:
            with open(self.ff_path, "r", encoding="utf-8") as fh:
                rows = json.load(fh).get("events", [])
        except (OSError, ValueError, AttributeError):
            return
        self._ff_events = [e for e in (_valid_event(r) for r in rows if isinstance(r, dict)) if e]

    @staticmethod
    def parse_ff(rows: Any) -> List[Dict[str, Any]]:
        events: List[Dict[str, Any]] = []
        for row in rows if isinstance(rows, list) else []:
            if not isinstance(row, dict) or row.get("impact") != "High" or row.get("country") not in FF_CURRENCIES:
                continue
            try:
                at = datetime.fromisoformat(str(row.get("date"))).astimezone(IST)
            except ValueError:
                continue
            title = str(row.get("title") or "").strip()[:80]
            ev = _valid_event({"id": f"ff-{at:%Y%m%d%H%M}-{re.sub(r'[^A-Za-z0-9]+', '', title)[:24]}",
                               "date": at.date().isoformat(), "time": at.strftime("%H:%M"),
                               "name": f"{row['country']} {title}", "impact": "high", "source": "ff"})
            if ev:
                events.append(ev)
        return sorted(events, key=lambda e: (e["date"], e["time"]))

    async def refresh_ff(self) -> Tuple[int, Optional[str]]:
        """Fetch this week's high-impact USD/INR events; returns (count, error)."""
        try:
            async with httpx.AsyncClient(headers=_HEADERS, timeout=15, follow_redirects=True) as client:
                resp = await client.get(FF_URL)
                resp.raise_for_status()
                events = self.parse_ff(resp.json())
        except (httpx.HTTPError, ValueError) as exc:
            return len(self._ff_events), f"ForexFactory calendar unavailable: {exc}"
        self._ff_events = events
        try:
            tmp = self.ff_path + ".tmp"
            os.makedirs(os.path.dirname(self.ff_path), exist_ok=True)
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump({"fetchedAt": datetime.now(IST).isoformat(timespec="seconds"), "events": events}, fh,
                          indent=2)
            os.replace(tmp, self.ff_path)
        except OSError as exc:
            logger.warning("ForexFactory cache not saved: %s", exc)
        return len(events), None

    # ------------------------------------------------------------ freeze
    def events(self) -> List[Dict[str, Any]]:
        return sorted(self._events + self._nse_events + self._ff_events, key=lambda e: (e["date"], e["time"] or ""))

    def in_market_hours(self, ev: Dict[str, Any]) -> bool:
        """A timed event whose freeze window overlaps 09:15-15:30 (only those can block entries)."""
        at = datetime.fromisoformat(f"{ev['date']}T{ev['time']}")
        window = timedelta(minutes=self.window_minutes)
        open_, close = at.replace(hour=MARKET_OPEN[0], minute=MARKET_OPEN[1]), \
            at.replace(hour=MARKET_CLOSE[0], minute=MARKET_CLOSE[1])
        return at + window >= open_ and at - window <= close

    def is_news_freeze_active(self, now: datetime) -> Tuple[bool, Optional[str]]:
        """True with the event name when ``now`` is within +/- window of a timed event today."""
        today = now.date().isoformat()
        window = timedelta(minutes=self.window_minutes)
        naive_now = now.replace(tzinfo=None)
        for ev in self.events():
            if ev["date"] != today:
                continue
            if ev["time"] is None:
                if self.block_untimed:
                    return True, f"{ev['name']} (all day)"
                continue
            at = datetime.fromisoformat(f"{ev['date']}T{ev['time']}")
            if at - window <= naive_now <= at + window:
                return True, ev["name"]
        return False, None

    def day_brief(self, day: date) -> str:
        """Morning Telegram text: today's events and their freeze windows, or that there is no news."""
        events = [e for e in self.events() if e["date"] == day.isoformat()]
        head = f"📰 News {day.strftime('%d-%b %a')}"
        timed = [e for e in events if e["time"] and self.in_market_hours(e)]
        if not timed and not any(not e["time"] and self.block_untimed for e in events):
            head += ": Today no news in market hours - no freeze, Algo 2 trades as normal."
            if not events:
                return head
            lines = [head]
        else:
            lines = [f"{head}: {len(events)} event(s)"]
        window = timedelta(minutes=self.window_minutes)
        for ev in events:
            if ev["time"] and self.in_market_hours(ev):
                at = datetime.fromisoformat(f"{ev['date']}T{ev['time']}")
                lines.append(f"• {ev['time']} {ev['name']} -> freeze {at - window:%H:%M}-{at + window:%H:%M}, "
                             "no new entries (exits run as normal)")
            elif ev["time"]:
                lines.append(f"• {ev['time']} {ev['name']} (outside market hours: info only)")
            else:
                lines.append(f"• {ev['name']} (no time: {'frozen all day' if self.block_untimed else 'info only'})")
        return "\n".join(lines)

    def status(self, now: datetime) -> Dict[str, Any]:
        active, name = self.is_news_freeze_active(now)
        today = now.date().isoformat()
        return {
            "freezeActive": active,
            "freezeEvent": name,
            "windowMinutes": self.window_minutes,
            "blockUntimed": self.block_untimed,
            "today": [e for e in self.events() if e["date"] == today],
            "upcoming": [e for e in self.events() if e["date"] >= today][:40],
            "nseError": self._nse_error,
            "nseRefreshedFor": self._nse_day,
        }
