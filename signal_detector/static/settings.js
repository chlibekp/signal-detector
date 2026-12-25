import {$, el, get, live, send, shell} from './common.js';
await shell('settings');
live({});
const NAMES = {gps: 'GPS', tdoa: 'TDoA', rssi: 'RSSI', ssn: 'SSN'};
const label = k => { const s = k.replace(/_/g, ' ').replace(/\b(gps|tdoa|rssi|ssn)\b/g, m => NAMES[m]); return (s[0].toUpperCase() + s.slice(1)).replace(/ (km|s)$/, ' ($1)'); };
for (const [group, note] of [['geolocation', 'Settings saved. They apply to the next calculation.'], ['detector', 'Settings saved. They apply when a watch next connects.']]) {
  const {values, schema} = await get('/api/settings/' + group), form = $(group), msg = $(group + '-msg'), inputs = {};
  for (const [k, p] of Object.entries(schema)) {
    inputs[k] = p.type === 'boolean' ? el('input', {type: 'checkbox', id: k, checked: values[k]}) :
      p.enum ? el('select', {id: k}, p.enum.map(o => el('option', {value: o, selected: o === values[k]}, o === 'update' ? 'Update report' : 'Second message'))) :
      el('input', {type: 'number', id: k, value: values[k], min: p.minimum, max: p.maximum, step: p.type === 'integer' ? 1 : 'any', required: true});
    form.append(el('label', {for: k}, label(k), el('small', {}, p.description)), inputs[k]);
  }
  form.append(el('span'), el('button', {class: 'act'}, `Save ${group} settings`));
  form.addEventListener('submit', async e => {
    e.preventDefault();
    const body = Object.fromEntries(Object.entries(inputs).map(([k, i]) => [k, i.type === 'checkbox' ? i.checked : i.type === 'number' ? +i.value : i.value]));
    try { await send('PUT', '/api/settings/' + group, body); msg.textContent = note; } catch (err) { msg.textContent = 'Not saved: ' + err.message; }
  });
}
