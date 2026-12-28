# Vendored client libraries

Loaded by `index.html` through its import map, so the ES modules here resolve `"three"` to A-Frame's copy.

| Path | What | Version | Licence |
|---|---|---|---|
| `spark/spark.module.min.js` | [Spark](https://sparkjs.dev), Gaussian-splat rendering for three.js (`SplatMesh`, `SplatSkinning`, `SparkRenderer`) | 2.4.0 (`@sparkjsdev/spark`) | MIT, `spark/LICENSE` |
| `three-addons/postprocessing/Pass.js` | three's `Pass.js` (`FullScreenQuad`), which Spark imports as `three/addons/postprocessing/Pass.js` | r184 (super-three 0.184.0, A-Frame 1.8's three) | MIT |
| `three-shim.js` | the `"three"` module: A-Frame's global THREE re-exported by name. Generated: `scripts/gen_three_shim.mjs` | r184 | — |

A-Frame itself still comes from the CDN (`aframe.io/releases/1.8.0`). Spark needs three ≥ r180, which is
why the client is on A-Frame 1.8. When A-Frame moves, regenerate the shim and replace `Pass.js` from the
same three revision.

When Spark moves, check `client/splat-avatar.js` `tightExtent`: it patches Spark's splat vertex shader at
the line `adjustedStdDev = maxStdDev;` (`tests/js/splat-avatar.test.js` fails if that line is gone).

The ops dashboard keeps its own copy of Spark (`conjure/ops/static/vendor/spark/`, same 2.4.0 file) with three r180.
Update both together.
