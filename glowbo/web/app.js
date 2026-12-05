'use strict';
/* Glowbo UI: one websocket, server pushes full state snapshots, we send commands. */

const $ = (s, el = document) => el.querySelector(s);
const $$ = (s, el = document) => [...el.querySelectorAll(s)];
const cap = s => s.charAt(0).toUpperCase() + s.slice(1).replace(/-/g, ' ');
const css = ([r, g, b]) => `rgb(${r | 0},${g | 0},${b | 0})`;

const WHITES = [[2200, 'Candle'], [2700, 'Warm'], [3500, 'Soft'], [4300, 'Neutral'], [5500, 'Day'], [6500, 'Cool']];
const DAYS = ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun'];
const SCENES = [
  { name: 'Relax', all: { kelvin: 2700, bri: 150 } },
  { name: 'Focus', all: { kelvin: 4600, bri: 254 } },
  { name: 'Movie', all: { kelvin: 2200, bri: 35 } },
  { name: 'Night', all: { kelvin: 2000, bri: 4 } },
  { name: 'Gaming', each: [{ rgb: [130, 40, 255], bri: 210 }, { rgb: [0, 190, 255], bri: 210 }] },
  { name: 'Sunset', each: [{ rgb: [255, 100, 20], bri: 190 }, { rgb: [255, 30, 110], bri: 170 }] },
  { name: 'Ocean', each: [{ rgb: [0, 110, 255], bri: 170 }, { rgb: [0, 220, 180], bri: 150 }] },
  { name: 'Purple haze', all: { rgb: [150, 50, 255], bri: 180 } },
];

let state = null;
let ws = null;
let live = false;
let access = null; // {allowed, local, network, code?, urls?} from /api/access
const cards = new Map();

/* ------------------------------------------------------------ transport */

async function checkAccess() {
  try { access = await (await fetch('/api/access', { cache: 'no-store' })).json(); } catch { /* engine down */ }
  return access;
}

async function connect() {
  const a = await checkAccess();
  if (a && !a.allowed) { live = false; renderConn(); askCode(); return; }
  ws = new WebSocket(`${location.protocol === 'https:' ? 'wss' : 'ws'}://${location.host}/ws`);
  ws.onopen = () => { live = true; renderConn(); };
  ws.onclose = () => { live = false; renderConn(); setTimeout(connect, 1500); };
  ws.onmessage = ev => {
    let m;
    try { m = JSON.parse(ev.data); } catch { return; }
    if (m.type === 'state') { state = m; render(); }
    else if (m.type === 'scan_result') renderScan(m.devices, !!m.manual);
    else if (m.type === 'pair_result') onPaired(m);
    else if (m.type === 'notice') toast(m.message);
    else if (m.type === 'cue_result' && !m.queued) toast(`Cue not queued: ${m.reason || 'busy'}`, true);
    else if (m.type === 'error') toast(m.message, true);
  };
}
const send = obj => { if (live) ws.send(JSON.stringify(obj)); };

// Per-key throttle with a trailing call, so a drag sends ~16 updates/s and always ends on the final value.
const throttles = new Map();
function throttled(key, fn, ms = 60) {
  let t = throttles.get(key);
  if (!t) { t = { last: 0, timer: null, fn: null }; throttles.set(key, t); }
  t.fn = fn;
  const wait = t.last + ms - performance.now();
  if (wait <= 0) { t.last = performance.now(); fn(); }
  else if (!t.timer) t.timer = setTimeout(() => { t.timer = null; t.last = performance.now(); t.fn(); }, wait);
}

// Don't let incoming state yank a control the user is dragging.
function trackBusy(el) {
  const mark = () => { el._busy = performance.now() + 700; };
  ['pointerdown', 'input', 'keydown', 'focus'].forEach(e => el.addEventListener(e, mark));
}
const idle = el => !(el._busy > performance.now());
function setVal(el, v) { if (v != null && idle(el) && String(el.value) !== String(v)) el.value = v; }

/* ------------------------------------------------------------ colour helpers */

function hsv2rgb(h, s, v) {
  const i = Math.floor(h * 6), f = h * 6 - i, p = v * (1 - s), q = v * (1 - f * s), t = v * (1 - (1 - f) * s);
  const [r, g, b] = [[v, t, p], [q, v, p], [p, v, t], [p, q, v], [t, p, v], [v, p, q]][((i % 6) + 6) % 6];
  return [Math.round(r * 255), Math.round(g * 255), Math.round(b * 255)];
}
function rgb2hsv(r, g, b) {
  r /= 255; g /= 255; b /= 255;
  const mx = Math.max(r, g, b), mn = Math.min(r, g, b), d = mx - mn;
  let h = 0;
  if (d) {
    if (mx === r) h = ((g - b) / d) % 6; else if (mx === g) h = (b - r) / d + 2; else h = (r - g) / d + 4;
    h /= 6; if (h < 0) h += 1;
  }
  return [h, mx ? d / mx : 0, mx];
}
function kelvinRgb(k) {
  const t = k / 100;
  let r, g, b;
  if (t <= 66) { r = 255; g = 99.47 * Math.log(t) - 161.12; } else { r = 329.7 * (t - 60) ** -0.1332; g = 288.12 * (t - 60) ** -0.0755; }
  if (t >= 66) b = 255; else if (t <= 19) b = 0; else b = 138.52 * Math.log(t - 10) - 305.04;
  return [r, g, b].map(c => Math.max(0, Math.min(255, c)));
}

let wheelImg = null;
function wheelSource() {
  if (wheelImg) return wheelImg;
  const W = 440, R = W / 2, c = document.createElement('canvas');
  c.width = c.height = W;
  const ctx = c.getContext('2d'), img = ctx.createImageData(W, W), d = img.data;
  for (let y = 0; y < W; y++) for (let x = 0; x < W; x++) {
    const dx = x + 0.5 - R, dy = y + 0.5 - R, dist = Math.hypot(dx, dy), i = (y * W + x) * 4;
    if (dist > R) continue;
    const [r, g, b] = hsv2rgb((Math.atan2(dy, dx) / (2 * Math.PI) + 1) % 1, Math.min(1, dist / R), 1);
    d[i] = r; d[i + 1] = g; d[i + 2] = b; d[i + 3] = Math.round(Math.min(1, R - dist) * 255);
  }
  ctx.putImageData(img, 0, 0);
  return (wheelImg = c);
}

/* ------------------------------------------------------------ light cards */

const light = id => state && state.lights.find(l => l.address === id);

function makeCard(l) {
  const id = l.address;
  const el = document.createElement('article');
  el.className = 'light card';
  el.innerHTML = `
    <div class="glow"></div>
    <div class="row top">
      <div class="bulb"></div>
      <div class="grow">
        <h3 class="name" title="Double-click to rename"></h3>
        <div class="status"><span class="dot"></span><span class="status-text"></span><span class="kind-badge"></span></div>
      </div>
      <button class="pwr" aria-label="On or off"></button>
      <button class="more ghost" aria-label="More">···</button>
    </div>
    <div class="menu" hidden>
      <button data-act="rename">Rename</button>
      <button data-act="reconnect">Reconnect</button>
      <button data-act="release">Release to phone</button>
      <button data-act="repair">Re-pair…</button>
      <button data-act="forget" class="danger">Forget</button>
    </div>
    <input type="range" class="bri" min="1" max="254" aria-label="Brightness">
    <div class="tabs">
      <button data-tab="color">Color</button><button data-tab="white">White</button><button data-tab="fx">Effects</button>
    </div>
    <div class="pane" data-pane="color">
      <div class="wheel-wrap"><canvas class="wheel" width="440" height="440"></canvas><div class="marker" hidden></div></div>
    </div>
    <div class="pane" data-pane="white" hidden>
      <input type="range" class="kelvin" min="2000" max="6500" step="50" aria-label="Color temperature">
      <div class="chips whites"></div>
    </div>
    <div class="pane" data-pane="fx" hidden>
      <div class="fx-grid"></div>
      <select class="fx-select" aria-label="Effect" hidden></select>
      <label class="inline small muted">Speed <input type="range" class="fx-speed" min="0" max="254"></label>
    </div>
    <div class="meta small muted"></div>`;
  const c = {
    el, id, drag: false, dragEnd: -Infinity, tabInit: false,
    name: $('.name', el), statusText: $('.status-text', el), dot: $('.dot', el), pwr: $('.pwr', el),
    bri: $('.bri', el), kelvin: $('.kelvin', el), wheel: $('.wheel', el), marker: $('.marker', el),
    fxSpeed: $('.fx-speed', el), meta: $('.meta', el), menu: $('.menu', el),
  };
  c.wheel.getContext('2d').drawImage(wheelSource(), 0, 0);
  const ids = [id];

  c.pwr.onclick = () => { const L = light(id); send({ type: 'set', ids, on: !(L && L.on), transition_ms: 400 }); };
  trackBusy(c.bri);
  c.bri.oninput = () => throttled('bri' + id, () => send({ type: 'set', ids, bri: +c.bri.value, transition_ms: 150 }));
  trackBusy(c.kelvin);
  c.kelvin.oninput = () => throttled('k' + id, () => send({ type: 'set', ids, kelvin: +c.kelvin.value, transition_ms: 150 }));

  const pick = ev => {
    const r = c.wheel.getBoundingClientRect(), R = r.width / 2;
    let dx = ev.clientX - r.left - R, dy = ev.clientY - r.top - R;
    const d = Math.hypot(dx, dy);
    if (d > R) { dx *= R / d; dy *= R / d; }
    const h = (Math.atan2(dy, dx) / (2 * Math.PI) + 1) % 1, s = Math.min(1, d / R), rgb = hsv2rgb(h, s, 1);
    placeMarker(c, h, s, rgb);
    throttled('w' + id, () => send({ type: 'set', ids, rgb, transition_ms: 150 }));
  };
  c.wheel.addEventListener('pointerdown', ev => { c.drag = true; c.wheel.setPointerCapture(ev.pointerId); pick(ev); });
  c.wheel.addEventListener('pointermove', ev => { if (c.drag) pick(ev); });
  const end = () => { c.drag = false; c.dragEnd = performance.now(); };
  c.wheel.addEventListener('pointerup', end);
  c.wheel.addEventListener('pointercancel', end);

  $$('.tabs button', el).forEach(b => { b.onclick = () => setTab(c, b.dataset.tab); });

  const wh = $('.whites', el);
  WHITES.forEach(([k, label]) => {
    const b = document.createElement('button');
    b.className = 'chip white'; b.textContent = label; b.style.setProperty('--chip', css(kelvinRgb(k)));
    b.onclick = () => send({ type: 'set', ids, kelvin: k, transition_ms: 600 });
    wh.append(b);
  });

  c.fxKey = null;
  const fxSel = $('.fx-select', el);
  trackBusy(fxSel);
  fxSel.onchange = () => send({ type: 'set', ids, effect: fxSel.value });
  trackBusy(c.fxSpeed);
  c.fxSpeed.oninput = () => throttled('fs' + id, () => {
    const L = light(id);
    send({ type: 'set', ids, effect_speed: +c.fxSpeed.value, ...(L && L.effect !== 'none' ? { effect: L.effect } : {}) });
  });

  $('.more', el).onclick = e => { e.stopPropagation(); c.menu.hidden = !c.menu.hidden; };
  c.menu.onclick = e => e.stopPropagation();
  document.addEventListener('click', () => { c.menu.hidden = true; });
  $('[data-act=rename]', el).onclick = () => { c.menu.hidden = true; rename(id); };
  c.name.ondblclick = () => rename(id);
  $('[data-act=reconnect]', el).onclick = () => { c.menu.hidden = true; send({ type: 'reconnect', ids }); };
  $('[data-act=release]', el).onclick = () => { c.menu.hidden = true; send({ type: 'release', ids }); };
  $('[data-act=repair]', el).onclick = () => {
    c.menu.hidden = true;
    const L = light(id);
    if (confirm(`Re-pair ${L ? L.name : id}?\n\n1. On your phone: Hue app → Settings → Voice assistants → Amazon Alexa → Make discoverable\n` +
      '2. Close the Hue app\n3. Click OK within a minute\n\nGlowbo drops the old pairing and pairs fresh. Needed after some Hue firmware updates.')) {
      send({ type: 'pair', address: id });
      toast(`Re-pairing ${L ? L.name : id}…`);
    }
  };
  $('[data-act=forget]', el).onclick = () => {
    c.menu.hidden = true;
    const L = light(id);
    if (confirm(`Forget ${L ? L.name : id}?\n\nWindows keeps the pairing, so you can add it back any time.`)) send({ type: 'forget', address: id });
  };
  setTab(c, 'color');
  return c;
}

function setTab(c, tab) {
  c.tab = tab;
  $$('.tabs button', c.el).forEach(b => b.classList.toggle('active', b.dataset.tab === tab));
  $$('.pane', c.el).forEach(p => { p.hidden = p.dataset.pane !== tab; });
}

function placeMarker(c, h, s, rgb) {
  const a = h * 2 * Math.PI;
  c.marker.style.left = `${50 + Math.cos(a) * s * 50}%`;
  c.marker.style.top = `${50 + Math.sin(a) * s * 50}%`;
  c.marker.style.background = css(rgb);
  c.marker.hidden = false;
}

function statusLabel(l) {
  switch (l.status) {
    case 'connected': return 'Connected';
    case 'connecting': return 'Connecting…';
    case 'released': return 'Released · reconnects when you use it';
    case 'offline': return l.error ? `Can't reach it: ${l.error}` : 'Offline';
    case 'locked': return `Locked: ${l.error || 'firmware update or needs re-pairing'}`;
    default: return 'Starting…';
  }
}

function updateCard(c, l) {
  const rgb = l.rgb || [255, 200, 140];
  const on = !!l.on;
  c.el.style.setProperty('--c', css(rgb));
  c.el.style.setProperty('--a', on ? (0.3 + 0.7 * (l.bri || 0) / 254).toFixed(3) : 0);
  c.el.classList.toggle('off', !on);
  c.el.classList.toggle('dim', l.status !== 'connected');
  if (c.name.textContent !== l.name) c.name.textContent = l.name;
  c.dot.className = 'dot ' + l.status;
  c.statusText.textContent = statusLabel(l);
  c.pwr.classList.toggle('on', on);
  setVal(c.bri, l.bri);
  setVal(c.kelvin, l.kelvin);
  setVal(c.fxSpeed, l.effect_speed);
  if (!c.drag && performance.now() - c.dragEnd > 900) {
    if (l.mode === 'xy') { const [h, s] = rgb2hsv(...rgb); placeMarker(c, h, s, rgb); }
    else c.marker.hidden = true;
  }
  $$('.fx', c.el).forEach(b => b.classList.toggle('active', b.dataset.fx === (l.effect || 'none')));
  $$('.white', c.el).forEach((b, i) => b.classList.toggle('active', l.mode === 'ct' && Math.abs((l.kelvin || 0) - WHITES[i][0]) < 120));
  const bits = [l.model && `Model ${l.model}`, l.firmware && `fw ${l.firmware}`, l.caps && l.caps.host];
  if (l.status === 'connected' && l.write_rate) bits.push(`${l.write_rate.toFixed(0)} updates/s`);
  if (l.status === 'connected' && l.write_ms != null) bits.push(`${Math.round(l.write_ms)} ms/write`);
  c.meta.textContent = bits.filter(Boolean).join(' · ');
  if (!c.tabInit && l.status === 'connected') {
    c.tabInit = true;
    setTab(c, l.effect && l.effect !== 'none' ? 'fx' : l.mode === 'ct' ? 'white' : 'color');
  }
  applyCaps(c, l);
}

// Each kind of light says what it can do; the card only shows what applies.
function applyCaps(c, l) {
  const caps = l.caps || {};
  const effects = caps.effects || [];
  const key = effects.join('|');
  const grid = $('.fx-grid', c.el), sel = $('.fx-select', c.el);
  if (c.fxKey !== key) {
    c.fxKey = key;
    grid.innerHTML = '';
    sel.innerHTML = '';
    const many = effects.length > 15;
    grid.hidden = many;
    sel.hidden = !many;
    ['none', ...effects].forEach(name => {
      if (many) {
        const o = document.createElement('option');
        o.value = name; o.textContent = name === 'none' ? 'No effect' : name;
        sel.append(o);
      } else {
        const b = document.createElement('button');
        b.className = 'chip fx'; b.dataset.fx = name; b.textContent = name === 'none' ? 'Off' : cap(name);
        b.onclick = () => send({ type: 'set', ids: [l.address], effect: name });
        grid.append(b);
      }
    });
  }
  if (!sel.hidden) setVal(sel, l.effect || 'none');
  const has = { color: caps.color !== false, white: caps.ct !== false, fx: effects.length > 0 };
  $$('.tabs button', c.el).forEach(b => { b.hidden = !has[b.dataset.tab]; });
  $('.tabs', c.el).hidden = !(has.color || has.white || has.fx);
  if (!has[c.tab]) setTab(c, ['color', 'white', 'fx'].find(t => has[t]) || 'color');
  const [kmin, kmax] = caps.ct_k || [2000, 6500];
  if (+c.kelvin.min !== kmin || +c.kelvin.max !== kmax) { c.kelvin.min = kmin; c.kelvin.max = kmax; }
  $$('.white', c.el).forEach((b, i) => { b.hidden = WHITES[i][0] < kmin - 60 || WHITES[i][0] > kmax + 60; });
  $('[data-act=release]', c.el).hidden = !caps.release;
  $('[data-act=repair]', c.el).hidden = l.kind !== 'hue-ble';
  $('[data-act=rename]', c.el).hidden = caps.rename === false;
  $('.kind-badge', c.el).textContent = caps.label || '';
}

function rename(id) {
  const L = light(id);
  const n = prompt('Light name (saved on the bulb, so the Hue app sees it too)', L ? L.name : '');
  if (n && n.trim()) send({ type: 'rename', address: id, name: n.trim() });
}

/* ------------------------------------------------------------ render */

function renderConn() {
  const el = $('#conn');
  if (!live) {
    el.textContent = access && !access.allowed ? 'Needs the access code' : 'App not running · retrying…';
    el.classList.add('down');
    return;
  }
  el.classList.remove('down');
  if (!state) { el.textContent = 'Connected'; return; }
  const n = state.lights.length, up = state.lights.filter(l => l.status === 'connected').length;
  el.textContent = n ? `${up} of ${n} light${n === 1 ? '' : 's'} connected` : 'No lights yet';
}

function render() {
  renderConn();
  const anyHeld = state.lights.some(l => ['connected', 'connecting'].includes(l.status));
  $('#holdBtn').textContent = anyHeld ? 'Release to phone' : 'Connect lights';
  $('#holdBtn').hidden = !state.lights.some(l => l.caps && l.caps.release);

  const host = $('#lights'), seen = new Set();
  state.lights.forEach(l => {
    seen.add(l.address);
    let c = cards.get(l.address);
    if (!c) { c = makeCard(l); cards.set(l.address, c); host.append(c.el); }
    updateCard(c, l);
  });
  for (const [id, c] of cards) if (!seen.has(id)) { c.el.remove(); cards.delete(id); }
  $('#empty').hidden = state.lights.length > 0;

  const ons = state.lights.filter(l => l.on);
  $('#allPwr').classList.toggle('on', ons.length > 0);
  if (ons.length) setVal($('#allBri'), Math.round(ons.reduce((a, l) => a + (l.bri || 0), 0) / ons.length));
  $('.master').style.setProperty('--c', ons.length ? css(ons[0].rgb) : '#c4b5fd');

  renderSync();
  if (moodData) renderMoods();
  renderCues();
  renderRules();
  renderSettings();
}

/* ------------------------------------------------------------ scenes */

function renderScenes() {
  const host = $('#scenes');
  SCENES.forEach(sc => {
    const b = document.createElement('button');
    b.className = 'scene';
    const cols = (sc.all ? [sc.all] : sc.each).map(p => css(p.rgb || kelvinRgb(p.kelvin)));
    b.style.setProperty('--g', cols.length > 1 ? `linear-gradient(135deg, ${cols.join(',')})` : cols[0]);
    b.style.setProperty('--sw-glow', cols[0]);
    b.innerHTML = '<span class="sw"></span><span></span>';
    b.lastChild.textContent = sc.name;
    b.onclick = () => applyScene(sc);
    host.append(b);
  });
}

function applyScene(sc) {
  if (state.active_sync) send({ type: 'sync', mode: 'off', restore: false });
  state.lights.forEach((l, i) => {
    const p = sc.all || sc.each[i % sc.each.length];
    send({ type: 'set', ids: [l.address], on: true, transition_ms: 900, ...p });
  });
}

/* ------------------------------------------------------------ sync */

const syncTab = { cur: 'screen' };

function assignRows(host, key, options, current, onPick, extra) {
  // extra(light): options only that light has, listed first
  const sig = state.lights.map(l => l.address + l.name + (extra ? extra(l).join() : '')).join('|') + options.join();
  if (host._sig !== sig) {
    host._sig = sig;
    host.innerHTML = '';
    state.lights.forEach(l => {
      const row = document.createElement('div');
      row.className = 'assign-row'; row.dataset.id = l.address;
      row.innerHTML = '<span class="who"></span><div class="seg"></div>';
      $('.who', row).textContent = l.name;
      [...(extra ? extra(l) : []), ...options].forEach(o => {
        const b = document.createElement('button');
        b.textContent = cap(o); b.dataset.v = o;
        if (o === 'edges') b.title = 'Each LED follows the edge of the screen nearest to it';
        b.onclick = () => onPick(l.address, o);
        $('.seg', row).append(b);
      });
      host.append(row);
    });
  }
  $$('.assign-row', host).forEach(row => {
    $$('button', row).forEach(b => b.classList.toggle('active', b.dataset.v === current[row.dataset.id]));
  });
}

function renderSync() {
  const mode = state.active_sync || 'off';
  $$('#syncMode button').forEach(b => b.classList.toggle('active', b.dataset.mode === mode));
  $('#sync').classList.toggle('running', !!state.active_sync);
  $('#syncBlurb').textContent = mode === 'screen' ? 'The room is following your screen.'
    : mode === 'music' ? 'The room is reacting to what you are playing.'
    : mode === 'mood' ? `Playing the ${state.mood.current.name} mood.`
    : 'Let the room follow your screen or your music, or play a mood.';

  // screen
  const s = state.screen, o = s.opts;
  const sel = $('#scMonitor'), key = JSON.stringify(s.monitors);
  if (sel._key !== key) {
    sel._key = key;
    sel.innerHTML = s.monitors.map(m => `<option value="${m.id}">${m.name} · ${m.width}×${m.height}</option>`).join('');
  }
  setVal(sel, o.monitor);
  setVal($('#scFps'), o.fps); $('#scFpsVal').textContent = `${o.fps}/s`;
  setVal($('#scIntensity'), o.intensity);
  setVal($('#scSat'), o.saturation);
  setVal($('#scSmooth'), o.smoothing);
  const zoneOpts = ['full', 'left', 'right', 'top', 'bottom', 'center', ...(state.lights.length > 2 ? ['left-third', 'mid-third', 'right-third', 'top-left', 'top-right', 'bottom-left', 'bottom-right'] : [])];
  assignRows($('#zones'), 'zone', zoneOpts, s.zones, (id, z) => send({ type: 'screen', zones: { [id]: z } }),
    l => (l.caps && l.caps.pixels ? ['edges'] : []));
  $('#scStats').textContent = s.running
    ? `${s.fps.toFixed(0)} frames/s · ${s.capture_ms != null ? s.capture_ms.toFixed(1) : '–'} ms per frame · ${s.method === 'gpu' ? 'GPU capture (no FPS cost)' : 'GDI capture (fallback, uses more CPU)'}`
    : s.error ? `Stopped: ${s.error}` : '';

  // music
  const m = state.music, mo = m.opts;
  $$('#muStyle button').forEach(b => b.classList.toggle('active', b.dataset.v === mo.style));
  const ph = $('#muPalettes');
  if (!ph.children.length) {
    Object.entries(m.palettes).forEach(([name, cols]) => {
      const b = document.createElement('button');
      b.className = 'palette'; b.dataset.v = name;
      b.style.setProperty('--g', `linear-gradient(90deg, ${cols.map(css).join(',')})`);
      b.innerHTML = '<span class="bar-sw"></span><span></span>';
      b.lastChild.textContent = cap(name);
      b.onclick = () => send({ type: 'music', opts: { palette: name } });
      ph.append(b);
    });
  }
  $$('.palette', ph).forEach(b => b.classList.toggle('active', b.dataset.v === mo.palette));
  setVal($('#muSens'), mo.sensitivity);
  setVal($('#muSpeed'), mo.speed);
  setVal($('#muMin'), mo.min_bri);
  setVal($('#muMax'), mo.max_bri);
  assignRows($('#bands'), 'band', ['bass', 'mid', 'treble'], m.bands, (id, b) => send({ type: 'music', bands: { [id]: b } }));
  $$('#meters .meter').forEach(el => { $('i', el).style.height = `${Math.round((m.levels[el.dataset.band] || 0) * 100)}%`; });
  const dot = $('#beatDot');
  if (m.beats !== dot._beats) {
    if (dot._beats != null && m.running) { dot.classList.add('hit'); setTimeout(() => dot.classList.remove('hit'), 90); }
    dot._beats = m.beats;
  }
  $('#muStats').textContent = m.running ? `Listening to ${m.device || 'the default output'} · ${m.beats} beats`
    : m.error ? `Stopped: ${m.error}` : 'Uses whatever the PC is playing (no microphone).';
}

function wireSync() {
  $$('#syncMode button').forEach(b => {
    b.onclick = () => send({ type: 'sync', mode: b.dataset.mode });
  });
  $$('.sync-tabs button').forEach(b => {
    b.onclick = () => {
      syncTab.cur = b.dataset.st;
      $$('.sync-tabs button').forEach(x => x.classList.toggle('active', x === b));
      $$('.sync-pane').forEach(p => { p.hidden = p.dataset.sp !== syncTab.cur; });
    };
  });
  const bindOpt = (sel, type, key, num = true) => {
    const el = $(sel);
    trackBusy(el);
    el.addEventListener('input', () => throttled(sel, () => send({ type, opts: { [key]: num ? +el.value : el.value } }), 120));
  };
  bindOpt('#scMonitor', 'screen', 'monitor', false);
  bindOpt('#scFps', 'screen', 'fps');
  bindOpt('#scIntensity', 'screen', 'intensity');
  bindOpt('#scSat', 'screen', 'saturation');
  bindOpt('#scSmooth', 'screen', 'smoothing');
  bindOpt('#muSens', 'music', 'sensitivity');
  bindOpt('#muSpeed', 'music', 'speed');
  bindOpt('#muMin', 'music', 'min_bri');
  bindOpt('#muMax', 'music', 'max_bri');
  $$('#muStyle button').forEach(b => { b.onclick = () => send({ type: 'music', opts: { style: b.dataset.v } }); });
}

/* ------------------------------------------------------------ moods */

const TAG_LABELS = { flashes: 'Has flashes', lively: 'Lively', guide: 'Breathing guide', glitchy: 'Glitches' };
let moodData = null;
let moodCat = 'All';
const moodCards = new Map();
const moodIO = new IntersectionObserver(es => es.forEach(e => { e.target._card.visible = e.isIntersecting; }), { rootMargin: '120px' });
const hexRgb = h => { const n = parseInt(h, 16); return [(n >> 16) & 255, (n >> 8) & 255, n & 255]; };

async function loadMoods() {
  try {
    const r = await fetch('/api/moods');
    if (!r.ok) throw new Error(r.status); // not signed in yet
    moodData = await r.json();
  } catch {
    setTimeout(loadMoods, 3000);
    return;
  }
  moodData.moods.forEach(m => { m.rgb = m.frames.map(row => row.map(hexRgb)); m.movements = m.movements || []; });
  $('#moodBlurb').textContent = `${moodData.moods.length} slow light shows, each arranged in movements that shade, ` +
    'swell and settle, never jarring. Previews show a moment from each movement, here and not on your lights. Click one to play it.';
  const cats = $('#moodCats');
  cats.innerHTML = '';
  ['All', ...moodData.categories].forEach(c => {
    const b = document.createElement('button');
    const count = c === 'All' ? moodData.moods.length : moodData.moods.filter(m => m.cat === c).length;
    b.className = 'chip'; b.dataset.cat = c;
    b.innerHTML = '<span></span><span class="count"></span>';
    b.firstChild.textContent = c; b.lastChild.textContent = count;
    b.onclick = () => { moodCat = c; filterMoods(); };
    cats.append(b);
  });
  const grid = $('#moodGrid');
  grid.innerHTML = '';
  moodData.moods.forEach(m => {
    const el = document.createElement('button');
    el.className = 'mood-card';
    el.title = m.movements.length ? `${m.desc}\n\n${m.movements.map((n, k) => `${roman(k + 1)}. ${n}`).join('\n')}` : m.desc;
    el.innerHTML = '<div class="mood-sw"><span class="mood-playing">Playing</span></div><div class="mood-text"><b></b><span></span><em></em></div>';
    $('b', el).textContent = m.name;
    $('.mood-text span', el).textContent = m.desc;
    $('.mood-text em', el).textContent = m.movements.length
      ? `${m.movements.length} movements · ${Math.round(m.loop_s / 60)} min` : 'Steady, no movements';
    m.tags.filter(t => TAG_LABELS[t]).slice(0, 1).forEach(t => {
      const s = document.createElement('span'); s.className = 'mood-tag'; s.textContent = TAG_LABELS[t];
      $('.mood-sw', el).append(s);
    });
    el.onclick = () => send({ type: 'mood', id: m.id });
    const card = { el, m, sw: $('.mood-sw', el), visible: false };
    el._card = card;
    moodIO.observe(el);
    moodCards.set(m.id, card);
    grid.append(el);
  });
  filterMoods();
  if (state) renderMoods();
  requestAnimationFrame(animateMoods);
}

function filterMoods() {
  $$('#moodCats .chip').forEach(b => b.classList.toggle('active', b.dataset.cat === moodCat));
  for (const c of moodCards.values()) c.el.hidden = !(moodCat === 'All' || c.m.cat === moodCat);
}

// Ping-pong through the sampled frames, interpolating between them, ~30 fps, visible cards only.
let moodTick = 0;
function animateMoods(ts) {
  requestAnimationFrame(animateMoods);
  if (ts - moodTick < 33) return;
  moodTick = ts;
  for (const c of moodCards.values()) {
    if (!c.visible || c.el.hidden) continue;
    const fr = c.m.rgb, n = fr.length;
    const pos = (ts / 1000 * c.m.fps) % (2 * (n - 1));
    const x = pos < n - 1 ? pos : 2 * (n - 1) - pos;
    const k = Math.floor(x), f = x - k, k2 = Math.min(k + 1, n - 1);
    const col = i => fr[k][i].map((v, j) => v + (fr[k2][i][j] - v) * f);
    const a = col(0), b = col(fr[k].length > 1 ? 1 : 0);
    c.sw.style.background = `radial-gradient(70% 120% at 28% 55%, ${css(a)} 0%, transparent 72%),` +
      `radial-gradient(70% 120% at 72% 45%, ${css(b)} 0%, transparent 72%), #07070b`;
    c.el.style.setProperty('--glow', css(a.map((v, j) => (v + b[j]) / 2)));
  }
}

function roman(n) { return ['', 'I', 'II', 'III', 'IV', 'V', 'VI', 'VII', 'VIII', 'IX', 'X'][n] || String(n); }

function fmtMin(s) { return s >= 3600 ? `${Math.floor(s / 3600)} h ${Math.round((s % 3600) / 60)} min` : s >= 60 ? `${Math.round(s / 60)} min` : `${s} s`; }

function renderMoods() {
  const mo = state.mood;
  if (!mo) return;
  const playing = state.active_sync === 'mood';
  $('#moods').classList.toggle('running', playing);
  $('#moodStop').hidden = !playing;
  for (const c of moodCards.values()) c.el.classList.toggle('active', playing && c.m.id === mo.opts.mood);
  setVal($('#moSpeed'), mo.opts.speed); $('#moSpeedVal').textContent = `${(+mo.opts.speed).toFixed(2).replace(/0$/, '')}×`;
  setVal($('#moBri'), mo.opts.brightness); $('#moBriVal').textContent = `${Math.round(mo.opts.brightness * 100)}%`;
  setVal($('#moShuffle'), String(mo.opts.shuffle_min));
  setVal($('#moSleep'), String(mo.opts.sleep_min));
  setVal($('#moMusic'), mo.opts.music || 'off');
  const mu = mo.music || {};
  $('#moMusic').disabled = mu.available === false;
  $('#moMusic').title = mu.available === false ? 'Breathing guides keep their own pace.' : '';
  const bits = [];
  if (playing) bits.push(`Playing ${mo.current.name}`);
  if (playing && mo.movement) bits.push(`${roman(mo.movement.index)}. ${mo.movement.name} (${mo.movement.index} of ${mo.movement.count})`);
  if (playing && mu.listening && mu.available !== false) {
    bits.push(mu.hearing ? (mo.movement && mo.movement.conducted ? 'the music is conducting' : 'dancing to the music')
      : 'listening for music');
  }
  if (playing && mo.shuffle_in_s != null) bits.push(`next mood in ${fmtMin(mo.shuffle_in_s)}`);
  if (playing && mo.sleep_left_s != null) bits.push(`lights off in ${fmtMin(mo.sleep_left_s)}`);
  if (mo.error) bits.push(`Stopped: ${mo.error}`);
  $('#moodStats').textContent = bits.join(' · ');
}

function wireMoods() {
  $('#moodSurprise').onclick = () => send({ type: 'mood', surprise: true });
  $('#moodStop').onclick = () => send({ type: 'sync', mode: 'off' });
  const bind = (sel, key, num = true) => {
    const el = $(sel);
    trackBusy(el);
    el.addEventListener('input', () => throttled(sel, () => send({ type: 'mood', opts: { [key]: num ? +el.value : el.value } }), 120));
  };
  bind('#moSpeed', 'speed');
  bind('#moBri', 'brightness');
  bind('#moShuffle', 'shuffle_min');
  bind('#moSleep', 'sleep_min');
  bind('#moMusic', 'music', false);
}

/* ------------------------------------------------------------ cues */

let cueData = null;
const cueCards = new Map();

async function loadCues() {
  try {
    const r = await fetch('/api/cues');
    if (!r.ok) throw new Error(r.status);
    cueData = await r.json();
  } catch {
    setTimeout(loadCues, 3000);
    return;
  }
  const grid = $('#cueGrid');
  grid.innerHTML = '';
  cueData.cues.forEach(c => {
    c.rgb = c.frames.map(row => row.map(hexRgb));
    const el = document.createElement('div');
    el.className = 'cue-card';
    el.innerHTML = '<div class="cue-sw"></div><div class="cue-text"><b></b><span></span></div>' +
      '<div class="cue-actions"><button class="ghost test">Test</button><button class="ghost copy" title="Copy this cue\'s URL">URL</button></div>';
    $('b', el).textContent = c.name;
    $('.cue-text span', el).textContent = c.desc;
    if (c.tags.includes('flashes')) {
      const t = document.createElement('span'); t.className = 'mood-tag'; t.textContent = 'Flashes';
      $('.cue-sw', el).append(t);
    }
    const card = { el, c, sw: $('.cue-sw', el), anim: null };
    const frameAt = ms => {
      const fr = card.c.rgb, x = Math.min(fr.length - 1, (ms / 1000) * card.c.fps);
      const k = Math.floor(x), f = x - k, k2 = Math.min(k + 1, fr.length - 1);
      const col = i => fr[k][i].map((v, j) => v + (fr[k2][i][j] - v) * f);
      return [col(0), col(1)];
    };
    const paint = ([a, b]) => {
      card.sw.style.background = `radial-gradient(70% 130% at 28% 55%, ${css(a)} 0%, transparent 72%),` +
        `radial-gradient(70% 130% at 72% 45%, ${css(b)} 0%, transparent 72%), #07070b`;
    };
    const brightest = card.c.rgb.reduce((best, row, k) => {
      const sum = row.flat().reduce((a, v) => a + v, 0);
      return sum > best[0] ? [sum, k] : best;
    }, [-1, 0])[1];
    paint(frameAt(brightest / card.c.fps * 1000));  // the still is the cue's brightest moment
    el.addEventListener('mouseenter', () => {
      const t0 = performance.now();
      const step = now => {
        const ms = now - t0;
        paint(frameAt(ms));
        card.anim = ms < card.c.seconds * 1000 ? requestAnimationFrame(step) : null;
      };
      cancelAnimationFrame(card.anim);
      card.anim = requestAnimationFrame(step);
    });
    $('.test', el).onclick = () => send({ type: 'cue', cue: c.id });
    $('.copy', el).onclick = () => copyText(cueUrl(c.id));
    cueCards.set(c.id, card);
    grid.append(el);
  });
  $('#cueUrl').textContent = cueUrl('sub');
  $('#cueCopy').onclick = () => copyText(cueUrl('sub'));
}

function cueUrl(id) {
  const key = access && !access.local ? '?key=ACCESS-CODE' : ''; // scripts on other devices need the code
  return `${location.origin}/api/cue/${id}${key}`;
}

async function copyText(text) {
  try { await navigator.clipboard.writeText(text); toast(`Copied ${text}`); } catch { toast(text); }
}

function renderCues() {
  const cs = state.cues;
  if (!cs) return;
  $('#cues').classList.toggle('running', !!cs.playing);
  for (const [id, card] of cueCards) card.el.classList.toggle('active', !!cs.playing && cs.playing.cue === id);
  const bits = [];
  if (cs.playing) bits.push(`Playing ${cs.playing.name}${cs.playing.count > 1 ? ` ×${cs.playing.count}` : ''}`);
  if (cs.queued.length) bits.push(`queued: ${cs.queued.join(', ')}`);
  if (cs.recent.length && !cs.playing) {
    const r = cs.recent[0];
    bits.push(`last: ${r.cue} from ${r.source}, ${new Date(r.at * 1000).toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' })}`);
  }
  $('#cueStats').textContent = bits.join(' · ');
  if (cueData) $('#cueUrl').textContent = cueUrl('sub');
}

/* ------------------------------------------------------------ schedule */

function fmtTime(t) {
  const [h, m] = t.split(':').map(Number);
  return `${((h + 11) % 12) + 1}:${String(m).padStart(2, '0')} ${h < 12 ? 'AM' : 'PM'}`;
}
function fmtDays(days) {
  if (days.length === 7) return 'Every day';
  if (days.join() === '0,1,2,3,4') return 'Weekdays';
  if (days.join() === '5,6') return 'Weekends';
  return days.map(d => DAYS[d]).join(', ') || 'Never';
}

function renderRules() {
  const sch = state.schedule, host = $('#rules');
  const sig = JSON.stringify([sch.rules, sch.next, sch.pending_restore]);
  if (host._sig === sig) return;
  host._sig = sig;
  host.innerHTML = '';
  if (!sch.rules.length) host.innerHTML = '<div class="muted small">No rules.</div>';
  sch.rules.forEach(r => {
    const row = document.createElement('div');
    row.className = 'rule' + (r.enabled ? '' : ' disabled');
    const what = r.action === 'off'
      ? `Turn everything off${r.fade_min ? ` over ${r.fade_min} min` : ''}`
      : (r.only_if_auto_off ? 'Bring back what an off rule switched off' : `Turn on at ${r.kelvin} K`) + (r.fade_min ? `, fading in over ${r.fade_min} min` : '');
    const next = sch.next[r.id] ? `Next: ${new Date(sch.next[r.id]).toLocaleString([], { weekday: 'short', hour: 'numeric', minute: '2-digit' })}` : '';
    const pend = r.action === 'on' && r.only_if_auto_off && sch.pending_restore.length ? ` · ${sch.pending_restore.length} light(s) waiting to come back` : '';
    row.innerHTML = `<div class="time"></div><div class="rtitle"><b class="rn"></b><span class="badge ${r.action}">${r.action.toUpperCase()}</span></div>
      <label class="switch"><input type="checkbox"><span></span></label><button class="ghost edit">Edit</button>
      <div class="small muted desc"></div>`;
    $('.time', row).textContent = fmtTime(r.time);
    $('.rn', row).textContent = r.name;
    $('.desc', row).textContent = `${fmtDays(r.days)} · ${what}${next ? ' · ' + next : ''}${pend}`;
    const tog = $('input', row);
    tog.checked = r.enabled;
    tog.onchange = () => send({ type: 'rule_save', rule: { ...r, enabled: tog.checked } });
    $('.edit', row).onclick = () => openRule(r);
    host.append(row);
  });
}

let editing = null;
function openRule(r) {
  editing = r || { name: '', time: '22:00', action: 'off', days: [0, 1, 2, 3, 4, 5, 6], fade_min: 1, kelvin: 2700, bri: 200, enabled: true, only_if_auto_off: false };
  const f = $('#ruleForm');
  $('#ruleTitle').textContent = r ? 'Edit rule' : 'New rule';
  f.name.value = editing.name; f.time.value = editing.time; f.action.value = editing.action;
  f.fade_min.value = editing.fade_min; f.kelvin.value = editing.kelvin; f.bri.value = editing.bri;
  f.enabled.checked = editing.enabled; f.only_if_auto_off.checked = !!editing.only_if_auto_off;
  const dh = $('#ruleDays');
  dh.innerHTML = '';
  DAYS.forEach((d, i) => {
    const b = document.createElement('button');
    b.type = 'button'; b.textContent = d; b.dataset.d = i;
    b.classList.toggle('active', editing.days.includes(i));
    b.onclick = () => b.classList.toggle('active');
    dh.append(b);
  });
  const sync = () => { $('.on-only', f).hidden = f.action.value !== 'on'; };
  f.action.onchange = sync; sync();
  $('#ruleDelete').hidden = !r;
  $('#ruleDlg').showModal();
}

function wireRules() {
  $('#addRule').onclick = () => openRule(null);
  $('#ruleCancel').onclick = () => $('#ruleDlg').close();
  $('#ruleDelete').onclick = () => {
    if (editing && editing.id && confirm(`Delete "${editing.name}"?`)) { send({ type: 'rule_delete', id: editing.id }); $('#ruleDlg').close(); }
  };
  $('#ruleForm').onsubmit = e => {
    e.preventDefault();
    const f = e.target;
    const rule = {
      ...editing, name: f.name.value.trim(), time: f.time.value, action: f.action.value,
      fade_min: +f.fade_min.value || 0, kelvin: +f.kelvin.value || 2700, bri: +f.bri.value || 200,
      enabled: f.enabled.checked, only_if_auto_off: f.only_if_auto_off.checked,
      days: $$('#ruleDays button.active').map(b => +b.dataset.d),
    };
    send({ type: 'rule_save', rule });
    $('#ruleDlg').close();
  };
}

/* ------------------------------------------------------------ settings */

function renderSettings() {
  const s = state.settings;
  const st = $('#startup');
  if (idle(st)) st.checked = !!s.startup;
  setVal($('#idleRelease'), String(s.idle_release_min));
  renderNetwork(s);
}

const NET_HINT = 'Use Glowbo from your phone or another computer on your home network or Tailscale. ' +
  'Each device enters an access code once.';
let lastNet = null;

function renderNetwork(s) {
  const remote = !!(access && !access.local);
  const on = !!s.network;
  if (on !== lastNet) { // the addresses and code come from /api/access once Glowbo is listening
    const first = lastNet === null;
    lastNet = on;
    if (!first) setTimeout(() => checkAccess().then(() => state && renderSettings()), 700);
  }
  $('#netSwitch').hidden = remote;
  const net = $('#network');
  if (idle(net)) net.checked = on;
  $('#netHint').textContent = remote ? "You're using Glowbo from another device. To turn this off, use the PC." : NET_HINT;
  const show = on && !remote && !!(access && access.network);
  $('#netInfo').hidden = !show;
  if (show) {
    const host = $('#netUrls');
    host.replaceChildren(...(access.urls || []).map(u => {
      const row = document.createElement('div');
      const lbl = document.createElement('span');
      lbl.className = 'lbl';
      lbl.textContent = u.label;
      const a = document.createElement('a');
      a.href = u.url; a.textContent = u.url; a.target = '_blank'; a.rel = 'noreferrer';
      row.append(lbl, a);
      return row;
    }));
    if (!(access.urls || []).length) host.textContent = 'No home network found yet.';
    $('#netCode').textContent = access.code || '';
  }
  $('#where').textContent = on ? 'this PC and your network' : 'this PC only';
}

function askCode() {
  const dlg = $('#codeDlg');
  if (!dlg.open) dlg.showModal();
  $('#codeIn').focus();
}

function wireCode() {
  const dlg = $('#codeDlg');
  dlg.addEventListener('cancel', e => e.preventDefault()); // nothing works until it's signed in
  $('#codeForm').onsubmit = async e => {
    e.preventDefault();
    $('#codeErr').textContent = '';
    let res;
    try {
      const r = await fetch('/api/login', { method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ code: $('#codeIn').value }) });
      res = await r.json();
    } catch { res = { error: "Can't reach Glowbo right now." }; }
    if (res.ok) { dlg.close(); $('#codeIn').value = ''; connect(); }
    else $('#codeErr').textContent = res.error || "That code didn't work.";
  };
}

function wireSettings() {
  const st = $('#startup');
  trackBusy(st);
  st.onchange = () => send({ type: 'settings', startup: st.checked });
  const ir = $('#idleRelease');
  trackBusy(ir);
  ir.onchange = () => send({ type: 'settings', idle_release_min: +ir.value });
  const net = $('#network');
  trackBusy(net);
  net.onchange = () => send({ type: 'settings', network: net.checked });
  $('#netNew').onclick = () => {
    if (!confirm('Make a new access code? Every other device will need to enter it again.')) return;
    send({ type: 'settings', new_code: true });
    setTimeout(() => checkAccess().then(() => state && renderSettings()), 500);
  };
  setInterval(() => { if (state && state.settings.network && access && access.local) checkAccess().then(renderSettings); },
    30000); // addresses change (Wi-Fi, Tailscale coming up)
  $('#quitBtn').onclick = () => { if (confirm('Quit Glowbo? Schedules stop until you start it again.')) send({ type: 'quit' }); };
}

/* ------------------------------------------------------------ add light */

function scan() {
  $('#scanBtn').disabled = true;
  $('#scanList').innerHTML = '<div class="muted">Scanning for Hue bulbs…</div>';
  send({ type: 'scan' });
}

function renderScan(devs, manual = false) {
  $('#scanBtn').disabled = false;
  $('#manAdd').disabled = false;
  const host = $('#scanList');
  if (!manual) host.innerHTML = '';
  if (!devs.length && !manual) {
    host.innerHTML = '<div class="muted small">Nothing found. Lights already connected (here or to a phone) can stay hidden, and some networks block discovery. Add by address below.</div>';
    return;
  }
  devs.forEach(d => {
    const id = d.id || d.address;
    const old = [...host.querySelectorAll('.scan-row')].find(r => r.dataset.addr === id);
    if (old) old.remove();
    const row = document.createElement('div');
    row.className = 'scan-row'; row.dataset.addr = id;
    row.innerHTML = '<div class="grow"><b></b><span class="kind-badge"></span><div class="small muted where"></div>' +
      '<div class="small hint"></div><input class="tok" placeholder="Long-lived access token" hidden></div><button class="primary"></button>';
    $('b', row).textContent = d.name;
    $('.kind-badge', row).textContent = d.label || d.kind;
    $('.where', row).textContent = [d.host || d.address, d.rssi != null ? `signal ${d.rssi} dBm` : null,
      d.known ? 'already added' : null].filter(Boolean).join(' · ');
    const hint = d.pair === 'ble' ? 'Make it discoverable in the Hue app first (see above).' : (d.hint || '');
    $('.hint', row).textContent = hint;
    $('.hint', row).hidden = !hint;
    const tok = $('.tok', row);
    tok.hidden = d.pair !== 'token';
    const b = $('button', row);
    const simple = d.pair === 'none';
    b.textContent = d.known ? (simple ? 'Added' : 'Re-pair') : (simple ? 'Add' : 'Pair');
    b.disabled = d.known && simple;
    b.onclick = () => {
      b.disabled = true;
      b.textContent = simple ? 'Adding…' : 'Pairing…';
      if (d.kind === 'hue-ble') send({ type: 'pair', address: d.address });
      else send({ type: 'pair', kind: d.kind, candidate: d, token: tok.value.trim() });
    };
    host.prepend(row);
  });
}

function onPaired(m) {
  toast(m.message || (m.ok ? 'Added' : 'That didn’t work'), !m.ok);
  $('#manAdd').disabled = false;
  const row = [...$$('.scan-row')].find(r => r.dataset.addr === m.address);
  if (row) { const b = $('button', row); b.disabled = m.ok; b.textContent = m.ok ? 'Added' : 'Retry'; }
}

const MAN_HINTS = {
  wled: 'The IP of the WLED controller (shown in the WLED app).',
  nanoleaf: 'The controller’s IP. Next you hold its power button for 5–7 seconds to pair.',
  lifx: 'The bulb’s IP (LIFX app → bulb → settings → network).',
  govee: 'The light’s IP. Turn on LAN Control for it in the Govee Home app first.',
  elgato: 'The IP of the Key Light or Light Strip (Elgato Control Center shows it).',
  'hue-bridge': 'The bridge’s IP. Next you press its round link button to pair.',
  hass: 'Your Home Assistant URL plus a long-lived access token (HA → your profile → Security). Adds every light in HA.',
  openrgb: 'The PC running OpenRGB, with its SDK server started (127.0.0.1 for this PC).',
};

function wireAdd() {
  const sel = $('#manKind');
  const onKind = () => {
    $('#manHint').textContent = MAN_HINTS[sel.value] || '';
    $('#manToken').hidden = sel.value !== 'hass';
    $('#manHost').placeholder = sel.value === 'hass' ? 'http://homeassistant.local:8123'
      : sel.value === 'openrgb' ? '127.0.0.1' : '192.168.1.50';
  };
  const fill = () => {
    if (sel.options.length || !state) return;
    const manual = state.manual_kinds;  // USB lights have no address to type
    Object.entries(state.kinds || {}).filter(([k]) => k !== 'hue-ble' && (!manual || manual.includes(k))).forEach(([k, label]) => {
      const o = document.createElement('option');
      o.value = k; o.textContent = label;
      sel.append(o);
    });
    onKind();
  };
  sel.onchange = onKind;
  $('#addBtn').addEventListener('click', fill);
  $('#manAdd').onclick = () => {
    const host = $('#manHost').value.trim();
    if (!host) { toast('Enter an address first', true); return; }
    $('#manAdd').disabled = true;
    send({ type: 'add_host', kind: sel.value, host, token: $('#manToken').value.trim() });
  };
}

/* ------------------------------------------------------------ misc */

let toastTimer;
function toast(msg, bad = false) {
  const t = $('#toast');
  t.textContent = msg; t.classList.toggle('bad', bad); t.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { t.hidden = true; }, 4500);
}

function wireTop() {
  $('#allPwr').onclick = () => send({ type: 'set', ids: 'all', on: !state.lights.some(l => l.on), transition_ms: 400 });
  const ab = $('#allBri');
  trackBusy(ab);
  ab.oninput = () => throttled('allbri', () => send({ type: 'set', ids: 'all', bri: +ab.value, transition_ms: 150 }));
  $('#holdBtn').onclick = () => {
    const anyHeld = state.lights.some(l => ['connected', 'connecting'].includes(l.status));
    send({ type: anyHeld ? 'release' : 'connect' });
  };
  $('#addBtn').onclick = () => { $('#scanList').innerHTML = ''; $('#addDlg').showModal(); };
  $('#closeDlg').onclick = () => $('#addDlg').close();
  $('#scanBtn').onclick = scan;
}

renderScenes();
wireTop();
wireSync();
wireRules();
wireSettings();
wireCode();
wireMoods();
wireAdd();
connect();
loadMoods();
loadCues();
