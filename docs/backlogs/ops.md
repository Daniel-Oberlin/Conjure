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

### Retargeting clips: built 2026-12-28 (spec §7.3, §7.5)

"Can be retargeted" in the clip picker with an explicit retarget button, and removing stale retargets, are
built. Left:

- Bulk: "retarget the shipped clips of figure A for figure B", as a job in an ops terminal (minutes of
  work), with a dry run listing what would be made and refused.
- Order "can be retargeted" by how alike the two bodies are, if that can be measured: today it is use, kind,
  voice, slot order, so 323 clips for bikini2 read as a long list of `1_idle` by performer.
- Remove one retargeted clip that is NOT stale: the ordinary 🗑 delete does it today, without saying that
  the next play recomputes it.

## The world tab, after the first version

Make live is built (spec §8.1). Left:

- **Place from the Assets tab** (phase 4's "place this in the live world") lands where the world tab shows it.
- Check that the voice link works inside the iframe: the page is a different origin from ops (:443 against
  :8070), and the microphone is granted per origin.
