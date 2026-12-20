'use strict';
/* Camora dashboard: bitta sahifali ilova, kutubxonasiz */

const $app = document.getElementById('app');
let $view = null;
let currentCleanup = null;
let lastState = null;
let ws = null;
let wsTimer = null;
let loggedIn = false;
const stateListeners = new Set();
const eventListeners = new Set();
const posListeners = new Set();

/* ---------- yordamchilar ---------- */
function el(tag, attrs, ...kids) {
  const e = document.createElement(tag);
  if (attrs) {
    for (const k of Object.keys(attrs)) {
      const v = attrs[k];
      if (v === null || v === undefined || v === false) continue;
      if (k === 'class') e.className = v;
      else if (k === 'text') e.textContent = v;
      else if (k.startsWith('on')) e.addEventListener(k.slice(2), v);
      else if (k === 'value') e.value = v;
      else if (v === true) e.setAttribute(k, '');
      else e.setAttribute(k, v);
    }
  }
  for (const c of kids.flat()) {
    if (c === null || c === undefined || c === false) continue;
    e.appendChild(typeof c === 'string' || typeof c === 'number' ? document.createTextNode(String(c)) : c);
  }
  return e;
}
const pad2 = (n) => String(n).padStart(2, '0');
function mmss(sec) {
  sec = Math.max(0, Math.round(sec));
  return pad2(Math.floor(sec / 60)) + ':' + pad2(sec % 60);
}
function dur(sec) {
  if (sec === null || sec === undefined) return '-';
  sec = Math.max(0, Math.round(sec));
  return Math.floor(sec / 60) + ' daq ' + pad2(sec % 60) + ' s';
}
function parseUtc(iso) {
  if (!iso) return null;
  const s = /[zZ]|[+-]\d\d:?\d\d$/.test(iso) ? iso : iso + 'Z';
  const d = new Date(s);
  return isNaN(d) ? null : d;
}
function hms(iso) {
  const d = parseUtc(iso);
  return d ? pad2(d.getHours()) + ':' + pad2(d.getMinutes()) + ':' + pad2(d.getSeconds()) : '-';
}
function fullTime(iso) {
  const d = parseUtc(iso);
  if (!d) return '-';
  return d.getFullYear() + '-' + pad2(d.getMonth() + 1) + '-' + pad2(d.getDate()) + ' ' + hms(iso);
}
function localDate(d) {
  return d.getFullYear() + '-' + pad2(d.getMonth() + 1) + '-' + pad2(d.getDate());
}
const KIND_NAME = { wait: 'Mehmon kutyapti', queue: 'Navbat', no_receipt: "Chek yo'q", low_stock: 'Ombor kam qoldi', left: 'Mehmon ketib qoldi', uniform: 'Kiyim qoidasi' };
const CAM_KIND = { hall: 'Zal', cash: 'Kassa', kitchen: 'Oshxona' };
const ROLE_NAME = { staff: 'Ofitsiantlar guruhi', manager: 'Menejer', owner: 'Ega' };
const STATUS_NAME = { new: 'Yangi', confirmed: 'Tasdiqlangan', false: "Noto'g'ri signal", ai_rejected: 'AI tasdiqlamadi' };
function eventValue(ev) {
  if (ev.kind === 'queue') return (ev.people ?? 0) + ' kishi';
  if (ev.kind === 'low_stock' || ev.kind === 'uniform') return ev.note || '';
  return dur(ev.value_sec);
}
function zoneStateText(z) {
  switch (z.state) {
    case 'BOSH': return "Bo'sh";
    case 'KUTMOQDA': return 'Kutmoqda' + (z.wait_sec != null ? ' ' + mmss(z.wait_sec) : '');
    case 'SIGNAL': return 'Signal' + (z.wait_sec != null ? ' ' + mmss(z.wait_sec) : '');
    case 'XIZMATDA': return 'Xizmatda';
    case 'TINCH': return 'Tinch';
    case 'NAVBAT': return 'Navbat: ' + z.people + ' kishi';
    default: return String(z.state);
  }
}

function retryBox(target, load) {
  const b = el('button', { class: 'btn ghost', text: 'Qayta urinish', style: 'margin-left:8px' });
  b.addEventListener('click', load);
  target.replaceChildren("Ma'lumot yuklanmadi", b);
}

/* ---------- API ---------- */
async function api(path, opts) {
  opts = opts || {};
  const init = { credentials: 'same-origin', method: opts.method || 'GET', headers: {} };
  if (opts.body !== undefined) {
    init.headers['Content-Type'] = 'application/json';
    init.body = JSON.stringify(opts.body);
  }
  const r = await fetch('/api' + path, init);
  if (r.status === 401 && !opts.noAuth) {
    showLogin();
    throw new Error('401');
  }
  if (!r.ok) {
    const e = new Error('HTTP ' + r.status);
    try { const d = (await r.json()).detail; if (typeof d === 'string') e.detail = d; } catch (x) { /* JSON emas */ }
    throw e;
  }
  const t = await r.text();
  return t ? JSON.parse(t) : null;
}

/* ---------- WebSocket ---------- */
let wsDropped = false;
const reopenListeners = new Set();
function connectWs() {
  if (!loggedIn) return;
  if (ws && (ws.readyState === 0 || ws.readyState === 1)) return;
  const again = wsDropped;
  const proto = location.protocol === 'https:' ? 'wss://' : 'ws://';
  try { ws = new WebSocket(proto + location.host + '/api/ws'); } catch (e) { scheduleWs(); return; }
  /* uzilishdan keyin qayta ulanganda jonli tasvir oqimi ham yangidan ochiladi */
  ws.onopen = () => { if (again) { wsDropped = false; reopenListeners.forEach((f) => f()); } };
  ws.onmessage = (m) => {
    let d;
    try { d = JSON.parse(m.data); } catch (e) { return; }
    if (d.type === 'state') {
      lastState = d;
      stateListeners.forEach((f) => f(d));
    } else if (d.type === 'event_new' || d.type === 'event_update') {
      eventListeners.forEach((f) => f(d.type, d.event));
    } else if (d.type === 'pos') {
      posListeners.forEach((f) => f(d));
    }
  };
  /* server qayta ishga tushsa kirish belgisi eskiradi: /me 401 bersa api() kirish oynasini ochadi */
  ws.onclose = () => { ws = null; wsDropped = true; scheduleWs(); if (loggedIn) api('/me').catch(() => {}); };
  ws.onerror = () => { try { ws.close(); } catch (e) { /* hech narsa */ } };
}
function scheduleWs() {
  if (wsTimer || !loggedIn) return;
  wsTimer = setTimeout(() => { wsTimer = null; connectWs(); }, 2000);
}
function closeWs() {
  loggedIn = false;
  if (wsTimer) { clearTimeout(wsTimer); wsTimer = null; }
  if (ws) { ws.onclose = null; try { ws.close(); } catch (e) { /* hech narsa */ } ws = null; }
}

function brand() {
  return el('div', { class: 'brand' }, el('img', { src: '/static/logo.png', alt: '' }), el('span', { text: 'Camora' }));
}
/* ---------- kirish ---------- */
function showLogin() {
  closeWs();
  if (currentCleanup) { currentCleanup(); currentCleanup = null; }
  $view = null;
  const err = el('div', { class: 'err', style: 'display:none', text: "Parol noto'g'ri" });
  const pw = el('input', { type: 'password', placeholder: 'Parol', autocomplete: 'current-password', required: true });
  const form = el('form', null,
    brand(),
    el('div', { class: 'muted', text: 'Panelga kirish' }),
    pw, err,
    el('button', { class: 'btn accent', type: 'submit', text: 'Kirish' }));
  form.addEventListener('submit', async (e) => {
    e.preventDefault();
    try {
      await api('/login', { method: 'POST', body: { password: pw.value }, noAuth: true });
      startApp();
    } catch (x) {
      err.textContent = x.message === 'HTTP 401' ? "Parol noto'g'ri" : "Server javob bermadi. Internet yoki dasturni tekshiring";
      err.style.display = '';
      pw.value = '';
    }
  });
  $app.replaceChildren(el('div', { class: 'login' }, form));
  pw.focus();
}

/* ---------- qobiq ---------- */
const NAV = [['#/jonli', 'Jonli', 'jonli'], ['#/hodisalar', 'Hodisalar', 'hodisalar'], ['#/ombor', 'Ombor', 'ombor'], ['#/bugun', 'Bugun', 'bugun'], ['#/sozlamalar', 'Sozlamalar', 'sozlamalar']];
function buildShell() {
  const nav = el('nav', { class: 'nav' }, NAV.map((n) => el('a', { href: n[0], 'data-k': n[2], text: n[1] })));
  const out = el('button', { class: 'out', text: 'Chiqish' });
  out.addEventListener('click', async () => {
    try { await api('/logout', { method: 'POST', noAuth: true }); } catch (e) { /* hech narsa */ }
    showLogin();
  });
  $view = el('main', { class: 'main' });
  $app.replaceChildren(el('div', { class: 'shell' },
    el('aside', { class: 'side' }, brand(), nav, out),
    $view));
}
function setActive(key) {
  document.querySelectorAll('.nav a').forEach((a) => a.classList.toggle('active', a.dataset.k === key));
}

function startApp() {
  loggedIn = true;
  buildShell();
  connectWs();
  route();
}

/* ---------- router ---------- */
function route() {
  if (!loggedIn || !$view) return;
  if (currentCleanup) { currentCleanup(); currentCleanup = null; }
  stateListeners.clear();
  eventListeners.clear();
  const h = location.hash || '#/jonli';
  const parts = h.replace(/^#\/?/, '').split('/');
  const name = parts[0] || 'jonli';
  $view.replaceChildren();
  let cleanup = null;
  if (name === 'hodisalar') { setActive('hodisalar'); cleanup = viewEvents(); }
  else if (name === 'hodisa' && parts[1]) { setActive('hodisalar'); cleanup = viewEvent(decodeURIComponent(parts[1])); }
  else if (name === 'ombor') { setActive('ombor'); cleanup = viewStock(); }
  else if (name === 'bugun') { setActive('bugun'); cleanup = viewToday(); }
  else if (name === 'sozlamalar') { setActive('sozlamalar'); cleanup = viewSettings(); }
  else { setActive('jonli'); cleanup = viewLive(); }
  currentCleanup = cleanup || null;
}
window.addEventListener('hashchange', route);

/* ---------- 1) Jonli ---------- */
function viewLive() {
  const bar = el('div', { class: 'statusbar' });
  const grid = el('div', { class: 'cams' });
  const tiles = new Map();
  $view.append(el('h1', { text: 'Jonli' }), bar, grid);

  function tile(c) {
    const img = el('img', { alt: c.name + ' kamerasi', src: '/api/cameras/' + c.id + '/stream.mjpg' });
    const t = {
      img, name: el('h2'), kind: el('span', { class: 'badge' }), fps: el('span', { class: 'muted' }),
      off: el('div', { class: 'off', text: 'Kamera uzildi', style: 'display:none' }), zones: el('div'), checks: null
    };
    if (c.kind === 'cash') t.checks = el('div', { class: 'checks' });
    t.node = el('section', { class: 'card cam' },
      el('div', { class: 'camhead' }, t.name, t.kind, t.fps), el('div', { class: 'video' }, img, t.off), t.zones, t.checks);
    return t;
  }
  function zoneRow(z) {
    const hot = z.hot || z.state === 'SIGNAL' || z.state === 'NAVBAT';
    return el('div', { class: 'zone' + (hot ? ' alert' : '') },
      el('div', null, el('div', { class: 'nm', text: z.name }),
        el('div', { class: 'muted', style: 'font-size:12px', text: z.kind === 'queue' ? 'Navbat' : z.kind === 'rule' ? 'AI tekshiruvi' : 'Stol' + (z.stage ? ' · ' + z.stage + '-bosqich' : '') })),
      el('div', { class: 'st', text: zoneStateText(z) }));
  }
  function paint(s) {
    const cams = s.cameras || [];
    const on = cams.filter((c) => c.connected).length;
    const chips = [
      el('span', { class: 'chip' + (cams.length && on === cams.length ? '' : ' demo'), text: 'Kameralar: ' + on + '/' + cams.length + ' ulangan' }),
      el('span', { class: 'chip', text: 'AI tekshiruv: ' + (s.ollama ? 'yoniq' : "o'chiq") })
    ];
    if (s.model === 'yuklanmoqda' && cams.length) chips.push(el('span', { class: 'chip demo', text: 'AI model yuklanmoqda...' }));
    if (s.model === 'xato') chips.push(el('span', { class: 'chip demo', text: 'AI model yuklanmadi' }));
    if (s.demo) chips.push(el('span', { class: 'chip demo', text: 'Demo rejim' }));
    bar.replaceChildren(...chips);

    for (const [id, t] of tiles) if (!cams.some((c) => c.id === id)) { t.img.removeAttribute('src'); t.node.remove(); tiles.delete(id); }
    if (!cams.length) { grid.replaceChildren(el('div', { class: 'card' }, 'Kamera ulanmagan. ', el('a', { href: '#/sozlamalar', text: "Sozlamalarda kamera qo'shing" }))); return; }
    if (!tiles.size) grid.replaceChildren();
    grid.classList.toggle('one', cams.length === 1);
    cams.forEach((c) => {
      let t = tiles.get(c.id);
      if (!t) { t = tile(c); tiles.set(c.id, t); grid.append(t.node); if (t.checks) loadChecks(); }
      t.name.textContent = c.name;
      t.kind.textContent = CAM_KIND[c.kind] || c.kind;
      t.kind.style.display = t.kind.textContent === c.name ? 'none' : '';
      t.fps.textContent = !c.connected ? '' : c.error ? 'Tahlil ishlamayapti' : Number(c.fps).toFixed(1) + ' kadr/s';
      t.off.style.display = c.connected ? 'none' : '';
      const zs = c.zones || [];
      t.zones.replaceChildren(...(zs.length ? zs.map(zoneRow) : [el('div', { class: 'msg', text: "Zona yo'q. Sozlamalarda zona chizing." })]));
    });
  }
  async function loadChecks() {
    const boxes = [...tiles.values()].map((t) => t.checks).filter(Boolean);
    if (!boxes.length) return;
    let rows;
    try {
      const [st, orders] = await Promise.all([api('/pos/status'), api('/pos/orders')]);
      if (!st.enabled) rows = [el('div', { class: 'msg', text: 'Kassa dasturi ulanmagan (Sozlamalar)' })];
      else if (!st.connected) rows = [el('div', { class: 'msg', text: "Kassa dasturi bilan aloqa yo'q" })];
      else if (!orders.length) rows = [el('div', { class: 'msg', text: "Bugun chek yo'q" })];
      else rows = orders.slice(0, 3).map((o) => el('div', { class: 'zone' },
        el('div', { class: 'nm', text: (o.closed_at || o.opened_at ? hms(o.closed_at || o.opened_at) : '-') + (o.table_ref ? ' · ' + o.table_ref + '-stol' : '') }),
        el('div', { class: 'st', text: Math.round(o.total).toLocaleString('ru-RU') + " so'm" })));
    } catch (e) { return; }
    boxes.forEach((b) => b.replaceChildren(el('h3', { text: 'Oxirgi cheklar' }), ...rows.map((r) => r.cloneNode(true))));
  }
  const reopen = () => tiles.forEach((t, id) => { t.img.src = '/api/cameras/' + id + '/stream.mjpg?t=' + Date.now(); });
  reopenListeners.add(reopen);
  posListeners.add(loadChecks);
  stateListeners.add(paint);
  if (lastState) paint(lastState);
  else bar.replaceChildren(el('span', { class: 'chip', text: 'Ulanmoqda...' }));
  return () => { posListeners.delete(loadChecks); reopenListeners.delete(reopen); tiles.forEach((t) => t.img.removeAttribute('src')); };
}

/* ---------- 2) Hodisalar ---------- */
function viewEvents() {
  const f = { date: localDate(new Date()), kind: '', status: '' };
  let items = [];
  const date = el('input', { type: 'date', value: f.date });
  const kind = el('select', null,
    el('option', { value: '', text: 'Hammasi' }), el('option', { value: 'wait', text: 'Mehmon kutyapti' }), el('option', { value: 'queue', text: 'Navbat' }),
    el('option', { value: 'left', text: 'Mehmon ketib qoldi' }), el('option', { value: 'no_receipt', text: "Chek yo'q" }), el('option', { value: 'uniform', text: 'Kiyim qoidasi' }), el('option', { value: 'low_stock', text: 'Ombor kam qoldi' }));
  const status = el('select', null,
    el('option', { value: '', text: 'Hammasi' }), el('option', { value: 'new', text: 'Yangi' }), el('option', { value: 'confirmed', text: 'Tasdiqlangan' }),
    el('option', { value: 'false', text: "Noto'g'ri signal" }), el('option', { value: 'ai_rejected', text: 'AI tasdiqlamadi' }));
  const tbody = el('tbody');
  const info = el('div', { class: 'msg' });
  $view.append(el('h1', { text: 'Hodisalar' }),
    el('div', { class: 'filters' },
      el('label', null, 'Sana', date), el('label', null, 'Tur', kind), el('label', null, 'Holat', status)),
    el('div', { class: 'wrap' }, el('table', null,
      el('thead', null, el('tr', null, ['Vaqt', 'Zona', 'Tur', 'Qiymat', 'Holat', ''].map((t) => el('th', { text: t })))), tbody)),
    info);

  function row(ev) {
    const tr = el('tr', { 'data-id': ev.id },
      el('td', { text: hms(ev.created_at) }),
      el('td', { text: ev.zone_name }),
      el('td', { text: KIND_NAME[ev.kind] || ev.kind }),
      el('td', { text: eventValue(ev) }),
      el('td', null, el('span', { class: 'badge' + (ev.status === 'new' ? ' accent' : ''), text: STATUS_NAME[ev.status] || ev.status })),
      el('td', null, ev.demo ? el('span', { class: 'badge demo', text: 'Demo' }) : ''));
    tr.addEventListener('click', () => { location.hash = '#/hodisa/' + encodeURIComponent(ev.id); });
    return tr;
  }
  function paint() {
    tbody.replaceChildren(...items.map(row));
    info.textContent = items.length ? '' : "Tanlangan kunda signal yo'q";
  }
  async function load() {
    const q = new URLSearchParams();
    if (f.date) q.set('date', f.date);
    if (f.kind) q.set('kind', f.kind);
    if (f.status) q.set('status', f.status);
    info.textContent = 'Yuklanmoqda...';
    try {
      items = await api('/events?' + q.toString());
      paint();
    } catch (e) { if (e.message !== '401') retryBox(info, load); }
  }
  date.addEventListener('change', () => { f.date = date.value; load(); });
  kind.addEventListener('change', () => { f.kind = kind.value; load(); });
  status.addEventListener('change', () => { f.status = status.value; load(); });
  function matches(ev) {
    if (f.date) { const d = parseUtc(ev.created_at); if (!d || localDate(d) !== f.date) return false; }
    if (f.kind && ev.kind !== f.kind) return false;
    if (f.status && ev.status !== f.status) return false;
    return true;
  }
  eventListeners.add((type, ev) => {
    const i = items.findIndex((x) => x.id === ev.id);
    if (i >= 0) {
      if (matches(ev)) items[i] = ev; else items.splice(i, 1);
    } else if (matches(ev)) items.unshift(ev);
    paint();
  });
  load();
  return null;
}

/* ---------- Ombor ---------- */
function viewStock() {
  const bar = el('div', { class: 'statusbar' });
  const msg = el('div', { class: 'msg' });
  const stockBody = el('tbody');
  const ordersBody = el('tbody');
  const demoBox = el('div', { class: 'card section', style: 'display:none' });
  const bSync = el('button', { class: 'btn', text: 'Sinxronlash' });
  let st = null;

  function paintStatus() {
    const chips = [];
    if (!st || !st.enabled) chips.push(el('span', { class: 'chip', text: "Kassa ulanmagan (Sozlamalar sahifasida ulang)" }));
    else {
      chips.push(el('span', { class: 'chip', text: 'Kassa: ' + st.provider }));
      chips.push(el('span', { class: 'chip' + (st.connected ? '' : ' demo'), text: st.connected ? 'Ulangan' : 'Aloqa yo\'q' }));
      chips.push(el('span', { class: 'chip', text: 'Oxirgi sinxron: ' + (st.last_sync ? hms(st.last_sync) : '-') }));
      chips.push(el('span', { class: 'chip', text: 'Bugungi cheklar: ' + (st.orders_today ?? 0) }));
      if (st.low_count) chips.push(el('span', { class: 'chip accent', text: 'Kam qolgan: ' + st.low_count }));
      if (st.last_error) chips.push(el('span', { class: 'chip demo', text: 'Xato: ' + st.last_error }));
    }
    bar.replaceChildren(...chips, bSync);
    demoBox.style.display = st && st.supports_push ? '' : 'none';
  }
  function stockRow(it) {
    const min = el('input', { type: 'number', min: '0', step: 'any', value: it.min_qty == null ? '' : String(it.min_qty), placeholder: '-', style: 'width:90px' });
    const save = el('button', { class: 'btn ghost', text: 'Saqlash' });
    save.addEventListener('click', async () => {
      const v = min.value.trim() === '' ? null : Number(min.value);
      if (v != null && !Number.isFinite(v)) return;
      try { await api('/stock/' + it.id, { method: 'PUT', body: { min_qty: v } }); await load(); }
      catch (e) { if (e.message !== '401') msg.textContent = 'Saqlanmadi'; }
    });
    return el('tr', { class: it.low ? 'low' : '' },
      el('td', { text: it.name }),
      el('td', { text: (Math.round(it.qty * 100) / 100) + ' ' + it.unit }),
      el('td', null, el('div', { class: 'actions', style: 'margin:0' }, min, save)),
      el('td', null, it.low ? el('span', { class: 'badge accent', text: 'Kam qoldi' }) : el('span', { class: 'badge', text: 'Yetarli' })));
  }
  function orderRow(o) {
    const t = o.closed_at || o.opened_at;
    const stn = { open: 'Ochiq', closed: 'Yopilgan', canceled: 'Bekor' }[o.status] || o.status;
    return el('tr', null,
      el('td', { text: t ? hms(t) : '-' }), el('td', { text: o.table_ref || '-' }),
      el('td', { text: Math.round(o.total).toLocaleString('ru-RU') + " so'm" }),
      el('td', null, el('span', { class: 'badge' + (o.status === 'open' ? ' accent' : ''), text: stn })));
  }
  let loadFailed = false;
  async function load() {
    try {
      const [status, stock, orders] = await Promise.all([api('/pos/status'), api('/stock'), api('/pos/orders')]);
      if (loadFailed) { msg.replaceChildren(); loadFailed = false; }
      st = status; paintStatus();
      stockBody.replaceChildren(...stock.map(stockRow));
      if (!stock.length) stockBody.replaceChildren(el('tr', null, el('td', { colspan: 4, class: 'muted', text: "Ombor ma'lumoti hali kelmagan" })));
      ordersBody.replaceChildren(...orders.map(orderRow));
      if (!orders.length) ordersBody.replaceChildren(el('tr', null, el('td', { colspan: 4, class: 'muted', text: "Bugun chek yo'q" })));
    } catch (e) { if (e.message !== '401') { loadFailed = true; retryBox(msg, load); } }
  }
  bSync.addEventListener('click', async () => {
    bSync.disabled = true; msg.textContent = 'Sinxronlanmoqda...';
    try { await api('/pos/sync', { method: 'POST' }); msg.textContent = ''; await load(); }
    catch (e) { if (e.message !== '401') msg.textContent = 'Sinxronlash xatosi'; }
    bSync.disabled = false;
  });

  // simulyator: demo chek va ombor kamayishi
  const tbl = el('input', { type: 'text', placeholder: 'Kassadagi stol raqami', style: 'width:140px' });
  const sum = el('input', { type: 'number', min: '0', value: '185000', style: 'width:140px' });
  const bOrder = el('button', { class: 'btn accent', text: 'Demo chek yaratish' });
  const item = el('input', { type: 'text', placeholder: 'tovar kodi, masalan: pomidor', style: 'width:220px' });
  const delta = el('input', { type: 'number', step: 'any', value: '-2', style: 'width:100px' });
  const bStock = el('button', { class: 'btn', text: "Qoldiqni o'zgartirish" });
  const demoMsg = el('div', { class: 'msg' });
  bOrder.addEventListener('click', async () => {
    if (!tbl.value.trim()) { demoMsg.textContent = 'Stol raqamini kiriting'; return; }
    try { const r = await api('/pos/mock/order', { method: 'POST', body: { table_ref: tbl.value.trim(), total: Number(sum.value) || 0 } }); demoMsg.textContent = 'Chek yaratildi: ' + r.external_id; await load(); }
    catch (e) { if (e.message !== '401') demoMsg.textContent = 'Chek yaratilmadi'; }
  });
  bStock.addEventListener('click', async () => {
    if (!item.value.trim()) { demoMsg.textContent = 'Tovar kodini kiriting'; return; }
    try { const r = await api('/pos/mock/stock', { method: 'POST', body: { external_id: item.value.trim(), delta: Number(delta.value) || 0 } }); demoMsg.textContent = 'Yangi qoldiq: ' + r.qty; await load(); }
    catch (e) { if (e.message !== '401') demoMsg.textContent = e.message === '404' ? 'Bunday tovar yo\'q' : "O'zgarmadi"; }
  });
  demoBox.append(el('h2', { text: 'Simulyator (haqiqiy kassa o\'rnida)' }),
    el('div', { class: 'actions' }, tbl, sum, bOrder),
    el('div', { class: 'actions' }, item, delta, bStock), demoMsg);

  $view.append(el('h1', { text: 'Ombor' }), bar, msg,
    el('h2', { text: 'Qoldiqlar' }),
    el('div', { class: 'wrap' }, el('table', null, el('thead', null, el('tr', null, ['Tovar', 'Qoldiq', 'Eng kam qoldiq', 'Holat'].map((t) => el('th', { text: t })))), stockBody)),
    el('h2', { text: 'Bugungi cheklar (Kassa)', style: 'margin-top:22px' }),
    el('div', { class: 'wrap' }, el('table', null, el('thead', null, el('tr', null, ['Vaqt', 'Stol', 'Summa', 'Holat'].map((t) => el('th', { text: t })))), ordersBody)),
    demoBox);
  const onPos = (m) => { if (m && m.type === 'pos') { st = m; paintStatus(); } };
  posListeners.add(onPos);
  load();
  return () => { posListeners.delete(onPos); };
}

/* ---------- 3) Hodisa ---------- */
function viewEvent(id) {
  let box = el('div', { class: 'muted', text: 'Yuklanmoqda...' });
  $view.append(el('p', null, el('a', { href: '#/hodisalar', text: '← Orqaga' })), box);
  let ev = null;

  function yn(v) { return v ? 'ha' : "yo'q"; }
  function paint() {
    let media;
    if (ev.clip) media = el('video', { controls: true, src: '/api/media/' + ev.clip, poster: ev.snapshot ? '/api/media/' + ev.snapshot : null });
    else if (ev.snapshot) media = el('img', { src: '/api/media/' + ev.snapshot, alt: 'Hodisa surati' });
    else media = el('div', { class: 'card muted', text: "Klip yoki surat yo'q" });

    let ai;
    if (ev.kind === 'uniform' && ev.vlm) ai = el('div', { text: 'AI ' + ev.vlm.seen + ' kadrdan ' + ev.vlm.no + " tasida shuni ko'rdi" });
    else if (!ev.vlm) ai = el('div', { text: 'AI tekshirmagan' });
    else {
      const v = ev.vlm;
      ai = el('div', null,
        el('div', { text: "Mehmon o'tiribdi: " + yn(v.guests_seated) }),
        el('div', { text: 'Xodim stolda: ' + yn(v.staff_at_table) }));
    }
    const resp = ev.response_sec != null
      ? 'Xodim ' + Math.floor(ev.response_sec / 60) + ' daq ' + (Math.round(ev.response_sec) % 60) + ' s da keldi'
      : null;
    const isNew = ev.status === 'new';
    const bOk = el('button', { class: 'btn accent', text: 'Tasdiqlash', disabled: !isNew });
    const bNo = el('button', { class: 'btn ghost', text: "Noto'g'ri signal", disabled: !isNew });
    const msg = el('div', { class: 'msg' });
    async function send(st) {
      bOk.disabled = true; bNo.disabled = true;
      try { ev = await api('/events/' + encodeURIComponent(ev.id) + '/feedback', { method: 'POST', body: { status: st } }); paint(); }
      catch (e) { if (e.message !== '401') { msg.textContent = "Saqlanmadi, qayta urinib ko'ring"; bOk.disabled = false; bNo.disabled = false; } }
    }
    bOk.addEventListener('click', () => send('confirmed'));
    bNo.addEventListener('click', () => send('false'));

    const kv = el('dl', { class: 'kv' },
      el('dt', { text: 'Vaqt' }), el('dd', { text: fullTime(ev.created_at) }),
      el('dt', { text: 'Zona' }), el('dd', { text: ev.zone_name }),
      el('dt', { text: 'Tur' }), el('dd', { text: KIND_NAME[ev.kind] || ev.kind }),
      el('dt', { text: 'Qiymat' }), el('dd', { text: eventValue(ev) }),
      el('dt', { text: 'Holat' }), el('dd', { text: STATUS_NAME[ev.status] || ev.status }),
      ev.stage ? el('dt', { text: 'Bosqich' }) : null,
      ev.stage ? el('dd', { text: ev.stage + '-bosqich' }) : null,
      ev.note ? el('dt', { text: 'Izoh' }) : null,
      ev.note ? el('dd', { text: ev.note }) : null,
      el('dt', { text: 'Tugagan' }), el('dd', { text: ev.resolved_at ? fullTime(ev.resolved_at) : 'hali tugamagan' }),
      ev.feedback_by ? el('dt', { text: 'Belgilagan' }) : null,
      ev.feedback_by ? el('dd', { text: (ev.feedback_by === 'dashboard' ? 'panel orqali' : ev.feedback_by) + (ev.feedback_at ? ', ' + fullTime(ev.feedback_at) : '') }) : null);

    const nb = el('div', { class: 'detail' },
      el('div', null, media),
      el('div', { class: 'card' },
        el('h2', null, 'Hodisa ', ev.demo ? el('span', { class: 'badge demo', text: 'Demo' }) : ''),
        kv,
        el('h2', { style: 'margin-top:16px', text: 'AI xulosasi' }), ai,
        resp ? el('p', { text: resp }) : null,
        el('div', { class: 'actions' }, bOk, bNo), msg));
    box.replaceWith(nb);
    box = nb;
  }
  api('/events/' + encodeURIComponent(id)).then((e) => { ev = e; paint(); })
    .catch((e) => { if (e.message !== '401') box.textContent = 'Hodisa topilmadi'; });
  eventListeners.add((type, e) => { if (ev && String(e.id) === String(ev.id)) { ev = e; paint(); } });
  return null;
}

/* ---------- 4) Bugun ---------- */
function viewToday() {
  const box = el('div');
  $view.append(el('h1', { text: 'Bugun' }), box);

  function chart(hourly) {
    const W = 720, H = 280, L = 40, B = 30, T = 14, R = 10;
    const NS = 'http://www.w3.org/2000/svg';
    const mk = (n, a, t) => { const e = document.createElementNS(NS, n); for (const k in a) e.setAttribute(k, a[k]); if (t !== undefined) e.textContent = t; return e; };
    const svg = mk('svg', { viewBox: '0 0 ' + W + ' ' + H, class: 'chart', role: 'img', 'aria-label': 'Soatlik sessiyalar va signallar' });
    const byH = {};
    hourly.forEach((h) => { byH[h.hour] = h; });
    let max = 1;
    for (let h = 0; h < 24; h++) if (byH[h]) max = Math.max(max, byH[h].sessions || 0, byH[h].alerts || 0);
    const ph = H - T - B, pw = W - L - R, slot = pw / 24;
    const ticks = Math.min(5, max);
    for (let i = 0; i <= ticks; i++) {
      const v = Math.round(max * i / ticks);
      const y = T + ph - (v / max) * ph;
      svg.appendChild(mk('line', { x1: L, x2: W - R, y1: y, y2: y, stroke: '#D9E1EE' }));
      svg.appendChild(mk('text', { x: L - 6, y: y + 4, 'text-anchor': 'end', 'font-size': 11, fill: '#5B6B82' }, v));
    }
    for (let h = 0; h < 24; h++) {
      const x0 = L + h * slot;
      const d = byH[h];
      if (d) {
        const bw = slot * 0.36;
        const hs = ((d.sessions || 0) / max) * ph, ha = ((d.alerts || 0) / max) * ph;
        const r1 = mk('rect', { x: x0 + slot * 0.1, y: T + ph - hs, width: bw, height: hs, fill: '#1E3A7A' });
        r1.appendChild(mk('title', {}, h + ':00 sessiya: ' + d.sessions));
        const r2 = mk('rect', { x: x0 + slot * 0.1 + bw + 1, y: T + ph - ha, width: bw, height: ha, fill: '#22D3EE' });
        r2.appendChild(mk('title', {}, h + ':00 signal: ' + d.alerts));
        svg.appendChild(r1); svg.appendChild(r2);
        if (d.sessions) svg.appendChild(mk('text', { x: x0 + slot * 0.1 + bw / 2, y: T + ph - hs - 3, 'text-anchor': 'middle', 'font-size': 9, fill: '#0F172A' }, d.sessions));
        if (d.alerts) svg.appendChild(mk('text', { x: x0 + slot * 0.1 + bw * 1.5 + 1, y: T + ph - ha - 3, 'text-anchor': 'middle', 'font-size': 9, fill: '#0F172A', 'font-weight': 700 }, d.alerts));
      }
      if (h % 2 === 0) svg.appendChild(mk('text', { x: x0 + slot / 2, y: H - 10, 'text-anchor': 'middle', 'font-size': 10, fill: '#5B6B82' }, h));
    }
    svg.appendChild(mk('line', { x1: L, x2: L, y1: T, y2: T + ph, stroke: '#5B6B82' }));
    svg.appendChild(mk('line', { x1: L, x2: W - R, y1: T + ph, y2: T + ph, stroke: '#5B6B82' }));
    return svg;
  }
  function stat(label, value) {
    return el('div', { class: 'card' }, el('div', { class: 'muted', text: label }), el('div', { class: 'num', text: value }));
  }
  function load() {
    box.replaceChildren(el('div', { class: 'muted', text: 'Yuklanmoqda...' }));
    api('/stats/today').then((s) => {
    const hourly = s.hourly || [];
    const empty = !s.alerts && !s.sessions && !s.queues && !s.left && !hourly.some((h) => h.sessions || h.alerts);
    if (empty) { box.replaceChildren(el('div', { class: 'card', text: "Bugun hali signal ham, mehmon o'tirishi ham qayd etilmadi" })); return; }
    const acc = s.accuracy == null ? 'hali belgilanmagan' : Math.round(s.accuracy * 100) + '%';
    box.replaceChildren(el('div', null,
      el('div', { class: 'cards' },
        stat('Signallar', String(s.alerts ?? 0)),
        stat('Ketib qolganlar', String(s.left ?? 0)),
        stat("O'rtacha kutish", s.avg_wait_sec == null ? '-' : dur(s.avg_wait_sec)),
        stat('Eng uzoq kutish', s.max_wait_sec == null ? '-' : dur(s.max_wait_sec)),
        stat('Navbatlar', String(s.queues ?? 0))),
      el('div', { class: 'card', style: 'margin-bottom:18px' }, el('div', { class: 'muted', text: 'Signal aniqligi' }),
        el('div', { class: 'num', text: acc }),
        el('div', { class: 'msg', text: 'Tasdiqlangan: ' + (s.confirmed ?? 0) + ", noto'g'ri: " + (s.false ?? 0) })),
      el('div', { class: 'card' }, el('h2', { text: 'Soatlik grafik' }), chart(hourly),
        el('div', { class: 'legend' },
          el('span', null, el('i', { style: 'background:#1E3A7A' }), "O'tirishlar"),
          el('span', null, el('i', { style: 'background:#22D3EE' }), 'Signallar'),
          el('span', { class: 'muted', text: 'Gorizontal: soat (0-23)' })))));
    }).catch((e) => { if (e.message !== '401') retryBox(box, load); });
  }
  load();
  return null;
}

/* ---------- kameralarni ulash ---------- */
const BRANDS = [['hikvision', 'Hikvision / HiWatch', 554], ['dahua', 'Dahua / Imou', 554], ['tapo', 'TP-Link Tapo', 554],
  ['phone', 'Telefon (IP Webcam ilovasi)', 8080], ['other', "Boshqa IP-kamera", 554], ['manual', "Veb-kamera yoki to'liq manzil", null]];
const errText = (e, dflt) => e.detail || dflt;

function cameraCard(onChange) {
  const list = el('div');
  const formBox = el('div');
  const msg = el('div', { class: 'msg' });
  const bAdd = el('button', { class: 'btn accent', text: "Kamera qo'shish" });
  let cams = [];
  const marks = new Map();

  function paintState(s) {
    (s.cameras || []).forEach((c) => {
      const m = marks.get(c.id);
      if (m) { m.textContent = c.connected ? 'Ulangan' : "Aloqa yo'q"; m.className = 'badge' + (c.connected ? ' ok' : ' demo'); }
    });
  }
  function paint() {
    marks.clear();
    list.replaceChildren(...cams.map((c) => {
      const mark = el('span', { class: 'badge', text: '...' });
      marks.set(c.id, mark);
      const bEdit = el('button', { class: 'btn ghost', text: 'Tahrirlash' });
      const bDel = el('button', { class: 'btn ghost', text: "O'chirish" });
      bEdit.addEventListener('click', () => form(c));
      bDel.addEventListener('click', async () => {
        if (!confirm('"' + c.name + '" kamerasi va uning zonalari o\'chirilsinmi?')) return;
        try { await api('/cameras/' + c.id, { method: 'DELETE' }); formBox.replaceChildren(); await load(); }
        catch (e) { if (e.message !== '401') msg.textContent = "O'chirilmadi"; }
      });
      return el('div', { class: 'zl' },
        el('div', null, el('b', { text: c.name }), ' ', el('span', { class: 'muted', text: CAM_KIND[c.kind] === c.name ? '' : CAM_KIND[c.kind] }), ' ', mark, el('div', { class: 'msg addr', text: /^\d+$/.test(c.address) ? 'Veb-kamera ' + c.address : c.address })),
        el('div', { class: 'actions', style: 'margin:0' }, bEdit, bDel));
    }));
    if (!cams.length) list.replaceChildren(el('div', { class: 'muted', text: "Kamera yo'q" }));
    if (lastState) paintState(lastState);
  }
  async function load() {
    try { cams = await api('/cameras'); paint(); onChange(cams); }
    catch (e) { if (e.message !== '401') msg.textContent = 'Kameralar yuklanmadi'; }
  }
  function form(c) {
    msg.textContent = '';
    const k = c ? c.conf : { mode: 'ip', brand: 'hikvision', channel: 1 };
    const f = {
      name: el('input', { type: 'text', placeholder: 'Masalan: Kassa', value: c ? c.name : '' }),
      kind: el('select', null, Object.keys(CAM_KIND).map((x) => el('option', { value: x, text: CAM_KIND[x] }))),
      brand: el('select', null, BRANDS.map((b) => el('option', { value: b[0], text: b[1] }))),
      host: el('input', { type: 'text', placeholder: '192.168.1.64', value: k.host || '' }),
      port: el('input', { type: 'number', min: '1', max: '65535', style: 'width:100px', value: k.port || '' }),
      user: el('input', { type: 'text', placeholder: 'admin', autocomplete: 'off', value: k.user || '' }),
      password: el('input', { type: 'password', autocomplete: 'new-password', placeholder: c && c.has_password ? 'saqlangan' : '' }),
      channel: el('input', { type: 'number', min: '1', max: '64', style: 'width:90px', value: k.channel || 1 }),
      path: el('input', { type: 'text', placeholder: '/live/ch0', value: k.path || '' }),
      light: el('input', { type: 'checkbox' }),
      source: el('input', { type: 'text', style: 'width:100%', placeholder: '0 yoki rtsp://...', value: k.source || '' })
    };
    f.kind.value = c ? c.kind : 'hall';
    f.brand.value = k.mode === 'manual' ? 'manual' : k.brand;
    f.light.checked = !!k.light;
    const L = (t, i) => el('label', null, t, i);
    const lPort = L('Port', f.port), lCh = L('Kanal', f.channel), lPath = L("Oqim yo'li", f.path);
    const ip = el('div', null,
      el('div', { class: 'row' }, L('IP manzil', f.host), lPort, lCh, lPath),
      el('div', { class: 'row' }, L('Login', f.user), L('Parol', f.password)),
      el('label', { class: 'ck' }, f.light, "Yengil oqim (kompyuter sekin ishlasa)"));
    const man = el('label', { class: 'fld' }, "Manba: veb-kamera raqami, rtsp:// manzil yoki video fayl yo'li", f.source);
    const out = el('div', { class: 'msg' });
    const shot = el('div');
    const bTest = el('button', { class: 'btn', text: 'Ulanishni tekshirish' });
    const bSave = el('button', { class: 'btn accent', text: 'Saqlash' });
    const bNo = el('button', { class: 'btn ghost', text: 'Bekor qilish' });

    function sync() {
      const b = f.brand.value;
      ip.style.display = b === 'manual' ? 'none' : '';
      man.style.display = b === 'manual' ? '' : 'none';
      lPath.style.display = b === 'other' ? '' : 'none';
      lCh.style.display = b === 'hikvision' || b === 'dahua' ? '' : 'none';
      f.port.placeholder = String((BRANDS.find((x) => x[0] === b) || [])[2] || '');
    }
    f.brand.addEventListener('change', sync);
    sync();
    function body() {
      const b = f.brand.value;
      const o = { name: f.name.value.trim() || CAM_KIND[f.kind.value], kind: f.kind.value };
      if (b === 'manual') return Object.assign(o, { mode: 'manual', source: f.source.value.trim() });
      return Object.assign(o, { mode: 'ip', brand: b, host: f.host.value.trim(), port: f.port.value ? Number(f.port.value) : null,
        user: f.user.value.trim(), password: f.password.value === '' && c && c.has_password ? null : f.password.value,
        channel: Number(f.channel.value) || 1, light: f.light.checked, path: f.path.value.trim() });
    }
    async function busy(text, fn) {
      [bTest, bSave].forEach((b) => { b.disabled = true; });
      out.className = 'msg'; out.textContent = text;
      try { await fn(); }
      catch (e) { if (e.message !== '401') { out.className = 'err'; out.textContent = errText(e, 'Bajarilmadi, maydonlarni tekshiring'); } }
      [bTest, bSave].forEach((b) => { b.disabled = false; });
    }
    bTest.addEventListener('click', () => busy('Kameraga ulanmoqda...', async () => {
      shot.replaceChildren();
      const r = await api('/cameras/test', { method: 'POST', body: Object.assign(body(), { id: c ? c.id : null }) });
      out.className = r.ok ? 'good' : 'err';
      out.textContent = r.ok ? 'Kamera ulandi, tasvir keldi' : r.error;
      if (r.ok) shot.replaceChildren(el('img', { class: 'shot', src: r.image, alt: 'Kameradan kelgan kadr' }));
    }));
    bSave.addEventListener('click', () => busy('Saqlanmoqda...', async () => {
      await api('/cameras' + (c ? '/' + c.id : ''), { method: c ? 'PUT' : 'POST', body: body() });
      formBox.replaceChildren();
      msg.textContent = 'Kamera saqlandi';
      await load();
    }));
    bNo.addEventListener('click', () => formBox.replaceChildren());
    formBox.replaceChildren(el('div', { class: 'stage camform' },
      el('h3', { text: c ? c.name + ' kamerasini tahrirlash' : 'Yangi kamera' }),
      el('div', { class: 'row' }, L('Nomi', f.name), L('Joyi', f.kind), L('Kamera markasi', f.brand)),
      ip, man, el('div', { class: 'actions' }, bTest, bSave, bNo), out, shot));
  }
  bAdd.addEventListener('click', () => form(null));
  stateListeners.add(paintState);
  load();
  return el('div', { class: 'card section' }, el('h2', { text: 'Kameralar' }), list,
    el('div', { class: 'actions' }, bAdd), msg, formBox);
}

/* ---------- kassa dasturini ulash ---------- */
function posCard() {
  const prov = el('select', null, [['none', 'Ulanmagan'], ['poster', 'Poster POS'], ['webhook', 'Boshqa kassa, CRM yoki ERP (IP manzil)'], ['mock', 'Simulyator (demo)']]
    .map((x) => el('option', { value: x[0], text: x[1] })));
  const account = el('input', { type: 'text', placeholder: 'akkaunt nomi' });
  const url = el('input', { type: 'text', placeholder: 'http://192.168.1.20:8080/camora' });
  const token = el('input', { type: 'password', autocomplete: 'new-password' });
  const msg = el('div', { class: 'msg' });
  const save = el('button', { class: 'btn accent', text: 'Saqlash va ulash' });
  const L = (t, i) => el('label', { class: 'fld' }, t, i);
  const lAcc = L('Poster akkaunti', account), lUrl = L('Kassa dasturi manzili', url), lTok = L('Token', token);
  let had = false;
  function sync() {
    const p = prov.value;
    lAcc.style.display = p === 'poster' ? '' : 'none';
    lUrl.style.display = p === 'webhook' ? '' : 'none';
    lTok.style.display = p === 'poster' || p === 'webhook' ? '' : 'none';
  }
  function fill(c) {
    prov.value = c.provider === 'rest' ? 'webhook' : c.provider; account.value = c.account; url.value = c.url; had = c.has_token;
    token.value = ''; token.placeholder = had ? 'saqlangan' : '';
    sync();
  }
  prov.addEventListener('change', sync);
  save.addEventListener('click', async () => {
    save.disabled = true; msg.className = 'msg'; msg.textContent = 'Ulanmoqda...';
    try {
      const r = await api('/pos/config', { method: 'PUT', body: { provider: prov.value, account: account.value.trim(), url: url.value.trim(), token: token.value === '' && had ? null : token.value } });
      fill(r);
      const ok = !r.status.enabled || r.status.connected;
      msg.className = ok ? 'good' : 'err';
      msg.textContent = !r.status.enabled ? 'Kassa uzildi' : ok ? 'Ulandi. Bugungi cheklar: ' + r.status.orders_today : "Saqlandi, lekin kassa javob bermadi. Manzil va tokenni tekshiring.";
    } catch (e) { if (e.message !== '401') { msg.className = 'err'; msg.textContent = errText(e, 'Saqlanmadi, maydonlarni tekshiring'); } }
    save.disabled = false;
  });
  api('/pos/config').then(fill).catch(() => { msg.textContent = 'Kassa sozlamasi yuklanmadi'; });
  return el('div', { class: 'card section' }, el('h2', { text: 'Kassa dasturi' }), L('Tizim', prov), lAcc, lUrl, lTok,
    el('div', { class: 'actions' }, save), msg);
}

/* ---------- 5) Sozlamalar ---------- */
function viewSettings() {
  const demoBtn = el('button', { class: 'btn', text: '...' });
  const demoMsg = el('div', { class: 'msg' });
  const ROLES = ['staff', 'manager', 'owner'];
  const chats = {};
  ROLES.forEach((r) => { chats[r] = el('input', { type: 'text', placeholder: '123456789, 987654321' }); });
  const num = (min, max) => el('input', { type: 'number', min: String(min), max: String(max), style: 'width:110px' });
  const stageRows = [1, 2, 3].map((n) => {
    const r = { on: el('input', { type: 'checkbox' }), sec: num(5, 7200), demo: num(1, 600), to: {} };
    ROLES.forEach((k) => { r.to[k] = el('input', { type: 'checkbox' }); });
    r.node = el('div', { class: 'stage' },
      el('label', { class: 'ck' }, r.on, el('b', { text: n + '-bosqich' + (n === 1 ? ' (klipsiz)' : ' (klip bilan)') })),
      el('div', { class: 'row' }, el('label', null, 'Vaqt (s)', r.sec), el('label', null, 'Demo vaqti (s)', r.demo),
        ROLES.map((k) => el('label', { class: 'ck' }, r.to[k], ROLE_NAME[k]))));
    return r;
  });
  const rem = { on: el('input', { type: 'checkbox' }), sec: num(5, 7200), demo: num(1, 600) };
  const remNode = el('div', { class: 'stage' },
    el('label', { class: 'ck' }, rem.on, el('b', { text: '2-bosqichdan keyin bitta eslatma' })),
    el('div', { class: 'row' }, el('label', null, 'Necha soniyadan keyin', rem.sec), el('label', null, 'Demo vaqti (s)', rem.demo)));
  const stMsg = el('div', { class: 'msg' });
  const saveSt = el('button', { class: 'btn accent', text: 'Saqlash' });
  const chatMsg = el('div', { class: 'msg' });
  let settings = null;

  const saveChats = el('button', { class: 'btn accent', text: 'Saqlash' });

  async function put(body, msgEl) {
    if (!settings) { msgEl.textContent = 'Sozlamalar hali yuklanmagan'; return; }
    try {
      const r = await api('/settings', { method: 'PUT', body });
      settings = r && typeof r === 'object' ? Object.assign({}, settings, r) : Object.assign({}, settings, body);
      fill();
      msgEl.textContent = 'Saqlandi';
    } catch (e) { if (e.message !== '401') msgEl.textContent = 'Saqlanmadi'; }
  }
  function fill() {
    const c = settings.telegram_chats || {};
    ROLES.forEach((r) => { chats[r].value = (c[r] || []).join(', '); });
    const st = settings.stages;
    if (st) {
      st.stages.forEach((x, i) => {
        const r = stageRows[i];
        r.on.checked = x.on; r.sec.value = x.sec; r.demo.value = x.demo_sec;
        ROLES.forEach((k) => { r.to[k].checked = x.to.includes(k); });
      });
      rem.on.checked = st.remind.on; rem.sec.value = st.remind.sec; rem.demo.value = st.remind.demo_sec;
    }
    UNI.forEach((x) => { uni[x[0]].checked = !!(settings.uniform || {})[x[0]]; });
    demoBtn.textContent = 'Demo rejim: ' + (settings.demo ? 'yoniq' : "o'chiq");
    demoBtn.className = 'btn' + (settings.demo ? ' accent' : '');
  }
  const UNI = [['apron', 'Fartuk'], ['shoes', 'Ochiq shippak taqiqlangan'], ['head', 'Bosh kiyim']];
  const uni = {};
  UNI.forEach((x) => { uni[x[0]] = el('input', { type: 'checkbox' }); });
  const uniBtn = el('button', { class: 'btn accent', text: 'Saqlash' });
  const uniMsg = el('div', { class: 'msg' });
  uniBtn.addEventListener('click', () => put({ uniform: Object.fromEntries(UNI.map((x) => [x[0], uni[x[0]].checked])) }, uniMsg));
  demoBtn.addEventListener('click', () => put({ demo: !(settings && settings.demo) }, demoMsg));
  saveChats.addEventListener('click', () => {
    const out = {};
    for (const r of ROLES) {
      out[r] = chats[r].value.split(',').map((s) => s.trim()).filter(Boolean).map(Number);
      if (out[r].some((n) => !Number.isInteger(n))) { chatMsg.textContent = 'Faqat raqamlar, vergul bilan'; return; }
    }
    put({ telegram_chats: out }, chatMsg);
  });
  saveSt.addEventListener('click', () => {
    const stages = stageRows.map((r) => ({ on: r.on.checked, sec: Number(r.sec.value), demo_sec: Number(r.demo.value), to: ROLES.filter((k) => r.to[k].checked) }));
    if (stages.some((x) => !x.to.length)) { stMsg.textContent = 'Har bosqichga kamida bitta qabul qiluvchi tanlang'; return; }
    for (const key of ['sec', 'demo_sec']) {
      const t = stages.filter((x) => x.on).map((x) => x[key]);
      if (t.some((v, i) => i && v <= t[i - 1])) { stMsg.textContent = "Bosqich vaqtlari o'sib borishi kerak"; return; }
    }
    put({ stages: { stages, remind: { on: rem.on.checked, sec: Number(rem.sec.value), demo_sec: Number(rem.demo.value) } } }, stMsg);
  });

  const ed = zoneEditor();
  $view.append(el('h1', { text: 'Sozlamalar' }),
    cameraCard((cams) => ed.setCameras(cams)), ed.node, posCard(),
    el('div', { class: 'card section' }, el('h2', { text: 'Demo rejim' }), demoBtn, demoMsg),
    el('div', { class: 'card section' }, el('h2', { text: 'Kiyim qoidalari' }),
      UNI.map((x) => el('label', { class: 'ck' }, uni[x[0]], x[1])),
      el('div', { class: 'msg', text: 'Faqat joyi "Oshxona" deb belgilangan kamerada ishlaydi. Signal menejerga boradi.' }), el('div', { class: 'actions' }, uniBtn), uniMsg),
    el('div', { class: 'card section' }, el('h2', { text: 'Telegram chat raqamlari' }),
      ROLES.map((r) => el('label', { class: 'fld' }, ROLE_NAME[r], chats[r])),
      el('div', { class: 'msg', text: "Menejer yoki ega bo'sh qolsa, biri ikkinchisining xabarini oladi." }), el('div', { class: 'actions' }, saveChats), chatMsg),
    el('div', { class: 'card section' }, el('h2', { text: 'Kutish bosqichlari' }), stageRows.map((r) => r.node), remNode,
      el('div', { class: 'actions' }, saveSt), stMsg));
  api('/settings').then((s) => { settings = s; fill(); }).catch(() => { demoMsg.textContent = 'Sozlamalar yuklanmadi'; });
  return ed.cleanup;
}

/* ---------- zona muharriri ---------- */
function zoneEditor() {
  const canvas = el('canvas');
  const ctx = canvas.getContext('2d');
  const listBox = el('div');
  const formBox = el('div');
  const msg = el('div', { class: 'msg' });
  const bNew = el('button', { class: 'btn accent', text: 'Yangi zona' });
  const bClose = el('button', { class: 'btn ghost', text: 'Yopish', disabled: true });
  const bCancel = el('button', { class: 'btn ghost', text: 'Bekor qilish', disabled: true });
  const camSel = el('select', { 'aria-label': 'Kamera' });
  let allZones = [];
  let zones = [];
  let pts = [];
  let drawing = false;
  let closed = false;
  const bg = new Image();
  let bgOk = false;

  function size() {
    const w = canvas.parentElement ? canvas.parentElement.clientWidth : 0;
    if (!w) return;
    const ratio = bgOk && bg.naturalWidth ? bg.naturalHeight / bg.naturalWidth : 9 / 16;
    canvas.width = Math.round(w);
    canvas.height = Math.round(w * ratio);
  }
  function path(poly) {
    ctx.beginPath();
    poly.forEach((p, i) => { const x = p[0] * canvas.width, y = p[1] * canvas.height; if (i) ctx.lineTo(x, y); else ctx.moveTo(x, y); });
  }
  function draw() {
    size();
    ctx.clearRect(0, 0, canvas.width, canvas.height);
    if (bgOk) ctx.drawImage(bg, 0, 0, canvas.width, canvas.height);
    else { ctx.fillStyle = '#FFFFFF'; ctx.font = '14px sans-serif'; ctx.fillText('Kadr yuklanmadi', 12, 24); }
    zones.forEach((z) => {
      if (!z.polygon || z.polygon.length < 2) return;
      path(z.polygon); ctx.closePath();
      ctx.fillStyle = 'rgba(34,211,238,0.22)'; ctx.fill();
      ctx.strokeStyle = '#22D3EE'; ctx.lineWidth = 2; ctx.stroke();
      const p = z.polygon[0];
      ctx.fillStyle = '#22D3EE'; ctx.font = 'bold 13px sans-serif';
      ctx.fillText(z.name, p[0] * canvas.width + 4, p[1] * canvas.height - 6);
    });
    if (pts.length) {
      path(pts);
      if (closed) { ctx.closePath(); ctx.fillStyle = 'rgba(255,255,255,0.25)'; ctx.fill(); }
      ctx.strokeStyle = '#FFFFFF'; ctx.lineWidth = 2; ctx.stroke();
      pts.forEach((p) => { ctx.beginPath(); ctx.arc(p[0] * canvas.width, p[1] * canvas.height, 4, 0, 7); ctx.fillStyle = '#FFFFFF'; ctx.fill(); });
    }
  }
  function loadBg() {
    bgOk = false;
    if (!camSel.value) { draw(); return; }
    bg.onload = () => { bgOk = true; draw(); };
    bg.onerror = () => { bgOk = false; draw(); };
    bg.src = '/api/cameras/' + camSel.value + '/snapshot.jpg?t=' + Date.now();
  }
  function paintList() {
    if (!zones.length) { listBox.replaceChildren(el('div', { class: 'muted', text: "Zonalar yo'q" })); return; }
    listBox.replaceChildren(...zones.map((z) => {
      const b = el('button', { class: 'btn ghost', text: "O'chirish" });
      b.addEventListener('click', async () => {
        if (!confirm('"' + z.name + '" zonasi o\'chirilsinmi?')) return;
        try { await api('/zones/' + encodeURIComponent(z.id), { method: 'DELETE' }); await loadZones(); }
        catch (e) { if (e.message !== '401') msg.textContent = "O'chirilmadi"; }
      });
      return el('div', { class: 'zl' }, el('div', null, el('b', { text: z.name }), ' ', el('span', { class: 'muted', text: (z.kind === 'queue' ? 'Navbat' : 'Stol') + (z.pos_table ? ' · Kassa: ' + z.pos_table : '') })), b);
    }));
  }
  function pick() {
    zones = allZones.filter((z) => String(z.camera_id) === camSel.value);
    paintList(); draw();
  }
  function setCameras(cams) {
    const was = camSel.value;
    camSel.replaceChildren(...cams.map((c) => el('option', { value: c.id, text: c.name })));
    if (cams.some((c) => String(c.id) === was)) camSel.value = was;
    reset(); loadBg(); loadZones();
  }
  camSel.addEventListener('change', () => { reset(); msg.textContent = ''; loadBg(); pick(); });
  async function loadZones() {
    try { allZones = await api('/zones'); pick(); }
    catch (e) { if (e.message !== '401') msg.textContent = 'Zonalar yuklanmadi'; }
  }
  function reset() {
    pts = []; drawing = false; closed = false;
    bClose.disabled = true; bCancel.disabled = true; bNew.disabled = false;
    formBox.replaceChildren(); draw();
  }
  function closePoly() {
    if (!drawing || closed) return;
    if (pts.length < 3) { msg.textContent = 'Kamida 3 nuqta kerak'; return; }
    closed = true; drawing = false; bClose.disabled = true; msg.textContent = '';
    draw(); showForm();
  }
  function showForm() {
    const tableName = (zones.length + 1) + '-stol';
    const name = el('input', { type: 'text', placeholder: 'Masalan: 1-stol', value: tableName });
    let nameTouched = false;
    name.addEventListener('input', () => { nameTouched = true; });
    const kind = el('select', null, el('option', { value: 'table', text: 'Stol' }), el('option', { value: 'queue', text: 'Navbat' }));
    /* standartlar app/rules.py dan: 2-bosqich 180 s, o'tirish 20 s, navbat 3 kishi / 30 s */
    const wait = el('input', { type: 'number', min: '0', placeholder: 'standart: 180 s' });
    const seat = el('input', { type: 'number', min: '0', placeholder: 'standart: 20 s' });
    const qn = el('input', { type: 'number', min: '0', placeholder: 'standart: 3 kishi' });
    const qs = el('input', { type: 'number', min: '0', placeholder: 'standart: 30 s' });
    const posT = el('input', { type: 'text', placeholder: "bo'sh = chek tekshirilmaydi" });
    const tblRow = el('div', { class: 'row' }, el('label', null, '2-bosqich vaqti (s)', wait), el('label', null, "O'tirish vaqti (s)", seat), el('label', null, 'Kassadagi stol raqami', posT));
    const qRow = el('div', { class: 'row', style: 'display:none' }, el('label', null, 'Odam soni', qn), el('label', null, 'Vaqt (s)', qs));
    kind.addEventListener('change', () => {
      if (!nameTouched) name.value = kind.value === 'queue' ? 'Kassa navbati' : tableName;
      tblRow.style.display = kind.value === 'table' ? '' : 'none';
      qRow.style.display = kind.value === 'queue' ? '' : 'none';
    });
    const num = (i) => (i.value.trim() === '' ? null : Number(i.value));
    const save = el('button', { class: 'btn accent', text: 'Zonani saqlash' });
    save.addEventListener('click', async () => {
      if (!name.value.trim()) { msg.textContent = 'Zona nomini kiriting'; return; }
      const t = kind.value === 'table';
      const body = {
        name: name.value.trim(), kind: kind.value, camera_id: Number(camSel.value),
        polygon: pts.map((p) => [p[0], p[1]]),
        wait_sec: t ? num(wait) : null, seat_sec: t ? num(seat) : null,
        queue_n: t ? null : num(qn), queue_sec: t ? null : num(qs),
        pos_table: t && posT.value.trim() ? posT.value.trim() : null
      };
      try { await api('/zones', { method: 'POST', body }); reset(); msg.textContent = 'Zona saqlandi'; await loadZones(); }
      catch (e) { if (e.message !== '401') msg.textContent = 'Zona saqlanmadi' + (e.detail ? ': ' + e.detail : ''); }
    });
    formBox.replaceChildren(el('div', { class: 'row' }, el('label', null, 'Nom', name), el('label', null, 'Tur', kind)), tblRow, qRow, save);
  }

  bNew.addEventListener('click', () => {
    reset(); drawing = true; bNew.disabled = true; bClose.disabled = false; bCancel.disabled = false;
    msg.textContent = 'Kadrga bosib nuqta qo\'ying. Ikki marta bosish yoki "Yopish" ko\'pburchakni yopadi.';
  });
  bClose.addEventListener('click', closePoly);
  bCancel.addEventListener('click', () => { reset(); msg.textContent = ''; });
  canvas.addEventListener('click', (e) => {
    if (!drawing) return;
    const r = canvas.getBoundingClientRect();
    const x = Math.min(1, Math.max(0, (e.clientX - r.left) / r.width));
    const y = Math.min(1, Math.max(0, (e.clientY - r.top) / r.height));
    pts.push([x, y]);
    draw();
  });
  canvas.addEventListener('dblclick', () => {
    if (!drawing) return;
    pts.pop(); /* ikkinchi bosish bir xil nuqtani takrorlagan */
    closePoly();
  });
  const onResize = () => draw();
  window.addEventListener('resize', onResize);
  const onKey = (e) => {
    if (!drawing) return;
    const tag = e.target && e.target.tagName;
    if (tag === 'INPUT' || tag === 'SELECT' || tag === 'TEXTAREA') return;
    if (e.key === 'Enter') {
      if (tag === 'BUTTON') return;
      e.preventDefault(); closePoly();
    } else if (e.key === 'Escape') {
      reset(); msg.textContent = '';
    } else if (e.key === 'Backspace') {
      e.preventDefault();
      pts.pop(); draw();
    }
  };
  document.addEventListener('keydown', onKey);

  const node = el('div', { class: 'card section' },
    el('h2', { text: 'Zona muharriri' }),
    el('div', { class: 'actions', style: 'margin-top:0' }, camSel, bNew, bClose, bCancel,
      el('button', { class: 'btn ghost', text: 'Kadrni yangilash', onclick: loadBg })),
    el('div', { class: 'canvaswrap' }, canvas),
    el('div', { class: 'msg', text: 'Enter: yopish · Esc: bekor · Backspace: oxirgi nuqta' }), msg, formBox,
    el('h2', { style: 'margin-top:16px', text: 'Mavjud zonalar' }), listBox);
  return { node, setCameras, cleanup: () => { window.removeEventListener('resize', onResize); document.removeEventListener('keydown', onKey); } };
}

/* ---------- boshlash ---------- */
(async function init() {
  try {
    await api('/me', { noAuth: true });
    startApp();
  } catch (e) {
    showLogin();
  }
})();
