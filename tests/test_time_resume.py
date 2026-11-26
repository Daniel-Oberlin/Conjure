"""Phase 2 of the companion plan: a clock, and a hello that notices you were gone.

`ts` on transcript entries (and back-compat with entries that have none), the `{time}` wording, and the
`on_resume` welcome — once per return, never on a reconnect, never below the threshold, never for a
visitor, never to an empty room."""

import datetime as dt
import types

import pytest

from conjure import clock
from conjure.agent_server import _entry, _maybe_resume, _sync_transcript, _turn
from conjure.director import Director
from conjure.llm import Turn
from conjure.world import SessionRepository

from test_agent_server import FakeConn, FakeShell, _app

UTC = dt.timezone.utc
SCOPE = "daniel/agents/companion"


# --------------------------------------------------------------------------- the clock's words

@pytest.mark.parametrize("hours,words", [
    (0.5, ""), (1.2, "about an hour"), (3, "a few hours"), (10, "most of a day"), (26, "about a day"),
    (24 * 3, "a few days"), (24 * 7, "about a week"), (24 * 15, "a couple of weeks"),
    (24 * 30, "about a month"), (24 * 90, "about 3 months"), (24 * 365, "about a year"),
    (24 * 800, "over a year"),
])
def test_gap_words_are_coarse(hours, words):
    assert clock.gap_words(hours * 3600) == words


def test_time_of_day_names_the_part_and_the_weekday(monkeypatch):
    monkeypatch.setenv("CONJURE_TZ", "UTC")
    thu_late = dt.datetime(2026, 11, 26, 21, 30, tzinfo=UTC)          # a Thursday
    assert clock.time_of_day(thu_late) == "late evening, a Thursday"
    assert clock.time_of_day(thu_late.replace(hour=2)) == "the middle of the night, a Thursday"


def test_time_line_mentions_the_gap_only_past_an_hour(monkeypatch):
    monkeypatch.setenv("CONJURE_TZ", "UTC")
    at = dt.datetime(2026, 11, 26, 21, 30, tzinfo=UTC)
    assert clock.time_line(None, at) == "It is late evening, a Thursday."
    assert clock.time_line(at - dt.timedelta(minutes=20), at) == "It is late evening, a Thursday."
    assert clock.time_line(at - dt.timedelta(days=7), at) == \
        "It is late evening, a Thursday. About a week since you last spoke."


def test_a_bad_zone_falls_back_instead_of_failing(monkeypatch):
    monkeypatch.setenv("CONJURE_TZ", "Not/AZone")
    assert clock.time_of_day()                                         # no exception, some words


def test_stamp_round_trips():
    at = dt.datetime(2026, 11, 26, 21, 30, 5, 123, tzinfo=UTC)
    assert clock.parse(clock.stamp(at)) == at.replace(microsecond=0)
    assert clock.parse("") is None and clock.parse("garbage") is None


# --------------------------------------------------------------------------- ts on entries

def test_entry_stamps_a_turn_and_writes_it_back():
    t = Turn("user", "hi", by="daniel")
    e = _entry(t)
    assert e["ts"] and t.ts == e["ts"]                                 # the live Turn sees the same instant
    assert _entry(Turn("assistant", "x", ts="2026-01-01T00:00:00+00:00"))["ts"] == "2026-01-01T00:00:00+00:00"


def test_old_entries_without_ts_still_load():
    t = _turn({"role": "user", "by": "bob", "text": "hi"})
    assert (t.speaker, t.by, t.text, t.ts) == ("user", "bob", "hi", "")


def test_director_last_spoke_prefers_stamps_then_the_file_time():
    d = types.SimpleNamespace(transcript=[Turn("user", "a", ts="2026-11-01T10:00:00+00:00"), Turn("assistant", "b")],
                              resumed_at=None)
    assert Director.last_spoke(d) == dt.datetime(2026, 11, 1, 10, tzinfo=UTC)
    d.transcript = [Turn("user", "a")]                                 # a pre-timestamp transcript
    d.resumed_at = dt.datetime(2026, 10, 1, tzinfo=UTC)
    assert Director.last_spoke(d) == d.resumed_at


def test_sync_sets_the_file_time_for_old_transcripts(tmp_path):
    sessions = SessionRepository(tmp_path)
    sessions.append_transcript(SCOPE, "session-1", {"role": "user", "by": "daniel", "text": "hi"})
    shell = FakeShell()
    app = _app(shell, [], sessions=sessions)
    app.state.live = {"scope": SCOPE, "session": "session-1", "agent": "companion"}
    _sync_transcript(app)
    assert isinstance(shell.director.resumed_at, dt.datetime)


# --------------------------------------------------------------------------- on_resume

def _resume_app(tmp_path, *, hours_ago, spec=None, conns=None, visitor=None):
    sessions = SessionRepository(tmp_path)
    sessions.save_meta(SCOPE, "session-1", {"id": "session-1", "owner": "daniel", "agent": "companion",
                                            "public": False, "greeted": True})
    then = clock.stamp(clock.now() - dt.timedelta(hours=hours_ago))
    shell = FakeShell()
    d = shell.director
    d.last_spoke = types.MethodType(Director.last_spoke, d)
    d.resumed_at = None
    d.transcript = [Turn("user", "goodnight", by="daniel", ts=then), Turn("assistant", "sleep well", ts=then)]
    d.agent = types.SimpleNamespace(name="companion", session={
        "on_resume": spec if spec is not None else {"after_hours": 4, "generate": "He's back after {gap}."}})
    conns = [FakeConn("daniel")] if conns is None else conns
    app = _app(shell, conns, sessions=sessions)
    app.state.live = {"scope": SCOPE, "session": "session-1", "agent": "companion", "owner": "daniel",
                      "public": False, **({"visitor": visitor} if visitor else {})}
    return app, d, sessions, conns


async def test_a_long_gap_gets_one_welcome_with_the_gap_filled(tmp_path):
    app, d, sessions, (conn,) = _resume_app(tmp_path, hours_ago=24 * 7)
    await _maybe_resume(app)
    assert d.transcript[-1].text == "welcome «He's back after about a week.»"
    assert sessions.read_transcript(SCOPE, "session-1")[-1]["ts"]                # persisted, stamped
    assert any(e.get("type") == "assistant_final" for e in conn.sent)
    n = len(d.transcript)
    await _maybe_resume(app)                                                     # a reconnect: gap closed
    assert len(d.transcript) == n


async def test_below_the_threshold_nothing_is_said(tmp_path):
    app, d, sessions, _ = _resume_app(tmp_path, hours_ago=2)
    await _maybe_resume(app)
    assert d.transcript[-1].text == "sleep well"


async def test_nobody_present_means_no_welcome_yet(tmp_path):
    app, d, _, _ = _resume_app(tmp_path, hours_ago=48, conns=[])
    await _maybe_resume(app)
    assert d.transcript[-1].text == "sleep well"                                  # saved for when he arrives
    shell_only = FakeConn("daniel")
    shell_only.in_shell = True
    app.state.hub.add(shell_only)
    await _maybe_resume(app)
    assert d.transcript[-1].text == "sleep well"                                  # shell mode isn't "present"


async def test_a_guest_in_a_private_session_is_not_welcomed(tmp_path):
    app, d, _, _ = _resume_app(tmp_path, hours_ago=48, conns=[FakeConn("bob")])
    await _maybe_resume(app)
    assert d.transcript[-1].text == "sleep well"


async def test_never_during_a_visit(tmp_path):
    app, d, _, _ = _resume_app(tmp_path, hours_ago=48, visitor="builder")
    await _maybe_resume(app)
    assert d.transcript[-1].text == "sleep well"


async def test_never_under_a_turn_in_flight(tmp_path):
    app, d, _, _ = _resume_app(tmp_path, hours_ago=48)
    app.state.turn_active = True                                                  # he spoke first
    await _maybe_resume(app)
    assert d.transcript[-1].text == "sleep well"


async def test_an_agent_without_on_resume_stays_silent(tmp_path):
    app, d, _, _ = _resume_app(tmp_path, hours_ago=48, spec={})
    await _maybe_resume(app)
    assert d.transcript[-1].text == "sleep well"


async def test_a_literal_welcome(tmp_path):
    app, d, sessions, _ = _resume_app(tmp_path, hours_ago=30, spec={"after_hours": 12, "text": "There you are."})
    await _maybe_resume(app)
    assert d.transcript[-1].text == "There you are." and d.transcript[-1].ts
    assert sessions.read_transcript(SCOPE, "session-1")[-1]["text"] == "There you are."


async def test_old_transcript_uses_the_file_time(tmp_path):
    app, d, _, _ = _resume_app(tmp_path, hours_ago=0)
    for t in d.transcript:
        t.ts = ""                                                                 # written before timestamps
    d.resumed_at = clock.now() - dt.timedelta(days=3)
    await _maybe_resume(app)
    assert d.transcript[-1].text == "welcome «He's back after a few days.»"
