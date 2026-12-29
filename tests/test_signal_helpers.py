from __future__ import annotations

from contextlib import closing
from datetime import datetime
import json
import os
import sqlite3
import tempfile
import unittest
from unittest import mock
from urllib.error import HTTPError
from pathlib import Path
from zoneinfo import ZoneInfo

import refresh_fund_signals as signals
from tests.support import temporary_fixture


class FakeResponse:
    """Minimal urlopen() stand-in: JSON body, content-type header, context manager."""

    def __init__(self, payload: dict):
        self.body = json.dumps(payload).encode("utf-8")

    class headers:  # noqa: N801 - mimics email.message.Message
        @staticmethod
        def get(_name: str) -> None:
            return None

        @staticmethod
        def get_content_type() -> str:
            return "application/json"

    def read(self, limit: int) -> bytes:
        return self.body[:limit]

    def __enter__(self) -> "FakeResponse":
        return self

    def __exit__(self, *_exc) -> None:
        return None


class SignalHelperTests(unittest.TestCase):
    def test_close_and_split_factor_validation(self) -> None:
        self.assertEqual(signals.parse_close("$1,234.50"), 1234.5)
        self.assertIsNone(signals.parse_close("N/A"))
        self.assertEqual(signals.closest_split_factor(9.98), 10.0)
        self.assertEqual(signals.closest_split_factor(0.101), 0.1)
        self.assertEqual(signals.closest_split_factor(1.02), 1.0)
        self.assertIsNone(signals.closest_split_factor(0.001))
        self.assertIsNone(signals.closest_split_factor(1.28))

    def test_completed_market_date_is_post_close_and_weekend_aware(self) -> None:
        eastern = ZoneInfo("America/New_York")
        before_close = datetime(2026, 8, 17, 16, 30, tzinfo=eastern)
        after_close = datetime(2026, 8, 17, 18, 0, tzinfo=eastern)
        self.assertEqual(signals.completed_market_date(before_close).isoformat(), "2026-08-14")
        self.assertEqual(signals.completed_market_date(after_close).isoformat(), "2026-08-17")

    def test_history_urls_try_stocks_then_etf_with_dot_class_symbols(self) -> None:
        urls = signals.history_urls("BRK/B", "2026-08-17", "2026-08-26")
        self.assertEqual(urls, [
            "https://api.nasdaq.com/api/quote/BRK.B/historical"
            "?assetclass=stocks&fromdate=2026-08-17&todate=2026-08-26&limit=5000",
            "https://api.nasdaq.com/api/quote/BRK.B/historical"
            "?assetclass=etf&fromdate=2026-08-17&todate=2026-08-26&limit=5000",
        ])
        self.assertEqual([url.count("assetclass=stocks") for url in urls], [1, 0])
        self.assertEqual(signals.nasdaq_symbol("BRK/B"), "BRK.B")
        for bad in ("", "brk/b", "A B", "X" * 33, "A/B/C%"):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "Unsupported Nasdaq symbol"):
                signals.history_urls(bad, "2026-08-17", "2026-08-26")

    def test_fetch_history_falls_back_to_etf_on_non_success_status(self) -> None:
        requested: list[str] = []

        def fake_urlopen(request, timeout=None):
            requested.append(request.full_url)
            if "assetclass=stocks" in request.full_url:
                return FakeResponse({"data": None, "status": {"rCode": 400, "bCodeMessage": [{"errorMessage": "Symbol not exists."}]}})
            return FakeResponse({"data": {"tradesTable": {"rows": [
                {"date": "08/26/2026", "close": "$766.08"},
                {"date": "08/25/2026", "close": "$770.10"},
                {"date": "08/10/2026", "close": "$1.00"},
                {"date": "bad", "close": "$1.00"},
                {"date": "08/24/2026", "close": "N/A"},
            ]}}, "status": {"rCode": 200}})

        with mock.patch.object(signals, "urlopen", fake_urlopen), mock.patch.object(signals.time, "sleep"):
            rows = signals.fetch_history("SPY", "2026-08-17", "2026-08-26", retries=1)
        self.assertEqual(rows, [("2026-08-25", 770.1), ("2026-08-26", 766.08)])
        self.assertEqual([url.split("assetclass=")[1].split("&")[0] for url in requested], ["stocks", "etf"])

    def test_fetch_history_does_not_try_etf_after_network_error(self) -> None:
        requested: list[str] = []

        def failing_urlopen(request, timeout=None):
            requested.append(request.full_url)
            raise OSError("connection reset")

        with mock.patch.object(signals, "urlopen", failing_urlopen), mock.patch.object(signals.time, "sleep") as sleep:
            with self.assertRaisesRegex(RuntimeError, "AAPL: connection reset"):
                signals.fetch_history("AAPL", "2026-08-17", "2026-08-26", retries=2)
        self.assertEqual([url.count("assetclass=stocks") for url in requested], [1, 1])
        self.assertEqual(sleep.call_count, 1)

    def test_definite_answers_are_not_retried(self) -> None:
        unknown = FakeResponse({"data": None, "status": {
            "rCode": 400, "bCodeMessage": [{"code": 1001, "errorMessage": "Symbol not exists."}]}})
        with mock.patch.object(signals, "urlopen", return_value=unknown) as urlopen:
            with self.assertRaisesRegex(RuntimeError, "not listed"):
                signals.fetch_history("AASP", "2026-08-17", "2026-08-26")
        self.assertEqual(urlopen.call_count, 2)
        for code in (403, 429):
            refuse = mock.Mock(side_effect=HTTPError("url", code, "refused", {}, None))
            with self.subTest(code=code), mock.patch.object(signals, "urlopen", refuse):
                with self.assertRaises(signals.SourceBlocked):
                    signals.fetch_history("AAPL", "2026-08-17", "2026-08-26")
                self.assertEqual(refuse.call_count, 1)

    def test_fetch_pauses_while_everything_is_refused(self) -> None:
        blocked = signals.SourceBlocked("refused")
        rows = [("2026-08-26", 1.0)]
        with mock.patch.object(signals.time, "sleep") as sleep, mock.patch("builtins.print"):
            # The probe is refused too, so the symbol is tried again after a pause.
            with mock.patch.object(signals, "fetch_history", side_effect=[blocked, blocked, rows]):
                self.assertEqual(signals.fetch_patiently("MSFT", "a", "b", "AAPL"), rows)
            self.assertEqual([call.args[0] for call in sleep.call_args_list], [signals.BLOCK_PAUSES[0]])
            sleep.reset_mock()
            # The probe answers, so only this symbol is refused.
            with mock.patch.object(signals, "fetch_history", side_effect=[blocked, rows]):
                with self.assertRaisesRegex(RuntimeError, "refused"):
                    signals.fetch_patiently("MSFT", "a", "b", "AAPL")
            sleep.assert_not_called()
            with mock.patch.object(signals, "fetch_history", side_effect=blocked):
                with self.assertRaises(signals.SourceBlocked):
                    signals.fetch_patiently("MSFT", "a", "b", "AAPL")
            self.assertEqual([call.args[0] for call in sleep.call_args_list], list(signals.BLOCK_PAUSES))

    def test_refresh_resumes_and_never_replaces_a_fuller_cache(self) -> None:
        available = {"AAPL", "MSFT"}
        last, fetched = "2026-08-25", []

        def fetch(ticker, start, _end, retries=3):
            if ticker not in available:
                raise RuntimeError(f"{ticker}: unavailable")
            if start == "2025-06-30":  # the fixture's first period, not the mark-date probe
                fetched.append(ticker)
            return [(last, 100.0)]

        with temporary_fixture() as database, tempfile.TemporaryDirectory() as directory:
            cache = Path(directory) / "prices.sqlite"

            def refresh():
                fetched.clear()
                return signals.refresh_prices(database, cache, {})

            with (mock.patch.object(signals, "fetch_history", fetch),
                  mock.patch.object(signals.time, "sleep"), mock.patch("builtins.print")):
                self.assertEqual(refresh(), (last, 4, 2))
                available |= {"NVDA", "TSLA"}
                self.assertEqual(refresh(), (last, 4, 4))
                self.assertEqual(fetched, ["NVDA", "TSLA"])
                # A new close fetches everything again, and a thin result is rejected.
                last = "2026-08-26"
                available -= {"NVDA"}
                before = cache.read_bytes()
                with self.assertRaisesRegex(ValueError, "keeping the cache"):
                    refresh()
                self.assertEqual(fetched, ["AAPL", "MSFT", "TSLA"])
                self.assertEqual(cache.read_bytes(), before)
                self.assertEqual(list(Path(directory).iterdir()), [cache])

    def test_price_targets_add_display_tier_tickers(self) -> None:
        with temporary_fixture() as database:
            with closing(sqlite3.connect(f"file:{database}?mode=ro", uri=True)) as con:
                symbols, earliest, display_count = signals.price_targets(con, {"037833100": "AAPL"})
            self.assertEqual(symbols, {"AAPL", "MSFT", "NVDA", "TSLA"})
            self.assertEqual(earliest, "2025-06-30")
            self.assertEqual(display_count, 4)
            with closing(sqlite3.connect(database)) as con:
                con.execute("UPDATE securities SET ticker='' WHERE id=4")
                con.execute("UPDATE securities SET ticker=' nvda ' WHERE id=3")
                con.commit()
            with closing(sqlite3.connect(f"file:{database}?mode=ro", uri=True)) as con:
                # Trusted symbols still come from the exact map even when the
                # displayed ticker differs; display-tier symbols are normalized.
                symbols, _, display_count = signals.price_targets(con, {"594918104": "MSFTX"})
            self.assertEqual(symbols, {"AAPL", "MSFT", "MSFTX", "NVDA"})
            self.assertEqual(display_count, 3)

    def test_only_exact_or_manual_ticker_mappings_are_trusted(self) -> None:
        payload = {
            "records": {
                "AAA": {"source": "openfigi", "ticker": " exact "},
                "BBB": {"source": "sec_name", "ticker": "GUESS"},
            },
            "manual_overrides": {"CCC": {"ticker": "manual"}},
        }
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "tickers.json"
            path.write_text(json.dumps(payload), encoding="utf-8")
            self.assertEqual(
                signals.trusted_ticker_map(path), {"AAA": "EXACT", "CCC": "MANUAL"}
            )

    def test_price_cache_reuse_and_mark_count_ignore_stale_symbols(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "prices.sqlite"
            with closing(sqlite3.connect(path)) as con:
                con.executescript(signals.PRICE_SCHEMA)
                con.execute("INSERT INTO metadata VALUES ('schema_version','1')")
                con.executemany(
                    "INSERT INTO bars VALUES (?,?,?)",
                    (
                        ("aapl", "2026-08-26", 100.0),
                        ("MSFT", "2026-08-26", 200.0),
                        ("STALE", "2026-08-26", 300.0),
                    ),
                )
                con.commit()
            self.assertTrue(signals.reusable_price_cache(path))

            with closing(sqlite3.connect(path)) as con:
                signals.set_requested_symbols(con, {"AAPL", "MSFT", "MISSING"})
                self.assertEqual(signals.requested_mark_count(con, "2026-08-26"), 2)

            prices = signals.PriceBook(path, {"AAPL"})
            self.assertEqual(prices.exact("AAPL", "2026-08-26"), 100.0)
            self.assertEqual(prices.exact(" aapl ", "2026-08-26"), 100.0)
            self.assertIsNone(prices.exact("MSFT", "2026-08-26"))

            invalid = Path(directory) / "invalid.sqlite"
            with closing(sqlite3.connect(invalid)) as con:
                con.execute("CREATE TABLE unrelated(value TEXT)")
            self.assertFalse(signals.reusable_price_cache(invalid))

    def test_signal_output_paths_reject_hard_link_aliases(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            database = root / "main.sqlite"
            database.write_bytes(b"placeholder")
            alias = root / "prices.sqlite"
            os.link(database, alias)
            with self.assertRaisesRegex(ValueError, "different paths"):
                signals.validate_distinct_paths(
                    {
                        "--database": database,
                        "--price-cache": alias,
                        "--output": root / "signals.sqlite",
                    }
                )
            price_cache = root / "prices.sqlite"
            with self.assertRaisesRegex(ValueError, "different paths"):
                signals.validate_distinct_paths(
                    {
                        "--database": database,
                        "--price-cache": price_cache,
                        "--output": root / "prices.sqlite.lock",
                        "--price-cache lock": price_cache.with_suffix(".sqlite.lock"),
                    }
                )

    def test_signal_lock_fails_fast_when_already_held(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "signals.sqlite.lock"
            with mock.patch.object(signals.fcntl, "flock", side_effect=BlockingIOError):
                with self.assertRaisesRegex(SystemExit, "Another refresh holds the lock"):
                    with signals.exclusive_lock(path):
                        self.fail("a contended lock must not enter the critical section")


if __name__ == "__main__":
    unittest.main()
