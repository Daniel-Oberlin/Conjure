/* global AFRAME, THREE */
// `splat-avatar` — draw a figure's body as skinned Gaussian splats (conjure/splat_avatar.py, Spark).
//
// The entity is an ordinary FIGURE: `gltf-model` loads a GLB that is only the avatar's SMPL-X skeleton
// (plus an 8-point bounds box that this component hides), and `figure` / `figure-clip` pose and animate
// those joints exactly as they would any rig's. This component adds the body. It loads the avatar's
// splats with Spark (`SplatMesh`, `SplatSkinning`) under the GLB's `splat_root` node and, every frame,
// hands Spark each joint's transform from its rest pose to where the skeleton has it now:
//
//     M_j = (root⁻¹ · joint_j.matrixWorld) · (rest_j)⁻¹
//
// where rest_j is the same product captured at load. The splats are written in the .ply's own space,
// which is `splat_root`'s local frame, so a splat at rest stays put (M_j = identity) and one bound to a
// bent elbow follows it. Spark's rest matrices stay identity, as in splat-lab (src/avatar.js), which is
// where the skin-weight rounding below comes from.
//
// Spark is an ES module and this file is a classic script, so it is loaded with a dynamic import();
// index.html's import map gives it A-Frame's own three (client/vendor/README.md). One SparkRenderer for
// the scene, created by the system on first use.
//
// The system also owns the scene's render call while any avatar is live (`_hook`), for two things:
//  - the bones are posed just before the frame is drawn. A-Frame runs `tock` AFTER rendering, so posing
//    there drew every frame with the previous frame's skeleton: the body a frame behind anything it holds.
//  - in the headset, the frame is blended in a half-float buffer and copied to the headset's 8-bit one
//    (`FloatBlend`, ported from splat-lab src/blendbuffer.js). Hundreds of faint splat layers blended
//    straight into the Quest's RGBA8 layer posterise skin into pale, blotchy patches; on the desktop, or the
//    Quest as a flat page, the same splats are smooth. `?splatblend=off` blends in 8 bits, to compare.
// With no avatar in the world, renderer.render is A-Frame's own and nothing here costs a frame.
(function () {
  "use strict";
  if (typeof module !== "undefined" && module.exports) module.exports = { FloatBlend: FloatBlend, writeSkin: writeSkin, stashIfMoved: stashIfMoved,
                                                                           tightExtent: tightExtent };
  if (!window.AFRAME) return;
  if (AFRAME.components["splat-avatar"]) return;

  var SPARK_URL = "/static/vendor/spark/spark.module.min.js";

  function log(msg) {
    try { console.log("[splat-avatar] " + msg); } catch (e) {}
    if (!window.CONJURE_DEBUG_LOG) return;
    try {
      fetch("/client_log", { method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ tag: "splat-avatar", msg: msg }) }).catch(function () {});
    } catch (e) {}
  }

  function parse(s, fallback) {
    try { return s ? JSON.parse(s) : fallback; } catch (e) { return fallback; }
  }

  // Which build to load. Full by default; `?splat=80k|40k` (or window.CONJURE_SPLAT_VARIANT) picks a
  // reduced one, for the headset when the full one costs too many frames.
  function wantedVariant(variants) {
    var q = new URLSearchParams(location.search).get("splat") || window.CONJURE_SPLAT_VARIANT || "full";
    if (variants[q]) return q;
    return variants.full ? "full" : Object.keys(variants)[0];
  }

  AFRAME.registerSystem("splat-avatar", {
    init: function () {
      this._spark = null;
      this.renderer = null;
      this.live = [];              // components whose splats are loaded and skinned
      this._render = null;         // A-Frame's renderer.render while ours is installed
      this._blend = null;
    },

    blendWanted: function () {
      var q = new URLSearchParams(location.search).get("splatblend");
      if (q == null && window.CONJURE_SPLAT_BLEND != null) q = String(window.CONJURE_SPLAT_BLEND);
      return !(q && /^(off|0|false|8)$/i.test(q));
    },

    attach: function (c) {
      if (this.live.indexOf(c) < 0) this.live.push(c);
      this._hook();
    },

    detach: function (c) {
      var i = this.live.indexOf(c);
      if (i >= 0) this.live.splice(i, 1);
      if (!this.live.length) this._unhook();
    },

    // Wrap renderer.render for the scene's own frame only: render-to-texture passes (env maps, the
    // skybox's cube camera) call it with another scene and go straight through, as does our own copy.
    _hook: function () {
      var sc = this.el, r = sc.renderer, self = this;
      if (this._render || !r) return;
      var orig = this._render = r.render;
      if (!this._blend) {
        this._blend = new FloatBlend(r);
        this._blend.enabled = this.blendWanted();
        this._onXrEnd = function () { if (self._blend) self._blend.dispose(); };
        r.xr.addEventListener("sessionend", this._onXrEnd);
      }
      var blend = this._blend, busy = false;
      this._wrapped = function (scene, camera) {
        if (busy || scene !== sc.object3D) return orig.call(this, scene, camera);
        busy = true;
        try {
          for (var i = 0; i < self.live.length; i++) self.live[i].pose();
          blend.render(scene, camera, orig);
        } finally { busy = false; }
      };
      r.render = this._wrapped;
      log("render hook on (blend buffer " + (blend.enabled ? "16-bit float in XR" : "off: 8-bit") + ")");
    },

    _unhook: function () {
      var r = this.el.renderer;
      if (!this._render) return;
      // Only if nothing wrapped it after us (stats-gl patches renderer.render too); otherwise ours stays,
      // and with no live avatar it costs one blend.render that renders straight through outside XR.
      if (r.render === this._wrapped) { r.render = this._render; this._render = null; }
      if (this._blend) this._blend.dispose();
    },

    // The Spark module, with the scene's one SparkRenderer added. Covariance splats end to end: Spark's
    // linear-blend skinning transforms each Gaussian's covariance by the blended matrix, which needs them.
    spark: function () {
      var self = this;
      if (this._spark) return this._spark;
      this._spark = import(SPARK_URL).then(function (m) {
        var sc = self.el;
        var go = function () {
          self.renderer = new m.SparkRenderer({ renderer: sc.renderer, covSplats: true, accumExtSplats: true,
                                                minAlpha: MIN_ALPHA });
          self.renderer.name = "spark-renderer";
          if (!tightExtent(self.renderer.material)) log("Spark's vertex shader changed: splats drawn at full extent");
          sc.object3D.add(self.renderer);
          log("Spark ready (three r" + THREE.REVISION + ")");
          return m;
        };
        if (sc.renderer) return go();
        return new Promise(function (res) { sc.addEventListener("renderstart", function () { res(go()); }, { once: true }); });
      });
      this._spark.catch(function (e) { log("Spark failed to load: " + (e && e.stack || e)); self._spark = null; });
      return this._spark;
    },
  });

  AFRAME.registerComponent("splat-avatar", {
    schema: {
      variants: { type: "string", default: "{}" },  // {full: {ply, skin, splats}, "80k": {…}, …}
      joints: { type: "string", default: "[]" },    // skin.bin's joint order (SMPL-X names)
      root: { type: "string", default: "splat_root" },
    },

    init: function () {
      this._gen = 0;
      this.mesh = null;
      this.skinning = null;
      this._ready = false;
      this._m = new THREE.Matrix4();
      this._rootInv = new THREE.Matrix4();
      this._last = null;           // last bone matrices sent to Spark, 16 floats per joint (stashIfMoved)
      this._onModel = this._setup.bind(this);
      this.el.addEventListener("model-loaded", this._onModel);
    },

    update: function (old) {
      if (old && old.variants === this.data.variants && old.joints === this.data.joints &&
          old.root === this.data.root) return;
      if (this.el.getObject3D("mesh")) this._setup();
    },

    remove: function () {
      this.el.removeEventListener("model-loaded", this._onModel);
      this._teardown();
    },

    _teardown: function () {
      this._ready = false;
      this.system.detach(this);
      if (this.mesh) {
        if (this.mesh.parent) this.mesh.parent.remove(this.mesh);
        try { this.mesh.dispose(); } catch (e) {}
      }
      this.mesh = null;
      this.skinning = null;
    },

    _setup: function () {
      var self = this, gen = ++this._gen;
      this._teardown();
      var model = this.el.getObject3D("mesh");
      if (!model) return;
      var variants = parse(this.data.variants, {}), names = parse(this.data.joints, []);
      var key = wantedVariant(variants), v = variants[key];
      if (!v || !names.length) { log("no splat files on " + this.el.id); return; }

      // The GLB's own geometry is only the bounds box: never draw it.
      model.traverse(function (o) { if (o.isMesh || o.isPoints || o.isLine) o.visible = false; });
      var root = model.getObjectByName(this.data.root);
      var joints = names.map(function (n) { return model.getObjectByName(n); });
      var missing = names.filter(function (n, i) { return !joints[i]; });
      if (!root || missing.length) {
        log(this.el.id + ": skeleton nodes missing: " + (root ? missing.join(", ") : this.data.root));
        return;
      }
      // Rest transforms, from the bounds box's skin: its bind inverses ARE each joint's rest, and unlike the
      // live scene graph they can't have been moved already (`figure` applies a stored pose on this same
      // event, and its listener may well run first).
      var rest = this._restInverses(model, root, names);
      if (!rest) { log(this.el.id + ": no skinned bounds mesh to read the rest pose from"); return; }

      Promise.all([
        this.system.spark(),
        fetch(v.skin).then(function (r) {
          if (!r.ok) throw new Error(v.skin + ": HTTP " + r.status);
          return r.arrayBuffer();
        }),
      ]).then(function (res) {
        if (gen !== self._gen) return null;
        var m = res[0], skinBuf = res[1];
        var mesh = new m.SplatMesh({ url: v.ply, fileType: "ply", covSplats: true, extSplats: true, lod: false });
        return mesh.initialized.then(function () {
          if (gen !== self._gen) { try { mesh.dispose(); } catch (e) {} return; }
          var n = mesh.numSplats != null ? mesh.numSplats : mesh.packedSplats && mesh.packedSplats.numSplats;
          var rows = skinBuf.byteLength / (4 * 2 + 4 * 4);
          if (n !== rows) throw new Error("splat count " + n + " ≠ skin rows " + rows);
          var sk = new m.SplatSkinning({ mesh: mesh, numSplats: n, numBones: joints.length, mode: "linear_blend" });
          writeSkin(sk, skinBuf, n);
          mesh.skinning = sk;
          mesh.updateGenerator();
          mesh.name = "splats";
          root.add(mesh);
          self.mesh = mesh;
          self.skinning = sk;
          self.root = root;
          self.joints = joints;
          self.rest = rest;
          self._ready = true;
          self.system.attach(self);
          self.el.emit("splat-avatar-ready", { variant: key, splats: n });
          log(self.el.id + ": " + n + " splats (" + key + ")");
        });
      }).catch(function (e) { log(self.el.id + ": " + (e && e.stack || e)); });
    },

    // (root⁻¹ · joint_j)⁻¹ at the bind pose, per name in `names`. The skin's bind inverse is
    // (model⁻¹ · joint_j)⁻¹ at rest; `splat_root` is never animated (no clip or pose targets it), so its
    // LOCAL matrix is the rest model → root step, and (root⁻¹ · joint_j)⁻¹ = boneInverse_j · root.matrix.
    _restInverses: function (model, root, names) {
      var skinned = null;
      model.traverse(function (o) { if (!skinned && o.isSkinnedMesh && o.skeleton) skinned = o; });
      if (!skinned) return null;
      root.updateMatrix();
      var sk = skinned.skeleton, byName = {};
      sk.bones.forEach(function (b, i) { byName[b.name] = sk.boneInverses[i]; });
      var out = names.map(function (n) {
        var inv = byName[n] || byName[n.replace(/[\s.:\/\[\]]/g, "_")];
        return inv ? new THREE.Matrix4().multiplyMatrices(inv, root.matrix) : null;
      });
      return out.indexOf(null) >= 0 ? null : out;
    },

    // Called by the system just before the scene renders (see the header: not `tock`, which is too late).
    pose: function () {
      if (!this._ready) return;
      var root = this.root, joints = this.joints, rest = this.rest, m = this._m, sk = this.skinning;
      root.updateWorldMatrix(true, true);           // clips and poses wrote locals this frame
      this._rootInv.copy(root.matrixWorld).invert();
      if (!this._last) this._last = new Float32Array(joints.length * 16);
      var moved = false;
      for (var j = 0; j < joints.length; j++) {
        m.multiplyMatrices(this._rootInv, joints[j].matrixWorld).multiply(rest[j]);
        if (stashIfMoved(this._last, j, m.elements)) {
          sk.setBoneMatrix(j, m);
          moved = true;
        }
      }
      // ONLY when a bone moved. `updateBones` marks the whole SplatMesh changed, and Spark then re-skins
      // every splat and re-sorts them all: calling it every frame made a still avatar cost exactly what
      // an animating one does. The matrices are relative to the root, so moving or grabbing her whole
      // (the entity) changes none of them and Spark just draws the same splats elsewhere.
      if (moved) sk.updateBones();
    },
  });

  // Blend the frame in a 16-bit float buffer, then copy it into the headset's 8-bit one, once.
  //
  // In Quest XR the Adreno GPU blends straight into the projection layer's RGBA8 buffer, and a splat avatar
  // is hundreds of faint layers per pixel. Each blend rounds to 8 bits and on that GPU the error doesn't
  // average out: with GL_DITHER on it showed as coarse speckle, with it off as flat pale / yellow-green
  // patches (posterised skin). Half floats (11-bit mantissa) round to 8 bits once, at the copy. splat-lab
  // measured and fixed this (src/blendbuffer.js, README "Blotchy, pale shiny skin"); this is that pass.
  //
  // The float target is marked as an XR render target with an sRGB texture, so three and Spark write the
  // same sRGB values they would into the headset's buffer (unmarked, Spark switches to linear-light
  // blending, which is not how the splats were trained). Alpha is copied too, so passthrough still shows
  // around everything, and holes the occlusion modes carve survive. Depth is NOT copied: the headset's
  // layer gets a cleared depth buffer while this is on (docs/backlogs/figures.md).
  //
  // Only in XR, only into the headset's own target, and not with multiview (a texture-array target this
  // plain copy can't write); anything else renders straight through with `render` (A-Frame's own).
  function FloatBlend(renderer) {
    this.renderer = renderer;
    this.enabled = true;
    this.rt = null;
    this.used = false;             // last frame went through the float buffer (for probes and the log)
    this._cc = new THREE.Color();
    this.quadScene = new THREE.Scene();
    this.quadCam = new THREE.OrthographicCamera(-1, 1, 1, -1, 0, 1);
    this.mat = new THREE.ShaderMaterial({
      uniforms: { tex: { value: null } },
      depthTest: false, depthWrite: false, blending: THREE.NoBlending,
      vertexShader: "varying vec2 vUv; void main() { vUv = uv; gl_Position = vec4(position.xy, 0.0, 1.0); }",
      fragmentShader: "uniform sampler2D tex; varying vec2 vUv; void main() { gl_FragColor = texture2D(tex, vUv); }",
    });
    var quad = new THREE.Mesh(new THREE.PlaneGeometry(2, 2), this.mat);
    quad.frustumCulled = false;
    this.quadScene.add(quad);
  }

  FloatBlend.prototype.render = function (scene, camera, render) {
    var r = this.renderer;
    render = render || r.render;
    var xrTarget = r.xr.isPresenting ? r.getRenderTarget() : null;
    if (!this.enabled || !xrTarget || !xrTarget.isXRRenderTarget || xrTarget.multiview) {
      this.used = false;
      return render.call(r, scene, camera);
    }
    if (!this.rt || this.rt.width !== xrTarget.width || this.rt.height !== xrTarget.height) {
      if (this.rt) this.rt.dispose();
      this.rt = new THREE.WebGLRenderTarget(xrTarget.width, xrTarget.height, {
        type: THREE.HalfFloatType, depthBuffer: true, samples: xrTarget.samples || 0 });
      this.rt.texture.colorSpace = THREE.SRGBColorSpace;
      this.rt.isXRRenderTarget = true;
      log("blend buffer " + xrTarget.width + "×" + xrTarget.height + " half float"
          + (xrTarget.samples ? ", " + xrTarget.samples + "× MSAA" : ""));
    }
    r.setRenderTarget(this.rt);
    // Clear it ourselves. three skips its own clear in some XR states (with depth sensing on, it leaves
    // the frame to the sensor's depth pass), and the headset's buffer survives that but this one would
    // keep every past frame: trails that fill the view.
    r.getClearColor(this._cc);
    var ca = r.getClearAlpha();
    r.setClearColor(0x000000, 0);
    r.clear(true, true, true);
    r.setClearColor(this._cc, ca);
    render.call(r, scene, camera);
    this.mat.uniforms.tex.value = this.rt.texture;
    r.xr.enabled = false;                       // a plain full-screen copy, not a stereo render
    try {
      r.setRenderTarget(xrTarget);
      r.setViewport(0, 0, xrTarget.width, xrTarget.height);
      r.setScissorTest(false);
      render.call(r, this.quadScene, this.quadCam);
    } finally { r.xr.enabled = true; }
    this.used = true;
  };

  FloatBlend.prototype.dispose = function () {
    if (this.rt) this.rt.dispose();
    this.rt = null;
  };

  // Copy joint `j`'s matrix (16 floats) into `stash` if it differs from what is there; true if it did.
  // The first call always counts as moved (the stash starts at zeros, which no rigid matrix is).
  // What a splat costs close up is fill: at 30 cm she shades ~137 fragments for every pixel on screen
  // (measured, docs/specs/figures.md §9a), and the Quest's GPU runs out long before the vertex work does.
  // Two cuts, both from BDViewer's renderer (the bar for static splats):
  //  - MIN_ALPHA 1/255, the cutoff 3D Gaussian splatting trains with. Spark's default, 0.5/255, draws
  //    tails the training never saw; dropping them moves no pixel by more than a trace.
  //  - each splat's quad ends where its own Gaussian falls below MIN_ALPHA, not at Spark's fixed 2.83σ for
  //    every splat: r² = 2·ln(α / MIN_ALPHA). The fragment shader discards everything beyond that anyway, so
  //    the image is identical; only the work to discard it goes. Splats above α 1 (Spark's "thick" ones)
  //    keep Spark's own extent. Spark folds an anti-alias blur into α after this, which only lowers α, so
  //    the cut stays conservative.
  var MIN_ALPHA = 1 / 255;
  var EXTENT_ANCHOR = "adjustedStdDev = maxStdDev;";
  var EXTENT_PATCH = EXTENT_ANCHOR +
    "\n    if (rgba.a <= 1.0) { adjustedStdDev = min(maxStdDev, sqrt(max(0.0, 2.0 * log(rgba.a / minAlpha)))); }";

  // Patches the splat material's vertex shader (a material hook, so the vendored Spark stays untouched).
  // False if Spark's shader no longer has the line it hangs on: the splats then draw as before.
  function tightExtent(material) {
    if (!material || !material.vertexShader || material.vertexShader.indexOf(EXTENT_ANCHOR) < 0) return false;
    var prior = material.onBeforeCompile;
    material.onBeforeCompile = function (shader, renderer) {
      if (prior) prior.call(this, shader, renderer);
      shader.vertexShader = shader.vertexShader.replace(EXTENT_ANCHOR, EXTENT_PATCH);
    };
    var key = material.customProgramCacheKey;
    material.customProgramCacheKey = function () { return (key ? key.call(this) : "") + "|tight-extent"; };
    material.needsUpdate = true;
    return true;
  }

  function stashIfMoved(stash, j, el) {
    var o = j * 16, moved = false;
    for (var k = 0; k < 16; k++) {
      if (stash[o + k] !== Math.fround(el[k])) { moved = true; break; }
    }
    if (moved) for (var i = 0; i < 16; i++) stash[o + i] = el[i];
    return moved;
  }

  // skin.bin: N×4 uint16 joint indices, then N×4 float32 weights. Spark packs each slot as
  // (bone << 8) | weight, weight in 8 bits, and blends the bone matrices UNNORMALISED — so the four 8-bit
  // weights must sum to exactly 255. Rounded one by one, a third of the splats summed to 254 or 256 and
  // their posed positions scaled by ±0.4%, which mottled the skin (splat-lab, src/avatar.js). Largest-
  // remainder rounding.
  function writeSkin(sk, buf, n) {
    var idx = new Uint16Array(buf, 0, n * 4), w = new Float32Array(buf, n * 4 * 2, n * 4);
    var q = [0, 0, 0, 0], r = [0, 0, 0, 0];
    for (var s = 0; s < n; s++) {
      var sum = 0, total = 0, k;
      for (k = 0; k < 4; k++) total += Math.max(0, w[s * 4 + k]);
      for (k = 0; k < 4; k++) {
        var x = total > 0 ? Math.max(0, w[s * 4 + k]) / total * 255 : (k === 0 ? 255 : 0);
        q[k] = Math.floor(x); r[k] = x - q[k]; sum += q[k];
      }
      for (var left = 255 - sum; left > 0; left--) {
        var best = 0;
        for (k = 1; k < 4; k++) if (r[k] > r[best]) best = k;
        q[best]++; r[best] = -1;
      }
      for (k = 0; k < 4; k++) sk.skinData[s * 4 + k] = q[k] + (idx[s * 4 + k] << 8);
    }
    sk.skinTexture.needsUpdate = true;
  }
})();
