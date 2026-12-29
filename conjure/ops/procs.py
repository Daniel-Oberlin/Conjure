"""The ops supervisor: runs each process on its own pseudo-terminal and fans its output to viewers.

Every process — a server or an interactive CLI — gets a PTY, not pipes. That keeps `conjure.cli`'s
prompt_toolkit line editor exactly as it is in a terminal, keeps colour on, and lets the browser's
xterm.js render the stream byte-for-byte. Output is kept in a scrollback ring so a viewer that attaches
late (or reloads) is replayed what it missed.

Each child leads its own session and process group, so stop signals the whole tree (uvicorn's workers, a
shell's jobs): SIGINT, then SIGTERM, then SIGKILL, each after a grace period — what a Ctrl+C in mprocs
did, with a guarantee at the end. When ops itself exits it stops everything it started.
"""

from __future__ import annotations

import asyncio
import fcntl
import os
import pty
import shlex
import shutil
import signal
import struct
import sys
import termios
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Awaitable, Callable

from ..config import ROOT

SCROLLBACK = 1 << 20                 # bytes of output kept per process for late viewers

Listener = Callable[[bytes], Awaitable[None]]


@dataclass
class Proc:
    id: str
    service: str
    profile: str
    argv: list[str]
    display: str                     # the command as a person reads it
    env: dict[str, str]
    pid: int = 0
    fd: int = -1
    started: float = 0.0
    ended: float = 0.0
    exit_code: int | None = None
    stopping: bool = False
    title: str = ""
    buf: bytearray = field(default_factory=bytearray)
    listeners: set = field(default_factory=set)
    cols: int = 120
    rows: int = 32

    @property
    def running(self) -> bool:
        return self.pid > 0 and self.exit_code is None

    def summary(self) -> dict:
        return {"id": self.id, "service": self.service, "profile": self.profile, "title": self.title,
                "command": self.display, "pid": self.pid, "running": self.running,
                "stopping": self.stopping, "started": self.started, "ended": self.ended,
                "exit_code": self.exit_code}


def child_env(extra: dict[str, str]) -> dict[str, str]:
    """The environment every child gets: ours, with the venv first on PATH (what `source scripts/activate`
    did in mprocs), a colour terminal, and the profile's own variables last."""
    env = dict(os.environ)
    venv = Path(sys.executable).parent
    env["PATH"] = f"{venv}{os.pathsep}{env.get('PATH', '')}"
    env["VIRTUAL_ENV"] = str(venv.parent)
    env["TERM"] = "xterm-256color"
    env["COLORTERM"] = "truecolor"
    env["FORCE_COLOR"] = "1"
    env["PYTHONUNBUFFERED"] = "1"
    env.pop("CONJURE_OPS_TOKEN", None)
    from .keys import child_overrides                   # `.env` as it is now, not as ops read it (keys.py)
    child_overrides(env)
    env.update(extra)
    return env


def shell_bin() -> str:
    """The shell that runs a `shell` service's command: zsh where there is one (every Mac), else bash
    (Fedora and most Linux ship no zsh), else /bin/sh. Not $SHELL: a command must mean the same thing
    whoever started ops, and fish would not read `source x && y`."""
    return shutil.which("zsh") or shutil.which("bash") or "/bin/sh"


def build_argv(service: dict, profile: dict, extra_args: list[str] | None = None) -> tuple[list[str], str]:
    """(argv, display) for a service run with a profile."""
    args = list(profile.get("args") or []) + list(extra_args or [])
    if service.get("module"):
        argv = [sys.executable, "-m", service["module"], *args]
        return argv, shlex.join(["python", "-m", service["module"], *args])
    cmd = service.get("shell") or "true"
    if args:
        cmd = f"{cmd} {shlex.join(args)}"
    return [shell_bin(), "-c", cmd], cmd


class Supervisor:
    def __init__(self, on_change: Callable[[], None] | None = None) -> None:
        self.procs: dict[str, Proc] = {}
        self._seq = 0
        self._on_change = on_change or (lambda: None)

    # ---- lifecycle
    def _new_id(self, service: str, single: bool) -> str:
        if single:
            return service
        self._seq += 1
        return f"{service}-{self._seq}"

    def find_single(self, service: str) -> Proc | None:
        p = self.procs.get(service)
        return p if p and p.running else None

    async def start(self, service_name: str, service: dict, profile_name: str, profile: dict,
                    extra_args: list[str] | None = None, title: str = "") -> Proc:
        single = bool(service.get("single"))
        if single:
            old = self.procs.get(service_name)
            if old and old.running:
                await self.stop(old.id)
        argv, display = build_argv(service, profile, extra_args)
        env = child_env(profile.get("env") or {})
        p = Proc(id=self._new_id(service_name, single), service=service_name, profile=profile_name,
                 argv=argv, display=display, env=env, title=title or f"{service_name}:{profile_name}")
        self._spawn(p)
        self.procs[p.id] = p
        self._on_change()
        return p

    async def restart(self, pid: str) -> Proc:
        p = self.procs[pid]
        if p.running:
            await self.stop(pid)
        p.exit_code, p.ended, p.stopping = None, 0.0, False
        p.buf.extend(b"\r\n\x1b[2m--- restarted ---\x1b[0m\r\n")
        self._spawn(p)
        self._on_change()
        return p

    def _spawn(self, p: Proc) -> None:
        master, slave = pty.openpty()
        _set_winsize(slave, p.rows, p.cols)
        pid = os.fork()
        if pid == 0:                                       # child: new session, PTY as controlling tty
            try:
                os.setsid()
                fcntl.ioctl(slave, termios.TIOCSCTTY, 0)
                for fd in (0, 1, 2):
                    os.dup2(slave, fd)
                os.close(master)
                if slave > 2:
                    os.close(slave)
                os.chdir(ROOT)
                signal.signal(signal.SIGINT, signal.SIG_DFL)
                signal.signal(signal.SIGTERM, signal.SIG_DFL)
                os.execvpe(p.argv[0], p.argv, p.env)
            except BaseException as e:                     # noqa: BLE001 — report and die, never return
                os.write(2, f"ops: could not start {p.argv[0]}: {e}\r\n".encode())
            finally:
                os._exit(127)
        os.close(slave)
        os.set_blocking(master, False)
        p.pid, p.fd, p.started = pid, master, time.time()
        asyncio.get_running_loop().add_reader(master, self._on_readable, p)

    def _on_readable(self, p: Proc) -> None:
        try:
            data = os.read(p.fd, 65536)
        except BlockingIOError:
            return
        except OSError:
            data = b""
        if not data:                                       # EOF / EIO: the child closed its side
            self._close(p)
            return
        p.buf.extend(data)
        if len(p.buf) > SCROLLBACK:
            del p.buf[: len(p.buf) - SCROLLBACK]
        for fn in list(p.listeners):
            asyncio.ensure_future(fn(data))

    def _close(self, p: Proc) -> None:
        if p.fd < 0:
            return
        loop = asyncio.get_running_loop()
        loop.remove_reader(p.fd)
        try:
            os.close(p.fd)
        except OSError:
            pass
        p.fd = -1
        asyncio.ensure_future(self._reap(p))

    async def _reap(self, p: Proc) -> None:
        for _ in range(100):                               # the PTY closes a moment before the exit
            try:
                pid, status = os.waitpid(p.pid, os.WNOHANG)
            except ChildProcessError:
                pid, status = p.pid, 0
            if pid:
                p.exit_code = os.waitstatus_to_exitcode(status)
                break
            await asyncio.sleep(0.05)
        else:
            p.exit_code = -1
        p.ended = time.time()
        p.stopping = False
        msg = f"\r\n\x1b[2m--- exited ({p.exit_code}) ---\x1b[0m\r\n".encode()
        p.buf.extend(msg)
        for fn in list(p.listeners):
            asyncio.ensure_future(fn(msg))
        self._on_change()

    async def stop(self, pid: str, grace: float = 5.0) -> None:
        p = self.procs.get(pid)
        if not p or not p.running:
            return
        p.stopping = True
        self._on_change()
        for sig, wait in ((signal.SIGINT, grace), (signal.SIGTERM, 3.0), (signal.SIGKILL, 2.0)):
            try:
                os.killpg(p.pid, sig)
            except ProcessLookupError:
                pass
            deadline = time.monotonic() + wait
            while time.monotonic() < deadline:
                if p.exit_code is not None:
                    return
                if p.fd < 0 and _gone(p.pid):              # PTY closed and the child is reaped
                    break
                await asyncio.sleep(0.1)
            if p.exit_code is not None:
                return
        if p.fd >= 0:
            self._close(p)

    def remove(self, pid: str) -> None:
        p = self.procs.get(pid)
        if p and not p.running:
            del self.procs[pid]
            self._on_change()

    async def stop_all(self) -> None:
        await asyncio.gather(*(self.stop(i, grace=3.0) for i, p in list(self.procs.items()) if p.running))

    # ---- terminal I/O
    def write(self, pid: str, data: bytes) -> None:
        p = self.procs.get(pid)
        if p and p.running and p.fd >= 0:
            try:
                os.write(p.fd, data)
            except OSError:
                pass

    def resize(self, pid: str, rows: int, cols: int) -> None:
        p = self.procs.get(pid)
        if not p:
            return
        p.rows, p.cols = max(2, rows), max(10, cols)
        if p.fd >= 0:
            _set_winsize(p.fd, p.rows, p.cols)
            try:
                os.killpg(p.pid, signal.SIGWINCH)
            except ProcessLookupError:
                pass


def _gone(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return False
    except ProcessLookupError:
        return True
    except PermissionError:
        return False


def _set_winsize(fd: int, rows: int, cols: int) -> None:
    try:
        fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
    except OSError:
        pass
