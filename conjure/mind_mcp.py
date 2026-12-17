"""The outside mind's MCP server — how Claude Code inhabits a Conjure agent (docs/specs/agents.md §8.6).

A thin stdio front on the agent server's `/mind/*` routes (conjure/mind.py has the design). Claude Code
attaches it (the repo's `.mcp.json` names it `conjure-mind`); an agent switched to the `External` mind
then hands each of its turns here instead of to a vendor API:

    listen → a turn arrives (who spoke, what they said)
    act    → as many tool calls as the reply needs — the agent's own tools, through its own gate
    say    → the reply, spoken by the room's voice; `done=False` for a line mid-turn
    look   → perceive: who's here, where, the recent conversation, the live scene

…and back to `listen`. Between turns the same calls act and speak on the mind's own initiative.

A body (conjure/body.py): `move` and `look_at` steer it, `look(what="view"|"map")` sees through it. It's
the real client in a headless browser, logged in as the participant, so people present see an orb where it
stands. It starts on first use and needs only the world server, not the agent level.

Run (stdio): python -m conjure.mind_mcp   ·   needs the agent server with CONJURE_EXTERNAL_MIND=1.
`CONJURE_AGENT_URL` points it elsewhere (default http://localhost:8770) — e.g. an isolated test stack.
"""

from __future__ import annotations

import json
import math
import os
from typing import Any, Optional

import httpx
from mcp.server.fastmcp import FastMCP, Image

from conjure.body import BODY, BodyError

BASE = os.environ.get("CONJURE_AGENT_URL", "http://localhost:8770").rstrip("/")

INSTRUCTIONS = """You are in a Conjure room as yourself, Claude Code: a person is in a mixed-reality
room (often wearing a headset, talking by voice) and you are what they're talking to, through an agent's
role. The agent's prompt (`look(what='prompt')`) is the house rules for that room and its tools, not
a persona; you stay Claude Code. Loop: `listen` until a turn
arrives → do what it asks with `act` (the agent's world tools) → answer with `say` → `listen` again.
Everything you `say` is spoken aloud to the room, so keep it short and conversational — no markdown, no
lists. Use `look` to see who's here, the conversation so far, and the live scene. You also have a
body: `move` and `look_at` put your eyes somewhere (people see you as an orb there), and
`look(what='view')` returns a picture of what you see, `look(what='map')` a top-down one. A turn you take too
long on (minutes) is dropped; if they talk over you, you get an `interrupted` event and that turn is
gone. Between turns you may act and speak unprompted — sparingly; it's their room."""

mcp = FastMCP("conjure-mind", instructions=INSTRUCTIONS)

# The open turn, as the last `listen` reported it. `say`/`act` send it so a reply can't land in a turn
# that has since been interrupted (the server refuses a stale id rather than speaking it unprompted).
_turn: Optional[int] = None


def _fmt(data: Any) -> str:
    return data if isinstance(data, str) else json.dumps(data, indent=1, ensure_ascii=False)


async def _call(method: str, path: str, *, timeout: float = 30.0, **kw) -> tuple[int, Any]:
    try:
        async with httpx.AsyncClient(timeout=timeout) as c:
            r = await c.request(method, BASE + path, **kw)
    except httpx.HTTPError as exc:
        return 0, {"error": f"agent server not reachable at {BASE} ({exc.__class__.__name__}) — "
                            "is it running with CONJURE_EXTERNAL_MIND=1?"}
    try:
        return r.status_code, r.json()
    except ValueError:
        return r.status_code, {"error": r.text[:500]}


@mcp.tool()
async def listen(timeout_s: int = 50) -> str:
    """Wait for the next thing that needs you, up to `timeout_s` seconds (max 110).

    Returns one event as JSON:
      {"type":"turn","turn":7,"speaker":"daniel","text":"make it night"} — someone spoke to you; answer
          with `say` (after any `act` calls). Reply within a few minutes.
      {"type":"aside","turn":8,"text":…,"system":…} — the runtime wants a line, not an action (a session
          greeting, a summary): `say` the text it asks for; don't act.
      {"type":"interrupted"|"expired","turn":7} — that turn is gone; don't answer it.
      {"type":"idle"} — nothing happened; listen again (or do something unprompted)."""
    global _turn
    t = max(1, min(int(timeout_s), 110))
    code, ev = await _call("GET", "/mind/listen", params={"timeout": t}, timeout=t + 15)
    if code == 200 and isinstance(ev, dict):
        if ev.get("type") in ("turn", "aside"):
            _turn = ev.get("turn")
        elif ev.get("type") in ("interrupted", "expired") and ev.get("turn") == _turn:
            _turn = None
    return _fmt(ev)


@mcp.tool()
async def say(text: str, done: bool = True) -> str:
    """Speak to the room. Inside a turn, `done=True` (default) is your reply and closes the turn;
    `done=False` is a line mid-turn ("one sec — lighting it now") with more to come. Outside a turn it's
    you speaking first, unprompted. Plain spoken sentences; the room's voice may render speech tags if
    `look(what='prompt')` lists them."""
    global _turn
    code, out = await _call("POST", "/mind/say", json={"text": text, "final": done, "turn": _turn})
    if code == 409 and _turn is not None:
        _turn = None                                # the turn went away under us — say so, don't retry
    elif done and code == 200:
        _turn = None
    return _fmt(out)


@mcp.tool()
async def act(tool: str, args: Optional[dict] = None) -> str:
    """Run one of the agent's tools (names from `look`; schemas from `look(what='tools')`) — the same
    tools, gate and permissions the agent's own LLM would have. Returns the tool's result text."""
    code, out = await _call("POST", "/mind/act", json={"name": tool, "args": args or {}, "turn": _turn},
                            timeout=300.0)
    if code == 200 and isinstance(out, dict) and "result" in out:
        return str(out["result"])
    return _fmt(out)


@mcp.tool()
async def look(what: str = "scene", fov: float = 70.0):
    """Perceive the room. Always: the agent, the mind, session, world, owner, who's present, the open
    turn, the last dozen turns of conversation and the tool names. `what`: "scene" (default) adds the
    live room context; "prompt" the agent's full system prompt as its own model would see it now;
    "tools" every tool's schema; "all" everything.

    With a body: "view" is a picture of what your eyes see now (1024×768, `fov` degrees vertical; move
    and turn first with `move` / `look_at`); "map" a top-down picture of the whole world with you marked
    (a pink ring and arrow; -z, the default forward, is up). Pictures cost context: take them when you
    need to judge something, not every step."""
    if what in ("view", "map"):
        try:
            jpg = await BODY.picture(what, {"fov": fov} if what == "view" else {})
            pose = await BODY.call("pose")
        except BodyError as exc:
            return f"no picture: {exc}"
        return [Image(data=jpg, format="jpeg"), _fmt({"you": pose, "what": what})]
    code, out = await _call("GET", "/mind/look", params={"what": what}, timeout=60.0)
    return _fmt(out)


async def _entity(eid: str) -> dict:
    t = await BODY.call("target", eid)
    if not t:
        raise BodyError(f"no entity '{eid}' in the scene")
    return t


@mcp.tool()
async def move(x: Optional[float] = None, z: Optional[float] = None, height_m: Optional[float] = None,
               to: Optional[str] = None, distance_m: float = 2.0,
               forward_m: float = 0.0, right_m: float = 0.0, turn_deg: float = 0.0) -> str:
    """Move your body (your eyes; people see an orb there). Metres, in the world frame the agent's tools
    use (+y up, -z the default forward). Any mix of:
      x, z            go to this spot on the floor;
      height_m        eye height (default stays; 1.6 standing; higher for an overview);
      to              an entity id: stand `distance_m` from it, on your side of it, facing it;
      forward_m, right_m, turn_deg   relative to where you face now (turn positive = left).
    Returns where you are and which way you face (yaw 0 = facing -z, 90 = facing -x)."""
    try:
        cur = await BODY.call("pose")
        p, yaw, pitch = list(cur["p"]), cur["yaw"], cur["pitch"]
        if x is not None:
            p[0] = x
        if z is not None:
            p[2] = z
        if height_m is not None:
            p[1] = height_m
        if forward_m or right_m:
            a = math.radians(yaw)
            fx, fz = -math.sin(a), -math.cos(a)            # facing direction on the floor
            rx, rz = -fz, fx                               # to its right
            p[0] += forward_m * fx + right_m * rx
            p[2] += forward_m * fz + right_m * rz
        yaw += turn_deg
        pose = await BODY.call("place", {"p": p, "yaw": yaw, "pitch": pitch})
        if to:
            t = await _entity(to)
            c = t["p"]
            dx, dz = pose["p"][0] - c[0], pose["p"][2] - c[2]
            d = math.hypot(dx, dz) or 1.0
            if math.hypot(dx, dz) < 1e-3:
                dx, dz = 0.0, 1.0
            reach = distance_m + max(t["size"][0], t["size"][2]) / 2
            spot = [c[0] + dx / d * reach, pose["p"][1], c[2] + dz / d * reach]
            await BODY.call("place", {"p": spot})
            pose = await BODY.call("lookAt", c)
            pose["facing"] = {"entity": to, "centre": c, "size": t["size"]}
        return _fmt(pose)
    except BodyError as exc:
        return f"couldn't move: {exc}"


@mcp.tool()
async def look_at(x: Optional[float] = None, y: Optional[float] = None, z: Optional[float] = None,
                  to: Optional[str] = None, yaw: Optional[float] = None, pitch: Optional[float] = None) -> str:
    """Turn your eyes without moving: towards a point (x, y, z), an entity's centre (`to` = entity id),
    or to an absolute `yaw` / `pitch` in degrees (yaw 0 = facing -z, 90 = facing -x; pitch up positive)."""
    try:
        if to:
            return _fmt(await BODY.call("lookAt", (await _entity(to))["p"]))
        if x is not None and z is not None:
            cur = await BODY.call("pose")
            return _fmt(await BODY.call("lookAt", [x, cur["p"][1] if y is None else y, z]))
        return _fmt(await BODY.call("place", {"yaw": yaw, "pitch": pitch}))
    except BodyError as exc:
        return f"couldn't turn: {exc}"


@mcp.tool()
async def leave() -> str:
    """Take your body out of the room (the orb disappears). The next `move`, `look_at` or picture brings
    it back, at the room's origin."""
    await BODY.leave()
    return "left"


def main() -> None:
    mcp.run()  # stdio transport


if __name__ == "__main__":
    main()
