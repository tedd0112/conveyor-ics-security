const get = id => document.getElementById(id);
const number = new Intl.NumberFormat();
const localHours = { hour: '2-digit', minute: '2-digit', hourCycle: 'h23' };
const time = new Intl.DateTimeFormat(undefined, { ...localHours, second: '2-digit' });
const date = new Intl.DateTimeFormat(undefined, { month: 'short', day: 'numeric', ...localHours });
const results = { ok: 'Successful', timeout: 'Timeout', connection_error: 'Connection error', protocol_error: 'Protocol error' };
const functions = { 1: 'Read coils', 2: 'Read discrete inputs', 3: 'Read holding registers', 4: 'Read input registers' };
let state = null;
let pendingReport = false;
let noticeTimer;
let alertsFingerprint;
let trafficFingerprint;
let hoverX = null;
let reportRequest = 0;

function node(tag, value = '', className = '') {
  const element = document.createElement(tag);
  element.textContent = value;
  if (className) element.className = className;
  return element;
}

function put(id, value) {
  const element = get(id);
  if (element.textContent !== String(value)) element.textContent = value;
}

function duration(ms) {
  const seconds = Math.max(0, Math.floor(ms / 1000));
  const hours = Math.floor(seconds / 3600);
  const remainder = [Math.floor(seconds / 60) % 60, seconds % 60].map(value => String(value).padStart(2, '0')).join(':');
  return hours ? `${hours}:${remainder}` : remainder;
}

function stamp(session, elapsed) {
  return time.format(new Date(Date.parse(session.started_utc) + elapsed));
}

function emptyTable(count, message) {
  const row = node('tr');
  const cell = node('td', message, 'empty-row');
  cell.colSpan = count;
  row.append(cell);
  return row;
}

function drawTraffic(session) {
  const outcome = get('outcome').value;
  const rows = session?.traffic.filter(row => outcome === 'all' || row.result === outcome).slice(0, 15) ?? [];
  const fingerprint = `${session?.id}/${outcome}/${rows.map(row => row.id).join(',')}`;
  if (fingerprint === trafficFingerprint) return;
  trafficFingerprint = fingerprint;
  get('traffic').replaceChildren(...(rows.length ? rows.map(row => {
    const line = node('tr');
    const fn = functions[row.function];
    for (const value of [stamp(session, row.observed_ms), row.transaction_id, row.unit_id,
      fn ? `${row.function} · ${fn}` : row.function, row.latency_ms == null ? '—' : `${row.latency_ms.toFixed(2)} ms`]) {
      line.append(node('td', value));
    }
    const status = node('td');
    status.append(node('span', results[row.result] || row.result, `outcome ${row.result}`));
    line.append(status);
    return line;
  }) : [emptyTable(6, session?.traffic.length ? 'No recent transactions match this outcome.' : 'Waiting for the first Modbus transaction.')]));
}

function drawAlerts(session) {
  const alerts = session?.alerts ?? [];
  const fingerprint = `${session?.id}/${alerts.map(a => `${a.id}-${a.closed_ms}`).join(',')}`;
  if (fingerprint === alertsFingerprint) return;
  alertsFingerprint = fingerprint;
  if (!alerts.length) {
    const empty = node('div', '', 'empty-notice');
    const icon = node('span', '✓');
    icon.setAttribute('aria-hidden', 'true');
    empty.append(icon, node('strong', 'No alerts yet'), node('p', 'Detections will appear here as traffic is monitored.'));
    get('alerts').replaceChildren(empty);
    return;
  }
  get('alerts').replaceChildren(...alerts.map(alert => {
    const item = node('article', '', `alert ${alert.severity.toLowerCase()}`);
    const title = node('div', '', 'alert-title');
    title.append(node('strong', alert.title), node('time', stamp(session, alert.opened_ms)));
    const status = alert.closed_ms == null ? 'Open' : alert.end_reason === 'session_ended' ? 'Session ended' : 'Cleared';
    item.append(title, node('p', alert.description),
      node('div', `${alert.severity} · ${status}`, `alert-status${status === 'Open' ? ' open' : ''}`));
    return item;
  }));
}

function drawChart(session) {
  const canvas = get('traffic-chart');
  const width = canvas.clientWidth;
  const height = canvas.clientHeight;
  if (!width || !height) return;
  const ratio = window.devicePixelRatio || 1;
  if (canvas.width !== Math.round(width * ratio) || canvas.height !== Math.round(height * ratio)) {
    canvas.width = Math.round(width * ratio);
    canvas.height = Math.round(height * ratio);
  }
  const ctx = canvas.getContext('2d');
  ctx.setTransform(ratio, 0, 0, ratio, 0, 0);
  ctx.clearRect(0, 0, width, height);
  const left = 43, top = 23, right = width - 18, bottom = height - 31;
  const data = session?.chart ?? [];
  const end = Math.max(10, Math.ceil((session?.elapsed_ms ?? 0) / 1000));
  const start = Math.max(0, end - 60);
  const readings = data.filter(point => point.second >= start && point.second <= end);
  const max = Math.max(2, ...readings.map(point => point.latency_ms ?? 0));
  const unit = max >= 24 ? Math.ceil(max / 40) * 10 : Math.ceil(max / 4 * 10) / 10;
  const limit = unit * 4;
  const x = value => left + (value - start) / (end - start) * (right - left);
  const y = value => bottom - value / limit * (bottom - top);
  ctx.font = '10px Segoe UI, sans-serif';
  ctx.fillStyle = '#536e74';
  ctx.fillText('ms', left, 13);
  for (let i = 0; i <= 4; i++) {
    const mark = y(unit * i);
    ctx.strokeStyle = '#e2eae7';
    ctx.beginPath(); ctx.moveTo(left, mark); ctx.lineTo(right, mark); ctx.stroke();
    ctx.textAlign = 'right';
    ctx.fillText(String(Number((unit * i).toFixed(2))), left - 7, mark + 3);
  }
  for (let i = 0; i <= 4; i++) {
    const elapsed = Math.round(start + (end - start) * i / 4);
    ctx.textAlign = i === 0 ? 'left' : i === 4 ? 'right' : 'center';
    ctx.fillText(duration(elapsed * 1000), x(elapsed), bottom + 17);
  }
  if (!readings.length) {
    ctx.textAlign = 'center';
    ctx.fillText(session ? 'Waiting for traffic in this interval' : 'Awaiting live transactions', (left + right) / 2, (top + bottom) / 2);
  }
  let previous = null;
  for (const point of readings) {
    const position = x(point.second);
    if (point.timeouts) {
      ctx.fillStyle = '#c46b25';
      ctx.beginPath(); ctx.moveTo(position, bottom - 10); ctx.lineTo(position + 4, bottom - 4);
      ctx.lineTo(position - 4, bottom - 4); ctx.fill();
    }
    if (point.latency_ms == null) {
      previous = null;
      continue;
    }
    const vertical = y(point.latency_ms);
    if (previous && point.second - previous.second <= 1) {
      ctx.strokeStyle = '#148475'; ctx.lineWidth = 2;
      ctx.beginPath(); ctx.moveTo(x(previous.second), y(previous.latency_ms)); ctx.lineTo(position, vertical); ctx.stroke();
    }
    ctx.lineWidth = 1;
    ctx.fillStyle = '#148475';
    ctx.beginPath(); ctx.arc(position, vertical, 2.4, 0, 2 * Math.PI); ctx.fill();
    previous = point;
  }
  const tip = get('chart-hover');
  const target = hoverX == null ? null : readings.reduce((closest, point) =>
    !closest || Math.abs(hoverX - x(point.second)) < Math.abs(hoverX - x(closest.second)) ? point : closest, null);
  tip.hidden = !target || Math.abs(hoverX - x(target.second)) > 19;
  if (!tip.hidden) {
    const latency = target.latency_ms == null ? 'No successful reply' : `${target.latency_ms.toFixed(2)} ms average`;
    tip.textContent = `${duration(target.second * 1000)} · ${latency}${target.timeouts ? ` · ${target.timeouts} timeout(s)` : ''}`;
    tip.style.left = `${Math.max(3, Math.min(x(target.second) - 48, width - tip.offsetWidth + 4))}px`;
    tip.style.top = '2px';
  }
}

function enableReports() {
  document.querySelectorAll('.generate').forEach(button => {
    button.disabled = pendingReport || !state?.session || !state.session.traffic.length;
  });
}

function drawState() {
  const session = state?.session;
  const mode = state?.state ?? 'waiting';
  const badgeText = { monitoring: 'Monitoring live', waiting: session?.end_reason ? 'Session ended' : 'Waiting', offline: 'Feed unavailable' }[mode];
  const badge = get('feed-badge');
  badge.className = `badge ${mode}`;
  if (badge.textContent !== badgeText) badge.replaceChildren(node('i'), document.createTextNode(badgeText));
  get('sidebar-dot').className = `sidebar-dot ${mode}`;
  put('feed-message', state?.message ?? 'Connecting to the detector.');
  put('source-name', state?.source ?? 'Detector');
  put('sidebar-state', badgeText);
  put('link-label', session?.link ?? 'Modbus TCP');
  put('session-label', session ? `Session started ${date.format(new Date(session.started_utc))}` : 'Waiting for a monitoring session');
  put('duration', duration(session?.elapsed_ms ?? 0));
  const counts = session?.counts;
  const total = counts ? Object.values(counts).reduce((a, b) => a + b, 0) : 0;
  put('transactions', counts ? number.format(total) : '—');
  put('success', total ? `${(100 * counts.ok / total).toFixed(1)}%` : '—');
  put('last-reply', session?.last_reply_ms == null ? 'Waiting for a reply' : `Last reply ${stamp(session, session.last_reply_ms)}`);
  put('timeouts', counts ? number.format(counts.timeout) : '—');
  put('other-errors', counts ? `${counts.connection_error + counts.protocol_error} connection or protocol errors` : 'Connection and protocol errors: —');
  put('active-alerts', session ? number.format(session.active_alerts) : '—');
  get('active-alerts').classList.toggle('has-alerts', Boolean(session?.active_alerts));
  put('alert-total', `${session?.alert_count ?? 0} this session`);
  put('alert-pill', session?.alert_count ?? 0);
  put('model-score', session?.score == null ? 'Awaiting first window' : `Score ${session.score.toFixed(3)} · Threshold ${state.threshold.toFixed(3)}`);
  put('bundle-label', state?.bundle ? `Model ${state.bundle}` : '');
  enableReports();
  drawTraffic(session);
  drawAlerts(session);
  drawChart(session);
}

async function updateState() {
  try {
    const response = await fetch('/api/state', { cache: 'no-store', signal: AbortSignal.timeout(3500) });
    if (!response.ok) throw new Error('Dashboard service unavailable');
    state = await response.json();
  } catch {
    state = { ...state, state: 'offline', message: 'Connection to the detector dashboard was lost. Reconnecting…' };
  }
  drawState();
  setTimeout(updateState, 700);
}

async function loadReports() {
  const request = ++reportRequest;
  try {
    const response = await fetch('/api/reports', { signal: AbortSignal.timeout(3500) });
    if (!response.ok) throw new Error('Reports unavailable');
    const reports = await response.json();
    if (request !== reportRequest) return;
    get('nav-count').hidden = !reports.length;
    put('nav-count', reports.length);
    get('reports').replaceChildren(...(reports.length ? reports.map(report => {
      const row = node('tr');
      const link = node('td');
      link.append(node('strong', report.link), node('div', report.source));
      const downloads = node('td', '', 'downloads');
      const root = `/api/reports/${encodeURIComponent(report.report_id)}`;
      for (const [label, file] of [['HTML summary', 'summary.html'], ['Traffic CSV', 'traffic.csv']]) {
        const anchor = node('a', label);
        anchor.href = `${root}/${file}`;
        anchor.download = '';
        downloads.append(anchor);
      }
      row.append(node('td', date.format(new Date(report.created_utc))), link,
        node('td', duration(report.elapsed_ms)), node('td', number.format(report.transactions)),
        node('td', report.alerts), downloads);
      return row;
    }) : [emptyTable(6, 'No reports saved yet. Generate one after live traffic appears.')]));
  } catch {
    if (request === reportRequest) get('reports').replaceChildren(emptyTable(6, 'The dashboard could not load reports.'));
  }
}

async function generateReport() {
  if (pendingReport) return;
  pendingReport = true;
  enableReports();
  const notice = get('notice');
  clearTimeout(noticeTimer);
  notice.hidden = true;
  try {
    const response = await fetch('/api/reports', { method: 'POST', headers: { 'X-ICS-Dashboard': 'report' }, signal: AbortSignal.timeout(5000) });
    const data = await response.json();
    if (!response.ok) throw new Error(data.error || 'Report could not be generated.');
    notice.classList.remove('failed');
    const link = node('a', 'View reports');
    link.href = '#reports';
    notice.replaceChildren(document.createTextNode(`Report saved · ${data.transactions} transactions · ${data.alerts} alerts`), link);
    await loadReports();
  } catch (error) {
    notice.classList.add('failed');
    notice.textContent = error.message || 'Report could not be generated.';
  } finally {
    pendingReport = false;
    enableReports();
    notice.hidden = false;
    noticeTimer = setTimeout(() => { notice.hidden = true; }, 7000);
  }
}

function changeView() {
  const reports = location.hash === '#reports';
  get('monitor-view').hidden = reports;
  get('reports-view').hidden = !reports;
  put('breadcrumb', reports ? 'Reports' : 'Live monitor');
  document.querySelectorAll('[data-view]').forEach(anchor => {
    if (anchor.dataset.view === (reports ? 'reports' : 'monitor')) anchor.setAttribute('aria-current', 'page');
    else anchor.removeAttribute('aria-current');
  });
  if (reports) loadReports();
  else drawChart(state?.session);
}

window.addEventListener('hashchange', changeView);
document.querySelectorAll('.generate').forEach(button => button.addEventListener('click', generateReport));
get('outcome').addEventListener('change', () => drawTraffic(state?.session));
get('traffic-chart').addEventListener('pointermove', event => { hoverX = event.offsetX; drawChart(state?.session); });
get('traffic-chart').addEventListener('pointerleave', () => { hoverX = null; drawChart(state?.session); });
new ResizeObserver(() => drawChart(state?.session)).observe(get('traffic-chart'));
const tick = () => put('clock', time.format(new Date()));
tick();
setInterval(tick, 1000);
changeView();
if (location.hash !== '#reports') loadReports();
drawState();
updateState();
