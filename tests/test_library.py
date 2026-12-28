"""AssetLibrary — the durable asset catalog (docs/asset-library-plan.md, Phase 0)."""

from __future__ import annotations

import io
import json

import pytest
from PIL import Image

from conjure.library import AssetLibrary, normalize


def _lib(tmp_path):
    return AssetLibrary(tmp_path / "library.db")


def test_upsert_and_get_roundtrips_fields(tmp_path):
    lib = _lib(tmp_path)
    lib.upsert("a.png", kind="image", source="cache://a.png", filename="a.png",
               label="a red dragon", prompt="a red dragon", provider="Gemini", model="m",
               width=4, height=4, params={"op": "generate", "transparent": False})
    rec = lib.get("a.png")
    assert rec["kind"] == "image" and rec["provider"] == "Gemini" and rec["prompt"] == "a red dragon"
    assert json.loads(rec["params_json"]) == {"op": "generate", "transparent": False}
    assert rec["use_count"] == 0 and rec["created_at"] == rec["last_used"]


def test_partial_update_does_not_clobber_existing_fields(tmp_path):
    lib = _lib(tmp_path)
    lib.upsert("a.png", kind="image", prompt="a red dragon", provider="Gemini")
    lib.upsert("a.png", embed_model="siglip", embed_dim=1152)  # later partial write
    rec = lib.get("a.png")
    assert rec["prompt"] == "a red dragon" and rec["provider"] == "Gemini"  # preserved
    assert rec["embed_model"] == "siglip" and rec["embed_dim"] == 1152


def test_attributes_merge_does_not_drop_existing_keys(tmp_path):
    lib = _lib(tmp_path)
    lib.upsert("m.glb", kind="model", attributes={"tris": 900, "bbox_min": [0, 0, 0]})
    lib.upsert("m.glb", attributes={"tris": 1200})       # later partial write
    attrs = json.loads(lib.get("m.glb")["attributes"])
    assert attrs == {"tris": 1200, "bbox_min": [0, 0, 0]}  # tris updated, bbox preserved


def test_annotate_sets_curation_and_is_searchable(tmp_path):
    lib = _lib(tmp_path)
    lib.upsert("s.png", kind="skybox", prompt="a neon cityscape")
    assert lib.annotate("s.png", note="my favorite city skybox", favorite=True, rating=5)
    rec = lib.get("s.png")
    assert rec["notes"] == "my favorite city skybox" and rec["favorite"] == 1 and rec["rating"] == 5
    # the note's words are now findable even though the prompt never said "favorite"
    assert any(h["id"] == "s.png" for h in lib.search("favorite skybox"))


def test_annotate_unknown_asset_returns_false(tmp_path):
    assert _lib(tmp_path).annotate("nope.png", note="x") is False


def test_alias_is_authoritative_override_in_search(tmp_path):
    lib = _lib(tmp_path)
    lib.upsert("rex.glb", kind="model", label="Shiba Inu", query="shiba inu")
    lib.upsert("other.glb", kind="model", label="dog", query="dog")  # would win an exact match
    lib.annotate("rex.glb", default_for="dog")
    hits = lib.search("dog")
    assert hits[0]["id"] == "rex.glb" and hits[0]["match"] == "alias"  # alias beats the exact "dog"
    assert lib.resolve_alias("Dog") == "rex.glb"                       # normalized lookup


def test_touch_bumps_recency_and_count(tmp_path):
    lib = _lib(tmp_path)
    lib.upsert("a.png", kind="image", prompt="x")
    before = lib.get("a.png")
    lib.touch("a.png")
    after = lib.get("a.png")
    assert after["use_count"] == 1 and after["last_used"] >= before["last_used"]


def test_exact_match_takes_precedence_and_normalizes(tmp_path):
    lib = _lib(tmp_path)
    lib.upsert("a.png", kind="image", label="Oak Tree", prompt="Oak Tree")
    hits = lib.search("  oak   tree ")  # case/whitespace-insensitive
    assert hits and hits[0]["id"] == "a.png" and hits[0]["match"] == "exact"
    assert normalize("  Oak   Tree ") == "oak tree"


def test_fts_matches_on_keyword_overlap(tmp_path):
    lib = _lib(tmp_path)
    lib.upsert("a.png", kind="image", label="a big oak tree on a hill", prompt="a big oak tree on a hill")
    hits = lib.search("oak tree")           # not an exact label match
    assert any(h["id"] == "a.png" and h["match"] == "fts" for h in hits)


def test_search_filters_by_kind(tmp_path):
    lib = _lib(tmp_path)
    lib.upsert("a.png", kind="image", label="dragon", prompt="dragon")
    lib.upsert("d.glb", kind="model", label="dragon", query="dragon")
    assert [h["id"] for h in lib.search("dragon", kind="model")] == ["d.glb"]


def test_relations_are_unique(tmp_path):
    lib = _lib(tmp_path)
    lib.add_relation("b.png", "a.png", "derived_from")
    lib.add_relation("b.png", "a.png", "derived_from")  # idempotent
    rows = lib._db.execute("SELECT COUNT(*) FROM relations").fetchone()[0]
    assert rows == 1


def test_find_tiers_exact_and_alias_strong_fts_weak_none(tmp_path):
    lib = _lib(tmp_path)
    lib.upsert("oak.glb", kind="model", label="Oak Tree", query="oak tree")
    lib.upsert("hill.glb", kind="model", label="a big oak on a hill", query="a big oak on a hill")
    assert lib.find("oak tree")["confidence_tier"] == "strong"        # exact intent match
    assert lib.find("zebra unicorn")["confidence_tier"] == "none"     # nothing
    # "oak" matches the hill model on FTS but nothing exactly → weak
    weak = lib.find("oak")
    assert weak["confidence_tier"] == "weak" and any(c["id"] == "hill.glb" for c in weak["candidates"])
    lib.set_alias("tree", "oak.glb")
    assert lib.find("tree")["confidence_tier"] == "strong"            # alias is authoritative


def test_find_excludes_rejected_assets(tmp_path):
    lib = _lib(tmp_path)
    lib.upsert("xwing.glb", kind="model", label="X-Wing", query="starship enterprise")  # wrong fetch
    assert any(c["id"] == "xwing.glb" for c in lib.find("starship enterprise")["candidates"])
    lib.reject("xwing.glb", "starship enterprise")
    res = lib.find("starship enterprise")
    assert not any(c["id"] == "xwing.glb" for c in res["candidates"]) and res["confidence_tier"] == "none"


def test_find_more_like_this_via_query_vec(tmp_path):
    lib = _lib(tmp_path)
    if not lib.has_vectors:
        pytest.skip("sqlite-vec not available")
    for aid, vec in [("a.png", [1.0, 0.0]), ("b.png", [0.0, 1.0])]:
        lib.upsert(aid, kind="image", prompt=aid)
        lib.add_embedding(aid, vec, "fake")
    res = lib.find(query_vec=[0.96, 0.05])           # image-only query, no text
    assert res["candidates"][0]["id"] == "a.png" and res["candidates"][0]["match"] == "vector"
    assert res["confidence_tier"] == "weak"          # semantic-only → weak (no exact/alias)


def test_assets_missing_caption_targets_bare_visual_assets(tmp_path):
    lib = _lib(tmp_path)
    lib.upsert("bare.png", kind="image")                           # no label → needs a caption
    lib.upsert("labeled.png", kind="image", label="a red dragon")  # has one → skip
    lib.upsert("m.glb", kind="model", label="Oak Tree")            # model (has a title) → skip
    ids = {a["id"] for a in lib.assets_missing_caption(("image", "skybox", "grounded_skybox", "photo"))}
    assert ids == {"bare.png"}


def test_retag_wide_images_as_skyboxes(tmp_path):
    lib = _lib(tmp_path)
    lib.upsert("pano.png", kind="image", width=2100, height=900, prompt="a sunset beach")  # 2.33:1
    lib.upsert("square.png", kind="image", width=512, height=512, prompt="a cat")          # 1:1
    if lib.has_vectors:
        lib.add_embedding("pano.png", [1.0, 0.0], "fake")
    assert lib.retag_skyboxes() == 1
    assert lib.get("pano.png")["kind"] == "skybox"      # wide → skybox
    assert lib.get("square.png")["kind"] == "image"     # square stays an image
    if lib.has_vectors:                                  # vector's kind metadata fixed in place
        assert any(h["id"] == "pano.png" for h in lib.vector_search([1.0, 0.0], kind="skybox"))


def test_update_enforces_scope_and_syncs_kind(tmp_path):
    lib = _lib(tmp_path)
    lib.upsert("m.png", kind="skybox", scope="private/builder", label="beach")
    if lib.has_vectors:
        lib.add_embedding("m.png", [1.0, 0.0], "fake")
    ok, err = lib.update("m.png", scope="private/dm", kind="grounded_skybox")
    assert not ok and "scope" in err                              # wrong scope refused
    ok, _ = lib.update("m.png", scope="private/builder", kind="grounded_skybox", favorite=True)
    assert ok
    rec = lib.get("m.png")
    assert rec["kind"] == "grounded_skybox" and rec["favorite"] == 1
    if lib.has_vectors:                                           # vector's kind metadata synced too
        assert any(h["id"] == "m.png" for h in lib.vector_search([1.0, 0.0], kind="grounded_skybox"))


def test_delete_cleans_up_row_alias_relation_and_vector(tmp_path):
    lib = _lib(tmp_path)
    lib.upsert("a.png", kind="image", prompt="x")
    lib.set_alias("dog", "a.png")
    lib.add_relation("b.png", "a.png", "derived_from")
    if lib.has_vectors:
        lib.add_embedding("a.png", [1.0, 0.0], "fake")
    ok, _ = lib.delete("a.png")
    assert ok and lib.get("a.png") is None
    assert lib.resolve_alias("dog") is None                       # alias removed
    rel = lib._db.execute("SELECT COUNT(*) FROM relations WHERE from_id='a.png' OR to_id='a.png'").fetchone()[0]
    assert rel == 0                                               # relations removed
    if lib.has_vectors:
        assert not lib.vector_search([1.0, 0.0])                  # vector removed


def test_query_is_scoped_and_select_only(tmp_path):
    lib = _lib(tmp_path)
    lib.upsert("a.png", kind="image", scope="daniel/agents/builder", label="mine")
    lib.upsert("b.png", kind="image", scope="friend/agents/builder", label="theirs", public=0)
    rows = lib.query("SELECT id FROM assets", scope="daniel/agents/builder")
    assert [r["id"] for r in rows] == ["a.png"]                   # my scope; friend's PRIVATE row hidden
    import pytest as _pytest
    with _pytest.raises(ValueError):
        lib.query("DELETE FROM assets", scope="daniel/agents/builder")  # writes rejected
    with _pytest.raises(ValueError):
        lib.query("SELECT * FROM main.assets", scope="daniel/agents/builder")  # bypass rejected


def test_update_sets_public_and_is_scope_checked(tmp_path):
    lib = _lib(tmp_path)
    me, friend = "daniel/agents/builder", "friend/agents/builder"
    lib.upsert("mine.png", kind="image", scope=me, label="bridge", query="bridge")
    lib.upsert("theirs.png", kind="image", scope=friend, label="theirs")
    # make my asset private → it drops out of another scope's reads
    ok, err = lib.update("mine.png", scope=me, public=False)
    assert ok and err is None and lib.get("mine.png")["public"] == 0
    assert "mine.png" not in {r["id"] for r in lib.query("SELECT id FROM assets", scope=friend)}
    # share it again
    lib.update("mine.png", scope=me, public=True)
    assert "mine.png" in {r["id"] for r in lib.query("SELECT id FROM assets", scope=friend)}
    # I can't change someone else's asset (only shows up via public reads)
    ok, err = lib.update("theirs.png", scope=me, public=False)
    assert not ok and "scope" in err


def test_reads_return_own_scope_plus_public(tmp_path):
    """Cross-scope public reads (co-location §8a): a caller sees its own rows + any user's public rows,
    but never another scope's private rows — across query/search/find."""
    lib = _lib(tmp_path)
    me, friend = "daniel/agents/builder", "friend/agents/builder"
    lib.upsert("mine_pub.glb", kind="model", scope=me, label="my oak", query="oak tree")
    lib.upsert("mine_priv.glb", kind="model", scope=me, label="my secret oak", query="oak tree", public=0)
    lib.upsert("friend_pub.glb", kind="model", scope=friend, label="friend oak", query="oak tree")
    lib.upsert("friend_priv.glb", kind="model", scope=friend, label="friend secret oak", query="oak tree", public=0)

    visible = {r["id"] for r in lib.query("SELECT id FROM assets", scope=me)}
    assert visible == {"mine_pub.glb", "mine_priv.glb", "friend_pub.glb"}   # friend's private excluded

    found = {c["id"] for c in lib.find("oak tree", scope=me)["candidates"]}
    assert "friend_pub.glb" in found and "friend_priv.glb" not in found and "mine_priv.glb" in found


def test_assets_are_hard_scoped_to_their_agent(tmp_path):
    """The agent segment is an absolute wall: a `builder` caller never sees an `outdoor` asset — even
    a PUBLIC one — across query/search/find; but same-agent, cross-user public still shows."""
    lib = _lib(tmp_path)
    builder, outdoor = "daniel/agents/builder", "daniel/agents/outdoor"
    friend_builder = "friend/agents/builder"
    lib.upsert("b.glb", kind="model", scope=builder, label="oak", query="oak tree")            # own
    lib.upsert("o.glb", kind="model", scope=outdoor, label="oak", query="oak tree")            # other agent, public
    lib.upsert("fb.glb", kind="model", scope=friend_builder, label="oak", query="oak tree")    # other user, same agent, public

    q = {r["id"] for r in lib.query("SELECT id FROM assets", scope=builder)}
    assert q == {"b.glb", "fb.glb"}                       # own + same-agent public; NOT o.glb (other agent)

    s = {h["id"] for h in lib.search("oak tree", scope=builder)}
    assert "o.glb" not in s and {"b.glb", "fb.glb"} <= s

    f = {c["id"] for c in lib.find("oak tree", scope=builder)["candidates"]}
    assert "o.glb" not in f and {"b.glb", "fb.glb"} <= f

    # …and the wall is symmetric: outdoor sees only its own agent's assets.
    assert {r["id"] for r in lib.query("SELECT id FROM assets", scope=outdoor)} == {"o.glb"}


def test_vector_search_is_walled_by_agent(tmp_path):
    lib = _lib(tmp_path)
    if not lib.has_vectors:
        pytest.skip("sqlite-vec not available")
    lib.upsert("b.png", kind="image", scope="daniel/agents/builder", prompt="x")
    lib.upsert("o.png", kind="image", scope="daniel/agents/outdoor", prompt="x")   # other agent, public
    lib.add_embedding("b.png", [1.0, 0.0, 0.0], "fake")
    lib.add_embedding("o.png", [1.0, 0.0, 0.0], "fake")                            # identical vector
    hits = {h["id"] for h in lib.vector_search([1.0, 0.0, 0.0], scope="daniel/agents/builder", limit=5)}
    assert hits == {"b.png"}                              # outdoor's public asset is walled off


def test_agent_of_extracts_the_agent_segment():
    from conjure.config import agent_of
    assert agent_of("daniel/agents/builder") == "builder"
    assert agent_of("friend/agents/outdoor") == "outdoor"
    assert agent_of("legacy-no-agents") == "legacy-no-agents"   # no /agents/ → matches only itself
    assert agent_of("") == ""


def test_vector_search_returns_nearest_and_records_space(tmp_path):
    lib = _lib(tmp_path)
    if not lib.has_vectors:
        pytest.skip("sqlite-vec not available")
    for aid in ("a.png", "b.png", "c.png"):
        lib.upsert(aid, kind="image", prompt=aid)
    lib.add_embedding("a.png", [1.0, 0.0, 0.0], "fake")
    lib.add_embedding("b.png", [0.9, 0.1, 0.0], "fake")
    lib.add_embedding("c.png", [0.0, 0.0, 1.0], "fake")
    hits = lib.vector_search([1.0, 0.0, 0.0], limit=2)
    assert [h["id"] for h in hits] == ["a.png", "b.png"] and hits[0]["match"] == "vector"
    assert hits[0]["distance"] <= hits[1]["distance"]
    rec = lib.get("a.png")
    assert rec["embed_model"] == "fake" and rec["embed_dim"] == 3   # space recorded for comparability


def test_vector_search_filters_by_kind(tmp_path):
    lib = _lib(tmp_path)
    if not lib.has_vectors:
        pytest.skip("sqlite-vec not available")
    lib.upsert("img.png", kind="image", prompt="x")
    lib.upsert("mdl.glb", kind="model", query="x")
    lib.add_embedding("img.png", [1.0, 0.0], "fake")
    lib.add_embedding("mdl.glb", [1.0, 0.0], "fake")
    assert [h["id"] for h in lib.vector_search([1.0, 0.0], kind="model")] == ["mdl.glb"]


def test_transparent_column_roundtrips(tmp_path):
    lib = _lib(tmp_path)
    lib.upsert("op.png", kind="image", filename="op.png", label="opaque", transparent=0)
    lib.upsert("tr.png", kind="image", filename="tr.png", label="cutout", transparent=1)
    lib.upsert("un.png", kind="image", filename="un.png", label="unchecked")  # transparent stays NULL
    assert lib.get("tr.png")["transparent"] == 1
    assert lib.get("op.png")["transparent"] == 0
    assert lib.get("un.png")["transparent"] is None


def test_a_superseded_asset_hands_its_LINKS_to_the_one_that_replaced_it(tmp_path):
    """An id is a content address, so re-converting a capture writes different bytes and a NEW row while
    the old one stays. Seen live: the roughness fix changed `Teacher_v1` and `bride_ready`, and the
    catalog held two of each with a search returning both.

    Relations MOVE rather than copy. A figure carries 21 `shipped_with` edges keyed to its model id, and
    leaving them on the tombstone would make `dir --with` answer twice for one figure."""
    lib = AssetLibrary(tmp_path / "library.db")
    S = "daniel/agents/builder"
    lib.upsert("old.glb", kind="model", label="jane", scope=S, source="cache://old.glb")
    lib.upsert("new.glb", kind="model", label="jane", scope=S, source="cache://new.glb")
    lib.upsert("clip.glb", kind="animation", label="1_idle", scope=S, source="cache://clip.glb")
    lib.upsert("set:j", kind="set", label="jane-set", scope=S, source="capture://jane")
    lib.add_relation("old.glb", "clip.glb", "shipped_with")
    lib.add_relation("old.glb", "set:j", "part_of")

    ok, err = lib.supersede("old.glb", "new.glb")
    assert ok and err is None
    assert [r["id"] for r in lib.related("new.glb", "shipped_with")] == ["clip.glb"]
    assert lib.related("old.glb", "shipped_with") == [], "moved, not copied"
    assert [r["id"] for r in lib.related("new.glb", "part_of")] == ["set:j"]


def test_a_superseded_row_is_a_TOMBSTONE_not_a_deletion(tmp_path):
    """Three reasons, all pointing one way. The bytes are still on disk and a world that placed them
    still renders, so dropping the row leaves a live entity with geometry and no title, licence or
    attributes. `delete()` removes relations, which is exactly what supersession carries forward. And
    identity above the bytes is an inference, so being wrong has to be cheap."""
    lib = AssetLibrary(tmp_path / "library.db")
    S = "daniel/agents/builder"
    for i in ("old.glb", "new.glb"):
        lib.upsert(i, kind="model", label="jane", scope=S, source=f"cache://{i}")
    lib.supersede("old.glb", "new.glb")

    assert lib.get("old.glb") is not None, "still addressable BY ID — a placed world points at it"
    assert lib.get("old.glb")["superseded_by"] == "new.glb"
    assert [r["id"] for r in lib.superseded("new.glb")] == ["old.glb"]


def test_a_tombstone_is_reachable_by_id_and_by_NOTHING_else(tmp_path):
    """The predicate lives in `_scope_sql` and the scoped view, not in each caller's SQL, because every
    read goes through one of those two — `dir`, the clip lists, search — and a tombstone surfacing in
    any of them is the bug the column exists to end."""
    lib = AssetLibrary(tmp_path / "library.db")
    S = "daniel/agents/builder"
    for i in ("old.glb", "new.glb"):
        lib.upsert(i, kind="model", label="jane", scope=S, source=f"cache://{i}")
    lib.supersede("old.glb", "new.glb")

    assert [r["id"] for r in lib.query("SELECT id FROM assets WHERE label='jane'",
                                       scope=S, limit=10)] == ["new.glb"]
    assert [r["id"] for r in lib.search("jane", scope=S)] == ["new.glb"]
    assert [r["id"] for r in lib.by_user("daniel")] == ["new.glb"]
    assert lib.count_by_user("daniel") == 1


def test_a_tombstone_does_not_come_back_from_the_VECTOR_stage(tmp_path):
    """The one read that goes through neither `_scope_sql` nor the scoped view. It filters in Python,
    and it was filtering on visibility alone — so a superseded asset stayed a live `find()` candidate
    long after every other reader had stopped returning it. `supersede` deliberately leaves the vector
    row alone (a `revive` would otherwise need re-embedding), which is precisely why the read has to
    ask the row."""
    lib = _lib(tmp_path)
    if not lib.has_vectors:
        pytest.skip("sqlite-vec not available")
    S = "daniel/agents/builder"
    for i in ("old.png", "new.png"):
        lib.upsert(i, kind="image", scope=S, prompt="jane")
        lib.add_embedding(i, [1.0, 0.0, 0.0], "fake")       # identical vectors: both are nearest
    lib.supersede("old.png", "new.png")

    assert [h["id"] for h in lib.vector_search([1.0, 0.0, 0.0], limit=5)] == ["new.png"]
    assert [h["id"] for h in lib.vector_search([1.0, 0.0, 0.0], scope=S, limit=5)] == ["new.png"]
    assert lib.get("old.png") is not None                   # still addressable by id, like every tombstone


def test_supersession_refuses_the_two_cases_that_would_lose_data(tmp_path):
    lib = AssetLibrary(tmp_path / "library.db")
    lib.upsert("a.glb", kind="model", label="a", scope="daniel/agents/builder", source="cache://a.glb")
    assert lib.supersede("a.glb", "a.glb")[0] is False, "an asset cannot supersede itself"
    assert lib.supersede("a.glb", "nope.glb")[0] is False, "nor step aside for something absent"
    assert lib.supersede("nope.glb", "a.glb")[0] is False
    assert lib.get("a.glb")["superseded_by"] is None


def test_migration_v8_to_v9_backfills_embed_provenance_from_the_old_kind_test(tmp_path):
    """v9 records what a vector was derived from, because the index had been inferring it from the
    asset's kind. The backfill has to reproduce the old inference exactly, or the first reindex after
    the upgrade would clear vectors the previous one kept."""
    import sqlite3
    path = tmp_path / "library.db"
    raw = sqlite3.connect(str(path))
    raw.execute("CREATE TABLE assets (id TEXT PRIMARY KEY, kind TEXT, label TEXT, filename TEXT, "
                "scope TEXT, notes TEXT, public INTEGER, transparent INTEGER, superseded_by TEXT, "
                "embed_model TEXT, embed_dim INTEGER)")
    for i, (aid, kind, em) in enumerate((("pic.png", "image", "siglip"),      # visual + embedded
                                         ("old.glb", "model", "siglip"),      # the title vectors v9 keeps sweeping
                                         ("bare.glb", "model", None))):       # never embedded → no provenance
        raw.execute("INSERT INTO assets (id, kind, embed_model) VALUES (?,?,?)", (aid, kind, em))
    raw.execute("PRAGMA user_version = 8")
    raw.commit()
    raw.close()

    lib = AssetLibrary(path)
    assert lib._db.execute("PRAGMA user_version").fetchone()[0] == 9
    assert lib.get("pic.png")["embed_from"] == "image"
    assert lib.get("old.glb")["embed_from"] == "text"
    assert lib.get("bare.glb")["embed_from"] is None, "no vector, nothing to say about its provenance"
    # The sweep sees exactly what the kind test used to see, so the upgrade itself moves nothing.
    assert [a["id"] for a in lib.embedded_from_text()] == ["old.glb"]


def test_migration_v4_to_v9_preserves_data_reworks_scope_and_adds_public(tmp_path):
    """A schema bump must ALTER, never DROP — and v4→v9 cumulatively adds transparent (v5), the public
    flag and user-first scope (v6), many-to-many ownership (v7), the supersession tombstone (v8), and
    embedding provenance (v9)."""
    import sqlite3
    path = tmp_path / "library.db"
    raw = sqlite3.connect(str(path))
    raw.execute("CREATE TABLE assets (id TEXT PRIMARY KEY, kind TEXT, label TEXT, "
                "filename TEXT, scope TEXT, notes TEXT)")
    raw.execute("INSERT INTO assets (id, kind, label, scope, notes) VALUES "
                "('keep.png','image','my dragon','private/builder','my favorite')")
    raw.execute("PRAGMA user_version = 4")
    raw.commit()
    raw.close()

    lib = AssetLibrary(path)                      # opens at v4 → cumulative migrate to v6
    rec = lib.get("keep.png")
    assert rec is not None and rec["label"] == "my dragon" and rec["notes"] == "my favorite"
    assert "transparent" in rec and rec["transparent"] is None     # v4→v5 column
    assert rec["public"] == 1                                      # v5→v6 flag, default public
    assert rec["scope"] == "daniel/agents/builder"                 # v5→v6 user-first scope rewrite
    assert rec["superseded_by"] is None                             # v7→v8 tombstone column
    assert rec["embed_from"] is None                                # v8→v9: never embedded, so unset
    assert lib._db.execute("PRAGMA user_version").fetchone()[0] == 9
    # v6→v7: the single owner is backfilled as the first row, so nothing changes for anyone until a
    # second owner is granted.
    owners = lib._db.execute("SELECT scope FROM asset_scopes WHERE asset_id='keep.png'").fetchall()
    assert [r["scope"] for r in owners] == ["daniel/agents/builder"]


# ---------------------------------------------------------------- ownership by more than one agent


def _visible(lib, text, scope):
    return [r["id"] for r in lib.search(text, scope=scope)]


def test_a_second_agent_can_be_granted_an_asset_without_copying_the_bytes(tmp_path):
    """An asset id is a CONTENT ADDRESS — the id is the bytes — so two agents cannot hold the same
    asset under two rows. Ownership is a join table instead, and a transfer is a grant plus a revoke
    (decisions.md §26)."""
    lib = _lib(tmp_path)
    lib.upsert("x.glb", kind="model", label="a dragon",
               scope="daniel/agents/builder", public=0, source="cache://x.glb")

    assert _visible(lib, "dragon", "daniel/agents/builder") == ["x.glb"]
    assert _visible(lib, "dragon", "daniel/agents/curator") == [], \
        "a private asset is invisible to another agent until it is granted"

    assert lib.grant("x.glb", "daniel/agents/curator")
    assert _visible(lib, "dragon", "daniel/agents/curator") == ["x.glb"], "and visible once it is"
    assert _visible(lib, "dragon", "daniel/agents/builder") == ["x.glb"], \
        "without taking it from the original owner"
    assert lib.owners("x.glb") == ["daniel/agents/builder", "daniel/agents/curator"]


def test_transfer_is_grant_then_revoke(tmp_path):
    lib = _lib(tmp_path)
    lib.upsert("y.glb", kind="model", label="a castle",
               scope="daniel/agents/builder", public=0, source="cache://y.glb")
    assert lib.transfer("y.glb", "daniel/agents/builder", "daniel/agents/curator")
    assert lib.owners("y.glb") == ["daniel/agents/curator"]
    assert _visible(lib, "castle", "daniel/agents/curator") == ["y.glb"]
    # The row's creating scope is untouched — it is provenance, not permission.
    assert lib.get("y.glb")["scope"] == "daniel/agents/builder"


def test_a_grant_does_not_cross_the_agent_wall(tmp_path):
    """The wall is per-AGENT and applies to a grant exactly as it applies to a creating scope —
    otherwise granting would be a way around it."""
    lib = _lib(tmp_path)
    lib.upsert("z.glb", kind="model", label="a lantern",
               scope="daniel/agents/builder", public=0, source="cache://z.glb")
    lib.grant("z.glb", "amy/agents/builder")
    assert _visible(lib, "lantern", "amy/agents/builder") == ["z.glb"], "the scope actually granted"
    assert _visible(lib, "lantern", "daniel/agents/stylist") == [], "a different agent stays walled off"
    assert _visible(lib, "lantern", "amy/agents/stylist") == [], \
        "a grant is EXACT — it names one scope and widens nothing"


def test_granting_an_unknown_asset_fails_rather_than_inventing_a_row(tmp_path):
    lib = _lib(tmp_path)
    assert lib.grant("nope.glb", "daniel/agents/builder") is False
    assert lib.owners("nope.glb") == []


# ---------------------------------------------------------------- relations, in both directions


def test_a_relation_reads_from_either_end(tmp_path):
    """One audio file serves several clips — `1-5-8-9_idle` names four of them — so the clip-to-audio
    link is many-to-many and both directions get asked for in practice."""
    lib = _lib(tmp_path)
    for i in (1, 5):
        lib.upsert(f"clip{i}.glb", kind="animation", label=f"{i}_idle", scope="s", source="cache://")
    lib.upsert("voice.mp3", kind="audio", label="1-5-8-9_idle", scope="s", source="cache://")
    for i in (1, 5):
        lib.add_relation(f"clip{i}.glb", "voice.mp3", "voiced_by")

    assert [r["id"] for r in lib.related("clip1.glb", "voiced_by")] == ["voice.mp3"]
    assert sorted(r["id"] for r in lib.related("voice.mp3", "voiced_by", reverse=True)) == \
        ["clip1.glb", "clip5.glb"], "one file, several clips"
    assert lib.related("clip1.glb", "shipped_with") == [], "a type never asserted is empty"

    edges = lib.relations_of("voice.mp3")
    assert {(e["type"], e["direction"]) for e in edges} == {("voiced_by", "in")}


# ---- operator browsing (the ops Assets tab, docs/specs/ops.md §7) ------------------------------------

def _browse_lib(tmp_path):
    from conjure.library import AssetLibrary
    lib = AssetLibrary(tmp_path / "b.db")
    lib.upsert("a1.png", kind="image", scope="alice/agents/builder", label="red dragon", tags="fire")
    lib.upsert("a2.glb", kind="model", scope="alice/agents/outdoor", label="oak tree",
               attributes={"tris": 1200, "rigged": False, "bbox": [1, 2, 3]})
    lib.upsert("b1.glb", kind="animation", scope="bob/agents/builder", label="1_idle",
               attributes={"duration_s": 12.5, "rig_sig": "abc", "travel_deg": {"head": 3}})
    lib.upsert("b2.mp3", kind="audio", scope="bob/agents/builder", label="1_idle")
    lib.add_relation("b1.glb", "b2.mp3", "voiced_by")
    return lib


def test_browse_spans_every_owner_and_filters(tmp_path):
    lib = _browse_lib(tmp_path)
    assert lib.browse()["total"] == 4                                   # no scope wall: the operator's view
    assert {r["id"] for r in lib.browse(owner="alice")["rows"]} == {"a1.png", "a2.glb"}
    assert {r["id"] for r in lib.browse(owner="alice/agents/outdoor")["rows"]} == {"a2.glb"}
    assert [r["id"] for r in lib.browse(kind="animation")["rows"]] == ["b1.glb"]
    assert [r["id"] for r in lib.browse(text="FIRE")["rows"]] == ["a1.png"]      # tags, case-folded
    assert [r["id"] for r in lib.browse(text="b2.mp")["rows"]] == ["b2.mp3"]     # the id too
    clip = lib.browse(kind="animation")["rows"][0]
    assert clip["voiced"] and clip["links"] == 1
    assert clip["attrs"] == {"duration_s": 12.5, "rig_sig": "abc"}               # a summary, not the bag
    page = lib.browse(sort="label", limit=2)
    assert page["total"] == 4 and len(page["rows"]) == 2
    assert [r["id"] for r in lib.browse(sort="label", limit=2, offset=2)["rows"]] == ["a2.glb", "a1.png"]


def test_browse_owner_includes_a_grant(tmp_path):
    lib = _browse_lib(tmp_path)
    lib.grant("b1.glb", "alice/agents/builder")                        # §5a: a second owner
    assert "b1.glb" in {r["id"] for r in lib.browse(owner="alice")["rows"]}
    assert "b1.glb" in {r["id"] for r in lib.browse(owner="alice/agents/builder")["rows"]}
    assert "b1.glb" not in {r["id"] for r in lib.browse(owner="alice/agents/outdoor")["rows"]}


def test_browse_shows_retired_rows_only_when_asked(tmp_path):
    lib = _browse_lib(tmp_path)
    lib.upsert("a3.png", kind="image", scope="alice/agents/builder", label="red dragon v2")
    lib.supersede("a1.png", "a3.png")
    assert "a1.png" not in {r["id"] for r in lib.browse()["rows"]}
    assert [r["id"] for r in lib.browse(retired=True)["rows"]] == ["a1.png"]
    f = lib.facets()
    assert f["kinds"]["image"] == 1 and f["retired"] == 1 and f["scopes"]["bob/agents/builder"] == 2
    lib.update("a2.glb", favorite=True)
    assert [r["id"] for r in lib.browse(favorite=True)["rows"]] == ["a2.glb"]
    assert lib.aliases_of("a2.glb") == []
    lib.set_alias("tree", "a2.glb")
    assert lib.aliases_of("a2.glb") == ["tree"]


def test_browse_summarises_a_splat_avatar_by_its_splats_not_its_proxy(tmp_path):
    lib = AssetLibrary(tmp_path / "library.db")
    lib.upsert("s.glb", kind="model", label="avatar", attributes={
        "tris": 12, "rigged": True,
        "splat": {"root": "splat_root", "variants": {"full": {"ply": "f.ply", "splats": 159325},
                                                      "40k": {"ply": "g.ply", "splats": 40000}}}})
    attrs = lib.browse()["rows"][0]["attrs"]
    assert attrs["splats"] == 159325 and "splat" not in attrs               # the count, not the bag


def test_aliases_and_rejections_can_be_lifted_and_a_snapshot_is_consistent(tmp_path):
    import sqlite3
    lib = AssetLibrary(tmp_path / "library.db")
    lib.upsert("a.glb", kind="model", label="oak")
    lib.set_alias("Tree", "a.glb")
    lib.reject("a.glb", "Bush")
    assert lib.rejects_of("a.glb") == ["bush"]
    assert lib.remove_alias("tree", "a.glb") and lib.aliases_of("a.glb") == []
    assert lib.unreject("a.glb", "BUSH") and lib.rejects_of("a.glb") == []
    lib.upsert("b.glb", kind="model", label="pine")              # committed to the WAL, maybe not the main file
    snap = lib.snapshot(tmp_path / "snaps" / "s.db")
    assert sqlite3.connect(snap).execute("SELECT count(*) FROM assets").fetchone() == (2,)
