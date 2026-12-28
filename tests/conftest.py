"""Shared test fixtures. Tier 1: fast, free, deterministic — no network, no keys, no LLM."""

from __future__ import annotations

import io

import pytest
from PIL import Image

from conjure.assets import AssetRecord
from conjure.library import AssetLibrary

# The default world the `srv` fixture boots into. A fixed id so tests can assert against it; its display
# name is "default", so `switch_world("default")` and `dir …/worlds/default` resolve to it.
TEST_WORLD_ID = "wld_0000000001"
from conjure.llm import ImageCapabilities, ImageResult


def _png(color="red", size=(4, 4)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, "PNG")
    return buf.getvalue()


def _png_rgba(color=(255, 0, 0, 0), size=(4, 4)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGBA", size, color).save(buf, "PNG")
    return buf.getvalue()


TINY_PNG = _png()
WIDE_PNG = _png("blue", (8, 4))  # 2:1 — lets place_image's aspect handling be checked
ALPHA_PNG = _png_rgba()          # has a real alpha channel (fully transparent)
# Passes the GLB magic check; trimesh won't parse it (bbox → None), which is fine for these tests.
FAKE_GLB = b"glTF" + bytes(40)


class FakeImageGenerator:
    """Stand-in for a Gemini-like generator (all ops, free aspect) — returns a tiny PNG, no API."""

    name = "Gemini"
    model = "fake-gemini"
    capabilities = ImageCapabilities(
        operations=frozenset({"generate", "edit", "outpaint", "skybox"}),
        edit_mode="prompt", max_resolution=4096, aspect="free", fixed_sizes=(), transparency=False,
    )

    async def generate(self, prompt, *, aspect_ratio=None, image_size=None, model=None,
                       transparent=False) -> ImageResult:
        return ImageResult(data=TINY_PNG, mime_type="image/png", provider=self.name, model=model or self.model)

    async def edit(self, prompt, image, *, aspect_ratio=None, image_size=None, model=None,
                   transparent=False, mask=None) -> ImageResult:
        # Different bytes (and shape) so callers can detect the change; WIDE so outpaint resizes.
        return ImageResult(data=WIDE_PNG, mime_type="image/png", provider=self.name, model=model or self.model)


class FakeOpenAIImageGenerator:
    """Stand-in for OpenAI: generate + edit only, transparency, fixed sizes — for mediation tests."""

    name = "Chat"
    model = "fake-gpt-image"
    capabilities = ImageCapabilities(
        operations=frozenset({"generate", "edit"}),
        edit_mode="mask", max_resolution=1536, aspect="fixed",
        fixed_sizes=("1024x1024", "1536x1024", "1024x1536"), transparency=True,
    )

    async def generate(self, prompt, *, aspect_ratio=None, image_size=None, model=None,
                       transparent=False) -> ImageResult:
        data = ALPHA_PNG if transparent else TINY_PNG  # mirror real gpt-image-1 transparency
        return ImageResult(data=data, mime_type="image/png", provider=self.name, model=self.model)

    async def edit(self, prompt, image, *, aspect_ratio=None, image_size=None, model=None,
                   transparent=False, mask=None) -> ImageResult:
        data = ALPHA_PNG if transparent else TINY_PNG
        return ImageResult(data=data, mime_type="image/png", provider=self.name, model=self.model)


class FakeAssetResolver:
    """Stand-in for AssetResolver: returns a fixed record, or raises, with no network/disk."""

    local = None                       # no Poly Pizza collection (tests that want one use the real resolver)

    def __init__(self, record: AssetRecord | None = None, error: Exception | None = None):
        self._record = record
        self._error = error

    async def resolve(self, query: str):
        if self._error is not None:
            raise self._error
        return self._record


# A model record with a known bounding box so normalization math is checkable.
# bbox 2 (x) × 4 (y) × 2 (z), min_y = -2.
ASSET_RECORD = AssetRecord(
    hash="abc123def456",
    title="Oak Tree",
    attribution="\"Oak Tree\" by Tester",
    licence="CC-BY 3.0",
    creator="Tester",
    tris=1000,
    source_url="https://example/tree.glb",
    bbox_min=[-1.0, -2.0, -1.0],
    bbox_max=[1.0, 2.0, 1.0],
)


@pytest.fixture
def srv(tmp_path, monkeypatch):
    """The world-server module with a clean world, temp asset cache, and a fake image generator.
    Tests set `srv.resolver` per scenario."""
    import conjure.server as server
    from conjure.world import SessionRepository, SpaceStore, WorldRepository, WorldStore

    monkeypatch.setattr(server, "ASSET_CACHE", tmp_path)
    # Both diagnostic logs go to the temp tree, not the live ones the developer reads. Tests exercise
    # exactly the paths worth alarming about — a styled surface pruned, a destructive post refused — so
    # without this a test run writes "*** LOST STYLING" and seed.prune_refused into the real conjure.log
    # and the day's geometry log. Measured: four fake LOST STYLING lines and a phantom refusal, which is
    # how this was found. A tripwire that fires from pytest is not a tripwire, and a churn report that
    # counts test events is not evidence.
    monkeypatch.setattr(server, "LOG_FILE", tmp_path / "conjure.log")
    monkeypatch.setattr(server, "GEO_LOG_DIR", tmp_path)
    # Asset-tab thumbnails are a disposable cache under the REAL user cache root; keep tests out of it.
    monkeypatch.setattr(server, "THUMB_DIR", tmp_path / "thumbs")
    # Isolated user-first tree + session-backed world store + a tmp global pointer, so autosave/reset/
    # switch stay off the real repo (docs/specs/agents.md §7.1).
    users = tmp_path / "users"
    _sessions = SessionRepository(users)
    monkeypatch.setattr(server, "sessions", _sessions)
    monkeypatch.setattr(server, "worlds", WorldRepository(users, sessions=_sessions))
    monkeypatch.setattr(server, "spaces", SpaceStore(users))
    monkeypatch.setattr(server, "SESSION_PTR", tmp_path / "_session.txt")
    monkeypatch.setattr(server, "active_scope", server.DEFAULT_SCOPE)
    monkeypatch.setattr(server, "active_sid", server.MIGRATED_SID)
    # `active_world` is a world ID now (a rename must not move this pointer), so the fixture pins a
    # known id AND puts that world on disk — otherwise name→id resolution has nothing to resolve.
    monkeypatch.setattr(server, "active_world", TEST_WORLD_ID)
    monkeypatch.setattr(server, "active_space", "home")
    monkeypatch.setattr(server, "active_space_owner", "daniel")   # owner of the active space (D3-aware)
    monkeypatch.setattr(server, "active_visitor", None)   # no agent visiting (docs/specs/agents.md §8.4)
    monkeypatch.setattr(server, "_selected_cids", set())  # fresh session: every AR client re-selects (step 4/7)
    monkeypatch.setattr(server, "_space_holders", set())  # nobody holds the space yet (unclaimed / provisional)
    # Module-level capture-guard state, reset per test like the two above. A test that calls _unclaim()
    # would otherwise leave pruning disabled for every test after it, which is how this was found.
    monkeypatch.setattr(server, "_merge_until_voted", False)
    monkeypatch.setattr(server, "_merge_waited", 0)
    monkeypatch.setattr(
        server, "store",
        WorldStore({"id": TEST_WORLD_ID, "name": "default", "rev": 0,
                    "environment": {"sky": {"color": "#000"}}, "entities": []}),
    )
    server.worlds.save(server.DEFAULT_SCOPE, TEST_WORLD_ID, WorldStore(
        {"id": TEST_WORLD_ID, "name": "default", "rev": 0,
         "environment": {"sky": {"color": "#000"}}, "entities": []}))
    server.worlds.set_active(server.DEFAULT_SCOPE, TEST_WORLD_ID)   # keep the on-disk pointer in step
    monkeypatch.setattr(server, "image_generators", {"Gemini": FakeImageGenerator()})
    monkeypatch.setattr(server, "IMAGES", {})  # clean image store per test
    monkeypatch.setattr(server, "resolver", None)
    monkeypatch.setattr(server, "_authority_ts", 0.0)    # fresh room-authority timing per test
    # Keep the geometry event log OFF the real temp/ tree. conjure.log already suffers from this — a test
    # run appends to the live dev log and you have to window by timestamp before trusting the tail — and it
    # would be far worse here, where the whole value of the file is being able to read days back through it.
    monkeypatch.setattr(server, "GEO_LOG_DIR", tmp_path / "geolog")
    monkeypatch.setattr(server, "_geo_log_day", "")      # …and let each test's retention sweep run fresh
    monkeypatch.setattr(server, "library", AssetLibrary(tmp_path / "library.db"))  # isolated catalog
    monkeypatch.setattr(server, "embedder", None)  # no embeddings by default; tests set a FakeEmbedder
    monkeypatch.setattr(server, "captioner", None)  # no captioner by default; tests set a FakeCaptioner
    monkeypatch.setattr(server, "_EMBED_BACKGROUND", False)  # inline write-through → deterministic in tests
    # (friendly ids are derived from the surface id now — no counter to reset)
    server.clients.clear()
    server.gaze.clear()
    server._gaze_xr.clear()
    server._client_caps.clear()
    server._client_info.clear()
    return server


@pytest.fixture
def client(srv):
    """Entered, so every websocket a test opens shares ONE event loop, as under uvicorn. Un-entered, each
    `websocket_connect` got its own loop on its own thread, and a broadcast from one socket's handler into
    another's queue could miss the wake-up of a loop asleep in select: a receive that hung forever, about
    one run in fifteen for a three-socket test. (Entering also runs the lifespan: the autosave loop, and a
    save on exit into the fixture's temp data.)"""
    from fastapi.testclient import TestClient

    with TestClient(srv.app) as c:
        yield c
