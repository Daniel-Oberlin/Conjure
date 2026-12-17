"""An outside mind — an agent whose thinking happens in another process (docs/specs/agents.md §8.6).

Every agent runs on a mind from the roster: Claude, Grok, … — an `LLM` whose `run_turn` gets the system
prompt, history, the utterance and the tools, and answers. `External` is one more roster entry, and the
only difference is *where* `run_turn` does its thinking: instead of calling a vendor API it posts the
turn to a **mailbox** and waits for someone outside — Claude Code, through `conjure.mind_mcp` — to pick
it up, act, and answer.

Putting the seam at the LLM, not beside the Director, is the whole design. Everything the agent already
is stays where it is and comes for free: the voice pipeline speaks what the mind says, the transcript
records it (with its `actions` line), tool calls go through the Director's own gate (the agent's grants,
the repeat guard, the MCP session acting as the speaker), and the single floor still holds. The outside
mind is just slower to think.

The protocol, seen from outside (served by `agent_server`'s `/mind/*` routes, loopback only):

    listen   → the next event: {"type": "turn", turn, speaker, text, …} or {"type": "idle"}
    act      → run one tool inside the open turn; the result comes back as the tool's text
    say      → speak; `final` closes the turn (the reply), otherwise it's a line mid-turn
    look     → the agent's system prompt as the model would see it now, recent transcript, the tools

A mind that isn't listening must not leave him talking to an empty room: a turn is only posted when
something has polled `listen` recently (`ATTACHED_S`); otherwise `run_turn` answers at once, plainly.
"""

from __future__ import annotations

import asyncio
import itertools
import time
from dataclasses import dataclass, field
from typing import Awaitable, Callable, Optional

ATTACHED_S = 90.0        # a listen within this long counts as "someone is there"
TURN_TIMEOUT_S = 600.0   # how long one turn may wait for the mind's final reply
NOT_HERE = "There's no one on the outside line right now — the external mind isn't connected."
GAVE_UP = "The outside mind took too long to answer, so I've let that one go."


class NoTurn(Exception):
    """`act`/`say` named a turn that is not the open one (finished, interrupted, or never was)."""


@dataclass
class Pending:
    id: int
    text: str
    execute: Callable[[str, dict], Awaitable[str]]
    emit: Callable[..., Awaitable[None]]
    done: asyncio.Future
    aside: bool = False
    spoken: list[str] = field(default_factory=list)


class Mailbox:
    """One per agent-server process: at most one open turn (the floor guarantees it) and a queue of events
    for whoever is listening."""

    def __init__(self) -> None:
        self.events: asyncio.Queue = asyncio.Queue()
        self.pending: Optional[Pending] = None
        self.last_listen = 0.0
        self.listening = False
        self._ids = itertools.count(1)

    # ---- presence
    def attached(self) -> bool:
        return self.listening or (time.monotonic() - self.last_listen) < ATTACHED_S

    # ---- the inside: called from ExternalLLM.run_turn
    async def post(self, *, text: str, speaker: str, execute, emit, system: str, tools, aside: bool) -> str:
        loop = asyncio.get_running_loop()
        p = Pending(next(self._ids), text, execute, emit, loop.create_future(), aside=aside)
        self.pending = p
        ev = {"type": "aside" if aside else "turn", "turn": p.id, "speaker": speaker, "text": text}
        if aside:                                # a greeting or summary, not a person: answer, don't act.
            ev["system"] = system                # For a summary the system prompt IS the task.
        self.events.put_nowait(ev)
        try:
            return await asyncio.wait_for(asyncio.shield(p.done), TURN_TIMEOUT_S)
        except asyncio.TimeoutError:
            self.events.put_nowait({"type": "expired", "turn": p.id})
            return GAVE_UP
        except asyncio.CancelledError:           # barge-in: he talked over the turn
            self.events.put_nowait({"type": "interrupted", "turn": p.id})
            raise
        finally:
            if self.pending is p:
                self.pending = None

    # ---- the outside: called from the /mind routes
    async def listen(self, timeout: float) -> dict:
        self.listening = True
        self.last_listen = time.monotonic()
        try:
            return await asyncio.wait_for(self.events.get(), timeout)
        except asyncio.TimeoutError:
            return {"type": "idle"}
        finally:
            self.listening = False
            self.last_listen = time.monotonic()

    def _open(self, turn: Optional[int]) -> Pending:
        p = self.pending
        if p is None or (turn is not None and turn != p.id):
            raise NoTurn(f"turn {turn} is not open" if turn is not None else "no turn is open")
        return p

    def in_turn(self, turn: Optional[int] = None) -> bool:
        try:
            self._open(turn)
            return True
        except NoTurn:
            return False

    async def act(self, name: str, args: dict, turn: Optional[int] = None) -> str:
        return await self._open(turn).execute(name, args or {})

    async def say(self, text: str, *, final: bool = True, turn: Optional[int] = None) -> None:
        p = self._open(turn)
        text = (text or "").strip()
        if final:
            if not p.done.done():
                p.done.set_result(text)
            return
        if text and not p.aside:
            p.spoken.append(text)
            await p.emit(text, final=False)


MAILBOX = Mailbox()


class ExternalLLM:
    """The `External` roster entry: a director "LLM" whose turns are answered from outside the process."""

    name: str

    def __init__(self, name: str, api_key=None, model=None, *, mailbox: Optional[Mailbox] = None):
        self.name = name
        self.model = "external"
        self.mailbox = mailbox or MAILBOX
        self.last_usage: list[dict] = []

    async def run_turn(self, *, system, history, user_text, tools, execute_tool, emit) -> str:
        self.last_usage = []
        if not self.mailbox.attached():
            await emit(NOT_HERE, final=True)
            return NOT_HERE
        speaker, _, said = user_text.partition(": ")
        if not said:                              # unlabeled (a greeting instruction, a fold request)
            speaker, said = "", user_text
        final = await self.mailbox.post(text=said, speaker=speaker, execute=execute_tool, emit=emit,
                                        system=system, tools=tools, aside=not tools)
        if final and tools:
            await emit(final, final=True)
        return final
