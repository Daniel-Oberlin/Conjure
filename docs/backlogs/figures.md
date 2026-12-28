# Figures — rigged humanoid models — backlog

Unfinished work and design for **figures**: rigged humanoid models brought in from Blender and other
sources, placed in a world, dressed, posed, and eventually animated and touchable.

**What is built now lives in [`docs/specs/figures.md`](../specs/figures.md)** — import and extraction,
the discovery layers and the validator, the anatomical frame and joint limits, life-size placement, the
`figure` component, and the Blender conversion pass. This document keeps the design reasoning, the
measurements, the dead ends and everything still unbuilt.

This spans two existing subsystems and is deliberately kept whole rather than split between them, because
the design rationale is the expensive part and it does not survive being cut in half:

- the **import half** touches [`backlogs/library.md`](./library.md) — conversion, catalog `attributes`,
  licence capture
- the **runtime half** touches [`backlogs/dynamics.md`](./dynamics.md) and
  [`specs/dynamics.md`](../specs/dynamics.md) — a new module, the sync tiers — and
  [`specs/input.md`](../specs/input.md) for `ConjurePointers`

Rejected alternatives and consequential forks belong in [`docs/decisions.md`](../decisions.md) once they
are settled.

---

## `tests/test_compose.py` is flaky — roughly 2 runs in 5, and it moves

Measured 2026-09-23. It is the **module**, not one assertion: repeated runs fail
on different tests, and `test_compose.py` on its own fails about two runs in five
with nothing else in the process.

Seen so far:

- `test_a_prop_on_her_hand_goes_with_her` — `KeyError: 'MainModelTeacher'`, the
  key absent entirely rather than holding the wrong value
- `test_a_lifted_figure_takes_the_wrapper_that_places_her`

A key that is sometimes missing altogether points at iteration order deciding a
name — a dict or set walked in whatever order it comes out in, with the first or
last writer winning.

Worth fixing above its apparent size. A flaky test is worse than a failing one:
it trains everyone to re-run rather than read. It has already cost time twice
here, once looking like a one-line logging change had broken compose, and once
during a rooms fix where the only real question was whether the suite was green.

## Splat avatars — open after the first cut (2026-12-19)

Built: [`specs/figures.md §9a`](../specs/figures.md). Proven in desktop Chrome only (Spark under A-Frame
1.8, a retargeted Conjure clip playing on the dress avatar). Not yet run in the headset.

- **The A-Frame 1.5 → 1.8 upgrade needs a headset pass.** The page loads clean and every component
  registers, but what only the Quest exercises is untested: hand tracking and `hand-rig`, plane and mesh
  detection, anchors, controllers (`oculus-touch-controls` is now an alias of `meta-touch-controls`),
  foveation, occlusion's depth pre-pass. Lights were scaled by π for three r165's physical units;
  compare a lit model against main. `setupARButton` (conjure-client.js) exists because A-Frame 1.4–1.6
  didn't render its own Enter AR button on the Quest. 1.8 may draw one beside ours, and entering through
  it would skip `voice-link`'s hold for the mic prompt. If it shows, hide A-Frame's (`vr-mode-ui`).
- **The float blend buffer smeared on its first headset run (2026-12-21), fixed but not re-run.** Placing an
  avatar left every past frame in the buffer: trails, and blue outlines filling the view. The cause was
  `depth-sensing` in the page's optional features. On three r184, an active depth-sensing session makes
  three skip its own clear (`_renderBackground = false`). It also draws the sensor's depth under the
  scene, which is what put interference patterns on the walls before any avatar was placed. The page no
  longer asks for depth sensing, and `FloatBlend` clears its buffer itself.
- **The float blend buffer is ported but not yet run in the headset.** `FloatBlend` in `splat-avatar.js`
  (splat-lab's `src/blendbuffer.js`) blends in half floats and copies once. Its routing is unit-tested,
  and on the desktop it stays out of the way (no XR, so it renders straight through). Things to check
  on the Quest: skin smooth with it, blotchy with `?splatblend=off`; lit meshes and text unchanged
  through the copy (sRGB marking); passthrough alpha and `?occlusion=` holes intact. Costs to measure:
  the extra full-screen pass, and a 16-bit buffer the size of the eye buffers (~56 MB at 3664×1920),
  allocated only while an avatar is in the world. Not copied: **depth**. The headset's layer gets a
  cleared depth buffer while the pass is on. If the Quest browser reprojects with submitted depth,
  walking past things may look worse with an avatar present. The copy can write `gl_FragDepth` from a depth texture if so.
  Multiview targets skip the pass (A-Frame's `multiviewStereo` is off here).
- **Frame rate.** splat-lab measured 30–40 fps for one avatar close up, alone. Conjure draws a room as
  well. The levers splat-lab found: the variant (`?splat=80k|40k`), render scale, Spark's
  `maxPixelRadius` and `maxStdDev`. None are exposed here yet, and there is no per-device default.
- **No jaw for voiced clips.** Conjure's humanoid map has no jaw, so a retarget drops it. splat-lab carries
  it separately (`conjure_clips.py` `jaw_track`). The avatar's map names `jaw`, so a retarget that kept it
  would move her mouth.
- **The face, eyes and secondary bones.** SMPL-X has jaw and eyes only, so no blinks or lips, and the
  clips' skirt and hair chains have nothing to drive. Avatar Studio (pop-os, `~/Development/avatar-studio`)
  now exports a procedural face rig beside each avatar (`face*.bin/json`: blinks, gaze, smile, jaw). The
  importer ignores those files today; they are the obvious source if splat faces are ever driven here.
- **Avatars come straight from Avatar Studio** (agreed 2026-12-20): a pull. Conjure's
  importer lists and downloads finished avatars from pop-os (`~/Development/avatar-studio`, `export/<name>/`,
  listed in `viewer/avatars.json`) over HTTP on the tailnet, with no ssh:
  `python -m conjure.splat_avatar --from pop-os [name]`. You pick the avatar; nothing runs automatically,
  since avatars get hand fixes after the build. Flagged avatars are refused without an explicit flag and are
  always private. Every avatar is non-commercial only (LHM++ and Depth-Anything-V2-Large are
  CC-BY-NC-4.0). The Conjure side is built (`--from`, tested against a stand-in server); the pop-os
  allow-list server (`avatar_gen/serve_avatars.py`, tailnet serve on :8443) is not up yet, so the real
  pull has not been run.
- **Ray hits.** Spark's `SplatMesh` raycasts splat by splat. Nothing here has measured what the
  controller beams cost against 160k splats, or whether grab picks her by her box as for other figures.
- **Real people's avatars are guarded, but only on the paths that were found** (2026-12-21). On the first
  headset run, a flagged avatar was placed in a public world, and public-uses-public PUBLISHED it. Then
  a request to remove it was answered without a tool call, so it stayed in the world. It was removed and set
  private by hand. Since then, `attributes.real_person` (set at import: `--from` passes Avatar Studio's
  flag; local folders take `--real-person`) means:
  - `place_cached_asset` refuses her in a public world;
  - both visibility routes refuse to make a world holding her public;
  - `_ensure_referenced_public` and `_publish_world_assets` skip her.

  Not covered: other paths that copy an entity or its asset reference (world copy or merge, visiting
  another user's session). Sweep those before anyone else uses this server.
- **The JS test covers the weight rounding and the blend pass only** (`tests/js/splat-avatar.test.js`).
  The rest maths (rest from `boneInverses`, M_j per frame) is still checked by eye. It needs Spark stubbed
  out of the dynamic import.

## Open — seen in the headset, not reproducible from files

### ~~Clip playback has not been run on a headset yet~~ (2026-09-13) — RUN 2026-10-02

**The body moves, and she blinks.** See *Device run 2026-10-02* below, and
[`specs/figures.md`](../specs/figures.md) §8b. What remains open from the list underneath is the
GENUINE-locomotion case (a clip that walks rather than sways) and `1_idle_speaking`'s missing audio.
The rest of this section is kept because its reasoning is what the run tested.

§8b landed with its endpoints smoke-tested against the real catalog — `jane_export`, `Teacher_v1` and
`office-babe` each resolve `10_action` to their own clip, with the right voice, and the cross-rig
refusal and its `force` override both behave. What that does NOT establish is the part only a headset
can answer: whether the bodies move correctly.

Specifically unverified:

- **Does the skeleton actually move?** Binding is by node name and the name match is 222/222 on three
  figures, but a match is not motion — a clip authored against a different bind pose can resolve every
  channel and still fold a figure up.
- ~~**Root motion.**~~ Found on device 2026-09-14 and fixed: an animating position track is re-based
  onto the model's rest, so a clip keeps its movement and loses the address it was captured at. What
  is still untested is whether a clip with GENUINE locomotion — walking, not swaying — now walks in
  place, which is the correct behaviour for a placed figure but has not been seen.
- **Does the voice actually start?** Autoplay is refused without a gesture and the fallback listens for
  a `click`, which is not the event an immersive session produces. If the voice never arrives on a
  Quest, the gesture hook is the first place to look.
- **Two headsets on the same frame.** The shared-clock seek is the whole sync design and has been
  exercised by exactly one client — none.

### Nothing plays the teacher's `Blink.glb`, so her eyes are still shut

Now a gap with a mechanism rather than one without. Her build ships a `Blink.glb` animating 189 targets
including the eyelid bones and the site opens her eyes by playing it; `play_clip` can play it, but
nothing does so at placement. The fix is a decision — which clip, if any, a figure should idle on when
it arrives — not new machinery.


### A Character Creator figure does not kneel in the client, and does everywhere else

Asked to kneel, Alice (Reallusion `CC_Base_*`) tilts forward a few degrees and stays standing. The
teacher (Rigify `DEF-*`) kneels correctly from the same tool, in the same world, on the same day.

**Everything checkable from the files is identical or correct:**

- the pose applies server-side to the same eleven bones on both
- her rebuilt GLB with the pose baked in and rendered in BLENDER kneels perfectly — thighs vertical,
  shins folded back, foot behind
- re-grounding computes a 0.409 m drop for her against 0.483 m for the teacher
- both carry 22 mapped bones, 22 anatomical frames, and the same joint limits
- no duplicate node names, no follow-bone constraints, and the client's name-variant lookup is a no-op
  on `CC_Base_*` names

**One real difference, disproved as the cause.** Her `CC_Base_L_Thigh` and `CC_Base_L_Calf` deform no
vertices directly — all the weight is on twist children. But those children are children, and they
move: `CC_Base_L_CalfTwist02` travels 0.314 m when she kneels.

**What that leaves:** the client. She has FIFTEEN skinned meshes with fifteen skeletons where the
teacher has seven meshes; it is the only structural difference left. The symptom — five degrees of
spine and nothing from the legs — says the spine bone resolved and the leg bones did not, or their
skeletons did not update.

**The diagnostic that would settle it,** which needs a headset or browser session: place her, kneel
her, then read the entity's `figure` component and whether her hips visibly drop. Hips dropping with
straight legs is skinning; nothing moving but the feet is the bone lookup.

## Small, open, and not blockers — carried over when the figures plan dissolved

Each of these was seen and deliberately left, 2026-09-12 to 09-16.

- **Per-model arm clearance.** Akari's 18 cm torso already fails `clears` on `kneel` and `stand`. It
  predates the plan that recorded it and bites harder across twenty bodies than it did across two.
- **A half-mapped figure validates clean.** `REQUIRED_BONES` names no hands and no feet, so four
  unmapped core bones drew no complaint on Blondie or Bianca. Worth a rule; the map is still usable, so
  the rule should warn rather than reject.
- **~~Blondie's and Bianca's clips have no rig signature~~ — fixed in code 2026-12-28 (`RIG_SIG_REV` 4,
  `figures.md`).** 21 clips (13 + 8) lay down in their stored rest pose, so `validate()` refused their map and
  their signature was empty. A clip is now fingerprinted from its names. The live catalog needs
  `conjure-ctl refresh-models` to write the 21 signatures (snapshot taken first:
  `library.db.pre-clipsig-20261228-080628`). Three more clips carry no usable bone names and stay unmatched.
- **Retargeted clips with an empty signature — probably cleared by an earlier refresh, not verified.** Before
  rev 4 `_refresh_clip_sig` re-derived retargeted clips from bytes that fingerprint to nothing, and 15 store
  `""` (e.g. `2_idle (c6e3c61972)`); their target is in the label suffix. Using one should re-run the
  retarget and write the signature back onto the same content-addressed row — expected from the code, not
  yet watched happen.
- **`Steve` measures 2.53 m tall.** Noticed while writing figure descriptions and not chased. Either a
  blocky character genuinely is that tall or a unit is wrong; `height_m` feeds life-size placement, so
  it is worth one look.

## Left open by phase 5, 2026-09-16 — retargeting shipped, these did not

The law and its measurements are in [`specs/figures.md`](../specs/figures.md) §8c. What follows is what
was deliberately not done, each with the measurement that says how much it matters.

### Faces — driving one SHIPPED 2026-09-16; retargeting one still has nothing to build on

**Driving is built**, as [`specs/figures.md`](../specs/figures.md) §8d: `conjure/expressions.py`, the
`figure-face` component, `POST /figure/expression` and `set_expression`. A semantic vocabulary —
`smile`, `blink`, `look_left`, and five visemes — resolved per expression rig into whatever that
figure's author called it. Two of 38 rigged figures can use it, which is a fact about the corpus.

The tables are verified geometrically, which is the part worth knowing about: a morph target carries
position deltas, so `check_regions` (brow above eye above mouth) and `check_directions` (a shape moves
the mesh the way its name says) are measurements rather than assertions. §8d has the numbers and the
three defects they caught — including a **vacuous pass** where Alice's whole face measured as empty
because sparse accessors were read as zero vertices, and the check reported OK on no data.

**Retargeting still should wait, and for the reason originally given.** A bone retarget maps through a
shared skeleton with geometry to check it against; carrying a PERFORMANCE between two morph vocabularies
has names and nothing else, and `Fcl_ALL_Joy` is not `Brow_Raise_Inner_L` in any sense a measurement can
establish. Note what the geometric checks do and do not buy here: they verify that a target is where and
what its name claims *on its own rig*, which is enough to justify a table from a semantic name to an
author's label. They say nothing about whether two authors' labels mean the same thing.

**The captures hold no MORPH performance to carry — but they do hold a bone one, and it is stranded.**
Measured 2026-09-16: 249 of 543 clips drive morph weights and **not one drives a facial target**; those
channels are `Dress` and `Body`, and a clip GLB has no meshes so the weights carry no names at all.

But these captures use a **Rigify facial rig**, and the performance is on its bones. `pc_blink` spends
83° on `DEF-lid.T.L`/`.R` and its top six movers are all eyelids; `1_idle_speaking` puts **74.9% of its
motion into `DEF-jaw_master`** — that is lip sync, recorded, on disk, today. 29 clips have a facial name.

So the retargeting question is no longer "author or retarget" — it is **which representation**:

- A morph retarget still has names and nothing else, and should still wait.
- ~~A BONE retarget of a facial clip is the machinery of §8c…~~ **Built 2026-09-16 as §8e**, though not
  the way that sentence assumed: the law cannot square a facial bone up, because most of them are
  leaves with no direction to square against. They are carried as a local delta, gated per bone on how
  far the two rigs rest them apart.

  **What it does not reach is a face across a NAMING FAMILY**, and that is now the whole of the
  remaining problem. Daz spells an eyelid `eyelidUpper.L`, Character Creator `lEyelidUpper`, Rigify
  `DEF-lid.T.L`. Grace, Trish, Yuffie, Alice, Blondie and Saka therefore receive nothing.

  A name map across the three families is the obvious next move and is **harder than it looks for a
  specific reason**: the thing that makes §8e safe is a measured rest agreement, and across two
  different rig builds the rests disagree by construction. The gate that justifies the carry would
  refuse the mapping. Something else would have to justify it — the geometry of the mesh the bone
  moves, most likely, which is the measurement `expressions.check_regions` already makes for morphs.
- Meanwhile these clips DO play natively: `pc_blink` matches 16 figures by rig signature, so `play_clip`
  offers it on every capture from that site already.

**A facial name is not evidence of a facial performance.** `clip_activity` measures angular TRAVEL, so a
two-keyframe clip holding an expression reads as motionless — `pc_mouth_opened` has 3° of travel and
sits 16° off rest. And `pc_squint` is a genuine no-op at 0.13° from rest, despite its name.

Open, and small:

- **Nothing blinks on its own, and for Saka and Alice a timer is the only answer.** A face holds
  whatever it was last set to, so a figure given `blink: 1` stays with her eyes shut. The 16 capture
  figures do not need this — 519 of 543 clips rotate their eyelids, so they blink whenever a clip
  plays (§8e). Saka and Alice are the opposite case: morph faces with **no morph performance anywhere
  in the corpus**, so nothing will ever blink them. That makes an idle timer right for exactly those
  two, and pointless for everyone else.

  Deliberately not built before the face work is seen on a headset: a timer over a broken driver just
  automates the fault. See [`plans/test-clips-and-faces.md`](../plans/test-clips-and-faces.md) §2.

  **Scope it by "is anything driving this face", not by which figure.** A capture figure blinks while a
  clip plays and stops the moment it is stopped, so the rule is per-moment rather than per-rig: blink
  when nothing else is moving the eyelids. That also settles the composition question — the timer must
  yield to a clip rather than fight it.

  **The interval needs variation or it reads as a metronome.** A human at rest blinks every 3–5 s with
  wide spread, and a closure lasts 100–150 ms, not a frame. A fixed period is the thing people notice;
  jittering it is one line and most of the realism. Occasional doubles are a nice-to-have.

  **Two mechanisms, and the bone one has to be derived rather than authored.** Saka and Alice blink by
  morph weight, which `figure-face` already writes. The 16 capture figures have no blink morph and
  blink with `DEF-lid.*` BONES — so a bone blink needs the closed pose, and the honest source for it is
  the recorded performance: `pc_blink`'s most-closed frame is a measured 26.4° delta per lid bone.
  Extracting a blink pose per rig from a clip we already have beats authoring one against a rig we
  cannot see.

### Eye contact — aiming the eyes at the wearer

**Planned: [`plans/gaze-and-blink.md`](../plans/gaze-and-blink.md).** The measurement says it is far
more tractable than the facial retarget. Every rig
in the corpus has eye bones:

| figure | eye bones | in the humanoid map? | look morphs |
|---|---|---|---|
| Saka (VRM) | `J_Adj_L_FaceEye`, `J_Adj_R_FaceEye` | **yes — `leftEye`/`rightEye`, stated by the file** | 0 |
| Alice (CC) | `CC_Base_L_Eye`, `CC_Base_R_Eye` | no | **8** (`Eye_L_Look_Up` …) |
| Barbie, office-babe (Rigify) | `DEF-eye.L/R`, `DEF-eye_master.L/R` | no | 0 |
| Grace (Daz) | `eye.L/R` | no | 0 |

**The reason this is not blocked by what blocks §8e:** gaze is an **`aim`**, not a delta. §8e has to
carry a rotation between two rigs and therefore depends on their rest frames agreeing — which is why
it refuses Eve and cannot cross a naming family. Aiming a bone at a world-space point needs no such
agreement: `figures.compose_frame` already resolves "point this bone there" from whatever rest a rig
happens to have, and that is the whole of `aim`'s existing job. Four naming families is then a
discovery-layer-1 table, which is the cheap kind.

So the work is roughly:

1. `leftEye`/`rightEye` into the bone vocabulary, with a convention entry per family. **Saka needs
   none of this** — VRM states them, so she is already mapped and could be aimed today.
2. A client component that aims both eyes at the active camera each frame. It must run AFTER the mixer,
   because a clip drives eye bones too — `1_idle_speaking` puts 42.7° of travel into `CC_Base_R_Eye` —
   and gaze should win while it is on.
3. **Clamp hard, and this is the part that decides whether it looks alive or possessed.** Human eyes
   reach ~30–35° off centre; past that a head turn does the rest. Unclamped eye aim at a wearer walking
   behind the figure is the classic uncanny failure, and worse than no gaze at all.
4. Alice's eight look morphs are a second route for her specifically, and a useful cross-check: two
   mechanisms on one figure should agree about where she is looking.

Open questions worth settling before building: whether the head should follow past the clamp (probably,
slowly), and whether gaze should break occasionally — a figure that never looks away is also wrong.
- **Nothing drives visemes from speech.** The five mouth shapes exist and the voice path exists; nothing
  connects them.
- **`squint` on VRM is `Fcl_EYE_Joy`** — the narrowed-eye shape, whatever it happens to be named after.
  Right by geometry, odd by name, and worth re-checking if that rig ever gains a second figure.

### A bone map that is not a CHAIN, and one rig where the fingers cannot be fixed

`validate()` checks geometry and never whether a bone is actually UNDER its humanoid parent, so a map can
pass every check and still name bones from different branches of a control rig. **6 of 28 maps break**;
`Rig.chain_breaks()` finds them and the retarget reports them, separately for the body and the fingers
because a broken torso is the performance and a broken finger is cosmetic.

Two cases, and they want different fixes:

- **Eve's inferred map** puts `hips` on `ORG-spine` and `spine` on `chest`, so rotating her hips cannot
  move her spine. That is a discovery defect and `validate()` could catch it — the check is "walk from
  child to root and expect to meet the parent", which `chain_breaks()` already implements.
- **Grace's fingers are not fixable from here.** Her three FK finger joints export as SIBLINGS under one
  palm bone, because what chained them in Blender was a constraint and a GLB carries none, and she has no
  `DEF-` finger chain to prefer instead. Each joint still reaches its correct absolute orientation; a
  bend cannot carry onward. Her fingertip measures 0.0° of swing where Alice's native is 3.8°. This is
  her file, and the only fix is a better export.

### The parts vocabulary is one dialect

`parts.json` classifies by mesh name against a vocabulary measured on one site's captures. It is
revision 2 and it works there; a second origin will need a second dialect, and the failure mode is
silent — an unclassified mesh is simply never offered as clothing. `parts_unclassified` records them, so
the size of the problem is already queryable per figure.

## Why this is not just "place a model"

`.glb` import already works end to end. `ModelImporter` (`conjure/importer.py:120`) sniffs the glTF magic
bytes and records bbox + tri count; `_model_entity_op` (`conjure/server.py:1043`) emits a plain
`components: {"gltf-model": "/assets/<id>"}` entity with auto-scaling, a `grounded`/`free` placement mode,
and a plane-relative anchor. **A Blender-exported human loads and renders today.**

So the first slice is a *measurement*, not a build. What is genuinely new begins after that, and it all
reduces to one thing:

> Everything past "place it" — outfits, poses, dance, walk, touch — is **"name a part of the model and do
> something to it."** A chair has no parts worth naming. A human does, and the whole feature stands or
> falls on whether *"left upper arm"* means the same thing across two models from two different sites.

**The vocabulary is the product.** The import pipeline exists to manufacture it. That framing is what
puts most of the weight on import rather than on the runtime, which is the opposite of where it first
looks like it should sit.

### Four things that break for humans specifically

| | Symptom | Cause |
|---|---|---|
| **Scale is semantically wrong** | a child, an adult and a giant all arrive the same height | `TARGET_SIZE_M = 1.8` fits the *largest dimension* to 1.8 m (`server.py:589`). For props that normalization is a feature; for people it erases the one dimension that carries meaning. Humans want **life size**, or normalization to a stated height. |
| **Facing is semantic** | "have her look at me" is a real request within ten minutes | already a recorded scar — a GLB character at rotation `[0,0,0]` faces **+Z** while session forward is **−Z** ([`backlogs/spaces-geometry.md`](./spaces-geometry.md), *§ facing*). Cosmetic for a prop; meaningful for a person. |
| **The bounding box goes stale** | the selection box no longer matches the silhouette | `_normalize` sits the bbox base at `pos.y`, and `grab`'s `_boxPick` uses `Box3.setFromObject`. Both read the **bind pose**. Once a clip plays, the drawn box and the visible figure diverge. Expected to be visible but tolerable — needs a look. |
| **Skinned-mesh raycasting is unverified** | can you grab a dancing figure by the shoulder, or only by where its shoulder used to be? | `grab`'s `_pick` raycasts meshes exactly. Whether `SkinnedMesh.raycast` in A-Frame 1.5's bundled three accounts for the current skinned pose or only the bind pose is version-dependent enough not to assert. **A device check, not a design question.** |

---

## Decided (2026-09-01, with Daniel)

| Question | Decision |
|---|---|
| Import `.blend` directly? | **No** — impossible. Convert first (below). |
| Conversion vs. import | **Separate steps.** Conversion needs Blender; import needs only a GLB. |
| Model sources | Downloads from various sites, **Open3DLAB** first. So: only *existing, commonly adopted* conventions may be assumed — and often none will apply. |
| Rig convention | **Flexible / discovered per model**, not mandated. |
| Import cost budget | **Generous.** Never bulk; significant time and money per model is acceptable. |
| LLM / multimodal in the loop | **Yes** — at import time. See the pipeline below. |
| Figures are… | **puppets first, personas later** ([`vision.md`](../vision.md) § personas). |
| Concurrent figures | **1 typical, 3 maximum.** |
| Outfit mechanism | **Answered from real files** — see the measurements below. |

---

## What the sample models actually contain (measured 2026-09-01)

Five `.blend` files in `temp/3d-model-examples/` (87–252 MB each, game-character ports) dumped with
headless Blender — `bpy.data`, not the scene, because these are "append model" files whose objects often
are not linked into any scene. **Every prediction in the first draft of this document was either confirmed
or replaced by something more specific.** ~1.5 s per file, cheap enough to run on every import.

Reproduce with the two scripts kept from this pass — they are the concrete beginning of layer 0:

```
/Applications/Blender.app/Contents/MacOS/Blender --background <file.blend> \
    --python scripts/inspect_blend.py -- out.json
python scripts/blend_summary.py out.json
```

| Model | Rig convention | Bones | Outfits | Skinned verts | Shape-key deltas |
|---|---|---|---|---|---|
| **Eve Maccaro** | **Rigify** (`DEF-`/`ORG-`/`MCH-`/`WGT-`) | 796 (61 control, 299 constrained) | none — hair variants only | 154 k | 280 k |
| **Hitomi** | custom, **plain-English, space-separated** | 657 + **4 separate hair armatures** | **14 collections** | 141 k | 166 k |
| **Leifang** | same custom scheme | 728 + 3 hair armatures | **11 collections** | 117 k | 107 k |
| **Grace Ashcroft** | **Daz Genesis** (`hip`, `abdomenLower`, `lCollar`, `…(drv)`) | 482 (65 control, 249 constrained) + 2 hair | 5 `Default_*` sets | 526 k | **115,000,000** |

Nine findings, roughly in order of how much they change the plan.

**1 — Outfits are Blender collections, already named semantically.** This answers the open question
outright, and answers it *better* than the mechanism I guessed at. The porters grouped meshes into
collections like `Mandarin Dress`, `Bunny Outfit`, `Training clothes`, `Default_FBI`, `Hair Twintails` —
and the `hide_viewport`/`hide_render` flags mark which set is currently worn. Hitomi ships 88 skinned
meshes with 65 hidden; exactly one outfit and one hair variant are visible.

So the outfit slot vocabulary **already exists, authored by a human, and needs no AI to recover** — it is
mechanism 1 from the list below (separate meshes on a shared armature) with the grouping handed to us for
free. This becomes **layer 0** of the discovery pipeline and demotes the per-mesh visual grouping pass from
"required" to "fallback for models that lack collections" (Eve has only one collection and needs it).

Two wrinkles: collection names are not slot *types* (nothing says `Mandarin Dress` and `Bunny Outfit`
are alternatives while `Eyewear` is additive), and some are junk (`Collection.001`, `Sandwich`). Inferring
the exclusive-vs-additive structure is a genuinely good, cheap LLM job on the names alone.

**2 — None of the five files contains a single animation.** `bpy.data.actions` is empty in all of them.
This is the largest change to the plan: **motion does not come with the model.** Dance, idle and walk
clips must be sourced separately and **retargeted** onto each figure's own skeleton.

Retargeting requires a semantic bone map, so this promotes the map from "nice vocabulary" to **the load-
bearing artifact of the whole feature** — and it makes phase 4 substantially larger than drafted, since
it now includes an animation *source* and a retargeting step rather than "play clip N".

**3 — Rig conventions differ across four models from adjacent sources.** Rigify, Daz Genesis, and a
custom scheme shared by the two DOA ports. A single convention table would have covered two of four.
This is the layered pipeline's justification, measured rather than argued.

Happily, the DOA scheme (`root hips`, `pelvis`, `leg left thigh`, `leg left knee`, `arm right shoulder`)
is plain English with spaces — it matches **no** convention table and is close to ideal for LLM labeling.
The two failure modes are complementary, which is the best case for a layered design.

**4 — Grace's morph data is ~115 million vertex deltas, roughly 1.4 GB.** One mesh carries **876 shape
keys**; three others carry 300–470. These are Daz **JCMs** (joint-corrective morphs — `pJCMAbdomenFwd_35`,
`pJCMChestSide_24_L`) that Blender *drivers* fire from bone rotations to fix deformation at joints.

glTF has no drivers, so exporting them produces a gigabyte of data that nothing will ever evaluate.
**They must be stripped at conversion** — and the resulting loss of joint correction is a visual-quality
tradeoff to look at on device, not a free win.

**5 — Rig control apparatus does not survive, as predicted, and it is most of the file.** Eve carries 299
constrained pose bones and **175 `WGT-` widget meshes** (control shapes for the rig UI — 96 % of its 182
objects); Grace 249 constrained bones and driver-suffixed `(drv)` duplicates. Constraint types across the
set: `IK`, `STRETCH_TO`, `DAMPED_TRACK`, `LOCKED_TRACK`, `COPY_TRANSFORMS`, `LIMIT_*`.

None of it survives glTF. **Widget meshes must be stripped or they arrive as scene clutter**; control
bones become inert deadweight in the skin.

**6 — Multiple armatures per file.** Hitomi has **five** — one body rig plus four separate hair skeletons
(loose, loose-with-headband, ponytail, twin braids), one per hair variant. Leifang has four, Grace three.
glTF supports multiple skins, but the runtime must know **which armature is the humanoid one**. Cheap
heuristic: the skin the body mesh is bound to, cross-checked against bone count. Worth noting the hair
rigs are exactly what spring-bone secondary motion would drive later.

**7 — Bone counts are 482–796, and that is a rendering concern.** three.js falls back to bone *textures*
past the uniform limit, so it works, but it is not free. Most of those bones are face, cloth and detail
rigs. **Bone reduction at export is likely necessary** and needs a policy — which is another thing the
humanoid map enables, since it identifies what must be kept.

**8 — Everything is already life-size and metric.** All five: `unit_system=METRIC`, `unit_scale=1.0`,
with bone Z extents of 1.61–1.89 m. The feared centimetre-scaling problem does not appear here.

But this **confirms the `TARGET_SIZE_M = 1.8` concern rather than relieving it**: these models arrive
correct and the current placement path would actively *damage* them, squashing Eve (1.89 m) and stretching
Grace (1.61 m) to an identical 1.8 m — discarding a real, authored, meaningful height difference.

**9 — Vertex counts are 117 k–526 k for a single figure.** Against `Budget.maxTris = 500_000` for the
*entire world*, one Grace is already over budget before a space is drawn. Decimation is not optional at
these sizes, and hair dominates: Eve's two hair meshes are 116 k of her 154 k, and only one is worn.
**Stripping unworn outfits and unused hair is the single biggest lever**, and it is exactly what the
collection structure in finding 1 tells us how to do.

### What this implies for conversion

Conversion is not a format change — it is an **aggressive stripping pass**, and it is where nearly all the
size goes away:

| Strip | Why | Measured |
|---|---|---|
| `WGT-` widget meshes | rig UI, not content | 175 of Eve's 182 objects |
| control / `(drv)` / `MCH-` bones | no constraints or drivers in glTF | ~60–300 bones per rig |
| JCM shape keys | driver-fired; nothing evaluates them | ~1.4 GB on Grace |
| unworn outfit collections | one outfit is worn at a time | 65 of Hitomi's 88 meshes |
| unused hair variants | one is worn | 116 k of Eve's 154 k verts |

**Open: one GLB per outfit, or one GLB with everything and runtime visibility?** The whole outfit feature
wants the second; size wants the first. A middle path — export the worn set plus a chosen few alternates —
is probably right, which makes outfit selection partly a *conversion-time* decision. Needs deciding before
phase 1.

---

## Phase 0 — run on device 2026-09-01 (Grace Ashcroft, "New Wetness Lightweight")

Converted, imported, placed in the **Meadow** world, and viewed on the Quest. Verdict: **"the model
displays pretty well."** Everything structural worked on the first attempt; four defects found, three of
them in code that already shipped.

Conversion: `.blend` → GLB in ~20 s, `scripts/blend_to_glb.py`. Result: 16 meshes, 2 skins (482 + 42
joints), 348 k tris, 0 morph targets, 0 animations, single scene root.

### Size: 229 MB → 36.9 MB, and geometry was never the problem

The first export was 229 MB, of which **210 MB was textures** — 4K PBR maps authored for offline
rendering. Downscaling to 1024 px took 2462 → 181 Mpx (7 %) with no visible cost at VR distances:

| | first export | 1 K textures |
|---|---|---|
| total | 228.9 MB | **36.9 MB** |
| images | 210.2 MB | 18.2 MB |
| geometry + rest | 18.7 MB | 18.7 MB |

Blender's glTF exporter re-encodes but will **not resize**, so the scaling happens on the loaded
datablocks before export. This is the single biggest lever in conversion, and it is not the one the
first draft of this document predicted — that draft expected geometry and morphs to dominate.

### She is life-size, and placement shrank her to 53 %

Measured by round-trip render: **1.757 m, feet at z = −0.013.** Correct as authored.

`/place_cached_asset` gave her `scale: 0.532` — she would have rendered **0.93 m tall**, a child-sized
doll. Two compounding causes:

1. `TARGET_SIZE_M = 1.8` normalization, as predicted in finding 8.
2. **`trimesh`'s bbox is wrong for skinned meshes** — *not* predicted. It reported **3.369 m** against
   Blender's 1.757 m, because it applies node transforms without applying skinning. `_normalize` divides
   by that number, so the error is ~2×, not the ~2 % normalization alone would cost.

Cause 2 is **a bug in the shipped import path**, not a figures-only concern: `ModelImporter` records this
bbox for every model, and `_normalize` trusts it. It is invisible for static props — which is exactly why
nothing has caught it — and it will mis-scale *any* rigged model.

### Face and hands render grey — a shader mix glTF cannot carry

Reported on device as "the face and near face area is gray, but other colors seem correct." Diagnosed
exactly: `FACE` exported with `baseColorTexture: null` and `baseColorFactor: [0,0,0,1]`, which the scene's
ambient + directional lights lift to grey.

The cause is upstream of the exporter. The material's surface output is a **`MIX_SHADER`** blending a dry
and a wet skin shader. A glTF material is *one* PBR metallic-roughness definition and has no
representation for a mix of two shaders, so the exporter cannot resolve a base colour and emits black.
`Jacket_Leather-1` and `BODY---torso` both exported their textures correctly — it is specifically the
layered Daz skin shader.

**The Injured variant has the identical setup**, so this is the porter's skin rig, not the "Wetness"
edition. The fix is **baking those materials to flat textures at conversion**; Blender can do it, and it
belongs in the conversion pass. Not built.

### Grabbing stutters — `_pick` is O(triangles) per frame

Reported as "grabbing and moving is manageable but not smooth, stutters a little."

`grab`'s `tick` runs `this._pick(origin, dir)` every frame, which calls
`Raycaster.intersectObject(el.object3D, true)` on every manipulable. three culls by bounding sphere first,
so it is nearly free while aiming elsewhere — but once the beam is on the figure it tests **348 k
triangles on the CPU at 90 Hz**, and for a `SkinnedMesh` three applies bone transforms per vertex, which
is costlier again. The symptom appearing *only when aimed at her* is the signature.

This is another case of **code that was correct because a value never changed**: exact per-frame
raycasting is invisible at a prop's ~5 k triangles and a cliff at a figure's 348 k. Note `_boxFor` is
already TTL-cached for exactly this reason — the box work was optimized, the raycast was not.

Candidate fixes, cheapest first, none built:

- **Box-first ordering.** `_boxPick` already computes a cached oriented-box test. Running it as a *gate*
  rather than a fallback — exact raycast only for elements whose box the ray already crosses — removes
  the cost while aiming away. It does **not** help while actually aimed at the figure.
- **Decimation.** 348 k tris is high in absolute terms; `Budget.maxTris` is 500 k for an entire world.
  Helps raycast and render together. A conversion setting, so it costs nothing at runtime.
- **Bounded raycast for figures** — a cheaper `raycast` (box-only) on figure meshes, or a BVH
  (`three-mesh-bvh`, a real dependency). Grabbing a figure by an exact triangle may not even be wanted:
  a box or a per-bone capsule is arguably the *better* affordance for a human.

### Two conversion traps found and fixed in `blend_to_glb.py`

- **Widget prefixes vary.** Eve's rig widgets use Rigify's `WGT-`; Grace's use `GZM_`. A name-prefix rule
  silently fails on the next rig, so widgets are detected **by reference** — every object appearing as a
  `pose_bone.custom_shape`. That is what a widget *is*, and it holds for any convention.
- **Collection visibility ≠ object visibility.** Grace's outfit alternates are hidden at the *collection*
  level while their own `hide_viewport` reads False, so the first export dressed her in **three outfits
  stacked**. Both levels must be checked; the porter's worn-set marking lives at the collection level.

Also recorded: Blender faults during **shutdown** on these multi-GB scenes ("Attempt to free nullptr
pointer", plus a macOS crash dialog) *after* the file is written and valid. The scripts `os._exit(0)`
once the work is done, so a teardown bug cannot masquerade as a conversion failure.

And: at rotation `[0,0,0]` she stood with her back to the viewer, confirming the +Z facing convention
(finding in [`backlogs/spaces-geometry.md`](./spaces-geometry.md)); `[0,180,0]` faces her forward.

### Fixed 2026-09-01

**Two of these are bugs in shipped code that figures merely exposed** — neither is figures-specific, and
neither could have been found with a static prop.

| Fix | Where | Scope |
|---|---|---|
| `glb_bounds()` — bounds read from the GLB's own JSON, skinned primitives using POSITION accessor min/max verbatim | `conjure/importer.py` | **every GLB**, not just figures — trimesh mis-sizes *any* skinned mesh |
| `_normalize(rigged=…)` — a figure keeps native life size; an explicit `size_m` means **height**, not largest extent | `conjure/server.py` | all rigged models |
| `_pick` box gate — the cached oriented box gates the exact raycast | `dynamics/grab/grab.js` | **all content** — any high-poly model was paying this |
| `_pick` skips triangle-testing a figure's body; the box is the affordance, HUD handles still exact | `dynamics/grab/grab.js` | figures |
| `meta.rigged` → `data-rigged` so the client can know a figure is a figure | `server.py`, `conjure-client.js` | figures |

Verified end to end afterwards: re-import gave `rigged=True height_m=1.7569 joints=[42,482]`, and
`/place_cached_asset` with **no size hint** produced `scale [1,1,1]` with feet at `y=0.0131`. No hand-editing.

Tests: `tests/test_importer.py` (+7, synthetic GLBs — the skinned/unskinned node-transform pair is the
regression that matters) and `tests/test_server.py` (+3, through the real `/library/import` path).
845 Python / 137 JS green.

### Baking, and two wrong oracles

The grey face is fixed by baking, but getting there cost two wrong answers worth recording, because both
are the same mistake in different clothes: **guessing at a condition instead of measuring it.**

**Wrong oracle 1 — "not rooted in a Principled BSDF" ⇒ needs baking.** Plausible, and wrong in both
directions. It baked 28 materials, including `GraceHair-2`, which is *also* not Principled-rooted yet
exports a perfectly good `baseColorTexture`. Baking replaced a correct texture with a worse one and
turned her hair dark.

The fix is to **ask the exporter instead of predicting it**: export once as a probe, read the resulting
GLB, and bake exactly those materials with no `baseColorTexture` and a black/absent `baseColorFactor`.
That dropped 28 → **8**, and hair and torso were left untouched. The exporter's own output is the only
oracle that cannot disagree with the exporter.

**Wrong oracle 2 — bake everything that failed.** Of those 8, seven are transparent or refractive: a
watch crystal, a spectacle lens, the eye-moisture layer, and so on. They have no diffuse colour to
capture, so a DIFFUSE bake yields black — and an opaque black lens is *worse* than the grey it replaced.
Blend mode cannot separate them: every material in this file reports `HASHED`, skin included.

So again, check the result rather than the input: **a bake that comes out black did not solve the problem
it was called for.** Those materials get a neutral base instead. Final tally on Grace: 8 probed, 1 baked
usefully (`FACE`), 7 given a neutral fallback — face correct, hair correct, lenses transparent.

The general shape, worth carrying into the discovery pipeline: *where a cheap measurement exists, measure;
a heuristic over the input is a guess that fails silently on the next model.*

### The black hands: six wrong answers and one right one (2026-09-02)

Resolved, and the resolution is a lesson rather than a line of code.

**Root cause: `bpy.ops.object.bake()` writes into the active image node of EVERY material on the baked
object**, not only the targeted ones. Grace's body mesh carries 15 materials; baking `FACE` therefore
overwrote `Grace Arms D` — whose active node was its own diffuse texture — with solid black. Every baked
export since the second was silently corrupting bystander textures. The fix is to hand every non-target
material a throwaway 4×4 destination so the bake has somewhere harmless to land.

The proof took one command and should have been the *second* thing tried, not the eighth:

| Export | Arms texture | Mean RGB |
|---|---|---|
| no downscale, no bake | 4096² | (147, 121, 112) — correct skin |
| downscaled, no bake | 1024² | (147, 121, 112) — still correct |
| downscaled **+ baked** | 1024² | **(0, 0, 0)** |

**Four hypotheses were pursued and all four were false**, each with real supporting evidence:

| Hypothesis | Why it was believable | Why it was wrong |
|---|---|---|
| the probe oracle missed the material | the hair *was* mis-detected earlier | `BODY---arms` exported a correct `Grace Arms D` reference all along |
| the bake wrote to the wrong UV layer | the active layer genuinely was the UDIM atlas | forcing a 0..1 layer changed nothing, and broke the FACE bake |
| **UDIM tiling** | the atlas is real — u 0..1 face, 1..2 torso, 3..4 arms — and arms really did sample it | glTF's default REPEAT wrapping already handles a *single-tile* material; `grace1k` rendered correct arms at u 3–4 |
| constraint dependency cycles | Blender reports them 40× per load, on `forearm.L/R` and `hand.fk.L/R` **exactly** | resolving and removing all 609 constraints changed nothing |

The UDIM one is the instructive one. Every step of the reasoning was true — the tiles exist, the material
samples them, glTF has no UDIM — and the conclusion was still wrong, because a true premise chain says
nothing about whether *this* is the cause. **A mechanism that could explain the symptom is not evidence
that it did.**

What broke the loop was comparing one artifact across three builds instead of reasoning about the
pipeline. The rule to carry forward, which is the same one that made the probe oracle work and was
abandoned exactly when it mattered most: **measure the artifact, do not reason about the pipeline.**

The UDIM shift (`--fix-udim`) and constraint stripping (`--strip-constraints`) are kept but default
**off**. Both are sound if a genuine multi-tile or cyclic case appears; neither should run speculatively,
since each perturbed the bake and cost a cycle of confusion.

### Resolved: use the texture the author already provided (2026-09-03)

Reported from the headset: Grace's legs and pelvis white, Trish's arms, hands and teeth white, Yuffie
dressed in what looked like a black bodysuit with bare arms. All three are the same thing, and it is not
lighting and not outfits — it is **our neutral fallback**, `[0.62, 0.60, 0.58]`, worn as skin.

| | materials with no base colour, before | after |
|---|---|---|
| Trish | **13 of 26** — `Arms-3`, `Legs-3`, `Torso-3`, `Teeth-3`, `Lips-3`, `Ears-3` | 3 of 26 |
| Grace | 8 of 17 | 10 of 31 (a dressed export; none of them skin) |
| Yuffie | 15 of 24 | 11 of 37 |

What is left in each case is eye moisture, cornea, lens glass, nails and genitalia — the genuinely
image-less surfaces the fallback was written for.

**The fix is a rung ABOVE the bake, not a better bake.** These materials all still HAVE their diffuse
texture; it is simply behind a shader group the exporter cannot reduce (Trish's skin is rooted in a
"Mustard Skin Shader" whose base colour sits three levels in, past a mix, past a group input). Baking was
reaching for a photograph of something we already had the original of — and on a layered skin shader the
photograph comes out black, which is where the pale placeholder came from.

So: before baking, look for the material's own colour image and rebuild it as a plain Principled around
that. Which image? **The one the file itself tags as colour data.** Every one of these materials carries
four or five images and exactly one is `sRGB` while the bump, specular, normal and micro-detail maps are
`Non-Color`:

```
Arms-3    arms texture        sRGB        <- the diffuse
          Lara_Arms_B.jpg     Non-Color   <- bump, despite the _B
          Lara_Arms_S.jpg     Non-Color   <- specular
          Puspa 1004 NM.jpg   Non-Color   <- normal
```

> A colour-space tag is **authored metadata**, not a filename heuristic — `_B` means bump on this rig and
> would mean base on the next. Same discipline as asking the exporter which materials it failed to
> resolve: prefer the thing the file states over the thing we can infer.

Only materials with no such image, or with more than one, still bake — 2 on Trish against 13 before. That
also makes conversion markedly faster (Trish: 48 s to 17 s) and sidesteps the bake's own hazards, which
have cost this document two long debugging sessions.

### Known limitation: the black-bake fallback cannot tell a lens from a fingernail

A material that bakes black has no view-independent colour. For a spectacle lens or an eye-moisture layer
that means *transparent*, and the transparent fallback is right. For Grace's **fingernails** it means only
"the shader is too complex to resolve", and they are opaque — so the same fallback makes them see-through,
which is worse than the near-black blue they had before.

Detection is right and is kept (a near-black `baseColorFactor` with no texture is a real failure, and an
exact-zero test missed it). The *fallback* needs a signal that separates the two cases — likely the
material's actual alpha/transmission in Blender rather than the bake result alone. Not built; the shipped
conversion leaves nails faintly blue-grey and opaque, which is unobtrusive.

### Not faults at all

Two of the four things reported on device turned out to be correct behaviour, and both were confirmed by
rendering the **source** `.blend` with full material evaluation — which is now `scripts/glb_preview.py`'s
sibling job and should be the first move on any "is this wrong?" question:

- **Grace's hair is authored blonde.** The pale ash-blonde is right; only the assumption that the
  character has dark hair was wrong.
- **Saka's grey fingernails** are visible in VRoid Studio too.

### glTF cannot carry a constraint-driven control rig (2026-09-02)

**The most consequential finding of Phase 2, and it constrains what "posing" can mean per model.**

Rigify and Daz rigs separate every joint into an FK **control** a human grabs (`upper_arm.L`, `thigh.L`)
and **deform** bones that carry the vertex weights (`upper_arm.bend.L`, `upper_arm.twist.L`). In Blender a
CONSTRAINT links them. glTF has no constraints, so after export:

- rotating the **control** moves nothing — its link to the deformers is gone;
- rotating **one deformer** moves only its own segment — reported from the headset as zig-zag arms and
  hips twisting toward the knees, because `forearm.bend.L`'s parent is `upper_arm.L`, a control nobody
  is rotating. The deform chain is broken at every joint.

`export_def_bones=True` ("deformation bones only, and needed bones for hierarchy") looked like the fix and
is worse. Blender can only preserve a hierarchy that exists, and these deformers are related by
constraints rather than parenting — so it flattens every limb deformer to the armature root
(`upper_arm.bend.L <- Grace_RIG`). Measured: 482 joints → 175, spine intact, limbs unusable. Reverted,
with the reasoning kept in place so it is not retried.

**Saka poses correctly because VRM rigs are a plain FK hierarchy** — no control/deform split, so every
bone both poses and deforms. That is not a coincidence of one model; it is what the format requires.

This is a **sourcing consequence**, and it sharpens the earlier survey: a VRM or Mixamo-class rig is
posable through glTF; a Daz/Rigify control rig is not, without a conversion step that rebuilds the deform
hierarchy. Three ways forward, none built:

1. **Rebuild the hierarchy at conversion.** Walk each deform bone's constraint targets in Blender and
   re-parent the deformers into a real chain before export. Tractable — the constraint graph is right
   there in `pose.bones[].constraints` — and it would make Daz figures posable like any other.
2. **Bake poses as animation clips.** Pose in Blender, export clips, and "posing" becomes clip playback.
   Loses arbitrary posing; gains everything the (still absent) animation path needs anyway.
3. **Accept the split.** Pose VRM-class figures; treat Daz figures as static, dressed props.

### Resolved: option 1 works, and the right bones now move (2026-09-02)

**Confirmed on device across all three figures: the correct arms and legs move, and the head turns
correctly, on Saka (VRM), Grace (Daz Genesis 8) and Yuffie (Genesis 8.1).** Angles are still wrong — that
is the separate axis problem below — but bone *selection* is solved.

Two fixes did it, and the second is the transferable one.

**Conversion rebuilds the deform hierarchy from the constraint graph.** A constraint states exactly the
relationship glTF cannot carry, so it is converted into one glTF can: parenting. Every bone that deforms
**or carries deformers beneath it** is re-parented onto its constraint target — 185 bones on Grace, 206 on
Yuffie. Filtering on `use_deform` alone was not enough: rigs nest the split to different depths (Grace
control→deformer, Yuffie `upper_arm.L → upper_arm.bend.L → upper_arm.bend.twk.L`), and fixing only the
deepest level left the intermediate hanging off the wrong parent — a disconnected elbow.

This also unified Grace's two parallel chains. `thigh.fk.L` now drives the thigh deformers via `thigh.L`,
the shin via `shin.fk.L`, and the foot below that: one master chain with the deform chains hanging off it.
**The legs became correct with no inference change at all.**

**Inference now uses anatomical boundaries, not topological ones.** Every remaining failure was the same
mistake — defining a boundary by where nodes sit in the tree, when the tree is exactly what conversion
rewrites:

| Boundary | Was | Now |
|---|---|---|
| where an arm ends | "walk up to the spine path" — collapsed both Daz arms to the armature root once re-parenting moved the shoulder off it. A laterality threshold was worse: any fraction keeping a shoulder on one rig cuts above it on another. | **where the two arms meet.** The common ancestor of the hands is the upper torso by definition. Exact, no threshold. |
| where the spine starts | strict `hips → head` path — returned nothing after re-parenting and silently dropped spine, chest, neck AND head together | the lowest joint hips and head share |
| `validate()`'s hips check | required hips to be an ancestor of the head — a legitimate casualty of re-parenting, so it was **rejecting correct maps** | ancestry of the FEET, which is what makes hips the root of a body |

> **The through-line, after four rounds of getting it wrong: prefer boundaries anatomy defines over
> boundaries the skeleton graph happens to have.** Conversion rewrites the graph; it does not rewrite the
> anatomy. This is the same insight that made the naming layer work, relearned for topology.

**What it cost, recorded because the pattern repeats.** Bone selection took roughly a dozen attempts, and
the failure modes were consistent enough to name:

- **A rule right for identifying a bone was wrong for using one, four separate times.** Deform weights are
  the correct filter for picking extremes, the wrong filter for walking a path, and the correct filter
  again for choosing what to rotate. Structure tells you *which joint*; it never tells you *what to do
  with it*.
- **Four selection criteria in a row each fixed one limb and broke another** (deform-ness, depth, subtree
  reach, ancestor-guarded reach). That oscillation is the signature of fitting noise, and the answer was
  never a fifth criterion — it was to stop using graph statistics as a proxy.
- **Three fixes shipped that the headset never ran**, because `figure.js` had no cache-bust stamp. The
  signal was there and misread: after the first fix the client logs went *completely silent*, which is
  not neutral — a component that runs and fails says so. Now every `/static/*.js` is stamped by one regex.
- **The bug that finally mattered was found by reading three's source rule**, not by inferring it from
  behaviour: `sanitizeNodeName` REMOVES `[ ] . : /` rather than replacing them, so `upper_arm.bend.L`
  becomes `upper_armbendL`. The first guess was plausible, and plausible is what kept it alive two rounds.

### The axis problem — posing needs an anatomical frame

Separate from the above and true even for Saka, whose bones move correctly. `pose_figure` took euler
degrees in each bone's OWN local space, and a bone's rest orientation is whatever its rigger chose. So
`[0, 0, -70]` flexed one figure's hip and swung another's leg backward, and "raise her legs" put them
behind her.

Semantic bone NAMES were solved; semantic AXES were not. The fix is the same move that solved names —
measure the structure instead of assuming a convention.

### Resolved: the anatomical frame, and a second bug hiding behind it (2026-09-02)

**Verified in render across all three rigs: the same request produces the same motion on Saka (VRM),
Grace (Daz Genesis 8) and Yuffie (Genesis 8.1).** `{"leftUpperLeg": {"bend": 45}}` raises the knee
forward on each; `{"spread": 60}` on both upper arms raises them symmetrically; `bend: +40` and `-40` on
the two legs gives a stride.

**There were two defects, and only one of them was the axis convention.** The other is the more
instructive:

> **A pose was REPLACING each bone's rest rotation, not composing onto it.** `bone.rotation.set(x,y,z)`
> discards whatever the rigger authored. Measured: `thigh.fk.L` rests **177 degrees** from identity on
> Grace and Yuffie, `upper_arm.fk.L` **137**, `foot.fk.L` **72** — against **6** on Saka. So the leg was
> flipped upside-down *before* the requested angle was added, and `clear` left it flipped.

That spread explains why the symptom read as an axis-convention problem: Saka's rest rotations are small
enough that only the axes looked wrong, while on the Daz rigs the rest pose was being thrown away
wholesale. One measurement — print the rest quaternion of every mapped bone — would have separated them
on day one, and it is the same lesson as the black hands: **measure the artifact, do not reason about
the pipeline.**

**The frame itself.** Three rotations per bone, measured from the bind pose (`figures.anatomical_axes`),
each an axis chosen so a POSITIVE angle produces the named motion on either side of the body:

| | Motion | Axis | Degenerate when |
|---|---|---|---|
| `bend` | the joint **folds the way it folds** — hip and elbow forward, knee back, spine and neck forward (see *`bend` means flexion*) | `direction × forward`, negated for the knee | the bone already points forward (a foot) — falls back to `direction × up`, so bend lifts the toes |
| `spread` | the far end swings **outward**, away from the midline | `direction × outward` | the bone already points outward (a T-posed arm) — falls back to `direction × up`, so spread keeps raising it |
| `turn` | the bone twists about its own length, **inward** | the bone's own direction, negated on the right | never |

`direction` is the vector to the next mapped joint down the chain, and a bone at the end of a chain
CONTINUES the direction it arrived on — a hand points the way the forearm did. `forward` and `up` come
from `body_frame()`, which measures them (hips→head, and the vector between the paired hip joints)
rather than assuming glTF's +Z. Every sample model comes out at +Z anyway, which is the point: measuring
costs three subtractions and cannot be wrong about a rig that stands a few degrees off axis.

Three properties fall out of this, and each is load-bearing:

- **Mirror symmetry is by construction**, from one sign per side. The same numbers on `leftUpperArm` and
  `rightUpperArm` produce mirrored motion, so a symmetric pose is symmetric without a caller thinking
  about it. `bend` is deliberately NOT mirrored — flexing both hips moves both knees the same way.
- **The axes are stored in each bone's PARENT frame**, which is the frame its own local rotation lives
  in. Applying one is then a single multiplication onto the rest quaternion (`delta * rest`) and the
  result rides the parent chain for free: bend a hip and then a knee and you get a leg. Model-space axes
  would need re-deriving against a live scene graph, which is the class of mistake that produced the
  double-counted selection box.
- **The durable state stays semantic.** The `figure` component persists `{"leftUpperArm": {"bend": 45}}`,
  never quaternions, because that is what a reload replays and what a persona will later reason about
  (§ *Keep the state semantic*). The axes ride alongside as derived data, measured once at import.

**Where it lives.** `importer` → `attributes.humanoid_axes` (a property of the file, measured beside the
map) → `meta.humanoid_axes` at placement → the `figure` component's `axes`, which the client resolves
against. A model catalogued before the field existed gets its axes measured on first placement and
written back, so nothing needs re-converting. Composition order is turn, then bend, then spread — twist
innermost, the swing-twist decomposition — mirrored exactly in `figures.resolve_pose` and `figure.js` so
a Blender render and a headset agree.

**Verification.** `scripts/pose_test.py` now takes the anatomical vocabulary and drives it through the
real `anatomical_axes`/`resolve_pose`, so what it renders is what a headset is sent rather than a second
implementation that could agree by luck. It writes **front and side** views, always: a front view cannot
tell a raised knee from a leg swung backwards, which is the exact error this exists to catch.

```
$B --background --python scripts/pose_test.py -- out.glb outdir/ \
   '{"leftUpperLeg": {"bend": 45}, "rightUpperArm": {"spread": 70}}'
```

Raw euler on a named rig bone still works as an escape hatch (`{"upper_arm.fk.L": [0,0,-60]}`) — it is
how several wrong maps were caught — but it is no longer a pose the tool surface accepts, because it
meant a different motion on every figure.

Tests: `tests/test_figures.py` (+12, forward-kinematics checks that a posed bone moves the joint below
it in the named direction), `tests/test_server.py` (the posing block rewritten in the new vocabulary),
`tests/js/figure.test.js` (+8, new — the rest-composition claim, on a bone with a deliberately
non-identity rest rotation, since an identity one lets the broken version pass).

**Still to verify on device**, since a render is not a headset: that a pose survives a reload and a late
joiner, and that the axes riding the component are not too chunky in practice (6 KB for Saka's 52 bones,
1.5 KB for Grace's 21).

**On using a multimodal model for this** (asked 2026-09-02): the right role is *verification*, not
search. Trigonometry gives the axes exactly, and vision would be a slow, fragile way to hunt for them.
But rendering a posed figure and asking "is this a raised arm or a dislocated shoulder?" is precisely
the check that caught the head-mapped-to-a-hair-bone error, which `validate()` had passed as clean —
and now that the frame exists there is something concrete to verify: drive a fixed set of poses
(`bend 45` on each limb, in turn) and ask whether each looks like the motion it names. That is a
buildable pass, and it is what the two remaining known-wrong cases below would have been caught by.

### Device run 2026-09-03 — the geometry is right and the vocabulary is not

All three figures re-imported to their neutral poses, are posable through the director, survive a late
joiner, and still `grab` correctly once posed. **"Turn her head right" and "raise her left/right leg" are
correct on Saka, Grace and Yuffie.** The arms are not: *"raise her right arm up"* points the arm **behind
her** on all three.

The cause is not in the axes. It is in the layer above them, and the log says so outright:

```
"raise yuffi's right arm up"    -> rightUpperArm {bend: -90, spread: -90}
"raise grace's right arm up"    -> rightUpperArm {bend: -60}
"raise saka's right arm up"     -> rightUpperArm {bend: -80}
"point Grace's right arm down"  -> rightUpperArm {bend: -90}
"point Saka's left arm up"      -> leftUpperArm  {bend: -90}      <- identical, opposite intents
```

`bend: -90` **means** "swing the far end backward", so the figures did exactly as told. The fifth line is
the finding: the director emitted the same numbers for *up* and for *down*. It is guessing, and it cannot
do otherwise, because **a relative vocabulary asks the caller to know the rest pose**:

| rest direction of… | Saka | Grace | Yuffie |
|---|---|---|---|
| upper **leg** | −89° | −81° | −82° |
| upper **arm** | **0°** (a true T-pose) | **−48°** | **−46°** |

The three rigs agree about where a leg starts to within 8°, so `bend: +80` reads as "raised" on all of
them — **the legs worked by luck, not by correctness.** The arms differ by 48°, and "up" is 90° away from
rest on Saka and 138° on Grace. No single relative number can mean "up" for an arm.

A second failure sits in the same log, unreported because it was buried in a busy pose. Asked to *"spread
Grace's legs slightly apart"*, the director first called `inspect_figure`, **read** the line saying
`spread` is positive outward, and then emitted `spread: +20` on the left and `-20` on the right — both
legs toward her left. The mirror-by-negating reflex beat the description it had just read.

> **The vocabulary is the product — and "the vocabulary" now means the mapping from an utterance to
> numbers, which is the one layer in this feature with no test at all.** Bone names are checked by
> `validate()`, axes by rendering. What the director does with them is checked by a person in a headset,
> once, by hand.

Also worth recording, because it shapes the fix: the deterministic path (`curl /figure` with an explicit
pose) exists and **goes unused** — it is too clumsy in practice. So the guard on this layer has to be
automated; it will not be a habit.

The three slices that follow from this are designed under
[*Aiming, evaluation and named poses*](#aiming-evaluation-and-named-poses).

### Still open from Phase 0

- ~~Dark, pointed hands.~~ **Fixed 2026-09-02** — see above. (The "pointed silhouette" was an artifact of
  reading shape into a black mass; the geometry was never wrong.)
- ~~Whether the raycast change removes the stutter.~~ **Confirmed fixed on device 2026-09-02.** Grabbing a
  348 k-triangle figure is now smooth. **Decimation is therefore unnecessary** — the cost was never the
  GPU, so the quality/size trade never has to be made.
- Baking costs ~3 min per conversion, most of it Cycles. Fine at this cadence, worth noting.

### VRM: discovery layer 1, working (2026-09-02)

A VRoid Studio export (`Saka.vrm`, 16 MB) imported with **no conversion at all** — a `.vrm` *is* a GLB, so
it is now a first-class import extension, stored as `.glb` so the client needs no special case.

It carries `VRMC_vrm` with **54 humanBones stated outright** — `hips → J_Bip_C_Hips`, `leftUpperArm →
J_Bip_L_UpperArm`, down to every finger joint — plus `VRMC_springBone`. `vrm_humanoid()` extracts it
(both 1.0's dict form and 0.x's list form), storing node **names** rather than indices so the map survives
a re-export that reorders nodes, alongside `humanoid_source: "vrm"` so a stated map and an inferred one
can be trusted differently.

| | Grace | Saka |
|---|---|---|
| tris | 348,027 | **27,266** |
| joints | 482 | 83 |
| height | 1.757 m | 1.545 m |
| humanoid map | must be inferred | **stated** |
| conversion | ~3 min Blender pipeline | none |

**Saka is now the pipeline's control**, and that is worth more than the model itself: she came through
clean, which is what proved Grace's black hands were a conversion fault rather than an importer or client
one. She also gives Phase 1 a **labelled example** — inference (layer 2) can be built and checked bone-by-
bone against a known-correct 54-entry answer before being pointed at Grace's 482-bone rig, where nothing
states the truth.

Caveat: VRM materials are **MToon** (`VRMC_materials_mtoon`, all 12 of Saka's carry it). A-Frame's plain
glTF loader ignores that and falls back to `KHR_materials_unlit`, so she renders flatter than in VRoid
Studio. The MToon data is already in the file — shade colours, rim lighting, outline, matcap — so toon
rendering is reachable later without re-exporting anything. Re-importing the `.vroid` project would gain
nothing: it is a ZIP holding a protobuf *recipe* (base model `N00`, slider values) and **no geometry at
all**, cookable only by VRoid Studio.

### The selection box was the same bug as the bbox, on the client

Reported as "about twice as tall as she is". `_localBox` folded `mesh.matrixWorld` into each geometry's
bind-space bounding box — but a skinned mesh's *node* frequently hangs off a bone (Grace's hair is
parented to `head`, ten bones up the spine) while its vertices are already in skin space, so the whole
skeleton chain got counted twice.

Rather than fight three's bind matrices client-side, the server ships the bounds it already computes
correctly at import as `meta.bbox` → `data-bbox`, and `grab` uses them directly. Exactly the same
insight as `glb_bounds()` on the Python side, arrived at independently a day later — which suggests the
underlying rule deserves stating once, loudly: **never derive a skinned mesh's extent from the scene
graph.**

### Is any of this Grace-specific?

Asked directly during the work, and worth recording because it shaped the design. Almost none of it, and
deliberately so: **each time something turned out to be Grace-specific, the fix was to find the underlying
invariant rather than special-case it.**

- Widget detection asks what a widget *is* (`pose_bone.custom_shape`) rather than what it is called,
  because Eve's are `WGT-` and Grace's are `GZM_`.
- Visibility checks both object and collection level, because Hitomi marks the worn set at one and Grace
  at the other.
- `glb_bounds` encodes *why* a skinned vertex needs no node transform, so it holds for any exporter.

The only Grace-specific input is the `--collections` argument, which is per-model **by design** — choosing
it automatically is what the discovery pipeline is for.

**The caveat that matters:** all of it is validated on **one source family** (Daz-derived Open3DLAB /
SmutBase ports). The widget and visibility rules survived two conventions because Eve and Grace disagreed;
baking has met exactly one model. The VRoid and MakeHuman fixtures proposed under *Sourcing* are the cheap
way to learn whether these generalize or are overfitted to one network's habits.

---

## Conversion recipes for the sample models

The `--collections` argument is per-model and is the one piece of genuinely manual input in the pipeline
(choosing it automatically is what the discovery layers exist for). Recorded so it need not be
rediscovered. Run `--list` first on anything new.

```
B=/Applications/Blender.app/Contents/MacOS/Blender
S=temp/3d-model-examples

# what a file offers, before choosing
$B --background "<file>.blend" --python scripts/blend_to_glb.py -- --list

# Grace Ashcroft (Daz Genesis 8) — dressed, then body-only for joint work
$B --background "$S/Grace_Ashcroft_-_1_3a_New_Wetness_Lightweight_wTextures/Grace Ashcroft - Gen Rig.blend" \
   --python scripts/blend_to_glb.py -- out.glb --max-texture 1024 --bake 1024 \
   --collections "Grace_Ashcroft_APPEND,Eyes,Default,Hair 2,Accessories"
   #  body only:  --collections "Grace_Ashcroft_APPEND,Eyes"

# Yuffie (Daz Genesis 8.1)
   --collections "Yuffie,Hair,Original Clothing"      # dressed
   --collections "Yuffie"                             # body only

# Saka (VRoid) — .vrm needs NO conversion; import it directly
python -m conjure.importer temp/3d-model-examples/Saka.vrm

# render checks
$B --background --python scripts/glb_preview.py -- out.glb outdir/ --size 640
$B --background --python scripts/pose_test.py  -- out.glb outdir/ '{"leftUpperArm":{"bend":60}}'
#  raw escape hatch, a rig bone by its own name:  '{"upper_arm.fk.L":[0,0,-60]}'
```

`--max-texture 1024 --bake 1024` are the settings every conversion has used: 1 K textures are the single
biggest size lever (229 MB → 37 MB on Grace), and baking is what recovers materials whose base colour the
exporter cannot resolve. `--fix-udim` and `--strip-constraints` exist and default OFF — both were fixes
for problems that turned out not to exist, kept only for a genuine future case.

Eve, Hitomi and Leifang were inspected but never converted. Eve is Rigify (a third convention);
Hitomi and Leifang share a custom DOA scheme with space-separated bone names and 14/11 outfit
collections each — the best available test of outfit switching when that lands.

## Sourcing figures

*Surveyed 2026-09-01. Prices, licences and URLs change — re-verify before relying on any of it.*

The measurements above make the sourcing question an **engineering** one, not just a taste one. Four
models from adjacent sources produced three rig conventions, no animations, and a 4.5× spread in vertex
count. Nearly all of the import pipeline's cost exists to absorb that heterogeneity.

> **A single-source base figure would collapse most of this document.** One constant skeleton means the
> humanoid bone map is a fixed constant rather than a per-model discovery problem, retargeting is authored
> once instead of per figure, and morph and outfit naming follow one known system. Layers 1–5 of the
> discovery pipeline largely evaporate.

The counterweight is that generated figures do not look like specific characters, which is exactly why one
would go to the ports in the first place. So this is unlikely to be either/or — but it is worth knowing
that *every figure from a new source is a fresh discovery problem, and every figure from a known base is
nearly free.*

### Parametric base figures — one rig, many characters

| Source | Where | Cost | Licence |
|---|---|---|---|
| **MakeHuman / MPFB2** | [makehumancommunity.org](http://www.makehumancommunity.org/) · addon: [extensions.blender.org/add-ons/mpfb](https://extensions.blender.org/add-ons/mpfb/) | free | **core assets CC0** |
| **Daz Genesis 9** | [daz3d.com](https://www.daz3d.com/) — *Genesis 9 Starter Essentials* free with Daz Studio | base free | **see the licence problem below** |
| **MB-Lab** | Blender addon, community forks on GitHub | free | GPL/AGPL |

### The Daz licence problem — the reason not to standardize there

Worth recording in full, because Daz is otherwise the **best technical fit**: Grace already uses this rig,
the character ecosystem is enormous, and the Blender bridge is mature.

Daz's **Interactive License** is required to use their 3D content "in video games or other applications" —
specifically when an application *uses the 3D data* rather than only publishing 2D rendered images. Conjure
is exactly that case: a real-time application loading the mesh. Two consequences:

- The **free** Genesis 9 Starter Essentials carries only the **base** licence, not an interactive one.
- Per product, **the creator chooses whether an Interactive License is even offered.** Where none is
  offered, real-time use is not available at any price.

Private, personal, never-distributed use is a question to read the EULA on rather than take a summary of —
but Conjure has a **public-world mode that auto-publishes referenced assets**, which lands squarely in the
interactive case. That makes Daz a poor foundation to standardize on here, despite fitting best technically.

**This reverses an earlier lean toward Daz** recorded in conversation before the licence was checked.

### MakeHuman's licence, precisely

The cleanest position of anything surveyed, and worth stating exactly rather than as "it's free":

- **All core assets — base mesh, targets, skins — are CC0.** No attribution, no fee, derivatives fine.
- The **addon code** is AGPL; that governs the code, **not** characters you export. MPFB-generated
  characters may ship in closed-source projects.
- Exports are nominally AGPL, but a user producing them with an **unmodified official build** may elect
  CC0 instead.
- **Third-party community assets may carry other licences** — that obligation is the user's, so per-asset
  licence still needs capturing at import.

### The network already in use

[Open3DLab](https://open3dlab.com/) (general purpose), [SmutBase](https://smutba.se/) (adult sister site),
and [SFMLab](https://sfmlab.com/) (Source Filmmaker, founded 2014) are one operation sharing
infrastructure. All four sample models bear its hallmarks — Blender collections as outfit slots, hidden
unworn sets, `.blend` distribution.

That consistency is a real argument for staying within the network: **layer 0 works because these files
share authoring conventions**, and it should keep working across the site. Licences are **per model**, set
by the uploader, and not stated centrally — so they must be captured at conversion, per model.

Note that game-character ports are derivative works of copyrighted assets regardless of what licence an
uploader attached. See *Licence capture* under the conversion section; this matters at the moment a world
is made public, not before.

### Other sources considered

- **Nexus Mods body replacers** (CBBE, BHUNP, 3BA) — anatomically detailed, mature rigs, large outfit
  ecosystems on consistent base meshes. Mod permissions are per-author and frequently restrict
  redistribution, which is a worse licensing position than the network above, not a better one.
- **Renderpeople / 3D Scan Store** — a few free scanned samples. Photoreal, but clothed and unrigged or
  lightly rigged. Not a fit.
- **Reallusion Character Creator, Human Generator** — paid; not evaluated.

### FBX: not importable today, and it is the road to Mixamo (checked 2026-09-03)

**Direct import: no.** `ModelImporter` accepts `.glb` and `.vrm` and sniffs the glTF magic bytes, so an
FBX is refused at the door — deliberately, since `importer.py` must never need Blender or the world
server would.

**Through Blender: the pieces are all present, unwired.** `bpy.ops.import_scene.fbx` exists in the
installed Blender 5.2 (alongside `obj`, `usd`, `alembic`, `ply`, `stl`), and everything in
`blend_to_glb.py` past the front door works on the loaded scene and does not care where it came from.
Three things stand in the way:

1. **The script never imports anything.** Blender opens the `.blend` itself
   (`$B --background file.blend --python …`); an FBX needs Blender started empty and the script doing
   `import_scene.fbx`.
2. **`export_animations=False`** is hard-coded, reasoning that "the samples ship none". For Mixamo that
   is exactly backwards — the animation IS the download.
3. **`--collections`** is a `.blend`-only concept and has to no-op, selecting everything instead.

Most of the pipeline's hard-won complexity — widget detection, the constraint-graph rebuild, JCM
stripping — is Daz and Rigify work that a Mixamo rig simply does not need.

**Why it matters: Mixamo exports FBX and Collada, never glTF.** So both halves of the Mixamo story run
through FBX — the character rigs, and more importantly the CLIPS, which are [open question
3](#open-questions) and the largest unbuilt piece in this feature. No FBX path, no Mixamo clips.

Unknowns worth budgeting for, none of them code:

- **Units.** Mixamo exports in centimetres, so a figure arrives 100× too big. `height_m` would catch a
  miss loudly (a 175 m woman), and `glb_bounds` now carries a skeleton's own scale — see below.
- **Textures.** Mixamo embeds them; other sources reference files sitting next to the `.fbx`, which a
  single-file upload would not have.
- **A character and its clips are separate downloads.** One GLB with several named animations means
  importing the character, then each clip, and merging — a standard Blender workflow, but a workflow.

The runtime half is further out regardless: `attributes["clips"]` is recorded at import already, but
`animate_model`, the mixer component and the pose/clip composition decision ([open question
8](#open-questions)) do not exist.

### Animation sources — a separate problem

Finding 2: the models ship none. Clips must be sourced and retargeted.

- **[Mixamo](https://www.mixamo.com/)** — free with an Adobe account, large library, auto-rigger. Its bone
  naming is already a layer-1 convention, so its output is self-describing.
- **Daz motion packs** — native to Genesis rigs, so no retargeting *if* the licence issue above were
  resolved.
- **VRMA** — the VRM animation format, if the VRoid path is taken.

### Proposed acquisitions — two test fixtures

Cheapest way to test Phase 0 against the **full range** of what the pipeline must survive: perfect
convention, no convention, and everything between. Both free, neither dependent on any open decision.

**1 — One VRoid Studio export** — *the unambiguous-rig fixture.*

- **Where:** [vroid.com/en/studio](https://vroid.com/en/studio). Free, no paid tier. Windows/macOS via
  Steam, also iPad.
- **Why:** exports **VRM** (both 0.0 and 1.0 since v1.20.0), which carries an *explicit*
  `VRMC_vrm.humanoid.humanBones` map. It is the one input where layer 1 is guaranteed to succeed, which
  makes it the fixture that proves the VRM path works before we trust it on anything ambiguous. Also
  exercises spring bones — the hair-rig secondary motion the DOA models will want later.
- **Licence:** the creator sets their own terms of use for what they make, so a self-made avatar is
  unencumbered.
- **Caveat:** stylized/anime, not photoreal. This is a **pipeline fixture**, not content.

**2 — One MakeHuman/MPFB2 figure** — *the CC0 parametric fixture.*

- **Where:** MPFB2 installs **inside Blender** — Preferences → Extensions → search "MPFB" → Install
  ([extensions.blender.org/add-ons/mpfb](https://extensions.blender.org/add-ons/mpfb/)). Needs Blender
  ≥ 4.2; **5.2.0 LTS is installed here, so this works as-is.** Manual builds:
  [static.makehumancommunity.org/mpfb/downloads.html](https://static.makehumancommunity.org/mpfb/downloads.html).
- **Why:** answers whether a single-source strategy is viable *aesthetically*, which is the only part of
  the strategic question that cannot be settled on paper. Generating in Blender skips the conversion hop
  entirely, so it also isolates the extraction stage from the conversion stage during Phase 1 debugging.
- **Licence:** CC0 core assets — the cleanest available, and the only source here with no public-world
  concern at all.

Together with the four ports already on disk, that gives six figures spanning Rigify, Daz Genesis, two
custom game rigs, VRM, and MakeHuman — enough to know whether the discovery pipeline generalizes or is
being overfitted to one network's conventions.

---

## The conversion front door — headless Blender

`.blend` is essentially Blender's internal memory dumped to disk. There is no third-party reader worth
trusting and no browser will ever load one, so something must convert. The right something is Blender
itself, run headless:

```
Blender --background model.blend --python export_glb.py
```

### It is a universal front door, not a `.blend` workaround

Downloads arrive as `.blend`, `.fbx`, `.dae`, `.obj`, `.vrm`, `.glb`. Blender imports all of them. One
headless step normalizes the lot into the single format the client already renders — which is a much
stronger position than "please export to GLB first," and it is the reason to build this rather than push
the work onto the user forever.

It also puts the **export settings under version control** instead of in someone's memory: +Y up, apply
modifiers, texture size caps, and — critically — **in-place vs. baked root motion** (see *root motion*
below). A script makes that reproducible; a checkbox does not.

### Blender is free — there is no limited edition

Worth recording because it came up as a planning concern. Blender is entirely free and open source under
the GPL. There is no paid tier and no feature gating: the full Python API, `bpy.ops.export_scene.gltf`,
and `--background` are all in the stock build. The paid product people encounter is **Blender Studio**
(`cloud.blender.org`) — a subscription for training courses and production `.blend` files, not software.
**Nothing planned here is limited by using the free build.**

Installed here: **Blender 5.2.0 LTS**, at `/Applications/Blender.app/Contents/MacOS/Blender` — note it is
**not on `PATH`**, so the path needs to be a config setting with a `doctor` row rather than a bare
`which blender`.

### If Blender is absent

Relevant for a second machine, CI, or a future NAS scanner. The honest answer is that **for rigged
humanoids there is no adequate substitute**:

| Option | Covers | Why it is not enough |
|---|---|---|
| Require GLB/glTF only | the glTF family | zero cost — but `.blend` is impossible and the user exports by hand forever |
| `trimesh` (already a dependency) | OBJ, STL, PLY, some glTF | **meshes only — no skeletons, no skinning, no animation.** Disqualifying. |
| `assimp` via `pyassimp` | FBX, DAE, OBJ, many | brittle bindings; skinning/animation fidelity is patchy and version-dependent |
| `pygltflib` / raw JSON | glTF/GLB | fine for *reading* what we already have; converts nothing |
| **headless Blender** | everything, with real rig and animation fidelity | a ~3 GB application dependency, not on `PATH` |

Hence the split Daniel called: conversion is an **optional prerequisite step** requiring Blender; import
proper requires only a GLB and stays dependency-light. A machine without Blender imports GLBs fine — it
just cannot convert. Blender is therefore a soft dependency of **one CLI**, never of the world server.

`importer.py` deliberately carries no server dependency (stdlib, Pillow, lazy trimesh), so shelling out to
a 3 GB application does not belong inside it. Conversion wants its own module, called by the
`conjure-import` CLI *before* upload.

### Keep the original

Content-address and keep the source file alongside the GLB. Re-importing with better export settings must
never mean re-downloading — and for Open3DLAB in particular the **source page is the only place the licence
and attribution exist**. The importer already has `licence` / `attribution` / `creator` fields
(`ImportResult`); they need populating at conversion time, when that context is still in hand.

### What glTF does *not* carry

Expected to bite with Open3DLAB and Blender-native rigs. glTF transports the **deform** skeleton, skinned
meshes, morph targets, and *baked* animation. It does **not** carry IK constraints, drivers, bone
constraints, custom bone shapes, or bone layers.

Mostly fine — the deform bones are what we want. But a model whose posing story is "use the IK control rig
in Blender" arrives as a bare FK skeleton, so any pose must be authored as FK bone rotations, or baked into
a clip during conversion while the control rig still exists. **That is a conversion-time decision, and it is
irreversible afterwards.**

---

## The discovery pipeline

The architecture, in one line:

> **Import is slow, expensive, LLM-assisted, and human-confirmed once. It produces a durable artifact in
> the catalog. Runtime is pure data lookup and never calls an LLM.**

Everything below follows from that. The generous per-model budget is what makes it affordable, and the
"never in bulk" constraint is what makes a human confirmation step reasonable rather than a treadmill.

Five layers, cheapest first, each falling through to the next.

### 0 — Read what the porter already authored (free, exact, measured)

**Blender collections and visibility flags.** Added after measuring the sample models, where this alone
recovers the outfit vocabulary for three of four — semantically named, human-authored, no inference. Also
the armature/mesh binding graph (which skin is the humanoid one), object naming prefixes (`WGT-`, `DEF-`,
`MCH-`, `(drv)`), and unit settings.

The general principle is worth stating because it will keep paying: **before inferring anything, read what
a human already wrote down.** A porter who grouped meshes into `Mandarin Dress` and `Bunny Outfit` did the
semantic work already; spending a vision model to rediscover it would be both slower and worse.

### 1 — Known conventions (free, exact)

A lookup table of bone-naming conventions. VRM's `VRMC_vrm.humanoid.humanBones` is an **explicit** map —
when present we have simply been handed the answer. Then Mixamo (`mixamorig:Hips`), Rigify
(`DEF-`/`ORG-`), Unreal (`pelvis`, `spine_01`, `clavicle_l`), Daz, ReadyPlayerMe (Mixamo names).

**Measured hit rate on the samples: two of four.** Rigify catches Eve, Daz Genesis catches Grace; the two
DOA ports match nothing. Worth building — it is a lookup table — but it is the cheap win, not the plan.

**Built 2026-09-03** (`figures.CONVENTIONS`), with two rows: Mixamo, and the `.L`/`.R` suffixed scheme
two free asset-pack characters share. Deliberately only conventions verified against a file on disk —
Rigify and Daz rows are NOT included even though this document names them, because layer 2 already
handles Grace and Yuffie correctly and an unverified table row could only make that worse. Adding a row
is the extension point; adding one blind is how a control bone gets mapped over its deform bone.

### 2 — Topology and geometry (free, needs no names)

A humanoid skeleton has an unmistakable graph shape: one root; a chain rising to a leaf at the top
(spine → neck → head); two symmetric chains branching high (arms); two descending (legs). Bind-pose X sign
gives left/right; bone lengths order upper vs. lower limb. This is what Unity's avatar auto-mapper does.

Works on rigs whose names are gibberish. Fails on unusual topologies (tails, digitigrade legs, extra
spine segments, quadrupeds).

### 3 — LLM labeling (a genuinely good fit)

Given eighty bone names — possibly `Bip01 L UpperArm`, possibly `j_sk_kosi`, possibly Japanese — mapping
them onto a standard humanoid set is a **text-labeling task with a checkable answer**. That is a strong LLM
job rather than a speculative one, and the checkability (layer 5) is what makes it safe.

Same shape for grouping mesh names into outfit slots.

### 4 — Multimodal verification

Blender is already in the pipeline and renders headlessly, so images are nearly free. `conjure/captioner.py`
already establishes the seam: a pluggable `Captioner` protocol over Gemini multimodal, with a
`FakeCaptioner` for tests. The same shape extends here.

- Render front / side / three-quarter → *is it upright? which way is it facing? adult or child? how tall?*
  Facing alone justifies the pass, given the +Z scar above.
- Render **once per mesh with that mesh isolated** → *which of these is the jacket, the hair, the shoes,
  the body underneath?* This answers the outfit question **visually**, without needing mesh names to be
  sensible — which they will not be.
- Apply the candidate bone map, drive it to a **T-pose**, render → *does this look correct, or is something
  twisted?* This verifies the map itself, and is what makes the rest trustworthy.

> Synergy worth noting: a headless GLB→PNG renderer is exactly what
> [*Visual model embedding via rendered thumbnails*](./library.md) needs and does not have. Building this
> hands that item its renderer for free.

### 5 — The validator: LLM proposes, geometry disposes

**The discipline that makes the LLM safe.** A proposed bone map is checkable in pure maths against the bind
pose:

- is the proposed `hips` an ancestor of both feet **and** the head?
- is `leftHand` actually on the +X side?
- do proposed mirror pairs mirror across X within tolerance?
- are limb proportions plausible (upper arm ≈ lower arm, both shorter than the spine)?

This validator is **pure Python over the glTF JSON — fully unit-testable with no headset**, which matters
enormously: it is the one part of this feature that *can* be tested. An LLM's wrong guess should die in a
geometric assertion, not surface as a figure whose elbow bends backwards three weeks later.

The lesson from `grab`'s mode fiasco applies directly: **a silent fallback to a plausible default is not a
safe default for something nobody can see.** An unverifiable bone map must fail loudly, not degrade.

### 6 — One human confirmation

Rendered T-pose plus proposed outfit slots, shown back once; on yes, frozen into the catalog `attributes`.
This is where "not in bulk" pays for itself, and it is cheaper than any amount of additional automation.

### What gets stored

Everything above lands in the catalog's JSON `attributes` bag — the extension point `importer.py` was
explicitly designed for ("kind-specific fields ride the catalog's `attributes` bag"), so **no schema
change**. Sketch, not settled:

```jsonc
{
  "humanoid": { "hips": "<nodeName>", "leftUpperArm": "<nodeName>", … },
  "humanoid_source": "vrm" | "convention:mixamo" | "topology" | "llm",   // provenance matters
  "confirmed": true,                                                     // a human said yes
  "height_m": 1.72,
  "facing": "+z",
  "clips": [ { "name": "walk", "duration": 1.2, "in_place": true }, … ],
  "slots": { "torso": { "show": [...], "hide": [...] }, … },
  "morphs": [ … ]
}
```

Recording `humanoid_source` is deliberate: a VRM-derived map and an LLM-guessed one warrant different
trust, and the field is what lets a later bug be attributed rather than guessed at.

**A useful property of GLB:** the node tree, skins, morph targets, clip names, materials, and the VRM
extension all live in the **JSON chunk** — reachable with stdlib `struct` + `json`, no new dependency.
trimesh stays for the bbox only.

---

## Outfits — how they actually work

**Answered by measurement** (finding 1 above): in these models an outfit is a **Blender collection of
separate meshes bound to the shared armature**, with `hide_viewport`/`hide_render` marking the worn set.
Mechanism 1 below, with the grouping already authored by the porter.

The three mechanisms in general, which downloaded characters usually **mix**:

1. **Separate meshes on a shared armature** — most common. The jacket is its own mesh skinned to the same
   bones; in glTF, several `nodes` each with a `mesh`, all referencing the same `skin`. Changing outfits is
   showing and hiding meshes. *This is why outfits come before poses: it is the easiest real capability in
   the feature.*
2. **Morph targets (shape keys)** — glTF `primitives.targets` with `weights`. Mostly faces and body shape;
   sometimes used to shrink the body *under* clothing.
3. **Material variants** — `KHR_materials_variants`, or simply multiple materials. A texture swap, not a
   geometry swap.

**The gotcha: poke-through.** Show a shirt without hiding the torso beneath it and the body pushes through
the cloth. So an outfit is almost never one toggle — it is a **slot holding a set of meshes to show *and* a
set to hide**. Which is precisely why the per-mesh visual grouping pass earns its cost: it converts an
opaque list of mesh names into named slots with coherent combinations, once.

---

## Runtime — the `figure` component

### Where the motion lives

Mapped onto the existing sync tiers ([`specs/dynamics.md` §2](../specs/dynamics.md)), it falls out cleanly:

| Motion | Tier | Why |
|---|---|---|
| Dance, idle, repetitive loops | **A** | `f(sharedClock, clipName, startTime)` — zero runtime sync; every headset plays the identical clip |
| Touch / proximity reaction | **B** | broadcast the touch, each headset runs its own response — `water`'s exact pattern |
| Walking a **scripted path** | **A** | the *path* is the shared state; position is `f(clock, path)` |
| Walking driven by live input | **C** | must commit — a late joiner has to find the figure where it actually is |

That third row is the good news, and it is just *sync causes, never effects* applied again: **a walk along a
known path needs no sync at all.** Locomotion is only expensive when it is genuinely reactive.

### Not events, for the durable part

A figure that starts dancing must **still be dancing** after a reload or a peer joining, and §1's invariant
is that simulation state is shared. Events do not survive a reload, so an event-only design breaks
late-joiners.

So the durable state lives in a **`figure` component on the model entity itself** — which clip, its phase,
pose overrides, outfit selection — persisting, syncing and replaying on the existing patch/snapshot path
with no new storage model. The bus carries the tier-B reactive layer *on top*, exactly as `water` does.

### Keep the state semantic — this is what makes personas possible later

Puppets first, personas later (decided). The consequence **now**: the figure's persisted state must be
**declarative and semantic** — a named clip, a named pose, a named outfit slot — never raw bone
quaternions. When a persona later expresses intent ("look worried", "sit down"), it addresses the same
vocabulary the puppet layer already speaks. If the durable state were quaternions, the persona layer would
have to invent them and nothing would be reusable.

### Hazard: the mixer rewrites bones every frame

**The `grab` derived-frame lesson, applying to a completely different subsystem.** Something *does* rewrite
a model's sub-node transforms every frame: the animation mixer. If a pose override and a playing clip both
touch the same bone, the mixer wins every frame and the pose silently does nothing — the same failure shape
as writing a transform that `_pinSky` overwrites two seconds later.

Two ways out, to be chosen **before** writing it rather than discovered in the headset:

- poses compose *after* `mixer.update()` as an additive layer, or
- clips and poses are mutually exclusive by construction.

### Hazard: root motion

If a walk clip has translation baked into the root, the figure drifts *inside* its own entity and the
entity transform **lies about where it is** — `grab` grabs the wrong place, the plane-relative anchor is
wrong, and a peer sees it somewhere else. Standard fix is in-place clips with the entity driven separately.
This is decided at **conversion** time, which is another reason conversion settings belong in a script.

### Open: `/module` cannot attach to an existing entity

`/module` always creates or reuses **its own** entity (`server.py:4537`). There is no way to attach a
component to an entity that already exists, which is exactly what a `figure` component on a placed model
needs. Options:

- a `target` param on `/module`, or
- its own owner-gated endpoint, mirroring `/manipulate` and `/world_frame`

Leaning toward the second: the tool surface below is figure-specific anyway, and `/module`'s
create-or-reuse semantics do not fit "decorate a thing that is already there."

### A-Frame has no animation mixer

`animation-mixer` is `aframe-extras`, not core A-Frame 1.5. The repo vendors nothing but A-Frame itself, so
a small purpose-built component over `THREE.AnimationMixer` is likely better than the dependency — and it
has to be custom anyway to handle the clip/pose composition above.

---

### Device run 2026-09-03b — "add grace" gives you an unposable Grace

Reported: `add grace in front of me` → `raise her right arm` → *"this Grace model doesn't have a
poseable humanoid skeleton"*. Three separate things, and only one of them is a bug in posing.

**1. The removal worked; the director lost track of its own placement.** Three `remove_entity` calls, all
`found=true`. Sixty seconds later it read `query_world`, found the Grace it had *just placed*, concluded
the placement had failed, and placed a second one. Not a system fault — but a good fixture for the
utterance-layer harness, which would catch it as "asked for one figure, got two".

**2. `search_library` gives the director no way to choose.** Six near-identical Graces came back as bare
labels; it took the first. That one, `grace_ashcroft`, is the original 348 k-triangle conversion imported
*before* inference existed, so it carries no bone map at all. Search hits for rigged models now say
`[figure 1.76 m, 348k tris]` — the two facts that actually distinguish them.

**3. The real finding: a catalog row is a snapshot of what we UNDERSTOOD about a model, not of the
model.** The dev library holds thirteen figures and they disagree about which era of this code measured
them:

| | in the library | what it means |
|---|---|---|
| no map at all | 4 | imported before inference existed — **unposable** |
| a map today's validator REJECTS | 2 | inferred before conversion rebuilt the deform hierarchy: the forearm hangs off the armature root, so rotating the upper arm leaves it behind. **The zig-zag arm, cached.** |
| a good map, no anatomical frame | 4 | pre-2026-09-02 — poseable, not aimable |
| current | 3 | |

So placement now **re-measures anything stamped older than the current revision** (`figures.FRAME_REV`)
and writes the result back: a map is inferred if missing, RE-inferred if the stored one no longer
validates, and cleared rather than kept if nothing valid can be recovered. A stated (VRM) map is never
second-guessed. Dry-run over the live catalog: four gain a map, two are repaired, one is kept as stated,
six are already current. Nothing needs re-converting or re-importing.

> A version stamp rather than "does this row carry the keys today's code needs", because the check that
> mattered was not a missing field — it was **the validator getting stricter**, which no key can express.

**And the validator gained the check that makes that possible.** `validate()` asked where joints ARE:
sides, vertical order, ancestry of the feet, limb proportions. It never asked whether **moving one moves
the next** — so a map whose forearm is not below the upper arm passed as clean, which is exactly how the
zig-zag shipped. A limb must now be a CHAIN, and the rule separates the two bad maps from the eleven good
ones with no threshold and no false positives.

Deliberately **limbs only**: conversion re-parents the trunk onto a torso control, so `spine` legitimately
stops being a child of `hips` on both Daz rigs while the map stays correct and poses correctly on device.
Including the trunk would have rejected two maps that work — the same mistake the old
hips-ancestor-of-head check made, recorded above as a fix and nearly repeated here within the hour.

### Device run 2026-09-03c — joint limits, because the vocabulary could ask for the impossible

`aim` works. Two poses looked wrong, and reading the log showed the system had done exactly as it was
told — the requests were the problem:

```
"raise grace's left arm"        -> {leftUpperArm: {aim: up}, leftLowerArm: {aim: up}}
"bend saka's right leg backward"-> {rightUpperLeg: {aim: back}, rightLowerLeg: {bend: 90}}
```

Aiming the forearm "up" as well as the upper arm folds the elbow 180° behind her head — "point the
forearm at the sky" while the upper arm already points there means bend it right back. And `aim: back`
on a thigh is **90 degrees of hip extension**, against the ~20 a person manages, with a knee bend in the
hyperextension direction on top. Rendered from the logged calls, both reproduce exactly.

> **The vocabulary could express poses a body cannot make, and executed them faithfully.** Nothing in the
> system knew that an elbow does not bend sideways.

**Limits are per SEMANTIC bone**, which is the dividend a semantic vocabulary keeps paying: one table is
correct for Saka, Grace, Yuffie and everything after, exactly as one `bend` is. They are generous on
purpose — they exist to exclude the grotesque, not to enforce realism on a puppet: where a real hip
extends 20°, this allows 35.

They **ride with the frame** rather than sitting beside it. The runtime clamps client-side and the render
pipeline clamps in Python, so shipping the numbers means one table instead of two that drift.

And a request past a limit lands AT the limit and **says so** — `/figure` resolves the pose once more
purely to report it, and the tool relays *"Joint limits applied: rightUpperLeg.bend -86° → -35°"*. A
clamp nobody is told about is the silent-degradation failure this document keeps warning against; a clamp
that answers back is feedback the director can act on. Measured on the two reported poses:

| request | before | after |
|---|---|---|
| `leftLowerArm aim up` | elbow folded behind her head | `spread +135° → +8°` — arm raised nearly straight |
| `rightUpperLeg aim back` | thigh horizontal behind her | `bend −86° → −35°` — leg extended behind |
| `rightLowerLeg bend 90` | knee hyperextended | `bend +90° → +5°` — shin straight |

Two things this cost, both worth recording because both were invisible until the decomposition existed:

- **`bend` and `spread` were not orthogonal.** Both are perpendicular to the bone, but not to each other:
  an A-posed forearm rests slightly forward, which tilts them ~8° apart. Harmless while the axes are only
  ever used one at a time — and wrong the moment a rotation is read BACK out of them, which is what
  clamping does. A legal 90° elbow bend decomposed as 16° of impossible elbow abduction and was clamped.
  The frame is now orthonormalized at measurement time, so it can be read in both directions.
- **The shoulder is barely limited, deliberately.** Rest-relative bounds only work where rest IS the
  anatomical neutral. For hips, knees, ankles and the trunk it is, on every rig measured. At the shoulder
  it is not, and the rigs disagree by 48° — a T-posed arm brought down to the side is an ordinary −90° of
  spread that a tight bound would clamp. Only the twist has a neutral all three agree on, so only the
  twist is really constrained.

Also: **aim the limb, not every bone in it.** The tool description now says so outright, since aiming
both bones of an arm is what produced the fold. That is the third description change made to steer the
director, and — still — nothing measures whether any of them worked. See slice 2.

### Ingest paths that disagree about how hard they look (2026-09-03d)

Three rigged characters sat in the catalog as **props** — `Animated Woman` twice (41 and 62 joints) and
`Steve` (32). Not a figures bug: they arrived through the **Poly Pizza fetch path**, which recorded a
triangle count and a bounding box and never looked at the skeleton. So they were normalized to 1.8 m
instead of kept at life size, unmarked in search, and unposable.

That is the same shape as the catalog-revision finding earlier the same day — two paths into the library
that know different amounts about a file — so the fix goes in the **one write-through they share**
(`_catalog_asset`): any model catalogued without extraction gets extracted there, once, whatever fetched
it. Plus `ctl refresh-models`, the batch form of what placement already does one model at a time, for
after a build that changes what extraction knows.

**And the interesting half: inference refused all three, correctly.** It produced obvious nonsense —
`leftFoot` and `leftLowerLeg` both on `RightToeBase` — and `validate()` threw it out, which is the
validator doing exactly its job. The cause is layer 2's stated weakness, met for the first time in the
wild: these characters are bound with their **arms at their sides**, so the hands are no wider than the
feet (±0.69 against ±0.61) and "the widest joints are the hands" collapses. Every sample so far had been
T- or A-posed.

> **`Animated Woman` is bone-for-bone Mixamo** — `Hips`, `Spine`, `LeftArm`, `LeftForeArm`, `LeftHand`.
> [Layer 1](#1--known-conventions-free-exact), the convention table, has never been built, and it would
> map that model exactly and for free. Two of the three would probably still need layer 2 or 3, but the
> cheapest layer in the pipeline is now the one with a concrete case waiting for it.

### `bend` means flexion, not "forward" (2026-09-03e)

With limits in, the director walked straight into the one joint where the geometric rule and the English
word disagree:

```
"bend her left knee"  -> {leftLowerLeg: {bend: 90}}   -> clamped to +5°
builder: "the knee is already at its limit in that direction — it can't bend much further back from rest"
"bend her knee back"  -> refused again
builder: "Knees anatomically only bend one way, so the system is enforcing that."
```

Both statements are true and the conclusion was wrong: it had asked for **hyperextension** and read the
clamp as "this knee is out of travel". `bend` was defined as *the far end swings forward*, which is a
geometric rule — and it coincides with flexion at the hip, the elbow, the spine and the neck, and is
exactly backwards at the knee. The tool description even listed "bend a knee" under *forward (+)*.

So `bend` now means **the way the joint folds**: elbow forward, knee backward, hip forward, spine
forward. One bone needs the axis negated to make that true (`_FOLDS_BACK`), and that is the anatomical
definition of flexion rather than a special case bolted on. Same principle as `spread` being side-aware —
**the mirroring belongs in the frame, not in the caller's head.**

The clamp message also says which way now: `bend -90° → -5° (it folds the other way)`. "→ +5°" on its own
reads as *nearly at its limit*, which is precisely the sentence the director talked itself into.

**And a real bug came out of the fix.** Asked for `bend: 200`, the clamp reported `+200° → -160° → -5°`
and invented a phantom `turn +360°`. Two causes, both from recovering a request out of the rotation it
produced: 200 degrees and −160 are the *same quaternion*, so the decomposition read the request back
inverted and clamped it to nearly straight; and the twist quaternion was left with a negative w, which
`2·atan2` reports as a full turn. Numbers are now clamped as NUMBERS wherever the caller gave one, and
only an `aim` — which arrives as a direction, not an angle — goes through the decomposition at all.
`bend: 200` clamps to `+155°`, which is what was meant.

> The general shape, and it is the third time in this document: **a value recovered from a
> representation is not the value that was supplied.** Keep the caller's own number where you have it.

### Layer 1 built, and three models joined the cast (2026-09-03f)

The convention table finally has a reason to exist, and it took twenty minutes once there was a case.
`Animated Woman` is bone-for-bone Mixamo; `Animated Woman` (the other one) and `Steve` share a
`.L`/`.R` suffixed scheme from some free asset pack. Only conventions **verified against a real file**
are in the table — a speculative row cannot be checked, and a name that happens to match is exactly how
a control bone gets mapped over the deform bone it drives.

| model | layer | result |
|---|---|---|
| Animated Woman | `convention:mixamo` | 22 bones |
| Animated Woman (2) | `convention:dot-side` | 18 bones |
| Steve | `convention:dot-side` | 17 bones |
| Grace, Yuffie | `inferred` (layer 2, unchanged) | 21 bones |
| Saka | `vrm` (stated, unchanged) | 54 bones |

Names are tried first and inference is not even run when they hit — it reads every vertex weight in the
file, which is not work to do speculatively. Layer 2 still owns everything the table has never seen.

**Two changes were needed to make the table pay, and the second is the more valuable.**

**A map may now be partial.** Both `Animated Woman` models and `Steve` have a `Foot.L` that is an IK
TARGET parented to the armature root, sitting beside a `PoleTarget.L` — rotating the shin would leave it
behind. `validate()` caught it (the chain check, one day old), but the whole map was then thrown away
over an ankle. `prune_map` now drops the offending bone and everything below it on that chain — the
conservative direction, losing a bone rather than gaining a lie — and completeness is judged against
`REQUIRED_BONES` rather than all of `CORE_BONES`, because plenty of rigs have no toes, no clavicle and
no separate chest. What survives is a map that poses everything it claims to.

**And a bounds bug in `glb_bounds`, which is the trimesh bug wearing the opposite coat.** A skinned
mesh's vertices are in skin space and must not take the mesh node's transform — that was the fix in
Phase 0. But they reach the world THROUGH THE JOINTS, so a scale on the armature, or baked into the
inverse bind matrices, does apply. `Steve` carries a `CharacterArmature` scaled ×100 and `Animated
Woman` a ×100 inverse bind, and both were recorded at a couple of centimetres. Now that the fetch path
marks them as figures, "keep life size" would have placed a 1.3 cm man.

> The rule stated once, since a version of it has now been wrong three times: **a skinned mesh's extent
> comes from neither its node nor its vertices alone — it is the vertices as the JOINTS place them.**

**And a scale factor is not enough to say that.** Reported from the headset the same afternoon — *"wow,
she's huge"* — a figure placed at roughly 9 m. Scaling the accessor box by the skeleton's scale fixed
`Steve` and one `Animated Woman` and was still wrong for the other, because several rigs author every
body part as a small cluster near the ORIGIN and let each joint carry it into place. Their accessor
boxes read 3.7 mm and 1.3 cm against true heights of 1.80 m and 2.69 m, and no single factor recovers
that: the vertices have to actually be skinned. `glb_bounds` now does, sampled to fifty thousand
vertices, and agrees with a Blender render to within a few per cent on every figure in the library —
including reproducing Grace, Saka and Yuffie's existing numbers exactly.

| | accessor box | scaled by the skeleton | skinned | Blender says |
|---|---|---|---|---|
| Animated Woman | 0.048 | 4.82 | **5.21** | 5.21 |
| Animated Woman (2) | 0.0037 | 0.37 | **1.80** | 1.80 |
| Steve | 0.013 | 1.31 | **2.53** | 2.69 |
| Saka | 1.5455 | 1.5455 | **1.5455** | 1.5455 |

Three wrong answers in a row, each more sophisticated than the last, and the giveaway each time was the
same: **a number that disagrees with a render is a number, not a measurement.**

**Which exposed the last assumption: not every rigged model is authored metric.** Correctly measured,
the three come out at 5.21 m, 1.80 m and 2.53 m — one of them right, two a style rather than a
measurement. So life size is honoured only within a plausible human range (`HUMAN_HEIGHT_M`, 0.5–2.5 m);
outside it a figure is normalized like anything else, but still by HEIGHT. [Open question
6](#open-questions) asked for exactly this clamp before a source needing it turned up. One did, then two
more.

### The library already contains animation (2026-09-03g)

Discovered while trying to render the three newly-mapped models: **they ship clips.** Ten on `Animated
Woman`, twenty-four on the other, eighteen on `Steve` — `Idle`, `Walk`, `Run`, `Jump`, `Death`, `Punch`,
`Duck`, `HitReact`, `Gun_Shoot`.

That is a direct answer to [open question 3](#open-questions), which has read "the models ship no
animations at all, so clips must be sourced and **retargeted**" since the first measurement — true of the
five `.blend` ports it was based on, and false of the library as it stands today. These clips are already
authored against their own skeletons, and those skeletons now have humanoid maps. **A first
`animate_model` could be built and demonstrated without Mixamo, without FBX, and without retargeting
anything.** Retargeting remains the hard general problem; it is no longer the price of admission.

It also explains an hour of confusion, and the lesson is one this document keeps relearning. Posing
`scripts/pose_test.py`'s figure stopped working: the pose was written correctly into the GLB's own node
rotations — verified by forward kinematics, and the same bytes the runtime consumes — and the render
came out identical to the unposed one, byte for byte. Two causes stacked:

- **A model's own clip overrides everything.** Blender assigns one on import and it drives the bones
  over whatever the rest pose says. The figure was standing in frame 1 of `Idle`.
- **Blender's importer reads a joint node's TRS as the bone's REST**, not as a pose, and reconciles the
  difference silently. So even with the clips cleared, posing the file the way the runtime poses it
  renders as if nothing had happened.

The fix is to emit the pose as a one-keyframe **animation** as well as node rotations — an animation
channel is the one thing the importer applies over everything else, which is exactly what the models'
own clips had just demonstrated. `pose_test` also frames on the posed skeleton now rather than on mesh
bounding boxes, which are rest-shaped and cropped the raised arm being checked.

> Three renders in a row were "obviously" wrong about the geometry, and the geometry was right every
> time. **When a render and a computation disagree, suspect the renderer's import assumptions before the
> maths** — the artifact is only evidence once you know what it is an artifact OF.

### An IK foot has to ride the leg (2026-09-03h)

Reported after the three asset-pack characters went in: raise a leg and on two of the three *"their feet
remain glued on the floor and the model stretches from the feet to the raised ankle"*.

Measured, and unambiguous: on both, `Foot.L` **carries vertex weights and its parent is the armature
root**, beside a `PoleTarget.L`. It is an IK foot. The third character is Mixamo-named and has her foot
properly under her shin, which is why she was fine.

`prune_map` already refused to call such a bone an ankle — rotating it poses nothing — but dropping it
from the map says nothing about the mesh hanging off it. So `follow_bones` now records what to do
instead: the bone RIDES the last joint above it that is in the chain, at the offset it holds in the bind
pose. A parent constraint, evaluated wherever the pose is applied — in `figure.js` after the rotations,
and by re-parenting the copy `pose_test` renders.

**The file's own hierarchy is left alone**, which is deliberate: those characters ship 10–24 baked clips,
and re-parenting a bone would silently change what every one of them means. A constraint applied at pose
time costs nothing when no pose is set and leaves the clips playable — which matters now that the clips
are the library's only animation content.

**Generalised 2026-09-03, after the same symptom arrived on HANDS.** Trish's arms rose and her hands
stayed put: her fingers hang off `Fist.L` off `hand.ik.L` off `master`, a level deeper than the feet. So
the rule is no longer about chain links between mapped bones but about ORPHANS — any deform bone that no
mapped bone can move, walked up to the top of its detached subtree, riding the nearest mapped joint. Two
guards it needed, both found by measurement:

- **never ride your own descendant.** Being an orphan is about what is above you; a torso control with
  the whole skeleton below it is not a detached extremity, and `Body` was one step from following the
  `Hips` it parents on two rigs at once.
- **not across the body.** Distance alone picked the OTHER foot on a narrow stance, so a left ankle
  rides a left knee.

**And it reached nobody, because the version stamp was not bumped.** Every row in the library was
already marked current, `refresh-models` found nothing to do, and the feet stayed glued — while the code,
the tests and the renders all said the fix worked. `FRAME_REV` exists for exactly this case and adding a
derived field is exactly when to touch it; a tripwire test now pins the derived-attribute list and the
revision to each other so the next one cannot be forgotten quietly.

> **A fix that is not versioned has not shipped.** Everything downstream of a cache believes the cache.

Two more bugs found on the way, both the same kind of assumption:

- **The bind offset must be captured from the BIND pose**, not from the skeleton at the moment the
  constraint first runs. Read live, it measures the offset *after* the limb has moved, and the bone never
  budges — it looked exactly like the fix having no effect.
- **Bones carry scale.** The re-parenting maths used a rigid inverse (transpose the rotation, negate the
  translation), which is true of every rig converted here and false of the asset-pack ones: their
  armatures sit at **scale 100**, so the inverse was wrong by ten thousand and the render came out blank.
  A general affine inverse, and the local transform written as a `matrix` rather than TRS.

### Two new models, and what each one broke (2026-09-03i)

`Trish_model.blend` (Genesis 8, 155 MB → 30 MB in 48 s) and `DOA_-_Tamaki.blend` (293 MB → 14 MB in
30 s). Recipes, since the `--collections` argument is the one manual input:

```
Trish   --collections "Genesis 8 Female Meshes,Suit"     # dressed;  body only: drop ",Suit"
Tamaki  --collections "Kasumi,Collection 2"              # the rig is named Kasumi_rig; 232 widgets dropped
```

**Trish mapped to nothing at first, for two reasons**, both now fixed and both general:

- She ships a **679-joint hair-and-cloth rig beside her 362-joint body rig**, and inference took "the
  skin with the most joints" as the body — putting her elbow and knee on the same strand of hair. That
  is [open question 12](#open-questions), and the answer is that there is no heuristic: `best_humanoid`
  tries each skin, likeliest first, and keeps the one whose skeleton VALIDATES as a humanoid. Vertex
  count is no better than joint count — her single hair mesh outweighs her body and all her clothes.
- Her bones are named exactly as Grace's and Yuffie's are, because that is what OUR conversion emits, so
  layer 1 gained a `rigify-fk` row. It also fixed a defect that had been open since Phase 2: all three
  now map `leftHand` to `hand.fk.L` rather than to the FINGERTIP shape inference kept choosing.

**Tamaki imports, displays, and cannot be posed**, honestly. She is a stock modern Rigify rig, so the row
learned the second spelling (`upper_arm_fk.L`), her map validated clean — and posing her did nothing,
because her FK controls have a **deform reach of zero**. Her DEF bones are linked to them by constraints
glTF drops, and this conversion did not rebuild that hierarchy the way it does for the Daz ports. The
validator now catches exactly this (a mapped limb bone must move some geometry), so she reports no usable
map rather than accepting poses and ignoring them.

> **Making Tamaki posable is conversion-side work**: find why `blend_to_glb`'s constraint-graph rebuild
> fires for Grace and Trish and not for her. Hitomi and Leifang are the same DOA family and probably sit
> behind the same fix.

### The materials that are still wrong, and why (2026-09-03j)

The colour-image rule fixed Trish outright (13 unresolved materials → 3). It did **not** fix two others,
and the reason is worth recording because it is a different fault wearing the same face:

| | material | texture the exporter chose | mean |
|---|---|---|---|
| Grace | `BODY---legs` | `feet pressed fix5 clip` | **0.98** — a white clip mask |
| Yuffie | `Body-1.002`, `Torso`, `Head` | `TextureBakeMask` | **0.05** |
| Yuffie | `Legs-1.002` | `Sole_Blusher` | **0.11** |

These materials **do** export a base colour; the exporter simply reached a MASK first. So they never
enter the unresolved set, and the colour-space rule cannot rescue them either: `BODY---legs` carries
**17 distinct sRGB images** (sweat, dirt, condensation, skin detail) and Yuffie's torso 12. There is no
unique answer to pick.

Two detections were tried and **both rejected**:

- **Flatness.** Does not separate them: the white clip mask has soft edges (variance 0.013) while
  Grace's perfectly good eyebrow texture is nearly uniform (0.002). It would flag the good one and miss
  the bad.
- **Brightness.** Detects correctly — 0.98 and 0.05 against 0.26–0.64 for every real diffuse measured —
  but routing the flagged materials to the bake fixes nothing, because those bakes come out black (9 of
  9 on Yuffie). White becomes grey; black stays black. And it would flag genuinely dark or light
  materials, so Grace's black leather trousers (~0.05) would bake, fail, and turn grey — a regression on
  a conversion that currently works. Reverted for no measured gain.

Also learned, both of which cost a cycle: **the exporter strips the extension** from image names
(`feet pressed fix5 clip` for a datablock called `…clip.png`), and **`img.pixels` on a file-backed image
reads all zeros** until it is decoded, which made a pixel test quietly answer "flat black" for every
texture in the file. Sample a 64px `img.copy()` instead — reading a 4K buffer into Python is half a
gigabyte.

**The pelvic patch is a third fault, and not swappable content** (checked 2026-09-03, on the hypothesis
that these are alternates you have to pick between). On both models the genital materials sit **on the
main body mesh**, not on an alternate object with a visibility flag — there is nothing to select:

```
Trish   Genitalia-1, Anus-2    images: Lara_Torso_B.jpg, Lara_Torso_S.jpg, Puspa 1002 NM.jpg
                               ...i.e. the torso's bump, spec and normal, and NO colour map
Grace   GENS---torso, .Anus    images: none at all
```

In Daz a genital geograft samples the TORSO's diffuse; these ports never assigned one, so the material
reaches the exporter with no base colour, the bake gives black, and the fallback fills it with grey.

That suggests a third rung, and a measured one rather than a named one: **a material with no colour image
of its own can borrow from a material on the same mesh that shares its OTHER maps.** Trish's genitalia
share all three of the torso's non-colour maps exactly, which is proof they are one texture set — no name
matching needed. Grace has nothing to compare, so she would need the weaker fallback of "the dominant
colour image on this mesh", which for a body mesh is the torso map. Not built.

**Two ways forward, neither taken:**

1. **Name affinity within the material.** `BODY---legs` sits beside `BODY---legs.S.jpg` and
   `BODY---legs__sweat.B.jpg` — the material's own stem appears in its images, so preferring the sRGB
   image that shares it would likely land correctly. A name heuristic, which this document avoids on
   principle, but a WITHIN-material correspondence rather than a cross-rig convention, which is a much
   safer kind. Half an hour to try.
2. **Fix it at source** — one texture assignment per material in the `.blend`. Two models, ten minutes
   each in Blender, permanently correct, and it teaches nothing.

## Aiming, evaluation and named poses

The three slices the 2026-09-03 device run calls for, in order. Designed here before any of it is built,
because the first two are cheap only if their scope stays honest and the third has a structural gap in it
that is easy to paper over badly.

**Slices 1 and 2 are built** (2026-09-03 and 2026-09-05). What the harness measured on its first runs —
including the two places this design was wrong — is under
[*What the harness measured*](#what-the-harness-measured-2026-09-05).

Read them as one argument: **1** removes the guessing, **2** is the only way to know it stayed removed,
and **3** is the first capability the rig-independent vocabulary actually buys — as opposed to the bugs it
prevents.

### 1 — `aim`: absolute directions, because rest poses differ

`bend`/`spread`/`turn` are **relative to rest**, which is right for an adjustment ("bend the elbow a bit
more") and wrong for a destination ("arm up"). `aim` is the destination form:

```jsonc
{"rightUpperArm": {"aim": "up"}}       // up | down | forward | back | out | in
{"leftUpperArm":  {"aim": [0, 1, 1]}}  // or a body-space vector, for anything between
```

The vocabulary is **fixed and model-independent** — the same six words on every figure and every limb.
What varies per model is arithmetic the director never sees: each bone's rest direction is already
measured (`bone_directions`), and the delta is the shortest arc from it to the requested direction. Saka's
arm rotates 90°, Grace's 138°, from the identical request. That is the same move the bone names made, one
level up: one word for every rig, with the per-rig fact hidden in metadata no LLM reads.

Details that have to be decided now rather than discovered:

- **The 180° case is degenerate and must be resolved deliberately.** A hanging arm aimed `up` is a
  half-turn with no unique axis, so the shortest arc is undefined. Resolve it in the **frontal plane** —
  rotate about the body's forward axis, i.e. raise through the side, the way a person does. Falling into
  an arbitrary axis here would produce an arm swung through the torso, which is exactly the kind of
  plausible-looking wrongness this feature keeps producing.
- **`out` and `in` are side-aware**, like `spread`, so a symmetric request stays symmetric with no signs
  for the director to get wrong — the failure measured above.
- **Aim is relative to the parent chain.** Aiming the upper arm swings the whole arm rigidly with the
  elbow straight, which is what "raise her arm" means. Aiming a forearm means "relative to the upper
  arm", not to the world. Worth stating in the tool description, since it is the one place the mental
  model can break.
- **It sets direction, not twist.** `{"aim": "up", "turn": 30}` is the full expression.
- **Aim the limb, not every bone in it.** Aiming a forearm as well as an upper arm folds the elbow;
  measured on device, and now stated in the tool description.
- **Limbs only.** `aim` points a bone along its own length; on a head that would mean aiming the top of
  the skull, which is not what "have her look left" means. Head, neck and spine keep the relative axes —
  and head `turn` is already confirmed correct on all three rigs.
- **Not world-space targeting.** "Reach for that chair" is tier 3 below.

What ships: the per-bone axes payload gains the bone's **rest direction** and the **body frame**, both in
parent space, so the client can resolve an aim itself. The stored state stays semantic — `{"aim": "up"}`,
not a quaternion.

And the tool description gains **worked examples**, including a symmetric pair carrying the *same* sign on
both sides. A one-line statement of the convention demonstrably lost to the model's mirror-by-negating
reflex; an example of the exact shape it gets wrong is the cheapest counter. Whether that works is not
knowable without slice 2, which is the point of slice 2.

#### Built 2026-09-03

Shipped as designed, with one addition worth naming. **Verified in render:** the same
`{"rightUpperArm": {"aim": "up"}}` puts the arm straight up on Saka and on Grace — 90 degrees of travel on
one, 138 on the other — and every named direction lands the bone within 0.1° of where it was asked to
point, on all three rigs.

| | Saka (T-pose) | Grace (A-pose) | Yuffie (A-pose) |
|---|---|---|---|
| upper arm rests at | 0° | −48° | −46° |
| rotation for `aim: "up"` | 90° | 138° | 136° |
| lands within | 0.0° | 0.0° | 0.0° |
| axis of that rotation | the body's forward — through the side, not through the torso | | |

The addition: **a shared golden fixture**, `tests/js/fixtures/figure-pose-golden.json`, read by both
`tests/test_figures.py` and `tests/js/figure.test.js`. Resolving a pose now exists twice — in Python,
which renders the verification images, and in the client, which drives the headset — and that is only
safe while the two agree to the digit. It is the same device `plane_anchor` uses for the same reason, and
it covers the cases that are easy to get subtly different: composition order, side mirroring, and the
antiparallel half-turn.

Two things learned in passing, both about testing rather than posing:

- **three's `Quaternion.angleTo` has a noise floor of ~3e-8**, even between bit-identical quaternions —
  `acos` near a dot product of 1 amplifies the last bits. Comparisons are by dot product instead, which
  is exact and sign-insensitive (`q` and `-q` are the same rotation). An assertion tight enough to be
  worth writing was failing on arithmetic that was already correct.
- **The frame payload is now 11.6 KB for Saka's 52 bones** (5.3 KB for Grace's 21), up from 6.4 KB, and
  it rides every pose patch because it lives in the `figure` component. Still small against a space
  snapshot and fine at director cadence, but this is the point at which the fix is worth naming: the map
  and the frame are static per model and belong in `meta` → a `data-` attribute, the way `bbox` already
  does, leaving the patch to carry only the pose.

### 2 — the eval harness: verify the utterance, not the axis

The verification pass sketched under [*discovery layer 4*](#4--multimodal-verification) would have
**passed clean** on the arms bug, because the axes are correct — the words above them were not. So the
target moves up one layer:

| | Verify the frame | Verify the tool surface |
|---|---|---|
| Input | `{"leftUpperArm": {"bend": 45}}` | *"raise her right arm up"* |
| Runs | per model, at import | per phrase × 3 rigs, on demand / in CI |
| Catches | a bone mapped to a fingertip, a limb through the torso, an axis that is self-consistently wrong | the director picking the wrong axis or sign — **the measured bug** |
| Would have caught the arms | no | yes, in an afternoon, with no headset |

Both are worth having and they share all their machinery. Build the second first.

**The harness is a regression net, not a debugger.** The arms took thirty seconds to diagnose by reading
the log, and no rendering pass would have beaten that. Its actual value is that a change to a *tool
description* is otherwise entirely unfalsifiable: there is no test that fails when a sentence of English
stops steering an LLM correctly, and that is now the layer most likely to be wrong.

**Geometry judges first; the model judges what geometry cannot name.** Where a joint ends up is already
computable — `tests/test_figures.py` does exactly this — so "is the wrist above the shoulder" is an
assertion, not a question for a vision model. What no assertion expresses: *is that a raised arm or a
dislocated shoulder; is the hand hinging at the wrist or at a fingertip; is the elbow inside the ribcage.*
That is the same discipline as [layer 5](#5--the-validator-llm-proposes-geometry-disposes), pointed at
pictures instead of bone maps.

The shape of one check:

1. Blender renders **front and side** of the rest pose and the posed figure (built, <1 s each, free).
2. Both go up **side by side** with a **multiple-choice** question — *"compared to the first image, the
   right arm has moved: (a) up and out to the side (b) forward (c) backward (d) down (e) barely moved."*
3. A second question for sanity — *"does this look like a person doing this, or is a joint bent in a way
   a body cannot?"*

Constrained choice against a reference render, from fixed viewpoints. **Never free-form spatial
description**: VLMs are unreliable at 3-D spatial reasoning and reliable at recognition, so the job is to
turn the former into the latter.

**Which model.** The seam exists — `conjure/captioner.py` is a `Captioner` protocol over Gemini with a
`FakeCaptioner` for tests — but the return type here is a *structured verdict*, not a caption, so this
wants **its own protocol beside it** rather than an extension (open question 11, answered). Default to
**Gemini 2.5 Flash** for the bulk battery: already wired, already keyed, cheap enough to run every mapped
bone at import, where the budget is explicitly generous. Use **Claude** — already the roster's default
director, so no new key — where the judgment is rubric-heavy and instruction-following matters more than
cost. A `FakeJudge` keeps the harness testable offline.

**A trap to check before building around it:** Grace and Saka's current exports are **undressed**, and a
hosted vision model may decline to judge those renders at all. Either verify against the clothed
conversions or render the battery in clay/matcap. Cheaper to learn now than after the harness assumes an
answer.

### 3 — named poses, and the root problem they expose

Three tiers, and the extension point is deliberately only the middle one:

| | What it is | How it extends | Example |
|---|---|---|---|
| **1. Axes** | per-bone rotations: `bend`, `spread`, `turn`, `aim` | **it does not** — closed by design | "bend her elbow", "spread her legs" |
| **2. Named poses** | multi-bone configurations, stored as **data** in tier-1 terms | add an entry | "kneel", "sit", "hands on hips" |
| **3. Solved poses** | constraints against the world — wants a solver, not a vocabulary | not yet | "reach for that chair", "hand flat on the table" |

A pose is a dict in the vocabulary that already exists:

```jsonc
"kneel": {
  "leftUpperLeg":  {"bend": -75}, "leftLowerLeg":  {"bend": 105}, "leftFoot":  {"bend": -20},
  "rightUpperLeg": {"bend": -75}, "rightLowerLeg": {"bend": 105}, "rightFoot": {"bend": -20},
  "spine": {"bend": 5}
}
```

**Because tier 1 is rig-independent, one authored pose works on every figure.** That is the first thing
the axis work *buys* rather than merely protects, and it is why poses are data: adding "sit" is an entry,
not code. The component stores `{"pose": "kneel"}` plus any per-bone overrides, so the durable state stays
semantic and small, and the director learns what exists the way it learns what dynamics modules exist
(`dynamics://available`) rather than by being told in a prompt.

**The gap kneeling exposes: rotations cannot ground a figure.** And the direction below is WRONG — the
hips do not move, so a folded leg can only raise the foot: a kneeling figure *floats* 54 cm rather than
sinking (measured 2026-09-05, § *Authoring the library*). The fix is the same rule either way, but a
lift-only reading of this paragraph would have fixed nothing. Left as written, corrected here, because
the reasoning is what was wrong and hiding that would lose the lesson.

Rotate a standing figure into a kneel and
her hips stay where they were, so her knees go through the floor. `grounded` placement will not save her —
it snaps the entity by its **bind-pose** bounds, which is the same stale-box problem `grab` had.

Fix it with a measurement rather than a per-pose fudge: **re-ground after posing.** Find the lowest
contact joint in the posed skeleton and settle the figure so it rests on the floor. One rule covers the
cases, including poses nobody authored:

- raise one leg → the lowest point is still the standing foot → she does not move
- kneel → the lowest point becomes the knees → she settles onto them
- sit → onto the pelvis, once there is something to sit on (a seat is tier 3)

It is approximate by construction — joint positions plus a small contact radius, not skinned vertices —
and that is the right trade: exact would mean posing the mesh server-side, and the error is millimetres
against a decision measured in tens of centimetres.

**Authoring loop — and slice 2 changed what the verify step can be.** The plan was: an LLM proposes the
numbers, Blender renders, the judge from slice 2 says whether that is a kneel, a human confirms once.
**That judge passes a figure with its head on backwards** (§ *What the harness measured*), so as written
the loop would rubber-stamp whatever was proposed.

Use the corpus's predicate vocabulary instead, which did not exist when this was designed. A kneel has a
geometric signature — knees below hips, shins near horizontal, feet behind the knees — and `above`,
`below`, `moved`, `points`, `nearer` and `apart` already say it. So: **propose → check the signature →
render for one human glance → freeze.** That is the same *LLM proposes, geometry disposes* as
[layer 5](#5--the-validator-llm-proposes-geometry-disposes), which is the verifier in this document that
has actually held up. A named pose then ships with the assertions that define it, and the pose library
and the eval corpus are the same kind of object.

**Two things bound what tier 2 can express, and neither is a bug.** `hips` reaches different parts of the
body on different rig lineages (above), so leg-rooted poses port and trunk-rooted ones do not until the
reach check exists. And `hips` is clamped to ±45° on every axis, so "lie down" is outside tier 1 by
construction — laying a figure horizontal is placement, not pose, and belongs to the entity transform.

**What stays closed: the axis words.** Four rotations cover every single-bone request, and both examples
that prompted this were already expressible — "spread her legs apart" is `spread` on both sides (the
director simply got the sign wrong), and "knees in" is negative `spread`. Every time this feature has
grown a fifth criterion at the primitive layer it has been fitting noise; that is recorded twice above. A
request that genuinely cannot be said in tier 1 is a signal that it belongs in a different tier, not that
tier 1 is missing a word.

### What the harness measured (2026-09-05)

Built as designed — corpus in `conjure/pose_corpus.py`, judge seam in `conjure/judge.py`, runner in
`scripts/pose_eval.py`, and `pose_test.py` gained `--clay`, `--frame` and a third camera. What is worth
recording is not that it works but what it found, because **every finding but one was about this
document's design rather than about the code it was pointed at.**

**The call and geometry layers were clean on every run: 60/60, five times.** Twenty phrases across
Grace, Trish and Saka, and the director picked the right bone, the right form and the right sign every
time — including all three utterances that failed in the headset on 2026-09-03. `aim` did what it was
built to do, and it does it on a T-posed VRoid rig and two A-posed Daz conversions alike.

That is a real result and also a warning: **a net that has never caught anything has not been shown to
be a net.** Which is why the deliberate wrong-pose tests in `tests/test_pose_eval.py` matter more than
the run does — aim an arm down against the "raise her arm" phrase and the geometry layer fails it, negate
one side of a spread and the feet stop parting. Those two run for free on every commit.

**Finding 1 — a relative expectation cannot score an absolute request.** "Hold both arms out to the
sides" moved Saka's arms *not at all*, and the corpus called that a failure. It was right: she rests in
a T-pose and her arms already point out. The whole argument for `aim` is that a destination does not
depend on the rest pose, and the corpus had gone and scored it on displacement anyway. Fixed with a
`points` predicate that reads where the limb ENDED UP. **The lesson generalises past this corpus:
anything scoring an absolute request against a starting position is measuring the rig, not the request.**

**Finding 2 — the movement question duplicates geometry, and loses to it.** The
judge disagreed with 29 of 60 cells, and on inspection it was usually right and the corpus wrong:

- A bent elbow puts the forearm **forward**, not up. The render settles it; the label was wrong.
- A head that tilts, turns or bows barely *translates*, so "which way did the head move" has no true
  answer. Trunk phrases now ask nothing — the sign check was always the real test there.
- A lifted knee goes up **and** forward at once, which a seven-word vocabulary cannot say.
- An arm swung back is bounded by a joint limit, so "barely moved" is a defensible reading of a correct
  pose.

So the movement question is now asked only where the corpus claims one word is true of the motion on
every rig (`Phrase.moves`, empty = do not ask), and the silence is documented per phrase. That was meant
to leave the plausibility question as the judge's real contribution — the one thing geometry cannot
answer exactly. Finding 4 is what happened when that assumption was finally tested.

**Finding 3 — two orthogonal views are not enough, and the failure looks exactly like a defect.** The
judge called Grace's "left arm straight out in front" *anatomically impossible*. It was correct about
the picture: an arm aimed forward points at the front camera, foreshortens, and reads as a folded elbow.
The side view showed a perfect straight arm. A dead-on view is degenerate for any limb aimed along it,
so `pose_test.py` now renders a **three-quarter** as well — at 35° nothing aligns with the view axis and
left/right still reads. The extra shot is nearly free: the ~3 s that script costs is Blender starting and
importing a GLB, and each additional render is about 30 ms.

That camera then had to move. It went on the model's **−X** side while the side camera sits at **+X**,
so the two auxiliary views looked at opposite halves of the figure and the caption handed to the judge —
*"from her front-left"* — named the wrong one. On a question about which way the **right** arm went, a
caption that mirrors the body is worse than no caption. All three cameras now sit on her left or dead in
front. Worth noticing how this was found: not by reading the code, but by rendering one arm straight up
and looking at which side of the frame it came out on.

**Finding 4 — the judge does not work *for this question*, and nothing had asked it a question whose
answer was already known.** (Narrowed 2026-09-06: it is the *judgement* framing that fails. Recognition
works — § *Recognition works where judgement did not*.) Adding the third view did not stop the false positives, so the
instrument itself got tested: render a figure with its **head twisted 170° onto backwards** and ask
whether a person could hold that pose.

| | broken pose (head on backwards) | a correct arm-forward pose |
|---|---|---|
| Gemini 2.5 Flash | *"yes, a person could hold this"* | *"no"* on one call, *"yes"* on another — **same images, temperature 0** |
| Claude Sonnet 4.6 | *"yes, a person could hold this"* | *"yes"* |

False positives, false negatives, and not even stable between identical calls. **A verdict that cannot
detect a skull on backwards cannot be believed about a subtle elbow.**

The movement question turned out no more reproducible, which took four full runs to see because each one
looked like a plausible score:

| run | what changed | judge disagreements / 60 |
|---|---|---|
| 1 | as designed | 29 |
| 2 | movement question scoped to phrases with a one-word answer; labels corrected | 8 |
| 3 | anatomy verdict downgraded to advisory after it failed calibration | 2 |
| 4 | three-quarter view added to the movement question too | 7 |
| 5 | that reverted; three-quarter kept for anatomy only, camera side fixed | 7 |

Run 4 was supposed to be the improvement — the extra view is exactly what fixed the anatomy question —
and it made things worse and broke a `knee` cell that had passed on all three rigs. Reverting it did not
restore run 3 either: the same subset re-run put `elbow` in the failure column, where it had passed
twice. **Nothing was moving except the model.**

So the whole judge layer is now **advisory by default** (`--judge-gates` to make it count). What gates a
cell is the call and the geometry, which were **60/60 on every one of those runs** — deterministic, free
and fast. The judge's answers are printed for a person to read, the calibration line says up front
whether it can see a head on backwards, and the machinery stays because the fixture is exactly what will
detect a better model the day one exists.

This is the same discipline as the black-bake fallback and the two wrong oracles further up this
document, arrived at from the opposite direction: **the check that was never checked is the one that was
wrong.** It is worth asking of the other unvalidated verifiers designed here — discovery layer 4's
multimodal pass is the same shape and has the same gap, and layer 5's "LLM proposes, geometry disposes"
is the one that already got it right.

**The undressed-render trap did not bite.** The design flagged it as worth learning early: Gemini 2.5
Flash judged clay renders of the nude conversions without hesitation, and a four-way probe (arm down /
forward / back, head-only) came back 4/4 correct, so it is discriminating rather than answering (a). Clay
remains the right default anyway — materials say nothing about which way an arm went, and two of the
library's are still wrong.

**Three rig defects surfaced on the way, none of them the harness's business to fix:**

- **Trish's spine is not a chain.** `spine`, `spine-1`, `chest` and `chest-1` are all siblings under
  `back`, and the mapped `spine` carries only `spine.twk`. Bending it deforms her waist and does not tip
  her shoulders, so "bow from the waist" half-works on that rig and `validate()` says nothing —
  it checks that a *limb* is a chain and the trunk is explicitly exempt (§ *validate does not require the
  trunk to be a chain*). Worth revisiting: the exemption was right about branching, wrong about reach.
- **`hips` is not the same joint on the two rig lineages** (measured 2026-09-05, while asking whether
  named poses would port):

  | | mapped `hips` | its children | rotating it |
  |---|---|---|---|
  | Saka (VRM) | `J_Bip_C_Hips` | spine + both upper legs | moves the whole body |
  | Grace (Daz → Rigify) | `pelvis` | `Anus`, `Genitals`, `legSocket.L/R` | moves **the legs only** |

  The same word, two different reaches, and `validate()` is blind to it for the same reason it is blind
  to Trish's spine. **That is now twice, which makes it a pattern rather than a one-off: the trunk
  exemption needs a deform-REACH check, not another per-rig patch.** It bounds slice 3 directly — a
  leg-rooted pose like `kneel` ports across lineages, a trunk-rooted one like `sit` does not.
- **`pose_test.py` framed on the wrong armature.** It chose by bone count, and Trish's 679-bone hair rig
  beat her 362-bone skeleton; hair spring bones sprawl metres past the body, so the camera framed a box
  twice her height and she filled a third of the frame. Now chosen by the bone map — the armature holding
  the most bones we can name.

**Cost, measured:** a full battery is 60 cells in ~18–22 minutes and a few cents — one director turn,
three renders and up to two judge calls each. The `--calls-only` pass is the one to actually live with:
it scores the layer a tool-description edit can break, needs no Blender and no judge, and runs in about
twenty seconds.

**The run to reproduce**, and what it prints at the top:

    judge calibration: FAILED — asked whether a figure with its head on backwards is a pose a
                       person could hold, it said YES
    ...
    60/60 cells clean in 1109s — 0 call, 0 geometry, 0 judge
    7 cell(s) the judge disagreed with, not counted — see --judge-gates

### Recognition works where judgement did not (2026-09-06)

**A correction to the finding above.** "The judge does not work" was too broad, and it was drawn from
one question. Asking a vision model *whether a pose is anatomically possible* is a judgement, and it
fails — it passes a figure with its head on backwards. Asking it *which of these thirteen poses this is*
is **recognition against a fixed list**, which is the one thing the design said VLMs are good at, and
nobody had tested it.

| Framing | Result |
|---|---|
| "Could a body hold this?" | passes a head-on-backwards figure; verdict flips between identical calls |
| "Which pose is this?" (13 options, forced choice) | **13/13** on Grace |
| ...with "none of these" offered | declines the wrong kneel AND the wrong arms-crossed — *the two poses their signatures passed* |

So `scripts/pose_library.py --identify` renders each pose and asks which one it is, with the wrong kneel
as its calibration: it must decline that before anything it says is worth reading. Same discipline as
the eval harness, and this time the instrument passes it.

**It immediately found two defects no signature could.** A signature only asserts the bones the pose
sets, so it is blind to the bones a pose *forgets*:

1. **Leg poses left the arms wherever the rig rests.** Invisible on the two A-posed Daz conversions, and
   on Saka it meant kneeling with her arms straight out like a scarecrow, because a VRoid rig rests in a
   T-pose. "One authored pose works on every figure" had quietly stopped being true.
2. **One-armed poses never said what the other arm does.** `wave` and `point` were misread on all three
   rigs at once — which is the signature of a bad pose, not a noisy judge. A wave read as a `cheer` and
   a point as a `t-pose`; both were fair descriptions of what was rendered.

The fix for both is `aim`, and it is the reason `aim` exists: `{"aim": "down"}` puts an arm at the side
from a T-pose and an A-pose alike. Misidentifications went 12 → 7 of 39.

**It is advisory, not a gate**, and that is measured too. It confuses poses that genuinely resemble each
other — a deep `crouch` reads as a `sit`, which is hard to call wrong — and is least steady on the
stylised rig. What fails a pose is its signature; the `~` lines are for a person to look at. Two of
those lines are the judge being *right* about a rig rather than a pose: Trish's `bow` reads as `stand`,
because her spine does not carry her head.

**The general lesson, and it is the same one twice.** The plausibility question was never validated and
was wrong; the recognition question was never *tried* and was right. Both were settled in about five
minutes by pointing the instrument at an answer already known. It is worth asking of discovery layer 4,
which is still designed as a judgement and could be posed as a recognition.

### Authoring the library (2026-09-05)

Thirteen poses, and the loop that produced them is *propose → check the signature → render and glance →
freeze*. Two of those steps caught something the other could not, which is the argument for having both.

**The `kneel` this document authored is not a kneel.** Hip −75, knee 105 gives a figure with its thighs
swung back and its shins in the air — and the hip is clamped at −35 anyway, so it was never going to do
what the numbers said. A kneel is geometrically trivial once looked at: **the thigh stays vertical and
the shin folds to horizontal**, which is 90° at the knee and *nothing at all* at the hip. Same for
`kneel-one`'s back leg. Rendered, glanced at, corrected.

**And the first signature written for it passed the wrong pose.** "Knees below hips, feet moved back" is
true of a figure with its shins in the air. What makes it a kneel is that the shin **points backward**,
which is one predicate and was missing. Two more went the same way: `arms-crossed` first came out as a
surrender pose — hands up beside the head — and satisfied "hand near the opposite shoulder" perfectly
well; the honest assertion is that the hands **cross the midline**. A signature is as easy to get wrong
as the pose, and the render is what catches it.

**What crosses the arms is `turn` at the shoulder, not anything at the elbow.** Aiming the forearms `in`
was refused by the joint limits, correctly — an elbow does not abduct — and the clamp left them pointing
forward. Internal rotation of the upper arm is what sweeps a bent forearm across the chest, and negative
`spread` tucks the elbows so the hands travel *past* the midline instead of meeting at it: 3 cm of hand
travel is the whole difference between folded arms and clasped hands. Worth recording because the
vocabulary DID express it — the first two attempts were wrong about anatomy, not short of words.

**Re-grounding: the failure mode in this document is inverted.** "Her knees go through the floor" is
wrong. Every joint hangs off hips that rotation cannot move, so a folded leg can only *raise* the foot —
a kneeling Grace **floats 54 cm**, a kneeling Saka 53. A lift-only correction, which is what "stop her
sinking" would lead anyone to write, does nothing whatsoever for the pose it was designed for. The rule
that works is symmetric: put the lowest mapped joint back at the height the lowest mapped joint had at
rest. Settle values are printed by `scripts/pose_library.py` — −43 cm for a kneel, −37 for a sit, 0 for
every arm pose, which is itself a check that the rule stays quiet when it should.

**One pose does not port, and it is the rig's fault, not the pose's.** `crouch` asserts the torso leans
forward; on Trish it does not, because her spine bones are siblings rather than a chain and the mapped
`spine` carries only her waist. The signature is right and the cell stays red — that is the portability
check doing its job rather than a nuisance to tune away.

**Two decisions the endpoint had to make, and both were forced by a partial rig:**

- A named pose is **filtered** to the bones a figure has; a hand-written one is not. Naming a bone that
  does not exist is a typo and must be loud, but a library pose is authored against no rig in
  particular, and refusing `kneel` because a figure has no toes would break it on exactly the rigs it
  was written to span. What got dropped is reported.
- Filtered down to *nothing* is refused rather than treated as `stand`. Quietly returning her to rest
  would be a wrong answer wearing a right one — the caller asked her to kneel and would be told it
  worked.

### Device run 2026-09-09 — it works, and the mesh is the problem now

Twenty-two checks across re-grounding, the pose library at human scale, the client seam, frame cost and
the tool surface. The run's own checklist has been deleted now its findings are here — the method, if it
needs repeating: `python -m conjure.cli -v` shows each tool call, `[patch]` in `temp/conjure.log` proves
a curl-driven pose landed, and `scripts/c4_frame_cost.py` runs the frame-cost A/B hands-free.

**What passed, and two of these were the real unknowns:**

- **Re-grounding, completely.** A kneel lands on the floor; an arm pose moves her not at all vertically;
  repeating a pose does not creep; kneel → stand → kneel returns to the same height; **it survives a space
  recapture** (the one thing static analysis could not answer — the settle moves the mesh inside the
  entity while the anchor solver moves the entity, and they do not fight); and it survives a reload.
- **The tool surface.** "Have her kneel" → `pose_figure(named="kneel")`, not seven invented rotations.
  "Kneel with her arms out" → **one** call carrying `named` plus a `pose` override. "Stand her back up" →
  `named="stand"`, avoiding the `clear=true` answer that would have returned a VRoid rig to its T-pose.
  The three utterances that failed on 2026-09-03 are all correct in the headset.
- **The `named` schema fix**, confirmed by the absence of the A-Frame warning in the console.
- **No scarecrow on Saka** in `kneel`, `wave` or `point` — the arms-down fix holds on the T-posed rig.

**The one that deserves recording as good news:** asked to *"have her lie down"* — which is not
expressible, since `hips` is clamped to ±45° — the director called `list_poses`, said there is no such
pose, improvised a spine bend (clamped 90° → 50°), and then **told the user it was an approximation the
rig does not really support.** A graceful degradation that narrates itself is exactly what the joint-limit
feedback was built for, and it is the first evidence it works on a request nobody anticipated.

#### The new defect class: poses are authored against joints, and the mesh interpenetrates

Every §B finding is the same shape, and **no signature can catch any of them** — a signature asserts
where joints are and never asks whether flesh intersects flesh:

| Pose | What it looks like |
|---|---|
| arms down (`stand`, and every leg pose) | forearms **enter the body**; on Saka they enter the hips |
| `arms-crossed` | folded, but **inside her chest** |
| `hands-on-hips` | close, but the **hands do not touch** |
| `sit` | floats — about an inch on Grace, **several inches on Saka, who is shorter** |

The first three are a single missing constraint: `aim: "down"` puts an arm along the body's own axis,
which is where the torso already is. A real arm hangs a few degrees out. That is one number per pose, and
it wants measuring against the mesh rather than guessing — which is a new capability, because the mesh
has never been consulted about a pose.

`sit` floating is the tier-3 gap made concrete, and the *rig-dependence* is the interesting half: the
error is not a constant to subtract. It is not the seat height either, since Saka is shorter and floats
further — it will be where her hips sit relative to her feet.

#### Hand poses do not exist, and two library entries need them

`point` and `wave` both "look more like reaching" on every rig. That is correct and unfixable in tier 1:
**there is no finger vocabulary**, deliberately — fingers are not recoverable from topology
([discovery layer 2](#2--topology-and-geometry-free-needs-no-names)), so no map has them. A point without
a curled hand is an outstretched arm, and no amount of shoulder work changes that.

Either those two entries should be renamed for what they actually are (`reach-out` already exists, which
makes `point` nearly redundant), or fingers become a tier-1 extension for rigs that state them — VRM
does state 30 finger bones. The second is a real feature; the first is honest today.

#### Smaller findings

- **`grab`'s selection box is the bind-pose box.** Grabbing a kneeling figure works, but the box is the
  standing one: wide enough for spread arms, not deep enough to enclose bent legs. Milder than predicted
  (it stays centred on her rather than sitting 43 cm off), and the same stale-box family as the original
  `grab` bug.
- **`inspect_figure` never reports the pose's NAME.** Confirmed: it lists bones and never says she is
  kneeling. `named` is stored precisely so the state stays semantic, and nothing reads it. One line in
  `figure_description`.
- **Trish's legs look deformed kneeling** — right orientation, wrong shape. New, and consistent with her
  being the rig with the flat spine and the 679-bone hair rig; likely another artefact of that conversion.
- **`crouch` and `sit` are distinguishable** to a person, which the vision judge could not manage.

### Clearance is a per-rig measurement forced into a global constant (2026-09-10)

`_ARMS_DOWN` aims 8° out from the body, and that number is **hard-coded and identical for every
figure**, like every other angle in `poses.py`. It is the worst case of three measurements:

| rig | needs | gets |
|---|---|---|
| Saka | 0.8° | 8° |
| Grace | 4.2° | 8° |
| Trish | 4.2° | 8° |

Saka is over-corrected by 7°, which is visually minor and was easy to accept because 8° is also
anatomically natural. But the constant only holds for bodies between these three: a wider figure — a
heavy character, or a clothed one — needs more and will clip again, and a very slim one gets arms
hanging oddly wide. Three rigs is not much of a sample, and `aim` being absolute does **not** rescue
this: an absolute direction adapts to the rest pose, not to how wide the body is.

**The fix is to stop guessing:** measure `body_profile` + `limb_radius` at IMPORT, ship them in the
frame beside `humanoid_axes`, and let `aim: "down"` resolve with the clearance of whatever rig it lands
on. Then the poses stay rig-independent *and* every rig gets its own correct number — including
hand-written poses, which the library's constants do nothing for. Costs a `FRAME_REV` bump.

Worth doing the first time a clothed figure is imported, or when the cast grows past three.

### A bad bone map makes the mesh measurement confidently wrong (2026-09-10)

Found within a minute of pointing it at a fourth model. `EveMaccaro.glb` infers a 21-bone map that is
**shifted one joint up the spine** — `hips`→`ORG-spine`, `spine`→`chest`, `chest`→`neckLower`,
`neck`→`neckUpper` — so `body_profile` dutifully measured her *neck* and called it a torso: 22 bands
spanning 10 cm of a 1.90 m figure, 5.8 cm at the widest. The clearance calculation then reported
**"0.0° of outward aim needed"** with no hesitation, which would make `clears` pass anything on her.

Two separate things, and the second is the dangerous one:

1. **Layer-2 inference mis-assigns Eve's trunk.** Same family as Trish's flat spine — the trunk is where
   inference is weakest and where `validate()` is most permissive. Her limbs look right; only the trunk
   is shifted, so `bow` will bend her at the chest.
2. **The measurement has no sanity check.** A torso spanning 10 cm of a 1.9 m body is not a torso, and
   `body_profile` should say so rather than return it. Cheap guards: the profile's height span should be
   a plausible fraction of the figure's height, and its widest band a plausible fraction of the shoulder
   width. Returning `[]` — which callers already treat as "cannot measure, skip the check" — is the
   right failure, and is strictly better than a confident wrong number.

The general lesson is the one this feature keeps relearning: **a measurement built on a derived input
inherits its errors silently.** The bone map was already known to be the weak link; nothing warned that
the new mesh code sits downstream of it.

### `aim` is only absolute while the limb's ancestors are at rest (2026-09-10)

Four poses were drafted — `all-fours`, `downward-dog`, `touch-toes`, `touch-toes-wide` — and **all four
failed on all three rigs.** Not the trunk this time, or not only: the limbs went wrong.

**`aim` is resolved against the BIND pose.** `resolve_pose` computes the swing from a bone's measured
rest direction onto the requested world direction, and that delta is then applied on top of whatever the
bone's ancestors are doing. While the ancestors are at rest — which every pose in the library until now
kept them — the result is genuinely absolute, and that is the whole argument for `aim`. Fold the trunk
and it stops being true: the chest carries the arm, and the arm arrives somewhere else.

Measured on Saka, whose trunk folds furthest: arms asked to aim `down` under a folded trunk come out
**pointing UP** — `cos -0.71` against `down`. On Grace they land pointing `back`, `cos 0.00`. The pose is
asking for the right thing and getting the opposite.

This was already recorded under `bow`, where it is cosmetic — arms hanging from a bowed torso swing with
it, which is correct anatomy. It is fatal here, and it rules out **an entire category**: any pose that
rotates the trunk and aims a limb.

### FIXED 2026-09-10 — `compose_frame`

An aim now resolves against the bone's parent frame *as posed*. `figures.compose_frame` reads the three
BODY directions in a frame (`up`, `forward`, `out`) back through the parent's REST basis to recover the
world direction each was always meant to name, then writes them through the parent's CURRENT one.
`rest` is left alone — a bone's rest direction lives in its own local bind rotation and rides the parent
unchanged — and so are `bend`, `spread` and `turn`, which are relative by design.

Measured, arms asked to aim `down` under a trunk folded by `{hips 45, spine 50, chest 40}`:

| | Grace | Trish | Saka |
|---|---|---|---|
| before, cosine to `down` | +0.00 (pointing BACK) | +0.77 | **-0.71 (pointing UP)** |
| after | **+1.00** | **+1.00** | **+1.00** |

Two things had to move with it. `resolve_pose` stays PURE and unchanged — the correction is a frame
transform applied before it, so the golden fixture still holds Python and JS to the same arithmetic.
And relative requests are order-free while an aim is not, so `apply_pose` and `figure.js` both write the
relative bones in one pass and then the aims ROOT-FIRST, recomputing world matrices as the trunk lands.
A frame is only composed when an ancestor of that bone actually moved, so every pose that leaves the
trunk at rest is untouched rather than approximately untouched. (The claim recorded here that `figure.js`
"applies poses in dependency order" was wrong — it was an unordered `forEach` over the pose keys.)

**`bow` was the behaviour change, and it resolved in favour of the fix.** Its arms hang plumb now instead
of swinging with the torso, which is what arms under gravity do — and it turned the one pose in the
library carrying an EMPTY signature into one that checks itself. The "every pose says how to check it"
test no longer needs its exception.

**Three of the four drafts landed** the same day: `all-fours`, `bend-over`, `bend-over-wide`. Rendered
and looked at on Grace and Saka; 9 of 9 cells pass their signatures.

Two things had to change from the drafts, and both were found by rendering rather than by arithmetic.

**Every fold-forward pose has to re-aim the LEGS.** `hips` is the root of the whole figure, so bending it
rotates the legs along with the trunk, and what came out was a figure tipped over bodily and floating
diagonally in the air. Folding at the waist means rotating the hips forward AND putting the legs back
under the body, because there is no hip-flexion axis that moves the trunk alone. `points leftUpperLeg
down` is now in each signature for exactly this, and it only became assertable once an aim composed.

**`touch-toes` is called `bend-over`, because the hands do not reach the toes.** They come down to about
knee height — 0.24h off the floor on Grace against a knee at 0.26h, 0.18h on Saka, 0.43h on Trish. A name
that promises contact is a name the pose cannot keep. `all-fours` rather than `crawl` still holds:
crawling is motion and this library holds static shapes.

**`downward-dog` is NOT built, and it is not an aim problem.** What makes it that pose rather than a deep
forward fold is hands and feet BOTH on the floor, and rotation cannot get the hands there. At the fullest
trunk fold the joint limits allow, with the arms hanging plumb — which is as low as they reach, measured
against four candidate aims — the hands still sit **0.21h above the floor on Grace, 0.15h on Saka, 0.41h
on Trish**. Raising the `hips` limit from 45° to 130° moves that by 0.07h and no further. It wants tier
3, where a pose is solved against the world rather than authored.

### Akari, and what a second PlayCanvas model showed (2026-09-11)

A second capture, `temp/vrh/akari` — `MainModelToiletJapaneseVER2.glb`, 1.80 m, 193 nodes, 3 meshes
(Body_Agnes / Hair / Kimono, 9 material slots).

**The `rigify-def` convention row paid for itself immediately.** She maps with no work at all: 22 bones,
`validate()` passes, 15 of 17 named poses clean. That row was added for Jane the day before, and the
whole argument for a convention table is that the second rig of a family is free. It was.

**She is the second confirmation of the per-model clearance defect, and the first with a number
attached.** She fails `kneel` and `stand` on `clears`, both arms, wrist and elbow:

| rig | torso half-width | `_ARMS_DOWN` clearance needed |
|---|---|---|
| Saka | 6.5 cm | 0.8° |
| Grace / Trish | 15.9 cm | 4.2° |
| **Akari** | **18.0 cm** | more than the hard-coded 8° |

Eve was the first (reported from the headset, no measurement). Akari is measured, by the same
`body_profile` + `limb_radius` pass the predicate uses, and the failure is arithmetic rather than a
judgement about a render. Two models outside the sample now, which is what moves per-model clearance
from "a constant that is probably wrong somewhere" to a defect with a reproduction.

**The registry was there; I was looking at a partial copy.** `temp/vrh/akari` held only the GLBs — the
full capture is at `assets/vr-holes/akari`, 211 files with `config.json` at the top level and a 3.4 MB
one for the character release. The directory LAYOUT was never the issue either; it is the same
`files/assets/<id>/<version>/<file>` shape Jane's build used. Two real things came out of the detour:

**`find_orphans`** reports an asset tree with no registry above it and derives the URL to fetch from the
path, since a capture mirrors the address it came from. That is what the partial copy actually was, and
it is worth diagnosing rather than reporting as "no build here".

**Templates are a second place the binding lives, and reading them mattered twice.** Akari's release has
no scene file on disk but sixteen `template` assets, one per skin-tone variant of the same model, each
binding its OWN container — so there is no ambiguity to resolve and reading them is what makes her
convertible at all. It also retired `--adopt` for Jane: one of her templates binds the in-file hair copy
to the *textured* hair material, which is the stated answer where `--adopt` was a name-match guess. Both
models now come out fully bound, 8/8 and 9/9 primitives, with the flag off.

**Her textures are not in the capture** — 0 of 105, in any form, across two attempts at collecting
them. `--fetch-list` writes the 120 absent URLs for `curl`/`wget`, and missing files are reported once
as a list rather than once per use, which on her was 200-odd identical lines burying the two real
findings (she needs the specular/gloss workflow, and two materials declare an `alphaTest` on a texture
with no alpha).

**And there is a reason browsing will never collect them.** PlayCanvas transcodes textures to Basis
Universal and the engine requests that in preference — 91 of her 105 textures declare a `.basis`
variant, typically a seventh of the PNG's size. So a capture made by using the app holds `.basis` files
and never the originals. `variant_only` now reports those apart from absent ones (it was overstating the
app build's gap by eight), but Basis is GPU-compressed and Pillow cannot open it, so the uncompressed
URL is what the fetch list asks for. **If a future capture arrives with only `.basis`, we need a
transcoder** — `basis_universal`'s CLI or `KTX2` via `libktx`, neither carried today.

**Forty animation clips, and some of them are poses.** They retarget exactly — 189 targets, none absent
from the model — and the named ones are static shapes rather than motion: `pc_onFour_headLeft/Right`,
`pc_leanOnSink_*`, `pc_sitOnToilet_*`, `pc_leanOnWall_*`, `pc_legOnSink_*`, `pc_leanOnCorner_*`,
`pc_leanOnDoor_*`, plus face shapes `pc_blink`, `pc_squint`, `pc_openMouth`, `pc_eye_closed`.

That is directly relevant twice over. `pc_onFour_*` is an **authored all-fours on a rig our vocabulary
already maps**, against which the hand-authored `all-fours` can be compared rather than just looked at —
the first external reference this library has had. And the `leanOn*` / `sitOn*` family are tier-3 poses:
each one is a figure solved against a specific piece of furniture, which is the thing § *Tier 3* says is
not built. Worth reading before designing it.

### `hips` was the wrong bone on both Daz rigs (2026-09-10)

Found while re-adding the fold-forward poses, and it is the actual root of "the trunk is rig-dependent".

`{"hips": {"bend": 45}}` moved Saka's trunk 122° off vertical and **Grace's by exactly zero**. Raising
the joint limit to 130° changed Saka to 153° and Grace still to zero. The limit was never the problem:

```
Grace  hips='pelvis'   spine's ancestors: spine <- MCH-spine <- hip <- hip(drv) <- Grace_RIG
Trish  hips='pelvis'   spine's ancestors: spine <- back <- hip <- master <- Genesis 8 Female
```

On both Daz ports `pelvis` is a **sibling** of the spine. It carries the legs and nothing else, so
bending it rotated the legs and left the torso where it was. The real trunk root on both is `hip`, which
the convention table already lists as a `hips` candidate — `pelvis` is simply listed first and won.

`convention_humanoid` has an anatomy override for exactly this ambiguity, added when Tamaki's `pelvis`
turned out to be a tweak bone off to one side. It required the candidate to be an ancestor of the FEET,
and both bones are. **The legs are not enough to say which bone is the hips: the legs AND the spine hang
from them.** Requiring both picks `hip` on the two Daz rigs and changes nothing on any other, because a
rig that names its hips sensibly has the spine under them already.

| trunk fold from `{hips 45, spine 50, chest 40}` | Grace | Trish | Saka | Jane |
|---|---|---|---|---|
| before | 70° | 6° | 115° | 112° |
| after | **113°** | **39°** | 115° | 112° |

Three of the four rigs now agree within 3°. **Trish is still the outlier and it is still her flat spine**
— a separate, already-recorded defect, now with a second witness: `downward-dog` failed on her alone
before it was cut, and `crouch` still does.

`FRAME_REV` 9 → 10, because this changes a stored MAP and not merely a frame. Re-place any figure already
in a world.

### `hug` (2026-09-10)

Added, and it ports — arms only, so no trunk involved. **It merges usefully**: `sit` then `hug` is a
seated embrace, because a named pose replaces only the bones it names.

Elbows OUT and forearms IN is what encircles. The first attempt pulled the elbows in with negative
spread and read as *pleading* — hands clasped under the chin — because tucking the elbows leaves the
forearms nowhere to go but up. Rendered and corrected, the same loop that caught the wrong `kneel`.

Its `needs` says the honest thing: it is the shape of an embrace with nobody in it. Aiming it at another
figure is tier 3.

## Animation — the long-term plan

Sequenced **after** aiming (built), the eval harness, named poses and outfits. Written down now because
the ordering decision below is cheap to make and expensive to discover, and because the ground shifted:
the library turned out to contain 52 clips.

### The idea the rest of it hangs on

> Store a clip **in the anatomical frame** — per-bone `bend`/`spread`/`turn` over time — and it plays on
> any rig with a humanoid map. That is rotation-retargeting, and the frame already exists.

A clip stored as node names is welded to one skeleton. A clip stored as semantic bone names but
BONE-LOCAL rotations still does not transfer: a T-posed Mixamo rig and an A-posed Daz rig disagree by 48
degrees, which is the exact problem `aim` was built for and the exact reason a relative pose vocabulary
failed on device. The anatomical frame is measured per figure against its own rest, so a clip expressed
in it means the same motion on every one — and joint limits come along free, clamping a clip that asks a
knee for more than it has instead of snapping it.

What this does NOT solve is **proportions**. Different limb lengths mean foot sliding and missed hand
contacts; that residual is what IK is for, in stage 4, and not before.

### The stages

**1 — Play what a file already has.** Three characters in the library ship 10, 24 and 18 clips against
their own rigs. Import records duration, keyframe count, which SEMANTIC bones a clip touches and whether
its root translates; the `figure` component gains `clip`, `startTime`, `speed`; the client gets a small
component over `THREE.AnimationMixer` (A-Frame has none, `aframe-extras` is not vendored, and it would
need customising anyway). Tier A: `f(sharedClock, clip, startTime)`, no per-frame sync, and a late
joiner computes the same phase from the same clock. Demonstrable today, with no Mixamo, no FBX and no
retargeting — which usefully de-risks the runtime BEFORE the hard part, the reverse of the original plan.

**2 — Clips as catalog assets.** `kind: "animation"`, imported from a clip-only file, stored in the
anatomical frame per above, discoverable by the director the way `dynamics://available` is. A clip is
cheap in a way a mesh is not — one measured here is 21 channels, 51 keyframes, 2.08 s, a few KB — so a
figure can carry dozens without a budget conversation.

**3 — Sourcing.** Once a clip is an asset, every source is "import a clip": the library's own 52,
**Mixamo** through the FBX front door (§ *FBX: not importable today*), **VRMA** directly since it is
glTF, and hand-authored Blender exports. Mixamo is the volume, and the FBX work is its only prerequisite.

**4 — Locomotion, blending, contact.** A walk along a path is tier A again — the PATH is the shared
state and position is `f(clock, path)`. Then idle↔walk blending, foot planting via IK, touch reactions.
Root motion and the physics-vs-parametric question ([`decisions.md`](../decisions.md) #12) live here.

### Decide before stage 1 ships, not in the headset

1. **Pose vs clip composition** — [open question 8](#open-questions), still open. The mixer rewrites
   bones every frame, so a pose either composes additively after `mixer.update()` or the two are
   mutually exclusive by construction.
2. **What `follows` does while a clip plays.** Those IK feet are animated BY the clip, so the constraint
   must stand down or it will fight the animation on the one bone it cares most about. (This is why the
   constraint is applied at pose time rather than by re-parenting the file.)
3. **Root motion**, measured per clip at import: an in-place clip with the entity driven separately, or
   the clip's translation drives the entity. A baked-in root makes the entity lie about where it is —
   `grab` grabs the wrong place and a peer sees it somewhere else. One clip measured here has a
   translation channel on `Body`, so this is not hypothetical.

## The tool surface

One coherent family rather than a tool per capability — the way `conjure_module` is one generic tool — with
**all of them writing to the same `figure` component**, so persistence is solved once.

| Tool | Purpose |
|---|---|
| `inspect_model(id)` | the "navigate the tree" request: groups, meshes, morphs, clips, bone map |
| `set_model_parts(id, show=[], hide=[])` | outfits |
| `pose_model(id, {bone: {bend, spread, turn}})` | **semantic** bone names AND semantic axes (relative) |
| `pose_model(id, {bone: {aim: "up"}})` | the same tool, absolute — see § *Aiming, evaluation and named poses* |
| `pose_model(id, pose="kneel")` | a named multi-bone pose, resolved from the library |
| `animate_model(id, clip=, speed=, loop=)` | clip playback |

**`inspect_model` must summarize, not dump.** A two-hundred-node tree wrecks the director's context window.
The clip list should reach the director the way `dynamics://available` does — read from the catalog, so it
knows what a figure *can* do before it asks.

---

## Performance

At **≤3 figures** the budget is generous: spring bones for hair and cloth, IK, per-figure mixers, denser
meshes than a crowd would permit. Crowd-scale optimization is off the table entirely, which is a real
simplification.

Not free, though — a skinned human costs per-frame GPU skinning plus CPU mixer work, and
[`investigations/pops-and-jitters.md`](../investigations/pops-and-jitters.md) records that dropped frames
are already a live issue on this hardware. `Budget.maxTris` (500k) exists in the schema and nothing enforces
it. **Numbers to be measured in the first slice, not guessed at here.**

---

## The parts vocabulary does not speak the dev library's dialect (2026-09-15)

Measured after force-refreshing every model row: **30 mesh names across nine dev-library models are
unclassified**, against one on a captured figure. The vocabulary was fitted to 96 names from one
PlayCanvas origin, and these came from Daz, Reallusion, Mixamo and VRM.

    body  Genesis 8 Female Mesh, Genesis 8.1 Female Mesh, Grace_Mesh, Character, Woman, Shaun
    face  Eye_L, Eye_R, eyelid, eyelid.001/.002, Mouth, Face, Grace_Tearline Mesh,
          Genesis 8.1 Female Tear Mesh, mole, eye2
    ?     Head.002/.003/.005/.020/.127/.1633 (Trish — probably hair or accessory, needs a look),
          WoodenBat_Saw (Shaun — a HELD prop, and the second instance of that category),
          Casual_/Formal_ Head|Feet|Legs (Animated Woman — outfit variants)

Not a defect: this is what "the vocabulary is data and is never finished" means, and the backlog list is
doing the job it exists for. Worth doing because **phase 5 targets exactly these models** — retargeting
is to be tested on Trish, Saka and Eve — and a figure you cannot undress is a poor subject for it.

Two cautions from fitting it the first time. Rules are first-match-wins SUBSTRING, so `face` as a word
would also claim `Surface`, and `Head.*` on Trish needs looking at before guessing — six numbered heads
on one figure is more likely an LOD or a morph set than six accessories. And `WoodenBat_Saw` says `held`
generalises, which is worth confirming rather than assuming.

Do it as a vocabulary edit plus `refresh-models`; it costs a `parts_rev` bump and no release.

## Does the `dress_figure` steering actually hold? (2026-09-15)

Recorded here rather than holding phase 2 open, because it is a director-eval question and not a code
change.

On device, "remove her clothes" on Barbie took her hair. The classifier was not at fault — she
classifies cleanly, `hair` as `hair` apart from `skirt`/`top`/`underwear` as `clothing`. The director
reached for `only_body`, which removes everything removable. The fix that shipped was steering plus a
report: `dress_figure`'s docstring now maps five phrasings to the narrowest call that satisfies each and
says outright that `only_body` "is almost never what 'remove her clothes' means", and the reply lists
what came off BY CATEGORY, because three times running the director announced "clothing's all off" after
a call that also took the hair.

**Whether that is enough is unmeasured.** It cannot be settled by a unit test — the thing under test is
a model's choice between two correct-looking tool calls. What would settle it: a small eval that puts the
five phrasings to the director against a figure with hair, clothing and shoes, and asserts on the CALL
rather than the prose. That is the same shape as the other director-behaviour questions here, and worth
building once for all of them rather than once for this.

Note the category added since: `held`. `only_body` now takes the beer too, which is right, and is one
more thing a careless `only_body` removes without being asked.

## Device run 2026-10-02 — clips, faces and the facial retarget, all watched at last

The verification sequence that lived in `docs/plans/test-clips-and-faces.md` (now dissolved). Four
things had been built and verified numerically or in Blender and **none seen on a headset**. All four
work. The confirmations are in [`specs/figures.md`](../specs/figures.md) §8b/§8c/§8d/§8e; what follows
is what did NOT work, plus two checks nobody ran.

**The headline is that §8e's gate discriminates.** Office-babe → Barbie carried **78** facial bones and
refused 2; a capture clip → Eve carried 5 and refused **64**. Same code, opposite answers, and Eve's
face NOT moving is the pass. `FACE_REST_TOLERANCE` stays at 30.

### Six defects, cheapest first

1. **`neutral` on a `cc` rig is refused, and the message has a hole in it.** `neutral` is deliberately
   the empty entry in the `cc` table — it means every target to zero — so `resolve` returns
   `({}, [])`: succeeded, nothing to set. `server.py`'s `if not weights:` reads that as failure and
   prints `cannot do .` with the name missing, because `skipped` is empty too. Benign in effect
   (`clear=true` reaches the same face) and a false negative, which is the shape §2 existed to catch.
   **Fix:** empty weights with no skips is a success meaning *clear*; empty weights WITH skips is the
   real refusal. Three lines and a test. Saka is unaffected — VRM has a real `Fcl_ALL_Neutral`.

2. **The five visemes are unadvertised.** `expressions.describe()` — and therefore
   `inspect_figure`'s Face line — lists only the emotion vocabulary, so `aa`/`ee`/`ih`/`oh`/`ou` are
   reachable and undiscoverable. A director reading the tool surface cannot learn they exist. Same
   shape as 1: the surface under-reports what the runtime accepts.

3. **An unknown request field is silently ignored.** `{"face": {...}}` instead of `{"expression": …}`
   drops the key, leaves `expression` None, and answers with the generic *"pass an expression"* — so a
   typo'd field and an empty body are indistinguishable. Pydantic can be told to reject extras.

4. **`cc` `look_*` and the jaw drive CORRECTIVES, not the motion.** The big one. Alice's four `look_*`
   morphs move her **eyelids only**; her eyeballs never leave centre because they are bone-driven
   (`CC_Base_L_Eye`, `CC_Base_R_Eye`), and `Jaw_Open` is a lip corrective over `CC_Base_JawRoot`. The
   displacements would have predicted it — 0.0018–0.0129 against `Eye_Blink` at 0.0143, lid-sized.
   The spec's §8d said *"VRM aims the eyes with BONES, so that rig has no `look_*` morphs"*, which
   implied CC aims them with morphs; corrected there. **So no figure in the corpus has a gaze
   `set_expression` can drive.** Either `look_*` on a `cc` rig moves those bones, or it is refused the
   way VRM's is — a word that resolves, stores and visibly does nothing is the silent degradation this
   document keeps warning about.

5. **`1_idle_speaking` carries no audio**, although other clips in the corpus do and their audio plays.
   It is the clip that IS recorded lip sync (74.9% of its motion is `DEF-jaw_master`), so the jaw moves
   and reads as speech with nothing to hear. Not diagnosed.

6. **`smile: 0.4` is hard to tell from `joy` on Alice.** §2's third failure shape exactly: the
   Character Creator emotion composites are the least-evidenced thing in the module and
   `expressions.PROVENANCE` says so. A composite is a table entry and cheap to change — but changing it
   wants a measurement, not a guess, and `check_regions`/`check_directions` pass on both as they stand.

### Two checks nobody ran

Recorded as untested rather than left to look like passes:

- **Does an expression survive a reload?** It lives on the entity, so it should replay on the existing
  patch/snapshot path — but that is an argument, not an observation, and it is the half a unit test
  cannot reach.
- **`pc_squint` is a no-op by measurement** (0.13° from rest). If it visibly does something, the travel
  metric is lying and §8e's numbers want re-checking.

### And one caveat the retarget reported rather than hid

Eve's 21-bone inferred map **is not a chain** at `hips->spine` and `chest->left/rightShoulder`, so
motion cannot compose through those joints and that part of her lags. Her body still performs. This is
the same shifted-spine map recorded under *Where to pick up*; the rewrite said so at the point of use,
which is the argument for the notes existing.

## Open questions

1. ~~What are these models made of?~~ **Answered 2026-09-01** — see the measurement section. Re-run the
   inspection on any new source before assuming it generalizes; four models produced three rig conventions.
2. **Standardize on a base figure, or stay per-model?** A single source makes the bone map constant and
   retargeting one-time; ports make each figure a fresh discovery problem but are the only way to get a
   *specific* character. Almost certainly both, but the ratio decides how much the discovery pipeline has
   to earn its keep. The two proposed test fixtures exist to answer the aesthetic half of this.
3. **Where does motion come from?** Finding 2 measured the five `.blend` ports and found **no animations
   at all**, making sourcing-and-retargeting the price of admission. **Partly answered 2026-09-03:** three
   characters in the library ship 10, 24 and 18 clips against their own rigs, so a first `animate_model`
   needs neither Mixamo nor retargeting. Planned in § *Animation — the long-term plan*; what remains open
   is retargeting QUALITY (foot sliding, proportion mismatch, hand contact), which rotation-only transfer
   does not address.
4. **Export granularity** — one GLB per outfit, or one GLB with everything and runtime visibility?
   The outfit feature wants the latter; 117–526 k verts per figure wants the former. Probably "worn set
   plus chosen alternates", which makes outfit selection partly a conversion-time decision.
5. **Decimation policy and bone reduction.** One Grace (526 k verts) exceeds `Budget.maxTris` for the whole
   world. What target, and driven by what — a fixed budget, or measured frame time on device?
6. ~~**Life size vs. normalized height.**~~ **Settled 2026-09-03.** Figures keep their authored height,
   and the sanity clamp asked for here is built (`HUMAN_HEIGHT_M`, 0.5–3 m) — a source needing it turned
   up on the first day the library held a figure nobody had converted by hand.
7. **JCM stripping cost.** Removing driver-fired corrective morphs is required for size; how bad the
   joints look without them is a device question.
8. **Pose composition** — additive-after-mixer, or mutually exclusive. Decide before building.
9. **Attach mechanism** — `/module target` vs. a dedicated endpoint.
10. **Facing normalization** — bake the correction into the GLB at conversion (one canonical forward for
    every figure), or record `facing` in `attributes` and correct at placement? Baking is simpler downstream
    and destroys information; recording is reversible and pushes the concern into every consumer.
11. ~~**Which multimodal model** for the verification passes, and whether it extends `Captioner`?~~
    **Settled 2026-09-05, built as proposed** (`conjure/judge.py`) — Gemini 2.5 Flash for the bulk
    battery, Claude for rubric-heavy judging, and its **own** protocol beside `Captioner` because the
    return type is a structured verdict. The sub-question is answered too: a hosted model **will** judge
    clay renders of the undressed exports, without hesitation and while discriminating correctly.
12. **Which armature is the humanoid one** when a file ships several (Hitomi has five). Body-mesh binding
    cross-checked against bone count is the obvious heuristic; the hair rigs are separate skeletons and are
    exactly what spring-bone secondary motion would drive later. **Bone count alone is measurably wrong**:
    Trish's hair rig carries 679 bones against her skeleton's 362, and picking the larger one wrecked the
    render framing (2026-09-05). `pose_test.py` now picks the armature holding the most bones the humanoid
    map can name, which is the same "cross-check against something semantic" answer, one layer up.
13. **Touch response mechanism** — canned reaction clip, IK reach toward the contact point, or spring-bone
    secondary motion. Relates to the open physics-vs-parametric question ([`decisions.md`](../decisions.md) #12).
14. **Where the pose library lives** — shipped with the repo like the bundled dynamics modules, per-user
    under the data dir, or in the catalog beside the figures. It is data either way; the question is who
    can add one and whether a pose can be world- or user-scoped.
15. **Re-grounding vs. an authored root offset** for poses that change where the body's base is. Measuring
    the lowest contact joint generalizes to poses nobody authored, which is the argument for it; an
    authored offset is exact for the poses we do author and silent for the rest.
16. **Does a re-grounded pose fight `grab` or the plane anchor?** Both write the entity transform, and a
    pose that moves it is a third writer — the derived-frame hazard the rest of this document keeps
    hitting. Likely wants the drop to live on a wrapper node inside the entity rather than on the entity.

---

## Where to pick up

**Slices 1–3 are built and slice 3 has now run on device (2026-09-09).** It works: re-grounding
survives a recapture and a reload, and the director reaches for a named pose from plain English. What the
run found instead is that **the poses are geometrically right and the mesh interpenetrates** — see
[*Device run 2026-09-09*](#device-run-2026-09-09--it-works-and-the-mesh-is-the-problem-now). Take those
next, in this order:

1. ~~**Arms that hang outside the body.**~~ **Built 2026-09-10** — `body_profile`, `limb_radius` and the
   `clears` predicate. Lateral only; the forward case is still invisible.
1b. ~~**`aim` composition.**~~ **Built 2026-09-10** — `compose_frame`, and the three fold-forward poses
   it unblocked. See above.
2. **Trish's flat spine**, which is now the one thing making the library rig-dependent: 39° of trunk
   against 112–115° on the other three. It fails `crouch`, and it is why `downward-dog` failed on her
   alone. Start with the deform-reach check below — it is the same rig.
3. **The trunk deform-reach check in `validate()`** — four failures now (Trish's spine, Grace's `hips`
   as `pelvis`, `crouch` on Trish, Eve's shifted map), and it silently decides which poses port to which
   rig. Grace's has since been fixed by the anatomy override; the check would have caught it first.
4. **`inspect_figure` should say she is kneeling.** One line; `named` is already stored.
5. **Per-model clearance** — measure at import, ship it in the frame. Eve is the proof it is needed.
4. **`grab`'s selection box** ignores the pose — the stale-box family again.
5. Decide what `point` and `wave` are, given there is no finger vocabulary and there cannot be one from
   topology alone.

The original device-run note, kept because the reasoning still applies to the *next* slice: re-grounding is client code, its unit tests stub A-Frame entirely,
and the one bug already found at that seam — the server sending a `named` property the component never
declared, so A-Frame dropped it — was found by reading rather than running. Every slice in this document
has a device-run section and every one of them found something.

What a device run should settle: whether the settle lift survives the anchor solver re-placing the
entity each capture (it moves the MESH inside the entity, so it should, and "should" is the word that
has been wrong here repeatedly); whether a kneeling figure meets the real floor at life size; and
whether the 13 poses read as themselves at human scale, which a 512-pixel render cannot answer.
Remember `ctl refresh-models`, and re-place any figure already in a world — placed figures hold the meta
they were placed with.

Then: **the trunk deform-reach check in `validate()`**, which has now failed three times (Trish's spine,
Grace's `hips`, `crouch` on Trish) and silently decides which named poses port to which rig. Slice 3
made that consequential rather than theoretical.

The slices, in the order they were built — the second exists to keep the first true, and the third is
the first thing the vocabulary buys rather than protects:

1. ~~**`aim`** — absolute directions, plus worked examples in the tool description.~~ **Built
   2026-09-03**, verified in render on all three rigs. Whether the *tool description* now steers the
   director correctly is exactly what is not yet known — that is slice 2's job, and the first thing to
   point it at is the three utterances that failed: "raise her arm up", "point her arm down", "spread
   her legs apart".
1b. ~~**Joint limits**~~ **Built 2026-09-03**, after `aim` made it easy to ask for the impossible. Per
   semantic bone, shipped with the frame, clamped on both sides of the wire and reported back.
2. ~~**The eval harness at the utterance layer**~~ **Built 2026-09-05** — 20 phrases × 3 rigs, scored on
   the call and the geometry, with a rendered pair shown to a judge whose verdict is **advisory**.
   Call and geometry: 60/60 on every run. The judge's verdicts did not reproduce and it passes a figure
   with its head on backwards, so it does not gate anything yet — the whole argument is under
   [*What the harness measured*](#what-the-harness-measured-2026-09-05), and every finding but one was
   about the design in this document rather than the code it was pointed at.
3. ~~**Named poses + re-grounding**~~ **Built 2026-09-05** — 13 poses in `conjure/poses.py`, each with
   the geometric signature that defines it, 12 of 13 clean on all three rigs. Re-grounding lives in
   `figure.js` and settles the lowest mapped joint back to its rest height. What the authoring loop
   found is under [*Authoring the library*](#authoring-the-library-2026-09-05) — including that the
   `kneel` authored in this document is not a kneel.
4. **Outfits** (Phase 2) — deferred by choice; also wants a re-conversion with clothing.
5. **Animation** — § *Animation — the long-term plan*. Stage 1 plays the 52 clips already in the
   library; everything past that waits on the FBX front door and a decision about composition.



State to be aware of when resuming:

**The library** (after the 2026-09-03 work; `ctl refresh-models` after any restart, `FRAME_REV` is 9):

| figure | source | map | notes |
|---|---|---|---|
| Grace | Daz Genesis 8 | `convention:rigify-fk`, 21 | body-only in the catalog; **legs and pelvis pale** (below) |
| Yuffie | Daz Genesis 8.1 | `convention:rigify-fk`, 21 | **torso black**; arms and face correct after the colour fix |
| Trish | Daz Genesis 8 | `convention:rigify-fk`, 21 | materials fully correct; hands ride `hand.fk` |
| Saka | VRoid | `vrm`, 54 | the control — clean through every stage |
| Animated Woman ×2, Steve | asset packs | `convention:mixamo` / `dot-side` | clothed, 2–3 k tris, **ship 10–24 clips each** |
| Tamaki | DOA / Rigify | none | validates as inert; needs the conversion rebuild |

Converted files not yet imported live at `/tmp/`: `trish_nude.glb` (fixed skin),
`yuffie_nude.glb` (arms/face fixed), plus the dressed `grace2/yuffie2/trish2.glb`. Grace's body-only
export is byte-identical to the `c8421e03…` already catalogued — the colour fix changed nothing for her.

**Known defects, in the order I would take them:**

- **Grace's legs, Yuffie's torso** — the exporter picks a mask as base colour; see § *The materials that
  are still wrong*. Two candidate fixes recorded there.
- **Tamaki cannot be posed** — the constraint-graph rebuild does not fire on her rig; likely unblocks
  Hitomi and Leifang too.
- **`leftHand` on a Daz rig** now resolves to `hand.fk.L` via layer 1, so the old fingertip defect is
  gone — but rigs that fall through to layer 2 can still hit it.
- **Trish's mapped `spine` drives nothing but her waist** — her spine bones are siblings, not a chain, so
  a bow does not tip her shoulders and `validate()` passes it. Found by the harness; see
  [*What the harness measured*](#what-the-harness-measured-2026-09-05).
- **The judge does not gate anything** — it passes a figure with its head on backwards, and its verdicts
  moved between five identical runs. Advisory by default; every battery prints the calibration result
  first so nobody has to remember this. (Recognition — *"which pose is this?"* — does work and is used by
  the pose library.)
- **Arms hang INTO the body** on `stand` and every leg pose; `arms-crossed` folds inside the chest;
  `hands-on-hips` does not touch. Measured on device 2026-09-09. No geometric signature can catch this —
  a signature asserts where joints are, never whether flesh intersects flesh.
- **`sit` floats above a seat**, rig-dependently — an inch on Grace, several inches on the shorter Saka.
- **`point` and `wave` read as reaching**, because there is no finger vocabulary and none is recoverable
  from topology.
- **`inspect_figure` never reports the pose name**, though `named` is stored for exactly that.
- **Trish's legs deform when kneeling** — right orientation, wrong shape. Same rig as the flat spine.
- ~~**`aim` is not absolute once the trunk is posed**~~ **Fixed 2026-09-10** by `figures.compose_frame`;
  arms land within a degree of plumb on all four rigs under any trunk fold. `all-fours`, `bend-over` and
  `bend-over-wide` shipped with it.
- **`downward-dog` needs hands ON the floor and rotation cannot reach.** 0.21h short on Grace, 0.15h on
  Saka, 0.41h on Trish, at the fullest fold the limits allow with the arms plumb. Tier 3, not tier 1.
- **Trish's flat spine is now the biggest single rig defect.** Her trunk folds 39° where Grace, Saka and
  Jane all reach 112–115°, and it is what fails `crouch` on her and what cut `downward-dog`. Same rig as
  the legs that deform when kneeling. **Ranked first** of the open figure work now.
- **`clears` measures LATERAL clearance only.** The forward case — a forearm inside the chest — needs an
  origin at the centre of the torso's depth, which nothing computes; measuring "forward" from the hips
  joint produced numbers that looked authoritative and were not. `arms-crossed` was fixed by rendering
  and looking instead, so it has no regression guard.
- **`hands-on-hips` hands still do not touch.** Untouched by the mesh work; wants the same treatment.
- **Eve confirmed on device 2026-09-10**: `bow` and `crouch` bend her one joint too high (the shifted
  map), and she is heavier than the cast so 8° of arm clearance is not enough for her.
- **Akari measured 2026-09-11**: an 18.0 cm torso half-width against the cast's 6.5–15.9, and she fails
  `clears` on `kneel` and `stand` at wrist AND elbow. Second model outside the sample, first with a
  number — per-model clearance now has a reproduction rather than an anecdote.
- **Eve's inferred map is shifted one joint up the spine**, so trunk poses act too high — and the mesh
  measurement believed it, reporting a 10 cm "torso". See above; the measurement needs a sanity check.
- Figures already placed in a world hold the meta they were placed with. Re-place after any refresh.
- The anatomical-pose work and the void-frame branch are both merged to `main` and pushed.

## Phasing

| Phase | Work | Why here |
|---|---|---|
| **0** | One model, end to end, **no new abstractions.** Convert by hand, import, place, look. | Answers what design cannot: life size, facing, feet on floor, frame cost, and whether `grab` behaves on a skinned mesh. Almost every remaining uncertainty is empirical. |
| **1** | Conversion + discovery pipeline: headless Blender, GLB JSON extraction, convention table, topology inference, LLM labeling, visual verification, validator, one human confirm. | The heart, and the largest piece. Mostly pure Python ⇒ mostly testable. |
| **2** | `figure` component + endpoint + tools. Outfits and clips. | First user-visible payoff: *"change her jacket"*, *"have her wave"*. |
| **3** | Posing, with the composition question already settled. | **Under way.** The anatomical frame shipped 2026-09-02; `aim`, the eval harness and named poses are designed and next. |
| **4** | Clips, then locomotion (A for scripted, C for reactive) and touch (B). | Planned in § *Animation — the long-term plan*. Stage 1 is playable on library content today; Mixamo waits on the FBX front door. |

Phase 0 should start as soon as a real model file exists, and does not depend on any decision above.
