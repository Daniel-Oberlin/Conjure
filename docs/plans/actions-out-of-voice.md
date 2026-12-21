# Plan — what a turn did, told in the user's voice, not the model's

**Status:** design only, nothing built. · **Opened:** 2026-12-21 · **Blocked on:** the open decisions in §7.

**This file is temporary.** Once built, the rule goes to [`specs/agents.md`](../specs/agents.md) ("What a turn
did — `actions`", §7.3 area), which this plan changes. The two larger options this one was chosen over are
in [`backlogs/agents.md`](../backlogs/agents.md) ("Past tool calls replayed as real tool calls" and "The
builder on Claude").

---

## 0. Why

On the first splat-avatar headset run (2026-12-21) the builder, on **gpt-4.1**, three times answered with
a tool call WRITTEN in its reply instead of making it:

    ⟦functions.play_clip id=ent_asset_1b688e, clip=bride_1_action⟧
    ⟦multi_tool_use.parallel tool_uses=[{recipient_name:"functions.show_annotations", …}, …]⟧

Nothing ran, the turn ended, and the bracketed text was shown in the room. That is OpenAI's internal
call syntax leaking. But the brackets it wrapped it in are OURS. Every assistant turn in the history
the model is sent ends with the actions it took, in the model's own voice:

    assistant: "Here's Kaylee 3 added to the room.\n⟦did: place_cached_asset(size_m=1.71)⟧"

So the model is shown, turn after turn, that its own replies contain bracketed calls, and it copies
the pattern. `actions.strip_markers` was added to clean up the copies (§7.3: "the guard against
imitation"). It treats the symptom: it removes the copy after the fact, and only the `⟦did:` form.

A retry that detected leaked calls and re-prompted the model was built and then removed the same day
(`7196ddb`). It patched one provider's misbehaviour in the director. This plan removes the cause
instead: the model never sees its own past replies carrying actions.

## 1. What must not change

- **The model still knows what it did.** That's why `actions` exists (§7.3): "There. Better?" says
  nothing about the candles. Dropping the line would bring that problem back.
- **The transcript is untouched.** `Turn.actions` is stored separately from `Turn.text` already
  (`transcript.jsonl`, backlog replay to clients). This is a change to how history is *rendered for the
  model*, in one place (`llm._messages`), and to nothing stored. There is no migration.
- **No LLM identity, speaker labels as today.** User turns stay `daniel: …`, assistant turns stay
  unattributed (architecture §7a).
- **Same for every provider.** Anthropic, OpenAI (and Grok/local through it) and Gemini all render
  history through `_messages`. The fix stays provider-neutral text.
- **A history with no actions renders byte-for-byte as today**, so prompt caching and every existing
  history test keep their exact outputs.

## 2. The rule

An assistant turn renders as **its words only**. Its `actions` line moves to the start of the **next
user message** the model receives, as a note from Conjure rather than from anyone in the room:

    user:      daniel: put some candles on the table
    assistant: There. Better?
    user:      (Conjure: your last reply ran place_asset(query=candle, count=6))
               daniel: make them taller

"Next user message" means the next user turn in the history, or the **current utterance** when the
history ends on that assistant turn. The current utterance is the common case: the actions of the reply
just given ride on what the person says next.

**Several assistant turns in a row** (an unprompted line from an outside mind, §8.6; a greeting aside):
each one's actions get their own line, in order, all in front of the next user message:

    (Conjure: a reply before ran style_surface(surface=walls, color=deep red))
    (Conjure: your last reply ran set_environment(light=dim))
    daniel: …

**Several user turns in a row** (two people talking): the note goes on the first one only.

## 3. The code

1. **One function renders the whole conversation.** `llm._conversation(history, user_text) ->
   list[(role, text)]` replaces `_messages(history)` plus the `append(user_text)` that each provider
   repeats. It must take the current utterance, because that is where the last reply's actions go. The
   three call sites switch to it (Anthropic `run_turn` ~l.222, Gemini ~l.302, OpenAI-compatible ~l.396).
   `_messages` either goes or becomes a thin wrapper; see §7.4.
2. **`actions.render` is replaced** by `actions.note(line)`, which formats one `(Conjure: …)` line.
   `OPEN`/`CLOSE` and the `⟦did: ` marker go.
3. **`strip_markers` goes**, with its three call sites in the director (streamed chunks, the stored
   final, `say_unprompted`) and the one in `speech.for_speech`. Once the marker is never shown to a model,
   it guards against nothing. Any reply already stored carries no marker: `actions` was always a separate
   field, and the copies were stripped before storing.
4. **The prompts say what the note is.** `agents/builder/prompt.md` and `agents/outdoor/prompt.md`
   already explain speaker labels ("Earlier user messages are labeled with who spoke them…", l.67). One
   sentence goes beside it: a line starting `(Conjure:` is the system reporting what your previous reply
   did; nobody in the room said it, and you never write one yourself. `agents/claude` (the outside mind)
   reads history through `look`, not `_messages`, and is unaffected. Check that while building.
5. **The summarizer is unaffected.** It already renders actions its own way, `(did: …)` in its own
   prompt (`director.py` ~l.308), and never through `_messages`.

## 4. Tests

The rendering rules are pure functions, so all of this is unit-testable without a model:

- a reply's actions appear on the NEXT user message, not on the reply (`tests/test_actions_summary.py`:
  the two assertions that pin `⟦did:` on the assistant text, l.52 and l.76, are rewritten);
- the last reply's actions go on the current utterance;
- consecutive replies give one line each, in order; consecutive user turns carry the note once;
- a history with no actions is unchanged byte for byte (the existing `tests/test_llm.py` `_messages`
  cases, carried over to `_conversation`);
- each provider's message list is built through `_conversation` (one test per provider stub, as
  `test_a_cached_turn_still_sends_the_same_tools_and_messages` does today);
- the speaker label still comes right before the person's words, with the note on its own line above it.

## 5. Did it work

The leak is a model behaviour, so the test is a live one. Count, per session, the builder replies that
contain `⟦` or `functions.` in `temp/conjure.log` (`[builder.chat]` lines):

- **before:** this morning's session had 3 in about 15 turns on gpt-4.1;
- **after:** run the same kind of session (place a figure, list and play clips, toggle labels and
  edges, which are the parallel calls) and count again.

If it still leaks with no brackets in history to copy, the next step is not a cleverer catch. It's
option 2 or 3 in the backlog. Either way, also check two side effects:

- **Does the model still use its actions?** Ask "what did you just do?" and "undo that" after a
  multi-tool turn.
- **Does it now echo the `(Conjure: …)` line?** It shouldn't: it's in the user's role. If it does,
  that's a reason to change the wording (§7.1), not to strip it.

## 6. Order

1. `_conversation` + `actions.note`, with the tests in §4, the provider call sites switched over, and the
   marker and `strip_markers` removed. One commit.
2. The prompt sentence (§3.4).
3. Spec: rewrite the `actions` paragraph in `specs/agents.md` §7.3, which currently describes the marker
   as "the guard against imitation", and update the `⟦did: …⟧` mention in `plans/companion.md` §5 (Phase 3,
   l.217), which describes the marker as current.
4. A live session on gpt-4.1 to measure (§5). Record the counts in the spec or the backlog.

## 7. Open decisions

1. **The wording.** `(Conjure: your last reply ran …)` is a proposal. It must read as the system, never
   as a person or as the model's own voice. It must not use `[…]`, which some TTS engines read as a
   speech tag; that matters less here, since this is input, but it's cheap to avoid. Alternatives:
   `(system: …)`, or a plain sentence with no brackets ("Your last reply ran …").
2. **The call notation inside the note.** It keeps the summary format, `place_asset(query=candle)`.
   That's compact, and it's in the user's voice now, so it no longer models the assistant writing
   calls. A prose rendering ("placed 6 candles") would need per-tool phrasing, which `actions` was
   designed to avoid (mechanical, no per-tool code).
3. **Removing `strip_markers` in the same change, or one release later.** This plan removes it in step
   1: nothing will show the marker any more, and keeping a guard against a pattern nobody is shown is
   the kind of leftover the retry was. The case for waiting is only to see the counts in §5 first.
4. **Keep `_messages` as a wrapper?** It's used by tests (`test_llm.py`, `test_director.py`) and nothing
   else. Removing it is cleaner; keeping it is a smaller diff.

## 8. Out of scope

- **Replaying past calls as real tool calls** (provider-native `tool_calls` / `tool_use` blocks with
  their results): backlog, option 2.
- **Changing the builder's model:** backlog, option 3.
- **Any detection of leaked call syntax in replies.** Deliberately not coming back (`7196ddb`).
