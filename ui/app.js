// PolarDraw page. Talks to plotter/session.py: through pywebview in the desktop window (its URL ends in
// #desktop), or else over HTTP, when served by `app.py --browser`.
'use strict';
const $ = id => document.getElementById(id);
const el = (tag, cls) => { const e = document.createElement(tag); if (cls) e.className = cls; return e; };
const HTTP = location.hash !== '#desktop';
let api = null;

/* ---------- bridge ---------- */
function connectBridge() {
  return new Promise(resolve => {
    if (HTTP) {
      api = new Proxy({}, {
        get: (_, name) => (...args) => fetch('/api/' + String(name), { method: 'POST', body: JSON.stringify(args) })
          .then(r => r.json()),
      });
      const poll = () => fetch('/events').then(r => r.json()).then(list => list.forEach(onPy))
        .catch(() => {}).finally(() => setTimeout(poll, 300));
      poll();
      return resolve();
    }
    const go = () => { api = window.pywebview.api; resolve(); };
    if (window.pywebview && window.pywebview.api && window.pywebview.api.init) go();
    else window.addEventListener('pywebviewready', go, { once: true });
  });
}
window.onPy = onPy;

/* ---------- state ---------- */
const state = {
  settings: {}, defaults: {}, conn: {}, drawing: null, kind: null,
  sel: null,  // id of the selected drawing: the Drawing and Placement settings are its own
  clip: null, // id of the drawing copied with Ctrl+C
  result: null, status: { conn: 'off' }, ports: [],
  paperAt: null, // centre of the paper outline on the bed, once dragged; else the middle of the bed
};
let seq = 0;

/* ---------- small helpers ---------- */
function fmtTime(sec) {
  sec = Math.round(sec);
  const h = Math.floor(sec / 3600), m = Math.floor(sec % 3600 / 60), s = sec % 60;
  return h ? `${h} h ${String(m).padStart(2, '0')} min` : m ? `${m} min ${String(s).padStart(2, '0')} s` : `${s} s`;
}
const num = v => (Math.round(v * 100) / 100).toString();
let statusTimer = 0;
function say(msg, ms = 5000) {
  $('status').textContent = msg; clearTimeout(statusTimer);
  if (ms) statusTimer = setTimeout(() => { $('status').textContent = ''; }, ms);
}
function log(msg) {
  const t = new Date().toTimeString().slice(0, 8), line = el('div');
  line.append(Object.assign(el('b'), { textContent: t + ' ' }), msg);
  const box = $('log'); box.append(line); box.scrollTop = box.scrollHeight;
}
function ask(title, body, ok = 'OK') {
  const d = $('modal');
  $('mTitle').textContent = title; $('mBody').textContent = body; $('mOk').textContent = ok;
  return new Promise(resolve => {
    const done = v => { d.close(); $('mOk').onclick = $('mCancel').onclick = d.oncancel = null; resolve(v); };
    $('mOk').onclick = () => done(true); $('mCancel').onclick = () => done(false);
    d.oncancel = e => { e.preventDefault(); done(false); };
    d.showModal(); $('mOk').focus();
  });
}
async function call(name, ...args) {
  const r = await api[name](...args);
  if (r && r.error) { say(r.error, Math.max(5000, r.error.length * 60)); log(r.error); } // long ones stay longer
  return r;
}

/* ---------- see-through dropdown (from Attractor Plotter's controls.js) ---------- */
function enhanceSelect(sel) {
  const wrap = el('div', 'dd'), btn = el('button', 'ddBtn'), list = el('ul', 'ddList');
  btn.type = 'button'; btn.setAttribute('aria-haspopup', 'listbox'); btn.setAttribute('aria-expanded', 'false');
  list.setAttribute('role', 'listbox'); list.hidden = true;
  sel.parentNode.insertBefore(wrap, sel); wrap.append(btn, list, sel); sel.classList.add('ddNative');
  let hi = -1;
  const items = () => [...list.children];
  const mark = () => items().forEach((li, i) => { li.setAttribute('aria-selected', i === sel.selectedIndex); li.classList.toggle('hi', i === hi); });
  const refresh = () => {
    list.textContent = '';
    [...sel.options].forEach((o, i) => { const li = el('li'); li.setAttribute('role', 'option'); li.textContent = o.textContent; li.dataset.i = i; list.append(li); });
    const o = sel.options[sel.selectedIndex]; btn.textContent = o ? o.textContent : ''; mark();
  };
  const close = () => { list.hidden = true; btn.setAttribute('aria-expanded', 'false'); };
  const open = () => {
    refresh(); hi = sel.selectedIndex; mark(); list.hidden = false; btn.setAttribute('aria-expanded', 'true');
    list.classList.remove('up'); if (list.getBoundingClientRect().bottom > innerHeight - 8) list.classList.add('up');
  };
  const choose = i => { close(); if (i >= 0 && i !== sel.selectedIndex) { sel.selectedIndex = i; sel.dispatchEvent(new Event('change', { bubbles: true })); } refresh(); btn.focus(); };
  btn.addEventListener('click', () => list.hidden ? open() : close());
  list.addEventListener('click', e => { const li = e.target.closest('li'); if (li) choose(+li.dataset.i); });
  list.addEventListener('pointermove', e => { const li = e.target.closest('li'); if (li && +li.dataset.i !== hi) { hi = +li.dataset.i; mark(); } });
  btn.addEventListener('keydown', e => {
    const n = sel.options.length;
    if (e.key === 'Escape' && !list.hidden) { close(); e.preventDefault(); }
    else if (e.key === 'ArrowDown' || e.key === 'ArrowUp') { e.preventDefault(); if (list.hidden) open(); else { hi = Math.max(0, Math.min(n - 1, hi + (e.key === 'ArrowDown' ? 1 : -1))); mark(); } }
    else if ((e.key === 'Enter' || e.key === ' ') && !list.hidden) { e.preventDefault(); choose(hi); }
    else if (e.key === 'Tab') close();
  });
  document.addEventListener('pointerdown', e => { if (!wrap.contains(e.target)) close(); });
  sel._refresh = refresh;
  refresh();
}

/* ---------- form <-> settings ---------- */
const keyed = () => [...document.querySelectorAll('[data-key]')];
function fillForm(s) {
  keyed().forEach(inp => {
    const v = s[inp.dataset.key];
    if (v === undefined) return;
    if (inp.type === 'checkbox') inp.checked = !!v;
    else if (inp.type === 'number') inp.value = num(v);
    else inp.value = v;
    inp.classList.remove('bad');
  });
  $('scale').value = s.scale;
  syncCenter();
}
function readForm() {
  const out = {};
  let ok = true;
  keyed().forEach(inp => {
    const k = inp.dataset.key;
    if (inp.type === 'checkbox') out[k] = inp.checked;
    else if (inp.type === 'number') {
      const v = parseFloat(inp.value.replace(',', '.'));
      const bad = !isFinite(v) || (inp.min !== '' && v < +inp.min);
      inp.classList.toggle('bad', bad);
      if (bad) ok = false; else out[k] = v;
    } else out[k] = inp.value;
  });
  return ok ? out : null;
}
function syncCenter() {
  const c = document.querySelector('[data-key="center"]').checked;
  $('ox').disabled = $('oy').disabled = c;
}

let updTimer = 0;
function scheduleUpdate(delay = 120) { clearTimeout(updTimer); updTimer = setTimeout(update, delay); }
async function update(extra = {}) {
  const s = readForm();
  if (!s) { say('Some values are not valid numbers.'); return; }
  const my = ++seq;
  const r = await api.update(s, extra.layers || null, extra.includeFill ?? null);
  if (my !== seq || !r) return;
  state.settings = { ...state.settings, ...s };
  state.result = r;
  if (r.sel !== undefined) state.sel = r.sel;
  render();
}

/* ---------- files ---------- */
async function loadFile(file) {
  if (!file) return;
  say('Reading ' + file.name + '…', 0);
  const text = await file.text();
  const r = await call('load_text', file.name, text);
  if (r && r.kind === 'svg') remember(file.name, text);
  await applyLoaded(r);
}
async function applyLoaded(r) {
  if (!r || r.error) return;
  showSelected(r);
  say(r.fitted ? 'The page is larger than the board: scaled to fit.' : r.count > 1 ? `Added ${r.name}: ${r.count} drawings on the board.` : 'Loaded ' + r.name + '.');
  await update();
}
// The selected drawing's name, layers and settings in the left panel. r: from load_text, select, remove, duplicate.
const OPEN_TEXT = {};
function showSelected(r) {
  state.kind = r.kind; state.drawing = r.drawing; state.sel = r.id;
  fillForm(r.settings);
  state.settings = { ...state.settings, ...r.settings };
  const d = r.drawing;
  $('fileName').textContent = r.name || OPEN_TEXT.name;
  $('fileInfo').textContent = r.kind === 'gcode' ? 'G-code, sent as is'
    : d ? `${num(d.page[0])} × ${num(d.page[1])} mm page` + (r.count > 1 ? ` · ${r.count} drawings, this one selected` : '')
    : OPEN_TEXT.info;
  buildLayers();
}
// Select, remove or copy a drawing: the server answers with the selected one and the new plan.
async function itemCall(name, id) {
  const my = ++seq; clearTimeout(updTimer);
  const r = await call(name, id);
  if (!r || r.error) return r;
  showSelected(r);
  if (my === seq) { state.result = r.result; render(); }
  return r;
}
const selectItem = id => itemCall('select', id);
async function removeSelected() {
  const it = selItem(); if (!it) return;
  const r = await itemCall('remove', it.id);
  if (r && !r.error) say(`Removed ${r.removed}.` + (r.count ? '' : ' The board is empty.'));
}
async function pasteCopy() {
  if (state.clip === null) return;
  const r = await itemCall('duplicate', state.clip);
  if (r && !r.error) { state.clip = r.id; say(`Pasted a copy of ${r.name}. Drag it into place.`); }
}

/* ---------- recent SVGs, kept in the browser's storage ---------- */
const RECENT_KEY = 'polardraw.recent', RECENT_MAX = 8, RECENT_CHARS = 500000; // larger files are not kept
function recentList() {
  try {
    const v = JSON.parse(localStorage.getItem(RECENT_KEY));
    return Array.isArray(v) ? v.filter(x => x && typeof x.name === 'string' && typeof x.text === 'string') : [];
  } catch (e) { return []; }
}
function remember(name, text) {
  if (text.length > RECENT_CHARS) return;
  let list = [{ name, text }, ...recentList().filter(x => !(x.name === name && x.text === text))].slice(0, RECENT_MAX);
  while (list.length) { // the storage is full: drop the oldest
    try { localStorage.setItem(RECENT_KEY, JSON.stringify(list)); break; } catch (e) { list = list.slice(0, -1); }
  }
  buildRecent();
}
function buildRecent() {
  const box = $('recent'), list = recentList(); box.textContent = '';
  $('recentBox').hidden = !list.length;
  list.forEach(x => {
    const b = el('button', 'thumb'), img = el('img'), cap = el('span');
    b.type = 'button'; b.title = `Add ${x.name} to the board`;
    img.alt = ''; img.draggable = false; img.decoding = 'async';
    img.src = 'data:image/svg+xml;charset=utf-8,' + encodeURIComponent(x.text); // an image: its scripts never run
    cap.textContent = x.name;
    b.append(img, cap);
    b.addEventListener('click', async () => {
      const r = await call('load_text', x.name, x.text);
      if (r && !r.error) { remember(x.name, x.text); await applyLoaded(r); }
    });
    box.append(b);
  });
}

/* ---------- a chime when the plot waits: the next drawing, or a pen change ---------- */
let audio = null;
function unlockAudio() { // browsers play sound only once the page has been clicked
  try {
    audio = audio || new (window.AudioContext || window.webkitAudioContext)();
    if (audio.state === 'suspended') audio.resume();
  } catch (e) { audio = null; }
}
function chime() {
  unlockAudio();
  if (!audio) return;
  const t = audio.currentTime;
  [[880, 0], [1174.66, .14], [1760, .28]].forEach(([f, d]) => {
    const o = audio.createOscillator(), g = audio.createGain();
    o.type = 'sine'; o.frequency.value = f;
    g.gain.setValueAtTime(0, t + d);
    g.gain.linearRampToValueAtTime(.22, t + d + .012);
    g.gain.exponentialRampToValueAtTime(.0005, t + d + 1.4);
    o.connect(g).connect(audio.destination);
    o.start(t + d); o.stop(t + d + 1.5);
  });
}
function buildLayers() {
  const box = $('layers'); box.textContent = '';
  const d = state.drawing;
  $('fillRow').hidden = true;
  $('placeSec').style.opacity = state.kind === 'gcode' ? .4 : '';
  $('placeSec').inert = state.kind === 'gcode';
  $('drawingHint').textContent = state.kind === 'gcode'
    ? 'G-code files are sent unchanged, in machine coordinates (origin in the middle): placement and pen settings do not apply. The preview counts the pen as down after an M280 nearer the down angle.'
    : '';
  $('penChangeRow').hidden = !(d && d.layers.length > 1);
  if (!d) return;
  if (!d.layers.length) { $('drawingHint').textContent = 'No drawable shapes in this file.'; return; }
  d.layers.forEach(L => {
    const row = el('label', 'layer'), ck = el('input'), sw = el('i', 'sw'), name = el('span'), n = el('span', 'n');
    ck.type = 'checkbox'; ck.checked = L.on;
    sw.style.background = L.color || 'var(--ink)';
    name.textContent = L.name; n.textContent = L.count.toLocaleString('en-US');
    ck.addEventListener('change', () => { L.on = ck.checked; syncFillRow(); update({ layers: { [L.key]: ck.checked } }); });
    row.append(ck, sw, name, n); box.append(row);
  });
  $('includeFill').checked = d.include_fill;
  syncFillRow();
}
function syncFillRow() { // offer fill-only shapes only when a layer that is on has some
  const d = state.drawing, n = d ? d.layers.filter(L => L.on).reduce((a, L) => a + L.fill, 0) : 0;
  $('fillRow').hidden = !n;
  $('fillText').textContent = `Draw outlines of ${n} fill-only shape${n > 1 ? 's' : ''}`;
}

/* ---------- preview ---------- */
const cv = $('cv'), ctx = cv.getContext('2d');
function css(name) { return getComputedStyle(document.documentElement).getPropertyValue(name).trim(); }
function render() { drawPreview(); renderStats(); renderButtons(); $('centerPaper').disabled = !$('paper').value || !state.paperAt; }

// Paper outline, to help place the sheet. It stays where it is on the bed (centred to start, state.paperAt is its
// centre once dragged) and the drawing is moved over it. Sizes in mm, width along X (left to right) and height
// along Y (front to back), as the preview shows them.
const PAPERS = {};
[['A0', 841, 1189], ['A1', 594, 841], ['A2', 420, 594], ['A3', 297, 420], ['A4', 210, 297]].forEach(([n, w, h]) => {
  PAPERS[n.toLowerCase() + 'p'] = [n, w, h]; PAPERS[n.toLowerCase() + 'l'] = [n, h, w];
});
function bedSize() { const r = state.result; return r ? r.board : [state.settings.board_w || 1336, state.settings.board_h || 2000]; }
// The band under the motors that Centre and Fit keep clear (as usable() in gcode.py), in mm; 0 for none.
function topBand() {
  const t = +state.settings.top_clearance || 0, h = bedSize()[1];
  return state.kind === 'gcode' ? 0 : Math.min(Math.max(t, 0), h * 0.9);
}
function paperRect() {
  const p = PAPERS[$('paper').value];
  if (!p) return null;
  const [name, w, h] = p, bed = bedSize();
  let [cx, cy] = state.paperAt || [bed[0] / 2, bed[1] / 2];
  if (drag && drag.what === 'paper') { cx += drag.dx; cy += drag.dy; }
  return { name, x: cx - w / 2, y: cy - h / 2, w, h };
}

// The drawings on the board (r.items: id, name, page, strokes, travels). A G-code file is one, with no id or page.
const itemsOf = r => (r && r.items) || [];
function selItem() { return itemsOf(state.result).find(it => it.id !== null && it.id === state.sel) || null; }
function itemAt(p) { // the drawing under the pointer: the selected one first, then the last drawn on top
  if (state.kind === 'gcode') return null;
  const s = selItem();
  if (s && s.page && inside(p, ...s.page)) return s;
  const items = itemsOf(state.result);
  for (let i = items.length - 1; i >= 0; i--) if (items[i].page && inside(p, ...items[i].page)) return items[i];
  return null;
}

// Dragging on the preview: a drawing (inside its page) or the paper. Offsets in mm.
let drag = null, view = null;
const toBed = e => { const b = cv.getBoundingClientRect(); return [(e.clientX - b.left - view.ox) / view.k, (view.oy - (e.clientY - b.top)) / view.k]; };
const inside = (p, x, y, w, h) => p[0] >= x && p[0] <= x + w && p[1] >= y && p[1] <= y + h;
// The corner of the drawing's page under the pointer, as [fx, fy]: 0 for the left or bottom side, 1 for the right or
// top. Dragging it resizes the drawing, the opposite corner staying put.
const HANDLE_PX = 8;
function cornerAt(p) {
  const it = selItem();
  if (!it || !it.page || state.kind === 'gcode') return null;
  const [x, y, w, h] = it.page, tol = HANDLE_PX / view.k;
  for (const fx of [0, 1]) for (const fy of [0, 1]) {
    if (Math.abs(p[0] - (x + fx * w)) <= tol && Math.abs(p[1] - (y + fy * h)) <= tol) return [fx, fy];
  }
  return null;
}
const cornerCursor = c => c[0] === c[1] ? 'nesw-resize' : 'nwse-resize'; // y up: bottom-left and top-right share one
function grabbable(p) {
  if (cornerAt(p)) return 'corner';
  if (itemAt(p)) return 'drawing';
  const pr = paperRect();
  if (pr && inside(p, pr.x, pr.y, pr.w, pr.h)) return 'paper';
  return null;
}

// Snapping, one axis at a time, so a corner snaps when both do: the near edge, middle and far edge of what is dragged
// meet the same edge or middle of the targets. All are [start, size] in mm. Returns the new start and where the
// guide line goes, or null when nothing is within `tol`.
function snapAxis(start, size, targets, tol) {
  let best = null;
  targets.forEach(([s, n]) => [0, .5, 1].forEach(f => {
    const at = s + f * n, pos = at - f * size, d = Math.abs(pos - start);
    if (d <= tol && (!best || d < best.d - 1e-6)) best = { pos, at, d };
  }));
  return best;
}
const SNAP_PX = 8, DRAG_PX = 3; // reach of a snap, and how far the pointer moves before a press is a drag
function snapTargets() {
  const bed = bedSize(), sel = selItem();
  const other = drag.what === 'paper' ? (sel && sel.page ? { x: sel.page[0], y: sel.page[1], w: sel.page[2], h: sel.page[3] } : null)
    : paperRect();
  const tx = [[0, bed[0]]], ty = [[0, bed[1]]];
  const band = topBand(); if (band && drag.what !== 'paper') ty.push([0, bed[1] - band]); // the band's lower edge
  if (drag.what !== 'paper') { // the other drawings, to line up with
    itemsOf(state.result).forEach(it => { if (it.page && it.id !== drag.id) { tx.unshift([it.page[0], it.page[2]]); ty.unshift([it.page[1], it.page[3]]); } });
  }
  if (other) { tx.unshift([other.x, other.w]); ty.unshift([other.y, other.h]); }
  return [tx, ty];
}
// Resizing from a corner: the opposite corner stays put. Free in both directions, or with keep (Shift) in the page's
// proportions. The dragged corner snaps as a move does; with keep, along the side that leads.
function resizeTo(p, keep) {
  const [x, y, w, h] = drag.base, [fx, fy] = drag.corner;
  const ax = fx ? x : x + w, ay = fy ? y : y + h; // the corner that stays
  const sideX = fx ? 1 : -1, sideY = fy ? 1 : -1;
  const MIN = 1; // mm
  let cx = p[0] + drag.grip[0], cy = p[1] + drag.grip[1];
  const [tx, ty] = snapTargets(), tol = SNAP_PX / view.k;
  let gx = null, gy = null;
  const snap = (v, targets) => { const s = snapAxis(v, 0, targets, tol); return s ? [s.pos, s.at] : [half(v), null]; };
  let nw, nh;
  if (keep) {
    const byX = Math.max(MIN, (cx - ax) * sideX) / w >= Math.max(MIN, (cy - ay) * sideY) / h;
    if (byX) { [cx, gx] = snap(cx, tx); nw = Math.max(MIN, (cx - ax) * sideX); nh = nw * h / w; }
    else { [cy, gy] = snap(cy, ty); nh = Math.max(MIN, (cy - ay) * sideY); nw = nh * w / h; }
  } else {
    [cx, gx] = snap(cx, tx); [cy, gy] = snap(cy, ty);
    nw = Math.max(MIN, (cx - ax) * sideX); nh = Math.max(MIN, (cy - ay) * sideY);
  }
  drag.rect = [fx ? ax : ax - nw, fy ? ay : ay - nh, nw, nh];
  drag.guides = [gx, gy];
}
function dragTo(p, free) {
  const [x, y, w, h] = drag.base;
  const mx = p[0] - drag.start[0], my = p[1] - drag.start[1];
  if (!drag.moved && Math.hypot(mx, my) * view.k < DRAG_PX) return;
  drag.moved = true;
  if (drag.what === 'corner') { resizeTo(p, free); return; }
  const [tx, ty] = snapTargets(), tol = free ? -1 : SNAP_PX / view.k;
  const sx = snapAxis(x + mx, w, tx, tol), sy = snapAxis(y + my, h, ty, tol);
  drag.dx = (sx ? sx.pos : half(x + mx)) - x; drag.dy = (sy ? sy.pos : half(y + my)) - y;
  drag.rect = [x + drag.dx, y + drag.dy, w, h];
  drag.guides = [sx ? sx.at : null, sy ? sy.at : null];
}
// Where a drawing is while it is moved or resized: board x -> x * sx + tx, y -> y * sy + ty
const SAME = { sx: 1, tx: 0, sy: 1, ty: 0 };
function drawingMap(it) {
  if (!drag || !drag.rect || (drag.what !== 'drawing' && drag.what !== 'corner') || !it || it.id !== drag.id) return SAME;
  const [x, y, w, h] = drag.base, [nx, ny, nw, nh] = drag.rect;
  const sx = nw / w, sy = nh / h;
  return { sx, tx: nx - x * sx, sy, ty: ny - y * sy };
}

function drawPreview() {
  const r = state.result, rect = $('bench').getBoundingClientRect(), dpr = devicePixelRatio || 1;
  cv.width = Math.max(1, Math.round(rect.width * dpr)); cv.height = Math.max(1, Math.round(rect.height * dpr));
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  ctx.clearRect(0, 0, rect.width, rect.height);
  const ink = css('--ink'), line = css('--line'), muted = css('--muted');
  const bed = bedSize();
  // the view fits the bed, and the paper where it hangs over the bed; kept still while dragging
  const paper = paperRect();
  const x0 = paper ? Math.min(0, paper.x) : 0, x1 = paper ? Math.max(bed[0], paper.x + paper.w) : bed[0];
  const y0 = paper ? Math.min(0, paper.y) : 0, y1 = paper ? Math.max(bed[1], paper.y + paper.h) : bed[1];
  if (!drag) {
    const pad = 28, k = Math.min((rect.width - 2 * pad) / (x1 - x0), (rect.height - 2 * pad - 16) / (y1 - y0));
    if (!(k > 0)) return;
    view = { k, ox: rect.width / 2 - (x0 + x1) / 2 * k, oy: (rect.height - 16) / 2 + (y0 + y1) / 2 * k, y0 };
  }
  const { k, ox, oy } = view;
  const X = x => ox + x * k, Y = y => oy - y * k;

  // centre lines of a sheet or page, dash-dot as on a technical drawing
  const centreLines = (x, y, w, h, color, alpha) => {
    ctx.strokeStyle = color; ctx.globalAlpha = alpha; ctx.lineWidth = 1; ctx.setLineDash([10, 4, 2, 4]); ctx.beginPath();
    ctx.moveTo(X(x + w / 2), Y(y)); ctx.lineTo(X(x + w / 2), Y(y + h));
    ctx.moveTo(X(x), Y(y + h / 2)); ctx.lineTo(X(x + w), Y(y + h / 2));
    ctx.stroke(); ctx.setLineDash([]); ctx.globalAlpha = 1;
  };

  // board: a faint plate with a grid, 100 mm on a large board
  ctx.fillStyle = ink + '08'; // ink at 3% opacity
  ctx.fillRect(X(0), Y(bed[1]), bed[0] * k, bed[1] * k);
  ctx.strokeStyle = line; ctx.lineWidth = 1;
  ctx.beginPath();
  const g = Math.max(bed[0], bed[1]) > 800 ? 100 : 50;
  for (let v = g; v < bed[0]; v += g) { ctx.moveTo(Math.round(X(v)) + .5, Y(0)); ctx.lineTo(Math.round(X(v)) + .5, Y(bed[1])); }
  for (let v = g; v < bed[1]; v += g) { ctx.moveTo(X(0), Math.round(Y(v)) + .5); ctx.lineTo(X(bed[0]), Math.round(Y(v)) + .5); }
  ctx.setLineDash([1, 4]); ctx.stroke(); ctx.setLineDash([]);
  const band = topBand();
  if (band) { // the band under the motors, kept clear: hatched, its lower edge dashed
    const top = Y(bed[1]), bottom = Y(bed[1] - band), left = X(0), w = bed[0] * k, h = bottom - top;
    ctx.save(); ctx.beginPath(); ctx.rect(left, top, w, h); ctx.clip();
    ctx.strokeStyle = muted; ctx.globalAlpha = .35; ctx.beginPath();
    for (let d = 0; d < w + h; d += 8) { ctx.moveTo(left + d, top); ctx.lineTo(left + d - h, top + h); }
    ctx.stroke(); ctx.restore();
    ctx.strokeStyle = muted; ctx.setLineDash([4, 4]); ctx.beginPath();
    ctx.moveTo(left, Math.round(bottom) + .5); ctx.lineTo(left + w, Math.round(bottom) + .5); ctx.stroke(); ctx.setLineDash([]);
  }
  ctx.strokeStyle = r && r.oob ? css('--danger') : line;
  ctx.strokeRect(Math.round(X(0)) + .5, Math.round(Y(bed[1])) + .5, Math.round(bed[0] * k), Math.round(bed[1] * k));
  ctx.fillStyle = muted; ctx.font = '500 11px ' + css('--mono');
  ctx.textAlign = 'center'; ctx.textBaseline = 'top';
  const below = Y(view.y0) + 7; // under the board, or under the paper where it hangs below it
  ctx.fillText(`${num(bed[0])} × ${num(bed[1])} mm`, X(bed[0] / 2), below);
  ctx.textAlign = 'left'; ctx.fillText(`X${num(-bed[0] / 2)} Y${num(-bed[1] / 2)}`, X(0), below);
  ctx.textAlign = 'right'; ctx.fillText(`X${num(bed[0] / 2)}`, X(bed[0]), below);
  // the motors, at the top corners of the drawing area
  ctx.fillStyle = muted;
  [0, bed[0]].forEach(x => { ctx.beginPath(); ctx.arc(X(x), Y(bed[1]), 4, 0, 2 * Math.PI); ctx.fill(); });

  if (paper) { // the sheet: faintly filled, solid edge, named in its corner
    const px = X(paper.x), py = Y(paper.y + paper.h), pw = paper.w * k, ph = paper.h * k;
    ctx.fillStyle = '#ffffff08'; ctx.fillRect(px, py, pw, ph);
    ctx.strokeStyle = ink; ctx.globalAlpha = .5; ctx.lineWidth = 1.5;
    ctx.strokeRect(px, py, pw, ph);
    ctx.globalAlpha = .75; ctx.fillStyle = ink; ctx.textAlign = 'left'; ctx.textBaseline = 'top';
    ctx.fillText(`${paper.name} ${paper.w} × ${paper.h}`, px + 6, py + 5);
    ctx.globalAlpha = 1; ctx.lineWidth = 1;
    if ($('paperLines').checked) centreLines(paper.x, paper.y, paper.w, paper.h, ink, .45);
  }

  const items = itemsOf(r);
  if (!items.length || items.every(it => !it.strokes.length && !it.page)) {
    ctx.fillStyle = muted; ctx.textAlign = 'center'; ctx.textBaseline = 'middle'; ctx.font = '400 14px ' + css('--sans');
    ctx.fillText(state.kind ? 'Nothing to draw' : 'Drop an SVG here', X(bed[0] / 2), Y(bed[1] / 2));
    placeSelBox(null);
    drawPen();
    drawGuides();
    return;
  }
  const on = state.drawing ? state.drawing.layers.filter(L => L.on) : [];
  const selColor = on.length === 1 && on[0].color && on[0].color.toLowerCase() !== '#000000' && on[0].color.toLowerCase() !== '#000' ? on[0].color : ink;
  let selPg = null;
  items.forEach(it => {
    const dm = drawingMap(it), sel = it.id !== null && it.id === state.sel;
    const XD = x => X(x * dm.sx + dm.tx), YD = y => Y(y * dm.sy + dm.ty);
    // the page where it is now: [x, y, w, h]
    const pg = it.page && [it.page[0] * dm.sx + dm.tx, it.page[1] * dm.sy + dm.ty, it.page[2] * dm.sx, it.page[3] * dm.sy];
    if (sel) selPg = pg;
    if (pg && $('showPage').checked) { // the page, dashed
      ctx.strokeStyle = muted; ctx.globalAlpha = .7; ctx.setLineDash([4, 4]);
      ctx.strokeRect(X(pg[0]), Y(pg[1] + pg[3]), pg[2] * k, pg[3] * k);
      ctx.setLineDash([]); ctx.globalAlpha = 1;
    }
    if (pg && $('pageLines').checked) centreLines(...pg, muted, .9);
    if (pg && sel) { // corner handles, to resize
      ctx.fillStyle = css('--accent');
      [0, 1].forEach(fx => [0, 1].forEach(fy => ctx.fillRect(X(pg[0] + fx * pg[2]) - 3, Y(pg[1] + fy * pg[3]) - 3, 6, 6)));
    }
    if ($('showTravel').checked && it.travels.length) {
      ctx.strokeStyle = muted; ctx.globalAlpha = .6; ctx.setLineDash([2, 3]); ctx.beginPath();
      it.travels.forEach(t => { ctx.moveTo(XD(t[0]), YD(t[1])); ctx.lineTo(XD(t[2]), YD(t[3])); });
      ctx.stroke(); ctx.setLineDash([]); ctx.globalAlpha = 1;
    }
    ctx.strokeStyle = sel || items.length === 1 ? selColor : ink;
    ctx.lineWidth = 1; ctx.lineJoin = ctx.lineCap = 'round';
    ctx.beginPath();
    it.strokes.forEach(s => { ctx.moveTo(XD(s[0]), YD(s[1])); for (let i = 2; i < s.length; i += 2) ctx.lineTo(XD(s[i]), YD(s[i + 1])); });
    ctx.stroke();
  });
  placeSelBox(selPg && items.length > 1 ? [X(selPg[0]), Y(selPg[1] + selPg[3]), selPg[2] * k, selPg[3] * k] : null);
  drawPen();
  drawGuides();

  function drawPen() { // where the plot is: the belts from the motors to the pen
    const j = state.status.job;
    if (!j || !j.pos || !['running', 'pausing', 'paused', 'stopping'].includes(j.state)) return;
    const [px, py] = j.pos;
    ctx.strokeStyle = muted; ctx.globalAlpha = .5; ctx.lineWidth = 1; ctx.beginPath();
    ctx.moveTo(X(0), Y(bed[1])); ctx.lineTo(X(px), Y(py)); ctx.lineTo(X(bed[0]), Y(bed[1])); ctx.stroke();
    ctx.globalAlpha = 1; ctx.fillStyle = css('--accent'); ctx.beginPath(); ctx.arc(X(px), Y(py), 4, 0, 2 * Math.PI); ctx.fill();
  }

  function drawGuides() { // what the dragged sheet or page is snapped to, across the whole preview
    if (!drag || !drag.guides) return;
    const [gx, gy] = drag.guides;
    ctx.strokeStyle = css('--danger'); ctx.lineWidth = 1; ctx.beginPath();
    if (gx !== null) { ctx.moveTo(X(gx), 0); ctx.lineTo(X(gx), rect.height); }
    if (gy !== null) { ctx.moveTo(0, Y(gy)); ctx.lineTo(rect.width, Y(gy)); }
    ctx.stroke();
  }
}
new ResizeObserver(() => requestAnimationFrame(drawPreview)).observe($('bench'));
// The selected drawing's frame, over the canvas: a glow and a gleam running round it (app.css .selBox). Shown when
// there are several drawings to choose from. rect: [left, top, width, height] in CSS pixels, or null.
function placeSelBox(rect) {
  const b = $('selBox');
  b.hidden = !rect;
  if (!rect) return;
  const pad = 3;
  Object.assign(b.style, { left: rect[0] - pad + 'px', top: rect[1] - pad + 'px', width: rect[2] + 2 * pad + 'px', height: rect[3] + 2 * pad + 'px' });
}

// drag to move: the drawing sets the page corner (and turns off centring), the paper its own position. It snaps,
// or moves in 0.5 mm steps; Shift moves freely.
const half = v => Math.round(v * 2) / 2;
cv.addEventListener('pointerdown', e => {
  if (e.button !== 0 || !view) return;
  const p = toBed(e), what = grabbable(p);
  if (!what) return;
  const pr = paperRect(), it = what === 'corner' ? selItem() : what === 'drawing' ? itemAt(p) : null;
  drag = { what, start: p, dx: 0, dy: 0, moved: false, guides: null, rect: null, id: it ? it.id : null, ready: null,
    base: what === 'paper' ? [pr.x, pr.y, pr.w, pr.h] : [...it.page] };
  if (it && it.id !== state.sel) drag.ready = selectItem(it.id); // a click selects; a drag moves it as well
  if (what === 'corner') {
    const [x, y, w, h] = drag.base;
    drag.corner = cornerAt(p);
    drag.grip = [x + drag.corner[0] * w - p[0], y + drag.corner[1] * h - p[1]]; // pointer to corner
  }
  cv.setPointerCapture(e.pointerId); cv.style.cursor = what === 'corner' ? cornerCursor(drag.corner) : 'grabbing';
  e.preventDefault();
});
cv.addEventListener('pointermove', e => {
  if (!view) return;
  const p = toBed(e);
  if (!drag) { cv.style.cursor = hoverCursor(p); return; }
  dragTo(p, e.shiftKey);
  drawPreview(); renderStats();
});
function hoverCursor(p) {
  const c = cornerAt(p);
  return c ? cornerCursor(c) : grabbable(p) ? 'grab' : '';
}
async function endDrag(e, cancel) {
  if (!drag) return;
  const d = drag; drag = null;
  cv.style.cursor = view ? hoverCursor(toBed(e)) : '';
  if (d.ready) await d.ready; // the form must be the dragged drawing's before it changes
  if (d.id !== null && d.id !== state.sel) { render(); return; } // it could not be selected
  if (d.what === 'corner') { if (!cancel && d.rect) endResize(d); else render(); return; }
  if (cancel || (!d.dx && !d.dy)) { render(); return; }
  if (d.what === 'paper') {
    const bed = bedSize(), [cx, cy] = state.paperAt || [bed[0] / 2, bed[1] / 2];
    state.paperAt = [cx + d.dx, cy + d.dy];
    api.set_ui({ paper_at: state.paperAt });
    render();
    return;
  }
  // the drawing: show it where it was dropped until the new plan arrives
  const [x, y] = [d.base[0] + d.dx, d.base[1] + d.dy];
  moveItem(d.id, { sx: 1, tx: d.dx, sy: 1, ty: d.dy });
  $('center').checked = false; syncCenter();
  $('ox').value = num(x); $('oy').value = num(y);
  render();
  say(`Page corner at X ${num(x)}, Y ${num(y)} mm.`);
  scheduleUpdate(0);
}
// Show a drawing moved or resized, by a map as drawingMap's, until the new plan arrives
function moveItem(id, m) {
  const it = itemsOf(state.result).find(x => x.id === id), r = state.result;
  if (!it) return;
  const [x, y, w, h] = it.page;
  it.page = [x * m.sx + m.tx, y * m.sy + m.ty, w * m.sx, h * m.sy];
  it.strokes = it.strokes.map(s => s.map((v, i) => i % 2 ? v * m.sy + m.ty : v * m.sx + m.tx));
  it.travels = it.travels.map(t => [t[0] * m.sx + m.tx, t[1] * m.sy + m.ty, t[2] * m.sx + m.tx, t[3] * m.sy + m.ty]);
  if (id === state.sel) r.page = it.page;
}
// A resize sets the scale from the new width, the stretch from the new height, and the page corner.
function endResize(d) {
  const [x, y, w, h] = d.base, [nx, ny, nw, nh] = d.rect;
  const fx = nw / w, fy = nh / h;
  if (Math.abs(fx - 1) < 1e-9 && Math.abs(fy - 1) < 1e-9) { render(); return; }
  const scale = Math.max(1, +(+$('scaleNum').value * fx).toFixed(2));
  const stretch = Math.max(1, +((+$('stretch').value || 100) * fy / fx).toFixed(2));
  moveItem(d.id, { sx: fx, tx: nx - x * fx, sy: fy, ty: ny - y * fy }); // until the new plan arrives
  $('scaleNum').value = num(scale); $('scale').value = scale; $('stretch').value = num(stretch);
  $('center').checked = false; syncCenter();
  $('ox').value = num(nx); $('oy').value = num(ny);
  render();
  say(`${num(nw)} × ${num(nh)} mm: scale ${num(scale)} %` + (stretch !== 100 ? `, height ${num(stretch)} % of proportional.` : '.'));
  scheduleUpdate(0);
}
cv.addEventListener('pointerup', e => endDrag(e, false));
cv.addEventListener('pointercancel', e => endDrag(e, true));
function centerPaper() { state.paperAt = null; api.set_ui({ paper_at: null }); render(); }
cv.addEventListener('dblclick', e => { if (view && grabbable(toBed(e)) === 'paper') centerPaper(); });

function renderStats() {
  const r = state.result, box = $('stats'); box.textContent = '';
  const notice = $('notice');
  const notes = r ? r.notes : [];
  notice.textContent = notes.join(' '); notice.hidden = !notes.length;
  notice.classList.toggle('danger', !!(r && (r.oob || r.too_low)));
  if (!r || !r.stats) return;
  const st = r.stats, items = [];
  if (state.kind === 'gcode') {
    items.push([st.lines.toLocaleString('en-US'), 'lines of G-code'], [st.strokes.toLocaleString('en-US'), 'strokes']);
  } else {
    items.push([`${num(r.page[2])} × ${num(r.page[3])}`, 'mm on the board'],
      [st.draw_m.toFixed(2) + ' m', 'drawing'],
      [st.lifts.toLocaleString('en-US'), st.lifts === 1 ? 'pen lift' : 'pen lifts'],
      [fmtTime(st.seconds), 'estimated time']);
    if (st.pen_changes) items.push([String(st.pen_changes), st.pen_changes === 1 ? 'pause' : 'pauses']);
    if (st.range) items.push([`${st.range[0].toFixed(0)}…${st.range[2].toFixed(0)} · ${st.range[1].toFixed(0)}…${st.range[3].toFixed(0)}`, 'pen X · Y range']);
  }
  const paper = paperRect();
  if (paper) { const [bw, bh] = bedSize(); items.push([`${(paper.x - bw / 2).toFixed(0)}…${(paper.x + paper.w - bw / 2).toFixed(0)} · ${(paper.y - bh / 2).toFixed(0)}…${(paper.y + paper.h - bh / 2).toFixed(0)}`, `${paper.name} edges, X · Y`]); }
  items.forEach(([a, b]) => { const d = el('div', 'stat'), x = el('b'), y = el('small'); x.textContent = a; y.textContent = b; d.append(x, y); box.append(d); });
}

/* ---------- plotter ---------- */
const JOB = { running: 'Plotting', pausing: 'Pausing…', paused: 'Paused', stopping: 'Stopping…', done: 'Finished', stopped: 'Stopped', failed: 'Failed' };
const ACTIVE = ['running', 'pausing', 'paused', 'stopping'];
function onPy(ev) {
  if (ev.type === 'log') { log(ev.msg); if (!/^(< |Opening)/.test(ev.msg)) say(ev.msg); }
  else if (ev.type === 'status') {
    const had = state.status.job;
    if (ev.job && ev.job.waiting && !(had && had.waiting)) chime(); // done with one drawing, or a pen change
    state.status = ev; renderPrinter();
    if ((ev.job && ev.job.pos) || (had && had.pos)) drawPreview();
  } else if (ev.type === 'prompt') showPrompt(ev.prompt);
}
function renderPrinter() {
  const s = state.status, pill = $('pill'), j = s.job;
  pill.dataset.conn = s.conn;
  let text = { off: 'Offline', connecting: 'Connecting…', error: 'Error' }[s.conn] || 'Connected';
  if (s.conn === 'connected' && j && ACTIVE.includes(j.state)) text = JOB[j.state] + ' ' + Math.floor(j.pct) + '%';
  $('pillText').textContent = text;
  pill.title = s.error || s.firmware || (s.port ? 'Plotter on ' + s.port : '');
  $('connect').textContent = s.conn === 'off' || s.conn === 'error' ? 'Connect' : 'Disconnect';

  const job = $('job');
  if (j && j.state) {
    job.hidden = false;
    const active = ACTIVE.includes(j.state), pct = j.state === 'done' ? 100 : j.pct;
    $('jobPct').textContent = JOB[j.state] + (active || j.state === 'done' ? ' ' + Math.floor(pct) + '%' : '');
    const bits = [j.name];
    if (j.waiting) bits.push('waiting: ' + j.waiting);
    else if (active && j.remaining > 0) bits.push(fmtTime(j.remaining) + ' left');
    if (!active && j.elapsed) bits.push(fmtTime(j.elapsed));
    if (j.error) bits.push(j.error);
    $('jobText').textContent = bits.filter(Boolean).join(' · ');
    $('jobBar').style.width = pct + '%';
    $('pause').hidden = j.state !== 'running';
    $('resume').hidden = j.state !== 'paused';
    $('stop').hidden = !['running', 'pausing', 'paused'].includes(j.state);
    $('cont').hidden = !(j.waiting && active);
  } else job.hidden = true;
  renderButtons();
}
function renderButtons() {
  const s = state.status, r = state.result, j = s.job;
  const busy = !!(j && ACTIVE.includes(j.state));
  const hasPlot = state.kind === 'gcode' || itemsOf(r).some(it => it.strokes.length);
  const oob = !!(r && r.oob);
  $('send').disabled = busy || !hasPlot || oob;
  $('save').disabled = !hasPlot;
  $('send').title = !hasPlot ? 'Open a drawing first' : oob ? 'The drawing leaves the board' : s.conn !== 'connected' ? 'Connect to the plotter first (Plotter, on the right)' : '';
  const manualOk = s.conn === 'connected' && !(busy && j.state !== 'paused');
  $('shadow').disabled = !hasPlot || oob || !manualOk;
  $('shadow').title = !hasPlot ? 'Open a drawing first' : oob ? 'The drawing leaves the board' : s.conn !== 'connected' ? 'Connect to the plotter first (Plotter, on the right)' : busy ? 'A plot is running' : 'Moves the raised pen around the outline of the drawing (its convex hull), to show where to put the paper';
  document.querySelectorAll('[data-jog]').forEach(b => { b.disabled = !manualOk; });
  $('manualSend').disabled = !manualOk;
  $('estop').disabled = $('quickStop').disabled = s.conn !== 'connected';
  $('connect').disabled = busy;
}
function readConn() {
  const c = {};
  document.querySelectorAll('input[data-conn], select[data-conn]').forEach(i => { c[i.dataset.conn] = i.value.trim(); });
  return c;
}
function fillPorts(list, keep) {
  const sel = $('port'), want = keep ?? sel.value;
  state.ports = list || [];
  sel.textContent = '';
  if (!state.ports.length) sel.append(new Option('No port found', ''));
  state.ports.forEach(p => sel.append(new Option(p.label, p.device)));
  if (want && !state.ports.some(p => p.device === want)) sel.append(new Option(want + ' (not plugged in?)', want));
  sel.value = want && [...sel.options].some(o => o.value === want) ? want : sel.options[0].value;
  if (sel._refresh) sel._refresh();
}
// A prompt from the firmware (Marlin host prompts), such as a pen change: its buttons answer it.
function showPrompt(p) {
  const d = $('pmodal');
  if (!p) { if (d.open) d.close(); return; }
  $('pBody').textContent = p.message || 'Continue?';
  const box = $('pBtns'); box.textContent = '';
  p.buttons.forEach((label, i) => {
    const b = el('button'); b.type = 'button'; b.textContent = label;
    if (i === p.buttons.length - 1) b.className = 'primary';
    b.onclick = () => { d.close(); call('answer_prompt', i); };
    box.append(b);
  });
  d.oncancel = e => e.preventDefault();
  if (!d.open) d.showModal();
}

/* ---------- wiring ---------- */
function wire() {
  // files
  $('open').addEventListener('click', () => $('fileInput').click());
  $('fileInput').addEventListener('change', e => { loadFile(e.target.files[0]); e.target.value = ''; });
  const bench = $('bench');
  ['dragenter', 'dragover'].forEach(t => document.addEventListener(t, e => { e.preventDefault(); bench.classList.add('over'); $('open').classList.add('over'); }));
  ['dragleave', 'drop'].forEach(t => document.addEventListener(t, e => {
    e.preventDefault();
    if (t === 'dragleave' && e.relatedTarget) return;
    bench.classList.remove('over'); $('open').classList.remove('over');
  }));
  document.addEventListener('drop', e => { const f = e.dataTransfer && e.dataTransfer.files[0]; if (f) loadFile(f); });
  document.addEventListener('pointerdown', unlockAudio, { once: true });
  document.addEventListener('keydown', e => {
    if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'o') { e.preventDefault(); $('fileInput').click(); }
    // the selected drawing: Delete removes it, Ctrl+C and Ctrl+V paste a copy. Not while typing, nor over a dialog.
    const t = e.target, typing = t && (t.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(t.tagName));
    if (typing || document.querySelector('dialog[open]') || state.kind !== 'svg' || drag) return;
    const mod = (e.ctrlKey || e.metaKey) && !e.altKey && !e.shiftKey, key = e.key.toLowerCase();
    if ((e.key === 'Delete' || e.key === 'Backspace') && !mod && selItem()) { e.preventDefault(); removeSelected(); }
    else if (mod && key === 'c' && selItem() && !String(getSelection())) {
      e.preventDefault(); state.clip = state.sel; say(`Copied ${selItem().name}. Ctrl+V pastes a copy.`);
    } else if (mod && key === 'v' && state.clip !== null) { e.preventDefault(); pasteCopy(); }
  });

  // settings
  keyed().forEach(inp => inp.addEventListener(inp.type === 'checkbox' ? 'change' : 'input', () => {
    if (inp.dataset.key === 'center') syncCenter();
    if (inp.id === 'scaleNum') $('scale').value = inp.value;
    scheduleUpdate(inp.tagName === 'TEXTAREA' ? 400 : 120);
  }));
  $('scale').addEventListener('input', e => { $('scaleNum').value = num(+e.target.value); scheduleUpdate(60); });
  $('unstretch').addEventListener('click', () => { $('stretch').value = '100'; scheduleUpdate(0); });
  $('includeFill').addEventListener('change', e => update({ includeFill: e.target.checked }));
  $('fit').addEventListener('click', async () => {
    const s = readForm(); if (!s) return;
    const r = await call('fit', s);
    if (!r || r.error) return;
    fillForm(r.settings); state.settings = r.settings; state.result = r; render();
  });
  $('resetTpl').addEventListener('click', () => {
    ['header', 'footer', 'pen_up_gcode', 'pen_down_gcode'].forEach(k => { document.querySelector(`[data-key="${k}"]`).value = state.defaults[k]; });
    scheduleUpdate(0);
  });
  $('showTravel').addEventListener('change', () => { render(); api.set_ui({ show_travel: $('showTravel').checked }); });
  $('paper').addEventListener('change', () => { render(); api.set_ui({ paper: $('paper').value }); });
  $('centerPaper').addEventListener('click', centerPaper);
  $('pageLines').addEventListener('change', () => { render(); api.set_ui({ page_lines: $('pageLines').checked }); });
  $('paperLines').addEventListener('change', () => { render(); api.set_ui({ paper_lines: $('paperLines').checked }); });
  $('showPage').addEventListener('change', () => { render(); api.set_ui({ show_page: $('showPage').checked }); });

  // plotter
  document.querySelectorAll('input[data-conn], select[data-conn]').forEach(i => i.addEventListener('change', () => api.set_conn(readConn())));
  $('refresh').addEventListener('click', async () => {
    fillPorts(await api.ports());
    const n = state.ports.length;
    say(n ? `${n} port${n > 1 ? 's' : ''} found.` : 'No serial port found. Is the USB cable plugged in?');
    api.set_conn(readConn());
  });
  $('connect').addEventListener('click', async () => {
    if (state.status.conn === 'off' || state.status.conn === 'error') {
      const r = await call('connect', readConn());
      if (r && !r.error) { state.status = r; renderPrinter(); $('logBox').open = true; }
    } else {
      const r = await call('disconnect');
      if (r && !r.error) { state.status = r; renderPrinter(); log('Disconnected.'); }
    }
  });
  document.querySelectorAll('[data-jog]').forEach(b => b.addEventListener('click', async () => {
    const what = b.dataset.jog;
    if (what === 'motors_off' && !await ask('Turn the motors off?', 'Nothing then holds the gondola: hold it, or it drops. Home again before the next plot.', 'Motors off')) return;
    const r = await call('jog', what, +$('step').value);
    if (r && r.ok) say((b.getAttribute('aria-label') || b.textContent) + ' sent.');
  }));
  const manual = async () => {
    const line = $('manual').value.trim(); if (!line) return;
    const r = await call('gcode_line', line);
    if (r && r.ok) { log('> ' + line); $('manual').value = ''; }
  };
  $('manualSend').addEventListener('click', manual);
  $('manual').addEventListener('keydown', e => { if (e.key === 'Enter') manual(); });
  $('pause').addEventListener('click', () => call('job', 'pause'));
  $('resume').addEventListener('click', () => call('job', 'resume'));
  $('cont').addEventListener('click', () => call('job', 'continue'));
  $('stop').addEventListener('click', async () => {
    if (await ask('Stop the plot?', 'The pen lifts once the moves already sent are done. A stopped plot cannot be resumed.', 'Stop')) call('job', 'stop');
  });
  $('quickStop').addEventListener('click', async () => {
    const r = await call('job', 'quickstop');
    if (r && r.ok) say('Stopped.');
  });
  $('estop').addEventListener('click', () => call('job', 'estop'));

  // send and save
  $('send').addEventListener('click', async () => {
    unlockAudio();
    const chk = await call('check_send');
    if (!chk || chk.error) return;
    const est = chk.seconds ? `Estimated time: ${fmtTime(chk.seconds)}.\n\n` : '';
    const pens = chk.pen_changes ? `The plot pauses ${chk.pen_changes} time${chk.pen_changes > 1 ? 's' : ''}, with a chime, for a pen change or the next drawing: press Continue, or the plotter's button, after each.\n\n` : '';
    if (!await ask('Start plotting?', est + pens + 'Check that the pen and paper are in place. Keep this window open and the computer awake: the drawing is sent line by line while it plots.', 'Plot')) return;
    const r = await call('send');
    if (r && r.ok) $('logBox').open = true;
  });
  $('shadow').addEventListener('click', async () => {
    const r = await call('shadow');
    if (r && r.ok) say('Tracing the drawing\'s outline, pen up.');
  });
  $('save').addEventListener('click', async () => {
    if (HTTP) { // a browser: download it
      const text = await api.gcode_text(); if (!text) return;
      const a = Object.assign(el('a'), { href: URL.createObjectURL(new Blob([text], { type: 'text/plain' })), download: (state.conn.name || 'plot') + '.gcode' });
      a.click(); setTimeout(() => URL.revokeObjectURL(a.href), 1000);
      return;
    }
    const r = await call('save_gcode');
    if (r && r.saved) say('Saved ' + r.saved + '.');
  });
}

/* ---------- start ---------- */
(async function start() {
  await connectBridge();
  const init = await api.init();
  state.settings = init.settings; state.defaults = init.defaults; state.conn = init.conn;
  OPEN_TEXT.name = $('fileName').textContent; OPEN_TEXT.info = $('fileInfo').textContent;
  buildRecent();
  fillForm(init.settings);
  $('baud').value = init.conn.baud || '250000';
  fillPorts(init.ports, init.conn.port || null);
  enhanceSelect($('port'));
  enhanceSelect($('step'));
  $('showTravel').checked = !!(init.ui && init.ui.show_travel);
  $('showPage').checked = !(init.ui && init.ui.show_page === false); // shown unless turned off
  $('pageLines').checked = !(init.ui && init.ui.page_lines === false);
  $('paperLines').checked = !(init.ui && init.ui.paper_lines === false);
  $('paper').value = (init.ui && PAPERS[init.ui.paper]) ? init.ui.paper : '';
  const at = init.ui && init.ui.paper_at;
  state.paperAt = Array.isArray(at) && at.length === 2 && at.every(Number.isFinite) ? at : null;
  enhanceSelect($('paper'));
  state.status = init.status;
  wire();
  renderPrinter();
  render();
  if (init.opened) { if (init.opened.error) say(init.opened.error); else await applyLoaded(init.opened); }
  else if (init.shown) { showSelected(init.shown); await update(); }
})();
