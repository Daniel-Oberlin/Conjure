# Agents, the shell, and the shared session — backlog

Unfinished work, future directions, and known problems for the orchestration layer. The current state is
[`docs/specs/agents.md`](../specs/agents.md); the reasoning behind rejected alternatives is
[`docs/decisions.md`](../decisions.md).

Items are grouped by what they block, roughly most-actionable first.

---

## Known problems

Each says how strong it is. **Certain** = the code plainly does this, with a line to check.
**Unproven trigger** = the mechanism is certain but nobody has shown the condition that fires it arises.

- **A failed agent-follow silently empties the transcript.** *Certain.* In `_reconcile_state`
  (`agent_server.py:446`), a `shell._open_agent` failure broadcasts a notice and **returns** — before
  `app.state.live = state` and `_sync_transcript`. `Shell._open_agent`'s own handler has already
  reopened the *previous* agent, which means a **fresh Director with an empty transcript**. Because
  `loaded_session` is unchanged, nothing refills it: the conversation is gone until the session next
  changes. The fix is to re-sync on the restore path too.
- **A client's `agent <name>` switches into the HOST's scope, not the speaker's.**
  *Certain* — `_make_agent_switch_hook` uses `scope_for(app.state.user, agent_name)`
  (`agent_server.py:508`), and the in-process path uses `self._user` (`shell._activate_world`). Every
  other identity-scoped verb uses `Shell._scope()`, i.e. the **speaker**. So a guest who is permitted to
  drive the session lands everyone in *daniel's* outdoor scope — a scope the guest doesn't own and
  therefore can't edit. Decide which is right (probably the speaker, matching the session verbs) and
  make the two paths agree.
- **`world.on_exit` is declared and read by nothing.** *Certain* — `agents/builder/agent.json` carries
  `"on_exit": []` and only `on_create` is ever looked up (`server._new_world_store`). Either implement it
  or remove the field so it isn't mistaken for a hook that runs.
- **`admin/tree` (`dir`) is not scoped to the caller.** *Certain* — `/admin/delete` is caller-gated
  (§6e) but the read listing isn't, so anyone can browse every user's namespace. Noted as a follow-up
  when the gate was added; a full auth model is out of the "identity only, no security" posture, but the
  asymmetry is worth closing on its own.
- **Vestigial visibility surfaces.** `/worlds/visibility` now sets the *session's* flag and is kept only
  because `set_world_visibility` calls it; the world doc's `environment.public` is written by
  `_new_world_store` and read by nothing. The admin tree still shows worlds without their (session-level)
  visibility. All three want a cleanup pass.

## Per-LLM prompt sections — the `{#llm}` switch

**Status:** **shipped 2026-08-30.** The grammar and its rules now live in
[`specs/agents.md` §5.3a](../specs/agents.md); this entry keeps only what is open and what the build
changed about the plan.

Some prompt text is worth spending on one model and wasteful on the others, and there was no way to say
so. Two open items below end at exactly that wall — *"the next lever is a prompt line"* — and both name a
single model: [Grok narrates one tool and calls another](#grok-narrates-one-tool-and-calls-another-then-loops-on-it)
wants *a tool result that says it succeeded means it succeeded*, and
[Sticky tool arguments across turns](#sticky-tool-arguments-across-turns-grok) wants *re-derive image
arguments from the current utterance*. **Neither line has been written yet** — the mechanism is built, the
guardrails it exists for are still unwritten and unverified. Writing them is the next step, and the one
that decides whether it was worth building.

### Open

- **Nothing uses it.** No shipped `prompt.md` has a `{#llm}` block, so the feature is exercised only by
  its tests. Until a real guardrail lands, the load-time validation is the only thing standing between a
  typo'd branch and silence.
- **Whether the guardrails work at all is unmeasured.** Both source items are model-behaviour problems
  where the prompt fix is a *suspicion*; the containment (repeat guard, `MAX_TOOL_HOPS`) is what actually
  holds today. Adding a branch is cheap, so the risk is believing it fixed something it didn't.
- **Model-level granularity** (`claude-opus-5` vs `claude-sonnet-4-6`) is not expressible. Every observed
  case is LLM-level, so this is deliberate, not an oversight — the grammar leaves room for it.

### What the build changed about the plan

- **The parser lives in `agents.py`, not `director.py`.** The plan put it beside `_fill_injection`. But
  the load-time validation needs it and `director` imports `agents`, not the reverse — so the resolver
  sits with the agent-definition machinery (`prompt.md` is agent-owned data) and `director` imports it.
  `ROSTER` is imported lazily inside the validator, matching how `dynamics` is already handled, so the
  loader stays usable without pulling the LLM module.
- **Stray markers had to be an error too.** Not in the plan. Markers are line-anchored, so a mis-indented
  or inline `{#llm}` simply wouldn't match the block pattern — and would then be passed through to the
  model as literal text. Silence is the wrong failure for a prompt, so any marker not part of a
  well-formed block now fails the load.
- **Two shapes the plan didn't name**, both fatal: an empty branch marker (`{=}`), and a branch mixing a
  name with the remainder (`{=grok,*}`), which reads as though it means something and doesn't.

## Never built — designed but absent

**Personas.** `AgentDef.personas` is parsed and read by nothing; there is no `invoke_persona` tool. The
design: a persona is an agent-lite — a prompt + an LLM + read access to the injected context when it's
handed a turn — with **no tools**. It *participates* in an experience rather than running it.

Invoked **as a tool**, not by a runtime turn loop: the agent calls `invoke_persona(name, …)`, which runs
that persona and returns its in-character speech and/or intent as the tool result; the agent then
narrates it and realizes any world effects with its *own* toolset. That keeps the runtime dumb — **who
speaks when is prescribed by the agent's prompt**, turn-based or free-form or user-driven, not by engine
logic — and it is a clean privilege boundary: personas are sandboxed to speech + intent (they're
invoked, they don't invoke), so only the trusted, scoped agent mutates the world. Definition:
`{name, prompt | prompt_file, llm}`, predeclared by an agent or created at runtime (a DM inventing an
NPC mid-scene).

This is also the trigger that makes the Layer-2 tool gate *load-bearing* rather than defence-in-depth: a
persona path constructs tool calls outside one agent's offered set.

**Per-agent world spaces as a composed tree.** Today each agent's worlds are simply segregated by scope
and session, and the world doc is flat. The designed model is a **shared geometry base + per-world
view**, composed server-side into the flat doc that already broadcasts, so the client contract is
unchanged:

- **Shared space base** — written *only* by space capture: per surface `id`, `transform`,
  `components.surface`, a seeded default material, `meta`; plus the boundary and capture flags. One
  copy, shared by every world in every agent's space.
- **`space_view`** — broad presentation rules over the base, targeted by semantic / id / `all`: **hide**
  (the ceiling; or the whole space), **clip/transform geometry** (crop walls to 1 m, anchored at the
  floor). Non-destructive — the base stays 2.7 m tall; only the render changes.
- **`surface_overrides`** — per-surface specifics that win over `space_view` (`surfaceId → {material?,
  visible?, …}`).
- **`environment`** — sky, fog, passthrough/immersion mode, occlusion mode, `defaultSurfaceVisible`.
  Hiding the space's *render* is independent of occlusion and safety: boundary and occlusion geometry
  persist from the base even when nothing of the space is drawn.
- **Mounting** — a generated entity declares `mount: {surface: <id>, at: …}` and composition resolves its
  world pose from that surface's *current* transform, so re-capture carries it along. This generalizes
  "mounting resolves against planes": surfaces are the stable anchors, mounted content is expressed
  relative to them and re-resolved on every recompose. `place_image(on_surface=…)` becomes a mount.

Why this shape: **re-capture is free for every world** (overrides are keyed by stable surface id, which
already ships), **ownership is clean** (geometry ops only touch the base, style/content/env ops only
touch the active world — which is also why patch provenance could be dropped), and **switching is cheap
and non-destructive** (activate → recompose → one snapshot; walls stay put, everything else swaps).

Remaining work is implementation shape, not concept: the store refactor, patch-apply **routing**
(capture → base, agent → active world), and recomposition on switch/re-capture. Mechanics already
settled: defaults live in the base; undo is per-world (the base isn't user-undoable); orphan overrides
stay dormant so they re-apply if a surface returns; holes and cutouts are geometry and therefore base.

Worked examples: *planetarium* = `space_view: hide all` + `environment: {passthrough: off, sky: <image>}`
— the walls' geometry still exists but nothing of the space is drawn. *"Crop walls to 1 m, remove the
ceiling"* = `space_view: {clip_height: {walls: 1.0}, hide: [ceiling]}` — reality, and every other world,
untouched.

**Multi-server agents.** `Director.connect` raises unless the def resolves to **exactly one** registered
MCP server. The registry, `ServerRef`, and the launch path are all plural-shaped already; what's missing
is opening N stdio clients and merging their tool lists (with a name-collision rule).

**`"*"` as a server reference.** Accepted by the loader and by `agent_names` validation, but
`Director.connect` filters `agentdef.servers` to names *in* the registry, so a lone `"*"` resolves to
zero servers and raises. Decide whether `*` snapshots at load or dynamically includes servers added
mid-session (privilege creep), and reserve `*` / `any` / `god` as agent names so no agent can *be* a
wildcard.

## The shared-session model — the unbuilt half

Steps A–C of the shared-session plan shipped (one pointer, the enriched broadcast + `/state`, the agent
server and its follower). D–G did not.

**Pinning while held (P7).** While a space is occupied, the shared pointer should be *pinned* to it:
moves are legal only to a world **in the same space** or a **VOID/skybox** world (no surfaces to match).
A different real space's world is refused with a clear reason. Unheld, voice/CLI move freely. Today
`/worlds/switch` and `/scope/activate` are entirely unconstrained by occupancy, so a remote CLI user can
break a co-located headset's surface-match out from under them — *"remote can't blind local"* is stated
as a principle and not enforced. Tests: held + same-space ok; held + VOID ok; held + other-space refused;
unheld free.

The escape hatch already falls out of the design and works: with a **VOID** world live, headsets in
different rooms and a voice user can all co-inhabit it (every headset passes surface-match trivially,
nobody holds a space). *Outdoor agents are inherently multi-room; surface agents are inherently
single-room.*

**Three-tier access on every move (P10).** The design computes each present participant's tier —
**Editor** (owns the live world: see + edit + converse), **Viewer** (may occupy, not the owner: see +
converse), **Locked-out** (may not occupy: headset → passthrough, voice/CLI → rejected turns) — on every
pointer move, and emits per-participant access state. Today the *effects* exist piecemeal (the `/ws`
join gate, `_regate_clients`, `_apply_bumps`, `_owner_only_writes`) but there is no tier as a first-class
value, and nothing tells a client which tier it is in.

**Context-reflecting prompts (Step G).** The `context` event already carries `world`, `space`, `owner`
and they are folded into the client's ctx (`apply_context`) — but neither `prompt_from_context` nor
`status_segments` renders any of them, and there is no locked-out form. The designed prompt:

```
conjure:carol@living/cozy-cabin · builder · claude>     # editor/viewer
conjure:carol ⊘ bedroom (no access)>                    # locked-out
```

A background listener already prints out-of-band context notices, so the eventual-consistency half is
there; correctness comes from the server gate regardless, per P9.

**Privacy fallback precedence (Step F).** When a matched space's `last_world` is inaccessible to the
establisher (private to a third user), the deterministic precedence should be: (i) the establisher's
**own** last world in this space, else (ii) the **most-recent world tied to this space that they may
occupy**, else (iii) **mint** a fresh default tied to the space. *"Pick a random world" is rejected as
unprincipled.* Today only the degenerate MVP exists — recalled-if-reachable, else mint (or refuse for a
private space with nothing to join). (i)/(ii) need a space to remember an **ordered history of worlds
shown here** rather than a single `last_world` pointer — the one genuinely open design knob.

**Co-edit / consent.** Edit-ownership is owner-only. A future consent model could let a guest co-edit
another's world. Deliberately out of scope.

## Context and the transcript

**Summarization — what's left.** The rolling summary is built (`specs/agents.md` §5.4: fold the turns
that leave the `history_cap` window, opt-in by `{summary}`). Still open: **pinned turns** that are never
folded (the greeting, a pivotal decision — needs a way for the agent to mark one); a **per-model token
budget** instead of a turn count, shelved below; and a summary that grows past its 250-word instruction
over a very long session (a second-level roll-up — companion plan §17.1 idea 3).

**Backlog on join.** A connecting client is replayed the **whole** transcript. At some length that wants
a last-N bound, which affects what a late joiner sees.

**Past tool calls replayed as real tool calls (option 2 of three, 2026-12-21).** The model learns what a
turn did from a one-line text summary (`actions`). Plan
[`actions-out-of-voice`](../plans/actions-out-of-voice.md) moves that line out of the model's own voice.
This is the faithful version: replay each past call in the provider's native form, assistant
`tool_calls` plus `tool` results for OpenAI, `tool_use` / `tool_result` blocks for Anthropic,
`function_call` / `function_response` parts for Gemini. The model then sees its history exactly as it
made it, and nothing in its own replies looks like a call written as text.
- **What it costs.** The transcript stores the summary line, not the calls, so it would have to store
  each call's arguments and a bounded result. The history renderer becomes per-provider instead of one
  `_messages`. History gets longer, and the cap (`history_cap`) exists because a long history degrades
  tool use. Results would need to be clipped hard, or only the last N turns replayed in full.
- **When to do it.** Only if the plan's change still leaves models copying calls into text (its §5
  measures this), or if a model's reasoning visibly suffers from the one-line summary.

**The builder on Claude (option 3 of three, 2026-12-21).** The builder currently runs on gpt-4.1 (the
default `CONJURE_OPENAI_DIRECTOR_MODEL`). On the first splat-avatar run it wrote three tool calls as
text instead of making them, two in OpenAI's own internal syntax (`functions.play_clip …`,
`multi_tool_use.parallel …`). Claude, from Anthropic, doesn't do that. Switching is configuration, not
code: `llm claude` in any client, or the builder's `llms` priority. Two things block it:
- **The Anthropic account.** The log's last Anthropic call, 2026-11-03, failed on "credit balance is
  too low".
- **A comparison worth making first.** After the plan above lands, run the same session on both models
  and count the leaks and the "Done" without a tool call (see "Director claims a surface restyle is done
  without calling the tool" below), so the choice rests on numbers.

## Agent state

**Agent-wide state is built** (`scope: agent`, [specs/agents.md §7.4](../specs/agents.md)), per user per
agent. Still open from that design:

- **Deleting an agent** should delete its agent-wide state with it (decided in
  [`plans/companion.md`](../plans/companion.md) §14), after offering an export. Nothing deletes agents
  yet, so nothing to wire.
- **A budget for injected docs.** An agent-wide doc only grows; nothing caps what `inject` puts in the
  prompt. Deferred until a doc is big enough to matter — the companion's is a few hundred characters.
  The plan's shape: a per-doc `max_chars`, dropping the least important entries from the *view*, never
  from disk.
- **Guests in a shared session** write into the **owner's** agent-wide docs (scope is the session's).
  Right for the companion (one shared relationship, sessions private); per-person docs wait for a real
  shared-session agent that needs them.

**Undo for state edits.** `state_set` deliberately mirrors the world patch op shape
(`{op:"set", path:…, value:…}`) so it can inherit `world.py`'s inverse machinery: `_set_path` returns the
prior value at a path, so the inverse writes it back — "undo that" would walk back a game move exactly as
it walks back a world edit. Not wired: `StateStore.set` computes no inverse and there is no state
history. Near-free whenever undo grouping lands.

**Free-form docs are unvalidated by design.** A doc with no declared `schema` accepts anything (scratch
space). That's intended, but there is no way for an agent to *discover* which of its docs are validated
short of calling `state_schema` per doc.

**Seed drift.** A seed is copied once, at construction (`seeded: false → true`). If the agent's seed
changes afterwards, existing sessions keep the old copy — correct for the class/instance split, but
there is no migration or "reseed" path when an authored map genuinely gains a room.

## Constructor

**A richer step vocabulary.** `_build_generative_ops` handles exactly three tool names —
`generate_skybox_image`, `generate_grounded_skybox_image`, `set_skybox`. Everything else is silently
ignored (deliberately forward-compatible, but it means a constructor step can be a no-op with no
warning). The design target is that **any** of the agent's own tools can be a scripted step; that needs
the constructor to run against a real tool surface rather than a hand-written switch.

**Progress during construction.** A generative first world broadcasts one *"Setting up your new world…"*
notice and then goes quiet for tens of seconds. Per-step progress to agent clients was deferred.

**Named but deferred:** default visibility for a new session; an auto-title scheme (`"Adventure #3"` vs
LLM-derived from the first turn); an **LLM pin** (determinism for a game); entry rules (single/multi
player, guests).

## Persistence

**Undo/redo rides inverses we already compute.** `apply_patch` records an inverse for every op
(`world.py`), so undo is a cursor over that history plus a tool — not a new subsystem. The real work is
the two things around it:

- **Action grouping** — one director turn is one undoable unit, not N patches. Without this, "undo that"
  walks back a fragment of a turn.
- **Origin filtering** — never undo an automatic space re-capture, a re-anchor, or an embedding
  write-through. Patches already carry an `origin` (`"space"`, etc.), so the filter has something to key
  on.

MVP shape: session-level, in-memory, voice-accessible. This is also what unblocks state undo (see
*Agent state* above) and surface-styling undo (see
[`backlogs/worlds-surfaces.md`](./worlds-surfaces.md)) — one mechanism, three consumers.

**Durable versioning is a different shape.** Cross-restart history, named checkpoints and branching are
*snapshots*, not an inverse log, and are a separate later feature. Worth not conflating with undo: the
inverse log is cheap because it already exists; snapshots are a storage design.

**Copy-to-private is not built.** Public assets are referenced in place, which is safe against silent
mutation because the bytes are content-addressed ([`specs/agents.md §2.2`](../specs/agents.md)). It is
*not* safe against the entry being unpublished, or its curation drifting. Copy-to-private is the opt-in
guard: copy the (already immutable) bytes' catalog entry into your own scope to pin a stable,
self-curated version. Nothing implements it.

**Cross-machine federation.** The `public` share works on one machine because bytes are
content-addressed and global on that disk. Sharing across machines needs a transport, not a predicate.

## Sharing and identity

**A world belongs to exactly one session.** Sharing a world across sessions — a library world
instantiated into a session — is explicitly deferred.

**Sessions are keyed per `(user, agent)`.** Re-keying them by user, with the agent as just the current
driver, is a cleaner long-term model and a larger, separable change. Deliberately deferred, not decided.

**Promoting the world id to the reference identity.** Worlds have permanent `wld_…` ids and are
addressed by them internally, but the world-graph edges of a state doc would need them consistently.
Deferred until the graph lands.

**Capability-based LLM selection.** `llms` is an explicit allow-list plus priority order. Letting an
agent declare it *needs* vision or strong tool-use, and having the system pick a compatible LLM, is the
natural extension.

**Agent-to-agent delegation / sub-agents**, **concurrent multi-agent panels** (v1 is one active agent),
**hot-reload of defs**, and **degraded-mode behavior** when an allowed server won't start or an LLM has
no key are all named and unbuilt. The shell's modal overlay would generalize to a **stack** for
sub-agents; v1 is overlay + a single active pointer.

The **offload** case delegation was meant for (a specialist agent letting builder do its building) is
now covered by **visiting agents** instead (`agent builder visit`, [decision §35](../decisions.md),
[`specs/agents.md` §8.4a](../specs/agents.md)); delegation for that purpose was considered and
rejected there. Sub-agents remain open only for cases a visit can't serve.

## Shell rationalisation — names in front, ids underneath

**Status: shipped 2026-09-04** (planned 2026-09-03 with Daniel). All seven phases are built and the
specs carry the behaviour — [`specs/agents.md` §6.3–§6.6](../specs/agents.md) for the namespace and the
commands, [`specs/config.md` §3.1/§9](../specs/config.md) for `preferences` and the `set` tiers. What
stays here is the reasoning, the measurements, and the three things the build changed about the plan.

### What the build changed about the plan

- **Phase 3 needed no protocol addition**, and was briefly declined on the belief that it did. `cwd`
  never round-trips — it is per-connection server state, only ever sent out to render the prompt — so
  the id/name split is two fields on `Conn` and nothing on the wire.
- **`gc` lives in `namespace.py`, not beside `library.delete`.** Its keep-set spans the catalog AND
  every world on disk; `library` knows nothing of worlds or the users tree.
- **Assets keep their id in a displayed path.** The plan implied names everywhere, but a label is
  neither unique nor guaranteed, so a label-valued path prints something you cannot type back. Labels
  lead the name COLUMN instead, and a unique label resolves.
- **Two bugs were found by building it, not by reading**: `gc` read `USERS_DIR` while the repositories
  pointed elsewhere (so under test it scanned the developer's real home), and it offered `library.db`
  for deletion wherever the asset dir and data root coincide.

The storage model is already right: everything renameable carries a permanent id and a display name —
`wld_…`, `session-N`, `space-N`, an asset hash — and names are unique within their container, compared
slug-wise ([spec §6.5](../specs/agents.md)). So name→id resolution is *total*, and addressing by name is
fully available. It just isn't consistently used, and the ids leak into places a person has to read.

The goal, in one line: **store ids, show names.** An id-based `cwd` survives a rename of the session you
are standing in; a name-based one silently breaks. So the id stays canonical underneath and the shell
never shows one unless you ask.

### What is actually inconsistent

Three sibling nouns, three behaviours. `_admin_resolve` resolves a session reference to its id and
`_loc_path` renders that back (`server.py:2676`, `:2696`), while worlds and spaces keep whatever string
you typed. So `cd` into a session by title leaves the prompt reading `~/agents/builder/sessions/session-3`
— `Shell._cd` deliberately adopts the server's path (`shell.py:774`) — but `cd` into a space by name
stays a name.

`worlds` prints the space as an id: `_world_row` emits `space={env['space']}` (`server.py:2733`) and
`environment.space` holds the `space-N` id. It also never says *whose* space, which matters because it
can be another user's.

`sessions` prints a raw world id in some rows and a name in others. The shell renders
`world {s['active_world']}` (`shell.py:676`), and session meta's `active_world` is written as a **name**
by `/session/new` (`server.py:1911`) but as an **id** by `_ensure_session` (`server.py:358`) and by the
migration (`world.py:1117`). Nothing updates it on a world switch, so it is stale either way. The same
value feeds the "other users' public sessions" listing through `list_public_sessions`
(`world.py:601` → `shell.py:686`).

Asset rows are inverted — led by the id with the label in the detail (`server.py:2791`) — where every
other row leads with the name.

### The change the rest depends on: `label` is not `ref`

`_node`'s `label` is doing double duty as display text *and* addressable key. That is *why* the asset row
must lead with an id: `_leaf_row` matches on `r["label"] == loc.name` (`server.py:2834`) and the bulk
delete calls `library.delete(r["label"])` (`server.py:3022`). **Changing the asset row's display text
today silently breaks `delete assets`** — it would delete by human label and match nothing.

So every row gains both fields: `label` (what you read) and `ref` (what you type, what the server
addresses it by). The renderer only ever shows `label`; the server only ever addresses by `ref`. That one
split is what makes names-in-front safe everywhere, and it is also the hook globbing needs.

### Phases

**0 — extract `conjure/namespace.py`.** Move `_Loc`, `_admin_resolve`, `_loc_path`, `_node`, the `_*_row`
builders, `_children`, `_leaf_row`, `_fields` and `_admin_do_delete` out of `server.py:2537-3025`; the
three `/admin/*` routes stay behind and call in. This is the cleanest seam in a 4400-line file, it is the
one place the naming policy can be enforced rather than repeated, and four of the six phases below touch
it. It also starts the split this backlog already wants (see *Server decomposition*, below).

*The risk worth naming:* those functions read module globals (`worlds`, `sessions`, `spaces`, `library`,
`active_scope`, `active_sid`, `active_world`, `active_space`, `active_space_owner`) that `_init_state`
**rebinds**, so an import-time capture would go stale on the first re-init and a test would see the
previous run's repositories. The extraction must take a live view: `namespace.bind(get_repos, get_live)`
with two zero-argument callables reaching into `server`'s globals — no import cycle, no snapshot.

**1 — the `label`/`ref` split, and the bugs it uncovers.** `_node(label, kind, cells, *, ref=None,
active=False)`. Asset rows lead with `r["label"] or "(unlabelled)"` and carry `ref=r["id"]`. Fix
`server.py:3022` and `:2834` to key on the ref. Normalise `active_world` to hold the **id**, render the
name at display time via `worlds.name_of`, and update it on a world switch — with a read-time coercion
(`worlds.resolve`) rather than a disk migration, since existing metas hold a mix. `_world_row` shows the
space's display name, qualified by owner when it isn't yours.

**2 — structured cells, aligned columns.** `detail` is a server-composed free-text string, which is why
nothing lines up. Replace it with `columns: [str]` on the listing and `cells: [str]` per row; `_render_listing`
(`shell.py:1003`) pads each column and prints a header when there are two or more. The voice path is
untouched — it reads `label` only. `shell.py` is the sole consumer of `/admin/tree` (`ctl.py` does not
use it), so this is a contained protocol change.

```
~/agents/builder/assets
   name              type    vis      id
   Kitchen counter   image   public   a1b2c3
   (unlabelled)      model   private  778899

~/agents/builder/worlds
   name              entities  space
 * Meadow                  12  Living Room
   Kitchen sketch           3  Living Room
```

**3 — name-canonical display paths.** `_Loc` carries the resolved **id** for worlds and spaces too, not
just sessions (the comment at `server.py:2677` explaining why worlds store the name needs to go with it).
`/admin/{tree,show}` return both `path` (ids, canonical) and `display` (names). Every message that echoes
a path — `_dir`, `_show`, `_delete`, `_visibility`, `_rename` — uses `display`. Spec: §6.4.

**The cwd holds ids and displays names — and this costs no protocol change.** An earlier draft of this
plan said it needed one, wrongly. `cwd` never round-trips: it lives server-side on `Conn`
(`agent_server.py:52`, set from `shell.cwd` at `:415`) and is only *sent* to the client to render the
prompt (`agent_client.py:45` reads it; nothing writes it). So:

- `Conn` gains `cwd_display` beside `cwd`, both set together in the one place that already sets it
  (`:415`). `Shell` grows the matching property, filled by `_cd` from the server's `path`/`display` pair.
- The wire field is unchanged and carries the **display** string. `prompt_from_context`'s `~`
  substitution is prefix matching on `/{user}`, which works on either form. No new field, no client
  change, §8.1 untouched.
- **Relative paths need no new code.** `_admin_resolve` already accepts either form per segment —
  `_resolve_sid` takes an id *or* a title, `WorldDir.resolve` an id *or* a name — so an id-path cwd with
  a typed name appended resolves today.

Two things make it cheaper than it sounds. **At and above the agent level the two forms are identical**:
`default_cwd` is `/{user}/agents/{agent}`, and user and agent names *are* names — there are no ids at
that level. Anyone who never descends below their agent sees one string, not two. And the one new
failure is **cosmetic and self-healing**: a cached `cwd_display` goes stale if the session you are
standing in is renamed while you are idle, so the prompt shows the old name until your next command. A
wrong label is a display bug; the name-cwd's equivalent is a wrong *address*. Invalidation plumbing is
not worth it.

Rejected: keeping names and patching every connection's cwd on rename. That is pointer-fixup, which is
exactly what the id architecture exists to avoid — [§6.5](../specs/agents.md)'s own line is that a rename
"moves no file and strands nothing" — and it cannot touch the recycled-name case below, because the cwd
is already wrong before the new session is created.

**Fail safely when a cwd goes stale.** Whichever form the cwd holds, it can come to name something that
no longer exists — renamed, or deleted by another connection. The rule: **walk up until something
resolves, and say so once.** This is the idiom the codebase already uses for the same class of problem —
`_mru_first` walks a world pointer down past deleted entries, and `_boot_world` has its three rungs.

```
conjure:daniel.shell ~/…/sessions/Kitchen sketch> dir
"Kitchen sketch" is gone — moved you up to ~/agents/builder/sessions
   Porch          2 worlds · public
   Session 3      1 world · private
```

Two failures, not one, and only the first is fixed by walking up. If the cwd holds **names**, a stale
name can also be *re-used* — rename "Kitchen sketch" to "Porch", create a new "Kitchen sketch", and the
cwd now silently addresses a different session. It does not fail; it succeeds wrongly, which is the worse
outcome and undetectable without the id. If the cwd holds **ids**, that case cannot arise — which,
together with the near-zero cost above, is why ids win.

**4 — `disk [path]`.** CLI-only, the one place ids and filenames are legitimate: display path, id path,
on-disk path(s), size, mtime. A session resolves to its directory plus `session.json`,
`transcript.jsonl` and `state/`; a world to its `wld_*.json`; a space to `spaces/space-N.json`; a
container level to the directory. New `/admin/file` route over `Locator.files`.

An asset is not one file, so `disk` lists every piece of it. Measured against the live library
(2026-09-04, 118 rows): a generated image is a **`library.db` row plus a blob** under `assets/`, and a
poly.pizza model is a row, a blob, **and a `.json` sidecar** written beside it by the resolver
(`assets.py`) carrying title, attribution, licence and `source_url` — 25 of them on disk against 29 model
rows. Showing only "the file" would silently drop the licence provenance for every downloaded model.

```
conjure:daniel.shell ~> disk assets/a1b2c3
  name     Kitchen counter
  blob     ~/.local/share/conjure/assets/a1b2c3.png    412 KB · 2026-08-29 14:02
  row      ~/.local/share/conjure/library.db           assets.id = 'a1b2c3'
  source   cache://a1b2c3

conjure:daniel.shell ~> disk assets/1a3a2ce1
  name     Beagle
  blob     ~/.local/share/conjure/assets/1a3a2ce1.glb  1.2 MB · 2026-08-31 09:14
  sidecar  ~/.local/share/conjure/assets/1a3a2ce1.json licence CC-BY 3.0 · Poly by Google
  row      ~/.local/share/conjure/library.db           assets.id = '1a3a2ce1'
  source   cache://1a3a2ce1
```

The row is given as a key you can paste into `sqlite3`, not dumped column by column — the row's
*contents* are `show`'s job.

**Row and blob do drift apart, so `disk` reports what is actually there rather than what the row claims.**
Not in the direction first assumed: no row in the live library has a missing blob, and none has a NULL
`filename`. The drift runs the other way — 27 files with no row at all, totalling 436 MB, most of it
three 35 MB `.glb`s that look like figure-conversion output. `disk` doesn't fix that (it answers about a
path you name), but it is the reason its file lines carry real `stat` results and a `missing` marker
instead of a path composed from the row.

The row key is given in the form you can paste into `sqlite3`, not dumped column by column — the row's
*contents* are `show`'s job. The three commands divide cleanly: `dir` gives names, `show` gives what a
thing is, `disk` gives where its bytes are. (`show` currently prints a bare `filename` with no directory,
`server.py:2911`; that becomes redundant once `disk` exists.)

**5 — globs.** Last segment only, no recursive `**`, matched against the *display name* through the same
folded key `WorldDir.resolve` already uses, so `dir "kitchen*"` and `dir "Kitchen *"` agree. Matching
happens server-side in `namespace.py`, which holds the entries — shell-side globbing would cost a listing
round-trip per command. `dir`, `show`, `file` and `public`/`private` take a glob freely; `cd` takes one
only when it matches exactly one thing; `rename` refuses one outright.

`delete` needed a decision, because [§6.6](../specs/agents.md) justifies having no confirmation on the
grounds that `delete` "takes an explicit path" — and a glob voids that argument. **Settled: a glob delete
previews and deletes nothing unless you add `!`.** An explicit path keeps its one-shot property (which is
why the y/n prompt was dropped in the first place), and the new guard lands exactly on the new ambiguity.

```
conjure:daniel.shell ~/…/worlds> delete "sketch*"
3 worlds match — nothing deleted. Re-run with ! to confirm:
  Kitchen sketch · Porch sketch · Sketch 4
```

**6 — `set`.** Three tiers, because pretending otherwise is how a `set` command becomes a liar:

- **live** — `history_cap`, the director/image/skybox/caption models, `void_origin`, the `debug_*` and
  `force_*` test overrides. Effective next turn.
- **client** — `foveation`, `occlusion`, `pose_tau`, `geo_slice_ms`, `apply_tol_*`, `wall_*`, `reg_*`,
  `beam_*`, `bindings`. Baked into `index.html` at page load (`server.py:1447-1465`), so `set` stores the
  override and says *applies on the next headset load*. A live push over the world WS is the follow-up
  that would make in-headset A/B tuning by voice work; these are exactly the knobs you want to turn while
  wearing the thing.
- **boot** — `host`, `port`, `world_url`, `agent_url`, the roots and search paths, API keys, `stt`/`tts`,
  `embed_backend`. `set` refuses these **by name, with the reason**, rather than silently no-opping.

```
set                        every settable key: value, source, tier
set <key>                  one key: value, source, tier, what it does, its env var
set <key> <value>          override for this run
unset <key>                back to the resolved value
set <key> <value> --save   persist
```

Source is always shown — `default | env | settings.json | session` — and the reply always gives the env
line, so you can go the other way by hand:

```
conjure:daniel.shell ~> set foveation 0.3
foveation = 0.3   (was 0.0 · default)   applies on the next headset load
env:      CONJURE_FOVEATION=0.3
persist:  set foveation 0.3 --save   → settings.json
```

Two implementation notes. `server.py` mixes a module-global `settings` snapshot (`:394`) with live
`get_settings()` calls (`:4393`), so an override applied to one and not the other would take effect for
some readers and not others — one `config.apply_override(key, value)` writing both env and the process's
snapshot fixes it. And the shell runs in the **agent server** while the client knobs belong to the
**world server**, so `set` routes per key over a new `/admin/settings`; `history_cap` stays local.

`--save` writes to **`settings.json`, never `.env`**, under one new block:

```json
{ "data_dir": null, "…": null, "default_user": "daniel",
  "preferences": { "foveation": 0.3, "occlusion": "hands" } }
```

**Why not `.env`.** Nothing in `conjure/` writes it — `load_env` (`config.py:286`) is the whole
relationship, and it is read-only. `settings.json` already has both halves (`ensure_settings_file`
`:97`, `load_settings` `:72`, the latter deliberately returning `{}` on a broken file rather than
refusing to boot). Beyond the missing writer: a `.env` is line-oriented text with comments and human
ordering, so a machine editor either regenerates it and loses that or splices lines surgically; every
value in it is an untyped string, so `foveation=banana` is indistinguishable from `0.3` until `float()`
fails at boot; and it holds **every API key**, so pointing a writer at it puts credentials in the blast
radius of a bad save. JSON has the types, has the writer, and has no secrets in it.

**Why `preferences` and not `tuning` or `options`.** The block's contents are heterogeneous — tolerances
(`apply_tol_pos`) but also *choices* (`llm_model`), toggles (`debug_log`) and a control map (`bindings`).
`tuning` describes only the first kind and would invite a second block for the rest. `options` is true of
every key in the file including `data_dir`, so it fails to say why this one is nested. The real line is
that **top-level keys say where things live; the block says how the running system behaves** — which is
what `preferences` names, and it is the word [config §3.1](../specs/config.md) and the config backlog
already use for this category.

Precedence is unchanged — env still beats `settings.json` — which is the right way round: the
machine-managed file sits *below* the hand-authored one, so a saved value stays overridable by a one-off
`CONJURE_FOVEATION=0` and `--save` can never fight something you typed. Secrets are never settable and
never printed unmasked.

§3.1 still needs an edit: it currently assigns "tuning knobs" to `.env` explicitly, and these values are
moving regardless of what the block is called. Naming it `preferences` makes that a clarification rather
than a contradiction. This closes *Fold `.env` provider/model prefs into `settings.json`* and overlaps
*Config reload without a restart* in [the config backlog](./config.md).

*Implementation note:* `Settings` is a **frozen** dataclass (`config.py:293`), so `apply_override`
rebinds the module global via `dataclasses.replace` rather than mutating — the way `agent_server.py:716`
already does for `--history-cap`.

**7 — `gc`.** `delete` deliberately keeps an asset's bytes, so residue accumulates by design and nothing
ever reclaims it. Measured on the live install 2026-09-04: 170 files against 118 rows — **28 files
reclaimable, 436 MB**.

The classification, prototyped against the real data: a blob is **kept** if a catalog row references it
*or* any world doc places it, and is garbage only if neither does. The union is the load-bearing part —
the retention rule exists precisely because a placed entity can outlive its row, so rows alone are not a
safe keep-set. `server._referenced_asset_ids` (`server.py:1228`) already does the reference walk and is
deliberately schema-agnostic ("new reference sites are covered free"), so `gc` reuses it rather than
reinventing it. Scanning every `*.json` under `users/` rather than only `wld_*.json` costs nothing and
covers space and state docs if they ever gain references; today only world docs have any (16 ids, every
one of them also catalogued).

Sidecars follow their blob: a `<stem>.json` whose `<stem>.glb` survives is kept, one whose blob is gone
goes with it.

Same idiom as a glob delete — **reports by default, acts only on `!`**:

```
conjure:daniel.shell ~> gc
28 unreferenced files · 436 MB reclaimable · nothing deleted
  9a9513f44400fec2.glb   35 MB   2026-09-01
  b4727a461a252b6a.glb   35 MB   2026-09-01
  … 26 more
Re-run as  gc !  to delete them.
```

Two safety rules. Blobs are **global** while rows are scoped — `assets/` is one flat store shared across
users (`ASSET_CACHE`, `server.py:73`) — so `gc` unions references across *every* user's worlds, not just
the caller's, which makes it an operator action rather than a per-user one. And it is **conservative on
error**: a world doc that fails to parse aborts the run rather than counting as referencing nothing,
because the failure mode of the alternative is deleting a model currently placed in someone's world.

The engine belongs in `library.py` beside `delete`, with the shell command as one caller — `ctl` is the
equally natural home for a maintenance verb and should invoke the same function.

### Assets: what `delete` and `rename` actually do

Assets are the one noun addressed by id, so both verbs need stating rather than inferring.

**`rename` is a relabel**, and it is the only rename in the shell with **no uniqueness check**. Worlds,
sessions and spaces refuse a clashing name; asset labels are auto-generated by the caption backfill
(`captioner.py`, `assets_missing_caption`), so enforcing uniqueness there would fight the backfill. Two
assets may therefore share a label — which is exactly why the id stays the address. It routes through
`/update_asset` → `library.update`, which keeps FTS consistent (`library.py:203`), so a rename updates
search as well as display.

```
> rename a1b2c3 "Kitchen counter, morning light"
Renamed to "Kitchen counter, morning light".

> rename "Kitchen counter" "Counter, morning"
3 assets are called "Kitchen counter" — name one:
  a1b2c3  image · public · 2026-08-29
  d4e5f6  image · public · 2026-08-30
  778899  image · private · 2026-09-01
```

`(unlabelled)` is a display placeholder, never an address: an asset with no label is reached by id.

**`delete` removes the catalog entry, not the bytes.** `library.delete` (`library.py:455`) drops the row,
FTS entry, aliases, relations and vector, and **deliberately leaves the blob** — "regenerable, and may
still be referenced by a placed entity". That is correct behaviour and also the explanation for the 436 MB
of rowless files measured above: they are mostly accumulated `delete` residue, not corruption.

So the report has to say so. "Deleted asset X" on its own implies reclaimed disk that was never
reclaimed:

```
> delete "Kitchen counter, morning light"
Deleted asset "Kitchen counter, morning light" (image · a1b2c3) from the catalog.
Blob kept: assets/a1b2c3.png (412 KB) — it may still be placed in a world.

> delete "kitchen*"
4 assets match — nothing deleted. Re-run with ! to confirm:
  Kitchen counter · Kitchen sink · Kitchen window · Kitchen door
```

**An ambiguous label refuses; a glob confirms.** These are different situations and get different
answers. A glob is *intentionally* plural — you typed `*`, so being shown the set and confirming it with
`!` is right. An ambiguous label is *unintentionally* plural — you typed one name meaning one thing, so
offering to delete all three would be the wrong help. It refuses, deletes nothing, and hands back
commands you can run:

```
> delete "Animated Woman"
3 assets are called "Animated Woman" — nothing deleted. Name one:
  delete assets/97a4e8c5e93b5c4f.glb    model · public · 2026-06-22
  delete assets/a6522fe53d15de21.glb    model · public · 2026-06-22
  delete assets/a2212729826b718e.glb    model · public · 2026-09-03
Or all three:  delete "Animated Woman" !
```

That is a real case, not a hypothetical: the live library has four assets sharing one label, two more
labels at three each, and two at two. They cluster on exactly the **short** labels — "Animated Woman",
"Spaceship" — which are the ones anybody would type.

The existing scope gate is unchanged: `_admin_do_delete` checks the row's scope against the caller's user
before calling through, and `_asset_rows` only ever lists one agent's own assets, so ambiguity is always
within a single scope.

### What the live library says about asset display (measured 2026-09-04)

Three facts that shape phases 1, 2 and 4:

- **An asset id *is* its filename, extension included** — `04d8ea35984d3492.glb`, 20 chars
  (`server.py:1279` writes `filename=asset_id`). So `disk`'s blob line is `assets/<id>` directly, and a
  poly.pizza sidecar is `assets/<stem>.json`. No path composition needed.
- **Labels are prompt-derived and can be paragraph-length**: min 3 chars, mean 59, **max 611**. Only 45
  of 118 are 30 characters or under. So the label column in `dir` must be **truncated to a fixed width**
  with the full text left to `show` — an untruncated label column would blow out any terminal. It also
  means label-*addressing* is a convenience for the short ones, never the primary route; the id stays the
  address for good reason.
- **Every asset currently has a label** (0 of 118 are empty), so the `(unlabelled)` placeholder is not
  reachable today. It still needs to exist for the window between an asset arriving and the caption
  backfill reaching it.

### Test surface

`tests/test_shell.py` (76 tests) and the `/admin/*` block of `tests/test_server.py` (315) take the weight;
`test_agent_server.py` (36) and `test_agent_client.py` (15) cover the `cwd_display` protocol addition,
`test_cli_repl.py` (27) the prompt, `test_config_paths.py` (23) the `tuning` block and precedence. Phase 1
wants a regression test that `delete assets` actually empties the scope — the current pass is an accident
of `label` holding the id.

### Settled (2026-09-04, with Daniel)

- **Glob deletes preview unless you add `!`** (phase 5).
- **`--save` writes a `preferences` block in `settings.json`**, not `.env` (phase 6). The name and the
  reasoning are above; §3.1 gains a clarification.
- **`show` keeps ids, below the human fields**; `file` adds disk paths on top of that, so nothing you
  rely on while debugging disappears behind a second command.
- **Client-tier `set` stores the override and says "applies on the next headset load"**; a live push over
  the world WS is a follow-up, not part of this.
- **`dir` hides the `ref` column everywhere except assets**, where the id *is* the address; `dir -l`
  adds it back. No persistent toggle whose state you have to remember.
- **The command is `disk`, not `file`.**
- **The cwd holds ids and displays names** (phase 3), settled once it turned out to need no protocol
  change. A stale display is accepted as cosmetic.
- **A stale cwd walks up to the nearest surviving ancestor and says so** rather than erroring.
- **`set` is CLI-only.** Voice deferred — reads are plainly speakable and writes were workable under
  constraints (allowlisted spoken keys, declared ranges, a spoken read-back, no `--save`), but none of
  that is worth carrying in the first cut. The `SETTABLE` table should still leave room for a `spoken`
  field so adding it later is a data change, not a redesign.

### Open

None. The plan is aligned and ready to implement.

## Shell — listings: dates and order

**Raised while testing the rationalisation, 2026-09-04.** A listing has no dates and no order but one.

`dir` sorts however the underlying store enumerates — worlds and spaces by name, sessions by id, assets
by the catalog's most-recently-used. That is fine until you are looking for *the one from Tuesday*, which
is how you look for an asset far more often than by name: labels are auto-generated, frequently
duplicated, and up to 611 characters, so the name column is the least identifying thing in an asset row.

The catalog already carries what is needed — `created_at`, `last_used`, `use_count` — and `disk` already
reports a real mtime per file, so this is display and ordering rather than new bookkeeping.

The shape when it happens:

- **A date column**, at least for assets, where it identifies better than the label does. `created_at`
  is probably the honest default; `last_used` answers a different question and both are on the row.
- **`dir --sort <field>`** (name · date · size · kind), and `-r` to reverse. Sorting server-side keeps it
  consistent with paging if a listing ever grows one, and `namespace.COLUMNS` already names the columns
  a listing has, so the sortable set can be read off it rather than declared twice.
- **Whether every listing gets dates or only assets.** A world and a session have real mtimes too, and
  "which session was I in last week" is a question people ask. The cost is a `stat` per row, which is
  what `disk` already pays for one entry.

Not started. `columns()` renders whatever cells it is handed, so the renderer needs nothing.

## Shell

**World ops as commands.** `reset` / `save` / `load` were named as shell verbs and never added; today
they are agent tools or nothing.

**Shared prompt includes.** The world-ownership framing is duplicated by copy between `builder` and
`outdoor` prompts. Factor a shared include when it earns its keep.

**`exit` with no active agent.** The design says `exit` from a shell opened before any agent was chosen
should prompt to pick one. In practice there is always an agent (the server opens one at boot), so the
branch has never been needed.

**Per-tool argument limits.** A flat tool allow-list is the current granularity. Whether an agent should
be able to call `generate_image` *only for skybox use* — argument-level scoping — is open; flat list
first.

## Server decomposition

Splitting the monolithic world MCP server (world-edit / asset-search / space-query) is what would make
per-server scoping meaningful — today every agent references the one `world` server and scoping bites
only at the tool level. The registry already supports it (`{"assets": {…}}` was sketched); it needs the
multi-server launch above, and a decision on where the seam falls.

Server **processes** are intended to be session-scoped and shared, with each agent getting a *filtered
client view* rather than its own process. Today each agent switch spawns and tears down its own MCP
subprocess.

## Security posture

The standing posture is **identity only, no security**: usernames are trusted, anyone can claim any
name, and a missing `X-Conjure-User` header is treated as the owner. That is deliberate and documented
for a friendly, co-located deployment. Consequences worth naming before it changes:

- A direct raw HTTP client to the world server bypasses the MCP capability gate entirely — it is out of
  scope by the same posture, and a `server.py`-level check only becomes meaningful if the trust model
  gains auth.
- **Trust boundary for agent defs:** loading an agent JSON grants whatever it lists. Agent defs are
  *trusted config* — don't load them from untrusted sources.
- **Secrets stay out of agent defs** (keys live in env / the roster), which is what makes a def
  shareable and version-controllable.

## `viewer://current`

Relative placement — "a few metres in front of me", "to my left", "behind me" — works today through the
`view_relative` **tool**, which resolves against the live head pose that presence reports
(`server.gaze`, keyed by `X-Conjure-User`, preferring the plane-relative head anchor over the raw
presence pose). What doesn't exist is the *prefetched* form: a `viewer://current` context resource
(position + yaw, injected each turn) so the agent can resolve "in front of me" without a round-trip, the
same way `space://current` removed the `query_space` hop. A `near="me"` tool argument is the other half of
the same idea.

## Record / replay

Because the transcript is append-only and world change is patch-sourced, a session should be replayable.
Nothing records the world event log alongside the dialog today, so this is unrealized. See the matching
item in [`backlogs/dynamics.md`](./dynamics.md) — tiers A and B are procedural and event-sourced, so the
module half is replayable from `(seed, clock, event log)` for near-free.

---

## Harvested from the old flat `docs/backlog.md` (2026-08-26)

*Items filed against this subsystem before the per-area backlogs existed. Status lines
and dates are as originally written; none has been re-verified against today's code.*

## Director reports success after an explicit tool failure

**Status:** open · noticed 2026-08-28 · **model behaviour** · same family as the couch below, but
sharper: there the tool was never called, here it was called and plainly failed.

**Observed.** An image request was refused by the provider's content policy — the tool result began
`Couldn't generate image:` and named the refusal. Six seconds later the director told the user the
image existed and offered to hang it. It then made three more attempts (one naming a generator that
does not exist, one hitting a capability our mediation had *just* explained in the previous result),
each failing, each reported as a success, and finally narrated the picture as though it were in the
room.

So the model is not reading tool results as outcomes at all in this mode — it is answering the *user's
request* and treating the tool round trip as decoration. That also explains the couch below, where the
tool was skipped entirely: same posture, different point of failure.

**Contained on our side (2026-08-28):** the provider dump was 400 characters of raw SDK JSON, which
buries the one actionable word and reads like a transient error. `_reason()` now reduces a content
refusal to one sentence that names the cause and says explicitly that rewording the same subject will
be refused again — removing the invitation to retry. That does nothing about the false report itself.

**The fix is a prompt guardrail**, and it is the same sentence the couch item asks for: *never state
that something was done unless a tool call this turn returned success; if a result begins "Couldn't",
say what failed.* It belongs in the shared prompt material rather than in one agent's file, which is
the open question — we have no mechanism for prompt text every agent inherits. Worth considering
alongside it: a **result-shape convention** the guardrail can name, since `Couldn't …` / `error:` /
`No …` are currently three different failure shapes a model has to recognise.

**Related capability note, not a bug:** the only transparency-capable generator in the roster is
OpenAI, and OpenAI's content policy is the strictest of the three. Any agent whose subject matter
OpenAI refuses therefore cannot use transparency at all — the other generators have no alpha channel.
`select_generator` cannot know this in advance (policy is enforced at generation time, per prompt), so
the combination fails at the provider rather than at mediation.

## Director claims a surface restyle is done without calling the tool ("the couch")

**Status:** open · noticed 2026-06-26 · **CONFIRMED hallucination** (repro'd both ways)

**Confirmation (clean session, same couch):** "surface 41 green" → director called `show_surface(real_couch_41)`
then `style_surface(real_couch_41, green)` → `Styled 1 surface(s)` → couch turned green. Same surface,
same world — works when the tool is actually called. So the failing turn was purely the director
emitting "Done" without calling `style_surface`. Likely contributing factor: the failing turn was in a
DEGRADED-tracking session with the every-2s re-ingest flood (noisy context); the successful one was a
clean restart with no flood. So the prompt guardrail is the fix; reducing context noise may also help.

**Symptom:** "Make the couch green" → director replies "Done — the couch is now green!" but nothing
changes. Reported as couch-specific and reproducible; other surfaces (tables, walls) restyle fine.

**Evidence (decisive):** the saved world `new-room` (rev 273) shows the 4 tables `color=blue
visible=True` (styled) but `real_couch_41` still `color=#888 visible=None` — **never touched**. The log
for that turn has **no `style_surface` tool call and no `material.color` patch** — just the final
"Done". So the director hallucinated completion without calling the tool.

**Not a surface bug:** matching (`target="couch"` → semantic match), material defaults (couch = normal
opaque panel; only doors/windows are special), and recapture (updates in place, preserves style) treat
the couch *identically* to the tables that worked. If `style_surface(target="couch")` had run it would
have worked. No couch-specific code path exists — this is LLM behavior (assert-done-without-acting),
same class as the re-query papercut.

**Possible trigger (unconfirmed):** an unstyled surface shows in the director's space summary as
`visible=False` (styled ones flip to `visible=True`), so the model may treat the couch as "not active"
and skip to a confirmation.

**Proposed fix:** (1) prompt guardrail — never report a change as done unless a tool was actually
called this turn; (2) clarify that every real surface, **including furniture (couch/shelf/table)**, is
a valid `style_surface` target. Both are soft (prompt-level).

**To confirm on repro (the user will retry in a fresh world):** watch the log on "make the couch X" —
- **no `style_surface` call** → confirmed hallucination → the prompt guardrail is the fix;
- **`style_surface(target="couch")` fires but the couch still doesn't change** → flips to a CLIENT
  rendering bug (couch `material.color` not applied), a different investigation.

**Side note:** the same log shows the space re-ingesting all ~45 surfaces every ~2s continuously — heavy
and noisy (recapture never touches `material.color`, so not the couch cause); may be amplified by the
shared-space layer in the multi-world code. Worth watching.

## Grok narrates one tool and calls another, then loops on it

**Status:** contained 2026-08-28 · noticed 2026-08-28 (a user agent running Grok) · **model behaviour, not ours**

**Symptom:** "Annotations and Surface Edges" → the director said *"show_annotations with on is true"* and
called `show_edges({"on": true})`. Then said and did exactly the same thing again. Forty-plus times, one
patch broadcast per hop, until the server was killed by hand.

Two distinct model failures in one turn, worth separating:

1. **The spoken text names a different tool than the call.** It had already called
   `show_annotations({"on": true})` correctly one hop earlier, so it *can*; it then narrated that call
   while emitting a different one. This is raw tool-name confusion, and it is what made the log look
   like `show_annotations` was the thing looping when it never ran again.
2. **It never converged.** Every `Surface edges on.` result was answered with the identical call.

**What was fixed:** the *containment*, not the cause — the turn is now bounded twice over
([specs/agents.md §5.6](../specs/agents.md)): the repeat guard refuses the third identical call without
executing it, and `MAX_TOOL_HOPS` ends the turn audibly. A stuck model can no longer take the server
with it, and the client stops seeing patch churn.

**Phrasing tightened (2026-08-28):** four tool results were verbless headlines — `"Surface edges on."`,
`"Surface annotations on."`, `"Immersion set to ar."`, `"Reset to an empty holodeck…"` — which is
imperative-shaped English. A result a model can read as *an instruction to do the thing* is one it can
satisfy by calling the tool again. They now report state (`"Surface edges are now on."`), matching the
`is now` pattern the visibility tools already used. **This is a suspected contributor, not a proven
cause** — the log shows one hop (06:36:39) where both tools ran and both succeeded, and it kept looping
anyway, which points at plain pattern lock-in rather than any misreading. The phrasing costs nothing
either way; the guards are what actually contain it.

**What is still open:** why Grok does this at all. Same family as the "couch" hallucination and the
re-query papercut above — assert-one-thing-do-another — and the same soft fix probably applies (a prompt
guardrail: *a tool result that says it succeeded means it succeeded; do not call it again*). Worth
checking whether it correlates with the two failed `generate_image` calls immediately before it, since a
model that has just been refused twice may be in a retry mood. Grok is the only model observed doing it;
the guard is provider-neutral regardless.

## A tool turn can speak twice — the ack and the reply say the same thing

**Status:** shelved 2026-08-28 · **CONFIRMED** (mechanism traced end to end; fix deferred, four options below)

**Symptom:** on a turn that runs a tool, the user hears two complete replies a few seconds apart, saying
substantially the same thing in slightly different words.

**Mechanism — ours, not the model's.** A turn emits text at *every* hop. Hop 1 produces text alongside
the tool call and goes out `final=False`; hop 2 produces the closing text `final=True`. `Director.emit`
forwards both to `on_text`; `agent_server.py` broadcasts them as `assistant_delta` and
`assistant_final`; `voice.py` speaks **both** — there is no filter between them.

That is by design: the first is meant to be an **acknowledgement** ("On it") so the user isn't left in
silence while a slow tool runs. The design assumes the model writes a short ack there. Some models
instead write a complete, past-tense answer *before* doing the work, and then a second complete answer
after — so the "ack" and the "reply" are the same sentence twice.

**Evidence (34 turns, 2026-08-27→28):**

| | doubled |
|---|---|
| turns that ran a tool (17) | 4 |
| turns that ran no tool (17) | **0** |

No counterexamples: the extra utterance appears only where there is a tool call for it to precede, and
only sometimes within those, because the model only sometimes emits text alongside the call. The two log
lines are written by *different* code paths (the non-final branch of `emit`, and `_handle` after
`run_turn` returns), so the log distinguishes two events rather than one seen twice.

**The ack was not buying anything in the observed turns.** Measured: request → first text 18s and 6s;
first text → tool call **0s** in both. The model had already finished thinking, so the ack covered no
latency at all, and the tool it preceded (`style_surface`) takes milliseconds. An ack only earns its
place ahead of a genuinely slow tool — image and skybox generation run ~8s.

**Two side-effects, independent of whether the duplication is audible:**
- The pre-tool text **asserts completion before the tool has run**. Same family as the couch
  hallucination above; harmless when the call then succeeds, but the user has already been told it
  worked if it doesn't.
- Only the final reply enters the transcript. The user hears two utterances; the record keeps one, so
  the transcript under-reports what was said.

**Options, roughly in order of confidence:**
1. **Gate the ack on the tool's expected duration** — speak pre-tool text only ahead of known-slow tools
   (image/skybox generation). Puts the ack where its value actually is; needs no model cooperation.
2. **Near-duplicate suppression in the speech stage.** `speech.py` already exists as the per-connection
   "what the model wrote vs. what should be said" filter. Needs a similarity threshold — a judgement call.
3. **Length gate** — an ack is short, an answer is not. Crude, one line, provider-independent.
4. **Prompt guardrail** — don't describe a change as done before calling the tool. Also addresses the
   assert-before-acting hazard, but it is soft and lives in each agent's own prompt.

**Not yet established:** whether this is what a user reporting "it repeats itself" is actually reacting
to — the phrase lock-in below is present in the same transcripts and fits the same description. And the
trace stops at `bridge.speak()`; TTS was not observed rendering both.

## Replies converge on a repeated phrase as a session runs

**Status:** open · noticed 2026-08-28 · **model behaviour**

Late in a long session, successive replies increasingly end on the same clause, cosmetically reworded
each time — four consecutive replies across two turns closed on the same beat. The history the model
sees is a trimmed tail; once that tail is saturated with a pattern, the most probable continuation is
another instance of it, which then saturates it further.

Self-reinforcing, so it worsens with session length, and it is the most likely sustainer of the tool
loop above (which continued even after a hop where every requested tool ran and succeeded). Nothing in
our code causes it. Levers are prompt-side, or context-side: the trim currently keeps the most recent
turns, which is exactly the window most contaminated once lock-in starts. Worth considering whether the
trim should preserve diversity rather than pure recency.

## Sticky tool arguments across turns (Grok)

**Status:** open · noticed 2026-08-28

Asked for a transparent-background image "using Gemini", the director correctly passed
`transparent: true, generator: "Gemini"` — a combination our mediation refuses, since Gemini has no
alpha. The user then asked again **without mentioning transparency**, and the model sent
`transparent: true` a second time, so it failed identically. It had carried the argument from the
previous turn rather than deriving it from what was asked.

The refusal text now names both ways out by name (*"Use Chat for transparency. Or drop transparent to
keep Gemini."*) instead of the old *"omit the generator or pick one that can"*, which the model never
acted on — it dropped the request entirely and changed the subject. Whether a more actionable error is
enough to break the stickiness is unverified; if not, the next lever is a prompt line telling the
director to re-derive image arguments from the current utterance.

## Director re-queries for ids it already has in context

**Status:** open · noticed 2026-06-25 during live director testing

**Symptom:** the director re-runs `query_assets`/`search_library` for data it retrieved a turn or two
earlier and still has in context. Live: it listed the 3 transparent images *with ids*, then on "place
them left to right" announced "let me look those up properly first!" and ran the identical query again
to get ids it already had. Cheap and correct (fast local SQL, right result) — a papercut, not a defect.

**Cause:** the reuse nudge exists in the prompt ("REUSE ids you already retrieved; don't re-run
query_assets for something you just listed") but doesn't hold reliably. Two reasons: (1) it's one
clause buried in a single ~600-word run-on paragraph, so it gets diluted; (2) the model defaults to
"verify before acting" — describing felt low-stakes, *placing* felt like a commit, so it re-confirmed.
Suppressing a cheap idempotent re-lookup is inherently soft for a prompt nudge.

**Options:** (a) leave it — cheap and correct; (b) hoist the reuse rule into a prominent standalone
line — low risk, diminishing returns (the nudge already exists once); (c) **restructure the whole
builder prompt** from one wall-of-text paragraph into scannable sections / a "Rules" block — the real
fix, since right now every behavioral rule competes inside one paragraph. (c) is behavioral (can't be
unit-tested) and risks nudging other behaviors, so it needs a live test pass.

**Lean:** (c) is the high-leverage move if these "nudge didn't stick" papercuts keep recurring;
otherwise (a) is defensible.

## Voice barge-in (shared-session C3b, shelved)

**What:** interrupt the director mid-turn by talking over it — VAD detects the user speaking while TTS
is playing → cancel the in-flight turn and take the new utterance.

**Why shelved:** voice landed as a thin WebSocket client (C3a) with mute-while-speaking; barge-in is a
UX polish, not required for the shared-conversation goal.

**Server half built 2026-10-18** (specs/agents.md §8.1): `interrupt` cancels the sender's in-flight
task, releases the floor, announces it, and still fires one `turn_done`. The headset voice link sends it
on push-to-talk-while-speaking (specs/voice.md §11) — a deliberate gesture, which needs no echo
handling. The VAD-driven form below still waits on the echo measurement (spike 1 there).

**Proposed fix (as designed):** the WebSocket protocol already reserves a `{type:"interrupt"}` client→server message.
Wiring it: (1) the agent server must run each turn as a **cancellable task** (not awaited inline in the
connection's receive loop) so the loop stays responsive mid-turn; on `interrupt`, cancel that task, emit
`interrupted`+`turn_done`, release the floor. (2) voice: turn OFF mute-while-speaking (or gate it), and on
VAD-during-TTS send `{type:"interrupt"}` + stop local TTS. Needs echo handling (earbuds today) so the
bot's own voice doesn't self-interrupt.

**Open decision:** does an interrupt discard the partial turn's world edits, or keep them? (Probably keep
what already applied; just stop further tool calls.)

## Per-model token budget for history trim (shelved)

**What:** replace the director's fixed **turn-count** history cap (`settings.history_cap`, default 40 —
bounds the LLM's view of the transcript in `Director._recent_history`) with a **token budget derived
from each LLM's context window**, so the trim adapts across models (Claude, Gemini, grok, gpt-*).

**Why shelved:** the 40-turn cap already fixed the real problem (a bloated session made the director
skip tool calls). Turn-count is predictable and enough for now; the token version is a refinement.

**Key insight (don't lose this):** the binding constraint was **quality, not the window** — the model
had plenty of context left and still degraded. So the trim length is a **reliability** knob, NOT a
"fill the window" one; a bigger window is not a reason to keep more history. Size to the degradation
knee, clamp by the window only on small models:
`trim_budget = min(quality_budget, context_window × safety_frac − reserved)`.

**Proposed fix:**
- Add a static `context_window` (public, known metadata) to each roster adapter; conservative default
  (~128k) for unknowns. (Provider APIs don't expose it reliably → curated map.)
- `reserved` = system prompt (incl. the injected space+world context) + tool schemas + current turn +
  response headroom (`max_tokens`); roughly constant since the injected context is bounded.
- `_recent_history` keeps the most-recent turns whose cumulative token estimate ≤ available; `chars/4`
  is plenty for trimming (no exact tokenizer needed).
- The `quality_budget` stays the PRIMARY limit and is tuned **empirically** (watch the `[bcast]`/`[tool]`
  trace as history grows — the window doesn't tell you the degradation knee). Optional per-model overrides.

**Safe here specifically:** `world://current` + `space://current` are re-injected fresh every turn, so
trimming old chat loses only conversational continuity, never scene knowledge — aggressive trimming is
safe, and summarizing dropped turns is optional (narrative continuity only).

**Open decision:** pure trim vs. rolling summarization of dropped turns; and whether the `quality_budget`
is one shared cap or per-model (tuned by observation).

---

## Participants — deferred grants and growth

From [`plans/participants.md`](../plans/participants.md) (decision #36). Guest and collaborator are being
built first. The rest waits, roughly in this order; observer and the agent level are deliberately last.

- **A voice of its own**: per-participant TTS voice. Streaming adapters matter here
  ([`investigations/voice-latency.md`](../investigations/voice-latency.md)).
- **A group mode**: the agent hears every line and chimes in when it has something useful, instead of
  only when addressed. It's appealing for a game master, but it needs the agent to reliably stay quiet
  otherwise, which models are poor at. Gate it per agent (`session.group: true`), and measure how often it
  wrongly answers or acts before making it a default anywhere.
- **A world MCP session per participant**, so a collaborator grant isn't limited to the live agent's
  tools.
- **Other runtimes** (a scripted mind) passing the same participant tests, and a non-Claude CLI joining.
- **Non-loopback participants**: per-participant tokens.
- **The Director as a participant**: the agent runtime talking to the world only through this interface,
  which would let the companion runtime move to its own private project.
- **Vision from the headset**: an opt-in "show Claude this" frame from the headset's virtual layer. The
  passthrough camera isn't exposed to the page.

### Far back — not prioritised

- **The observer level** as a grant: perceive without speaking. Its body and sight (the headless client,
  the orb, `move`, `look_at`, `look` view and map) were pulled forward and built 2026-12-08
  (specs/agents.md §8.7). Still open there: `move` onto a surface by number, a view from a person's eyes
  ("what does Daniel see"), and the client's first-connection side effects for a body in a space someone
  is holding.
- **Avatars a participant designs.**
  - Built from primitives, a library model, or later a rigged figure.
  - Stored with the participant's user, never in a world.
  - Rules:
    - a size cap of about 1.5 m;
    - it may not overlap a person's head;
    - a name label it can't remove;
    - anyone present may hide it, and the owner may reset it;
    - the public-world publish rule;
    - polygon and texture budgets.
  - The default is a glowing orb with the name label.
- **The agent level's growth.** The first cut (`External`, specs/agents.md §8.6) stays as built, a
  debugging tool. Later:
  - make it an explicit grant with two yeses (the agent's `llms` names `External`, and the owner grants
    it), instead of `llm external` alone;
  - give its turns their own events in the participant's inbox.

### Found in the first live inhabit session (2026-12-16)

- **The body sees a different real-surface height from the headset.** Claude Code built a table top on the
  stored geometry of `real_table_79` (`spaces/space-1.json`: centre y 0.121, extent 1.24 × 0.60). In the
  body's view it sat exactly on the table's wireframe outline. Daniel, in the headset, saw it *below* the
  outline, and slightly off in size. The headset was running with today's floor-height fix, so it most likely
  draws real surfaces from its live registration, while the body (a headless client with no XR) draws the
  stored transforms. Until the two agree, a participant can't match virtual objects to real furniture by
  looking. Fix: give the body the same frame the headset uses (or report the offset to the participant).
- **The world's y=0 is not the real floor.** Real floors are at y ≈ −0.37 (living room), −0.27 (kitchen) and
  −0.34 (bedroom), yet `place_asset` auto-sits on y=0 and the craft notes say "the floor is y=0". Everything
  placed first floated about 37 cm until it was moved down by hand. Floors also differ by about 10 cm between
  rooms. Either align the frame so the floor is 0, or tell participants the floor height per room in the
  live context.
- **`look(what="tools")` is 68 KB.** It returns every schema with the full transcript. One tool's schema at
  a time (`look(what="tools", name=…)`) would save a large chunk of context per session.
- **`--agent claude` silently lost to the world server's live agent.** When the agent server starts before
  the world server, it opens `builder` and "adopts the live agent" when the world server arrives, overriding
  the explicit `--agent`. An explicit flag should win, or at least be logged when it doesn't.
- **The library has no Japanese models.** `place_asset` matched "Ceiling Light" for an andon lantern, a
  pedestal table for a chabudai, and a 0-triangle "Tree" for a bonsai. That 0-tris asset should be flagged or
  pruned.
