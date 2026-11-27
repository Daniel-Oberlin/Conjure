# Voice — backlog

Unfinished work and future directions for the voice front-end. What runs today is
[`docs/specs/voice.md`](../specs/voice.md); what has already been measured and ruled out is
[`docs/investigations/stt-accuracy.md`](../investigations/stt-accuracy.md).

**Read the investigation before proposing an STT change.** Several obvious-looking upgrades are already
eliminated by measurement.

---

## The problem this backlog is organised around

Transcription is *decent* and not better than decent. Words come back wrong often enough to notice, and
until recently we could not say whether that was the recognizer or the microphone.

The forcing constraint is **portability**. The MacBook's built-in microphone is the best input in the
house and it is not a usable answer: the target is a headset worn while walking around a room, so the
microphone will be a Bluetooth earbud, a Bluetooth speakerphone, or eventually the Quest itself.
Anything that only works while sitting at the laptop solves the wrong problem.

## Target use cases

Ordered by how much they constrain the design, not by when they arrive.

| # | Case | Input | Status |
|---|---|---|---|
| 1 | **Bluetooth earbuds** (AirPods Pro) while moving around the room | HFP voice path — band-limited, denoised in the earbud, unreachable DSP | today's primary |
| 2 | **Bluetooth speakerphone**, multi-mic, hands-free at desk or table | HFP voice path; device-side beamforming + AGC | today, secondary |
| 3 | **Built-in Mac microphone** | 48 kHz wideband, minimally processed | dev and **bench reference** only |
| 4 | **Quest audio streaming** — capture in the headset browser, stream to the host | WiFi, raw PCM over the page's own socket, wideband; browser DSP is *reachable* | **built** 2026-10-18 (spec §11); awaiting its first headset session |
| 5 | **2.4 GHz USB wireless microphone** (lav-style receiver) | USB audio class, wideband, light processing | untried; would satisfy portability without Bluetooth |

All five must keep working. Case 4 is the one worth designing toward rather than merely allowing,
because it is the only one where the input is likely to get *better* rather than worse — see below.

### Why case 4 is an upgrade, not another compromise

Quest capture never touches the Bluetooth voice path. It is wideband audio streamed digitally over
WiFi, and — unlike cases 1 and 2, where the noise suppression lives inside the earbud and cannot be
switched off — the browser's processing is reachable through capture constraints
(`echoCancellation`, `noiseSuppression`, `autoGainControl`). We can hand the recognizer raw wideband
audio and let the model do the denoising it was trained to do.

**The tension to resolve before building it:** if input moves to the Quest, output likely follows, and
Quest speakers are open-air. That requires real echo cancellation — the same class of processing we
would be switching off. Current thinking is *NR off, AEC on*, since AEC is far more surgical than
broadband noise suppression, but this is undecided and belongs in [`decisions.md`](../decisions.md)
when it is settled.

---

## Landed

**`base` → `small.en`.** Measured, not guessed: WER 8.3% → 2.5% on the bench corpus, at a cost of
roughly 0.9 s per utterance on CPU. The old value was the *multilingual* `base` while the pipeline was
passing `language=EN`, which constrains decoding without buying the English-only weights. Details and
the full table are in the investigation.

**Corpus capture — `--stt-corpus`.** Records clip + manifest + prefilled label to `temp/stt-corpus/`,
gated on the session being public, with a pair-wise purge. See spec §9 for the built behaviour; the
sections below are the parts still outstanding. Required one field on the agent server's `context`
event: `public`, so the **owner** can tell a session is private — privacy is otherwise enforced by
omission, which the owner never observes.

**Still to build: the scorer.** Walk the manifest, run N models over each clip, join to `truth.tsv`,
and print the condition table (models down, devices across). It should refuse to score any clip whose
`reviewed` is not set, rather than quietly counting a prefill as truth.

**`--agent` removed.** The flag was parsed, passed into `_run`, and never read, while `--help`
advertised it as selecting the agent. Voice is a thin client and the agent server owns which agent is
open, so the flag could not have been honoured without a `/scope/activate` on connect — and agent
switching already works by voice. Dropped rather than wired; the spec now records the absence and why.

---

## The capture-and-evaluate framework

**Capture is built** (`--stt-corpus`, `conjure/stt_corpus.py`, spec §9). **Scoring is not.** The design
below is retained because it is the contract the scorer has to honour — and because the reasoning
behind `reviewed`, the pairing rule and the tag choices is not recoverable from the code.

Everything downstream is still blocked on **collecting and labelling clips**: the synthetic bench
cannot separate `small.en` from `large-v3-turbo` — the difference is smaller than its sampling noise —
and it cannot represent a Bluetooth microphone at all.

### Where it lives, and how it is turned on

Everything goes under **`temp/stt-corpus/`** — `temp/` is already gitignored and already the home of
scratch dumps and `conjure.log`, so the corpus cannot ride along in a commit by accident.

Enabled by **`--stt-corpus`** on `conjure.voice`, off by default.

*On the flag name:* not `--capture-*`. "Capture" already means **space capture** throughout this
codebase (`spaces-geometry.md`, "the captured space"), and a voice flag borrowing it would read as
something to do with Room Setup. `--stt-corpus` says what the artifact is and what it is for.

### Layout: separate what the machine writes from what the human writes

```
temp/stt-corpus/
  clips/20260830-142305-118.wav     audio        — machine
  manifest.jsonl                    capture log  — machine, append-only, never hand-edited
  truth.tsv                         the labels   — HUMAN, the irreplaceable file
```

The split is the point, and it is the same precious/disposable distinction
[`config.md`](../specs/config.md) draws over the XDG roots. Audio can be re-recorded and hypotheses
recomputed; **the labelling labour cannot be regenerated.** Keeping truth in its own file means a
capture re-run, a new field, or a bug in the writer can never clobber it.

**Results live in neither.** Scoring N models over the corpus is *derived and regenerable* — produce
the table on demand. If eval output accumulates in the manifest, every run mutates the thing that is
supposed to hold still.

#### `manifest.jsonl` — one line per clip, machine-written

JSONL rather than CSV because it is written, not edited: transcripts are full of commas and quotes,
JSON escapes them without thought, and new fields appear as new keys without rewriting old rows.

Per clip: the id, the timestamp **as a field** (not only in the filename — otherwise every consumer
ends up parsing filenames, and that parsing becomes load-bearing), the live model and its hypothesis,
decode time, and segment metadata.

Ids are filename-safe and lexicographically chronological: `20260830-142305-118`. Not ISO with colons —
legal on macOS, painful in shells and URLs.

#### `truth.tsv` — three columns, hand-owned

`id`, `truth`, `reviewed`. **TSV, not CSV**: speech essentially never contains a tab, so there is no
quoting minefield and the file survives being edited in `vim` as well as in a spreadsheet — which CSV
does not, the first time a transcript contains `"Conjure, make a beagle."`

`truth` is **prefilled with the hypothesis**, so labelling is a scan-and-fix pass rather than
transcription.

**`reviewed` is not optional, and it is not bookkeeping.** With only two states, a row where
`truth == hypothesis` means either *verified correct* or *never looked at*, and nothing distinguishes
them afterwards. That fails in a specific, silent way:

- An unreviewed prefilled row scores its source model at **0% WER by construction.**
- Stop labelling halfway and the untouched tail scores as perfect — so the measurement does not just
  degrade, it **inverts**: whichever model wrote the prefill wins because you ran out of time.

In a spreadsheet the cost is near zero — scan a screenful, fix the wrong ones, select the block, fill
down. What it buys is that **partial labelling is safe**: stop anywhere and score honestly on what is
done.

### Condition tags: derive or auto-capture, never ask

A tag the user has to remember is a tag that silently mislabels a whole session.

- **Device** — auto-captured. PortAudio reports the input device name; it is the tag most likely to be
  wrong if left manual, since it changes whenever earbuds connect.
- **Utterance type** (short command vs long description) — **derived at scoring time** from duration
  and word count. Not a stored field.
- **Environment** — deliberately **not captured.** In practice it does not vary: same room, same
  conditions, the only difference being whether the AC is running. Not worth a workflow burden.

*Known limitation, recorded rather than solved:* AC state is therefore an **uncontrolled variable** in
the corpus. If a device comparison ever comes out close enough that ambient noise could explain it, that
is the confound to suspect first — the answer then is more clips, not a new field.

### Making labelling affordable

Beyond the prefill above:

- **Bootstrap from the best model** — draft the prefill with the largest model offline, no latency
  pressure. **Caveat that must be honoured:** a clip whose draft was accepted without listening scores
  *that model* unfairly well. Bootstrapped labels are fine for ranking other models and not fine for
  grading the model that wrote them. This is exactly what `reviewed` makes visible.
- **Label only disagreements** — run several models over every clip and hand-check only where they
  differ, typically 10–20% of clips. Where they all agree the answer is nearly always right.

### How much is needed

| Goal | Size |
|---|---|
| Confirm a large gap (e.g. `base` vs `small.en` — 10 errors vs 3) | ~50 clips |
| Separate `small.en` from `large-v3-turbo` (under one WER point) | **1,000–2,000 reference words**, ~150–300 short commands |

The second is a few sessions of ordinary use with `--stt-corpus` on. It is collected passively; there is
no sit-down-and-record step.

### What it buys

1. **Picks the model** on real audio instead of synthesized speech.
2. **Settles mic-versus-model** — because the device is recorded per clip, WER becomes a table (models
   down, devices across). Reading down a column gives the value of a bigger model; reading across a row
   gives the cost of a worse microphone. No other artifact answers this.
3. **Diagnoses fragmentation for free** — one WAV per VAD segment means clips that end mid-sentence are
   directly visible. The `stop_secs` 0.6 / turn-timeout 0.8 gap (spec §3) needs no separate
   instrumentation.
4. **Becomes a regression suite** — the durable payoff. Every later change is scored against the same
   audio. Without it, every tuning decision after this one is recency bias.

### Metrics: WER is the diagnostic, not the headline

WER weights every word equally, so it scores a dropped "the" like a mis-heard "beagle". Two metrics fit
this system better:

- **Keyword error rate** over the vocabulary that actually matters — the wake word, object nouns, agent
  names, space names.
- **Command success rate** — did the utterance produce the right action? This is what correlates with
  the experience of using the system. A transcript can be 90% accurate and fail the command, or sloppy
  and work fine, because the Director is an LLM and absorbs a lot of slop. It is also *cheaper to
  label*: one keystroke versus a transcription.

Track command success as the headline; consult WER when it drops.

### Capture must be governed

This records the user's voice, continuously, at home — including everything said to private agents.
Non-negotiable properties, because an ungoverned local recording is not obviously better than the cloud
STT that was rejected on privacy grounds:

- **Off by default**, behind `--stt-corpus`. Not leavable-on by accident, and **say so at startup** —
  a recorder you forgot you enabled is the failure mode that matters.
- **Under `temp/`**, which is gitignored — so it cannot be committed by accident.
- **Disabled for private sessions** by default. That is the material least likely to be wanted on disk,
  and it is also the least useful for the corpus: the point is command vocabulary.
- A retention story and a **one-command purge** — see below for what it may and may not drop.

### Purge: the clip and its label are one unit

**A label without its audio is worthless.** You cannot run a model against a transcript, so a truth row
whose WAV is gone contributes nothing to any future measurement — it is a list of sentences someone once
said. Purge therefore operates on **pairs**: dropping a clip drops its truth row, and a row whose clip
has vanished is a defect the scorer should report, not a record to preserve.

Which half is actually irreplaceable, stated correctly: **the audio.** Labels can be regenerated from
audio — tediously, but they can. Audio cannot be regenerated from labels at all. The labelling *effort*
is expensive; the labelling *artifact* is derivable. The recording is neither.

So the useful asymmetry is not audio-versus-labels, it is **labelled-versus-unlabelled**:

- **Unreviewed clips are cheap and plentiful.** Capture outruns labelling by a wide margin, and they are
  what fills the disk. They are also fully replaceable — the next session produces more.
- **Reviewed clips are the expensive artifact**, and expensive precisely *because* the pair is intact.

Default purge should therefore drop **everything not marked `reviewed`**, which is both the space win
and the safe operation. Removing a reviewed pair should take an explicit confirmation — that is the one
that destroys work.

The separate `truth.tsv` still earns its place: it keeps hand-written data out of a machine-written,
append-only file, so a capture re-run or a bug in the writer cannot corrupt labels. That was always the
argument for the split. It was never an argument for the two halves having independent lifetimes.

---

## MLX: the only route to turbo-class quality

`large-v3-turbo` is the accuracy target and measured **0.9× realtime on CPU** — transcription taking
longer than the speech did. Unusable. The cause is visible in every model-load log line: CTranslate2 has
no Metal backend, models ship float16, and the weights are upconverted to float32 on CPU cores while the
GPU idles.

MLX runs the same model on the GPU in its native precision. Pipecat already ships
`WhisperSTTServiceMLX` (`pipecat/services/whisper/stt.py`) with `LARGE_V3_TURBO` in its model enum, and
`mlx-whisper` resolves to five packages with no conflicts in the current venv.

**Open question, and it is a latency question, not an accuracy one:** does turbo-on-GPU fit the
interactive budget? That measurement does not need a corpus and could be done now. Prefer fp16 turbo
over the Q4 quantization — quantization loss lands hardest on exactly the degraded audio these use cases
are made of.

Doing this would also make [`providers.md`](../providers.md)'s existing "MLX / faster-whisper" claim
true; today it describes an intention the code never picked up.

## The transport seam

`voice.py` hardcodes `LocalAudioTransport` and `WhisperSTTService`. Neither is swappable, and
`Settings.stt` / `CONJURE_STT` is declared in [`config.md`](../specs/config.md) and read by
`doctor.py` but **never consulted by `voice.py`** — a seam declared in one file and ignored in another.

**Both engine seams are built** (2026-10-18): `CONJURE_TTS` picks a speech profile in `conjure/tts.py`
and `CONJURE_STT` a hearing profile in `conjure/stt.py`, independently. Grok is the second real
implementation on each side — which is what made the seams' shape honest (spec §4, §5): a profile that
builds the service, states what it needs, and says what it can do. **Whisper vs MLX is now a profile
row**, not an edit. Two things the STT seam left open:

- **Grok STT accuracy is unmeasured.** A cloud streaming recognizer has to beat `small.en` on the
  Bluetooth corpus, not on a demo; read the investigation before calling it better. Which needs —
- **Remove the post-release silence when push-to-talk goes.** Daniel wants to drop the stick soon
  (open mic / VAD-driven turns). The 1 s of digital zeros `voice-link.js` sends after `talk` is released
  (`RELEASE_MS`, spec §11) exists only because PTT *stops* the audio, and the recognizers need to hear
  silence to end a sentence. With an always-streaming mic they hear the room's real silence, so the
  padding — and `silenceUntil` with it — should be deleted in the same change that retires PTT, not
  left as dead weight. (In `open` mode today it already fires only once, on leaving AR.)
- **The Grok de-duplication assumes xAI's current close.** `Utterance.close` (spec §4) expects the
  `speech_final` text to be the whole utterance, and treats a close that doesn't start with the words
  already sent as a *revision* and drops it. That reading is inferred from the live events — xAI
  documents no sequence, and pipecat's service reads the flags Deepgram's way, where the close carries
  only the last chunk. If xAI ever moves to that shape, the last chunk of every sentence would be
  dropped **silently**. The hardening is small: a close whose first words don't match the first words
  sent is a new chunk, not a revision — pass it through. Worth doing before relying on Grok STT
  unattended; a pipecat upgrade that fixes the doubling upstream would also need this re-checked.
- **The corpus tap is Whisper-only.** `--stt-corpus` records the WAV a segmented recognizer decoded;
  a streaming engine decodes no WAV, so the tap is refused up front rather than recording nothing.
  Scoring Grok against the corpus therefore means the scorer running clips through the REST
  `POST /v1/stt`, which is also the shape the scorer wants for every other candidate.

**The transport seam is built too** (2026-10-18, `conjure/transport.py`): `local` and `websocket`
profiles, the second one serving a headset's page through the world server's `/audio` relay (spec §11).
The host end was exercised end to end with a browser stand-in; what is still owed is the headset:

- ~~**Spike 1**~~ — ran 2026-10-26 (spec §11): in AR with AEC on, the reply reaches the mic ~5 dB over
  the floor. Voice barge-in is built on it. Still owed: **tune `BARGE_DB` from real replies** — each one
  logs `reply heard at the mic: loudest frame …`; a reply that interrupts itself, or speech that doesn't,
  is the signal to move it.
- **An interrupted reply should be remembered as heard** (discussed 2026-10-27). Today the history is
  wrong both ways. The model writes a reply in a second or two and speaking it takes far longer, so a
  barge-in usually lands after the turn has finished: `interrupt` cancels nothing and the *whole* reply
  stays in the transcript, as if the user heard it all. And a barge-in that does land mid-turn cancels
  `Director._handle` before it appends anything — the user's utterance and the partial reply both
  vanish (any tool effects remain). The design:
  1. **What was heard** — the voice server knows it: pipecat's output transport releases `TTSTextFrame`s
     in step with their audio (sentence-level for Grok HTTP TTS and Kokoro), so at the interrupt the
     sentences already started are known; within the current one, estimate the word from how far its
     audio had played. Mapping back to the stored reply must align by words and skip speech tags
     (`[whisper]`, `<laugh>` — spoken text ≠ stored text, decision #32).
  2. **`interrupt` carries it** — `{type:"interrupt", heard:"…"}` to the agent server.
  3. **The agent server rewrites the record** — a finished turn: truncate the last assistant turn to
     the heard text plus a marker (`… move the table over to the — [cut off]`); a turn still running:
     keep the user turn and save the heard partial the same way, instead of dropping both. The
     persisted transcript too, not only the model's view.
  Leanings, not yet decided: keep the marker (the model then knows it was cut off and doesn't assume
  the rest was heard); the CLI prints a `— cut off after "…"` line rather than silently diverging from
  what it displayed; in a shared session the truncation still applies (the record follows what was
  said aloud).
- **Render-loop cost** of the two worklets and the socket — `--debug-jitter` with the link up.
- ~~**Push-to-talk on a real controller**~~ — works on the Quest (2026-10-20, after the `this.play`
  fix). Still open: a **hand gesture** for `talk` — `poke` is the free vocabulary — now mostly for
  interrupting, since `open` mode needs no press to talk.
- **Before the third headset:** one Whisper model shared across pipelines; a speech cache keyed on
  `(engine, voice, text)` so a reply is synthesised once.
- **Opus over the socket** (WebCodecs `AudioEncoder`, Chromium ≥ 94) when a headset sits behind a
  tunnel; **WebRTC** (`SmallWebRTCTransport`) as the third profile for a remote participant.

Cheaper than it first appeared: pipecat already ships `SmallWebRTCTransport`, an **`aiortc`-based,
self-hosted** WebRTC peer. The Quest browser is one end, the host is the other, and no cloud service is
in the path — which is what makes it compatible with the local-only constraint. `aiortc` is not
currently installed.

If the seam is built, design it against **two real implementations**. A seam designed around one real
client and one imagined client is usually wrong for the imagined one.

## Latency

Measured in [`docs/investigations/voice-latency.md`](../investigations/voice-latency.md) (2026-11-27):
STT ≈ 1.0 s after he stops, TTS ≈ 0.25 s to first audio, and the model is everything else — 6.4 s for
`grok-4` (the companion's), ≈ 1.1 s for a non-reasoning model.

- **Companion on a non-reasoning model.** `CONJURE_XAI_DIRECTOR_MODEL=grok-4.20-0309-non-reasoning`
  saves ~5 s a turn. Gate on one real evening: tool calls, memory writes, no repeat loops. If the
  builder needs the reasoning model, the knob wants to become per agent rather than global.
- **Streaming adapters.** `ClaudeLLM.run_turn` and `_OpenAICompatibleLLM.run_turn` call the blocking
  `create()`, so the first word waits for the whole hop. Stream, and `emit` each completed sentence
  (the voice client already speaks each event as its own utterance). Two traps: a wrapping tag
  (`<whisper>…</whisper>`) that spans the sentence boundary must not be split, and `strip_markers` must
  run on partial text without eating a sentence that merely contains `⟦`. Worth ~0.5 s on fast models,
  ~3 s on Sonnet.
- **Endpointing.** The xAI STT default waits ~400 ms of silence; ~250 ms might be safe. Test with real
  speech only — a synthetic clip has no mid-thought pauses.

## Smaller open items

- **Decoder vocabulary.** `faster_whisper.transcribe` accepts `initial_prompt` and `hotwords`; pipecat's
  call site passes neither. A **static** list of the application's own vocabulary — "conjure",
  "skybox", "billboard", "annotations" — would bias the decoder toward words it has weak priors for.
  `DEFAULT_WAKE_WORDS` (eight spellings of one word, amended by observation) is the hand-maintained
  downstream patch for exactly this. Requires subclassing, since the parameter is not exposed.
  *Scope note:* this is a fixed decoder prior, distinct from the runtime scene-graph repair rejected in
  the investigation.
- **Double VAD.** `faster_whisper.transcribe` defaults to `vad_filter=True`, so audio already accepted
  by pipecat's Silero is trimmed by a *second* Silero pass at different parameters. Interacts badly with
  a quiet microphone. Unmeasured.
- **Input device is unpinned.** `input_device_index=None` follows the system default, and virtual
  devices (NoMachine, Teams) are present on the dev machine. If one became the default input, quality
  would degrade silently with no message anywhere. At minimum, name the chosen device at startup.
- **A provider error is read aloud verbatim.** The agent server sends a failed turn as the notice
  `error: <exception>`, and voice speaks every notice — on 2026-11-03 an Anthropic 400 ("Your credit
  balance is too low…", JSON and all) took ~20 s to say. Voice should say one short line naming the
  cause ("The AI service refused the request: out of credit — the log has the detail") and leave the
  raw text to `diag`. Recognise the common provider failures (credit, auth, rate limit, overloaded) and
  fall back to "that request failed" for the rest. The CLI keeps the full text.
- **Barge-in on the host** (`--serve` with the Mac's own mic) — still blocked on echo cancellation;
  see spec §6. The headset has it, by press and by voice (spec §11).

## Related

- [`docs/investigations/stt-accuracy.md`](../investigations/stt-accuracy.md) — **read first.**
- [`docs/providers.md`](../providers.md) — STT/TTS options per slot.
- [`docs/specs/config.md`](../specs/config.md) — where `CONJURE_STT` and the wake-word lists live.
