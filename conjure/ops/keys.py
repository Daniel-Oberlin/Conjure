"""API keys, from the ops dashboard (docs/specs/ops.md §9): see which are set, replace or clear one, test it.

The keys stay where they always were, in the repo's git-ignored `.env`. Ops is the only writer: it already
owns the processes that read them, and no other server gets a route that touches a secret. A value never
leaves this process toward the page; the page sees whether a key is set and its last four characters.

**`.env` wins for what ops starts.** Ops loads `.env` into its own environment at start, its children
inherit that environment, and `load_dotenv` does not override an inherited variable. So without this, a
key changed in `.env` (here or by hand) reached nothing until ops itself restarted: a restarted agent got
the value ops had read at ITS start. `child_overrides` hands each new process the file as it is now — for
every variable `.env` set at ops' start, not only keys. A variable the shell exported, which `.env` never
supplied, still wins as before; the Keys card says when a key is shadowed like that.
"""
from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Optional

import httpx

from ..config import ROOT

ENV_FILE = ROOT / ".env"

# env var → (label, the ops services that read it at start, how to test it)
KEYS: dict[str, tuple[str, tuple[str, ...]]] = {
    "ANTHROPIC_API_KEY": ("Anthropic", ("agent", "world")),
    "OPENAI_API_KEY": ("OpenAI", ("agent", "world")),
    "GOOGLE_API_KEY": ("Google (Gemini)", ("agent", "world")),
    "XAI_API_KEY": ("xAI (Grok)", ("agent", "world", "voice")),
    "POLY_PIZZA_API_KEY": ("Poly Pizza", ("world",)),
}

_LINE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*?)\s*$")


def _unquote(v: str) -> str:
    if len(v) >= 2 and v[0] == v[-1] and v[0] in "'\"":
        return v[1:-1]
    return re.sub(r"\s+#.*$", "", v)                  # `KEY=value  # note`


def read_env(path: Optional[Path] = None) -> dict[str, str]:
    """`.env` as name → value (the last assignment wins, as `load_dotenv`'s does). The path is looked up
    when called, never bound as a default: a default is fixed when the function is defined, so a test that
    repoints `ENV_FILE` would still have read (and, in `write_key`, written) the real file."""
    path = ENV_FILE if path is None else path
    out: dict[str, str] = {}
    try:
        text = path.read_text()
    except OSError:
        return out
    for line in text.splitlines():
        if line.lstrip().startswith("#"):
            continue
        m = _LINE.match(line)
        if m:
            out[m.group(1)] = _unquote(m.group(2))
    return out


# What `.env` said when this process started: how a value in our environment is told apart as one `.env`
# supplied (and so one a later `.env` should replace) from one the shell exported.
_AT_START = read_env()


def write_key(name: str, value: Optional[str], path: Optional[Path] = None) -> None:
    """Set `name` in `.env` to `value`, or remove it (`None` / empty). Only that variable's lines change;
    comments, order and every other line stay. Written atomically, and owner-only (0600)."""
    path = ENV_FILE if path is None else path
    if name not in KEYS:
        raise ValueError(f"{name!r} is not a key this page manages")
    if value is not None and (not value or any(c in value for c in "\r\n\0") or value != value.strip()):
        raise ValueError("a key is one line, with no spaces at its ends")
    try:
        lines = path.read_text().splitlines()
    except FileNotFoundError:
        lines = []
    out, done = [], False
    for line in lines:
        m = _LINE.match(line) if not line.lstrip().startswith("#") else None
        if m and m.group(1) == name:
            if value and not done:
                out.append(f"{name}={value}")
                done = True
            continue                                  # a second assignment would shadow this one: dropped
        out.append(line)
    if value and not done:
        out.append(f"{name}={value}")
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write("\n".join(out) + "\n")
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)
    # Ops' own environment follows, so status and anything reading it here sees the new value.
    if name in os.environ and os.environ.get(name) == _AT_START.get(name):
        if value:
            os.environ[name] = value
        else:
            os.environ.pop(name, None)
    _AT_START[name] = value or ""
    if not value:
        _AT_START.pop(name, None)


def child_overrides(env: dict[str, str]) -> dict[str, str]:
    """`env` (a copy of ours, for a child) with `.env` as it is NOW for every variable `.env` supplied: a
    value changed since ops started is the new one, a variable removed is removed. A variable the shell
    exported (it differs from what `.env` said at start, or `.env` never had it) is left alone."""
    now = read_env()
    for k in set(now) | set(_AT_START):
        inherited = env.get(k)
        from_env_file = inherited is None or inherited == _AT_START.get(k)
        if not from_env_file:
            continue
        if k in now and now[k] != "":
            env[k] = now[k]
        elif k in _AT_START or k in now:
            env.pop(k, None)
    return env


def status() -> list[dict]:
    """Each key: set or not, its last four characters, and whether the shell's environment shadows `.env`."""
    now = read_env()
    out = []
    for name, (label, used_by) in KEYS.items():
        file_v = now.get(name) or ""
        env_v = os.environ.get(name) or ""
        shadowed = bool(env_v) and env_v != (_AT_START.get(name) or "") and env_v != file_v
        v = env_v if shadowed else file_v
        out.append({"name": name, "label": label, "used_by": list(used_by), "set": bool(v),
                    "last4": v[-4:] if len(v) >= 8 else ("…" if v else ""),
                    "shadowed": shadowed})
    return out


def env_mode() -> Optional[str]:
    try:
        return oct(ENV_FILE.stat().st_mode & 0o777)
    except OSError:
        return None


# ---- tests: one cheap, read-only call to the provider the key belongs to

def _probe(name: str, key: str) -> httpx.Request:
    if name == "ANTHROPIC_API_KEY":
        return httpx.Request("GET", "https://api.anthropic.com/v1/models?limit=1",
                             headers={"x-api-key": key, "anthropic-version": "2023-06-01"})
    if name == "OPENAI_API_KEY":
        return httpx.Request("GET", "https://api.openai.com/v1/models", headers={"Authorization": f"Bearer {key}"})
    if name == "GOOGLE_API_KEY":                      # in a header, never the URL (URLs get logged)
        return httpx.Request("GET", "https://generativelanguage.googleapis.com/v1beta/models?pageSize=1",
                             headers={"x-goog-api-key": key})
    if name == "XAI_API_KEY":
        return httpx.Request("GET", "https://api.x.ai/v1/models", headers={"Authorization": f"Bearer {key}"})
    if name == "POLY_PIZZA_API_KEY":
        return httpx.Request("GET", "https://api.poly.pizza/v1.1/search/chair?Limit=1", headers={"x-auth-token": key})
    raise ValueError(f"no test for {name!r}")


async def test_key(name: str, value: Optional[str] = None, *,
                   client: Optional[httpx.AsyncClient] = None) -> dict:
    """`{ok, status, message}` for `value` (a key not yet saved) or the saved one. Never echoes the key."""
    if name not in KEYS:
        return {"ok": False, "message": f"{name!r} is not a key this page manages"}
    key = value
    if not key:                                       # the saved one: what a restarted process would get
        st = next(k for k in status() if k["name"] == name)
        key = os.environ.get(name) if st["shadowed"] else read_env().get(name)
    if not key:
        return {"ok": False, "message": "no key to test"}
    own = client is None
    client = client or httpx.AsyncClient(timeout=10.0)
    try:
        r = await client.send(_probe(name, key))
    except httpx.HTTPError as exc:
        return {"ok": False, "message": f"could not reach the provider: {type(exc).__name__}"}
    finally:
        if own:
            await client.aclose()
    if r.status_code == 200:
        return {"ok": True, "status": 200, "message": "accepted"}
    if r.status_code in (401, 403):
        return {"ok": False, "status": r.status_code, "message": "rejected: the provider does not accept this key"}
    if r.status_code == 429:
        return {"ok": True, "status": 429, "message": "accepted, but rate-limited right now"}
    try:
        detail = r.json()
        detail = (detail.get("error") or {}).get("message") if isinstance(detail.get("error"), dict) \
            else detail.get("error") or detail.get("message") or ""
    except ValueError:
        detail = ""
    detail = str(detail or r.reason_phrase).replace(key, "…")[:160]
    return {"ok": False, "status": r.status_code, "message": f"{r.status_code}: {detail}"}
