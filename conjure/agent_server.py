"""The agent server — the long-lived host of the shared agent (docs/specs/agents.md §8).

The `Shell` (command logic) → `Director` → shared transcript live here; voice/CLI are **dumb clients**
over a single per-connection **WebSocket**:

    ws://…/ws?user=<name>
      client → server:  {type:"turn", text}          # one line of input (utterance OR command)
                        {type:"register", speech:{engine, tags, prompt}}   # what this client can RENDER —
                                                      # a voice client's TTS engine and its speech tags
                        {type:"interrupt"}             # barge-in: cancel MY in-flight turn (C3b)
      server → client:  {type:"context", …}           # this connection's state (agent, llm, user, in_shell,
                                                        # world, space) — DATA; the client formats its prompt
                        {type:"user_turn"|"assistant_delta"|"assistant_final"|"tool_call"|"notice"|
                              "busy"|"turn_done", …}    # the shared conversation (broadcast) + control

All command logic — the wake word, the "open shell"/"exit" phrases, mode, dispatch — is **server-side**
(the shell). Clients never parse; they send raw text and render. Shell **mode is per-connection**
(`Conn.in_shell`), so one client entering command mode never drags the others in. One shared
Director/transcript/floor underneath; only `{user, in_shell}` is per-connection.

Single **turn floor** (D4): one utterance runs at a time; a second while one's in flight gets `busy`.
The follow loop rides the world server's `/ws` and re-binds the Director on an agent change (C2).
Barge-in reserves a `{type:"interrupt"}` client message; it is shelved (docs/backlogs/agents.md).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from contextlib import asynccontextmanager
from typing import Optional

from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse

from . import clock
from .config import DEFAULT_USER, USERS_DIR, VOID, Settings
from .director import Busy
from .llm import Turn
from .mind import MAILBOX
from .shell import Shell, default_cwd, spoken_command
from .speech import for_speech, strip_tags
from .world import MIGRATED_SID, ScopedStateStore, SessionRepository


# --------------------------------------------------------------------------- connections + fan-out

class Conn:
    """One connected client. Holds its per-connection state — `user` (who it acts as) and `in_shell`
    (its own command-mode toggle) — and its socket. The Director/transcript are shared, not here."""

    def __init__(self, ws: WebSocket, user: str, kind: str = "cli", in_shell: bool = False) -> None:
        self.ws = ws
        self.user = user
        self.kind = kind                 # "cli" | "voice" — which command set applies and how output reads
        self.in_shell = in_shell         # a client can ASK to start here (`?shell=1`, i.e. `cli --open-shell`)
        self.cwd = ""                    # shell working directory; "" until the first command resolves it
        self.cwd_display = ""            # the same place in NAMES, for the prompt. Two fields, not one:
                                         # the cwd holds ids so a rename can't strand it, and rendering it
                                         # needs a world-server round trip that a prompt redraw hasn't got.
        self.bumped = False              # auto-forced into shell by a private session (§8.3) — distinct from
                                         # a user who chose shell, so we only auto-restore what we bumped
        self.speech: Optional[dict] = None   # this client's `register`ed speech block — {engine, tags, prompt}
                                         # — i.e. which TTS engine it speaks through and the tags it renders.
                                         # None for a text client, or a voice client that never registered.

    async def send(self, event: dict) -> None:
        """Tolerant of a closed socket, for the same reason `Hub.broadcast` is: a client that has gone
        away is not an error condition. It matters more now that a command runs as a detached task —
        disconnect mid-command and its remaining sends (including the `turn_done` in a `finally`) land
        on a dead socket, where an exception would surface only as an unretrieved-task warning."""
        try:
            await self.ws.send_json(event)
        except Exception:  # noqa: BLE001 — gone, closing, or already closed
            pass


class Hub:
    """The set of live connections. `broadcast` fans a conversation event out to all (one shared
    conversation); per-connection sends (context, notice, turn_done) go through `Conn.send`."""

    def __init__(self) -> None:
        self._conns: set[Conn] = set()

    def add(self, conn: Conn) -> None:
        self._conns.add(conn)

    def remove(self, conn: Conn) -> None:
        self._conns.discard(conn)

    @property
    def conns(self) -> list[Conn]:
        return list(self._conns)

    @property
    def n(self) -> int:
        return len(self._conns)

    async def broadcast(self, event: dict) -> None:
        for c in list(self._conns):
            try:
                await c.send(event)
            except Exception:  # noqa: BLE001 — a dead socket must not break the fan-out
                pass


def _context_event(shell: Shell, live: Optional[dict], user: str, in_shell: bool,
                   cwd: str = "", cwd_display: str = "") -> dict:
    """A connection's view of "what's live" — **data**, not a formatted prompt (the client formats). The
    shared bits (agent, llm, world/space/owner) plus this connection's own `user` + `in_shell`."""
    d = shell.director                                   # transiently None while a re-bind is in flight
    ev = {"type": "context",
          "agent": d.agent.name if (d and d.agent) else "agent",
          "llm": d.active if d else "",
          "user": user,
          "in_shell": in_shell,
          # The shell's working directory, so the client can show it in the prompt. Data, not a formatted
          # string — the client decides how to render it (voice renders none).
          # The DISPLAY form goes on the wire — the client only renders it, never sends it back, so the
          # canonical id path stays server-side and no protocol field is needed for the split.
          "cwd": cwd_display or cwd or default_cwd(user, d.agent.name if (d and d.agent) else "")}
    if d is not None:
        try:                                     # turns/cap + last turn's context size, for a status bar
            ev["stats"] = d.context_stats()
        except Exception:                        # noqa: BLE001 — decoration; never let it cost a client its
            pass                                 # prompt/agent/world, which is the rest of this event
    if live:
        # `public` rides along so a client can tell whether the live session is private WITHOUT
        # inferring it from what it didn't receive. Privacy is otherwise enforced by omission
        # (`_conv_broadcast` skips non-permitted clients), which the OWNER never sees — and the owner
        # is exactly who needs to know, e.g. to pause `--stt-corpus` recording.
        for k in ("scope", "world", "space", "owner", "public"):
            if k in live:
                ev[k] = live[k]
    return ev


def _turn_to_event(turn) -> dict:
    """Replay a transcript Turn as an event for a (re)connecting client (backlog). Tagged `backlog: True`
    so the client shows *every* speaker — including the connecting user's OWN past turns, which live
    rendering suppresses (you already typed them) but history review should show."""
    if turn.speaker == "user":
        return {"type": "user_turn", "speaker": turn.by or "", "text": turn.text, "backlog": True}
    return {"type": "assistant_final", "text": turn.text, "backlog": True}


def _backlog_events(shell: Shell, live: Optional[dict], user: str, in_shell: bool,
                    cwd: str = "", cwd_display: str = "") -> list[dict]:
    """What a newly-connected client receives before the live feed: its `context`, then the transcript
    replayed (so a late joiner has the history). Pure — unit-testable without a socket."""
    transcript = shell.director.transcript if shell.director else []   # None mid-rebind → no backlog
    return [_context_event(shell, live, user, in_shell, cwd, cwd_display)] + \
           [_turn_to_event(t) for t in list(transcript)]


async def _send_context(app: FastAPI, conn: Conn) -> None:
    await conn.send(_context_event(app.state.shell, app.state.live, conn.user, conn.in_shell, conn.cwd,
                                    conn.cwd_display))


def _permitted(app: FastAPI, conn: Conn) -> bool:
    """Whether `conn` may take part in the live session (§8.3): a public session admits everyone; a private
    one only its owner. Unknown state (pre-first-snapshot) admits — the world server is the gate of record."""
    live = app.state.live
    return (not live) or live.get("public", True) or (conn.user == live.get("owner"))


# Event types carrying LLM-authored prose. Only these are rewritten for voice: `user_turn` is the
# speaker's own words echoed back, and `notice` is server-authored and already speakable.
_SPOKEN_TEXT = ("assistant_delta", "assistant_final")


async def _conv_broadcast(app: FastAPI, event: dict, *, origin: Optional[Conn] = None) -> None:
    """Fan a CONVERSATION event out to PERMITTED clients only — a private session's dialog is never sent to
    a non-owner guest (§8.3). (Control events like context/turn_done go per-connection, not through here.)

    `origin` is the connection that CAUSED the event, if any: it receives the event stamped `mine: True`,
    everyone else gets it plain. That lets the submitter suppress the server's copy of a line it already
    echoed locally, WITHOUT the stream going asymmetric — every client still sees every event, so the live
    stream and a replayed backlog stay the same shape.

    The marker has to be per-connection, not per-user. One person is routinely on two clients at once
    (a CLI and the voice client), and a client that filtered on the speaker's NAME threw away the other
    client's turns as if it had typed them itself — speak into the voice client and the CLI showed the
    agent's reply with nothing it was replying to.

    **Voice gets a different rendering of the same event.** Assistant text bound for a voice client goes
    through `speech.for_speech` (asterisks dropped, emoji named) — that is why the rewrite lives here, at
    fan-out, and not in the director: the CLI must keep the written form, and the transcript stores the
    text unchanged, so the spoken and written conversations stay one conversation."""
    for c in app.state.hub.conns:
        if _permitted(app, c):
            ev = event
            if event.get("type") in _SPOKEN_TEXT:
                ev = {**event, "text": _render_for(app, c, event.get("text") or "")}
            try:
                await c.send({**ev, "mine": True} if c is origin else ev)
            except Exception:  # noqa: BLE001 — a dead socket must not break the fan-out
                pass


def _render_for(app: FastAPI, conn: Conn, text: str) -> str:
    """LLM prose as THIS connection should receive it.

    Two rewrites, both per connection. A voice client gets speakable text (`for_speech`). Then the speech
    tags: a voice client that registered an engine keeps the tags that engine renders and loses any other;
    every other client — the CLI, a voice client on a tagless engine — loses them all. The vocabulary
    stripped is `tags_seen`, every tag any client has registered since this server started, not just the
    ones registered NOW: a Grok client that disconnects leaves tagged replies in the transcript, and the
    model keeps the habit for a turn or two, so the CLI must go on reading clean sentences after the
    reason for the tags has gone. Only ever named tags — see `speech.strip_tags`."""
    tags = app.state.tags_seen
    if conn.kind == "voice":
        text = for_speech(text)
        return strip_tags(text, tags, keep=(conn.speech or {}).get("tags") or ())
    return strip_tags(text, tags)


# --------------------------------------------------------------------------- client-registered prompting

def _register(app: FastAPI, conn: Conn, msg: dict) -> None:
    """A client's `register` message: what it can RENDER, so the model can be told what to write. Today
    one block, `speech` — `{engine, tags, prompt}` from the voice client's TTS profile (conjure/tts.py).
    Re-registering replaces; an empty or absent block clears. The tag names join `tags_seen` for good
    (see `_render_for`), and the live prompts are recomposed into the Director."""
    speech = msg.get("speech")
    conn.speech = speech if isinstance(speech, dict) and speech.get("engine") else None
    if conn.speech:
        app.state.tags_seen.update(t for t in (conn.speech.get("tags") or []) if isinstance(t, str))
        print(f"[speech] {conn.user}'s voice client speaks through {conn.speech['engine']} "
              f"({len(conn.speech.get('tags') or [])} tags"
              f"{', with prompt guidance' if (conn.speech.get('prompt') or '').strip() else ''})")
    _sync_client_prompts(app)


def _client_prompts(app: FastAPI) -> dict[str, str]:
    """The composed client prompting, slot → text, from every LIVE connection. The `speech` slot is the
    distinct engines' guidance joined — two Grok clients contribute one copy, a Kokoro client (no tags,
    empty prompt) contributes nothing, so the section drops out of the system prompt when nobody who is
    listening can render a tag."""
    by_engine: dict[str, str] = {}
    for c in app.state.hub.conns:
        sp = c.speech
        if sp and (sp.get("prompt") or "").strip():
            by_engine.setdefault(str(sp["engine"]), sp["prompt"].strip())
    return {"speech": "\n\n".join(by_engine[k] for k in sorted(by_engine))}


def _sync_client_prompts(app: FastAPI) -> None:
    """Write the composed client prompting into the live Director. Called whenever the set changes (a
    `register`, a disconnect) AND after every re-bind — a fresh Director starts with an empty dict, and
    the clients that registered are still connected."""
    d = app.state.shell.director if app.state.shell else None
    if d is not None and hasattr(d, "client_prompts"):
        d.client_prompts = _client_prompts(app)


async def _apply_bumps(app: FastAPI) -> None:
    """Force non-permitted clients into shell mode when the live session is private, and restore the ones WE
    bumped once it's public / they're permitted again (§8.3). `Conn.bumped` distinguishes our bump from a
    user-chosen shell, so we never yank someone out of a shell they opened themselves."""
    for c in app.state.hub.conns:
        if not _permitted(app, c):
            if not c.bumped and not c.in_shell:               # already in a shell of their own → nothing to bump
                c.bumped = c.in_shell = True
                try:
                    await c.send({"type": "notice", "text": "This session is private — you're in shell mode "
                                  "until its owner makes it public (or you switch sessions)."})
                except Exception:  # noqa: BLE001
                    pass
        elif c.bumped:                                       # regained access → undo OUR bump only
            c.bumped = c.in_shell = False
            try:
                await c.send({"type": "notice", "text": "The session is public again — back in."})
            except Exception:  # noqa: BLE001
                pass


async def _broadcast_context(app: FastAPI) -> None:
    """Refresh every client's prompt/state — each with its OWN user + in_shell, the shared agent/llm/world.
    Used after a shared change (an LLM/agent switch, a follower re-bind)."""
    for c in app.state.hub.conns:
        await _send_context(app, c)


# --------------------------------------------------------------------------- transcript persistence (step 2)

def _current_session(app: FastAPI) -> Optional[tuple[str, str]]:
    """The `(scope, session-id)` of the live session, from the world server's state (Step 2). `session`
    is authoritative when present; else fall back to the scope's on-disk active session (one per scope in
    step 1). None until the first world snapshot names a scope."""
    live = app.state.live
    if not live or not live.get("scope"):
        return None
    scope = live["scope"]
    sid = live.get("session") or app.state.sessions.get_active(scope) or MIGRATED_SID
    return (scope, sid)


def _visitor(app: FastAPI) -> Optional[str]:
    """The agent visiting the live world, or None (docs/specs/agents.md §8.4). Its conversation and state
    live beside the host session's, so every transcript read and write below passes it through."""
    live = app.state.live
    return (live or {}).get("visitor") or None


def _actor_for(app: FastAPI, speaker: str) -> Optional[str]:
    """The ACTOR scope a turn by `speaker` writes as (docs/specs/agents.md §8.5): the live world's
    owner's scope for the agent in the conversation, when the speaker is that owner or the session serves
    everyone; else the speaker's own scope, which the world server's gate refuses for someone else's
    world. With no live state yet, None (= act as the speaker)."""
    from .config import scope_for

    live = app.state.live
    shell = app.state.shell
    if not live or not live.get("owner") or shell is None or shell.director is None:
        return None
    agent = shell.director.agent.name if shell.director.agent else live.get("agent") or "builder"
    owner = live["owner"]
    if speaker == owner or live.get("serves", "everyone") == "everyone":
        return scope_for(owner, agent)
    return scope_for(speaker, agent)


def _entry(turn: "Turn") -> dict:
    """A transcript `Turn` → its persisted JSON entry (and back via `_turn`). `role` is user/assistant;
    `by` is the human speaker (user turns only); `ts` when it was said (stamped now if the turn has none,
    and written back so the live Director sees the same instant)."""
    if not getattr(turn, "ts", ""):
        turn.ts = clock.stamp()
    entry = {"role": turn.speaker, "by": turn.by, "text": turn.text, "ts": turn.ts}
    if getattr(turn, "actions", ""):
        entry["actions"] = turn.actions                  # what the turn did (§7.3) — only when it did something
    return entry


def _turn(entry: dict) -> "Turn":
    """Back-compatible: entries written before timestamps have no `ts` and load with ts=""."""
    return Turn(entry.get("role", "user"), entry.get("text", ""), by=entry.get("by", ""),
                ts=entry.get("ts", "") or "", actions=entry.get("actions", "") or "")


def _sync_transcript(app: FastAPI) -> None:
    """Load the live session's saved transcript into the Director once per session change — so a restart or
    an agent switch resumes the conversation (a re-bind gives a fresh, empty Director; this refills it from
    disk). Also restore the session's last-used LLM (docs/specs/agents.md §5.2): a remembered choice beats
    the agent's default priority. Idempotent: tracked by `app.state.loaded_session`."""
    cur = _current_session(app)
    d = app.state.shell.director if app.state.shell else None
    visitor = _visitor(app)
    key = (cur, visitor) if cur is not None else None
    if d is None or cur is None or key == app.state.loaded_session:
        return
    scope, sid = cur
    d.transcript = [_turn(e) for e in app.state.sessions.read_transcript(scope, sid, visitor)]
    d.resumed_at = _transcript_mtime(app, scope, sid, visitor)   # the gap for pre-timestamp transcripts
    saved = app.state.sessions.read_summary(scope, sid, visitor)   # the rolling summary (§5.4)
    upto = saved.get("upto") if isinstance(saved.get("upto"), int) else 0
    if 0 < upto <= len(d.transcript):
        d.summary, d.summary_upto = str(saved.get("text") or ""), upto
    else:                                                    # none, or it outran the transcript: start over
        d.summary, d.summary_upto = "", 0
    bind = getattr(d, "bind_state", None)                    # point state_* tools + {…} injections at this
    if bind:                                                 # session's state store (step 5, decision A)
        bind(_state_view(app, scope, sid, visitor, d.agent))
    if not visitor:                                          # the remembered LLM is the HOST's choice
        try:                                                 # restore the session's remembered LLM, if valid
            llm = (app.state.sessions.load_meta(scope, sid).get("llm") or "")
            if llm and llm in d.roster:
                d.active = llm
        except (OSError, ValueError):
            pass
    app.state.loaded_session = key


def _transcript_mtime(app: FastAPI, scope: str, sid: str, visitor: Optional[str]):
    """When the transcript file was last appended to, as an aware instant — the fallback for `last_spoke`
    on transcripts written before entries carried `ts`. None when there is no file."""
    import datetime

    try:
        p = app.state.sessions.transcript_path(scope, sid, visitor)
        return datetime.datetime.fromtimestamp(p.stat().st_mtime, clock.UTC) if p.exists() else None
    except (OSError, ValueError):
        return None


def _state_view(app: FastAPI, scope: str, sid: str, visitor: Optional[str], agent) -> "ScopedStateStore":
    """The live conversation's state as ONE store (docs/specs/agents.md §7.4): the session's docs plus the
    agent-wide ones (`scope: agent`), routed by name. A visitor's agent-wide docs are its OWN agent's
    (``<owner>/agents/<visitor>/state/``), never the host's. Agent-wide docs that don't exist yet are
    created here — migrated from a per-session doc if declared, else seeded — so the first conversation
    after the declaration appears already has what the agent knew."""
    from .config import scope_for

    agent_scope = scope_for(scope.split("/", 1)[0], visitor) if visitor else scope
    view = ScopedStateStore(app.state.sessions.state(scope, sid, visitor),
                            app.state.sessions.agent_state(agent_scope),
                            _agent_docs(agent))
    if view.agent_docs:
        _ensure_agent_docs(app, agent_scope, view, agent)
    return view


def _agent_docs(agent) -> set:
    """The agent's `scope: agent` state docs (tolerates a definition without any state block)."""
    return {doc for doc, spec in (getattr(agent, "state", None) or {}).items()
            if isinstance(spec, dict) and spec.get("scope") == "agent"}


def _ensure_agent_docs(app: FastAPI, agent_scope: str, view: "ScopedStateStore", agent) -> None:
    """Create each missing agent-wide doc ONCE: from `migrate_from` (the most recently written copy of
    that per-session doc in any of the scope's sessions) when declared and found, else from `seed`. An
    existing doc is never touched, so this is idempotent and safe on every bind."""
    have = set(view.agent.list())
    for doc in view.agent_docs:
        if doc in have:
            continue
        spec = agent.state.get(doc) or {}
        value = _latest_session_doc(app, agent_scope, spec["migrate_from"]) if spec.get("migrate_from") else None
        if value is None:
            value = spec.get("seed_data")
        if value is not None:
            view.agent.write(doc, value)


def _latest_session_doc(app: FastAPI, scope: str, doc: str):
    """The most recently written copy of per-session state doc `doc` across `scope`'s sessions, or None."""
    best = None
    try:
        sids = app.state.sessions.list(scope)
    except (OSError, ValueError):
        return None
    for sid in sids:
        sid = sid.get("id") if isinstance(sid, dict) else sid
        try:
            p = app.state.sessions.state(scope, sid)._path(doc)
            if p.exists() and (best is None or p.stat().st_mtime > best[0]):
                best = (p.stat().st_mtime, p)
        except (OSError, ValueError):
            continue
    if best is None:
        return None
    try:
        return json.loads(best[1].read_text())
    except (OSError, ValueError):
        return None


def _persist_llm(app: FastAPI) -> None:
    """Remember the live session's active LLM in its meta, so a switch sticks across restart/switch-back
    (docs/specs/agents.md §5.2). No-op until a session is known."""
    cur = _current_session(app)
    d = app.state.shell.director if app.state.shell else None
    if d is None or cur is None or _visitor(app):            # a visitor's LLM is not the host session's
        return
    scope, sid = cur
    if not app.state.sessions.exists(scope, sid):
        return
    try:
        meta = app.state.sessions.load_meta(scope, sid)
        if meta.get("llm") != d.active:
            meta["llm"] = d.active
            app.state.sessions.save_meta(scope, sid, meta)
    except (OSError, ValueError):
        pass


def _maybe_seed(app: FastAPI) -> None:
    """Seed a new session's agent-state ONCE (docs/specs/agents.md §7.4/§7.5). The world server marks a
    fresh session ``seeded: False``; here we copy the agent's declared seed docs (`AgentDef.state[doc].
    seed_data`, resolved at load) into the session's `StateStore` — a fresh mutable copy per instance —
    then flip ``seeded: True``. Never clobbers a doc that already exists. Runs before the greeting so a
    generated greeting can reference seeded state."""
    cur = _current_session(app)
    d = app.state.shell.director if app.state.shell else None
    if d is None or cur is None or _visitor(app):           # the HOST session's opening, not a visit's
        return
    scope, sid = cur
    try:
        meta = app.state.sessions.load_meta(scope, sid)
    except (OSError, ValueError):
        return
    if meta.get("seeded") is not False:
        return
    defs = getattr(d.agent, "state", {}) or {}
    agent_docs = _agent_docs(d.agent)
    store = app.state.sessions.state(scope, sid)
    existing = set(store.list())
    for doc, spec in defs.items():
        seed = (spec or {}).get("seed_data")
        if doc in agent_docs:                                # agent-wide: created once in `_state_view`
            continue
        if seed is not None and doc not in existing:
            store.write(doc, seed)
    meta["seeded"] = True
    app.state.sessions.save_meta(scope, sid, meta)


async def _maybe_greet(app: FastAPI) -> None:
    """Speak a new session's opening line ONCE (docs/specs/agents.md §7.5). The world server marks a fresh
    session ``greeted: False``; here — if the transcript is empty and the agent declares a greeting — we
    append it (literal verbatim, or generated via one LLM turn), persist it, broadcast it to live clients,
    and flip ``greeted: True`` so reconnects/re-syncs never repeat it."""
    cur = _current_session(app)
    d = app.state.shell.director if app.state.shell else None
    if d is None or cur is None or _visitor(app):           # the HOST session's opening, not a visit's
        return
    scope, sid = cur
    try:
        meta = app.state.sessions.load_meta(scope, sid)
    except (OSError, ValueError):
        return
    if meta.get("greeted") is not False or d.transcript:      # only a fresh, un-greeted, empty session
        return
    greeting = (getattr(d.agent, "session", {}) or {}).get("greeting")
    text = ""
    try:
        if isinstance(greeting, str):
            text = greeting.strip()
        elif isinstance(greeting, dict) and greeting.get("generate"):
            async with app.state.floor_lock:                  # serialize the LLM turn against user turns
                text = (await d.greet(greeting["generate"])).strip()
    except Exception as exc:  # noqa: BLE001 — a greeting must never strand the session
        await _conv_broadcast(app, {"type": "notice", "text": f"[greeting failed: {exc}]"})
        text = ""
    if text:
        if not (d.transcript and d.transcript[-1].text == text):   # `greet` already appended; literal didn't
            d.transcript.append(Turn("assistant", text))
        app.state.sessions.append_transcript(scope, sid, _entry(d.transcript[-1]))
        await _conv_broadcast(app, {"type": "assistant_final", "text": text, "llm": d.active})
    meta["greeted"] = True                                     # mark greeted even if empty → never retry
    app.state.sessions.save_meta(scope, sid, meta)


def _present(app: FastAPI) -> bool:
    """Someone is here to be spoken to: a connected client, in the conversation (not shell mode), allowed in
    the live session. A greeting with nobody listening would sit unheard in the transcript — and, because
    it resets the gap, would also swallow the welcome he should get when he does arrive."""
    return any(not c.in_shell and _permitted(app, c) for c in app.state.hub.conns)


async def _maybe_resume(app: FastAPI) -> None:
    """Welcome him back (docs/specs/agents.md §7.5 `on_resume`): when someone is present in a session that
    already has a conversation, and the last exchange was more than `after_hours` ago, speak one opening
    line — generated from the agent's instruction with `{gap}` filled ("about a week"), or literal `text`.

    Called on every world-state reconcile and on every client connect; the gap itself is the once-guard,
    because the welcome is a stamped transcript entry and so closes the gap it answered. Never for a
    visit, never under a turn in flight (that turn is already the return), never twice concurrently."""
    cur = _current_session(app)
    d = app.state.shell.director if app.state.shell else None
    if d is None or cur is None or _visitor(app) or not d.transcript or app.state.turn_active:
        return
    spec = (getattr(d.agent, "session", {}) or {}).get("on_resume")
    if not isinstance(spec, dict) or not (spec.get("generate") or spec.get("text")):
        return
    if getattr(app.state, "resuming", False) or not _present(app):
        return
    try:
        threshold = float(spec.get("after_hours", 4)) * 3600
    except (TypeError, ValueError):
        threshold = 4 * 3600
    app.state.resuming = True                                  # set before any await: one welcome at a time
    try:
        async with app.state.floor_lock:
            last = d.last_spoke()                              # re-read under the floor: a turn may have landed
            gap = (clock.now() - last).total_seconds() if last is not None else 0
            if last is None or gap <= threshold or _current_session(app) != cur:
                return
            words = clock.gap_words(gap)
            try:
                if spec.get("generate"):
                    text = (await d.greet(str(spec["generate"]).replace("{gap}", words))).strip()
                else:
                    text = str(spec["text"]).replace("{gap}", words).strip()
                    if text:
                        d.transcript.append(Turn("assistant", text, ts=clock.stamp()))
            except Exception as exc:  # noqa: BLE001 — a welcome must never strand the session
                await _conv_broadcast(app, {"type": "notice", "text": f"[welcome-back failed: {exc}]"})
                return
            if not text:
                return
            scope, sid = cur
            app.state.sessions.append_transcript(scope, sid, _entry(d.transcript[-1]))
            await _conv_broadcast(app, {"type": "assistant_final", "text": text, "llm": d.active})
    finally:
        app.state.resuming = False


async def _maybe_fold(app: FastAPI) -> None:
    """Fold the turns that have fallen out of the history window into the session's rolling summary
    (docs/specs/agents.md §5.4) — after a turn, never during one: it holds no floor and the next turn
    doesn't wait for it. Only for an agent whose prompt shows `{summary}`, FOLD_BATCH entries at a time,
    one fold at a time. The result is kept only if nothing moved underneath (same Director, same
    session, transcript not cleared); a failed call leaves the old summary in place."""
    d = app.state.shell.director if app.state.shell else None
    cur = _current_session(app)
    wants = getattr(d, "wants_summary", None)
    if d is None or cur is None or not callable(wants) or not wants() or getattr(app.state, "folding", False):
        return
    span = d.pending_fold()
    if span is None:
        return
    visitor = _visitor(app)
    start, end = span
    app.state.folding = True
    try:
        try:
            text = await d.fold(start, end)
        except Exception as exc:  # noqa: BLE001 — a summary is an optimisation; never surface it as a fault
            import logging
            logging.getLogger(__name__).warning("summary fold failed: %s", exc)
            return
        still = (app.state.shell.director is d and _current_session(app) == cur and _visitor(app) == visitor
                 and len(d.transcript) >= end and d.summary_upto == start)
        if not text or not still:
            return
        d.summary, d.summary_upto = text, end
        app.state.sessions.write_summary(*cur, {"text": text, "upto": end, "ts": clock.stamp()}, visitor)
    finally:
        app.state.folding = False


def _persist_new_turns(app: FastAPI, before: int) -> None:
    """Append the turns the Director added this turn (its transcript grew past `before`) to the live
    session's `transcript.jsonl`. No-op until a session is known."""
    cur = _current_session(app)
    d = app.state.shell.director if app.state.shell else None
    if d is None or cur is None:
        return
    scope, sid = cur
    visitor = _visitor(app)
    for turn in d.transcript[before:]:
        app.state.sessions.append_transcript(scope, sid, _entry(turn), visitor)


# --------------------------------------------------------------------------- handling one line

async def _handle_turn(app: FastAPI, conn: Conn, text: str) -> None:
    """Route one submitted line, using THIS connection's shell mode. All parsing is server-side (the
    shell): an utterance → broadcast `user_turn` + `assistant_*`/`tool_call` (shared conversation); the
    two mode toggles → flip `conn.in_shell` + refresh this client's context; any other command → run it
    (shared effect) with output as a `notice` to this client, then refresh everyone's context. A
    `turn_done` to this client always closes the line (its prompt gate)."""
    shell: Shell = app.state.shell
    hub: Hub = app.state.hub
    try:
        cmd = shell.as_command(text, conn.in_shell)
        if cmd is not None and conn.kind == "voice":
            cmd = spoken_command(cmd)                    # before the mode toggles: "open shell." must open it
        if cmd is None:                                  # ---- an utterance to the agent
            if app.state.turn_active:                    # single floor (D4): reject a concurrent turn
                await conn.send({"type": "busy"})
                return
            app.state.turn_active = True
            if shell.director is not None:               # who this turn's writes act as (§8.5) — re-set
                shell.director.actor_for = lambda sp: _actor_for(app, sp)   # each turn: a re-bind is fresh
            try:
                await _conv_broadcast(app, {"type": "user_turn", "speaker": conn.user, "text": text.strip()},
                                      origin=conn)   # `mine: True` back to the submitter only

                async def on_text(t, *, final, speaker):     # `speaker` = the LLM display name
                    if t and t.strip():
                        await _conv_broadcast(app, {"type": "assistant_final" if final else "assistant_delta",
                                                    "text": t, "llm": speaker})

                async def on_tool(name, args):
                    await _conv_broadcast(app, {"type": "tool_call", "name": name, "args": args})

                # Hold the floor so a follower re-bind can't tear down the MCP session mid-tool-call (C2).
                async with app.state.floor_lock:
                    before = len(shell.director.transcript)
                    await shell.director.handle(text, speaker=conn.user, on_text=on_text, on_tool=on_tool)
                    _persist_new_turns(app, before)      # append this turn to the session's transcript (step 2)
            finally:
                app.state.turn_active = False
                await _broadcast_context(app)            # the turn moved the counts — refresh every status bar
            asyncio.create_task(_maybe_fold(app))        # fold turns that left the window — off the floor
        elif shell.is_open_shell(cmd):                   # ---- enter shell mode (this connection only)
            conn.in_shell = True
            await conn.send({"type": "notice", "text": "Shell — deterministic commands. Nouns act on "
                                                       "what's live (agent, llm, session, world); dir / "
                                                       "show / cd / delete walk the namespace. 'help' "
                                                       "lists them, 'exit' returns to the agent."})
            await _send_context(app, conn)
        elif shell.is_leave_shell(cmd):                  # ---- leave shell mode (this connection only)
            if conn.in_shell:
                conn.in_shell = False
                await conn.send({"type": "notice", "text": "Back to the agent."})
            await _send_context(app, conn)
        else:                                            # ---- a deterministic command (shared effect)
            async def on_text(t, *, final, speaker):
                if t and t.strip():
                    await conn.send({"type": "notice", "text": t})

            before_llm = shell.director.active if shell.director else None
            await shell._dispatch(cmd, on_text, speaker=conn.user,   # act as the SPEAKER (own scope), not host;
                                  permitted=_permitted(app, conn),   # gate shared-effect verbs on §6d
                                  cwd=conn.cwd, cwd_display=conn.cwd_display,
                                  voice=(conn.kind == "voice"))
            conn.cwd, conn.cwd_display = shell.cwd, shell.cwd_display   # `cd` is per-connection, like mode
            if shell.director and shell.director.active != before_llm:
                _persist_llm(app)                        # a `use <llm>` sticks to the session (step 3c)
            await _broadcast_context(app)                # an LLM/agent switch changes everyone's prompt
    except Busy:                                         # defense-in-depth; the floor normally prevents it
        await conn.send({"type": "busy"})
    except asyncio.CancelledError:                       # barge-in (C3b): the inner finally released the
        app.state.turn_active = False                    # floor and the Director's own finally its `_busy`;
        await _conv_broadcast(app, {"type": "notice", "text": f"[{conn.user} interrupted]"})
        raise                                            # …and the outer finally still fires turn_done
    except Exception as exc:                             # a bad line must not strand the floor or the socket
        app.state.turn_active = False
        await conn.send({"type": "notice", "text": f"error: {exc}"})
    finally:
        await conn.send({"type": "turn_done"})           # the client's prompt gate — always fires


# --------------------------------------------------------------------------- an outside mind (§8.6)
#
# The `/mind/*` routes are the far end of `conjure/mind.py`: an agent whose active LLM is `External` is
# thought for by a process outside this one (Claude Code, via `conjure.mind_mcp`). Inside a turn, `act`
# and `say` go to the open turn — the Director's own tool gate and `emit`, so voice, transcript and
# `actions` work unchanged. Outside one, the mind is acting on its own initiative: allowed only while it
# IS the active mind and nobody holds the floor, and each unprompted line is a turn of its own.
# Loopback only — the server binds 0.0.0.0 for LAN clients, and this is a remote control for the agent.

def _mind_owner(app: FastAPI) -> str:
    return (app.state.live or {}).get("owner") or app.state.user


def _mind_free(app: FastAPI) -> Optional[str]:
    """Why the mind may NOT act unprompted right now, or None if it may."""
    d = app.state.shell.director if app.state.shell else None
    if d is None:
        return "no agent is running"
    if d.active != "External":
        return f"the agent's mind is {d.active}, not External — say 'llm external' first"
    if app.state.turn_active:
        return "someone else holds the floor"
    return None


async def _mind_act(app: FastAPI, body: dict) -> tuple[int, dict]:
    name, args, turn = body.get("name") or "", body.get("args") or {}, body.get("turn")
    box = app.state.mailbox
    if box.in_turn(turn):
        return 200, {"result": await box.act(name, args, turn)}
    if turn is not None:
        return 409, {"error": f"turn {turn} is over (answered, interrupted or expired)"}
    why = _mind_free(app)
    if why:
        return 409, {"error": why}
    d = app.state.shell.director

    async def on_tool(n, a):
        await _conv_broadcast(app, {"type": "tool_call", "name": n, "args": a})
    async with app.state.floor_lock:
        result = await d.act_unprompted(name, args, speaker=_mind_owner(app), on_tool=on_tool)
    await _broadcast_context(app)
    return 200, {"result": result}


async def _mind_say(app: FastAPI, body: dict) -> tuple[int, dict]:
    text, turn, final = (body.get("text") or "").strip(), body.get("turn"), body.get("final", True)
    box = app.state.mailbox
    if box.in_turn(turn):
        await box.say(text, final=bool(final), turn=turn)
        return 200, {"ok": True, "turn": "closed" if final else "open"}
    if turn is not None:
        return 409, {"error": f"turn {turn} is over (answered, interrupted or expired)"}
    why = _mind_free(app)
    if why:
        return 409, {"error": why}
    if not text:
        return 400, {"error": "nothing to say"}
    d = app.state.shell.director
    async with app.state.floor_lock:
        t = d.say_unprompted(text)
        cur = _current_session(app)
        if cur is not None:
            app.state.sessions.append_transcript(cur[0], cur[1], _entry(t), _visitor(app))
    await _conv_broadcast(app, {"type": "assistant_final", "text": t.text, "llm": d.active})
    return 200, {"ok": True, "turn": "unprompted"}


async def _mind_look(app: FastAPI, what: str = "scene") -> dict:
    """What the mind can perceive: always who/where and the tail of the conversation; `scene` adds the live
    context the agent's prompt would carry, `prompt` the whole system prompt, `tools` every tool schema."""
    d = app.state.shell.director if app.state.shell else None
    if d is None:
        return {"error": "no agent is running"}
    live = app.state.live or {}
    out: dict = {
        "agent": getattr(d.agent, "name", None), "mind": d.active, "session": live.get("session"),
        "world": live.get("world"), "owner": live.get("owner"),
        "present": sorted({c.user for c in app.state.hub.conns if not c.in_shell}),
        "open_turn": app.state.mailbox.pending.id if app.state.mailbox.pending else None,
        "recent": [{k: v for k, v in _entry(t).items() if k in ("role", "by", "text", "actions", "ts")}
                   for t in d.transcript[-12:]],
        "tools": [t.name for t in d._tools],
    }
    if what in ("scene", "all"):
        try:
            out["scene"] = await d._fetch_context()
        except Exception as exc:  # noqa: BLE001 — perception is best-effort
            out["scene"] = f"(context unavailable: {exc})"
    if what in ("prompt", "all"):
        out["prompt"] = await d._system()
    if what in ("tools", "all"):
        out["tools"] = [{"name": t.name, "description": t.description, "input_schema": t.input_schema}
                        for t in d._tools]
    return out


def _loopback(request: Request) -> bool:
    host = request.client.host if request.client else ""
    return host in ("127.0.0.1", "::1", "localhost", "testclient")   # `testclient`: Starlette's TestClient


# --------------------------------------------------------------------------- world-state follow (C2)

def _agent_change_notice(state: dict) -> str:
    """What to say when the live agent moved WITHOUT this server being asked to move it.

    The most common cause is co-location: an AR client votes its capture against the geo candidates, the
    world server matches a space, and joins that space's last-active world — in whatever scope owns it
    (`/space/select`). Your room, in other words, can hand you a different agent. That's the intended
    design (the space owns the world owns the scope), but it used to happen in total silence: you kept
    talking, and something else answered. `state` carries no reason, so name the destination — world and
    space are exactly the evidence that makes a room match recognisable as one."""
    where = " · ".join(x for x in (state.get("world"), state.get("space")) if x and x != VOID)
    return f"[now in the {state.get('agent')} agent{' — ' + where if where else ''}]"


async def _reconcile_state(app: FastAPI, state: dict) -> None:
    """Reconcile to the world server's live `state`: on an agent change, re-bind the Director in the
    owning task (a fresh Director = fresh transcript); either way refresh every client's context. Not
    re-asserting the world (activate_world=False) — we're following, not driving (no loop)."""
    shell: Shell = app.state.shell
    hub: Hub = app.state.hub
    new_agent = state.get("agent")
    # A client's own `agent <name>` already narrates, and its /scope/activate comes straight back here as
    # a change — `expect_agent` is the hook's claim on that echo. Consume it only when the switch it named
    # actually LANDS: snapshots arrive for all sorts of reasons, and clearing on an unrelated one would
    # drop the claim before the real change showed up, announcing it on top of the hook's narration.
    expected = getattr(app.state, "expect_agent", None)
    if new_agent and expected == new_agent:
        app.state.expect_agent = None
    current = shell.director.agent.name if (shell.director and shell.director.agent) else None
    if new_agent and new_agent != current:
        async with app.state.floor_lock:                 # serialize against in-flight turns
            current = shell.director.agent.name if (shell.director and shell.director.agent) else None
            if new_agent != current:
                try:
                    await shell._open_agent(new_agent, activate_world=False)
                except Exception as exc:  # noqa: BLE001 — a bad follow must not kill the follower
                    await hub.broadcast({"type": "notice", "text": f"[couldn't follow to agent {new_agent}: {exc}]"})
                    return
                if expected != new_agent:                # nobody here asked for this — say so
                    await hub.broadcast({"type": "notice", "text": _agent_change_notice(state)})
    app.state.live = state
    shell.visiting = bool(state.get("visitor"))          # `agent <visitor>` then means its own world (§8.4a)
    _sync_client_prompts(app)                            # a re-bind made a fresh Director; the clients didn't move
    _sync_transcript(app)                                # (re)load the live session's saved dialog (step 2)
    _maybe_seed(app)                                     # seed a new session's agent-state once (step 5b)
    await _maybe_greet(app)                              # speak a new session's opening line once (step 4b)
    await _maybe_resume(app)                             # …or welcome him back after a long gap (§7.5)
    await _apply_bumps(app)                              # private session ⇒ shell non-owner clients (step 6c)
    await _broadcast_context(app)


async def _follow_world_state(app: FastAPI) -> None:
    """Ride the world server's `/ws` as a passive listener (never sends `hold`): every snapshot carries
    the live `state` (Step B), which we reconcile to. Reconnects with backoff (order-independent §4)."""
    import websockets

    settings: Settings = app.state.settings
    ws_url = settings.world_url.replace("https://", "wss://").replace("http://", "ws://").rstrip("/")
    ws_url = f"{ws_url}/ws?user={app.state.user}"
    while not app.state.stop_follow.is_set():
        try:
            async with websockets.connect(ws_url) as ws:
                async for raw in ws:
                    try:
                        msg = json.loads(raw)
                    except (ValueError, TypeError):
                        continue
                    state = msg.get("state")             # only snapshots carry it
                    if state:
                        await _reconcile_state(app, state)
                    elif msg.get("type") == "notice" and msg.get("text"):
                        # The world server narrates its own slow or surprising moments ("Setting up your
                        # new world…", "You're in a world with no space — staying put"). Those went only to
                        # world clients — the headset — so the CLI or voice client that ASKED heard
                        # nothing and waited out a generative constructor in silence. Relay them into the
                        # conversation, where the person who typed the command actually is.
                        await _conv_broadcast(app, {"type": "notice", "text": msg["text"]})
        except Exception:  # noqa: BLE001 — world server down/restarting → back off and reconnect
            if app.state.stop_follow.is_set():
                return
            await asyncio.sleep(1.0)


async def _shell_and_follow(app: FastAPI, settings: Settings, agent: Optional[str], user: str,
                            errlog) -> None:
    """Own the `Shell.session` AND run the follow loop in ONE task — the Director's MCP session must be
    entered/exited/re-bound all in the same task (anyio structured concurrency; a cross-task aclose raises
    a cancel-scope error). Turns run in the connection tasks but only *call* the session (safe); only
    re-binds (here) enter/exit it, serialized against turns by `floor_lock`."""
    async with Shell.session(settings, agent=agent, user=user, errlog=errlog) as shell:
        shell._agent_switch_hook = _make_agent_switch_hook(app, settings, shell)
        shell._clear_transcript_hook = _make_clear_transcript_hook(app, shell)
        app.state.shell = shell
        app.state.shell_ready.set()
        await _follow_world_state(app)


def _make_agent_switch_hook(app: FastAPI, settings: Settings, shell: Shell):
    """A client's `agent <name>` must NOT re-bind the Director from a connection task — that's a cross-task
    MCP teardown. Instead assert the target scope on the world server; its `/ws` broadcast makes THIS
    server's follower re-bind (in the owning task) and every other client follow. A client agent-switch is
    just another pointer move through the single source of truth."""
    from .config import scope_for

    async def _switch(agent_name: str, on_text, *, visit: bool = False) -> None:
        scope = scope_for(app.state.user, agent_name)
        # Claim this one before asking, so the follower recognises the change it's about to see as OURS
        # and stays quiet — the narration below is the announcement. Set it FIRST: the /ws broadcast can
        # land while the POST is still returning.
        app.state.expect_agent = agent_name
        try:
            import httpx

            # 180s: a first-ever switch runs the agent's declared opening, which may generate a skybox
            # (the world server broadcasts a notice before it starts).
            async with httpx.AsyncClient(timeout=180.0) as client:
                if visit:                                 # bring the agent into THIS world (§8.4)
                    resp = await client.post(f"{settings.world_url}/agent/visit", json={"agent": agent_name},
                                             headers={"X-Conjure-User": shell._acting})
                else:
                    resp = await client.post(f"{settings.world_url}/scope/activate", json={"scope": scope})
            body = resp.json()
            if not body.get("ok"):
                # The constructor aborted, so NOTHING moved (specs/agents.md §7.5) — say why and stay put.
                raise RuntimeError(body.get("error") or "the world server refused the switch")
        except Exception as exc:  # noqa: BLE001
            app.state.expect_agent = None                 # nothing moved — don't muffle a later real change
            if on_text:
                await on_text(f"Couldn't switch to {agent_name}: {exc}", final=True, speaker=shell.director.active)
            return
        if on_text:
            msg = (f"{agent_name} is visiting — this world stays put. Say 'agent {body.get('host') or 'back'}' "
                   f"to hand back." if visit else f"Switching to agent {agent_name}…")
            await on_text(msg, final=True, speaker=shell.director.active)
        # Wait for the follower (owning task) to re-bind before returning, so the client's next context
        # reflects the new agent instead of lagging. We hold no floor here, so the follower can take it.
        # `shell.director` is transiently None mid-rebind, so guard it. ~10s cap.
        try:
            for _ in range(200):
                d = shell.director
                if d is not None and d.agent is not None and d.agent.name == agent_name:
                    break
                await asyncio.sleep(0.05)
        finally:
            # Drop the claim once this switch is done either way. The follower normally consumes it, but
            # an already-active scope answers `unchanged` and broadcasts nothing — an uncleared claim
            # would then muffle a genuine, unasked switch to the same agent later on.
            app.state.expect_agent = None

    return _switch


def _make_clear_transcript_hook(app: FastAPI, shell: Shell):
    """`clear` resets the live session's chat history — the Director's in-memory transcript (what the LLM
    sees each turn) AND the persisted JSONL — so a bloated conversation that's degrading tool-calling can
    be wiped without touching the world, assets, or session. No cross-task teardown, so it runs inline."""
    async def _clear(on_text) -> None:
        d = shell.director
        cur = _current_session(app)
        if d is not None:
            d.transcript = []
            d.summary, d.summary_upto = "", 0            # it summarized turns that are gone
        if cur is not None:
            app.state.sessions.clear_transcript(*cur, _visitor(app))
        if on_text:
            await on_text("Chat history cleared — starting fresh (world and assets kept).", final=True,
                          speaker=(d.active if d is not None else None))

    return _clear


# --------------------------------------------------------------------------- app

def build_app(settings: Settings, *, agent: Optional[str] = None, user: str = DEFAULT_USER,
              shell: Optional[Shell] = None, errlog=None) -> FastAPI:
    """Build the agent-server FastAPI app. Production: the lifespan opens a real `Shell.session` (spawning
    the agent's MCP server) + the follow loop. Tests inject a ready `shell` to skip that."""

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.hub = Hub()
        app.state.turn_active = False
        app.state.live = None                            # last world-server state tuple (set by the follower)
        app.state.tags_seen: set[str] = set()            # every speech tag any client has registered (see _render_for)
        app.state.sessions = SessionRepository(USERS_DIR)  # transcript store; tests may repoint at a tmp
        app.state.loaded_session = None                  # (scope, sid) whose transcript is loaded (step 2)
        app.state.resuming = False                       # a welcome-back is being spoken (`_maybe_resume`)
        app.state.folding = False                        # a rolling-summary fold is in flight (`_maybe_fold`)
        app.state.floor_lock = asyncio.Lock()            # serializes turns against a follower re-bind (C2)
        app.state.mailbox = MAILBOX                      # the outside mind's line in (§8.6, conjure/mind.py)
        app.state.expect_agent = None                    # an agent switch THIS server asked for → don't
        #                                                  announce it twice (see _reconcile_state)
        app.state.stop_follow = asyncio.Event()
        app.state.shell_ready = asyncio.Event()
        app.state.worker_task = None
        if shell is not None:                            # tests / embedding: use the injected shell as-is
            app.state.shell = shell
            yield
            return
        task = asyncio.create_task(_shell_and_follow(app, settings, agent, user, errlog))
        app.state.worker_task = task
        while not app.state.shell_ready.is_set():        # wait until the shell is open (or the worker died)
            if task.done():
                task.result()                            # re-raise a startup failure (no keys, bad agent…)
                break
            await asyncio.sleep(0.05)
        try:
            yield
        finally:
            app.state.stop_follow.set()
            task.cancel()                                # unwinds Shell.session in ITS own task (clean anyio)
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task

    app = FastAPI(lifespan=lifespan)
    app.state.settings = settings
    app.state.user = user

    @app.get("/health")
    async def health() -> dict:
        return {"ok": True, "turn_active": app.state.turn_active, "connections": app.state.hub.n}

    @app.get("/status")
    async def status() -> dict:
        """What the ops dashboard shows of the agent server (docs/specs/ops.md §5): the active agent and
        LLM, the roster with each LLM's model, whether a turn / welcome-back / summary fold is in flight,
        the context stats, the world-server state it last followed, and every connected client. Read-only."""
        shell = getattr(app.state, "shell", None)
        d = shell.director if shell else None
        roster = []
        if d is not None:
            for name, llm in (getattr(d, "roster", None) or {}).items():
                roster.append({"name": name, "model": getattr(llm, "model", "") or ""})
        stats = None
        if d is not None:
            try:
                stats = d.context_stats()
            except Exception:  # noqa: BLE001 — decoration
                stats = None
        conns = [{"user": c.user, "kind": c.kind, "in_shell": c.in_shell, "bumped": c.bumped,
                  "speech": (c.speech or {}).get("engine") if c.speech else None,
                  "permitted": _permitted(app, c)} for c in app.state.hub.conns]
        return {"ok": True, "host_user": app.state.user,
                "agent": d.agent.name if (d and d.agent) else None,
                "llm": d.active if d else None, "roster": roster,
                "turn_active": app.state.turn_active, "resuming": app.state.resuming,
                "folding": app.state.folding, "external_mind": bool(getattr(app.state.settings, "external_mind", False)),
                "session": list(app.state.loaded_session) if app.state.loaded_session else None,
                "live": app.state.live, "stats": stats, "connections": conns}

    # ---- the outside mind (§8.6; conjure/mind.py, conjure/mind_mcp.py)
    def _guard(request: Request):
        if not _loopback(request):
            return JSONResponse({"error": "the mind routes answer loopback only"}, status_code=403)
        if not getattr(app.state.settings, "external_mind", False):
            return JSONResponse({"error": "external_mind is off (CONJURE_EXTERNAL_MIND=1)"}, status_code=404)
        return None

    @app.get("/mind/listen")
    async def mind_listen(request: Request, timeout: float = 25.0):
        return _guard(request) or await app.state.mailbox.listen(max(0.0, min(timeout, 120.0)))

    @app.get("/mind/look")
    async def mind_look(request: Request, what: str = "scene"):
        return _guard(request) or await _mind_look(app, what)

    @app.post("/mind/act")
    async def mind_act(request: Request):
        if (g := _guard(request)) is not None:
            return g
        code, body = await _mind_act(app, await request.json())
        return JSONResponse(body, status_code=code)

    @app.post("/mind/say")
    async def mind_say(request: Request):
        if (g := _guard(request)) is not None:
            return g
        code, body = await _mind_say(app, await request.json())
        return JSONResponse(body, status_code=code)

    @app.websocket("/ws")
    async def ws(websocket: WebSocket) -> None:
        """One client connection. `?user=<name>` is who it acts as; the connection IS the session (its
        shell mode lives here). `?shell=1` opens it already in shell mode — the state, not a synthetic
        "conjure open shell" turn, so the first context event is already right and a reconnect restores
        the mode the client was launched in. On connect: this client's context + the transcript backlog.
        Then a receive loop: `{type:"turn", text}` runs a line."""
        await websocket.accept()
        conn = Conn(websocket, websocket.query_params.get("user") or DEFAULT_USER,
                    kind=(websocket.query_params.get("client") or "cli").lower(),
                    in_shell=websocket.query_params.get("shell", "0").lower() in ("1", "true", "yes"))
        want_backlog = websocket.query_params.get("backlog", "1").lower() not in ("0", "false", "no")
        app.state.hub.add(conn)
        try:
            if not _permitted(app, conn):                # joining a PRIVATE session → shell only, no dialog (§8.3)
                conn.bumped = not conn.in_shell          # `--open-shell` asked for this — don't claim it as OUR
                conn.in_shell = True                     # bump, or going public would yank them back out
                await conn.send(_context_event(app.state.shell, app.state.live, conn.user, conn.in_shell, conn.cwd,
                                    conn.cwd_display))
                await conn.send({"type": "notice", "text": "This session is private — you're in shell mode "
                                 "until its owner makes it public (or you switch sessions)."})
            elif want_backlog:                           # a text client replays history; a voice client can't
                for event in _backlog_events(app.state.shell, app.state.live, conn.user,
                                             conn.in_shell, conn.cwd, conn.cwd_display):
                    await conn.send(event)
            else:
                await conn.send(_context_event(app.state.shell, app.state.live, conn.user, conn.in_shell, conn.cwd,
                                    conn.cwd_display))
            # READ AHEAD. Awaiting the handler here is the obvious shape and it is wrong: a slow command
            # (a generative session constructor runs for tens of seconds) never returns, so the loop
            # never reaches `receive_json` again and every following line sits unread in the socket
            # buffer. The client shows a dead terminal, then flushes the whole backlog at once when the
            # slow one finally lands — observed 2026-08-28, a `session new` whose skybox provider took
            # its full 180s. Nothing was lost; nothing was *answered* either.
            #
            # So the handler runs as a task and we keep reading. Serialization is unchanged — one command
            # at a time, exactly as before — but a line that arrives mid-flight now gets told so. `busy`
            # is the existing reply (the CLI shows it; voice holds the speech for the floor — `TurnFloor`
            # in conjure/voice.py); it could never fire for a same-connection follow-up before, because the
            # follow-up was never read.
            # He may be arriving after a long absence — welcome him back (§7.5). A task, not an await: a
            # generated line takes an LLM turn, and the read loop below must already be running.
            asyncio.create_task(_maybe_resume(app))
            inflight: Optional[asyncio.Task] = None
            while True:
                msg = await websocket.receive_json()
                if msg.get("type") == "register":        # what this client can render — no floor needed
                    _register(app, conn, msg)
                    continue
                if msg.get("type") == "interrupt":        # barge-in (C3b): only THIS connection's turn
                    if inflight is not None and not inflight.done():
                        inflight.cancel()
                        # `_handle_turn`'s finally releases the floor and fires turn_done; this names why.
                        await conn.send({"type": "interrupted"})
                    continue
                if msg.get("type") != "turn":
                    continue
                if inflight is not None and not inflight.done():
                    await conn.send({"type": "busy"})
                    await conn.send({"type": "turn_done"})   # the prompt gate: without it the client's
                    continue                                 # in-flight count leaks and never re-arms
                inflight = asyncio.create_task(_handle_turn(app, conn, msg.get("text", "")))
        except WebSocketDisconnect:
            pass
        finally:
            # Let an in-flight command finish: it is mostly server-side work (minting a session, running
            # a constructor) that is worse abandoned half-done than completed unheard. Its final sends
            # fail into the closed socket, which `_handle_turn` already tolerates.
            app.state.hub.remove(conn)
            if conn.speech:                              # its engine left with it; recompose the prompting
                _sync_client_prompts(app)

    return app


def main() -> int:
    """Run the agent server (host:port from settings.agent_url). Binds 0.0.0.0 for LAN clients."""
    import argparse
    from urllib.parse import urlparse

    import uvicorn

    from .config import get_settings

    settings = get_settings()
    parser = argparse.ArgumentParser(prog="conjure-agent", description="Conjure agent server")
    parser.add_argument("--agent", default=None, help="agent to open (default: resume last-used)")
    parser.add_argument("--user", default=DEFAULT_USER, help="the host user for the session")
    parser.add_argument("--history-cap", type=int, default=settings.history_cap, metavar="TURNS",
                        help="max conversation turns sent to the LLM each turn (older ones dropped from the "
                             "model's view; still saved + replayed to clients). Keeps tool-calling reliable as "
                             "a session grows; 0 = unlimited (default: %(default)s). Also 'session clear'.")
    args = parser.parse_args()
    import dataclasses
    settings = dataclasses.replace(settings, history_cap=args.history_cap)

    port = urlparse(settings.agent_url).port or 8770
    app = build_app(settings, agent=args.agent, user=args.user)
    uvicorn.run(app, host="0.0.0.0", port=port)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
