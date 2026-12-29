# Ops — the dashboard that runs Conjure

**Living spec.** Describes what is built and how it behaves today.

`python -m conjure.ops` is a web replacement for the mprocs setup. It starts, stops and swaps the
Conjure servers under named profiles, opens CLIs and shells as browser terminals, shows what is live:
world, space, agent, LLM, and who is connected, and browses the asset library, clips included (§7). Code:
[`conjure/ops/`](../../conjure/ops/).

```bash
python -m conjure.ops                  # http://127.0.0.1:8070/?token=…  (the link is printed)
python -m conjure.ops --tailnet        # also publish https://<mac>.<tailnet>.ts.net:8070/ for another computer
```

It is its own process, not a route on the world server, because it must outlive the world and agent
servers it restarts. When it exits it stops everything it started.

---

## 1. Services and profiles

A **service** is something ops can run. It is either

- a **Python module** — `module`, run as `python -m <module> <args>` with the interpreter ops runs on
  (so the venv), whose argparse flags become the profile form (§3); or
- a **shell command** — `shell`, run by `zsh -c` (else `bash`, else `/bin/sh`: Fedora has no zsh) in the
  checkout with the venv first on `PATH`.

`single` services run at most one at a time: the world server owns its port, so starting another profile
of it **swaps** (stop, then start). Others (CLI, shell, the log tail) run as many as you open.

A **profile** is a named way to run a service: `args` (a token list appended to the command), `env`
(extra environment variables), `autostart` (start when ops starts — for a single service, the first such
profile), and a free-text `note`.

Built-in services, seeded on first run: `world` (`conjure`), `agent` (`conjure.agent_server`), `voice`
(`conjure.voice`), `cli` (`conjure.cli`), `serve` (`scripts/serve.sh`), `tunnel` (`scripts/tunnel.sh`),
`doctor` (`conjure.doctor`), `log` (`tail -F temp/conjure.log`), `shell` (your login shell, `$SHELL -i`). All of them,
built-ins included, can be edited or deleted, and new ones added. Voice's `default` profile is `--serve --no-mic`: audio
comes from whichever browser is viewing (the World tab's hold-T, §8) or a headset, not the server's own
mic, so it works with the page open on any machine (off this one it needs `scripts/serve.sh`'s https). Where
the `mic` extra is installed (install.md §2) a `host-mic` profile (`--serve`) is seeded beside it. Seeding
happens only when `ops.json` does not exist yet; an existing one keeps its profiles.

## 2. Where the configuration lives

`<config_dir>/ops.json` (default `~/.config/conjure/ops.json`, per [config.md](./config.md) §1). It is
installation-specific: which flags this machine runs the world server with, which users it opens CLIs as.
So it lives in the user's config root, not in the checkout. It holds the access token, so it is written
`0600`.

**First run** seeds the built-in services and then imports `mprocs.yaml` from the checkout, if there is
one. Each mprocs entry becomes a profile: a `python -m <module>` command maps to that module's service,
the name loses its mprocs prefix (`world-server-hands` → `world/hands`), a second identical shell is
dropped, the `---` separator is skipped, and any other command becomes a service of its own. After that,
ops.json is the only source; mprocs.yaml is never read again.

## 3. The profile form

The editor builds its form from the module's own parser. Ops runs the module in a child interpreter with
`ArgumentParser.parse_args` / `parse_known_args` patched to dump the parser's actions as JSON and exit
before `main()` does anything (`conjure/ops/flags.py`). So a flag added to an entry point shows up in the
editor with its help, default, choices and argument group, and ops needs no change. It is a child
process, not an import: voice pulls in torch, and a module that fails to import must not take the
dashboard down. Results are cached per module, keyed on the source file's mtime.

Switches become checkboxes, flags with `choices` become selects, and everything else becomes a text
field whose placeholder is the default. Tokens the form can't place (unknown flags, `nargs` lists) stay
in **Other arguments**, verbatim. Shell services have no parser, only that field.

## 4. Processes and terminals

Every process, server or REPL, runs on its own **pseudo-terminal** (`conjure/ops/procs.py`). That keeps
`conjure.cli`'s prompt_toolkit line editor exactly as it is in a real terminal and keeps colour on. The
browser renders the PTY stream with xterm.js (vendored under `conjure/ops/static/vendor/`, MIT). A
megabyte of scrollback is kept per process and replayed to any viewer that attaches, so a reload loses
nothing. Several viewers can watch and type into the same process.

Each child leads its own session and process group. **Stop** sends SIGINT to the group (what Ctrl+C in
mprocs did), then SIGTERM after 5 s, then SIGKILL after 3 s more. An exited process stays as a tab with
its exit code and output until you close it. **Restart** reruns the same command in the same tab.

**Open a terminal** starts `conjure.cli --user <name>` (its `default` profile plus the user), optionally
with `--open-shell`, or a shell. The user list comes from the data directory's `users/`.

## 5. Status

Ops polls every 2 s and pushes the whole state (processes, config, status) to every open page over one
websocket (`/api/events`). It reads two endpoints that exist for it. Both are read-only.

- **World server `GET /admin/clients`**: one row per open render socket (`/ws`), with its connection id,
  user, connect time, client kind (`page` unless it sent a `hello`), user agent, `state` (`joined`, or
  `refused` by a private session), whether it holds the space, when it last sent presence and presence
  from XR (`in_xr` = within the last 5 s), and the floor its user stands on. It also carries
  `_live_state()`. Backed by `server._client_info`, bookkeeping that nothing else decides on.
- **Agent server `GET /status`**: host user, active agent and LLM, the roster with each LLM's model,
  `turn_active` / `resuming` / `folding`, `external_mind`, the loaded session, the last followed world
  state, context stats, and every connection (user, kind, shell mode, bumped, speech engine, permitted).

Against a world or agent server that predates these, ops falls back to `/state` and `/health` and says
the server is too old to list more. Ops also reads, every 15 s, the git branch and commit (shown in
amber off `main`, because every branch shares the live data), the tailnet name and its `tailscale serve`
table (for the headset links), and the user list.

The overview shows: **Live** (world, visibility, scope, session, space, owner, agent/visitor, serves),
**Agent** (agent, turn state, context size, roster with the active LLM marked), **People** (each user's
render clients and conversation clients side by side), **Headset links** (the tailnet world URL per
user), and **Processes**.

## 6. Access

Every route except `/login` needs the token: as the `conjure_ops` cookie (HttpOnly, SameSite=Strict,
90 days), a `Bearer` header, or `?token=` on a link, which sets the cookie and redirects to drop it from
the URL. Websockets take the cookie. There is no loopback exemption. A terminal here is a shell on this
machine, and behind `tailscale serve` every request arrives from loopback, so loopback proves nothing.
`--new-token` replaces the token and signs every browser out.

Ops binds `127.0.0.1:8070`. To reach it from another computer, `--tailnet` publishes it with
`tailscale serve --https=8070` (Tailscale encrypts it, and only the tailnet can reach it). It refuses to
take over an https port that already points elsewhere. Don't put ops behind the cloudflared tunnel: that
one is public.

## 7. Assets — the catalog, every owner at once

The **assets** tab sits beside the overview: the whole library ([library.md](./library.md)), every owner in
one view, with an owner filter rather than a page per namespace. It is the operator's view, so there is no
scope wall here: the director's reads are walled by agent (library.md §5), and this is the other side of that
line. It browses and previews (§7.2–7.4), curates and deletes (§7.5) and adds (§7.6). Code:
`conjure/ops/static/assets.js` (the tab) and `assets3d.js` (the 3D previews).

### 7.1 Where the data comes from

The world server owns the catalog and keeps it consistent (search indexes, aliases, ownership), so ops never
opens `library.db` itself. The page calls `GET /api/world/<path>`, which ops forwards to the world server.
Reads are forwarded only for these paths (`WORLD_READS`, `WORLD_READS_MORE` in `conjure/ops/server.py`); the
writes are listed in §7.5 and §7.6:

| Path | What it returns |
|---|---|
| `admin/assets` | one page of the catalog + facet counts (`library.browse` / `facets`) |
| `admin/assets/<id>` | one asset in full: the row, attributes, owners, aliases, links, what it replaced, its file, where it is placed |
| `admin/assets/<id>/skeleton` | a clip's stick-figure drawing plan (§7.3) |
| `admin/assets/<id>/clips?all=` | the clips offered to play on a model, ranked, with what was left out counted (§7.3) |
| `admin/assets/<id>/thumb?w=` | a WEBP of an image-kind asset, 160/320/640 wide |
| `admin/assets/<id>/thumb?rev=` | a model's or clip's rendered thumbnail, or 404 until the page has drawn one; **PUT** stores one (§7.4) |
| `admin/polypizza?q=&which=` | the Poly Pizza collection folder, model by model, with the row each became (§7.6) |
| `admin/polypizza/file?cid=` | a collection model's GLB, read in place, for its preview |
| `assets/<id>` | the asset's bytes |

Everything else answers 404, including any path with a `..` segment. The world server's `/admin` routes trust
whoever calls them, so the ops token is what guards them here. `Range` passes through in both directions,
because an `<audio>` element seeks with it: Chrome cannot set `currentTime` on an mp3 without a 206, and the
clip viewer's voice sync is a seek. When the world server is down the tab says so.

**Thumbnails live in the disposable cache** (`<cache_dir>/thumbs/<id>-<w>.webp`), never in the asset store.
`gc` reads that directory, and a skybox can be 8K wide, so the grid would otherwise load megabytes per tile. An
id is a content address, so a thumbnail never goes stale. Models and clips are drawn by the page (§7.4).

### 7.2 The view

A search box (a substring over label, prompt, query, tags, notes and id: no tokenizer, so it finds what you
typed), an owner select (each user, then each of their scopes; a grant counts, library.md §5a), sort, favorites
only, and **retired**, which shows superseded rows (tombstones) *instead of* live ones. Kind chips carry counts.
Pictures, models and clips show as a grid; audio and sets as a list, until you pick one yourself.

**The link holds the view.** `#assets/<id>?kind=animation&q=jane&view=list` reopens exactly that, so a view can
be bookmarked or sent.

The detail panel shows a preview (§7.3), then **where it is used**, then **links**, about, attributes and
parameters.

- **Where it is used** walks every document under `users/` for an `/assets/<id>` string, the same walk `gc`
  uses (`namespace.asset_uses`). It reports each world by name and path, which entities in it hold the reference,
  and whether its *environment* does (a surface's styling lives there). It reads the disk, so the live world shows
  up within one autosave, and the panel says so.
- **Links** are grouped by type and direction (`→ voiced_by`, `← shipped_with`). Each one opens the asset at the
  other end, and an edge whose other end is gone shows as such.
- **A real person's avatar** carries a banner: their consent covers private use only.

**Search as the director.** The second select beside the search box runs the director's own search
(`search_library`, `/library/search`) as one agent would, instead of the catalog's keyword filter:
`GET admin/search?q=&scope=&kind=` returns its candidates, staged alias → exact → keyword → semantic, each
card tagged with the stage that found it (and the vector distance for a semantic hit), under the
confidence tier the director acts on (strong: it reuses the top hit; weak: it offers them; none: it makes
something new). The banner also lists what the agent's rejections hid for that request, and the Poly Pizza
collection models it would be offered. Only that agent's wall applies: its own assets, its agent's public
ones, and grants. The owner, order, favorite and retired filters do not apply in this mode and are dimmed;
the kind chips still do. Measured in the sandbox: "chair" as builder, strong, Chair (exact) then four
semantic near-misses; the first search waits for the embedding model to load.

### 7.3 Previews

| kind | preview |
|---|---|
| image, photo | the 640 thumbnail, linked to full size |
| skybox, grounded skybox | the panorama from inside, as the room shows it: drag to look around, the wheel zooms (field of view). A skybox is A-Frame's `<a-sky>` (a back-faced sphere mirrored in x, so "ahead" is the client's −Z); a grounded one is the client's ground-projected dome (three's `GroundedSkybox`, height 1.6 m and radius 30 m unless the row says otherwise), seen from eye height |
| audio | an audio player |
| model | a three.js turntable, framed on the bounding box, with a **clip picker** (below). A model with clips of its own plays the first, as before |
| splat avatar | the Gaussians themselves, at rest, on a turntable (Spark, as in the headset). Buttons switch between the row's builds (full / 80k / 40k) **in the same view**: only the splats are swapped, and the old ones stay up until the new ones are ready, so a build can be compared from wherever the camera is |
| animation | a **stick figure** (below) |
| set | its parts, counted by kind |

**A clip plays on its own skeleton.** A clip GLB has no mesh and no skin, but it carries its authoring rig's
nodes: hierarchy, rest pose, and a track per bone. So three.js plays it as it is, and the page draws a cylinder
per bone and a sphere per joint each frame. `conjure/skeleton_view.py` tells the body apart from the rest of the
rig:

- **The bold layer is the humanoid map** (`figures.best_humanoid`). Each mapped bone joins its nearest mapped
  ancestor. Left is orange, right blue, and the clip's most active bone (`dominant`) pink. A bone's segment runs
  from its own joint to its child, so `leftHand` lights the fingers, not the forearm.
- **The faint layer is every other animated bone**: skirt, hair, breast. It can be toggled off. A node with no
  channel (a mesh holder) is left out, and so is any bone longer than 0.6 × the figure's height: rig plumbing such
  as IK targets, which only ever draws a stalk back to the origin.
- **A map refused by validation falls back to names.** `validate()` checks that the *rest* pose stands upright,
  which retargeting needs and a preview does not. Blondie's and Bianca's 21 clips use their opening frame as the
  rest, and that frame lies down, so their map is refused although every name matches. The preview uses the
  name map (`figures.clip_name_map`, the same fallback the rig signature now takes) and says that it did.
- **A retargeted clip is drawn on its source.** A retargeted clip is 21 flat rotation tracks keyed to the target's
  bone names, with no hierarchy and no rest pose. The same performance lives, with its skeleton, in the clip it was
  made from (`retargeted_from`), so that is what plays, with a note.
- **Bones are addressed by node index**, never by name: GLTFLoader renames `clavicle.L` to `clavicleL`.
- **The playback rules are `figure-clip.js`'s:** no track may write a scene-root node (a cc-base `RootNode`
  carries a 0.01 unit scale), and a scale track that never changes is dropped.
- **No unit is assumed.** The camera frames a bounding box sampled across the whole clip, the floor sits at the
  lowest joint the clip ever reaches, and the pelvis path is traced on it.
- **The voice follows the clip clock.** A clip with a `voiced_by` audio plays it in sync, re-seeking when the two
  drift more than 0.15 s apart and pausing once the audio has ended, because one mp3 can voice several clips and
  can be shorter than this one. Measured through the proxy: clip 2.97 s against audio 2.96 s after three seconds;
  after a seek to 20 s, 21.48 against 21.45.

Controls: play/pause (space bar), scrub, speed, loop, other bones, path, follow (the camera tracks the pelvis).

**Fullscreen: the preview alone, over the whole browser window.** Double-click a result, or the preview,
to open it. The side, top and bottom bars are covered, and the preview (canvas, picture or player, with its
controls) fills the window; a picture shows at full size rather than the 640 thumbnail. A small label gives
the name and position. Left and right step through the results without leaving it. Escape leaves it from
anywhere, even with the clip picker focused, and so does another double-click on the preview. It is
separate from ⤢, which only widens the panel.

**The keyboard walks the results.** Arrows move the selection as the results are laid out: left and right
one card, up and down one row of the grid (one row of the list). Widened (⤢), the panel covers the results,
so left and right step through them in order and it stays widened; Escape narrows it. Arrows are left alone
while a field has focus (the search box, the clip scrubber) or a modifier is held.

**Playing clips on a model.** Under a model's preview, mesh or splat, a picker lists the clips that can play
on it, with play/pause (space bar), scrub, speed and the clip's voice in sync. The list comes ranked from
`/admin/assets/<id>/clips` (`conjure/clip_choice.py`, over `library.clips_for_model`):

1. **in the file**: the model's own animations;
2. **shipped with it** (`shipped_with`), always, whatever they are, in slot order (`2_idle` before `10_idle`);
3. **fits its rig**: clips authored on a rig with the same signature, by use, then kind (idle, action,
   speaking, rough), voiced before silent, then slot order;
4. **retargeted for it**: rewritten onto this rig from another, last because the rewrite keeps only the
   humanoid's bones. A **stale** one (made by an older converter, below the current `RETARGET_REV`) is left
   out: the room never reuses it;
5. **can be retargeted (another rig)**: original clips on other signatures, filtered like the fits and minus
   any already retargeted for this rig. Choosing one plays nothing; it offers **retarget it for this
   figure**, an explicit action (`POST admin/assets/<id>/retarget {clip}`) that runs the room's own
   conversion (`_make_retarget`, shared with `/figure/clip`), catalogs the clip for the figure's owner with
   the source's voice, and plays it with the converter's caveats. Already made by the current converter, the
   existing row is returned and nothing runs. Measured: akari's `1_idle` for bikini2 in 16 s end to end,
   53 of 53 tracks bound, with its voice. A figure with no humanoid map (Tamaki) gets no such group, and the
   picker says why.

**by move / by performer** beside the picker (remembered in the browser): by move is the ranked order
above; by performer splits each long group (8 or more) into one list per performer, most clips first, so
"323 clips, mostly `1_idle` by different people" reads as 17 short lists of one person's moves (bikini2,
measured). Ordering by how alike two bodies are is still in the backlog.

**⇆ compare…** (a mesh figure, not a splat: two Gaussian viewers at once are too heavy) plays a second
clip beside the first, on a second viewer of the same file: the preview splits in two, each pane labelled
with its clip, and play, pause, scrub (in seconds, clamped to each clip's length) and speed drive both;
each loops on its own length. The question it answers is "which of the 14 `1_idle`s"; retargetable clips
are not offered (they need a retarget first). Rebuilding the bar (by move / by performer, show hidden)
ends the compare. Measured in the sandbox: Akari, 2_action_1 beside 3_action_1.

**Bulk: `conjure.ctl retarget-clips A B [--commit] [--max N] [--all]`**, also the ⚙ job `retarget-clips`.
Every clip shipped with figure A, for figure B: a dry run lists each with `+` (to make) or why it is
skipped — already retargeted for B (matched by the entries' `from`, the source id), B has a move by that
name on its own rig, or the picker leaves it out (short, still, a prop, a repeat; `--all` tries those
anyway). `--commit` makes them one `admin/assets/<B>/retarget` call at a time, the picker button's own
route, so each is made as one made by hand and an existing one is reused; `--max` makes only the first N.
Same rig, or a target that cannot take retargets, stops before anything. Measured in the sandbox: Akari →
bikini2, 62 shipped, 41 to make, 21 skipped; `--max 2 --commit` made two, and the next dry run skipped them.

Left out, and counted under the picker with a link that shows them: stale retargets, clips naming a fixture (`capture_set.
wants_props`; the `(rigsig)` suffix is stripped first, since its hex can spell `bed`), clips under 1°/s of body
motion (blinks and squints: the face, or nothing), clips under 0.2 s, repeats of a performance already
listed (same label, length and activity), and clips with no file. Clips on other signatures are never
offered to play directly: they need a retarget, which writes the catalog, so that is group 5's explicit
button and never a side effect of choosing. Measured on Teacher's rig:
459 bind, 22 shipped + 271 fit + 1 retargeted are offered, and 165 are left out (119 props, 24 short, 16
repeats, 6 still).

The clip is bound the way the room binds it: `retargetClip` in `assets3d.js` ports `client/figure-clip.js`
rule for rule (keep the two in step). A splat avatar is skinned as the headset skins it: the build's
`skin.bin` is loaded when a clip is first chosen, rounded to Spark's 8-bit weights (`writeSkin`), and each
frame hands Spark every joint's move from rest, sending the bones only when one moved. Switching builds
while a clip plays skins the new build before it is shown. Measured: Teacher's `2_action` binds 226 of 564
tracks (the rest are constant scale and position), and bikini2's `1_action (9045c00ab5)` 53 of 53.
⤢ widens the panel over the results. three.js r180 is vendored under `static/vendor/three/` (MIT), with
GLTFLoader, OrbitControls and the meshopt decoder, and Spark 2.4 under `static/vendor/spark/` (MIT, the
client's own copy). r180 because Spark needs three ≥ r180; splat-lab runs the same pair.

**A splat avatar is drawn the way the headset draws it** (`SplatViewer`, after `client/splat-avatar.js`):
the GLB's skeleton is loaded, its bounds-box mesh hidden, and the `.ply` added under `splat_root` with the
client's SparkRenderer settings (`covSplats`, `accumExtSplats`, `minAlpha` 1/255) and its tight-extent
patch to Spark's vertex shader. The info line flags it if Spark's shader has moved and the patch missed. At
rest every bone matrix is the identity, so no skinning is set up; posing one with a clip is phase 4. The
half-float blend pass is not needed: it fixes 8-bit blending in the Quest's XR layer, and a desktop canvas
is already smooth. Measured on bikini2: 159,325 splats loaded in 0.9 s through the proxy. Cards show a
splat avatar's splat count, since its `tris` is the 12-triangle proxy.

### 7.4 Rendered thumbnails

**Models and clips have no picture to shrink, and the server has no GPU, so the page draws them.** The
listing says which model and clip rows already have one stored at the page's revision (`thumb`, from
`/admin/assets?thumb_rev=`), so a stored one is a plain `<img>` and nothing is probed. The rest are drawn one
at a time with the same viewer as the detail panel, in an off-screen 480×300 box at pixel ratio 1. Each is
PUT to the world server, which re-encodes it (WEBP, PNG or JPEG in; at most 1 MB and 1024 px) into
`<cache_dir>/thumbs/<id>-r<rev>.webp`.

**The order follows the view, as PhotoBrowser's does** (`thumbqueue.js`, after its `src/queue.rs`; tests in
`tests/js/thumbqueue.test.js`). Every time the results scroll or resize, the page re-plans: the cards on
screen first, then a page below, then a page above, nearest first. While nothing more urgent waits, it
reads ahead further out, two below for each one above (scrolling mostly goes down), up to `READ_AHEAD` (96)
in all. A card that leaves the plan before its turn is not drawn. Nothing is drawn while the list view is
shown, the panel is widened, or the tab is hidden. Measured scrolled to the middle of 200 clips: the 20 on
screen (76–95) were drawn first, then 96–115, then 75 down to 56.

- **A model** at rest, framed like the turntable, without its own clip. A splat avatar uses its 40k build
  and waits 45 frames for Spark's sort.
- **A clip** as the stick figure at its most expressive frame: the sample whose head, hands and feet
  (relative to the hips) are furthest from the clip's average pose. Frame 0 would show every clip as the
  same stance. The faint "other bones" layer is left out, because hair and skirt tangle at this size.
- **`THUMB_REV`** (`assets.js`) names the look. Bump it when framing, colours or the choice of frame
  change: the server keys files by revision, so every thumbnail redraws on next look. Old files are only
  cache.
- A render that fails leaves the glyph for the session, and the detail panel says why. Causes: no geometry,
  no animation, a skeleton the server refuses, or an object animation (a fan's blades: nodes that move with
  no bones between them, so there is no figure to draw).
- Measured on the dev catalog in headless Chrome (software GL): 16 model cards in ~140 s, 16 clips in 18 s.
  A real GPU is faster. Each asset is drawn once per revision, by whichever page sees it first.

The PUT is forwarded for that route only (`WORLD_THUMB_PUT`), bodies over 1 MB refused at ops as well. Only
`model` and `animation` rows take one.

### 7.5 Curating and deleting

**The tab writes through routes of its own, never the director's.** `update_asset` and `delete_asset` take
their scope from the agent (a capability, set by its MCP server), so they cannot act for an operator. The
`/admin/assets/<id>/…` writes are told nothing about scope and act on the row as it is, whoever owns it. Ops
forwards a POST only for these, each with a size limit (`WORLD_WRITES`), and the world server checks every
field again:

| POST | What it does |
|---|---|
| `admin/assets/<id>/update` | sets label, tags, `query` ("matches"), notes, kind, rating (0 clears it), favorite, public; pins an alias (`default_for`) or a rejection (`reject_for`); `unalias` / `unreject` lift one; `share` / `unshare` grant or revoke an owner (below) |
| `admin/assets/<id>/delete` | without `confirm`, the plan: links, aliases, owners, retired rows it replaced, and where it is placed. With it, a snapshot, then the delete |
| `admin/gc` | the `gc` report: unreferenced files, and rows whose file is gone |
| `admin/gc/sweep` | the sweep, with a snapshot first when it drops rows |
| `admin/assets/<id>/retarget` | retarget a clip for this model's rig (§7.3); writes one clip row, no snapshot (it deletes nothing) |
| `admin/retargets/remove` | delete every stale retarget, behind a snapshot (below) |
| `admin/assets/bulk` | one change over a selection (below), behind one snapshot |
| `admin/assets/<id>/place` | put it in the live world (§7.7) |
| `admin/snapshots/restore` | put a snapshot back as the catalog (§7.8) |

- **Every destructive or bulk write takes a snapshot first** (decided 2026-12-27, instead of soft-delete
  with undo). The whole catalog is copied with SQLite's backup API, never `cp` (it runs in WAL mode), to
  `<data_dir>/snapshots/library-<why>-<time>.db`. The newest 40 that the server made are kept; hand-made
  copies beside `library.db` are never touched. ⚙ tools restores one (§7.8). A gc sweep of files alone takes none: a snapshot holds rows, not bytes.
- **Delete** removes the row, its search entry, aliases, links and vector, and leaves the file for `gc`,
  since a placed entity can still draw it. The confirmation names the worlds it is placed in: those keep
  drawing it, but lose its title, licence and attributes. A retired row (a tombstone, library.md
  "Supersession") cannot be deleted, and the button says so. Deleting a retarget says that its source
  stays and that a figure on that rig playing the source again makes a fresh one.
- **Owners** (✎ edit): the creating scope (`assets.scope`, provenance) always sees its asset and cannot be
  removed; any other agent scope can be shared with (`library.grant`, exact: one scope, widening nothing)
  and unshared. A real person's avatar is shared only among its own user's agents, never with another user.
- **Bulk** (Cmd/Ctrl-click toggles a card into a selection, Shift-click takes a range, Esc clears): the
  panel shows the selection by kind and applies one change to all of it, adding or removing tags, rating,
  favorite or visibility, or deletes it. `POST admin/assets/bulk {ids, action, …}` (1–500 ids) takes one
  snapshot per change; rows that may not take it are skipped and listed, never half-changed: a real
  person's avatar is never made public, a retired row is never deleted. A delete first answers with a plan:
  counts by kind, and how many are placed in worlds on disk, found in one walk over every document
  (`namespace.assets_placed`; a walk per id would read every world once per row). Measured in the sandbox:
  4 models picked with a click, a Cmd-click and a Shift-click, tagged and untagged, delete planned.
- **A real person's avatar can never be made public from here.** The checkbox is disabled, and the server
  refuses `public: true` for any row with `attributes.real_person`.
- **Marking a real person** (✎ edit → "a real person", models only): `update {real_person: true}` sets the
  flag, makes the row private and revokes every share outside the creating user (listed as `revoked`).
  Clearing it (`false`) is for a mark made by mistake and asks first, since the avatar could then be made
  public or shared with other users.
- A rejection's other end is a query, not an asset, so the detail lists `rejects` apart from the links.
- **Stale retargets** (`GET admin/retargets`, ⚙ tools): retargeted clips the room never reuses, because
  they were made by an older converter (its lookup asks for the current `RETARGET_REV`), have no rig
  signature, or lost their source. Listed by reason, then removed together behind one snapshot; the set is
  recomputed at removal, so a retarget made since the listing is never caught. Sources and voices are
  untouched, and a figure that plays one again gets a fresh retarget. A stale clip's detail panel says so.
  Measured on the dev catalog: 19 of 26.
- The edit form sends only the fields that changed. Curating never changes a row's owner.

### 7.6 Adding

- **Upload**: ＋ add, or drop files on the results. Each file is one `POST admin/assets/import?filename=&owner=
  [&kind=]` with the bytes as the body (up to 512 MB at ops). The same importer as `/library/import` sniffs it
  (images, photos, skyboxes, stereo pairs, GLB models and clips, audio). The owner is picked from the
  catalog's owners and remembered. Bytes already in the catalog are the same row (content addressing) and
  are left as they are, with their owner and label: importing never re-owns a row. New visual rows are
  embedded and captioned in the background, so the upload returns as soon as the row exists.
- **A splat avatar folder** (＋ add → "choose an avatar folder", or drop the folder on the results or the
  drop zone): the page keeps the folder's top-level `skeleton.json`, `avatar[_80k|_40k].ply` and
  `skin[_80k|_40k].bin` and leaves the rest (clips, meshes, renders) behind, as the CLI does. A card per
  folder takes a name (default: the folder's), an owner, notes, public, and **"Is this an avatar of a real
  person?"**, which has no default: import stays disabled until it is answered, and the server refuses a
  request without it. **check** reads the files and answers with height and splat counts, writing nothing.
  The files go as base64 JSON to `POST admin/assets/import_splat {owner, label, real_person, public, notes,
  files, dry_run}` (up to 256 MB at ops; a full avatar with both reduced variants is about 25 MB), which runs
  the import `/library/import_splat_avatar` runs (`_import_splat_avatar`), for that owner. A real person's
  avatar is cataloged private whatever public says. An avatar already in the catalog (the same skeleton
  GLB) is left as it is, with its owner and label, except that answering "yes" marks it a real person and
  private: that only narrows it. Measured in the sandbox: a 7-file, 24.5 MB folder picked through the
  folder chooser, checked and imported as a rigged figure with 3 variants in a few seconds.
- **The Poly Pizza collection** (`CONJURE_POLY_PIZZA_DIR`, 276 models today) is a second source: the
  **Poly Pizza** button lists it, filtered to "not imported" or "in the library". Each model previews on the
  turntable straight from the folder or its pack zip, and its card thumbnail is drawn but not stored (there
  is no row to keep it on). `POST admin/polypizza/import {cid, owner}` runs the extraction that placing it
  runs (`_catalog_from_collection`, shared with `place_cached_asset`), without placing it.
- **Jobs** (⚙): `reindex`, `caption`, `refresh-models [--force]`, `import-capture <name> [--commit]` and
  `retarget-clips <A> <B> [--commit] [--max N]` (§7.3)
  each open an ops terminal tab running the real command (`POST /api/jobs`, a fixed list in `JOBS`; a
  capture is a folder name under `temp/vrh`). A job that writes the catalog asks the world server for a
  snapshot first (`POST /admin/snapshot`) and does not start without one; the terminal prints its path. A
  capture import without commit is a dry run and takes none.

### 7.7 Placing in the live world

A model, image or skybox's panel has **⤓ place** (☁ **sky** for a skybox): put it in whatever world is live,
in front of someone with a live view (`GET admin/viewers`: the users whose gaze the world server holds) or
at the world's default spot. `POST admin/assets/<id>/place {near?, distance}` (0.3–10 m, level with the
person's gaze) calls the room's own `place_cached_asset`, `place_image` (billboarded) or `set_skybox`, as the
live world's scope, so their rules hold (a real person's avatar in a public world is refused, a public world
makes what it references public and says so).

- **The live world's agent must be able to see what its world holds** (agents.md §8.4), so an asset it cannot
  reach is granted to it first: one `asset_scopes` row, as a visit does, and the answer says "shared with
  …". A placement that then fails takes the grant back. A real person's avatar is never granted across scopes.
- A retired row is refused with its replacement's id; a clip is refused (it plays on a figure, §7.3).
- Measured in the sandbox: builder's Chair into claude's Japanese House, granted then placed, with the panel
  linking to the World tab.

### 7.8 Snapshots and restoring

⚙ tools lists the catalog snapshots (`GET admin/snapshots`: what took each, when, size; the newest
`_SNAPSHOT_KEEP` are kept), each with **restore…**. `POST admin/snapshots/restore {name}` first answers with
the plan: rows then and now, how many come back and how many made since go (with samples), and how many that
come back have no file any more (gc removed it: they return as rows only). With `confirm`, the current
catalog is snapshotted (`before-restore`), then `library.restore` copies the snapshot into the open
connection through SQLite's backup API: live, no restart, every reader sees the old catalog or the new one.

- Everything in the catalog goes back: rows, edits, aliases, links, shares (owners) and vectors. Worlds are
  not touched; an entity placed since keeps drawing its file, without its row.
- A restore is undoable by restoring its `before-restore` snapshot.
- The name must be a snapshot's (`library-….db` in the snapshots folder), and the file must pass SQLite's
  check and hold a catalog before anything is replaced.
- Measured in the sandbox: restoring the snapshot taken before the stale-retarget removal brought back its 19
  rows (1127 → 1146); restoring the `before-restore` snapshot went back to 1127.

## 8. World — the live world, in the page

The **◉ world** tab embeds the world server's own page, the one a headset opens, so you can be in the live
world from a desktop browser: mouse to look, WASD to move, voice through the page. It shows whatever world
is live. There is one live world per server and every client shares it; **make live…** (§8.1) changes which. Code: the world-tab section of `conjure/ops/static/ops.js`.

- **Loaded from the world server's address, never through ops.** The client is dozens of scripts, a
  websocket and audio. Forwarding that would copy the world server's whole surface into ops, which forwards
  named routes only (§7.1). The address is the world server's Tailscale https publication (`tailscale serve`,
  read into the status as for the overview's headset links), found by the world server's port. Https
  matters twice: an https ops page cannot frame an http one, and the browser grants the microphone only over
  https. With no publication and ops opened on `localhost` over http, the tab uses the world server's local
  address instead; otherwise it says why it cannot frame it.
- **As whom**: a user picker sets `?user=`, as the headset links do, remembered in the browser. There is no
  sign-in; the world page has none either. As daniel, the headset stays the source of daniel's gaze (a client
  in XR wins it, `GAZE_XR_HOLD`); as another user, you appear in the room as that user.
- **Leaving the tab unloads the page**, so a hidden tab does not stay connected (a client in the overview, a
  presence relayed to the room) or keep rendering. **keep connected** leaves it loaded instead. Measured in
  the sandbox: the client listed as joined while the tab was shown, gone 12 s after switching to the overview,
  joined again on return.
- **Talking: hold T.** A desktop page has no controller to hold `talk`, and open mode streams only inside
  AR, so before this nobody could talk from a desktop page at all, framed or not. `client/voice-link.js` now
  sends while T is held on a page that is not in an immersive session, in either activation mode (never
  while typing in a field; a lost focus releases it). The first press, or a click, takes the microphone, and
  the page says "Microphone on. Hold T to talk." Measured in the sandbox with Chrome's fake microphone,
  inside this tab's iframe (a different origin from ops): the microphone was granted to the frame, and a
  2.5 s hold sent 125 frames of 20 ms, then the 1 s silence tail.
- The iframe is allowed the microphone, camera, WebXR, autoplay, fullscreen and gamepads. **pop out** opens
  the same address in its own browser tab; ↻ reloads it. `#world` links straight to the tab.
- **Tab ids never collide with process ids.** A single-instance service's process id is its name, so the
  world server's is `world`. The World tab's id is `@world` (a service name cannot start with `@`),
  terminal panes are `term-<id>` while the fixed panes are `pane-<name>`, and a service cannot be named
  `overview` or `assets`. Found live: the first version used `world` and opened this pane on a click on
  world:default, leaving the server's terminal unreachable.

### 8.1 Make live

**make live…** opens a picker over any user's worlds, by agent and session (`GET admin/places?user=`,
private sessions marked), with the live one marked and not pickable. Switching moves every client, the
headset included, so the dialog first says who is connected and where they are now ("Moves with it: daniel
(Quest browser, in XR), now in space-2"). `POST admin/live {scope, session, world}` makes the switch that
`session` and `open` make (`_switch_to` with the session), as the operator, and answers `unchanged` for the
world already live. The embedded page follows on its own, as every client does. Measured in the sandbox:
space-2 to Japanese House (another agent's session), the frame and the status pills followed within a second.

## 9. API keys

The overview's **API keys** card shows the five keys (Anthropic, OpenAI, Google, xAI, Poly Pizza): set or
not, and the last four characters, so two keys can be told apart without showing either. **manage…** opens
a dialog to paste a new one, clear one, or **test** one. Code: `conjure/ops/keys.py`, routes in
`conjure/ops/server.py`, tests in `tests/test_ops_keys.py`.

- **Where they live does not change**: the repo's git-ignored `.env`, never `settings.json` and never
  `~/.config/conjure` (a git repository, so a key there is one commit from published). Ops is the only
  writer, and no other server has a route that touches a secret.
- **Values go in and never come out.** `GET /api/keys` returns name, label, which services read it, set,
  last four and `shadowed`; the value never reaches the page. `POST /api/keys/<NAME> {value}` saves (or with
  none clears) that variable's own line: comments, order and every other line stay, a duplicate assignment
  is dropped, the write is atomic, and the file becomes owner-only (0600; it was 0644 on the dev machine,
  and the card says so until a save fixes it). Ops' log records the change, never the value.
- **Test**: `POST /api/keys/<NAME>/test {value?}` makes one read-only call to the key's provider (its model
  list; Poly Pizza's search), with the typed key or the saved one, and answers accepted, rejected (401/403),
  rate-limited (429, which still means accepted), or the provider's error with the key cut out of it.
  Google's key goes in a header, never the URL.
- **A change reaches a process when it restarts**, so a save lists the running services that read the key
  (agent and world for the model keys, voice too for xAI, world for Poly Pizza) with a **restart them**
  button.
- **`.env` as it is now, for everything ops starts** (`child_overrides`). Ops loads `.env` into its own
  environment at start and its children inherit it, and `load_dotenv` never overrides an inherited
  variable. So before this, a key changed in `.env`, by this card or by hand, reached nothing until ops
  itself restarted: a restarted agent got the value ops read at ITS start. Now each new process gets the file
  as it is for every variable `.env` supplied at ops' start (keys and settings alike). A variable the shell
  exported, which `.env` never supplied, still wins as before; the card marks such a key "shell overrides
  .env", since editing the file cannot change it.
- **Writes check where they come from**: a request with an `Origin` must be from this page's own host; one
  without must carry the token as a bearer (a script), not ride the cookie. On top of the token and its
  same-site cookie, as everywhere in ops.

