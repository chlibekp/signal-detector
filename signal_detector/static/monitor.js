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
function status(id, s) {
  const c = cells.get(id);
  if (!c) return;
  c.state.className = 'status ' + (s.state === 'recording' ? 'APPROXIMATE' : s.state === 'learning' ? 'running' : '');
  c.state.textContent = STATE[s.state] + (s.detail ? `: ${s.detail}` : '');
  c.level.textContent = s.level_dbm == null ? '' : `${s.level_dbm.toFixed(0)} dBm`;
  c.score.textContent = s.score == null ? '' : `${s.score.toFixed(1)} (limit ${s.threshold})`;
}
function draw() {
  cells.clear();
  if (!watches.length) return fill($('list'), el('p', {class: 'sub'}, 'Nothing is being monitored. Add a watch below.'));
  const body = watches.map(w => {
    const c = {state: el('span'), level: el('td', {class: 'n'}), score: el('td', {class: 'n'})};
    cells.set(w.id, c);
    return el('tr', {}, el('td', {}, el('b', {class: 'mono'}, khz(w.frequency_khz)), ` ${w.mode.toUpperCase()}`, w.label && el('div', {class: 'sub'}, w.label)),
      el('td', {}, receivers.find(r => r.id === w.receiver_id)?.name || w.receiver_id), el('td', {}, c.state), c.level, c.score,
      el('td', {}, el('div', {style: 'display:flex;gap:6px'}, el('button', {class: 'act', onclick: act(() => send('PATCH', '/api/watches/' + w.id, {enabled: !w.enabled}))}, w.enabled ? 'Stop' : 'Start'),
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
