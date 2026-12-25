import {$, KIND, el, fill, get, shell, live, makeMap, receiverLayer, geoLine, khz, utc, rows, STATUS, COLOR, config} from './common.js';
await shell('overview');
const map = await makeMap('map', [30, 10], 2);
let receivers = [], events = [], geos = [], monitors = [];
const defs = {receivers: 'KiwiSDR network', monitors: 'Monitored frequencies', density: 'Detection density', anomalies: 'Recent anomalies', estimates: 'Transmitter estimates'};
const layers = Object.fromEntries(Object.keys(defs).map(k => [k, L.layerGroup().addTo(map)]));
fill($('layers'), Object.entries(defs).map(([k, t]) => el('label', {},
  el('input', {type: 'checkbox', checked: true, onchange: e => e.target.checked ? layers[k].addTo(map) : layers[k].remove()}), t)),
  el('div', {class: 'sub'}, 'Anomalies are drawn at the receiver that heard them.'));
const open = id => () => { location.href = '/events/' + id; };

function draw() {
  const rx = new Map(receivers.map(r => [r.id, r]));
  Object.values(layers).forEach(l => l.clearLayers());
  layers.receivers.addLayer(receiverLayer(receivers, null, true));
  const at = new Map();
  for (const e of events) if (rx.has(e.receiver_id)) at.set(e.receiver_id, [...(at.get(e.receiver_id) || []), e]);
  const peak = Math.max(1, ...[...at.values()].map(v => v.length));
  for (const [id, list] of at) {
    const r = rx.get(id);
    layers.density.addLayer(L.circleMarker([r.lat, r.lon], {radius: 12 + 28 * Math.sqrt(list.length / peak), stroke: false, fillColor: '#5cc8c2', fillOpacity: .22, interactive: false}));
    const e = list[0];
    layers.anomalies.addLayer(L.circleMarker([r.lat, r.lon], {radius: 6, color: '#fff', weight: 1.5, fillColor: '#5cc8c2', fillOpacity: 1})
      .bindTooltip(`${list.length} event(s) heard here, latest ${khz(e.frequency_khz)} at ${utc(e.detected_at)}`).on('click', open(e.id)));
  }
  for (const m of monitors) if (rx.has(m.receiver_id)) {
    const r = rx.get(m.receiver_id);
    layers.monitors.addLayer(L.circleMarker([r.lat, r.lon], {radius: 10, color: COLOR.collecting, weight: 2, fill: false}).bindTooltip(`Monitoring ${khz(m.frequency_khz)} ${m.mode.toUpperCase()}`));
  }
  const seen = new Set();
  for (const g of geos) if (g.lat != null && !seen.has(g.event_id)) {  // newest calculation per event
    seen.add(g.event_id);
    const color = g.status === 'APPROXIMATE' ? COLOR.orange : COLOR.red;
    const tip = `${khz(g.frequency_khz)}: ${STATUS[g.status]}, ±${Math.round(g.uncertainty_km)} km` + (g.confidence == null ? '' : `, confidence ${g.confidence}%`);
    layers.estimates.addLayer(L.circle([g.lat, g.lon], {radius: g.uncertainty_km * 1000, color, weight: 1, fillOpacity: .05 + .25 * (g.confidence ?? 20) / 100}).bindTooltip(tip).on('click', open(g.event_id)));
    if (g.point_reliable) layers.estimates.addLayer(L.circleMarker([g.lat, g.lon], {radius: 4, color, weight: 2, fillOpacity: 1}).bindTooltip(tip).on('click', open(g.event_id)));
  }
  panels();
}
function panels() {
  const n = f => receivers.filter(f).length, day = Date.now() / 1000 - 86400;
  const stat = (v, t) => el('div', {}, el('b', {}, v), el('span', {class: 'sub'}, t));
  fill($('stats'), stat(n(r => r.available), 'receivers online'), stat(n(r => r.available && r.gps_sync), 'GPS synchronised'),
    stat(n(r => r.available && r.gps_sync && r.tdoa_capable && r.ext_api > 0), 'usable for TDoA'), stat(events.filter(e => e.detected_at > day).length, 'anomalies in 24 h'));
  if (config.directory?.error && !receivers.length) $('stats').append(el('div', {class: 'sub'}, 'The receiver directory could not be loaded.'));
  fill($('monitors'), monitors.length ? rows(monitors.map(m => [khz(m.frequency_khz), `${m.label || m.receiver_id} (${m.mode.toUpperCase()})`])) : el('div', {class: 'sub'}, 'No monitor has reported in the last 3 minutes.'));
  const latest = new Map();
  for (const g of geos) if (!latest.has(g.event_id)) latest.set(g.event_id, g);
  fill($('events'), events.length ? events.slice(0, 40).map(e => {
    const [cls, text] = geoLine(latest.get(e.id));
    return el('a', {class: 'item', href: '/events/' + e.id}, el('div', {class: 'row'}, el('b', {}, khz(e.frequency_khz)), el('span', {class: 'sub'}, utc(e.detected_at))), el('div', {}, KIND[e.kind] || e.kind), el('div', {class: 'status ' + cls}, text));
  }) : el('div', {class: 'empty'}, 'No anomalies recorded yet.'));
}
async function load() {
  [receivers, events, geos, monitors] = await Promise.all([get('/api/receivers'), get('/api/events?limit=1000'), get('/api/geolocations?limit=1000'), get('/api/monitors')]);
  draw();
}
live({
  event: e => { events.unshift(e); draw(); },
  geolocation: g => { const i = geos.findIndex(x => x.id === g.id); i < 0 ? geos.unshift(g) : geos[i] = g; draw(); },
  monitor: async () => { monitors = await get('/api/monitors'); draw(); },
  receivers: async () => { receivers = await get('/api/receivers'); draw(); },
}, load);
setInterval(async () => { monitors = await get('/api/monitors'); panels(); }, 60000);
await load();
