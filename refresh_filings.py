#!/usr/bin/env python3
"""Check the SEC bulk 13F releases and publish a validated dashboard snapshot."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from contextlib import closing, nullcontext
from datetime import date, datetime, timedelta
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urljoin, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

import build_database as builder
import server

INDEX_URL = "https://www.sec.gov/data-research/sec-markets-data/form-13f-data-sets"
# The dashboard's history starts with the filings published in 2023 Q2.
FIRST_REPORT = "2023-03-31"


def report_date(name: str) -> str:
    """The quarter containing the end of a filing window follows the holdings quarter."""
    legacy = re.fullmatch(r"(20\d\d)q([1-4])_form13f\.zip", name)
    if legacy:
        year, quarter = map(int, legacy.groups())
    else:
        window = re.fullmatch(r"\d\d[a-z]{3}20\d\d-(\d\d[a-z]{3}20\d\d)_form13f\.zip", name)
        if not window:
            raise ValueError(f"Unrecognized SEC archive name: {name}")
        end = datetime.strptime(window[1], "%d%b%Y")
        year, quarter = end.year, (end.month - 1) // 3 + 1
    return (date(year, 3 * quarter - 2, 1) - timedelta(days=1)).isoformat()


class ArchiveIndex(HTMLParser):
    def __init__(self):
        super().__init__()
        self.links: dict[str, str] = {}

    def handle_starttag(self, tag, attrs):
        if tag != "a":
            return
        url = urljoin(INDEX_URL, dict(attrs).get("href") or "")
        parts = urlsplit(url)
        if parts.scheme != "https" or parts.netloc != "www.sec.gov":
            return
        name = parts.path.rsplit("/", 1)[-1]
        if name.endswith("_form13f.zip"):
            report_date(name)  # Validate the basename before using it as a local path.
            self.links[name] = url


class NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def fetch(url: str):
    agent = os.environ.get("SEC_USER_AGENT", "").strip()
    if not agent:
        raise ValueError("Set SEC_USER_AGENT to the application name and contact email")
    return build_opener(NoRedirects).open(Request(url, headers={"User-Agent": agent}), timeout=90)


def releases(first: str) -> dict[str, str]:
    index = ArchiveIndex()
    with fetch(INDEX_URL) as response:
        index.feed(response.read().decode("utf-8"))
    index.close()
    links = {name: url for name, url in index.links.items() if report_date(name) >= first}
    dates = sorted(date.fromisoformat(report_date(name)) for name in links)
    if not dates or dates[0].isoformat() != first:
        raise ValueError(f"SEC listing is missing the first reporting period ({first})")
    for older, newer in zip(dates, dates[1:]):
        if (newer.year - older.year) * 12 + newer.month - older.month != 3:
            raise ValueError(f"Missing or duplicate SEC quarter between {older} and {newer}")
    return links


def snapshot(path: Path) -> tuple[dict[str, str], dict[str, str]]:
    if not path.exists():
        return {}, {}
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as con:
        periods = dict(con.execute("SELECT source_archive,period_date FROM periods"))
        meta = dict(con.execute("SELECT key,value FROM metadata"))
        if meta["schema_version"] != builder.SCHEMA_VERSION or builder.SCHEMA_VERSION != server.SCHEMA_VERSION:
            raise ValueError("The dashboard and updater must use the same database schema")
        hashes = {item["name"]: item["sha256"] for item in json.loads(meta["source_archive_hashes"])}
        if not periods or set(periods) != set(hashes) or len(periods) != int(meta["period_count"]):
            raise ValueError("Inconsistent archive history in the dashboard database")
        return periods, hashes


def publish(links: dict[str, str], hashes: dict[str, str], directory: Path, database: Path) -> str:
    # Keep both temporary directories on their respective destination filesystems.
    # A failed download or build must leave the served database and its inputs usable.
    directory.mkdir(parents=True, exist_ok=True)
    with (tempfile.TemporaryDirectory(dir=directory, prefix=".filings-") as staging,
          tempfile.TemporaryDirectory(dir=database.parent, prefix=".filings-") as work):
        sources = []
        for name, url in links.items():
            source = directory / name
            if not source.is_file():
                source = Path(staging) / name
                print(f"Downloading {name}", flush=True)
                with fetch(url) as response, source.open("xb") as output:
                    shutil.copyfileobj(response, output, length=1024 * 1024)
            if name in hashes and builder.file_sha256(source) != hashes[name]:
                raise ValueError(f"Previously imported archive has changed: {name}")
            sources.append(source)

        candidate = Path(work) / database.name
        builder.build(sources, candidate)
        periods, _ = snapshot(candidate)
        if periods != {name: report_date(name) for name in links}:
            raise ValueError("Reported holdings quarters disagree with the SEC release windows")
        with closing(sqlite3.connect(candidate)) as con:
            visible = con.execute("""SELECT 1 FROM security_weight_stats w
                JOIN securities s ON s.id=w.security_id
                WHERE w.period_id=(SELECT max(id) FROM periods) AND s.ticker<>'' LIMIT 1""").fetchone()
            if not visible:
                raise ValueError("The latest quarter has no visible holdings")
        for source in Path(staging).iterdir():
            builder.atomic_replace(source, directory / source.name)
        if database.exists():
            # A hard link keeps the old snapshot available for rollback without a copy
            # or a window in which the server cannot open its usual path.
            previous = Path(work) / "previous.sqlite"
            os.link(database, previous)
            builder.atomic_replace(previous, database.with_suffix(".previous.sqlite"))
        builder.atomic_replace(candidate, database)
        return f"Published holdings for {max(periods.values())} ({len(periods)} quarters)"


def refresh(*, check: bool = False, quiet: bool = False) -> str | None:
    database, directory = server.DB, server.ARCHIVE_DIR
    if not check:
        database.parent.mkdir(parents=True, exist_ok=True)
    with nullcontext() if check else builder.destination_build_lock(database):
        periods, hashes = snapshot(database)
        local = {path.name for path in directory.glob("*_form13f.zip")}
        first = min([*periods.values(), *(report_date(name) for name in local)], default=FIRST_REPORT)
        links = releases(first)
        missing = (set(periods) | local) - links.keys()
        if missing:
            raise ValueError(f"SEC listing omits known archives: {sorted(missing)}")
        pending = sorted(links.keys() - periods.keys(), key=report_date)
        if not pending:
            if not quiet:
                print(f"Current through {max(periods.values())}. No new SEC 13F archives.")
            return
        print(f"New SEC 13F archives: {', '.join(pending)}", flush=True)
        if not check:
            message = publish(links, hashes, directory, database)
            print(message)
            return message
    return None


def notify(message: str) -> None:
    """Best-effort local notification. The journal retains the full refresh log."""
    try:
        subprocess.run(["notify-send", "13F Dashboard", message], check=True, timeout=10)
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"Desktop notification unavailable: {exc}", file=sys.stderr)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="List pending releases without writing files")
    parser.add_argument("--quiet", action="store_true", help="Print nothing when already current")
    parser.add_argument("--notify", action="store_true", help="Send a desktop notification after an update or failure")
    args = parser.parse_args()
    try:
        result = refresh(check=args.check, quiet=args.quiet)
    except (Exception, SystemExit):
        if args.notify:
            notify("Could not refresh the SEC filings. Check the refresh log.")
        raise
    if result and args.notify:
        notify(result)
