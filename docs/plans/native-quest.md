# Plan — a native Quest client (Unity + Meta XR SDK)

**Status:** building, breadth first: phases 0–6 have first ports (the everyday vocabulary, splats, figures, the
real space and hand occlusion, voice, the three modules), most of it checked on a desktop against the browser and
not all of it on the headset yet; the private repo's README tracks each piece. A first worn run (2026-12-24)
checked live room registration and grab; open from it: a foveation artifact, and grounded dragging (the
native client is trying a rigid, flattened follow in place of the beam's floor point, which runs away when
aimed near the horizon; grab.js unchanged until that is decided). · **Opened:** 2026-12-23 · **Decided:** engine (decision #38), a separate
repo (`conjure-quest`, private), breadth first. **Open:** §9.

**This file is temporary.** Each finished phase gets its own spec in `docs/specs/` (or a section of an existing
one); deferred work goes to a backlog.

---

## 0. Why

The web client (A-Frame on three.js, in Quest Browser) has a ceiling that splat-lab measured, not guessed:

- **No Application SpaceWarp in WebXR.** A browser has to render every frame itself at 72 Hz or more, about
  14 ms. Native renders at 36 Hz and the compositor fills in the frames in between. That doubles the budget
  and hides missed frames down to about 27 fps. SpaceWarp is what makes BDViewer look smooth, and it is what
  made splat-lab's 625k-splat test avatar smooth everywhere.
- **No GPU sort in WebGL2.** Splats are sorted on a CPU worker, a frame or more behind the head. splat-lab
  sorts about 600k splats on the GPU every frame in about 4 ms.
- **No low-level control.** Compositor sharpening, fragment density maps, memory layout and draw shape are
  out of reach. The single biggest splat win (a triangle list instead of instances: 26 → 36 fps at size 1.0)
  carries over, but most of the rest doesn't.
- **Quest platform features** need native: shared spatial anchors and colocation, scene/room data (MRUK),
  environment depth for occlusion, and Meta's spatial audio.

The goals, in Daniel's words: the high-quality splat avatar rendering from splat-lab, **SpaceWarp
throughout the app** for maximum smoothness, models rendered **at the highest quality possible, without
compromise** (the Enterprise ships, other formats as they come; not a priority), and later shared space anchors.

**The web client stays and is maintained indefinitely.** This is a second client of the same servers, not a
replacement.

## 1. What doesn't change

The architecture already separates the client from everything else ([architecture.md §2–3](../architecture.md)):

- **The world server owns the world document**, which is still the A-Frame-shaped entity/component tree
  (decision #2). The native client is another subscriber to `/ws`: snapshot, `patch` with `rev`, `presence`,
  `module_event`, `notice`. It applies patches; it never authors world state that the web client couldn't
  read.
- **The agent server, voice, MCP tools and library are untouched.** The native client carries the headset's
  mic and speaker over `/audio`, exactly like `voice-link`.
- **Assets come over HTTPS from the world server.**

So the work is one new client plus, where needed, **additive** protocol and catalog changes (see the memory
note on branches sharing live data: schema changes stay additive).

## 2. Foundation: Unity 6 + URP + Meta XR SDK (decision #38)

- **Unity 6 LTS, URP, Vulkan, OpenXR with the Meta XR SDK** (Core, Interaction, MR Utility Kit, Platform for
  shared anchors). Application SpaceWarp in Unity needs URP: the built-in pipeline doesn't support it.
- **SpaceWarp on everywhere** from day one. Every opaque shader writes motion vectors, and so does every
  custom one (splats included). splat-lab's two lessons are requirements, not discoveries to repeat
  (splat-lab `native/README.md`, "Status"): motion must include the **head's** motion (the previous
  frame's view-projection), and the y convention must match what the compositor expects.
- **Fixed foveation, dynamic resolution, compositor sharpening** (`XR_FB_composition_layer_settings`, "sharp+"
  was Daniel's pick) are on by default.

## 3. Rendering the world document

The native client needs a **component vocabulary**: a native implementation of every component name the
world document uses. Measured on saved worlds and the client's registrations:

| Component(s) | Native implementation | Phase |
|---|---|---|
| `geometry`, `material`, `text`, lights, `scene-environment`, `grounded-sky`, `grid` | URP primitives and Lit/Unlit materials with A-Frame's parameter semantics | 1 |
| `gltf-model` | Runtime glTF (glTFast): PBR, `KHR_materials_*`, `KHR_texture_transform`, KTX2/Basis | 1 |
| `splat-avatar` | A port of the splat-lab renderer (§4) | 2 |
| `figure`, `figure-clip`, `figure-face`, `figure-parts`, `hand-rig`, `hands-fit` | Unity skinning and blendshapes; clips, retarget and poses from the catalog data the importer freezes ([specs/figures.md](../specs/figures.md)) | 3 |
| `space-capture`, `occlusion`, `surface-edges`, `overlay` | MRUK room data and the environment depth API, written to the same space store ([specs/spaces.md](../specs/spaces.md)) | 4 |
| `voice-link`, pointers, `controller-beams`, `grab` | Meta Interaction SDK; `/audio` as Int16 PCM | 1 (pointers), 5 (voice) |
| Dynamic modules (`fireflies`, `water`, `grab`, …) | A native port per module (§6) | 6 |

An **unknown component is reported, never silently dropped** (the "every degradation is audible" principle):
the entity shows a placeholder, and the client logs and tells the room which component it can't render yet.

## 4. Splats: the splat-lab renderer, ported

splat-lab native (a private repo) is the reference, with its measurements in its README's "Status". The port keeps its design:

- Compute: skin (for avatars) → project, compacted with faint-splat culling (1/128) and the opacity-aware
  extent → 16-bit depth-key radix sort, every frame, on the GPU.
- Draw: **one triangle list, not instances** (Adreno replays instanced vertices in every bin), multiview,
  back to front, premultiplied.
- SpaceWarp: opaque splat cores into URP's motion-vector and depth targets, with the head's motion.
- Auto size or dynamic resolution aiming at about 27 fps with SpaceWarp.

Unity gives this compute shaders, `GraphicsBuffer`, `Graphics.RenderPrimitivesIndirect` and URP render-graph
passes. **Risk:** URP adds overhead that raw Vulkan doesn't have. The acceptance test is splat-lab's numbers on
its ~625k-splat test model (36 fps at size 1.0 from 1 m out). If Unity can't get there, the fallback is a native rendering plugin
running splat-lab's Vulkan code inside Unity's frame.

## 5. Content at full quality: formats as tiers

The library row today points to one GLB. Native adds **representations**: the same catalog item can carry
several, and each client picks the best one it can render. The change to the catalog is additive.

1. **glTF** — the baseline both clients render. Everything in the catalog today.
2. **Splats** — `.ply`/`.spz` and splat-lab's packed format, loaded by §4.
3. **Unity-native bundles (Android, ASTC)** — for content whose best form is Unity's own. Built offline from
   a Unity project, served by the world server, loaded at runtime (Addressables/AssetBundles are per
   platform and per Unity version, so the build is part of the pipeline).

**The Unity-built ships from the captures spec (§6 there) are the first tier-3 content**, and the last phase.
The lossless route is to bring the build's own objects back into a Unity project (meshes, ASTC textures,
materials, the reflection probe and skybox), keep their materials on Unity's Standard shading model, and build a
bundle per ship. That skips the glTF translation the captures spec calls approximate (specular setup,
gamma-serialized colours, the baked reflection probe, script-driven lights and spin). Their source app's
rendering is analysed in private notes beside the assets; the assets are for personal use only and are never
published or committed.

New formats get a tier when they arrive: a runtime loader in the client, or an offline conversion into one of
these tiers.

## 6. Dynamic modules

Dynamic modules are A-Frame components in JavaScript ([specs/dynamics.md](../specs/dynamics.md)). A native client
can't run them as they are. Two routes:

- **Port each module** to C# with the same manifest, config and `module_event` contract. There are three today
  (`fireflies`, `water`, `grab`), all ported, so this is the plan for now.
- **Later, a neutral module API:** an embedded JavaScript engine running modules written against an
  engine-independent API rather than A-Frame or three. It lines up with the QuickJS sandbox already designed
  for LLM-authored behaviours (decision #7), but it's a big design of its own and isn't part of this plan.

Ports and the web stay in step three ways:

- **What every client must compute the same is pinned by shared vectors.** A module's pure logic (the tier-A
  state above all) lives in exported functions, and `dynamics/<name>/vectors.json` holds what they give for a
  few configs and inputs. `tests/js/<name>.test.js` checks the web module against the file, and the native
  port's tests read the same file from the Conjure checkout. `fireflies` is the first: the file caught a
  real divergence, a seed hash that rounded in JavaScript past ~3.4 million where C# multiplied exactly; the
  web now hashes with `Math.imul`. Tier B and C modules have little such logic (water's sim is
  presentation, allowed to differ; grab commits through the server), so their parity is checked by eye with
  the shots player instead.
- **A client says which modules it draws.** The native client sends `hello` with its module list on every
  connect, and `/module` names any connected client that lacks the conjured module, so the director tells
  the person rather than saying "done" ([specs/dynamics.md §9](../specs/dynamics.md)). An entity carrying an
  unknown component is also reported as unrenderable in the client's own log (§3).
- **A new module isn't finished until it's ported** or deliberately left out of the native list
  ([specs/dynamics.md §11](../specs/dynamics.md), step 6).

The neutral API becomes worth building when modules arrive faster than they can be ported, or when they're
generated rather than written. Until then a port is a few hundred lines and keeps native rendering native
(water's sim is a shader ping-pong on the GPU, not JavaScript).

## 7. Phases

Each phase ends with something to see in the headset, and runs against the same servers as the web client.

0. **Skeleton.** A Unity project with the Meta XR SDK: passthrough, SpaceWarp, foveation, sharpening. It
   connects to the world server over Tailscale, receives the snapshot and live patches, and shows each entity
   as a labelled box. *Milestone: an entity added by voice appears in both the browser and the native app.*
1. **The everyday vocabulary.** Primitives, materials, lights, environment, text, `gltf-model`; pointers and
   grab; presence (head and hands) both ways. *Milestone: a typical builder world looks the same in both
   clients.*
2. **Splats.** The §4 port, measured against splat-lab on its test model, then Conjure's splat avatars.
3. **Figures.** Skinning, clips, retargeting, expressions, worn hands, from the catalog's frozen data.
4. **Your real space.** MRUK and environment depth to the same space store; occlusion. Hand occlusion is
   ported (the web's occluder mesh and modes; joint radii from the runtime's skeleton capsules); depth-map
   occlusion stays shelved, as on the web.
5. **Voice.** The headset's mic and speaker over `/audio`.
6. **Dynamic modules,** ported one by one.
7. **Shared spaces.** Shared spatial anchors and colocation, tied to participants
   ([plans/participants.md](./participants.md)). They complement, not replace, the shared-geometry
   registration the spaces spec already does.
8. **Full-quality content, last.** Catalog representations (§5); the Enterprise ships as Unity bundles. Not a
   priority (Daniel, 2026-12-23): the plan only has to leave room for it, which §5's tiers do.

**Order: breadth first** (Daniel, 2026-12-23). Phase 0 is split so most of it needs no editor and no headset:
**0a** a plain C# library (`Conjure.Client`: the `/ws` protocol, the world document, patch application) tested
with `dotnet test` against a running world server; **0b** the Unity project around it.

## 8. Risks

- **Two clients drift apart.** The world document stays the only contract. Each component's behaviour is
  specified once in `docs/specs/`, and both clients follow it. A new component lands in both clients or is
  reported as unrenderable in one.
- **Splat performance inside Unity** (§4): measured against splat-lab, with a native-plugin fallback.
- **Unity licensing and closed source.** Unity Personal is free under its revenue cap; check terms before any
  release.
- **Build size and iteration speed.** A Unity build and install takes minutes, not a page reload. Scenes stay
  server-driven, so most changes don't need a rebuild.

## 9. Open decisions

1. **Unity-native content pipeline:** which tool brings a build's objects back into a Unity project, and
   whether bundles are built on this Mac or by CI.
2. **How the native client identifies itself** on `/ws`: answered for modules. A client's first message is a
   `hello` naming its kind and the dynamic modules it draws, and `/module` reports the connected clients that
   can't draw one (`not_shown_on`; [specs/dynamics.md](../specs/dynamics.md) §9). Still open: the same for
   ordinary components: the native client draws a labelled placeholder for one it can't render, and the
   server isn't told.
