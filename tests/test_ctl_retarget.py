"""`conjure.ctl retarget-clips`: what a bulk retarget plans (ops spec §7.3)."""
from conjure.ctl import retarget_plan


def _clips(**groups):
    return {"rig_sig": "x", "groups": [{"key": k, "clips": v} for k, v in groups.items()]}


def test_the_plan_makes_what_the_picker_offers_and_says_why_it_skips_the_rest():
    src = _clips(shipped=[{"id": "idle.glb", "label": "1_idle"}, {"id": "wave.glb", "label": "wave"},
                          {"id": "blink.glb", "label": "blink"}, {"id": "sit.glb", "label": "sit"}])
    dst = _clips(retargetable=[{"id": "wave.glb", "label": "wave"}],
                 retargeted=[{"id": "r1.glb", "label": "1_idle", "from": "idle.glb"}],
                 native=[{"id": "own-sit.glb", "label": "sit"}])
    plan = {c["id"]: (c["do"], c["why"]) for c in retarget_plan(src, dst)}
    assert plan["wave.glb"] == ("make", "")
    assert plan["idle.glb"] == ("skip", "already retargeted for it")
    assert plan["sit.glb"][0] == "skip" and "its own rig" in plan["sit.glb"][1]
    assert plan["blink.glb"][0] == "skip" and "picker leaves it out" in plan["blink.glb"][1]
    every = {c["id"]: c["do"] for c in retarget_plan(src, dst, every=True)}
    assert set(every.values()) == {"make"}
