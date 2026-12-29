# Ops — backlog

What is not built yet in the ops dashboard. The current state is [`docs/specs/ops.md`](../specs/ops.md).

---

## Waiting for Daniel to test (built unattended, 2026-12-28)

Verified in the sandbox (a copy of the data, headless Chrome) and by the suites, not yet by a person on the
live setup. Strike an item when it has been tried.

**Before you start:** the live ops (:8070) and world server (:8080) are running code from before most of
this. Restart ops (it brings back nothing on its own: start world, agent, voice daniel-headset and log
again), then hard-reload the page (Cmd-Shift-R) and the headset's page.

1. **API keys** (overview card → manage…): the card shows set / last four; **test** one saved key; if you
   replace one, the "restart them" button. Check `.env` becomes owner-only after a save (`ls -l .env`).
2. **Stale retargets** (Assets → ⚙ → Stale retargets): find, then remove the 19; a snapshot appears.
3. **Retarget from the picker**: a figure → clip picker → "can be retargeted" → **retarget it for this figure**.
4. **Make live** (World tab → make live…): switch to another world and back; the headset should follow.
5. **Place** (an asset panel → ⤓ place): "in front of daniel" with the World tab or the headset connected;
   a skybox's ☁ sky. Placing another agent's asset says "shared with …".
6. **Restore** (⚙ → Snapshots → restore…): read the plan; restore; then restore its `before-restore` to undo.
7. **Talk from the World tab**: click into the world, allow the microphone (the prompt names the world's
   address, not ops'), hold **T** and speak; the agent should answer through the page.
8. **Share** (an asset's ✎ → owners): share with another agent, then ✕ to unshare; the creator can't be removed.
9. **Bulk** (Cmd-click and Shift-click cards): tag a few, untag them; open the delete plan (and cancel).
10. **Clip order** (a figure's clip picker → "by performer"): the long lists split per performer.
11. **Bulk retarget** (⚙ → Jobs → retarget-clips): figure A id → figure B id, dry run first; then `max 2`
    with commit, and check the two play on B. (Akari 9bdfa7657b6d6254.glb → bikini2 9c98bb3e6549132a.glb.)
12. **Search as the director** (the select beside the search box → "as daniel/agents/builder would"): type a
    request; check the tier and the stage tags match what the agent actually does.
13. **Compare clips** (a mesh figure's clip bar → ⇆ compare…): two clips side by side; pause and scrub move both.
14. **Splat avatar folder** (＋ add → "choose an avatar folder", then also try dragging a folder onto the
    results grid): the card lists only the avatar files; **check**; the real-person question must be answered
    before **import**; "yes" greys out public. Importing a folder that is already in the library says so and
    changes nothing (unless you answer "yes"). Use an AI-generated folder (e.g. splat-lab `lingerie`, which
    is already in the library, so it shows the "already there" path).
15. **Mark a real person** (a model's ✎ → "a real person"): ticking it greys out public; after save the
    detail shows the real-person banner and private. Unticking asks first.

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

- Edit links (a figure's shipped clips, voices) by hand. Sharing (owners) is built.

### Phase 4 — later

- Clip relevance beyond kind and voice. Every `use_count` is 0 today, so the "fits its rig" order is mostly
  kind then slot number, and 271 clips on Teacher's rig read as a long list of `1_idle` by different
  performers. Candidates: rank by the performer's similarity to this figure, or group by performer.

### Retargeting clips: built 2026-12-28 (spec §7.3, §7.5)

"Can be retargeted" in the clip picker with an explicit retarget button, and removing stale retargets, are
built. Left:

- Order "can be retargeted" by how alike the two bodies are, if that can be measured: today it is use, kind,
  voice, slot order. "By performer" (built) makes the long lists readable without measuring anything.

## The world tab, after the first version

Make live (spec §8.1), placing from the Assets tab (§7.7) and talking with T (§8) are built. Left:

- "In front of daniel" means in front of whichever client holds daniel's gaze: the headset while it is in
  XR (`GAZE_XR_HOLD`), else the browser. A "where the World tab's camera looks" choice would place for the
  desktop viewer even with the headset on.
