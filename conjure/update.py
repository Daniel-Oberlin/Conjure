"""`python -m conjure.update`: bring this machine up to date with `main` (docs/specs/install.md §4).

1. Refuse unless the checkout is on `main` with no changes to tracked files (update follows main only;
   a feature branch is the developer's business, not this tool's).
2. Fetch, then fast-forward. A local `main` that has diverged from origin is reported, never merged.
3. Reinstall only what changed: `uv sync` when `uv.lock` or `pyproject.toml` did (with the extras this
   machine chose, `conjure.machine`), `npm ci` when `package-lock.json` did.
4. Pull the config folder too when it is a clean git checkout with a remote.
5. Say what happens at the next start: data migrations pending (`conjure.migrations`, which snapshots
   first), and which running services to restart to run the new code.

`--check` only fetches and reports how far behind this machine is (the ops overview uses it).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
from pathlib import Path
from typing import Optional

from . import machine as M

WATCHED = ("uv.lock", "pyproject.toml", "package-lock.json")


def _hash(path: Path) -> Optional[str]:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


def status(fetch: bool = True) -> dict:
    """Where this checkout stands against origin/main: {branch, commit, dirty, behind, ahead, error?}."""
    out: dict = {"branch": M.git("rev-parse", "--abbrev-ref", "HEAD").stdout.strip(),
                 "commit": M.git("rev-parse", "--short", "HEAD").stdout.strip(),
                 "dirty": bool(M.git("status", "--porcelain", "--untracked-files=no").stdout.strip())}
    if fetch:
        r = M.git("fetch", "--quiet", "origin", M.BRANCH)
        if r.returncode != 0:
            out["error"] = (r.stderr.strip() or "git fetch failed").splitlines()[-1]
            return out
    r = M.git("rev-list", "--left-right", "--count", f"HEAD...origin/{M.BRANCH}")
    if r.returncode == 0 and r.stdout.split():
        ahead, behind = (int(x) for x in r.stdout.split())
        out.update(ahead=ahead, behind=behind)
    out["upstream"] = M.git("rev-parse", "--short", f"origin/{M.BRANCH}").stdout.strip()
    return out


def _changed_files(old: str, new: str) -> list[str]:
    return [f for f in M.git("diff", "--name-only", old, new).stdout.splitlines() if f]


def restart_advice(files: list[str]) -> list[str]:
    """Which services run code that changed: a coarse map from paths to services."""
    out = []
    if any(f.startswith("conjure/ops/") for f in files):
        out.append("ops (its own code changed: restart it from the terminal that started it)")
    core = [f for f in files if f.startswith("conjure/") and not f.startswith("conjure/ops/")]
    if core:
        out.append("the world server, agent and voice (python code changed; from ops: stop and start each)")
    if any(f.startswith("client/") for f in files):
        out.append("reload the world page in the browser and the headset (client code changed)")
    if any(f.startswith("agents/") for f in files):
        out.append("the agent server (agent definitions changed)")
    return out


def _pull_config() -> None:
    from .config import CONFIG_DIR
    cfg = Path(CONFIG_DIR)
    if not (cfg / ".git").exists():
        return
    if not M.git("remote", cwd=cfg).stdout.strip():
        return
    if M.git("status", "--porcelain", "--untracked-files=no", cwd=cfg).stdout.strip():
        print(f"! config {cfg}: local changes, not pulled (commit or stash them there)")
        return
    r = M.git("pull", "--ff-only", "--quiet", cwd=cfg)
    print(f"{'✓' if r.returncode == 0 else '!'} config {cfg}: "
          f"{'up to date' if r.returncode == 0 else (r.stderr.strip() or 'pull failed').splitlines()[-1]}")


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m conjure.update",
                                 description="Update this machine from origin/main: code, packages, config.")
    ap.add_argument("--check", action="store_true", help="only report how far behind origin/main this is")
    ap.add_argument("--json", action="store_true", help="with --check: print the status as JSON")
    a = ap.parse_args(argv)

    st = status(fetch=True)
    if a.check:
        if a.json:
            print(json.dumps(st))
        elif st.get("error"):
            print(f"cannot reach origin: {st['error']}")
        else:
            print(f"{st['branch']} @ {st['commit']}: {st.get('behind', '?')} behind origin/{M.BRANCH}, "
                  f"{st.get('ahead', '?')} ahead{' (local changes)' if st['dirty'] else ''}")
        return 0

    if st["branch"] != M.BRANCH:
        print(f"! this checkout is on {st['branch']!r}; update follows {M.BRANCH} only.\n"
              f"  Switch first (git switch {M.BRANCH}), or update a feature branch yourself.")
        return 2
    if st["dirty"]:
        print("! tracked files have local changes; commit or stash them first (git status)")
        return 2
    if st.get("error"):
        print(f"! cannot fetch origin/{M.BRANCH}: {st['error']}")
        return 1
    if st.get("ahead"):
        print(f"! local {M.BRANCH} has {st['ahead']} commit(s) origin does not; push or reset them first")
        return 2
    if not st.get("behind"):
        print(f"✓ up to date with origin/{M.BRANCH} ({st['commit']})")
        _pull_config()
        return 0

    before = {f: _hash(M.ROOT / f) for f in WATCHED}
    old = M.git("rev-parse", "HEAD").stdout.strip()
    print(f"→ {st['behind']} new commit(s) on origin/{M.BRANCH}:")
    print(M.git("log", "--oneline", f"HEAD..origin/{M.BRANCH}").stdout.rstrip())
    if M.run(["git", "pull", "--ff-only", "--quiet", "origin", M.BRANCH]) != 0:
        print("! the fast-forward failed (above); nothing else was changed")
        return 1
    new = M.git("rev-parse", "HEAD").stdout.strip()
    files = _changed_files(old, new)
    after = {f: _hash(M.ROOT / f) for f in WATCHED}
    ok = True

    if before["uv.lock"] != after["uv.lock"] or before["pyproject.toml"] != after["pyproject.toml"]:
        uv = M.uv_bin()
        if uv is None:
            print("! uv.lock changed but uv is not installed: run scripts/bootstrap.sh")
            ok = False
        else:
            extras = list(M.load_state().get("extras") or M.default_extras())
            print(f"→ python packages changed: uv sync ({', '.join(extras)})")
            ok = M.run(M.sync_argv(extras, uv)) == 0 and ok
    else:
        print("✓ python packages unchanged")
    if before["package-lock.json"] != after["package-lock.json"] and (M.ROOT / "node_modules").exists():
        print("→ JS packages changed: npm ci")
        ok = M.run(["npm", "ci", "--silent"]) == 0 and ok

    _pull_config()
    M.save_state(commit=new[:7])

    # The NEW code says what it will migrate (this process is still running the old modules).
    r = subprocess.run([M.python(), "-m", "conjure.migrations"], cwd=M.ROOT, capture_output=True, text=True)
    pending = [line for line in r.stdout.splitlines() if "pending" in line or "upgrades at next start" in line]
    if pending:
        print("→ data to upgrade at the world server's next start (a snapshot is taken first):")
        for line in pending:
            print("   " + line.strip())
    advice = restart_advice(files)
    if advice:
        print("→ restart to run the new code:")
        for line in advice:
            print(f"   - {line}")
    print(f"{'✓' if ok else '!'} updated to {new[:7]}")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
