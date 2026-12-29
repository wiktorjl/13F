# 13F Dashboard

A small, read-only web page over multi-quarter SEC Form 13F data. It turns every `*_form13f.zip` archive in this directory into canonical quarterly manager snapshots and lists securities in three lists — Top Holdings, Fresh Initiations, Top Movers — and one chart, Map, plus an About page. Python standard library only; no build step, no npm.

## Run it

From a fresh checkout, set a contact email for requests to the SEC and run `make filings` once. If the archives are already on disk, you can start the server directly.

```bash
export SEC_USER_AGENT="13F Dashboard your-email@example.com"
make filings
```

```bash
python3 server.py
```

Building `data/13f.sqlite` can take several minutes. On startup the server rebuilds when archive contents, ticker mappings, the market-cap snapshot, the sector snapshot, the featured-managers file, the CUSIP successor map, or the schema changes.

By default it binds only to `127.0.0.1` on port `8013`. Open <http://127.0.0.1:8013/> — the root is Top Holdings; `/initiations`, `/movers`, `/map`, and `/about` are the other pages. To use it from another device on a trusted network, opt in with that machine's LAN address:

```bash
python3 server.py --host 192.168.x.x
```

Non-loopback binding prints a warning. Asset URLs in the served page carry a content hash (`/dashboard.css?v=…`), so a new deployment never shows a stale stylesheet from a browser or proxy cache; exact current fingerprints are cached immutably, while bare or stale asset URLs revalidate. The HTTP server exposes exactly three static assets (`dashboard.html`, `dashboard.js`, `dashboard.css`), the five page routes and their three legacy aliases (`/dashboard`, `/dashboard/initiations`, `/dashboard/movers`), and three JSON endpoints (`/api/meta`, `/api/dashboard`, `/api/map`). Everything else — including trailing-slash variants such as `/about/` — is a 404. Source archives, scripts, caches, and the SQLite database are never served.

Use `--port` to choose another port and `--no-build` to require an already-current database. Two more flags exist for hosting the page behind a reverse proxy — `--base-path /13f` (or `BASE_PATH=/13f`) serves everything under a URL prefix, and `--trust-database` (or `TRUST_DATABASE=1`) starts from a database built elsewhere without re-hashing the source archives; see [Deploying with Docker](#deploying-with-docker). Rebuild manually after changing the archives:

```bash
python3 build_database.py --force
```

## Dashboard

The header on each data view shows the holdings date returned with the rows. This is the quarter end. Prices have a separate refresh schedule.

The page is deliberately minimal: a single centered list of securities with a plain-text header row (Ticker, Name, the view's metric, Price, Day, YTD, Sector) whose labels sort the list, and no filters, search, or fund metadata. The one chart has its own page, [Map](#map). Every row links its ticker and name to Yahoo Finance. On phones (under 640px wide) the same list is laid out as a native-feeling list rather than a squeezed table: the logo line and a sideways-scrolling tab row of the five pages stay pinned at the top as a sticky header, the Movers toggles and the sort links each take one 44px-tall row (the sort row scrolls sideways instead of wrapping — `Sort  Ticker  Avg Weight ↓  Name  Sector  Price  Day  YTD`, in the order the values appear in a row, the active link underlined with its arrow and scrolled into view when it would otherwise sit off-screen), and each row takes three lines: the bold ticker with its ▲/▼ direction glyph (an unchanged security shows no glyph) and the bold metric on the right, then the name and sector in taupe, then the price and the day (`today`) and YTD (`YTD`) changes, or three taupe dashes when the security is unpriced. Every tab, toggle, sort link, pager link and row link is at least 44px tall, and the page never scrolls sideways. The header nav has five links:

- **Top Holdings** (`/`) — every security held by at least one manager in the latest quarter, ordered by average portfolio weight.
- **Fresh Initiations** (`/initiations`) — securities that gained first-time holders versus the prior quarter.
- **Top Movers** (`/movers`) — change in average weight over 1Q–4Q, with a Gainers | Losers switch and a timeframe toggle (`?horizon=2&side=losers`).
- **Map** (`/map`) — the 40 largest holdings plotted by how many managers hold them and how large the positions are; see [Map](#map).
- **About** (`/about`) — a static explanation of Form 13F, the three metrics, the data sources, and the snapshot caveats. It carries no query state. Three numbers come from `/api/meta` (number of quarters, the span of period labels formatted as `31 Mar 2023 to 31 Mar 2026`, and the latest quarter's manager count rounded to the nearest hundred) and show `—` until the response arrives or if it fails; a short Build value identifies the fingerprinted dashboard script.

The pre-landing-page URLs `/dashboard`, `/dashboard/initiations`, and `/dashboard/movers` still serve the same views so old links keep working; the page rewrites them to the canonical path on load and never emits them. The lists read `/api/dashboard`, the Map reads `/api/map`, and the About page reads `/api/meta` once.

### Map

Avg Weight is exactly the share of managers holding a security times the average position among those holders. The Map plots the two parts for the 40 largest holdings that have a ticker, so two securities with the same Avg Weight can be told apart: one held widely in small positions, the other narrowly in large ones. The horizontal axis is the share of the weight universe holding the security; the vertical axis (logarithmic) is the average weight among holders; the curves join points of equal Avg Weight.

Each dot has a trail from its place in the comparison quarter (`?horizon=1`, `2`, `3`, or `all` for the oldest quarter; four quarters back by default). A filled blue dot gained weight and a hollow rust dot lost weight. Selecting a security, by its dot or its ticker in the table (`?ticker=XOM`), draws its path through every quarter in magenta and fades the rest of the map; without a selection the biggest change is shown. The sentence above the plot and the table below it split the change in Avg Weight into two parts that add up exactly:

- **From holders** — the change in the share of managers holding it × the average of the two position sizes.
- **From position size** — the change in the average position × the average of the two holder shares. Share prices move this as well as buying and selling do.

A security that fewer than 0.1% of managers held in the comparison quarter, such as one that has since gone public, has no trail and counts as zero there, with its whole change under From holders. The table carries every value in the plot, eight rows at first and all 40 on request.

`/api/map` takes no parameters and returns the reporting periods, oldest first, with their universe sizes, and for each security one `[share of managers holding %, Avg Weight %]` pair per period, or `null` where nobody in the universe held it.

### Unmapped securities

By default the list contains only securities that have a ticker. Rows whose `securities.ticker` is blank — a CUSIP that neither the exact OpenFIGI lookup nor the SEC issuer-name match resolved — are dropped in all three lists before sorting, paging, and counting, so `count` reflects the filtered list (Movers evaluates the P−k side first and drops an unmapped security only afterwards). The Map never includes them. Append `?unmapped=include` to any list URL to show them; they render with an em dash in the Ticker column and their SEC issuer name. The switch travels with view, sort, and page changes, is omitted from the URL at the default, and has no visible control. `/api/dashboard` takes the same `unmapped` ∈ `exclude`, `include` parameter (default `exclude`), echoes the effective value, and answers 400 to anything else.

### Metric definitions

The metrics come from per-period rollups (`dashboard_period_stats`, `security_weight_stats`) that the database build materializes from the canonical snapshots. With P the latest reporting period and P−k the period k quarters earlier:

- **Weight universe.** For each period, every manager whose filing is `COMPLETE` and whose reported total value is positive. N is the size of that set.
- **Holding.** A manager holds a security in a period when it reports at least one non-option position for it, in any amount type and at any value. Long puts and calls never count as holdings.
- **Manager weight.** The summed reported value of the manager's non-option positions in the security divided by the manager's full reported 13F value for that period, options included.
- **Avg Weight** (Top Holdings) is 100 × the sum of manager weights over the whole universe ÷ N, so non-holders contribute zero. It is the equal-weighted average portfolio weight across all complete filers, not the average among holders. Rows are every security held by at least one universe manager in P, ordered by Avg Weight, then holder count, then CUSIP. The arrow compares P with P−1: ▲ more concentrated, ▼ less concentrated, — unchanged (a security absent from P−1 counts as zero there; with no P−1 at all every row is —).
- **New Holders** (Fresh Initiations) counts managers with `COMPLETE` filings in both P and P−1 that hold the security in P and did not hold it in P−1. It is "new versus the prior quarter", not "never held in any archive". Rows are securities with at least one new holder, ordered by New Holders, then Avg Weight, then CUSIP. The arrow compares the count with the same security's New Holders in P−1: ▲ more first-time holders than last quarter, ▼ fewer, — equal (a security with no prior row counts as zero there).
- **Weight Change** (Top Movers) is Avg Weight in P minus Avg Weight in P−k, in percentage points, over the union of securities with a rollup row in either period; a security missing from one side is zero there. Gainers are positive changes, largest first; Losers are negative changes, most negative first; exact zeros appear on neither side. When P−k predates the oldest archive the view is empty.

Precision: Avg Weight and Weight Change show one decimal at or above 1 and two decimals below (`2.1%`, `0.45%`, `+0.12pp`, `−1.3pp`); New Holders is an integer with thousands separators (`1,045 new`); prices show two decimals; Day Change and YTD show one decimal with an explicit sign. `/api/dashboard` rounds metrics to four decimals. Lists longer than 100 rows page with plain Previous / Next links.

### Sorting

Clicking a column header sorts the whole list by that column (the API sorts before paging, so `count` never changes and page 1 always holds the extremes); clicking the active header flips the direction. The active header is charcoal and underlined with a trailing `↑`/`↓`, and `aria-sort` reflects it. The metric column starts at the view's own default order (largest first; Losers most negative first), Price, Day and YTD start descending, and Ticker, Name and Sector start ascending. Text sorts are case-insensitive; rows with no ticker (only visible with `unmapped=include`), no sector, or no price (symbol missing from the cache, or no close on the mark date) sort last in both directions and then keep the view's default order, so a price sort against an absent cache is simply the default list. Switching views resets the sort; changing the Movers side or timeframe keeps it. The state travels in the URL as `?sort=<column>&direction=asc|desc` (omitted when equal to the view's defaults), and `/api/dashboard` takes the same two parameters: `sort` ∈ `metric`, `ticker`, `name`, `price`, `day`, `ytd`, `sector` (default `metric`) and `direction` ∈ `asc`, `desc` (default `desc`, or `asc` for `view=movers&side=losers`); the response echoes the effective values and anything else is a 400. The headers are plain text links, not buttons or icons.

### Names, sectors, and prices

Names and sectors are a static ticker-keyed mapping in `data/sectors.json` (see [Data sources and refresh](#data-sources-and-refresh)). A security without a screener entry falls back to its SEC issuer name and an empty sector; a security without a ticker does the same but is hidden unless `unmapped=include` is set. Sectors are abbreviated to at most four characters (`Tech`, `Hlth`, `Fin`, `Disc`, `Stpl`, `Indu`, `Enrg`, `Util`, `RE`, `Matl`, `Tele`, `Misc`, `ETF`). All-caps SEC issuer names are title-cased for display.

Price, Day Change, and YTD come from the offline `data/prices.sqlite` cache; the server attaches it read-only for dashboard requests only and never fetches prices itself. Price is the close on the cache's common mark date; Day Change compares it with the previous cached close; YTD compares it with the last close of the prior December. A ticker with no close on the mark date shows `—`, and when the cache is absent every price field is `—` (`price_available: false`).

### What the numbers are not

The dashboard shows quarter-end reported snapshots and their changes, lagged by the 45-day filing window. Average weights are not portfolio value or performance, weight changes are not confirmed purchases or sales — price moves, splits, and a manager changing its reporting entity all move them — and a fresh initiation is a disclosed first-time position relative to the prior quarter, not a recommendation. Nothing on the dashboard is investment advice.

## Automatic filing updates

The [SEC Form 13F bulk dataset index](https://www.sec.gov/data-research/sec-markets-data/form-13f-data-sets) lists archives by filing window. For example, the September–November 2026 archive primarily contains holdings for September 30. With `SEC_USER_AGENT` set as above, run `make check-filings` for a read-only comparison with the database or `make filings` to apply pending releases.

On an empty checkout the updater starts with March 2023 holdings. On subsequent runs it preserves the existing history and downloads missing ZIPs into a staging directory. Set `ARCHIVE_DIR` to use a different cache directory. Each new release triggers one full rebuild, including any amendments to prior quarters. Before replacement the updater checks historical archive hashes, quarter continuity, the actual reporting periods, the builder's database invariants and the presence of visible holdings. A running dashboard reads the replacement on its next request. With no new archive, the updater skips the downloads and rebuild. It does not monitor individual EDGAR submissions or search for revisions under unchanged filenames.

### Daily checks on Linux

To install the user timer, run these commands in the checkout after setting `SEC_USER_AGENT`. The timer runs at 08:00 local time and catches up after downtime when the user service manager starts. The optional `notify-send` command provides desktop notifications on updates and failures.

```bash
mkdir -p ~/.config/13f ~/.config/systemd/user
printf 'DASHBOARD_DIR="%s"\nSEC_USER_AGENT="%s"\n' "$PWD" "${SEC_USER_AGENT:?Set SEC_USER_AGENT first}" > ~/.config/13f/refresh.env
cp systemd/13f-refresh.{service,timer} ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now 13f-refresh.timer
```

If using a separate cache, add `ARCHIVE_DIR` with its absolute path to `~/.config/13f/refresh.env`. Use `systemctl --user start 13f-refresh.service` to run immediately, `journalctl --user -u 13f-refresh.service` for the log and `systemctl --user disable --now 13f-refresh.timer` to stop scheduled checks.

### Daily checks beside the Docker deployment

`compose.filings.yml` runs the updater as its own container, separate from the web service. It reuses the `13f-dashboard:latest` image and the same data directory, checks once a day, and retries hourly after a failure. Archives are cached in `data/archives`. The web container keeps serving the old snapshot until the new one passes validation and needs no restart afterwards. A second container, `prices`, refreshes `data/prices.sqlite` when it starts and then at 02:30 UTC every day; after a failure the existing prices stay in place and it tries again in six hours. Put `compose.filings.yml`, `refresh_filings.py`, `build_database.py`, and `refresh_fund_signals.py` in one directory on the host, with a `.env` beside them:

```bash
DASHBOARD_DATA_DIR=/absolute/path/to/13F/data
DASHBOARD_DATA_GID=1000   # stat -c %g data
SEC_USER_AGENT="13F Dashboard your-email@example.com"
```

```bash
docker compose -f compose.filings.yml up -d
docker compose -f compose.filings.yml logs -f updater
```

The scripts are mounted from that directory, so copy them again when they change, and always when `SCHEMA_VERSION` does; the updater refuses to run against a database with a different schema. The replaced snapshot stays at `data/13f.previous.sqlite`. To roll back, stop the updater first (it would otherwise republish the pending quarter), then rename that file to `data/13f.sqlite`.

## Data sources and refresh

Everything under `data/` is derived from, or cached for, the archives. Five inputs, five refresh paths:

**Filings → `data/13f.sqlite`.** `make filings` obtains the SEC’s `*_form13f.zip` bulk datasets as described in [Automatic filing updates](#automatic-filing-updates). `python3 server.py` builds the database on first run and rebuilds whenever an archive or any JSON input below changes (identity is a content hash, not a timestamp); `python3 build_database.py --force` rebuilds on demand (roughly ten minutes, about 1 GB of RAM). Besides the dashboard rollups the build still materializes older per-security and per-manager change rollups and honours `data/starred_funds.json` (every listed CIK must exist in the archives or the build fails); the dashboard reads neither, and they are left in place because removing them is a schema bump and a full rebuild.

**Prices → `data/prices.sqlite`.** Daily closes from Nasdaq's [Historical Quotes interface](https://www.nasdaq.com/market-activity/quotes/historical), covering every security with a non-blank ticker (about 2,300 symbols including ETFs, which are fetched through Nasdaq's ETF route). Nasdaq does not list some of them, mostly over-the-counter and delisted securities, and those rows show `—`. The cached closes are retrospectively split-adjusted. Refresh with:

```bash
make prices     # prices only
make signals    # prices, plus a data/fund_signals.sqlite sidecar that the dashboard does not read
```

The refresh writes `data/prices.sqlite` atomically. It asks for one symbol at a time, because Nasdaq refuses every request for a while after a burst, so a full refresh can take an hour. If Nasdaq does refuse, it waits up to three times before giving up. Symbols that already have the latest close are skipped, so running it again on the same day only fills gaps, and a result that prices noticeably fewer symbols never replaces the existing cache. It needs the main database to exist and needs network; HTTP requests never fetch market data, and a refreshed cache is picked up on the next request without a restart.

**Sectors and market caps → `data/sectors.json`, `data/market_caps.json`.** One download of the [Nasdaq Stock Screener](https://www.nasdaq.com/market-activity/stocks/screener) merged with the [Nasdaq ETF Screener](https://www.nasdaq.com/market-activity/etf/screener) (ETFs receive the sector `ETF`; stock names are cleaned of `Common Stock`-style suffixes). The dashboard uses `sectors.json` for names and sectors; `market_caps.json` is a hash-tracked build input the dashboard does not read. Both are snapshot data as of retrieval, and a change to either invalidates the database:

```bash
python3 refresh_market_caps.py      # writes data/market_caps.json and data/sectors.json (--skip-sectors / --sectors-output)
python3 build_database.py --force
```

**Tickers → `data/cusip_tickers.json`.** Database builds read CUSIP → ticker mappings from this cache when it exists. To build or resume it and fill blank ticker fields in the current database:

```bash
python3 enrich_tickers.py --limit 250 --update-db
```

The enrichment prefers exact CUSIP mappings from OpenFIGI, then uses the official SEC company-ticker file only when issuer matching is uniquely resolvable. Verified exceptional mappings live in the cache's provenance-bearing `manual_overrides` object without erasing automated lookup diagnostics. Ambiguous or missing mappings remain blank (and therefore hidden from the dashboard by default), existing database tickers are not overwritten, and progress is cached atomically so later runs resume safely. Preview candidates without network access or writes with `--dry-run`. Set `OPENFIGI_API_KEY` for usable rate limits and `SEC_USER_AGENT` for the SEC file.

**CUSIP changes → `data/cusip_successors.json`.** An issuer gets a new CUSIP when it changes its name, moves its legal home, forms a holding company, or reverse-splits its stock. Without a mapping the old and new numbers are two securities, and the change looks like a mass exit from one and a mass initiation of the other. This reviewed file maps each replaced CUSIP to its current one; the build loads both under the current CUSIP and fails if the file is missing or malformed. After each new quarter, list the changes the file does not cover yet:

```bash
make cusip-changes                  # read-only, no network; about a second
```

The finder compares managers' holdings between adjacent quarters: filers that dropped one CUSIP and picked up another in the same quarter, with share counts that moved by one common ratio. It only proposes pairs. Check each against a company or SEC notice, then add it to `successors` (same issuer and share class) or `not_successors` (mergers, spin-offs, split-offs, and other look-alikes, with the reason), and rebuild. Changes held by fewer than 20 managers are not reported unless `--min-managers` is lowered.

Ticker enrichment, the screener refresh, the price refresh, and the outbound Yahoo Finance links require internet access. Browsing the existing local snapshot does not.

## Deploying with Docker

The repository ships a `Dockerfile`, a `.dockerignore`, and a `docker-compose.yml` for running the dashboard as a read-only container behind a reverse proxy (the compose file is written for Traefik at `https://soto.wiktor.io/13f`). The image is `python:3.13-slim` plus the scripts, the three static assets, the tests, and the README — no `pip` and no `npm`; `make` and Debian's `nodejs` are the only extra packages, installed so that `make signals` and `make verify-fast` also work inside the container. It runs as the non-root user `app` (uid/gid 1000), listens on `0.0.0.0:8080`, and reads everything from the `/app/data` volume. Source archives are never copied into the image: `.dockerignore` excludes `*_form13f.zip`, `data/`, `artifacts/`, bytecode caches, and `.github/`.

### What goes in `data/`

Build on a machine that has the archives, then ship the `data/` directory (about 2.1 GB, most of it `13f.sqlite`):

- `13f.sqlite` — the main database from `python3 build_database.py --force`. Required.
- `cusip_tickers.json`, `market_caps.json`, `sectors.json`, `starred_funds.json`, `cusip_successors.json` — the build inputs. Keep them next to the database so a `make signals` or a rebuild inside the container sees the same mappings; `starred_funds.json` and `cusip_successors.json` are bundled, the others come from `enrich_tickers.py` and `refresh_market_caps.py`.
- `prices.sqlite` — from `make signals`. Optional, but without it — or if uid 1000 cannot read it — every Price / Day / YTD cell is `—`; the server then logs `NOTICE: price columns will show '—': <reason>` at startup (`docker compose logs 13f`). The same refresh also leaves a `fund_signals.sqlite` the dashboard never reads; shipping it is harmless.
- `company_tickers_exchange.json` — the SEC ticker file cached by `enrich_tickers.py`. Optional.

```bash
python3 build_database.py --force          # locally, with the archives present
make signals                               # optional; needs network
make verify                                # trust mode skips the freshness check, so gate the snapshot here
rsync -av --progress data/ user@vps:/srv/13f/data/
```

### Start it

On the VPS, with the sources and `data/` side by side (the compose file bind-mounts `./data`):

```bash
chown -R 1000:1000 data                    # the container runs as uid/gid 1000
docker compose up -d --build
docker compose logs -f 13f                 # prints the public URL, http://0.0.0.0:8080/13f/
docker compose ps                          # healthy once ${BASE_PATH}/api/meta answers (start period 30 s, every 60 s)
```

The container prints the non-loopback warning because it binds `0.0.0.0` — that is expected inside a container whose only route in is the proxy — and, in trust mode, `NOTICE: trusting data/13f.sqlite without re-hashing source archives (--trust-database)`.

### Configuration

The entrypoint is `python3 server.py --host 0.0.0.0 --port 8080`; everything else comes from the environment (each variable has a matching CLI flag for running outside Docker):

- `BASE_PATH` / `--base-path` — the public URL prefix, e.g. `/13f` (default empty, i.e. served at `/`). Must start with `/`, no trailing slash. The server accepts requests both with and without the prefix, rewrites root-absolute `href`/`src` attributes in `dashboard.html` to carry it, and `dashboard.js` derives it from its own `<script src>` at load time, so `/api/...` fetches and the routes (`/13f/`, `/13f/initiations`, `/13f/movers`, `/13f/map`, `/13f/about`) follow it.
- `TRUST_DATABASE` / `--trust-database` (`1`, `true`, or `yes`) — start from an existing `data/13f.sqlite` and check only that its `schema_version` matches; skip hashing the source archives and JSON inputs. Implies `--no-build`; the container never builds in this mode. This is what the compose file uses, because the archives are not shipped.
- `ARCHIVE_DIR` — where `server.py` and `build_database.py --source-dir` look for `*_form13f.zip` (default: the application directory). Only needed when the container should verify or rebuild the database itself.

Traefik: the compose file routes ``Host(`soto.wiktor.io`) && (Path(`/13f`) || PathPrefix(`/13f/`))`` straight to port 8080 with `BASE_PATH=/13f`, so no `stripprefix` middleware is needed. The commented `stripprefix` labels also work — unprefixed paths are still served — but keep `BASE_PATH` set either way so the HTML links, the API calls, and the health check carry the right prefix. Without a proxy, publish the port instead (`ports: ["127.0.0.1:8080:8080"]`) and leave `BASE_PATH` empty.

### Refresh and rebuild inside the container

```bash
docker compose exec 13f make signals            # network; rewrites prices.sqlite atomically
docker compose exec 13f make verify-fast        # fixture-only gate, runs fine in the image
```

The server opens SQLite per request and attaches the price cache afresh each time (checking only that it has the expected `bars`/`metadata` tables), so a refreshed `prices.sqlite` is visible on the next request without a restart. A full rebuild needs the archives: mount them (`./archives:/app/archives:ro`), set `ARCHIVE_DIR=/app/archives`, drop `TRUST_DATABASE`, and run `docker compose exec 13f python3 build_database.py --force` — expect about 1 GB of RAM and roughly ten minutes; the new database is swapped in atomically and served on the next request. Rebuilding locally and `rsync`ing `13f.sqlite` again is usually simpler.

## Verification

Run the complete release gate with:

```bash
make verify
```

This compiles the Python sources, checks `dashboard.js` with Node, audits `dashboard.html` (no inline scripts, no duplicate IDs, only the allowlisted assets, every required element ID present), runs the standard-library unit and HTTP integration suite, proves that the production database is fresh and internally consistent, exercises the three API endpoints with response-time budgets, and completes a direct headless-Chromium walkthrough. The browser gate covers the three lists, the Map (selection, timeframes, table and phone layout), sorting and paging, stale-response races, loading/error/retry semantics, About metadata deduplication and build fingerprint, AA text contrast, visible keyboard focus, and phone layouts at 375×812 and 360×740. It asserts no horizontal overflow, correct sticky/single-line/three-line layout, and at least 44px hit targets. Its JSON report and desktop/mobile screenshots are written to `artifacts/`.

For a fast deterministic check that never reads, builds, or requires the full production database or Chromium, use:

```bash
make verify-fast
```

The fast path creates a tiny temporary schema-current SQLite fixture, runs the same helper/security/schema tests, validates database invariants, and times fixture-backed API smoke requests. CI invokes this path through `python3 verify.py --ci`; the workflow is defined in `.github/workflows/verify.yml` and never rebuilds full data.

Useful focused commands are:

```bash
make test       # standard-library unittest suite
make browser    # full-data Chromium walkthrough and screenshots
python3 verify.py --skip-browser
python3 verify.py --api-budget 8
```

Set `CHROMIUM` or pass `--chromium /path/to/chromium` when the executable is not on `PATH`. Full verification does not silently rebuild a missing or stale snapshot; it reports the required `python3 build_database.py --force` command instead.

## Snapshot and disclosure policy

- CIKs are normalized to ten digits and CUSIPs to uppercase before matching. A replaced CUSIP is loaded under the issuer's current one, per the reviewed `data/cusip_successors.json`; a manager that reports both has the rows added together.
- For each manager and report period, the latest original or `RESTATEMENT` is the base; later `NEW HOLDINGS` amendments supplement that base. Amendments and restatements replace the originals; the dashboard never double-counts a manager-quarter.
- Every effective filing part is reconciled against available SEC summary entry and value totals. A mismatch stays in the database but is downgraded to partial and excluded from the weight universe and from every comparison.
- Notice reports, combination reports, confidential omissions, summary discrepancies, and unknown amendment chains are kept but marked non-comparable, so they never feed Avg Weight, New Holders, or Weight Change.
- A holding is a non-option position; long puts and calls are tracked separately and never count.
- New Holders requires complete manager filings in both adjacent quarters. Missing or partial coverage is not comparable, not zero.
- Quarter-end snapshots are never summed across periods; repeated snapshots are not portfolio value or investment performance.

Form 13F reports gross-long covered securities and long put/call options, as of the last day of the quarter and up to 45 days late. It omits short stock, written options, cash, most bonds, and most non-US holdings, so nothing here can determine a manager's complete long/short or hedged exposure. Nothing shown is investment advice.
