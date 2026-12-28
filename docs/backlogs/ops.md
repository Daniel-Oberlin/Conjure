# Ops — backlog

What is not built yet in the ops dashboard. The current state is [`docs/specs/ops.md`](../specs/ops.md).

---

## The asset manager, after phase 1

Phase 1 (read-only browsing, "used in", previews with the stick-figure clip viewer) shipped 2026-12-28 as the
Assets tab, spec §7. Decided with Daniel on 2026-12-27:

- **Deletes take a snapshot first.** Before any destructive or bulk action, `library.db` is copied with SQLite's
  backup API (`Connection.backup`, never `cp`: the catalog runs in WAL mode, so a plain copy reads a stale
  state). He chose a snapshot over soft-delete with undo.
- **One operator view across every owner**, with owner as a filter, not a page per namespace. Built.
- **Clips must preview.** Built, as the stick figure.

### Phase 2 — curation

- Edit label, tags, notes, rating, favorite, public/private and kind, through an admin twin of `update_asset`
  that is told explicitly which owner it is acting for. The director's `update_asset` takes its scope from
  `CONJURE_SCOPE`, so it cannot serve an operator.
- Pin aliases (`default_for`) and rejections (`reject_for`).
- Delete a row, behind the snapshot, with "where it is used" shown in the confirmation. Deleting the row leaves
  the bytes, which `gc` collects. Tombstones stay undeletable (library.md "Supersession").
- A `gc` panel: report first (`/admin/gc`), confirm second.
- A real person's avatar must never be made public from here (`_is_real_person`).

### Phase 3 — adding

- Upload from the browser: a multipart twin of `POST /library/import`, which reads a path on the server's disk,
  plus a choice of owner.
- The Poly Pizza folder's models that have not been imported yet, as a source with an import button (the same
  extraction `place_cached_asset` does on first placement).
- Heavy jobs (`import_capture.py` with its dry run, `conjure-ctl reindex`, `refresh-models`, `caption`) as
  buttons that open an ops terminal tab running the real command, rather than as web forms.

### Phase 4 — later

- Edit links between assets, and grant/transfer ownership (`library.grant` / `transfer`).
- "Place this in the live world" via `place_cached_asset`.
- Clips side by side: the real question when `1_idle` exists in 14 versions.
- The director's staged search (`/library/search`) as a second search mode, showing its confidence tier. It is
  scoped to one agent, so it needs a scope picker.
- Clip relevance beyond kind and voice. Every `use_count` is 0 today, so the "fits its rig" order is mostly
  kind then slot number, and 271 clips on Teacher's rig read as a long list of `1_idle` by different
  performers. Candidates: rank by the performer's similarity to this figure, or group by performer.

### Retargeting clips (asked for 2026-12-28)

Today a clip is retargeted only as a side effect of playing it on a live figure in the room (`/figure/clip`,
tier 2): `retarget.retarget_clip` rewrites it onto the figure's rig, `register_asset` stores the result with
`retargeted_from`, `rig_sig` = the target's, `retarget_rev` and its `retarget_notes`, and the voice comes with
it. A later play finds it by (source, target signature, current `RETARGET_REV`). The Assets tab cannot reach
any of this, and nothing can remove a retarget.

**Retarget where feasible, from a model's clip picker.**

- Offer a fourth group, "can be retargeted": clips on OTHER signatures (`_retargetable_rows`). Only where it
  can work: the figure has a humanoid map (a non-empty `rig_sig`; Tamaki has none, and there is nothing to
  map through), the source clip has one, both files are in the store, and no current-revision retarget for
  that (clip, rig) pair exists already (if one does, it is already in "retargeted for it").
- The same filters as the other groups (props, still, short, repeats), and the shipped clips of figures
  that share the target's body proportions first, if that can be measured.
- An explicit action, never a side effect of choosing: "retarget for this figure" runs `retarget_clip`
  (about 9 s for a 40 s clip), stores the clip as the room does, and plays it. A refusal comes back with
  `retarget_clip`'s own reasons; the caveats (`retarget_notes`: "the skirt does not move") show with it.
  It writes the catalog, so it goes through the same route the room uses, factored out of `/figure/clip`,
  not a second implementation.
- Bulk: "retarget the shipped clips of figure A for figure B", as a job in an ops terminal (it is minutes
  of work), with a dry run that lists what would be made and what would be refused.

**Remove retargeted clips.**

- On a retargeted clip's detail panel, and as a filter in the results ("retargeted", "stale"). Behind the
  snapshot, as every delete is, with "where it is used" in the confirmation: an entity playing it keeps
  working until the clip is gone, then falls back to a fresh retarget on its next play.
- Removing deletes the row and its relations (`retargeted_from`, the copied `voiced_by`); the bytes stay
  for `gc`. The source clip and its voice are untouched. Removing is safe to regret: the next play on that
  figure recomputes it.
- **Stale retargets are the first candidates, and the catalog is full of them.** Measured 2026-12-28: 26
  retargeted clips from 12 sources, and only 7 at the current `RETARGET_REV` (8). The other 19 were made
  by revisions 2, 4, 5 and 6, or before the revision was recorded, and the server never reuses them,
  since the lookup asks for the current revision. 15 of them also have an empty `rig_sig`, so they match
  no figure at all. A "remove stale retargets" action (list first, confirm second) clears all 19. Until
  then, the 4 stale ones that still have a signature appear in the clip picker's "retargeted for it" group
  beside current ones, with nothing to tell them apart; the picker could hide or mark them meanwhile.

