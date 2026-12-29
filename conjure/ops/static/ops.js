// Conjure ops — the dashboard client. One /api/events socket carries the whole state (procs, config,
// status); each process tab has its own /api/term/<id> socket into an xterm.js terminal.
"use strict";

const $ = (s, el = document) => el.querySelector(s);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const wsURL = (p) => (location.protocol === "https:" ? "wss://" : "ws://") + location.host + p;

let S = { procs: [], config: { services: {} }, status: {} };
let activeTab = "overview";
const terms = new Map();          // proc id → {term, fit, search, ws, pane, ...}

// ------------------------------------------------------------------ api
async function api(method, path, body) {
  const r = await fetch(path, { method, headers: body ? { "content-type": "application/json" } : {}, body: body ? JSON.stringify(body) : undefined });
  if (r.status === 401) { location.href = "/login"; throw new Error("signed out"); }
  const j = await r.json().catch(() => ({}));
  if (!r.ok || j.ok === false) throw new Error(j.error || r.statusText);
  return j;
}
function toast(msg, bad) {
  const t = $("#toast"); t.textContent = msg; t.className = "show" + (bad ? " bad" : "");
  clearTimeout(toast._t); toast._t = setTimeout(() => (t.className = ""), 2600);
}
const run = (fn) => async (...a) => { try { await fn(...a); } catch (e) { toast(e.message, true); } };

// ------------------------------------------------------------------ events
function connectEvents() {
  const ws = new WebSocket(wsURL("/api/events"));
  ws.onopen = () => $("#conn").classList.add("on");
  ws.onmessage = (ev) => { S = JSON.parse(ev.data); render(); };
  ws.onclose = (ev) => {
    $("#conn").classList.remove("on");
    if (ev.code === 4401) { location.href = "/login"; return; }
    setTimeout(connectEvents, 1500);
  };
}

// ------------------------------------------------------------------ args <-> form
function splitArgs(s) {                      // a small shell-word splitter: quotes and backslashes
  const out = []; let cur = "", q = null, has = false;
  for (let i = 0; i < s.length; i++) {
    const c = s[i];
    if (q) { if (c === q) q = null; else if (c === "\\" && q === '"' && i + 1 < s.length) cur += s[++i]; else cur += c; }
    else if (c === "'" || c === '"') { q = c; has = true; }
    else if (c === "\\" && i + 1 < s.length) { cur += s[++i]; has = true; }
    else if (/\s/.test(c)) { if (cur || has) out.push(cur); cur = ""; has = false; }
    else cur += c;
  }
  if (cur || has) out.push(cur);
  return out;
}
const quote = (a) => (/^[\w@%+=:,./-]+$/.test(a) ? a : "'" + a.replace(/'/g, "'\\''") + "'");
const joinArgs = (args) => args.map(quote).join(" ");
const isSwitch = (f) => /^_Store(True|False|Const)Action$|^_CountAction$|^_BooleanOptionalAction$/.test(f.kind);

function parseArgs(tokens, flags) {          // → {values: {dest: value}, extra: [tokens]}
  const byOpt = {}; flags.forEach((f) => f.flags.forEach((o) => (byOpt[o] = f)));
  const values = {}, extra = [];
  for (let i = 0; i < tokens.length; i++) {
    let t = tokens[i], v = null;
    if (t.startsWith("--") && t.includes("=")) { v = t.slice(t.indexOf("=") + 1); t = t.slice(0, t.indexOf("=")); }
    const f = byOpt[t];
    if (!f || f.nargs === "+" || f.nargs === "*" || typeof f.nargs === "number") { extra.push(tokens[i]); continue; }
    if (isSwitch(f)) values[f.dest] = { opt: t, v: true };
    else { if (v === null) v = tokens[++i] ?? ""; values[f.dest] = { opt: t, v }; }
  }
  return { values, extra };
}

// ------------------------------------------------------------------ render
function procFor(svc, prof) { return S.procs.find((p) => p.service === svc && p.profile === prof && p.running); }
function upFor(s) { return s ? `${fmtDur(Date.now() / 1000 - s)}` : ""; }
function fmtDur(sec) {
  sec = Math.max(0, Math.floor(sec));
  if (sec < 60) return sec + "s"; if (sec < 3600) return Math.floor(sec / 60) + "m";
  if (sec < 86400) return Math.floor(sec / 3600) + "h" + String(Math.floor((sec % 3600) / 60)).padStart(2, "0");
  return Math.floor(sec / 86400) + "d";
}

function render() { renderTop(); renderServices(); renderTabs(); renderOverview(); renderTermbars(); if (activeTab === WORLD_TAB) { if (!worldSrc) loadWorld(false); else renderWorldBar(); } }

function renderTop() {
  const st = S.status || {}, w = st.world, a = st.agent, live = (w && w.state) || {};
  const pill = (ok, k, v) => `<span class="pill"><span class="dot ${ok}"></span><span class="k">${k}</span><b>${esc(v)}</b></span>`;
  const busy = a && (a.turn_active || a.resuming || a.folding);
  $("#pills").innerHTML =
    pill(w && w.ok !== false ? "ok" : "bad", "world", w ? live.world || "up" : "down") +
    pill(a ? (busy ? "busy" : a.ok === false ? "warn" : "ok") : "bad", "agent", a ? (a.agent ? `${a.agent} · ${a.llm}` : "up") : "down") +
    (w && live.space ? pill("", "space", live.space) : "");
  const g = st.git;
  const git = $("#git");
  git.textContent = g ? `${g.branch}${g.dirty ? "*" : ""} · ${g.commit}` : "";
  git.title = g && g.branch !== "main" ? "Not main — branches share the live data" : "";
  git.className = g && g.branch !== "main" ? "off-main" : "";
  const ul = $("#user-list"); const users = st.users || [];
  if (ul.dataset.k !== users.join()) { ul.dataset.k = users.join(); ul.innerHTML = users.map((u) => `<option value="${esc(u)}">`).join(""); }
}

function renderServices() {
  const el = $("#services"), svcs = S.config.services || {};
  el.innerHTML = Object.entries(svcs).map(([sn, svc]) => {
    const running = S.procs.filter((p) => p.service === sn && p.running);
    const dot = running.some((p) => p.stopping) ? "busy" : running.length ? "ok" : "";
    const profs = Object.entries(svc.profiles).map(([pn, pr]) => {
      const p = procFor(sn, pn);
      const btn = p && svc.single
        ? `<button class="small danger" data-act="stop" data-id="${esc(p.id)}" title="stop">■</button>`
        : `<button class="small" data-act="start" data-svc="${esc(sn)}" data-prof="${esc(pn)}" title="${svc.single && running.length ? "swap to this profile" : "start"}">▶</button>`;
      return `<div class="prof ${p ? "running" : ""}" title="${esc(joinArgs(pr.args) || "(no args)")}${pr.note ? "\n" + esc(pr.note) : ""}">
        <span class="pname">${esc(pn)}${pr.note ? `<small>${esc(pr.note)}</small>` : ""}</span>
        ${pr.autostart ? '<span class="auto" title="starts with ops">auto</span>' : ""}
        <span class="acts"><button class="ghost small" data-act="edit-prof" data-svc="${esc(sn)}" data-prof="${esc(pn)}" title="edit">✎</button></span>${btn}</div>`;
    }).join("");
    return `<div class="svc"><div class="svc-head"><span class="dot ${dot}"></span><span class="name">${esc(svc.label || sn)}</span>
      <span class="kind">${svc.single ? "" : "multi"}</span>
      <span class="acts"><button class="ghost small" data-act="add-prof" data-svc="${esc(sn)}" title="add a profile">＋</button>
      <button class="ghost small" data-act="edit-svc" data-svc="${esc(sn)}" title="edit service">⚙</button></span></div>${profs}</div>`;
  }).join("");
}

function renderTabs() {
  const t = [`<div class="tab ${activeTab === "overview" ? "active" : ""}" data-tab="overview">◆ overview</div>`,
             `<div class="tab ${activeTab === "assets" ? "active" : ""}" data-tab="assets">▦ assets</div>`,
             `<div class="tab ${activeTab === WORLD_TAB ? "active" : ""}" data-tab="${WORLD_TAB}">◉ world</div>`];
  for (const p of S.procs) {
    const dot = p.stopping ? "busy" : p.running ? "ok" : p.exit_code ? "bad" : "";
    t.push(`<div class="tab ${activeTab === p.id ? "active" : ""}" data-tab="${esc(p.id)}"><span class="dot ${dot}"></span>${esc(p.title || p.id)}${!p.running ? `<span class="x" data-close="${esc(p.id)}" title="close">×</span>` : ""}</div>`);
  }
  $("#tabs").innerHTML = t.join("");
  for (const [id, t] of terms) if (!S.procs.find((p) => p.id === id)) { t.ws && t.ws.close(); t.term.dispose(); t.pane.remove(); terms.delete(id); }
  if (!FIXED_TABS.has(activeTab) && !S.procs.find((p) => p.id === activeTab)) showTab("overview");
}

function renderTermbars() {
  for (const p of S.procs) {
    const t = terms.get(p.id); if (!t) continue;
    $(".cmd", t.pane).textContent = p.command; $(".cmd", t.pane).title = p.command;
    $(".meta", t.pane).textContent = p.running ? `pid ${p.pid} · up ${upFor(p.started)}${p.stopping ? " · stopping…" : ""}` : `exited ${p.exit_code} · ${upFor(p.ended)} ago`;
    $("[data-act=stop]", t.pane).disabled = !p.running || p.stopping;
  }
}

function renderOverview() {
  const st = S.status || {}, w = st.world, a = st.agent, live = (w && w.state) || (a && a.live) || {};
  const kv = (rows) => `<div class="kv">${rows.filter((r) => r[1] !== undefined && r[1] !== null && r[1] !== "").map(([k, v]) => `<div class="k">${k}</div><div class="v">${v}</div>`).join("")}</div>`;
  const cards = [];

  // live
  if (w || a) {
    cards.push(`<div class="card"><h3><span class="dot ${w ? "ok" : "bad"}"></span>Live<span class="right">${w ? "" : "world server down — from the agent's last view"}</span></h3>
      <div class="big">${esc(live.world || "—")}<small>${live.public === false ? '<span class="tag warn">private</span>' : '<span class="tag ok">public</span>'}</small></div>
      ${kv([["scope", esc(live.scope)], ["session", esc(live.session)], ["space", esc(live.space)], ["owner", esc(live.owner)],
            ["agent", esc(live.agent) + (live.visitor ? ` <span class="tag info">visiting ${esc(live.host_agent)}</span>` : "")],
            ["serves", esc(Array.isArray(live.serves) ? live.serves.join(", ") : live.serves)], ["world id", esc(live.world_id)]])}</div>`);
  } else cards.push(`<div class="card"><h3><span class="dot bad"></span>Live</h3><div class="down">world and agent servers are down</div></div>`);

  // agent
  if (a && a.roster) {
    const turn = a.turn_active ? '<span class="tag info">turn in flight</span>' : a.resuming ? '<span class="tag info">welcoming back</span>' : a.folding ? '<span class="tag info">folding summary</span>' : '<span class="tag">idle</span>';
    const s = a.stats || {}, ch = s.chars || {}, total = Object.values(ch).reduce((x, y) => x + y, 0);
    const parts = Object.entries(ch).filter(([, v]) => v).map(([k, v]) => `${k} ${Math.round(v / 1000)}k`).join(" · ");
    cards.push(`<div class="card"><h3><span class="dot ${a.turn_active ? "busy" : "ok"}"></span>Agent<span class="right">host ${esc(a.host_user)}</span></h3>
      <div class="big">${esc(a.agent)}<small>${turn}${a.external_mind ? '<span class="tag warn">external mind</span>' : ""}</small></div>
      ${kv([["turns", s.turns !== undefined ? `${s.turns}${s.cap ? ` (model sees ${s.cap})` : ""}` : ""], ["context", total ? `${Math.round(total / 1000)}k chars` : ""], ["", esc(parts)],
            ["session", esc((a.session || []).join(" · "))]])}
      <div class="roster">${a.roster.map((l) => `<span class="llm ${l.name === a.llm ? "active" : ""}">${esc(l.name)}<small>${esc(l.model)}</small></span>`).join("")}</div></div>`);
  } else cards.push(`<div class="card"><h3><span class="dot ${a ? "warn" : "bad"}"></span>Agent</h3><div class="down">${a ? "running, but too old to report status — restart it" : "agent server down"}</div></div>`);

  // people
  const people = {};
  const P = (u) => (people[u] ||= { user: u, render: [], agent: [] });
  ((w && w.clients) || []).forEach((c) => P(c.user).render.push(c));
  ((a && a.connections) || []).forEach((c) => P(c.user).agent.push(c));
  const now = (w && w.now) || Date.now() / 1000;
  const rows = Object.values(people).sort((x, y) => x.user.localeCompare(y.user)).map((p) => {
    const r = p.render.map((c) => {
      const kind = c.in_xr ? '<span class="tag ok">in XR</span>' : `<span class="tag">${esc(c.client === "page" ? (/OculusBrowser|Quest/.test(c.agent) ? "Quest browser" : "browser") : c.client)}</span>`;
      return `<div>${kind}${c.state === "refused" ? '<span class="tag bad">refused (private)</span>' : ""}${c.holder ? '<span class="tag info">holds space</span>' : ""}<span class="sub">${esc(c.cid)} · ${fmtDur(now - c.since)}${c.presence ? ` · seen ${fmtDur(now - c.presence)} ago` : ""}</span></div>`;
    }).join("");
    const ag = p.agent.map((c) => `<div><span class="tag ${c.kind === "voice" ? "info" : ""}">${esc(c.kind)}</span>${c.in_shell ? `<span class="tag">${c.bumped ? "shell (bumped)" : "shell"}</span>` : ""}${c.speech ? `<span class="tag">${esc(c.speech)}</span>` : ""}${c.permitted === false ? '<span class="tag bad">not permitted</span>' : ""}</div>`).join("");
    const standing = p.render.map((c) => c.standing).find(Boolean);
    return `<tr><td class="user">${esc(p.user)}${standing ? `<div class="sub">on ${esc(standing)}</div>` : ""}</td><td>${r || '<span class="sub">—</span>'}</td><td>${ag || '<span class="sub">—</span>'}</td></tr>`;
  });
  const noClients = w && w.clients === null;
  cards.push(`<div class="card wide"><h3>People<span class="right">${Object.keys(people).length} signed in</span></h3>
    ${rows.length ? `<table><tr><th>user</th><th>render clients (world)</th><th>conversation clients (agent)</th></tr>${rows.join("")}</table>` : `<div class="down">${noClients ? "world server too old to list clients — restart it" : "nobody connected"}</div>`}</div>`);

  // links
  const tn = st.tailnet, users = st.users && st.users.length ? st.users : ["daniel"];
  if (tn && tn.host) {
    const base = tailnetWorld();
    cards.push(`<div class="card"><h3>Headset links<span class="right">${esc(tn.host)}</span></h3><div class="links">
      ${base ? users.map((u) => `<div><a href="${base}/?user=${encodeURIComponent(u)}" target="_blank">${esc(base)}/?user=${esc(u)}</a></div>`).join("") : '<div class="down">the world server isn\'t published on the tailnet — run the Tailscale serve service</div>'}
      </div></div>`);
  }

  // keys (§9): set or not, last four; values never reach the page
  if (KEYSTAT) {
    cards.push(`<div class="card"><h3>API keys<span class="right"><button class="small" data-keys>manage…</button></span></h3><div class="keys-sum">
      ${KEYSTAT.keys.map((k) => `<div><span class="dot ${k.set ? (k.shadowed ? "warn" : "ok") : ""}"></span> ${esc(k.label)}
        <span class="mono sub">${k.set ? "…" + esc(k.last4.replace(/^…/, "")) : "not set"}${k.shadowed ? " · shell overrides .env" : ""}</span></div>`).join("")}
      ${KEYSTAT.mode && KEYSTAT.mode !== "0o600" ? `<div class="sub warn">.env is readable by other accounts (${esc(KEYSTAT.mode)}); saving a key makes it owner-only.</div>` : ""}
      </div></div>`);
  }

  // this machine's code against origin/main (install.md §4)
  if (CODE) {
    const c = CODE, onMain = c.branch === c.follows;
    const line = c.error ? `<span class="warn">cannot reach origin: ${esc(c.error)}</span>`
      : !onMain ? `on <span class="mono">${esc(c.branch)}</span>: update follows ${esc(c.follows)} only`
      : c.behind ? `<span class="warn">${c.behind} new commit${c.behind > 1 ? "s" : ""}</span> on origin/${esc(c.follows)}`
      : `up to date with origin/${esc(c.follows)}`;
    const can = onMain && c.behind > 0 && !c.dirty && !c.ahead && !c.error;
    cards.push(`<div class="card"><h3><span class="dot ${c.error ? "warn" : can ? "warn" : "ok"}"></span>Code<span class="right">
        <button class="small ghost" data-code-check title="fetch origin and compare">check</button>
        <button class="small ${can ? "primary" : ""}" data-code-update ${can ? "" : "disabled"} title="python -m conjure.update in a terminal tab: pull, reinstall what changed, say what to restart">update…</button></span></h3>
      <div class="mono">${esc(c.branch)} @ ${esc(c.commit)}${c.dirty ? ' <span class="warn">· local changes</span>' : ""}${onMain && c.ahead ? ` <span class="warn">· ${c.ahead} not on origin</span>` : ""}</div>
      <div class="sub">${line}</div></div>`);
  }

  // processes
  const pr = S.procs.map((p) => `<tr><td><span class="dot ${p.running ? "ok" : p.exit_code ? "bad" : ""}"></span> <a href="#" data-tab="${esc(p.id)}" style="color:inherit">${esc(p.title)}</a></td><td class="mono">${p.running ? "up " + upFor(p.started) : "exit " + p.exit_code}</td><td class="mono sub">${esc(p.command)}</td></tr>`).join("");
  cards.push(`<div class="card wide"><h3>Processes<span class="right">${S.procs.filter((p) => p.running).length} running</span></h3>${pr ? `<table>${pr}</table>` : '<div class="down">nothing started yet — press ▶ on a profile</div>'}</div>`);

  $("#overview").innerHTML = cards.join("");
}

// ------------------------------------------------------------------ terminals
function ensureTerm(id) {
  if (terms.has(id)) return terms.get(id);
  const pane = document.createElement("div");
  pane.className = "pane"; pane.id = "term-" + id;          // never "pane-": that prefix is the fixed tabs'
  pane.innerHTML = `<div class="termbar"><span class="cmd"></span><span class="meta"></span>
    <input class="search" type="search" placeholder="find…">
    <button class="small" data-act="restart" data-id="${esc(id)}">restart</button>
    <button class="small danger" data-act="stop" data-id="${esc(id)}">stop</button></div><div class="term"></div>`;
  $("#panes").appendChild(pane);
  const term = new Terminal({
    fontFamily: 'ui-monospace, "SF Mono", Menlo, monospace', fontSize: 12.5, scrollback: 20000, cursorBlink: true,
    allowProposedApi: true, macOptionIsMeta: true,
    theme: { background: "#0b0c0f", foreground: "#d7dbe2", cursor: "#e0a85a", selectionBackground: "#3a4250" },
  });
  const fit = new FitAddon.FitAddon(), search = new SearchAddon.SearchAddon();
  term.loadAddon(fit); term.loadAddon(search);
  term.open($(".term", pane));
  const t = { term, fit, search, pane, ws: null, id };
  term.onData((d) => t.ws && t.ws.readyState === 1 && t.ws.send(JSON.stringify({ t: "i", d })));
  term.onResize(({ rows, cols }) => t.ws && t.ws.readyState === 1 && t.ws.send(JSON.stringify({ t: "r", rows, cols })));
  const s = $(".search", pane);
  s.addEventListener("keydown", (e) => { if (e.key === "Enter") (e.shiftKey ? search.findPrevious : search.findNext).call(search, s.value); if (e.key === "Escape") { s.value = ""; term.focus(); } });
  terms.set(id, t);
  connectTerm(t);
  renderTermbars();
  return t;
}
function connectTerm(t) {
  const ws = new WebSocket(wsURL("/api/term/" + encodeURIComponent(t.id)));
  ws.binaryType = "arraybuffer";
  ws.onopen = () => { t.term.reset(); try { t.fit.fit(); } catch {} ws.send(JSON.stringify({ t: "r", rows: t.term.rows, cols: t.term.cols })); };
  ws.onmessage = (ev) => t.term.write(new Uint8Array(ev.data));
  ws.onclose = (ev) => { if (t.ws === ws && terms.has(t.id) && ev.code !== 4404) setTimeout(() => terms.has(t.id) && connectTerm(t), 1500); };
  t.ws = ws;
}
// ------------------------------------------------------------------ code / update (install.md §4)
let CODE = null;
const refreshCode = (fetch = true) => api("GET", `/api/update?fetch=${fetch}`).then((r) => { CODE = r; renderOverview(); }).catch(() => {});
document.addEventListener("click", async (e) => {
  if (e.target.closest("[data-code-check]")) { e.preventDefault(); e.target.disabled = true; await refreshCode(true); return; }
  const b = e.target.closest("[data-code-update]");
  if (!b) return;
  e.preventDefault();
  if (!confirm(`Update this machine to origin/${CODE.follows}?\n\nIt pulls ${CODE.behind} commit(s), reinstalls packages if their lock changed, and says which services to restart. Nothing is restarted for you.`)) return;
  b.disabled = true;
  try {
    const r = await api("POST", "/api/jobs", { job: "update" });
    setTimeout(() => window.showTab?.(r.proc.id), 200);
  } catch (err) { alert(err.message); }
});

// ------------------------------------------------------------------ API keys (spec §9)
let KEYSTAT = null;
const refreshKeys = () => api("GET", "/api/keys").then((r) => { KEYSTAT = r; renderOverview(); }).catch(() => {});
function keysDialog() {
  const row = (k) => `<div class="key-row" data-key="${esc(k.name)}">
      <div class="key-head"><b>${esc(k.label)}</b> <span class="mono sub">${esc(k.name)}</span>
        <span class="right sub" data-state>${k.set ? `set · …${esc(k.last4.replace(/^…/, ""))}` : "not set"}</span></div>
      <div class="sub">used by ${k.used_by.map(esc).join(", ")} (read at start)${k.shadowed ? ' · <span class="warn">the shell ops was started from exports it, which overrides .env: unset it there</span>' : ""}</div>
      <div class="key-edit"><input type="password" autocomplete="off" spellcheck="false" placeholder="paste a new key" data-v>
        <button type="button" class="small" data-t title="one read-only call to the provider: the typed key, or the saved one">test</button>
        <button type="button" class="small primary" data-s>save</button>
        <button type="button" class="small ghost danger" data-c ${k.set ? "" : "disabled"}>clear</button></div>
      <div class="sub" data-msg></div></div>`;
  const d = openDialog(`<div class="dlg-head"><h3>API keys</h3><p>Kept in the repo's <span class="mono">.env</span> (git-ignored), written owner-only.
      A value goes in and never comes back out to this page. A process reads its keys when it starts, so a change takes a restart.</p></div>
    <div class="dlg-body" data-rows>${KEYSTAT.keys.map(row).join("")}</div>
    <div class="dlg-foot"><span class="dlg-err err"></span><span class="spacer"></span><button type="button" data-cancel>Close</button></div>`, async () => {});
  d.addEventListener("close", refreshKeys, { once: true });
  d.querySelectorAll(".key-row").forEach((el) => {
    const name = el.dataset.key, v = $("[data-v]", el), msg = $("[data-msg]", el);
    v.addEventListener("keydown", (e) => { if (e.key === "Enter") { e.preventDefault(); $("[data-s]", el).click(); } });
    const busy = (b) => el.querySelectorAll("button").forEach((x) => (x.disabled = b));
    $("[data-t]", el).onclick = async () => {
      busy(true); msg.textContent = `asking the provider about the ${v.value ? "typed" : "saved"} key…`;
      try { const { result: r } = await api("POST", `/api/keys/${name}/test`, { value: v.value || null }); msg.innerHTML = `<span class="${r.ok ? "ok" : "err"}">${esc(r.message)}</span>`; }
      catch (err) { msg.innerHTML = `<span class="err">${esc(err.message)}</span>`; }
      busy(false); $("[data-c]", el).disabled = !KEYSTAT.keys.find((x) => x.name === name).set;
    };
    const save = async (value) => {
      busy(true);
      try {
        const r = await api("POST", `/api/keys/${name}`, { value });
        KEYSTAT = { ...KEYSTAT, keys: r.keys, mode: r.mode };
        const k = r.keys.find((x) => x.name === name);
        $("[data-state]", el).textContent = k.set ? `set · …${k.last4.replace(/^…/, "")}` : "not set";
        v.value = "";
        const procs = r.restart || [];
        msg.innerHTML = `${value ? "Saved." : "Cleared."} ${procs.length ? `Running with the old one: ${procs.map((p) => esc(p.title)).join(", ")}. <button type="button" class="small" data-r>restart ${procs.length === 1 ? "it" : "them"}</button>` : "Nothing running uses it."}`;
        $("[data-r]", el)?.addEventListener("click", async (e) => {
          e.target.disabled = true;
          for (const p of procs) await api("POST", `/api/procs/${encodeURIComponent(p.id)}/restart`).catch(() => {});
          msg.textContent = `Restarted ${procs.map((p) => p.title).join(", ")}.`;
        });
      } catch (err) { msg.innerHTML = `<span class="err">${esc(err.message)}</span>`; }
      busy(false); $("[data-c]", el).disabled = !KEYSTAT.keys.find((x) => x.name === name).set;
    };
    $("[data-s]", el).onclick = () => { if (!v.value.trim()) { msg.textContent = "paste a key first"; return; } save(v.value.trim()); };
    $("[data-c]", el).onclick = () => { if (confirm(`Remove ${name} from .env?`)) save(null); };
  });
}
document.addEventListener("click", (e) => { if (e.target.closest("[data-keys]")) { e.preventDefault(); keysDialog(); } });

// ------------------------------------------------------------------ the world tab (spec §8)
// The world server's own page, embedded: whatever world is live, seen from a desktop browser. Loaded from the
// world server's tailnet address (https, so the microphone works and an https ops page may frame it), never
// proxied through ops: the client is dozens of scripts, a websocket and audio, and ops forwards named routes
// only. Unloaded when the tab is left, unless "keep connected" — a hidden page still holds a socket (a client
// in the overview, a presence in the room) and still renders.
function tailnetWorld() {
  const tn = (S.status || {}).tailnet;
  if (!tn || !tn.host) return null;
  const port = (S.status.urls?.world || "").match(/:(\d+)\/?$/)?.[1] || "8080";
  const hit = Object.entries(tn.serves || {}).find(([, v]) => new RegExp(`:${port}/?$`).test(v));
  return hit ? `https://${tn.host}${hit[0] === "443" ? "" : ":" + hit[0]}` : null;
}
function worldBase() {
  const tn = tailnetWorld();
  if (tn) return tn;
  // No tailnet publication: the world server's own address works only from this machine, over http.
  const local = (S.status || {}).urls?.world;
  return local && location.protocol === "http:" && /^(localhost|127\.0\.0\.1)$/.test(location.hostname) ? local : null;
}
// Its tab id starts with "@", which no process id can (service names start with a letter or digit): as
// "world" it was the world SERVER's id too, and clicking world:default opened this pane instead of its terminal.
const WORLD_TAB = "@world";
const W_KEEP = "ops.world.keep", W_USER = "ops.world.user";
let worldSrc = "";
function worldURL() {
  const base = worldBase(), user = localStorage.getItem(W_USER) || localStorage.getItem("ops.user") || "daniel";
  return base ? `${base}/?user=${encodeURIComponent(user)}` : "";
}
function renderWorldBar() {
  const users = (S.status || {}).users?.length ? S.status.users : ["daniel"];
  const user = localStorage.getItem(W_USER) || localStorage.getItem("ops.user") || "daniel";
  const live = ((S.status || {}).world || {}).state || {}, url = worldURL();
  const html = `<span class="sub">as</span> <select id="w-user">${[...new Set([user, ...users])].map((u) => `<option ${u === user ? "selected" : ""}>${esc(u)}</option>`).join("")}</select>
    <span class="sub">live: <b>${esc(live.world || "?")}</b>${live.space ? ` · space ${esc(live.space)}` : ""}</span>
    <span class="grow"></span>
    <label class="sub" title="stay in the world while another tab is shown"><input type="checkbox" id="w-keep" ${localStorage.getItem(W_KEEP) === "1" ? "checked" : ""}> keep connected</label>
    <button class="small" id="w-live" title="make another world the live one — every client moves to it">make live…</button>
    <button class="small" id="w-reload" title="reload the world page">↻</button>
    ${url ? `<a class="button small" href="${esc(url)}" target="_blank" rel="noopener" title="open it in its own browser tab">pop out ↗</a>` : ""}`;
  const bar = $("#world-bar");
  if (bar.dataset.k === html) return;
  bar.dataset.k = html; bar.innerHTML = html;
  $("#w-user").onchange = (e) => { localStorage.setItem(W_USER, e.target.value); loadWorld(true); };
  $("#w-keep").onchange = (e) => localStorage.setItem(W_KEEP, e.target.checked ? "1" : "0");
  $("#w-reload").onclick = () => loadWorld(true);
  $("#w-live").onclick = () => makeLive(user);
}

// "Make live" (spec §8.1): pick any of a user's worlds and switch the server to it. Every client moves with it,
// the headset included, so the dialog says who is connected before anything happens.
async function makeLive(user) {
  const users = (S.status || {}).users?.length ? S.status.users : ["daniel"];
  let picked = user;
  const d = openDialog(`<div class="dlg-head"><h3>Make a world live</h3><p>There is one live world, and everyone connected is in it.</p></div>
    <div class="dlg-body">
      <div class="field"><label>Whose worlds</label><select name="user">${[...new Set([user, ...users])].map((u) => `<option ${u === user ? "selected" : ""}>${esc(u)}</option>`).join("")}</select></div>
      <div class="live-list" data-list>loading…</div>
      <div class="live-who" data-who></div>
    </div>
    <div class="dlg-foot"><span class="dlg-err err"></span><span class="spacer"></span><button type="button" data-cancel>Cancel</button><button type="submit" class="primary" data-go disabled>Make it live</button></div>`,
    async (f) => {
      const v = f.querySelector("input[name=w]:checked")?.value;
      if (!v) throw new Error("pick a world");
      const [scope, session, world] = JSON.parse(v);
      const r = await api("POST", "/api/world/admin/live", { scope, session, world });
      toast(r.unchanged ? "that world was already live" : `live now: ${r.live.world}`);
    });
  const who = () => {
    const cl = (((S.status || {}).world || {}).clients || []).filter((c) => c.state === "joined");
    const by = {};
    cl.forEach((c) => (by[c.user] ||= []).push(c.in_xr ? "in XR" : /OculusBrowser|Quest/.test(c.agent || "") ? "Quest browser" : "browser"));
    const live = ((S.status || {}).world || {}).state || {};
    $("[data-who]", d).innerHTML = cl.length
      ? `<b>Moves with it:</b> ${Object.entries(by).map(([u, ks]) => `${esc(u)} (${ks.map(esc).join(", ")})`).join(" · ")}, now in <b>${esc(live.world || "?")}</b>.`
      : `Nobody is connected to the live world (${esc(live.world || "?")}).`;
  };
  const list = async () => {
    const el = $("[data-list]", d);
    el.textContent = "loading…"; $("[data-go]", d).disabled = true;
    try {
      const r = await api("GET", `/api/world/admin/places?user=${encodeURIComponent(picked)}`);
      if (!r.agents.length) { el.innerHTML = `<div class="sub">${esc(picked)} has no worlds.</div>`; return; }
      el.innerHTML = r.agents.map((a) => `<div class="live-agent">${esc(a.agent)}</div>${a.sessions.map((sn) => `
        <div class="live-sess"><span>${esc(sn.title)}</span>${sn.public ? "" : ' <span class="tag">private</span>'}${sn.live ? ' <span class="tag ok">live session</span>' : ""}</div>
        ${sn.worlds.map((w) => `<label class="live-world"><input type="radio" name="w" value='${esc(JSON.stringify([a.scope, sn.id, w.id]))}' ${w.live ? "disabled" : ""}>
          ${esc(w.name)}${w.live ? ' <span class="tag ok">live</span>' : ""}</label>`).join("") || '<div class="sub live-world">no worlds</div>'}`).join("")}`).join("");
      el.querySelectorAll("input[name=w]").forEach((i) => i.onchange = () => { $("[data-go]", d).disabled = false; });
    } catch (err) { el.innerHTML = `<span class="err">${esc(err.message)}</span>`; }
  };
  $("select[name=user]", d).onchange = (e) => { picked = e.target.value; list(); };
  who(); list();
}
function loadWorld(force) {
  renderWorldBar();
  const url = worldURL(), fr = $("#world-frame"), msg = $("#world-msg");
  msg.textContent = url ? "" : (location.protocol === "https:"
    ? "The world server isn't published on the tailnet, so this https page cannot frame it. Start the Tailscale serve service."
    : "The world server's address isn't known yet.");
  msg.style.display = url ? "none" : "";
  if (!url) { fr.removeAttribute("src"); worldSrc = ""; return; }
  if (force || worldSrc !== url) { worldSrc = url; fr.src = url; }
}
function leaveWorld() {
  if (localStorage.getItem(W_KEEP) === "1") return;
  $("#world-frame").removeAttribute("src"); worldSrc = "";
}

// Panes that are not processes. The Assets tab is its own module (assets.js), loaded after this script.
const FIXED_TABS = new Set(["overview", "assets", WORLD_TAB]);
function showTab(id) {
  if (activeTab === "assets" && id !== "assets") window.OpsAssets?.deactivate();
  if (activeTab === WORLD_TAB && id !== WORLD_TAB) leaveWorld();
  activeTab = id;
  document.querySelectorAll(".pane").forEach((p) => p.classList.remove("active"));
  if (id === WORLD_TAB) { $("#pane-world").classList.add("active"); if (location.hash !== "#world") history.replaceState(null, "", "#world"); loadWorld(false); setTimeout(() => $("#world-frame").focus(), 50); }
  else if (id === "overview") { $("#pane-overview").classList.add("active"); if (location.hash) history.replaceState(null, "", location.pathname); }
  else if (id === "assets") { $("#pane-assets").classList.add("active"); window.OpsAssets?.activate(); }
  else { const t = ensureTerm(id); t.pane.classList.add("active"); requestAnimationFrame(() => { try { t.fit.fit(); } catch {} t.term.focus(); }); }
  renderTabs();
}
window.addEventListener("resize", () => { const t = terms.get(activeTab); if (t) try { t.fit.fit(); } catch {} });

// ------------------------------------------------------------------ actions
const startProfile = run(async (svc, prof) => {
  const { proc } = await api("POST", "/api/start", { service: svc, profile: prof });
  setTimeout(() => showTab(proc.id), 150);
});
const openCli = run(async (shell) => {
  const user = $("#cli-user").value.trim() || "daniel";
  localStorage.setItem("ops.user", user);
  const { proc } = await api("POST", "/api/cli", { user, shell });
  setTimeout(() => showTab(proc.id), 150);
});

document.addEventListener("click", (e) => {
  const close = e.target.closest("[data-close]");
  if (close) { e.stopPropagation(); run(() => api("DELETE", "/api/procs/" + encodeURIComponent(close.dataset.close)))(); return; }
  const tab = e.target.closest("[data-tab]");
  if (tab) { e.preventDefault(); showTab(tab.dataset.tab); return; }
  const b = e.target.closest("[data-act]"); if (!b) return;
  const { act, svc, prof, id } = b.dataset;
  if (act === "start") startProfile(svc, prof);
  else if (act === "stop") run(() => api("POST", `/api/procs/${encodeURIComponent(id)}/stop`))();
  else if (act === "restart") run(() => api("POST", `/api/procs/${encodeURIComponent(id)}/restart`))();
  else if (act === "edit-prof") editProfile(svc, prof);
  else if (act === "add-prof") editProfile(svc, null);
  else if (act === "edit-svc") editService(svc);
});
$("#add-service").onclick = () => editService(null);
$("#open-cli").onclick = () => openCli(false);
$("#open-shell").onclick = () => openCli(true);
$("#open-zsh").onclick = () => S.config.services.shell ? startProfile("shell", Object.keys(S.config.services.shell.profiles)[0]) : toast("no shell service", true);
$("#cli-user").value = localStorage.getItem("ops.user") || "daniel";
$("#cli-user").addEventListener("keydown", (e) => e.key === "Enter" && openCli(e.shiftKey));

// ------------------------------------------------------------------ dialogs
function openDialog(html, onSubmit, onDelete) {
  const d = $("#dlg");
  d.innerHTML = `<form method="dialog">${html}</form>`;
  const f = $("form", d);
  f.onsubmit = async (e) => {
    e.preventDefault();
    try { await onSubmit(f); d.close(); } catch (err) { $(".dlg-err", d).textContent = err.message; }
  };
  $("[data-cancel]", d).onclick = () => d.close();
  const del = $("[data-delete]", d);
  if (del) del.onclick = async () => { if (!confirm(del.dataset.confirm)) return; try { await onDelete(); d.close(); } catch (err) { $(".dlg-err", d).textContent = err.message; } };
  d.showModal();
  return d;
}
const foot = (delLabel, confirmText) => `<div class="dlg-foot">${delLabel ? `<button type="button" class="danger" data-delete data-confirm="${esc(confirmText)}">${delLabel}</button>` : ""}
  <span class="dlg-err err"></span><span class="spacer"></span><button type="button" data-cancel>Cancel</button><button type="submit" class="primary">Save</button></div>`;

async function editProfile(sn, pn) {
  const svc = S.config.services[sn];
  const pr = pn ? svc.profiles[pn] : { args: [], env: {}, autostart: false, note: "" };
  const d = openDialog(`<div class="dlg-head"><h3>${pn ? "Edit" : "New"} ${esc(svc.label || sn)} profile</h3><p class="mono">${esc(svc.module ? "python -m " + svc.module : svc.shell)}</p></div>
    <div class="dlg-body">
      <div class="grid2"><div class="field"><label>Name</label><input name="name" value="${esc(pn || "")}" required pattern="[a-z0-9][a-z0-9._\\-]*" spellcheck="false"></div>
      <div class="field"><label>Note</label><input name="note" value="${esc(pr.note)}"></div></div>
      <div class="flags" id="flagbox"><div class="flags-tools"><span class="sub">reading flags…</span></div></div>
      <div class="field"><label>Other arguments</label><input name="extra" class="mono" spellcheck="false"><div class="hint">anything the form doesn't cover, as you'd type it</div></div>
      <div class="field"><label>Environment</label><textarea name="env" rows="2" placeholder="KEY=value, one per line" spellcheck="false">${esc(Object.entries(pr.env || {}).map(([k, v]) => `${k}=${v}`).join("\n"))}</textarea></div>
      <label style="display:flex;gap:8px;align-items:center"><input type="checkbox" name="autostart" ${pr.autostart ? "checked" : ""}> start when ops starts</label>
      <div class="preview" id="preview"></div>
    </div>${foot(pn ? "Delete profile" : "", `Delete the ${sn} profile "${pn}"?`)}`,
    async (f) => {
      const env = {};
      f.env.value.split("\n").map((l) => l.trim()).filter(Boolean).forEach((l) => { const i = l.indexOf("="); if (i < 1) throw new Error(`bad env line: ${l}`); env[l.slice(0, i)] = l.slice(i + 1); });
      await api("PUT", `/api/services/${encodeURIComponent(sn)}/profiles/${encodeURIComponent(f.name.value.trim())}`,
        { spec: { args: collect(), env, autostart: f.autostart.checked, note: f.note.value }, rename_from: pn });
      toast("saved");
    },
    () => api("DELETE", `/api/services/${encodeURIComponent(sn)}/profiles/${encodeURIComponent(pn)}`));
  const f = $("form", d), box = $("#flagbox", d);
  let flags = [];
  const collect = () => {
    const out = [];
    flags.forEach((fl) => {
      const el = f.querySelector(`[data-dest="${fl.dest}"]`); if (!el) return;
      if (isSwitch(fl)) { if (el.checked) out.push(fl.flags[fl.flags.length - 1]); }
      else if (el.value !== "") out.push(fl.flags[fl.flags.length - 1], el.value);
    });
    return out.concat(splitArgs(f.extra.value));
  };
  const preview = () => {
    $("#preview", d).textContent = (svc.module ? `python -m ${svc.module} ` : svc.shell + " ") + joinArgs(collect());
    flags.forEach((fl) => { const el = f.querySelector(`[data-dest="${fl.dest}"]`); if (el) el.closest(".flag").classList.toggle("set", isSwitch(fl) ? el.checked : el.value !== ""); });
  };
  f.addEventListener("input", preview); f.addEventListener("change", preview);
  let info = { flags: [] };
  try { info = await (await fetch(`/api/flags/${encodeURIComponent(sn)}`)).json(); } catch {}
  flags = info.flags || [];
  const { values, extra } = parseArgs(pr.args, flags);
  f.extra.value = joinArgs(extra);
  if (!flags.length) { box.innerHTML = `<div class="flags-tools"><span class="sub">${esc(info.error || (svc.module ? "this module takes no flags" : "a shell command — put its arguments below"))}</span></div>`; preview(); return; }
  const groups = {};
  flags.forEach((fl) => (groups[fl.group || "general"] ||= []).push(fl));
  const ctl = (fl) => {
    const val = values[fl.dest];
    if (isSwitch(fl)) return `<label style="display:flex;gap:6px;align-items:center"><input type="checkbox" data-dest="${fl.dest}" ${val ? "checked" : ""}><span class="sub">${fl.kind === "_StoreFalseAction" ? "turns it off" : "on"}</span></label>`;
    if (fl.choices) return `<select data-dest="${fl.dest}"><option value="">default (${esc(fl.default)})</option>${fl.choices.map((c) => `<option ${val && val.v === c ? "selected" : ""}>${esc(c)}</option>`).join("")}</select>`;
    return `<input type="text" class="mono" data-dest="${fl.dest}" value="${esc(val ? val.v : "")}" placeholder="${esc(fl.default ?? fl.metavar ?? "")}" spellcheck="false">`;
  };
  box.innerHTML = `<div class="flags-tools"><input type="search" placeholder="filter ${flags.length} flags…" id="flagfilter"><label><input type="checkbox" id="onlyset"> only set</label></div>` +
    Object.entries(groups).map(([g, fls]) => `<details class="flag-group" ${Object.keys(groups).length < 3 || fls.some((fl) => values[fl.dest]) ? "open" : ""}><summary>${esc(g)} · ${fls.length}</summary>
      ${fls.map((fl) => `<div class="flag" data-text="${esc((fl.flags.join(" ") + " " + fl.help).toLowerCase())}"><div class="fname">${esc(fl.flags[fl.flags.length - 1])}</div>
        <div><div class="fctl">${ctl(fl)}</div>${fl.help ? `<div class="fhelp">${esc(fl.help)}</div>` : ""}</div></div>`).join("")}</details>`).join("");
  const filt = () => {
    const q = $("#flagfilter", d).value.toLowerCase(), only = $("#onlyset", d).checked;
    d.querySelectorAll(".flag").forEach((el) => (el.style.display = (!q || el.dataset.text.includes(q)) && (!only || el.classList.contains("set")) ? "" : "none"));
    if (q || only) d.querySelectorAll(".flag-group").forEach((g) => (g.open = true));
  };
  $("#flagfilter", d).addEventListener("input", filt); $("#onlyset", d).addEventListener("change", filt);
  preview();
}

function editService(sn) {
  const svc = sn ? S.config.services[sn] : { label: "", shell: "", single: false };
  openDialog(`<div class="dlg-head"><h3>${sn ? "Edit service" : "New service"}</h3><p>Something ops can run: a Python module (its flags become the profile form) or a shell command.</p></div>
    <div class="dlg-body">
      <div class="grid2"><div class="field"><label>Name</label><input name="name" value="${esc(sn || "")}" ${sn ? "readonly" : ""} required pattern="[a-z0-9][a-z0-9._\\-]*" spellcheck="false"></div>
      <div class="field"><label>Label</label><input name="label" value="${esc(svc.label)}"></div></div>
      <div class="grid2"><div class="field"><label>Python module</label><input name="module" class="mono" value="${esc(svc.module || "")}" placeholder="conjure.something" spellcheck="false"><div class="hint">run as python -m &lt;module&gt;</div></div>
      <div class="field"><label>…or shell command</label><input name="shell" class="mono" value="${esc(svc.shell || "")}" placeholder="scripts/thing.sh" spellcheck="false"><div class="hint">run by zsh (else bash) in the checkout, venv on PATH</div></div></div>
      <label style="display:flex;gap:8px;align-items:center"><input type="checkbox" name="single" ${svc.single ? "checked" : ""}> one at a time (starting another profile swaps it — e.g. it owns a port)</label>
    </div>${foot(sn ? "Delete service" : "", `Delete the service "${sn}" and all its profiles?`)}`,
    async (f) => {
      const spec = { label: f.label.value, single: f.single.checked };
      if (f.module.value.trim()) spec.module = f.module.value.trim(); else spec.shell = f.shell.value.trim();
      await api("PUT", `/api/services/${encodeURIComponent(f.name.value.trim())}`, { spec });
      toast("saved");
    },
    () => api("DELETE", `/api/services/${encodeURIComponent(sn)}`));
}

// ------------------------------------------------------------------ boot
setInterval(() => { renderTermbars(); }, 1000);
connectEvents();
refreshKeys();
refreshCode(false);                                 // from what is already fetched; "check" fetches
setInterval(() => refreshCode(true), 30 * 60 * 1000);
// A link to #assets or #assets/<id> opens the Assets tab — once its module has loaded.
const openFromHash = () => { if (location.hash.startsWith("#assets")) showTab("assets"); else if (location.hash === "#world") showTab(WORLD_TAB); };
if (window.OpsAssets) openFromHash(); else document.addEventListener("ops-assets-ready", openFromHash, { once: true });
window.addEventListener("hashchange", openFromHash);
