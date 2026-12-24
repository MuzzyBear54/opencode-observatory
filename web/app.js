/* OpenCode Observatory dashboard.
 *
 * Vanilla JS, no dependencies, no network access beyond same-origin /api.
 * Every dynamic string is escaped before being inserted into HTML.
 */

'use strict';

const DEFAULT_RANGE = '30d';

const state = {
  range: DEFAULT_RANGE,
  meta: null,
};

/* ------------------------------------------------------------------ utils */

const $ = (selector) => document.querySelector(selector);

function esc(value) {
  if (value === null || value === undefined) return '';
  return String(value)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

function fmtInt(value) {
  if (value === null || value === undefined) return '—';
  const number = Number(value);
  if (!isFinite(number)) return '—';
  return number.toLocaleString();
}

function fmtTokens(value) {
  if (value === null || value === undefined) return '—';
  const number = Number(value);
  if (!isFinite(number)) return '—';
  if (number >= 1e9) return (number / 1e9).toFixed(2) + 'B';
  if (number >= 1e6) return (number / 1e6).toFixed(2) + 'M';
  if (number >= 1e3) return (number / 1e3).toFixed(1) + 'k';
  return String(number);
}

function fmtMoney(value) {
  if (value === null || value === undefined) return 'unknown';
  const number = Number(value);
  if (!isFinite(number)) return 'unknown';
  if (number === 0) return '$0';
  if (number < 0.01) return '$' + number.toFixed(6);
  return '$' + number.toFixed(4);
}

function fmtPct(value) {
  if (value === null || value === undefined) return '—';
  const number = Number(value);
  if (!isFinite(number)) return '—';
  return (number * 100).toFixed(1) + '%';
}

function fmtRatio(value) {
  if (value === null || value === undefined) return '—';
  const number = Number(value);
  if (!isFinite(number)) return '—';
  return number.toFixed(2);
}

function fmtNumber(value) {
  if (value === null || value === undefined) return '—';
  const number = Number(value);
  if (!isFinite(number)) return '—';
  return number.toLocaleString(undefined, { maximumFractionDigits: 1 });
}

function fmtDur(ms) {
  if (ms === null || ms === undefined) return '—';
  const seconds = ms / 1000;
  if (seconds < 60) return seconds.toFixed(1) + 's';
  const minutes = seconds / 60;
  if (minutes < 60) return minutes.toFixed(1) + 'm';
  const hours = minutes / 60;
  if (hours < 24) return hours.toFixed(1) + 'h';
  return (hours / 24).toFixed(1) + 'd';
}

function fmtDate(isoString) {
  if (!isoString) return '—';
  const date = new Date(isoString);
  if (isNaN(date.getTime())) return '—';
  const sameYear = date.getFullYear() === new Date().getFullYear();
  return date.toLocaleDateString(undefined, {
    month: 'short',
    day: 'numeric',
    year: sameYear ? undefined : 'numeric',
  });
}

function fmtDateTime(isoString) {
  if (!isoString) return '—';
  const date = new Date(isoString);
  if (isNaN(date.getTime())) return '—';
  return date.toLocaleString(undefined, {
    month: 'short',
    day: 'numeric',
    hour: '2-digit',
    minute: '2-digit',
  });
}

function fmtAge(seconds) {
  if (seconds === null || seconds === undefined) return 'never';
  if (seconds < 60) return seconds + 's ago';
  if (seconds < 3600) return Math.round(seconds / 60) + 'm ago';
  if (seconds < 86400) return Math.round(seconds / 3600) + 'h ago';
  return Math.round(seconds / 86400) + 'd ago';
}

function badge(text, kind) {
  return '<span class="badge ' + (kind || '') + '">' + esc(text) + '</span>';
}

function modelName(model) {
  if (!model) return 'unknown';
  return model.slug || model.key || 'unknown';
}

function emptyState(title, detail) {
  return (
    '<div class="empty"><strong>' +
    esc(title) +
    '</strong>' +
    (detail ? '<span>' + esc(detail) + '</span>' : '') +
    '</div>'
  );
}

function errorHtml(error) {
  const detail = error && error.message ? error.message : String(error);
  if (error && error.status === 503) {
    return (
      '<div class="error"><h3>Observatory index not found</h3>' +
      '<p>' + esc(detail) + '</p>' +
      '<p>Build the local index first:</p>' +
      '<p><code>python -m opencode_observatory ingest</code></p></div>'
    );
  }
  return (
    '<div class="error"><h3>Request failed</h3><p>' + esc(detail) + '</p></div>'
  );
}

/* --------------------------------------------------------------------- API */

async function api(path, params) {
  const url = new URL(path, window.location.origin);
  Object.entries(params || {}).forEach(([key, value]) => {
    if (value !== undefined && value !== null && value !== '') {
      url.searchParams.set(key, value);
    }
  });
  const response = await fetch(url.toString(), { headers: { Accept: 'application/json' } });
  let body = null;
  try {
    body = await response.json();
  } catch (error) {
    body = null;
  }
  if (!response.ok) {
    const failure = new Error((body && body.detail) || body && body.error || 'HTTP ' + response.status);
    failure.status = response.status;
    failure.body = body;
    throw failure;
  }
  return body;
}

/* ------------------------------------------------------------------ charts */

function chartEmpty(message) {
  return '<div class="chart-empty">' + esc(message || 'No data for this range') + '</div>';
}

function shortDay(key) {
  if (!key) return '';
  const parts = key.split('-');
  if (parts.length !== 3) return key;
  const date = new Date(Number(parts[0]), Number(parts[1]) - 1, Number(parts[2]));
  return date.toLocaleDateString(undefined, { month: 'short', day: 'numeric' });
}

function lineChart(series, valueFn, options) {
  const opts = options || {};
  const values = series.map((item) => Number(valueFn(item)) || 0);
  if (!values.length || Math.max.apply(null, values) === 0) {
    return chartEmpty(opts.empty);
  }
  const width = 800;
  const height = 190;
  const pad = { left: 48, right: 12, top: 12, bottom: 24 };
  const max = Math.max.apply(null, values) * 1.08;
  const count = values.length;
  const xAt = (index) =>
    pad.left + (count === 1 ? (width - pad.left - pad.right) / 2 : (index * (width - pad.left - pad.right)) / (count - 1));
  const yAt = (value) => pad.top + (height - pad.top - pad.bottom) * (1 - value / max);
  const points = values.map((value, index) => [xAt(index), yAt(value)]);
  const line = points
    .map((point, index) => (index === 0 ? 'M' : 'L') + point[0].toFixed(1) + ' ' + point[1].toFixed(1))
    .join(' ');
  const area =
    line +
    ' L ' + points[count - 1][0].toFixed(1) + ' ' + (height - pad.bottom) +
    ' L ' + points[0][0].toFixed(1) + ' ' + (height - pad.bottom) + ' Z';

  let grid = '';
  [0, 0.5, 1].forEach((fraction) => {
    const y = pad.top + (height - pad.top - pad.bottom) * fraction;
    const value = max * (1 - fraction);
    grid +=
      '<line class="grid-line" x1="' + pad.left + '" y1="' + y.toFixed(1) +
      '" x2="' + (width - pad.right) + '" y2="' + y.toFixed(1) + '"></line>';
    grid +=
      '<text class="axis" x="' + (pad.left - 6) + '" y="' + (y + 3).toFixed(1) +
      '" text-anchor="end">' + esc(fmtTokens(value)) + '</text>';
  });

  const first = series[0] && series[0].date;
  const middle = series[Math.floor((count - 1) / 2)] && series[Math.floor((count - 1) / 2)].date;
  const last = series[count - 1] && series[count - 1].date;
  const labels = [first, middle, last].map((key, index) => {
    if (!key) return '';
    const x = index === 0 ? pad.left : index === 2 ? width - pad.right : width / 2;
    return (
      '<text class="axis" x="' + x + '" y="' + (height - 6) +
      '" text-anchor="' + (index === 0 ? 'start' : index === 2 ? 'end' : 'middle') + '">' +
      esc(shortDay(key)) + '</text>'
    );
  });

  return (
    '<div class="chart"><svg viewBox="0 0 ' + width + ' ' + height +
    '" role="img" aria-label="' + esc(opts.label || 'time series') + '">' +
    grid +
    '<path class="area" d="' + area + '"></path>' +
    '<path class="line" d="' + line + '"></path>' +
    labels.join('') +
    '</svg></div>'
  );
}

function barSeries(series, valueFn, options) {
  const opts = options || {};
  const values = series.map((item) => Number(valueFn(item)) || 0);
  if (!values.length || Math.max.apply(null, values) === 0) {
    return chartEmpty(opts.empty);
  }
  const width = 800;
  const height = 190;
  const pad = { left: 44, right: 12, top: 12, bottom: 24 };
  const max = Math.max.apply(null, values);
  const slot = (width - pad.left - pad.right) / values.length;
  const barWidth = Math.max(2, slot * 0.62);
  let bars = '';
  values.forEach((value, index) => {
    const barHeight = ((height - pad.top - pad.bottom) * value) / max;
    const x = pad.left + slot * index + (slot - barWidth) / 2;
    const y = height - pad.bottom - barHeight;
    bars +=
      '<rect class="bar" x="' + x.toFixed(1) + '" y="' + y.toFixed(1) +
      '" width="' + barWidth.toFixed(1) + '" height="' + Math.max(0, barHeight).toFixed(1) +
      '" rx="2"></rect>';
  });
  let grid = '';
  [0, 0.5, 1].forEach((fraction) => {
    const y = pad.top + (height - pad.top - pad.bottom) * fraction;
    grid +=
      '<line class="grid-line" x1="' + pad.left + '" y1="' + y.toFixed(1) +
      '" x2="' + (width - pad.right) + '" y2="' + y.toFixed(1) + '"></line>';
    grid +=
      '<text class="axis" x="' + (pad.left - 6) + '" y="' + (y + 3).toFixed(1) +
      '" text-anchor="end">' + esc(fmtTokens(max * (1 - fraction))) + '</text>';
  });
  const first = series[0] && series[0].date;
  const last = series[series.length - 1] && series[series.length - 1].date;
  const labels =
    series.length === 1
      ? '<text class="axis" x="' + width / 2 + '" y="' + (height - 6) +
        '" text-anchor="middle">' + esc(shortDay(first)) + '</text>'
      : '<text class="axis" x="' + pad.left + '" y="' + (height - 6) + '" text-anchor="start">' +
        esc(shortDay(first)) + '</text>' +
        '<text class="axis" x="' + (width - pad.right) + '" y="' + (height - 6) + '" text-anchor="end">' +
        esc(shortDay(last)) + '</text>';
  return (
    '<div class="chart"><svg viewBox="0 0 ' + width + ' ' + height +
    '" role="img" aria-label="' + esc(opts.label || 'bar series') + '">' +
    grid + bars + labels + '</svg></div>'
  );
}

function barList(items, valueFn, labelFn, options) {
  const opts = options || {};
  const rows = items || [];
  if (!rows.length) return emptyState(opts.emptyTitle || 'No data', opts.emptyDetail || '');
  const max = Math.max.apply(null, rows.map((item) => Number(valueFn(item)) || 0));
  if (!max) return emptyState(opts.emptyTitle || 'No data', opts.emptyDetail || '');
  return (
    '<div class="bar-list">' +
    rows
      .map((item) => {
        const value = Number(valueFn(item)) || 0;
        const width = Math.max(1, (value / max) * 100);
        return (
          '<div class="bar-row">' +
          '<span class="bar-label" title="' + esc(labelFn(item)) + '">' + esc(labelFn(item)) + '</span>' +
          '<span class="bar-track"><span class="bar-fill ' + (opts.alt ? 'alt' : '') +
          '" style="width:' + width.toFixed(1) + '%"></span></span>' +
          '<span class="num">' + esc(opts.format ? opts.format(value) : fmtInt(value)) + '</span>' +
          '</div>'
        );
      })
      .join('') +
    '</div>'
  );
}

/* ------------------------------------------------------------------- cards */

function kpi(label, value, sub, options) {
  const opts = options || {};
  return (
    '<div class="kpi ' + (opts.kind || '') + '">' +
    '<span class="label">' + esc(label) + '</span>' +
    '<span class="value ' + (opts.small ? 'small' : '') + '">' + value + '</span>' +
    (sub ? '<span class="sub">' + esc(sub) + '</span>' : '') +
    '</div>'
  );
}

function tokenSummary(tokens) {
  return (
    'in ' + fmtTokens(tokens.input) +
    ' · out ' + fmtTokens(tokens.output) +
    ' · reason ' + fmtTokens(tokens.reasoning) +
    ' · cache r/w ' + fmtTokens(tokens.cache_read) + '/' + fmtTokens(tokens.cache_write)
  );
}

function tokensCell(tokens) {
  return (
    '<span class="nowrap">' + fmtTokens(tokens.total) + '</span>' +
    '<span class="sub">in ' + fmtTokens(tokens.input) + ' · out ' + fmtTokens(tokens.output) +
    (tokens.reasoning ? ' · r ' + fmtTokens(tokens.reasoning) : '') +
    ' · cache ' + fmtTokens(tokens.cache_read) + '/' + fmtTokens(tokens.cache_write) + '</span>'
  );
}

function coverageNote(priced, unpriced) {
  if (!unpriced) return '';
  return (
    '<span class="sub">' + fmtInt(priced) + ' priced · ' + fmtInt(unpriced) +
    ' without price</span>'
  );
}

/* ------------------------------------------------------------------ routing */

function parseRoute() {
  const raw = window.location.hash.replace(/^#\/?/, '');
  const [pathPart, queryPart] = raw.split('?');
  const segments = (pathPart || '').split('/').filter(Boolean);
  const params = new URLSearchParams(queryPart || '');
  return {
    view: segments[0] || 'overview',
    id: segments[1] || null,
    params: params,
  };
}

function currentRange(route) {
  const candidate = route.params.get('range');
  if (candidate) return candidate;
  return state.range || DEFAULT_RANGE;
}

function navigate(view, options) {
  const opts = options || {};
  const params = new URLSearchParams();
  params.set('range', opts.range || state.range || DEFAULT_RANGE);
  Object.entries(opts.params || {}).forEach(([key, value]) => {
    if (value !== undefined && value !== null && value !== '') params.set(key, value);
  });
  const suffix = opts.id ? '/' + encodeURIComponent(opts.id) : '';
  window.location.hash = '#/' + view + suffix + '?' + params.toString();
}

function syncChrome(route, range) {
  document.querySelectorAll('#tabs a').forEach((link) => {
    const view = link.getAttribute('data-view');
    link.classList.toggle('active', view === route.view);
    link.setAttribute('href', '#/' + view + '?range=' + encodeURIComponent(range));
  });
  document.querySelectorAll('.range-btn').forEach((button) => {
    button.classList.toggle('active', button.getAttribute('data-range') === range);
  });
  const match = /^(\d{4}-\d{2}-\d{2})\.\.(\d{4}-\d{2}-\d{2})$/.exec(range);
  const startInput = $('#range-start');
  const endInput = $('#range-end');
  if (match && startInput && endInput) {
    startInput.value = match[1];
    endInput.value = match[2];
  }
  document.title = 'OpenCode Observatory — ' + route.view.replace(/^./, (c) => c.toUpperCase());
}

/* ------------------------------------------------------------------- views */

async function renderOverview(range) {
  const data = await api('/api/overview', { range });
  const totals = data.totals;
  const tokens = totals.tokens;
  const childNote =
    fmtInt(totals.root_sessions) + ' roots · ' + fmtInt(totals.child_sessions) + ' subagent sessions';
  const costSub =
    totals.recorded_cost_unknown_messages
      ? fmtInt(totals.recorded_cost_unknown_messages) + ' messages without cost'
      : fmtInt(totals.recorded_cost_messages) + ' messages with recorded cost';
  const pricingSub = totals.unpriced_messages
    ? fmtInt(totals.priced_messages) + ' priced · ' + fmtInt(totals.unpriced_messages) + ' unpriced'
    : 'API-equivalent estimate';

  const html = [];
  html.push('<div class="section"><div class="grid kpis">');
  html.push(kpi('Sessions', fmtInt(totals.sessions), childNote, { kind: 'accent' }));
  html.push(kpi('Model calls', fmtInt(totals.model_calls), fmtInt(totals.messages) + ' messages total'));
  html.push(kpi('Tokens (input+out+reason)', fmtTokens(tokens.total), tokenSummary(tokens)));
  html.push(kpi('Tool calls', fmtInt(totals.tool_calls), fmtInt(totals.subagent_tool_calls) + ' subagent tool calls'));
  html.push(kpi('Recorded cost', esc(fmtMoney(totals.recorded_cost)), costSub));
  html.push(kpi('Estimated cost (API)', esc(fmtMoney(totals.estimated_cost)), pricingSub, { kind: 'warn' }));
  html.push(kpi('Subagent sessions', fmtInt(totals.child_session_invocations),
    'child sessions with parent_id'));
  html.push(kpi('Wall-clock span', esc(fmtDur(totals.duration_ms)), 'start\u2192last completed \u00b7 includes idle'));
  html.push('</div></div>');

  if (data.accounting) {
    html.push('<div class="section"><div class="card"><h3>Accounting definitions</h3><dl class="key-value">');
    Object.entries(data.accounting).forEach(([k, v]) => {
      html.push('<dt>' + esc(k.replace(/_/g, ' ')) + '</dt><dd>' + esc(v) + '</dd>');
    });
    html.push('</dl></div></div>');
  }
  html.push('<div class="section"><div class="card"><h3>Token categories</h3><dl class="key-value">');
  html.push('<dt>Input (non-cached)</dt><dd>' + fmtTokens(tokens.input) + '</dd>');
  html.push('<dt>Cache read</dt><dd>' + fmtTokens(tokens.cache_read) + '</dd>');
  html.push('<dt>Cache write</dt><dd>' + fmtTokens(tokens.cache_write) + '</dd>');
  html.push('<dt>Output</dt><dd>' + fmtTokens(tokens.output) + '</dd>');
  html.push('<dt>Reasoning</dt><dd>' + fmtTokens(tokens.reasoning) + '</dd>');
  html.push('<dt>Total (input+output+reasoning)</dt><dd>' + fmtTokens(tokens.total) + '</dd>');
  html.push('<dt>Prompt volume (input+cache read+write)</dt><dd>' + fmtTokens(tokens.prompt_total) + '</dd>');
  html.push('</dl><p class="muted">The headline total is non-cache (input+output+reasoning). Cache-read is reported separately and is often the largest volume.</p></div></div>');

  html.push('<div class="section"><div class="section-head"><h2>Activity over time</h2>');
  html.push('<span class="hint">' + esc(data.range.label) + ' · local days</span></div>');
  html.push('<div class="grid two-col">');
  html.push('<div class="card"><h3>Tokens per day</h3>' +
    lineChart(data.series, (item) => item.tokens.total, { label: 'tokens per day' }) + '</div>');
  html.push('<div class="card"><h3>Sessions started per day</h3>' +
    barSeries(data.series, (item) => item.sessions, { label: 'sessions per day' }) + '</div>');
  html.push('</div></div>');

  html.push('<div class="grid two-col">');
  html.push('<div class="card"><h3>Top models</h3>' + topModelsTable(data.top_models) + '</div>');
  html.push('<div class="card"><h3>Top agents</h3>' + topAgentsTable(data.top_agents) + '</div>');
  html.push('</div>');

  html.push('<div class="section" style="margin-top:1rem"><div class="card"><h3>Top projects</h3>' +
    topProjectsTable(data.top_projects) + '</div></div>');

  html.push('<div class="section"><div class="card"><h3>Accounting cross-check</h3>');
  html.push('<dl class="stat-list">');
  html.push('<div><dt>Message tokens (used for totals)</dt><dd>' + fmtTokens(tokens.total) +
    '</dd></div>');
  html.push('<div><dt>Recorded session tokens</dt><dd>' +
    fmtTokens(data.cross_check.recorded_session_tokens.total) + '</dd></div>');
  html.push('<div><dt>Message recorded cost</dt><dd>' + esc(fmtMoney(data.cross_check.message_recorded_cost)) +
    '</dd></div>');
  html.push('<div><dt>Recorded session cost</dt><dd>' +
    esc(fmtMoney(data.cross_check.recorded_session_cost)) + '</dd></div>');
  html.push('</dl>');
  html.push('<p class="muted" style="margin-top:.6rem">' + esc(data.cross_check.note) + '</p>');
  if (data.totals.subagent_evidence_note) {
    html.push('<p class="muted">' + esc(data.totals.subagent_evidence_note) + '</p>');
  }
  html.push('</div></div>');

  if (!totals.messages) {
    html.push(emptyState('No messages in this range', 'Try a wider range or run ingest.'));
  }
  return html.join('');
}

function topModelsTable(models) {
  if (!models || !models.length) return emptyState('No model calls', 'No data for this range.');
  return (
    '<table><thead><tr><th>Model</th><th class="num">Calls</th><th class="num">Tokens</th>' +
    '<th class="num">Recorded</th><th class="num">Estimated</th></tr></thead><tbody>' +
    models
      .map(
        (model) =>
          '<tr><td>' + esc(model.slug) +
          (model.unpriced_messages ? ' ' + badge('unpriced', 'warn') : '') +
          '<span class="sub">' + esc(fmtInt(model.sessions)) + ' sessions</span></td>' +
          '<td class="num">' + fmtInt(model.calls) + '</td>' +
          '<td class="num">' + fmtTokens(model.tokens.total) + '</td>' +
          '<td class="num">' + esc(fmtMoney(model.recorded_cost)) + '</td>' +
          '<td class="num">' + esc(fmtMoney(model.estimated_cost)) + '</td></tr>'
      )
      .join('') +
    '</tbody></table>'
  );
}

function topAgentsTable(agents) {
  if (!agents || !agents.length) return emptyState('No agents', 'No data for this range.');
  return (
    '<table><thead><tr><th>Agent</th><th class="num">Calls</th><th class="num">Sessions</th>' +
    '<th class="num">Tokens</th></tr></thead><tbody>' +
    agents
      .map(
        (agent) =>
          '<tr><td>' + esc(agent.agent) +
          (agent.child_session_invocations ? ' ' + badge(fmtInt(agent.child_session_invocations) + ' child', 'accent') : '') +
          '</td><td class="num">' + fmtInt(agent.model_calls) + '</td>' +
          '<td class="num">' + fmtInt(agent.sessions) + '</td>' +
          '<td class="num">' + fmtTokens(agent.tokens.total) + '</td></tr>'
      )
      .join('') +
    '</tbody></table>'
  );
}

function topProjectsTable(projects) {
  if (!projects || !projects.length) return emptyState('No projects', 'No data for this range.');
  return (
    '<table><thead><tr><th>Project</th><th class="num">Sessions</th><th class="num">Model calls</th>' +
    '<th class="num">Tokens</th><th class="num">Estimated</th></tr></thead><tbody>' +
    projects
      .map(
        (project) =>
          '<tr><td>' + esc(project.name) +
          '<span class="sub">' + esc(project.worktree || project.id) + '</span></td>' +
          '<td class="num">' + fmtInt(project.sessions) + '</td>' +
          '<td class="num">' + fmtInt(project.model_calls) + '</td>' +
          '<td class="num">' + fmtTokens(project.tokens.total) + '</td>' +
          '<td class="num">' + esc(fmtMoney(project.estimated_cost)) + '</td></tr>'
      )
      .join('') +
    '</tbody></table>'
  );
}

async function renderModels(range) {
  const data = await api('/api/models', { range });
  const html = [];
  if (!data.models.length) {
    return emptyState('No model calls in this range', 'Try a wider range or run ingest.');
  }
  html.push('<div class="grid kpis">');
  html.push(kpi('Distinct models', fmtInt(data.model_count), 'provider / model / variant'));
  html.push(kpi('Model calls', fmtInt(data.totals.calls), 'assistant messages'));
  html.push(kpi('Tokens', fmtTokens(data.totals.tokens.total), tokenSummary(data.totals.tokens)));
  html.push(kpi('Estimated cost', esc(fmtMoney(data.totals.estimated_cost)),
    fmtInt(data.totals.priced_messages) + ' priced · ' + fmtInt(data.totals.unpriced_messages) + ' unpriced'));
  html.push('</div>');

  html.push('<div class="section" style="margin-top:1rem"><div class="section-head">');
  html.push('<h2>Model mix</h2><span class="hint">Token share by model</span></div>');
  html.push('<div class="card">');
  html.push(barList(data.models, (item) => item.tokens.total, (item) => item.slug, {
    format: fmtTokens,
    emptyTitle: 'No model usage',
  }));
  html.push('</div></div>');

  if (data.unpriced_models.length) {
    html.push('<div class="notice"><strong>Some models have no configured price.</strong> ' +
      'Estimated cost is reported as unknown for ' +
      esc(data.unpriced_models.map((item) => item.key).join(', ')) +
      '. Add prices in the pricing JSON to enable estimates.</div>');
  }

  html.push('<div class="section"><div class="table-wrap"><table><thead><tr>');
  html.push('<th>Model</th><th class="num">Calls</th><th class="num">Sessions</th>');
  html.push('<th class="num">Input</th><th class="num">Output</th><th class="num">Reasoning</th>');
  html.push('<th class="num">Cache R</th><th class="num">Cache W</th><th class="num">Total</th>');
  html.push('<th class="num">Recorded</th><th class="num">Estimated</th><th class="num">Share</th>');
  html.push('</tr></thead><tbody>');
  data.models.forEach((model) => {
    html.push('<tr>');
    html.push('<td>' + esc(model.slug) + (model.known ? '' : ' ' + badge('unknown', 'warn')) +
      '<span class="sub">' + esc(model.provider || 'unknown provider') + '</span></td>');
    html.push('<td class="num">' + fmtInt(model.calls) + '</td>');
    html.push('<td class="num">' + fmtInt(model.sessions) + '</td>');
    html.push('<td class="num">' + fmtInt(model.tokens.input) + '</td>');
    html.push('<td class="num">' + fmtInt(model.tokens.output) + '</td>');
    html.push('<td class="num">' + fmtInt(model.tokens.reasoning) + '</td>');
    html.push('<td class="num">' + fmtInt(model.tokens.cache_read) + '</td>');
    html.push('<td class="num">' + fmtInt(model.tokens.cache_write) + '</td>');
    html.push('<td class="num">' + fmtInt(model.tokens.total) + '</td>');
    html.push('<td class="num">' + esc(fmtMoney(model.recorded_cost)) + '</td>');
    html.push('<td class="num">' + esc(fmtMoney(model.estimated_cost)) +
      coverageNote(model.priced_messages, model.unpriced_messages) + '</td>');
    html.push('<td class="num">' + esc(fmtPct(model.share_of_tokens)) + '</td>');
    html.push('</tr>');
  });
  html.push('</tbody></table></div>');
  html.push('<p class="muted" style="margin-top:.6rem">Recorded cost is provider-reported per call; unknown costs stay unknown. Estimated cost is an API-equivalent figure and is null (<em>unknown</em>) for unpriced models — they are different quantities.</p>');
  html.push('<p class="muted" style="margin-top:.6rem">' + esc(data.note) + '</p></div>');

  html.push('<div class="section"><div class="grid two-col">');
  html.push('<div class="card"><h3>Calls per day — ' +
    esc(data.series[0] ? data.series[0].slug : 'top model') + '</h3>' +
    barSeries(data.series[0] ? data.series[0].series : [], (item) => item.model_calls,
      { label: 'calls per day', empty: 'No dated model calls' }) + '</div>');
  html.push('<div class="card"><h3>Token share</h3>' +
    barList(data.models.slice(0, 6), (item) => item.tokens.total, (item) => item.slug,
      { format: fmtTokens }) + '</div>');
  html.push('</div></div>');
  return html.join('');
}

async function renderAgents(range) {
  const [data, delegation] = await Promise.all([
    api('/api/agents', { range }),
    api('/api/delegation', { range }).catch(() => null),
  ]);
  const health = data.delegation_health;
  const html = [];

  if (!data.agents.length) {
    return emptyState('No agents in this range', 'Try a wider range or run ingest.');
  }

  html.push('<div class="grid kpis">');
  html.push(kpi('Agents observed', fmtInt(data.agent_count), 'discovered from records'));
  html.push(kpi('Child sessions', fmtInt(health.child_session_invocations), 'sessions with parent_id'));
  html.push(kpi('Subagent tool calls', fmtInt(health.subagent_tool_calls), 'independent evidence channel'));
  html.push(kpi('Root agents', fmtInt(health.root_agents.length), health.root_agents.join(', '), { small: true }));
  html.push('</div>');

  html.push('<div class="section" style="margin-top:1rem"><div class="card">');
  html.push('<h3>Delegation health</h3>');
  html.push('<p class="muted">' + esc(health.note) +
    ' The two channels are never combined into a single invocation count.</p>');
  html.push('<dl class="stat-list" style="margin-top:.6rem">');
  html.push('<div><dt>Delegating agents</dt><dd>' +
    (health.delegating_agents.length ? esc(health.delegating_agents.join(', ')) : 'none observed') +
    '</dd></div>');
  html.push('<div><dt>Configured inventory</dt><dd>' +
    (data.configured_inventory_available
      ? esc(data.configured_agents.join(', '))
      : '<span class="muted">not configured</span>') + '</dd></div>');
  html.push('<div><dt>Configured but unused</dt><dd>' +
    (data.configured_but_unused.length ? esc(data.configured_but_unused.join(', ')) : '—') +
    '</dd></div>');
  html.push('</dl>');
  html.push('<p class="muted" style="margin-top:.5rem">' + esc(data.configured_but_unused_note) + '</p>');
  html.push('</div></div>');

  if (data.unknown_agent_messages || data.unknown_agent_sessions) {
    html.push('<div class="notice">' +
      (data.unknown_agent_sessions
        ? fmtInt(data.unknown_agent_sessions) + ' sessions have no session-level agent recorded. '
        : '') +
      (data.unknown_agent_messages
        ? fmtInt(data.unknown_agent_messages) + ' message rows have no agent recorded; '
        : '') +
      'they are counted for tokens but not attributed to an agent.</div>');
  }

  if (data.empty_agent_sessions !== undefined && (data.empty_agent_sessions || data.empty_agent_roots)) {
    html.push('<div class="notice">' + fmtInt(data.empty_agent_sessions) + ' sessions have no session-level agent (legacy/default), including ' +
      fmtInt(data.empty_agent_roots) + ' roots. They are shown under "unknown" and are NOT counted as any configured agent\'s roots. Message-level agents are reported separately.</div>');
  }

  html.push('<div class="section"><div class="table-wrap"><table><thead><tr>');
  html.push('<th>Agent</th><th class="num">Sessions</th><th class="num">Child sessions</th>');
  html.push('<th class="num">Subagent calls</th><th class="num">Model calls</th><th class="num">Tokens</th><th>Models</th>');
  html.push('<th>Tools</th><th class="num">Completion span</th><th class="num">Last seen</th>');
  html.push('</tr></thead><tbody>');
  data.agents.forEach((agent) => {
    html.push('<tr>');
    html.push('<td>' + esc(agent.agent) + '</td>');
    html.push('<td class="num">' + fmtInt(agent.sessions) +
      '<span class="sub">' + fmtInt(agent.root_sessions) + ' root</span></td>');
    html.push('<td class="num">' + fmtInt(agent.child_session_invocations) + '</td>');
    html.push('<td class="num">' + fmtInt(agent.subagent_tool_calls) + '</td>');
    html.push('<td class="num">' + fmtInt(agent.model_calls) + '</td>');
    html.push('<td class="num">' + fmtTokens(agent.tokens.total) +
      '<span class="sub">est ' + esc(fmtMoney(agent.estimated_cost)) + '</span></td>');
    html.push('<td><div class="tag-list">' +
      (agent.models.length
        ? agent.models.map((model) => badge(model.slug + ' ×' + model.calls, 'accent')).join(' ')
        : '<span class="muted">none</span>') +
      '</div></td>');
    html.push('<td><div class="tag-list">' +
      (agent.tool_calls.length
        ? agent.tool_calls.slice(0, 8).map((tool) => badge(tool.name + ' ×' + tool.count)).join(' ')
        : '<span class="muted">none</span>') +
      '</div></td>');
    html.push('<td class="num">' + esc(fmtDur(agent.duration_ms)) + '</td>');
    html.push('<td class="num">' + esc(fmtDate(agent.last_seen)) + '</td>');
    html.push('</tr>');
  });
  html.push('</tbody></table></div>');
  html.push('<p class="muted" style="margin-top:.6rem">Agent identity comes from session and message records; ' +
    'no role is inferred beyond what the records show.</p></div>');

  if (delegation && delegation.nodes.length) {
    const stats = delegation.stats;
    html.push('<div class="section"><div class="section-head"><h2>Delegation graph</h2>' +
      '<span class="hint">' + fmtInt(stats.nodes) + ' nodes · ' + fmtInt(stats.edges || delegation.edges.length) +
      ' edges · max depth ' + fmtInt(stats.max_depth) + '</span></div>');
    html.push('<div class="grid two-col">');
    const histogram = Object.keys(stats.depth_histogram).sort(function (a, b) { return Number(a) - Number(b); })
      .map(function (depth) { return { depth: depth, count: stats.depth_histogram[depth] }; });
    html.push('<div class="card"><h3>Nodes by depth</h3>' +
      barList(histogram, function (item) { return item.count; }, function (item) {
        return item.depth === '0' ? 'depth 0 (root)' : 'depth ' + item.depth;
      }, { format: fmtInt, emptyTitle: 'No delegation nodes' }) + '</div>');
    const parents = delegation.nodes.filter(function (node) { return node.child_count > 0; })
      .sort(function (a, b) { return b.child_count - a.child_count; }).slice(0, 6);
    html.push('<div class="card"><h3>Parents by fan-out</h3>' +
      barList(parents, function (item) { return item.child_count; }, function (item) {
        return (item.title || item.short_id) + ' · ' + item.agent;
      }, { format: fmtInt, emptyTitle: 'No parent sessions', emptyDetail: 'No subagent delegation in this range.' }) + '</div>');
    html.push('</div>');
    const edges = delegation.edges.slice().sort(function (a, b) {
      return b.child_tokens_total - a.child_tokens_total;
    }).slice(0, 8);
    if (edges.length) {
      const titles = {};
      delegation.nodes.forEach(function (node) { titles[node.id] = node; });
      html.push('<div class="card"><h3>Largest delegation edges</h3><div class="table-wrap"><table>' +
        '<thead><tr><th>Parent</th><th>Child</th><th>Agent</th><th>Model</th>' +
        '<th class="num">Tokens</th><th class="num">Calls</th></tr></thead><tbody>');
      edges.forEach(function (edge) {
        const parent = titles[edge.parent] || { id: edge.parent, title: edge.parent, agent: '' };
        const child = titles[edge.child] || { id: edge.child, title: edge.child, agent: edge.child_agent };
        const link = '#/sessions/' + encodeURIComponent(edge.child) + '?range=' + encodeURIComponent(range);
        html.push('<tr><td>' + esc(parent.title || parent.short_id || parent.id) +
          '<span class="sub">' + esc(parent.agent) + '</span></td>' +
          '<td><a href="' + esc(link) + '">' + esc(child.title || child.short_id || child.id) + '</a>' +
          '<span class="sub">' + esc(child.agent) + '</span></td>' +
          '<td>' + esc(edge.child_agent) + '</td>' +
          '<td>' + esc(modelName(edge.child_model)) + '</td>' +
          '<td class="num">' + fmtTokens(edge.child_tokens_total) + '</td>' +
          '<td class="num">' + fmtInt(edge.child_model_calls) + '</td></tr>');
      });
      html.push('</tbody></table></div></div>');
    }
    html.push('<p class="muted">' + esc(delegation.note) + '</p></div>');
  }
  return html.join('');
}

async function renderSessions(range, route) {
  const params = route.params;
  const filters = {
    q: params.get('q') || '',
    project: params.get('project') || '',
    agent: params.get('agent') || '',
    model: params.get('model') || '',
    sort: params.get('sort') || 'recent',
    offset: Number(params.get('offset') || 0),
  };
  const limit = 25;
  const query = { range, limit, offset: filters.offset, sort: filters.sort };
  if (filters.q) query.q = filters.q;
  if (filters.project) query.project = filters.project;
  if (filters.agent) query.agent = filters.agent;
  if (filters.model) query.model = filters.model;

  const [data, projects, agents] = await Promise.all([
    api('/api/sessions', query),
    api('/api/projects', { range }).catch(() => ({ projects: [] })),
    api('/api/agents', { range }).catch(() => ({ agents: [] })),
  ]);

  const titlesEnabled = data.titles_enabled === true;
  const html = [];
  html.push('<div class="section"><div class="section-head"><h2>Sessions</h2>');
  html.push('<span class="hint">' + fmtInt(data.total) + ' matching · showing ' +
    fmtInt(data.sessions.length) + '</span></div>');
  if (!titlesEnabled) {
    html.push('<div class="notice">Session titles are not displayed or searchable: title storage is ' +
      'disabled by default (opt-in via the <code>store_titles</code> setting).</div>');
  }

  html.push('<form class="filters" id="session-filters">');
  html.push('<div class="field"><label for="filter-q">Search</label>' +
    '<input type="search" id="filter-q" name="q" placeholder="' +
    (titlesEnabled ? 'title, id, agent, model' : 'id, agent, model, project') + '" value="' +
    esc(filters.q) + '"></div>');
  html.push('<div class="field"><label for="filter-project">Project</label><select id="filter-project" name="project">');
  html.push('<option value="">All projects</option>');
  projects.projects.forEach((project) => {
    const value = project.id;
    html.push('<option value="' + esc(value) + '"' +
      (filters.project === value ? ' selected' : '') + '>' + esc(project.name) + '</option>');
  });
  html.push('</select></div>');
  html.push('<div class="field"><label for="filter-agent">Agent</label><select id="filter-agent" name="agent">');
  html.push('<option value="">All agents</option>');
  agents.agents.forEach((agent) => {
    html.push('<option value="' + esc(agent.agent) + '"' +
      (filters.agent === agent.agent ? ' selected' : '') + '>' + esc(agent.agent) + '</option>');
  });
  html.push('</select></div>');
  html.push('<div class="field"><label for="filter-model">Model contains</label>' +
    '<input type="text" id="filter-model" name="model" placeholder="e.g. claude" value="' +
    esc(filters.model) + '"></div>');
  html.push('<div class="field"><label for="filter-sort">Sort</label><select id="filter-sort" name="sort">');
  const sortOptions = [['recent', 'Most recent'], ['tokens', 'Most tokens'], ['messages', 'Most messages'],
    ['duration', 'Longest span'], ['cost', 'Highest cost']];
  if (titlesEnabled) sortOptions.push(['title', 'Title']);
  sortOptions.forEach(([value, label]) => {
    html.push('<option value="' + value + '"' + (filters.sort === value ? ' selected' : '') + '>' +
      label + '</option>');
  });
  html.push('</select></div>');
  html.push('<button class="btn" type="submit">Apply</button>');
  html.push('<button class="btn secondary" type="button" id="filter-reset">Reset</button>');
  html.push('</form>');

  if (!data.sessions.length) {
    html.push(emptyState('No sessions match', 'Adjust the filters or widen the range.'));
  } else {
    html.push('<div class="table-wrap"><table><thead><tr>');
    html.push('<th>Session</th><th>Agent</th><th>Model</th><th class="num">Msgs</th>');
    html.push('<th class="num">Tokens</th><th class="num">Recorded</th><th class="num">Estimated</th>');
    html.push('<th class="num">Span</th><th class="num">Started</th>');
    html.push('</tr></thead><tbody>');
    data.sessions.forEach((session) => {
      const href = '#/sessions/' + encodeURIComponent(session.id) + '?range=' + encodeURIComponent(range);
      html.push('<tr class="clickable" data-href="' + esc(href) + '">');
      html.push('<td class="title"><strong>' +
        esc(session.title || (titlesEnabled ? '(untitled session)' : 'Session ' + session.id)) +
        '</strong>' +
        (session.is_child ? ' ' + badge('subagent d' + session.depth, 'accent') : '') +
        '<span class="sub">' + esc(session.project_name) + ' · ' + esc(session.id) + '</span></td>');
      html.push('<td>' + esc(session.agent) + '</td>');
      html.push('<td>' + esc(modelName(session.model)) + '</td>');
      html.push('<td class="num">' + fmtInt(session.message_count) + '</td>');
      html.push('<td class="num">' + fmtTokens(session.tokens.total) +
        '<span class="sub">in ' + fmtTokens(session.tokens.input) + ' · out ' + fmtTokens(session.tokens.output) + '</span></td>');
      html.push('<td class="num">' + esc(fmtMoney(session.recorded_cost)) + '</td>');
      html.push('<td class="num">' + esc(fmtMoney(session.estimated_cost)) + '</td>');
      html.push('<td class="num">' + esc(fmtDur(session.duration_ms)) + '</td>');
      html.push('<td class="num">' + esc(fmtDateTime(session.created)) + '</td>');
      html.push('</tr>');
    });
    html.push('</tbody></table></div>');

    const previous = Math.max(0, filters.offset - limit);
    const next = filters.offset + limit;
    html.push('<div class="pager">');
    html.push('<span>offset ' + fmtInt(filters.offset) + '</span>');
    if (filters.offset > 0) {
      html.push('<button class="btn secondary small" data-offset="' + previous + '">Previous</button>');
    }
    if (data.has_more) {
      html.push('<button class="btn secondary small" data-offset="' + next + '">Next</button>');
    }
    html.push('</div>');
  }
  html.push('</div>');
  return html.join('');
}

async function renderSessionDetail(range, sessionId) {
  const data = await api('/api/sessions/' + encodeURIComponent(sessionId), { range });
  const session = data.session;
  const totals = data.totals;
  const html = [];

  const titlesEnabled = data.titles_enabled === true;
  html.push('<div class="breadcrumbs"><a href="#/sessions?range=' + encodeURIComponent(range) +
    '">Sessions</a><span>/</span><span>' + esc(session.id) + '</span></div>');
  if (!titlesEnabled) {
    html.push('<div class="notice">Title storage is disabled by default; this session title is not shown.</div>');
  }

  if (session.parent_id) {
    html.push('<div class="notice">This is a subagent (child) session. Its tokens are counted here, ' +
      'not in the parent session.</div>');
  }

  html.push('<div class="card"><div class="split-head"><div>');
  html.push('<h2 class="detail-title">' +
    esc(session.title || (titlesEnabled ? '(untitled session)' : 'Session ' + session.id)) +
    '</h2>');
  html.push('<div class="detail-id">' + esc(session.id) + '</div>');
  html.push('<div style="margin-top:.5rem" class="tag-list">' +
    badge(session.agent, 'accent') +
    badge(modelName(session.model)) +
    badge(session.project_name) +
    (session.is_child ? badge('subagent · depth ' + session.depth, 'good') : badge('root session')) +
    '</div>');
  html.push('</div><div class="right"><div class="muted">Started ' +
    esc(fmtDateTime(session.created)) + '</div><div class="muted">Updated ' +
    esc(fmtDateTime(session.updated)) + '</div></div></div></div>');

  html.push('<div class="section" style="margin-top:1rem"><div class="grid kpis">');
  html.push(kpi('Messages', fmtInt(totals.messages), 'message rows in range'));
  html.push(kpi('Model calls', fmtInt(totals.model_calls), 'assistant rows'));
  html.push(kpi('Tokens', fmtTokens(totals.tokens.total), tokenSummary(totals.tokens)));
  html.push(kpi('Tool calls', fmtInt(totals.tool_calls), fmtInt(totals.subagent_tool_calls) + ' subagent tool calls'));
  html.push(kpi('Wall-clock span', esc(fmtDur(totals.duration_ms)), 'includes idle; not compute time'));
  html.push(kpi('Recorded cost', esc(fmtMoney(totals.recorded_cost)),
    fmtInt(totals.recorded_cost_unknown_messages) + ' messages without cost'));
  html.push(kpi('Estimated cost', esc(fmtMoney(totals.estimated_cost)),
    fmtInt(totals.unpriced_messages) + ' unpriced messages'));
  html.push('</div></div>');

  if (data.ancestors.length) {
    html.push('<div class="card"><h3>Hierarchy</h3><p class="muted">Ancestors:</p><div class="tag-list">');
    data.ancestors.forEach((ancestor) => {
      html.push('<a class="badge accent" href="#/sessions/' + encodeURIComponent(ancestor.id) +
        '?range=' + encodeURIComponent(range) + '">' +
        esc(ancestor.title || ancestor.id) + ' · ' + esc(ancestor.agent) + '</a>');
    });
    html.push('</div></div>');
  }

  html.push('<div class="section" style="margin-top:1rem"><div class="section-head"><h2>Timeline</h2>');
  html.push('<span class="hint">' + fmtInt(data.timeline.length) + ' messages in range</span></div>');
  if (!data.timeline.length) {
    html.push(emptyState('No messages in this range', 'Widen the range to see the full session.'));
  } else {
    html.push('<div class="table-wrap"><table><thead><tr>');
    html.push('<th class="num">#</th><th>Time</th><th>Role</th><th>Agent</th><th>Model</th>');
    html.push('<th>Transitions</th><th class="num">Tokens</th><th class="num">Cost</th>');
    html.push('<th>Tools</th><th class="num">Duration</th></tr></thead><tbody>');
    data.timeline.forEach((message) => {
      html.push('<tr>');
      html.push('<td class="num">' + fmtInt(message.index) + '</td>');
      html.push('<td class="nowrap">' + esc(fmtDateTime(message.created)) + '</td>');
      html.push('<td>' + esc(message.role) + '</td>');
      html.push('<td>' + esc(message.agent) + '</td>');
      html.push('<td>' + esc(modelName(message.model)) + '</td>');
      const transitions = [];
      if (message.agent_changed) transitions.push(badge('agent switch', 'warn'));
      if (message.model_changed) transitions.push(badge('model switch', 'warn'));
      if (message.variant_changed && !message.model_changed) transitions.push(badge('variant change'));
      html.push('<td>' + (transitions.length ? transitions.join(' ') : '<span class="muted">—</span>') + '</td>');
      html.push('<td class="num">' + fmtTokens(message.tokens.total) +
        '<span class="sub">in ' + fmtTokens(message.tokens.input) + ' · out ' + fmtTokens(message.tokens.output) +
        (message.tokens.reasoning ? ' · r ' + fmtTokens(message.tokens.reasoning) : '') + '</span></td>');
      html.push('<td class="num">' +
        esc(message.role !== 'assistant' ? '—' : (message.cost_known ? fmtMoney(message.cost_recorded) : 'unknown')) +
        '</td>');
      html.push('<td>' + (message.tools.length
        ? message.tools.map((tool) => '<span class="timeline-tool">' + esc(tool.name) + '</span>').join('')
        : '<span class="muted">—</span>') + '</td>');
      html.push('<td class="num">' + esc(fmtDur(message.duration_ms)) + '</td>');
      html.push('</tr>');
    });
    html.push('</tbody></table></div>');
  }
  html.push('</div>');

  html.push('<div class="grid two-col">');
  html.push('<div class="card"><h3>Tool summary</h3>' +
    (data.tool_summary.length
      ? '<div class="bar-list">' + data.tool_summary.map((tool) =>
          '<div class="bar-row"><span class="bar-label">' + esc(tool.name) +
          '</span><span class="bar-track"><span class="bar-fill" style="width:' +
          Math.max(1, (tool.count / data.tool_summary[0].count) * 100).toFixed(1) +
          '%"></span></span><span class="num">' + fmtInt(tool.count) + '</span></div>').join('') + '</div>'
      : '<p class="muted">No tool calls.</p>') + '</div>');
  html.push('<div class="card"><h3>Model / agent history</h3>' +
    (data.model_history.length
      ? '<div class="table-wrap"><table><thead><tr><th>Time</th><th>Agent</th><th>Model</th></tr></thead><tbody>' +
        data.model_history.map((entry) =>
          '<tr><td class="nowrap">' + esc(fmtDateTime(entry.at)) + '</td><td>' + esc(entry.agent) +
          '</td><td>' + esc(modelName(entry.model)) + '</td></tr>').join('') +
        '</tbody></table></div>'
      : '<p class="muted">No model calls.</p>') + '</div>');
  html.push('</div>');

  if (data.counting) {
    html.push('<p class="muted" style="margin-top:.5rem">' + esc(data.counting.note) + '</p>');
  }

  if (data.children.length) {
    html.push('<div class="section" style="margin-top:1rem"><div class="section-head">');
    html.push('<h2>Child sessions</h2><span class="hint">tokens are not included in this session</span></div>');
    html.push('<div class="table-wrap"><table><thead><tr><th>Session</th><th>Agent</th><th>Model</th>');
    html.push('<th class="num">Depth</th><th class="num">Msgs</th><th class="num">Tokens</th>');
    html.push('<th class="num">Estimated</th></tr></thead><tbody>');
    data.children.forEach((child) => {
      html.push('<tr class="clickable" data-href="#/sessions/' + encodeURIComponent(child.id) +
        '?range=' + encodeURIComponent(range) + '">');
      html.push('<td class="title">' + esc(child.title || '(untitled)') +
        '<span class="sub">' + esc(child.id) + '</span></td>');
      html.push('<td>' + esc(child.agent) + '</td>');
      html.push('<td>' + esc(modelName(child.model)) + '</td>');
      html.push('<td class="num">' + fmtInt(child.relative_depth) + '</td>');
      html.push('<td class="num">' + fmtInt(child.message_count) + '</td>');
      html.push('<td class="num">' + fmtTokens(child.tokens.total) + '</td>');
      html.push('<td class="num">' + esc(fmtMoney(child.estimated_cost)) + '</td>');
      html.push('</tr>');
    });
    html.push('</tbody></table></div></div>');
  }

  html.push('<div class="card"><h3>Recorded session aggregate (cross-check only)</h3>');
  html.push('<p class="muted">' + esc(data.recorded_session.note) + '</p>');
  html.push('<dl class="stat-list" style="margin-top:.6rem">');
  html.push('<div><dt>Recorded cost</dt><dd>' + esc(fmtMoney(data.recorded_session.cost)) + '</dd></div>');
  html.push('<div><dt>Recorded tokens</dt><dd>' +
    fmtTokens(data.recorded_session.tokens.total) + '</dd></div>');
  html.push('<div><dt>Message tokens (accounting)</dt><dd>' + fmtTokens(totals.tokens.total) + '</dd></div>');
  html.push('<div><dt>Files changed</dt><dd>' + fmtInt(data.recorded_session.summary_files) + '</dd></div>');
  html.push('</dl></div>');

  html.push('<p class="muted" style="margin-top:1rem">' + data.notes.map(esc).join(' '));
  html.push(' <a href="#/sessions?range=' + encodeURIComponent(range) + '">Back to sessions</a></p>');
  return html.join('');
}

async function renderProjects(range) {
  const data = await api('/api/projects', { range });
  if (!data.projects.length) {
    return emptyState('No projects in this range', 'Try a wider range or run ingest.');
  }
  const html = [];
  html.push('<div class="grid kpis">');
  html.push(kpi('Projects', fmtInt(data.project_count), 'with recorded activity'));
  html.push(kpi('Sessions', fmtInt(data.projects.reduce((sum, item) => sum + item.sessions, 0)),
    'in selected range'));
  html.push(kpi('Tokens', fmtTokens(data.projects.reduce((sum, item) => sum + item.tokens.total, 0)),
    'all projects'));
  html.push('</div>');

  html.push('<div class="section" style="margin-top:1rem"><div class="table-wrap"><table><thead><tr>');
  html.push('<th>Project</th><th class="num">Sessions</th><th class="num">Child sessions</th>');
  html.push('<th class="num">Model calls</th><th class="num">Tokens</th><th class="num">Estimated</th>');
  html.push('<th>Models</th><th>Agents</th><th class="num">Last activity</th>');
  html.push('</tr></thead><tbody>');
  data.projects.forEach((project) => {
    html.push('<tr>');
    html.push('<td><strong>' + esc(project.name) + '</strong><span class="sub">' +
      esc(project.worktree || project.id) + '</span></td>');
    html.push('<td class="num">' + fmtInt(project.sessions) +
      '<span class="sub">' + fmtInt(project.root_sessions) + ' root</span></td>');
    html.push('<td class="num">' + fmtInt(project.child_sessions) + '</td>');
    html.push('<td class="num">' + fmtInt(project.model_calls) + '</td>');
    html.push('<td class="num">' + fmtTokens(project.tokens.total) +
      '<span class="sub">in ' + fmtTokens(project.tokens.input) + ' · out ' + fmtTokens(project.tokens.output) + '</span></td>');
    html.push('<td class="num">' + esc(fmtMoney(project.estimated_cost)) + '</td>');
    html.push('<td><div class="tag-list">' +
      (project.models.length
        ? project.models.slice(0, 4).map((model) => badge(model.slug + ' ×' + model.calls)).join(' ')
        : '<span class="muted">none</span>') + '</div></td>');
    html.push('<td><div class="tag-list">' +
      (project.agents.length
        ? project.agents.map((agent) => badge(agent)).join(' ')
        : '<span class="muted">none</span>') + '</div></td>');
    html.push('<td class="num">' + esc(fmtDateTime(project.last_activity)) + '</td>');
    html.push('</tr>');
  });
  html.push('</tbody></table></div></div>');

  html.push('<div class="card"><h3>Token share by project</h3>' +
    barList(data.projects, (item) => item.tokens.total, (item) => item.name, { format: fmtTokens }) +
    '</div>');
  return html.join('');
}

function googleTopTable(items, key) {
  if (!items || !items.length) return '<p class="muted">None in range.</p>';
  const rows = items
    .slice(0, 5)
    .map((item) => {
      const label = item[key] || item.slug || item.key || 'unknown';
      return (
        '<tr><td>' + esc(label) + '</td>' +
        '<td class="num">' + esc(fmtMoney(item.spend_usd)) + '</td>' +
        '<td class="num">' + fmtInt(item.messages) + '</td>' +
        '<td class="num">' + fmtInt(item.unknown_messages) + '</td></tr>'
      );
    })
    .join('');
  return (
    '<div class="table-wrap"><table><thead><tr><th>' +
    esc(key === 'agent' ? 'Agent' : 'Model') +
    '</th><th class="num">Spend</th><th class="num">Messages</th>' +
    '<th class="num">Unknown</th></tr></thead><tbody>' + rows +
    '</tbody></table></div>'
  );
}

function googleExpenditureCard(data) {
  const heading =
    '<div class="section" style="margin-top:1rem"><div class="card"><h3>Google expenditure</h3>';
  if (!data || !data.messages) {
    const detail =
      data && data.ledger_note
        ? data.ledger_note
        : 'No Google message rows are present in this range.';
    return (
      heading +
      emptyState(
        'No Google messages in this range',
        'Spend is derived from message rows; no zeros are invented.'
      ) +
      '<p class="muted">' + esc(detail) + '</p></div></div>'
    );
  }

  const quality = data.cost_quality || 'unknown';
  const qualityKind = quality === 'reported' || quality === 'estimated' ? 'good' : 'warn';
  const remaining = data.remaining_usd;
  const remainingSub =
    remaining === null || remaining === undefined
      ? 'unknown: no known spend'
      : remaining < 0
        ? 'raw ' + fmtMoney(remaining) + '; display floored at $0'
        : 'allowance minus spend (raw)';
  const source = data.spend_source || {};
  const sessions = data.sessions || {};
  const projection = data.projection || {};
  const projParts = [];
  if (projection.daily_average_usd !== null && projection.daily_average_usd !== undefined) {
    projParts.push('daily ' + fmtMoney(projection.daily_average_usd));
  }
  if (projection.weekly_usd !== null && projection.weekly_usd !== undefined) {
    projParts.push('weekly ' + fmtMoney(projection.weekly_usd));
  }
  if (projection.month_end_usd !== null && projection.month_end_usd !== undefined) {
    projParts.push('month-end ' + fmtMoney(projection.month_end_usd));
  }
  const projText = projParts.length ? projParts.join(' · ') : 'not available';

  const html = [heading];
  html.push('<div class="grid kpis">');
  html.push(
    kpi('Spent (known)', esc(fmtMoney(data.spent_usd)),
      fmtInt(source.reported) + ' reported · ' + fmtInt(source.estimated) + ' estimated')
  );
  html.push(kpi('Remaining', esc(fmtMoney(data.remaining_display_usd)), remainingSub));
  html.push(kpi('Allowance', esc(fmtMoney(data.allowance_usd)),
    'source: ' + esc(data.allowance_source || 'configured')));
  html.push(kpi('Cost quality', badge(quality, qualityKind),
    data.cost_quality_definition || ''));
  html.push('</div>');

  html.push('<div class="grid two-col">');
  html.push('<div><dl class="key-value">');
  html.push('<dt>Median session spend</dt><dd>' + esc(fmtMoney(sessions.median_spend_usd)) + '</dd>');
  html.push('<dt>P90 session spend</dt><dd>' + esc(fmtMoney(sessions.p90_spend_usd)) + '</dd>');
  html.push('<dt>Sessions</dt><dd>' + fmtInt(sessions.count) + ' (' +
    fmtInt(sessions.unknown_only) + ' unknown-only)</dd>');
  html.push('<dt>Unknown messages</dt><dd>' + fmtInt(data.unknown_messages) + '</dd>');
  html.push('<dt>Unknown tokens</dt><dd>' + fmtTokens(data.unknown_tokens) + '</dd>');
  html.push('<dt>' + esc(projection.label || 'projection (estimated)') + '</dt><dd>' + esc(projText) + '</dd>');
  html.push('</dl><p class="muted">' + esc(projection.basis || '') + '</p></div>');
  html.push('<div><h4>Top agents</h4>' + googleTopTable(data.by_agent, 'agent'));
  html.push('<h4>Top models</h4>' + googleTopTable(data.by_model, 'slug') + '</div>');
  html.push('</div>');

  html.push('<p class="muted">' + esc(data.ledger_note || '') + '</p>');
  html.push('</div></div>');
  return html.join('');
}

async function renderUsage(range) {
  const [data, google] = await Promise.all([
    api('/api/usage', { range }),
    api('/api/google', { range }).catch(() => null),
  ]);
  const html = [];

  html.push('<div class="grid kpis">');
  html.push(kpi('Tokens per session (median)',
    fmtTokens(data.tokens_per_session.median),
    'mean ' + fmtTokens(data.tokens_per_session.mean) + ' · p90 ' + fmtTokens(data.tokens_per_session.p90)));
  html.push(kpi('Input / output ratio', esc(fmtRatio(data.input_output_ratio)),
    'input tokens ÷ output tokens'));
  html.push(kpi('Cache hit rate', esc(fmtPct(data.cache.hit_rate)),
    'cache read ' + fmtTokens(data.cache.cache_read) + ' · write ' + fmtTokens(data.cache.cache_write)));
  html.push(kpi('Model switches', fmtInt(data.model_switching.total_switches),
    fmtInt(data.model_switching.sessions_with_switch) + ' sessions switched models'));
  html.push(kpi('Recorded cost', esc(fmtMoney(data.cost.recorded_cost)),
    fmtInt(data.cost.recorded_cost_unknown_messages) + ' messages without cost'));
  html.push(kpi('Estimated cost (API)', esc(fmtMoney(data.cost.estimated_cost)),
    fmtInt(data.cost.unpriced_messages) + ' unpriced messages', { kind: 'warn' }));
  html.push('</div>');

  html.push(googleExpenditureCard(google));

  html.push('<div class="section" style="margin-top:1rem"><div class="grid two-col">');
  html.push('<div class="card"><h3>Tokens per session distribution</h3>' +
    barList(data.distributions.session_tokens, (item) => item.count, (item) => item.bucket,
      { emptyTitle: 'No sessions' }) + '</div>');
  html.push('<div class="card"><h3>Tokens per message distribution</h3>' +
    barList(data.distributions.message_tokens, (item) => item.count, (item) => item.bucket,
      { emptyTitle: 'No messages' }) + '</div>');
  html.push('</div></div>');

  html.push('<div class="section"><div class="grid two-col">');
  html.push('<div class="card"><h3>Cache accounting</h3><dl class="key-value">');
  html.push('<dt>Prompt tokens</dt><dd>' + fmtInt(data.cache.prompt_tokens) + '</dd>');
  html.push('<dt>Input (non-cached)</dt><dd>' + fmtInt(data.cache.input) + '</dd>');
  html.push('<dt>Cache read</dt><dd>' + fmtInt(data.cache.cache_read) + '</dd>');
  html.push('<dt>Cache write</dt><dd>' + fmtInt(data.cache.cache_write) + '</dd>');
  html.push('<dt>Hit rate</dt><dd>' + esc(fmtPct(data.cache.hit_rate)) +
    ' <span class="muted">(cache_read ÷ (input + cache_read))</span></dd>');
  html.push('</dl><p class="muted">Cache tokens are reported separately and never folded into input or output.</p></div>');
  html.push('<div class="card"><h3>Model switching</h3><dl class="key-value">');
  html.push('<dt>Total switches</dt><dd>' + fmtInt(data.model_switching.total_switches) + '</dd>');
  html.push('<dt>Variant-only changes</dt><dd>' + fmtInt(data.model_switching.variant_switches) + '</dd>');
  html.push('<dt>Sessions with a switch</dt><dd>' + fmtInt(data.model_switching.sessions_with_switch) + '</dd>');
  html.push('<dt>Sessions with 2+ calls</dt><dd>' + fmtInt(data.model_switching.sessions_with_multiple_calls) + '</dd>');
  html.push('<dt>Switches per session</dt><dd>' + esc(fmtRatio(data.model_switching.switches_per_session)) + '</dd>');
  html.push('<dt>Switch rate</dt><dd>' + esc(fmtPct(data.model_switching.switch_rate)) + '</dd>');
  html.push('</dl><p class="muted">' + esc(data.model_switching.definition) + '</p></div>');
  html.push('</div></div>');

  html.push('<div class="section"><div class="grid two-col">');
  html.push('<div class="card"><h3>Heavy sessions</h3>');
  if (!data.heavy_sessions.length) {
    html.push('<p class="muted">No sessions in this range.</p>');
  } else {
    html.push('<div class="table-wrap"><table><thead><tr><th>Session</th><th>Agent</th>');
    html.push('<th class="num">Tokens</th><th class="num">Calls</th><th class="num">Estimated</th></tr></thead><tbody>');
    data.heavy_sessions.forEach((session) => {
      html.push('<tr class="clickable" data-href="#/sessions/' + encodeURIComponent(session.id) +
        '?range=' + encodeURIComponent(range) + '">');
      html.push('<td class="title">' + esc(session.title || session.id) +
        '<span class="sub">' + esc(session.id) + '</span></td>');
      html.push('<td>' + esc(session.agent) + '</td>');
      html.push('<td class="num">' + fmtTokens(session.tokens_total) + '</td>');
      html.push('<td class="num">' + fmtInt(session.model_calls) + '</td>');
      html.push('<td class="num">' + esc(fmtMoney(session.estimated_cost)) + '</td>');
      html.push('</tr>');
    });
    html.push('</tbody></table></div>');
  }
  html.push('</div>');

  html.push('<div class="card"><h3>Tool usage</h3>');
  if (!data.tool_usage.length) {
    html.push('<p class="muted">No tool calls in this range.</p>');
  } else {
    html.push('<div class="table-wrap"><table><thead><tr><th>Tool</th>');
    html.push('<th class="num">Calls</th><th class="num">Sessions</th></tr></thead><tbody>');
    data.tool_usage.forEach((tool) => {
      html.push('<tr><td>' + esc(tool.name) + '</td><td class="num">' + fmtInt(tool.count) +
        '</td><td class="num">' + fmtInt(tool.sessions) + '</td></tr>');
    });
    html.push('</tbody></table></div>');
  }
  html.push('</div></div></div>');

  html.push('<div class="card"><h3>Cost notes</h3><ul class="rules">');
  html.push('<li>Recorded cost is provider-reported per message; unknown costs stay unknown.</li>');
  html.push('<li>Estimated cost is API-equivalent and depends on the configured price table; ' +
    'it is never money paid.</li>');
  html.push('<li>Tokens per session are summed over message rows in this range; ' +
    'subagent sessions are separate sessions.</li>');
  html.push('</ul><p class="muted">' + data.notes.map(esc).join(' ') + '</p></div>');
  return html.join('');
}

async function renderSettings(range) {
  const [meta, config, pricing] = await Promise.all([
    api('/api/meta'),
    api('/api/config'),
    api('/api/pricing', { range }),
  ]);
  const html = [];
  html.push('<div class="grid kpis">');
  html.push(kpi('Sessions indexed', fmtInt(meta.counts.sessions), meta.schema_version + ' schema'));
  html.push(kpi('Messages indexed', fmtInt(meta.counts.messages),
    fmtInt(meta.counts.tool_calls) + ' tool calls'));
  html.push(kpi('Last ingest', esc(fmtAge(meta.freshness.age_seconds)),
    meta.freshness.last_ingest_status || 'unknown'));
  html.push(kpi('Pricing coverage', esc(fmtPct(pricing.coverage.priced_share)),
    fmtInt(pricing.coverage.priced_messages) + ' priced · ' +
    fmtInt(pricing.coverage.unpriced_messages) + ' unpriced'));
  html.push('</div>');

  html.push('<div class="section" style="margin-top:1rem"><div class="grid two-col">');
  html.push('<div class="card"><h3>Data sources</h3><dl class="key-value">');
  html.push('<dt>Source database</dt><dd><code>' + esc(meta.source_path) + '</code></dd>');
  html.push('<dt>Source exists</dt><dd>' + (meta.source.exists ? 'yes' : 'no') + '</dd>');
  html.push('<dt>Schema</dt><dd>' + esc(meta.schema_version) + '</dd>');
  html.push('<dt>Index store</dt><dd><code>' + esc(meta.store_path) + '</code></dd>');
  html.push('<dt>Last ingest</dt><dd>' + esc(fmtDateTime(meta.freshness.last_ingest_at)) +
    ' (' + esc(meta.freshness.last_ingest_status || 'n/a') + ')</dd>');
  html.push('<dt>Fingerprint</dt><dd><code>' +
    esc((meta.fingerprint.digest || '').slice(0, 24)) + '…</code></dd>');
  html.push('<dt>Pricing file</dt><dd>' + esc(config.pricing.path || 'not configured') + '</dd>');
  html.push('</dl></div>');

  html.push('<div class="card"><h3>Privacy &amp; scope</h3><dl class="key-value">');
  html.push('<dt>Source access</dt><dd>read-only (<code>mode=ro</code>)</dd>');
  html.push('<dt>Message text</dt><dd>' + (config.privacy.stores_message_text ? 'stored' : 'never stored') + '</dd>');
  html.push('<dt>Tool payloads</dt><dd>' + (config.privacy.stores_tool_payloads ? 'stored' : 'never stored') + '</dd>');
  html.push('<dt>Session titles</dt><dd>' + (config.privacy.stores_session_titles ? 'stored (metadata)' : 'not stored') + '</dd>');
  html.push('<dt>Credentials</dt><dd>never read or copied</dd>');
  html.push('<dt>Network</dt><dd>' + (config.privacy.network_access ? 'enabled' : 'no outbound access') + '</dd>');
  html.push('<dt>Source writable by this tool</dt><dd>no</dd>');
  html.push('</dl></div>');
  html.push('</div></div>');

  html.push('<div class="section"><div class="card"><h3>Accounting rules</h3><ul class="rules">');
  config.accounting_rules.forEach((rule) => html.push('<li>' + esc(rule) + '</li>'));
  html.push('</ul></div></div>');

  html.push('<div class="section"><div class="card"><h3>Ingest history</h3>');
  if (!meta.ingest_runs.length) {
    html.push('<p class="muted">No ingest runs recorded.</p>');
  } else {
    html.push('<div class="table-wrap"><table><thead><tr><th>Finished</th><th>Status</th>');
    html.push('<th>Schema</th><th class="num">Sessions</th><th class="num">Messages</th>');
    html.push('<th class="num">Tool calls</th><th>Detail</th></tr></thead><tbody>');
    meta.ingest_runs.forEach((run) => {
      const finished = run.finished_at_ms ? new Date(run.finished_at_ms).toISOString() : null;
      html.push('<tr><td class="nowrap">' + esc(fmtDateTime(finished)) + '</td>');
      html.push('<td>' + badge(run.status || 'unknown', run.status === 'ok' ? 'good' : '') + '</td>');
      html.push('<td>' + esc(run.schema_version || '—') + '</td>');
      html.push('<td class="num">' + fmtInt(run.sessions) + '</td>');
      html.push('<td class="num">' + fmtInt(run.messages) + '</td>');
      html.push('<td class="num">' + fmtInt(run.tool_calls) + '</td>');
      html.push('<td>' + esc(run.detail || '') + '</td></tr>');
    });
    html.push('</tbody></table></div>');
  }
  html.push('</div></div>');

  html.push('<div class="section"><div class="card"><h3>Pricing configuration</h3>');
  if (pricing.error) {
    html.push('<div class="error" style="margin-bottom:.8rem"><h3>Pricing configuration error</h3><p>' +
      esc(pricing.error) + '</p><p>Estimates are reported as unknown until the file is fixed.</p></div>');
  }
  html.push('<p class="muted">' + esc(pricing.note) + '</p>');
  if (!pricing.models.length) {
    html.push(emptyState('No pricing configured',
      'Create ' + (pricing.path || '~/.config/opencode-observatory/pricing.json') +
      ' with per-million-token USD prices to enable API-equivalent estimates.'));
  } else {
    html.push('<div class="table-wrap"><table><thead><tr><th>Model key</th>');
    html.push('<th class="num">Input</th><th class="num">Output</th><th class="num">Reasoning</th>');
    html.push('<th class="num">Cache read</th><th class="num">Cache write</th></tr></thead><tbody>');
    pricing.models.forEach((model) => {
      html.push('<tr><td>' + esc(model.key) + '</td>');
      ['input', 'output', 'reasoning', 'cache_read', 'cache_write'].forEach((field) => {
        html.push('<td class="num">' + (model[field] === null ? '—' : esc('$' + Number(model[field]).toFixed(2))) + '</td>');
      });
      html.push('</tr>');
    });
    html.push('</tbody></table></div>');
  }
  if (pricing.coverage.unpriced_models.length) {
    html.push('<h4 style="margin-top:1rem">Unpriced models</h4><div class="tag-list">');
    pricing.coverage.unpriced_models.forEach((model) => {
      html.push(badge(model.key + ' · ' + fmtInt(model.messages) + ' msgs', 'warn'));
    });
    html.push('</div>');
  }
  html.push('<p class="muted">Prices are per 1,000,000 tokens in ' + esc(pricing.currency) +
    '. Unknown prices produce null estimates, never zero.</p></div></div>');

  html.push('<div class="card"><h3>CLI</h3><pre class="mono" style="overflow-x:auto;font-size:.8rem;color:var(--text-dim)">' +
    'python -m opencode_observatory ingest\n' +
    'python -m opencode_observatory serve --port 8000\n' +
    'python -m opencode_observatory summary --range 30d\n' +
    'python -m opencode_observatory export --out bundle.json\n' +
    'python -m opencode_observatory doctor</pre></div>');
  return html.join('');
}

/* ------------------------------------------------------------------ render */

const VIEWS = {
  overview: renderOverview,
  models: renderModels,
  agents: renderAgents,
  sessions: renderSessions,
  projects: renderProjects,
  usage: renderUsage,
  settings: renderSettings,
};

async function render() {
  const route = parseRoute();
  const range = currentRange(route);
  state.range = range;
  syncChrome(route, range);
  const main = $('#view');
  main.innerHTML = '<div class="loading">Loading…</div>';

  const metaPromise = api('/api/meta')
    .then((meta) => {
      state.meta = meta;
      const footer = $('#footer-meta');
      if (footer) {
        footer.textContent =
          'Source: ' + meta.source_path + ' · schema ' + meta.schema_version +
          ' · indexed ' + fmtInt(meta.counts.sessions) + ' sessions / ' +
          fmtInt(meta.counts.messages) + ' messages · last ingest ' +
          (meta.freshness.last_ingest_at || 'never');
      }
      return meta;
    })
    .catch(() => null);

  try {
    let html;
    if (route.view === 'sessions' && route.id) {
      html = await renderSessionDetail(range, route.id);
    } else if (VIEWS[route.view]) {
      html = await VIEWS[route.view](range, route);
    } else {
      html = emptyState('Unknown view', 'Use the navigation above.');
    }
    const meta = await metaPromise;
    if (meta && meta.counts && meta.counts.messages === 0) {
      html =
        '<div class="notice"><strong>The observatory index is empty.</strong> ' +
        'Run <code>python -m opencode_observatory ingest</code> to build it, then reload this page.' +
        '</div>' + html;
    }
    main.innerHTML = html;
    main.scrollIntoView({ block: 'start' });
  } catch (error) {
    if (window.console && console.error) console.error(error);
    main.innerHTML = errorHtml(error);
  }
}

/* ------------------------------------------------------------------ wiring */

function initTheme() {
  const stored = localStorage.getItem('observatory-theme') || 'dark';
  document.documentElement.setAttribute('data-theme', stored);
  const toggle = $('#theme-toggle');
  if (toggle) {
    toggle.textContent = stored === 'dark' ? '◐' : '☀';
    toggle.addEventListener('click', () => {
      const current = document.documentElement.getAttribute('data-theme') === 'dark' ? 'light' : 'dark';
      document.documentElement.setAttribute('data-theme', current);
      localStorage.setItem('observatory-theme', current);
      toggle.textContent = current === 'dark' ? '◐' : '☀';
    });
  }
}

function initRangeControls() {
  document.querySelectorAll('.range-btn').forEach((button) => {
    button.addEventListener('click', () => {
      const range = button.getAttribute('data-range');
      navigate(parseRoute().view, { range, id: parseRoute().id });
    });
  });
  const apply = $('#range-apply');
  if (apply) {
    apply.addEventListener('click', () => {
      const start = $('#range-start').value;
      const end = $('#range-end').value;
      if (!start || !end) return;
      const range = start + '..' + end;
      navigate(parseRoute().view, { range, id: parseRoute().id });
    });
  }
  const stored = localStorage.getItem('observatory-range');
  if (stored && !window.location.hash) {
    state.range = stored;
    window.location.hash = '#/overview?range=' + encodeURIComponent(stored);
  }
}

function initDelegation() {
  const main = $('#view');
  main.addEventListener('click', (event) => {
    const row = event.target.closest('tr[data-href]');
    if (row && !event.target.closest('a')) {
      window.location.hash = row.getAttribute('data-href');
      return;
    }
    const button = event.target.closest('[data-offset]');
    if (button) {
      const route = parseRoute();
      navigate('sessions', {
        range: currentRange(route),
        params: {
          q: route.params.get('q') || '',
          project: route.params.get('project') || '',
          agent: route.params.get('agent') || '',
          model: route.params.get('model') || '',
          sort: route.params.get('sort') || '',
          offset: button.getAttribute('data-offset'),
        },
      });
    }
  });

  main.addEventListener('submit', (event) => {
    if (event.target && event.target.id === 'session-filters') {
      event.preventDefault();
      const form = event.target;
      navigate('sessions', {
        range: state.range,
        params: {
          q: form.elements.q ? form.elements.q.value.trim() : '',
          project: form.elements.project ? form.elements.project.value : '',
          agent: form.elements.agent ? form.elements.agent.value : '',
          model: form.elements.model ? form.elements.model.value.trim() : '',
          sort: form.elements.sort ? form.elements.sort.value : '',
        },
      });
    }
  });

  main.addEventListener('click', (event) => {
    if (event.target && event.target.id === 'filter-reset') {
      navigate('sessions', { range: state.range });
    }
  });

  window.addEventListener('hashchange', () => {
    const route = parseRoute();
    const range = currentRange(route);
    if (range) localStorage.setItem('observatory-range', range);
    render();
  });
}

function init() {
  initTheme();
  initRangeControls();
  initDelegation();
  if (!window.location.hash) {
    window.location.hash = '#/overview?range=' + encodeURIComponent(state.range);
  }
  window.addEventListener('hashchange', () => {
    const route = parseRoute();
    localStorage.setItem('observatory-range', currentRange(route));
  });
  render();
}

document.addEventListener('DOMContentLoaded', init);
