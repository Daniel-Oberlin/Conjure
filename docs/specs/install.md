# Install, update, copy

How Conjure gets onto a machine, stays current there, and moves its data between machines. Linux is the
main target; macOS works and is kept working while that stays cheap (§7). Decided with Daniel on
2026-12-29: uv with a committed lock, update follows `main` only, each machine updates itself, copying
data is possible but never required, nothing starts at boot yet, no containers yet (§8). The first Linux
install is the Framework desktop (Fedora), runbook in §9; what comes after is backlogs/install.md.

---

## 1. The pieces

| | What it is | Where |
|---|---|---|
| `scripts/bootstrap.sh` | New machine: installs uv, makes `.venv`, hands over to `conjure.install` | the checkout |
| `python -m conjure.install` | Set up or re-check this machine; safe to rerun | `conjure/install.py` |
| `python -m conjure.update` | Pull `main`, reinstall what changed, say what to restart | `conjure/update.py` |
| `python -m conjure.migrations` | List the data upgrades pending here (they run at the world server's start) | `conjure/migrations.py` |
| `python -m conjure.data` | Export / import the library and worlds, to any folder or `host:path` | `conjure/data.py` |
| `uv.lock`, `.python-version` | The exact packages and Python every machine gets | the checkout |
| `install.json` | This machine's choices (extras, last commit) | `$XDG_STATE_HOME/conjure/` |
| `settings.local.json` | This machine's settings overrides, never synced | the config folder |

What lives where, and why the machine record is in neither of the other two folders:

- **Config** (`~/.config/conjure`): agents, `settings.json`, `ops.json`. Often a git repo shared between
  machines (Daniel's is private), so nothing machine-specific belongs in its tracked files.
- **Data** (`~/.local/share/conjure`): catalog, asset files, worlds, `applied.json`. `conjure.data`
  copies it between machines, so it isn't about one machine either.
- **State** (`~/.local/state/conjure/install.json`): which extras this machine installed. Only this
  machine.

## 2. A new machine

```bash
git clone <the conjure repo> && cd Conjure
scripts/bootstrap.sh --system                     # + --extras voice,embed,dev --config-repo <url>
```

`bootstrap.sh` installs uv into `~/.local/bin` if missing (from astral.sh), runs `uv sync --locked` to make
`.venv` with the Python pinned in `.python-version` (3.12), and execs `conjure.install` with its arguments.
`conjure.install` then, each step looking before it acts:

1. **System packages** through apt, dnf, pacman, zypper or Homebrew, for this machine's extras: git, rsync
   and Node always, espeak-ng for `voice`, PortAudio and a C compiler for `mic` (PyAudio, the host's own
   mic, is the only package in the lock built from source on Linux). It lists what is missing and the
   command; `--system` runs it (sudo).
2. **Python packages**: `uv sync --locked` with this machine's extras (`voice,dev` unless `--extras` says
   otherwise, then whatever it chose last time; `mic` is added to that default where PyAudio is already
   installed, so a machine using its host mic keeps it). On a `.venv` that pip made (every install before the
   lock), it adds `--inexact`, so packages installed there by hand (mlx on a Mac) are not removed; delete
   `.venv` and rerun for an exact copy of the lock.
3. **`.env`** from `.env.example` if absent, then made owner-only. Keys go in through the ops Keys card
   (ops.md §9) or an editor.
4. **Config**: with `--config-repo URL` and an empty config folder, cloned. In a git checkout,
   `settings.local.json` and `ops.json` are added to its `.gitignore`.
5. **Git hooks** (`core.hooksPath scripts/git-hooks`), **`npm ci`** when Node is present.
6. **Tailscale**: reports whether it is installed and up, and the `tailscale serve` line for the headset.
   It never runs `serve` itself (that publishes a port).
7. Records the choices in `install.json` and runs the doctor.

`scripts/setup.sh` still works: it now runs `bootstrap.sh --system`.

## 3. Packages and the lock

`uv.lock` pins every package for Linux and macOS, Python 3.11–3.14 (`[tool.uv] environments`; Windows is
not built, and Python 3.15 has no Linux wheels for onnxruntime, which the voice loop needs). The first
lock was seeded with the exact versions of the working dev venv, so a fresh install matches it: without
that, a fresh resolve took `mcp` 2.x, which renamed FastMCP and broke the server at import. `mcp<2` is now
stated in `pyproject.toml` too.

**torch** (only the `embed` and `vision` extras use it): on Linux the CPU build from PyTorch's own index,
on a Mac PyPI's build (Metal). The CPU build skips PyPI's multi-GB CUDA download and is what the Framework
desktop runs anyway: it has a Radeon, so there is no CUDA, and SigLIP embedding on its CPU is fast enough.
Local LLMs and VLMs on that machine go through llama.cpp, Ollama or LM Studio (`llm.py`'s local provider,
OpenAI-compatible), which use its GPU themselves.

**GPU torch is a manual opt-in, not locked.** ROCm builds (`download.pytorch.org/whl/rocm10.2`, with a
`gfx1151` package for the Framework's chip) depend on an AMD-hosted sdist that pulls one package per GPU
family, which does not lock cleanly across platforms. To try it on one machine:

```bash
uv pip install --python .venv/bin/python --reinstall torch torchvision --index-url https://download.pytorch.org/whl/rocm10.2
```

The next `uv sync` (an update that changed the lock) puts the CPU build back; repeat it after one.

## 4. Updating and data migrations

```bash
.venv/bin/python -m conjure.update            # or: ops → overview → Code → update…
.venv/bin/python -m conjure.update --check    # only how far behind origin/main
```

1. Refuses unless the checkout is on `main` with no changes to tracked files, and refuses a local `main`
   with commits origin lacks. Updating a feature branch is the developer's business.
2. Fetches and fast-forwards `origin/main`, listing the new commits.
3. `uv sync` (this machine's extras) only if `uv.lock` or `pyproject.toml` changed; `npm ci` only if
   `package-lock.json` did.
4. Pulls the config folder when it is a clean git checkout with a remote; reports, never forces.
5. Says what the next start will upgrade (from the NEW code's `conjure.migrations`), and which services
   run changed code (ops, the world server / agent / voice, the client page). It restarts nothing: ops
   owns the terminals, and only the user knows whether now is a good moment.

**Migrations run at the world server's start**, so pull plus restart is the whole upgrade:

- `migrations.prepare` runs before the catalog opens. If the catalog's schema is older than the code's
  (`PRAGMA user_version` vs `library._SCHEMA_VERSION`) or any numbered migration is pending, it copies
  the catalog (SQLite's backup API) and `users/` to `<data>/backups/<stamp>-before-migrations/` first,
  keeping the newest 10. Asset files are not copied: content-addressed, no migration rewrites one.
- The catalog opens and upgrades its own schema in place (`AssetLibrary._migrate`, unchanged).
- `migrations.run` applies each pending entry of `MIGRATIONS` in order and records its id in
  `<data>/applied.json` as it finishes; a crash leaves the rest pending, and each is idempotent. The
  four relocations the server used to call inline are entries 1–4 (pre-user world layout, the
  user-first session tree, `wld_` ids, `environment.spacePresentation`).
- **Adding one**: append `Migration(next id, "what", fn)`, `fn(data_dir) -> count changed`. Never renumber
  or remove an entry; the ids are what each data folder has recorded.

The ops overview's **Code** card shows branch, commit, and how far behind origin/main this machine is
(fetched every 30 minutes and on **check**). **update…** is enabled on a clean `main` that is behind; it
runs `conjure.update` as a job in a terminal tab (`POST /api/jobs {job: "update"}`; not in the Assets
tab's catalog job list, and it takes no catalog snapshot, since it writes no catalog).

## 5. Settings for one machine

`settings.local.json` beside `settings.json` overrides it on this machine: each top-level key it has
wins, and `preferences` merge key by key. Saving a preference (`save_preference`) writes the shared file
alone, so a local override never leaks into what is synced. Use it for paths (`data_dir`, `agents_path`)
and anything else that differs per machine.

## 6. Copying data between machines

```bash
python -m conjure.data export <folder or host:path> [--only library|worlds] [--real-person | --no-real-person]
python -m conjure.data import <folder or host:path> [--replace] [--force]
```

Never required, and nothing is hard-coded: the other end is whatever is given, a folder (a USB drive, a
share) or rsync's `host:path` over ssh. What travels: the catalog (a backup-API copy), the asset files
(rsync sends only what the other side lacks: content addressing makes a re-export cheap; measured, a
second export of the 2.4 GB dev library sent 7.5 MB), `users/` (worlds), `applied.json`, and a
`manifest.json`. Not the config folder (its own git repo), not `.env`, not thumbnails (cache).

- **Real people's avatars**: if the catalog holds any, export refuses until told `--real-person` (to your
  own machine: their consent covers private use) or `--no-real-person` (their rows, scopes and files,
  splat parts included, are removed from the copy; a world placing one shows it missing).
- **Import** refuses a data folder that already has catalog rows or worlds unless `--replace`, which
  snapshots them first. It deletes `library.db-wal`/`-shm` before putting the new catalog in place (a
  stale WAL beside a new file corrupts it), and refuses while the configured world server answers if
  the target is the configured data folder. A copy without `applied.json` (made before the migration
  record existed) removes the local one, so every migration runs on it at the next start.

Measured on the sandbox copy (2026-12-29): export 2.4 GB to a folder, import into an empty one, start a
world server on it: 1,130 rows, migrations 1–4 ran and were recorded, a snapshot taken first.

## 7. macOS

The Mac-only code is about ten lines: `mps` as the torch device in `captioner.py` and `judge.py`, the
Chrome path in `body.py`, the Tailscale app path in ops and `install.py`, an `mlx_whisper` check in the
doctor, Homebrew in `install.py`. Policy: Linux is where things are developed and checked; macOS is best
effort, with OS differences kept in `conjure/machine.py` and those few call sites. Drop macOS when a
feature needs something Linux-only (ROCm, PipeWire) and keeping the Mac path would bend the design;
removing it today would save only those lines.

## 9. Runbook: the Framework desktop, Fedora, user `doberlin` (development)

The first Linux install (decided 2026-12-29): the dev environment first, on today's ports, with cloud keys;
the working environment (`dogmaps`), other port ranges and local models come after (backlogs/install.md).
Every command runs as `doberlin` unless it says sudo.

1. **Tailscale**, with SSH so the Mac can copy data in:
   ```bash
   sudo dnf config-manager addrepo --from-repofile=https://pkgs.tailscale.com/stable/fedora/tailscale.repo
   sudo dnf install -y tailscale && sudo systemctl enable --now tailscaled
   sudo tailscale up --ssh
   sudo tailscale set --operator=doberlin      # lets doberlin run `tailscale serve` (ops --tailnet, serve.sh)
   ```
2. **GitHub access** for both repos (Conjure and the private config): `sudo dnf install -y gh && gh auth login`.
3. **The checkout and the install** (the Framework's is `~/Development/conjure`; any path works). Until `feat/install` is merged, clone that branch:
   ```bash
   mkdir -p ~/Development && cd ~/Development && gh repo clone Daniel-Oberlin/Conjure conjure && cd conjure
   git switch feat/install                      # drop once it is on main
   scripts/bootstrap.sh --system --extras voice,embed,dev \
       --config-repo https://github.com/Daniel-Oberlin/conjure-private
   ```
   `--system` installs what is missing of espeak-ng, git, rsync and Node through dnf (on the Framework:
   Node and npm). No `mic`: the Framework has no microphone; audio comes from the browser viewing ops or the world,
   or the headset (ops' voice default is `--serve --no-mic`). Add `vision` to the extras for on-device captions, `unity` for capture conversion.
4. **Keys**: the ops Keys card (step 6), or push the Mac's `.env` from the Mac (the Mac's Tailscale app
   cannot be an SSH server, so copies go Mac → Framework):
   `scp ~/Desktop/dev/Conjure/.env doberlin@<framework>:Development/conjure/.env`, then `chmod 600` it there.
   Tailscale SSH asks the tailnet's policy; the default lets your own devices in after a browser check.
   If it is off, `sudo systemctl enable --now sshd` on the Framework works the same over the tailnet.
5. **Data, from the Mac** (its checkout must have `conjure.data`, i.e. this branch). On the Mac:
   ```bash
   .venv/bin/python -m conjure.data export doberlin@<framework>:conjure-export --real-person   # or --no-real-person
   ```
   then on the Framework, with no world server running:
   ```bash
   .venv/bin/python -m conjure.data import ~/conjure-export && rm -rf ~/conjure-export
   ```
   Delete the export folder after: with `--real-person` it holds real people's avatars. The first world
   server start snapshots the data and runs the migrations (§4).
6. **Run it**: `.venv/bin/python -m conjure.ops --tailnet` (ops on the tailnet's :8070), start the world,
   agent, voice and log from the page, and `scripts/serve.sh` once for the world's https :443 on the tailnet: the headset needs it, and so
   does browser audio from any other machine (a browser grants the mic only to https or localhost). The
   headset's bookmark changes to the Framework's tailnet name.
7. **Claude Code's memory** for this project is keyed by the checkout's path. Copying
   `~/.claude/projects/-Users-daniel-Desktop-dev-Conjure/memory/` from the Mac to
   `~/.claude/projects/-home-doberlin-Development-conjure/memory/` carries it over (merge into it if a
   Claude session there has already started one).

## 8. Not now

- **Containers.** Ops supervises the services as processes in terminal tabs and runs git; voice needs the
  host's audio (PipeWire/PulseAudio passthrough); the GPU needs passthrough; and the code is edited live.
  The lock gives the reproducibility. Revisit for a deploy-only machine, or to package a GPU stack (a
  local model server) as one container beside a native core.
- **Starting at boot** (a systemd user unit for ops): declined for now.
- **Updating other machines from one.** Each machine updates itself.
