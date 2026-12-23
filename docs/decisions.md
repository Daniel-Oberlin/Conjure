# Decisions log

Consequential forks. Each is `OPEN` until we choose; then we record the choice and the
*why*. Ordered roughly by leverage (how much rework a late change would cost).

| # | Decision | Status | Choice |
|---|---|---|---|
| 1 | Cloud vs local compute (STT/LLM/TTS/gen) | ✅ RESOLVED | Cloud-first, provider-abstracted, host-flexible |
| 2 | World representation (declarative engine vs neutral JSON) | ✅ RESOLVED | Declarative — A-Frame (ECS-as-HTML over Three.js) |
| 3 | Serving WebXR to the headset over HTTPS | ✅ RESOLVED | 3-tier: adb reverse → Caddy/DNS-01 → Tailscale |
| 4 | Asset sources & generation providers for v1 | 🔶 PARTIAL | Fetch: Poly Pizza (GLB); image-gen: Gemini; 3D-gen TBD |
| 5 | Voice activation + audio capture topology | 🔶 CONSTRAINED by #9 | Presence-aware: solo → wake-word optional (open-mic ok); shared → wake-word + PTT |
| 6 | Behavior execution split (client vs server) | 🔶 EASED by #7 | Per-behavior placement (portable runtime); default split TBD |
| 7 | Sandboxing model for LLM-authored code | ✅ RESOLVED | Capability API + unified JS in QuickJS-WASM, both sides |
| 8 | Desktop/non-headset preview approach | OPEN | — |
| 9 | Single-user now vs multiplayer-ready architecture | ✅ RESOLVED | Co-located multi-headset; remote-bridge-ready |
| 10 | Mesh/geometry generation strategy | OPEN | — |
| 11 | Capability tiers: vendor-neutral baseline, device features as extensions | ✅ RESOLVED | Quest features are opt-in extensions w/ neutral fallbacks |
| 12 | Vehicle motion: full physics engine vs parametric/arcade models | OPEN | — |
| 13 | Image procurement decoupled from scene use; capability-aware generators | ✅ RESOLVED | Procure→reference by id; generators mediated by capability |
| 14 | Per-agent persistence scoping; asset store vs world/document store | 🔶 DESIGNED | private/public namespaces; scope = capability; worlds in a separate store |
| 15 | World/space identity: is the NAME the identity, or is there a permanent id? | ✅ RESOLVED | Permanent minted id + a mutable display name (no aliases) |
| 17 | Per-module SERVER logic — does `grab` motivate a "server module"? | ✅ RESOLVED | No. grab's server side is generic → a plain endpoint; server modules wait for an emitting module |
| 18 | World server: stay Python, or port to Node for one runtime? | 🔶 DIRECTION | Endorsed but incremental — extract shared JS math first; never a big-bang port |
| 19 | `full` environment-depth occlusion | ✅ RESOLVED | Shelved — three won't consume the Quest's depth format, and `hands` already covers the sharp case |
| 22 | Environments: a class hierarchy, or a facet on the kinds we have? | ✅ RESOLVED | A `projection` facet in `attributes`; `kind` stays what the bytes are |
| 23 | Is an animation clip owned by a figure, or by a rig? | ✅ RESOLVED | By the **rig signature** — ownership by figure would block reuse the data already supports |
| 24 | Clip playback: a dynamic module, or an entity component? | ✅ RESOLVED | A component beside `figure`; modules are conjurable shared effects, a clip is per-figure state |
| 25 | Do multi-area plans need a durable doc tier? | ✅ RESOLVED | No — `docs/plans/` holds them while live and they dissolve into specs/backlogs |
| 26 | An asset owned by more than one agent | ✅ RESOLVED | `asset_scopes` join table — many owners, one row, curation shared |
| 27 | Is a clip selected by compatibility, or by what shipped with the model? | ✅ RESOLVED | Both, kept separate: `rig_sig` is mechanical, `shipped_with` is authorial intent |
| 28 | A figure renders black — the capture's fault or ours? | ✅ RESOLVED | Ours, twice: adopt a donor material from the container FILE, and ship a generated IBL |
| 29 | Does `ConjurePointers` belong in the dynamics spec? | ✅ RESOLVED | No — `specs/input.md`; its consumers are not all modules |
| 30 | Is a worn hand model world state, or a per-client setting? | 🔶 DESIGNED | An occupied entity — durable, replayed on reload, "put it down" names a place |
| 31 | Does a worn hand conform to the tracked hand, and what does contact read? | 🔶 DESIGNED | Conform all 25 joints; contact reads the JOINTS, never the skinned mesh |
| 32 | Where does a TTS engine's speech-tag vocabulary live, and who sees the tags? | ✅ RESOLVED | With the listener: the voice client registers it per connection; the server prompts for it and renders per connection |
| 33 | Audio to and from the Quest: which transport, which door, which process? | ✅ RESOLVED | Raw PCM over the page's own WebSocket, relayed by the world server to a per-connection pipeline in the voice server; AEC in the page; push-to-talk by default |
| 34 | Who protects the seed from an early capture — a timed server window, or client evidence? | ✅ RESOLVED | Client gates on evidence (settled, fit, selection resolved), one predicate answering mint and prune separately; the 2026-07 server freeze was removed on half a rationale |
| 35 | Who may change a shared world: per-person rights, or the agent acting for everyone? | ✅ RESOLVED | The world's agent serves everyone present by default (`serves`); a user's other agents may work in it when the host lists them (`agent <name> visit`); no delegation, no per-guest operation lists |
| 36 | An AI in the room: the agent's model, or a participant of its own? | ✅ RESOLVED | A participant, always itself; grants (observer, guest, collaborator, agent) add capabilities; only the agent level lends the agent's role and voice |

> Numbering note: §15 appears twice (an older "Users, spaces, and a user-first namespace" section
> predates the table row for world/space identity), and §16 has a section but no table row. External
> docs reference both, so nothing has been renumbered; new entries continue from 17. Worth reconciling
> when this file gets its own pass.

---

### 1. Cloud vs local compute — ✅ RESOLVED
**Choice:** Cloud-first for v1, but the design is **extensible to local compute and to a
self-hosted remote box** the user controls at home.

**Why:** Cloud APIs get us to a working system fastest and keep the Pi viable as a thin
orchestrator. But we don't want to be locked to cloud — the user wants the option to run
heavy models offline or on a powerful home machine.

**Implications (must hold from the start):**
- **Provider abstraction layer** — STT, LLM, TTS, image-gen, 3D-gen each sit behind an
  interface with swappable backends (cloud API ↔ local ↔ self-hosted endpoint). No service
  call hard-codes a vendor.
- **Compute placement is config-driven**, not baked into topology. Three reference targets:
  (a) Pi orchestrator + all-cloud models; (b) Mac host doing some models locally; (c) Pi/Mac
  orchestrator + a self-hosted GPU box at home serving model endpoints over the LAN.
- **Services are network-decoupled** — the world server and the model services can live on
  different hosts, talking over the network, so the "powerful machine I control" can be added
  later without re-architecting.

**Phase-2 voice default (first concrete provider picks):** **local Whisper (STT) + local
Kokoro/Piper (TTS) + cloud Claude (director)** — local speech keeps audio on the Mac at near-zero
cost; cloud Claude gives reliable tool-calling; one API key to start. Fully swappable. The full
catalog of per-slot defaults and alternatives lives in [providers.md](./providers.md).

### 2. World representation — ✅ RESOLVED
**Choice:** Declarative scene graph via **A-Frame** (entity-component system expressed as
HTML-like custom elements over Three.js).

**Why:** Easiest representation for an LLM to generate and mutate; doubles as the serializable
save format; maps cleanly to entity/component edits and patches. Three.js power is still
available underneath when we need it.

**Implications:** The A-Frame scene graph *is* the world model (vision §2). Patches are
add/update/remove of entities and component attributes. Keep an eye on not leaking A-Frame
specifics into the MCP tool/behavior contracts where avoidable, so a future engine swap stays
possible — but we are not paying portability tax for it in v1.

### 3. HTTPS to the headset — ✅ RESOLVED
**Choice:** A 3-tier progression, graduated by project stage (not an either/or):

1. **Dev / single headset — `adb reverse`.** USB-connect the Quest, `adb reverse tcp:8080
   tcp:8080`, browse `http://localhost:8080` on the Quest. `localhost` is a secure context, so
   **WebXR runs with no TLS.** Best over USB (reverse over wifi is flaky). → Phase-0 unblock.
2. **Multi-headset LAN (real target) — Caddy + Let's Encrypt DNS-01.** A real hostname points
   at the server's LAN IP via a public A record; Caddy gets a real cert via the DNS-01
   challenge (no inbound ports). Real CA ⇒ **every Quest trusts it with zero per-device setup.**
   (Fallback: Caddy local-CA self-signed + install root cert on each headset — avoids needing a
   domain but is per-device fiddly.)
3. **Remote multiplayer (future) — Tailscale.** Server + remote headsets on a tailnet;
   `tailscale cert` gives valid HTTPS over the private mesh. Aligns with the remote voice
   bridge. Validate Quest's Tailscale app support when we reach it.

**Why:** Each tier removes friction at the cost of setup we don't need yet. Tier 1 gets pixels
in the headset today; Tier 2 is the standing multi-user LAN story; Tier 3 is the remote path.

### 4. Asset sources & generation providers — 🔶 PARTIAL
**Fetch source (Phase 3) — ✅ Poly Pizza.** Free API, keyword search, **low-poly GLB** (Quest-
friendly), CC-licensed, no end-user login. Needs a free developer token (`POLY_PIZZA_API_KEY`).
Other CC sources (Quaternius/Kenney CC0 packs, Sketchfab-CC, Objaverse, Poly Haven for HDRIs) can
be added later as additional content-source modules.

**Image generation (Phase 4) — ✅ Google Gemini "Nano Banana"** (`gemini-2.5-flash-image`) +
**OpenAI** (`gpt-image-1`), behind a capability-aware generator registry in the provider abstraction
(`conjure/llm.py`) so FLUX/local SD plug in. Procurement is decoupled from scene use and selection is
mediated by capability (decision #13). Gemini chosen as default for best-in-class editing + outpainting
(sets up the vision's skybox/panorama work). Needs billing. **Still open:** text/image→3D generation.

### 5. Voice activation + audio capture topology — 🔶 CONSTRAINED by #9
**Presence-aware activation:** the activation model scales with who's present.
- *Solo mode* — when the user indicates they're alone (by voice or a toggle), the **wake word is
  optional**; open-mic / always-listening is allowed since there's nothing to disambiguate.
- *Shared mode* — with others present, **wake word ("Conjure, ...") + push-to-talk** (controller
  button / pinch) is required, with an LLM intent-classifier backstop. Open-mic VAD is ruled out
  here by multi-user cross-talk (decision #9). **Safe default is shared** until the user declares solo.

**Capture topology (corrected — don't assume per-headset mics):**
- *Shared room device* (Bluetooth speakerphone) is the **expected default** for co-located use:
  one mixed stream with several voices ⇒ needs **speaker diarization** + the addressing gate.
- *Per-headset mic* is also supported and gives clean, identity-tagged per-speaker streams.
- The architecture treats capture as **configurable** and must not assume either. (Earlier draft
  wrongly assumed per-headset mics "for free" — superseded.)

Final activation form still OPEN, but the space is narrow. See vision §3 and §12.

**On the headset (2026-10-23):** solo is declared per deployment with `CONJURE_VOICE_ACTIVATION=open` —
no press to talk; the page's echo gate silences the mic while its own reply plays, and the `talk` press
remains the interrupt. `ptt` stays the default, as this decision requires (voice spec §11).

### 6. Behavior execution split — 🔶 EASED by #7
What runs client-side (low-latency interaction) vs server-side (authoritative/persistent). The
#7 choice makes behaviors **portable** (same JS runtime both sides), so placement becomes a
per-behavior tag rather than a fork in the codebase. Still OPEN: the *default* split and which
SDK calls are available where (e.g. memory/persistence calls only resolve server-side).

### 7. Sandboxing for LLM-authored code — ✅ RESOLVED
**Choice:** A **capability-based sandbox** running a **single JS/TS behavior language inside
QuickJS-WASM on both the server and the Quest browser.**

**Why:** One Behavior SDK written once; behaviors are portable between client and server (serves
#6); identical isolation semantics everywhere; QuickJS-as-WASM has no native build and runs the
same on Quest/Pi/Mac/Linux (the Pi constraint rules out most heavier options). Geometry
generation (#10) rides the same sandbox.

**The boundary is capability-based, not just engine isolation:**
- **No ambient authority.** The sandbox gets *no* filesystem, raw network, process spawn, API
  keys, or DB on the server; *no* `window`/`document`/`fetch`/WebSocket/other-entity access in
  the browser. It receives only the injected **Behavior SDK** (subscribe to events; read provided
  state; emit world patches; timers; request asset; play audio).
- **Every effect is an *intent*, re-validated by trusted code.** Behaviors emit patches; the
  trusted world server validates them against the same guardrails the director obeys (perf
  budget, schema, permissions) before applying. Even a sandbox breach can only produce validated
  world-edits. Defense in depth.
- **Hard limits + least privilege.** Per-run CPU/instruction cap (QuickJS interrupt handler),
  memory ceiling, wall-clock timeout. Behaviors *declare* needed capabilities; host grants the
  minimum and surfaces sensitive ones to the user. Same trust model scopes modules.
- **Static gate.** Director-generated code passes a lint/review gate before first run.

**Runtimes:** browser = `quickjs-emscripten`; server = QuickJS embedded in the Python world
server (a `quickjs` Python binding, or `quickjs.wasm` under `wasmtime-py` for double isolation),
run as a separate sandboxed unit reachable only via the narrow capability RPC.

**Still to design (implementation, not a fork):** the exact Behavior SDK surface, the capability
manifest format, and the patch-validation rules.

### 8. Desktop preview
A flat or WebXR-emulated browser view for iterating without the headset. Cheap to keep in
mind early, painful to retrofit. Likely "just load the same WebXR page; it falls back to a
flat 3D view when no XR device is present."

### 9. Single-user vs multiplayer-ready — ✅ RESOLVED
**Choice:** Build for **co-located multi-user from the start** — multiple people in the same
physical room, each with their own headset, sharing one world. Architecture must also be
**ready for a future remote voice bridge** (truly remote participants). The director LLM must
distinguish **"someone is addressing Conjure" vs. "people in the room talking to each other."**

**Why:** The user's core use case is shared, in-room creation. Retrofitting multi-user onto a
single-user state/authority model is a rewrite; the addressing requirement also reshapes the
voice design, so it can't be deferred.

**Implications (baked into vision §12):**
- **Server-authoritative shared world state**, multiple connected clients; world patches
  broadcast to all headsets (reliable, persistent channel).
- **Presence sync** — each user's head/hand poses + voice streamed as transient per-user state
  at high rate (separate, lossy-ok channel; networked avatars). Distinct from world patches.
- **Co-location alignment** — use the **Quest browser's native colocated WebXR** ("Shared
  Spaces", Horizon OS browser v39+, built on Shared Spatial Anchors): headsets in a room share
  a common origin automatically. ⚠️ Quest-only, experimental, and the shared space is lost when
  the last participant leaves — track as a dependency/risk; have a manual-recalibration
  fallback.
- **Addressing gate** — an "addressed-to-Conjure" gate (wake word / PTT, see #5) decides what
  reaches the director; diarization or per-stream identity tells it *who* spoke. Audio may come
  from a shared room device or per-headset mics (#5) — the gate works for both.
- **Remote-ready transport** — prefer a server relay for world + presence (uniform for LAN and
  WAN) over pure peer-to-peer, so the future remote voice bridge slots in over Tailscale/tunnel
  (#3 tier 3) without re-architecting. The Meta colocation sample uses PeerJS P2P — fine for
  presence on LAN, but world authority stays server-side.

---

### 10. Mesh / geometry generation strategy — ❓ OPEN
**Need:** generate meshes when no fetched or text-to-3D asset fits.

**Options (likely all three, tiered):**
- *Procedural / parametric via code* — director or behavior emits geometry-building code
  (Three.js `BufferGeometry` client-side, or Python `trimesh`/`numpy` → glTF server-side). Best
  for regular/parametric shapes. **Runs in the sandbox (#7)** — geometry code is LLM-authored,
  so this is coupled to the sandboxing decision.
- *Dedicated generator agent/model* — a specially-prompted or fine-tuned text/image→3D model
  for organic/complex meshes, behind the provider abstraction (#1).
- *Primitive composition* — always-available fallback from A-Frame primitives.

**Execution boundary settled (#7):** geometry code runs in the same QuickJS-WASM capability
sandbox as behaviors, emitting geometry via the SDK with no I/O. **Still open:** which generation
mode to build first and the quality bar.

### 11. Capability tiers: vendor-neutral baseline, device features as extensions — ✅ RESOLVED
**Choice (user directive):** Core functionality must run on **any WebXR device**. Device-specific
capabilities (Quest "Shared Spaces" co-location, certain hand-tracking/passthrough specifics) are
**opt-in extensions** that enhance but never *gate* the baseline; each extension declares a
**neutral fallback**.

**Why:** Avoid lock-in to one vendor's experimental features; keep the experience usable as
hardware/standards evolve. Co-location, for instance, prefers Shared Spaces but degrades to
marker/QR or manual calibration.

**Implications:**
- A **capability-detection layer** in the client: query what the device/session supports, light
  up extensions when present, fall back otherwise.
- Both **`immersive-vr` and `immersive-ar`** session modes are baseline; a **flat** mode covers
  non-XR browsers (desktop preview, #8).
- Module/tool schemas stay engine-agnostic where practical so the world layer never hard-depends
  on a device feature (see vision §13 Extensibility).

### 12. Vehicle motion: full physics vs parametric/arcade models — ❓ OPEN
**Context:** Embodiment-by-occupancy (vision §7) lets the user occupy vehicles with distinct motion:
car, tank, plane, hot-air balloon, boat. Each needs a motion model + control scheme.

**Options:**
- *Parametric / arcade models* — hand-tuned kinematics per vehicle type (steering curves, lift,
  buoyancy, wind drift). Predictable, cheap, comfort-friendly, easy for the director to spawn.
- *Full physics engine* (browser: Rapier / Ammo / Cannon) — rigid bodies, collisions, terrain
  contact. Richer/emergent, heavier, harder to keep comfortable and within the perf budget.
- *Hybrid* — physics for contact/collision, parametric overlays for flight/buoyancy "feel".

**Coupled sub-questions:** built-in motion-model registry vs LLM-authored models in the QuickJS
sandbox (#7); **diegetic vs abstract controls** (grab-the-yoke vs thumbstick); motion authority &
sync in multi-user (vision §12). Lean: start with **parametric models + a registry**, add physics
where it earns its keep; custom models ride the sandbox. Decide at the vehicles phase.

### 13. Image procurement decoupled from scene use; capability-aware generators — ✅ RESOLVED
**Choice (user directive):** Getting an image and using it in the scene are **separate concerns**.
MCP **procurement** tools (`generate_image`, `generate_skybox_image`, `edit_image`, `outpaint_image`,
`skybox_from_image`) produce/transform an image and return an opaque **image id**; **scene** tools
(`place_image`, `set_skybox`) take an id. Image generation joins the **provider abstraction**
(`conjure/llm.py`): each generator declares `ImageCapabilities`; the world server **mediates**
selection — the LLM can `list_image_generators`, name one explicitly (clear error if incapable), or
omit it for a hard-coded **best default per op** (Gemini for all; **transparency → OpenAI**).

**Why:** Future image **sources** (web, filesystem) and **uses** (texturing an object) plug in without
each re-implementing "how do I get an image." Capabilities differ materially (Gemini: prompt-edit,
free aspect, 4K, outpaint/skybox; OpenAI: mask edit, fixed ≤1536, **transparency**), so exposing them
lets the director and the mediator choose well.

**Implications / nuances:**
- **Hybrid edit surface:** keep one-shot, entity-keyed in-scene editors (`edit_scene_image`,
  `widen_scene_image`, `skybox_from_scene_image`) for the common voice case — they procure+apply
  server-side in a single director round-trip; the id-based procurement tools enable the general flow.
- An in-memory **image store** (id → bytes/dims/provenance) over the content-addressed cache; entities
  carry `meta.image_id`. Names/roles for the roster + generators live in **one place** (`ROSTER`).

---

### 14. Per-agent persistence scoping; asset store vs world/document store — 🔶 DESIGNED
**Choice:** A single **persistence service, scoped per agent**, hosting several **typed** stores.
Agents work inside `private/<agent>/…` and never see each other's private content; `public/<agent>/…`
is world-readable (documented, not built). **Worlds are a separate document store**, not the asset
catalog. Full design in **`docs/specs/agents.md`**; the asset store is `specs/library.md`.

**Why:**
- **Scope = capability, not a parameter.** The runtime binds each agent's scope and injects it
  server-side; LLM-visible tools have no scope arg, so a prompt-injection can't name another scope.
  Rides on the capability model (#7).
- **Different data, different stores.** Assets are content-addressed, immutable, semantically
  searchable media (embeddings central). Worlds are *named, mutable, versioned documents* that
  *reference* assets — an evolution of `WorldStore` (no embeddings). Cramming worlds into the media
  catalog is the same category error as the cache/NAS split.
- **Public = reference in place** (copy-to-private to pin). Content-addressing makes bytes immutable,
  so a public reference can't be silently mutated; copy-to-private guards only against unpublish /
  metadata drift.

**Implications (seams now; enforcement later):**
- Add a `scope` field to the asset catalog when Phase 2 touches the schema (cheap data seam).
- Defer enforcement (scoped handles + capability injection), the world store (named save/load/version),
  public visibility, and any `state` KV store until the **second agent** actually lands — building them
  before that is speculative.

### 15. Users, spaces, and a user-first namespace — 🔶 DESIGNED
**Choice:** Introduce primitive **users** (a username, no auth) and first-class **spaces** (a physical
environment — captured surfaces + boundary — owned by a user, with an approximate geolocation; the
owner's headset is the capture authority). Rework the namespace to **user-first** —
`/<user>/[agents/<agent>/]<category>/<name>` — and make **visibility a per-item `public` flag, not a
path segment**. Worlds associate with a space (or `<void>`). Default public; visibility inherits the
active world. A second user may **join a public world** and co-locate. Full plan in
**`docs/specs/spaces.md`**.

**Why:**
- **A "space" is the shared space layer made first-class** (resolves the per-world-space duplication and
  the class of "live state frozen in the durable world doc" bugs — stale spaces, re-capture churn, the
  authority lockout). Authority = space owner falls out cleanly.
- **Visibility as a flag, not a path segment:** content-addressed assets can't path-encode it;
  publishing must not relocate an item or break references; access is a clean predicate
  (`owner == requester OR public`). (HIGH-in-path was considered and rejected.)
- **Co-location needs no platform anchor:** both headsets register their own planes onto the *same*
  space geometry (the §register vote), so content co-locates without Quest "Shared Spaces." The real
  cost is matcher robustness for partial/extra planes.
- **Geolocation** (confirmed available in the Quest browser, ~hundreds of feet) is a coarse prefilter
  for "which space am I in"; the geometry-registration vote is the fine discriminator.

**Implications:** supersedes #14's agent-first namespace; migration moves existing `private/builder`
data to user `daniel` and extracts the embedded real surfaces into `daniel`'s first space. Phased
build (5 phases) in the plan; Phase 1 (users + namespace + migration) is foundational and user-invisible.

### 16. Capture solve off the render thread; gated + sliced render — ✅ RESOLVED
**Choice:** Keep the ~0.5 Hz space capture from ever landing heavy work in a single render frame. Move
`SpaceSnap.register` into a **Web Worker** (the render applies on its reply); split the apply-gate into
**pose vs shape** so tracking drift re-lays only cheap transforms; gate the per-surface **styling** to run
only on change; and **time-slice** the mesh re-triangulation across frames under a per-frame budget
(`--geo-slice-ms`). Full mechanism in **`docs/specs/spaces-geometry.md` §14**.

**Why:**
- The capture ran ~22 ms synchronously in one `tick`, blowing the 90 Hz / 11.1 ms budget **every ~2 s**. The
  compositor reprojected the dropped frame; under head translation that's the ~1 cm **walking jitter**
  (`docs/private-notes.md`). Probes (`--debug-jitter`) proved our transforms never moved across the flick —
  it was purely a dropped frame, so the fix is frame-budget, not geometry.
- Same principle as the worker throughout: **cap per-frame cost, absorb load as latency, never a dropped
  frame** — which also buys headroom as scenes grow (the solve/rebuild cost decouples from frame rate).

**Implications:**
- New client files `space-worker.js` + vendored `three.module.min.js`; `?v=`-cache-busted like page scripts.
  Synchronous fallback if the worker can't start (`window.CONJURE_WORKER=false` forces it) — no hard
  dependency on worker support.
- New knobs: `--geo-slice-ms` (slice budget; `<=0` = off) and `--debug-jitter` (probes without the heavy
  registration diagnostics). Probes are flag-gated and kept in-tree for the next perf pass.
- **Scaling is partial** (§14.3): the solve axis and the geometry-rebuild axis are decoupled from frame rate,
  but **element creation** (first lay) and **Pass B assignment** (`assignRefs`) still grow with space size on
  the main thread — the next levers if large spaces hitch. Element creation would need its own slicing;
  the assignment would migrate behind the same worker message boundary.


### 15. World & space identity — ✅ RESOLVED
**Choice:** A world's identity is a permanent minted `wld_…` **id**; its **name** is display text a
person can change freely. A space's id is its existing auto-minted key (`space-1`) and it gains a name it
never had. Renaming is a metadata edit; there is **no alias/redirect table**.

**Why:** the name was the identity — it was the filename, the active pointer, the session's
`active_world`, a space's `last_world`, and `environment.space` in other users' worlds. Renaming
therefore stranded references, including two we can't reach at all: schema-free agent state (`StateStore`
"doesn't know a `map` from an `inventory`, which is the whole point") and `environment.space` inside
**another user's** world, which we may not rewrite.

The first design was a move+alias scheme: keep names as identity, patch the breakage with a redirect
table. It was rejected because every question it raised — chain collapsing, name reuse, alias expiry,
what `delete` on an alias means — existed *only because aliases existed*, the table grows forever, and it
still couldn't fix a client-side bug (`conjure-client.js` keyed the space-capture frame on the world
*name*, so a rename read as a world switch and reset the frame). An id removes the cause instead of
patching the symptom, and is correct on the second rename as well as the first.

Decisive evidence: **sessions already worked this way** — `SessionRepository`: "the session id is a
stable, safe segment; the mutable human title lives in the meta doc, so a rename is a metadata edit that
moves nothing." Worlds and spaces were simply inconsistent with it. World docs also already carried `id`
and `name` fields — every world on disk said `id='world_holodeck', name='Holodeck'`, copied from the seed
template, never updated, and read by nothing.

**Implications:**
- Files are `<id>.json`, flat. **Hierarchical world names are retired** — sessions are the grouping now,
  and "is this subdirectory also a world?" had no good answer. Nesting was unused in real data.
- Display names are **unique within a session** (slug-compared), which keeps name→id resolution total, so
  a person or an agent can keep saying "the meadow". Uniqueness ≠ immutability; the id is what's stable.
- Everything that stores a reference stores the **id**; everything a human reads shows the **name**.
  Shell paths address by name (nothing persists a shell path). `/state` reports both.
- The agent is handed `{id, name}` pairs and told to store the id; tools accept either. We can't *force*
  a schema-free state doc to hold ids — but a lazy agent is no worse off than before, and a correct one
  is now bulletproof.
- **Accepted trade:** a stale *human* reference now fails loudly (`switch_world("old-name")` → "no world")
  instead of silently resolving. That's the right side of the trade: ids protect the machine references
  that corrupt state quietly; a person's stale name is recoverable.
- One-time migration `migrate_worlds_to_ids` (idempotent, runs at boot) re-keys worlds and rewrites the
  active pointers, `session.json`'s `active_world`, and each space's `last_world`. It also heals
  `active_world` values that were already dangling in real data.


### 17. Per-module server logic — does `grab` motivate a "server module"? — ✅ RESOLVED
**Choice:** No. `grab`'s server side is 100% generic — authorize (owner), apply, recompute
`meta.surface_offset`, persist, broadcast — so it lives as a plain world-server endpoint (`POST
/manipulate`), not module code. Per-module server logic stays a deliberate future track, to be designed
*by* the module that actually needs it.

**Why:** the reciprocal idea (a module having a server half) is real and in the plan's DNA — the music
transport, the rule engine, semantic-cue emitters. But nothing in grab is grab-specific on the server, so
building the framework around it would mean generalizing from a case that exercises none of the hard
parts. The genuine driver is an **autonomous/emitting** module (music, rules, a shared-selection
arbiter), which needs bidirectional bus access and a server-side tick — neither of which grab wants.
Retrofitting that onto grab later is worse than designing it with its real first client.

Alignments already made, so the eventual design starts from them:
- **The world server stays the single authority and store.** A server module is *behavior operating on
  the world store through a constrained capability object* — the server mirror of the client capability
  (`apply_patch`, `broadcast`, `clock`, `store` reads, `on_event`/`emit` on the ws bus, an optional
  `tick`) — **not** a parallel database.
- **Runtime-agnostic contract.** `input → ops/events`, so the same manifest (`module.json` gains an
  optional `server` entry plus `runtime`) can be hosted by Python now and JS later.
- **Two channels, by purpose.** Authoritative tier-C commits go over **HTTP** (owner-gated, persisted,
  request/response — what grab uses). Reactive/autonomous behavior goes over the **ws bus**, which today
  only relays to peers; a server module would make it bidirectional.

**Also deliberately not server-side: snapping and clamping.** They are live-feedback concerns — you must
see it snap *as you drag*. A server-commit snap would hop after release.

### 18. World server: stay Python, or port to Node? — 🔶 DIRECTION
**Choice:** The direction is endorsed but strictly **incremental**, and the first step does not involve
Node at all. Never a big-bang port.

**Why the prize is real:** one runtime kills the server↔client geometry-math duplication.
`_face_interior` / `_plane_basis` / `_fit_extent` / `_surface_offset` / quaternion+YXZ-euler all shadow JS in
`space-snap.js` / `world-model.js` / `plane-anchor.js`, and that duplication is the source of a whole class
of parity bugs — YXZ order, quat→euler, the boundary frame-flip, normals-outward. It would also give
module authors one language for both halves.

**Why not a big-bang port:** the ~4000-line world server holds co-location registration, the apply-gate,
and spaces/sessions/admission — subtle, working, hard-won code. Porting it wholesale is high risk for low
marginal return.

**Two constraints that shape any plan:**
- **"In-process + Node" is a contradiction.** CPython cannot host Node in-process. The choices are (a) an
  *embedded JS engine* (py_mini_racer / quickjs / pythonmonkey) — in-process, runs **pure** JS (three.js
  math is pure JS ✓) but has **no Node APIs** (fs/net/timers); or (b) a *real Node sidecar* — full
  ecosystem and autonomous behavior, but a separate process. Pure-compute server modules (grab-shaped:
  inputs → ops) fit (a); autonomous/networked ones (music) need (b).
- **Python anchors must relocate first:** SigLIP embeddings (torch/transformers) and `trimesh` (GLB
  bounds), both in-process with the asset library. Image/caption SDKs have JS equivalents; embeddings do
  not, cleanly — decide their home (agent server? a Python sidecar?) before porting anything.

**The path:** (1) extract the shared geometry/placement math into one **pure-JS module** the client uses
and the server consumes — this is where the recurring pain actually is, and it de-risks everything;
(2) relocate the Python anchors; (3) introduce Node **at the module seam** (server modules in JS) and
prove the symmetry there; (4) port the core wholesale only once it is mostly plumbing and the anchors are
gone. The math-dedup prize is captured by step 1 alone.

### 19. `full` environment-depth occlusion — ✅ RESOLVED (shelved)
**Choice:** Ship `off` / `hands` / `hands-solid`. Shelve `full` (occluding all real geometry via the Quest
depth sensor).

**Why:** three findings from on-device investigation, then a value judgement.
- **The Quest does provide the data.** Requesting WebXR depth-sensing yields `depthUsage=gpu-optimized`,
  `depthDataFormat=unsigned-short`. It is genuinely possible on the hardware.
- **three's built-in occlusion does not consume it.** `renderer.xr.hasDepthSensing()` stayed `false` —
  three's depth mesh expects a `luminance-alpha` `sampler2DArray`, and the Quest's `unsigned-short`
  per-view delivery is not accepted, so three never builds the texture or renders the mesh. We cannot ride
  three's built-in path here.
- **Ordering would break it anyway.** three renders its depth mesh *before* A-Frame's scene render, which
  clears depth (`autoClearDepth = true`) — so even with a valid texture it would be wiped without further
  intervention. (The hand mesh sidesteps this by living in the scene graph.)

Given that, `full` means writing device-specific WebGL ourselves, and: (1) it cannot be unit-tested —
every pass needs a headset round trip; (2) environment depth is low-res and roughly one frame laggy, so
edges are inherently blocky and shimmering, unlike the sharp hand mesh; (3) hands are already covered
sharply by `hands`, so full's marginal value is only *moving real things* — people, pets, held objects.

**Addendum (2026-12-21): stop requesting it.** The page kept `depth-sensing` in its optional features, which
was harmless while three ignored the Quest's format. A-Frame 1.8 carries three r184, which accepts that
format, so `hasDepthSensing()` went true on the first headset run. three then drew the sensor's noisy depth
into the depth buffer, inside the scene pass. Virtual walls sit exactly on the real ones, so they z-fought
with it: interference patterns over every wall. three also skipped its colour clear, which made the
splat avatars' float blend buffer keep every past frame. Depth sensing is no longer requested. Bring it
back only together with `full` occlusion, and with a clear of our own.

**Cheaper alternative recorded:** render the `mesh-detection` captured space mesh (walls + furniture) as
depth-only occluders — sharp, stable, no depth sensor, but static only. Pairs well with `hands`. A better
next step than `full` if static-furniture occlusion is the goal. See
[`docs/backlogs/occlusion.md`](./backlogs/occlusion.md).

### 20. Co-location may change the live agent — ✅ RESOLVED (kept, made audible)
**Choice:** A space match keeps its authority to move the live scope across the agent boundary. It now
announces itself instead of happening in silence.

**The behaviour.** A world belongs to a session, a session to an agent, and a space remembers the last
world opened in it (`last_scope`/`last_world`). So when an AR client votes its capture and matches a
room, `/space/select` joins that space's last world — and `_switch_to` writes the global session pointer,
which the agent server follows by re-binding its Director. Put the headset on in a room whose space was
last used by `builder`, and you are now talking to `builder`, whatever you were talking to before.

**Observed:** mid-session in the `outdoor` agent, a restart plus a headset reload landed in `builder`
and `animal-house` twelve seconds after page load, with nothing said about it. Two rejected fixes:
refuse to cross the agent boundary on a match, and skip selection entirely while the active world is
VOID. Both break the thing the design is for — *your room, your world* — to avoid a surprise that is
really a reporting failure. The space genuinely is the more authoritative signal about where a person is;
it just has to say so.

**So:** `_reconcile_state` broadcasts `[now in the <agent> agent — <world> · <space>]` on any agent
change it did not itself initiate (a client's own `agent <name>` already narrates, and sets
`expect_agent` to claim the echo). `notice` is spoken by the voice client and shown in the CLI, so the
switch is audible on the same channel the person is already using. Naming the world and the space is
what makes a space match recognisable *as* a space match, since the state carries no reason field.

**Related, and separate:** this is also what exposed the dynamic-module loading bug — the page had been
served under `outdoor`, which declares no `dynamics`, so it carried no module scripts and rendered
`animal-house`'s `grab`/`water` entities as inert attributes. Module `<script>`s are no longer scoped to
the active agent; see [`docs/specs/dynamics.md`](./specs/dynamics.md) §9.

### 21. Where an installation's files live — ✅ RESOLVED
**Choice:** XDG Base Directory layout (`config`/`data`/`cache`), with `CONJURE_HOME` as a one-dir
consolidation escape hatch. Agent *definitions* live in **config**, not data. Provider prefs and secrets
stay in `.env` for now. Built 2026-08-17; the result is [`docs/specs/config.md`](./specs/config.md).

**The problem.** Three things sat in the project directory that shouldn't. Agent definitions were
`<project>/agents/<name>/`, so a user couldn't add their own without editing the checkout. Runtime data —
every session, transcript, world, space and generated asset — sat in `<project>/.cache/`, which is
**precious, unregenerable data wearing the name of the most disposable thing on a disk**: it invites
`rm -rf`, it's caught by `git clean`, and backup tools skip it by convention. And settings didn't exist
yet, so there was a chance to put them somewhere right the first time.

**XDG vs. a single `~/.conjure`.** A single directory is friendlier to explain and trivially portable.
XDG won because the split is the *point*: putting sessions and assets under `data/` and nothing but
regenerable scratch under `cache/` makes "is this safe to delete?" answerable by location instead of by
reading a doc. Portability is recovered by `CONJURE_HOME`, which consolidates all three under one root —
so the friendly single-dir install is a superset, not a rejected alternative. It also turns out to be how
tests relocate an entire home in one variable.

**Agent definitions: config or data.** Config. They are *authored* — hand-written JSON and prompts, the
kind of thing you keep in a dotfiles repo and want backed up with your editor config. Data is what the
program produces. Definitions also become a **search path** rather than a directory (user first, bundled
last), which is what makes "my own agents ⊕ the project's" work without a checkout edit; the same
mechanism was later given to dynamic modules.

**`library.db` is data, not cache.** Called out because the name argues the other way. It is an index,
but not a derived one — labels, captions, public flags and embeddings are curation, and a lost catalog is
not rebuilt by rescanning `assets/`.

**Env beats settings.json.** The 12-factor order (git, docker, aws). The deciding case is safety, not
convention: if the file won, a real `data_dir` in a developer's home would beat a test's env var and the
test could write to live data.

**Deferred: folding `.env` into `settings.json`.** Tempting — provider/model prefs are the same category
as settings. But the API keys in `.env` must *not* move, since `settings.json` is meant to be syncable
with dotfiles, so the change is a **split** rather than a move, and orthogonal to relocation. `settings.json`
therefore started as locations only. (It has since taken the wake-word lists, which are preferences, not
locations — the boundary that actually holds is *secret vs. not*, not *location vs. preference*.) See
[`docs/backlogs/config.md`](./backlogs/config.md).


---

### 22. Environments — a class hierarchy, or a facet? — ✅ RESOLVED
**Choice:** A **facet** in the attributes bag —
`attributes.environment = {projection: "equirect" | "grounded" | "mesh" | "cylinder"}` — with `kind`
continuing to say what the bytes are (`image`, `model`).

**Why:** The catalog's own rule is core columns plus a JSON `attributes` bag precisely so a new kind
costs no migration and no null sprawl (specs/library.md §record). `projection` is the only axis the
renderer actually branches on, and a facet defers forever the question a hierarchy forces you to
answer up front — whether a panoramic cylinder *is-a* skybox.

**Rejected:** a `kind='environment'` with subtypes, and an inheritance hierarchy over the existing
kinds. Both buy a taxonomy argument and a schema migration per new shape, in exchange for nothing the
renderer asks for.

**Consequence to hold:** a skybox is world *state* while a room model is an *entity*, so "environment"
spans two representations. That asymmetry is real and is deliberately left alone for now; see the plan.

**The runtime precedent is the GROUNDED skybox, not the plain one.** Both are content you stand on and
must square against a physical room, so both want offset + yaw + scale — and the grounded dome already
carries that combination across `frameYaw`/`frameOffset` and `skyYaw`/`skyScale`, which are one frame
by design. The plain sky has no ground and no position, so scaling it changes only occlusion.

### 23. Is a clip owned by a figure, or by a rig? — ✅ RESOLVED
**Choice:** By the **rig**, keyed on a signature over the mapped humanoid bone names.

**Why:** Measured, not assumed. Animation GLBs carry no mesh and bind by node name; four distinct rig
signatures cover 72 rigged models, and one of them covers fourteen of twenty captures. Jane's clips
already play on Akari and Nancy. Filing a clip under the figure that happened to ship it would invent
an ownership the data does not have, and would put a retargeting problem in front of reuse that needs
none.

**Kept anyway:** a `set` row per capture, with `part_of` relations, for provenance — "these arrived
together" is worth recording, but it is never the compatibility test.

### 24. Clip playback — dynamic module or entity component? — ✅ RESOLVED
**Choice:** A `figure-clip` **component**, beside `figure`.

**Why:** A dynamic module is a conjurable, shared, largely ambient effect (specs/dynamics.md §1). A
clip is per-figure state that has to persist and patch exactly like a pose — which is why `figure` is
already a component rather than a module. Same reasoning, same seam, no bespoke loader.

**Borrowed from modules:** the shared clock, so every headset renders the same frame.

**Follows:** a playing clip and a pose drive the same bones, so precedence is stated rather than
discovered — clip wins, pose applies when idle.

### 25. Do multi-area plans need a durable doc tier? — ✅ RESOLVED
**Choice:** No. `docs/plans/` holds a plan **while it is being executed**, and it dissolves into
`specs/` and `backlogs/` as phases land or are abandoned.

**Why:** The four-tier split (vision · architecture · specs · backlogs) already places "what is not
built" in a backlog, and a plan is that. But ten `*-plan.md` files existed in this repo and were
consolidated away in August 2026 — they clearly earned their keep while live, and the thing that went
wrong was only that they had no stated end. So the tier is real but **transient**: a plan names its
dissolution target on the way in, and outliving its phases is the signal to dissolve it.

**Rejected:** a durable fifth tier (a plan that never ends is a backlog with worse organisation), and
no plan file at all (a sequence spanning two backlogs has nowhere to live, which is what produced the
ten predecessors).


### 26. An asset owned by more than one agent — ✅ RESOLVED
**Choice:** An `asset_scopes(asset_id, scope, public)` join table. One catalog row per asset, many
owners. Transfer is an insert plus a delete.

**Why:** An asset id is a content address (`sha256(data)[:16] + ext`), so the id *is* the bytes and two
agents cannot hold the same bytes under two rows without changing the primary key. The join table
leaves every `WHERE id=?` in the catalog meaning what it means today, and the scope predicate that
walls agents off from each other (specs/library.md) becomes a join rather than a column test.

**Rejected:** a composite `(id, scope)` key, which would give each agent its OWN notes, tags and
rating for the same bytes. That is a real capability and it is being given up knowingly — curation is
shared under this choice. It is a later migration if two agents ever need to disagree about one asset,
and nothing here forecloses it.

### 27. Is a clip selected by compatibility, or by what shipped with the model? — ✅ RESOLVED
**Choice:** Both, recorded separately. `rig_sig` says what a clip *can* drive; a `shipped_with`
relation says what the original scene *gave* a figure. The authored set is the default view and
reaching past it is deliberate.

**Why:** Compatibility is not sufficiency, and the corpus says so twice. **93 of 206 clip names call
out a fixture** — bed 30, sink 18, toilet 12, floor 12 — so `pc_leanOnSink_headLeft` will play on any
figure of the right rig and be wrong on one standing in a field. And the authors did not reuse clips
across characters: byte-identical sharing peaks at three captures, which are the same character in
three scenarios, and **400 of 524 clips appear in exactly one capture**. Cross-character reuse is
something we are introducing, which is the strongest reason to keep the record of what we were given.

**Measured, worth keeping:** action clips are shared across captures twice as often as idle ones
(25% vs 12%). Idles are personal to a figure; actions travel.

**Rejected:** one flat pool keyed on `rig_sig`. It answers "what will play" and destroys "what was
intended", and the second is not recoverable from the bytes once lost.

### 28. A figure renders black — whose fault, the capture's or ours? — ✅ RESOLVED
**Choice:** Ours, both times, and they were two unrelated causes wearing one symptom. A mesh bound by
no entity now looks for a donor in the container FILE and not only in the asset registry, and the scene
carries a generated IBL environment so metal has something to reflect.

**Why:** "Matte black" is not a shade of missing texture — it is a specific, diagnosable thing in two
different ways, and both were reported as one regression.

*The body.* glTF's default material is `metallic: 1, roughness: 1`, which renders black. Office-babe's
body mesh fell through to it because the scene draws her body from `manager_fixing.glb`, leaving the
copy in her own container bound by nobody. `adopt_unbound` already existed for exactly this — it is how
Jane gets her hair back — but it iterated *render assets*, and the registry has none for that mesh: her
eight render assets start at `renderIndex` 1. The mesh was invisible to the fix written for it. The
container file still names the mesh `Body`, so that is where the candidate list now comes from too.

*The split.* Two copies of one mesh need not be split into the same primitives, because a glTF
primitive break IS a material break: the copy exported with materials splits where they change, the one
exported without them does not. Hers is 5 primitives and the donor 6 — the mouth, one span here and two
there, both wearing `Mouth`. So materials are carried across by matching vertex counts, and a span
covering two materials refuses rather than guessing.

*The metal.* A metallic material has no diffuse colour of its own; its appearance IS its reflection. In
a scene whose `environment` is null a `metallicFactor: 1` material renders black regardless of lighting,
because lights feed diffuse and specular-highlight terms and a pure metal has neither. We had ambient
and directional and no IBL, so every chrome fitting in the library was black and read as a bad import.

**Measured, worth keeping:** across 20 captures the new candidate rule adopts 2 meshes that were black
and refuses 19 name matches. The refusals are the point: `computer_desk` and `cool_button` each export
an `Object_4`, at 2,147 and 149 vertices, and adopting across that would paint a desk with a button's
material — the same symptom, newly self-inflicted. A name match is evidence, not proof.

**Rejected:** giving an unbound primitive a grey fallback material. It hides the bug at exactly the
moment it is diagnosable, and grey is a thing the source never produces either — on Jane that grey was
her hair. Also rejected: three's `RoomEnvironment`, which lives in `examples/` and is not in A-Frame's
bundled build, in favour of a generated gradient that ships no asset and can fail no request.

### 29. Does `ConjurePointers` belong in the dynamics spec? — ✅ RESOLVED
**Choice:** No. XR input gets its own area — [`specs/input.md`](./specs/input.md) +
[`backlogs/input.md`](./backlogs/input.md) — and `specs/dynamics.md` §6 keeps the clock and the bus,
with a pointer out. The `module.json` `actions` field stays with the manifest, because it is a manifest
key.

**Why:** The area boundaries here are drawn by **who reads a thing**, not by which file it ships in.
`ConjurePointers` is read by four components that are not dynamic modules at all — `controller-beams`,
the gaze picker in `conjure-client`, `surface-overlay`, and (for one joint) nothing shared with
`occlusion.js`, which reads the XR frame itself. Documenting a layer with non-module consumers inside
"the spec for conjurable, live, shared modules" makes the dynamics spec the place you go to learn about
the beam, which is explicitly *not a module* in its own §10.

The forcing function was hands. Synthesised hand controls (`pinch`, `grasp`, `poke`) and their bindings
are input, not dynamics, and the cheapest-looking alternative — a `specs/hands.md` — would have split
the one reader of XR input across two documents, hand controls in one and controller controls in the
other. That is precisely what the layer exists to prevent: the pre-`ConjurePointers` state was four
consumers each with their own idea of the mapping.

**Rejected:** `specs/hands.md` (splits one layer by input device); leaving it in `dynamics.md` and
growing it (the section was already the longest in the file and about to gain a joint snapshot, a
capsule chain and a contact query); and a `specs/runtime.md` holding all five globals (clock and bus
are genuinely module infrastructure, and grouping by "is a `window.` global" is grouping by
implementation detail).

**Precedent:** the same move `captures.md` made on 2026-09-13, for the same reason — the consumers
stopped matching the file name.

### 30. Is a worn hand model world state, or a per-client setting? — 🔶 DESIGNED
**Choice:** An **occupied entity**. Wearing a hand is `components.hand-rig = {hand: "left"}` on a
placed model — ordinary durable world state that rides the existing patch/snapshot path, persists,
replays on reload, and where "put it down" names a real place in the world.

**Why:** It is the same shape of thing as §24's clip playback: it decorates a placed model and has no
independent existence. And the alternative loses the model. A per-client preference ("I wear these")
has nowhere to put the hand when you take it off, so taking it off either deletes it or drops it
somewhere implicit; as an entity, unwearing restores the anchor it was placed with. A per-user default
is a later wrapper over this, not a parallel mechanism.

**Rejected:** a per-client setting (above), and a dynamic module (§24 settles that — a module is a
conjurable shared effect, and a worn hand is per-figure state).

### 31. Does a worn hand conform to the tracked hand, and what does contact read? — 🔶 DESIGNED
**Choice:** Both halves, and they argue each other. The model **conforms** to the tracked hand — all 25
joints, position and orientation, with one scalar length ratio — and **contact is computed from the
tracked joints, never from the skinned mesh.**

**Why:** Conforming is what makes the rendered fingertip and the collider the same point; reading
contact off the joints is what keeps a 13,320-triangle skinned mesh out of every consumer's per-frame
path. Take either half alone and they disagree: pose the model by wrist-and-fingers-approximated and
the rendered finger is not where the collider is; read contact off the mesh and every module pays a
skinning read per frame. `grab` already follows the second rule for figures
([`specs/figures.md`](./specs/figures.md) §6).

The conforming half is only legal because these hand models are **authored in the WebXR joint frame** —
all 25 joints named exactly the WebXR set, each bone along its own local −Z (measured: 0.958 at the
wrist, ≥0.999 down the index chain). A transform copy is therefore exact rather than approximate, and
the two indirections the whole of `specs/figures.md` rests on — which node, and which way — collapse to
identity. A hand authored any other way gets no map and is refused with a reason.

**Rejected:** retargeting a hand through the figure machinery (nothing to retarget — the frames already
agree); driving only the wrist and letting a clip or IK approximate the fingers (the fingers are the
whole point); and colliding against the skinned mesh (per-frame cost, for a silhouette the joints
already describe).

### 32. Where does a TTS engine's speech-tag vocabulary live, and who sees the tags? — ✅ RESOLVED
**Choice:** With the **listener**. The voice client's TTS profile (`conjure/tts.py`) owns the engine's
tag vocabulary and the prompt guidance for it, and **registers** both with the agent server on every
connection. The server composes the live registrations into one Director injection slot (`{speech}`,
which the agent's own prompt frames), and renders every reply **per connection**: a client keeps the
tags its own engine registered, everyone else gets the sentence with them stripped. The transcript keeps
what the model wrote. ([`specs/voice.md`](./specs/voice.md) §5.1, [`specs/agents.md`](./specs/agents.md)
§5.3.)

**Why:** Grok renders `[laugh]` as a laugh; Kokoro reads "bracket laugh"; a CLI should see neither. So
the tag is a fact about *who is listening*, which changes per connection and at runtime — exactly the
thing an agent's `prompt.md` cannot know and the server cannot be configured with once. Putting the
vocabulary in the profile and sending it over the wire keeps three invariants the rest of the design
already rests on: the Director carries no text of its own (the guidance is the engine's, the framing
the agent's); the fan-out seam is the one place a reply is rendered differently for different clients
(the speech stage already lives there); and the transcript is one conversation (a rendering, not an
edit). It also makes the engine the single source: the prompt is generated from the same tag tables the
stripper uses, so the model can never be told about a tag the server would not recognise.

**Rejected:** naming the engine in agent prompts (every agent would need a Grok branch and a Kokoro
branch, and the wrong one would fire whenever the voice client's config changed); a server-side
`CONJURE_TTS` (the server does not speak, and two voice clients may differ); stripping tags by shape
(`[asset 3f2a]` is what the builder calls a library asset); and stripping only while a tag-rendering
client is connected (the model keeps the habit for a turn or two after it leaves, so the vocabulary is
remembered for the life of the server).

### 33. Audio to and from the Quest: which transport, which door, which process? — ✅ RESOLVED
**Choice:** The headset page streams **raw Int16 PCM over a WebSocket** to the **world server's
`/audio` relay**, which pumps it to the **voice server** (`conjure.voice --serve`), where **one
pipeline per connection** runs as that headset's user. The reply comes back the same way and is played
**by the page**, so the browser's echo canceller has the reply as its reference. Activation is
**push-to-talk by default**. ([`specs/voice.md`](./specs/voice.md) §11; the investigation is
`temp/plans/quest-audio-streaming-2026-10-18.md`.)

**Why:** Three constraints picked each piece. *Transport:* WebRTC is UDP and cannot reach a headset over
`adb reverse` or a cloudflared tunnel — the two tiers a developer uses first — while a socket the page
already has works on all of them and costs ~0.4 Mb/s on a LAN. *Door:* the headset reaches one origin
on every tier, so a second port would be a second rule per tier; a stateless relay is thirty lines and
keeps the world server ML-free and off the audio path except as a pipe. *Process:* a pipeline per
connection makes a headset one more voice client of the agent server — its own `register`, its own
rendering, its own corpus gate — so the agent server changed by exactly one message (`interrupt`).
Playing the reply in the page is what makes AEC possible at all: Chromium's canceller references the
audio the same browser renders. Push-to-talk is decision #5's shared-mode default and needs no echo
measurement to be safe; it also makes "press while the bot speaks" the barge-in gesture.

**Rejected:** terminating audio in the world server process (Whisper decodes on the presence loop);
a second port on the voice server (per-tier config, a second origin for permissions); pipecat's browser
SDK (a protocol and a dependency for a tenth of its surface); WebRTC first (right for the remote bridge,
wrong for the tiers in use); open-mic by default (decision #5, and unmeasured AEC).

### 34. Who protects the seed from an early capture — a timed server window, or client evidence? — ✅ RESOLVED
**Choice:** The client, on evidence. One predicate (`WM.mayMutateIdentity`,
[`specs/spaces-geometry.md` §4.0c](./specs/spaces-geometry.md)) decides whether a capture may **mint**
an id into the space record and, separately, whether it may **count a surface absent** — from three
things it can measure: the device has stopped revising its own planes, `register` explains the room
(coverage and residual), and space selection resolved rather than timing out. Every other hold (load,
selection, the void frame gate) gates the render or the vote, not identity. One absence counter sits
behind every consequence of a surface being missing.

**Why this is written down now.** The history of this concern is the one place the record was wrong,
and a review on 2026-10-16 found it by walking the commits. `055adef` (2026-07-06) built a ~20 s
establishing window on the server after which static surfaces froze and were never pruned. `2347a93`
(2026-07-21) deleted it with the rationale *"it only ever stabilized the shared rendered geometry, which
no longer exists"*. True of the render; false of the seed. The other half of what the window did —
keeping decisions made on a half-loaded, still-settling capture out of the persisted record — came back
on the client in three increments, each after a measured loss: the load gate (`43bca11`, 2026-08-31),
the settle gate (`dc7e177`/`087883e`, 2026-09-29/30) and the fit gate (`b86d2f3`, 2026-10-08). Spec
§4.0c's own measurement — the frame settles "for the best part of a minute" — says the July guess of 20 s
was the right order of magnitude. So this was a spiral rather than a circle: the replacement is better in
kind (evidence-based and transient, where the window was timed and permanent), but it is the same
concern, and the July deletion's reasoning should not be cited as settling it.

**What the 2026-10-17 pass changed**, on the back of that review: the forced-selection escape hatch had
been re-closed one layer up (selection forced once in nine captures, the predicate refused every forced
pass, and a space with no seed could never be captured) — forced is now sticky until the vote lands and
permits a mint into an *empty* seed only; three absence counters became one; "how many surfaces make a
space" and "what is a structural move" are each one setting on both sides of the wire; and the dead
centroid matcher whose flip fallback the spec still described as load-bearing was deleted.

**Rejected:** restoring a timed window (a timeout is what ate `real_wall_157` on 2026-09-29 — the
device does not settle on a schedule); a server-side absence debounce (`bc42e50`, 2026-07-21: the server
cannot see what the client saw, and the client owns removal confidence); and holding the *render* while
unsettled (drawing a surface slightly out is cheap and self-correcting; forgetting one is not).

### 35. Who may change a shared world: per-person rights, or the agent acting for everyone? — ✅ RESOLVED
**Choice:** A turn has a **speaker** (who asked) and an **actor** (whose rights the write uses), set
separately. The world's own agent **serves everyone present** by default: when a guest in a public session
asks for something, the agent does it with the world's authority. `serves: "owner"` restores today's
behaviour. Separately, a host agent may list **visiting agents** of the same user
(`visiting_agents: ["builder"]`); `agent builder visit` hands the conversation to builder without moving
the world, builder's writes are allowed there, and assets it places are imported into the host's scope.
World and space administration (reset, capture, realign, frame, the `serve` switch) stays with the owner as
speaker. Built 2026-11-24: [`specs/agents.md` §8.4a, §8.5, §9.4](./specs/agents.md),
[`specs/spaces.md` §7](./specs/spaces.md), [`specs/library.md` §5a](./specs/library.md).

**Why:** Two wants drove it, on 2026-11-23/24. First, a shared session should be truly shared: in a
multi-person experience the people present talk to the agent as participants, and the agent shapes the
world for all of them. Second, a specialist agent (the companion) should not have to carry the whole
building tool surface; builder can come in and do it. Both come down to whose authority a write uses, not
who holds the world, so one change to the write gate serves both. Making `everyone` the default reflects
that solo use is unaffected and a private session already keeps guests out, so the switch only matters in
a public session, where sharing is the point.

**Rejected:**
- **Delegation** (`delegate(agent, request)` from the specialist to builder): a round trip and a lossy
  hand-off for every request, painful for extended building, and one more tool the specialist must
  understand. Switching agents in place gives the user builder directly.
- **Guest turns as the owner behind a per-guest allowlist** of operation groups and target tags
  (`playable`, `own`): the agent is not a tool the guests operate; it acts on their behalf and needs no
  finer boundary than its own tool list plus the owner-only administration paths.
- **A per-world editors list for people**: neither want needs it. Real human co-editing remains a backlog
  item.
- **Letting a headset's own writes ride on `serves`**: serving everyone is the agent acting for them, so
  it applies to agent turns (which carry an actor). A guest's grab or frame drag keeps the owner rule.
- **Leaving the user-only check in the gate**: it already lets any of a user's agents edit any of that
  user's worlds. Unreachable today, but the visit rule needs a full-scope check anyway.

### 36. An AI in the room: the agent's model, or a participant of its own? — ✅ RESOLVED
**Choice:** A **participant**. An outside AI (Claude Code first) joins as a Conjure user in your
position: it talks to the agent, and the agent answers it. It is always itself. Conjure gives it house
rules, never a persona. A ladder of grants from the session owner adds capabilities:
- **observer**: body, sight, hearing;
- **guest** (the default): speak to the room or ask the agent;
- **collaborator**: a granted list of world tools, in its own name;
- **agent**: take the agent role, as its model.

Only the agent level lends something that isn't the participant's own (the agent's voice and turns), and even
then the participant follows the agent's prompt as house rules. A participant is implemented as a hub connection
(`ParticipantConn`), so it hears the conversation through the same fan-out, under the same privacy rules
as a person, and speaks through the same turn path. Planned 2026-11-27:
[`plans/participants.md`](./plans/participants.md). Guest and collaborator are built first; observer
and the agent level's growth wait, far back in the backlog.

**Vocabulary:** whoever joins, person or AI, is a **participant**, never an "external agent" or a
"mind"; **the agent** is only the role (or a definition like the builder); **model** is what drives an
agent; *inhabiting* is the whole concept.

**Why:** The first cut (2026-11-27) cut at the LLM seam: Claude Code became the agent's model (`External`).
That was cheap, and it works, but on 2026-11-27 the user pointed out that a true participant isn't the
agent. It should be able to talk *to* the builder or a game master, and come as itself. As a guest it
exercises the real path (your agent, its model, its tool choices), which is what a debugging probe should
test. The deeper capabilities are still wanted: direct tools for debugging, or an AI that shapes the
scene itself, and driving an agent's turns by hand. So they're grants on one identity, not separate
modes, and they all share one permission system (an agent's `tools` vocabulary through the same gate) and
one floor, where people come first.

**Rejected:**
- **The agent level as the main design**: it skips the agent, so it can't test it, and it makes the outside AI
  someone else.
- **A parallel event channel** beside the hub: it would need its own privacy check, its own echo
  handling and its own turn path, and would drift. A participant as a `Conn` gets all three for free.
- **A queue per participant**: a sequenced ring buffer with a cursor survives reconnects and slow tool
  calls and returns events in batches.
- **Separate clients or tool sets per level**: the interface is the same at every level, and a call
  above your grant is refused with a reason.

### 37. Splat avatars in Conjure: their own renderer, or figures drawn by Spark inside A-Frame? — ✅ RESOLVED
**Choice:** A splat avatar is a **figure**: its skeleton is a GLB that the ordinary importer reads (stated
humanoid map, axes, rig signature, bounds), and the `splat-avatar` component draws the body with **Spark,
in A-Frame's own three**, skinning each splat from the joints every frame. The client moved to
**A-Frame 1.8** (three r184) because Spark needs three ≥ r180, and an **import map** points Spark's
`"three"` at A-Frame's global THREE. ([`specs/figures.md §9a`](./specs/figures.md).)

**Why:** Everything Conjure already does to a person (pose a bone by name, play and retarget clips,
voices, grab, grounding, the director's figure tools) runs on a node tree with a humanoid map. Making
the avatar a figure got all of it for the cost of one import function and one component. splat-lab had
already proved Conjure's retargeter drives SMPL-X splats (`conjure_clips.py`). One three and one renderer
keep a single render loop, a single XR session and one depth buffer, so occlusion and sorting against
the room work as for any content.

**Rejected:**
- **The mesh first** (splat-lab's marching-cubes body as an ordinary figure GLB): cheaper, but Daniel chose
  to go straight to the splats (2026-12-19).
- **A second three for Spark beside A-Frame 1.5's**: two renderers fighting over one XR session and
  framebuffer, and classes that fail `instanceof` across the two.
- **A-Frame's ES-module build** (`aframe.module.min.js`, which imports `"three"` itself): the cleanest
  sharing, but module scripts are deferred, and every client file registers components as a classic
  script after A-Frame loads.
- **PlayCanvas's gsplat** (splat-lab's other renderer): a second engine; it has no skinning, so it needs a
  work-buffer modifier and is dual-quaternion only.
- **A new asset kind for avatars**: every figure path would need to learn it. As a model whose
  `attributes.splat` names its parts, it is a figure everywhere and a splat avatar only in the client.

### 38. A native Quest client: which engine? — ✅ RESOLVED
**Choice:** A second client, beside the web one, built on **Unity 6 + URP + the Meta XR SDK**. It subscribes to the
same world server and renders the same world document. The web client stays and is maintained indefinitely
([plans/native-quest.md](./plans/native-quest.md)). Chosen by Daniel, 2026-12-23.

**Why:** splat-lab measured what WebXR can't do: Application SpaceWarp (half-rate rendering, frames filled in by
the compositor), a GPU sort, and compositor sharpening. Those took a 625k-splat avatar from choppy to smooth at
full resolution. Unity with Meta's SDK has the most complete Quest feature set out of the box: SpaceWarp in URP,
shared spatial anchors, colocation, MRUK room data, environment depth, hand tracking, spatial audio. It also has
runtime glTF, skinning, blendshapes, audio and text. And it is the native engine of the first full-quality
content (the Enterprise ships: Standard shading, a baked reflection probe, ASTC textures).

**Rejected:**
- **Custom C++ (growing splat-lab):** the best splat performance and full control, but glTF, PBR, skinning,
  animation, text, UI, audio and anchors would all be ours to write.
- **Godot 4 with Meta's OpenXR vendors plugin:** open source and lighter, but its SpaceWarp and anchor-sharing
  support is younger and less proven.
- **Replacing the web client:** Daniel wants both, indefinitely. The world document stays the one contract.

