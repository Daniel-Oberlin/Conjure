// A participant's body (docs/plans/participants.md, observer level: body and sight). Inert unless the page
// was opened with ?body=1 — which is how conjure/body.py opens it, in a headless browser logged in as the
// participant (?user=claude). This page is then that participant's body: the real client, so it sees the
// world exactly as a headset or desktop viewer draws it, and its camera is its eyes.
//
//   ConjureBody.pose()                         → where it is: {p:[x,y,z], yaw, pitch} (degrees; yaw 0 = facing -z)
//   ConjureBody.place({p, yaw, pitch})         → put the eyes somewhere (any field may be left out)
//   ConjureBody.lookAt([x,y,z])                → turn the eyes towards a point
//   ConjureBody.target(id)                     → an entity's centre and size, from the scene ({p, size} or null)
//   ConjureBody.view({w, h, fov, quality})     → a JPEG data URL of what the eyes see now
//   ConjureBody.map({w, h, quality})           → a top-down JPEG of the whole world, the body marked on it
//
// Everything is in the shared world frame (#world-root is identity on a desktop viewer), metres, the same
// frame the agent's tools use. Presence is sent by conjure-client.js's ~10 Hz tick from this camera, with
// `avatar: "orb"`, so everyone else sees the participant as an orb where it stands, facing where it looks.
// The server relays presence to the OTHERS only, so the body never sees its own orb.
(function () {
  var params = new URLSearchParams(location.search);
  var active = params.get("body") === "1";
  var B = window.ConjureBody = { active: active };
  if (!active) return;

  var EYE = 1.6;          // default eye height (m)
  var yaw = 0, pitch = 0; // degrees; yaw about +y (0 = facing -z, 90 = facing -x), pitch up positive

  function scene() { return document.querySelector("a-scene"); }
  function rig() { return document.getElementById("rig"); }
  function cam() { var s = scene(); return s && s.camera; }
  function camEl() { var r = rig(); return r && r.querySelector("[camera]"); }

  // Take the camera away from the desktop mouse/keyboard controls: the body is steered only from here.
  function claimCamera() {
    var c = camEl();
    if (!c) return false;
    if (c.getAttribute("look-controls") !== null) c.setAttribute("look-controls", "enabled", false);
    if (c.getAttribute("wasd-controls") !== null) c.setAttribute("wasd-controls", "enabled", false);
    return true;
  }

  function apply(p) {
    var r = rig(), c = camEl();
    if (!r || !c) return;
    claimCamera();
    // The rig carries x/z, the camera the eye height and orientation, as on a desktop viewer.
    if (p) { r.object3D.position.set(p[0], 0, p[2]); c.object3D.position.set(0, p[1], 0); }
    c.object3D.rotation.set(pitch * Math.PI / 180, yaw * Math.PI / 180, 0, "YXZ");
    c.object3D.updateMatrixWorld(true);
  }

  B.pose = function () {
    var r = rig(), c = camEl();
    if (!r || !c) return null;
    var p = r.object3D.position, h = c.object3D.position.y;
    return { p: [round(p.x), round(h), round(p.z)], yaw: round(yaw), pitch: round(pitch) };
  };

  B.place = function (o) {
    o = o || {};
    var cur = B.pose() || { p: [0, EYE, 0] };
    var p = o.p ? [num(o.p[0], cur.p[0]), num(o.p[1], cur.p[1]), num(o.p[2], cur.p[2])] : cur.p;
    p[1] = Math.max(0.2, Math.min(p[1], 50));
    if (o.yaw != null) yaw = norm(+o.yaw);
    if (o.pitch != null) pitch = Math.max(-89, Math.min(89, +o.pitch));
    apply(p);
    return B.pose();
  };

  B.lookAt = function (t) {
    var cur = B.pose();
    if (!cur || !t) return cur;
    var dx = t[0] - cur.p[0], dy = t[1] - cur.p[1], dz = t[2] - cur.p[2];
    yaw = norm(Math.atan2(-dx, -dz) * 180 / Math.PI);
    pitch = Math.atan2(dy, Math.hypot(dx, dz)) * 180 / Math.PI;
    apply(null);
    return B.pose();
  };

  B.target = function (id) {
    var el = document.getElementById(id);
    if (!el || !el.object3D) return null;
    var THREE = AFRAME.THREE, box = new THREE.Box3().setFromObject(el.object3D);
    if (box.isEmpty()) {
      var w = new THREE.Vector3(); el.object3D.getWorldPosition(w);
      return { p: [round(w.x), round(w.y), round(w.z)], size: [0, 0, 0] };
    }
    var c = box.getCenter(new THREE.Vector3()), s = box.getSize(new THREE.Vector3());
    return { p: [round(c.x), round(c.y), round(c.z)], size: [round(s.x), round(s.y), round(s.z)] };
  };

  // Render one frame at the requested size and read it back. The drawing buffer isn't preserved, so the
  // read happens right after our own render; the canvas is restored afterwards for the page's loop.
  function shoot(camera, w, h, quality, before, after) {
    var sc = scene(), r = sc && sc.renderer;
    if (!r || !camera) return null;
    var THREE = AFRAME.THREE, size = r.getSize(new THREE.Vector2()), pr = r.getPixelRatio();
    r.setPixelRatio(1);
    r.setSize(w, h, false);
    if (before) before();
    r.render(sc.object3D, camera);
    var url = r.domElement.toDataURL("image/jpeg", quality);
    if (after) after();
    r.setPixelRatio(pr);
    r.setSize(size.x, size.y, false);
    return url;
  }

  B.view = function (o) {
    o = o || {};
    var c = cam(); if (!c) return null;
    apply(null);
    var w = o.w || 1024, h = o.h || 768, fov = o.fov || 70;
    var saved = { fov: c.fov, aspect: c.aspect };
    return shoot(c, w, h, o.quality || 0.85,
      function () { c.fov = fov; c.aspect = w / h; c.updateProjectionMatrix(); },
      function () { c.fov = saved.fov; c.aspect = saved.aspect; c.updateProjectionMatrix(); });
  };

  // Top-down: an orthographic camera over everything under #world-root, plus a marker for the body (a
  // ring where it stands, a wedge the way it faces) drawn only for this one render.
  B.map = function (o) {
    o = o || {};
    var THREE = AFRAME.THREE, wr = document.getElementById("world-root");
    if (!wr) return null;
    // Bounds from the world's own things, leaving out the default 20 m stage (index.html's floor, grid and
    // walls) and anything huge (a skybox, a ground plane), which would shrink the rooms to a speck.
    var STAGE = { "floor": 1, "floor-grid": 1, "wall-back": 1, "wall-front": 1, "wall-left": 1, "wall-right": 1 };
    var box = new THREE.Box3(), me = B.pose(), part = new THREE.Box3(), ps = new THREE.Vector3();
    for (var i = 0; i < wr.object3D.children.length; i++) {
      var ch = wr.object3D.children[i];
      if (ch.el && STAGE[ch.el.id]) continue;
      part.setFromObject(ch);
      if (!part.isEmpty() && part.getSize(ps).length() < 60) box.union(part);
    }
    if (box.isEmpty()) box.set(new THREE.Vector3(-4, 0, -4), new THREE.Vector3(4, 3, 4));
    if (me) box.expandByPoint(new THREE.Vector3(me.p[0], 0, me.p[2]));
    var ctr = box.getCenter(new THREE.Vector3()), sz = box.getSize(new THREE.Vector3());
    var w = o.w || 768, h = o.h || 768, half = Math.max(sz.x * h / w, sz.z, 2) / 2 * 1.1;
    var ortho = new THREE.OrthographicCamera(-half * w / h, half * w / h, half, -half, 0.1, sz.y + 200);
    ortho.position.set(ctr.x, box.max.y + 50, ctr.z);
    ortho.up.set(0, 0, -1);                               // -z (default forward) at the top of the picture
    ortho.lookAt(ctr.x, 0, ctr.z);
    ortho.updateMatrixWorld(true);
    var marker = new THREE.Group(), sc = scene(), mat = new THREE.MeshBasicMaterial({ color: 0xff3d7f, depthTest: false });
    var ring = new THREE.Mesh(new THREE.RingGeometry(half * 0.025, half * 0.04, 24), mat);
    ring.rotation.x = -Math.PI / 2;
    var wedge = new THREE.Mesh(new THREE.ConeGeometry(half * 0.03, half * 0.09, 3), mat);
    wedge.rotation.x = -Math.PI / 2; wedge.position.z = -half * 0.08;   // cone tip along -z, ahead of the ring
    marker.add(ring, wedge);
    marker.renderOrder = 999; ring.renderOrder = 999; wedge.renderOrder = 999;
    if (me) { marker.position.set(me.p[0], box.max.y + 1, me.p[2]); marker.rotation.y = yaw * Math.PI / 180; }
    // Ceilings would hide every room from above: off for this one render.
    var ceilings = [].slice.call(document.querySelectorAll('#world-root [data-semantic="ceiling"]'))
      .map(function (e) { return e.object3D; }).filter(function (o) { return o.visible; });
    return shoot(ortho, w, h, o.quality || 0.85,
      function () { if (me) sc.object3D.add(marker); ceilings.forEach(function (c) { c.visible = false; }); },
      function () { ceilings.forEach(function (c) { c.visible = true; }); sc.object3D.remove(marker); ring.geometry.dispose(); wedge.geometry.dispose(); mat.dispose(); });
  };

  function num(v, d) { return v == null || isNaN(+v) ? d : +v; }
  function norm(a) { a = a % 360; if (a > 180) a -= 360; if (a <= -180) a += 360; return a; }
  function round(v) { return Math.round(v * 1000) / 1000; }

  // Ready once A-Frame has the camera; start at the origin, eye height, facing -z.
  (function boot() {
    if (!claimCamera() || !cam()) return setTimeout(boot, 100);
    B.place({ p: [0, EYE, 0], yaw: 0, pitch: 0 });
    B.ready = true;
  })();
})();
