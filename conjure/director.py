"""The agent runtime — today's **builder** agent, the shared brain for voice and CLI.

The director loads as the `builder` agent — a declarative def in `agents/builder/` (via conjure.agents):
its prompt, the LLMs it's allowed to run on, the MCP servers it's scoped to, and the context it injects.
A deterministic **shell** (conjure.shell) wraps it — control commands run there; anything else is
forwarded here. Both front-ends (voice.py, cli.py) drive shell → agent; they differ only in how text
arrives (mic vs typing) and leaves (TTS vs print):

    async with Director.connect(settings, agent="builder") as director:
        await director.handle("put a tree in front of me", on_text=..., on_tool=...)

The agent owns:
  • the **shared transcript** — a single user/assistant conversation log (architecture §7a); it
    carries no record of which LLM authored a reply, so switching LLMs is invisible in the history,
  • the **LLM roster** (conjure.llm) — the named LLMs it allows, one *active* at a time,
  • the world-editing **MCP tools** (it is an MCP client of its scoped servers over stdio),
  • the per-turn **context** it injects (e.g. `space://current` — the live room, docs/specs/agents.md §5.3).

Every turn runs on the **active** LLM. Switching the active LLM is the shell's job — deterministic,
parsed there (conjure.shell), never inferred from the utterance here.
"""

from __future__ import annotations

import contextlib
import inspect
import json
import os
import re
import sys
from typing import Awaitable, Callable, Optional

from .agents import (AgentDef, ServerSpec, load_agent, load_server_registry, resolve_llm_sections,
                     scoped_roster)
from . import actions as actions_mod, clock
from .config import DEFAULT_USER, Settings, scope_for
from .llm import LLM, ToolSpec, Turn, build_roster

# The director runtime is agent-agnostic — it knows nothing about any particular agent. A real agent
# always supplies its own prompt via its def (`Director.connect` passes `agentdef.prompt`). This
# generic fallback is only for a bare `Director()` in examples/tests.
_DEFAULT_PROMPT = "You are the director of a Conjure session. Use the tools to carry out requests."

OnText = Callable[..., Awaitable[None]]   # (text, *, final: bool, speaker: str) -> None
OnTool = Callable[..., Awaitable[None]]   # (name: str, args: dict) -> None


# How many times one tool may be called with identical arguments inside a single turn before the
# Director stops running it (docs/specs/agents.md §5.6). Two is the largest number that is still
# obviously legitimate — read, edit, read again — and three identical calls in one turn is not
# something a working turn does.
REPEAT_LIMIT = 2


# The prompt slots a connected client may register text into (`Director.client_prompts`), each reachable
# from an agent's prompt.md as `{<slot>}` / `{#<slot>}…{/<slot>}`. One today: `speech`, the tag guidance a
# voice client's TTS engine needs (conjure/tts.py). A new kind of client prompting is a new slot here, a
# `register` field on the wire (agent_server), and a placeholder in the agents that want it.
CLIENT_PROMPT_SLOTS: tuple[str, ...] = ("speech",)

# Rolling summary (docs/specs/agents.md §5.4). Turns that fall out of the `history_cap` window are folded
# into `Director.summary`, FOLD_BATCH at a time, so a long session keeps its beginning without a call per
# turn. The instruction is the runtime's default; an agent overrides it with `session.summary.instruction`.
FOLD_BATCH = 10
SUMMARY_INSTRUCTION = (
    "You keep the running summary of a long conversation, for the assistant who is having it: what it "
    "needs in order to carry on as if it remembered the beginning. Update the summary with the new turns "
    "below. Keep: what happened and was done, what was decided, preferences and boundaries that came up, "
    "unresolved threads, and the emotional tone. Drop small talk and repetition. Third person, past "
    "tense, plain prose, under 250 words. Reply with the summary only.")


class Busy(RuntimeError):
    """A turn was submitted while another is already in flight. The Director holds a **single floor**
    (docs/specs/agents.md §5.1, reject-while-busy): among people co-located in one room, concurrent speech
    is an edge case and they naturally take turns, so we reject rather than queue or interleave. The
    agent server turns this into a `busy` event; in-process callers can catch it."""


def _fill_injection(prompt: str, name: str, value: str) -> str:
    """Fill one prompt-injection placeholder, so an agent's prompt.md owns *all* its own text —
    including the framing around an injected value:

      • ``{name}``                       → replaced by ``value`` (bare substitution; e.g. ``{user}``)
      • ``{#name}…{name}…{/name}``       → a **conditional section**: the inner block (with ``{name}``
                                           substituted) is kept only when ``value`` is non-blank, and
                                           dropped **entirely** otherwise — so header/label text framing
                                           the value vanishes with it (no dangling `--- … ---` when the
                                           room is empty).

    Only touches this exact `name` (registered injections), so stray braces elsewhere in the prompt
    (JSON/SQL examples) are never disturbed."""
    token = "{" + name + "}"
    keep = bool(value.strip())

    def _section(m: "re.Match") -> str:
        return m.group(1).replace(token, value) if keep else ""

    prompt = re.sub(r"\{#" + re.escape(name) + r"\}(.*?)\{/" + re.escape(name) + r"\}",
                    _section, prompt, flags=re.S)
    return prompt.replace(token, value)


# --------------------------------------------------------------------------- the director

def _stdio_params(spec: ServerSpec, settings: Settings, agent: str = "builder", user: str = DEFAULT_USER,
                  *, tools: Optional[list[str]] = None, access: str = "all"):
    """Build stdio launch params from a registry ServerSpec: map a bare 'python' to this interpreter,
    substitute ${world_url} in the env, and inject the agent's **capabilities** as env (never LLM args):
    the (user, agent) catalog SCOPE, plus the tool allow-list + access level. The MCP server enforces
    all three: SCOPE for catalog ownership, and CONJURE_TOOLS/CONJURE_ACCESS for the hard capability
    gate in `_GatedMCP` — Layer 2 of the two-layer scoping (docs/specs/agents.md §4)."""
    from mcp import StdioServerParameters
    command = sys.executable if spec.command in ("python", "python3") else spec.command
    env = {**os.environ, **{k: v.replace("${world_url}", settings.world_url) for k, v in spec.env.items()}}
    env["CONJURE_SCOPE"] = scope_for(user, agent)
    env["CONJURE_ACCESS"] = access
    env["CONJURE_TOOLS"] = ",".join(tools or [])     # explicit allow-list (empty = no tools)
    return StdioServerParameters(command=command, args=list(spec.args), env=env)


def _tools_chars(tools) -> int:
    """Serialized size of the tool schemas the model is handed each turn — name + description +
    input_schema, the same three fields every provider adapter in `llm.py` sends. Usually the largest
    single slice of context and the least visible one, since nothing in the conversation shows it."""
    total = 0
    for t in tools or []:
        try:
            total += len(getattr(t, "name", "") or "") + len(getattr(t, "description", "") or "")
            total += len(json.dumps(getattr(t, "input_schema", None) or {}, separators=(",", ":")))
        except (TypeError, ValueError):           # an unserializable schema shouldn't break a turn
            continue
    return total


def _scope_tools(live, allow: list[str]):
    """Filter the live MCP tools to an agent's explicit allow-list (`ServerRef.tools`). Tool access is
    **opt-in only** — there is no wildcard: an agent gets exactly the tools it names, and an empty list
    means none (default-deny). Raises if the allow-list names a tool the server doesn't expose — a typo
    should fail loudly, not silently under-grant. Enforcement-by-omission: the LLM is only ever
    *offered* the tools that survive this filter; the MCP server's `_GatedMCP` is the hard second
    layer, out of the model's process (docs/specs/agents.md §4)."""
    names = {t.name for t in live}
    unknown = sorted(t for t in allow if t not in names)
    if unknown:
        raise RuntimeError(f"agent tool allow-list references unknown tool(s) {unknown}; "
                           f"server exposes {sorted(names)}")
    return [t for t in live if t.name in allow]


def _pick_active(agentdef: AgentDef, roster: dict, default_active: str) -> str:
    """The LLM a session starts on (docs/specs/agents.md §5.2). The agent's `llms` list doubles as a
    PRIORITY list: the first entry that's actually available wins. `scoped_roster` filters by global
    ROSTER order, so we consult `agentdef.llms` directly to honor the *agent's* ordering. A wildcard
    (`["*"]`) or no match falls back to the agent's `default_llm`, then settings.llm (`default_active`),
    then whatever's first available. (A session's *remembered* LLM overrides this on load — restored by
    the agent server.)"""
    return (next((n for n in agentdef.llms if n in roster), None)
            or (agentdef.default_llm if agentdef.default_llm in roster else None)
            or (default_active if default_active in roster else None)
            or next(iter(roster)))


# The generic, agent-agnostic agent-state tools (docs/specs/agents.md §7.4) — director-HOSTED (decision A):
# offered to the LLM only when the agent declares a `state` block, and dispatched in-process against the
# live session's StateStore (never over the world MCP server). CRUD over named JSON docs by dotted path;
# no domain schema here (that's the agent's own data).
def _today() -> str:
    """Local calendar date, ISO — the granularity a timeline entry keeps (a fact's day, not its second)."""
    import datetime
    return datetime.date.today().isoformat()


_STATE_TOOL_SPECS = [
    ToolSpec("state_get", "Read an agent-state document, or a dotted path within it (e.g. doc='map', "
             "path='nodes.throne-room'). Returns JSON.",
             {"type": "object", "properties": {"doc": {"type": "string"}, "path": {"type": "string"}},
              "required": ["doc"]}),
    ToolSpec("state_set", "Set a value at a dotted path in an agent-state document (creates it if absent).",
             {"type": "object", "properties": {"doc": {"type": "string"}, "path": {"type": "string"},
                                               "value": {}}, "required": ["doc", "path", "value"]}),
    ToolSpec("state_merge", "Shallow-merge an object into an agent-state document.",
             {"type": "object", "properties": {"doc": {"type": "string"}, "value": {"type": "object"}},
              "required": ["doc", "value"]}),
    ToolSpec("state_delete", "Delete an agent-state document, or a dotted path within it. In a document "
             "that keeps a timeline, deleting an entry CLOSES it (stamps `until`, kept as history) — pass "
             "forget=true only when the user asks you to forget it or it was a mistake.",
             {"type": "object", "properties": {"doc": {"type": "string"}, "path": {"type": "string"},
                                               "forget": {"type": "boolean"}},
              "required": ["doc"]}),
    ToolSpec("state_list", "List the agent-state document names.",
             {"type": "object", "properties": {}}),
    ToolSpec("state_schema", "Return the declared shape (schema/seed/inject) for an agent-state document.",
             {"type": "object", "properties": {"doc": {"type": "string"}}, "required": ["doc"]}),
]


class Director:
    def __init__(self, settings: Settings, session, roster: dict[str, LLM], active: str,
                 tools: Optional[list[ToolSpec]] = None, prompt: str = _DEFAULT_PROMPT,
                 agent: Optional[AgentDef] = None, user: str = DEFAULT_USER,
                 allowed_tools: Optional[set[str]] = None, state_defs: Optional[dict] = None):
        self._settings = settings
        self._session = session          # MCP ClientSession (or a stand-in in tests)
        self.roster = roster
        self.active = active
        self._tools = list(tools or [])
        self._allowed_tools = allowed_tools  # the agent's explicit tool allow-list (names); None only for
                                             # a bare Director()/tests (no scoping). `connect` always sets it.
        self._prompt = prompt
        self.agent = agent               # the loaded agent def (None in lightweight tests)
        self.user = user                 # the default speaker — the logged-in user a lone client acts as.
                                         # With a shared agent server the speaker varies per turn (D5), so
                                         # `handle(..., speaker=)` overrides it; `self.user` is the fallback.
        self._speaker = user             # WHO owns the turn currently in flight (set per turn in `handle`);
                                         # the `{user}` injection and ownership resolve from this.
        self._busy = False               # the single floor (D4); guarded in `handle`, see `Busy`.
        self._identity_aware = False     # set by `connect`: tell the MCP server WHO speaks each turn (§8.5).
                                         # Off for hand-built/test Directors (no set_caller call → clean tests).
        # speaker → the ACTOR scope this turn's writes use (§8.5). Set by the agent server, which knows the
        # live world and whom its session serves; None = a turn acts as its speaker.
        self.actor_for: Optional[Callable[[str], Optional[str]]] = None
        self.transcript: list[Turn] = []
        # Director-HOSTED tools (docs/specs/agents.md §7.4, decision A): tools the agent server offers the
        # LLM in-process, dispatched here instead of over the world MCP server. The first is the generic
        # `state_*` store; the seam (`_local_tools` + the `_execute_tool` short-circuit) is reusable for more.
        self.state_defs = dict(state_defs or {})   # agent-owned state declaration ({doc: {seed, schema, inject}})
        self._state = None                         # a StateStore bound by the agent server per live session
        self._local_tools: set[str] = set()
        if self.state_defs:                        # agent opted into state → offer + allow the state_* tools
            self._tools += _STATE_TOOL_SPECS
            self._local_tools = {t.name for t in _STATE_TOOL_SPECS}
            if self._allowed_tools is not None:
                self._allowed_tools = self._allowed_tools | self._local_tools
        # What the LAST turn actually sent the model, in characters, split by where it came from — the
        # numbers behind the CLI's status bar. Measured in `_handle` at the moment the turn is assembled
        # (the only place all four parts exist together), so reporting them costs nothing extra. Chars,
        # not tokens: every provider in the roster tokenizes differently, and the actual token count for
        # a turn is whatever `usage` the provider reports afterwards — a char count is the one figure
        # that means the same thing across all four. `room` is the live `{context}` injection, which is
        # the part that grows without anyone editing anything.
        self._ctx_chars: dict = {"prompt": 0, "space": 0, "tools": _tools_chars(self._tools), "history": 0}
        self._last_injected: dict = {}             # injection name → chars, from the most recent `_system()`
        self._measured = False                     # has a real turn filled `_ctx_chars` yet?
        # Prompting that CLIENTS register, slot → text (docs/specs/agents.md §5.3). A voice client whose
        # engine renders speech tags registers the guidance for them on connect; the agent server keeps
        # the live set and writes the composed text here. Read per turn through the slot's injection
        # placeholder, so an agent frames it like any other injection (`{#speech}…{speech}…{/speech}`)
        # and the Director still carries no text of its own. Empty slot ⇒ the section is dropped.
        self.client_prompts: dict[str, str] = {}
        # The rolling summary of the turns before the history window, and how many transcript entries it
        # covers. Loaded from the session's summary.json by the agent server; advanced by `fold`.
        self.summary: str = ""
        self.summary_upto: int = 0
        self._unprompted: list[tuple[str, dict, str]] = []   # an outside mind's acts since it last spoke (§8.6)

    def context_stats(self) -> dict:
        """What the model is being sent, for a front-end to display: how many transcript turns exist vs
        the cap that trims them, and the char size of each part of the last assembled turn. Cheap (no
        recomputation) — everything here was measured while building the turn."""
        chars = dict(self._ctx_chars)
        if not self._measured:
            # No turn has run yet, so there's nothing measured to report. Fill in the two parts that are
            # free to compute — otherwise a freshly-connected client sees "tools 100%", which is true of
            # the numbers and false about the context. `room` stays 0: the `{context}` injection is an
            # MCP fetch, and a status bar isn't worth one.
            chars["prompt"] = len(self._prompt or "")
            chars["history"] = sum(len(t.text or "") for t in self._recent_history())
        return {"turns": len(self.transcript),
                "cap": getattr(self._settings, "history_cap", 0) or 0,
                "chars": chars}

    def _recent_history(self) -> list["Turn"]:
        """The tail of the transcript sent to the LLM, capped to `settings.history_cap` TURNS. The FULL
        transcript is still persisted and replayed to clients (backlog) — only the model's view is bounded,
        so tool-calling stays reliable as a session grows (context bloat degrades tool use well before the
        window fills; a bloated history was observed to make the director skip tool calls). 0 = unlimited.
        Turn-count is a simple, predictable knob; a per-model token budget can refine it later."""
        cap = getattr(self._settings, "history_cap", 0) or 0
        return list(self.transcript[-cap:]) if cap > 0 else list(self.transcript)

    def wants_summary(self) -> bool:
        """Summarizing is opt-in by reference: an agent whose prompt never shows `{summary}` would pay for
        a call nobody reads."""
        p = self._prompt or ""
        return "{summary}" in p or "{#summary}" in p

    def pending_fold(self) -> Optional[tuple[int, int]]:
        """The transcript range `[start, end)` to fold next, or None. `end` is where the history window
        begins, so the model never loses a turn between summary and window; it waits for FOLD_BATCH new
        entries out of the window rather than folding one at a time."""
        cap = getattr(self._settings, "history_cap", 0) or 0
        if cap <= 0:
            return None
        end = len(self.transcript) - cap
        start = min(self.summary_upto, max(end, 0))
        return (start, end) if end - start >= FOLD_BATCH else None

    async def fold(self, start: int, end: int) -> str:
        """Fold transcript entries `[start, end)` into the summary with one tool-less call on the active
        LLM, and return the new text — the caller stores it (`summary`, `summary_upto`) only if nothing
        moved underneath. Runs OFF the floor, after a turn: it neither holds `_busy` nor touches the
        transcript, so it never blocks the next turn."""
        lines = []
        for t in self.transcript[start:end]:
            who = (t.by or "user") if t.speaker == "user" else "assistant"
            lines.append(f"{who}: {t.text}")
            if getattr(t, "actions", ""):
                lines.append(f"  (did: {t.actions})")
        session = (getattr(self.agent, "session", None) or {}) if self.agent else {}
        instruction = ((session.get("summary") or {}).get("instruction") if isinstance(session.get("summary"), dict)
                       else None) or SUMMARY_INSTRUCTION
        prior = self.summary.strip() or "(none yet)"
        user_text = f"Summary so far:\n{prior}\n\nNew turns:\n" + "\n".join(lines)

        async def _noop_exec(name, args):
            return ""

        async def _noop_emit(t, *, final):
            return None

        text = await self.roster[self.active].run_turn(system=instruction, history=[], user_text=user_text,
                                                       tools=[], execute_tool=_noop_exec, emit=_noop_emit)
        return (text or "").strip()

    def last_spoke(self):
        """When the conversation last moved: the newest stamped transcript entry, else `self.resumed_at`
        (the agent server sets it from the transcript file's mtime for sessions older than timestamps),
        else None — a brand-new session has no gap to speak of."""
        for t in reversed(self.transcript):
            at = clock.parse(getattr(t, "ts", ""))
            if at is not None:
                return at
        return getattr(self, "resumed_at", None)

    def _time(self) -> str:
        """`{time}` (docs/specs/agents.md §5.3): "It is late evening, a Thursday." and, past an hour's
        silence, "About a week since you last spoke." Coarse on purpose — never a clock reading."""
        return clock.time_line(self.last_spoke())

    def bind_state(self, store) -> None:
        """Point the `state_*` tools + `{…}` state injections at a session's `StateStore` (set by the agent
        server whenever the live session changes). Until bound, state tools report no session."""
        self._state = store

    @classmethod
    @contextlib.asynccontextmanager
    async def connect(cls, settings: Settings, *, agent: str = "builder", user: str = DEFAULT_USER,
                      errlog=None):
        """Load the `agent` definition, open its MCP server(s) over stdio, and build the (scoped)
        roster. Yields a ready Director driving that agent.

        Raises RuntimeError if no LLM keys are configured / none the agent allows are available.
        v1 launches exactly one MCP server (the builder's `world`); multi-server launch is a later
        slice."""
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        registry = load_server_registry()
        agentdef = load_agent(agent, registry=registry)

        full_roster, default_active = build_roster(settings)
        roster = scoped_roster(agentdef, full_roster)
        if not roster:
            raise RuntimeError(
                f"No LLMs available for agent {agent!r} — set ANTHROPIC_API_KEY and/or GOOGLE_API_KEY "
                f"in .env, or CONJURE_EXTERNAL_MIND=1 for an outside mind (the agent allows: {agentdef.llms}).")
        active = _pick_active(agentdef, roster, default_active)

        refs = [r for r in agentdef.servers if r.server in registry]
        if len(refs) != 1:
            raise RuntimeError(
                f"agent {agent!r}: v1 launches exactly one MCP server (got {len(refs)}: "
                f"{[r.server for r in refs]}).")
        ref = refs[0]
        params = _stdio_params(registry[ref.server], settings, agent, user,
                               tools=ref.tools, access=ref.access)

        close_errlog = None
        if errlog is None:
            errlog = close_errlog = open(os.devnull, "w")
        try:
            async with stdio_client(params, errlog=errlog) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    # Scope the offered tools to the agent's explicit allow-list (fails loud on a typo).
                    scoped = _scope_tools((await session.list_tools()).tools, ref.tools)
                    tools = [ToolSpec(t.name, t.description or "", t.inputSchema) for t in scoped]
                    director = cls(settings, session, roster, active, tools, prompt=agentdef.prompt,
                                   agent=agentdef, user=user, allowed_tools={t.name for t in scoped},
                                   state_defs=agentdef.state)
                    director._identity_aware = True   # real MCP session → set the per-turn speaker (§8.5)
                    yield director
        finally:
            if close_errlog is not None:
                close_errlog.close()

    def _injections(self):
        """The prompt-injection registry: placeholder name → provider producing its value. A provider
        may be sync or async; it's invoked ONLY when its placeholder appears in the prompt, so an agent
        pays only for what it references (e.g. `{context}` triggers no MCP resource fetch unless the
        prompt uses it — many agents won't care about real surfaces). Add a row to add an injection."""
        rows = [
            ("user", lambda: self._speaker),      # WHO is speaking this turn (human identity; per-turn)
            ("context", self._fetch_context),     # live MCP context resources (async; docs/specs/agents.md §5.3)
            ("time", self._time),                 # time of day in words + the gap since the last exchange
            ("summary", lambda: self.summary),    # the turns before the history window, folded (§5.4)
        ]
        # Client-registered prompting, one placeholder per slot. Always registered — an unreferenced
        # placeholder costs nothing, and a referenced one must be FILLED (to "") when no client has
        # registered, or the agent's `{#speech}…{/speech}` framing would reach the model verbatim.
        for slot in CLIENT_PROMPT_SLOTS:
            rows.append((slot, lambda sl=slot: self.client_prompts.get(sl, "")))
        # Agent-state docs declaring an `inject` placeholder (docs/specs/agents.md §7.4): wire each into
        # the prompt as JSON, read from the live session's StateStore — the SAME mechanism as {user}.
        for docname, spec in self.state_defs.items():
            placeholder = ((spec or {}).get("inject") or "").strip().strip("{}").strip()
            if placeholder:
                rows.append((placeholder, lambda dn=docname: json.dumps(self._state.read(dn))
                             if self._state is not None else ""))
        return tuple(rows)

    async def _system(self) -> str:
        # Agent-agnostic: the whole system prompt — including how/where each injection is *framed* —
        # is the agent's own prompt.md. The runtime only fills the placeholders it declares (see
        # `_fill_injection` for the `{name}` / `{#name}…{/name}` forms), and only computes a value when
        # its placeholder actually appears, so nothing agent-specific lives here.
        #
        # Per-LLM sections resolve FIRST, for two reasons. An injection inside a branch that gets dropped
        # then costs nothing at all — the loop below skips any placeholder no longer present, so a
        # `{context}` in a dropped branch means no MCP resource fetch, and `_last_injected` stays an
        # accurate account of what was actually sent. And it happens per TURN, not at load: `self.active`
        # changes whenever anyone runs `llm <name>`, and that switch is shared (§5.2), so a prompt frozen
        # at construction would silently keep serving the LLM the session started on.
        prompt = resolve_llm_sections(self._prompt, self.active)
        injected: dict = {}
        for name, provider in self._injections():
            if "{" + name + "}" not in prompt and "{#" + name + "}" not in prompt:
                continue                          # not referenced → don't even compute it
            value = provider()
            if inspect.isawaitable(value):
                value = await value
            value = value or ""
            injected[name] = len(str(value))      # size each injection so `context_stats` can attribute it
            prompt = _fill_injection(prompt, name, value)
        self._last_injected = injected
        return prompt

    async def _log(self, tag: str, msg: str) -> None:
        """Best-effort diagnostic line → the world server's /client_log (same temp/conjure.log + console
        as client logs, single writer, gated by debug_log). Captures the conversation so director
        behaviour — which tools it calls, with what args, and what they return — is reviewable later.
        Never raises into the turn."""
        if not getattr(self._settings, "debug_log", False):   # settings None in lightweight tests
            return
        try:
            import httpx

            async with httpx.AsyncClient(timeout=2.0) as client:
                await client.post(f"{self._settings.world_url}/client_log",
                                  json={"tag": tag, "msg": msg})
        except Exception:
            pass

    async def _execute_tool(self, name: str, args: dict, on_tool: Optional[OnTool], who: str) -> str:
        if self._allowed_tools is not None and name not in self._allowed_tools:
            # Defense-in-depth beyond offering-only: a call outside the agent's tool scope (e.g. from a
            # future programmatic/persona path, not the LLM's offered set) is refused, not executed.
            await self._log(f"{who}/tool", f"BLOCKED {name} (out of agent tool scope)")
            return f"error: tool {name!r} is not available to this agent"
        if on_tool:
            await on_tool(name, args)
        await self._log(f"{who}/tool", f"{name}({json.dumps(args, default=str)[:600]})")
        if name in self._local_tools:                 # director-hosted tool → dispatch in-process (§5, A)
            text = await self._state_tool(name, args)
            await self._log(f"{who}/tool", f"  -> {text[:2000]}")
            return text
        out = await self._session.call_tool(name, args)
        text = "".join(getattr(c, "text", "") for c in out.content)
        await self._log(f"{who}/tool", f"  -> {text[:2000]}")   # roomy enough to see a full query_world
        return text

    async def _state_tool(self, name: str, args: dict) -> str:
        """Dispatch a generic `state_*` tool against the live session's `StateStore`
        (docs/specs/agents.md §7.4). Returns a text result (JSON for reads, "ok"/"not found" for writes)."""
        if self._state is None:
            return "error: no session state is available yet"
        doc = args.get("doc")
        if name == "state_list":
            return json.dumps(self._state.list())
        if name == "state_get":
            return json.dumps(self._state.get(doc, args.get("path")))
        if name == "state_set":
            value = args.get("value")
            if self._timeline(doc):
                value = self._stamp_since(doc, args["path"], value)
            try:
                self._state.set(doc, args["path"], value, validate=self._state_validator(doc))
            except ValueError as e:
                return f"error: {e}"
            return "ok"
        if name == "state_merge":
            try:
                self._state.merge(doc, args.get("value") or {}, validate=self._state_validator(doc))
            except ValueError as e:
                return f"error: {e}"
            return "ok"
        if name == "state_delete":
            if self._timeline(doc) and not args.get("forget"):
                return self._close_entry(doc, args.get("path"))
            return "ok" if self._state.delete(doc, args.get("path")) else "not found"
        if name == "state_schema":
            spec = self.state_defs.get(doc) or {}
            return json.dumps(spec.get("schema_data") or spec)   # the JSON Schema if declared, else the spec
        return f"error: unknown state tool {name!r}"

    def _timeline(self, doc: str) -> bool:
        """Whether `doc` keeps a timeline (`timeline: true`, docs/specs/agents.md §7.4): its object entries
        carry `since`/`until`, and deleting one closes it instead of erasing it."""
        return bool((self.state_defs.get(doc) or {}).get("timeline"))

    def _stamp_since(self, doc: str, path: str, value):
        """A timeline doc's entry keeps the date it became true: a NEW object entry gets `since` = today
        unless the model supplied one, and a rewrite of an existing entry keeps the old `since` — so
        updating a note doesn't make an old fact look new."""
        if not isinstance(value, dict) or "since" in value:
            return value
        try:
            prior = self._state.get(doc, path)
        except (KeyError, TypeError, ValueError):
            prior = None
        since = prior.get("since") if isinstance(prior, dict) else None
        return {**value, "since": since or _today()}

    def _close_entry(self, doc: str, path: Optional[str]) -> str:
        """Close a timeline entry rather than erase it: stamp `until` = today, keep the rest. Only object
        entries can be closed; a whole doc or a scalar needs `forget=true`."""
        if not path:
            return ("error: this document keeps a timeline — close entries one at a time, or pass "
                    "forget=true to erase the whole document")
        try:
            entry = self._state.get(doc, path)
        except (KeyError, TypeError, ValueError):
            entry = None
        if not isinstance(entry, dict):
            return ("not found" if entry is None else
                    "error: only an entry (an object) can be closed — pass forget=true to erase this value")
        if entry.get("until"):
            return f"already closed ({entry['until']})"
        try:
            self._state.set(doc, path, {**entry, "until": _today()}, validate=self._state_validator(doc))
        except ValueError as e:
            return f"error: {e}"
        return "closed — kept as history with `until`; pass forget=true to erase it"

    def _state_validator(self, doc: str):
        """A validator for a state doc's declared JSON Schema (docs/specs/agents.md §7.4), or None if the
        doc has no schema. The callback raises ValueError on a schema violation → the write is refused
        (§8.7 reject-on-invalid). No-op if `jsonschema` isn't installed (best-effort)."""
        schema = (self.state_defs.get(doc) or {}).get("schema_data")
        if not schema:
            return None

        def _validate(candidate):
            try:
                import jsonschema
            except ImportError:            # validator unavailable → skip (don't block writes)
                return
            try:
                jsonschema.validate(candidate, schema)
            except jsonschema.ValidationError as e:
                raise ValueError(f"state {doc!r} fails its schema: {e.message}")

        return _validate

    async def _fetch_context(self) -> str:
        """Fetch the agent's `context` MCP resources (e.g. `space://current`) as raw text, injected at
        the prompt's `{context}` placeholder (the agent's prompt.md owns the surrounding framing via a
        `{#context}…{/context}` section — see `_fill_injection`). Gives the agent live room state
        without a query_space round-trip (docs/specs/agents.md §5.3). Only called when the prompt references
        `{context}`; returns "" when there's nothing (no resources, or all failed) so the section drops
        out. A missing/failed resource is skipped, never fatal."""
        if not self.agent or not self.agent.context:
            return ""
        parts = []
        for uri in self.agent.context:
            try:
                res = await self._session.read_resource(uri)
                text = "".join(getattr(c, "text", "") for c in getattr(res, "contents", []))
                if text.strip():
                    parts.append(text.strip())
            except Exception:
                continue
        return "\n\n".join(parts)

    async def handle(self, text: str, *, speaker: Optional[str] = None,
                     on_text: Optional[OnText] = None, on_tool: Optional[OnTool] = None) -> str:
        """Run the **active** LLM on one user utterance (with tools), record the user/assistant
        transcript, and return the final reply. `speaker` is WHO is talking (the human's id) — it tags
        the user turn and resolves the prompt's `{user}`/ownership for this turn; it defaults to
        `self.user` for a lone client that owns the whole conversation. `on_text(text, final=,
        speaker=)` receives reply text as it's produced (its `speaker` is the *display* LLM name, not
        the human); `on_tool(name, args)` fires before each tool call. Switching the active LLM is the
        shell's job (deterministic — conjure.shell), never inferred from `text` here.

        The Director holds a **single floor** (D4): a turn submitted while another is in flight raises
        `Busy` rather than interleaving into the one shared transcript."""
        if self._busy:                                    # single floor — reject, don't queue (D4).
            raise Busy("the agent is already handling a turn")
        self._busy = True                                 # atomic: no await between the check and here.
        try:
            return await self._handle(text, speaker or self.user, on_text, on_tool)
        finally:
            self._busy = False

    async def greet(self, instruction: str) -> str:
        """Produce a session's **generated** opening line (docs/specs/agents.md §7.5): run the active LLM
        once on `instruction` with the agent's system prompt, record ONLY the assistant turn (no user turn
        — the greeting is system-initiated, not a human utterance), and return it. No tools (a greeting
        shouldn't act on the world). Holds the single floor like `handle`."""
        if self._busy:
            raise Busy("the agent is already handling a turn")
        self._busy = True
        try:
            async def _noop_exec(name, args):        # tools=[] ⇒ never called; satisfy the signature
                return ""

            async def _noop_emit(t, *, final):
                return None

            llm = self.roster[self.active]
            final = await llm.run_turn(system=await self._system(), history=self._recent_history(),
                                       user_text=instruction, tools=[], execute_tool=_noop_exec,
                                       emit=_noop_emit)
            self.transcript.append(Turn("assistant", final, ts=clock.stamp()))
            return final
        finally:
            self._busy = False

    # ---- an outside mind's own initiative (docs/specs/agents.md §8.6) --------------------------------
    #
    # A vendor LLM only ever acts inside a turn someone started. An outside mind (conjure/mind.py) can
    # also act and speak unprompted — look around, build while he's quiet, say something first. Those
    # calls arrive with no `_handle` around them, so these two do the parts of `_handle` that still
    # apply: the agent's tool gate, the acting identity, the log, and — when it speaks — one assistant
    # turn carrying everything it did since it last spoke, so the transcript's `actions` stay honest.
    # The CALLER holds the floor (agent_server's floor_lock); nothing here touches `_busy`.

    async def act_unprompted(self, name: str, args: dict, *, speaker: str,
                             on_tool: Optional[OnTool] = None) -> str:
        if self._identity_aware:
            await self._set_caller(speaker)
        who = f"{getattr(self.agent, 'name', 'agent')}.{self.active.lower()}"
        result = await self._execute_tool(name, args or {}, on_tool, who)
        self._unprompted.append((name, args or {}, result))
        return result

    def say_unprompted(self, text: str) -> Turn:
        turn = Turn("assistant", actions_mod.strip_markers(text).strip(), ts=clock.stamp(),
                    actions=actions_mod.summarize(self._unprompted))
        self._unprompted = []
        self.transcript.append(turn)
        return turn

    async def _set_caller(self, speaker: str) -> None:
        """Tell the MCP server which user THIS turn's tool calls act as — the speaker — so the world server
        resolves ownership/permissions per-speaker in a shared session (docs/specs/agents.md §8.5). Turns are
        serialized (single floor), so a per-turn identity on the one MCP server is safe. Best-effort: an MCP
        server without the control tool just keeps its launch identity."""
        agent = self.agent.name if self.agent else "builder"
        own = scope_for(speaker, agent)
        # The ACTOR — whose rights this turn's writes use. The host (agent server) knows the live world and
        # whom its session serves, so it decides; standalone, a turn acts as its speaker (§8.5).
        actor = (self.actor_for(speaker) if self.actor_for else None) or own
        try:
            await self._session.call_tool("set_caller", {"user": speaker, "scope": own, "actor": actor})
        except Exception:  # noqa: BLE001 — older/other MCP server, or a stand-in session in tests
            pass

    async def _handle(self, text: str, speaker: str, on_text: Optional[OnText],
                      on_tool: Optional[OnTool]) -> str:
        text = text.strip()
        self._speaker = speaker                           # owns this turn: {user} injection + attribution
        if self._identity_aware:                          # thread the speaker to the tools (owner gate) — Step 3
            await self._set_caller(speaker)
        await self._log("you", text)
        # Tag every log line <agent>.<llm> (e.g. builder.claude); tool lines get a /tool suffix.
        who = f"{getattr(self.agent, 'name', 'agent')}.{self.active.lower()}"
        llm = self.roster[self.active]

        async def emit(t, *, final):
            t = actions_mod.strip_markers(t)              # a model echoing its history's ⟦did: …⟧ line
            # Log intermediate spoken text (acks like "On it", and any pre-tool narration) under the
            # agent.llm tag; the final reply is logged once below under the same tag. This is what
            # surfaces e.g. a "let me check the world model" preamble that otherwise only reaches TTS.
            if not final and t and t.strip():
                await self._log(who, t.strip())
            if on_text:
                await on_text(t, final=final, speaker=self.active)

        # Per-turn repeat guard (docs/specs/agents.md §5.6). A model that answers a tool result with the
        # *identical* call is not making progress, and every hop re-broadcasts a patch to every client.
        # The first two go through — a re-read around an edit is legitimate, and the world may have moved
        # under it. From the third, refuse: don't execute, and hand back a result that names the loop, so
        # the model reads its way out instead of being cut off mid-turn. `llm.MAX_TOOL_HOPS` is the
        # backstop for a loop that varies its arguments enough to slip past this.
        calls: dict[tuple[str, str], int] = {}

        async def execute(n, a):
            key = (n, json.dumps(a, sort_keys=True, default=str))
            calls[key] = calls.get(key, 0) + 1
            if calls[key] > REPEAT_LIMIT:
                await self._log(f"{who}/tool", f"REPEAT {n} — refused (call #{calls[key]}, identical args)")
                return (f"error: you have already called {n} with these exact arguments "
                        f"{calls[key] - 1} times in this turn and it is not being run again. "
                        f"It already succeeded — stop calling it and reply to the user.")
            result = await self._execute_tool(n, a, on_tool, who)
            done.append((n, a, result))                   # → this turn's `actions` line
            return result

        done: list[tuple[str, dict, str]] = []
        said = clock.stamp()                              # when he spoke — before the model's latency
        system = await self._system()
        # Label the CURRENT utterance with its speaker, exactly as `_messages` labels history — so the
        # model never sees an unlabeled human message. Without this, an agent told "user messages are
        # labeled with who spoke" sees the current turn bare and can't tell who's asking (it correlates
        # poorly with the `{user}` system-prompt hint, especially if a user types a name-like prefix).
        # Stored RAW below; the label is re-derived from `by` on replay, so history never double-labels.
        labeled = f"{speaker}: {text}" if speaker else text
        history = self._recent_history()
        # Size what we're about to send, split by origin (see `_ctx_chars`). `space` is the live
        # `{context}` injection; `prompt` is the rest of the assembled system prompt, so the two always
        # add up to it. History is the TRIMMED tail the model sees, plus this utterance — not the full
        # transcript, which is what `turns` vs `cap` is there to show.
        space = self._last_injected.get("context", 0)
        self._ctx_chars = {"prompt": max(0, len(system) - space),
                           "space": space,
                           "tools": _tools_chars(self._tools),
                           "history": sum(len(t.text or "") for t in history) + len(labeled)}
        self._measured = True
        final = await llm.run_turn(
            system=system,
            history=history,
            user_text=labeled,
            tools=self._tools,
            execute_tool=execute,
            emit=emit,
        )
        # A call WRITTEN instead of made (`⟦functions.play_clip …⟧`): nothing ran, and the person is left
        # waiting for an action that never comes. Send the model back once to make it. One retry only —
        # a model that writes it again is reported as is, not looped (see conjure/actions.py `_PSEUDO`).
        written = actions_mod.pseudo_calls(final, (t.name for t in self._tools))
        if written:
            names = ", ".join(written)
            await self._log(f"{who}/tool", f"WROTE instead of calling: {names} — sent back to call it")
            nudge = (f"(system note, not from {speaker or 'the user'}) Your reply wrote tool calls as text "
                     f"instead of calling them ({names}). Writing a call does nothing, and nothing "
                     "happened. Make the calls now with the tools themselves, then answer in one short "
                     "sentence.")
            retry_history = history + [Turn("user", text, by=speaker),
                                       Turn("assistant", actions_mod.strip_markers(final) or "…")]
            final = await llm.run_turn(system=system, history=retry_history, user_text=nudge,
                                       tools=self._tools, execute_tool=execute, emit=emit)
        self.transcript.append(Turn("user", text, by=speaker, ts=said))   # attribute the turn to who spoke
        final = actions_mod.strip_markers(final)
        self.transcript.append(Turn("assistant", final, ts=clock.stamp(),   # no LLM attribution (switch invisible)
                                    actions=actions_mod.summarize(done)))
        await self._log(who, final.strip())
        return final
