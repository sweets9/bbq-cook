/* Everything the owner decides: starting a cook, changing one while it runs, his own alerts,
   charcoal, and his own cooks and stages. */
"use strict";

// ------------------------------------------------------------------ helpers
const toC = (v) => v === "" || v == null || !Number.isFinite(+v) ? null : units() === "F" ? (+v - 32) * 5 / 9 : +v;
const inU = (c, dp = 0) => c == null ? "" : String(+cv(c).toFixed(dp));
const localDT = (d) => new Date(d.getTime() - d.getTimezoneOffset() * 60000).toISOString().slice(0, 16);
const fromLocal = (v) => v ? new Date(v).getTime() / 1000 : null;
const field = (id, label, value, attrs = "") => `<div><label for="${id}">${esc(label)}</label><input id="${id}" type="number" inputmode="decimal" step="any" value="${esc(value ?? "")}" ${attrs}></div>`;
const pick = (id, label, opts, val) => `<div><label for="${id}">${esc(label)}</label><select id="${id}">${opts.map(([v, l]) => `<option value="${esc(v)}" ${String(v) === String(val) ? "selected" : ""}>${esc(l)}</option>`).join("")}</select></div>`;
const FUEL_NAMES = { beads: "Heat beads (briquettes)", lump: "Lump charcoal", mix: "A mix" };
const ROLE_NAMES = [["grate", "Pit"], ["meat", "Meat"], ["exhaust", "Exhaust"], ["ambient", "Outside"], ["unused", "Not used"]];
const beadG = () => (S.state && S.state.active && S.state.fuel && S.state.fuel.bead_g) || (S.settings && S.settings.fuel && S.settings.fuel.bead_g) || 25;
function amountTxt(a) { const o = []; if (a.beads_kg > 0) o.push(`${Math.round(a.beads_kg * 1000 / beadG())} heat beads (${a.beads_kg.toFixed(1)} kg)`); if (a.lump_kg > 0) o.push(`${a.lump_kg.toFixed(1)} kg lump`); return o.join(" + ") || "nothing"; }

// A bottom sheet. onOk returns false to stay open; errors show as a toast and keep it open.
function openSheet(title, html, okLabel, onOk) {
  const el = $("#sheet"), from = document.activeElement;
  el.innerHTML = `<div class="sheet-in" role="dialog" aria-modal="true" aria-labelledby="sheet-t"><div class="row"><h2 id="sheet-t" class="grow">${esc(title)}</h2><button type="button" class="btn" id="sheet-x" aria-label="Close">${icon("x")}</button></div>
    <form id="sheet-f"><div class="sheet-body">${html}</div>${okLabel ? `<button type="submit" class="btn big primary block" id="sheet-ok">${esc(okLabel)}</button>` : ""}</form></div>`;
  el.hidden = false; document.body.classList.add("sheet-open");
  const close = () => { el.hidden = true; el.innerHTML = ""; document.body.classList.remove("sheet-open"); document.removeEventListener("keydown", key); if (from && from.isConnected) from.focus(); };
  const key = (e) => { if (e.key === "Escape") close(); };
  document.addEventListener("keydown", key); $("#sheet-x").onclick = close; el.onclick = (e) => { if (e.target === el) close(); };
  $("#sheet-f").onsubmit = async (e) => { e.preventDefault(); const ok = $("#sheet-ok"); if (!ok) return; ok.disabled = true; try { if (await onOk() !== false) close(); } catch (err) { toast(err.message, 5000); } finally { if (ok.isConnected) ok.disabled = false; } };
  $("#sheet-x").focus({ preventScroll: true });
  return close;
}
window.addEventListener("hashchange", () => { const el = $("#sheet"); if (!el.hidden) { el.hidden = true; el.innerHTML = ""; document.body.classList.remove("sheet-open"); } });

// ------------------------------------------------------------------ "Change this cook"
function renderChange(st) {
  const el = $("#change"); if (!el) return;
  const mt = st.probes.find((p) => p.role === "meat" && p.target), on = st.alerts.filter((a) => a.on !== false).length;
  const sig = JSON.stringify([st.pit.target, mt && mt.target, st.coaching, on, st.safety && st.safety.warning, st.monitor, units()]);
  if (S.changeSig === sig) return; S.changeSig = sig;
  const b = (id, l, v) => `<button type="button" class="btn ctl" id="${id}"><span>${l}</span><b>${esc(v)}</b></button>`;
  el.innerHTML = `<h2>Change anything</h2><div class="ctls">
    ${b("ch-pit", "Pit target", st.pit.target == null ? "none" : fmtT(st.pit.target))}
    ${st.monitor ? "" : b("ch-meat", "Meat target", mt ? fmtT(mt.target[0]) : "none")}
    ${b("ch-alerts", "My alerts", on ? String(on) : "none")}
    ${b("ch-probes", "Probes", "swap or name")}
    ${st.monitor ? "" : b("ch-stages", "Stages", "edit") + b("ch-times", "Times", "eat, lit, on") + b("ch-coach", "Vent advice", st.coaching ? "on" : "off")}</div>
    ${st.safety && st.safety.warning ? `<p class="small warn-text" id="safety-warn">${esc(st.safety.warning)}</p>` : ""}`;
  $("#ch-pit").onclick = openPitSheet; $("#ch-alerts").onclick = openAlertSheet; $("#ch-probes").onclick = openProbeSheet;
  if (st.monitor) return;
  $("#ch-meat").onclick = openMeatSheet; $("#ch-stages").onclick = openStageSheet; $("#ch-times").onclick = openTimeSheet;
  $("#ch-coach").onclick = async () => { const to = !S.state.coaching; await act("coaching", { on: to }); toast(to ? "Vent advice is on" : "Vent advice is off. Alarms still work."); };
}
function openPitSheet() {
  const st = S.state, p = st.pit;
  openSheet("Pit target", `${field("sh-pit", `Target (°${units()})`, inU(p.target))}
    <div class="presets">${[110, 125, 150, 180, 220, 250].map((c) => `<button type="button" class="btn preset" data-v="${c}">${fmtT(c)}</button>`).join("")}</div>
    <p class="small muted">${p.planned != null ? `This cook's plan says ${fmtT(p.planned)} for this stage. ` : ""}Any temperature is fine: I work out new vents for it.</p>
    ${p.planned != null && p.target !== p.planned ? `<button type="button" class="btn" id="sh-back">Back to the plan (${fmtT(p.planned)})</button>` : ""}`, "Set target", async () => {
    const v = toC($("#sh-pit").value); if (v == null) throw new Error("Enter a temperature"); await act("set_target", { target: v }); toast(`Pit target ${fmtT(v)}`);
  });
  $$("#sheet [data-v]").forEach((b) => b.onclick = () => { $("#sh-pit").value = inU(+b.dataset.v); });
  const back = $("#sh-back"); if (back) back.onclick = async () => { await act("set_target", { target: null }); $("#sheet-x").click(); };
}
function safetyHtml(i) { return i ? `<div class="safety"><b>Food safety</b><p>${esc(i.text)}</p><p class="small">${i.sources.map((x) => `<a href="${esc(x.url)}" target="_blank" rel="noopener">${esc(x.name)}</a>`).join("<br>")}</p></div>` : ""; }
function openMeatSheet() {
  const st = S.state, meats = st.probes.filter((p) => p.role === "meat");
  openSheet("Meat target", `${meats.map((p) => field(`sh-m-${p.probe}`, `${p.name || "Meat"}: take it off at (°${units()})`, p.target ? inU(p.target[0]) : "")).join("") || field("sh-m-all", `Take it off at (°${units()})`, inU(st.done_range && st.done_range[0]))}
    <p class="small muted">Stages that end at a meat temperature move by the same amount.</p>${safetyHtml(st.safety)}`, "Set target", async () => {
    const vals = meats.map((p) => [p.probe, toC($(`#sh-m-${p.probe}`).value), p.target ? p.target[0] : null]);
    if (!meats.length) { await act("set_meat_target", { temp: toC($("#sh-m-all").value) }); return; }
    const same = vals.every((v) => v[1] === vals[0][1]);
    if (same) { await act("set_meat_target", { temp: vals[0][1] }); for (const v of vals) if (S.state.meat_targets[v[0]]) await act("set_meat_target", { probe: v[0], temp: null }); }
    else for (const [pr, v, old] of vals) if (v == null || Math.abs(v - (old ?? -99)) > 0.4) await act("set_meat_target", { probe: pr, temp: v });
    toast("Meat target set");
  });
}
function openTimeSheet() {
  const st = S.state, t = st.times, row = (id, l, v) => `<label for="${id}">${l}</label><input id="${id}" type="datetime-local" value="${v ? localDT(new Date(v * 1000)) : ""}">`;
  openSheet("Times", `${row("sh-eat", "Eat at", st.cook.eat_by)}${row("sh-lit", "Fire was lit", t.lit_at)}${row("sh-on", "Meat went on", t.meat_on_at)}${row("sh-wr", "Wrapped", t.wrapped_at)}
    <p class="small muted">Fix a time if I got it wrong. Leave one empty if it hasn't happened.</p>`, "Save times", async () => {
    const d = {}, put = (k, id, old) => { const v = fromLocal($(id).value); if ((v ?? null) !== (old ?? null) && !(v && old && Math.abs(v - old) < 60)) d[k] = v; };
    put("eat_by", "#sh-eat", st.cook.eat_by); put("lit_at", "#sh-lit", t.lit_at); put("meat_on_at", "#sh-on", t.meat_on_at); put("wrapped_at", "#sh-wr", t.wrapped_at);
    if (Object.keys(d).length) await act("set_times", d); toast("Times saved");
  });
}
function openStepSheet() {
  const st = S.state;
  const close = openSheet("Go to a step", `<p class="small muted">Jump anywhere. Nothing is lost, and you can come back.</p><div class="steplist">${st.steps.filter((x) => x !== "done").map((x) => `<button type="button" class="btn block${x === st.step.id ? " sel" : ""}" data-go="${esc(x)}">${esc(st.step_names[x])}${x === st.step.id ? " (now)" : ""}</button>`).join("")}</div>`);
  $$("#sheet [data-go]").forEach((b) => b.onclick = async () => { await act("goto", { step: b.dataset.go }); close(); });
}

// ------------------------------------------------------------------ probes mid-cook
function probeRows(prefix, probes, live) {
  return probes.map((p) => { const c = live && live.find((x) => x.probe === p.probe); return `<div class="probe-row"><i class="swatch" style="background:${probeCss(p.probe)}"></i><b>${p.probe.toUpperCase()}</b><span class="now" data-now="${p.probe}">${c && c.raw != null ? fmtT(c.raw, 1) : ""}</span>
    <label class="sr-only" for="${prefix}-role-${p.probe}">${p.probe.toUpperCase()} role</label><select id="${prefix}-role-${p.probe}">${ROLE_NAMES.map(([r, l]) => `<option value="${r}" ${r === p.role ? "selected" : ""}>${l}</option>`).join("")}</select>
    <label class="sr-only" for="${prefix}-name-${p.probe}">${p.probe.toUpperCase()} name</label><input id="${prefix}-name-${p.probe}" value="${esc(p.name)}" placeholder="Name" maxlength="30"></div>`; }).join("");
}
const readProbes = (prefix) => PROBE_IDS.map((id) => ({ probe: id, role: $(`#${prefix}-role-${id}`).value, name: $(`#${prefix}-name-${id}`).value.trim() }));
function openProbeSheet() {
  const st = S.state;
  openSheet("Probes", `<p class="small muted">What is each socket reading? Change it any time: the history, times and charcoal estimate all stay.</p>${probeRows("sh", st.probes, st.probes)}
    <p class="small muted">Not sure which is which? Hold a probe in your hand and watch its number here.</p>`, "Save probes", async () => {
    const ps = readProbes("sh"); if (ps.filter((p) => p.role === "grate").length > 1) throw new Error("Only one probe can be the pit probe"); await act("probes", { probes: ps }); toast("Probes changed");
  });
  const t = setInterval(() => { const el = $("#sheet"); if (el.hidden || !$("[data-now]", el)) { clearInterval(t); return; } for (const p of S.state.probes || []) { const n = $(`[data-now="${p.probe}"]`, el); if (n) n.textContent = p.raw != null && !p.stale ? fmtT(p.raw, 1) : p.role === "unused" && p.raw != null ? fmtT(p.raw, 1) : "--"; } }, 1000);
}

// ------------------------------------------------------------------ the owner's alerts
function alertRow(a, i, probes) {
  return `<fieldset class="al" data-i="${i}" data-id="${esc(a.id || "")}"><legend>Alert ${i + 1}</legend><div class="grid2">
    ${pick(`al-k-${i}`, "When", [["above", "goes above"], ["below", "drops below"], ["time", "at a time"]], a.kind)}
    <div class="al-t" ${a.kind === "time" ? "hidden" : ""}><label for="al-v-${i}">Temperature (°${units()})</label><input id="al-v-${i}" type="number" step="any" inputmode="decimal" value="${inU(a.temp)}"></div>
    <div class="al-c" ${a.kind === "time" ? "" : "hidden"}><label for="al-c-${i}">Minutes from now</label><input id="al-c-${i}" type="number" min="1" inputmode="numeric" value="${a.at ? Math.max(1, Math.round((a.at - (S.state.now || Date.now() / 1000)) / 60)) : 30}"></div>
    <div class="al-p" ${a.kind === "time" ? "hidden" : ""}>${pick(`al-p-${i}`, "Probe", probes.filter((p) => p.role !== "unused").map((p) => [p.probe, p.name || p.probe.toUpperCase()]), a.probe)}</div>
    <div><label for="al-n-${i}">Name (optional)</label><input id="al-n-${i}" value="${esc(a.name || "")}" maxlength="40"></div></div>
    <div class="row"><label class="inline grow"><input type="checkbox" id="al-u-${i}" ${a.severity === "urgent" ? "checked" : ""}> Loud</label><button type="button" class="btn" data-del="${i}">Remove</button></div></fieldset>`;
}
function openAlertSheet() {
  let list = S.state.alerts.map((a) => ({ ...a })); if (!list.length) list = [{ kind: "above", probe: (S.state.probes.find((p) => p.role === "meat") || S.state.probes.find((p) => p.role !== "unused") || {}).probe, temp: null }];
  openSheet("My alerts", `<p class="small muted">Yours, whatever the cook. Each one tells you once, and again if it happens again.</p><div id="al-list"></div><button type="button" class="btn block" id="al-add">Add another</button>`, "Save alerts", async () => {
    read(); const out = [];
    for (const a of list) { if (a.kind !== "time" && a.temp == null) continue; out.push(a); }
    await act("set_alerts", { alerts: out }); toast(out.length ? `${out.length} alert${out.length > 1 ? "s" : ""} set` : "No alerts");
  });
  const read = () => { list = $$("#al-list .al").map((f) => { const i = f.dataset.i, kind = $(`#al-k-${i}`).value, old = list[+i]; const mins = +$(`#al-c-${i}`).value;
    return { id: f.dataset.id || undefined, kind, name: $(`#al-n-${i}`).value.trim(), severity: $(`#al-u-${i}`).checked ? "urgent" : "warn", probe: $(`#al-p-${i}`).value, temp: toC($(`#al-v-${i}`).value),
      at: kind === "time" ? (old.at && Math.round((old.at - S.state.now) / 60) === mins ? old.at : S.state.now + mins * 60) : undefined }; }); };
  const draw = () => { $("#al-list").innerHTML = list.map((a, i) => alertRow(a, i, S.state.probes)).join("");
    $$("#al-list [data-del]").forEach((b) => b.onclick = () => { read(); list.splice(+b.dataset.del, 1); draw(); });
    $$("#al-list .al").forEach((f) => { $(`#al-k-${f.dataset.i}`).onchange = () => { read(); draw(); }; }); };
  $("#al-add").onclick = () => { read(); list.push({ kind: "above", probe: (S.state.probes.find((p) => p.role !== "unused") || {}).probe, temp: null }); draw(); };
  draw();
}

// ------------------------------------------------------------------ stages (one editor, used live and in "My cooks")
const TYPES = [["cook", "Steady cook"], ["hot", "High heat"], ["sear", "Sear (vents wide open)"], ["check", "Check if it's done"]];
function stageEditor(box, stages) {
  let list = stages.map((g) => JSON.parse(JSON.stringify(g)));
  const read = () => { list = $$(".stage", box).map((f) => { const i = f.dataset.i, g = { ...list[+i] }, v = (k) => { const e = $(`#sg-${k}-${i}`, box); return e ? e.value : ""; };
    g.name = v("name").trim() || `Stage ${+i + 1}`; g.type = v("type"); const pit = toC(v("pit")); if (pit != null) g.pit = Math.round(pit); else delete g.pit;
    const u = {}, m = toC(v("meat")), mi = parseFloat(v("min")); if (m != null) u.meat = Math.round(m * 10) / 10; if (mi > 0) u.minutes = mi; if ((g.until || {}).pit) u.pit = g.until.pit; if (Object.keys(u).length) g.until = u; else delete g.until;
    g.auto = $(`#sg-auto-${i}`, box).checked; const d = v("do").trim(); if (d) g.do = d; else delete g.do; return g; }); return list; };
  const draw = () => {
    box.innerHTML = list.map((g, i) => `<fieldset class="stage" data-i="${i}"><legend>Stage ${i + 1}</legend>
      <label for="sg-name-${i}">Name</label><input id="sg-name-${i}" value="${esc(g.name)}" maxlength="40">
      <div class="grid2">${pick(`sg-type-${i}`, "Kind", TYPES, g.type || "cook")}${field(`sg-pit-${i}`, `Pit (°${units()})`, g.pit ? inU(g.pit) : "", 'placeholder="same as cook"')}
      ${g.type === "check" ? "" : field(`sg-meat-${i}`, `Until meat is (°${units()})`, (g.until || {}).meat ? inU(g.until.meat) : "") + field(`sg-min-${i}`, "or minutes", (g.until || {}).minutes ?? "")}</div>
      <label for="sg-do-${i}">What to do</label><textarea id="sg-do-${i}" rows="2">${esc(g.do || "")}</textarea>
      <label class="inline"><input type="checkbox" id="sg-auto-${i}" ${g.auto === false ? "" : "checked"}> Move on by itself (otherwise I ask)</label>
      <div class="row"><button type="button" class="btn" data-mv="${i},-1" aria-label="Move stage ${i + 1} up" ${i ? "" : "disabled"}>${icon("up")}</button><button type="button" class="btn" data-mv="${i},1" aria-label="Move stage ${i + 1} down" ${i < list.length - 1 ? "" : "disabled"}>${icon("down")}</button><button type="button" class="btn" data-rm="${i}" ${list.length > 1 ? "" : "disabled"}>Remove</button></div></fieldset>`).join("") + `<div class="row"><button type="button" class="btn grow" data-add="cook">Add a stage</button><button type="button" class="btn grow" data-add="crackle">Add crackling</button></div>`;
    $$("[data-mv]", box).forEach((b) => b.onclick = () => { read(); const [i, d] = b.dataset.mv.split(",").map(Number); [list[i], list[i + d]] = [list[i + d], list[i]]; draw(); });
    $$("[data-rm]", box).forEach((b) => b.onclick = () => { read(); list.splice(+b.dataset.rm, 1); draw(); });
    $$("[id^=sg-type-]", box).forEach((b) => b.onchange = () => { read(); draw(); });
    $$("[data-add]", box).forEach((b) => b.onclick = () => { read(); const chk = list.findIndex((g) => g.type === "check"); const at = chk < 0 ? list.length : chk;
      const add = b.dataset.add === "crackle" ? [{ name: "Heat up for the crackling", type: "hot", pit: 240, until: { pit: 228 }, auto: false, off: true, do: "Take the meat off and tent it. Open the vents when I say. Put it back once the pit is hot." }, { name: "Crackling", type: "hot", pit: 240, until: { minutes: 20 }, do: "Dry rind facing up, high under the dome. Lid shut; look after 10-15 minutes and turn it if one side is ahead." }] : [{ name: "New stage", type: "cook" }];
      list.splice(at, 0, ...add); draw(); });
  };
  draw(); return { read };
}
async function openStageSheet() {
  const c = await api(`api/cooks/${S.state.cook.id}`), prof = c.cook.profile, ed = { e: null };
  const gen = prof.stages || S.state.stages.map((g) => ({ id: g.id, type: g.type, name: g.name, until: g.type === "cook" && prof.sear ? { meat: prof.sear.pull_for_sear } : g.type === "cook" ? { meat: (prof.milestones.probe_tender_from || (prof.milestones.done || [90])[0]) } : {} }));
  openSheet("Stages of this cook", `<p class="small muted">Only this cook changes. To keep it for next time, copy the cook under All cooks.</p><div id="stage-box"></div>
    <div class="grid2">${field("sh-r0", "Rest at least (min)", prof.rest_min[0])}${field("sh-r1", "up to (min)", prof.rest_min[1])}</div>`, "Save stages", async () => {
    const lo = +$("#sh-r0").value || 0; await act("edit_cook", { stages: ed.e.read(), rest_min: [lo, Math.max(lo, +$("#sh-r1").value || 0)] }); toast("Stages saved");
  });
  ed.e = stageEditor($("#stage-box"), gen);
}

// ------------------------------------------------------------------ charcoal
function fuelInputs(prefix, kind, a = {}) {
  const g = beadG(), beads = a.beads_kg ? Math.round(a.beads_kg * 1000 / g) : "";
  return `<div class="${prefix}-beads" ${kind === "lump" ? "hidden" : ""}><div class="grid2">${field(`${prefix}-n`, "Heat beads (count)", beads, 'min="0"')}${field(`${prefix}-bkg`, "or weight (kg)", a.beads_kg ? a.beads_kg.toFixed(2) : "", 'min="0"')}</div></div>
    <div class="${prefix}-lump" ${kind === "beads" ? "hidden" : ""}>${field(`${prefix}-lkg`, "Lump charcoal (kg)", a.lump_kg ? a.lump_kg.toFixed(1) : "", 'min="0"')}</div>`;
}
const SIZES = [["small", "Small bits"], ["mixed", "Mixed"], ["chunky", "Big chunks"]];
const sizeSeg = (id, val, kind) => `<div class="${id}-size" ${kind === "beads" ? "hidden" : ""}><p class="seg-l">Lump size</p><div class="segs" role="radiogroup" aria-label="Lump size">${SIZES.map(([k, l]) => `<label class="segl"><input type="radio" name="${id}-sz" value="${k}" ${k === val ? "checked" : ""}><span>${l}</span></label>`).join("")}</div></div>`;
const readSize = (id) => ($(`input[name=${id}-sz]:checked`) || {}).value;
function wireFuel(prefix, onInput) {               // count and weight are the same thing: keep them in step
  const n = $(`#${prefix}-n`), b = $(`#${prefix}-bkg`), l = $(`#${prefix}-lkg`);
  n.oninput = () => { b.value = n.value === "" ? "" : (n.value * beadG() / 1000).toFixed(2); onInput && onInput(); };
  b.oninput = () => { n.value = b.value === "" ? "" : Math.round(b.value * 1000 / beadG()); onInput && onInput(); }; l.oninput = () => onInput && onInput();
}
function showFuelKind(prefix, kind) { $(`.${prefix}-beads`).hidden = kind === "lump"; $(`.${prefix}-lump`).hidden = kind === "beads"; const z = $(`.${prefix}-size`); if (z) z.hidden = kind === "beads"; }
const readFuel = (prefix, kind) => ({ kind, beads_kg: kind === "lump" ? 0 : +$(`#${prefix}-bkg`).value || 0, lump_kg: kind === "beads" ? 0 : +$(`#${prefix}-lkg`).value || 0 });
const kindSeg = (id, val) => `<div class="segs" role="radiogroup" aria-label="Kind of charcoal">${Object.entries(FUEL_NAMES).map(([k, l]) => `<label class="segl"><input type="radio" name="${id}" value="${k}" ${k === val ? "checked" : ""}><span>${l}</span></label>`).join("")}</div>`;

function renderFuel(st) {
  const el = $("#fuel"); if (!el) return; const f = st.fuel;
  const html = `<div class="row"><h2 class="grow">Charcoal</h2><span class="est">estimate</span></div>
    <p class="fire ${f.fire.low ? "bad" : f.fire.stage === "fresh" ? "warm" : ""}" id="fire-stage">${esc(f.fire.words)}</p>
    <dl class="kv"><dt>Left now</dt><dd>${esc(f.left_text)}${f.sure ? "" : ` <span class="small muted">(my guess)</span>`}</dd>${f.hours_left != null ? `<dt>Lasts</dt><dd>~${fmtH(f.hours_left)} at this heat${f.hours_needed ? `, ${fmtH(f.hours_needed)} of cook to go` : ""}</dd>` : ""}
    <dt>Used</dt><dd>~${f.burned_kg.toFixed(1)} of ${(f.loaded_kg + f.added_kg).toFixed(1)} kg${f.kind !== "lump" ? " (as lump)" : ""}</dd></dl>
    ${f.add_text ? `<p class="small"><b>To finish the cook:</b> add ${esc(f.add_text)}.</p>` : ""}
    <p class="seg-l" id="looks-l">Looks different? Tap what's left of what went in:</p><div class="row looks" role="group" aria-labelledby="looks-l">${[["0.05", "Almost out"], ["0.25", "¼"], ["0.5", "½"], ["0.75", "¾"]].map(([v, l]) => `<button type="button" class="btn" data-left="${v}">${l}</button>`).join("")}</div>
    <div class="row" style="margin-top:8px"><button type="button" class="btn grow" id="fuel-add">I added charcoal</button><button type="button" class="btn grow" id="fuel-relight">I relit it</button></div>
    <button type="button" class="btn quiet" id="fuel-exact">Set amount and piece size</button>`;
  if (S.fuelSig === html) return; S.fuelSig = html; el.innerHTML = html; $("#fuel-add").onclick = () => openFuelSheet();
  $$("[data-left]", el).forEach((b) => b.onclick = async () => { await act("fuel_left", { fraction: +b.dataset.left }); toast("Got it. Advice now uses that."); });
  $("#fuel-relight").onclick = async () => { await act("relight"); toast("OK. I'll ignore the pit number for a few minutes: flame can fool the probe.", 4500); };
  $("#fuel-exact").onclick = openLeftSheet;
}
function openLeftSheet() {
  const f = S.state.fuel, kind = f.kind || "beads";
  openSheet("What's left", `${kindSeg("fl-k", kind)}${fuelInputs("fl", kind, f.left_amount)}${sizeSeg("fl", f.size, kind)}<p class="small muted">By eye is fine. Small bits burn first, so what's left late in a cook is usually the big chunks: they fade rather than flare.</p>`, "Set it", async () => {
    const k = $("input[name=fl-k]:checked").value; await act("fuel_left", { amount: null, ...readFuel("fl", k), size: k === "beads" ? undefined : readSize("fl") }); toast("Got it. Advice now uses that.");
  });
  wireFuel("fl"); $$("input[name=fl-k]").forEach((r) => r.onchange = () => showFuelKind("fl", r.value));
}
function openFuelSheet() {
  const kind = S.state.fuel.kind || "beads";
  openSheet("Charcoal added", `${kindSeg("fa-k", kind)}${fuelInputs("fa", kind)}${sizeSeg("fa", S.state.fuel.size, kind)}<p class="small muted">A guess is fine. Two handfuls of beads is about 20.</p>`, "Log it", async () => {
    const k = $("input[name=fa-k]:checked").value, a = readFuel("fa", k); if (!(a.beads_kg + a.lump_kg > 0)) throw new Error("Enter how much you added"); await act("add_fuel", { ...a, size: k === "beads" ? undefined : readSize("fa") }); toast("Charcoal logged");
  });
  wireFuel("fa"); $$("input[name=fa-k]").forEach((r) => r.onchange = () => showFuelKind("fa", r.value));
}
function renderLeftover(c, s) {
  const el = $("#leftover"), had = s.fuel.leftover, kind = (s.fuel.detail || {}).kind || "lump";
  el.innerHTML = `<h2>Charcoal left over</h2>${had ? `<p>You recorded ${esc(amountTxt(had.amount))} left${had.estimate ? " (by eye)" : ""}. Used about <b>${had.used_kg} kg</b>; I expected ${had.model_kg} kg${kind === "lump" ? "" : " (as lump)"}.</p>` : `<p class="small muted">Once the fire is out and cold, tip the ash out and weigh or count what's left. It teaches me how much your Komodo really burns, and I take it off the next suggestion.</p>`}
    <div class="row">${[["0", "None"], ["0.25", "¼"], ["0.5", "½"], ["0.75", "¾"]].map(([v, l]) => `<button type="button" class="btn grow" data-fr="${v}">${l}</button>`).join("")}</div><p class="small muted">By eye, of what went in. Or measure it:</p>
    <form id="lo-form">${kindSeg("lo-k", kind)}${fuelInputs("lo", kind)}<button class="btn primary block" style="margin-top:10px">Save what's left</button></form>`;
  const save = async (d) => { try { s.fuel.leftover = await api(`api/cooks/${c.id}/leftover`, { method: "POST", json: d }); toast("Saved. I'll use it for the next cook."); renderLeftover(c, s); } catch (e) { toast(e.message, 5000); } };
  $$("[data-fr]", el).forEach((b) => b.onclick = () => save({ fraction: +b.dataset.fr })); wireFuel("lo"); $$("input[name=lo-k]").forEach((r) => r.onchange = () => showFuelKind("lo", r.value));
  $("#lo-form").onsubmit = (e) => { e.preventDefault(); save(readFuel("lo", $("input[name=lo-k]:checked").value)); };
}
async function renderFuelSettings(el) {
  S.beadWeighed = false; const f = S.settings.fuel;
  el.innerHTML = `<h2>Charcoal</h2><div class="grid2">${pick("fu-kind", "I usually use", Object.entries(FUEL_NAMES), f.kind)}${field("fu-g", "One heat bead weighs (g)", f.bead_g)}</div>
    <details><summary>Weigh your beads (one minute)</summary><p>Kitchen scales: put 10 beads on, type the total. One bead on its own is too light to weigh well.</p><div class="grid2">${field("fu-10n", "How many beads", 10)}${field("fu-10g", "Total weight (g)", "")}</div><p id="fu-out" class="small muted"></p></details>
    <p class="small muted" id="fu-info"></p>`;
  const calc = () => { const n = +$("#fu-10n").value, g = +$("#fu-10g").value; if (n > 0 && g > 0) { const one = Math.round(g / n * 10) / 10; if (one < 5 || one > 200) { $("#fu-out").textContent = "That doesn't look right: check the number."; return; } $("#fu-g").value = one; S.beadWeighed = true; $("#fu-out").textContent = `${one} g each, about ${Math.round(1000 / one)} per kg. Press Save settings to keep it.`; } };
  $("#fu-10n").oninput = $("#fu-10g").oninput = calc;
  try { const i = await api("api/fuel"); const o = $("#fu-info"); if (o) o.textContent = (i.bead_weighed ? "" : "25 g is a guess for a typical bead. ") + (i.factor_cooks ? `From ${i.factor_cooks} cook${i.factor_cooks > 1 ? "s" : ""} you measured, your Komodo burns ${Math.round(i.factor * 100)}% of my basic estimate.` : "Record what's left after a cook and the suggestions tune themselves to your Komodo.") + (i.stock ? ` In the firebox now: ${i.stock_text}${i.stock.measured ? "" : " (estimate)"}.` : ""); } catch { /* optional */ }
}

// ------------------------------------------------------------------ new cook
async function viewNew(arg) {
  const m = $("#main");
  if (S.state && S.state.active) { m.innerHTML = `<div class="card"><p>A cook is already running.</p><a class="btn primary" href="#/">Go to it</a></div>`; return; }
  [S.profiles, S.settings] = await Promise.all([api("api/profiles"), api("api/settings")]);
  const def = S.profiles.find((p) => p.id === (arg || store.get("lastCook", "pork_crackling_finish"))) || S.profiles[0];
  const tom = new Date(); tom.setHours(18, 0, 0, 0); if (tom - Date.now() < 6 * 3600e3) tom.setDate(tom.getDate() + 1);
  const src0 = (S.settings.ha.mapping || []).some((x) => x.entity_id) ? "ha" : (S.settings.mqtt.mapping || []).some((x) => x.topic) ? "mqtt" : "sim";
  const groups = [...new Set(S.profiles.map((p) => p.group || "Your own"))]; let fuelTouched = false, plan = null; const kind0 = S.settings.fuel.kind;
  m.innerHTML = `<h1>New cook</h1><form id="new-form">
    <div class="card"><label for="nf-profile">What are you cooking?</label>
      <select id="nf-profile" name="profile">${groups.map((g) => `<optgroup label="${esc(g)}">${S.profiles.filter((p) => (p.group || "Your own") === g).map((p) => `<option value="${esc(p.id)}" ${p.id === def.id ? "selected" : ""}>${esc(p.name)}</option>`).join("")}</optgroup>`).join("")}</select>
      <p id="nf-profile-info"></p><div id="nf-lessons"></div><ol id="nf-stages" class="stagelist"></ol>
      <div class="nf-cook"><div class="grid2"><div><label for="nf-pieces">How many pieces?</label><input id="nf-pieces" type="number" step="1" min="1" max="12" value="1" inputmode="numeric"></div>
      <div><label for="nf-weight">Weight of each (kg)</label><input id="nf-weight" type="number" step="0.1" min="0.2" max="20" inputmode="decimal"></div>
      ${field("nf-pit", `Pit target (°${units()})`, "")}<div class="nf-meat">${field("nf-done", `Meat target (°${units()})`, "")}</div></div>
      <label class="inline nf-meat"><input type="checkbox" id="nf-proc"> Rolled, stuffed, minced or moisture-infused</label>
      <div id="nf-safety"></div>
      <label for="nf-eat">Eat by</label><input id="nf-eat" type="datetime-local" value="${localDT(tom)}"></div></div>
    <div class="card nf-cook"><h2>Where are you up to?</h2><div class="segs" role="radiogroup" aria-label="Where are you up to?">${[["prep", "Not lit yet"], ["lit", "Fire is lit"], ["meat", "Meat is on"]].map(([v, l], i) => `<label class="segl"><input type="radio" name="at" value="${v}" ${i ? "" : "checked"}><span>${l}</span></label>`).join("")}</div>
      <div id="nf-mid" hidden><div class="grid2">${field("nf-lit", "Lit how long ago (hours)", 0.5, 'min="0"')}<div id="nf-onw" hidden>${field("nf-on", "Meat on how long ago (hours)", 1, 'min="0"')}</div></div>
      <div id="nf-stw" hidden>${pick("nf-stage", "Stage it's in now", [["", "First stage"]], "")}</div>
      <div class="grid2">${field("nf-b", "Bottom vent now (mm, 10 = 1 cm)", 100, 'min="0" max="100"')}${field("nf-t", "Top vent now (% open)", 100, 'min="0" max="100"')}</div></div></div>
    <div class="card nf-cook"><h2>Charcoal <span class="est">estimate</span></h2>${kindSeg("nf-kind", kind0)}${fuelInputs("nf", kind0)}${sizeSeg("nf", "mixed", kind0)}<p id="nf-fuel-info" class="small"></p>
      <details><summary>How do I measure it?</summary><p>Weigh the bag before and after you fill, or count beads as they go in. Weigh 10 of your beads once (Settings, Charcoal) and I turn counts into weight. A guess is fine too: it only affects the fuel estimate.</p><a class="btn" href="#/settings">Weigh my beads</a></details></div>
    <div class="card"><fieldset class="plain"><legend>Temperatures from</legend><div class="segs two">${[["ha", "Home Assistant"], ["mqtt", "MQTT"], ["manual", "Type them in"], ["sim", "Simulator (practice)"]].map(([v, l]) => `<label class="segl"><input type="radio" name="src" value="${v}" ${src0 === v ? "checked" : ""}><span>${l}</span></label>`).join("")}</div></fieldset>
      <div id="nf-sim" ${src0 === "sim" ? "" : "hidden"}><label for="nf-speed">Simulator speed</label><select id="nf-speed"><option value="1">×1 real time</option><option value="10">×10</option><option value="30">×30</option><option value="60" selected>×60 (12 h in 12 min)</option></select></div>
      <details><summary>Probes</summary><p class="small muted">Pit probe clipped at grate level, away from the meat. You can change these any time during the cook.</p>${probeRows("nf", S.settings.probes)}</details>
      <label class="inline nf-cook"><input type="checkbox" id="nf-coach" checked> Give me vent advice</label></div>
    <div class="card nf-cook" id="nf-plan"><h2>Plan <span class="est">estimate</span></h2><p class="muted">…</p></div>
    <button class="btn big primary block" type="submit" id="nf-start">Start cook</button></form>`;
  const prof = () => S.profiles.find((p) => p.id === $("#nf-profile").value), srcVal = () => ($("input[name=src]:checked") || {}).value, kind = () => $("input[name=nf-kind]:checked").value, at = () => $("input[name=at]:checked").value;
  const firstPit = (p) => (p.stages && p.stages[0].pit) || p.pit.target;
  const fill = () => {
    const p = prof(), done = (p.milestones || {}).done; fuelTouched = false;
    $("#nf-weight").value = p.default_weight_kg || 4; $("#nf-pit").value = inU(firstPit(p)); $("#nf-done").value = done ? inU(done[0]) : ""; $("#nf-proc").checked = false;
    $$(".nf-cook").forEach((e) => { e.hidden = !!p.monitor; }); $$(".nf-meat").forEach((e) => { e.hidden = !done; });
    $("#nf-profile-info").innerHTML = `${esc(p.summary || "")}${p.monitor ? "" : ` <span class="muted">Pit ${fmtT(firstPit(p))}.</span>`}${p.notes ? `<details><summary>Where the numbers come from</summary><p class="small muted">${esc(p.notes)}</p></details>` : ""}`;
    $("#nf-stage").innerHTML = (p.stages || [{ id: "", name: "Cook" }]).map((g) => `<option value="${esc(g.id)}">${esc(g.name)}</option>`).join("");
  };
  const body = () => { const p = prof(), pit = toC($("#nf-pit").value), done = toC($("#nf-done").value), d0 = ((p.milestones || {}).done || [])[0]; return { profile_id: p.id, weight_kg: +$("#nf-weight").value, pieces: +$("#nf-pieces").value || 1, eat_by: fromLocal($("#nf-eat").value),
    target_c: pit != null && Math.abs(pit - firstPit(p)) > 0.6 ? pit : undefined, meat_c: done != null && d0 != null && Math.abs(done - d0) > 0.6 ? done : undefined, processed: $("#nf-proc").checked || undefined,
    lit_at: at() === "prep" ? undefined : Date.now() / 1000 - Math.max(+$("#nf-lit").value || 0, at() === "meat" ? +$("#nf-on").value || 0 : 0) * 3600, meat_on_at: at() === "meat" ? Date.now() / 1000 - (+$("#nf-on").value || 0) * 3600 : undefined }; };
  const updatePlan = debounce(async () => {
    if (!$("#nf-plan") || prof().monitor) { const o = $("#nf-stages"); if (o) { o.innerHTML = ""; $("#nf-lessons").innerHTML = ""; } return; }
    try {
      plan = await api("api/plan", { method: "POST", json: { ...body(), fuel_kind: kind(), include_sim: srcVal() === "sim" } }); if (!$("#nf-plan")) return; const f = plan.fuel, a = at() === "prep" ? f.total : null;
      if (!fuelTouched && a) { $("#nf-n").value = a.beads_kg ? f.total_beads : ""; $("#nf-bkg").value = a.beads_kg ? a.beads_kg.toFixed(2) : ""; $("#nf-lkg").value = a.lump_kg ? a.lump_kg.toFixed(1) : ""; }
      $("#nf-fuel-info").textContent = at() !== "prep" ? "How much is in there now, roughly? I count down from that." : `Suggested: ${f.total_text} in the firebox.` + (f.leftover_text ? ` You have ${f.leftover_text} left from last time${f.leftover.measured ? "" : " (my estimate)"}, so add ${f.new_text}.` : "") + (f.factor_cooks ? ` Tuned from ${f.factor_cooks} of your cooks.` : "") + " Too much is fine: shut the vents afterwards and reuse the rest.";
      $("#nf-stages").innerHTML = plan.stages.filter((g) => g.type !== "check").map((g) => `<li><b>${esc(g.name)}</b> at ${fmtT(g.pit)}${g.until ? `, until ${esc(g.until)}` : ""}</li>`).join("");
      $("#nf-lessons").innerHTML = (plan.lessons || []).map((l) => `<div class="ready" style="display:block;margin-bottom:14px"><b>From last time: ${esc(l.name)}</b><p class="small" style="white-space:pre-line;margin:6px 0 0">${esc(l.text)}</p><a class="btn small" style="margin-top:8px" href="#/review/${l.id}">Open that cook</a></div>`).join("");
      $("#nf-safety").innerHTML = (plan.safety_warning ? `<p class="warn-text small">${esc(plan.safety_warning)}</p>` : "") + (plan.safety ? `<details><summary>Food safety: ${fmtT(plan.safety.min_c)}${plan.safety.rest_min ? ` + ${plan.safety.rest_min} min rest` : ""}</summary>${safetyHtml(plan.safety)}</details>` : "");
      $("#nf-plan").innerHTML = `<h2>Plan <span class="est">estimate</span></h2><dl class="kv"><dt>${at() === "prep" ? "Light the fire" : "Fire lit"}</dt><dd id="plan-light">${fmtDT(plan.light_at)}</dd><dt>Meat on</dt><dd>${fmtDT(plan.meat_on_at)}</dd>
        ${plan.wrap_at ? `<dt>Wrap around</dt><dd>${fmtDT(plan.wrap_at)}</dd>` : ""}<dt>Done</dt><dd>${fmtTime(plan.done_lo)}–${fmtTime(plan.done_hi)}</dd><dt>Rest</dt><dd>until ${fmtTime(plan.rest_to)}</dd><dt>Cook time</dt><dd>${plan.cook_hours[0].toFixed(1)}–${plan.cook_hours[2].toFixed(1)} h</dd><dt>Start vents</dt><dd>${plan.start_vents.bottom_mm} mm / ${plan.start_vents.top_pct}%</dd></dl>
        <p class="small muted">${esc(plan.start_vents.reason)} Planned on the slow end: early is easy to hold, late isn't.</p>${(plan.notes || []).length ? `<ul class="small">${plan.notes.map((n) => `<li>${esc(n)}</li>`).join("")}</ul>` : ""}`;
    } catch (e) { const el = $("#nf-plan"); if (el) el.innerHTML = `<p>${esc(e.message)}</p>`; }
  }, 250);
  $("#nf-profile").onchange = () => { fill(); updatePlan(); };
  ["#nf-weight", "#nf-eat", "#nf-pieces", "#nf-pit", "#nf-done", "#nf-lit", "#nf-on"].forEach((s) => { $(s).oninput = updatePlan; });
  $("#nf-proc").onchange = () => { const d = ((prof().milestones || {}).done || [])[0]; if ($("#nf-proc").checked && d < 75) $("#nf-done").value = inU(75); else if (!$("#nf-proc").checked) $("#nf-done").value = inU(d); updatePlan(); };
  wireFuel("nf", () => { fuelTouched = true; }); $$("input[name=nf-kind]").forEach((r) => r.onchange = () => { showFuelKind("nf", kind()); fuelTouched = false; updatePlan(); });
  $$("input[name=src]").forEach((r) => r.onchange = () => { $("#nf-sim").hidden = srcVal() !== "sim"; updatePlan(); });
  $$("input[name=at]").forEach((r) => r.onchange = () => { $("#nf-mid").hidden = at() === "prep"; $("#nf-onw").hidden = $("#nf-stw").hidden = at() !== "meat"; updatePlan(); });
  fill(); updatePlan();
  $("#new-form").onsubmit = async (e) => {
    e.preventDefault(); const btn = $("#nf-start"); btn.disabled = true; const p = prof(), f = readFuel("nf", kind());
    const req = { ...body(), source: srcVal(), probes: readProbes("nf"), sim: { speed: +$("#nf-speed").value }, coaching: $("#nf-coach").checked };
    if (!p.monitor && f.beads_kg + f.lump_kg > 0) req.fuel = { ...f, size: f.kind === "beads" ? undefined : readSize("nf"), sure: fuelTouched };
    if (!p.monitor && at() !== "prep") req.start = { at: at(), lit_ago_h: +$("#nf-lit").value || 0, meat_ago_h: at() === "meat" ? +$("#nf-on").value || 0 : 0, bottom_mm: +$("#nf-b").value, top_pct: +$("#nf-t").value, stage: $("#nf-stage").value };
    try { await api("api/cooks", { method: "POST", json: req }); store.set("lastCook", p.id); S.state = await api("api/state"); location.hash = "#/"; } catch (err) { toast(err.message, 5000); btn.disabled = false; }
  };
}

// ------------------------------------------------------------------ all cooks: create, copy, edit
async function viewCooks() {
  const ps = S.profiles = await api("api/profiles"), groups = [...new Set(ps.map((p) => p.group || "Your own"))];
  $("#main").innerHTML = `<h1>All cooks</h1><a class="btn big primary block" href="#/edit/new" id="ck-new" style="margin-bottom:12px">Make my own cook</a>${groups.map((g) => `<div class="card"><h2>${esc(g)}</h2><ul class="cooklist">${ps.filter((p) => (p.group || "Your own") === g).map((p) => `<li><div class="grow"><b>${esc(p.name)}</b>${p.customised ? ' <span class="badge info">edited</span>' : p.custom ? ' <span class="badge info">yours</span>' : ""}<br><span class="small muted">${esc(p.summary || "")}</span></div>
    <div class="row"><a class="btn" href="#/new/${encodeURIComponent(p.id)}">Cook</a>${p.monitor ? "" : `<a class="btn" href="#/edit/${encodeURIComponent(p.id)}">Edit</a><a class="btn" href="#/edit/copy:${encodeURIComponent(p.id)}">Copy</a>`}</div></li>`).join("")}</ul></div>`).join("")}`;
}
async function viewEditCook(arg) {
  const a = decodeURIComponent(arg || "new"), copy = a.startsWith("copy:"), isNew = a === "new", src = isNew ? "custom" : copy ? a.slice(5) : a;
  const p = await api(`api/profiles/${encodeURIComponent(src)}`), ms = p.milestones || {}, done = ms.done || [63, 68], h = (i) => +((p.base_hours || 0) + p.hours_per_kg[i] * p.default_weight_kg).toFixed(1);
  const kinds = [["brisket", "Brisket"], ["pork", "Pork shoulder"], ["belly", "Pork belly"], ["ribs", "Ribs"], ["roast", "Roast (beef, lamb, pork leg or loin)"], ["ham", "Ham"], ["lamb", "Lamb shoulder"], ["chicken", "Poultry"], ["steak", "Steaks, chops, small cuts"], ["fish", "Fish"], ["none", "No meat"]];
  const safe = [["", "Work it out from the kind"], ["whole_cut", "Whole cut: 63 °C + 3 min rest"], ["processed", "Rolled, stuffed, minced: 75 °C"], ["poultry", "Poultry: 75 °C"], ["steak", "Steak or roast, my preference"], ["fish", "Fish: 63 °C"], ["ham_raw", "Raw ham: 71 °C"], ["ham_cooked", "Cooked ham, reheat: 60 °C"], ["none", "Not relevant"]];
  const stages = p.stages || [{ id: "cook", type: "cook", name: "Cook", until: { meat: ms.probe_tender_from || done[0] } }, { id: "check", type: "check", name: ms.probe_tender_from ? "Probe-tender check" : "Done check", do: ms.tender_test || ms.doneness_note || "" }];
  $("#main").innerHTML = `<h1>${isNew ? "My own cook" : copy ? "Copy a cook" : "Edit cook"}</h1><form id="ed-form"><div class="card"><label for="ed-name">Name</label><input id="ed-name" maxlength="60" required value="${esc(isNew ? "" : copy ? `${p.name} (mine)` : p.name)}">
    <label for="ed-sum">One line about it</label><input id="ed-sum" maxlength="120" value="${esc(isNew ? "" : p.summary || "")}">
    <div class="grid2">${pick("ed-kind", "Kind of meat", kinds, p.meat_kind || "pork")}${field("ed-w", "Usual weight (kg)", p.default_weight_kg)}${field("ed-pit", `Pit target (°${units()})`, inU(p.pit.target))}${field("ed-tol", "Fine if within ± (°C)", p.pit.tolerance)}
    ${field("ed-d0", `Meat done from (°${units()})`, inU(done[0]))}${field("ed-d1", `to (°${units()})`, inU(done[1]))}${field("ed-r0", "Rest at least (min)", p.rest_min[0])}${field("ed-r1", "up to (min)", p.rest_min[1])}
    ${field("ed-h0", "Cook time, quick (h)", h(0))}${field("ed-h2", "slow (h)", h(2))}</div>${pick("ed-safe", "Food safety", safe, p.safety || "")}
    <label class="inline"><input type="checkbox" id="ed-stall" ${ms.stall ? "checked" : ""}> Tough cut that stalls (brisket, shoulder)</label></div>
    <div class="card"><h2>Stages</h2><p class="small muted">What happens between "meat on" and "rest". Prep, lighting and resting are added for you.</p><div id="ed-stages"></div></div>
    <button class="btn big primary block" id="ed-save">Save cook</button>${!isNew && !copy && (p.customised || p.custom) ? `<button type="button" class="btn danger block" id="ed-del" style="margin-top:10px">${p.custom ? "Delete this cook" : "Undo my changes"}</button>` : ""}</form>`;
  const ed = stageEditor($("#ed-stages"), stages), n = (id) => +$(id).value;
  $("#ed-form").onsubmit = async (e) => {
    e.preventDefault(); const w = Math.max(0.1, n("#ed-w") || 1), t = Math.round(toC($("#ed-pit").value)), lo = Math.max(0.1, n("#ed-h0")), hi = Math.max(lo, n("#ed-h2")), kind = $("#ed-kind").value, tough = $("#ed-stall").checked;
    const d = { ...p, name: $("#ed-name").value.trim(), summary: $("#ed-sum").value.trim(), meat_kind: kind, default_weight_kg: w, stages: ed.read(), base_hours: 0, hours_per_kg: [lo / w, (lo + hi) / 2 / w, hi / w], rest_min: [n("#ed-r0"), Math.max(n("#ed-r0"), n("#ed-r1"))],
      pit: { target: t, min: Math.min(p.pit.min, t), max: Math.max(p.pit.max, t), tolerance: Math.max(2, n("#ed-tol") || 8) }, milestones: { ...ms, stall: tough ? (ms.stall || [65, 77]) : null, wrap: tough ? ms.wrap : null, done: kind === "none" ? null : [toC($("#ed-d0").value), Math.max(toC($("#ed-d0").value), toC($("#ed-d1").value))], pull_max: null } };
    delete d.sear; delete d.customised; delete d.custom; if ($("#ed-safe").value) d.safety = $("#ed-safe").value; else delete d.safety;
    if (isNew || copy) { delete d.id; if (isNew) d.notes = "Your own cook."; }
    try { const r = isNew || copy ? await api("api/profiles", { method: "POST", json: { ...d, base: src } }) : await api(`api/profiles/${encodeURIComponent(src)}`, { method: "PUT", json: d }); toast(`Saved ${r.name}`); location.hash = "#/cooks"; } catch (err) { toast(err.message, 6000); }
  };
  const del = $("#ed-del"); if (del) del.onclick = async () => { if (!confirm(p.custom ? "Delete this cook?" : "Go back to the built-in version?")) return; await api(`api/profiles/${encodeURIComponent(src)}`, { method: "DELETE" }); location.hash = "#/cooks"; };
}
