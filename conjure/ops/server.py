"""The ops dashboard server — a web replacement for mprocs (docs/specs/ops.md).

Run with `python -m conjure.ops`. It starts, stops and swaps the Conjure servers under named profiles,
opens CLIs and shells as browser terminals, and shows what is live: world, space, agent, LLM, and who is
connected. It is its own process because it must outlive the world and agent servers it restarts.

Everything but the login page needs the access token (ops.json). A terminal here is a shell on this
machine, so there is no unauthenticated route, loopback included: behind `tailscale serve` every request
arrives from loopback, so loopback proves nothing.
"""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import json
import re
import subprocess
import time
from pathlib import Path
from typing import Any, Optional

import httpx
from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from ..config import DEFAULT_USER, ROOT, USERS_DIR, get_settings
from .flags import flags_for
from .procs import Supervisor
from .store import Store

STATIC = Path(__file__).parent / "static"
COOKIE = "conjure_ops"
# What the Assets tab may read from the world server (spec §7): the catalog routes and the asset bytes.
WORLD_READS = re.compile(r"^(admin/assets(/[^/]+(/(skeleton|thumb|clips))?)?|assets/[^/]+)$")
WORLD_READS_MORE = re.compile(r"^(admin/polypizza(/file)?|admin/retargets|admin/places|admin/viewers|admin/snapshots|admin/search)$")
WORLD_THUMB_PUT = re.compile(r"^admin/assets/[^/]+/thumb$")
# The writes it forwards (spec §7.5, §7.6), each by name, with the most it will carry.
WORLD_WRITES = [
    (re.compile(r"^admin/assets/[^/]+/(update|delete|retarget|place)$"), 64 << 10),
    (re.compile(r"^admin/retargets/remove$"), 4 << 10),
    (re.compile(r"^admin/live$"), 4 << 10),
    (re.compile(r"^admin/snapshots/restore$"), 4 << 10),
    (re.compile(r"^admin/assets/bulk$"), 64 << 10),
    (re.compile(r"^admin/gc(/sweep)?$"), 4 << 10),
    (re.compile(r"^admin/polypizza/import$"), 4 << 10),
    (re.compile(r"^admin/assets/import$"), 512 << 20),       # one file per request; a figure GLB is ~100 MB
    (re.compile(r"^admin/assets/import_splat$"), 256 << 20), # a splat avatar folder as base64 JSON (~40 MB)
]
PASS_HEADERS = {"content-type", "content-length", "content-range", "accept-ranges", "cache-control", "etag",
                "last-modified"}


class StartReq(BaseModel):
    service: str
    profile: str = "default"
    extra_args: list[str] = []
    title: str = ""


class JobReq(BaseModel):
    job: str
    capture: str = ""            # import-capture: a folder name under temp/vrh
    commit: bool = False         # import-capture: write, rather than the dry run
    force: bool = False          # refresh-models --force
    source: str = ""             # retarget-clips: figure A (its shipped clips)
    target: str = ""             # retarget-clips: figure B (gets them)
    max: int = 0                 # retarget-clips --max


# Heavy catalog jobs (spec §7.6): run as the real command in an ops terminal, never as a web form. Each
# says whether it writes the catalog; one that does gets a snapshot first, through the world server (ops
# never opens library.db).
CAPTURES = ROOT / "temp" / "vrh"
JOBS = {
    "reindex": ("embed every catalogued asset that has no vector yet", True),
    "caption": ("label the assets that have none (image → text)", True),
    "refresh-models": ("re-derive model attributes and clip signatures from their bytes", True),
    "import-capture": ("import one reconstructed capture (temp/vrh/<name>); dry run unless committed", True),
    "retarget-clips": ("retarget figure A's shipped clips for figure B; dry run unless committed", True),
}
_ASSET_ID = re.compile(r"^[A-Za-z0-9_-]+\.[a-z0-9]+$")


def job_argv(req: JobReq) -> tuple[list[str], bool]:
    """The command for a job, and whether it writes. ValueError for anything not on the list."""
    import sys
    py = sys.executable
    if req.job in ("reindex", "caption"):
        return [py, "-m", "conjure.ctl", req.job], True
    if req.job == "refresh-models":
        return [py, "-m", "conjure.ctl", "refresh-models", *(["--force"] if req.force else [])], True
    if req.job == "import-capture":
        name = req.capture.strip()
        if not name or not re.fullmatch(r"[A-Za-z0-9_.-]+", name) or name.startswith(".") \
                or not (CAPTURES / name).is_dir():
            raise ValueError(f"no capture {name!r} under temp/vrh")
        return [py, "scripts/import_capture.py", f"temp/vrh/{name}", *(["--commit"] if req.commit else [])], req.commit
    if req.job == "update":                  # this machine from origin/main (install.md §4); writes no catalog
        return [py, "-m", "conjure.update"], False
    if req.job == "retarget-clips":
        a, b = req.source.strip(), req.target.strip()
        if not (_ASSET_ID.match(a) and _ASSET_ID.match(b)) or a == b:
            raise ValueError("retarget-clips takes two different figure asset ids (like 9bdfa7657b6d6254.glb)")
        extra = (["--commit"] if req.commit else []) + ([f"--max={req.max}"] if req.max > 0 else [])
        return [py, "-m", "conjure.ctl", "retarget-clips", a, b, *extra], req.commit
    raise ValueError(f"no job {req.job!r}")


class KeyReq(BaseModel):
    value: Optional[str] = None           # a key to save or test; None or "" clears it (or tests the saved one)


class CliReq(BaseModel):
    user: str = DEFAULT_USER
    shell: bool = False


class ProfileReq(BaseModel):
    spec: dict[str, Any]
    rename_from: Optional[str] = None


class ServiceReq(BaseModel):
    spec: dict[str, Any]


def _err(msg: str, code: int = 400) -> JSONResponse:
    return JSONResponse({"ok": False, "error": msg}, status_code=code)


class Status:
    """Polls the world and agent servers and the machine, and keeps the latest of each."""

    def __init__(self) -> None:
        s = get_settings()
        self.world_url = s.world_url.rstrip("/")
        self.agent_url = s.agent_url.rstrip("/")
        self.data: dict[str, Any] = {"world": None, "agent": None, "git": None, "tailnet": None,
                                     "users": [], "urls": {"world": self.world_url, "agent": self.agent_url}}
        self._slow_at = 0.0

    async def poll(self, client: httpx.AsyncClient) -> None:
        self.data["world"] = await self._world(client)
        self.data["agent"] = await self._get(client, f"{self.agent_url}/status")
        if self.data["agent"] and self.data["agent"].get("error") == 404:   # an agent server older than /status
            self.data["agent"] = await self._get(client, f"{self.agent_url}/health")
        if time.monotonic() - self._slow_at > 15:
            self._slow_at = time.monotonic()
            self.data["git"] = await asyncio.to_thread(_git)
            self.data["tailnet"] = await asyncio.to_thread(_tailnet)
            self.data["users"] = _users()
        self.data["at"] = time.time()

    async def _world(self, client: httpx.AsyncClient) -> dict | None:
        r = await self._get(client, f"{self.world_url}/admin/clients")
        if r and r.get("error") == 404:                   # a world server older than /admin/clients
            st = await self._get(client, f"{self.world_url}/state")
            return {"ok": bool(st and st.get("ok")), "state": st, "clients": None} if st else None
        return r

    @staticmethod
    async def _get(client: httpx.AsyncClient, url: str) -> dict | None:
        try:
            r = await client.get(url, timeout=2.0)
        except httpx.HTTPError:
            return None                                   # down
        if r.status_code != 200:
            return {"ok": False, "error": r.status_code}
        try:
            return r.json()
        except ValueError:
            return {"ok": False, "error": "bad json"}


def _git() -> dict | None:
    def run(*a: str) -> str:
        return subprocess.run(["git", *a], cwd=ROOT, capture_output=True, text=True, timeout=5).stdout.strip()
    try:
        return {"branch": run("rev-parse", "--abbrev-ref", "HEAD"), "commit": run("log", "-1", "--format=%h %s"),
                "dirty": bool(run("status", "--porcelain"))}
    except Exception:  # noqa: BLE001
        return None


def _tailscale_bin() -> str | None:
    import shutil
    for c in (shutil.which("tailscale"), "/Applications/Tailscale.app/Contents/MacOS/Tailscale"):
        if c and Path(c).exists():
            return c
    return None


def _tailnet() -> dict | None:
    """This machine's MagicDNS name and what `tailscale serve` publishes, if Tailscale is up."""
    ts = _tailscale_bin()
    if not ts:
        return None
    try:
        st = json.loads(subprocess.run([ts, "status", "--json"], capture_output=True, text=True, timeout=5).stdout)
        host = (st.get("Self") or {}).get("DNSName", "").rstrip(".")
        sv = json.loads(subprocess.run([ts, "serve", "status", "--json"], capture_output=True, text=True,
                                       timeout=5).stdout or "{}") or {}
    except Exception:  # noqa: BLE001
        return None
    serves = {}
    for hp, cfg in (sv.get("Web") or {}).items():
        for h in (cfg.get("Handlers") or {}).values():
            serves[hp.rsplit(":", 1)[-1]] = h.get("Proxy", "")
    return {"host": host, "serves": serves}


def _users() -> list[str]:
    try:
        return sorted(p.name for p in USERS_DIR.iterdir() if p.is_dir() and not p.name.startswith(("_", ".")))
    except OSError:
        return []


def create_app(store: Store | None = None, autostart: bool = True) -> FastAPI:
    store = store or Store()
    events: set[WebSocket] = set()
    status = Status()
    dirty = asyncio.Event()

    def changed() -> None:
        dirty.set()

    sup = Supervisor(on_change=changed)

    def snapshot() -> dict:
        return {"type": "state", "procs": [p.summary() for p in sup.procs.values()],
                "config": store.public(), "status": status.data}

    async def push() -> None:
        msg = json.dumps(snapshot())
        for ws in list(events):
            try:
                await ws.send_text(msg)
            except Exception:  # noqa: BLE001
                events.discard(ws)

    async def pusher() -> None:
        while True:
            await dirty.wait()
            dirty.clear()
            await push()
            await asyncio.sleep(0.1)                      # coalesce bursts

    async def poller() -> None:
        async with httpx.AsyncClient() as client:
            while True:
                try:
                    await status.poll(client)
                except Exception as e:  # noqa: BLE001 — a status hiccup must not stop the loop
                    status.data["error"] = str(e)
                changed()
                await asyncio.sleep(2.0)

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.proxy = httpx.AsyncClient(timeout=httpx.Timeout(30.0, connect=2.0))
        tasks = [asyncio.create_task(pusher()), asyncio.create_task(poller())]
        if autostart:
            for sname, svc in store.services.items():
                for pname, prof in svc["profiles"].items():
                    if prof.get("autostart"):
                        await sup.start(sname, svc, pname, prof)
                        if svc.get("single"):
                            break
        try:
            yield
        finally:
            for t in tasks:
                t.cancel()
            await app.state.proxy.aclose()
            await sup.stop_all()

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.store, app.state.sup, app.state.status = store, sup, status

    # ---- auth
    def _authed(token: str | None) -> bool:
        return bool(token) and hmac.compare_digest(token, store.token)

    @app.middleware("http")
    async def auth(request: Request, call_next):
        path = request.url.path
        if path in ("/login", "/static/ops.css") :
            return await call_next(request)
        q = request.query_params.get("token")
        if q and _authed(q):                                # a link with the token: set the cookie, drop it from the URL
            resp = RedirectResponse(path or "/", status_code=303)
            resp.set_cookie(COOKIE, store.token, httponly=True, samesite="strict", max_age=60 * 60 * 24 * 90,
                            secure=request.headers.get("x-forwarded-proto") == "https")
            return resp
        if _authed(request.cookies.get(COOKIE)) or _authed(
                (request.headers.get("authorization") or "").removeprefix("Bearer ")):
            return await call_next(request)
        if path.startswith("/api/"):
            return _err("not signed in", 401)
        return RedirectResponse("/login", status_code=303)

    @app.get("/login")
    async def login() -> HTMLResponse:
        return HTMLResponse((STATIC / "login.html").read_text())

    @app.get("/")
    async def index() -> FileResponse:
        return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-store"})

    app.mount("/static", StaticFiles(directory=STATIC), name="static")

    # ---- config
    @app.get("/api/state")
    async def get_state() -> dict:
        return snapshot()

    @app.get("/api/flags/{service}")
    async def get_flags(service: str):
        try:
            svc = store.service(service)
        except ValueError as e:
            return _err(str(e), 404)
        if not svc.get("module"):
            return {"flags": [], "shell": svc.get("shell")}
        return await flags_for(svc["module"])

    @app.put("/api/services/{name}")
    async def put_service(name: str, req: ServiceReq):
        try:
            store.put_service(name, req.spec)
        except ValueError as e:
            return _err(str(e))
        changed()
        return {"ok": True}

    @app.delete("/api/services/{name}")
    async def delete_service(name: str):
        if any(p.running and p.service == name for p in sup.procs.values()):
            return _err(f"stop {name} first")
        try:
            store.delete_service(name)
        except ValueError as e:
            return _err(str(e))
        changed()
        return {"ok": True}

    @app.put("/api/services/{service}/profiles/{name}")
    async def put_profile(service: str, name: str, req: ProfileReq):
        try:
            store.put_profile(service, name, req.spec, req.rename_from)
        except ValueError as e:
            return _err(str(e))
        changed()
        return {"ok": True}

    @app.delete("/api/services/{service}/profiles/{name}")
    async def delete_profile(service: str, name: str):
        try:
            store.delete_profile(service, name)
        except ValueError as e:
            return _err(str(e))
        changed()
        return {"ok": True}

    # ---- processes
    @app.post("/api/start")
    async def start(req: StartReq):
        try:
            svc = store.service(req.service)
        except ValueError as e:
            return _err(str(e), 404)
        prof = svc["profiles"].get(req.profile)
        if prof is None:
            return _err(f"no profile {req.service}/{req.profile}", 404)
        p = await sup.start(req.service, svc, req.profile, prof, req.extra_args, req.title)
        return {"ok": True, "proc": p.summary()}

    @app.post("/api/cli")
    async def open_cli(req: CliReq):
        """A CLI REPL as `user`, in conversation or (`shell`) already in shell mode."""
        user = req.user.strip() or DEFAULT_USER
        if not all(c.isalnum() or c in "-_." for c in user):
            return _err("a user name is letters, digits, '-', '_' or '.'")
        try:
            svc = store.service("cli")
        except ValueError as e:
            return _err(str(e), 404)
        extra = ["--user", user] + (["--open-shell"] if req.shell else [])
        prof = dict(svc["profiles"].get("default") or next(iter(svc["profiles"].values())))
        prof["args"] = [a for a in prof.get("args", []) if a != "--open-shell"]
        p = await sup.start("cli", svc, "default", prof, extra, title=f"{'shell' if req.shell else 'cli'}:{user}")
        return {"ok": True, "proc": p.summary()}

    @app.post("/api/procs/{pid}/stop")
    async def stop(pid: str):
        if pid not in sup.procs:
            return _err("no such process", 404)
        asyncio.create_task(sup.stop(pid))
        return {"ok": True}

    @app.post("/api/procs/{pid}/restart")
    async def restart(pid: str):
        if pid not in sup.procs:
            return _err("no such process", 404)
        p = await sup.restart(pid)
        return {"ok": True, "proc": p.summary()}

    @app.delete("/api/procs/{pid}")
    async def remove(pid: str):
        p = sup.procs.get(pid)
        if p is None:
            return _err("no such process", 404)
        if p.running:
            return _err("stop it first")
        sup.remove(pid)
        return {"ok": True}

    # ---- the world server, for the Assets tab (spec §7)
    #
    # GET only, and only these routes: the browser holds the ops cookie, not a world-server credential, and
    # /admin on the world server trusts its caller — so ops forwards reads it has chosen and nothing else.
    # Range is passed through both ways because an <audio> element seeks with it: without a 206 Chrome
    # cannot set currentTime on an mp3, and the clip viewer's voice sync is a seek.
    @app.get("/api/world/{path:path}")
    async def world_proxy(path: str, request: Request):
        if not (WORLD_READS.match(path) or WORLD_READS_MORE.match(path)) or any(seg in (".", "..") or ".." in seg for seg in path.split("/")):
            return _err("not a forwarded route", 404)
        url = f"{status.world_url}/{path}"
        fwd = {k: v for k, v in request.headers.items() if k.lower() in ("range", "if-range", "if-none-match",
                                                                         "if-modified-since")}
        client = app.state.proxy
        try:
            upstream = await client.send(client.build_request("GET", url, params=request.query_params,
                                                              headers=fwd), stream=True)
        except httpx.HTTPError:
            return _err("the world server is down", 502)
        keep = {k: v for k, v in upstream.headers.items() if k.lower() in PASS_HEADERS}
        if "content-encoding" in upstream.headers:        # aiter_bytes decodes it, so the length no longer holds
            keep = {k: v for k, v in keep.items() if k.lower() != "content-length"}

        async def body():
            try:
                async for chunk in upstream.aiter_bytes():
                    yield chunk
            finally:
                await upstream.aclose()

        return StreamingResponse(body(), status_code=upstream.status_code, headers=keep)

    # The one write the page forwards: a thumbnail it rendered (§7.4). Disposable, re-encoded by the world
    # server, and bounded here too so a runaway page cannot stream it anything large.
    @app.put("/api/world/{path:path}")
    async def world_proxy_put(path: str, request: Request):
        if not WORLD_THUMB_PUT.match(path) or ".." in path:
            return _err("not a forwarded route", 404)
        data = await request.body()
        if len(data) > 1 << 20:
            return _err("too large", 413)
        try:
            r = await app.state.proxy.put(f"{status.world_url}/{path}", params=request.query_params, content=data,
                                          headers={"content-type": request.headers.get("content-type", "image/webp")})
        except httpx.HTTPError:
            return _err("the world server is down", 502)
        return Response(r.content, status_code=r.status_code, media_type=r.headers.get("content-type"))

    # The writes (§7.5, §7.6): named routes only, bounded. The page posts JSON, or a file's bytes for an import.
    @app.post("/api/world/{path:path}")
    async def world_proxy_post(path: str, request: Request):
        limit = next((n for rx, n in WORLD_WRITES if rx.match(path)), None)
        if limit is None or ".." in path:
            return _err("not a forwarded route", 404)
        if int(request.headers.get("content-length") or 0) > limit:
            return _err("too large", 413)
        data = await request.body()
        if len(data) > limit:
            return _err("too large", 413)
        try:
            r = await app.state.proxy.post(f"{status.world_url}/{path}", params=request.query_params, content=data,
                                           headers={"content-type": request.headers.get("content-type",
                                                                                        "application/json")},
                                           timeout=httpx.Timeout(600.0))
        except httpx.HTTPError:
            return _err("the world server is down", 502)
        return Response(r.content, status_code=r.status_code, media_type=r.headers.get("content-type"))

    # ---- API keys (§9). Values go in, never out: the page sees set / last four / shadowed.
    def _same_origin(request: Request) -> bool:
        """A browser sends Origin on every POST; it must be this page. No Origin means not a browser page
        (curl, a script), which must then hold the token as a bearer rather than ride the cookie."""
        origin = request.headers.get("origin")
        if origin is None:
            return (request.headers.get("authorization") or "").startswith("Bearer ")
        host = request.headers.get("x-forwarded-host") or request.headers.get("host") or ""
        return origin.split("://", 1)[-1] == host

    def _users_of(name: str) -> list[dict]:
        from .keys import KEYS
        svcs = set(KEYS[name][1])
        return [p.summary() for p in sup.procs.values() if p.running and p.service in svcs]

    @app.get("/api/keys")
    async def keys_list():
        from . import keys as K
        return {"ok": True, "keys": K.status(), "file": ".env", "mode": K.env_mode()}

    @app.post("/api/keys/{name}")
    async def keys_set(name: str, req: KeyReq, request: Request):
        from . import keys as K
        if not _same_origin(request):
            return _err("refused: not from this page", 403)
        try:
            K.write_key(name, (req.value or "").strip() or None)
        except ValueError as e:
            return _err(str(e))
        print(f"[ops] {name} {'changed' if req.value else 'cleared'} in .env", flush=True)
        return {"ok": True, "keys": K.status(), "mode": K.env_mode(), "restart": _users_of(name)}

    @app.post("/api/keys/{name}/test")
    async def keys_test(name: str, req: KeyReq, request: Request):
        from . import keys as K
        if not _same_origin(request):
            return _err("refused: not from this page", 403)
        return {"ok": True, **{"result": await K.test_key(name, (req.value or "").strip() or None)}}

    # ---- catalog jobs, in a terminal (§7.6)
    # ---- this machine's code against origin/main (install.md §4): the overview's Code card
    @app.get("/api/update")
    async def update_status(fetch: bool = True):
        from .. import update as U
        st = await asyncio.to_thread(U.status, fetch)
        return {"ok": True, **st, "follows": "main"}

    @app.get("/api/jobs")
    async def jobs():
        caps = sorted(p.name for p in CAPTURES.iterdir() if p.is_dir() and not p.name.startswith(".")) \
            if CAPTURES.is_dir() else []
        return {"ok": True, "jobs": [{"job": k, "about": v[0]} for k, v in JOBS.items()], "captures": caps}

    @app.post("/api/jobs")
    async def run_job(req: JobReq):
        try:
            argv, writes = job_argv(req)
        except ValueError as e:
            return _err(str(e))
        snap = None
        if writes:
            try:
                r = await app.state.proxy.post(f"{status.world_url}/admin/snapshot", json={"why": req.job})
                snap = r.json().get("snapshot")
            except (httpx.HTTPError, ValueError):
                snap = None
            if not snap:
                return _err("the world server could not take a snapshot of the catalog first, so the job did "
                            "not start (is it running?)", 502)
        import shlex
        cmd = shlex.join(argv)
        if snap:
            cmd = f"echo {shlex.quote('snapshot: ' + snap)}; {cmd}"
        svc = {"label": "Job", "single": False, "shell": cmd}
        p = await sup.start("job", svc, req.job, {"args": [], "env": {}}, None, title=f"job:{req.job}")
        return {"ok": True, "proc": p.summary(), "snapshot": snap}

    # ---- websockets
    def _ws_authed(ws: WebSocket) -> bool:
        return _authed(ws.cookies.get(COOKIE)) or _authed(ws.query_params.get("token"))

    @app.websocket("/api/events")
    async def ws_events(ws: WebSocket) -> None:
        if not _ws_authed(ws):
            await ws.close(code=4401)
            return
        await ws.accept()
        events.add(ws)
        try:
            await ws.send_text(json.dumps(snapshot()))
            while True:
                await ws.receive_text()                     # nothing to receive; this notices the close
        except WebSocketDisconnect:
            pass
        finally:
            events.discard(ws)

    @app.websocket("/api/term/{pid}")
    async def ws_term(ws: WebSocket, pid: str) -> None:
        """A terminal onto one process: binary frames out (replayed scrollback first), JSON in —
        `{"t":"i","d":text}` for keystrokes, `{"t":"r","rows":n,"cols":n}` for a resize."""
        if not _ws_authed(ws):
            await ws.close(code=4401)
            return
        p = sup.procs.get(pid)
        if p is None:
            await ws.close(code=4404)
            return
        await ws.accept()
        queue: asyncio.Queue[bytes] = asyncio.Queue()

        async def listener(data: bytes) -> None:
            queue.put_nowait(data)

        async def sender() -> None:
            await ws.send_bytes(bytes(p.buf))
            while True:
                data = await queue.get()
                while not queue.empty() and len(data) < 1 << 16:
                    data += queue.get_nowait()
                await ws.send_bytes(data)

        p.listeners.add(listener)
        task = asyncio.create_task(sender())
        try:
            while True:
                msg = json.loads(await ws.receive_text())
                if msg.get("t") == "i":
                    sup.write(pid, str(msg.get("d", "")).encode())
                elif msg.get("t") == "r":
                    sup.resize(pid, int(msg.get("rows", 32)), int(msg.get("cols", 120)))
        except (WebSocketDisconnect, ValueError, RuntimeError):
            pass
        finally:
            p.listeners.discard(listener)
            task.cancel()

    return app


def ensure_tailnet_serve(port: int, https_port: int) -> str:
    """Publish ops on the tailnet (`tailscale serve`), like scripts/serve.sh does for the world server.
    Returns a line to print. Leaves an https port that already points elsewhere alone."""
    ts = _tailscale_bin()
    if not ts:
        return "!! tailscale not found — ops is on this machine only"
    info = _tailnet()
    if not info or not info["host"]:
        return "!! Tailscale isn't up — ops is on this machine only"
    cur = info["serves"].get(str(https_port))
    target = f"http://127.0.0.1:{port}"
    if cur and not cur.rstrip("/").endswith(f":{port}"):
        return f"!! the tailnet's :{https_port} already proxies to {cur} — leaving it; pick another --tailnet-port"
    if not cur:
        r = subprocess.run([ts, "serve", "--bg", f"--https={https_port}", target], capture_output=True, text=True)
        if r.returncode != 0:
            return f"!! tailscale serve failed: {r.stderr.strip()}"
    return f"https://{info['host']}:{https_port}/" if https_port != 443 else f"https://{info['host']}/"


def main() -> int:
    import argparse

    import uvicorn

    ap = argparse.ArgumentParser(prog="conjure.ops", description="The Conjure ops dashboard (a web mprocs).")
    ap.add_argument("--host", default="127.0.0.1",
                    help="bind address (default loopback; reach it remotely with --tailnet)")
    ap.add_argument("--port", type=int, default=8070)
    ap.add_argument("--tailnet", action="store_true",
                    help="publish ops on the tailnet with `tailscale serve` (https, this machine's MagicDNS name)")
    ap.add_argument("--tailnet-port", type=int, default=8070, metavar="PORT",
                    help="the tailnet https port to publish on (default 8070)")
    ap.add_argument("--no-autostart", action="store_true", help="don't start profiles marked autostart")
    ap.add_argument("--new-token", action="store_true", help="replace the access token (signs every browser out)")
    args = ap.parse_args()

    store = Store()
    if args.new_token:
        import secrets
        store.token = secrets.token_urlsafe(24)
        store.save()
    if store.imported:
        print(f"==> imported from mprocs.yaml: {', '.join(store.imported)}", flush=True)
    print(f"==> config: {store.path}", flush=True)
    print(f"==> local:  http://127.0.0.1:{args.port}/?token={store.token}", flush=True)
    if args.tailnet:
        url = ensure_tailnet_serve(args.port, args.tailnet_port)
        print(f"==> remote: {url}?token={store.token}" if url.startswith("https") else url, flush=True)
    uvicorn.run(create_app(store, autostart=not args.no_autostart), host=args.host, port=args.port,
                log_level="warning")
    return 0
