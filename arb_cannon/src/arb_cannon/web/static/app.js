/* Arb Cannon v2.0 — Reactive HITL M&A Decision Terminal (Zero Auto-Trade, Vanilla ES6) */
'use strict';

const STATE = {
  activeTab: 'tab-1',
  health: null,
  macro: null,
  wire: { items: [], feed_statuses: [], source_mode: null },
  selectedWireId: null,
  activePresetKey: null,
  currentEvaluation: null,
  currentForensics: null,
  deals: [],
  positionsData: { positions: [], sleeve_summary: null },
  backtest: null,
  t3FilterStatus: 'ALL',
  t3FilterTrack: 'ALL',
  t3Search: '',
  t2ShowClosed: false,
  autoPoll8kTimer: null,
  clockTimer: null,
};

const PRESETS = {
  PTC: {
    ticker: 'PTC',
    source_outlet: 'FT',
    headline: 'Autodesk in buyout talks for PTC at $205/sh as shares hit +20% overnight collar',
    raw_text: 'Tier-1 report confirms two-way buyout talks ahead of Monday open.',
    quote_basis: 'PER_SHARE',
    deal_value: '205',
    deal_unit: 'USD',
    misread_type: 'NONE',
    eval_ts: '2026-10-05T00:15:00Z',
    p_unaffected: '144.00',
    p_live: '172.80',
    p_session_low: '171.50',
    spread_pct: '0.0025',
    depth_usd: '120000',
    acquirer: 'Autodesk',
    gics_sector: 'Information Technology',
    buyer_type: 'STRATEGIC',
    duration_tier: 'B',
    at_rule_6190: true,
    active_human: true,
  },
  BMBL: {
    ticker: 'BMBL',
    source_outlet: 'REUTERS',
    headline: 'Blackstone in talks to take Bumble private for $1.50 billion equity value',
    raw_text: 'Market pins BMBL below EqV value assuming net debt subtraction.',
    quote_basis: 'EQV_USD',
    deal_value: '1.50',
    deal_unit: 'BILLIONS',
    misread_type: 'EV_VS_EQV',
    eval_ts: '2026-10-13T01:15:00Z',
    p_unaffected: '6.00',
    p_live: '7.10',
    p_session_low: '7.00',
    spread_pct: '0.0030',
    depth_usd: '65000',
    acquirer: 'Blackstone',
    gics_sector: 'Communication Services',
    buyer_type: 'PE_SPONSOR',
    duration_tier: 'B',
    at_rule_6190: false,
    active_human: true,
    market_replay: {
      domicile: 'US',
      exchange: 'NASDAQ',
      entity_structure: 'CORP',
      unaffected_mcap_usd: 1020408000,
      addv_20d_usd: 32000000,
      p_reference_close: 6.50,
    },
  },
  GPN: {
    ticker: 'GPN',
    source_outlet: 'FT',
    headline: 'PE consortium in advanced talks on $47.5B EV complex LBO for Global Payments with uncommitted debt',
    raw_text: 'Sources caution talks face uncommitted financing and complex LBO debt syndication.',
    quote_basis: 'EV_USD',
    deal_value: '47.5',
    deal_unit: 'BILLIONS',
    misread_type: 'NONE',
    eval_ts: '2026-10-30T15:10:00Z',
    p_unaffected: '85.72',
    p_live: '96.84',
    p_session_low: '96.50',
    spread_pct: '0.0020',
    depth_usd: '200000',
    acquirer: 'Silver Lake / PE Consortium',
    gics_sector: 'Financials',
    buyer_type: 'CONSORTIUM',
    duration_tier: 'B',
    at_rule_6190: false,
    active_human: true,
  },
  QGEN: {
    ticker: 'QGEN',
    source_outlet: 'SIX_AD_HOC',
    headline: 'EQT in advanced buyout talks for QIAGEN at EUR 46.50/sh ($50.45/sh USD)',
    raw_text: 'US ADR trades at $43.00 lagging EUR/USD conversion during overnight FX window.',
    quote_basis: 'PER_SHARE',
    deal_value: '50.45',
    deal_unit: 'USD',
    misread_type: 'FX_LAG',
    fx_rate: '1.085',
    eval_ts: '2026-10-21T01:10:00Z',
    p_unaffected: '39.00',
    p_live: '43.00',
    p_session_low: '42.80',
    spread_pct: '0.0020',
    depth_usd: '110000',
    acquirer: 'EQT AB',
    gics_sector: 'Health Care',
    buyer_type: 'PE_SPONSOR',
    duration_tier: 'B',
    at_rule_6190: false,
    active_human: true,
  },
  INSM: {
    ticker: 'INSM',
    source_outlet: 'WSJ',
    headline: 'Sanofi evaluating Insmed acquisition at $185-$215/sh, talks potentially weeks away',
    raw_text: 'Single A+ strategic buyer eyeing FDA-approved commercial biopharma bolt-on.',
    quote_basis: 'RANGE_PER_SHARE',
    v_low: '185',
    v_high: '215',
    misread_type: 'NONE',
    eval_ts: '2026-11-18T15:30:00Z',
    p_unaffected: '165.00',
    p_live: '169.00',
    p_session_low: '168.00',
    spread_pct: '0.0025',
    depth_usd: '140000',
    acquirer: 'Sanofi',
    gics_sector: 'Health Care',
    buyer_type: 'STRATEGIC',
    sp_rating: 'AA-',
    moodys_rating: 'A1',
    duration_tier: 'A',
    fda_bolton: true,
    at_rule_6190: false,
    active_human: true,
  },
  SGRY: {
    ticker: 'SGRY',
    source_outlet: 'BLOOMBERG',
    headline: 'Bain Capital in buyout talks for Surgery Partners at $25/sh',
    raw_text: 'Post-Dec 6 SIP window collar opportunity with manual Level-2 verification.',
    quote_basis: 'PER_SHARE',
    deal_value: '25',
    deal_unit: 'USD',
    misread_type: 'NONE',
    eval_ts: '2026-12-07T02:15:00Z',
    p_unaffected: '15.75',
    p_live: '18.90',
    p_session_low: '18.75',
    spread_pct: '0.0030',
    depth_usd: '55000',
    acquirer: 'Bain Capital',
    gics_sector: 'Health Care',
    buyer_type: 'PE_SPONSOR',
    duration_tier: 'B',
    at_rule_6190: true,
    active_human: true,
  },
  ASH: {
    ticker: 'ASH',
    source_outlet: 'REUTERS',
    headline: 'Arkema in advanced talks to acquire Ashland for $3.65 billion',
    raw_text: 'Multi-jurisdiction regulatory review; L1 sits below market session low.',
    quote_basis: 'AMBIGUOUS_USD',
    deal_value: '3.65',
    deal_unit: 'BILLIONS',
    misread_type: 'NONE',
    eval_ts: '2026-11-05T16:00:00Z',
    p_unaffected: '66.00',
    p_live: '74.50',
    p_session_low: '73.20',
    spread_pct: '0.0030',
    depth_usd: '60000',
    acquirer: 'Arkema',
    gics_sector: 'Materials',
    buyer_type: 'STRATEGIC',
    duration_tier: 'C',
    at_rule_6190: false,
    active_human: true,
  },
  RYTM: {
    ticker: 'RYTM',
    source_outlet: 'BETAVILLE',
    headline: 'Betaville uncooks unconfirmed takeover chatter on Rhythm Pharmaceuticals at $150/sh',
    raw_text: 'Uncooked market chatter via Betaville.',
    quote_basis: 'PER_SHARE',
    deal_value: '150',
    deal_unit: 'USD',
    misread_type: 'NONE',
    eval_ts: '2026-11-20T15:00:00Z',
    p_unaffected: '92.00',
    p_live: '120.23',
    p_session_low: '118.00',
    spread_pct: '0.0035',
    depth_usd: '90000',
    acquirer: 'Unidentified Rumor',
    gics_sector: 'Health Care',
    buyer_type: 'UNKNOWN',
    duration_tier: 'B',
    at_rule_6190: false,
    active_human: false,
  },
};

function escapeHtml(val) {
  if (val === null || val === undefined) return '';
  return String(val)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

function fmtUSD(val, decimals = 0) {
  if (val === null || val === undefined || Number.isNaN(Number(val))) return '—';
  const num = Number(val);
  const sign = num < 0 ? '-' : '';
  return `${sign}$${Math.abs(num).toLocaleString('en-US', {
    minimumFractionDigits: decimals,
    maximumFractionDigits: decimals,
  })}`;
}

function fmtCompactUSD(val) {
  if (val === null || val === undefined || Number.isNaN(Number(val))) return '—';
  const num = Number(val);
  const abs = Math.abs(num);
  const sign = num < 0 ? '-' : '';
  if (abs >= 1e9) return `${sign}$${(abs / 1e9).toFixed(2)}B`;
  if (abs >= 1e6) return `${sign}$${(abs / 1e6).toFixed(1)}M`;
  return fmtUSD(num, 0);
}

function fmtShares(val) {
  if (val === null || val === undefined || Number.isNaN(Number(val))) return '—';
  const num = Number(val);
  if (Math.abs(num) >= 1e6) return `${(num / 1e6).toFixed(3)}M`;
  return num.toLocaleString('en-US', { maximumFractionDigits: 2 });
}

function fmtPct(val, decimals = 2, signed = false) {
  if (val === null || val === undefined || Number.isNaN(Number(val))) return '—';
  const num = Number(val) * 100.0;
  const prefix = signed && num > 0 ? '+' : '';
  return `${prefix}${num.toFixed(decimals)}%`;
}

function fmtNum(val, decimals = 4) {
  if (val === null || val === undefined || Number.isNaN(Number(val))) return '—';
  return Number(val).toFixed(decimals);
}

function fmtCountdown(targetIso) {
  if (!targetIso) return { expired: true, label: '—', totalSeconds: 0 };
  const targetMs = Date.parse(targetIso);
  if (Number.isNaN(targetMs)) return { expired: true, label: '—', totalSeconds: 0 };
  const diffSec = Math.floor((targetMs - Date.now()) / 1000);
  if (diffSec <= 0) return { expired: true, label: 'EXPIRED', totalSeconds: 0 };
  const days = Math.floor(diffSec / 86400);
  const hrs = Math.floor((diffSec % 86400) / 3600);
  const mins = Math.floor((diffSec % 3600) / 60);
  const secs = diffSec % 60;
  const pad = (n) => String(n).padStart(2, '0');
  const label = days > 0 ? `${days}d ${pad(hrs)}:${pad(mins)}:${pad(secs)}` : `${pad(hrs)}:${pad(mins)}:${pad(secs)}`;
  return { expired: false, label, totalSeconds: diffSec };
}

function computeEtSession() {
  const now = new Date();
  const parts = new Intl.DateTimeFormat('en-US', {
    timeZone: 'America/New_York',
    hour12: false,
    hour: '2-digit',
    minute: '2-digit',
    second: '2-digit',
  }).formatToParts(now);
  const map = {};
  parts.forEach((p) => { map[p.type] = p.value; });
  const hh = Number(map.hour === '24' ? '00' : map.hour);
  const mm = Number(map.minute);
  const ss = Number(map.second);
  const mins = hh * 60 + mm;
  let win = 'OVERNIGHT_SIP_2C';
  if (mins >= 240 && mins < 420) win = 'EXITS_ONLY';
  else if (mins >= 420 && mins < 1200) win = 'DAY_2A_2B';
  else if (mins >= 1200 && mins < 1260) win = 'PRE-SIP_2C';
  return `${String(hh).padStart(2, '0')}:${String(mm).padStart(2, '0')}:${String(ss).padStart(2, '0')} ET | ${win}`;
}

function showGlobalAlert(msg, title = 'ALERT') {
  const el = document.getElementById('global-alert');
  document.getElementById('global-alert-title').textContent = title;
  document.getElementById('global-alert-msg').textContent = msg;
  el.classList.remove('hidden');
}

function hideGlobalAlert() {
  document.getElementById('global-alert').classList.add('hidden');
}

function formatApiError(data, status) {
  if (!data) return `HTTP ${status}`;
  if (typeof data.detail === 'string') return data.detail;
  if (Array.isArray(data.detail)) {
    return data.detail
      .map((item) => {
        if (typeof item === 'string') return item;
        const loc = Array.isArray(item.loc) ? `${item.loc.join('.')}: ` : '';
        return `${loc}${item.msg || JSON.stringify(item)}`;
      })
      .join(' | ');
  }
  if (data.detail && typeof data.detail === 'object') {
    return data.detail.msg || JSON.stringify(data.detail);
  }
  return JSON.stringify(data);
}

async function apiFetch(url, options = {}) {
  const opts = { ...options };
  opts.headers = { ...(options.headers || {}) };
  if (opts.body && typeof opts.body !== 'string') {
    opts.headers['Content-Type'] = 'application/json';
    opts.body = JSON.stringify(opts.body);
  }
  const res = await fetch(url, opts);
  let data = null;
  const ct = res.headers.get('content-type') || '';
  if (ct.includes('application/json')) {
    data = await res.json();
  } else {
    data = await res.text();
  }
  if (!res.ok) {
    const msg = formatApiError(typeof data === 'object' ? data : { detail: data }, res.status);
    const title = res.status === 422 ? 'COMPLIANCE / VALIDATION (HTTP 422)' : `API ERROR (HTTP ${res.status})`;
    showGlobalAlert(msg, title);
    const err = new Error(msg);
    err.status = res.status;
    err.data = data;
    throw err;
  }
  return data;
}

async function copyText(text, btnEl, origLabel) {
  if (!text) return;
  try {
    if (navigator.clipboard && navigator.clipboard.writeText) {
      await navigator.clipboard.writeText(text);
    } else {
      throw new Error('Clipboard fallback');
    }
  } catch {
    const ta = document.createElement('textarea');
    ta.value = text;
    ta.style.position = 'fixed';
    ta.style.left = '-9999px';
    document.body.appendChild(ta);
    ta.select();
    document.execCommand('copy');
    document.body.removeChild(ta);
  }
  if (btnEl) {
    btnEl.textContent = 'Copied!';
    setTimeout(() => {
      btnEl.textContent = origLabel;
    }, 1800);
  }
}

function switchTab(tabId) {
  STATE.activeTab = tabId;
  document.querySelectorAll('.tab-btn').forEach((btn) => {
    btn.classList.toggle('active', btn.dataset.tab === tabId);
  });
  document.querySelectorAll('.tab-panel').forEach((panel) => {
    panel.classList.toggle('active', panel.id === tabId);
  });
}

function renderMacroBar(macro) {
  if (!macro) return;
  STATE.macro = macro;
  const regime = document.getElementById('hdr-macro-regime');
  const vixEl = document.getElementById('hdr-vix');
  const oasEl = document.getElementById('hdr-hy-oas');
  const chgEl = document.getElementById('hdr-hy-oas-chg');
  const cmaxEl = document.getElementById('hdr-c-max');
  const ddEl = document.getElementById('hdr-delta-d-stress');
  const dtb3El = document.getElementById('hdr-dtb3');
  const srcEl = document.getElementById('hdr-macro-source');

  vixEl.textContent = Number(macro.vix).toFixed(2);
  vixEl.className = `macro-val ${macro.vix > 28.0 ? 'text-crimson' : ''}`;
  oasEl.textContent = fmtPct(macro.hy_oas_pct, 2);
  const chg = Number(macro.hy_oas_5d_chg_bps || 0);
  chgEl.textContent = `${chg >= 0 ? '+' : ''}${chg.toFixed(1)} bps`;
  chgEl.className = `macro-val ${chg > 50.0 ? 'text-crimson' : ''}`;
  dtb3El.textContent = fmtPct(macro.dtb3_pct, 2);
  srcEl.textContent = `SOURCE: ${macro.source_mode || macro.source || 'CACHE'}`;

  if (macro.stress_active) {
    regime.textContent = 'MACRO STRESS BREAKER ACTIVE';
    regime.className = 'badge badge-crimson';
    cmaxEl.textContent = `${fmtUSD(macro.c_max_usd)} (HALVED)`;
    cmaxEl.className = 'macro-val text-crimson';
    ddEl.textContent = fmtPct(macro.delta_d_stress, 2, true);
    ddEl.className = 'macro-val text-crimson';
  } else {
    regime.textContent = 'NORMAL REGIME';
    regime.className = 'badge badge-emerald';
    cmaxEl.textContent = fmtUSD(macro.c_max_usd);
    cmaxEl.className = 'macro-val text-emerald';
    ddEl.textContent = '+0.00%';
    ddEl.className = 'macro-val';
  }
}

async function loadHealth() {
  const data = await apiFetch('/api/health');
  STATE.health = data;
  const posBadge = document.getElementById('nav-pos-count');
  if (posBadge && data.open_positions_count !== undefined) {
    posBadge.textContent = String(data.open_positions_count);
  }
}

async function loadMacro(refresh = false) {
  const data = refresh
    ? await apiFetch('/api/macro/refresh', { method: 'POST', body: { force_refresh: true } })
    : await apiFetch('/api/macro');
  renderMacroBar(data);
}

function renderWireFeed() {
  const statusWrap = document.getElementById('wire-feed-statuses');
  const listWrap = document.getElementById('wire-feed-list');
  const filterMode = document.getElementById('sel-wire-filter').value;
  const maOnlyChk = document.getElementById('chk-wire-ma-only').checked;

  statusWrap.innerHTML = (STATE.wire.feed_statuses || [])
    .map((fs) => {
      const cls = fs.status === 'OK'
        ? 'badge-emerald'
        : fs.status === 'BLOCKED_403'
          ? 'badge-amber'
          : 'badge-neutral';
      return `<span class="badge ${cls}">${escapeHtml(fs.feed_name)}: ${escapeHtml(fs.status)} (${fs.item_count})</span>`;
    })
    .join('');

  let items = STATE.wire.items || [];
  if (maOnlyChk || filterMode === 'MA_ONLY') {
    items = items.filter((it) => it.is_ma_relevant);
  } else if (filterMode === 'WITH_TICKER') {
    items = items.filter((it) => Boolean(it.detected_ticker));
  }

  if (!items.length) {
    listWrap.innerHTML = '<div style="padding:12px;color:var(--text-muted);">No wire items matched current filter (RSS offline/403 fallback safe).</div>';
    return;
  }

  listWrap.innerHTML = items
    .map((it) => {
      const selected = STATE.selectedWireId === it.item_id ? 'selected' : '';
      const tkrBadge = it.detected_ticker
        ? `<span class="badge badge-cyan">$${escapeHtml(it.detected_ticker)}</span>`
        : '';
      const maBadge = it.is_ma_relevant
        ? '<span class="badge badge-emerald">M&amp;A</span>'
        : '';
      return `
        <div class="wire-item ${selected}" data-wire-id="${escapeHtml(it.item_id)}">
          <div style="display:flex;justify-content:space-between;align-items:center;gap:6px;margin-bottom:3px;">
            <div style="display:flex;gap:5px;align-items:center;">
              <span class="badge badge-neutral">${escapeHtml(it.source_outlet)}</span>
              ${tkrBadge}${maBadge}
            </div>
            <span class="mono text-muted" style="font-size:10.5px;">${escapeHtml(it.published_at_utc)}</span>
          </div>
          <div style="font-weight:600;color:var(--text-primary);">${escapeHtml(it.title)}</div>
        </div>
      `;
    })
    .join('');

  listWrap.querySelectorAll('.wire-item').forEach((row) => {
    row.addEventListener('click', () => {
      const id = row.dataset.wireId;
      const item = (STATE.wire.items || []).find((x) => x.item_id === id);
      if (item) selectWireItem(item);
    });
  });
}

async function loadWire(poll = false) {
  const maOnly = document.getElementById('chk-wire-ma-only').checked;
  const data = poll
    ? await apiFetch('/api/wire/poll', { method: 'POST', body: { ma_only: maOnly, force_refresh: true } })
    : await apiFetch(`/api/wire?ma_only=${maOnly ? 'true' : 'false'}`);
  STATE.wire = data;
  renderWireFeed();
}

function updateDepthHint(marketTelemetry, manualDepthUsd = null) {
  const hintEl = document.getElementById('t1-depth-hint');
  if (!hintEl) return;
  const effectiveDepth = manualDepthUsd !== null && manualDepthUsd !== undefined
    ? Number(manualDepthUsd)
    : (marketTelemetry ? Number(marketTelemetry.depth_within_50bps_usd) : null);

  if (
    marketTelemetry
    && marketTelemetry.depth_source === 'YFINANCE_TOP_OF_BOOK_ESTIMATE'
    && (manualDepthUsd === null || manualDepthUsd === undefined || Number(manualDepthUsd) < 25000)
    && effectiveDepth !== null
    && Number.isFinite(effectiveDepth)
    && effectiveDepth < 25000
  ) {
    hintEl.textContent = `Thin top-of-book quote depth from yfinance (${fmtUSD(effectiveDepth, 0)} < $25,000; source: YFINANCE_TOP_OF_BOOK_ESTIMATE). Verify Level-2 depth within 50 bps and set "Depth 50bps ($)" under Advanced Gate Overrides if >= $25,000.`;
    hintEl.classList.remove('hidden');
  } else {
    hintEl.textContent = '';
    hintEl.classList.add('hidden');
  }
}

function selectWireItem(item) {
  STATE.selectedWireId = item.item_id;
  STATE.activePresetKey = null;
  updateDepthHint(null, parseNumberOrNull('inp-depth-usd'));
  document.getElementById('inp-headline').value = item.title || '';
  document.getElementById('inp-url').value = item.link || '';
  document.getElementById('inp-raw-paste').value = item.summary || '';
  document.getElementById('inp-source-outlet').value = item.source_outlet || '';
  if (item.detected_ticker) {
    document.getElementById('inp-ticker').value = item.detected_ticker;
    fetchForensicsForTicker(item.detected_ticker).catch(() => {});
  }
  renderWireFeed();
}

function applyPreset(key) {
  const p = PRESETS[key];
  if (!p) return;
  STATE.activePresetKey = key;
  hideGlobalAlert();
  document.getElementById('inp-ticker').value = p.ticker || '';
  document.getElementById('inp-source-outlet').value = p.source_outlet || '';
  document.getElementById('inp-headline').value = p.headline || '';
  document.getElementById('inp-raw-paste').value = p.raw_text || '';
  document.getElementById('inp-url').value = '';
  document.getElementById('inp-quote-basis').value = p.quote_basis || '';
  document.getElementById('inp-deal-value').value = p.deal_value || '';
  document.getElementById('inp-deal-unit').value = p.deal_unit || 'AUTO';
  document.getElementById('inp-v-low').value = p.v_low || '';
  document.getElementById('inp-v-high').value = p.v_high || '';
  document.getElementById('inp-misread-type').value = p.misread_type || '';
  document.getElementById('inp-fx-rate').value = p.fx_rate || '';
  document.getElementById('inp-eval-ts').value = p.eval_ts || '';
  document.getElementById('inp-p-unaffected').value = p.p_unaffected || '';
  document.getElementById('inp-p-live').value = p.p_live || '';
  document.getElementById('inp-p-session-low').value = p.p_session_low || '';
  document.getElementById('inp-spread-pct').value = p.spread_pct || '';
  document.getElementById('inp-depth-usd').value = p.depth_usd || '';
  document.getElementById('inp-acquirer').value = p.acquirer || '';
  document.getElementById('inp-gics-sector').value = p.gics_sector || '';
  document.getElementById('inp-buyer-type').value = p.buyer_type || 'STRATEGIC';
  document.getElementById('inp-sp-rating').value = p.sp_rating || '';
  document.getElementById('inp-moodys-rating').value = p.moodys_rating || '';
  document.getElementById('inp-duration-tier').value = p.duration_tier || 'B';
  document.getElementById('inp-buyer-vote').value = p.buyer_vote !== undefined ? String(p.buyer_vote) : '0';
  document.getElementById('inp-consideration').value = p.consideration || '';
  document.getElementById('inp-buyer-cash').value = p.buyer_cash || '';
  document.getElementById('inp-buyer-revolver').value = p.buyer_revolver || '';
  document.getElementById('chk-rule-6190').checked = Boolean(p.at_rule_6190);
  document.getElementById('chk-active-human').checked = Boolean(p.active_human);
  document.getElementById('chk-fda-bolton').checked = Boolean(p.fda_bolton);
  document.getElementById('chk-overlap-1v2').checked = Boolean(p.overlap_1v2);
  document.getElementById('chk-ftc-lit').checked = Boolean(p.ftc_lit);
  document.getElementById('chk-cfius').checked = Boolean(p.cfius);
  document.getElementById('chk-dec6-confirm').checked = false;
  document.getElementById('inp-dec6-rationale').value = '';
  updateDec6CharCount();
  updateDepthHint(null, parseNumberOrNull('inp-depth-usd'));
}

function parseNumberOrNull(id) {
  const raw = document.getElementById(id).value.trim();
  if (!raw) return null;
  const num = Number(raw);
  return Number.isFinite(num) ? num : null;
}

function resolveDealAmountInputs() {
  const qb = document.getElementById('inp-quote-basis').value || null;
  const val = parseNumberOrNull('inp-deal-value');
  const unit = document.getElementById('inp-deal-unit').value;
  let vLow = parseNumberOrNull('inp-v-low');
  let vHigh = parseNumberOrNull('inp-v-high');
  let pRaw = null;
  let headlineUsd = null;

  const mult = unit === 'BILLIONS' ? 1e9 : 1.0;
  if (qb === 'PER_SHARE' && val !== null) {
    pRaw = val;
  } else if (['EQV_USD', 'EV_USD', 'AMBIGUOUS_USD'].includes(qb) && val !== null) {
    headlineUsd = unit === 'AUTO' && val < 500 ? val * 1e9 : val * mult;
  } else if (['RANGE_EQV_USD', 'RANGE_EV_USD'].includes(qb)) {
    if (vLow !== null && unit === 'AUTO' && vLow < 500) vLow *= 1e9;
    else if (vLow !== null) vLow *= mult;
    if (vHigh !== null && unit === 'AUTO' && vHigh < 500) vHigh *= 1e9;
    else if (vHigh !== null) vHigh *= mult;
  } else if (!qb && val !== null) {
    if (unit === 'BILLIONS') headlineUsd = val * 1e9;
    else pRaw = val;
  }
  return { qb, pRaw, headlineUsd, vLow, vHigh };
}

function renderForensicsSection(fRes, pUnaff, pLive, extra = {}) {
  const filingBadge = document.getElementById('t1-filing-badge');
  const misreadBadge = document.getElementById('t1-misread-badge');
  const mwBadge = document.getElementById('t1-makewhole-badge');
  const floatBadge = document.getElementById('t1-float-badge');
  const dualTbody = document.getElementById('t1-dual-matrix-tbody');
  const ndilTbody = document.getElementById('t1-ndil-rows');
  const ndStrictTbody = document.getElementById('t1-ndstrict-rows');

  if (!fRes) {
    filingBadge.textContent = 'NO FORENSICS';
    misreadBadge.classList.add('hidden');
    mwBadge.classList.add('hidden');
    floatBadge.classList.add('hidden');
    dualTbody.innerHTML = '<tr><td colspan="5" class="text-muted">No SEC forensics available.</td></tr>';
    ndilTbody.innerHTML = '<tr><td class="text-muted">—</td></tr>';
    ndStrictTbody.innerHTML = '<tr><td class="text-muted">—</td></tr>';
    return;
  }

  filingBadge.textContent = `CIK ${fRes.cik || '—'} · ${fRes.filing_form || '10-Q'} · ${fRes.filing_date || '—'}`;
  filingBadge.className = 'badge badge-cyan';

  if (fRes.misread_flag && fRes.misread_flag !== 'NONE') {
    misreadBadge.textContent = fRes.misread_flag;
    misreadBadge.className = fRes.misread_flag === 'TAKE_UNDER' ? 'badge badge-crimson' : 'badge badge-amber';
    misreadBadge.classList.remove('hidden');
  } else {
    misreadBadge.classList.add('hidden');
  }

  mwBadge.classList.toggle('hidden', !fRes.makewhole_guard_applied);

  if (fRes.total_stripped_cash > 0) {
    floatBadge.textContent = `STRIPPED FLOAT: ${fmtCompactUSD(fRes.total_stripped_cash)}`;
    floatBadge.classList.remove('hidden');
  } else {
    floatBadge.classList.add('hidden');
  }

  const m0Share = fRes.m0_per_dil_share || pUnaff || 0;
  const eqvPrem = (fRes.p_if_eqv && m0Share > 0) ? (fRes.p_if_eqv - m0Share) / m0Share : null;
  const evPrem = (fRes.p_if_ev && m0Share > 0) ? (fRes.p_if_ev - m0Share) / m0Share : null;

  dualTbody.innerHTML = `
    <tr>
      <td class="mono"><strong>P_if_EqV</strong> (EqV / N_dil)</td>
      <td class="num">${fmtUSD(fRes.p_if_eqv, 2)}</td>
      <td class="num">${fmtUSD(m0Share, 2)}</td>
      <td class="num ${eqvPrem !== null && eqvPrem < 0 ? 'text-crimson' : 'text-emerald'}">${fmtPct(eqvPrem, 2, true)}</td>
      <td>${fRes.selected_anchor_basis && fRes.selected_anchor_basis.includes('EQV') ? '<span class="badge badge-emerald">ANCHORED</span>' : (fRes.selected_anchor_basis === 'PER_SHARE' ? '<span class="badge badge-cyan">PER SHARE</span>' : '—')}</td>
    </tr>
    <tr>
      <td class="mono"><strong>P_if_EV</strong> ((EV - ND_strict) / N_dil)</td>
      <td class="num">${fmtUSD(fRes.p_if_ev, 2)}</td>
      <td class="num">${fmtUSD(m0Share, 2)}</td>
      <td class="num ${evPrem !== null && evPrem < 0 ? 'text-crimson' : 'text-emerald'}">${fmtPct(evPrem, 2, true)}</td>
      <td>${fRes.selected_anchor_basis && fRes.selected_anchor_basis.includes('EV') && !fRes.selected_anchor_basis.includes('EQV') ? '<span class="badge badge-emerald">ANCHORED</span>' : '—'}</td>
    </tr>
  `;

  ndilTbody.innerHTML = `
    <tr><td>N_basic</td><td class="num">${fmtShares(fRes.n_basic)}</td></tr>
    <tr><td>N_rsu_psu (CoC accel)</td><td class="num">${fmtShares(fRes.n_rsu_psu)}</td></tr>
    <tr><td>N_options (TSM)</td><td class="num">${fmtShares(fRes.n_options_tsm)}</td></tr>
    <tr><td>N_converts</td><td class="num">${fmtShares(fRes.n_converts)}</td></tr>
    <tr><td>N_makewhole_buf ${fRes.makewhole_guard_applied ? '<span class="badge badge-amber">1.5% GUARD</span>' : ''}</td><td class="num">${fmtShares(fRes.n_makewhole_buf)}</td></tr>
    <tr style="border-top:2px solid var(--border-accent);"><td><strong>N_dil Total</strong></td><td class="num"><strong>${fmtShares(fRes.n_dil)}</strong></td></tr>
  `;

  ndStrictTbody.innerHTML = `
    <tr><td>D_par (Total Debt)</td><td class="num">${fmtCompactUSD(fRes.d_par)}</td></tr>
    <tr><td>Pref_CoC + NCI</td><td class="num">${fmtCompactUSD((fRes.pref_coc || 0) + (fRes.nci_redeemable || 0))}</td></tr>
    <tr><td>0.79 &times; L_env/lit</td><td class="num">${fmtCompactUSD(0.79 * (fRes.l_env_lit || 0))}</td></tr>
    <tr><td>(-) C_unrestricted_corp</td><td class="num text-emerald">-${fmtCompactUSD(fRes.c_unrestricted_corp)}</td></tr>
    <tr style="border-top:2px solid var(--border-accent);"><td><strong>ND_strict</strong></td><td class="num"><strong>${fmtCompactUSD(fRes.nd_strict)}</strong></td></tr>
    <tr><td class="text-amber">Excluded C_restricted</td><td class="num text-amber">${fmtCompactUSD(fRes.c_restricted)}</td></tr>
    <tr><td class="text-amber">Excluded C_settlement_float</td><td class="num text-amber">${fmtCompactUSD(fRes.c_settlement_float)}</td></tr>
    <tr><td class="text-amber">Excluded C_custodial_funds</td><td class="num text-amber">${fmtCompactUSD(fRes.c_custodial_funds)}</td></tr>
  `;
}

function renderLadderAndDpin({ pAdj, dPin, pPin, pBreak, l1, l2, l3, l1Usd, l2Usd, l3Usd, l1Sh, l2Sh, l3Sh, pStarSpot, pStarL1, pMaxStar, cMaxUsd, deltaDStress, pLive, spotAboveL1, hitlTicketText, sArb, yDivPerm }) {
  const badgesEl = document.getElementById('t1-pstar-badges');
  const kpiEl = document.getElementById('t1-dpin-breakdown');
  const tbodyEl = document.getElementById('t1-ladder-tbody');
  const preEl = document.getElementById('t1-hitl-ticket');

  const pstarBadges = [];
  if (pStarSpot !== null && pStarSpot !== undefined) {
    pstarBadges.push(`<span class="badge ${pMaxStar && pStarSpot > pMaxStar ? 'badge-amber' : 'badge-cyan'}">p*(Spot): ${fmtPct(pStarSpot, 2)}</span>`);
  }
  if (pStarL1 !== null && pStarL1 !== undefined) {
    pstarBadges.push(`<span class="badge badge-emerald">p*(L1): ${fmtPct(pStarL1, 2)}</span>`);
  }
  if (pMaxStar !== null && pMaxStar !== undefined) {
    pstarBadges.push(`<span class="badge badge-neutral">p_max*: ${fmtPct(pMaxStar, 0)}</span>`);
  }
  if (spotAboveL1) {
    pstarBadges.push('<span class="badge badge-amber">SPOT &gt; L1 (WAIT FOR PULLBACK)</span>');
  }
  badgesEl.innerHTML = pstarBadges.join('');

  kpiEl.innerHTML = `
    <div class="kpi-card">
      <div class="kpi-label">P_adj / P_pin</div>
      <div class="kpi-value">${fmtUSD(pAdj, 2)} / ${fmtUSD(pPin, 2)}</div>
      <div class="kpi-sub">P_break: ${fmtUSD(pBreak, 2)}</div>
    </div>
    <div class="kpi-card">
      <div class="kpi-label">d_pin Discount</div>
      <div class="kpi-value">${fmtPct(dPin, 2)}</div>
      <div class="kpi-sub">&Delta;d_stress: ${fmtPct(deltaDStress || 0, 2, true)}${sArb !== undefined && sArb !== null ? ` | s_arb: ${fmtPct(sArb, 2)}` : ''}</div>
    </div>
    <div class="kpi-card">
      <div class="kpi-label">P_live vs L1_final</div>
      <div class="kpi-value">${fmtUSD(pLive, 2)} vs ${fmtUSD(l1, 2)}</div>
      <div class="kpi-sub">C_max: ${fmtUSD(cMaxUsd || 190000, 0)}</div>
    </div>
  `;

  if (!l1) {
    tbodyEl.innerHTML = '<tr><td colspan="7" class="text-muted">Ladder unavailable (deal rejected or P_pin &lt;= P_break).</td></tr>';
  } else {
    const weights = [0.50, 0.30, 0.20];
    const prices = [l1, l2, l3];
    const budgets = [l1Usd || (cMaxUsd * 0.5), l2Usd || (cMaxUsd * 0.3), l3Usd || (cMaxUsd * 0.2)];
    const shares = [l1Sh, l2Sh, l3Sh];
    const names = ['L1 (Primary)', 'L2 (Pullback)', 'L3 (Anti-Waterfall)'];

    tbodyEl.innerHTML = names
      .map((name, idx) => {
        const px = prices[idx];
        const tick = px ? Math.floor(px * 100 + 1e-9) / 100 : null;
        const sh = shares[idx] !== null && shares[idx] !== undefined ? Math.round(shares[idx]) : (tick ? Math.floor(budgets[idx] / px) : 0);
        const estNotional = tick ? sh * tick : 0;
        return `
          <tr>
            <td class="mono"><strong>${name}</strong></td>
            <td class="num">${(weights[idx] * 100).toFixed(0)}%</td>
            <td class="num">${fmtUSD(budgets[idx], 0)}</td>
            <td class="num">${fmtNum(px, 4)}</td>
            <td class="num text-emerald"><strong>${fmtUSD(tick, 2)}</strong></td>
            <td class="num">${sh.toLocaleString('en-US')}</td>
            <td class="num">${fmtUSD(estNotional, 2)}</td>
          </tr>
        `;
      })
      .join('');
  }

  preEl.textContent = hitlTicketText || 'No HITL limit ticket generated.';
  document.getElementById('btn-copy-hitl-ticket').disabled = !hitlTicketText;
}

function renderEvaluationResult(res) {
  STATE.currentEvaluation = res;
  updateDepthHint(res.market_telemetry, parseNumberOrNull('inp-depth-usd'));

  const titleEl = document.getElementById('t1-verdict-title');
  const subEl = document.getElementById('t1-verdict-sub');
  const badgesEl = document.getElementById('t1-verdict-badges');
  const bannerEl = document.getElementById('t1-verdict-banner');

  const statusCls = res.gate_status === 'PASS'
    ? 'badge-emerald'
    : res.gate_status === 'WARNING_ACK_REQUIRED' || res.gate_status === 'SKIPPED_MARKET_LOW'
      ? 'badge-amber'
      : 'badge-crimson';

  bannerEl.style.borderColor = res.gate_status === 'PASS'
    ? 'var(--emerald)'
    : res.gate_status === 'WARNING_ACK_REQUIRED' || res.gate_status === 'SKIPPED_MARKET_LOW'
      ? 'var(--amber)'
      : 'var(--crimson)';

  titleEl.textContent = `${res.ticker} — ${res.gate_status} (${res.outcome_status})`;
  subEl.textContent = res.rejection_reason
    ? `${res.rejection_code}: ${res.rejection_reason}`
    : `${res.headline} | Session: ${res.session_window_et} (${res.eval_time_et})`;

  badgesEl.innerHTML = [
    `<span class="badge ${statusCls}">${escapeHtml(res.gate_status)}</span>`,
    res.track ? `<span class="badge badge-cyan">${escapeHtml(res.track)} (T_${res.clock_td})</span>` : '',
    `<span class="badge badge-neutral">${escapeHtml(res.source_outlet)} (${escapeHtml(res.source_tier)})</span>`,
    `<span class="badge badge-neutral">${escapeHtml(res.session_window_et)}</span>`,
  ].join('');

  // Dec 6 23/5 Adverse Selection Guard
  const dec6Card = document.getElementById('t1-dec6-card');
  const d6 = res.dec6_guard || {};
  if (d6.warning_triggered) {
    dec6Card.classList.remove('hidden');
    dec6Card.className = d6.blocks_ticket_finalization ? 'flash-adverse-warning' : 'card';
    document.getElementById('t1-dec6-detail').textContent = d6.blocks_ticket_finalization
      ? 'Ticket copy & position promotion are LOCKED until you confirm why HFT algos have not swept the ask (>=10 chars).'
      : `Confirmed HITL Rationale: "${d6.user_rationale || ''}"`;
  } else {
    dec6Card.classList.add('hidden');
  }

  renderForensicsSection(res.forensics_result, res.p_unaffected, res.p_live);

  renderLadderAndDpin({
    pAdj: res.p_adj,
    dPin: res.d_pin,
    pPin: res.p_pin,
    pBreak: res.p_break,
    l1: res.l1_final,
    l2: res.l2_final,
    l3: res.l3_final,
    l1Usd: res.l1_usd,
    l2Usd: res.l2_usd,
    l3Usd: res.l3_usd,
    l1Sh: res.l1_shares,
    l2Sh: res.l2_shares,
    l3Sh: res.l3_shares,
    pStarSpot: res.p_star_spot,
    pStarL1: res.p_star_l1,
    pMaxStar: res.p_max_star,
    cMaxUsd: res.c_max_usd,
    deltaDStress: res.delta_d_stress,
    pLive: res.p_live,
    spotAboveL1: res.spot_above_l1,
    hitlTicketText: res.hitl_ticket_text,
  });

  const canPromote = Boolean(res.is_actionable && !(d6.blocks_ticket_finalization));
  document.getElementById('btn-promote-position').disabled = !canPromote;
  document.getElementById('btn-copy-hitl-ticket').disabled = Boolean(!res.hitl_ticket_text || d6.blocks_ticket_finalization);

  const gatesTbody = document.getElementById('t1-gates-tbody');
  gatesTbody.innerHTML = (res.gate_steps || [])
    .map((st) => {
      const bCls = st.passed ? 'badge-emerald' : 'badge-crimson';
      return `
        <tr>
          <td class="mono"><strong>${escapeHtml(st.gate)}</strong></td>
          <td><span class="badge ${bCls}">${st.passed ? 'PASS' : 'FAIL'}</span></td>
          <td class="mono">${escapeHtml(st.code)}</td>
          <td>${escapeHtml(st.detail)}</td>
        </tr>
      `;
    })
    .join('');
}

async function fetchForensicsForTicker(explicitTicker = null) {
  const ticker = (explicitTicker || document.getElementById('inp-ticker').value).trim().toUpperCase();
  if (!ticker) {
    showGlobalAlert('Enter a target ticker first.', 'INPUT REQUIRED');
    return;
  }
  hideGlobalAlert();
  const { qb, pRaw, headlineUsd, vLow, vHigh } = resolveDealAmountInputs();
  const body = {
    ticker,
    quote_basis: qb,
    p_raw_per_share: pRaw,
    headline_amount_usd: headlineUsd,
    v_low: vLow,
    v_high: vHigh,
    p_unaffected: parseNumberOrNull('inp-p-unaffected'),
    p_live: parseNumberOrNull('inp-p-live'),
    duration_tier: document.getElementById('inp-duration-tier').value || 'B',
    buyer_vote_required: Number(document.getElementById('inp-buyer-vote').value || '0'),
    misread_type: document.getElementById('inp-misread-type').value || 'NONE',
  };
  const data = await apiFetch('/api/forensics/calculate', { method: 'POST', body });
  STATE.currentForensics = data;

  if (data.market_telemetry) {
    const m = data.market_telemetry;
    if (!document.getElementById('inp-p-live').value) document.getElementById('inp-p-live').value = m.p_live;
    if (!document.getElementById('inp-p-unaffected').value) document.getElementById('inp-p-unaffected').value = m.p_unaffected;
    if (!document.getElementById('inp-p-session-low').value && m.p_session_low) document.getElementById('inp-p-session-low').value = m.p_session_low;
    if (!document.getElementById('inp-spread-pct').value && m.bid_ask_spread_pct !== null) document.getElementById('inp-spread-pct').value = m.bid_ask_spread_pct;
    if (!document.getElementById('inp-depth-usd').value && (m.depth_source !== 'YFINANCE_TOP_OF_BOOK_ESTIMATE' || Number(m.depth_within_50bps_usd) >= 25000)) {
      document.getElementById('inp-depth-usd').value = m.depth_within_50bps_usd;
    }
    if (!document.getElementById('inp-gics-sector').value && m.gics_sector) document.getElementById('inp-gics-sector').value = m.gics_sector;
    updateDepthHint(m, parseNumberOrNull('inp-depth-usd'));
  }

  renderForensicsSection(data.forensics_result, data.p_unaffected, data.p_live);
  if (data.ladders) {
    renderLadderAndDpin({
      pAdj: data.p_adj_result ? data.p_adj_result.p_adj : null,
      dPin: data.d_pin,
      pPin: data.p_pin,
      pBreak: data.p_break,
      l1: data.ladders.l1_final,
      l2: data.ladders.l2_final,
      l3: data.ladders.l3_final,
      l1Usd: data.ladders.tranches[0] ? data.ladders.tranches[0].budget_usd : null,
      l2Usd: data.ladders.tranches[1] ? data.ladders.tranches[1].budget_usd : null,
      l3Usd: data.ladders.tranches[2] ? data.ladders.tranches[2].budget_usd : null,
      l1Sh: data.ladders.tranches[0] ? data.ladders.tranches[0].shares : null,
      l2Sh: data.ladders.tranches[1] ? data.ladders.tranches[1].shares : null,
      l3Sh: data.ladders.tranches[2] ? data.ladders.tranches[2].shares : null,
      pStarSpot: data.ladders.p_star_spot,
      pStarL1: data.ladders.p_star_l1,
      pMaxStar: data.ladders.p_max_star,
      cMaxUsd: data.c_max_usd,
      deltaDStress: Number(STATE.macro?.delta_d_stress ?? (data.macro_stress_active ? 0.015 : 0)),
      pLive: data.p_live,
      spotAboveL1: data.p_live > data.ladders.l1_final,
      hitlTicketText: data.ladders.hitl_ticket_text,
      sArb: data.s_arb,
      yDivPerm: data.y_div_perm,
    });
  }
}

async function evaluateScoop(withDec6Confirm = false) {
  hideGlobalAlert();
  const rawPaste = document.getElementById('inp-raw-paste').value.trim();
  const ticker = document.getElementById('inp-ticker').value.trim().toUpperCase() || null;
  const headline = document.getElementById('inp-headline').value.trim() || null;
  const { qb, pRaw, headlineUsd, vLow, vHigh } = resolveDealAmountInputs();

  const activePreset = STATE.activePresetKey ? PRESETS[STATE.activePresetKey] : null;
  const pLiveVal = parseNumberOrNull('inp-p-live');
  const pUnaffVal = parseNumberOrNull('inp-p-unaffected');
  const pLowVal = parseNumberOrNull('inp-p-session-low');
  const spreadVal = parseNumberOrNull('inp-spread-pct');
  const depthVal = parseNumberOrNull('inp-depth-usd');
  const marketReplay = (
    activePreset
    && activePreset.ticker === ticker
    && activePreset.market_replay
    && pLiveVal !== null
    && pUnaffVal !== null
    && depthVal !== null
  )
    ? {
        domicile: activePreset.market_replay.domicile,
        exchange: activePreset.market_replay.exchange,
        entity_structure: activePreset.market_replay.entity_structure,
        unaffected_mcap_usd: activePreset.market_replay.unaffected_mcap_usd,
        addv_20d_usd: activePreset.market_replay.addv_20d_usd,
        p_unaffected: pUnaffVal,
        p_reference_close: activePreset.market_replay.p_reference_close ?? pUnaffVal,
        p_live: pLiveVal,
        p_session_low: pLowVal,
        bid_ask_spread_pct: spreadVal,
        depth_within_50bps_usd: depthVal,
        sector_etf_now: 1.0,
        sector_etf_unaffected: 1.0,
        y_div_current: 0.0,
      }
    : null;

  const body = {
    ticker,
    headline,
    raw_text: rawPaste,
    url: document.getElementById('inp-url').value.trim() || null,
    source_outlet: document.getElementById('inp-source-outlet').value || null,
    acquirer_name: document.getElementById('inp-acquirer').value.trim() || null,
    gics_sector: document.getElementById('inp-gics-sector').value.trim() || null,
    buyer_type: document.getElementById('inp-buyer-type').value || 'STRATEGIC',
    buyer_sp_rating: document.getElementById('inp-sp-rating').value.trim() || null,
    buyer_moodys_rating: document.getElementById('inp-moodys-rating').value.trim() || null,
    eval_timestamp_utc: document.getElementById('inp-eval-ts').value.trim() || null,
    eur_usd_fx_rate: parseNumberOrNull('inp-fx-rate'),
    quote_basis_override: qb,
    p_raw_per_share_override: pRaw,
    headline_amount_usd_override: headlineUsd,
    v_low_override: vLow,
    v_high_override: vHigh,
    misread_type: document.getElementById('inp-misread-type').value || null,
    p_live_override: pLiveVal,
    p_unaffected_override: pUnaffVal,
    p_session_low_override: pLowVal,
    bid_ask_spread_pct_override: spreadVal,
    depth_within_50bps_usd_override: depthVal,
    duration_tier: document.getElementById('inp-duration-tier').value || 'B',
    buyer_vote_required: Number(document.getElementById('inp-buyer-vote').value || '0'),
    consideration_type: document.getElementById('inp-consideration').value || null,
    is_fda_approved_commercial_biopharma_bolton: document.getElementById('chk-fda-bolton').checked,
    buyer_unrestricted_cash_usd: parseNumberOrNull('inp-buyer-cash'),
    buyer_revolver_avail_usd: parseNumberOrNull('inp-buyer-revolver'),
    at_rule_6190_collar: document.getElementById('chk-rule-6190').checked ? true : null,
    active_human_monitoring: document.getElementById('chk-active-human').checked,
    is_number_1_vs_number_2_horizontal_overlap: document.getElementById('chk-overlap-1v2').checked ? true : null,
    has_active_ftc_doj_litigation: document.getElementById('chk-ftc-lit').checked ? true : null,
    has_cfius_risk: document.getElementById('chk-cfius').checked ? true : null,
    user_adverse_selection_confirmed: withDec6Confirm ? true : document.getElementById('chk-dec6-confirm').checked,
    user_adverse_selection_rationale: document.getElementById('inp-dec6-rationale').value.trim() || null,
    ...(marketReplay ? { market: marketReplay } : {}),
    persist: true,
  };

  const res = await apiFetch('/api/scoops/evaluate', { method: 'POST', body });
  renderEvaluationResult(res);
  loadHealth().catch(() => {});
}

function updateDec6CharCount() {
  const len = document.getElementById('inp-dec6-rationale').value.trim().length;
  const el = document.getElementById('dec6-char-count');
  el.textContent = `${len} / 10 chars min`;
  el.className = `mono ${len >= 10 ? 'text-emerald' : 'text-amber'}`;
}

function promoteCurrentDealToTab2() {
  const ev = STATE.currentEvaluation;
  if (!ev) return;
  document.getElementById('t2-open-pos-panel').classList.remove('hidden');
  document.getElementById('op-deal-id').value = ev.deal_id || '';
  document.getElementById('op-ticker').value = ev.ticker || '';
  document.getElementById('op-gics-sector').value = ev.gics_sector || '';
  document.getElementById('op-acquirer').value = ev.acquirer_name || '';
  document.getElementById('op-track').value = ev.track || 'TRACK_2A';
  document.getElementById('op-cmax').value = ev.c_max_usd || 190000;
  document.getElementById('op-l1-px').value = ev.l1_final ? Number(ev.l1_final).toFixed(4) : '';
  document.getElementById('op-l1-sh').value = ev.l1_shares || '';
  document.getElementById('op-l2-px').value = ev.l2_final ? Number(ev.l2_final).toFixed(4) : '';
  document.getElementById('op-l2-sh').value = ev.l2_shares || '';
  document.getElementById('op-l3-px').value = ev.l3_final ? Number(ev.l3_final).toFixed(4) : '';
  switchTab('tab-2');
}

/* Tab 2: Active Positions */
function renderPositions() {
  const summaryEl = document.getElementById('t2-sleeve-summary');
  const listEl = document.getElementById('t2-positions-list');
  const s = STATE.positionsData.sleeve_summary;
  const positions = STATE.positionsData.positions || [];

  if (s) {
    document.getElementById('nav-pos-count').textContent = String(s.open_count);
    summaryEl.innerHTML = `
      <div class="kpi-card">
        <div class="kpi-label">Open Slots</div>
        <div class="kpi-value">${s.open_count} / ${s.max_concurrent_positions}</div>
        <div class="kpi-sub">${s.macro_stress_active ? 'MACRO STRESS CAP' : 'NORMAL CAP'}</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">Allocated / Sleeve</div>
        <div class="kpi-value">${fmtUSD(s.allocated_usd)} / ${fmtUSD(s.ira_sleeve_usd)}</div>
        <div class="kpi-sub">Idle $SGOV: ${fmtUSD(s.idle_sgov_usd)}</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">Active GICS Sectors</div>
        <div class="kpi-value" style="font-size:13px;">${escapeHtml((s.active_gics_sectors || []).join(', ') || 'None')}</div>
        <div class="kpi-sub">Distinct sector rule active</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">Active Acquirers</div>
        <div class="kpi-value" style="font-size:13px;">${escapeHtml((s.active_acquirers || []).join(', ') || 'None')}</div>
        <div class="kpi-sub">Distinct buyer/financing rule active</div>
      </div>
    `;
  }

  if (!positions.length) {
    listEl.innerHTML = '<div class="card"><div class="text-muted">No positions matching filter. Promote an actionable deal from Tab 1 or click "+ Open Position".</div></div>';
    return;
  }

  listEl.innerHTML = positions
    .map((pos) => {
      const cd = fmtCountdown(pos.clock_expires_at);
      const vbBanner = pos.velocity_breaker_paused
        ? `<div class="flash-velocity-breaker">
             <strong class="mono text-crimson">ANTI-WATERFALL VELOCITY BREAKER:</strong>
             L1 + L2 filled in &lt; 120s (${pos.velocity_breaker && pos.velocity_breaker.elapsed_seconds !== null ? Number(pos.velocity_breaker.elapsed_seconds).toFixed(1) + 's' : ''}) &mdash; L3 PAUSED FOR HUMAN VERIFICATION.
           </div>`
        : '';
      const extBtn = pos.track === 'TRACK_2A' && !pos.exclusivity_extended && pos.status === 'OPEN'
        ? `<button type="button" class="btn btn-sm btn-amber btn-extend-excl" data-pos-id="${escapeHtml(pos.position_id)}">Extend T_5 &rarr; T_8 (Exclusivity PR)</button>`
        : '';

      const exitTicketHtml = pos.exit_ticket
        ? (() => {
            const exCd = fmtCountdown(pos.exit_ticket.exit_window_expires_at_utc);
            return `
              <div class="sub-box" style="margin-top:10px;border-color:var(--emerald);">
                <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;margin-bottom:6px;">
                  <strong class="mono text-emerald">POST-8-K 48H EXIT TICKET (DA DETECTED)</strong>
                  <div style="display:flex;gap:6px;align-items:center;">
                    <span class="badge badge-cyan" data-exit-expires="${escapeHtml(pos.exit_ticket.exit_window_expires_at_utc)}">48h Window: ${exCd.label}</span>
                    <span class="badge badge-amber">Walk-Down: ${escapeHtml(pos.exit_ticket.mandatory_walkdown_et_label)}</span>
                  </div>
                </div>
                <pre class="ticket-pre">${escapeHtml(pos.exit_ticket.hitl_ticket_text)}</pre>
                <button type="button" class="btn btn-sm btn-emerald btn-copy-exit" data-pos-id="${escapeHtml(pos.position_id)}">Copy 48h Exit Ticket</button>
              </div>
            `;
          })()
        : '';

      const eventsHtml = (pos.execution_events || [])
        .map((ev) => `<tr><td class="mono">${escapeHtml(ev.event_timestamp_utc)}</td><td class="mono">${escapeHtml(ev.event_type)}</td><td>${escapeHtml(ev.tranche || '—')}</td><td class="num">${ev.price ? fmtUSD(ev.price, 4) : '—'}</td><td class="num">${ev.shares || '—'}</td><td>${escapeHtml(ev.notes || '')}</td></tr>`)
        .join('');

      const nowIso = new Date().toISOString().replace(/\.\d{3}Z$/, 'Z');

      return `
        <div class="card" data-position-id="${escapeHtml(pos.position_id)}">
          <div class="card-header">
            <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
              <strong class="mono" style="font-size:15px;">$${escapeHtml(pos.ticker)}</strong>
              <span class="badge badge-cyan">${escapeHtml(pos.track)} (T_${pos.clock_days})</span>
              <span class="badge ${pos.status === 'OPEN' ? 'badge-emerald' : 'badge-neutral'}">${escapeHtml(pos.status)}</span>
              <span class="badge badge-neutral">${escapeHtml(pos.gics_sector || 'No Sector')}</span>
              <span class="badge badge-neutral">${escapeHtml(pos.acquirer_name || 'No Acquirer')}</span>
              <span class="badge badge-neutral">C_max: ${fmtUSD(pos.c_max_usd)}</span>
            </div>
            <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
              <span class="badge ${cd.expired ? 'badge-crimson' : 'badge-amber'}" data-clock-expires="${escapeHtml(pos.clock_expires_at || '')}">Clock T_${pos.clock_days}: ${cd.label}</span>
              ${extBtn}
              ${pos.status === 'OPEN' ? `<button type="button" class="btn btn-sm btn-crimson btn-close-pos" data-pos-id="${escapeHtml(pos.position_id)}">Close / Mark Exited</button>` : ''}
            </div>
          </div>

          ${vbBanner}

          <div class="matrix-grid">
            <div class="sub-box">
              <h3 class="sub-box-title">3-Tranche Ladder &amp; Manual HITL Fill Log</h3>
              <table style="margin-bottom:8px;">
                <thead>
                  <tr><th>Tranche</th><th class="num">Price</th><th class="num">Shares</th><th>Filled At (UTC)</th><th>Status</th></tr>
                </thead>
                <tbody>
                  <tr>
                    <td class="mono">L1 (50%)</td><td class="num">${fmtUSD(pos.l1_price, 4)}</td><td class="num">${pos.l1_shares}</td>
                    <td class="mono">${escapeHtml(pos.l1_filled_at || '—')}</td>
                    <td>${pos.l1_filled_at ? '<span class="badge badge-emerald">FILLED</span>' : '<span class="badge badge-neutral">PENDING</span>'}</td>
                  </tr>
                  <tr>
                    <td class="mono">L2 (30%)</td><td class="num">${fmtUSD(pos.l2_price, 4)}</td><td class="num">${pos.l2_shares}</td>
                    <td class="mono">${escapeHtml(pos.l2_filled_at || '—')}</td>
                    <td>${pos.l2_filled_at ? '<span class="badge badge-emerald">FILLED</span>' : '<span class="badge badge-neutral">PENDING</span>'}</td>
                  </tr>
                  <tr>
                    <td class="mono">L3 (20%)</td><td class="num">${fmtUSD(pos.l3_price, 4)}</td><td class="num">${pos.l3_shares}</td>
                    <td class="mono">${escapeHtml(pos.l3_filled_at || '—')}</td>
                    <td>${pos.l3_filled_at ? '<span class="badge badge-emerald">FILLED</span>' : (pos.velocity_breaker_paused ? '<span class="badge badge-crimson">PAUSED</span>' : '<span class="badge badge-neutral">PENDING</span>')}</td>
                  </tr>
                </tbody>
              </table>
              ${pos.status === 'OPEN' ? `
                <div class="form-grid-4">
                  <div>
                    <label class="field-label">Tranche</label>
                    <select class="fill-tranche">
                      <option value="L1">L1</option>
                      <option value="L2">L2</option>
                      <option value="L3">L3</option>
                    </select>
                  </div>
                  <div>
                    <label class="field-label">Fill Price ($)</label>
                    <input type="number" step="any" class="fill-price" value="${pos.l1_price || ''}" />
                  </div>
                  <div>
                    <label class="field-label">Shares</label>
                    <input type="number" step="any" class="fill-shares" value="${pos.l1_shares || 100}" />
                  </div>
                  <div>
                    <label class="field-label">Filled At (UTC)</label>
                    <input type="text" class="fill-ts" value="${nowIso}" />
                  </div>
                </div>
                <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;">
                  <label style="font-size:11px;color:var(--text-secondary);">
                    <input type="checkbox" class="fill-override-vb" /> Override L3 Velocity Pause
                  </label>
                  <button type="button" class="btn btn-sm btn-emerald btn-log-fill" data-pos-id="${escapeHtml(pos.position_id)}">Log Manual HITL Fill</button>
                </div>
              ` : ''}
            </div>

            <div class="sub-box">
              <h3 class="sub-box-title">SEC EDGAR 8-K Item 1.01 DA Poller</h3>
              <div class="form-grid-2">
                <div>
                  <label class="field-label">P_8K Override ($)</label>
                  <input type="number" step="any" class="poll-p8k" value="${pos.p_8k || ''}" placeholder="e.g. 205.00" />
                </div>
                <div>
                  <label class="field-label">d_pin Actual (decimal)</label>
                  <input type="number" step="any" class="poll-dpin" value="${pos.d_pin_actual !== null && pos.d_pin_actual !== undefined ? pos.d_pin_actual : '0.025'}" />
                </div>
              </div>
              <div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center;">
                <button type="button" class="btn btn-sm btn-primary btn-poll-8k" data-pos-id="${escapeHtml(pos.position_id)}">Poll SEC EDGAR 8-K Item 1.01</button>
                <span class="mono text-muted" style="font-size:11px;">DA 8-K: ${escapeHtml(pos.da_8k_detected_at || 'Not detected yet')}</span>
              </div>
              ${exitTicketHtml}
            </div>
          </div>

          <details style="margin-top:8px;">
            <summary>Execution Events Audit Log (${(pos.execution_events || []).length})</summary>
            <table style="margin-top:6px;">
              <thead><tr><th>UTC</th><th>Event</th><th>Tranche</th><th class="num">Price</th><th class="num">Shares</th><th>Notes</th></tr></thead>
              <tbody>${eventsHtml || '<tr><td colspan="6" class="text-muted">No events.</td></tr>'}</tbody>
            </table>
          </details>
        </div>
      `;
    })
    .join('');

  listEl.querySelectorAll('.btn-log-fill').forEach((btn) => {
    btn.addEventListener('click', async () => {
      const card = btn.closest('[data-position-id]');
      const posId = btn.dataset.posId;
      await apiFetch(`/api/positions/${encodeURIComponent(posId)}/fill`, {
        method: 'POST',
        body: {
          tranche: card.querySelector('.fill-tranche').value,
          price: Number(card.querySelector('.fill-price').value),
          shares: Number(card.querySelector('.fill-shares').value),
          filled_at_utc: card.querySelector('.fill-ts').value.trim() || null,
          override_velocity_pause: card.querySelector('.fill-override-vb').checked,
        },
      });
      await loadPositions();
    });
  });

  listEl.querySelectorAll('.btn-poll-8k').forEach((btn) => {
    btn.addEventListener('click', async () => {
      const card = btn.closest('[data-position-id]');
      const posId = btn.dataset.posId;
      const p8kRaw = card.querySelector('.poll-p8k').value.trim();
      const dpinRaw = card.querySelector('.poll-dpin').value.trim();
      await apiFetch(`/api/positions/${encodeURIComponent(posId)}/poll-8k`, {
        method: 'POST',
        body: {
          force_refresh: true,
          p_8k_override: p8kRaw ? Number(p8kRaw) : null,
          d_pin_actual_override: dpinRaw ? Number(dpinRaw) : null,
        },
      });
      await loadPositions();
    });
  });

  listEl.querySelectorAll('.btn-extend-excl').forEach((btn) => {
    btn.addEventListener('click', async () => {
      await apiFetch(`/api/positions/${encodeURIComponent(btn.dataset.posId)}/exclusivity`, {
        method: 'POST',
        body: { exclusivity_pr_confirmed: true },
      });
      await loadPositions();
    });
  });

  listEl.querySelectorAll('.btn-close-pos').forEach((btn) => {
    btn.addEventListener('click', async () => {
      await apiFetch(`/api/positions/${encodeURIComponent(btn.dataset.posId)}/close`, {
        method: 'POST',
        body: { status: 'CLOSED' },
      });
      await loadPositions();
    });
  });

  listEl.querySelectorAll('.btn-copy-exit').forEach((btn) => {
    btn.addEventListener('click', () => {
      const pos = (STATE.positionsData.positions || []).find((p) => p.position_id === btn.dataset.posId);
      if (pos && pos.exit_ticket) {
        copyText(pos.exit_ticket.hitl_ticket_text, btn, 'Copy 48h Exit Ticket');
      }
    });
  });
}

async function loadPositions() {
  const showClosed = document.getElementById('chk-t2-show-closed').checked;
  const data = await apiFetch(`/api/positions?include_closed=${showClosed ? 'true' : 'false'}`);
  STATE.positionsData = data;
  renderPositions();
}

async function submitOpenPosition() {
  hideGlobalAlert();
  const dealId = document.getElementById('op-deal-id').value.trim() || null;
  const ticker = document.getElementById('op-ticker').value.trim().toUpperCase() || null;
  const body = {
    deal_id: dealId,
    ticker,
    gics_sector: document.getElementById('op-gics-sector').value.trim(),
    acquirer_name: document.getElementById('op-acquirer').value.trim(),
    financing_group: document.getElementById('op-financing-group').value.trim() || null,
    track: document.getElementById('op-track').value || null,
    c_max_usd: parseNumberOrNull('op-cmax'),
    l1_price: parseNumberOrNull('op-l1-px'),
    l1_shares: parseNumberOrNull('op-l1-sh'),
    l2_price: parseNumberOrNull('op-l2-px'),
    l2_shares: parseNumberOrNull('op-l2-sh'),
    l3_price: parseNumberOrNull('op-l3-px'),
  };
  await apiFetch('/api/positions/open', { method: 'POST', body });
  document.getElementById('t2-open-pos-panel').classList.add('hidden');
  await loadPositions();
}

/* Tab 3: Backtest & Control Universe */
function renderBacktest() {
  const bt = STATE.backtest;
  if (!bt) return;
  const s = bt.summary;
  const rows = bt.rows || [];

  document.getElementById('nav-bt-count').textContent = String(s.total_deals);
  document.getElementById('t3-run-meta').textContent = `Run ID: ${s.run_id} · Evaluated: ${s.evaluated_at_utc} · Persisted: ${s.persisted_to_db}`;

  document.getElementById('t3-kpi-grid').innerHTML = `
    <div class="kpi-card">
      <div class="kpi-label">Total Denominator</div>
      <div class="kpi-value">${s.total_deals} Deals</div>
      <div class="kpi-sub">${s.actionable_count} pass &middot; ${s.filled_count} filled &middot; ${s.skipped_count} skip &middot; ${s.rejected_count} rej</div>
    </div>
    <div class="kpi-card">
      <div class="kpi-label">OOS Hit Rate (Traded)</div>
      <div class="kpi-value text-emerald">${fmtPct(s.oos_hit_rate_traded, 1)} (${s.win_count}W/${s.loss_count}L)</div>
      <div class="kpi-sub">Denominator Hit Rate: ${fmtPct(s.oos_hit_rate_denominator, 1)}</div>
    </div>
    <div class="kpi-card">
      <div class="kpi-label">Break-Even Hit Rate</div>
      <div class="kpi-value">${fmtPct(s.break_even_hit_rate, 1)}</div>
      <div class="kpi-sub">w/ $SGOV: ${fmtPct(s.break_even_hit_rate_sgov, 1)} | p*: ${fmtPct(s.implied_break_even_p_star, 1)}</div>
    </div>
    <div class="kpi-card">
      <div class="kpi-label">Realized Portfolio P&amp;L</div>
      <div class="kpi-value ${s.total_realized_pnl_usd >= 0 ? 'text-emerald' : 'text-crimson'}">${fmtUSD(s.total_realized_pnl_usd, 2)}</div>
      <div class="kpi-sub">Deployed: ${fmtUSD(s.total_deployed_capital_usd, 0)}</div>
    </div>
    <div class="kpi-card">
      <div class="kpi-label">Ex-Ante Expected EV</div>
      <div class="kpi-value text-cyan">${fmtUSD(s.total_expected_ev_usd, 2)}</div>
      <div class="kpi-sub">EV vs $SGOV: ${fmtUSD(s.portfolio_ev_vs_sgov_usd, 2)}</div>
    </div>
    <div class="kpi-card">
      <div class="kpi-label">$SGOV Benchmark</div>
      <div class="kpi-value">${fmtUSD(s.deployed_sgov_opportunity_cost_usd, 2)}</div>
      <div class="kpi-sub">Idle: ${fmtUSD(s.idle_sgov_carry_usd, 2)} | Period: ${fmtUSD(s.sleeve_sgov_period_carry_usd, 2)}</div>
    </div>
    <div class="kpi-card">
      <div class="kpi-label">Avoided Unfiltered Loss</div>
      <div class="kpi-value text-emerald">${fmtUSD(s.avoided_loss_vs_unfiltered_usd, 2)}</div>
      <div class="kpi-sub">Unfiltered CF: ${fmtUSD(s.total_counterfactual_pnl_usd, 2)}</div>
    </div>
  `;

  const search = STATE.t3Search.toLowerCase();
  const filtered = rows.filter((r) => {
    if (STATE.t3FilterStatus !== 'ALL' && r.fill_status !== STATE.t3FilterStatus) return false;
    if (STATE.t3FilterTrack !== 'ALL') {
      if (STATE.t3FilterTrack === 'NONE' && r.track !== null) return false;
      if (STATE.t3FilterTrack !== 'NONE' && r.track !== STATE.t3FilterTrack) return false;
    }
    if (search) {
      const hay = `${r.ticker} ${r.control_group} ${r.rejection_code || ''} ${r.rejection_reason || ''} ${r.notes || ''}`.toLowerCase();
      if (!hay.includes(search)) return false;
    }
    return true;
  });

  const tbody = document.getElementById('t3-scorecard-tbody');
  tbody.innerHTML = filtered
    .map((r) => {
      const gateCls = r.gate_status === 'PASS'
        ? 'badge-emerald'
        : r.gate_status === 'SKIPPED_MARKET_LOW' || r.gate_status === 'WARNING_ACK_REQUIRED'
          ? 'badge-amber'
          : 'badge-crimson';
      const floatBadge = r.c_settlement_float_stripped_usd > 0
        ? `<span class="badge badge-cyan">Float -${fmtCompactUSD(r.c_settlement_float_stripped_usd)}</span>`
        : '';
      const misreadBadge = r.misread_flag && r.misread_flag !== 'NONE'
        ? `<span class="badge badge-amber">${escapeHtml(r.misread_flag)}</span>`
        : '';
      const dec6Badge = r.dec6_adverse_selection_warning
        ? '<span class="badge badge-crimson">DEC6 23/5</span>'
        : '';
      return `
        <tr>
          <td>
            <div class="mono"><strong>$${escapeHtml(r.ticker)}</strong></div>
            <div class="text-muted" style="font-size:10.5px;">${escapeHtml(r.control_group)}</div>
          </td>
          <td>
            <div class="mono">${escapeHtml(r.source_outlet)} (${escapeHtml(r.source_tier)})</div>
            <div class="text-cyan mono" style="font-size:11px;">${escapeHtml(r.track || 'REJECTED')}</div>
          </td>
          <td>
            <div><span class="badge ${gateCls}">${escapeHtml(r.gate_status)}</span></div>
            <div class="mono" style="font-size:11px;margin-top:3px;">${escapeHtml(r.fill_status)} ${r.filled_tranches.length ? `(${escapeHtml(r.filled_tranches.join('+'))})` : ''}</div>
          </td>
          <td>
            <div style="font-size:11px;">${escapeHtml(r.rejection_code ? `${r.rejection_code}: ${r.rejection_reason || ''}` : r.notes)}</div>
            <div style="display:flex;gap:4px;flex-wrap:wrap;margin-top:3px;">${floatBadge}${misreadBadge}${dec6Badge}</div>
          </td>
          <td class="num">
            <div>Live ${fmtUSD(r.p_live, 2)} / Adj ${fmtUSD(r.p_adj, 2)}</div>
            <div class="text-muted">Pin ${fmtUSD(r.p_pin, 2)} / Brk ${fmtUSD(r.p_break, 2)}</div>
          </td>
          <td class="num">
            <div>d_pin ${fmtPct(r.d_pin, 2)}</div>
            <div>L1 ${fmtUSD(r.l1_final, 2)} / p* ${fmtPct(r.p_star_l1, 1)}</div>
          </td>
          <td class="num">
            <div class="${r.realized_pnl_usd > 0 ? 'text-emerald' : r.realized_pnl_usd < 0 ? 'text-crimson' : ''}">${fmtUSD(r.realized_pnl_usd, 2)}</div>
            <div class="text-cyan">EV ${fmtUSD(r.expected_ev_usd, 2)}</div>
          </td>
          <td class="num">
            <div class="${r.counterfactual_pnl_usd < 0 ? 'text-crimson' : ''}">${fmtUSD(r.counterfactual_pnl_usd, 2)}</div>
            <div class="text-muted">$SGOV ${fmtUSD(r.sgov_benchmark_usd, 2)}</div>
          </td>
          <td>
            <button type="button" class="btn btn-sm btn-inspect-deal" data-deal-id="${escapeHtml(r.deal_id)}">Inspect</button>
          </td>
        </tr>
      `;
    })
    .join('');

  tbody.querySelectorAll('.btn-inspect-deal').forEach((btn) => {
    btn.addEventListener('click', async () => {
      const data = await apiFetch(`/api/deals/${encodeURIComponent(btn.dataset.dealId)}`);
      if (data && data.evaluation && data.evaluation.ticker) {
        renderEvaluationResult(data.evaluation);
        switchTab('tab-1');
      }
    });
  });
}

async function loadBacktest(explicitRun = false) {
  const includeLive = document.getElementById('chk-bt-include-live').checked;
  const data = explicitRun
    ? await apiFetch('/api/backtest/run', {
        method: 'POST',
        body: { run_id: 'control_2026_run', persist: true, include_live_deals: includeLive },
      })
    : await apiFetch(`/api/backtest/control-universe?include_live_deals=${includeLive ? 'true' : 'false'}`);
  STATE.backtest = data;
  renderBacktest();
}

function tickClocks() {
  const clockEl = document.getElementById('live-et-clock');
  if (clockEl) clockEl.textContent = computeEtSession();

  document.querySelectorAll('[data-clock-expires]').forEach((el) => {
    const iso = el.dataset.clockExpires;
    if (!iso) return;
    const cd = fmtCountdown(iso);
    const prefix = el.textContent.split(':')[0] || 'Clock';
    el.textContent = `${prefix}: ${cd.label}`;
    el.className = `badge ${cd.expired ? 'badge-crimson' : 'badge-amber'}`;
  });

  document.querySelectorAll('[data-exit-expires]').forEach((el) => {
    const iso = el.dataset.exitExpires;
    if (!iso) return;
    const cd = fmtCountdown(iso);
    el.textContent = `48h Window: ${cd.label}`;
  });
}

function toggleAutoPoll8k(enabled) {
  if (STATE.autoPoll8kTimer) {
    clearInterval(STATE.autoPoll8kTimer);
    STATE.autoPoll8kTimer = null;
  }
  if (!enabled) return;
  STATE.autoPoll8kTimer = setInterval(async () => {
    const openPositions = (STATE.positionsData.positions || []).filter((p) => p.status === 'OPEN');
    for (const pos of openPositions) {
      try {
        await apiFetch(`/api/positions/${encodeURIComponent(pos.position_id)}/poll-8k`, {
          method: 'POST',
          body: { force_refresh: true },
        });
      } catch {
        // Ignore transient offline 8-K poll errors during background tick
      }
    }
    if (openPositions.length) {
      loadPositions().catch(() => {});
    }
  }, 60000);
}

document.addEventListener('DOMContentLoaded', () => {
  document.getElementById('btn-dismiss-alert').addEventListener('click', hideGlobalAlert);

  document.querySelectorAll('.tab-btn').forEach((btn) => {
    btn.addEventListener('click', () => switchTab(btn.dataset.tab));
  });

  document.getElementById('btn-refresh-macro').addEventListener('click', () => loadMacro(true).catch(() => {}));
  document.getElementById('btn-poll-wire').addEventListener('click', () => loadWire(true).catch(() => {}));
  document.getElementById('sel-wire-filter').addEventListener('change', renderWireFeed);
  document.getElementById('chk-wire-ma-only').addEventListener('change', renderWireFeed);

  document.querySelectorAll('.preset-btn').forEach((btn) => {
    btn.addEventListener('click', () => applyPreset(btn.dataset.preset));
  });

  document.getElementById('inp-ticker').addEventListener('input', (e) => {
    const val = e.target.value.trim().toUpperCase();
    if (STATE.activePresetKey && PRESETS[STATE.activePresetKey]?.ticker !== val) {
      STATE.activePresetKey = null;
    }
  });
  document.getElementById('inp-depth-usd').addEventListener('input', () => {
    updateDepthHint(null, parseNumberOrNull('inp-depth-usd'));
  });

  document.getElementById('btn-eval-ts-now').addEventListener('click', () => {
    document.getElementById('inp-eval-ts').value = new Date().toISOString().replace(/\.\d{3}Z$/, 'Z');
  });
  document.getElementById('btn-eval-ts-dec6-sip').addEventListener('click', () => {
    document.getElementById('inp-eval-ts').value = '2026-12-07T02:15:00Z';
  });

  document.getElementById('btn-fetch-forensics').addEventListener('click', () => fetchForensicsForTicker().catch(() => {}));
  document.getElementById('btn-calc-forensics-only').addEventListener('click', () => fetchForensicsForTicker().catch(() => {}));
  document.getElementById('btn-evaluate-scoop').addEventListener('click', () => evaluateScoop(false).catch(() => {}));

  document.getElementById('inp-dec6-rationale').addEventListener('input', updateDec6CharCount);
  document.getElementById('btn-dec6-resubmit').addEventListener('click', () => {
    const rationale = document.getElementById('inp-dec6-rationale').value.trim();
    const confirmed = document.getElementById('chk-dec6-confirm').checked;
    if (!confirmed || rationale.length < 10) {
      showGlobalAlert('Check confirmation box and enter at least 10 characters explaining why HFT algos have not swept the ask.', 'DEC 6 23/5 CONFIRMATION REQUIRED');
      return;
    }
    evaluateScoop(true).catch(() => {});
  });

  document.getElementById('btn-copy-hitl-ticket').addEventListener('click', () => {
    const text = document.getElementById('t1-hitl-ticket').textContent;
    copyText(text, document.getElementById('btn-copy-hitl-ticket'), 'Copy HITL Limit Ticket');
  });
  document.getElementById('btn-promote-position').addEventListener('click', promoteCurrentDealToTab2);

  // Tab 2 listeners
  document.getElementById('btn-toggle-open-pos').addEventListener('click', () => {
    document.getElementById('t2-open-pos-panel').classList.toggle('hidden');
  });
  document.getElementById('btn-close-open-drawer').addEventListener('click', () => {
    document.getElementById('t2-open-pos-panel').classList.add('hidden');
  });
  document.getElementById('btn-submit-open-pos').addEventListener('click', () => submitOpenPosition().catch(() => {}));
  document.getElementById('btn-refresh-positions').addEventListener('click', () => loadPositions().catch(() => {}));
  document.getElementById('chk-t2-show-closed').addEventListener('change', () => loadPositions().catch(() => {}));
  document.getElementById('chk-auto-poll-8k').addEventListener('change', (e) => toggleAutoPoll8k(e.target.checked));

  // Tab 3 listeners
  document.getElementById('btn-run-backtest').addEventListener('click', () => loadBacktest(true).catch(() => {}));
  document.getElementById('chk-bt-include-live').addEventListener('change', () => loadBacktest(false).catch(() => {}));
  document.getElementById('sel-t3-track').addEventListener('change', (e) => {
    STATE.t3FilterTrack = e.target.value;
    renderBacktest();
  });
  document.getElementById('inp-t3-search').addEventListener('input', (e) => {
    STATE.t3Search = e.target.value;
    renderBacktest();
  });
  document.querySelectorAll('#t3-filter-chips .chip-btn').forEach((btn) => {
    btn.addEventListener('click', () => {
      document.querySelectorAll('#t3-filter-chips .chip-btn').forEach((b) => b.classList.remove('active'));
      btn.classList.add('active');
      STATE.t3FilterStatus = btn.dataset.status;
      renderBacktest();
    });
  });

  tickClocks();
  STATE.clockTimer = setInterval(tickClocks, 1000);

  Promise.allSettled([
    loadHealth(),
    loadMacro(false),
    loadWire(false),
    loadPositions(),
    loadBacktest(false),
  ]);
});
