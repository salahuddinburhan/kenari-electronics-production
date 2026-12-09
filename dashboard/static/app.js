// Approval First dashboard. Renders /api/state; all message text is escaped (inbox content is untrusted).
const $ = (s) => document.querySelector(s);
const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
let S = null, view = "overview", showAllIssues = false, showAllOrders = false, rejecting = false, busy = false, errMsg = "";
let showCmp = false, showAllSugg = false, showAllWatch = false;
let selectedOrder = null, selectedStation = null, selectedMaterial = null;
let orderQuery = "", showTomorrow = false;
let cutoffAt = null, reportedRev = null, lastStatus = null, lastKey = "";
let stream = null, retryTimer = null, sessionVersion = 0, signingOut = false;

const TITLES = { overview: "Overview", production: "Production", machines: "Machines", materials: "Materials" };
const STATUS = {
  ready: ["Ready for review", "ready"], recalculating: ["Recalculating", "recalculating"], submitting: ["Submitting", "submitting"],
  submitted: ["Submitted", "ready"], rejected: ["Draft rejected", "warn"], failed: ["Validation failed", "failed"],
  idle: ["Waiting", ""], finished: ["Scenario finished", ""],
};

async function api(path, body) {
  const r = await fetch(path, body === undefined ? {} : { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
  const j = await r.json().catch(() => ({}));
  return { ok: r.ok, status: r.status, body: j };
}

async function load() {
  const session = sessionVersion;
  let r;
  try {
    r = await api("/api/state");
  } catch {
    if (session === sessionVersion && !signingOut) scheduleLoad();
    return;
  }
  if (session !== sessionVersion || signingOut) return;
  if (r.status === 401) { renderSignedOut(); return; }
  if (!r.ok) return;
  startStream();
  const key = JSON.stringify({ ...r.body, version: 0, now: 0 });
  if (key === lastKey) return;  // nothing changed: keep the page (and open panels) as they are
  lastKey = key;
  S = r.body;
  const c = S.clock;
  cutoffAt = c && c.mode === "auto" && c.seconds_left_in_day != null ? Date.now() + c.seconds_left_in_day * 1000 : null;
  render();
  if (S.status !== lastStatus) { $("#live").textContent = (STATUS[S.status] || [S.status])[0] + (S.status_text ? ". " + S.status_text : ""); lastStatus = S.status; }
  if (S.review && S.status === "ready" && reportedRev !== S.review.revision) {
    reportedRev = S.review.revision;
    requestAnimationFrame(() => api("/api/rendered", { revision: S.review.revision }));
  }
}

function scheduleLoad() {
  if (retryTimer !== null) return;
  retryTimer = setTimeout(() => { retryTimer = null; load(); }, 2000);
}

function startStream() {
  if (stream) return;
  const connection = new EventSource("/api/stream");
  stream = connection;
  connection.addEventListener("state", () => { if (stream === connection) load(); });
  connection.onerror = () => {
    if (stream !== connection) return;
    connection.close();
    stream = null;
    scheduleLoad();
  };
}

function renderSignedOut() {
  stream?.close();
  stream = null;
  clearTimeout(retryTimer);
  retryTimer = null;
  S = null;
  cutoffAt = reportedRev = lastStatus = null;
  lastKey = "";
  rejecting = busy = false;
  errMsg = "";
  render();
}

function cutoffText() {
  if (!cutoffAt) return "";
  const s = Math.max(0, Math.round((cutoffAt - Date.now()) / 1000));
  return `Run cutoff in ${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`;
}

function render() {
  if (!S) {
    $("#day").textContent = "";
    $("#page-title").textContent = TITLES[view];
    $("#user").innerHTML = '<button class="btn" id="signin-open" type="button">Sign in</button>';
    const main = $("#main");
    main.classList.remove("factory-main");
    main.innerHTML = '<section class="card"><h2>Sign in to view the dashboard</h2><p class="muted">Use your planner or viewer account.</p></section>';
    $("#live").textContent = "";
    return;
  }
  $("#day").textContent = S.day ? `Day ${S.day} of ${S.last_day}` : "Day –";
  $("#page-title").textContent = TITLES[view] || "Overview";
  document.querySelectorAll(".sidebar nav a").forEach((a) => a.dataset.view === view ? a.setAttribute("aria-current", "page") : a.removeAttribute("aria-current"));
  $("#user").innerHTML = S.user ? `${esc(S.user.name)} · ${esc(S.user.role)} <button class="btn" id="signout">Sign out</button>`
    : `<button class="btn" id="signin-open">Sign in</button>`;
  const m = $("#main");
  const focusId = document.activeElement && document.activeElement.id;
  const open = new Set([...m.querySelectorAll("details[open]")].map((d) => d.dataset.id));
  const detail = view !== "overview";
  m.classList.toggle("factory-main", Boolean(S.day) && (detail || Boolean(S.review) && S.status !== "finished"));
  m.innerHTML = S.day
    ? detail ? detailPage({ production, machines, materials }[view]()) : overview()
    : '<p class="muted pad">Waiting for simulator data…</p>';
  m.querySelectorAll("details").forEach((d) => { if (open.has(d.dataset.id)) d.open = true; });
  if (revealMaterialDetail && view === "materials") {
    const detail = $("#material-detail");
    if (detail) { detail.open = true; detail.scrollIntoView({ block: "nearest" }); }
    revealMaterialDetail = false;
  }
  if (focusId && document.getElementById(focusId)) document.getElementById(focusId).focus();
  if (view === "production") filterOrders();
}

// ---------------------------------------------------------------- overview
function overview() {
  const r = S.review;
  const banners = [];
  if (S.day_result && (!r || S.status === "finished")) banners.push(`<div class="banner info">${esc(S.day_result)}</div>`);
  if (S.submission && S.submission.current) {
    banners.push(`<div class="banner info">Submitted Day ${S.submission.day} plan (revision ${S.submission.revision}) by ${esc(S.submission.by)}.</div>`);
    for (const w of S.later_warnings || []) banners.push(`<div class="banner">${esc(w.text)}</div>`);
  }
  if (!r || S.status === "finished") return banners.join("") + watchShortcut() + queueView();
  const outdated = S.status === "recalculating";
  if (outdated) banners.push(`<div class="banner">New update received. Checking the revised plan.</div>`);
  if (S.status === "submitting") banners.push(`<div class="banner">Submitting the approved plan…</div>`);
  if (S.status === "rejected") banners.push(`<div class="banner info">This draft was not submitted.${r.rejected && r.rejected.reason ? " Reason: " + esc(r.rejected.reason) : ""} <button class="link" onclick="go('production')">Return to the queue</button></div>`);
  if (S.status === "failed") banners.push(`<div class="banner bad">${esc(S.status_text || "Plan could not be verified")}
    ${S.user?.role === "planner" ? '<button class="btn" id="retry">Retry validation</button>' : ""}</div>`);
  const critical = (S.materials || []).filter((m) => m.alert?.severity === "high");
  const up = S.machines.filter((m) => m.status === "Up").length;
  const impacted = (r.affected || []).length;
  const newOrders = (S.issues || []).filter((i) => i.kind === "order" && (
    i.order_change == null ? /^(New|Rush) order /.test(i.title) : ["new", "rush"].includes(i.order_change)
  )).length;
  const attention = [
    critical.length ? countLabel(critical.length, "critical shortage") : "",
    up < S.machines.length ? countLabel(S.machines.length - up, "station") + " with reduced availability" : "",
    impacted ? countLabel(impacted, "affected order") : "",
    newOrders ? countLabel(newOrders, "new order") : "",
  ].filter(Boolean);
  return `<div class="overview-content">
    <div class="attention ${attention.length ? "needs-attention" : ""}">
      <strong>${attention.length ? "Needs attention" : "No critical alerts"}</strong>
      ${attention.length ? `<span>${attention.join(" · ")}</span>` : ""}
    </div>
    ${banners.join("")}
    <section class="health-check" aria-labelledby="health-title">
      <h2 class="section-title" id="health-title">Operational Status Summary</h2>
      <div class="health-grid">
        <section class="card a-today" aria-labelledby="h-today">${today(r)}</section>
        <section class="card"><h3>Material shortages</h3>
          <p class="health-value ${critical.length ? "status-down" : ""}">${countLabel(critical.length, "critical shortage")}</p>
          <p class="meta">${critical.slice(0, 3).map(m => esc(m.material)).join(" · ") || "Check Materials for early warnings."}</p></section>
        <section class="card"><h3>Machine availability</h3>
          <p class="health-value">${up}/${S.machines.length} stations up</p>
          <div class="availability">${S.machines.map((m) => `<span class="availability-station ${stationTone(m)}" title="${esc(m.name)}: ${esc(m.status)}"><b>${esc(m.station)}</b><span>${esc(m.status)}</span></span>`).join("")}</div></section>
        <section class="card"><h3>New orders &amp; impact</h3>
          <p class="health-value">${countLabel(newOrders, "new order")} · ${impacted} affected</p>
          <p class="meta">${countLabel((r.affected || []).filter((o) => o.status === "Blocked").length, "blocked order")} · ${countLabel(S.production.length, "open order")}</p></section>
      </div>
    </section>
    <div class="ov">
      <section class="card a-happened" aria-labelledby="h-happened">${whatChanged()}${affected(r)}</section>
      <section class="card a-queue" aria-label="Production queue and station capacity">${overviewQueue()}${stationCapacity()}</section>
      <div class="a-materials stack">
        <section class="card" aria-labelledby="h-shortages">${overviewMaterials()}</section>
        <section class="card a-suggests ${outdated ? "outdated" : ""}" aria-labelledby="h-sugg">${suggests(r, outdated)}</section>
      </div>
      ${showCmp ? `<section class="card a-cmp ${outdated ? "outdated" : ""}" id="cmp" aria-labelledby="pc">${planChanges(r, outdated)}</section>` : ""}
    </div>
  </div>
  <section class="a-commit" aria-labelledby="h-commit">${commit(r)}</section>`;
}

const countLabel = (n, noun) => `${fmt(n)} ${noun}${n === 1 ? "" : "s"}`;
const stationTone = (m) => m.status === "Up" ? "up" : m.status === "Down" ? "down" : "warn";

function today(r) {
  const [label, cls] = STATUS[S.status] || [S.status, ""];
  const t = r.timing || {};
  return `<h3 id="h-today">Plan status</h3>
    <p class="health-value"><span class="pill ${cls}">${esc(label)}</span></p>
    <p class="meta">Revision ${r.revision}${t.event_to_ready_s != null ? ` · Verified in ${t.event_to_ready_s.toFixed(2)} s` : ""}</p>
    ${cutoffAt ? `<p class="cutoff" id="cutoff">${cutoffText()}</p>` : ""}
    <button class="link compact" id="toggle-cmp" aria-expanded="${showCmp}"${showCmp ? ' aria-controls="cmp"' : ""}>${showCmp ? "Hide plan comparison" : "Compare drafts"}</button>`;
}

function overviewQueue() {
  const rows = S.production.slice(0, 5).map((o) => {
    const next = o.planned[0];
    const tone = o.risk.startsWith("Blocked") ? "down" : o.risk === "On track" ? "ready" : "warn";
    const flow = o.wip.map(({station}) => {
      const active = station === next?.station;
      return `<span class="flow-station${active ? " next" : ""}"${active ? ' aria-current="step"' : ""}>${esc(station)}</span>`;
    }).join('<span class="flow-arrow" aria-hidden="true">›</span>');
    return `<tr>
      <th scope="row"><button class="select-record" type="button" data-order="${esc(o.order)}">${esc(o.order)}<span class="sub">${esc(o.product)}</span></button></th>
      <td>Day ${o.due}</td><td><span class="risk-label ${tone}">${esc(o.risk)}</span></td>
      <td>${next ? `${esc(next.station)} · ${fmt(next.qty)} units` : "No run planned"}
        ${flow ? `<div class="station-flow" aria-label="Station route">${flow}</div>` : ""}</td>
    </tr>`;
  }).join("");
  return `<div class="section-heading"><h2>Production queue</h2><a href="#production" class="link compact">View all (${S.production.length})</a></div>
    ${rows ? `<table class="overview-table"><thead><tr><th>Order</th><th>Due</th><th>Status</th><th>Next run / route</th></tr></thead><tbody>${rows}</tbody></table>` : '<p class="muted">No open orders.</p>'}`;
}

function stationCapacity() {
  const entries = S.machines.map((m) => {
    const capacity = m.usable == null ? null : m.usable + (m.overtime || 0);
    return `<li><button type="button" class="capacity-station ${stationTone(m)}" data-station="${esc(m.station)}" aria-label="${esc(m.station)} · ${esc(m.name)}" title="${esc(m.name)}">
      <span class="capacity-name"><b>${esc(m.station)}</b> <span>${esc(m.status)}</span></span>
      ${m.planned != null && capacity > 0 ? `<meter min="0" max="${capacity}" value="${m.planned}" aria-label="${esc(m.station)} planned minutes"></meter>` : ""}
      <span class="meta">${m.planned != null && capacity != null ? `${fmt(m.planned)}/${fmt(capacity)} min` : capacity === 0 ? "0 min available" : "–"}</span>
    </button></li>`;
  }).join("");
  return `<div class="overview-capacity"><div class="section-heading"><h3>Station capacity</h3><a href="#machines" class="link compact">Machines</a></div>
    <ul class="capacity-grid">${entries}</ul></div>`;
}

function overviewMaterials() {
  const alerts = (S.materials || []).filter((m) => m.alert?.status === "Decision due today");
  const rows = alerts.slice(0, 3).map(({material, alert}) => {
    const rec = alert.recommended;
    return `<tr><th scope="row"><button class="select-record" type="button" data-material="${esc(material)}">${esc(material)}</button>
      <span class="sub">${alert.kind === "forecast" ? "Forecast" : "Confirmed"}</span></th>
      <td><span class="risk-label ${alert.severity === "high" ? "down" : "warn"}">${fmt(alert.qty)} short</span><span class="sub">Day ${alert.day}</span></td>
      <td>${rec ? `${esc(rec.label)}<span class="sub">${fmt(rec.qty)} units · Day ${rec.eta}</span>` : "—"}</td></tr>`;
  }).join("");
  return `<div class="section-heading"><h2 id="h-shortages">Material watch</h2><a href="#materials" class="link compact">View materials</a></div>
    ${rows ? `<p class="meta">Decisions due today (${alerts.length})</p>
      <table class="overview-table shortage-table"><thead><tr><th>Material</th><th>Shortage</th><th>Suggested action</th></tr></thead><tbody>${rows}</tbody></table>`
      : '<p class="muted">No material buying decision due today.</p>'}`;
}

function suggests(r, outdated) {
  const runs = r.rows.filter((x) => x.changed);
  const purchases = r.purchases || [];
  const runLine = (x) => `<div class="sugg"><b>${esc(x.work)}</b> · ${fmt(x.original)} → ${fmt(x.proposed)} units<div class="why">${esc(x.why)}</div></div>`;
  const purchaseLine = (p) => `<div class="sugg"><b>${p.expedite ? "Expedite" : "Buy"} ${fmt(p.qty)} ${esc(p.material)}</b> · Expected Day ${p.arrival_day}<div class="why">${esc(p.supplier)} · ${p.basis === "forecast" ? "Forecast demand" : "Confirmed demand"}</div></div>`;
  const hold = runs.find(x => x.kind === "summary") || runs.find(x => x.proposed < x.original);
  const continueWork = runs.find(x => x.proposed > x.original);
  const firstPurchase = purchases.find(p => p.basis === "confirmed") || purchases[0];
  const highlights = [hold, continueWork].filter(Boolean).map(runLine);
  if (hold?.kind === "summary") {
    highlights[0] = `<div class="sugg"><b>Hold work at ${esc(hold.station)}</b><div class="why">${fmt(hold.original)} units planned before the outage · 0 in this draft</div></div>`;
  }
  if (firstPurchase && highlights.length < 2) highlights.push(purchaseLine(firstPurchase));
  const ot = Object.entries(r.overtime || {});
  const overtime = ot.length ? `<div class="sugg"><b>Overtime</b> · ${ot.map(([k, v]) => `${k} ${v} min`).join(", ")}</div>` : "";
  const items = [...runs.map(runLine), ...purchases.map(purchaseLine), ...(overtime ? [overtime] : [])];
  if (overtime && highlights.length === 0) highlights.push(overtime);
  const shown = showAllSugg ? items : highlights;
  return `<h2 id="h-sugg">Planner suggests ${outdated ? '<span class="tag warn">Outdated draft</span>' : ""}</h2>
    ${shown.join("") || '<p class="muted">Keep the original plan: no run or purchase changes.</p>'}
    ${items.length > highlights.length ? `<button class="link" id="all-sugg" aria-expanded="${showAllSugg}">${showAllSugg ? "Show fewer" : `View all suggestions (${items.length})`}</button>` : ""}`;
}

function commit(r) {
  const ot = Object.entries(r.overtime || {}).map(([k, v]) => `${k} ${v} min`).join(", ");
  const n = (r.purchases || []).length;
  const runs = r.runs.length;
  return `<div class="commit-summary"><h2 id="h-commit">What you commit</h2>
    <p>Full Day ${r.day} plan · ${runs} production run${runs === 1 ? "" : "s"} · ${n} purchase${n === 1 ? "" : "s"} · ${ot ? "Overtime " + esc(ot) : "No overtime"}</p></div>
    ${n || (r.original_purchases || []).length ? `<details class="commit-purchases" data-id="commit-purchases"><summary>Purchase details</summary>${purchases(r)}</details>` : ""}
    <div class="commit-actions">${decision(r)}</div>`;
}

function watchShortcut() {
  const hot = (S.watch || []).filter((x) => x.severity === "high");
  return hot.length ? `<button class="link shortcut" onclick="go('materials')">Material watch · ${hot.length} warning${hot.length === 1 ? "" : "s"}</button>` : "";
}

function planChanges(r, outdated) {
  const rows = r.rows.map((x) => `<tr class="${x.kind}">
      <td data-l="Work">${esc(x.work)}${x.kind === "summary" ? '<span class="tag down">DOWN</span>' : ""}</td>
      <td class="num" data-l="Original draft">${x.original}</td>
      <td class="num" data-l="Proposed draft">${x.proposed}${x.kind === "run" && x.proposed ? `<span class="sub">${x.good} good expected</span>` : ""}</td>
      <td data-l="Why">${esc(x.why)}</td></tr>`).join("");
  const ot = Object.entries(r.overtime || {}).map(([s, v]) => `${s} ${v} min`).join(", ");
  return `<h2 id="pc">Plan comparison ${outdated ? '<span class="tag warn">Outdated draft</span>' : ""}</h2>
    <div class="tablewrap"><table class="cmp"><thead><tr><th>Work</th><th class="num">Original draft</th><th class="num">Proposed draft</th><th>Why</th></tr></thead>
    <tbody>${rows || '<tr><td colspan="4" class="muted">No run changed.</td></tr>'}</tbody></table></div>
    <p class="cap">Units requested per run. Original: ${esc(r.original_label)}. Proposed: revision ${r.revision}, checked by simulator dry run
    (${r.attempts.length} attempt${r.attempts.length === 1 ? "" : "s"}${r.changes.length ? `, ${r.changes.length} run(s) reconciled` : ""}). ${r.runs.length} runs in the full plan.${ot ? " Overtime: " + esc(ot) + "." : " No overtime."}</p>`;
}

const rm = (v) => v == null ? "–" : "RM " + Math.round(v).toLocaleString();
function purchases(r) {
  const list = r.purchases || [];
  const before = new Map((r.original_purchases || []).map((p) => [p.material, p]));
  const dropped = [...before.values()].filter((p) => !list.some((x) => x.material === p.material));
  const rows = list.map((p) => { const o = before.get(p.material);
    const was = o ? `${o.qty}${o.expedite ? " exp." : ""} ${esc(o.supplier)}` : "—";
    return `<tr title="${esc(p.reason || "")}"><td data-l="Material"><b>${esc(p.material)}</b>${p.expedite ? '<span class="tag down">Expedite</span>' : ""}<span class="tag ${p.basis === "forecast" ? "gray" : "warn"}">${p.basis === "forecast" ? "Forecast" : "Confirmed"}</span>
      <span class="sub">short Day ${p.shortage_day ?? "–"} · <button class="link small" onclick="openMat('${esc(p.material)}')">details</button></span></td>
      <td class="num" data-l="Before">${was}</td>
      <td class="num" data-l="Proposed">${p.qty} ${esc(p.supplier)}${p.matches ? "" : `<span class="tag down">Sim: ${p.executed}</span>`}<span class="sub">need ${Math.ceil(p.need ?? 0)} · +${Math.round(p.excess ?? 0)} excess</span></td>
      <td class="num" data-l="Arrives">Day ${p.arrival_day}</td>
      <td class="num" data-l="Cost">${rm(p.value)}${p.premium ? `<span class="sub">premium ${rm(p.premium)}</span>` : ""}<span class="sub">avoids ${rm(p.avoids)}</span></td></tr>`; }).join("");
  const gone = dropped.map((p) => `<tr><td><b>${esc(p.material)}</b><span class="sub">No longer needed in this revision.</span></td><td class="num">${p.qty} ${esc(p.supplier)}</td><td class="num">—</td><td></td><td></td></tr>`).join("");
  return `<h3>Purchases in this plan <span class="meta">${list.length} proposed · quantities and arrival days confirmed by the simulator dry run</span></h3>
    ${list.length || gone ? `<div class="tablewrap short"><table class="cmp"><thead><tr><th>Material and reason</th><th class="num">Before</th><th class="num">Proposed</th><th class="num">Arrives</th><th class="num">Value</th></tr></thead><tbody>${rows}${gone}</tbody></table></div>`
      : '<p class="muted">No purchase is due today. Early warnings are under Materials.</p>'}`;
}

function decision(r) {
  if (S.status === "submitted") return `<div class="decide"><span class="pill ready">Submitted</span></div>`;
  const can = S.status === "ready" && r.ok && !busy && S.user?.role === "planner";
  const who = S.user && S.user.role === "planner" ? "" : `<span class="muted">${S.user ? "Your role cannot approve." : "Sign in as a planner to approve."}</span>`;
  const rej = rejecting && can ? `<form class="reject-form" id="reject-form"><input id="reject-reason" maxlength="300" placeholder="Reason (optional)" aria-label="Rejection reason (optional)">
      <button class="btn" type="submit">Confirm reject</button><button class="btn" type="button" id="reject-cancel">Cancel</button></form>` : "";
  return `<div class="decide">${who}
      <button class="btn" id="reject" ${can ? "" : "disabled"}>Reject draft</button>
      <button class="btn primary" id="approve" ${can ? "" : "disabled"}>Approve &amp; submit Day ${r.day}</button></div>
      ${rej}<div class="err" role="alert">${esc(errMsg)}</div>`;
}

function whatChanged() {
  const priority = { breakdown: 0, supplier_delay: 1 };
  const issues = (S.issues || []).filter(i => i.drives || (i.kind === "message" && i.uncertain.length))
    .sort((a, b) => (priority[a.kind] ?? 2) - (priority[b.kind] ?? 2));
  const shown = showAllIssues ? issues : issues.slice(0, 2);
  const items = shown.map((i) => {
    const title = i.title.replace(/\.+$/, "");
    const impact = (i.impact || "").replace(/\.+$/, "");
    return `<details class="issue" data-id="${esc(i.id)}"><summary><b class="${i.severity === "down" ? "status-down" : ""}">${esc(title)}</b>
      ${!i.drives ? '<span class="tag gray">Needs review</span>' : ""}
      ${impact && impact !== title ? `<div class="impact">${esc(i.impact)}</div>` : ""}</summary>
      ${i.uncertain.length ? `<ul class="unc">${i.uncertain.map((u) => `<li>${esc(u)}</li>`).join("")}</ul>` : ""}
      ${i.sources.map((s, n) => `<div class="src"><b>${esc(s.sender)}</b> · ${esc(s.channel)} · Day ${s.day}${n ? " · earlier message" : ""}<q>${esc(s.text)}</q></div>`).join("")}
      ${i.ai.length ? `<div class="cap">Extraction: ${i.ai.map((a) => `${esc(a.outcome)}${a.latency_ms != null ? " in " + a.latency_ms + " ms" : ""}${a.model ? " · " + esc(a.model) : ""}${a.problems && a.problems.length ? " · " + esc(a.problems.join("; ")) : ""}`).join(" | ")}</div>` : ""}
      ${i.kind === "order" ? '<div class="cap">Confirmed by the order book.</div>' : i.kind === "check" ? '<div class="cap">Source: simulator dry run.</div>' : (!i.sources.length ? '<div class="cap">Source: simulator station status.</div>' : "")}</details>`;
  }).join("");
  return `<h2 id="h-happened">What happened?</h2>${items || '<p class="muted">No new issues.</p>'}
    ${issues.length > 2 ? `<button class="link" id="all-issues" aria-expanded="${showAllIssues}">${showAllIssues ? "Show fewer" : `View all issues (${issues.length})`}</button>` : ""}`;
}

function affected(r) {
  const list = r.affected || [];
  const shown = showAllOrders ? list : list.slice(0, 2);
  const cls = { Blocked: "down", "At risk": "warn", Reduced: "warn" };
  return `<div class="affected"><h3>What’s affected?</h3>
    ${shown.map((o) => `<div class="ord"><b>${esc(o.order)} · ${esc(o.product)}</b> <span class="tag ${cls[o.status] || "gray"}">${esc(o.status)}</span>${o.rush ? '<span class="tag warn">Rush</span>' : ""}
      <span class="muted"> due Day ${o.due}</span><div>${esc(o.reason)}</div></div>`).join("") || '<p class="muted">No orders affected.</p>'}
    ${list.length > 2 ? `<button class="link" id="all-orders" aria-expanded="${showAllOrders}">${showAllOrders ? "Show fewer" : `View all affected orders (${list.length})`}</button>` : ""}</div>`;
}

function watch() {
  const w = S.watch || [];
  const sev = { high: "down", warn: "warn", info: "gray" };
  return `<section class="card"><h2>Material watch <span class="meta">future warnings, not in today's draft unless a purchase is due</span></h2>${(showAllWatch ? w : w.slice(0, 6)).map((x) => `<div class="ord">${x.severity ? `<span class="tag ${sev[x.severity]}">${esc(x.status)}</span> ` : ""}${esc(x.text)} <span class="muted">${esc(x.when)}</span></div>`).join("") || '<p class="muted">No material warnings.</p>'}
    ${w.length > 6 ? `<button class="link" id="all-watch" aria-expanded="${showAllWatch}">${showAllWatch ? "Show fewer" : `View all warnings (${w.length})`}</button>` : ""}</section>`;
}

function queueView() {
  const up = S.machines.filter((m) => m.status !== "Up");
  return `<div class="head"><span class="lead">Production queue</span><span class="pill">${esc((STATUS[S.status] || [S.status])[0])}</span></div>
    <div class="grid"><section class="card">${prodTable(12)}</section>
    <section class="card"><h2>Today’s status</h2>${up.length ? up.map((m) => `<div class="ord">${m.station} ${esc(m.name)}: <span class="status-${m.status.toLowerCase()}">${m.status}</span></div>`).join("") : '<p class="muted">All stations up.</p>'}
    ${S.submission ? `<p>Day ${S.submission.day} plan submitted (revision ${S.submission.revision}).</p>` : ""}</section></div>`;
}

// ---------------------------------------------------------------- detail views
function prodTable(limit) {
  const rows = (limit ? S.production.slice(0, limit) : S.production).map((o) => `<tr><td><b>${esc(o.order)}</b>${o.rush ? '<span class="tag warn">Rush</span>' : ""}<span class="sub">${esc(o.product)} · ${o.qty} units</span></td>
    <td class="num">${o.due}</td><td>${esc(o.risk)}</td>
    <td class="wipcell">${["S1", "S2", "S3", "S4", "S5", "S6"].map((s) => { const w = o.wip.find((x) => x.station === s); return w ? `${s} ${w.done}` : `<span class="muted">${s} –</span>`; }).join(" · ")}</td>
    <td>${o.planned.map((p) => `${p.station} ${p.qty}`).join(", ") || '<span class="muted">none</span>'}</td></tr>`).join("");
  return `<h2>Open orders by due day</h2><div class="tablewrap"><table><thead><tr><th>Order</th><th class="num">Due</th><th>Risk</th><th>Good units done by station</th><th>Planned Day ${S.day} (latest draft)</th></tr></thead><tbody>${rows}</tbody></table></div>`;
}
function production() {
  const orders = S.production;
  const atRisk = orders.filter((o) => o.risk !== "On track").length;
  const due = orders.filter((o) => o.due === orders[0]?.due);
  const draft = S.review;
  const runs = draft?.runs || [];
  const summary = detailSummary("Production Performance Summary", [
    ["Active orders", countLabel(orders.length, "order"), countLabel(atRisk, "order") + " with risks or constraints"],
    ["Planned production", draft ? countLabel(runs.length, "run") : "Pending", draft ? "Day " + draft.day + " · Revision " + draft.revision : ""],
    ["Station availability", `${S.machines.filter((m) => m.status === "Up").length}/${S.machines.length} stations up`, "Current operating status"],
    ["Earliest due day", due.length ? "Day " + due[0].due : "—", due.length ? countLabel(due.length, "order") + " due" : ""],
  ]);
  const period = `<div class="plan-period" role="group" aria-label="Production planning day">
    <button class="btn" type="button" id="plan-today" aria-pressed="${!showTomorrow}">Today</button>
    <button class="btn" type="button" id="plan-tomorrow" aria-pressed="${showTomorrow}">Tomorrow</button></div>`;
  if (showTomorrow) return summary + period + tomorrowPlan();
  const order = orders.find(o => o.order === selectedOrder) || orders[0];
  if (!order) return summary + period + '<section class="card"><h2>Production queue</h2><p class="muted">No open orders.</p></section>';
  const rows = orders.map((o) => {
    const next = o.planned[0];
    const done = o.wip.at(-1)?.done || 0;
    return `<tr data-order-row="${esc(o.order + " " + o.product)}"${o.order === order.order ? ' class="selected-row"' : ""}>
      <th scope="row"><button id="order-${esc(o.order)}" class="select-record" type="button" data-order="${esc(o.order)}" aria-pressed="${o.order === order.order}">${esc(o.order)}<span class="sub">${esc(o.product)}${o.rush ? " · Rush" : ""}</span></button></th>
      <td>Day ${o.due}</td><td>${orderRisk(o)}${o.risk_reasons?.[0] ? `<span class="sub">${esc(o.risk_reasons[0])}</span>` : ""}</td><td>${next ? `${esc(next.station)} · ${fmt(next.qty)} units` : "No run planned"}</td>
      <td>${bar(done, o.qty, "Finished units for " + o.order)}<span class="sub">${fmt(done)} of ${fmt(o.qty)} finished</span></td></tr>`;
  }).join("");
  const planned = new Map(order.planned.map(p => [p.station, p.qty]));
  const reasons = order.risk_reasons || [];
  return `${summary}${period}<div class="detail-grid"><section class="card"><div class="section-heading"><h2>Production queue</h2>
    <input type="search" class="order-search" id="order-search" aria-label="Filter by order or product" placeholder="Filter by order or product" value="${esc(orderQuery)}"></div>
    <div class="tablewrap"><table class="detail-table"><thead><tr><th>Order</th><th>Due</th><th>Status</th><th>Next planned run</th><th>Order progress</th></tr></thead>
    <tbody>${rows}<tr id="no-order-matches" hidden><td colspan="5">No matching orders.</td></tr></tbody></table></div></section>
    <section class="card detail-card"><div class="section-heading"><h2>${esc(order.order)} · ${esc(order.product)}</h2>${orderRisk(order)}</div>
    <p class="meta">Due Day ${order.due} · ${fmt(order.qty)} units</p>
    <ol class="order-route" aria-label="Station route and planned units">${order.wip.map(w => `<li><b>${esc(w.station)}</b><span>${fmt(planned.get(w.station) || 0)} planned</span></li>`).join("")}</ol>
    <h3>Station progress</h3><div class="tablewrap"><table class="detail-table"><thead><tr><th>Station</th><th class="num">Good units done</th><th class="num">Planned today</th></tr></thead>
    <tbody>${order.wip.map(w => `<tr><th scope="row">${esc(w.station)}</th><td class="num">${fmt(w.done)}</td><td class="num">${fmt(planned.get(w.station) || 0)}</td></tr>`).join("")}</tbody></table></div>
    ${reasons.length ? `<ul class="outlook-reasons">${reasons.map((reason) => `<li>${esc(reason)}</li>`).join("")}</ul>` : ""}</section></div>`;
}

function outlookBasis(outlook) {
  return outlook.basis === "submitted plan"
    ? `Based on today's submitted plan (Revision ${outlook.revision}) and expected material arrivals.`
    : `Assumes today's verified draft (Revision ${outlook.revision}) is approved and runs as planned, including its purchases. Material arrivals are estimates.`;
}

function tomorrowPlan() {
  const outlook = S.outlook;
  const day = outlook?.days[0];
  if (!day) return `<section class="card"><h2>Tomorrow’s Production Plan</h2><p class="muted">${esc(outlook?.message || "Outlook is unavailable.")}</p></section>`;
  return `<section class="card tomorrow-plan">
    <div class="section-heading"><h2>Tomorrow’s Production Plan</h2><span class="pill warn">Provisional</span></div>
    <p class="meta">Day ${day.day}${day.date ? " · " + esc(day.date) : ""} · ${outlookBasis(outlook)}</p>
    ${Object.entries(day.stations).map(([station, data]) => {
      const name = S.machines.find((m) => m.station === station)?.name;
      return `<section class="tomorrow-station"><h3>${esc(station)}${name ? " · " + esc(name) : ""}</h3>
        <p class="meta">${outlookMinutes(data.planned)} / ${outlookMinutes(data.available)} planned${data.note ? " · " + esc(data.note) : ""}</p>
        ${data.rows.length ? `<div class="tablewrap"><table class="detail-table"><thead><tr><th>Order</th><th>Due</th>
          <th class="num">Planned units</th><th>Constraints</th></tr></thead><tbody>
          ${data.rows.map((r) => `<tr><th scope="row">${esc(r.order)} · ${esc(r.product)}</th><td>Day ${r.due}</td>
            <td class="num">${fmt(r.qty)}</td><td>${r.at_risk ? '<span class="risk-label warn">At risk</span>' : ""}
            ${r.reasons.map((reason) => `<span class="sub">${esc(reason)}</span>`).join("") || (r.at_risk ? "" : "—")}</td></tr>`).join("")}
          </tbody></table></div>` : '<p class="muted">No work projected at this station.</p>'}</section>`;
    }).join("")}</section>`;
}

const outlookMinutes = (value) => `${value.toLocaleString(undefined, { maximumFractionDigits: 1 })} min`;

function capacityOutlook(station) {
  const outlook = S.outlook;
  const days = outlook?.days || [];
  return `<section class="card mt capacity-outlook"><div class="section-heading">
    <h2>Capacity Outlook · ${esc(station.station)}</h2>${days.length ? '<span class="pill warn">Provisional</span>' : ""}</div>
    ${days.length ? `<p class="meta">${outlookBasis(outlook)} Regular shift capacity.</p>
      <div class="tablewrap"><table class="detail-table"><thead><tr><th>Planning day</th><th class="num">Available</th>
      <th class="num">Planned</th><th class="num">Remaining buffer</th><th>Capacity assumptions</th></tr></thead>
      <tbody>${days.map((day) => {
        const data = day.stations[station.station];
        return `<tr><th scope="row">Day ${day.day}${day.date ? `<span class="sub">${esc(day.date)}</span>` : ""}</th>
          <td class="num">${outlookMinutes(data.available)}</td><td class="num">${outlookMinutes(data.planned)}</td>
          <td class="num">${outlookMinutes(data.remaining)}</td><td>${esc(data.note || "Regular shift assumed.")}</td></tr>`;
      }).join("")}</tbody></table></div>` : `<p class="muted">${esc(outlook?.message || "Outlook is unavailable.")}</p>`}</section>`;
}

function detailPage(content) {
  const [status, tone] = STATUS[S.status] || [S.status, ""];
  const r = S.review;
  return `<div class="overview-content detail-content"><div class="attention"><strong>Planning status</strong>
    <span class="pill ${tone}">${esc(status)}</span>${r ? `<span>Day ${r.day} · Revision ${r.revision}</span>` : ""}
    ${r?.outdated ? '<span class="risk-label warn">Figures from previous draft</span>' : ""}
    ${cutoffAt ? `<span class="cutoff" id="cutoff">${cutoffText()}</span>` : ""}</div>${content}</div>
    ${r && S.status !== "finished" ? `<section class="a-commit" aria-labelledby="h-commit">${commit(r)}</section>` : ""}`;
}

function detailSummary(title, stats) {
  return `<section class="detail-summary" aria-labelledby="detail-summary-title">
    <h2 class="section-title" id="detail-summary-title">${esc(title)}</h2>
    <div class="health-grid">${stats.map(([label, value, note]) => `<section class="card"><h3>${esc(label)}</h3>
      <p class="health-value">${esc(value)}</p>${note ? `<p class="meta">${esc(note)}</p>` : ""}</section>`).join("")}</div></section>`;
}

function orderRisk(order) {
  const tone = order.risk.startsWith("Blocked") ? "down" : order.risk === "On track" ? "ready" : "warn";
  return `<span class="risk-label ${tone}">${esc(order.risk)}</span>`;
}

function bar(value, max, label) {
  return value == null || !(max > 0) ? "" : `<progress class="detail-bar" value="${Math.min(value, max)}" max="${max}" aria-label="${esc(label)}"></progress>`;
}

function filterOrders() {
  const query = orderQuery.trim().toLowerCase();
  const rows = [...document.querySelectorAll("[data-order-row]")];
  for (const row of rows) row.hidden = !row.dataset.orderRow.toLowerCase().includes(query);
  const empty = $("#no-order-matches");
  if (empty) empty.hidden = rows.some((row) => !row.hidden);
}

function machines() {
  const stations = S.machines.map((m) => {
    const capacity = m.usable == null ? null : m.usable + (m.overtime || 0);
    return { ...m, capacity, remaining: capacity == null || m.planned == null ? null : capacity - m.planned };
  });
  const station = stations.find(m => m.station === selectedStation) || stations.find(m => m.status === "Down") || stations[0];
  if (!station) return `${detailSummary("Equipment Availability and Capacity", [])}<section class="card"><p class="muted">Station capacity is unavailable.</p></section>`;
  const minutes = (value) => value == null ? "—" : `${fmt(value)} min`;
  const utilization = (m) => m.planned != null && m.capacity > 0 ? Math.round(1000 * m.planned / m.capacity) / 10 + "% used" : "—";
  const status = (m) => `<span class="risk-label ${m.status === "Up" ? "ready" : stationTone(m)}">${esc(m.status)}</span>`;
  const runs = (S.review?.runs || []).filter((run) => run.station === station.station);
  const summary = detailSummary("Equipment Availability and Capacity", [
    ["Line availability", `${stations.filter((m) => m.status === "Up").length}/${stations.length} stations up`, "Current operating status"],
    [station.station + " capacity load", utilization(station), station.planned == null ? "" : minutes(station.planned) + " planned"],
    ["Remaining capacity", minutes(station.remaining), station.station + " · current plan"],
    ["Planned overtime", minutes(station.overtime), station.station + " · current plan"],
  ]);
  return `${summary}<div class="detail-grid"><section class="card"><h2>Station Status and Capacity Load</h2>
    <div class="tablewrap"><table class="detail-table"><thead><tr><th>Station</th><th>Status</th><th>Planned / capacity</th><th>Utilization</th><th>Remaining</th></tr></thead><tbody>
    ${stations.map(m => `<tr${m.station === station.station ? ' class="selected-row"' : ""}>
      <th scope="row"><button id="station-${esc(m.station)}" class="select-record" type="button" data-station="${esc(m.station)}" aria-pressed="${m.station === station.station}">${esc(m.station)} · ${esc(m.name)}</button></th>
      <td>${status(m)}</td><td>${fmt(m.planned)} / ${minutes(m.capacity)}</td>
      <td>${bar(m.planned, m.capacity, m.station + " utilized capacity")}<span class="sub">${utilization(m)}</span></td>
      <td>${minutes(m.remaining)}</td></tr>`).join("")}</tbody></table></div></section>
    <section class="card detail-card"><div class="section-heading"><h2>${esc(station.station)} · ${esc(station.name)}</h2>
    ${status(station)}</div>
    <dl class="facts"><dt>Available today</dt><dd>${minutes(station.usable)}</dd><dt>Planned</dt><dd>${minutes(station.planned)}</dd>
    <dt>Remaining</dt><dd>${minutes(station.remaining)}</dd><dt>Overtime</dt><dd>${minutes(station.overtime)}</dd>
    <dt>Estimated recovery</dt><dd>${esc(station.recovery)}</dd></dl>
    ${station.capacity > 0 && station.planned != null ? `<h3>Shift capacity breakdown</h3>${bar(station.planned, station.capacity, "Planned shift capacity")}<p class="meta">${minutes(station.planned)} planned · ${minutes(station.remaining)} remaining</p>` : ""}
    ${station.source ? `<p class="cap">${esc(station.source)}</p>` : ""}
    <h3>Scheduled orders</h3>
    ${runs.length ? `<ul class="scheduled-runs">${runs.slice(0, 4).map((run) => `<li><b>${esc(run.order)}</b><span>${fmt(run.requested)} units planned</span></li>`).join("")}</ul>
      ${runs.length > 4 ? '<a href="#production" class="link compact">View production queue</a>' : ""}`
      : '<p class="muted">No runs in the current plan for this station.</p>'}</section></div>${capacityOutlook(station)}`;
}
function materials() {
  const M = S.materials || [], meta = S.materials_meta;
  const sev = { high: "down", warn: "warn", info: "gray" };
  const alerts = M.filter((x) => x.alert);
  const critical = alerts.filter((x) => x.alert.severity === "high");
  const due = alerts.filter((x) => x.alert.status === "Decision due today");
  const largest = (critical.length ? critical : alerts).reduce((a, x) => !a || x.alert.qty > a.alert.qty ? x : a, null);
  const lead = due[0];
  const leadOption = lead?.alert.recommended;
  const summary = detailSummary("Material Supply and Procurement Summary", meta ? [
    ["Critical shortages", countLabel(critical.length, "material"), countLabel(due.length, "decision") + " due today"],
    [critical.length ? "Largest critical shortage" : "Largest projected shortage", largest?.material || "None",
      largest ? `${fmt(largest.alert.qty)} units short · Day ${largest.alert.day}` : ""],
    ["Priority recommendation", leadOption?.label || "None due today",
      leadOption ? `${lead.material} · ${fmt(leadOption.qty)} units · Day ${leadOption.eta} arrival` : ""],
    ["Estimated late penalty avoided", leadOption?.avoids == null ? "—" : rm(leadOption.avoids), leadOption ? lead.material + " recommendation" : ""],
  ] : []);
  if (!meta) return `${summary}${watch()}<section class="card mt"><p class="muted">Material projection not available yet.</p></section>`;
  const selected = M.find(x => x.material === selectedMaterial) || alerts[0] || M[0];
  const aRows = alerts.map((x) => `<tr${x === selected ? ' class="selected-row"' : ""}>
    <th scope="row"><button id="material-${esc(x.material)}" class="select-record" type="button" data-material="${esc(x.material)}" aria-pressed="${x === selected}">${esc(x.material)}<span class="sub">${esc(x.name)}</span></button></th>
    <td><span class="risk-label ${sev[x.alert.severity]}">${esc(x.alert.status)}</span><span class="sub">${x.alert.kind === "confirmed" ? "Confirmed orders" : "Forecast only"}</span></td>
    <td>Day ${x.alert.day}<span class="sub">${fmt(x.alert.qty)} short</span></td>
    <td>${esc(x.alert.recommended?.label || "—")}${x.alert.recommended?.qty > 0 ? `<span class="sub">${fmt(x.alert.recommended.qty)} units</span>` : ""}</td></tr>`).join("");
  const mRows = M.map((x) => { const a = x.alert;
    const bal = x.days.slice(0, 10).map((d) => `<span class="cell ${d.balance_confirmed < 0 ? "neg" : d.balance_total < 0 ? "warnc" : ""}" title="Day ${d.day}: in ${Math.round(d.arrivals)}, hold ${Math.round(d.hold)}, confirmed ${Math.round(d.confirmed)}, forecast ${Math.round(d.forecast)}">${Math.round(d.balance_total)}</span>`).join("");
    return `<details class="mat" data-id="mat-${esc(x.material)}"><summary>
      <span class="mname"><b>${esc(x.material)}</b>${x.phased_out ? '<span class="tag gray">Phased out</span>' : ""}${a ? `<span class="tag ${sev[a.severity]}">${esc(a.status)}</span>` : ""}<span class="sub">${esc(x.name)}</span></span>
      <span class="num">${fmt(x.stock)}<span class="sub">usable</span></span>
      <span class="num">${fmt(x.confirmed_7d)}<span class="sub">confirmed 7d</span></span>
      <span class="num">${fmt(x.forecast_7d)}<span class="sub">forecast 7d</span></span>
      <span class="pos">${x.pos.map((p) => `${esc(p.id)} ${p.qty}: D${p.promised}→${p.expected != null ? "D" + p.expected : "?"}${p.delayed ? '<span class="tag warn">Delayed</span>' : ""}${p.uncertain.length ? '<span class="tag gray">Uncertain</span>' : ""}`).join("<br>") || '<span class="muted">no open PO</span>'}</span>
      <span class="bal">${bal}</span></summary>${matDetail(x)}</details>`; }).join("");
  const sup = Object.entries(meta.suppliers).map(([k, v]) => `${esc(k)}: on time ${Math.round(v.on_time * 100)}%, mean slip ${v.mean_late} d, p80 ${v.p80_late} d (${v.samples} deliveries)`).join(" · ");
  const ecn = meta.ecns.map((e) => `<li>${esc(e.product)}: ${e.remove && e.add && e.remove !== e.add ? `${esc(e.remove)} → ${esc(e.add)}` : esc(e.add || e.remove)}${e.qty ? ` × ${e.qty}` : ""} from Day ${e.effective_day} (${esc(e.source)})</li>`).join("");
  const hold = meta.holds.map((h) => `<li>${h.qty} ${esc(h.material)} on hold, Day ${h.day}: ${esc(h.applied)} (${esc(h.source)})</li>`).join("");
  const alert = selected?.alert;
  const rec = alert?.recommended;
  const buying = rec?.kind === "normal" || rec?.kind === "expedite";
  const inDraft = S.review?.purchases?.some((p) => p.material === selected?.material);
  return `${summary}<div class="detail-grid"><section class="card"><h2>Material watch</h2>
      <p class="meta">Projection through Day ${meta.horizon_end}</p>
      ${aRows ? `<div class="tablewrap"><table class="detail-table"><thead><tr><th>Material</th><th>Status</th><th>First short</th><th>Recommendation</th></tr></thead><tbody>${aRows}</tbody></table></div>` : '<p class="muted">No shortage projected.</p>'}</section>
    ${selected ? `<section class="card detail-card"><h2>${esc(selected.material)} · ${esc(selected.name)}</h2>
      ${alert ? `<p class="shortage">${fmt(alert.qty)} units short on Day ${alert.day} · ${alert.kind === "confirmed" ? "Confirmed orders" : "Forecast demand"}</p>` : ""}
      <dl class="material-facts"><div><dt>Usable stock</dt><dd>${fmt(selected.stock)} units</dd></div>
      ${rec ? `<div><dt>Recommendation</dt><dd>${esc(rec.label)}${buying ? ` · ${fmt(rec.qty)} units` : ""}</dd></div>` : ""}
      ${buying ? `<div><dt>Expected arrival</dt><dd>Day ${rec.eta}</dd></div>` : ""}</dl>
      ${alert?.reason ? `<p class="detail-note">${esc(alert.note || alert.reason)}</p>` : ""}
      ${alert?.last_normal_order_day != null ? `<p class="meta">Last normal order day · Day ${alert.last_normal_order_day}</p>` : ""}
      ${inDraft && S.status !== "finished" ? '<button type="button" class="btn" id="review-purchases">Review purchases in this plan</button>' : ""}
      <details id="material-detail" class="detail-disclosure" data-id="selected-material-${esc(selected.material)}"><summary>Supply, demand and options</summary>${matDetail(selected)}</details></section>` : ""}</div>
    <details class="card detail-disclosure mt" data-id="material-warnings"><summary>All material warnings</summary>${watch()}</details>
    <details class="card detail-disclosure mt" data-id="all-materials"><summary>All materials (${M.length})</summary>
      <div class="matlist">${mRows}</div></details>
    <details class="card detail-disclosure mt" data-id="material-assumptions"><summary>Forecast assumptions and BOM changes</summary>
      <ul class="plain">${meta.assumptions.map((t) => `<li>${esc(t)}</li>`).join("")}${sup ? `<li>${sup}</li>` : ""}</ul>
      ${ecn || hold ? `<h3>BOM changes and holds</h3><ul class="plain">${ecn}${hold}</ul>` : ""}</details>`;
}
const fmt = (v) => (v == null ? "–" : Math.round(v).toLocaleString());

function matDetail(x) {
  const a = x.alert;
  const days = `<table class="mini"><thead><tr><th>Day</th>${x.days.map((d) => `<th class="num">${d.day}</th>`).join("")}</tr></thead><tbody>
    ${[["Arrivals", "arrivals"], ["Hold", "hold"], ["Confirmed", "confirmed"], ["Forecast", "forecast"], ["Balance (confirmed)", "balance_confirmed"], ["Balance (with forecast)", "balance_total"]].map(([l, k]) =>
      `<tr><th>${l}</th>${x.days.map((d) => `<td class="num ${k.startsWith("balance") && d[k] < 0 ? "neg" : ""}">${d[k] ? fmt(d[k]) : (k.startsWith("balance") ? "0" : "")}</td>`).join("")}</tr>`).join("")}</tbody></table>`;
  const dem = x.demand.map((d) => `<tr><td>${esc(d.order)}</td><td>${esc(d.product)}</td><td>${d.station}</td><td class="num">${fmt(d.qty)}</td><td class="num">Day ${d.first_day}${d.last_day !== d.first_day ? "–" + d.last_day : ""}</td><td class="num">${d.due}</td></tr>`).join("");
  const fc = x.forecast.map((d) => `<tr class="fc"><td>${esc(d.order)}</td><td>${esc(d.product)}</td><td>${d.station}</td><td class="num">${fmt(d.qty)}</td><td class="num">Day ${d.first_day}–${d.last_day}</td><td class="num">–</td></tr>`).join("");
  const pos = x.pos.map((p) => `<li>${esc(p.id)} ${p.qty} from ${esc(p.supplier)} (ordered Day ${p.ordered_day}): promised Day ${p.promised}, expected ${p.expected != null ? "Day " + p.expected : "unknown"}${p.source ? ` per ${esc(p.source)}` : ""}${p.uncertain.map((u) => `<br><span class="amber">${esc(u)}</span>`).join("")}</li>`).join("");
  const holds = x.holds.map((h) => `<li>Hold ${h.qty} on Day ${h.day} (${esc(h.source)}): removed after that day's arrivals.</li>`).join("") + x.holds_in_stock.map((h) => `<li>Hold ${h.qty} on Day ${h.day} (${esc(h.source)}): already out of the stock shown; not subtracted again.</li>`).join("");
  let opt = "";
  if (a) {
    opt = `<h3>Shortage</h3><p>${esc(a.reason)}</p>${a.note ? `<p class="amber">${esc(a.note)}</p>` : ""}
      <p class="muted">First short Day ${a.day} (${a.qty}); short ${a.qty_until_next_supply} until ${a.next_supply_day ? "Day " + a.next_supply_day : "no further supply"}. Last normal-order day: ${Object.entries(a.last_normal_order_by).map(([k, v]) => `${esc(k)} ${v == null ? "passed" : "Day " + v}`).join(", ") || "–"}. Decision ${a.decision_day != null ? "due Day " + a.decision_day : "not needed"}.</p>
      ${a.affected.length ? `<p>Affected orders (if we wait): ${a.affected.map((o) => `${esc(o.order)} +${o.delay}d${o.late_cost ? ` (${rm(o.late_cost)})` : " (due date holds)"}`).join(", ")}${a.affected_forecast ? `; forecast orders ${rm(a.affected_forecast)}` : ""}</p>` : ""}
      <table class="mini opts"><thead><tr><th>Option</th><th class="num">Qty</th><th class="num">ETA</th><th class="num">Late penalty</th><th class="num">Avoids</th><th class="num">Premium</th><th class="num">Price +</th><th class="num">Excess</th><th class="num">Holding</th><th class="num">Obsolete</th><th class="num">Total</th><th>Risk / note</th></tr></thead><tbody>
      ${a.options.map((o) => `<tr class="${o.label === a.recommended.label ? "rec" : ""}"><td>${esc(o.label)}${o.label === a.recommended.label ? ' <span class="tag ready">Recommended</span>' : ""}</td><td class="num">${o.qty || "–"}</td>
        <td class="num">${o.eta ? "Day " + o.eta + (o.in_time === false ? " (late)" : "") : "–"}</td><td class="num">${rm(o.late_cost)}</td><td class="num">${rm(o.avoids)}</td><td class="num">${rm(o.premium)}</td><td class="num">${rm(o.price_premium)}</td>
        <td class="num">${o.excess ? fmt(o.excess) : "–"}</td><td class="num">${rm(o.holding)}</td><td class="num">${rm(o.obsolete)}</td><td class="num"><b>${rm(o.total)}</b></td><td class="muted">${esc(o.detail || o.risk || "")}</td></tr>`).join("")}</tbody></table>
      <p class="cap">Total = late penalty still expected + expedite premium + local price premium (cash, not in the simulator score) + holding of extra stock + obsolete exposure. Normal purchases weight late penalty by the supplier's historical slip distribution; expedite assumed on time.</p>`;
  }
  return `<div class="matdetail">${opt}<h3>Projected balance</h3><div class="tablewrap short">${days}</div>
    <div class="grid2"><div><h3>Demand by order and station</h3><table class="mini"><thead><tr><th>Order</th><th>Product</th><th>Station</th><th class="num">Qty</th><th class="num">Days</th><th class="num">Due</th></tr></thead><tbody>${dem || '<tr><td colspan="6" class="muted">No confirmed demand in the horizon.</td></tr>'}${fc}</tbody></table></div>
    <div><h3>Supply</h3><ul class="unc plain">${pos || "<li>No open purchase order.</li>"}${holds}</ul></div></div></div>`;
}

// ---------------------------------------------------------------- actions
window.go = (v) => { location.hash = v; };
let revealMaterialDetail = false;
window.openMat = (material) => {
  selectedMaterial = material;
  revealMaterialDetail = true;
  if (view === "materials") render();
  else go("materials");
};
function currentView() {
  const name = location.hash.slice(1);
  return Object.hasOwn(TITLES, name) ? name : "overview";
}
window.addEventListener("hashchange", () => { view = currentView(); render(); });
document.addEventListener("input", (e) => {
  if (e.target.id !== "order-search") return;
  orderQuery = e.target.value;
  filterOrders();
});
document.addEventListener("click", async (e) => {
  const button = e.target.closest("button");
  if (!button) return;
  const { id, dataset } = button;
  if (dataset.order) {
    selectedOrder = dataset.order;
    if (view === "overview") { orderQuery = ""; showTomorrow = false; go("production"); }
    else render();
    return;
  }
  if (dataset.station) { selectedStation = dataset.station; if (view === "overview") go("machines"); else render(); return; }
  if (dataset.material) { if (view === "overview") openMat(dataset.material); else { selectedMaterial = dataset.material; render(); } return; }
  if (id === "signin-open") { $("#signin").hidden = false; $("#signin input").focus(); }
  if (id === "signin-cancel") $("#signin").hidden = true;
  if (id === "signout" && !signingOut) {
    signingOut = true;
    sessionVersion++;
    try {
      const response = await api("/api/logout", {});
      if (response.ok) renderSignedOut();
      else $("#live").textContent = "Sign-out failed. Try again.";
    } catch {
      $("#live").textContent = "Sign-out failed. Try again.";
    } finally {
      signingOut = false;
    }
  }
  if (id === "all-issues") { showAllIssues = !showAllIssues; render(); }
  if (id === "all-orders") { showAllOrders = !showAllOrders; render(); }
  if (id === "all-watch") { showAllWatch = !showAllWatch; render(); }
  if (id === "all-sugg") { showAllSugg = !showAllSugg; render(); }
  if (id === "toggle-cmp") { showCmp = !showCmp; render(); }
  if (id === "menu-toggle") setMenu(document.documentElement.classList.contains("menu-hidden"));
  if (id === "plan-today" || id === "plan-tomorrow") {
    showTomorrow = id === "plan-tomorrow";
    render();
  }
  if (id === "review-purchases") {
    const purchases = $(".commit-purchases");
    if (purchases) {
      purchases.open = true;
      purchases.querySelector("summary").focus();
      purchases.scrollIntoView({ block: "nearest" });
    }
  }
  if (id === "reject") { rejecting = true; render(); $("#reject-reason").focus(); }
  if (id === "reject-cancel") { rejecting = false; render(); }
  if (id === "retry") { await api("/api/retry", {}); }
  if (id === "approve") {
    busy = true; errMsg = ""; render();
    const r = await api("/api/approve", { revision: S.review.revision, day: S.review.day });
    busy = false; errMsg = r.ok ? "" : (r.body.error || "Approval failed."); await load();
  }
});
document.addEventListener("submit", async (e) => {
  e.preventDefault();
  if (e.target.id === "signin-form") {
    const f = new FormData(e.target);
    const r = await api("/api/login", { name: f.get("name"), token: f.get("token") });
    if (r.ok) { sessionVersion++; $("#signin").hidden = true; e.target.reset(); $("#signin-error").textContent = ""; load(); }
    else $("#signin-error").textContent = r.body.error || "Sign-in failed.";
  }
  if (e.target.id === "reject-form") {
    const r = await api("/api/reject", { revision: S.review.revision, day: S.review.day, reason: $("#reject-reason").value });
    rejecting = false; errMsg = r.ok ? "" : (r.body.error || "Reject failed."); load();
  }
});

// Sidebar: only a class on <html> changes, so the page, draft and open panels stay as they are.
function setMenu(show) {
  document.documentElement.classList.toggle("menu-hidden", !show);
  const b = $("#menu-toggle");
  b.setAttribute("aria-expanded", String(show));
  b.textContent = show ? "Hide menu" : "Show menu";
  try { sessionStorage.setItem("kenari.menu", show ? "shown" : "hidden"); } catch (e) {}
}
setMenu(!document.documentElement.classList.contains("menu-hidden"));
view = currentView();
setInterval(() => { const c = document.getElementById("cutoff"); if (c) c.textContent = cutoffText(); }, 1000);
load();
