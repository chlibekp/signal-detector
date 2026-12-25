import {$, el, fill, get, shell, live, makeMap, receiverLayer, geoLayer, geoPanel, geoLine, khz, utc, done} from './common.js';
await shell('tracking');
const map = await makeMap('map', [48, 12], 4);
let receivers = [], events = [], latest = new Map(), selected = null, geo = null, rxLayer, gLayer, fitted = null, token = 0;

async function load() {
  const [r, e, g] = await Promise.all([get('/api/receivers'), get('/api/events?limit=200'), get('/api/geolocations?limit=1000')]);
  receivers = r; events = e; latest = new Map();
  for (const x of g) if (!latest.has(x.event_id)) latest.set(x.event_id, x);
  const want = +new URLSearchParams(location.search).get('event');
  if (selected == null) selected = events.find(x => x.id === want)?.id ?? events[0]?.id ?? null;
  await show();
}
function list() {
  fill($('list'), events.length ? events.map(e => {
    const [cls, text] = geoLine(latest.get(e.id));
    return el('button', {class: 'item', 'aria-pressed': String(e.id === selected), onclick: () => { selected = e.id; history.replaceState(null, '', '?event=' + e.id); show(); }},
      el('div', {class: 'row'}, el('b', {}, khz(e.frequency_khz)), el('span', {class: 'sub'}, utc(e.detected_at, false))),
      el('div', {class: 'status ' + cls}, text));
  }) : el('div', {class: 'empty'}, 'No events yet. Detected anomalies appear here as they arrive.'));
}
async function show() {
  const t = ++token;
  list();
  const ev = events.find(e => e.id === selected), row = latest.get(selected);
  const full = row && await get('/api/geolocations/' + row.id);
  if (t !== token) return;
  geo = full; draw(ev);
}
function draw(ev) {
  rxLayer?.remove(); gLayer?.remove();
  rxLayer = receiverLayer(receivers, geo, geo && done(geo)).addTo(map);
  if (!ev) return fill($('panel'), el('p', {class: 'sub'}, 'No event selected.'));
  fill($('panel'), geoPanel(ev, geo));
  fill($('extra'), el('div', {class: 'block'}, el('a', {href: '/events/' + ev.id}, 'Open recording and full report')));
  if (!geo) return;
  const {layer, bounds} = geoLayer(geo, receivers);
  gLayer = layer.addTo(map);
  const key = geo.id + geo.calculation_status;
  if (bounds.length && fitted !== key) { fitted = key; map.fitBounds(bounds, {padding: [40, 40], maxZoom: 7}); }
}
live({
  event: e => { events.unshift(e); selected = e.id; show(); },
  geolocation: g => { latest.set(g.event_id, g); g.event_id === selected ? show() : list(); },
  receivers: async () => { receivers = await get('/api/receivers'); draw(events.find(e => e.id === selected)); },
}, load);
await load();
