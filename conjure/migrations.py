"""Data migrations: one numbered list, run once per machine, with a snapshot first (docs/specs/install.md §4).

Two kinds of upgrade touch the data under `DATA_DIR`:

- **The catalog's schema.** `AssetLibrary` upgrades it in place when it opens an older file
  (`PRAGMA user_version` against `library._SCHEMA_VERSION`, `AssetLibrary._migrate`). That stays where it
  is; what this module adds is the copy taken BEFORE it runs (`prepare`).
- **Everything else** (world documents, the layout of the users tree): the functions in `MIGRATIONS`,
  in order. Each is idempotent on its own, and each also runs at most once per data folder: `applied.json`
  under the data folder records the ids done. A data folder copied from another machine
  (`python -m conjure.data`) carries that record with it, so a migration already applied there is not
  applied again.

The world server calls `prepare` before it opens the catalog and `run` before it opens the worlds, so a
`git pull` followed by a restart is the whole upgrade (`python -m conjure.update` says what is pending).
When anything is pending, the catalog and the users tree are copied to `<data>/backups/<stamp>-<why>/`
first; the newest `KEEP` such copies are kept.

To add a migration: append `Migration(next id, "what it does", fn)` where `fn(data_dir) -> int` returns how
many things it changed. Never renumber or remove an entry: the ids are what each machine has recorded.
"""
from __future__ import annotations

import json
import shutil
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

KEEP = 10
STATE_FILE = "applied.json"


@dataclass(frozen=True)
class Migration:
    id: int
    what: str
    fn: Callable[[Path], int]


def _world_dirs(data: Path) -> int:
    from .server import _migrate_world_dirs        # the pre-user layout lived in the server module
    _migrate_world_dirs(data / "worlds")
    return 0


def _cache_to_users(data: Path) -> int:
    from .world import migrate_cache_to_users
    return int(bool(migrate_cache_to_users(data)))


def _worlds_to_ids(data: Path) -> int:
    from .world import migrate_worlds_to_ids
    return migrate_worlds_to_ids(data / "users")


def _env_room(data: Path) -> int:
    from .world import migrate_env_room_to_space_presentation
    return migrate_env_room_to_space_presentation(data / "users")


#: In order. Ids are permanent (each machine records the ones it has run).
MIGRATIONS: list[Migration] = [
    Migration(1, "worlds: the pre-user layout → <user>/agents/<agent>", _world_dirs),
    Migration(2, "worlds and spaces → the user-first session tree", _cache_to_users),
    Migration(3, "worlds re-keyed by name → permanent wld_ ids", _worlds_to_ids),
    Migration(4, "environment.room → environment.spacePresentation", _env_room),
]


def _state_path(data: Path) -> Path:
    return data / STATE_FILE


def applied(data: Path) -> set[int]:
    try:
        return set(json.loads(_state_path(data).read_text()).get("applied", []))
    except (OSError, ValueError):
        return set()


def _record(data: Path, ids: set[int]) -> None:
    path = _state_path(data)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps({"applied": sorted(ids), "updated": time.strftime("%Y-%m-%d %H:%M:%S")}, indent=1))
    tmp.replace(path)


def pending(data: Path) -> list[Migration]:
    done = applied(data)
    return [m for m in MIGRATIONS if m.id not in done]


def schema_version(db: Path) -> Optional[int]:
    """The catalog file's `user_version`, read-only; None if there is no catalog yet."""
    if not db.is_file():
        return None
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        return con.execute("PRAGMA user_version").fetchone()[0]
    finally:
        con.close()


def schema_pending(db: Path) -> bool:
    from .library import _SCHEMA_VERSION
    v = schema_version(db)
    return v is not None and 0 < v < _SCHEMA_VERSION


def snapshot(data: Path, why: str) -> Path:
    """Copy the catalog (SQLite's backup API: it runs in WAL mode, so never `cp`) and the users tree into
    `<data>/backups/<stamp>-<why>/`, then keep only the newest `KEEP` such folders. Assets are not copied:
    they are content-addressed and no migration rewrites one."""
    root = data / "backups"
    dest = root / f"{time.strftime('%Y%m%d-%H%M%S')}-{why}"
    dest.mkdir(parents=True, exist_ok=True)
    db = data / "library.db"
    if db.is_file():
        src = sqlite3.connect(str(db))
        out = sqlite3.connect(str(dest / "library.db"))
        try:
            src.backup(out)
        finally:
            out.close()
            src.close()
    if (data / "users").is_dir():
        shutil.copytree(data / "users", dest / "users", symlinks=True)
    for old in sorted((p for p in root.iterdir() if p.is_dir()), key=lambda p: p.name)[:-KEEP]:
        shutil.rmtree(old, ignore_errors=True)
    return dest


def prepare(data: Path, log: Callable[[str], None] = print) -> Optional[Path]:
    """Before the catalog opens: if its schema or any migration is pending, take one snapshot for both."""
    data = Path(data)
    todo = pending(data) if (data / "users").exists() or (data / "worlds").exists() else []
    if not schema_pending(data / "library.db") and not todo:
        return None
    dest = snapshot(data, "before-migrations")
    log(f"[conjure] data to upgrade; copied the catalog and worlds first → {dest}")
    return dest


def run(data: Path, log: Callable[[str], None] = print) -> list[int]:
    """Apply each pending migration in order, recording each as it finishes (a crash part-way leaves the
    rest pending, and each is idempotent, so the next start picks up where this one stopped). On a fresh
    data folder they find nothing to change and are recorded all the same."""
    data = Path(data)
    data.mkdir(parents=True, exist_ok=True)
    done = applied(data)
    ran: list[int] = []
    for m in MIGRATIONS:
        if m.id in done:
            continue
        n = m.fn(data)
        if n:
            log(f"[conjure] migration {m.id} ({m.what}): {n} changed")
        ran.append(m.id)
        done.add(m.id)
        _record(data, done)
    return ran


def main(argv: Optional[list[str]] = None) -> int:
    """`python -m conjure.migrations`: what is pending here (it runs at the world server's next start)."""
    import argparse

    from .config import DATA_DIR
    from .library import _SCHEMA_VERSION
    ap = argparse.ArgumentParser(prog="python -m conjure.migrations",
                                 description="List the data migrations pending in this machine's data folder.")
    ap.add_argument("--data", type=Path, default=DATA_DIR, help="data folder (default: this machine's)")
    a = ap.parse_args(argv)
    v = schema_version(a.data / "library.db")
    print(f"data folder: {a.data}")
    print(f"catalog schema: {'none yet' if v is None else v} (code: {_SCHEMA_VERSION})"
          + ("  → upgrades at next start" if schema_pending(a.data / "library.db") else ""))
    if not (a.data / "users").exists() and not (a.data / "worlds").exists():
        print("no worlds yet: the data migrations find nothing to do and are recorded at the first start")
        return 0
    todo = pending(a.data)
    for m in MIGRATIONS:
        print(f"  {'pending' if m in todo else 'done   '}  {m.id}  {m.what}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
