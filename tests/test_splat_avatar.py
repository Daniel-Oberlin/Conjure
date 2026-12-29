"""Splat avatars (conjure/splat_avatar.py): a Gaussian-splat person imported as a FIGURE whose body is splats.

The import's job is to make the avatar look, to everything downstream, like any rigged model: a skeleton
GLB with a validated humanoid map, a rig signature (without which no clip can be aimed at it), life-size
bounds with the feet on y = 0, and the splat files stored beside it where nothing sweeps them away.
"""
from __future__ import annotations

import base64
import json
import struct
from pathlib import Path

import pytest

from conjure import splat_avatar as sa
from conjure.figures import split_glb
from conjure.importer import plan_import

SKELETON = json.loads((Path(__file__).parent / "fixtures" / "smplx_skeleton.json").read_text())


def _ply(n: int, lo=(-0.7, -1.3, -0.15), hi=(0.7, 0.45, 0.13)) -> bytes:
    """A binary PLY of `n` splat centres spread evenly through a box (plus one opacity float per splat,
    so the reader has to honour the property list rather than assume xyz is all there is)."""
    head = (f"ply\nformat binary_little_endian 1.0\nelement vertex {n}\nproperty float x\nproperty float y\n"
            f"property float z\nproperty float opacity\nend_header\n").encode()
    body = b"".join(struct.pack("<4f", *(lo[k] + (hi[k] - lo[k]) * (i / max(1, n - 1)) for k in range(3)), 1.0)
                    for i in range(n))
    return head + body


def _skin(n: int) -> bytes:
    return struct.pack(f"<{n * 4}H", *([0, 0, 0, 0] * n)) + struct.pack(f"<{n * 4}f", *([1.0, 0, 0, 0] * n))


def _folder(n: int = 200, variants=("",)) -> dict[str, bytes]:
    files = {"skeleton.json": json.dumps(SKELETON).encode()}
    for v in variants:
        suffix = f"_{v}" if v else ""
        k = n if not v else n // 2
        files[f"avatar{suffix}.ply"] = _ply(k)
        files[f"skin{suffix}.bin"] = _skin(k)
    return files


# ---------------------------------------------------------------------------- the skeleton GLB


def test_the_skeleton_imports_as_a_figure_with_a_stated_map_and_a_rig_signature():
    p = sa.plan(_folder())
    a = plan_import("ava.glb", p["glb"], {}).attributes
    assert a["rigged"] is True
    assert a["humanoid_source"] == "vrm"
    assert len(a["humanoid"]) == 55 and a["humanoid"]["hips"] == "pelvis"
    # Without a signature /figure/clip refuses every clip ("no humanoid map"), so this is the line that
    # says the avatar can be animated at all. It needs every limb to drive geometry (validate()).
    assert a.get("rig_sig")
    assert a.get("humanoid_axes")


def test_the_feet_stand_on_zero_and_the_height_is_the_splats():
    p = sa.plan(_folder())
    a = plan_import("ava.glb", p["glb"], {}).attributes
    assert abs(a["bbox_min"][1]) < 1e-4, "the soles should be lifted onto y = 0"
    assert a["height_m"] == pytest.approx(1.75, abs=0.01)


def test_the_root_node_lifts_the_joints_and_the_box_is_skinned():
    doc, _ = split_glb(sa.plan(_folder())["glb"])
    root = doc["nodes"][0]
    assert root["name"] == sa.ROOT_NODE
    assert root["translation"][1] == pytest.approx(1.3, abs=0.01)
    assert doc["skins"][0]["joints"] == list(range(1, 56))
    assert doc["meshes"][0]["primitives"][0].get("indices") is not None   # a SkinnedMesh on the client


def test_ply_bounds_trims_floaters():
    body = _ply(2000)
    count, props, off = sa.ply_header(body)
    assert count == 2000 and [n for _, n in props] == ["x", "y", "z", "opacity"]
    # One stray Gaussian 3 m above the head must not make her 5 m tall.
    stray = body.replace(b"element vertex 2000", b"element vertex 2001") + struct.pack("<4f", 0, 3.0, 0, 1)
    lo, hi = sa.ply_bounds(stray)
    assert hi[1] < 0.5


# ---------------------------------------------------------------------------- the folder


def test_variants_are_found_and_paired():
    p = sa.plan(_folder(variants=("", "80k")))
    assert set(p["variants"]) == {"full", "80k"}
    assert p["variants"]["80k"]["splats"] == 100


@pytest.mark.parametrize("breakage, message", [
    (lambda f: f.pop("skeleton.json"), "skeleton.json"),
    (lambda f: f.pop("skin.bin"), "pair"),
    (lambda f: f.__setitem__("skin.bin", _skin(7)), "rows"),
    (lambda f: f.__setitem__("avatar.ply", b"not a ply"), "PLY"),
])
def test_a_broken_folder_is_refused_with_a_reason(breakage, message):
    files = _folder()
    breakage(files)
    with pytest.raises(sa.SplatAvatarError, match=message):
        sa.plan(files)


def test_only_the_avatar_files_are_read():
    names = ["avatar.ply", "skin.bin", "skeleton.json", "catwalk.anim.bin", "mesh_fine.bin", "avatar_40k.ply",
             "skin_40k.bin", "skirt_skin.jpg"]
    assert set(sa.wanted_files(names)) == {"avatar.ply", "skin.bin", "skeleton.json", "avatar_40k.ply",
                                           "skin_40k.bin"}


# ---------------------------------------------------------------------------- the server


def _import(client, files, **extra):
    body = {"label": "Ava", "files": {n: base64.b64encode(b).decode() for n, b in files.items()}, **extra}
    return client.post("/library/import_splat_avatar", json=body).json()


def test_import_catalogs_the_figure_and_stores_the_splats_beside_it(srv, client):
    out = _import(client, _folder(variants=("", "40k")), notes="test avatar")
    assert out["ok"], out
    row = srv.library.get(out["id"])
    attrs = json.loads(row["attributes"])
    assert row["kind"] == "model" and row["label"] == "Ava" and row["notes"] == "test avatar"
    assert attrs["rigged"] and attrs["rig_sig"]
    splat = attrs["splat"]
    assert splat["root"] == sa.ROOT_NODE and len(splat["joints"]) == 55
    for v in ("full", "40k"):
        for f in (splat["variants"][v]["ply"], splat["variants"][v]["skin"]):
            assert (srv.ASSET_CACHE / f).exists()
            assert srv.library.get(f) is None, "a part of the avatar, not an asset of its own"


def test_private_import_is_private(srv, client):
    out = _import(client, _folder(), public=False)
    assert srv.library.get(out["id"])["public"] == 0


def _session_public(srv, public):
    sid = srv.active_sid
    meta = srv.sessions.load_meta(srv.active_scope, sid) if srv.sessions.exists(srv.active_scope, sid) else {}
    meta["public"] = public
    srv.sessions.save_meta(srv.active_scope, sid, meta)


def test_a_real_persons_avatar_is_private_and_flagged_whatever_the_request_says(srv, client):
    out = _import(client, _folder(), public=True, real_person=True)
    row = srv.library.get(out["id"])
    assert row["public"] == 0
    assert json.loads(row["attributes"])["real_person"] is True


def test_a_real_persons_avatar_is_never_placed_in_a_public_world(srv, client):
    # The live failure (2026-12-21): placing her in a public world PUBLISHED her (public-uses-public).
    _session_public(srv, True)
    aid = _import(client, _folder(), real_person=True)["id"]
    r = client.post("/place_cached_asset", json={"id": aid, "name": "her"}).json()
    assert r["ok"] is False and "real person" in r["error"]
    assert srv.library.get(aid)["public"] == 0
    assert all(e["id"] != "her" for e in client.get("/world").json()["entities"])


def test_a_world_holding_a_real_person_cannot_go_public(srv, client):
    _session_public(srv, False)
    aid = _import(client, _folder(), real_person=True)["id"]
    assert client.post("/place_cached_asset", json={"id": aid, "name": "her"}).json()["ok"]
    scope = srv.active_scope
    for route in ("/worlds/visibility", "/session/visibility"):
        r = client.post(route, json={"public": True, "scope": scope, "session": srv.active_sid}).json()
        assert r["ok"] is False and "real person" in r["error"], route
    assert srv._active_public() is False
    assert srv.library.get(aid)["public"] == 0
    # and nothing that publishes a world's assets publishes her
    assert srv._publish_world_assets(srv.store.doc, scope.split("/", 1)[0]) == []
    assert srv._ensure_referenced_public(aid) is None


def test_a_broken_folder_is_refused_by_the_server(srv, client):
    files = _folder()
    files.pop("skin.bin")
    out = _import(client, files)
    assert out["ok"] is False and "pair" in out["error"]


def test_placing_it_adds_the_splat_component(srv, client):
    aid = _import(client, _folder(variants=("", "80k")))["id"]
    r = client.post("/place_cached_asset", json={"id": aid, "name": "ava"}).json()
    assert r["ok"], r
    ent = next(e for e in client.get("/world").json()["entities"] if e["id"] == "ava")
    assert ent["meta"]["rigged"] and ent["meta"]["splat"]
    comp = ent["components"]["splat-avatar"]
    variants = json.loads(comp["variants"])
    assert set(variants) == {"full", "80k"}
    assert variants["full"]["ply"].startswith("/assets/") and variants["full"]["ply"].endswith(".ply")
    assert len(json.loads(comp["joints"])) == 55
    assert ent["transform"]["scale"] == [1.0, 1.0, 1.0], "a figure is placed at life size"


def test_gc_keeps_the_splat_files_of_a_catalogued_avatar(srv, client, tmp_path, monkeypatch):
    d = tmp_path / "assets"
    d.mkdir()
    monkeypatch.setattr(srv, "ASSET_CACHE", d)
    out = _import(client, _folder())
    (d / "loose.bin").write_bytes(b"x")
    names = {f["name"] for f in client.post("/admin/gc", json={}).json()["files"]}
    assert names == {"loose.bin"}, "the avatar's .ply/.bin have no rows, but they are not garbage"
    assert out["ok"]


def test_every_asset_reference_in_one_string_is_found(srv):
    # `splat-avatar` packs several URLs into one JSON string; the first-only parse kept the .ply and let
    # gc delete the skin (or, uncatalogued, all but one file).
    doc = {"entities": [{"components": {"splat-avatar": {"variants": json.dumps(
        {"full": {"ply": "/assets/a.ply", "skin": "/assets/a.bin"}, "40k": {"ply": "/assets/b.ply?v=1",
                                                                           "skin": "/assets/b.bin"}})}}}]}
    assert srv._referenced_asset_ids(doc) == {"a.ply", "a.bin", "b.ply", "b.bin"}


# ---------------------------------------------------------------------------- pulling from Avatar Studio


def test_studio_files_follow_the_listed_lods():
    assert sa.studio_files({"name": "dress", "lods": ["", "_80k", "_40k"]}) == [
        "skeleton.json", "avatar.ply", "skin.bin", "avatar_80k.ply", "skin_80k.bin", "avatar_40k.ply",
        "skin_40k.bin"]
    assert sa.studio_files({"name": "x", "lods": ["", "40k", "_20k"]}) == [
        "skeleton.json", "avatar.ply", "skin.bin", "avatar_40k.ply", "skin_40k.bin"]
    assert sa.studio_files({"name": "x"}) == ["skeleton.json", "avatar.ply", "skin.bin"]
    # the server's allow-list wins, minus files the import does not read
    assert sa.studio_files({"name": "x", "lods": ["", "_160k"],
                            "files": ["skeleton.json", "avatar.ply", "skin.bin", "avatar_160k.ply",
                                      "skin_160k.bin"]}) == ["skeleton.json", "avatar.ply", "skin.bin"]


def test_a_real_person_needs_the_flag_and_a_stage_is_never_pulled():
    assert sa.pull_refusal({"name": "dress"}, False) is None
    assert "real-person-ok" in sa.pull_refusal({"name": "private-avatar-1", "real_person": True}, False)
    assert sa.pull_refusal({"name": "private-avatar-1", "real_person": True}, True) is None
    assert "stage" in sa.pull_refusal({"name": "dress-v1", "stage": True}, True)


def test_pull_fetches_only_the_import_files_and_they_plan():
    folder = _folder(variants=("", "40k"))
    asked = []

    def fetch(path):
        asked.append(path)
        return folder[path.rsplit("/", 1)[1]]

    files = sa.pull({"name": "ava", "lods": ["", "_40k"]}, fetch)
    assert all(p.startswith("export/ava/") for p in asked) and len(asked) == 5
    assert list(sa.plan(files)["variants"]) == ["full", "40k"]


def test_studio_url_takes_a_url_a_name_or_the_env(monkeypatch):
    monkeypatch.delenv("CONJURE_AVATAR_STUDIO_URL", raising=False)
    assert sa.studio_url("https://h:8443/") == "https://h:8443"
    assert sa.studio_url("pop-os") == sa.STUDIO_SOURCES["pop-os"]
    monkeypatch.setenv("CONJURE_AVATAR_STUDIO_URL", "https://moved:9000")
    assert sa.studio_url("pop-os") == "https://moved:9000"
    monkeypatch.delenv("CONJURE_AVATAR_STUDIO_URL")
    with pytest.raises(sa.SplatAvatarError, match="unknown source"):
        sa.studio_url("nowhere")


# ---------------------------------------------------------------------------- the ops page (admin route)


def _admin(client, files, **extra):
    body = {"owner": "dan/agents/builder", "label": "Ava",
            "files": {n: base64.b64encode(b).decode() for n, b in files.items()}, **extra}
    return client.post("/admin/assets/import_splat", json=body).json()


def test_admin_import_needs_the_real_person_question_answered(srv, client):
    out = _admin(client, _folder())
    assert out["ok"] is False and "real person" in out["error"]
    assert srv.library.get(_admin(client, _folder(), real_person=False, dry_run=True)["id"]) is None


def test_admin_import_catalogs_it_for_the_owner_and_ignores_other_files(srv, client):
    files = {**_folder(), "catwalk.anim.bin": b"junk", "mesh_fine.bin": b"junk"}
    dry = _admin(client, files, real_person=False, dry_run=True)
    assert dry["ok"] and dry["dry_run"] and dry["variants"] == {"full": dry["variants"]["full"]}
    assert srv.library.get(dry["id"]) is None, "a dry run writes nothing"
    out = _admin(client, files, real_person=False)
    assert out["ok"] and out["id"] == dry["id"] and out["public"] is True
    row = srv.library.get(out["id"])
    assert row["scope"] == "dan/agents/builder" and row["label"] == "Ava" and row["public"] == 1
    assert "real_person" not in json.loads(row["attributes"])


def test_admin_import_of_a_real_person_is_private_whatever_public_says(srv, client):
    out = _admin(client, _folder(), real_person=True, public=True)
    assert out["ok"] and out["real_person"] and out["public"] is False
    row = srv.library.get(out["id"])
    assert row["public"] == 0 and json.loads(row["attributes"])["real_person"] is True
    r = client.post(f"/admin/assets/{out['id']}/update", json={"public": True}).json()
    assert r["ok"] is False and srv.library.get(out["id"])["public"] == 0


def test_admin_import_leaves_an_existing_avatar_alone_but_can_mark_it_a_real_person(srv, client):
    first = _admin(client, _folder(), real_person=False, label="First")
    again = _admin(client, _folder(), real_person=False, label="Second", owner="eve/agents/x")
    assert again["existing"] and again["label"] == "First" and again["owner"] == "dan/agents/builder"
    assert srv.library.get(first["id"])["scope"] == "dan/agents/builder"
    marked = _admin(client, _folder(), real_person=True, label="Third")
    assert marked["existing"] and marked["marked_real_person"]
    row = srv.library.get(first["id"])
    assert row["public"] == 0 and json.loads(row["attributes"])["real_person"] is True
    assert row["label"] == "First"


def test_admin_import_refuses_a_bad_owner_or_name(srv, client):
    assert "owner" in _admin(client, _folder(), real_person=False, owner="../x")["error"]
    assert "name" in _admin(client, _folder(), real_person=False, label="  ")["error"]


def test_ops_can_mark_an_avatar_a_real_person_and_that_narrows_it(srv, client):
    out = _admin(client, _folder(), real_person=False)
    aid = out["id"]
    srv.library.grant(aid, "dan/agents/other")
    srv.library.grant(aid, "eve/agents/builder")
    r = client.post(f"/admin/assets/{aid}/update", json={"real_person": True}).json()
    assert r["ok"] and r["revoked"] == ["eve/agents/builder"]
    row = srv.library.get(aid)
    assert row["public"] == 0 and srv._is_real_person(row)
    assert "dan/agents/other" in srv.library.owners(aid) and "eve/agents/builder" not in srv.library.owners(aid)
    assert client.post(f"/admin/assets/{aid}/update", json={"public": True}).json()["ok"] is False
    # cleared by mistake-correction, it can be published again
    assert client.post(f"/admin/assets/{aid}/update", json={"real_person": False}).json()["ok"]
    assert not srv._is_real_person(srv.library.get(aid))
    assert client.post(f"/admin/assets/{aid}/update", json={"public": True}).json()["ok"]


def test_marking_refuses_public_in_the_same_breath_and_non_models(srv, client):
    aid = _admin(client, _folder(), real_person=False)["id"]
    r = client.post(f"/admin/assets/{aid}/update", json={"real_person": True, "public": True}).json()
    assert r["ok"] is False and not srv._is_real_person(srv.library.get(aid))
    srv.library.upsert("x.png", kind="image", scope="dan/agents/builder", source="cache://x.png", filename="x.png")
    r = client.post("/admin/assets/x.png/update", json={"real_person": True}).json()
    assert r["ok"] is False and "model" in r["error"]
