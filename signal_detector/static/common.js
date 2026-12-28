export const COLOR = {available:'#3fb65f', collecting:'#f2d13c', used:'#4a9dff', offline:'#6c7880', red:'#ff4d4f', orange:'#ff9430'};
export const STATUS = {HIGH_CONFIDENCE:'High-confidence location', PROBABLE:'Probable location', APPROXIMATE:'Approximate location', INSUFFICIENT_DATA:'Insufficient data'};
export const METHOD = {TDOA:'TDoA', TDOA_MANUAL:'TDoA, entered by hand', RSSI:'RSSI heuristic, no TDoA', PROPAGATION:'Propagation heuristic, no TDoA', UNAVAILABLE:'Unavailable'};
export const KIND = {signal_start: 'New signal', signal_lost: 'Signal disappeared', pattern_change: 'Signal changed', anomaly: 'Anomaly', manual: 'Requested by hand'};
export const done = g => g.calculation_status === 'complete' || g.calculation_status === 'failed';

/** Element builder. Text is never parsed as HTML: receiver and station names come from third parties. */
export function el(tag, props = {}, ...kids) {
  const n = document.createElement(tag);
  for (const [k, v] of Object.entries(props)) {
    if (v == null || v === false) continue;
    if (k.startsWith('on')) n.addEventListener(k.slice(2), v);
    else if (k === 'style') n.style.cssText = v;
    else n.setAttribute(k, v === true ? '' : v);
  }
  n.append(...kids.flat().filter(k => k != null && k !== false));
  return n;
}
export const $ = id => document.getElementById(id);
export const fill = (n, ...kids) => n.replaceChildren(...kids.flat().filter(k => k != null && k !== false));
const pad = n => String(n).padStart(2, '0');
export function utc(ts, date = true) {
  const d = new Date(ts * 1000), t = `${pad(d.getUTCHours())}:${pad(d.getUTCMinutes())}:${pad(d.getUTCSeconds())}`;
  return (date ? d.toISOString().slice(0, 10) + ' ' : '') + t + ' UTC';
}
export const khz = f => `${+(+f).toFixed(3)} kHz`;

export async function get(path) {
  const r = await fetch(path);
  if (!r.ok) throw new Error((await r.json().catch(() => ({}))).detail || r.statusText);
  return r.json();
}
export async function send(method, path, body) {
  for (let attempt = 0; ; attempt++) {
    const headers = {'Content-Type': 'application/json'}, token = localStorage.getItem('apiToken');
    if (token) headers.Authorization = 'Bearer ' + token;
    const r = await fetch(path, {method, headers, body: body && JSON.stringify(body)});
    if (r.status === 401 && !attempt) {
      const t = prompt('This action needs the API token:');
      if (t) { localStorage.setItem('apiToken', t); continue; }
    }
    const data = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(Array.isArray(data.detail) ? data.detail.map(d => `${d.loc?.slice(1).join('.')} ${d.msg}`).join('; ') : data.detail || r.statusText);
    return data;
  }
}

export let config = {};
export async function shell(active) {
  const links = [['overview', 'Global monitoring'], ['monitor', 'Watches'], ['tracking', 'Radio source tracking'], ['settings', 'Settings']];
  const clock = el('span', {class: 'clock'}), link = el('span', {class: 'link', id: 'link', role: 'status'}, 'Connecting');
  document.body.prepend(el('header', {}, el('h1', {}, 'SIGNAL DETECTOR'),
    el('nav', {}, links.map(([k, t]) => el('a', {href: '/' + k, 'aria-current': k === active ? 'page' : null}, t))), link, clock));
  const tick = () => clock.textContent = utc(Date.now() / 1000);
  tick(); setInterval(tick, 1000);
  config = await get('/api/config');
  if (config.simulation) document.querySelector('header').after(el('div', {class: 'banner'}, 'SIMULATION: receivers, signals and locations on this page are not real'));
  return config;
}

/** Live updates. onReconnect refetches what was missed while disconnected. */
export function live(handlers, onReconnect) {
  let opened = false, delay = 1000;
  (function open() {
    const ws = new WebSocket(`${location.protocol === 'https:' ? 'wss' : 'ws'}://${location.host}/ws`);
    ws.onopen = () => { $('link').className = 'link on'; $('link').textContent = 'Live'; delay = 1000; if (opened) onReconnect?.(); opened = true; };
    ws.onmessage = m => { const {type, data} = JSON.parse(m.data); handlers[type]?.(data); };
    ws.onclose = () => { $('link').className = 'link'; $('link').textContent = 'Reconnecting'; setTimeout(open, delay); delay = Math.min(delay * 2, 30000); };
  })();
}

export async function makeMap(id, center = [30, 10], zoom = 2) {
  const map = L.map(id, {preferCanvas: true, worldCopyJump: true, minZoom: 2, zoomControl: false}).setView(center, zoom);
  L.control.zoom({position: 'topright'}).addTo(map);
  // outlines are only a fallback for when map tiles cannot be loaded
  const geo = L.geoJSON(await get('/static/vendor/countries.json'), {interactive: false, style: {color: '#3a4d57', weight: .8, fillColor: '#18242a', fillOpacity: 1}, attribution: 'Natural Earth'});
  geo.addTo(map);
  if (config.tile_url) L.tileLayer(config.tile_url, {attribution: config.tile_attribution, maxZoom: 14}).once('tileload', () => geo.remove()).addTo(map);
  return map;
}

export function receiverState(r, geo) {
  const s = geo?.receivers?.find(x => x.id === r.id)?.state;
  if (s === 'used') return 'used';
  if (s === 'collecting' && !done(geo)) return 'collecting';
  return r.available ? 'available' : 'offline';
}
export function receiverLayer(receivers, geo, dim) {
  const order = {offline: 0, available: 1, collecting: 2, used: 3};
  const list = receivers.map(r => [r, receiverState(r, geo)]).sort((a, b) => order[a[1]] - order[b[1]]);
  return L.layerGroup(list.map(([r, s]) => {
    const big = s === 'used' || s === 'collecting';
    return L.circleMarker([r.lat, r.lon], {radius: big ? 7 : 3.5, color: big ? '#fff' : COLOR[s], weight: big ? 1.5 : 0, fillColor: COLOR[s], fillOpacity: big ? 1 : dim ? .45 : .8})
      .bindPopup(() => receiverPopup(r, s));
  }));
}
function receiverPopup(r, s) {
  const names = {available: 'Available', offline: 'Offline', collecting: 'Collecting data', used: 'Used in TDoA'};
  return el('div', {}, el('b', {}, r.name), rows([['State', names[s]], ['Location', [r.location, r.country].filter(Boolean).join(', ')],
    ['Position', `${r.lat.toFixed(3)}, ${r.lon.toFixed(3)}`], ['GPS', r.gps_sync ? `${r.gps_fixes_min} fixes/min` : 'Not synchronised'],
    ['TDoA', r.tdoa_capable ? 'Enabled' : 'Disabled by operator'], ['Automated clients', r.ext_api > 0 ? `Up to ${r.ext_api}` : 'Not allowed'],
    ['Coverage', `${r.freq_min_khz} to ${r.freq_max_khz} kHz`], ['Users', `${r.users}/${r.users_max}`],
    ['Last measurement', r.last_successful_measurement ? utc(r.last_successful_measurement) : 'None']]),
    /^https?:\/\//.test(r.url) && el('a', {href: r.url, target: '_blank', rel: 'noopener noreferrer'}, 'Open receiver'));
}
export const rows = list => el('dl', {}, list.filter(Boolean).flatMap(([k, v]) => [el('dt', {}, k), el('dd', {}, v instanceof Node ? v : String(v))]));

/** Everything known about one calculation. A crosshair is drawn only when the backend marks the point as meaningful. */
export function geoLayer(geo, receivers) {
  const g = L.layerGroup(), bounds = [];
  const hasLoc = geo.lat != null, main = hasLoc && geo.status !== 'APPROXIMATE' ? COLOR.red : COLOR.orange;
  const max = Math.max(...(geo.heatmap || []).map(c => c[3]), 1e-12);
  for (const [lat, lon, s, p] of geo.heatmap || [])
    g.addLayer(L.rectangle([[lat - s / 2, lon - s / 2], [lat + s / 2, lon + s / 2]], {stroke: false, fillColor: main, fillOpacity: .08 + .5 * p / max, interactive: false}));
  (geo.candidates || []).forEach((c, i) => {
    const first = i === 0 && hasLoc, color = first ? main : COLOR.orange;
    const what = first ? 'Estimated area' : c.kind === 'tdoa' ? 'Possible region' : c.kind === 'tdoa_manual' ? 'Entered by hand' : 'Heuristic region, not a location';
    const radius = first ? geo.uncertainty_km : c.radius_km;
    g.addLayer(L.circle([c.lat, c.lon], {radius: radius * 1000, color, weight: 1.5, dashArray: first ? null : '6 6', fill: !geo.heatmap?.length, fillOpacity: .12})
      .bindTooltip(`${what}, ±${Math.round(radius)} km` + (geo.candidates.length > 1 ? `, ${Math.round(c.weight * 100)}% of probability` : '')));
    if (hasLoc || c.radius_km < 3000) { const d = c.radius_km / 111; bounds.push([Math.max(c.lat - d, -80), c.lon - d], [Math.min(c.lat + d, 80), c.lon + d]); }
  });
  if (hasLoc && geo.point_reliable)
    g.addLayer(L.marker([geo.lat, geo.lon], {icon: L.divIcon({className: '', html: '<div class="tx"></div>', iconSize: [26, 26]}), alt: 'Estimated transmitter location'})
      .bindTooltip(`${STATUS[geo.status]}: ${geo.lat}, ${geo.lon} ±${Math.round(geo.uncertainty_km)} km`));
  const byId = Object.fromEntries((geo.receivers || []).map(r => [r.id, r]));
  const used = (geo.receivers || []).filter(r => r.state === 'used' || r.state === 'collecting');
  for (const p of geo.tdoa || []) if (p.used && byId[p.a] && byId[p.b])
    g.addLayer(L.polyline([[byId[p.a].lat, byId[p.a].lon], [byId[p.b].lat, byId[p.b].lon]], {color: COLOR.used, weight: 1, opacity: .45})
      .bindTooltip(`Delay ${(p.tdoa_us / 1000).toFixed(3)} ms ±${p.sigma_us.toFixed(0)} µs, similarity ${Math.round(p.similarity * 100)}%`));
  used.forEach(r => bounds.push([r.lat, r.lon]));
  return {layer: g, bounds};
}

export function geoPanel(event, geo) {
  if (!geo) return [el('p', {class: 'verdict'}, 'Not calculated')];
  if (!done(geo)) return [el('p', {class: 'verdict status running'}, 'Calculating'), el('p', {class: 'sub'}, geo.stage_detail || geo.calculation_status)];
  const has = geo.lat != null, head = has ? STATUS[geo.status] : 'Transmitter location could not be determined';
  return [
    el('p', {class: 'verdict status ' + geo.status}, head),
    rows([
      ['Station', event.station || 'Unknown transmitter'], ['Frequency', khz(event.frequency_khz)], ['Detection time', utc(event.detected_at)],
      has && ['Estimated location', geo.location_name], has && [geo.point_reliable ? 'Coordinates' : 'Centre of area', el('span', {class: 'mono'}, `${geo.lat}, ${geo.lon}`)],
      has && ['Estimated uncertainty', `±${Math.round(geo.uncertainty_km)} km`],
      has && ['Confidence', geo.confidence == null ? 'Not rated' : `${geo.confidence}%`], ['Method', METHOD[geo.method]],
      geo.method !== 'TDOA_MANUAL' && ['Participating receivers', geo.receiver_count ?? 0],
      geo.method !== 'TDOA_MANUAL' && ['GPS synchronization', geo.gps_verified ? 'Verified' : 'Not verified'],
      geo.propagation?.note && ['Propagation conditions', geo.propagation.note], geo.propagation?.best_hypothesis && ['Best-fitting path', geo.propagation.best_hypothesis],
      ['Status', el('span', {class: 'status ' + geo.status}, STATUS[geo.status].toUpperCase())],
    ].filter(Boolean)),
    geo.reasons?.length ? el('ul', {class: 'notes'}, geo.reasons.map(r => el('li', {}, r))) : null,
  ];
}
export const geoLine = g => !g ? ['', 'Not calculated'] : !done(g) ? ['running', g.stage_detail || 'Calculating'] :
  [g.status, g.lat != null ? `${STATUS[g.status]}, ±${Math.round(g.uncertainty_km)} km` : 'Location not determined'];
