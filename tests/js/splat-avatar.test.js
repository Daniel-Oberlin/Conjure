// Splat avatars (`client/splat-avatar.js`), run with `node --test`: the skin-weight rounding Spark needs,
// and the half-float blend pass that keeps skin from posterising in the headset. Neither needs a GPU: the
// pass is checked for where it sends each render, against a renderer that records calls.

const { test } = require("node:test");
const assert = require("node:assert");
const THREE = require("three");

global.THREE = THREE;
global.window = { AFRAME: { components: {}, systems: {},
                            registerComponent(n, d) { this.components[n] = d; },
                            registerSystem(n, d) { this.systems[n] = d; } } };
global.AFRAME = global.window.AFRAME;
const { FloatBlend, writeSkin, stashIfMoved, tightExtent } = require("../../client/splat-avatar.js");

// ---- writeSkin ------------------------------------------------------------------------------------------

function skinBin(rows) {                        // rows: [[i0..i3], [w0..w3]]
  const n = rows.length, buf = new ArrayBuffer(n * 4 * 2 + n * 4 * 4);
  const idx = new Uint16Array(buf, 0, n * 4), w = new Float32Array(buf, n * 4 * 2, n * 4);
  rows.forEach(([i, ws], s) => { idx.set(i, s * 4); w.set(ws, s * 4); });
  return buf;
}

function unpack(sk, n) {
  const out = [];
  for (let s = 0; s < n; s++) {
    const slots = Array.from(sk.skinData.slice(s * 4, s * 4 + 4));
    out.push({ bones: slots.map((v) => v >> 8), weights: slots.map((v) => v & 255) });
  }
  return out;
}

test("every splat's four 8-bit weights sum to exactly 255", () => {
  // Thirds round to 85+85+85 = 255 anyway; these are the shapes that rounded one by one to 254 or 256.
  const rows = [
    [[1, 2, 3, 4], [0.333, 0.333, 0.334, 0]],
    [[5, 6, 0, 0], [0.5, 0.5, 0, 0]],
    [[7, 8, 9, 10], [0.2, 0.2, 0.3, 0.3]],
    [[11, 12, 13, 14], [0.1251, 0.1251, 0.3749, 0.3749]],
    [[54, 0, 0, 0], [0.9999, 0.00005, 0.00005, 0]],
  ];
  const n = rows.length, sk = { skinData: new Uint16Array(n * 4), skinTexture: {} };
  writeSkin(sk, skinBin(rows), n);
  const got = unpack(sk, n);
  got.forEach((g, s) => {
    assert.equal(g.weights.reduce((a, b) => a + b, 0), 255, `splat ${s}: ${g.weights}`);
    assert.deepEqual(g.bones, rows[s][0], "bone index in the high byte");
  });
  assert.equal(sk.skinTexture.needsUpdate, true);
});

test("unnormalised or empty weights still give 255: no splat scales its posed position", () => {
  const rows = [[[3, 4, 0, 0], [2, 2, 0, 0]], [[9, 0, 0, 0], [0, 0, 0, 0]], [[1, 2, 0, 0], [-0.1, 1, 0, 0]]];
  const sk = { skinData: new Uint16Array(12), skinTexture: {} };
  writeSkin(sk, skinBin(rows), 3);
  const got = unpack(sk, 3);
  assert.equal(got[0].weights[0] + got[0].weights[1], 255, "2 and 2 share 255 between them");
  assert.ok(Math.abs(got[0].weights[0] - got[0].weights[1]) <= 1);
  assert.deepEqual(got[1].weights, [255, 0, 0, 0], "no weights: all on the first slot's bone");
  assert.deepEqual(got[2].weights, [0, 255, 0, 0], "a negative weight counts as zero");
});

// ---- FloatBlend -----------------------------------------------------------------------------------------

// Records what the pass asks of the renderer: which target each render lands in, and with XR on or off.
function fakeRenderer({ presenting = true, target = null } = {}) {
  const calls = [];
  const r = {
    calls, current: target,
    xr: { isPresenting: presenting, enabled: true },
    getRenderTarget() { return this.current; },
    setRenderTarget(t) { this.current = t; calls.push(["target", t && t.label]); },
    setViewport() {}, setScissorTest() {},
    clearColor: 0x1a2233, clearAlpha: 1,
    getClearColor(c) { return c.set(this.clearColor); }, getClearAlpha() { return this.clearAlpha; },
    setClearColor(c, a) { this.clearColor = typeof c === "number" ? c : c.getHex(); this.clearAlpha = a; },
    clear() { calls.push(["clear", this.current && this.current.label, this.clearColor, this.clearAlpha]); },
    render(scene, camera) { calls.push(["render", scene.label || "quad", this.current && this.current.label, this.xr.enabled]); },
  };
  return r;
}

function xrTarget(w = 3664, h = 1920, extra = {}) {
  return Object.assign({ label: "xr", width: w, height: h, isXRRenderTarget: true, samples: 0 }, extra);
}

const scene = { label: "scene" }, camera = {};

test("outside XR the frame renders straight through, untouched", () => {
  const r = fakeRenderer({ presenting: false });
  const fb = new FloatBlend(r);
  fb.render(scene, camera);
  assert.deepEqual(r.calls, [["render", "scene", undefined, true]]);
  assert.equal(fb.used, false);
  assert.equal(fb.rt, null, "no buffer allocated");
});

test("in XR the scene blends in the float buffer, then one copy lands in the headset's target", () => {
  const xr = xrTarget();
  const r = fakeRenderer({ target: xr });
  const fb = new FloatBlend(r);
  fb.render(scene, camera);
  const renders = r.calls.filter((c) => c[0] === "render");
  assert.equal(renders.length, 2);
  assert.deepEqual(renders[0].slice(0, 2), ["render", "scene"]);
  assert.equal(renders[0][3], true, "the scene renders in stereo");
  assert.notEqual(r.calls[0][1], "xr", "…into the float buffer, not the headset's");
  assert.deepEqual(renders[1], ["render", "quad", "xr", false], "the copy: headset target, XR off");
  assert.equal(r.xr.enabled, true, "XR back on after the copy");
  assert.equal(r.current, xr, "the headset's target is left bound, as A-Frame expects");
  assert.equal(fb.used, true);
  assert.equal(fb.mat.uniforms.tex.value, fb.rt.texture);
});

test("the float buffer matches the headset target and is marked so Spark blends in sRGB", () => {
  const r = fakeRenderer({ target: xrTarget(2000, 1000, { samples: 4 }) });
  const fb = new FloatBlend(r);
  fb.render(scene, camera);
  const rt = fb.rt;
  assert.equal(rt.texture.type, THREE.HalfFloatType);
  assert.equal(rt.texture.colorSpace, THREE.SRGBColorSpace);
  assert.equal(rt.isXRRenderTarget, true);
  assert.deepEqual([rt.width, rt.height, rt.samples], [2000, 1000, 4]);
  fb.render(scene, camera);
  assert.equal(fb.rt, rt, "same size next frame: the same buffer");
  r.current = xrTarget(1000, 500);
  fb.render(scene, camera);
  assert.notEqual(fb.rt, rt, "a new size (framebuffer scale changed): a new buffer");
  assert.equal(fb.rt.width, 1000);
});

test("off, multiview, or a non-XR target in XR: straight through", () => {
  for (const [why, target, enabled] of [
    ["disabled", xrTarget(), false],
    ["multiview", xrTarget(100, 100, { multiview: true }), true],
    ["another render target", { label: "env", width: 64, height: 64 }, true],
    ["no target", null, true],
  ]) {
    const r = fakeRenderer({ target });
    const fb = new FloatBlend(r);
    fb.enabled = enabled;
    fb.render(scene, camera);
    assert.equal(r.calls.filter((c) => c[0] === "render").length, 1, why);
    assert.equal(fb.used, false, why);
  }
});

test("XR is switched back on even if the copy throws", () => {
  const r = fakeRenderer({ target: xrTarget() });
  const fb = new FloatBlend(r);
  const orig = r.render;
  r.render = function (s, c) { if (!s.label) throw new Error("lost context"); return orig.call(this, s, c); };
  assert.throws(() => fb.render(scene, camera), /lost context/);
  assert.equal(r.xr.enabled, true);
});

test("the pass can be handed the renderer's original render (the scene hook does)", () => {
  const r = fakeRenderer({ target: xrTarget() });
  const orig = r.render, seen = [];
  r.render = () => { throw new Error("the wrapper must not be re-entered"); };
  const fb = new FloatBlend(r);
  fb.render(scene, camera, function (s, c) { seen.push(s.label || "quad"); return orig.call(this, s, c); });
  assert.deepEqual(seen, ["scene", "quad"]);
});

test("the float buffer is cleared to transparent every frame, whatever three's own clear does", () => {
  // three skips its clear while XR depth sensing is on; an uncleared buffer keeps every past frame.
  const xr = xrTarget();
  const r = fakeRenderer({ target: xr });
  const fb = new FloatBlend(r);
  fb.render(scene, camera);
  fb.render(scene, camera);
  const seq = r.calls.filter((c) => c[0] === "clear" || (c[0] === "render" && c[1] === "scene"));
  assert.deepEqual(seq.map((c) => c[0]), ["clear", "render", "clear", "render"], "a clear before each scene render");
  const clear = seq[0];
  assert.notEqual(clear[1], "xr", "the float buffer is what gets cleared");
  assert.equal(clear[2], 0x000000);
  assert.equal(clear[3], 0, "to transparent, so passthrough shows where nothing draws");
  assert.equal(r.clearColor, 0x1a2233, "the renderer's own clear colour is put back");
  assert.equal(r.clearAlpha, 1);
});

test("a still bone is not re-sent: Spark re-skins and re-sorts every splat when told bones changed", () => {
  const stash = new Float32Array(2 * 16);
  const a = new THREE.Matrix4().makeRotationY(0.3).setPosition(0.1, 1.2, 0).elements;
  const b = new THREE.Matrix4().makeTranslation(0, 0.5, 0).elements;
  assert.equal(stashIfMoved(stash, 0, a), true, "the first frame always counts");
  assert.equal(stashIfMoved(stash, 1, b), true);
  assert.equal(stashIfMoved(stash, 0, a.slice()), false, "same matrix next frame: nothing to send");
  assert.equal(stashIfMoved(stash, 1, b.slice()), false);
  const a2 = a.slice(); a2[13] += 0.001;
  assert.equal(stashIfMoved(stash, 0, a2), true, "a millimetre is a move");
  assert.equal(stashIfMoved(stash, 0, a2.slice()), false, "and is remembered");
});

// ---- tightExtent ----------------------------------------------------------------------------------------

const fs = require("node:fs");
const path = require("node:path");

test("each splat's quad ends where its Gaussian falls below minAlpha, and the program is cached apart", () => {
  const mat = { vertexShader: "void main() {\n    adjustedStdDev = maxStdDev;\n}", needsUpdate: false };
  assert.strictEqual(tightExtent(mat), true);
  assert.strictEqual(mat.needsUpdate, true);
  const shader = { vertexShader: mat.vertexShader };
  mat.onBeforeCompile(shader);
  assert.match(shader.vertexShader, /adjustedStdDev = min\(maxStdDev, sqrt\(max\(0\.0, 2\.0 \* log\(rgba\.a \/ minAlpha\)\)\)\)/);
  assert.match(mat.customProgramCacheKey(), /tight-extent/);
  // r² = 2·ln(α/minAlpha): at that radius the fragment shader's α·exp(-r²/2) is exactly minAlpha.
  const minAlpha = 1 / 255, a = 0.05, r2 = 2 * Math.log(a / minAlpha);
  assert.ok(Math.abs(a * Math.exp(-0.5 * r2) - minAlpha) < 1e-12);
});

test("a shader without the line it hangs on is left alone", () => {
  const mat = { vertexShader: "void main() {}", needsUpdate: false };
  assert.strictEqual(tightExtent(mat), false);
  assert.strictEqual(mat.onBeforeCompile, undefined);
  assert.strictEqual(mat.needsUpdate, false);
});

test("the vendored Spark still has the line the extent patch hangs on", () => {
  const src = fs.readFileSync(path.join(__dirname, "../../client/vendor/spark/spark.module.min.js"), "utf8");
  assert.ok(src.includes("adjustedStdDev = maxStdDev;"), "Spark upgrade: re-find the splat extent in its vertex shader");
});
