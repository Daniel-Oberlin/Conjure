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
(function () {
  "use strict";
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
    },

    // The Spark module, with the scene's one SparkRenderer added. Covariance splats end to end: Spark's
    // linear-blend skinning transforms each Gaussian's covariance by the blended matrix, which needs them.
    spark: function () {
      var self = this;
      if (this._spark) return this._spark;
      this._spark = import(SPARK_URL).then(function (m) {
        var sc = self.el;
        var go = function () {
          self.renderer = new m.SparkRenderer({ renderer: sc.renderer, covSplats: true, accumExtSplats: true });
          self.renderer.name = "spark-renderer";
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

    tock: function () {
      if (!this._ready) return;
      var root = this.root, joints = this.joints, rest = this.rest, m = this._m, sk = this.skinning;
      root.updateWorldMatrix(true, true);           // clips and poses wrote locals this frame
      this._rootInv.copy(root.matrixWorld).invert();
      for (var j = 0; j < joints.length; j++) {
        m.multiplyMatrices(this._rootInv, joints[j].matrixWorld).multiply(rest[j]);
        sk.setBoneMatrix(j, m);
      }
      sk.updateBones();
    },
  });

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
