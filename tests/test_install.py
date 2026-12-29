"""Setting up, updating and copying an install (docs/specs/install.md): migrations, conjure.data, the
machine record, and update's refusals. No network, no package manager: those are the parts every machine
differs in, so the tests cover the decisions around them."""
from __future__ import annotations

import json
import shutil
import sqlite3
import subprocess
from pathlib import Path

import pytest

from conjure import data as D
from conjure import machine as M
from conjure import migrations as MG
from conjure import update as U
from conjure.library import AssetLibrary

# ---------------------------------------------------------------------------- migrations


def _fake_migrations(monkeypatch, calls):
    def mk(i):
        def fn(d):
            calls.append(i)
            return 1
        return MG.Migration(i, f"m{i}", fn)
    monkeypatch.setattr(MG, "MIGRATIONS", [mk(1), mk(2)])


def test_each_migration_runs_once_per_data_folder(tmp_path, monkeypatch):
    calls: list[int] = []
    _fake_migrations(monkeypatch, calls)
    assert MG.run(tmp_path, log=lambda s: None) == [1, 2]
    assert MG.run(tmp_path, log=lambda s: None) == []
    assert calls == [1, 2] and MG.applied(tmp_path) == {1, 2}


def test_a_failed_migration_leaves_itself_and_the_rest_pending(tmp_path, monkeypatch):
    def boom(d):
        raise RuntimeError("disk full")
    monkeypatch.setattr(MG, "MIGRATIONS", [MG.Migration(1, "ok", lambda d: 0), MG.Migration(2, "bad", boom),
                                           MG.Migration(3, "later", lambda d: 0)])
    with pytest.raises(RuntimeError):
        MG.run(tmp_path, log=lambda s: None)
    assert MG.applied(tmp_path) == {1}
    assert [m.id for m in MG.pending(tmp_path)] == [2, 3]


def test_prepare_snapshots_only_when_something_is_pending(tmp_path, monkeypatch):
    calls: list[int] = []
    _fake_migrations(monkeypatch, calls)
    AssetLibrary(tmp_path / "library.db").upsert("a.png", kind="image", scope="u/agents/b", source="x")
    (tmp_path / "users").mkdir()
    (tmp_path / "users" / "w.json").write_text("{}")
    dest = MG.prepare(tmp_path, log=lambda s: None)
    assert dest and (dest / "library.db").exists() and (dest / "users" / "w.json").exists()
    con = sqlite3.connect(dest / "library.db")
    assert con.execute("SELECT COUNT(*) FROM assets").fetchone()[0] == 1, "the backup API, not a stale cp"
    MG.run(tmp_path, log=lambda s: None)
    assert MG.prepare(tmp_path, log=lambda s: None) is None


def test_an_older_catalog_schema_counts_as_pending(tmp_path, monkeypatch):
    monkeypatch.setattr(MG, "MIGRATIONS", [])
    db = tmp_path / "library.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE assets (id TEXT)")
    con.execute("PRAGMA user_version = 3")
    con.commit()
    con.close()
    assert MG.schema_pending(db)
    assert MG.prepare(tmp_path, log=lambda s: None) is not None


def test_snapshots_keep_only_the_newest(tmp_path, monkeypatch):
    monkeypatch.setattr(MG, "KEEP", 2)
    root = tmp_path / "backups"
    for name in ("20260101-000000-a", "20260102-000000-b", "20260103-000000-c"):
        (root / name).mkdir(parents=True)
    MG.snapshot(tmp_path, "d")
    assert len(list(root.iterdir())) == 2 and not (root / "20260101-000000-a").exists()


# ---------------------------------------------------------------------------- conjure.data


def _data(tmp_path, real=False) -> Path:
    d = tmp_path / "src"
    (d / "assets").mkdir(parents=True)
    lib = AssetLibrary(d / "library.db")
    for aid, attrs in (("a.png", {}), ("her.glb", {"real_person": True, "splat": {"variants": {
            "full": {"ply": "p1.ply", "skin": "s1.bin"}}}} if real else {})):
        lib.upsert(aid, kind="model" if aid.endswith(".glb") else "image", scope="u/agents/b", source=f"cache://{aid}",
                   attributes=attrs or None)
        (d / "assets" / aid).write_bytes(b"x")
    for f in ("p1.ply", "s1.bin"):
        (d / "assets" / f).write_bytes(b"y")
    lib._db.close()
    (d / "users" / "u").mkdir(parents=True)
    (d / "users" / "u" / "world.json").write_text("{}")
    (d / "applied.json").write_text(json.dumps({"applied": [1, 2]}))
    return d


needs_rsync = pytest.mark.skipif(shutil.which("rsync") is None, reason="rsync not installed")


@needs_rsync
def test_export_asks_about_real_people_before_copying_anything(tmp_path):
    src = _data(tmp_path, real=True)
    out = tmp_path / "out"
    assert D.export(src, str(out), real_person=None, log=lambda s: None) == 2
    assert not out.exists()


@needs_rsync
def test_export_without_real_people_drops_their_rows_and_files(tmp_path):
    src = _data(tmp_path, real=True)
    out = tmp_path / "out"
    assert D.export(src, str(out), real_person=False, log=lambda s: None) == 0
    ids = [r[0] for r in sqlite3.connect(out / "library.db").execute("SELECT id FROM assets")]
    assert ids == ["a.png"]
    assert sorted(p.name for p in (out / "assets").iterdir()) == ["a.png"], "the splat parts stay behind too"
    assert json.loads((out / "manifest.json").read_text())["real_person_left_out"] == 1
    assert sqlite3.connect(src / "library.db").execute("SELECT COUNT(*) FROM assets").fetchone()[0] == 2, \
        "the source is untouched"


@needs_rsync
def test_export_then_import_round_trips_into_an_empty_folder(tmp_path):
    src = _data(tmp_path, real=True)
    out, dst = tmp_path / "out", tmp_path / "dst"
    assert D.export(src, str(out), real_person=True, log=lambda s: None) == 0
    assert D.import_(dst, str(out), log=lambda s: None) == 0
    assert sqlite3.connect(dst / "library.db").execute("SELECT COUNT(*) FROM assets").fetchone()[0] == 2
    assert (dst / "assets" / "p1.ply").exists() and (dst / "users" / "u" / "world.json").exists()
    assert MG.applied(dst) == {1, 2}, "the record of applied migrations travels with the data"


@needs_rsync
def test_import_refuses_existing_data_unless_replacing_and_then_snapshots_it(tmp_path):
    src = _data(tmp_path)
    out, dst = tmp_path / "out", tmp_path / "dst"
    D.export(src, str(out), log=lambda s: None)
    D.import_(dst, str(out), log=lambda s: None)
    (dst / "library.db-wal").write_bytes(b"stale")           # must never sit beside the new catalog
    assert D.import_(dst, str(out), log=lambda s: None) == 2
    assert D.import_(dst, str(out), replace=True, log=lambda s: None) == 0
    assert list((dst / "backups").iterdir()), "what was here is snapshotted first"
    assert sqlite3.connect(dst / "library.db").execute("SELECT COUNT(*) FROM assets").fetchone()[0] == 2


@needs_rsync
def test_importing_older_data_without_a_record_lets_every_migration_run(tmp_path):
    src = _data(tmp_path)
    (src / "applied.json").unlink()
    out, dst = tmp_path / "out", tmp_path / "dst"
    D.export(src, str(out), log=lambda s: None)
    dst.mkdir()
    (dst / "applied.json").write_text(json.dumps({"applied": [1, 2, 3, 4]}))
    D.import_(dst, str(out), replace=True, log=lambda s: None)
    assert not (dst / "applied.json").exists()


def test_a_remote_destination_is_told_apart_from_a_folder(tmp_path):
    assert D.is_remote("framework:conjure-data") and D.is_remote("me@host:/srv/x")
    assert not D.is_remote(str(tmp_path / "out")) and not D.is_remote("./rel/dir") and not D.is_remote("/a:b")


def test_files_of_a_splat_avatar_include_its_parts():
    attrs = json.dumps({"splat": {"variants": {"full": {"ply": "a.ply", "skin": "a.bin"},
                                               "40k": {"ply": "b.ply", "skin": "b.bin"}}}})
    assert D.files_of("x.glb", attrs) == ["x.glb", "a.ply", "a.bin", "b.ply", "b.bin"]


# ---------------------------------------------------------------------------- machine + update


def test_extras_are_checked_against_the_known_groups():
    assert M.parse_extras("voice, embed,voice") == ["voice", "embed"]
    with pytest.raises(ValueError, match="gpu"):
        M.parse_extras("voice,gpu")


def test_a_pip_made_venv_is_synced_without_removing_hand_installed_packages(tmp_path, monkeypatch):
    monkeypatch.setattr(M, "ROOT", tmp_path)
    (tmp_path / ".venv").mkdir()
    (tmp_path / ".venv" / "pyvenv.cfg").write_text("home = /usr/bin\nversion = 3.12.8\n")
    assert "--inexact" in M.sync_argv(["voice"], "uv")
    (tmp_path / ".venv" / "pyvenv.cfg").write_text("home = /usr/bin\nuv = 0.13.6\n")
    argv = M.sync_argv(["voice", "dev"], "uv")
    assert "--inexact" not in argv and argv[:3] == ["uv", "sync", "--locked"] and "--extra=dev" in argv


def test_the_machine_record_lives_outside_config_and_data(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    M.save_state(extras=["voice"])
    M.save_state(commit="abc1234")
    assert M.load_state()["extras"] == ["voice"] and M.load_state()["commit"] == "abc1234"
    assert M.state_file() == tmp_path / "conjure" / "install.json"


def test_restart_advice_names_what_runs_the_changed_code():
    adv = U.restart_advice(["conjure/ops/static/assets.js", "conjure/server.py", "client/main.js", "docs/x.md"])
    assert any(a.startswith("ops") for a in adv) and any("world server" in a for a in adv)
    assert any("reload" in a for a in adv)
    assert U.restart_advice(["docs/x.md"]) == []


def _repo(tmp_path) -> tuple[Path, Path]:
    origin, work = tmp_path / "origin.git", tmp_path / "work"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    subprocess.run(["git", "clone", "-q", str(origin), str(work)], check=True)
    for k, v in (("user.email", "t@example.invalid"), ("user.name", "t")):
        subprocess.run(["git", "-C", str(work), "config", k, v], check=True)
    (work / "f.txt").write_text("1")
    subprocess.run(["git", "-C", str(work), "add", "."], check=True)
    subprocess.run(["git", "-C", str(work), "commit", "-qm", "one"], check=True)
    subprocess.run(["git", "-C", str(work), "push", "-q", "origin", "main"], check=True)
    return origin, work


def test_update_follows_main_only_and_refuses_local_changes(tmp_path, monkeypatch, capsys):
    _, work = _repo(tmp_path)
    monkeypatch.setattr(M, "ROOT", work)
    monkeypatch.setattr(U, "_pull_config", lambda: None)
    subprocess.run(["git", "-C", str(work), "switch", "-qc", "feat/x"], check=True)
    assert U.main([]) == 2 and "follows main" in capsys.readouterr().out
    subprocess.run(["git", "-C", str(work), "switch", "-q", "main"], check=True)
    (work / "f.txt").write_text("edited")
    assert U.main([]) == 2 and "local changes" in capsys.readouterr().out
    subprocess.run(["git", "-C", str(work), "checkout", "--", "f.txt"], check=True)
    assert U.main([]) == 0 and "up to date" in capsys.readouterr().out


def test_update_check_reports_how_far_behind(tmp_path, monkeypatch):
    origin, work = _repo(tmp_path)
    other = tmp_path / "other"
    subprocess.run(["git", "clone", "-q", str(origin), str(other)], check=True)
    for k, v in (("user.email", "t@example.invalid"), ("user.name", "t")):
        subprocess.run(["git", "-C", str(other), "config", k, v], check=True)
    (other / "g.txt").write_text("2")
    subprocess.run(["git", "-C", str(other), "add", "."], check=True)
    subprocess.run(["git", "-C", str(other), "commit", "-qm", "two"], check=True)
    subprocess.run(["git", "-C", str(other), "push", "-q", "origin", "main"], check=True)
    monkeypatch.setattr(M, "ROOT", work)
    st = U.status()
    assert st["branch"] == "main" and st["behind"] == 1 and st["ahead"] == 0 and not st["dirty"]


def test_a_package_counts_as_present_when_its_command_is(monkeypatch):
    # Fedora's git comes as git-core: `rpm -q git` fails, yet git is there.
    monkeypatch.setattr(M.shutil, "which", lambda c: f"/usr/bin/{c}" if c in ("git", "rsync") else None)
    asked: list[str] = []

    def fake_run(argv, **kw):
        asked.append(argv[-1])
        return subprocess.CompletedProcess(argv, 1, b"", b"")
    monkeypatch.setattr(M.subprocess, "run", fake_run)
    missing = M.missing_packages("dnf", ["voice", "mic", "dev"])
    assert "git" not in missing and "rsync" not in missing and "gcc" in missing and "portaudio-devel" in missing
    assert "git" not in asked, "a package whose command is present is not even asked about"


def test_portaudio_and_the_compiler_only_for_the_host_mic():
    for pm in M.SYSTEM_PACKAGES:
        plain = M.system_packages(pm, ["voice", "embed", "dev"])
        assert not any("portaudio" in p for p in plain) and "gcc" not in plain and "build-essential" not in plain
        assert "espeak-ng" in plain
        mic = M.system_packages(pm, ["mic", "dev"])               # mic brings voice's espeak-ng along
        assert any("portaudio" in p for p in mic) and "espeak-ng" in mic
    assert "espeak-ng" not in M.system_packages("dnf", ["dev"])
    assert M.system_packages("dnf", ["voice", "dev"]) == ["git", "rsync", "nodejs", "nodejs-npm", "espeak-ng"]


def test_a_machine_already_using_its_host_mic_keeps_it_by_default(monkeypatch):
    import importlib.util
    real = importlib.util.find_spec
    monkeypatch.setattr(importlib.util, "find_spec", lambda n, *a: object() if n == "pyaudio" else real(n, *a))
    assert M.default_extras() == ["voice", "mic", "dev"]
    monkeypatch.setattr(importlib.util, "find_spec", lambda n, *a: None if n == "pyaudio" else real(n, *a))
    assert M.default_extras() == ["voice", "dev"]
