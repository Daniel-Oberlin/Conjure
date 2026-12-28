// The Assets tab's 3D previews (docs/specs/ops.md §7.3): a stick figure for clips, a turntable for models.
// One viewer is alive at a time — the detail panel disposes the old one (and its WebGL context) on change.
import * as THREE from "three";
import { GLTFLoader } from "three/addons/loaders/GLTFLoader.js";
import { OrbitControls } from "three/addons/controls/OrbitControls.js";
import { MeshoptDecoder } from "three/addons/libs/meshopt_decoder.module.js";
import { GroundedSkybox } from "three/addons/objects/GroundedSkybox.js";

const loader = new GLTFLoader();
loader.setMeshoptDecoder(MeshoptDecoder);

class Stage {
  // `pixelRatio` is fixed for an off-screen thumbnail, so its size in pixels does not depend on the screen.
  constructor(el, { pixelRatio } = {}) {
    this.el = el;
    this.renderer = new THREE.WebGLRenderer({ antialias: true });
    this.renderer.setPixelRatio(pixelRatio || Math.min(devicePixelRatio, 2));
    el.appendChild(this.renderer.domElement);
    this.scene = new THREE.Scene();
    this.scene.background = new THREE.Color(0x0b0c0f);
    this.camera = new THREE.PerspectiveCamera(40, 1, 0.01, 1000);
    this.controls = new OrbitControls(this.camera, this.renderer.domElement);
    this.controls.enableDamping = true;
    this.scene.add(new THREE.HemisphereLight(0xffffff, 0x223344, 2.2));
    const sun = new THREE.DirectionalLight(0xffffff, 1.4); sun.position.set(2, 4, 3); this.scene.add(sun);
    this.ro = new ResizeObserver(() => this.resize()); this.ro.observe(el);
    this.alive = true; this.last = performance.now();
    this.resize();
    const loop = (now) => {
      if (!this.alive) return;
      const dt = Math.min(0.1, (now - this.last) / 1000); this.last = now;
      this.tick?.(dt);
      this.controls.update();
      this.renderer.render(this.scene, this.camera);
      requestAnimationFrame(loop);
    };
    requestAnimationFrame(loop);
  }
  resize() {
    const r = this.el.getBoundingClientRect();
    this.renderer.setSize(Math.max(1, r.width), Math.max(1, r.height), false);
    this.camera.aspect = Math.max(1, r.width) / Math.max(1, r.height); this.camera.updateProjectionMatrix();
  }
  // Three-quarter front view of a box. "Front" is +Z: every rig in the catalog is Y-up, Z-forward
  // (figures.md §8c), and glTF fixes the frame.
  // Height and width are fitted separately against the view's aspect: fitting the largest side into a
  // wide box left a standing figure a third of the frame tall. Width is the larger horizontal side, so a
  // turntable stays in frame as it turns, and the half-depth is added because the near face is closer.
  frame(box) {
    const size = box.getSize(new THREE.Vector3()), center = box.getCenter(new THREE.Vector3());
    const unit = Math.max(size.x, size.y, size.z) || 1;
    const tan = Math.tan(THREE.MathUtils.degToRad(this.camera.fov / 2)), across = Math.max(size.x, size.z);
    const dist = Math.max(size.y / 2 / tan, across / 2 / (tan * this.camera.aspect)) * 1.15 + across / 2;
    this.camera.near = unit / 500; this.camera.far = unit * 100; this.camera.updateProjectionMatrix();
    this.controls.target.copy(center);
    this.camera.position.set(center.x + dist * 0.5, center.y + unit * 0.15, center.z + dist * 0.87);
    this.controls.update();
    return { unit, center, size };
  }
  floor(box, unit, center) {
    const grid = new THREE.GridHelper(unit * 4, 20, 0x2d333d, 0x1c2027);
    grid.position.set(center.x, box.min.y, center.z);
    this.scene.add(grid);
    return grid;
  }
  // The frame as a WEBP. Drawn and read in one task: the drawing buffer is only guaranteed until the
  // browser composites, and `toBlob` takes its copy when called.
  snapshot(quality = 0.85) {
    this.controls.update();
    this.renderer.render(this.scene, this.camera);
    return new Promise((res, rej) => this.renderer.domElement.toBlob((b) => (b ? res(b) : rej(new Error("no image"))),
                                                                     "image/webp", quality));
  }
  dispose() {
    this.alive = false; this.ro.disconnect(); this.controls.dispose();
    this.scene.traverse((o) => { o.geometry?.dispose(); [].concat(o.material || []).forEach((m) => { m.map?.dispose(); m.dispose(); }); });
    this.renderer.dispose(); this.renderer.forceContextLoss(); this.renderer.domElement.remove();
  }
}

// --------------------------------------------------------------------------------- playing a clip on a model
// What `client/figure-clip.js` does to a clip before it may touch a model, ported rule for rule so the
// preview moves the way the room does: a track for a node the model lacks is dropped; nothing writes the
// transform of the node the mixer is rooted at (it carries placement and unit scale: Alice's RootNode is
// 0.01); a constant scale track is dropped; a moving position track is re-based onto the model's rest, and a
// constant one dropped. Keep the two in step.
function isConstant(track) {
  const n = track.getValueSize(), v = track.values;
  for (let i = n; i < v.length; i++) if (Math.abs(v[i] - v[i % n]) > 1e-5) return false;
  return true;
}
export function retargetClip(clip, root) {
  const have = Object.create(null);
  root.traverse((o) => { if (o.name) have[THREE.PropertyBinding.sanitizeNodeName(o.name)] = o; });
  const rootName = root.name ? THREE.PropertyBinding.sanitizeNodeName(root.name) : null;
  const kept = [], why = { missing: 0, rootTransform: 0, flatScale: 0, restPosition: 0, rebased: 0 };
  for (const track of clip.tracks) {
    const parsed = THREE.PropertyBinding.parseTrackName(track.name);
    const nodeName = parsed?.nodeName, prop = parsed?.propertyName;
    const node = nodeName ? have[nodeName] : root;
    if (!node) { why.missing++; continue; }
    if (nodeName && nodeName === rootName && /^(scale|position|quaternion)$/.test(prop)) { why.rootTransform++; continue; }
    if (prop === "scale") { if (isConstant(track)) { why.flatScale++; continue; } kept.push(track); continue; }
    if (prop === "position") {
      if (isConstant(track)) { why.restPosition++; continue; }
      const v = Float32Array.from(track.values);
      const dx = node.position.x - v[0], dy = node.position.y - v[1], dz = node.position.z - v[2];
      for (let i = 0; i < v.length; i += 3) { v[i] += dx; v[i + 1] += dy; v[i + 2] += dz; }
      kept.push(new THREE.VectorKeyframeTrack(track.name, Array.from(track.times), Array.from(v), track.getInterpolation()));
      why.rebased++; continue;
    }
    kept.push(track);
  }
  return { clip: new THREE.AnimationClip(clip.name, clip.duration, kept, clip.blendMode), why, of: clip.tracks.length };
}

// One clip at a time on one model, on its own clock (play, pause, seek, speed, loop), with the clip's voice
// following that clock as in the stick-figure viewer. `restore()` puts every node back on the pose it loaded
// in, before a clip is bound (re-basing reads the rest) and when it stops.
class ClipPlayer {
  constructor(root, { onTime } = {}) {
    this.root = root; this.onTime = onTime; this.mixer = null; this.t = 0; this.dur = 0;
    this.playing = false; this.speed = 1; this.loop = true; this.voice = null; this.seq = 0;
    this.rest = [];
    root.traverse((o) => this.rest.push([o, o.position.clone(), o.quaternion.clone(), o.scale.clone()]));
  }
  restore() { for (const [o, p, q, s] of this.rest) { o.position.copy(p); o.quaternion.copy(q); o.scale.copy(s); } }
  // `clip` is an AnimationClip or a URL to a clip GLB. Resolves to the binding report, or null if superseded.
  async load(clip, { voice = null } = {}) {
    const seq = ++this.seq;
    const anim = typeof clip === "string" ? (await loader.loadAsync(clip)).animations[0] : clip;
    if (seq !== this.seq) return null;
    if (!anim) throw new Error("this file has no animation");
    this.stop();
    const bound = retargetClip(anim, this.root);
    if (!bound.clip.tracks.length) throw new Error(`none of its ${bound.of} tracks name a node this model has`);
    this.mixer = new THREE.AnimationMixer(this.root);
    this.mixer.clipAction(bound.clip).play();
    this.dur = bound.clip.duration; this.t = 0; this.mixer.setTime(0);
    this.voice = voice;
    this.onTime?.(0, this.dur);
    return bound;
  }
  stop() {
    this.setPlaying(false);
    if (this.mixer) { this.mixer.stopAllAction(); this.mixer.uncacheRoot(this.root); this.mixer = null; }
    this.restore(); this.dur = 0; this.t = 0; this.voice = null;
  }
  tick(dt) {
    if (!this.mixer || !this.playing) return false;
    this.t += dt * this.speed;
    if (this.t >= this.dur) {
      if (this.loop) { this.t %= this.dur || 1; this._sync(true); } else { this.t = this.dur; this.setPlaying(false); }
    }
    this.mixer.setTime(this.t);
    this._sync(false);
    this.onTime?.(this.t, this.dur);
    return true;
  }
  _sync(force) {                                  // the stick-figure viewer's rule: the voice follows the clip
    const v = this.voice; if (!v || !v.src) return;
    v.playbackRate = this.speed;
    if (!this.playing) { v.pause(); return; }
    const d = isFinite(v.duration) ? v.duration : Infinity;
    if (this.t >= d) { if (!v.paused) v.pause(); return; }
    if (force || Math.abs(v.currentTime - this.t) > 0.15) v.currentTime = this.t;
    if (v.paused) v.play().catch(() => {});
  }
  setPlaying(p) { this.playing = p && !!this.mixer; this._sync(true); }
  seek(t) { if (!this.mixer) return; this.t = Math.max(0, Math.min(t, this.dur)); this.mixer.setTime(this.t); this._sync(true); this.onTime?.(this.t, this.dur); }
  setSpeed(s) { this.speed = s; this._sync(true); }
}

// ---------------------------------------------------------------------------------------------- models
export class ModelViewer {
  // `still`: no turntable and no own clip — the rest pose, for a thumbnail. `onTime(t, dur)` follows a clip.
  constructor(el, url, { onInfo, onTime, still = false, pixelRatio } = {}) {
    this.stage = new Stage(el, { pixelRatio });
    this.ready = loader.loadAsync(url).then((gltf) => {
      if (!this.stage.alive) return;
      const root = gltf.scene; this.stage.scene.add(root);
      root.updateMatrixWorld(true);
      const box = new THREE.Box3().setFromObject(root);
      if (box.isEmpty()) { onInfo?.({ error: "no geometry in this file" }); throw new Error("no geometry in this file"); }
      const { unit, center } = this.stage.frame(box);
      this.stage.floor(box, unit, center);
      let tris = 0, meshes = 0;
      root.traverse((o) => { if (o.isMesh) { meshes++; const g = o.geometry; tris += (g.index ? g.index.count : g.attributes.position.count) / 3; } });
      this.stage.controls.autoRotate = !still; this.stage.controls.autoRotateSpeed = 1.2;
      this.ownClips = gltf.animations;
      this.player = new ClipPlayer(root, { onTime });
      this.stage.tick = (dt) => this.player.tick(dt);
      onInfo?.({ size: box.getSize(new THREE.Vector3()).toArray(), tris: Math.round(tris), meshes, clips: gltf.animations.length });
    });
    this.ready.catch((err) => onInfo?.({ error: String(err.message || err) }));
  }
  // Play a clip on the model: an AnimationClip of its own, or a clip GLB's URL. The turntable stops while a
  // clip plays — a figure walking AND turning reads as neither.
  async play(clip, opts) {
    await this.ready;
    const r = await this.player.load(clip, opts);
    if (r) { this.player.setPlaying(true); this.stage.controls.autoRotate = false; }
    return r;
  }
  stopClip() { this.player?.stop(); }
  dispose() { this.player?.stop(); this.stage.dispose(); }
}

// ---------------------------------------------------------------------------------------------- skies
// Standing inside a skybox, as in the room: drag to look around, the wheel zooms (field of view, since
// the eye does not move). A plain skybox is A-Frame's <a-sky>: a back-faced sphere mirrored in x, so the
// image runs the same way and "ahead" (-Z) is the same direction as in the client. A grounded one is the
// client's ground-projected dome (grounded-skybox.js, three's GroundedSkybox), lifted so the ground lands
// at y = 0, seen from eye height.
export class SkyViewer {
  constructor(el, url, { grounded = false, height = 1.6, radius = 30, onInfo } = {}) {
    this.stage = new Stage(el);
    const { camera, controls, scene } = this.stage;
    const eye = grounded ? height : 0;
    camera.fov = 75; camera.near = 0.05; camera.far = 2000; camera.updateProjectionMatrix();
    camera.position.set(0, eye, 0.01); controls.target.set(0, eye, 0);
    // Orbiting a point 1 cm ahead is turning the head; reversed, so dragging pulls the picture along.
    controls.enableZoom = false; controls.enablePan = false; controls.rotateSpeed = -0.35;
    controls.update();
    this._wheel = (e) => {
      e.preventDefault();
      camera.fov = THREE.MathUtils.clamp(camera.fov + Math.sign(e.deltaY) * 4, 25, 100);
      camera.updateProjectionMatrix();
    };
    el.addEventListener("wheel", this._wheel, { passive: false });
    this.el = el;
    const t0 = performance.now();
    this.ready = new THREE.TextureLoader().loadAsync(url).then((tex) => {
      if (!this.stage.alive) { tex.dispose(); return; }
      tex.colorSpace = THREE.SRGBColorSpace;
      tex.anisotropy = this.stage.renderer.capabilities.getMaxAnisotropy();
      let mesh;
      if (grounded) {
        mesh = new GroundedSkybox(tex, height, radius);
        mesh.position.y = height;
      } else {
        mesh = new THREE.Mesh(new THREE.SphereGeometry(500, 64, 32),
                              new THREE.MeshBasicMaterial({ map: tex, side: THREE.BackSide }));
        mesh.scale.set(-1, 1, 1);
      }
      scene.add(mesh);
      const max = this.stage.renderer.capabilities.maxTextureSize, w = tex.image.width, h = tex.image.height;
      onInfo?.({ width: w, height: h, ms: Math.round(performance.now() - t0),
                 tooBig: Math.max(w, h) > max ? max : 0 });
    });
    this.ready.catch((err) => onInfo?.({ error: String(err.message || err) }));
  }
  dispose() { this.el.removeEventListener("wheel", this._wheel); this.stage.dispose(); }
}

// ----------------------------------------------------------------------------------------------- splats
// A splat avatar is a MODEL row whose GLB is only an SMPL-X skeleton plus an 8-point bounds box; the body
// is a .ply of Gaussians and its skin weights (specs/figures.md §9a). The headset draws it with Spark under
// the GLB's `splat_root` (client/splat-avatar.js), and so does this, with the same renderer settings and
// the same vertex-shader patch, so what the tab shows is what the room shows. At rest every bone matrix
// is the identity, so a turntable needs no skinning: the .ply sits in `splat_root`'s frame as written.
const SPARK_URL = "/static/vendor/spark/spark.module.min.js";
let spark = null;
const sparkModule = () => (spark ||= import(SPARK_URL).catch((e) => { spark = null; throw e; }));

// client/splat-avatar.js `tightExtent`, verbatim in effect: each Gaussian's quad is cut where its own
// alpha falls below minAlpha instead of at a fixed number of standard deviations. Without it faint
// splats draw as larger soft discs than they do in the headset.
const MIN_ALPHA = 1 / 255;
const EXTENT_ANCHOR = "adjustedStdDev = maxStdDev;";
const EXTENT_PATCH = EXTENT_ANCHOR +
  "\n    if (rgba.a <= 1.0) { adjustedStdDev = min(maxStdDev, sqrt(max(0.0, 2.0 * log(rgba.a / minAlpha)))); }";
function tightExtent(material) {
  if (!material || !material.vertexShader || !material.vertexShader.includes(EXTENT_ANCHOR)) return false;
  const prior = material.onBeforeCompile, key = material.customProgramCacheKey;
  material.onBeforeCompile = function (shader, r) {
    if (prior) prior.call(this, shader, r);
    shader.vertexShader = shader.vertexShader.replace(EXTENT_ANCHOR, EXTENT_PATCH);
  };
  material.customProgramCacheKey = function () { return (key ? key.call(this) : "") + "|tight-extent"; };
  material.needsUpdate = true;
  return true;
}

// client/splat-avatar.js `writeSkin`: four joint indices (u16) and weights (f32) per splat, weights
// renormalised and rounded to sum to exactly 255 (largest remainder), packed as weight + index << 8.
function writeSkin(sk, buf, n) {
  const idx = new Uint16Array(buf, 0, n * 4), w = new Float32Array(buf, n * 4 * 2, n * 4);
  const q = [0, 0, 0, 0], r = [0, 0, 0, 0];
  for (let s = 0; s < n; s++) {
    let sum = 0, total = 0;
    for (let k = 0; k < 4; k++) total += Math.max(0, w[s * 4 + k]);
    for (let k = 0; k < 4; k++) {
      const x = total > 0 ? Math.max(0, w[s * 4 + k]) / total * 255 : (k === 0 ? 255 : 0);
      q[k] = Math.floor(x); r[k] = x - q[k]; sum += q[k];
    }
    for (let left = 255 - sum; left > 0; left--) {
      let best = 0;
      for (let k = 1; k < 4; k++) if (r[k] > r[best]) best = k;
      q[best]++; r[best] = -1;
    }
    for (let k = 0; k < 4; k++) sk.skinData[s * 4 + k] = q[k] + (idx[s * 4 + k] << 8);
  }
  sk.skinTexture.needsUpdate = true;
}

export class SplatViewer {
  // `splat` is the row's attributes.splat ({root, variants: {full|80k|40k: {ply, skin, splats}}});
  // `urlFor(id)` an asset's bytes URL.
  constructor(el, glbUrl, splat, urlFor, { variant = "full", onInfo, onTime, still = false, pixelRatio } = {}) {
    this.stage = new Stage(el, { pixelRatio });
    this.variants = splat.variants || {}; this.urlFor = urlFor; this.onInfo = onInfo; this.onTime = onTime;
    this.jointNames = splat.joints || []; this.loadSeq = 0; this.skinned = false;
    const key = this._pick(variant);
    if (!key) { onInfo?.({ error: "this splat avatar names no .ply" }); this.ready = Promise.reject(new Error("no .ply")); return; }
    this.ready = Promise.all([loader.loadAsync(glbUrl), sparkModule()]).then(async ([gltf, m]) => {
      if (!this.stage.alive) return;
      const model = gltf.scene;
      model.updateMatrixWorld(true);
      const box = this.box = new THREE.Box3().setFromObject(model);          // the bounds box, at rest
      model.traverse((o) => { if (o.isMesh || o.isPoints || o.isLine) o.visible = false; });
      const root = this.root = model.getObjectByName(splat.root || "splat_root");
      if (!root) throw new Error(`no ${splat.root || "splat_root"} node in the skeleton`);
      this.spark = new m.SparkRenderer({ renderer: this.stage.renderer, covSplats: true, accumExtSplats: true,
                                         minAlpha: MIN_ALPHA });
      this.tight = tightExtent(this.spark.material);
      this.m = m; this.model = model;
      this.stage.scene.add(this.spark, model);
      const framed = !box.isEmpty();
      if (framed) this._frame(still);
      await this._load(key);
      if (!framed && this.mesh) { root.updateMatrixWorld(true); box.setFromObject(this.mesh); this._frame(still); }
    });
    this.ready.catch((err) => onInfo?.({ error: String(err.message || err) }));
  }
  _pick(want) { const v = this.variants; return v[want] ? want : v.full ? "full" : Object.keys(v)[0]; }
  _frame(still) {
    const { unit, center } = this.stage.frame(this.box);
    this.stage.floor(this.box, unit, center);
    this.stage.controls.autoRotate = !still; this.stage.controls.autoRotateSpeed = 1.2;
  }
  // Load one build and swap it in for the last, leaving the camera alone: switching builds is a
  // comparison, and a comparison needs the same view either side. The old splats stay up until the new
  // ones are ready, so the picture never goes blank.
  async _load(key) {
    const seq = ++this.loadSeq, v = this.variants[key], t0 = performance.now();
    const mesh = new this.m.SplatMesh({ url: this.urlFor(v.ply), fileType: "ply", covSplats: true,
                                        extSplats: true, lod: false });
    await mesh.initialized;
    if (this.skinned) await this._skin(mesh, v);          // a clip is playing: the new build moves too
    if (!this.stage.alive || seq !== this.loadSeq) { try { mesh.dispose?.(); } catch {} return; }
    this.root.add(mesh);
    if (this.mesh) { this.root.remove(this.mesh); try { this.mesh.dispose?.(); } catch {} }
    this.mesh = mesh; this.variant = key;
    const n = mesh.numSplats ?? mesh.packedSplats?.numSplats ?? v.splats;
    this.onInfo?.({ variant: key, variants: Object.keys(this.variants), splats: n, tight: this.tight,
                    size: this.box.getSize(new THREE.Vector3()).toArray(), ms: Math.round(performance.now() - t0) });
  }
  // ---- a clip on the splats: client/splat-avatar.js, ported. The skeleton GLB is posed by the clip; every
  // frame each joint's move from rest, M_j = (root⁻¹ · joint_j) · rest_j⁻¹, is handed to Spark's skinning.
  // The rest comes from the bounds box's skin (its bind inverses), and the skin weights from the build's
  // skin.bin, rounded to Spark's 8-bit weights as the client rounds them.
  _rest() {
    if (this.rest) return this.rest;
    const model = this.model, root = this.root;
    let skinned = null;
    model.traverse((o) => { if (!skinned && o.isSkinnedMesh && o.skeleton) skinned = o; });
    if (!skinned) throw new Error("no skinned bounds mesh to read the rest pose from");
    const joints = this.jointNames.map((n) => model.getObjectByName(n));
    const missing = this.jointNames.filter((n, i) => !joints[i]);
    if (!this.jointNames.length || missing.length) throw new Error("skeleton nodes missing: " + (missing.join(", ") || "no joint list"));
    root.updateMatrix();
    const byName = {};
    skinned.skeleton.bones.forEach((b, i) => { byName[b.name] = skinned.skeleton.boneInverses[i]; });
    const rest = this.jointNames.map((n) => {
      const inv = byName[n] || byName[n.replace(/[\s.:\/\[\]]/g, "_")];
      return inv ? new THREE.Matrix4().multiplyMatrices(inv, root.matrix) : null;
    });
    if (rest.includes(null)) throw new Error("a joint has no bind pose in the bounds mesh");
    this.joints = joints; this.rest = rest;
    return rest;
  }
  async _skin(mesh, v) {
    this._rest();
    if (!v.skin) throw new Error("this build has no skin weights");
    const r = await fetch(this.urlFor(v.skin));
    if (!r.ok) throw new Error(`${v.skin}: HTTP ${r.status}`);
    const buf = await r.arrayBuffer();
    const n = mesh.numSplats ?? mesh.packedSplats?.numSplats, rows = buf.byteLength / (4 * 2 + 4 * 4);
    if (n !== rows) throw new Error(`splat count ${n} ≠ skin rows ${rows}`);
    const sk = new this.m.SplatSkinning({ mesh, numSplats: n, numBones: this.joints.length, mode: "linear_blend" });
    writeSkin(sk, buf, n);
    mesh.skinning = sk; mesh.updateGenerator();
    mesh._skin = sk; mesh._last = new Float32Array(this.joints.length * 16).fill(NaN);
  }
  _pose() {
    const mesh = this.mesh, sk = mesh?._skin;
    if (!sk) return;
    const m = this._m ||= new THREE.Matrix4(), inv = this._inv ||= new THREE.Matrix4(), last = mesh._last;
    this.root.updateWorldMatrix(true, true);
    inv.copy(this.root.matrixWorld).invert();
    let moved = false;
    for (let j = 0; j < this.joints.length; j++) {
      m.multiplyMatrices(inv, this.joints[j].matrixWorld).multiply(this.rest[j]);
      const e = m.elements, o = j * 16;
      let diff = false;
      for (let k = 0; k < 16; k++) if (last[o + k] !== Math.fround(e[k])) { diff = true; break; }
      if (diff) { last.set(e, o); sk.setBoneMatrix(j, m); moved = true; }
    }
    if (moved) sk.updateBones();              // only then: it re-skins and re-sorts every splat
  }
  async play(clip, opts) {
    await this.ready;
    if (!this.player) {
      this.player = new ClipPlayer(this.model, { onTime: this.onTime });
      this.stage.tick = (dt) => { this.player.tick(dt); this._pose(); };
    }
    if (!this.mesh._skin) await this._skin(this.mesh, this.variants[this.variant]);
    this.skinned = true;
    const r = await this.player.load(clip, opts);
    if (r) { this.player.setPlaying(true); this.stage.controls.autoRotate = false; }
    return r;
  }
  stopClip() { this.player?.stop(); this._pose(); }
  setVariant(want) {
    const key = this._pick(want);
    if (!key || key === this.variant) return Promise.resolve();
    return this.ready.then(() => this._load(key));
  }
  dispose() {
    this.player?.stop();
    try { this.mesh?.dispose?.(); } catch {}
    try { this.spark?.dispose?.(); } catch {}
    this.stage.dispose();
  }
}

// ----------------------------------------------------------------------------------------------- clips
const COL = { left: new THREE.Color(0xe0a85a), right: new THREE.Color(0x6ca8e0), mid: new THREE.Color(0xd7dbe2),
              hot: new THREE.Color(0xff5d8f), plain: new THREE.Color(0xc9ced6) };
const sideOf = (s) => (!s ? "plain" : s.startsWith("left") ? "left" : s.startsWith("right") ? "right" : "mid");
const FINGER = /Proximal|Intermediate|Distal|Thumb|Index|Middle|Ring|Little/;

// What this preview must not play, after figure-clip.js: nothing writes a SCENE-ROOT node (it carries
// placement and unit scale — a cc-base RootNode is scale 0.01), and a scale track that never changes is
// dropped wherever it sits (22,714 of 22,718 measured; each a latent copy of the root problem).
function cleanClip(clip, rootNames) {
  const keep = [], dropped = { root: 0, constScale: 0 };
  for (const tr of clip.tracks) {
    const dot = tr.name.lastIndexOf("."), node = tr.name.slice(0, dot), prop = tr.name.slice(dot + 1);
    if (rootNames.has(node)) { dropped.root++; continue; }
    if (prop === "scale") {
      const n = tr.getValueSize(), v = tr.values; let constant = true;
      for (let i = n; i < v.length; i++) if (Math.abs(v[i] - v[i % n]) > 1e-5) { constant = false; break; }
      if (constant) { dropped.constScale++; continue; }
    }
    keep.push(tr);
  }
  clip.tracks = keep;
  return dropped;
}

export class ClipViewer {
  // `sk` is /admin/assets/<id>/skeleton; `urlFor(id)` gives an asset's bytes URL; `voice` an <audio> or null.
  constructor(el, sk, urlFor, { voice = null, onInfo, onTime, pixelRatio } = {}) {
    this.stage = new Stage(el, { pixelRatio }); this.sk = sk; this.voice = voice; this.onTime = onTime;
    this.t = 0; this.playing = false; this.speed = 1; this.loop = true; this.follow = false;
    this.ready = loader.loadAsync(urlFor(sk.play)).then((gltf) => this._build(gltf, onInfo))
      .catch((err) => { onInfo?.({ error: String(err.message || err) }); throw err; });
    this.stage.tick = (dt) => this._tick(dt);
  }

  _build(gltf, onInfo) {
    if (!this.stage.alive) return;
    const sk = this.sk, scene = this.stage.scene;
    const byIdx = new Map();
    for (const [obj, a] of gltf.parser.associations) if (a && a.nodes !== undefined) byIdx.set(a.nodes, obj);
    const rootNames = new Set(sk.roots.map((i) => byIdx.get(i)?.name).filter(Boolean));
    const anim = gltf.animations[0];
    if (!anim) { onInfo?.({ error: "this file has no animation" }); throw new Error("this file has no animation"); }
    const dropped = cleanClip(anim, rootNames);
    const skel = gltf.scene; skel.visible = false; scene.add(skel);       // the transforms; we draw our own
    const mixer = new THREE.AnimationMixer(skel);
    mixer.clipAction(anim).play();
    const mapped = new Map(Object.entries(sk.mapped).map(([i, s]) => [+i, s]));
    const coreEdges = (mapped.size ? sk.core : sk.extra).filter(([c, p]) => byIdx.has(c) && byIdx.has(p));
    const extraEdges = (mapped.size ? sk.extra : []).filter(([c, p]) => byIdx.has(c) && byIdx.has(p));
    const jointIdx = (mapped.size ? [...mapped.keys()] : [...new Set(sk.extra.flat())]).filter((i) => byIdx.has(i));
    // An object animation (a fan's blades, a door) moves nodes with no bones between them: nothing to draw
    // as a figure, and the right answer is to say so rather than throw on an empty skeleton.
    if (!jointIdx.length || !coreEdges.length) {
      const msg = `no skeleton to draw: this clip moves ${sk.targets ?? "some"} node${sk.targets === 1 ? "" : "s"} with no bones between them (an object animation)`;
      onInfo?.({ error: msg }); throw new Error(msg);
    }
    const V = new THREE.Vector3();
    const pos = (i, out) => byIdx.get(i).getWorldPosition(out);

    // Sample the whole clip for bounds and the pelvis path, so the camera frames the performance and
    // assumes no unit (cc-base clips arrive in centimetres under a 0.01 root; we draw what three resolves).
    const dur = anim.duration;
    const hipsIdx = [...mapped].find(([, s]) => s === "hips")?.[0] ?? jointIdx[0];
    const box = new THREE.Box3(), path = [];
    const N = Math.max(40, Math.min(400, Math.round(dur * 10)));
    // The extremities relative to the hips, per sample, to find the clip's most EXPRESSIVE frame: the one
    // furthest from its own average pose. A thumbnail of frame 0 shows every clip as the same T-ish stance.
    const ends = [...mapped].filter(([, s]) => /^(head|leftHand|rightHand|leftFoot|rightFoot)$/.test(s)).map(([i]) => i)
      .filter((i) => byIdx.has(i));
    const reach = [];
    let height = 0;
    for (let k = 0; k <= N; k++) {
      mixer.setTime((dur * k) / N); skel.updateMatrixWorld(true);
      const fb = new THREE.Box3();
      for (const i of jointIdx) { pos(i, V); box.expandByPoint(V); fb.expandByPoint(V); }
      if (k === 0) height = fb.max.y - fb.min.y;
      const hip = pos(hipsIdx, new THREE.Vector3());
      path.push(hip);
      reach.push(ends.map((i) => pos(i, new THREE.Vector3()).sub(hip)));
    }
    let peak = dur / 2;
    if (ends.length) {
      const mean = ends.map((_, j) => reach.reduce((a, f) => a.add(f[j]), new THREE.Vector3()).divideScalar(reach.length));
      let best = -1;
      reach.forEach((f, k) => {
        const d = f.reduce((a, v, j) => a + v.distanceToSquared(mean[j]), 0);
        if (d > best) { best = d; peak = (dur * k) / N; }
      });
    }
    const { unit, center } = this.stage.frame(box);
    // Other bones longer than the figure is tall are rig plumbing (IK targets, a root-parented helper) —
    // a stalk from the origin that says nothing about the motion.
    const tall = Math.max(height, unit * 0.5);
    mixer.setTime(0); skel.updateMatrixWorld(true);
    const extraShort = extraEdges.filter(([c, p]) => pos(c, V).distanceTo(pos(p, new THREE.Vector3())) < tall * 0.6);
    const r = tall * 0.011;

    const cyl = new THREE.CylinderGeometry(1, 1, 1, 8, 1); cyl.translate(0, 0.5, 0);
    const mat = new THREE.MeshStandardMaterial({ roughness: 0.6 });
    const bones = new THREE.InstancedMesh(cyl, mat, Math.max(1, coreEdges.length)); scene.add(bones);
    const joints = new THREE.InstancedMesh(new THREE.SphereGeometry(1, 12, 8), mat.clone(), Math.max(1, jointIdx.length)); scene.add(joints);
    bones.count = coreEdges.length; joints.count = jointIdx.length;
    // A bone's own segment runs from ITS joint to its child, so "most active leftHand" lights the fingers,
    // not the forearm that ends at the wrist. Side comes from the child end (chest→shoulder is the shoulder).
    const hot = sk.dominant, hasChild = new Set(coreEdges.map(([, p]) => p));
    coreEdges.forEach(([c, p], k) => {
      const s = mapped.get(c);
      const isHot = hot && (mapped.get(p) === hot || (s === hot && !hasChild.has(c)));
      bones.setColorAt(k, isHot ? COL.hot : COL[sideOf(s)]);
    });
    jointIdx.forEach((i, k) => { const s = mapped.get(i); joints.setColorAt(k, s && s === hot ? COL.hot : COL[sideOf(s)]); });
    const extraGeo = new THREE.BufferGeometry();
    extraGeo.setAttribute("position", new THREE.BufferAttribute(new Float32Array(Math.max(1, extraShort.length) * 6), 3));
    const extra = new THREE.LineSegments(extraGeo, new THREE.LineBasicMaterial({ color: 0x4a505b }));
    extra.frustumCulled = false; scene.add(extra);
    const grid = this.stage.floor(box, unit, center);
    const floorY = grid.position.y;
    const trail = new THREE.Line(new THREE.BufferGeometry().setFromPoints(path.map((p) => new THREE.Vector3(p.x, floorY + r * 0.2, p.z))),
                                 new THREE.LineBasicMaterial({ color: 0x8a6a3a }));
    scene.add(trail);
    const shadow = new THREE.Mesh(new THREE.CircleGeometry(r * 6, 24), new THREE.MeshBasicMaterial({ color: 0x000000, transparent: true, opacity: 0.45 }));
    shadow.rotation.x = -Math.PI / 2; scene.add(shadow);
    Object.assign(this, { mixer, skel, dur, peak, mapped, coreEdges, extraEdges: extraShort, jointIdx, pos, r, hipsIdx,
                          bones, joints, extra, trail, shadow, floorY });
    let travel = 0; for (let i = 1; i < path.length; i++) travel += Math.hypot(path[i].x - path[i - 1].x, path[i].z - path[i - 1].z);
    onInfo?.({ duration: dur, height, travel, mapped: mapped.size, dropped, hidden: extraEdges.length - extraShort.length });
    this.pose();
  }

  pose() {
    if (!this.mixer) return;
    const A = new THREE.Vector3(), B = new THREE.Vector3(), V = new THREE.Vector3(), Q = new THREE.Quaternion();
    const M = new THREE.Matrix4(), S = new THREE.Vector3(), UP = new THREE.Vector3(0, 1, 0);
    const radius = (i) => (FINGER.test(this.mapped.get(i) || "") ? 0.35 : 1);
    this.mixer.setTime(this.t); this.skel.updateMatrixWorld(true);
    this.coreEdges.forEach(([ci, pi], k) => {
      this.pos(pi, A); this.pos(ci, B);
      const len = V.subVectors(B, A).length();
      Q.setFromUnitVectors(UP, len > 1e-9 ? V.divideScalar(len) : UP);
      const rr = this.r * Math.min(radius(ci), radius(pi)) * 0.7;
      M.compose(A, Q, S.set(rr, len, rr)); this.bones.setMatrixAt(k, M);
    });
    this.bones.instanceMatrix.needsUpdate = true;
    this.jointIdx.forEach((i, k) => {
      this.pos(i, A);
      const s = this.mapped.get(i) === "head" ? this.r * 3.2 : this.r * radius(i) * 1.15;
      M.compose(A, Q.identity(), S.set(s, s, s)); this.joints.setMatrixAt(k, M);
    });
    this.joints.instanceMatrix.needsUpdate = true;
    const arr = this.extra.geometry.attributes.position.array;
    this.extraEdges.forEach(([ci, pi], k) => { this.pos(pi, A).toArray(arr, k * 6); this.pos(ci, B).toArray(arr, k * 6 + 3); });
    this.extra.geometry.attributes.position.needsUpdate = true;
    this.pos(this.hipsIdx, A); this.shadow.position.set(A.x, this.floorY + this.r * 0.1, A.z);
    if (this.follow) {
      const c = this.stage.controls, d = V.set(A.x, c.target.y, A.z).sub(c.target);
      c.target.add(d); this.stage.camera.position.add(d);
    }
    this.onTime?.(this.t, this.dur);
  }

  _tick(dt) {
    if (!this.mixer || !this.playing) return;
    this.t += dt * this.speed;
    if (this.t >= this.dur) {
      if (this.loop) { this.t %= this.dur || 1; this._sync(true); } else { this.t = this.dur; this.setPlaying(false); }
    }
    this._sync(false);
    this.pose();
  }

  // The voice follows the clip clock, never the reverse: one mp3 voices several clips and may be shorter
  // than this one, and the clip is what the timeline means.
  _sync(force) {
    const v = this.voice; if (!v || !v.src) return;
    v.playbackRate = this.speed;
    if (!this.playing) { v.pause(); return; }
    const d = isFinite(v.duration) ? v.duration : Infinity;
    if (this.t >= d) { if (!v.paused) v.pause(); return; }
    if (force || Math.abs(v.currentTime - this.t) > 0.15) v.currentTime = this.t;
    if (v.paused) v.play().catch(() => {});
  }

  setPlaying(p) { this.playing = p; this._sync(true); }
  seek(t) { this.t = Math.max(0, Math.min(t, this.dur || 0)); this.pose(); this._sync(true); }
  setSpeed(s) { this.speed = s; this._sync(true); }
  show({ extra, trail }) { if (this.extra) { this.extra.visible = extra; this.trail.visible = trail; } }
  dispose() { this.playing = false; this.voice?.pause(); this.stage.dispose(); }
}

// ------------------------------------------------------------------------------------------ thumbnails
// A model's or clip's grid picture, drawn by the same viewer as the detail panel in an off-screen box of a
// fixed pixel size, then handed back as a WEBP for the world server to keep (docs/specs/ops.md §7.4). Every
// thumbnail costs a WebGL context, created and released in turn: the page renders one at a time.
export const THUMB_W = 480, THUMB_H = 300;

export async function renderThumb(kind, { glbUrl, urlFor, splat, skeleton }) {
  const host = document.createElement("div");
  host.style.cssText = `position:fixed;left:-10000px;top:0;width:${THUMB_W}px;height:${THUMB_H}px;pointer-events:none`;
  document.body.appendChild(host);
  let v = null;
  try {
    if (kind === "animation") v = new ClipViewer(host, skeleton, urlFor, { pixelRatio: 1 });
    else if (splat) v = new SplatViewer(host, glbUrl, splat, urlFor, { still: true, pixelRatio: 1, variant: "40k" });
    else v = new ModelViewer(host, glbUrl, { still: true, pixelRatio: 1 });
    await v.ready;
    if (kind === "animation") { v.seek(v.peak); v.show({ extra: false, trail: true }); }   // hair and skirt tangle at this size
    // Spark sorts in a worker and draws the splats a few frames after they load.
    await frames(splat ? 45 : 2);
    return await v.stage.snapshot();
  } finally {
    v?.dispose();
    host.remove();
  }
}

const frames = (n) => new Promise((res) => { const f = () => (--n <= 0 ? res() : requestAnimationFrame(f)); requestAnimationFrame(f); });
