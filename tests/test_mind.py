"""An outside mind (docs/specs/agents.md §8.6): the `External` LLM hands turns to a mailbox, and whoever is
listening — Claude Code through `conjure.mind_mcp` — acts and answers through the agent's own Director.

Exercised with a real Director over a fake MCP session, and a "mind" coroutine standing in for Claude
Code on the other end of the mailbox."""

import asyncio
import types
from pathlib import Path

import pytest

from conjure import mind
from conjure.agent_server import _loopback, _mind_act, _mind_look, _mind_say
from conjure.agents import load_agent
from conjure.director import Director
from conjure.llm import ToolSpec, build_roster
from conjure.mind import GAVE_UP, NOT_HERE, ExternalLLM, Mailbox, NoTurn
from conjure.world import SessionRepository

from test_agent_server import FakeConn, FakeShell, _app
from test_director import FakeSession

TOOLS = [ToolSpec("place_asset", "put a thing in the room", {"type": "object", "properties": {}})]
SCOPE = "daniel/agents/claude"


def _director(box, *, active="External"):
    return Director(settings=None, session=FakeSession(), roster={"External": ExternalLLM("External", mailbox=box)},
                    active=active, tools=TOOLS)


async def _attached(box):
    """Make the mailbox look like someone is on the line (a listen just happened)."""
    await box.listen(0)


# --------------------------------------------------------------------------- the turn, from both ends

async def test_nobody_listening_means_a_plain_answer_not_a_hang():
    box = Mailbox()
    d = _director(box)
    assert await d.handle("hello?", speaker="daniel") == NOT_HERE
    assert box.events.empty()


async def test_a_turn_goes_out_and_the_reply_comes_back_through_the_director():
    box = Mailbox()
    d = _director(box)
    await _attached(box)
    heard = []

    async def on_text(t, *, final, speaker):
        heard.append((t, final))

    async def the_mind():
        ev = await box.listen(5)
        assert (ev["type"], ev["speaker"], ev["text"]) == ("turn", "daniel", "light some candles")
        await box.say("one sec", final=False, turn=ev["turn"])
        assert await box.act("place_asset", {"query": "candle", "count": 6}, turn=ev["turn"]) == "ok"
        await box.say("There.", turn=ev["turn"])

    out, _ = await asyncio.gather(d.handle("light some candles", speaker="daniel", on_text=on_text), the_mind())
    assert out == "There."
    assert heard == [("one sec", False), ("There.", True)]
    assert d._session.calls[-1] == ("place_asset", {"query": "candle", "count": 6})
    assert d.transcript[-1].actions == "place_asset(query=candle, count=6)"     # the transcript stays honest
    assert box.pending is None


async def test_talking_over_the_mind_closes_its_turn():
    box = Mailbox()
    d = _director(box)
    await _attached(box)
    task = asyncio.create_task(d.handle("tell me a story", speaker="daniel"))
    ev = await box.listen(5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert await box.listen(1) == {"type": "interrupted", "turn": ev["turn"]}
    with pytest.raises(NoTurn):
        await box.say("Once upon a time…", turn=ev["turn"])                 # never spoken into the void


async def test_a_turn_the_mind_never_answers_expires(monkeypatch):
    monkeypatch.setattr(mind, "TURN_TIMEOUT_S", 0.05)
    box = Mailbox()
    d = _director(box)
    await _attached(box)
    assert await d.handle("hello", speaker="daniel") == GAVE_UP
    assert (await box.listen(1))["type"] == "turn"
    assert await box.listen(1) == {"type": "expired", "turn": 1}


async def test_a_greeting_is_an_aside_not_a_turn():
    box = Mailbox()
    d = _director(box)
    await _attached(box)

    async def the_mind():
        ev = await box.listen(5)
        assert ev["type"] == "aside" and ev["text"] == "Say hello." and "system" in ev
        await box.say("Hello.", turn=ev["turn"])

    out, _ = await asyncio.gather(d.greet("Say hello."), the_mind())
    assert out == "Hello." and d.transcript[-1].text == "Hello."


# --------------------------------------------------------------------------- the agent server's end

def _server(tmp_path, *, active="External"):
    box = Mailbox()
    shell = FakeShell()
    shell.director = _director(box, active=active)
    conn = FakeConn("daniel")
    app = _app(shell, [conn], sessions=SessionRepository(tmp_path))
    app.state.mailbox = box
    app.state.live = {"scope": SCOPE, "session": "session-1", "agent": "claude", "owner": "daniel"}
    return app, box, shell.director, conn


async def test_unprompted_acts_and_lines_become_one_turn_of_their_own(tmp_path):
    app, box, d, conn = _server(tmp_path)
    assert await _mind_act(app, {"name": "place_asset", "args": {"query": "lamp"}}) == (200, {"result": "ok"})
    code, out = await _mind_say(app, {"text": "I put a lamp by the door."})
    assert (code, out["turn"]) == (200, "unprompted")
    t = d.transcript[-1]
    assert (t.speaker, t.text, t.actions) == ("assistant", "I put a lamp by the door.", "place_asset(query=lamp)")
    assert app.state.sessions.read_transcript(SCOPE, "session-1")[-1]["text"] == "I put a lamp by the door."
    assert any(e.get("type") == "tool_call" for e in conn.sent)
    assert conn.sent[-1]["type"] == "assistant_final"


async def test_unprompted_needs_the_mind_to_be_the_agents_mind(tmp_path):
    app, _, _, _ = _server(tmp_path, active="Grok")
    code, out = await _mind_say(app, {"text": "hi"})
    assert code == 409 and "External" in out["error"]


async def test_unprompted_waits_for_a_free_floor(tmp_path):
    app, _, _, _ = _server(tmp_path)
    app.state.turn_active = True
    assert (await _mind_act(app, {"name": "place_asset"}))[0] == 409


async def test_a_reply_to_a_finished_turn_is_refused_not_spoken(tmp_path):
    app, _, d, conn = _server(tmp_path)
    code, out = await _mind_say(app, {"text": "late", "turn": 41})
    assert code == 409 and "over" in out["error"]
    assert d.transcript == [] and conn.sent == []


async def test_look_reports_who_where_and_what(tmp_path):
    app, _, d, _ = _server(tmp_path)
    out = await _mind_look(app, "all")
    assert (out["agent"], out["mind"], out["owner"]) == (None, "External", "daniel")
    assert out["present"] == ["daniel"] and out["open_turn"] is None
    assert out["tools"][0]["name"] == "place_asset" and "input_schema" in out["tools"][0]
    assert "prompt" in out


def test_mind_routes_answer_loopback_only():
    req = lambda host: types.SimpleNamespace(client=types.SimpleNamespace(host=host))   # noqa: E731
    assert _loopback(req("127.0.0.1")) and _loopback(req("::1"))
    assert not _loopback(req("192.168.1.20"))


# --------------------------------------------------------------------------- wiring

def test_external_is_in_the_roster_only_when_switched_on_and_never_the_default():
    base = dict(anthropic_api_key="k", google_api_key=None, openai_api_key=None, xai_api_key=None,
                local_model="", llm="claude", llm_model="m", gemini_model="g", openai_director_model="o",
                xai_director_model="x", prompt_cache=True, tool_search=False)
    roster, active = build_roster(types.SimpleNamespace(**base, external_mind=False))
    assert "External" not in roster
    roster, active = build_roster(types.SimpleNamespace(**base, external_mind=True))
    assert "External" in roster and active == "Claude"


def test_the_claude_agent_runs_only_on_an_outside_mind():
    a = load_agent("claude", agents_dir=Path(__file__).resolve().parents[1] / "agents")
    assert a.llms == ["External"] and "place_asset" in a.servers[0].tools
    assert a.prompt.startswith("You are **Claude Code**")      # itself, not the builder's director
    assert "director of a voice-controlled" not in a.prompt
