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
