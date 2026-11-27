"""Voice-chain latency (docs/investigations/voice-latency.md): STT end-of-speech -> final, LLM as Conjure calls it
today (whole reply) and streamed (first sentence), TTS first audio.

Run:  set -a; source .env; set +a; .venv/bin/python scripts/voice_latency.py

Talks to the vendors directly; touches no Conjure server. Reads the companion prompt from the private
config repo (~/.config/conjure) as a realistic system prompt; its reply samples go
to the results file, which defaults OUTSIDE the repo (the system temp dir) because this repo is public.
Keys come from the environment, never printed."""
import asyncio, json, os, re, statistics, sys, time
from pathlib import Path
from urllib.parse import urlencode

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conjure.tts import _grok_prompt  # noqa: E402

XAI = os.environ["XAI_API_KEY"]
ANT = os.environ["ANTHROPIC_API_KEY"]
N = 3
import tempfile  # noqa: E402
OUT = Path(os.environ.get("VOICE_LATENCY_OUT", Path(tempfile.gettempdir()) / "voice_latency.json"))

# ---- a realistic companion request -------------------------------------------------------------
raw = Path("~/.config/conjure/agents/companion/prompt.md").expanduser().read_text()
raw = re.sub(r"\{#llm\}.*?\{/llm\}", "", raw, flags=re.S)
raw = raw.replace("{speech}", _grok_prompt())
raw = re.sub(r"\{#(speech|summary|context)\}|\{/(speech|summary|context)\}", "", raw)
fill = {"user": "daniel", "profile": '{"likes": {"slow-build": {"note": "take your time", "heat": 4}}}',
        "relationship": '{"familiarity": "a few weeks in, easy with each other"}',
        "self": '{"interests": {"old-maps": {"note": "collects antique sea charts"}}}',
        "scene": "{}", "summary": "", "time": "It is late evening, a Thursday. About a day since you last spoke.",
        "context": "Room: bedroom, 4.1 x 3.6 m, 3 walls, 1 bed, lights dim."}
SYSTEM = re.sub(r"\{(\w+)\}", lambda m: fill.get(m.group(1), m.group(0)), raw)
HISTORY = [("user", "Hey."), ("assistant", "There you are. [giggle] I was starting to think you'd forgotten me."),
           ("user", "Never. Long day though.")]
USER = "Hey, I'm back. What have you been thinking about while I was gone?"
SENT_END = re.compile(r"[.!?…](\s|$)")


def first_sentence_at(text):
    return SENT_END.search(text)


async def claude(model, stream):
    import anthropic
    c = anthropic.AsyncAnthropic(api_key=ANT)
    msgs = [{"role": r, "content": t} for r, t in HISTORY] + [{"role": "user", "content": USER}]
    kw = dict(model=model, max_tokens=400, messages=msgs,
              system=[{"type": "text", "text": SYSTEM, "cache_control": {"type": "ephemeral"}}])
    t0 = time.perf_counter()
    if not stream:
        r = await c.messages.create(**kw)
        return {"total": time.perf_counter() - t0, "text": "".join(b.text for b in r.content if b.type == "text")}
    ttft = sent = None
    buf = ""
    async with c.messages.stream(**kw) as s:
        async for d in s.text_stream:
            now = time.perf_counter() - t0
            if ttft is None and d:
                ttft = now
            buf += d
            if sent is None and first_sentence_at(buf):
                sent = now
    return {"ttft": ttft, "sentence": sent or time.perf_counter() - t0, "total": time.perf_counter() - t0, "text": buf}


async def grok(model, stream):
    from openai import AsyncOpenAI
    c = AsyncOpenAI(api_key=XAI, base_url="https://api.x.ai/v1")
    msgs = [{"role": "system", "content": SYSTEM}] + [{"role": r, "content": t} for r, t in HISTORY] + \
           [{"role": "user", "content": USER}]
    t0 = time.perf_counter()
    if not stream:
        r = await c.chat.completions.create(model=model, messages=msgs, max_tokens=400)
        return {"total": time.perf_counter() - t0, "text": r.choices[0].message.content or ""}
    ttft = sent = None
    buf = ""
    s = await c.chat.completions.create(model=model, messages=msgs, max_tokens=400, stream=True)
    async for ch in s:
        d = ch.choices[0].delta.content if ch.choices else None
        if not d:
            continue
        now = time.perf_counter() - t0
        if ttft is None:
            ttft = now
        buf += d
        if sent is None and first_sentence_at(buf):
            sent = now
    return {"ttft": ttft, "sentence": sent or time.perf_counter() - t0, "total": time.perf_counter() - t0, "text": buf}


# ---- TTS ---------------------------------------------------------------------------------------
async def tts(text, rate=24000, keep=False):
    import aiohttp
    payload = {"text": text, "voice_id": "eve", "output_format": {"codec": "pcm", "sample_rate": rate}, "language": "en"}
    t0 = time.perf_counter()
    first = None
    audio = b""
    async with aiohttp.ClientSession() as sess:
        async with sess.post("https://api.x.ai/v1/tts", json=payload,
                             headers={"Authorization": f"Bearer {XAI}"}) as r:
            if r.status != 200:
                raise RuntimeError(f"tts {r.status}: {(await r.text())[:200]}")
            async for chunk in r.content.iter_chunked(4096):
                if chunk and first is None:
                    first = time.perf_counter() - t0
                audio += chunk
    return {"first_audio": first, "total": time.perf_counter() - t0, "audio_s": len(audio) / 2 / rate,
            **({"pcm": audio} if keep else {})}


# ---- STT: real-time feed of a known utterance, then silence ------------------------------------
async def stt(pcm16k):
    from websockets.asyncio.client import connect
    url = "wss://api.x.ai/v1/stt?" + urlencode({"sample_rate": 16000, "encoding": "pcm", "language": "en",
                                                "interim_results": "true"})
    chunk = 640  # 20 ms
    res = {}
    async with connect(url, additional_headers={"Authorization": f"Bearer {XAI}"}) as ws:
        done = asyncio.Event()
        speech_end = [None]

        async def recv():
            async for m in ws:
                d = json.loads(m)
                t = time.perf_counter()
                if d.get("type") == "transcript.partial" and d.get("is_final") and "final" not in res and speech_end[0]:
                    res["is_final"] = t - speech_end[0]
                if d.get("type") == "transcript.partial" and d.get("speech_final") and speech_end[0]:
                    res["speech_final"] = t - speech_end[0]
                    res["text"] = d.get("text")
                    done.set()
                if d.get("type") == "transcript.done":
                    res.setdefault("done", (t - speech_end[0]) if speech_end[0] else None)
                    done.set()
        task = asyncio.create_task(recv())
        await asyncio.sleep(0.3)
        for i in range(0, len(pcm16k), chunk):
            await ws.send(pcm16k[i:i + chunk])
            await asyncio.sleep(0.02)
        speech_end[0] = time.perf_counter()
        silence = b"\0" * chunk
        for _ in range(150):  # up to 3 s of silence, real time
            if done.is_set():
                break
            await ws.send(silence)
            await asyncio.sleep(0.02)
        if not done.is_set():
            await ws.send(json.dumps({"type": "audio.done"}))
            try:
                await asyncio.wait_for(done.wait(), 5)
            except asyncio.TimeoutError:
                res["timeout"] = True
        task.cancel()
    return res


def med(xs):
    xs = [x for x in xs if x is not None]
    return round(statistics.median(xs), 3) if xs else None


async def main():
    out = {"system_chars": len(SYSTEM)}
    # STT
    utter = await tts("Hey, I'm back. What have you been thinking about while I was gone?", rate=16000, keep=True)
    pcm = utter["pcm"]
    stt_runs = []
    for _ in range(N):
        try:
            stt_runs.append(await stt(pcm))
        except Exception as e:
            stt_runs.append({"error": repr(e)[:200]})
    out["stt"] = {"runs": stt_runs, "speech_final_med": med([r.get("speech_final") for r in stt_runs])}
    print("STT", json.dumps(out["stt"], indent=1), flush=True)
    # TTS
    line = "Mm. There you are. I've been thinking about the balcony, actually."
    tts_runs = [await tts(line) for _ in range(N)]
    out["tts"] = {"runs": tts_runs, "first_audio_med": med([r["first_audio"] for r in tts_runs])}
    print("TTS", json.dumps(out["tts"], indent=1), flush=True)
    short = "Mm. There you are."
    out["tts_short"] = {"first_audio_med": med([(await tts(short))["first_audio"] for _ in range(N)])}
    # LLMs
    models = [("claude", "claude-sonnet-4-6"), ("claude", "claude-sonnet-5-5"), ("claude", "claude-haiku-5-5"),
              ("grok", "grok-4"), ("grok", "grok-4.20-0309-non-reasoning"), ("grok", "grok-4.7")]
    out["llm"] = {}
    for vendor, model in models:
        fn = claude if vendor == "claude" else grok
        rec = {"block": [], "stream": []}
        try:
            await fn(model, True)  # warm: connection + prompt cache
            for _ in range(N):
                rec["block"].append(await fn(model, False))
                rec["stream"].append(await fn(model, True))
        except Exception as e:
            rec["error"] = repr(e)[:300]
        rec["block_total_med"] = med([r["total"] for r in rec["block"]])
        rec["stream_ttft_med"] = med([r["ttft"] for r in rec["stream"]])
        rec["stream_sentence_med"] = med([r["sentence"] for r in rec["stream"]])
        rec["sample"] = (rec["stream"][-1]["text"][:200] if rec["stream"] else "")
        out["llm"][model] = rec
        print(model, {k: rec.get(k) for k in ("block_total_med", "stream_ttft_med", "stream_sentence_med", "error")}, flush=True)
    for r in out["stt"]["runs"]:
        r.pop("pcm", None)
    OUT.write_text(json.dumps(out, indent=1, default=str))


asyncio.run(main())
