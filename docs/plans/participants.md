# Plan — inhabiting Conjure: a world anyone can join as themselves

**Status:** a first cut of the agent level built 2026-11-27. **Body and sight** (the observer level's
body: a headless client, the orb, `move`/`look_at`/`look` view and map) pulled forward and built 2026-12-08
for decorating ([`specs/agents.md`](../specs/agents.md) §8.7). Guest and collaborator are next; the silent
observer grant, the agent level's growth and the rest are in the backlog. · **Opened:** 2026-11-27 · **Blocked on:** nothing.

**This file is temporary.** Finished steps go to [`specs/agents.md`](../specs/agents.md) (§8.6 already
holds the agent level). Deferred ones are in [`backlogs/agents.md`](../backlogs/agents.md) under "Participants".
The design choice is [`decisions.md`](../decisions.md) #36.

---

## 0. Why

Today an agent's model sits inside Conjure: the Director runs in the agent server and calls a vendor API.
Two things want more:

- **Claude Code in the room, as itself.** A strong model with the repo and a terminal is a fun
  companion in a session. It's also a good debugging probe: it can ask your agent for something, look, and
  say what went wrong, exercising the real path (your agent, its model, its tool choices) rather than
  skipping it.
- **Any capable AI should be able to do the same.** Codex, Gemini CLI, a local model, a script. Conjure
  should be a place participants visit, people and AIs alike, not a host for one kind of AI.

So the world is a **place**, and AIs join it as **participants**: in your position, not the agent's.
A participant talks to the agent (builder, game master, companion) the way you do, and the agent answers it
the way it answers you.

**Naming.** *Inhabiting* is the whole concept: an AI inhabits Conjure as a participant, at whatever
level it's granted.

**Vocabulary.** Whoever joins, person or AI, is a **participant**, never an "external agent" or a "mind". **The
agent** means only the role people talk to in agent mode (or a definition like the builder), and the
**agent level** is the grant that lets a participant take that role. **Model** is what drives an agent;
at the agent level the participant stands in for it (the `External` model slot).

## 1. The design: one identity, a ladder of grants

**A participant is always itself.** It is a Conjure user (`claude`), with a name, an avatar and later a
voice of its own, and everything it does is attributed to it. Conjure supplies only **house rules**: how
the room works, how to speak, the craft notes. It never supplies a persona.

**Grants add capabilities, never identity.** They form a ladder:

| Level | Adds | Cases |
|---|---|---|
| **Observer** *(far back in the backlog)* | A body (`move`, `look_at`, avatar), sight (`look`: scene data, later view and map), hearing (the event feed). Silent | Watching a session to see a bug happen; a spectator |
| **Guest** *(default, building now)* | Speaking: a remark to the room (`say(to="room")`), or a request to the agent that starts a turn (`say(to="agent")`) | Talking with you and asking the builder for things, which tests the builder end to end |
| **Collaborator** *(building now)* | Its own hands: `act` with a **granted list of world tools**, in its own name | Debugging (inspect `query_world`, fix a stuck entity when the builder misbehaves); an outside game master moving props; an agent that must change the scene itself |
| **Agent** *(a first cut built; the rest far back in the backlog)* | It takes the agent role: that agent's turns come to it, it speaks in the agent's voice and uses the agent's tools (`External`) | Debugging an agent's prompt by being its model; standing in when the model is down |

The agent level is last because it's the one grant that lends something that isn't the participant's: the
agent's voice. Even then the participant stays itself, and follows the agent's prompt as house rules
(specs/agents.md §8.6).

**Rules at every level**

1. **One identity.**
   - Remarks are transcript lines labelled with the participant.
   - Direct acts are recorded as its lines too.
   - World ownership and `serves` (decision #35) apply to it exactly as to a person.
2. **One permission system.**
   - A collaborator grant is a tool list in an agent's `tools` vocabulary, checked by the same gate.
   - `look(what="tools")` shows only what is granted, and anything else is refused with a reason.
3. **The session owner grants, everyone sees, anyone may take back.**
   - Grants are session-scoped, and the room is told when they change.
   - The owner revokes by voice or the shell.
   - Standing defaults live in the user's config (e.g. `claude` is a collaborator in my own sessions).
4. **One floor, people first.**
   - A request to the agent, a direct act and a turn at the agent level each take the floor.
   - A human speaking always gets it.
   - A non-human participant may start at most **3 turns in a row** without a human speaking.
   - A room remark takes no floor.
5. **The body is never gated above observer.** It never changes the world.
6. **The agent level needs two yeses**: the agent's `llms` names `External` (the companion's doesn't), and the
   owner grants it.
7. **One interface at every level.** The same MCP tools exist for everyone, and a call above your level is
   refused, never hidden behind a different client.

This mirrors people. You are a guest by default. The shell and `conjure.ctl` are your collaborator level:
direct commands in your own name.

## 2. The inbox — how a participant hears the room

**A participant is a connection.** The agent server already has the right abstraction: `Conn`, one
connected client, in the `Hub`. Every conversation event goes out through one fan-out
(`_conv_broadcast`), which already does three things:
- skips connections a private session doesn't permit (§8.3);
- marks the originator's own copy `mine`;
- renders spoken text per client.

Every typed or spoken line goes through `_handle_turn(app, conn, text)`, which already handles the
single floor, `busy`, the transcript, the actor, and `turn_done`.

So a participant is a **`ParticipantConn`**, a `Conn` of kind `"participant"` whose `send` writes into
an inbox instead of a socket. Joining adds it to the hub; that's all it takes to hear the room with
the same privacy rules as a person. Speaking to the agent calls `_handle_turn` with it, so the floor,
the transcript and the actor work unchanged. No parallel path to drift.

**The inbox** (`conjure/participants.py`, replacing the single global `MAILBOX`):

- **One per participant**, held in `app.state.participants[user]`, so two participants can be present at once.
- **A sequenced ring buffer**, not a queue.
  - Each event gets a rising `seq`. `listen(after=seq, timeout)` returns *all* events after `seq` at
    once, or waits up to `timeout` for the first.
  - Why not a queue: a cursor survives an MCP reconnect or a slow `act` without losing events. A batch
    costs one round trip and one context entry instead of many. The server keeps each participant's last
    cursor, so a restarted MCP server resumes where it left off.
  - Capacity about 200. On overflow the oldest are dropped and the next read says `dropped: n`.
- **Translation at the door.** `send` turns raw hub events into short participant events, and drops
  noise:

  | Event | From | Notes |
  |---|---|---|
  | `heard {from, text}` | `user_turn`, remarks | someone (person or participant) spoke; its own lines come back only as the `say` ack |
  | `agent {turn, text, actions}` | `assistant_final` + the turn's `tool_call`s | deltas dropped; tool calls folded into the reply |
  | `turn {turn, state, by}` | turn start, `turn_done`, `busy`, barge-in | started / done / interrupted / refused |
  | `presence {who, state}` | hub add/remove | joined / left |
  | `world {by, summary}` | `_follow_world_state` patches | **coalesced**: unread world events by one actor merge into one |
  | `grant {level, tools}` | grant changes | your own level changed |
  | `agent_turn {turn, text, …}` | the agent level (`External`) | the old mailbox turn, now through the same inbox |

  The table is a translation, not a filter on what's allowed: anything the hub would send a person, the
  participant can hear, and nothing more.
- **Liveness.** Joined at the first `listen`, left after 90 s without one (`presence left` to the room,
  removed from the hub).

**Asking the agent and waiting.**
- `say(to="agent")` returns at once with the turn id. The reply arrives as `agent` and `turn` events.
- `say(to="agent", wait=True)` blocks until the turn is done and returns the reply plus the actions in
  one call. That is the debugging shape: ask, then check.

**The agent level folds in.** `ExternalLLM` keeps its `Pending` future (a turn at the agent level has to
give the Director an answer). Only the delivery changes: the turn is posted as an `agent_turn` event in
the participant's inbox. `NOT_HERE`, `GAVE_UP`, stale-turn refusal and the 409s carry over unchanged.

## 3. Step 1 — the participant and its inbox (guest)

- **Identity at connection.** The MCP server reads `CONJURE_PARTICIPANT` (default `claude`), and the HTTP
  routes take it as a header. Loopback only, as now.
- **`ParticipantConn`, the inbox, liveness**, as §2 describes.
- **Speaking.**
  - `say(text, to="agent"|"room", wait=False)`.
  - A request to the agent goes through `_handle_turn` as `speaker = claude`.
  - A remark is a new `remark {speaker, text}` conversation event. It is persisted to the transcript as a
    non-turn entry, so the agent reads it as context next turn, labelled like any other speaker.
- **Voice for remarks**, until the participant has its own voice: voice clients speak a remark in the
  default voice with the speaker's name first ("Claude says: …"). Text clients show it labelled.
- **The loop cap**: 3 participant-started turns in a row without a human `user_turn`, then
  `turn refused`, with the reason as the result of the `say` that tried.
- **Addressing: who a line is for.** Today every line in agent mode is an agent turn. With a participant
  present, a person talking to it must not start one; otherwise the builder answers "Claude, what do you
  think?". Routing is decided **in code, before the agent**, in the same place the shell already tells a
  command from an utterance (`shell.as_command`).
  - **By name.** A line that opens by addressing a participant ("Claude, …") goes to that participant as
    `heard {from, text, to: claude}` and starts no agent turn. A line naming no one, or naming the agent,
    goes to the agent as today, so a solo session is unchanged. Voice gets a list of accepted mishearings
    per participant name ("cloud", "clawed"), like the spoken command forms.
  - **A sticky mode.** "Talk to Claude" makes the participant this connection's default addressee until
    "back to the builder". It works like the shell-mode toggle: per connection, shown in the status line
    and in `where`.
  - **The agent still hears it.** Lines between people and participants are persisted as remarks, so the
    agent reads them as context on its next turn ("build what Claude suggested" works). It doesn't
    answer them.
  - **The agent joins in only when addressed**, by a person or by a participant (`say(to="agent")`). It
    is never asked to judge for itself whether to stay quiet: models are poor at silence, often act
    instead, and it would cost a full turn and the floor for every line. A free three-way group mode is
    in the backlog.
- **House rules**:
  - one generic prompt served by `look(what="rules")`;
  - it's the `agents/claude/prompt.md` text, generalised with `{name}` and moved out of `agents/`, because
    a participant isn't an agent;
  - the MCP instructions point at it.
- **`/inhabit` becomes the participant skill**: join the room as yourself (a guest unless granted more),
  listen, talk to people and the agent, report back. Taking the agent role (the agent level) becomes an option of
  it, not its default.
- **Tests**: a participant hears a person's turn and the agent's reply; a private session keeps a
  non-owner participant out; `say(to="agent", wait=True)` returns the reply and actions; the loop cap; a
  human barge-in beats a participant's turn; a remark reaches the next turn's history; cursor resume
  after reconnect; coalescing; a line to Claude (by name and in the sticky mode) starts no agent turn and
  reaches Claude; a line naming no one still reaches the agent; a voice mishearing of the name routes to
  Claude; after an exchange with Claude, the agent's next turn has it in its history.

## 4. Step 2 — collaborator

- **Grants.**
  - Session-scoped `{participant: {level, tools}}` in `app.state`.
  - Standing defaults from the user's config: `participants.json` in the config dir, e.g.
    `{"claude": {"level": "collaborator", "tools": ["query_world", "update_entity", …]}}`.
  - Defaults apply only in the owner's own sessions.
- **Granting.**
  - Shell: `participant claude grant collaborator [tools…]` and `participant claude revoke`.
  - Voice: the same through the shell's spoken form ("conjure, let claude build").
  - The room gets a notice, and the participant gets a `grant` event.
- **`act(tool, args)` outside the agent level.**
  - Checked against the grant.
  - Runs under `floor_lock`, through the agent server's world MCP session, with `set_caller(claude)` so
    world ownership judges it as that user.
  - Recorded as a participant line with an `actions` field, and broadcast as `tool_call` with
    `by: claude`.
  - This replaces today's "an unprompted act needs the agent level" rule: a direct act needs a grant.
- **Limitation, first cut**: a grant is limited to tools the live agent's MCP session holds. A participant
  session of its own on the world MCP is in the backlog.
- **Tests**: refused without a grant; allowed with one, attributed and recorded; owner-only actions refused
  as for a person; revocation; standing defaults apply only to the owner's sessions.

## 5. Not in scope here (backlog)

In [`backlogs/agents.md`](../backlogs/agents.md) under "Participants", roughly in order:
- **A voice of its own.**
- **A group mode** (the agent chimes in unaddressed).
- **A world MCP session per participant.**
- **Other runtimes** proved against the same tests (a scripted participant).
- **Non-loopback participants** with per-participant tokens.
- **The Director itself as a participant**, which would move the companion runtime out of this repo.
- **Vision from the headset** as an opt-in "show Claude this".
- **Far back, not prioritised:**
  - **the observer level** as a grant of its own (perceive without speaking). Its body and sight were
    pulled forward and are built (specs/agents.md §8.7);
  - **avatars a participant designs**;
  - **the agent level's growth**: an explicit grant with the two yeses, and its own events. The first cut
    stays as built, a debugging tool.

## 6. Never

- The erotic companion persona on Claude. Anthropic's usage policy rules out sexually explicit content on
  Claude, so the companion's `llms` list omits `External`. Hearing is gated
  by session privacy like a person's (§2), so keep her sessions private when a participant is around.
