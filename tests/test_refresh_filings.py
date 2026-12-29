"""Offline tests for SEC publication discovery and the real ZIP-to-SQLite update path."""

from __future__ import annotations

import io
import json
import sqlite3
import tempfile
import unittest
import zipfile
from contextlib import closing, redirect_stdout
from functools import partial
from pathlib import Path
from unittest import mock

import build_database as builder
import refresh_filings as filings
import server


Q2 = "01jun2026-31aug2026_form13f.zip"
Q3 = "01sep2026-30nov2026_form13f.zip"
Q4 = "01dec2026-28feb2027_form13f.zip"


def listing(*names: str) -> bytes:
    return "".join(f'<a href="/files/data/{name}" download>13F</a>' for name in names).encode()


def archive(period: str, filing_date: str, cusip: str = "037833100") -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as z:
        def table(name, fields, rows):
            z.writestr(name + ".tsv", "ACCESSION_NUMBER\t" + fields + "\n" + "".join(
                f"{period}-{i}\t{rows(i)}\n" for i in range(1, 21)
            ))

        table("SUBMISSION", "CIK\tPERIODOFREPORT\tFILING_DATE\tSUBMISSIONTYPE",
              lambda i: f"{i}\t{period}\t{filing_date}\t13F-HR")
        table("COVERPAGE", "REPORTTYPE", lambda i: "13F HOLDINGS REPORT")
        table("SUMMARYPAGE", "TABLEENTRYTOTAL\tTABLEVALUETOTAL", lambda i: "1\t100")
        table("INFOTABLE", "CUSIP\tNAMEOFISSUER\tTITLEOFCLASS\tFIGI\tPUTCALL\tSSHPRNAMTTYPE\tSSHPRNAMT\tVALUE",
              lambda i: f"{cusip}\tTEST\tCOM\t\t\tSH\t1\t100")
    return buffer.getvalue()


class ReleaseTests(unittest.TestCase):
    def test_window_and_legacy_formats(self):
        for name, expected in [
            ("2023q2_form13f.zip", "2023-03-31"),
            ("01jan2024-29feb2024_form13f.zip", "2023-12-31"),
            (Q3, "2026-09-30"), (Q4, "2026-12-31"),
        ]:
            self.assertEqual(filings.report_date(name), expected)
        with self.assertRaises(ValueError):
            filings.report_date("../" + Q3)

    def test_sec_origin_deduplication_and_history_cutoff(self):
        data = listing(Q2, Q3, Q3, "2018q2_form13f.zip") + (
            f'<a href="https://www.sec.gov/files/{Q4}">Q4</a>'
            '<a href="//www.sec.gov.example.org/2027q2_form13f.zip">external</a>'
            '<a href="http://www.sec.gov/2027q3_form13f.zip">insecure</a>'
        ).encode()
        with mock.patch.object(filings, "fetch", return_value=io.BytesIO(data)):
            self.assertEqual(set(filings.releases("2026-06-30")), {Q2, Q3, Q4})

    def test_empty_listing_gaps_and_duplicate_quarters_fail(self):
        for data in (b"<html>blocked</html>", listing(Q2, Q4), listing(Q2, "2026q3_form13f.zip")):
            with self.subTest(data=data), mock.patch.object(filings, "fetch", return_value=io.BytesIO(data)):
                with self.assertRaises(ValueError):
                    filings.releases("2026-06-30")


class RefreshTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.directory = root / "archives"
        self.database = root / "data" / "13f.sqlite"
        self.enterContext(mock.patch.object(server, "ARCHIVE_DIR", self.directory))
        self.enterContext(mock.patch.object(server, "DB", self.database))
        self.enterContext(mock.patch.object(filings, "FIRST_REPORT", "2026-06-30"))
        # The loaders bind default paths on import. Point both the readers and the
        # end-of-build digest checks at isolated fixture inputs.
        for key, loader in [("STARRED_FUNDS", "load_starred_funds"), ("TICKER_MAP", "load_ticker_map_snapshot"),
                            ("MARKET_CAPS", "load_market_cap_snapshot"), ("SECTORS", "load_sector_snapshot"),
                            ("CUSIP_SUCCESSORS", "load_cusip_successors")]:
            path = root / (key + ".json")
            self.enterContext(mock.patch.object(builder, key, path))
            self.enterContext(mock.patch.object(server, key, path))
            self.enterContext(mock.patch.object(builder, loader, partial(getattr(builder, loader), path)))
        builder.TICKER_MAP.write_text(json.dumps({"037833100": "AAPL"}))
        builder.STARRED_FUNDS.write_text(json.dumps({"sources": [], "funds": [{"cik": i} for i in range(1, 21)]}))
        builder.CUSIP_SUCCESSORS.write_text(json.dumps({"successors": {}}))
        self.files = {Q2: archive("30-JUN-2026", "13-AUG-2026")}
        self.requests = []
        self.enterContext(mock.patch.object(filings, "fetch", self.fetch))
        self.output = self.enterContext(redirect_stdout(io.StringIO()))

    def fetch(self, url):
        self.requests.append(url)
        return io.BytesIO(listing(*self.files) if url == filings.INDEX_URL else self.files[url.split("/")[-1]])

    def test_check_then_bootstrap_update_and_repeat(self):
        filings.refresh(check=True)
        self.assertIn(Q2, self.output.getvalue())
        self.assertEqual(self.requests, [filings.INDEX_URL])
        self.assertFalse(self.directory.exists())
        self.assertFalse(self.database.parent.exists())
        filings.refresh()
        self.assertTrue(server.database_is_current())
        before = self.database.stat().st_ino
        self.files[Q3] = archive("30-SEP-2026", "12-NOV-2026")
        self.requests.clear()
        filings.refresh()
        self.assertEqual(self.requests, [filings.INDEX_URL, "https://www.sec.gov/files/data/" + Q3])
        self.assertNotEqual(before, self.database.stat().st_ino)
        previous = self.database.with_suffix(".previous.sqlite")
        self.assertEqual(previous.stat().st_ino, before)
        self.assertEqual(filings.snapshot(previous)[0], {Q2: "2026-06-30"})
        self.assertTrue(server.database_is_current())
        self.assertEqual(filings.snapshot(self.database)[0], {Q2: "2026-06-30", Q3: "2026-09-30"})
        self.requests.clear()
        self.output.seek(0)
        self.output.truncate()
        with mock.patch.object(builder, "build") as build:
            filings.refresh(quiet=True)
            build.assert_not_called()
        self.assertEqual(self.requests, [filings.INDEX_URL])
        self.assertEqual(self.output.getvalue(), "")

    def test_failed_updates_preserve_snapshot_and_do_not_install_bad_zip(self):
        filings.refresh()
        original = self.database.read_bytes()
        for data, error in [
            (b"interrupted transfer", zipfile.BadZipFile),
            (archive("31-DEC-2026", "10-FEB-2027"), ValueError),
            (archive("30-SEP-2026", "12-NOV-2026", "UNMAPPED"), ValueError),
        ]:
            with self.subTest(error=error):
                self.files[Q3] = data
                with self.assertRaises(error):
                    filings.refresh()
                self.assertEqual(self.database.read_bytes(), original)
                self.assertEqual(list(self.directory.iterdir()), [self.directory / Q2])

    def test_restores_missing_cache_only_from_identical_history(self):
        filings.refresh()
        (self.directory / Q2).unlink()
        self.files[Q3] = archive("30-SEP-2026", "12-NOV-2026")
        historical = self.files[Q2]
        self.files[Q2] = b"unexpected revision"
        with self.assertRaisesRegex(ValueError, "Previously imported"):
            filings.refresh()
        self.assertEqual(filings.snapshot(self.database)[0], {Q2: "2026-06-30"})
        self.files[Q2] = historical
        filings.refresh()
        self.assertTrue(server.database_is_current())

    def test_replaced_cusip_stays_one_security(self):
        """An issuer's new CUSIP is not a new holding, a new holder, or a lost position."""
        def rollup():
            filings.refresh()
            with closing(sqlite3.connect(self.database)) as con:
                return con.execute("""SELECT w.period_id,s.cusip,s.ticker,w.holder_count,w.new_holder_count
                    FROM security_weight_stats w JOIN securities s ON s.id=w.security_id
                    ORDER BY w.period_id,s.cusip""").fetchall()

        self.files[Q3] = archive("30-SEP-2026", "12-NOV-2026", "30233Q108")
        builder.TICKER_MAP.write_text(json.dumps({"037833100": "OLD", "30233Q108": "NEW"}))
        self.assertEqual(rollup(), [(1, "037833100", "OLD", 20, 0), (2, "30233Q108", "NEW", 20, 20)])
        self.database.unlink()
        builder.CUSIP_SUCCESSORS.write_text(json.dumps(
            {"successors": {"037833100": {"cusip": "30233Q108"}}}))
        self.assertEqual(rollup(), [(1, "30233Q108", "NEW", 20, 0), (2, "30233Q108", "NEW", 20, 0)])
        self.assertTrue(server.database_is_current())
        # Without its own mapping the current CUSIP inherits the ticker of the one it replaced.
        self.database.unlink()
        builder.TICKER_MAP.write_text(json.dumps({"037833100": "OLD"}))
        self.assertEqual({row[2] for row in rollup()}, {"OLD"})

    def test_missing_successor_map_fails_instead_of_splitting_issuers(self):
        builder.CUSIP_SUCCESSORS.unlink()
        with self.assertRaisesRegex(ValueError, "CUSIP successor map"):
            filings.refresh()
        self.assertFalse(self.database.exists())

    def test_concurrent_refresh_cannot_publish(self):
        self.database.parent.mkdir()
        with builder.destination_build_lock(self.database):
            with self.assertRaisesRegex(SystemExit, "already running"):
                filings.refresh()
        self.assertFalse(self.requests)
