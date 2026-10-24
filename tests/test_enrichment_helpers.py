from __future__ import annotations

import argparse
from contextlib import closing, redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest

import enrich_tickers


class EnrichmentCacheTests(unittest.TestCase):
    def test_legacy_cache_is_normalized_without_blank_mappings(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "tickers.json"
            path.write_text(
                json.dumps({
                    "tickers": {" abc123456 ": " xyz ", "bad": "", "spaces": "   "},
                    "manual_overrides": {"DEF123456": {"ticker": "MANUAL"}},
                }),
                encoding="utf-8",
            )
            cache = enrich_tickers.load_cache(path)
            enrich_tickers.sync_cache(cache)
            self.assertEqual(
                cache["tickers"], {"ABC123456": "XYZ", "DEF123456": "MANUAL"}
            )

    def test_structured_cache_rejects_non_object_sections_and_records(self) -> None:
        bad_payloads = (
            {"version": 1, "records": {"ABC123456": "XYZ"}},
            {"version": 1, "records": {}, "sources": []},
            {"version": 1, "records": {}, "stats": []},
            {"version": 1, "records": {}, "manual_overrides": {"ABC123456": "XYZ"}},
        )
        for payload in bad_payloads:
            with self.subTest(payload=payload), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "tickers.json"
                path.write_text(json.dumps(payload), encoding="utf-8")
                with self.assertRaises(enrich_tickers.EnrichmentError):
                    enrich_tickers.load_cache(path)

    def test_atomic_json_write_replaces_complete_document(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "tickers.json"
            path.write_text("old", encoding="utf-8")
            enrich_tickers.atomic_write_json(path, {"tickers": {"ABC123456": "XYZ"}})
            self.assertEqual(
                json.loads(path.read_text(encoding="utf-8")),
                {"tickers": {"ABC123456": "XYZ"}},
            )
            self.assertEqual(list(Path(directory).glob("*.tmp")), [])


class EnrichmentDatabaseTests(unittest.TestCase):
    def test_database_update_is_fill_only(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "fixture.sqlite"
            with closing(sqlite3.connect(path)) as con:
                con.execute("CREATE TABLE securities(cusip TEXT PRIMARY KEY,ticker TEXT)")
                con.executemany(
                    "INSERT INTO securities VALUES (?,?)",
                    (("ABC123456", ""), ("DEF123456", "KEEP")),
                )
                con.commit()
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                enrich_tickers.update_database(
                    path,
                    {"ABC123456": "FILL", "DEF123456": "REPLACE", "MISSING12": "NOPE"},
                    dry_run=False,
                )
            with closing(sqlite3.connect(path)) as con:
                self.assertEqual(
                    dict(con.execute("SELECT cusip,ticker FROM securities")),
                    {"ABC123456": "FILL", "DEF123456": "KEEP"},
                )

    def test_writable_connect_never_creates_a_missing_database(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "missing.sqlite"
            with self.assertRaisesRegex(enrich_tickers.EnrichmentError, "not found"):
                enrich_tickers.connect_database(path, writable=True)
            self.assertFalse(path.exists())

    def test_runtime_paths_reject_aliases_and_hard_links(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            database = root / "database"
            database.write_bytes(b"placeholder")
            alias = root / "alias"
            os.link(database, alias)
            args = argparse.Namespace(
                db=database,
                cache=alias,
                sec_cache=root / "sec.json",
                skip_sec=True,
                dry_run=False,
            )
            with self.assertRaisesRegex(enrich_tickers.EnrichmentError, "different paths"):
                enrich_tickers.validate_runtime_paths(args)

            args.db = root / ".tickers.json.lock"
            args.cache = root / "tickers.json"
            with self.assertRaisesRegex(enrich_tickers.EnrichmentError, "different paths"):
                enrich_tickers.validate_runtime_paths(args)


if __name__ == "__main__":
    unittest.main()
