import asyncio
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import AsyncMock, patch

from app import morning_check as mc
from app.algo2.news_events import NewsEventFetcher
from app.morning_check import IST, MorningCheck


def at(day: str, hm: str) -> datetime:
    return datetime.fromisoformat(f"{day}T{hm}:00").replace(tzinfo=IST)


class MorningCheckTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.news = NewsEventFetcher(self.tmp.name)
        self.check = MorningCheck(Path(self.tmp.name) / "morning.json", news=self.news)
        tokens = patch.object(mc, "token_lines", return_value=["✅ master: valid till 05-Jan 18:00 (9.2h)"])
        tokens.start()
        self.addCleanup(tokens.stop)

    def run_ticks(self, day, times, results):
        sent = []

        async def fake_checks(now):
            self.check.results, self.check.check_day, self.check.checked_at = results, now.date().isoformat(), \
                now.strftime("%H:%M:%S")
            return results

        with patch.object(self.check, "run_checks", AsyncMock(side_effect=fake_checks)) as checks, \
                patch.object(self.check, "send_report", side_effect=lambda now: (
                    sent.append(self.check.report(now)), setattr(self.check, "report_day", now.date().isoformat()))):
            for hm in times:
                asyncio.run(self.check.tick(at(day, hm)))
        return checks.await_count, sent

    def test_checks_at_0830_and_reports_once_at_0850_only(self):
        ok = [("Dhan API master", True, "profile ok"), ("Yahoo Finance", True, "HTTP 200")]
        runs, sent = self.run_ticks("2027-01-05", ["08:29", "08:30", "08:40", "08:50", "08:51", "09:20"], ok)
        self.assertEqual(runs, 1)
        self.assertEqual(len(sent), 1)
        self.assertIn("✅ All OK: 2 services/URLs reachable", sent[0])
        self.assertIn("Algo 2 arms at 09:00", sent[0])
        self.assertIn("Today no news in market hours", sent[0])

    def test_late_start_checks_and_reports_at_once_but_never_after_0915(self):
        runs, sent = self.run_ticks("2027-01-05", ["09:05"], [])
        self.assertEqual((runs, len(sent)), (1, 1))
        runs, sent = self.run_ticks("2027-01-06", ["09:15", "10:00"], [])
        self.assertEqual((runs, sent), (0, []))

    def test_failures_are_listed_and_weekend_says_no_trading(self):
        results = [("Dhan API master", False, "DH-901: Invalid token"), ("NSE website", False, "HTTP 403"),
                   ("Yahoo Finance", True, "HTTP 200")]
        _, sent = self.run_ticks("2027-01-09", ["08:50"], results)   # Saturday
        self.assertIn("🚨 2 of 3 NOT working:", sent[0])
        self.assertIn("• Dhan API master: DH-901: Invalid token", sent[0])
        self.assertIn("• NSE website: HTTP 403", sent[0])
        self.assertNotIn("Yahoo", sent[0])
        self.assertIn("No trading today", sent[0])

    def test_report_goes_to_telegram_as_one_message_with_level_from_failures(self):
        self.check.results = [("Dhan API child", False, "timeout")]
        with self.assertLogs("dhan.morning", level="INFO") as logs:
            self.check.send_report(at("2027-01-05", "08:50"))
        record = logs.records[0]
        self.assertEqual((record.telegram_event, record.telegram_level), ("algo_update", "error"))
        self.assertIn("\n", record.telegram_detail)
        self.assertEqual(MorningCheck(self.check.state_file, news=self.news).report_day, "2027-01-05")
    def test_rss_is_one_check_that_passes_while_any_feed_works(self):
        from app.news import DEFAULT_FEEDS
        self.news.force_refresh_nse = AsyncMock(return_value=None)
        self.news.refresh_ff = AsyncMock(return_value=(2, None))
        feed = {"items": [{"title": "RBI hikes", "source": DEFAULT_FEEDS[0][0], "sentiment": {"impact": "high"}}]}
        with patch("app.news.fetch_news", AsyncMock(return_value=feed)):
            probes = asyncio.run(self.check._fetch_news(at("2027-01-05", "08:35").date()))
        self.assertIn(("RSS headlines", True, f"1/{len(DEFAULT_FEEDS)} feeds"), probes)
        self.assertEqual(self.check.headlines, ["RBI hikes"])
        with patch("app.news.fetch_news", AsyncMock(return_value={"items": []})):
            probes = asyncio.run(self.check._fetch_news(at("2027-01-05", "08:35").date()))
        self.assertIn(("RSS headlines", False, f"0/{len(DEFAULT_FEEDS)} feeds"), probes)


if __name__ == "__main__":
    unittest.main()
