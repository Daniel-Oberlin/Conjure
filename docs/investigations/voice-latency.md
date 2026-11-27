# Voice latency — how long from "he stops talking" to "she starts"

A measurement of the cascaded voice chain (STT → LLM → TTS), taken to answer *"if we keep Grok's
streaming voice, can Claude be the mind behind it?"* — and, on the way, it found the companion waiting
~6 s per turn on a reasoning model.

Pipeline: [`docs/specs/voice.md`](../specs/voice.md). Open work: [`docs/backlogs/voice.md`](../backlogs/voice.md)
§ Latency. Harness: [`scripts/voice_latency.py`](../../scripts/voice_latency.py).

**Status (2026-11-27):** one measurement, nothing shipped. The fix list is in §5.

---

## 1. Symptom

No complaint prompted it — the question was architectural (can a non-Grok model drive Grok's voice?).
The answer is yes, and it is already how Conjure works: hearing and speaking are separate services
(`conjure/stt.py`, `conjure/tts.py`) and the model between them is whatever the agent runs on. The
**speech-tag vocabulary travels with the voice client** (`register` → `{speech}` injection), so Claude
writes `[laugh]` / `<whisper>` exactly as Grok does.

What the measurement turned up instead is a latency problem nobody had named: the companion's turns
cost ~7–8 s end to end.

## 2. Experiments and what each proved

Setup: vendors called directly from `scripts/voice_latency.py` (no Conjure server involved); the real
companion prompt with placeholders stubbed (~13.3k chars) plus a three-turn history; **no tool
schemas** — so real turns are somewhat slower to prefill; Claude with prompt caching as the adapter
sends it, warmed once. Three runs per cell, medians reported.

### 2.1 Hearing and speaking (Grok, independent of the model)

| Stage | Median | Note |
|---|---|---|
| STT: end of speech → final transcript (`speech_final`) | **1.04 s** | a TTS-generated utterance streamed in real time, then silence. ~0.4 s of it is the server's default endpointing (silence before it decides you've stopped); the clip's own trailing silence inflates it slightly |
| TTS: request → first audio byte | **0.25 s** | the same for a 4-word and a 13-word line; the HTTP body streams |

### 2.2 The model — as Conjure calls it today vs streamed

"Today" = `run_turn`'s non-streaming `create()`: nothing is spoken until the whole hop is back.
"Streamed" = time to the end of the first sentence, which is when a sentence-chunked TTS could start.

| Model | Today (whole reply) | Streamed: first token / first sentence | End to end today (+STT +TTS) |
|---|---|---|---|
| **grok-4** — the companion's model (`llms: ["Grok", …]`, `xai_director_model` default) | **6.4 s** | 6.2 / 6.2 s | **≈ 7.7 s** |
| grok-4.20-0309-non-reasoning | 1.1 s | 0.6 / 0.6 s | ≈ 2.4 s |
| grok-4.7 | 17 s | 19 / 19 s | ≈ 18 s |
| claude-sonnet-4-6 — the Claude default (`llm_model`) | 4.6 s | 1.4 / 1.4 s | ≈ 5.9 s |
| claude-sonnet-5-5 | 4.1 s | 2.6 / 2.8 s | ≈ 5.4 s |
| claude-haiku-5-5 | 1.1 s | 0.4 / 0.5 s | ≈ 2.4 s |

What each row proved:

- **The companion's wait is the model, not the voice.** `grok-4` reasons silently before its first
  token, so streaming buys nothing — there is no text to stream for six seconds. The newer reasoning
  Groks are worse (grok-4.7: 17–19 s).
- **Non-reasoning models are conversational.** Grok 4.20 non-reasoning and Haiku 5.5 both land at
  ≈ 2.4 s today, ≈ 1.8–1.9 s if streamed. Replies from both stayed in character and used tags; one Grok
  sample wrote `[soft]` for the wrapping tag `<soft>…</soft>` (the stripper leaves an unknown inline tag
  alone, so the engine would hear it literally — worth watching).
- **Not streaming costs most on Sonnet** (~3 s). Neither `ClaudeLLM` nor `_OpenAICompatibleLLM` streams.
- **The floor after that is STT** (~1 s), of which endpointing is the tunable part.

## 3. Tried and rejected

- **Grok's speech-to-speech voice agent as the voice for Claude.** In a realtime voice agent the model
  that thinks *is* Grok; the only way to put Claude behind it is a tool call per turn, which pays
  latency twice and leaves Grok choosing the words. Rejected on reasoning, not measured. Would change
  if a vendor's realtime voice accepted an external text model as its brain.
- **A reasoning model for live talk.** grok-4 / grok-4.7 measured above. Reasoning is worth it for
  planning and building off the floor (jobs), not for a spoken reply. Retry only if a vendor exposes a
  reasoning budget that can be set near zero per request.

## 4. Remaining theories

- **Tool schemas move the numbers.** Prefill grows with the companion's tool list; Claude caches it,
  Grok caches best-effort. Likely small (hundreds of ms); measure by passing the real `ToolSpec`s.
- **Non-reasoning models are worse at tools.** Plausible — Grok already had a repeat-loop history
  (`docs/backlogs/agents.md`). Test with a real evening before relying on it.
- **Endpointing can drop to ~250 ms** without cutting him off mid-thought. Untested; needs real speech,
  not a TTS clip.

## 5. Fixes (none shipped yet)

In order of value per effort — tracked in [`docs/backlogs/voice.md`](../backlogs/voice.md) § Latency:

1. **Put the companion on a non-reasoning model** — `CONJURE_XAI_DIRECTOR_MODEL=grok-4.20-0309-non-reasoning`
   (one `.env` line, ~5 s/turn). Gate: a real session confirming tool calls and memory writes still work.
2. **Stream the adapters** and emit by sentence (~0.5 s on fast models, ~3 s on Sonnet). Care needed:
   a wrapping tag spanning a sentence boundary, and `⟦did:⟧` stripping on partial text.
3. **Tune STT endpointing** last.

Re-run `scripts/voice_latency.py` after each and update §2.
