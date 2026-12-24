// Conjure WebXR client.
// Connects to the world server's state channel, renders the snapshot, and applies patches live by
// mapping the declarative world model onto A-Frame entities/components.
// See docs/architecture.md §3 (channels), §4 (world model), §5 (patch protocol); docs/specs/worlds-surfaces.md
// for the room/AR pieces (real surfaces, immersion, capture).
(function () {
  "use strict";

  // The single default "informational" / heads-up color — used for surface edges, annotation labels,
  // the re-localizing hint, and the default for future heads-up UI. Edge/annotation colors stay
  // overridable per-world (environment.room.edgeColor / annotationColor); this is just their default.
  var INFO_COLOR = "#35e0ff";

  // Mirror a diagnostic line to the console + the server (POST /client_log → temp/conjure.log), so
  // headset-side logs are captured without remote browser debugging. Gated by a server-injected flag
  // (window.CONJURE_DEBUG_LOG ← settings.debug_log); when off, nothing is logged or sent.
  function debugLog(tag, msg, on) {
    if (on === undefined) on = window.CONJURE_DEBUG_LOG;   // callers may gate on a different flag (e.g. registration)
    if (!on) return;
    console.log("[conjure][" + tag + "] " + msg);
    try {
      fetch("/client_log", { method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ tag: tag, msg: msg }) }).catch(function () {});
    } catch (e) { /* never let logging break a frame */ }
  }

  // --- geometry event log (docs/backlogs/spaces-geometry.md — "Instrumentation") -------------------------
  // Always-on and CHANGE-gated: a settled room emits NOTHING, so this can be left on for weeks. That is the
  // whole point — the symptoms it exists for (a surface dropping out and coming back uncoloured; one room's
  // floor sitting a few inches high) are noticed DAYS later, by which time --debug-registration was off.
  //
  // BATCHED, never one fetch per event. `debugLog` does a fetch per line, which is exactly why the jitter
  // probes had to be decoupled from the registration diagnostics (spec §10) — the measurement was
  // contaminating the measurement. Events accumulate in memory and flush on a timer, so the per-event cost
  // is an array push and the per-flush cost is one POST every few seconds.
  var geoSid = "s_" + Math.random().toString(36).slice(2, 8);   // one page-load; groups a session's lines
  var geoQ = [], geoTimer = null, GEO_FLUSH_MS = 5000, GEO_MAX_Q = 100;
  function geoFlush() {
    geoTimer = null;
    if (!geoQ.length) return;
    var batch = geoQ; geoQ = [];
    try {
      fetch("/geometry_log", { method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ sid: geoSid, events: batch }) }).catch(function () {});
    } catch (e) { /* never let logging break a frame */ }
  }
  /**
   * Record one geometry event. `ev` is a dotted name; `fields` is whatever that event needs.
   * TAKES OWNERSHIP of `fields` — it is stamped and queued, not copied, so callers pass a fresh literal.
   * Deliberate: the GC-pause theory in the jitter investigation is unconfirmable on Quest, so a probe that
   * allocates a second object per event is a cost we can neither measure nor justify.
   */
  function geoLog(ev, fields) {
    if (!window.CONJURE_GEOMETRY_LOG) return;
    var rec = fields || {};
    rec.ev = ev; rec.ct = Date.now();
    geoQ.push(rec);
    // A burst (a whole space re-minting) shouldn't sit in memory for the full window, and shouldn't grow
    // without bound if the server is unreachable either.
    if (geoQ.length >= GEO_MAX_Q) { if (geoTimer) clearTimeout(geoTimer); geoFlush(); return; }
    if (!geoTimer) geoTimer = setTimeout(geoFlush, GEO_FLUSH_MS);
  }
  // Don't lose the tail of a session: the interesting events cluster around leaving AR / closing the page.
  if (typeof window !== "undefined" && window.addEventListener) {
    window.addEventListener("pagehide", geoFlush);
    window.addEventListener("beforeunload", geoFlush);
  }
  /** Round to mm for the log — floor heights are the payload and 3 dp is well past sensor precision. */
  function mm(v) { return Math.round((+v || 0) * 1000) / 1000; }

  // How much of the persisted room must be present before a capture is trusted to assign identity, and how
  // many captures to wait for it. 0.6 sits well above the partial captures that caused re-mints (4/58 and
  // 16/58 = 7% and 28%) and well below full, so a couple of genuinely-missing surfaces never block. The
  // patience is a deadlock escape, not a tuning knob — see the LOAD GATE.
  var LOAD_FRAC = 0.6, LOAD_PATIENCE = 15;

  // How many surfaces make a space (WM.ROOM_MIN, one definition for both senses). The server's copy is
  // authoritative and injected; the defaults cover a server-less page. Read by the load gate, the void
  // frame gate, the no-match selection vote — and, server-side, the >50% prune guard.
  var ROOM_MIN = { surfaces: +window.CONJURE_SPACE_MIN_SURFACES || window.WorldModel.ROOM_MIN.surfaces,
                   walls: +window.CONJURE_SPACE_MIN_WALLS || window.WorldModel.ROOM_MIN.walls };
  // What counts as a STRUCTURAL move of a surface, as opposed to per-capture drift — the same two numbers
  // the server's `_surface_changes` applies (injected from `conjure/config.py`, so they cannot drift apart).
  var STRUCT_MOVE = { m: +window.CONJURE_STRUCT_MOVE_M || 0.5, deg: +window.CONJURE_STRUCT_ROT_DEG || 20 };

  // The VOID-world sibling (WM.voidFrameGate). Same 0.6 fraction, but a shorter patience and an absolute
  // wall floor. Patience is shorter because a void world holds the PREVIOUS frame while it waits — content
  // sits displaced, which is worse to sit in than the captured-space case (which shows honest passthrough)
  // — and 8 captures is already ~14 s. The wall floor is ROOM_MIN.walls, from the measurement: at 4 of 30
  // verticals the golden room's frame was 180° out, at 16 it was right, and 6 is the floor below which no
  // amount of apparent stability should be believed.
  var VOID_GATE = { frac: 0.6, minWalls: ROOM_MIN.walls, patience: 8 };

  // Compact wire form for the geometry worker (fix/pops-and-jitters): send only the fields SpaceSnap.register
  // reads, as plain numbers, so a capture's planes + reference constellation cross to the worker in a few KB.
  function serCur(c) { var p = c.pos; return { p: [p.x, p.y, p.z], nyaw: c.nyaw, sem: c.sem, orient: c.orient, ext: [c.ext[0], c.ext[1]] }; }
  function serRef(r) { var p = r.pos; return { id: r.id, p: [p.x, p.y, p.z], nyaw: r.nyaw, sem: r.sem, orient: r.orient, ext: [r.ext[0], r.ext[1]] }; }

  // Custom component: a flat grid of lines in the entity's local X-Y plane (rotate -90 on X for a
  // floor). Used for the holodeck grid; also available to generated content.
  if (window.AFRAME && !AFRAME.components.grid) {
    AFRAME.registerComponent("grid", {
      schema: {
        width: { default: 20 },
        height: { default: 20 },
        cell: { default: 1 },
        color: { default: "#ffffff" },
      },
      init: function () {
        var THREE = AFRAME.THREE, d = this.data, pts = [], hw = d.width / 2, hh = d.height / 2, i;
        for (i = -hw; i <= hw + 1e-6; i += d.cell) pts.push(i, -hh, 0, i, hh, 0);
        for (i = -hh; i <= hh + 1e-6; i += d.cell) pts.push(-hw, i, 0, hw, i, 0);
        var geo = new THREE.BufferGeometry();
        geo.setAttribute("position", new THREE.Float32BufferAttribute(pts, 3));
        this.el.setObject3D("grid", new THREE.LineSegments(geo, new THREE.LineBasicMaterial({ color: d.color })));
      },
      remove: function () { this.el.removeObject3D("grid"); },
    });
  }

  // Outline for a real surface: a bright line loop around the plane's border. Drawn as an
  // always-on-top overlay (depthTest off, high renderOrder) so EVERY surface's edges show —
  // otherwise a surface facing away from you occludes its own outline (you'd see only the floor's).
  // The result is a full room wireframe with crisp corners and ceiling joins.
  if (window.AFRAME && !AFRAME.components["surface-edges"]) {
    AFRAME.registerComponent("surface-edges", {
      schema: { width: { default: 1 }, height: { default: 1 }, color: { default: "#35e0ff" },
                opacity: { default: 1 }, visible: { default: true } },
      update: function () {
        var THREE = AFRAME.THREE, d = this.data, hw = d.width / 2, hh = d.height / 2;
        this.el.removeObject3D("edges");
        var pts = [-hw, -hh, 0, hw, -hh, 0, hw, hh, 0, -hw, hh, 0, -hw, -hh, 0];
        var geo = new THREE.BufferGeometry();
        geo.setAttribute("position", new THREE.Float32BufferAttribute(pts, 3));
        var mat = new THREE.LineBasicMaterial({
          color: d.color, opacity: d.opacity, depthTest: false, depthWrite: false, transparent: true });
        var line = new THREE.Line(geo, mat);
        line.renderOrder = 999;   // after the fills, so edges are never hidden by a surface
        line.visible = d.visible;
        this.el.setObject3D("edges", line);
      },
      remove: function () { this.el.removeObject3D("edges"); },
    });
  }

  // Custom geometry: a wall rectangle with rectangular openings cut out of it. The openings come from
  // space-snap (snapInsets) as {x, y, w, h} in the wall's local X-Y frame — doors/windows cut through so
  // you can see into the next room / outside. They arrive as a component-string-safe list of "x y w h"
  // groups (space/comma separated — no ':' or ';' to clash with A-Frame's parser). A door reaching the
  // floor sits flush against the wall's bottom edge, which would break ShapeGeometry triangulation, so
  // each opening is kept a hair (M) inside the outline.
  if (window.AFRAME && !AFRAME.geometries["holed-wall"]) {
    AFRAME.registerGeometry("holed-wall", {
      schema: {
        width: { default: 1, min: 0 },
        height: { default: 1, min: 0 },
        holes: { default: "" },   // "x y w h, x y w h, …" in wall-local metres
      },
      init: function (data) {
        var THREE = AFRAME.THREE, hw = data.width / 2, hh = data.height / 2, M = 0.02;
        var shape = new THREE.Shape();   // outer contour, counter-clockwise
        shape.moveTo(-hw, -hh); shape.lineTo(hw, -hh); shape.lineTo(hw, hh); shape.lineTo(-hw, hh); shape.lineTo(-hw, -hh);
        var clamp = function (v, lo, hi) { return v < lo ? lo : v > hi ? hi : v; };
        (data.holes ? data.holes.split(",") : []).forEach(function (g) {
          var p = g.trim().split(/\s+/).map(Number);
          if (p.length < 4 || p.some(function (n) { return isNaN(n); })) return;
          var ohw = p[2] / 2, ohh = p[3] / 2;
          var x0 = clamp(p[0] - ohw, -hw + M, hw - M), x1 = clamp(p[0] + ohw, -hw + M, hw - M);
          var y0 = clamp(p[1] - ohh, -hh + M, hh - M), y1 = clamp(p[1] + ohh, -hh + M, hh - M);
          if (x1 - x0 < 1e-3 || y1 - y0 < 1e-3) return;
          var path = new THREE.Path();     // hole, wound clockwise (opposite the contour)
          path.moveTo(x0, y0); path.lineTo(x0, y1); path.lineTo(x1, y1); path.lineTo(x1, y0); path.lineTo(x0, y0);
          shape.holes.push(path);
        });
        var geo = new THREE.ShapeGeometry(shape);
        // ShapeGeometry emits UVs in shape (metre) coordinates; remap to 0..1 across the wall so a
        // director's wall texture maps like it would on a plain <a-plane>.
        var uv = geo.attributes.uv;
        for (var i = 0; i < uv.count; i++) uv.setXY(i, (uv.getX(i) + hw) / data.width, (uv.getY(i) + hh) / data.height);
        uv.needsUpdate = true;
        this.geometry = geo;
      },
    });
  }

  // Show/hide a surface's FILL (plane mesh) without hiding the entity — so child labels and the edge
  // outline still render in AR (where the fill is hidden so passthrough shows the real space). The
  // edges are governed independently by `surface-edges` (room.edgesVisible). Re-applies when the mesh
  // is (re)created (object3dset), handling A-Frame's async setup.
  if (window.AFRAME && !AFRAME.components["fill-visible"]) {
    AFRAME.registerComponent("fill-visible", {
      schema: { default: true },
      init: function () {
        var self = this;
        this.el.addEventListener("object3dset", function () { self.apply(); });
      },
      update: function () { this.apply(); },
      apply: function () {
        var m = this.el.getObject3D("mesh"); if (m) m.visible = this.data;
      },
    });
  }

  // Render an entity's meshes "on top" (depthTest off, high renderOrder) so they're never occluded
  // or depth-culled — the edges use this and show in the Quest where normal-depth labels didn't.
  if (window.AFRAME && !AFRAME.components.overlay) {
    AFRAME.registerComponent("overlay", {
      init: function () { var s = this; this.el.addEventListener("object3dset", function () { s.apply(); }); this.apply(); },
      apply: function () {
        this.el.object3D.traverse(function (o) {
          if (o.material) { o.material.depthTest = false; o.material.needsUpdate = true; }
          o.renderOrder = 1000;
        });
      },
    });
  }

  // Keep an entity turned to face the camera (for readable surface labels regardless of the
  // surface's orientation). Cheap: just a lookAt per frame, only on annotation labels.
  if (window.AFRAME && !AFRAME.components.billboard) {
    AFRAME.registerComponent("billboard", {
      // yaw: keep the entity upright and rotate only about the vertical axis — so a tall free-standing
      //   picture faces you without tipping its top toward you when you look up/down. Default off = full
      //   face-camera lookAt, which is what the surface labels want.
      schema: { yaw: { type: "boolean", default: false } },
      tick: function () {
        var cam = this.el.sceneEl && this.el.sceneEl.camera;
        if (!cam) return;
        this._t = this._t || new AFRAME.THREE.Vector3();
        cam.getWorldPosition(this._t);
        if (this.data.yaw) {                 // flatten the target to our own height → look stays horizontal
          this._w = this._w || new AFRAME.THREE.Vector3();
          this.el.object3D.getWorldPosition(this._w);
          this._t.y = this._w.y;
        }
        this.el.object3D.lookAt(this._t);   // A-Frame text reads correctly after lookAt (no flip)
      },
    });
  }

  // Show a packed stereo image (side-by-side or top-bottom) with true per-eye depth in XR. The trick is
  // render layers: three.js gives the left XR eye-camera layers {0,1} and the right {0,2}. We build two
  // half-UV eye meshes (left→layer 1, right→layer 2) so each eye sees its own half; the original
  // full-texture mesh stays on layer 0 for the 2D/desktop view and is parked on an unused layer while
  // presenting. All local to each client — never touches shared state, so it's correct for multi-user.
  if (window.AFRAME && !AFRAME.components.stereo) {
    AFRAME.registerComponent("stereo", {
      schema: { layout: { default: "sbs" } },   // "sbs" (left|right) | "tb" (top/bottom, top = left eye)
      init: function () {
        this._maybeBuild = this._maybeBuild.bind(this);
        this._sync = this._sync.bind(this);
        // Build once BOTH the mesh (object3dset) and its texture (materialtextureloaded) exist; either can
        // arrive first, and the mesh can be replaced later (geometry rebuild), so we listen to both and
        // rebuild idempotently. Scene listeners are added here ONCE and only removed in remove().
        this.el.addEventListener("object3dset", this._maybeBuild);
        this.el.addEventListener("materialtextureloaded", this._maybeBuild);
        var sc = this.el.sceneEl;
        if (sc) { sc.addEventListener("enter-vr", this._sync); sc.addEventListener("exit-vr", this._sync); }
        this._maybeBuild();
      },
      update: function () { this._teardown(); this._maybeBuild(); },   // e.g. layout changed → rebuild
      remove: function () {
        this.el.removeEventListener("object3dset", this._maybeBuild);
        this.el.removeEventListener("materialtextureloaded", this._maybeBuild);
        var sc = this.el.sceneEl;
        if (sc) { sc.removeEventListener("enter-vr", this._sync); sc.removeEventListener("exit-vr", this._sync); }
        this._teardown();
      },
      _teardown: function () {
        if (this._eyes) this._eyes.forEach(function (m) { if (m.parent) m.parent.remove(m); });
        this._eyes = null; this._builtMesh = null;
      },
      _maybeBuild: function () {
        var mesh = this.el.getObject3D("mesh");
        if (!mesh || !mesh.material || !mesh.material.map) return;   // need the mesh AND a loaded texture
        if (this._builtMesh === mesh && this._eyes) { this._sync(); return; }  // already built for this mesh
        this._teardown();                                            // mesh was replaced → drop stale eyes
        var THREE = AFRAME.THREE, tb = this.data.layout === "tb", base = mesh.material.map;
        var halfMap = function (offX, offY) {          // a texture clone sampling just one eye's half
          var t = base.clone(); t.needsUpdate = true;
          t.repeat.set(tb ? 1 : 0.5, tb ? 0.5 : 1);
          t.offset.set(offX, offY);
          return t;
        };
        var eyeMesh = function (map) {
          var mat = mesh.material.clone(); mat.map = map;
          mat.side = THREE.FrontSide;   // NEVER double-sided: the back face renders mirrored → broken stereo
          mat.needsUpdate = true;
          var m = new THREE.Mesh(mesh.geometry, mat);   // shares geometry + transform with the base mesh
          mesh.add(m);
          return m;
        };
        // UV origin is bottom-left, so for top-bottom the LEFT eye (top half) is offset y = 0.5.
        this._eyes = [eyeMesh(halfMap(0, tb ? 0.5 : 0)), eyeMesh(halfMap(tb ? 0 : 0.5, 0))];
        this._builtMesh = mesh;
        this._sync();
      },
      _sync: function () {   // toggle full-mesh (2D) vs eye-meshes (XR) by which cameras' layers they sit on
        if (!this._eyes) return;
        var sc = this.el.sceneEl, mesh = this.el.getObject3D("mesh");
        // isPresenting is the canonical WebXR flag (true for immersive AR *and* VR); is('vr-mode') is a
        // fallback for A-Frame builds that set the state slightly differently.
        var presenting = !!(sc && ((sc.renderer && sc.renderer.xr && sc.renderer.xr.isPresenting) ||
                                   (sc.is && sc.is("vr-mode"))));
        if (presenting) {
          if (mesh) mesh.layers.set(3);          // park the full mesh where no eye-camera looks
          this._eyes[0].layers.set(1);           // left eye  (camera layers {0,1})
          this._eyes[1].layers.set(2);           // right eye (camera layers {0,2})
        } else {
          // desktop / 2D: show ONE eye (the left) as a normal single picture — the full mesh would
          // otherwise show the whole side-by-side pair squished onto the per-eye-shaped plane.
          if (mesh) mesh.layers.set(3);          // hide the packed full mesh
          this._eyes[0].layers.set(0);           // left eye → the mono camera (layer 0)
          this._eyes[1].layers.set(3);           // hide the right eye
        }
      },
    });
  }

  // Semantics matched by matchInset (host wall + along-slot) rather than matchCost/assignRefs. Module-level
  // because identity, reconstruction AND churn diagnosis all have to agree on the list: a copy that drifts
  // sends an inset through one matcher and explains it with another, which is exactly the fault that hid
  // 69% of surface churn (investigations/surface-churn.md).
  var INSET_SEMS = { "door": 1, "window": 1, "wall art": 1 };

  // ----------------------------------------------------------------- immersion / room state
  // Two axes (docs/specs/worlds-surfaces.md §3): passthrough (real space visible) × surface visibility.
  var presentation = { active: false, passthrough: false, defaultVisible: false,
                       annotations: false, annotationDims: false,
                       edgesVisible: true, edgeColor: INFO_COLOR, edgeOpacity: 1,
                       annotationColor: INFO_COLOR, annotationOpacity: 1,
                       skybox: false, grounded: false };

  // A floating, camera-facing label on a surface: "<semantic> (<friendly id>)", with dimensions only
  // when room.annotationDims is on. Toggled by environment.room.annotations so you can read each
  // surface's name and reference its short id (e.g. "window (12)" → "make 12 blue").
  function setSurfaceLabel(el, on) {
    var lbl = el.querySelector(".surface-label");
    if (!on) { if (lbl) el.removeChild(lbl); return; }
    var num = (el.dataset.fid || el.id || "").match(/(\d+)$/);   // trailing number of the friendly/real id
    var text = "[" + (el.dataset.semantic || "surface") + (num ? " " + num[1] : "") + "]"
      + (presentation.annotationDims && el.dataset.ext ? "\n" + el.dataset.ext : "");
    var style = { value: text, color: presentation.annotationColor, opacity: presentation.annotationOpacity };
    if (lbl) { lbl.setAttribute("text", style); return; }
    // Just the text — camera-facing, double-sided, drawn on top (no background plate).
    lbl = document.createElement("a-entity");
    lbl.setAttribute("class", "surface-label");
    lbl.setAttribute("position", "0 0 0.06");
    lbl.setAttribute("billboard", "");
    lbl.setAttribute("overlay", "");            // draw on top (fixes XR occlusion/depth-culling)
    lbl.setAttribute("text", Object.assign(style, { align: "center", width: 1.3,
      wrapCount: 20, baseline: "center", side: "double" }));
    el.appendChild(lbl);
  }

  function applyRealVisibility(el) {
    // The FILL (plane mesh) shows if the space is active AND (explicit material.visible, else the
    // global default). The ENTITY stays visible whenever the space is active so its annotation label
    // and edge outline (children) can render even in AR where the fill is hidden; only unbounded-VR
    // hides it entirely.
    var explicit = el.dataset.matVisible;
    var fill = presentation.active && (explicit != null ? explicit === "true" : presentation.defaultVisible);
    el.setAttribute("visible", presentation.active);
    el.setAttribute("fill-visible", fill);
  }

  // The surface outline's color/alpha/visibility — global room display state, independent of the fill.
  function applyEdgeStyle(el) {
    el.setAttribute("surface-edges", { color: presentation.edgeColor,
      opacity: presentation.edgeOpacity, visible: presentation.edgesVisible });
  }

  function applyImmersion() {
    if (refused || awaitingSpace || evicted) {   // blanked to passthrough: hide everything renderable
      document.querySelectorAll("[data-scaffold]").forEach(function (el) { el.setAttribute("visible", false); });
      var sky0 = document.getElementById("sky"); if (sky0) sky0.setAttribute("visible", false);
      var g0 = document.getElementById("grounded-sky"); if (g0) g0.setAttribute("visible", false);
      return;
    }
    // The synthetic holodeck shell (grid floor/walls) + the void sky belong ONLY to an EMPTY "unbounded
    // VR" (space inactive AND no chosen skybox). Hide them whenever the space is active — AR passthrough or
    // a virtual room — OR a skybox IS the environment (an outdoor/void world), so the grid never competes
    // with the room or the sky. (In AR the void a-sky would also occlude passthrough, so it's hidden too.)
    var inSpace = presentation.active;
    var showScaffold = !inSpace && !presentation.skybox && !presentation.grounded;   // holodeck only in a bare void
    document.querySelectorAll("[data-scaffold]").forEach(function (el) {
      el.setAttribute("visible", showScaffold);
    });
    // Exception: a custom skybox IMAGE *is* the chosen environment, so keep it visible even with the
    // space active — its opaque sphere deliberately wraps/occludes passthrough so you see the skybox,
    // not the physical room. Only the void color sky is restricted to unbounded VR. A GROUNDED skybox
    // replaces the plain sphere with a ground-projected dome, so when it's active hide the sphere and
    // show the grounded mesh instead (it likewise wraps the scene whenever the space is active).
    var sky = document.getElementById("sky");
    if (sky) sky.setAttribute("visible", !presentation.grounded && (presentation.skybox || !inSpace));
    var grounded = document.getElementById("grounded-sky");
    if (grounded) grounded.setAttribute("visible", presentation.grounded);
    var reals = document.querySelectorAll("[data-real]");
    reals.forEach(function (el) {
      applyRealVisibility(el);
      applyEdgeStyle(el);
      setSurfaceLabel(el, presentation.annotations);
    });
    console.log("[conjure] immersion: active=" + presentation.active + " annotations=" +
      presentation.annotations + " surfaces=" + reals.length);
  }

  // ----------------------------------------------------------------- entity / env rendering
  var root = function () { return document.getElementById("world-root"); };

  // Pure world-model / presence helpers (no DOM/A-Frame) live in world-model.js so they can be strict
  // type-checked + unit-tested; alias them here. See client/world-model.js.
  var WM = window.WorldModel, nest = WM.nest, holesAttr = WM.holesAttr, v3 = WM.v3;

  function ensureEl(id) {
    var el = document.getElementById(id);
    if (!el) {
      el = document.createElement("a-entity");
      el.setAttribute("id", id);
      root().appendChild(el);
    }
    return el;
  }

  // A real surface's MESH + dimensions — the part that rebuilds (and visibly "pops") when re-applied. Split
  // from styling so the render apply-gate (applyEntity) can skip it when the surface hasn't actually moved.
  function applySurfaceGeometry(el, comps) {
    var s = comps.surface || {};
    var ext = s.extent || [1, 1];
    var w = (+ext[0] || 1), h = (+ext[1] || 1);
    el.dataset.ext = w.toFixed(1) + " x " + h.toFixed(1) + " m";   // for the annotation label
    var hs = holesAttr(s.holes);
    el.dataset.holes = hs;
    // Fill weld (--surface-weld, default 2 mm): inflate ONLY the fill by `weld` (split evenly per side) so two
    // independently-triangulated surfaces that ABUT overlap by a hair instead of leaving a float-rounding
    // crack the passthrough flickers through ("noisy static"). The overlap tucks behind the neighbour (a
    // wall's extra mm pokes above the ceiling / behind the perpendicular wall), so it's hidden. The wireframe
    // outline (surface-edges) keeps the TRUE w/h — no overshoot there — so wireframe is unaffected. 0 = off.
    var weld = +window.CONJURE_SURFACE_WELD || 0, fw = w + weld, fh = h + weld;
    if (hs) el.setAttribute("geometry", { primitive: "holed-wall", width: fw, height: fh, holes: hs });
    else el.setAttribute("geometry", { primitive: "plane", width: fw, height: fh });
    el.setAttribute("surface-edges", { width: w, height: h });   // outline at TRUE size (not welded)
  }

  // Time-sliced geometry rebuild (branch fix/pops-and-jitters). applySurfaceGeometry re-triangulates the
  // (holed-)wall mesh — the one expensive per-surface op left in the render. When many surfaces need it in
  // ONE capture (first lay of the whole space, or several shapes crossing tolerance at once) it lands as a
  // ~7-14 ms frame → a dropped frame → the last capture-caused jitter. So `applyEntity` ENQUEUES a rebuild
  // (pose is still applied immediately — positions are always correct) and `pumpGeo`, run every frame from
  // tick, drains a FEW per frame under a small time budget. Meshes materialize progressively over ~100-170 ms
  // instead of one hitch; nothing else depends on the mesh (content placement + snapping use pose/data), so
  // the deferral is purely cosmetic. Coalesced by id (latest comps win); disconnected surfaces are skipped.
  var geoRebuilds = 0;      // [jitter] count of applySurfaceGeometry calls since last PACE (mesh-rebuild rate)
  var geoQueue = [];        // ids awaiting a mesh rebuild (FIFO order of first enqueue)
  var geoPending = {};      // id -> latest comps to rebuild with (coalesced; a re-enqueue just refreshes this)
  var surfDumped = false;   // [surf] diagnostic (--debug-registration): dumped once per room entry (see _renderLocal)
  // Pose-smoothing slew (docs/specs/spaces-geometry.md §9.2): entities currently EASING their transform toward a
  // captured target pose (surfaces AND the content glued to them), so slewPoses walks only what's moving —
  // an idle room adopts no targets and the set stays empty (zero steady-state cost). Cleared on world switch.
  var slewSet = new Set();
  var SLEW_POS_EPS = 0.001;                 // 1 mm  — snap the last sliver exactly + drop from slewSet (§4)
  var SLEW_ANG_EPS = 0.1 * Math.PI / 180;   // ~0.1° — same, for orientation
  var geoBacklogWarnAt = 0; // performance.now() of the last backlog warning (throttle)
  // Enqueue a surface for a deferred mesh rebuild. Coalesced by id: a surface that re-shapes again before the
  // pump reaches it keeps its queue slot and just refreshes its target comps — churn can't inflate the queue
  // or rebuild the same surface twice for one net change.
  function enqueueGeo(el, comps) {
    if (!geoPending[el.id]) geoQueue.push(el.id);
    geoPending[el.id] = comps;
  }
  // Drain the mesh-rebuild queue a few per frame under a per-frame time budget, so a whole-room
  // re-triangulation (first lay of N surfaces, or many shapes crossing tolerance at once) spreads across
  // frames instead of overrunning one and dropping it (docs/specs/spaces-geometry.md §9). Called every frame
  // from tick.
  //   budget  = window.CONJURE_GEO_SLICE_MS (server --geo-slice-ms; default 3 ms). <=0 ⇒ Infinity: drain the
  //             whole queue each frame — slicing OFF (the pre-slice / A-B-baseline behaviour).
  //   backlog = if the queue is deeper than CONJURE_GEO_BACKLOG_WARN (default 256) the pump is falling behind
  //             (rebuilds arriving faster than the budget drains them → materialization lag at scale). We LOG
  //             it rather than silently lag — the lever is a bigger budget or fewer rebuilds. Throttled to
  //             once / 2 s; a one-off big first lay can trip it, a *persistent* warning is the real signal.
  //             §14 "scaling" names the next levels (element creation, Pass B assignment) this pump does NOT cover.
  function pumpGeo() {
    if (!geoQueue.length) return;
    var budget = window.CONJURE_GEO_SLICE_MS;
    if (budget == null) budget = 3;
    if (budget <= 0) budget = Infinity;              // slicing disabled → rebuild the whole queue this frame
    var warn = window.CONJURE_GEO_BACKLOG_WARN; if (warn == null) warn = 256;
    var t0 = performance.now();
    if (geoQueue.length > warn && t0 - geoBacklogWarnAt > 2000) {
      geoBacklogWarnAt = t0;
      debugLog("geo", "mesh-rebuild backlog " + geoQueue.length + " surfaces — pump behind (raise "
        + "--geo-slice-ms or reduce rebuilds); materializing progressively", true);
    }
    var JITg = window.CONJURE_DEBUG_JITTER;              // [geoslow] probe: name a single rebuild that overruns
    do {
      var id = geoQueue.shift(), comps = geoPending[id];
      delete geoPending[id];
      var el = document.getElementById(id);
      if (el && el.isConnected && comps) {
        var st = JITg ? performance.now() : 0;
        applySurfaceGeometry(el, comps); geoRebuilds++;  // the expensive holed-wall re-triangulation (counted for PACE)
        setSurfaceLabel(el, presentation.annotations);      // refresh dims: label reads dataset.ext, just set above
        // The pump caps cost BETWEEN surfaces, but the do..while always finishes the CURRENT one — so a single
        // heavy rebuild (a holed wall / wall art) can overshoot the whole slice in one frame. Log which surface
        // and how long when it exceeds the budget, so a "pop on wall art" can be pinned to a specific rebuild.
        if (JITg) {
          var ms = performance.now() - st;
          if (ms > budget) debugLog("geoslow", id + " rebuild=" + ms.toFixed(1) + "ms holes="
            + ((comps.surface && comps.surface.holes || []).length) + " (budget=" + budget + "ms)", true);
        }
      }
    } while (geoQueue.length && (performance.now() - t0) < budget);
  }

  // Pose-smoothing (docs/specs/spaces-geometry.md §9.2): ADOPT a captured pose as an entity's target and enqueue
  // it to ease there over frames (slewPoses), instead of snapping. `pos`/`quat` are THREE Vector3/Quaternion
  // (cloned in, since callers reuse scratch). Called only when smoothing is on and the entity isn't fresh —
  // the fresh/disabled paths snap at the call site so nothing eases in from the origin.
  function adoptTarget(el, pos, quat) {
    if (!el._tgtPos) { el._tgtPos = pos.clone(); el._tgtQuat = quat.clone(); }
    else { el._tgtPos.copy(pos); el._tgtQuat.copy(quat); }
    el._settled = false;
    slewSet.add(el);
  }

  // Place director / on-surface content at a solved pose (§5.5): SNAP on the first placement (nothing to
  // ease from) and whenever smoothing is off; otherwise adopt it as a slew target so content eases in
  // lock-step with the surface it's glued to. Content anchoring still solves against the surfaces' TARGET
  // (capture) poses upstream — this only governs HOW the solved pose is written to object3D, snap vs ease.
  function placeContent(el, pos, quat) {
    // Content apply-gate — the SAME deadband the walls use (docs/specs/spaces-geometry.md §9.1). _placeContent
    // re-solves every capture against the RAW, ungated, sensor-noisy plane basis, so with no gate the solved
    // pose wanders a few mm each capture and content shimmers while the gated walls sit dead-still (measured:
    // the sampled content's world pos drifted in a ~5-6 mm envelope while the wall's was frozen to 4 dp).
    // Hold unless the newly-solved pose moved past tolerance from the last COMMITTED pose, so content is as
    // stable as the walls and only re-places on a real move. Reusing CONJURE_APPLY_TOL means content and
    // walls share one deadband ⇒ they agree: both move together past tolerance, or neither moves.
    if (el._contentPlaced) {
      var tol = window.CONJURE_APPLY_TOL || {};
      var pT = tol.pos != null ? tol.pos : 0.02, rT = (tol.rotDeg != null ? tol.rotDeg : 1) * Math.PI / 180;
      if (pos.distanceTo(el._placedPos) <= pT && quat.angleTo(el._placedQuat) <= rT) return;   // sub-tolerance → hold
    }
    var tau = +window.CONJURE_POSE_TAU || 0;
    if (tau > 0 && el._contentPlaced) adoptTarget(el, pos, quat);
    else { el.object3D.position.copy(pos); el.object3D.quaternion.copy(quat); slewSet.delete(el); el._settled = true; }
    if (!el._placedPos) { el._placedPos = pos.clone(); el._placedQuat = quat.clone(); }   // baseline the gate compares against
    else { el._placedPos.copy(pos); el._placedQuat.copy(quat); }
    el._contentPlaced = true;
  }

  // The pose-follow clock (docs/specs/spaces-geometry.md §9.2): every frame, ease each unsettled entity's
  // object3D toward its adopted target by the frame-rate-independent fraction a = 1 - exp(-dt/tau), and drop
  // it the instant it arrives (epsilon snap) so steady-state cost returns to zero. `dt` is seconds. Writes
  // object3D directly (NOT setAttribute) — a 90 Hz setAttribute would re-parse strings + fire change events
  // per frame; the apply-gate keys off el._geoSig, not the DOM attribute, so direct writes are safe (§5.3).
  // Content already writes object3D directly, so this is consistent. tau<=0 means nothing was ever adopted
  // (call sites snap), so the set is empty and this is a no-op.
  function slewPoses(dt) {
    if (!slewSet.size) return;
    var tau = +window.CONJURE_POSE_TAU || 0;
    var a = WM.slewAlpha(dt, tau);
    if (!(a > 0)) return;                              // dt==0 (first frame) → no progress; keep targets
    slewSet.forEach(function (el) {
      var o = el.object3D;
      if (!o || !el.isConnected || !el._tgtPos) { slewSet.delete(el); return; }   // pruned/dead → drop (§10)
      o.position.lerp(el._tgtPos, a);
      o.quaternion.slerp(el._tgtQuat, a);              // shortest-arc; handles quaternion double-cover
      if (WM.slewSettled(o.position.distanceTo(el._tgtPos), o.quaternion.angleTo(el._tgtQuat),
          SLEW_POS_EPS, SLEW_ANG_EPS)) {
        o.position.copy(el._tgtPos); o.quaternion.copy(el._tgtQuat);   // snap the last sliver exactly
        el._settled = true; slewSet.delete(el);
      }
    });
  }

  // A real surface's MATERIAL — cheap, director-driven, never rebuilds the mesh, so it is applied every
  // time (NOT gated). Kept separate from geometry above.
  function applySurfaceMaterial(el, comps) {
    var mat = Object.assign({ shader: "flat", side: "double" }, comps.material || {});
    if ("visible" in mat) { el.dataset.matVisible = String(mat.visible); delete mat.visible; }
    el.setAttribute("material", mat);
  }

  // The room's stable planes (floor + walls) as PlaneAnchor.Plane[], for placing content via plane-relative
  // anchors (docs/specs/spaces-geometry.md §5.3). Two sources, keyed by the SAME shared surface ids:
  //   refToPlanes   — the seed/reference constellation in F_ref (this._ref) — where content is authored.
  //   localToPlanes — this client's live capture in F_track (localSurfaces) — where content is rendered.
  // Solving an F_ref-authored anchor against the local planes maps content room→room without a rigid frame.
  function refToPlanes(THREE, ref) {
    var out = [];
    (ref || []).forEach(function (r) {
      if (r.sem === "floor") out.push({ id: r.id, kind: "floor", normal: new THREE.Vector3(0, 1, 0), point: r.pos.clone() });
      else if (r.sem === "wall") out.push({ id: r.id, kind: "wall",
        normal: new THREE.Vector3(Math.sin(r.nyaw), 0, Math.cos(r.nyaw)), point: r.pos.clone() });
    });
    return out;
  }
  function localToPlanes(THREE, surfs) {
    var UP = new THREE.Vector3(0, 1, 0), out = [];
    (surfs || []).forEach(function (s) {
      if (!s._lp || !s._lq) return;
      if (s.semantic === "floor") out.push({ id: s.id, kind: "floor", normal: new THREE.Vector3(0, 1, 0), point: s._lp.clone() });
      else if (s.semantic === "wall") out.push({ id: s.id, kind: "wall", normal: UP.clone().applyQuaternion(s._lq), point: s._lp.clone() });
    });
    return out;
  }
  function eulerYXZToQuat(THREE, deg) {
    var d = THREE.MathUtils.degToRad; deg = deg || [0, 0, 0];
    return new THREE.Quaternion().setFromEuler(new THREE.Euler(d(deg[0] || 0), d(deg[1] || 0), d(deg[2] || 0), "YXZ"));
  }

  // Inflate (or update) one entity: transform + components map onto A-Frame.
  function applyEntity(ent) {
    var el = ensureEl(ent.id);
    var t = ent.transform || {};
    var comps = ent.components || {};
    var meta = ent.meta || {};
    if (meta.scaffold) el.dataset.scaffold = "1";
    if (meta.real) {                       // a captured real surface — special render path
      el.dataset.real = "1";
      if (meta.semantic) el.dataset.semantic = meta.semantic;
      if (meta.friendly_id != null) el.dataset.fid = meta.friendly_id;
      // Render apply-gate (docs/specs/spaces-geometry.md §9.1), POSE/SHAPE-split: sub-tolerance re-derivation
      // still doesn't touch the entity (the "pop"), but above tolerance we now separate a cheap POSE re-lay
      // (setAttribute position/rotation — a drifted surface, same shape) from the expensive SHAPE rebuild
      // (applySurfaceGeometry re-triangulates the holed wall — only when extent/openings change). Pose drift
      // under tracking refinement is the common case; gating the mesh rebuild out of it is what removes the
      // per-capture whole-room re-triangulation spike (the walking jitter). The group relay sets BOTH
      // `_forcePoseRelay` and `_forceGeoRelay` so junction surfaces re-lay pose AND geometry at one epoch
      // (exact seam closure); that co-relayed rebuild is absorbed by the time-slice pump, not dropped-frame.
      // el._geoSig remembers the last-applied signature across patches (id is stable → same element).
      var sig = WM.surfaceSig(t, comps.surface), _tol = window.CONJURE_APPLY_TOL, _fresh = !el._geoSig;
      var poseMoved = _fresh || el._forcePoseRelay || WM.surfacePoseMoved(AFRAME.THREE, el._geoSig, sig, _tol);
      // `_forceGeoRelay` (group relay) re-triangulates even on a SUB-tolerance shape drift, so a wall's
      // center and its joinCorners width materialize at the SAME epoch → junctions close exactly (part B).
      var shapeChanged = _fresh || el._forceGeoRelay || WM.surfaceShapeChanged(el._geoSig, sig, _tol);
      if (poseMoved) {
        // Pose-smoothing (docs/specs/spaces-geometry.md §9.2, §5.3): split ADOPT from MOVE. When smoothing is on
        // (CONJURE_POSE_TAU>0) and this isn't the surface's first lay, store the captured pose as a TARGET and
        // let slewPoses ease the transform there over frames — the ~2 s drift STEP becomes a short settle.
        // FRESH surfaces (and the tau=0 default) snap immediately: a brand-new entity has no sensible pose to
        // ease FROM (it would fly in from the origin), and tau=0 is today's behaviour. Scale is never eased.
        var _tau = +window.CONJURE_POSE_TAU || 0;
        if (_tau > 0 && !_fresh && el.object3D && t.position && t.rotation) {
          adoptTarget(el, new AFRAME.THREE.Vector3(t.position[0] || 0, t.position[1] || 0, t.position[2] || 0),
            eulerYXZToQuat(AFRAME.THREE, t.rotation));
          if (t.scale) el.setAttribute("scale", v3(t.scale));
        } else {
          if (t.position) el.setAttribute("position", v3(t.position));
          if (t.rotation) el.setAttribute("rotation", v3(t.rotation));
          if (t.scale) el.setAttribute("scale", v3(t.scale));
          slewSet.delete(el);                      // a snap supersedes any in-flight ease (fresh lay / tau off)
        }
      }
      if (shapeChanged) enqueueGeo(el, comps);   // expensive mesh re-triangulation → deferred, time-sliced (pumpGeo)
      // Advance the baseline only for the half we re-laid: shape → full advance (the slice queue materializes
      // it); pose-only → keep the last-RENDERED shape, so sub-tolerance extent drift can't run the baseline
      // away un-drawn (the wall∩ceiling seam regression — see WM.advanceSig).
      if (poseMoved || shapeChanged) el._geoSig = WM.advanceSig(el._geoSig, sig, poseMoved, shapeChanged);
      el._forcePoseRelay = false; el._forceGeoRelay = false;
      // Styling gate: visibility/edges/label are GLOBAL display state, and director material is per-surface —
      // none change per capture. A display-setting toggle re-applies visibility/edges/label to EVERY surface
      // via applyImmersion(), so here we only (re)style on first lay (`_fresh`), on a dims change (the label
      // shows extent when annotationDims is on), or when THIS surface's material actually changed. Running all
      // four every capture for every surface was ~9 ms of setAttribute churn (material diff, edge-geometry +
      // SDF-text rebuilds) — the second per-capture budget sink after the mesh rebuild.
      var matSig = JSON.stringify(comps.material || null);
      if (_fresh || el._matSig !== matSig) { applySurfaceMaterial(el, comps); el._matSig = matSig; }
      if (_fresh) { applyRealVisibility(el); applyEdgeStyle(el); }
      if (_fresh || shapeChanged) setSurfaceLabel(el, presentation.annotations);
      return;
    }
    // Stash the surface home id (if any) so the `grab` module can tell surface-attached content (constrain
    // to the plane) from free content (6DOF). Meta isn't otherwise mirrored onto the DOM. `placement`
    // likewise: "grounded" content re-solves onto the LOCAL floor every capture, so grab must keep it ON
    // the floor — a 6DOF drag of a grounded model would just be undone by the next solve.
    if (meta.on_surface) el.dataset.onSurface = meta.on_surface; else delete el.dataset.onSurface;
    if (meta.placement) el.dataset.placement = meta.placement; else delete el.dataset.placement;
    // A FIGURE (rigged model). Consumers need this for cost reasons, not cosmetics: a skinned model is
    // hundreds of thousands of triangles, and anything doing per-frame geometry work against it has to
    // opt out (see grab's _pick). docs/backlogs/figures.md.
    if (meta.rigged) el.dataset.rigged = "1"; else delete el.dataset.rigged;
    // The authored model-local bounds, "minx,miny,minz,maxx,maxy,maxz". Only sent for figures, where
    // deriving a box from the scene graph is wrong (see the note on meta.bbox in server.py).
    if (meta.bbox && meta.bbox.length === 2) el.dataset.bbox = meta.bbox[0].concat(meta.bbox[1]).join(",");
    else delete el.dataset.bbox;
    if (t.position) el.setAttribute("position", v3(t.position));
    if (t.rotation) el.setAttribute("rotation", v3(t.rotation));
    if (t.scale) el.setAttribute("scale", v3(t.scale));
    Object.keys(comps).forEach(function (name) { el.setAttribute(name, comps[name]); });
    // Director-placed content: remember its AUTHORED (F_ref) pose so the capture tick can re-place it via a
    // plane-relative anchor solved against the LOCAL walls (docs §5). In a captured space #world-root is
    // identity, so the raw F_ref pose would be wrong; _placeContent corrects it. Scaffold is excluded.
    if (!meta.scaffold && t.position) el._frefPose = { position: t.position, rotation: t.rotation || [0, 0, 0] };
    el._onSurface = meta.on_surface || null;   // content pinned to a surface rides that surface locally (§5a)
    el._placement = meta.placement || "free";  // "grounded" (Y snapped to floor, upright) | "free" (full 3-D) — §5b/c
    el._anchor = meta.anchor || null;          // server-authored plane-relative anchor (§7c) — solved as-is locally
    el._surfaceOffset = meta.surface_offset || null;  // §7c-B2: on-surface content's host-local offset {p,q} to ride
  }

  // Apply skyDelta.scale to whichever sky is live, as a uniform object3D scale.
  //
  // For the GROUNDED dome this is exact rather than an approximation, which is why no geometry rebuild is
  // needed: work through the warp in grounded-skybox.js and scaling every vertex by k yields sphere radius
  // k·radius and threshold y1' = k·y1, while the warp factor f = -height/tmp.y comes out UNCHANGED. So a
  // uniform scale by k is precisely a rebuild at (k·height, k·radius) — and `mesh.position.y = height`
  // scales with it because it lives inside this entity's object3D. A rebuild would be ~33k vertices plus a
  // per-vertex loop, impossible per drag-frame; this is free.
  //
  // SIGN IS PRESERVED per axis because <a-sky>'s primitive default is `scale: -1 1 1` — the x flip is what
  // renders the panorama the right way round from inside the sphere. setScalar would mirror it. Magnitudes
  // are 1 in that default, so setting the absolute value is correct and idempotent across repeated calls.
  function pinSkyScale() {
    var k = skyDelta.scale > 0 && isFinite(skyDelta.scale) ? skyDelta.scale : 1;
    ["sky", "grounded-sky"].forEach(function (id) {
      var el = document.getElementById(id);
      if (!el || !el.object3D) return;
      var s = el.object3D.scale;
      s.set(s.x < 0 ? -k : k, s.y < 0 ? -k : k, s.z < 0 ? -k : k);
    });
  }

  function applyEnv(env) {
    env = env || {};
    // Mirror the space's room record. The client cannot ASSIGN room identity — the server does — but it
    // needs the mapping to report a residual against `room_2` rather than against the floor surface that
    // happens to define it, so field data lines up with what query_space prints.
    if (env.rooms) spaceRooms = env.rooms;
    var sky = document.getElementById("sky");
    var groundedSky = document.getElementById("grounded-sky");
    // User adjustments to the derived frames, echoed back from the server (or on a fresh snapshot). ALL of
    // them live under `env.frame` — including the sky's — and deliberately NOT under `env.sky`.
    //
    // The sky's delta did live under `env.sky` for one afternoon, and the branch immediately below is why it
    // cannot: `applyEnv` reads an `env.sky` object as a COMPLETE description of the sky, so a patch carrying
    // only {yaw, scale} has no `src`, falls through to the "no panorama" case, and tears the dome down. That
    // is a correct reading of `env.sky` — the fault was making the delta share a key whose every reader
    // would then have to know it might be a fragment. Two different kinds of thing, two different keys.
    if (env.frame) {
      numFields(frameDelta, env.frame, ["yaw"]);
      numFields(skyDelta, { yaw: env.frame.skyYaw, scale: env.frame.skyScale }, ["yaw", "scale"]);
      var off = env.frame.offset;
      if (off && off.length >= 2 && isFinite(+off[0]) && isFinite(+off[1])) {
        frameDelta.offset = [+off[0], +off[1]];
      }
    }
    if (sky && (env.sky || env.background)) {
      if (env.sky && env.sky.src && env.sky.grounded) {
        // Grounded skybox: a ground-projected dome (see grounded-skybox.js) replaces the plain sphere
        // so you stand on the scene's floor. Drive the component; immersion hides the sphere for it.
        groundedH = +env.sky.height > 0 ? +env.sky.height : 1.6;   // horizon height, and the dome radius:
        groundedR = +env.sky.radius > 0 ? +env.sky.radius : 30;    // bases for the indicator + clampSky
        if (groundedSky) groundedSky.setAttribute("grounded-sky", {
          src: env.sky.src,
          height: groundedH,
          radius: groundedR,
        });
        presentation.skybox = true;
        presentation.grounded = true;
      } else if (env.sky && env.sky.src) {
        // 360 equirectangular image: set the full material so the texture isn't tinted and renders
        // on the inside of the sky sphere. Mark a custom skybox so immersion keeps it visible (it
        // wraps the scene even when the space is active — see applyImmersion).
        sky.setAttribute("material", { shader: "flat", side: "back", color: "#FFFFFF", src: env.sky.src });
        if (groundedSky) groundedSky.setAttribute("grounded-sky", { src: "" });   // tear down any grounded dome
        presentation.skybox = true;
        presentation.grounded = false;
      } else {
        var color = (env.sky && env.sky.color) || env.background;
        if (color) sky.setAttribute("material", { shader: "flat", side: "back", color: color, src: "" });
        if (groundedSky) groundedSky.setAttribute("grounded-sky", { src: "" });
        presentation.skybox = false;   // back to the void color sky → only shows in unbounded VR
        presentation.grounded = false;
      }
    }
    // Both AFTER the branch above: clampSky reads presentation.grounded to know which bounds apply, and the
    // grounded path may have just rebuilt the dome (setAttribute resets the entity's object3D scale to its
    // authored value). pinSkyScale also runs from _pinSky, so a headset re-asserts it every frame; calling it
    // here is what lets a DESKTOP viewer — which never enters the XR frame loop — honour a committed scale.
    clampSky();
    pinSkyScale();
    if (env.fog) document.querySelector("a-scene").setAttribute("fog", env.fog);
    // room / immersion (merge — patches may carry only one field)
    if ("passthrough" in env) presentation.passthrough = !!env.passthrough;
    if (env.spacePresentation) {
      if ("active" in env.spacePresentation) presentation.active = !!env.spacePresentation.active;
      if ("defaultSurfaceVisible" in env.spacePresentation) presentation.defaultVisible = !!env.spacePresentation.defaultSurfaceVisible;
      if ("annotations" in env.spacePresentation) presentation.annotations = !!env.spacePresentation.annotations;
      if ("annotationDims" in env.spacePresentation) presentation.annotationDims = !!env.spacePresentation.annotationDims;
      if ("annotationColor" in env.spacePresentation) presentation.annotationColor = env.spacePresentation.annotationColor;
      if ("annotationOpacity" in env.spacePresentation) presentation.annotationOpacity = +env.spacePresentation.annotationOpacity;
      if ("edgesVisible" in env.spacePresentation) presentation.edgesVisible = !!env.spacePresentation.edgesVisible;
      if ("edgeColor" in env.spacePresentation) presentation.edgeColor = env.spacePresentation.edgeColor;
      if ("edgeOpacity" in env.spacePresentation) presentation.edgeOpacity = +env.spacePresentation.edgeOpacity;
    }
    applyImmersion();
  }

  // The persisted real surfaces from the latest server snapshot. On a page (re)load the space-capture
  // component re-inits with an EMPTY reference and would otherwise establish a brand-new world frame
  // (jumping you out of the room); instead it seeds its reference from these so its first capture
  // registers INTO the persisted frame. Stays null until a snapshot carrying real surfaces arrives.
  var docSurfaces = null, lastWorldKey = null;
  // True once THIS client is rendering its own captured surfaces (an AR headset, after its first capture —
  // see _renderLocal). While active, server real-surface ops are ignored for rendering (local render is the
  // sole author of real-surface geometry, so the two never fight the apply-gate). A desktop/spectator viewer
  // never captures, so this stays false and it renders the server's shared surfaces as before.
  var localRenderActive = false;
  // Shared per-surface STYLING (material/colour/texture/visibility), keyed by surface id — the styling half
  // of the model that IS server-authored (geometry is local; styling is shared, docs §3). Populated from
  // snapshots + patches; _renderLocal applies it by id so a locally-rendered surface keeps its director/
  // persisted look instead of a default material. Reset per world switch.
  var surfaceStyles = {};
  // A VOID/outdoor world (environment.space === "<void>") isn't tied to a captured space — it shows a
  // skybox + objects, and space-capture derives its frame on the fly from live walls (canonicalFrame)
  // instead of registering against stored geometry. Set from each snapshot.
  var VOID_SPACE = "<void>", isVoidWorld = false;
  // USER ADJUSTMENTS to the two derived frames (specs/dynamics.md §8b — `grab`'s skybox/void modes).
  //
  // Both the skybox pose (_pinSky) and a void world's #world-root parking (_updateWorldFrame) are rewritten
  // from the derived frame on EVERY capture. A gesture that wrote either transform directly would therefore
  // be erased within about two seconds. So an adjustment is never a transform — it is a DELTA that the
  // per-capture writer composes on top of what it derives, and these two objects are that delta.
  //
  // The same objects serve the live gesture and the persisted value, which is the point: `grab` mutates them
  // through ConjureWorldFrame.set* for a zero-cost exact preview, then POSTs an `env` patch on release, and
  // applyEnv writes the echo back to the same fields. Preview and commit cannot disagree because there is
  // only one representation.
  //
  // skyYaw/skyScale are relative to the sky's derived pose; frameYaw/frameOffset are a rigid horizontal
  // transform in the canonical frame. Note frameOffset ABSORBS the pivot: "yaw about the viewer" is resolved
  // to an equivalent origin-rotation-plus-translation at gesture time (see grab.js `_worldYaw`), because a
  // live viewer pivot would make content drift as you walked.
  var skyDelta = { yaw: 0, scale: 1 };            // degrees about gravity; uniform scale factor
  var frameDelta = { yaw: 0, offset: [0, 0] };    // degrees about gravity; [x, z] metres — never y
  // A-Frame's <a-sky> primitive geometry radius, and the grounded dome's authored radius + height (tracked
  // from the last env that set it). All BASE values; scale multiplies them.
  //
  // RADIUS is the number that describes what you see. `height` is not a height in any sense a user means:
  // work through the warp in grounded-skybox.js and every vertex below y1 = −1.5h lands at local y = −h,
  // which `mesh.position.y = h` puts at world 0 — while the equator stays at local 0, i.e. world `h`. So
  // `height` is where the HORIZON sits (the panorama's implied capture height), and the dome's apex is at
  // h + radius. Reporting "height 0.2 m" for a dome whose ceiling is 3.95 m up read as a broken scale
  // gesture when it was only a broken label (2026-09-01).
  var PLAIN_SKY_R = 500, groundedH = 1.6, groundedR = 30;
  // Ergonomic bounds on the effective RADIUS — the same quantity the indicator reports, so a value at the
  // limit reads as being at the limit. Client-side rather than server-side so the numbers live with the
  // gesture that produces them and the readout beside it.
  //
  // Grounded: 3 m is a small room, 300 m a landscape. Plain: the floor has to clear your content, since for
  // a plain sphere occlusion is the only thing scaling it actually changes.
  var GROUNDED_M = [3, 300], PLAIN_M = [5, 1000];

  // Compose the void world's frameDelta onto a derived pose, in place: p' = R(yaw)·p + offset, q' = R·q,
  // with R a yaw about gravity and the offset horizontal. Shared by #world-root's parking and the SKYBOX,
  // because they have to be one frame.
  //
  // The sky rode only its own delta at first, so rotating a void world turned the content and left the
  // backdrop behind — which defeats the point of pinning the sky to the frame at all. If a world moves, the
  // sky it sits under moves with it; `skyYaw` is then an ADDITIONAL turn of the panorama relative to that
  // world, which is what skybox mode is for.
  function applyFrameDelta(THREE, pos, quat) {
    if (frameDelta.yaw) {
      var R = new THREE.Quaternion()
        .setFromAxisAngle(new THREE.Vector3(0, 1, 0), frameDelta.yaw * Math.PI / 180);
      pos.applyQuaternion(R);
      quat.premultiply(R);
    }
    pos.x += frameDelta.offset[0];
    pos.z += frameDelta.offset[1];   // never y — see specs/spaces-geometry §4
  }

  // Clamp skyDelta.scale so the EFFECTIVE metres stay in range for whichever sky is live, and reject a
  // non-finite or non-positive scale outright (zero would collapse the sphere to a point).
  function clampSky() {
    if (!isFinite(skyDelta.yaw)) skyDelta.yaw = 0;
    var base = presentation.grounded ? groundedR : PLAIN_SKY_R;
    var lim = presentation.grounded ? GROUNDED_M : PLAIN_M;
    var k = skyDelta.scale;
    if (!isFinite(k) || k <= 0) k = 1;
    if (base > 0) k = Math.min(lim[1] / base, Math.max(lim[0] / base, k));
    skyDelta.scale = k;
  }

  // Read `dst` <- `src` for the keys present, coercing to finite numbers. A malformed env value must not
  // reach the frame writers: NaN in a quaternion or a position silently blanks the whole scene graph branch,
  // and it persists (see grab.js `_nearest` for the same hazard in an accumulator).
  function numFields(dst, src, keys) {
    if (!src) return;
    keys.forEach(function (k) {
      if (!(k in src)) return;
      var v = +src[k];
      if (isFinite(v)) dst[k] = v;
    });
  }
  // Two-stage space selection (specs/spaces.md §6). On entering AR we report our coarse location and get
  // back the geo-near candidate spaces; space-capture then votes its live geometry against them
  // (SpaceSnap.selectSpace) and commits the verdict via /space/select. `pendingSelect` holds the candidates
  // while that vote is in flight (null when there's nothing to decide); `lastGeo` remembers the reported
  // location so a "no match" commit can stamp/mint a space there.
  var pendingSelect = null, lastGeo = null;
  // The location fix is acquired EAGERLY on page load (warmGeo), before the user enters AR, so it's usually
  // ready by the time they do — the acquisition (often several seconds on a headset) overlaps with reading
  // the page / clicking Enter AR instead of stalling after it. geoStatus: idle → pending → ready | failed.
  // A headset's GPS fix can take many seconds (or fail transiently), so on failure we RETRY up to
  // GEO_MAX_TRIES while staying blanked to passthrough — rather than dumping the user into the (possibly
  // void) active world mid-acquisition. geoTries resets on each AR entry and on a successful fix.
  var geoStatus = "idle", geoTries = 0, GEO_MAX_TRIES = 3;
  // Admission gate + occupancy (specs/spaces.md §6.2/§6.3). `clientId` identifies this page-load to the
  // server so its select commits once (GPS jitter can't re-vote). `amHolding` = we passed the co-location
  // gate and are HOLDING the active space; we tell the server (`hold` over /ws) so it counts us as
  // occupying it — and re-tell it after a ws reconnect. On refusal we hide content and stay in passthrough.
  var clientId = "c_" + Math.random().toString(36).slice(2, 8), amHolding = false, refused = false;
  // Bumped out of a now-PRIVATE live session (§6c). Distinct from `refused` (co-location): a session
  // eviction blanks to passthrough but a fresh snapshot (re-admit on go-public) clears it and re-renders.
  var evicted = false;
  // While an AR headset is deciding WHICH space it's in (from enter-vr until /space/select resolves), we
  // blank to passthrough and show a "finding your space" notice — so a headset never renders the provisional
  // booted world (or anyone else's) misaligned to the real space before it has established/joined its space.
  var awaitingSpace = false, lastWorld = null;

  function applySnapshot(world) {
    if (refused) return;                 // we're not in this space — stay blanked to passthrough (steps 4/7)
    if (evicted) {                       // re-admitted to a now-public session (§6c) → un-blank + re-render
      evicted = false;
      hideHeadsetMessage(); hideInfo();
    }
    if (awaitingSpace) {                 // a snapshot = selection resolved → un-blank BEFORE rendering, so
      awaitingSpace = false;             // applyImmersion (below) sets the world up instead of hiding it
      hideHeadsetMessage(); hideInfo();
    }
    // Key on the world's permanent ID, not its name: renaming a world would otherwise look like a world
    // SWITCH and needlessly reset the space capture frame.
    var key = worldOwner + "/" + (world && (world.id || world.name));
    if (key !== lastWorldKey) {          // WORLD SWITCH → drop the previous room's capture frame so the next
      lastWorldKey = key;                // capture seeds/establishes for THIS world, not the last one
      var sc = document.querySelector("a-scene");
      var rc = sc && sc.components && sc.components["space-capture"];
      if (rc && rc.resetFrame) rc.resetFrame();
      // …and the plane basis derived from it. `resetFrame` clears space-capture's own state; `framePlanes`
      // lives out here and used to survive, so the PREVIOUS room's walls stayed live as a conversion basis
      // in the next world. In a void/outdoor world that is unrecoverable on its own: `_placeContent` is the
      // only writer and its caller returns early on `!surfaces.length`, so nothing there can refresh or
      // blank it. A grab release then authored a wall-relative anchor against walls this world does not
      // have, the inbound `meta.anchor` re-solved against them (the teleport), and `contentPoseIsLocal`
      // claimed the local solve owned the pose — suppressing the server's correct raw transform in the
      // same patch. Observed 2026-08-28 placing models in a void world entered from a captured space.
      framePlanes.local = framePlanes.ref = framePlanes.localFloors = null;
    }
    root().innerHTML = "";
    geoQueue = []; geoPending = {}; surfDumped = false;   // world switch destroyed every surface el → drop stale rebuild entries + re-arm the [surf] dump
    slewSet.clear();                                      // …and every easing target: the entities are gone
    // LOCAL-FIRST: once a client renders its own capture (localRenderActive), real surfaces are NOT drawn
    // from the server — each headset draws its OWN live capture (_renderLocal), matching its passthrough. We
    // still consume the server's real surfaces below (docSurfaces) as the registration REFERENCE. A desktop
    // viewer (never captures) keeps rendering the server's surfaces. Non-real entities always render here.
    (world.entities || []).forEach(function (e) {
      if (localRenderActive && e.meta && e.meta.real) return;
      applyEntity(e);
    });
    // A SNAPSHOT is the COMPLETE world state, unlike an env PATCH (which merges only the fields it
    // carries — `applyEnv` is written for that merge). So a snapshot whose environment has no `room`
    // block means THIS world has no space at all (an outdoor/void world), and the room flags must RESET
    // rather than inherit the previous world's. Without this, switching from a captured space to an
    // outdoor world left `presentation.active` true, so the last space's surfaces (locally-rendered ones
    // included — applyImmersion drives them via [data-real]) kept drawing over the outdoor world.
    if (!(world.environment || {}).spacePresentation) {
      presentation.active = false;
      presentation.passthrough = false;
    }
    applyEnv(world.environment);   // after entities, so immersion can toggle them
    isVoidWorld = ((world.environment || {}).space === VOID_SPACE);
    var reals = (world.entities || []).filter(function (e) { return e.meta && e.meta.real; });
    surfaceStyles = {};                  // rebuild the shared styling map for THIS world (id → material)
    reals.forEach(function (e) { var m = (e.components || {}).material; if (m) surfaceStyles[e.id] = m; });
    // Seed material for the space frame on reload (see the capture at ~L794). CLEAR it when a snapshot
    // carries no real surfaces — otherwise switching into an empty/void world (or a DIFFERENT room)
    // would leave the PREVIOUS space's surfaces here, and the next capture could register into the wrong
    // frame (specs/spaces.md §6: the Harold's-house cross-room seeding). Empty ⇒ nothing to seed.
    docSurfaces = reals.length ? reals : null;
    lastWorld = world;                   // remember for endAwaitingSpace (restore after a no-switch resolve)
    console.log("[conjure] snapshot rev", world.rev, "(" + (world.entities || []).length + " entities)"
      + (isVoidWorld ? " [outdoor/void]" : ""));
  }

  // Geometry/transform paths that describe a real surface's SHAPE — owned locally now (each client renders
  // its own capture), so a server `update` carrying these is ignored for real surfaces (styling paths still
  // apply). Non-real entities are unaffected.
  var GEO_PATHS = { "transform.position": 1, "transform.rotation": 1, "transform.scale": 1,
                    "components.surface.extent": 1, "components.surface.holes": 1 };

  // Apply a single dotted-path set from an `update` op.
  function setPath(el, path, value) {
    if (localRenderActive && el.dataset.real && GEO_PATHS[path]) return;   // real-surface geometry is local —
                                                        // don't let the server move/reshape it (docs §2)
    if (el.dataset.real && path.indexOf("components.material") === 0) {    // director restyle → keep the shared
      var st = surfaceStyles[el.id] || (surfaceStyles[el.id] = {});        // styling in sync so a local re-render
      if (path === "components.material") Object.assign(st, value || {});  // preserves it (not the default)
      else st[path.split(".").slice(2).join(".")] = value;                 // e.g. components.material.color
    }
    // Content whose F_ref pose the server moves (a director "move object", or an on-surface photo re-pinned
    // when its wall moved) must update the anchor SOURCE too, else _placeContent re-solves the stale pose.
    if (el._frefPose && path === "transform.position") el._frefPose.position = value;
    if (el._frefPose && path === "transform.rotation") el._frefPose.rotation = value;
    // The server moved content whose pose we own locally → re-solve from the NEW F_ref pose right now, so
    // it lands correctly instead of showing the raw F_ref pose until the next capture.
    if ((path === "transform.position" || path === "transform.rotation") && contentPoseIsLocal(el))
      solveContentNow(el);
    if (path === "meta.anchor") {                              // server re-anchored (moved) content (§7c)
      el._anchor = value || null;
      solveContentNow(el);              // land it NOW in our own frame, not at the next capture
    }
    // ANCHORED content's rendered pose belongs to the local anchor solve (_placeContent / solveContentNow):
    // the server stores F_ref, we render F_track, so applying its raw transform literally teleports the
    // object by this client's registration offset until the next capture corrects it — the "disappears for
    // a second, then comes back" flicker after a grab. Keep the anchor SOURCE (above) and skip the render.
    // Same principle as the GEO_PATHS gate for real surfaces: local render owns local geometry.
    // …which covers every kind _placeContent owns: anchored, surface-attached (host · surface_offset), AND
    // plain free-standing content solved from its F_ref pose. Missing that last case is why a free-standing
    // image still flashed to the wrong spot on release. When there's NO local basis (void/outdoor world)
    // contentPoseIsLocal is false and the server transform is applied as usual.
    if (contentPoseIsLocal(el) && (path === "transform.position" || path === "transform.rotation")) return;
    if (path === "meta.surface_offset") {                      // §7c-B2 re-anchor
      el._surfaceOffset = value || null;
      solveContentNow(el);              // land it on the host NOW, not at the next capture
    }
    if (path === "components.material.visible") {       // real-surface visibility → entity attribute
      el.dataset.matVisible = String(value);
      applyRealVisibility(el);
      return;
    }
    if (path === "components.surface.extent") {         // re-capture resized a surface
      var sw = (+value[0] || 1), sh = (+value[1] || 1);
      el.setAttribute("geometry", "width", sw);         // holed-wall keeps its holes across this
      el.setAttribute("geometry", "height", sh);
      el.setAttribute("surface-edges", { width: sw, height: sh });
      return;
    }
    if (path === "components.surface.holes") {           // re-capture changed a wall's openings
      var hs = holesAttr(value);
      if (hs === (el.dataset.holes || "")) return;       // unchanged ⇒ skip the geometry rebuild
      el.dataset.holes = hs;
      var g = el.getAttribute("geometry") || {}, gw = +g.width || 1, gh = +g.height || 1;
      if (hs) el.setAttribute("geometry", { primitive: "holed-wall", width: gw, height: gh, holes: hs });
      else el.setAttribute("geometry", { primitive: "plane", width: gw, height: gh });
      return;
    }
    var parts = path.split(".");
    if (parts[0] === "transform") {
      el.setAttribute(parts[1], v3(value));
    } else if (parts[0] === "components") {
      var comp = parts[1];
      if (comp === "surface") return;                   // surface is data, not an A-Frame component
      if (parts.length === 2) el.setAttribute(comp, value);
      else el.setAttribute(comp, parts.slice(2).join("."), value);
    }
  }


  function applyPatch(patch) {
    if (refused || awaitingSpace || evicted) {         // ignore world updates while blanked to passthrough
      debugLog("patch", "DROPPED rev " + (patch && patch.rev) + " ops=" + ((patch && patch.ops) || []).length
        + " (refused=" + refused + " awaitingSpace=" + awaitingSpace + " evicted=" + evicted + ")");
      return;
    }
    (patch.ops || []).forEach(function (op) {
      if (op.op === "add") {
        if (op.entity.meta && op.entity.meta.real) {
          var m = (op.entity.components || {}).material;      // keep the shared styling even when we
          if (m) surfaceStyles[op.entity.id] = m;             // don't render it (local render applies it)
          if (localRenderActive) return;                      // real surfaces render locally
        }
        applyEntity(op.entity);
        debugLog("patch", "add " + op.entity.id + " [" +
          Object.keys((op.entity.components) || {}).join(",") + "]");
      } else if (op.op === "remove") {
        var el = document.getElementById(op.id);
        if (localRenderActive && el && el.dataset.real) return;   // local render owns real-surface presence
        if (el && el.parentNode) el.parentNode.removeChild(el);
        debugLog("patch", "remove " + op.id + " found=" + !!el);   // found=false ⇒ silent no-op
      } else if (op.op === "update") {
        var t = document.getElementById(op.id);
        if (t) Object.keys(op.set).forEach(function (p) { setPath(t, p, op.set[p]); });
        debugLog("patch", "update " + op.id + " found=" + !!t + " {" +
          Object.keys(op.set || {}).join(",") + "}");           // found=false ⇒ silent no-op
      } else if (op.op === "env") {
        applyEnv(nest(op.set));
      }
    });
    console.log("[conjure] patch rev", patch.rev, "from", patch.origin);
  }

  // The logged-in user, from the /tunnel/<user> route (which redirects with ?user=). Default otherwise.
  function currentUser() { return new URLSearchParams(location.search).get("user") || ""; }

  // A simple info banner (info color), e.g. when a guest is refused a private world (Phase 4 §3). This is
  // an HTML overlay — visible on the 2D page only; NOT inside an immersive AR/VR session (WebXR renders the
  // scene, not the DOM). For headset-visible notices use showHeadsetMessage (below) as well.
  function showInfo(text) {
    var el = document.getElementById("conjure-info");
    if (!el) {
      el = document.createElement("div");
      el.id = "conjure-info";
      el.style.cssText = "position:fixed;top:0;left:0;right:0;padding:12px;text-align:center;z-index:9999;"
        + "font:16px/1.4 sans-serif;color:" + INFO_COLOR + ";background:rgba(0,0,0,0.72);";
      document.body.appendChild(el);
    }
    el.textContent = text;
    el.style.display = "";
  }

  function hideInfo() {
    var el = document.getElementById("conjure-info");
    if (el) el.style.display = "none";
  }

  // An IN-SCENE notice, parented to the camera so it floats ~1.2 m ahead of the gaze — visible INSIDE the
  // headset (unlike the HTML banner). Used for the admission-gate refusal so the message shows in AR.
  function showHeadsetMessage(text) {
    var cam = document.querySelector("a-camera") || document.querySelector("[camera]");
    if (!cam) return;
    var el = document.getElementById("conjure-notice");
    if (!el) {
      el = document.createElement("a-entity");
      el.setAttribute("id", "conjure-notice");
      el.setAttribute("position", "0 0 -1.2");
      el.setAttribute("geometry", "primitive: plane; width: 1.1; height: 0.3");
      el.setAttribute("material", "color: #000; opacity: 0.72; shader: flat; side: double");
      var t = document.createElement("a-entity");
      t.setAttribute("id", "conjure-notice-text");
      t.setAttribute("position", "0 0 0.01");
      el.appendChild(t);
      cam.appendChild(el);
    }
    document.getElementById("conjure-notice-text").setAttribute("text",
      { value: text, align: "center", width: 1.0, wrapCount: 26, color: INFO_COLOR });
    el.setAttribute("visible", true);
  }

  function hideHeadsetMessage() {
    var el = document.getElementById("conjure-notice");
    if (el) el.setAttribute("visible", false);
  }

  // Tear the world down to BARE PASSTHROUGH — clear placed/real entities and hide the skybox (plain +
  // grounded, which live OUTSIDE #world-root) and the holodeck scaffold. Used both while awaiting space
  // selection and on an admission-gate refusal; `applyImmersion` hides everything given refused||awaitingSpace.
  function blankToPassthrough() {
    root().innerHTML = "";
    presentation.skybox = false; presentation.grounded = false; presentation.active = false;
    var gs = document.getElementById("grounded-sky");
    if (gs) gs.setAttribute("grounded-sky", { src: "" });   // tear down any grounded dome
    applyImmersion();
  }

  // Admission-gate refusal (steps 4/7): blank to passthrough and STAY there (ignore world updates) until we
  // leave AR or get admitted.
  function passthroughBlank() {
    refused = true;
    amHolding = false;
    blankToPassthrough();
  }

  // The notice shown while blanked, by phase: waiting on the location fix vs. matching/establishing the
  // space once we have it. Sets both the 2D banner and the in-headset panel.
  function setAwaitMessage(kind) {
    var m = kind === "locating"
      ? "Getting your location…\nWorking out which space you're in."
      : "Finding your space…\nAligning to your room — one moment.";
    showInfo(m);
    showHeadsetMessage(m);
  }

  // Selection resolved WITHOUT a world switch (already-selected, or geolocation unavailable/denied), so no
  // fresh snapshot is coming — un-blank and re-render the world we blanked.
  function endAwaitingSpace() {
    if (!awaitingSpace) return;
    awaitingSpace = false;
    hideHeadsetMessage(); hideInfo();
    if (lastWorld) applySnapshot(lastWorld);   // immediate: show the last-known world…
    requestResync();                           // …then pull the CURRENT store, so any patch dropped while
                                               // blanked (content added/removed during selection) is recovered
  }

  // Ask the server to re-send the current snapshot. Used after a blanked window (space selection) clears
  // without a fresh snapshot, so world updates that arrived while we were dropping patches aren't lost.
  function requestResync() {
    if (socket && socket.readyState === 1) socket.send(JSON.stringify({ type: "resync" }));
  }

  // --- presence (Phase 4 §7): show the other users as a sphere-on-box avatar, co-located in the shared
  // reference frame (#world-root), and broadcast our own head/camera pose ~10 Hz. Pose is expressed in
  // #world-root's local frame so it aligns for everyone (AR: world-root is parked at the registered
  // frame; desktop: world-root is at identity, so it's just the camera pose).
  var socket = null, R_AV = 0.13, GAP_AV = 0.03, worldOwner = null, guestSpawned = false;
  // Set once the immersive-ar probe answers (setupARButton). A headset reports true BEFORE it enters
  // a session, which is exactly the window the desktop-guest spawn used to fire in.
  var arCapable = false;
  var ORIGIN = null;   // AFRAME.THREE.Vector3(0,0,0), built lazily — AFRAME isn't up at parse time
  // Last capture's plane bases: local walls (F_track) + seed walls (F_ref). Cached by _placeContent so
  // ConjureFrames.toRef can invert its solve for interaction modules.
  var framePlanes = { local: null, ref: null, localFloors: null };

  // Which floor to anchor against. authorAnchor falls back to the nearest floor CENTRE, which is a
  // heuristic; here the footprint test is available, so use it. Returns undefined when it cannot answer,
  // which leaves the fallback in charge rather than asserting a wrong floor.
  function floorOpt(position) {
    var fl = framePlanes.localFloors;
    if (!fl || !fl.length || !window.SpaceSnap) return undefined;
    var f = window.SpaceSnap.floorUnder(AFRAME.THREE, fl, position.x, position.z);
    return f && f.id ? { floorId: f.id } : undefined;
  }

  // Minimal shared-event bus for dynamic modules (docs/specs/dynamics.md §6, tier B). `emitShared`
  // relays an event to PEERS via the ws (the server fans it to the OTHER clients); on()/off() subscribe;
  // inbound `module_event` messages are dispatched to subscribers. A module acts on its OWN input
  // immediately (local); this bus carries only the shared, cross-client traffic (e.g. water touches).
  // Frame bridge for INTERACTION modules (grab, and anything else that lets a user drag content).
  // In a captured space #world-root is identity, so a pose you SEE is in this client's LOCAL frame
  // (F_track) — but the server persists poses in the SEED frame (F_ref) and re-solves content from it
  // every capture (_placeContent). Committing a dragged F_track pose raw therefore makes the object JUMP
  // to wherever that solve lands. `toRef` is the exact inverse of that solve: author a plane-relative
  // anchor from the dragged pose against the LOCAL walls, then solve it against the SEED walls.
  // Returns null when there's no basis (no space captured yet / void world) — the frames coincide there,
  // so the caller should commit the raw pose.
  // Re-place ONE anchored entity right now, using the plane basis cached by the last capture — instead of
  // waiting up to a capture interval for _placeContent to come round. Used when the server sends a new
  // meta.anchor (a grab commit, a director move) so the object lands correctly on the spot, with no
  // intermediate wrong pose. Returns false when there's no basis yet (caller leaves the pose alone).
  // Re-place ONE piece of content right now with the basis the last capture cached, instead of waiting for
  // the pump to come round. Used when a server update changes what its pose derives from, so it lands
  // correctly on the spot with no intermediate wrong pose.
  function solveContentNow(el) {
    var r = contentPose(el, framePlanes.local, framePlanes.ref, false);
    if (!r) return false;
    placeContent(el, r.position, r.quaternion);
    return true;
  }

  // Is this element's rendered pose owned by the local solve (_placeContent) rather than by the server's
  // raw transform? True for director-placed content once we have a basis to solve against: surface-attached
  // content needs its host rendered; anchored/free content needs local walls. When there's no basis (a void
  // or outdoor world, or before the first capture) the server transform IS the pose, and must be applied.
  function contentPoseIsLocal(el) {
    if (!el._frefPose) return false;
    // Must match what contentPose can actually produce, or we'd suppress the server's transform and then
    // fail to compute a replacement — freezing the content at a stale pose.
    if (el._onSurface) return !!(el._surfaceOffset && document.getElementById(el._onSurface));
    return !!(framePlanes.local && framePlanes.local.length >= 2);
  }

  // Re-seat SURFACE-ATTACHED content on its host right now: content_world = host · surface_offset (the
  // same composition _placeContent's _onSurface branch does). Used when a new offset arrives so the
  // content lands on its wall immediately rather than after the next capture.
  // WHERE a piece of director-placed content belongs, in OUR frame. The single source of truth for content
  // placement: both the capture pump (_placeContent) and the immediate re-place after a server update go
  // through it, so the three kinds can't drift apart — which is what produced the same "flashes to the wrong
  // spot" bug three times (anchored, surface-attached, then free-standing).
  //   • surface-attached → host · surface_offset
  //   • anchored         → solve meta.anchor against our local walls
  //   • free (legacy)    → author from the F_ref pose against the seed walls, solve against ours
  // `useHostTarget` rides the host's slew TARGET instead of its current pose — the pump wants that so art
  // eases in lock-step with its wall; an immediate re-place wants what's on screen now.
  // Returns {position, quaternion, kind} or null when there's no basis (caller holds the current pose).
  function contentPose(el, localPl, refPl, useHostTarget) {
    var PA = window.PlaneAnchor, THREE = AFRAME.THREE;
    if (!PA || !el.object3D) return null;
    if (el._onSurface) {
      var hostEl = document.getElementById(el._onSurface), off = el._surfaceOffset;
      if (!hostEl || !hostEl.object3D || !off || !off.p || !off.q) return null;
      var slewing = useHostTarget && slewSet.has(hostEl) && hostEl._tgtPos;
      var hp = slewing ? hostEl._tgtPos : hostEl.object3D.position;
      var hq = slewing ? hostEl._tgtQuat : hostEl.object3D.quaternion;
      var m = new THREE.Matrix4().compose(hp.clone(), hq.clone(), new THREE.Vector3(1, 1, 1))
        .multiply(new THREE.Matrix4().compose(
          new THREE.Vector3(off.p[0], off.p[1], off.p[2]),
          new THREE.Quaternion(off.q[0], off.q[1], off.q[2], off.q[3]), new THREE.Vector3(1, 1, 1)));
      var p = new THREE.Vector3(), q = new THREE.Quaternion(), s = new THREE.Vector3();
      m.decompose(p, q, s);
      return { position: p, quaternion: q, kind: "surface" };
    }
    if (!localPl || localPl.length < 2) return null;      // not enough local wall basis yet
    var sol;
    if (el._anchor) {
      sol = PA.solveAnchor(THREE, el._anchor, localPl);
    } else {
      var fp = el._frefPose;
      if (!fp || !refPl || refPl.length < 2) return null; // the legacy path needs the seed-wall basis too
      sol = PA.solveAnchor(THREE, PA.authorAnchor(THREE, {
        mode: el._placement || "free", quaternion: eulerYXZToQuat(THREE, fp.rotation),
        position: new THREE.Vector3(fp.position[0] || 0, fp.position[1] || 0, fp.position[2] || 0),
      }, refPl), localPl);
    }
    if (!sol || !sol.ok) return null;                     // degenerate / missing walls → hold last pose
    return { position: sol.position, quaternion: sol.quaternion, kind: el._anchor ? "anchored" : "legacy" };
  }

  window.ConjureFrames = {
    // The host-local offset (host⁻¹ · content) for surface-attached content, from poses in OUR frame.
    // Host-relative and therefore frame-independent: the server stores it verbatim and every client
    // re-applies it to its OWN rendered host pose. Computing it here (rather than letting the server derive
    // it from a committed F_ref position) keeps the drop exact — no wall-anchor round trip in between.
    surfaceOffset: function (hostObj, position, quaternion) {
      var THREE = AFRAME.THREE;
      hostObj.updateWorldMatrix(true, false);
      var inv = new THREE.Matrix4()
        .compose(hostObj.position.clone(), hostObj.quaternion.clone(), new THREE.Vector3(1, 1, 1)).invert();
      var m = inv.multiply(new THREE.Matrix4().compose(position, quaternion, new THREE.Vector3(1, 1, 1)));
      var p = new THREE.Vector3(), q = new THREE.Quaternion(), s = new THREE.Vector3();
      m.decompose(p, q, s);
      return { p: [p.x, p.y, p.z], q: [q.x, q.y, q.z, q.w] };
    },
    // The plane-relative anchor for a pose in OUR frame, authored against the LOCAL walls. Anchors are
    // plane-relative (shared surface ids + offsets), so this is directly solvable by any client against
    // its own walls — send it to the server to store verbatim. Doing that beats committing a position and
    // letting the server re-author: local→ref→seed→local is four author/solve hops between plane sets that
    // are NOT rigidly related (that's the point of local-first geometry), and each hop leaves a little
    // residual — the object settling slightly off where it was dropped. Authoring here means the client
    // re-solves the SAME anchor against the SAME walls, which is exact.
    anchorFor: function (position, quaternion, mode) {
      var PA = window.PlaneAnchor, lp = framePlanes.local;
      // Requires the SEED basis too, though it only reads the local one. An anchor is committed together
      // with a `toRef` conversion of the same pose, and `toRef` needs both — so a basis good enough to
      // author from but not to convert back through let a half-converted commit out: a raw local position
      // plus a wall-relative anchor, which the receiving client then solved against different walls.
      // If there is no basis to come back through, there is no basis to author from.
      if (!PA || !WM.hasFrameBasis(framePlanes)) return null;
      return PA.authorAnchor(AFRAME.THREE,
        { position: position, quaternion: quaternion, mode: mode || "free" }, lp, floorOpt(position));
    },
    toRef: function (position, quaternion, mode) {
      var PA = window.PlaneAnchor, lp = framePlanes.local, rp = framePlanes.ref;
      if (!PA || !WM.hasFrameBasis(framePlanes)) return null;   // the same rule both ways — see hasFrameBasis
      var anchor = PA.authorAnchor(AFRAME.THREE,
        { position: position, quaternion: quaternion, mode: mode || "free" }, lp, floorOpt(position));
      var sol = PA.solveAnchor(AFRAME.THREE, anchor, rp);
      return (sol && sol.ok) ? { position: sol.position, quaternion: sol.quaternion } : null;
    }
  };

  // The DERIVED-FRAME adjustment surface, for `grab`'s skybox and void modes (specs/dynamics.md §8b).
  //
  // Why a module can't just write these transforms: _pinSky and _updateWorldFrame rewrite the skybox pose and
  // a void world's #world-root parking from the derived frame on EVERY capture, so a direct write is erased
  // within about two seconds. A module therefore mutates the DELTA those writers compose, which is what
  // `setSky`/`setFrame` do — the live gesture and the persisted value share one representation, so a preview
  // can never disagree with what gets committed.
  //
  // set* are LOCAL ONLY. Nothing is broadcast mid-gesture (tier-C sync, §8): `commit` POSTs on release, the
  // server authorizes and persists, and applyEnv writes the echo back into the same fields — idempotent,
  // so there is no pop.
  window.ConjureWorldFrame = {
    // Void/outdoor world (no captured space). Void mode is meaningless anywhere else: local-first forces
    // #world-root to identity in a captured space, so a move there is reverted at the next capture AND
    // desynchronises content from the real walls in between.
    isVoid: function () { return isVoidWorld; },
    // Where the drag plane sits. refSpace is `local-floor`, so the floor is y=0 by construction — and it is
    // also where a grounded dome's projected ground lands, which is what makes "grab the floor" honest.
    floorY: function () { return 0; },
    // The sky's pinned centre in scene (refSpace) coords, what kind of sky is live, and the current delta
    // with its effective size. `centre` is the point a radial scale drag is measured from.
    //
    // `radius` is the honest size: for a grounded dome it is how far away the horizon stands, and the apex
    // is radius + horizon above the floor. `horizon` is the height that line sits at — the other tunable,
    // and only meaningful when grounded (a plain sphere has no projected ground).
    sky: function () {
      var THREE = AFRAME.THREE, el = document.getElementById(presentation.grounded ? "grounded-sky" : "sky");
      var base = presentation.grounded ? groundedR : PLAIN_SKY_R;
      return {
        centre: el && el.object3D ? el.object3D.position.clone() : new THREE.Vector3(),
        grounded: presentation.grounded, active: presentation.skybox,
        yaw: skyDelta.yaw, scale: skyDelta.scale,
        radius: base * skyDelta.scale,
        horizon: presentation.grounded ? groundedH * skyDelta.scale : null
      };
    },
    frame: function () { return { yaw: frameDelta.yaw, offset: frameDelta.offset.slice() }; },
    // Live preview. Clamped on the way in, so a gesture cannot drive the sky out of range and the caller can
    // read back what actually took effect (grab's indicator reports the clamped value, not the requested one).
    setSky: function (d) {
      numFields(skyDelta, d, ["yaw", "scale"]);
      clampSky();
      pinSkyScale();
      return { yaw: skyDelta.yaw, scale: skyDelta.scale };
    },
    setFrame: function (d) {
      numFields(frameDelta, d, ["yaw"]);
      if (d && d.offset && d.offset.length >= 2 && isFinite(+d.offset[0]) && isFinite(+d.offset[1])) {
        frameDelta.offset = [+d.offset[0], +d.offset[1]];
      }
      if (!isFinite(frameDelta.yaw)) frameDelta.yaw = 0;
      return { yaw: frameDelta.yaw, offset: frameDelta.offset.slice() };
    },
    // Persist. `what` is "sky" | "frame"; the server re-broadcasts and applyEnv folds the echo back in.
    commit: function (what) {
      var body = what === "frame"
        ? { frame: { yaw: frameDelta.yaw, offset: frameDelta.offset } }
        : { sky: { yaw: skyDelta.yaw, scale: skyDelta.scale } };
      return fetch("/world_frame", { method: "POST",
        headers: { "Content-Type": "application/json", "X-Conjure-User": currentUser() || "" },
        body: JSON.stringify(body) }).catch(function () { /* local state stands; a snapshot reconciles */ });
    }
  };

  window.ConjureBus = {
    _subs: {},
    on: function (event, fn) { (this._subs[event] = this._subs[event] || []).push(fn); },
    off: function (event, fn) { var a = this._subs[event]; if (a) { var i = a.indexOf(fn); if (i >= 0) a.splice(i, 1); } },
    emitShared: function (event, payload) {
      if (socket && socket.readyState === 1) socket.send(JSON.stringify({ type: "module_event", event: event, payload: payload }));
    },
    _dispatch: function (msg) { (this._subs[msg.event] || []).forEach(function (fn) { try { fn(msg); } catch (e) {} }); }
  };

  // Desktop-guest spawn (Phase 4 §6): a guest viewing on a desktop browser (no AR) isn't physically in
  // the space, so drop them just to the OWNER's right the first time the owner's pose arrives, then let
  // wasd/mouse take over. Desktop only (in AR the headset places you); #world-root is identity on
  // desktop, so the owner's world-frame pose is also the scene-frame position for the rig.
  function maybeSpawnGuest(ownerPose) {
    if (window.ConjureBody && window.ConjureBody.active) return;   // a participant's body places itself
    var sc = document.querySelector("a-scene");
    // `isPresenting` is the canonical WebXR flag (true for immersive AR *and* VR); is('vr-mode') is a
    // fallback for A-Frame builds that set the state slightly differently — same pairing as the eye
    // billboarding above. And `arCapable` is the load-bearing one: see WM.shouldSpawnGuest.
    var presenting = !!(sc && ((sc.renderer && sc.renderer.xr && sc.renderer.xr.isPresenting) ||
                               (sc.is && sc.is("vr-mode"))));
    if (!WM.shouldSpawnGuest({ spawned: guestSpawned, hasOwnerPose: !!(ownerPose && ownerPose.p),
                               me: currentUser(), owner: worldOwner,
                               presenting: presenting, arCapable: arCapable })) return;
    var rig = document.getElementById("rig"); if (!rig) return;
    var sp = WM.spawnRight(AFRAME.THREE, ownerPose, 1.2);   // 1.2 m to the owner's right, on the floor
    rig.object3D.position.set(sp[0], sp[1], sp[2]);
    guestSpawned = true;
  }

  // The rig MUST sit at the origin in a session (index.html): that's what aligns the A-Frame world frame
  // with the headset's reference space, so captured geometry lands around you instead of offset. Anything
  // that moved it — the desktop-guest spawn above, most likely — displaces the CAMERA while world content
  // and the raw-XR controller beams stay put, which reads as an out-of-body offset that never heals
  // (`guestSpawned` latches for the page). Re-assert the invariant on every session start so the whole
  // class of "something moved the rig" self-corrects instead of persisting.
  function resetRigForSession() {
    var rig = document.getElementById("rig");
    if (!ORIGIN) ORIGIN = new AFRAME.THREE.Vector3(0, 0, 0);
    if (rig && !rig.object3D.position.equals(ORIGIN)) {
      console.log("[conjure] rig was off-origin entering a session — reset", rig.object3D.position);
      rig.object3D.position.set(0, 0, 0);
    }
  }

  // The avatar entity is parked at the HEAD position and yawed to the headset's heading, so the body box
  // and head turn as one. Two info-color "eyes" sit half-embedded on the front of the head sphere, 45° apart
  // (±22.5° from the look direction); they live on a child entity that pitches with the head, so you can
  // read both the yaw (whole avatar turns) and the up/down gaze (eyes ride up/down the sphere).
  //var EYE_R = 0.045, EYE_S = Math.sin(Math.PI / 8), EYE_C = Math.cos(Math.PI / 8);   // 22.5°
  var EYE_R = 0.03, EYE_S = Math.sin(Math.PI / 12), EYE_C = Math.cos(Math.PI / 12); 
  // `user` is the avatar's key (avatarKey: user and connection); `name` the user, for a label.
  function setAvatar(user, pose, anchor, kind, name) {
    var THREE = AFRAME.THREE;
    var scA = document.querySelector("a-scene");
    var rcA = scA && scA.components && scA.components["space-capture"];
    var solved = false;
    // Prefer the plane-relative anchor solved against MY OWN local walls (§5.1) — the avatar then lands on
    // the same real walls I see, not a shared rigid frame. (headset ↔ headset)
    if (anchor && window.PlaneAnchor && rcA && rcA._localPlanes && rcA._localPlanes.length >= 2) {
      var sol = window.PlaneAnchor.solveAnchor(THREE, anchor, rcA._localPlanes);
      if (sol.ok) { pose = { p: [sol.position.x, sol.position.y, sol.position.z],
                             q: [sol.quaternion.x, sol.quaternion.y, sol.quaternion.z, sol.quaternion.w] };
                    solved = true; }
    }
    if (!pose || !pose.p) return;
    // Fallback pose is in the shared F_ref frame. On a HEADSET #world-root is identity and the scene is
    // F_track, so an anchor-less avatar (a desktop user has no walls to author one) must be brought
    // F_ref → F_track via T⁻¹ or it lands offset by the registration yaw. A desktop receiver has no T and
    // its scene already IS F_ref, so it uses the pose as-is.
    if (!solved && !isVoidWorld && rcA && rcA._haveT && rcA._Tmat) {   // captured space: world-root is identity
      var inv = rcA._Tmat.clone().invert();
      var fp = new THREE.Vector3(pose.p[0], pose.p[1], pose.p[2]).applyMatrix4(inv);
      var rot = new THREE.Quaternion(); inv.decompose(new THREE.Vector3(), rot, new THREE.Vector3());
      var q = pose.q || [0, 0, 0, 1];
      var fq = new THREE.Quaternion(q[0], q[1], q[2], q[3]).premultiply(rot);
      pose = { p: [fp.x, fp.y, fp.z], q: [fq.x, fq.y, fq.z, fq.w] };
    }
    var wr = document.getElementById("world-root"); if (!wr) return;
    var el = document.getElementById("avatar-" + user);
    if (kind === "orb") return setOrb(wr, el, user, pose, name || user);
    if (el && el.dataset.kind === "orb") { el.parentNode.removeChild(el); el = null; }
    if (!el) {
      el = document.createElement("a-entity"); el.id = "avatar-" + user;
      var lx = (-EYE_S * R_AV).toFixed(4), rx = (EYE_S * R_AV).toFixed(4), ez = (-EYE_C * R_AV).toFixed(4);
      el.innerHTML = '<a-sphere class="head" radius="' + R_AV + '" color="' + INFO_COLOR + '"></a-sphere>'
        + '<a-box class="body" width="0.26" depth="0.26" color="' + INFO_COLOR + '" opacity="0.85"></a-box>'
        + '<a-entity class="eyes">'
        +   '<a-sphere class="eye" position="' + lx + ' 0 ' + ez + '" radius="' + EYE_R + '" color="' + INFO_COLOR + '"></a-sphere>'
        +   '<a-sphere class="eye" position="' + rx + ' 0 ' + ez + '" radius="' + EYE_R + '" color="' + INFO_COLOR + '"></a-sphere>'
        + '</a-entity>';
      wr.appendChild(el);
    }
    var hx = pose.p[0], hy = pose.p[1], hz = pose.p[2], h = Math.max(0.1, hy - R_AV - GAP_AV);
    el.setAttribute("position", hx + " " + hy + " " + hz);          // entity origin = the head
    var yawDeg = 0, pitchDeg = 0;
    if (pose.q) {                                                   // heading from the head orientation
      var aim = WM.avatarAim(THREE, pose.q);
      yawDeg = aim.yawDeg; pitchDeg = aim.pitchDeg;
    }
    el.setAttribute("rotation", "0 " + yawDeg + " 0");             // whole avatar yaws with the headset
    el.querySelector(".eyes").setAttribute("rotation", pitchDeg + " 0 0");  // eyes also pitch up/down
    var body = el.querySelector(".body");
    body.setAttribute("height", h);
    body.setAttribute("position", "0 " + ((h / 2) - hy) + " 0");   // box: floor → just below the head, local
  }
  // A participant's body (an AI inhabiting the room, client/conjure-body.js) shows as a glowing orb at its
  // eye position, with a short beam the way it's looking (yaw and pitch both) and its name over it, so
  // you can see where it is, where it's looking and when it moves. Not a person's sphere-on-box: it has no
  // body on the floor, and shouldn't read as one.
  var ORB_R = 0.12;
  function setOrb(wr, el, user, pose, name) {
    if (el && el.dataset.kind !== "orb") { el.parentNode.removeChild(el); el = null; }
    if (!el) {
      el = document.createElement("a-entity"); el.id = "avatar-" + user; el.dataset.kind = "orb";
      el.innerHTML = '<a-sphere class="orb" radius="' + ORB_R + '" segments-width="24" segments-height="16"'
        + ' material="shader: standard; color: ' + INFO_COLOR + '; emissive: ' + INFO_COLOR + '; emissiveIntensity: 0.9; opacity: 0.85; transparent: true"'
        + ' animation="property: scale; from: 0.92 0.92 0.92; to: 1.06 1.06 1.06; dir: alternate; loop: true; dur: 1400; easing: easeInOutSine"></a-sphere>'
        + '<a-sphere radius="' + (ORB_R * 1.6) + '" material="shader: flat; color: ' + INFO_COLOR + '; opacity: 0.12; transparent: true; depthWrite: false"></a-sphere>'
        + '<a-entity class="gaze">'
        +   '<a-cylinder radius="0.008" height="0.35" position="0 0 ' + (-ORB_R - 0.175) + '" rotation="90 0 0"'
        +     ' material="shader: flat; color: #ffffff; opacity: 0.8; transparent: true"></a-cylinder>'
        +   '<a-sphere radius="0.022" position="0 0 ' + (-ORB_R - 0.35) + '" material="shader: flat; color: #ffffff"></a-sphere>'
        + '</a-entity>'
        + '<a-text class="label" value="' + String(name).replace(/[<>"&]/g, "") + '" align="center" width="1.6"'
        +   ' color="#ffffff" position="0 ' + (ORB_R + 0.12) + ' 0"></a-text>';
      wr.appendChild(el);
    }
    el.setAttribute("position", pose.p[0] + " " + pose.p[1] + " " + pose.p[2]);
    var aim = pose.q ? WM.avatarAim(AFRAME.THREE, pose.q) : { yawDeg: 0, pitchDeg: 0 };
    el.querySelector(".gaze").setAttribute("rotation", aim.pitchDeg + " " + aim.yawDeg + " 0");
    var lab = el.querySelector(".label");
    var c = document.querySelector("a-scene").camera;            // keep the name facing the viewer
    if (lab && lab.object3D && c) {
      var cp = new AFRAME.THREE.Vector3(); c.getWorldPosition(cp);
      lab.object3D.rotation.y = Math.atan2(cp.x - pose.p[0], cp.z - pose.p[2]);
    }
  }
  function avatarKey(msg) { return msg.client ? msg.user + "-" + msg.client : msg.user; }

  function removeAvatar(user) {
    var el = document.getElementById("avatar-" + user);
    if (el && el.parentNode) el.parentNode.removeChild(el);
  }
  var spaceRooms = {};                 // env.rooms mirror: room id → {n, name?, floor} (see applyEnv)

  function presenceTick() {
    if (!socket || socket.readyState !== 1) return;
    var sc = document.querySelector("a-scene");
    var cam = sc && sc.camera;
    if (!cam) return;
    var THREE = AFRAME.THREE, p = new THREE.Vector3(), q = new THREE.Quaternion(), s = new THREE.Vector3();
    cam.updateMatrixWorld();
    // Broadcast the head pose in the SHARED reference frame (F_ref) the server + world model use, so
    // pose-relative director actions ("in front of me", view_relative) land correctly. #world-root is now
    // identity (local-first render, docs §2), so we apply the registration transform T (F_track → F_ref)
    // directly rather than reading world-root's (now identity) matrix. Falls back to the raw camera pose
    // before registration / on desktop (no capture) — where scene space is already the shared frame.
    var rc = sc.components && sc.components["space-capture"];
    // In a VOID world #world-root is parked at T⁻¹ with the user's frameDelta D on top (_updateWorldFrame), so
    // the world frame is (D·T⁻¹)⁻¹ = T·D⁻¹ from scene space: read it off #world-root. T alone would leave the
    // head off by D once `grab`'s void mode has slid or turned the world, and "in front of me" with it.
    var wr = isVoidWorld && document.getElementById("world-root");
    if (wr && wr.object3D) wr.object3D.updateWorldMatrix(true, false);
    var m = (rc && rc._haveT && rc._Tmat)
      ? (wr && wr.object3D
          ? new THREE.Matrix4().copy(wr.object3D.matrixWorld).invert().multiply(cam.matrixWorld)
          : new THREE.Matrix4().multiplyMatrices(rc._Tmat, cam.matrixWorld))   // F_track camera pose → F_ref
      : cam.matrixWorld;
    m.decompose(p, q, s);
    var msg = { type: "presence", pose: { p: [p.x, p.y, p.z], q: [q.x, q.y, q.z, q.w] } };
    if (window.ConjureBody && window.ConjureBody.active) msg.avatar = "orb";   // a participant's body (conjure-body.js)
    // In XR, this client is where its user is: the server takes its gaze over the same user's desktop tab.
    if (sc.renderer && sc.renderer.xr && sc.renderer.xr.isPresenting) msg.xr = true;
    // Plane-relative head anchor (§5.1) for co-located AR avatars: author the head against MY OWN local
    // walls so each receiver re-solves it against ITS walls — the avatar lands on the SAME real walls I see,
    // with no shared rigid-frame error. Orientation is free (gaze pitches/rolls). The F_ref pose above stays
    // for the server's gaze/view_relative and for desktop receivers (no walls to solve against).
    if (rc && rc._localPlanes && rc._localPlanes.length >= 2 && window.PlaneAnchor) {
      var hp = new THREE.Vector3(), hq = new THREE.Quaternion(), hsc = new THREE.Vector3();
      cam.matrixWorld.decompose(hp, hq, hsc);            // head in F_track
      var anchor = window.PlaneAnchor.authorAnchor(THREE, { position: hp, quaternion: hq, mode: "free" }, rc._localPlanes);
      if (anchor.walls.length >= 2) msg.anchor = anchor;
    }
    // Which ROOM am I standing in? Report the FLOOR I am over, not a room id — the client has no way to
    // know which persistent room that is (the server assigns them, conjure/rooms.py), and the room record
    // stores its defining floor, so the reverse lookup is free on that side. Uses the same local floors
    // and the same F_track head pose the marker probe does; the F_ref pose above is for gaze.
    if (rc && rc._censusFloors && rc._censusFloors.length && window.SpaceSnap) {
      var hp2 = new THREE.Vector3();
      cam.matrixWorld.decompose(hp2, new THREE.Quaternion(), new THREE.Vector3());
      var fl = window.SpaceSnap.floorUnder(THREE, rc._censusFloors, hp2.x, hp2.z);
      // null, not absent: absent means "I can't tell" and leaves the server's last answer standing, which
      // is how three rooms all answered "room 5" (2026-11-06). With floors in hand, no cover IS an answer.
      msg.floor = fl && fl.id ? fl.id : null;
    }
    socket.send(JSON.stringify(msg));
  }

  function connect() {
    var proto = location.protocol === "https:" ? "wss" : "ws";
    var u = currentUser();
    var ws = new WebSocket(proto + "://" + location.host + "/ws" + (u ? "?user=" + encodeURIComponent(u) : ""));
    socket = ws;
    ws.onopen = function () {
      console.log("[conjure] connected" + (u ? " as " + u : ""));
      if (amHolding) ws.send(JSON.stringify({ type: "hold" }));   // re-assert our hold after a reconnect
    };
    ws.onclose = function () { console.log("[conjure] disconnected — retrying in 2s"); setTimeout(connect, 2000); };
    ws.onmessage = function (ev) {
      var msg = JSON.parse(ev.data);
      // Delivery probe: log inbound world updates (not the high-frequency presence stream) so a
      // store↔client desync (director says added/removed but the scene didn't change) is localizable.
      if (msg.type !== "presence" && msg.type !== "presence_leave") {
        debugLog("ws", "recv " + msg.type + (
          msg.type === "patch" && msg.patch ? " rev " + msg.patch.rev + " ops=" + ((msg.patch.ops || []).length)
          : msg.type === "snapshot" && msg.world ? " rev " + msg.world.rev + " ents=" + ((msg.world.entities || []).length)
          : ""));
      }
      if (msg.type === "snapshot") { worldOwner = msg.owner || worldOwner; window.CONJURE_OWNER = worldOwner; applySnapshot(msg.world); }
      else if (msg.type === "patch") applyPatch(msg.patch);
      else if (msg.type === "info") showInfo(msg.msg);    // e.g. "'<world>' is private — ask <owner>…"
      else if (msg.type === "evicted") {                  // live session went private (§6c) → blank; a
        evicted = true; showInfo(msg.msg); showHeadsetMessage(msg.msg); blankToPassthrough();   // later
      }                                                   // snapshot (re-admit on go-public) un-blanks us

      else if (msg.type === "presence") {
        // One avatar per CONNECTION: a user with a browser and a headset open is two of them (the server tags
        // each with `client`; an older server doesn't, and then the user is the key, as before).
        setAvatar(avatarKey(msg), msg.pose, msg.anchor, msg.avatar, msg.user);
        if (msg.user === worldOwner) maybeSpawnGuest(msg.pose);   // a guest drops in to the owner's right
      }
      else if (msg.type === "module_event") window.ConjureBus._dispatch(msg);   // peer's dynamic-module event
      else if (msg.type === "presence_leave") removeAvatar(avatarKey(msg));
      else if (msg.type === "recapture") {                // realign request → re-capture the room
        var sc = document.querySelector("a-scene");
        var rc = sc && sc.components && sc.components["space-capture"];
        if (rc && rc.recapture) rc.recapture();
      }
    };
  }

  // ----------------------------------------------------------------- WebXR space capture
  // ⚠ HEADSET-ONLY / NEEDS IN-HEADSET VERIFICATION (docs/backlogs/worlds-surfaces.md). Reads the Quest's
  // detected planes (+ semantic labels) in an immersive session and POSTs them to /space/capture as this
  // headset's space model. No-ops gracefully when the features aren't available (desktop / VR-only),
  // so it never breaks the normal path. Mesh detection + anchors are later slices.
  if (window.AFRAME && !AFRAME.components["space-capture"]) {
    AFRAME.registerComponent("space-capture", {
      init: function () {
        this.clientId = "hs_" + Math.random().toString(36).slice(2, 8);
        this.lastPost = 0;
        this._resetSpace = null;
        this._anchorInv = null;     // last-good registration frame, reused when establishing (= _Tmat once registered)
        // Geometry-registered world frame. The Quest's tracking origin (and any WebXR anchor) can flip
        // ~180° + several metres when you leave the space boundary and return (docs/specs/spaces-geometry.md §4.1), so
        // we don't trust it for identity. Instead we keep a REFERENCE constellation of the room's own
        // surfaces and, each capture, solve the single yaw+translation transform that aligns the newly
        // detected planes onto it (_register). That transform (_Tmat: refSpace → reference frame) IS the
        // world frame: surface ids stay put across the jump, and #world-root is parked at its inverse so
        // placed content stays locked to the real space too.
        this._ref = [];             // [{id, sem, ext:[w,h], pos:Vector3, nyaw, orient}] in the reference frame
        this._Tmat = null;          // Matrix4: refSpace → reference frame (authoritative once _haveT)
        this._haveT = false;
        this._rl = WM.relocInit();  // lost-lock tracking → the passthrough "re-localizing" fallback
        this._lastDiag = null;      // last capture's frame (yaw/px/pz) — for the per-capture drift delta
        this._regRes = null;        // last register()'s per-wall residuals (--debug-registration probe)
        this._roomOf = null;        // ref id → room id from the LAST segmentation; feeds identity refinement
        this._planeWas = new WeakMap();   // XRPlane → its last capture pose; the settling probe's memory
        this._mintedUnsettled = {}; // ids minted before the model was still — withheld from the POST
        this._lastPlaneN = 0;       // plane count last capture; a growing set is still loading, not settling
        this._selForced = false;    // selection ran out of patience rather than resolving — STICKY until it does
        this._mayMint = false;      // may this capture mint an id that reaches the space record?
        this._mayPrune = false;     // may this capture count a surface as absent?
        this._heldKey = undefined;  // last (why, mint, prune) verdict, so the log reports CHANGES
        this._modelChange = null;   // RMS the headset moved its OWN planes since the last capture (m)
        this._settleRun = 0;        // consecutive quiet captures; `_settled` needs a RUN, not one sample
        this._settled = false;
        this._settleT0 = (window.performance && performance.now) ? performance.now() : 0;
        this._refSeq = 0;           // counter for minting brand-new surface ids
        // Client-owned model of what's in the room, for the POST gate (§7): only POST when this changes
        // structurally, so a settled room sends nothing. _known: id → last posted-frame surface record;
        // _posted / _postedBoundary: the set/boundary as of the last POST, for structural diffing.
        this._known = {}; this._posted = {}; this._postedBoundary = null;
        // THE absence counter (WM.absenceStep): ref id → consecutive captures not captured. One counter
        // for every consequence — the render drops the element, the owner drops the id from _known, and
        // the churn log writes miss/regain — so the three can never disagree about whether a surface is
        // still here. Advanced in _trackAbsence, read everywhere else.
        this._absent = {};
        this._seenOnce = {};        // ref id → 1 once captured this session; a miss carries `ever` so the log
        //                             can tell "lost mid-session" from "never seen since entry" (§10.1)
        this._pairHeld = {};          // door-face ids whose absence is excused by a visible twin (log-once)
        this._recovered = {};       // seed-surface ids reconstructed via anchor (missing from capture) — for §5.2 logging
        this._twinLogged = {};      // shadow inset ids already reported (churn.inset_twin is log-once)
        this._localPlanes = null;   // last capture's local wall+floor planes (F_track) — for avatar anchors (§5.1)
        // --- GEOMETRY EVENT LOG (docs/backlogs/spaces-geometry.md — "Instrumentation") ------------------
        // All change-gated: each of these exists so a capture that changes NOTHING logs nothing.
        this._wasStyled = {};       // surface id → 1 if we have ever rendered it WITH a material, so the
        //                             styling coming back empty is detectable (the style-orphan case)
        this._lastLevel = null;     // last logged height census, keyed id → y — the >2 cm emit gate
        this._levelAlarm = {};      // surface id → 1 while its height deviation is being reported (edge-only)
        this._churnRing = [];       // recent churn events, replayed into a [mark] dump for context
        this._loading = 0;          // consecutive captures held by the LOAD GATE (0 = not holding)
        this._voidFrame = null;     // ESTABLISHED canonical frame for a void world; null = derive one
        this._voidGate = WM.voidGateInit();   // its gate's state (session memory of how big the room is)
        // --- JITTER PROBES (branch fix/pops-and-jitters) ------------------------------------------------
        // Diagnose the ~cm "flick out and back" seen while WALKING (not while standing + looking around).
        // Leading hypothesis: the ~0.5 Hz capture frame is heavy → a dropped frame → the compositor
        // reprojects the previous frame to the new head pose; rotation reprojects cleanly, TRANSLATION does
        // not → a one-frame positional error that snaps back next real frame. These probes accumulate in
        // memory (NO per-frame fetch — that would itself cause the hitch) and dump ONE line only when a
        // frame-time spike fires. _jPoses is the decisive discriminator: if the flick is visible but our
        // logged world poses are flat across it, the shift is compositor reprojection, not our transforms.
        this._jFrames = [];         // ring: {t, dt, cap, cost} — recent frame intervals (dropped-frame signal)
        this._jPoses = {};          // key → ring of {t,x,y,z} world positions of the probe entities (wall/obj)
        this._jPick = null;         // {wall, obj} currently-tracked probe entities
        this._jLastTick = 0;        // previous tick's `time` (for dt)
        this._jCapT0 = 0;           // performance.now() at capture-body start (for cost)
        this._jLastDumpT = 0;       // last dump's `time` (dump cooldown)
        this._jMarks = [];          // [{l,t}] performance.now() marks at each capture phase boundary (sub-cost)
        this._jCapSeq = 0;          // capture counter (bumped at capture start)
        this._jLoggedSeq = 0;       // last capture whose sub-cost breakdown was logged (log once, next frame)
        // Rolling frame-PACING window: unlike the spike dump (fires only on a hard >threshold frame), this
        // accumulates EVERY frame's dt over a ~2 s window and reports mean/jitter/percentiles + soft/dropped
        // counts, so the "smooth but not perfect" case (soft misses that never trip a hard spike) is measured.
        this._jWin = [];            // dt samples (ms) since the last pacing report
        this._jWinT0 = 0;           // `time` the current window opened
        this._jWinSlew = 0;         // max slewSet.size seen this window (attributes per-frame pose motion when tau>0)
        this._jLoggedRate = false;  // one-time display-rate log (session.frameRate + supportedFrameRates)
        // Per-LATE-frame forensics, BUFFERED in memory and flushed once per window inside the PACE fetch — so
        // every late frame is characterised WITHOUT a per-event fetch (a fetch storm would itself drop frames,
        // as an earlier probe did). Each record answers the two questions that pick the cause of a "flick out
        // and back": did OUR sampled pose move that frame (jump ⇒ our transform bug; flat ⇒ compositor
        // reprojected a dropped frame — outside our code), and did the JS heap just drop (⇒ a GC pause caused
        // the stall). `_jHeap` is the previous frame's used-heap so we can diff it; `performance.memory` is
        // Chromium-only (Oculus Browser has it) — absent ⇒ heap fields read 0.
        this._jHeap = 0;            // previous frame's performance.memory.usedJSHeapSize (bytes), for the GC diff
        this._jLate = [];           // buffered {dt, cap, dW, dO, dHeapKB, sT} for late frames this window
        this._jCur = null;          // this frame's _jFrames entry (so the throttle point can stamp its self-time)
        // Camera/view JERK: the one variable we never sampled. Where content lands on-screen is camera×world;
        // our entities are flat, so a translation-only "pop" that survives clean frame timing must be the VIEW.
        // Sample the WebXR head pose every frame and compute its "jerk" — the second difference of position
        // (p[n]-2p[n-1]+p[n-2]). Smooth walking = constant velocity = ~0 jerk; a jump-then-revert (the pop) =
        // a large spike. Buffer jerk events with whether the frame was ON-TIME vs late — the decisive split:
        // jerk on ON-TIME frames = a view/tracking stutter (platform positional prediction), NOT a dropped
        // frame or our render cost, and no rendering fix touches it (→ depth-submission territory).
        this._jHead = [];           // ring of recent head world positions {x,y,z} from frame.getViewerPose
        this._jJerk = [];           // buffered {j(mm), dt, on} jerk events this window
        this._jMaxJerk = 0;         // max per-frame jerk (mm) this window
        // --- GEOMETRY WORKER (fix/pops-and-jitters) ----------------------------------------------------
        // register() runs off the render thread so its ~7-11 ms solve never drops an XR frame. The capture
        // splits: the throttled tick reads planes and POSTS them; the worker's reply drives the render
        // continuation (see tick's `finish`). If the worker can't start (old browser, blocked, load error)
        // `_worker` stays null and we fall back to the synchronous solve — identical behaviour, old cost.
        // Force off with `window.CONJURE_WORKER = false`.
        this._worker = null;
        this._solveSeq = 0;         // monotonic id per posted solve; reply must match the latest (drop stale)
        this._pendingSolve = null;  // {seq, finish, cur} awaiting a worker reply
        var selfInit = this;
        try {
          if (window.CONJURE_WORKER !== false && typeof Worker !== "undefined") {
            var w = new Worker(window.CONJURE_WORKER_URL || "/static/space-worker.js", { type: "module" });
            w.onmessage = function (e) { selfInit._onSolve(e.data); };
            w.onerror = function (err) {                 // load/runtime failure → disable + re-capture sync
              debugLog("worker", "error, falling back to sync register: " + (err && (err.message || err.filename)), true);
              selfInit._worker = null; selfInit._pendingSolve = null; selfInit.lastPost = 0;
            };
            this._worker = w;
            debugLog("worker", "geometry worker started", window.CONJURE_DEBUG_REGISTRATION);
          }
        } catch (e) { this._worker = null; debugLog("worker", "spawn failed: " + e, true); }
        var self = this;
        // A recenter (Meta button) / boundary re-entry fires a 'reset' on the reference space — force an
        // immediate re-capture so registration re-locks the frame within a frame instead of up to ~2 s.
        // LOGGED because it is the single most likely trigger for BOTH field symptoms: a boundary trip
        // relocalizes the whole tracking frame (spec §4.1, ~167° + ~3 m), which is precisely the event that
        // can re-fit a floor plane or break a wall's identity. Without this line the churn and the cause
        // land in the file with nothing connecting them.
        // A recenter re-origins refSpace, so any frame derived in the OLD one is stale by the recenter
        // delta. For a captured space that self-heals (every surface re-poses from the new refSpace and
        // world-root is identity), but a void world's whole scene hangs off the derived frame, so the
        // established frame must be dropped and re-established — gated, since `lastPost = 0` makes the very
        // next frame capture and that is when the plane set is least likely to be complete.
        this._onReset = function () {
          self.lastPost = 0;
          self._voidFrame = null;                       // re-establish in the NEW refSpace
          self._voidGate.prev = 0; self._voidGate.held = 0;   // fresh attempt; keep max/everGo (same room)
          geoLog("track.reset", {});
        };
      },
      // Force an immediate re-capture (manual realign — see the /space/realign signal below).
      recapture: function () { this.lastPost = 0; },
      // Drop the current room REFERENCE FRAME. Called on a WORLD SWITCH (applySnapshot) so the next capture
      // re-seeds from the NEW world's geometry — or establishes fresh in an empty/void world — instead of
      // registering the new room against the PREVIOUS world's constellation. Without this, a guest who was
      // briefly in the owner's world keeps the owner's `_ref` after minting their own world, so their real
      // room renders registered to the owner's room → a stable positional offset (specs/spaces).
      resetFrame: function () {
        this._ref = []; this._Tmat = null; this._haveT = false;
        this._anchorInv = null; this._refSeq = 0; this._rl = WM.relocInit(); this.lastPost = 0;
        this._known = {}; this._absent = {}; this._posted = {}; this._postedBoundary = null;   // fresh post model
        this._seenOnce = {}; this._pairHeld = {}; this._twinLogged = {};
        this._recovered = {};
        // The geometry log's per-world state goes with it: a new world's surface set and heights are a new
        // baseline, so carrying the old one over would report the switch itself as churn and an anomaly.
        this._wasStyled = {};
        this._roomOf = null;        // a new world's partition is a new partition — never refine across one
        // A new frame is a new settle: the planes are about to be re-posed wholesale, so whatever calm we
        // had measured says nothing about the model we are about to be handed.
        this._planeWas = new WeakMap(); this._modelChange = null; this._settleRun = 0; this._settled = false;
        this._mintedUnsettled = {}; this._lastPlaneN = 0;
        this._selForced = false; this._mayMint = false; this._mayPrune = false; this._heldKey = undefined;
        this._settleT0 = (window.performance && performance.now) ? performance.now() : 0;
        this._lastLevel = null; this._levelAlarm = {}; this._census = null; this._censusFloors = null;
        this._churnRing = []; this._loading = 0;
        // The void frame AND the gate's session memory: a world switch may be a switch to a different
        // physical room, so how many walls the last room had is no longer an expectation (unlike a
        // recenter, where the room provably did not change).
        this._voidFrame = null; this._voidGate = WM.voidGateInit();
      },
      // Has surface `k` (a fresh record) changed STRUCTURALLY vs `p` (its last-posted snapshot)? The same
      // test as the server's `_surface_changes` (move / resize / rotate past STRUCT_MOVE, opening count,
      // semantic), on the same injected thresholds, so the client only POSTs real structural changes, not
      // per-capture drift — and a change the client posts is one the server will also count.
      _structMoved: function (p, k) {
        if (p.semantic !== k.semantic) return true;
        if ((k.holes || []).length !== (p.holes || 0)) return true;
        var pp = p.position || [0, 0, 0], kp = k.position || [0, 0, 0];
        if (Math.hypot(pp[0] - kp[0], pp[1] - kp[1], pp[2] - kp[2]) > STRUCT_MOVE.m) return true;
        var pe = p.extent || [0, 0], ke = k.extent || [0, 0];
        if (Math.abs(pe[0] - ke[0]) > STRUCT_MOVE.m || Math.abs(pe[1] - ke[1]) > STRUCT_MOVE.m) return true;
        var THREE = AFRAME.THREE;
        return eulerYXZToQuat(THREE, p.rotation || [0, 0, 0]).angleTo(eulerYXZToQuat(THREE, k.rotation || [0, 0, 0]))
          > STRUCT_MOVE.deg * Math.PI / 180;
      },
      // Position #world-root. LOCAL-FIRST (docs/specs/spaces-geometry.md §2): a captured space renders its
      // real surfaces at their OWN detected (refSpace/F_track) poses via _renderLocal, so content is
      // F_track-native and #world-root stays at IDENTITY. Registration still runs — but only to assign
      // STABLE IDS; it no longer drives a render transform, because one rigid frame can't reconcile the
      // Quest's locally-non-rigid map (the whole reason for this architecture). A VOID/outdoor world has no
      // real surfaces to anchor to, so it keeps the old behaviour: park world-root on the canonical frame
      // (_Tmat⁻¹) so its skybox + content orient consistently across visits.
      _updateWorldFrame: function (frame, refSpace) {
        var THREE = AFRAME.THREE;
        var wr = document.getElementById("world-root");
        if (!wr) return;
        if (!isVoidWorld) {                        // captured space → world-root identity (content is F_track-native)
          wr.object3D.position.set(0, 0, 0);
          wr.object3D.quaternion.set(0, 0, 0, 1);
          return;
        }
        if (this._haveT) {                         // void world → keep the canonical-frame parking
          var inv = this._Tmat.clone().invert();
          var ip = new THREE.Vector3(), iq = new THREE.Quaternion(), is = new THREE.Vector3();
          inv.decompose(ip, iq, is);
          // The USER's frameDelta rides on top (specs/dynamics.md §8b — `grab`'s void mode). Applied here
          // rather than written onto #world-root by the gesture because this function runs every capture and
          // would otherwise erase it. _pinSky applies the SAME delta, so the sky stays in this frame.
          //
          // The offset is applied AFTER the rotation and is stored resolved, not as a pivot: rotating about
          // a point v equals rotating about the origin plus a translation (v − R·v), and `grab` folds that
          // into the offset when the gesture happens. Storing the pivot instead would mean re-deriving it
          // from the LIVE viewer position every frame, so content would drift as you walked.
          applyFrameDelta(THREE, ip, iq);
          wr.object3D.position.copy(ip); wr.object3D.quaternion.copy(iq);
        }
      },
      // Render THIS client's own captured surfaces (local-first). Each is drawn at its raw F_track pose via
      // the shared applyEntity — which runs the render apply-gate, so an unchanged surface isn't re-laid and
      // nothing "pops" (docs/specs/spaces-geometry.md §9.1). Then debounce-prune any real surface that's been
      // absent a few captures, so a single missed capture doesn't flicker a wall away. world-root is
      // identity, so a surface at its captured pose renders at the real-world spot.
      _renderLocal: function (surfaces) {
        localRenderActive = true;                  // from now on, server real-surface ops are ignored (local owns them)
        var THREE = AFRAME.THREE;
        // [surf] DIAGNOSTIC (--debug-registration ONLY — never --debug-jitter, so it can't contaminate cost):
        // dump each FLOOR and WALL's 4 world-space corners (rectangle ±w/2 ±h/2 in local X-Y, posed by
        // position+rotation), ONCE per room entry (`surfDumped`, re-armed on world switch). Lets a specific
        // floor↔wall gap be read in numbers — is the wall's bottom at the floor plane (vertical, sealed) or is
        // the floor SHEET short of the wall (horizontal reach, not yet handled)? Cheap: one small burst, not
        // per-capture. Remove once read.
        if (window.CONJURE_DEBUG_REGISTRATION && !surfDumped) {
          surfDumped = true;
          var f3d = function (v) { return (+v).toFixed(3); };
          surfaces.forEach(function (s) {
            if (s.semantic !== "floor" && s.semantic !== "wall" && s.semantic !== "ceiling") return;
            var pos = s.position || [0, 0, 0], q = eulerYXZToQuat(THREE, s.rotation || [0, 0, 0]);
            var w = (s.extent && s.extent[0]) || 0, h = (s.extent && s.extent[1]) || 0;
            var P = new THREE.Vector3(pos[0], pos[1], pos[2]);
            var corner = function (sx, sy) {
              return new THREE.Vector3(sx * w / 2, sy * h / 2, 0).applyQuaternion(q).add(P);
            };
            var cs = [corner(-1, -1), corner(1, -1), corner(1, 1), corner(-1, 1)]
              .map(function (v) { return f3d(v.x) + "," + f3d(v.y) + "," + f3d(v.z); }).join(" | ");
            debugLog("surf", s.id + " [" + s.semantic + "] ext=" + f3d(w) + "x" + f3d(h) + " corners=" + cs, true);
          });
        }
        // Grouped surface re-lay (--group-surface-relay, default on): the per-surface apply-gate holds EACH
        // surface on its own epoch, so under tracking drift a wall re-lays at one capture while its adjoining
        // floor/ceiling — and a door/window vs its wall's cutout — re-lay at another. Anything that must stay
        // aligned ACROSS surfaces then opens a seam over a session: wall↔floor/ceiling junctions, and
        // inset↔cutout (the cutout lives in the wall mesh, the inset is its own surface). `snapInsets`/
        // `joinCorners` make each capture internally consistent, so the only divergence is the render epoch;
        // a reset re-lays everything at once, which is why it heals then. Fix: when ANY real surface moves
        // this capture, re-lay them ALL together at one epoch (the room shares one tracking frame). Both the
        // POSE (`_forcePoseRelay`) AND the GEOMETRY (`_forceGeoRelay`) are re-laid, so a wall's center and its
        // `joinCorners` width — a MATCHED pair — can never materialize from different captures. Under the
        // earlier pose-only relay they could: center advanced every capture while width lagged until it
        // crossed tolerance, leaving the wall's ends off the shared corner by up to a tolerance — the residual
        // wall∩wall / wall∩ceiling seam. The geometry rebuild is time-sliced (`pumpGeo`, §14), so co-relaying
        // it no longer risks the dropped frame that originally made us gate it out. Trigger is pose OR shape
        // (`surfaceMoved`) so a pure width drift with no pose move still re-closes. Off ⇒ each surface re-lays
        // independently (the A/B baseline that reproduces the seams).
        if (window.CONJURE_GROUP_SURFACE_RELAY !== false) {
          var anyMoved = surfaces.some(function (s) {
            var el = document.getElementById(s.id);
            if (!el || !el._geoSig) return true;   // new / never-laid surface counts as a change
            var sig = WM.surfaceSig({ position: s.position, rotation: s.rotation },
              { extent: s.extent, holes: s.holes || [] });
            return WM.surfaceMoved(THREE, el._geoSig, sig, window.CONJURE_APPLY_TOL);   // pose OR shape
          });
          if (anyMoved) {                          // re-lay every surface's POSE *and* GEOMETRY at one epoch
            surfaces.forEach(function (s) {
              var el = document.getElementById(s.id);
              if (el) { el._forcePoseRelay = true; el._forceGeoRelay = true; }
            });
          }
        }
        var seen = {}, self = this;
        surfaces.forEach(function (s) {
          seen[s.id] = 1;
          // STYLE-ORPHAN probe. A surface pruned from the seed loses its material with it, and
          // `surfaceStyles` is rebuilt from the snapshot — so an id that used to render coloured and now
          // renders bare is the "comes back uncoloured" symptom caught at the exact moment it happens, with
          // the identity INTACT. Distinguishing that from a re-mint is the whole reason this event exists:
          // one is a styling-lifetime bug, the other a matcher bug, and they look identical in the headset.
          if (surfaceStyles[s.id]) self._wasStyled[s.id] = 1;
          else if (self._wasStyled[s.id]) {
            delete self._wasStyled[s.id];
            self._churn("restyle_lost", { id: s.id, sem: s.semantic });
          }
          applyEntity({ id: s.id, transform: { position: s.position, rotation: s.rotation },
            components: { surface: { extent: s.extent, holes: s.holes || [] }, material: surfaceStyles[s.id] },
            meta: { real: true, semantic: s.semantic } });   // apply the SHARED styling by id (docs §3)
        });
        // Elements whose surface is no longer here. This READS the one absence counter (_trackAbsence
        // advances it) rather than keeping its own, so the render can never drop a surface the POST model
        // still believes in, or the reverse — the two debounces used to be independent and could diverge.
        // An element with no `_ref` entry at all is a leftover (a provisional id discarded at the settle
        // transition, a world switch) and goes at once: nothing can ever be captured under that id again.
        var tracked = {};
        this._ref.forEach(function (r) { if (r.id) tracked[r.id] = 1; });
        var wr = document.getElementById("world-root"); if (!wr) return;
        Array.prototype.forEach.call(wr.querySelectorAll('[data-real="1"]'), function (el) {
          if (seen[el.id] || !el.parentNode) return;
          var why = !tracked[el.id] ? "untracked" : ((self._absent[el.id] || 0) >= WM.ABSENT_N ? "absent" : null);
          if (!why) return;
          // The moment the surface VISIBLY disappears — on the same capture `churn.prune` fires for the
          // owner, since both read the same counter; a guest only ever reaches this one.
          // The COLOUR, not a boolean: every real surface carries a per-semantic default material, so
          // "has a material" is true for all of them and says nothing. What is worth recording is what
          // this surface actually looked like at the moment it went away.
          var hm = surfaceStyles[el.id] || {};
          self._churn("hide", { id: el.id, sem: el.dataset.semantic || undefined, why: why,
                                color: hm.color, tex: !!hm.src });
          slewSet.delete(el); el.parentNode.removeChild(el);   // drop any in-flight ease (§10)
        });
      },
      // Place director-authored content (models, props — anything with a remembered F_ref pose) via
      // plane-relative anchors (docs/specs/spaces-geometry.md §5.3). Since #world-root is identity in a captured
      // room, we can't render content at its raw F_ref pose; instead, for each content entity, author an
      // anchor from its F_ref pose against the SEED walls (F_ref) and re-solve it against THIS client's LOCAL
      // walls (F_track) — so it lands at the right spot in the room, riding the same non-rigid geometry the
      // surfaces do. Re-solved every capture as the local walls refine. Free mode (full 3-D + orientation).
      _placeContent: function (localSurfaces) {
        var PA = window.PlaneAnchor; if (!PA) return;
        var THREE = AFRAME.THREE;
        var localPl = localToPlanes(THREE, localSurfaces), refPl = refToPlanes(THREE, this._ref);
        framePlanes.local = localPl; framePlanes.ref = refPl;   // the basis ConjureFrames.toRef inverts
        // …and the floor SURFACES, which the planes are not: a Plane carries only a normal and a point, so
        // "which floor is under this content" cannot be asked of it. `floorUnder` needs the footprint.
        framePlanes.localFloors = localSurfaces.filter(function (s) { return s.semantic === "floor"; });
        var wr = document.getElementById("world-root"); if (!wr) return;
        var ridden = 0, freed = 0, anchored = 0;
        Array.prototype.forEach.call(wr.children, function (el) {
          if (!el._frefPose || !el.object3D) return;
          // A WORN HAND holds its own pose from the tracked joints every frame, so re-solving a
          // plane-relative anchor onto it would fight the skeleton and win for one frame at a time.
          // Skipped rather than cleared: `_frefPose` is what it goes back to when it is taken off, and
          // dropping it would lose the place it was put (docs/decisions.md §30).
          var rig = el.components && el.components["hand-rig"];
          if (rig && rig.data && rig.data.hand) return;
          // ONE placement rule for all three kinds — see contentPose. `true` rides the host's slew TARGET
          // so on-surface art eases in lock-step with its wall (§5.5) instead of lagging it through a
          // transition. A null result means no basis yet: hold the current pose.
          var r = contentPose(el, localPl, refPl, true);
          if (!r) return;
          placeContent(el, r.position, r.quaternion);   // snap first / when off, else ease (§5.5)
          if (r.kind === "surface") ridden++;
          else { freed++; if (r.kind === "anchored") anchored++; }
        });
        if (window.CONJURE_DEBUG_REGISTRATION && (ridden || freed))
          debugLog("content", "on-surface " + ridden + " + free " + freed + " (anchored " + anchored
            + "/" + freed + ", local=" + localPl.length + ")", true);
      },
      // Recover seed surfaces this client DIDN'T capture (§5.2): for each surface in the shared seed
      // (docSurfaces) that's absent from the live capture, author its anchor from its F_ref pose against the
      // seed walls and re-solve against the LOCAL walls — so a client missing a surface still sees it,
      // reconstructed consistently with its own geometry. Walls/floor are the anchor BASIS and are never
      // recovered. Returns the recovered surface records so they join the local render (and can host
      // on-surface content). Once the client actually detects the surface, it's in `localSurfaces` → skipped
      // here → the live capture wins.
      _recoverMissing: function (localSurfaces) {
        var PA = window.PlaneAnchor, RS = window.SpaceSnap; if (!PA || !docSurfaces) return [];
        var THREE = AFRAME.THREE;
        var localPl = localToPlanes(THREE, localSurfaces), refPl = refToPlanes(THREE, this._ref);
        if (localPl.length < 2 || refPl.length < 2) return [];        // need a wall basis to solve against
        var have = {}, localById = {};
        localSurfaces.forEach(function (s) { have[s.id] = 1; localById[s.id] = s; });   // current-capture lookup
        var seedById = {}; docSurfaces.forEach(function (e) { seedById[e.id] = e; });   // seed poses (host-wall ride)
        // Local structural features for corner-relative reconstruction (§5.3): this client's own wall corners
        // and floor/ceiling edge heights, against which a missing inset's stored distances are solved.
        var localCorners = RS.wallCorners(THREE, localSurfaces), floorYL = null, ceilYL = null;
        localSurfaces.forEach(function (s) { if (s.semantic === "floor") floorYL = s._lp.y; else if (s.semantic === "ceiling") ceilYL = s._lp.y; });
        // Don't reconstruct a DUPLICATE seed inset (a shadow id) — its canonical twin is what renders (§5.3).
        // The twin this guards against was minted when inset identity keyed off the lagging SEED; identity
        // has resolved against `_ref` since 2026-07-24 (§6.1), so a NEW twin should be impossible and the
        // guard exists for twins already persisted in live data. Logged once per shadow so the geometry log
        // says whether any seed still carries one — if that stays silent, the guard can go.
        var self0 = this;
        var insetShadows = RS.dupInsetIds(docSurfaces.filter(function (e) { return INSET_SEMS[(e.meta || {}).semantic]; })
          .map(function (e) { var p = (e.transform || {}).position || [0, 0, 0];
            return { id: e.id, semantic: e.meta.semantic, hostWall: e.meta.host_wall, pos: p }; }));
        insetShadows.forEach(function (id) {
          if (self0._twinLogged[id]) return;
          self0._twinLogged[id] = 1;
          var e = seedById[id] || {}, m = e.meta || {};
          self0._churn("inset_twin", { id: id, sem: m.semantic, host: m.host_wall });
        });
        // …and don't recover an inset whose spot is already covered by a CAPTURED same-semantic inset (so a
        // just-minted duplicate id can't co-exist with the recovered seed id as a flickering twin).
        var presentInsets = localSurfaces.filter(function (s) { return INSET_SEMS[s.semantic]; });
        var mat = function (t) { t = t || {}; var p = t.position || [0, 0, 0];
          return new THREE.Matrix4().compose(new THREE.Vector3(p[0] || 0, p[1] || 0, p[2] || 0),
            eulerYXZToQuat(THREE, t.rotation || [0, 0, 0]), new THREE.Vector3(1, 1, 1)); };
        var out = [], self = this;
        // solveAnchor / the host-wall ride return the A-PLANE orientation (local +Z = normal), but snapInsets
        // reads a surface's normal as its RAW-plane local +Y (like a captured _lq). Convert with Rx(+90°) so a
        // recovered inset's normal is read correctly and it snaps to its wall.
        var RX90 = new THREE.Quaternion().setFromAxisAngle(new THREE.Vector3(1, 0, 0), Math.PI / 2);
        docSurfaces.forEach(function (e) {
          var meta = e.meta || {}, sem = meta.semantic || "surface";
          if (have[e.id] || sem === "wall" || sem === "floor") return;   // captured, or a basis plane → skip
          if (insetShadows.has(e.id)) return;                            // duplicate seed inset → its twin renders
          var sf = (e.components || {}).surface || {};
          var hostId = meta.host_wall || undefined;
          var hostRec = hostId ? localById[hostId] : null;              // host wall's CURRENT capture record
          var hostSeed = hostId ? seedById[hostId] : null;
          var pos = new THREE.Vector3(), rawQ = new THREE.Quaternion(), how;   // rawQ: raw-plane (+Y=normal)
          if (hostRec && hostRec._lp && hostRec._lq && meta.along) {
            // CORNER-RELATIVE (§5.3): solve the inset's along-wall + height from its stored distances to the
            // host wall's CORNERS and the floor/ceiling edges — SHARED structural features derived from THIS
            // client's own capture — so it lands at the right physical spot regardless of how this device
            // (or a guest) happened to centre its scan of the wall. Orientation is the wall's (snapInsets
            // re-adopts it and pins the standoff). hostRec._lq is raw-plane (+Y=normal), what reconstructInset
            // expects. Beats the old centroid ride, which shifted the guest's mid-wall insets along the wall.
            var sol = RS.reconstructInset(THREE, hostRec, localCorners.get(hostId), floorYL, ceilYL,
                                          { along: meta.along, vertical: meta.vertical });
            if (!sol) return;
            pos.copy(sol.position); rawQ.copy(hostRec._lq);
            how = "corner-relative wall=" + hostId.slice(-7) + (sol.fallback ? " [" + sol.fallback + "]" : "");
          } else if (hostRec && hostRec._lp && hostRec._lq && hostSeed && hostSeed.transform) {
            // LEGACY RIDE (pre-§5.3 seeds without structural distances): apply the inset's seed offset-FROM-
            // its-wall onto the wall's LOCAL captured pose. Preserves along/height but rides the wall centroid,
            // so a guest's mid-wall inset can shift — kept only as a graceful fallback. _lq is raw-plane; undo
            // the Rx(+90°) to the a-plane frame the seed poses use.
            var hostQ = hostRec._lq.clone().multiply(RX90.clone().invert());
            var hostLocal = new THREE.Matrix4().compose(hostRec._lp.clone(), hostQ, new THREE.Vector3(1, 1, 1));
            var aq = new THREE.Quaternion(), is = new THREE.Vector3();
            hostLocal.multiply(mat(hostSeed.transform).invert().multiply(mat(e.transform))).decompose(pos, aq, is);
            rawQ.copy(aq.multiply(RX90)); how = "ride wall=" + hostId.slice(-7);
          } else {
            // No recorded/rendered host wall → fall back to a free multilateration against the local walls.
            var p = (e.transform || {}).position || [0, 0, 0];
            var entity = { mode: "free", quaternion: eulerYXZToQuat(THREE, (e.transform || {}).rotation || [0, 0, 0]),
              position: new THREE.Vector3(p[0], p[1], p[2]) };
            var solm = PA.solveAnchor(THREE, PA.authorAnchor(THREE, entity, refPl), localPl);
            if (!solm.ok) return;                                       // degenerate / too few walls → skip
            pos.copy(solm.position); rawQ.copy(solm.quaternion.clone().multiply(RX90)); how = "multilat";
          }
          // Skip if a CAPTURED same-semantic inset already sits at this spot (within 25 cm) — recovering it
          // would double the inset (the flickering-twin symptom). The live capture wins.
          var covered = presentInsets.some(function (s) {
            return s.semantic === sem && Math.hypot(s.position[0] - pos.x, s.position[1] - pos.y, s.position[2] - pos.z) < 0.25;
          });
          if (covered) return;
          // Carry _lp/_lq (raw-plane) so snapInsets snaps the recovered inset co-planar to its wall, and
          // hostWall (the recorded association, §5.2) so it snaps to THAT wall. rotation is the a-plane euler
          // eulerYXZ derives from the raw-plane quat.
          out.push({ id: e.id, semantic: sem, extent: sf.extent, holes: sf.holes, debug: {}, _recovered: true,
            hostWall: hostId,
            position: [pos.x, pos.y, pos.z],
            rotation: RS.eulerYXZ(THREE, { x: rawQ.x, y: rawQ.y, z: rawQ.z, w: rawQ.w }),
            _lp: pos.clone(), _lq: rawQ.clone() });
          if (!self._recovered[e.id]) {
            self._recovered[e.id] = 1;
            debugLog("recover", "surface " + e.id + " (" + sem + ") reconstructed (" + how + ")", true);
          }
        });
        return out;
      },
      // Record a churn event AND keep it in a short ring, so a [mark] press can dump what was happening to
      // the surface set in the moments before you pressed it. The ring is the difference between "the log
      // says a wall re-minted at 14:02" and "the wall re-minted, and you pressed the marker at 14:02".
      _churn: function (ev, fields) {
        geoLog("churn." + ev, fields);
        this._churnRing.push({ ev: ev, id: fields && fields.id, t: Math.round(performance.now()) });
        if (this._churnRing.length > 20) this._churnRing.shift();
      },
      // Advance THE absence counter for every reference surface, from what this capture actually contained,
      // and log what changed. Runs for owner and guest alike (both run Pass B) and BEFORE the render and
      // the POST gate, which only read the result: the element is dropped and the id leaves `_known` on
      // the capture the counter crosses WM.ABSENT_N, and not before, and never one without the other.
      //
      // `surfaces` is what Pass B captured — anything in _ref that is not in it was not captured THIS
      // capture (a reconstructed seed surface is not captured; it is drawn, and the log already says so
      // once via `recover`). `curRef` is every detected plane in the reference frame, which is what makes
      // the device-vs-matcher discrimination possible: if no plane of that semantic is anywhere near, the
      // Quest never emitted it; if one is right there, the matcher rejected it and we can say which gate.
      _trackAbsence: function (surfaces, curRef) {
        var RS = window.SpaceSnap, self = this;
        var present = {};
        surfaces.forEach(function (s) { present[s.id] = 1; });
        // The two faces of one doorway, by _ref id — so an absent face can ask "is my other face being
        // looked at right now?" without an O(n²) scan per absent surface.
        //
        // A doorway is two planes, one per room, and the Quest emits the one you are looking through. So
        // a door face vanishing WHILE ITS SIBLING IS VISIBLE is not a door that went away — it is the far
        // side of a door you are standing in front of. Pruning it would cost its styling for nothing
        // (investigations/surface-churn.md: doors are the largest churn bucket). Gated on the sibling
        // being seen THIS capture, which makes it self-limiting: walk away and neither face is detected,
        // the counter resumes, and a genuinely removed door still prunes.
        //
        // EXPECT THIS NEVER TO FIRE on current firmware. `detectedPlanes` is the persisted Room Setup
        // delivered wholesale every frame, not gaze-dependent, so both faces of a doorway are offered
        // whatever you are looking at. Confirmed by a device run on 2026-09-24: every doorway walked,
        // 66/67 planes held, zero pair_held. Kept as a cheap net, and because a `churn.pair_held` event
        // would be real news — it would mean detectedPlanes had become gaze-dependent, which a good deal
        // of this design assumes it is not. Nothing should depend on it firing.
        var doorPair = {};
        if (RS && RS.sameDoorway) {
          var vert = this._ref.filter(function (r) { return r.orient === "vertical" && r.pos; });
          vert.forEach(function (a) {
            vert.forEach(function (b) { if (RS.sameDoorway(a, b)) doorPair[a.id] = b.id; });
          });
        }
        this._ref.forEach(function (r) {
          if (!r.id) return;
          var here = !!present[r.id];
          if (here) { self._seenOnce[r.id] = 1; delete self._pairHeld[r.id]; }
          else {
            var twin = doorPair[r.id];
            if (twin && present[twin]) {
              if (!self._pairHeld[r.id]) {
                self._pairHeld[r.id] = 1;
                self._churn("pair_held", { id: r.id, sem: r.sem, twin: twin });
              }
              return;                                   // excused: not counted, not logged as a miss
            }
          }
          // A surface cannot be judged MISSING while the headset is still revising where its planes are,
          // or while our fit does not explain the room. 2026-09-29: the selection gate forced at 2.8 s,
          // matching ran against a model still 13 cm from ours, `real_wall_157` missed the perpendicular
          // gate by 4.6 cm, and the wall the director had painted grey was pruned — carrying its styling,
          // the one thing here that cannot be re-derived. `absenceStep` withholds the count rather than
          // ignoring it: a tally that built through the settle would fire the instant it ended.
          var st = WM.absenceStep(self._absent[r.id], here, self._mayPrune);
          self._absent[r.id] = st.n;
          if (!st.ev || !window.CONJURE_GEOMETRY_LOG || !RS) return;
          if (st.ev === "regain") { self._churn("regain", { id: r.id, sem: r.sem, after: st.n }); return; }
          // `miss` and `gone`: explain it with the matcher that actually ran. An inset goes through
          // matchInset (host wall + along-slot); everything else through matchCost, which is what
          // explainNoMatch models. `ever` separates a surface lost mid-session from a seed entry that was
          // never captured since entry — different causes (§10.1) that used to be indistinguishable, since
          // the never-captured case was simply not logged.
          var inset = !!INSET_SEMS[r.sem];
          var why = inset ? RS.explainInsetNoMatch(r, self._insetDiag)
                          : RS.explainNoMatch(AFRAME.THREE, r, curRef, window.CONJURE_WALL);
          // WIDTHS, for insets only. A doorway whose frame is sometimes segmented as the door reads ~2x
          // wide on one side, and a width that flips between captures moves the along-slot with it — the
          // rival explanation for door churn, and undecidable without this field.
          self._churn("miss", { id: r.id, sem: r.sem, n: st.n, gone: st.ev === "gone" || undefined,
                                ever: !!self._seenOnce[r.id], why: why.why, gate: why.gate,
                                val: why.val, tol: why.tol, near: why.id, dist: why.dist,
                                rw: inset && r.ext ? +r.ext[0].toFixed(3) : undefined,
                                cw: inset ? why.cw : undefined });
        });
      },
      // The room's HEIGHTS, and whether one of them has moved relative to the rest of the space.
      //
      // The anomaly test is the part that matters: it fires WITHOUT anyone noticing. Registration solves yaw
      // about gravity plus an x/z translation (spec §4), so it never touches y — which means height
      // DIFFERENCES are identical in F_track and F_ref, and the persisted seed is therefore a valid baseline
      // for a live capture with no extra bookkeeping. Take each surface's live-minus-seed height, subtract
      // the MEDIAN of those (which absorbs any whole-space offset, e.g. a different local-floor origin
      // between sessions), and what remains is "this floor moved relative to the rest of the space" — which
      // is exactly the reported symptom, and cannot be explained away as drift.
      _logLevel: function (localSurfaces) {
        var RS = window.SpaceSnap;
        if (!RS) return null;
        var cen = this._census = RS.heightCensus(AFRAME.THREE, localSurfaces);   // …also what [mark] dumps
        // Keep the floor SURFACES too (three references, already live): the marker needs their footprints
        // to say which ROOM a measured error belongs to, and the census carries only heights.
        this._censusFloors = localSurfaces.filter(function (s) { return s.semantic === "floor"; });
        var flat = {};
        cen.floors.forEach(function (f) { flat[f.id] = f.y; });
        cen.ceilings.forEach(function (c) { flat[c.id] = c.y; });
        // Emit gate: the first census of a session, then only when a height moves >2 cm from the last
        // LOGGED one (matching the apply-gate's own tolerance) or the set of horizontals changes. A settled
        // session writes one line on entry and nothing after.
        var prev = this._lastLevel, moved = !prev;
        if (prev) {
          var keys = Object.keys(flat), pkeys = Object.keys(prev);
          if (keys.length !== pkeys.length) moved = true;
          else for (var i = 0; i < keys.length; i++) {
            if (prev[keys[i]] == null || Math.abs(prev[keys[i]] - flat[keys[i]]) > 0.02) { moved = true; break; }
          }
        }
        // The deviation test runs EVERY capture even when the census is quiet: a height that has been wrong
        // since entry never "moves", so gating the alarm on movement would miss the whole session.
        var dev = this._levelDeviation(flat);
        var self = this;
        if (!window.CONJURE_GEOMETRY_LOG) return flat;      // census still computed — the fix reads it
        dev.forEach(function (d) {
          if (Math.abs(d.dev) <= 0.05) { delete self._levelAlarm[d.id]; return; }
          if (self._levelAlarm[d.id]) return;             // edge-triggered: report once per excursion
          self._levelAlarm[d.id] = 1;
          geoLog("level.anomaly", { id: d.id, sem: d.sem, dev: mm(d.dev), live: mm(d.live), seed: mm(d.seed),
                                    others: dev.length });
          moved = true;                                   // …and attach the full census to the same flush
        });
        if (!moved) return flat;
        this._lastLevel = flat;
        geoLog("level.census", {
          floors: cen.floors.map(function (f) { return { id: f.id, y: mm(f.y) }; }),
          ceilings: cen.ceilings.map(function (c) { return { id: c.id, y: mm(c.y) }; }),
          // Walls carry only their gap to the floor below them: the raw bottom is a big number that changes
          // with every relocalization, while the GAP is frame-independent and is the thing that says whether
          // a wall moved WITH its floor or not. Reported per room (grouped by that floor id).
          walls: cen.walls.filter(function (w) { return w.floor; }).map(function (w) {
            return { id: w.id, floor: w.floor, gap: mm(w.gap) }; }),
          // Insets by height and host. Their absence is why a door reported as sitting low could only be
          // reasoned about through its wall — the one surface in the room the log could not see.
          // `h` rides along because a centre alone cannot distinguish "the inset moved" from "the Quest
          // fitted a taller plane this time" — the ambiguity that left a door's direction unreadable.
          insets: cen.insets.map(function (i) {
            return { id: i.id, sem: i.sem, y: mm(i.y), h: mm(i.h), host: i.host }; }),
        });
        return flat;
      },
      // THE MARKER (docs/backlogs/spaces-geometry.md). Press the bound `mark` control and this writes
      // everything the system knows about the room's heights, stamped with the CONTROLLER's own height.
      //
      // It exists because for the raised-floor symptom the system has NO ground truth: nothing internal can
      // tell it that the rendered floor is four inches above the physical one, so no automatic probe can
      // trigger on it. Rest the controller on the real floor, press: `err` is then the actual error, in
      // metres, which is a number that exists nowhere else in the system. (`grip` is the controller's own
      // pose, a few cm above whatever it rests on — a small fixed bias, immaterial against a 10-15 cm signal
      // and constant across sessions, so the session-to-session DELTA is exact regardless.)
      //
      // Cost: `ConjurePointers.list` is cached per XRFrame and controller-beams already populates it every
      // frame, so this adds a filter over ~2 pointers and a rising-edge check. Nothing else runs until the
      // button actually goes down.
      _markProbe: function (frame, refSpace, sceneEl) {
        var CP = window.ConjurePointers;
        if (!window.CONJURE_GEOMETRY_LOG || !CP) return;
        var ptrs;
        try { ptrs = (CP.acting || CP.controllers).call(CP, sceneEl); } catch (e) { return; }
        var hit = null;
        for (var i = 0; i < ptrs.length; i++) if (ptrs[i].started("mark")) { hit = ptrs[i]; break; }
        if (!hit) return;
        var gripY = null, gripP = hit.origin;
        try {                                              // the physical controller, not the ray origin
          var gp = hit.source.gripSpace && frame.getPose(hit.source.gripSpace, refSpace);
          if (gp) { gripY = gp.transform.position.y; gripP = gp.transform.position; }
        } catch (e) { /* grip space is optional */ }
        var cen = this._census || { floors: [], ceilings: [], walls: [] };
        var flat = {};
        cen.floors.concat(cen.ceilings).forEach(function (f) { flat[f.id] = f.y; });
        var dev = this._levelDeviation(flat);
        // Which floor are you standing over? Attributing the error to a ROOM is the whole point, and it has
        // to be by FOOTPRINT: nearest-by-height is wrong in exactly the case this exists for — with one
        // room's floor rendered 13 cm high and the controller on the real floor, the nearest floor plane by
        // height is the one in the other room, so the marker would blame the wrong room.
        var under = window.SpaceSnap.floorUnder(AFRAME.THREE, this._censusFloors || [], gripP.x, gripP.z);
        var over = null;
        if (under) cen.floors.forEach(function (f) { if (f.id === under.id) over = f; });
        var vp = frame.getViewerPose(refSpace);
        var res = this._regRes || [], rsum = 0, rmax = 0;
        res.forEach(function (w) { rsum += w.res; if (w.res > rmax) rmax = w.res; });
        geoLog("mark", {
          hand: hit.handedness || undefined,
          grip_y: gripY == null ? undefined : mm(gripY),
          ray_y: mm(hit.origin.y),
          head_y: vp ? mm(vp.transform.position.y) : undefined,
          floor: over ? over.id : undefined,
          floor_y: over ? mm(over.y) : undefined,
          // Positive = the rendered floor sits ABOVE where the controller is resting: the reported symptom.
          err: over && gripY != null ? mm(over.y - gripY) : undefined,
          floors: cen.floors.map(function (f) { return { id: f.id, y: mm(f.y) }; }),
          ceilings: cen.ceilings.map(function (c) { return { id: c.id, y: mm(c.y) }; }),
          dev: dev.map(function (d) { return { id: d.id, dev: mm(d.dev) }; }),
          reg: this._regStat || undefined,
          res_mu: res.length ? mm(rsum / res.length) : undefined,
          res_max: res.length ? mm(rmax) : undefined,
          ref: this._ref.length,
          churn: this._churnRing.slice(),                   // what the surface set was doing just before this
        });
        geoFlush();                                         // land it now — you may take the headset off next
        debugLog("mark", "geometry marker recorded"
          + (over && gripY != null ? " — " + over.id + " err=" + mm(over.y - gripY) + "m" : ""), true);
      },
      // Live heights vs the persisted seed's, whole-space offset removed — WM.levelDeviation holds the rule
      // and its reasoning; this just supplies the seed side from the current snapshot.
      _levelDeviation: function (flat) {
        if (!docSurfaces) return [];
        var seed = {};
        docSurfaces.forEach(function (e) {
          var sem = (e.meta || {}).semantic;
          if (sem !== "floor" && sem !== "ceiling") return;
          var p = (e.transform || {}).position;
          if (p) seed[e.id] = { y: p[1], sem: sem };
        });
        return WM.levelDeviation(flat, seed);
      },
      // The space-snapping geometry lives in the pure, unit-tested client/space-snap.js (SpaceSnap). These
      // thin wrappers adapt it to the component's state (this._ref, this._regStat). See that file.
      _euler: function (q) { return window.SpaceSnap.eulerYXZ(AFRAME.THREE, q); },
      _yawOf: function (n) { return window.SpaceSnap.yawOf(n); },
      // A rooms step threw. It must not cost the capture — segmentation and the residual probe are both
      // strictly additive — but a swallowed exception needs somewhere READABLE to land, and a headset's
      // console is not that: reaching it means chrome://inspect against a device someone is wearing, which
      // is not a step anyone performs while debugging in AR. So it goes to the always-on geometry log,
      // where a grep finds it afterwards, like every other fault on that lane.
      //
      // Once per distinct failure, since anything throwing here throws on every capture at ~0.5 Hz and a
      // log that floods stops being affordable to leave running.
      _roomFail: function (where, err) {
        var msg = (err && (err.message || err)) + "";
        var seen = this._roomFails = this._roomFails || {};
        var key = where + ":" + msg;
        console.warn("[conjure] room " + where + " failed", err);
        if (seen[key]) return;
        seen[key] = 1;
        geoLog("room.error", { where: where, msg: msg.slice(0, 200) });
      },

      // Per-room registration residuals → the geometry event log (§10). MEASURES ONLY: nothing here moves
      // a surface. The first increment of piecewise-rigid registration is finding out how large the
      // effect is in the field, because §1's ~9 cm is an aggregate over one space on one day.
      //
      // Change-gated like every other event in that log, so a settled space emits nothing: a room is
      // reported when it first has a fit, when its residual moves by more than a centimetre, or when the
      // verdict flips. Without that this would post ~0.5 Hz forever and the log would stop being
      // affordable to leave running for weeks.
      _logRoomResiduals: function (seg) {
        if (!seg || !seg.rooms || !this._regRes || !this._ref || !this._ref.length) return;
        // Key the residual by the PERSISTENT room id where we know it, falling back to the defining floor
        // before the first resolution has come back. A log keyed by a floor surface id is readable only
        // against another log; keyed by room_2 it is readable against query_space.
        var byFloor = {};
        Object.keys(spaceRooms).forEach(function (rid) {
          var fl = spaceRooms[rid] && spaceRooms[rid].floor;
          if (fl) byFloor[fl] = rid;
        });
        var roomOf = {};
        seg.rooms.forEach(function (rm) {
          var rid = byFloor[rm.floor] || rm.floor;
          rm.ids.forEach(function (id) { roomOf[id] = rid; });
        });
        // Kept for the NEXT capture's identity refinement (§step 4). Segmentation runs at the end of a
        // capture, after the ids it labels have been resolved, so the partition is always one capture
        // behind where matching needs it — which costs nothing, because the partition is a property of
        // the seed and does not change between captures. A capture with no previous labels simply does
        // not refine, which is the same thing as today's behaviour.
        this._roomOf = roomOf;
        var rows;
        try {
          rows = window.SpaceSnap.roomResiduals(AFRAME.THREE, this._regRes, this._ref, roomOf);
        } catch (err) { this._roomFail("residuals", err); return; }
        var gate = WM.roomResidualGate(this._roomRes || {}, rows);
        this._roomRes = gate.next;
        gate.emit.forEach(function (r) {
          geoLog("room.residual", {
            room: r.room, n: r.n, walls: r.nz,
            before: +r.before.toFixed(4), after: +r.after.toFixed(4),
            dx: +r.dx.toFixed(4), dz: +r.dz.toFixed(4),
            // Reported beside the fit, never folded into it: §10.2's detector rests on registration not
            // touching height, so an applied per-room y would cancel what it measures.
            dy: r.dy == null ? null : +r.dy.toFixed(4),
            // Rotation, in DEGREES because that is how anyone reads a room being askew, and measured from
            // the normals — a wall's perpendicular offset cannot see its room rotate. `yaw_sd` is what
            // separates a rotated room (every wall by the same angle) from one mismatched wall (the mean
            // moves a little, the spread a lot), so neither number means anything without the other.
            dyaw: r.dyaw == null ? null : +(r.dyaw * 180 / Math.PI).toFixed(3),
            yaw_sd: r.yawSd == null ? null : +(r.yawSd * 180 / Math.PI).toFixed(3),
            yaw_n: r.nyaw, yaw_would_apply: r.yawOk,
            would_apply: r.ok, applied: false,
          });
        });
      },
      _register: function (cur) {
        var r = window.SpaceSnap.register(AFRAME.THREE, cur, this._ref, window.CONJURE_REG);
        this._regStat = r.stat;
        this._regRes = r.residuals || null;   // per-wall fit residuals for the --debug-registration probe
        return r.Tmat;
      },
      // Worker reply: the off-thread register() result. Reconstruct the Matrix4 and run the capture's render
      // continuation (`finish`, stashed at post time). A sequence guard drops a stale reply (belt-and-braces —
      // the 2 s throttle already means only one solve is ever in flight). Errors in finish are contained so a
      // single bad capture can't wedge the message pump.
      _onSolve: function (m) {
        if (!m || m.type !== "register") return;
        var p = this._pendingSolve;
        if (!p || m.seq !== p.seq) return;                 // stale / superseded / none pending → drop
        this._pendingSolve = null;
        this._regStat = m.stat; this._regRes = m.residuals || null;   // (sync path: _register sets these)
        var reg = m.els ? new AFRAME.THREE.Matrix4().fromArray(m.els) : null;
        try { p.finish(reg); }
        catch (e) { console.warn("[conjure] capture finish failed", e); debugLog("worker", "finish threw: " + e, true); }
      },
      // While registration can't lock (the Quest's planes are inconsistent after a sleep/relocalization),
      // the world is parked at a stale, WRONG frame. After a few seconds of that, reveal AR passthrough
      // (hide the virtual world + sky) with a headset-locked hint so you can safely step out of the play
      // boundary and back in — which forces the Quest to re-localize and lets registration re-lock.
      // Auto-restores the moment a confident lock returns.
      // The settling curve, and the two transitions either side of it. Logged every capture while moving
      // because the SHAPE is the point — 2026-09-29 opened at 131 mm and reached 2 mm fifty seconds later,
      // and a log that recorded only the endpoints could not have shown that the damage happened at 2.8 s.
      _geoLogSettle: function (became, rms) {
        geoLog("space.settle", {
          rms: rms == null ? null : +rms.toFixed(4),
          run: this._settleRun || 0,
          settled: became === null ? undefined : became,
          since: this._settleT0 ? Math.round(performance.now() - this._settleT0) : undefined,
        });
      },
      _markLost:   function (time) { this._rlStep("lost", time); },
      _markLocked: function (time) { this._rlStep("ok", time); },
      // One place decides; WM.relocStep holds the rule (and its reasoning), this drives the DOM off a
      // showing/hiding TRANSITION so a repeated verdict is idempotent.
      _rlStep: function (ev, time) {
        var next = WM.relocStep(this._rl, ev, time);
        if (next.showing !== this._rl.showing) this._relocalize(next.showing);
        this._rl = next;
      },
      _relocalize: function (on) {
        // A low-frequency, useful signal: tracking lost its lock (passthrough fallback shown) / recovered.
        debugLog("track", on ? "lost lock — showing passthrough + hint"
          + (/^height /.test(this._regStat || "") ? " (" + this._regStat + ")" : "") : "re-locked — restoring world");
        // Into the geometry log too: losing and regaining the lock brackets the window in which ids can
        // churn and planes can re-fit, so it is the context every churn line is read against.
        geoLog("track.lock", { lost: !!on, stat: this._regStat || undefined, ref: this._ref.length });
        var root = document.getElementById("world-root"), sky = document.getElementById("sky");
        var groundedSky = document.getElementById("grounded-sky");
        if (on) {
          if (root) root.setAttribute("visible", false);     // hide the stale/wrong virtual world…
          if (sky) sky.setAttribute("visible", false);       // …and the sky, so AR passthrough shows
          if (groundedSky) groundedSky.setAttribute("visible", false);   // …and any grounded skybox
          document.querySelectorAll("[data-scaffold]").forEach(function (el) { el.setAttribute("visible", false); });
        } else {
          if (root) root.setAttribute("visible", true);
          applyImmersion();                                  // restore sky/scaffold for the current mode
        }
        this._hint(on);
      },
      _hint: function (on) {
        var el = document.getElementById("reloc-hint");
        // WHICH of the three causes, in its own words — `WM.relocHint`. "Step out and back in" re-localizes
        // the headset, which is the remedy for a lost lock and useless for a room still materializing or a
        // space we have not identified yet; given as advice there, it restarts the session and the wait.
        var why = WM.relocHint(this._regStat);
        if (on && !el) {
          var cam = document.querySelector("a-camera") || document.querySelector("[camera]");
          if (!cam) return;
          el = document.createElement("a-entity");
          el.id = "reloc-hint";
          el.setAttribute("position", "0 0 -1.5");           // locked ~1.5 m in front of the headset
          el.setAttribute("text", { value: why.text,
            align: "center", color: INFO_COLOR, width: 1.6, baseline: "center" });
          cam.appendChild(el);
        } else if (on && el) {
          el.setAttribute("text", "value", why.text);        // the cause can change while it is showing
        }
        if (el) el.setAttribute("visible", on);
      },
      // Co-location diagnostics (debug_log only): one line + a head-locked HUD PER capture, so drift is
      // measurable. Shows role, #reference vs #detected planes, the register vote's stat (inliers/total,
      // candidate-yaw count, solved yaw + translation, or the no-lock reason), whether it LOCKed, and the
      // frame's change since the previous capture (Δpos/Δyaw of _Tmat). Reading it:
      //   • Δpos≈0, Δyaw≈0 across captures ⇒ frame is STABLE. If content still looks off, it's a STATIC
      //     mis-registration (wrong frame) — check inliers (low ⇒ weak/ambiguous lock) → matcher work.
      //   • Δpos/Δyaw creeping one way ⇒ frame is WALKING ⇒ unstable registration → matcher work.
      //   • repeated "hold" with low inl=x/y ⇒ never locking (too little overlap from this vantage).
      _diag: function (amOwner, nCur, reg) {
        var m = reg || (this._haveT ? this._Tmat : null), dTxt = "";
        if (m) {
          var e = m.elements, yaw = Math.atan2(e[8], e[0]) * 180 / Math.PI, px = e[12], pz = e[14];
          if (this._lastDiag) {
            var dy = Math.abs(((yaw - this._lastDiag.yaw + 540) % 360) - 180);
            var dp = Math.hypot(px - this._lastDiag.px, pz - this._lastDiag.pz);
            dTxt = "  Δpos=" + dp.toFixed(3) + "m Δyaw=" + dy.toFixed(1) + "°";
          }
          this._lastDiag = { yaw: yaw, px: px, pz: pz };
        }
        // Residual probe (non-rigidity test): after the best rigid fit, how far is each covered plane from
        // its reference, and how does that vary with the wall's distance from the frame origin? A flat
        // offset everywhere ⇒ a bad-but-rigid lock; residuals GROWING with distance ⇒ the map is non-rigid
        // (a single rigid transform can't fit — the "frozen room goes askew" thread). HUD gets μ/max + the
        // worst wall's distance; the full per-wall list goes to the log for offline residual-vs-distance.
        var res = this._regRes || [], rTxt = "";
        if (res.length) {
          var sum = 0, mx = 0, mxD = 0;
          res.forEach(function (w) { sum += w.res; if (w.res > mx) { mx = w.res; mxD = w.dist; } });
          rTxt = "  res μ=" + Math.round(sum / res.length * 100) + "cm max=" + Math.round(mx * 100) + "cm @" + mxD.toFixed(1) + "m";
          debugLog("residual", res.map(function (w) {
            return (w.id ? String(w.id).slice(-7) : "?") + " " + Math.round(w.res * 100) + "cm@" + w.dist.toFixed(1) + "m";
          }).join(" | "), window.CONJURE_DEBUG_REGISTRATION);
        }
        var line = (amOwner ? "OWNER" : "GUEST") + " ref=" + this._ref.length + " cur=" + nCur
          + "  " + (this._regStat || "?") + (reg ? "  LOCK" : "  hold") + dTxt + rTxt;
        debugLog("coloc", line, window.CONJURE_DEBUG_REGISTRATION);   // gated by --debug-registration, not debug_log
        this._diagHud(line);
      },
      // Pin the skybox to the SPACE's frame (§5d — wall-relative yaw), in BOTH rotation and horizontal
      // position. The <a-sky>/#grounded-sky live as scene children (not inside #world-root, which
      // applySnapshot clears), so left alone they'd hold the arbitrary per-session tracking pose and spin
      // between visits. #world-root is identity in a captured space now, so instead of reading it we apply
      // the registration transform's INVERSE (F_ref → F_track) directly — the same pose #world-root used to
      // carry — so the sky rides the persistent space frame across sessions. Identity before the first lock.
      //
      // POSITION was rotation-only until 2026-09-01, which left the sky the one thing in the scene not
      // anchored to the space: content is parked on the frame, the sky sat at the raw refSpace origin
      // (wherever `local-floor` established this session). Two visible faults came from that. Across
      // sessions a grounded dome's ground centre returned to a different physical spot than the content did.
      // And a Meta-button recenter fires the refSpace `reset` listener: content re-derives and stays put
      // while the sky's centre SLID OUT FROM UNDER IT. Pinning position fixes both, and gives `grab`'s
      // skybox mode a single unambiguous centre to scale about (its radial drag is measured from here).
      //
      // HORIZONTAL ONLY — y is forced to 0, for the same reason canonicalFrame flattens its centroid: the
      // grounded dome's projected ground lands at the ENTITY's y, so a non-zero y floats or sinks the ground
      // you stand on. Registration solves yaw + x/z and never y (specs/spaces-geometry §4), so this should
      // already be ~0; forcing it makes that a property of this code rather than a trusted invariant.
      // The USER's skyYaw is composed on top (specs/dynamics.md §8b). Both rotations are pure yaws about
      // gravity — the derived one is a gravity yaw from the register vote / canonicalFrame's
      // setFromAxisAngle(UP, -theta) — so they are coaxial and commute; order is presentation, not maths.
      // Rotation is about the entity's own origin, which IS its pinned position, so a yaw never moves the
      // sky's centre and `grab`'s radial scale keeps measuring from the same point.
      _pinSky: function () {
        var THREE = AFRAME.THREE, q = new THREE.Quaternion(), p = new THREE.Vector3();
        if (this._haveT && this._Tmat) {
          var s = new THREE.Vector3();
          this._Tmat.clone().invert().decompose(p, q, s);
        }
        // In a VOID world the sky rides the same frameDelta as #world-root, so turning or sliding the world
        // carries its backdrop along — they are one frame. Then skyYaw turns the panorama relative to that.
        if (isVoidWorld) applyFrameDelta(THREE, p, q);
        p.y = 0;                                   // after the delta: the offset is horizontal, but be sure
        if (skyDelta.yaw) {
          q.premultiply(new THREE.Quaternion()
            .setFromAxisAngle(new THREE.Vector3(0, 1, 0), skyDelta.yaw * Math.PI / 180));
        }
        var sky = document.getElementById("sky");
        if (sky) { sky.object3D.quaternion.copy(q); sky.object3D.position.copy(p); }
        var g = document.getElementById("grounded-sky");
        if (g) { g.object3D.quaternion.copy(q); g.object3D.position.copy(p); }
        pinSkyScale();
      },
      _diagHud: function (text) {
        var el = document.getElementById("coloc-hud");
        if (!el) {
          var cam = document.querySelector("a-camera") || document.querySelector("[camera]");
          if (!cam) return;
          el = document.createElement("a-entity");
          el.id = "coloc-hud";
          el.setAttribute("position", "0 -0.35 -1");         // head-locked, lower-center, ~1 m ahead
          el.setAttribute("text", { value: "", align: "center", color: INFO_COLOR, width: 1.2, baseline: "center" });
          el.setAttribute("overlay", "");                    // draw on top so passthrough/room never hides it
          cam.appendChild(el);
        }
        el.setAttribute("text", "value", text);
      },
      // JITTER PROBE: on when `--debug-jitter` (server injects window.CONJURE_DEBUG_JITTER) — decoupled from
      // --debug-registration so the probes measure frame cost WITHOUT the heavy registration diagnostics
      // (residual/coloc logging + fetches) contaminating the numbers. Can also be forced from the console.
      _jitOn: function () { return !!window.CONJURE_DEBUG_JITTER; },
      // JITTER PROBE: sample the WORLD position of a representative real wall + a content object every frame.
      // world-root is identity in a captured space, so these should be dead-flat between captures regardless
      // of head motion — if they stay flat across a visible flick, the flick is compositor reprojection.
      _jSample: function (t) {
        var wr = document.getElementById("world-root"); if (!wr) return;
        var THREE = AFRAME.THREE;
        var pick = this._jPick || (this._jPick = { wall: null, obj: null });
        if (!pick.wall || !pick.wall.isConnected) pick.wall = wr.querySelector('[data-real="1"]');
        if (!pick.obj || !pick.obj.isConnected) {
          pick.obj = null;
          Array.prototype.some.call(wr.children, function (el) {
            if (el._frefPose) { pick.obj = el; return true; } return false; });
        }
        var self = this;
        [["wall", pick.wall], ["obj", pick.obj]].forEach(function (pair) {
          var key = pair[0], el = pair[1]; if (!el || !el.object3D) return;
          var p = new THREE.Vector3(); el.object3D.getWorldPosition(p);
          var ring = self._jPoses[key] || (self._jPoses[key] = []);
          ring.push({ t: t, x: +p.x.toFixed(4), y: +p.y.toFixed(4), z: +p.z.toFixed(4) });
          if (ring.length > 24) ring.shift();
        });
      },
      // JITTER PROBE: how far a probe entity's sampled WORLD position moved on the latest frame (mm) — the
      // last two entries of its _jPoses ring. ~0 on a late frame ⇒ our transform held (the shift was
      // compositor reprojection); nonzero ⇒ we moved it that frame (our bug, or legitimate slew if slew>0).
      _jRingDelta: function (key) {
        var r = this._jPoses[key]; if (!r || r.length < 2) return 0;
        var a = r[r.length - 1], b = r[r.length - 2];
        return Math.round(Math.hypot(a.x - b.x, a.y - b.y, a.z - b.z) * 1000);   // metres → mm
      },
      // JITTER PROBE: stamp a phase boundary inside the capture body (sub-cost breakdown). Cheap; caller
      // gates on JIT so there's zero cost when off.
      _jMark: function (label) { this._jMarks.push({ l: label, t: performance.now() }); },
      // JITTER PROBE: log the per-phase deltas of the capture that just ran, once, on the following frame.
      // `dbg` isolates the --debug-registration-only probes (planes/normals) so we can subtract the cost the
      // measurement itself adds vs. production. A phase missing from the line means its early-return fired.
      _jBreakdown: function () {
        var m = this._jMarks; if (!m || m.length < 2) return;
        var parts = [];
        for (var i = 1; i < m.length; i++) parts.push(m[i].l + "=" + (m[i].t - m[i - 1].t).toFixed(1));
        debugLog("jitter", "COST total=" + (m[m.length - 1].t - m[0].t).toFixed(1) + "ms | " + parts.join(" "), true);
      },
      // JITTER PROBE: the ROLLING pacing report (every ~2 s, independent of any spike). Characterises the
      // "smooth but not quite" case the one-shot spike dump misses: over the window, the mean frame interval,
      // the JITTER (stddev of dt — the actual smoothness metric), p95/max, and how many frames were merely
      // LATE (>1.2x ideal) vs a genuine DROP (>1.5x ideal = missed at least one vsync). `slew=` is the peak
      // slewSet size this window: with --pose-tau>0 the pump writes poses every frame, so nonzero slew means
      // some of any measured motion is EXPECTED easing, not a pipeline miss — the discriminator for tau>0 runs.
      _jPacing: function (ideal, heap) {
        var w = this._jWin, n = w.length;
        this._jWin = []; this._jWinT0 = 0; var peakSlew = this._jWinSlew; this._jWinSlew = 0;
        var late = this._jLate; this._jLate = [];
        var jerk = this._jJerk; this._jJerk = []; var maxJerk = this._jMaxJerk; this._jMaxJerk = 0;
        var rebuilds = geoRebuilds; geoRebuilds = 0;
        if (n < 2) return;
        var sum = 0, max = 0, lateN = 0, drop = 0;
        for (var i = 0; i < n; i++) { var d = w[i]; sum += d; if (d > max) max = d;
          if (d > 1.5 * ideal) drop++; else if (d > 1.2 * ideal) lateN++; }
        var mean = sum / n, varr = 0;
        for (var j = 0; j < n; j++) { var e = w[j] - mean; varr += e * e; }
        var sd = Math.sqrt(varr / n);
        var sorted = w.slice().sort(function (a, b) { return a - b; });
        var p95 = sorted[Math.min(n - 1, Math.floor(n * 0.95))];
        debugLog("jitter", "PACE n=" + n + " ideal=" + ideal.toFixed(1) + " mean=" + mean.toFixed(1)
          + " jit(sd)=" + sd.toFixed(1) + " p95=" + p95.toFixed(1) + " max=" + max.toFixed(1)
          + " late(>1.2x)=" + lateN + " drop(>1.5x)=" + drop + " slew=" + peakSlew
          + " rebuilds=" + rebuilds + " maxjerk=" + maxJerk + "mm"
          + " heap=" + (heap ? (heap / 1048576).toFixed(1) + "MB" : "n/a"), true);
        // Camera/view jerk events this window. Token: jerk-mm(on|late/dt). MANY "on" (on-time) jerks while
        // walking = the pop is a VIEW/tracking stutter, invisible to entity+timing probes, unfixable by
        // render tuning (points at depth-submission for positional reprojection). Only "late" jerks = it's
        // just dropped-frame reprojection after all. No jerks despite a felt pop = look elsewhere entirely.
        if (jerk.length) debugLog("jitter", "JERK(" + jerk.length + ") " + jerk.map(function (r) {
          return r.j + "(" + (r.on ? "on" : "late") + "/dt" + r.dt.toFixed(0) + ")"; }).join(" "), true);
        // Per-late-frame forensics for this window, one line (no per-event fetch). Token:
        //   dt(cap):dW/dO/heapKB/selfMs — dt ms; cap=prev frame ran capture; dW/dO = wall/obj move mm; heap
        //   delta KB; selfMs = the PREVIOUS (overrunning) frame's tick self-time (our JS). Reads:
        //   dW/dO ~0 ⇒ our transforms held → compositor reprojected a dropped frame (shift is outside our code).
        //   selfMs small (<~2) with a big dt ⇒ the stall was OUTSIDE our JS (render/compositor/GC-between-frames)
        //     — nothing left to fix in our code. selfMs ~= dt ⇒ our JS was on the critical path that frame.
        //   big negative heapKB ⇒ a GC pause (Chromium only; Oculus freezes performance.memory, so usually 0).
        if (late.length) debugLog("jitter", "LATE(" + late.length + ") " + late.map(function (r) {
          return r.dt.toFixed(0) + "(" + r.cap + "):" + r.dW + "/" + r.dO + "/" + r.dHeapKB
            + "/" + r.sT.toFixed(1); }).join(" "), true);
      },
      // JITTER PROBE: dump the recent frame-interval ring + the probe world-pose rings, once, on a spike.
      // Frame token: "<dt>" for a normal frame, "<dt>*<cost>" for a frame that ran the capture body (cap).
      // A cap-tagged frame lining up with the dt spike ⇒ the capture is dropping the frame.
      _jDump: function (time, dt) {
        if (time - this._jLastDumpT < 500) return;   // cooldown: ≤2 dumps/sec, so dumping never storms
        this._jLastDumpT = time;
        var frames = this._jFrames.map(function (f) {
          return f.dt.toFixed(1) + (f.cap ? ("*" + f.cost.toFixed(1)) : ""); }).join(" ");
        var pose = function (key) {
          return (this._jPoses[key] || []).map(function (p) {
            return p.x + "," + p.y + "," + p.z; }).join(" ");
        }.bind(this);
        debugLog("jitter", "SPIKE dt=" + dt.toFixed(1) + "ms slew=" + slewSet.size + " | frames[dt(*cap:cost)]: " + frames
          + " | wallW: " + pose("wall") + " | objW: " + pose("obj"), true);
      },
      tick: function (time, timeDelta) {
        var sceneEl = this.el.sceneEl, frame = sceneEl.frame;
        var refSpace = frame && sceneEl.renderer.xr.getReferenceSpace();
        if (!frame || !refSpace) {
          // Desktop / no XR session: A-Frame still ticks (rAF), but everything below (head-frame
          // parking, sky pin, foveation, space capture, jitter probes) is XR-only. The deferred
          // surface-mesh builder (pumpGeo) and pose easing (slewPoses) are frame-INDEPENDENT and MUST
          // still run here — otherwise a desktop viewer never drains the geo queue, so real-surface
          // planes are never built (walls invisible; only edges/wall-art/labels render).
          pumpGeo();
          slewPoses((timeDelta || 0) / 1000);
          return;
        }
        var _jt0 = performance.now();                       // tick self-time start (our JS work this frame)
        var JIT = this._jitOn();
        if (JIT) {                                          // JITTER PROBE: per-frame pacing + pose sampling
          var session = sceneEl.renderer.xr.getSession();
          var refresh = (session && session.frameRate) || 72;   // Quest browser is often 72 Hz, not 90 — the true budget
          var ideal = 1000 / refresh;                           // ideal inter-frame interval (ms)
          if (!this._jLoggedRate) {                             // one-time: what rate are we ACTUALLY running at?
            this._jLoggedRate = true;
            var sr = session && session.supportedFrameRates;
            debugLog("jitter", "RATE current=" + (session && session.frameRate || "?") + "Hz ideal=" + ideal.toFixed(1)
              + "ms supported=[" + (sr ? Array.prototype.join.call(sr, ",") : "?") + "]", true);
          }
          var dt = this._jLastTick ? (time - this._jLastTick) : 0;
          this._jLastTick = time;
          this._jCur = { t: time, dt: dt, cap: 0, cost: 0, self: 0 };
          this._jFrames.push(this._jCur);
          if (this._jFrames.length > 24) this._jFrames.shift();
          this._jSample(time);
          // Sample the JS heap: a used-heap DROP between frames means a GC just ran (Chromium/Oculus only).
          var mem = /** @type {any} */ (performance).memory, heap = (mem && mem.usedJSHeapSize) || 0;
          var dHeapKB = this._jHeap ? Math.round((heap - this._jHeap) / 1024) : 0;
          this._jHeap = heap;
          // Camera/view jerk: sample the head pose and compute the 2nd difference of its position (mm). A
          // large jerk on an ON-TIME frame (dt within budget) is a view/tracking stutter the entity/timing
          // probes can't see; a large jerk only on LATE frames = dropped-frame reprojection.
          var vp = frame.getViewerPose(refSpace);
          if (vp) {
            var hp = vp.transform.position, hr = this._jHead;
            hr.push({ x: hp.x, y: hp.y, z: hp.z });
            if (hr.length > 4) hr.shift();
            if (hr.length >= 3) {
              var a3 = hr[hr.length - 1], b3 = hr[hr.length - 2], c3 = hr[hr.length - 3];
              var jerk = Math.round(Math.hypot(a3.x - 2 * b3.x + c3.x, a3.y - 2 * b3.y + c3.y,
                a3.z - 2 * b3.z + c3.z) * 1000);            // metres → mm
              if (jerk > this._jMaxJerk) this._jMaxJerk = jerk;
              if (jerk > 2) this._jJerk.push({ j: jerk, dt: dt, on: dt <= 1.5 * ideal ? 1 : 0 });
            }
          }
          // Rolling pacing window: accumulate every dt, note peak slew activity, report every ~2 s (below).
          if (dt > 0) this._jWin.push(dt);
          if (slewSet.size > this._jWinSlew) this._jWinSlew = slewSet.size;
          if (!this._jWinT0) this._jWinT0 = time;
          // Per-late-frame forensics: a frame past 1.2x ideal is "late". Buffer a compact record (dt, whether
          // the PREVIOUS frame ran the capture body — the usual overrun source — how far our sampled wall/obj
          // moved THIS frame in mm, and the heap delta). dW/dO ~0 with a late dt ⇒ our transforms held and the
          // compositor reprojected (outside our code); a nonzero dW/dO ⇒ WE moved it that frame. Flushed in
          // the PACE line below (one fetch/window), so capturing every late frame adds no per-event fetch.
          if (dt > 1.2 * ideal) {
            var prev = this._jFrames[this._jFrames.length - 2];
            this._jLate.push({ dt: dt, cap: prev ? prev.cap : 0,
              dW: this._jRingDelta("wall"), dO: this._jRingDelta("obj"), dHeapKB: dHeapKB,
              sT: prev ? (prev.self || 0) : 0 });   // PREVIOUS frame's tick self-time — the frame that overran
          }
          if (time - this._jWinT0 >= 2000) this._jPacing(ideal, heap);
          // Hard-spike dump: refresh-relative by default (1.5x ideal = missed ≥1 vsync), CONJURE_JITTER_DT_MS overrides.
          var dtThresh = window.CONJURE_JITTER_DT_MS || (1.5 * ideal);
          if (dt > dtThresh) this._jDump(time, dt);
          if (this._jCapSeq !== this._jLoggedSeq && this._jMarks.length > 1) {    // sub-cost of the prev capture
            this._jLoggedSeq = this._jCapSeq; this._jBreakdown();
          }
        }
        if (refSpace !== this._resetSpace) {                // (re)subscribe to recenter events
          this._resetSpace = refSpace;
          if (refSpace.addEventListener) refSpace.addEventListener("reset", this._onReset);
        }
        this._updateWorldFrame(frame, refSpace);            // EVERY frame: park #world-root on the frame
        this._pinSky();                                     // …and pin the sky to that SAME frame (see below)
        pumpGeo();                                           // EVERY frame: drain a few deferred mesh rebuilds (time-sliced)
        slewPoses((timeDelta || 0) / 1000);                  // EVERY frame: ease surfaces/content toward their targets (pose-smoothing; no-op when disabled)
        this._markProbe(frame, refSpace, sceneEl);           // EVERY frame: rising edge of the `mark` control (see _markProbe)
        if (window.SurfaceOverlay) window.SurfaceOverlay.poll(sceneEl);   // EVERY frame: rising edge of `surfaces` (layer cycle)
        // Apply the configured foveated-rendering level once the XR session exists — OVERRIDES index.html's
        // hardcoded foveationLevel (docs: GPU-bound dropped frames while walking). Higher = periphery drawn
        // at lower resolution = less GPU (fewer drops) at the cost of peripheral sharpness/moiré; 0 = full-res
        // everywhere. Set via --foveation (window.CONJURE_FOVEATION); default 0 leaves today's behaviour.
        if (!this._foveationSet) {
          var fov = window.CONJURE_FOVEATION;
          var xrm = sceneEl.renderer.xr;
          if (fov == null) { this._foveationSet = true; }        // not injected → keep index.html default
          else if (xrm && xrm.getSession()) {
            try { xrm.setFoveation(Math.max(0, Math.min(1, +fov || 0))); } catch (e) { /* older three */ }
            this._foveationSet = true;
            debugLog("render", "foveation applied=" + fov + " (now " + xrm.getFoveation() + ")");
          }
        }
        // One-time render diagnostic: the actual foveation + XR framebuffer size + per-eye viewport. Tells
        // us whether foveation is really off (peripheral-blur suspect) and whether the used viewport is a
        // sub-rect of the framebuffer (the fuzzy right/bottom-band suspect). debug_log-gated, logged once.
        if (window.CONJURE_DEBUG_LOG && !this._loggedRender) {
          this._loggedRender = true;
          try {
            var xr = sceneEl.renderer.xr, session = xr.getSession(), bl = session && session.renderState.baseLayer;
            var vp = "", vpose = frame.getViewerPose(refSpace);
            if (vpose && bl) vpose.views.forEach(function (v, i) {
              var p = bl.getViewport(v); vp += " eye" + i + "=" + p.x + "," + p.y + " " + p.width + "x" + p.height; });
            debugLog("render", "foveation=" + xr.getFoveation()
              + " fb=" + (bl ? bl.framebufferWidth + "x" + bl.framebufferHeight : "?") + vp);
          } catch (e) { debugLog("render", "diag failed: " + e); }
        }
        if (!frame.detectedPlanes) return;                  // capture needs plane detection
        if (refused) return;                                // refused by the admission gate → don't capture,
                                                            // register, or post geometry into a space we're not in
        var CAPTURE_MS = window.CONJURE_CAPTURE_MS || 2000; // recapture cadence (--capture-interval), ~0.5 Hz
        var RETRY_MS = Math.max(0, CAPTURE_MS - 300);       // after a rejected capture, retry ~300 ms sooner
        // Stamp this frame's tick self-time (our JS: updateWorldFrame + pinSky + pumpGeo + slewPoses + probes)
        // BEFORE the throttle return — so ordinary frames (which return here, the ones that drop with cap=0)
        // record their full per-frame JS cost. Capture frames continue past this; their heavier body is timed
        // separately by COST, so self here is their pre-capture floor.
        if (this._jCur) this._jCur.self = performance.now() - _jt0;
        if (time - this.lastPost < CAPTURE_MS) return;      // throttle
        if (JIT) {                                          // JITTER PROBE: this frame runs the capture body
          var _jfr = this._jFrames[this._jFrames.length - 1];
          if (_jfr) _jfr.cap = 1;
          this._jCapT0 = performance.now();                 // wall-clock cost of the synchronous capture work
          this._jCapSeq++;                                  // start a fresh sub-cost timeline for this capture
          this._jMarks = [{ l: "start", t: this._jCapT0 }];
        }
        var THREE = AFRAME.THREE, self = this, UP = new THREE.Vector3(0, 1, 0);

        // Pass A — read every detected plane in the CURRENT refSpace (no world frame applied yet).
        var cur = [];
        // SETTLING PROBE. How much the HEADSET'S OWN model moved since the last capture — not how far it
        // sits from ours. That distinction is the whole point: distance-from-stored stays large when the
        // room genuinely changed (you moved a bookcase), so a gate built on it holds for ever or needs a
        // timeout, and the timeout is how a wall got eaten on 2026-09-29. Self-change goes quiet as soon
        // as the headset stops revising, whatever the room did.
        //
        // Keyed on the XRPlane OBJECT, which `detectedPlanes` returns identically frame to frame while a
        // plane stays tracked — so this needs no matching, no ids and no stored reference, and therefore
        // works on a first capture, in a brand-new space, and for a guest who has nothing stored.
        var moveSum = 0, moveN = 0;
        var SETTLE_GAP = +window.CONJURE_SETTLE_GAP_MS || CAPTURE_MS;   // a pose pair must span a real interval
        frame.detectedPlanes.forEach(function (plane) {
          var pose;
          try { pose = frame.getPose(plane.planeSpace, refSpace); } catch (e) { return; }
          if (!pose) return;
          var rp = pose.transform.position, ro = pose.transform.orientation;
          // The baseline is REFRESHED ONLY WHEN IT IS MEASURED, and that is the whole correction. During
          // loading and selection the capture retries every ~300 ms rather than the usual 2 s; overwriting
          // the sample each time meant comparing two poses taken between device updates, reading exactly
          // zero, and calling it calm — which opened the gate at 906 ms on 2026-09-30 and cost two styled
          // surfaces. Holding the old pose until the gap is wide enough lets the interval grow instead.
          var wasAt = self._planeWas.get(plane);
          if (!wasAt) {
            self._planeWas.set(plane, { x: rp.x, y: rp.y, z: rp.z, t: time });
          } else if (time - wasAt.t >= SETTLE_GAP) {
            var mdx = rp.x - wasAt.x, mdy = rp.y - wasAt.y, mdz = rp.z - wasAt.z;
            moveSum += mdx * mdx + mdy * mdy + mdz * mdz; moveN++;
            self._planeWas.set(plane, { x: rp.x, y: rp.y, z: rp.z, t: time });
          }
          var quat = new THREE.Quaternion(ro.x, ro.y, ro.z, ro.w);
          var nrm = UP.clone().applyQuaternion(quat);       // the plane's normal (its local +Y), in refSpace
          var poly = plane.polygon || [];
          var minx = 1e9, maxx = -1e9, minz = 1e9, maxz = -1e9, miny = 1e9, maxy = -1e9;
          poly.forEach(function (pt) {
            minx = Math.min(minx, pt.x); maxx = Math.max(maxx, pt.x);
            minz = Math.min(minz, pt.z); maxz = Math.max(maxz, pt.z);
            miny = Math.min(miny, pt.y); maxy = Math.max(maxy, pt.y);
          });
          cur.push({
            pos: new THREE.Vector3(rp.x, rp.y, rp.z), quat: quat, nrm: nrm,
            nyaw: Math.atan2(nrm.x, nrm.z),
            sem: plane.semanticLabel || (plane.orientation === "horizontal" ? "floor" : "wall"),
            orient: plane.orientation || (Math.abs(nrm.y) > 0.7 ? "horizontal" : "vertical"),
            ext: [poly.length ? (maxx - minx) : 1, poly.length ? (maxz - minz) : 1],
            poly: poly, polyY: [miny, maxy], raw: { pos: [rp.x, rp.y, rp.z], quat: [ro.x, ro.y, ro.z, ro.w] }
          });
        });
        if (!cur.length) return;
        if (JIT) this._jMark("passA");                      // read all detectedPlanes → cur

        // Is the headset's model still moving? `settled` needs the change to be small AND to have STAYED
        // small — one quiet capture in the middle of a settle proves nothing, and the run length is what
        // separates "converged" from "passing through zero on the way somewhere else".
        // Still filling in? 26 planes of an expected 67 at 1 ms and 66 by 300 ms is the loading burst, and
        // nothing measured inside it describes a model that has finished moving.
        var grew = cur.length - (this._lastPlaneN || 0) > 1;
        this._lastPlaneN = cur.length;
        var mc = WM.settleRms(moveSum, moveN, cur.length, grew);
        this._modelChange = mc;
        var sg = WM.settleGate(this._settleRun, this._settled, mc,
                               { quiet: +window.CONJURE_SETTLE_RMS || 0.004,
                                 need: +window.CONJURE_SETTLE_RUN || 3 });
        this._settleRun = sg.run; this._settled = sg.settled;
        // Settled just now ⇒ RE-DECIDE every id minted on the bad frame instead of promoting it. Dropping
        // them here, before this capture's matching runs, means the planes they stood for are re-matched
        // against the good frame in this very capture — and almost always answer to the reference they
        // should have matched first time. Releasing them instead is what grew the seed 68 → 78 against a
        // device reporting 66 planes, and the prune that eventually followed took styled neighbours and
        // the kitchen's defining floor with it.
        if (sg.became === true) {
          var dp = WM.discardProvisional(this._ref, this._mintedUnsettled);
          this._ref = dp.ref;
          var self0 = this;
          dp.dropped.forEach(function (id) { delete self0._known[id]; delete self0._absent[id]; });
          if (dp.dropped.length) geoLog("churn.provisional_dropped", { n: dp.dropped.length });
          this._mintedUnsettled = {};
        }
        if (sg.became !== null) this._geoLogSettle(sg.became, mc);

        // May this capture do what it cannot undo? Settling says the DEVICE stopped moving; it says
        // nothing about whether our transform explains the room, and 2026-10-08 came apart in exactly
        // that gap. Coverage and residual are already computed by `register` — read them rather than
        // trusting the device's calm on its own.
        var res = this._regRes || [], covFrac = null, resid = null, self1 = this;
        // Coverage is measured against the LIVE reference: `_ref` keeps an entry after its surface is
        // gone (so a surface that comes back keeps its number), and counting those in the denominator
        // would let coverage decay with every prune until the gate shut for good on a healthy room.
        var liveRef = (this._ref || []).filter(function (r) { return (self1._absent[r.id] || 0) < WM.ABSENT_N; }).length;
        if (liveRef) covFrac = Math.min(1, res.length / liveRef);
        if (res.length) {
          var rs = 0;
          res.forEach(function (r) { rs += (r.res || 0); });
          resid = rs / res.length;
        }
        var seeded = !!(docSurfaces && docSurfaces.length);
        var may = WM.mayMutateIdentity(
          { settled: !!this._settled, forced: !!this._selForced, seeded: seeded, covFrac: covFrac, resid: resid },
          { minCov: +window.CONJURE_FIT_MIN_COV || 0.6, maxResid: +window.CONJURE_FIT_MAX_RESID || 0.08 });
        this._mayMint = may.mint; this._mayPrune = may.prune;
        var heldKey = (may.why || "") + (may.mint ? "+m" : "-m") + (may.prune ? "+p" : "-p");
        if (heldKey !== this._heldKey) {
          this._heldKey = heldKey;
          geoLog("space.hold", { why: may.why, mint: may.mint, prune: may.prune,
                                 settled: !!this._settled, forced: !!this._selForced, seeded: seeded,
                                 cov: covFrac == null ? null : +covFrac.toFixed(3),
                                 ref: liveRef, matched: res.length,
                                 resid: resid == null ? null : +resid.toFixed(4) });
        }
        else if (!sg.settled && mc != null) this._geoLogSettle(null, mc);   // the curve, while it is moving

        // Surface debug overlay (--debug-surface-overlay): draw the device's polygons and the rectangles we
        // derive from them, both in F_track. Hooked HERE, before the trust and load gates, deliberately —
        // both of those hold the render and return, and a held room is exactly when you most want to see
        // what the device is actually reporting. The cost is that these planes are ANONYMOUS at this point:
        // identity is assigned in Pass B, so the overlay has `semanticLabel` but no friendly id.
        if (window.SurfaceOverlay) window.SurfaceOverlay.setDevice(THREE, cur);

        // Fragmentation probe (--debug-registration): how many detected planes carry each semantic THIS
        // capture, and how many spatial CLUSTERS they form (planes within 0.25 m are one physical thing).
        // "wall art=9/3cl" ⇒ 9 planes but only 3 real pictures = the Quest emits ~3 planes per picture
        // simultaneously (confirms the triplication is device-side fragmentation, not our id logic). A bare
        // "wall art=3" (planes == clusters) would refute it.
        if (window.CONJURE_DEBUG_REGISTRATION) {
          var bySem = {};
          cur.forEach(function (c) { (bySem[c.sem] = bySem[c.sem] || []).push(c.pos); });
          var parts = Object.keys(bySem).sort().map(function (sem) {
            var pts = bySem[sem], reps = [];
            pts.forEach(function (p) {
              if (!reps.some(function (r) { return r.distanceTo(p) < 0.25; })) reps.push(p);
            });
            return sem + "=" + pts.length + (pts.length !== reps.length ? "/" + reps.length + "cl" : "");
          });
          debugLog("planes", parts.join("  "), true);

          // Normal-direction probe (--debug-registration): does each surface's normal point OUTWARD from
          // the room (away from the head, which is inside) or inward? Per semantic: "out"=away from head,
          // "in"=toward head. If walls are consistently N-out/0-in, the wall normal reliably marks the
          // interior side (so we could hang pictures via -normal, no viewpoint). "wall art" should read the
          // OPPOSITE (in) — confirming shell-vs-object normals differ. Any semantic that's MIXED (both
          // out and in across walls) means the sign isn't trustworthy → keep the viewpoint disambiguation.
          var vpose = frame.getViewerPose(refSpace);
          if (vpose) {
            var hp = vpose.transform.position, dir = {};
            cur.forEach(function (c) {
              var d = c.nrm.x * (hp.x - c.pos.x) + c.nrm.y * (hp.y - c.pos.y) + c.nrm.z * (hp.z - c.pos.z);
              var s = dir[c.sem] || (dir[c.sem] = { out: 0, in: 0 });
              if (d < 0) s.out++; else s.in++;            // d<0 ⇒ normal points AWAY from the head (outward)
            });
            debugLog("normals", Object.keys(dir).sort().map(function (sem) {
              return sem + "=" + dir[sem].out + "out/" + dir[sem].in + "in"; }).join("  "), true);
          }

          // AABB-FIT probe: does the rectangle we derive above actually describe the polygon the device
          // reported? Pass A keeps only the polygon's two spans and throws the polygon away, so the whole
          // system downstream — the local render, the posted seed, registration, every anchor — is built on
          // that rectangle, and a lossy reduction is invisible precisely because it is applied
          // consistently. Two numbers, two different faults (SpaceSnap.polyFit holds the reasoning):
          //   off  — distance from the AABB's own centre to the plane's pose origin. The rect takes the
          //          AABB's DIMENSIONS but is centred on the origin, so a non-zero off displaces every
          //          rendered surface by exactly that much. Expected ~0; never checked until now.
          //   fill — polygon area / box area. 1.0 = a true rectangle; below 1 = an L-shaped or angled wall
          //          drawn as its bounding box, i.e. surface rendered and posted where there is none.
          // ONE line per capture, not one per plane: debugLog does a fetch per line, which is the mistake
          // the jitter campaign already paid for once (§9/§10).
          var offMax = 0, offSem = "", offSum = 0, offN = 0, offBig = 0, fillMin = 1, fillSem = "", verts = {};
          cur.forEach(function (c) {
            var f = window.SpaceSnap.polyFit(c.poly);
            if (!f) return;
            offN++; offSum += f.off;
            if (f.off > offMax) { offMax = f.off; offSem = c.sem; }
            if (f.off > 0.001) offBig++;
            if (f.fill < fillMin) { fillMin = f.fill; fillSem = c.sem; }
            verts[f.n] = (verts[f.n] || 0) + 1;
          });
          if (offN) {
            debugLog("aabb", "n=" + offN
              + " off_max=" + offMax.toFixed(3) + "m(" + offSem + ")"
              + " off_mu=" + (offSum / offN).toFixed(3) + "m"
              + " off>1mm=" + offBig + "/" + offN
              + " fill_min=" + fillMin.toFixed(2) + (fillMin < 0.999 ? "(" + fillSem + ")" : "")
              + " verts=" + Object.keys(verts).sort(function (a, b) { return +a - +b; })
                  .map(function (k) { return k + "x" + verts[k]; }).join(","), true);
          }
        }

        if (JIT) this._jMark("dbg");                        // --debug-registration-only probes (NOT in prod)

        // Am I the room AUTHORITY? The active world's owner authors the geometry; everyone else is a
        // register-only GUEST (specs/spaces-geometry.md §4.2). Unknown-owner means "not yet", NOT "me" —
        // see WM.isCaptureAuthority for why that distinction is load-bearing.
        var me = currentUser(), amOwner = WM.isCaptureAuthority(me, worldOwner);

        // Seed the reference constellation from the persisted/broadcast surfaces. The AUTHORITY seeds ONCE,
        // then owns and slowly evolves it (Pass B). A GUEST re-seeds EVERY capture straight from the
        // authoritative broadcast, so its reference always EQUALS the owner's current geometry and it never
        // contributes its own — this frozen, authority-owned target is what stops the shared frame drifting.
        if (docSurfaces && docSurfaces.length >= 3 && (!this._ref.length || !amOwner)) {
          var hadRef = this._ref.length;
          if (!amOwner) self._ref = [];                                  // guest: replace wholesale from authority
          var mx = 0;
          docSurfaces.forEach(function (e) {
            var rr = window.SpaceSnap.surfaceToRef(THREE, e);              // one source of truth (YXZ-correct normal)
            var m = e.meta || {};                                        // carry the inset's corner-relative
            if (m.host_wall) rr.hostWall = m.host_wall;                  // anchor onto its _ref entry, so inset
            if (m.along) rr.anchor = { along: m.along, vertical: m.vertical };   // IDENTITY resolves against _ref
            self._ref.push(rr);                                          // (immediate) — never the lagging seed
            var mm = /_(\d+)$/.exec(e.id); if (mm) mx = Math.max(mx, +mm[1] + 1);   // keep new ids unique
          });
          self._refSeq = Math.max(self._refSeq, mx);
          // Seed the POST model from the persisted seed too (owner, once), so on re-entry the client's first
          // posts don't look like "everything was removed" and prune the whole stored seed. Starts _known =
          // the seed; matching re-captures then cause no structural change → no post → seed preserved.
          if (amOwner && !hadRef) {
            docSurfaces.forEach(function (e) {
              var t = e.transform || {}, sf = (e.components || {}).surface || {}, sem = (e.meta || {}).semantic;
              self._known[e.id] = { id: e.id, semantic: sem, position: t.position, rotation: t.rotation,
                                    extent: sf.extent, holes: sf.holes };
              self._posted[e.id] = { position: t.position, rotation: t.rotation, extent: sf.extent,
                                     holes: (sf.holes || []).length, semantic: sem };
            });
          }
          if (!hadRef) {
            console.log("[conjure] seeded space frame from " + self._ref.length + " surfaces"
              + (amOwner ? "" : " (guest, register-only)"));
            // The session's opening line: what the space looked like when we walked in. Every later churn
            // and level line is read against this, and comparing two days' entry lines is the cheapest way
            // to see that a surface never came back or that the seed lost one overnight.
            var bySemSeed = {};
            docSurfaces.forEach(function (e) {
              var sm = (e.meta || {}).semantic || "?"; bySemSeed[sm] = (bySemSeed[sm] || 0) + 1; });
            geoLog("space.enter", { role: amOwner ? "owner" : "guest", ref: self._ref.length,
                                    seed: docSurfaces.length, sem: bySemSeed, planes: cur.length,
                                    build: window.CONJURE_BUILD });   // which code actually ran (§10.1)
          }
        }

        // Trust gate — reject captures taken mid-relocalization (boundary re-entry, recenter) so a
        // tilted / wrong-frame snapshot is never displayed, posted, OR allowed to pollute the reference
        // (a bad capture drifting _ref is what made the tilt persist until a second trip). A settled
        // floor/ceiling reads |normal.y|≈1; while it's tilted, gravity hasn't reconverged → hold the last
        // good frame and retry quickly (don't wait the full throttle) until tracking stabilizes.
        var levelA = 0, levelY = 1;
        cur.forEach(function (c) {
          if (c.orient !== "horizontal") return;
          var a = c.ext[0] * c.ext[1];
          if (a > levelA) { levelA = a; levelY = Math.abs(c.nrm.y); }
        });
        if (levelA > 0 && levelY < 0.98) {
          this._regStat = "settling ny=" + levelY.toFixed(2);
          this._markLost(time);
          this.lastPost = time - RETRY_MS; return;
        }

        // LOAD GATE — a sibling of the trust gate above, for a room that is still MATERIALIZING.
        //
        // `detectedPlanes` is the persisted Room Setup delivered wholesale, not something that fills in as
        // you look around — so a settled session sees essentially all of it, and a capture holding a small
        // fraction means the Quest has not finished restoring the room yet. Measured on device: entering AR
        // gave 4 and 16 planes against a 58-surface seed on two sessions, and 58 on a third.
        //
        // Acting on those partial captures is what re-mints walls. `register` accepts a lock at 30% coverage
        // (§4), so a third of the room is enough to solve a frame — and a frame solved from a third of the
        // geometry was systematically ~17 cm out in x/z, past `matchWall`'s perpendicular tolerance. The
        // wall was rejected, a new id minted, and the original pruned four seconds later, taking a
        // director's colour with it. The two sessions that churned started at 4 and 16 planes; the one that
        // started at 58 churned nothing.
        //
        // So: hold, exactly as the trust gate does, until enough of the room is present to identify it. The
        // cost is a couple of seconds of passthrough on entry — honest, since the room genuinely is not
        // known yet — and holding is already what this code does when it cannot lock.
        //
        // PATIENCE is the escape hatch, and it is not optional: a room that has genuinely SHRUNK (surfaces
        // removed from Room Setup) would otherwise never clear the gate and never be able to post the
        // removal, which is the wall-less-seed deadlock in a new costume (backlogs/spaces-geometry.md).
        var expect = docSurfaces ? docSurfaces.length : 0;
        var gate = WM.loadGate(cur.length, expect, this._loading,
                               { frac: LOAD_FRAC, patience: LOAD_PATIENCE, minSeed: ROOM_MIN.surfaces });
        if (gate === "hold") {
          if (!this._loading) {
            geoLog("space.loading", { planes: cur.length, expect: expect });
            debugLog("level", "room still loading — " + cur.length + "/" + expect
              + " planes; holding identity until it fills in", true);
          }
          this._loading++;
          this._regStat = "loading " + cur.length + "/" + expect;
          this._markLost(time);
          this.lastPost = time - RETRY_MS; return;
        }
        if (this._loading) {
          geoLog("space.loaded", { planes: cur.length, expect: expect, held: this._loading,
                                   forced: gate === "forced" || undefined });
          debugLog("level", "room loaded — " + cur.length + "/" + expect + " planes after "
            + this._loading + " held captures", true);
          this._loading = 0;
        }

        // Space selection, stage 2 (specs/spaces.md §6): while candidates are pending, vote THIS capture
        // against each one. A confident registration ⇒ we're in that space → join it (/space/select
        // matched). Once the capture is rich enough that a real match WOULD have locked (≥6 walls, a few
        // tries) but none did, we're somewhere new → commit "no match" so the server stamps/mints a space
        // here. The geometric vote decides — not a surface count — so a sparse early capture just stays
        // undecided and we fall through to normal behavior (register correctly DECLINES a non-matching
        // booted room, so nothing drifts) until the capture fills in. Runs even when the active world is
        // VOID (the default Holodeck / an outdoor world): that's exactly when we must vote the live capture
        // against candidates to find/mint the physical room — otherwise selection can never resolve (the
        // old !isVoidWorld gate is what left an outdoor re-entry stuck on "finding").
        if (pendingSelect) {
          var pick = window.SpaceSnap.selectSpace(THREE, cur, pendingSelect.candidates, window.CONJURE_REG);
          if (pick) { commitSelect({ matched: true, owner: pick.owner, name: pick.name }); return; }
          pendingSelect.tries++;
          // No candidate fits — but one may fit at another floor height (SpaceSnap.heightShift). That is a
          // known room with a moved floor, not somewhere new: committing "no match" would mint a duplicate
          // of it (space-2, 2026-11-17). Hold instead, and say why in the hint.
          var hmis = window.SpaceSnap.heightMismatch(THREE, cur, pendingSelect.candidates, window.CONJURE_REG);
          if (hmis && !pendingSelect.height) {
            geoLog("space.height", { owner: hmis.owner, name: hmis.name, dy: +hmis.dy.toFixed(3), stat: hmis.stat });
            debugLog("sel", "capture matches " + hmis.owner + "/" + hmis.name + " only at a floor " + hmis.dy.toFixed(2)
              + " m off — NOT minting a new space; re-align in Settings > Physical space", true);
          }
          pendingSelect.height = hmis;
          var nWalls = cur.filter(function (c) { return c.orient === "vertical"; }).length;
          if (!hmis && nWalls >= ROOM_MIN.walls && pendingSelect.tries >= 3) { commitSelect({ matched: false }); return; }
          // else undecided — fall through and keep rendering the booted world until the capture fills in
        }

        // SELECTION GATE — do not register against a space we may not be standing in.
        //
        // Entering AR before the location fix lands leaves us holding the space from the LAST session, and
        // registering the live room against it is comparing this building with another one. Measured
        // 2026-09-22: a three-room home scored 9 of 57 surfaces against a space 700 km away, which reads as
        // a lost lock and raised the "step out of your play area and back in" hint — advice that cannot
        // help, since tracking was never the problem. Following it restarts the session, so a six-second
        // wait for the fix became three attempts. The vote above still runs (it is what resolves this), and
        // the world is blanked to passthrough here anyway, so holding hides nothing that was showing.
        var selGate = WM.selectGate(awaitingSpace, this._selecting || 0);
        if (selGate === "hold") {
          if (!this._selecting) geoLog("space.selecting", { planes: cur.length });
          this._selecting = (this._selecting || 0) + 1;
          var hsel = pendingSelect && pendingSelect.height;
          this._regStat = hsel ? hsel.stat : "selecting";
          // Not lost, looking — unless what we found is a known room at the wrong floor height: that will
          // not resolve by waiting, so raise the hint that says so.
          if (hsel) this._markLost(time);
          this.lastPost = time - RETRY_MS; return;
        }
        if (selGate === "forced") {
          // A forced pass is selection giving up, not selection succeeding. Remembered so the irreversible
          // work can treat it as "unknown" (WM.mayMutateIdentity: no prunes, mints only into an empty
          // seed) — on 2026-10-08 s_x1ggz0 forced and then minted eleven surfaces, and nothing had ever
          // read this flag. STICKY: `_selecting` is deliberately NOT reset, so every capture from here
          // passes as forced until the vote lands. The first version reset it, which re-armed the hold —
          // eight held captures, one forced pass, eight more — a one-in-nine duty cycle with identity
          // refused on the one, which is the deadlock the escape hatch was built to prevent.
          if (!this._selForced) {
            this._selForced = true;
            geoLog("space.selected", { held: this._selecting, forced: true });
            debugLog("sel", "selection FORCED after " + this._selecting + " held capture(s) — never resolved; "
              + "no prunes, mints only into an empty seed, until it does", true);
          }
        } else if (this._selecting) {                       // "go" after a hold or a forced run: resolved
          geoLog("space.selected", { held: this._selecting, afterForced: this._selForced || undefined });
          debugLog("sel", "selection resolved after " + this._selecting + " held capture(s)"
            + (this._selForced ? " (after a FORCED run)" : ""), true);
          this._selecting = 0; this._selForced = false;
        }

        // VOID/outdoor world: not tied to a captured space, so there's no reference to register against.
        // Derive a deterministic frame from the live walls (canonicalFrame) — the same physical room
        // canonicalizes to the same frame every visit, so the skybox holds a consistent-but-arbitrary
        // orientation. Never capture/mint/post (a void world owns no geometry). Everyone (owner or guest)
        // canonicalizes identically. Hold if there aren't enough walls yet.
        if (isVoidWorld) {
          this._localPlanes = null;   // void world: no shared seed walls → avatars fall back to the F_ref pose
          if (window.SurfaceOverlay) window.SurfaceOverlay.clearSeed();   // no seed here to compare against

          // ESTABLISH ONCE, THEN HOLD — do not re-derive the frame every capture.
          //
          // The frame is a function of the walls, and the walls do not move within a session
          // (`detectedPlanes` is the persisted Room Setup), so re-deriving it every 2 s buys nothing and
          // costs everything: each derivation is a fresh chance to pick a different largest wall or a
          // different centroid, and a void world has no passthrough walls to contradict it. Measured on
          // the golden room, a capture holding 3–12 of 30 verticals flips theta by 180° and moves content
          // 4.5–5.1 m. Held, the frame simply cannot drift.
          //
          // A recenter (Meta button) is the one thing that MUST invalidate it: the reset re-origins
          // refSpace, so a held Tmat is stale by the recenter delta and content would sit wrong
          // permanently. `_onReset` clears `_voidFrame`, and the gate then decides when the fresh capture
          // is good enough to establish from — which is the whole fix, because `_onReset` also forces a
          // capture on the very NEXT frame, i.e. at the worst possible moment for plane completeness.
          var vWalls = 0;
          cur.forEach(function (c) { if (c.orient === "vertical") vWalls++; });
          if (!this._voidFrame) {
            var vg = WM.voidFrameGate(vWalls, this._voidGate, VOID_GATE);
            this._voidGate = WM.voidGateAdvance(this._voidGate, vWalls, vg);
            if (vg === "hold") {
              this._regStat = "void-loading " + vWalls + "/" + (this._voidGate.max || "?");
              if (window.CONJURE_DEBUG_REGISTRATION) this._diag(amOwner, cur.length, null);
              // Deliberately NOT _markLost when we still have a frame to hold. The relocalizing fallback
              // reveals passthrough, whose remedy ("step out of the play area") applies to a wrong SPACE;
              // in a void world it would show you your real space instead of the void for the 1.2 s grace
              // while we simply wait for planes. With no frame at all there IS nothing to show, so the
              // original behaviour stands.
              if (!this._haveT) this._markLost(time);
              this.lastPost = time - RETRY_MS; return;
            }
            var cf = window.SpaceSnap.canonicalFrame(THREE, cur, { origin: window.CONJURE_VOID_ORIGIN });
            if (!cf.Tmat) {                                   // fewer than 2 walls → no frame to derive
              this._regStat = cf.stat;
              if (window.CONJURE_DEBUG_REGISTRATION) this._diag(amOwner, cur.length, null);
              this._markLost(time); this.lastPost = time - RETRY_MS; return;
            }
            this._voidFrame = cf;
            geoLog("void.establish", { walls: vWalls, held: this._voidGate.held, stat: cf.stat,
                                       forced: vg === "forced" || undefined });
            debugLog("void", "canonical frame established from " + vWalls + " walls — " + cf.stat
              + (vg === "forced" ? " (FORCED — room may have shrunk)" : ""), true);
          }
          this._regStat = this._voidFrame.stat;
          this._regRes = null;   // canonicalFrame doesn't register against a reference → no residuals
          if (window.CONJURE_DEBUG_REGISTRATION) this._diag(amOwner, cur.length, this._voidFrame.Tmat);
          this._markLocked(time);
          this._Tmat = this._voidFrame.Tmat; this._haveT = true; this._anchorInv = this._voidFrame.Tmat;
          this.lastPost = time;
          return;
        }

        // Recover the frame transform; the AUTHORITY may bootstrap the reference on its first capture, but
        // otherwise (and ALWAYS for a guest) require a confident registration — a low-confidence result
        // means we're not locked, so hold + retry fast. A guest can never establish a fresh frame.
        // SOLVE off the render thread (fix/pops-and-jitters): register() was the last per-capture frame sink.
        // `finish` is the render continuation — run on the worker's reply (_onSolve) or synchronously if there
        // is no worker. Arrow ⇒ `this` stays the component, so the tail below is unchanged; it captures cur,
        // time, amOwner, RETRY_MS, THREE, UP, JIT, self from this tick's scope.
        var canEstablish = amOwner && this._ref.length === 0;
        var finish = (reg) => {
        if (JIT) { this._jCapT0 = performance.now(); this._jMarks = [{ l: "applyStart", t: this._jCapT0 }]; }  // on-main render cost (solve is off-thread)
        if (window.CONJURE_DEBUG_REGISTRATION) this._diag(amOwner, cur.length, reg);   // opt-in: one line + HUD/capture
        if (!reg && !canEstablish) { this._markLost(time); this.lastPost = time - RETRY_MS; return; }   // not locked → hold
        this._markLocked(time);                       // N consecutive good captures → restore the world
        var registered = !!reg, Tmat;
        if (reg) { Tmat = this._Tmat = reg; this._haveT = true; }
        else { Tmat = this._anchorInv || new THREE.Matrix4(); this._Tmat = Tmat; this._haveT = true; }  // establish fresh
        this._anchorInv = Tmat;
        // Surface debug overlay: the SEED layer, carried into F_track by Tmat⁻¹ on its container — the one
        // and only transform in the comparison (see surface-overlay.js, frame rule 2). `registered` says
        // whether this capture actually locked; a HELD frame still draws, flagged stale, because after a
        // boundary flip the seed sits ~167° off and that is real information rather than a fault. The HUD
        // carries the registration status and residual summary for the same reason: §1's non-rigidity means
        // a gap read without them is uninterpretable.
        if (window.SurfaceOverlay && window.SurfaceOverlay.armed()) {
          window.SurfaceOverlay.setSeed(THREE, docSurfaces, Tmat, registered);
          var oRes = this._regRes || [], oSum = 0, oMax = 0;
          oRes.forEach(function (w) { oSum += w.res; if (w.res > oMax) oMax = w.res; });
          window.SurfaceOverlay.hud((this._regStat || "?") + (registered ? " LOCK" : " hold")
            + (oRes.length ? "  res mu=" + Math.round(oSum / oRes.length * 100)
                             + "cm max=" + Math.round(oMax * 100) + "cm" : ""));
        }
        if (JIT) this._jMark("applyReg");                   // on-main apply begins (register itself is off-thread)
        // Pass B — assign each plane a STABLE id (assignRefs / matchInset), and build TWO views of it: `localSurfaces`
        // (its raw F_track pose — what we RENDER, matching THIS headset's passthrough) and `surfaces` (the
        // reference-frame pose the OWNER posts to persist the shared model/seed). Both carry the same id.
        // Runs for owner AND guest now (unified): everyone renders their own capture; only the owner authors.
        // See docs/specs/spaces-geometry.md §9.1.
        var surfaces = [], localSurfaces = [], floor = null, claimed = new Set();
        var RS = window.SpaceSnap;
        // TEST (--drop-surface): a comma-separated list of semantics/ids to pretend we didn't capture.
        var dropList = (window.CONJURE_DROP_SURFACE || "").split(",").map(function (s) { return s.trim(); }).filter(Boolean);
        // A cur plane's pose in the shared reference frame (F_ref): T · plane.
        function refPose(c) {
          var planeMat = new THREE.Matrix4().compose(c.pos, c.quat, new THREE.Vector3(1, 1, 1));
          var lp = new THREE.Vector3(), lq = new THREE.Quaternion(), ls = new THREE.Vector3();
          Tmat.clone().multiply(planeMat).decompose(lp, lq, ls);
          return { lp: lp, lq: lq };
        }
        // Push both views of a resolved surface: `surfaces` (F_ref pose the OWNER posts to persist the seed)
        // and `localSurfaces` (its RAW F_track pose — what THIS headset renders), same id. hostWall (insets)
        // rides onto both so snapInsets snaps to the SAME wall identity resolved below.
        function pushSurface(c, sid, lp, lq, hostId) {
          surfaces.push({ id: sid, semantic: c.sem, position: [lp.x, lp.y, lp.z],
            rotation: self._euler(lq), extent: [c.ext[0], c.ext[1]], _lp: lp.clone(), _lq: lq.clone(),
            // Scratch, stripped with _lp/_lq before the POST: segmentRooms gives each room its own
            // footprint, and the polygon is the one thing Pass A keeps that `extent` throws away.
            _poly: c.poly,
            hostWall: hostId || undefined,
            debug: { pos: c.raw.pos, quat: c.raw.quat, orient: c.orient, label: c.sem,
                     polyY: c.polyY, n: c.poly.length, registered: registered, regStat: self._regStat } });
          var dropped = dropList.some(function (d) { return c.sem === d || sid.indexOf(d) >= 0; });
          if (!dropped) {
            localSurfaces.push({ id: sid, semantic: c.sem, position: [c.pos.x, c.pos.y, c.pos.z],
              rotation: self._euler(c.quat), extent: [c.ext[0], c.ext[1]],
              _lp: c.pos.clone(), _lq: c.quat.clone(), hostWall: hostId || undefined, debug: {} });
          }
          if (c.sem === "floor" && (!floor || c.ext[0] * c.ext[1] > floor._area)) {
            floor = { floorPolygon: c.poly.map(function (pt) { return [pt.x, pt.z]; }), height: 2.6, _area: c.ext[0] * c.ext[1] };
          }
        }
        // Every detected plane in the REFERENCE frame, constellation-form — the same shape matchWall reads.
        // Collected as Pass B goes so the churn log can ask "was a plane actually there?" without re-posing
        // anything: these are the very objects the matcher was given.
        var curRef = [];
        // Inherit an existing _ref entry's id (and track its slow drift), or mint + remember a new one.
        function resolveRef(c, lp, cyaw, best, probe, insetWhy) {
          if (best) { claimed.add(best); best.pos.lerp(lp, 0.3); best.ext = c.ext.slice(); best.nyaw = cyaw; return best.id; }
          // A mint means this plane matched NOTHING in the reference. Explain it against _ref BEFORE the new
          // entry goes in (it would otherwise be its own nearest candidate at distance 0), naming the best
          // rejected reference and the gate that rejected it — the difference between "a new surface
          // appeared" and "wall_7 was right there and missed by 4 cm of perpendicular offset".
          // An inset arrives with its explanation already made: only Pass B2 holds the host wall and the
          // reconstructed slots matchInset compared against, and explainNoMatch would answer in matchWall's
          // terms — the mismatch that made 69% of churn unreadable (investigations/surface-churn.md).
          var sid = "real_" + c.sem.replace(/\s+/g, "_") + "_" + (self._refSeq++);
          if (window.CONJURE_GEOMETRY_LOG && window.SpaceSnap && (probe || insetWhy)) {
            var w = insetWhy || window.SpaceSnap.explainNoMatch(THREE, probe, self._ref, window.CONJURE_WALL);
            // `held`: the id was issued but will NOT reach the space record (withheld, then discarded at
            // the settle transition) — so a surface that never appears in the seed can be traced to the
            // capture that minted it and the gate reason current at the time (`space.hold`).
            self._churn("mint", { id: sid, sem: c.sem, why: w.why, gate: w.gate, val: w.val, tol: w.tol,
                                  near: w.id, dist: w.dist, held: !self._mayMint || undefined,
                                  rw: insetWhy && c.ext ? +c.ext[0].toFixed(3) : undefined });
          }
          var r = { id: sid, sem: c.sem, ext: c.ext.slice(), pos: lp.clone(), nyaw: cyaw, orient: c.orient };
          self._ref.push(r); claimed.add(r);
          // A mint made while the model is still moving is a claim we are not entitled to make: the same
          // 13 cm that stops a wall matching invents a new one beside it (2026-09-29 minted _160 and _161
          // in the same capture that lost _157). It still gets an id so THIS session can render and track
          // it, but it is withheld from the POST until the model is still — so it never reaches the space
          // record, and a wall that is genuinely new simply arrives a few seconds later.
          if (!self._mayMint) self._mintedUnsettled[sid] = 1;
          return sid;
        }
        // Pass B1 — WALLS + floor/ceiling first (insets need resolved wall ids). Walls get identity by
        // PLANE (matchCost, §5.3/§10) — invariant to the centroid sliding along a differently-captured wall;
        // horizontals by centroid + semantic inside a radius (right for a floor/ceiling). Both through the
        // one cost function, so the assignment below reads the same gates.
        // Pose every non-inset candidate FIRST, then assign them all at once. Assigning as we walk means
        // the answer depends on the order `detectedPlanes` handed them over, and that order dependence is
        // itself the swap mechanism — see SpaceSnap.assignRefs. It is also what prunes a wall sitting 7 cm
        // from a perfectly good partner, for losing a race it never knew it was in.
        var b1 = [];
        cur.forEach(function (c) {
          if (INSET_SEMS[c.sem]) return;
          var rp = refPose(c), cyaw = self._yawOf(UP.clone().applyQuaternion(rp.lq));
          var probe = { pos: rp.lp, nyaw: cyaw, sem: c.sem, orient: c.orient, ext: c.ext };
          curRef.push(probe);
          b1.push({ c: c, rp: rp, cyaw: cyaw, probe: probe });
        });
        // Piecewise-rigid identity (plans/rooms.md step 4), OFF unless `room_refine` is set. One rigid
        // transform cannot reconcile a map the Quest draws non-rigidly, and the unit that moves is the
        // room — so each room may be matched with a small delta of its own, taken from the residuals the
        // global solve already produced. Only IDENTITY: the refined constellation is a throwaway copy,
        // never persisted, never rendered, and never fed to levelDeviation, whose baseline is valid only
        // because it compares raw seed against raw live (§10.2).
        var refs = self._ref, refined = null;
        if (window.CONJURE_ROOM_REFINE === 1 && self._roomOf && self._regRes && self._ref.length) {
          try {
            var rrows = RS.roomResiduals(AFRAME.THREE, self._regRes, self._ref, self._roomOf);
            refined = RS.refineRefs(self._ref, self._roomOf, rrows,
                                    { minSpreadM: +window.CONJURE_ROOM_REFINE_SPREAD || 0.02 });
            refs = refined.refs;
          } catch (err) { self._roomFail("refine", err); refs = self._ref; refined = null; }
        }
        var asg = RS.assignRefs(b1.map(function (x) { return x.probe; }), refs, window.CONJURE_WALL);
        // Back to the real references before anything mutates one. A refined ref is a copy, and a copy
        // that reached `_ref` would move the seed by exactly the amount we refused to persist.
        if (refined && Object.keys(refined.rooms).length) {
          asg.assigned = asg.assigned.map(function (a) { return (a && a._orig) || a; });
          geoLog("room.refine", {
            rooms: Object.keys(refined.rooms).length,
            spread: +refined.spread.toFixed(4),
            common: [+refined.common.dx.toFixed(4), +refined.common.dz.toFixed(4),
                     +refined.common.dy.toFixed(4)],
          });
        }
        // A candidate that did not get its own cheapest reference. Under emission-order greedy this was
        // invisible — a wrong match emits nothing, since churn.* only fires on a mint, miss or prune — so
        // this is the first time the assignment can be audited at all. Logged, not refused: best-first
        // never trades a good pair for two poor ones, so a contested pair means two candidates genuinely
        // wanted one reference and the cheaper of them took it.
        if (asg.contested.length) {
          asg.contested.forEach(function (x) {
            var cc = b1[x.i];
            self._churn("assign_contested", { sem: cc && cc.c.sem, got: x.got, wanted: x.wanted });
          });
        }
        b1.forEach(function (x, i) {
          var best = asg.assigned[i];                                  // resolveRef claims it, or mints
          pushSurface(x.c, resolveRef(x.c, x.rp.lp, x.cyaw, best, x.probe), x.rp.lp, x.rp.lq, null);
        });
        // Pass B2 — INSETS. IDENTITY re-inherits against the PERSISTENT reference constellation `_ref` (the
        // SAME immediate source walls use), matched CORNER-RELATIVELY (§5.3). Each _ref inset carries its
        // along-wall distances to its host wall's corners (the owner stamps them when it authors; a guest
        // copies them in when it seeds _ref from the space), so we reconstruct its expected along-position
        // against THIS capture's walls and match the captured inset by nearest along. Corner-relative because
        // corners are SHARED structural features — independent of each device's scan centroid (goal 1: a
        // guest) and of a single wall drifting within a session (goal 2: the inset + its corners move with the
        // wall). Crucially against `_ref`, NOT the server seed: the owner accretes _ref immediately while the
        // seed round-trips with a lag (empty right after establish), so keying identity off the seed made
        // every inset mint each capture → _ref grew +N/capture → churn → relocalize. First capture after
        // establish mints once (no anchor yet), then stable.
        var refWalls = surfaces.filter(function (s) { return s.semantic === "wall"; });
        var refCorners = RS.wallCorners(THREE, surfaces);
        var refFloorY = null, refCeilY = null;
        surfaces.forEach(function (s) { if (s.semantic === "floor") refFloorY = s._lp.y; else if (s.semantic === "ceiling") refCeilY = s._lp.y; });
        // Reconstruct each anchored _ref inset's expected along-position on its host wall, THIS capture.
        var refReconByKey = {}, refInsetById = {};
        self._ref.forEach(function (r) {
          if (!INSET_SEMS[r.sem] || !r.hostWall || !r.anchor) return;
          refInsetById[r.id] = r;
          var hwRec = null; refWalls.forEach(function (w) { if (w.id === r.hostWall) hwRec = w; });
          if (!hwRec) return;
          var sol = RS.reconstructInset(THREE, hwRec, refCorners.get(r.hostWall), refFloorY, refCeilY, r.anchor);
          if (!sol) return;
          (refReconByKey[r.sem + "|" + r.hostWall] = refReconByKey[r.sem + "|" + r.hostWall] || []).push({ id: r.id, along: sol.along });
        });
        var claimedInset = new Set(), insetCands = [];
        cur.forEach(function (c) {
          if (!INSET_SEMS[c.sem]) return;
          var rp = refPose(c), cyaw = self._yawOf(UP.clone().applyQuaternion(rp.lq));
          var probe = { pos: rp.lp, nyaw: cyaw, sem: c.sem, orient: c.orient, ext: c.ext };
          curRef.push(probe);
          var hw = RS.hostWallFor(THREE, { _lp: rp.lp, _lq: rp.lq, extent: c.ext }, refWalls);
          var hostId = hw ? hw.id : null, sid = null, along = null;
          if (hw) {
            along = RS.insetAlong(THREE, hw, rp.lp.x, rp.lp.z);
            sid = RS.matchInset({ along: along }, refReconByKey[c.sem + "|" + hostId], claimedInset);
          }
          // What this capture actually offered the ref slots, recorded BEFORE the mint fallback so `chose`
          // means "took this existing slot", not "minted this id". It is the only place the comparison
          // exists, and explainInsetNoMatch cannot say why a ref went unmatched without it.
          insetCands.push({ sem: c.sem, host: hostId, along: along, ext: c.ext, chose: sid });
          if (sid) {                                                     // re-inherit + track drift
            claimedInset.add(sid);
            var rr = refInsetById[sid]; if (rr) { rr.pos.lerp(rp.lp, 0.3); rr.ext = c.ext.slice(); rr.nyaw = cyaw; }
          } else {
            sid = resolveRef(c, rp.lp, cyaw, null, probe,                // no structural match → mint (into _ref too)
                             RS.explainInsetMint({ sem: c.sem, host: hostId, along: along },
                                                 refReconByKey, claimedInset));
          }
          pushSurface(c, sid, rp.lp, rp.lq, hostId);
        });
        if (!surfaces.length) return;
        self._insetDiag = { recon: refReconByKey, cands: insetCands,
                            hostWalls: refWalls.map(function (w) { return w.id; }) };
        this._trackAbsence(surfaces, curRef);               // THE absence counter; change-gated: a settled room logs nothing
        if (JIT) this._jMark("passB");                      // assignRefs/matchInset: stable ids + F_ref/F_track views

        // LOCAL RENDER (every client): snap corners + insets in F_track, then draw each surface at its OWN
        // captured pose — matching THIS headset's passthrough, with no shared rigid frame and no server
        // round-trip. Squaring is intentionally skipped (default off — trust the raw local planes; docs §9).
        // world-root stays identity (_updateWorldFrame). The apply-gate inside applyEntity means an unchanged
        // surface isn't re-laid, so nothing "pops".
        window.SpaceSnap.joinCorners(THREE, localSurfaces);        // close wall corners (the recovery + snap basis)
        // Height census BEFORE sealing — sealWalls rewrites each wall's centre height and height to close
        // the slit against whatever floor/ceiling covers it, which is precisely the measurement we want.
        // After sealing every wall agrees with its floor by construction and the census says nothing.
        this._logLevel(localSurfaces);
        window.SpaceSnap.sealWalls(THREE, localSurfaces, window.CONJURE_WALL_SEAL_TOL);   // seal wall tops→ceiling, bottoms→floor (§9.1)
        this._localPlanes = localToPlanes(THREE, localSurfaces);   // stash for avatar anchors (§5.1) / presence
        // Reconstruct any seed surface this client didn't capture (§5.2) and fold it into the render set, so
        // recovered surfaces both draw and can host on-surface content just like captured ones.
        var recovered = this._recoverMissing(localSurfaces);
        var allSurfaces = recovered.length ? localSurfaces.concat(recovered) : localSurfaces;
        // Snap ALL insets (captured AND recovered) co-planar to their walls + carve openings — so a
        // recovered door/window/wall-art snaps to its wall instead of floating at the raw anchor pose (§5.2).
        window.SpaceSnap.snapInsets(THREE, allSurfaces, window.CONJURE_INSET_STANDOFF);
        if (JIT) this._jMark("prepL");                    // joinCorners + recoverMissing + snapInsets (local)
        this._renderLocal(allSurfaces);
        if (JIT) this._jMark("renderL");                  // apply-gate + setAttribute + geometry rebuild
        this._placeContent(allSurfaces);                  // director content → plane-relative anchors (docs §5)
        if (JIT && this._jCapT0) {                         // JITTER PROBE: cost of PassA→register→snap→render
          this._jMark("placeC");                           // per-content anchor solve + object3D writes
          var _jf = this._jFrames[this._jFrames.length - 1];
          if (_jf) _jf.cost = performance.now() - this._jCapT0;   // guest total (owner authoring adds more below)
        }

        if (!amOwner) { this.lastPost = time; return; }   // guest: rendered its own capture; never authors/posts

        // Join wall corners that fall a few cm short, then snap the insets (door/window/art) in front of
        // their wall toward the room interior. Both mutate `surfaces` in place (position, extent, holes).
        // The seed is built with the SAME treatment as the local render (joinCorners only, NO squaring) so
        // the shared model stays consistent with the raw geometry every headset draws (docs §9). Pure
        // geometry, unit-tested in client/space-snap.js.
        window.SpaceSnap.joinCorners(THREE, surfaces);
        window.SpaceSnap.sealWalls(THREE, surfaces, window.CONJURE_WALL_SEAL_TOL);   // same treatment as local render (§9.1)
        window.SpaceSnap.snapInsets(THREE, surfaces, window.CONJURE_INSET_STANDOFF);
        // Author each captured inset's CORNER-RELATIVE anchor (§5.3 L2): its along-wall distances to the host
        // wall's corner points + its floor/ceiling edge distances — SHARED structural features, so any client
        // (esp. a guest whose wall scan centres differently) reconstructs the same physical spot, never riding
        // the wall's scan-artifact centroid. Done here — walls settled by joinCorners, hostWall set by
        // snapInsets — and BEFORE _lp/_lq are dropped. Attached to the posted surface (→ persisted in the seed)
        // AND stamped onto the inset's `_ref` entry, so NEXT capture's identity match reconstructs against it
        // from _ref (immediate) rather than the lagging seed (docs/specs/spaces-geometry.md §6.1).
        var authorCorners = window.SpaceSnap.wallCorners(THREE, surfaces);
        var authorFloorY = null, authorCeilY = null, authorWallById = {}, refById = {};
        surfaces.forEach(function (s) {
          if (s.semantic === "floor") authorFloorY = s._lp.y;
          else if (s.semantic === "ceiling") authorCeilY = s._lp.y;
          else if (s.semantic === "wall") authorWallById[s.id] = s;
        });
        self._ref.forEach(function (r) { refById[r.id] = r; });
        surfaces.forEach(function (s) {
          if (!INSET_SEMS[s.semantic] || !s.hostWall) return;
          var hw = authorWallById[s.hostWall]; if (!hw) return;
          var anc = window.SpaceSnap.authorInsetAnchor(THREE, s, hw, authorCorners.get(s.hostWall), authorFloorY, authorCeilY);
          s.along = anc.along; s.vertical = anc.vertical;
          if (anc.fallback) s.structuralFallback = anc.fallback;
          var rr = refById[s.id];                                        // stamp onto _ref for next capture's match
          if (rr) { rr.hostWall = s.hostWall; rr.anchor = { along: anc.along, vertical: anc.vertical }; }
        });
        // Rooms (plans/rooms.md). HERE, not after the line below: `surfaces` is the POST payload, and the
        // next statement strips `_lp`/`_lq` off it before serialising. Segmenting after that hands
        // `segmentRooms` a set with no poses, so `placed` is empty and it opens no rooms — silently, since
        // a space with no floors is a legitimate answer. Three device runs and two passes over the code
        // read as "the algorithm found nothing" before the diagnostic said 66 surfaces, 66 without a pose.
        //
        // The order that matters is: joinCorners → sealWalls → snapInsets → inset anchors → SEGMENT → strip.
        // Segmentation needs hostWall (insets ride their recorded wall) and the sealed geometry, so it
        // cannot move earlier either; this is the one window where the array is both complete and posed.
        //
        // Groups, never per-surface labels: which PERSISTENT room a group is belongs to the server
        // (conjure/rooms.py), and a client cannot know it — its own ids are all it has.
        var seg = null;
        try {
          seg = window.SpaceSnap.segmentRooms(AFRAME.THREE, surfaces);
        } catch (err) {
          this._roomFail("segment", err);                                // never block the capture POST
        }
        surfaces.forEach(function (s) { delete s._lp; delete s._lq; delete s._poly; });
        if (JIT) this._jMark("authO");                    // owner: joinCorners + snapInsets + inset-anchor authoring
        this.lastPost = time;
        var boundary = null;
        if (floor) { delete floor._area; boundary = floor; }

        // Client-side POST gate (§7): keep our authoritative model of the room (_known) and POST it ONLY when
        // it changes structurally — a new surface, a confirmed removal (debounced here, so a one-capture miss
        // never prunes), a large move, or a boundary change. A settled room posts nothing. The server mirrors
        // the posted set and prunes anything absent from it (we own removal-confidence → no server debounce).
        // `reasons` is a LIST, not a first-hit string. A capture that prunes three surfaces and adds two used
        // to log one id (`reason = reason || …`), which is the wrong half of the information exactly when
        // the room is churning — the case the log exists for.
        var self2 = this, curById = {};
        surfaces.forEach(function (s) { curById[s.id] = s; self2._known[s.id] = s; });

        // Segmentation produced nothing from a non-empty capture. `segmentRooms` opens a room for EVERY
        // floor unconditionally, so zero rooms means it saw no surface it considered a floor — and the same
        // space's stored seed segments into three. Report what the LIVE array actually held, because that
        // is the only difference left and two rounds of reading the code did not find it (2026-09-23).
        if (surfaces.length && (!seg || !seg.rooms || !seg.rooms.length) && !this._roomEmptyLogged) {
          this._roomEmptyLogged = 1;
          var tally = {}, noLp = 0, noExt = 0;
          surfaces.forEach(function (x) {
            tally[x.semantic] = (tally[x.semantic] || 0) + 1;
            if (!x._lp || !x._lq) noLp++;
            if (!x.extent) noExt++;
          });
          geoLog("room.empty", { n: surfaces.length, sem: tally, noPose: noLp, noExtent: noExt,
                                 has: typeof (window.SpaceSnap && window.SpaceSnap.segmentRooms) });
        }
        this._logRoomResiduals(seg);
        var reasons = [];
        // Confirmed removals. The counter was advanced by _trackAbsence before the render, with the settle
        // / fit / forced gating and the doorway-twin excuse applied THERE — this loop only reads it, so the
        // id leaves the POST set on exactly the capture the element left the render, never a different one.
        Object.keys(self2._known).forEach(function (id) {
          if (curById[id]) return;
          if ((self2._absent[id] || 0) < WM.ABSENT_N) return;
          var gone = self2._known[id];
          delete self2._known[id];
          reasons.push("removed " + id);
          // The client half of losing a surface: this id will be absent from the POST, and the server prunes
          // on absence — taking the material with it (see server.py `seed.prune`). `anchored` says whether
          // content was pinned to it, since that is the one case the server refuses to prune.
          var pm = surfaceStyles[id] || {};
          self2._churn("prune", { id: id, sem: gone && gone.semantic, color: pm.color, tex: !!pm.src,
                                  anchored: !!document.querySelector('[data-on-surface="' + id + '"]') });
        });
        Object.keys(self2._known).forEach(function (id) {                 // new / large-move vs last POST
          var p = self2._posted[id];
          if (!p) reasons.push("new " + id);
          else if (self2._structMoved(p, self2._known[id])) reasons.push("moved " + id);
        });
        var bstr = boundary ? JSON.stringify(boundary) : null;
        if (bstr && bstr !== self2._postedBoundary) reasons.push("boundary");

        // A SEGMENTATION the server does not have is a structural change too. Without this the rooms of a
        // settled space are never sent at all: every other reason here is a change to the SURFACES, and a
        // space that is already fully captured — the normal case on a return visit — has none. Measured
        // 2026-09-23 on a three-room home: the one post of the session fired for a moved wall, before the
        // load and select gates had let a capture through to segmentation, so `rooms` was null and the
        // space ended the session with no rooms at all while the algorithm was working perfectly.
        //
        // Keyed on the floors, because a room IS its floor to the server (`rooms[].floor`), and compared
        // against the record it broadcasts back. Self-limiting: once the server records them the floors
        // match and this stops firing. The try counter below is the backstop for the case where it never
        // does — otherwise a segmentation the server rejects would post at the capture rate forever.
        var segSig = seg && seg.rooms && seg.rooms.length
          ? seg.rooms.map(function (r) { return r.floor; }).sort().join(",") : "";
        var ackSig = Object.keys(spaceRooms).map(function (rid) {
          return spaceRooms[rid] && spaceRooms[rid].floor;
        }).filter(Boolean).sort().join(",");
        if (segSig && segSig !== ackSig) {
          // Compared against what the SERVER acknowledges, not against what we last sent. Keying on our
          // own segmentation was wrong in the one direction that matters: if the server loses or changes
          // the record while our floors stay the same — a pre-rooms branch stripping it, a hand-edit, the
          // record simply never landing — the client would sit on an unchanged segmentation and never
          // re-send it. Found 2026-09-23 by a test that changed the record and watched nothing happen.
          if (self2._roomsAck !== ackSig) { self2._roomsAck = ackSig; self2._roomsTries = 0; }
          if ((self2._roomsTries || 0) < 5) {        // the server is not recording it; stop asking
            self2._roomsTries = (self2._roomsTries || 0) + 1;
            reasons.push("rooms");
          }
        }

        if (!reasons.length) return;                                      // settled → nothing to POST
        var reason = reasons.join(", ");

        // Withheld while the model moves, and DISCARDED when it stops (see the settle block in Pass A) —
        // never released. A mint made on a bad frame does not become true when the frame improves.
        var payload = Object.keys(self2._known)
          .filter(function (id) { return !self2._mintedUnsettled[id]; })
          .map(function (id) { return self2._known[id]; });
        self2._posted = {};
        payload.forEach(function (s) { self2._posted[s.id] = { position: s.position, rotation: s.rotation,
          extent: s.extent, holes: (s.holes || []).length, semantic: s.semantic }; });
        if (bstr) self2._postedBoundary = bstr;

        if (window.CONJURE_DEBUG_REGISTRATION) debugLog("post", payload.length + " surfaces (" + reason + ")", true);
        fetch("/space/capture", {
          method: "POST",
          headers: { "Content-Type": "application/json", "X-Conjure-User": currentUser() || "" },
          body: JSON.stringify({ client_id: this.clientId, surfaces: payload, boundary: boundary, replace: true,
                                 rooms: seg ? seg.rooms : null, links: seg ? seg.links : null }),
        }).catch(function (e) { console.warn("[conjure] room post failed", e); });
        if (JIT) {                                        // owner: POST gate (structural diff + fetch dispatch)
          this._jMark("postO");
          var _jf2 = this._jFrames[this._jFrames.length - 1];
          if (_jf2) _jf2.cost = performance.now() - this._jCapT0;   // upgrade cost to owner total (incl. authoring)
        }
        };   // end finish (render continuation)

        // Dispatch the solve. Worker: post the compact planes + reference, hold the throttle, and let
        // _onSolve → finish apply the capture when the reply lands (a few ms later — imperceptible at 0.5 Hz).
        // No worker: solve synchronously and finish inline (unchanged behaviour, old per-capture cost).
        if (this._worker) {
          var seq = ++this._solveSeq;
          this._pendingSolve = { seq: seq, finish: finish, cur: cur };
          this._worker.postMessage({ type: "register", seq: seq,
            cur: cur.map(serCur), ref: this._ref.map(serRef), opts: window.CONJURE_REG });
          this.lastPost = time;                           // hold; the reply drives the render continuation
          return;
        }
        finish(this._register(cur));                      // no worker → synchronous fallback
      },
    });
  }

  // A-Frame 1.4–1.6 has a bug where the "Enter AR" button doesn't render on the Quest browser
  // (aframevr/aframe#5533), so only "VR" shows. Add our own button that calls A-Frame's AR entry
  // directly — sceneEl.enterVR(true) (the `true` requests immersive-ar) — which still passes the
  // plane/mesh/depth optionalFeatures from the <a-scene webxr=...> config.
  function setupARButton() {
    if (!navigator.xr || !navigator.xr.isSessionSupported) return;
    navigator.xr.isSessionSupported("immersive-ar").then(function (supported) {
      arCapable = !!supported;          // a headset, even before it enters a session (maybeSpawnGuest)
      if (!supported) return;
      warmGeo();   // AR-capable device → start acquiring the location fix now (before Enter AR is clicked),
                   // so it's ready by the time they enter. Desktop (no immersive-ar) never geolocates.
      var scene = document.querySelector("a-scene");
      var btn = document.createElement("button");
      btn.textContent = "ENTER AR";
      btn.dataset.xrEnter = "ar";        // voice-link.js holds this tap while the mic permission is unasked
      btn.style.cssText =
        "position:fixed;bottom:20px;left:20px;z-index:99999;padding:12px 22px;" +
        "font:bold 14px sans-serif;color:#fff;background:#1a8cff;border:none;" +
        "border-radius:8px;cursor:pointer;opacity:0.9;";
      btn.addEventListener("click", function () {
        if (scene && scene.enterVR) scene.enterVR(true);   // useAR = true → immersive-ar
      });
      document.body.appendChild(btn);
      // Tidy up: hide our button while in a session, restore on exit.
      scene.addEventListener("enter-vr", function () { btn.style.display = "none"; });
      scene.addEventListener("exit-vr", function () { btn.style.display = ""; });
    }).catch(function () {});
  }

  // Tick the build badge so you can see the live client actually executed (and which ?v= it loaded
  // from). If the badge shows an old time or never gets the ✓, the page/JS is stale-cached.
  function markVersion() {
    var s = document.querySelector('script[src*="conjure-client.js"]');
    var m = s && /[?&]v=(\d+)/.exec(s.src);
    var el = document.getElementById("conjure-version");
    if (el) el.textContent = el.textContent.trim() + (m ? "  ✓ js v" + m[1] : "  ✓ js");
    // Also record the loaded client version in the server log, so staleness is VISIBLE there (the Quest
    // Browser keeps a loaded page's JS across an AR re-entry — re-entering VR does NOT re-fetch it). Compare
    // this v against the file mtime to know instantly whether a headset is running the current build.
    debugLog("version", "client js v" + (m ? m[1] : "?") + " loaded", true);
  }

  // Acquire the headset's coarse location EAGERLY — called on page load for AR-capable devices (see
  // setupARButton), so the fix is usually cached before the user enters AR. This only ACQUIRES the fix;
  // space selection still happens on enter-vr (AR-only — a desktop viewer isn't physically in a space).
  // Best-effort: needs HTTPS + permission. If AR is already waiting on the fix when it lands, proceed.
  function warmGeo() {
    if (geoStatus === "pending" || geoStatus === "ready") return;
    if (window.CONJURE_FORCE_GEO) {          // TEST (--force-geo): synthesize a fix so space selection can
      lastGeo = { lat: 0, lon: 0, user: currentUser() || undefined };   // proceed without Quest GPS — the
      geoStatus = "ready";                   // server overrides these coords anyway (_apply_forced_geo)
      if (awaitingSpace) beginSpaceSelection();
      return;
    }
    if (!navigator.geolocation) { debugLog("sel", "warmGeo: navigator.geolocation ABSENT", true); return; }
    geoStatus = "pending"; geoTries++;
    debugLog("sel", "warmGeo: requesting a fix… (try " + geoTries + "/" + GEO_MAX_TRIES + ")", true);
    navigator.geolocation.getCurrentPosition(function (pos) {
      lastGeo = { lat: pos.coords.latitude, lon: pos.coords.longitude, user: currentUser() || undefined };
      geoStatus = "ready"; geoTries = 0;
      debugLog("sel", "warmGeo: fix OK (" + pos.coords.latitude.toFixed(4) + "," + pos.coords.longitude.toFixed(4)
        + ") awaiting=" + awaitingSpace, true);
      if (awaitingSpace) beginSpaceSelection();              // AR entered while we were locating → select now
    }, function (err) {
      geoStatus = "failed";
      debugLog("sel", "warmGeo: fix FAILED code=" + (err && err.code) + " " + (err && err.message)
        + " (try " + geoTries + "/" + GEO_MAX_TRIES + ")", true);
      // Don't dump the user into the (possibly void) active world while a slow fix might still land — stay
      // blanked to passthrough and RETRY; only give up (join the active world) after GEO_MAX_TRIES.
      if (!awaitingSpace) return;
      if (geoTries < GEO_MAX_TRIES) { setAwaitMessage("locating"); setTimeout(function () { if (awaitingSpace) warmGeo(); }, 1500); }
      else { debugLog("sel", "warmGeo: giving up after " + geoTries + " tries → join active world", true); endAwaitingSpace(); }
    }, { maximumAge: 600000, timeout: 20000 });
  }

  // Entering AR: we don't yet know which space we're in, so blank to passthrough and either select
  // immediately (fix already warm), wait for the fix (showing a "getting your location" notice), or — if
  // geolocation is unavailable/denied — just join the active world as-is.
  function onEnterAR() {
    awaitingSpace = true;
    blankToPassthrough();
    debugLog("sel", "onEnterAR geoStatus=" + geoStatus + " geoAPI=" + !!navigator.geolocation
      + " forceGeo=" + !!window.CONJURE_FORCE_GEO + " lastGeo=" + !!lastGeo, true);
    if (geoStatus === "ready") beginSpaceSelection();
    else if (window.CONJURE_FORCE_GEO) warmGeo();            // TEST: synthesize a fix now, then select
    else if (!navigator.geolocation) {                      // truly no geolocation API → can't identify a space
      debugLog("sel", "onEnterAR → endAwaitingSpace (no geolocation API; join active world)", true);
      endAwaitingSpace();
    } else {                                                // idle / pending / previously-failed → (re)try,
      setAwaitMessage("locating"); geoTries = 0; warmGeo();  // staying blanked to passthrough (not the void world)
    }
  }

  // Stage-1 discovery using the (warm) fix: ask the server for geo-near candidate spaces, then arm the
  // vote (candidates) or commit "no match" (nowhere near). Runs only in AR, once the fix is ready.
  function beginSpaceSelection() {
    if (!lastGeo) { debugLog("sel", "beginSpaceSelection: no lastGeo → endAwaitingSpace", true); endAwaitingSpace(); return; }
    setAwaitMessage("finding");                              // fix in hand → now matching/establishing
    var g = lastGeo;
    debugLog("sel", "beginSpaceSelection: POST /geolocation (" + g.lat.toFixed(4) + "," + g.lon.toFixed(4) + ")", true);
    fetch("/geolocation", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ lat: g.lat, lon: g.lon, user: g.user, cid: clientId }),
    }).then(function (r) { return r.json(); }).then(function (resp) {
      var cands = (resp && resp.candidates) || [];
      debugLog("sel", "/geolocation resp: selected=" + (resp && resp.selected) + " cands=" + cands.length, true);
      if (!resp || resp.selected) { endAwaitingSpace(); return; }   // already established this session
      // No geo-near space at all ⇒ somewhere new — commit "no match" now so the server mints a fresh space
      // here. Otherwise arm the vote: space-capture picks the matching candidate as its capture fills in.
      if (!cands.length) commitSelect({ matched: false });
      else pendingSelect = { candidates: cands, tries: 0 };
    }).catch(function (e) { debugLog("sel", "/geolocation FETCH ERROR: " + e, true); endAwaitingSpace(); });
  }

  // Commit stage-2 of space selection: tell the server the verdict (matched a candidate, or none), with the
  // reported location so a no-match can stamp/mint a space there. Clears the pending vote either way.
  // The server's reply is the ADMISSION verdict (steps 4/7): `refused` ⇒ we're not in the active space —
  // show the message and blank the world so only passthrough shows (we never became a holder); otherwise
  // we're admitted / established the space ⇒ declare our HOLD so the server counts us as occupying it.
  function commitSelect(result) {
    pendingSelect = null;
    var g = lastGeo || {};
    fetch("/space/select", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify(Object.assign({ lat: g.lat, lon: g.lon, user: g.user, cid: clientId }, result)),
    }).then(function (r) { return r.json(); }).then(function (resp) {
      if (!resp || resp.selected === false) return;        // already committed this epoch — nothing to do
      if (resp.refused) {                                  // not in the active space → bare passthrough + notice
        var m = resp.msg || "You're not in this space — content stays hidden here.";
        showInfo(m);                                       // 2D page banner
        showHeadsetMessage(m);                             // + in-headset notice (visible in AR)
        passthroughBlank();                                // tear down world → passthrough, ignore updates
        return;
      }
      // admitted / established → we hold the space. A matched-existing-space JOIN or a mint SWITCHES worlds
      // → its fresh snapshot renders and clears awaitingSpace. An ADMIT to the ALREADY-active space sends no
      // snapshot, so restore the (blanked) view here.
      refused = false;
      amHolding = true;
      if (socket && socket.readyState === 1) socket.send(JSON.stringify({ type: "hold" }));
      if (awaitingSpace) endAwaitingSpace();
    }).catch(function () { endAwaitingSpace(); });
  }

  window.addEventListener("load", function () {
    connect(); setupARButton(); markVersion();
    setInterval(presenceTick, 100);                 // ~10 Hz head-pose broadcast (presence)
    var sc = document.querySelector("a-scene");      // space selection runs only from a real AR session
    if (sc) {
      sc.addEventListener("enter-vr", resetRigForSession);   // before onEnterAR: the frame must be
      sc.addEventListener("enter-vr", onEnterAR);             // origin-aligned before we select a space
      sc.addEventListener("exit-vr", function () {  // left AR → release our hold so the space can unlock
        amHolding = false;
        awaitingSpace = false; hideHeadsetMessage();   // bailed out of AR mid-selection → drop the notice
        if (socket && socket.readyState === 1) socket.send(JSON.stringify({ type: "release" }));
        if (refused) {                              // we were blanked → resync a clean world now we're out of AR
          refused = false; hideInfo();
          if (socket) socket.close();               // onclose auto-reconnects → a fresh snapshot re-renders it
        }
      });
    }
  });
})();
