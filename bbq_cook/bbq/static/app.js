/* BBQ Cook PWA. Vanilla JS, no build step. Talks to the FastAPI backend. */
"use strict";

const $ = (s, el = document) => el.querySelector(s);
const $$ = (s, el = document) => Array.from(el.querySelectorAll(s));
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

const S = {
  state: null, settings: null, profiles: null, view: "", cookId: null,
  graph: null,
  stepSig: "", audio: null, wakeLock: null, alarmQueue: [], fullAlarm: null, es: null,
  theme: localStorage.getItem("theme") || "auto", units: localStorage.getItem("units") || null,
};
const css = (v) => getComputedStyle(document.documentElement).getPropertyValue(v).trim();

// ------------------------------------------------------------------ utilities
async function api(path, opts = {}) {
  const o = { headers: {}, ...opts };
  if (o.json !== undefined) { o.body = JSON.stringify(o.json); o.headers["Content-Type"] = "application/json"; delete o.json; }
  const r = await fetch(path, o);
  const ct = r.headers.get("content-type") || "";
  const data = ct.includes("json") ? await r.json() : await r.text();
  if (!r.ok) throw new Error((data && data.detail) ? (typeof data.detail === "string" ? data.detail : JSON.stringify(data.detail)) : `HTTP ${r.status}`);
  return data;
}
function toast(msg, ms = 2500) {
  const t = $("#toast"); t.textContent = msg; t.hidden = false;
  clearTimeout(toast._t); toast._t = setTimeout(() => { t.hidden = true; }, ms);
}
function units() { return S.units || (S.settings && S.settings.units) || "C"; }
function cv(c) { return c == null ? null : (units() === "F" ? c * 9 / 5 + 32 : c); }
function fmtT(c, dp = 0) { if (c == null) return "--"; return `${cv(c).toFixed(dp)}°${units()}`; }
function fmtDelta(c, dp = 0) { if (c == null) return "--"; return `${(units() === "F" ? c * 9 / 5 : c).toFixed(dp)}°${units()}`; }
function fmtRange(lo, hi) { return hi == null || hi === lo ? fmtT(lo) : `${cv(lo).toFixed(0)}–${fmtT(hi)}`; }
function fmtTime(ts) { if (!ts) return "--"; return new Date(ts * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" }); }
function fmtDT(ts) { if (!ts) return "--"; return new Date(ts * 1000).toLocaleString([], { weekday: "short", day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" }); }
function fmtH(h) { if (h == null) return "--"; if (h < 1) return `${Math.round(h * 60)} min`; return `${h.toFixed(1)} h`; }
function rateTxt(r) { if (r == null) return "rate --"; const p5 = r * 5; if (Math.abs(p5) < 0.5) return "steady"; return `${p5 > 0 ? "rising" : "falling"} ${fmtDelta(Math.abs(p5))} per 5 min`; }
function rateHTxt(rh) { if (rh == null) return "rate --"; if (Math.abs(rh) < 0.3) return "steady"; return `${rh > 0 ? "rising" : "falling"} ${fmtDelta(Math.abs(rh), 1)} per hour`; }
// Icons are inline SVG (stroke, currentColor), never emoji, so they don't depend on a font.
const ICONS = {
  flame: '<path d="M12 3c.6 3.2 5.5 5.6 5.5 10.5a5.5 5.5 0 0 1-11 0c0-2.6 1.4-4.3 2.6-5.4.2 1.7 1 2.8 2.3 3.3.6-2.7-.4-5.6.6-8.4z"/>',
  book: '<path d="M4 19.5V5.5A2.5 2.5 0 0 1 6.5 3H20v14H6.5A2.5 2.5 0 0 0 4 19.5 2.5 2.5 0 0 0 6.5 22H20v-5"/>',
  camera: '<path d="M4 8h3l2-3h6l2 3h3v11H4z"/><circle cx="12" cy="13" r="3.5"/>',
  plus: '<path d="M12 5v14M5 12h14"/>', minus: '<path d="M5 12h14"/>', left: '<path d="M15 5l-7 7 7 7"/>', right: '<path d="M9 5l7 7-7 7"/>',
  up: '<path d="M5 15l7-7 7 7"/>', down: '<path d="M5 9l7 7 7-7"/>', x: '<path d="M6 6l12 12M18 6L6 18"/>',
  edit: '<path d="M4 20h4L19 9l-4-4L4 16z"/><path d="M13.5 6.5l4 4"/>',
};
function icon(name, cls = "ic") { return `<svg class="${cls}" viewBox="0 0 24 24" width="24" height="24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" focusable="false">${ICONS[name]}</svg>`; }
// "First sentence. The rest." -> ["First sentence.", "The rest."] (a number like 1.5 never splits)
function splitReason(t) {
  const s = String(t || "").trim(); const m = s.match(/^(.+?[.!?])\s+(?=[A-Z("“])([\s\S]+)$/);
  return m ? [m[1], m[2]] : [s, ""];
}

function applyTheme() {
  const t = S.theme;
  if (t === "auto") document.documentElement.removeAttribute("data-theme"); else document.documentElement.dataset.theme = t;
  if (S.graph && S.graph.u) S.graph.make();
}

// ------------------------------------------------------------------ live connection
function connect() {
  if (S.es) S.es.close();
  const es = new EventSource("api/stream");
  S.es = es;
  es.onopen = () => setConn(true);
  // a stream hiccup while the polling fallback still gets data is not "offline"
  es.onerror = () => { if (Date.now() - (S.lastOk || 0) > 8000) setConn(false); };
  es.onmessage = (ev) => {
    S.lastMsg = S.lastOk = Date.now();
    if (!$("#conn").classList.contains("ok")) setConn(true);
    let m; try { m = JSON.parse(ev.data); } catch { return; }
    if (m.type === "state") onState(m.state);
    else if (m.type === "alarm") onAlarm(m.alarm);
  };
}

function setConn(ok) {
  const c = $("#conn"); c.className = `conn ${ok ? "ok" : "bad"}`;
  c.title = ok ? "Connected to the server: live data" : "Not connected to the server, retrying";
  $("#conn-txt").textContent = ok ? "Live" : "Offline";
}

function onState(st) {
  const wasActive = S.state && S.state.active;
  S.state = st;
  updateClock();
  renderBanner();
  if (st.active) keepAwake(true); else keepAwake(false);
  if (S.view === "cook") {
    if (!!st.active !== !!wasActive || (st.active && st.cook.id !== S.cookId)) renderCook();
    else if (st.active) updateCook();
  }
}

// "sim" / "replay" while a pretend cook is running, else null
function simKind(st) {
  if (!st || !st.active || !st.cook) return null;
  if (st.cook.source === "replay" || (st.sim && st.sim.replay)) return "replay";
  if (st.cook.source === "sim" || st.sim) return "sim";
  return null;
}

function updateClock() {
  const st = S.state; const c = $("#clock");
  const b = $("#simbadge"), fake = simKind(st);
  b.hidden = !fake;
  if (fake) {
    b.textContent = `${fake === "replay" ? "REPLAY" : "SIM"}${st.sim && st.sim.speed ? ` ×${st.sim.speed}` : ""}`;
    b.title = fake === "replay" ? "Replay of a recorded cook, not live temperatures" : "Simulation, not real temperatures";
  }
  if (!st || !st.active) { c.textContent = fmtTime(Date.now() / 1000); return; }
  c.textContent = fmtTime(st.now);
}

// ------------------------------------------------------------------ alarms
function onAlarm(a) {
  if (["new", "escalated", "snooze_expired", "event", "repeat"].includes(a.reason) && a.severity !== "info") {
    beep(a.severity === "urgent" ? 3 : 2);
    if (navigator.vibrate) navigator.vibrate(a.severity === "urgent" ? [400, 150, 400, 150, 400] : [300, 120, 300]);
    if (a.severity === "urgent" || a.reason === "event") showFull(a);
    sysNotify(a);
  } else if (a.reason === "recovered") {
    toast(a.title);
  } else if (a.reason === "event") {
    toast(a.title);
  }
  renderBanner();
}
function showFull(a) {
  S.fullAlarm = a;
  const el = $("#alarm-full");
  el.className = "alarm-full" + (a.severity === "urgent" ? "" : " warn");
  $("#alarm-full-title").textContent = a.title;
  $("#alarm-full-msg").textContent = a.message;
  el.hidden = false;
  $("#alarm-full-ack").focus();
}
async function ackKey(key) { try { await api("api/action", { method: "POST", json: { kind: "ack", data: { key } } }); } catch (e) { toast(e.message); } }
async function snoozeKey(key, minutes = 10) { try { await api("api/action", { method: "POST", json: { kind: "snooze", data: { key, minutes } } }); } catch (e) { toast(e.message); } }
function renderBanner() {
  const st = S.state; const el = $("#alarm-banner");
  const items = (st && st.active && st.alarms) ? st.alarms : [];
  if (!items.length) { el.hidden = true; el.innerHTML = ""; el._html = ""; return; }
  el.hidden = false;
  // Only touch the DOM when the content changed: state arrives every second and
  // rebuilding the buttons each time swallows taps that land mid-rebuild.
  const html = items.slice(0, 2).map((a) => `
    <div class="alarm-item ${esc(a.severity)}" data-key="${esc(a.key)}">
      <div class="txt"><b>${esc(a.title)}</b>${esc(a.message)}</div>
      <button class="btn" data-ack="${esc(a.key)}">OK</button>
      <button class="btn" data-snooze="${esc(a.key)}">Snooze</button>
    </div>`).join("") + (items.length > 1 ? `<button class="btn small" data-ackall>OK to all ${items.length}</button>` : "");
  if (el._html !== html) { el._html = html; el.innerHTML = html; }
  el.classList.toggle("pin", S.view === "cook" && items.some((a) => a.severity === "urgent"));
}
document.addEventListener("click", (e) => {
  if (e.target.closest("[data-ackall]")) { act("ack_all"); return; }
  const a = e.target.closest("[data-ack]"); if (a) { ackKey(a.dataset.ack); return; }
  const s = e.target.closest("[data-snooze]"); if (s) { snoozeKey(s.dataset.snooze); return; }
});
$("#alarm-full-ack").onclick = () => { if (S.fullAlarm) ackKey(S.fullAlarm.key); $("#alarm-full").hidden = true; };
$("#alarm-full-snooze").onclick = () => { if (S.fullAlarm) snoozeKey(S.fullAlarm.key); $("#alarm-full").hidden = true; };

function unlockAudio() {
  if (S.audio) return;
  try { S.audio = new (window.AudioContext || window.webkitAudioContext)(); } catch { S.audio = null; }
}
document.addEventListener("pointerdown", unlockAudio, { once: true });
function beep(n = 2) {
  const ctx = S.audio; if (!ctx) return;
  if (ctx.state === "suspended") ctx.resume();
  for (let i = 0; i < n; i++) {
    const o = ctx.createOscillator(), g = ctx.createGain();
    o.type = "square"; o.frequency.value = i % 2 ? 660 : 880;
    g.gain.setValueAtTime(0.0001, ctx.currentTime + i * 0.35);
    g.gain.exponentialRampToValueAtTime(0.4, ctx.currentTime + i * 0.35 + 0.02);
    g.gain.exponentialRampToValueAtTime(0.0001, ctx.currentTime + i * 0.35 + 0.28);
    o.connect(g).connect(ctx.destination); o.start(ctx.currentTime + i * 0.35); o.stop(ctx.currentTime + i * 0.35 + 0.3);
  }
}
async function sysNotify(a) {
  if (!("Notification" in window) || Notification.permission !== "granted" || !document.hidden) return;
  try {
    const reg = await navigator.serviceWorker?.getRegistration();
    const opts = { body: a.message, tag: a.key, renotify: true, requireInteraction: a.severity === "urgent", vibrate: [300, 100, 300], icon: "static/icons/icon-192.png" };
    if (reg) reg.showNotification(a.title, opts); else new Notification(a.title, opts);
  } catch { /* best effort */ }
}

// ------------------------------------------------------------------ wake lock
async function keepAwake(on) {
  if (!("wakeLock" in navigator)) return;
  try {
    if (on && !S.wakeLock && document.visibilityState === "visible") {
      S.wakeLock = await navigator.wakeLock.request("screen");
      S.wakeLock.addEventListener("release", () => { S.wakeLock = null; });
    } else if (!on && S.wakeLock) { await S.wakeLock.release(); S.wakeLock = null; }
  } catch { S.wakeLock = null; }
}
document.addEventListener("visibilitychange", () => { if (document.visibilityState === "visible" && S.state && S.state.active) keepAwake(true); });

// ------------------------------------------------------------------ router
const routes = { "": viewCook, "new": (a) => viewNew(a), "cooks": () => viewCooks(), "edit": (a) => viewEditCook(a), "history": viewHistory, "review": viewReview, "settings": viewSettings, "help": viewHelp };
async function route() {
  const h = location.hash.replace(/^#\/?/, "");
  const [name, arg] = h.split("/");
  S.view = name === "" ? "cook" : name;
  renderBanner();
  $$(".tabbar a").forEach((a) => a.classList.toggle("on", a.dataset.tab === (["new", "cooks", "edit"].includes(S.view) ? "cook" : S.view === "review" ? "history" : S.view)));
  destroyGraph();
  const fn = routes[name] || viewCook;
  try { await fn(arg); } catch (e) { $("#main").innerHTML = `<div class="card"><h2>Something went wrong</h2><p>${esc(e.message)}</p><button class="btn" onclick="location.reload()">Reload</button></div>`; }
  $("#main").focus({ preventScroll: true });
}
window.addEventListener("hashchange", route);

// ------------------------------------------------------------------ cook view
function viewCook() { renderCook(); }

function renderCook() {
  const st = S.state;
  const m = $("#main");
  destroyGraph();
  if (!st) { m.innerHTML = `<div class="card empty"><p>Connecting…</p></div>`; return; }
  if (!st.active) {
    S.cookId = null;
    m.innerHTML = `
      <div class="card empty">
        <div class="icon" aria-hidden="true">${icon("flame")}</div>
        <h1>No cook running</h1>
        <p class="muted">Pick what you're cooking and I'll plan it and coach you through it. Or just watch your probes. You can change anything along the way.</p>
        <a class="btn big primary block" href="#/new" id="start-cook">Start a cook</a>
        <div class="row" style="margin-top:10px"><a class="btn grow" href="#/new/monitor" id="start-monitor">Just monitor probes</a><a class="btn grow" href="#/cooks" id="my-cooks">All cooks</a></div>
      </div>
      <div class="card"><h2>Recent cooks</h2><div id="recent" class="muted">Loading…</div></div>`;
    api("api/cooks").then((cs) => {
      $("#recent").innerHTML = cs.length ? `<ul class="log">${cs.slice(0, 5).map((c) => `<li><span class="t">${new Date(c.created_at * 1000).toLocaleDateString([], { day: "numeric", month: "short" })}</span><a href="#/review/${c.id}">${esc(c.name)}</a> <span class="muted small">${esc(c.status)}</span></li>`).join("")}</ul>` : "Nothing yet. Your cooks will show up here.";
    }).catch(() => {});
    return;
  }
  S.cookId = st.cook.id;
  S.stepSig = ""; S.chipSig = ""; S.ventEdit = null;
  const isSim = st.cook.source === "sim";
  const isManual = st.cook.source === "manual";
  const fake = simKind(st);
  const mon = st.monitor;
  m.innerHTML = `
    ${fake ? `<div id="simbar" class="simbar" role="note"><span>${fake === "replay" ? "REPLAY of a recorded cook, not live temperatures" : "SIMULATION, not real temperatures"}</span></div>` : ""}
    ${mon ? "" : `<section id="advice" class="card advice">
      <div id="advice-head" aria-live="polite"></div>
      <div id="vent-chips" class="vent-chips" role="group" aria-label="Vents: what they are set to"></div>
      <form id="vent-edit" class="vent-edit" hidden></form>
      <div id="advice-foot"></div>
    </section>`}
    <section id="wrap"></section>
    <section id="tiles" class="tiles grid-tiles"></section>
    <section class="card graph-card"><h2>Graph</h2><div id="graph" class="graph"></div></section>
    ${isManual ? `<section id="manual" class="card"></section>` : ""}
    ${mon ? "" : `<section id="step" class="card"></section>`}
    <section id="change" class="card"></section>
    ${mon ? "" : `<section id="forecast" class="card"></section><section id="fuel" class="card"></section>`}
    <section id="ventlog" class="card"></section>
    ${isSim || (st.sim && st.sim.replay) ? `<section id="sim" class="card"></section>` : ""}
    <section id="notes" class="card"></section>
    <section class="card"><h2>Cook</h2>
      <p class="small muted" id="cook-line"></p>
      <div class="row"><a class="btn" href="#/review/${st.cook.id}">Review so far</a>
      <button class="btn" id="finish-cook">Finish cook</button><button class="btn danger" id="abort-cook">Abort</button></div></section>`;
  S.changeSig = S.fuelSig = ""; renderNotes(); renderVentLog();
  if (isManual) renderManual();
  if ($("#sim")) renderSim();
  $("#finish-cook").onclick = async () => { if (confirm("Finish this cook and save it to history?")) { await act("finish"); location.hash = `#/review/${st.cook.id}`; } };
  $("#abort-cook").onclick = async () => { if (confirm("Abort this cook? It stays in history marked aborted.")) await act("abort"); };
  updateCook();
  S.graph = new Graph($("#graph"), { cookId: st.cook.id, probes: st.probes, live: true, target: st.pit.target, tol: st.pit.tolerance });
  S.graph.update(st); S.graph.load().catch((e) => { const r = $("#g-read"); if (r) r.textContent = `Can't load the readings: ${e.message}`; });
}

async function act(kind, data = {}) {
  try { const r = await api("api/action", { method: "POST", json: { kind, data } }); return r; }
  catch (e) { toast(e.message, 4000); throw e; }
}

function updateCook() {
  const st = S.state; if (!st || !st.active) return;
  renderAdvice(st); renderTiles(st); renderForecast(st); renderStep(st); renderWrap(st); renderChange(st); renderFuel(st);
  const cl = $("#cook-line"); if (cl) cl.textContent = `${st.cook.name} · ${st.cook.profile.name}${st.monitor ? "" : ` · ${st.cook.pieces > 1 ? `${st.cook.pieces} × ` : ""}${st.cook.weight_kg} kg`} · source: ${st.cook.source}`;
  if ($("#sim")) renderSimStatus(st);
  if (S.graph) S.graph.update(st);
}

// The advice card: headline (the instruction), one short reason line, both vent chips,
// then "Why?" (the rest of the reasoning) and the Done / Can't right now buttons.
function renderAdvice(st) {
  const a = st.advice; const el = $("#advice"); if (!el) return;
  renderChips(st);
  const head = $("#advice-head"), foot = $("#advice-foot");
  if (!a) { el.className = "card advice"; if (el.dataset.sig) { el.dataset.sig = ""; head.innerHTML = `<div class="label">Vent coach</div>`; foot.innerHTML = ""; } return; }
  const acting = ["set_vent", "add_fuel", "shutdown", "check"].includes(a.action);
  el.className = `card advice ${a.severity === "urgent" ? "urgent" : a.severity === "warn" ? "warn" : acting ? "act" : ""}`;
  const sig = [a.key, a.message, a.reason, a.snoozed_until].join("|");
  if (el.dataset.sig === sig) return;
  el.dataset.sig = sig;
  const btnLabel = a.action === "add_fuel" ? "Done, lump added" : a.action === "check" && a.rule === "R7.ash" ? "Done, ash poked" : a.action === "check" ? "" : "Done, I did it";
  const heading = !acting ? "Vent coach" : (a.action === "check" && a.rule !== "R7.ash") ? "Check" : "Do this now";
  const [short, more] = splitReason(a.reason);
  const open = !!more && S.whyOpen === a.key;
  head.innerHTML = `<div class="label">${heading}</div>
    <p class="instr" id="advice-text">${esc(a.message)}</p>
    ${short ? `<p class="why short" id="advice-why-short">${esc(short)}</p>` : ""}`;
  foot.innerHTML = `${more ? `<button type="button" class="btn why-btn" id="advice-why" aria-expanded="${open}" aria-controls="advice-more">Why?</button>
      <div id="advice-more" class="why-more" ${open ? "" : "hidden"}><p>${esc(more)}</p></div>` : ""}
    ${a.snoozed_until ? `<p class="reminder" id="advice-reminder" role="status">Reminder at ${fmtTime(a.snoozed_until)}</p>` : ""}
    ${acting && btnLabel ? `<div class="row advice-btns"><button type="button" class="btn big primary" id="advice-done">${btnLabel}</button>
      <button type="button" class="btn big" id="advice-snooze">Can't right now</button></div>` : ""}
    ${acting && a.rule !== "R1.no_pit" ? `<button type="button" class="btn quiet" id="advice-dismiss">No thanks, I'll do it my way</button>` : ""}
    ${a.rule === "M.off" ? `<button type="button" class="btn" id="coach-on">Turn advice back on</button>` : ""}
    ${a.rule === "R0.already_lit" ? `<button type="button" class="btn big primary block" id="already-lit">Fire is already going</button>` : ""}`;
  const dm = $("#advice-dismiss"); if (dm) dm.onclick = async () => { await act("advice_dismiss", { key: a.key }); toast("OK, your call. I'll only speak up if it gets clearly worse."); };
  const co = $("#coach-on"); if (co) co.onclick = () => act("coaching", { on: true });
  const al = $("#already-lit"); if (al) al.onclick = () => act("goto", { step: "stabilise" });
  const w = $("#advice-why");
  if (w) w.onclick = () => {
    const now = w.getAttribute("aria-expanded") !== "true";
    w.setAttribute("aria-expanded", String(now)); $("#advice-more").hidden = !now;
    S.whyOpen = now ? a.key : null;
  };
  const b = $("#advice-done");
  if (b) b.onclick = async () => {
    if (a.action === "add_fuel") { openFuelSheet(); return; }
    b.disabled = true;
    // the server applies the advice (vents / lump / ash) and ignores a stale key
    try { await act("advice_done", { key: a.key }); toast(a.action === "set_vent" ? "Recorded. I'll wait for it to settle." : "Recorded."); }
    finally { b.disabled = false; }
  };
  const z = $("#advice-snooze");
  if (z) z.onclick = async () => {
    z.disabled = true;
    try { await act("advice_snooze", { key: a.key, minutes: 5 }); toast("OK, I'll remind you in 5 min."); }
    finally { z.disabled = false; }
  };
}

// Both vents, always: the last value you told me, "from → to" when the advice wants a change.
// Tap a chip to correct it (small inline editor). Rebuilt only when something changed.
function renderChips(st) {
  const el = $("#vent-chips"); if (!el) return;
  const v = st.vents, a = st.advice;
  let toB = null, toT = null;
  if (a && (a.action === "set_vent" || a.action === "shutdown")) {
    if (a.vent === "both") { toB = a.to_bottom; toT = a.to_top; }
    else if (a.vent === "bottom") toB = a.to_value; else if (a.vent === "top") toT = a.to_value;
  }
  const sig = JSON.stringify([v.bottom_mm, v.top_pct, toB, toT]);
  if (S.chipSig === sig) return;
  S.chipSig = sig;
  const chip = (which, name, cur, to, unit, sp) => {
    const chg = to != null && to !== cur;
    return `<button type="button" class="chip${chg ? " chg" : ""}" data-vent="${which}" id="chip-${which}" aria-controls="vent-edit" aria-expanded="${S.ventEdit === which}">
      <span class="k">${name}</span> <span class="v">${cur}${sp}${unit}</span>${chg ? ` → <span class="to">${to}${sp}${unit}</span>` : ""}
      <span class="sr-only">(tap to update)</span>${icon("edit")}</button>`;
  };
  el.innerHTML = chip("bottom", "Bottom", v.bottom_mm, toB, "mm", " ") + chip("top", "Top", v.top_pct, toT, "%", "");
  $$("[data-vent]", el).forEach((c) => c.onclick = () => openVentEdit(c.dataset.vent));
}

function openVentEdit(which) {
  const f = $("#vent-edit"); if (!f) return;
  if (S.ventEdit === which && !f.hidden) { closeVentEdit(); return; }
  S.ventEdit = which;
  const v = S.state.vents, bottom = which === "bottom";
  f.innerHTML = `<label for="ve-val">${bottom ? "Bottom vent is now open (mm)" : "Top vent is now open (%)"}</label>
    <div class="presets" role="group" aria-label="Quick settings">${(bottom ? [0, 5, 10, 15, 20, 30, 50, 100] : [0, 5, 10, 20, 30, 50, 75, 100]).map((x) => `<button type="button" class="btn preset${x === (bottom ? v.bottom_mm : v.top_pct) ? " sel" : ""}" data-preset="${x}">${x === 0 ? "Shut" : x === 100 ? "Full" : bottom ? x : x + "%"}</button>`).join("")}</div>
    <p class="small muted">${bottom ? "Tap how far it's open in mm (10 = 1 cm), or type it." : "Tap roughly how far it's open, or type it."} By eye is fine.</p>
    <div class="row"><input id="ve-val" type="number" inputmode="decimal" min="0" max="100" step="${bottom ? 1 : 5}" value="${bottom ? v.bottom_mm : v.top_pct}">
    <button type="submit" class="btn primary" id="ve-save">Save</button><button type="button" class="btn" id="ve-cancel">Cancel</button></div>`;
  f.hidden = false;
  $$("[data-vent]").forEach((c) => c.setAttribute("aria-expanded", String(c.dataset.vent === which)));
  const inp = $("#ve-val"); inp.onfocus = () => inp.select();
  ($(".preset.sel", f) || $(".preset", f)).focus();      // not the number field: that would pop up the keyboard over the buttons
  $("#ve-cancel").onclick = closeVentEdit;
  $$("[data-preset]", f).forEach((b) => b.onclick = () => save(+b.dataset.preset));
  f.onsubmit = (e) => { e.preventDefault(); save(parseFloat(inp.value)); };
  const save = async (n) => {
    if (!Number.isFinite(n) || n < 0 || n > 100) { toast("Enter a number from 0 to 100"); return; }
    await act("vents", bottom ? { bottom_mm: n } : { top_pct: n });
    toast(bottom ? `Bottom vent saved: ${n} mm` : `Top vent saved: ${n}%`);
    closeVentEdit();
  };
}
function closeVentEdit() {
  const f = $("#vent-edit"); if (f) { f.hidden = true; f.innerHTML = ""; }
  const w = S.ventEdit; S.ventEdit = null;
  $$("[data-vent]").forEach((c) => c.setAttribute("aria-expanded", "false"));
  if (w) { const c = $(`#chip-${w}`); if (c) c.focus(); }
}

const probeColor = (p) => probeCss(p.probe);
const staleTxt = (p) => p.quality === "unplugged" ? "unplugged" : p.quality === "frozen" ? "stopped updating" : p.age_s == null ? "no reading yet" : `no reading for ${Math.round(p.age_s / 60)} min`;
// the fast raw trend when it is moving, else the calmer 10 minute one
function pitRate(st) { const h = st.pit.heading; return rateTxt(h ? h.rate : st.pit.rate10 ?? st.pit.rate5); }

function renderTiles(st) {
  const el = $("#tiles"); if (!el) return;
  const pit = st.probes.find((p) => p.role === "grate");
  const others = st.probes.filter((p) => p.role !== "grate" && p.role !== "unused");
  let html = "";
  if (pit) {
    const lid = st.pit.lid !== "closed" ? `<span class="badge warn">lid ${st.pit.lid === "open" ? "open" : "recovering"}</span>` : "";
    html += `<div class="tile pit ${pit.stale ? "stale" : ""}" id="tile-pit">
      <div class="name"><span class="swatch" style="background:${probeColor(pit, st)}"></span>${esc(pit.name)} (grate) ${lid} ${pit.stale ? `<span class="badge bad">${staleTxt(pit)}</span>` : ""}</div>
      <div class="temp" data-testid="pit-temp">${pit.stale ? fmtT(pit.raw) : fmtT(pit.temp)}</div>
      <div class="sub">${st.pit.target != null ? `target ${fmtT(st.pit.target)} ±${fmtDelta(st.pit.tolerance)} · ` : ""}${pitRate(st)}</div></div>`;
  }
  // the forecast follows the slowest piece (engine.slowest_meat)
  const lead = others.find((p) => p.role === "meat" && !p.stale && p.probe === (st.forecast || {}).probe) || others.find((p) => p.role === "meat" && !p.stale);
  for (const p of others) {
    const stall = p.stall === "stalled" ? `<span class="badge warn">stall</span>` : "";
    const meat = p.role === "meat";
    const sub = meat && !p.target ? `<div class="sub">${esc(rateHTxt(p.rate_per_h))}</div>` : meat ? `<div class="sub" data-testid="meat-target">target ${fmtRange(p.target[0], p.target[1])}</div>
        <div class="sub">${esc(rateHTxt(p.rate_per_h))}</div>
        ${p === lead || (!lead && p === others.find((x) => x.role === "meat")) ? `<div class="sub eta" data-testid="meat-eta">${etaTxt(st)}</div>` : ""}`
      : `<div class="sub">${esc(p.role)}</div>`;
    html += `<div class="tile ${meat ? "meat" : ""} ${p.stale ? "stale" : ""}">
      <div class="name"><span class="swatch" style="background:${probeColor(p, st)}"></span>${esc(p.name)} ${stall} ${p.stale ? `<span class="badge bad">${staleTxt(p)}</span>` : ""}</div>
      <div class="temp">${p.stale ? fmtT(p.raw) : fmtT(p.temp)}</div>${sub}</div>`;
  }
  if (el._html !== html) { el._html = html; el.innerHTML = html; }
}

// "done ~2:15 pm (estimate, 1.1–1.8 h)"; before the meat is on, the plan's window
// "bottom 15→10 mm, top 25→30%", leaving out a vent that didn't move
function ventMove(d) {
  const b = d.from_bottom !== d.bottom_mm ? `bottom ${d.from_bottom}→<b>${d.bottom_mm} mm</b>` : "";
  const t = d.from_top !== d.top_pct ? `top ${d.from_top}→<b>${d.top_pct}%</b>` : "";
  return [b, t].filter(Boolean).join(", ") || `bottom <b>${d.bottom_mm} mm</b>, top <b>${d.top_pct}%</b>`;
}

function etaTxt(st) {
  const f = st.forecast || {}, p = st.plan || {};
  if (!st.times.meat_on_at) return p.done_lo && !st.monitor ? `done ${fmtTime(p.done_lo)}–${fmtTime(p.done_hi)} <span class="est">estimate</span>` : "";
  if (f.method === "done") return "at the done temperature: check it";
  if (!f.done_at) return "";
  return `done ~${fmtTime(f.done_at)} <span class="est">estimate</span> <span class="muted">(${fmtH(f.lo_h)}–${fmtH(f.hi_h)})</span>`;
}

function renderForecast(st) {
  const el = $("#forecast"); if (!el) return;
  const f = st.forecast || {}, p = st.plan || {};
  const ta = (st.timing_advice || []).map((t) => `<li>${esc(t)}</li>`).join("");
  const done = st.times.meat_on_at ? `<dt>Done</dt><dd>${f.remaining_h != null ? `~${fmtH(f.remaining_h)} (${fmtH(f.lo_h)}–${fmtH(f.hi_h)})` : "--"} · ${fmtTime(f.done_at)}</dd>`
    : `<dt>Light by</dt><dd>${fmtTime(p.light_at)}</dd><dt>Meat on</dt><dd>${fmtTime(p.meat_on_at)}</dd><dt>Done</dt><dd>${fmtTime(p.done_lo)}–${fmtTime(p.done_hi)}</dd>`;
  el.innerHTML = `<div class="row"><h2 class="grow">Timing</h2><span class="est">estimates</span></div>
    <dl class="kv">${done}<dt>Eat by</dt><dd>${fmtTime(st.cook.eat_by)}</dd>
    </dl>
    ${f.message ? `<p class="small">${esc(f.message)}</p>` : ""}
    ${ta ? `<ul class="small">${ta}</ul>` : ""}`;
}

function renderStep(st) {
  const el = $("#step"); if (!el) return;
  const s = st.step;
  const sig = JSON.stringify([s.id, s.title, s.instruction, s.checks, st.wrap_prompt, s.ready, st.steps]);
  if (sig === S.stepSig) return;
  S.stepSig = sig;
  const idx = st.steps.indexOf(s.id);
  const dots = st.steps.map((x, i) => `<span class="${i < idx ? "done" : i === idx ? "cur" : ""}" title="${esc(st.step_names[x])}"></span>`).join("");
  const checks = (s.checklist || []).map((c, i) => `<li><label class="inline"><input type="checkbox" data-check="${i}" ${s.checks && s.checks[i] ? "checked" : ""}> ${esc(c)}</label></li>`).join("");
  const extra = (s.buttons || []).map((b) => `<button class="btn big" data-stepact="${esc(b.action)}">${esc(b.label)}</button>`).join("");
  el.innerHTML = `<div class="steps" aria-label="Step ${idx + 1} of ${st.steps.length}">${dots}</div>
    <div class="label small muted">Step ${idx + 1} of ${st.steps.length}</div>
    <h2 id="step-title">${esc(s.title)}</h2>
    <p class="big">${esc(s.instruction)}</p>
    ${s.why ? `<details><summary>Why?</summary><p>${esc(s.why)}</p></details>` : ""}
    ${checks ? `<ul class="checklist">${checks}</ul>` : ""}
    ${s.ready ? `<div class="ready" role="status"><b>Ready for the next stage.</b> Move on when it suits you. <button type="button" class="btn small" id="stage-wait">Not yet</button></div>` : ""}
    ${s.auto_hint ? `<p class="small muted">${esc(s.auto_hint)}</p>` : ""}
    <div class="row">${s.next_label ? `<button class="btn big primary grow" id="step-next">${esc(s.next_label)}</button>` : ""}${extra}</div>
    <div class="row" style="margin-top:8px">${idx > 0 && s.id !== "done" ? `<button class="btn small" id="step-back">Back a step</button>` : ""}<button class="btn small" id="step-jump">Go to another step</button></div>`;
  $("#step-jump").onclick = openStepSheet;
  const sw = $("#stage-wait"); if (sw) sw.onclick = () => act("stage_wait");
  $$("[data-check]", el).forEach((cb) => cb.onchange = () => act("check", { step: s.id, index: +cb.dataset.check, value: cb.checked }));
  $$("[data-stepact]", el).forEach((b) => b.onclick = () => act(b.dataset.stepact));
  const n = $("#step-next"); if (n) n.onclick = async () => {
    const last = s.id === "carve";
    if (last) { if (!confirm("Finish the cook?")) return; }
    await act("next");
    if (s.id === "carve") location.hash = `#/review/${st.cook.id}`;
  };
  const b = $("#step-back"); if (b) b.onclick = () => act("back");
}

function renderWrap(st) {
  const el = $("#wrap"); if (!el) return;
  if (!st.wrap_prompt) { el.innerHTML = ""; el.className = ""; return; }
  if (el.dataset.on === "1" && el.innerHTML) return;
  el.dataset.on = "1";
  const w = st.cook.profile.milestones.wrap || {};
  el.className = "card advice warn";
  el.innerHTML = `<div class="label">Wrap</div><p class="instr">Time to wrap?</p>
    <p class="why">${esc(w.hint || "")} Wrap in ${esc(w.material || "paper")} at about ${fmtT(w.temp[0])}–${fmtT(w.temp[1])}.</p>
    <div class="row"><button class="btn big primary grow" id="wrap-done">Wrapped</button><button class="btn big" id="wrap-skip">Not wrapping</button></div>`;
  $("#wrap-done").onclick = () => { el.dataset.on = ""; act("wrap"); };
  $("#wrap-skip").onclick = () => { el.dataset.on = ""; act("skip_wrap"); };
}

function renderManual() {
  const el = $("#manual"); const st = S.state;
  const ps = st.probes.filter((p) => p.role !== "unused");
  el.innerHTML = `<h2>Enter temperatures</h2><p class="small muted">Type what the Inkbird app shows (°${units()}). Readings older than ${Math.round((S.settings?.manual?.stale_after_s || 1200) / 60)} min count as stale.</p>
    <form id="manual-form"><div class="grid2">${ps.map((p) => `<div><label for="m-${p.probe}">${esc(p.name)}</label><input id="m-${p.probe}" name="${p.probe}" type="number" step="0.1" inputmode="decimal"></div>`).join("")}</div>
    <button class="btn big primary block" style="margin-top:10px" type="submit">Save readings</button></form>`;
  $("#manual-form").onsubmit = async (e) => {
    e.preventDefault();
    const temps = {}; ps.forEach((p) => { const v = $(`#m-${p.probe}`).value; if (v !== "") temps[p.probe] = +v; });
    try { const r = await api("api/readings", { method: "POST", json: { temps, unit: units() } }); toast(`Saved ${r.accepted} reading(s)`); e.target.reset(); }
    catch (err) { toast(err.message); }
  };
}

function renderSim() {
  const el = $("#sim"); const st = S.state;
  const replay = st.sim && st.sim.replay;
  const speeds = [1, 5, 10, 30, 60];
  el.innerHTML = `<h2>${replay ? "Replay" : "Simulator"}</h2>
    <p class="small muted">${replay ? "Replaying a recorded cook through the engine." : "Pretend kamado for practice and testing. Your vent changes and the chef steps drive it."}</p>
    <div class="row" role="group" aria-label="Speed">${speeds.map((s) => `<button class="btn" data-speed="${s}">×${s}</button>`).join("")}</div>
    ${replay ? "" : `<h3 style="margin-top:12px">Inject a problem</h3>
    <div class="grid2">
      <button class="btn" data-fault="lid_open" data-value="180">Lid open 3 min</button>
      <button class="btn" data-fault="fuel_low">Fuel running out</button>
      <button class="btn" data-fault="runaway">Runaway fire</button>
      <button class="btn" data-fault="fix_runaway">Fix air leak</button>
      <button class="btn" data-fault="unplug" data-probe="p2">Unplug meat probe</button>
      <button class="btn" data-fault="unplug" data-probe="p1">Unplug pit probe</button>
      <button class="btn" data-fault="touching" data-probe="p2">Probe touching grate</button>
      <button class="btn" data-fault="wifi_drop" data-value="600">Wi-Fi drop 10 min</button>
      <button class="btn" data-fault="clear">Clear all problems</button>
    </div>`}
    <details><summary>What the simulator knows (truth)</summary><pre id="sim-truth" class="small"></pre></details>`;
  $$("[data-speed]", el).forEach((b) => b.onclick = async () => { try { await api("api/sim/speed", { method: "POST", json: { speed: +b.dataset.speed } }); } catch (e) { toast(e.message); } });
  $$("[data-fault]", el).forEach((b) => b.onclick = async () => {
    try { await api("api/sim/fault", { method: "POST", json: { fault: b.dataset.fault, value: b.dataset.value ? +b.dataset.value : null, probe: b.dataset.probe || null } }); toast(`Injected: ${b.textContent}`); }
    catch (e) { toast(e.message); }
  });
}
function renderSimStatus(st) {
  if (!st.sim) return;
  $$("[data-speed]").forEach((b) => b.classList.toggle("sel", +b.dataset.speed === st.sim.speed));
  const t = $("#sim-truth");
  if (t && !st.sim.replay) t.textContent = `true pit ${st.sim.pit} °C, fire ${st.sim.fire_w} W, lump ${st.sim.fuel_kg} kg, vents ${st.sim.bottom_mm} mm / ${st.sim.top_pct}%, lid ${st.sim.lid_open ? "OPEN" : "closed"}\n` +
    (st.sim.meats || []).map((m) => `${m.name}: core ${m.core} °C, surface ${m.shell} °C, moisture ${Math.round(m.moisture * 100)}%${m.wrapped ? ", wrapped" : ""}`).join("\n");
}

function renderNotes() {
  const el = $("#notes");
  el.innerHTML = `<h2>Notes & photos</h2>
    <form id="note-form" class="row"><label for="note" class="hidden">Note</label><input id="note" class="grow" placeholder="e.g. spritzed with apple juice" autocomplete="off"><button class="btn" type="submit">Add</button></form>
    <label class="btn" style="margin-top:8px;display:inline-flex;align-items:center;gap:8px">${icon("camera")}Add photo<input id="photo" type="file" accept="image/*" capture="environment" class="hidden"></label>`;
  $("#note-form").onsubmit = async (e) => { e.preventDefault(); const v = $("#note").value.trim(); if (!v) return; await act("note", { text: v }); $("#note").value = ""; toast("Note saved"); };
  $("#photo").onchange = async (e) => {
    const f = e.target.files[0]; if (!f) return;
    try { await api(`api/cooks/${S.cookId}/photos`, { method: "POST", body: f, headers: { "Content-Type": f.type || "image/jpeg" } }); toast("Photo saved"); }
    catch (err) { toast(err.message); }
  };
}

function destroyGraph() { if (S.graph) { S.graph.destroy(); S.graph = null; } }

async function renderVentLog() {
  const el = $("#ventlog"); if (!el || !S.cookId) return;
  if (S.state && S.state.monitor) { el.hidden = true; return; }
  const evs = await api(`api/cooks/${S.cookId}/events?kinds=vent`);
  el.innerHTML = `<h2>Vent log</h2>` + (evs.length ? `<ul class="log" id="vent-log">${evs.slice(-12).reverse().map((e) =>
    `<li><span class="t">${fmtTime(e.ts)}</span><span>${ventMove(e.data)}${e.data.pit != null ? ` at ${fmtT(e.data.pit)}` : ""} ${e.data.advised ? `<span class="badge info">advised</span>` : ""}</span></li>`).join("")}</ul>` : `<p class="muted">No vent changes yet.</p>`);
}

function debounce(fn, ms) { let t; return (...a) => { clearTimeout(t); t = setTimeout(() => fn(...a), ms); }; }

// ------------------------------------------------------------------ history & review
async function viewHistory() {
  const m = $("#main");
  const cs = await api("api/cooks");
  m.innerHTML = `<h1>History</h1>
    <div class="card">${cs.length ? `<ul class="log" id="history-list">${cs.map((c) => `<li><span class="t">${new Date(c.created_at * 1000).toLocaleDateString([], { day: "numeric", month: "short" })}</span>
      <span class="grow"><a href="#/review/${c.id}">${esc(c.name)}</a><br><span class="small muted">${esc(c.source)} · ${esc(c.status)} · ${c.weight_kg} kg${c.rating ? ` · rated ${c.rating}/5` : ""}</span></span></li>`).join("")}</ul>`
      : `<div class="empty"><div class="icon" aria-hidden="true">${icon("book")}</div><p>No cooks yet. Finished cooks appear here with a chart, notes and what to change next time.</p></div>`}</div>
    <div class="card"><h2>Import a cook</h2><p class="small muted">A JSON or CSV export from this app. Imported cooks can be replayed through the engine.</p>
      <label for="imp-file">File</label><input id="imp-file" type="file" accept=".json,.csv,application/json,text/csv">
      <label for="imp-profile">Profile (CSV only)</label><select id="imp-profile"></select>
      <button class="btn primary" id="imp-go" style="margin-top:10px">Import</button></div>`;
  const ps = await api("api/profiles");
  $("#imp-profile").innerHTML = ps.map((p) => `<option value="${esc(p.id)}">${esc(p.name)}</option>`).join("");
  $("#imp-go").onclick = async () => {
    const f = $("#imp-file").files[0]; if (!f) { toast("Pick a file first"); return; }
    const fmt = f.name.toLowerCase().endsWith(".csv") ? "csv" : "json";
    try { const r = await api(`api/cooks/import?fmt=${fmt}&profile_id=${encodeURIComponent($("#imp-profile").value)}&name=${encodeURIComponent(f.name)}`, { method: "POST", body: await f.text() }); location.hash = `#/review/${r.id}`; }
    catch (e) { toast(e.message, 5000); }
  };
}

async function viewReview(id) {
  const m = $("#main");
  const r = await api(`api/cooks/${id}`);
  const c = r.cook, s = r.summary;
  const tl = r.events.filter((e) => ["step", "vent", "wrap", "meat_on", "rest", "note", "alarm", "fuel", "learned", "photo", "sim_fault", "resume", "target", "meat_target", "probes", "relight", "fuel_left", "advice_dismiss", "lid", "plan_edit"].includes(e.kind) && !(e.kind === "alarm" && e.data.reason === "recovered"));
  const line = (e) => {
    const d = e.data;
    switch (e.kind) {
      case "step": return `Step: ${esc(d.from)} → <b>${esc(d.to)}</b>${d.auto ? " (auto)" : ""}`;
      case "vent": return `Vents: ${ventMove(d)}${d.pit != null ? ` at ${fmtT(d.pit)}` : ""}${d.advised ? " (advised)" : ""}`;
      case "alarm": return `<b>Alarm:</b> ${esc(d.title)}: ${esc(d.message)}`;
      case "note": return `<b>Note:</b> ${esc(d.text)}`;
      case "learned": return `Learned: ${d.bottom_mm} mm / ${d.top_pct}% held ${fmtT(d.steady_c)}`;
      case "photo": return `<a href="api/photos/${c.id}/${esc(d.file)}" target="_blank">Photo</a>`;
      case "fuel": return d.amount ? `Added ${amountTxt(d.amount)}` : `Added ${d.kg} kg lump`;
      case "relight": return "Relit the fire";
      case "fuel_left": return `Charcoal left, by eye: ${d.kg} kg (as lump)`;
      case "target": return `Pit target: ${d.target == null ? "back to plan" : fmtT(d.target)}`;
      case "meat_target": return `Meat target: ${d.temp == null ? "back to plan" : fmtT(d.temp)}`;
      case "advice_dismiss": return `Passed on advice: ${esc(d.message)}`;
      case "probes": return `Probes changed: ${d.probes.filter((x) => x.role !== "unused").map((x) => `${x.probe.toUpperCase()} ${esc(x.name || x.role)}`).join(", ")}`;
      case "lid": return d.open ? "Lid open" : "Lid closed";
      case "sim_fault": return `Sim: ${esc(d.fault)}`;
      default: return esc(e.kind.replace("_", " "));
    }
  };
  m.innerHTML = `<h1>${esc(c.name)}</h1>
    <div class="card"><p class="small muted">${esc(c.profile.name)} · ${c.weight_kg} kg · ${esc(c.source)} · ${esc(c.status)} · ${fmtDT(c.created_at)}</p>
      <dl class="kv"><dt>Pit in band</dt><dd>${s.pit_in_band_pct != null ? s.pit_in_band_pct + "%" : "--"}</dd>
      <dt>Average pit</dt><dd>${fmtT(s.pit_avg)}</dd><dt>Vent moves</dt><dd>${s.vent_moves} (${s.advised_moves} advised)</dd>
      <dt>Alarms</dt><dd>${s.alarms}</dd><dt>Lit</dt><dd>${fmtTime(s.times.lit_at)}</dd><dt>Meat on</dt><dd>${fmtTime(s.times.meat_on_at)}</dd>
      <dt>Wrapped</dt><dd>${fmtTime(s.times.wrapped_at)}</dd><dt>Rest</dt><dd>${fmtTime(s.times.rest_at)}</dd>
      <dt>Charcoal</dt><dd>${s.fuel.loaded_kg ?? "--"} kg loaded${s.fuel.added_kg ? `, +${s.fuel.added_kg} kg` : ""}, ~${s.fuel.burned_kg_est != null ? s.fuel.burned_kg_est.toFixed(1) : "--"} kg burned (est.)</dd></dl>
      ${s.learned.length ? `<p class="small">What held steady: ${s.learned.map((l) => `${l.bottom_mm} mm / ${l.top_pct}% → ${fmtT(l.steady_c)}`).join("; ")}</p>` : ""}</div>
    <div class="card"><h2>Chart</h2><div id="rchart" class="graph"></div></div>
    ${c.status !== "active" && s.times.lit_at ? `<div class="card" id="leftover"></div>` : ""}
    <div class="card"><h2>Notes</h2>
      <label for="rv-notes">What worked</label><textarea id="rv-notes">${esc(c.notes || "")}</textarea>
      <label for="rv-next">Next time</label><textarea id="rv-next">${esc(c.next_time || "")}</textarea>
      <label for="rv-rating">Rating</label><select id="rv-rating"><option value="">--</option>${[1, 2, 3, 4, 5].map((n) => `<option ${c.rating === n ? "selected" : ""} value="${n}">${n} out of 5</option>`).join("")}</select>
      <button class="btn primary" id="rv-save" style="margin-top:10px">Save notes</button></div>
    <div class="card"><h2>Timeline</h2><ul class="log">${tl.map((e) => `<li><span class="t">${fmtTime(e.ts)}</span><span>${line(e)}</span></li>`).join("") || "<li>No events.</li>"}</ul></div>
    <div class="card"><h2>Data</h2><div class="row">
      <a class="btn" href="api/cooks/${c.id}/export.csv" download>Export CSV</a>
      <a class="btn" href="api/cooks/${c.id}/export.json" download>Export JSON</a>
      <button class="btn" id="rv-replay">Replay at ×60</button>
      ${c.status !== "active" ? `<button class="btn danger" id="rv-del">Delete</button>` : ""}</div></div>`;
  if ($("#leftover")) renderLeftover(c, s);
  $("#rv-save").onclick = async () => { await api(`api/cooks/${c.id}`, { method: "PATCH", json: { notes: $("#rv-notes").value, next_time: $("#rv-next").value, rating: $("#rv-rating").value ? +$("#rv-rating").value : null } }); toast("Saved"); };
  $("#rv-replay").onclick = async () => { try { await api(`api/cooks/${c.id}/replay`, { method: "POST", json: { speed: 60 } }); S.state = await api("api/state"); location.hash = "#/"; } catch (e) { toast(e.message, 4000); } };
  const del = $("#rv-del"); if (del) del.onclick = async () => { if (confirm("Delete this cook permanently?")) { await api(`api/cooks/${c.id}`, { method: "DELETE" }); location.hash = "#/history"; } };
  const probes = c.probes.map((p) => ({ ...p, name: p.name || p.probe }));
  S.graph = new Graph($("#rchart"), { cookId: c.id, probes, live: false, target: c.profile.pit.target, tol: c.profile.pit.tolerance || 8 });
  await S.graph.load();
}

// ------------------------------------------------------------------ settings
async function viewSettings() {
  const m = $("#main");
  const s = S.settings = await api("api/settings");
  const ps = S.profiles = await api("api/profiles");
  const e = s.engine;
  const kinds = [["celsius", "°C sensor"], ["fahrenheit", "°F sensor"], ["f_x100", "°F × 0.01 (raw LocalTuya)"], ["c_x10", "°C × 0.1"], ["dp107", "DP 107 base64 (all 4 probes)"]];
  m.innerHTML = `<h1>Settings</h1>
  <div class="card"><h2>Display</h2>
    <div class="grid2"><div><label for="st-units">Units</label><select id="st-units"><option value="C">°C</option><option value="F">°F</option></select></div>
    <div><label for="st-theme">Theme</label><select id="st-theme"><option value="auto">Auto</option><option value="light">Light (sunlight)</option><option value="dark">Dark</option></select></div></div>
    <label for="st-kk">Komodo Kamado size (for fuel amounts)</label><select id="st-kk">${["16", "19", "21", "23", "32"].map((k) => `<option ${s.kk_size === k ? "selected" : ""}>${k}</option>`).join("")}</select>
    <div class="row" style="margin-top:10px"><button class="btn" id="st-notif">Enable lock-screen notifications</button><button class="btn" id="st-sound">Test alarm sound</button></div>
    <p class="small muted" id="st-env"></p></div>
  <div class="card" id="st-fuel"></div>
  <div class="card"><h2>Probes</h2><p class="small muted">Default roles for new cooks. Advice is driven by the grate probe only.</p>
    ${s.probes.map((p) => `<div class="grid2"><div><label for="st-role-${p.probe}">${p.probe.toUpperCase()}</label><select id="st-role-${p.probe}">${["grate", "meat", "exhaust", "ambient", "unused"].map((r) => `<option ${r === p.role ? "selected" : ""}>${r}</option>`).join("")}</select></div><div><label for="st-name-${p.probe}">Name</label><input id="st-name-${p.probe}" value="${esc(p.name)}"></div></div>`).join("")}</div>
  <div class="card"><h2>Coach & alarms</h2>
    <div class="grid2">
      ${num("st-settle", "Wait after a vent move (min)", e.coach.settle_min)}${num("st-dead", "Dead band (°C)", e.coach.deadband_c)}
      ${num("st-smooth", "Pit smoothing (s)", e.smoothing_tau_s)}${num("st-hold", "Hold before meat on (min)", e.hold_min)}
      ${num("st-hi", "Pit high alarm (°C over)", e.pit_high_margin_c)}${num("st-himin", "…for (min)", e.pit_high_min)}
      ${num("st-lo", "Pit low alarm (°C under)", e.pit_low_margin_c)}${num("st-lomin", "…for (min)", e.pit_low_min)}
      ${num("st-lost", "Sensor lost after (min)", e.sensor_lost_min)}${num("st-amb", "Ambient if no probe (°C)", e.ambient_c)}</div></div>
  <div class="card" id="ha-card"><h2>Home Assistant</h2>
    <p class="small" id="ha-status" role="status">Checking…</p>
    <details id="ha-adv" ${s.ha.via_supervisor ? "" : "open"}><summary>${s.ha.via_supervisor ? "Use a different Home Assistant (advanced)" : "Home Assistant URL and token"}</summary>
      <p class="small muted">${s.ha.via_supervisor ? "Not needed in the add-on: BBQ Cook talks to this Home Assistant through the Supervisor. Fill these in only to read probes from another Home Assistant." : "Read the Inkbird probes from HA (see Help, Connect the Inkbird). The token is stored only in this app's database on your server."}</p>
      <label for="ha-url">URL</label><input id="ha-url" placeholder="http://homeassistant.local:8123" value="${esc(s.ha.url)}">
      <label for="ha-token">Long-lived access token</label><input id="ha-token" type="password" autocomplete="off" value="${esc(s.ha.token)}">
      <label class="inline"><input type="checkbox" id="ha-ws" ${s.ha.use_ws ? "checked" : ""}> Live updates over WebSocket (otherwise poll every ${s.ha.poll_s}s)</label>
    </details>
    <h3>Probe sensors</h3>
    <p class="small muted">Pick the Home Assistant sensor for each probe. LocalTuya often gives one "DP 107" sensor with all four probes in it: pick it for every probe and set the probe index 0-3.</p>
    ${s.ha.mapping.map((mp) => `<fieldset><legend>${mp.probe.toUpperCase()} <span class="muted small">(${esc((s.probes.find((x) => x.probe === mp.probe) || {}).role || "unused")})</span></legend>
      <label for="ha-e-${mp.probe}">Entity id</label>
      <div class="row picker-row"><input id="ha-e-${mp.probe}" value="${esc(mp.entity_id)}" placeholder="sensor.inkbird_probe_${mp.probe.slice(1)}"><button class="btn" type="button" data-pick="${mp.probe}" aria-controls="picker" aria-label="Pick the sensor for ${mp.probe.toUpperCase()}">Pick</button></div>
      <div class="grid2"><div><label for="ha-k-${mp.probe}">Value is</label><select id="ha-k-${mp.probe}">${kinds.map(([k, l]) => `<option value="${k}" ${mp.kind === k ? "selected" : ""}>${l}</option>`).join("")}</select></div>
      <div><label for="ha-i-${mp.probe}">DP107 probe index</label><input id="ha-i-${mp.probe}" type="number" min="0" max="3" value="${mp.index}"></div>
      <div><label for="ha-a-${mp.probe}">Attribute (optional)</label><input id="ha-a-${mp.probe}" value="${esc(mp.attribute || "")}"></div>
      <div><label for="ha-s-${mp.probe}">Scale × / offset +</label><div class="row"><input id="ha-s-${mp.probe}" aria-label="${mp.probe.toUpperCase()} scale" type="number" step="any" value="${mp.scale}" style="width:45%"><input id="ha-o-${mp.probe}" aria-label="${mp.probe.toUpperCase()} offset" type="number" step="any" value="${mp.offset}" style="width:45%"></div></div></div></fieldset>`).join("")}
    <div id="picker" class="picker" hidden>
      <div class="row"><label for="pk-q" class="sr-only">Search sensors</label><input id="pk-q" type="search" placeholder="Search name or entity id" autocomplete="off"></div>
      <div class="row chips" role="group" aria-label="Filter">${[["temperature", "Temperature"], ["localtuya", "LocalTuya"], ["tuya", "Tuya"], ["inkbird", "Inkbird"], ["all", "All"]].map(([f, l]) => `<button type="button" class="btn chip" data-filter="${f}" aria-pressed="${f === "temperature"}">${l}</button>`).join("")}</div>
      <ul id="pk-list" class="pick-list" aria-label="Sensors"></ul>
      <button type="button" class="btn" id="pk-close">Close</button>
    </div>
    <div class="row"><button class="btn" id="ha-test">Test connection</button></div><pre id="ha-out" class="small"></pre></div>
  <div class="card"><h2>MQTT</h2>
    <p class="small" id="mq-status" role="status"></p>
    <label class="inline"><input type="checkbox" id="mq-disc" ${s.discovery.enabled ? "checked" : ""}> Create Home Assistant entities (device "BBQ Cook": temperatures, advice, Done button, ...)</label>
    <details ${s.mqtt.host ? "open" : ""}><summary>Broker${S.integ && S.integ.addon ? " (leave empty to use the Mosquitto app automatically)" : ""}</summary>
    <div class="grid2"><div><label for="mq-host">Broker host</label><input id="mq-host" value="${esc(s.mqtt.host)}"></div><div><label for="mq-port">Port</label><input id="mq-port" type="number" value="${s.mqtt.port}"></div>
    <div><label for="mq-user">Username</label><input id="mq-user" value="${esc(s.mqtt.username || "")}"></div><div><label for="mq-pass">Password</label><input id="mq-pass" type="password" value="${esc(s.mqtt.password || "")}"></div></div></details>
    <details><summary>Probes over MQTT (instead of Home Assistant sensors)</summary>
    ${s.mqtt.mapping.map((mp) => `<div class="grid2"><div><label for="mq-t-${mp.probe}">${mp.probe.toUpperCase()} topic</label><input id="mq-t-${mp.probe}" value="${esc(mp.topic)}"></div><div><label for="mq-k-${mp.probe}">Value is</label><select id="mq-k-${mp.probe}">${kinds.map(([k, l]) => `<option value="${k}" ${mp.kind === k ? "selected" : ""}>${l}</option>`).join("")}</select></div></div>`).join("")}
    </details>
    <button class="btn" id="mq-test" style="margin-top:10px">Test broker</button><pre id="mq-out" class="small"></pre></div>
  <div class="card"><h2>Notifications</h2>
    <p class="small muted">Alarms and "do this now" advice go to your phone through Home Assistant, with buttons (Done, Can't right now, OK, Snooze) right on the notification.</p>
    <fieldset><legend>Send to</legend><div id="nt-list" class="small muted">Loading the notify services from Home Assistant…</div></fieldset>
    <label for="nt-svc">Other notify service (optional)</label><input id="nt-svc" placeholder="notify.mobile_app_my_phone" value="${esc(s.notify.ha_service || "")}">
    <label for="nt-pers">Home Assistant sidebar notification</label><select id="nt-pers"><option value="fallback">only if the phone can't be reached</option><option value="always">always as well</option><option value="off">never</option></select>
    <label class="inline"><input type="checkbox" id="nt-adv" ${s.notify.advice !== false ? "checked" : ""}> Also send vent advice ("do this now") to the phone</label>
    <div class="grid2"><div><label for="nt-rep">Repeat until answered</label><select id="nt-rep"><option value="0">no, once only</option><option value="3">every 3 min</option><option value="5">every 5 min</option><option value="10">every 10 min</option><option value="15">every 15 min</option></select></div>
    <div><label for="nt-what">Repeat</label><select id="nt-what"><option value="urgent">urgent only</option><option value="all">everything sent</option></select></div></div>
    <p class="small muted">Repeats stop when you tap a button on the notification, change the vents or acknowledge it, and after ${s.notify.repeat_max || 4} times.</p>
    <label for="nt-sev">Alarms to send</label><select id="nt-sev"><option value="info">everything</option><option value="warn">warnings and urgent</option><option value="urgent">urgent only</option></select>
    <label for="nt-hook">Webhook URL (optional)</label><input id="nt-hook" value="${esc(s.notify.webhook_url)}">
    <button class="btn" id="nt-test" style="margin-top:10px">Send test notification</button><pre id="nt-out" class="small"></pre></div>
  <div class="card"><h2>Move from the standalone app</h2>
    <p class="small muted">Bring your old cooks, learned vent settings and profiles over: choose the <code>bbq.db</code> file from the old app's <code>data</code> folder. Nothing here is overwritten; importing the same file twice does nothing.</p>
    <label for="mg-file">Database file (bbq.db)</label><input id="mg-file" type="file" accept=".db,application/octet-stream">
    <button class="btn" id="mg-go" style="margin-top:10px">Import</button><pre id="mg-out" class="small"></pre></div>
  <button class="btn big primary block" id="st-save">Save settings</button>
  <div class="card" style="margin-top:12px"><h2>Cook profiles</h2><p class="small muted">The easy way to create, copy and edit cooks is the form under All cooks. This is the raw version, for everything the form doesn't cover.</p><a class="btn" href="#/cooks">All cooks</a>
    <label for="pf-sel">Profile</label><select id="pf-sel">${ps.map((p) => `<option value="${esc(p.id)}">${esc(p.name)}${p.customised ? " (edited)" : ""}${p.custom ? " (custom)" : ""}</option>`).join("")}</select>
    <label for="pf-json">Profile JSON</label><textarea id="pf-json" style="min-height:300px;font-family:monospace;font-size:.85rem"></textarea>
    <div class="row"><button class="btn primary" id="pf-save">Save profile</button><button class="btn" id="pf-new">Save as new custom</button><button class="btn" id="pf-reset">Reset / delete</button></div></div>`;
  $("#st-units").value = units(); $("#st-theme").value = S.theme; $("#nt-sev").value = s.notify.min_severity; $("#nt-rep").value = String(s.notify.repeat_min || 0); $("#nt-what").value = s.notify.repeat_what || "urgent"; renderFuelSettings($("#st-fuel"));
  const secure = window.isSecureContext;
  $("#st-env").textContent = `Screen wake lock: ${"wakeLock" in navigator ? (secure ? "available" : "needs HTTPS") : "not supported by this browser"}. Notifications: ${"Notification" in window ? (secure ? Notification.permission : "need HTTPS") : "not supported"}. ${secure ? "" : "Over plain http on the LAN the browser blocks wake lock, install and lock-screen notifications: use the HTTPS option in the README, or rely on Home Assistant notifications."}`;
  $("#st-notif").onclick = async () => { if (!("Notification" in window)) return toast("Not supported here"); const p = await Notification.requestPermission(); toast(`Notifications: ${p}`); };
  $("#st-sound").onclick = () => { unlockAudio(); beep(3); if (navigator.vibrate) navigator.vibrate([300, 100, 300]); };
  const showPf = () => { const p = ps.find((x) => x.id === $("#pf-sel").value); const c = { ...p }; delete c.customised; delete c.custom; $("#pf-json").value = JSON.stringify(c, null, 2); };
  $("#pf-sel").onchange = showPf; showPf();
  $("#pf-save").onclick = async () => { try { const p = JSON.parse($("#pf-json").value); await api(`api/profiles/${encodeURIComponent($("#pf-sel").value)}`, { method: "PUT", json: p }); toast("Profile saved"); } catch (e) { toast(e.message, 5000); } };
  $("#pf-new").onclick = async () => { try { const p = JSON.parse($("#pf-json").value); p.name = prompt("Name for the new profile", p.name + " (mine)") || p.name; const r = await api("api/profiles", { method: "POST", json: p }); toast(`Saved as ${r.name}`); viewSettings(); } catch (e) { toast(e.message, 5000); } };
  $("#pf-reset").onclick = async () => { await api(`api/profiles/${encodeURIComponent($("#pf-sel").value)}`, { method: "DELETE" }); toast("Reset"); viewSettings(); };
  const collect = () => ({
    units: $("#st-units").value, kk_size: $("#st-kk").value,
    probes: s.probes.map((p) => ({ probe: p.probe, role: $(`#st-role-${p.probe}`).value, name: $(`#st-name-${p.probe}`).value })),
    engine: { smoothing_tau_s: +$("#st-smooth").value, hold_min: +$("#st-hold").value, pit_high_margin_c: +$("#st-hi").value, pit_high_min: +$("#st-himin").value,
      pit_low_margin_c: +$("#st-lo").value, pit_low_min: +$("#st-lomin").value, sensor_lost_min: +$("#st-lost").value, ambient_c: +$("#st-amb").value,
      coach: { settle_min: +$("#st-settle").value, deadband_c: +$("#st-dead").value } },
    ha: { url: $("#ha-url").value.trim(), token: $("#ha-token").value, use_ws: $("#ha-ws").checked,
      mapping: s.ha.mapping.map((mp) => ({ probe: mp.probe, entity_id: $(`#ha-e-${mp.probe}`).value.trim(), kind: $(`#ha-k-${mp.probe}`).value, index: +$(`#ha-i-${mp.probe}`).value,
        attribute: $(`#ha-a-${mp.probe}`).value.trim(), scale: +$(`#ha-s-${mp.probe}`).value, offset: +$(`#ha-o-${mp.probe}`).value })) },
    mqtt: { host: $("#mq-host").value.trim(), port: +$("#mq-port").value, username: $("#mq-user").value, password: $("#mq-pass").value,
      mapping: s.mqtt.mapping.map((mp) => ({ ...mp, topic: $(`#mq-t-${mp.probe}`).value.trim(), kind: $(`#mq-k-${mp.probe}`).value })) },
    discovery: { enabled: $("#mq-disc").checked },
    notify: { ha_service: $("#nt-svc").value.trim(), ha_services: $$("#nt-list input[type=checkbox]:checked").map((x) => x.value),
      webhook_url: $("#nt-hook").value.trim(), min_severity: $("#nt-sev").value, persistent: $("#nt-pers").value, advice: $("#nt-adv").checked, repeat_min: +$("#nt-rep").value, repeat_what: $("#nt-what").value },
    fuel: { bead_g: +$("#fu-g").value || 25, kind: $("#fu-kind").value, bead_weighed: S.beadWeighed || s.fuel.bead_weighed },
  });
  $("#st-save").onclick = async () => {
    try {
      S.settings = await api("api/settings", { method: "PUT", json: collect() });
      S.units = $("#st-units").value; localStorage.setItem("units", S.units);
      S.theme = $("#st-theme").value; localStorage.setItem("theme", S.theme); applyTheme();
      toast("Settings saved");
    } catch (e) { toast(e.message, 5000); }
  };
  $("#st-theme").onchange = () => { S.theme = $("#st-theme").value; localStorage.setItem("theme", S.theme); applyTheme(); };
  $("#nt-pers").value = s.notify.persistent || "fallback";
  const mark = (ok) => ok ? "OK: " : "Failed: ";
  $("#ha-test").onclick = async () => { $("#ha-out").textContent = "Testing…"; try { const r = await api("api/settings/test/ha", { method: "POST", json: { url: $("#ha-url").value.trim(), token: $("#ha-token").value } }); $("#ha-out").textContent = mark(r.ok) + r.message; } catch (e) { $("#ha-out").textContent = mark(false) + e.message; } };
  $("#mq-test").onclick = async () => { $("#mq-out").textContent = "Testing…"; try { const r = await api("api/settings/test/mqtt", { method: "POST", json: { host: $("#mq-host").value.trim(), port: +$("#mq-port").value, username: $("#mq-user").value, password: $("#mq-pass").value } }); $("#mq-out").textContent = mark(r.ok) + r.message; } catch (e) { $("#mq-out").textContent = mark(false) + e.message; } };
  $("#nt-test").onclick = async () => { $("#nt-out").textContent = "Sending… (save settings first)"; try { const r = await api("api/settings/test/notify", { method: "POST", json: { actions: true } }); $("#nt-out").textContent = mark(r.ok) + (r.message || r.results.join("\n")); } catch (e) { $("#nt-out").textContent = mark(false) + e.message; } };
  $("#mg-go").onclick = async () => {
    const f = $("#mg-file").files[0]; if (!f) { $("#mg-out").textContent = "Choose the bbq.db file first."; return; }
    $("#mg-out").textContent = "Importing…";
    try { const r = await api("api/migrate", { method: "POST", body: f, headers: { "Content-Type": "application/octet-stream" } }); $("#mg-out").textContent = mark(r.ok) + r.message; } catch (e) { $("#mg-out").textContent = mark(false) + e.message; }
  };
  // ---- status of the Home Assistant side
  try {
    const i = S.integ = await api("api/integrations");
    const ha = i.ha;
    $("#ha-status").textContent = ha.state === "ok" ? (ha.via_supervisor ? "Connected to Home Assistant through the Supervisor. No token needed." : `Connected: ${ha.message}`)
      : !ha.configured ? "Not connected. Enter the URL and a long-lived token below." : `Not connected: ${ha.message}`;
    $("#ha-status").className = "small " + (ha.state === "ok" ? "ok-text" : "warn-text");
    const d = i.mqtt.discovery;
    $("#mq-status").textContent = (d.state === "ok" ? `Home Assistant entities: on (${d.message})` : `Home Assistant entities: ${d.message}`)
      + (i.mqtt.broker_from_supervisor ? ". Broker: the Mosquitto app (automatic)." : "");
    $("#mq-status").className = "small " + (d.state === "ok" ? "ok-text" : "muted");
  } catch { S.integ = null; }
  // ---- notify services from HA (default list), checked = configured
  (async () => {
    const chosen = new Set([...(s.notify.ha_services || [])]);
    const el = $("#nt-list");
    try {
      if (!S.integ || !S.integ.ha.configured) throw new Error("connect Home Assistant first (above)");
      const svcs = await api("api/ha/notify_services");
      const known = new Set(svcs.map((x) => x.service));
      if (s.notify.ha_service && known.has(s.notify.ha_service)) { chosen.add(s.notify.ha_service); $("#nt-svc").value = ""; }
      el.className = "";
      el.innerHTML = svcs.length ? svcs.map((x, n) => `<label class="inline"><input type="checkbox" value="${esc(x.service)}" ${chosen.has(x.service) ? "checked" : ""}> ${esc(x.service)}${x.mobile ? " <span class=\"badge\">phone</span>" : ""}</label>`).join("")
        : `<p class="small muted">Home Assistant has no notify services. Install the Home Assistant app on your phone and sign in, then come back.</p>`;
      for (const c of chosen) if (!known.has(c)) el.insertAdjacentHTML("beforeend", `<label class="inline"><input type="checkbox" value="${esc(c)}" checked> ${esc(c)} <span class="badge warn">not found in HA</span></label>`);
    } catch (e) {
      el.innerHTML = [...chosen].map((c) => `<label class="inline"><input type="checkbox" value="${esc(c)}" checked> ${esc(c)}</label>`).join("") + `<p class="small muted">Can't list them: ${esc(e.message)}</p>`;
    }
  })();
  // ---- entity picker
  let pickFor = null, pickFilter = "temperature", pickT = null;
  const guessKind = (x) => {
    const v = String(x.state ?? ""), n = parseFloat(v);
    if (/^[A-Za-z0-9+/]{8,}={0,2}$/.test(v) && isNaN(n)) return "dp107";
    if ((x.unit === "°F" || x.unit === "F") && n > 600) return "f_x100";
    if (x.unit === "°F" || x.unit === "F") return "fahrenheit";
    return "celsius";
  };
  const loadPick = async () => {
    const ul = $("#pk-list"); ul.innerHTML = `<li class="muted small">Loading…</li>`;
    try {
      const r = await api(`api/ha/entities?filter=${pickFilter}&q=${encodeURIComponent($("#pk-q").value.trim())}`);
      S.pick = r;
      ul.innerHTML = r.length ? r.map((x, n) => `<li><button type="button" class="pick-item" data-n="${n}"><span class="pick-name">${esc(x.name || x.entity_id)}</span><span class="small muted">${esc(x.entity_id)}${x.platform ? " · " + esc(x.platform) : ""}</span><span class="small">${esc(x.state)} ${esc(x.unit || "")}</span></button></li>`).join("")
        : `<li class="muted small">No matching sensors. Try "All", or check the Inkbird is set up in LocalTuya.</li>`;
      $$(".pick-item", ul).forEach((b) => b.onclick = () => {
        const x = S.pick[+b.dataset.n];
        $(`#ha-e-${pickFor}`).value = x.entity_id;
        $(`#ha-k-${pickFor}`).value = guessKind(x);
        toast(`${pickFor.toUpperCase()}: ${x.entity_id} (${$(`#ha-k-${pickFor}`).selectedOptions[0].textContent}). Save settings to keep it.`, 4000);
        $("#picker").hidden = true; $(`[data-pick="${pickFor}"]`).focus();
      });
    } catch (e) { ul.innerHTML = `<li class="small">Failed: ${esc(e.message)}</li>`; }
  };
  $$("[data-pick]").forEach((b) => b.onclick = () => {
    pickFor = b.dataset.pick; const pk = $("#picker");
    b.closest("fieldset").after(pk); pk.hidden = false; $("#pk-q").focus(); loadPick();
  });
  $$("[data-filter]").forEach((b) => b.onclick = () => { pickFilter = b.dataset.filter; $$("[data-filter]").forEach((x) => x.setAttribute("aria-pressed", String(x === b))); loadPick(); });
  $("#pk-q").oninput = () => { clearTimeout(pickT); pickT = setTimeout(loadPick, 250); };
  $("#pk-close").onclick = () => { $("#picker").hidden = true; };
}
function num(id, label, v) { return `<div><label for="${id}">${esc(label)}</label><input id="${id}" type="number" step="any" inputmode="decimal" value="${v}"></div>`; }

// ------------------------------------------------------------------ help
function viewHelp() { $("#main").innerHTML = `<div class="help">${window.HELP_HTML || "<p>Help not available.</p>"}</div>`; }

// ------------------------------------------------------------------ boot
async function boot() {
  applyTheme();
  try { S.settings = await api("api/settings"); if (!S.units) S.units = S.settings.units; } catch { /* offline */ }
  try { S.state = await api("api/state"); } catch { /* the stream will fill it in */ }
  connect();
  route();
  setInterval(updateClock, 15000);
  // Safety net: if the live stream stalls (a proxy buffering it, a phone waking up),
  // fall back to polling the state until the stream delivers again.
  S.lastMsg = Date.now();
  setInterval(async () => {
    if (document.hidden || Date.now() - S.lastMsg < 8000) return;
    try { onState(await api("api/state")); S.lastOk = Date.now(); setConn(true); } catch { setConn(false); }
  }, 4000);
  if ("serviceWorker" in navigator && window.isSecureContext) navigator.serviceWorker.register("sw.js").catch(() => {});
}
