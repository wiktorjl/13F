#!/usr/bin/env python3
"""Report securities whose CUSIP changed, so one company is not counted as two.

Reads a built database (never writes it, no network) and compares every pair of
adjacent quarters.  When an issuer reorganizes, reverse-splits, or redomiciles,
its filers drop the old CUSIP and report a new one in the same quarter.  A pair
is reported only when all of these hold among managers that are COMPLETE in both
quarters:

* most managers that dropped the old CUSIP newly report the new one, and most new
  reporters of the new one just dropped the old one;
* the new CUSIP had almost no holders before, the old one has almost none after;
* the managers' share counts moved by one common ratio (1:1, or a split factor);
* the issuer names agree without legal suffixes, or the CUSIPs share an issuer number;
* no other pair explains more of either CUSIP's move (one old, one new).

Renamed issuers fail the name check, while spin-offs, mergers, and fund conversions
can pass it, so the output is a review list: add a confirmed pair to
``data/cusip_successors.json`` by hand.
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor
from contextlib import closing
import json
from pathlib import Path
import re
import sqlite3
import sys

import build_database

MIN_MANAGERS = 20
MIN_MOVED_SHARE = 0.6
MAX_RESIDUAL_SHARE = 0.25
MIN_COMMON_RATIO_SHARE = 0.25
DEFAULT_WORKERS = 4
NAME_NOISE = frozenset("""
    A AB ADR ADS AG AND B BANK C CL CLASS CO COM COMMON COMPANY CORP CORPORATION DE DEL E ETF F FUND
    GROUP GRP HLDG HLDGS HOLDING HOLDINGS INC INCORPORATED INTERNATIONAL INTL LIMITED LLC LP LTD N NEW
    NV OF ORD PLC S SA SE SER SH SHARES SHS SPN SPON SPONSORED STOCK THE TR TRUST UNIT V
""".split())


def issuer_key(name: str) -> str:
    """Issuer name without legal suffixes, share-class words, spaces, or punctuation."""
    words = re.sub(r"[^A-Z0-9 ]+", " ", name.upper().replace(".", "")).split()
    return "".join(word for word in words if word not in NAME_NOISE)


def names_agree(old: str, new: str) -> bool:
    left, right = issuer_key(old), issuer_key(new)
    if min(len(left), len(right)) < 3:
        return left == right != ""
    return left.startswith(right) or right.startswith(left)


def shortlist(con: sqlite3.Connection, previous_id: int, current_id: int,
              min_managers: int) -> set[int]:
    """Securities whose holder count collapsed or appeared between two quarters.

    The stored rollup makes this cheap; the limits are looser than ``compare()``'s because
    the rollup counts every complete filer, not only those complete in both quarters.
    """
    counts = [dict(con.execute(
        "SELECT security_id,holder_count FROM security_weight_stats WHERE period_id=?", (period_id,)
    )) for period_id in (previous_id, current_id)]
    picked = set()
    for before, after in (counts, counts[::-1]):
        picked.update(s for s, n in before.items()
                      if n >= min_managers and after.get(s, 0) <= 2 * MAX_RESIDUAL_SHARE * n)
    return picked


def holdings(con: sqlite3.Connection, period_id: int, securities: set[int]) -> dict[int, dict[int, float]]:
    """{manager: {security: shares}} for complete filers' non-option rows in the given securities."""
    result: dict[int, dict[int, float]] = {manager: {} for (manager,) in con.execute(
        "SELECT manager_id FROM manager_periods WHERE period_id=? AND coverage_status='COMPLETE'",
        (period_id,))}
    for security in securities:
        for manager, shares in con.execute("""
            SELECT manager_id,coalesce(sum(shares),0) FROM positions
            WHERE security_id=? AND period_id=? AND position_type=0 GROUP BY manager_id""",
                                           (security, period_id)):
            if manager in result:
                result[manager][security] = shares
    return result


def common_ratio(ratios: list[float]) -> tuple[float, float]:
    """Most common new/old share ratio (2 significant digits) and the share of managers near it."""
    if not ratios:
        return 0.0, 0.0
    ratio = float(Counter(f"{value:.1e}" for value in ratios).most_common(1)[0][0])
    near = sum(1 for value in ratios if abs(value - ratio) <= 0.1 * ratio)
    return ratio, near / len(ratios)


def compare(previous: dict, current: dict, min_managers: int) -> list[dict]:
    """Candidate successions between two adjacent quarters, as security-id pairs."""
    paired = previous.keys() & current.keys()
    dropped, added, before, after = Counter(), Counter(), Counter(), Counter()
    for manager in paired:
        old, new = previous[manager].keys(), current[manager].keys()
        dropped.update(old - new)
        added.update(new - old)
        before.update(old)
        after.update(new)
    gone = {s for s, n in dropped.items()
            if n >= min_managers and after[s] <= MAX_RESIDUAL_SHARE * before[s]}
    fresh = {s for s, n in added.items()
             if n >= min_managers and before[s] <= MAX_RESIDUAL_SHARE * after[s]}
    moved: dict[tuple[int, int], list[float]] = defaultdict(list)
    for manager in paired:
        old, new = previous[manager], current[manager]
        left = [s for s in old if s in gone and s not in new]
        if not left:
            continue
        right = [s for s in new if s in fresh and s not in old]
        for a in left:
            for b in right:
                moved[a, b].append(new[b] / old[a] if old[a] > 0 else 0.0)
    found = []
    for (a, b), ratios in moved.items():
        if len(ratios) < MIN_MOVED_SHARE * max(dropped[a], added[b]) or len(ratios) < min_managers:
            continue
        ratio, share = common_ratio([value for value in ratios if value > 0])
        found.append({"old": a, "new": b, "moved": len(ratios), "dropped": dropped[a],
                      "added": added[b], "share_ratio": ratio, "ratio_agreement": round(share, 2)})
    return found


def compare_periods(database: Path, previous_id: int, current_id: int, min_managers: int) -> list[dict]:
    with closing(sqlite3.connect(f"file:{database}?mode=ro", uri=True)) as con:
        picked = shortlist(con, previous_id, current_id, min_managers)
        return compare(holdings(con, previous_id, picked), holdings(con, current_id, picked), min_managers)


def is_unit_separation(old: tuple, new: tuple) -> bool:
    """SPAC units separate into shares, warrants, and rights; that is not a CUSIP change."""
    before, after = (" ".join(security[1:3]).upper() for security in (old, new))
    if re.search(r"\bUNITS?\b", after):
        return False
    return bool(re.search(r"\bUNITS? +\d", before)
                or re.search(r"\bUNITS?\b", before) and re.search(r"\bACQ|\bMERGER\b", before))


def classify(items: list[dict], securities: dict[int, tuple]) -> tuple[list[dict], list[dict]]:
    """Split one quarter's pairs into (likely, rejected), matching each CUSIP at most once."""
    likely, rejected, used = [], [], set()
    for item in sorted(items, key=lambda entry: -entry["moved"]):
        old, new = securities[item["old"]], securities[item["new"]]
        good = (item["old"] not in used and item["new"] not in used
                and item["ratio_agreement"] >= MIN_COMMON_RATIO_SHARE and not is_unit_separation(old, new)
                and (names_agree(old[1], new[1]) or old[0][:6] == new[0][:6]))
        if good:
            used.update((item["old"], item["new"]))
        (likely if good else rejected).append({**item, "old": old, "new": new})
    return likely, rejected


def find_changes(database: Path, known: set[tuple[str, str]], min_managers: int = MIN_MANAGERS,
                 workers: int = DEFAULT_WORKERS) -> tuple[list[dict], list[dict]]:
    """(likely, rejected) unmapped CUSIP changes across every adjacent pair of quarters."""
    with closing(sqlite3.connect(f"file:{database}?mode=ro", uri=True)) as con:
        securities = {row[0]: row[1:] for row in con.execute(
            "SELECT id,cusip,issuer,class,ticker FROM securities")}
        periods = con.execute("SELECT id,period_date FROM periods ORDER BY period_date").fetchall()
    likely, rejected = [], []
    with ProcessPoolExecutor(max_workers=workers) as pool:
        jobs = [(current[1], pool.submit(compare_periods, database, previous[0], current[0], min_managers))
                for previous, current in zip(periods, periods[1:])]
        for period_date, job in jobs:
            for target, rows in zip((likely, rejected), classify(job.result(), securities)):
                target.extend({"period": period_date, **row} for row in rows
                              if (row["old"][0], row["new"][0]) not in known)
    for rows in (likely, rejected):
        rows.sort(key=lambda item: -item["moved"])
    return likely, rejected


def reviewed_pairs(path: Path) -> set[tuple[str, str]]:
    """Pairs already accepted or ruled out in the successor file."""
    if not path.exists():
        return set()
    payload = json.loads(path.read_text(encoding="utf-8"))
    return {*((old, entry["cusip"]) for old, entry in payload["successors"].items()),
            *((entry["old"], entry["new"]) for entry in payload.get("not_successors", []))}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--database", type=Path, default=build_database.DEFAULT_DB)
    parser.add_argument("--min-managers", type=int, default=MIN_MANAGERS)
    parser.add_argument("--workers", type=int, default=DEFAULT_WORKERS)
    parser.add_argument("--all", action="store_true",
                        help="Also list pairs rejected by the name or share-ratio check")
    parser.add_argument("--include-reviewed", action="store_true",
                        help="Also list pairs already recorded in data/cusip_successors.json")
    parser.add_argument("--json", action="store_true", help="Print machine-readable candidates")
    args = parser.parse_args()
    if not args.database.exists():
        sys.exit(f"Database not found: {args.database}")
    known = set() if args.include_reviewed else reviewed_pairs(build_database.CUSIP_SUCCESSORS)
    likely, rejected = find_changes(args.database, known, args.min_managers, args.workers)
    if args.json:
        print(json.dumps({"likely": likely, "rejected": rejected}))
        return
    for label, rows in (("Likely CUSIP changes", likely), ("Rejected", rejected if args.all else [])):
        if rows or label.startswith("Likely"):
            print(f"{label}: {len(rows)}")
        for item in rows:
            old, new = item["old"], item["new"]
            print(f"  {item['period']}  {old[0]} {old[1]} [{old[2]}] -> {new[0]} {new[1]} [{new[2]}] {new[3]}"
                  f"  ({item['moved']} moved of {item['dropped']}/{item['added']},"
                  f" ratio {item['share_ratio']:g} for {item['ratio_agreement']:.0%})")


if __name__ == "__main__":
    main()
