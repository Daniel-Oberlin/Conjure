"""API keys from the ops dashboard (conjure/ops/keys.py, docs/specs/ops.md §9)."""
import asyncio
import hashlib
import os
import stat

import httpx
import pytest

from conjure.ops import keys as K

REAL_ENV = K.ENV_FILE


@pytest.fixture
def envfile(tmp_path, monkeypatch):
    real = hashlib.sha256(REAL_ENV.read_bytes()).hexdigest() if REAL_ENV.exists() else None
    p = tmp_path / ".env"
    p.write_text("# keys\nANTHROPIC_API_KEY=sk-old-aaaa1111\nCONJURE_LLM=claude\n\nexport XAI_API_KEY='xai-q-bbbb2222'\n")
    os.chmod(p, 0o644)
    monkeypatch.setattr(K, "ENV_FILE", p)
    monkeypatch.setattr(K, "_AT_START", K.read_env(p))
    for k in K.KEYS:
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-old-aaaa1111")      # as ops loaded it from .env
    monkeypatch.setenv("CONJURE_LLM", "claude")
    yield p
    after = hashlib.sha256(REAL_ENV.read_bytes()).hexdigest() if REAL_ENV.exists() else None
    assert after == real, "a test touched the repo's real .env"


def test_read_parses_comments_quotes_and_export(envfile):
    env = K.read_env()
    assert env == {"ANTHROPIC_API_KEY": "sk-old-aaaa1111", "CONJURE_LLM": "claude", "XAI_API_KEY": "xai-q-bbbb2222"}


def test_write_changes_one_line_keeps_the_rest_and_makes_the_file_owner_only(envfile):
    K.write_key("ANTHROPIC_API_KEY", "sk-new-cccc3333")
    text = envfile.read_text()
    assert text.startswith("# keys\nANTHROPIC_API_KEY=sk-new-cccc3333\nCONJURE_LLM=claude\n\n")
    assert stat.S_IMODE(envfile.stat().st_mode) == 0o600
    assert os.environ["ANTHROPIC_API_KEY"] == "sk-new-cccc3333", "ops' own environment follows"
    K.write_key("XAI_API_KEY", None)
    assert "XAI_API_KEY" not in envfile.read_text()
    K.write_key("POLY_PIZZA_API_KEY", "pp-dddd4444")
    assert envfile.read_text().endswith("POLY_PIZZA_API_KEY=pp-dddd4444\n")
    for bad in ("two\nlines", " padded ", ""):
        with pytest.raises(ValueError):
            K.write_key("OPENAI_API_KEY", bad)
    with pytest.raises(ValueError):
        K.write_key("CONJURE_LLM", "x")                              # only the keys it manages


def test_a_child_gets_env_as_it_is_now_unless_the_shell_exported_it(envfile, monkeypatch):
    envfile.write_text(envfile.read_text().replace("sk-old-aaaa1111", "sk-hand-eeee5555")
                       .replace("CONJURE_LLM=claude", "CONJURE_LLM=grok"))   # edited by hand since ops started
    monkeypatch.setenv("OPENAI_API_KEY", "sk-shell-ffff6666")       # exported by the shell, not in .env
    child = K.child_overrides(dict(os.environ))
    assert child["ANTHROPIC_API_KEY"] == "sk-hand-eeee5555", "not the value ops read at its start"
    assert child["CONJURE_LLM"] == "grok"
    assert child["OPENAI_API_KEY"] == "sk-shell-ffff6666", "the shell's own export still wins"
    envfile.write_text("CONJURE_LLM=grok\n")                       # a key removed by hand
    assert "ANTHROPIC_API_KEY" not in K.child_overrides(dict(os.environ))


def test_status_gives_set_last_four_and_shadowing_never_the_value(envfile, monkeypatch):
    monkeypatch.setenv("GOOGLE_API_KEY", "AIza-shell-9999")
    st = {k["name"]: k for k in K.status()}
    assert st["ANTHROPIC_API_KEY"]["set"] and st["ANTHROPIC_API_KEY"]["last4"] == "1111"
    assert not st["OPENAI_API_KEY"]["set"]
    assert st["GOOGLE_API_KEY"]["shadowed"]
    assert "sk-old" not in repr(st) and "aaaa" not in repr(st)


def test_a_key_test_says_accepted_or_rejected_and_never_echoes_the_key(envfile):
    seen = []

    def provider(request: httpx.Request) -> httpx.Response:
        seen.append((request.url.host, str(request.url), dict(request.headers)))
        key = request.headers.get("x-api-key") or request.headers.get("x-goog-api-key") or ""
        if key == "good-key-1234":
            return httpx.Response(200, json={"data": []})
        return httpx.Response(401, json={"error": {"message": f"invalid x-api-key {key}"}})

    async def run(name, value=None):
        async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as c:
            return await K.test_key(name, value, client=c)

    assert asyncio.run(run("ANTHROPIC_API_KEY", "good-key-1234"))["message"] == "accepted"
    bad = asyncio.run(run("ANTHROPIC_API_KEY"))                     # the saved one
    assert not bad["ok"] and "rejected" in bad["message"] and "sk-old" not in repr(bad)
    assert seen[-1][0] == "api.anthropic.com"
    asyncio.run(run("GOOGLE_API_KEY", "good-key-1234"))
    assert seen[-1][0] == "generativelanguage.googleapis.com" and "good-key" not in seen[-1][1], "header, not URL"
    assert asyncio.run(run("OPENAI_API_KEY"))["message"] == "no key to test"


def test_key_routes_refuse_another_origin_and_return_no_values(tmp_path, envfile):
    from fastapi.testclient import TestClient

    from conjure.ops.server import create_app
    from test_ops import _store
    s = _store(tmp_path, "procs: {}")
    auth = {"Authorization": f"Bearer {s.token}"}
    with TestClient(create_app(s, autostart=False)) as c:
        r = c.get("/api/keys", headers=auth).json()
        assert r["ok"] and "sk-old" not in repr(r) and r["mode"] == "0o644"
        evil = {**auth, "Origin": "https://evil.example"}
        assert c.post("/api/keys/OPENAI_API_KEY", json={"value": "sk-x-12345678"}, headers=evil).status_code == 403
        c.cookies.set("conjure_ops", s.token)
        assert c.post("/api/keys/OPENAI_API_KEY", json={"value": "sk-x-12345678"}).status_code == 403, \
            "no Origin and no bearer: not this page"
        r = c.post("/api/keys/OPENAI_API_KEY", json={"value": "sk-x-12345678"},
                   headers={"Origin": "http://testserver"}).json()
        assert r["ok"] and "sk-x-1234" not in repr(r) and r["mode"] == "0o600"
        assert "OPENAI_API_KEY=sk-x-12345678" in envfile.read_text()
