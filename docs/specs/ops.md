# Ops — the dashboard that runs Conjure

**Living spec.** Describes what is built and how it behaves today.

`python -m conjure.ops` is a web replacement for the mprocs setup. It starts, stops and swaps the
Conjure servers under named profiles, opens CLIs and shells as browser terminals, and shows what is live:
world, space, agent, LLM, and who is connected. Code: [`conjure/ops/`](../../conjure/ops/).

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
- a **shell command** — `shell`, run by `/bin/zsh -c` in the checkout with the venv first on `PATH`.

`single` services run at most one at a time: the world server owns its port, so starting another profile
of it **swaps** (stop, then start). Others (CLI, shell, the log tail) run as many as you open.

A **profile** is a named way to run a service: `args` (a token list appended to the command), `env`
(extra environment variables), `autostart` (start when ops starts — for a single service, the first such
profile), and a free-text `note`.

Built-in services, seeded on first run: `world` (`conjure`), `agent` (`conjure.agent_server`), `voice`
(`conjure.voice`), `cli` (`conjure.cli`), `serve` (`scripts/serve.sh`), `tunnel` (`scripts/tunnel.sh`),
`doctor` (`conjure.doctor`), `log` (`tail -F temp/conjure.log`), `shell` (`zsh -i`). All of them,
built-ins included, can be edited or deleted, and new ones added.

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
with `--open-shell`, or a `zsh`. The user list comes from the data directory's `users/`.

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
