"""Phase 3 of the companion plan: the transcript remembers what she did, and stops forgetting the head.

`actions` lines (built mechanically from a turn's tool calls, replayed in history, never spoken) and the
rolling summary (turns that leave the history window are folded in, off the floor, opt-in by `{summary}`)."""

import types

from conjure import actions
from conjure.agent_server import _entry, _maybe_fold, _sync_transcript, _turn
from conjure.director import FOLD_BATCH, SUMMARY_INSTRUCTION, Director
from conjure.llm import Turn, _messages
from conjure.speech import for_speech
from conjure.world import SessionRepository

from test_agent_server import FakeConn, FakeShell, _app
from test_director import FakeLLM, FakeSession

SCOPE = "daniel/agents/companion"


# --------------------------------------------------------------------------- the action line

def test_summarize_keeps_changes_and_drops_reads_failures_and_ids():
    line = actions.summarize([
        ("list_worlds", {}, "[...]"),
        ("place_asset", {"query": "candle", "count": 6, "anchor_id": "nightstand_2"}, "ok"),
        ("place_asset", {"query": "candle", "count": 6, "anchor_id": "nightstand_2"}, "ok"),
        ("style_surface", {"surface": "walls", "color": "deep red", "position": [1, 2, 3]}, "ok"),
        ("move_entity", {"entity_id": "bed_1"}, "error: no such entity"),
        ("state_get", {"doc": "profile"}, "{}"),
        ("set_environment", {"dim": True}, "ok"),
    ])
    assert line == ("place_asset(query=candle, count=6) ×2 · style_surface(surface=walls, color=deep red)"
                    " · set_environment(dim=on)")


def test_summarize_is_empty_when_nothing_changed():
    assert actions.summarize([("search_library", {"q": "lamp"}, "[]")]) == ""
    assert actions.summarize([]) == ""


def test_long_values_and_lines_are_clipped():
    line = actions.summarize([("place_image", {"prompt": "x" * 200}, "ok")] * 1)
    assert len(line) < 80 and line.endswith("…)")
    many = actions.summarize([(f"tool_{i}", {"a": "y" * 30}, "ok") for i in range(40)])
    assert len(many) <= actions.MAX_LINE


def test_history_shows_the_line_after_the_reply():
    hist = [Turn("user", "make it cosy", by="daniel"),
            Turn("assistant", "There.", actions="place_asset(query=candle)")]
    assert _messages(hist)[1] == ("assistant", "There.\n⟦did: place_asset(query=candle)⟧")
    assert _messages([Turn("assistant", "Hi.")]) == [("assistant", "Hi.")]


def test_an_echoed_marker_is_never_spoken_or_stored():
    assert actions.strip_markers("Mm. ⟦did: place_asset(query=candle)⟧") == "Mm."
    assert actions.strip_markers("Come here. ⟦did: half a line") == "Come here."
    assert for_speech("There. ⟦did: x⟧") == "There."


def test_entries_carry_actions_only_when_there_were_some():
    assert "actions" not in _entry(Turn("assistant", "hi"))
    e = _entry(Turn("assistant", "there", actions="set_environment(dim=on)"))
    assert e["actions"] == "set_environment(dim=on)"
    assert _turn(e).actions == "set_environment(dim=on)"
    assert _turn({"role": "assistant", "text": "old"}).actions == ""          # pre-phase-3 entries


async def test_a_turn_records_what_it_did():
    llm = FakeLLM("Claude", tool=("place_asset", {"query": "candle"}))
    d = Director(settings=None, session=FakeSession(), roster={"Claude": llm}, active="Claude", tools=[])
    await d.handle("light some candles")
    assert d.transcript[-1].actions == "place_asset(query=candle)"
    await d.handle("and again?")
    assert _messages(llm.seen[-1]["history"])[1][1].endswith("⟦did: place_asset(query=candle)⟧")


async def test_a_reply_echoing_the_marker_is_cleaned_before_it_is_stored():
    class Echo(FakeLLM):
        async def run_turn(self, **kw):
            await kw["emit"]("Done. ⟦did: place_asset(query=candle)⟧", final=True)
            return "Done. ⟦did: place_asset(query=candle)⟧"
    heard = []

    async def on_text(t, *, final, speaker):
        heard.append(t)
    d = Director(settings=None, session=FakeSession(), roster={"Claude": Echo("Claude")}, active="Claude", tools=[])
    out = await d.handle("hi", on_text=on_text)
    assert out == "Done." and d.transcript[-1].text == "Done." and heard == ["Done."]


# --------------------------------------------------------------------------- the rolling summary

class Summarizer(FakeLLM):
    def __init__(self, fail=False):
        super().__init__("Grok")
        self.fail = fail

    async def run_turn(self, *, system, history, user_text, tools, execute_tool, emit):
        self.seen.append({"system": system, "user_text": user_text, "tools": tools})
        if self.fail:
            raise RuntimeError("provider down")
        return f"summary#{len(self.seen)}"


def _dir(cap=4, prompt="Earlier: {summary}", llm=None, n=0):
    llm = llm or Summarizer()
    d = Director(settings=types.SimpleNamespace(history_cap=cap), session=FakeSession(),
                 roster={"Grok": llm}, active="Grok", tools=[], prompt=prompt)
    d.transcript = [Turn("user" if i % 2 == 0 else "assistant", f"t{i}", by="daniel" if i % 2 == 0 else "",
                         actions="" if i % 2 == 0 else f"a{i}") for i in range(n)]
    return d, llm


def test_fold_waits_for_a_batch_beyond_the_window():
    d, _ = _dir(cap=4, n=4 + FOLD_BATCH - 1)
    assert d.pending_fold() is None                                   # one short of a batch
    d.transcript.append(Turn("user", "more"))
    assert d.pending_fold() == (0, FOLD_BATCH)                        # everything before the window
    d.summary_upto = FOLD_BATCH
    assert d.pending_fold() is None


def test_no_cap_means_no_summary():
    d, _ = _dir(cap=0, n=100)
    assert d.pending_fold() is None


def test_summary_is_opt_in_by_placeholder():
    assert _dir()[0].wants_summary()
    assert not _dir(prompt="no placeholder here")[0].wants_summary()


async def test_fold_sends_prior_summary_and_new_turns_with_actions_no_tools():
    d, llm = _dir(n=4 + FOLD_BATCH)
    d.summary = "They met."
    text = await d.fold(0, FOLD_BATCH)
    sent = llm.seen[-1]
    assert text == "summary#1" and sent["tools"] == [] and sent["system"] == SUMMARY_INSTRUCTION
    assert "They met." in sent["user_text"] and "daniel: t0" in sent["user_text"]
    assert "(did: a1)" in sent["user_text"]
    assert d.transcript and d.summary == "They met."                  # fold itself stores nothing


async def test_agent_can_override_the_instruction():
    d, llm = _dir(n=4 + FOLD_BATCH)
    d.agent = types.SimpleNamespace(name="companion", session={"summary": {"instruction": "Her words."}})
    await d.fold(0, FOLD_BATCH)
    assert llm.seen[-1]["system"] == "Her words."


def test_summary_injection_fills_the_prompt():
    d, _ = _dir()
    d.summary = "They built a red room."
    assert dict(d._injections())["summary"]() == "They built a red room."


def _fold_app(tmp_path, d):
    sessions = SessionRepository(tmp_path)
    shell = FakeShell()
    shell.director = d
    app = _app(shell, [FakeConn("daniel")], sessions=sessions)
    app.state.live = {"scope": SCOPE, "session": "session-1", "agent": "companion", "owner": "daniel"}
    return app, sessions


async def test_maybe_fold_stores_and_persists_then_reloads(tmp_path):
    d, _ = _dir(n=4 + FOLD_BATCH)
    app, sessions = _fold_app(tmp_path, d)
    await _maybe_fold(app)
    assert (d.summary, d.summary_upto) == ("summary#1", FOLD_BATCH)
    assert sessions.read_summary(SCOPE, "session-1")["upto"] == FOLD_BATCH
    for t in d.transcript:                                             # a restart: reload from disk
        sessions.append_transcript(SCOPE, "session-1", _entry(t))
    fresh, _ = _dir()
    app.state.shell.director = fresh
    _sync_transcript(app)
    assert (fresh.summary, fresh.summary_upto) == ("summary#1", FOLD_BATCH)


async def test_a_failed_fold_keeps_the_old_summary(tmp_path):
    d, _ = _dir(n=4 + FOLD_BATCH, llm=Summarizer(fail=True))
    d.summary = "kept"
    app, sessions = _fold_app(tmp_path, d)
    await _maybe_fold(app)
    assert (d.summary, d.summary_upto) == ("kept", 0)
    assert sessions.read_summary(SCOPE, "session-1") == {}
    assert app.state.folding is False


async def test_a_fold_is_dropped_if_the_transcript_was_cleared_meanwhile(tmp_path):
    d, llm = _dir(n=4 + FOLD_BATCH)
    app, sessions = _fold_app(tmp_path, d)
    orig = llm.run_turn

    async def clear_mid_call(**kw):
        d.transcript, d.summary, d.summary_upto = [], "", 0           # `clear` ran while folding
        return await orig(**kw)
    llm.run_turn = clear_mid_call
    await _maybe_fold(app)
    assert d.summary == "" and sessions.read_summary(SCOPE, "session-1") == {}


async def test_no_fold_for_an_agent_without_the_placeholder(tmp_path):
    d, llm = _dir(n=4 + FOLD_BATCH, prompt="plain")
    app, _ = _fold_app(tmp_path, d)
    await _maybe_fold(app)
    assert llm.seen == []


def test_clear_removes_the_summary_file(tmp_path):
    sessions = SessionRepository(tmp_path)
    sessions.write_summary(SCOPE, "session-1", {"text": "x", "upto": 10})
    sessions.clear_transcript(SCOPE, "session-1")
    assert sessions.read_summary(SCOPE, "session-1") == {}


def test_a_summary_that_outran_its_transcript_is_ignored_on_load(tmp_path):
    sessions = SessionRepository(tmp_path)
    sessions.write_summary(SCOPE, "session-1", {"text": "stale", "upto": 50})
    sessions.append_transcript(SCOPE, "session-1", {"role": "user", "text": "hi"})
    d, _ = _dir()
    app, _ = _fold_app(tmp_path, d)
    app.state.sessions = sessions
    _sync_transcript(app)
    assert (d.summary, d.summary_upto) == ("", 0)


def test_a_call_written_in_the_markers_brackets_is_found_and_stripped():
    tools = ["play_clip", "list_clips", "show_annotations", "show_edges"]
    text = "I'll animate her.\n\n⟦functions.play_clip id=ent_asset_1b688e, clip=bride_1_action⟧"
    assert actions.pseudo_calls(text, tools) == ["play_clip"]
    assert actions.strip_markers(text) == "I'll animate her."
    assert actions.pseudo_calls("ok ⟦play_clip(id=x)⟧", tools) == ["play_clip"]
    assert actions.pseudo_calls("Done. ⟦did: play_clip(clip=x)⟧", tools) == [], "the history marker is not a call"
    assert actions.pseudo_calls("a ⟦some_other x⟧", tools) == [], "only a tool the agent has"
    assert actions.strip_markers("Sure ⟦functions.list_clips id=e, all=tr") == "Sure", "unclosed, to the end"


def test_openais_parallel_wrapper_written_as_text_yields_every_call_in_it():
    # Verbatim from the builder on gpt-4.1 (2026-12-21).
    text = (" \n⟦multi_tool_use.parallel\ntool_uses=[\n"
            '  {recipient_name:"functions.show_annotations",parameters:{on:false}},\n'
            '  {recipient_name:"functions.show_edges",parameters:{on:false}}\n]⟧')
    assert actions.pseudo_calls(text, ["show_annotations", "show_edges"]) == ["show_annotations", "show_edges"]
    assert actions.strip_markers(text) == ""
