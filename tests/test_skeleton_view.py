"""The clip stick-figure plan (conjure/skeleton_view.py, docs/specs/ops.md §7.3)."""
import json
import struct

from conjure.library import AssetLibrary
from conjure.skeleton_view import skeleton_view


def _glb(doc: dict) -> bytes:
    """A GLB with only a JSON chunk — enough for everything here, which never reads accessors."""
    js = json.dumps(doc).encode()
    js += b" " * (-len(js) % 4)
    return b"glTF" + struct.pack("<II", 2, 12 + 8 + len(js)) + struct.pack("<II", len(js), 0x4E4F534A) + js


# root → a → b, plus `mesh_holder` (no channel), all under the root. No humanoid names, so no map.
CLIP = {"asset": {"version": "2.0"}, "scene": 0, "scenes": [{"nodes": [0]}],
        "nodes": [{"name": "Root", "children": [1, 3]}, {"name": "a.L", "children": [2]}, {"name": "b"},
                  {"name": "mesh_holder"}],
        "animations": [{"channels": [{"sampler": 0, "target": {"node": n, "path": "rotation"}} for n in (0, 1, 2)],
                        "samplers": [{"input": 0, "output": 1}]}]}


def _setup(tmp_path, attrs=None, kind="animation", doc=CLIP, aid="c1.glb"):
    lib = AssetLibrary(tmp_path / "l.db")
    (tmp_path / aid).write_bytes(_glb(doc))
    lib.upsert(aid, kind=kind, scope="u/agents/a", label="clip", attributes=attrs or {})
    return lib


def test_unmapped_clip_draws_every_animated_bone_and_skips_mesh_holders(tmp_path):
    lib = _setup(tmp_path)
    sk = skeleton_view("c1.glb", lib, tmp_path)
    assert sk["ok"] and sk["play"] == "c1.glb" and sk["map_source"] is None and sk["mapped"] == {}
    # Edges are node INDICES (GLTFLoader renames `a.L` to `aL`, so names would miss on the client).
    assert sorted(sk["extra"]) == [[1, 0], [2, 1]]
    assert sk["core"] == [] and sk["roots"] == [0] and sk["targets"] == 3 and sk["nodes"] == 4
    assert any("no humanoid map" in n for n in sk["notes"])


def test_a_retargeted_clip_is_drawn_on_its_source_skeleton(tmp_path):
    lib = _setup(tmp_path)
    (tmp_path / "r1.glb").write_bytes(_glb({**CLIP, "nodes": [{"name": "x"}], "scenes": [{"nodes": [0]}]}))
    lib.upsert("r1.glb", kind="animation", scope="u/agents/a", label="clip (abc)",
               attributes={"retargeted_from": "c1.glb"})
    sk = skeleton_view("r1.glb", lib, tmp_path)
    assert sk["clip"] == "r1.glb" and sk["play"] == "c1.glb"
    assert any("retargeted" in n for n in sk["notes"])


def test_refusals_say_why(tmp_path):
    lib = _setup(tmp_path, kind="model")
    assert "not a clip" in skeleton_view("c1.glb", lib, tmp_path)["error"]
    assert "no asset" in skeleton_view("nope.glb", lib, tmp_path)["error"]
    lib.upsert("gone.glb", kind="animation", scope="u/agents/a", label="x")
    r = skeleton_view("gone.glb", lib, tmp_path)
    assert r["ok"] is False and "not in the asset store" in r["error"]


def test_a_mapped_rig_puts_the_body_in_the_bold_layer(tmp_path):
    """The figures tests' anatomical fixture, given a channel per bone: the map names the body, each mapped
    bone joins its nearest mapped ANCESTOR (so a skipped helper does not break the line), and nothing that
    is mapped is drawn again faintly."""
    from test_figures import _skeleton
    doc, idx = _skeleton()
    doc = {**doc, "asset": {"version": "2.0"}, "animations": [{"samplers": [{"input": 0, "output": 1}], "channels": [
        {"sampler": 0, "target": {"node": i, "path": "rotation"}} for i in range(len(doc["nodes"]))]}]}
    lib = _setup(tmp_path, doc=doc, attrs={"dominant": "leftHand"})
    sk = skeleton_view("c1.glb", lib, tmp_path)
    assert sk["map_source"], sk["notes"]
    mapped = {int(k): v for k, v in sk["mapped"].items()}
    assert mapped[idx["hips"]] == "hips" and mapped[idx["l_hand"]] == "leftHand"
    core = {tuple(e) for e in sk["core"]}
    assert (idx["l_lowerarm"], idx["l_upperarm"]) in core               # child → parent, by index
    assert not {c for c, _ in sk["extra"]} & set(mapped)                # mapped bones never drawn twice
    assert sk["dominant"] == "leftHand"
