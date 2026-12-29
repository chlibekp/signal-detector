import {$, el, fill, get, khz, live, send, shell} from './common.js';
await shell('monitor');
const STATE = {connecting: 'Connecting', learning: 'Learning normal state', listening: 'Listening', recording: 'Recording anomaly', retrying: 'Not connected', stopped: 'Stopped', waiting: 'Waiting'};
let watches = [], receivers = [];
const f = {
  frequency_khz: el('input', {type: 'number', step: 'any', min: 1, max: 32000, required: true}),
  mode: el('select', {}, ['usb', 'lsb', 'am', 'cw', 'nbfm'].map(m => el('option', {value: m}, m.toUpperCase()))),
  receiver_id: el('input', {list: 'rx', required: true, style: 'width:320px', placeholder: 'Type a place or host'}),
  label: el('input', {maxlength: 200}),
};
const options = el('datalist', {id: 'rx'});
$('form').append(el('label', {}, 'Frequency (kHz)', f.frequency_khz), el('label', {}, 'Mode', f.mode), el('label', {}, 'Receiver', f.receiver_id, options),
  el('label', {}, 'Station name (optional)', f.label), el('button', {class: 'act'}, 'Add watch'));
const act = fn => async () => { $('msg').textContent = ''; try { await fn(); await load(); } catch (e) { $('msg').textContent = e.message; } };
$('form').addEventListener('submit', e => {
  e.preventDefault();
  act(async () => {
    await send('POST', '/api/watches', {frequency_khz: +f.frequency_khz.value, mode: f.mode.value, receiver_id: f.receiver_id.value.trim(), label: f.label.value.trim() || null});
    f.receiver_id.value = '';
  })();
});
const cells = new Map();
let playing = null;  // {id, ws, ctx}
function stopAudio() {
  if (!playing) return;
  playing.ws.close(); playing.ctx.close(); playing = null;
}
function toggleAudio(id) {
  const same = playing?.id === id;
  stopAudio();
  if (!same) {
    const ctx = new AudioContext(), ws = new WebSocket(`${location.protocol === 'https:' ? 'wss' : 'ws'}://${location.host}/ws/listen/${id}`);
    let rate = 12000, next = 0;
    ws.binaryType = 'arraybuffer';
    ws.onmessage = ({data}) => {
      if (typeof data === 'string') { rate = +data; return; }
      const pcm = new Int16Array(data), buf = ctx.createBuffer(1, pcm.length, rate), out = buf.getChannelData(0);
      for (let i = 0; i < pcm.length; i++) out[i] = pcm[i] / 32768;
      const src = ctx.createBufferSource();
      src.buffer = buf; src.connect(ctx.destination);
      if (next < ctx.currentTime || next > ctx.currentTime + 2) next = ctx.currentTime + .3;  // start over after a gap or a backlog
      src.start(next); next += buf.duration;
    };
    playing = {id, ws, ctx};
  }
  draw();
}
const locate = id => act(async () => { location.href = '/events/' + (await send('POST', `/api/watches/${id}/locate`)).event_id; });
function status(id, s) {
  const c = cells.get(id);
  if (!c) return;
  // one line per receiver, in the same order in all three columns
  const list = s.receivers.length ? s.receivers : [s];
  const cls = r => 'status ' + (r.state === 'recording' ? 'APPROXIMATE' : r.state === 'learning' ? 'running' : '');
  fill(c.state, list.map(r => el('div', {class: cls(r)}, STATE[r.state] + (r.detail ? `: ${r.detail}` : ''),
    r.receiver_id && el('div', {class: 'sub'}, r.name || r.receiver_id))));
  fill(c.level, list.map(r => el('div', {}, r.level_dbm == null ? '\u00a0' : `${r.level_dbm.toFixed(0)} dBm`, r.receiver_id && el('div', {class: 'sub'}, '\u00a0'))));
  fill(c.score, list.map(r => el('div', {}, r.score == null ? '\u00a0' : `${r.score.toFixed(1)} (limit ${r.threshold})`, r.receiver_id && el('div', {class: 'sub'}, '\u00a0'))));
}
function draw() {
  cells.clear();
  if (!watches.length) return fill($('list'), el('p', {class: 'sub'}, 'Nothing is being monitored. Add a watch below.'));
  const body = watches.map(w => {
    const c = {state: el('div'), level: el('td', {class: 'n'}), score: el('td', {class: 'n'})};
    cells.set(w.id, c);
    return el('tr', {}, el('td', {}, el('b', {class: 'mono'}, khz(w.frequency_khz)), ` ${w.mode.toUpperCase()}`, w.label && el('div', {class: 'sub'}, w.label)),
      el('td', {}, receivers.find(r => r.id === w.receiver_id)?.name || w.receiver_id), el('td', {}, c.state), c.level, c.score,
      el('td', {}, el('div', {style: 'display:flex;gap:6px'}, el('button', {class: 'act', onclick: () => toggleAudio(w.id)}, playing?.id === w.id ? 'Mute' : 'Listen'), el('button', {class: 'act', onclick: locate(w.id)}, 'Locate'), el('button', {class: 'act', onclick: act(() => send('PATCH', '/api/watches/' + w.id, {enabled: !w.enabled}))}, w.enabled ? 'Stop' : 'Start'),
        el('button', {class: 'act', onclick: act(() => confirm(`Remove the watch on ${khz(w.frequency_khz)}? Its recordings are kept.`) && send('DELETE', '/api/watches/' + w.id))}, 'Remove'))));
  });
  fill($('list'), el('div', {class: 'scroll'}, el('table', {}, el('thead', {}, el('tr', {}, ['Frequency', 'Receiver', 'State'].map(t => el('th', {}, t)), el('th', {class: 'n'}, 'Level'), el('th', {class: 'n'}, 'Deviation'), el('th', {}, ''))), el('tbody', {}, body))));
  watches.forEach(w => status(w.id, w.status));
}
async function load() {
  [watches, receivers] = await Promise.all([get('/api/watches'), get('/api/receivers')]);
  fill(options, receivers.filter(r => r.available && r.ext_api > 0 && r.users_max - r.users > 1).sort((a, b) => (a.country || '').localeCompare(b.country || ''))
    .map(r => el('option', {value: r.id}, `${r.country || ''} ${r.location} (${r.users}/${r.users_max} users)`)));
  draw();
}
live({watch: s => status(s.id, s), receivers: load}, load);
await load();
