"""Asset library — a durable, queryable catalog over the content-addressed asset cache.

This is the **Conjure cache store** (docs/specs/library.md §1): one domain among several planned
(cache | photo library | music library). It persists one row per procured asset (image, model,
skybox) keyed by its file id, carrying the **originating intent** (prompt/query), the output-affecting
params, provider/model, licence/attribution, kind-specific `attributes`, and the user's own
**curation** (notes/tags/rating/favorite + "default for X" aliases).

Two design choices worth holding onto:
- **Catalog separated from bytes** — a row's `source` points at `cache://<id>` today and
  `nas://<path>` / `https://…` later, so the cache and a future NAS index share one model.
- **Core + attributes** — truly-common fields are columns; kind-specific ones (tris/bbox for models,
  transparent for images, bpm/key for audio) live in a JSON `attributes` bag, so a new kind adds no
  columns and no null sprawl.

Search is metadata + FTS5 (`assets_fts`) blended with vector similarity: `sqlite-vec` is loaded when
available and `assets_vec` is created lazily at the live embedder's dimension. Both are over **assets**
— there is no world-level embedding, so there is no semantic recall of worlds by description.
"""

from __future__ import annotations

import json
import re
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Optional

from .config import DEFAULT_USER, agent_of

try:                                  # optional: vector search. Absent ⇒ catalog still works (FTS/exact)
    import sqlite_vec
    from sqlite_vec import serialize_float32
except Exception:                     # noqa: BLE001
    sqlite_vec = None
    serialize_float32 = None

# Bump when the schema changes, and add a branch to _migrate() to upgrade existing data in place
# (ALTER, not DROP — captions/embeddings/curation aren't recoverable from the cache bytes). The
# destructive rebuild is a last resort for a fresh or unrecognised DB only.
_SCHEMA_VERSION = 9

# faces/persons are reserved now (sub-image entities + named clusters) so the NAS seam is honest;
# they stay empty until the NAS ingestion subsystem (Phase 5) populates them.
_SCHEMA = """
CREATE TABLE IF NOT EXISTS assets (
  id TEXT PRIMARY KEY,
  kind TEXT,                       -- image | model | skybox | grounded_skybox | audio | photo | …
  scope TEXT,                      -- capability namespace <user>/agents/<agent> (specs/agents.md §2);
                                   --   ENFORCED: every read carries the scope ∪ public predicate, and
                                   --   the `*/agents/<agent>` glob keeps public from crossing agents
  public INTEGER DEFAULT 1,        -- visibility flag (NOT a path segment): 1 = world-readable, 0 = private
  source TEXT,                     -- cache://<id> | nas://<path> | https://…
  filename TEXT,                   -- physical name under .cache/assets (NULL for external sources)
  label TEXT,                      -- machine display name: prompt (images) or title/query (models)
  prompt TEXT,
  query TEXT,
  params_json TEXT,                -- output-affecting params (op, transparent, size, …) — match key
  provider TEXT,
  model TEXT,
  width INTEGER, height INTEGER,   -- common visual dims (NULL for non-visual kinds)
  transparent INTEGER,             -- image has a real alpha channel (decal/sticker); NULL = unchecked
  licence TEXT, attribution TEXT, creator TEXT,
  attributes TEXT,                 -- kind-specific JSON: {tris,bbox}·model {bpm,key}·audio
  notes TEXT, tags TEXT,           -- USER CURATION (FTS-indexed): "my favorite city skybox", keywords
  rating INTEGER, favorite INTEGER,-- ⭐ 0–5 / boolean — filter & rank
  embed_model TEXT, embed_dim INTEGER,   -- which model/space this asset's vector is in (Phase 1)
  embed_from TEXT,                       -- "image" | "text": what the vector was DERIVED from, which is
                                         -- the question the index cares about. NOT the asset's kind — a
                                         -- model with a rendered thumbnail is an image vector (see v9)
  -- The id of the asset that REPLACED this one. An id is a content address, so re-converting a capture
  -- with a fixed converter yields different bytes and therefore a different row; this is how the old
  -- one steps aside. A TOMBSTONE, never a deletion: the bytes are still on disk and a world that placed
  -- them still renders, so removing the row would strip a live entity of its title, licence and
  -- attributes while leaving the geometry — and `delete()` drops the relations this exists to preserve.
  superseded_by TEXT,
  created_at REAL, last_used REAL, use_count INTEGER DEFAULT 0
);
CREATE INDEX IF NOT EXISTS assets_kind ON assets(kind);
-- OWNERSHIP, many-to-many. An asset id is a CONTENT ADDRESS, so the id is the bytes and two agents
-- cannot hold the same asset under two rows. `assets.scope` stays the scope that created it — for
-- display, and so every existing query keeps meaning what it meant — while visibility is decided here.
-- One row per owner; transfer is an insert plus a delete (decisions.md §26). Curation is SHARED: notes,
-- tags and rating live on the asset, so two owners cannot disagree about one. That is knowingly given
-- up and a later migration to a composite key can take it back.
-- Ownership ONLY: no `public` flag here. Visibility is a property of the asset, and a copy of the
-- flag per owner drifts the moment one of them flips it — which the first update after adding it did.
CREATE TABLE IF NOT EXISTS asset_scopes (asset_id TEXT, scope TEXT, UNIQUE(asset_id, scope));
CREATE INDEX IF NOT EXISTS asset_scopes_scope ON asset_scopes(scope);
CREATE TABLE IF NOT EXISTS aliases (alias TEXT PRIMARY KEY, asset_id TEXT);   -- "dog" → id (override)
CREATE TABLE IF NOT EXISTS relations (
  from_id TEXT, to_id TEXT, type TEXT,    -- derived_from, co_occurs, depicts_person, at_event, …
  UNIQUE(from_id, to_id, type)
);
CREATE TABLE IF NOT EXISTS persons (id TEXT PRIMARY KEY, name TEXT);
CREATE TABLE IF NOT EXISTS faces (id TEXT PRIMARY KEY, asset_id TEXT, bbox TEXT, person_id TEXT);
CREATE VIRTUAL TABLE IF NOT EXISTS assets_fts USING fts5(id UNINDEXED, label, prompt, query, notes, tags);
CREATE TABLE IF NOT EXISTS vec_meta (dim INTEGER);   -- dim of the live assets_vec table (Phase 1)
"""

# assets_vec is created lazily (its dim depends on the embedder, and it needs the sqlite-vec extension).
_TABLES = ("assets_fts", "assets_vec", "assets", "asset_scopes", "aliases", "relations",
           "faces", "persons", "vec_meta")

# Columns a caller may set via upsert kwargs (everything except id, attributes, and the lifecycle
# bookkeeping). `attributes` is handled separately so it can be *merged* rather than replaced.
_UPSERT_COLS = (
    "kind", "scope", "public", "source", "filename", "label", "prompt", "query", "params_json",
    "provider", "model", "width", "height", "transparent", "licence", "attribution", "creator",
    "notes", "tags", "rating", "favorite", "embed_model", "embed_dim",
)


def normalize(text: str) -> str:
    """Canonical form for exact intent / alias matching: lowercase, trimmed, whitespace-collapsed."""
    return re.sub(r"\s+", " ", (text or "").strip().lower())


def _fts_query(text: str) -> Optional[str]:
    """Turn free text into a safe FTS5 MATCH expression (OR of word tokens); None if empty."""
    tokens = re.findall(r"\w+", (text or "").lower())
    return " OR ".join(tokens) if tokens else None


def _scope_sql(prefix: str, scope: Optional[str]) -> str:
    """The visibility predicate, in one place because it is the security boundary.

    Two halves. The asset's CREATING scope, which is what every version before many-to-many ownership
    used and is kept so a single-owner asset behaves identically; and any ADDITIONAL owner recorded in
    `asset_scopes`. The agent wall applies to both — `*/agents/<agent>` keeps a public asset from
    crossing agents however it came to be owned (decisions.md §26).

    A **superseded** row is excluded here too, and unconditionally — it is not a visibility question,
    but it is the same kind of thing: a predicate every read must share or the exception becomes the
    bug. A tombstone is reachable by id and by nothing else.
    """
    alive = f" AND {prefix}superseded_by IS NULL"
    if not scope:
        return alive
    own = f"{prefix}scope=? OR ({prefix}public=1 AND {prefix}scope GLOB ?)"
    granted = f"EXISTS (SELECT 1 FROM asset_scopes s WHERE s.asset_id = {prefix}id AND s.scope = ?)"
    return f"{alive} AND ({own} OR {granted})"


def _scope_params(scope: Optional[str]) -> list[Any]:
    """Params for `_scope_sql`: the pair is consumed twice, once per half."""
    if not scope:
        return []
    return [scope, "*/agents/" + agent_of(scope), scope]


class AssetLibrary:
    """SQLite-backed catalog. Single connection guarded by a lock — writes are tiny and local, so
    synchronous access from the async server is sub-millisecond and simpler than a pool."""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._db = sqlite3.connect(str(self.path), check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA journal_mode=WAL")
        self._vec = False                              # vector search available? (sqlite-vec loaded)
        if sqlite_vec is not None:
            try:
                self._db.enable_load_extension(True)
                sqlite_vec.load(self._db)
                self._db.enable_load_extension(False)
                self._vec = True
            except Exception:                          # noqa: BLE001 — degrade to FTS/exact only
                self._vec = False
        ver = self._db.execute("PRAGMA user_version").fetchone()[0]
        if ver != _SCHEMA_VERSION:
            if not self._migrate(ver):                   # try in-place upgrade; preserves data
                for t in _TABLES:                        # fresh/unrecognised → (re)build from disk
                    self._db.execute(f"DROP TABLE IF EXISTS {t}")
                self._db.executescript(_SCHEMA)
            self._db.execute(f"PRAGMA user_version = {_SCHEMA_VERSION}")
        self._db.commit()

    def _migrate(self, ver: int) -> bool:
        """Upgrade an existing catalog in place, preserving its data. Returns True on success; False
        when the DB is fresh or its version is unrecognised, signalling the caller to rebuild from
        scratch. We ALTER rather than DROP for known versions because captions and user curation are
        not recoverable from the content-addressed cache files — only a destructive last resort drops."""
        has_assets = self._db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='assets'").fetchone()
        if not has_assets or ver < 4:
            return False                                 # fresh / pre-v4 unknown → rebuild from scratch
        cols = {r[1] for r in self._db.execute("PRAGMA table_info(assets)")}
        if ver <= 4 and "transparent" not in cols:       # v4 → v5: transparency promoted to a column
            self._db.execute("ALTER TABLE assets ADD COLUMN transparent INTEGER")
        if ver <= 5:                                     # v5 → v6: public flag + user-first scope
            if "public" not in cols:
                self._db.execute("ALTER TABLE assets ADD COLUMN public INTEGER DEFAULT 1")
            # `private/<agent>` → `<DEFAULT_USER>/agents/<agent>` (substr(.,9) drops "private/")
            self._db.execute("UPDATE assets SET scope = ? || substr(scope, 9) WHERE scope LIKE 'private/%'",
                             (f"{DEFAULT_USER}/agents/",))
        if ver <= 7 and "superseded_by" not in cols:     # v7 → v8: re-import leaves a tombstone
            self._db.execute("ALTER TABLE assets ADD COLUMN superseded_by TEXT")
        if ver <= 8 and "embed_from" not in cols:        # v8 → v9: vectors record their PROVENANCE
            # The index has always wanted to hold image-derived vectors only, and asked the asset's KIND
            # instead — a fine proxy while only visual kinds had vectors, and wrong the moment a figure
            # got a rendered thumbnail: `reindex` then deleted the embedding `describe_figures --embed`
            # had just made, silently, every run. Backfill with the old proxy so nothing moves today.
            self._db.execute("ALTER TABLE assets ADD COLUMN embed_from TEXT")
            if "embed_model" in cols:                    # a pre-embedding catalog has nothing to backfill
                self._db.execute(
                    "UPDATE assets SET embed_from = CASE WHEN kind IN ('image','skybox',"
                    "'grounded_skybox','photo') THEN 'image' ELSE 'text' END "
                    "WHERE embed_model IS NOT NULL")
        if ver <= 6:                                     # v6 → v7: ownership becomes many-to-many
            self._db.executescript(
                "CREATE TABLE IF NOT EXISTS asset_scopes ("
                "  asset_id TEXT, scope TEXT, UNIQUE(asset_id, scope));"
                "CREATE INDEX IF NOT EXISTS asset_scopes_scope ON asset_scopes(scope);")
            # Backfill: today's single owner becomes the first row, so nothing changes for anyone
            # until a second owner is granted.
            self._db.execute(
                "INSERT OR IGNORE INTO asset_scopes (asset_id, scope) "
                "SELECT id, scope FROM assets WHERE scope IS NOT NULL")
        return True                                      # migrated in place (cumulative)

    # ---- writes -------------------------------------------------------------------------------
    def upsert(self, id: str, *, kind: Optional[str] = None, params: Optional[dict] = None,
               attributes: Optional[dict] = None, **fields: Any) -> None:
        """Insert a new asset or merge fields into an existing one. Only **non-None** fields are
        written on update, so a later partial write (e.g. an embedding, or a curation note) never
        clobbers good data set at creation. `params` → params_json; `attributes` is *merged* into the
        existing JSON bag (so adding `tris` doesn't drop `bbox`)."""
        if params is not None:
            fields["params_json"] = json.dumps(params, sort_keys=True)
        if kind is not None:
            fields["kind"] = kind
        cols = {k: v for k, v in fields.items() if k in _UPSERT_COLS}
        now = time.time()
        with self._lock:
            exists = self._db.execute("SELECT 1 FROM assets WHERE id=?", (id,)).fetchone() is not None
            if attributes is not None:
                cols["attributes"] = self._merge_attributes(id, attributes)
            if exists:
                sets = {k: v for k, v in cols.items() if v is not None}
                if sets:
                    clause = ", ".join(f"{k}=?" for k in sets)
                    self._db.execute(f"UPDATE assets SET {clause} WHERE id=?", (*sets.values(), id))
            else:
                keys = list(cols.keys())
                self._db.execute(
                    "INSERT INTO assets (id, created_at, last_used, use_count" +
                    "".join(f", {k}" for k in keys) + ") VALUES (?,?,?,?" + ",?" * len(keys) + ")",
                    (id, now, now, 0, *cols.values()),
                )
            self._sync_fts(id)
            # The creating scope is also its first OWNER. Recorded here rather than derived on read so
            # `owners()` is the whole answer and a revoke can take the original owner off an asset it
            # has been transferred away from.
            row = self._db.execute("SELECT scope FROM assets WHERE id=?", (id,)).fetchone()
            if row and row["scope"]:
                self._db.execute("INSERT OR IGNORE INTO asset_scopes (asset_id, scope) VALUES (?,?)",
                                 (id, row["scope"]))
            self._db.commit()

    def _merge_attributes(self, id: str, new: dict) -> str:
        row = self._db.execute("SELECT attributes FROM assets WHERE id=?", (id,)).fetchone()
        merged: dict = {}
        if row and row["attributes"]:
            try:
                merged = json.loads(row["attributes"])
            except (ValueError, TypeError):
                merged = {}
        merged.update({k: v for k, v in new.items() if v is not None})
        return json.dumps(merged, sort_keys=True)

    def _sync_fts(self, id: str) -> None:
        """Keep the FTS row in lockstep with the (possibly merged) text columns. Caller holds lock."""
        row = self._db.execute(
            "SELECT label, prompt, query, notes, tags FROM assets WHERE id=?", (id,)).fetchone()
        self._db.execute("DELETE FROM assets_fts WHERE id=?", (id,))
        self._db.execute(
            "INSERT INTO assets_fts (id, label, prompt, query, notes, tags) VALUES (?,?,?,?,?,?)",
            (id, row["label"] or "", row["prompt"] or "", row["query"] or "",
             row["notes"] or "", row["tags"] or ""),
        )

    def annotate(self, id: str, *, note: Optional[str] = None, tags: Optional[str] = None,
                 rating: Optional[int] = None, favorite: Optional[bool] = None,
                 default_for: Optional[str] = None) -> bool:
        """Record the user's own thoughts about an existing asset: free-text `note`, `tags`, a
        `rating`/`favorite` signal, and/or a `default_for` alias ("default dog" → this asset). Returns
        False if the id is unknown."""
        if self.get(id) is None:
            return False
        fields: dict[str, Any] = {}
        if note is not None:
            fields["notes"] = note
        if tags is not None:
            fields["tags"] = tags
        if rating is not None:
            fields["rating"] = rating
        if favorite is not None:
            fields["favorite"] = 1 if favorite else 0
        if fields:
            self.upsert(id, **fields)
        if default_for:
            self.set_alias(default_for, id)
        return True

    def set_alias(self, alias: str, asset_id: str) -> None:
        """Pin `alias` (e.g. 'dog') to an asset — an authoritative reuse override."""
        with self._lock:
            self._db.execute("INSERT OR REPLACE INTO aliases (alias, asset_id) VALUES (?,?)",
                             (normalize(alias), asset_id))
            self._db.commit()

    def resolve_alias(self, text: str) -> Optional[str]:
        with self._lock:
            row = self._db.execute("SELECT asset_id FROM aliases WHERE alias=?",
                                   (normalize(text),)).fetchone()
        return row["asset_id"] if row else None

    def clips_for_model(self, model_id: str, *, others: bool = False) -> dict:
        """What could play on a model, for the operator (every owner, no scope wall): its rig signature, the
        clips that SHIPPED with it, every live clip sharing that signature, and which of those are voiced.
        With `others`, also every ORIGINAL clip on another signature (`others`): what a retarget could
        reach. Raw material; `clip_choice.rank` decides the order and what is left out."""
        with self._lock:
            row = self._db.execute("SELECT attributes FROM assets WHERE id = ?", (model_id,)).fetchone()
            try:
                sig = (json.loads(row[0] or "{}") if row else {}).get("rig_sig") or ""
            except (TypeError, ValueError):
                sig = ""
            shipped = [r[0] for r in self._db.execute(
                "SELECT r.to_id FROM relations r JOIN assets a ON a.id = r.to_id "
                "WHERE r.from_id = ? AND r.type = 'shipped_with' AND a.kind = 'animation'", (model_id,))]
            cols = "id, label, tags, filename, use_count, last_used, superseded_by, attributes"
            rows = [dict(zip(cols.split(", "), r)) for r in self._db.execute(
                f"SELECT {cols} FROM assets WHERE kind = 'animation' AND superseded_by IS NULL "
                f"AND json_extract(attributes, '$.rig_sig') = ?", (sig,))] if sig else []
            have = {r["id"] for r in rows}
            missing = [s for s in shipped if s not in have]
            if missing:                     # shipped on another signature (or none): still the model's own
                q = ",".join("?" * len(missing))
                rows += [dict(zip(cols.split(", "), r)) for r in self._db.execute(
                    f"SELECT {cols} FROM assets WHERE id IN ({q})", missing)]
            other_rows = [dict(zip(cols.split(", "), r)) for r in self._db.execute(
                f"SELECT {cols} FROM assets WHERE kind = 'animation' AND superseded_by IS NULL "
                f"AND coalesce(json_extract(attributes, '$.rig_sig'), '') NOT IN ('', ?) "
                f"AND json_extract(attributes, '$.retargeted_from') IS NULL", (sig,))] if others and sig else []
            have = {r["id"] for r in rows}
            other_rows = [r for r in other_rows if r["id"] not in have]
            ids = [r["id"] for r in rows + other_rows]
            voiced: dict[str, str] = {}
            for k in range(0, len(ids), 500):
                chunk = ids[k:k + 500]
                q = ",".join("?" * len(chunk))
                for clip, audio in self._db.execute(
                        f"SELECT r.from_id, r.to_id FROM relations r JOIN assets a ON a.id = r.to_id "
                        f"WHERE r.type = 'voiced_by' AND a.kind = 'audio' AND r.from_id IN ({q})", chunk):
                    voiced.setdefault(clip, audio)
        for r in rows + other_rows:
            try:
                r["attributes"] = json.loads(r["attributes"] or "{}")
            except (TypeError, ValueError):
                r["attributes"] = {}
        return {"rig_sig": sig, "shipped": shipped, "rows": rows, "voiced": voiced, "others": other_rows}

    def aliases_of(self, asset_id: str) -> list[str]:
        """Every alias pinned to `asset_id` — the reverse of `resolve_alias`."""
        with self._lock:
            return [r[0] for r in self._db.execute(
                "SELECT alias FROM aliases WHERE asset_id=? ORDER BY alias", (asset_id,)).fetchall()]

    def remove_alias(self, alias: str, asset_id: str) -> bool:
        """Unpin `alias` from `asset_id`. Only that pairing: an alias since re-pinned elsewhere is left alone."""
        with self._lock:
            n = self._db.execute("DELETE FROM aliases WHERE alias=? AND asset_id=?",
                                 (normalize(alias), asset_id)).rowcount
            self._db.commit()
        return bool(n)

    def rejects_of(self, asset_id: str) -> list[str]:
        """The queries `asset_id` has been marked the wrong answer for (`reject`)."""
        with self._lock:
            return [r[0] for r in self._db.execute(
                "SELECT to_id FROM relations WHERE from_id=? AND type='reject' ORDER BY to_id",
                (asset_id,)).fetchall()]

    def unreject(self, asset_id: str, query: str) -> bool:
        """Lift a rejection, so `find()` may offer `asset_id` for `query` again."""
        with self._lock:
            n = self._db.execute("DELETE FROM relations WHERE from_id=? AND to_id=? AND type='reject'",
                                 (asset_id, normalize(query))).rowcount
            self._db.commit()
        return bool(n)

    def snapshot(self, dest: str | Path) -> Path:
        """A consistent copy of the whole catalog at `dest`, through SQLite's backup API. Never `cp`: the
        catalog runs in WAL mode, so a plain copy of the main file reads a state missing its latest commits."""
        dest = Path(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        out = sqlite3.connect(str(dest))
        try:
            with self._lock:
                self._db.backup(out)
        finally:
            out.close()
        return dest

    def kinds(self) -> dict[str, str]:
        """id → kind of every row now (what a restore's plan compares a snapshot against)."""
        with self._lock:
            return dict(self._db.execute("SELECT id, kind FROM assets").fetchall())

    @staticmethod
    def read_snapshot(src: str | Path) -> dict[str, str]:
        """id → kind of every row in a snapshot file, opened read-only; raises ValueError if it is not a
        catalog (a restore must never put something else in its place)."""
        src = Path(src)
        if not src.is_file():
            raise ValueError(f"no snapshot {src.name!r}")
        con = sqlite3.connect(f"file:{src}?mode=ro", uri=True)
        try:
            if con.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                raise ValueError(f"{src.name} fails SQLite's check")
            return dict(con.execute("SELECT id, kind FROM assets"))
        except sqlite3.DatabaseError as exc:
            raise ValueError(f"{src.name} is not a catalog: {exc}") from exc
        finally:
            con.close()

    def restore(self, src: str | Path) -> int:
        """Replace the whole catalog with a snapshot, through the backup API into the open connection (so
        no restart, and every reader sees the old state or the new one, never a mix). Returns the row count.
        Take a snapshot of the current state first: this is a full replacement."""
        self.read_snapshot(src)                       # validates before anything is touched
        con = sqlite3.connect(f"file:{Path(src)}?mode=ro", uri=True)
        try:
            with self._lock:
                con.backup(self._db)
                n = self._db.execute("SELECT COUNT(*) FROM assets").fetchone()[0]
        finally:
            con.close()
        return n

    def touch(self, id: str) -> None:
        """Record a reuse: bump last_used (powers future LRU eviction) and use_count."""
        with self._lock:
            self._db.execute("UPDATE assets SET last_used=?, use_count=use_count+1 WHERE id=?",
                             (time.time(), id))
            self._db.commit()

    # ---- ownership (decisions.md §26) ----------------------------------------------------------
    #
    # `assets.scope` remains the scope that CREATED an asset — every existing query keeps meaning what
    # it meant — while `asset_scopes` decides who can see it. An asset with one owner behaves exactly
    # as before; a second owner is additive.

    def grant(self, id: str, scope: str) -> bool:
        """Give `scope` ownership of an asset it does not already own. Idempotent.

        A grant is EXACT: it names one scope, and it does not widen anything. That is what keeps it
        from being a way around the per-agent wall — a public asset still cannot be seen from another
        agent, and a granted one is visible only to the scope actually named."""
        with self._lock:
            if self._db.execute("SELECT 1 FROM assets WHERE id=?", (id,)).fetchone() is None:
                return False
            self._db.execute("INSERT OR IGNORE INTO asset_scopes (asset_id, scope) VALUES (?,?)",
                             (id, scope))
            self._db.commit()
            return True

    def revoke(self, id: str, scope: str) -> bool:
        """Remove one owner. The BYTES are untouched and so is any other owner — this is half of a
        transfer, and calling it on the last owner leaves an asset nobody can see rather than deleting
        it, which is the safer failure of the two."""
        with self._lock:
            cur = self._db.execute("DELETE FROM asset_scopes WHERE asset_id=? AND scope=?", (id, scope))
            self._db.commit()
            return cur.rowcount > 0

    def transfer(self, id: str, from_scope: str, to_scope: str) -> bool:
        """Move ownership: grant then revoke, in that order so a failure leaves two owners rather than
        none."""
        if not self.grant(id, to_scope):
            return False
        self.revoke(id, from_scope)
        return True

    def owners(self, id: str) -> list[str]:
        with self._lock:
            return [r["scope"] for r in self._db.execute(
                "SELECT scope FROM asset_scopes WHERE asset_id=? ORDER BY scope", (id,)).fetchall()]

    # ---- relations ------------------------------------------------------------------------------

    def related(self, id: str, type: Optional[str] = None, *, reverse: bool = False) -> list[dict]:
        """Assets on the other end of a relation, as full rows.

        `reverse` follows the edge backwards — `related(clip, "voiced_by")` gives the audio a clip is
        voiced by, `related(audio, "voiced_by", reverse=True)` gives every clip that uses it. Both
        directions matter: the audio-to-clip link is many-to-many, one file serving four clips."""
        side, other = ("to_id", "from_id") if reverse else ("from_id", "to_id")
        sql = (f"SELECT a.* FROM relations r JOIN assets a ON a.id = r.{other} "
               f"WHERE r.{side} = ?")
        args: list[Any] = [id]
        if type:
            sql += " AND r.type = ?"
            args.append(type)
        with self._lock:
            return [dict(r) for r in self._db.execute(sql + " ORDER BY a.label, a.id", args).fetchall()]

    def relations_of(self, id: str) -> list[dict]:
        """Every edge touching `id`, either direction — `{type, other_id, direction}`."""
        with self._lock:
            rows = self._db.execute(
                "SELECT type, to_id AS other, 'out' AS direction FROM relations WHERE from_id=? "
                "UNION ALL "
                "SELECT type, from_id AS other, 'in' AS direction FROM relations WHERE to_id=? "
                "ORDER BY type, other", (id, id)).fetchall()
            return [dict(r) for r in rows]

    def add_relation(self, from_id: str, to_id: str, type: str) -> None:
        with self._lock:
            self._db.execute("INSERT OR IGNORE INTO relations (from_id, to_id, type) VALUES (?,?,?)",
                             (from_id, to_id, type))
            self._db.commit()

    # ---- vectors (Phase 1) --------------------------------------------------------------------
    @property
    def has_vectors(self) -> bool:
        return self._vec

    def _ensure_vec_table(self, dim: int) -> None:
        """Create assets_vec at `dim` on first use. If a different-dim table exists (the model/space
        changed — an `embed_model` swap), drop & recreate; the corpus then needs re-embedding. Caller
        holds the lock."""
        row = self._db.execute("SELECT dim FROM vec_meta LIMIT 1").fetchone()
        cur = row["dim"] if row else None
        if cur == dim:
            return
        if cur is not None:
            self._db.execute("DROP TABLE IF EXISTS assets_vec")
            self._db.execute("DELETE FROM vec_meta")
        self._db.execute(
            f"CREATE VIRTUAL TABLE assets_vec USING vec0(asset_id TEXT PRIMARY KEY, kind TEXT, "
            f"embedding float[{dim}])")
        self._db.execute("INSERT INTO vec_meta (dim) VALUES (?)", (dim,))

    def add_embedding(self, id: str, vector: list[float], model: str, *, source: str = "image") -> None:
        """Store an asset's embedding (expects an already-normalized vector) and record its space
        (`embed_model`/`embed_dim`) and its provenance (`embed_from`). No-op if sqlite-vec isn't
        available or the vector is empty.

        `source` is what the vector was made FROM — "image" for anything embedded from pixels, including
        a model's rendered thumbnail, and "text" for a vector derived from words. The index holds image
        vectors only, and this is how it knows; an asset's kind cannot answer it (specs/library.md §6)."""
        if source not in ("image", "text"):
            raise ValueError(f"embed source must be 'image' or 'text', not {source!r}")
        if not self._vec or not vector:
            return
        with self._lock:
            self._ensure_vec_table(len(vector))
            krow = self._db.execute("SELECT kind FROM assets WHERE id=?", (id,)).fetchone()
            kind = krow["kind"] if krow else None
            self._db.execute("DELETE FROM assets_vec WHERE asset_id=?", (id,))
            self._db.execute("INSERT INTO assets_vec (asset_id, kind, embedding) VALUES (?,?,?)",
                             (id, kind, serialize_float32(vector)))
            self._db.execute("UPDATE assets SET embed_model=?, embed_dim=?, embed_from=? WHERE id=?",
                             (model, len(vector), source, id))
            self._db.commit()

    def vector_search(self, query_vec: list[float], *, kind: Optional[str] = None,
                      scope: Optional[str] = None, limit: int = 20) -> list[dict]:
        """KNN over the embedding space; each result carries `distance` (L2 on unit vectors → cosine
        order) and `match="vector"`. Empty list if vectors aren't available/populated. The reuse-tier
        layer (Phase 2) maps distance → strong/weak/none. If `scope` is given, results are limited to
        the caller's own scope ∪ `public=1` (visibility lives on the row, not the vector index, so we
        over-fetch KNN and filter — specs/agents.md §2.2). Tombstones are filtered the same way and for
        the same reason: `supersede` leaves the vector row in place so `revive` costs nothing, which
        means the index outlives the tombstone and only the row knows."""
        if not self._vec or not query_vec:
            return []
        k = limit * 4                                   # over-fetch: tombstoned and invisible rows are
                                                        # dropped below, so KNN must have spares either way
        with self._lock:
            if self._db.execute("SELECT dim FROM vec_meta LIMIT 1").fetchone() is None:
                return []
            q = ("SELECT asset_id AS id, distance FROM assets_vec WHERE embedding MATCH ? "
                 + ("AND kind=? " if kind else "") + "ORDER BY distance LIMIT ?")
            args: list[Any] = [serialize_float32(query_vec)] + ([kind] if kind else []) + [k]
            hits = self._db.execute(q, args).fetchall()
            out = []
            for h in hits:
                a = self._db.execute("SELECT * FROM assets WHERE id=?", (h["id"],)).fetchone()
                if a:
                    if a["superseded_by"] is not None:
                        continue                        # retired — reachable by id and by nothing else
                    if scope is not None and agent_of(a["scope"] or "") != agent_of(scope):
                        continue                        # different agent — hard wall (even if public)
                    if scope is not None and a["scope"] != scope and not a["public"]:
                        continue                        # same agent, another user's private — not visible
                    d = dict(a)
                    d["distance"] = h["distance"]
                    d["match"] = "vector"
                    out.append(d)
                    if len(out) >= limit:
                        break
        return out

    # ---- reads --------------------------------------------------------------------------------
    def get(self, id: str) -> Optional[dict]:
        with self._lock:
            row = self._db.execute("SELECT * FROM assets WHERE id=?", (id,)).fetchone()
        return dict(row) if row else None

    def count(self) -> int:
        with self._lock:
            return self._db.execute("SELECT COUNT(*) FROM assets").fetchone()[0]

    # -- admin (shell dir/delete; scoped by owning user = the first scope segment) -----------------
    def list_users(self) -> list[str]:
        """Every user owning at least one asset — the `<user>` prefix of each distinct scope."""
        with self._lock:
            rows = self._db.execute("SELECT DISTINCT scope FROM assets WHERE scope IS NOT NULL").fetchall()
        return sorted({(r[0] or "").split("/", 1)[0] for r in rows} - {""})

    def all_files(self) -> set[str]:
        """Every filename the catalog claims, `id` and `filename` alike (they normally coincide — an
        asset's id IS its filename — but a row may carry one and not the other). The keep-set half that
        `gc` gets from the catalog; the other half comes from the worlds."""
        with self._lock:
            rows = self._db.execute("SELECT id, filename FROM assets").fetchall()
            # A splat avatar's .ply/.bin files have no rows of their own: they are parts of the avatar's
            # row, named in its `attributes.splat` (conjure/splat_avatar.py), and live while it does.
            splats = self._db.execute("SELECT attributes FROM assets WHERE kind = 'model' AND "
                                      "attributes LIKE '%\"splat\"%'").fetchall()
        out = {v for r in rows for v in (r[0], r[1]) if v}
        for (raw,) in splats:
            try:
                variants = (json.loads(raw or "{}").get("splat") or {}).get("variants") or {}
            except ValueError:
                continue
            out |= {f for d in variants.values() if isinstance(d, dict)
                    for f in (d.get("ply"), d.get("skin")) if f}
        return out

    def local_rows(self) -> list[dict]:
        """Every row that names a FILE in the asset store — the ones whose bytes `gc` can find missing. A
        row with no `filename` (a capture's set, an external source) never had a local file to lose."""
        with self._lock:
            rows = self._db.execute("SELECT id, kind, label, scope, filename, source FROM assets "
                                    "WHERE filename IS NOT NULL AND filename != ''").fetchall()
        return [dict(r) for r in rows]

    def by_user(self, user: str, *, limit: int = 200) -> list[dict]:
        """Assets owned by `user` (scope == user or `user/…`), most-recently-used first."""
        with self._lock:
            rows = self._db.execute(
                "SELECT * FROM assets WHERE superseded_by IS NULL AND (scope = ? OR scope LIKE ?) "
                "ORDER BY last_used DESC LIMIT ?", (user, f"{user}/%", limit)).fetchall()
        return [dict(r) for r in rows]

    # -- operator browsing (the ops Assets tab, docs/specs/ops.md §7) — EVERY owner, no scope wall -----
    #
    # The director's reads are scoped by a predicate baked into its handle (§5); this is the other side of
    # that line: the operator of the installation looking at the whole catalog. It is never reachable from
    # an agent — only from `/admin/assets`, which only ops calls.

    # Attribute keys worth a grid cell — small, kind-specific, and read without opening the asset.
    _SUMMARY_KEYS = ("duration_s", "clip_kind", "rig_sig", "activity_deg_s", "dominant", "role", "tris",
                     "real_person", "retargeted_from", "rigged")
    _BROWSE_SORT = {"recent": "a.created_at DESC", "used": "a.last_used DESC", "label": "a.label COLLATE NOCASE",
                    "kind": "a.kind, a.label COLLATE NOCASE", "uses": "a.use_count DESC"}

    def browse(self, *, kind: Optional[str] = None, owner: Optional[str] = None, text: Optional[str] = None,
               favorite: bool = False, retired: bool = False, sort: str = "recent", limit: int = 200,
               offset: int = 0) -> dict:
        """One page of the whole catalog, filtered → `{rows, total}`.

        `owner` is a user (`daniel`) or a full scope (`daniel/agents/builder`), and matches the CREATING
        scope or a grant (§5a) — a second owner sees the asset as theirs too. `text` is a plain substring
        over the words a person would search by and the id; deliberately not FTS, so what it finds is what
        it says, with no tokeniser between. `retired` shows tombstones INSTEAD of live rows."""
        where = ["a.superseded_by IS NOT NULL" if retired else "a.superseded_by IS NULL"]
        args: list[Any] = []
        if kind:
            where.append("a.kind = ?")
            args.append(kind)
        if owner:
            one = "/" in owner
            where.append("(a.scope = ? OR " + ("" if one else "a.scope LIKE ? OR ") +
                         "EXISTS (SELECT 1 FROM asset_scopes s WHERE s.asset_id = a.id AND "
                         + ("s.scope = ?" if one else "(s.scope = ? OR s.scope LIKE ?)") + "))")
            args += [owner] if one else [owner, f"{owner}/%"]
            args += [owner] if one else [owner, f"{owner}/%"]
        if favorite:
            where.append("a.favorite = 1")
        if text and text.strip():
            needle = f"%{text.strip().lower()}%"
            cols = ("a.id", "a.label", "a.prompt", "a.query", "a.tags", "a.notes")
            where.append("(" + " OR ".join(f"lower(coalesce({c},'')) LIKE ?" for c in cols) + ")")
            args += [needle] * len(cols)
        clause = " AND ".join(where)
        order = self._BROWSE_SORT.get(sort, self._BROWSE_SORT["recent"])
        with self._lock:
            total = self._db.execute(f"SELECT COUNT(*) FROM assets a WHERE {clause}", args).fetchone()[0]
            rows = self._db.execute(
                f"SELECT a.*, (SELECT COUNT(*) FROM relations r WHERE r.from_id = a.id OR r.to_id = a.id) "
                f"AS links, EXISTS (SELECT 1 FROM relations r WHERE r.from_id = a.id AND r.type = "
                f"'voiced_by') AS voiced FROM assets a WHERE {clause} ORDER BY {order}, a.id "
                f"LIMIT ? OFFSET ?", args + [max(1, min(int(limit), 1000)), max(0, int(offset))]).fetchall()
        return {"rows": [self._summary(dict(r)) for r in rows], "total": total}

    def _summary(self, rec: dict) -> dict:
        try:
            attrs = json.loads(rec.get("attributes") or "{}")
        except (TypeError, ValueError):
            attrs = {}
        keep = ("id", "kind", "label", "scope", "public", "filename", "source", "width", "height",
                "transparent", "rating", "favorite", "created_at", "last_used", "use_count", "superseded_by",
                "provider", "links", "voiced")
        out = {k: rec.get(k) for k in keep}
        out["attrs"] = {k: attrs[k] for k in self._SUMMARY_KEYS if attrs.get(k) not in (None, "")}
        # A splat avatar's `tris` is its 12-triangle bounds proxy; what it IS is its splat count.
        splat = attrs.get("splat") if isinstance(attrs.get("splat"), dict) else None
        if splat:
            counts = [v.get("splats") or 0 for v in (splat.get("variants") or {}).values() if isinstance(v, dict)]
            out["attrs"]["splats"] = max(counts, default=0)
        return out

    def facets(self, *, retired: bool = False) -> dict:
        """Counts by kind and by creating scope, for the filter controls."""
        cond = "superseded_by IS NOT NULL" if retired else "superseded_by IS NULL"
        with self._lock:
            kinds = self._db.execute(f"SELECT kind, COUNT(*) FROM assets WHERE {cond} GROUP BY kind "
                                     f"ORDER BY COUNT(*) DESC").fetchall()
            scopes = self._db.execute(f"SELECT scope, COUNT(*) FROM assets WHERE {cond} GROUP BY scope "
                                      f"ORDER BY COUNT(*) DESC").fetchall()
            retired_n = self._db.execute("SELECT COUNT(*) FROM assets WHERE superseded_by IS NOT NULL").fetchone()[0]
        return {"kinds": {k or "?": n for k, n in kinds}, "scopes": {s or "?": n for s, n in scopes},
                "retired": retired_n}

    def count_by_user(self, user: str) -> int:
        with self._lock:
            return self._db.execute("SELECT COUNT(*) FROM assets WHERE superseded_by IS NULL "
                                    "AND (scope = ? OR scope LIKE ?)",
                                    (user, f"{user}/%")).fetchone()[0]

    def delete_by_user(self, user: str) -> int:
        """Remove every asset owned by `user` (row + FTS + aliases + relations + vector). Returns the
        count. Cache bytes are left (regenerable), matching single-asset `delete`."""
        ids = [r["id"] for r in self.by_user(user, limit=1_000_000)]
        for i in ids:
            self.delete(i)                                     # acquires the lock itself
        return len(ids)

    def assets_missing_embedding(self, kind: Optional[str] = None) -> list[dict]:
        """Assets with no vector yet (e.g. everything backfilled before embeddings existed). Used by
        the reindex pass to embed the existing catalog."""
        with self._lock:
            q = "SELECT * FROM assets WHERE embed_model IS NULL"
            args: list[Any] = []
            if kind:
                q += " AND kind=?"
                args.append(kind)
            return [dict(r) for r in self._db.execute(q, args).fetchall()]

    def assets_missing_caption(self, kinds) -> list[dict]:
        """Visual assets with no label (the bare backfilled images) — targets for the caption pass."""
        ph = ",".join("?" for _ in kinds)
        with self._lock:
            q = (f"SELECT * FROM assets WHERE (label IS NULL OR label='') AND kind IN ({ph})")
            return [dict(r) for r in self._db.execute(q, list(kinds)).fetchall()]

    def embedded_from_text(self) -> list[dict]:
        """Embedded assets whose vector was derived from WORDS — the ones that don't belong in the
        image index. Text-derived vectors (e.g. earlier model titles) sit at a different similarity
        scale and would dominate a text query, so they're cleared out (see plan §1).

        This asks provenance, not kind. Asking the kind cost us the figure embeddings: a rendered
        thumbnail is an image vector on a model row, so a kind test swept away exactly the vectors
        `describe_figures --embed` exists to create. A row embedded before v9 carries the backfill's
        best guess, which IS the old kind test — so this returns the same set until something new is
        embedded."""
        with self._lock:
            q = ("SELECT id, kind FROM assets "
                 "WHERE embed_model IS NOT NULL AND COALESCE(embed_from, 'text') != 'image'")
            return [dict(r) for r in self._db.execute(q).fetchall()]

    def retag_skyboxes(self, min_aspect: float = 1.9) -> int:
        """Backfill cleanup: an early backfill couldn't tell a skybox `.png` from a regular image, so
        all became kind='image'. Wide images (aspect ≥ min_aspect — equirectangular panoramas, e.g.
        the 21:9 skybox output) are almost certainly skyboxes; re-tag them kind='skybox' and fix the
        vector's `kind` metadata in place (the embedding is unchanged) so kind-filtered search finds
        them. Returns the count re-tagged."""
        with self._lock:
            ids = [r["id"] for r in self._db.execute(
                "SELECT id FROM assets WHERE kind='image' AND width IS NOT NULL AND height > 0 "
                "AND (CAST(width AS REAL) / height) >= ?", (min_aspect,)).fetchall()]
            for id in ids:
                self._db.execute("UPDATE assets SET kind='skybox' WHERE id=?", (id,))
                if self._vec:
                    try:
                        self._db.execute("UPDATE assets_vec SET kind='skybox' WHERE asset_id=?", (id,))
                    except sqlite3.OperationalError:
                        pass                       # no vector for this asset yet — nothing to fix
            self._db.commit()
        return len(ids)

    def set_kind(self, id: str, kind: str) -> None:
        """Change an asset's kind, keeping the vector index's kind metadata in sync (so kind-filtered
        vector search stays correct — same dual-write as retag_skyboxes)."""
        with self._lock:
            self._db.execute("UPDATE assets SET kind=? WHERE id=?", (kind, id))
            if self._vec:
                try:
                    self._db.execute("UPDATE assets_vec SET kind=? WHERE asset_id=?", (kind, id))
                except sqlite3.OperationalError:
                    pass
            self._db.commit()

    def update(self, id: str, *, scope: Optional[str] = None, kind: Optional[str] = None,
               default_for: Optional[str] = None, reject_for: Optional[str] = None,
               favorite: Optional[bool] = None, public: Optional[bool] = None,
               **fields: Any) -> tuple[bool, Optional[str]]:
        """The single invariant-preserving mutator (subsumes the old correct_asset/annotate_asset). Sets
        scalar fields (label/query/tags/notes/rating via upsert → FTS synced), `kind` (→ vector kind
        synced), `public` (catalog visibility: others' reads see your public assets — co-location §8a),
        a `default_for` alias, and/or a `reject_for` exclusion. If `scope` is given, the asset must be in
        it (you can only curate your OWN assets). Returns (ok, error)."""
        rec = self.get(id)
        if rec is None:
            return False, f"no asset {id!r}"
        if scope is not None and rec.get("scope") != scope:
            return False, f"asset {id!r} is not in your scope"
        sets = {k: v for k, v in fields.items() if k in _UPSERT_COLS and v is not None}
        if favorite is not None:
            sets["favorite"] = 1 if favorite else 0
        if public is not None:
            sets["public"] = 1 if public else 0
        if sets:
            self.upsert(id, **sets)
        if kind is not None:
            self.set_kind(id, kind)
        if default_for:
            self.set_alias(default_for, id)
        if reject_for:
            self.reject(id, reject_for)
        return True, None

    def supersede(self, old: str, new: str) -> tuple[bool, Optional[str]]:
        """`old` has been replaced by `new`: move its links across and leave a tombstone.

        An asset id is a content address, so re-converting a capture produces different bytes and a
        different row. The importer used to create the new one and know nothing about the old, so the
        catalog held both — seen live when the roughness fix changed `Teacher_v1` and `bride_ready` —
        and a search returned two of each with nothing to choose between them.

        **Marked, not deleted**, for three reasons that all point the same way. The bytes are still on
        disk and a world that placed them still renders, so dropping the row would leave a live entity
        with geometry and no title, licence or attributes. `delete()` removes relations, which is
        precisely what this exists to carry forward. And identity above the bytes is an inference, so
        it has to be cheap to be wrong about.

        Relations MOVE rather than copy: 21 `shipped_with` edges per figure are keyed to the model id,
        and leaving them on the tombstone would make `dir --with` answer twice for one figure.
        Ownership moves with them. `INSERT OR IGNORE` throughout, because the new row may already share
        an edge or an owner with the old.
        """
        if old == new:
            return False, "an asset cannot supersede itself"
        if self.get(old) is None:
            return False, f"no asset {old!r}"
        if self.get(new) is None:
            return False, f"no asset {new!r}"
        with self._lock:
            for table, column in (("relations", "from_id"), ("relations", "to_id"),
                                  ("asset_scopes", "asset_id"), ("aliases", "asset_id")):
                self._db.execute(f"UPDATE OR IGNORE {table} SET {column}=? WHERE {column}=?",
                                 (new, old))
                self._db.execute(f"DELETE FROM {table} WHERE {column}=?", (old,))
            # A relation from a thing to itself is what re-pointing both ends of one edge produces.
            self._db.execute("DELETE FROM relations WHERE from_id = to_id")
            self._db.execute("UPDATE assets SET superseded_by=? WHERE id=?", (new, old))
            self._db.execute("DELETE FROM assets_fts WHERE id=?", (old,))     # out of search
            self._db.commit()
        return True, None

    def revive(self, id: str) -> bool:
        """Clear a tombstone: this asset is current again. True if it had one.

        The inverse of `supersede`, and it is needed because an id is a CONTENT ADDRESS. Improve a
        converter and a re-import writes new bytes and a new row while the old one steps aside; revert
        the change and the bytes — and therefore the id — come back, landing on a row that is still
        marked retired. `upsert` never touched `superseded_by`, so the import appeared to succeed and
        the asset stayed invisible: reverting one composer change took the live catalog from 98 models
        to 47, with every re-imported id written straight back into its own tombstone.

        Deliberately NOT part of `upsert`. Most calls to that are partial writes — an embedding
        backfill, a curation note — and having those clear a tombstone would resurrect the lot. Reviving
        is a claim that the asset is being INGESTED, so the ingest path says it explicitly.

        Relations are not restored, because `supersede` MOVED them rather than copying: they now belong
        to whatever replaced this, and the caller is re-creating the ones it means.
        """
        with self._lock:
            row = self._db.execute("SELECT superseded_by FROM assets WHERE id=?", (id,)).fetchone()
            if row is None or row["superseded_by"] is None:
                return False
            self._db.execute("UPDATE assets SET superseded_by=NULL WHERE id=?", (id,))
            self._db.commit()
        self._sync_fts(id)                                   # back into search
        return True

    def superseded(self, of: str) -> list[dict]:
        """Rows that stepped aside for `of` — the tombstones pointing here."""
        with self._lock:
            return [dict(r) for r in self._db.execute(
                "SELECT * FROM assets WHERE superseded_by=? ORDER BY created_at", (of,)).fetchall()]

    def delete(self, id: str, *, scope: Optional[str] = None) -> tuple[bool, Optional[str]]:
        """Remove an asset from the catalog: its row, FTS entry, aliases, relations, and vector. (Bytes
        in the cache are left — regenerable, and may still be referenced by a placed entity.) Scope-
        enforced. Returns (ok, error)."""
        rec = self.get(id)
        if rec is None:
            return False, f"no asset {id!r}"
        if scope is not None and rec.get("scope") != scope:
            return False, f"asset {id!r} is not in your scope"
        with self._lock:
            self._db.execute("DELETE FROM assets WHERE id=?", (id,))
            self._db.execute("DELETE FROM assets_fts WHERE id=?", (id,))
            self._db.execute("DELETE FROM aliases WHERE asset_id=?", (id,))
            self._db.execute("DELETE FROM relations WHERE from_id=? OR to_id=?", (id, id))
            if self._vec:
                try:
                    self._db.execute("DELETE FROM assets_vec WHERE asset_id=?", (id,))
                except sqlite3.OperationalError:
                    pass
            self._db.commit()
        return True, None

    def query(self, sql: str, *, scope: str, limit: int = 200) -> list[dict]:
        """Read-only SQL over the catalog, **scoped to `scope` ∪ `public=1`**: runs on a fresh read-only
        connection where `assets` is a temp view of the caller's own rows plus every world-readable row
        (a friend on the same server discovers your public assets — specs/agents.md §2.2), with
        SELECT/PRAGMA-only + single-statement validation. Raises ValueError on a disallowed query."""
        s = sql.strip().rstrip(";").strip()
        low = s.lower()
        if not (low.startswith("select") or low.startswith("pragma")):
            raise ValueError("only SELECT / PRAGMA queries are allowed")
        if ";" in s:
            raise ValueError("only a single statement is allowed")
        if re.search(r"\b(attach|detach)\b|\bmain\s*\.|\btemp\s*\.|pragma\s+\w+\s*=", low):
            raise ValueError("disallowed (no ATTACH, schema-qualified tables, or PRAGMA writes)")
        if not re.fullmatch(r"[\w/.-]+", scope or ""):     # scope is inlined into the view → sanitize
            raise ValueError("bad scope")
        ro = sqlite3.connect(f"file:{self.path}?mode=ro", uri=True)
        ro.row_factory = sqlite3.Row
        try:
            # Hard agent wall: own scope ∪ public, but public only within the SAME agent segment
            # (scope + agent are sanitized to [\w/.-]+ above → safe to inline; no GLOB metachars).
            # The EXISTS half is many-to-many ownership: an asset granted to this scope is visible
            # here too, and the same agent wall applies to the grant (decisions.md §26).
            agent = agent_of(scope)
            # `superseded_by IS NULL` sits in the view rather than in each caller's SQL because this
            # is the one place every scoped read goes through — `dir`, the clip lists, the shell's
            # queries — and a tombstone showing up in any of them is the bug this column exists to end.
            ro.execute(f"CREATE TEMP VIEW assets AS SELECT * FROM main.assets "
                       f"WHERE superseded_by IS NULL AND ("
                       f"scope = '{scope}' OR (public = 1 AND scope GLOB '*/agents/{agent}') "
                       f"OR EXISTS (SELECT 1 FROM main.asset_scopes s "
                       f"WHERE s.asset_id = main.assets.id AND s.scope = '{scope}'))")
            return [dict(r) for r in ro.execute(s).fetchmany(limit)]
        finally:
            ro.close()

    def clear_embedding(self, id: str) -> None:
        """Remove an asset's vector and forget its space (so reindex won't think it's embedded)."""
        with self._lock:
            if self._vec:
                try:
                    self._db.execute("DELETE FROM assets_vec WHERE asset_id=?", (id,))
                except sqlite3.OperationalError:
                    pass                       # assets_vec not created yet — nothing to delete
            self._db.execute("UPDATE assets SET embed_model=NULL, embed_dim=NULL, embed_from=NULL "
                             "WHERE id=?", (id,))
            self._db.commit()

    def search(self, text: Optional[str] = None, *, kind: Optional[str] = None,
               scope: Optional[str] = None, limit: int = 20) -> list[dict]:
        """Phase-0 staged lookup: a user **alias** override first, then exact intent match, then FTS5
        keyword match (label/prompt/query/notes/tags); recency-ordered. (The confidence-tier + vector
        stages layer on top in Phases 1–2.) Each result carries a `match` label of how it was found.
        If `scope` is given, results are limited to the caller's own scope ∪ `public=1` rows (a friend
        on the same server discovers your public assets, not your private ones — specs/agents.md §2.2)."""
        results: list[dict] = []
        seen: set[str] = set()
        # Hard agent wall: only assets whose scope has the SAME agent segment, and within that, own
        # scope ∪ public (cross-user). `*/agents/<agent>` GLOB keeps public from crossing agents. The
        # `a.`-prefixed variant is for the join queries. Both consume the params `_scope_params` builds.
        sc = _scope_sql("", scope)
        sca = _scope_sql("a.", scope)
        scv: list[Any] = _scope_params(scope)

        def add(rows, how: str) -> None:
            for r in rows:
                if r["id"] in seen:
                    continue
                seen.add(r["id"])
                d = dict(r)
                d["match"] = how
                results.append(d)

        with self._lock:
            if not text:
                q = "SELECT * FROM assets WHERE 1=1" + (" AND kind=?" if kind else "") + sc
                args: list[Any] = ([kind] if kind else []) + scv
                q += " ORDER BY last_used DESC LIMIT ?"
                args.append(limit)
                add(self._db.execute(q, args).fetchall(), "recent")
                return results

            norm = normalize(text)
            # 1. alias override — "dog" → the pinned asset, ahead of everything else.
            aargs: list[Any] = [norm] + ([kind] if kind else []) + scv
            alias_rows = self._db.execute(
                "SELECT a.* FROM aliases al JOIN assets a ON a.id=al.asset_id WHERE al.alias=?"
                + (" AND a.kind=?" if kind else "") + sca,
                aargs,
            ).fetchall()
            add(alias_rows, "alias")

            # 2. exact intent match.
            q = ("SELECT * FROM assets WHERE (lower(trim(label))=? OR lower(trim(prompt))=? "
                 "OR lower(trim(query))=?)")
            args = [norm, norm, norm]
            if kind:
                q += " AND kind=?"
                args.append(kind)
            q += sc
            args += scv
            add(self._db.execute(q + " ORDER BY favorite DESC, last_used DESC", args).fetchall(), "exact")

            # 3. FTS keyword match (now covers notes/tags too).
            match = _fts_query(text)
            if match:
                fq = ("SELECT a.* FROM assets_fts f JOIN assets a ON a.id=f.id "
                      "WHERE assets_fts MATCH ?")
                fargs: list[Any] = [match]
                if kind:
                    fq += " AND a.kind=?"
                    fargs.append(kind)
                fq += sca
                fargs += scv
                fq += " ORDER BY rank LIMIT ?"
                fargs.append(limit)
                try:
                    add(self._db.execute(fq, fargs).fetchall(), "fts")
                except sqlite3.OperationalError:
                    pass  # malformed MATCH — earlier results still stand
        return results[:limit]

    def reject(self, asset_id: str, query: str) -> None:
        """Record that `asset_id` is the WRONG answer for `query` (e.g. the X-wing for 'starship
        enterprise') — a `reject` relation that `find()` filters out of future matches for it."""
        self.add_relation(asset_id, normalize(query), "reject")

    def find(self, text: Optional[str] = None, *, query_vec: Optional[list[float]] = None,
             kind: Optional[str] = None, scope: Optional[str] = None, limit: int = 20) -> dict:
        """The director-facing reuse query: staged match (alias → exact → FTS → vector), rejects
        filtered out, with a server-computed **confidence tier** so the LLM never thresholds a raw
        score. Returns {"candidates": [...], "confidence_tier": "strong"|"weak"|"none"}.

        - strong: an authoritative hit (a user alias, or an exact intent match) — safe to reuse.
        - weak:   only fuzzy hits (keyword/semantic) — offer, don't assume.
        - none:   nothing — generate/fetch fresh.
        """
        cands = self.search(text, kind=kind, scope=scope, limit=limit) if text else []
        seen = {c["id"] for c in cands}
        if query_vec:
            for v in self.vector_search(query_vec, kind=kind, scope=scope, limit=limit):
                if v["id"] not in seen:
                    seen.add(v["id"])
                    cands.append(v)
        if text:                                  # drop assets the user rejected for this query
            norm = normalize(text)
            with self._lock:
                rejected = {r["from_id"] for r in self._db.execute(
                    "SELECT from_id FROM relations WHERE to_id=? AND type='reject'", (norm,)).fetchall()}
            cands = [c for c in cands if c["id"] not in rejected]
        cands = cands[:limit]
        strong = any(c["match"] in ("alias", "exact") for c in cands)
        tier = "strong" if strong else ("weak" if cands else "none")
        return {"candidates": cands, "confidence_tier": tier}
