/* The temperature graph: every probe on one axis (raw readings), target band, markers, a short
   projection, time ranges, pinch zoom, show/hide per probe. Used live and on the review page. */
"use strict";

const PROBE_IDS = ["p1", "p2", "p3", "p4"];
const RANGES = [["0.5", "30 min"], ["1", "1 h"], ["3", "3 h"], ["6", "6 h"], ["all", "All"]];
const GRAPH_EVENTS = "vent,lid,fuel,fuel_left,relight,meat_on,wrap,rest,lit,step,note,sim_fault,pit_target,probes,alarm";
// One colour per socket. It never changes with the role, so a line keeps its colour if you
// swap what the probe is for.
const probeCss = (id) => css(`--s${PROBE_IDS.indexOf(id) + 1}`);
const store = { get(k, d) { try { return JSON.parse(localStorage.getItem(k)) ?? d; } catch { return d; } },
  set(k, v) { try { localStorage.setItem(k, JSON.stringify(v)); } catch { /* private window */ } } };

function clock(ts, secs) { return new Date(ts * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", ...(secs ? { second: "2-digit" } : {}) }); }
function durTxt(min) { if (min == null) return "--"; if (min < 1) return "now"; if (min < 90) return `${Math.round(min)} min`; const h = Math.floor(min / 60), m = Math.round(min % 60 / 5) * 5; return m === 60 ? `${h + 1} h` : m ? `${h} h ${m} min` : `${h} h`; }

class Graph {
  constructor(el, { cookId, probes, live, target, tol }) {
    Object.assign(this, { el, cookId, probes: probes.filter((p) => p.role !== "unused"), live, target, tol });
    this.hidden = new Set(store.get("graph.hidden", []));
    this.marksOn = store.get("graph.marks", true);
    this.range = live ? store.get("graph.range", "3") : "all";
    this.raw = {}; this.events = []; this.follow = true; this.lastTs = null; this.busy = false; this.lastFetch = 0; this.lastEv = 0;
    this.html();
  }
  html() {
    this.el.innerHTML = `
      <div class="g-bar" role="group" aria-label="Time range">${RANGES.map(([v, l]) => `<button type="button" class="seg" data-range="${v}">${l}</button>`).join("")}</div>
      <div class="g-read" id="g-read" aria-live="off"></div>
      <div class="g-plot"></div>
      <div class="g-tools" role="group" aria-label="Zoom and markers">
        <button type="button" class="btn g-t" data-z="back" aria-label="Earlier">${icon("left")}</button>
        <button type="button" class="btn g-t" data-z="out" aria-label="Zoom out">${icon("minus")}</button>
        <button type="button" class="btn g-t" data-z="in" aria-label="Zoom in">${icon("plus")}</button>
        <button type="button" class="btn g-t" data-z="fwd" aria-label="Later">${icon("right")}</button>
        <button type="button" class="btn g-t wide" data-marks aria-pressed="${this.marksOn}">Marks</button>
        <button type="button" class="btn g-t wide" data-full aria-pressed="false">Bigger</button></div>
      <div class="g-probes" role="group" aria-label="Show or hide probes"></div>
      <div class="g-insight"></div>
      <details class="g-table"><summary>Table of readings</summary><div class="g-tablebody"></div></details>`;
    this.plotEl = $(".g-plot", this.el); this.readEl = $(".g-read", this.el);
    $$("[data-range]", this.el).forEach((b) => b.onclick = () => this.setRange(b.dataset.range));
    $$("[data-z]", this.el).forEach((b) => b.onclick = () => this.zoomBtn(b.dataset.z));
    const mk = $("[data-marks]", this.el);
    mk.onclick = () => { this.marksOn = !this.marksOn; store.set("graph.marks", this.marksOn); mk.setAttribute("aria-pressed", String(this.marksOn)); this.u && this.u.redraw(false); };
    const full = $("[data-full]", this.el);
    full.onclick = () => { const on = this.el.classList.toggle("full"); document.body.classList.toggle("graph-full", on); full.setAttribute("aria-pressed", String(on)); full.textContent = on ? "Close" : "Bigger"; this.resize(); };
    $(".g-table", this.el).ontoggle = () => this.table();
    this.renderProbes(); this.syncRange();
  }
  syncRange() { $$("[data-range]", this.el).forEach((b) => b.setAttribute("aria-pressed", String(this.follow && b.dataset.range === this.range))); }
  destroy() { if (this.el.classList.contains("full")) document.body.classList.remove("graph-full"); if (this.u) { this.u.destroy(); this.u = null; } this.dead = true; }

  async load() {
    const [rd, evs] = await Promise.all([api(`api/cooks/${this.cookId}/series?points=1600`), api(`api/cooks/${this.cookId}/events?kinds=${GRAPH_EVENTS}`)]);
    if (this.dead) return;
    this.raw = rd.probes || {}; this.setEvents(evs); this.noteLast(); this.lastFetch = this.lastEv = Date.now();
    this.make();
  }
  noteLast() { let m = null; for (const k in this.raw) { const t = this.raw[k].t; if (t.length) m = Math.max(m ?? 0, t[t.length - 1]); } this.lastTs = m; }
  setEvents(evs) {
    this.events = [];
    for (const e of evs) {
      const d = e.data || {}; let label = null, k = e.kind;
      if (k === "vent") label = `Vents ${d.bottom_mm} mm / ${d.top_pct}%`;
      else if (k === "lid") label = d.open ? "Lid open" : "Lid closed";
      else if (k === "fuel") label = "Charcoal added"; else if (k === "relight") label = "Relit"; else if (k === "fuel_left") label = `Charcoal left: ${d.kg} kg (as lump)`;
      else if (k === "meat_on") label = "Meat on"; else if (k === "wrap") label = "Wrapped"; else if (k === "rest") label = "Off to rest"; else if (k === "lit") label = "Lit";
      else if (k === "step") label = `Step: ${this.stepName(d.to)}`;
      else if (k === "note") label = `Note: ${d.text}`; else if (k === "sim_fault") label = `Sim: ${d.fault}`; else if (k === "probes") label = "Probes changed";
      else if (k === "alarm" && d.reason !== "recovered" && d.severity === "urgent") label = d.title;
      if (label) this.events.push({ ts: e.ts, kind: k, label });
    }
    this.targets = evs.filter((e) => e.kind === "pit_target").map((e) => ({ ts: e.ts, t: e.data.target, tol: e.data.tolerance }));
  }
  stepName(id) { return (S.state && S.state.step_names && S.state.step_names[id]) || String(id || "").replace(/_/g, " "); }

  async refresh() {               // live: only what is new
    if (!this.live || this.busy || !this.u || Date.now() - this.lastFetch < 3000) return;
    this.busy = true;
    try {
      const rd = await api(`api/cooks/${this.cookId}/series?points=0${this.lastTs ? `&since=${this.lastTs}` : ""}`);
      this.lastFetch = Date.now();
      let n = 0;
      for (const [k, s] of Object.entries(rd.probes || {})) {
        const r = this.raw[k] || (this.raw[k] = { t: [], v: [] });
        if (r.t.length && s.t.length && r.v[r.v.length - 1] != null && s.v[0] != null && s.t[0] - r.t[r.t.length - 1] > 300) { r.t.push(r.t[r.t.length - 1] + 1); r.v.push(null); }
        r.t = r.t.concat(s.t); r.v = r.v.concat(s.v); n += r.t.length;
      }
      if (this.dead) return;
      if (n > 9000) { this.busy = false; await this.load(); return; }        // let the server thin it again
      this.noteLast();
      if (Date.now() - this.lastEv > 8000) { this.lastEv = Date.now(); this.setEvents(await api(`api/cooks/${this.cookId}/events?kinds=${GRAPH_EVENTS}`)); if (typeof renderVentLog === "function") renderVentLog(); }
      if (this.dead || !this.u) return;
      const keep = [this.u.scales.x.min, this.u.scales.x.max];
      this.u.setData(this.data(), false);
      if (this.follow) this.applyRange(); else this.u.setScale("x", { min: keep[0], max: keep[1] });
      if (this.u.cursor.left < 0) this.readout(null);
    } catch { /* next time */ } finally { this.busy = false; }
  }
  update(st) {                    // a new state: roles, targets, rates
    const sig = JSON.stringify(st.probes.map((p) => [p.probe, p.role, p.name]));
    this.state = st; this.target = st.pit.target; this.tol = st.pit.tolerance;
    if (this.sig && this.sig !== sig) { this.probes = st.probes.filter((p) => p.role !== "unused"); if (this.u) this.make(); }
    this.sig = sig;
    this.renderProbes(); this.insight(st); this.refresh();
    if (this.u && this.u.cursor.left < 0) this.readout(null);
  }

  data() {
    const tabs = this.probes.map((p) => { const r = this.raw[p.probe] || { t: [], v: [] }; return [r.t, r.v.map(cv)]; });
    if (!tabs.some((t) => t[0].length)) return [[], ...tabs.map(() => [])];
    // each probe has its own times: "no sample here" must not break the line, a real gap (null) must
    return uPlot.join(tabs);
  }
  height() { return this.el.classList.contains("full") ? Math.max(260, innerHeight - 330) : 280; }
  width() { return Math.max(260, this.plotEl.clientWidth || 330); }
  resize() { if (this.u) this.u.setSize({ width: this.width(), height: this.height() }); }
  make() {
    if (this.u) this.u.destroy();
    this.plotEl.innerHTML = "";
    const line = css("--line"), ink = css("--muted"), font = "12px system-ui";
    const g = { stroke: line, width: 1 };
    this.u = new uPlot({
      width: this.width(), height: this.height(), legend: { show: false }, padding: [18, 8, 0, 0],
      cursor: { drag: { x: false, y: false }, points: { size: 9 }, y: false },
      series: [{}, ...this.probes.map((p) => ({ label: p.name || p.probe, stroke: probeCss(p.probe), width: p.role === "grate" ? 3 : 2,
        dash: p.role === "exhaust" ? [6, 4] : p.role === "ambient" ? [2, 4] : undefined, spanGaps: false, points: { show: false }, show: !this.hidden.has(p.probe) }))],
      scales: { x: { time: true, range: (u, a, b) => [a, b] }, y: { range: (u, lo, hi) => this.yRange(u, lo, hi) } },
      axes: [{ stroke: ink, grid: g, ticks: g, font, values: (u, s) => s.map((v) => clock(v)), space: 62 },
        { stroke: ink, grid: g, ticks: g, font, size: 44, values: (u, s) => s.map((v) => `${Math.round(v)}°`) }],
      hooks: { drawClear: [(u) => this.drawBand(u)], draw: [(u) => { this.drawMeatTargets(u); this.drawAhead(u); this.drawMarks(u); }],
        setCursor: [(u) => this.readout(u.cursor.left >= 0 ? u.posToVal(u.cursor.left, "x") : null)] },
    }, this.data(), this.plotEl);
    this.applyRange(); this.touch(); this.readout(null);
    this.plotEl.setAttribute("role", "img"); this.plotEl.setAttribute("aria-label", "Temperature graph. The same readings are in the table below.");
  }
  bounds() { let a = Infinity, b = -Infinity; for (const p of this.probes) { const t = (this.raw[p.probe] || { t: [] }).t; if (t.length) { a = Math.min(a, t[0]); b = Math.max(b, t[t.length - 1]); } } return a < b ? [a, b] : a === b ? [a - 60, b + 60] : [Date.now() / 1000 - 600, Date.now() / 1000]; }
  setRange(r) { this.range = r; this.follow = true; if (this.live) store.set("graph.range", r); this.applyRange(); }
  applyRange() {
    const [a, b] = this.bounds(); const span = this.range === "all" ? b - a : Math.min(+this.range * 3600, Math.max(600, b - a));
    const ahead = this.live ? Math.max(60, Math.min(900, span * 0.12)) : span * 0.02;
    this.u && this.u.setScale("x", { min: this.range === "all" ? a : b - span, max: b + ahead }); this.syncRange();
  }
  view(min, max) {
    const [a, b] = this.bounds(); const full = b - a + 1200; let span = Math.max(120, Math.min(full, max - min));
    min = Math.max(a - 600, Math.min(min, b + 600 - span)); this.follow = false; this.u.setScale("x", { min, max: min + span }); this.syncRange();
  }
  zoomBtn(k) {
    if (!this.u) return; const { min, max } = this.u.scales.x, s = max - min, end = this.follow && this.live;
    if (k === "in") end ? this.view(max - s / 2, max) : this.view(min + s / 4, max - s / 4);
    else if (k === "out") end ? this.view(max - s * 2, max) : this.view(min - s / 2, max + s / 2);
    else this.view(min + (k === "fwd" ? s / 2 : -s / 2), max + (k === "fwd" ? s / 2 : -s / 2));
  }
  touch() {                       // one finger reads values, two fingers zoom and move
    const o = this.u.over; let st = null; o.style.touchAction = "pan-y";
    const xs = (e) => { const r = o.getBoundingClientRect(); return [...e.touches].map((t) => t.clientX - r.left); };
    const scrub = (e) => { const r = o.getBoundingClientRect(), t = e.touches[0]; this.pin = { ts: this.u.posToVal(Math.max(0, Math.min(r.width, t.clientX - r.left)), "x"), at: Date.now() }; this.u.setCursor({ left: Math.max(0, Math.min(r.width, t.clientX - r.left)), top: t.clientY - r.top }); };
    o.addEventListener("touchstart", (e) => { if (e.touches.length === 2) { const [a, b] = xs(e), x = this.u.scales.x; st = { a, b, min: x.min, max: x.max, w: o.clientWidth }; e.preventDefault(); } else { st = null; scrub(e); } }, { passive: false });
    o.addEventListener("touchmove", (e) => {
      if (st && e.touches.length === 2) {
        e.preventDefault(); const [a, b] = xs(e), d0 = Math.max(20, Math.abs(st.b - st.a)), d1 = Math.max(20, Math.abs(b - a)), span = (st.max - st.min) * d0 / d1;
        const mid0 = (st.a + st.b) / 2, mid1 = (a + b) / 2, at = st.min + mid0 / st.w * (st.max - st.min); this.view(at - mid1 / st.w * span, at - mid1 / st.w * span + span);
      } else if (e.touches.length === 1 && !st) scrub(e);
    }, { passive: false });
    o.addEventListener("wheel", (e) => { if (!e.ctrlKey && !e.shiftKey) return; e.preventDefault(); const { min, max } = this.u.scales.x, f = e.deltaY > 0 ? 1.25 : 0.8, at = this.u.posToVal(e.offsetX, "x"); this.view(at - (at - min) * f, at + (max - at) * f); }, { passive: false });
    o.addEventListener("dblclick", () => this.setRange(this.range));
  }

  bands(u) {                      // the pit target over time, as [from, to, target, tolerance]
    const { min, max } = u.scales.x, out = []; let ts = this.targets;
    if (!ts.length) return this.target == null ? [] : [[min, max, this.target, this.tol || 8]];
    ts.forEach((x, i) => { if (x.t != null) out.push([x.ts, i + 1 < ts.length ? ts[i + 1].ts : max, x.t, x.tol || 8]); });
    return out.filter((b) => b[1] > min && b[0] < max);
  }
  pitShown() { const p = this.probes.find((x) => x.role === "grate"); return p && !this.hidden.has(p.probe); }
  yRange(u, lo, hi) {
    if (lo == null) return [0, 200];
    if (this.pitShown() && u.scales.x.min != null) for (const b of this.bands(u)) { lo = Math.min(lo, cv(b[2] - b[3])); hi = Math.max(hi, cv(b[2] + b[3])); }
    const pad = Math.max(3, (hi - lo) * 0.06); return [Math.floor(lo - pad), Math.ceil(hi + pad)];
  }
  drawBand(u) {
    if (!this.pitShown()) return; const c = u.ctx, { left, top, width, height } = u.bbox; c.save(); c.beginPath(); c.rect(left, top, width, height); c.clip();
    c.fillStyle = css("--band");
    for (const [a, b, t, tol] of this.bands(u)) { const x0 = u.valToPos(a, "x", true), x1 = u.valToPos(b, "x", true), y0 = u.valToPos(cv(t + tol), "y", true), y1 = u.valToPos(cv(t - tol), "y", true); c.fillRect(x0, y0, x1 - x0, y1 - y0); const ym = u.valToPos(cv(t), "y", true); c.globalAlpha = 0.6; c.strokeStyle = css("--muted"); c.lineWidth = devicePixelRatio; c.beginPath(); c.moveTo(x0, ym); c.lineTo(x1, ym); c.stroke(); c.globalAlpha = 1; }
    c.restore();
  }
  hline(u, y, x0, x1, color, dash, w = 1.5) { const c = u.ctx, d = devicePixelRatio; c.save(); c.beginPath(); c.rect(u.bbox.left, u.bbox.top, u.bbox.width, u.bbox.height); c.clip(); c.beginPath(); c.strokeStyle = color; c.lineWidth = w * d; c.setLineDash(dash.map((v) => v * d)); c.moveTo(x0[0], x0[1]); c.lineTo(x1[0], x1[1]); c.stroke(); c.restore(); }
  drawMeatTargets(u) {
    const st = this.state; if (!st || !this.live) return; const seen = new Set();
    for (const p of st.probes) if (p.role === "meat" && p.target && !this.hidden.has(p.probe) && !seen.has(p.target[0])) {
      seen.add(p.target[0]); const v = cv(p.target[0]); if (v > u.scales.y.max || v < u.scales.y.min) continue;
      const y = u.valToPos(v, "y", true); this.hline(u, y, [u.bbox.left, y], [u.bbox.left + u.bbox.width, y], probeCss(p.probe), [2, 5], 1.5);
      this.tag(u, `meat ${Math.round(v)}°`, u.bbox.left + 4 * devicePixelRatio, y - 14 * devicePixelRatio, css("--muted"));
    }
  }
  drawAhead(u) {                  // where each line is heading: dashed, short, only on the live graph
    const st = this.state; if (!st || !this.live || !this.follow) return;
    for (const p of st.probes) {
      const r = this.raw[p.probe]; if (!r || !r.t.length || this.hidden.has(p.probe) || p.temp == null) continue;
      const rate = p.role === "grate" ? (st.pit.heading ? st.pit.heading.rate : null) : p.role === "meat" && p.rate_per_h != null ? p.rate_per_h / 60 : null; if (rate == null) continue;
      const t0 = r.t[r.t.length - 1], t1 = Math.min(u.scales.x.max, t0 + (p.role === "grate" ? 600 : 1800)), v1 = p.temp + rate * (t1 - t0) / 60;
      this.hline(u, 0, [u.valToPos(t0, "x", true), u.valToPos(cv(p.temp), "y", true)], [u.valToPos(t1, "x", true), u.valToPos(cv(v1), "y", true)], probeCss(p.probe), [3, 4], 2);
    }
  }
  tag(u, txt, x, y, color) { const c = u.ctx, d = devicePixelRatio; c.save(); c.font = `600 ${11 * d}px system-ui`; c.textBaseline = "top"; c.textAlign = "left"; const w = c.measureText(txt).width; x = Math.min(x, u.bbox.left + u.bbox.width - w - 2 * d); c.fillStyle = css("--card"); c.globalAlpha = 0.85; c.fillRect(x - 2 * d, y - 1 * d, w + 4 * d, 13 * d); c.globalAlpha = 1; c.fillStyle = color; c.fillText(txt, x, y); c.restore(); }
  drawMarks(u) {
    if (!this.marksOn) return; const c = u.ctx, d = devicePixelRatio, { left, top, width, height } = u.bbox, taken = [];
    const letter = { vent: "V", lid: "L", fuel: "C", fuel_left: "C", relight: "F", meat_on: "M", wrap: "W", rest: "R", lit: "F", step: "S", note: "N", alarm: "!", probes: "P", sim_fault: "×" };
    c.save(); c.font = `700 ${10 * d}px system-ui`; c.textAlign = "center"; c.textBaseline = "middle";
    const strongKinds = ["alarm", "vent", "lid", "fuel", "wrap", "meat_on"], rank = (e) => strongKinds.includes(e.kind) ? 0 : 1;
    for (const e of [...this.events].sort((a, b) => rank(a) - rank(b))) {
      if (e.kind === "lid" && e.label === "Lid closed") continue;
      const x = Math.round(u.valToPos(e.ts, "x", true)); if (x < left || x > left + width) continue;
      const strong = !rank(e), free = taken.every((t) => Math.abs(t - x) >= 15 * d), col = e.kind === "alarm" ? css("--bad") : strong ? css("--ink") : css("--muted");
      if (!strong && !free) continue;                  // a step change next to a vent change adds nothing
      c.globalAlpha = 0.45; c.strokeStyle = col; c.lineWidth = d; c.setLineDash([3 * d, 4 * d]); c.beginPath(); c.moveTo(x, top); c.lineTo(x, top + height); c.stroke(); c.globalAlpha = 1; c.setLineDash([]);
      if (!free) continue; taken.push(x);
      c.fillStyle = col; c.beginPath(); c.arc(x, top - 9 * d, 7.5 * d, 0, 7); c.fill(); c.fillStyle = css("--card"); c.fillText(letter[e.kind] || "•", x, top - 8.5 * d);
    }
    c.restore();
  }
  at(p, ts) { const r = this.raw[p]; if (!r || !r.t.length) return null; let lo = 0, hi = r.t.length - 1; while (lo < hi) { const m = (lo + hi + 1) >> 1; if (r.t[m] <= ts) lo = m; else hi = m - 1; } if (r.t[lo] > ts + 1 || ts - r.t[lo] > 300) return null; return r.v[lo]; }
  readout(ts) {                   // the values under your finger; without a finger, how to use it
    const el = this.readEl; if (!el) return;
    if (ts == null && this.pin && Date.now() - this.pin.at < 12000) ts = this.pin.ts;      // keep it a while after lifting the finger
    if (ts == null) { el.textContent = this.events.length || this.lastTs ? "Slide a finger along the graph to read it. Two fingers zoom." : "Waiting for the first readings…"; el.classList.add("hint"); return; }
    el.classList.remove("hint"); el.textContent = "";
    const b = document.createElement("b"); b.textContent = clock(ts, true); el.append(b);
    for (const p of this.probes) { if (this.hidden.has(p.probe)) continue; const v = this.at(p.probe, ts); const s = document.createElement("span"); const k = document.createElement("i"); k.style.background = probeCss(p.probe); const n = document.createElement("strong"); n.textContent = fmtT(v, 1); s.append(k, n, ` ${p.name || p.probe}`); el.append(s); }
    const span = this.u.scales.x.max - this.u.scales.x.min, near = this.events.filter((e) => Math.abs(e.ts - ts) < span * 0.02).slice(0, 3);
    for (const e of near) { const s = document.createElement("span"); s.className = "ev"; s.textContent = `${clock(e.ts)} ${e.label}`; el.append(s); }
  }

  renderProbes() {
    const el = $(".g-probes", this.el); const cur = Object.fromEntries(((this.state && this.state.probes) || []).map((p) => [p.probe, p]));
    const html = this.probes.map((p) => {
      const c = cur[p.probe], on = !this.hidden.has(p.probe); let sub = "", eta = "";
      if (this.live && c) {
        const rate = p.role === "grate" ? pitRate(this.state) : p.role === "meat" ? rateHTxt(c.rate_per_h) : c.rate_per_h == null ? "" : rateTxt(c.rate_per_h / 60);
        eta = c.stale || !c.eta ? "" : c.eta.min > 0 ? `${fmtT(c.target[0])} in ${durTxt(c.eta.min)} if there's no stall` : "at target";
        sub = c.stale ? staleTxt(c) : rate;
      }
      return `<button type="button" class="g-probe${on ? "" : " off"}" data-toggle="${p.probe}" aria-pressed="${on}"><i style="background:${probeCss(p.probe)}"></i><span class="n">${esc(p.name || p.probe.toUpperCase())}</span>${this.live ? `<b>${c && !c.stale ? fmtT(c.temp) : "--"}</b>` : ""}<span class="r">${esc(sub)}</span>${eta ? `<span class="e">${esc(eta)}</span>` : ""}</button>`;
    }).join("");
    if (el._h === html) return; el._h = html; el.innerHTML = html;
    $$("[data-toggle]", el).forEach((b) => b.onclick = () => {
      const id = b.dataset.toggle; this.hidden.has(id) ? this.hidden.delete(id) : this.hidden.add(id); store.set("graph.hidden", [...this.hidden]);
      if (this.u) this.u.setSeries(this.probes.findIndex((p) => p.probe === id) + 1, { show: !this.hidden.has(id) }); this.renderProbes();
    });
  }
  insight(st) {                   // the graph in words, so he can judge for himself
    const el = $(".g-insight", this.el), out = [], h = st.pit.heading;
    if (h && st.pit.temp != null) {
      const p5 = h.rate * 5;
      out.push(Math.abs(p5) < 1 ? "Pit is holding steady." : `Pit is ${p5 > 0 ? "climbing" : "falling"} ${fmtDelta(Math.abs(p5))} every 5 min: about ${fmtT(h.temp)} in ${h.in_min} min if nothing changes.` + (h.to_target_min ? ` It passes ${fmtT(st.pit.target)} in ${durTxt(h.to_target_min)}.` : ""));
    }
    for (const p of st.probes) if (p.role === "meat" && !p.stale) {
      if (p.stall === "stalled") out.push(`${p.name} is in the stall: hardly rising. Normal, and it can last hours.`);
      else if (p.eta && p.eta.min > 0) out.push(`${p.name} reaches ${fmtT(p.target[0])} at about ${clock(st.now + p.eta.min * 60)} on its current trend, if it doesn't stall.`);
    }
    const html = out.map((t) => `<p>${esc(t)}</p>`).join("") + (out.length ? `<p class="small muted">Straight from the raw readings. Trends are estimates.</p>` : "");
    if (el._h !== html) { el._h = html; el.innerHTML = html; }
  }
  table() {
    const d = $(".g-table", this.el); if (!d.open) return; const [a, b] = this.u ? [Math.max(this.bounds()[0], this.u.scales.x.min), Math.min(this.bounds()[1], this.u.scales.x.max)] : this.bounds();
    const step = [60, 120, 300, 600, 900, 1800, 3600].find((s) => (b - a) / s <= 24) || 3600; const rows = [];
    for (let t = Math.ceil(b / step) * step; t >= a; t -= step) { const tt = Math.min(t, b); rows.push(`<tr><td>${clock(tt)}</td>${this.probes.map((p) => `<td>${fmtT(this.at(p.probe, tt), 1)}</td>`).join("")}</tr>`); }
    $(".g-tablebody", d).innerHTML = `<table><thead><tr><th>Time</th>${this.probes.map((p) => `<th>${esc(p.name || p.probe)}</th>`).join("")}</tr></thead><tbody>${rows.join("")}</tbody></table>`;
  }
}
window.addEventListener("resize", () => { if (S.graph) S.graph.resize(); });
