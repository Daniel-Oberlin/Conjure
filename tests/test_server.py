"""Integration tests for the world-server endpoints (the seams our MCP tools + client depend on),
with external services faked. No network, no keys, no LLM."""

import base64
import json
from pathlib import Path
import struct
import time

import pytest

from conftest import ASSET_RECORD, FakeAssetResolver

from conjure.schema import Patch


def _entities(client):
    return client.get("/world").json()["entities"]


def test_patch_endpoint_applies_and_returns_rev(client):
    r = client.post("/patch", json={"ops": [{"op": "add", "entity": {
        "id": "box", "components": {"geometry": {"primitive": "box"}}}}]})
    assert r.status_code == 200 and r.json()["rev"] == 1
    assert any(e["id"] == "box" for e in _entities(client))


def test_place_asset_normalizes_to_size_and_sits_on_floor(srv, client):
    srv.resolver = FakeAssetResolver(record=ASSET_RECORD)
    r = client.post("/place_asset", json={"query": "oak tree", "size_m": 8, "position": [0, 0, -3]})
    assert r.json()["ok"] is True
    asset = next(e for e in _entities(client) if "gltf-model" in e.get("components", {}))
    # bbox is 4 tall (max dim), size_m 8 → scale 2; min_y -2 → base offset +4 so the base sits at y=0.
    assert asset["components"]["gltf-model"] == "/assets/abc123def456.glb"
    assert asset["transform"]["scale"] == [2.0, 2.0, 2.0]
    assert asset["transform"]["position"] == [0.0, 4.0, -3.0]
    assert asset["meta"]["license"] == "CC-BY 3.0"


def test_place_asset_failure_leaves_no_garbage_entity(srv, client):
    srv.resolver = FakeAssetResolver(error=RuntimeError("403 Forbidden"))
    r = client.post("/place_asset", json={"query": "x", "size_m": 1})
    assert r.json()["ok"] is False and "403" in r.json()["error"]
    # The instant placeholder must have been removed — no leftover asset entity.
    assert not any(e["id"].startswith("ent_asset") for e in _entities(client))


def _procure(client, prompt="a red dragon", **extra) -> str:
    """Procure an image and return its id (the new decoupled first step)."""
    r = client.post("/images/generate", json={"prompt": prompt, **extra})
    assert r.json()["ok"] is True, r.json()
    return r.json()["image_id"]


def test_procurement_returns_id_without_touching_the_world(srv, client):
    before = len(_entities(client))
    body = client.post("/images/generate", json={"prompt": "a red dragon"}).json()
    assert body["ok"] and body["image_id"].endswith(".png") and body["url"].startswith("/assets/")
    assert body["provider"] == "Gemini"
    assert len(_entities(client)) == before              # no scene effect
    assert client.get(body["url"]).status_code == 200    # bytes actually cached + served


def test_place_image_takes_an_id_and_hangs_aspect_correct_plane(srv, client):
    image_id = _procure(client)
    r = client.post("/place_image", json={"image_id": image_id, "size_m": 1.0})
    assert r.json()["ok"] is True
    img = next(e for e in _entities(client) if e.get("components", {}).get("material", {}).get("src"))
    assert img["components"]["material"]["src"] == f"/assets/{image_id}"
    assert img["meta"]["generated"] is True and img["meta"]["image_id"] == image_id
    # 4x4 image → square plane (longest side = size_m).
    assert img["components"]["geometry"]["width"] == 1.0
    assert img["components"]["geometry"]["height"] == 1.0
    assert "billboard" not in img["components"]      # off by default


def test_place_image_billboard_adds_a_yaw_only_component(srv, client):
    # A free-standing billboard carries the client-side `billboard` component in yaw-only mode; each
    # headset aims it at its own camera, so no server-authored facing rotation is involved.
    r = client.post("/place_image", json={"image_id": _procure(client), "billboard": True}).json()
    assert r["ok"] is True
    img = next(e for e in _entities(client) if e["id"] == r["id"])
    assert img["components"]["billboard"] == {"yaw": True}


def test_place_image_billboard_rejects_on_surface(srv, client):
    # A wall-hung image stays flush to its wall — it can't also chase the viewer. Clean error, no silent drop.
    client.post("/space/capture", json={"client_id": "h1", "surfaces": [
        {"id": "real_wall_art_18", "semantic": "wall art", "position": [0.7, 1.72, -1.04],
         "rotation": [0.0, -41.0, 0.0], "extent": [0.5, 0.4]}]})
    r = client.post("/place_image", json={
        "image_id": _procure(client), "on_surface": "wall art 18", "billboard": True}).json()
    assert r["ok"] is False and "free-standing" in r["error"]


def test_place_image_on_surface_aligns_and_fits_the_frame(srv, client):
    # A wall-art frame at a known (upright) orientation and size.
    client.post("/space/capture", json={"client_id": "h1", "surfaces": [
        {"id": "real_wall_art_18", "semantic": "wall art", "position": [0.7, 1.72, -1.04],
         "rotation": [0.0, -41.0, 0.0], "extent": [0.5, 0.4]}]})
    image_id = _procure(client)
    r = client.post("/place_image", json={"image_id": image_id, "on_surface": "wall art 18"}).json()
    assert r["ok"] is True
    img = next(e for e in _entities(client) if e["id"] == r["id"])
    # faces the room interior = OPPOSITE the surface's outward normal, upright (no roll)
    from conjure.server import _forward
    rot = img["transform"]["rotation"]
    n = _forward([0.0, -41.0, 0.0])                            # surface outward normal
    cf = _forward(rot)                                         # photo's facing (+Z)
    assert all(abs(cf[i] + n[i]) < 0.05 for i in range(3)) and rot[2] == pytest.approx(0, abs=0.5)
    # fitted inside the 0.5 x 0.4 frame (square image ⇒ 0.4 x 0.4), not the default 1 m floating plane
    g = img["components"]["geometry"]
    assert g["width"] <= 0.5 + 1e-9 and g["height"] <= 0.4 + 1e-9 and max(g["width"], g["height"]) > 0.1
    # sits a couple cm in front of the surface (no z-fight), not exactly coplanar
    import math
    assert 0.01 < math.dist(img["transform"]["position"], [0.7, 1.72, -1.04]) < 0.05


def test_on_surface_image_re_anchors_when_the_surface_moves(srv, client):
    import math
    client.post("/space/capture", json={"client_id": "h1", "surfaces": [
        {"id": "real_wall_art_18", "semantic": "wall art", "position": [0.7, 1.72, -1.04],
         "rotation": [0.0, -41.0, 0.0], "extent": [0.5, 0.4]}]})
    r = client.post("/place_image", json={"image_id": _procure(client), "on_surface": "wall art 18"}).json()
    eid = r["id"]
    img = next(e for e in _entities(client) if e["id"] == eid)
    assert img["meta"]["on_surface"] == "real_wall_art_18"            # home surface recorded
    p0 = img["transform"]["position"]
    # re-capture: the surface moved ~0.7 m (a re-registration). The image must FOLLOW, not strand.
    client.post("/space/capture", json={"client_id": "h1", "surfaces": [
        {"id": "real_wall_art_18", "semantic": "wall art", "position": [1.2, 1.6, -0.5],
         "rotation": [0.0, -41.0, 0.0], "extent": [0.5, 0.4]}]})
    img2 = next(e for e in _entities(client) if e["id"] == eid)
    assert 0.01 < math.dist(img2["transform"]["position"], [1.2, 1.6, -0.5]) < 0.05   # ~2 cm off the NEW pose
    assert math.dist(img2["transform"]["position"], p0) > 0.3         # it actually moved with the surface


def test_reanchor_surface_images_repins_stranded_on_compose():
    import math
    from conjure.server import _reanchor_surface_images
    doc = {"entities": [
        {"id": "real_wall_5", "meta": {"real": True, "semantic": "wall"},
         "transform": {"position": [2.0, 1.5, 0.0], "rotation": [0.0, 90.0, 0.0]},
         "components": {"surface": {"extent": [1.0, 2.0]}}},
        {"id": "ent_image_x", "meta": {"on_surface": "real_wall_5", "image_id": "a.png"},
         "transform": {"position": [-9.0, -9.0, -9.0], "rotation": [0, 0, 0]},   # stranded (stale absolute pos)
         "components": {"geometry": {"primitive": "plane", "width": 0.5, "height": 0.5}}}]}
    _reanchor_surface_images(doc)
    img = doc["entities"][1]
    # content faces the room interior = OPPOSITE the wall's outward normal (+X → faces −X, yaw −90°), upright
    rot = img["transform"]["rotation"]
    assert rot[0] == pytest.approx(0, abs=0.5) and rot[1] == pytest.approx(-90, abs=0.5) and rot[2] == pytest.approx(0, abs=0.5)
    assert 0.01 < math.dist(img["transform"]["position"], [2.0, 1.5, 0.0]) < 0.05   # ~2 cm toward the room


def test_face_interior_faces_opposite_the_surface_normal_upright(srv):
    from conjure.server import _face_interior, _forward
    # content faces AWAY from the surface's (outward) normal — into the room — for any surface orientation
    for srot in ([0.0, 90.0, 0.0], [0.0, -41.0, 0.0], [90.0, 0.0, 0.0]):
        fr, n = _face_interior(srot), _forward(srot)
        assert all(abs(fr["forward"][i] + n[i]) < 0.02 for i in range(3))
    # a floor (normal down) → content faces UP; a vertical wall stays upright (no roll)
    assert _face_interior([90.0, 0.0, 0.0])["forward"][1] > 0.9
    assert _face_interior([0.0, 90.0, 0.0])["rotation"][2] == pytest.approx(0, abs=0.5)


def test_face_interior_aligns_flat_content_to_the_surface_rectangle(srv):
    # On an up-facing surface (a table yawed 30°) there's no gravity-up, so the image must align to the
    # SURFACE's own rectangle (its in-plane axis), not an arbitrary world axis that tilts it ~30°. The
    # image's up matches the surface's -Y (a 180° flip about vertical — +Y read consistently upside-down).
    from conjure.server import _face_interior, _local_axis
    tsrot = [90.0, 30.0, 0.0]
    fr = _face_interior(tsrot)
    content_up = _local_axis(fr["rotation"], (0.0, 1.0, 0.0))   # the image's up (its +Y) in world
    surf_axis = _local_axis(tsrot, (0.0, -1.0, 0.0))            # the table's -Y in-plane axis (rectangle edge)
    assert all(abs(content_up[i] - surf_axis[i]) < 0.02 for i in range(3))   # edges parallel, no tilt


def test_place_image_on_unknown_surface_errors(srv, client):
    image_id = _procure(client)
    r = client.post("/place_image", json={"image_id": image_id, "on_surface": "wall art 999"}).json()
    assert r["ok"] is False and "surface" in r["error"]


def test_place_image_unknown_id_errors(srv, client):
    assert client.post("/place_image", json={"image_id": "nope.png"}).json()["ok"] is False


# --- external asset import (POST /library/import) --------------------------------------------------

def _import(client, filename, data, dry_run=False, **hints):
    import base64
    return client.post("/library/import", json={"dry_run": dry_run, "items": [
        {"filename": filename, "data_b64": base64.b64encode(data).decode(), "hints": hints}]}).json()


def test_import_catalogs_an_image_and_is_dedup_by_content(srv, client):
    from conftest import TINY_PNG
    out = _import(client, "sunset.png", TINY_PNG)
    assert out["ok"] and out["imported"] == 1
    aid = out["results"][0]["id"]
    row = srv.library.get(aid)
    assert row and row["kind"] == "image" and row["width"] == 4 and row["height"] == 4
    assert row["source"] == f"cache://{aid}" and (srv.ASSET_CACHE / aid).exists()
    # Re-importing the same bytes returns the SAME id (content-addressed) — no duplicate row.
    again = _import(client, "sunset-copy.png", TINY_PNG)
    assert again["results"][0]["id"] == aid and srv.library.count() == 1


def test_import_dry_run_writes_nothing(srv, client):
    from conftest import TINY_PNG
    out = _import(client, "x.png", TINY_PNG, dry_run=True)
    assert out["ok"] and out["results"][0]["dry_run"] is True and out["results"][0]["kind"] == "image"
    assert srv.library.count() == 0                       # nothing catalogued


def test_import_rejects_unrecognized_file(srv, client):
    out = _import(client, "notes.txt", b"just text")
    assert out["imported"] == 0 and out["failed"] == 1
    assert out["results"][0]["ok"] is False


def test_import_tags_stereo_and_place_image_renders_per_eye(srv, client):
    from conftest import WIDE_PNG                          # 8x4 → each SBS eye is 4x4 (square)
    aid = _import(client, "beach.png", WIDE_PNG, stereo="sbs")["results"][0]["id"]
    assert _stereo_of(srv.library.get(aid)) == "sbs"
    # Placing it auto-detects stereo (no explicit arg): the plane fits the PER-EYE aspect (square,
    # not the packed 2:1) and carries the client-side `stereo` component.
    r = client.post("/place_image", json={"image_id": aid, "size_m": 1.0}).json()
    img = next(e for e in _entities(client) if e["id"] == r["id"])
    assert img["components"]["stereo"] == {"layout": "sbs"}
    g = img["components"]["geometry"]
    assert g["width"] == 1.0 and g["height"] == 1.0       # per-eye 4x4 → square, not 2:1


def test_place_image_billboard_and_stereo_compose(srv, client):
    # A free-standing stereo photo you can walk around: both components ride the same entity.
    aid = _import(client, "trail.png", __import__("conftest").WIDE_PNG, stereo="sbs")["results"][0]["id"]
    r = client.post("/place_image", json={"image_id": aid, "billboard": True}).json()
    img = next(e for e in _entities(client) if e["id"] == r["id"])
    assert img["components"]["billboard"] == {"yaw": True}
    assert img["components"]["stereo"] == {"layout": "sbs"}
    # billboard is still free-standing only, even for a stereo image.
    bad = client.post("/space/capture", json={"client_id": "h1", "surfaces": [
        {"id": "real_wall_art_1", "semantic": "wall art", "position": [0, 1.5, -1],
         "rotation": [0, 0, 0], "extent": [0.5, 0.4]}]})
    assert bad.status_code == 200
    err = client.post("/place_image", json={
        "image_id": aid, "on_surface": "wall art 1", "billboard": True}).json()
    assert err["ok"] is False and "free-standing" in err["error"]


def test_stereo_refused_on_a_generated_image(srv, client):
    # The footgun: forcing stereo onto a generated (mono) image splits it into mismatched halves.
    gen = _procure(client)                                 # a generated image (op="generate")
    r = client.post("/place_image", json={"image_id": gen, "stereo": "sbs"}).json()
    assert r["ok"] is False and "generated" in r["error"] and "stereo" in r["error"]


def test_stereo_forced_ok_on_an_imported_untagged_image(srv, client):
    # An imported image with no stereo tag is plausibly a real pair — forcing stereo IS allowed.
    from conftest import WIDE_PNG
    aid = _import(client, "plain.png", WIDE_PNG)["results"][0]["id"]   # no stereo hint → untagged
    assert _stereo_of(srv.library.get(aid)) is None
    r = client.post("/place_image", json={"image_id": aid, "stereo": "sbs"}).json()
    assert r["ok"] is True
    img = next(e for e in _entities(client) if e["id"] == r["id"])
    assert img["components"]["stereo"] == {"layout": "sbs"}


def _stereo_of(row):
    import json
    return json.loads(row.get("attributes") or "{}").get("stereo")


def test_fit_dims_uses_per_eye_aspect_for_stereo(srv):
    from conjure.server import ImageRecord
    rec = ImageRecord(id="x.png", url="/assets/x.png", w=8, h=4, provider="", model="", prompt="", op="")
    frame = [2.0, 2.0]                                    # a square frame
    # Mono 8x4 (2:1) fills the frame width-limited → 2.0 x 1.0.
    assert srv._fit_dims(rec, frame) == (2.0, 1.0)
    # SBS: per-eye is 4x4 (square) → fills the square frame fully, not squeezed to 2:1.
    assert srv._fit_dims(rec, frame, "sbs") == (2.0, 2.0)


def test_first_eye_crops_the_stereo_pair_to_one_view(srv):
    import io

    from PIL import Image
    from conftest import WIDE_PNG                          # 8x4
    with Image.open(io.BytesIO(srv._first_eye(WIDE_PNG, "sbs"))) as im:
        assert im.size == (4, 4)                           # left half
    with Image.open(io.BytesIO(srv._first_eye(WIDE_PNG, "tb"))) as im:
        assert im.size == (8, 2)                           # top half


def test_opaque_image_is_not_marked_transparent(srv, client):
    eid = client.post("/place_image", json={"image_id": _procure(client)}).json()["id"]
    mat = next(e for e in _entities(client) if e["id"] == eid)["components"]["material"]
    assert mat["transparent"] is False


def test_transparent_image_renders_with_transparency(srv, client):
    from conftest import FakeOpenAIImageGenerator
    srv.image_generators = {"Gemini": srv.image_generators["Gemini"], "Chat": FakeOpenAIImageGenerator()}
    gen = client.post("/images/generate", json={"prompt": "a star", "transparent": True}).json()
    assert gen["ok"]
    eid = client.post("/place_image", json={"image_id": gen["image_id"]}).json()["id"]
    mat = next(e for e in _entities(client) if e["id"] == eid)["components"]["material"]
    assert mat["transparent"] is True   # alpha image → plane renders with transparency on


def test_edit_image_updates_in_place(srv, client):
    eid = client.post("/place_image", json={"image_id": _procure(client)}).json()["id"]
    before = next(e for e in _entities(client) if e["id"] == eid)["components"]["material"]["src"]
    r = client.post("/edit_image", json={"id": eid, "prompt": "add a moon"})
    assert r.json()["ok"] is True
    after = next(e for e in _entities(client) if e["id"] == eid)
    assert after["components"]["material"]["src"] != before     # the texture swapped
    assert after["meta"]["image_id"] == r.json()["image_id"]     # meta tracks the new image


def test_outpaint_widens_the_plane(srv, client):
    eid = client.post("/place_image", json={"image_id": _procure(client), "size_m": 1.0}).json()["id"]
    r = client.post("/outpaint_image", json={"id": eid})
    assert r.json()["ok"] is True
    geo = next(e for e in _entities(client) if e["id"] == eid)["components"]["geometry"]
    assert geo["width"] == 2.0  # fake edit returns an 8x4 (2:1) image, height 1.0 → width 2.0


def test_edit_unknown_entity_errors(srv, client):
    assert client.post("/edit_image", json={"id": "nope", "prompt": "x"}).json()["ok"] is False


def test_set_skybox_takes_an_id(srv, client):
    r = client.post("/images/skybox", json={"prompt": "a sunset beach"})
    assert r.json()["ok"] is True
    assert client.post("/set_skybox", json={"image_id": r.json()["image_id"]}).json()["ok"] is True
    sky = client.get("/world").json()["environment"]["sky"]
    assert sky["src"] == f"/assets/{r.json()['image_id']}"


def test_generated_image_is_cataloged(srv, client):
    iid = client.post("/images/generate", json={"prompt": "a red dragon"}).json()["image_id"]
    cat = srv.library.get(iid)
    assert cat and cat["kind"] == "image" and cat["prompt"] == "a red dragon" and cat["provider"] == "Gemini"


def test_generated_image_is_embedded_when_embedder_present(srv, client):
    from conjure.embeddings import FakeEmbedder

    if not srv.library.has_vectors:
        pytest.skip("sqlite-vec not available")
    srv.embedder = FakeEmbedder(dim=8)
    iid = client.post("/images/generate", json={"prompt": "a red dragon"}).json()["image_id"]
    cat = srv.library.get(iid)
    assert cat["embed_model"] == "fake" and cat["embed_dim"] == 8         # vector written through
    hits = srv.library.vector_search(srv.embedder.embed_image(b"anything"))
    assert any(h["id"] == iid for h in hits)                              # and it's searchable


async def test_background_embed_lands_after_return(srv):
    """In prod mode the embed runs off the request path: scheduled, not done on return; lands once
    awaited. (exact/FTS still match the asset immediately — only its vector is briefly eventual.)"""
    import asyncio

    from conjure.embeddings import FakeEmbedder

    if not srv.library.has_vectors:
        pytest.skip("sqlite-vec not available")
    srv.embedder = FakeEmbedder(dim=8)
    srv._EMBED_BACKGROUND = True
    srv.library.upsert("x.png", kind="image", prompt="x")

    srv._embed_asset("x.png", text="x")                       # returns immediately (schedules a task)
    assert srv.library.get("x.png")["embed_model"] is None    # not embedded yet — it's off-path
    await asyncio.gather(*srv._embed_tasks)                    # let the background embed complete
    assert srv.library.get("x.png")["embed_model"] == "fake"  # vector landed after the return


def test_image_metadata_survives_restart(srv, client):
    iid = client.post("/images/skybox", json={"prompt": "a sunset beach"}).json()["image_id"]
    srv.IMAGES.clear()                       # simulate a restart: in-memory store gone, catalog persists
    rec, _, err = srv._get_image(iid)
    assert err is None
    assert rec.provider == "Gemini" and rec.prompt == "a sunset beach"  # recovered, not "?"


def test_placed_model_is_cataloged(srv, client):
    srv.resolver = FakeAssetResolver(record=ASSET_RECORD)
    client.post("/place_asset", json={"query": "oak tree", "size_m": 2})
    cat = srv.library.get(f"{ASSET_RECORD.hash}.glb")
    assert cat and cat["kind"] == "model" and cat["query"] == "oak tree"
    assert cat["licence"] == ASSET_RECORD.licence and cat["use_count"] == 1


def test_update_asset_sets_fields_kind_and_alias(srv, client):
    iid = client.post("/images/generate", json={"prompt": "a shiba inu"}).json()["image_id"]
    r = client.post("/update_asset", json={"id": iid, "notes": "my default dog", "favorite": True,
                                           "kind": "photo", "default_for": "dog"})
    assert r.json()["ok"] is True
    cat = srv.library.get(iid)
    assert cat["notes"] == "my default dog" and cat["favorite"] == 1 and cat["kind"] == "photo"
    assert srv.library.resolve_alias("dog") == iid      # alias pinned → reuse override


def test_update_asset_unknown_errors(srv, client):
    assert client.post("/update_asset", json={"id": "nope.png", "notes": "x"}).json()["ok"] is False


def test_update_asset_out_of_scope_is_refused(srv, client):
    iid = client.post("/images/generate", json={"prompt": "x"}).json()["image_id"]  # scope private/builder
    r = client.post("/update_asset", json={"id": iid, "scope": "private/dungeonmaster", "notes": "z"})
    assert r.json()["ok"] is False and "scope" in r.json()["error"]


def test_delete_asset_removes_from_catalog(srv, client):
    iid = client.post("/images/generate", json={"prompt": "a red dragon"}).json()["image_id"]
    assert client.post("/delete_asset", json={"id": iid}).json()["ok"] is True
    assert srv.library.get(iid) is None
    assert client.post("/delete_asset", json={"id": iid}).json()["ok"] is False   # gone now


def _set_session_public(srv, public):
    """Set the LIVE session's visibility (§8.2) — visibility now lives on the session, not the world."""
    scope, sid = srv.active_scope, srv.active_sid
    meta = srv.sessions.load_meta(scope, sid) if srv.sessions.exists(scope, sid) else {}
    meta["public"] = public
    srv.sessions.save_meta(scope, sid, meta)


def test_public_uses_public_on_placement(srv, client):
    # build in a PRIVATE session → a new image inherits private
    _set_session_public(srv, False)
    iid = client.post("/images/generate", json={"prompt": "a pear"}).json()["image_id"]
    assert srv.library.get(iid)["public"] == 0
    # placing it while the session is still private is a no-op (no publish, no notice)
    assert "notice" not in client.post("/place_image", json={"image_id": iid}).json()
    assert srv.library.get(iid)["public"] == 0
    # now the session is public → placing the private asset publishes it + notices
    _set_session_public(srv, True)
    r = client.post("/place_image", json={"image_id": iid}).json()
    assert r["ok"] and "notice" in r and srv.library.get(iid)["public"] == 1


def test_public_uses_public_on_make_world_public(srv, client):
    _set_session_public(srv, False)
    iid = client.post("/images/generate", json={"prompt": "a pear"}).json()["image_id"]   # private (inherited)
    client.post("/place_image", json={"image_id": iid})                                   # placed in the private session
    assert srv.library.get(iid)["public"] == 0
    # flip the session public (via the world-visibility surface) → its private assets get published + reported
    r = client.post("/worlds/visibility", json={"public": True, "scope": "daniel/agents/builder"}).json()
    assert r["ok"] and r["published_assets"] == ["a pear"]
    assert srv.library.get(iid)["public"] == 1


def test_new_asset_inherits_active_session_visibility(srv, client):
    # made while a PRIVATE session is active ⇒ the asset is private
    _set_session_public(srv, False)
    iid = client.post("/images/generate", json={"prompt": "a pear"}).json()["image_id"]
    assert srv.library.get(iid)["public"] == 0
    # regenerated while a PUBLIC session is active ⇒ public
    srv.library.delete(iid)
    _set_session_public(srv, True)
    jid = client.post("/images/generate", json={"prompt": "a pear"}).json()["image_id"]
    assert jid == iid and srv.library.get(jid)["public"] == 1
    # a re-procure must NOT silently undo an explicit later choice (inheritance is first-insert only)
    srv.library.update(jid, public=False)
    client.post("/images/generate", json={"prompt": "a pear"})
    assert srv.library.get(jid)["public"] == 0


def test_generated_asset_belongs_to_the_caller_not_default(srv, client):
    # guest generates an image → it's owned by GUEST's scope (X-Conjure-Scope), not the default user
    iid = client.post("/images/generate", json={"prompt": "a stone bridge"},
                      headers={"X-Conjure-Scope": "guest/agents/builder"}).json()["image_id"]
    assert srv.library.get(iid)["scope"] == "guest/agents/builder"
    # ...so guest can curate it — making it private now passes the scope check (the reported bug)
    r = client.post("/update_asset", json={"id": iid, "public": False,
                                           "scope": "guest/agents/builder"}).json()
    assert r["ok"] and srv.library.get(iid)["public"] == 0
    # a different user still can't change it
    assert client.post("/update_asset", json={"id": iid, "public": True,
                                              "scope": "daniel/agents/builder"}).json()["ok"] is False


def test_query_assets_is_scoped_and_read_only(srv, client):
    pub = client.post("/images/generate", json={"prompt": "a red dragon"}).json()["image_id"]
    rows = client.post("/query_assets", json={"sql": "SELECT COUNT(*) AS n FROM assets"}).json()
    assert rows["ok"] and rows["rows"][0]["n"] >= 1
    # builder also has a PRIVATE asset
    srv.library.upsert("secret.png", kind="image", scope=srv.active_scope, label="secret", public=0)
    # a different scope sees builder's PUBLIC asset (cross-scope public reads) but NOT the private one
    other = client.post("/query_assets", json={
        "sql": "SELECT id FROM assets", "scope": "friend/agents/builder"}).json()
    ids = {r["id"] for r in other["rows"]}
    assert pub in ids and "secret.png" not in ids
    # writes are rejected
    assert client.post("/query_assets", json={"sql": "DELETE FROM assets"}).json()["ok"] is False


def test_library_search_returns_tiered_candidates(srv, client):
    iid = client.post("/images/generate", json={"prompt": "a red dragon"}).json()["image_id"]
    r = client.post("/library/search", json={"query": "a red dragon"}).json()
    assert r["ok"] and r["confidence_tier"] == "strong"          # exact intent match
    assert any(c["id"] == iid for c in r["candidates"])
    assert client.post("/library/search", json={"query": "nonexistent thing"}).json()["confidence_tier"] == "none"


def test_place_cached_asset_reuses_a_model(srv, client, tmp_path):
    srv.resolver = FakeAssetResolver(record=ASSET_RECORD)
    client.post("/place_asset", json={"query": "oak tree", "size_m": 2})   # catalogs the model
    (tmp_path / f"{ASSET_RECORD.hash}.glb").write_bytes(b"glTF" + bytes(8))  # its bytes in the cache
    r = client.post("/place_cached_asset", json={"id": f"{ASSET_RECORD.hash}.glb", "size_m": 2}).json()
    assert r["ok"] is True
    ent = next(e for e in _entities(client) if e["id"] == r["id"])
    assert ent["components"]["gltf-model"] == f"/assets/{ASSET_RECORD.hash}.glb"
    assert ent["transform"]["scale"] == [0.5, 0.5, 0.5]          # bbox 4 tall, size_m 2 → scale 0.5


def _poly_collection(root):
    import zipfile
    root.mkdir()
    with zipfile.ZipFile(root / "Animal Kit.undefined-glb.zip", "w") as zf:
        zf.writestr("Beagle.glb", b"glTF" + bytes(40) + b"beagle")
        zf.writestr("Cow.glb", b"glTF" + bytes(40) + b"cow")
    (root / "Tree by Quaternius - 2paAm1ja4w.glb").write_bytes(b"glTF" + bytes(40) + b"tree")
    return root


def test_one_library_search_also_covers_the_poly_pizza_collection(srv, client, tmp_path):
    """docs/specs/library.md §3a — one search, so the assistant never chooses between two catalogues."""
    from conjure.assets import AssetResolver
    srv.resolver = AssetResolver(None, srv.ASSET_CACHE, local_dir=_poly_collection(tmp_path / "pp"))
    r = client.post("/library/search", json={"query": "beagle"}).json()
    assert [c["label"] for c in r["collection"]] == ["Beagle"]
    assert r["collection"][0]["id"] == "polypizza:Animal Kit.undefined-glb.zip#Beagle.glb"
    assert r["confidence_tier"] == "strong", "an exact name in the collection is safe to place"
    animals = client.post("/library/search", json={"query": "animals"}).json()["collection_packs"]
    assert animals == [{"pack": "Animal Kit", "count": 2, "titles": ["Beagle", "Cow"]}]
    assert "collection" not in client.post("/library/search", json={"query": "beagle", "kind": "image"}).json()


def test_a_collection_model_is_placed_by_id_and_is_a_library_asset_from_then_on(srv, client, tmp_path):
    from conjure.assets import AssetResolver
    srv.resolver = AssetResolver(None, srv.ASSET_CACHE, local_dir=_poly_collection(tmp_path / "pp"))
    cid = client.post("/library/search", json={"query": "beagle"}).json()["collection"][0]["id"]
    r = client.post("/place_cached_asset", json={"id": cid, "size_m": 0.5}).json()
    assert r["ok"] is True and r["title"] == "Beagle"
    ent = next(e for e in _entities(client) if e["id"] == r["id"])
    assert ent["components"]["gltf-model"] == f"/assets/{r['image_id']}"
    again = client.post("/library/search", json={"query": "beagle"}).json()
    assert r["image_id"] in [c["id"] for c in again["candidates"]], "now in the library"
    assert again["collection"] == [], "and listed once, as the library asset — not twice"
    gone = client.post("/place_cached_asset", json={"id": "polypizza:nope.glb"}).json()
    assert gone["ok"] is False and "collection" in gone["error"]


# ---- figures: a rigged model is placed at LIFE SIZE, not normalized -----------------------------
# Field finding 2026-09-01 (docs/backlogs/figures.md). Normalizing every human to TARGET_SIZE_M erases
# the one dimension that carries meaning — a child, an adult and a giant all arrive the same height.

def _rigged_glb(height=1.757):
    """A minimal but valid GLB carrying one SKINNED primitive `height` metres tall."""
    doc = {"scenes": [{"nodes": [0]}], "scene": 0,
           "nodes": [{"mesh": 0, "skin": 0}], "skins": [{"joints": [0]}],
           "meshes": [{"primitives": [{"attributes": {"POSITION": 0}}]}],
           "accessors": [{"min": [-0.6, -0.013, -0.17], "max": [0.6, height - 0.013, 0.23]}]}
    body = json.dumps(doc).encode()
    body += b" " * (-len(body) % 4)
    return (b"glTF" + struct.pack("<II", 2, 12 + 8 + len(body))
            + struct.pack("<II", len(body), 0x4E4F534A) + body)


def _catalog_figure(srv, client, tmp_path, height=1.757):
    """Import a rigged GLB through the real ingest path and return its asset id."""
    r = client.post("/library/import", json={"items": [
        {"filename": "grace.glb",
         "data_b64": base64.b64encode(_rigged_glb(height)).decode(), "hints": {}}]}).json()
    assert r["results"][0]["ok"] is True, r
    return r["results"][0]["id"]


def test_a_rigged_model_keeps_its_authored_life_size(srv, client, tmp_path):
    aid = _catalog_figure(srv, client, tmp_path)
    r = client.post("/place_cached_asset", json={"id": aid, "position": [0, 0, -2.5]}).json()
    assert r["ok"] is True
    ent = next(e for e in _entities(client) if e["id"] == r["id"])
    assert ent["transform"]["scale"] == [1.0, 1.0, 1.0], "a figure must not be rescaled"
    assert ent["transform"]["position"][1] == pytest.approx(0.013)   # feet land on the floor
    assert ent["meta"]["rigged"] is True


def test_a_composed_capture_arrives_with_its_wardrobe_already_switched_off(srv, client, tmp_path):
    """A composed capture carries the parts the SOURCE had switched off, so they can be switched back on.

    Placing one without applying that draws every variant at once: Alice arrived in the headset with two
    heads of hair superimposed and a spare pair of underwear, which is not a defect in the asset — it is
    the asset being complete and nobody telling the client which half to show. The import already
    recorded `parts_hidden`; nothing read it.
    """
    aid = _catalog_figure(srv, client, tmp_path)
    srv.library.upsert(aid, attributes={"parts_hidden": ["Side_Swept", "Underwear_Bottoms"]})
    r = client.post("/place_cached_asset", json={"id": aid}).json()
    ent = next(e for e in _entities(client) if e["id"] == r["id"])
    assert json.loads(ent["components"]["figure-parts"]["hidden"]) == \
        ["Side_Swept", "Underwear_Bottoms"], "hidden from the first frame, not after a dress call"
    assert ent["components"]["gltf-model"].endswith(aid), "and the model is still there"


def test_a_figure_with_nothing_switched_off_gets_no_parts_component(srv, client, tmp_path):
    """Most figures have no wardrobe state to carry, and an empty component is noise the client would
    still have to parse — `dress_figure` creates it when there is something to say."""
    aid = _catalog_figure(srv, client, tmp_path)
    r = client.post("/place_cached_asset", json={"id": aid}).json()
    ent = next(e for e in _entities(client) if e["id"] == r["id"])
    assert "figure-parts" not in ent["components"]


def test_an_explicit_size_on_a_figure_means_HEIGHT_not_largest_extent(srv, client, tmp_path):
    """A T-posed figure's arm span rivals its height and a seated one's exceeds it, so max(size) sizes
    by the wrong axis. Asking for 3.5 m means 3.5 m TALL."""
    aid = _catalog_figure(srv, client, tmp_path)
    r = client.post("/place_cached_asset", json={"id": aid, "size_m": 3.514}).json()
    ent = next(e for e in _entities(client) if e["id"] == r["id"])
    assert ent["transform"]["scale"][1] == pytest.approx(2.0, rel=1e-3)


def test_a_figure_whose_height_is_not_metric_is_normalized_anyway(srv, client, tmp_path):
    """Life size is only meaningful when the file is authored in metres. Measured in the library: one
    `Animated Woman` comes out 4.8 m and another 0.37 m — units artifacts, not authored choices, and
    "keep native size" would place a giant and a doll."""
    aid = _catalog_figure(srv, client, tmp_path, height=4.82)
    r = client.post("/place_cached_asset", json={"id": aid}).json()
    ent = next(e for e in _entities(client) if e["id"] == r["id"])
    assert ent["meta"]["rigged"] is True
    assert ent["transform"]["scale"][1] == pytest.approx(1.8 / 4.82, rel=1e-3), "normalized by HEIGHT"
    # ...and an explicit size still wins, as it does for a figure that is authored metric.
    r2 = client.post("/place_cached_asset", json={"id": aid, "size_m": 2.0}).json()
    ent2 = next(e for e in _entities(client) if e["id"] == r2["id"])
    assert ent2["transform"]["scale"][1] == pytest.approx(2.0 / 4.82, rel=1e-3)


def test_an_unrigged_model_still_normalizes(srv, client, tmp_path):
    # The complement — props keep the old behaviour exactly.
    srv.resolver = FakeAssetResolver(record=ASSET_RECORD)
    client.post("/place_asset", json={"query": "oak tree", "size_m": 2})
    (tmp_path / f"{ASSET_RECORD.hash}.glb").write_bytes(b"glTF" + bytes(8))
    r = client.post("/place_cached_asset", json={"id": f"{ASSET_RECORD.hash}.glb"}).json()
    ent = next(e for e in _entities(client) if e["id"] == r["id"])
    assert ent["transform"]["scale"] == [0.45, 0.45, 0.45]   # bbox 4 tall, default TARGET_SIZE_M 1.8


def test_place_cached_asset_rejects_non_model(srv, client):
    iid = client.post("/images/generate", json={"prompt": "x"}).json()["image_id"]
    r = client.post("/place_cached_asset", json={"id": iid}).json()
    assert r["ok"] is False and "not a model" in r["error"]


def test_update_asset_relabels_and_rejects(srv, client):
    # an X-wing wrongly cataloged under "starship enterprise"
    srv.resolver = FakeAssetResolver(record=ASSET_RECORD)
    client.post("/place_asset", json={"query": "starship enterprise", "size_m": 2})
    mid = f"{ASSET_RECORD.hash}.glb"
    assert client.post("/library/search", json={"query": "starship enterprise"}).json()["confidence_tier"] == "strong"
    r = client.post("/update_asset", json={"id": mid, "label": "X-Wing", "reject_for": "starship enterprise"})
    assert r.json()["ok"] is True
    assert srv.library.get(mid)["label"] == "X-Wing"            # relabeled
    after = client.post("/library/search", json={"query": "starship enterprise"}).json()
    assert not any(c["id"] == mid for c in after["candidates"])  # excluded after reject


def test_library_reindex_embeds_missing_assets(srv, client, tmp_path):
    import io

    from PIL import Image

    from conjure.embeddings import FakeEmbedder
    if not srv.library.has_vectors:
        pytest.skip("sqlite-vec not available")
    srv.embedder = FakeEmbedder(dim=8)
    buf = io.BytesIO()
    Image.new("RGB", (8, 8), "red").save(buf, "PNG")
    (tmp_path / "img.png").write_bytes(buf.getvalue())              # bytes the image embed reads
    srv.library.upsert("img.png", kind="image", filename="img.png", prompt="a red square")
    srv.library.upsert("oak.glb", kind="model", filename="oak.glb", label="Oak Tree", query="oak")

    r = client.post("/library/reindex", json={}).json()
    assert r["ok"] and r["queued"] == 1                            # only the image (visual)
    assert srv.library.get("img.png")["embed_model"] == "fake"     # image embedded from pixels
    assert srv.library.get("oak.glb")["embed_model"] is None       # models are NOT vector-embedded


def test_library_reindex_clears_stale_model_vectors(srv, client):
    from conjure.embeddings import FakeEmbedder
    if not srv.library.has_vectors:
        pytest.skip("sqlite-vec not available")
    srv.embedder = FakeEmbedder(dim=8)
    srv.library.upsert("m.glb", kind="model", label="Oak Tree")
    # A stale model-TITLE vector: derived from words, so a different similarity scale, so it dominates
    # a text query and has to go. Which is a fact about the vector, not about the row it sits on.
    srv.library.add_embedding("m.glb", [1.0] + [0.0] * 7, "fake", source="text")
    assert srv.library.get("m.glb")["embed_model"] == "fake"
    r = client.post("/library/reindex", json={}).json()
    assert r["cleared"] >= 1
    assert srv.library.get("m.glb")["embed_model"] is None          # purged from the visual index


def test_library_reindex_KEEPS_a_figures_rendered_thumbnail_vector(srv, client):
    """The bug this provenance column exists to end. `describe_figures --embed` renders a figure in
    Blender and embeds the render — an image vector, on a `model` row. The sweep used to ask the row's
    KIND, see "model", and delete it, so every reindex silently undid the September backfill and the
    figures stopped being findable by look until someone ran it again."""
    from conjure.embeddings import FakeEmbedder
    if not srv.library.has_vectors:
        pytest.skip("sqlite-vec not available")
    srv.embedder = FakeEmbedder(dim=8)
    srv.library.upsert("jane.glb", kind="model", label="Jane")
    srv.library.add_embedding("jane.glb", [1.0] + [0.0] * 7, "fake", source="image")

    r = client.post("/library/reindex", json={}).json()
    assert r["ok"]
    assert srv.library.get("jane.glb")["embed_model"] == "fake", "a render survives the sweep"
    assert srv.library.get("jane.glb")["embed_from"] == "image"
    # ...but reindex still cannot MAKE one: it has pixels for an image asset and none for a model.
    assert "jane.glb" not in [a["id"] for a in srv.library.assets_missing_embedding()]


def test_library_reindex_without_embedder_errors(srv, client):
    assert client.post("/library/reindex", json={}).json()["ok"] is False  # embedder is None by default


def test_caption_backfills_labels_and_makes_them_keyword_searchable(srv, client, tmp_path):
    import io

    from PIL import Image

    from conjure.captioner import FakeCaptioner
    srv.captioner = FakeCaptioner()
    buf = io.BytesIO()
    Image.new("RGB", (8, 8), "red").save(buf, "PNG")
    (tmp_path / "bare.png").write_bytes(buf.getvalue())
    srv.library.upsert("bare.png", kind="image", filename="bare.png")   # no label
    srv.library.upsert("kept.png", kind="image", filename="kept.png", label="a red dragon")

    r = client.post("/library/caption", json={}).json()
    assert r["ok"] and r["queued"] == 1                                  # only the bare one
    cap = srv.library.get("bare.png")["label"]
    assert cap and cap.startswith("image ")                              # fake caption stored as label
    assert srv.library.get("kept.png")["label"] == "a red dragon"        # existing label untouched
    token = cap.split()[-1]                                              # the unique hex in the caption
    assert any(c["id"] == "bare.png" for c in srv.library.search(token))  # keyword-searchable now


def test_caption_without_captioner_errors(srv, client):
    assert client.post("/library/caption", json={}).json()["ok"] is False  # captioner None by default


def test_retag_skyboxes_makes_them_findable_by_kind(srv, client):
    srv.library.upsert("pano.png", kind="image", scope=srv.DEFAULT_SCOPE, width=2100, height=900,
                       prompt="a sunset beach")
    r = client.post("/library/retag-skyboxes", json={}).json()
    assert r["ok"] and r["retagged"] == 1
    assert srv.library.get("pano.png")["kind"] == "skybox"
    res = client.post("/library/search", json={"query": "a sunset beach", "kind": "skybox"}).json()
    assert any(c["id"] == "pano.png" for c in res["candidates"])  # now found specifically as a skybox


def test_asset_in_agent_scope_walls_reuse_by_id_by_agent():
    # The by-id guard (place_cached_asset / _get_image) mirrors the catalog's hard agent wall.
    from conjure import server as S
    tok = S._caller_scope.set("daniel/agents/builder")
    try:
        assert S._asset_in_agent_scope({"scope": "daniel/agents/builder", "public": 0})     # own private
        assert S._asset_in_agent_scope({"scope": "friend/agents/builder", "public": 1})     # same agent, public
        assert not S._asset_in_agent_scope({"scope": "friend/agents/builder", "public": 0}) # same agent, other user, private
        assert not S._asset_in_agent_scope({"scope": "daniel/agents/outdoor", "public": 1}) # other agent, even public
        assert not S._asset_in_agent_scope(None)
    finally:
        S._caller_scope.reset(tok)


def test_set_grounded_skybox_marks_the_env(srv, client):
    r = client.post("/images/grounded_skybox", json={"prompt": "a meadow"})
    assert r.json()["ok"] is True
    assert client.post("/set_grounded_skybox", json={"image_id": r.json()["image_id"]}).json()["ok"] is True
    sky = client.get("/world").json()["environment"]["sky"]
    assert sky["src"] == f"/assets/{r.json()['image_id']}"
    assert sky["grounded"] is True and sky["height"] == 1.6 and sky["radius"] == 30.0


def test_list_generators_reports_capabilities_and_defaults(srv, client):
    body = client.get("/images/generators").json()
    assert body["ok"] and [g["name"] for g in body["generators"]] == ["Gemini"]
    assert body["generators"][0]["vendor"] == "google"   # vendor surfaced for the LLM
    assert body["defaults"]["skybox"] == "Gemini"


def test_request_by_vendor_alias_routes(srv, client):
    from conftest import FakeOpenAIImageGenerator
    srv.image_generators = {"Gemini": srv.image_generators["Gemini"], "Chat": FakeOpenAIImageGenerator()}
    body = client.post("/images/generate", json={"prompt": "x", "generator": "OpenAI"}).json()
    assert body["ok"] and body["provider"] == "Chat"     # "OpenAI" → the Chat generator


def test_mediation_rejects_incapable_requested_generator(srv, client):
    # Register an OpenAI-like generator that can't outpaint.
    from conftest import FakeOpenAIImageGenerator
    srv.image_generators = {"Gemini": srv.image_generators["Gemini"], "Chat": FakeOpenAIImageGenerator()}
    image_id = _procure(client)
    r = client.post("/images/outpaint", json={"image_id": image_id, "generator": "Chat"})
    assert r.json()["ok"] is False and "outpaint" in r.json()["error"]


def test_transparency_steers_to_openai(srv, client):
    from conftest import FakeOpenAIImageGenerator
    srv.image_generators = {"Gemini": srv.image_generators["Gemini"], "Chat": FakeOpenAIImageGenerator()}
    body = client.post("/images/generate", json={"prompt": "a star", "transparent": True}).json()
    assert body["ok"] and body["provider"] == "Chat"


def test_disabled_when_no_image_generator(srv, client):
    srv.image_generators = {}
    assert client.post("/images/generate", json={"prompt": "x"}).json()["ok"] is False


def test_expected_routes_exist(srv):
    # Contract: the endpoints the MCP tools + client depend on must exist.
    paths = {getattr(r, "path", None) for r in srv.app.routes}
    for p in ("/", "/world", "/patch", "/place_asset", "/place_image", "/edit_image",
              "/outpaint_image", "/set_skybox", "/set_grounded_skybox",
              "/library/search", "/place_cached_asset", "/query_assets", "/update_asset",
              "/delete_asset", "/library/reindex", "/library/retag-skyboxes", "/library/caption",
              "/skybox_from_image", "/assets/{filename}", "/ws",
              "/images/generators", "/images/generate", "/images/skybox", "/images/grounded_skybox",
              "/images/edit", "/images/outpaint", "/images/skybox_from", "/space/capture", "/space/realign", "/reset",
              "/texture_surface", "/style_surface", "/tunnel"):
        assert p in paths, f"missing route {p}"


# --------------------------------------------------------------------------- space model

def test_space_unchanged_capture_is_not_rebroadcast(srv, client):
    # fix A: a settled room stops emitting patches — an identical re-capture makes NO new revision, so the
    # client isn't re-applying (and rebuilding) every surface every ~2 s (the "pops").
    body = {"client_id": "h1", "surfaces": [
        {"id": "real_wall_1", "semantic": "wall", "position": [0, 1, -2], "extent": [3, 2.4],
         "rotation": [0, 0, 0]}]}
    client.post("/space/capture", json=body)                          # first capture → adds the surface
    rev = client.get("/world").json()["rev"]
    client.post("/space/capture", json=body)                          # identical → within tolerance
    assert client.get("/world").json()["rev"] == rev         # no new patch broadcast
    body["surfaces"][0]["position"] = [0, 1, -2.1]           # 10 cm = sub-threshold drift (< 0.5 m)
    client.post("/space/capture", json=body)
    assert client.get("/world").json()["rev"] == rev         # drift ignored — seed doesn't churn (§7.4)
    body["surfaces"][0]["position"] = [0, 1, -2.7]           # 70 cm = a real relocation (> 0.5 m)
    client.post("/space/capture", json=body)
    assert client.get("/world").json()["rev"] > rev          # a real move DOES update


def test_recolouring_real_surfaces_shows_them_however_they_were_NAMED(srv, client):
    """The treatment that makes a recolour visible has to be decided on the surfaces actually hit, not
    on the phrase that named them. It used to be decided by the caller from the target string, so an
    exact id got it and 'wall' — which fans out to every wall — did not: the patch succeeded, the tool
    said so, and nothing appeared. That is the exact failure the surface tools exist to prevent."""
    client.post("/space/capture", json={"client_id": "h1", "surfaces": [
        {"id": "real_wall_1", "semantic": "wall", "position": [0, 1, -2], "extent": [3, 2.4]},
        {"id": "real_wall_2", "semantic": "wall", "position": [2, 1, 0], "extent": [3, 2.4],
         "rotation": [0, 90, 0]}]})

    # the fanned-out form: one semantic target, several surfaces, none of them named exactly
    client.post("/patch", json={"ops": [{"op": "update", "id": "wall",
                                         "set": {"components.material.color": "#123456"}}]})
    walls = [e for e in _entities(client) if e["id"].startswith("real_wall_")]
    assert len(walls) == 2
    for w in walls:
        mat = w["components"]["material"]
        assert mat["color"] == "#123456"
        assert mat["visible"] is True, "recoloured but still invisible — the bug"
        assert mat["src"] == ""

    # an explicit instruction in the same op is completed, never overruled
    client.post("/patch", json={"ops": [{"op": "update", "id": "real_wall_1",
                                         "set": {"components.material.color": "#654321",
                                                 "components.material.visible": False}}]})
    w1 = next(e for e in _entities(client) if e["id"] == "real_wall_1")
    assert w1["components"]["material"]["visible"] is False

    # and an ordinary entity is left exactly as asked
    client.post("/patch", json={"ops": [{"op": "add", "id": "cube", "entity": {"id": "cube"}}]})
    client.post("/patch", json={"ops": [{"op": "update", "id": "cube",
                                         "set": {"components.material.color": "red"}}]})
    cube = next(e for e in _entities(client) if e["id"] == "cube")
    assert "visible" not in cube["components"]["material"]
    assert "src" not in cube["components"]["material"]


def test_capture_authority_taken_over_only_when_stale(srv, client, monkeypatch):
    import conjure.server as S
    body = lambda cid: {"client_id": cid, "surfaces": [
        {"id": "real_wall_1", "semantic": "wall", "position": [0, 1, -2], "extent": [3, 2.4]}]}
    assert client.post("/space/capture", json=body("h1")).json()["ok"] is True     # h1 claims authority
    r = client.post("/space/capture", json=body("h2")).json()                      # h2 while h1 is live → refused
    assert r["ok"] is False and "authority" in r["error"]
    assert client.get("/world").json()["environment"]["captureAuthority"] == "h1"
    monkeypatch.setattr(S, "_authority_ts", S._authority_ts - S._AUTH_TTL - 1)   # h1 goes idle
    assert client.post("/space/capture", json=body("h2")).json()["ok"] is True     # h2 takes over the stale authority
    assert client.get("/world").json()["environment"]["captureAuthority"] == "h2"


def test_capture_ingest_creates_real_surfaces_and_boundary(srv, client):
    body = {"client_id": "h1",
            "surfaces": [{"id": "real_wall_1", "semantic": "wall", "position": [0, 1.2, -2],
                          "extent": [3, 2.4]}],
            "boundary": {"floorPolygon": [[0, 0], [3, 0], [3, 3], [0, 3]], "height": 2.6}}
    assert client.post("/space/capture", json=body).json()["ok"] is True
    e = next(e for e in _entities(client) if e["id"] == "real_wall_1")
    assert e["meta"]["real"] is True and e["meta"]["semantic"] == "wall"
    assert e["meta"]["friendly_id"] == 1                  # short id for annotations/voice reference
    env = client.get("/world").json()["environment"]
    assert env["spacePresentation"]["active"] is True
    assert env["captureAuthority"] == "h1"       # coordination + geometry sit BESIDE the presentation,
    assert env["boundary"]["height"] == 2.6      # not inside it — neither is a presentation choice


def test_door_surface_defaults_to_translucent(srv, client):
    client.post("/space/capture", json={"client_id": "h1", "surfaces": [
        {"id": "real_wall_1", "semantic": "wall", "position": [0, 1.2, -2], "extent": [3, 2.4]},
        {"id": "real_door_1", "semantic": "door", "position": [0.5, 1.0, -2], "extent": [0.9, 2.0]}]})
    ents = {e["id"]: e for e in _entities(client)}
    door = ents["real_door_1"]["components"]["material"]
    assert door["transparent"] is True and door["opacity"] == 0.25   # reads as a see-through opening
    wall = ents["real_wall_1"]["components"]["material"]
    assert wall["opacity"] == 1.0 and "transparent" not in wall       # walls stay solid


def test_wall_holes_stored_and_window_defaults_to_glass(srv, client):
    # Doors/windows are cut OUT of their wall: snapInsets records the openings on the wall (wall-local
    # 2D), and they ride through the model so the renderer can punch them out and you see through.
    client.post("/space/capture", json={"client_id": "h1", "surfaces": [
        {"id": "real_wall_1", "semantic": "wall", "position": [0, 1.2, -2], "extent": [3, 2.4],
         "holes": [{"x": 0.5, "y": -0.2, "w": 0.9, "h": 2.0}]},
        {"id": "real_window_1", "semantic": "window", "position": [-0.8, 1.4, -2], "extent": [0.8, 0.9]}]})
    ents = {e["id"]: e for e in _entities(client)}
    assert ents["real_wall_1"]["components"]["surface"]["holes"] == [{"x": 0.5, "y": -0.2, "w": 0.9, "h": 2.0}]
    glass = ents["real_window_1"]["components"]["material"]
    assert glass["transparent"] is True and glass["opacity"] < 0.5    # faint glass — you can see outside


def test_inset_structural_anchor_round_trips_into_meta(srv, client):
    # §5.3: an inset's corner-relative anchor (along-wall corner distances + floor/ceiling edge distances)
    # is persisted under meta, so any client can reconstruct its spot from shared structure, not the centroid.
    client.post("/space/capture", json={"client_id": "h1", "surfaces": [
        {"id": "real_wall_1", "semantic": "wall", "position": [0, 1.2, -2], "extent": [4, 2.4]},
        {"id": "real_door_1", "semantic": "door", "position": [0.5, 1.0, -2], "extent": [0.9, 2.0],
         "hostWall": "real_wall_1",
         "along": [{"corner": "real_wall_2", "dist": -1.5}],
         "vertical": [{"edge": "floor", "dist": 1.0}, {"edge": "ceiling", "dist": 1.4}]}]})
    door = next(e for e in _entities(client) if e["id"] == "real_door_1")
    assert door["meta"]["host_wall"] == "real_wall_1"
    assert door["meta"]["along"] == [{"corner": "real_wall_2", "dist": -1.5}]
    assert door["meta"]["vertical"] == [{"edge": "floor", "dist": 1.0}, {"edge": "ceiling", "dist": 1.4}]


def test_wall_holes_update_only_on_opening_count_change(srv, client):
    # Structural-only ingest (§7.4): the seed's openings update when one is ADDED/REMOVED (count changes),
    # not on a same-count reposition (sub-structural drift — the client renders the live holes locally).
    def wall(holes):
        return {"id": "real_wall_1", "semantic": "wall", "position": [0, 1.2, -2], "extent": [3, 2.4], "holes": holes}
    one, moved = [{"x": 0.5, "y": 0, "w": 0.9, "h": 2.0}], [{"x": -0.7, "y": 0, "w": 0.8, "h": 1.9}]
    client.post("/space/capture", json={"client_id": "h1", "surfaces": [wall(one)]})

    def holes():
        return next(e for e in _entities(client) if e["id"] == "real_wall_1")["components"]["surface"]["holes"]
    client.post("/space/capture", json={"client_id": "h1", "surfaces": [wall(moved)]})   # same count → sub-structural
    assert holes() == one                                            # unchanged (seed doesn't churn on drift)
    client.post("/space/capture", json={"client_id": "h1", "surfaces": [wall(one + moved)]})  # 1 → 2 openings
    assert holes() == one + moved                                    # opening ADDED → seed updated


def test_friendly_id_stable_after_remove_readd(srv, client):
    # The friendly number is derived from the surface id (real_couch_1 → 1), so a surface that's pruned and
    # comes back keeps the SAME number by construction. (Pruning is prune-on-first-absence: the client owns
    # the absence debounce and posts its CONFIRMED set, docs §7.)
    def fid():
        return next(e for e in _entities(client) if e["id"] == "real_couch_1")["meta"]["friendly_id"]
    couch = {"id": "real_couch_1", "semantic": "couch", "position": [0, 0.4, -2], "extent": [2, 0.8]}
    client.post("/space/capture", json={"client_id": "h1", "surfaces": [couch]})
    first = fid()
    client.post("/space/capture", json={"client_id": "h1", "surfaces": []})           # confirmed-absent (replace) → pruned
    assert not any(e["id"] == "real_couch_1" for e in _entities(client))
    client.post("/space/capture", json={"client_id": "h1", "surfaces": [couch]})      # and returns
    assert fid() == first                                                    # same number, not higher


def test_anchored_surface_protected_from_pruning_others_still_prune(srv, client):
    # bug B: a surface with a photo pinned to it (meta.on_surface) keeps its id even when confirmed-absent
    # so the photo never orphans; a surface with NO content pinned prunes normally (so stray duplicate
    # surfaces don't accumulate).
    client.post("/space/capture", json={"client_id": "h1", "surfaces": [
        {"id": "real_wall_art_1", "semantic": "wall art", "position": [0, 1.5, -2], "extent": [0.5, 0.5]},
        {"id": "real_wall_art_2", "semantic": "wall art", "position": [2, 1.5, -2], "extent": [0.5, 0.5]}]})
    srv.store.apply_patch([{"op": "add", "entity": {                        # hang a photo on art_1
        "id": "ent_photo", "meta": {"on_surface": "real_wall_art_1"},
        "components": {"geometry": {"primitive": "plane"}}}}])
    client.post("/space/capture", json={"client_id": "h1", "surfaces": []})          # both confirmed-absent (replace)
    ids = {e["id"] for e in _entities(client)}
    assert "real_wall_art_1" in ids                                        # anchored → kept (no orphaning)
    assert "real_wall_art_2" not in ids                                    # unanchored → pruned


def test_texture_surface_resolves_by_friendly_id(srv, client):
    client.post("/space/capture", json={"client_id": "h1", "surfaces": [
        {"id": "real_floor_3", "semantic": "floor", "position": [0, 0, 0], "extent": [3, 3]}]})
    fid = next(e for e in _entities(client) if e["id"] == "real_floor_3")["meta"]["friendly_id"]
    image_id = _procure(client)
    r = client.post("/texture_surface", json={"target": str(fid), "image_id": image_id})
    assert r.json()["ok"] is True and r.json()["count"] == 1


def test_plain_sky_color_replaces_a_skybox_image(srv, client):
    # Setting a plain sky color must REMOVE a skybox image (they're mutually exclusive) — a dotted
    # `sky.color` merge would leave `sky.src` behind, so the skybox lingers in the doc and reappears on
    # reload ("remove the skybox" wouldn't stick). set_environment writes the whole `sky` wholesale.
    client.post("/patch", json={"ops": [{"op": "env", "set": {"sky": {"src": "/assets/x.jpg", "grounded": True}}}]})
    assert srv.store.doc["environment"]["sky"].get("src")
    client.post("/patch", json={"ops": [{"op": "env", "set": {"sky": {"color": "#101018"}}}]})
    sky = srv.store.doc["environment"]["sky"]
    assert sky == {"color": "#101018"} and "src" not in sky        # skybox image dropped, not merged under


def test_reset_clears_world_to_starter(srv, client):
    client.post("/patch", json={"ops": [{"op": "add", "entity": {"id": "box", "components": {}}}]})
    assert any(e["id"] == "box" for e in _entities(client))
    assert client.post("/reset").json()["ok"] is True
    ids = {e["id"] for e in _entities(client)}
    assert "box" not in ids and "floor" in ids   # back to the starter holodeck (has the floor)


async def test_realign_broadcasts_recapture(srv):
    class FakeWS:
        def __init__(self):
            self.sent = []

        async def send_json(self, m):
            self.sent.append(m)

    ws = FakeWS()
    srv.clients[ws] = "daniel"
    try:
        await srv.realign_space()
    finally:
        srv.clients.pop(ws, None)
    assert ws.sent and ws.sent[-1]["type"] == "recapture"


def test_tunnel_redirects_to_published_url(srv, client, tmp_path, monkeypatch):
    f = tmp_path / "tunnel_url"
    f.write_text("https://abc-def.trycloudflare.com\n")
    monkeypatch.setattr(srv, "TUNNEL_FILE", f)
    r = client.get("/tunnel", follow_redirects=False)
    assert r.status_code == 307 and r.headers["location"] == "https://abc-def.trycloudflare.com"
    assert r.headers.get("cache-control") == "no-store"


def test_spike_redirects_to_the_measurement_page_through_the_tunnel(srv, client, tmp_path, monkeypatch):
    """The spike page needs the mic, which only https grants — so it is reached through the tunnel too."""
    f = tmp_path / "tunnel_url"
    f.write_text("https://abc-def.trycloudflare.com\n")
    monkeypatch.setattr(srv, "TUNNEL_FILE", f)
    r = client.get("/spike", follow_redirects=False)
    assert r.status_code == 307 and r.headers["location"] == "https://abc-def.trycloudflare.com/static/audio-spike.html"


def test_tunnel_404_when_none_running(srv, client, tmp_path, monkeypatch):
    monkeypatch.setattr(srv, "TUNNEL_FILE", tmp_path / "absent")
    assert client.get("/tunnel", follow_redirects=False).status_code == 404


def test_tunnel_carries_the_query_string_across(srv, client, tmp_path, monkeypatch):
    """Every client-side debug mode is a query parameter and /tunnel is the only address anyone types
    on a headset, so dropping the query meant `?hands=fit` silently never arrived — indistinguishable
    from an overlay that does not work."""
    f = tmp_path / "tunnel_url"
    f.write_text("https://abc.trycloudflare.com")
    monkeypatch.setattr(srv, "TUNNEL_FILE", f)
    loc = client.get("/tunnel?hands=fit", follow_redirects=False).headers["location"]
    assert loc.startswith("https://abc.trycloudflare.com?") and "hands=fit" in loc

    # several parameters, and one that is empty — `?occlusion=` is a real way to clear an override
    loc = client.get("/tunnel?hands=axes&occlusion=", follow_redirects=False).headers["location"]
    assert "hands=axes" in loc and "occlusion=" in loc

    # the path form still wins: naming a user in the path is the more specific request
    loc = client.get("/tunnel/bob?hands=fit&user=eve", follow_redirects=False).headers["location"]
    assert "user=bob" in loc and "user=eve" not in loc and "hands=fit" in loc

    # and a bare /tunnel is unchanged — no stray `?`
    assert client.get("/tunnel", follow_redirects=False).headers["location"] \
        == "https://abc.trycloudflare.com"


def test_capture_authority_rejects_other_headset(srv, client):
    client.post("/space/capture", json={"client_id": "h1", "surfaces": []})
    r = client.post("/space/capture", json={"client_id": "h2", "surfaces": []})
    assert r.json()["ok"] is False and "authority" in r.json()["error"]


def test_space_recapture_updates_pose_but_keeps_director_style(srv, client):
    client.post("/space/capture", json={"client_id": "h1", "surfaces": [
        {"id": "real_wall_1", "semantic": "wall", "position": [0, 1, -2]}]})
    # director colors + shows the wall
    client.post("/patch", json={"ops": [{"op": "update", "id": "real_wall_1", "set": {
        "components.material.color": "#0000ff", "components.material.visible": True}}]})
    # re-capture with a STRUCTURAL relocation (> 0.5 m — a sub-threshold refine would be ignored, §7.4)
    client.post("/space/capture", json={"client_id": "h1", "surfaces": [
        {"id": "real_wall_1", "semantic": "wall", "position": [0, 1, -2.7]}]})
    e = next(e for e in _entities(client) if e["id"] == "real_wall_1")
    assert e["transform"]["position"] == [0, 1, -2.7]              # geometry updated
    assert e["components"]["material"]["color"] == "#0000ff"        # director's style preserved
    assert e["components"]["material"]["visible"] is True


def test_texture_surface_maps_image_onto_surfaces(srv, client):
    client.post("/space/capture", json={"client_id": "h1", "surfaces": [
        {"id": "real_ceiling", "semantic": "ceiling", "position": [0, 2.6, 0], "extent": [4, 4]},
        {"id": "real_floor", "semantic": "floor", "position": [0, 0, 0], "extent": [4, 4]}]})
    image_id = _procure(client, "a starfield")
    r = client.post("/texture_surface", json={"target": "ceiling", "image_id": image_id, "repeat": 2})
    assert r.json()["ok"] is True and r.json()["count"] == 1
    ceil = next(e for e in _entities(client) if e["id"] == "real_ceiling")
    mat = ceil["components"]["material"]
    assert mat["src"] == f"/assets/{image_id}" and mat["color"] == "#FFFFFF"
    assert mat["visible"] is True and mat["repeat"] == "2.0 2.0"
    assert ceil["meta"]["image_id"] == image_id
    # the floor (a different semantic) was untouched
    floor = next(e for e in _entities(client) if e["id"] == "real_floor")
    assert "src" not in floor["components"]["material"]


def test_texture_surface_unknown_target_errors(srv, client):
    image_id = _procure(client)
    assert client.post("/texture_surface", json={"target": "nope", "image_id": image_id}).json()["ok"] is False


def test_style_surface_sets_color_and_opacity(srv, client):
    client.post("/space/capture", json={"client_id": "h1", "surfaces": [
        {"id": "real_wall_1", "semantic": "wall", "position": [0, 1, -2], "extent": [3, 2.4]}]})
    r = client.post("/style_surface", json={"target": "wall", "color": "blue", "opacity": 0.4})
    assert r.json()["ok"] is True and r.json()["count"] == 1
    mat = next(e for e in _entities(client) if e["id"] == "real_wall_1")["components"]["material"]
    assert mat["color"] == "blue" and mat["opacity"] == 0.4
    assert mat["transparent"] is True and mat["visible"] is True


def test_style_surface_needs_color_or_opacity(srv, client):
    client.post("/space/capture", json={"client_id": "h1", "surfaces": [
        {"id": "real_wall_1", "semantic": "wall", "position": [0, 1, -2]}]})
    assert client.post("/style_surface", json={"target": "wall"}).json()["ok"] is False


def test_capture_replace_prunes_missing_surface_on_first_absence(srv, client):
    # A `replace` post (the default) is the client's CONFIRMED set — it owns the absence debounce (docs §7),
    # so a surface missing from it is genuinely gone and the server prunes it at once (no server-side counter).
    client.post("/space/capture", json={"client_id": "h1", "surfaces": [
        {"id": "a", "semantic": "couch", "position": [0, 1, -2]},
        {"id": "b", "semantic": "couch", "position": [1, 1, -2]}]})
    assert {"a", "b"} <= {e["id"] for e in _entities(client)}         # both present
    client.post("/space/capture", json={"client_id": "h1", "surfaces": [       # b omitted → confirmed absent
        {"id": "a", "semantic": "couch", "position": [0, 1, -2]}]})
    ids = {e["id"] for e in _entities(client)}
    assert "a" in ids and "b" not in ids                             # b pruned on first absence, a stays


async def test_patch_is_broadcast_to_clients(srv):
    class FakeWS:
        def __init__(self):
            self.sent = []

        async def send_json(self, message):
            self.sent.append(message)

    ws = FakeWS()
    srv.clients[ws] = "daniel"
    try:
        await srv.post_patch(Patch(ops=[{"op": "add", "entity": {"id": "c", "components": {}}}]))
    finally:
        srv.clients.pop(ws, None)
    assert ws.sent and ws.sent[-1]["type"] == "patch"
    assert ws.sent[-1]["patch"]["ops"][0]["op"] == "add"


# ---- scoped multi-world store -------------------------------------------------------------------
def test_world_new_switch_list_isolate_state(srv, client):
    client.post("/patch", json={"ops": [{"op": "add", "entity": {"id": "in_default", "components": {}}}]})
    r = client.post("/worlds/new", json={"name": "Blade Runner 1"}).json()
    assert r["ok"] and r["world"] == "Blade Runner 1"    # the NAME is kept verbatim now; only *matching*
                                                         # is slug-insensitive, so "blade-runner-1" still
                                                         # resolves to it
    assert "in_default" not in {e["id"] for e in _entities(client)}   # new world starts clean
    client.post("/patch", json={"ops": [{"op": "add", "entity": {"id": "in_blade", "components": {}}}]})

    lst = client.post("/worlds/list", json={}).json()
    # `worlds` is {id, name} pairs now — the id is what survives a rename, so it's what an agent stores.
    assert {w["name"] for w in lst["worlds"]} == {"default", "Blade Runner 1"}
    assert all(w["id"].startswith("wld_") for w in lst["worlds"])
    assert lst["active"] == next(w["id"] for w in lst["worlds"] if w["name"] == "Blade Runner 1")

    client.post("/worlds/switch", json={"name": "default"})      # outgoing world saved, default restored
    ids = {e["id"] for e in _entities(client)}
    assert "in_default" in ids and "in_blade" not in ids
    client.post("/worlds/switch", json={"name": "blade runner 1"})  # loose formatting still resolves
    assert "in_blade" in {e["id"] for e in _entities(client)}


def test_world_new_refuses_duplicate_canonical_name(srv, client):
    client.post("/worlds/new", json={"name": "metropolis"})
    r = client.post("/worlds/new", json={"name": "Metropolis"}).json()   # same slug
    assert r["ok"] is False and "exists" in r["error"]


def test_world_cannot_delete_active_then_can_after_switch(srv, client):
    client.post("/worlds/new", json={"name": "temp"})             # active = temp
    assert client.post("/worlds/delete", json={"name": "temp"}).json()["ok"] is False
    client.post("/worlds/switch", json={"name": "default"})
    assert client.post("/worlds/delete", json={"name": "temp"}).json()["ok"] is True
    assert "temp" not in client.post("/worlds/list", json={}).json()["worlds"]


def test_world_constructor_runs_on_create(srv, client):
    # builder's agent.json on_create turns real-room edges on; a fresh world bakes that into its doc
    client.post("/worlds/new", json={"name": "fresh"})
    env = client.get("/world").json()["environment"]
    assert env.get("spacePresentation", {}).get("edgesVisible") is True


def test_a_world_rename_moves_nothing_and_strands_nothing():
    """Renaming is a metadata edit: the id is unchanged, so the active pointer, the session record and
    anything else holding a reference keep working. This is the whole reason for the id."""
    from conjure.world import WorldDir, WorldStore
    import tempfile, pathlib as _pl
    d = WorldDir(_pl.Path(tempfile.mkdtemp()))
    wid = d.save("meadow", WorldStore({"rev": 0, "environment": {}, "entities": []}))
    d.set_active(wid)

    d.rename("meadow", "The Meadow")
    assert d.resolve("The Meadow") == wid
    assert d.get_active() == wid                       # the live pointer never moved
    assert d.name_of(wid) == "The Meadow"
    assert d.resolve("meadow") is None                 # the old name is genuinely gone (no aliases)
    assert [e["name"] for e in d.entries()] == ["The Meadow"]


def test_world_names_are_unique_within_a_session():
    # Uniqueness is what keeps name→id resolution total, so a person or an agent can keep saying "meadow".
    from conjure.world import WorldDir, WorldStore
    import tempfile, pathlib as _pl, pytest as _pt
    d = WorldDir(_pl.Path(tempfile.mkdtemp()))
    d.save("meadow", WorldStore({"rev": 0, "environment": {}, "entities": []}))
    second = d.save("beach", WorldStore({"rev": 0, "environment": {}, "entities": []}))
    with _pt.raises(ValueError, match="already exists"):
        d.rename(second, "Meadow")                     # slug-insensitive clash
    with _pt.raises(ValueError, match="already exists"):
        d.create("MEADOW", WorldStore({"rev": 0, "environment": {}, "entities": []}))


def test_reset_capture_authority_clears_stale_id(srv):
    from conjure.world import WorldStore
    s = WorldStore({"id": "x", "name": "x", "rev": 0, "entities": [],
                    "environment": {"captureAuthority": "hs_dead"}})
    srv._reset_capture_authority(s)
    assert s.doc["environment"]["captureAuthority"] is None
    srv._reset_capture_authority(WorldStore({"id": "y", "name": "y", "rev": 0, "entities": [],
                                          "environment": {}}))   # no space/env → must not raise


def test_switching_into_a_world_drops_its_stale_authority(srv, client):
    from conjure.world import WorldStore
    # a world saved by a PAST session, pinned to a now-dead headset id
    srv.worlds.save(srv.DEFAULT_SCOPE, "old-room", WorldStore(
        {"id": "o", "name": "o", "rev": 1, "entities": [],
         "environment": {"captureAuthority": "hs_dead", "spacePresentation": {"active": True}}}))
    assert client.post("/worlds/switch", json={"name": "old-room"}).json()["ok"]
    assert client.get("/world").json()["environment"]["captureAuthority"] is None
    # a NEW headset id can now capture (before the fix this was rejected forever)
    r = client.post("/space/capture", json={"client_id": "hs_new", "surfaces": [
        {"id": "real_wall_1", "semantic": "wall", "position": [0, 1.2, -2], "extent": [3, 2.4]}]}).json()
    assert r["ok"] is True
    assert client.get("/world").json()["environment"]["captureAuthority"] == "hs_new"


def test_migrate_world_dirs_moves_pre_user_layout(srv, tmp_path):
    root = tmp_path / "worlds"
    (root / "private" / "builder").mkdir(parents=True)
    (root / "private" / "builder" / "default.json").write_text("{}")
    (root / "private" / "builder" / "_active.txt").write_text("new-room")
    srv._migrate_world_dirs(root)
    moved = root / "daniel" / "agents" / "builder"
    assert (moved / "default.json").exists()
    assert (moved / "_active.txt").read_text() == "new-room"
    assert not (root / "private").exists()                 # emptied old tree pruned
    srv._migrate_world_dirs(root)                          # idempotent — no error, no change
    assert (moved / "default.json").exists()


def test_tunnel_user_route_carries_user(srv, client, tmp_path, monkeypatch):
    tf = tmp_path / "tunnel_url"
    tf.write_text("https://x.trycloudflare.com")
    monkeypatch.setattr(srv, "TUNNEL_FILE", tf)
    r = client.get("/tunnel/bob", follow_redirects=False)
    assert r.status_code == 307 and "user=bob" in r.headers["location"]
    r2 = client.get("/tunnel", follow_redirects=False)     # default user → no user param appended
    assert "user=" not in r2.headers["location"]


# ---- space <-> world composition (Phase 2) ------------------------------------------------------
def _space_doc():
    base = {"shader": "flat", "color": "#888", "side": "double", "opacity": 1.0}
    return {"owner": "daniel", "name": "home", "boundary": {"floorPolygon": [[0, 0]], "height": 2.6},
            "surfaces": [
                {"id": "real_wall_0", "meta": {"real": True, "semantic": "wall"},
                 "transform": {"position": [0, 1, -2]}, "components": {"surface": {"extent": [3, 2.4]},
                                                                       "material": dict(base)}},
                {"id": "real_couch_41", "meta": {"real": True, "semantic": "couch"},
                 "transform": {"position": [1, 0.5, 0]}, "components": {"surface": {"extent": [2, 0.8]},
                                                                        "material": dict(base)}}]}


def test_compose_merges_space_geometry_with_world_overrides(srv):
    space = _space_doc()
    world = {"rev": 5, "entities": [{"id": "ent_dragon", "meta": {"generated": True}, "components": {}}],
             "environment": {"sky": {"color": "#001"}, "spacePresentation": {"edgesVisible": True,
                             "surfaceStyles": {"real_couch_41": {"color": "green", "visible": True}}}},
             "space": "daniel/spaces/home"}
    doc = srv._compose(world, space)
    ids = {e["id"] for e in doc["entities"]}
    assert ids == {"ent_dragon", "real_wall_0", "real_couch_41"}     # placed + space geometry
    couch = next(e for e in doc["entities"] if e["id"] == "real_couch_41")
    assert couch["components"]["material"]["color"] == "green"        # world override applied
    wall = next(e for e in doc["entities"] if e["id"] == "real_wall_0")
    assert wall["components"]["material"]["color"] == "#888"          # no override → space base
    assert doc["environment"]["boundary"]["height"] == 2.6                        # boundary from space
    assert "surfaceStyles" not in doc["environment"]["spacePresentation"]          # overlay not broadcast
    assert "space" not in doc                                         # ref not broadcast


def test_decompose_extracts_only_real_overrides_and_round_trips(srv):
    space = _space_doc()
    world = {"rev": 5, "entities": [{"id": "ent_dragon", "meta": {"generated": True}, "components": {}}],
             "environment": {"spacePresentation": {"edgesVisible": True,
                             "surfaceStyles": {"real_couch_41": {"color": "green", "visible": True}}}}}
    composed = srv._compose(world, space)
    back = srv._decompose(composed, space)
    assert [e["id"] for e in back["entities"]] == ["ent_dragon"]      # geometry stripped, placed kept
    styles = back["environment"]["spacePresentation"]["surfaceStyles"]
    assert set(styles) == {"real_couch_41"}                          # only the OVERRIDDEN surface recorded
    assert styles["real_couch_41"]["color"] == "green" and styles["real_couch_41"]["visible"] is True
    assert "boundary" not in back["environment"]                                  # boundary belongs to the space
    # round-trip: re-composing reproduces the same rendered surfaces (materials + geometry)
    assert srv._compose(back, space)["entities"] == composed["entities"]


def test_space_geometry_is_shared_across_worlds_styling_is_per_world(srv, client):
    # capture a room and style the couch in the current ('default') world
    client.post("/space/capture", json={"client_id": "h1", "surfaces": [
        {"id": "real_couch_1", "semantic": "couch", "position": [1, 0.5, 0], "extent": [2, 0.8]},
        {"id": "real_wall_1", "semantic": "wall", "position": [0, 1, -2], "extent": [3, 2.4]}]})
    client.post("/style_surface", json={"target": "couch", "color": "green"})
    couch = next(e for e in _entities(client) if e["id"] == "real_couch_1")
    assert couch["components"]["material"]["color"] == "green"
    # a NEW world shares the same physical space geometry, but not 'default's styling
    assert client.post("/worlds/new", json={"name": "blade"}).json()["ok"]
    ids = {e["id"] for e in _entities(client)}
    assert {"real_couch_1", "real_wall_1"} <= ids                       # the room followed us
    here = next(e for e in _entities(client) if e["id"] == "real_couch_1")
    assert here["components"]["material"]["color"] != "green"           # styling is per-world
    # switch back to 'default' → the couch is green again (per-world override restored)
    client.post("/worlds/switch", json={"name": "default"})
    back = next(e for e in _entities(client) if e["id"] == "real_couch_1")
    assert back["components"]["material"]["color"] == "green"


def test_activate_no_longer_migrates_embedded_geometry(srv, client):
    """specs/spaces.md §6.1: the legacy geometry-embedded migration is gone. A pre-space world
    doc is no longer rewritten on load, and its INLINE real surfaces are NOT resurrected — real geometry
    lives only in the space now (fed by capture via _save_active). Objects still compose; a world with no
    space ref renders space-less (step 5 removed the anonymous-'home' Path B fallback) and resolves to
    UNSET rather than VOID — not-decided-yet, which a headset may still claim (specs/spaces.md §4.3)."""
    from conjure.world import WorldStore
    embedded = {
        "id": "l", "name": "legacy", "rev": 3, "environment": {"boundary": {"height": 2.6}},
        "entities": [
            {"id": "ent_box", "meta": {"generated": True}, "components": {}},
            {"id": "real_table_2", "meta": {"real": True, "semantic": "table"},
             "transform": {"position": [0, 0.5, -1]},
             "components": {"surface": {"extent": [1, 1]}, "material": {"color": "blue"}}}]}
    srv.worlds.save(srv.DEFAULT_SCOPE, "legacy", WorldStore(embedded))
    client.post("/worlds/switch", json={"name": "legacy"})
    ids = {e["id"] for e in _entities(client)}
    assert "ent_box" in ids                                     # placed objects compose as before
    assert "real_table_2" not in ids                            # inline geometry is NOT resurrected
    assert srv.active_space == srv.UNSET                        # ABSENT ref → not-yet-decided, not a decision
    assert srv._no_space() is True                              # …and it renders space-less either way
    wd = srv.worlds.load(srv.DEFAULT_SCOPE, "legacy").doc
    assert any(e["id"] == "real_table_2" for e in wd["entities"])   # inline geometry NOT stripped from disk
    assert "space" not in wd.get("environment", {})                # activate no longer stamps a space ref


# ---- step 2: fully-qualified space references (D3 — a world can live in another user's space) ------
def test_resolve_space_ref_qualified_and_bare(srv):
    assert srv._resolve_space_ref("daniel/home", "bob") == ("daniel", "home")   # fully-qualified
    assert srv._resolve_space_ref("home", "bob") == ("bob", "home")             # bare → the world's owner
    assert srv._space_ref("daniel", "home") == "daniel/home"


def test_save_active_writes_fully_qualified_space_ref(srv):
    # the active world (daniel/default) composes against daniel's 'home'; a save records the OWNER/NAME ref
    srv._save_active()
    wd = srv.worlds.load(srv.DEFAULT_SCOPE, "default").doc
    assert wd["environment"]["space"] == "daniel/home"


def test_world_can_live_in_another_users_space(srv, client):
    """D3 / step 2: environment.space is <owner>/<name>, so bob's world can be tied to daniel's space.
    Activating composes daniel's geometry; bob's capture persists back to DANIEL's space (not bob's),
    and the qualified reference is preserved."""
    from conjure.world import WorldStore
    srv.spaces.save("daniel", "home", {"owner": "daniel", "name": "home", "public": True,
        "geolocation": None, "boundary": {"height": 2.6},
        "surfaces": [{"id": "real_wall_9", "meta": {"real": True, "semantic": "wall"},
                      "components": {"material": {"color": "#888"}}}]})
    srv.worlds.save("bob/agents/builder", "in-daniels-room", WorldStore(
        {"id": "b", "name": "in-daniels-room", "rev": 1,
         "environment": {"space": "daniel/home"}, "entities": []}))
    srv.active_space = srv.VOID          # neutralize the outgoing save so it can't clobber the seeded space
    r = client.post("/worlds/switch", json={"name": "in-daniels-room", "scope": "bob/agents/builder"},
                    headers={"X-Conjure-User": "bob"})
    assert r.json()["ok"]
    assert srv.active_space_owner == "daniel" and srv.active_space == "home"     # resolved owner+name
    assert any(e["id"] == "real_wall_9" for e in _entities(client))             # daniel's geometry composed in
    # bob (now the active world's owner) captures another wall → it lands in DANIEL's space
    client.post("/space/capture", json={"client_id": "h", "surfaces": [
        {"id": "real_wall_9", "semantic": "wall", "position": [0, 1, -2], "extent": [3, 2.4]},
        {"id": "real_wall_10", "semantic": "wall", "position": [2, 1, 0], "extent": [3, 2.4]}]},
        headers={"X-Conjure-User": "bob"})
    srv._save_active()
    sp = srv.spaces.load("daniel", "home")
    assert {s["id"] for s in sp["surfaces"]} >= {"real_wall_9", "real_wall_10"}  # persisted to daniel's space
    assert srv.spaces.list("bob") == []                                         # NOT minted in bob's scope
    wd = srv.worlds.load("bob/agents/builder", "in-daniels-room").doc
    assert wd["environment"]["space"] == "daniel/home"                          # qualified ref preserved


# ---- two-stage space selection: /geolocation (discovery) + /space/select (commit) — step 3 ----------
def _geo_space(srv, owner, name, lat, lon, **extra):
    srv.spaces.save(owner, name, {"owner": owner, "name": name, "public": True,
                                  "geolocation": {"lat": lat, "lon": lon}, "surfaces": [], **extra})


def test_geolocation_returns_geo_near_candidates_across_users(srv, client):
    _geo_space(srv, "daniel", "home", 37.7749, -122.4194)      # SF
    _geo_space(srv, "bob", "loft", 37.7750, -122.4195)         # SF, ~15 m away — a DIFFERENT user, still a candidate
    _geo_space(srv, "daniel", "office", 40.7128, -74.0060)     # NY — far, filtered out
    srv.spaces.save("daniel", "unlocated", {"owner": "daniel", "name": "unlocated", "public": True,
                                            "geolocation": None, "surfaces": []})   # no GPS → never a candidate
    r = client.post("/geolocation", json={"lat": 37.7749, "lon": -122.4194}).json()
    assert r["ok"]
    got = {(c["owner"], c["name"]) for c in r["candidates"]}
    assert got == {("daniel", "home"), ("bob", "loft")}        # geo-near across users; NY + un-located excluded
    assert r["candidates"][0]["distance_m"] <= r["candidates"][1]["distance_m"]   # nearest-first tiebreak
    assert "surfaces" in r["candidates"][0]                    # constellation shipped for the client vote


def test_geolocation_no_candidates_when_far_from_every_space(srv, client):
    _geo_space(srv, "daniel", "home", 37.77, -122.42)
    r = client.post("/geolocation", json={"lat": 51.5, "lon": -0.12}).json()      # London
    assert r["ok"] and r["candidates"] == []


def test_space_select_matched_joins_last_world(srv, client):
    from conjure.world import WorldStore
    _geo_space(srv, "daniel", "office", 40.71, -74.0,
               last_scope=srv.DEFAULT_SCOPE, last_world="office-world")
    srv.worlds.save(srv.DEFAULT_SCOPE, "office-world", WorldStore(
        {"id": "o", "name": "office-world", "rev": 1, "environment": {"space": "daniel/office"}, "entities": []}))
    r = client.post("/space/select", json={"matched": True, "owner": "daniel", "name": "office"}).json()
    assert r["ok"] and r["joined"] == "daniel/office"
    assert _wname(srv) == "office-world" and srv.active_space == "office"
    assert srv.active_space_owner == "daniel"


def test_space_select_unmatched_always_mints_a_geo_stamped_space(srv, client):
    # No match ⇒ somewhere new ⇒ mint. A space is born WITH its location (no separate "stamp the
    # pre-existing active space" path — that bridge was retired once all spaces were geo-stamped).
    _geo_space(srv, "daniel", "home", 37.77, -122.42)          # active space, already located elsewhere
    r = client.post("/space/select", json={"matched": False, "lat": 51.5, "lon": -0.12}).json()
    assert r["ok"] and r["created_space"] == "daniel/space-2"
    assert srv.active_space == "space-2" and srv.active_space_owner == "daniel"
    sp = srv.spaces.load("daniel", "space-2")
    assert sp["geolocation"]["lat"] == 51.5 and sp["surfaces"] == []


def test_index_injects_occlusion_mode(srv, client, monkeypatch):
    import dataclasses
    # default: off is injected so the client component resolves to today's behaviour.
    assert 'window.CONJURE_OCCLUSION="off";' in client.get("/").text
    # --occlusion hands|hands-solid flows through settings → the injected window global the component reads.
    for mode in ("hands", "hands-solid"):
        monkeypatch.setattr(srv, "settings", dataclasses.replace(srv.settings, occlusion=mode))
        assert f'window.CONJURE_OCCLUSION="{mode}";' in client.get("/").text


def test_index_injects_controller_beam_settings(srv, client, monkeypatch):
    import dataclasses
    html = client.get("/").text
    assert '<script src="/static/controller-beams.js?v=' in html   # the beam module loads
    # the linger duration is config-driven (seconds → ms), never hard-coded in the client
    assert "window.CONJURE_BEAM_MS=10000;" in html
    assert "window.CONJURE_BEAM_TRIGGER=0.05;" in html
    monkeypatch.setattr(srv, "settings", dataclasses.replace(srv.settings, beam_timeout=4.5, beam_trigger=0.2))
    html2 = client.get("/").text
    assert "window.CONJURE_BEAM_MS=4500;" in html2 and "window.CONJURE_BEAM_TRIGGER=0.2;" in html2


def test_time_endpoint_returns_epoch_ms(client):
    import time
    before = time.time() * 1000.0
    t = client.get("/time").json()["t"]
    after = time.time() * 1000.0
    # epoch ms, bracketed by wall-clock either side of the call (generous slack for slow CI).
    assert before - 1000.0 <= t <= after + 1000.0


def test_client_settings_gives_a_pageless_client_what_the_page_gets(client, monkeypatch):
    """The native headset app has no page to receive window.CONJURE_*; it reads them here."""
    import dataclasses, json as _json
    import conjure.server as srv
    from conjure.config import DEFAULT_BINDINGS
    monkeypatch.setattr(srv, "settings", dataclasses.replace(srv.settings, voice_activation="ptt",
                                                             beam_trigger=0.2, bindings=DEFAULT_BINDINGS))
    got = client.get("/client_settings").json()
    assert got["voice_activation"] == "ptt" and got["beam_trigger"] == 0.2
    assert got["bindings"] == _json.loads(DEFAULT_BINDINGS)
    assert "xai_api_key" not in got and "llm_model" not in got           # client tier only, never a secret
    monkeypatch.setattr(srv, "settings", dataclasses.replace(srv.settings, voice_activation="open"))
    assert client.get("/client_settings").json()["voice_activation"] == "open"


def test_a_config_value_outside_its_enum_is_refused(client):
    """Regression, 2026-09-01. The director conjured `grab` with mode="sky", then mode="frame" — plausible
    guesses taken from internal field names — got ok:true both times, and told the user each mode was live
    while the client, seeing a value it didn't recognise, silently stayed in `object`. Nothing said no.

    An unvalidated enum makes a caller's wrong guess indistinguishable from success. The error has to name
    the valid choices, because the caller correcting itself on the next call is the whole recovery path."""
    for bad in ("sky", "frame", "Skybox ", "world"):
        r = client.post("/module", json={"module": "grab", "config": {"mode": bad}}).json()
        assert r["ok"] is False, bad
        assert "skybox" in r["error"] and "void" in r["error"], r["error"]
    # …and nothing was conjured by the refused calls.
    assert not [x for x in _entities(client) if (x.get("meta") or {}).get("module") == "grab"]
    # Every valid choice is accepted, so the guard can't be over-tight.
    for good in ("object", "skybox", "void"):
        r = client.post("/module", json={"module": "grab", "config": {"mode": good}}).json()
        assert r["ok"] is True, good
        e = next(x for x in _entities(client) if x["id"] == r["id"])
        assert e["components"]["grab"]["mode"] == good
    # A param with no enum still takes any value — the guard is per-key, not a whitelist on the whole config.
    assert client.post("/module", json={"module": "grab",
                                        "config": {"mode": "void", "reelSpeed": 9.5}}).json()["ok"] is True


def test_conjure_and_dismiss_module(client):
    # conjure fireflies → an entity carrying the fireflies component + module meta, config passed through.
    r = client.post("/module", json={"module": "fireflies", "config": {"count": 20, "seed": 3}}).json()
    assert r["ok"] and r["module"] == "fireflies"
    eid = r["id"]
    e = next(x for x in _entities(client) if x["id"] == eid)
    assert e["components"]["fireflies"] == {"count": 20, "seed": 3}
    assert e["meta"]["module"] == "fireflies" and e["meta"]["dynamic"] is True
    assert "billboard" not in e["components"]                     # a volume effect doesn't face the viewer
    # reconfigure in place by id (no duplicate entity).
    r2 = client.post("/module", json={"module": "fireflies", "name": eid, "config": {"count": 99}}).json()
    assert r2["id"] == eid
    assert sum(1 for x in _entities(client) if x["id"] == eid) == 1
    assert next(x for x in _entities(client) if x["id"] == eid)["components"]["fireflies"]["count"] == 99
    # unknown module → clean error, nothing added.
    assert client.post("/module", json={"module": "nope"}).json()["ok"] is False
    # a fireflies entity added OUTSIDE the tool (raw patch, no meta.module) — dismiss-by-kind must still
    # catch it by its component, so "remove the fireflies" clears everything.
    client.post("/patch", json={"ops": [{"op": "add", "entity": {
        "id": "raw-flies", "components": {"fireflies": {"count": 5}}}}]})
    # dismiss by kind → removes both the tool-placed and the raw one.
    d = client.post("/module/dismiss", json={"module": "fireflies"}).json()
    assert d["ok"] and eid in d["removed"] and "raw-flies" in d["removed"]
    assert not any(x["id"] in (eid, "raw-flies") for x in _entities(client))


def test_conjure_module_names_a_connected_client_that_cannot_draw_it(client):
    """A native client says which modules it has a port of (its hello); a page sends none and draws them all.
    /module names a connected client that lacks the module, so the director can say so instead of "done"."""
    with client.websocket_connect("/ws") as page, client.websocket_connect("/ws") as headset:
        page.receive_json(); headset.receive_json()
        headset.send_json({"type": "hello", "client": "native headset", "modules": ["fireflies", "grab"]})
        headset.send_json({"type": "resync"})            # a round trip, so the hello has been handled
        headset.receive_json()
        r = client.post("/module", json={"module": "water", "config": {"src": "/x.png"}}).json()
        assert r["ok"] and r["not_shown_on"] == ["daniel's native headset"]
        r = client.post("/module", json={"module": "fireflies"}).json()
        assert r["ok"] and "not_shown_on" not in r
    r = client.post("/module", json={"module": "water", "config": {"src": "/x.png"}, "name": "w2"}).json()
    assert "not_shown_on" not in r                       # gone with its socket


def test_conjure_water_module(client):
    # water is registered; config (incl. src + tuning) passes through to the component; module meta set.
    r = client.post("/module", json={"module": "water",
                                     "config": {"src": "http://x/koi.png", "damping": 0.99}}).json()
    assert r["ok"] and r["module"] == "water"
    e = next(x for x in _entities(client) if x["id"] == r["id"])
    assert e["components"]["water"] == {"src": "http://x/koi.png", "damping": 0.99}
    assert e["meta"]["module"] == "water"
    assert "billboard" not in e["components"]                     # faces the viewer at creation, NOT a billboard
    assert e["transform"]["rotation"] == [0.0, 0.0, 0.0]         # no live gaze in tests → default spawn facing


def test_conjure_module_billboard_param_composes(client):
    # billboard is orthogonal + composable: the param attaches the standalone component to ANY module.
    r = client.post("/module", json={"module": "water", "billboard": True,
                                     "config": {"src": "http://x/y.png"}}).json()
    e = next(x for x in _entities(client) if x["id"] == r["id"])
    assert e["components"]["billboard"] == {"yaw": True} and "water" in e["components"]


def test_water_on_surface_needs_a_matching_surface(client):
    r = client.post("/module", json={"module": "water", "on_surface": "no-such-42",
                                     "config": {"src": "http://x/y.png"}}).json()
    assert r["ok"] is False and "no real surface" in r["error"]


def test_module_event_relays_to_peers_only(client):
    # tier-B shared bus: a client's module_event fans out to the OTHER clients, not back to the sender.
    with client.websocket_connect("/ws?user=daniel") as a, client.websocket_connect("/ws?user=bob") as b:
        a.receive_json(); b.receive_json()                       # initial snapshots
        a.send_json({"type": "module_event", "event": "water.touch",
                     "payload": {"id": "w1", "u": 0.25, "v": 0.75}})
        got = None
        for _ in range(6):                                        # drain any presence → find the relayed event
            m = b.receive_json()
            if m["type"] == "module_event":
                got = m; break
        assert got and got["event"] == "water.touch" and got["payload"]["u"] == 0.25


def test_forced_geo_resolves_zero_space_and_bad_specs(srv, monkeypatch):
    import dataclasses
    force = lambda v: monkeypatch.setattr(srv, "settings", dataclasses.replace(srv.settings, force_geo=v))
    force("zero")
    assert srv._forced_geo() == (0.0, 0.0)                     # a convenient "somewhere else"
    _geo_space(srv, "daniel", "space-0", 51.5, -0.12)
    force("/daniel/spaces/space-0")
    assert srv._forced_geo() == (51.5, -0.12)                  # pinned at an existing space's location
    force("/daniel/spaces/nope")
    assert srv._forced_geo() is None                           # unresolvable → no override (real location used)
    force(None)
    assert srv._forced_geo() is None                           # unset


def test_forced_geo_overrides_the_reported_location(srv, client, monkeypatch):
    import dataclasses
    _geo_space(srv, "daniel", "space-0", 51.5, -0.12)          # London
    monkeypatch.setattr(srv, "settings", dataclasses.replace(srv.settings, force_geo="/daniel/spaces/space-0"))
    # the client reports SF, but --force-geo pins us at space-0 (London) → space-0 is a candidate
    r = client.post("/geolocation", json={"lat": 37.77, "lon": -122.42}).json()
    assert ("daniel", "space-0") in {(c["owner"], c["name"]) for c in r["candidates"]}


def test_space_select_commits_once_per_client(srv, client):
    # a client (identified by cid) commits its selection ONCE per claim epoch — repeat votes are ignored
    # so GPS jitter can't re-thrash the choice (steps 4/7).
    _geo_space(srv, "daniel", "home", 37.77, -122.42)
    j = {"cid": "cA"}
    assert client.post("/space/select", json={"matched": False, "lat": 51.5, "lon": -0.12, **j}).json()["created_space"]
    r2 = client.post("/space/select", json={"matched": False, "lat": 1.0, "lon": 2.0, **j}).json()
    assert r2 == {"ok": True, "selected": False}               # the SAME client's second vote is ignored
    # and /geolocation stops offering candidates to that client once it has committed
    assert client.post("/geolocation", json={"lat": 1.0, "lon": 2.0, **j}).json()["selected"] is True


# ---- steps 4/7: AR admission gate + claim/occupancy lifecycle -------------------------------------
def _wait_until(pred, tries=100):
    import time as _t
    for _ in range(tries):
        if pred():
            return True
        _t.sleep(0.01)
    return pred()


def test_provisional_boot_first_ar_user_establishes_from_anywhere(srv, client):
    """D1/D7: boot is provisional — while UNOCCUPIED (no AR holder), the first AR user establishes a space
    from wherever they are, even though the booted-active space is elsewhere. A new place → mint, not
    refuse."""
    _geo_space(srv, "daniel", "home", 37.77, -122.42)              # booted-active space, in SF
    assert not srv._occupied()                                     # nobody holds it yet
    r = client.post("/space/select", json={"matched": False, "lat": 51.5, "lon": -0.12,   # London — new place
                                           "user": "bob", "cid": "bob1"}).json()
    assert r.get("created_space") == "bob/space-1" and "refused" not in r   # established, not gated
    assert srv.active_space == "space-1" and srv.active_space_owner == "bob"


def test_force_occupied_engages_the_gate_for_a_single_headset(srv, client, monkeypatch):
    """--force-occupied (test flag) pins the space CLAIMED with no real holder, so one headset can exercise
    the gate: matching the active space ⇒ admitted, anything else ⇒ refused."""
    import dataclasses
    _geo_space(srv, "daniel", "home", 37.77, -122.42)
    monkeypatch.setattr(srv, "settings", dataclasses.replace(srv.settings, force_occupied=True))
    assert srv._occupied() and not srv._space_holders            # occupied via the flag, no real socket
    admit = client.post("/space/select", json={"matched": True, "owner": "daniel", "name": "home",
                                               "user": "daniel", "cid": "d1"}).json()
    assert admit.get("admitted") is True                         # matching the active space ⇒ admitted
    refuse = client.post("/space/select", json={"matched": False, "lat": 51.5, "lon": -0.12,
                                                "user": "bob", "cid": "b1"}).json()
    assert refuse.get("refused") is True                         # not in it ⇒ refused


def test_occupied_space_admits_a_colocated_ar_user(srv, client):
    """D4/D6: while the active space is CLAIMED, an AR user who matches it is ADMITTED (co-location join) —
    no world change, nothing minted."""
    _geo_space(srv, "daniel", "home", 37.77, -122.42)
    srv._space_holders.add(object())                              # simulate an AR headset holding the space
    r = client.post("/space/select", json={"matched": True, "owner": "daniel", "name": "home",
                                           "user": "bob", "cid": "bob1"}).json()
    assert r.get("admitted") is True and r["joined"] == "daniel/home"
    assert srv.active_space == "home" and srv.active_space_owner == "daniel"   # unchanged
    assert srv.spaces.list("bob") == []                          # nothing minted for the joiner


def test_occupied_space_refuses_an_ar_user_not_in_it(srv, client):
    """D4/D6: while claimed, an AR user who does NOT match the active space (a different space, or no match
    at all) is REFUSED — not switched in, nothing minted. They get an info message and stay in passthrough."""
    from conjure.world import WorldStore
    _geo_space(srv, "daniel", "home", 37.77, -122.42)
    _geo_space(srv, "carol", "studio", 37.7701, -122.4201)        # a DIFFERENT nearby space
    srv._space_holders.add(object())                              # the space is claimed + occupied
    # (a) no match → refused
    r = client.post("/space/select", json={"matched": False, "lat": 51.5, "lon": -0.12,
                                           "user": "bob", "cid": "bob1"}).json()
    assert r.get("refused") is True and "daniel" in r["msg"]
    assert srv.active_space == "home" and srv.active_space_owner == "daniel"   # unchanged
    assert srv.spaces.list("bob") == []                          # nothing minted
    # (b) matched a DIFFERENT space (not the active one) → also refused
    r2 = client.post("/space/select", json={"matched": True, "owner": "carol", "name": "studio",
                                            "user": "eve", "cid": "eve1"}).json()
    assert r2.get("refused") is True
    assert srv.active_space == "home"                            # still the claimed space


def _void_world(srv, client, name="beach"):
    """Put the live pointer in a DELIBERATELY space-less world (the outdoor case)."""
    assert client.post("/worlds/new", json={"name": name, "outdoor": True}).json()["ok"]
    assert srv.active_space == srv.VOID


def test_a_deleted_world_sends_you_back_as_the_same_agent(srv, client):
    """specs/spaces.md §6.1. Your space remembers the last world you used in it, so putting the headset on returns you
    there. If that world was deleted the system correctly builds a replacement — but it used to build it
    in the general-purpose BUILDER's scope regardless of who you were with, so you came back as a
    different agent. Preserve the agent; own the world as yourself."""
    from conjure import server as S
    _geo_space(srv, "daniel", "home", 37.77, -122.42)
    srv.spaces.save("daniel", "home", {**srv.spaces.load("daniel", "home"),
                                       "last_scope": "daniel/agents/scratch",
                                       "last_world": "wld_deadbeef01"})     # …which does not exist
    r = client.post("/space/select", json={"matched": True, "owner": "daniel", "name": "home",
                                           "user": "daniel", "cid": "hs1"}).json()
    assert r["ok"] and not r.get("refused")
    assert S.active_scope == "daniel/agents/scratch"        # the agent that space was last used from
    assert S.active_space == "home"                         # …and we're in the room


def test_the_fallback_skips_an_agent_that_cannot_live_in_a_space(srv):
    """The chain skips a candidate whose agent declares `world.outdoor` — its worlds are space-less by
    declaration (specs/agents.md §3), so preferring it would contradict its own definition — and one whose definition
    no longer resolves at all. Then, and only then, the default agent."""
    from conjure import server as S
    assert S._entry_scope_for("daniel", prefer="daniel/agents/scratch") == "daniel/agents/scratch"
    # outdoor can't host a world tied to a space → falls through to the live scope (builder here)
    assert S._entry_scope_for("daniel", prefer="daniel/agents/outdoor") == S.DEFAULT_SCOPE
    # a deleted/renamed agent → likewise
    assert S._entry_scope_for("daniel", prefer="daniel/agents/vanished") == S.DEFAULT_SCOPE
    # and the world is owned by the CALLER even when the space (and its agent) belong to someone else
    assert S._entry_scope_for("bob", prefer="daniel/agents/scratch") == "bob/agents/scratch"


def test_an_outdoor_world_is_not_relocated_by_recognising_the_space(srv, client):
    """specs/spaces.md §4.3. The client votes its capture against candidates even in a void world — it must, or an outdoor
    re-entry never resolves a space at all. But resolving WHICH space you're in and MOVING you to that
    space's last world are different things, and only the first is wanted when you deliberately chose to
    be nowhere. Reported: leave and restart inside an outdoor world, put the headset on, and you're pulled
    into whichever agent last used your living room."""
    from conjure.world import WorldStore
    _geo_space(srv, "daniel", "home", 37.77, -122.42)
    ah = srv.worlds.save(srv.DEFAULT_SCOPE, "animal-house", WorldStore(
        {"name": "animal-house", "rev": 1, "environment": {"space": "daniel/home"}, "entities": []}))
    _void_world(srv, client)
    before = srv.active_world
    # after the switch, for the same reason as above — so a relocation, if it happened, would be visible
    srv.spaces.save("daniel", "home", {**srv.spaces.load("daniel", "home"),
                                       "last_scope": srv.DEFAULT_SCOPE, "last_world": ah})

    r = client.post("/space/select", json={"matched": True, "owner": "daniel", "name": "home",
                                           "user": "daniel", "cid": "hs1"}).json()
    assert r["ok"] and r.get("kept_outdoor") is True
    assert r.get("admitted") is True                       # the space IS claimed — occupancy is still real
    assert srv.active_world == before                      # …but we did not move
    assert srv.active_space == srv.VOID                    # still deliberately space-less


def test_a_boot_placeholder_IS_relocated_by_recognising_the_space(srv, client):
    """The contrast that makes the no-relocation rule safe, and a **regression guard rather than a new behaviour**: a boot
    placeholder has always relocated, and must keep doing so. A world minted before anything knew the
    space is UNSET, not VOID — a guess, not a choice. Were both spelled VOID, the branch above would
    decline to relocate and strand a headset user in a blank world, which is why C2b needs C2."""
    from conjure.world import WorldStore
    _geo_space(srv, "daniel", "home", 37.77, -122.42)
    ah = srv.worlds.save(srv.DEFAULT_SCOPE, "animal-house", WorldStore(
        {"name": "animal-house", "rev": 1, "environment": {"space": "daniel/home"}, "entities": []}))
    # a placeholder with NO space ref at all — what boot mints before a headset has said anything
    srv.worlds.save(srv.DEFAULT_SCOPE, "placeholder", WorldStore(
        {"id": "ph", "name": "placeholder", "rev": 1, "environment": {}, "entities": []}))
    client.post("/worlds/switch", json={"name": "placeholder"})
    # Stamp the return pointer AFTER the switch: switching autosaves the OUTGOING world, which restamps
    # the space's history to whatever we just left. `recent` and `last_*` are written together by
    # `_save_active` and can only disagree in a hand-built fixture, so set both — the head of the history
    # IS the last world.
    srv.spaces.save("daniel", "home", {**srv.spaces.load("daniel", "home"),
                                       "recent": [[srv.DEFAULT_SCOPE, ah]],
                                       "last_scope": srv.DEFAULT_SCOPE, "last_world": ah})

    r = client.post("/space/select", json={"matched": True, "owner": "daniel", "name": "home",
                                           "user": "daniel", "cid": "hs1"}).json()
    assert r["ok"] and not r.get("kept_outdoor")
    assert srv.worlds.name_of(srv.DEFAULT_SCOPE, srv.active_world) == "animal-house"   # relocated
    assert srv.active_space == "home"
    assert srv.UNSET != srv.VOID     # the two space-less states are distinct, which is what made this safe


def test_autosave_does_not_turn_a_placeholder_into_a_decision(srv, client):
    """The load-bearing half of specs/spaces.md §4.3. `_save_active` used to stamp VOID on any space-less world, so a boot
    placeholder became *deliberately* outdoor within one autosave (~1s) — after which the no-relocation rule would refuse to
    relocate it. UNSET must persist as the ABSENCE of the key, so it reads back as UNSET."""
    from conjure.world import WorldStore
    srv.worlds.save(srv.DEFAULT_SCOPE, "placeholder", WorldStore(
        {"id": "ph", "name": "placeholder", "rev": 1, "environment": {}, "entities": []}))
    client.post("/worlds/switch", json={"name": "placeholder"})
    srv._save_active()
    wd = srv.worlds.load(srv.DEFAULT_SCOPE, "placeholder").doc
    assert "space" not in wd["environment"]                # absence preserved — still undecided
    assert srv.active_space == srv.UNSET                   # …and still readable as not-yet-decided
    # a DELIBERATE void world, by contrast, is recorded as such
    _void_world(srv, client, name="dunes")
    srv._save_active()
    assert srv.worlds.load(srv.DEFAULT_SCOPE, "dunes").doc["environment"]["space"] == srv.VOID


def test_ar_hold_over_ws_occupies_then_release_unlocks_reselection(srv, client):
    """step 7 lifecycle over the wire: an AR client's `hold` makes the space occupied (a mismatched joiner
    is then refused); `release` (leaving AR) frees it — re-selection re-opens and a new user can establish."""
    _geo_space(srv, "daniel", "home", 37.77, -122.42)
    with client.websocket_connect("/ws?user=daniel") as holder:
        holder.receive_json()                                    # snapshot
        holder.send_json({"type": "hold"})
        assert _wait_until(lambda: srv._occupied())              # the hold registered → claimed
        refused = client.post("/space/select", json={"matched": False, "lat": 51.5, "lon": -0.12,
                                                     "user": "bob", "cid": "bob1"}).json()
        assert refused.get("refused") is True                    # a non-co-located AR user is gated out
        holder.send_json({"type": "release"})                    # daniel leaves AR
        assert _wait_until(lambda: not srv._occupied())          # → unclaimed
    # now unoccupied: a fresh AR user can establish from a new place (re-selection re-opened by _unclaim)
    established = client.post("/space/select", json={"matched": False, "lat": 51.5, "lon": -0.12,
                                                     "user": "bob", "cid": "bob2"}).json()
    assert established.get("created_space") == "bob/space-1"


# ---- Phase 4 step 1: per-connection user + public-join gate --------------------------------------
def test_ws_resync_resends_current_snapshot(client):
    # a client that dropped patches while blanked (AR space selection) sends `resync` on un-blank and
    # gets the CURRENT world back, recovering anything added while it was blanked.
    with client.websocket_connect("/ws?user=daniel") as ws:
        ws.receive_json()                                        # initial snapshot
        assert client.post("/module", json={"module": "fireflies", "name": "ff-resync"}).json()["ok"]
        ws.send_json({"type": "resync"})
        snap = None
        for _ in range(6):                                       # drain the broadcast patch → find the snapshot
            m = ws.receive_json()
            if m["type"] == "snapshot":
                snap = m; break
        assert snap is not None
        assert any(e["id"] == "ff-resync" for e in snap["world"]["entities"])


def test_ws_owner_and_public_guest_receive_the_world(srv, client):
    with client.websocket_connect("/ws?user=daniel") as ws:        # owner
        snap = ws.receive_json()
        assert snap["type"] == "snapshot" and snap["owner"] == "daniel"   # owner in snapshot (desktop-guest spawn)
    with client.websocket_connect("/ws?user=bob") as ws:           # guest, world public by default
        assert ws.receive_json()["type"] == "snapshot"
    with client.websocket_connect("/ws") as ws:                    # no user → default (owner)
        assert ws.receive_json()["type"] == "snapshot"


def test_ws_guest_refused_private_session_is_blocked_and_evicted(srv, client):
    _set_session_public(srv, False)                                # visibility is the SESSION's now (§8.2)
    with client.websocket_connect("/ws?user=bob") as ws:           # guest + private → evicted, no world
        msg = ws.receive_json()
        # entry-block mirrors an eviction: the SAME `evicted` signal (client shows overlay + auto-resumes),
        # not a top-only `info` that never resumed.
        assert msg["type"] == "evicted" and "private" in msg["msg"] and "daniel" in msg["msg"]
        assert "bob" not in srv.clients.values()                   # not joined → excluded from broadcasts
        assert "bob" in srv._blocked.values()                      # tracked so a go-public re-admits it
    with client.websocket_connect("/ws?user=daniel") as ws:        # owner still gets in
        assert ws.receive_json()["type"] == "snapshot"


class _FakeWS:
    def __init__(self):
        self.sent = []

    async def send_json(self, m):
        self.sent.append(m)


async def test_regate_bumps_connected_guests_when_the_live_session_goes_private(srv):
    # §8.3: re-gating an already-joined set drops every non-owner guest (with an info line) once the live
    # session is private — the owner stays. (Unit-level: TestClient can't hold a live ws across a POST.)
    import conjure.server as S
    S.clients.clear()
    owner_ws, guest_ws = _FakeWS(), _FakeWS()
    S.clients[owner_ws], S.clients[guest_ws] = "daniel", "bob"
    _set_session_public(srv, False)                                # live session now private
    await S._regate_clients()
    assert guest_ws not in S.clients and S.clients.get(owner_ws) == "daniel"   # guest bumped, owner kept
    assert S._blocked.get(guest_ws) == "bob"                       # kept in _blocked for later re-admit
    assert guest_ws.sent and guest_ws.sent[-1]["type"] == "evicted" and "private" in guest_ws.sent[-1]["msg"]
    assert owner_ws.sent == []                                     # owner untouched
    # go public → re-admit the blocked guest with a fresh snapshot, no reconnect
    _set_session_public(srv, True)
    await S._readmit_clients()
    assert S.clients.get(guest_ws) == "bob" and guest_ws not in S._blocked
    assert guest_ws.sent[-1]["type"] == "snapshot"                 # re-rendered
    S.clients.clear(); S._blocked.clear()


def test_presence_relayed_to_others_and_leave_on_disconnect(srv, client):
    with client.websocket_connect("/ws?user=daniel") as ws1:
        ws1.receive_json()                                          # snapshot
        with client.websocket_connect("/ws?user=bob") as ws2:
            ws2.receive_json()                                      # snapshot
            ws1.send_json({"type": "presence", "pose": {"p": [1, 1.6, 2], "q": [0, 0, 0, 1]}})
            m = ws2.receive_json()                                  # relayed to the OTHER client, tagged
            assert m["type"] == "presence" and m["user"] == "daniel" and m["pose"]["p"] == [1, 1.6, 2]
            daniel = m["client"]                                    # …with the connection it came from
            ws2.send_json({"type": "presence", "pose": {"p": [0, 1.6, 0], "q": [0, 0, 0, 1]}})
            bob = ws1.receive_json()["client"]
            assert daniel and bob and daniel != bob
        leave = ws1.receive_json()                                  # bob disconnected → his avatar drops
        assert leave["type"] == "presence_leave" and leave["user"] == "bob" and leave["client"] == bob


def test_presence_relays_the_plane_relative_head_anchor(srv, client):
    """spaces-geometry §5.5: avatars stream as plane-relative anchors, re-solved on each receiver's walls.
    The relay used to drop the anchor, so every avatar fell back to the shared-frame pose."""
    anchor = {"floor": {"id": "real_floor_1", "offset": 1.6}, "walls": [{"id": "real_wall_1", "offset": 2.0}]}
    with client.websocket_connect("/ws?user=daniel") as ws1:
        ws1.receive_json()
        with client.websocket_connect("/ws?user=bob") as ws2:
            ws2.receive_json()
            ws1.send_json({"type": "presence", "pose": {"p": [1, 1.6, 2], "q": [0, 0, 0, 1]}, "anchor": anchor})
            assert ws2.receive_json()["anchor"] == anchor
            ws1.send_json({"type": "presence", "pose": {"p": [1, 1.6, 2], "q": [0, 0, 0, 1]}, "anchor": "junk"})
            assert "anchor" not in ws2.receive_json()


def test_one_user_on_two_clients_is_two_avatars_and_the_headset_is_the_gaze(srv, client):
    """A browser tab and a headset of the same user: each its own avatar for the others, and the one in XR
    is where the user is looking ("in front of me"), however often the tab reports its camera."""
    import time as _t
    def gaze_z():
        return srv.gaze["daniel"]["origin"][2]
    with client.websocket_connect("/ws?user=daniel") as tab, client.websocket_connect("/ws?user=daniel") as headset:
        tab.receive_json(); headset.receive_json()
        with client.websocket_connect("/ws?user=bob") as bob:
            bob.receive_json()
            headset.send_json({"type": "presence", "pose": {"p": [0, 1.6, 5], "q": [0, 0, 0, 1]}, "xr": True})
            a = bob.receive_json()
            tab.send_json({"type": "presence", "pose": {"p": [0, 1.6, 9], "q": [0, 0, 0, 1]}})
            b = bob.receive_json()
            assert a["user"] == b["user"] == "daniel" and a["client"] != b["client"]
            assert gaze_z() == 5.0                                  # the tab didn't take the gaze
            srv._gaze_xr["daniel"] -= srv.GAZE_XR_HOLD               # the headset went quiet
            tab.send_json({"type": "presence", "pose": {"p": [0, 1.6, 9], "q": [0, 0, 0, 1]}})
            bob.receive_json()
            assert gaze_z() == 9.0                                  # …then the tab is all there is
    assert "daniel" not in srv.gaze and "daniel" not in srv._gaze_xr


def test_presence_relays_a_participant_body_as_an_orb_only(srv, client):
    """A participant's body (client/conjure-body.js) tags its presence `avatar: "orb"`; the relay passes
    that one value on and nothing else a client might put there."""
    with client.websocket_connect("/ws?user=daniel") as ws1:
        ws1.receive_json()
        with client.websocket_connect("/ws?user=claude") as ws2:
            ws2.receive_json()
            ws2.send_json({"type": "presence", "pose": {"p": [0, 1.6, 0], "q": [0, 0, 0, 1]}, "avatar": "orb"})
            m = ws1.receive_json()
            assert m["user"] == "claude" and m["avatar"] == "orb"
            ws2.send_json({"type": "presence", "pose": {"p": [0, 1.6, 0], "q": [0, 0, 0, 1]}, "avatar": "dragon"})
            assert "avatar" not in ws1.receive_json()


def test_gaze_from_pose_derives_forward():
    from conjure.server import _gaze_from_pose
    # identity orientation → looking down -Z from the origin
    g = _gaze_from_pose({"p": [0, 1.6, 0], "q": [0, 0, 0, 1]})
    assert g["origin"] == [0.0, 1.6, 0.0]
    assert g["forward"][0] == 0 and g["forward"][1] == 0 and round(g["forward"][2], 6) == -1.0
    # 90° yaw about +Y → looking down -X
    import math
    s = math.sin(math.pi / 4)
    g2 = _gaze_from_pose({"p": [0, 1.6, 0], "q": [0, s, 0, s]})
    assert round(g2["forward"][0], 6) == -1.0 and round(g2["forward"][2], 6) == 0.0
    assert _gaze_from_pose({"p": [0, 0, 0]}) is None        # no quaternion → no gaze


def test_presence_stores_and_clears_gaze(srv, client):
    with client.websocket_connect("/ws?user=daniel") as ws:
        ws.receive_json()                                   # snapshot
        ws.send_json({"type": "presence", "pose": {"p": [1, 1.6, 2], "q": [0, 0, 0, 1]}})
        # the server records where daniel is looking
        import time as _t
        for _ in range(50):
            if "daniel" in srv.gaze:
                break
            _t.sleep(0.005)
        assert srv.gaze["daniel"]["origin"] == [1.0, 1.6, 2.0]
        assert round(srv.gaze["daniel"]["forward"][2], 6) == -1.0
    assert "daniel" not in srv.gaze                         # cleared when the last socket closes


def _set_gaze(srv, user="daniel", origin=(0, 1.6, 0)):
    srv.gaze[user] = {"origin": list(origin), "forward": [0, 0, -1],
                      "right": [1, 0, 0], "up": [0, 1, 0]}


def test_view_relative_resolves_directions(srv, client):
    _set_gaze(srv)
    def pt(d):
        return client.post("/view_relative", json={"direction": d, "distance": 1.0},
                           headers={"X-Conjure-User": "daniel"}).json()
    assert pt("forward")["point"] == [0.0, 1.6, -1.0]
    assert pt("back")["point"] == [0.0, 1.6, 1.0]
    assert pt("right")["point"] == [1.0, 1.6, 0.0]
    assert pt("left")["point"] == [-1.0, 1.6, 0.0]
    assert pt("up")["point"] == [0.0, 2.6, 0.0]
    assert pt("down")["point"] == [0.0, 0.6, 0.0]
    assert pt("sideways")["ok"] is False               # bad direction


def test_view_relative_raycasts_the_surface_youre_looking_at(srv, client):
    _set_gaze(srv)
    # a wall 3 m ahead (-Z), facing the viewer (normal +Z, rotation 0), 2 m wide x 2.5 m tall
    srv.store.doc["entities"].append({
        "id": "real_wall_7", "transform": {"position": [0, 1.6, -3], "rotation": [0, 0, 0]},
        "components": {"surface": {"extent": [2.0, 2.5]}}, "meta": {"real": True, "semantic": "wall", "friendly_id": 7}})
    r = client.post("/view_relative", json={"direction": "forward"},
                    headers={"X-Conjure-User": "daniel"}).json()
    assert r["ok"] and r["surface"]["id"] == "real_wall_7" and r["surface"]["distance"] == 3.0
    # looking the other way → no surface that way
    assert client.post("/view_relative", json={"direction": "back"},
                       headers={"X-Conjure-User": "daniel"}).json()["surface"] is None


def test_view_relative_lists_nearby_objects_and_needs_gaze(srv, client):
    _set_gaze(srv)
    srv.store.doc["entities"].append({                  # an object 1 m ahead
        "id": "ent_lamp", "transform": {"position": [0, 1.6, -1]}, "meta": {"title": "brass lamp"}})
    r = client.post("/view_relative", json={"direction": "forward"},
                    headers={"X-Conjure-User": "daniel"}).json()
    assert any(n["id"] == "ent_lamp" and n["title"] == "brass lamp" for n in r["nearby"])
    # a user with no live view → graceful error
    assert client.post("/view_relative", json={"direction": "forward"},
                       headers={"X-Conjure-User": "ghost"}).json()["ok"] is False


def test_geolocation_is_read_only_and_never_moves_the_active_space(srv, client):
    _geo_space(srv, "daniel", "home", 37.77, -122.42)
    # /geolocation only DISCOVERS candidates — even a guest's report can't stamp or switch the active
    # space (mutation is deferred to /space/select; who's admitted to commit is step 4).
    r = client.post("/geolocation", json={"lat": 51.5, "lon": -0.12, "user": "bob"}).json()
    assert r["ok"] and "candidates" in r                                 # read-only discovery
    assert srv.spaces.load("daniel", "home")["geolocation"]["lat"] == 37.77   # untouched
    assert srv.active_space == "home" and srv.active_space_owner == "daniel"


# ---- Phase 4 step 4: owner-only writes ----------------------------------------------------------
def test_owner_only_writes_enforced(srv, client):
    box = {"ops": [{"op": "add", "entity": {"id": "b", "components": {}}}]}
    # a guest (user != owner=daniel) is refused with 403
    r = client.post("/patch", json=box, headers={"X-Conjure-User": "bob"})
    assert r.status_code == 403 and r.json()["ok"] is False and "daniel" in r.json()["error"]
    # the owner is allowed
    assert client.post("/patch", json=box, headers={"X-Conjure-User": "daniel"}).status_code == 200
    # no header (direct dev CLI) is treated as the owner — allowed
    assert client.post("/patch", json=box).status_code == 200


def test_realign_is_owner_gated(srv, client):
    """A guest could force everyone to re-capture. Low blast radius — realign only broadcasts a
    `recapture` nudge, and the ingest that follows is itself owner-gated — but it is a write-shaped
    action on the owner's space, so it belongs behind the same gate as the capture it triggers."""
    assert client.post("/space/realign", json={}, headers={"X-Conjure-User": "bob"}).status_code == 403
    assert client.post("/space/realign", json={}, headers={"X-Conjure-User": "daniel"}).status_code == 200


def test_every_geometry_and_scene_write_is_gated(srv, client):
    """Pins gate MEMBERSHIP, not just route existence. `_OWNER_ONLY_PATHS` is matched with `in` —
    exact strings — so renaming a route without updating the set silently ungates it instead of
    404ing. The route-inventory test above would not notice; this does."""
    for p in ("/patch", "/reset", "/space/capture", "/space/realign", "/style_surface",
              "/texture_surface", "/show_surface", "/place_asset", "/place_image", "/set_skybox",
              "/manipulate"):
        assert p in srv._OWNER_ONLY_PATHS, f"{p} is a write but is not owner-gated"
    # The three surface tools resolve the same targets through `_surface_targets` and mutate the same
    # entities, so they gate together or the weakest one is the gate. `/show_surface` shipped ungated
    # for exactly that reason: it gained the shared vocabulary when matching moved server-side, and
    # nothing here asked whether it had gained the shared gate too.
    assert {"/style_surface", "/texture_surface", "/show_surface"} <= srv._OWNER_ONLY_PATHS
    # every gated path must actually be a registered route — a typo would gate nothing
    routes = {r.path for r in srv.app.routes}
    assert srv._OWNER_ONLY_PATHS <= routes, f"gated but unrouted: {srv._OWNER_ONLY_PATHS - routes}"


def test_guest_cannot_edit_the_world_but_reads_are_open(srv, client):
    # the reported bug: a guest styling a surface in the owner's world → still 403 (edit-rights follow ownership)
    assert client.post("/style_surface", json={"target": "door", "color": "blue"},
                       headers={"X-Conjure-User": "bob"}).status_code == 403
    # hiding one is the same edit by another name — a guest who can blank the owner's walls has edited
    # the world, whatever the verb says
    assert client.post("/show_surface", json={"target": "wall", "visible": False},
                       headers={"X-Conjure-User": "bob"}).status_code == 403
    # but reads/listing stay open to guests
    assert client.post("/worlds/list", json={}, headers={"X-Conjure-User": "bob"}).status_code == 200


def test_guest_can_visit_owners_public_session(srv, client):
    # bob creates a world (persists daniel's builder session), making it discoverable in the builder agent
    client.post("/worlds/new", json={"name": "guest-world", "scope": "bob/agents/builder"},
                headers={"X-Conjure-User": "bob"})
    daniels = [a for a in sessions_available(client, "bob/agents/builder") if a["owner"] == "daniel"]
    assert daniels, "daniel's public session should be discoverable in this agent"
    tgt = daniels[0]
    # bob VISITS daniel's session by (owner, name) — resolved in bob's active agent → everyone comes along
    r = client.post("/session/switch",
                    json={"scope": "bob/agents/builder", "owner": "daniel", "session": tgt["title"]},
                    headers={"X-Conjure-User": "bob"}).json()
    assert r["ok"] and r.get("owner") == "daniel" and srv.active_scope == "daniel/agents/builder"
    # ...and bob is a guest: still can't edit daniel's world (owner-only writes)
    assert client.post("/style_surface", json={"target": "wall", "color": "red"},
                       headers={"X-Conjure-User": "bob"}).status_code == 403


def test_visiting_a_private_session_is_refused(srv, client):
    # bob creates a world (his session becomes live), then makes his SESSION private
    client.post("/worlds/new", json={"name": "den", "scope": "bob/agents/builder"},
                headers={"X-Conjure-User": "bob"})
    r0 = client.post("/session/visibility", json={"public": False, "scope": "bob/agents/builder"},
                     headers={"X-Conjure-User": "bob"}).json()
    assert r0["ok"] and r0["public"] is False
    assert "bob" not in {a["owner"] for a in sessions_available(client, "daniel/agents/builder")}
    # daniel can't VISIT bob's private session (by owner+name, in daniel's agent)
    bob_sid = client.get("/sessions", params={"scope": "bob/agents/builder"}).json()["active"]
    r = client.post("/session/switch",
                    json={"scope": "daniel/agents/builder", "owner": "bob", "session": bob_sid}).json()
    assert r["ok"] is False and "private" in r["error"]


def test_visit_resolves_owner_and_session_case_insensitively(srv, client):
    # Voice-friendly: owner + session name resolve exact-then-loose (case + separators).
    client.post("/worlds/new", json={"name": "den", "scope": "bob/agents/builder"},
                headers={"X-Conjure-User": "bob"})
    bob_sid = client.get("/sessions", params={"scope": "bob/agents/builder"}).json()["active"]
    r = client.post("/session/switch", json={
        "scope": "daniel/agents/builder", "owner": "BOB", "session": bob_sid.upper()}).json()
    assert r["ok"] and r.get("owner") == "bob" and srv.active_scope == "bob/agents/builder"


def test_session_visibility_controls_discovery(srv, client):
    sc = "bob/agents/builder"
    # bob creates a world in his session (public by default) → his session is discoverable by others
    assert client.post("/worlds/new", json={"name": "secret", "scope": sc},
                       headers={"X-Conjure-User": "bob"}).json()["ok"]
    owners = lambda: {a["owner"] for a in sessions_available(client, "daniel/agents/builder")}
    assert "bob" in owners()
    # make bob's SESSION private → it drops out of discovery (§8.2)
    r = client.post("/session/visibility", json={"public": False, "scope": sc},
                    headers={"X-Conjure-User": "bob"}).json()
    assert r["ok"] and r["public"] is False
    assert "bob" not in owners()
    # flip it back public
    client.post("/session/visibility", json={"public": True, "scope": sc}, headers={"X-Conjure-User": "bob"})
    assert "bob" in owners()


def test_new_world_defaults_public(srv, client):
    # created with no `public` arg → its session is public by default ⇒ discoverable by other users
    assert client.post("/worlds/new", json={"name": "shared", "scope": "bob/agents/builder"},
                       headers={"X-Conjure-User": "bob"}).json()["ok"]
    assert "bob" in {a["owner"] for a in sessions_available(client, "daniel/agents/builder")}


def test_worlds_list_is_session_local_no_cross_user(srv, client):
    # bob has a public world; the AGENT-facing world list must NOT surface it (docs/specs/agents.md §7.2) —
    # cross-user discovery is gone from /worlds/list and lives only in the shell's /sessions listing.
    client.post("/worlds/new", json={"name": "shared", "scope": "bob/agents/builder"},
                headers={"X-Conjure-User": "bob"})
    listing = client.post("/worlds/list", json={"scope": "daniel/agents/builder"}).json()
    assert "available" not in listing
    assert "shared" not in listing["worlds"]


# ---- step 5: world-creation adopts the active space (D5), else VOID; Path B fallback removed -----------
def test_new_world_adopts_the_active_space(srv, client):
    """D5/step 5: a fresh world is tied to the currently-active shared space up front (build your own world
    in it — D3), so it composes that space's geometry and no anonymous 'home' is ever minted."""
    from conjure import server as S
    # the live (daniel/home) world holds a captured wall; creating a new world saves it into the space,
    # then the new world adopts daniel/home and composes that wall back in.
    srv.store.doc["entities"].append({"id": "real_wall_9", "meta": {"real": True, "semantic": "wall"},
        "transform": {"position": [0, 1, -2]}, "components": {"surface": {"extent": [3, 2.4]}}})
    assert client.post("/worlds/new", json={"name": "loft"}).json()["ok"]
    assert S.active_space == "home" and S.active_space_owner == "daniel"   # resolved the stamped active space
    assert any(e["id"] == "real_wall_9" for e in _entities(client))     # composes the active space's geometry
    # the composed live doc drops the ref (compose pops it), but it's persisted on the world doc
    assert srv.worlds.load("daniel/agents/builder", "loft").doc["environment"]["space"] == "daniel/home"


def test_new_world_is_void_when_no_active_space(srv, client):
    """D5/step 5: with no active space (unclaimed server → active_space == VOID), a new NON-outdoor world is
    born VOID — the honest 'no space yet', not the old anonymous-'home' Path B fallback."""
    from conjure import server as S
    S.active_space = S.VOID                                             # unclaimed: no AR user established a space
    assert client.post("/worlds/new", json={"name": "sketch"}).json()["ok"]
    assert srv.store.doc["environment"]["space"] == "<void>"
    assert S.active_space == "<void>"
    assert "<void>" not in srv.spaces.list("daniel")                   # nothing anonymous minted


def test_outdoor_void_world_has_no_space(srv, client):
    from conjure import server as S
    assert client.post("/worlds/new", json={"name": "beach", "outdoor": True}).json()["ok"]
    assert S.active_space == "<void>"                                  # not tied to a physical space
    assert srv.store.doc["environment"]["space"] == "<void>"
    assert not any(e.get("meta", {}).get("real") for e in srv.store.doc["entities"])  # no space geometry
    # saving a void world creates NO space file and round-trips as void
    S._save_active()
    assert "<void>" not in srv.spaces.list("daniel")
    assert srv.worlds.load("daniel/agents/builder", "beach").doc["environment"]["space"] == "<void>"
    # geolocation is read-only discovery — it never yanks a void world into a physical space (and the
    # client doesn't run space-selection in a void world anyway; it uses canonicalFrame)
    assert client.post("/geolocation", json={"lat": 40.0, "lon": -73.0}).json()["ok"]
    assert S.active_space == "<void>"


def test_agent_switch_keeps_the_live_space(srv, client):
    """Switching agents mints a `default` world in the NEW scope — and it must adopt the live space, or
    you walk out of your own room. Reported from the headset: builder was in a fully-composed room, an
    agent switch landed in a void world, and the new agent correctly reported 'no real surfaces yet'."""
    from conjure import server as S
    srv.store.doc["entities"].append({"id": "real_wall_9", "meta": {"real": True, "semantic": "wall"},
        "transform": {"position": [0, 1, -2]}, "components": {"surface": {"extent": [3, 2.4]}}})
    # `scratch`, not `outdoor`: an outdoor agent's worlds are space-less BY DECLARATION (specs/agents.md §3), so it would
    # pass this test for the wrong reason — or rather fail it for the right one.
    r = client.post("/scope/activate", json={"scope": "daniel/agents/scratch"}).json()
    assert r["ok"] and not r.get("unchanged")
    assert S.active_scope == "daniel/agents/scratch"
    assert S.active_space == "home" and S.active_space_owner == "daniel"     # still in the same room
    assert any(e["id"] == "real_wall_9" for e in _entities(client))          # composes the room's geometry
    assert srv.worlds.load("daniel/agents/scratch", r["id"]).doc["environment"]["space"] == "daniel/home"


def test_a_new_session_first_world_keeps_the_live_space(srv, client):
    """The same hole in the OTHER implicit mint path: `session new` builds the session's first world."""
    from conjure import server as S
    srv.store.doc["entities"].append({"id": "real_floor_3", "meta": {"real": True, "semantic": "floor"},
        "transform": {"position": [0, 0, 0]}, "components": {"surface": {"extent": [4, 4]}}})
    assert client.post("/session/new", json={"scope": S.DEFAULT_SCOPE, "title": "Second"}).json()["ok"]
    assert S.active_space == "home" and S.active_space_owner == "daniel"
    assert any(e["id"] == "real_floor_3" for e in _entities(client))
    assert srv.worlds.load(S.DEFAULT_SCOPE, S.active_world).doc["environment"]["space"] == "daniel/home"


def test_implicit_mint_degrades_to_void_in_someone_elses_private_space(srv, client):
    """`/worlds/new` REFUSES to build in another user's private space (an explicit ask deserves an error).
    An agent switch is navigation and must not hard-fail, so it degrades to VOID instead — never silently
    adopting a space the creator has no right to build in."""
    from conjure import server as S
    _geo_space(srv, "carol", "loft", 1.0, 2.0, public=False)
    monkey = (S.active_space_owner, S.active_space)
    S.active_space_owner, S.active_space = "carol", "loft"
    try:
        assert client.post("/worlds/new", json={"name": "trespass"}).json()["ok"] is False   # explicit → error
        r = client.post("/scope/activate", json={"scope": "daniel/agents/scratch"}).json()   # implicit → VOID
        assert r["ok"]
        assert srv.worlds.load("daniel/agents/scratch", r["id"]).doc["environment"]["space"] == "<void>"
    finally:
        S.active_space_owner, S.active_space = monkey


def test_an_outdoor_agents_worlds_are_space_less_however_they_are_minted(srv, client):
    """An agent whose point is to put you SOMEWHERE ELSE declares `world.outdoor`, and every mint path
    honours it. Without this, the space stamp (which every path now applies) gave the outdoor agent's
    constructor-built first world the whole space you were standing in — measured at 59 surfaces on the
    real capture. `new_world(outdoor=True)` only ever covered "this one world is a sky"."""
    srv.store.doc["entities"].append({"id": "real_wall_9", "meta": {"real": True, "semantic": "wall"},
        "transform": {"position": [0, 1, -2]}, "components": {"surface": {"extent": [3, 2.4]}}})
    # the implicit path: an agent switch mints this scope's first world
    r = client.post("/scope/activate", json={"scope": "daniel/agents/outdoor"}).json()
    assert r["ok"]
    assert srv.worlds.load("daniel/agents/outdoor", r["id"]).doc["environment"]["space"] == "<void>"
    assert not any(e.get("meta", {}).get("real") for e in _entities(client))   # no space composed in
    # the explicit path, with the flag omitted — the agent's declaration still wins
    assert client.post("/worlds/new", json={"name": "dunes",
                                            "scope": "daniel/agents/outdoor"}).json()["ok"]
    assert srv.worlds.load("daniel/agents/outdoor", "dunes").doc["environment"]["space"] == "<void>"


def _probe_agent(tmp_path, monkeypatch, name, block):
    """A throwaway agent definition on a temp search path, so a test can exercise the REAL declaration
    read (`resolve_agent_dir` → `_agent_block`) rather than stubbing the helper it's testing."""
    import json as _json

    from conjure import config as _config
    d = tmp_path / "agents" / name
    d.mkdir(parents=True, exist_ok=True)
    (d / "agent.json").write_text(_json.dumps({"description": "probe", "prompt": "p", **block}))
    monkeypatch.setattr(_config, "AGENTS_PATH", [tmp_path / "agents", _config.BUNDLED_AGENTS_DIR])
    return f"daniel/agents/{name}"


def test_reset_agent_wipes_it_back_to_never_used(srv, client, tmp_path, monkeypatch):
    """specs/agents.md §6.3. Testing a first run means removing every trace of an agent — and every `delete` refuses to
    touch what is currently live, which is exactly the agent you want to reset. So it's its own verb: the
    sequence (purge → clear the pointers that named what was purged → land somewhere coherent) is the
    part that's easy to get wrong, and doing it by hand means editing the live pointer with the server
    down. We did that twice."""
    from conjure import server as S
    scope = _probe_agent(tmp_path, monkeypatch, "throwaway", {
        "session": {"first_world": {"name": "parlour"}}})
    assert client.post("/scope/activate", json={"scope": scope}).json()["ok"]
    client.post("/session/new", json={"scope": scope})           # a second session, with worlds
    assert len(srv.sessions.list(scope)) == 2
    assert S.active_scope == scope                               # …and we are standing in it
    # something distinctive to look for afterwards — session ids are sequential and get REUSED after a
    # purge, so their names prove nothing about whether the contents really went
    client.post("/worlds/new", json={"name": "keepsake", "scope": scope})
    assert srv.worlds.exists(scope, "keepsake")

    r = client.post("/agent/reset", json={"user": "daniel", "agent": "throwaway"}).json()
    assert r["ok"] and r["sessions"] == 2 and r["was_live"] is True
    assert len(srv.sessions.list(scope)) == 1                    # re-entry minted ONE fresh session…
    assert not srv.worlds.exists(scope, "keepsake")              # …and nothing came back with it
    assert r["world"] == "parlour"                               # rebuilt from the agent's opening
    assert S.active_scope == scope
    # the fresh session is genuinely fresh — un-greeted, un-seeded, so the constructor will run again
    sid = srv.sessions.get_active(scope)
    meta = srv.sessions.load_meta(scope, sid)
    assert meta["greeted"] is False and meta["seeded"] is False


def test_reset_keeps_assets_unless_asked(srv, client, tmp_path, monkeypatch):
    """Generated content is expensive and is not part of "the conversation", so it survives by default.
    Pass `assets` when the opening you're testing GENERATES one — otherwise the constructor quietly
    reuses nothing and you never exercise what you meant to."""
    scope = _probe_agent(tmp_path, monkeypatch, "hoarder", {})
    srv.library.upsert("keep.png", kind="image", scope=scope, label="a sky")
    client.post("/scope/activate", json={"scope": scope})

    r = client.post("/agent/reset", json={"user": "daniel", "agent": "hoarder"}).json()
    assert r["ok"] and r["assets"] == 0
    assert srv.library.get("keep.png") is not None               # kept

    r2 = client.post("/agent/reset", json={"user": "daniel", "agent": "hoarder",
                                           "assets": True}).json()
    assert r2["ok"] and r2["assets"] == 1
    assert srv.library.get("keep.png") is None                   # purged on request


def test_reset_refuses_an_agent_that_does_not_exist(srv, client):
    r = client.post("/agent/reset", json={"user": "daniel", "agent": "nosuchagent"}).json()
    assert r["ok"] is False and "nothing to reset" in r["error"]


def test_autosave_never_resurrects_a_deleted_session(srv, client, tmp_path, monkeypatch):
    """What makes the reset simple, and correct on its own: `_save_active` writes the live world back to
    disk, so purging the live session and then letting autosave run would re-create what was just
    removed. Keyed on the session DIRECTORY, not on `session.json` — a session can hold worlds before any
    meta is written, and treating that as deleted would silently disable autosave for it."""
    from conjure import server as S
    scope = _probe_agent(tmp_path, monkeypatch, "ghost", {})
    client.post("/scope/activate", json={"scope": scope})
    sid = S.active_sid
    assert srv.sessions.dir(scope, sid).exists()

    srv.sessions.delete(scope, sid)                              # purged out from under the live pointer
    S._save_active()                                             # must be a no-op, not a resurrection
    assert not srv.sessions.dir(scope, sid).exists()


def test_every_session_mint_path_runs_the_agents_opening(srv, client, tmp_path, monkeypatch):
    """specs/agents.md §7.5. `first_world` used to have exactly one caller — `/session/new`. An agent switch minted a bare
    `default` from `world.on_create` alone, and a session switch hard-coded the name `home`. All three now
    share one builder, so an agent's declared opening happens however you arrive."""
    scope = _probe_agent(tmp_path, monkeypatch, "lounge", {
        "session": {"first_world": {"name": "parlour",
                                    "on_create": [{"cmd": "show_edges", "args": {"on": False}}]}}})

    # (a) agent switch — the path that skipped the opening entirely
    assert client.post("/scope/activate", json={"scope": scope}).json()["world"] == "parlour"
    assert srv.store.doc["environment"]["spacePresentation"]["edgesVisible"] is False

    # (b) session new — the path that always had it
    assert client.post("/session/new", json={"scope": scope}).json()["ok"]
    assert srv.worlds.name_of(scope, srv.active_world) == "parlour"

    # (c) session switch into a session with no world yet — the path that hard-coded `home`
    sid = srv._next_sid(scope)
    srv.sessions.save_meta(scope, sid, {"id": sid, "owner": "daniel", "agent": "lounge",
                                        "title": "Third", "public": True, "active_world": "",
                                        "llm": "", "greeted": False, "seeded": False})
    assert client.post("/session/switch", json={"scope": scope, "session": sid}).json()["ok"]
    assert srv.worlds.name_of(scope, srv.active_world) == "parlour"
    assert srv.store.doc["environment"]["spacePresentation"]["edgesVisible"] is False


def test_a_failing_opening_aborts_and_leaves_you_where_you_were(srv, client, tmp_path, monkeypatch):
    """§5a. The opening is the fallible part of construction (it calls image models), so it is built
    BEFORE anything is written — an abort is therefore a no-op with nothing to roll back, and the answer
    to "where do you go" is *nowhere*. Prototype-phase choice: a half-constructed session is worse than a
    refused switch."""
    from conjure import server as S
    scope = _probe_agent(tmp_path, monkeypatch, "doomed", {
        "session": {"first_world": {"name": "nope", "on_create": [
            {"tool": "generate_skybox_image", "args": {"description": "a sky"}, "as": "sky"},
            {"tool": "set_skybox", "args": {"image_id": "${sky.image_id}"}}]}}})
    monkeypatch.setattr(S, "image_generators", {})        # no generator ⇒ the constructor fails
    before_scope, before_world = S.active_scope, S.active_world

    r = client.post("/scope/activate", json={"scope": scope}).json()
    assert r["ok"] is False and "constructor failed" in r["error"]
    assert S.active_scope == before_scope and S.active_world == before_world   # you did not move
    assert srv.worlds.list(scope) == []                                        # and nothing was written
    assert srv.sessions.list(scope) == []

    # the explicit route refuses identically
    r2 = client.post("/session/new", json={"scope": scope}).json()
    assert r2["ok"] is False and "constructor failed" in r2["error"]
    assert srv.sessions.list(scope) == []


def test_an_agent_can_declare_its_sessions_private(srv, client, tmp_path, monkeypatch):
    """Sessions are public by default because the shared experience is the feature — but an agent can be
    private BY NATURE, and the only lever before this was to instruct the model to flip visibility on its
    first turn. That makes privacy contingent on an LLM remembering to act. Now it's a declaration, and
    it holds on EVERY mint path, not just the explicit one."""
    from conjure import server as S
    scope = _probe_agent(tmp_path, monkeypatch, "hush", {"session": {"public": False}})
    # implicit path — an agent switch mints this scope's first session
    assert client.post("/scope/activate", json={"scope": scope}).json()["ok"]
    assert srv.sessions.load_meta(scope, "session-1")["public"] is False
    # and it is live, so every gate that keys on the live session's visibility sees private
    assert S._active_public() is False

    # explicit path — `session new` in the same scope
    assert client.post("/session/new", json={"scope": scope}).json()["ok"]
    assert srv.sessions.load_meta(scope, "session-2")["public"] is False


def test_a_session_is_public_unless_the_agent_says_otherwise(srv, client, tmp_path, monkeypatch):
    """The other half — an agent that declares nothing, and one that declares public explicitly."""
    from conjure import server as S
    scope = _probe_agent(tmp_path, monkeypatch, "chatty", {"session": {"greeting": "hi"}})
    assert client.post("/scope/activate", json={"scope": scope}).json()["ok"]
    assert srv.sessions.load_meta(scope, "session-1")["public"] is True
    assert S._active_public() is True


def test_session_visibility_default_is_read_off_the_declaration(srv, tmp_path, monkeypatch):
    """The unit behind the two above: opt-in, and an unreadable def is public (the safe-for-sharing
    default, matching every other agent)."""
    from conjure import server as S
    assert S._agent_session_public(
        _probe_agent(tmp_path, monkeypatch, "hush2", {"session": {"public": False}})) is False
    assert S._agent_session_public(S.DEFAULT_SCOPE) is True
    assert S._agent_session_public("daniel/agents/nonexistent") is True


def test_only_the_declaring_agent_is_outdoor(srv):
    """`world.outdoor` is opt-in and read off the agent definition, so it can't leak between agents."""
    from conjure import server as S
    assert S._agent_wants_outdoor("daniel/agents/outdoor") is True
    assert S._agent_wants_outdoor("daniel/agents/builder") is False
    assert S._agent_wants_outdoor("daniel/agents/nonexistent") is False    # unreadable def ⇒ not outdoor


def test_a_normal_agent_still_adopts_the_space(srv, client):
    """The other half: `world.outdoor` is opt-in, so an agent that doesn't declare it is unaffected."""
    srv.store.doc["entities"].append({"id": "real_wall_9", "meta": {"real": True, "semantic": "wall"},
        "transform": {"position": [0, 1, -2]}, "components": {"surface": {"extent": [3, 2.4]}}})
    assert client.post("/worlds/new", json={"name": "loft"}).json()["ok"]
    assert srv.worlds.load("daniel/agents/builder", "loft").doc["environment"]["space"] == "daniel/home"


def test_an_outdoor_agent_may_be_used_inside_someone_elses_private_space(srv, client):
    """An outdoor world wants no space, so the build-permission question doesn't arise — refusing here
    would mean you couldn't switch to a sky agent while standing in a friend's room."""
    from conjure import server as S
    _geo_space(srv, "carol", "loft", 1.0, 2.0, public=False)
    keep = (S.active_space_owner, S.active_space)
    S.active_space_owner, S.active_space = "carol", "loft"
    try:
        assert client.post("/worlds/new", json={"name": "trespass"}).json()["ok"] is False   # builder: refused
        r = client.post("/worlds/new", json={"name": "sky", "scope": "daniel/agents/outdoor"}).json()
        assert r["ok"] is True                                                               # outdoor: fine
        assert srv.worlds.load("daniel/agents/outdoor", "sky").doc["environment"]["space"] == "<void>"
    finally:
        S.active_space_owner, S.active_space = keep


def test_agent_switch_mints_a_session_marked_fresh(srv, client):
    """A session born of an agent switch must carry `greeted`/`seeded` = False, like one from
    `/session/new`. The agent server's constructor hooks gate on `is not False` (an ABSENT flag means a
    legacy session it must not retro-greet), so omitting them here meant a switched-to agent NEVER seeded
    its state or spoke its greeting. Reported as 'why no state file at all?'."""
    assert client.post("/scope/activate", json={"scope": "daniel/agents/scratch"}).json()["ok"]
    meta = srv.sessions.load_meta("daniel/agents/scratch", "session-1")
    assert meta["greeted"] is False and meta["seeded"] is False
    # and the explicit path still agrees — one shape of fresh-session meta, not two
    assert client.post("/session/new", json={"scope": "daniel/agents/scratch"}).json()["ok"]
    fresh = srv.sessions.load_meta("daniel/agents/scratch", "session-2")
    assert fresh["greeted"] is False and fresh["seeded"] is False


def test_ensure_session_does_not_reset_an_existing_sessions_flags(srv):
    """Only a NEWLY created session is marked fresh — re-ensuring a session that has already greeted must
    not make it greet again."""
    from conjure import server as S
    scope = "daniel/agents/outdoor"
    S._ensure_session(scope, "session-1")
    meta = srv.sessions.load_meta(scope, "session-1")
    meta.update(greeted=True, seeded=True)
    srv.sessions.save_meta(scope, "session-1", meta)
    S._ensure_session(scope, "session-1")                       # again — must be a no-op on the flags
    again = srv.sessions.load_meta(scope, "session-1")
    assert again["greeted"] is True and again["seeded"] is True


def test_space_for_new_world_is_the_one_stamp_every_mint_path_shares(srv):
    """The unit behind the three tests above — plus the boot opt-out, the one caller that legitimately
    runs before any space is resolved."""
    from conjure import server as S
    assert S._space_for_new_world(S.DEFAULT_SCOPE) == "daniel/home"          # live space, not yet on disk
    assert S._space_for_new_world(S.DEFAULT_SCOPE, outdoor=True) == "<void>"
    S.active_space = S.VOID
    assert S._space_for_new_world(S.DEFAULT_SCOPE) == "<void>"               # nothing live to adopt
    # `adopt_space=False` leaves the ref off entirely, so `_activate` reads it as "no space chosen yet"
    assert "space" not in S._new_world_store(S.DEFAULT_SCOPE, adopt_space=False).doc["environment"]


# ---- step 6: space visibility (D8) — public space = anyone builds; private = owner-only creation --------
def test_set_space_visibility_defaults_to_active_and_is_scope_bound(srv, client):
    _geo_space(srv, "daniel", "home", 37.77, -122.42)            # active space daniel/home (public)
    _geo_space(srv, "carol", "loft", 1.0, 2.0)                   # someone else's space
    # owner toggles their CURRENT space private (name omitted ⇒ the active space they own)
    r = client.post("/space/visibility", json={"public": False}).json()
    assert r["ok"] and r["space"] == "daniel/home" and r["public"] is False
    assert srv.spaces.load("daniel", "home")["public"] is False
    # scope-bound: bob can't change carol's space (it's not in bob's scope)
    r2 = client.post("/space/visibility", json={"public": False, "scope": "bob/agents/builder",
                                                "name": "loft"}).json()
    assert r2["ok"] is False and "no space" in r2["error"]


def test_private_space_blocks_others_world_creation(srv, client):
    """D8: only the owner may create worlds in a PRIVATE space; making it public re-opens creation. Not
    retroactive — the owner's existing worlds are untouched."""
    _geo_space(srv, "daniel", "home", 37.77, -122.42)
    client.post("/space/visibility", json={"public": False})    # daniel makes his active space private
    # a guest can't build their own world in daniel's private space
    r = client.post("/worlds/new", json={"name": "bobworld", "scope": "bob/agents/builder"},
                    headers={"X-Conjure-User": "bob"}).json()
    assert r["ok"] is False and "private" in r["error"]
    assert not srv.worlds.exists("bob/agents/builder", "bobworld")
    # the owner can still build in their own space
    assert client.post("/worlds/new", json={"name": "danworld"}).json()["ok"]
    # re-open it → the guest can now build their own world in it (D3, "your world in someone else's space")
    client.post("/space/visibility", json={"public": True})
    assert client.post("/worlds/new", json={"name": "bobworld", "scope": "bob/agents/builder"},
                       headers={"X-Conjure-User": "bob"}).json()["ok"]
    assert srv.worlds.load("bob/agents/builder", "bobworld").doc["environment"]["space"] == "daniel/home"


def test_space_select_refuses_building_in_a_private_space_with_no_world(srv, client):
    # a co-located non-owner who matches a PRIVATE space with no joinable world can't mint one there (D8)
    srv.spaces.save("daniel", "home", {"owner": "daniel", "name": "home", "public": False,
        "geolocation": {"lat": 37.77, "lon": -122.42}, "surfaces": [], "boundary": None})
    r = client.post("/space/select", json={"matched": True, "owner": "daniel", "name": "home",
                                           "user": "bob", "cid": "b1"}).json()
    assert r.get("refused") is True and "private" in r["msg"]
    assert srv.worlds.list("bob/agents/builder") == []          # nothing built for bob


def sessions_available(client, scope):
    """Other users' PUBLIC sessions the shell offers to visit (docs/specs/agents.md §7.2) — the discovery
    that replaced the agent-facing 'available worlds' list."""
    return client.get("/sessions", params={"scope": scope}).json()["available"]


def test_guest_may_create_and_switch_worlds_everyone_comes_along(srv, client):
    # navigation is NOT owner-gated: a guest creates a world in their OWN scope and everyone comes along.
    r = client.post("/worlds/new", json={"name": "guest-world", "scope": "bob/agents/builder"},
                    headers={"X-Conjure-User": "bob"})
    assert r.status_code == 200 and r.json()["ok"] is True
    # having created it, the guest now owns the active world and CAN edit it (active_scope flipped to bob)
    assert srv.active_scope == "bob/agents/builder"
    assert client.post("/style_surface", json={"target": "wall", "color": "red"},
                       headers={"X-Conjure-User": "bob"}).status_code == 200
    # and switching back to daniel's world re-protects it from the guest
    client.post("/worlds/switch", json={"name": "default", "scope": "daniel/agents/builder"},
                headers={"X-Conjure-User": "bob"})
    assert client.post("/style_surface", json={"target": "wall", "color": "blue"},
                       headers={"X-Conjure-User": "bob"}).status_code == 403


# ---- admin: dir / delete over the user→{worlds,spaces,assets} namespace (shell `dir`/`delete`) ------
def _wname(srv, scope=None, wid=None):
    """The display name of a world id — `active_world` is an ID now, so tests compare names through this."""
    return srv.worlds.name_of(scope or srv.active_scope, wid or srv.active_world)


def _seed_worlds(srv, scope, *names):
    from conjure.world import WorldStore
    for n in names:
        srv.worlds.save(scope, n, WorldStore(
            {"id": n, "name": n, "rev": 0, "environment": {}, "entities": []}))


def _seed_space(srv, user, name, *, geo=None, surfaces=1, display=None):
    # `name` is the FILE key (the permanent `space-N` id in real use); `display` is the renameable
    # human name, which defaults to the key so existing callers are unchanged.
    srv.spaces.save(user, name, {
        "owner": user, "name": display or name, "public": True, "geolocation": geo,
        "surfaces": [{"id": f"s{i}"} for i in range(surfaces)], "boundary": {}})


def _seed_asset(srv, id, scope, **fields):
    srv.library.upsert(id, kind="model", scope=scope, public=1, **fields)


from conjure.world import MIGRATED_SID


def _ls(client, path):
    r = client.post("/admin/tree", json={"path": path}).json()
    assert r["ok"] is True, r
    return {c["label"] for c in r["children"]}


def _refs(client, path):
    """What each row is ADDRESSED by, which is its label unless the two differ (assets)."""
    r = client.post("/admin/tree", json={"path": path}).json()
    assert r["ok"] is True, r
    return {c.get("ref") or c["label"] for c in r["children"]}


def test_admin_tree_lists_one_level_at_a_time(srv, client):
    # `dir` walks the namespace a level at a time — the old recursive dump was unusable at any real size.
    _seed_worlds(srv, "alice/agents/builder", "w1")
    _seed_space(srv, "alice", "living-room")
    _seed_asset(srv, "bob-asset", "bob/agents/builder", label="thing")
    assert {"alice", "bob"} <= _ls(client, "/")
    assert _ls(client, "/alice") == {"agents", "spaces"}
    assert _ls(client, "/alice/agents") == {"builder"}
    assert _ls(client, "/alice/spaces") == {"living-room"}
    # An asset row leads with its LABEL like every other row; the id rides in `ref`, because a label is
    # neither unique nor guaranteed present and so can't be the address (docs/backlogs/agents.md).
    assert _ls(client, "/bob/agents/builder/assets") == {"thing"}
    assert _refs(client, "/bob/agents/builder/assets") == {"bob-asset"}


def test_admin_tree_exposes_the_agent_and_session_levels(srv, client):
    # Worlds are stored PER SESSION (WorldRepository routes to the scope's active session), so the path
    # says so: hiding it merges two sessions' worlds into one indistinguishable list.
    _seed_worlds(srv, "alice/agents/builder", "w1", "w2")
    sid = srv.sessions.get_active("alice/agents/builder") or MIGRATED_SID
    assert _ls(client, "/alice/agents/builder") == {"sessions", "state", "assets", "worlds"}
    assert _ls(client, "/alice/agents/builder/sessions") == {sid}
    assert _ls(client, f"/alice/agents/builder/sessions/{sid}") == {"worlds", "state"}
    assert _ls(client, f"/alice/agents/builder/sessions/{sid}/worlds") == {"w1", "w2"}


def test_worlds_shortcut_resolves_to_the_active_session(srv, client):
    _seed_worlds(srv, "alice/agents/builder", "w1", "w2")
    sid = srv.sessions.get_active("alice/agents/builder") or MIGRATED_SID
    r = client.post("/admin/tree", json={"path": "/alice/agents/builder/worlds"}).json()
    assert {c["label"] for c in r["children"]} == {"w1", "w2"}
    # it reports the REAL path it resolved to, so a remembered cwd can never go stale
    assert r["path"] == f"/alice/agents/builder/sessions/{sid}/worlds"


def _seed_session(srv, scope, sid, **meta):
    """A second session under `scope`, with worlds of its own — the setup the path verbs got wrong."""
    srv.sessions.save_meta(scope, sid, {"id": sid, "owner": scope.split("/")[0],
                                        "agent": scope.rsplit("/", 1)[-1], "public": True, **meta})


def test_renaming_a_session_by_path_renames_THAT_session_not_the_active_one(srv, client):
    # `rename session-1 <title>` retitled the ACTIVE session instead: the shell resolved the path, got the
    # right sid back in `fields`, then posted /session/rename with only `scope` — and the endpoint
    # defaults a missing `session` to the active one. The path was decoration.
    scope = "alice/agents/builder"
    _seed_worlds(srv, scope, "w1")
    live = srv.sessions.get_active(scope) or MIGRATED_SID
    _seed_session(srv, scope, "session-9", title="Nine")
    _seed_session(srv, scope, live, title="Live")   # worlds can exist before any session.json does

    r = client.post("/session/rename", json={"scope": scope, "session": "session-9",
                                             "title": "renamed"}).json()
    assert r["ok"] is True and r["session"] == "session-9"
    assert srv.sessions.load_meta(scope, "session-9")["title"] == "renamed"
    assert srv.sessions.load_meta(scope, live)["title"] == "Live"      # the active one is untouched

    # visibility took the same shortcut
    v = client.post("/session/visibility", json={"scope": scope, "session": "session-9",
                                                 "public": False}).json()
    assert v["ok"] is True
    assert srv.sessions.load_meta(scope, "session-9")["public"] is False
    assert srv.sessions.load_meta(scope, live).get("public", True) is True


def test_renaming_a_world_targets_the_named_session_not_the_live_one(srv, client):
    # Worlds are stored PER SESSION, so a bare scope means "the live session" — and with a same-named
    # world in both, renaming one in a non-live session silently renamed the live session's copy.
    scope = "alice/agents/builder"
    _seed_worlds(srv, scope, "shared")                                 # in the LIVE session
    _seed_session(srv, scope, "session-9", title="Nine")
    other = srv.sessions.worlds(scope, "session-9")
    from conjure.world import WorldStore
    other.save("shared", WorldStore({"id": "shared", "name": "shared", "rev": 0,
                                     "environment": {}, "entities": []}))
    live = srv.sessions.get_active(scope) or MIGRATED_SID

    r = client.post("/worlds/rename", json={"scope": scope, "session": "session-9",
                                            "name": "shared", "new_name": "moved"}).json()
    assert r["ok"] is True
    assert other.list() == ["moved"]                                   # the one we named
    assert srv.sessions.worlds(scope, live).list() == ["shared"]       # the live one is untouched

    bad = client.post("/worlds/rename", json={"scope": scope, "session": "session-404",
                                              "name": "shared", "new_name": "x"}).json()
    assert bad["ok"] is False and "session-404" in bad["error"]


def test_a_session_lists_under_its_TITLE_and_that_label_is_addressable(srv, client):
    # A row is led by what you address it as — a world row leads with its name, so a session row leads
    # with its title. The invariant that matters is the round trip: whatever `dir` prints must resolve.
    scope = "alice/agents/builder"
    _seed_worlds(srv, scope, "w1")
    sid = srv.sessions.get_active(scope) or MIGRATED_SID
    _seed_session(srv, scope, sid, title="Kitchen Table")

    rows = client.post("/admin/tree", json={"path": f"/{scope}/sessions"}).json()["children"]
    row = next(r for r in rows if r["label"] == "Kitchen Table")
    # The id is the stable handle, so it rides in `ref` — but it is not what you read a list for, so it
    # stays out of the visible cells (`dir -l` and `disk` show it).
    assert row["ref"] == sid
    assert not any(sid in c for c in row["cells"])
    assert _ls(client, f"/{scope}/sessions/Kitchen Table") == {"worlds", "state"}

    # an unnamed session leads with its id, and doesn't then repeat it as a ref
    _seed_session(srv, scope, "session-9")
    bare = next(r for r in client.post("/admin/tree", json={"path": f"/{scope}/sessions"}).json()["children"]
                if r["label"] == "session-9")
    assert "ref" not in bare and not any("session-9" in c for c in bare["cells"])


def test_session_titles_must_be_unique_like_world_and_space_names(srv, client):
    # Worlds and spaces have always refused a duplicate name. Sessions didn't, so two could both be
    # 'Home' — and `_resolve_sid` returns None on an ambiguous match, so the error read "no session
    # 'Home'": doesn't-exist when it meant matches-two.
    scope = "alice/agents/builder"
    _seed_worlds(srv, scope, "w1")
    _seed_session(srv, scope, "session-8", title="Home")
    _seed_session(srv, scope, "session-9", title="Away")

    dup = client.post("/session/rename", json={"scope": scope, "session": "session-9",
                                               "title": "home"}).json()      # collides loosely
    assert dup["ok"] is False and "session-8" in dup["error"]
    assert srv.sessions.load_meta(scope, "session-9")["title"] == "Away"     # unchanged

    # renaming a session to what it is already called is not a collision with itself
    same = client.post("/session/rename", json={"scope": scope, "session": "session-9",
                                                "title": "Away"}).json()
    assert same["ok"] is True

    # a title that would shadow ANOTHER session's id is refused too
    shadow = client.post("/session/rename", json={"scope": scope, "session": "session-9",
                                                  "title": "Session 8"}).json()
    assert shadow["ok"] is False and "session-8" in shadow["error"]


def test_session_titles_are_cleaned_on_write_like_world_and_space_names(srv, client):
    # A title carrying its own quotes can never be typed back — shlex eats them on the way in. Worlds and
    # spaces always survived this because they match through `slug`, which drops punctuation; sessions
    # matched on a key that kept it, so a quoted title was unreachable by any form of itself.
    scope = "alice/agents/builder"
    _seed_worlds(srv, scope, "w1")
    _seed_session(srv, scope, "session-9", title="Nine")

    r = client.post("/session/rename", json={"scope": scope, "session": "session-9",
                                             "title": '"Session 1" "alien"'}).json()
    assert r["ok"] is True and r["title"] == "Session 1 alien"
    assert srv.sessions.load_meta(scope, "session-9")["title"] == "Session 1 alien"
    # …and it round-trips: the cleaned title addresses its own session
    assert client.post("/session/rename", json={"scope": scope, "session": "Session 1 alien",
                                                "title": "Nine"}).json()["session"] == "session-9"
    # a title with nothing usable in it is refused rather than stored
    bad = client.post("/session/rename", json={"scope": scope, "session": "session-9",
                                               "title": '""'}).json()
    assert bad["ok"] is False
    assert srv.sessions.load_meta(scope, "session-9")["title"] == "Nine"   # unchanged


def test_a_session_titled_with_quotes_ALREADY_on_disk_is_still_reachable(srv, client):
    # Cleaning stops new ones; matching punctuation-insensitively (like slug, which worlds and spaces have
    # always used) is what reaches the ones already written — so they can be renamed without a migration.
    scope = "alice/agents/builder"
    _seed_worlds(srv, scope, "w1")
    _seed_session(srv, scope, "session-9", title='"Session 1" "alien"')   # written by the old parser
    r = client.post("/session/rename", json={"scope": scope, "session": "Session 1 alien",
                                             "title": "recovered"}).json()
    assert r["ok"] is True and r["session"] == "session-9"
    assert srv.sessions.load_meta(scope, "session-9")["title"] == "recovered"


def test_admin_path_addresses_a_session_by_its_title(srv, client):
    # `dir` prints the title in every session row, so a path has to accept it — otherwise the listing is
    # a liar and `rename "Session 1" Home` comes back "no session 'Session 1'". Same resolver the
    # /session/* endpoints use, so the shell and the API agree on what a reference means.
    scope = "alice/agents/builder"
    _seed_worlds(srv, scope, "w1")
    sid = srv.sessions.get_active(scope) or MIGRATED_SID
    meta = srv.sessions.load_meta(scope, sid) if srv.sessions.exists(scope, sid) else {"id": sid}
    meta["title"] = "Session 1"
    srv.sessions.save_meta(scope, sid, meta)

    assert _ls(client, f"/{scope}/sessions/{sid}") == {"worlds", "state"}          # by id, as before
    assert _ls(client, f"/{scope}/sessions/Session 1") == {"worlds", "state"}      # by exact title
    assert _ls(client, f"/{scope}/sessions/session 1") == {"worlds", "state"}      # loose: case
    assert _ls(client, f"/{scope}/sessions/Session-1") == {"worlds", "state"}      # loose: separators
    # …and it still resolves to the canonical ID path, so a remembered cwd can't go stale.
    r = client.post("/admin/tree", json={"path": f"/{scope}/sessions/Session 1/worlds"}).json()
    assert r["ok"] is True and r["path"] == f"/{scope}/sessions/{sid}/worlds"

    bad = client.post("/admin/tree", json={"path": f"/{scope}/sessions/Session 9"}).json()
    assert bad["ok"] is False and "Session 9" in bad["error"]


def test_admin_tree_unknown_user_errors(srv, client):
    r = client.post("/admin/tree", json={"path": "/nobody"}).json()
    assert r["ok"] is False and "nobody" in r["error"]


def test_admin_delete_single_world(srv, client):
    _seed_worlds(srv, "alice/agents/builder", "w1", "w2")
    r = client.post("/admin/delete", json={"path": "/alice/agents/builder/worlds/w1"}).json()
    assert r["ok"] is True
    assert srv.worlds.list("alice/agents/builder") == ["w2"]


def test_admin_delete_all_spaces(srv, client):
    _seed_space(srv, "alice", "room-a")
    _seed_space(srv, "alice", "room-b")
    r = client.post("/admin/delete", json={"path": "/alice/spaces"}).json()
    assert r["ok"] is True and "2 spaces" in r["deleted"]
    assert srv.spaces.list("alice") == []


def test_admin_delete_whole_user(srv, client):
    _seed_worlds(srv, "alice/agents/builder", "w1")
    _seed_space(srv, "alice", "room-a")
    _seed_asset(srv, "alice-asset", "alice/agents/builder")
    r = client.post("/admin/delete", json={"path": "/alice"}).json()
    assert r["ok"] is True
    assert srv.worlds.list("alice/agents/builder") == []
    assert srv.spaces.list("alice") == []
    assert srv.library.count_by_user("alice") == 0


def test_admin_delete_single_asset_scoped(srv, client):
    _seed_asset(srv, "keep", "alice/agents/builder")
    _seed_asset(srv, "drop", "alice/agents/builder")
    r = client.post("/admin/delete", json={"path": "/alice/agents/builder/assets/drop"}).json()
    assert r["ok"] is True
    assert srv.library.get("drop") is None and srv.library.get("keep") is not None


def test_a_world_row_names_its_space_rather_than_its_id(srv, client):
    # `environment.space` stores `<owner>/<space-id>` so a rename strands nothing — but an id is not what
    # a person reading a listing wants, and it never said whose space it was either.
    _seed_space(srv, "alice", "space-1", display="Living Room")
    _seed_worlds(srv, "alice/agents/builder", "w1")
    sid = srv.sessions.get_active("alice/agents/builder") or MIGRATED_SID
    wdir = srv.sessions.worlds("alice/agents/builder", sid)
    st = wdir.load("w1")
    st.doc["environment"] = {"space": "alice/space-1"}
    wdir.save("w1", st)
    row = client.post("/admin/tree", json={"path": "/alice/agents/builder/worlds/w1"}).json()["self"]
    assert "Living Room" in row["cells"] and not any("space-1" in c for c in row["cells"])


def test_a_sessions_active_world_is_an_id_and_is_kept_current(srv, client):
    # The field was written once at creation and never again, and its two writers disagreed on the type:
    # /session/new stored a NAME while _ensure_session stored an ID. Now it is always the id, updated on
    # every switch, and rendered as a name for anyone reading it.
    scope = srv.DEFAULT_SCOPE
    _seed_worlds(srv, scope, "meadow")
    r = client.post("/worlds/switch", json={"scope": scope, "name": "meadow"}).json()
    assert r["ok"] is True
    sid = srv.sessions.get_active(scope)
    meta = srv.sessions.load_meta(scope, sid)
    assert meta["active_world"] == r["id"]                    # the id, not "meadow"
    listed = client.get("/sessions", params={"scope": scope}).json()
    row = next(x for x in listed["sessions"] if x["id"] == sid)
    assert row["active_world"] == r["id"] and row["active_world_name"] == "meadow"


def test_a_legacy_name_valued_active_world_still_renders(srv, client):
    # Metas written before the id migration hold a NAME. Coerced at read time rather than rewritten.
    scope = srv.DEFAULT_SCOPE
    _seed_worlds(srv, scope, "meadow")
    sid = srv.sessions.get_active(scope) or MIGRATED_SID
    srv.sessions.save_meta(scope, sid, {"id": sid, "title": "Session 1", "public": True,
                                        "active_world": "meadow"})     # the old shape, on disk
    row = next(x for x in client.get("/sessions", params={"scope": scope}).json()["sessions"]
               if x["id"] == sid)
    assert row["active_world_name"] == "meadow"


def _blob(srv, name, size=64):
    """Write a file into the asset store. The `srv` fixture points ASSET_CACHE at the tmp root, which is
    also where library.db and users/ live — realistic enough for everything else, but `gc` reads the
    whole directory, so these tests give it a dedicated one."""
    srv.ASSET_CACHE.mkdir(parents=True, exist_ok=True)
    (srv.ASSET_CACHE / name).write_bytes(b"x" * size)


@pytest.fixture
def assets_dir(srv, monkeypatch, tmp_path):
    d = tmp_path / "assets"
    d.mkdir(exist_ok=True)
    monkeypatch.setattr(srv, "ASSET_CACHE", d)
    return d


# ---- the ops Assets tab's routes (docs/specs/ops.md §7) ------------------------------------------------

def test_admin_assets_lists_every_owner_with_facets(srv, client):
    _seed_asset(srv, "a1.glb", "alice/agents/builder", label="oak")
    _seed_asset(srv, "b1.glb", "bob/agents/outdoor", label="pine")
    r = client.get("/admin/assets").json()
    assert r["ok"] and r["total"] == 2 and r["facets"]["scopes"] == {"alice/agents/builder": 1, "bob/agents/outdoor": 1}
    r = client.get("/admin/assets", params={"owner": "bob", "q": "PIN"}).json()
    assert [x["id"] for x in r["rows"]] == ["b1.glb"]


def test_admin_asset_detail_says_where_it_is_placed(srv, client, assets_dir):
    """"Used in" names the world AND what in it holds the reference — an entity or the environment (a
    surface's styling lives there) — because the question is what breaks, not whether to keep the file."""
    scope = "alice/agents/builder"
    _seed_worlds(srv, scope, "w1")
    sid = srv.sessions.get_active(scope) or MIGRATED_SID
    wdir = srv.sessions.worlds(scope, sid)
    st = wdir.load("w1")
    st.doc["entities"] = [{"id": "lamp", "components": {"gltf-model": "/assets/a1.glb"}},
                          {"id": "box", "components": {}}]
    st.doc["environment"] = {"surfaces": {"wall-1": {"src": "/assets/a1.glb"}}}
    wdir.save("w1", st)
    _seed_asset(srv, "a1.glb", scope, label="lamp", attributes={"tris": 10})
    _seed_asset(srv, "a2.glb", scope, label="shade")
    srv.library.add_relation("a1.glb", "a2.glb", "part_of")
    srv.library.add_relation("a1.glb", "gone.glb", "voiced_by")
    _blob(srv, "a1.glb")
    d = client.get("/admin/assets/a1.glb").json()
    assert d["ok"] and d["attributes"] == {"tris": 10} and d["file"]["exists"]
    assert "attributes" not in d["asset"]                                  # parsed, not repeated raw
    (use,) = d["used"]["uses"]
    assert use["kind"] == "world" and use["entities"] == ["lamp"] and use["environment"] is True
    assert use["label"] == "w1" and "/worlds/wld_" in use["path"] and use["scope"] == scope
    links = {(l["type"], l["other"]): l for l in d["links"]}
    assert links[("part_of", "a2.glb")]["label"] == "shade" and links[("part_of", "a2.glb")]["direction"] == "out"
    assert links[("voiced_by", "gone.glb")]["missing"] is True             # a dangling edge is shown as one
    assert client.get("/admin/assets/a2.glb").json()["used"]["uses"] == []
    assert client.get("/admin/assets/nope.glb").status_code == 404


def test_admin_asset_thumb_is_small_cached_and_only_for_pictures(srv, client, assets_dir, tmp_path):
    import io

    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (1200, 600), "blue").save(buf, "PNG")
    (assets_dir / "sky.png").write_bytes(buf.getvalue())
    srv.library.upsert("sky.png", kind="skybox", scope="alice/agents/builder", label="sky", filename="sky.png")
    r = client.get("/admin/assets/sky.png/thumb", params={"w": 300})
    assert r.status_code == 200 and r.headers["content-type"] == "image/webp"
    assert Image.open(io.BytesIO(r.content)).size == (320, 160)           # snapped width, aspect kept
    assert (srv.THUMB_DIR / "sky-320.webp").is_file()
    assert not any(p.suffix == ".webp" for p in assets_dir.iterdir())     # never in the asset store
    _seed_asset(srv, "m.glb", "alice/agents/builder", label="m")
    assert client.get("/admin/assets/m.glb/thumb").status_code == 404


def test_a_rendered_thumbnail_is_stored_re_encoded_and_served_by_revision(srv, client, assets_dir):
    """Models and clips are drawn by the ops page and kept here (ops.md §7.4): 404 until drawn, then that
    revision only, re-encoded rather than stored as sent, and only for the kinds the page draws."""
    import io

    from PIL import Image
    _seed_asset(srv, "m.glb", "alice/agents/builder", label="m")
    assert client.get("/admin/assets/m.glb/thumb", params={"rev": 1}).status_code == 404
    buf = io.BytesIO(); Image.new("RGB", (480, 300), "red").save(buf, "PNG")
    r = client.put("/admin/assets/m.glb/thumb", params={"rev": 1}, content=buf.getvalue())
    assert r.status_code == 200 and r.json()["ok"]
    listed = {r["id"]: r for r in client.get("/admin/assets", params={"thumb_rev": 1}).json()["rows"]}
    assert listed["m.glb"]["thumb"] is True                                      # the page need not ask
    assert client.get("/admin/assets", params={"thumb_rev": 2}).json()["rows"][0].get("thumb") is False
    got = client.get("/admin/assets/m.glb/thumb", params={"rev": 1})
    assert got.status_code == 200 and got.headers["content-type"] == "image/webp"
    assert Image.open(io.BytesIO(got.content)).format == "WEBP"                  # re-encoded, not as sent
    assert client.get("/admin/assets/m.glb/thumb", params={"rev": 2}).status_code == 404   # a new look redraws
    assert not any(p.suffix == ".webp" for p in assets_dir.iterdir())

    assert client.put("/admin/assets/m.glb/thumb", content=b"not an image").status_code == 415
    big = io.BytesIO(); Image.new("RGB", (2000, 100)).save(big, "PNG")
    assert client.put("/admin/assets/m.glb/thumb", content=big.getvalue()).status_code == 415
    assert client.put("/admin/assets/m.glb/thumb", params={"rev": 0}, content=buf.getvalue()).status_code == 400
    srv.library.upsert("a.png", kind="image", scope="alice/agents/builder", label="a", filename="a.png")
    assert client.put("/admin/assets/a.png/thumb", content=buf.getvalue()).status_code == 400   # pictures shrink themselves
    assert client.put("/admin/assets/nope.glb/thumb", content=buf.getvalue()).status_code == 404


def test_admin_asset_skeleton_is_for_clips(srv, client, assets_dir):
    _seed_asset(srv, "m.glb", "alice/agents/builder", label="m")
    r = client.get("/admin/assets/m.glb/skeleton").json()
    assert r["ok"] is False and "not a clip" in r["error"]


def test_gc_keeps_a_blob_a_world_still_places_even_with_no_row(srv, client, assets_dir):
    # The union is the load-bearing part. `library.delete` keeps bytes precisely BECAUSE a placed entity
    # can outlive its row, so a keep-set built from rows alone would delete something in use.
    scope = "alice/agents/builder"
    _seed_worlds(srv, scope, "w1")
    sid = srv.sessions.get_active(scope) or MIGRATED_SID
    wdir = srv.sessions.worlds(scope, sid)
    st = wdir.load("w1")
    st.doc["entities"] = [{"id": "e1", "components": {"material": {"src": "/assets/placed.png"}}}]
    wdir.save("w1", st)
    _blob(srv, "placed.png")                      # on disk, PLACED, but no catalog row
    _blob(srv, "loose.png")                       # on disk, referenced by nothing

    r = client.post("/admin/gc", json={}).json()
    names = {f["name"] for f in r["files"]}
    assert "loose.png" in names and "placed.png" not in names


def test_gc_keeps_a_sidecar_with_its_blob_and_collects_it_without(srv, client, assets_dir):
    _seed_asset(srv, "keep.glb", "alice/agents/builder", filename="keep.glb")
    _blob(srv, "keep.glb"); _blob(srv, "keep.json")          # licence sidecar for a catalogued model
    _blob(srv, "orphan.glb"); _blob(srv, "orphan.json")      # both unreferenced
    names = {f["name"] for f in client.post("/admin/gc", json={}).json()["files"]}
    assert names == {"orphan.glb", "orphan.json"}


def test_gc_aborts_rather_than_treat_an_unreadable_doc_as_referencing_nothing(srv, client, assets_dir):
    # The failure mode of the alternative is deleting a model that is currently placed in someone's world.
    scope = "alice/agents/builder"
    _seed_worlds(srv, scope, "w1")
    sid = srv.sessions.get_active(scope) or MIGRATED_SID
    (srv.sessions.worlds_dir(scope, sid) / "wld_broken.json").write_text("{not json")
    _blob(srv, "loose.png")
    r = client.post("/admin/gc", json={}).json()
    assert r["ok"] is False and "aborted" in r["error"]
    assert (srv.ASSET_CACHE / "loose.png").exists()


def test_gc_deletes_only_on_confirm(srv, client, assets_dir):
    _blob(srv, "loose.png", size=2048)
    assert client.post("/admin/gc", json={}).json()["bytes"] == 2048
    assert (srv.ASSET_CACHE / "loose.png").exists()          # a bare gc removes nothing
    done = client.post("/admin/gc", json={"confirm": True}).json()
    assert done["deleted"] == 1 and done["bytes"] == 2048
    assert not (srv.ASSET_CACHE / "loose.png").exists()


def test_gc_drops_a_library_entry_whose_file_was_deleted_by_hand(srv, client, assets_dir):
    """Deleting pictures in the asset folder left their rows behind — still in search and `dir`, and a blank
    picture when placed. `gc` reports them with the files; `gc !` removes both, sidecar included."""
    _seed_asset(srv, "kept.png", "alice/agents/builder", filename="kept.png", label="Kept")
    _blob(srv, "kept.png")
    _seed_asset(srv, "gone.glb", "alice/agents/builder", filename="gone.glb", label="Gone")
    _blob(srv, "gone.json")                                   # its sidecar outlived the model
    _seed_asset(srv, "set:jane", "alice/agents/builder")       # no filename: never had a local file
    r = client.post("/admin/gc", json={}).json()
    assert [x["id"] for x in r["rows"]] == ["gone.glb"] and r["rows"][0]["label"] == "Gone"
    assert {f["name"] for f in r["files"]} == {"gone.json"}, "the sidecar goes with its row, in one sweep"
    assert srv.library.get("gone.glb"), "a bare gc changes nothing"
    done = client.post("/admin/gc", json={"confirm": True}).json()
    assert done["rows_deleted"] == 1 and done["deleted"] == 1
    assert srv.library.get("gone.glb") is None and srv.library.get("kept.png") and srv.library.get("set:jane")


def test_gc_refuses_when_most_files_are_missing_rather_than_empty_the_catalog(srv, client, assets_dir):
    """An unmounted volume or a mis-set data dir makes EVERY row look dangling. That is a wrong folder, not
    deleted files, and a sweep would erase the catalog."""
    for i in range(30):
        _seed_asset(srv, f"a{i}.png", "alice/agents/builder", filename=f"a{i}.png")
    r = client.post("/admin/gc", json={"confirm": True}).json()
    assert r["ok"] is False and "wrong asset folder" in r["error"]
    assert srv.library.get("a0.png")


def test_disk_reports_an_asset_as_a_row_plus_a_blob(srv, client, tmp_path):
    # "The file" is a lie for an asset: it is a library.db row AND a blob, and for a downloaded model a
    # .json sidecar carrying the licence too. Showing one of the three silently drops provenance.
    srv.ASSET_CACHE.mkdir(parents=True, exist_ok=True)
    (srv.ASSET_CACHE / "beagle.glb").write_bytes(b"x" * 2048)
    (srv.ASSET_CACHE / "beagle.json").write_text('{"licence": "CC-BY 3.0"}')
    _seed_asset(srv, "beagle.glb", "alice/agents/builder", label="Beagle", filename="beagle.glb")
    r = client.post("/admin/file", json={"path": "/alice/agents/builder/assets/beagle.glb"}).json()
    roles = {f["role"]: f for f in r["files"]}
    assert r["label"] == "Beagle"
    assert roles["blob"]["size"] == 2048 and "sidecar" in roles
    assert roles["row"]["path"].endswith(".db") and "beagle.glb" in roles["row"]["note"]


def test_disk_says_missing_for_a_row_whose_blob_is_gone(srv, client):
    # The catalog keeps bytes on delete, so row and blob drift apart. A path composed from the row and
    # never checked would send you looking in Finder for something that isn't there.
    _seed_asset(srv, "gone.png", "alice/agents/builder", label="Vanished", filename="gone.png")
    r = client.post("/admin/file", json={"path": "/alice/agents/builder/assets/gone.png"}).json()
    blob = next(f for f in r["files"] if f["role"] == "blob")
    assert blob.get("missing") is True and "size" not in blob


def test_disk_distinguishes_not_yet_written_from_missing(srv, client):
    # A session nobody has spoken in HAS no transcript. Calling that "missing" sends you hunting a bug.
    scope = "alice/agents/builder"
    _seed_worlds(srv, scope, "w1")
    sid = srv.sessions.get_active(scope) or MIGRATED_SID
    _seed_session(srv, scope, sid, title="Quiet")
    roles = {f["role"]: f for f in
             client.post("/admin/file", json={"path": f"/{scope}/sessions/Quiet"}).json()["files"]}
    assert roles["transcript"].get("absent") and not roles["transcript"].get("missing")
    assert roles["meta"].get("missing") is None                # this one exists


def test_state_is_reachable_not_just_listed(srv, client):
    # `dir <session>` has always offered `state/`, and the resolver has always refused it — a listing
    # that names somewhere you cannot go. It is the agent's own memory (§7.4), worth reading when an
    # agent behaves oddly.
    scope = "alice/agents/builder"
    _seed_worlds(srv, scope, "w1")
    sid = srv.sessions.get_active(scope) or MIGRATED_SID
    _seed_session(srv, scope, sid, title="Kitchen Table")
    srv.sessions.state(scope, sid).write("inventory", {"lamp": {"where": "table"}, "notes": ["a", "b"]})

    assert "state" in _ls(client, f"/{scope}/sessions/{sid}")
    assert _ls(client, f"/{scope}/sessions/{sid}/state") == {"inventory"}

    doc = client.post("/admin/show",
                      json={"path": f"/{scope}/sessions/{sid}/state/inventory"}).json()
    fields = dict(doc["fields"])
    assert fields["doc"] == "inventory"
    assert fields["notes"] == "[2 items]"          # described, not dumped — the schema is the agent's
    assert fields["lamp"] == "{where}"

    # and the displayed path round-trips, like every other one
    shown = client.post("/admin/tree",
                        json={"path": f"/{scope}/sessions/{sid}/state/inventory"}).json()["display"]
    assert "Kitchen Table" in shown
    assert client.post("/admin/tree", json={"path": shown}).json()["ok"] is True

    bad = client.post("/admin/tree", json={"path": f"/{scope}/sessions/{sid}/state/nope"}).json()
    assert bad["ok"] is False and "no state doc" in bad["error"]


def test_deleting_a_state_doc_makes_the_agent_forget_it(srv, client):
    scope = "alice/agents/builder"
    _seed_worlds(srv, scope, "w1")
    sid = srv.sessions.get_active(scope) or MIGRATED_SID
    state = srv.sessions.state(scope, sid)
    state.write("inventory", {"lamp": 1})
    state.write("map", {"rooms": []})
    r = client.post("/admin/delete",
                    json={"path": f"/{scope}/sessions/{sid}/state/inventory"}).json()
    assert r["ok"] is True and state.list() == ["map"]
    client.post("/admin/delete", json={"path": f"/{scope}/sessions/{sid}/state"}).json()
    assert state.list() == []


def test_agent_wide_state_is_addressable_beside_sessions(srv, client):
    # `scope: agent` docs (§7.4) live at <scope>/state/, outliving every session; the shell reaches them
    # at the path that mirrors storage, shows them as agent-wide, and can delete them.
    scope = "alice/agents/builder"
    _seed_worlds(srv, scope, "w1")
    store = srv.sessions.agent_state(scope)
    store.write("profile", {"likes": {"rain": {"note": "rain"}}, "notes": "slow"})
    store.write("self", {"opinions": {}})
    assert _ls(client, f"/{scope}/state") == {"profile", "self"}
    doc = client.post("/admin/show", json={"path": f"/{scope}/state/profile"}).json()
    fields = dict(doc["fields"])
    assert fields["doc"] == "profile" and "agent-wide" in fields["session"]
    shown = client.post("/admin/tree", json={"path": f"/{scope}/state/profile"}).json()["display"]
    assert shown == f"/{scope}/state/profile"
    bad = client.post("/admin/tree", json={"path": f"/{scope}/state/nope"}).json()
    assert bad["ok"] is False and "agent-wide" in bad["error"]
    assert client.post("/admin/delete", json={"path": f"/{scope}/state/profile"}).json()["ok"] is True
    assert store.list() == ["self"]
    client.post("/admin/delete", json={"path": f"/{scope}/state"})
    assert store.list() == []


def test_a_void_space_shows_its_sentinel_not_a_word(srv, client):
    # "outdoor" would be indistinguishable from a space someone actually named outdoor; the angle
    # brackets say "this is not a name".
    scope = "alice/agents/builder"
    _seed_worlds(srv, scope, "w1")
    sid = srv.sessions.get_active(scope) or MIGRATED_SID
    wdir = srv.sessions.worlds(scope, sid)
    st = wdir.load("w1")
    st.doc["environment"] = {"space": srv.VOID}
    wdir.save("w1", st)
    row = client.post("/admin/tree", json={"path": f"/{scope}/sessions/{sid}/worlds/w1"}).json()["self"]
    assert srv.VOID in row["cells"]


def test_the_session_segment_reads_as_a_title_at_every_depth(srv, client):
    # `cd worlds` used to read `sessions/session-1/worlds` while a world one level down read
    # `sessions/Session 1/worlds/<name>` — the same session, two names, in one path.
    scope = "alice/agents/builder"
    _seed_worlds(srv, scope, "w1")
    sid = srv.sessions.get_active(scope) or MIGRATED_SID
    _seed_session(srv, scope, sid, title="Kitchen Table")
    for path in (f"/{scope}/sessions/{sid}", f"/{scope}/sessions/{sid}/worlds",
                 f"/{scope}/sessions/{sid}/worlds/w1"):
        shown = client.post("/admin/tree", json={"path": path}).json()["display"]
        assert "Kitchen Table" in shown and sid not in shown, shown


def test_a_displayed_path_can_always_be_typed_back(srv, client):
    # Whatever the shell prints as a path must resolve. Names do; an asset LABEL does not (not unique,
    # not guaranteed), so an asset's display path keeps its id.
    scope = "alice/agents/builder"
    _seed_worlds(srv, scope, "w1")
    sid = srv.sessions.get_active(scope) or MIGRATED_SID
    _seed_session(srv, scope, sid, title="Kitchen Table")
    _seed_asset(srv, "a1.png", scope, label="Kitchen counter")
    for path in (f"/{scope}/sessions/{sid}", f"/{scope}/sessions/{sid}/worlds/w1",
                 f"/{scope}/assets/a1.png"):
        shown = client.post("/admin/tree", json={"path": path}).json()["display"]
        assert client.post("/admin/tree", json={"path": shown}).json()["ok"] is True, shown


def test_admin_delete_all_assets_in_a_scope(srv, client):
    # `delete <path>/assets` empties the scope and leaves other scopes alone. Untested until 2026-09-04,
    # which is how the bulk branch got away with deleting by the row's DISPLAY text: it passed only
    # because the display text happened to be the id. Labelled rows would have deleted nothing.
    _seed_asset(srv, "a1", "alice/agents/builder", label="Kitchen counter")
    _seed_asset(srv, "a2", "alice/agents/builder", label="Meadow skybox")
    _seed_asset(srv, "b1", "bob/agents/builder", label="Kitchen counter")
    r = client.post("/admin/delete", json={"path": "/alice/agents/builder/assets"}).json()
    assert r["ok"] is True, r
    assert srv.library.get("a1") is None and srv.library.get("a2") is None
    assert srv.library.get("b1") is not None                  # another user's scope is untouched


def test_an_ambiguous_asset_label_refuses_and_lists_the_candidates(srv, client):
    # A label is accepted when it names exactly one thing, because that is what a listing shows you. When
    # it names three it refuses — a bare name is a request for ONE thing, so acting on all three would
    # answer a question nobody asked. (A glob is the opposite case; see the delete tests.)
    _seed_asset(srv, "a1", "alice/agents/builder", label="Animated Woman")
    _seed_asset(srv, "a2", "alice/agents/builder", label="Animated Woman")
    _seed_asset(srv, "b1", "alice/agents/builder", label="Spaceship")
    ok = client.post("/admin/tree", json={"path": "/alice/agents/builder/assets/a1"}).json()
    assert ok["ok"] is True and ok["self"]["label"] == "Animated Woman" and ok["self"]["ref"] == "a1"

    unique = client.post("/admin/tree", json={"path": "/alice/agents/builder/assets/Spaceship"}).json()
    assert unique["ok"] is True and unique["self"]["ref"] == "b1"      # one match → addressable

    dup = client.post("/admin/tree", json={"path": "/alice/agents/builder/assets/Animated Woman"}).json()
    assert dup["ok"] is False
    assert "2 assets" in dup["error"] and "a1" in dup["error"] and "a2" in dup["error"]


def test_a_pattern_expands_against_display_names_in_the_last_segment(srv, client):
    scope = "alice/agents/builder"
    _seed_worlds(srv, scope, "Kitchen sketch", "Porch sketch", "Sketch 4", "Meadow")
    sid = srv.sessions.get_active(scope) or MIGRATED_SID
    r = client.post("/admin/match",
                    json={"path": f"/{scope}/sessions/{sid}/worlds/*sketch*"}).json()
    # folded like every other lookup, so 'Sketch 4' matches a lowercase pattern
    assert sorted(m["row"]["label"] for m in r["matches"]) == ["Kitchen sketch", "Porch sketch", "Sketch 4"]
    assert r["glob"] is True

    exact = client.post("/admin/match", json={"path": f"/{scope}/sessions/{sid}/worlds/Meadow"}).json()
    assert exact["glob"] is False and len(exact["matches"]) == 1

    none = client.post("/admin/match", json={"path": f"/{scope}/sessions/{sid}/worlds/zzz*"}).json()
    assert none["ok"] is True and none["matches"] == []        # no match is not an error


def test_admin_delete_refuses_active_world(srv, client):
    _seed_worlds(srv, srv.DEFAULT_SCOPE, "default")     # the active world, now on disk
    r = client.post("/admin/delete", json={"path": "/daniel/agents/builder/worlds/default"}).json()
    assert r["ok"] is False and "active world" in r["error"]
    assert srv.worlds.exists(srv.DEFAULT_SCOPE, "default")


def test_admin_delete_refuses_active_space(srv, client):
    _seed_space(srv, "daniel", "home")                  # active_space == "home" for daniel
    r = client.post("/admin/delete", json={"path": "/daniel/spaces/home"}).json()
    assert r["ok"] is False and "active space" in r["error"]
    assert srv.spaces.exists("daniel", "home")


def test_admin_delete_refuses_active_user(srv, client):
    _seed_worlds(srv, srv.DEFAULT_SCOPE, "w1")
    r = client.post("/admin/delete", json={"path": "/daniel"}).json()
    assert r["ok"] is False and "active user" in r["error"]


def test_admin_delete_empty_path_refused(srv, client):
    r = client.post("/admin/delete", json={"path": "/"}).json()
    assert r["ok"] is False and "everything" in r["error"]


# --- a world inheriting a non-empty space's geometry is spacePresentation.active (director can see it) --------------
# Regression: creating/switching to a world that inherits an existing space's surfaces left spacePresentation.active
# unset (only ingest_capture set it), so the CLI/voice director's query_space reported "no space model yet" though the
# geometry was merged. _compose now defaults spacePresentation.active True when reals are merged (respecting an
# explicit False from an immersion mode like vr_unbounded).
def _space_with_walls():
    return {"surfaces": [
        {"id": "real_wall_art_1", "meta": {"real": True, "semantic": "wall art"},
         "transform": {"position": [0, 1.6, -1.3], "rotation": [0, 90, 0]},
         "components": {"surface": {"extent": [0.6, 0.9]}}},
        {"id": "real_wall_2", "meta": {"real": True, "semantic": "wall"},
         "transform": {"position": [0, 1.2, -1.3], "rotation": [0, 90, 0]}}], "boundary": None}


def test_compose_marks_presentation_active_when_inheriting_space_geometry():
    from conjure import server
    doc = server._compose({"environment": {"spacePresentation": {"edgesVisible": True}}, "entities": []}, _space_with_walls())
    assert doc["environment"]["spacePresentation"].get("active") is True
    assert sum(1 for e in doc["entities"] if (e.get("meta") or {}).get("real")) == 2


def test_compose_respects_explicit_presentation_active_false():
    from conjure import server  # a director immersion mode (vr_unbounded) hides the room — must not be flipped
    doc = server._compose({"environment": {"spacePresentation": {"active": False}}, "entities": []}, _space_with_walls())
    assert doc["environment"]["spacePresentation"].get("active") is False


def test_compose_leaves_presentation_inactive_without_reals():
    from conjure import server
    doc = server._compose({"environment": {"spacePresentation": {}}, "entities": []}, {"surfaces": [], "boundary": None})
    assert not doc["environment"]["spacePresentation"].get("active")


def test_move_reauthors_anchor_so_edit_persists(srv, client):
    # Regression: after §7c a model's pose is driven by meta.anchor (re-solved each capture). A move/rotate
    # that updates only transform gets reverted ("flash then snap back") — /patch must re-author the anchor.
    from conjure.plane_anchor import solve_anchor
    client.post("/space/capture", json={"client_id": "h1", "surfaces": [
        {"id": "real_floor_0", "semantic": "floor", "position": [0, 0, 0], "rotation": [-90, 0, 0], "extent": [4, 6]},
        {"id": "real_wall_1", "semantic": "wall", "position": [2, 1.2, 0], "rotation": [0, 90, 0], "extent": [3, 2.4]},
        {"id": "real_wall_2", "semantic": "wall", "position": [-2, 1.2, 0], "rotation": [0, -90, 0], "extent": [3, 2.4]},
        {"id": "real_wall_3", "semantic": "wall", "position": [0, 1.2, 3], "rotation": [0, 0, 0], "extent": [3, 2.4]},
        {"id": "real_wall_4", "semantic": "wall", "position": [0, 1.2, -3], "rotation": [0, 180, 0], "extent": [3, 2.4]}]})
    anchor = srv._content_anchor({"position": [0.3, 0, -0.8]}, "grounded")
    assert anchor
    client.post("/patch", json={"ops": [{"op": "add", "entity": {
        "id": "ent_m", "transform": {"position": [0.3, 0, -0.8]}, "components": {"gltf-model": "/a"},
        "meta": {"placement": "grounded", "anchor": anchor}}}]})
    client.post("/patch", json={"ops": [{"op": "update", "id": "ent_m", "set": {"transform.position": [1.2, 0, 0.5]}}]})
    e = next(x for x in _entities(client) if x["id"] == "ent_m")
    sol = solve_anchor(e["meta"]["anchor"], srv._seed_planes())      # anchor re-authored to the NEW pose
    assert sol["ok"] and abs(sol["position"][0] - 1.2) < 1e-6 and abs(sol["position"][2] - 0.5) < 1e-6


def test_move_leaves_unanchored_content_alone(srv, client):
    # Content WITHOUT an anchor (client places it from its F_ref pose) must NOT get a spurious anchor on move.
    client.post("/patch", json={"ops": [{"op": "add", "entity": {
        "id": "ent_free", "transform": {"position": [0, 1, -2]}, "components": {"gltf-model": "/a"}, "meta": {}}}]})
    client.post("/patch", json={"ops": [{"op": "update", "id": "ent_free", "set": {"transform.position": [1, 1, -2]}}]})
    e = next(x for x in _entities(client) if x["id"] == "ent_free")
    assert "anchor" not in (e.get("meta") or {})


def _anchored_space(client):
    """A seed room with a floor + 4 walls — enough for _content_anchor to author a plane-relative anchor."""
    client.post("/space/capture", json={"client_id": "h1", "surfaces": [
        {"id": "real_floor_0", "semantic": "floor", "position": [0, 0, 0], "rotation": [-90, 0, 0], "extent": [4, 6]},
        {"id": "real_wall_1", "semantic": "wall", "position": [2, 1.2, 0], "rotation": [0, 90, 0], "extent": [3, 2.4]},
        {"id": "real_wall_2", "semantic": "wall", "position": [-2, 1.2, 0], "rotation": [0, -90, 0], "extent": [3, 2.4]},
        {"id": "real_wall_3", "semantic": "wall", "position": [0, 1.2, 3], "rotation": [0, 0, 0], "extent": [3, 2.4]},
        {"id": "real_wall_4", "semantic": "wall", "position": [0, 1.2, -3], "rotation": [0, 180, 0], "extent": [3, 2.4]}]})


def test_manipulate_reauthors_anchor_so_a_grab_survives_recapture(srv, client):
    # Regression (found on-device): grabbing a grounded model moved it, but the new position didn't survive a
    # restart. An anchored model's pose is RE-SOLVED from meta.anchor every capture, so /manipulate must
    # re-author the anchor from the new pose — exactly as /patch does — or the next solve reverts the grab.
    from conjure.plane_anchor import solve_anchor
    _anchored_space(client)
    anchor = srv._content_anchor({"position": [0.3, 0, -0.8]}, "grounded")
    assert anchor
    client.post("/patch", json={"ops": [{"op": "add", "entity": {
        "id": "ent_dog", "transform": {"position": [0.3, 0, -0.8]}, "components": {"gltf-model": "/a"},
        "meta": {"placement": "grounded", "anchor": anchor}}}]})
    r = client.post("/manipulate", json={"id": "ent_dog", "position": [1.2, 0, 0.5]}).json()
    assert r["ok"] is True
    e = next(x for x in _entities(client) if x["id"] == "ent_dog")
    sol = solve_anchor(e["meta"]["anchor"], srv._seed_planes())      # anchor follows the grab, not the old pose
    assert sol["ok"] and abs(sol["position"][0] - 1.2) < 1e-6 and abs(sol["position"][2] - 0.5) < 1e-6


def test_manipulate_leaves_unanchored_content_without_an_anchor(srv, client):
    # A free (un-anchored) object grabbed in 6DOF must not acquire a spurious anchor — mirrors /patch.
    _anchored_space(client)
    client.post("/patch", json={"ops": [{"op": "add", "entity": {
        "id": "ent_float", "transform": {"position": [0, 1, -2]}, "components": {"gltf-model": "/a"}, "meta": {}}}]})
    client.post("/manipulate", json={"id": "ent_float", "position": [1, 1.4, -2]})
    e = next(x for x in _entities(client) if x["id"] == "ent_float")
    assert "anchor" not in (e.get("meta") or {})
    assert e["transform"]["position"] == [1, 1.4, -2]


# ---- /scope/activate: switch the live world to a scope's world (agent switch) --------------------

def test_scope_activate_is_noop_when_already_active(srv, client):
    r = client.post("/scope/activate", json={"scope": srv.DEFAULT_SCOPE}).json()
    assert r["ok"] and r.get("unchanged") and srv.active_scope == srv.DEFAULT_SCOPE


def test_scope_activate_opens_a_new_agent_with_its_declared_first_world(srv, client):
    """A first-ever switch to an agent runs that agent's DECLARED opening — `session.first_world`: its
    name and its (here generative) `on_create` chain — not a bare `default`. Before, the opening was
    reachable only by typing `session new`, so outdoor's moon-gate sky never appeared on the way people
    actually arrive."""
    outdoor = "daniel/agents/outdoor"
    r = client.post("/scope/activate", json={"scope": outdoor}).json()
    assert r["ok"] and r["world"] == "home"                   # outdoor declares first_world.name = "home"
    assert srv.active_scope == outdoor                        # the live world now belongs to outdoor
    assert srv.worlds.exists(outdoor, "home")                 # …created + persisted under its scope
    # its generative step ran: the constructor's skybox is baked into the world it built
    assert srv.store.doc["environment"].get("sky", {}).get("src")


def test_scope_activate_resumes_last_active_with_its_content(srv, client):
    outdoor = "daniel/agents/outdoor"
    client.post("/scope/activate", json={"scope": outdoor})       # outdoor's first world goes live
    client.post("/patch", json={"ops": [{"op": "add", "entity": {"id": "sky_marker", "components": {}}}]})
    client.post("/scope/activate", json={"scope": srv.DEFAULT_SCOPE})   # leave (saves outdoor/default)
    assert srv.active_scope == srv.DEFAULT_SCOPE
    client.post("/scope/activate", json={"scope": outdoor})       # return → resume, not recreate
    assert srv.active_scope == outdoor
    assert "sky_marker" in {e["id"] for e in _entities(client)}   # its content came back


def test_state_reports_the_live_tuple(srv, client):
    # The canonical "what's live" seam: identifiers for the single shared session (docs/specs/agents.md §9.1).
    s = client.get("/state").json()
    assert s["ok"]
    assert s["scope"] == srv.DEFAULT_SCOPE and s["agent"] == "builder" and s["owner"] == "daniel"
    assert s["world"] == "default"
    assert s["space"] == "daniel/home"                       # fixture's active space, fully-qualified


def test_state_reflects_a_scope_activation(srv, client):
    # Switching agent/scope moves the live tuple; /state derives agent from the scope and reports the
    # space the new world composes against (VOID for outdoor — it declares `world.outdoor`).
    client.post("/scope/activate", json={"scope": "daniel/agents/outdoor"})
    s = client.get("/state").json()
    assert s["scope"] == "daniel/agents/outdoor" and s["agent"] == "outdoor" and s["world"] == "home"
    expected_space = srv.VOID if srv._no_space() else f"{srv.active_space_owner}/{srv.active_space}"
    assert s["space"] == expected_space


def test_snapshot_msg_carries_live_state_beside_the_world_doc(srv):
    # The /ws snapshot stays backward-compatible (world doc + top-level owner for the renderer) and adds
    # the live-state identifiers under `state`, so headset + agent server reconcile from one broadcast.
    msg = srv._snapshot_msg()
    assert msg["type"] == "snapshot"
    assert msg["world"] is srv.store.doc                     # full doc, top-level (renderer)
    assert msg["owner"] == "daniel"                          # top-level owner (desktop-guest spawn hint)
    assert msg["state"] == srv._live_state()                 # additive identifiers
    assert msg["state"]["world"] == "default"                # here `world` is the NAME, not the doc


def test_agent_last_defaults_to_builder(srv, client):
    assert client.get("/agent/last", params={"user": "someone_new"}).json()["agent"] == "builder"


def test_scope_activate_moves_the_global_session_pointer_and_live_agent(srv, client):
    # One shared session (docs/specs/agents.md §9): the live agent is derived from the global session
    # pointer (scope → agent), not a per-user _last_agent record.
    client.post("/scope/activate", json={"scope": "daniel/agents/outdoor"})
    assert srv._read_session_ptr()[0] == "daniel/agents/outdoor"         # global pointer moved
    assert srv.agent_of(srv.active_scope) == "outdoor"
    assert client.get("/agent/last").json()["agent"] == "outdoor"        # derived; user param vestigial
    client.post("/scope/activate", json={"scope": srv.DEFAULT_SCOPE})    # switching back
    assert srv._read_session_ptr()[0] == srv.DEFAULT_SCOPE
    assert client.get("/agent/last").json()["agent"] == "builder"


def test_session_new_list_switch_rename_delete(srv, client):
    scope = srv.DEFAULT_SCOPE
    srv._ensure_session(scope)                                           # materialize session-1 (boot would)
    # new session → created, switched to, global pointer moved
    r = client.post("/session/new", json={"scope": scope, "title": "Playground"}).json()
    assert r["ok"] and r["session"] == "session-2" and r["title"] == "Playground"
    assert srv.active_sid == "session-2" and srv._read_session_ptr() == (scope, "session-2")
    # list shows both, session-2 live
    lst = client.get("/sessions", params={"scope": scope}).json()
    by_id = {s["id"]: s for s in lst["sessions"]}
    assert lst["active"] == "session-2" and {"session-1", "session-2"} <= set(by_id)
    assert by_id["session-2"]["active"] is True and by_id["session-2"]["title"] == "Playground"
    # switch back by TITLE (session-1's default title is "Session 1")
    r = client.post("/session/switch", json={"scope": scope, "session": "Session 1"}).json()
    assert r["ok"] and r["session"] == "session-1" and srv.active_sid == "session-1"
    # rename the active session (retitle only — id stable)
    r = client.post("/session/rename", json={"scope": scope, "title": "Home Base"}).json()
    assert r["ok"] and r["session"] == "session-1"
    titles = {s["id"]: s["title"] for s in client.get("/sessions", params={"scope": scope}).json()["sessions"]}
    assert titles["session-1"] == "Home Base"
    # can't delete the active session; can delete a non-active one
    assert client.post("/session/delete", json={"scope": scope, "session": "session-1"}).json()["ok"] is False
    assert client.post("/session/delete", json={"scope": scope, "session": "Playground"}).json()["ok"] is True
    assert "session-2" not in {s["id"] for s in
                               client.get("/sessions", params={"scope": scope}).json()["sessions"]}


def test_switching_sessions_loads_the_target_sessions_world(srv, client):
    # Regression (the set_live-ordering bug): a session-switch must load the incoming world from the TARGET
    # session, not the outgoing one — else a session whose active world has a different name 500s with
    # FileNotFoundError. (Earlier tests missed it: every test session had a 'home' world.)
    scope = srv.DEFAULT_SCOPE
    srv._ensure_session(scope)                                   # session-1
    wd = srv.sessions.worlds(scope, "session-1")
    wd.save("alpha", srv.WorldStore({"id": "a", "name": "alpha", "rev": 0,
                                     "environment": {"space": "<void>"}, "entities": []}))
    wd.set_active("alpha")
    client.post("/session/new", json={"scope": scope})           # session-2 ('home'), now active
    r = client.post("/session/switch", json={"scope": scope, "session": "session-1"}).json()
    assert r["ok"] and r["world"] == "alpha"                     # loaded from session-1, not session-2
    assert srv.active_sid == "session-1" and _wname(srv) == "alpha"


def test_admin_delete_is_ownership_gated(srv, client):
    # §6e: a caller may only delete their OWN namespace — not another user's worlds/spaces/assets.
    import conjure.server as S
    S.worlds.save("bob/agents/builder", "keep", S.WorldStore(
        {"id": "k", "name": "keep", "rev": 0, "environment": {"space": "<void>"}, "entities": []}))
    # guest (a different user) tries to delete bob's namespace → refused, nothing deleted
    r = client.post("/admin/delete", json={"path": "/bob/agents/builder/worlds/keep"},
                    headers={"X-Conjure-User": "guest"}).json()
    assert r["ok"] is False and "your own" in r["error"]
    assert S.worlds.exists("bob/agents/builder", "keep")
    # bob deleting his own is allowed
    r = client.post("/admin/delete", json={"path": "/bob/agents/builder/worlds/keep"},
                    headers={"X-Conjure-User": "bob"}).json()
    assert r["ok"] is True and not S.worlds.exists("bob/agents/builder", "keep")


def test_session_visibility_toggles_and_shows_in_the_listing(srv, client):
    scope = srv.DEFAULT_SCOPE
    srv._ensure_session(scope)
    # new sessions are public by default; listing reports it
    by_id = {s["id"]: s for s in client.get("/sessions", params={"scope": scope}).json()["sessions"]}
    assert by_id["session-1"]["public"] is True
    # make the active session private
    r = client.post("/session/visibility", json={"scope": scope, "public": False}).json()
    assert r["ok"] and r["session"] == "session-1" and r["public"] is False
    assert srv.sessions.load_meta(scope, "session-1")["public"] is False   # recorded on the session meta
    by_id = {s["id"]: s for s in client.get("/sessions", params={"scope": scope}).json()["sessions"]}
    assert by_id["session-1"]["public"] is False
    # and back to public
    assert client.post("/session/visibility", json={"scope": scope, "public": True}).json()["public"] is True


async def test_visibility_change_broadcasts_state_so_the_agent_server_can_regate(srv, client):
    # The bump-out runs on the agent server when it receives fresh state; the visibility toggle must
    # BROADCAST it (the bug: it didn't, so a guest kept conversing in a "private" session).
    import conjure.server as S
    srv._ensure_session(srv.DEFAULT_SCOPE)
    S.clients.clear()
    ws = _FakeWS()
    S.clients[ws] = "daniel"                                      # a connected /ws client (the agent follower)
    client.post("/session/visibility", json={"scope": srv.DEFAULT_SCOPE, "public": False})
    assert any(m.get("type") == "snapshot" and m.get("state", {}).get("public") is False for m in ws.sent)
    S.clients.clear()


def test_first_world_spec_and_constructor_command_forms(srv):
    import conjure.server as S
    assert S._first_world_spec("daniel/agents/builder") == ("home", [])   # no session block → default
    # a constructor step names its command as `cmd` OR `tool` — both resolve
    ops = S._run_world_commands([{"cmd": "show_edges", "args": {"on": True}},
                                 {"tool": "set_sky_color", "args": {"color": "#123456"}}])
    assert {"op": "env", "set": {"spacePresentation.edgesVisible": True}} in ops
    assert {"op": "env", "set": {"sky": {"color": "#123456"}}} in ops


def test_new_world_store_runs_world_then_first_world_chain(srv):
    # world.on_create (builder: edges ON) runs first, then the first-world-only chain (edges OFF) — the
    # later step wins, proving the chain order (docs/specs/agents.md §7.5).
    import conjure.server as S
    s = S._new_world_store("daniel/agents/builder",
                           extra_on_create=[{"tool": "show_edges", "args": {"on": False}}])
    assert s.doc["environment"]["spacePresentation"]["edgesVisible"] is False


def test_session_new_builds_the_first_world_from_the_constructor(srv, client):
    scope = srv.DEFAULT_SCOPE
    srv._ensure_session(scope)
    client.post("/session/new", json={"scope": scope})
    assert _wname(srv) == "home"                                          # default first-world name
    assert srv.worlds.list(scope) == ["home"]                            # built in the new session
    assert srv.store.doc["environment"]["spacePresentation"]["edgesVisible"] is True   # builder's world.on_create ran


async def test_build_generative_ops_binds_and_references_step_output(srv):
    import conjure.server as S
    ops, err = await S._build_generative_ops([
        {"tool": "generate_skybox_image", "args": {"description": "a calm dawn meadow"}, "as": "sky"},
        {"tool": "set_skybox", "args": {"image_id": "${sky.image_id}"}}])   # explicit reference
    assert err is None and len(ops) == 1
    assert ops[0]["op"] == "env" and "src" in ops[0]["set"]["sky"]          # a skybox env patch


async def test_build_generative_ops_fail_hard_on_missing_ref_and_missing_image(srv):
    import conjure.server as S
    ops, err = await S._build_generative_ops([{"tool": "set_skybox", "args": {"image_id": "${sky.image_id}"}}])
    assert ops == [] and "unknown reference" in err                        # no such binding → fail-hard
    ops2, err2 = await S._build_generative_ops([{"tool": "set_skybox", "args": {}}])
    assert ops2 == [] and "image_id required" in err2                      # no implicit "last" → explicit error


async def test_session_new_bakes_a_generative_first_world(srv, client, monkeypatch):
    import conjure.server as S
    S._ensure_session(S.DEFAULT_SCOPE)
    monkeypatch.setattr(S, "_first_world_spec", lambda scope: ("home", [
        {"tool": "generate_skybox_image", "args": {"description": "a meadow"}, "as": "sky"},
        {"tool": "set_skybox", "args": {"image_id": "${sky.image_id}"}}]))
    assert client.post("/session/new", json={"scope": S.DEFAULT_SCOPE}).json()["ok"]
    assert "src" in S.store.doc["environment"]["sky"]                     # skybox baked into the first world


async def test_session_new_aborts_on_constructor_failure(srv, client, monkeypatch):
    import conjure.server as S
    S._ensure_session(S.DEFAULT_SCOPE)
    before = set(S.sessions.list(S.DEFAULT_SCOPE))
    monkeypatch.setattr(S, "_first_world_spec", lambda scope: ("home", [
        {"tool": "set_skybox", "args": {"image_id": "${sky.image_id}"}}]))   # unresolved ref → fail-hard
    r = client.post("/session/new", json={"scope": S.DEFAULT_SCOPE}).json()
    assert r["ok"] is False and "constructor failed" in r["error"]
    assert set(S.sessions.list(S.DEFAULT_SCOPE)) == before               # nothing created (clean abort)


def test_boot_world_restores_the_global_session_pointer(srv):
    # After a restart, boot resumes exactly the session the global pointer records — the scope's active
    # session, and that session's active world — so the viewer comes back where everyone was, agent
    # derived from the scope (docs/specs/agents.md §7.1).
    import conjure.server as S
    from conjure.world import WorldStore
    outdoor = S.scope_for(S.DEFAULT_USER, "outdoor")
    S.worlds.save(outdoor, "beach", WorldStore(                       # routes to outdoor's session-1/worlds
        {"id": "b", "name": "beach", "rev": 0, "environment": {"space": "<void>"}, "entities": []}))
    S.worlds.set_active(outdoor, "beach")                             # active world within that session
    S._write_session_ptr(outdoor, S.MIGRATED_SID)                    # the live SESSION
    scope, wid, _ = S._boot_world()
    assert scope == outdoor and S.worlds.name_of(scope, wid) == "beach"


def test_boot_world_writes_the_pointer_for_future_boots(srv):
    # A fresh cache (no pointer) boots to the builder default AND writes the pointer + session so the next
    # boot resumes it. (The pre-session on-disk cache is handled earlier by migrate_cache_to_users.)
    import conjure.server as S
    assert S._read_session_ptr() is None                             # fresh
    scope, wid, _ = S._boot_world()
    assert (scope, S.worlds.name_of(scope, wid)) == (S.DEFAULT_SCOPE, "default")
    assert S._read_session_ptr() == (S.DEFAULT_SCOPE, S.MIGRATED_SID)  # pointer written for next boot
    assert S.sessions.exists(S.DEFAULT_SCOPE, S.MIGRATED_SID)          # and the session materialized


def test_boot_world_defaults_to_builder_without_a_pointer(srv):
    import conjure.server as S
    scope, wid, _ = S._boot_world()
    assert scope == S.DEFAULT_SCOPE and S.worlds.name_of(scope, wid) == "default"   # builder's default


# ── dynamic modules: discovered registry, scoping, serving, injection ────────────────────────────
# (docs/specs/dynamics.md §§3-4, 9 — first-class, extensible; scoped to the active agent.)
def test_conjure_module_places_a_scoped_module(srv, client):
    # builder is the active agent (DEFAULT_SCOPE) and lists 'fireflies' → allowed; the entity carries the
    # module's component, so it's config-in-snapshot/shared/persisted on the existing path.
    r = client.post("/module", json={"module": "fireflies", "position": [0, 1, -2]})
    assert r.json()["ok"] is True, r.json()
    ent = next(e for e in _entities(client) if (e.get("meta") or {}).get("module") == "fireflies")
    assert "fireflies" in ent["components"] and ent["meta"]["dynamic"] is True


def test_conjure_unknown_module_is_rejected(srv, client):
    r = client.post("/module", json={"module": "nope"})
    body = r.json()
    assert body["ok"] is False and "unknown module" in body["error"]


def test_conjure_out_of_scope_module_is_rejected(srv, client, monkeypatch):
    # 'fireflies' IS discovered on the server, but the OUTDOOR agent doesn't list it → hard-refused
    # (the plan's server-side scoping: soft catalog + hard endpoint). Fail closed.
    import conjure.server as S
    monkeypatch.setattr(S, "active_scope", S.scope_for(S.DEFAULT_USER, "outdoor"))
    r = client.post("/module", json={"module": "fireflies"})
    body = r.json()
    assert body["ok"] is False and "not available to the active agent" in body["error"]


def test_dynamics_available_catalog_reflects_the_active_agent(srv, client):
    body = client.get("/dynamics/available").json()
    assert body["ok"] is True
    assert set(body["modules"]) == {"fireflies", "water", "grab"}
    assert "fireflies —" in body["catalog"] and "water —" in body["catalog"] and "grab —" in body["catalog"]


def test_dynamics_file_is_served_with_version_bust(srv, client):
    r = client.get("/dynamics/fireflies/fireflies.js")
    assert r.status_code == 200
    assert "registerComponent" in r.text
    assert r.headers["content-type"].startswith("application/javascript")


def test_dynamics_file_traversal_is_blocked(srv, client):
    # basename-only path components: a traversal attempt can't escape the module folder.
    r = client.get("/dynamics/fireflies/module.json")   # a real sibling file is fine (basename kept)
    assert r.status_code == 200
    r2 = client.get("/dynamics/ghostmod/x.js")
    assert r2.status_code == 404


def test_index_injects_every_discovered_module_script(srv, client):
    html = client.get("/").text
    assert 'src="/dynamics/fireflies/fireflies.js?v=' in html
    assert 'src="/dynamics/water/water.js?v=' in html
    assert 'src="/dynamics/grab/grab.js?v=' in html          # the tier-C manipulation module
    # the deleted flat client files are no longer referenced
    assert "/static/dynamic-modules.js" not in html and "/static/water.js" not in html


def test_a_page_carries_every_module_script_whatever_agent_is_live(srv, client, monkeypatch):
    """A page's scripts are frozen at load; the live agent is not. `outdoor` declares no `dynamics`, so
    scoping the <script> tags to it served a headset ZERO module code — and then `/space/select` could
    match the room and join a builder world full of `grab`/`water` entities. An unregistered A-Frame
    component is silent (a plain DOM attribute), so the modules rendered nothing, logged nothing, and
    only a manual page reload fixed it. Loading is now agent-independent; only CONJURING is scoped."""
    import conjure.server as S
    monkeypatch.setattr(S, "active_scope", S.scope_for(S.DEFAULT_USER, "outdoor"))
    assert S._active_agent_dynamics() == []                  # outdoor may conjure nothing…
    html = client.get("/").text
    for src in ('src="/dynamics/fireflies/fireflies.js?v=',  # …but the components are still REGISTERED,
                'src="/dynamics/water/water.js?v=',          # so a world it's handed mid-session renders
                'src="/dynamics/grab/grab.js?v='):
        assert src in html
    # …and the hard gate is untouched: registered client-side ≠ conjurable by this agent.
    assert client.post("/module", json={"module": "grab"}).json()["ok"] is False


# ── water picture (image module) aspect-ratio handling (mirror place_image) ──────────────────────
def _wall_art(client, extent=(0.5, 0.4)):
    """A wall-art surface at a known upright orientation + size (a 0.5×0.4 frame by default)."""
    client.post("/space/capture", json={"client_id": "h1", "surfaces": [
        {"id": "real_wall_art_18", "semantic": "wall art", "position": [0.7, 1.72, -1.04],
         "rotation": [0.0, -41.0, 0.0], "extent": list(extent)}]})


def _water(client):
    return next(e for e in _entities(client) if "water" in e.get("components", {}))["components"]["water"]


def test_water_free_standing_respects_image_aspect(srv, client):
    # A free-standing Water Picture sizes its plane to the picture's aspect (like place_image), NOT the
    # component's fixed 1.2×0.9 default. A 4×4 square image ⇒ a 1.2×1.2 square plane (longest side 1.2).
    image_id = _procure(client)
    r = client.post("/module", json={"module": "water", "config": {"image": image_id}}).json()
    assert r["ok"] is True
    w = _water(client)
    assert w["src"] == f"/assets/{image_id}"
    assert w["width"] == 1.2 and w["height"] == 1.2       # square, not the 0.9 default height


def test_water_on_surface_fits_inside_keeping_aspect(srv, client):
    # On a 0.5×0.4 frame a square image fits INSIDE at 0.4×0.4 — not stretched to fill (0.5×0.4).
    _wall_art(client)
    image_id = _procure(client)
    r = client.post("/module", json={"module": "water", "on_surface": "wall art 18",
                                     "config": {"image": image_id}}).json()
    assert r["ok"] is True
    w = _water(client)
    assert w["width"] == pytest.approx(0.4) and w["height"] == pytest.approx(0.4)


def test_water_on_surface_stretch_fills_the_surface(srv, client):
    # stretch=True is the opt-in fill: the plane matches the whole surface frame (aspect not preserved).
    _wall_art(client)
    image_id = _procure(client)
    r = client.post("/module", json={"module": "water", "on_surface": "wall art 18",
                                     "stretch": True, "config": {"image": image_id}}).json()
    assert r["ok"] is True
    w = _water(client)
    assert w["width"] == pytest.approx(0.5) and w["height"] == pytest.approx(0.4)


def test_water_explicit_size_is_honored(srv, client):
    # An explicit width+height in config wins as-is (an intentional exact size / stretch).
    image_id = _procure(client)
    r = client.post("/module", json={"module": "water",
                                     "config": {"image": image_id, "width": 2.0, "height": 1.0}}).json()
    assert r["ok"] is True
    w = _water(client)
    assert w["width"] == 2.0 and w["height"] == 1.0


def test_place_image_on_surface_stretch_fills_the_surface(srv, client):
    # The same opt-in fill for regular images: stretch=True covers the entire surface frame.
    _wall_art(client)
    image_id = _procure(client)
    r = client.post("/place_image", json={"image_id": image_id, "on_surface": "wall art 18",
                                          "stretch": True}).json()
    assert r["ok"] is True
    g = next(e for e in _entities(client) if e["id"] == r["id"])["components"]["geometry"]
    assert g["width"] == pytest.approx(0.5) and g["height"] == pytest.approx(0.4)


def test_water_on_surface_re_fits_size_when_the_surface_resizes(srv, client):
    # Consistency with regular images: a Water Picture must re-fit its plane to the surface's CURRENT
    # frame on re-capture — not just ride its pose. The frame grows past the resize threshold (0.5 m),
    # so the square image's fitted plane grows 0.4×0.4 → 1.0×1.0 (fit inside 1.2×1.0, aspect kept).
    _wall_art(client, extent=(0.5, 0.4))
    image_id = _procure(client)
    client.post("/module", json={"module": "water", "on_surface": "wall art 18",
                                 "config": {"image": image_id}})
    assert _water(client)["width"] == pytest.approx(0.4) and _water(client)["height"] == pytest.approx(0.4)
    # re-capture: same wall art, a genuinely-resized frame → the water plane re-fits inside it.
    client.post("/space/capture", json={"client_id": "h1", "surfaces": [
        {"id": "real_wall_art_18", "semantic": "wall art", "position": [0.7, 1.72, -1.04],
         "rotation": [0.0, -41.0, 0.0], "extent": [1.2, 1.0]}]})
    assert _water(client)["width"] == pytest.approx(1.0) and _water(client)["height"] == pytest.approx(1.0)


def test_on_surface_image_snaps_square_facing_the_viewer_on_a_horizontal_surface(srv, client):
    # On a table (horizontal) gravity gives no in-plane up. The image must face the placing viewer (TOP
    # edge away, BOTTOM nearest) AND snap SQUARE to the surface rectangle — even from an OBLIQUE angle it
    # picks the nearest rectangle axis, not the exact askew viewer direction.
    srv.gaze["daniel"] = {"origin": [0.3, 1.6, 0.0]}          # viewer offset in +x (oblique to the table)
    client.post("/space/capture", json={"client_id": "h1", "surfaces": [
        {"id": "real_table_2", "semantic": "table", "position": [0.0, 0.7, -1.0],
         "rotation": [90.0, 0.0, 0.0], "extent": [1.0, 0.6]}]})
    r = client.post("/place_image", json={"image_id": _procure(client), "on_surface": "table 2"}).json()
    assert r["ok"] is True
    from conjure.server import _plane_basis
    img = next(e for e in _entities(client) if e["id"] == r["id"])
    _, _, up = _plane_basis(img["transform"]["rotation"])     # the image's own +Y (its top) in world
    # away-from-viewer is dominated by -z, so it snaps to the pure -z rectangle axis (NOT the askew x-tilt)
    assert up[2] < -0.999 and abs(up[0]) < 1e-6 and abs(up[1]) < 1e-6
    assert img["meta"]["content_up"] in ([0.0, -1.0], [0, -1])  # snapped surface-local axis, recorded


def test_on_surface_horizontal_facing_survives_recapture(srv, client):
    # The viewer-derived facing is stored surface-local, so re-capturing the table keeps the same facing
    # (doesn't revert to an arbitrary rectangle axis) — consistent with how pose/size ride a recapture.
    srv.gaze["daniel"] = {"origin": [0.0, 1.6, 0.0]}
    client.post("/space/capture", json={"client_id": "h1", "surfaces": [
        {"id": "real_table_2", "semantic": "table", "position": [0.0, 0.7, -1.0],
         "rotation": [90.0, 0.0, 0.0], "extent": [1.0, 0.6]}]})
    r = client.post("/place_image", json={"image_id": _procure(client), "on_surface": "table 2"}).json()
    from conjure.server import _plane_basis
    up0 = _plane_basis(next(e for e in _entities(client) if e["id"] == r["id"])["transform"]["rotation"])[2]
    # re-capture the same table, shifted past the move threshold (no gaze needed — facing comes from meta).
    srv.gaze.clear()
    client.post("/space/capture", json={"client_id": "h1", "surfaces": [
        {"id": "real_table_2", "semantic": "table", "position": [0.9, 0.7, -1.0],
         "rotation": [90.0, 0.0, 0.0], "extent": [1.0, 0.6]}]})
    up1 = _plane_basis(next(e for e in _entities(client) if e["id"] == r["id"])["transform"]["rotation"])[2]
    assert all(abs(up1[i] - up0[i]) < 0.02 for i in range(3))   # same facing, not the rectangle fallback


# ── tier-C manipulation: /manipulate commit (grab) ───────────────────────────────────────────────
# (docs/specs/dynamics.md §8 — client drags locally, commits the resting transform.)
def _place_box(client, eid="box1"):
    client.post("/patch", json={"ops": [{"op": "add", "entity": {
        "id": eid, "transform": {"position": [0, 1, -2]},
        "components": {"geometry": {"primitive": "box"}}, "meta": {"generated": True}}}]})
    return eid


def test_manipulate_applies_transform_and_broadcasts(srv, client):
    eid = _place_box(client)
    r = client.post("/manipulate", json={"id": eid, "position": [1, 1.5, -3],
                                         "rotation": [0, 45, 0], "scale": [2, 2, 2]}).json()
    assert r["ok"] is True
    e = next(x for x in _entities(client) if x["id"] == eid)
    assert e["transform"]["position"] == [1, 1.5, -3]
    assert e["transform"]["rotation"] == [0, 45, 0]
    assert e["transform"]["scale"] == [2, 2, 2]


def test_manipulate_partial_update_leaves_other_fields(srv, client):
    eid = _place_box(client)
    client.post("/manipulate", json={"id": eid, "scale": [3, 3, 3]})
    e = next(x for x in _entities(client) if x["id"] == eid)
    assert e["transform"]["scale"] == [3, 3, 3] and e["transform"]["position"] == [0, 1, -2]  # unchanged


def test_manipulate_recomputes_surface_offset_for_on_surface_content(srv, client):
    # A picture hung on a wall carries meta.on_surface; moving it must refresh surface_offset so it still
    # rides a room recapture (same contract as place_image).
    _wall_art(client)
    image_id = _procure(client)
    r = client.post("/place_image", json={"image_id": image_id, "on_surface": "wall art 18"}).json()
    before = next(x for x in _entities(client) if x["id"] == r["id"])["meta"]["surface_offset"]
    # move it along the wall
    client.post("/manipulate", json={"id": r["id"], "position": [0.8, 1.8, -1.1]})
    e = next(x for x in _entities(client) if x["id"] == r["id"])
    assert e["transform"]["position"] == [0.8, 1.8, -1.1]
    assert e["meta"]["surface_offset"] != before        # offset refreshed from the new resting pose


def test_manipulate_refuses_real_surfaces(srv, client):
    client.post("/space/capture", json={"client_id": "h1", "surfaces": [
        {"id": "real_wall_9", "semantic": "wall", "position": [0, 1.5, -2],
         "rotation": [0, 0, 0], "extent": [2, 2.5]}]})
    r = client.post("/manipulate", json={"id": "real_wall_9", "position": [1, 1, -1]}).json()
    assert r["ok"] is False and "real space surfaces" in r["error"]


def test_manipulate_unknown_entity_is_rejected(srv, client):
    r = client.post("/manipulate", json={"id": "ghost", "position": [0, 0, 0]}).json()
    assert r["ok"] is False and "no entity" in r["error"]


def test_manipulate_is_owner_gated(srv, client):
    eid = _place_box(client)
    # a guest (not the active world's owner 'daniel') is refused by the owner-only middleware
    r = client.post("/manipulate", json={"id": eid, "position": [9, 9, 9]},
                    headers={"X-Conjure-User": "someone-else"})
    assert r.status_code == 403
    e = next(x for x in _entities(client) if x["id"] == eid)
    assert e["transform"]["position"] == [0, 1, -2]     # unchanged


def test_manipulate_stores_a_client_authored_anchor_verbatim(srv, client):
    # The client authors the anchor against ITS OWN walls and sends it; the server stores it as-is. Letting
    # the server re-author from the committed position instead adds author/solve hops between plane sets
    # that aren't rigidly related, and the residual shows up as content settling off the drop point.
    _anchored_space(client)
    anchor = srv._content_anchor({"position": [0.3, 0, -0.8]}, "grounded")
    assert anchor
    client.post("/patch", json={"ops": [{"op": "add", "entity": {
        "id": "ent_dog2", "transform": {"position": [0.3, 0, -0.8]}, "components": {"gltf-model": "/a"},
        "meta": {"placement": "grounded", "anchor": anchor}}}]})
    mine = {"mode": "grounded", "floor": {"id": "real_floor_0", "offset": 0.25},
            "walls": [{"id": "real_wall_1", "offset": -1.0, "rel": [0, 0, 0, 1]},
                      {"id": "real_wall_3", "offset": -2.0, "rel": [0, 0, 0, 1]}]}
    r = client.post("/manipulate", json={"id": "ent_dog2", "position": [1.2, 0, 0.5], "anchor": mine}).json()
    assert r["ok"] is True
    e = next(x for x in _entities(client) if x["id"] == "ent_dog2")
    assert e["meta"]["anchor"] == mine          # stored verbatim, NOT re-authored from the position


def test_manipulate_still_reauthors_when_no_anchor_is_sent(srv, client):
    # No client anchor (no space basis on that client) ⇒ the server re-authors, as before.
    from conjure.plane_anchor import solve_anchor
    _anchored_space(client)
    anchor = srv._content_anchor({"position": [0.3, 0, -0.8]}, "grounded")
    client.post("/patch", json={"ops": [{"op": "add", "entity": {
        "id": "ent_dog3", "transform": {"position": [0.3, 0, -0.8]}, "components": {"gltf-model": "/a"},
        "meta": {"placement": "grounded", "anchor": anchor}}}]})
    client.post("/manipulate", json={"id": "ent_dog3", "position": [1.2, 0, 0.5]})
    e = next(x for x in _entities(client) if x["id"] == "ent_dog3")
    sol = solve_anchor(e["meta"]["anchor"], srv._seed_planes())
    assert sol["ok"] and abs(sol["position"][0] - 1.2) < 1e-6


def test_manipulate_stores_a_client_surface_offset_verbatim(srv, client):
    # Surface-attached content is positioned host-relative; the client computes the offset against its own
    # rendered host and the server keeps it as-is (same reasoning as the client-authored anchor).
    _wall_art(client)
    image_id = _procure(client)
    r = client.post("/place_image", json={"image_id": image_id, "on_surface": "wall art 18"}).json()
    mine = {"p": [0.11, -0.02, -0.02], "q": [0.0, 1.0, 0.0, 0.0]}
    client.post("/manipulate", json={"id": r["id"], "position": [0.8, 1.8, -1.1], "surface_offset": mine})
    e = next(x for x in _entities(client) if x["id"] == r["id"])
    assert e["meta"]["surface_offset"] == mine


def test_manipulate_derives_surface_offset_when_client_sends_none(srv, client):
    # No client offset (host not rendered there) ⇒ the server still derives one from the committed pose.
    _wall_art(client)
    image_id = _procure(client)
    r = client.post("/place_image", json={"image_id": image_id, "on_surface": "wall art 18"}).json()
    before = next(x for x in _entities(client) if x["id"] == r["id"])["meta"]["surface_offset"]
    client.post("/manipulate", json={"id": r["id"], "position": [0.85, 1.85, -1.12]})
    e = next(x for x in _entities(client) if x["id"] == r["id"])
    assert e["meta"]["surface_offset"] != before


def test_moved_surface_image_keeps_its_spot_across_a_recapture(srv, client):
    # Regression (found on-device): a wall image moved WITHIN its frame snapped back to the middle on the
    # next re-anchor, while its size survived. _on_surface_set re-derived the pose from scratch (surface
    # centre + standoff) and overwrote the offset; it must RIDE the stored offset instead.
    import math
    _wall_art(client, extent=(1.2, 1.0))
    image_id = _procure(client)
    r = client.post("/place_image", json={"image_id": image_id, "on_surface": "wall art 18"}).json()
    placed = next(x for x in _entities(client) if x["id"] == r["id"])
    surf = next(x for x in _entities(client) if x["id"] == "real_wall_art_18")
    spos, srot = surf["transform"]["position"], surf["transform"]["rotation"]
    # Move it off-centre within the frame, exactly as a grab does: a pose plus the matching host-local
    # offset (the client computes the pair from the same drop, so they agree).
    rot = placed["transform"]["rotation"]
    moved = [placed["transform"]["position"][0] + 0.25, placed["transform"]["position"][1] - 0.15,
             placed["transform"]["position"][2]]
    off = srv._surface_offset(spos, srot, moved, rot)
    client.post("/manipulate", json={"id": r["id"], "position": moved, "rotation": rot,
                                     "surface_offset": off})
    # world LOAD re-pins every on-surface image (what happens on a restart): it must stay where it was put
    srv._reanchor_surface_images(srv.store.doc)
    after = next(x for x in srv.store.doc["entities"] if x["id"] == r["id"])
    assert after["meta"]["surface_offset"] == off          # offset preserved, not rewritten
    assert math.dist(after["transform"]["position"], moved) < 1e-3


def test_surface_image_without_an_offset_still_centres(srv, client):
    # Legacy/first placement (no stored offset) keeps the old behaviour: centred on the surface.
    _wall_art(client)
    srv.store.doc["entities"].append({
        "id": "legacy_img", "transform": {"position": [0, 0, 0], "rotation": [0, 0, 0]},
        "components": {"geometry": {"width": 0.2, "height": 0.2}},
        "meta": {"on_surface": "real_wall_art_18"}})
    srv._reanchor_surface_images(srv.store.doc)
    e = next(x for x in srv.store.doc["entities"] if x["id"] == "legacy_img")
    assert e["meta"]["surface_offset"]                      # derived for the first time
    assert e["transform"]["position"] != [0, 0, 0]          # placed onto the surface


def test_manipulate_stores_a_client_anchor_on_previously_unanchored_content(srv, client):
    # Free-standing content isn't really un-anchored: the client authors an anchor on the fly from its
    # F_ref pose every capture. Keeping the exact one the drop produced replaces that re-derived
    # approximation, so free content is as accurate as models. (The server still never INVENTS one — see
    # test_manipulate_leaves_unanchored_content_without_an_anchor.)
    _anchored_space(client)
    client.post("/patch", json={"ops": [{"op": "add", "entity": {
        "id": "ent_free_img", "transform": {"position": [0, 1.4, -2]},
        "components": {"geometry": {"primitive": "plane", "width": 0.5, "height": 0.4}}, "meta": {}}}]})
    mine = {"mode": "free", "floor": {"id": "real_floor_0", "offset": 1.4},
            "walls": [{"id": "real_wall_1", "offset": -1.0, "rel": [0, 0, 0, 1]},
                      {"id": "real_wall_3", "offset": -2.0, "rel": [0, 0, 0, 1]}]}
    client.post("/manipulate", json={"id": "ent_free_img", "position": [0.4, 1.5, -1.6], "anchor": mine})
    e = next(x for x in _entities(client) if x["id"] == "ent_free_img")
    assert e["meta"]["anchor"] == mine


def test_index_injects_pointer_bindings_and_the_shared_reader(srv, client):
    import dataclasses
    html = client.get("/").text
    assert '<script src="/static/conjure-pointers.js?v=' in html      # the single XR input reader
    # Control→action bindings are config, so re-binding (e.g. resize onto the trigger) needs no module edit.
    # resize shares the trigger with select; arbitration (grab reserves the pointer while the beam is on
    # one of its corner handles) is what keeps them apart — see client/conjure-pointers.js.
    # A binding may name SEVERAL controls, which is how one action means one thing on a controller AND
    # on a tracked hand: a controller's `pinch` is 0 and a hand's `trigger` is 0, so the vocabularies
    # are disjoint and the largest wins with no device test anywhere.
    assert '"select":["trigger","pinch"]' in html
    assert '"grab":["grip","grasp"]' in html
    assert '"resize":["trigger","pinch"]' in html
    # ...and a single control still binds, since most of them are one: sticks stay sticks.
    assert '"reel":"right.stickY"' in html
    rebound = '{"select":"trigger","grab":"grip","resize":"grip","reel":"stickY"}'
    monkey = dataclasses.replace(srv.settings, bindings=rebound)
    srv.settings, old = monkey, srv.settings
    try:
        assert '"resize":"grip"' in client.get("/").text
    finally:
        srv.settings = old


def test_index_injects_the_surface_overlay_flag_script_and_binding(srv, client):
    """The surface debug overlay needs three separate things to line up, and two of them have broken
    before. `bindings` carried its default in two places and adding `mark` left the running server serving
    the old scheme (docs/backlogs/spaces-geometry.md), and `figure.js` shipped with no mtime stamp so the
    Quest served a frozen copy through several reloads. So assert the script tag IS stamped, the flag is
    injected, and the `surfaces` action reaches the client — none of which any other test covers."""
    import dataclasses

    html = client.get("/").text
    assert '<script src="/static/surface-overlay.js?v=' in html      # stamped ⇒ a code change busts the cache
    assert "window.CONJURE_DEBUG_SURFACE_OVERLAY=false;" in html     # off by default
    assert '"surfaces":"a"' in html                                  # the layer-cycle binding
    on = dataclasses.replace(srv.settings, debug_surface_overlay=True)
    srv.settings, old = on, srv.settings
    try:
        assert "window.CONJURE_DEBUG_SURFACE_OVERLAY=true;" in client.get("/").text
    finally:
        srv.settings = old


# ---- rename: identity is the id, so a name change moves nothing --------------------------------------

def test_renaming_a_world_keeps_its_id_and_every_pointer(srv, client):
    scope = srv.DEFAULT_SCOPE
    wid = client.get("/state").json()["world_id"]
    r = client.post("/worlds/rename", json={"scope": scope, "name": "default", "new_name": "The Meadow"}).json()
    assert r["ok"] and r["id"] == wid                       # same world, new label
    st = client.get("/state").json()
    assert st["world"] == "The Meadow" and st["world_id"] == wid
    assert srv.active_world == wid                          # the live pointer never moved
    assert srv.worlds.get_active(scope) == wid              # nor the per-session one
    assert client.post("/worlds/switch", json={"scope": scope, "name": wid}).json()["ok"]   # id still works
    # no aliases: the old name is genuinely gone, and says so rather than silently resolving elsewhere
    assert client.post("/worlds/switch", json={"scope": scope, "name": "default"}).json()["ok"] is False


def test_renaming_the_live_world_survives_the_autosave_round_trip(srv, client):
    """Regression: the live world is held in memory and written back by `_save_active`, so a rename that
    only touched disk was silently reverted by the next switch."""
    scope = srv.DEFAULT_SCOPE
    client.post("/worlds/new", json={"name": "elsewhere"})
    client.post("/worlds/switch", json={"scope": scope, "name": "default"})
    wid = client.get("/state").json()["world_id"]

    client.post("/worlds/rename", json={"scope": scope, "name": wid, "new_name": "Renamed Live"})
    client.post("/worlds/switch", json={"scope": scope, "name": "elsewhere"})   # forces a save of the outgoing
    client.post("/worlds/switch", json={"scope": scope, "name": wid})
    assert client.get("/state").json()["world"] == "Renamed Live"


def test_renaming_a_world_rejects_a_name_another_world_already_has(srv, client):
    scope = srv.DEFAULT_SCOPE
    client.post("/worlds/new", json={"name": "beach"})
    r = client.post("/worlds/rename", json={"scope": scope, "name": "beach", "new_name": "DEFAULT"}).json()
    assert r["ok"] is False and "already exists" in r["error"]      # slug-insensitive clash


def test_renaming_a_space_keeps_its_file_key_so_worlds_still_point_at_it(srv, client):
    # `environment.space` is `<owner>/<id>` and may live in ANOTHER user's world, which we may not
    # rewrite — so the id has to be the thing that never changes.
    _seed_space(srv, "daniel", "space-1")
    before = client.get("/world").json()["environment"].get("space")
    r = client.post("/space/rename", json={"owner": "daniel", "name": "space-1",
                                           "new_name": "Living Room"}).json()
    assert r["ok"] and r["id"] == "space-1"                         # the key is untouched
    assert srv.spaces.load("daniel", "space-1")["name"] == "Living Room"
    assert srv.spaces.resolve("daniel", "Living Room") == "space-1"
    assert client.get("/world").json()["environment"].get("space") == before


def test_only_the_space_owner_may_rename_a_space(srv, client):
    """`owner` rides in the body, so it certifies nobody — the caller header is the only identity here.
    The space record is a user's own, the way its rooms and its visibility are, so it takes the same
    gate they do rather than the active world's."""
    _seed_space(srv, "daniel", "space-1")
    r = client.post("/space/rename", json={"owner": "daniel", "name": "space-1", "new_name": "Bob Was Here"},
                    headers={"X-Conjure-User": "bob"}).json()
    assert r["ok"] is False and "daniel owns this space" in r["error"]
    assert srv.spaces.load("daniel", "space-1").get("name") != "Bob Was Here"
    # ...and the owner is unaffected, as is the headerless local CLI
    assert client.post("/space/rename", json={"owner": "daniel", "name": "space-1", "new_name": "Studio"},
                       headers={"X-Conjure-User": "daniel"}).json()["ok"]
    assert client.post("/space/rename", json={"owner": "daniel", "name": "space-1",
                                              "new_name": "Studio 2"}).json()["ok"]


def test_cd_and_show_reject_a_world_that_does_not_exist(srv, client):
    # Regression: any trailing path segments used to resolve to a `world` location unchecked, so `cd`
    # onto a nonexistent world quietly succeeded and left you somewhere that isn't there.
    ok = client.post("/admin/tree", json={"path": "/daniel/agents/builder/worlds/default"}).json()
    assert ok["ok"] is True
    bad = client.post("/admin/tree", json={"path": "/daniel/agents/builder/worlds/nope"}).json()
    assert bad["ok"] is False and "no world" in bad["error"]


# --------------------------------------------------------------------------- the arrival ladder
#
# Reported 2026-08-28: switch out of an agent, delete the world you were in from the OTHER agent, switch
# back — and it tried to build a new world, walking past two surviving ones. `_activate_scope` had two
# rungs (resume the remembered world, else mint) where architecture.md §1 specifies three, and
# `WorldDir.delete` unlinked the pointer instead of repointing it, which is what made rung 1 unreachable.

def _worlds_in(srv, scope):
    return sorted(srv.worlds.name_of(scope, w) for w in srv.worlds.list(scope))


def test_deleting_the_world_you_were_in_resumes_a_sibling_not_a_new_one(srv, client):
    outdoor = "daniel/agents/outdoor"
    client.post("/scope/activate", json={"scope": outdoor})            # mints outdoor's opening, 'home'
    client.post("/worlds/new", json={"scope": outdoor, "name": "keeper"})
    client.post("/worlds/new", json={"scope": outdoor, "name": "doomed"})
    before = _worlds_in(srv, outdoor)
    client.post("/scope/activate", json={"scope": srv.DEFAULT_SCOPE})  # step away, as the report did
    srv.worlds.delete(outdoor, "doomed")                               # …and delete the one it was in
    client.post("/scope/activate", json={"scope": outdoor})            # come back
    assert srv.worlds.name_of(outdoor, srv.active_world) in ("keeper", "home")
    assert _worlds_in(srv, outdoor) == [w for w in before if w != "doomed"]   # nothing was minted


def test_the_fallback_is_announced(srv, client, monkeypatch):
    """Every degradation is audible (architecture.md §1) — an arrival somewhere other than where you left
    off is indistinguishable from a bug if it happens in silence."""
    outdoor, said = "daniel/agents/outdoor", []

    async def spy(msg):
        if msg.get("type") == "notice":
            said.append(msg["text"])

    client.post("/scope/activate", json={"scope": outdoor})
    client.post("/worlds/new", json={"scope": outdoor, "name": "keeper"})
    client.post("/scope/activate", json={"scope": srv.DEFAULT_SCOPE})
    # Rung 2 only. Deleting ONE of two worlds now lands on rung 1 — the previous entry in the history —
    # and that is a resumption, not a degradation, so it is deliberately silent.
    srv.worlds._dir(outdoor).dir.joinpath("_active.txt").unlink()      # history lost, worlds intact
    monkeypatch.setattr(srv, "_broadcast", spy)
    client.post("/scope/activate", json={"scope": outdoor})
    assert any("gone" in t for t in said), said


def test_resuming_the_previous_world_is_silent(srv, client, monkeypatch):
    """Rung 1 is not a degradation — it is the pointer doing its job. Narrating it would make every
    ordinary delete-and-return feel like something went wrong."""
    outdoor, said = "daniel/agents/outdoor", []

    async def spy(msg):
        if msg.get("type") == "notice":
            said.append(msg["text"])

    client.post("/scope/activate", json={"scope": outdoor})
    client.post("/worlds/new", json={"scope": outdoor, "name": "keeper"})
    client.post("/scope/activate", json={"scope": srv.DEFAULT_SCOPE})
    srv.worlds.delete(outdoor, "keeper")
    monkeypatch.setattr(srv, "_broadcast", spy)
    client.post("/scope/activate", json={"scope": outdoor})
    assert not said, said


def test_a_first_ever_arrival_is_not_announced_as_a_loss(srv, client, monkeypatch):
    """Minting IS the right answer for an agent you have never opened. Narrating that as a degradation
    would cry wolf on the one path where nothing went wrong."""
    said = []

    async def spy(msg):
        if msg.get("type") == "notice":
            said.append(msg["text"])

    monkeypatch.setattr(srv, "_broadcast", spy)
    client.post("/scope/activate", json={"scope": "daniel/agents/outdoor"})   # never opened in this fixture
    assert not any("gone" in t or "No worlds left" in t for t in said), said


def test_a_world_that_was_never_entered_is_still_preferred_over_minting(srv, client):
    """Rung 2. `/worlds/new` switches to what it creates, so to get an un-entered world we make one and
    leave — the MRU then has no live entry for it, which used to read as 'this scope is empty'."""
    outdoor = "daniel/agents/outdoor"
    client.post("/scope/activate", json={"scope": outdoor})
    client.post("/worlds/new", json={"scope": outdoor, "name": "orphan"})
    srv.worlds._dir(outdoor).dir.joinpath("_active.txt").unlink()      # history lost, worlds intact
    client.post("/scope/activate", json={"scope": srv.DEFAULT_SCOPE})
    n_before = len(srv.worlds.list(outdoor))
    client.post("/scope/activate", json={"scope": outdoor})
    assert len(srv.worlds.list(outdoor)) == n_before                   # opened one, did not add one


def test_deleting_the_live_session_resumes_a_sibling_session(srv, client):
    """The same rung one level up. It used to 'work' only when a scope happened to still have the literal
    id `session-1` — `MIGRATED_SID`, a migration-era constant standing in for a search."""
    scope = srv.DEFAULT_SCOPE
    first = srv._ensure_session(scope)                                 # whatever the fixture is live in
    made = client.post("/session/new", json={"scope": scope, "title": "second"}).json()
    assert made["ok"] and srv.sessions.get_active(scope) != first
    srv.sessions.delete(scope, srv.sessions.get_active(scope))
    assert srv._ensure_session(scope) == first                         # …resumed, not recreated


# --------------------------------------------------------------------------- a space remembers more than one world
#
# `last_world` was a SINGLE field, so deleting it left the space with no memory at all: walk back into
# that room after a cleanup and it minted a fresh world rather than opening the one you had there before.
# The third place the same single-pointer shape caused the same bug (worlds and sessions were the first
# two). A space's history is `recent` — `[[scope, world_id], …]`, newest first.

def _world_in(srv, name, space):
    from conjure.world import WorldStore
    return srv.worlds.save(srv.DEFAULT_SCOPE, name, WorldStore(
        {"name": name, "rev": 1, "environment": {"space": space}, "entities": []}))


def test_a_space_falls_back_to_the_world_you_had_there_before(srv, client):
    older = _world_in(srv, "workshop", "daniel/office")
    newer = _world_in(srv, "gallery", "daniel/office")
    _geo_space(srv, "daniel", "office", 40.71, -74.0,
               recent=[[srv.DEFAULT_SCOPE, newer], [srv.DEFAULT_SCOPE, older]],
               last_scope=srv.DEFAULT_SCOPE, last_world=newer)
    srv.worlds.delete(srv.DEFAULT_SCOPE, "gallery")                # the one you were last in, gone
    n_before = len(srv.worlds.list(srv.DEFAULT_SCOPE))
    r = client.post("/space/select", json={"matched": True, "owner": "daniel", "name": "office",
                                           "user": "daniel", "cid": "hs-fallback"}).json()
    assert r["ok"] and _wname(srv) == "workshop"                   # …not a fresh mint
    assert len(srv.worlds.list(srv.DEFAULT_SCOPE)) == n_before


def test_falling_back_inside_a_space_says_so(srv, client, monkeypatch):
    said = []

    async def spy(msg):
        if msg.get("type") == "notice":
            said.append(msg["text"])

    older = _world_in(srv, "workshop", "daniel/office")
    newer = _world_in(srv, "gallery", "daniel/office")
    _geo_space(srv, "daniel", "office", 40.71, -74.0,
               recent=[[srv.DEFAULT_SCOPE, newer], [srv.DEFAULT_SCOPE, older]],
               last_scope=srv.DEFAULT_SCOPE, last_world=newer)
    srv.worlds.delete(srv.DEFAULT_SCOPE, "gallery")
    monkeypatch.setattr(srv, "_broadcast", spy)
    client.post("/space/select", json={"matched": True, "owner": "daniel", "name": "office",
                                       "user": "daniel", "cid": "hs-say"})
    assert any("gone" in t and "workshop" in t for t in said), said


def test_resuming_the_head_of_a_space_history_is_not_announced_as_a_loss(srv, client, monkeypatch):
    said = []

    async def spy(msg):
        if msg.get("type") == "notice":
            said.append(msg["text"])

    wid = _world_in(srv, "gallery", "daniel/office")
    _geo_space(srv, "daniel", "office", 40.71, -74.0,
               recent=[[srv.DEFAULT_SCOPE, wid]], last_scope=srv.DEFAULT_SCOPE, last_world=wid)
    monkeypatch.setattr(srv, "_broadcast", spy)
    client.post("/space/select", json={"matched": True, "owner": "daniel", "name": "office",
                                       "user": "daniel", "cid": "hs-head"})
    assert not any("gone" in t for t in said), said


def test_a_space_saved_before_the_history_existed_still_resolves(srv, client):
    """Every space doc on disk predates `recent`; the legacy pair has to keep working on its own."""
    wid = _world_in(srv, "office-world", "daniel/office")
    _geo_space(srv, "daniel", "office", 40.71, -74.0,
               last_scope=srv.DEFAULT_SCOPE, last_world=wid)      # no `recent` at all
    r = client.post("/space/select", json={"matched": True, "owner": "daniel", "name": "office",
                                           "user": "daniel", "cid": "hs-legacy"}).json()
    assert r["ok"] and _wname(srv) == "office-world"


def test_the_history_never_reaches_into_another_space(srv, client):
    """The session ladder's rung 2 — 'any sibling in that session' — would be WRONG here: a world carries
    its own `environment.space`, so a sibling built for another room would compose that room's walls on
    top of the real ones. When a space's own history is spent, the answer is to build one BOUND to it."""
    _world_in(srv, "elsewhere", "daniel/home")                    # a sibling in the same scope, other space
    gone = _world_in(srv, "gallery", "daniel/office")
    _geo_space(srv, "daniel", "office", 40.71, -74.0,
               recent=[[srv.DEFAULT_SCOPE, gone]], last_scope=srv.DEFAULT_SCOPE, last_world=gone)
    srv.worlds.delete(srv.DEFAULT_SCOPE, "gallery")
    client.post("/space/select", json={"matched": True, "owner": "daniel", "name": "office",
                                       "user": "daniel", "cid": "hs-bound"})
    assert _wname(srv) != "elsewhere"                             # did NOT reach sideways
    # …and what it DID open is bound to the room you are standing in — which is the whole reason a
    # sibling from the same session is the wrong candidate, however consistent it would look.
    assert (srv.active_space_owner, srv.active_space) == ("daniel", "office")


def test_the_history_records_what_was_open_and_caps(srv, client):
    from conjure.world import _MRU_CAP
    _geo_space(srv, "daniel", "home", 37.77, -122.42)
    client.post("/space/select", json={"matched": True, "owner": "daniel", "name": "home",
                                       "user": "daniel", "cid": "hs-rec"})
    for i in range(_MRU_CAP + 3):
        client.post("/worlds/new", json={"scope": srv.DEFAULT_SCOPE, "name": f"w{i}"})
    srv._save_active()
    recent = srv.spaces.load("daniel", "home").get("recent") or []
    assert 0 < len(recent) <= _MRU_CAP
    assert recent[0] == [srv.active_scope, srv.active_world]      # newest first, and it is where we are


# -- being moved by the room is announced ---------------------------------------------------------

def test_a_space_match_that_relocates_you_says_so(srv, client, monkeypatch):
    """Decision #20 made a room-driven AGENT change audible. A relocation within the SAME agent — restart
    the server in a different room — stayed silent, which is the same surprise minus the attribution."""
    said = []

    async def spy(msg):
        if msg.get("type") == "notice":
            said.append(msg["text"])

    wid = _world_in(srv, "office-world", "daniel/office")
    _geo_space(srv, "daniel", "office", 40.71, -74.0,
               recent=[[srv.DEFAULT_SCOPE, wid]], last_scope=srv.DEFAULT_SCOPE, last_world=wid)
    monkeypatch.setattr(srv, "_broadcast", spy)
    client.post("/space/select", json={"matched": True, "owner": "daniel", "name": "office",
                                       "user": "daniel", "cid": "hs-move"})
    assert any("daniel/office" in t and "office-world" in t for t in said), said


def test_being_admitted_to_the_space_you_are_already_in_says_nothing(srv, client, monkeypatch):
    """No relocation, no announcement — otherwise every headset reconnect narrates itself."""
    said = []

    async def spy(msg):
        if msg.get("type") == "notice":
            said.append(msg["text"])

    _geo_space(srv, "daniel", "home", 37.77, -122.42,
               recent=[[srv.active_scope, srv.active_world]],
               last_scope=srv.active_scope, last_world=srv.active_world)
    monkeypatch.setattr(srv, "_broadcast", spy)
    client.post("/space/select", json={"matched": True, "owner": "daniel", "name": "home",
                                       "user": "daniel", "cid": "hs-same"})
    assert not any("now — opened" in t for t in said), said


# --------------------------------------------------------------------------- a history entry you may not enter
#
# A space's history is genuinely cross-user: `_save_active` writes it under the SPACE's owner using
# whichever scope is live, so your own room can remember a guest's world. Walking that history with only
# an existence check meant switching into a world whose session is private and being thrown straight back
# out by `_regate_clients` — evicted from your own room, with the switch already committed.

def _private_world_of(srv, user, name, space):
    """A world in `user`'s own scope, in a session marked private."""
    from conjure.world import WorldStore
    scope = f"{user}/agents/builder"
    sid = srv.sessions.get_active(scope) or "session-1"
    srv.sessions.save_meta(scope, sid, {"id": sid, "owner": user, "agent": "builder",
                                        "title": "hidden", "public": False})
    wid = srv.worlds.save(scope, name, WorldStore(
        {"name": name, "rev": 1, "environment": {"space": space}, "entities": []}))
    return scope, wid


def test_a_private_entry_is_walked_past_not_walked_into(srv, client):
    """The one that evicted you from your own room: bob's private world is the newest thing remembered
    here, so we skip it and open the newest one that is actually ours to enter."""
    mine = _world_in(srv, "workshop", "daniel/office")
    bobs_scope, bobs = _private_world_of(srv, "bob", "bobs-lab", "daniel/office")
    _geo_space(srv, "daniel", "office", 40.71, -74.0,
               recent=[[bobs_scope, bobs], [srv.DEFAULT_SCOPE, mine]],
               last_scope=bobs_scope, last_world=bobs)
    client.post("/space/select", json={"matched": True, "owner": "daniel", "name": "office",
                                       "user": "daniel", "cid": "hs-priv"})
    assert _wname(srv) == "workshop" and srv.active_scope == srv.DEFAULT_SCOPE


def test_skipping_a_private_entry_says_private_not_gone(srv, client, monkeypatch):
    """'Gone' and 'private' call for different reactions from whoever hears it — one is data loss, the
    other is someone else's door being shut."""
    said = []

    async def spy(msg):
        if msg.get("type") == "notice":
            said.append(msg["text"])

    mine = _world_in(srv, "workshop", "daniel/office")
    bobs_scope, bobs = _private_world_of(srv, "bob", "bobs-lab", "daniel/office")
    _geo_space(srv, "daniel", "office", 40.71, -74.0,
               recent=[[bobs_scope, bobs], [srv.DEFAULT_SCOPE, mine]],
               last_scope=bobs_scope, last_world=bobs)
    monkeypatch.setattr(srv, "_broadcast", spy)
    client.post("/space/select", json={"matched": True, "owner": "daniel", "name": "office",
                                       "user": "daniel", "cid": "hs-priv-say"})
    assert any("private" in t and "workshop" in t for t in said), said
    assert not any("is gone" in t for t in said), said


def test_your_own_private_world_is_still_yours_to_open(srv, client):
    """The filter is about OTHER people's private sessions. Locking yourself out of your own would be a
    worse bug than the one it fixes."""
    scope, wid = _private_world_of(srv, "daniel", "my-lab", "daniel/office")
    _geo_space(srv, "daniel", "office", 40.71, -74.0,
               recent=[[scope, wid]], last_scope=scope, last_world=wid)
    client.post("/space/select", json={"matched": True, "owner": "daniel", "name": "office",
                                       "user": "daniel", "cid": "hs-own"})
    assert _wname(srv) == "my-lab"


def test_nothing_joinable_mints_rather_than_switching_into_a_locked_world(srv, client):
    bobs_scope, bobs = _private_world_of(srv, "bob", "bobs-lab", "daniel/office")
    _geo_space(srv, "daniel", "office", 40.71, -74.0,
               recent=[[bobs_scope, bobs]], last_scope=bobs_scope, last_world=bobs)
    client.post("/space/select", json={"matched": True, "owner": "daniel", "name": "office",
                                       "user": "daniel", "cid": "hs-none"})
    assert srv.active_scope.split("/", 1)[0] == "daniel"      # …in OUR scope, not switched into bob's
    assert srv.worlds.name_of(srv.active_scope, srv.active_world) != "bobs-lab"


# -- eviction has to be recoverable ---------------------------------------------------------------

async def test_bumping_a_holder_reopens_selection(srv):
    """`_regate_clients` dropped holders without unclaiming, so the space stayed committed for the epoch:
    the evicted headset's re-vote returned selected=False and it sat in passthrough until the wearer
    physically left AR. Freeing the space is what makes eviction recoverable."""
    class _WS:
        async def send_json(self, ev): pass

    ws = _WS()
    srv.clients[ws] = "guest"                                 # a guest holding the space
    srv._space_holders.add(ws)
    srv._selected_cids.add("guest-cid")
    _set_session_public(srv, False)
    await srv._regate_clients()
    assert ws not in srv._space_holders and not srv._occupied()
    assert srv._selected_cids == set()                        # …so the next vote is heard


async def test_the_owner_holding_the_space_keeps_it_claimed(srv):
    """Unclaiming is only right when the sweep emptied it — the owner is never bumped, and a space they
    are still standing in must stay claimed or the admission gate falls open."""
    class _WS:
        async def send_json(self, ev): pass

    owner_ws, guest_ws = _WS(), _WS()
    srv.clients[owner_ws] = srv.active_scope.split("/", 1)[0]
    srv.clients[guest_ws] = "guest"
    srv._space_holders.update({owner_ws, guest_ws})
    srv._selected_cids.add("owner-cid")
    _set_session_public(srv, False)
    await srv._regate_clients()
    assert owner_ws in srv._space_holders and srv._occupied()
    assert srv._selected_cids == {"owner-cid"}                # not reopened while it is still held


# --------------------------------------------------------------------------- anchors need walls
#
# Observed 2026-08-28: models placed with grab in a VOID world teleported on release, and a headset reload
# snapped them back — the committed pose was right, the live render wrong. A client that had captured a
# room in an EARLIER world carried that plane basis into the void world (it is cleared on world switch
# now), authored a wall-relative anchor against walls this world does not have, and every client holding
# that basis then solved it. Storing the anchor is what made a client-side fault outlive the client.

def test_a_void_world_refuses_a_wall_relative_anchor(srv, client):
    client.post("/worlds/new", json={"scope": srv.DEFAULT_SCOPE, "name": "meadow", "outdoor": True})
    assert srv._no_space()                                     # space-less by construction
    eid = _place_box(client)
    r = client.post("/manipulate", json={"id": eid, "position": [1, 1, -2],
                                         "anchor": {"mode": "free", "refs": [{"id": "real_wall_1"}]}}).json()
    assert r["ok"] is True
    e = next(x for x in _entities(client) if x["id"] == eid)
    assert e["transform"]["position"] == [1, 1, -2]            # the move itself still lands
    assert "anchor" not in (e.get("meta") or {})               # …but nothing wall-relative is persisted


def test_a_world_with_a_space_still_stores_the_anchor(srv, client):
    """The guard is about space-less worlds only. Dropping the anchor where it IS meaningful would
    reintroduce the drift it exists to remove — the client's exact drop replaced by a re-derivation."""
    eid = _place_box(client)
    anchor = {"mode": "free", "refs": [{"id": "real_wall_1"}]}
    client.post("/manipulate", json={"id": eid, "position": [1, 1, -2], "anchor": anchor})
    e = next(x for x in _entities(client) if x["id"] == eid)
    assert (e.get("meta") or {}).get("anchor") == anchor


def test_refusing_the_anchor_does_not_block_the_move(srv, client):
    """The move is the user's actual intent; only the frame metadata is nonsense here."""
    client.post("/worlds/new", json={"scope": srv.DEFAULT_SCOPE, "name": "meadow2", "outdoor": True})
    eid = _place_box(client)
    client.post("/manipulate", json={"id": eid, "position": [4, 0.5, -1], "rotation": [0, 90, 0],
                                     "anchor": {"mode": "free", "refs": []}})
    e = next(x for x in _entities(client) if x["id"] == eid)
    assert e["transform"]["position"] == [4, 0.5, -1] and e["transform"]["rotation"] == [0, 90, 0]


# ---- figures: posing in ANATOMICAL terms ---------------------------------------------------------
# ONE vocabulary works on every rig, and it takes two translations to get there: a caller says
# "leftUpperArm" and never learns that Grace's rig calls it `upper_arm.fk.L` and Saka's
# `J_Bip_L_UpperArm`, and it says "bend 45" and never learns that those two disagree by 137 degrees
# about which way that bone's own axes point. The map and the measured frame both ride the entity, so
# the client needs no per-rig knowledge (docs/backlogs/figures.md).

def _place_figure(srv, client, tmp_path):
    """Import a rigged GLB that STATES its humanoid map (a VRM), then place it — the real path, so the
    test covers extraction, placement and posing rather than a hand-seeded catalog row.

    The bones carry POSITIONS, because a skeleton is what the anatomical frame is measured from: three
    joints all at the origin have no directions and therefore nothing to rotate about."""
    doc = {"scenes": [{"nodes": [0, 1]}], "scene": 0,
           "nodes": [{"mesh": 0, "skin": 0},
                     {"name": "hip_node", "translation": [0, 1.0, 0], "children": [2, 3]},
                     {"name": "upper_arm.L", "translation": [0.2, 0.4, 0], "children": [4]},
                     {"name": "head_node", "translation": [0, 0.6, 0]},
                     {"name": "forearm.L", "translation": [0.3, 0, 0]}],
           "skins": [{"joints": [1, 2, 3, 4]}],
           "meshes": [{"primitives": [{"attributes": {"POSITION": 0}}]}],
           "accessors": [{"min": [-0.6, -0.013, -0.17], "max": [0.6, 1.744, 0.23]}],
           "extensions": {"VRMC_vrm": {"humanoid": {"humanBones": {
               "hips": {"node": 1}, "leftUpperArm": {"node": 2}, "head": {"node": 3},
               "leftLowerArm": {"node": 4}}}}}}
    body = json.dumps(doc).encode()
    body += b" " * (-len(body) % 4)
    blob = (b"glTF" + struct.pack("<II", 2, 12 + 8 + len(body))
            + struct.pack("<II", len(body), 0x4E4F534A) + body)
    r = client.post("/library/import", json={"items": [
        {"filename": "fig.vrm", "data_b64": base64.b64encode(blob).decode(), "hints": {}}]}).json()
    aid = r["results"][0]["id"]
    return client.post("/place_cached_asset", json={"id": aid, "name": "fig"}).json()["id"]


def _ent(client, eid):
    return next(e for e in _entities(client) if e["id"] == eid)


def test_a_figure_carries_its_bone_vocabulary(srv, client, tmp_path):
    eid = _place_figure(srv, client, tmp_path)
    meta = _ent(client, eid)["meta"]
    assert meta["humanoid"]["leftUpperArm"] == "upper_arm.L"
    # Which node is half the answer; which way is the other half — three relative rotations, plus the
    # bind-pose vectors an absolute aim swings from.
    frame = meta["humanoid_axes"]["leftUpperArm"]
    assert sorted(frame) == ["bend", "forward", "limits", "out", "rest", "spread", "turn", "up"]
    assert frame["limits"]["bend"] == [-140, 190], "a shoulder is barely limited; a knee is not"


def test_a_named_pose_expands_on_the_server_and_keeps_its_name(srv, client, tmp_path):
    """Tier 2: one word does the work of several bones. The NAME is stored beside the expansion, so the
    durable state stays readable — "she is kneeling", not seven anonymous rotations."""
    eid = _place_figure(srv, client, tmp_path)
    r = client.post("/figure", json={"id": eid, "named": "cheer"}).json()
    assert r["ok"] is True and r["named"] == "cheer"
    fig = _ent(client, eid)["components"]["figure"]
    assert fig["named"] == "cheer"
    # The fixture has a LEFT arm and no right one, so what survives is what it has — a library pose is
    # authored against no rig in particular, and refusing it outright for a bone this figure never had
    # would break it on exactly the rigs it was written to span. What was dropped is reported.
    assert json.loads(fig["pose"]) == {"leftUpperArm": {"aim": "up"}}
    assert r["skipped"] == ["rightUpperArm"]


def test_a_pose_the_figure_cannot_do_at_all_is_refused_rather_than_cleared(srv, client, tmp_path):
    """Filtered down to nothing is not the same as doing nothing. Quietly returning her to rest would be
    a wrong answer wearing a right one — the caller asked for a pose and would be told it worked."""
    eid = _place_legged_figure(client)           # legs and a spine; no arms at all
    r = client.post("/figure", json={"id": eid, "named": "cheer"}).json()
    assert r["ok"] is False and "none of them" in r["error"]


def test_a_named_pose_takes_overrides_in_the_same_call(srv, client, tmp_path):
    """"kneel, but with her arms out" is one request, not two."""
    eid = _place_figure(srv, client, tmp_path)
    r = client.post("/figure", json={"id": eid, "named": "kneel",
                                     "pose": {"leftUpperArm": {"aim": "out"}}}).json()
    assert r["ok"] is True
    stored = json.loads(_ent(client, eid)["components"]["figure"]["pose"])
    assert stored["leftUpperArm"] == {"aim": "out"}


def test_adjusting_a_named_pose_by_hand_drops_the_name(srv, client, tmp_path):
    """She was kneeling; now she is in a pose of her own. Keeping the label would make the state lie
    about itself, and "stand up again" would restore something nobody asked for."""
    eid = _place_figure(srv, client, tmp_path)
    client.post("/figure", json={"id": eid, "named": "kneel"})
    client.post("/figure", json={"id": eid, "pose": {"head": {"turn": 20}}})
    assert _ent(client, eid)["components"]["figure"]["named"] == ""


def test_stand_is_a_stance_and_undoes_what_it_does_not_mention(srv, client, tmp_path):
    """A named pose merges per BONE, so `stand` — which speaks only about the arms — would otherwise
    leave a kneeling figure kneeling with her arms neatly at her sides. `clears` is what makes it a
    stance: everything it does not mention goes back to rest."""
    eid = _place_legged_figure(client)
    client.post("/figure", json={"id": eid, "named": "kneel"})
    assert "leftLowerLeg" in json.loads(_ent(client, eid)["components"]["figure"]["pose"])
    r = client.post("/figure", json={"id": eid, "named": "stand"}).json()
    assert r["ok"] is True and r["named"] == "stand"
    # The legs are back at rest (a cleared bone leaves no trace); this rig has no arms to put down.
    assert json.loads(_ent(client, eid)["components"]["figure"]["pose"]) == {}


def test_stand_still_puts_the_arms_down(srv, client, tmp_path):
    """Not a reset. A VRoid rig RESTS in a T-pose, so "back to the bind pose" is not standing — that is
    `clear=true`. Standing means arms at the sides, on any rig, which is what `aim` is for."""
    eid = _place_figure(srv, client, tmp_path)          # has a left arm
    client.post("/figure", json={"id": eid, "named": "stand"})
    stored = json.loads(_ent(client, eid)["components"]["figure"]["pose"])
    # An aim VECTOR, not the word "down": aimed along the body's own axis an arm ends up inside the
    # torso, because a shoulder sits at the torso's edge and the arm has its own radius (measured
    # 2026-09-10). Asserted by meaning — mostly down, and a real outward component — so tuning the
    # angle does not break the test, but losing the clearance does.
    aim = stored["leftUpperArm"]["aim"]
    assert aim[1] < 0 and abs(aim[1]) > abs(aim[0]) > 0.05, aim


def _place_legged_figure(client):
    """A figure with LEGS — what the lowered poses are made of, and what `_place_figure` deliberately
    lacks. Kept separate so the older fixture keeps testing the partial-rig path."""
    doc = {"scenes": [{"nodes": [0, 1]}], "scene": 0,
           "nodes": [{"mesh": 0, "skin": 0},
                     {"name": "hips", "translation": [0, 1.0, 0], "children": [2, 3, 5]},
                     {"name": "spine", "translation": [0, 0.2, 0]},
                     {"name": "thigh.L", "translation": [0.1, -0.05, 0], "children": [4]},
                     {"name": "shin.L", "translation": [0, -0.45, 0], "children": [6]},
                     {"name": "thigh.R", "translation": [-0.1, -0.05, 0], "children": [7]},
                     {"name": "foot.L", "translation": [0, -0.45, 0]},
                     {"name": "shin.R", "translation": [0, -0.45, 0], "children": [8]},
                     {"name": "foot.R", "translation": [0, -0.45, 0]}],
           "skins": [{"joints": [1, 2, 3, 4, 5, 6, 7, 8]}],
           "meshes": [{"primitives": [{"attributes": {"POSITION": 0}}]}],
           "accessors": [{"min": [-0.3, 0.0, -0.15], "max": [0.3, 1.3, 0.15]}],
           "extensions": {"VRMC_vrm": {"humanoid": {"humanBones": {
               "hips": {"node": 1}, "spine": {"node": 2},
               "leftUpperLeg": {"node": 3}, "leftLowerLeg": {"node": 4}, "leftFoot": {"node": 6},
               "rightUpperLeg": {"node": 5}, "rightLowerLeg": {"node": 7}, "rightFoot": {"node": 8}}}}}}
    body = json.dumps(doc).encode()
    body += b" " * (-len(body) % 4)
    blob = (b"glTF" + struct.pack("<II", 2, 12 + 8 + len(body))
            + struct.pack("<II", len(body), 0x4E4F534A) + body)
    r = client.post("/library/import", json={"items": [
        {"filename": "legs.vrm", "data_b64": base64.b64encode(blob).decode(), "hints": {}}]}).json()
    return client.post("/place_cached_asset",
                       json={"id": r["results"][0]["id"], "name": "legs"}).json()["id"]


def test_a_pose_that_needs_something_from_the_world_says_so(srv, client, tmp_path):
    """`sit` makes the shape of sitting. Solving against an actual chair is tier 3 and is not built, so
    the reply says what is missing instead of leaving a figure seated on air."""
    eid = _place_legged_figure(client)
    r = client.post("/figure", json={"id": eid, "named": "sit"}).json()
    assert r["ok"] is True and "seat" in r["needs"]


def test_a_named_leg_pose_reaches_every_leg_bone_the_figure_has(srv, client, tmp_path):
    eid = _place_legged_figure(client)
    r = client.post("/figure", json={"id": eid, "named": "kneel"}).json()
    assert r["ok"] is True
    stored = json.loads(_ent(client, eid)["components"]["figure"]["pose"])
    assert {"leftUpperLeg", "leftLowerLeg", "rightUpperLeg", "rightLowerLeg", "spine"} <= set(stored)
    assert stored["leftLowerLeg"] == {"bend": 90.0}


def test_an_unknown_pose_name_lists_the_real_ones(srv, client, tmp_path):
    eid = _place_figure(srv, client, tmp_path)
    r = client.post("/figure", json={"id": eid, "named": "levitate"}).json()
    assert r["ok"] is False and "kneel" in r["error"]


def test_a_pose_is_stored_in_the_terms_it_was_asked_for(srv, client, tmp_path):
    eid = _place_figure(srv, client, tmp_path)
    r = client.post("/figure", json={"id": eid, "pose": {"leftUpperArm": {"bend": 60}}}).json()
    assert r["ok"] is True and r["posed"] == ["leftUpperArm"]
    fig = _ent(client, eid)["components"]["figure"]
    # Semantic, never baked into quaternions: this is durable world state — replayed on reload, and read
    # by whatever expresses intent later. The client resolves it against the axes shipped alongside.
    assert json.loads(fig["pose"]) == {"leftUpperArm": {"bend": 60.0}}
    assert json.loads(fig["humanoid"])["leftUpperArm"] == "upper_arm.L"
    assert json.loads(fig["axes"])["leftUpperArm"]["bend"]


def test_a_second_pose_merges_rather_than_replacing(srv, client, tmp_path):
    # "Raise her left arm" then "turn her head" must not drop the arm.
    eid = _place_figure(srv, client, tmp_path)
    client.post("/figure", json={"id": eid, "pose": {"leftUpperArm": {"bend": 60}}})
    client.post("/figure", json={"id": eid, "pose": {"head": {"turn": 30}}})
    pose = json.loads(_ent(client, eid)["components"]["figure"]["pose"])
    assert sorted(pose) == ["head", "leftUpperArm"]


def test_an_empty_rotation_returns_just_that_bone_to_rest(srv, client, tmp_path):
    eid = _place_figure(srv, client, tmp_path)
    client.post("/figure", json={"id": eid, "pose": {"leftUpperArm": {"bend": 60},
                                                     "head": {"turn": 30}}})
    client.post("/figure", json={"id": eid, "pose": {"head": {}}})
    # Gone, not stored as an empty dict — a cleared bone must leave nothing for the client to re-apply.
    assert json.loads(_ent(client, eid)["components"]["figure"]["pose"]) == {
        "leftUpperArm": {"bend": 60.0}}


def test_clear_returns_to_the_rest_pose(srv, client, tmp_path):
    eid = _place_figure(srv, client, tmp_path)
    client.post("/figure", json={"id": eid, "pose": {"leftUpperArm": {"bend": 60}}})
    assert client.post("/figure", json={"id": eid, "clear": True}).json()["cleared"] is True
    assert _ent(client, eid)["components"]["figure"]["pose"] == ""


def test_a_joint_limit_is_applied_and_reported(srv, client, tmp_path):
    """A body has limits, so a request past one lands AT the limit rather than doing nothing. Saying so
    is the point: the director asked for 90 degrees of hip extension twice in one session and nothing
    told it otherwise."""
    eid = _place_figure(srv, client, tmp_path)
    r = client.post("/figure", json={"id": eid, "pose": {"leftLowerArm": {"spread": 60}}}).json()
    assert r["ok"] is True
    assert r["limited"] == ["leftLowerArm.spread +60° → +8°"]
    # The pose is stored as ASKED — the limit is a property of the joint, applied when it is resolved,
    # not a rewrite of what the caller wanted.
    assert json.loads(_ent(client, eid)["components"]["figure"]["pose"]) == {
        "leftLowerArm": {"spread": 60.0}}


def test_a_pose_within_the_limits_reports_nothing(srv, client, tmp_path):
    eid = _place_figure(srv, client, tmp_path)
    r = client.post("/figure", json={"id": eid, "pose": {"leftUpperArm": {"aim": "up"}}}).json()
    assert r["ok"] is True and "limited" not in r


def test_an_unknown_bone_is_refused_and_names_what_is_available(srv, client, tmp_path):
    # A silent no-op would look identical to a working pose the user simply cannot see — the same
    # failure that made grab's modes unreachable (specs/dynamics.md §8b).
    eid = _place_figure(srv, client, tmp_path)
    r = client.post("/figure", json={"id": eid, "pose": {"tail": {"bend": 10}}}).json()
    assert r["ok"] is False
    assert "tail" in r["error"] and "leftUpperArm" in r["error"]


def test_an_unknown_rotation_names_the_three_that_exist(srv, client, tmp_path):
    eid = _place_figure(srv, client, tmp_path)
    r = client.post("/figure", json={"id": eid, "pose": {"head": {"roll": 10}}}).json()
    assert r["ok"] is False and "roll" in r["error"] and "spread" in r["error"]


def test_a_raw_euler_triple_is_no_longer_a_pose(srv, client, tmp_path):
    """The vocabulary it replaced. [0, 0, -70] flexed one figure's hip and threw another's leg out
    behind her, because it was read in the bone's own rest space — whatever the rigger chose."""
    eid = _place_figure(srv, client, tmp_path)
    r = client.post("/figure", json={"id": eid, "pose": {"head": [0, 0, -70]}}).json()
    assert r["ok"] is False and "bend" in r["error"]


def test_a_non_finite_angle_is_refused(srv, client, tmp_path):
    # Sent raw: json.dumps refuses inf, but json.loads accepts the bare literal. A non-finite rotation
    # blanks that branch of the scene graph and a persisted one comes back on every reload.
    eid = _place_figure(srv, client, tmp_path)
    r = client.post("/figure", content='{"id": "%s", "pose": {"head": {"bend": Infinity}}}' % eid,
                    headers={"Content-Type": "application/json"}).json()
    assert r["ok"] is False and "finite" in r["error"]


def test_a_malformed_rotation_is_refused(srv, client, tmp_path):
    eid = _place_figure(srv, client, tmp_path)
    for bad in ({"bend": "sideways"}, "sideways", 45, [0, 0, 0]):
        r = client.post("/figure", json={"id": eid, "pose": {"head": bad}}).json()
        assert r["ok"] is False, bad


def test_an_aim_is_stored_as_the_direction_it_was_asked_for(srv, client, tmp_path):
    """The point of aiming: the request survives as a destination. Two rigs whose arms rest 48 degrees
    apart need different rotations to satisfy it, and neither of those numbers belongs in world state."""
    eid = _place_figure(srv, client, tmp_path)
    r = client.post("/figure", json={"id": eid, "pose": {"leftUpperArm": {"aim": "up"}}}).json()
    assert r["ok"] is True
    assert json.loads(_ent(client, eid)["components"]["figure"]["pose"]) == {"leftUpperArm": {"aim": "up"}}


def test_an_aim_may_be_a_vector(srv, client, tmp_path):
    eid = _place_figure(srv, client, tmp_path)
    r = client.post("/figure", json={"id": eid, "pose": {"leftUpperArm": {"aim": [0, 1, 1]}}}).json()
    assert r["ok"] is True
    assert json.loads(_ent(client, eid)["components"]["figure"]["pose"])["leftUpperArm"]["aim"] == [0, 1, 1]


def test_an_unknown_direction_names_the_ones_that_exist(srv, client, tmp_path):
    eid = _place_figure(srv, client, tmp_path)
    r = client.post("/figure", json={"id": eid, "pose": {"leftUpperArm": {"aim": "skyward"}}}).json()
    assert r["ok"] is False and "skyward" in r["error"] and "up" in r["error"]


def test_aiming_the_trunk_is_refused_with_the_reason(srv, client, tmp_path):
    """`aim` points a bone along its LENGTH, so "head up" would be a no-op — the head already points up.
    A silent no-op is indistinguishable from a pose the user cannot see, so it fails loudly instead."""
    eid = _place_figure(srv, client, tmp_path)
    r = client.post("/figure", json={"id": eid, "pose": {"head": {"aim": "up"}}}).json()
    assert r["ok"] is False and "turn" in r["error"]


def test_an_aim_and_a_bend_on_one_bone_are_refused(srv, client, tmp_path):
    # Both set the swing. Silently preferring one would make the other vanish without saying so.
    eid = _place_figure(srv, client, tmp_path)
    r = client.post("/figure", json={"id": eid, "pose": {"leftUpperArm": {"aim": "up", "bend": 30}}}).json()
    assert r["ok"] is False and "swing" in r["error"]
    ok = client.post("/figure", json={"id": eid, "pose": {"leftUpperArm": {"aim": "up", "turn": 30}}}).json()
    assert ok["ok"] is True, "a twist is orthogonal to where the bone points, so it composes"


def test_an_aim_at_a_frame_that_predates_aiming_says_to_place_it_again(srv, client, tmp_path):
    eid = _place_figure(srv, client, tmp_path)
    meta = next(e for e in srv.store.doc["entities"] if e["id"] == eid)["meta"]
    for frame in meta["humanoid_axes"].values():
        for k in ("rest", "up", "forward", "out"):
            frame.pop(k, None)
    r = client.post("/figure", json={"id": eid, "pose": {"leftUpperArm": {"aim": "up"}}}).json()
    assert r["ok"] is False and "place it again" in r["error"]
    # ...and the relative rotations still work, because they were never the part that was missing.
    assert client.post("/figure", json={"id": eid,
                                        "pose": {"leftUpperArm": {"bend": 30}}}).json()["ok"] is True


# ---- a catalogued figure is only as good as the code that measured it ----------------------------
# A catalog row is a snapshot of what we UNDERSTOOD about a model, not of the model, and the
# understanding keeps changing: three figures in the dev library predate inference entirely and carry no
# map, and two carry maps today's validate() rejects. Placement re-measures anything stamped older than
# the current revision, so a fix reaches figures already in the library without re-importing the GLB.

def _skeleton_glb(doc=None):
    """A rigged GLB with a full humanoid skeleton and NO stated map, so inference has to do the work.
    Borrows the anatomically-ordered fixture the figures tests use rather than inventing a second one."""
    from test_figures import _skeleton
    doc = doc or _skeleton()[0]
    doc["nodes"].append({"mesh": 0, "skin": 0})
    doc["scenes"][0]["nodes"].append(len(doc["nodes"]) - 1)
    doc["meshes"] = [{"primitives": [{"attributes": {"POSITION": 0}}]}]
    doc["accessors"] = [{"min": [-0.6, -0.013, -0.17], "max": [0.6, 1.744, 0.23]}]
    body = json.dumps(doc).encode()
    body += b" " * (-len(body) % 4)
    return (b"glTF" + struct.pack("<II", 2, 12 + 8 + len(body))
            + struct.pack("<II", len(body), 0x4E4F534A) + body)


def _catalog_skeleton(client):
    r = client.post("/library/import", json={"items": [
        {"filename": "old.glb", "data_b64": base64.b64encode(_skeleton_glb()).decode(),
         "hints": {}}]}).json()
    assert r["results"][0]["ok"] is True, r
    return r["results"][0]["id"]


def test_a_fetched_model_is_examined_as_closely_as_an_imported_one(srv, client, tmp_path):
    """Three rigged characters sat in the dev catalog as PROPS — normalized to 1.8 m and unposable —
    because the Poly Pizza path recorded a triangle count and never looked at the skeleton. Two ingest
    paths that disagree about how hard they look at a file is now the same bug twice, so the look
    happens in the one write-through they share."""
    srv.resolver = FakeAssetResolver(record=ASSET_RECORD)
    (tmp_path / f"{ASSET_RECORD.hash}.glb").write_bytes(_skeleton_glb())   # the fetch lands real bytes
    r = client.post("/place_asset", json={"query": "a woman", "size_m": 2}).json()
    assert r["ok"] is True
    attrs = json.loads(srv.library.get(f"{ASSET_RECORD.hash}.glb")["attributes"])
    assert attrs["rigged"] is True, "a skeleton in the file must reach the catalog"
    assert attrs["humanoid"]["leftUpperArm"] == "l_upperarm"
    assert attrs["humanoid_axes"]["leftUpperArm"]["limits"]


def test_refresh_models_brings_the_whole_library_up_to_the_current_build(srv, client, tmp_path):
    """The batch form of what placement does one model at a time — for after a build that changes what
    extraction knows, so the library catches up at once rather than a figure at a time."""
    aid = _catalog_skeleton(client)
    srv.library.upsert(aid, attributes={"humanoid": {}, "humanoid_axes": {}, "rigged": None,
                                        "frame_rev": 0})
    out = client.post("/library/refresh-models", json={}).json()
    assert out["ok"] is True and out["checked"] >= 1
    assert [u["bones"] for u in out["updated"] if u["id"] == aid] == [21]
    assert json.loads(srv.library.get(aid)["attributes"])["frame_rev"] == srv.FRAME_REV
    # Idempotent: a second run finds nothing to do, because the stamp says so.
    assert client.post("/library/refresh-models", json={}).json()["updated"] == []
    assert client.post("/library/refresh-models", json={"force": True}).json()["updated"] == []


def test_a_figure_catalogued_before_inference_existed_gains_a_map_when_placed(srv, client, tmp_path):
    aid = _catalog_skeleton(client)
    srv.library.upsert(aid, attributes={"humanoid": {}, "humanoid_axes": {}, "frame_rev": 0})
    eid = client.post("/place_cached_asset", json={"id": aid}).json()["id"]
    meta = _ent(client, eid)["meta"]
    assert meta["humanoid"]["leftUpperArm"] == "l_upperarm"
    assert meta["humanoid_axes"]["leftUpperArm"]["rest"]
    # ...and written back, so the next placement does not reopen the file.
    assert json.loads(srv.library.get(aid)["attributes"])["frame_rev"] == srv.FRAME_REV


def test_a_stored_map_that_no_longer_validates_is_re_inferred(srv, client, tmp_path):
    """The measured case: two maps in the dev library were inferred before conversion rebuilt the deform
    hierarchy, and their forearms hang off the armature root — the zig-zag arm, cached. A map that fails
    today's validator is not worth keeping merely because it was written down."""
    aid = _catalog_skeleton(client)
    broken = dict(json.loads(srv.library.get(aid)["attributes"])["humanoid"])
    broken["leftLowerArm"] = "r_lowerarm"                      # the other arm: fails side AND chain
    srv.library.upsert(aid, attributes={"humanoid": broken, "frame_rev": 0})
    eid = client.post("/place_cached_asset", json={"id": aid}).json()["id"]
    assert _ent(client, eid)["meta"]["humanoid"]["leftLowerArm"] == "l_lowerarm"


def test_a_map_that_cannot_be_repaired_is_cleared_rather_than_kept(srv, client, tmp_path):
    # No map at all is an honest error message the director can relay. A plausible wrong one is a figure
    # whose elbow bends backwards three weeks later.
    aid = _catalog_figure(srv, client, tmp_path)      # rigged, but no real skeleton to infer from
    srv.library.upsert(aid, attributes={"humanoid": {"hips": "nope", "leftHand": "also_nope"},
                                        "humanoid_source": "inferred", "frame_rev": 0})
    eid = client.post("/place_cached_asset", json={"id": aid}).json()["id"]
    assert "humanoid" not in _ent(client, eid)["meta"]
    r = client.post("/figure", json={"id": eid, "pose": {"head": {"bend": 10}}}).json()
    assert r["ok"] is False and "humanoid" in r["error"]


def _strip_attr(srv, asset_id: str, *keys: str) -> None:
    """Remove attribute keys from a row directly, to stage a catalog written by an older build."""
    row = srv.library.get(asset_id)
    attrs = json.loads(row["attributes"] or "{}")
    for k in keys:
        attrs.pop(k, None)
    attrs["frame_rev"] = 1
    with srv.library._lock:
        srv.library._db.execute("UPDATE assets SET attributes = ? WHERE id = ?",
                                (json.dumps(attrs), asset_id))
        srv.library._db.commit()


def test_a_refresh_BACKFILLS_a_rig_signature_the_import_path_never_wrote(srv, client, tmp_path):
    """`rig_sig` is what makes a figure and a clip comparable without either naming the other, and it
    used to be written only by the import path. A model catalogued by any other route — or before the
    signature existed — kept `None` forever, and `_clip_rows_for` gates the compatible-clip query on it,
    so those figures could be offered no clip at all.

    Nine dev-library figures were in exactly that state, including the three phase 5 is meant to be
    tested on. Their signatures computed fine from the bytes; nothing ever put one in a row."""
    fig = _import_id(client, "girl.glb", _figure_glb())
    sig = json.loads(srv.library.get(fig)["attributes"])["rig_sig"]
    assert sig, "the import path writes it"

    # A row that predates the signature: the map is there, the fingerprint is not. Written straight to
    # the column, because `upsert` MERGES and skips None — which is the very reason a missing signature
    # could never be repaired by any normal write, and is half of the bug.
    _strip_attr(srv, fig, "rig_sig", "rig_sig_rev")
    assert not (json.loads(srv.library.get(fig)["attributes"]).get("rig_sig") or "")

    r = client.post("/library/refresh-models", json={}).json()
    assert r["ok"]
    assert json.loads(srv.library.get(fig)["attributes"])["rig_sig"] == sig


def test_a_signature_extraction_can_no_longer_justify_is_CLEARED(srv, client, tmp_path):
    """The other half, and the reason it is `""` rather than absent: the catalog MERGES attributes, so
    leaving the key off keeps whatever was there. A figure whose map is withdrawn but whose signature
    stands would be offered every clip on a rig she does not have."""
    # A MODEL with no skeleton — a prop. Extraction finds no map, so it can justify no signature.
    fig = _import_id(client, "prop.glb", _glb_bytes({
        "asset": {"version": "2.0"}, "scenes": [{"nodes": [0]}], "scene": 0,
        "nodes": [{"name": "Crate", "mesh": 0}],
        "meshes": [{"primitives": [{"attributes": {"POSITION": 0}}]}],
        "accessors": [{"componentType": 5126, "count": 3, "type": "VEC3",
                       "min": [0, 0, 0], "max": [1, 1, 1]}]}))
    srv.library.upsert(fig, attributes={"rig_sig": "deadbeef01"})
    assert json.loads(srv.library.get(fig)["attributes"])["rig_sig"] == "deadbeef01"
    client.post("/library/refresh-models", json={"force": True})
    assert (json.loads(srv.library.get(fig)["attributes"]).get("rig_sig") or "") == ""


def test_refresh_re_derives_the_CLIPS_signature_too_not_only_the_figures(srv, client, tmp_path):
    """A signature is a comparison between two rows, so backfilling one side is worse than neither.

    Measured the first time it happened: `RIG_SIG_REV` 1 -> 2 respelled every FIGURE's signature when the
    humanoid grew thirty finger bones, `refresh-models` walked the models and stopped there, and Alice
    stopped matching her OWN clip — the server read a mismatch and offered to retarget her onto herself,
    while every shipped-clip lookup keyed on the signature came back empty. A successful backfill that
    broke the catalog's playback.
    """
    clip = _import_id(client, "wave.glb", _clip_glb())
    sig = json.loads(srv.library.get(clip)["attributes"]).get("rig_sig")
    assert sig, "the import path writes it on a clip too"

    # A clip stamped by an OLDER definition of the signature: it has one, and it is the wrong one.
    srv.library.upsert(clip, attributes={"rig_sig": "0bsolete01", "rig_sig_rev": 0})
    client.post("/library/refresh-models", json={}).json()
    after = json.loads(srv.library.get(clip)["attributes"])
    assert after["rig_sig"] == sig, "the clip's signature was not re-derived"
    assert after["rig_sig_rev"] == srv.RIG_SIG_REV


def test_a_retargeted_clip_keeps_its_targets_signature_through_a_refresh(srv, client, tmp_path):
    """Its bytes are flat tracks that fingerprint to nothing; its signature is the rig it was made FOR. A
    re-derive would clear it and cut the clip off from that figure (the RIG_SIG_REV 4 dry run: eleven)."""
    clip = _import_id(client, "wave.glb", _clip_glb())
    srv.library.upsert(clip, attributes={"rig_sig": "target0001", "rig_sig_rev": 0, "retargeted_from": "src.glb"})
    client.post("/library/refresh-models", json={"force": True})
    after = json.loads(srv.library.get(clip)["attributes"])
    assert after["rig_sig"] == "target0001" and after["rig_sig_rev"] == 0


def test_a_clip_already_stamped_CURRENT_is_not_re_derived(srv, client, tmp_path):
    """The ordinary run walks every clip in the catalog — 539 of them here — so it has to be a lookup
    and not a parse. Guarded by the revision, the same way the model side is."""
    clip = _import_id(client, "wave.glb", _clip_glb())
    before = json.loads(srv.library.get(clip)["attributes"])
    assert before["rig_sig_rev"] == srv.RIG_SIG_REV
    r = client.post("/library/refresh-models", json={}).json()
    assert r["clips_respelled"] == 0, "nothing was stale, so nothing should have been rewritten"
    assert r["clips_checked"] >= 1


def test_the_derived_attributes_and_the_frame_revision_move_together(srv, client, tmp_path):
    """A tripwire, and it has already caught one live miss.

    `humanoid_follows` was added to what extraction produces WITHOUT bumping FRAME_REV, so every row in
    the library was already stamped current, refresh-models found nothing to do, and the fix reached
    nobody — while the code, the tests and the renders all said it worked. If you change either of these
    literals, change the other: a new derived field is exactly the case the stamp exists for."""
    assert srv.FRAME_REV == 21
    assert srv._DERIVED_MODEL_ATTRS == (
        "bbox_min", "bbox_max", "rigged", "height_m", "joints", "clips", "morph_targets",
        "morph_names", "expression_scheme", "facial_morphs", "expression_rev",
        "humanoid", "humanoid_source", "humanoid_axes", "humanoid_follows", "spring_bones", "tris", "parts", "parts_rev", "parts_unclassified", "rig_sig", "rig_sig_rev",
        "hand_joints", "hand_side", "hand_rev", "hand_wearable", "hand_problems",
        "hand_materials", "hand_images")


def test_a_bone_that_rides_its_limb_reaches_the_entity(srv, client, tmp_path):
    """The whole path: extraction finds the stray bone, the catalog keeps it, placement puts it on the
    entity, and the component hands it to the client. Every link was right except the version stamp."""
    # A NAMED rig, because that is the real shape: the two characters this came from are recognised by
    # convention, and their feet hang off the root. Shape inference cannot map a leg whose foot has been
    # taken out of it at all, so a nameless fixture would prove nothing.
    from test_figures import _named_skeleton
    from test_figures import _detach
    doc, idx = _named_skeleton("dot-side", arms_down=False)
    named = {n["name"]: i for i, n in enumerate(doc["nodes"]) if n.get("name")}
    # The IK foot: off the leg and onto the armature ROOT, above everything the map holds.
    _detach(doc, {"hips": named["Hips"], "Foot.L": named["Foot.L"], "LowerLeg.L": named["LowerLeg.L"]},
            bone="Foot.L", off="LowerLeg.L")
    r = client.post("/library/import", json={"items": [
        {"filename": "ik.glb", "data_b64": base64.b64encode(_skeleton_glb(doc)).decode(),
         "hints": {}}]}).json()
    aid = r["results"][0]["id"]
    attrs = json.loads(srv.library.get(aid)["attributes"])
    assert attrs["humanoid_source"] == "convention:dot-side"
    assert attrs["humanoid_follows"] == {"Foot.L": "LowerLeg.L"}
    eid = client.post("/place_cached_asset", json={"id": aid}).json()["id"]
    ent = _ent(client, eid)
    assert ent["meta"]["humanoid_follows"] == {"Foot.L": "LowerLeg.L"}
    client.post("/figure", json={"id": eid, "pose": {"leftLowerLeg": {"bend": 45}}})
    assert json.loads(_ent(client, eid)["components"]["figure"]["follows"]) == {"Foot.L": "LowerLeg.L"}


def test_a_frame_at_the_current_revision_is_trusted_without_reopening_the_file(srv, client, tmp_path):
    # The stamp is what keeps placement from re-parsing a 37 MB GLB every time. Were it ignored, the
    # sentinel below would be silently replaced by a real inference.
    aid = _catalog_skeleton(client)
    srv.library.upsert(aid, attributes={"humanoid": {"hips": "sentinel"}, "frame_rev": srv.FRAME_REV})
    eid = client.post("/place_cached_asset", json={"id": aid}).json()["id"]
    assert _ent(client, eid)["meta"]["humanoid"] == {"hips": "sentinel"}


def test_a_figure_with_no_measurable_frame_says_so(srv, client, tmp_path):
    """A rig whose joints are all at one point has no directions to rotate about. Refusing beats posing
    it about a made-up axis, which is unverifiable and looks like a working pose that does nothing."""
    eid = _place_figure(srv, client, tmp_path)
    next(e for e in srv.store.doc["entities"] if e["id"] == eid)["meta"].pop("humanoid_axes")
    r = client.post("/figure", json={"id": eid, "pose": {"head": {"bend": 10}}}).json()
    assert r["ok"] is False and "anatomical frame" in r["error"]


def test_posing_a_non_figure_is_refused(srv, client, tmp_path):
    srv.resolver = FakeAssetResolver(record=ASSET_RECORD)
    client.post("/place_asset", json={"query": "oak tree", "size_m": 2})
    prop = next(e["id"] for e in _entities(client) if e["id"].startswith("ent_asset"))
    r = client.post("/figure", json={"id": prop, "pose": {"head": {"bend": 10}}}).json()
    assert r["ok"] is False and "not a rigged figure" in r["error"]


def test_figure_is_owner_gated(srv, client, tmp_path):
    assert "/figure" in srv._OWNER_ONLY_PATHS
    eid = _place_figure(srv, client, tmp_path)
    r = client.post("/figure", json={"id": eid, "pose": {"head": {"bend": 10}}},
                    headers={"X-Conjure-User": "someone-else"})
    assert r.status_code == 403


# --- rooms as a first-class unit -------------------------------------------------------------------
# The client segments a capture into rooms (SpaceSnap.segmentRooms); the server decides which of the
# space's PERSISTENT rooms each group is (conjure/rooms.py) and records it. These cover the wiring —
# `tests/test_rooms.py` covers the resolution rule itself.

def _two_room_capture(rooms=True):
    surfaces = [
        {"id": "real_floor_1", "semantic": "floor", "position": [0, 0, 0], "extent": [4, 4]},
        {"id": "real_wall_2", "semantic": "wall", "position": [2, 1.2, 0], "extent": [4, 2.4]},
        {"id": "real_floor_3", "semantic": "floor", "position": [4.3, 0, 0], "extent": [4, 4]},
        {"id": "real_wall_4", "semantic": "wall", "position": [2.3, 1.2, 0], "extent": [4, 2.4]},
        {"id": "real_door_5", "semantic": "door", "position": [2, 1, 0], "extent": [0.9, 2],
         "hostWall": "real_wall_2"},
    ]
    body = {"client_id": "h1", "surfaces": surfaces}
    if rooms:
        body["rooms"] = [
            {"floor": "real_floor_1", "ceiling": None, "ids": ["real_floor_1", "real_wall_2", "real_door_5"]},
            {"floor": "real_floor_3", "ceiling": None, "ids": ["real_floor_3", "real_wall_4"]},
        ]
        body["links"] = [{"door": "real_door_5", "a": "real_floor_1", "b": "real_floor_3"}]
    return body


def test_a_capture_with_rooms_labels_every_surface_and_records_the_rooms(srv, client):
    assert client.post("/space/capture", json=_two_room_capture()).json()["ok"] is True
    ents = {e["id"]: e for e in _entities(client)}
    assert ents["real_floor_1"]["meta"]["room"] == "room_1"
    assert ents["real_wall_2"]["meta"]["room"] == "room_1"
    assert ents["real_floor_3"]["meta"]["room"] == "room_2"
    rooms = client.get("/world").json()["environment"]["rooms"]
    assert rooms["room_1"]["n"] == 1 and rooms["room_1"]["floor"] == "real_floor_1"
    assert "name" not in rooms["room_1"], "the default display name is derived, never stored"


def test_rooms_are_minted_only_for_floors_the_seed_has_and_phantoms_are_dropped(srv, client):
    """Entering AR, the first capture is held (no surfaces reach the seed) but still carries a segmentation
    of PROVISIONAL floors. That minted room_1–3 in every space and numbered the real rooms from 4."""
    held = {"client_id": "h1", "surfaces": [], "rooms": [
        {"floor": "real_floor_90", "ceiling": None, "ids": ["real_floor_90", "real_wall_91"]}]}
    client.post("/space/capture", json=held)
    assert not client.get("/world").json()["environment"].get("rooms"), "no room for a floor the seed lacks"
    client.post("/space/capture", json=_two_room_capture())
    rooms = client.get("/world").json()["environment"]["rooms"]
    assert sorted(rooms) == ["room_1", "room_2"], "the real rooms are numbered from one"

    # A space already carrying a phantom (written before this fix) loses it on the next capture.
    client.post("/patch", json={"origin": "test", "ops": [
        {"op": "env", "set": {"rooms.room_7": {"n": 7, "floor": "real_floor_14"}}}]})
    client.post("/space/capture", json=_two_room_capture())
    rooms = client.get("/world").json()["environment"]["rooms"]
    assert "room_7" not in rooms and sorted(rooms) == ["room_1", "room_2"]


def test_a_door_records_the_room_it_leads_to(srv, client):
    client.post("/space/capture", json=_two_room_capture())
    ents = {e["id"]: e for e in _entities(client)}
    assert ents["real_door_5"]["meta"]["leads_to"] == "room_2", \
        "the link names the far side by FLOOR id; the room id is resolved server-side"


def test_a_capture_without_rooms_leaves_existing_labels_alone(srv, client):
    """A client that sends no segmentation is saying nothing about rooms, not saying there are none.
    Older clients exist, and a capture from one must not strip the labels — or the names they anchor."""
    client.post("/space/capture", json=_two_room_capture())
    client.post("/space/capture", json=_two_room_capture(rooms=False))
    ents = {e["id"]: e for e in _entities(client)}
    assert ents["real_floor_1"]["meta"]["room"] == "room_1"
    assert client.get("/world").json()["environment"]["rooms"]["room_1"]["n"] == 1


def test_a_room_name_survives_a_recapture_and_is_not_per_world(srv, client):
    """The name is a fact about the PLACE, so it lives on the space and every world sees the same one.
    That is the same reasoning that keeps `boundary` out of spacePresentation."""
    client.post("/space/capture", json=_two_room_capture())
    client.post("/patch", json={"origin": "test", "ops": [
        {"op": "env", "set": {"rooms.room_1.name": "kitchen"}}]})
    client.post("/space/capture", json=_two_room_capture())          # a later capture must not clobber it
    rooms = client.get("/world").json()["environment"]["rooms"]
    assert rooms["room_1"]["name"] == "kitchen"
    assert rooms["room_1"]["floor"] == "real_floor_1"


def test_the_room_record_lives_on_the_space_not_the_world(srv, client):
    """`rooms` rides the same path as `boundary`: composed in from the space, stripped on save. A room
    name is a fact about the physical place, so the same kitchen cannot be "kitchen" in one world and
    "room #2" in another — which is exactly why `boundary` is a sibling of `spacePresentation` rather
    than a member of it."""
    from conjure import server as S
    rec = {"room_1": {"n": 1, "name": "kitchen", "floor": "real_floor_1"}}
    live = {"entities": [], "environment": {"rooms": rec, "spacePresentation": {}}}
    assert "rooms" not in S._decompose(live, {"surfaces": [], "boundary": None}).get("environment", {}), \
        "never persisted per-world"
    composed = S._compose({"entities": [], "environment": {}},
                          {"surfaces": [], "boundary": None, "rooms": rec})
    assert composed["environment"]["rooms"]["room_1"]["name"] == "kitchen", "loaned back on load"


def test_a_room_is_a_surface_target_everywhere_at_once(srv, client):
    """`_real_surface_match` is the single chokepoint both `_surface_targets` and `_resolve_op_ids` go
    through, so making it understand rooms makes every surface tool understand them."""
    client.post("/space/capture", json=_two_room_capture())
    r = client.post("/style_surface", json={"target": "room 1", "color": "blue"}).json()
    assert r["ok"] is True and r["count"] == 3, "the whole room, and only that room"
    ents = {e["id"]: e for e in _entities(client)}
    assert ents["real_floor_1"]["components"]["material"]["color"] == "blue"
    assert ents["real_floor_3"]["components"]["material"]["color"] != "blue"


def test_a_named_room_is_targetable_by_its_name(srv, client):
    client.post("/space/capture", json=_two_room_capture())
    assert client.post("/room/name", json={"room": "room 2", "name": "kitchen"}).json()["ok"] is True
    r = client.post("/style_surface", json={"target": "kitchen", "color": "red"}).json()
    assert r["count"] == 2
    ents = {e["id"]: e for e in _entities(client)}
    assert ents["real_floor_3"]["components"]["material"]["color"] == "red"


def test_a_semantic_always_beats_a_room_name(srv, client):
    """A room called "wall" must not stop `wall` meaning every wall. The room test runs last, and
    name_room refuses the reserved words as well — belt and braces, because a target that silently
    resolves to the wrong set is the worst outcome available here."""
    client.post("/space/capture", json=_two_room_capture())
    out = client.post("/room/name", json={"room": "room 1", "name": "wall"}).json()
    assert out["ok"] is False and "means something" in out["error"]


def test_naming_a_room_clears_back_to_the_derived_default(srv, client):
    client.post("/space/capture", json=_two_room_capture())
    client.post("/room/name", json={"room": "room 1", "name": "kitchen"})
    out = client.post("/room/name", json={"room": "kitchen", "name": ""}).json()
    assert out["ok"] is True and out["name"] == "room #1", "derived, so there is no stale copy to clear"
    rooms = client.get("/world").json()["environment"]["rooms"]
    assert not rooms["room_1"].get("name")


def _tree(client, path):
    return client.post("/admin/tree", json={"path": path}).json()


def _show(client, path):
    out = client.post("/admin/show", json={"path": path}).json()
    return out, dict(out.get("fields") or [])


def test_a_space_lists_its_rooms_and_a_room_shows_what_is_in_it(srv, client):
    """`dir <space>` lists the rooms; `show <room>` says what it is made of and where its doors go. The
    rooms used to be reachable only through `ctl` and the director (2026-11-06)."""
    from conjure import server as S
    client.post("/space/capture", json=_two_room_capture())
    base = f"/{S.active_space_owner}/spaces/{S.active_space}"
    t = _tree(client, base)
    assert t["ok"] and t["kind"] == "space"
    rows = {r["label"]: r for r in t["children"]}
    assert set(rows) == {"room #1", "room #2"}
    assert rows["room #1"]["cells"][0] == "3 surfaces" and rows["room #1"]["ref"] == "room_1"

    for ref in ("room_2", "room 2", "room #2", "2"):              # every way a person writes it
        assert _show(client, f"{base}/{ref}")[1]["id"] == "room_2", ref
    out, f = _show(client, f"{base}/room 1")
    assert out["kind"] == "room" and out["display"].endswith("/room #1")
    assert f["surfaces"] == "3" and f["  door"] == "1: #5" and f["  wall"] == "1: #2"
    assert f["doors & windows"] == "door #5 → room #2"
    assert "no room" in client.post("/admin/show", json={"path": f"{base}/attic"}).json()["error"]


def test_a_room_is_renamed_from_the_shell_path_and_answers_to_its_name(srv, client):
    from conjure import server as S
    client.post("/space/capture", json=_two_room_capture())
    owner, sid = S.active_space_owner, S.active_space
    out = client.post("/room/name", json={"owner": owner, "space": sid, "room": "room_2", "name": "kitchen"}).json()
    assert out["ok"] and out["was"] == "room #2" and out["name"] == "kitchen"
    assert {r["label"] for r in _tree(client, f"/{owner}/spaces/{sid}")["children"]} == {"room #1", "kitchen"}
    out, f = _show(client, f"/{owner}/spaces/{sid}/kitchen")
    assert f["id"] == "room_2" and f["number"] == "#2" and out["display"].endswith("/kitchen")
    assert client.post("/admin/delete", json={"path": f"/{owner}/spaces/{sid}/kitchen"}).json()["ok"] is False


def test_a_room_in_a_space_that_is_not_live_is_listed_and_renamed_on_disk(srv, client):
    """`rename` reaches every space you own; only the active one has a world to patch."""
    from conjure import server as S
    owner = S.active_space_owner or "daniel"
    S.spaces.save(owner, "cabin", {"owner": owner, "name": "cabin", "public": True,
                                   "rooms": {"room_1": {"n": 1, "floor": "f1"}, "room_2": {"n": 2, "floor": "f9"}},
                                   "surfaces": [{"id": "f1", "meta": {"real": True, "semantic": "floor",
                                                                      "friendly_id": 1, "room": "room_1"}}]})
    t = _tree(client, f"/{owner}/spaces/cabin")
    labels = [r["label"] for r in t["children"]]
    assert labels[0] == "room #1" and "1 empty room record" in labels[1], "a leftover record is a note, not a room"
    out = client.post("/room/name", json={"owner": owner, "space": "cabin", "room": "1", "name": "loft"}).json()
    assert out["ok"] and out["name"] == "loft"
    assert S.spaces.load(owner, "cabin")["rooms"]["room_1"]["name"] == "loft"
    assert _show(client, f"/{owner}/spaces/cabin/loft")[1]["standing here"].startswith("—")
    other = client.post("/room/name", json={"scope": "mallory/agents/builder", "owner": owner, "space": "cabin",
                                            "room": "loft", "name": "x"}).json()
    assert other["ok"] is False and "owns this space" in other["error"]


def test_a_bare_number_is_a_room_only_in_a_path():
    """In a path under a space nothing else is numbered, so `5` is room #5. As a director target `4`
    already means surface #4, and also matching every surface in room 4 would restyle a whole room."""
    from conjure.rooms import room_id_for
    rooms = {"room_4": {"n": 4}, "room_5": {"n": 5, "name": "Kitchen"}}
    assert room_id_for(rooms, "4", bare_number=True) == "room_4"
    assert room_id_for(rooms, "4") is None
    assert room_id_for(rooms, "room #4") == "room_4" and room_id_for(rooms, "kitchen") == "room_5"


def test_two_rooms_cannot_share_a_name(srv, client):
    client.post("/space/capture", json=_two_room_capture())
    client.post("/room/name", json={"room": "room 1", "name": "kitchen"})
    out = client.post("/room/name", json={"room": "room 2", "name": "Kitchen"}).json()
    assert out["ok"] is False, "case-insensitively, since the user says it rather than types it"


def test_whereami_maps_the_floor_you_are_over_to_a_room(srv, client):
    """The AR client reports the FLOOR it is standing over, never a room id — it has no way to know which
    persistent room that is. Live occupancy, so it is its own endpoint rather than a key on /world, which
    returns the stored document verbatim."""
    from conjure import server as S
    client.post("/space/capture", json=_two_room_capture())
    S.standing["daniel"] = "real_floor_3"
    try:
        out = client.get("/room/whereami", params={"user": "daniel"}).json()
        assert out["standing"]["daniel"] == "room_2"
        assert out["you"] == "room_2"
    finally:
        S.standing.pop("daniel", None)


def test_a_user_who_is_not_standing_anywhere_is_reported_as_such(srv, client):
    """A CLI, voice or desktop connection is not in a room, and saying so is the honest answer — the
    alternative is the director confidently naming a room the user is not in."""
    client.post("/space/capture", json=_two_room_capture())
    out = client.get("/room/whereami", params={"user": "nobody"}).json()
    assert out["you"] is None and out["standing"] == {}


def test_the_room_you_stand_in_is_forgotten_when_no_floor_answers_or_you_leave(srv, client):
    """Three rooms all answered "room 5" (2026-11-06): the entry was written when the headset named a
    floor and never cleared — not by a spot with no floor under it, not by leaving AR, not by leaving."""
    import time

    from conjure import server as S
    client.post("/space/capture", json=_two_room_capture())
    pose = {"p": [0, 1.6, 0], "q": [0, 0, 0, 1]}
    you = lambda: client.get("/room/whereami", params={"user": "daniel"}).json()["you"]

    def send(ws, msg, expect):
        ws.send_json(msg)
        for _ in range(100):                                  # the socket is read off this thread
            if you() == expect:
                return
            time.sleep(0.01)

    with client.websocket_connect("/ws?user=daniel") as ws:
        ws.receive_json()
        send(ws, {"type": "presence", "pose": pose, "floor": "real_floor_3"}, "room_2")
        assert you() == "room_2"
        send(ws, {"type": "presence", "pose": pose, "floor": None}, None)
        assert you() is None, "over no floor it knows is an answer, not 'keep the last one'"
        send(ws, {"type": "presence", "pose": pose, "floor": "real_floor_3"}, "room_2")
        send(ws, {"type": "release"}, None)
        assert you() is None, "out of AR is in no room"
        send(ws, {"type": "presence", "pose": pose, "floor": "real_floor_3"}, "room_2")
        assert you() == "room_2"
    for _ in range(100):
        if "daniel" not in S.standing:
            break
        time.sleep(0.01)
    assert "daniel" not in S.standing, "gone is in no room"


def test_show_surface_resolves_the_full_target_vocabulary(srv, client):
    """Visibility used to match targets in the MCP layer, with a weaker vocabulary than every other
    surface tool. Through the endpoint it gets the same one: friendly ids, semantics, rooms."""
    client.post("/space/capture", json=_two_room_capture())
    ents = {e["id"]: e for e in _entities(client)}
    fid = ents["real_wall_2"]["meta"]["friendly_id"]
    r = client.post("/show_surface", json={"target": str(fid), "visible": False}).json()
    assert r["ok"] is True and r["count"] == 1, "the friendly id picks one surface"
    r = client.post("/show_surface", json={"target": "room 2", "visible": False}).json()
    assert r["count"] == 2, "and a room picks that room"


def test_the_room_filter_composes_with_the_target(srv, client):
    """"The kitchen walls" is what neither can say alone: a room as a bare target takes the whole room,
    a semantic takes it across the whole space."""
    client.post("/space/capture", json=_two_room_capture())
    client.post("/room/name", json={"room": "room 1", "name": "kitchen"})
    both = client.post("/style_surface", json={"target": "wall", "color": "grey"}).json()
    assert both["count"] == 2, "the semantic alone spans the space"
    one = client.post("/style_surface", json={"target": "wall", "color": "blue", "room": "kitchen"}).json()
    assert one["count"] == 1, "narrowed to the room"
    ents = {e["id"]: e for e in _entities(client)}
    assert ents["real_wall_2"]["components"]["material"]["color"] == "blue"
    assert ents["real_wall_4"]["components"]["material"]["color"] == "grey"


def test_an_unknown_room_filter_matches_NOTHING_rather_than_everything(srv, client):
    """The one failure mode that repaints surfaces the user never mentioned. A scoped edit whose scope
    does not resolve must not silently widen to the whole space."""
    client.post("/space/capture", json=_two_room_capture())
    out = client.post("/style_surface", json={"target": "all", "color": "red", "room": "attic"}).json()
    assert out["ok"] is False, "refused, not applied space-wide"
    # And it must blame the SCOPE, not the target. On device the message read "no real surface matches
    # 'all'", which points the reader at the one half of the request that was fine.
    assert "attic" in out["error"] and "all" not in out["error"], out["error"]
    ents = {e["id"]: e for e in _entities(client)}
    assert ents["real_wall_2"]["components"]["material"].get("color") != "red"


def test_admin_listing_filters_by_kind_and_by_relation(srv, tmp_path):
    """A capture puts a figure, sixty clips and thirty audio files in one namespace location. Being
    able to ask "her clips" and "what voices this" is how the linking gets checked at all — a flat
    list is how a wrong link stays invisible."""
    lib = srv.library
    lib.upsert("fig.glb", kind="model", label="jane_export", scope=srv.active_scope, source="cache://")
    lib.upsert("c1.glb", kind="animation", label="1_idle", scope=srv.active_scope, source="cache://")
    lib.upsert("c2.glb", kind="animation", label="2_idle", scope=srv.active_scope, source="cache://")
    lib.upsert("v.mp3", kind="audio", label="1-2_idle", scope=srv.active_scope, source="cache://")
    lib.add_relation("fig.glb", "c1.glb", "shipped_with")
    lib.add_relation("c1.glb", "v.mp3", "voiced_by")
    lib.add_relation("c2.glb", "v.mp3", "voiced_by")

    # Rows are built the way the namespace builds them, NOT hand-written. The first version of this
    # test invented `{"type": ...}` and passed against a filter that read the same invented key — while
    # `dir --kind animation` returned nothing at all, because a real row is
    # `{label, kind: "asset", ref, cells: [asset_kind, vis]}` and `type` is a COLUMN HEADING.
    from conjure import namespace
    rows = srv._filter_rows(
        [namespace.node("1_idle", "asset", "animation", "public", ref="c1.glb"),
         namespace.node("jane_export", "asset", "model", "public", ref="fig.glb")],
        srv.AdminPath(path="/", kind="animation"))
    assert [r["ref"] for r in rows] == ["c1.glb"], "kind narrows to one asset type"
    assert srv._row_asset_kind(rows[0]) == "animation"
    assert "type" not in rows[0], "the guess that made this pass while the feature was broken"

    # A relation reads from either end: the figure's authored clips, and the clips one file voices.
    assert srv._related_ids("fig.glb", "shipped_with") == {"c1.glb"}
    assert srv._related_ids("v.mp3", "voiced_by") == {"c1.glb", "c2.glb"}, \
        "one audio file, two clips — inbound"
    assert srv._related_ids("c1.glb", None) == {"fig.glb", "v.mp3"}, "every edge when no type is given"


def test_an_mp3_is_served_as_AUDIO_not_as_octet_stream(srv, client, tmp_path):
    """A media element is far stricter about Content-Type than an <img>, and the fallback is
    `application/octet-stream`, which Chromium refuses to decode on an <audio>. 226 of the live
    cache's files are `.mp3`, so the missing table entry silently muted every clip's voice — and it
    would have looked like the playback component being broken.

    Range matters as much as the type: seeking the voice to the shared-clock offset is what keeps it
    with the body, and `currentTime` on a source with no range support does nothing."""
    (tmp_path / "v.mp3").write_bytes(b"\xff\xfb" + b"\x00" * 4096)
    r = client.get("/assets/v.mp3")
    assert r.status_code == 200 and r.headers["content-type"] == "audio/mpeg"
    assert r.headers.get("accept-ranges") == "bytes"
    part = client.get("/assets/v.mp3", headers={"Range": "bytes=100-199"})
    assert part.status_code == 206 and len(part.content) == 100, "seekable, or the sync is decorative"


def test_show_reports_an_assets_ATTRIBUTES_and_LINKS(srv):
    """`show` returned nine columns and neither. `rig_sig`, `duration_s`, `clip_kind` and `parts` —
    the facts that decide which of six near-identical assets you want — were reachable only by
    querying SQL by hand, and an asset's links were not reachable at all."""
    lib = srv.library
    lib.upsert("fig.glb", kind="model", label="jane", scope=srv.active_scope, source="cache://",
               attributes={"rig_sig": "85e41f9b8e", "rigged": True, "tris": 110870,
                           "parts": {"a": "body", "b": "hair"}, "clips": []})
    lib.upsert("c1.glb", kind="animation", label="1_idle", scope=srv.active_scope, source="cache://")
    lib.upsert("set:j", kind="set", label="jane-set", scope=srv.active_scope, source="cache://")
    lib.add_relation("fig.glb", "c1.glb", "shipped_with")
    lib.add_relation("fig.glb", "set:j", "part_of")

    from conjure import namespace
    fields = dict((k.strip(), v) for k, v in
                  namespace.fields(namespace.resolve(
                      f"/{srv.DEFAULT_USER}/agents/builder/assets/fig.glb")))
    assert fields["rig_sig"] == "85e41f9b8e"
    assert fields["rigged"] == "yes", "a bool reads as a word, not as True"
    assert fields["parts"].startswith("{2 keys}"), "a nested value is summarised, never dumped"
    assert fields["clips"] == "—", "an empty list is a dash, not a blank"
    assert fields["links"] == "2 edges"
    assert "1_idle" in fields["→ shipped_with"] and "animation" in fields["→ shipped_with"]
    assert "jane-set" in fields["→ part_of"]


def test_show_marks_which_WAY_each_link_points(srv):
    """The arrow is the whole point: `← part_of` on a set means things belong to it, `→ part_of` on a
    figure means it belongs to something."""
    lib = srv.library
    lib.upsert("fig.glb", kind="model", label="jane", scope=srv.active_scope, source="cache://")
    lib.upsert("set:j", kind="set", label="jane-set", scope=srv.active_scope, source="cache://")
    lib.add_relation("fig.glb", "set:j", "part_of")
    from conjure import namespace
    base = f"/{srv.DEFAULT_USER}/agents/builder/assets"
    fig = dict((k.strip(), v) for k, v in namespace.fields(namespace.resolve(f"{base}/fig.glb")))
    st = dict((k.strip(), v) for k, v in namespace.fields(namespace.resolve(f"{base}/set:j")))
    assert "→ part_of" in fig and "← part_of" not in fig, "she belongs to it"
    assert "← part_of" in st and "→ part_of" not in st, "it holds her"


def test_a_relation_can_be_pinned_to_ONE_direction(srv):
    """Both directions is the right default — a figure's clips and the clips one audio voices are the
    same question from opposite ends — but it cannot answer "the set this belongs to" separately from
    "the parts of this set", and `part_of` fans IN 107 where it fans out 15."""
    lib = srv.library
    lib.upsert("fig.glb", kind="model", label="jane", scope=srv.active_scope, source="cache://")
    lib.upsert("c1.glb", kind="animation", label="1_idle", scope=srv.active_scope, source="cache://")
    lib.upsert("set:j", kind="set", label="jane-set", scope=srv.active_scope, source="cache://")
    lib.add_relation("fig.glb", "c1.glb", "shipped_with")     # jane -> her clip   (out, from jane)
    lib.add_relation("fig.glb", "set:j", "part_of")           # jane -> her set    (out, from jane)

    assert srv._related_ids("fig.glb", None) == {"c1.glb", "set:j"}, "both edges, either direction"
    assert srv._related_ids("fig.glb", None, "out") == {"c1.glb", "set:j"}
    assert srv._related_ids("fig.glb", None, "in") == set(), "nothing points AT her"
    assert srv._related_ids("set:j", "part_of", "in") == {"fig.glb"}, "what belongs to the set"
    assert srv._related_ids("set:j", "part_of", "out") == set(), "the set belongs to nothing"


def test_rel_without_with_adds_a_COLUMN_instead_of_filtering(srv):
    """`--rel` used to be meaningless without `--with`: you could filter a listing by a relation and
    never see one, so checking a link meant `show`-ing assets one at a time."""
    lib = srv.library
    lib.upsert("c1.glb", kind="animation", label="1_idle", scope=srv.active_scope, source="cache://")
    lib.upsert("c2.glb", kind="animation", label="2_idle", scope=srv.active_scope, source="cache://")
    lib.upsert("v.mp3", kind="audio", label="1_idle", scope=srv.active_scope, source="cache://")
    lib.add_relation("c1.glb", "v.mp3", "voiced_by")

    from conjure import namespace
    rows = [namespace.node("1_idle", "asset", "animation", "public", ref="c1.glb"),
            namespace.node("2_idle", "asset", "animation", "public", ref="c2.glb")]
    srv._relation_cells(rows, "voiced_by", None)
    assert rows[0]["cells"][-1] == "→ 1_idle", "the link, not just a filter that hid the others"
    assert rows[1]["cells"][-1] == "—", "no link is a dash, not a blank"


def test_a_relation_cell_counts_rather_than_listing_a_long_fan_out(srv):
    """A figure has 21 clips and a set has 107 parts. A cell that lists them destroys the alignment
    the columns exist for."""
    lib = srv.library
    lib.upsert("fig.glb", kind="model", label="jane", scope=srv.active_scope, source="cache://")
    for i in range(5):
        lib.upsert(f"c{i}.glb", kind="animation", label=f"{i}_idle", scope=srv.active_scope,
                   source="cache://")
        lib.add_relation("fig.glb", f"c{i}.glb", "shipped_with")
    from conjure import namespace
    rows = [namespace.node("jane", "asset", "model", "public", ref="fig.glb")]
    srv._relation_cells(rows, "shipped_with", "out")
    cell = rows[0]["cells"][-1]
    assert cell.endswith("+3") and cell.count("→") == 2, f"two names then a count, got {cell!r}"


def test_a_listing_can_lift_its_own_cap(srv):
    """200 rows is a page size, not a limit on what exists — and before `--all` there was no way past
    it at all. 0 means every row; the marker only appears when something was actually cut."""
    lib = srv.library
    for i in range(260):
        lib.upsert(f"a{i}.png", kind="image", label=f"a{i}", scope=srv.active_scope, source="cache://")
    from conjure import namespace
    P = f"/{srv.DEFAULT_USER}/agents/builder/assets"

    def rows(**kw):
        req = srv.AdminPath(path=P, **kw)
        got = namespace.children(namespace.resolve(P), limit=srv._fetch_width(req))
        cap = srv._row_cap(req)
        return namespace.cap_rows(got, cap) if cap else got

    assert len(rows()) == 201, "200 plus the marker that says there are more"
    assert rows()[-1]["kind"] == "note"
    assert len(rows(limit=0)) == 260, "--all is every row"
    assert rows(limit=0)[-1]["kind"] == "asset", "and no marker, because nothing was cut"
    assert len(rows(limit=50)) == 51


def test_a_GLOB_searches_everything_even_when_the_listing_is_capped(srv):
    """`dir *idle*` matched 32 of the 183 it should have, on the live catalog, and said nothing —
    the truncation happened in the CANDIDATE set, so no "more than 200" marker could ever appear and
    the answer looked complete. A glob is a search; a search that reads the first page is not one."""
    lib = srv.library
    for i in range(260):
        lib.upsert(f"pad{i}.png", kind="image", label=f"pad{i}", scope=srv.active_scope,
                   source="cache://")
    for i in range(5):
        lib.upsert(f"zzz{i}.glb", kind="animation", label=f"zzz{i}_idle", scope=srv.active_scope,
                   source="cache://")
    from conjure import namespace
    P = f"/{srv.DEFAULT_USER}/agents/builder/assets"
    # A narrow candidate window misses matches, whatever the row order happens to be — which is the
    # bug, kept as the contrast. `admin_match` now always passes a wide one.
    assert len(namespace.match(f"{P}/*_idle", limit=2)) < 5
    assert len(namespace.match(f"{P}/*_idle", limit=10_000)) == 5
    assert srv._fetch_width(srv.AdminPath(path=P)) == 200, "a plain listing still pages"


def test_a_filter_runs_over_EVERY_asset_not_the_first_page(srv):
    """The 200-row cap used to be applied inside the row builder, so a filter narrowed an arbitrary
    first page: measured on the live catalog, `--kind animation` showed 98 of 364 and
    `--with jane_export` found NONE of her 21 clips because they sat past the cut. A filter that
    silently narrows its own input is worse than no filter."""
    lib = srv.library
    lib.upsert("fig.glb", kind="model", label="jane", scope=srv.active_scope, source="cache://")
    for i in range(260):                                   # more than the 200-row listing cap
        lib.upsert(f"pad{i}.png", kind="image", label=f"pad{i}", scope=srv.active_scope,
                   source="cache://")
    lib.upsert("late.glb", kind="animation", label="9_idle", scope=srv.active_scope, source="cache://")
    lib.add_relation("fig.glb", "late.glb", "shipped_with")

    from conjure import namespace
    rows = namespace.children(namespace.resolve(f"/{srv.DEFAULT_USER}/agents/builder/assets"),
                              limit=10_000)
    assert len(rows) > 200, "the wide fetch really is wide"
    got = srv._filter_rows(rows, srv.AdminPath(path="/", kind="animation"))
    assert [r["ref"] for r in got] == ["late.glb"], "found past where the cap used to be"
    got = srv._filter_rows(rows, srv.AdminPath(path="/", related="jane", relation="shipped_with"))
    assert [r["ref"] for r in got] == ["late.glb"]
    assert namespace.cap_rows(rows, 200)[-1]["label"].startswith("… (more than 200)")


def test_relation_filter_refuses_an_ambiguous_or_absent_name(srv):
    """`--with` takes a label because a person types labels. Labels are neither unique nor guaranteed,
    so two matches is refused rather than picked between — the same rule the asset namespace uses."""
    lib = srv.library
    for i in (1, 2):
        lib.upsert(f"dup{i}.glb", kind="model", label="twin", scope=srv.active_scope, source="cache://")
    assert srv._related_ids("twin", None) == set(), "ambiguous → nothing, not a guess"
    assert srv._related_ids("no-such-asset", None) == set()


def test_a_with_name_that_is_ambiguous_SAYS_so_rather_than_listing_nothing(srv):
    """An empty listing is the same shape whether a name is unknown, ambiguous, or simply unrelated —
    and those want different responses. In a captured set `3_idle` is ambiguous by design: the clip and
    the audio that voices it share a label."""
    lib = srv.library
    lib.upsert("clip.glb", kind="animation", label="3_idle", scope=srv.active_scope, source="cache://")
    lib.upsert("voice.mp3", kind="audio", label="3_idle", scope=srv.active_scope, source="cache://")

    def problem(name, **kw):
        return srv._related_problem(srv.AdminPath(path="/", related=name, **kw))

    note = problem("3_idle")
    assert note and "ambiguous" in note, note
    assert "--kind filters the RESULTS" in note, "the old advice was to add --kind, which cannot help"
    assert problem("no-such-thing").startswith("nothing here is called")

    lib.upsert("solo.glb", kind="model", label="unique-one", scope=srv.active_scope, source="cache://")
    assert problem("unique-one") is None, "a name that resolves is not a problem"
    assert problem("clip.glb") is None, "and neither is an id"

    # ...and the RELATION disambiguates where it can: only the clip is voiced_by anything, so asking
    # for that relation names which `3_idle` was meant. Every capture names its set after its figure,
    # so this collision is the norm — `barbie` is both `set:barbie` and her model.
    lib.add_relation("clip.glb", "voice.mp3", "voiced_by")
    assert problem("3_idle", relation="voiced_by") is not None, \
        "both ends touch a voiced_by edge, so the TYPE alone cannot separate them"
    assert problem("3_idle", relation="voiced_by", direction="out") is None, "but the direction can"
    assert srv._related_ids("3_idle", "voiced_by", "out") == {"voice.mp3"}

    # The common case needs no direction: every capture names its set after its figure, so `barbie`
    # is both `set:barbie` and her model — and only the model has `shipped_with` edges at all.
    lib.upsert("set:b", kind="set", label="barbie", scope=srv.active_scope, source="cache://")
    lib.upsert("b.glb", kind="model", label="barbie", scope=srv.active_scope, source="cache://")
    lib.upsert("bc.glb", kind="animation", label="1_idle", scope=srv.active_scope, source="cache://")
    lib.add_relation("b.glb", "bc.glb", "shipped_with")
    assert problem("barbie") is not None, "ambiguous with no relation to go on"
    assert problem("barbie", relation="shipped_with") is None, "only the model ships clips"
    assert srv._related_ids("barbie", "shipped_with") == {"bc.glb"}


def _place_dressed_figure(srv, client, tmp_path):
    """A rigged figure whose meshes have NAMES the parts vocabulary recognises — a body, a dress, hair,
    shoes and a pair of eyelashes, which is the shape every captured figure has."""
    meshes = ["Body", "clothes_maiddress", "model_britney_hair", "Canvas_shoes", "Eylashes"]
    nodes = [{"name": "hip_node", "translation": [0, 1.0, 0], "children": [1, 2]},
             {"name": "upper_arm.L", "translation": [0.2, 0.4, 0]},
             {"name": "head_node", "translation": [0, 0.6, 0]}]
    for i, name in enumerate(meshes):
        nodes.append({"name": name, "mesh": 0, "skin": 0})
    doc = {"scenes": [{"nodes": list(range(len(nodes)))}], "scene": 0, "nodes": nodes,
           "skins": [{"joints": [0, 1, 2]}],
           "meshes": [{"primitives": [{"attributes": {"POSITION": 0}}]}],
           "accessors": [{"min": [-0.6, -0.013, -0.17], "max": [0.6, 1.744, 0.23]}],
           "extensions": {"VRMC_vrm": {"humanoid": {"humanBones": {
               "hips": {"node": 0}, "leftUpperArm": {"node": 1}, "head": {"node": 2}}}}}}
    body = json.dumps(doc).encode()
    body += b" " * (-len(body) % 4)
    blob = (b"glTF" + struct.pack("<II", 2, 12 + 8 + len(body))
            + struct.pack("<II", len(body), 0x4E4F534A) + body)
    r = client.post("/library/import", json={"items": [
        {"filename": "dressed.vrm", "data_b64": base64.b64encode(blob).decode(), "hints": {}}]}).json()
    aid = r["results"][0]["id"]
    return client.post("/place_cached_asset", json={"id": aid, "name": "dressed"}).json()["id"]


# A humanoid skeleton in MIXAMO naming, as a real parent/child tree with plausible translations.
# Both halves are load-bearing: the names are what `convention_humanoid` matches, and the geometry is
# what `validate` checks — a flat node list with the same names maps 22 bones and then loses every limb,
# because `prune_map` drops a distal bone whose parent is not actually its ancestor. This layout is the
# same signature (`cf605bb3ac`) the library's real mixamo-rigged figure carries.
_SKELETON = ("{hips}", (0, 1.0, 0), [
    ("{spine}", (0, .15, 0), [("{chest}", (0, .15, 0), [("{upper_chest}", (0, .15, 0), [
        ("{neck}", (0, .10, 0), [("{head}", (0, .10, 0), [])]),
        ("{l_clav}", (.05, .05, 0), [("{l_arm}", (.13, 0, 0), [
            ("{l_fore}", (.27, 0, 0), [("{l_hand}", (.25, 0, 0), [])])])]),
        ("{r_clav}", (-.05, .05, 0), [("{r_arm}", (-.13, 0, 0), [
            ("{r_fore}", (-.27, 0, 0), [("{r_hand}", (-.25, 0, 0), [])])])]),
    ])])]),
    ("{l_thigh}", (.10, -.05, 0), [("{l_shin}", (0, -.40, 0), [
        ("{l_foot}", (0, -.47, 0), [("{l_toe}", (0, -.04, .15), [])])])]),
    ("{r_thigh}", (-.10, -.05, 0), [("{r_shin}", (0, -.40, 0), [
        ("{r_foot}", (0, -.47, 0), [("{r_toe}", (0, -.04, .15), [])])])]),
])

_MIXAMO = {"hips": "Hips", "spine": "Spine", "chest": "Spine1", "upper_chest": "Spine2",
           "neck": "Neck", "head": "Head",
           "l_clav": "LeftShoulder", "l_arm": "LeftArm", "l_fore": "LeftForeArm", "l_hand": "LeftHand",
           "r_clav": "RightShoulder", "r_arm": "RightArm", "r_fore": "RightForeArm", "r_hand": "RightHand",
           "l_thigh": "LeftUpLeg", "l_shin": "LeftLeg", "l_foot": "LeftFoot", "l_toe": "LeftToeBase",
           "r_thigh": "RightUpLeg", "r_shin": "RightLeg", "r_foot": "RightFoot", "r_toe": "RightToeBase"}

# The same skeleton in Rigify FK naming — a DIFFERENT rig signature over identical geometry, which is
# what makes it the right fixture for "binding by name cannot cross rigs".
_RIGIFY = {"hips": "hips", "spine": "spine", "chest": "chest", "upper_chest": "chest-1",
           "neck": "neck", "head": "head",
           "l_clav": "clavicle.L", "l_arm": "upper_arm.fk.L", "l_fore": "forearm.fk.L", "l_hand": "hand.fk.L",
           "r_clav": "clavicle.R", "r_arm": "upper_arm.fk.R", "r_fore": "forearm.fk.R", "r_hand": "hand.fk.R",
           "l_thigh": "thigh.fk.L", "l_shin": "shin.fk.L", "l_foot": "foot.fk.L", "l_toe": "toe.fk.L",
           "r_thigh": "thigh.fk.R", "r_shin": "shin.fk.R", "r_foot": "foot.fk.R", "r_toe": "toe.fk.R"}


def _skeleton_nodes(naming):
    """`(nodes, names)` for the skeleton above, spelled in `naming`."""
    nodes, names = [], []

    def walk(spec):
        slot, translation, kids = spec
        i = len(nodes)
        nodes.append({"name": naming[slot.strip("{}")], "translation": list(translation)})
        names.append(nodes[i]["name"])
        children = [walk(k) for k in kids]
        if children:
            nodes[i]["children"] = children
        return i

    walk(_SKELETON)
    return nodes, names


def _glb_bytes(doc: dict, blob: bytes = b"") -> bytes:
    body = json.dumps(doc).encode()
    body += b" " * (-len(body) % 4)
    pad = blob + b"\x00" * (-len(blob) % 4)
    out = (b"glTF" + struct.pack("<II", 2, 12 + 8 + len(body) + (8 + len(pad) if pad else 0))
           + struct.pack("<II", len(body), 0x4E4F534A) + body)
    if pad:
        out += struct.pack("<II", len(pad), 0x004E4942) + pad
    return out


def _figure_glb(naming=None) -> bytes:
    """A rigged figure on a CONVENTION-named skeleton, so its rig signature is recoverable from the
    names alone — which is the only way a clip and a figure can be compared without either naming the
    other."""
    nodes, names = _skeleton_nodes(naming or _MIXAMO)
    nodes.append({"name": "Body", "mesh": 0, "skin": 0})
    doc = {"scenes": [{"nodes": [0, len(nodes) - 1]}], "scene": 0, "nodes": nodes,
           "skins": [{"joints": list(range(len(names)))}],
           "meshes": [{"primitives": [{"attributes": {"POSITION": 0}}]}],
           "accessors": [{"min": [-0.6, -0.013, -0.17], "max": [0.6, 1.744, 0.23]}]}
    return _glb_bytes(doc)


def _clip_glb(name="1_idle", naming=None, extra_bones=()) -> bytes:
    """A skeleton-only GLB: animation channels on bone names and no mesh at all, which is exactly how
    these builds ship motion — 47.7 MB of clips against a 5 MB character."""
    nodes, names = _skeleton_nodes(naming or _MIXAMO)
    for bone in extra_bones:
        nodes.append({"name": bone, "translation": [0, 0, 0]})
        names.append(bone)
    # Two keyframes of time and two identity quaternions, little-endian floats, in one buffer.
    blob = struct.pack("<2f", 0.0, 1.0) + struct.pack("<8f", 0, 0, 0, 1, 0, 0, 0, 1)
    doc = {"scenes": [{"nodes": [0]}], "scene": 0, "nodes": nodes,
           "buffers": [{"byteLength": len(blob)}],
           "bufferViews": [{"buffer": 0, "byteOffset": 0, "byteLength": 8},
                           {"buffer": 0, "byteOffset": 8, "byteLength": 32}],
           "accessors": [{"bufferView": 0, "componentType": 5126, "count": 2, "type": "SCALAR",
                          "min": [0.0], "max": [1.0]},
                         {"bufferView": 1, "componentType": 5126, "count": 2, "type": "VEC4"}],
           "animations": [{"name": name,
                           "samplers": [{"input": 0, "output": 1, "interpolation": "LINEAR"}],
                           "channels": [{"sampler": 0, "target": {"node": i, "path": "rotation"}}
                                        for i in range(len(nodes))]}]}
    return _glb_bytes(doc, blob)


def _import_id(client, filename, blob) -> str:
    """Import one file and hand back its asset id — the whole of what the clip tests need."""
    return _import(client, filename, blob)["results"][0]["id"]


def test_a_clip_plays_on_the_figure_it_was_authored_for(srv, client, tmp_path):
    """A clip is a GLB of channels and no mesh. The entity records WHAT to play and the shared-clock
    instant it started — never a frame number — so every client computes the same frame from its own
    offset and a headset that joins late lands in the right place with nothing to resynchronise."""
    fig = _import_id(client, "girl.glb", _figure_glb())
    clip = _import_id(client, "1_idle.glb", _clip_glb())
    eid = client.post("/place_cached_asset", json={"id": fig, "name": "girl"}).json()["id"]

    before = time.time() * 1000.0
    r = client.post("/figure/clip", json={"id": eid, "clip": clip}).json()
    assert r["ok"], r
    assert r["clip"] == clip and before <= r["started_at"] <= time.time() * 1000.0
    comp = _ent(client, eid)["components"]["figure-clip"]
    assert comp["clip"] == f"/assets/{clip}" and comp["playing"] is True
    assert comp["startedAt"] == r["started_at"], "the START INSTANT, not a frame"


def test_a_clip_plays_at_the_rate_ITS_CAPTURE_AUTHORED_unless_asked_otherwise(srv, client, tmp_path):
    """The source plays every clip through `assignAnimation(name, resource, "Base", animSpeed, true)`,
    and `animSpeed` is `idle.speed` / `action.speedAction` / `action.speedRough` read straight out of
    the position config — 0.5, 0.6 and 1.2 are all authored in this corpus. So a rate is part of the
    clip, and defaulting the request to 1.0 overrode it for every caller that did not think to ask.
    That is what "the playback speed seemed wrong for susan/Alice" was.

    `None` and `1.0` therefore have to be different requests: `positions.clip_speed` records only a
    rate that differs from 1.0, so nothing recorded means the author said nothing, and a caller sending
    1.0 means "play it at normal speed regardless of what the author wanted"."""
    fig = _import_id(client, "girl.glb", _figure_glb())
    clip = _import_id(client, "pc_leanOnBed_idle.glb", _clip_glb())
    srv.library.upsert(clip, attributes={"speed": 0.5})
    eid = client.post("/place_cached_asset", json={"id": fig, "name": "girl"}).json()["id"]

    r = client.post("/figure/clip", json={"id": eid, "clip": clip}).json()
    assert r["ok"] and r["speed"] == 0.5 and r["authored_speed"] == 0.5
    assert _ent(client, eid)["components"]["figure-clip"]["speed"] == 0.5

    # Asked for, it wins — including when what is asked for happens to be 1.0.
    r = client.post("/figure/clip", json={"id": eid, "clip": clip, "speed": 1.0}).json()
    assert r["speed"] == 1.0 and r["authored_speed"] == 0.5
    assert _ent(client, eid)["components"]["figure-clip"]["speed"] == 1.0


def test_a_clip_nobody_stated_a_rate_for_plays_at_one(srv, client, tmp_path):
    """Most of the corpus: 16 of 20 captures ship no position config at all."""
    fig = _import_id(client, "girl.glb", _figure_glb())
    clip = _import_id(client, "1_idle.glb", _clip_glb())
    eid = client.post("/place_cached_asset", json={"id": fig, "name": "girl"}).json()["id"]
    r = client.post("/figure/clip", json={"id": eid, "clip": clip}).json()
    assert r["ok"] and r["speed"] == 1.0 and r["authored_speed"] is None


def test_a_clip_carries_the_voice_recorded_against_it(srv, client, tmp_path):
    """20 of Jane's 21 clips are voiced, and the link is many-to-many — one file serves four clips — so
    it is a relation, not a column. The voice is sent WITH the clip and off the same stamped instant:
    two arrivals would be two start times, and a body out of sync with its own speech is the one thing
    an audience notices immediately."""
    fig = _import_id(client, "girl.glb", _figure_glb())
    clip = _import_id(client, "1_idle.glb", _clip_glb())
    srv.library.upsert("voice.mp3", kind="audio", label="1_idle", scope=srv.active_scope,
                       source="cache://")
    srv.library.add_relation(clip, "voice.mp3", "voiced_by")
    eid = client.post("/place_cached_asset", json={"id": fig, "name": "girl"}).json()["id"]

    r = client.post("/figure/clip", json={"id": eid, "clip": clip}).json()
    assert r["ok"] and r["voiced"] == "voice.mp3"
    comp = _ent(client, eid)["components"]["figure-clip"]
    assert comp["audio"] == "/assets/voice.mp3"
    assert comp["startedAt"] == r["started_at"], "one instant for the body and the voice both"

    assert client.get(f"/figure/clips?id={eid}&all=true").json()["compatible"][0]["voiced"] is True


def test_a_silent_clip_names_the_voiced_ones_instead_of_denying_audio(srv, client, tmp_path):
    """On device the director answered *"I don't have a way to add audio — the animations themselves
    are silent"* while Barbie's voice was already playing. The capability existed and nothing in the
    tool surface said so. A silent clip is "not this one", never "no audio"."""
    fig = _import_id(client, "girl.glb", _figure_glb())
    loud = _import_id(client, "1_idle.glb", _clip_glb("1_idle"))
    quiet = _import_id(client, "2_idle.glb", _clip_glb("2_idle"))
    srv.library.upsert("v.mp3", kind="audio", label="1_idle", scope=srv.active_scope,
                       source="cache://")
    srv.library.add_relation(loud, "v.mp3", "voiced_by")
    for c in (loud, quiet):
        srv.library.add_relation(fig, c, "shipped_with")
    eid = client.post("/place_cached_asset", json={"id": fig, "name": "girl"}).json()["id"]

    r = client.post("/figure/clip", json={"id": eid, "clip": quiet}).json()
    assert r["voiced"] is None and r["voiced_alternatives"] == 1, "one of hers does have a voice"
    r = client.post("/figure/clip", json={"id": eid, "clip": loud}).json()
    assert r["voiced"] == "v.mp3" and "voiced_alternatives" not in r


def test_listing_clips_can_keep_only_the_ones_that_TALK(srv, client, tmp_path):
    """"animate her with sound" is not a missing feature, it is a filter: the voice is part of the
    clip. 20 of Barbie's 21 carry one."""
    fig = _import_id(client, "girl.glb", _figure_glb())
    loud = _import_id(client, "1_idle.glb", _clip_glb("1_idle"))
    quiet = _import_id(client, "2_idle.glb", _clip_glb("2_idle"))
    srv.library.upsert("v.mp3", kind="audio", label="1_idle", scope=srv.active_scope,
                       source="cache://")
    srv.library.add_relation(loud, "v.mp3", "voiced_by")
    for c in (loud, quiet):
        srv.library.add_relation(fig, c, "shipped_with")
    eid = client.post("/place_cached_asset", json={"id": fig, "name": "girl"}).json()["id"]

    assert len(client.get(f"/figure/clips?id={eid}").json()["shipped"]) == 2
    only = client.get(f"/figure/clips?id={eid}&voiced=true").json()["shipped"]
    assert [c["id"] for c in only] == [loud]


def test_a_clip_with_no_voice_says_so_rather_than_sending_an_empty_url(srv, client, tmp_path):
    fig = _import_id(client, "girl.glb", _figure_glb())
    clip = _import_id(client, "1_idle.glb", _clip_glb())
    eid = client.post("/place_cached_asset", json={"id": fig, "name": "girl"}).json()["id"]
    r = client.post("/figure/clip", json={"id": eid, "clip": clip}).json()
    assert r["voiced"] is None
    assert _ent(client, eid)["components"]["figure-clip"]["audio"] == ""


def test_stopping_a_clip_leaves_nothing_for_the_client_to_keep_playing(srv, client, tmp_path):
    fig = _import_id(client, "girl.glb", _figure_glb())
    clip = _import_id(client, "1_idle.glb", _clip_glb())
    eid = client.post("/place_cached_asset", json={"id": fig, "name": "girl"}).json()["id"]
    client.post("/figure/clip", json={"id": eid, "clip": clip})
    r = client.post("/figure/clip", json={"id": eid, "stop": True}).json()
    assert r["ok"] and r["playing"] is None
    assert _ent(client, eid)["components"]["figure-clip"] == {"clip": "", "playing": False}


def test_a_clip_from_a_DIFFERENT_rig_is_RETARGETED_rather_than_refused(srv, client, tmp_path):
    """Binding is by node name, so a clip whose rig is spelled differently resolves NOTHING. That used
    to be a refusal, and it left ten figures in the catalog with no clip they could be offered at all.

    Now both skeletons are mapped through the canonical humanoid and every channel that can cross is
    rewritten — on the server, into an ordinary clip spelled in the FIGURE's node names, so the client's
    one bind-by-name path resolves it with no new code. The entity gets a different asset from the one
    that was asked for, and says so."""
    fig = _import_id(client, "girl.glb", _figure_glb())
    alien = _import_id(client, "weird.glb", _clip_glb(naming=_RIGIFY))
    eid = client.post("/place_cached_asset", json={"id": fig, "name": "girl"}).json()["id"]

    r = client.post("/figure/clip", json={"id": eid, "clip": alien}).json()
    assert r["ok"] and r.get("retargeted") is True, r
    assert r["clip"] != alien, "a rewritten clip is a different asset"
    assert _ent(client, eid)["components"]["figure-clip"]["clip"] == f"/assets/{r['clip']}"

    # It carries the FIGURE's signature now, so it is findable for anything else on that rig, and it
    # remembers where it came from.
    made = json.loads(srv.library.get(r["clip"])["attributes"])
    assert made["rig_sig"] == json.loads(srv.library.get(fig)["attributes"])["rig_sig"]
    assert made["retargeted_from"] == alien

    # Asking again is a LOOKUP, not a second rewrite — content-addressing dedupes the bytes, not the
    # work, and the rewrite is ~9 s on a 40-second clip. The caveats come back with it, because they
    # are a property of the pair rather than of this call.
    again = client.post("/figure/clip", json={"id": eid, "clip": alien}).json()
    assert again["clip"] == r["clip"] and again["notes"] == r["notes"]

    # A cached clip made by an OLDER build must not be handed back forever. A content address
    # fingerprints the bytes, not the method that made them, so the cache is stamped with the revision
    # of the code that filled it — without which a fix reaches nobody and the figure keeps moving the
    # way it did before, which is exactly how this was found.
    import conjure.retarget as _rt
    srv.library.upsert(r["clip"], attributes={"retarget_rev": _rt.RETARGET_REV - 1})
    after = client.post("/figure/clip", json={"id": eid, "clip": alien}).json()
    assert after["ok"] and after["retargeted"] is True
    assert json.loads(srv.library.get(after["clip"])["attributes"])["retarget_rev"] == _rt.RETARGET_REV


def test_a_retargeted_clip_KEEPS_THE_VOICE_recorded_against_it(srv, client, tmp_path):
    """A rewritten clip is the same performance on another body, and the voice was recorded against the
    performance rather than against the skeleton. Dropping it makes every cross-rig clip silent, which
    is half of what these are — found on device, where the first cross-rig play came back `voiced: null`
    on a clip that is voiced."""
    fig = _import_id(client, "girl.glb", _figure_glb())
    alien = _import_id(client, "weird.glb", _clip_glb(naming=_RIGIFY))
    srv.library.upsert("voice.mp3", kind="audio", label="her voice", scope=srv.active_scope,
                       source="cache://")
    srv.library.add_relation(alien, "voice.mp3", "voiced_by")
    eid = client.post("/place_cached_asset", json={"id": fig, "name": "girl"}).json()["id"]

    r = client.post("/figure/clip", json={"id": eid, "clip": alien}).json()
    assert r["ok"] and r["retargeted"] is True
    assert r["voiced"] == "voice.mp3", "the rewrite must not silence her"
    assert _ent(client, eid)["components"]["figure-clip"]["audio"] == "/assets/voice.mp3"


def test_forcing_a_cross_rig_clip_still_binds_it_by_NAME(srv, client, tmp_path):
    """`force` has always meant "show me the wreck", and retargeting does not take that away — it is
    how you find out what a rig mismatch actually looks like."""
    fig = _import_id(client, "girl.glb", _figure_glb())
    alien = _import_id(client, "weird.glb", _clip_glb(naming=_RIGIFY))
    eid = client.post("/place_cached_asset", json={"id": fig, "name": "girl"}).json()["id"]
    r = client.post("/figure/clip", json={"id": eid, "clip": alien, "force": True}).json()
    assert r["ok"] and "forced" in r["warning"]
    assert r["clip"] == alien and not r.get("retargeted"), "forced means the ORIGINAL, unrewritten"


def test_a_figure_with_no_bone_map_is_told_WHY_it_cannot_receive_a_clip(srv, client, tmp_path):
    """Tamaki is the real case: rigged, and no humanoid map at all. A clip bound through a map we could
    not recover is a figure folded into a knot, so the refusal stays — but it now says what is missing
    rather than that the feature does not exist."""
    nameless = _figure_glb(naming={k: f"b{i}" for i, k in enumerate(_MIXAMO)})
    fig = _import_id(client, "nameless.glb", nameless)
    alien = _import_id(client, "weird.glb", _clip_glb(naming=_RIGIFY))
    eid = client.post("/place_cached_asset", json={"id": fig, "name": "thing"}).json()["id"]
    r = client.post("/figure/clip", json={"id": eid, "clip": alien}).json()
    assert not r["ok"]
    assert "not a rigged figure" in r["error"] or "humanoid map" in r["error"], r


def test_the_clips_a_figure_SHIPPED_with_are_listed_apart_from_the_ones_that_merely_fit(srv, client,
                                                                                        tmp_path):
    """Compatibility is not sufficiency (decisions.md §27): 93 of 206 clip names call out a fixture, so
    a clip that binds perfectly can still be wrong for a figure standing in a field. The authored set is
    the default view and reaching past it has to be deliberate."""
    fig = _import_id(client, "girl.glb", _figure_glb())
    mine = _import_id(client, "1_idle.glb", _clip_glb("1_idle"))
    hers = _import_id(client, "2_action.glb", _clip_glb("2_action"))
    srv.library.add_relation(fig, mine, "shipped_with")
    eid = client.post("/place_cached_asset", json={"id": fig, "name": "girl"}).json()["id"]

    r = client.get(f"/figure/clips?id={eid}").json()
    assert r["ok"] and [c["label"] for c in r["shipped"]] == ["1_idle"]
    assert r["compatible_count"] == 1, "the other one fits, and is not what she was given"
    assert r["rig_sig"]

    r = client.get(f"/figure/clips?id={eid}&all=true").json()
    assert [c["id"] for c in r["compatible"]] == [hers], "reaching past the authored set, on request"


def test_a_clip_asked_for_by_a_label_two_assets_share_is_refused_not_guessed(srv, client, tmp_path):
    """`3_idle` is ambiguous in a captured set by design, and 400 of 524 clips appear in exactly one
    capture — so a duplicated label means the same clip name on a different figure. Naming the
    candidates is the answer; picking one is not."""
    fig = _import_id(client, "girl.glb", _figure_glb())
    _import_id(client, "3_idle.glb", _clip_glb("3_idle"))
    second = _clip_glb("3_idle", extra_bones=["Tail"])                  # different bytes, same label
    _import_id(client, "3_idle.glb", second)
    eid = client.post("/place_cached_asset", json={"id": fig, "name": "girl"}).json()["id"]

    r = client.post("/figure/clip", json={"id": eid, "clip": "3_idle"}).json()
    assert not r["ok"] and "clip id" in r["error"] and len(r["candidates"]) == 2


def test_a_shared_label_resolves_when_the_figure_it_came_from_is_named(srv, client, tmp_path):
    """Labels repeat across figures (`1_action` is a dozen clips) and the figure a clip came from is in
    its tags. Asked the way people and models say it, "bride 1_action", the label is not ambiguous; the
    builder guessed `bride_1_action` and `Bride_1_action` on the first headset run and got "no clip"."""
    fig = _import_id(client, "girl.glb", _figure_glb())
    brides = _import_id(client, "1_action.glb", _clip_glb("1_action"))
    janes = _import_id(client, "1_action.glb", _clip_glb("1_action", extra_bones=["Tail"]))
    srv.library.update(brides, tags="bride")
    srv.library.update(janes, tags="jane")
    eid = client.post("/place_cached_asset", json={"id": fig, "name": "girl"}).json()["id"]

    for asked in ("bride 1_action", "Bride_1_action", "bride's 1_action", "1_action from bride", "1_ACTION bride"):
        r = client.post("/figure/clip", json={"id": eid, "clip": asked}).json()
        assert r["ok"] and r["clip"] == brides, (asked, r)
    r = client.post("/figure/clip", json={"id": eid, "clip": "jane 1_action"}).json()
    assert r["ok"] and r["clip"] == janes
    r = client.post("/figure/clip", json={"id": eid, "clip": "1_action"}).json()
    assert not r["ok"] and "bride 1_action" in r["error"] and "jane" in r["error"], "says how to ask"
    r = client.post("/figure/clip", json={"id": eid, "clip": "granny 1_action"}).json()
    assert not r["ok"] and "no clip" in r["error"]


def test_an_ambiguous_label_resolves_to_the_clip_that_shipped_with_THIS_figure(srv, client, tmp_path):
    """`10_action` is eleven different clips across the library. Asked of a particular figure it is not
    ambiguous at all — it means hers — and refusing made the label path useless for the only caller that
    has one, since an asset id is not something a person says out loud."""
    fig = _import_id(client, "girl.glb", _figure_glb())
    hers = _import_id(client, "10_action.glb", _clip_glb("10_action"))
    _import_id(client, "10_action.glb", _clip_glb("10_action", extra_bones=["Tail"]))   # somebody else's
    srv.library.add_relation(fig, hers, "shipped_with")
    eid = client.post("/place_cached_asset", json={"id": fig, "name": "girl"}).json()["id"]

    r = client.post("/figure/clip", json={"id": eid, "clip": "10_action"}).json()
    assert r["ok"] and r["clip"] == hers, "hers, not a coin toss between two"


def test_only_a_RIGGED_entity_can_be_animated(srv, client, tmp_path):
    clip = _import_id(client, "1_idle.glb", _clip_glb())
    eid = client.post("/place_cached_asset", json={
        "id": _import_id(client, "prop.glb", _glb_bytes(
            {"scenes": [{"nodes": [0]}], "scene": 0, "nodes": [{"name": "Cube", "mesh": 0}],
             "meshes": [{"primitives": [{"attributes": {"POSITION": 0}}]}],
             "accessors": [{"min": [0, 0, 0], "max": [1, 1, 1]}]})),
        "name": "prop"}).json()["id"]
    r = client.post("/figure/clip", json={"id": eid, "clip": clip}).json()
    assert not r["ok"] and "not a rigged figure" in r["error"]


def test_a_figure_carries_its_PARTS_and_can_be_undressed(srv, client, tmp_path):
    """Classified once at import, carried on the entity, resolved to node names by the server — so the
    client hides what it is handed and knows nothing about garments."""
    eid = _place_dressed_figure(srv, client, tmp_path)
    meta = _ent(client, eid)["meta"]
    assert meta["parts"]["clothes_maiddress"] == "clothing"
    assert meta["parts"]["model_britney_hair"] == "hair", "specific rules beat the body rule"
    assert meta["parts"]["Body"] == "body"

    r = client.post("/figure/parts", json={"id": eid, "hide": ["clothing"]}).json()
    assert r["ok"] and r["hidden"] == ["clothes_maiddress"]
    stored = _ent(client, eid)["components"]["figure-parts"]["hidden"]
    assert json.loads(stored) == ["clothes_maiddress"], "the ENTITY holds the truth, as node names"

    # Hiding accumulates, and showing is its exact inverse.
    r = client.post("/figure/parts", json={"id": eid, "hide": ["shoes"]}).json()
    assert r["hidden"] == ["Canvas_shoes", "clothes_maiddress"]
    r = client.post("/figure/parts", json={"id": eid, "show": ["clothing"]}).json()
    assert r["hidden"] == ["Canvas_shoes"]


def test_only_body_strips_everything_removable_but_never_the_face(srv, client, tmp_path):
    """`face` and `body` are not removable: taking the eyes out of a head is not undressing it. Hair is
    removable and is not clothing — stripping a figure to check its integrity should not scalp it, so
    it comes off only when asked for."""
    eid = _place_dressed_figure(srv, client, tmp_path)
    r = client.post("/figure/parts", json={"id": eid, "only_body": True}).json()
    assert r["hidden"] == ["Canvas_shoes", "clothes_maiddress", "model_britney_hair"]
    assert "Body" not in r["hidden"] and "Eylashes" not in r["hidden"]
    assert r["removable"] == {"clothing": 1, "hair": 1, "shoes": 1}


def test_naming_one_MESH_overrules_the_category_it_was_put_in(srv, client, tmp_path):
    """The classifier proposes and the entity holds the truth, so a wrong grouping is corrected by
    naming the node rather than argued with."""
    eid = _place_dressed_figure(srv, client, tmp_path)
    r = client.post("/figure/parts", json={"id": eid, "hide": ["Eylashes"]}).json()
    assert r["hidden"] == ["Eylashes"], "a node name passes through even when its category cannot"


def test_a_word_that_is_neither_a_category_nor_a_mesh_is_REPORTED(srv, client, tmp_path):
    eid = _place_dressed_figure(srv, client, tmp_path)
    r = client.post("/figure/parts", json={"id": eid, "hide": ["clothing", "sporran"]}).json()
    assert r["ok"] and r["hidden"] == ["clothes_maiddress"]
    assert r["unknown"] == ["sporran"], "silently ignoring it would read as a working command"


def test_a_figure_with_no_parts_says_WHY_rather_than_doing_nothing(srv, client, tmp_path):
    """Clothing is sometimes a separate container — a `hair.glb` beside the body — which is a different
    mechanism with a different answer. "Nothing happened" is the one response that teaches nobody."""
    eid = _place_figure(srv, client, tmp_path)          # the plain fixture: no named meshes
    r = client.post("/figure/parts", json={"id": eid, "only_body": True}).json()
    assert r["ok"] is False
    assert "no classified parts" in r["error"]
    assert "separate model" in r["error"], "it must point at the other mechanism"


def test_hiding_reports_WHICH_CATEGORIES_not_just_mesh_names(srv, client, tmp_path):
    """Three times running the director said "clothing's all off" after a call that also took the hair,
    because the reply listed only mesh names and nobody reads those back. The caller has to be able to
    say what it actually did."""
    eid = _place_dressed_figure(srv, client, tmp_path)
    r = client.post("/figure/parts", json={"id": eid, "only_body": True}).json()
    assert r["hidden_by_category"] == {
        "clothing": ["clothes_maiddress"],
        "hair": ["model_britney_hair"],
        "shoes": ["Canvas_shoes"],
    }, "only_body takes the hair too, and the reply has to say so"

    r = client.post("/figure/parts", json={"id": eid, "show": ["hair"]}).json()
    assert "hair" not in r["hidden_by_category"]
    assert sorted(r["hidden_by_category"]) == ["clothing", "shoes"]


# --- Prune guards. Both only ever REFUSE a deletion, so neither can change a match or lose data by
# firing. They exist because a capture is destructive by default (the client hard-codes replace: true)
# and /space/capture checks WHO is asking but never whether they have established WHERE they are — which
# on 2026-09-09 cost all 59 surfaces their styling (investigations/surface-churn.md). ---

def _shell(n=10):
    """A space big enough to be 'established' — past the guard's size floor."""
    return [{"id": f"real_wall_{i}", "semantic": "wall", "position": [i, 1.0, 0], "extent": [2, 2.4]}
            for i in range(n)]


def test_a_post_that_would_delete_most_of_an_established_space_is_refused(srv, client):
    client.post("/space/capture", json={"client_id": "h1", "surfaces": _shell(10)})
    assert len([e for e in _entities(client) if e["id"].startswith("real_")]) == 10
    # One surface reported: 9 of 10 would go. Far likelier an unaligned frame than a room losing 90%.
    client.post("/space/capture", json={"client_id": "h1", "surfaces": _shell(10)[:1]})
    kept = [e for e in _entities(client) if e["id"].startswith("real_")]
    assert len(kept) == 10, "the capture merges instead of pruning; nothing is lost"


def test_the_guard_has_a_size_floor_so_small_spaces_still_prune(srv, client):
    # A real room's shell alone is six surfaces. Below that, losing most of a space is ordinary — and
    # without this floor the guard refuses every legitimate small prune, including a one-surface fixture.
    couch = {"id": "real_couch_1", "semantic": "couch", "position": [0, 0.4, -2], "extent": [2, 0.8]}
    client.post("/space/capture", json={"client_id": "h1", "surfaces": [couch]})
    client.post("/space/capture", json={"client_id": "h1", "surfaces": []})
    assert not any(e["id"] == "real_couch_1" for e in _entities(client))


def test_a_proportionate_prune_on_an_established_space_still_goes_through(srv, client):
    # The guard must not become "nothing is ever removed": two of ten is a normal capture.
    client.post("/space/capture", json={"client_id": "h1", "surfaces": _shell(10)})
    client.post("/space/capture", json={"client_id": "h1", "surfaces": _shell(10)[:8]})
    assert len([e for e in _entities(client) if e["id"].startswith("real_")]) == 8


def test_an_unvoted_capturer_may_add_but_not_remove(srv, client):
    """The 2026-09-09 fault. A returning headset is capture authority before it has aligned itself to the
    stored space, so its first captures arrive in an unaligned frame, miss everything, and prune the
    originals with their materials. The >50% rule does NOT cover this — that day's post pruned 25 of 86
    (~29%) — so this is the guard that matters for it."""
    client.post("/space/capture", json={"client_id": "h1", "surfaces": _shell(10)})
    srv._unclaim()                                   # last AR holder leaves → re-selection re-opened
    assert srv._merge_until_voted
    # An unaligned capture: it sees two of the old surfaces and a parallel set of new ids.
    fresh = [{"id": f"real_wall_new_{i}", "semantic": "wall", "position": [i, 1.0, 5], "extent": [2, 2.4]}
             for i in range(3)]
    client.post("/space/capture", json={"client_id": "h1", "surfaces": _shell(10)[:2] + fresh})
    ids = {e["id"] for e in _entities(client) if e["id"].startswith("real_")}
    assert len(ids & {s["id"] for s in _shell(10)}) == 10, "nothing was pruned while unvoted"
    assert "real_wall_new_0" in ids, "but the capture still landed — merge, not reject"


def test_the_flag_clears_on_the_first_vote_and_pruning_resumes(srv, client):
    client.post("/space/capture", json={"client_id": "h1", "surfaces": _shell(10)})
    srv._unclaim()
    client.post("/space/select", json={"cid": "c_1", "matched": False})
    assert not srv._merge_until_voted, "a vote re-enables pruning"
    client.post("/space/capture", json={"client_id": "h1", "surfaces": _shell(10)[:8]})
    assert len([e for e in _entities(client) if e["id"].startswith("real_")]) == 8


def test_how_many_surfaces_make_a_space_is_one_setting_on_both_sides_of_the_wire(srv, client, monkeypatch):
    """The prune guard's size floor and the client's load-gate floor ask the same question of the same
    seed, and used to carry separate copies (8 and 8 — with 3, 6 and 6 answering it elsewhere). One
    setting now drives the guard and is injected into the page, with the structural-move thresholds
    beside it, so a change on one side cannot leave the other refusing what it just accepted."""
    import dataclasses
    html = client.get("/").text
    assert "window.CONJURE_SPACE_MIN_SURFACES=8;" in html
    assert "window.CONJURE_SPACE_MIN_WALLS=6;" in html
    assert "window.CONJURE_STRUCT_MOVE_M=0.5;" in html
    assert "window.CONJURE_STRUCT_ROT_DEG=20.0;" in html
    # Raise the floor past a ten-surface space: it is no longer "established", so the >50% guard
    # stands down and the same post that was refused above now prunes.
    monkeypatch.setattr(srv, "settings", dataclasses.replace(srv.settings, space_min_surfaces=12))
    assert "window.CONJURE_SPACE_MIN_SURFACES=12;" in client.get("/").text, "the client sees the same number"
    client.post("/space/capture", json={"client_id": "h1", "surfaces": _shell(10)})
    client.post("/space/capture", json={"client_id": "h1", "surfaces": _shell(10)[:1]})
    assert len([e for e in _entities(client) if e["id"].startswith("real_")]) == 1, \
        "below the floor a wholesale change is ordinary, so the guard does not fire"


def test_a_structural_move_is_judged_by_the_shared_threshold(srv, client, monkeypatch):
    """`_surface_changes` reads `struct_move_m`, the same number the client's post gate is injected with."""
    import dataclasses
    client.post("/space/capture", json={"client_id": "h1", "surfaces": _shell(10)})
    moved = dict(_shell(10)[0]); moved["position"] = [0.3, 1.0, 0]          # 0.3 m: drift at 0.5, a move at 0.2
    e = next(e for e in _entities(client) if e["id"] == moved["id"])
    from conjure.server import CapturedSurface, _surface_changes
    assert "position" not in _surface_changes(e, CapturedSurface(**moved)), "0.3 m is under the 0.5 m default"
    monkeypatch.setattr(srv, "settings", dataclasses.replace(srv.settings, struct_move_m=0.2))
    assert "position" in _surface_changes(e, CapturedSurface(**moved)), "…and over a 0.2 m floor"


def test_the_unvoted_guard_stands_down_rather_than_disabling_pruning_for_ever(srv, client):
    """A capture source that never votes — the CLI, a desktop client, a headset whose selection never
    completes — must not disable pruning permanently. That would rot the seed with no symptom until
    someone noticed stale geometry, which is the failure mode this whole investigation keeps hitting.
    Same deadlock escape as the client's load gate (`forced`, spec §4.0a)."""
    client.post("/space/capture", json={"client_id": "h1", "surfaces": _shell(10)})
    srv._unclaim()
    for _ in range(srv._MERGE_PATIENCE):
        client.post("/space/capture", json={"client_id": "h1", "surfaces": _shell(10)[:2]})
    assert len([e for e in _entities(client) if e["id"].startswith("real_")]) == 10, "held so far"
    client.post("/space/capture", json={"client_id": "h1", "surfaces": _shell(10)[:2]})
    assert not srv._merge_until_voted, "patience ran out; the guard stood down"


def test_a_harmless_capture_under_the_guard_says_nothing(srv, client):
    """The guard fired on a capture that was deleting nothing, logging an alarming 'destructive post
    declined' for an ordinary frame — spotted in a real session, 0 of 67 surfaces 'kept'. A diagnostic
    that cries wolf on the common case is worse than no diagnostic."""
    seen = []
    orig = srv._glog
    srv._glog = lambda ev, fields, **kw: (seen.append(ev), orig(ev, fields, **kw))[1]
    try:
        client.post("/space/capture", json={"client_id": "h1", "surfaces": _shell(10)})
        srv._unclaim()
        client.post("/space/capture", json={"client_id": "h1", "surfaces": _shell(10)})   # posts everything
    finally:
        srv._glog = orig
    assert "seed.prune_refused" not in seen, "nothing was doomed, so nothing was refused"


def test_losing_a_users_styling_is_loud_and_losing_a_default_is_not(srv, client, capsys):
    """The one prune worth interrupting someone for. Everything else at this level is bookkeeping, so a
    uniform line means the destructive case scrolls past among dozens of harmless ones and is only found
    later, by someone who already suspected something."""
    surf = _shell(10)
    client.post("/space/capture", json={"client_id": "h1", "surfaces": surf})
    client.post("/style_surface", json={"target": "real_wall_3", "color": "#4B0082"})
    capsys.readouterr()
    client.post("/space/capture", json={"client_id": "h1", "surfaces": [s for s in surf if s["id"] != "real_wall_3"]})
    out = capsys.readouterr().out
    assert "LOST STYLING" in out and "real_wall_3" in out and "#4B0082" in out
    assert "inset_churn" in out, "and it says where to look next"

    capsys.readouterr()
    client.post("/space/capture", json={"client_id": "h1", "surfaces": [s for s in surf if s["id"] not in ("real_wall_3", "real_wall_4")]})
    out2 = capsys.readouterr().out
    assert "real_wall_4" in out2, "an unstyled prune is still recorded"
    assert "LOST STYLING" not in out2, "…but quietly — it destroyed nothing a user made"


# --------------------------------------------------------------------------- the /audio relay (voice.md §11)

def test_audio_relay_pumps_bytes_and_text_both_ways_to_the_voice_server(srv, client, monkeypatch):
    """The headset's audio socket terminates HERE (one origin on every serving tier) and is relayed,
    stateless, to the voice server named by `voice_url`: binary and text alike, in both directions."""
    import asyncio
    import dataclasses
    import threading

    import websockets

    got: list = []
    port_ready = threading.Event()
    port: dict = {}

    async def echo(ws):
        got.append(ws.request.path)                         # the query string must survive the hop
        async for m in ws:
            await ws.send(m if isinstance(m, bytes) else "echo:" + m)

    def run_upstream():
        async def _main():
            async with websockets.serve(echo, "127.0.0.1", 0) as server:
                port["v"] = server.sockets[0].getsockname()[1]
                port_ready.set()
                await asyncio.Event().wait()
        asyncio.run(_main())

    threading.Thread(target=run_upstream, daemon=True).start()
    assert port_ready.wait(5)
    monkeypatch.setattr(srv, "settings", dataclasses.replace(srv.settings, voice_url=f"http://127.0.0.1:{port['v']}"))

    with client.websocket_connect("/audio?user=alice") as ws:
        ws.send_text('{"type":"hello"}')
        assert ws.receive_text() == 'echo:{"type":"hello"}'
        ws.send_bytes(b"\x01\x02\x03\x04")
        assert ws.receive_bytes() == b"\x01\x02\x03\x04"
    assert got and got[0].endswith("/audio?user=alice")


def test_audio_relay_says_so_when_the_voice_server_is_down(srv, client, monkeypatch):
    import dataclasses

    monkeypatch.setattr(srv, "settings", dataclasses.replace(srv.settings, voice_url="http://127.0.0.1:1"))
    with client.websocket_connect("/audio?user=alice") as ws:
        ev = ws.receive_json()
        assert ev["type"] == "notice" and "voice server" in ev["text"]


def test_index_injects_the_room_refinement_knob_defaulting_OFF(srv, client, monkeypatch):
    """It changes surface IDENTITY, and identity is what carries a user's styling — so the downside of a
    wrong refinement is their data and the upside is registration margin. It ships off, and a device
    session turns it on deliberately."""
    import dataclasses
    html = client.get("/").text
    assert "window.CONJURE_ROOM_REFINE=0;" in html, "off unless asked for"
    assert "window.CONJURE_ROOM_REFINE_SPREAD=0.02;" in html
    monkeypatch.setattr(srv, "settings", dataclasses.replace(srv.settings, room_refine=True,
                                                             room_refine_min_spread=0.05))
    html = client.get("/").text
    assert "window.CONJURE_ROOM_REFINE=1;" in html
    assert "window.CONJURE_ROOM_REFINE_SPREAD=0.05;" in html


def test_admin_clients_lists_each_socket_with_its_user_and_kind(client):
    """`GET /admin/clients` (docs/specs/ops.md §5): one row per open /ws socket — the ops dashboard's
    "who's signed in" — with the kind a hello names, presence from XR, and gone with its socket."""
    with client.websocket_connect("/ws?user=daniel") as page, client.websocket_connect("/ws?user=daniel") as headset:
        page.receive_json(); headset.receive_json()
        headset.send_json({"type": "hello", "client": "native headset", "modules": []})
        headset.send_json({"type": "presence", "xr": True, "pose": {"p": [0, 1.6, 0], "q": [0, 0, 0, 1]}})
        headset.send_json({"type": "resync"})            # a round trip, so both messages have been handled
        headset.receive_json()
        rows = client.get("/admin/clients").json()["clients"]
        assert sorted(r["client"] for r in rows) == ["native headset", "page"]
        assert all(r["user"] == "daniel" and r["state"] == "joined" for r in rows)
        assert [r["in_xr"] for r in rows if r["client"] == "native headset"] == [True]
    assert client.get("/admin/clients").json()["clients"] == []


def test_admin_asset_clips_ranks_for_a_model_and_refuses_anything_else(srv, client):
    srv.library.upsert("fig.glb", kind="model", label="Fig", attributes={"rig_sig": "s1"})
    srv.library.upsert("c.glb", kind="animation", label="1_idle", filename="c.glb",
                       attributes={"rig_sig": "s1", "duration_s": 5, "activity_deg_s": 20})
    r = client.get("/admin/assets/fig.glb/clips").json()
    assert r["ok"] and r["rig_sig"] == "s1"
    assert r["hidden"] == {"no_file": 1}                         # no bytes in the store: not offered
    assert client.get("/admin/assets/c.glb/clips").json()["ok"] is False


# ---- the Assets tab's writes (docs/specs/ops.md §7.5, §7.6) ----------------------------------------

def test_admin_update_curates_any_owners_row_and_never_publishes_a_real_person(srv, client):
    _seed_asset(srv, "a1.glb", "bob/agents/outdoor", label="oak", rating=3)
    r = client.post("/admin/assets/a1.glb/update", json={"label": "old oak", "tags": "tree", "favorite": True,
                                                        "public": False, "default_for": "tree",
                                                        "reject_for": "bush", "rating": 0}).json()
    assert r["ok"], r
    rec = srv.library.get("a1.glb")
    assert (rec["label"], rec["tags"], rec["favorite"], rec["public"], rec["rating"]) == ("old oak", "tree", 1, 0, None)
    assert rec["scope"] == "bob/agents/outdoor", "curating never moves a row to another owner"
    d = client.get("/admin/assets/a1.glb").json()
    assert d["aliases"] == ["tree"] and d["rejects"] == ["bush"]
    assert not [l for l in d["links"] if l["type"] == "reject"], "a rejection is a query, not a link"
    client.post("/admin/assets/a1.glb/update", json={"unalias": "tree", "unreject": "bush"})
    d = client.get("/admin/assets/a1.glb").json()
    assert d["aliases"] == [] and d["rejects"] == []
    assert client.post("/admin/assets/a1.glb/update", json={"kind": "spaceship"}).json()["ok"] is False
    assert client.post("/admin/assets/a1.glb/update", json={"rating": 9}).json()["ok"] is False
    srv.library.upsert("me.glb", kind="model", scope="daniel/agents/builder", label="me", public=0,
                       attributes={"real_person": True})
    r = client.post("/admin/assets/me.glb/update", json={"public": True}).json()
    assert r["ok"] is False and "real person" in r["error"]
    assert srv.library.get("me.glb")["public"] == 0


def test_admin_delete_plans_then_snapshots_then_deletes_and_never_takes_a_tombstone(srv, client):
    _seed_asset(srv, "a1.glb", "bob/agents/outdoor", label="oak")
    _seed_asset(srv, "a2.glb", "bob/agents/outdoor", label="oak v2")
    srv.library.add_relation("a1.glb", "x.glb", "part_of")
    plan = client.post("/admin/assets/a1.glb/delete", json={}).json()
    assert plan["ok"] and plan["plan"]["links"] == 1 and srv.library.get("a1.glb"), "a plan deletes nothing"
    srv.library.supersede("a1.glb", "a2.glb")
    r = client.post("/admin/assets/a1.glb/delete", json={"confirm": True}).json()
    assert r["ok"] is False and "tombstone" in r["error"]
    r = client.post("/admin/assets/a2.glb/delete", json={"confirm": True}).json()
    assert r["ok"] and srv.library.get("a2.glb") is None
    import sqlite3
    snap = sqlite3.connect(r["snapshot"])
    assert snap.execute("SELECT label FROM assets WHERE id='a2.glb'").fetchone() == ("oak v2",), \
        "the snapshot holds the row as it was before the delete"


def test_admin_snapshots_are_pruned_to_the_newest(srv, client, monkeypatch):
    monkeypatch.setattr(srv, "_SNAPSHOT_KEEP", 2)
    paths = [client.post("/admin/snapshot", json={"why": "bulk job"}).json()["snapshot"] for _ in range(3)]
    from pathlib import Path
    assert "library-bulk-job-" in paths[0]
    assert [Path(p).exists() for p in paths] == [False, True, True]


def test_admin_import_catalogs_for_the_owner_and_leaves_existing_bytes_alone(srv, client):
    from conftest import TINY_PNG
    q = {"filename": "sunset.png", "owner": "bob/agents/outdoor"}
    r = client.post("/admin/assets/import", params=q, content=TINY_PNG).json()
    assert r["ok"] and r["kind"] == "image" and not r.get("existing")
    assert srv.library.get(r["id"])["scope"] == "bob/agents/outdoor"
    again = client.post("/admin/assets/import", params={**q, "owner": "alice"}, content=TINY_PNG).json()
    assert again["existing"] and again["owner"] == "bob/agents/outdoor"
    assert srv.library.get(r["id"])["scope"] == "bob/agents/outdoor", "an import never re-owns a row"
    assert client.post("/admin/assets/import", params={**q, "owner": "../x"}, content=TINY_PNG).json()["ok"] is False
    bad = client.post("/admin/assets/import", params={**q, "filename": "notes.txt"}, content=b"hello").json()
    assert bad["ok"] is False


def test_admin_polypizza_lists_previews_and_imports_without_placing(srv, client, tmp_path):
    from conjure.assets import AssetResolver
    srv.resolver = AssetResolver(None, srv.ASSET_CACHE, local_dir=_poly_collection(tmp_path / "pp"))
    r = client.get("/admin/polypizza").json()
    assert r["ok"] and r["all"] == 3 and r["imported"] == 0
    cid = next(m["cid"] for m in r["rows"] if m["title"] == "Beagle")
    assert client.get("/admin/polypizza/file", params={"cid": cid}).content.endswith(b"beagle")
    n = len(_entities(client))
    imp = client.post("/admin/polypizza/import", json={"cid": cid, "owner": "bob/agents/outdoor"}).json()
    assert imp["ok"] and srv.library.get(imp["id"])["scope"] == "bob/agents/outdoor"
    assert len(_entities(client)) == n, "importing is not placing"
    r = client.get("/admin/polypizza", params={"which": "missing"}).json()
    assert r["imported"] == 1 and "Beagle" not in [m["title"] for m in r["rows"]]
    again = client.post("/admin/polypizza/import", json={"cid": cid, "owner": "alice"}).json()
    assert again["existing"] and again["owner"] == "bob/agents/outdoor"


def test_admin_retarget_makes_one_clip_once_for_the_figures_owner(srv, client, monkeypatch):
    import conjure.retarget as rt
    calls = []

    def fake(clip_bytes, fig_bytes, report=None):
        calls.append(1)
        return rt.Retargeted(b"glTF-rewritten" + bytes(len(calls)), bones=21, times=10, dropped=3,
                             notes=["the skirt does not move"])
    monkeypatch.setattr(rt, "retarget_clip", fake)
    srv.library.upsert("fig.glb", kind="model", scope="bob/agents/outdoor", label="Fig", attributes={"rig_sig": "s1"})
    srv.library.upsert("c.glb", kind="animation", scope="daniel/agents/builder", label="1_idle",
                       filename="c.glb", attributes={"rig_sig": "s2", "duration_s": 5})
    srv.library.upsert("v.mp3", kind="audio", label="voice")
    srv.library.add_relation("c.glb", "v.mp3", "voiced_by")
    _blob(srv, "fig.glb"); _blob(srv, "c.glb")
    r = client.post("/admin/assets/fig.glb/retarget", json={"clip": "c.glb"}).json()
    assert r["ok"] and not r["existing"] and r["notes"] == ["the skirt does not move"] and r["voice"] == "v.mp3"
    made = srv.library.get(r["id"])
    assert made["scope"] == "bob/agents/outdoor", "the retarget belongs with the figure that plays it"
    assert json.loads(made["attributes"])["retargeted_from"] == "c.glb"
    again = client.post("/admin/assets/fig.glb/retarget", json={"clip": "c.glb"}).json()
    assert again["existing"] and again["id"] == r["id"] and len(calls) == 1, "made once, then looked up"
    srv.library.upsert("same.glb", kind="animation", label="x", attributes={"rig_sig": "s1"})
    assert client.post("/admin/assets/fig.glb/retarget", json={"clip": "same.glb"}).json()["ok"] is False
    srv.library.upsert("tamaki.glb", kind="model", label="Tamaki", attributes={})
    r = client.post("/admin/assets/tamaki.glb/retarget", json={"clip": "c.glb"}).json()
    assert r["ok"] is False and "humanoid map" in r["error"]


def test_admin_stale_retargets_are_listed_then_removed_behind_a_snapshot(srv, client):
    from conjure.retarget import RETARGET_REV
    srv.library.upsert("src.glb", kind="animation", label="1_idle", attributes={"rig_sig": "s2"})
    srv.library.upsert("old.glb", kind="animation", label="1_idle (s1)",
                       attributes={"rig_sig": "s1", "retargeted_from": "src.glb", "retarget_rev": 2})
    srv.library.upsert("nosig.glb", kind="animation", label="1_idle ()",
                       attributes={"rig_sig": "", "retargeted_from": "src.glb", "retarget_rev": RETARGET_REV})
    srv.library.upsert("ok.glb", kind="animation", label="1_idle (s3)",
                       attributes={"rig_sig": "s3", "retargeted_from": "src.glb", "retarget_rev": RETARGET_REV})
    r = client.get("/admin/retargets").json()
    assert r["total"] == 3 and {x["id"] for x in r["stale"]} == {"old.glb", "nosig.glb"}
    assert "older converter" in next(x["why"] for x in r["stale"] if x["id"] == "old.glb")
    assert "older converter" in client.get("/admin/assets/old.glb").json()["stale_retarget"]
    assert client.get("/admin/assets/ok.glb").json()["stale_retarget"] is None
    gone = client.post("/admin/retargets/remove").json()
    assert gone["removed"] == 2 and gone["snapshot"]
    assert srv.library.get("old.glb") is None and srv.library.get("ok.glb") and srv.library.get("src.glb")


def test_admin_places_lists_a_users_worlds_and_live_switches_to_one(srv, client):
    scope = "alice/agents/builder"
    _seed_worlds(srv, scope, "w1", "w2")
    r = client.get("/admin/places", params={"user": "alice"}).json()
    (agent,) = r["agents"]
    assert agent["scope"] == scope
    names = [w["name"] for sn in agent["sessions"] for w in sn["worlds"]]
    assert {"w1", "w2"} <= set(names)
    sid = agent["sessions"][0]["id"]
    wid = next(w["id"] for sn in agent["sessions"] for w in sn["worlds"] if w["name"] == "w2")
    live = client.post("/admin/live", json={"scope": scope, "session": sid, "world": wid}).json()
    assert live["ok"] and live["live"]["scope"] == scope and live["live"]["world_id"] == wid
    again = client.post("/admin/live", json={"scope": scope, "session": sid, "world": wid}).json()
    assert again["unchanged"]
    assert client.post("/admin/live", json={"scope": scope, "session": "nope", "world": wid}).json()["ok"] is False
    assert client.post("/admin/live", json={"scope": "alice", "session": sid, "world": wid}).json()["ok"] is False
    assert client.get("/admin/places", params={"user": "../x"}).json()["ok"] is False


def test_admin_place_puts_a_model_in_the_live_world_sharing_it_with_that_agent(srv, client, tmp_path):
    """ops §7.7: an asset the live agent cannot see is granted to it first, then placed; a real person's
    avatar is never shared across scopes; a clip is not placed on its own."""
    (tmp_path / "other.glb").write_bytes(b"glTF" + bytes(8))
    srv.library.upsert("other.glb", kind="model", scope="bob/agents/builder", public=0, label="bob's chair")
    live = srv.active_scope
    assert live not in srv.library.owners("other.glb")
    r = client.post("/admin/assets/other.glb/place", json={}).json()
    assert r["ok"] is True and r["granted_to"] == live
    assert live in srv.library.owners("other.glb")
    assert any(e["id"] == r["id"] for e in _entities(client))
    srv.gaze["alice"] = {"origin": [1.0, 1.6, 0.0], "forward": [0.0, -0.5, -1.0], "right": [1, 0, 0], "up": [0, 1, 0]}
    near = client.post("/admin/assets/other.glb/place", json={"near": "alice", "distance": 2}).json()
    ent = next(e for e in _entities(client) if e["id"] == near["id"])
    assert near["granted_to"] is None, "already shared"
    assert abs(ent["transform"]["position"][0] - 1.0) < 1e-6 and abs(ent["transform"]["position"][2] + 2.0) < 1e-6
    assert client.get("/admin/viewers").json()["viewers"] == ["alice"]
    assert client.post("/admin/assets/other.glb/place", json={"near": "nobody"}).json()["ok"] is False
    srv.library.upsert("her.glb", kind="model", scope="bob/agents/builder", public=0, label="her",
                       attributes={"real_person": True})
    (tmp_path / "her.glb").write_bytes(b"glTF" + bytes(8))
    refused = client.post("/admin/assets/her.glb/place", json={}).json()
    assert refused["ok"] is False and "real person" in refused["error"]
    assert live not in srv.library.owners("her.glb")
    srv.library.upsert("a-clip.glb", kind="clip", scope=live, public=1, label="wave")
    assert "figure" in client.post("/admin/assets/a-clip.glb/place", json={}).json()["error"]


def test_admin_restore_puts_a_snapshot_back_after_saying_what_changes(srv, client, tmp_path):
    """ops §7.8: plan first; the restore snapshots the current state, then replaces the catalog live."""
    (tmp_path / "keep.glb").write_bytes(b"glTF" + bytes(8))
    srv.library.upsert("keep.glb", kind="model", scope=srv.active_scope, public=1, label="keep")
    srv.library.upsert("gone.glb", kind="model", scope=srv.active_scope, public=1, label="will be deleted")
    name = Path(client.post("/admin/snapshot", json={"why": "test"}).json()["snapshot"]).name
    client.post("/admin/assets/gone.glb/delete", json={"confirm": True})
    srv.library.upsert("new.glb", kind="model", scope=srv.active_scope, public=1, label="made since")
    listed = client.get("/admin/snapshots").json()["snapshots"]
    assert name in [x["name"] for x in listed]
    plan = client.post("/admin/snapshots/restore", json={"name": name}).json()["plan"]
    assert plan["back"] == 1 and plan["dropped"] == 1 and plan["back_without_file"] == 1
    assert srv.library.get("gone.glb") is None, "a plan changes nothing"
    r = client.post("/admin/snapshots/restore", json={"name": name, "confirm": True}).json()
    assert r["ok"] and "before-restore" in r["snapshot"]
    assert srv.library.get("gone.glb")["label"] == "will be deleted"
    assert srv.library.get("new.glb") is None
    assert client.post("/library/search", json={"query": "will be deleted"}).json()["ok"] is not False
    undo = client.post("/admin/snapshots/restore", json={"name": Path(r["snapshot"]).name, "confirm": True}).json()
    assert undo["ok"] and srv.library.get("new.glb") is not None, "a restore is itself undoable"
    for bad in ("../library.db", "library.db", "x.db"):
        assert client.post("/admin/snapshots/restore", json={"name": bad}).json()["ok"] is False
    junk = Path(name).with_name("library-junk-20260101-000000-abcd.db")
    (srv.library.path.parent / "snapshots" / junk.name).write_bytes(b"not sqlite at all, not at all")
    assert client.post("/admin/snapshots/restore", json={"name": junk.name}).json()["ok"] is False


def test_admin_share_grants_and_unshares_but_never_the_creator_or_a_real_person_across_users(srv, client):
    srv.library.upsert("lamp.glb", kind="model", scope="alice/agents/builder", public=0, label="lamp")
    r = client.post("/admin/assets/lamp.glb/update", json={"share": "alice/agents/claude"}).json()
    assert r["ok"] and r["owners"] == ["alice/agents/builder", "alice/agents/claude"]
    assert client.post("/admin/assets/lamp.glb/update", json={"share": "alice"}).json()["ok"] is False
    r = client.post("/admin/assets/lamp.glb/update", json={"unshare": "alice/agents/claude"}).json()
    assert r["owners"] == ["alice/agents/builder"]
    assert "creating scope" in client.post("/admin/assets/lamp.glb/update",
                                           json={"unshare": "alice/agents/builder"}).json()["error"]
    srv.library.upsert("her2.glb", kind="model", scope="alice/agents/builder", public=0, label="her",
                       attributes={"real_person": True})
    assert client.post("/admin/assets/her2.glb/update", json={"share": "alice/agents/claude"}).json()["ok"]
    bad = client.post("/admin/assets/her2.glb/update", json={"share": "bob/agents/claude"}).json()
    assert bad["ok"] is False and "real person" in bad["error"]


def test_admin_bulk_tags_publishes_and_deletes_a_selection_behind_one_snapshot(srv, client):
    sc = "alice/agents/builder"
    for i in ("b1.glb", "b2.glb", "b3.glb"):
        srv.library.upsert(i, kind="model", scope=sc, public=0, label=i, tags="old, keep")
    srv.library.upsert("rp.glb", kind="model", scope=sc, public=0, label="her", attributes={"real_person": True})
    snaps = lambda: len(list((srv.library.path.parent / "snapshots").glob("library-*.db")))
    before = snaps()
    r = client.post("/admin/assets/bulk", json={"ids": ["b1.glb", "b2.glb", "rp.glb"], "action": "update",
                                                "tags_add": "new", "tags_remove": "OLD", "public": True}).json()
    assert r["ok"] and r["changed"] == 3 and snaps() == before + 1
    assert srv.library.get("b1.glb")["tags"] == "keep, new" and srv.library.get("b1.glb")["public"] == 1
    assert srv.library.get("rp.glb")["public"] == 0, "a real person is skipped, never published"
    assert [x["why"] for x in r["skipped"]] == ["a real person's avatar is never public"]
    plan = client.post("/admin/assets/bulk", json={"ids": ["b1.glb", "b2.glb", "nope"], "action": "delete"}).json()["plan"]
    assert plan["delete"] == 2 and plan["kinds"] == {"model": 2} and plan["skipped"][0]["id"] == "nope"
    assert srv.library.get("b1.glb") is not None, "a plan changes nothing"
    done = client.post("/admin/assets/bulk", json={"ids": ["b1.glb", "b2.glb"], "action": "delete", "confirm": True}).json()
    assert done["deleted"] == 2 and "bulk-delete-2" in done["snapshot"]
    assert srv.library.get("b1.glb") is None and srv.library.get("b3.glb") is not None
    assert client.post("/admin/assets/bulk", json={"ids": [], "action": "delete"}).json()["ok"] is False
    assert client.post("/admin/assets/bulk", json={"ids": ["b3.glb"], "action": "update"}).json()["ok"] is False


def test_admin_search_runs_the_directors_search_as_one_agent_with_its_tier(srv, client):
    sc = "alice/agents/builder"
    srv.library.upsert("oak.glb", kind="model", scope=sc, public=0, label="oak tree", query="an oak tree")
    srv.library.upsert("pine.glb", kind="model", scope=sc, public=0, label="pine tree", query="a pine tree")
    srv.library.upsert("bob-oak.glb", kind="model", scope="bob/agents/builder", public=0, label="oak tree")
    client.post("/update_asset", json={"id": "pine.glb", "scope": sc, "reject_for": "tree"})
    r = client.get("/admin/search", params={"q": "an oak tree", "scope": sc}).json()
    assert r["ok"] and r["tier"] == "strong"
    ids = [x["id"] for x in r["rows"]]
    assert ids[0] == "oak.glb" and r["rows"][0]["match"] == "exact"
    assert "bob-oak.glb" not in ids, "another user's private asset is outside this agent's wall"
    t = client.get("/admin/search", params={"q": "tree", "scope": sc}).json()
    assert "pine.glb" in t["rejected"] and "pine.glb" not in [x["id"] for x in t["rows"]]
    assert client.get("/admin/search", params={"q": "x", "scope": "alice"}).json()["ok"] is False
