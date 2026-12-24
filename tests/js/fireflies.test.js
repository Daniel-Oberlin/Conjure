// fireflies is tier A: every client computes the same swarm from (shared clock, seed, config) with no sync.
// dynamics/fireflies/vectors.json is the reference those clients are held to; this pins the web module to it
// (a native port's tests read the same file).
const { test } = require("node:test");
const assert = require("node:assert");
const S = require("../../dynamics/fireflies/fireflies.js");
const V = require("../../dynamics/fireflies/vectors.json");

test("the swarm matches the shared vectors, case by case", () => {
  for (const c of V.cases) {
    const P = S.params(c.config);
    for (const at of c.at) {
      const got = S.positions(P, c.config, at.t);
      assert.strictEqual(got.length, at.positions.length);
      got.forEach((v, i) => assert.ok(Math.abs(v - at.positions[i]) < 1e-12, `seed ${c.config.seed} t ${at.t} [${i}]`));
    }
  }
});

test("the seed is hashed exactly, past where a double product would round", () => {
  // 4,000,001 × 2654435761 is odd and needs 54 bits: a plain multiply rounds it, Math.imul does not.
  const exact = Number((4000001n * 2654435761n) & 0xffffffffn);
  const viaImul = Math.imul(4000001, 2654435761 | 0) >>> 0;
  assert.strictEqual(viaImul, exact);
  assert.notStrictEqual((4000001 * 2654435761) >>> 0, exact);
});

test("count and seed parse as A-Frame's int does (truncating)", () => {
  const base = { radius: 1, height: 1, drift: 0.2, speed: 1 };
  assert.strictEqual(S.params({ ...base, count: 2.6, seed: 1 }).length, 2);
  assert.deepStrictEqual(S.params({ ...base, count: 2, seed: 7.9 }), S.params({ ...base, count: 2, seed: 7 }));
});
