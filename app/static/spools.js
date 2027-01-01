// The Spools page: what rfid.html doesn't have by itself. 20 spools a page, and around one spool its label, its place, and
// archive, restore and delete. rfid.html keeps the list, the color box and everything about tags, for both pages.
const full = (() => {
  const SIZES = ['40x30', '50x30'], el = id => document.getElementById(id);
  let size = SIZES[0], st = null, places = [], open = new Set(), pushed = false, cams = [], stamp = Date.now(), typing = false, busy = false;
  try { const v = localStorage.getItem('labelSize'); if (SIZES.includes(v)) size = v; } catch (e) {}
  const me = () => byId(one), urlId = () => +new URLSearchParams(location.search).get('id') || null;
  const short = s => `#${s.id} ${s.brand} ${s.name}`.trim();
  const pname = p => p.alias || p.name;

  function build() {
    document.body.classList.add('full');
    const wrap = (title, ...nodes) => { const d = document.createElement('section'); d.className = 'panel'; d.innerHTML = `<h3>${title}</h3>`; d.append(...nodes); return d; };
    const div = id => { const d = document.createElement('div'); d.id = id; return d; };
    const left = document.createElement('div'), right = document.createElement('div'), to = document.querySelector('#one .to');
    const label = wrap('Label', div('lab')), tag = wrap('RFID tag', to, div('pc')), place = wrap('Location', div('slotScan'), div('where')), end = wrap('Used up or a mistake?', div('end'));
    label.id = 'pLabel'; tag.id = 'pTag'; place.id = 'pPlace'; end.id = 'pEnd'; end.firstChild.id = 'endT';
    const ed = document.createElement('details'); ed.id = 'pEd'; ed.className = 'panel';
    ed.innerHTML = '<summary>Temperatures and weight<small id="edSum"></small></summary><form id="ed" novalidate></form>';
    left.append(el('box'), ed, label, tag); right.append(place, end);
    el('other').textContent = '‹ Back to the list';
    el('one').prepend(el('other')); el('one').append(left, right);
    el('q').placeholder = 'Search brand, type, color, location, number';
    el('arch').hidden = false;
    const finders = div('finders'), list = div('camList'), slot = div('camSlot');
    finders.innerHTML = '<button id="scan" class="pri"></button>'; el('q').after(finders, list);
    el('slotScan').innerHTML = '<button id="scanSlot"></button>'; el('slotScan').append(slot);
    const camera = (host, btn, idle, hint, f) => {
      let last = {text: '', t: 0}, reading = false;
      const c = Camera(host, {hint, paused: () => reading, changed: on => { el(btn).textContent = on ? 'Stop camera' : idle; }, found: async text => {
        if (text === last.text && Date.now() - last.t < 15000) return;       // the same label, still in view
        last = {text, t: Date.now()}; reading = true;
        try { const wrong = await f(await api('/api/resolve', {text}), text); if (wrong) c.say(wrong); } catch (e) { c.say(e.message); } finally { reading = false; }
      }});
      el(btn).onclick = () => { const on = c.on; stop(); if (!on) c.start(); };
      cams.push(c); c.stop();
    };
    camera(list, 'scan', 'Scan QR code', 'Point at a spool label, yours or a 3DFP one. The spool opens by itself.', scanned);
    camera(slot, 'scanSlot', 'Scan slot label', `Point at the slot's label. You confirm the move next.`, scannedSlot);
    document.addEventListener('visibilitychange', () => { if (document.hidden) camsOff(); });
  }
  const camsOff = () => cams.forEach(c => c.stop()), buzz = () => { if (navigator.vibrate) navigator.vibrate(30); };

  // ---- a label read by the camera. What comes back is shown under the picture, and the camera stays on.
  async function scanned(r, text) {
    let id = r.kind === 'spool' ? r.spool.id : r.archived_id;
    if (r.kind === 'slot') {
      await fresh();
      const p = st.printers.find(p => p.name === r.printer), x = p.slots[r.index];
      if (!x.spool) return x.conflict ? `Several spools are in ${spot(p, x)}: search for the one you want.` : `${spot(p, x)} is empty.`;
      id = x.spool.id;
    }
    if (r.kind === 'choose') { stop(); buzz(); if (full.archived) await setArchived(false); el('q').value = ''; full.only = r.spools.map(s => s.id); page = 0; globalThis.render(); say('ok', r.message); return; }
    if (!id) return r.kind === 'tdfp' ? `3DFP label ${r.code} isn't linked to a spool yet. Link it on the 3DFP tab.` : r.error || 'Not a spool or slot label: ' + text.slice(0, 60);
    buzz(); stop();
    if (!byId(id)) await load();                                             // new since the page was opened
    if (!byId(id)) await setArchived(!full.archived);
    if (byId(id)) choose(id); else say('err', `Spool #${id} isn't in Spoolman.`);
  }
  async function scannedSlot(r) {
    if (r.kind !== 'slot') return r.kind === 'unknown' && !r.archived_id ? r.error || 'Not a slot label.' : `That's a spool label. Scan the slot's own label.`;
    buzz(); camsOff(); await toSlot(r.key);
  }

  // ---- drawing
  function drawLabel(s) {
    const u = ext => `/labels/spool/${s.id}.${ext}?size=${size}`;
    el('lab').innerHTML = `<div class="lab"><img src="${u('png')}&v=${stamp}" alt="Label of spool ${s.id}"><div class="seg" role="group" aria-label="Label size">${SIZES.map(x =>
      `<button data-size="${x}" aria-pressed="${x === size}">${x.replace('x', ' × ')} mm</button>`).join('')}</div></div>
      <div class="three"><a class="pri" href="${u('aml')}" download>AML</a><a href="${u('png')}&download=1" download>PNG</a><a href="${u('pdf')}&download=1" download>PDF</a></div>`;
  }
  // ---- temperatures and weight. Open when the nozzle or bed is missing, or when Edit Spool led here.
  const nums = text => (String(text).match(/\d+/g) || []).map(Number), pair = text => { const n = nums(text); return n.length ? [n[0], n[1] ?? n[0]] : ['', '']; };
  let edKey = '', edId = null, edit = false;
  function drawEdit(s) {
    const key = JSON.stringify([s.id, s.nozzle, s.bed, s.remaining, s.same_filament]);
    if (edId !== s.id) { el('pEd').open = edit || !s.nozzle || !s.bed; edit = false; }
    if (key === edKey && edId === s.id) return;                              // what is being typed stays
    edKey = key; edId = s.id;
    el('edSum').textContent = [s.nozzle && s.nozzle.replace('°C', ' °C'), s.bed && s.bed.replace('°C', ' °C'), s.remaining != null && s.remaining + ' g'].filter(Boolean).join(' · ');
    const box = (id, v, name) => `<input id="${id}" type="text" inputmode="numeric" maxlength="6" autocomplete="off" value="${v}" aria-label="${name}">`;
    const range = (k, name, v) => `<div class="ed"><span>${name}</span><span>${box(k + '1', v[0], name + ' from')}<i>to</i>${box(k + '2', v[1], name + ' to')}</span><i>°C</i></div>`;
    el('ed').innerHTML = range('edN', 'Nozzle', pair(s.nozzle)) + range('edB', 'Bed', pair(s.bed)) +
      `<div class="ed"><span>Weight left</span>${box('edW', s.remaining ?? '', 'Weight left')}<i>g</i></div>
      <p class="hint">${s.same_filament ? `Temperatures belong to the filament, so they also change for the ${s.same_filament} other spool${s.same_filament === 1 ? '' : 's'} of it. ` : ''}The weight is the filament left on this spool, without the empty spool.</p><button class="pri">Save</button>`;
  }
  async function save() {
    const s = me(), body = {}, num = (id, name) => { const t = el(id).value.trim(); if (t && !/^\d+$/.test(t)) throw new Error(`${name}: use whole numbers`); return t === '' ? null : +t; };
    for (const [key, id, name] of [['nozzle', 'edN', 'Nozzle'], ['bed', 'edB', 'Bed']]) {
      const a = num(id + '1', name), b = num(id + '2', name), v = a === null && b === null ? null : [a ?? b, b ?? a], was = nums(s[key]).length ? pair(s[key]) : null;
      if (JSON.stringify(v && [...v].sort((x, y) => x - y)) !== JSON.stringify(was)) body[key] = v;
    }
    const w = num('edW', 'Weight left');
    if (w !== s.remaining) { if (w === null) throw new Error('Weight left: type a number, or 0 if it\'s empty'); body.weight = w; }
    if (!Object.keys(body).length) return say('ok', 'Nothing changed.');
    await act(`/api/spools/${s.id}/edit`, body, r => { stamp = Date.now(); edKey = ''; globalThis.render(); say('ok', ['✓ Saved', r.note].filter(Boolean).join('; ')); });
  }
  function drawPc(s) {
    const t = !app && tag(s);
    el('pc').innerHTML = app ? '' : `<p class="hint" style="margin:10px 0 0">Reading and writing tags needs the SpoolSwitch app on an Android phone.</p>` +
      (t && kind === 'qidi' ? `<div class="pc"><code>${t.data}</code><button data-pc="copy">Copy hex</button><button data-pc="mct">.mct file</button></div>` : '');
  }
  function drawPlace(s) {
    if (!st) { el('where').innerHTML = '<p class="hint">Loading…</p>'; return; }
    const shelf = places.find(p => p.toLowerCase() === s.location.toLowerCase());
    el('where').innerHTML = `<p class="hint">Now at: ${esc(s.location || 'no location')}</p>` + st.printers.map(p => {
      const n = p.slots.filter(x => x.spool).length, on = open.has(p.name);
      return `<button class="pr" data-p="${esc(p.name)}" aria-expanded="${on}"><span>${esc(pname(p))}</span><small>${n} of ${p.slots.length} loaded</small></button>` +
        (on ? `<div class="slots">${p.slots.map(x => `<button data-slot="${esc(x.key)}"${x.external ? ' class="wide"' : ''}${x.spool && x.spool.id === s.id ? ' aria-current="true"' : ''}
          aria-label="${esc(spot(p, x))}, ${x.spool ? esc(x.spool.label) : 'empty'}">${esc(x.label)}<small>${x.spool ? esc(name(x.spool)) : 'empty'}</small></button>`).join('')}</div>` : '');
    }).join('') + `<select id="place" aria-label="Shelf or other place"><option value="">Shelf or other place…</option>${places.map(p =>
      `<option${p === shelf ? ' selected' : ''}>${esc(p)}</option>`).join('')}<option value="+">New location…</option></select>` +
      (typing ? '<form class="new" id="newF"><input id="newL" maxlength="64" placeholder="Name of the location" aria-label="New location"><button>Move</button></form>' : '');
  }
  const name = x => (byId(x.id) || {}).name || x.label;
  function drawEnd(s) {
    el('endT').textContent = s.archived ? 'Archived' : 'Used up or a mistake?';
    el('end').innerHTML = `<div class="two"><button data-end="${s.archived ? 'restore' : 'archive'}">${s.archived ? 'Restore' : 'Archive'}</button><button class="del" data-end="delete">Delete</button></div>`;
  }
  let drawn = '';
  function render(s) {
    document.body.classList.toggle('findy', !s);
    el('one').classList.toggle('on', !!s);
    el('acts').hidden = !app || full.archived;
    el('finders').classList.toggle('both', !!app && !full.archived);
    if (!s) { el('finders').append(el('acts')); drawn = ''; if (!one) edId = null; if (!one && urlId()) { history.replaceState(null, '', '/spools'); pushed = false; } if (!job) el('read').textContent = 'Read a tag'; return; }
    el('pTag').append(el('acts'));
    for (const id of ['pEd', 'pLabel', 'pTag', 'pPlace']) el(id).hidden = s.archived;
    const key = [s.id, size, stamp].join();
    if (!s.archived && key !== drawn) { drawLabel(s); drawn = key; }       // not on every redraw: the picture would blink
    if (!s.archived) drawEdit(s);
    drawPc(s); drawPlace(s); drawEnd(s);
  }
  const count = list => (el('arch').textContent = full.archived ? 'Show active' : 'Show archived',
    `${many(list)}${full.archived ? ' archived' : ''}${list.length ? ', newest first' : ''}`);
  function pager(n) {
    const pages = Math.ceil(n / PAGE);
    el('pager').hidden = pages < 2; el('pageNo').textContent = `Page ${page + 1} of ${pages}`;
    el('prev').disabled = !page; el('next').disabled = page >= pages - 1;
  }

  // ---- one spool has its own address, so the phone's back button goes to the list
  function opened(id) {
    typing = false; stamp = Date.now();
    if (urlId() !== id) { history[urlId() ? 'replaceState' : 'pushState'](null, '', '/spools?id=' + id); pushed = true; }
    fresh().catch(e => say('err', e.message));
  }
  function stop() { camsOff(); if (job) { app.cancel(); job = null; } unknownUid = null; say('', ''); }
  function back() {
    stop();
    if (pushed) { pushed = false; history.back(); } else { one = null; globalThis.render(); }
    return true;
  }
  async function show(id) {                        // also finds an archived one
    one = id;                                      // keeps the address while the list loads
    if (id && !byId(id)) { await setArchived(!full.archived); if (!byId(id)) { await setArchived(false); say('err', `Spool #${id} isn't in Spoolman.`); id = null; } }
    one = id; typing = false; globalThis.render();
    if (id) fresh().catch(e => say('err', e.message));
  }
  window.addEventListener('popstate', () => { stop(); pushed = false; show(urlId()).catch(e => say('err', e.message)); });
  async function setArchived(on) { full.archived = on; full.only = null; page = 0; await load(); }

  // ---- places
  async function fresh() {
    const [a, b] = await Promise.all([api('/api/state'), api('/api/locations')]);
    st = a; places = b.locations; if (me()) globalThis.render();
  }
  async function act(path, body, done) {
    if (busy) return; busy = true;
    try { const r = await api(path, body); await Promise.all([load(), fresh()]); done(r); }
    catch (e) { say('err', e.message); await Promise.all([load(), fresh()]).catch(() => {}); }
    finally { busy = false; }
  }
  function moved(r) {
    typing = false; globalThis.render(); say('ok', '✓ ' + r.summary);
    if (!r.history_id) return;
    const b = document.createElement('button'); b.textContent = 'Undo';
    b.onclick = () => act('/api/undo', {history_id: r.history_id}, u => say('ok', '✓ ' + u.summary));
    el('res').prepend(b);
  }
  const spot = (p, x) => `${pname(p)}, ${x.external ? 'external holder' : 'slot ' + x.label}`;
  const using = s => { const p = st.printers.find(p => p.slots.some(x => x.active && x.spool && x.spool.id === s.id)); return p ? ` ${pname(p)} has it loaded to print right now.` : ''; };
  async function toSlot(key) {
    await fresh();                                 // who is in the slot now, not when the page was opened
    const s = me(), p = st.printers.find(p => p.slots.some(x => x.key === key)), x = p.slots.find(x => x.key === key), where = `${spot(p, x)}`;
    if (x.spool && x.spool.id === s.id && !x.conflict) return say('ok', `It's already in ${where}.`);
    const inSlot = st.printers.some(p => p.slots.some(y => y.spool && y.spool.id === s.id));
    const park = st.park_location.toLowerCase() !== 'previous' ? st.park_location : inSlot || !s.location ? 'Shelf' : s.location;
    ask(`Move to ${where}?`, `${short(s)} goes from ${s.location || 'no location'} to ${where}.` +
      (x.spool && x.spool.id !== s.id ? ` ${byId(x.spool.id) ? short(byId(x.spool.id)) : x.spool.label}, which is there now, moves to ${park}.${using(x.spool)}` : '') + using(s),
      [['Dismiss'], ['Make change', () => act('/api/switch', {slot: key, spool_id: s.id}, moved), 'pri']]);
  }
  function toPlace(to) {
    const s = me(); to = to.trim();
    if (!to || to === s.location) return;
    ask(`Move to ${to}?`, `${short(s)} goes from ${s.location || 'no location'} to ${to}.` + using(s),
      [['Dismiss', () => globalThis.render()], ['Make change', () => act(`/api/spools/${s.id}/location`, {location: to}, moved), 'pri']]);
  }
  async function end(what) {
    await fresh();
    const s = me(), slot = st.printers.some(p => p.slots.some(x => x.spool && x.spool.id === s.id)) ? ' It comes out of its printer slot.' : '', tell = r => r.tdfp ? `; ${r.tdfp}` : '';
    const leave = text => { back(); setTimeout(() => say('ok', text), 150); };
    if (what === 'archive') ask('Archive this spool?', `${short(s)} is archived in Spoolman${s.code ? ' and set to 0 g (Empty) in 3DFP' : ''}. You can restore it later.${slot}${using(s)}`,
      [['Dismiss'], ['Archive', () => act(`/api/spools/${s.id}/archive`, {}, r => leave(`✓ ${short(s)} archived${tell(r)}`)), 'pri']]);
    if (what === 'restore') ask('Restore this spool?', `${short(s)} goes back to your active spools${s.remaining == null ? '' : ` with ${s.remaining} g`}${s.code ? ', in 3DFP too' : ''}.`,
      [['Dismiss'], ['Restore', () => act(`/api/spools/${s.id}/restore`, {}, r => leave(`✓ ${short(s)} restored${tell(r)}`)), 'pri']]);
    if (what === 'delete') ask('Delete for good?', `${short(s)} is removed from Spoolman${s.code ? ' and from 3DFP' : ''}. This can't be undone.${slot}${using(s)}`,
      [['Dismiss'], ['Delete', () => act(`/api/spools/${s.id}/delete`, {}, r => leave(`✓ ${short(s)} deleted${tell(r)}`)), 'danger']]);
  }

  // ---- QIDI tag data on a computer. The file is built here, with its name set, so nothing turns it into .mct.txt.
  async function pc(b) {
    const s = me(), t = tag(s);
    if (b.dataset.pc === 'mct') {
      const r = await fetch(`/tags/spool/${s.id}.mct?value=${t.value}`);
      if (!r.ok) throw new Error('Could not make the file');
      const a = document.createElement('a'); a.href = URL.createObjectURL(new Blob([await r.text()], {type: 'application/octet-stream'})); a.download = `spool-${s.id}-${t.value}.mct`;
      document.body.append(a); a.click(); a.remove(); setTimeout(() => URL.revokeObjectURL(a.href), 10000); return;
    }
    let ok = true;
    try { await navigator.clipboard.writeText(t.data); } catch (e) {
      const ta = document.createElement('textarea'); ta.value = t.data; ta.style.position = 'fixed'; document.body.append(ta); ta.select();
      try { ok = document.execCommand('copy'); } catch (err) { ok = false; } ta.remove();
    }
    b.textContent = ok ? 'Copied ✓' : 'Copy failed'; setTimeout(() => b.textContent = 'Copy hex', 1500);
  }

  async function start() {
    build();
    const on = (id, type, f) => el(id).addEventListener(type, e => Promise.resolve(f(e)).catch(err => say('err', err.message)));
    el('read').addEventListener('click', camsOff);
    on('prev', 'click', () => { page--; globalThis.render(); scrollTo(0, 0); });
    on('next', 'click', () => { page++; globalThis.render(); scrollTo(0, 0); });
    on('arch', 'click', () => { stop(); return setArchived(!full.archived); });
    on('lab', 'click', e => { const b = e.target.closest('[data-size]'); if (!b) return; size = b.dataset.size;
      try { localStorage.setItem('labelSize', size); } catch (err) {} globalThis.render(); });
    on('pc', 'click', e => { const b = e.target.closest('[data-pc]'); if (b) return pc(b); });
    on('where', 'click', e => { const p = e.target.closest('[data-p]'), x = e.target.closest('[data-slot]');
      if (p) { const n = p.dataset.p; open.has(n) ? open.delete(n) : open.add(n); globalThis.render(); }
      if (x) return toSlot(x.dataset.slot); });
    on('where', 'change', e => { if (e.target.id !== 'place') return; typing = e.target.value === '+';
      if (typing) { globalThis.render(); el('place').value = '+'; el('newL').focus(); } else toPlace(e.target.value); });
    on('ed', 'submit', e => { e.preventDefault(); return save(); });
    on('where', 'submit', e => { e.preventDefault(); toPlace(el('newL').value); });
    on('end', 'click', e => { const b = e.target.closest('[data-end]'); if (b) return end(b.dataset.end); });
    el('ask').addEventListener('cancel', () => setTimeout(() => globalThis.render()));       // Esc is Dismiss: the picker goes back too
    const id = one = urlId();
    edit = new URLSearchParams(location.search).has('edit');
    await load();
    if (id) await show(id);
    if (id && new URLSearchParams(location.search).has('edit') && me()) el('pEd').scrollIntoView({block: 'center'});
  }
  return {archived: false, only: null, start, render, count, pager, opened, back};
})();
