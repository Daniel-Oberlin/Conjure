"""Which clips the Assets tab offers on a model, and in what order (conjure/clip_choice.py)."""
from conjure.clip_choice import rank
from conjure.library import AssetLibrary


def _clip(lib, cid, label, *, sig="sig1", kind="idle", dur=10.0, act=30.0, tags="jane", **attrs):
    lib.upsert(cid, kind="animation", label=label, tags=tags, filename=cid,
               attributes={"rig_sig": sig, "clip_kind": kind, "duration_s": dur, "activity_deg_s": act, **attrs})


def _lib(tmp_path):
    lib = AssetLibrary(tmp_path / "library.db")
    lib.upsert("fig.glb", kind="model", label="Fig", attributes={"rig_sig": "sig1"})
    _clip(lib, "own2.glb", "2_idle", tags="fig")
    _clip(lib, "own10.glb", "10_idle", tags="fig")
    _clip(lib, "ownbed.glb", "LayBedIdle", tags="fig")           # shipped: kept, prop or not
    _clip(lib, "elsewhere.glb", "4_action", sig="other", tags="fig")   # shipped on another rig: still its own
    for c in ("own2.glb", "own10.glb", "ownbed.glb", "elsewhere.glb"):
        lib.add_relation("fig.glb", c, "shipped_with")
    _clip(lib, "act.glb", "1_action", kind="action")
    _clip(lib, "idle.glb", "1_idle", tags="bride")
    _clip(lib, "voiced.glb", "3_idle", tags="granny")
    lib.upsert("v.mp3", kind="audio", label="3_idle")
    lib.add_relation("voiced.glb", "v.mp3", "voiced_by")
    _clip(lib, "rt.glb", "1_idle (sig1)", retargeted_from="x.glb")
    _clip(lib, "sink.glb", "pc_leanOnSink")
    _clip(lib, "blink.glb", "pc_blink", act=0.0)
    _clip(lib, "tiny.glb", "pc_squint", dur=0.0)
    _clip(lib, "dup.glb", "1_idle", tags="bride2")              # same label, length, activity as idle.glb
    _clip(lib, "hexbed.glb", "2_idle (3bed10)", dur=12.0, retargeted_from="y.glb")   # `bed` only in the hex suffix
    _clip(lib, "otherrig.glb", "9_idle", sig="other")
    _clip(lib, "old.glb", "8_idle")
    lib.supersede("old.glb", "act.glb")
    return lib


def test_shipped_first_in_slot_order_then_native_then_retargeted(tmp_path):
    out = rank(_lib(tmp_path).clips_for_model("fig.glb"))
    groups = {g["key"]: [c["id"] for c in g["clips"]] for g in out["groups"]}
    assert [g["key"] for g in out["groups"]] == ["shipped", "native", "retargeted"]
    assert groups["shipped"] == ["own2.glb", "elsewhere.glb", "own10.glb", "ownbed.glb"]   # 2, 4, 10, then names
    # idle before action, voiced before silent within a kind
    assert groups["native"] == ["voiced.glb", "idle.glb", "act.glb"]
    assert groups["retargeted"] == ["rt.glb", "hexbed.glb"]
    voiced = next(c for g in out["groups"] for c in g["clips"] if c["id"] == "voiced.glb")
    assert voiced["voice"] == "v.mp3" and voiced["source"] == "granny"


def test_what_does_not_work_or_fit_is_left_out_and_counted(tmp_path):
    out = rank(_lib(tmp_path).clips_for_model("fig.glb"))
    offered = {c["id"] for g in out["groups"] for c in g["clips"]}
    assert not offered & {"sink.glb", "blink.glb", "tiny.glb", "dup.glb", "otherrig.glb", "old.glb"}
    assert out["hidden"] == {"prop": 1, "still": 1, "short": 1, "duplicate": 1}
    every = rank(_lib(tmp_path).clips_for_model("fig.glb"), all=True)
    hidden = next(g for g in every["groups"] if g["key"] == "hidden")
    assert {c["id"]: c["hidden"] for c in hidden["clips"]} == {
        "sink.glb": "prop", "blink.glb": "still", "tiny.glb": "short", "dup.glb": "duplicate"}


def test_a_clip_whose_file_is_gone_is_not_offered(tmp_path):
    lib = _lib(tmp_path)
    store = tmp_path / "assets"; store.mkdir()
    for c in ("own2.glb", "voiced.glb"):
        (store / c).write_bytes(b"x")
    out = rank(lib.clips_for_model("fig.glb"), store)
    assert {c["id"] for g in out["groups"] for c in g["clips"]} == {"own2.glb", "voiced.glb"}


def test_a_model_with_no_rig_gets_only_what_shipped(tmp_path):
    lib = AssetLibrary(tmp_path / "library.db")
    lib.upsert("prop.glb", kind="model", label="Fan", attributes={})
    _clip(lib, "spin.glb", "FAN.001Action", sig="")
    lib.add_relation("prop.glb", "spin.glb", "shipped_with")
    out = rank(lib.clips_for_model("prop.glb"))
    assert [c["id"] for g in out["groups"] for c in g["clips"]] == ["spin.glb"]
