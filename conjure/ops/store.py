"""The ops dashboard's configuration: services, their profiles, and the access token.

One file, `<config_dir>/ops.json` (~/.config/conjure/ops.json). It is installation-specific — which
flags this machine runs the world server with, which users it opens CLIs as — so it lives in the user's
config root, not the checkout (docs/specs/ops.md §2).

A **service** is something ops can run: the world server, the agent server, a CLI, a shell. It is either
a Python module (`module`, run as `python -m <module> <args>`, and whose argparse flags the profile
editor reads) or a shell command (`shell`, run by zsh, else bash, else sh: procs.shell_bin). `single` services run at most one at a time —
the world server owns its port — so starting another profile of one swaps it.

A **profile** is a named way to run a service: `args` (a token list, appended to the command), `env`
(extra environment), `autostart`, and a free-text `note`.

First run seeds the built-in services, then imports `mprocs.yaml` from the checkout if there is one, so
every entry that used to be there is a profile here.
"""

from __future__ import annotations

import copy
import json
import os
import re
import secrets
import shlex
import threading
from pathlib import Path
from typing import Any

from ..config import CONFIG_DIR, ROOT

OPS_FILE = CONFIG_DIR / "ops.json"

NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,47}$")
# The page's own tabs. A single-instance service's process id is its name, and its tab would take theirs.
RESERVED = {"overview", "assets"}

#: The built-in services. Order is display order. Each starts with one `default` profile.
DEFAULT_SERVICES: dict[str, dict] = {
    "world": {"label": "World server", "module": "conjure", "single": True,
              "profiles": {"default": {"args": [], "note": "serves :8080"}}},
    "agent": {"label": "Agent server", "module": "conjure.agent_server", "single": True,
              "profiles": {"default": {"args": []}}},
    # Voice serves the browsers' audio (the World tab, a headset) by default, never the host's mic: the page
    # can be open on any machine. The host mic is an opt-in `host-mic` profile, seeded only where the `mic`
    # extra put PyAudio in.
    "voice": {"label": "Voice", "module": "conjure.voice", "single": True,
              "profiles": {"default": {"args": ["--serve", "--no-mic"],
                                       "note": "browser and headset audio (needs scripts/serve.sh off this machine)"}}},
    "cli": {"label": "CLI", "module": "conjure.cli", "single": False,
            "profiles": {"default": {"args": []}}},
    "serve": {"label": "Tailscale serve", "shell": "scripts/serve.sh", "single": True,
              "profiles": {"default": {"args": [], "note": "one-shot: publishes :443 on the tailnet"}}},
    "tunnel": {"label": "Cloudflare tunnel", "shell": "scripts/tunnel.sh", "single": True,
               "profiles": {"default": {"args": [], "note": "fallback only"}}},
    "doctor": {"label": "Doctor", "module": "conjure.doctor", "single": True,
               "profiles": {"default": {"args": [], "note": "one-shot preflight"}}},
    "log": {"label": "conjure.log", "shell": "tail -n 200 -F temp/conjure.log", "single": False,
            "profiles": {"default": {"args": []}}},
    "shell": {"label": "Shell", "shell": 'exec "${SHELL:-sh}" -i', "single": False,
              "profiles": {"default": {"args": []}}},
}

#: mprocs entry → service, by the module its command runs (or the script it calls).
_MPROCS_MODULES = {"conjure": "world", "conjure.agent_server": "agent", "conjure.voice": "voice",
                   "conjure.cli": "cli", "conjure.doctor": "doctor"}
_MPROCS_SCRIPTS = {"scripts/serve.sh": "serve", "scripts/tunnel.sh": "tunnel"}
#: Name prefixes mprocs used, stripped to make the profile name (`world-server-hands` → `hands`).
_MPROCS_PREFIXES = ("world-server", "agent-server", "voice-client", "cli-client", "unix-shell",
                    "tailscale-serve", "cloudflare-tunnel")


def _host_mic() -> bool:
    """PyAudio, which only the `mic` extra installs, is what `conjure.voice` opens the host's mic with."""
    import importlib.util
    return importlib.util.find_spec("pyaudio") is not None


def _profile(p: dict | None) -> dict:
    p = dict(p or {})
    args = p.get("args", [])
    if isinstance(args, str):
        args = shlex.split(args)
    return {"args": [str(a) for a in args],
            "env": {str(k): str(v) for k, v in (p.get("env") or {}).items()},
            "autostart": bool(p.get("autostart", False)),
            "note": str(p.get("note", ""))}


def _service(s: dict) -> dict:
    out = {"label": str(s.get("label") or ""), "single": bool(s.get("single", False))}
    if s.get("module"):
        out["module"] = str(s["module"])
    else:
        out["shell"] = str(s.get("shell") or "true")
    out["profiles"] = {n: _profile(p) for n, p in (s.get("profiles") or {}).items()}
    if not out["profiles"]:
        out["profiles"]["default"] = _profile(None)
    return out


def _clean_name(name: str) -> str:
    n = re.sub(r"[^a-z0-9._-]+", "-", name.lower()).strip("-.") or "default"
    return n[:48]


def import_mprocs(path: Path, services: dict[str, dict]) -> list[str]:
    """Fold `mprocs.yaml`'s procs into `services` as profiles. Returns what was imported, as
    `service/profile`. Unrecognised entries become profiles of `shell`-type services named after them;
    the `---` separator is skipped. Best-effort: a yaml we can't read imports nothing."""
    try:
        import yaml  # a transitive dependency; mprocs.yaml is the only yaml we read
        procs = (yaml.safe_load(path.read_text()) or {}).get("procs") or {}
    except Exception:  # noqa: BLE001 — no yaml, or not mprocs: nothing to import
        return []
    done: list[str] = []
    for name, spec in procs.items():
        if not isinstance(spec, dict) or name.strip("-") == "":
            continue
        cmd = spec.get("shell") or ""
        if isinstance(cmd, list):
            cmd = " ".join(cmd)
        cmd = re.sub(r"^\s*source\s+scripts/activate\s*&&\s*", "", cmd).strip()
        svc, args = None, []
        m = re.match(r"^python3?\s+-m\s+(\S+)\s*(.*)$", cmd)
        if m and m.group(1) in _MPROCS_MODULES:
            svc, args = _MPROCS_MODULES[m.group(1)], shlex.split(m.group(2))
        elif cmd.split(" ")[0] in _MPROCS_SCRIPTS:
            svc, args = _MPROCS_SCRIPTS[cmd.split(" ")[0]], shlex.split(cmd)[1:]
        elif re.match(r"^(exec\s+)?(zsh|bash|\S*\$\{?SHELL\S*)(\s+-i)?$", cmd):
            svc = "shell"
        prof = name
        for pre in _MPROCS_PREFIXES:
            if prof == pre:
                prof = "default"
            elif prof.startswith(pre + "-"):
                prof = prof[len(pre) + 1:]
        prof = _clean_name(prof)
        if svc is None:                                       # an arbitrary command: its own service
            svc = _clean_name(name)
            services.setdefault(svc, {"label": name, "shell": cmd, "single": False,
                                      "profiles": {}})
            prof = "default"
        entry = _profile({"args": args, "autostart": spec.get("autostart", False)})
        target = services[svc]["profiles"]
        same = next((n for n, p in target.items() if p["args"] == entry["args"]), None)
        if same is not None and (same == prof or not entry["args"]):
            target[same]["autostart"] |= entry["autostart"]
            continue                                          # the seeded default, or a second identical shell
        if prof in target and target[prof]["args"]:
            prof = f"{prof}-{len(target)}"
        target[prof] = entry
        done.append(f"{svc}/{prof}")
    return done


class Store:
    """The ops.json file, read once and written whole on every change (it is small)."""

    def __init__(self, path: Path = OPS_FILE, root: Path = ROOT) -> None:
        self.path = path
        self._lock = threading.Lock()
        self.imported: list[str] = []
        if path.exists():
            raw = json.loads(path.read_text())
        else:
            raw = {"services": {n: _service(s) for n, s in copy.deepcopy(DEFAULT_SERVICES).items()}}
            if _host_mic():
                raw["services"]["voice"]["profiles"]["host-mic"] = _profile(
                    {"args": ["--serve"], "note": "this machine's own mic and speaker, plus browsers"})
            mp = root / "mprocs.yaml"
            if mp.exists():
                self.imported = import_mprocs(mp, raw["services"])
        self.token: str = raw.get("token") or secrets.token_urlsafe(24)
        self.services: dict[str, dict] = {n: _service(s) for n, s in (raw.get("services") or {}).items()}
        self.save()

    # ---- persistence
    def save(self) -> None:
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps({"token": self.token, "services": self.services}, indent=2) + "\n")
            os.chmod(tmp, 0o600)                          # it holds the access token
            tmp.replace(self.path)

    def public(self) -> dict:
        """Everything but the token, for the browser."""
        return {"services": self.services}

    # ---- edits (each validates, applies, saves; raises ValueError with a message for the UI)
    def service(self, name: str) -> dict:
        if name not in self.services:
            raise ValueError(f"no service {name!r}")
        return self.services[name]

    def put_service(self, name: str, spec: dict[str, Any]) -> None:
        if not NAME_RE.match(name):
            raise ValueError("a service name is lowercase letters, digits, '.', '_' or '-'")
        if name in RESERVED and name not in self.services:
            raise ValueError(f"{name!r} is the name of one of the page's own tabs")
        old = self.services.get(name)
        spec = dict(spec)
        spec.setdefault("profiles", (old or {}).get("profiles") or {})
        if not spec.get("module") and not spec.get("shell"):
            raise ValueError("a service needs a module or a shell command")
        self.services[name] = _service(spec)
        self.save()

    def delete_service(self, name: str) -> None:
        self.service(name)
        del self.services[name]
        self.save()

    def put_profile(self, service: str, name: str, spec: dict[str, Any], rename_from: str | None = None) -> None:
        if not NAME_RE.match(name):
            raise ValueError("a profile name is lowercase letters, digits, '.', '_' or '-'")
        profs = self.service(service)["profiles"]
        if rename_from and rename_from != name:
            if name in profs:
                raise ValueError(f"{service} already has a profile {name!r}")
            profs.pop(rename_from, None)
        profs[name] = _profile(spec)
        self.save()

    def delete_profile(self, service: str, name: str) -> None:
        profs = self.service(service)["profiles"]
        if name not in profs:
            raise ValueError(f"no profile {service}/{name}")
        if len(profs) == 1:
            raise ValueError("a service keeps at least one profile; delete the service instead")
        del profs[name]
        self.save()
