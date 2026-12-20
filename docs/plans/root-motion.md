# Plan — root motion: figures that travel

**Status:** design only, nothing built. · **Opened:** 2026-12-20 · **Blocked on:** the open decisions in §8.

**This file is temporary.** Finished steps go to [`specs/figures.md`](../specs/figures.md) (clip playback is
§8b–8c there). Deferred ones go to [`backlogs/figures.md`](../backlogs/figures.md).

---

## 0. Why

A clip that travels, such as a walk, a jog or a dance that ends a step to the left, has nowhere to put
the travel today. `figure-clip` drops every track on the node the mixer is rooted at ("motion is the
clip's business and location is the entity's", figures spec §8b) and re-bases a moving pelvis track onto
the model's rest. So the travel plays *inside* the model:

- **A looping walk snaps back.** She walks forward for one cycle, then jumps back to where she was
  placed.
- **The world disagrees with her body.** The entity's position, which the agent's live context, `move`
  and placement all read, stays at the placement point while her body is a metre away.
- **Nothing walks on purpose.** There is no "walk to the window". The figures backlog already lists
  genuine locomotion on the headset as untested.

Splat avatars make this pressing. splat-lab ships 17 SMPL-X motion-capture clips (AMASS: walk, jog,
catwalk, salsa, moonwalk…), and most of them travel.

## 1. The constraints any design must meet

Root motion is less an animation feature than a question of **who owns an entity's position**. Four
things already in Conjure decide the answer:

1. **Clips are tier A** ([`specs/dynamics.md`](../specs/dynamics.md) §2). `figure-clip` stores
   `startedAt` on the shared clock (`ConjureClock`), and every client computes its own offset into the
   clip. Nothing syncs per frame, and a late joiner lands on the right frame. Root motion must keep this:
   state = f(clock, config).
2. **The entity's pose is solved, not stored.** In a captured space it comes from a plane-relative
   anchor, re-solved every capture and slewed toward (`conjure-client.js:545`). Anything that writes the
   entity's `object3D.position` per frame is overwritten, or worse, fights the slew.
3. **Moves commit resting state** (dynamics spec §8, "Committing"). `grab` sends only where a thing ended
   up. The world server authorizes it, re-authors the anchor, persists and broadcasts.
4. **`figure` already writes the model's position.** `_settle` lifts the model root (`getObject3D("mesh")`)
   so the lowest mapped joint rests where it did at rest, and undoes its last lift before measuring
   ("does not accumulate", `tests/js/figure.test.js`). Any travel offset on the same node must follow the
   same undo-then-apply rule, or the two corrupt each other.

## 2. Three behaviours, not one

"Root motion" names three different things. Each needs different machinery.

| | Behaviour | Example | Who moves the entity | Sync |
|---|---|---|---|---|
| **A** | **In place.** The clip's horizontal travel and its gradual turning are removed | a looping walk or dance on the spot | nobody | none (a clip transform) |
| **B** | **One-shot displacement.** A non-looping clip plays with its travel, and she stays where it ends | a dance turn ending a step left; a jump forward | the server, once, at the clip's end | the commit |
| **C** | **Locomotion.** An in-place gait plus a path, at the gait's natural speed | "walk to the window" | the server, once, at the path's end | the commit; the path is config |

### Rejected: accumulating the clip's own root motion

Games often add each loop's displacement to the character. Rejected as the main mechanism:

- **Uncontrolled.** A mocap jog goes straight for ever. In passthrough she walks through your real wall
  within a loop or two.
- **Loop seams.** AMASS walks are one pass across a lab, not cycles. Each loop pops in pose and drifts in
  heading, and accumulation compounds the drift.
- **No one knows where she is.** Position becomes a function only the clip knows.

The clip's root motion is still used as a **measurement**: it tells which clips travel (§3), and gives a
walk's natural speed (§6).

## 3. Step 1 — measure

Before building, measure what we have. A read-only script (`scripts/clip_travel.py`) over:

- every `kind=animation` row in the library, retargeted onto the SMPL-X skeleton through `retarget_clip`
  as `/figure/clip` does, and
- splat-lab's 17 motion-capture clips (`public/models/<avatar>/*.anim.{json,bin}`, block 2: local
  quaternions + `trans`).

For each clip it reports, from the pelvis:

- **net horizontal travel** over one play (metres), and **path length** (metres, summed per frame),
- **net yaw change** (degrees) and peak yaw excursion,
- **cyclicity**: how far the last frame's pose is from the first (joint-angle distance), with the
  horizontal travel removed,
- **natural speed** = net travel ÷ duration, and a **"walk cycle" flag** for clips that travel steadily
  forward at near-constant speed with low yaw drift.

Output: a table in the plan's appendix, and the threshold for "travels" (proposal: net travel > 0.15 m or
net yaw > 20°). This decides how much behaviour A matters today and which clips can serve as C's gaits.

## 4. Step 2 — behaviour A: in place

A new clip-transform rule in `figure-clip.js` `retarget()`, next to the existing four (spec §8b table):

- **The pelvis's horizontal position track** (x and z in the model's frame) is replaced by its value at
  frame 0, which the existing re-base then pins to rest. Vertical stays: the bob of a walk is motion, not
  travel.
- **The pelvis's yaw drift**: the rotation track is decomposed into yaw about the model's up axis and the
  rest. The yaw is replaced by a straight line from its frame-0 value to its frame-0 value, so heading
  stays constant. Sway within a cycle survives; turning across the cycle doesn't.
  *Open: whether to keep the within-cycle yaw oscillation (a hip swing) and remove only the linear trend.
  Proposal: remove only the trend, so a catwalk keeps its hips.*
- **Which pelvis.** The humanoid map's `hips` bone, which every figure that plays clips has (`validate()`
  requires it: `REQUIRED_BONES`, `conjure/figures.py`).
- **Schema:** `figure-clip` gains `travel: "in_place" | "free"`. The default for looping clips is
  `in_place`, the one-line fix for the snap-back (§8, decision 1). `free` is today's behaviour, kept for
  comparison.
- **Python twin.** `retarget_clip` gains the same option, so splat-lab's `conjure_clips.py` and the
  verification renders agree with the headset.

Tests: `tests/js/figure-clip.test.js` (a synthetic walk's pelvis ends where it began; vertical bob and
within-cycle sway survive), and a Python counterpart against the same synthetic clip.

## 5. Step 3 — behaviour B: one-shot displacement

For `loop: false` clips with `travel: "free"`.

**Where the offset lives.** Never on the entity (constraint 2). The clip's travel already plays inside the
model through the pelvis, so during playback nothing new is needed: the body travels within the entity,
the bounds box rides along (for a splat avatar it is bound to the pelvis), and ray hits follow her.

**The commit at the end.** When the clip finishes, the entity's resting pose must move by the clip's
final displacement, and the pelvis must return to rest, **in the same frame on every client**:

- **The server computes the displacement itself.** Last frame minus first frame of the pelvis track,
  horizontal only, rotated into the world by the entity's rotation and scaled by its scale, plus the net
  yaw. It needs the clip and the figure's map, which it has (`/figure/clip` retargets server-side
  already). No client reports it, so two clients can't disagree.
- **When.** The server knows `startedAt` and the clip's duration. It schedules the commit for
  `startedAt + duration / speed`. The commit is an ordinary `/manipulate`-style update: new
  position/rotation, a re-authored anchor, the clip set to its last frame with `travel` switched to
  `in_place`.
- **No jump at the handover.** Before the commit lands, the client holds the clip's last frame
  (`clampWhenFinished`), with the pelvis displaced inside the model. The commit moves the entity by
  exactly that displacement and zeroes it inside the model. If the two arrive in different frames, she
  jumps by the displacement and back. So the client applies the pair atomically: on the patch that
  carries both the new pose and `travel: in_place`, it sets both before the next render. Slewing must not
  apply to this one update (its jump is compensated inside the model, not real); it takes the
  `slewSet.delete(el)` path the code already has for immediate sets.
- **Grab or a new clip before the end** cancels the scheduled commit. The server commits wherever she is
  at that moment instead, computed the same way at the interrupted time.

Tests: the displacement function (Python), a golden fixture shared with the JS clip player (§7), and a
server test that a one-shot clip moves the entity by the expected amount after its duration and none
before.

## 6. Step 4 — behaviour C: locomotion

**Config, on the entity** (a new `figure-walk` component, tier A):

```
figure-walk: {
  path:      [[x, z], …]   waypoints in the space frame, the entity's current position first
  speed:     m/s           the gait's natural speed (from §3), or as requested (decision 2)
  gait:      clip id       played with travel: in_place, its rate scaled by speed / natural speed
  turnRate:  deg/s         how fast she turns at a waypoint (default 180)
  startedAt: shared-clock ms
  then:      clip id | ""  what to play on arrival (an idle), "" = stop the clip
}
```

**Where she is at time t** is `pathPose(config, ConjureClock.now())`: distance travelled = speed ·
(t − startedAt), less the time spent turning at waypoints, walked along the polyline. Facing is the
current segment's heading, turning at `turnRate` at each waypoint (standing turn, feet slide a little:
accepted). Deterministic, so every client agrees with no runtime sync, and a late joiner lands mid-path.

**Where the offset is applied:** on the model node, like B, as a translation plus yaw *relative to the
entity's resting pose*. It is applied after `_settle` by the same undo-then-apply rule (constraint 4), in
a defined order: `figure` (pose + settle), then `figure-walk` (path offset). The entity's own pose stays
the anchor-solved resting pose throughout.

**Arrival.** The server schedules a commit at the path's end time, exactly as in B: the entity moves to
the last waypoint, `figure-walk` is removed, `then` starts. The same atomic handover applies.

**Stopping early.** "Stop" (or a grab) commits wherever `pathPose` says she is now.

**Paths stay inside the room.** The first cut is straight segments between points the agent chooses. The
server clips each segment to the space's boundary polygon and refuses a path that leaves it ("that would
take her through the wall"). Avoiding furniture is §9.

**The agent's view.**
- A tool `walk(entity, to, gait?, then?)` where `to` is an entity id or a point. The server builds the
  path (straight, or two segments around the boundary if needed), picks the gait (default: the best "walk
  cycle" from §3 the figure can play), and schedules arrival.
- The live context shows a walking figure as `walking to <target>, at <current position>`, using the same
  `pathPose` in Python.
- `stop(entity)` commits in place.

## 7. The function that exists twice

`pathPose` and the B displacement must give the same answer in the client (rendering) and the server
(commits, live context). Conjure already does this for pose resolution: `tests/js/fixtures/figure-pose-
golden.json` is shared by `tests/test_figures.py` and `tests/js/figure.test.js` and holds both to the
digit. Root motion gets the same: `tests/js/fixtures/root-motion-golden.json` with paths, turn rates,
times and expected poses (including mid-turn and past-the-end), and the B displacement of a synthetic clip
at several entity rotations and scales.

## 8. Open decisions

1. **Default for looping clips:** `in_place` (proposed), or keep today's snap-back as the default and
   make in-place opt-in?
2. **Walking speed:** clip-matched (each gait has its natural speed; proposed), or requested speed with
   the gait's rate stretched to fit (within 0.7–1.4× before it looks wrong)?
3. **Who may make a figure walk:** the owner and agents only, like every other move (`/manipulate` is
   owner-only; proposed), or anyone present?
4. **Gaits for non-SMPL-X figures:** the AMASS walks retarget to any humanoid, so one gait set could
   serve every figure. Import them (private, AMASS is non-commercial research only) as part of this plan,
   or separately?

## 9. Out of scope (to the backlog when this lands)

- **Paths around furniture.** Planning through the space record's furniture surfaces (a 2D occupancy grid
  from the floor-projected boxes, A* on it). Real work, and only worth it once straight walks are proven.
- **Rooms at different floor heights.** A path between rooms whose floors differ: the anchor handles one
  floor height, a walk would need a step or ramp model.
- **Foot locking.** Removing the slide during turns and rate stretching with IK on the feet.
- **Walking with the wearer** (follow me). A moving target: the path is re-planned when the target moves,
  which breaks the "path is config" determinism and needs its own design.
- **Stairs, sitting down, lying on furniture.** Contact-driven motion, not travel.

## 10. Order

1. Measure (§3). One script, no behaviour change.
2. In place (§4). Client + Python twin, default per decision 1. Fixes the snap-back.
3. One-shot displacement (§5). The server-scheduled commit and the atomic handover: the hard part, on
   the simplest case.
4. Locomotion (§6), with the golden fixture (§7), the `walk`/`stop` tools and the live-context line.
5. Headset run: a splat avatar and a mesh figure each walking to a wall-mounted object, a late joiner
   landing mid-walk, a grab mid-walk.
