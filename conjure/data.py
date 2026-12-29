"""`python -m conjure.data`: copy this machine's library and worlds to another place, or take them in
(docs/specs/install.md §6). Copying is never required: a new machine starts with an empty library.

    python -m conjure.data export /media/usb/conjure --no-real-person
    python -m conjure.data export framework:conjure-data --real-person     # any rsync destination
    python -m conjure.data import framework-old:conjure-data                  # on the new machine
    python -m conjure.data import /media/usb/conjure --replace                # over existing data

Nothing is hard-coded: the destination is whatever you give, a folder or rsync's `host:path` over ssh.
What travels: the catalog (`library.db`, copied with SQLite's backup API, because it runs in WAL mode and
a plain copy can miss its latest commits), the asset files (content-addressed, so rsync sends only what the
other side lacks), the worlds (`users/`) and the record of applied data migrations. Not the config folder
(your agents and settings travel as their own git repo, `conjure.install --config-repo`), not `.env`
(keys stay on each machine), not thumbnails (a cache, redrawn on demand).

**A real person's avatar** is private use only. If the catalog holds any, export makes you say whether
they go along (`--real-person`) or stay (`--no-real-person`); left out, their rows and files are removed
from the copy, and a world that places one shows it missing there.
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import socket
import sqlite3
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Optional

PARTS = ("library", "worlds")
_REMOTE = re.compile(r"^[^/:]+:")            # rsync's host:path (a local path has no colon before a slash)


def is_remote(path: str) -> bool:
    return bool(_REMOTE.match(path)) and not Path(path).exists()


def _rsync() -> str:
    r = shutil.which("rsync")
    if not r:
        raise SystemExit("rsync is not installed (apt/dnf/pacman install rsync)")
    return r


def real_person_rows(db: Path) -> list[tuple[str, str]]:
    """(id, attributes JSON) of every row marked a real person."""
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        return con.execute("SELECT id, attributes FROM assets WHERE json_extract(attributes, '$.real_person') "
                           "IN (1, 'true')").fetchall()
    except sqlite3.OperationalError:
        return []
    finally:
        con.close()


def files_of(asset_id: str, attributes: Optional[str]) -> list[str]:
    """The files in assets/ that belong to one row: its own, and a splat avatar's .ply/.bin parts."""
    out = [asset_id]
    try:
        splat = (json.loads(attributes or "{}") or {}).get("splat") or {}
    except ValueError:
        splat = {}
    for v in (splat.get("variants") or {}).values():
        out += [f for f in (v.get("ply"), v.get("skin")) if f]
    return out


def _backup(src: Path, dest: Path) -> None:
    s, d = sqlite3.connect(str(src)), sqlite3.connect(str(dest))
    try:
        s.backup(d)
    finally:
        d.close()
        s.close()


def _drop_rows(db: Path, ids: list[str]) -> None:
    from .library import AssetLibrary
    lib = AssetLibrary(db)
    for i in ids:
        lib.delete(i)
    with lib._lock:
        lib._db.executemany("DELETE FROM asset_scopes WHERE asset_id=?", [(i,) for i in ids])
        lib._db.commit()
        # Only library.db is copied: fold the WAL back in, or the deletions stay behind in library.db-wal.
        lib._db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    lib._db.close()


def export(data: Path, dest: str, parts: tuple[str, ...] = PARTS, real_person: Optional[bool] = None,
           log=print) -> int:
    data = Path(data)
    db = data / "library.db"
    rows = real_person_rows(db) if "library" in parts and db.exists() else []
    if rows and real_person is None:
        log(f"! the catalog holds {len(rows)} avatar(s) of a real person, private use only. Say whether they go "
            f"along: --real-person (to your own machine) or --no-real-person (left out of the copy)")
        return 2
    with tempfile.TemporaryDirectory(prefix="conjure-export-") as tmp:
        stage = Path(tmp)
        sources: list[str] = []
        excludes: list[str] = []
        manifest: dict = {"made": time.strftime("%Y-%m-%d %H:%M:%S"), "from": socket.gethostname(),
                          "parts": list(parts)}
        if "library" in parts and db.exists():
            _backup(db, stage / "library.db")
            if rows and real_person is False:
                _drop_rows(stage / "library.db", [i for i, _ in rows])
                excludes = [f"/assets/{f}" for i, a in rows for f in files_of(i, a)]
                manifest["real_person_left_out"] = len(rows)
            elif rows:
                manifest["real_person_included"] = len(rows)
            con = sqlite3.connect(str(stage / "library.db"))
            manifest["rows"] = con.execute("SELECT COUNT(*) FROM assets").fetchone()[0]
            manifest["schema"] = con.execute("PRAGMA user_version").fetchone()[0]
            con.close()
            sources += [str(stage / "library.db")]
            if (data / "assets").is_dir():
                sources.append(str(data / "assets"))
        if "worlds" in parts and (data / "users").is_dir():
            sources.append(str(data / "users"))
        if (data / "applied.json").exists():
            shutil.copy(data / "applied.json", stage / "applied.json")
            sources.append(str(stage / "applied.json"))
        if not sources:
            log("! nothing to export: no catalog and no worlds in " + str(data))
            return 1
        (stage / "manifest.json").write_text(json.dumps(manifest, indent=1) + "\n")
        sources.append(str(stage / "manifest.json"))
        ex = stage / "excludes.txt"
        ex.write_text("\n".join(excludes) + "\n")
        if not is_remote(dest):
            Path(dest).mkdir(parents=True, exist_ok=True)
        argv = [_rsync(), "-a", *(["--info=stats1"] if _rsync_is_gnu() else []), f"--exclude-from={ex}",
                *sources, dest.rstrip("/") + "/"]
        log(f"→ copying to {dest}")
        r = subprocess.run(argv)
        if r.returncode != 0:
            log("! rsync failed (above)")
            return 1
    left = f", {manifest.get('real_person_left_out')} real-person avatar(s) left out" \
        if manifest.get("real_person_left_out") else ""
    log(f"✓ exported {', '.join(parts)}{left} → {dest}")
    return 0


def _rsync_is_gnu() -> bool:
    r = subprocess.run([_rsync(), "--version"], capture_output=True, text=True)
    return "rsync  version 3" in r.stdout


def _has_data(data: Path) -> bool:
    db = data / "library.db"
    if db.exists():
        try:
            con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
            n = con.execute("SELECT COUNT(*) FROM assets").fetchone()[0]
            con.close()
            if n:
                return True
        except sqlite3.Error:
            return True
    users = data / "users"
    return users.is_dir() and any(p.is_file() for p in users.rglob("*.json"))


def _world_server_up() -> bool:
    try:
        import httpx

        from .config import get_settings
        return httpx.get(f"{get_settings().world_url}/world", timeout=1.5).status_code < 500
    except Exception:  # noqa: BLE001
        return False


def import_(data: Path, src: str, replace: bool = False, force: bool = False, log=print) -> int:
    from .config import DATA_DIR
    data = Path(data)
    # The configured world server uses the configured data folder; a copy into any other folder is safe.
    if data.resolve() == Path(DATA_DIR).resolve() and _world_server_up() and not force:
        log("! the world server is running; stop it first (it holds the catalog open), or pass --force")
        return 2
    if _has_data(data) and not replace:
        log(f"! {data} already has a catalog or worlds. --replace takes a snapshot of them, then puts the "
            f"copy in their place")
        return 2
    with tempfile.TemporaryDirectory(prefix="conjure-import-") as tmp:
        stage = Path(tmp)
        rs = _rsync()
        base = src.rstrip("/")
        if subprocess.run([rs, "-a", f"{base}/manifest.json", str(stage) + "/"], capture_output=True).returncode != 0:
            log(f"! no manifest.json at {src}: not a `conjure.data export`")
            return 1
        manifest = json.loads((stage / "manifest.json").read_text())
        log(f"→ from {manifest.get('from', '?')}, made {manifest.get('made', '?')}: {', '.join(manifest.get('parts', []))}"
            + (f", {manifest['rows']} catalog rows" if "rows" in manifest else ""))
        data.mkdir(parents=True, exist_ok=True)
        if replace and _has_data(data):
            from .migrations import snapshot
            log(f"→ snapshot of what was here → {snapshot(data, 'before-import')}")
        if "library" in manifest.get("parts", []):
            if subprocess.run([rs, "-a", f"{base}/library.db", str(stage) + "/"]).returncode != 0:
                log("! could not fetch library.db")
                return 1
            for suffix in ("", "-wal", "-shm"):          # a stale WAL beside a new catalog would corrupt it
                (data / f"library.db{suffix}").unlink(missing_ok=True)
            shutil.move(str(stage / "library.db"), data / "library.db")
            if subprocess.run([rs, "-a", f"{base}/assets", str(data) + "/"]).returncode != 0:
                log("! copying assets failed (above); the catalog is in place, rerun to finish the files")
                return 1
        if "worlds" in manifest.get("parts", []):
            if replace and (data / "users").exists():
                shutil.rmtree(data / "users")
            if subprocess.run([rs, "-a", f"{base}/users", str(data) + "/"]).returncode != 0:
                log("! copying worlds failed (above)")
                return 1
        got = subprocess.run([rs, "-a", f"{base}/applied.json", str(stage) + "/"], capture_output=True).returncode == 0
        if got:
            shutil.move(str(stage / "applied.json"), data / "applied.json")
        else:
            (data / "applied.json").unlink(missing_ok=True)   # older data: let every migration run on it
    log(f"✓ imported into {data}. Start the world server: it upgrades the data if the copy is older.")
    return 0


def main(argv: Optional[list[str]] = None) -> int:
    from .config import DATA_DIR
    ap = argparse.ArgumentParser(prog="python -m conjure.data", description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    e = sub.add_parser("export", help="copy the library and worlds to a folder or host:path")
    e.add_argument("dest", help="a folder, or rsync's host:path")
    e.add_argument("--only", choices=PARTS, help="just the library (catalog + files) or just the worlds")
    g = e.add_mutually_exclusive_group()
    g.add_argument("--real-person", dest="real", action="store_true", default=None,
                   help="include real people's avatars (private use: only to your own machine)")
    g.add_argument("--no-real-person", dest="real", action="store_false", help="leave them out of the copy")
    i = sub.add_parser("import", help="take in an export (a folder or host:path) as this machine's data")
    i.add_argument("src", help="a folder, or rsync's host:path, that `export` wrote")
    i.add_argument("--replace", action="store_true", help="replace existing data (a snapshot is taken first)")
    i.add_argument("--force", action="store_true", help="even if a world server answers")
    for p in (e, i):
        p.add_argument("--data", type=Path, default=DATA_DIR, help="this machine's data folder (default: the "
                                                                    "configured one)")
    a = ap.parse_args(argv)
    if a.cmd == "export":
        return export(a.data, a.dest, (a.only,) if a.only else PARTS, a.real)
    return import_(a.data, a.src, a.replace, a.force)


if __name__ == "__main__":
    raise SystemExit(main())
