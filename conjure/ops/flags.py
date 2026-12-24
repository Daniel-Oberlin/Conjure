"""Read a module's command-line flags from its own argparse parser — the profile editor's form source.

Every Conjure entry point builds its parser inside `main()` and calls `parse_args()`. So rather than
refactor each to export a parser, we run the module in a child interpreter with `parse_args` /
`parse_known_args` patched to dump the parser's actions as JSON and exit before anything starts. A new
flag appears in the editor without touching ops. A child process, not an import, because some entry
points import heavy things (voice pulls in pipecat/torch) that the dashboard must not carry, and a module
that fails to import must not take the dashboard down with it.

Results are cached per module, keyed by the mtime of the module's source file.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
from pathlib import Path

from ..config import ROOT

_DUMP = r"""
import argparse, json, runpy, sys
def _dump(self, *a, **k):
    groups = {}
    for g in self._action_groups:
        for act in g._group_actions:
            groups[id(act)] = g.title
    out = []
    for act in self._actions:
        if isinstance(act, (argparse._HelpAction, argparse._SubParsersAction, argparse._VersionAction)):
            continue
        if not act.option_strings:
            continue                      # positionals belong to one invocation, not a profile
        kind = type(act).__name__
        flag = {"flags": act.option_strings, "dest": act.dest, "kind": kind,
                "help": (act.help or "") if act.help != argparse.SUPPRESS else "",
                "metavar": act.metavar if isinstance(act.metavar, str) else None,
                "choices": [str(c) for c in act.choices] if act.choices else None,
                "nargs": act.nargs if isinstance(act.nargs, (int, str)) else None,
                "type": getattr(act.type, "__name__", None) if act.type else None,
                "group": groups.get(id(act)) if groups.get(id(act)) not in ("options", "optional arguments") else None}
        d = act.default
        flag["default"] = d if isinstance(d, (str, int, float, bool, type(None))) else str(d)
        try:
            flag["help"] = flag["help"] % {**vars(act), "prog": self.prog, "default": d}
        except Exception:
            pass
        out.append(flag)
    sys.stdout.write("\n@@FLAGS@@" + json.dumps({"prog": self.prog, "description": self.description or "",
                                                "flags": out}) + "\n")
    sys.stdout.flush()
    import os; os._exit(0)
argparse.ArgumentParser.parse_args = _dump
argparse.ArgumentParser.parse_known_args = _dump
sys.argv = [sys.argv[1]]
runpy.run_module(sys.argv[0], run_name="__main__", alter_sys=True)
"""

_cache: dict[str, tuple[float, dict]] = {}


def _source_mtime(module: str) -> float:
    try:
        spec = importlib.util.find_spec(module)
    except Exception:  # noqa: BLE001
        return 0.0
    if spec is None or not spec.origin:
        return 0.0
    origin = Path(spec.origin)
    if origin.name == "__init__.py" and (origin.parent / "__main__.py").exists():
        origin = origin.parent / "__main__.py"            # `python -m pkg` runs __main__
    try:
        return origin.stat().st_mtime
    except OSError:
        return 0.0


async def flags_for(module: str, timeout: float = 60.0) -> dict:
    """`{prog, description, flags: [...]}` for `python -m <module>`, or `{error}`."""
    mtime = _source_mtime(module)
    hit = _cache.get(module)
    if hit and hit[0] == mtime:
        return hit[1]
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-c", _DUMP, module, cwd=str(ROOT),
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.TimeoutError:
        proc.kill()
        return {"error": f"reading {module}'s flags timed out"}
    text = out.decode(errors="replace")
    if "@@FLAGS@@" not in text:
        tail = (err.decode(errors="replace").strip().splitlines() or ["no parser found"])[-1]
        return {"error": f"couldn't read {module}'s flags: {tail}"}
    result = json.loads(text.rsplit("@@FLAGS@@", 1)[1].strip().splitlines()[0])
    _cache[module] = (mtime, result)
    return result
