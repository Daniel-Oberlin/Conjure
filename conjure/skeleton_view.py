"""What a stick-figure preview needs to draw a clip (docs/specs/ops.md §7.3).

A clip GLB has no mesh and no skin, but it carries its authoring rig's NODES — hierarchy, rest pose, and a
track per bone — so the browser can play it as-is on its own skeleton. What the browser cannot do is tell
the body from the rest of the rig: a rigify export carries ~50 skirt bones, hair, and mesh-holder nodes
beside the 52 that make a person. That is what the humanoid map is for, and it lives here, on the server,
beside `figures.best_humanoid`.

Everything is by NODE INDEX. GLTFLoader sanitises names (`clavicle.L` → `clavicleL`), so a name map would
silently miss on exactly the rigs that use dots; `parser.associations` hands the index back on the client.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Optional

from .figures import best_humanoid, clip_name_map, convention_humanoid, split_glb, validate


def humanoid_for_preview(doc: dict, blob: bytes) -> tuple[dict, Optional[str], list[str]]:
    """`(map, source, notes)`: `best_humanoid`, and failing that a clip's NAME map (`clip_name_map`, the
    same fallback the rig signature uses), saying that it was not validated and why."""
    hmap, source, _ = best_humanoid(doc, blob)
    if hmap:
        return hmap, source, []
    named = clip_name_map(doc)
    if named:
        why = validate(doc, named, blob) or []
        scheme = (convention_humanoid(doc) or ({}, "?"))[1]
        return named, f"convention:{scheme} (names only)", [
            "bone map from names only — the rest pose fails the upright check"
            + (": " + "; ".join(why[:2]) if why else "")]
    return {}, None, []


def skeleton_view(clip_id: str, library, asset_dir: Path) -> dict:
    """The drawing plan for one clip → `{play, mapped, core, extra, roots, …}` or `{error}`.

    `play` is the file to load. It is the clip itself, except for a RETARGETED clip: that is 21 flat
    rotation tracks keyed to the target's bone names, with no hierarchy and no rest pose, so it cannot be
    drawn alone — the same performance lives, with its skeleton, in the clip it was made from."""
    rec = library.get(clip_id) if library else None
    if not rec:
        return {"ok": False, "error": f"no asset {clip_id!r}"}
    if rec.get("kind") != "animation":
        return {"ok": False, "error": f"{clip_id} is a {rec.get('kind')}, not a clip"}
    try:
        attrs = json.loads(rec.get("attributes") or "{}")
    except ValueError:
        attrs = {}
    play, notes = clip_id, []
    src = attrs.get("retargeted_from")
    if src and (asset_dir / src).is_file():
        play = src
        notes.append("retargeted — shown on the skeleton of the clip it was made from")
    path = asset_dir / play
    if not path.is_file():
        return {"ok": False, "error": f"the file for {play} is not in the asset store"}
    # The BIN chunk, not the whole file: `validate()` reads vertex weights from it.
    doc, blob = split_glb(path.read_bytes())
    if doc is None:
        return {"ok": False, "error": f"{play}: not a GLB"}
    nodes = doc.get("nodes") or []
    parent = {c: i for i, n in enumerate(nodes) for c in n.get("children", [])}
    index: dict[str, int] = {}
    for i, n in enumerate(nodes):
        index.setdefault(n.get("name"), i)
    hmap, source, more = humanoid_for_preview(doc, blob)
    notes += more
    mapped = {index[name]: sem for sem, name in hmap.items() if name in index}
    targets = {c["target"]["node"] for a in doc.get("animations", []) for c in a.get("channels", [])
               if "node" in c.get("target", {})}

    def up_to(i: int, keep) -> Optional[int]:
        p = parent.get(i)
        while p is not None and p not in keep:
            p = parent.get(p)
        return p

    # Bold layer: each mapped bone to its nearest mapped ancestor. Faint layer: every other ANIMATED bone
    # to its nearest animated ancestor — a mesh-holder node has no channels and would draw a stalk from
    # the root to nowhere.
    core = [[i, p] for i in sorted(mapped) if (p := up_to(i, mapped)) is not None]
    extra = [[i, p] for i in sorted(targets) if i not in mapped and (p := up_to(i, targets)) is not None]
    if not mapped:
        notes.append("no humanoid map — every animated bone drawn at one weight")
    scene = (doc.get("scenes") or [{}])[doc.get("scene", 0) or 0]
    return {"ok": True, "clip": clip_id, "play": play, "map_source": source if mapped else None,
            "mapped": {str(k): v for k, v in mapped.items()}, "core": core, "extra": extra,
            "roots": scene.get("nodes", []), "nodes": len(nodes), "targets": len(targets),
            "dominant": attrs.get("dominant"), "notes": notes}
