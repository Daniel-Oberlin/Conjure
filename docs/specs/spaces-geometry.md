# Spaces ↔ geometry — capture, identity, placement, stability

**Living spec.** Describes what is built and how it behaves today. Unfinished work, future directions,
and known problems live in [`docs/backlogs/spaces-geometry.md`](../backlogs/spaces-geometry.md);
rejected alternatives and the reasoning behind consequential forks live in
[`docs/decisions.md`](../decisions.md).

This is the layer that decides **where a surface is** and **which surface it is** — plane capture,
registration, identity correspondence, plane-relative placement, and keeping all of it off the frame
budget. The space *record* is [`specs/spaces.md`](./spaces.md); how a world *styles* those surfaces is
[`specs/worlds-surfaces.md`](./worlds-surfaces.md).

---

## 1. The finding that shapes everything

The Quest's map of a multi-room space is **locally non-rigid**. Measured on-device with the residual
probe (`--debug-registration`): a return session's live geometry differs from the persisted snapshot by
**up to ~9 cm, concentrated in one region**, which **no single rigid transform can reconcile**.

That one fact rules out the obvious architecture. Broadcasting one headset's coordinates and asking
another to render them *guarantees* a one-sided shift — there is no transform that makes both right.

So the system is **local-first**:

> Share **identity and meaning**. Keep **coordinates local**. Define the placement of free content by
> **distances to locally-precise planes**, never by a shared coordinate.

Two supporting observations make it work:

- Wall **planes** (normal + perpendicular offset) and the **floor** are estimated far more stably across
  captures than wall **centres and extents**, which depend on how much of the wall you happened to see.
  So anchor to *planes*, not to poses.
- **Registration's real job is identity correspondence** — "which of my local surfaces *is* `wall_3`" —
  not coordinate sharing.

The consequence to internalise: **physical consistency is preserved; coordinate agreement is neither
achieved, needed, nor observable.** Two headsets in one space hold numbers that differ by centimetres
and both render content onto the same real wall.

---

## 2. Frames

| Frame | Scope | Stable? | Role |
|---|---|---|---|
| **F_real** | the physical space | ground truth | what every render must *visually* match (passthrough) |
| **F_track** | one headset, one session (WebXR `local-floor`) | no — drifts, can jump | **everything renders here**: live surfaces, on-surface content, all plane-relative content |
| **F_ref** | the seed's frame | — | **internal to registration only**; also the frame head poses are reported in. Nothing is *rendered* in F_ref |

**There is no shared render frame.** Registration still solves `T : F_track → F_ref` (`Tmat` in code),
but its useful output is the **id correspondence**. `#world-root` is held at **identity** for a captured
space (`conjure-client.js:1767`); content is F_track-native.

This is what buys drift immunity for free: when tracking jumps, the detected walls jump, and every
plane-relative anchor **re-solves against the jumped walls** — content stays glued to the walls, and so
to passthrough, with no frame-transform bookkeeping.

### 2.1 What `Tmat` is still used for

It is not dead, just demoted. In a captured space it drives **no render transform**. It is used for:

1. **Id correspondence** — the transform that lets `assignRefs` / `matchInset` pair live planes with reference surfaces.
2. **Head pose in F_ref** — `presenceTick` applies `T · camera_F_track` so the server's `gaze` /
   `view_relative` ("the wall in front of me") resolves in the shared frame.
3. **Skybox heading** — `_pinSky` applies `T⁻¹`'s rotation so the sky holds a consistent space-relative
   heading despite world-root being identity.
4. **The void/outdoor world**, which has no real surfaces to anchor to and therefore *does* park
   `#world-root` at `Tmat⁻¹`.

### 2.2 Coordinate and normal conventions

Three.js / A-Frame convention: right-handed, **+X right, +Y up, camera forward −Z**.

Plane conventions differ between capture and render, and the conversion is a real source of bugs:

| | Plane lies in | Normal is |
|---|---|---|
| **WebXR plane** (capture) | local X-Z | local **+Y** |
| **A-Frame `a-plane`** (render) | local X-Y | local **+Z** |

Capture applies an extra −90° X rotation and emits Euler in **YXZ** order. YXZ is not a preference —
A-Frame stores and applies rotations with YXZ semantics, so any quaternion→Euler conversion in this
pipeline must use it or the result is silently wrong.

**Normal semantics:** captured surface normals point **outward from the space**, so the interior-facing
direction is `−normal`. **Wall-art is the exception** — its live normal may arrive *inward*, roughly
180° from its host wall. Consumers compensate (`_face_interior` on the server; `hostWallFor` and
`snapInsets` test `|dot|` rather than `dot`) rather than the convention being normalised at ingest; see
[`backlogs/worlds-surfaces.md`](../backlogs/worlds-surfaces.md). Inset **identity** never reads the
normal at all (§6.1), which is why the coincident-flip fallback the old centroid matcher carried for
wall art was dead code from 2026-07-24 and was deleted on 2026-10-17 — this paragraph described it as
load-bearing for nearly three months after it stopped being called.

---

## 3. What is shared, what is local

| | Shared (server, owner-authored) | Local (each client) |
|---|---|---|
| Surface **set** — ids, semantics, including insets | ✅ | detects and renders each locally |
| Per-surface **styling** | ✅ by id | applied by id to local geometry |
| **On-surface** content (a photo on a wall) | ✅ by id, surface-relative | rides its **local** host surface |
| **Free** content, skybox, streamed avatars | ✅ as **plane-relative anchors** | **re-solved** against local planes |
| **Seed** — the reference constellation + anchors | ✅ (also the server's own solver geometry) | registers against it; recovers missing surfaces from it |
| Exact surface **pose / extent** | ❌ **never shared** | ✅ each client's own live estimate |

**The server is a solver too.** The seed *is* the server's local geometry. When it answers a pose-relative
question ("the wall I'm looking at", `view_relative`), it runs the *same* plane-relative solve against
the seed that a client runs against its live capture. One algorithm, two hosts — the server is just
another client whose walls happen to be the seed.

---

## 4. Registration — recovering identity by consensus

The hard part is a chicken-and-egg: you need the transform to know which detected plane is which
reference surface, but you need correspondences to find the transform. It is solved by **consensus, not
proximity**, so it works no matter how far the frame jumped.

The trust gate upstream guarantees a level floor, so gravity, pitch and roll are pinned and the only
unknowns are **yaw about up plus an x/z translation**:

1. **Yaw — normal-direction histogram.** For every same-semantic, similar-size *vertical* pair (current ↔
   reference), record the delta of their normal yaws. A global rotation θ shifts *every* true pair's
   normal by the same θ, so real pairs pile into one 6° bin while mismatches scatter. The modal peaks are
   the candidate yaws — position-free, so any offset is fine. Top-5 peaks are kept, because clutter can
   dilute the true one.
2. **Translation — grid vote.** For each candidate yaw, rotate the current positions and bin the implied
   `ref.pos − R·cur.pos` over same-size pairs into a 0.25 m grid. The densest cell is the consensus
   translation.
3. **Score — coverage.** Build the transform, project all planes, and count how many **distinct
   reference surfaces are covered** within `INLIER_M` (0.4 m) of a same-semantic reference.

**Acceptance** requires `cov ≥ MIN_COV` (4) **and** `cov ≥ MIN_COV_FRAC · |ref|` (0.3). Otherwise it
returns no lock and the client holds its last good frame.

Two properties follow from scoring coverage rather than fraction-of-detected:

- **Extra clutter cannot sink a lock.** A guest seeing furniture the owner never captured does not get
  penalised for it.
- **Fragmentation cannot double-count.** Two live planes covering one reference surface score once.

### 4.0a The load gate — do not name surfaces from a half-loaded space

`detectedPlanes` is the persisted Room Setup delivered **wholesale**, not something that fills in as you
look around — so a settled session sees essentially all of it, and a capture holding a small fraction means
the Quest has not finished restoring the space. Entering AR, that takes seconds.

Acting on those captures re-mints walls. Registration accepts a lock at 30% coverage, so a third of the space
is enough to solve a frame — and a frame solved from a third of the geometry was measured **~17 cm out in
x/z**, past `matchWall`'s perpendicular tolerance. The wall is rejected, a new id minted, and the original
pruned three captures later, **taking its styling with it**. Measured: two sessions that began at 4 and 16
planes against a 58-surface seed both re-minted walls; one that began at 58 churned nothing.

So a capture below `LOAD_FRAC` (0.6) of the seed's surface count **holds**, exactly as the trust gate holds
a tilted one — no identity, no render, no post. The cost is a couple of seconds of passthrough on entry,
which is honest: the space genuinely is not known yet.

`WM.loadGate` returns `hold`, `go`, or **`forced`**. The last is a deadlock escape, not a tuning outcome: a
space that has genuinely *shrunk* could never reach the threshold, and holding forever would also block
posting the removal — the wall-less-seed deadlock in a new costume ([backlog](../backlogs/spaces-geometry.md)).
After `LOAD_PATIENCE` captures it proceeds and says so, so a forced pass is never mistaken for a healthy one.

**This gate holds the render and the vote; it no longer stands alone for identity.** The identity
question it was built for — *does this capture account for enough of the reference?* — is asked again,
better, by `mayMutateIdentity`'s coverage test (§4.0c), which measures `register`'s actual pairings
against the live reference rather than a plane count, and so also catches the case a count cannot see: a
full capture paired to the wrong reference. The two tests used to share the number 0.6 by coincidence;
they still do, and only the fit test decides whether a surface may be minted or pruned. A forced pass here
needs no second flag because a capture that forces through with a third of the room fails coverage on
its own. The seed floor below which there is "nothing to compare against" is `space_min_surfaces` (8) —
the same setting that sizes the server's prune guard (§8), because both ask whether a seed is a room yet.

**A failed registration doubles as a "you are not in this space" signal.** A genuinely different space
cannot consistently cover ≥4 reference surfaces, which is exactly what `selectSpace` exploits for space
selection ([`specs/spaces.md §6`](./spaces.md)). The caveat worth stating: *different space* and *bad
tracking* both surface as the same no-lock.

### 4.0b The selection gate — do not register against a space you may not be standing in

That caveat bit, 2026-09-22. The location fix is acquired eagerly on page load, but entering AR before it
lands leaves the client holding the space from its **last session** — and registering the live room against
that is comparing this building with another one. Measured: a three-room home scored `cov=9/57` against a
space 700 km away, which is a no-lock, so passthrough came up with the step-out hint. Tracking was perfect;
the client simply did not know where it was yet. Six seconds later the fix arrived, `space-1` matched, and
it locked — but the hint had already sent the user out of the guardian and back, which restarts the session
and the wait. Three attempts for a six-second fix.

So `WM.selectGate` **holds** every capture while selection is unresolved (`awaitingSpace`): no registration,
no lost-marking. Nothing is hidden that was not already hidden, because that window is blanked to
passthrough anyway, and the candidate vote runs ahead of this gate — it is what resolves the hold. After
`8` held captures it returns `forced`, the same deadlock escape `loadGate` has, and says so.

**Forced is sticky.** Once patience runs out, every capture passes as forced until the vote lands, and
`_selForced` is cleared only when it does. The first version reset the hold counter on the forced pass,
which re-armed the hold: eight held captures, one forced pass, eight more — a one-in-nine duty cycle,
and since the irreversible work refused the one, identity was withheld for the whole run. That is the
deadlock the escape hatch exists to prevent, rebuilt one layer up. What a forced pass may do is decided
in §4.0c: no prunes, and mints only into a space that has no seed yet. `space.selected` fires once with
`forced: true` at the transition and once more, with `afterForced`, when selection finally resolves.
The no-match vote commits at `space_min_walls` (6) verticals, the same floor the void frame gate uses.

**Known limit — symmetry.** A symmetric room with equal opposite walls is genuinely ambiguous from one
vantage; the vote can lock 180° off. Distinguishing features (differently-sized walls, doors, wall-art)
resolve it. This is the same class as the boundary-flip below.

### 4.0c The settle gate — do not do the irreversible things while the device is still revising

The two gates above ask *"can I see enough of the room?"* and *"which space is this?"*. Neither asks the
question that decides whether a comparison can be trusted: **has the headset stopped moving its own
planes?** On 2026-09-29 that gap cost a wall. The selection gate forced at 2.8 s (its patience is 8, and
it records `forced` precisely so a forced pass is never mistaken for a healthy one); 19 ms later matching
ran against a device model still ~13 cm from the stored one; `real_wall_157` missed the perpendicular gate
by 4.6 cm; a new id was minted beside it and the original pruned, **carrying the grey the director had
applied to it** — the one thing in a surface record that cannot be re-derived.

The load gate could not have caught it. `detectedPlanes` is the persisted Room Setup delivered wholesale
(§8), so "enough of the room" is satisfied in ~300 ms while the frame is still settling for the best part
of a minute. The precondition it tests is met instantly by the very thing that makes the failure possible.

**`WM.settleGate` measures the device against ITSELF** — the RMS its own planes moved since the last
capture, keyed on the `XRPlane` object, which `detectedPlanes` returns identically while a plane stays
tracked. Deliberately not distance-from-stored: that stays large when the room genuinely changed, so a
gate built on it holds for ever or needs a timeout, and the timeout is what happened here. Self-movement
goes quiet as soon as the device stops revising, whatever the room did, and it needs no reference at all —
so it works on a first capture, in a new space, and for a guest with nothing stored.

It takes a **run** of quiet captures (`settle_rms` 4 mm, `settle_run` 3) because a settle passes through
small values on the way down, and it gives up settled status on a **single** capture of movement. The
asymmetry is the point: one capture of movement is enough to make a prune wrong; one quiet capture is not
enough to make it right.

**A sample only counts across a real interval, and that is not a detail** — the first version of this
gate had no such rule and opened after **906 ms** on 2026-09-30, letting through exactly what it exists
to prevent: `real_wall_19` (styled `#555555`) and `real_window_43` (styled `#00008b`) pruned, and Saka's
anchor left one wall short so she moved rooms. It had read a movement of **exactly zero** and counted it
as calm.

It was not calm. During loading and selection the capture retries every ~300 ms rather than the usual 2 s,
and the device does not republish plane poses that fast — so the probe compared two samples taken between
updates. **Zero movement over 300 ms means no new data, not convergence**, and the refinement's own spread
was still 64 mm at six seconds. So `WM.settleRms` refuses a verdict unless the pairs span at least
`settle_gap_ms` (default: the capture interval), enough planes were compared, and the plane set has
stopped growing — and the caller holds each plane's previous pose until the gap is wide enough rather than
overwriting it every retry, or the baseline is refreshed faster than the device moves and the interval
never opens.

Zero *is* allowed to count once those hold: a converged device may legitimately republish identical poses,
and refusing that would mean never settling, and so never recording a new surface again.

**A withheld mint is discarded, not released** (`WM.discardProvisional`), and the first version got this
wrong at some cost. It released them when the gate opened, reasoning that a provisional id "either matched
something real or is a genuine new surface". It does neither: it is an id invented on a bad frame, and the
frame improving does not make it true. On 2026-10-08 eleven such ids were withheld correctly at 2.8 s and
promoted nine seconds later, growing the seed **68 → 78** against a device that only ever reported **66**
planes. A dozen surfaces could then never be matched again, and the churn that eventually pruned them took
styled neighbours with it — `real_floor_10`, `real_shelf_29`, `real_wall_22` — and left `real_floor_171`,
one of the false mints, as the kitchen's defining floor.

So they are dropped from the constellation at the settle transition, **before that capture's matching
runs**, and the planes they stood for are re-matched against the good frame in the same capture. They
almost always answer to the reference they should have matched first time. `churn.provisional_dropped`
records how many.

**Settling is one of three questions, not the whole test** (`WM.mayMutateIdentity`). It asks whether the
device stopped moving, and a calm device can still be paired with a transform that is simply wrong —
2026-10-08 read plane movement of 0.3–2.8 mm while mints missed by 0.42 m and 0.53 m perpendicular, with a
2.6 m along-wall gap and a floor 0.62 m out. The device had settled; the fit had not. Heavy rendering load
is how that arises: the capture runs in the render loop, and that session starved it to gaps of 13.6 s,
10.0 s, 18.0 s and **43.4 s** against a 2 s cadence, with five `track.reset`s.

| asked | refuses when | why it is separate |
|---|---|---|
| **settled** | the device is still revising its planes | the model is moving, so any comparison is a snapshot of a moving target |
| **not forced** | selection ran out of patience instead of resolving (§4.0b) — **refuses prunes always, and mints unless the space has no seed** | the gate records `forced` so it is never mistaken for a healthy pass; `s_x1ggz0` forced on 2026-10-08 and minted eleven surfaces 1.7 s later into a seeded space, and nothing had ever read the flag |
| **fit** | coverage below `fit_min_cov` (0.6) or mean residual above `fit_max_resid` (0.08 m) | the device may be calm while our transform does not explain the room |

One predicate with a named reason rather than three flags, because the value of this whole campaign has
been that the log can tell the causes apart: `space.hold` records `why` on every change, so a session that
never mints says which of the three was responsible. The reasons are ordered most-fundamental first, so a
capture that is both moving and forced reports `moving`. An unknown fit — before the first `register` —
does not block: absent evidence must not hold for ever, and `settled`/`forced` still have to pass.

**The predicate answers mint and prune separately**, and `forced` is where the two part. A forced
selection means *we do not know which space this is*. A prune under that doubt removes a surface from a
record we may not be standing in, and a mint into a seeded space adds a stranger's wall to it — both
refused. But a mint into an **empty** seed invents nothing about anyone else's room: the only record it
can reach is the one this session is the first to write. The first version refused that too, and with
the sticky-forced fault above it produced a space that could never be captured at all. Coverage and
residual still apply to a seedless mint, measured against this session's own constellation. `space.hold`
carries `mint` and `prune` as separate booleans beside `why`, plus `seeded`, the live reference count and
how many of it `register` matched, so the verdict can be re-derived from the line.

**Coverage is measured against the live reference.** `_ref` keeps an entry after its surface has gone,
so that a surface which comes back keeps its number (§8), and a denominator that counted those would let
coverage decay with every prune until the gate shut for good on a healthy room. Entries whose absence
counter has crossed the line are left out of the count.

While unsettled, the client still registers, renders and posts — only the two irreversible things are
withheld:

| Withheld | Why |
|---|---|
| **absence** — an unmatched reference does not accumulate toward removal | the prune is what destroys styling. Not counted rather than counted-and-ignored: a tally that built through the settle would fire the instant it ended, which is the same bug with a delay |
| **a mint reaching the POST** — a new id is still issued so this session can render and track the plane, but it is held out of the capture, and **discarded when the model settles** rather than released | the same 13 cm that stops a wall matching invents one beside it; 2026-09-29 minted `_160` and `_161` in the capture that lost `_157`. A genuinely new surface arrives a few seconds later. `churn.mint` carries `held: true` for these, so a surface that never reaches the seed can be traced to the capture that minted it |

**There is one absence counter** (`WM.absenceStep`, `ABSENT_N` = 3), and every consequence of a surface
not being seen reads it: the element leaves the render, the owner drops the id from its POST set, and
the log writes `miss`/`regain` — all on the same capture, never one without the others. There used to be
three — the DOM's, the post model's and the churn log's, each with its own three-miss rule — and only the
post model's was gated on the settle, so a guest's render and the owner's record could disagree about
whether a wall existed, and the log needed a fourth map to stay quiet about reference entries that had
never matched. The cost of gating the render too is that a genuinely removed surface stays drawn until
the device is still: a ghost wall in passthrough for a few seconds, cheap and self-correcting, against a
prune that is neither. An element whose id has no reference entry at all — a provisional id discarded at
the settle transition — is dropped at once, since nothing can ever be captured under it again.

Rendering is **not** gated. Drawing a surface slightly out is cheap and self-correcting; forgetting one is
not, and holding the view would pay a per-session cost against the risk that is already harmless — and
would still need a timeout, which is the failure this section exists to remove.

`space.settle` logs the curve while it moves and both transitions, because the shape is what matters: a
log recording only endpoints could not have shown that the 2026-09-29 damage happened at 2.8 s.

**The thresholds are provisional, and the reason is worth stating.** `settle_rms` 4 mm was chosen against
the only settle curve on record — the per-room *registration residual* of 2026-09-29, 131 mm decaying to
2 mm over about fifty seconds. That is **distance-from-stored, which is not the quantity this gate
measures**, and the whole argument above is that the two differ. Self-movement should be smaller and
should fall faster, since it is a per-capture delta rather than an accumulated offset, but nobody has
seen it yet: the probe is newer than any session. So the first device run with `space.settle` in the log
sets these numbers, and until then 4 mm is a placeholder rather than a measurement.

### 4.4 Per-room residuals — translation applied behind a knob, rotation measured only

§1's finding is that one rigid transform cannot fit a multi-room space: the map is locally non-rigid by up
to ~9 cm. Registration still solves exactly one, so every room but the one the fit favours carries a
residual offset, and `matchWall`'s 150 mm perpendicular budget absorbs it silently.

`SpaceSnap.roomResiduals` measures that per room, given the correspondences `register` already produced.
**Nothing is applied.** The first increment is finding out how large the effect is in the field, because
~9 cm is an aggregate from one space on one day.

**Perpendicular offsets, never centroid deltas.** A wall's captured centre slides metres along the wall
between captures — a scan artifact, which is exactly why `matchWall` refuses to key on it (§4.2) — so
averaging centre-to-centre offsets averages that noise. Each matched reference plane contributes only the
component along its own normal, and the room's x/z translation is the small least-squares fit over those.

**x/z and y are solved apart, because they are constrained apart.** A vertical plane says nothing about
height; a horizontal says nothing about ground position. Solving them together would let a room with no
captured floor invent a height out of wall noise, so a room without a horizontal surface reports **no
`dy`** rather than a fabricated one.

**`dy` is part of the per-room fit, and never reaches the detector.** Those are two different statements
and conflating them is easy. The refinement *does* use y — that is what recovers the identity of a room
displaced only in height, which is the raised-floor fault (90–276 mm); leave y out and such a room keeps
its whole residual, fails the `after < before` guard, and gets logged as *would not apply* for precisely
the fault the measurement exists to catch. What must never happen is the other direction: `levelDeviation`
compares raw seed height against raw live height, and its baseline is valid **only** because that
comparison passes through no transform (§10.2). Feed it a corrected height and it cancels the quantity it
measures. Kept apart, the two are independent estimates of one displacement — a cross-check.

**x/z and y are bounded separately, because they fail differently.** A large ground offset is evidence of
a bad global lock; a large height offset is not. The floating-room displacement is genuinely unbounded —
observed three times larger between one morning and one afternoon — and the unmerged correction's own
0.15 m ceiling would have refused the very fault it was written for.

The guards (≥4 pairs, ≥2 walls, a non-degenerate solve, ≤0.25 m in x/z, ≤0.6 m in y, and the fit must
reduce the room's residual) are evaluated on every fit and logged as `would_apply`, so the field data says
whether the refinement would have been accepted rather than only what it computed.

**Rotation is measured and not applied, and it is measured from the NORMALS.** The fit is translation-only
because the residual it is built on cannot see a rotation: a wall's perpendicular offset is first-order
blind to its own room turning. For an axis-aligned rectangular room every wall's ∂offset/∂θ is **exactly
zero**, because each normal is perpendicular to that wall's offset from the room centre — rotate such a
room and no wall moves off its own reference *plane*, the planes turn in place. A θ fitted from positions
therefore reads ~0 on a square room and ill-conditioned noise on a nearly-square one, which is what a test
of a known 1.5° rotation found when it recovered 0.75°.

So `register` records each matched plane's `nyaw` carried through the trial yaw, and the per-room fit
reports `dyaw` as the circular mean of reference-minus-candidate normal yaw, with **`yawSd` beside it**.
The spread is what makes the mean readable: a room that genuinely rotated turns every wall in it by the
same angle, so the spread is small; one wall paired with the wrong reference moves the mean a little and
the spread a lot. `yaw_would_apply` requires both within 3° and the mean larger than its own spread —
a disagreement wider than itself is not a rotation.

This is the same measure-before-apply discipline the translation was held to, and for the same reason:
translation-only leaves a median 3.8 mm across 58 settled fits, which is noise, but 8 of them leave over
20 mm and one 89 mm. A per-room yaw is one of the few things that residue can be; a single bad pairing and
a mis-lock are the others, and only the field data separates them.

**Applying it — `SpaceSnap.refineRefs`, off unless `room_refine` is set.** A copy of the reference
constellation with each room moved onto where this capture found it, passed to `assignRefs` in place of
the real one. **Identity only**: the copy is never persisted, never rendered, and never reaches
`levelDeviation`, whose baseline is valid precisely because it compares raw seed against raw live (§10.2).
Each refined entry carries `_orig`, and the caller maps a winner back before mutating it — a copy that
reached `_ref` would move the seed by the amount we declined to persist.

**Only a room's deviation from the common offset is applied, never its whole delta.** A session opens at
150–180 mm with every room decaying together on one curve: that shared component is the whole space's
tracking settling, which is the global solve's business, and a per-room refinement that "corrected" it
would be doing the global fit's job worse. Subtracting the mean makes a whole-space settle a no-op by
construction rather than by a tuned threshold, and leaves exactly the quantity this exists for — one room
displaced while the others are not. `room_refine_min_spread` (0.02 m) then asks only whether that
remaining disagreement is worth acting on; below it nothing is copied at all. Two rooms are the minimum,
since a single room's delta *is* the global fit rather than a disagreement with it.

It is **off by default**, and that is a statement about asymmetry rather than confidence: it changes
surface identity, identity is what carries a user's styling, so a wrong refinement costs data while a
right one buys margin. Measured room-to-room disagreement is a median **3.2 mm** across 16 logged
sessions — under the floor, so nothing would move — against **78.6 mm** in one of them, which is the
raised-floor fault's shape (104 mm, floor and ceiling agreeing within 1 mm). A `room.refine` event records
the spread and the common offset whenever rooms are moved.

Emission is change-gated by `WM.roomResidualGate` — first fit, a move past 1 cm, or a flipped verdict —
so a settled space still emits nothing, which is what makes §10's log affordable to leave running for
weeks.

**`dy` is not a proxy for the floating-room fault, and the cross-check runs one way.** Measured on device
2026-09-23: at settle every room's `dy` sat within 4 mm of zero while `level.anomaly` was reporting
`real_ceiling_25` at **+71 mm**. That is not a contradiction — the two probes answer different questions:

| | finds |
|---|---|
| `levelDeviation` (§10.2) | **one surface** displaced relative to the rest of the space |
| `roomResiduals` | a **rigid translation of a whole room** |

One ceiling 71 mm out is, to a rigid fit over that room's twenty-odd surfaces, an outlier to be averaged
away — correctly, because one surface moving is not the room moving. The two agreed during the opening
transient only because everything was moving at once.

So a large per-room `dy` **is** evidence of a whole-room displacement and the detector should corroborate
it; a detector anomaly does **not** imply a `dy`. Reading the implication backwards would dismiss a real
single-surface fault because the room fit looks clean.

**Read the last epoch, not the first.** A session opens at 150–170 mm and decays to 5–16 mm over ~15 s as
tracking settles — all rooms together, on one curve. A single `room.residual` row taken early overstates
the effect by an order of magnitude, which is how the first reading of this data was misjudged.

### 4.1 The boundary flip

Measured on-device: **leaving the guardian boundary and returning relocalizes the whole tracking frame**
— a single rigid jump of ~167° yaw plus ~3 m translation, gravity preserved. A WebXR anchor flips with
it, so anchor-relative storage does not survive. A re-detected plane is a brand-new `XRPlane`, so
object-identity caching cannot help either.

Consensus registration handles it, because recovering yaw from the *shift in normal directions* needs no
prior pairing — a ~180° flip is just another θ. Validated against real before/after captures: **43/44
surfaces keep their id across the flip**, against 1/47 before. A WebXR anchor is now only the
**bootstrap** frame for the very first capture.

### 4.1.1 While it can't lock

A capture that fails to register **holds the last good frame and skips the render** — deliberately, so a
tilted or wrong-frame snapshot is never shown, posted, or allowed to pollute the reference. The cost is
that the held frame is in the *old* F_track, so after a relocalization the space on screen is visibly
rotated until a lock returns.

Because the space is wrong from that first held capture, the fallback that explains it has to track the
failure rather than lag it. After a short grace the client reveals passthrough — hiding `#world-root`,
the sky and the scaffold — and shows a headset-locked hint. It restores on recovery.

**The hint names its cause** (`WM.relocHint`, from `_regStat`), because one message served three and only
one of them was true. "Step out of your play area and back in" re-localizes the headset, which fixes a lost
lock and does nothing for a room still materializing or a space not yet identified — and following it
restarts the session, which is how a six-second wait became three attempts (§4.0b). A lost lock keeps that
wording; the load gate says the room is being restored; the selection gate says it is working out which
space you are in. Neither of those asks for anything.

**A fourth cause: the floor moved, not the room** (2026-11-17). The headset's floor height is not constant
between sessions — one room's floors read +0.24, −0.24, −0.34, −0.05 and +0.20 m across five sessions.
Registration solves yaw and x/z only and scores inliers in 3-D within `INLIER_M` (0.4 m), so a session whose
floor sits more than ~0.4 m from where the space was recorded scores ~0 against its *own* room (2/64 that
day). When a lock fails, `register` therefore asks one more question — `SpaceSnap.heightShift`: vote a
vertical offset from floor↔floor and ceiling↔ceiling pairs (5 cm bins), and re-run the level solve with the
capture shifted by it. If that locks and the offset is ≥ 0.15 m, the result carries `heightShift` and its
`stat` gains a `height ±N.NNm` prefix; the lock **still fails** — detection only. The hint then says the
floor height is off by N cm and to re-align in Settings > Physical space (what fixed it on the day), not to
step out. Solving height inside registration is backlogged: §10.2's detector rests on registration never
touching height.

Two rules make that trigger reliable (`WM.relocStep`):

- **Recovery needs consecutive good captures**, not one. A single lucky capture between failures used to
  reset the timer, so a *flickering* lock — the normal shape after a sleep or a boundary trip — never
  accumulated the grace, and the hint either never appeared or blinked out while the space was still
  stale.
- **The grace depends on whether a lock was ever held.** Once it has, the displayed space is known-stale
  and the hint comes quickly; while still acquiring it stays long, so a cold start doesn't nag someone
  who is simply walking in.

### 4.1.2 The void world's canonical frame — established once, then held

A void/outdoor world is tied to no stored space, so there is nothing to register against. `canonicalFrame`
derives a deterministic frame from the live walls instead — gravity for up, the area-weighted wall grid for
the axis, the **largest wall** for the canonical forward, and a centroid for the origin — so the same
physical space canonicalizes to the same arbitrary-but-consistent pose every visit. `#world-root` parks at
`Tmat⁻¹` (§2.1 item 4), which means *the entire scene hangs off this one frame*.

That is why it is **established once per tracking epoch and then held**, rather than re-derived every
capture. The walls do not move within a session, so re-deriving buys nothing and costs everything: each
derivation is a fresh opportunity to pick a different largest wall or a different centroid, and a void
world has no passthrough geometry to contradict the result.

**What the re-derivation actually cost** (measured on `fixtures/golden-space.json`, a real 45-surface
two-room capture, for content 2.2 m from the frame origin):

| Capture holds | Δθ | Content moves |
|---|---|---|
| 3–12 of 30 verticals | **180°** | **4.5–5.1 m** |
| 16, 24 of 30 | 0° | 0.48 m, 0.07 m |
| all 30 | 0° | 0 |

The θ flip dominates and comes from the largest-wall tiebreak: on a partial capture a different wall is
biggest. The centroid shift rides on top. At a full capture both are exactly zero, so **the whole fault is
acting on a partial capture** — and a Meta-button recenter is precisely that, because the reset handler
forces a capture on the very next frame, when the Quest has restored least of the space.

**`WM.voidFrameGate`** decides when a capture may establish. `loadGate` cannot: it derives `expect` from
the world doc's surfaces and a void world has none, so it returns `go` immediately. Two modes:

- **Never established** — no expectation exists, so wait for the vertical-plane count to **stop growing**.
  Rides out an arrival sequence like 4 → 16 → 30 without acting on the first two.
- **Established before** — the space did not change when a button was pressed, so the count at the last
  establish is a real expectation and `frac` (0.6) of it is enough. This is what makes recovery from a
  recenter one or two captures rather than a second plateau wait.

`minWalls` (6) is an absolute floor under both, and `forced` is the same deadlock escape `loadGate` has,
for a space that genuinely shrank — it re-baselines the expectation **downward**, since leaving it high
would deadlock the next reset too. A healthy establish only ever ratchets it **up**, so a run of thin
captures cannot walk the gate open one capture at a time.

While the gate holds, the **previous** frame stays in force and the relocalizing fallback is deliberately
*not* triggered: that fallback reveals passthrough, whose remedy ("step out of the play area") addresses a
wrong *space*, and in a void world it would show you your real space instead of the void for the 1.2 s grace
while we merely wait for planes. With no frame at all there is nothing to hold, so the original
hold-and-mark-lost behaviour stands. `void.establish` records each establish, its wall count, and whether
it was forced.

### 4.1.3 Origin: wall centres or corners

`--void-origin` selects the origin basis. The interesting part is that the comparison has to be made
**with every wall present**, because that is the regime §4.1.2's gate exists to guarantee — and measuring
it in the missing-wall regime instead gets the answer wrong.

Two things differ between two visits to the same space, and they favour opposite bases:

| Perturbation (all walls present) | wall centres | plane corners |
|---|---|---|
| **extents re-scanned ±25 cm**, planes fixed | 0.025 m | **0.0000 m** |
| **planes drift ±9 cm** (§1's non-rigidity), extents fixed | **0.008 m** | 0.021 m |
| both | 0.026 m | **0.023 m** |

(Each basis measured as the code actually computes it: `centres` over all 30 vertical planes, `corners`
over the 81 crossings of the 18 walls. Every vertical's rectangle is perturbed, not just the walls' —
sparing the insets would hand the centres basis a dozen free clean samples.)

The corner origin is **exactly** invariant to how much of each wall was scanned — not approximately, zero —
because a plane crossing does not know either wall's extent. That is §4.2's reasoning holding perfectly.
Against plane drift it is ~2.6× worse, because a corner inherits error from *two* planes while a wall
centre inherits it from one and thirty of them average.

**Which dominates decides the default, and it is the drift.** `detectedPlanes` is the *persisted* Room
Setup, so extents are the same stored numbers on every visit unless the user re-scans; what does change
between sessions is where those planes sit, non-rigidly, by centimetres. So `centres` is the default. If a
re-scan does happen and finds the same walls, `corners` is strictly better — and if it finds a *different*
set of walls, neither basis saves you (0.14–0.25 m for centres, 0.20–0.42 m for corners) because that is
the missing-wall regime again.

Worth keeping in proportion: every number above is **1–3 cm**. The metre-scale fault was re-deriving the
frame at all (§4.1.2), and it is fixed. This is a flag rather than a decision because settling it properly
needs two real sessions in one space, and a perturbation model is only a model.

**`planeCorners` vs `wallCorners`.** Two differences, both about membership, which is the entire design:

- It does **not** require each wall's nearest *end* to reach the crossing. That gate is right for an inset
  anchor (a corner an inset measures from must physically exist) and fatal here, since it makes membership
  a function of scan extent.
- Its only bound is an **absolute radius** (25 m) about the wall-centre mean, never a multiple of a wall's
  own half-width. An earlier cut bounded by `hw + 0.6 m` and looked reasonable while leaking exactly the
  dependence corners are meant to remove — that version drifted 0.041 m where the absolute one drifts
  exactly 0.

The radius exists because content displacement scales with (θ error × distance from the origin), so an
origin dragged outside the building amplifies any later yaw error. **Spurious crossings inside it are kept
deliberately**: the canonical origin is arbitrary, so it must be *reproducible*, not meaningful — a phantom
corner that is always there costs nothing, an inconsistently-present real one costs everything. On the
golden space this yields 81 crossings from 18 walls and an origin 3 cm from the wall-centre one.

Below 3 corners it falls back to centres and says so in the stat, since a mean over one or two points
swings metres.

### 4.2 Multi-user: one space, different Quest data

Two headsets scanning one physical space produce **different plane sets** — missing surfaces, extra
clutter, and walls whose captured rectangles are centred differently because each saw a different amount
of the wall. This is the mechanism that makes a guest work, and it is deliberate design rather than
tolerance-fudging:

- **Asymmetric size gate.** `sizeCompat` admits a plane that is a *partial* (smaller) view of a
  reference and only rejects a notably larger one. A guest who saw half a wall still matches it.
- **Coverage scoring**, as above — the guest's extra clutter is free.
- **Structural features, not centroids.** A wall's **corners** (wall ∩ wall) and its **floor/ceiling
  edges** (wall ∩ floor/ceiling) are *shared* features: both devices derive the same physical point from
  where surfaces actually meet, independent of scan coverage. A wall's **centroid** is a scan artifact.
  So anything that must agree across devices is defined by distances to intersections.
- **Wall identity by plane, not centroid.** `matchWall` keys on normal + perpendicular offset with an
  along-line overlap guard. Floors and ceilings go by centroid and semantic inside a 0.5 m radius, the
  horizontal rule of the same `matchCost`; insets use `matchInset`.
- **Identity is assigned globally, not first-come.** All non-inset planes are scored against all
  references (`matchCost`) and paired best-first (`assignRefs`) — cheapest pair, then cheapest of what
  remains. Taking the nearest free reference *as each plane arrives* makes identity depend on the order
  `detectedPlanes` supplies them, which nothing guarantees: two planes whose nearest reference is the same
  one resolve differently depending only on which came first. That order dependence is how a surface
  sitting centimetres from a perfectly good partner gets pruned for losing a race (§10.1).
  Deliberately **best-first rather than minimum-total**: a solver minimising total cost, or maximising the
  number of matches, will trade one excellent pairing for two mediocre ones, and that trade is exactly the
  §4.3 swap. Best-first never trades, so it also needs no mint-versus-match penalty to be tuned.
- **Register-only guests.** A guest re-seeds its reference wholesale from the authoritative broadcast
  each capture and never establishes, lerp-mutates, mints, or posts geometry. Before this, a guest
  evolving its own copy of the shared reference caused a feedback drift that read as "the world drifts
  more over time".

The thresholds are named and exposed (`--reg-size-tol`, `--reg-min-cov`, `--reg-min-cov-frac`,
`--reg-inlier-m`, `--reg-yaw-peaks`) precisely so this can be tuned with a second headset.

### 4.3 The linchpin risk

With geometry local and placement plane-relative, **correctness hinges on each client mapping its local
surfaces to the right shared ids.** A bad lock or an identity swap now puts content on the *wrong local
wall* and resolves anchors against the *wrong reference planes*. Identity correspondence is the thing to
get right, and the thing to watch whenever two maps genuinely differ.

---

## 5. The plane-relative anchor — the placement primitive

An anchor defines a pose by its **relationships to nearby stable planes** — the floor and the ~3 nearest
walls, referenced by shared **id** — so any client re-solves it against its **own** planes. It is
deliberately **over-determined**: more constraints than degrees of freedom, which averages out any one
plane's noise *and* still solves when a client is missing a reference wall. (The technique is
multilateration; the codebase says "plane-relative anchor".)

### 5.1 Position — weighted linear least-squares

Position has 3 DOF, and a plane is a *linear* constraint (`n·p = c`), so this is a clean 3×3 solve.

- **Authoring** (owner, once): for the floor **under it** (`floorUnder`'s footprint test where the caller
  can run it; `authorAnchor` otherwise falls back to the nearest floor centre in plan view) and each of the
  ~3 nearest walls `k`, store the signed perpendicular offset `d_k = n_k · (p − q_k)` plus the floor height
  `h = p.y − floor.y`.
- **Solving** (any client, at render): using its **own** local plane for each stored id, each wall
  contributes `n_k′ · p = d_k + n_k′·q_k′` and the floor contributes `up′ · p = floor.y′ + h`. Minimise
  `Σ w_k (n_k′·p − e_k)²`; the normal equations are a 3×3 system.
- **Weights:** floor highest (gravity is precise); walls by proximity, since a far wall's small angular
  error becomes a large positional one.
- **Missing walls are simply omitted** — redundancy covers them.
- **Degeneracy:** if the reference walls are near-parallel (a hallway) the along-corridor axis is
  unconstrained. Detected by condition number, and handled by reaching for a farther *perpendicular*
  wall, extending the reference set until the axis is constrained — and logged.

### 5.2 Orientation — per-wall quaternion votes, averaged

Express the rotation relative to the two things every client measures precisely and locally: **gravity
and the walls**.

Gravity is **not a rotation** — it is a known world direction, read from the IMU and confirmed by the
level floor. A **wall's frame** `W_k` (`wallFrame`) is the rotation whose local +Z is that wall's
outward normal and local +Y is up. It is **entity-independent**: any client rebuilds the same `W_k` from
that wall's normal plus gravity, which is the whole trick — it carries the wall's heading, so anything
stored relative to it rides the wall.

- **Author:** store one quaternion vote per reference wall, `rel_k = W_k⁻¹ · q_entity` — the entity's
  orientation *as seen from that wall*.
- **Solve:** rebuild `W_k′` from the client's own detected normal, reconstruct `q_k = W_k′ · rel_k`.
- **Average the votes** (`averageQuat`), first flipping each into the first vote's hemisphere — `q` and
  `−q` are the same rotation, so an unflipped sum can cancel.

**Quaternions throughout, never stored Euler angles.** No gimbal lock, no euler-order ambiguity (recall
A-Frame is YXZ), and **no yaw is ever extracted**, so an object pointing straight up or down is safe.

### 5.3 Placement modes

Every placed entity declares a `mode`, and the mode fixes **both** the position solve and the
orientation form as one consistent choice:

| `mode` | Position | Orientation | Typical |
|---|---|---|---|
| **grounded** *(default)* | XZ multilaterated; **Y snapped to the local floor** at that XZ | wall-yaw only, **pitch ≡ roll ≡ 0** | a model set on the floor or a table |
| **free** | full 3-D, floor height as one constraint | the averaged quaternion kept whole | a prop hanging or tilted in mid-air |
| **on-surface** | rides its host surface if detected locally; else in-plane | host surface's normal + wall-yaw | a photo on a wall or shelf |
| **skybox** | none | wall-yaw only | the environment dome |

`grounded` forces upright **structurally** via `twistAbout(q, up)` — the twist half of a swing-twist
decomposition — rather than trusting a measured near-zero tilt that could drift. A thing resting on the
floor cannot lean, so this is more robust than believing the walls.

Worth not mis-grouping: **rotation about up is a *wall* DOF, not a gravity DOF.** Gravity fixes the two
tilts; the walls fix the heading.

### 5.4 Detected surfaces are headset-first

Walls, floors, ceilings **and** doors, windows, wall-art are all *detected* surfaces: each client renders
them from its **own live capture**, matching its own passthrough exactly, applying only the shared id,
semantics and styling. The server never places them. An inset's hole-cut and snap nudge are computed
locally.

The single exception is §6.

### 5.4a The basis is per-world, and a space-less world has none

Interaction modules convert a dragged pose through `ConjureFrames` (`anchorFor`, `toRef`), which read one
cached basis: `framePlanes` — the last capture's **local** walls (F_track) and **seed** walls (F_ref).
Two rules govern it, and both exist because breaking either produced the same symptom, an object
teleporting on release and snapping back on reload:

- **It is cleared on every world switch.** `_placeContent` is its only writer and runs only when the
  world has real surfaces, so a space-less world can neither refresh nor blank it. Left alone it carried
  the *previous* space's walls into a void world, where a grab commit authored an anchor against walls
  that world does not have, the inbound `meta.anchor` re-solved against them, and `contentPoseIsLocal`
  then claimed the local solve owned the pose — suppressing the server's correct raw transform in the
  same patch. Reload looked like a fix because a fresh page has no basis at all.
- **Both wall sets or neither** (`WorldModel.hasFrameBasis`). `anchorFor` reads only the local walls and
  `toRef` needs both, so a half-present basis let a commit send a raw local position *plus* a
  wall-relative anchor — two descriptions of the pose that disagree, in a message where one is supposed
  to be the conversion of the other.

**A space-less world still has a frame — just not a plane-relative one.** Absent a basis, the commit falls
back to the entity's pose *local to `#world-root`*, not to its scene-space pose. In a void world those
differ: world-root is parked at `Tmat⁻¹` (§2, item 4), so the world-root-local pose already **is** F_ref
and needs no per-entity conversion. The fallback is correct *because of* the canonical parking, not in
the absence of a frame — read it as "no frame here" and the obvious simplification (commit the world
pose) is wrong by exactly the registration transform.

So the two mechanisms are orthogonal, and a void world uses the second: a **plane-relative anchor**
converts per entity against walls, while the **canonical frame** converts everything at once via the
scene graph. That is also why a void world's skybox and content hold a consistent space-relative heading
across visits despite the world composing no geometry.

The server enforces which one applies: `/manipulate` refuses to store `meta.anchor` while the live space
is `<void>`, since a plane-relative anchor names surfaces that do not exist there. The guard keeps a
client-side basis fault local to that client instead of persisting it for every client and every reload.

### 5.5 Avatars

The moving, high-frequency case. Computed at the **source**, re-solved at each **receiver**:

- **Source**, every presence tick (~10 Hz): author the head's anchor in its own F_track — floor height
  plus signed distances to its nearest ~3 walls by shared id — and stream the anchor (ids, distances,
  per-wall `rel_k`) instead of a raw pose. Orientation is effectively **free** (gaze pitches and can
  roll), so full quaternion votes, gimbal-safe when someone looks straight up.
- **Receiver:** re-solve against **its own** walls → the avatar lands on the same real walls the receiver
  sees, with no shared-frame error. Missing a referenced wall just drops a constraint.
- **Fallback:** a desktop receiver or void world (no local walls) uses the streamed F_ref pose.
- **The relay forwards the anchor** with the pose. Until 2026-12-24 it passed on only the pose, so every
  receiver took the fallback; headset-to-headset avatars on walls are therefore new in practice.
- Cost is trivial — one 3×3 solve per avatar per tick.

---

## 6. Recovering a surface the client did not capture

The **only** exception to headset-first. A surface that is neither a **wall** nor a **floor**, exists in
the seed, and is absent from a client's live capture: the client simply missed it.

Once the map has stabilised, for each unmatched seed surface the client solves its anchor against its own
local walls and folds it into the render set, so it draws and can host content. Each recovery logs
`[recover] surface … reconstructed`.

- **In-wall surfaces ride their recorded host wall.** Recovery solves the inset's stored corner-relative
  anchor (§6.1) against the host wall's **local** corners and floor/ceiling edges, so it lands where that
  wall's own structure puts it rather than where this device centred its scan. A seed carrying no such
  distances falls back to the centroid ride — the inset's seed offset-from-its-wall applied to the wall's
  **local rendered** pose, `inset_local = wall_local · (wall_seed⁻¹ · inset_seed)` — which preserves
  along-wall position *and* height but moves with a differently-centred scan. A free multilateration
  under-constrains the along-wall axis for a mid-wall inset with no perpendicular wall nearby, which
  showed up as >10 cm lateral shifts.
- **Snapping still runs** on a recovered inset, so it ends up co-planar with its wall rather than at the
  raw anchor depth.
- **Walls and floors are excluded.** They are the *basis* of the anchor system — planes, not points — and
  a wall's absence perturbs everyone's nearest-wall set. Missing-wall recovery is a separate, harder problem.
- **Live detection wins the moment it is available**, and the id is re-inherited through the ordinary
  matchers (`matchInset` for an inset).

`--drop-surface SEMANTIC|ID[,…]` makes the client pretend it did not capture matching surfaces, so this
is exercisable with one headset.

### 6.1 Inset identity — corner-relative

An inset is identified as **`semantic + host_wall + slot`** (its ordinal along the wall), not "the door
near coordinate X". Its along-wall coordinate comes from distances to the wall's **corner points**, its
height from the wall∩floor and wall∩ceiling lines — over-determined, 2 references averaged, 1 used
directly, 0 falling back to the wall centre and **flagged** (a freestanding wall is a known-degraded
case).

This decouples identity from absolute position, so an inset can move along its wall, or shift with a
relocalization, **without re-minting** — and therefore without losing its director styling.

- Identity resolves against the **persistent local reference constellation**, not the server seed.
  Keying off the seed failed on device: the owner accretes its reference every capture while the seed
  round-trips with a lag and is empty right after establish, so every inset minted a fresh id each
  capture and the space churned into a relocalize deadlock. First capture after establish still mints
  once, then it is stable.
- **Inset→wall association is a recorded fact** (`meta.host_wall`), for captured insets too, not
  re-guessed by proximity. This is the only reliable way to tell apart the two near-coincident,
  anti-parallel faces of a room partition — and a co-facing rule *cannot* break that tie, because an
  inset's live normal may be inward. `hostWallFor` derives it geometrically when unrecorded, using
  `|dot|` and a within-width test.
- **Duplicate guard — for twins already in the data, not new ones.** `dupInsetIds` finds same-semantic,
  same-host insets whose stored centres sit within 0.25 m — closer than two real insets could be — and
  shadows the non-canonical id deterministically, so recovery does not re-materialise the shadow beside
  its canonical twin as a flickering duplicate. The twins it was built for were minted while inset
  identity keyed off the *seed* (the first bullet above), and that path was replaced the same day
  (2026-07-24); with identity resolving against `_ref`, a `matchInset` miss mints once and then matches
  its own entry, so a new twin should not arise. What remains is twins already persisted in live spaces,
  which feature branches share. The guard therefore logs `churn.inset_twin` once per shadow it finds; a
  log that stays silent across a few weeks of sessions is the evidence to retire it on.

---

## 7. Shell geometry — corners, sealing, and what was removed

Applied identically to the local render **and** the posted seed, in this order:

1. **`joinCorners`** — closes wall∩wall side gaps, tagging each corner with its partner wall id
   (`wallCorners` exposes them for anchoring).
2. **`sealWalls`** — snaps each wall's **top** onto the ceiling above and **bottom** onto the floor
   below. The Quest fits walls a few mm to a few cm short, which is invisible in wireframe and shows as
   an open slit the moment fills are solid (measured: `wall_41` top at y=2.669 against `ceiling_13` at
   2.673 — 4 mm). **Vertical only**: it moves centre height and height, never the plane, normal,
   horizontal offset or width, so registration and anchors are unaffected. Guarded by `--wall-seal-tol`
   (0.15 m, `0` disables) so a genuine partial or knee wall is not stretched, and **multi-room safe** —
   it seals to the **highest** *covering* ceiling (and the **lowest** covering floor) by footprint test, so a
   wall shared between two rooms reaches the taller one and merely pokes hidden into the shorter.
3. **`snapInsets`** — snaps insets onto their host wall and records the openings. Runs *after* sealing,
   so openings are cut against the sealed wall with no compensation needed.

**Wall squaring was removed.** `squareWalls` snapped a wall's facing to an orthogonal grid, a vestige
from when the seed *was* the rendered geometry. Under local-first every headset renders its own raw
capture, so the seed is never drawn — and squaring only ever touched the *seed*, making the shared model
systematically inconsistent with the raw geometry every client uses. It rotated a normal by up to ~12°,
and since anchors use perpendicular distance to that normal, a point a couple of metres along the wall
shifted by up to ~0.4 m. Everything relating raw-local to seed inherited that error: anchors,
registration, and recovery. Removed entirely rather than made toggleable.

---

## 8. What reaches the server

The owner pushes **only when the shared model genuinely changes**. Per-centimetre drift never
round-trips.

**Structural triggers:** a surface added; a surface confirmed removed; a semantic reclassification; a
**large move** beyond `struct_move_m` / `struct_rot_deg` (0.5 m / 20°: real furniture moved or a re-scan,
not drift) — which prints and logs, because it is rare and attention-worthy. The two numbers are one
setting, injected into the client's post gate and read by the server's seed gate, so a change the client
posts is a change the server will count; they used to be separate copies. Then an opening-count change; a styling or content edit; a
boundary change; a room segmentation the server has not acknowledged (otherwise a space that is already
fully captured never sends its rooms at all, since every other trigger is a change to the *surfaces*).

**Server side** (`_surface_changes`): a surface is added when new, pruned when absent, and on a structural
change updated **only in the fields that changed**. That last part is load-bearing — writing the whole
record meant an opening-count change rewrote the surface's *position* too, importing whatever tracking frame
that capture was in, and the seed is the baseline registration, recovery, the server's plane queries and the
floating-room detector all measure against. `extent` still carries `position` (a rectangle's size and centre
are one measurement, §9.1), and the inset anchors `along`/`vertical` ride the pose rather than being
refreshed from an untrusted capture. Those geometry ops are applied to the stored seed
and **never broadcast** — clients render locally. Only what clients actually consume goes out:
space-activation env, boundary, and on-surface image re-anchors.

**Client post-gating:** the owner keeps an authoritative known-set seeded from the persisted seed on
entry and POSTs only on a structural change, so **a settled space sends no `/space/capture` traffic at all**.
Removal confidence lives on the client — the one absence counter of §4.0c, three counted captures, with
the count withheld while the device is unsettled or the fit unhealthy — so a surface missing from a post
is genuinely gone and the server prunes it at once; no server-side absence counter. The reference entry
is kept after the prune so a surface that returns re-matches its old id and keeps its number.

Surfaces with content pinned to them (`anchored`) are **never pruned**, so a photo's host id cannot
orphan.

**Two guards stand between a bad capture and the stored space.** Both only ever *refuse* a deletion, so
neither can change a match or lose data by firing:

- **Merge until someone has voted.** Set when the last AR holder leaves (and at boot), cleared on the next
  `/space/select` commit. While set, a capture may add but not remove. `/space/capture` checks *who* is
  asking but never whether they have established *where they are*, and a returning headset is capture
  authority before it has aligned to the stored geometry — so its first captures arrive in an unaligned
  frame, miss everything, mint a parallel set of ids and prune the originals with their materials. That
  window is not rare: a 2026-09-24 session had a capture accepted **2.2 s before `space.enter`**. On
  2026-09-09 it cost all 59 surfaces their styling.
  It stands down after `_MERGE_PATIENCE` captures and logs `seed.merge_forced` — the same deadlock escape
  as the client's load gate (§4.0a), because a capture source that never votes (the CLI, a desktop client)
  would otherwise disable pruning for ever and let the seed rot with no symptom.
- **Refuse a wholesale prune.** A post deleting more than half an *established* space is likelier a bug
  than a room that lost half its surfaces. The size floor (`space_min_surfaces`) matters as much as the
  ratio: a room's structural shell alone is six surfaces, so below that a space is not established and
  losing most of it is ordinary. The floor sits at **8**, two above that shell, because a space holding
  exactly its six walls is still mid-capture and guarding it would refuse the ordinary churn of a room
  still being discovered. It is the same setting the client's load gate reads for "is there a seed to
  compare against" (§4.0a), defined once in `config.py` and injected — "how many surfaces make a space"
  was answered 3, 6, 6, 8 and 8 in five places before. A coarse backstop only — it would **not** have
  caught 2026-09-09, which pruned 25 of 86 (~29%).

Both log `seed.prune_refused`, and only when something was actually refused.

**And when a prune does destroy a user's work, it says so loudly.** A styled surface being pruned writes a `*** LOST STYLING` line naming the id, the colour and where to look next, instead of the routine `[seed] … PRUNED` line every other prune gets. The distinction is `styled` — the material differs from `_default_surface_material`, so it is a director edit, not the default every surface is born with. This is the tripwire the whole event log otherwise lacks: everything else here is silent by design and only found by someone who already suspected something.

There is **no time-based establish-then-freeze**. An earlier design held a ~20 s establishing window and
then froze static surfaces; it is gone, along with `_ESTABLISH_SECS`, `_STATIC_SEMANTICS` and
`_static_frozen`. Clients render locally, so there is nothing shared to stabilise — which was the
rationale given when it was removed (2026-07-21), and it covered only half of what the window did. The
other half, keeping early-capture decisions out of the seed, came back on the client over September and
October as the load, settle and fit gates of §4.0a–c: evidence-based and transient where the window was
timed and permanent, so better in kind, but the same concern. See
[decisions.md §32](../decisions.md).

**Authority** is the space owner; `/space/capture` is owner-only. An idle authority is taken over after
`_AUTH_TTL` so a reconnecting owner is not locked out.

---

## 9. Keeping it off the frame budget

At 90 Hz the frame budget is ~11.1 ms. The capture pass originally did everything synchronously in one
A-Frame `tick` and measured ~22 ms, dropping a frame every ~2 s. While the head is translating, the
compositor's reprojection of that dropped frame reads as a ~1 cm world flick-and-return. Standing still
reprojects cleanly, which is why it only ever showed while walking.

Four fixes, ~22 ms → ~5 ms on-main:

1. **Solve off the render thread.** `register` runs in a module Web Worker (`client/space-worker.js`).
   The throttled tick posts compact planes plus the reference constellation — plain numbers, a few kB —
   and the reply drives the render continuation. The worker imports a standalone three (the math takes
   `THREE` as an argument, so a version-independent copy composes fine with A-Frame's on the main
   thread). A **synchronous fallback** runs inline if the worker cannot start. This is the property that
   matters: as the solve gets heavier, the render does not stutter, it just refreshes less often.
2. **Apply-gate pose/shape split.** `surfaceMoved` split into `surfacePoseMoved` (drift — same physical
   shape) and `surfaceShapeChanged` (extent, openings). Drift re-lays only the cheap transform; the
   expensive holed-wall re-triangulation runs only on a real shape change.
3. **Styling gate.** Material, visibility, edges and labels are global display state that never changes
   per capture, so they run only on first lay or an actual change — not for ~60 surfaces every capture
   (~9 ms → ~1.5 ms).
4. **Time-sliced mesh rebuild.** Re-triangulation is enqueued and drained a few per frame under
   `--geo-slice-ms` (3 ms default). A whole-space rebuild spreads across frames instead of overrunning
   one. Pose is applied immediately so positions are always correct; deferral is purely cosmetic. A
   throttled `[geo] backlog` line fires if the queue outgrows its warn threshold — no silent lag.

Result: 31/33 captures ≤6 ms, no per-capture frame drop.

### 9.1 The apply-gate, and why it has two subtleties

A per-surface deadband skips re-touching anything that has not moved past tolerance — this is what kills
the mesh-rebuild pop, with **no server in the loop**. It covers both halves: real surfaces *and* placed
content. Content re-solves against the raw plane basis every capture, so without its own deadband the
solved pose wanders a few millimetres and content shimmers while the gated walls sit still (measured:
~5–6 mm envelope against walls frozen to 4 dp). Content uses the **same** tolerance as the walls, so the
two agree — both re-place past tolerance, or neither moves.

**`advanceSig` — hold the shape baseline on a pose-only re-lay.** Advancing the *whole* signature on a
pose-only re-lay silently absorbed sub-tolerance extent drift into the baseline, so
`surfaceShapeChanged` measured against a shape the mesh had never drawn, the rebuild never fired, and the
rendered mesh ran away from the true shape over a session. Now a pose-only re-lay advances position and
rotation but **holds extent and holes** at the last-rendered value. Drift past tolerance still trips a
real rebuild, so it self-heals.

**Grouped surface re-lay** (`--group-surface-relay`, default on). The per-surface gate holds each surface
on its own epoch, so under drift a wall re-lays at one capture while its adjoining floor and ceiling — or
a door versus its wall's cutout — re-lay at another. Anything that must stay aligned *across* surfaces
then opens a seam over a session. Each capture is internally consistent, so the divergence is purely
render epoch, which is why a reset heals it. So when **any** real surface moves, all of them re-lay
together at one epoch, flagging both pose and geometry — a wall's centre and its `joinCorners` **width**
are a matched pair and must never materialise from different captures.

A **2 mm fill weld** (`--surface-weld`) inflates each surface *fill* so abutting fills overlap and
passthrough cannot flicker through float-rounding cracks. The wireframe outline stays true size.

### 9.2 Pose smoothing — the other half of the pop

Keeping the capture from dropping a frame does not change the fact that a surface crossing tolerance is
*snapped* to its new pose in one frame — a discrete step every ~2 s.

Three clocks, deliberately decoupled:

| Clock | Rate | Work |
|---|---|---|
| **solve** | ~0.5 Hz | `register` → id correspondence — off-thread |
| **shape** | event-driven | re-triangulation on a real shape change — sliced |
| **pose-follow** | 90 Hz | ease each surface toward its latest target |

The mechanism splits **adopt a target** (capture rate, gated by the deadband) from **move to it** (frame
rate). Per unsettled entity, each frame:

```
a = 1 - exp(-dt / tau)
position.lerp(target.pos, a);  quaternion.slerp(target.quat, a)
if (posGap < POS_EPS && angGap < ANG_EPS) { snap exactly; drop from slewSet }
```

- `1 - exp(-dt/tau)` rather than a fixed per-frame alpha, so *wall-clock* settle time depends only on
  `tau` — independent of frame rate and robust to jitter. This is the EMA/slew equivalence with the rate
  derived from a time constant.
- `POS_EPS` ≈ 1 mm, `ANG_EPS` ≈ 0.1°: the exponential never arrives exactly, so the epsilon snap
  guarantees termination and steady-state cost returns to **zero**.
- **The deadband is the free noise floor.** Sub-tolerance jitter never becomes a target, so an idle space
  does no slew work at all.
- **Content eases in lock-step** — a surface and the content glued to it adopt targets on the same
  capture epoch and share one `tau`, so wall-art does not visibly separate from its wall mid-transition.
  Content anchoring must keep solving against the *target* poses, not a mid-slew transform.
- `slerp` for rotation, never lerped Euler angles.

**Knob:** `--pose-tau`, **default 0 = off** (snap, as before), so it A/Bs on-headset like
`--geo-slice-ms`.

**Where not to smooth.** Smoothing a single space frame (`#world-root` / `Tmat`) is wrong for a captured
space and is recorded here so it is not re-proposed: world-root is identity by design, each surface
carries its own F_track pose, and `Tmat` drives no render transform — smoothing it would smooth nothing
visible. Smoothing must be **per-surface**. The void/outdoor regime is the exception, since it genuinely
does park world-root at `Tmat⁻¹`.

**The upper bound on `tau`** is not compute, it is AR lag: in passthrough the real wall is visible, so
too large a `tau` makes the virtual surface visibly trail the real one during a correction (~0.15 s
ballpark). Steady state has no lag, so the ceiling only bites during the transition.

**It cannot fix a noisy target.** If the target itself jitters, slew turns a sharp pop into a gentle
swim.

---

## 10. The geometry event log

Two field faults recur on a timescale of **days**: a surface drops out and comes back without its styling,
and one room's floor renders 10–15 cm high. Every diagnostic in §9 is per-capture and opt-in behind
`--debug-registration`, which is correct for a sit-down session and useless here — the flag is off every
time either fault occurs.

So there is a second lane, **always on and change-gated**: `temp/geometry-<date>.jsonl`. A settled space
emits **nothing**. That property is what makes it affordable to leave running for weeks, and it is enforced
by construction, not by discipline — every event fires on a transition.

Separate from `conjure.log` deliberately: that file is a single unrotated blob, while the unit of analysis
here is "compare Tuesday to Friday". This one rotates daily and prunes past `--geometry-log-days` (21).

**Batched, never a fetch per event.** `debugLog` does one POST per line, which is exactly why the jitter
probes had to be decoupled from the registration diagnostics (§9) — the measurement was contaminating the
measurement. Events accumulate in memory and flush on a ~5 s timer, so the per-event cost is an array push.

**Cost, measured** (`scripts/geo_bench.mjs`, replayable): **13.8 µs per capture** on a real 58-surface space
with the fault reproduced — 0.28% of a ~5 ms capture — and exactly 0 on frames that are not captures. That
is the whole steady-state addition: `heightCensus` and `levelDeviation` over every surface.
`explainNoMatch` runs only on a miss. It is a **floor with a known direction of error** — a Quest's CPU is
several times slower and the browser-side fetch is not measured — so scale it: even at 10× it is ~0.14 ms.
The device A/B (`--debug-jitter` with and without, holding 31/33 captures ≤6 ms) is still the real test, but
it now confirms a measurement rather than an argument.

| Event | Fires when |
|---|---|
| `space.enter` | first capture in a world — role, `_ref`/seed sizes, count per semantic, and `build`: the newest client-script mtime the browser actually loaded, so a log can be checked against the files on disk |
| `churn.miss` / `.regain` | a reference id was not captured (n=1..3, `gone: true` on the third); `ever` says whether it was captured at all this session, separating a surface lost mid-session from a seed entry never seen since entry; or it returns before the debounce |
| `churn.mint` / `.hide` / `.prune` | a fresh id is minted (`id`, and `held: true` if it will be withheld from the seed); the element is removed — `why: absent` on the capture the one counter crosses 3, or `why: untracked` at once for an id with no reference entry; the id leaves the POST set, on that same capture |
| `churn.inset_twin` | a seed carries two ids for one physical inset and `dupInsetIds` shadowed one — once per shadow per session; silence over weeks is the evidence to retire the guard (§6.1) |
| `churn.restyle_lost` | an id that used to render with a material now renders bare |
| `churn.pair_held` | a door face's absence was excused because the other face of the same doorway was visible this capture (`sameDoorway`) — logged once per episode |
| `churn.assign_contested` | a plane did not get its own cheapest reference because another plane wanted it more (`assignRefs`) — the audit trail for a wrong match, which emits nothing else |
| `seed.prune_refused` / `.merge_forced` | the server declined a destructive post (unvoted capturer, or >50% of an established space); or stood the unvoted guard down after `_MERGE_PATIENCE` |
| `level.census` / `.anomaly` | a floor/ceiling height moved >2 cm; a height moved relative to the rest of the space |
| `track.reset` / `.lock` | reference-space recenter (boundary trip); lock lost or regained |
| `space.loading` / `.loaded` | the load gate holds for a half-present space, then releases — planes seen against expected, and captures held (§4.0a) |
| `space.selecting` / `.selected` | the selection gate holds while it cannot say which space this is, then resolves — or gives up, which it records once as `forced: true`, and again with `afterForced` when the vote finally lands (§4.0b) |
| `room.error` | a rooms step threw — segmentation or the residual fit; once per distinct failure |
| `room.empty` | segmentation returned no rooms at all, with the per-semantic tally and how many surfaces lacked a pose — the shape of a silent segmentation failure |
| `room.residual` | a room's fit against the global transform first appears, moves >1 cm, or flips its verdict; carries `dyaw`/`yaw_sd` in degrees beside the translation (§4.4) |
| `space.hold` | the identity verdict, on every change: `why` (`moving`, `forced`, `coverage`, `residual` or none) with `mint` and `prune` answered separately, `seeded`, and the live reference count against how many `register` matched (§4.0c) |
| `churn.provisional_dropped` | how many ids minted on a bad frame were discarded when the model settled (§4.0c) |
| `space.settle` | the device's own model movement per capture while it is moving, and both transitions either side (§4.0c) |
| `room.refine` | rooms were actually moved for identity — the spread that justified it and the common offset that was left to the global fit (§4.4) |
| `void.establish` | a void world's canonical frame was established — wall count, held captures, `forced` (§4.1.2) |
| `seed.add` / `.update` / `.prune` | the server's own view — a prune is where a surface's material is destroyed |
| `mark` | the controller-button ground-truth probe (§10.3) |

### 10.1 Why a surface vanished — device or matcher

The load-bearing field is `why`. A surface can disappear for three reasons that look **identical in the
headset**, and they have nothing in common:

- **device** — the Quest never emitted a plane that could be this surface. Nothing to tune.
- **matcher** — a plane was right there and an identity gate rejected it. `explainNoMatch` names the gate
  and its **margin against its tolerance** (`perp=0.19/0.15`), which is the number that says what to set
  `--wall-perp-tol` to.
- **style orphan** — identity held (`_ref` outlives the seed by design, §6.1) but the seed entity was
  already pruned, so the colour is gone with the matcher working perfectly. `churn.restyle_lost`.

Ranking candidates is **plane-relative, not by centroid**, for the same reason `matchWall` is: a wall's
centroid slides metres along the wall between captures, so centroid-ranking would report a wall seen from
the other end as "never detected" — the most misleading thing this could say. Candidates wildly off in
facing or plane are discarded as *other walls*, not failed matches.

**The explanation must come from the matcher that ran.** Identity dispatches two ways — insets
(`INSET_SEMS`: door, window, wall art) through `matchInset`, everything else through `matchCost` (a plane
rule for verticals, a centroid radius for horizontals) — so the diagnosis dispatches the same ways, or it
describes a comparison that never happened. `explainNoMatch` covers the second with both of its rules;
**`explainInsetNoMatch` and `explainInsetMint` cover the first**, in `matchInset`'s own terms (host wall,
reconstructed along-slot, 0.4 m tolerance) rather than a wall's facing and perpendicular offset.

This is not hypothetical tidiness. Every inset churn line logged before 2026-09-24 was explained with
`matchWall`'s gates, and insets are **69%** of all recorded churn — so the majority of the evidence read as
a confident verdict that could not be acted on, and one whole class of fault could not be seen at all
(`investigations/surface-churn.md`).

The inset gates, each naming a different repair:

| Gate | Meaning |
|---|---|
| `nokey` | the ref has no host wall or no anchor — `matchInset` can never key it |
| `nohost` | **its host wall is not in this capture.** The cascade test: an inset orphaned because its *wall* churned reads `nohost`, and nothing else does |
| `norecon` | the host wall is here, but the slot could not be reconstructed (corners missing) |
| `along` | a candidate exists but its slot is past the 0.4 m tolerance, with the margin |
| `outbid` | a candidate was *within* tolerance and went to a nearer slot — nothing took this ref, this ref lost the candidate |
| `taken` | (mint side) the slot this inset wanted was already held by another |

The inset and wall vocabularies are deliberately **disjoint** — hence `outbid`/`taken` rather than reusing
`claimed`. A shared gate name would make a log line ambiguous about which matcher produced it, which is the
very fault this split exists to fix; kept disjoint, an inset reporting a wall gate is instead positive proof
of a **stale cached client**, and `scripts/inset_churn.py` says so and refuses to interpret the run.

Inset events also carry `rw` and `cw`, the **ref's and candidate's widths**. A doorway is captured as two
planes, one per room, and one of them may segment the *frame* rather than the door — about twice as wide
(1.36 m against 0.71 m, observed). A width that flips between captures drags the along-slot with it, so
without these two fields "the two faces are competing for one plane" and "one face's extent is unstable"
produce the same log.

### 10.2 One room's floor, without anyone noticing

`heightCensus` (pure, in `space-snap.js`, called **before** `sealWalls` — sealing rewrites the very gap being
measured) reports every floor and ceiling height, every inset's height, extent and host, and every wall's gap to
the floor **below it**, using the
same `covers` footprint test `sealWalls` uses to decide which room a wall is in. Floor + ceiling + wall gaps
all moving together is a regional map shift (§1); the floor moving alone is a plane re-fit.

The anomaly test fires **without the user noticing anything**. Registration solves yaw about gravity plus an
x/z translation and never touches y (§4), so height *differences* are identical in F_track and F_ref — which
makes the stored seed a valid baseline for a live capture with no extra persistence. `WM.levelDeviation`
takes each surface's live-minus-seed height and subtracts the **median**, absorbing any whole-space offset;
what remains is "this floor moved relative to the rest of the space", which is the reported symptom and
cannot be explained away as drift. Median rather than mean, so one badly wrong floor cannot drag the
baseline toward itself and hide. Below 3 comparable surfaces it returns nothing — with two, a whole-space
shift and one bad plane are the same number.

### 10.3 The marker — the only ground truth there is

For the raised floor the system has **no ground truth**: nothing internal can tell it the rendered floor is
four inches above the physical one, so no automatic probe can trigger on it.

The `mark` binding (default **B**) writes the full census, registration state, residual summary and the
recent churn ring — stamped with the **controller's own height**. Rest the controller on the real floor and
press: `err` is the actual error in metres. The grip pose sits a few cm above whatever it rests on, a fixed
bias that is immaterial against a 10–15 cm signal and constant across sessions, so the session-to-session
delta is exact regardless. Measured in the field (2026-08-31): **bias ~3–4 cm, repeatability ~1 cm, 1 mm
hysteresis** returning to a spot after walking two rooms away.

The sharpest reading it gives is the **sign of `err` either side of a room boundary**, on a floor known to be
continuous: the room whose `err` is positive is the one whose planes are displaced. No internal probe can
say that, because internally the space is self-consistent either way. Two presses, one per room, settle it. Input arrives through `ConjurePointers`, already read and cached per `XRFrame`
by `controller-beams`, so the per-frame cost is a rising-edge check.

### 10.4 The surface overlay — looking at the seed for the first time

`--debug-surface-overlay` draws three wireframe layers **together in the viewer's own frame (F_track)**.
Everything in §10 so far reports numbers; this is the one probe that lets the geometry be *seen*, and it
exists because §5.4 means the seed is **never rendered** — its offset from live geometry has only ever
been observable as a residual inside the solver.

| Layer | Source | Container | Colour |
|---|---|---|---|
| device polygon | `plane.polygon` at the raw pose | identity | green |
| device rect | the AABB derived from that polygon | identity | amber |
| seed rect | the stored F_ref pose | **`Tmat⁻¹`** | magenta |
| joined + sealed | `surface-edges` — *already drawn* | under `#world-root` | cyan |

Read pairwise, each adjacent pair isolates one stage: **green↔amber** is the bounding-box reduction,
**amber↔cyan** is the euler conversion plus `joinCorners`/`sealWalls`, **magenta↔amber** is registration
error plus the map's non-rigidity. The fourth layer needed no code — the existing outline *is* the
joined+sealed geometry, though it is post-deadband and post-slew (what is on screen, not what this capture
computed) and draws no hole cuts.

Three structural decisions, each of which was the alternative being wrong:

- **The layers hang off the scene, not `#world-root`.** Scene space *is* F_track (`#rig` at the origin,
  world-root at identity), so the device layers need no transform. Under world-root they would vanish when
  a lock fails (§4.1.1) and double-transform in a void world — the two states most worth inspecting.
- **The seed converts once, on its container's matrix.** Vertices are baked from the stored numbers
  untouched; the entire F_ref→F_track conversion is `Tmat⁻¹` on the group. One transform in play, one
  matrix — rather than the same conversion smeared across ~60 vertex computations.
- **Both device layers are built in the plane's own frame**, not through `eulerYXZ`. Routing the rect
  through the render's conversion would have folded the euler step in with the AABB reduction and made a
  conversion bug invisible here, which matters given §2.2. The cost is that the *polygon* layer is then the
  only evidence about the device itself; the round-trip both rely on is unit-tested.

**What it cannot tell you.** Per §1 the map is non-rigid by up to ~9 cm and no rigid transform reconciles
the frames, so the magenta↔amber gap is registration error **plus** genuine non-rigidity, not separable by
eye. It localises disagreement; it does not attribute it. The HUD therefore carries `_regStat` and the
residual μ/max as part of the feature — a gap read without them is uninterpretable, and a held (unlocked)
frame draws flagged `STALE-T` because after a boundary flip the seed sits ~167° off.

Hooked at **Pass A** (device layers, *before* the trust and load gates, so a held space still shows what the
device is reporting — at the cost of the planes being anonymous, since identity is assigned in Pass B) and
in **`finish`** (the seed matrix). Cost is two buffer rewrites and one matrix write per capture, one
preallocated `LineSegments` per layer rather than an object per surface, and nothing when the flag is off.
`surfaces` (**A**) cycles all → seed → device → polygon → off; solo layers are not a nicety, because a good
lock puts all four within millimetres and they read as one line.

**The `[aabb]` probe, separately.** Under `--debug-registration`, one line per capture measures the
rectangle reduction directly — `SpaceSnap.polyFit` per plane, reported as `off` (distance from the AABB's own
centre to the plane's pose origin) and `fill` (polygon area over box area). These are the two ways the
reduction can be lossy and they are independent: `off` displaces every rendered surface by that vector,
identically in the render, the seed, registration and every anchor — invisible *because* it is consistent —
while `fill` below 1 means a non-rectangular wall is drawn and posted as its bounding box. Neither was
checked anywhere before. The probe needs no overlay and settles the displacement question in one capture.

## 11. Knobs

| Knob | Default | Purpose |
|---|---|---|
| `--capture-interval` | 2 s | capture throttle |
| `--apply-tol-pos` / `--apply-tol-rot` / `--apply-tol-ext` | 0.02 m / 1° / 0.02 m | the apply-gate deadbands (shared by surfaces and content) |
| `--group-surface-relay` | on | re-lay all surfaces at one epoch; off reproduces the seams for A/B |
| `--geo-slice-ms` | 3 | re-triangulation budget per frame; ≤0 disables slicing |
| `--pose-tau` | 0 (off) | slew time constant |
| `--wall-seal-tol` | 0.15 m | max gap `sealWalls` will close; 0 disables |
| `--surface-weld` | 0.002 m | fill overlap against hairline cracks |
| `--inset-standoff` | 0.02 m | how far an inset sits in front of its wall plane |
| `--reg-size-tol` / `--reg-min-cov` / `--reg-min-cov-frac` / `--reg-inlier-m` / `--reg-yaw-peaks` | 0.5 / 4 / 0.3 / 0.4 / 5 | registration acceptance |
| `--wall-perp-tol` / `--wall-yaw-tol` / `--wall-overlap-slop` | 0.15 m / 30° / 0.3 m | `matchWall` identity tolerances |
| `fit_min_cov` / `fit_max_resid` | 0.6 / 0.08 m | the fit half of §4.0c: coverage and mean residual `register` must reach before a mint or a prune |
| `space_min_surfaces` / `space_min_walls` | 8 / 6 | how many surfaces make a space — one setting for the load gate's seed floor and the server's prune guard (surfaces), and for the void frame gate and the no-match vote (walls); injected into the client |
| `struct_move_m` / `struct_rot_deg` | 0.5 m / 20° | what counts as a structural move rather than drift — one setting for the client's post gate and the server's seed gate (§8) |
| `settle_gap_ms` / `settle_rms` / `settle_run` | capture interval / 0.004 m / 3 | how still the DEVICE's own model must be, and for how many captures, before a mint or a prune is allowed (§4.0c) |
| `--room-refine` / `--room-refine-min-spread` | **off** / 0.02 m | match identity with a per-room delta (§4.4); the floor is room-to-room disagreement, not displacement |
| `--drop-surface` | — | pretend a surface was not captured (exercise recovery solo) |
| `--foveation` | 0 | GPU headroom; raising it cut the dropped-frame rate monotonically |
| `--void-origin` | `centres` | a void world's canonical-frame origin basis (§4.1.3): wall centres or plane corners |
| `--debug-surface-overlay` | off | the three-layer surface wireframe overlay (§10.4); `surfaces` (**A**) cycles layers |
| `--debug-registration` | off | registration/residual logging — also emits the `[aabb]` rectangle-fit probe (§10.4) |
| `--debug-jitter` | off | frame-pacing probes (kept decoupled so heavy logging cannot contaminate timings) |
| `--no-geometry-log` | — | disable the always-on, change-gated geometry event log (§10) |
| `--geometry-log-days` | 21 | retention for the rotated `temp/geometry-<date>.jsonl`; 0 keeps all |

---

## 12. Where the solver lives

The solve runs on **both** the client (JS, against live geometry) and the server (Python, against the
seed). Rather than embedding Node in the Python server, the solver is **ported** and both
implementations are pinned by **shared golden vectors**: `tests/test_plane_anchor.py` checks
`conjure/plane_anchor.py` against `tests/js/fixtures/plane-anchor-golden.json` — the same file the JS
suite uses — to 1e-6 m / 1e-5 rad. The parity contract is far cheaper than a JS runtime, and keeps the
server pure-Python and the client pure-JS.

The shell geometry (corners, sealing, snapping, inset reconstruction) is **JS-only**; the server never
reconstructs an inset. If a server-side inset query ever appears, it ports to `conjure/space_snap.py`
with a golden test like `plane_anchor`'s.

---

## 13. Surface reference

**`client/space-snap.js`** — pure geometry, `THREE` passed in, unit-tested:

`register`, `selectSpace`, `canonicalFrame`, `surfaceToRef`, `matchWall`, `matchInset`,
`matchCost`, `assignRefs`, `sameDoorway`, `dupInsetIds`, `wallCorners`, `authorInsetAnchor`,
`reconstructInset`, `insetAlong`, `hostWallFor`, `joinCorners`, `sealWalls`, `snapInsets`, `eulerYXZ`,
`yawOf`, `heightCensus`, `explainNoMatch`, `explainInsetNoMatch`, `explainInsetMint`, `floorUnder`,
`segmentRooms`, `roomLinks`, `roomResiduals`, `refineRefs`, `polyFit`, `planeCorners`.

**`client/surface-overlay.js`** — the three-layer debug overlay (§10.4): `setDevice`, `setSeed`,
`clearSeed`, `poll`, `hud`. DOM/A-Frame-side, so not in the typechecked set; the geometry claims it rests
on are pinned in `surface-overlay.test.js` against a stubbed `window`/`document` (the `Tmat⁻¹` round-trip).

**`client/plane-anchor.js`** — `authorAnchor`, `solveAnchor`; internals `wallFrame`, `averageQuat`,
`twistAbout`, `solveSym3`, `cond2`.

**`client/world-model.js`** — `surfaceSig`, `surfaceMoved`, `surfacePoseMoved`, `surfaceShapeChanged`,
`advanceSig`, `slewAlpha`, `slewSettled`, `holesAttr`, `spawnRight`, `avatarAim`,
`hasFrameBasis`, `loadGate`, `selectGate`, `settleGate`, `settleRms`, `discardProvisional`, `mayMutateIdentity`, `relocStep`, `relocHint`, `voidFrameGate`,
`voidGateAdvance`, `voidGateInit`, `roomResidualGate`, `levelDeviation`; internals `eulerYXZQuat`.

**`client/space-worker.js`** — the off-thread `register` host.

**`conjure/plane_anchor.py`** — the Python port, golden-pinned.

| Concern | Where |
|---|---|
| structural-change gate | `conjure/server.py` `_surface_changes` + `_surface_update_set` (write only what changed) |
| ingest (seed-only, no broadcast) | `conjure/server.py:3614` `ingest_capture` |
| seed planes for server solves | `conjure/server.py` `_seed_planes` |
| server-side anchor authoring | `conjure/server.py` `_content_anchor` |
| pose-relative queries | `conjure/server.py:4851` `/view_relative` |
| local render + world-root identity | `client/conjure-client.js:1793` `_renderLocal` + `:1763` `_updateWorldFrame` |
| void frame establish + hold | `client/conjure-client.js` the `isVoidWorld` branch; `_onReset` invalidates it |
| content placement | `client/conjure-client.js` `_placeContent` |
| recovery | `client/conjure-client.js` `_recoverMissing` |
| geometry event log — client | `client/conjure-client.js` `geoLog` / `_trackAbsence` / `_logLevel` / `_markProbe` |
| geometry event log — sink | `conjure/server.py` `_glog`, `_geo_prune`, `/geometry_log` |

**Tests:** `tests/js/space-snap.test.js` (synthetic rooms plus `fixtures/golden-space.json`, a real
45-surface two-room Quest capture), `tests/js/plane-anchor.test.js`, `tests/js/world-model.test.js`,
`tests/js/surface-overlay.test.js`, `tests/test_plane_anchor.py`, `tests/test_geometry_log.py`.

---

## 14. Related specs

- [`specs/spaces.md`](./spaces.md) — the space record, selection, admission, authority.
- [`specs/worlds-surfaces.md`](./worlds-surfaces.md) — styling, visibility, immersion, openings.
- [`specs/occlusion.md`](./occlusion.md) — real-world depth occlusion.
- [`docs/investigations/`](../investigations/) — the debugging campaigns behind §9 and §10, and what was
  ruled out. [`raised-floor.md`](../investigations/raised-floor.md) is the one §10 was built for, and the
  worked example of reading its output.
