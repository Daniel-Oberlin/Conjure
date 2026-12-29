// The ops Assets tab (docs/specs/ops.md §7): the whole catalog, every owner at once — browse, curate, delete
// (behind a snapshot), add. Everything comes from the world server through ops' /api/world/ forwarder.
import { ClipViewer, ModelViewer, SkyViewer, SplatViewer, renderThumb } from "./assets3d.js";
import { ThumbQueue, priorityOrder, readAhead } from "./thumbqueue.js";

const $ = (s, el = document) => el.querySelector(s);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const W = (p) => "/api/world/" + p;
const bytesURL = (id) => W("assets/" + encodeURIComponent(id));
const THUMB = new Set(["image", "skybox", "grounded_skybox", "photo"]);
const LISTY = new Set(["audio", "set"]);                         // no picture to show: a list reads better
const RENDERED = new Set(["model", "animation"]);                  // pictured by this page, kept by the server (§7.4)
const SKY = new Set(["skybox", "grounded_skybox"]);
// What a rendered thumbnail looks like. Bump it when that changes (framing, colours, which frame of a clip):
// the server keeps one file per asset per revision, so every thumbnail redraws on next look.
const THUMB_REV = 1;
const GLYPH = { model: "◇", animation: "≋", audio: "♪", set: "▦", image: "▣", skybox: "◯", grounded_skybox: "◒", photo: "▣" };
const PAGE = 200;

const KINDS = ["image", "photo", "skybox", "grounded_skybox", "model", "animation", "audio", "set"];
const st = { full: false, source: "", kind: "", owner: "", q: "", sort: "recent", favorite: false, retired: false, view: "auto",
             rows: [], total: 0, facets: null, sel: null, wide: false, error: "", multi: new Set(), anchor: null };
const isSel = (id) => st.sel === id || st.multi.has(id);
let root = null, viewer = null, reqSeq = 0, detailSeq = 0;

async function get(path, init) {
  const r = await fetch(path, init);
  if (r.status === 401) { location.href = "/login"; throw new Error("signed out"); }
  const j = await r.json().catch(() => ({ ok: false, error: r.statusText }));
  if (!r.ok || j.ok === false) throw new Error(j.error || j.detail || r.statusText);
  return j;
}
const post = (path, body) => get(path, { method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify(body || {}) });

// ------------------------------------------------------------------------------------------ formatting
const short = (scope) => (scope || "?").replace("/agents/", "/");
const fmtSec = (s) => (s == null ? "" : s < 10 ? s.toFixed(1) + " s" : Math.round(s) + " s");
const fmtBytes = (n) => (n == null ? "" : n < 1024 ? n + " B" : n < 1 << 20 ? (n / 1024).toFixed(0) + " KB" : (n / (1 << 20)).toFixed(1) + " MB");
function fmtAgo(t) {
  if (!t) return "never";
  const s = Date.now() / 1000 - t;
  if (s < 3600) return Math.max(1, Math.round(s / 60)) + " min ago";
  if (s < 86400) return Math.round(s / 3600) + " h ago";
  if (s < 86400 * 60) return Math.round(s / 86400) + " d ago";
  return new Date(t * 1000).toISOString().slice(0, 10);
}
function facts(r) {                                  // the one line under a name
  const a = r.attrs || {};
  switch (r.kind) {
    case "animation": return [fmtSec(a.duration_s), a.clip_kind, a.activity_deg_s != null ? Math.round(a.activity_deg_s) + "°/s" : "", a.rig_sig || "no rig sig"].filter(Boolean).join(" · ");
    case "audio": return [fmtSec(a.duration_s), a.role].filter(Boolean).join(" · ");
    case "model": return [a.rigged ? "rigged" : "",
                          a.splats ? a.splats.toLocaleString() + " splats" : a.tris ? a.tris.toLocaleString() + " tris" : "",
                          a.rig_sig].filter(Boolean).join(" · ");
    case "set": return `${r.links} links`;
    default: return r.width ? `${r.width}×${r.height}${r.transparent ? " · alpha" : ""}` : "";
  }
}
function badges(r) {
  const a = r.attrs || {}, out = [];
  if (r.favorite) out.push('<span class="tag warn" title="favorite">★</span>');
  if (a.real_person) out.push('<span class="tag bad" title="a real person: private use only">real person</span>');
  if (!r.public) out.push('<span class="tag">private</span>');
  if (r.voiced) out.push('<span class="tag info">voice</span>');
  if (a.retargeted_from) out.push('<span class="tag">retarget</span>');
  if (r.superseded_by) out.push('<span class="tag">retired</span>');
  return out.join("");
}

// ------------------------------------------------------------------------------------------- shell
function build() {
  root = $("#pane-assets");
  root.innerHTML = `
    <div class="as-bar">
      <input type="search" id="as-q" placeholder="search label, prompt, tags, notes, id…" spellcheck="false">
      <select id="as-as" title="search the whole catalog, or run the director's own search as one agent would: its staged match and confidence tier"></select>
      <select id="as-owner" title="owner"></select>
      <select id="as-sort" title="order">
        <option value="recent">newest</option><option value="used">last used</option><option value="uses">most used</option>
        <option value="label">name</option><option value="kind">kind</option></select>
      <label title="favorites only"><input type="checkbox" id="as-fav"> ★</label>
      <label title="show retired (superseded) rows instead of live ones"><input type="checkbox" id="as-retired"> retired</label>
      <span class="as-views"><button class="small ghost" data-view="grid" title="grid">▦</button><button class="small ghost" data-view="list" title="list">☰</button></span>
      <span id="as-count" class="sub"></span>
      <span class="as-tools">
        <button class="small" data-src="pp" title="the Poly Pizza collection folder: models not imported yet, with an import button">Poly Pizza</button>
        <button class="small" data-panel="add" title="import files from this computer">＋ add</button>
        <button class="small ghost" data-panel="tools" title="clean-up (gc) and catalog jobs">⚙</button>
      </span>
    </div>
    <div class="as-kinds" id="as-kinds"></div>
    <div class="as-body">
      <div class="as-results" id="as-results"></div>
      <aside class="as-detail" id="as-detail"><div class="as-empty">Pick an asset to see it in full.</div></aside>
    </div>`;
  let deb;
  $("#as-q").addEventListener("input", (e) => { clearTimeout(deb); deb = setTimeout(() => { st.q = e.target.value; reload(); }, 200); });
  $("#as-owner").onchange = (e) => { st.owner = e.target.value; reload(); };
  $("#as-as").onchange = (e) => { st.asScope = e.target.value; root.classList.toggle("director", !!st.asScope); reload(); };
  $("#as-sort").onchange = (e) => { st.sort = e.target.value; reload(); };
  $("#as-fav").onchange = (e) => { st.favorite = e.target.checked; reload(); };
  $("#as-retired").onchange = (e) => { st.retired = e.target.checked; reload(); };
  root.addEventListener("click", (e) => {
    const src = e.target.closest("[data-src]"); if (src) { setSource(st.source === src.dataset.src ? "" : src.dataset.src); return; }
    const pnl = e.target.closest("[data-panel]"); if (pnl) { showPanel(pnl.dataset.panel); return; }
    const v = e.target.closest("[data-view]"); if (v) { st.view = v.dataset.view; syncHash(); renderResults(); return; }
    const k = e.target.closest("[data-kind]"); if (k) { st.kind = k.dataset.kind; reload(); return; }
    const more = e.target.closest("[data-more]"); if (more) { load(true); return; }
    const a = e.target.closest("[data-asset]");
    if (a && st.source !== "pp" && (e.metaKey || e.ctrlKey || e.shiftKey) && a.closest("#as-results")) { e.preventDefault(); pickMore(a.dataset.asset, e.shiftKey); return; }
    if (a) { e.preventDefault(); if (st.multi.size) { st.multi.clear(); } select(a.dataset.asset); return; }
    if (e.target.closest("[data-wide]")) setWide(!st.wide);
  });
  root.addEventListener("dblclick", (e) => {
    if (e.target.closest(".as-clipbar, .as-figbar, select, input, button, a[href]:not([data-asset])")) return;
    const a = e.target.closest("#as-results [data-asset]");
    if (a) { e.preventDefault(); if (a.dataset.asset !== st.sel) select(a.dataset.asset); setFull(true); return; }
    if (e.target.closest("#as-preview") && st.sel) { e.preventDefault(); setFull(!st.full); }
  });
  // Image events do not bubble; capture does. A stored thumbnail that has gone (the cache was cleared) is
  // drawn again.
  root.addEventListener("load", (e) => { if (e.target.dataset?.render) e.target.classList.add("ok"); }, true);
  root.addEventListener("error", (e) => {
    const id = e.target.dataset?.render, row = id && st.rows.find((r) => r.id === id);
    if (row?.thumb) { row.thumb = false; tq.release(id); e.target.removeAttribute("src"); replan(); }
  }, true);
  // Files dropped on the results open the add panel with them.
  $("#as-results").addEventListener("dragover", (e) => { if (e.dataTransfer?.types?.includes("Files")) { e.preventDefault(); root.classList.add("drop"); } });
  $("#as-results").addEventListener("dragleave", () => root.classList.remove("drop"));
  $("#as-results").addEventListener("drop", async (e) => {
    if (!e.dataTransfer?.files?.length) return;
    e.preventDefault(); root.classList.remove("drop");
    const { files, folders } = await splitDrop(e.dataTransfer);
    showPanel("add", files, folders);
  });
  $("#as-results").addEventListener("scroll", replan, { passive: true });
  new ResizeObserver(replan).observe($("#as-results"));
}

// ----------------------------------------------------------------------------- rendered thumbnails (§7.4)
// What to draw next is re-planned every time the view moves (thumbqueue.js, after PhotoBrowser): the cards on
// screen, then a page below, then a page above, then further out, two below for each one above. The listing
// says which are already stored (`thumb`), so nothing is asked for twice and a stored one is a plain <img>.
const READ_AHEAD = 96;                         // with the urgent three pages: a few more, not the catalog (each is a download)
const tq = new ThumbQueue();
let thumbBusy = false, planPending = false;
const thumbImgs = (id) => [...root.querySelectorAll("img[data-render]")].filter((i) => i.dataset.render === id);

// The loaded rows on screen in the results, as positions `[start, end)`.
function visibleRange() {
  const el = $("#as-results"), cards = el.querySelectorAll(".as-card");
  const box = el.getBoundingClientRect();
  let start = -1, end = -1;
  for (let k = 0; k < cards.length; k++) {
    const r = cards[k].getBoundingClientRect();
    if (r.bottom > box.top && r.top < box.bottom) { if (start < 0) start = k; end = k + 1; }
    else if (start >= 0) break;
  }
  return start < 0 ? [0, 0] : [start, end];
}
function planThumbs() {
  planPending = false;
  if (!root || viewMode() !== "grid" || st.wide || !root.closest(".pane.active")) { tq.setOrder([]); return; }
  const [start, end] = visibleRange(), n = st.rows.length, page = Math.max(4, end - start);
  const order = priorityOrder(n, start, end, page).concat(readAhead(n, start, end, page, READ_AHEAD));
  tq.setOrder(order.map((k) => st.rows[k]).filter((r) => (RENDERED.has(r.kind) || r.kind === "pp") && !r.thumb).map((r) => r.id));
  pumpThumbs();
}
const replan = () => { if (!planPending) { planPending = true; requestAnimationFrame(planThumbs); } };
async function pumpThumbs() {
  if (thumbBusy) return;
  thumbBusy = true;
  try {
    for (let id; (id = tq.claim()) !== null;) {
      try {
        const blob = await drawThumb(id);
        const row0 = st.rows.find((r) => r.id === id);
        if (row0?.kind === "pp") {                  // a collection model has no row to keep a thumbnail on: drawn only
          tq.finish(id, true); row0.thumb = URL.createObjectURL(blob);
          thumbImgs(id).forEach((i) => { i.src = row0.thumb; });
          continue;
        }
        const put = await fetch(W(`admin/assets/${encodeURIComponent(id)}/thumb?rev=${THUMB_REV}`),
                                { method: "PUT", body: blob, headers: { "content-type": "image/webp" } });
        if (!put.ok) console.warn("[assets] thumbnail not stored", id, put.status);
        tq.finish(id, true);
        const row = st.rows.find((r) => r.id === id); if (row && put.ok) row.thumb = true;
        const url = URL.createObjectURL(blob);
        thumbImgs(id).forEach((i) => { i.src = url; });
      } catch (err) {
        tq.finish(id, false);                     // the glyph stays; the detail panel says why
        console.warn("[assets] no thumbnail for", id, err.message || err);
        thumbImgs(id).forEach((i) => i.remove());
      }
    }
  } finally { thumbBusy = false; }
}
async function drawThumb(id) {
  const row = st.rows.find((r) => r.id === id) || (await get(W(`admin/assets/${encodeURIComponent(id)}`))).asset;
  if (row.kind === "pp") return renderThumb("model", { glbUrl: ppURL(id), urlFor: bytesURL });
  if (row.kind === "animation") {
    const sk = await get(W(`admin/assets/${encodeURIComponent(id)}/skeleton`));
    return renderThumb("animation", { skeleton: sk, urlFor: bytesURL });
  }
  // A splat avatar's files are in its full attributes, which the listing summarises to a count.
  const splat = row.attrs?.splats ? (await get(W(`admin/assets/${encodeURIComponent(id)}`))).attributes.splat : null;
  return renderThumb("model", { glbUrl: bytesURL(id), urlFor: bytesURL, splat });
}

// The link says what is on screen: `#assets/<id>?kind=animation&q=jane`, so a view can be bookmarked or sent.
const FILTERS = ["source", "kind", "owner", "q", "sort", "favorite", "retired", "view"];
function hashFor() {
  const p = new URLSearchParams();
  for (const k of FILTERS) { const v = st[k]; if (v && !(k === "sort" && v === "recent") && !(k === "view" && v === "auto")) p.set(k, v === true ? "1" : v); }
  const q = p.toString();
  return "#assets" + (st.sel ? "/" + encodeURIComponent(st.sel) : "") + (q ? "?" + q : "");
}
const syncHash = () => { if (location.hash.startsWith("#assets") && location.hash !== hashFor()) history.replaceState(null, "", hashFor()); };
const reload = () => { syncHash(); load(false); };
async function load(more) {
  if (st.source === "pp") return loadPP(more);
  if (st.asScope) return loadDirector();
  st.director = null;
  const seq = ++reqSeq;
  const p = new URLSearchParams({ sort: st.sort, limit: PAGE, offset: more ? st.rows.length : 0, thumb_rev: THUMB_REV });
  if (st.kind) p.set("kind", st.kind);
  if (st.owner) p.set("owner", st.owner);
  if (st.q.trim()) p.set("q", st.q.trim());
  if (st.favorite) p.set("favorite", "true");
  if (st.retired) p.set("retired", "true");
  try {
    const r = await get(W("admin/assets?" + p));
    if (seq !== reqSeq) return;                       // a newer filter won
    st.rows = more ? st.rows.concat(r.rows) : r.rows; st.total = r.total; st.facets = r.facets; st.error = "";
  } catch (err) {
    if (seq !== reqSeq) return;
    st.error = err.message; st.rows = []; st.total = 0;
  }
  renderFacets(); renderResults();
}

// The director's search (§7.2): what `search_library` gives one agent for a request, ranked as it ranks.
async function loadDirector() {
  const seq = ++reqSeq;
  if (!st.facets) { try { st.facets = (await get(W("admin/assets?limit=1"))).facets; } catch { /* shown below */ } }
  if (!st.q.trim()) { st.rows = []; st.total = 0; st.error = ""; st.director = { tier: "", empty: true }; renderFacets(); renderResults(); return; }
  const p = new URLSearchParams({ q: st.q.trim(), scope: st.asScope, thumb_rev: THUMB_REV });
  if (st.kind) p.set("kind", st.kind);
  st.director = { searching: true }; st.rows = []; st.total = 0; renderResults();
  try {
    const r = await get(W("admin/search?" + p));
    if (seq !== reqSeq) return;
    st.rows = r.rows; st.total = r.total; st.error = ""; st.director = r;
  } catch (err) { if (seq !== reqSeq) return; st.error = err.message; st.rows = []; st.total = 0; st.director = null; }
  renderFacets(); renderResults();
}

const TIER_SAYS = { strong: "strong — the director reuses the top hit", weak: "weak — the director offers these, and may make something new instead", none: "none — the director makes something new or goes to the web" };
function directorBanner() {
  const d = st.director;
  if (!d) return "";
  if (d.searching) return `<div class="as-banner sub">searching as ${esc(short(st.asScope))}… (the first search loads the embedding model)</div>`;
  if (d.empty) return `<div class="as-banner">Type a request, as someone would ask ${esc(short(st.asScope))}: “an oak tree”, “a dog”.</div>`;
  return `<div class="as-banner"><b>confidence: ${esc(TIER_SAYS[d.tier] || d.tier)}</b>
    <span class="sub">· staged: alias → exact → keyword → semantic; each card says which stage found it</span>
    ${d.rejected?.length ? `<div class="sub">${d.rejected.length} rejected for “${esc(st.q.trim())}” and left out: ${d.rejected.map((i) => `<a href="#assets/${esc(i)}" data-asset="${esc(i)}">${esc(i)}</a>`).join(", ")}</div>` : ""}
    ${d.collection?.length ? `<div class="sub">also offered from the Poly Pizza collection: ${d.collection.slice(0, 6).map((c) => esc(c.label)).join(", ")}${d.collection.length > 6 ? ` … ${d.collection.length - 6} more` : ""}</div>` : ""}</div>`;
}

function renderFacets() {
  root.classList.toggle("pp", st.source === "pp");
  root.querySelector('[data-src="pp"]').classList.toggle("on", st.source === "pp");
  if (st.source === "pp") { renderPPFacets(); return; }
  const f = st.facets;
  if (!f) { $("#as-kinds").innerHTML = ""; return; }
  const total = Object.values(f.kinds).reduce((a, b) => a + b, 0);
  $("#as-kinds").innerHTML = [["", "all", total], ...Object.entries(f.kinds).map(([k, n]) => [k, k.replace("_", " "), n])]
    .map(([k, label, n]) => `<button class="chip ${st.kind === k ? "on" : ""}" data-kind="${esc(k)}">${esc(label)}<small>${n}</small></button>`).join("");
  const users = {};
  for (const [s, n] of Object.entries(f.scopes)) { const u = s.split("/")[0]; (users[u] ||= { n: 0, scopes: [] }).n += n; users[u].scopes.push([s, n]); }
  const sel = $("#as-owner"), opts = [`<option value="">every owner</option>`];
  for (const [u, { n, scopes }] of Object.entries(users).sort()) {
    opts.push(`<option value="${esc(u)}">${esc(u)} (${n})</option>`);
    for (const [s, m] of scopes) opts.push(`<option value="${esc(s)}">&nbsp;&nbsp;${esc(short(s))} (${m})</option>`);
  }
  const html = opts.join("");
  if (sel.dataset.k !== html) { sel.dataset.k = html; sel.innerHTML = html; }
  sel.value = st.owner;
  const as = $("#as-as"), ahtml = `<option value="">search the catalog</option>` + Object.keys(f.scopes).filter((s) => s.includes("/agents/")).sort()
    .map((s) => `<option value="${esc(s)}">as ${esc(s)} would</option>`).join("");
  if (as.dataset.k !== ahtml) { as.dataset.k = ahtml; as.innerHTML = ahtml; }
  as.value = st.asScope || "";
  $("#as-retired").nextSibling.textContent = ` retired${f.retired ? ` (${f.retired})` : ""}`;
}

// Grid by default; a list for kinds with no picture, until the person picks one themselves.
function viewMode() { return st.view !== "auto" ? st.view : LISTY.has(st.kind) ? "list" : "grid"; }

function renderResults() {
  const el = $("#as-results"), mode = viewMode();
  root.querySelectorAll("[data-view]").forEach((b) => b.classList.toggle("on", b.dataset.view === mode));
  $("#as-count").textContent = st.error ? "" : `${st.rows.length < st.total ? st.rows.length + " of " : ""}${st.total} asset${st.total === 1 ? "" : "s"}`;
  if (st.error) { el.innerHTML = `<div class="as-empty">${/down|502/.test(st.error) ? "The world server is down — start it to browse the library." : esc(st.error)}</div>`; return; }
  if (!st.rows.length) { el.innerHTML = directorBanner() + (st.director?.empty || st.director?.searching ? "" : `<div class="as-empty">Nothing matches.</div>`); return; }
  const more = st.rows.length < st.total ? `<button class="as-more" data-more>show ${Math.min(PAGE, st.total - st.rows.length)} more</button>` : "";
  if (st.source === "pp") {
    el.innerHTML = `<div class="as-grid">${st.rows.map((r) => `
      <a class="as-card ${isSel(r.id) ? "sel" : ""}" href="#assets/${esc(encodeURIComponent(r.id))}?source=pp" data-asset="${esc(r.id)}">
        <div class="as-thumb k-model"><span class="glyph">◇</span><span class="gk">poly pizza</span>${tq.failed(r.id) ? "" : `<img class="r" data-render="${esc(r.id)}"${r.thumb ? ` src="${r.thumb}"` : ""} alt="">`}</div>
        <div class="as-name" title="${esc(r.label)}">${esc(r.label)}</div>
        <div class="as-sub">${esc([r.pack, r.creator].filter(Boolean).join(" · ") || "loose file")}</div>
        <div class="as-sub">${r.imported ? '<span class="tag ok">in the library</span>' : '<span class="tag">not imported</span>'}</div>
      </a>`).join("")}</div>${more}`;
    replan(); return;
  }
  if (mode === "grid") {
    el.innerHTML = directorBanner() + `<div class="as-grid">${st.rows.map((r) => `
      <a class="as-card ${isSel(r.id) ? "sel" : ""}" href="#assets/${esc(r.id)}" data-asset="${esc(r.id)}">
        <div class="as-thumb k-${esc(r.kind)}">${THUMB.has(r.kind) ? `<img loading="lazy" src="${W(`admin/assets/${encodeURIComponent(r.id)}/thumb?w=320`)}" alt="">` : `<span class="glyph">${GLYPH[r.kind] || "?"}</span><span class="gk">${esc(r.kind)}</span>${RENDERED.has(r.kind) && !tq.failed(r.id) ? `<img class="r" loading="lazy" data-render="${esc(r.id)}"${r.thumb ? ` src="${W(`admin/assets/${encodeURIComponent(r.id)}/thumb?rev=${THUMB_REV}`)}"` : ""} alt="">` : ""}`}</div>
        <div class="as-name" title="${esc(r.label)}">${esc(r.label || r.id)}</div>
        <div class="as-sub">${esc(facts(r))}</div>
        <div class="as-sub">${esc(short(r.scope))} ${badges(r)}${r.match ? ` <span class="tag match" title="the stage of the director's search that found it">${esc(r.match)}${r.distance != null ? " " + r.distance : ""}</span>` : ""}</div>
      </a>`).join("")}</div>${more}`;
  } else {
    el.innerHTML = directorBanner() + `<table class="as-table"><tr><th>name</th><th>kind</th><th>details</th><th>owner</th><th>links</th><th>used</th></tr>${st.rows.map((r) => `
      <tr class="${isSel(r.id) ? "sel" : ""}" data-asset="${esc(r.id)}"><td><span class="as-name">${esc(r.label || r.id)}</span> ${badges(r)}${r.match ? ` <span class="tag match">${esc(r.match)}</span>` : ""}</td>
      <td class="sub">${esc(r.kind)}</td><td class="mono sub">${esc(facts(r))}</td><td class="mono sub">${esc(short(r.scope))}</td>
      <td class="mono sub">${r.links || ""}</td><td class="sub">${r.use_count ? r.use_count + "× · " + fmtAgo(r.last_used) : "—"}</td></tr>`).join("")}</table>${more}`;
  }
  replan();
}

// ------------------------------------------------------------------------------------------- detail
let viewer2 = null;                                        // the second figure of a side-by-side compare (§7.3)
function disposeViewer() { viewer?.dispose(); viewer = null; viewer2?.dispose(); viewer2 = null; }

async function select(id, { push = true } = {}) {
  st.panel = "";
  st.sel = id;
  root.querySelectorAll(".sel").forEach((e) => e.classList.remove("sel"));
  root.querySelectorAll(`[data-asset="${CSS.escape(id)}"]`).forEach((e) => e.closest(".as-card, tr")?.classList.add("sel"));
  if (push) syncHash();
  const seq = ++detailSeq, el = $("#as-detail");
  disposeViewer();
  if (st.source === "pp") { ppDetail(id, el); return; }
  el.innerHTML = `<div class="as-empty">loading…</div>`;
  let d;
  try { d = await get(W("admin/assets/" + encodeURIComponent(id))); } catch (err) { if (seq === detailSeq) el.innerHTML = `<div class="as-empty err">${esc(err.message)}</div>`; return; }
  if (seq !== detailSeq) return;
  const a = d.asset, at = d.attributes || {};
  el.innerHTML = `
    <div class="as-dhead">
      <div class="as-dtitle">${esc(a.label || a.id)}</div>
      ${["model", "image", "skybox"].includes(a.kind) && !a.superseded_by ? `<button class="small ghost" data-act="place" title="${a.kind === "skybox" ? "make it the live world's sky" : "put it in the live world"}">${a.kind === "skybox" ? "☁ sky" : "⤓ place"}</button>` : ""}
      <button class="small ghost" data-act="edit" title="edit label, tags, notes, kind, rating, aliases…">✎</button>
      <button class="small ghost danger" data-act="delete" ${a.superseded_by ? 'disabled title="a retired row is a tombstone, never deleted"' : 'title="delete this row (a snapshot of the catalog is taken first)"'}>🗑</button>
      <button class="small ghost" data-wide title="widen / narrow the panel">⤢</button>
    </div>
    <div id="as-act"></div>
    <div class="as-dsub"><span class="tag">${esc(a.kind)}</span>${badges({ ...a, attrs: at, voiced: d.links.some((l) => l.type === "voiced_by" && l.direction === "out") })}<span class="mono sub">${esc(a.id)}</span></div>
    ${d.stale_retarget ? `<div class="as-note">A stale retarget: ${esc(d.stale_retarget)}. The room never plays it (it makes a fresh one), and the clip picker leaves it out. ⚙ tools removes every stale retarget at once.</div>` : ""}
    ${d.real_person ? `<div class="as-note bad">A real person. Their consent covers private use only — never publish this asset or a world holding it.</div>` : ""}
    <div class="as-fslabel" id="as-fslabel"></div>
    <div class="as-preview" id="as-preview"></div>
    ${section("Where it is used", usedHTML(d.used))}
    ${section("Links", linksHTML(d.links))}
    ${section("About", kv([
      ["owner", esc(a.scope)], ["also owned by", esc(d.owners.filter((o) => o !== a.scope).join(", "))],
      ["visibility", a.public ? "public" : "private"], ["label", esc(a.label)], ["prompt", esc(a.prompt)], ["query", esc(a.query)],
      ["tags", esc(a.tags)], ["notes", esc(a.notes)], ["rating", a.rating ?? ""], ["aliases", esc(d.aliases.join(", "))],
      ["provider", esc([a.provider, a.model].filter(Boolean).join(" · "))], ["size", a.width ? `${a.width}×${a.height}` : ""],
      ["licence", esc(a.licence)], ["credit", esc(a.attribution || a.creator)],
      ["file", d.file.exists ? `<span class="mono">${esc(d.file.name)}</span> · ${fmtBytes(d.file.size)} · <a href="${bytesURL(a.id)}" target="_blank" download>download</a>` : `<span class="err">missing from the asset store</span>`],
      ["source", esc(a.source)], ["created", fmtAgo(a.created_at)], ["used", a.use_count ? `${a.use_count}× · last ${fmtAgo(a.last_used)}` : "never"],
      ["replaced", d.replaced.length ? d.replaced.map((r) => `<a href="#assets/${esc(r.id)}" data-asset="${esc(r.id)}">${esc(r.label || r.id)}</a>`).join(", ") : ""],
      ["replaced by", a.superseded_by ? `<a href="#assets/${esc(a.superseded_by)}" data-asset="${esc(a.superseded_by)}">${esc(a.superseded_by)}</a>` : ""],
    ]))}
    ${Object.keys(at).length ? section(`Attributes · ${Object.keys(at).length}`, kv(Object.entries(at).map(([k, v]) => [esc(k), attrValue(v)])), true) : ""}
    ${a.params ? section("Parameters", `<pre class="as-pre">${esc(JSON.stringify(a.params, null, 2))}</pre>`, true) : ""}`;
  preview(d, $("#as-preview", el));
  fsLabel();
  el.querySelector('[data-act="edit"]').onclick = () => editForm(d);
  const pl = el.querySelector('[data-act="place"]');
  if (pl) pl.onclick = () => placeFlow(d);
  el.querySelector('[data-act="delete"]').onclick = () => deleteFlow(d);
  if (editAgain === id) { editAgain = null; editForm(d); }
}

// ------------------------------------------------------------------------------------ curation (§7.5)
const refreshRow = (id, patch) => {
  const row = st.rows.find((r) => r.id === id);
  if (row) { Object.assign(row, patch); renderResults(); }
};
function editForm(d) {
  const a = d.asset, box = $("#as-act");
  if (box.dataset.open === "edit") { box.innerHTML = ""; box.dataset.open = ""; return; }
  box.dataset.open = "edit";
  const chips = (xs, kind) => xs.map((x) => `<span class="tag">${esc(x)} <a href="#" data-un="${kind}" data-v="${esc(x)}" title="remove">✕</a></span>`).join(" ");
  box.innerHTML = `<form class="as-form" autocomplete="off">
    <label>label <input name="label" value="${esc(a.label)}"></label>
    <label>tags <input name="tags" value="${esc(a.tags)}" placeholder="comma-separated"></label>
    <label>matches <input name="query" value="${esc(a.query)}" placeholder="the request it answers (search_library)"></label>
    <label>notes <textarea name="notes" rows="3">${esc(a.notes)}</textarea></label>
    <div class="as-frow">
      <label>kind <select name="kind">${KINDS.map((k) => `<option ${k === a.kind ? "selected" : ""}>${k}</option>`).join("")}</select></label>
      <label>rating <select name="rating"><option value="0">—</option>${[1, 2, 3, 4, 5].map((n) => `<option value="${n}" ${a.rating === n ? "selected" : ""}>${"★".repeat(n)}</option>`).join("")}</select></label>
      <label class="cb"><input type="checkbox" name="favorite" ${a.favorite ? "checked" : ""}> favorite</label>
      <label class="cb" ${d.real_person ? 'title="a real person: never public"' : ""}><input type="checkbox" name="public" ${a.public ? "checked" : ""} ${d.real_person ? "disabled" : ""}> public</label>
      ${a.kind === "model" ? `<label class="cb" title="an avatar of a real person: private use only, never public, shared only within its user"><input type="checkbox" name="real_person" ${d.real_person ? "checked" : ""}> a real person</label>` : ""}
    </div>
    <div class="as-frow"><span class="sub">aliases</span> ${chips(d.aliases, "alias") || '<span class="sub">none</span>'}
      <input name="default_for" placeholder="pin an alias: “dog” → this" class="grow"></div>
    <div class="as-frow"><span class="sub">never for</span> ${chips(d.rejects || [], "reject") || '<span class="sub">none</span>'}
      <input name="reject_for" placeholder="reject it for a request" class="grow"></div>
    <div class="as-frow" title="who can find and use it: the creating scope always can; a share is exact (one agent scope)"><span class="sub">owners</span>
      <span class="tag">${esc(a.scope)} <span class="sub">created it</span></span>
      ${d.owners.filter((o) => o !== a.scope).map((o) => `<span class="tag">${esc(o)} <a href="#" data-un="share" data-v="${esc(o)}" title="stop sharing">✕</a></span>`).join(" ")}
      <input name="share" list="as-scopes" placeholder="share with an agent: user/agents/name" class="grow">
      <datalist id="as-scopes">${(ownerCache || Object.keys(st.facets?.scopes || {})).filter((o) => o.includes("/agents/") && !d.owners.includes(o)).map((o) => `<option value="${esc(o)}">`).join("")}</datalist></div>
    <div class="as-frow"><button class="primary small" type="submit">save</button><button class="small ghost" type="button" data-x>cancel</button><span class="sub" data-msg></span></div>
  </form>`;
  const form = $("form", box), msg = $("[data-msg]", box);
  $("[data-x]", box).onclick = () => { box.innerHTML = ""; box.dataset.open = ""; };
  form.elements.label.focus();
  form.elements.real_person?.addEventListener("change", (e) => {       // a real person is never public
    const pub = form.elements.public;
    pub.disabled = e.target.checked; if (e.target.checked) pub.checked = false; else pub.checked = !!a.public;
  });
  const send = async (body, done) => {
    msg.textContent = "saving…";
    try { await post(W(`admin/assets/${encodeURIComponent(a.id)}/update`), body); msg.textContent = ""; done?.(); await select(a.id, { push: false }); }
    catch (err) { msg.innerHTML = `<span class="err">${esc(err.message)}</span>`; }
  };
  box.querySelectorAll("[data-un]").forEach((x) => x.onclick = (e) => {
    e.preventDefault(); send({ [{ alias: "unalias", reject: "unreject", share: "unshare" }[x.dataset.un]]: x.dataset.v }, () => { box.dataset.open = ""; editAgain = a.id; });
  });
  form.onsubmit = (e) => {
    e.preventDefault();
    const f = form.elements, body = {};
    for (const k of ["label", "tags", "query", "notes"]) if (f[k].value !== (a[k] ?? "")) body[k] = f[k].value;
    if (f.kind.value !== a.kind) body.kind = f.kind.value;
    if (+f.rating.value !== (a.rating || 0)) body.rating = +f.rating.value;
    if (f.favorite.checked !== !!a.favorite) body.favorite = f.favorite.checked;
    const rp = f.real_person ? f.real_person.checked : !!d.real_person;
    if (rp !== !!d.real_person) {
      if (!rp && !confirm(`Clear the real-person mark on “${a.label}”? Only do this if it was marked by mistake: it could then be made public or shared with other users.`)) return;
      body.real_person = rp;
    }
    if (!rp && f.public.checked !== !!a.public) body.public = f.public.checked;
    if (f.default_for.value.trim()) body.default_for = f.default_for.value.trim();
    if (f.reject_for.value.trim()) body.reject_for = f.reject_for.value.trim();
    if (f.share.value.trim()) body.share = f.share.value.trim();
    if (!Object.keys(body).length) { msg.textContent = "nothing changed"; return; }
    send(body, () => refreshRow(a.id, { label: body.label ?? a.label, kind: body.kind ?? a.kind, favorite: body.favorite ?? a.favorite, public: body.real_person ? 0 : body.public ?? a.public }));
  };
}
let editAgain = null;                                      // reopen the form after removing an alias from it

// ------------------------------------------------------------------------------------ bulk (§7.5)
// Cmd/Ctrl-click toggles a card into the selection, Shift-click takes the range from the last one picked.
function pickMore(id, range) {
  if (!st.multi.size && st.sel) st.multi.add(st.sel);
  if (range && st.anchor) {
    const ids = st.rows.map((r) => r.id), a = ids.indexOf(st.anchor), b = ids.indexOf(id);
    if (a >= 0 && b >= 0) for (let i = Math.min(a, b); i <= Math.max(a, b); i++) st.multi.add(ids[i]);
  } else if (st.multi.has(id)) st.multi.delete(id);
  else st.multi.add(id);
  st.anchor = id;
  if (st.multi.size === 1) { const only = [...st.multi][0]; st.multi.clear(); select(only); return; }
  if (!st.multi.size) { renderResults(); return; }
  st.sel = null; disposeViewer(); renderResults(); bulkPanel();
}
function bulkPanel() {
  ++detailSeq;                                             // a single detail still loading must not land over this
  const ids = [...st.multi], rows = st.rows.filter((r) => st.multi.has(r.id));
  const kinds = {}; rows.forEach((r) => (kinds[r.kind] = (kinds[r.kind] || 0) + 1));
  const el = $("#as-detail");
  el.innerHTML = `<div class="as-dhead"><div class="as-dtitle">${ids.length} selected</div>
      <button class="small ghost" data-bx title="clear the selection (Esc)">✕</button></div>
    <div class="as-dsub">${Object.entries(kinds).map(([k, n]) => `<span class="tag">${n} ${esc(k)}</span>`).join("")}</div>
    <div class="sub">Cmd/Ctrl-click adds or removes one, Shift-click a range. One catalog snapshot is taken for each change.</div>
    <form class="as-form" autocomplete="off" data-bf>
      <label>add tags <input name="add" placeholder="comma-separated"></label>
      <label>remove tags <input name="rm" placeholder="comma-separated"></label>
      <div class="as-frow">
        <label>rating <select name="rating"><option value="">unchanged</option><option value="0">clear</option>${[1, 2, 3, 4, 5].map((n) => `<option value="${n}">${"★".repeat(n)}</option>`).join("")}</select></label>
        <label>favorite <select name="fav"><option value="">unchanged</option><option value="1">yes</option><option value="0">no</option></select></label>
        <label>visibility <select name="pub"><option value="">unchanged</option><option value="1">public</option><option value="0">private</option></select></label></div>
      <div class="as-frow"><button class="small primary">apply to ${ids.length}</button><span class="sub" data-bmsg></span></div></form>
    <div class="as-lhead">Delete</div>
    <div class="as-frow"><button class="small danger" data-bdel>delete ${ids.length}…</button></div><div data-bplan></div>
    <div class="as-lhead">Selected</div>
    <div class="as-gclist mono sub">${rows.map((r) => `<div>${esc(r.label || r.id)} <span class="sub">${esc(r.kind)}</span></div>`).join("")}</div>`;
  $("[data-bx]", el).onclick = () => { st.multi.clear(); renderResults(); el.innerHTML = ""; };
  const f = $("[data-bf]", el), msg = $("[data-bmsg]", el);
  f.onsubmit = async (e) => {
    e.preventDefault();
    const body = { ids, action: "update" }, F = f.elements;
    if (F.add.value.trim()) body.tags_add = F.add.value;
    if (F.rm.value.trim()) body.tags_remove = F.rm.value;
    if (F.rating.value !== "") body.rating = +F.rating.value;
    if (F.fav.value !== "") body.favorite = F.fav.value === "1";
    if (F.pub.value !== "") body.public = F.pub.value === "1";
    if (Object.keys(body).length === 2) { msg.textContent = "nothing to change"; return; }
    msg.textContent = "applying…";
    try {
      const r = await post(W("admin/assets/bulk"), body);
      msg.innerHTML = `<span class="ok">Changed ${r.changed}.</span>${r.skipped.length ? ` Skipped ${r.skipped.length}: ${esc([...new Set(r.skipped.map((x) => x.why))].join("; "))}.` : ""}`;
      load(false);
    } catch (err) { msg.innerHTML = `<span class="err">${esc(err.message)}</span>`; }
  };
  const planBox = $("[data-bplan]", el);
  $("[data-bdel]", el).onclick = async () => {
    planBox.innerHTML = `<div class="sub">reading every world for uses…</div>`;
    try {
      const { plan: p } = await post(W("admin/assets/bulk"), { ids, action: "delete" });
      const placed = Object.keys(p.placed || {});
      planBox.innerHTML = `<div class="as-confirm"><b>Delete ${p.delete} from the catalog?</b><ul>
        <li>${Object.entries(p.kinds).map(([k, n]) => `${n} ${esc(k)}`).join(", ") || "nothing"}.</li>
        ${placed.length ? `<li class="err">${placed.length} are placed in worlds on disk (${p.docs} documents read): they keep drawing them, without title, licence or attributes.</li>` : `<li>None is placed in a world on disk.</li>`}
        ${p.skipped.length ? `<li>${p.skipped.length} skipped: ${esc([...new Set(p.skipped.map((x) => x.why))].join("; "))}.</li>` : ""}
        <li class="sub">One snapshot of the whole catalog is taken first. Files stay in the store until gc.</li></ul>
        <button class="small danger" data-yes ${p.delete ? "" : "disabled"}>delete them</button> <button class="small ghost" data-no>cancel</button></div>`;
      $("[data-no]", planBox).onclick = () => (planBox.innerHTML = "");
      $("[data-yes]", planBox).onclick = async (e) => {
        e.target.disabled = true;
        try {
          const r = await post(W("admin/assets/bulk"), { ids, action: "delete", confirm: true });
          st.rows = st.rows.filter((x) => !st.multi.has(x.id) || r.skipped.some((s) => s.id === x.id)); st.total -= r.deleted;
          st.multi.clear(); renderResults();
          el.innerHTML = `<div class="as-empty">Deleted ${r.deleted}.<div class="sub mono">snapshot: ${esc(r.snapshot.split("/").pop())}</div></div>`;
        } catch (err) { planBox.innerHTML = `<div class="err">${esc(err.message)}</div>`; }
      };
    } catch (err) { planBox.innerHTML = `<div class="err">${esc(err.message)}</div>`; }
  };
}

// Place in the live world (§7.7): in front of someone with a live view, or at the world's default spot.
async function placeFlow(d) {
  const a = d.asset, box = $("#as-act");
  if (box.dataset.open === "place") { box.innerHTML = ""; box.dataset.open = ""; return; }
  box.dataset.open = "place";
  box.innerHTML = `<div class="as-confirm">finding the live world…</div>`;
  let v;
  try { v = await get(W("admin/viewers")); } catch (err) { box.innerHTML = `<div class="as-confirm err">${esc(err.message)}</div>`; return; }
  const live = v.live || {}, where = esc(live.world || live.world_id || "the live world");
  const sky = a.kind === "skybox";
  box.innerHTML = `<form class="as-confirm" autocomplete="off">
    <b>${sky ? `Make it the sky of ${where}?` : `Place “${esc(a.label || a.id)}” in ${where}?`}</b>
    <div class="sub">${esc(live.scope || "")}${d.real_person ? " · a real person: refused if that world is public" : ""}</div>
    ${sky ? "" : `<div class="as-frow"><label>where <select name="near">
      ${v.viewers.map((u, i) => `<option value="${esc(u)}" ${i === 0 ? "selected" : ""}>in front of ${esc(u)}</option>`).join("")}
      <option value="">the world's default spot</option></select></label>
      <label>distance <input name="dist" type="number" min="0.3" max="10" step="any" value="1.5" style="width:5em"> m</label></div>`}
    <button class="small primary" data-yes>${sky ? "set the sky" : "place it"}</button> <button type="button" class="small ghost" data-no>cancel</button>
    <span class="sub" data-msg></span></form>`;
  const f = $("form", box), msg = $("[data-msg]", box);
  $("[data-no]", box).onclick = () => { box.innerHTML = ""; box.dataset.open = ""; };
  f.onsubmit = async (e) => {
    e.preventDefault();
    $("[data-yes]", box).disabled = true; msg.textContent = "placing…";
    try {
      const body = sky ? {} : { near: f.near.value || null, distance: Number(f.dist.value) || 1.5 };
      const r = await post(W(`admin/assets/${encodeURIComponent(a.id)}/place`), body);
      msg.innerHTML = `<span class="ok">${sky ? "Sky set" : `Placed as <span class="mono">${esc(r.id)}</span>`}${r.near ? ` in front of ${esc(r.near)}` : ""}.</span>
        ${r.granted_to ? `Shared with ${esc(r.granted_to)} first, so the world's agent can see what it holds.` : ""}${r.notice ? " " + esc(r.notice) : ""}
        <a href="#world">see it in the World tab</a>`;
    } catch (err) { msg.innerHTML = `<span class="err">${esc(err.message)}</span>`; }
    $("[data-yes]", box).disabled = false;
  };
}

async function deleteFlow(d) {
  const a = d.asset, box = $("#as-act");
  box.dataset.open = "delete";
  box.innerHTML = `<div class="as-confirm">checking what it touches…</div>`;
  let plan;
  try { plan = (await post(W(`admin/assets/${encodeURIComponent(a.id)}/delete`), {})).plan; }
  catch (err) { box.innerHTML = `<div class="as-confirm err">${esc(err.message)}</div>`; return; }
  const uses = plan.used?.uses || [];
  box.innerHTML = `<div class="as-confirm">
    <b>Delete “${esc(a.label || a.id)}” from the catalog?</b>
    <ul>
      ${uses.length ? `<li class="err">Placed in ${uses.length} world${uses.length === 1 ? "" : "s"}: ${uses.map((u) => esc(u.label)).join(", ")}. They keep drawing it (the file stays), but lose its title, licence and attributes.</li>` : "<li>Not placed in any world on disk.</li>"}
      ${plan.links ? `<li>${plan.links} link${plan.links === 1 ? "" : "s"} go with it${a.kind === "model" ? " (a figure's shipped clips stay, unlinked)" : ""}.</li>` : ""}
      ${plan.aliases.length ? `<li>Aliases unpinned: ${esc(plan.aliases.join(", "))}.</li>` : ""}
      ${plan.owners.length > 1 ? `<li>Owned by ${plan.owners.length}: ${esc(plan.owners.join(", "))}.</li>` : ""}
      ${plan.replaced ? `<li>It replaced ${plan.replaced} retired row${plan.replaced === 1 ? "" : "s"}, which stay, pointing at nothing.</li>` : ""}
      ${d.attributes?.retargeted_from ? `<li>A retarget${d.stale_retarget ? " (stale)" : ""}: its source stays, and a figure on this rig that plays the source again makes a fresh one${d.stale_retarget ? "" : " (a conversion of some seconds, and a new row)"}.</li>` : ""}
      <li class="sub">A snapshot of the whole catalog is taken first. The file stays in the store until gc collects it.</li>
    </ul>
    <button class="small danger" data-yes>delete it</button> <button class="small ghost" data-no>cancel</button></div>`;
  $("[data-no]", box).onclick = () => { box.innerHTML = ""; box.dataset.open = ""; };
  $("[data-yes]", box).onclick = async () => {
    $("[data-yes]", box).disabled = true;
    try {
      const r = await post(W(`admin/assets/${encodeURIComponent(a.id)}/delete`), { confirm: true });
      const at = st.rows.findIndex((x) => x.id === a.id);
      if (at >= 0) { st.rows.splice(at, 1); st.total--; }
      st.sel = null; disposeViewer(); syncHash(); renderResults();
      $("#as-detail").innerHTML = `<div class="as-empty">Deleted “${esc(a.label || a.id)}”.<div class="sub mono">snapshot: ${esc(r.snapshot)}</div></div>`;
    } catch (err) { box.innerHTML = `<div class="as-confirm err">${esc(err.message)}</div>`; }
  };
}

const section = (title, body, closed) => body ? `<details class="as-sec" ${closed ? "" : "open"}><summary>${title}</summary>${body}</details>` : "";
const kv = (rows) => { const r = rows.filter(([, v]) => v !== "" && v != null); return r.length ? `<div class="kv">${r.map(([k, v]) => `<div class="k">${k}</div><div class="v">${v}</div>`).join("")}</div>` : ""; };
function attrValue(v) {
  if (v === null || typeof v !== "object") return esc(String(v));
  const s = JSON.stringify(v);
  if (s.length <= 120) return `<span class="mono">${esc(s)}</span>`;
  const n = Array.isArray(v) ? `${v.length} items` : `${Object.keys(v).length} keys`;
  return `<details class="as-inline"><summary>${n}</summary><pre class="as-pre">${esc(JSON.stringify(v, null, 2))}</pre></details>`;
}
function usedHTML(u) {
  if (!u) return "";
  if (u.ok === false) return `<div class="err">${esc(u.error)}</div>`;
  if (!u.uses.length) return `<div class="sub">Not placed in any world on disk (${u.docs} documents read). The live world reaches disk within one autosave.</div>`;
  return u.uses.map((x) => `<div class="as-use">${x.live ? '<span class="tag ok">live</span>' : ""}<b>${esc(x.label)}</b>
    <span class="mono sub">${esc(x.display)}</span>
    <div class="sub">${x.entities.length ? `${x.entities.length} entit${x.entities.length === 1 ? "y" : "ies"}: <span class="mono">${esc(x.entities.slice(0, 6).join(", "))}${x.entities.length > 6 ? ", …" : ""}</span>` : ""}${x.environment ? `${x.entities.length ? " · " : ""}the environment (sky, ground or surface styling)` : ""}</div></div>`).join("");
}
function linksHTML(links) {
  if (!links.length) return "";
  const groups = {};
  for (const l of links) (groups[`${l.direction === "out" ? "→" : "←"} ${l.type}`] ||= []).push(l);
  return Object.entries(groups).map(([g, ls]) => `<div class="as-lgroup"><div class="as-lhead">${esc(g)} <small>${ls.length}</small></div>
    <div class="as-links">${ls.map((l) => l.missing ? `<span class="tag bad" title="the other end is gone">${esc(l.other)}</span>`
      : `<a class="as-link" href="#assets/${esc(l.other)}" data-asset="${esc(l.other)}"><span class="sub">${esc(l.kind)}</span> ${esc(l.label || l.other)}</a>`).join("")}</div></div>`).join("");
}

// ------------------------------------------------------------------------------------------ previews
function preview(d, el) {
  const a = d.asset, id = a.id;
  if (!d.file.exists && a.kind !== "set") { el.innerHTML = `<div class="as-empty">No file to preview.</div>`; return; }
  if (SKY.has(a.kind)) {
    skyPreview(d, el);
  } else if (THUMB.has(a.kind)) {
    el.innerHTML = `<a href="${bytesURL(id)}" target="_blank" title="open full size"><img class="as-img" src="${st.full ? bytesURL(id) : W(`admin/assets/${encodeURIComponent(id)}/thumb?w=640`)}" alt=""></a>`;
  } else if (a.kind === "audio") {
    el.innerHTML = `<audio controls preload="metadata" src="${bytesURL(id)}"></audio>`;
  } else if (a.kind === "model" && d.attributes.splat) {
    splatPreview(d, el);
  } else if (a.kind === "model") {
    el.innerHTML = `<div class="as-3d"></div><div class="as-figbar"></div><div class="as-3dinfo sub"></div>`;
    const info = $(".as-3dinfo", el);
    const v = viewer = new ModelViewer($(".as-3d", el), bytesURL(id), {
      onInfo: (i) => { info.innerHTML = i.error ? `<span class="err">${esc(i.error)}</span>` : `${i.meshes} mesh${i.meshes === 1 ? "" : "es"} · ${i.tris.toLocaleString()} tris · ${i.size.map((x) => x.toFixed(2)).join(" × ")}${i.clips ? ` · ${i.clips} clip${i.clips === 1 ? "" : "s"} in the file` : ""}`; },
      onTime: (t, dur) => figTime(el, t, dur),
    });
    figureBar(d, el, v);
  } else if (a.kind === "animation") {
    clipPreview(d, el);
  } else if (a.kind === "set") {
    const parts = d.links.filter((l) => l.type === "part_of" && l.direction === "in");
    const byKind = {}; parts.forEach((l) => (byKind[l.kind || "?"] ||= 0, byKind[l.kind || "?"]++));
    el.innerHTML = `<div class="as-setsum">${parts.length} parts — ${Object.entries(byKind).map(([k, n]) => `${n} ${esc(k)}`).join(" · ")}</div>`;
  } else {
    el.innerHTML = `<div class="as-empty">No preview for ${esc(a.kind)}.</div>`;
  }
}

// A skybox from the inside, as the room shows it: drag to look around, the wheel zooms.
function skyPreview(d, el) {
  const id = d.asset.id, grounded = d.asset.kind === "grounded_skybox", at = d.attributes || {};
  el.innerHTML = `<div class="as-3d as-sky"></div><div class="as-3dinfo sub">loading the panorama…</div>`;
  const info = $(".as-3dinfo", el);
  viewer = new SkyViewer($(".as-3d", el), bytesURL(id), {
    grounded, height: +at.height > 0 ? +at.height : 1.6, radius: +at.radius > 0 ? +at.radius : 30,
    onInfo: (i) => {
      info.innerHTML = i.error ? `<span class="err">${esc(i.error)}</span>`
        : `${i.width}×${i.height} · ${grounded ? "ground-projected dome, seen from 1.6 m · " : ""}drag to look around, wheel to zoom · <a href="${bytesURL(id)}" target="_blank">open the image</a>`
          + (i.tooBig ? ` · <span class="err">wider than this GPU's ${i.tooBig}px texture limit: drawn downscaled</span>` : "");
    },
  });
}

// ---- playing clips on a model (§7.3). The list comes ranked from the server (clip_choice.py): what shipped
// with it, what fits its rig, what was retargeted for it; what would not work or make sense is left out
// and counted. A model's own animations come first of all, as "in the file".
const fmtT = (t) => (t || 0).toFixed(2);
function figTime(el, t, dur) {
  const sc = el.querySelector('[data-f="scrub"]'), tm = el.querySelector('[data-f="time"]');
  if (sc && document.activeElement !== sc) { sc.max = dur || 1; sc.value = t; }
  if (tm) tm.textContent = `${fmtT(t)} / ${fmtT(dur)}`;
}
async function figureBar(d, el, v, all = false, pick = null, pickNotes = null) {
  const seq = detailSeq, bar = $(".as-figbar", el);
  let list;
  try { list = await get(W(`admin/assets/${encodeURIComponent(d.asset.id)}/clips${all ? "?all=true" : ""}`)); }
  catch (err) { bar.innerHTML = `<span class="sub err">clips: ${esc(err.message)}</span>`; return; }
  await v.ready?.catch(() => {});
  if (seq !== detailSeq || !bar.isConnected) return;
  viewer2?.dispose(); viewer2 = null; el.querySelector(".as-3d.cmp")?.remove(); el.classList.remove("cmp-on");   // a rebuilt bar starts uncompared
  el.querySelectorAll(".as-3dlabel").forEach((l) => l.remove());
  const own = v.ownClips || [];
  const groups = list.groups || [];
  const total = own.length + groups.reduce((n, g) => n + g.clips.length, 0);
  const hiddenN = Object.entries(list.hidden || {}).filter(([k]) => k !== "no_file").reduce((n, [, x]) => n + x, 0);
  if (!total && !hiddenN) { bar.innerHTML = ""; return; }
  const byId = new Map();
  const opt = (c) => { byId.set(c.id, c); const bits = [c.source, c.duration_s != null ? fmtSec(c.duration_s) : "", c.voice ? "voice" : "", c.hidden ? `hidden: ${c.hidden}` : ""].filter(Boolean).join(" · ");
    return `<option value="${c.retargetable ? "rt" : "id"}:${esc(c.id)}">${esc(c.label)}${bits ? " — " + esc(bits) : ""}</option>`; };
  // By performer: each long group splits into one optgroup per performer (most clips first), so "1_idle by
  // 14 people" reads as 14 short lists of one person's moves. By move: the ranked order (§7.3).
  const byPerf = localStorage.getItem("as.clipOrder") === "performer";
  const view = byPerf ? groups.flatMap((g) => {
    if (g.key === "shipped" || g.key === "hidden" || g.clips.length < 8) return [g];
    const per = new Map(); g.clips.forEach((c) => { const k = c.source || "unknown"; per.has(k) ? per.get(k).push(c) : per.set(k, [c]); });
    return [...per].sort((a, b) => b[1].length - a[1].length || a[0].localeCompare(b[0]))
      .map(([who, clips]) => ({ key: g.key, title: `${g.title} · ${who}`, clips }));
  }) : groups;
  const why = Object.entries(list.hidden || {}).map(([k, n]) => `${n} ${{ prop: "want a prop", still: "barely move", short: "too short", duplicate: "repeats", stale: "are stale retargets", no_file: "have no file" }[k] || k}`).join(", ");
  bar.innerHTML = `
    <div class="as-clipbar">
      <select data-f="clip" title="play a clip on this model">
        <option value="">no clip — rest pose${total ? ` (${total} to choose from)` : ""}</option>
        ${own.length ? `<optgroup label="in the file">${own.map((c, k) => `<option value="own:${k}">${esc(c.name || "clip " + (k + 1))} — ${fmtSec(c.duration)}</option>`).join("")}</optgroup>` : ""}
        ${view.map((g) => `<optgroup label="${esc(g.title)} · ${g.clips.length}">${g.clips.map(opt).join("")}</optgroup>`).join("")}
      </select>
      <select data-f="order" title="order the clips: the ranked list, or one list per performer"><option value="move">by move</option><option value="performer" ${byPerf ? "selected" : ""}>by performer</option></select>
      <button class="small" data-f="play" disabled>▶</button>
      <input type="range" data-f="scrub" min="0" max="1" step="0.01" value="0">
      <span class="mono sub" data-f="time">0.00 / 0.00</span>
      <select data-f="speed" title="speed"><option>0.25</option><option>0.5</option><option selected>1</option><option>2</option></select>
      ${v instanceof ModelViewer ? `<select data-f="cmp" title="play another clip beside this one, on the same figure, on one clock">
        <option value="">⇆ compare…</option>${view.filter((g) => g.key !== "retargetable").map((g) => `<optgroup label="${esc(g.title)} · ${g.clips.length}">${g.clips.map((c) => `<option value="${esc(c.id)}">${esc(c.label)}${c.source ? " — " + esc(c.source) : ""}</option>`).join("")}</optgroup>`).join("")}</select>` : ""}
    </div>
    <div class="sub as-figwhy"><span data-f="info"></span>${hiddenN ? ` ${esc(why)} — not offered. <a href="#" data-f="all">${all ? "hide them" : "show them"}</a>` : ""}${list.retarget_blocked ? ` <span title="why no clip from another rig is offered">· no retargeting: ${esc(list.retarget_blocked)}</span>` : ""}</div>`;
  const f = (n) => bar.querySelector(`[data-f="${n}"]`), info = f("info");
  f("order").onchange = (e) => { localStorage.setItem("as.clipOrder", e.target.value); figureBar(d, el, v, all, f("clip").value.slice(3) || null); };
  let voice = null;
  const playBtn = () => { f("play").textContent = v.player?.playing ? "❚❚" : "▶"; f("play").disabled = !v.player?.mixer; };
  f("clip").addEventListener("change", async (e) => {
    const val = e.target.value;
    voice?.pause(); voice = null;
    if (!val) { v.stopClip(); figTime(el, 0, 0); info.textContent = ""; playBtn(); return; }
    if (val.startsWith("rt:")) {                 // another rig's clip: nothing plays until it is retargeted
      const c = byId.get(val.slice(3));
      v.stopClip(); figTime(el, 0, 0); playBtn();
      info.innerHTML = `Made for another rig (${esc(c.from_sig)}). <button class="small primary" data-f="retarget">retarget it for this figure</button>
        <span class="sub">writes a new clip to the catalog, for ${esc(d.asset.scope)}; seconds of work</span>`;
      f("retarget").onclick = async (ev) => {
        ev.target.disabled = true; ev.target.textContent = "retargeting…";
        try {
          const r = await post(W(`admin/assets/${encodeURIComponent(d.asset.id)}/retarget`), { clip: c.id });
          if (seq !== detailSeq) return;
          figureBar(d, el, v, all, r.id, { notes: r.notes || [], existing: r.existing });   // now in "retargeted for it"
        } catch (err) { info.innerHTML = `<span class="err">${esc(err.message)}</span>`; }
      };
      return;
    }
    const c = val.startsWith("own:") ? null : byId.get(val.slice(3));
    if (c?.voice) { voice = new Audio(bytesURL(c.voice)); voice.preload = "auto"; }
    info.textContent = "loading the clip…";
    try {
      const r = await v.play(c ? bytesURL(c.id) : own[+val.slice(4)], { voice });
      if (!r || seq !== detailSeq) return;
      const w = r.why;
      info.textContent = `bound ${r.clip.tracks.length} of ${r.of} tracks` + (w.missing ? ` · ${w.missing} name bones it lacks` : "")
        + (w.rebased ? ` · ${w.rebased} moving position track${w.rebased === 1 ? "" : "s"} re-based` : "") + (c?.voice ? " · with its voice" : "") + "."
        + (pickNotes && c?.id === pick ? ` ${pickNotes.existing ? "Already retargeted for this rig." : "Retargeted for this rig."}${pickNotes.notes.length ? " " + pickNotes.notes.join(" ") : ""}` : "");
    } catch (err) { info.innerHTML = `<span class="err">${esc(err.message || err)}</span>`; }
    playBtn();
  });
  // Side by side: a second viewer of the same file, the other clip, driven by the same buttons. Each loops
  // on its own length; play, pause, scrub (in seconds) and speed apply to both.
  const pv = el, label = (box, text) => { let l = box.querySelector(".as-3dlabel"); if (!l) { l = document.createElement("div"); l.className = "as-3dlabel"; box.appendChild(l); } l.textContent = text; };
  const clipName = () => { const o = f("clip").selectedOptions[0]; return o && o.value ? o.textContent.split(" — ")[0] : "rest pose"; };
  f("cmp")?.addEventListener("change", async (e) => {
    const id = e.target.value;
    viewer2?.dispose(); viewer2 = null; pv.querySelector(".as-3d.cmp")?.remove(); pv.classList.toggle("cmp-on", !!id);
    pv.querySelectorAll(".as-3dlabel").forEach((l) => l.remove());
    if (!id) return;
    const box = document.createElement("div"); box.className = "as-3d cmp";
    pv.querySelector(".as-3d").after(box);
    label(pv.querySelector(".as-3d:not(.cmp)"), clipName());
    const c = byId.get(id); label(box, `${c.label}${c.source ? " — " + c.source : ""} · loading…`);
    const v2 = viewer2 = new ModelViewer(box, bytesURL(d.asset.id), {});
    try {
      const r = await v2.play(bytesURL(id));
      if (viewer2 !== v2) return;
      v2.player.setSpeed(+f("speed").value);
      v2.player.setPlaying(v.player?.playing ?? true);
      if (v.player?.mixer) v2.player.seek(Math.min(v.player.t || 0, v2.player.dur || 0));
      label(box, `${c.label}${c.source ? " — " + c.source : ""}${r ? "" : " · nothing bound"}`);
    } catch (err) { label(box, `${c.label}: ${err.message || err}`); }
  });
  f("clip").addEventListener("change", () => { const l = pv.querySelector(".as-3d:not(.cmp) .as-3dlabel"); if (l) l.textContent = clipName(); });
  f("play").addEventListener("click", () => { v.player?.setPlaying(!v.player.playing); viewer2?.player?.setPlaying(!!v.player?.playing); playBtn(); });
  f("scrub").addEventListener("input", (e) => { v.player?.seek(+e.target.value); viewer2?.player?.mixer && viewer2.player.seek(Math.min(+e.target.value, viewer2.player.dur)); });
  f("speed").addEventListener("change", (e) => { v.player?.setSpeed(+e.target.value); viewer2?.player?.setSpeed(+e.target.value); });
  f("all")?.addEventListener("click", (e) => { e.preventDefault(); v.stopClip(); figureBar(d, el, v, !all); });
  // A clip just retargeted plays at once; otherwise a figure that brings its own clip shows it, as before.
  if (pick && byId.has(pick)) { f("clip").value = "id:" + pick; f("clip").dispatchEvent(new Event("change")); }
  else if (own.length && !all) { f("clip").value = "own:0"; f("clip").dispatchEvent(new Event("change")); }
}

// A splat avatar: the Gaussians themselves, at rest, on a turntable. The headset's reduced builds are a
// click away, since which one the room loads (`?splat=`) is a frame-rate decision worth seeing.
function splatPreview(d, el) {
  const id = d.asset.id, splat = d.attributes.splat;
  const names = Object.keys(splat.variants || {}).sort((a, b) => (splat.variants[b].splats || 0) - (splat.variants[a].splats || 0));
  el.innerHTML = `<div class="as-3d"></div><div class="as-figbar"></div><div class="as-clipbar">${names.map((k) =>
      `<button class="chip${k === "full" ? " on" : ""}" data-variant="${esc(k)}" title="${(splat.variants[k].splats || 0).toLocaleString()} splats">${esc(k)}</button>`).join("")}
    <span class="as-3dinfo sub">loading splats…</span></div>`;
  const info = $(".as-3dinfo", el), chips = el.querySelectorAll("[data-variant]");
  const v = viewer = new SplatViewer($(".as-3d", el), bytesURL(id), splat, bytesURL, {
    variant: "full",
    onTime: (t, dur) => figTime(el, t, dur),
    onInfo: (i) => {
      if (!i.error) chips.forEach((b) => b.classList.toggle("on", b.dataset.variant === i.variant));
      info.innerHTML = i.error ? `<span class="err">${esc(i.error)}</span>`
        : `${i.splats.toLocaleString()} splats (${esc(i.variant)}) · ${i.size.map((x) => x.toFixed(2)).join(" × ")} m · loaded in ${(i.ms / 1000).toFixed(1)} s`
          + (i.tight ? "" : ` · <span class="err">Spark's shader changed: splats drawn at full extent</span>`);
    },
  });
  figureBar(d, el, v);
  // The same viewer, another build: the view stays where it is (§7.3).
  chips.forEach((b) => b.addEventListener("click", () => {
    if (b.dataset.variant === v.variant) return;
    info.textContent = `loading ${b.dataset.variant}…`;
    v.setVariant(b.dataset.variant).catch((err) => { info.innerHTML = `<span class="err">${esc(err.message || err)}</span>`; });
  }));
}

async function clipPreview(d, el) {
  const seq = detailSeq;
  const voiceLink = d.links.find((l) => l.type === "voiced_by" && l.direction === "out" && l.kind === "audio");
  el.innerHTML = `<div class="as-3d clip"><div class="as-legend"><div><i style="background:#e0a85a"></i>left</div><div><i style="background:#6ca8e0"></i>right</div><div><i style="background:#ff5d8f"></i>most active</div></div></div>
    <div class="as-clipbar">
      <button class="small" data-c="play">▶</button>
      <input type="range" data-c="scrub" min="0" max="1" step="0.01" value="0">
      <span class="mono sub" data-c="time">0.00 / 0.00</span>
      <select data-c="speed" title="speed"><option>0.25</option><option>0.5</option><option selected>1</option><option>2</option></select>
    </div>
    <div class="as-clipopts sub">
      <label><input type="checkbox" data-c="loop" checked> loop</label>
      <label><input type="checkbox" data-c="extra" checked> other bones</label>
      <label><input type="checkbox" data-c="trail" checked> path</label>
      <label><input type="checkbox" data-c="follow"> follow</label>
      ${voiceLink ? `<span>voice: <a href="#assets/${esc(voiceLink.other)}" data-asset="${esc(voiceLink.other)}">${esc(voiceLink.label || voiceLink.other)}</a></span>` : "<span>no voice</span>"}
    </div>
    <div class="as-3dinfo sub"></div>
    ${voiceLink ? `<audio preload="auto" src="${bytesURL(voiceLink.other)}"></audio>` : ""}`;
  const c = (n) => el.querySelector(`[data-c="${n}"]`), info = $(".as-3dinfo", el);
  let sk;
  try { sk = await get(W(`admin/assets/${encodeURIComponent(d.asset.id)}/skeleton`)); }
  catch (err) { info.innerHTML = `<span class="err">${esc(err.message)}</span>`; return; }
  if (seq !== detailSeq) return;
  disposeViewer();
  const v = viewer = new ClipViewer($(".as-3d", el), sk, bytesURL, {
    voice: $("audio", el),
    onTime: (t, dur) => { c("scrub").value = t.toFixed(2); c("time").textContent = `${t.toFixed(2)} / ${dur.toFixed(2)}`; },
    onInfo: (i) => {
      if (i.error) { info.innerHTML = `<span class="err">${esc(i.error)}</span>`; return; }
      c("scrub").max = i.duration.toFixed(2);
      const bits = [sk.map_source ? `bone map ${esc(sk.map_source)} · ${i.mapped} bones` : "", `${sk.targets}/${sk.nodes} nodes animated`,
                    `height ${i.height.toFixed(2)}`, `travel ${i.travel.toFixed(2)}`,
                    i.hidden ? `${i.hidden} rig helpers hidden` : ""].filter(Boolean);
      info.innerHTML = bits.join(" · ") + sk.notes.map((n) => `<div class="as-note">${esc(n)}</div>`).join("");
    },
  });
  c("play").onclick = () => { v.setPlaying(!v.playing); c("play").textContent = v.playing ? "❚❚" : "▶"; };
  c("scrub").oninput = (e) => v.seek(+e.target.value);
  c("speed").onchange = (e) => v.setSpeed(+e.target.value);
  c("loop").onchange = (e) => (v.loop = e.target.checked);
  c("follow").onchange = (e) => (v.follow = e.target.checked);
  const opts = () => v.show({ extra: c("extra").checked, trail: c("trail").checked });
  c("extra").onchange = opts; c("trail").onchange = opts;
  v.ready.then(opts).catch(() => {});
}

// ------------------------------------------------------------------------------------- adding (§7.6)
// Who a new row belongs to. Remembered between uploads; otherwise the owner filter if it names one, else
// whoever holds the most.
let ownerCache = null;
async function owners() {
  if (!ownerCache) ownerCache = Object.entries(st.facets?.scopes || (await get(W("admin/assets?limit=1"))).facets.scopes).sort((a, b) => b[1] - a[1]).map(([s]) => s);
  return ownerCache;
}
const OWNER_KEY = "ops.assets.owner";
async function ownerSelect() {
  const list = await owners();
  const pick = [localStorage.getItem(OWNER_KEY), st.owner.includes("/") ? st.owner : "", list[0]].find((o) => o && list.includes(o)) || list[0] || "";
  return `<select data-owner>${list.map((o) => `<option ${o === pick ? "selected" : ""}>${esc(o)}</option>`).join("")}</select>`;
}

function panelShell(title, body) {
  st.sel = null; disposeViewer(); syncHash();
  root.querySelectorAll(".sel").forEach((e) => e.classList.remove("sel"));
  $("#as-detail").innerHTML = `<div class="as-dhead"><div class="as-dtitle">${title}</div><button class="small ghost" data-close title="close">✕</button></div>${body}`;
  $("#as-detail [data-close]").onclick = () => { st.panel = ""; $("#as-detail").innerHTML = `<div class="as-empty">Pick an asset to see it in full.</div>`; };
  return $("#as-detail");
}
async function showPanel(which, files, folders) {
  st.panel = which;
  if (which === "add") return addPanel(files, folders);
  if (which === "tools") return toolsPanel();
}

// ---- a splat avatar folder (spec §7.5): avatar.ply + skin.bin + skeleton.json, optional 80k / 40k variants.
// Everything else in the folder (clips, meshes, renders) stays behind, as with `python -m conjure.splat_avatar`.
const SPLAT_FILES = ["skeleton.json", "avatar.ply", "skin.bin", "avatar_80k.ply", "skin_80k.bin", "avatar_40k.ply", "skin_40k.bin"];

// What was dropped: plain files, and folders (their top level only). The entries must be taken before the
// first await: the browser empties the DataTransfer when the drop handler yields.
async function splitDrop(dt) {
  const entries = [...(dt.items || [])].map((i) => i.webkitGetAsEntry?.()).filter(Boolean);
  if (!entries.length) return { files: [...dt.files], folders: [] };
  const asFile = (en) => new Promise((ok, no) => en.file(ok, no));
  const files = [], folders = [];
  for (const en of entries) {
    if (en.isFile) { files.push(await asFile(en)); continue; }
    if (!en.isDirectory) continue;
    const reader = en.createReader(), kids = [];
    for (;;) {
      const batch = await new Promise((ok, no) => reader.readEntries(ok, no));
      if (!batch.length) break;
      kids.push(...batch);
    }
    folders.push({ name: en.name, files: await Promise.all(kids.filter((k) => k.isFile).map(asFile)) });
  }
  return { files, folders };
}

// A chosen folder (<input webkitdirectory>) arrives as files with paths "folder/name": keep the top level.
function folderFromInput(list) {
  const top = list.filter((f) => (f.webkitRelativePath || "").split("/").length === 2);
  return { name: (top[0]?.webkitRelativePath || "folder/").split("/")[0], files: top };
}

const b64 = (file) => new Promise((ok, no) => {
  const r = new FileReader();
  r.onload = () => ok(String(r.result).replace(/^data:[^,]*,/, ""));
  r.onerror = () => no(r.error || new Error("could not read " + file.name));
  r.readAsDataURL(file);
});

async function splatCard(host, folder) {
  const files = folder.files.filter((f) => SPLAT_FILES.includes(f.name));
  const card = document.createElement("div");
  card.className = "as-splat";
  host.prepend(card);
  if (!files.some((f) => f.name === "skeleton.json")) {
    card.innerHTML = `<div><span class="tag bad">not an avatar</span> <span class="mono">${esc(folder.name)}/</span>
      <span class="sub">no skeleton.json at its top. A splat avatar folder holds avatar.ply, skin.bin and skeleton.json.</span></div>`;
    return;
  }
  const total = files.reduce((n, f) => n + f.size, 0);
  card.innerHTML = `<div class="as-frow"><span class="tag">splat avatar</span> <span class="mono">${esc(folder.name)}/</span>
      <span class="sub">${files.length} files, ${fmtBytes(total)}: ${files.map((f) => esc(f.name)).join(", ")}</span></div>
    <div class="as-frow"><span class="sub">name</span> <input data-label value="${esc(folder.name)}" maxlength="200"></div>
    <div class="as-frow"><span class="sub">owner</span> ${await ownerSelect()}</div>
    <fieldset class="as-real"><legend>Is this an avatar of a real person?</legend>
      <label><input type="radio" name="rp" value="no"> No: AI-generated or made up</label>
      <label><input type="radio" name="rp" value="yes"> Yes: a real person</label>
      <div class="sub" data-rpnote>Answer this to import. A real person's avatar is private use only: it is
        cataloged private, never placed in a public world, never made public, and shared only within your own user.</div>
    </fieldset>
    <div class="as-frow"><label class="cb"><input type="checkbox" data-public checked> public</label> <span class="sub">(this agent, for every user, can use it)</span></div>
    <div class="as-frow"><span class="sub">notes</span> <input data-notes placeholder="optional" style="flex:1"></div>
    <div class="as-frow"><button class="small" data-check>check</button>
      <button class="primary small" data-go disabled>import</button><span class="sub" data-msg></span></div>`;
  // Each card's radios are one group of their own: two avatars dropped together must not share an answer.
  const radios = [...card.querySelectorAll('input[type="radio"]')];
  const group = "rp-" + Math.random().toString(36).slice(2);
  radios.forEach((r) => (r.name = group));
  const pub = $("[data-public]", card), go = $("[data-go]", card), msg = $("[data-msg]", card);
  const answer = () => radios.find((r) => r.checked)?.value;
  radios.forEach((r) => r.addEventListener("change", () => {
    const real = answer() === "yes";
    pub.disabled = real; if (real) pub.checked = false;
    card.classList.toggle("real", real);
    go.disabled = false;
  }));
  let encoded = null;
  const body = async (dry) => {
    encoded ||= Object.fromEntries(await Promise.all(files.map(async (f) => [f.name, await b64(f)])));
    const a = answer();
    return { owner: $("[data-owner]", card).value, label: $("[data-label]", card).value.trim(),
      real_person: a == null ? null : a === "yes", public: pub.checked, notes: $("[data-notes]", card).value.trim(),
      files: encoded, dry_run: dry };
  };
  const say = (html, cls = "sub") => { msg.className = cls; msg.innerHTML = html; };
  const busy = (on) => { card.querySelectorAll("button").forEach((b) => (b.disabled = on || (b === go && !answer()))); };
  $("[data-check]", card).onclick = async () => {
    busy(true); say("reading and checking…");
    try {
      const b = await body(true);
      if (b.real_person == null) b.real_person = false;      // the check reads the files; the answer matters only to import
      const r = await post(W("admin/assets/import_splat"), b);
      say(r.existing ? `already in the library as <a href="#assets/${esc(r.id)}">${esc(r.label)}</a>, owned by ${esc(r.owner)}${r.real_person ? " (a real person)" : ""}`
        : `fine: ${esc(r.describe)}`, r.existing ? "sub" : "ok");
    } catch (err) { say(esc(err.message), "err"); }
    busy(false);
  };
  go.onclick = async () => {
    if (!answer()) return say("say whether this is a real person first", "err");
    busy(true); say(`sending ${fmtBytes(total)}…`);
    try {
      const b = await body(false);
      localStorage.setItem(OWNER_KEY, b.owner);
      const r = await post(W("admin/assets/import_splat"), b);
      const link = `<a href="#assets/${esc(r.id)}">${esc(r.label)}</a>`;
      if (r.existing) {
        say(r.marked_real_person ? `already in the library as ${link} (owned by ${esc(r.owner)}); now marked a real person, and private`
          : `already in the library as ${link}, owned by ${esc(r.owner)}: left as it is`, "sub");
      } else {
        say(`imported as ${link} for ${esc(b.owner)}: ${esc(r.describe)}${r.real_person ? ", private (a real person)" : r.public ? "" : ", private"}`, "ok");
        ownerCache = null; if (st.source !== "pp") load(false);
      }
      card.querySelectorAll("input, select").forEach((i) => (i.disabled = true));
      card.querySelectorAll("button").forEach((x) => (x.disabled = true));
      return;
    } catch (err) { say(esc(err.message), "err"); }
    busy(false);
  };
}

async function addPanel(files = [], folders = []) {
  const el = panelShell("Add to the library", `<div class="as-form">
    <div class="as-frow"><span class="sub">owner</span> ${await ownerSelect()}
      <span class="sub">as</span> <select data-kind><option value="">what the file is</option>${["image", "photo", "skybox", "grounded_skybox", "stereo"].map((k) => `<option>${k}</option>`).join("")}</select></div>
    <label class="as-drop" data-zone>Drop files here, or <u>choose them</u>
      <input type="file" multiple hidden data-files></label>
    <div class="sub">Images, photos, skyboxes, models (GLB), clips and audio, sniffed by the same importer as
      <span class="mono">/library/import</span>. Bytes already in the library stay as they are, with their owner and label.
      A splat avatar is a folder: drop the folder here, or
      <label class="linkish">choose an avatar folder<input type="file" webkitdirectory hidden data-folder></label>.</div>
    <div data-splats></div>
    <div data-out class="as-upl"></div></div>`);
  const out = $("[data-out]", el), zone = $("[data-zone]", el);
  const go = async (list) => {
    const owner = $("[data-owner]", el).value, kind = $("[data-kind]", el).value;
    localStorage.setItem(OWNER_KEY, owner);
    let added = 0;
    for (const f of list) {
      const line = document.createElement("div");
      line.innerHTML = `<span class="mono">${esc(f.name)}</span> <span class="sub">${fmtBytes(f.size)} · sending…</span>`;
      out.prepend(line);
      try {
        const q = new URLSearchParams({ filename: f.name, owner }); if (kind) q.set("kind", kind);
        const r = await get(W("admin/assets/import?" + q), { method: "POST", body: f, headers: { "content-type": "application/octet-stream" } });
        if (!r.existing) added++;
        line.innerHTML = `<span class="tag ${r.existing ? "" : "ok"}">${r.existing ? "already there" : esc(r.kind)}</span>
          <a href="#assets/${esc(r.id)}" data-asset="${esc(r.id)}">${esc(r.label || r.filename)}</a>
          <span class="sub">${r.existing ? `owned by ${esc(r.owner)}` : `for ${esc(owner)}`}</span>`;
      } catch (err) { line.innerHTML = `<span class="tag bad">refused</span> <span class="mono">${esc(f.name)}</span> <span class="err">${esc(err.message)}</span>`; }
    }
    if (added) { ownerCache = null; if (st.source !== "pp") load(false); }
  };
  zone.addEventListener("dragover", (e) => { e.preventDefault(); zone.classList.add("on"); });
  zone.addEventListener("dragleave", () => zone.classList.remove("on"));
  const splats = $("[data-splats]", el);
  const avatars = (list) => list.forEach((f) => splatCard(splats, f));
  zone.addEventListener("drop", async (e) => {
    e.preventDefault(); zone.classList.remove("on");
    const d = await splitDrop(e.dataTransfer);
    avatars(d.folders); if (d.files.length) go(d.files);
  });
  $("[data-files]", el).onchange = (e) => { go([...e.target.files]); e.target.value = ""; };
  $("[data-folder]", el).onchange = (e) => { avatars([folderFromInput([...e.target.files])]); e.target.value = ""; };
  avatars(folders);
  if (files.length) go(files);
}

// ---- the Poly Pizza collection folder as a second source: what is there, what was imported, an import button.
const ppURL = (cid) => W("admin/polypizza/file?cid=" + encodeURIComponent(cid));
function setSource(src) {
  disposeViewer(); tq.setOrder([]);
  Object.assign(st, { source: src, kind: "", sel: null, rows: [], total: 0 });
  if (!st.panel) $("#as-detail").innerHTML = `<div class="as-empty">Pick ${src === "pp" ? "a model from the collection" : "an asset"} to see it in full.</div>`;
  reload();
}
async function loadPP(more) {
  const seq = ++reqSeq;
  const p = new URLSearchParams({ limit: PAGE, offset: more ? st.rows.length : 0 });
  if (st.q.trim()) p.set("q", st.q.trim());
  if (st.kind) p.set("which", st.kind);
  try {
    const r = await get(W("admin/polypizza?" + p));
    if (seq !== reqSeq) return;
    const rows = r.rows.map((m) => ({ ...m, id: m.cid, kind: "pp", label: m.title, imported: m.id }));
    st.rows = more ? st.rows.concat(rows) : rows;
    st.total = r.total; st.ppImported = r.imported; st.ppAll = r.all; st.error = "";
  } catch (err) { if (seq !== reqSeq) return; st.error = err.message; st.rows = []; st.total = 0; }
  renderFacets(); renderResults();
}
function renderPPFacets() {
  const all = st.ppAll ?? st.total, imp = st.ppImported ?? 0;
  $("#as-kinds").innerHTML = [["", "the whole collection", all], ["missing", "not imported", all - imp], ["imported", "in the library", imp]]
    .map(([k, label, n]) => `<button class="chip ${st.kind === k ? "on" : ""}" data-kind="${k}">${label}<small>${n}</small></button>`).join("");
}
async function ppDetail(cid, el) {
  const m = st.rows.find((r) => r.id === cid) || { cid, title: cid, id: cid };
  el.innerHTML = `
    <div class="as-dhead"><div class="as-dtitle">${esc(m.title)}</div><button class="small ghost" data-wide title="widen / narrow the panel">⤢</button></div>
    <div class="as-dsub"><span class="tag">poly pizza</span>${m.imported ? '<span class="tag ok">in the library</span>' : ""}<span class="mono sub">${esc(cid.replace(/^polypizza:/, ""))}</span></div>
    <div class="as-fslabel" id="as-fslabel"></div>
    <div class="as-preview" id="as-preview"><div class="as-3d"></div><div class="as-3dinfo sub"></div></div>
    <div class="as-form" data-imp>${m.imported
      ? `<div>Imported as <a href="#" data-open="${esc(m.imported)}">${esc(m.imported)}</a>.</div>`
      : `<div class="as-frow"><span class="sub">import for</span> ${await ownerSelect()} <button class="primary small" data-import>import</button><span class="sub" data-msg></span></div>
         <div class="sub">The same extraction placing it does (bounds, rig, figure attributes), without placing it.</div>`}</div>
    ${section("About", kv([["title", esc(m.title)], ["creator", esc(m.creator)], ["pack", esc(m.pack)],
      ["link", m.link ? `<a href="${esc(m.link)}" target="_blank" rel="noopener">${esc(m.link)}</a>` : ""]]))}`;
  const info = $(".as-3dinfo", el);
  viewer = new ModelViewer($(".as-3d", el), ppURL(cid), {
    onInfo: (i) => { info.innerHTML = i.error ? `<span class="err">${esc(i.error)}</span>` : `${i.meshes} mesh${i.meshes === 1 ? "" : "es"} · ${i.tris.toLocaleString()} tris · ${i.size.map((x) => x.toFixed(2)).join(" × ")}${i.clips ? ` · ${i.clips} clip${i.clips === 1 ? "" : "s"}` : ""}`; },
  });
  fsLabel();
  const open = (id) => { setSource(""); select(id); };
  el.querySelector("[data-open]")?.addEventListener("click", (e) => { e.preventDefault(); open(m.imported); });
  el.querySelector("[data-import]")?.addEventListener("click", async (e) => {
    const owner = $("[data-owner]", el).value, msg = $("[data-msg]", el);
    localStorage.setItem(OWNER_KEY, owner);
    e.target.disabled = true; msg.textContent = "extracting…";
    try {
      const r = await post(W("admin/polypizza/import"), { cid, owner });
      m.imported = r.id; st.ppImported = (st.ppImported || 0) + (r.existing ? 0 : 1); ownerCache = null;
      renderFacets(); renderResults();
      $("[data-imp]", el).innerHTML = `<div>${r.existing ? "Already" : "Imported"} as <a href="#" data-open="${esc(r.id)}">${esc(r.label || r.id)}</a> for ${esc(r.owner)}.</div>`;
      el.querySelector("[data-open]").addEventListener("click", (ev) => { ev.preventDefault(); open(r.id); });
    } catch (err) { msg.innerHTML = `<span class="err">${esc(err.message)}</span>`; e.target.disabled = false; }
  });
}

// ---- tools: gc (report, then confirm) and the heavy jobs, each as the real command in an ops terminal.
async function toolsPanel() {
  const el = panelShell("Catalog tools", `<div class="as-form">
    <div class="as-lhead">Clean up (gc)</div>
    <div class="sub">Files in the asset store that no row and no world on disk points at, and rows whose file is gone.
      Reports first; deleting takes a catalog snapshot first.</div>
    <div class="as-frow"><button class="small" data-gc>find them</button><span class="sub" data-gcmsg></span></div>
    <div data-gcout></div>
    <div class="as-lhead">Stale retargets</div>
    <div class="sub">Retargeted clips the room never reuses: made by an older converter, with no rig signature, or
      whose source is gone. Removing them takes a catalog snapshot first; their sources are untouched, and a figure
      that plays one again gets a fresh retarget.</div>
    <div class="as-frow"><button class="small" data-rt>find them</button><span class="sub" data-rtmsg></span></div>
    <div data-rtout></div>
    <div class="as-lhead">Snapshots</div>
    <div class="sub">Copies of the whole catalog, taken before every delete, sweep, removal, restore and writing job (the
      newest are kept). Restoring one replaces the catalog live; the current state is snapshotted first, so a restore can be undone.
      Worlds are untouched.</div>
    <div class="as-frow"><button class="small" data-snaps>list them</button><span class="sub" data-snmsg></span></div>
    <div data-snout></div>
    <div class="as-lhead">Jobs</div>
    <div class="sub">Each opens a terminal tab running the real command. One that writes the catalog takes a snapshot first.</div>
    <div data-jobs class="sub">loading…</div></div>`);
  const gcOut = $("[data-gcout]", el), gcMsg = $("[data-gcmsg]", el);
  $("[data-gc]", el).onclick = async () => {
    gcMsg.textContent = "reading every world…"; gcOut.innerHTML = "";
    try {
      const r = await post(W("admin/gc"), {});
      gcMsg.textContent = "";
      if (!r.files.length && !r.rows.length) { gcOut.innerHTML = `<div class="sub">Nothing to collect (${r.present} files, ${r.docs} world documents read).</div>`; return; }
      gcOut.innerHTML = `<div>${r.files.length} unreferenced file${r.files.length === 1 ? "" : "s"}, ${fmtBytes(r.bytes)}${r.rows.length ? `, and ${r.rows.length} row${r.rows.length === 1 ? "" : "s"} with no file` : ""} (${r.docs} world documents read).</div>
        <div class="as-gclist mono sub">${r.files.slice(0, 30).map((f) => `<div>${esc(f.name)} · ${fmtBytes(f.size)}</div>`).join("")}${r.files.length > 30 ? `<div>… ${r.files.length - 30} more</div>` : ""}
          ${r.rows.slice(0, 20).map((x) => `<div>row ${esc(x.label || x.id)} (no file)</div>`).join("")}</div>
        <div class="as-frow"><button class="small danger" data-sweep>delete them</button></div>`;
      $("[data-sweep]", gcOut).onclick = async (e) => {
        e.target.disabled = true; gcMsg.textContent = "deleting…";
        try {
          const s = await post(W("admin/gc/sweep"));
          gcMsg.textContent = ""; gcOut.innerHTML = `<div>Deleted ${s.deleted} files (${fmtBytes(s.bytes)})${s.rows_deleted ? ` and ${s.rows_deleted} rows` : ""}.${s.snapshot ? ` <span class="mono sub">snapshot: ${esc(s.snapshot)}</span>` : ""}</div>`;
          load(false);
        } catch (err) { gcMsg.innerHTML = `<span class="err">${esc(err.message)}</span>`; }
      };
    } catch (err) { gcMsg.innerHTML = `<span class="err">${esc(err.message)}</span>`; }
  };
  const rtOut = $("[data-rtout]", el), rtMsg = $("[data-rtmsg]", el);
  $("[data-rt]", el).onclick = async () => {
    rtMsg.textContent = "looking…"; rtOut.innerHTML = "";
    try {
      const r = await get(W("admin/retargets"));
      rtMsg.textContent = "";
      if (!r.stale.length) { rtOut.innerHTML = `<div class="sub">None: all ${r.total} retargeted clips are current.</div>`; return; }
      const by = {}; r.stale.forEach((x) => (by[x.why] ||= []).push(x));
      rtOut.innerHTML = `<div>${r.stale.length} of ${r.total} retargeted clips are stale.</div>
        <div class="as-gclist sub">${Object.entries(by).map(([why, xs]) => `<div><b>${xs.length}</b> ${esc(why)}</div>${xs.slice(0, 12).map((x) =>
          `<div class="mono">· <a href="#assets/${esc(x.id)}" data-asset="${esc(x.id)}">${esc(x.label || x.id)}</a></div>`).join("")}${xs.length > 12 ? `<div class="mono">· … ${xs.length - 12} more</div>` : ""}`).join("")}</div>
        <div class="as-frow"><button class="small danger" data-rtgo>remove them</button></div>`;
      $("[data-rtgo]", rtOut).onclick = async (e) => {
        e.target.disabled = true; rtMsg.textContent = "removing…";
        try {
          const x = await post(W("admin/retargets/remove"));
          rtMsg.textContent = ""; rtOut.innerHTML = `<div>Removed ${x.removed}.${x.snapshot ? ` <span class="mono sub">snapshot: ${esc(x.snapshot)}</span>` : ""}</div>`;
          load(false);
        } catch (err) { rtMsg.innerHTML = `<span class="err">${esc(err.message)}</span>`; }
      };
    } catch (err) { rtMsg.innerHTML = `<span class="err">${esc(err.message)}</span>`; }
  };
  const snOut = $("[data-snout]", el), snMsg = $("[data-snmsg]", el);
  const listSnaps = async () => {
    snMsg.textContent = "reading…"; snOut.innerHTML = "";
    try {
      const r = await get(W("admin/snapshots"));
      snMsg.textContent = "";
      if (!r.snapshots.length) { snOut.innerHTML = `<div class="sub">None yet.</div>`; return; }
      snOut.innerHTML = `<div class="as-gclist">${r.snapshots.map((x) => `<div class="as-snap" data-name="${esc(x.name)}">
          <span>${esc(x.why.replace(/-/g, " "))}</span> <span class="sub">${fmtAgo(x.at)} · ${fmtBytes(x.size)}</span>
          <button class="small ghost" data-plan>restore…</button><div data-snplan></div></div>`).join("")}</div>`;
      snOut.querySelectorAll(".as-snap").forEach((row) => {
        const box = $("[data-snplan]", row), name = row.dataset.name;
        $("[data-plan]", row).onclick = async () => {
          box.innerHTML = `<div class="sub">comparing with the catalog now…</div>`;
          try {
            const { plan: p } = await post(W("admin/snapshots/restore"), { name });
            box.innerHTML = `<div class="as-confirm"><b>Restore this snapshot?</b><ul>
              <li>${p.rows_then} rows then, ${p.rows_now} now.</li>
              <li>${p.back} come back${p.back_sample.length ? `: <span class="mono sub">${p.back_sample.map(esc).join(", ")}${p.back > p.back_sample.length ? " …" : ""}</span>` : ""}.</li>
              ${p.back_without_file ? `<li class="err">${p.back_without_file} of them have no file any more (gc removed it): they come back as rows only.</li>` : ""}
              <li ${p.dropped ? 'class="err"' : ""}>${p.dropped} made since go${p.dropped_sample.length ? `: <span class="mono sub">${p.dropped_sample.map(esc).join(", ")}${p.dropped > p.dropped_sample.length ? " …" : ""}</span>` : ""}.</li>
              <li class="sub">Edits and shares since (labels, tags, ratings, owners) go back too. Worlds keep what they placed. The current catalog is snapshotted first.</li></ul>
              <button class="small danger" data-go>restore it</button> <button class="small ghost" data-no>cancel</button></div>`;
            $("[data-no]", box).onclick = () => (box.innerHTML = "");
            $("[data-go]", box).onclick = async (e) => {
              e.target.disabled = true;
              try {
                const x = await post(W("admin/snapshots/restore"), { name, confirm: true });
                box.innerHTML = `<div>Restored: ${x.rows} rows. <span class="mono sub">the state before it: ${esc(x.snapshot.split("/").pop())}</span></div>`;
                load(false);
              } catch (err) { box.innerHTML = `<div class="err">${esc(err.message)}</div>`; }
            };
          } catch (err) { box.innerHTML = `<div class="err">${esc(err.message)}</div>`; }
        };
      });
    } catch (err) { snMsg.innerHTML = `<span class="err">${esc(err.message)}</span>`; }
  };
  $("[data-snaps]", el).onclick = listSnaps;
  const jobsEl = $("[data-jobs]", el);
  let j;
  try { j = await get("/api/jobs"); } catch (err) { jobsEl.innerHTML = `<span class="err">${esc(err.message)}</span>`; return; }
  jobsEl.innerHTML = j.jobs.map((x) => `<div class="as-job"><button class="small" data-job="${x.job}">${x.job}</button> <span class="sub">${esc(x.about)}</span>
    ${x.job === "refresh-models" ? `<label class="cb sub"><input type="checkbox" data-force> --force</label>` : ""}
    ${x.job === "import-capture" ? `<div class="as-frow"><select data-capture>${j.captures.map((c) => `<option>${esc(c)}</option>`).join("")}</select>
      <label class="cb sub"><input type="checkbox" data-commit> commit (otherwise a dry run)</label></div>` : ""}
    ${x.job === "retarget-clips" ? `<div class="as-frow"><input data-rsrc placeholder="figure A id (its shipped clips)">
      → <input data-rdst placeholder="figure B id (gets them)" value="${esc(st.sel || "")}">
      <label class="sub">max <input data-rmax type="number" min="0" value="0" style="width:4em"></label>
      <label class="cb sub"><input type="checkbox" data-rcommit> commit (otherwise a dry run)</label></div>` : ""}</div>`).join("");
  jobsEl.querySelectorAll("[data-job]").forEach((b) => b.onclick = async () => {
    const body = { job: b.dataset.job, force: !!$("[data-force]", jobsEl)?.checked && b.dataset.job === "refresh-models" };
    if (body.job === "import-capture") { body.capture = $("[data-capture]", jobsEl).value; body.commit = $("[data-commit]", jobsEl).checked; }
    if (body.job === "retarget-clips") { body.source = $("[data-rsrc]", jobsEl).value.trim(); body.target = $("[data-rdst]", jobsEl).value.trim(); body.max = +$("[data-rmax]", jobsEl).value || 0; body.commit = $("[data-rcommit]", jobsEl).checked; }
    b.disabled = true;
    try {
      const r = await post("/api/jobs", body);
      setTimeout(() => window.showTab?.(r.proc.id), 200);           // ops.js: the terminal tab for it
    } catch (err) { b.insertAdjacentHTML("afterend", ` <span class="err">${esc(err.message)}</span>`); }
    b.disabled = false;
  });
}

// ------------------------------------------------------------------------------------------- entry
function fromHash() {
  const m = location.hash.match(/^#assets(?:\/([^?]+))?(?:\?(.*))?$/);
  if (!m) return null;
  const p = new URLSearchParams(m[2] || ""), f = {};
  for (const k of FILTERS) f[k] = p.get(k) ?? "";
  f.favorite = f.favorite === "1"; f.retired = f.retired === "1";
  f.sort ||= "recent"; f.view ||= "auto";
  return { id: m[1] ? decodeURIComponent(m[1]) : null, f };
}

function applyFilters(f) {
  const changed = FILTERS.some((k) => st[k] !== f[k]);
  Object.assign(st, f);
  $("#as-q").value = st.q; $("#as-sort").value = st.sort; $("#as-fav").checked = st.favorite; $("#as-retired").checked = st.retired;
  return changed;
}

window.OpsAssets = {
  activate() {
    const h = fromHash(), first = !root;
    if (first) build();
    const changed = h ? applyFilters(h.f) : false;
    if (first || changed) load(false);
    if (h && h.id && h.id !== st.sel) select(h.id, { push: false });
    else if (!h) history.replaceState(null, "", hashFor());
    viewer?.stage?.resize();
    replan();
  },
  deactivate() { viewer?.setPlaying?.(false); tq.setOrder([]); },
  get viewer() { return viewer; },                                // for probing the tab from a test browser
};
// Fullscreen (§7.2): the preview alone over the whole browser window, no side, top or bottom bars. A
// double-click on a result (or on the preview) opens it; left and right step through the results in it;
// Escape leaves it.
function setFull(on) {
  st.full = on;
  root.classList.toggle("fs", on);
  document.documentElement.classList.toggle("as-fs-on", on);
  const img = $("#as-preview .as-img", root);                // a picture shows at full size there
  if (img && st.sel) img.src = on ? bytesURL(st.sel) : W(`admin/assets/${encodeURIComponent(st.sel)}/thumb?w=640`);
  fsLabel();
  viewer?.stage?.resize(); replan();
}
function fsLabel() {
  const lab = $("#as-fslabel", root); if (!lab) return;
  const at = st.rows.findIndex((r) => r.id === st.sel), row = st.rows[at];
  lab.innerHTML = st.full ? `<b>${esc(row?.label || st.sel || "")}</b> <span class="sub">${at >= 0 ? `${at + 1} / ${st.rows.length}` : ""} · ← → · Esc</span>` : "";
}
function setWide(on) { st.wide = on; root.classList.toggle("wide", on); viewer?.stage?.resize(); replan(); }

// ------------------------------------------------------------------------------------------ keyboard
// Arrows walk the results as they are laid out: left and right one card, up and down one row of the grid
// (one row of the list). Widened (⤢), the panel covers the results, so left and right walk them in order and
// it stays widened. Escape narrows it. Never while typing in a field, and never with a modifier held.
function columns() {
  const cards = $("#as-results").querySelectorAll(".as-card");
  if (!cards.length) return 1;
  const top = cards[0].offsetTop;
  let n = 0; while (n < cards.length && cards[n].offsetTop === top) n++;
  return Math.max(1, n);
}
function step(e) {
  if (!st.rows.length) return false;
  const flat = st.wide || st.full, grid = viewMode() === "grid" && !flat;
  const d = { ArrowLeft: -1, ArrowRight: 1,
              ArrowUp: flat ? 0 : grid ? -columns() : -1, ArrowDown: flat ? 0 : grid ? columns() : 1 }[e.key];
  if (!d) return false;
  const at = st.rows.findIndex((r) => r.id === st.sel);
  const next = at < 0 ? visibleRange()[0] : at + d;
  if (next < 0 || next >= st.rows.length) return true;            // at an end: swallow it, go nowhere
  const id = st.rows[next].id;
  select(id);
  root.querySelector(`[data-asset="${CSS.escape(id)}"]`)?.closest(".as-card, tr")?.scrollIntoView({ block: "nearest" });
  return true;
}
addEventListener("keydown", (e) => {
  if (!root?.closest(".pane.active") || e.altKey || e.ctrlKey || e.metaKey) return;
  if (e.key === "Escape" && st.full) { e.preventDefault(); setFull(false); return; }   // from anywhere
  if (e.key === "Escape" && st.multi.size && root?.closest(".pane.active")) { e.preventDefault(); st.multi.clear(); renderResults(); if (st.sel) select(st.sel, { push: false }); else $("#as-detail").innerHTML = ""; return; }
  if (/INPUT|SELECT|TEXTAREA/.test(e.target.tagName) || e.target.isContentEditable) return;
  if (e.key === "Escape" && st.wide) { e.preventDefault(); setWide(false); return; }
  if (e.key.startsWith("Arrow") && step(e)) e.preventDefault();
});
addEventListener("keydown", (e) => {
  if (e.code !== "Space" || !root?.closest(".pane.active") || /INPUT|SELECT|TEXTAREA|BUTTON/.test(e.target.tagName)) return;
  const btn = $('[data-c="play"], [data-f="play"]:not([disabled])', root);
  if (!btn) return;
  e.preventDefault(); btn.click();
});
document.dispatchEvent(new Event("ops-assets-ready"));
