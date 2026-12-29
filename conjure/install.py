"""`python -m conjure.install`: set this machine up, or check it again (docs/specs/install.md §2).

Every step looks before it acts and says what it found, so running it again is safe and cheap: it is also
how to see what a machine is missing. A step that needs something only the user can give (a key, sudo, a
private repo's URL) is reported, not guessed. Run through `scripts/bootstrap.sh` on a new machine, which
first installs uv and clones nothing: the checkout is already here.

    python -m conjure.install                         # voice + dev extras
    python -m conjure.install --extras voice,embed,dev --config-repo git@github.com:me/conjure-config.git
    python -m conjure.install --system                # also install the system packages (sudo)
"""
from __future__ import annotations

import argparse
import os
import shutil
import stat
import subprocess
from pathlib import Path
from typing import Optional

from . import machine as M

OK, TODO, WARN = "✓", "→", "!"


def say(mark: str, text: str) -> None:
    print(f"{mark} {text}", flush=True)


def step_system(apply: bool, extras: list[str]) -> bool:
    pm = M.package_manager()
    if pm is None:
        hint = "install Homebrew (https://brew.sh)" if M.os_name() == "macos" else "no apt, dnf, pacman or zypper found"
        say(WARN, f"system packages: {hint}; install git, rsync and Node yourself, "
                  f"espeak-ng for voice, PortAudio and a C compiler for mic")
        return True
    missing = M.missing_packages(pm, extras)
    if not missing:
        say(OK, f"system packages ({pm}): all present")
        return True
    argv = M.install_argv(pm, missing)
    if not apply:
        say(TODO, f"system packages ({pm}) missing: {', '.join(missing)}. Install them with --system, or:\n"
                  f"      {' '.join(argv)}")
        return True
    say(TODO, f"system packages ({pm}): installing {', '.join(missing)}")
    if pm == "apt":
        M.run(argv[:argv.index("apt-get")] + ["apt-get", "update"])
    return M.run(argv) == 0


def step_python(extras: list[str]) -> bool:
    uv = M.uv_bin()
    if uv is None:
        say(WARN, "uv is not installed: run scripts/bootstrap.sh, or see https://docs.astral.sh/uv/")
        return False
    if (M.ROOT / ".venv").exists() and not M.venv_made_by_uv():
        say(WARN, ".venv was made by pip, not uv: syncing without removing what was installed by hand "
                  "(delete .venv and rerun for an exact copy of the lock)")
    say(TODO, f"python packages: uv sync ({', '.join(extras) or 'no extras'})")
    if M.run(M.sync_argv(extras, uv)) != 0:
        say(WARN, "uv sync failed (above)")
        return False
    say(OK, "python packages match uv.lock")
    return True


def step_env() -> None:
    env, example = M.ROOT / ".env", M.ROOT / ".env.example"
    if not env.exists() and example.exists():
        shutil.copy(example, env)
        say(TODO, ".env created from .env.example: add API keys (ops → overview → API keys, or edit it)")
    elif env.exists():
        say(OK, ".env present")
    if env.exists():
        mode = stat.S_IMODE(env.stat().st_mode)
        if mode & 0o077:
            os.chmod(env, 0o600)
            say(OK, ".env made owner-only (it holds API keys)")


def step_config(repo: Optional[str]) -> None:
    from .config import CONFIG_DIR, LOCAL_SETTINGS, ensure_settings_file
    cfg = Path(CONFIG_DIR)
    empty = not cfg.exists() or not any(cfg.iterdir())
    if repo and empty:
        say(TODO, f"config: cloning {repo} → {cfg}")
        cfg.parent.mkdir(parents=True, exist_ok=True)
        if M.run(["git", "clone", repo, str(cfg)]) != 0:
            say(WARN, "config: clone failed; starting from the template instead")
    elif repo and not (cfg / ".git").exists():
        say(WARN, f"config: {cfg} already has files and is not a git checkout; not cloning over it")
    ensure_settings_file(cfg)
    if (cfg / ".git").exists():
        gi = cfg / ".gitignore"
        lines = gi.read_text().splitlines() if gi.exists() else []
        missing = [n for n in (LOCAL_SETTINGS, "ops.json") if n not in lines]
        if missing:
            gi.write_text("\n".join(lines + missing) + "\n")
            say(OK, f"config: {', '.join(missing)} kept out of its git repo (this machine's own)")
        say(OK, f"config: {cfg} (a git checkout; `conjure.update` pulls it)")
    else:
        say(OK, f"config: {cfg}")


def step_hooks() -> None:
    if not (M.ROOT / ".git").exists():
        return
    cur = M.git("config", "core.hooksPath").stdout.strip()
    if cur != "scripts/git-hooks":
        M.git("config", "core.hooksPath", "scripts/git-hooks")
        say(OK, "git hooks installed (pre-push runs the fast tests)")
    else:
        say(OK, "git hooks installed")


def step_node() -> None:
    if not shutil.which("npm"):
        say(WARN, "Node/npm not found: the JS tests will be skipped (install nodejs + npm)")
        return
    lock = M.ROOT / "package-lock.json"
    stamp = M.ROOT / "node_modules" / ".package-lock.json"
    if stamp.exists() and lock.exists() and stamp.stat().st_mtime >= lock.stat().st_mtime:
        say(OK, "JS packages present")
        return
    say(TODO, "JS packages: npm ci")
    if M.run(["npm", "ci", "--silent"]) != 0:
        say(WARN, "npm ci failed: the JS tests will be skipped")


def step_tailscale() -> None:
    ts = shutil.which("tailscale") or next((p for p in ("/Applications/Tailscale.app/Contents/MacOS/Tailscale",)
                                            if Path(p).exists()), None)
    if not ts:
        say(WARN, "Tailscale not installed: a headset or another computer reaches this one through it "
                  "(https://tailscale.com/download), see docs/running.md")
        return
    r = subprocess.run([ts, "status", "--json"], capture_output=True, text=True, timeout=10)
    if r.returncode != 0:
        say(WARN, "Tailscale installed but not up: `tailscale up`")
        return
    say(OK, "Tailscale up. For the headset: `tailscale serve --bg --https=443 http://127.0.0.1:8080` "
            "(docs/running.md); ops reaches the tailnet with `python -m conjure.ops --tailnet`")


def step_doctor() -> None:
    say(TODO, "preflight (python -m conjure.doctor)")
    subprocess.run([M.python(), "-m", "conjure.doctor"], cwd=M.ROOT)


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m conjure.install",
                                 description="Set this machine up for Conjure, or check it again (safe to rerun).")
    ap.add_argument("--extras", help=f"comma-separated: {', '.join(M.EXTRAS)} (default: what this machine "
                                     f"chose last time, else {','.join(M.DEFAULT_EXTRAS)}, plus mic if "
                                     f"PyAudio is already installed). mic: the host's own microphone")
    ap.add_argument("--config-repo", help="clone this git repo as the config folder if it is empty "
                                          "(your agents and settings; optional)")
    ap.add_argument("--system", action="store_true", help="install missing system packages (uses sudo)")
    ap.add_argument("--no-doctor", action="store_true", help="skip the preflight at the end")
    a = ap.parse_args(argv)

    state = M.load_state()
    try:
        extras = M.parse_extras(a.extras) if a.extras is not None else list(state.get("extras") or M.default_extras())
    except ValueError as exc:
        ap.error(str(exc))
    print(f"Conjure install on {M.os_name()} — {M.ROOT}\n")
    if M.os_name() not in ("linux", "macos"):
        say(WARN, "only Linux and macOS are supported")
    ok = step_system(a.system, extras)
    ok = step_python(extras) and ok
    step_env()
    step_config(a.config_repo)
    step_hooks()
    step_node()
    step_tailscale()
    commit = M.git("rev-parse", "--short", "HEAD").stdout.strip()
    path = M.save_state(extras=extras, commit=commit, root=str(M.ROOT))
    say(OK, f"this machine's choices recorded in {path}")
    if not a.no_doctor:
        print()
        step_doctor()
    print("\nNext: add API keys if you have not, then start ops:  .venv/bin/python -m conjure.ops")
    print("Updates later:  .venv/bin/python -m conjure.update   (or the ops overview's update button)")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
