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

### Phases 2 and 3 — curation and adding: built 2026-12-28 (spec §7.5, §7.6)

Left from them:

- Grant/transfer ownership and edit links (were phase 4, still open).
- A splat avatar folder from the browser (today `python -m conjure.splat_avatar`; it is several files and
  a `real_person` choice).
- Restoring a snapshot from the tab. Today: stop the world server, copy the file over `library.db`.
- Bulk curation (tag or delete a selection). Each would take one snapshot for the batch.

### Phase 4 — later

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

## The world tab, after the first version

The tab (spec §8) shows the live world; it never changes which world is live. Next, decided with Daniel
2026-12-28:

- **Make live.** A picker over a user's worlds (and sessions) that switches the live one through the world
  server's existing switch routes (`/session/switch`, the world switch), forwarded by name. Switching moves
  every client, the headset included, so the picker shows who is connected first (from `/admin/clients`):
  "daniel's headset is in space-2 and will move with it". Looking never switches anything.
- **Place from the Assets tab** (phase 4's "place this in the live world") lands where the world tab shows it.
- Check that the voice link works inside the iframe: the page is a different origin from ops (:443 against
  :8070), and the microphone is granted per origin.

