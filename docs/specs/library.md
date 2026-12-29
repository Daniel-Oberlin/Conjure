# The asset library — the spec

**Living spec.** Describes what is built and how it behaves today. Unfinished work, future directions,
and known problems live in [`docs/backlogs/library.md`](../backlogs/library.md); rejected alternatives
and the reasoning behind consequential forks live in [`docs/decisions.md`](../decisions.md).

This is the **catalog**: one durable, queryable record per procured asset, and the staged search that
lets an agent reuse something it made before instead of generating it again. It is the *leaf-content*
half of the two-store split in [`specs/agents.md §2.2`](./agents.md) — the other half is the world
document store.

---

## 1. What the library is for

The cache is keyed on **outputs** — image bytes by SHA-256, a model by its download URL. That gives no
reuse, because image generation is non-deterministic: the same prompt yields different bytes, a
different key, and a fresh paid call every time. The library keys on **intent** instead — the prompt or
query that produced the asset — and makes reuse an **explicit tool call** the agent makes and narrates,
never a hidden default.

Three properties follow, and they are the whole design:

- **The catalog is separate from the bytes.** A row's `source` is a pointer (`cache://<id>` today), so
  the same schema can index bytes it does not own.
- **Reuse is visible.** `search_library` returns candidates and a confidence tier; the agent decides and
  says what it did, so a wrong recall is correctable by the user in the next sentence.
- **The catalog is precious; the bytes are not.** Bytes are regenerable and content-addressed. Curation
  — your notes, ratings, aliases, rejections — is not, which is why `library.db` lives in the **data**
  tree (`~/.local/share/conjure/library.db`) beside worlds and spaces, not in the disposable cache.
  Nothing copies it aside: the protection is the migration rule in §2, not a backup.

## 2. The record

One SQLite file, schema-versioned by `PRAGMA user_version` (**v9** today). Known versions migrate in
place — ALTER, never DROP, because captions and user curation are not recoverable from the
content-addressed cache. Only a fresh or unrecognised database is rebuilt from disk. Before an upgrade
runs, the world server copies the catalog to `<data>/backups/` (install.md §4).

```sql
assets(
  id TEXT PRIMARY KEY,             -- <sha16>.<ext>, also the /assets filename
  kind TEXT,                       -- image | model | animation | audio | set | skybox |
                                   --   grounded_skybox | photo | …
  scope TEXT,                      -- <user>/agents/<agent> — the capability namespace (§5)
  public INTEGER DEFAULT 1,        -- visibility FLAG, never a path segment
  source TEXT,                     -- cache://<id> | nas://<path> | https://…
  filename TEXT,
  label TEXT, prompt TEXT, query TEXT,      -- intent: the reuse key
  params_json TEXT,                -- output-affecting params — part of the exact-match key
  provider TEXT, model TEXT,
  width INTEGER, height INTEGER,
  transparent INTEGER,             -- real alpha channel; NULL = unchecked
  licence TEXT, attribution TEXT, creator TEXT,
  attributes TEXT,                 -- kind-specific JSON: {tris,bbox}·model, {bpm,key}·audio
  notes TEXT, tags TEXT,           -- user curation, FTS-indexed
  rating INTEGER, favorite INTEGER,
  embed_model TEXT, embed_dim INTEGER,      -- which vector space this row's embedding is in
  embed_from TEXT,                 -- image | text: what that vector was DERIVED from, not this row's
                                   --   kind — a rendered model is an image vector (§6)
  superseded_by TEXT,              -- the id that REPLACED this row — a tombstone (§3)
  created_at REAL, last_used REAL, use_count INTEGER DEFAULT 0
)

aliases(alias, asset_id)                    -- "dog" → id: an authoritative reuse override
relations(from_id, to_id, type)             -- shipped_with, voiced_by, part_of, reject, …
                                            --   UNIQUE(from,to,type)
persons(id, name)                           -- reserved, empty
faces(id, asset_id, bbox, person_id)        -- reserved, empty

assets_fts  USING fts5(id UNINDEXED, label, prompt, query, notes, tags)
assets_vec  USING vec0(asset_id, kind, embedding float[N])   -- created LAZILY at the embedder's dim
vec_meta(dim)                               -- the dim assets_vec was built at
```

**A splat avatar is one row with parts.** Its `.ply` / `.bin` files are content-addressed in the
asset store like any blob but have no rows: they are named in the avatar model's `attributes.splat`
([`specs/figures.md §9a`](./figures.md)), served at `/assets/<id>` and found only through it. `gc` keeps
them as long as the row exists (`AssetLibrary.all_files` includes them) and also keeps every `/assets/`
reference anywhere in a world document. A component may pack several URLs into one string, so every
occurrence counts, not just the first.

**Core columns plus a per-kind `attributes` bag.** Truly-common fields are columns; kind-specific ones
live in JSON, so a new kind adds no columns and no null sprawl. `transparent` is the one field promoted
back out of `attributes` into a column, because it is *queried* — `WHERE transparent=1` finds decals,
and guessing it from a label was wrong often enough to matter.

`faces` and `persons` are reserved and stay empty. They exist so the NAS seam is honest about being a
sub-entity model rather than a column.

### 2a. Clips, audio, and what links them

Three kinds arrived together, because a captured character is not one file.

| kind | what it is | what the record carries |
|---|---|---|
| `animation` | a skeleton-only GLB: channels bound to bone **names**, no geometry | `clips`, `channels`, `targets`, `rig_sig`, and a descriptor — `duration_s`, `activity_deg_s`, `travel_deg` per bone, `dominant` |
| `audio` | the voice of a clip, or a room's ambience | `duration_s`, `sample_rate`, `channels`, `bitrate_kbps`, `role` |
| `set` | one capture, **asserted** at import | the grouping is not in the build — nothing links a character's registry to the room it appears in — so it is an argument, not a guess |

**`rig_sig` is what makes a clip and a figure comparable without either naming the other.** It
fingerprints a skeleton over its *mapped humanoid bones*, so the same value comes out of a character's
GLB and of a clip authored on it. Sixteen of twenty captured figures share one signature. Over the
mapped bones and not every node on purpose: two of them differ by 51 skirt and anatomy bones while
agreeing on all 37 core ones, and a fingerprint that split them would answer a question nobody asks.
`None` for a rig no map could be recovered from; a clip whose rest pose fails validation is
fingerprinted from its bone names ([`figures.md`](./figures.md), rev 4). `RIG_SIG_REV` stands apart from
`FRAME_REV` — a discovery fix can change a signature without changing what a signature *means*.

**The descriptor exists so a clip can be chosen before it has a name.** Slot names like `1_idle` are
per-figure labels: that one exists in 16 captures in 14 distinct versions, 10 to 43 seconds long.
Summing the angle between successive keyframe quaternions separates them objectively and costs one pass
over the accessors — `stands still, arms only` at 8 deg/s against `busy hands` at 66.

**Three axes, kept separate** ([decisions.md §27](../decisions.md)):

| question | answered by | nature |
|---|---|---|
| can it drive this skeleton? | `rig_sig` equality | mechanical, total |
| was it authored for this figure? | `shipped_with` | the original intent, unrecoverable once lost |
| does it need something in the room? | `wants_props`, parsed from the name | a **hint**, never a gate |

The third is why the first is not sufficiency: `pc_leanOnSink_headLeft` plays on any figure of the right
rig and is wrong on one standing in a field. 93 of 206 clip names call out a fixture.

Relations, in the table that was always there:

```
figure  --shipped_with-->  clip      the clips that shipped in the figure's OWN build
clip    --voiced_by----->  audio     MANY-TO-MANY: `1-4-5-7-10_idle` voices five clips
clip    --retargeted_from->clip      a clip rewritten onto another rig; its `voiced_by` edges copy
asset   --part_of------->  set       provenance only, never the compatibility test
```

Room sound is **not** an edge: `ambience` is a value of the audio row's `role`, beside `voice` and
`unlinked`, because nothing in a capture says which room a soundtrack belongs to.

### Seeing them — `show` and `dir`

Relations are only worth recording if they can be READ. Two surfaces, and no SQL:

**`show <asset>`** prints the `attributes` bag one scalar per row (a nested value is summarised, never
dumped — a clip's `travel_deg` is six joints) and then the links, grouped by type and direction:

```
  attributes        17 keys
  rig_sig           85e41f9b8e
  rigged            yes
  parts             {4 keys}: clothes_maiddress, model_britney, …
  links             22 edges
    → part_of         1  set        jane
    → shipped_with   21  animation  10_action, 10_idle, 1_action, 1_idle, +17
```

**`dir --rel TYPE`** adds a COLUMN, so a listing answers "which of these has a voice" in one pass
rather than one `show` per row. `--with NAME` narrows to assets linked to NAME; `--out` / `--in` pin
which way the edge points.

```
dir --kind animation --rel voiced_by            every clip, with its audio or a dash
dir --with jane_export --rel shipped_with       her 21 clips
dir --kind set --rel part_of --in               each set, with what belongs to it
```

**A `--with` name is disambiguated by the RELATION.** Labels collide constantly here by design: every
capture names its set after its figure, so `barbie` is both `set:barbie` and her model, and a flat
refusal made `--with barbie` useless for the most ordinary question there is. When exactly one
candidate has edges of the type asked for — only the model ships clips, only the set holds parts — that
is the one meant. Genuine ambiguity is still refused, and `3_idle` is the case that stays genuinely
ambiguous: the clip and the audio that voices it both touch a `voiced_by` edge, so only `--out`/`--in`
can separate them.

**The arrow is load-bearing.** Both directions is the default, because a figure's clips and the clips
one audio voices are the same question from opposite ends — but `part_of` fans IN 107 where it fans
OUT 15, so "the set this belongs to" and "the parts of this set" are very different lists.

**Listings page at 200 rows and say so** — `… (more than 200)`. `--all` lifts the cap, `--limit N`
sets it. A **glob always searches everything** regardless of the page size, because a search that
reads the first page is not a search: on the live catalog `dir *idle*` matched 32 of 183 and reported
no truncation at all, since the cut happened in the candidate set rather than the result and the
marker is itself a row the glob skips.

**A filter runs over every asset, then the listing is capped** — not the reverse. The 200-row cap used
to be applied while building rows, so a filter narrowed an arbitrary first page: measured on the live
catalog, `--kind animation` returned 98 of 364 and `--with jane_export` found **none** of her 21 clips
because they sat past the cut. A filter that silently narrows its own input is worse than no filter.

`conjure/capture_set.py` holds the rules, and the point of it is where they **stop**. A name that does
not parse is left unlinked rather than guessed — `HotelAction0`'s number indexes a script we do not
have, and 698 of 898 audio files across twenty captures attach to nothing by name. They are still
imported and still searchable; they simply carry no assertion.

## 3. Ingest — one write-through

Every **server** path that procures bytes catalogs them through the same registry (`register_asset` /
`_catalog_asset` in `server.py`), so there is no path that fills the cache without filling the catalog:

| Path | Enters via |
|---|---|
| image / skybox generation | `_store_image` |
| 3D model fetch | `AssetResolver.resolve` — the local Poly Pizza collection, then Poly Pizza (§3a) |
| files from disk | `POST /library/import` ← `conjure-import` CLI, handlers in `importer.py` |
| a retargeted clip | `register_asset` ← `POST /figure/clip` |

Offline ingest — `scripts/import_capture.py` (§9) — runs without the server and writes the bytes and
the row itself.

`importer.py` is an extensible handler registry — each handler claims extensions, confirms by magic
bytes (`sniff`), and extracts catalog metadata (`extract`). Images, stereo pairs, `.glb`/`.vrm` models,
clips and `.mp3` audio today. It has **no dependency on the running server** (stdlib + Pillow, trimesh
lazily), so it is unit-testable alone and reusable by any future scanner.

**Visibility is inherited, not chosen.** A new asset takes the live session's `public` flag
(`_inherit_visibility`, `server.py:1350`) and never overwrites a visibility the owner set later.

### 3a. The Poly Pizza collection — models used in place

Since November 2026 Poly Pizza's file host sits behind Cloudflare's Bot Fight Mode, which on their free
tier cannot exempt API users (the owner, 2026-11-17), so every automated download is refused; its search
endpoint also fails on many queries. Models are therefore downloaded **by hand** into one folder —
`poly_pizza_dir`, env `CONJURE_POLY_PIZZA_DIR`, default `assets/polypizza` beside the checkout — and used
**in place**. The folder is not imported: a model enters the cache and this catalog only when it is first
placed, and then only that one model (`LocalCollection` in `assets.py`).

**What it reads.** Loose `.glb` files named as Poly Pizza names its downloads (`<title> by <creator> -
<id>.glb`), and pack zips whose `.glb` members are named by title (`Beagle.glb`; a repeated title carries a
10-character id suffix, `Bird-h5IzAUdltz.glb`). Anything else — an OBJ-only zip, a stray file — is ignored.
The folder is **rescanned whenever its listing changes** (names, sizes, mtimes), so adding a pack, adding a
model or replacing a file needs no restart; a replaced file is re-extracted, because its cache key carries
the file's mtime. Removing a file stops it being found; a model already placed stays in the cache.

**Resolution order** (`AssetResolver.resolve`):

1. **A name match in the collection**, no network. Exact title, then the query inside a title ("couch" →
   "Couch Medium"), then a title inside the query ("a red sports car" → "Sports Car"); more shared words,
   then a shorter title, wins. **Equal matches are chosen at random each time** — four packs each hold a
   "Cow".
2. **Poly Pizza's search as a synonym bridge** — the first result the collection holds, by id or exact
   title ("dog" → a Beagle you have).
3. The top result's earlier download, if cached; else **a download, expected to be refused** — the error
   then says what is missing and to download it by hand.

**One search, not two catalogues.** `POST /library/search` (the director's `search_library`) answers from
the catalog as before and, for a text query of kind `model` or no kind, appends `collection`: name matches
from the folder not yet imported, ids `polypizza:<file>[#<member>]`, equal matches in random order. A
collection model already extracted is skipped there — it is a library asset, and is listed once, as that.
`collection_packs` summarises packs whose *name* matches ("animals" → Animal Kit, 25 models: Beagle, Bear,
…), which answers "what animals do I have?" where no model's name would. With no library hit, the tier
comes from the collection: `strong` for an exact title, else `weak`. `place_cached_asset` takes a
`polypizza:` id, extracts and catalogs that model, and places it — from then on it is an ordinary asset.

**Credit.** A loose file names its creator and Poly Pizza id, so it is credited `"Tree" by Marc Solà,
https://poly.pizza/m/<id>`. A pack file names neither creator nor licence, so it is credited to its pack
(`"Beagle" from the Animal Kit pack on Poly Pizza`) and the licence is left **blank rather than guessed**.
A model reached through step 2 takes the search result's real creator and licence.

### Supersession — what happens when the same thing arrives with new bytes

An id is a content address, so improving the converter and re-importing a capture writes **different
bytes and therefore a new row**, while the old one stays. Seen live: the roughness and mirror fixes
changed `Teacher_v1` and `bride_ready`, and the catalog then held two of each with a search returning
both and nothing to choose between them.

`library.supersede(old, new)` retires the previous row:

- **relations MOVE**, not copy. A figure carries 21 `shipped_with` edges keyed to its model id, and
  leaving them behind would make `dir --with` answer twice for one figure. Ownership and aliases move
  with them; an edge that would point at itself is dropped.
- **the row becomes a TOMBSTONE** — `superseded_by` set, FTS entry removed — and is **never deleted**.
  Three reasons, all pointing one way. The bytes are still on disk and a world that placed them still
  renders, so dropping the row would leave a live entity with geometry and no title, licence or
  attributes. `delete()` removes relations, which is precisely what this exists to carry forward. And
  identity above the bytes is an inference, so it has to be cheap to be wrong about.
- **a tombstone is reachable by id and by nothing else.** The predicate sits in `_scope_sql` and in
  `query()`'s scoped view rather than in each caller's SQL, because every read goes through one of
  those two — `dir`, the clip lists, `search`, `by_user` — and a tombstone surfacing in any of them is
  the bug the column exists to end.

`library.revive(id)` clears a tombstone, and it is not optional. An id is a content address in both
directions: improve a converter and a re-import writes new bytes onto a new row while the old steps
aside — **revert the change and the old bytes, and therefore the old id, come back onto a row that is
still marked retired.** `upsert` never touched `superseded_by`, so the re-import looked clean and the
asset stayed invisible. Measured live while backing out one composer change: the catalog went from 98
live models to **47**, each re-imported id written straight back into its own tombstone.

Deliberately NOT part of `upsert`, because most calls to that are partial writes — an embedding
backfill, a curation note — and having those clear a tombstone would resurrect everything ever retired.
Reviving is a claim that the asset is being INGESTED, so the ingest path says it explicitly. Relations
are not restored: `supersede` MOVED them, so they belong to whatever replaced the row, and an importer
is re-creating the ones it means anyway.

**What counts as "the same thing" is `(kind, label)` within ONE capture** — `import_capture.same_thing`.
The capture tag is the whole safety argument: two captures can ship different `computer_desk` bytes and
each keeps its row, because a row tagged only `jane` is never a candidate while importing `akari`.
Blocks the composition work in [`specs/captures.md`](./captures.md) §3,
which merges several containers into one asset and is therefore a re-import by definition.

**Copying the catalog needs the WAL.** It runs in `journal_mode=wal`, so `cp library.db` reads a stale
snapshot — a 4.1 MB `-wal` sat beside it during this work, and a probe built with `cp` was testing the
previous day's state. Use `sqlite3 src ".backup dst"` or `Connection.backup`, which is how the
supersession behaviour was finally verified against real data.

## 4. Search — four stages and a tier

`find()` is the director-facing query. It runs `search()`'s staged lookup, appends vector hits, drops
rejections, and labels the result with a **confidence tier** so the LLM never thresholds a raw float.

| Stage | How it matches | `match` label |
|---|---|---|
| 1 | **alias** — a user-pinned override (`"dog"` → id) | `alias` |
| 2 | **exact** — normalized `label` / `prompt` / `query` | `exact` |
| 3 | **FTS5** — keyword over label, prompt, query, notes, tags | `fts` |
| 4 | **vector** — L2 KNN on unit vectors (cosine order), kind-filtered | `vector` |

Then rejections are removed: a `reject` relation for the *exact normalized* query string excludes that
asset from the results.

**The tier is decided by stage, not by score:**

```python
strong = any(c["match"] in ("alias", "exact") for c in cands)
tier = "strong" if strong else ("weak" if cands else "none")
```

- **`strong`** — an authoritative hit (a user alias, or an exact intent match). Safe to reuse.
- **`weak`** — only fuzzy hits (keyword or semantic). Offer, don't assume.
- **`none`** — nothing. Generate or fetch fresh.

> **A semantic match can therefore never be `strong`**, however close the vector. That is a deliberate
> floor — an embedding distance is not evidence of *intent* the way a pinned alias is — but it means the
> vector stage's precision is currently unused for tiering. See
> [`backlogs/library.md`](../backlogs/library.md).

**Ranking within a stage** is `favorite DESC, last_used DESC` on the exact stage, FTS `rank` on the
keyword stage, and `distance` on the vector stage. There is no cross-stage quality ranking.

## 5. Scope — the hard agent wall

Scope is a capability injected by the runtime (`CONJURE_SCOPE`), never an LLM argument — the full model
is [`specs/agents.md §2`](./agents.md). In this store it is one SQL predicate, applied on every read:

```sql
scope = ? OR (public = 1 AND scope GLOB '*/agents/<agent>')
```

Two things fall out. A caller sees its **own** scope plus **public** rows — so a friend on the same
server discovers your public assets and not your private ones. And the `*/agents/<agent>` glob means
public **never crosses agents**: `builder` cannot see `outdoor`'s assets even when they are public, and
no prompt injection can widen that, because the predicate is baked into the handle the store hands out
rather than passed in.

Writes and deletes are checked per-id against the caller's scope. `query_assets` runs read-only SQL
against a **temp view on a read-only connection** with the predicate already applied, so an agent cannot
`SELECT` its way out.

### 5a. More than one owner

An asset id is a **content address** (`sha256(data)[:16] + ext`), so the id *is* the bytes and two
agents cannot hold one asset under two rows. Ownership is therefore a join table,
`asset_scopes(asset_id, scope)`, and the predicate gains a second half:

```sql
scope = ? OR (public = 1 AND scope GLOB '*/agents/<agent>')      -- the CREATING scope
  OR EXISTS (SELECT 1 FROM asset_scopes s WHERE s.asset_id = id AND s.scope = ?)   -- a grant
```

`assets.scope` remains the scope that *created* an asset — provenance, and what keeps every earlier
query meaning what it meant. A grant is **exact**: it names one scope and widens nothing, which is what
stops it being a way around the agent wall. `grant` / `revoke` / `transfer` / `owners`; a transfer is a
grant then a revoke, in that order so a failure leaves two owners rather than none.

**Import on use.** The one automatic grant is a visit ([`agents.md` §8.4a](./agents.md)): when an agent
visiting another agent's world uses an asset there — places it, edits it, plays it, or makes it — the
host's scope is granted ownership (`server._import_for_visit`). The bytes are not copied and the visitor
keeps its row, so both agents can find it afterwards. While visiting, a search covers the visitor's
library and the host's together.

**Curation is shared.** Notes, tags and rating live on the asset, so two owners cannot disagree about
one. That is knowingly given up — a composite `(id, scope)` key would have allowed it — and is a later
migration if it is ever wanted ([decisions.md §26](../decisions.md)). The join table carries no `public`
flag of its own: it had one briefly, and the first `update` that flipped an asset private proved why —
a copy of the flag per owner drifts the moment one owner changes it.

## 6. Embeddings

`Embedder` is a two-method protocol (`embed_text`, `embed_image`) with the model recorded per row, so
vectors are only ever compared within one space.

| Backend | When |
|---|---|
| `SigLipEmbedder` | local torch + transformers, **lazy** — no torch import until the first embed |
| `FakeEmbedder` | deterministic, dependency-free; what the tests use |
| `None` | torch absent → the server degrades to FTS + exact, entirely ML-free |

`build_embedder(settings)` picks by `embed_backend` (`auto` / `siglip` / `fake` / `none`) and returns
`None` rather than raising, which is what makes `torch` an optional dependency
(`pip install -e ".[embed]"`) instead of a boot requirement.

**The vector index holds image-derived vectors only.** The reason is measured, not theoretical: SigLIP
text↔text similarity sits at a much higher scale than text↔image, so text-derived vectors (model titles)
dominate every text query and bury the images — observed live at distance ~0.69 for model titles against
~1.33 for images. `reindex` actively **clears** any text-derived vector that crept in.

**The index asks provenance, not kind** (`embed_from`, v9). Each vector records what it was made *from* —
`image` or `text` — written by the branch that made it, because that is the only place which knows. The
rule used to be a kind test, which was the same question while only images had vectors and stopped being
the same question when `describe_figures --embed` began embedding a figure's **rendered thumbnail**: a
genuine image vector, at the same scale as the rest, living on a `model` row. Every `reindex` swept it
away and the figures quietly stopped being findable by look. A v8 row is backfilled with the old kind
test, so the upgrade itself moves nothing.

So a model *is* embedded when something has rendered it, and is otherwise found by FTS/exact on its
title. `reindex` cannot make such a vector — it has pixels for an image asset and none for a model — so
it clears on provenance and embeds on kind, and the asymmetry is deliberate.

`assets_vec` is created lazily at the live embedder's dimension and gated on the `sqlite-vec` extension
loading; absent either, search silently drops to stages 1–3.

## 7. Maintenance

Three director-facing tools, all scope-enforced:

- **`query_assets`** — read-only SQL for inspection (`SELECT kind, COUNT(*) FROM assets GROUP BY kind`).
- **`update_asset`** — the one mutator: `label`/`query`/`tags`/`notes`/`kind`/`rating`/`favorite`/
  `public`, plus `default_for` (writes an alias) and `reject_for` (writes a `reject` relation). Keeps
  FTS, the vector's `kind`, and aliases consistent.
- **`delete_asset`** — removes the row.

`update_asset` is the consolidation of two earlier tools that overlapped — `annotate_asset` (which only
*added* curation) and `correct_asset` (which *fixed* or *excluded*). One mutator, because the director
could not reliably pick between them.

Five operator passes, all off the request path, via `conjure-ctl` or `POST /library/*`:

| Command | What it does |
|---|---|
| `conjure-ctl reindex` | embed cataloged assets that have no vector; clear stray text-derived vectors |
| `conjure-ctl refresh-models` | re-derive every model's `attributes` and every clip's `rig_sig` from the bytes, after a build that changes what extraction knows; a refresh derives what the SERVER knows, so it warns when the running `FRAME_REV` is older than the code on disk |
| `conjure-ctl caption` | image→text for assets with **no label** (Gemini by default; `Captioner` is swappable) — makes bare backfilled images readable and FTS-searchable |
| `conjure-ctl retag-skyboxes` | re-tag wide images (aspect ≥ 1.9 — equirectangular) as `skybox`, fixing the vector's `kind` in place, no re-embed |
| `conjure-import` | ingest files from disk through `POST /library/import` |

Captioning exists because embeddings give **visual similarity only** — no readable text. A backfilled
image with no prompt showed a blank label and matched no keyword search even though vector search found
it fine. Generated assets now carry their prompt as the label, so this is a backfill tool — the one
ongoing use is `POST /library/import`, which captions a freshly-imported visual asset that arrived
without a label.

## 8. Why SQLite, and where it stops

Two jobs that scale differently. **Metadata, relations and FTS** are trivial for SQLite at 100k+ rows
and stay there. **Vector search** is the part that would graduate: `sqlite-vec` is brute-force KNN —
instant over hundreds or thousands, linear thereafter. The repository interface abstracts the vector
index specifically, so that swap is the one anticipated.

## 9. Surface reference

| Endpoint | Purpose |
|---|---|
| `POST /library/search` | staged reuse query — `query` text, or `image_id` for more-like-this → `{candidates, confidence_tier}` |
| `POST /library/import` | ingest a file from disk |
| `POST /library/reindex` | embed rows with no vector |
| `POST /library/refresh-models` | re-derive model attributes and clip signatures from the bytes |
| `POST /library/caption` | backfill labels for label-less visual assets |
| `POST /library/retag-skyboxes` | re-tag wide images as skyboxes |

**Admin (shell `dir`, `show`):** `POST /admin/tree` and `/admin/match` take optional `kind`, `related`,
`relation` and `direction` — so a capture's figure, sixty clips and thirty audio files can be asked
apart. `related` resolves an id or an exact label and refuses an ambiguous one rather than picking;
`relation` alone adds a column instead of filtering; `direction` is `out` | `in` | omitted for both;
`limit` is the page size, `0` for all.
`POST /admin/show` returns the attributes and the links (§2a).

**Admin (the ops Assets tab, [`ops.md` §7](./ops.md)):** these read the whole catalog with no scope predicate.
That is the operator's view, reachable only through ops, never from an agent's tools.
`GET /admin/assets` is `browse()`: filters `kind`, `owner` (a user or a full scope; a grant counts),
`q` (a plain substring over label, prompt, query, tags, notes and id), `favorite`, `retired` (tombstones
*instead of* live rows), `sort` (`recent` | `used` | `uses` | `label` | `kind`), `limit` and `offset`, plus
`facets()`. `GET /admin/assets/<id>` returns the row with its attributes parsed, `owners`, `aliases_of`, every
link with the other end's label and kind, what it replaced, its file, and `namespace.asset_uses`: each
document that places it, and which entities in it. `/admin/assets/<id>/skeleton` is a clip's stick-figure
plan (`conjure/skeleton_view.py`), and `/admin/assets/<id>/thumb` a cached WEBP of an image-kind asset, or
for a model or clip the ops page's own rendering, stored by `PUT` with a `rev` (ops.md §7.4). Nothing in the
catalog changes; thumbnails are cache. `/admin/assets/<id>/clips` is the clips a model can play, from
`clips_for_model` (its rig signature, what shipped with it, every live clip sharing the signature, which are
voiced), ranked and filtered by `clip_choice.rank` (ops.md §7.3). The operator's writes (`/admin/assets/<id>/update`, `/delete`,
`/admin/assets/import`, `/admin/assets/import_splat`, `/admin/polypizza/import`, `/admin/snapshot`, `/admin/gc/sweep`,
`/admin/assets/<id>/retarget`, `/admin/retargets/remove`, `/admin/live`) act on any owner's
row and are specified in ops.md §7.5–7.6; every destructive or bulk one copies the catalog first with
`AssetLibrary.snapshot` (SQLite's backup API) into `snapshots/`.

**Ownership:** `library.grant(id, scope)` / `revoke` / `transfer(id, from, to)` / `owners(id)` (§5a).
**Relations:** `add_relation(from, to, type)`, `related(id, type, reverse=)`, `relations_of(id)`.

**Importers** (`conjure/importer.py`): one handler per asset family, claiming extensions and confirming
by content — `image`, `model`, `animation`, `audio`, plus the stereo variant. `.glb` is claimed by two
of them, so `plan_import` asks the FILE: channels and no mesh is an `animation`.

**Capture ingest:** `scripts/import_capture.py <capture> [--commit]` — dry by default, because the bytes
are content-addressed and shared, so deleting a row is not the inverse of an import that went wrong.
Its linking rules are `conjure/capture_set.py`.

**MCP tools:** `search_library`, `place_cached_asset`, `query_assets`, `update_asset`, `delete_asset`.
`search_library` and `query_assets` are in `_READONLY_TOOLS`, so a `access: "read"` agent gets them and
none of the mutators ([`specs/agents.md §4`](./agents.md)).

**Config:** `embed_backend`, `embed_model`, `caption_*`. **Deps:** `sqlite-vec` is core; `torch` +
`transformers` are the optional `[embed]` group; `caption_provider=local` additionally needs
`torchvision`, which is the `[vision]` group. A missing group turns the feature off with a message
naming it — never a boot failure and never an ImportError mid-ingest.

## 10. Related specs

- [`specs/agents.md`](./agents.md) — scope as a capability, the two-store split, tool gating.
- [`specs/worlds-surfaces.md`](./worlds-surfaces.md) — how a placed asset becomes an entity.
- [`architecture.md §10`](../architecture.md) — the asset pipeline around this catalog, and which of
  its stages exist.
