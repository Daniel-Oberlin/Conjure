# Conjure

A voice-driven **holodeck**: describe a scene aloud and an LLM builds an interactive WebXR world
you experience on a Meta Quest 3. Speak, and a real-time agent fills the space around you —
placing objects, summoning real 3D models, generating and editing art, and wrapping you in
generated environments.

> **Design docs live in [`docs/`](./docs/).** Start with [vision](./docs/vision.md), then
> [vision](./docs/vision.md), [architecture](./docs/architecture.md), and the [roadmap](./docs/roadmap.md).

## What works today

You stand in a holodeck (black void, 1 m white grid) and talk. Conjure can:

- **Build** — primitives, and real CC-licensed **3D models** pulled from the web ([Poly Pizza]),
  auto-scaled to real-world size and placed on the floor; move / rotate / resize by voice.
- **Create art** — **AI-generated** paintings, posters, and photos hung as framed images;
  **edit them conversationally** in place ("make the dragon breathe fire") and **outpaint** them
  wider. Image *procurement* is decoupled from *placement* — it makes/fetches an image
  (Gemini or OpenAI, picked by capability — e.g. transparency → OpenAI) and then hangs it.
- **Set the scene** — generate a high-res 360° **skybox** that wraps the whole environment, or
  turn any in-world image into the surrounding sky. Then reach out and adjust it: grab the floor and
  drag to turn the sky or scale it around you, or to slide a whole outdoor world into place.
- **Talk to more than one AI** — a roster of named LLMs (Claude + Gemini + "Chat"/OpenAI + Grok) shares
  one conversation; switch mid-stream with a shell command (`llm gemini`, or spoken "conjure talk to
  gemini") and the newly-active LLM picks up the whole conversation seamlessly. Switching is
  deterministic and never inferred from what you said, so "put a shell on the table" stays a request.
- **Feel real-time** — a brief spoken acknowledgement ("on it") the instant you ask.

Everything is live: edits broadcast over a WebSocket to every connected headset. Models for
speech run locally; only the reasoning/generation models are cloud.

Implemented phases (see [roadmap](./docs/roadmap.md)): **0** world doc + patch protocol + A-Frame
client · **1** world-editing MCP tools · **2** voice loop · **3** assets · **4** image generation +
editing + skybox.

**In progress — Phase 5: your real space (AR).** Bring the real world in as editable geometry: see your
space, restyle and texture its walls, mount content on real surfaces by semantic label, slide along a
passthrough↔virtual immersion spectrum (or hide it for full VR), and keep models inside the real bounds.

Shipped: space capture with stable surface ids, corner-joining and wall sealing, real door/window
cutouts, upright mounted art, per-world surface styling over one shared space record, geolocation +
surface-match space selection with an admission gate, presence avatars, and a local-first render that
keeps the capture off the frame budget. Not built: the progressive mesh tier and director-authored
replacement geometry.

Specs: [spaces](./docs/specs/spaces.md) (the record) ·
[spaces-geometry](./docs/specs/spaces-geometry.md) (where a surface is) ·
[worlds-surfaces](./docs/specs/worlds-surfaces.md) (how a world styles it).

## How it fits together

```
 voice  ┌───────────┐  WS   ┌──────────────┐  MCP  ┌──────────────┐  WebSocket  ┌──────────────┐
 ◀────▶ │  PipeCat  │ ◀───▶ │ Agent server │ ◀───▶ │ World server │ ◀─────────▶ │ A-Frame      │  Quest 3
 (mic/  │ ears+mouth│       │ shell+agent  │       │ (FastAPI):   │  (patches)  │ WebXR client │  (or any
  spkr) └───────────┘       │ + transcript │       │ world + MCP  │             │              │   browser)
        ┌───────────┐  WS   │              │       │ + assets/gen │             └──────────────┘
        │    CLI    │ ◀───▶ └──────┬───────┘       └──────┬───────┘
        └───────────┘              └──────────────────────┤ follows the live world/session over /ws
                                    Poly Pizza (models) · Gemini/OpenAI (images) · local Whisper/Kokoro/SigLIP/VLM
```

- **World server** (`conjure/server.py`, FastAPI) owns one declarative world document, applies
  **patches**, serves the WebXR app + cached assets, exposes world-editing **MCP tools**, and is the
  single source of truth for what's live (world · session · space). It runs standalone — you can walk
  your world with no AI in the loop.
- **Agent server** (`conjure/agent_server.py`) is the long-lived host of the **shell**
  (`conjure/shell.py` — a deterministic command plane: switch agent/LLM/session, walk the namespace, no
  LLM) and, below it, the active **agent** (`conjure/director.py`, loaded declaratively from
  `agents/<name>/`). It owns the one shared transcript and an **LLM roster** (`conjure/llm.py` —
  Claude/Gemini/OpenAI/Grok, switchable mid-conversation), and it *follows* the world server: when a
  headset walks into a room that belongs to another agent, it re-binds. New LLMs/agents register
  declaratively — nothing else changes. Spec: [docs/specs/agents.md](./docs/specs/agents.md).
- **Voice and CLI are thin clients** — one WebSocket each, sending raw lines and rendering events. No
  state, no keys, no parsing: all command logic is server-side, so the two can't drift.
- Model roles (STT/TTS/LLM/image-gen) and asset sources sit behind **swappable registries**
  (`docs/providers.md`), so providers plug in without touching callers.

## Quickstart

**World only** (no voice — drive it with HTTP patches or the MCP server):

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -e .
python -m conjure                       # serves http://localhost:8080  (open it in a browser)
python scripts/send_patch.py examples/patches/add_cube.json   # a cube appears live
```

**Full voice experience:**

```bash
scripts/bootstrap.sh --system           # uv + locked packages + system deps + .env (docs/specs/install.md)
#   then edit .env with your keys (see below), and:
python -m conjure.doctor                # confirm prerequisites are green
python -m conjure                       # terminal 1: world server
conjure-agent                           # terminal 2: agent server (holds the director + keys)
python -m conjure.voice                 # terminal 3: voice loop (use earbuds — see note)
```

Update later with `.venv/bin/python -m conjure.update` (follows `main`; or the ops overview's Code card).
Copy your library and worlds to another machine with `python -m conjure.data export <folder or host:path>`
and `import` there; copying is optional.

Or run all of it from one browser tab: **`python -m conjure.ops`** — a dashboard that starts/stops the
servers under named profiles, opens CLIs and shells as terminals, shows who's connected and what's
live, and browses the asset library, playing clips as stick figures ([docs/specs/ops.md](./docs/specs/ops.md)).

Voice and CLI are thin clients of the **agent server** — start it first. They share one conversation:
speak on voice and type on `conjure-cli` and it's the same director, same transcript.

Then speak: *"put an oak tree in front of me", "paint a sunset over mountains and hang it on the
wall", "wrap me in a misty forest", "make the painting nighttime".*

### Keys (in `.env` — git-ignored; see `.env.example`)

| Key | For | Notes |
|---|---|---|
| `ANTHROPIC_API_KEY` | director "Claude" | billing |
| `GOOGLE_API_KEY` | director "Gemini" + the default image generator | Gemini; billing |
| `OPENAI_API_KEY` | director "Chat" + the OpenAI image generator (text/typography, transparency) | billing |
| `XAI_API_KEY` | director "Grok" + the Grok image generator (generate-only) | billing |
| `POLY_PIZZA_API_KEY` | `place_asset` (3D models) — search only now; see below | free, no billing |

**3D models come from a folder you fill by hand.** Poly Pizza refuses automated downloads, so download
models and packs from poly.pizza in a browser into `assets/polypizza` beside the checkout (or set
`CONJURE_POLY_PIZZA_DIR`): loose `.glb` files and pack zips, used in place — only a model you place is
extracted. New files are picked up without a restart. See [`docs/specs/library.md`](docs/specs/library.md) §3a.

At least one of `ANTHROPIC_API_KEY` / `GOOGLE_API_KEY` / `OPENAI_API_KEY` / `XAI_API_KEY` is required
for the director (set more to grow the roster; `GOOGLE`/`OPENAI`/`XAI` also enable image generators).
Speech (Whisper STT,
Kokoro TTS) runs **locally** — no keys; `CONJURE_TTS=grok` swaps in xAI's Grok TTS (expressive speech
tags) and `CONJURE_STT=grok` its streaming recognizer, independently (both need `XAI_API_KEY`). Run the
voice loop with `--serve` and the **headset itself** is the microphone and speaker (push-to-talk on the
stick, or `CONJURE_VOICE_ACTIVATION=open` to just talk — and talk over a reply to interrupt it). Full prerequisites + the doctor:
[docs/running.md](./docs/running.md). Provider options: [docs/providers.md](./docs/providers.md).

> **Audio note:** use **earbuds**. On an open room mic+speaker the director's own TTS feeds back
> into the mic; room-speaker support (push-to-talk / echo cancellation) is a tracked follow-up.

## CLI — drive it from the terminal (no voice)

Quiet, fast, discrete testing without the mic. Two separate tools, because there are two separate
things to talk to:

| | Talks to | Puts an LLM in the loop |
|---|---|---|
| `conjure-cli` (`python -m conjure.cli`) | the **agent** server | yes — the director |
| `conjure-ctl` (`python -m conjure.ctl`) | the **world** server | no — plain REST calls |

```bash
python -m conjure                          # terminal 1: world server
conjure-agent                              # terminal 2: agent server (holds the shared director + transcript)

conjure-cli                                # interactive REPL — the usual way in
conjure-cli say "put a tree in front of me and hang a sunset painting"   # one-shot, then exit
conjure-cli --open-shell                   # skip the agent, open straight in the shell

conjure-ctl                                # print the world
conjure-ctl asset "oak tree" --size 7      # deterministic, no LLM, no API spend
conjure-ctl image "an oil painting of a red dragon"
conjure-ctl skybox "a misty pine forest"
conjure-ctl reindex                        # library maintenance

conjure-import ~/Photos/vr --recursive     # import files into the library (images, .glb/.vrm models, …)
conjure-import beach_SBS.jpg --stereo sbs  # import a side-by-side 3D photo (viewable in-headset per-eye)
```

`conjure-ctl` hits the same world-server endpoints the agent reaches through MCP (`ctl asset` →
`POST /place_asset`, exactly as `mcp_server.place_asset` does) — skipping the LLM is the point when
you're debugging placement math or reindexing.

The REPL is a full-screen client — a status bar pinned to the top, the conversation scrolling in the
middle, and the prompt pinned to the bottom under a separator, so incoming lines never disturb what
you're typing:

```
 builder·claude   14/40 turns   55.0k chars   prompt 10.2k (18%) · room 10.6k (19%) · tools 33.5k (61%) · hist 568 (1%)
 daniel: how many entities are in the world?
 builder: Based on the live context, there are 17 placed objects…
 ────────────────────────────────────────────────────────────────────────────────────────────────────
 conjure:daniel.builder.claude> and what colour is the floor▊
```

The status bar shows the active agent·LLM, transcript turns against the `--history-cap` trim size, and
the size of what the last turn actually sent the model, split into the agent's **prompt**, the live
`{context}` **room** injection, the **tool** schemas, and the **hist**ory. It's measured in characters:
each LLM in the roster tokenizes differently, so chars are the one figure that means the same thing
across all four. (Tool schemas are usually the biggest and least visible slice — worth knowing.) While
one of your turns is running an elapsed clock appears at the left. Narrow terminals shorten the bar
before dropping fields.

Persistent history (arrow keys) and full line editing. PgUp/PgDn scrolls the conversation by half a
screen and the pane sticks to the live tail until you scroll away; **End** returns to it, and while
you're scrolled back the status bar shows how much you've missed (`↓ 12 new · End`). That indicator
matters: in the alternate screen most terminals — and tmux — turn one mouse-wheel notch into a PgUp, so
it's easy to detach by accident, and a detached pane otherwise looks exactly like a frozen one.

The conversation is shared and attributed — other users by name, the agent by its agent name
(`builder: …`). Quiet by default; add `-v` for tool calls and library logs. (`conjure-cli` needs the
agent server running + `ANTHROPIC_API_KEY`.)

### Splat avatars

A rigged **Gaussian-splat person** (from splat-lab / the LHM++ exporter) imports as a figure whose body is
splats. It poses by name, plays and retargets Conjure's clips, and is grabbed and grounded like any
figure. Spark draws it, inside A-Frame's own three.js. With the world server running:

```bash
python -m conjure.splat_avatar ~/Desktop/dev/splat-lab/public/models/dress --label "Dress"   # --private, --dry-run
python -m conjure.splat_avatar --from pop-os            # list Avatar Studio's finished avatars
python -m conjure.splat_avatar --from pop-os flowy      # pull one over the tailnet and import it
```

Or from the ops dashboard: Assets → ＋ add → "choose an avatar folder" (it asks whether the avatar is of a
real person; a real person's avatar is always private).

`--from` pulls from Avatar Studio's read-only server on pop-os. Avatars of a real person are refused unless
you add `--real-person-ok`, and are then always imported private.

Then place it from the library like any model. `?splat=80k` (or `40k`) loads a lighter build on that
client. In the headset, splats blend in a 16-bit buffer so skin doesn't posterise on the Quest's GPU;
`?splatblend=off` turns that off to compare. Design: [figures spec §9a](./docs/specs/figures.md); open items: [figures backlog](./docs/backlogs/figures.md).

### Claude Code inhabiting Conjure

Claude Code can *inhabit* an agent: hear what people in the room say, act on the world with the agent's
tools, and answer through the room's voice. It comes as itself, Claude Code, not as a persona; another
agent's prompt is only the rules of its room. Start the agent server with `CONJURE_EXTERNAL_MIND=1` and the
`claude` agent (or say `llm external` to an agent that allows any LLM), open Claude Code in this repo
(it picks up `.mcp.json`'s `conjure-mind` server) and run `/inhabit`. Loopback only. Design:
[agents spec §8.6](./docs/specs/agents.md); where it's going: [participants plan](./docs/plans/participants.md).

It also has a **body**: a headless copy of the client logged in as `claude` (Chrome or Chromium needed),
which you see in the room as a glowing orb with its name. It can walk (`move`), turn (`look_at`) and take a
picture of what it sees (`look(what="view")`) or a top-down map, so it can check its own work without
your headset. That part needs only the world server. Design: [agents spec §8.7](./docs/specs/agents.md).

```bash
CONJURE_EXTERNAL_MIND=1 conjure-agent --agent claude     # terminal 2, instead of plain conjure-agent
claude                                                   # in this repo, then: /inhabit
```

### The shell

`conjure open shell` drops into a deterministic command plane — parsed, never sent to an LLM (or launch
straight into it with `conjure-cli --open-shell`, which also drops the wake word from the one-shot form:
`conjure-cli --open-shell say "delete ~/spaces/old"`). Two shapes of command: a **noun** acts on
whatever is live, a **path** acts on anything addressable.

```
conjure:daniel.shell ~/agents/builder> where
user: daniel · agent: builder · LLM: Claude · session: Session 1 · world: daniel/animal-house

conjure:daniel.shell ~/agents/builder> dir
~/agents/builder
  sessions/
  assets/
  worlds     → sessions/session-1/worlds

conjure:daniel.shell ~/agents/builder> cd worlds
~/agents/builder/sessions/Session 1/worlds

conjure:daniel.shell ~/agents/builder/sessions/Session 1/worlds> dir
  name          entities     space
 *animal-house  24 entities  Living Room
  meadow        0 entities   outdoor

conjure:daniel.shell ~/agents/builder/sessions/Session 1/worlds> show animal-house
  world       animal-house
  id          wld_5244403f2c
  entities    24
  by kind     image×18, model×6
  space       Living Room  (daniel/space-1)
```

**Names in front, ids underneath.** A listing leads with what you'd say — a world by name, a session by
title, a space by the name you gave it — and the permanent id stays out of the way, reachable with
`dir -l` or `disk`. Paths are shown in names too, but *remembered* as ids, so renaming the session
you're standing in doesn't strand you. `disk` is the one command that shows the truth on disk:

```
conjure:daniel.shell ~> disk Beagle
  name     Beagle
  blob     ~/.local/share/conjure/assets/04d8ea35984d3492.glb   1.2 MB  2026-09-04 09:56
  sidecar  ~/.local/share/conjure/assets/04d8ea35984d3492.json  licence CC-BY 3.0
  row      ~/.local/share/conjure/library.db   assets.id = '04d8ea35984d3492.glb'
```

Nouns — `agent`, `llm`, `session`, `world` — list when bare and switch when given a name
(`world meadow`, `llm gemini`), with `new`, `rename`, `clear` and `public`/`private` for the live one.
Paths — `dir`, `show`, `disk`, `cd`, `delete`, `rename` — walk a namespace that mirrors storage,
including the part that isn't obvious: **worlds live per session**, so `…/sessions/<sid>/worlds/<name>`
is the real address and `…/agents/<agent>/worlds` is a shortcut to the active session's. A `*` pattern
works in the last segment; `delete` takes an explicit path in one shot, but a pattern lists what it
matched and waits for `!`.

`set` reads and changes runtime settings — and refuses the ones that need a restart, by name and with
the reason (`set foveation 0.3`, `set` for the table, `--save` to keep it in `settings.json`). `gc`
lists asset files nothing references, and library entries whose file is gone (deleted by hand from the
asset folder), and deletes both on `gc !`.

Every command declares whether it's **voice-safe**: voice gets the modal verbs ("where am I", "go to
the meadow", "new session") and is refused the ones that need a screen. Full table:
[docs/specs/agents.md §6](./docs/specs/agents.md).

The agent server picks its agent at launch (`conjure-agent --agent outdoor`); switch live with
`conjure agent <name>` — a server-side command, since it moves everyone in the shared session. It
routes through the world server, so every client (and the headset) follows the same pointer move.
`conjure agent builder visit` brings another of your agents into the **current** world instead, so a
specialist agent can stay small and let `builder` do its building; the host agent has to list it in
`visiting_agents`, and `conjure agent <host>` hands back. In a shared session the agent makes changes for
**everyone present** by default; `conjure serve owner` limits that to the world's owner
([docs/specs/agents.md §8.4a, §9.4](./docs/specs/agents.md)).
Unfinished work and known problems: [docs/backlogs/agents.md](./docs/backlogs/agents.md).

## On the Quest 3

- **USB (quickest):** `adb reverse tcp:8080 tcp:8080`, then open `http://localhost:8080` in the
  Quest browser and enter VR. Full step-by-step: [docs/running.md §3](./docs/running.md).
- **Wireless (HTTPS):** [docs/running.md §4](./docs/running.md) — **Tailscale** by default: with the
  Quest on your tailnet, `./scripts/serve.sh` publishes the server at a fixed
  `https://<mac>.<tailnet>.ts.net/` (direct on the LAN, ~12 ms round trip). Fallbacks: cloudflared
  (`./scripts/tunnel.sh` + the `/tunnel` redirect, ~93 ms), Caddy + Let's Encrypt, or self-signed.

## Layout

```
conjure/    world server (schema · world store · FastAPI app · MCP tools + room resource) · shell ·
            agents (loader + server registry) · builder/LLM roster · voice loop ·
            cli (agent-server REPL) · ctl (direct world commands) ·
            assets pipeline · image-gen registry · config · doctor
agents/     bundled agent defs (builder/: agent.json + prompt.md) + servers.json (MCP registry);
            user-authored agents in ~/.config/conjure/agents/ shadow these (docs/specs/config.md)
client/     A-Frame WebXR client + live patch applier (vendor/: Spark for splat avatars)
examples/   starter world + hand-authored example patches
scripts/    setup.sh, serve.sh (Tailscale serve), tunnel.sh (cloudflared fallback), send_patch.py,
            send_space.py (synthetic space), mcp_smoke.py, mic_check.py, vad_check.py,
            gen_three_shim.mjs (the "three" module Spark imports, re-exporting A-Frame's),
            blend_to_glb.py + pose_test.py (figure conversion / render a pose),
            pose_eval.py (does the pose tool description still steer the director?),
            pose_library.py (check every named pose against every rig),
            playcanvas_rebuild.py (re-join a downloaded PlayCanvas build's geometry
            with its textures — they ship as separate assets, so the GLB alone is white;
            --compose writes one GLB per THING the scene places instead of one per file),
            glb_check.mjs (load a GLB in the client's own three.js and print its size),
            basis_to_png.js (decode a capture's Basis-compressed textures first,
            using the transcoder the site itself ships),
            glb_preview.py (headless Blender GLB -> PNG; --shown draws only what the
            scene draws, which is what a description of a figure has to be made from),
            describe_figures.py (give every figure a searchable description, a
            thumbnail and an embedding — it had only a name before),
            retarget_probe.py (the retargeting specification, measured over every rig),
            clip_diff.mjs / clip_tilt.mjs / clip_stage.py (does a retargeted clip do
            what the original did — run through the CLIENT'S own code, not a model of it),
            c4_frame_cost.py (hands-free A/B of frame cost while posing),
            faces.py (what every figure's face can do, and which clips move one;
            --check runs both geometric checks over the corpus),
            hand_bind.py (the 24 bind bone lengths of a hand model; --check is the
            tripwire on the table client/hands-fit.js compares tracked hands against),
            and the geometry diagnostics, which read the change-gated event log a
            headset session leaves in temp/ — inset_churn.py (the day's surface churn:
            what the identity guards did, and why anything still churned),
            room_residuals.py (how far apart the rooms are, per room),
            watch_room.py, dump_space.py, capture_audit.py
tests/      pytest suite — fast/free/deterministic (`pip install -e ".[dev]" && pytest`); a
            pre-push hook runs it automatically. Live API canaries: `pytest -m live`
docs/       vision · spec · architecture · decisions · providers · roadmap · setup · testing/https guides
  specs/    per-area LIVING specs — what is built and how it behaves today (agents, dynamics,
            input, spaces, spaces-geometry, worlds-surfaces, library, figures, captures,
            occlusion, voice, config)
  backlogs/ the matching per-area backlogs — unfinished work, future directions, known problems
  investigations/  debugging campaigns: what was measured, and what was tried and REJECTED
  plans/    TEMPORARY — one sequence held across areas the specs and backlogs keep apart;
            each phase names where it lands, and the file is deleted when the last one settles
```

**Where your data lives.** Runtime state is stored in your user home, not the repo (docs/specs/config.md):
worlds, sessions, generated assets, and the asset catalog under `~/.local/share/conjure/` (precious —
back it up); settings + your own agent defs under `~/.config/conjure/`; disposable scratch under
`~/.cache/conjure/`. Override any location via `settings.json` or env, or set `CONJURE_HOME` to
consolidate all three under one directory. An existing in-project `.cache/` is migrated here on first run.

[Poly Pizza]: https://poly.pizza
