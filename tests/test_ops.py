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


def test_build_argv_runs_modules_with_this_python_and_shells_with_zsh():
    import sys
    argv, shown = build_argv({"module": "conjure.cli"}, {"args": ["--user", "guest"]}, ["--open-shell"])
    assert argv == [sys.executable, "-m", "conjure.cli", "--user", "guest", "--open-shell"]
    assert shown == "python -m conjure.cli --user guest --open-shell"
    argv, _ = build_argv({"shell": "scripts/serve.sh"}, {"args": ["a b"]})
    assert argv == ["/bin/zsh", "-c", "scripts/serve.sh 'a b'"]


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
        assert c.post("/api/world/admin/assets", headers=auth).status_code == 405   # reads only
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
