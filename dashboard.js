'use strict';

const $ = (selector, root = document) => root.querySelector(selector);
const $$ = (selector, root = document) => Array.from(root.querySelectorAll(selector));

const PAGE_SIZE = 100;
const MAX_PAGE = 100000;
// Public prefix the app is served under (e.g. "/13f" behind a reverse proxy): derived from this script's own URL
// so one build works at any mount point. Every history URL and API request carries it.
const BASE_PATH = new URL(document.currentScript?.src ?? '/', location.href).pathname.replace(/\/[^/]*$/, '');
// The server fingerprints this script's URL (?v=<content hash>); About shows it so a deployment can be identified.
const BUILD_VERSION = new URL(document.currentScript?.src ?? '/', location.href).searchParams.get('v') || '';
// The dashboard is the landing page: holdings at the root, the other views one segment below it. The root
// view's URL is BASE_PATH + '/' ('/' when unprefixed). About is a static page: it carries no query state.
const VIEW_ROUTES = {holdings: '', initiations: '/initiations', movers: '/movers', map: '/map', about: '/about'};
// Pre-landing-page URLs still resolve (the server serves them too) but are never emitted.
const LEGACY_ROUTE_VIEWS = {'/dashboard': 'holdings', '/dashboard/initiations': 'initiations', '/dashboard/movers': 'movers'};
const ROUTE_VIEWS = {
  ...Object.fromEntries(Object.entries(VIEW_ROUTES).map(([view, path]) => [path || '/', view])),
  ...LEGACY_ROUTE_VIEWS
};
const VIEW_PATHS = Object.fromEntries(Object.entries(VIEW_ROUTES).map(([view, path]) => [view, BASE_PATH + (path || '/')]));
// Securities without a ticker are hidden unless the URL says ?unmapped=include (a documented switch, no control).
const UNMAPPED_VALUES = new Set(['exclude', 'include']);
const VIEW_TITLES = {holdings: 'Top Holdings', initiations: 'Fresh Initiations', movers: 'Top Movers', map: 'Map', about: 'About'};
const SIDES = new Set(['gainers', 'losers']);
// Sort column -> the direction selected when the column is first clicked. The metric column starts at the view's
// own default (viewDirection), which is also the direction the URL and the API assume when none is given.
const SORT_DEFAULTS = new Map([
  ['metric', null], ['ticker', 'asc'], ['name', 'asc'], ['price', 'desc'], ['day', 'desc'], ['ytd', 'desc'],
  ['sector', 'asc']
]);
const DIRECTION_VALUES = new Set(['asc', 'desc']);
const SORT_GLYPHS = new Map([['asc', '↑'], ['desc', '↓']]);
const METRIC_LABELS = {holdings: 'Avg Weight', initiations: 'New Holders', movers: 'Weight Change'};
const DIRECTIONS = new Map([['up', ['▲', 'Up']], ['down', ['▼', 'Down']], ['flat', ['—', 'Unchanged']]]);
const SECTOR_ABBREVIATIONS = new Map([
  ['Technology', 'Tech'], ['Health Care', 'Hlth'], ['Finance', 'Fin'], ['Consumer Discretionary', 'Disc'],
  ['Consumer Staples', 'Stpl'], ['Industrials', 'Indu'], ['Energy', 'Enrg'], ['Utilities', 'Util'],
  ['Real Estate', 'RE'], ['Basic Materials', 'Matl'], ['Telecommunications', 'Tele'], ['Miscellaneous', 'Misc'],
  ['ETF', 'ETF']
]);
const NAME_TOKENS = new Map([
  ['INC', 'Inc'], ['CO', 'Co'], ['LP', 'LP'], ['LLC', 'LLC'], ['PLC', 'PLC'], ['SA', 'SA'], ['NV', 'NV'], ['AG', 'AG'],
  ['SE', 'SE'], ['ETF', 'ETF'], ['ADR', 'ADR'], ['ADS', 'ADS'], ['USA', 'USA'], ['US', 'US'], ['AB', 'AB'], ['ASA', 'ASA'],
  ['SPA', 'SpA'], ['NA', 'NA'], ['DE', 'DE'], ['DEL', 'Del'], ['TR', 'Tr'], ['FD', 'Fd'], ['FDS', 'Fds']
]);

// `meta` caches the one /api/meta response the About page needs; `metaRequest` also shares an in-flight request
// when someone leaves and re-enters About before that response arrives.
const state = {view: 'holdings', horizon: 1, side: 'gainers', sort: 'metric', direction: 'desc', page: 1, unmapped: 'exclude', count: 0, requestId: 0, meta: null, metaRequest: null, ticker: '', map: null, mapHover: '', mapAll: false};

const fmtInt = new Intl.NumberFormat('en-US', {maximumFractionDigits: 0});
const MONTHS = new Map([
  ['JAN', 'Jan'], ['FEB', 'Feb'], ['MAR', 'Mar'], ['APR', 'Apr'], ['MAY', 'May'], ['JUN', 'Jun'], ['JUL', 'Jul'],
  ['AUG', 'Aug'], ['SEP', 'Sep'], ['OCT', 'Oct'], ['NOV', 'Nov'], ['DEC', 'Dec']
]);
const fmtMoney = new Intl.NumberFormat('en-US', {minimumFractionDigits: 2, maximumFractionDigits: 2});
const esc = (value) => String(value ?? '').replace(/[&<>'"]/g, character => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', "'": '&#39;', '"': '&quot;'}[character]));
const toNumber = (value) => {
  if (value == null || value === '') return null;
  const number = Number(value);
  return Number.isFinite(number) ? number : null;
};
// Round to the digits actually displayed so sign and colour never disagree with the printed digits
// (-0.04 -> -0, which signOf/changeClass treat as unsigned/neutral).
const roundTo = (value, digits) => Number(value.toFixed(digits));
const signOf = (value) => value > 0 ? '+' : value < 0 ? '−' : '';
const fmtWeight = (value) => value == null ? '—' : `${Math.abs(value) >= 1 ? value.toFixed(1) : value.toFixed(2)}%`;
const fmtNewHolders = (value) => value == null ? '—' : `${fmtInt.format(value)} new`;
// Movers: the sign follows the server's direction (losers are selected on the unrounded change and can
// arrive as -0.0, which `value < 0` would print as '+'); the value alone decides only when no direction is given.
const fmtWeightChange = (value, direction) => {
  if (value == null) return '—';
  const negative = direction === 'down' || (direction !== 'up' && (value < 0 || Object.is(value, -0)));
  return `${negative ? '−' : '+'}${Math.abs(value) >= 1 ? Math.abs(value).toFixed(1) : Math.abs(value).toFixed(2)}pp`;
};
const fmtPrice = (value) => value == null ? '—' : `$${fmtMoney.format(value)}`;
const fmtPct = (value) => {
  if (value == null) return '—';
  const rounded = roundTo(value, 1);
  return `${signOf(rounded)}${Math.abs(rounded).toFixed(1)}%`;
};
const changeClass = (value) => value > 0 ? 'positive' : value < 0 ? 'negative' : 'neutral';
const displayPct = (value) => {
  const number = toNumber(value);
  return number == null ? null : roundTo(number, 1);
};

function fmtMetric(view, value, direction) {
  const number = toNumber(value);
  if (view === 'initiations') return fmtNewHolders(number);
  if (view === 'movers') return fmtWeightChange(number, direction);
  return fmtWeight(number);
}

function sectorAbbreviation(sector) {
  const text = String(sector ?? '').trim();
  if (!text) return '—';
  return SECTOR_ABBREVIATIONS.get(text) || Array.from(text).slice(0, 4).join('');
}

function titleCaseToken(token) {
  const match = /^([^A-Za-z]*)([A-Za-z]+)([^A-Za-z]*)$/.exec(token);
  const fixed = match ? NAME_TOKENS.get(match[2].toUpperCase()) : null;
  if (fixed) return `${match[1]}${fixed}${match[3]}`;
  return token.toLowerCase().replace(/[a-z][a-z']*/g, run => run[0].toUpperCase() + run.slice(1));
}

function displayName(name, issuer) {
  const raw = String(name || issuer || '').trim();
  if (!raw) return '—';
  if (/[a-z]/.test(raw)) return raw;
  return raw.split(/\s+/).map(token => token === '&' ? token : titleCaseToken(token)).join(' ');
}

const yahooUrl = (ticker) => `https://finance.yahoo.com/quote/${encodeURIComponent(ticker.replace(/\//g, '-'))}`;

function rowHtml(row, view) {
  const ticker = String(row.ticker ?? '').trim();
  const direction = DIRECTIONS.has(row.direction) ? row.direction : 'flat';
  const [glyph, label] = DIRECTIONS.get(direction);
  const name = displayName(row.name, row.issuer);
  const href = ticker ? esc(yahooUrl(ticker)) : '';
  const price = toNumber(row.price);
  const day = displayPct(row.day_change);
  const ytd = displayPct(row.ytd_change);
  // `unpriced` marks the "—" cells so the phone layout can drop its " today" / " YTD" suffixes.
  const unpriced = (value) => value == null ? ' unpriced' : '';
  // One DOM for both layouts: the cells are grouped into three lines for phones; on desktop the lines are
  // display: contents and every cell is placed in its own grid column by class, so this order is irrelevant there.
  return `<div class="dash-row" role="row" data-cusip="${esc(row.cusip)}">
    <div class="dash-line dash-line-1" role="presentation">
      ${ticker ? `<span class="dash-cell dash-ticker" role="cell"><a href="${href}" target="_blank" rel="noreferrer">${esc(ticker)}</a></span>` : '<span class="dash-cell dash-ticker dash-missing" role="cell">—</span>'}
      <span class="dash-cell dash-direction ${direction}" role="cell" aria-label="${label}">${glyph}</span>
      <span class="dash-cell dash-metric" role="cell">${esc(fmtMetric(view, row.metric, direction))}</span>
    </div>
    <div class="dash-line dash-line-2" role="presentation">
      <span class="dash-cell dash-name" role="cell">${ticker ? `<a href="${href}" target="_blank" rel="noreferrer">${esc(name)}</a>` : esc(name)}</span>
      <span class="dash-cell dash-sector" role="cell">${esc(sectorAbbreviation(row.sector))}</span>
    </div>
    <div class="dash-line dash-line-3" role="presentation">
      <span class="dash-cell dash-price${unpriced(price)}" role="cell">${esc(fmtPrice(price))}</span>
      <span class="dash-cell dash-day ${changeClass(day)}${unpriced(day)}" role="cell">${esc(fmtPct(day))}</span>
      <span class="dash-cell dash-ytd ${changeClass(ytd)}${unpriced(ytd)}" role="cell">${esc(fmtPct(ytd))}</span>
    </div>
  </div>`;
}

async function api(path, params = '') {
  const query = String(params);
  let response;
  try {
    response = await fetch(`${BASE_PATH}${path}${query ? `?${query}` : ''}`);
  } catch (_) {
    throw new Error('unreachable');
  }
  if (!response.ok) throw new Error(`status ${response.status}`);
  const data = await response.json();
  if (data == null || typeof data !== 'object') throw new Error('empty');
  return data;
}

const boundedInt = (value, min, max, fallback) => {
  const number = /^\d+$/.test(String(value ?? '')) ? Number(value) : NaN;
  return Number.isInteger(number) && number >= min && number <= max ? number : fallback;
};

// The view's default direction (what an omitted `direction` means in URLs and API requests): largest first,
// except movers losers where the most negative change comes first.
const viewDirection = (route) => route.view === 'movers' && route.side === 'losers' ? 'asc' : 'desc';
// The direction a column starts in when it is selected.
const startDirection = (route, sort) => SORT_DEFAULTS.get(sort) || viewDirection(route);
const flip = (direction) => direction === 'asc' ? 'desc' : 'asc';

// A path with the public prefix removed when present; the bare prefix is the root. Unprefixed paths still
// resolve (the server accepts them too).
function unprefixedPath(pathname) {
  const prefixed = BASE_PATH && (pathname === BASE_PATH || pathname.startsWith(`${BASE_PATH}/`));
  return (prefixed ? pathname.slice(BASE_PATH.length) : pathname) || '/';
}

// The view named by a path: the root, '/initiations', '/movers', '/about', or a legacy '/dashboard…' alias.
// Anything else, including a trailing slash on a sub-path, is the holdings default.
function viewFromPath(pathname) {
  return ROUTE_VIEWS[unprefixedPath(pathname)] || 'holdings';
}

// The About page has no query state: whatever the URL carries is ignored and never re-emitted.
const ABOUT_ROUTE = {view: 'about', horizon: 1, side: 'gainers', sort: 'metric', direction: 'desc', page: 1, unmapped: 'exclude'};
// The map's own query state: the comparison quarter (1-4 back, or the first one) and the selected ticker.
const MAP_HORIZON = 4;
const mapRoute = (horizon = MAP_HORIZON, ticker = '') => ({...ABOUT_ROUTE, view: 'map', horizon, ticker});

function routeFromUrl(url = new URL(location.href)) {
  const view = viewFromPath(url.pathname);
  if (view === 'about') return {...ABOUT_ROUTE};
  const params = url.searchParams;
  if (view === 'map') {
    const ticker = (params.get('ticker') ?? '').toUpperCase();
    return mapRoute(params.get('horizon') === 'all' ? 'all' : boundedInt(params.get('horizon'), 1, 4, MAP_HORIZON),
      /^[A-Z0-9./-]{1,16}$/.test(ticker) ? ticker : '');
  }
  const movers = view === 'movers';
  const route = {
    view,
    horizon: movers ? boundedInt(params.get('horizon'), 1, 4, 1) : 1,
    side: movers && SIDES.has(params.get('side')) ? params.get('side') : 'gainers',
    sort: SORT_DEFAULTS.has(params.get('sort')) ? params.get('sort') : 'metric',
    page: boundedInt(params.get('page'), 1, MAX_PAGE, 1),
    unmapped: UNMAPPED_VALUES.has(params.get('unmapped')) ? params.get('unmapped') : 'exclude'
  };
  const direction = params.get('direction');
  route.direction = DIRECTION_VALUES.has(direction) ? direction : viewDirection(route);
  return route;
}

function routeUrl(route) {
  if (route.view === 'about') return VIEW_PATHS.about;
  const params = new URLSearchParams();
  if (route.view === 'map') {
    if (route.horizon !== MAP_HORIZON) params.set('horizon', String(route.horizon));
    if (route.ticker) params.set('ticker', route.ticker);
    return `${VIEW_PATHS.map}${params.size ? `?${params}` : ''}`;
  }
  if (route.view === 'movers') {
    if (route.horizon !== 1) params.set('horizon', String(route.horizon));
    if (route.side !== 'gainers') params.set('side', route.side);
  }
  if (route.sort !== 'metric') params.set('sort', route.sort);
  if (route.direction !== viewDirection(route)) params.set('direction', route.direction);
  if (route.page > 1) params.set('page', String(route.page));
  if (route.unmapped === 'include') params.set('unmapped', route.unmapped);
  return `${VIEW_PATHS[route.view]}${params.size ? `?${params}` : ''}`;
}

// A view's default route (first page, default sort) reached from the header links; only the unmapped switch travels.
function viewRoute(view) {
  if (view === 'map') return mapRoute();
  const route = {view, horizon: 1, side: 'gainers', sort: 'metric', page: 1, unmapped: state.unmapped};
  route.direction = viewDirection(route);
  return route;
}

// Side/horizon changes keep the sort. The metric column keeps whether it is at its start direction or flipped
// rather than the literal direction, so Gainers (largest first) -> Losers lands on most-negative first, not least.
function moversRoute(horizon, side) {
  const flipped = state.direction !== startDirection(state, state.sort);
  const route = {view: 'movers', horizon, side, sort: state.sort, page: 1, unmapped: state.unmapped};
  const base = startDirection(route, state.sort);
  route.direction = flipped ? flip(base) : base;
  return route;
}

// Header link target: the active column flips direction, any other column starts at its own direction.
function sortRoute(sort) {
  const direction = sort === state.sort ? flip(state.direction) : startDirection(state, sort);
  return {view: state.view, horizon: state.horizon, side: state.side, sort, direction, page: 1, unmapped: state.unmapped};
}

function setActive(link, active) {
  link.classList.toggle('active', active);
  if (active) link.setAttribute('aria-current', 'page');
  else link.removeAttribute('aria-current');
}

function renderChrome() {
  const about = state.view === 'about';
  const map = state.view === 'map';
  document.title = `13F Dashboard — ${VIEW_TITLES[state.view]}`;
  $('#dashLogo').href = routeUrl(viewRoute('holdings'));
  $$('#dashNav a').forEach(link => {
    setActive(link, link.dataset.view === state.view);
    link.href = routeUrl(viewRoute(link.dataset.view));
  });
  revealInRow($('#dashNav'), $('#dashNav a.active'));
  // About and the map replace the table and everything around it; the table chrome comes back on the next view change.
  $('#dashAbout').hidden = !about;
  $('#dashTable').hidden = about || map;
  if (!map) $('#dashMap').hidden = true;
  $$('#mapHorizon a').forEach(link => {
    setActive(link, map && link.dataset.horizon === String(state.horizon));
    link.href = routeUrl(mapRoute(link.dataset.horizon === 'all' ? 'all' : Number(link.dataset.horizon), map ? state.ticker : ''));
  });
  if (about || map) {
    $('#dashControls').hidden = true;
    $('#dashStatus').hidden = true;
    $('#dashPager').hidden = true;
    return;
  }
  $('#dashTable').setAttribute('aria-label', VIEW_TITLES[state.view]);
  $('#dashControls').hidden = state.view !== 'movers';
  $$('#dashSide a').forEach(link => {
    setActive(link, link.dataset.side === state.side);
    link.href = routeUrl(moversRoute(state.horizon, link.dataset.side));
  });
  $$('#dashHorizon a').forEach(link => {
    setActive(link, Number(link.dataset.horizon) === state.horizon);
    link.href = routeUrl(moversRoute(Number(link.dataset.horizon), state.side));
  });
  renderHead();
}

function renderHead() {
  $$('#dashHead [data-sort]').forEach(cell => {
    const sort = cell.dataset.sort;
    const active = sort === state.sort;
    const link = $('a', cell);
    const label = sort === 'metric' ? METRIC_LABELS[state.view] : link.dataset.label || link.textContent.trim();
    link.dataset.label = label;
    link.textContent = label;
    if (active) {
      const glyph = document.createElement('span');
      glyph.className = 'dash-sort-glyph';
      glyph.setAttribute('aria-hidden', 'true');
      glyph.textContent = ` ${SORT_GLYPHS.get(state.direction)}`;
      link.append(glyph);
    }
    link.classList.toggle('active', active);
    link.href = routeUrl(sortRoute(sort));
    cell.setAttribute('aria-sort', active ? (state.direction === 'asc' ? 'ascending' : 'descending') : 'none');
  });
  revealInRow($('#dashHead'), $('#dashHead .dash-sort.active')?.closest('[data-sort]'));
}

// On phones #dashHead and #dashNav are each one sideways-scrolling line: bring the active link inside the side
// padding by scrolling the row itself, never the document. Desktop's rows do not scroll, so this is a no-op there.
function revealInRow(row, link) {
  if (!link || row.scrollWidth <= row.clientWidth) return;
  const style = getComputedStyle(row);
  const rowRect = row.getBoundingClientRect();
  const rect = link.getBoundingClientRect();
  const right = rowRect.right - parseFloat(style.paddingRight);
  const left = rowRect.left + parseFloat(style.paddingLeft);
  if (rect.right > right) row.scrollLeft += Math.ceil(rect.right - right);
  else if (rect.left < left) row.scrollLeft -= Math.ceil(left - rect.left);
}

function setStatus(text, error = false) {
  const status = $('#dashStatus');
  status.classList.toggle('error', error);
  if (error) status.innerHTML = `Data unavailable. <a class="dash-retry" href="${esc(routeUrl(state))}">Retry</a>.`;
  else status.textContent = text;
  status.hidden = false;
}

function setBusy(busy) {
  $('#dashTable').setAttribute('aria-busy', String(busy));
}

function setPagerLink(link, enabled, page) {
  link.classList.toggle('disabled', !enabled);
  if (enabled) link.removeAttribute('aria-disabled');
  else link.setAttribute('aria-disabled', 'true');
  link.href = enabled ? routeUrl({...state, page}) : '#';
}

function renderPager() {
  const pages = Math.ceil(state.count / PAGE_SIZE);
  $('#dashPager').hidden = !(state.count > PAGE_SIZE);
  setPagerLink($('#dashPrev'), state.page > 1, state.page - 1);
  setPagerLink($('#dashNext'), state.page < pages, state.page + 1);
}

function showPeriod(data) {
  const period = $('#dashPeriod time');
  period.dateTime = data.period_date;
  period.textContent = fmtPeriod(data.period);
  $('#dashPeriod').hidden = false;
}

function renderRows(data) {
  const rows = Array.isArray(data.rows) ? data.rows : [];
  showPeriod(data);
  if (state.meta && state.meta.latest_period !== data.period) state.meta = null;
  state.count = Math.max(0, Math.trunc(toNumber(data.count) ?? 0));
  $('#dashRows').innerHTML = rows.map(row => rowHtml(row, state.view)).join('');
  setBusy(false);
  if (rows.length) $('#dashStatus').hidden = true;
  else setStatus('No rows.');
  renderPager();
}

// "31-MAR-2026" (the period label) -> "31 Mar 2026"; anything else is shown as given.
function fmtPeriod(label) {
  const match = /^(\d{1,2})-([A-Z]{3})-(\d{4})$/i.exec(String(label ?? '').trim());
  const month = match && MONTHS.get(match[2].toUpperCase());
  return month ? `${Number(match[1])} ${month} ${match[3]}` : String(label ?? '—');
}

// "about 8,700": the latest quarter's manager count rounded to the nearest hundred.
const fmtManagers = (value) => value == null ? '—' : `about ${fmtInt.format(Math.round(value / 100) * 100)}`;

function renderAbout(meta) {
  const periods = Array.isArray(meta?.periods) ? meta.periods.filter(period => period && period.label) : [];
  const dated = periods.filter(period => period.period_date).sort((a, b) => String(a.period_date).localeCompare(String(b.period_date)));
  const first = dated[0] ?? periods[periods.length - 1];
  const last = dated[dated.length - 1] ?? periods[0];
  const quarters = periods.length || toNumber(meta?.period_count);
  $('#aboutQuarters').textContent = quarters ? fmtInt.format(quarters) : '—';
  $('#aboutSpan').textContent = first && last ? `${fmtPeriod(first.label)} to ${fmtPeriod(last.label)}` : '—';
  $('#aboutManagers').textContent = fmtManagers(toNumber(meta?.distinct_managers));
  $('#aboutBuild').textContent = BUILD_VERSION || '—';
}

// /api/meta is fetched once and kept. Concurrent visits share the same promise; a failed fetch clears that promise
// so the dashes remain and the next visit can retry.
async function loadAbout() {
  if (state.meta) {
    renderAbout(state.meta);
    return;
  }
  renderAbout(null);
  if (!state.metaRequest) {
    state.metaRequest = api('/api/meta')
      .then(meta => {
        state.meta = meta;
        return meta;
      })
      .finally(() => {
        state.metaRequest = null;
      });
  }
  try {
    renderAbout(await state.metaRequest);
  } catch (_) {
    return;
  }
}

async function load() {
  // Bumping the request id also drops any row response still in flight when About takes over.
  const requestId = ++state.requestId;
  if (state.view === 'map') {
    loadMap(requestId);
    return;
  }
  state.map = null;
  $('#dashPeriod').hidden = true;
  if (state.view === 'about') {
    setBusy(false);
    loadAbout();
    return;
  }
  const params = new URLSearchParams({view: state.view});
  if (state.view === 'movers') {
    params.set('horizon', String(state.horizon));
    params.set('side', state.side);
  }
  // The API defaults match the URL's (sort=metric, the view's direction), so default views send nothing extra;
  // any other column travels with an explicit direction so the request is unambiguous on its own.
  if (state.sort !== 'metric') params.set('sort', state.sort);
  if (state.sort !== 'metric' || state.direction !== viewDirection(state)) params.set('direction', state.direction);
  if (state.unmapped === 'include') params.set('unmapped', state.unmapped);
  params.set('page', String(state.page));
  params.set('size', String(PAGE_SIZE));
  $('#dashRows').innerHTML = '';
  $('#dashPager').hidden = true;
  setBusy(true);
  setStatus('Loading…');
  let data;
  try {
    data = await api('/api/dashboard', params);
  } catch (_) {
    if (requestId === state.requestId) {
      setBusy(false);
      setStatus('', true);
    }
    return;
  }
  if (requestId !== state.requestId) return;
  renderRows(data);
}

// ---- Map: average weight split into its two factors ----
// avg weight = share of managers holding x average weight among those holders, so a security's place says how it is
// held and its trail says which factor moved. Colours come from CSS; every value is also in the table below the plot.
const SVG_NS = 'http://www.w3.org/2000/svg';
const MAP_ROWS = 8;
// Below this share of managers (%), a comparison quarter counts as zero: one pre-IPO holder says nothing about position size.
const MAP_MIN_START = 0.1;
const POWERS_OF_TWO = Array.from({length: 14}, (_, index) => 2 ** (index - 7));
let mapPoints = [];

const fmtQuarter = (iso) => `Q${Math.ceil(Number(iso.slice(5, 7)) / 3)} ${iso.slice(0, 4)}`;
const fmtPoints = (value) => {
  const rounded = roundTo(value, 2);
  return `${signOf(rounded)}${Math.abs(rounded).toFixed(2)}`;
};
// {holders: % of managers, weight: avg weight %, size: avg weight % among holders}
const mapValue = (pair) => pair && pair[0] > 0 && pair[1] > 0
  ? {holders: pair[0], weight: pair[1], size: 100 * pair[1] / pair[0]} : null;

function mapStart() {
  const last = state.map.periods.length - 1;
  return state.horizon === 'all' ? 0 : Math.max(0, last - state.horizon);
}

// Each factor's effect is its own change times the average of the other factor, so the two add up exactly.
function mapChange(row) {
  const end = mapValue(row.series[row.series.length - 1]);
  const reported = mapValue(row.series[mapStart()]);
  const start = reported?.holders >= MAP_MIN_START ? reported : {holders: 0, weight: 0, size: end.size};
  return {
    row, start, end, change: end.weight - start.weight,
    fromHolders: (end.holders - start.holders) * (end.size + start.size) / 200,
    fromSize: (end.size - start.size) * (end.holders + start.holders) / 200
  };
}

const biggestChange = (items) => [...items].sort((a, b) => Math.abs(b.change) - Math.abs(a.change));

function svgElement(name, attributes, parent, text) {
  const element = document.createElementNS(SVG_NS, name);
  for (const [key, value] of Object.entries(attributes)) element.setAttribute(key, value);
  if (text != null) element.textContent = text;
  parent.append(element);
  return element;
}

function htmlElement(name, className, text, parent) {
  const element = document.createElement(name);
  if (className) element.className = className;
  if (text != null) element.textContent = text;
  parent?.append(element);
  return element;
}

function renderMap() {
  const items = state.map.rows.map(mapChange);
  // With nothing (or nothing on the map) selected, explain the biggest change.
  const selected = items.find(item => item.row.ticker === state.ticker) ?? biggestChange(items)[0];
  renderMapPlot(items, items.find(item => item.row.ticker === state.mapHover) ?? selected);
  renderMapReadout(selected);
  renderMapRows(items, selected);
}

function renderMapPlot(items, active) {
  const svg = $('#mapSvg');
  const width = $('#mapPlot').clientWidth;
  if (!width) return;
  const narrow = width < 560;
  const height = narrow ? 430 : 500;
  const box = {left: 36, right: width - 42, top: 26, bottom: height - 44};
  svg.replaceChildren();
  svg.setAttribute('viewBox', `0 0 ${width} ${height}`);
  svg.setAttribute('height', height);
  const holders = items.map(item => item.end.holders);
  const sizes = items.map(item => item.end.size);
  const xMin = Math.max(0, Math.min(...holders) - 4);
  const xMax = Math.min(102, Math.max(...holders) + 4);
  const yMin = Math.min(...sizes) / 2;
  const yMax = Math.max(...sizes) * 1.25;
  const x = (value) => box.left + (box.right - box.left) * (value - xMin) / (xMax - xMin);
  const y = (value) => box.bottom - (box.bottom - box.top) * Math.log(value / yMin) / Math.log(yMax / yMin);
  const clip = svgElement('clipPath', {id: 'mapClip'}, svg);
  svgElement('rect', {x: box.left, y: box.top, width: box.right - box.left, height: box.bottom - box.top}, clip);

  // Curves of equal average weight, labelled where they leave the plot.
  for (const weight of POWERS_OF_TWO) {
    const exit = 100 * weight / xMax;
    if (exit <= yMin || exit >= yMax) continue;
    const curve = Array.from({length: 61}, (_, step) => Math.max(0.5, xMin) + (xMax - Math.max(0.5, xMin)) * step / 60);
    svgElement('polyline', {class: 'map-curve', 'clip-path': 'url(#mapClip)',
      points: curve.map(value => `${x(value)},${y(100 * weight / value)}`).join(' ')}, svg);
    svgElement('text', {x: box.right + 6, y: y(exit) + 4}, svg, `${weight}%`);
  }
  svgElement('text', {x: 0, y: 12}, svg, narrow ? 'Avg position ↑' : 'Average position among holders ↑');
  svgElement('text', {x: width, y: 12, 'text-anchor': 'end'}, svg, 'Avg Weight, along each curve');
  svgElement('text', {x: box.right, y: height - 4, 'text-anchor': 'end'}, svg, 'Share of managers holding it →');
  svgElement('line', {class: 'map-axis', x1: box.left, x2: box.right, y1: box.bottom, y2: box.bottom}, svg);
  for (let tick = narrow ? 10 : 0; tick <= 100; tick += narrow ? 20 : 10) {
    if (tick >= xMin && tick <= xMax) svgElement('text', {x: x(tick), y: box.bottom + 18, 'text-anchor': 'middle'}, svg, `${tick}%`);
  }
  for (const tick of POWERS_OF_TWO) {
    if (tick > yMin && tick < yMax) svgElement('text', {x: box.left - 8, y: y(tick) + 4, 'text-anchor': 'end'}, svg, `${tick}%`);
  }

  const side = (item) => item.change >= 0 ? 'up' : 'down';
  mapPoints = items.map(item => ({item, x: x(item.end.holders), y: y(item.end.size)}));
  for (const point of mapPoints) {
    const {start} = point.item;
    if (point.item === active || !start.weight) continue;
    svgElement('line', {class: `map-trail ${side(point.item)}`, 'clip-path': 'url(#mapClip)',
      x1: x(start.holders), y1: y(start.size), x2: point.x, y2: point.y}, svg);
  }
  // Up is a filled dot and down a hollow one, so the direction never depends on colour.
  const dot = (point, radius, mark = '') => {
    svgElement('circle', {class: `map-ring${mark}`, cx: point.x, cy: point.y, r: radius + (mark ? 3 : 1.5)}, svg);
    svgElement('circle', {class: `map-dot ${side(point.item)}${mark}`, 'data-ticker': point.item.row.ticker,
      cx: point.x, cy: point.y, r: side(point.item) === 'up' ? radius : radius - 1}, svg);
  };
  const activePoint = mapPoints.find(point => point.item === active);
  mapPoints.filter(point => point !== activePoint).forEach(point => dot(point, 5));

  // Labels take the first free spot around their dot, largest holdings first; one that fits nowhere is left to the
  // tooltip and the table.
  const taken = mapPoints.map(point => [point.x - 6, point.y - 6, point.x + 6, point.y + 6]);
  const place = (px, py, text, className, force = false, pad = 0) => {
    const w = text.length * 8.6;
    // A label that must appear looks further out before it settles for covering something.
    for (const reach of force ? [pad, pad + 8, pad + 16, pad + 24] : [pad]) {
      const near = 6 + reach;
      for (const [dx, dy, anchor] of [[9 + reach, 4, 'start'], [-9 - reach - w, 4, 'end'], [-w / 2, -9 - reach, 'middle'],
        [-w / 2, 18 + reach, 'middle'], [near, -8 - reach, 'start'], [near, 16 + reach, 'start'],
        [-near - w, -8 - reach, 'end'], [-near - w, 16 + reach, 'end']]) {
        const spot = [px + dx, py + dy - 10, px + dx + w, py + dy + 2];
        const free = spot[0] >= box.left - 2 && spot[2] <= box.right + 4 && spot[1] >= box.top - 4 && spot[3] <= box.bottom
          && !taken.some(other => spot[0] < other[2] && spot[2] > other[0] && spot[1] < other[3] && spot[3] > other[1]);
        if (!free) continue;
        taken.push(spot);
        svgElement('text', {class: className, y: py + dy, x: anchor === 'end' ? spot[2] : anchor === 'middle' ? px : spot[0],
          'text-anchor': anchor}, svg, text);
        return;
      }
    }
    if (!force) return;
    taken.push([px + 9 + pad, py - 19 - pad, px + 9 + pad + w, py - 7 - pad]);
    svgElement('text', {class: className, x: px + 9 + pad, y: py - 9 - pad}, svg, text);
  };

  // The active security's whole path, quarter by quarter.
  const path = active.row.series.map((pair, index) => ({index, value: mapValue(pair)}))
    .filter(({value}) => value && value.holders >= xMin && value.size >= yMin && value.size <= yMax)
    .map(({index, value}) => ({index, x: x(value.holders), y: y(value.size)}));
  svg.classList.toggle('picked', active.row.ticker === state.ticker);
  for (const layer of ['map-casing', 'map-path']) {
    svgElement('polyline', {class: layer, points: path.map(point => `${point.x},${point.y}`).join(' ')}, svg);
  }
  path.slice(0, -1).forEach((point, order) => svgElement('circle', {class: 'map-step', cx: point.x, cy: point.y,
    r: order === 0 || point.index === mapStart() ? 5 : 3}, svg));
  dot(activePoint, 7, ' active');
  // Keep every label off the path itself, not only off its quarters.
  path.slice(1).forEach((point, index) => {
    const before = path[index];
    const steps = Math.ceil(Math.hypot(point.x - before.x, point.y - before.y) / 6);
    for (let step = 0; step <= steps; step += 1) {
      const px = before.x + (point.x - before.x) * step / (steps || 1);
      const py = before.y + (point.y - before.y) * step / (steps || 1);
      taken.push([px - 3, py - 3, px + 3, py + 3]);
    }
  });
  place(activePoint.x, activePoint.y, active.row.ticker, 'map-label active', true, 4);
  const quarter = (point) => fmtQuarter(state.map.periods[point.index].period_date);
  if (path.length > 1) place(path[0].x, path[0].y, quarter(path[0]), 'map-label active', true, 2);
  const from = path.find((point, order) => order > 0 && order < path.length - 1 && point.index === mapStart());
  if (from && Math.hypot(from.x - activePoint.x, from.y - activePoint.y) > 26) place(from.x, from.y, quarter(from), 'map-label active', false, 2);
  for (const point of mapPoints) {
    if (point !== activePoint) place(point.x, point.y, point.item.row.ticker, 'map-label');
  }
}

function renderMapReadout({row, start, end, change, fromHolders, fromSize}) {
  const readout = $('#mapReadout');
  const from = fmtQuarter(state.map.periods[mapStart()].period_date);
  readout.replaceChildren();
  const lead = htmlElement('p', '', null, readout);
  htmlElement('strong', '', displayName(row.name, row.issuer), lead);
  lead.append(start.weight
    ? `: average weight ${start.weight.toFixed(2)}% in ${from}, ${end.weight.toFixed(2)}% now. The ${fmtPoints(change)}pp change is ${fmtPoints(fromHolders)} from the number of holders and ${fmtPoints(fromSize)} from position size.`
    : `: average weight ${end.weight.toFixed(2)}% now. Almost no managers held it in ${from}, so the change is all from the number of holders.`);
  htmlElement('p', 'map-detail', `Held by ${start.weight ? `${start.holders.toFixed(1)}% → ` : ''}${end.holders.toFixed(1)}% of managers. Average position among holders ${start.weight ? `${start.size.toFixed(2)}% → ` : ''}${end.size.toFixed(2)}%.`, readout);
}

function renderMapRows(items, selected) {
  const body = $('#mapRows');
  const focused = document.activeElement?.closest?.('#mapRows a')?.dataset.ticker;
  const ranked = biggestChange(items);
  body.replaceChildren();
  for (const item of state.mapAll ? ranked : ranked.slice(0, MAP_ROWS)) {
    const {row} = item;
    const line = htmlElement('tr', item === selected ? 'selected' : '', null, body);
    const link = htmlElement('a', '', row.ticker, htmlElement('td', '', null, line));
    link.href = routeUrl(mapRoute(state.horizon, row.ticker));
    link.dataset.ticker = row.ticker;
    if (item === selected) link.setAttribute('aria-current', 'true');
    htmlElement('td', 'map-name', displayName(row.name, row.issuer), line);
    htmlElement('td', '', `${item.end.weight.toFixed(2)}%`, line);
    const change = htmlElement('td', 'map-change', null, line);
    htmlElement('span', item.change >= 0 ? 'up' : 'down', item.change >= 0 ? '▲' : '▼', change).setAttribute('aria-hidden', 'true');
    change.append(` ${fmtPoints(item.change)}`);
    htmlElement('td', '', fmtPoints(item.fromHolders), line);
    htmlElement('td', '', fmtPoints(item.fromSize), line);
    if (focused === row.ticker) link.focus({preventScroll: true});
  }
  const more = $('#mapMore');
  more.hidden = ranked.length <= MAP_ROWS;
  more.textContent = state.mapAll ? `Show the ${MAP_ROWS} biggest changes` : `Show all ${ranked.length}`;
  more.setAttribute('aria-expanded', String(state.mapAll));
}

// The dot nearest the pointer, within a finger's width.
function mapPointAt(event) {
  const frame = $('#mapSvg').getBoundingClientRect();
  const distance = (point) => Math.hypot(point.x - (event.clientX - frame.left), point.y - (event.clientY - frame.top));
  const nearest = mapPoints.reduce((best, point) => !best || distance(point) < distance(best) ? point : best, null);
  return nearest && distance(nearest) <= 24 ? nearest : null;
}

function hoverMap(point) {
  const ticker = point?.item.row.ticker ?? '';
  if (ticker === state.mapHover) return;
  state.mapHover = ticker;
  renderMap();
  const tip = $('#mapTip');
  tip.hidden = !point;
  if (!point) return;
  const {row, end, change} = point.item;
  tip.replaceChildren();
  htmlElement('p', '', `${row.ticker} · ${displayName(row.name, row.issuer)}`, tip);
  for (const [label, value] of [['Avg Weight', `${end.weight.toFixed(2)}%`], ['Change', `${fmtPoints(change)}pp`],
    ['Managers holding', `${end.holders.toFixed(1)}%`], ['Avg position', `${end.size.toFixed(2)}%`]]) {
    const line = htmlElement('div', '', label, tip);
    htmlElement('strong', '', value, line);
  }
  const plot = $('#mapPlot');
  const right = point.x + 16 + tip.offsetWidth <= plot.clientWidth;
  tip.style.left = `${Math.max(0, right ? point.x + 16 : point.x - 16 - tip.offsetWidth)}px`;
  tip.style.top = `${Math.max(0, Math.min(point.y + 14, plot.clientHeight - tip.offsetHeight))}px`;
}

function initMap() {
  const svg = $('#mapSvg');
  svg.addEventListener('pointermove', event => {
    if (state.map && event.pointerType !== 'touch') hoverMap(mapPointAt(event));
  });
  svg.addEventListener('pointerleave', () => {
    if (state.map) hoverMap(null);
  });
  svg.addEventListener('click', event => {
    const point = state.map && mapPointAt(event);
    if (point) navigate(mapRoute(state.horizon, point.item.row.ticker));
  });
  $('#mapMore').addEventListener('click', () => {
    state.mapAll = !state.mapAll;
    renderMap();
  });
  let width = 0;
  new ResizeObserver(([entry]) => {
    if (!state.map || entry.contentRect.width === width) return;
    width = entry.contentRect.width;
    renderMap();
  }).observe($('#mapPlot'));
}

// One response covers every timeframe and selection, so only entering the view fetches.
async function loadMap(requestId) {
  if (!state.map) {
    $('#dashPeriod').hidden = true;
    $('#dashMap').hidden = true;
    setStatus('Loading…');
    let data;
    try {
      data = await api('/api/map');
    } catch (_) {
      if (requestId === state.requestId) setStatus('', true);
      return;
    }
    if (requestId !== state.requestId) return;
    if (!data.rows?.length) {
      setStatus('No rows.');
      return;
    }
    state.map = data;
  }
  state.mapHover = '';
  $('#mapTip').hidden = true;
  $('#dashStatus').hidden = true;
  $('#dashMap').hidden = false;
  showPeriod(state.map);
  renderMap();
}

function navigate(route, push = true) {
  const pageChange = route.view === state.view && route.page !== state.page;
  Object.assign(state, route);
  const target = routeUrl(state);
  if (push && `${location.pathname}${location.search}` !== target) history.pushState(null, '', target);
  renderChrome();
  if (pageChange) {
    const rows = $('#dashRows');
    rows.focus({preventScroll: true});
    rows.scrollIntoView({block: 'start'});
  }
  load();
}

function handleClick(event) {
  const link = event.target.closest('a');
  if (!link || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
  if (link.classList.contains('dash-retry')) {
    event.preventDefault();
    load();
    return;
  }
  if (link.matches('#dashPrev, #dashNext')) {
    event.preventDefault();
    if (link.getAttribute('aria-disabled') === 'true') return;
    navigate(routeFromUrl(new URL(link.href, location.href)));
    return;
  }
  if (!link.matches('#dashLogo, #dashNav a, #dashSide a, #dashHorizon a, #dashHead a, #mapHorizon a, #mapRows a')) return;
  event.preventDefault();
  navigate(routeFromUrl(new URL(link.href, location.href)));
}

function init() {
  $('#dashRows').tabIndex = -1;
  initMap();
  document.addEventListener('click', handleClick);
  window.addEventListener('popstate', () => navigate(routeFromUrl(), false));
  const route = routeFromUrl();
  // A legacy /dashboard… entry URL is rewritten in place to its canonical path; the query is kept as typed.
  if (Object.hasOwn(LEGACY_ROUTE_VIEWS, unprefixedPath(location.pathname))) {
    history.replaceState(null, '', `${VIEW_PATHS[route.view]}${location.search}`);
  }
  navigate(route, false);
}

init();
