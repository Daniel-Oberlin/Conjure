# Running Conjure

Everything between a fresh clone and a world you can walk around in, in the order you hit it:
**install → run → into the headset on a cable → untethered over HTTPS.**

The top-level [README](../README.md) is the quickstart and the **source of truth for API keys** — this
guide deliberately doesn't restate them. Provider and model choices live in
[providers.md](./providers.md).

*(Consolidated from `setup.md`, `testing-on-quest.md` and `https-setup.md` on 2026-08-26 — one audience,
one task, and they already chained into each other.)*

---

# Part 1 — Install

## TL;DR

```bash
scripts/bootstrap.sh --system      # uv + the locked packages + system deps + .env + config + hooks + doctor
#   then add your keys (the README; or ops → overview → API keys), and:
.venv/bin/python -m conjure.doctor # until all required checks pass
```

Later: `.venv/bin/python -m conjure.update` (or the ops overview's **Code → update…**) pulls `main` and
reinstalls only what changed. The whole story, including copying a library to another machine and the
data migrations, is [specs/install.md](./specs/install.md).

## What the install does

`scripts/bootstrap.sh` installs uv if missing, makes `.venv` from `uv.lock` (Python pinned in
`.python-version`), then runs `python -m conjure.install`, which is safe to rerun and checks before it acts:
system packages (apt, dnf, pacman, zypper or Homebrew; `--system` installs them), `uv sync` with this
machine's extras (`--extras voice,mic,embed,vision,unity,dev`; default `voice,dev`, plus `mic` where PyAudio is already
installed, remembered), `.env`
(owner-only), the config folder (`--config-repo URL` clones yours), git hooks, `npm ci`, a Tailscale
check, and the doctor. `scripts/setup.sh` is now an alias for `bootstrap.sh --system`.

## What's automatic vs. manual

| Prerequisite | How it's handled |
|---|---|
| **Python packages** | Automatic via `pyproject.toml` — see the extras below. |
| **Model weights** (Whisper, Kokoro) | Automatic — downloaded from Hugging Face on first run. |
| **System libraries** (espeak-ng; portaudio + a C compiler for `[mic]`) | Not pip-installable → `conjure.install --system` installs the ones this machine's extras need, or do it by hand (below). |
| **API keys** | You provide. Listed in `.env.example` and the [README](../README.md); validated by the doctor. |
| **`adb`** (Quest testing) | `brew install android-platform-tools` — Part 3. |
| **Node** (JS tests) | Optional. `brew install node`; without it the pre-push hook skips the JS suite. |

Single source of truth for each: **`pyproject.toml`** + **`uv.lock`** (Python deps), **`.env.example`**
(keys/config), **`conjure/machine.py`** (system packages per package manager), **`conjure/doctor.py`** (the
runtime checklist).

## Dependency extras

```bash
pip install -e .                 # base — world server, MCP, CLI. No ML, no voice.
pip install -e ".[voice]"        # + local STT/TTS (Whisper, Kokoro) and the voice loop. Pulls torch.
pip install -e ".[mic]"          # + the host's own mic and speaker (PyAudio). Includes [voice].
pip install -e ".[embed]"        # + SigLIP embeddings: semantic + image-similarity asset search.
pip install -e ".[vision]"       # + on-device captioning and pose judging (a local VLM). Includes [embed].
pip install -e ".[dev]"          # + pytest, pytest-asyncio, respx.
```

`[embed]` is separate on purpose: it's multi-GB, and the catalog runs fine without it on FTS5 + exact
match. Install it to turn on `search_library`'s semantic half. With uv (`conjure.install --extras
voice,embed,dev`) Linux gets the CPU torch build, skipping the CUDA download (install.md §3).

`[vision]` builds on `[embed]` — same torch + transformers — and adds **torchvision**, which `[embed]`
does not need: SigLIP's processor handles stills, while a VLM's `AutoProcessor` pulls in a *video*
processor that imports torchvision even when only stills are ever passed. It enables
`caption_provider=local` and `judge_provider=local`; without it both report that the group is missing
and stay off, rather than failing at the first image. The model weights are a separate multi-GB
download, fetched from Hugging Face on first use.

`[mic]` is separate because headsets are the microphone for `conjure.voice --serve --no-mic`, and PyAudio
is the one Python package that needs PortAudio and, on Linux, a C compiler (it ships only as source). Ops'
voice service defaults to `--serve --no-mic` everywhere (browser audio); with `[mic]` it also gets a
`host-mic` profile. Plain `conjure.voice` without `[mic]` says what to add.

## Manual system-dependency install

- **macOS:** `brew install espeak-ng`, plus `portaudio` for `[mic]`
- **Fedora:** `sudo dnf install espeak-ng`, plus `portaudio-devel gcc` for `[mic]`
- **Debian/Ubuntu/Raspberry Pi:** `sudo apt-get install espeak-ng`, plus `portaudio19-dev build-essential` for `[mic]`

`portaudio` drives the host microphone/speaker (`[mic]` only); `espeak-ng` does phonemization for the local TTS.

## Keys

Speech runs **locally** by default (Whisper STT, Kokoro TTS) — no key. `CONJURE_TTS=grok` switches the
mouth to xAI's Grok TTS, which renders speech tags (a laugh, a whisper); `CONJURE_STT=grok` switches the
ears to Grok's streaming recognizer. They are independent, and either needs `XAI_API_KEY` in the voice
client's environment. Everything else is per-feature, all in
`.env` (git-ignored). **The current table is in the [README](../README.md#quickstart)**; in short you
need at least one director key (`ANTHROPIC` / `GOOGLE` / `OPENAI` / `XAI`), plus `POLY_PIZZA_API_KEY`
for 3D models and any of `GOOGLE`/`OPENAI`/`XAI` for image generation.

> The doctor checks the voice stack and the *active* director's key. The asset/image keys surface as a
> clear error from `place_asset` / `place_image` when missing.

## The doctor (preflight)

`python -m conjure.doctor` verifies the prerequisites for your selected stack and prints a checklist
with fixes:

```
Conjure preflight  (stack: STT=whisper, TTS=kokoro, LLM=claude)

  ✓ pipecat-ai installed
  ✓ local audio (pyaudio + portaudio)      (without [mic]: ✓ no host mic (browser and headset audio…))
  ✓ Whisper backend present (model downloads on first run)
  ✓ Kokoro TTS (model downloads on first run)
  ✓ ANTHROPIC_API_KEY set
  ⚠ world server not reachable at http://localhost:8080
      → start it: python -m conjure

All required prerequisites look good.
```

A failing check prints its fix inline (`✗ pyaudio present but portaudio missing → brew install
portaudio`). It exits non-zero while any **required** check is unmet, so it's safe in scripts.

## Notes

- **Piper TTS** (alt to Kokoro) needs a separately-run Piper HTTP server + a downloaded voice model —
  Kokoro is more self-contained, which is why it's the default.
- **Heavy install:** `[voice]` pulls large deps. First install and first model download take a while;
  later runs are fast.
- **Raspberry Pi:** prefer Piper for TTS and a small/streaming STT (Moonshine) — see providers.md.

---

# Part 2 — Run it

**The easy way — the ops dashboard** ([specs/ops.md](./specs/ops.md)): one process that starts, stops and
swaps the servers under named profiles, opens CLIs and shells as browser terminals, and shows who's
connected and what's live. It replaces the mprocs setup (and imports `mprocs.yaml` on first run).

```bash
python -m conjure.ops              # prints http://127.0.0.1:8070/?token=…
python -m conjure.ops --tailnet    # also reachable from another computer on the tailnet
```

By hand, one terminal each:

```bash
source .venv/bin/activate
python -m conjure          # terminal 1: world server → http://localhost:8080
conjure-agent              # terminal 2: agent server (holds the director + keys)
conjure-cli                # terminal 3: the REPL   (or: python -m conjure.voice)
```

For voice **from the headset** (docs/specs/voice.md §11) run the voice process as a server — the page
streams its microphone to it through the world server, and the reply plays in the headset:

```bash
python -m conjure.voice --serve            # host mic AND headsets;  --no-mic for browsers and headsets only (ops' default)
```

Push-to-talk is the stick press by default (`talk` in `CONJURE_BINDINGS`); alone in the room, set
`CONJURE_VOICE_ACTIVATION=open` to just talk — talking over a reply interrupts it (so does the stick). The first headset session should start with the measurement page:
`http://<your-mac-ip>:8080/spike` on the Quest (the audio-spike page, via the tunnel), tap 1–4, read the results in `temp/conjure.log`. A world server
started before this landed has no `/audio` relay — restart it.

The world server runs **standalone** — it boots from disk and renders to headsets with no agent server
present, so you can walk a world with no AI in the loop. Voice and CLI are thin clients of the *agent*
server; start that before them.

**What you should see** at `http://localhost:8080` before any world-building: the starter world is
`Holodeck` — a **black room drawn as a white wireframe grid**: a 20 × 20 floor grid and four wall grids
against a black sky. That is what "working" looks like on a cold start; it is not a blank page.

Drive it without an LLM:

```bash
python scripts/send_patch.py examples/patches/add_cube.json        # a red cube appears live
python scripts/send_patch.py examples/patches/recolor_ground.json  # ground and sky change
python scripts/mcp_smoke.py                                        # exercise the MCP tool surface
```

Entry points (all installed by `pip install -e .`): `conjure`, `conjure-agent`, `conjure-cli`,
`conjure-ctl`, `conjure-voice`, `conjure-mcp`, `conjure-doctor`, `conjure-import`.

### A model that imports but renders white

If a GLB arrives with correct geometry and no materials at all, check where it came from. PlayCanvas
keeps materials and textures as assets **separate** from the mesh and rejoins them at load time, so a
build downloaded from one is white by design, with every texture beside it and nothing in the file
saying which goes where. Re-join them first:

```bash
python scripts/playcanvas_rebuild.py <build-dir> --list           # what it would bind, writes nothing
python scripts/playcanvas_rebuild.py <build-dir> --out temp/rebuilt --adopt
conjure-import temp/rebuilt/jane_export.glb --label "Jane"
```

**Check a download before you throw the old one away.** The grabber writes a fresh tree, so a
re-download REPLACES rather than tops up — a run that captures less than the last one loses files
silently, and one did: arabic's own character build went from 35 of 35 to 9 of 35.

```bash
python scripts/capture_audit.py temp/vrh/arabic                      # is it complete?
python scripts/capture_audit.py temp/vrh/arabic --against temp/vrh.old  # did it LOSE anything?
python scripts/capture_audit.py temp/vrh --each                      # every capture at once
```

A build's `config.json` is a complete manifest, so "is this capture complete" has an exact answer.
Builds are matched by their asset-id SET rather than by path, because the same build appears under many
captures and the useful comparison is between two copies of one build wherever they sit.

For a whole capture, compose it into THINGS and import that instead — one asset per thing the scene
places rather than one per file (see below):

```bash
python scripts/playcanvas_rebuild.py temp/vrh/jane --out temp/things/jane --compose
python scripts/import_capture.py temp/vrh/jane                      # dry run; reads temp/things/jane
python scripts/import_capture.py temp/vrh/jane --commit
```

If `--list` reports **"NO config.json"**, the capture is geometry only — the layout is fine, the
registry is what is missing, and it prints the URL to fetch plus a reminder that `config.json` names the
scene file and the textures you also need.

### A Unity app's models

A Unity build (an extracted APK's `assets/bin/Data`) converts the same way, one GLB per thing — see
[`specs/captures.md`](./specs/captures.md) §6:

```bash
pip install -e ".[unity]"
python scripts/unity_rebuild.py <Data dir> --list --under Ships
python scripts/unity_rebuild.py <Data dir> --out temp/unity --under Ships
node scripts/glb_check.mjs temp/unity/*.glb                            # loads in three.js? how big?
```

Check the bounding box before importing: a build may place things at real-world size.

### Converting whole THINGS instead of whole files

A container is a FILE, one artist's export; a *thing* is what the scene places. They disagree in both
directions — `office-babe` draws from three containers, and `TOOLS LIBRARYblend5.glb` is fifteen separate
props — so the per-container output above emits meshes the scene never renders and drops ones it does.
`--compose` writes one GLB per thing instead, and checks each against the scene that described it:

```bash
python scripts/playcanvas_rebuild.py temp/vrh/akari --things            # what the scenes place
python scripts/playcanvas_rebuild.py temp/vrh/akari --out temp/things/akari --compose
node scripts/glb_check.mjs temp/things/akari/*.glb                      # will three.js load it, and how big
```

It writes **alongside** `temp/rebuilt/` rather than replacing it, and nothing imports from it yet — so
the way to look at one is to drop the file into a web glb viewer. Add `--as-shown` when you do: a viewer
draws every node it is given and knows nothing about the hidden flag, so the asset shows you its whole
wardrobe at once — Alice's switched-off pale hair, bride's underwear — which reads as a bug and is not
one. `--as-shown` leaves those out. It is a copy for looking at; the asset keeps them, because a part
the runtime can show again has to be in the file to be shown. `--compose` prints `WRONG:` for
anything the composed file gets wrong against the scene, and says "the verifier is silent" when there is
nothing; `glb_check.mjs` is the independent second opinion, and its bounding box is where a 100× error
shows up instantly.

`--adopt` gives a mesh no entity binds the material from an identically-named one elsewhere in the
build, reported as INFERRED. It is rarely needed: `template` assets are read as well as scenes, and
between them they usually bind everything — both models here come out fully bound with the flag off.
Reach for it only when the report says a mesh came out UNTEXTURED.

**Basis textures are decoded automatically.** The rebuild runs `scripts/basis_to_png.js` over the
capture first and says so; `--no-decode` opts out. It needs `node`, and the decoder itself is committed
in `vendor/basis`, so nothing has to be in the capture for this to work.

This is automatic because forgetting it is invisible in the worst way: a fresh capture overwrites the
decoded PNGs, and the rebuild then produces a figure textured only where a PNG happened to be served —
outfit yes, skin no, room not at all. That reads as a capture problem and is not one. Run it by hand if
you prefer:

```bash
node scripts/basis_to_png.js <capture-dir>
```

If the report says **N referenced file(s) are not in this capture**, add `--fetch-list urls.txt` and
feed it to `xargs -n1 curl -O` or `wget -i`; the addresses are derived from the capture's own path. Textures are downscaled to 1024
by default because these builds routinely use 4096-square maps, which is about 90 MB of VRAM each. See
§ 3 of [`specs/captures.md`](./specs/captures.md).

---

# Part 3 — Into the headset, on a cable

The **Phase-0 path** (`adb reverse` over USB — decision #3, tier 1). No TLS needed: the Quest browser
treats `localhost` as a secure context, which is WebXR's requirement. To drop the cable, skip to Part 4.

## Prerequisites

- A Mac with **Homebrew** (these commands assume macOS), and the project installed (Part 1).
- A **Meta Quest 3** and the **Meta Horizon** companion app on your phone.
- A **USB-C data cable** — the one bundled with the Quest works. A charge-only cable will not.

## 3A. One-time setup

Once per machine + headset.

### Install `adb`

```bash
brew install android-platform-tools
adb version          # should print "Android Debug Bridge version ..."
```

### Enable Developer Mode

From the **Meta Horizon phone app**, not the headset:

1. Open **Meta Horizon** with the Quest powered on.
2. **Menu** (bottom-right) → **Devices** → your **Quest 3**.
3. **Headset settings** → **Developer Mode** → **ON**.
   - If prompted to register as a developer / create an organization first, do it (free), then toggle.
4. **Reboot the headset** (hold power → Restart) so it takes effect.

### Connect and authorize

1. Plug the Quest into the Mac.
2. **Put the headset on** and accept the prompts:
   - **"Allow USB debugging?"** → check **"Always allow from this computer"** → **Allow**.
   - **"Allow access to data"** (if shown) → **Allow**.

### Confirm

```bash
adb devices
```

```
List of devices attached
1WMHHxxxxxxxxx   device
```

`unauthorized` means the prompt is still waiting inside the headset. Nothing listed means a charge-only
cable, or Developer Mode / the reboot didn't take.

## 3B. Each session

1. **Start the world server** (Part 2) and check `http://localhost:8080` in a Mac browser first — this
   isolates server problems from headset/USB ones.
2. **Forward the port:**
   ```bash
   adb reverse tcp:8080 tcp:8080
   ```
   No output means success; it points the headset's own `localhost:8080` at your Mac. **Re-run it after
   any unplug/replug.**
3. **In the Quest**, open the **Meta Quest Browser** → `http://localhost:8080` (note `http`, not
   `https`) → tap the **VR goggles icon** → **Enter VR**.
4. **Live-edit while wearing it** — run the `send_patch.py` commands from Part 2 and watch them land.

> ⚠️ The Quest still needs **Wi-Fi internet**: the page loads A-Frame from a public CDN
> (`aframe.io/releases/1.8.0/aframe.min.js`). USB forwards only the page itself. To go fully offline,
> vendor A-Frame locally — not done yet.

Next session: server → `adb reverse` → browser. 3A is permanent.

## Reading back a session

`python scripts/transcript.py` renders a Claude Code session log to Markdown. Everything is on disk
already, so it is local, instant and free.

```
python scripts/transcript.py --list      # sessions oldest first: started, last active, size
python scripts/transcript.py b9914db3    # one of them -> temp/transcripts/2026-09-05-b9914db3.md
python scripts/transcript.py --all       # every session this project has had
python scripts/transcript.py b9914db3 --tools    # ...including the tool CALLS
python scripts/transcript.py b9914db3 --full     # ...and their results (much larger)
python scripts/transcript.py b9914db3 --me       # ONLY what you typed -> …-me.md
```

**Your turns are marked and indexed**, because they are outnumbered about ten to one and are easy to
lose in the assistant's running commentary. Every file opens with a *What you asked* index — one line
per turn with its line number — and each of your turns gets a `## ▶ … YOU` heading while the
assistant's get a plain `###`. `--me` writes the index's full text on its own: one session's 191
prompts come to 0.08 MB.

The marker is not `role == "user"`. Most `user` records are TOOL RESULTS being fed back in — 2,353 of
2,575 in one session — so the render keys on `origin.kind == "human"` instead, which is what the log
records for a person at a keyboard.

Files are named `<start-date>-<short-id>.md`, so the directory sorts chronologically. The date is when
the session STARTED, not when it was last written: a session that continues would otherwise be renamed
on every render, leaving the directory holding two copies of one conversation with nothing to say which
is current. The full span is in each file's first line, since a single session can run for days —
`b9914db3` covers 2026-09-05 to 09-14.

**Prose-only is the default because of the ratio.** In a 50 MB session the conversation is 0.7 MB —
1.4%. The rest is tool inputs, tool results and per-record metadata. The whole of this project's
history, fifteen sessions and 175 MB of logs, renders to 4.7 MB you can grep.

The logs live in `~/.claude/projects/<slugified-cwd>/`, one JSON object per line, and **the line
number is the record number** — so once the Markdown points you at `line 6954`, `sed -n '6954p'` on
the `.jsonl` gets you that turn's raw JSON, tool calls and all.

Worth knowing after a context compaction: the summary is what the *model* keeps, and the log is what
*happened*. They are not the same, and the log is complete.

## Troubleshooting

| Symptom | Likely cause / fix |
|---|---|
| `adb devices` shows `unauthorized` | Accept the debugging prompt inside the headset |
| `adb devices` shows nothing | Charge-only cable, or Developer Mode / reboot not done |
| Works in the Mac browser, **not** in the Quest | `adb reverse` not active (re-run it), or device not authorized |
| Page loads but **blank / no 3D** | Quest has no Wi-Fi internet → can't fetch A-Frame from the CDN |
| A black grid room and nothing else | That's the starter world rendering correctly — see Part 2 |
| Cube doesn't appear on `send_patch` | Server not running, or venv not activated in that terminal |
| **Some content renders and some does not — in one browser but not another** | A **stale cached page**. Hard-reload (⌘⇧R / Ctrl-Shift-R) before investigating anything else. See below — this is the one that wastes the most time |

### Stale client code, and why it does not look like stale client code

**Hard-reload before diagnosing any rendering difference between two clients.** The server stamps the
script URL with the JS mtime (`?v=`), and that is still not enough: a browser will run cached client
JS across an ordinary reload, and the Quest browser caches `/static` and even `no-store` HTML. The
reliable ritual on the Quest is **restart the server → restart the Quest browser → reload**.

The reason it costs so much time is that the symptom is **selective, not total**. Measured 2026-09-08:
figures were visible in the headset and invisible in the Mac browser, while images on walls and every
real surface rendered correctly in both. Everything about that says "something is wrong with those
specific models" — and the server was clean on every check it is possible to make from outside a
browser: the asset served `200 model/gltf-binary` at full length, the GLB was byte-identical to source
with consistent chunk lengths, materials and textures were sound, and every mesh node was reachable in
the scene graph. A hard reload fixed it.

So the rule is ordering, not cleverness: **when two clients disagree about what renders, the difference
is in the clients until proven otherwise.** Reload first; it costs five seconds and rules out the most
likely cause of a divergence.

---

# Part 4 — Untethered, over HTTPS

WebXR refuses to run in a non-secure context off `localhost`, so going wireless means the Quest has to
load Conjure over **HTTPS**.

The Conjure server stays plain **HTTP on `:8080`**. You put a **TLS-terminating reverse proxy** in front
of it that the Quest trusts; the proxy forwards to `localhost:8080`. The client **auto-upgrades the
WebSocket to `wss://`** when the page is HTTPS, so nothing in the app changes.

```
Quest browser ──HTTPS──▶  TLS reverse proxy  ──HTTP──▶  python -m conjure  (:8080)
              (wss://)     (Tailscale / cloudflared / Caddy / mkcert)
```

Pick by what you have — a domain? want it private? offline? Start the server first.

## Option A — Tailscale (private, fixed address, fastest) ⭐ start here

The default since 2026-12-16. Valid HTTPS with no domain and nothing public: Tailscale gives the Mac a
MagicDNS name with a trusted certificate, and the Quest reaches it over the tailnet. On the same Wi-Fi the
two talk **directly**, so it is also the fastest option: measured from the client's clock syncs, a median
**12 ms** round trip, against **93 ms** through a Cloudflare quick tunnel (which routes every message out
to a Cloudflare edge and back). Off your LAN it still works, relayed through Tailscale's servers.

One-time setup:

1. **Mac:** install Tailscale (the app, or `brew install tailscale`), `tailscale up`, sign in.
2. **Tailnet:** in the admin console, DNS → enable **MagicDNS** and **HTTPS certificates**.
3. **Quest:** install the Tailscale Android app. It isn't in the Horizon Store; sideload the APK from
   `pkgs.tailscale.com/stable/` with `adb install` (Developer Mode on). Open it, sign into the same tailnet
   and accept the VPN prompt. After that it runs in the background; reopen it only after a reboot if the
   address stops resolving.

Then publish the server:

```bash
./scripts/serve.sh           # `tailscale serve --bg --https=443 8080`, idempotent; prints the address
```

and open the address it prints, `https://<mac>.<tailnet>.ts.net/?user=<name>`, on the Quest. It never
changes, so bookmark it (or put it on a link page). The serve persists inside tailscaled, across reboots,
until `tailscale serve --https=443 off`; the ops `serve` service (or the old mprocs `tailscale-serve` pane) just re-checks it.

- **Each project its own port.** Conjure owns `:443` on the tailnet name. Sibling projects serve on their
  own https ports (PhotoGlide `:8090`, playcanvas-unpack `:8088`, splat-lab `:5180`), so they can all run
  at once and the browser keeps their storage and permissions (mic, spatial data) apart. On a private
  tailnet any https port works; the 443/8443/10000 limit is Funnel's, not Serve's.
- **A new address is a new site.** The Quest browser grants microphone and spatial-data permissions per
  origin, so the first visit asks again even if the trycloudflare address had them.
- **Same-port gotcha.** If a serve's https port equals the local port (`:5180 → 5180`), tailscaled holds
  `0.0.0.0:<port>` and a server binding the wildcard address fails with "address already in use"; bind
  `127.0.0.1` instead. Conjure doesn't hit this (`:443 → 8080`).

## Option B — Cloudflare quick tunnel (fallback: a headset not on the tailnet)

The fallback for a headset that isn't on your tailnet, or a demo on someone else's. Public ephemeral
URL routed through Cloudflare (~93 ms round trip on the LAN, measured, against ~12 ms for Option A), no
certs, no domain, no router config. Quick tunnels also fail outright at times: on 2026-12-16 three in a
row registered but never got DNS. In ops it's the `tunnel` service (the old mprocs `cloudflare-tunnel` pane), which doesn't autostart.

```bash
brew install cloudflared
cloudflared tunnel --url http://localhost:8080
```

It prints `https://random-words.trycloudflare.com`. Open that in the Quest browser (any network with
internet) and enter VR.

### Avoid retyping the URL: `scripts/tunnel.sh` + `/tunnel`

The quick-tunnel URL changes every run, which is miserable to retype on a headset. The helper publishes
the current URL so the server can redirect to it:

```bash
./scripts/tunnel.sh          # runs cloudflared, prints a short LAN address to use
```

On the Quest (same Wi-Fi as the Mac) always open the **fixed** address it prints —
`http://<your-mac-ip>:8080/tunnel` — and the server 307-redirects to the current `trycloudflare.com`
URL. Type it once; it never changes. The redirect page is plain HTTP on your LAN and bounces you to the
HTTPS tunnel where WebXR actually runs. `http://<your-mac-ip>:8080/spike` does the same for the audio
measurement page (`/static/audio-spike.html`), which needs https for the mic.

The script writes the URL to **`$CACHE_ROOT/tunnel_url`** — the user-home cache
(`~/.cache/conjure/tunnel_url` by default), the same path `server.py`'s `TUNNEL_FILE` reads. It resolves
that from `conjure.config` at run time and only falls back to the in-project `.cache/` if `conjure`
isn't importable. `Ctrl+C` stops the tunnel and deletes the file.

It retries up to three times, forcing IPv4 after the first attempt — a `context deadline exceeded` from
cloudflared is usually a broken IPv6 path to Cloudflare, not a Conjure problem.

- ⚠️ The URL is **public** while running and **changes every run**. Fine for solo testing; for a stable,
  access-controlled URL you want a *named* tunnel + Cloudflare Access.

## Option C — Caddy + Let's Encrypt (you own a domain)

The best permanent home setup: wireless on your LAN, low latency, private, trusted auto-renewing cert.
Needs a domain and a DNS provider with an API. Uses the **DNS-01 challenge**, so it works for a LAN IP
with **no inbound ports opened**.

1. **Point a hostname at your Mac's LAN IP** — a DNS `A` record, e.g.
   `conjure.example.com → 192.168.1.50`. Use a reserved/static LAN IP.
2. **Get a DNS API token** (Cloudflare: scoped to edit that zone).
3. **Install Caddy *with* the DNS plugin.** Homebrew's `caddy` has no DNS plugins, so build one:
   ```bash
   brew install xcaddy
   xcaddy build --with github.com/caddy-dns/cloudflare   # → ./caddy
   ```
4. **Caddyfile:**
   ```
   conjure.example.com {
       reverse_proxy localhost:8080
       tls { dns cloudflare {env.CF_API_TOKEN} }
   }
   ```
5. **Run it:**
   ```bash
   CF_API_TOKEN=your_token ./caddy run
   ```

On the Quest, open `https://conjure.example.com` — it resolves to your Mac on the LAN, the cert is
trusted automatically (real CA → **zero per-headset setup**), and WebXR works.

## Option D — Fully offline: self-signed + trust it on the Quest

Air-gapped/local-only. No domain, no internet — but you install a root cert on **each** headset.

1. **Mac:** `brew install mkcert && mkcert -install`, then mint a cert for your LAN host:
   ```bash
   mkcert conjure.local 192.168.1.50
   ```
2. Run a TLS proxy with that cert in front of `:8080` (Caddy with `tls cert.pem key.pem`, or any proxy).
3. **Install mkcert's root CA on the Quest:** copy `"$(mkcert -CAROOT)/rootCA.pem"` to the headset and
   install via **Settings → Security → install a certificate → CA certificate**. Then open
   `https://192.168.1.50:<port>`.

## Notes & troubleshooting

- **WebSocket:** nothing to do — the client uses `wss://` automatically on HTTPS pages, and all the
  proxies above forward WebSockets by default.
- **Enter VR greyed out / "requires HTTPS":** you're still on `http://` off `localhost` — use the HTTPS
  URL from your chosen option.
- **"Connection not private":** only Option D before the CA is installed. A/B/C use trusted certs.
- **LAN IP changed (B/D):** reserve a static IP for the Mac in your router's DHCP settings.
- **Server binding:** Conjure listens on `0.0.0.0:8080`, so a proxy reaching it on `localhost:8080`
  works out of the box.

Once HTTPS works you no longer need `adb reverse` or the cable.
