import {$, KIND, el, fill, get, send, shell, live, makeMap, receiverLayer, geoLayer, geoPanel, geoLine, khz, utc, rows, done} from './common.js';
await shell('');
const id = +location.pathname.split('/').pop(), root = $('root');
let ev, receivers = [], shown = null, map, layers = [];
const audio = el('div');
const panel = el('div'), hist = el('div'), detail = el('div'), actions = el('div'), manual = el('div'), msg = el('p', {class: 'sub', role: 'status'});

try { [ev, receivers] = await Promise.all([get('/api/events/' + id), get('/api/receivers')]); }
catch (e) { fill(root, el('h1', {class: 'title'}, 'Event not found'), el('p', {}, e.message)); throw e; }
document.title = `${khz(ev.frequency_khz)}, event ${id}`;
fill(root,
  el('h1', {class: 'title'}, `${khz(ev.frequency_khz)} ${ev.mode.toUpperCase()}`),
  el('div', {class: 'sub'}, `Event ${id}, detected ${utc(ev.detected_at)}` + (ev.receiver ? ` at ${ev.receiver.name}` : '')),
  el('p', {}, [KIND[ev.kind] || ev.kind, ev.description].filter(Boolean).join('. ')),
  el('div', {class: 'card', style: 'margin-top:16px'}, el('h2', {}, 'Recording'),
    audio),
  el('div', {class: 'cols'}, el('div', {class: 'card'}, el('h2', {}, 'Transmitter geolocation'), panel, actions, msg),
    el('div', {class: 'card'}, el('div', {class: 'map'}, el('div', {id: 'map'})))),
  manual, detail, el('div', {class: 'card'}, el('h2', {}, 'Calculation history'), hist));
map = await makeMap('map', ev.receiver ? [ev.receiver.lat, ev.receiver.lon] : [48, 12], 4);

const name = rid => receivers.find(r => r.id === rid)?.name || rid;
const table = (head, body) => el('div', {class: 'scroll'}, el('table', {}, el('thead', {}, el('tr', {}, head.map(([t, n]) => el('th', {class: n && 'n'}, t)))),
  el('tbody', {}, body.map(r => el('tr', {}, r.map((c, i) => el('td', {class: head[i][1] && 'n'}, c ?? '')))))));
const run = f => async () => { msg.textContent = ''; try { await f(); await reload(true); } catch (e) { msg.textContent = e.message; } };

let audioState;
function drawAudio() {
  if (audioState === (audioState = ev.recording_state || 'none')) return;  // do not restart playback on every update
  fill(audio, ev.recording_state === 'recording' ? el('p', {class: 'status running'}, 'Recording in progress') :
    ev.has_recording ? el('audio', {controls: true, preload: 'metadata', src: `/api/events/${id}/recording`}) : el('p', {class: 'sub'}, 'No recording was supplied with this event.'));
}
function draw() {
  drawAudio();
  const g = ev.geolocations.find(x => x.id === shown) || ev.geolocations[0], busy = ev.geolocations.some(x => !done(x));
  fill(panel, geoPanel(ev, g));
  fill(actions, el('div', {style: 'display:flex;gap:8px;flex-wrap:wrap;margin-top:14px'},
    el('button', {class: 'act', disabled: busy, onclick: run(() => send('POST', `/api/events/${id}/geolocate`))}, 'Sample again now'),
    ev.geolocations.some(x => x.tdoa) && el('button', {class: 'act', disabled: busy, onclick: run(() => send('POST', `/api/events/${id}/geolocate?recompute=true`))}, 'Recompute from stored IQ')));
  layers.forEach(l => l.remove());
  layers = [receiverLayer(receivers, g, true).addTo(map)];
  if (g) {
    const {layer, bounds} = geoLayer(g, receivers);
    layers.push(layer.addTo(map));
    if (bounds.length) map.fitBounds(bounds, {padding: [20, 20], maxZoom: 7});
  }
  fill(hist, ev.geolocations.length ? ev.geolocations.map(x => {
    const [cls, text] = geoLine(x);
    return el('button', {class: 'item', 'aria-pressed': String(x === g), onclick: () => { shown = x.id; draw(); }}, el('div', {class: 'row'}, el('b', {}, '#' + x.id), el('span', {class: 'sub'}, utc(x.created_at))), el('div', {class: 'status ' + cls}, text));
  }) : el('p', {class: 'sub'}, 'No calculation has been started.'));
  const st = {used: 'Used in TDoA', matched: 'Same signal', sampled: 'Sampled', collecting: 'Collecting', rejected: 'Rejected'};
  fill(detail, g?.receivers?.length > 0 && el('div', {class: 'card'}, el('h2', {}, 'Receivers contacted'),
    table([['Receiver'], ['Result'], ['RSSI', 1], ['SNR', 1], ['Residual', 1], ['Reason']], g.receivers.map(r => [name(r.id), st[r.state], r.rssi_dbm == null ? '' : `${r.rssi_dbm.toFixed(0)} dBm`,
      r.snr_db == null ? '' : `${r.snr_db.toFixed(0)} dB`, r.residual_us == null ? '' : `${r.residual_us.toFixed(0)} µs`, r.note]))),
    g?.tdoa?.length > 0 && el('div', {class: 'card'}, el('h2', {}, 'Time differences of arrival'),
      table([['Receiver pair'], ['Delay', 1], ['Error', 1], ['Similarity', 1], ['Used'], ['Reason']], g.tdoa.map(p => [`${name(p.a)} / ${name(p.b)}`, `${(p.tdoa_us / 1000).toFixed(3)} ms`,
        `±${p.sigma_us.toFixed(0)} µs`, `${Math.round(p.similarity * 100)}%`, p.used ? 'Yes' : 'No', p.note]))));
  const p = g?.manual_plan;
  if (!p) return fill(manual);
  const f = {lat: el('input', {type: 'number', step: 'any', min: -90, max: 90, required: true}), lon: el('input', {type: 'number', step: 'any', min: -180, max: 180, required: true}), uncertainty_km: el('input', {type: 'number', step: 'any', min: 1, required: true})};
  fill(manual, el('div', {class: 'card'}, el('h2', {}, 'Manual TDoA'), el('p', {}, 'Automatic geolocation gave no location. You can run the KiwiSDR TDoA extension yourself with the receivers prepared below.'),
    el('ol', {}, p.steps.map(s => el('li', {}, s))), el('p', {}, el('a', {href: p.url, target: '_blank', rel: 'noopener noreferrer'}, `Open KiwiSDR TDoA with ${p.receivers.length} receivers`)),
    el('form', {class: 'inline', onsubmit: e => { e.preventDefault(); run(() => send('POST', `/api/geolocations/${g.id}/manual-result`, Object.fromEntries(Object.entries(f).map(([k, i]) => [k, +i.value]))))(); }},
      el('label', {}, 'Latitude', f.lat), el('label', {}, 'Longitude', f.lon), el('label', {}, 'Uncertainty (km)', f.uncertainty_km), el('button', {class: 'act'}, 'Save manual result'))));
}
async function reload(latest) { ev = await get('/api/events/' + id); if (latest) shown = null; draw(); }
live({event_update: e => e.id === id && reload(), geolocation: g => g.event_id === id && reload()}, reload);
draw();
