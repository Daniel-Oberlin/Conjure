"""A participant's body: a headless browser running the real Conjure client as that participant
(docs/plans/participants.md — the observer level's body and sight, pulled forward).

The page is the ordinary client opened with `?user=<participant>&body=1`. `client/conjure-body.js` then
hands its camera to us instead of the mouse and keyboard, and the client's own presence tick reports that
camera to the world server with `avatar: "orb"`, so everyone present sees the participant as an orb where it
stands, looking where it looks. Because it *is* the client, what it sees is what a headset draws: the same
models, textures, skies and modules, with no second renderer to drift.

Driven over the Chrome DevTools Protocol (a websocket; no Playwright). One body per process, started on
first use and closed with the process. `conjure.mind_mcp` exposes it as `move`, `look_at` and
`look(what="view"|"map")`.

Env: CONJURE_WORLD_URL (default http://localhost:8080), CONJURE_PARTICIPANT (default claude),
CONJURE_BODY_CHROME (the browser binary; default: Google Chrome, then Chromium).
"""

from __future__ import annotations

import asyncio
import atexit
import base64
import itertools
import json
import os
import shutil
import signal
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Optional
from urllib.parse import quote

import httpx
import websockets

WORLD = os.environ.get("CONJURE_WORLD_URL", "http://localhost:8080").rstrip("/")
PARTICIPANT = os.environ.get("CONJURE_PARTICIPANT", "claude")
WINDOW = (480, 360)          # the idle page's size: small, so the always-running render loop is cheap.
                             # Pictures are rendered at their own size (conjure-body.js `shoot`).

CANDIDATES = [
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
    "google-chrome", "chromium", "chromium-browser",
]


class BodyError(RuntimeError):
    pass


def _chrome() -> str:
    env = os.environ.get("CONJURE_BODY_CHROME")
    for c in ([env] if env else []) + CANDIDATES:
        if c and (Path(c).exists() or shutil.which(c)):
            return c
    raise BodyError("no Chrome or Chromium found for the body — set CONJURE_BODY_CHROME")


class Body:
    def __init__(self) -> None:
        self.proc: Optional[subprocess.Popen] = None
        self.ws = None
        self.profile: Optional[str] = None
        self._ids = itertools.count(1)
        self._pending: dict[int, asyncio.Future] = {}
        self._reader: Optional[asyncio.Task] = None
        self._lock = asyncio.Lock()
        self.renderer = ""

    @property
    def alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None and self.ws is not None

    async def ensure(self) -> None:
        """Start the body if it isn't running: launch the browser, open the client, wait until the world
        has arrived and the camera is ours."""
        async with self._lock:
            if self.alive:
                return
            await self._close()
            try:
                r = httpx.get(WORLD + "/", timeout=5)
                r.raise_for_status()
            except httpx.HTTPError as exc:
                raise BodyError(f"the world server isn't answering at {WORLD} ({exc.__class__.__name__})")
            self.profile = tempfile.mkdtemp(prefix="conjure-body-")
            args = [
                _chrome(), "--headless=new", "--remote-debugging-port=0", f"--user-data-dir={self.profile}",
                f"--window-size={WINDOW[0]},{WINDOW[1]}", "--no-first-run", "--no-default-browser-check",
                "--mute-audio", "--autoplay-policy=no-user-gesture-required", "--ignore-gpu-blocklist",
                "--enable-webgl", "--hide-scrollbars", "about:blank",
            ]
            self.proc = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                         start_new_session=True)
            port_file = Path(self.profile) / "DevToolsActivePort"
            for _ in range(100):
                if port_file.exists() and port_file.read_text().strip():
                    break
                if self.proc.poll() is not None:
                    raise BodyError("the body's browser exited at start")
                await asyncio.sleep(0.1)
            else:
                raise BodyError("the body's browser didn't open its debugging port")
            port = int(port_file.read_text().split()[0])
            async with httpx.AsyncClient() as c:
                pages = (await c.get(f"http://127.0.0.1:{port}/json")).json()
            page = next(p for p in pages if p.get("type") == "page")
            self.ws = await websockets.connect(page["webSocketDebuggerUrl"], max_size=None)
            self._reader = asyncio.create_task(self._read())
            await self._send("Page.enable")
            await self._send("Page.navigate", url=f"{WORLD}/?user={quote(PARTICIPANT)}&body=1")
            for _ in range(300):                       # up to 30 s for A-Frame, the socket and the world
                await asyncio.sleep(0.1)
                ok = await self.eval("!!(window.ConjureBody && window.ConjureBody.ready "
                                     "&& document.getElementById('world-root'))")
                if ok:
                    break
            else:
                raise BodyError("the client page didn't come up in the body's browser")
            await asyncio.sleep(1.5)                   # the first snapshot's entities and models
            self.renderer = await self.eval(
                "(() => { const g = document.querySelector('a-scene').renderer.getContext();"
                " const d = g.getExtension('WEBGL_debug_renderer_info');"
                " return d ? g.getParameter(d.UNMASKED_RENDERER_WEBGL) : g.getParameter(g.RENDERER); })()") or ""

    async def _read(self) -> None:
        try:
            async for raw in self.ws:
                msg = json.loads(raw)
                fut = self._pending.pop(msg.get("id"), None)
                if fut and not fut.done():
                    fut.set_result(msg)
        except Exception:
            pass
        for fut in self._pending.values():
            if not fut.done():
                fut.set_exception(BodyError("the body's browser went away"))
        self._pending.clear()
        self.ws = None

    async def _send(self, method: str, timeout: float = 30.0, **params) -> dict:
        if self.ws is None:
            raise BodyError("the body isn't running")
        i = next(self._ids)
        fut = asyncio.get_running_loop().create_future()
        self._pending[i] = fut
        await self.ws.send(json.dumps({"id": i, "method": method, "params": params}))
        msg = await asyncio.wait_for(fut, timeout)
        if "error" in msg:
            raise BodyError(f"{method}: {msg['error'].get('message')}")
        return msg.get("result", {})

    async def eval(self, expr: str, timeout: float = 30.0) -> Any:
        r = await self._send("Runtime.evaluate", timeout=timeout, expression=expr,
                             returnByValue=True, awaitPromise=True)
        if r.get("exceptionDetails"):
            d = r["exceptionDetails"]
            raise BodyError("page error: " + (d.get("exception", {}).get("description") or d.get("text", "?"))[:300])
        return r.get("result", {}).get("value")

    async def call(self, fn: str, *args: Any) -> Any:
        """ConjureBody.<fn>(…args) in the page."""
        await self.ensure()
        return await self.eval(f"window.ConjureBody.{fn}(" + ", ".join(json.dumps(a) for a in args) + ")")

    async def picture(self, fn: str, opts: dict) -> bytes:
        url = await self.call(fn, opts)
        if not url or not isinstance(url, str) or "," not in url:
            raise BodyError("the body couldn't render a picture")
        return base64.b64decode(url.split(",", 1)[1])

    async def _close(self) -> None:
        if self._reader:
            self._reader.cancel()
            self._reader = None
        if self.ws is not None:
            try:
                await self.ws.close()
            except Exception:
                pass
            self.ws = None
        self._kill()

    def _kill(self) -> None:
        if self.proc and self.proc.poll() is None:
            try:
                os.killpg(self.proc.pid, signal.SIGTERM)
            except (ProcessLookupError, PermissionError):
                self.proc.terminate()
            try:
                self.proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        self.proc = None
        if self.profile:
            shutil.rmtree(self.profile, ignore_errors=True)
            self.profile = None

    async def leave(self) -> None:
        async with self._lock:
            await self._close()


BODY = Body()
atexit.register(BODY._kill)
