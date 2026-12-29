#!/usr/bin/env python3
"""Refresh cached daily closes and materialize split-aware fund signal scores.

The score is deliberately a public-disclosure signal, not actual fund P&L.  It
uses inferred changes in SH units between adjacent complete 13F snapshots and
prices those changes from the first market close after disclosure.
"""

from __future__ import annotations

import argparse
import bisect
from collections import Counter, defaultdict
from contextlib import ExitStack, closing, contextmanager
from datetime import date, datetime, time as datetime_time, timedelta, timezone
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import sqlite3
import statistics
import tempfile
import time
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo


ROOT = Path(__file__).resolve().parent
MAIN_DB = ROOT / "data" / "13f.sqlite"
PRICE_DB = ROOT / "data" / "prices.sqlite"
OUTPUT_DB = ROOT / "data" / "fund_signals.sqlite"
TICKER_MAP = ROOT / "data" / "cusip_tickers.json"

SOURCE_NAME = "Nasdaq Historical Quotes"
SOURCE_PAGE = "https://www.nasdaq.com/market-activity/quotes/historical"
SOURCE_TEMPLATE = (
    "https://api.nasdaq.com/api/quote/{symbol}/historical"
    "?assetclass={assetclass}&fromdate={from_date}&todate={to_date}&limit=5000"
)
# Nasdaq's history route answers "Symbol not exists." for ETFs under
# assetclass=stocks, so every symbol is tried as a stock first, then as an ETF.
ASSET_CLASSES = ("stocks", "etf")
METRIC_VERSION = "post_disclosure_signal_v1"
MAX_RESPONSE_BYTES = 8 * 1024 * 1024
MIN_PRICE_SYMBOLS = 250
# Nasdaq refuses every request for a while after too many. Ask for one symbol at
# a time, and wait out a refusal instead of adding to it.
REQUEST_DELAY = 0.5
BLOCK_STATUSES = frozenset({403, 429})
BLOCK_PAUSES = (900, 1800, 3600)
# A refresh may not replace a cache that priced noticeably more of the same symbols.
MIN_COVERAGE_RATIO = 0.9
RANK_MIN_EVENTS = 10
RANK_MIN_COVERAGE = 80.0
RANK_MIN_EFFECTIVE_BETS = 5.0

PRICE_SCHEMA = """
PRAGMA journal_mode=DELETE;
PRAGMA synchronous=FULL;
CREATE TABLE IF NOT EXISTS bars (
  symbol TEXT NOT NULL COLLATE NOCASE,
  price_date TEXT NOT NULL,
  close REAL NOT NULL CHECK(close>0),
  PRIMARY KEY(symbol,price_date)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS metadata (
  key TEXT PRIMARY KEY, value TEXT NOT NULL
) WITHOUT ROWID;
"""

SCORE_SCHEMA = """
PRAGMA journal_mode=DELETE;
PRAGMA synchronous=FULL;
CREATE TABLE fund_scores (
  cik TEXT NOT NULL, period TEXT NOT NULL, previous_period TEXT,
  filing_date TEXT, reference_date TEXT, mark_date TEXT,
  signal_return REAL, raw_signal_return REAL,
  signal_pnl REAL, raw_signal_pnl REAL, gross_notional REAL,
  candidate_events INTEGER NOT NULL, eligible_events INTEGER NOT NULL,
  priced_events INTEGER NOT NULL, buy_events INTEGER NOT NULL,
  sell_events INTEGER NOT NULL, hit_events INTEGER NOT NULL,
  signal_coverage REAL, effective_bets REAL,
  rankable INTEGER NOT NULL CHECK(rankable IN (0,1)), reason TEXT NOT NULL,
  PRIMARY KEY(cik,period)
) WITHOUT ROWID;
CREATE TABLE scope_values (
  cik TEXT NOT NULL, period TEXT NOT NULL,
  raw_reported_value INTEGER NOT NULL, value_scale INTEGER NOT NULL,
  scope_value INTEGER NOT NULL, evidence_count INTEGER NOT NULL,
  median_value_ratio REAL, scale_inferred INTEGER NOT NULL CHECK(scale_inferred IN (0,1)),
  PRIMARY KEY(cik,period)
) WITHOUT ROWID;
CREATE TABLE metadata (
  key TEXT PRIMARY KEY, value TEXT NOT NULL
) WITHOUT ROWID;
CREATE INDEX fund_scores_period_return ON fund_scores(period,signal_return DESC);
CREATE INDEX fund_scores_period_pnl ON fund_scores(period,signal_pnl DESC);
CREATE INDEX scope_values_period_value ON scope_values(period,scope_value DESC);
"""

# Cumulative split factors commonly seen in U.S. listings.  A factor below one
# represents a reverse split.  Reported value is used only to validate which
# unit basis applies; it is never used in event direction, weight, or return.
SPLIT_FACTORS = (
    0.01, 0.02, 0.025, 0.04, 0.05, 0.1, 0.125, 0.2, 0.25, 1 / 3,
    0.5, 2 / 3, 1.0, 1.5, 2.0, 3.0, 4.0, 5.0, 10.0, 20.0,
    25.0, 40.0, 50.0, 100.0,
)


def sha256_file(path: Path) -> str:
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def sqlite_uri(path: Path, mode: str = "ro") -> str:
    return path.resolve().as_uri() + f"?mode={mode}"


@contextmanager
def exclusive_lock(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_CLOEXEC", 0)
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    descriptor = os.open(path, flags, 0o600)
    try:
        os.fchmod(descriptor, 0o600)
        handle = os.fdopen(descriptor, "a+b")
    except BaseException:
        os.close(descriptor)
        raise
    with handle:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise SystemExit(f"Another refresh holds the lock: {path}") from exc
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def atomic_replace(temporary: Path, destination: Path) -> None:
    with temporary.open("rb") as handle:
        os.fsync(handle.fileno())
    os.replace(temporary, destination)
    directory_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    descriptor = os.open(destination.parent, directory_flags)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def temporary_path(destination: Path) -> Path:
    destination.parent.mkdir(parents=True, exist_ok=True)
    descriptor, name = tempfile.mkstemp(
        prefix=f".{destination.name}.", suffix=".building", dir=destination.parent
    )
    os.close(descriptor)
    return Path(name)


def completed_market_date(now: datetime | None = None) -> date:
    eastern = (now or datetime.now(timezone.utc)).astimezone(ZoneInfo("America/New_York"))
    candidate = eastern.date()
    if eastern.time() < datetime_time(17, 0):
        candidate -= timedelta(days=1)
    while candidate.weekday() >= 5:
        candidate -= timedelta(days=1)
    return candidate


def nasdaq_symbol(ticker: str) -> str:
    # Nasdaq's quote routes use a dot for class shares (the local cache uses
    # slash for the canonical display symbol).
    return ticker.replace("/", ".")


def supported_nasdaq_ticker(ticker: str) -> bool:
    return re.fullmatch(r"[A-Z0-9.\-^]{1,32}", nasdaq_symbol(ticker)) is not None


def parse_close(value: object) -> float | None:
    try:
        parsed = float(str(value).replace("$", "").replace(",", "").strip())
    except (TypeError, ValueError):
        return None
    return parsed if math.isfinite(parsed) and parsed > 0 else None


def read_limited(response, limit: int = MAX_RESPONSE_BYTES) -> bytes:
    declared = response.headers.get("Content-Length")
    if declared:
        try:
            declared_size = int(declared)
        except (TypeError, ValueError):
            declared_size = None
        if declared_size is not None and declared_size > limit:
            raise ValueError("Nasdaq response is too large")
    content_type = response.headers.get_content_type()
    if content_type not in {"application/json", "text/json", "text/plain"}:
        raise ValueError(f"Unexpected Nasdaq content type: {content_type}")
    payload = response.read(limit + 1)
    if len(payload) > limit:
        raise ValueError("Nasdaq response is too large")
    return payload


def history_urls(ticker: str, from_date: str, to_date: str) -> list[str]:
    """Candidate Nasdaq history URLs for one window: the stock route, then the ETF route."""
    symbol = nasdaq_symbol(ticker)
    if not supported_nasdaq_ticker(ticker):
        raise ValueError("Unsupported Nasdaq symbol")
    return [
        SOURCE_TEMPLATE.format(
            symbol=quote(symbol, safe=""), assetclass=asset_class,
            from_date=from_date, to_date=to_date,
        )
        for asset_class in ASSET_CLASSES
    ]


def fetch_history_payload(url: str) -> dict:
    request = Request(
        url,
        headers={
            "Accept": "application/json, text/plain, */*",
            "User-Agent": "Mozilla/5.0 (compatible; market-data-cache/1.0)",
        },
    )
    with urlopen(request, timeout=45) as response:
        payload = json.loads(read_limited(response).decode("utf-8"))
    return payload if isinstance(payload, dict) else {}


class SourceBlocked(Exception):
    """Nasdaq is refusing requests, as opposed to not knowing a symbol."""


class UnknownSymbol(RuntimeError):
    """Neither the stock nor the ETF route lists the symbol."""


def fetch_history(ticker: str, from_date: str, to_date: str, retries: int = 3) -> list[tuple[str, float]]:
    urls = history_urls(ticker, from_date, to_date)
    last_error: Exception | None = None
    for attempt in range(retries):
        try:
            payload: dict | None = None
            unknown = 0
            for url in urls:
                # A non-success status (e.g. "Symbol not exists." under
                # assetclass=stocks) falls through to the next asset class;
                # network and shape failures propagate to the retry loop.
                candidate = fetch_history_payload(url)
                if candidate.get("status", {}).get("rCode") == 200:
                    payload = candidate
                    break
                unknown += "Symbol not exists" in json.dumps(candidate.get("status"))
            if unknown == len(urls):
                raise UnknownSymbol(f"{ticker}: not listed by Nasdaq")
            if payload is None:
                raise ValueError("Nasdaq returned a non-success status")
            rows = ((payload.get("data") or {}).get("tradesTable") or {}).get("rows") or []
            parsed: dict[str, float] = {}
            for row in rows:
                if not isinstance(row, dict):
                    continue
                try:
                    price_date = datetime.strptime(str(row.get("date")), "%m/%d/%Y").date().isoformat()
                except ValueError:
                    continue
                close = parse_close(row.get("close"))
                if close is not None and from_date <= price_date <= to_date:
                    parsed[price_date] = close
            return sorted(parsed.items())
        except UnknownSymbol:  # a definite answer, so asking again is pointless
            raise
        except Exception as exc:  # retry network and response-shape failures alike
            if isinstance(exc, HTTPError) and exc.code in BLOCK_STATUSES:
                raise SourceBlocked(f"{ticker}: {exc}") from exc
            last_error = exc
            if attempt + 1 < retries:
                time.sleep(0.75 * (2 ** attempt))
    raise RuntimeError(f"{ticker}: {last_error}")


def trusted_ticker_map(path: Path = TICKER_MAP) -> dict[str, str]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    records = payload.get("records", {})
    overrides = payload.get("manual_overrides", {})
    result: dict[str, str] = {}
    for cusip, record in records.items():
        if not isinstance(record, dict) or record.get("source") != "openfigi":
            continue
        ticker = str(record.get("ticker") or "").strip().upper()
        if ticker:
            result[str(cusip).strip().upper()] = ticker
    for cusip, record in overrides.items():
        if not isinstance(record, dict):
            continue
        ticker = str(record.get("ticker") or "").strip().upper()
        if ticker:
            result[str(cusip).strip().upper()] = ticker
    return result


def main_metadata(con: sqlite3.Connection) -> dict[str, str]:
    return dict(con.execute("SELECT key,value FROM metadata"))


def price_targets(con: sqlite3.Connection, trusted: dict[str, str]) -> tuple[set[str], str, int]:
    """Symbols to price: trusted tickers with SH positions plus every displayed ticker.

    Scores still use only the trusted tier; the display tier (any non-blank
    ``securities.ticker``, including sec_name mappings) is priced so the
    dashboard can quote those rows.  Returns (symbols, earliest period date,
    display-tier symbol count).
    """
    con.execute("CREATE TEMP TABLE trusted_map(cusip TEXT PRIMARY KEY,ticker TEXT NOT NULL) WITHOUT ROWID")
    con.executemany("INSERT INTO trusted_map VALUES (?,?)", trusted.items())
    symbols = {
        row[0]
        for row in con.execute(
            """SELECT DISTINCT t.ticker FROM securities s JOIN trusted_map t ON t.cusip=s.cusip
            JOIN positions p ON p.security_id=s.id
            WHERE p.position_type=0 AND p.shares_type=0 AND p.shares IS NOT NULL"""
        )
    }
    display = {
        row[0].strip().upper()
        for row in con.execute("SELECT DISTINCT ticker FROM securities WHERE ticker!=''")
        if row[0].strip()
    }
    earliest = con.execute("SELECT min(period_date) FROM periods").fetchone()[0]
    if not earliest:
        raise ValueError("No reporting periods are available")
    return symbols | display, earliest, len(display)


def reusable_price_cache(path: Path) -> bool:
    """Return whether an existing cache has the exact v1 tables safe to extend."""
    if not path.is_file():
        return False
    try:
        with closing(sqlite3.connect(sqlite_uri(path), uri=True)) as con:
            bars = {str(row[1]) for row in con.execute("PRAGMA table_info(bars)")}
            metadata = {str(row[1]) for row in con.execute("PRAGMA table_info(metadata)")}
            if not {"symbol", "price_date", "close"}.issubset(bars):
                return False
            if not {"key", "value"}.issubset(metadata):
                return False
            version = con.execute(
                "SELECT value FROM metadata WHERE key='schema_version'"
            ).fetchone()
            return version is not None and version[0] == "1"
    except (OSError, sqlite3.Error):
        return False


def set_requested_symbols(con: sqlite3.Connection, symbols: set[str]) -> None:
    con.execute("DROP TABLE IF EXISTS temp.requested_symbols")
    con.execute(
        """CREATE TEMP TABLE requested_symbols(
          symbol TEXT PRIMARY KEY COLLATE NOCASE) WITHOUT ROWID"""
    )
    normalized = sorted({str(symbol).strip().upper() for symbol in symbols if str(symbol).strip()})
    con.executemany("INSERT INTO requested_symbols VALUES (?)", ((symbol,) for symbol in normalized))


def requested_mark_count(con: sqlite3.Connection, mark_date: str) -> int:
    return int(con.execute(
        """SELECT count(*) FROM requested_symbols r
        WHERE EXISTS (SELECT 1 FROM bars b
          WHERE b.symbol=r.symbol AND b.price_date=?)""",
        (mark_date,),
    ).fetchone()[0])


def fetch_patiently(
    ticker: str, from_date: str, to_date: str, probe_symbol: str
) -> list[tuple[str, float]]:
    """Fetch one symbol, pausing while Nasdaq refuses everything.

    A refusal of one symbol while the probe still answers is that symbol's own
    failure (RuntimeError). When the pauses run out, SourceBlocked ends the
    refresh and the existing cache stays in place.
    """
    for pause in (*BLOCK_PAUSES, None):
        try:
            return fetch_history(ticker, from_date, to_date)
        except SourceBlocked as blocked:
            try:
                fetch_history(probe_symbol, to_date, to_date, retries=1)
            except (RuntimeError, SourceBlocked):
                pass
            else:
                raise RuntimeError(str(blocked)) from blocked
            if pause is None:
                raise
            print(f"  Nasdaq is refusing requests; waiting {pause // 60} minutes", flush=True)
            time.sleep(pause)
    raise AssertionError("unreachable")


def refresh_prices(
    main_db: Path, price_db: Path, trusted: dict[str, str], delay: float = REQUEST_DELAY
) -> tuple[str, int, int]:
    with closing(sqlite3.connect(sqlite_uri(main_db), uri=True)) as source:
        symbols, earliest, display_count = price_targets(source, trusted)
    if not symbols:
        raise ValueError("No price target symbols were found")

    candidate_end = completed_market_date().isoformat()
    probe_start = (date.fromisoformat(candidate_end) - timedelta(days=14)).isoformat()
    supported_symbols = sorted(symbol for symbol in symbols if supported_nasdaq_ticker(symbol))
    if not supported_symbols:
        raise ValueError("No price target has a supported Nasdaq symbol")
    probe_symbol = "AAPL" if "AAPL" in supported_symbols else supported_symbols[0]
    probe = fetch_history(probe_symbol, probe_start, candidate_end)
    if not probe:
        raise ValueError("Could not establish the latest completed market close")
    mark_date = probe[-1][0]

    temporary = temporary_path(price_db)
    try:
        if reusable_price_cache(price_db):
            shutil.copy2(price_db, temporary)
        elif price_db.exists():
            print(f"Ignoring incompatible existing price cache: {price_db}", flush=True)
        with closing(sqlite3.connect(temporary)) as prices:
            prices.executescript(PRICE_SCHEMA)
            set_requested_symbols(prices, symbols)
            previous = prices.execute("SELECT value FROM metadata WHERE key='mark_date'").fetchone()
            previous_count = requested_mark_count(prices, previous[0]) if previous else 0
            # Every fetch replaces a symbol's whole window, so a later split restates all of
            # its closes. Symbols already at the mark are skipped, which lets a repeat run on
            # the same day fill gaps without asking for everything again.
            pending = [row[0] for row in prices.execute(
                """SELECT symbol FROM requested_symbols r WHERE NOT EXISTS (
                  SELECT 1 FROM bars b WHERE b.symbol=r.symbol AND b.price_date=?)
                ORDER BY symbol""", (mark_date,))]
            failures: list[str] = []
            print(
                f"Refreshing {len(pending):,} of {len(symbols):,} symbols ({display_count:,} display-tier) "
                f"from {earliest} through {mark_date}…",
                flush=True,
            )
            for completed, ticker in enumerate(pending, 1):
                try:
                    rows = fetch_patiently(ticker, earliest, mark_date, probe_symbol)
                    if rows:
                        # A successful response is authoritative for this
                        # window.  Replace it so corrected/removed vendor
                        # rows cannot survive from an older cache.
                        prices.execute(
                            """DELETE FROM bars WHERE symbol=?
                            AND price_date BETWEEN ? AND ?""",
                            (ticker, earliest, mark_date),
                        )
                        prices.executemany(
                            "INSERT OR REPLACE INTO bars(symbol,price_date,close) VALUES (?,?,?)",
                            ((ticker, price_date, close) for price_date, close in rows),
                        )
                    else:
                        failures.append(f"{ticker}: no rows")
                except RuntimeError as exc:
                    failures.append(str(exc))
                if completed % 50 == 0 or completed == len(pending):
                    print(
                        f"  {completed:,}/{len(pending):,} symbols · {len(failures):,} unavailable",
                        flush=True,
                    )
                if completed % 100 == 0:
                    prices.commit()
                time.sleep(delay)

            exact_mark = requested_mark_count(prices, mark_date)
            if exact_mark < min(MIN_PRICE_SYMBOLS, max(1, len(symbols) // 2)):
                raise ValueError(
                    f"Only {exact_mark:,} symbols have the common {mark_date} close"
                )
            if exact_mark < MIN_COVERAGE_RATIO * previous_count:
                raise ValueError(
                    f"Only {exact_mark:,} symbols have the {mark_date} close; "
                    f"keeping the cache that priced {previous_count:,}"
                )
            prices.execute("DELETE FROM metadata")
            metadata = {
                "schema_version": "1",
                "source": SOURCE_NAME,
                "source_page": SOURCE_PAGE,
                "source_url_template": SOURCE_TEMPLATE,
                "retrieved_at": datetime.now(timezone.utc).isoformat(),
                "from_date": earliest,
                "mark_date": mark_date,
                "requested_symbol_count": str(len(symbols)),
                "display_symbol_count": str(display_count),
                "mark_symbol_count": str(exact_mark),
                "failed_symbol_count": str(len(failures)),
                "failed_symbols": json.dumps(failures[:200], separators=(",", ":")),
                "price_adjustment": "Nasdaq historical closes are retrospectively split-adjusted; dividends excluded",
            }
            prices.executemany("INSERT INTO metadata VALUES (?,?)", metadata.items())
            prices.execute("ANALYZE")
            check = [row[0] for row in prices.execute("PRAGMA quick_check")]
            if check != ["ok"]:
                raise ValueError("Price-cache validation failed: " + "; ".join(check))
            prices.commit()
        atomic_replace(temporary, price_db)
    finally:
        temporary.unlink(missing_ok=True)
    return mark_date, len(symbols), exact_mark


class PriceBook:
    def __init__(self, path: Path, symbols: set[str] | None = None):
        self.dates: dict[str, list[str]] = defaultdict(list)
        self.values: dict[str, list[float]] = defaultdict(list)
        with closing(sqlite3.connect(sqlite_uri(path), uri=True)) as con:
            if symbols is None:
                query = "SELECT symbol,price_date,close FROM bars ORDER BY symbol,price_date"
            else:
                set_requested_symbols(con, {str(symbol).strip().upper() for symbol in symbols})
                query = """SELECT b.symbol,b.price_date,b.close FROM bars b
                  JOIN requested_symbols r ON r.symbol=b.symbol
                  ORDER BY b.symbol,b.price_date"""
            for symbol, price_date, close in con.execute(query):
                normalized = str(symbol).strip().upper()
                self.dates[normalized].append(price_date)
                self.values[normalized].append(float(close))

    def exact(self, symbol: str, price_date: str) -> float | None:
        normalized = str(symbol).strip().upper()
        dates = self.dates.get(normalized)
        if not dates:
            return None
        index = bisect.bisect_left(dates, price_date)
        return (self.values[normalized][index]
                if index < len(dates) and dates[index] == price_date else None)

    def on_or_before(self, symbol: str, price_date: str) -> tuple[str, float] | None:
        normalized = str(symbol).strip().upper()
        dates = self.dates.get(normalized)
        if not dates:
            return None
        index = bisect.bisect_right(dates, price_date) - 1
        return (dates[index], self.values[normalized][index]) if index >= 0 else None

    def first_after(self, symbol: str, price_date: str) -> tuple[str, float] | None:
        normalized = str(symbol).strip().upper()
        dates = self.dates.get(normalized)
        if not dates:
            return None
        index = bisect.bisect_right(dates, price_date)
        return (dates[index], self.values[normalized][index]) if index < len(dates) else None


def closest_split_factor(ratio: float) -> float | None:
    if not math.isfinite(ratio) or ratio <= 0:
        return None
    candidate = min(SPLIT_FACTORS, key=lambda factor: abs(math.log(ratio / factor)))
    return candidate if abs(ratio / candidate - 1.0) <= 0.08 else None


def materialize_split_factors(
    con: sqlite3.Connection, periods: list[sqlite3.Row], prices: PriceBook
) -> dict[tuple[int, int], float]:
    factors: dict[tuple[int, int], float] = {}
    print("Validating split-adjusted unit bases…", flush=True)
    for period in periods:
        current_security: int | None = None
        ratios: list[float] = []

        def finish() -> None:
            if current_security is None or not ratios:
                return
            median = statistics.median(ratios)
            factor = closest_split_factor(median)
            if factor is not None:
                factors[(period["id"], current_security)] = factor

        query = """SELECT p.security_id,t.ticker,p.value,p.shares
          FROM positions p JOIN securities s ON s.id=p.security_id
          JOIN trusted_map t ON t.cusip=s.cusip
          WHERE p.period_id=? AND p.position_type=0 AND p.shares_type=0
            AND p.shares>0 AND p.value>0 ORDER BY p.security_id"""
        for security_id, ticker, value, shares in con.execute(query, (period["id"],)):
            if security_id != current_security:
                finish()
                current_security, ratios = security_id, []
            close = prices.on_or_before(ticker, period["period_date"])
            if close:
                ratios.append((float(value) / float(shares)) / close[1])
        finish()
        print(
            f"  {period['label']}: {sum(key[0] == period['id'] for key in factors):,} securities validated",
            flush=True,
        )
    return factors


def materialize_scope_values(
    con: sqlite3.Connection,
    periods: list[sqlite3.Row],
    prices: PriceBook,
    factors: dict[tuple[int, int], float],
) -> list[tuple]:
    totals = {
        (row[0], row[1]): int(row[2])
        for row in con.execute("SELECT manager_id,period_id,total_value FROM manager_period_stats")
    }
    manager_ciks = dict(con.execute("SELECT id,cik FROM managers"))
    period_labels = {row["id"]: row["label"] for row in periods}
    period_dates = {row["id"]: row["period_date"] for row in periods}
    evidence: dict[tuple[int, int], list[float]] = defaultdict(list)
    query = """SELECT p.manager_id,p.period_id,p.security_id,t.ticker,p.value,p.shares
      FROM positions p JOIN securities s ON s.id=p.security_id
      JOIN trusted_map t ON t.cusip=s.cusip
      WHERE p.position_type=0 AND p.shares_type=0 AND p.shares>0 AND p.value>0
      ORDER BY p.manager_id,p.period_id"""
    for manager_id, period_id, security_id, ticker, value, shares in con.execute(query):
        factor = factors.get((period_id, security_id))
        close = prices.on_or_before(ticker, period_dates[period_id])
        if factor is None or close is None:
            continue
        expected = float(shares) * close[1] * factor
        if expected > 0:
            evidence[(manager_id, period_id)].append(float(value) / expected)

    rows = []
    scaled = 0
    for (manager_id, period_id), raw_total in totals.items():
        ratios = evidence.get((manager_id, period_id), [])
        median = statistics.median(ratios) if ratios else None
        scale = 1000 if len(ratios) >= 3 and median is not None and 0.0005 <= median <= 0.002 else 1
        scaled += scale == 1000
        scope_value = min(9_000_000_000_000_000_000, raw_total * scale)
        rows.append(
            (
                manager_ciks[manager_id], period_labels[period_id], raw_total, scale,
                scope_value, len(ratios), median, int(scale != 1),
            )
        )
    print(f"Normalized {scaled:,} obvious legacy-thousands filing totals for cutoff use.", flush=True)
    return rows


def empty_accumulator() -> dict:
    return {
        "candidate": 0, "eligible": 0, "priced": 0, "buys": 0, "sells": 0,
        "hits": 0, "pnl": 0.0, "gross": 0.0, "sumw2": 0.0,
        "reference_dates": [],
    }


def materialize_scores(
    con: sqlite3.Connection,
    periods: list[sqlite3.Row],
    prices: PriceBook,
    factors: dict[tuple[int, int], float],
    mark_date: str,
) -> list[tuple]:
    manager_periods = {
        (row[0], row[1]): {
            "cik": row[2], "coverage": row[3], "filing_date": row[4],
        }
        for row in con.execute(
            """SELECT mp.manager_id,mp.period_id,m.cik,mp.coverage_status,mp.filing_date_iso
            FROM manager_periods mp JOIN managers m ON m.id=mp.manager_id"""
        )
    }
    period_by_id = {row["id"]: row for row in periods}
    results: list[tuple] = []
    print("Computing post-disclosure fund signals…", flush=True)

    for previous, current in zip(periods, periods[1:]):
        accumulators: dict[int, dict] = defaultdict(empty_accumulator)
        query = """WITH c AS (
            SELECT p.manager_id,p.security_id,p.shares
            FROM positions p JOIN manager_periods mp
              ON mp.manager_id=p.manager_id AND mp.period_id=p.period_id
            WHERE p.period_id=? AND p.position_type=0 AND p.shares_type=0
              AND p.shares IS NOT NULL AND mp.coverage_status='COMPLETE'),
          v AS (
            SELECT p.manager_id,p.security_id,p.shares
            FROM positions p JOIN manager_periods mp
              ON mp.manager_id=p.manager_id AND mp.period_id=p.period_id
            WHERE p.period_id=? AND p.position_type=0 AND p.shares_type=0
              AND p.shares IS NOT NULL AND mp.coverage_status='COMPLETE'),
          keys AS (SELECT manager_id,security_id FROM c UNION SELECT manager_id,security_id FROM v)
          SELECT k.manager_id,k.security_id,s.ticker browser_ticker,t.ticker trusted_ticker,
            c.shares current_shares,v.shares previous_shares
          FROM keys k JOIN manager_periods cm ON cm.manager_id=k.manager_id AND cm.period_id=?
          JOIN manager_periods vm ON vm.manager_id=k.manager_id AND vm.period_id=?
          JOIN securities s ON s.id=k.security_id
          LEFT JOIN trusted_map t ON t.cusip=s.cusip
          LEFT JOIN c USING(manager_id,security_id) LEFT JOIN v USING(manager_id,security_id)
          WHERE cm.coverage_status='COMPLETE' AND vm.coverage_status='COMPLETE'
          ORDER BY k.manager_id,k.security_id"""
        for row in con.execute(
            query, (current["id"], previous["id"], current["id"], previous["id"])
        ):
            manager_id, security_id = row[0], row[1]
            current_shares = float(row[4] or 0)
            previous_shares = float(row[5] or 0)
            current_factor = factors.get((current["id"], security_id)) if row[4] is not None else 1.0
            previous_factor = factors.get((previous["id"], security_id)) if row[5] is not None else 1.0
            accumulator = accumulators[manager_id]
            if current_factor is None or previous_factor is None:
                if abs(current_shares - previous_shares) > 1e-8:
                    accumulator["candidate"] += 1
                continue
            delta = current_shares * current_factor - previous_shares * previous_factor
            tolerance = max(1e-8, max(abs(current_shares * current_factor), abs(previous_shares * previous_factor)) * 1e-9)
            if abs(delta) <= tolerance:
                continue
            accumulator["candidate"] += 1
            ticker = row[3]
            if not ticker:
                continue
            accumulator["eligible"] += 1
            filing_date = manager_periods[(manager_id, current["id"])]["filing_date"]
            reference = prices.first_after(ticker, filing_date)
            latest = prices.exact(ticker, mark_date)
            if reference is None or latest is None or reference[0] > mark_date:
                continue
            reference_price = reference[1]
            gross = abs(delta) * reference_price
            if not math.isfinite(gross) or gross <= 0:
                continue
            pnl = delta * (latest - reference_price)
            accumulator["priced"] += 1
            accumulator["buys" if delta > 0 else "sells"] += 1
            accumulator["hits"] += pnl > 0
            accumulator["pnl"] += pnl
            accumulator["gross"] += gross
            accumulator["sumw2"] += gross * gross
            accumulator["reference_dates"].append(reference[0])

        previous_label = previous["label"]
        for (manager_id, period_id), info in manager_periods.items():
            if period_id != current["id"]:
                continue
            accumulator = accumulators.get(manager_id, empty_accumulator())
            eligible = accumulator["eligible"]
            priced = accumulator["priced"]
            coverage = 100.0 * priced / eligible if eligible else 0.0
            gross = accumulator["gross"]
            effective = gross * gross / accumulator["sumw2"] if accumulator["sumw2"] > 0 else 0.0
            raw_return = 100.0 * accumulator["pnl"] / gross if gross > 0 else None
            reasons: list[str] = []
            previous_info = manager_periods.get((manager_id, previous["id"]))
            if info["coverage"] != "COMPLETE" or previous_info is None or previous_info["coverage"] != "COMPLETE":
                reasons.append("adjacent filings are not both complete")
            if priced < RANK_MIN_EVENTS:
                reasons.append(f"fewer than {RANK_MIN_EVENTS} priced signals")
            if coverage < RANK_MIN_COVERAGE:
                reasons.append(f"priced coverage below {RANK_MIN_COVERAGE:.0f}%")
            if effective < RANK_MIN_EFFECTIVE_BETS:
                reasons.append(f"effective bets below {RANK_MIN_EFFECTIVE_BETS:.0f}")
            rankable = not reasons
            reference_dates = accumulator["reference_dates"]
            reference_date = min(reference_dates) if reference_dates else None
            results.append(
                (
                    info["cik"], current["label"], previous_label, info["filing_date"],
                    reference_date, mark_date,
                    raw_return if rankable else None, raw_return,
                    accumulator["pnl"] if rankable else None,
                    accumulator["pnl"] if gross > 0 else None, gross if gross > 0 else None,
                    accumulator["candidate"], eligible, priced, accumulator["buys"],
                    accumulator["sells"], accumulator["hits"], coverage, effective,
                    int(rankable), "; ".join(reasons),
                )
            )
        ranked = sum(row[-2] for row in results if row[1] == current["label"])
        print(f"  {current['label']}: {ranked:,} funds meet ranking guardrails", flush=True)

    # The oldest quarter has no adjacent predecessor and therefore no score.
    oldest = periods[0]
    for (manager_id, period_id), info in manager_periods.items():
        if period_id == oldest["id"]:
            results.append(
                (
                    info["cik"], oldest["label"], None, info["filing_date"], None, mark_date,
                    None, None, None, None, None, 0, 0, 0, 0, 0, 0, 0.0, 0.0, 0,
                    "no earlier quarter is available",
                )
            )
    return results


def build_scores(main_db: Path, price_db: Path, output_db: Path, trusted: dict[str, str], mark_date: str) -> None:
    prices = PriceBook(price_db, set(trusted.values()))
    with closing(sqlite3.connect(sqlite_uri(main_db), uri=True)) as source:
        source.row_factory = sqlite3.Row
        source.execute("CREATE TEMP TABLE trusted_map(cusip TEXT PRIMARY KEY,ticker TEXT NOT NULL) WITHOUT ROWID")
        source.executemany("INSERT INTO trusted_map VALUES (?,?)", trusted.items())
        periods = source.execute("SELECT * FROM periods ORDER BY period_date").fetchall()
        factors = materialize_split_factors(source, periods, prices)
        scope_rows = materialize_scope_values(source, periods, prices, factors)
        score_rows = materialize_scores(source, periods, prices, factors, mark_date)
        source_meta = main_metadata(source)

    temporary = temporary_path(output_db)
    try:
        with closing(sqlite3.connect(temporary)) as output:
            output.executescript(SCORE_SCHEMA)
            output.executemany("INSERT INTO fund_scores VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", score_rows)
            output.executemany("INSERT INTO scope_values VALUES (?,?,?,?,?,?,?,?)", scope_rows)
            metadata = {
                "schema_version": "1",
                "metric_version": METRIC_VERSION,
                "available": "1",
                "generated_at": datetime.now(timezone.utc).isoformat(),
                "mark_date": mark_date,
                "price_source": SOURCE_NAME,
                "price_source_page": SOURCE_PAGE,
                "price_cache_sha256": sha256_file(price_db),
                "price_adjustment": "retrospectively split-adjusted close; dividends excluded",
                "reference_policy": "first market close strictly after effective filing date",
                "event_policy": "adjacent COMPLETE filings; non-option SH units; exact OpenFIGI/manual ticker mappings",
                "ranking_policy": (
                    f">={RANK_MIN_EVENTS} priced signals; >={RANK_MIN_COVERAGE:.0f}% event coverage; "
                    f"effective bets >={RANK_MIN_EFFECTIVE_BETS:.0f}"
                ),
                "research_cutoff": "1000000000",
                "main_schema_version": source_meta.get("schema_version", ""),
                "main_source_archive_hashes": source_meta.get("source_archive_hashes", "[]"),
                "main_ticker_map_sha256": source_meta.get("ticker_map_sha256", ""),
                "trusted_ticker_count": str(len(set(trusted.values()))),
                "score_count": str(len(score_rows)),
                "rankable_score_count": str(sum(row[-2] for row in score_rows)),
                "scope_value_count": str(len(scope_rows)),
                "scaled_scope_value_count": str(sum(row[-1] for row in scope_rows)),
            }
            output.executemany("INSERT INTO metadata VALUES (?,?)", metadata.items())
            output.execute("ANALYZE")
            checks = [row[0] for row in output.execute("PRAGMA quick_check")]
            if checks != ["ok"]:
                raise ValueError("Signal-cache validation failed: " + "; ".join(checks))
            duplicate_check = output.execute(
                "SELECT count(*)-count(DISTINCT cik||':'||period) FROM fund_scores"
            ).fetchone()[0]
            if duplicate_check:
                raise ValueError("Signal-cache validation found duplicate fund-period rows")
            output.commit()
        atomic_replace(temporary, output_db)
    finally:
        temporary.unlink(missing_ok=True)


def paths_alias(left: Path, right: Path) -> bool:
    try:
        return os.path.samefile(left, right)
    except OSError:
        return left.resolve() == right.resolve()


def validate_distinct_paths(paths: dict[str, Path]) -> None:
    entries = list(paths.items())
    for index, (left_label, left_path) in enumerate(entries):
        for right_label, right_path in entries[index + 1:]:
            if paths_alias(left_path, right_path):
                raise ValueError(
                    f"{left_label} and {right_label} must be different paths"
                )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, default=MAIN_DB)
    parser.add_argument("--price-cache", type=Path, default=PRICE_DB)
    parser.add_argument("--output", type=Path, default=OUTPUT_DB)
    parser.add_argument("--ticker-map", type=Path, default=TICKER_MAP)
    parser.add_argument("--delay", type=float, default=REQUEST_DELAY,
                        help="Seconds to wait between Nasdaq requests")
    parser.add_argument("--prices-only", action="store_true",
                        help="Refresh the price cache without scoring fund signals")
    args = parser.parse_args()
    if not 0.1 <= args.delay <= 60:
        parser.error("--delay must be between 0.1 and 60 seconds")
    output_paths = {
        "--database": args.database,
        "--price-cache": args.price_cache,
        "--output": args.output,
        "--ticker-map": args.ticker_map,
    }
    lock_paths = {
        "--output lock": args.output.with_suffix(args.output.suffix + ".lock"),
        "--price-cache lock": args.price_cache.with_suffix(args.price_cache.suffix + ".lock"),
    }
    try:
        validate_distinct_paths({**output_paths, **lock_paths})
    except ValueError as exc:
        parser.error(str(exc))
    if not args.database.exists():
        raise SystemExit(f"Database does not exist: {args.database}")
    trusted = trusted_ticker_map(args.ticker_map)
    if not trusted:
        raise SystemExit("No exact/manual ticker mappings are available")

    started = time.time()
    with ExitStack() as locks:
        for lock_path in sorted(set(lock_paths.values())):
            locks.enter_context(exclusive_lock(lock_path))
        mark_date, requested, priced = refresh_prices(
            args.database, args.price_cache, trusted, args.delay
        )
        if not args.prices_only:
            build_scores(args.database, args.price_cache, args.output, trusted, mark_date)
    print(
        f"Saved {'prices' if args.prices_only else 'fund signals'} through {mark_date}: {priced:,}/{requested:,} symbols at the common close "
        f"in {time.time() - started:.1f}s",
        flush=True,
    )


if __name__ == "__main__":
    main()
