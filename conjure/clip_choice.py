"""Which clips to offer for a model, in what order (docs/specs/ops.md §7.3, the Assets tab's figure player).

The order a person wants is not the catalog's. On Teacher's rig 459 clips bind, and most are noise for a
preview: 121 name a fixture (`LayTableIdle`, `pc_leanOnSink_headLeft`) and are wrong for a figure in an
empty room, 34 barely move the body (`pc_blink`, `OpenMouth`: the face, or nothing), and 24 restate a
performance another row already has. So:

1. **What shipped with it**, always and whatever it is: the scene gave it these, so they are the first
   thing to look at, a bed clip included.
2. **Native fits**: authored on a rig with this signature. Ordered by use, then kind (idle, action,
   speaking, rough, unnamed), voiced before silent (a voiced clip is a whole performance, 20 of Jane's 21),
   then by label in slot order (`2_idle` before `10_idle`).
3. **Retargeted for it**: rewritten from another rig onto this one. Last among the fits because the
   rewrite keeps only the humanoid's bones (21 of 222 on a captured clip). A retarget made by an older
   converter (`retarget_rev` below the current one) is **stale**: the room never reuses it (its lookup asks
   for the current revision), so it is not offered either.
4. **Can be retargeted**: original clips on OTHER signatures, when the figure has a signature to map onto.
   Choosing one plays nothing until an explicit "retarget", which writes the catalog. Already retargeted for
   this rig at the current revision, it is in group 3 instead.

Left out unless asked for (`all`), and counted so the page can say what it hid and why: a fixture in the
name, under 1°/s of body motion, under 0.2 s, a duplicate performance (same label, length and activity),
or no file, or a stale retarget.
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Optional

from .capture_set import wants_props

KIND_ORDER = {"idle": 0, "action": 1, "speaking": 2, "rough": 3}
STILL_DEG_S = 1.0
SHORT_S = 0.2
_SIG_SUFFIX = re.compile(r"\s*\([0-9a-f]{6,}\)\s*$")


def _natural(label: str) -> list:
    """`2_idle` before `10_idle`: numbers compared as numbers."""
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", label or "")]


def _bare(label: str) -> str:
    """The label without a retarget's `(rigsig)` suffix, whose hex can spell `bed`."""
    return _SIG_SUFFIX.sub("", label or "")


def _source(row: dict) -> str:
    """Who performed it: the first tag, which the importer sets to the capture's figure."""
    return ((row.get("tags") or "").split(",")[0]).strip()


def rank(data: dict, asset_dir: Optional[Path] = None, *, all: bool = False,
         retarget_rev: Optional[int] = None) -> dict:
    """`{rig_sig, groups: [{key, title, clips}], hidden: {reason: n}}` from `library.clips_for_model`.
    `retarget_rev` is the converter's current revision: a retarget made by an older one is stale."""
    shipped_ids = list(dict.fromkeys(data.get("shipped") or []))
    rows = {r["id"]: r for r in data.get("rows") or []}
    voiced = data.get("voiced") or {}
    hidden = {"prop": 0, "still": 0, "short": 0, "duplicate": 0, "stale": 0, "no_file": 0}

    def entry(r: dict, why: str = "") -> dict:
        a = r.get("attributes") or {}
        return {"id": r["id"], "label": r.get("label") or r["id"], "source": _source(r),
                "kind": a.get("clip_kind"), "duration_s": a.get("duration_s"),
                "activity_deg_s": a.get("activity_deg_s"), "voice": voiced.get(r["id"]),
                "retargeted": bool(a.get("retargeted_from")), "from": a.get("retargeted_from") or None,
                "hidden": why}

    def has_file(r: dict) -> bool:
        return asset_dir is None or (asset_dir / (r.get("filename") or r["id"])).is_file()

    shipped = []
    for cid in shipped_ids:
        r = rows.get(cid)
        if r and not r.get("superseded_by") and has_file(r):
            shipped.append(entry(r))
    shipped.sort(key=lambda e: _natural(e["label"]))

    seen_perf = {(_bare(e["label"]), round(e["duration_s"] or 0, 1), round(e["activity_deg_s"] or 0))
                 for e in shipped}
    native, retargeted, extra = [], [], []
    for r in rows.values():
        if r["id"] in shipped_ids or r.get("superseded_by"):
            continue
        a = r.get("attributes") or {}
        e = entry(r)
        perf = (_bare(e["label"]), round(e["duration_s"] or 0, 1), round(e["activity_deg_s"] or 0))
        stale = bool(a.get("retargeted_from")) and retarget_rev is not None and a.get("retarget_rev") != retarget_rev
        why = ("no_file" if not has_file(r) else
               "stale" if stale else
               "short" if (e["duration_s"] or 0) < SHORT_S else
               "still" if (e["activity_deg_s"] or 0) < STILL_DEG_S else
               "prop" if wants_props(_bare(e["label"])) else
               "duplicate" if perf in seen_perf else "")
        if why:
            hidden[why] += 1
            if all and why != "no_file":
                extra.append({**e, "hidden": why})
            continue
        seen_perf.add(perf)
        e["_key"] = (-(r.get("use_count") or 0), KIND_ORDER.get(a.get("clip_kind"), 4),
                     0 if e["voice"] else 1, _natural(e["label"]), e["source"])
        (retargeted if e["retargeted"] else native).append(e)
    # What a retarget could reach: originals on other rigs, filtered as the fits are, minus any already
    # retargeted for this rig (current revision: those are in `retargeted`).
    done = {(r.get("attributes") or {}).get("retargeted_from") for r in rows.values()
            if (r.get("attributes") or {}).get("retargeted_from") and not
            (retarget_rev is not None and (r.get("attributes") or {}).get("retarget_rev") != retarget_rev)}
    reachable = []
    for r in data.get("others") or []:
        if r["id"] in done or not has_file(r):
            continue
        a = r.get("attributes") or {}
        e = entry(r)
        perf = (_bare(e["label"]), round(e["duration_s"] or 0, 1), round(e["activity_deg_s"] or 0))
        if ((e["duration_s"] or 0) < SHORT_S or (e["activity_deg_s"] or 0) < STILL_DEG_S
                or wants_props(_bare(e["label"])) or perf in seen_perf):
            continue
        seen_perf.add(perf)
        e["retargetable"], e["from_sig"] = True, a.get("rig_sig")
        e["_key"] = (-(r.get("use_count") or 0), KIND_ORDER.get(a.get("clip_kind"), 4),
                     0 if e["voice"] else 1, _natural(e["label"]), e["source"])
        reachable.append(e)
    for group in (native, retargeted, reachable):
        group.sort(key=lambda e: e.pop("_key"))
    extra.sort(key=lambda e: (e["hidden"], _natural(e["label"])))

    groups = [g for g in (
        {"key": "shipped", "title": "shipped with it", "clips": shipped},
        {"key": "native", "title": "fits its rig", "clips": native},
        {"key": "retargeted", "title": "retargeted for it", "clips": retargeted},
        {"key": "retargetable", "title": "can be retargeted (another rig)", "clips": reachable},
        {"key": "hidden", "title": "hidden: a prop, still, short, a repeat or stale", "clips": extra},
    ) if g["clips"]]
    return {"rig_sig": data.get("rig_sig") or "", "groups": groups,
            "hidden": {k: v for k, v in hidden.items() if v}}
