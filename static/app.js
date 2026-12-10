const API = '/api/v1';
const state = { drives: [], selected: null, config: null, latest: null, timer: null };
const fmt = new Intl.DateTimeFormat(undefined, { hour: '2-digit', minute: '2-digit', second: '2-digit' });

const $ = id => document.getElementById(id);
const n = (value, digits = 1) => (typeof value === 'number' ? value.toFixed(digits) : value ?? '—');
const esc = value => String(value ?? '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));

function relative(iso) {
  if (!iso) return 'No data';
  const seconds = Math.max(0, (Date.now() - new Date(iso).getTime()) / 1000);
  if (seconds < 5) return 'just now';
  if (seconds < 60) return `${Math.round(seconds)} sec ago`;
  if (seconds < 3600) return `${Math.round(seconds / 60)} min ago`;
  return `${Math.round(seconds / 3600)} h ago`;
}

async function get(path, options) {
  const response = await fetch(API + path, options);
  if (!response.ok) throw new Error((await response.text()) || `HTTP ${response.status}`);
  return response.json();
}

function label(name) { return state.config?.signals?.[name]?.label || name; }
function unitOf(name) { return state.config?.signals?.[name]?.unit || ''; }
function metric(d, name) { return d?.metrics?.[name]?.value; }
function metricUnit(d, name) { return d?.metrics?.[name]?.unit || unitOf(name); }
function scoreClass(d) { return d.health_score === null ? 'low' : d.health_score < 60 ? 'low' : d.health_score < 80 ? 'mid' : ''; }
function condClass(value) { const text = String(value ?? ''); return text === 'INSUFFICIENT DATA' ? 'INSUFFICIENT' : text.replace(/\s+/g, ''); }

function renderSummary() {
  const drives = state.drives;
  const needs = drives.filter(d => d.condition === 'WARNING' || d.condition === 'CRITICAL').length;
  const active = drives.reduce((sum, d) => sum + d.active_events, 0);
  const stale = drives.filter(d => d.stale).length;
  const sites = new Set(drives.map(d => d.site)).size;
  $('summary').innerHTML = [
    ['MONITORED DRIVES', drives.length, `Across ${sites} site${sites === 1 ? '' : 's'}`, ''],
    ['ATTENTION REQUIRED', needs, needs ? 'Condition review due' : 'No high-risk assets', needs ? 'warn' : ''],
    ['ACTIVE INCIDENTS', active, active ? 'Includes edge and cloud events' : 'No open incidents', active ? 'risk' : ''],
    ['DATA FRESHNESS', stale ? `${stale} stale` : 'Current', stale ? 'Check gateway connection' : `All reporting within ${state.config?.stale_after_seconds ?? 60} sec`, stale ? 'warn' : ''],
  ].map(([name, value, sub, cls]) => `<div class="summary-card ${cls}"><span class="label">${name}</span><b>${value}</b><small>${sub}</small></div>`).join('');
}

function renderFleet() {
  $('fleetRows').innerHTML = state.drives.map(d => {
    const condition = d.stale ? 'STALE' : condClass(d.condition);
    const health = d.health_score === null ? '—' : d.health_score;
    const vibName = d.metrics.vibration_rms_mm_s ? 'vibration_rms_mm_s' : 'vibration_rms_g';
    return `<tr data-id="${esc(d.drive_id)}" class="${state.selected === d.drive_id ? 'selected' : ''}">
      <td class="drive-label"><b>${esc(d.drive_id)} ${d.source === 'simulated' ? '<span class="tag SIM">SIM</span>' : ''}</b><span>${esc(d.site)} · ${esc(d.gateway_id)}</span></td>
      <td><span class="tag ${condition}">${condition}</span></td>
      <td>${n(metric(d, 'output_frequency_hz'))} <small>Hz</small></td>
      <td>${n(metric(d, 'motor_temperature_c'))} <small>°C</small></td>
      <td>${n(metric(d, vibName), vibName.endsWith('_g') ? 3 : 1)} <small>${esc(metricUnit(d, vibName))}</small></td>
      <td><span class="tag ${String(d.edge_status || 'ok').toUpperCase()}">${esc(String(d.edge_status || 'ok').toUpperCase())}</span></td>
      <td><div class="health ${scoreClass(d)}"><div class="health-bar"><i style="width:${d.health_score ?? 0}%"></i></div><b>${health}</b></div></td>
      <td class="last-seen">${relative(d.last_seen)}</td>
    </tr>`;
  }).join('') || '<tr><td colspan="8" class="empty">No drives are reporting yet.</td></tr>';
  document.querySelectorAll('#fleetRows tr[data-id]').forEach(row => (row.onclick = () => selectDrive(row.dataset.id)));
}

function line(points, width, height, min, max) {
  if (!points.length || max === min) return '';
  return points.map((p, i) => `${i ? 'L' : 'M'} ${(i / Math.max(1, points.length - 1) * width).toFixed(1)} ${(height - ((p.value - min) / (max - min) * height)).toFixed(1)}`).join(' ');
}

function renderChart(series, tempName, vibeName) {
  const temp = series[tempName] || [];
  const vibe = series[vibeName] || [];
  const node = $('trendChart');
  if (!temp.length && !vibe.length) { node.innerHTML = '<p class="empty">No trend history available for this window.</p>'; return; }

  const w = 700, h = 150, pad = 5;
  const values = arr => arr.map(x => x.value);
  const range = arr => [Math.min(...arr), Math.max(...arr)];
  const [tMin0, tMax0] = temp.length ? range(values(temp)) : [0, 1];
  const [vMin0, vMax0] = vibe.length ? range(values(vibe)) : [0, 1];
  const tMin = tMin0 - 1, tMax = tMax0 + 1;
  const vMin = Math.max(0, vMin0 - (vMax0 - vMin0 || 0.2) * 0.15), vMax = vMax0 + (vMax0 - vMin0 || 0.2) * 0.15;

  let grid = '';
  for (let i = 0; i < 4; i++) {
    const y = pad + i * ((h - pad * 2) / 3);
    grid += `<line class="grid" x1="0" y1="${y}" x2="${w}" y2="${y}"/><text x="0" y="${y - 3}">${(tMax - (tMax - tMin) * i / 3).toFixed(0)}°</text><text x="${w - 34}" y="${y - 3}">${(vMax - (vMax - vMin) * i / 3).toFixed(vibeName.endsWith('_g') ? 3 : 1)}</text>`;
  }
  node.innerHTML = `<svg viewBox="0 0 ${w} ${h}" preserveAspectRatio="none">${grid}
    <path class="temp-line" d="${line(temp, w, h - pad * 2, tMin, tMax)}" transform="translate(0 ${pad})"/>
    <path class="vibe-line" d="${line(vibe, w, h - pad * 2, vMin, vMax)}" transform="translate(0 ${pad})"/>
    <text x="0" y="${h - 1}">${state.config?.trend_hours ?? 24}h ago</text><text x="${w - 38}" y="${h - 1}">Now</text></svg>`;
}

function renderDetail(d, latest, prediction, events, trends) {
  $('driveName').textContent = d.drive_id;
  $('driveMeta').textContent = `${d.site} · gateway ${d.gateway_id} · ${d.source.toUpperCase()} source · ${relative(d.last_seen)}`;
  const pill = $('conditionPill');
  pill.textContent = d.stale ? 'STALE DATA' : prediction.condition;
  pill.className = `condition-pill tag ${d.stale ? 'STALE' : condClass(prediction.condition)}`;
  $('healthScore').textContent = prediction.health_score ?? '—';
  $('predictionText').textContent = prediction.recommendation;
  $('confidenceBar').style.width = `${Math.round((prediction.confidence || 0) * 100)}%`;
  $('confidenceValue').textContent = `${Math.round((prediction.confidence || 0) * 100)}%`;

  $('contributors').innerHTML = prediction.contributors.length
    ? prediction.contributors.map(c => `<div class="contributor"><b>+${c.effect}</b>${esc(c.label)} — ${esc(c.detail)}</div>`).join('')
    : '<div class="empty">No persistent deviations from the current baseline.</div>';

  const order = state.config?.display_order || Object.keys(latest.metrics);
  $('metricGrid').innerHTML = order.filter(key => latest.metrics[key]).map(key => {
    const m = latest.metrics[key];
    const digits = key === 'power_factor' ? 2 : key.startsWith('vibration_rms_g') ? 3 : 1;
    const isText = typeof m.value === 'string';
    const isBitfield = key === 'alarm_code' || key === 'warning_code' || key === 'status_word';
    const shown = isBitfield && !isText
      ? `0x${Math.trunc(Number(m.value)).toString(16).toUpperCase().padStart(4, '0')}`
      : (isText ? esc(m.value) : n(m.value, digits));
    return `<div class="metric"><span>${esc(label(key))}</span><b>${shown} ${isText || isBitfield ? '' : esc(m.unit || '')}</b><small>${esc(m.quality)} · ${relative(m.observed_at)}</small></div>`;
  }).join('') || '<p class="empty">No measurements.</p>';

  $('eventList').innerHTML = events.length ? events.map(e => `
    <div class="event">
      <i class="event-dot ${esc(e.severity)}"></i>
      <div>
        <div class="event-title">${esc(e.title)}</div>
        <div class="event-detail">${esc(e.detail)}</div>
        ${e.acknowledged_by ? `<div class="event-ack">ACK by ${esc(e.acknowledged_by)} — ${esc(e.acknowledgement_note || '')}</div>` : ''}
      </div>
      <div class="event-side">
        <div class="event-state">${esc(e.state)}</div>
        <div class="event-time">${relative(e.occurred_at)}</div>
        ${e.state === 'NEW' ? `<button class="ack-btn" data-event="${esc(e.id)}">Acknowledge</button>` : ''}
      </div>
    </div>`).join('') : '<p class="empty">No active or historical incidents for this drive.</p>';

  document.querySelectorAll('.ack-btn').forEach(button => (button.onclick = () => acknowledge(button.dataset.event)));

  const tempName = trends.series.motor_temperature_c ? 'motor_temperature_c' : trends.series.heatsink_temp_c ? 'heatsink_temp_c' : 'motor_temperature_c';
  const vibeName = trends.series.vibration_rms_mm_s ? 'vibration_rms_mm_s' : 'vibration_rms_g';
  $('tempLabel').textContent = `${label(tempName)} ${unitOf(tempName)}`.trim();
  $('vibeLabel').textContent = `${label(vibeName)} ${unitOf(vibeName)}`.trim();
  renderChart(trends.series, tempName, vibeName);
}

async function acknowledge(eventId) {
  const actor = window.prompt('Technician name (recorded in the audit log):');
  if (!actor) return;
  const note = window.prompt('Maintenance note:');
  if (!note) return;
  try {
    await get(`/events/${encodeURIComponent(eventId)}/acknowledgement`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ actor, note }),
    });
    await selectDrive(state.selected);
  } catch (error) {
    window.alert(`Could not acknowledge: ${error.message}`);
  }
}

async function selectDrive(id) {
  state.selected = id;
  renderFleet();
  try {
    const d = state.drives.find(x => x.drive_id === id);
    const tempName = d?.metrics?.motor_temperature_c ? 'motor_temperature_c' : 'heatsink_temp_c';
    const vibeName = d?.metrics?.vibration_rms_mm_s ? 'vibration_rms_mm_s' : 'vibration_rms_g';
    const wanted = [tempName, vibeName].filter(Boolean).join(',');
    const [latest, prediction, events, trends] = await Promise.all([
      get(`/drives/${encodeURIComponent(id)}/latest`),
      get(`/drives/${encodeURIComponent(id)}/prediction`),
      get(`/drives/${encodeURIComponent(id)}/events`),
      get(`/drives/${encodeURIComponent(id)}/trends?hours=24&metrics=${wanted}`),
    ]);
    state.latest = latest;
    renderDetail(d, latest, prediction, events, trends);
  } catch (error) {
    console.error(error);
    $('eventList').innerHTML = `<p class="empty">Could not load drive detail: ${esc(error.message)}</p>`;
  }
}

async function refresh({ tick = false } = {}) {
  try {
    if (tick) await get('/demo/tick', { method: 'POST' });
    state.drives = await get('/drives');
    if (!state.selected || !state.drives.some(d => d.drive_id === state.selected)) {
      state.selected = state.drives[0]?.drive_id || null;
    }
    renderSummary();
    renderFleet();
    if (state.selected) await selectDrive(state.selected);
    $('cloudStatus').innerHTML = '<i></i> Cloud connected';
    $('lastUpdated').textContent = fmt.format(new Date());
  } catch (error) {
    console.error(error);
    $('cloudStatus').textContent = 'Cloud unavailable';
  }
}

async function start() {
  try {
    state.config = await get('/config');
    $('freshness').textContent = `Freshness limit: ${state.config.stale_after_seconds} sec · retention ${state.config.retention_days} days`;
  } catch (error) {
    console.warn('Config unavailable, using defaults', error);
  }
  $('refreshBtn').onclick = () => refresh();
  $('demoBtn').onclick = () => refresh({ tick: true });
  await refresh();
  state.timer = setInterval(() => refresh(), 10000);
}

start();
