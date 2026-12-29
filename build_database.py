#!/usr/bin/env python3
"""Build a compact, amendment-aware multi-quarter Form 13F database."""

from __future__ import annotations

import argparse
import csv
from decimal import Decimal, InvalidOperation
import fcntl
import glob
import hashlib
import json
import math
import os
import sqlite3
import sys
import tempfile
import time
import zipfile
from collections import Counter, defaultdict
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DEFAULT_DB = ROOT / "data" / "13f.sqlite"
TICKER_MAP = ROOT / "data" / "cusip_tickers.json"
MARKET_CAPS = ROOT / "data" / "market_caps.json"
STARRED_FUNDS = ROOT / "data" / "starred_funds.json"
SECTORS = ROOT / "data" / "sectors.json"
CUSIP_SUCCESSORS = ROOT / "data" / "cusip_successors.json"
SCHEMA_VERSION = "11"

SCHEMA = """
PRAGMA journal_mode=OFF;
PRAGMA synchronous=OFF;
PRAGMA temp_store=MEMORY;
PRAGMA cache_size=-262144;
PRAGMA page_size=8192;

CREATE TABLE periods (
  id INTEGER PRIMARY KEY, label TEXT NOT NULL UNIQUE,
  period_date TEXT NOT NULL UNIQUE, source_archive TEXT NOT NULL
);
CREATE TABLE managers (
  id INTEGER PRIMARY KEY, cik TEXT NOT NULL UNIQUE,
  name TEXT NOT NULL, state_country TEXT NOT NULL DEFAULT '',
  starred INTEGER NOT NULL DEFAULT 0 CHECK (starred IN (0,1))
);
CREATE TABLE securities (
  id INTEGER PRIMARY KEY, cusip TEXT NOT NULL UNIQUE,
  issuer TEXT NOT NULL, class TEXT NOT NULL DEFAULT '', figi TEXT NOT NULL DEFAULT '',
  ticker TEXT NOT NULL DEFAULT ''
);
CREATE TABLE market_caps (
  ticker TEXT PRIMARY KEY COLLATE NOCASE,
  market_cap INTEGER NOT NULL CHECK (market_cap > 0)
) WITHOUT ROWID;
CREATE TABLE manager_periods (
  manager_id INTEGER NOT NULL, period_id INTEGER NOT NULL,
  accession TEXT NOT NULL, filing_date TEXT NOT NULL, filing_date_iso TEXT NOT NULL,
  source_archive TEXT NOT NULL, report_type TEXT NOT NULL,
  coverage_status TEXT NOT NULL, confidential_omitted INTEGER NOT NULL DEFAULT 0,
  part_count INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (manager_id, period_id)
) WITHOUT ROWID;
CREATE TABLE effective_filing_parts (
  manager_id INTEGER NOT NULL, period_id INTEGER NOT NULL,
  accession TEXT NOT NULL UNIQUE, part_type TEXT NOT NULL,
  PRIMARY KEY (manager_id, period_id, accession)
) WITHOUT ROWID;
CREATE TABLE positions (
  manager_id INTEGER NOT NULL, period_id INTEGER NOT NULL, security_id INTEGER NOT NULL,
  position_type INTEGER NOT NULL, shares_type INTEGER NOT NULL,
  value INTEGER NOT NULL, shares REAL,
  PRIMARY KEY (manager_id, period_id, security_id, position_type, shares_type)
) WITHOUT ROWID;
CREATE TABLE filing_part_stats (
  accession TEXT PRIMARY KEY, manager_id INTEGER NOT NULL, period_id INTEGER NOT NULL,
  reported_entry_count INTEGER, reported_value INTEGER,
  observed_entry_count INTEGER NOT NULL, observed_value INTEGER NOT NULL,
  entry_count_matches INTEGER CHECK (entry_count_matches IN (0,1)),
  value_matches INTEGER CHECK (value_matches IN (0,1)),
  has_discrepancy INTEGER NOT NULL CHECK (has_discrepancy IN (0,1))
) WITHOUT ROWID;
CREATE TABLE manager_period_stats (
  manager_id INTEGER NOT NULL, period_id INTEGER NOT NULL,
  position_count INTEGER NOT NULL, security_count INTEGER NOT NULL,
  total_value INTEGER NOT NULL,
  PRIMARY KEY (manager_id, period_id)
) WITHOUT ROWID;
CREATE TABLE security_period_stats (
  period_id INTEGER NOT NULL, security_id INTEGER NOT NULL,
  position_count INTEGER NOT NULL, manager_count INTEGER NOT NULL,
  total_value INTEGER NOT NULL,
  PRIMARY KEY (period_id, security_id)
) WITHOUT ROWID;
CREATE TABLE period_stats (
  period_id INTEGER PRIMARY KEY,
  position_count INTEGER NOT NULL, total_value INTEGER NOT NULL,
  position_manager_count INTEGER NOT NULL, security_count INTEGER NOT NULL,
  manager_period_count INTEGER NOT NULL, complete_manager_count INTEGER NOT NULL,
  partial_manager_count INTEGER NOT NULL, inferred_manager_count INTEGER NOT NULL,
  notice_manager_count INTEGER NOT NULL
) WITHOUT ROWID;
CREATE TABLE stock_changes (
  current_period_id INTEGER NOT NULL, previous_period_id INTEGER NOT NULL,
  security_id INTEGER NOT NULL, position_type INTEGER NOT NULL,
  comparable_funds INTEGER NOT NULL, adding_funds INTEGER NOT NULL,
  cutting_funds INTEGER NOT NULL, net_add INTEGER NOT NULL,
  current_funds INTEGER NOT NULL, previous_funds INTEGER NOT NULL,
  net_units REAL NOT NULL, current_value INTEGER NOT NULL, value_change INTEGER NOT NULL,
  PRIMARY KEY (current_period_id,position_type,security_id)
) WITHOUT ROWID;
CREATE TABLE period_change_totals (
  current_period_id INTEGER PRIMARY KEY, previous_period_id INTEGER NOT NULL,
  current_value INTEGER NOT NULL, previous_value INTEGER NOT NULL
) WITHOUT ROWID;
CREATE TABLE sectors (
  ticker TEXT PRIMARY KEY COLLATE NOCASE,
  sector TEXT NOT NULL DEFAULT '',
  name TEXT NOT NULL DEFAULT ''
) WITHOUT ROWID;
CREATE TABLE dashboard_period_stats (
  period_id INTEGER PRIMARY KEY, previous_period_id INTEGER,
  weight_manager_count INTEGER NOT NULL CHECK (weight_manager_count >= 0),
  comparable_manager_count INTEGER NOT NULL CHECK (comparable_manager_count >= 0)
) WITHOUT ROWID;
CREATE TABLE security_weight_stats (
  period_id INTEGER NOT NULL, security_id INTEGER NOT NULL,
  holder_count INTEGER NOT NULL CHECK (holder_count > 0),
  weight_sum REAL NOT NULL CHECK (weight_sum >= 0),
  avg_weight REAL NOT NULL CHECK (avg_weight >= 0),
  new_holder_count INTEGER NOT NULL CHECK (new_holder_count >= 0),
  PRIMARY KEY (period_id, security_id)
) WITHOUT ROWID;
-- Replaced CUSIPs whose rows were loaded under the current CUSIP (data/cusip_successors.json).
CREATE TABLE cusip_successors (
  old_cusip TEXT PRIMARY KEY, cusip TEXT NOT NULL CHECK (cusip<>old_cusip)
) WITHOUT ROWID;
CREATE TABLE metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL) WITHOUT ROWID;
"""

# Dashboard weight universe for one period: managers with a COMPLETE filing and
# a positive reported total.  Manager weight = type-0 value / full reported
# 13F total (options included); avg_weight is equal-weighted across the whole
# universe (non-holders contribute 0) and stored in percent.
DASHBOARD_WEIGHT_UNIVERSE_SQL = """SELECT mp.manager_id,s.total_value
  FROM manager_periods mp JOIN manager_period_stats s
    ON s.manager_id=mp.manager_id AND s.period_id=mp.period_id
  WHERE mp.period_id=:q AND mp.coverage_status='COMPLETE' AND s.total_value>0"""
DASHBOARD_WEIGHT_STATS_SQL = f"""WITH universe AS ({DASHBOARD_WEIGHT_UNIVERSE_SQL}),
  w AS (
    SELECT p.security_id,p.manager_id,sum(p.value)*1.0/u.total_value AS weight
    FROM positions p JOIN universe u ON u.manager_id=p.manager_id
    WHERE p.period_id=:q AND p.position_type=0 GROUP BY p.security_id,p.manager_id)
  SELECT security_id,count(*) holder_count,sum(weight) weight_sum,
    100.0*sum(weight)/:n avg_weight
  FROM w GROUP BY security_id"""
# Managers with COMPLETE filings on both sides of the adjacent pair; a manager
# holds a security when it has any type-0 row for it (options never count).
# The prior-quarter check is a NOT EXISTS probe on the positions primary key so
# the plan stays index-backed even before ANALYZE has run (a materialized
# LEFT JOIN degraded to an unindexed nested loop during the build).
DASHBOARD_COMPARABLE_SQL = """SELECT a.manager_id FROM manager_periods a
  JOIN manager_periods b ON b.manager_id=a.manager_id
  WHERE a.period_id=:q AND b.period_id=:v
    AND a.coverage_status='COMPLETE' AND b.coverage_status='COMPLETE'"""
DASHBOARD_NEW_HOLDER_SQL = f"""WITH comparable AS ({DASHBOARD_COMPARABLE_SQL}),
  cur AS (SELECT DISTINCT p.manager_id,p.security_id FROM positions p
    JOIN comparable c ON c.manager_id=p.manager_id
    WHERE p.period_id=:q AND p.position_type=0)
  SELECT cur.security_id,count(*) new_holder_count FROM cur
  WHERE NOT EXISTS (SELECT 1 FROM positions v
    WHERE v.manager_id=cur.manager_id AND v.period_id=:v
      AND v.security_id=cur.security_id AND v.position_type=0)
  GROUP BY cur.security_id"""

POSITION_UPSERT_SQL = """INSERT INTO positions
  (manager_id,period_id,security_id,position_type,shares_type,value,shares)
  VALUES (?,?,?,?,?,?,?)
  ON CONFLICT(manager_id,period_id,security_id,position_type,shares_type) DO UPDATE SET
    value=positions.value+excluded.value,
    shares=CASE
      WHEN positions.shares IS NULL OR excluded.shares IS NULL THEN NULL
      ELSE positions.shares+excluded.shares
    END"""


def date_iso(value: str) -> str:
    return datetime.strptime(value, "%d-%b-%Y").strftime("%Y-%m-%d")


def integer(value: str | None) -> int | None:
    if value is None or not value.strip():
        return None
    try:
        parsed = Decimal(value)
    except InvalidOperation as exc:
        raise ValueError("Invalid integer value in source data") from exc
    if not parsed.is_finite() or parsed != parsed.to_integral_value():
        raise ValueError("Expected an integer in source data")
    result = int(parsed)
    if result < 0 or result > 9_000_000_000_000_000_000:
        raise ValueError("Expected a non-negative integer in source data")
    return result


def number(value: str | None) -> float | None:
    if value is None or not value.strip():
        return None
    try:
        result = float(value)
    except ValueError as exc:
        raise ValueError("Invalid numeric value in source data") from exc
    if not math.isfinite(result) or result < 0:
        raise ValueError("Expected a finite non-negative number in source data")
    return result


def normalize_cik(value: str) -> str:
    normalized = value.strip()
    if not normalized.isdigit() or len(normalized) > 10:
        raise ValueError("Invalid CIK in source data")
    return normalized.zfill(10)


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def load_ticker_map_snapshot(path: Path = TICKER_MAP) -> tuple[dict[str, str], str]:
    if not path.exists():
        return {}, ""
    try:
        raw = path.read_bytes()
        payload = json.loads(raw)
        values = payload.get("tickers", payload)
        if not isinstance(values, dict):
            raise ValueError("tickers must be an object")
        tickers: dict[str, str] = {}
        for cusip, ticker in values.items():
            normalized_cusip = str(cusip or "").strip().upper()
            normalized_ticker = str(ticker or "").strip().upper()
            if (len(normalized_ticker) > 32
                    or any(ord(char) < 32 for char in normalized_ticker)):
                raise ValueError(f"invalid ticker for {normalized_cusip!r}")
            if normalized_cusip and normalized_ticker:
                tickers[normalized_cusip] = normalized_ticker
        return tickers, hashlib.sha256(raw).hexdigest()
    except (OSError, ValueError, AttributeError) as exc:
        raise ValueError(f"Invalid ticker map: {path}") from exc


def load_ticker_map(path: Path = TICKER_MAP) -> dict[str, str]:
    """Load just the mapping; retained as the small public helper used by scripts/tests."""
    return load_ticker_map_snapshot(path)[0]


def load_market_cap_snapshot(path: Path = MARKET_CAPS) -> dict:
    if not path.exists():
        return {"source": "", "source_page": "", "retrieved_at": "", "currency": "USD",
                "market_caps": {}, "sha256": ""}
    try:
        raw = path.read_bytes()
        payload = json.loads(raw)
        values = payload.get("market_caps", {})
        if not isinstance(values, dict):
            raise ValueError("market_caps must be an object")
        market_caps = {
            str(ticker).strip().upper(): int(value)
            for ticker, value in values.items()
            if str(ticker).strip() and int(value) > 0
        }
        return {
            "source": str(payload.get("source", "")),
            "source_page": str(payload.get("source_page", "")),
            "retrieved_at": str(payload.get("retrieved_at", "")),
            "currency": str(payload.get("currency", "USD")),
            "market_caps": market_caps,
            "sha256": hashlib.sha256(raw).hexdigest(),
        }
    except (OSError, ValueError, TypeError, AttributeError) as exc:
        raise ValueError(f"Invalid market-cap snapshot: {path}") from exc


def load_sector_snapshot(path: Path = SECTORS) -> dict:
    if not path.exists():
        return {"source": "", "source_page": "", "retrieved_at": "", "sectors": {}, "sha256": ""}
    try:
        raw = path.read_bytes()
        payload = json.loads(raw)
        values = payload.get("sectors", {})
        if not isinstance(values, dict):
            raise ValueError("sectors must be an object")
        sectors: dict[str, tuple[str, str]] = {}
        for ticker, entry in values.items():
            symbol = str(ticker).strip().upper()
            if not symbol:
                continue
            if len(symbol) > 32 or any(ord(char) < 32 for char in symbol):
                raise ValueError(f"invalid sector ticker: {ticker!r}")
            if not isinstance(entry, dict):
                raise ValueError(f"sector entry for {symbol} must be an object")

            def text_field(key: str) -> str:
                value = entry.get(key)
                if value is None:
                    return ""
                if not isinstance(value, str):
                    raise ValueError(f"sector entry {symbol}.{key} must be a string")
                text = " ".join(value.split())
                if any(ord(char) < 32 for char in text):
                    raise ValueError(f"sector entry {symbol}.{key} contains control characters")
                return text

            sectors[symbol] = (text_field("sector"), text_field("name"))
        return {
            "source": str(payload.get("source", "")),
            "source_page": str(payload.get("source_page", "")),
            "retrieved_at": str(payload.get("retrieved_at", "")),
            "sectors": sectors,
            "sha256": hashlib.sha256(raw).hexdigest(),
        }
    except (OSError, ValueError, TypeError, AttributeError) as exc:
        raise ValueError(f"Invalid sector snapshot: {path}") from exc


def load_starred_funds(path: Path = STARRED_FUNDS) -> dict:
    try:
        raw = path.read_bytes()
        payload = json.loads(raw)
        funds = payload.get("funds")
        sources = payload.get("sources")
        if not isinstance(funds, list) or len(funds) != 20 or not isinstance(sources, list):
            raise ValueError("watchlist must contain exactly 20 funds and a sources list")
        ciks = {normalize_cik(str(fund["cik"])) for fund in funds}
        if len(ciks) != 20:
            raise ValueError("watchlist CIKs must be unique")
        return {
            "name": str(payload.get("name", "")),
            "selected_at": str(payload.get("selected_at", "")),
            "methodology": str(payload.get("methodology", "")),
            "sources": sources,
            "funds": funds,
            "ciks": ciks,
            "sha256": hashlib.sha256(raw).hexdigest(),
        }
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
        raise ValueError(f"Invalid starred-fund watchlist: {path}") from exc


def load_cusip_successors(path: Path = CUSIP_SUCCESSORS) -> tuple[dict[str, str], str]:
    """Reviewed CUSIP changes as {old CUSIP: current CUSIP}, with chains followed to the end.

    The file is required: without it a renamed or reorganized issuer silently splits into
    two securities, which shows up as a false top mover and thousands of false new holders.
    """
    try:
        raw = path.read_bytes()
        direct = {}
        for old, entry in json.loads(raw)["successors"].items():
            for cusip in (old, entry["cusip"]):
                if len(cusip) != 9 or not cusip.isalnum() or cusip != cusip.upper():
                    raise ValueError(f"invalid CUSIP {cusip!r}")
            direct[old] = entry["cusip"]
        resolved = {}
        for old in direct:
            seen, current = {old}, direct[old]
            while current in direct:
                if current in seen:
                    raise ValueError(f"circular CUSIP succession at {current}")
                seen.add(current)
                current = direct[current]
            if current == old:
                raise ValueError(f"circular CUSIP succession at {old}")
            resolved[old] = current
        return resolved, hashlib.sha256(raw).hexdigest()
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
        raise ValueError(f"Invalid CUSIP successor map: {path}") from exc


def ticker_for(cusip: str, tickers: dict[str, str], predecessors: dict[str, list[str]]) -> str:
    """Ticker of a current CUSIP, falling back to the CUSIPs it replaced."""
    return next((tickers[c] for c in (cusip, *predecessors.get(cusip, ())) if tickers.get(c)), "")


def member(zf: zipfile.ZipFile, basename: str) -> str:
    wanted = basename.upper()
    try:
        return next(name for name in zf.namelist() if name.rsplit("/", 1)[-1].upper() == wanted)
    except StopIteration as exc:
        raise ValueError(f"{zf.filename} does not contain {basename}") from exc


def rows_from_zip(zf: zipfile.ZipFile, filename: str):
    with zf.open(member(zf, filename)) as raw:
        text = (line.decode("utf-8-sig", errors="replace") for line in raw)
        yield from csv.DictReader(text, delimiter="\t")


def file_identity(path: Path) -> tuple[int, int, int, int]:
    stat = path.stat()
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns


def load_archive_metadata(path: Path) -> dict:
    identity = file_identity(path)
    sha256 = file_sha256(path)
    with zipfile.ZipFile(path) as zf:
        submissions = list(rows_from_zip(zf, "SUBMISSION.tsv"))
        cover_rows = list(rows_from_zip(zf, "COVERPAGE.tsv"))
        summary_rows = list(rows_from_zip(zf, "SUMMARYPAGE.tsv"))
    for table_name, rows in (("SUBMISSION.tsv", submissions), ("COVERPAGE.tsv", cover_rows),
                             ("SUMMARYPAGE.tsv", summary_rows)):
        for row in rows:
            accession = row.get("ACCESSION_NUMBER", "").strip()
            if not accession:
                raise ValueError(f"{path} contains a {table_name} row without an accession")
            row["ACCESSION_NUMBER"] = accession
    covers = {r["ACCESSION_NUMBER"]: r for r in cover_rows}
    summaries = {r["ACCESSION_NUMBER"]: r for r in summary_rows}
    if file_identity(path) != identity:
        raise ValueError(f"Source archive changed while it was being read: {path}")
    dominant = Counter(
        r["PERIODOFREPORT"] for r in submissions if r["SUBMISSIONTYPE"] == "13F-HR"
    ).most_common(1)
    if not dominant:
        raise ValueError(f"No initial 13F-HR filings in {path}")
    return {"path": path, "main_period": dominant[0][0], "submissions": submissions,
            "covers": covers, "summaries": summaries, "sha256": sha256,
            "file_identity": identity}


def event_order(event: dict) -> tuple:
    # On an ambiguous same-day chain, apply a full base/restatement before additions.
    part_rank = 1 if event["part_type"] == "NEW HOLDINGS" else 0
    return (event["filing_date_iso"], event["amendment_no"] or 0, part_rank, event["accession"])


def canonical_groups(archives: list[dict], target_periods: set[str]) -> dict:
    grouped: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for archive in archives:
        for sub in archive["submissions"]:
            period = sub["PERIODOFREPORT"]
            if period not in target_periods or not sub["SUBMISSIONTYPE"].startswith("13F-"):
                continue
            accession = sub["ACCESSION_NUMBER"]
            cover = archive["covers"].get(accession, {})
            summary = archive["summaries"].get(accession, {})
            is_amendment = sub["SUBMISSIONTYPE"].endswith("/A") or cover.get("ISAMENDMENT") == "Y"
            amendment_type = cover.get("AMENDMENTTYPE", "").strip().upper()
            if not is_amendment:
                part_type = "NOTICE" if sub["SUBMISSIONTYPE"].startswith("13F-NT") else "BASE"
            elif amendment_type == "NEW HOLDINGS":
                part_type = "NEW HOLDINGS"
            elif amendment_type == "RESTATEMENT":
                part_type = "RESTATEMENT"
            else:
                part_type = "UNKNOWN AMENDMENT"
            grouped[(normalize_cik(sub["CIK"]), period)].append({
                "accession": accession, "cik": normalize_cik(sub["CIK"]), "period": period,
                "filing_date": sub["FILING_DATE"], "filing_date_iso": date_iso(sub["FILING_DATE"]),
                "submission_type": sub["SUBMISSIONTYPE"], "part_type": part_type,
                "amendment_no": integer(cover.get("AMENDMENTNO")), "cover": cover,
                "summary": summary, "source_archive": archive["path"].name,
            })
    return grouped


def effective_chain(events: list[dict]) -> tuple[list[dict], dict, str]:
    holdings = [e for e in events if e["submission_type"].startswith("13F-HR")]
    if not holdings:
        latest = max(events, key=event_order)
        return [], latest, "NOTICE"
    parts: list[dict] = []
    inferred = False
    for event in sorted(holdings, key=event_order):
        if event["part_type"] in ("BASE", "RESTATEMENT"):
            parts = [event]
            # A full filing resets both the effective part list and any
            # uncertainty introduced by an earlier orphan/unknown amendment.
            inferred = False
        elif event["part_type"] == "NEW HOLDINGS":
            if not parts:
                inferred = True
            parts.append(event)
        else:
            # Unknown amendments are treated as a reset and explicitly marked non-comparable.
            parts = [event]
            inferred = True
    latest = max(holdings, key=event_order)
    report_type = latest["cover"].get("REPORTTYPE", "")
    confidential = any(p["summary"].get("ISCONFIDENTIALOMITTED") == "Y" for p in parts)
    has_full_base = any(p["part_type"] in ("BASE", "RESTATEMENT") for p in parts)
    if inferred or not has_full_base:
        coverage = "INFERRED"
    elif confidential or report_type != "13F HOLDINGS REPORT":
        coverage = "PARTIAL"
    else:
        coverage = "COMPLETE"
    return parts, latest, coverage


@contextmanager
def destination_build_lock(destination: Path):
    """Serialize builders for one destination without using a stale sentinel file."""
    lock_path = destination.with_name(f".{destination.name}.build.lock")
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_CLOEXEC", 0)
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    descriptor = os.open(lock_path, flags, 0o600)
    try:
        os.fchmod(descriptor, 0o600)
        lock_file = os.fdopen(descriptor, "r+", encoding="utf-8")
    except Exception:
        os.close(descriptor)
        raise
    locked = False
    try:
        try:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            locked = True
        except BlockingIOError as exc:
            lock_file.seek(0)
            holder = lock_file.read().strip()
            detail = f" ({holder})" if holder else ""
            raise SystemExit(f"Another database build is already running{detail}") from exc
        lock_file.seek(0)
        lock_file.truncate()
        lock_file.write(f"pid={os.getpid()} destination={destination}\n")
        lock_file.flush()
        os.fsync(lock_file.fileno())
        yield
    finally:
        if locked:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
        lock_file.close()


def optional_file_sha256(path: Path) -> str:
    return file_sha256(path) if path.exists() else ""


def assert_inputs_unchanged(archives: list[dict], ticker_map_sha256: str,
                            market_cap_sha256: str, watchlist_sha256: str,
                            sector_sha256: str, successors_sha256: str) -> None:
    for archive in archives:
        if file_identity(archive["path"]) != archive["file_identity"]:
            raise ValueError(f"Source archive changed during build: {archive['path']}")
        if file_sha256(archive["path"]) != archive["sha256"]:
            raise ValueError(f"Source archive content changed during build: {archive['path']}")
    snapshots = (
        (TICKER_MAP, ticker_map_sha256, "Ticker map"),
        (MARKET_CAPS, market_cap_sha256, "Market-cap snapshot"),
        (STARRED_FUNDS, watchlist_sha256, "Starred-fund watchlist"),
        (SECTORS, sector_sha256, "Sector snapshot"),
        (CUSIP_SUCCESSORS, successors_sha256, "CUSIP successor map"),
    )
    for path, expected, label in snapshots:
        if optional_file_sha256(path) != expected:
            raise ValueError(f"{label} changed during build: {path}")


def materialize_dashboard_stats(con: sqlite3.Connection) -> None:
    """Rebuild the dashboard rollups (single implementation shared by builder, fixture, validator).

    Assumes ``periods``, ``manager_periods``, ``manager_period_stats`` and
    ``positions`` are populated.  Deletes and re-inserts ``dashboard_period_stats``
    and ``security_weight_stats`` period by period, then ensures the two ranking
    indexes exist.  A security whose only new holders have a zero reported total
    has no weight row and is dropped from the new-holder update on purpose.
    """
    con.execute("DELETE FROM security_weight_stats")
    con.execute("DELETE FROM dashboard_period_stats")
    con.execute("DROP TABLE IF EXISTS temp.dashboard_new_holders")
    con.execute("""CREATE TEMP TABLE dashboard_new_holders(
      security_id INTEGER PRIMARY KEY, new_holder_count INTEGER NOT NULL) WITHOUT ROWID""")
    previous_id: int | None = None
    for (period_id,) in con.execute("SELECT id FROM periods ORDER BY period_date").fetchall():
        universe_count = con.execute(
            f"SELECT count(*) FROM ({DASHBOARD_WEIGHT_UNIVERSE_SQL})", {"q": period_id}
        ).fetchone()[0]
        comparable_count = 0 if previous_id is None else con.execute(
            f"SELECT count(*) FROM ({DASHBOARD_COMPARABLE_SQL})", {"q": period_id, "v": previous_id}
        ).fetchone()[0]
        con.execute("INSERT INTO dashboard_period_stats VALUES (?,?,?,?)",
                    (period_id, previous_id, universe_count, comparable_count))
        if universe_count:
            con.execute(
                f"""INSERT INTO security_weight_stats
                  (period_id,security_id,holder_count,weight_sum,avg_weight,new_holder_count)
                  SELECT :q,security_id,holder_count,weight_sum,avg_weight,0
                  FROM ({DASHBOARD_WEIGHT_STATS_SQL})""",
                {"q": period_id, "n": universe_count},
            )
        if previous_id is not None:
            con.execute("DELETE FROM dashboard_new_holders")
            con.execute(f"INSERT INTO dashboard_new_holders {DASHBOARD_NEW_HOLDER_SQL}",
                        {"q": period_id, "v": previous_id})
            con.execute("""UPDATE security_weight_stats SET new_holder_count=(
                SELECT n.new_holder_count FROM dashboard_new_holders n
                WHERE n.security_id=security_weight_stats.security_id)
              WHERE period_id=? AND security_id IN (SELECT security_id FROM dashboard_new_holders)""",
                        (period_id,))
        previous_id = period_id
    con.execute("DROP TABLE IF EXISTS temp.dashboard_new_holders")
    con.executescript("""
      CREATE INDEX IF NOT EXISTS security_weight_stats_rank
        ON security_weight_stats(period_id,avg_weight DESC);
      CREATE INDEX IF NOT EXISTS security_weight_stats_new
        ON security_weight_stats(period_id,new_holder_count DESC);
    """)


def validate_database(con: sqlite3.Connection, expected_period_count: int) -> None:
    """Reject an internally inconsistent snapshot before it can replace the live DB."""
    checks = {
        "period count": ("SELECT count(*) FROM periods", expected_period_count),
        "manager-period stats row count": (
            "SELECT count(*) FROM manager_period_stats",
            con.execute("SELECT count(*) FROM manager_periods").fetchone()[0],
        ),
        "security-period stats row count": (
            "SELECT count(*) FROM security_period_stats",
            con.execute("""SELECT count(*) FROM (
              SELECT 1 FROM positions GROUP BY period_id,security_id)""").fetchone()[0],
        ),
        "period stats row count": ("SELECT count(*) FROM period_stats", expected_period_count),
        "period-change total row count": (
            "SELECT count(*) FROM period_change_totals", max(0, expected_period_count - 1),
        ),
        "filing-part stats row count": (
            "SELECT count(*) FROM filing_part_stats",
            con.execute("SELECT count(*) FROM effective_filing_parts").fetchone()[0],
        ),
        "orphan positions": ("""SELECT count(*) FROM positions p
          LEFT JOIN managers m ON m.id=p.manager_id
          LEFT JOIN periods q ON q.id=p.period_id
          LEFT JOIN securities s ON s.id=p.security_id
          LEFT JOIN manager_periods mp
            ON mp.manager_id=p.manager_id AND mp.period_id=p.period_id
          WHERE m.id IS NULL OR q.id IS NULL OR s.id IS NULL OR mp.manager_id IS NULL""", 0),
        "orphan effective filing parts": ("""SELECT count(*) FROM effective_filing_parts f
          LEFT JOIN manager_periods mp
            ON mp.manager_id=f.manager_id AND mp.period_id=f.period_id
          WHERE mp.manager_id IS NULL""", 0),
        "missing latest effective filing parts": ("""SELECT count(*) FROM manager_periods mp
          LEFT JOIN effective_filing_parts f ON f.accession=mp.accession
          WHERE mp.part_count>0 AND f.accession IS NULL""", 0),
        "invalid effective filing part types": ("""SELECT count(*) FROM effective_filing_parts
          WHERE part_type NOT IN ('BASE','RESTATEMENT','NEW HOLDINGS','UNKNOWN AMENDMENT')""", 0),
        "orphan filing-part stats": ("""SELECT count(*) FROM filing_part_stats s
          LEFT JOIN effective_filing_parts f ON f.accession=s.accession
          WHERE f.accession IS NULL OR f.manager_id!=s.manager_id OR f.period_id!=s.period_id""", 0),
        "orphan manager-period stats": ("""SELECT count(*) FROM manager_period_stats s
          LEFT JOIN manager_periods mp
            ON mp.manager_id=s.manager_id AND mp.period_id=s.period_id
          WHERE mp.manager_id IS NULL""", 0),
        "orphan security-period stats": ("""SELECT count(*) FROM security_period_stats s
          LEFT JOIN periods q ON q.id=s.period_id
          LEFT JOIN securities sec ON sec.id=s.security_id
          WHERE q.id IS NULL OR sec.id IS NULL""", 0),
        "orphan period stats": ("""SELECT count(*) FROM period_stats s
          LEFT JOIN periods q ON q.id=s.period_id WHERE q.id IS NULL""", 0),
        "securities under a replaced CUSIP": (
            "SELECT count(*) FROM securities WHERE cusip IN (SELECT old_cusip FROM cusip_successors)", 0),
        "unresolved CUSIP successions": ("""SELECT count(*) FROM cusip_successors a
          JOIN cusip_successors b ON b.old_cusip=a.cusip""", 0),
        "invalid manager flags": ("SELECT count(*) FROM managers WHERE starred NOT IN (0,1)", 0),
        "invalid manager-period fields": ("""SELECT count(*) FROM manager_periods
          WHERE coverage_status NOT IN ('COMPLETE','PARTIAL','INFERRED','NOTICE')
            OR confidential_omitted NOT IN (0,1) OR part_count<0""", 0),
        "invalid positions": ("""SELECT count(*) FROM positions
          WHERE value<0 OR shares<0 OR position_type NOT IN (0,1,2)
            OR shares_type NOT IN (0,1,2)""", 0),
        "orphan changes": ("""SELECT count(*) FROM stock_changes c
          LEFT JOIN periods current ON current.id=c.current_period_id
          LEFT JOIN periods previous ON previous.id=c.previous_period_id
          LEFT JOIN securities s ON s.id=c.security_id
          WHERE current.id IS NULL OR previous.id IS NULL OR s.id IS NULL
            OR current.period_date<=previous.period_date""", 0),
        "orphan change totals": ("""SELECT count(*) FROM period_change_totals t
          LEFT JOIN periods current ON current.id=t.current_period_id
          LEFT JOIN periods previous ON previous.id=t.previous_period_id
          WHERE current.id IS NULL OR previous.id IS NULL
            OR current.period_date<=previous.period_date""", 0),
        "invalid market caps": ("SELECT count(*) FROM market_caps WHERE market_cap<=0", 0),
        "negative materialized statistics": ("""SELECT
          (SELECT count(*) FROM manager_period_stats
            WHERE position_count<0 OR security_count<0 OR total_value<0)+
          (SELECT count(*) FROM security_period_stats
            WHERE position_count<0 OR manager_count<0 OR total_value<0)+
          (SELECT count(*) FROM period_stats
            WHERE position_count<0 OR total_value<0 OR position_manager_count<0
              OR security_count<0 OR manager_period_count<0 OR complete_manager_count<0
              OR partial_manager_count<0 OR inferred_manager_count<0
              OR notice_manager_count<0)""", 0),
        "invalid summary reconciliation flags": ("""SELECT count(*) FROM filing_part_stats
          WHERE reported_entry_count<0 OR reported_value<0
            OR observed_entry_count<0 OR observed_value<0
            OR has_discrepancy!=(coalesce(entry_count_matches=0,0)
              OR coalesce(value_matches=0,0))""", 0),
        "summary discrepancies marked complete": ("""SELECT count(*) FROM filing_part_stats s
          JOIN manager_periods mp
            ON mp.manager_id=s.manager_id AND mp.period_id=s.period_id
          WHERE s.has_discrepancy=1 AND mp.coverage_status='COMPLETE'""", 0),
        "manager stats position total": (
            "SELECT coalesce(sum(position_count),0) FROM manager_period_stats",
            con.execute("SELECT count(*) FROM positions").fetchone()[0],
        ),
        "manager stats value total": (
            "SELECT coalesce(sum(total_value),0) FROM manager_period_stats",
            con.execute("SELECT coalesce(sum(value),0) FROM positions").fetchone()[0],
        ),
        "security stats position total": (
            "SELECT coalesce(sum(position_count),0) FROM security_period_stats",
            con.execute("SELECT count(*) FROM positions").fetchone()[0],
        ),
        "security stats value total": (
            "SELECT coalesce(sum(total_value),0) FROM security_period_stats",
            con.execute("SELECT coalesce(sum(value),0) FROM positions").fetchone()[0],
        ),
        "dashboard period stats row count": (
            "SELECT count(*) FROM dashboard_period_stats", expected_period_count,
        ),
        "dashboard previous-period links": ("""WITH ordered AS (
            SELECT id period_id,lag(id) OVER (ORDER BY period_date) previous_period_id FROM periods)
          SELECT count(*) FROM ordered o LEFT JOIN dashboard_period_stats d ON d.period_id=o.period_id
          WHERE d.period_id IS NULL OR d.previous_period_id IS NOT o.previous_period_id""", 0),
        "dashboard weight-universe counts": ("""SELECT count(*) FROM dashboard_period_stats d
          WHERE d.weight_manager_count!=(SELECT count(*) FROM manager_periods mp
            JOIN manager_period_stats s ON s.manager_id=mp.manager_id AND s.period_id=mp.period_id
            WHERE mp.period_id=d.period_id AND mp.coverage_status='COMPLETE' AND s.total_value>0)""", 0),
        "dashboard comparable-manager counts": ("""SELECT count(*) FROM dashboard_period_stats d
          WHERE d.comparable_manager_count!=coalesce((SELECT count(*) FROM manager_periods a
            JOIN manager_periods b ON b.manager_id=a.manager_id AND b.period_id=d.previous_period_id
            WHERE a.period_id=d.period_id AND a.coverage_status='COMPLETE'
              AND b.coverage_status='COMPLETE'),0)""", 0),
        "security weight stats row count": (
            "SELECT count(*) FROM security_weight_stats",
            con.execute("""SELECT count(*) FROM (
              SELECT DISTINCT p.period_id,p.security_id FROM positions p
              JOIN manager_periods mp ON mp.manager_id=p.manager_id AND mp.period_id=p.period_id
              JOIN manager_period_stats s ON s.manager_id=p.manager_id AND s.period_id=p.period_id
              WHERE p.position_type=0 AND mp.coverage_status='COMPLETE' AND s.total_value>0)""").fetchone()[0],
        ),
        "orphan dashboard period stats": ("""SELECT count(*) FROM dashboard_period_stats d
          LEFT JOIN periods q ON q.id=d.period_id
          LEFT JOIN periods v ON v.id=d.previous_period_id
          WHERE q.id IS NULL OR (d.previous_period_id IS NOT NULL AND v.id IS NULL)""", 0),
        "orphan security weight stats": ("""SELECT count(*) FROM security_weight_stats w
          LEFT JOIN periods q ON q.id=w.period_id
          LEFT JOIN securities sec ON sec.id=w.security_id
          LEFT JOIN dashboard_period_stats d ON d.period_id=w.period_id
          WHERE q.id IS NULL OR sec.id IS NULL OR d.period_id IS NULL""", 0),
        "invalid dashboard statistics": ("""SELECT
          (SELECT count(*) FROM dashboard_period_stats
            WHERE weight_manager_count<0 OR comparable_manager_count<0)+
          (SELECT count(*) FROM security_weight_stats w
            JOIN dashboard_period_stats d ON d.period_id=w.period_id
            WHERE w.holder_count<=0 OR w.weight_sum<0 OR w.avg_weight<0
              OR w.new_holder_count<0 OR w.weight_sum!=w.weight_sum
              OR w.avg_weight!=w.avg_weight OR w.holder_count>d.weight_manager_count
              OR w.new_holder_count>d.comparable_manager_count)""", 0),
        "empty sector tickers": ("SELECT count(*) FROM sectors WHERE ticker=''", 0),
    }
    failures = []
    for label, (sql, expected) in checks.items():
        actual = con.execute(sql).fetchone()[0]
        if actual != expected:
            failures.append(f"{label}: expected {expected}, found {actual}")

    period_stat_mismatches = con.execute("""WITH actual AS (
      SELECT q.id period_id,count(p.security_id) position_count,coalesce(sum(p.value),0) total_value,
        count(DISTINCT p.manager_id) position_manager_count,
        count(DISTINCT p.security_id) security_count,
        (SELECT count(*) FROM manager_periods mp WHERE mp.period_id=q.id) manager_period_count,
        (SELECT count(*) FROM manager_periods mp WHERE mp.period_id=q.id
          AND mp.coverage_status='COMPLETE') complete_manager_count,
        (SELECT count(*) FROM manager_periods mp WHERE mp.period_id=q.id
          AND mp.coverage_status='PARTIAL') partial_manager_count,
        (SELECT count(*) FROM manager_periods mp WHERE mp.period_id=q.id
          AND mp.coverage_status='INFERRED') inferred_manager_count,
        (SELECT count(*) FROM manager_periods mp WHERE mp.period_id=q.id
          AND mp.coverage_status='NOTICE') notice_manager_count
      FROM periods q LEFT JOIN positions p ON p.period_id=q.id GROUP BY q.id)
      SELECT count(*) FROM (
        SELECT * FROM period_stats EXCEPT SELECT * FROM actual
      )""").fetchone()[0]
    if period_stat_mismatches:
        failures.append(f"period stats mismatches: found {period_stat_mismatches}")

    manager_stat_mismatches = con.execute("""WITH actual AS (
      SELECT mp.manager_id,mp.period_id,count(p.security_id) position_count,
        count(DISTINCT p.security_id) security_count,coalesce(sum(p.value),0) total_value
      FROM manager_periods mp LEFT JOIN positions p
        ON p.manager_id=mp.manager_id AND p.period_id=mp.period_id
      GROUP BY mp.manager_id,mp.period_id)
      SELECT count(*) FROM manager_period_stats s JOIN actual a
        ON a.manager_id=s.manager_id AND a.period_id=s.period_id
      WHERE a.position_count!=s.position_count OR a.security_count!=s.security_count
        OR a.total_value!=s.total_value""").fetchone()[0]
    if manager_stat_mismatches:
        failures.append(f"manager-period stats mismatches: found {manager_stat_mismatches}")

    security_stat_mismatches = con.execute("""WITH actual AS (
      SELECT period_id,security_id,count(*) position_count,
        count(DISTINCT manager_id) manager_count,sum(value) total_value
      FROM positions GROUP BY period_id,security_id)
      SELECT count(*) FROM security_period_stats s JOIN actual a
        ON a.period_id=s.period_id AND a.security_id=s.security_id
      WHERE a.position_count!=s.position_count OR a.manager_count!=s.manager_count
        OR a.total_value!=s.total_value""").fetchone()[0]
    if security_stat_mismatches:
        failures.append(f"security-period stats mismatches: found {security_stat_mismatches}")

    change_total_mismatches = con.execute("""SELECT count(*) FROM period_change_totals totals
      WHERE totals.current_value!=(SELECT coalesce(sum(p.value),0) FROM positions p
        JOIN manager_periods current_mp ON current_mp.manager_id=p.manager_id
          AND current_mp.period_id=totals.current_period_id
        JOIN manager_periods previous_mp ON previous_mp.manager_id=p.manager_id
          AND previous_mp.period_id=totals.previous_period_id
        WHERE p.period_id=totals.current_period_id
          AND current_mp.coverage_status='COMPLETE'
          AND previous_mp.coverage_status='COMPLETE')
      OR totals.previous_value!=(SELECT coalesce(sum(p.value),0) FROM positions p
        JOIN manager_periods current_mp ON current_mp.manager_id=p.manager_id
          AND current_mp.period_id=totals.current_period_id
        JOIN manager_periods previous_mp ON previous_mp.manager_id=p.manager_id
          AND previous_mp.period_id=totals.previous_period_id
        WHERE p.period_id=totals.previous_period_id
          AND current_mp.coverage_status='COMPLETE'
          AND previous_mp.coverage_status='COMPLETE')""").fetchone()[0]
    if change_total_mismatches:
        failures.append(f"period-change portfolio totals mismatches: found {change_total_mismatches}")

    latest = con.execute("SELECT id FROM periods ORDER BY period_date DESC LIMIT 1").fetchone()
    if latest is not None:
        # Recompute the latest period's weights and new-holder counts from the
        # positions themselves and require an exact match with the rollup.
        latest_id = latest[0]
        universe_count, previous_id = con.execute(
            "SELECT weight_manager_count,previous_period_id FROM dashboard_period_stats WHERE period_id=?",
            (latest_id,),
        ).fetchone() or (0, None)
        latest_stored_count = con.execute(
            "SELECT count(*) FROM security_weight_stats WHERE period_id=?", (latest_id,)
        ).fetchone()[0]
        latest_actual_count = con.execute("""SELECT count(*) FROM (
            SELECT DISTINCT p.security_id FROM positions p
            JOIN manager_periods mp
              ON mp.manager_id=p.manager_id AND mp.period_id=p.period_id
            JOIN manager_period_stats s
              ON s.manager_id=p.manager_id AND s.period_id=p.period_id
            WHERE p.period_id=? AND p.position_type=0
              AND mp.coverage_status='COMPLETE' AND s.total_value>0)""",
                                          (latest_id,)).fetchone()[0]
        if latest_stored_count != latest_actual_count:
            failures.append(
                "latest-period security weight row count: "
                f"expected {latest_actual_count}, found {latest_stored_count}"
            )
        weight_mismatches = con.execute(f"""WITH actual AS ({DASHBOARD_WEIGHT_STATS_SQL})
          SELECT count(*) FROM security_weight_stats s
          LEFT JOIN actual a ON a.security_id=s.security_id
          WHERE s.period_id=:q AND (a.security_id IS NULL OR a.holder_count!=s.holder_count
            OR abs(a.weight_sum-s.weight_sum)>=1e-9 OR abs(a.avg_weight-s.avg_weight)>=1e-9)""",
                                        {"q": latest_id, "n": max(universe_count, 1)}).fetchone()[0]
        if weight_mismatches:
            failures.append(f"latest-period security weight mismatches: found {weight_mismatches}")
        if previous_id is None:
            new_holder_mismatches = con.execute(
                "SELECT count(*) FROM security_weight_stats WHERE period_id=? AND new_holder_count!=0",
                (latest_id,),
            ).fetchone()[0]
        else:
            new_holder_mismatches = con.execute(f"""WITH actual AS ({DASHBOARD_NEW_HOLDER_SQL})
              SELECT count(*) FROM security_weight_stats s
              LEFT JOIN actual a ON a.security_id=s.security_id
              WHERE s.period_id=:q AND s.new_holder_count!=coalesce(a.new_holder_count,0)""",
                                                {"q": latest_id, "v": previous_id}).fetchone()[0]
        if new_holder_mismatches:
            failures.append(f"latest-period new-holder mismatches: found {new_holder_mismatches}")

    schema_version = con.execute(
        "SELECT value FROM metadata WHERE key='schema_version'"
    ).fetchone()
    if schema_version is None or schema_version[0] != SCHEMA_VERSION:
        failures.append("schema-version metadata is absent or incorrect")

    metadata = dict(con.execute("SELECT key,value FROM metadata"))
    metadata_expectations = {
        "period_count": con.execute("SELECT count(*) FROM periods").fetchone()[0],
        "manager_count": con.execute("SELECT count(*) FROM managers").fetchone()[0],
        "security_count": con.execute("SELECT count(*) FROM securities").fetchone()[0],
        "position_count": con.execute("SELECT count(*) FROM positions").fetchone()[0],
    }
    for key, expected in metadata_expectations.items():
        if metadata.get(key) != str(expected):
            failures.append(
                f"metadata {key}: expected {expected}, found {metadata.get(key)!r}"
            )
    latest_label = con.execute(
        "SELECT label FROM periods ORDER BY period_date DESC LIMIT 1"
    ).fetchone()
    expected_latest = latest_label[0] if latest_label is not None else None
    if metadata.get("latest_period") != expected_latest:
        failures.append(
            "metadata latest_period: "
            f"expected {expected_latest!r}, found {metadata.get('latest_period')!r}"
        )

    quick_check = [row[0] for row in con.execute("PRAGMA quick_check")]
    if quick_check != ["ok"]:
        failures.append("PRAGMA quick_check: " + "; ".join(quick_check))
    if failures:
        raise ValueError("Database validation failed: " + " | ".join(failures))


def atomic_replace(temporary: Path, destination: Path) -> None:
    with temporary.open("rb") as database_file:
        os.fsync(database_file.fileno())
    os.replace(temporary, destination)
    directory_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    directory_fd = os.open(destination.parent, directory_flags)
    try:
        os.fsync(directory_fd)
    finally:
        os.close(directory_fd)


def paths_alias(left: Path, right: Path) -> bool:
    try:
        return os.path.samefile(left, right)
    except OSError:
        return left.resolve() == right.resolve()


def validate_build_destination(sources: list[Path], destination: Path) -> None:
    protected_inputs = [*sources, TICKER_MAP, MARKET_CAPS, STARRED_FUNDS, SECTORS, CUSIP_SUCCESSORS]
    lock_path = destination.with_name(f".{destination.name}.build.lock")
    if paths_alias(destination, lock_path):
        raise SystemExit("Database output and its build lock must be different paths")
    for source in protected_inputs:
        if paths_alias(destination, source):
            raise SystemExit(f"Refusing to overwrite build input with database output: {source}")
        if paths_alias(lock_path, source):
            raise SystemExit(f"Refusing to use build input as database lock: {source}")


def populate_database(sources: list[Path], con: sqlite3.Connection) -> int:
    # New downloads may be staged in a different directory from the cached archives.
    archives = [load_archive_metadata(path) for path in sorted(sources, key=lambda p: p.name)]
    archive_by_period = {a["main_period"]: a for a in archives}
    if len(archive_by_period) != len(archives):
        raise SystemExit("Multiple archives resolve to the same primary reporting period")
    ordered_periods = sorted(archive_by_period, key=date_iso)
    period_ids = {label: i for i, label in enumerate(ordered_periods, 1)}
    groups = canonical_groups(archives, set(ordered_periods))
    ticker_map, ticker_map_sha256 = load_ticker_map_snapshot()
    market_cap_snapshot = load_market_cap_snapshot()
    starred_funds = load_starred_funds()
    sector_snapshot = load_sector_snapshot()
    successors, successors_sha256 = load_cusip_successors()
    predecessors: dict[str, list[str]] = defaultdict(list)
    for old_cusip, current_cusip in successors.items():
        predecessors[current_cusip].append(old_cusip)
    con.executescript(SCHEMA)
    con.executemany(
        "INSERT INTO market_caps(ticker,market_cap) VALUES (?,?)",
        market_cap_snapshot["market_caps"].items(),
    )
    con.executemany(
        "INSERT INTO sectors(ticker,sector,name) VALUES (?,?,?)",
        ((ticker, sector, name) for ticker, (sector, name) in sector_snapshot["sectors"].items()),
    )
    for label in ordered_periods:
        con.execute("INSERT INTO periods VALUES (?,?,?,?)",
                    (period_ids[label], label, date_iso(label), archive_by_period[label]["path"].name))

    manager_ids: dict[str, int] = {}
    accession_context: dict[str, tuple[int, int]] = {}
    accession_quality: dict[str, dict] = {}
    next_manager_id = 1
    for (cik, period), events in sorted(groups.items(), key=lambda item: (date_iso(item[0][1]), item[0][0])):
        parts, latest, coverage = effective_chain(events)
        cover = latest["cover"]
        name = cover.get("FILINGMANAGER_NAME", "") or f"CIK {cik}"
        state = cover.get("FILINGMANAGER_STATEORCOUNTRY", "")
        if cik not in manager_ids:
            manager_ids[cik] = next_manager_id
            con.execute("INSERT INTO managers VALUES (?,?,?,?,?)", (
                next_manager_id, cik, name, state, int(cik in starred_funds["ciks"]),
            ))
            next_manager_id += 1
        else:
            con.execute("UPDATE managers SET name=?,state_country=? WHERE id=?", (name, state, manager_ids[cik]))
        manager_id, period_id = manager_ids[cik], period_ids[period]
        report_type = cover.get("REPORTTYPE", "")
        confidential = 1 if any(p["summary"].get("ISCONFIDENTIALOMITTED") == "Y" for p in parts) else 0
        con.execute("INSERT INTO manager_periods VALUES (?,?,?,?,?,?,?,?,?,?)", (
            manager_id, period_id, latest["accession"], latest["filing_date"], latest["filing_date_iso"],
            latest["source_archive"], report_type, coverage, confidential, len(parts),
        ))
        for part in parts:
            accession_context[part["accession"]] = (manager_id, period_id)
            summary = part["summary"]
            accession_quality[part["accession"]] = {
                "manager_id": manager_id,
                "period_id": period_id,
                "reported_entry_count": integer(summary.get("TABLEENTRYTOTAL")),
                "reported_value": integer(summary.get("TABLEVALUETOTAL")),
                "observed_entry_count": 0,
                "observed_value": 0,
            }
            con.execute("INSERT INTO effective_filing_parts VALUES (?,?,?,?)",
                        (manager_id, period_id, part["accession"], part["part_type"]))
    missing_starred = starred_funds["ciks"].difference(manager_ids)
    if missing_starred:
        raise ValueError(f"Starred manager CIKs missing from source archives: {sorted(missing_starred)}")
    con.commit()

    security_ids: dict[str, int] = {}
    next_security_id = 1
    for archive in sorted(archives, key=lambda a: min(date_iso(r["FILING_DATE"]) for r in a["submissions"])):
        path = archive["path"]
        print(f"Loading effective holdings from {path.name}…", flush=True)
        batch, loaded = [], 0
        archive_seen: set[str] = set()
        with zipfile.ZipFile(path) as zf:
            for row in rows_from_zip(zf, "INFOTABLE.tsv"):
                accession = row.get("ACCESSION_NUMBER", "").strip()
                if not accession:
                    raise ValueError(f"{path} contains an INFOTABLE.tsv row without an accession")
                context = accession_context.get(accession)
                if context is None:
                    continue
                position_value = integer(row["VALUE"]) or 0
                quality = accession_quality[accession]
                quality["observed_entry_count"] += 1
                quality["observed_value"] += position_value
                reported_cusip = row["CUSIP"].strip().upper()
                if not reported_cusip:
                    raise ValueError(f"{path} contains an effective holding without a CUSIP")
                # A replaced CUSIP is the same security: a manager reporting both has the rows summed.
                cusip = successors.get(reported_cusip, reported_cusip)
                if cusip not in security_ids:
                    security_id = next_security_id
                    security_ids[cusip] = security_id
                    next_security_id += 1
                    con.execute("INSERT INTO securities VALUES (?,?,?,?,?,?)", (
                        security_id, cusip, row["NAMEOFISSUER"], row["TITLEOFCLASS"], row["FIGI"],
                        ticker_for(cusip, ticker_map, predecessors),
                    ))
                else:
                    security_id = security_ids[cusip]
                    # Late filers still use the old CUSIP and name; describe it by the current one.
                    if cusip not in archive_seen and reported_cusip == cusip:
                        con.execute("UPDATE securities SET issuer=?,class=?,figi=? WHERE id=?", (
                            row["NAMEOFISSUER"], row["TITLEOFCLASS"], row["FIGI"], security_id,
                        ))
                archive_seen.add(reported_cusip)
                option = row["PUTCALL"].strip().upper()
                position_type = 1 if option == "PUT" else 2 if option == "CALL" else 0
                unit = row["SSHPRNAMTTYPE"].strip().upper()
                shares_type = 0 if unit == "SH" else 1 if unit == "PRN" else 2
                batch.append((*context, security_id, position_type, shares_type,
                              position_value, number(row["SSHPRNAMT"])))
                if len(batch) == 25_000:
                    con.executemany(POSITION_UPSERT_SQL, batch)
                    loaded += len(batch)
                    batch.clear()
            if batch:
                con.executemany(POSITION_UPSERT_SQL, batch)
                loaded += len(batch)
        con.commit()
        print(f"  applied {loaded:,} rows from effective filing parts", flush=True)

    print("Reconciling effective filing parts and materializing summary statistics…", flush=True)
    discrepant_manager_periods: set[tuple[int, int]] = set()
    for accession, quality in accession_quality.items():
        reported_entries = quality["reported_entry_count"]
        reported_value = quality["reported_value"]
        entry_matches = (None if reported_entries is None else
                         int(reported_entries == quality["observed_entry_count"]))
        value_matches = (None if reported_value is None else
                         int(reported_value == quality["observed_value"]))
        has_discrepancy = int(entry_matches == 0 or value_matches == 0)
        con.execute("INSERT INTO filing_part_stats VALUES (?,?,?,?,?,?,?,?,?,?)", (
            accession, quality["manager_id"], quality["period_id"], reported_entries,
            reported_value, quality["observed_entry_count"], quality["observed_value"],
            entry_matches, value_matches, has_discrepancy,
        ))
        if has_discrepancy:
            discrepant_manager_periods.add((quality["manager_id"], quality["period_id"]))
    coverage_downgrade_count = 0
    for manager_id, period_id in discrepant_manager_periods:
        cursor = con.execute("""UPDATE manager_periods SET coverage_status='PARTIAL'
          WHERE manager_id=? AND period_id=? AND coverage_status='COMPLETE'""",
                             (manager_id, period_id))
        coverage_downgrade_count += cursor.rowcount

    con.executescript("""
      INSERT INTO manager_period_stats
        SELECT mp.manager_id,mp.period_id,count(p.security_id),
          count(DISTINCT p.security_id),coalesce(sum(p.value),0)
        FROM manager_periods mp LEFT JOIN positions p
          ON p.manager_id=mp.manager_id AND p.period_id=mp.period_id
        GROUP BY mp.manager_id,mp.period_id;
      INSERT INTO security_period_stats
        SELECT period_id,security_id,count(*),count(DISTINCT manager_id),sum(value)
        FROM positions GROUP BY period_id,security_id;
      INSERT INTO period_stats
        SELECT q.id,count(p.security_id),coalesce(sum(p.value),0),
          count(DISTINCT p.manager_id),count(DISTINCT p.security_id),
          (SELECT count(*) FROM manager_periods mp WHERE mp.period_id=q.id),
          (SELECT count(*) FROM manager_periods mp WHERE mp.period_id=q.id
            AND mp.coverage_status='COMPLETE'),
          (SELECT count(*) FROM manager_periods mp WHERE mp.period_id=q.id
            AND mp.coverage_status='PARTIAL'),
          (SELECT count(*) FROM manager_periods mp WHERE mp.period_id=q.id
            AND mp.coverage_status='INFERRED'),
          (SELECT count(*) FROM manager_periods mp WHERE mp.period_id=q.id
            AND mp.coverage_status='NOTICE')
        FROM periods q LEFT JOIN positions p ON p.period_id=q.id GROUP BY q.id;
    """)
    con.commit()

    print("Creating query indexes…", flush=True)
    con.executescript("""
      CREATE INDEX managers_name_nocase ON managers(name COLLATE NOCASE);
      CREATE INDEX securities_issuer_nocase ON securities(issuer COLLATE NOCASE);
      CREATE INDEX securities_ticker_nocase ON securities(ticker COLLATE NOCASE);
      CREATE INDEX manager_periods_period ON manager_periods(period_id,manager_id);
      CREATE INDEX positions_period_value ON positions(period_id,value DESC);
      CREATE INDEX positions_security_period ON positions(security_id,period_id,manager_id);
      CREATE INDEX positions_period_security ON positions(period_id,security_id,manager_id);
      CREATE INDEX manager_period_stats_period_value
        ON manager_period_stats(period_id,total_value DESC);
      CREATE INDEX security_period_stats_period_value
        ON security_period_stats(period_id,total_value DESC);
    """)
    print("Materializing adjacent-quarter stock rankings…", flush=True)
    change_sql = """INSERT INTO stock_changes
      WITH comparable AS (
        SELECT a.manager_id FROM manager_periods a JOIN manager_periods b ON b.manager_id=a.manager_id
        WHERE a.period_id=? AND b.period_id=? AND a.coverage_status='COMPLETE' AND b.coverage_status='COMPLETE'),
      c AS (SELECT p.manager_id,p.security_id,sum(p.shares) shares,sum(p.value) value
        FROM positions p JOIN comparable x ON x.manager_id=p.manager_id
        WHERE p.period_id=? AND p.position_type=? AND p.shares_type=0 GROUP BY p.manager_id,p.security_id),
      v AS (SELECT p.manager_id,p.security_id,sum(p.shares) shares,sum(p.value) value
        FROM positions p JOIN comparable x ON x.manager_id=p.manager_id
        WHERE p.period_id=? AND p.position_type=? AND p.shares_type=0 GROUP BY p.manager_id,p.security_id),
      keys AS (SELECT manager_id,security_id FROM c UNION SELECT manager_id,security_id FROM v),
      changes AS (SELECT k.security_id,c.manager_id IS NOT NULL has_current,v.manager_id IS NOT NULL has_previous,
        coalesce(c.shares,0) current_shares,coalesce(v.shares,0) previous_shares,
        coalesce(c.value,0) current_value,coalesce(v.value,0) previous_value FROM keys k
        LEFT JOIN c USING(manager_id,security_id) LEFT JOIN v USING(manager_id,security_id))
      SELECT ?,?,security_id,?,count(*),sum(current_shares>previous_shares),
        sum(current_shares<previous_shares),sum(current_shares>previous_shares)-sum(current_shares<previous_shares),
        sum(has_current),sum(has_previous),sum(current_shares)-sum(previous_shares),
        sum(current_value),sum(current_value)-sum(previous_value)
      FROM changes GROUP BY security_id"""
    period_rows = con.execute("SELECT id FROM periods ORDER BY period_date").fetchall()
    for previous_row, current_row in zip(period_rows, period_rows[1:]):
        previous_id, current_id = previous_row[0], current_row[0]
        for position_type in (0,1,2):
            con.execute(change_sql, (current_id,previous_id,current_id,position_type,
                                     previous_id,position_type,current_id,previous_id,position_type))
        # Portfolio-weight denominators cover every reported position held by the
        # same complete, paired manager cohort.  The security ranking itself is
        # deliberately limited to SH-unit rows, but PRN/OTHER positions still
        # belong in the cohort's total reported 13F portfolio value.
        con.execute("""INSERT INTO period_change_totals
          WITH comparable AS (
            SELECT a.manager_id FROM manager_periods a
            JOIN manager_periods b ON b.manager_id=a.manager_id
            WHERE a.period_id=? AND b.period_id=?
              AND a.coverage_status='COMPLETE' AND b.coverage_status='COMPLETE')
          SELECT ?,?,
            coalesce((SELECT sum(p.value) FROM positions p JOIN comparable c
              ON c.manager_id=p.manager_id WHERE p.period_id=?),0),
            coalesce((SELECT sum(p.value) FROM positions p JOIN comparable c
              ON c.manager_id=p.manager_id WHERE p.period_id=?),0)""",
          (current_id, previous_id, current_id, previous_id, current_id, previous_id))
        con.commit()
    print("Materializing dashboard portfolio-weight statistics…", flush=True)
    materialize_dashboard_stats(con)
    con.commit()
    con.executescript("""
      CREATE INDEX stock_changes_rank ON stock_changes(current_period_id,position_type,net_add DESC);
      CREATE INDEX stock_changes_value ON stock_changes(current_period_id,position_type,current_value DESC);
      CREATE INDEX stock_changes_security ON stock_changes(position_type,security_id,current_period_id);
      INSERT INTO metadata VALUES ('snapshot_policy','Canonical effective snapshots: latest base/restatement plus later new-holdings amendments');
      INSERT INTO metadata VALUES ('summary_reconciliation_policy','Exact accession-level comparison of available SEC summary entry/value totals; discrepancies remain browseable but are non-comparable');
      INSERT INTO metadata SELECT 'period_count',printf('%d',count(*)) FROM periods;
      INSERT INTO metadata SELECT 'manager_count',printf('%d',count(*)) FROM managers;
      INSERT INTO metadata SELECT 'security_count',printf('%d',count(*)) FROM securities;
      INSERT INTO metadata SELECT 'position_count',printf('%d',count(*)) FROM positions;
      INSERT INTO metadata SELECT 'latest_period',label FROM periods ORDER BY period_date DESC LIMIT 1;
      ANALYZE;
      PRAGMA optimize;
    """)
    con.execute("INSERT INTO metadata VALUES ('schema_version',?)", (SCHEMA_VERSION,))
    con.execute("INSERT INTO metadata VALUES ('source_archives',?)",
                (json.dumps([a["path"].name for a in archives], separators=(",", ":")),))
    con.execute("INSERT INTO metadata VALUES ('source_archive_hashes',?)", (
        json.dumps([{"name": a["path"].name, "sha256": a["sha256"]} for a in archives],
                   separators=(",", ":"), sort_keys=True),
    ))
    con.execute("INSERT INTO metadata VALUES ('ticker_map_sha256',?)", (ticker_map_sha256,))
    con.execute("INSERT INTO metadata VALUES ('cusip_successors_sha256',?)", (successors_sha256,))
    con.executemany("INSERT INTO cusip_successors VALUES (?,?)", sorted(successors.items()))
    con.execute("INSERT INTO metadata VALUES ('built_at',?)",
                (datetime.now(timezone.utc).isoformat(),))
    for key in ("source", "source_page", "retrieved_at", "currency", "sha256"):
        con.execute("INSERT INTO metadata VALUES (?,?)",
                    (f"market_cap_{key}", market_cap_snapshot[key]))
    con.execute("INSERT INTO metadata VALUES ('market_cap_count',?)",
                (str(len(market_cap_snapshot["market_caps"])),))
    for key in ("source", "source_page", "retrieved_at", "sha256"):
        con.execute("INSERT INTO metadata VALUES (?,?)", (f"sector_{key}", sector_snapshot[key]))
    con.execute("INSERT INTO metadata VALUES ('sector_count',?)",
                (str(len(sector_snapshot["sectors"])),))
    con.execute("INSERT INTO metadata VALUES ('fund_watchlist_name',?)", (starred_funds["name"],))
    con.execute("INSERT INTO metadata VALUES ('fund_watchlist_selected_at',?)", (starred_funds["selected_at"],))
    con.execute("INSERT INTO metadata VALUES ('fund_watchlist_methodology',?)", (starred_funds["methodology"],))
    con.execute("INSERT INTO metadata VALUES ('fund_watchlist_sources',?)",
                (json.dumps(starred_funds["sources"], separators=(",", ":")),))
    con.execute("INSERT INTO metadata VALUES ('fund_watchlist_count',?)", (str(len(starred_funds["ciks"])),))
    con.execute("INSERT INTO metadata VALUES ('fund_watchlist_sha256',?)", (starred_funds["sha256"],))
    quality_counts = {
        "data_quality_effective_filing_part_count": len(accession_quality),
        "data_quality_summary_discrepancy_part_count": con.execute(
            "SELECT count(*) FROM filing_part_stats WHERE has_discrepancy=1"
        ).fetchone()[0],
        "data_quality_summary_discrepancy_manager_period_count": len(discrepant_manager_periods),
        "data_quality_summary_entry_mismatch_part_count": con.execute(
            "SELECT count(*) FROM filing_part_stats WHERE entry_count_matches=0"
        ).fetchone()[0],
        "data_quality_summary_value_mismatch_part_count": con.execute(
            "SELECT count(*) FROM filing_part_stats WHERE value_matches=0"
        ).fetchone()[0],
        "data_quality_summary_unavailable_field_count": con.execute("""SELECT
          coalesce(sum(entry_count_matches IS NULL),0)+coalesce(sum(value_matches IS NULL),0)
          FROM filing_part_stats""").fetchone()[0],
        "data_quality_coverage_downgrade_count": coverage_downgrade_count,
        "data_quality_missing_ticker_security_count": con.execute(
            "SELECT count(*) FROM securities WHERE ticker=''"
        ).fetchone()[0],
        "data_quality_null_shares_position_count": con.execute(
            "SELECT count(*) FROM positions WHERE shares IS NULL"
        ).fetchone()[0],
        "data_quality_zero_value_position_count": con.execute(
            "SELECT count(*) FROM positions WHERE value=0"
        ).fetchone()[0],
    }
    for status in ("COMPLETE", "PARTIAL", "INFERRED", "NOTICE"):
        quality_counts[f"data_quality_{status.lower()}_manager_period_count"] = con.execute(
            "SELECT count(*) FROM manager_periods WHERE coverage_status=?", (status,)
        ).fetchone()[0]
    con.executemany("INSERT INTO metadata VALUES (?,?)",
                    ((key, str(value)) for key, value in quality_counts.items()))
    con.commit()
    validate_database(con, len(ordered_periods))
    assert_inputs_unchanged(archives, ticker_map_sha256, market_cap_snapshot["sha256"],
                            starred_funds["sha256"], sector_snapshot["sha256"], successors_sha256)
    return len(archives)


def build(sources: list[Path], destination: Path) -> None:
    if not sources:
        raise SystemExit("No *_form13f.zip archives found")
    validate_build_destination(sources, destination)
    started = time.time()
    destination.parent.mkdir(parents=True, exist_ok=True)
    with destination_build_lock(destination):
        descriptor, temporary_name = tempfile.mkstemp(
            prefix=f".{destination.name}.", suffix=".building", dir=destination.parent,
        )
        os.close(descriptor)
        temporary = Path(temporary_name)
        try:
            with closing(sqlite3.connect(temporary)) as con:
                archive_count = populate_database(sources, con)
            atomic_replace(temporary, destination)
        finally:
            temporary.unlink(missing_ok=True)
    print(f"Built {destination} from {archive_count} quarters in {time.time()-started:.1f}s",
          flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--source", action="append", type=Path, help="ZIP archive (repeatable)")
    parser.add_argument("--source-dir", type=Path, default=Path(os.environ.get("ARCHIVE_DIR") or ROOT),
                        help="Directory holding *_form13f.zip (default: $ARCHIVE_DIR, else the repository root)")
    parser.add_argument("--output", type=Path, default=DEFAULT_DB)
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args()
    sources = args.source or [Path(p) for p in glob.glob(str(args.source_dir / "*_form13f.zip"))]
    if args.output.exists() and not args.force:
        print(f"Database already exists: {args.output} (use --force to rebuild)")
        sys.exit(0)
    build(sources, args.output)
