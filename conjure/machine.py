"""This machine's install: what was installed, how to sync it, which package manager it has
(docs/specs/install.md). Shared by `conjure.install` and `conjure.update`.

The record lives in `$XDG_STATE_HOME/conjure/install.json` (default `~/.local/state/conjure/`): it is about
this machine, so it belongs neither in the config folder (often a git repo shared between machines) nor in
the data folder (which `conjure.data` copies from machine to machine)."""
from __future__ import annotations

import json
import os
import platform
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Optional

ROOT = Path(__file__).resolve().parent.parent
#: The optional-dependency groups an install may choose (pyproject.toml). `voice` and `dev` by default:
#: the voice loop, and the test tools the pre-push hook runs.
EXTRAS = ("voice", "embed", "vision", "unity", "dev")
DEFAULT_EXTRAS = ("voice", "dev")
#: Update follows this branch only.
BRANCH = "main"


def state_dir() -> Path:
    base = os.environ.get("XDG_STATE_HOME", "").strip()
    return (Path(base) if base else Path.home() / ".local" / "state") / "conjure"


def state_file() -> Path:
    return state_dir() / "install.json"


def load_state() -> dict:
    try:
        data = json.loads(state_file().read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_state(**fields) -> Path:
    path = state_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {**load_state(), **fields, "updated": time.strftime("%Y-%m-%d %H:%M:%S")}
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n")
    tmp.replace(path)
    return path


def parse_extras(text: str) -> list[str]:
    """`"voice,embed"` → ["voice", "embed"]; ValueError naming any unknown group."""
    out = [x.strip() for x in text.split(",") if x.strip()]
    bad = [x for x in out if x not in EXTRAS]
    if bad:
        raise ValueError(f"unknown extra {', '.join(bad)} (choose from {', '.join(EXTRAS)})")
    return list(dict.fromkeys(out))


def uv_bin() -> Optional[str]:
    return shutil.which("uv") or next((str(p) for p in (Path.home() / ".local/bin/uv", Path.home() / ".cargo/bin/uv")
                                       if p.is_file()), None)


def venv_made_by_uv(venv: Optional[Path] = None) -> bool:
    """A venv uv made says so in pyvenv.cfg. One made by `python -m venv` + pip (every install before the
    lock) may hold packages installed by hand (mlx on a Mac, say) that an exact sync would remove."""
    venv = venv or ROOT / ".venv"                 # looked up at call time (tests point ROOT elsewhere)
    try:
        return any(line.startswith("uv =") for line in (venv / "pyvenv.cfg").read_text().splitlines())
    except OSError:
        return False


def sync_argv(extras: list[str], uv: str) -> list[str]:
    """`uv sync` for these extras. `--inexact` on a venv uv did not make, so nothing installed by hand in it
    is removed; a uv-made venv is synced exactly to the lock."""
    argv = [uv, "sync", "--locked", *[f"--extra={e}" for e in extras]]
    if (ROOT / ".venv").exists() and not venv_made_by_uv():
        argv.append("--inexact")
    return argv


def os_name() -> str:
    return {"Darwin": "macos", "Linux": "linux"}.get(platform.system(), platform.system().lower())


#: System packages by package manager, by their real package names (the check asks for exactly these): the
#: voice loop's audio (PortAudio) and speech (espeak-ng, which Kokoro uses for phonemes), a C compiler
#: (PyAudio ships only as source on Linux, so `uv sync` builds it against PortAudio's headers), git, rsync
#: (conjure.data), Node for the JS tests. Fedora names npm `nodejs-npm`.
SYSTEM_PACKAGES = {
    "apt": ["portaudio19-dev", "espeak-ng", "build-essential", "git", "rsync", "nodejs", "npm"],
    "dnf": ["portaudio-devel", "espeak-ng", "gcc", "git", "rsync", "nodejs", "nodejs-npm"],
    "pacman": ["portaudio", "espeak-ng", "gcc", "git", "rsync", "nodejs", "npm"],
    "zypper": ["portaudio-devel", "espeak-ng", "gcc", "git", "rsync", "nodejs", "npm"],
    "brew": ["portaudio", "espeak-ng", "node"],
}


def package_manager() -> Optional[str]:
    if os_name() == "macos":
        return "brew" if shutil.which("brew") else None
    for pm in ("apt-get", "dnf", "pacman", "zypper"):
        if shutil.which(pm):
            return "apt" if pm == "apt-get" else pm
    return None


def install_argv(pm: str, packages: list[str]) -> list[str]:
    sudo = [] if pm == "brew" or os.geteuid() == 0 else ["sudo"]
    return {
        "apt": [*sudo, "apt-get", "install", "-y", *packages],
        "dnf": [*sudo, "dnf", "install", "-y", *packages],
        "pacman": [*sudo, "pacman", "-S", "--needed", "--noconfirm", *packages],
        "zypper": [*sudo, "zypper", "--non-interactive", "install", *packages],
        "brew": ["brew", "install", *packages],
    }[pm]


#: A package whose job is a command counts as present when the command is on PATH, whatever package
#: provided it: Fedora installs `git-core`, not `git`, and a Node from nvm is no package at all.
PROVIDES_COMMAND = {"git": "git", "rsync": "rsync", "gcc": "gcc", "build-essential": "gcc", "nodejs": "node",
                    "node": "node", "npm": "npm", "nodejs-npm": "npm", "espeak-ng": "espeak-ng"}


def missing_packages(pm: str) -> list[str]:
    """The SYSTEM_PACKAGES for `pm` not installed yet: a command-providing one by its command on PATH, the
    rest (libraries and their headers) by asking the package manager."""
    want = [p for p in SYSTEM_PACKAGES[pm] if not (p in PROVIDES_COMMAND and shutil.which(PROVIDES_COMMAND[p]))]
    probe = {
        "apt": lambda p: ["dpkg", "-s", p],
        "dnf": lambda p: ["rpm", "-q", p],
        "zypper": lambda p: ["rpm", "-q", p],
        "pacman": lambda p: ["pacman", "-Q", p],
        "brew": lambda p: ["brew", "list", "--versions", p],
    }[pm]
    out = []
    for p in want:
        try:
            r = subprocess.run(probe(p), capture_output=True, timeout=60)
            if r.returncode != 0 or (pm == "brew" and not r.stdout.strip()):
                out.append(p)
        except (OSError, subprocess.TimeoutExpired):
            out.append(p)
    return out


def git(*args: str, cwd: Optional[Path] = None, check: bool = False) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=cwd or ROOT, capture_output=True, text=True, check=check)


def run(argv: list[str], cwd: Optional[Path] = None) -> int:
    """Run a command with its output going straight to the terminal; its exit status."""
    print("  $ " + " ".join(argv), flush=True)
    return subprocess.run(argv, cwd=cwd or ROOT).returncode


def python() -> str:
    """The venv's interpreter if there is one, else this one."""
    p = ROOT / ".venv" / "bin" / "python"
    return str(p) if p.exists() else sys.executable
