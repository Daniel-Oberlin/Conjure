"""What an agent DID in a turn, as one compact line (docs/specs/agents.md §7.3 `actions`).

A transcript of words alone forgets the room: she lit candles, turned the walls red, and the next turn's
history says only "There. Better?". So each assistant turn carries an `actions` line built from the tool
calls that changed something — mechanically, from tool name and salient arguments, never an LLM call:

    place_asset(query=candle, count=6) · style_surface(surface=walls, color=deep red) · set_environment(light=dim)

The model sees it in history wrapped in a marker no prose uses, ``⟦did: …⟧``, appended to that turn's
reply. The marker is the guard against imitation: a model that copies the line into a reply is
detectable, and `strip_markers` removes it before the text is spoken or stored (a bracketed note would be
read as a speech tag by an engine that renders `[laugh]`).
"""

from __future__ import annotations

import re
from typing import Iterable

OPEN, CLOSE = "⟦did: ", "⟧"
_MARKER = re.compile(r"\s*⟦did:[^⟧]*⟧?")
# A model that has read `⟦did: …⟧` lines in its history sometimes WRITES a call in the same brackets
# instead of making it, and nothing runs (first seen with the builder on gpt-4.1, 2026-12-21). Two shapes
# so far, both OpenAI's internal call syntax leaking into the text:
#     ⟦functions.play_clip id=…, clip=…⟧                          one call
#     ⟦multi_tool_use.parallel tool_uses=[{recipient_name:"functions.show_edges", …}, …]⟧   several
# So any bracketed block that is not our own `⟦did:` marker is treated as a written call: stripped like
# the marker, and its tool names (`functions.<name>`, or a leading `<name>(`) handed to the director so
# it can send the model back to make the real calls.
_BLOCK = re.compile(r"\s*⟦(?!\s*did:)[^⟧]*⟧?")
_NAMED = re.compile(r"functions\.([A-Za-z_]\w*)")
_LEADING = re.compile(r"⟦\s*([A-Za-z_]\w*)\s*[(\s⟧]")

# Calls that only LOOK — nothing in the world or memory changed, so nothing to remember doing.
_READ_PREFIXES = ("list_", "get_", "search_", "query_", "describe_", "find_", "show_")
_READ_TOOLS = {"state_get", "state_list", "state_schema"}
# `show_edges` is a view toggle, not an act on the room — still a "show_".

MAX_ARG = 40           # chars per argument value
MAX_LINE = 400         # chars for the whole line


def _is_read(name: str) -> bool:
    return name in _READ_TOOLS or name.startswith(_READ_PREFIXES)


def _arg(v) -> str | None:
    """A salient argument value, or None to skip it: strings and numbers and booleans, short; ids,
    vectors and nested blobs say nothing a person would."""
    if isinstance(v, bool):
        return "on" if v else "off"
    if isinstance(v, (int, float)):
        return f"{v:g}" if isinstance(v, float) else str(v)
    if isinstance(v, str):
        v = " ".join(v.split())
        if not v:
            return None
        return v if len(v) <= MAX_ARG else v[: MAX_ARG - 1] + "…"
    return None


def _one(name: str, args: dict) -> str:
    parts = []
    for k, v in (args or {}).items():
        if k.endswith("_id") or k in ("id", "ids", "position", "rotation", "anchor"):
            continue
        s = _arg(v)
        if s is not None:
            parts.append(f"{k}={s}")
    return f"{name}({', '.join(parts)})" if parts else name


def summarize(calls: Iterable[tuple[str, dict, str]]) -> str:
    """`(name, args, result)` per executed call → the turn's action line ('' when nothing changed).
    Failed calls (result starting "error") and read-only calls are left out; identical consecutive
    calls collapse to `… ×n`."""
    items: list[list] = []
    for name, args, result in calls:
        if _is_read(name) or str(result or "").lstrip().lower().startswith("error"):
            continue
        s = _one(name, args)
        if items and items[-1][0] == s:
            items[-1][1] += 1
        else:
            items.append([s, 1])
    line = " · ".join(s if n == 1 else f"{s} ×{n}" for s, n in items)
    return line if len(line) <= MAX_LINE else line[: MAX_LINE - 1] + "…"


def render(text: str, actions: str) -> str:
    """An assistant turn as the model sees it in history: its reply, then what it did."""
    return f"{text}\n{OPEN}{actions}{CLOSE}" if actions else text


def strip_markers(text: str) -> str:
    """Remove any `⟦did: …⟧` a model echoed into its own reply (an unclosed one to the end of the text),
    and any tool call it wrote out in those brackets instead of making (`⟦functions.play_clip …⟧`)."""
    if not text or "⟦" not in text:
        return text
    return _BLOCK.sub("", _MARKER.sub("", text)).strip()


def pseudo_calls(text: str, tools: Iterable[str]) -> list[str]:
    """The tool calls a reply WROTE instead of making, as the names of the agent's own `tools` they
    name, in order and without repeats (`⟦functions.play_clip …⟧` → ["play_clip"]; a
    `multi_tool_use.parallel` block → every `functions.<name>` in it). Empty when there are none."""
    if not text or "⟦" not in text:
        return []
    known, out = set(tools), []
    for m in _BLOCK.finditer(_MARKER.sub("", text)):
        block = m.group(0).strip()
        names = _NAMED.findall(block) or _LEADING.findall(block + "⟧")
        for n in names:
            if n in known and n not in out:
                out.append(n)
    return out
