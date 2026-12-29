"""The ops dashboard (docs/specs/ops.md): its config store, the mprocs import, the supervisor, and auth."""

import asyncio
import json

import pytest

from conjure.ops.procs import Supervisor, build_argv
from conjure.ops.store import Store

MPROCS = """
procs:
  tailscale-serve:
    shell: "scripts/serve.sh"
    autostart: true
  world-server:
    shell: "source scripts/activate && python -m conjure --geometry-log-days 0"
  world-server-hands:
    shell: "source scripts/activate && python -m conjure --occlusion hands-solid"
  cli-client-guest:
    shell: "source scripts/activate && python -m conjure.cli --user guest"
  ---:
    shell: "cat"
  unix-shell:
    shell: "source scripts/activate && exec zsh -i"
  unix-shell-2:
    shell: "source scripts/activate && exec zsh -i"
  something-else:
    shell: "htop"
"""


def _store(tmp_path, mprocs=MPROCS):
    (tmp_path / "mprocs.yaml").write_text(mprocs)
    return Store(tmp_path / "cfg" / "ops.json", root=tmp_path)


def test_first_run_imports_mprocs_as_profiles(tmp_path):
    s = _store(tmp_path)
    world = s.services["world"]["profiles"]
    assert world["default"]["args"] == ["--geometry-log-days", "0"]
    assert world["hands"]["args"] == ["--occlusion", "hands-solid"]
    assert s.services["cli"]["profiles"]["guest"]["args"] == ["--user", "guest"]
    assert s.services["serve"]["profiles"]["default"]["autostart"] is True
    assert list(s.services["shell"]["profiles"]) == ["default"]          # two identical zsh entries → one
    assert s.services["something-else"]["shell"] == "htop"               # an unknown command → its own service
    assert "---" not in s.services


def test_config_round_trips_and_keeps_the_token(tmp_path):
    s = _store(tmp_path)
    s.put_profile("world", "jitter", {"args": "--debug-jitter --port 8081", "env": {"A": "1"}})
    again = Store(s.path, root=tmp_path)
    assert again.token == s.token and len(s.token) >= 24
    assert again.services["world"]["profiles"]["jitter"] == {
        "args": ["--debug-jitter", "--port", "8081"], "env": {"A": "1"}, "autostart": False, "note": ""}
    assert oct(s.path.stat().st_mode & 0o777) == "0o600"


def test_profile_edits_validate(tmp_path):
    s = _store(tmp_path, "procs: {}")
    with pytest.raises(ValueError):
        s.put_profile("world", "Bad Name", {})
    with pytest.raises(ValueError):
        s.put_profile("nope", "x", {})
    with pytest.raises(ValueError):
        s.delete_profile("agent", "default")                            # the last one
    s.put_profile("world", "b", {"args": ["--x"]}, rename_from="default")
    assert list(s.services["world"]["profiles"]) == ["b"]


def test_build_argv_runs_modules_with_this_python_and_shells_with_zsh_else_bash(monkeypatch):
    import sys
    argv, shown = build_argv({"module": "conjure.cli"}, {"args": ["--user", "guest"]}, ["--open-shell"])
    assert argv == [sys.executable, "-m", "conjure.cli", "--user", "guest", "--open-shell"]
    assert shown == "python -m conjure.cli --user guest --open-shell"
    argv, _ = build_argv({"shell": "scripts/serve.sh"}, {"args": ["a b"]})
    from conjure.ops import procs
    monkeypatch.setattr(procs.shutil, "which", lambda c: f"/usr/bin/{c}" if c in ("zsh", "bash") else None)
    argv, _ = build_argv({"shell": "scripts/serve.sh"}, {"args": ["a b"]})
    assert argv == ["/usr/bin/zsh", "-c", "scripts/serve.sh 'a b'"]
    monkeypatch.setattr(procs.shutil, "which", lambda c: "/usr/bin/bash" if c == "bash" else None)  # Fedora
    assert build_argv({"shell": "true"}, {})[0] == ["/usr/bin/bash", "-c", "true"]
    monkeypatch.setattr(procs.shutil, "which", lambda c: None)
    assert build_argv({"shell": "true"}, {})[0] == ["/bin/sh", "-c", "true"]


async def test_supervisor_runs_on_a_pty_echoes_input_and_stops_the_group():
    sup = Supervisor()
    svc = {"shell": "echo ready:$OPS_T; read x; echo got:$x; sleep 60", "single": True}
    p = await sup.start("t", svc, "default", {"args": [], "env": {"OPS_T": "1"}})
    for _ in range(50):
        if b"ready:1" in p.buf:
            break
        await asyncio.sleep(0.05)
    sup.write(p.id, b"hi\r")
    for _ in range(50):
        if b"got:hi" in p.buf:
            break
        await asyncio.sleep(0.05)
    assert b"got:hi" in p.buf
    again = await sup.start("t", svc, "default", {"args": []})            # single: swaps, same id
    assert again.id == "t" and again.running
    await sup.stop("t", grace=2.0)
    assert not again.running and again.exit_code is not None


def test_every_route_needs_the_token(tmp_path):
    from fastapi.testclient import TestClient

    from conjure.ops.server import create_app
    s = _store(tmp_path, "procs: {}")
    with TestClient(create_app(s, autostart=False)) as c:
        assert c.get("/api/state").status_code == 401
        assert c.get("/", follow_redirects=False).headers["location"] == "/login"
        assert c.get("/login").status_code == 200
        r = c.get(f"/?token={s.token}", follow_redirects=False)                # a link sets the cookie
        assert r.status_code == 303 and "conjure_ops" in r.headers["set-cookie"]
        ok = c.get("/api/state", headers={"Authorization": f"Bearer {s.token}"})
        assert ok.status_code == 200 and "world" in ok.json()["config"]["services"]
        assert "token" not in json.dumps(ok.json()["config"])


def test_world_reads_are_forwarded_only_for_the_assets_routes(tmp_path):
    """The Assets tab reads the world server through ops (spec §7.1). GET only, an allowlist of routes,
    and Range passed through both ways — an <audio> element seeks with it."""
    import httpx
    from fastapi.testclient import TestClient

    from conjure.ops.server import create_app
    seen = []

    def upstream(request: httpx.Request) -> httpx.Response:
        seen.append((request.url.path, request.url.query.decode(), request.headers.get("range")))
        if request.headers.get("range"):
            return httpx.Response(206, content=b"ab", headers={"content-range": "bytes 0-1/10",
                                                               "accept-ranges": "bytes", "x-secret": "no"})
        return httpx.Response(200, json={"ok": True, "rows": []})

    s = _store(tmp_path, "procs: {}")
    app = create_app(s, autostart=False)
    auth = {"Authorization": f"Bearer {s.token}"}
    with TestClient(app) as c:
        app.state.proxy = httpx.AsyncClient(transport=httpx.MockTransport(upstream))
        assert c.get("/api/world/admin/assets").status_code == 401                 # the token, as everywhere
        r = c.get("/api/world/admin/assets?kind=audio&q=jane", headers=auth)
        assert r.status_code == 200 and r.json() == {"ok": True, "rows": []}
        assert seen[-1][:2] == ("/admin/assets", "kind=audio&q=jane")
        for ok in ("admin/assets/abc.glb", "admin/assets/abc.glb/skeleton", "admin/assets/abc.png/thumb",
                   "admin/assets/abc.glb/clips"):
            assert c.get(f"/api/world/{ok}", headers=auth).status_code == 200, ok
        r = c.get("/api/world/assets/a.mp3", headers={**auth, "Range": "bytes=0-1"})
        assert r.status_code == 206 and r.content == b"ab"
        assert r.headers["content-range"] == "bytes 0-1/10" and "x-secret" not in r.headers
        assert seen[-1][2] == "bytes=0-1"
        n = len(seen)
        for bad in ("admin/clients", "admin/delete", "state", "admin/assets/../state", "assets/..",
                    "admin/assets/a/b/c"):
            assert c.get(f"/api/world/{bad}", headers=auth).status_code == 404, bad
        assert c.post("/api/world/admin/assets", headers=auth).status_code == 404   # not a forwarded write
        assert len(seen) == n                                                        # none reached it
        # ...and one write: a thumbnail the page rendered (§7.4), to that route only, bounded.
        assert c.put("/api/world/admin/assets/m.glb/thumb?rev=1", content=b"img").status_code == 401
        r = c.put("/api/world/admin/assets/m.glb/thumb?rev=1", content=b"img",
                  headers={**auth, "content-type": "image/webp"})
        assert r.status_code == 200 and seen[-1][:2] == ("/admin/assets/m.glb/thumb", "rev=1")
        n = len(seen)
        for bad in ("admin/assets", "admin/assets/m.glb", "assets/m.glb", "admin/assets/../thumb",
                    "admin/delete"):
            assert c.put(f"/api/world/{bad}", content=b"x", headers=auth).status_code == 404, bad
        assert c.put("/api/world/admin/assets/m.glb/thumb", content=b"x" * ((1 << 20) + 1),
                     headers=auth).status_code == 413
        assert len(seen) == n


def test_world_writes_are_forwarded_by_name_and_bounded(tmp_path):
    """The Assets tab's writes (spec §7.5, §7.6): named routes only, each with its own size limit."""
    import httpx
    from fastapi.testclient import TestClient

    from conjure.ops.server import create_app
    seen = []

    def upstream(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path, len(request.content)))
        return httpx.Response(200, json={"ok": True})

    s = _store(tmp_path, "procs: {}")
    app = create_app(s, autostart=False)
    auth = {"Authorization": f"Bearer {s.token}"}
    with TestClient(app) as c:
        app.state.proxy = httpx.AsyncClient(transport=httpx.MockTransport(upstream))
        assert c.post("/api/world/admin/assets/a.glb/update", json={}).status_code == 401
        for ok in ("admin/assets/a.glb/update", "admin/assets/a.glb/delete", "admin/gc", "admin/gc/sweep",
                   "admin/polypizza/import", "admin/assets/import?filename=x.png&owner=bob", "admin/assets/import_splat",
                   "admin/assets/a.glb/retarget", "admin/retargets/remove", "admin/live",
                   "admin/assets/a.glb/place", "admin/snapshots/restore", "admin/assets/bulk"):
            assert c.post(f"/api/world/{ok}", json={}, headers=auth).status_code == 200, ok
        n = len(seen)
        for bad in ("admin/delete", "admin/tree", "update_asset", "admin/assets/a.glb", "admin/assets/a.glb/update/x",
                    "admin/snapshot", "admin/assets/a/b/update"):
            assert c.post(f"/api/world/{bad}", json={}, headers=auth).status_code == 404, bad
        assert c.post("/api/world/admin/assets/a.glb/update", content=b"x" * (70 << 10),
                      headers=auth).status_code == 413
        assert len(seen) == n, "nothing refused reached the world server"
        r = c.post("/api/world/admin/assets/import?filename=m.glb&owner=bob", content=b"x" * (2 << 20), headers=auth)
        assert r.status_code == 200 and seen[-1][2] == 2 << 20, "an import carries a whole file"
        assert c.get("/api/world/admin/polypizza?q=cow", headers=auth).status_code == 200
        assert c.get("/api/world/admin/polypizza/file?cid=x", headers=auth).status_code == 200
        for ok in ("admin/retargets", "admin/places?user=daniel", "admin/viewers", "admin/snapshots", "admin/search?q=x&scope=a/agents/b"):
            assert c.get(f"/api/world/{ok}", headers=auth).status_code == 200, ok


def test_jobs_run_the_real_command_and_a_writing_job_needs_a_snapshot(tmp_path, monkeypatch):
    import httpx
    from fastapi.testclient import TestClient

    from conjure.ops import server as ops
    caps = tmp_path / "vrh"
    (caps / "jane").mkdir(parents=True)
    monkeypatch.setattr(ops, "CAPTURES", caps)
    argv, writes = ops.job_argv(ops.JobReq(job="import-capture", capture="jane"))
    assert argv[1:] == ["scripts/import_capture.py", "temp/vrh/jane"] and writes is False, "dry by default"
    argv, writes = ops.job_argv(ops.JobReq(job="import-capture", capture="jane", commit=True))
    assert argv[-1] == "--commit" and writes
    assert ops.job_argv(ops.JobReq(job="refresh-models", force=True))[0][-2:] == ["refresh-models", "--force"]
    argv, writes = ops.job_argv(ops.JobReq(job="retarget-clips", source="a1.glb", target="b2.glb"))
    assert argv[-3:] == ["retarget-clips", "a1.glb", "b2.glb"] and writes is False, "a dry run takes no snapshot"
    argv, writes = ops.job_argv(ops.JobReq(job="retarget-clips", source="a1.glb", target="b2.glb", commit=True, max=3))
    assert argv[-2:] == ["--commit", "--max=3"] and writes is True
    argv, writes = ops.job_argv(ops.JobReq(job="update"))
    assert argv[1:] == ["-m", "conjure.update"] and writes is False, "an update writes no catalog: no snapshot"
    assert "update" not in ops.JOBS, "not a catalog job: the Assets tab's job list must not offer it"
    for bad in (ops.JobReq(job="rm"), ops.JobReq(job="import-capture", capture="../etc"),
                ops.JobReq(job="import-capture", capture="nobody"),
                ops.JobReq(job="retarget-clips", source="a1.glb", target="a1.glb"),
                ops.JobReq(job="retarget-clips", source="../x.glb", target="b2.glb"),
                ops.JobReq(job="retarget-clips", source="a1.glb; rm -rf ~", target="b2.glb")):
        with pytest.raises(ValueError):
            ops.job_argv(bad)

    world_up = {"v": False}

    def upstream(request: httpx.Request) -> httpx.Response:
        if not world_up["v"]:
            raise httpx.ConnectError("down")
        return httpx.Response(200, json={"ok": True, "snapshot": "/snaps/library-reindex.db"})

    s = _store(tmp_path, "procs: {}")
    app = ops.create_app(s, autostart=False)
    auth = {"Authorization": f"Bearer {s.token}"}
    started = []

    async def fake_start(name, svc, prof_name, prof, extra=None, title=""):
        started.append(svc["shell"])
        class P:  # noqa: D401 — the bits run_job reads
            def summary(self):
                return {"id": "job-1"}
        return P()

    with TestClient(app) as c:
        app.state.proxy = httpx.AsyncClient(transport=httpx.MockTransport(upstream))
        monkeypatch.setattr(app.state.sup, "start", fake_start)
        assert c.get("/api/jobs", headers=auth).json()["captures"] == ["jane"]
        r = c.post("/api/jobs", json={"job": "reindex"}, headers=auth)
        assert r.status_code == 502 and not started, "no snapshot, no job"
        world_up["v"] = True
        r = c.post("/api/jobs", json={"job": "reindex"}, headers=auth).json()
        assert r["ok"] and r["snapshot"] == "/snaps/library-reindex.db"
        assert "conjure.ctl reindex" in started[-1] and "snapshot:" in started[-1]


def test_a_service_cannot_take_the_name_of_one_of_the_pages_own_tabs(tmp_path):
    """A single-instance service's process id is its name, and its tab id is that id: a service named
    `assets` would open in place of the Assets tab (as the world server's did with the first World tab)."""
    s = _store(tmp_path, "procs: {}")
    for name in ("assets", "overview"):
        with pytest.raises(ValueError, match="page's own tabs"):
            s.put_service(name, {"shell": "true"})
    s.put_service("assets2", {"shell": "true"})


def test_voice_serves_browser_audio_by_default_and_the_host_mic_is_opt_in(tmp_path, monkeypatch):
    import conjure.ops.store as store
    monkeypatch.setattr(store, "_host_mic", lambda: False)
    s = Store(tmp_path / "cfg" / "ops.json", root=tmp_path)
    assert s.services["voice"]["profiles"]["default"]["args"] == ["--serve", "--no-mic"]
    assert "host-mic" not in s.services["voice"]["profiles"]
    monkeypatch.setattr(store, "_host_mic", lambda: True)
    s = Store(tmp_path / "cfg2" / "ops.json", root=tmp_path)
    assert s.services["voice"]["profiles"]["default"]["args"] == ["--serve", "--no-mic"]
    assert s.services["voice"]["profiles"]["host-mic"]["args"] == ["--serve"]
    s.put_profile("voice", "mine", {"args": ""})              # an existing ops.json is read, never reseeded
    again = Store(s.path, root=tmp_path)
    assert again.services["voice"]["profiles"]["mine"]["args"] == []
