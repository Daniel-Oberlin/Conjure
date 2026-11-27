"""Text on its way to a VOICE client — the last stage before it is spoken.

An LLM writes for a screen: asterisks for emphasis, emoji as punctuation, markdown it was never asked
for. On a screen that is free; through a text-to-speech engine it is noise at best and an interruption
at worst. This module is the one place that turns written text into *speakable* text.

**It runs per-connection, not per-turn.** The same reply goes to a CLI unchanged and to a voice client
filtered, so nothing here is persisted, echoed back, or visible in the transcript — `agent_server`
applies it at fan-out, to assistant text only (see `_conv_broadcast`).

Speech tags (`[laugh]`, `<whisper>…</whisper>`) are the one case that runs the OTHER way: a voice client
whose engine renders them must hear them, and everyone else must not — so `strip_tags` takes the
vocabulary a client registered (conjure/tts.py) and is applied per connection by `agent_server`, not as
a stage of `for_speech`.

Adding a case is adding a function to `_STAGES`. They run in order over the whole string; each takes and
returns text, so they compose and are individually testable. Deliberately small: an LLM's phrasing is the
agent prompt's job, and rewriting meaning here would make the spoken and written conversations diverge.
"""
from __future__ import annotations

import re
import unicodedata
from typing import Callable

# Pictographic ranges — the blocks an LLM actually reaches for. Deliberately NOT `unicodedata.category
# == "So"`, which also catches ©, ® and ™: "copyright sign emoji" would be worse than saying nothing.
_EMOJI_RANGES = (
    (0x1F300, 0x1FAFF),   # pictographs, emoticons, transport, supplemental, extended-A
    (0x1F900, 0x1F9FF),   # supplemental symbols and pictographs (within the span above; explicit)
    (0x2600, 0x27BF),     # misc symbols + dingbats — ☀ ✅ ❤ ✨
    (0x1F000, 0x1F0FF),   # mahjong / dominoes / playing cards
    (0x1F1E6, 0x1F1FF),   # regional indicators (flags)
)

# Joiners and modifiers that belong to a neighbouring emoji rather than standing for anything spoken:
# zero-width joiner, variation selectors, skin tones, keycap combiner.
_EMOJI_GLUE = {0x200D, 0xFE0E, 0xFE0F, 0x20E3} | set(range(0x1F3FB, 0x1F400))


def _is_emoji(ch: str) -> bool:
    cp = ord(ch)
    return any(lo <= cp <= hi for lo, hi in _EMOJI_RANGES)


def _is_glue(ch: str) -> bool:
    return ord(ch) in _EMOJI_GLUE


def drop_asterisks(text: str) -> str:
    """Remove every `*`.

    LLMs emit them constantly — `**bold**`, `*emphasis*`, `*shrugs*`, bullet lists — and a TTS engine
    either says "asterisk" or stumbles over them. None of it carries meaning a listener can use. Runs of
    spaces left behind are collapsed so `**Done** — there` doesn't gain a stutter; newlines are kept,
    since they pace the speech."""
    out = text.replace("*", "")
    out = re.sub(r"[^\S\n]{2,}", " ", out)        # collapse runs of spaces/tabs, never newlines
    return re.sub(r"(?m)^[^\S\n]+", "", out)      # …and the indent a leading bullet left behind


def _cluster_name(text: str, i: int) -> tuple[str, int]:
    """Name the emoji CLUSTER starting at `i`, and return where it ends.

    A cluster is one base codepoint plus whatever binds to it — a variation selector, a skin tone, or a
    zero-width joiner and the base it joins. 👨‍👩‍👧 and 👍🏽 are each one picture to a reader, so each is
    one name. Without an emoji database the best available name is the first component's, which is why
    the family reads as "man": accurate about what is there, if not about the whole."""
    n = len(text)
    first, j = text[i], i + 1
    while j < n and (_is_glue(text[j]) or (_is_glue(text[j - 1]) and _is_emoji(text[j]))):
        j += 1
    try:
        label = unicodedata.name(first).lower()
    except ValueError:                             # unnamed codepoint — better silent than "unknown"
        return "", j
    return re.sub(r"^(?:emoji component |emoji modifier )", "", label), j


def name_emoji(text: str) -> str:
    """Replace emoji with their names, so the engine says something rather than dropping them silently.

    One emoji is `<name> emoji` — 🍦 → *soft ice cream emoji*. **A run of several is every name followed
    by one plural** — 👍🎉🔥 → *thumbs up sign party popper fire emojis*. Slightly awkward to hear, and
    deliberately so: naming only the first would quietly discard the rest, and a listener cannot tell
    that something was dropped. Runs are rare; losing content is worse than reading it out."""
    out: list[str] = []
    i, n = 0, len(text)
    while i < n:
        if not _is_emoji(text[i]):
            out.append(text[i])
            i += 1
            continue
        names: list[str] = []                      # every cluster in this uninterrupted run
        while i < n and _is_emoji(text[i]):
            label, i = _cluster_name(text, i)
            if label:
                names.append(label)
        if names:
            out.append(f"{' '.join(names)} {'emojis' if len(names) > 1 else 'emoji'}")
    return "".join(out)


def strip_tags(text: str, tags, *, keep=()) -> str:
    """Remove the speech tags in `tags` that `keep` does not list — `[name]` for an inline tag, `<name>`
    and `</name>` for a wrapping one — and tidy the gap each one leaves.

    This is the inverse of the guidance a voice client registers (conjure/tts.py): the engine that asked
    for `[laugh]` is the only listener that should hear it. A CLI reads the sentence without it, and a
    voice client on an engine with no tag support hears the words without a spoken "bracket laugh".
    Only NAMED tags are touched: `[asset 3f2a]` or a stray `<id>` in prose is never a speech tag, and a
    stripper that guessed at shapes would eat exactly the bracketed ids the builder prompt uses.

    A tag is matched whole and case-insensitively (an LLM may write `[Laugh]`). The spaces around a removed
    inline tag collapse to one, so "Really? [laugh] That's" reads "Really? That's"; a removed wrapping tag
    leaves its span in place."""
    if not text:
        return text
    names = [t for t in tags if t and t not in set(keep)]
    if not names:
        return text
    alt = "|".join(re.escape(n) for n in sorted(names, key=len, reverse=True))
    out = re.sub(r"[^\S\n]*\[(?:" + alt + r")\][^\S\n]*", " ", text, flags=re.I)   # inline → one space
    out = re.sub(r"</?(?:" + alt + r")>", "", out, flags=re.I)                     # wrapping → its span
    out = re.sub(r"[^\S\n]{2,}", " ", out)             # a tag between two spaces left two; keep one
    out = re.sub(r"(?m)^[^\S\n]+|[^\S\n]+$", "", out)   # …or an indent / a trailing space on its line
    return re.sub(r"[^\S\n]+([,.!?;:])", r"\1", out)   # "word [laugh]." → "word."


def number_signs(text: str) -> str:
    """`#5` → `number 5`. Room and surface labels are written `room #5`, and a TTS engine reads the sign:
    "room hash 5" (2026-11-06). Only a `#` directly before a digit — a heading or `C#` is not a number."""
    return re.sub(r"#(?=\d)", "number ", text)


# Ordered. Asterisks first: stripping them can't create an emoji, but an emoji name could contain
# characters a later stage cares about.
def drop_action_notes(text: str) -> str:
    """Remove a `⟦did: …⟧` action line a model copied from its history into a reply (conjure/actions.py).
    The Director already strips them from what it stores; this catches a streamed chunk on its way out."""
    from .actions import strip_markers
    return strip_markers(text)


_STAGES: tuple[tuple[str, Callable[[str], str]], ...] = (
    ("action notes", drop_action_notes),
    ("asterisks", drop_asterisks),
    ("emoji", name_emoji),
    ("number signs", number_signs),
)


def for_speech(text: str) -> str:
    """Run the whole stage over `text`. Safe on empty/None-ish input; never raises."""
    if not text:
        return text
    for _, stage in _STAGES:
        text = stage(text)
    return text
