"""The namespace — the user tree as an addressable filesystem (docs/specs/agents.md §6.4).

The shell's `dir` / `show` / `delete` see storage as a path space, and this module is the whole of that
view: resolving a path to a location, listing one level of it, describing one entry, and purging one.
The world server keeps the three `/admin/*` routes and calls in here.

Paths mirror STORAGE and are agent-explicit. The one thing that isn't obvious from the outside: worlds
live PER SESSION — `WorldRepository(USERS_DIR, sessions=…)` routes every per-name op to the scope's
ACTIVE session's `worlds/` dir. So two sessions under one agent each own a separate set of worlds, and
a listing that hides the session level merges them invisibly.

    /                                                   users
    /<user>                                             agents/ · spaces/
    /<user>/spaces[/<name>]                             spaces are user-level, shared across agents
    /<user>/spaces/<name>[/<room>]                      the rooms the scan found; renameable, by number too
    /<user>/agents[/<agent>]                            sessions/ · assets/ · worlds→
    /<user>/agents/<a>/assets[/<id>]                    library rows scoped `<user>/agents/<a>` (virtual —
                                                        assets are SQLite rows, not files)
    /<user>/agents/<a>/sessions[/<sid>]                 worlds/ · state/
    /<user>/agents/<a>/sessions/<sid>/worlds[/<name>]   <name> may be nested (`castle/hall`)
    /<user>/agents/<a>/worlds                           SHORTCUT → the ACTIVE session's worlds; resolves to
                                                        the real path, so it can never go stale
    /<user>/assets[/<id>]                               legacy rows scoped to a bare user (no agent segment)

`dir` lists ONE level (the old recursive dump was unusable at any real size); `show` returns one entry
in depth. Deletes refuse whatever is ACTIVE — autosave would resurrect it and leave the in-memory store
inconsistent.
"""
from __future__ import annotations

import fnmatch
import json
import re
from pathlib import Path
from typing import NamedTuple, Optional

from .config import VOID
from .rooms import display_name as room_display_name, room_id_for
from .world import NAME_SEGMENT, fold_accents, loose

# Exactly what a display NAME may contain (`world.NAME_SEGMENT`) — one definition, so a name can never be
# stored that this then refuses to address. `clean_name` enforces the same rule on write. Everything but
# a path separator or a control character is allowed: this is defence-in-depth, not the traversal gate —
# "."/".." are rejected in `resolve` and every segment is checked against an enumerated real set below.
# Display names may contain spaces ("Living Room"), so a path segment allows them; `/` is still the
# separator.
SEGMENT = re.compile(NAME_SEGMENT)


# --------------------------------------------------------------------------- the host binding
#
# Every function here reads the world server's repositories (`worlds`, `sessions`, `spaces`, `library`)
# and its live pointers (`active_scope`, `active_sid`, `active_world`, …). Those are module globals over
# there, and both kinds MOVE: `_init_state` rebinds the repositories, and the live pointers change on
# every world or session switch. So this module holds a reference to the host MODULE and reads the
# attribute at call time — capturing values at import would pin a test to the previous run's
# repositories, and capturing the pointers would freeze them at whatever was live when we loaded.
#
# A module reference rather than an import both avoids the cycle (the host imports us) and leaves a seam:
# a test can bind a stub with the handful of attributes below.

_host = None


def bind(host) -> None:
    """Point the namespace at the module owning the live state — `conjure.server` in the running app."""
    global _host
    _host = host


def _h():
    if _host is None:
        raise RuntimeError("conjure.namespace is unbound — call bind(server) before serving a request")
    return _host


class Loc(NamedTuple):
    """A resolved path. `kind` names what it points at; the rest is filled in as far as the path goes."""
    kind: str                      # root|user|agents|agent|sessions|session|worlds|world|assets|asset|
                                   # spaces|space|room
    user: str = ""
    agent: str = ""
    sid: str = ""
    name: str = ""                 # for a room: its SPACE id
    room: str = ""                 # a room's id within that space

    @property
    def scope(self) -> str:
        return f"{self.user}/agents/{self.agent}" if self.agent else ""

def _split(path: str) -> list[str]:
    return [s for s in (path or "").strip().strip("/").split("/") if s]

def active_user() -> str:
    return _h().active_scope.split("/", 1)[0]

def all_users() -> list[str]:
    return sorted(set(_h().worlds.list_users()) | set(_h().spaces.list_users()) | set(_h().library.list_users()))

def agents(user: str) -> list[str]:
    """Agent names for a user — those with worlds/sessions on disk, plus any that only own assets."""
    names = {s.rsplit("/", 1)[-1] for s in _h().worlds.user_scopes(user)}
    for row in _h().library.by_user(user, limit=10_000):
        sc = row.get("scope") or ""
        if "/agents/" in sc and sc.split("/", 1)[0] == user:
            names.add(sc.rsplit("/", 1)[-1])
    return sorted(names)

def resolve(path: str):
    """`path` → a `Loc`, or an error string. The `worlds` shortcut at agent level resolves here, so
    everything downstream only ever sees real, unambiguous locations."""
    segs = _split(path)
    for seg in segs:
        if seg in (".", "..") or not SEGMENT.fullmatch(seg):
            return f"bad path segment {seg!r}"
    if not segs:
        return Loc("root")
    user = segs[0]
    if user not in all_users():
        return f"no such user {user!r}"
    if len(segs) == 1:
        return Loc("user", user)

    cat = segs[1]
    if cat == "spaces":
        if len(segs) == 2:
            return Loc("spaces", user)
        space = _h().spaces.resolve(user, segs[2]) or segs[2]
        if len(segs) == 3:
            return Loc("space", user, name=space)
        if len(segs) > 4:
            return f"a room has nothing under it ({'/'.join(segs[4:])!r})"
        rooms, _ = space_rooms(user, space)
        rid = room_id_for(rooms, segs[3], bare_number=True)
        if rid is None:
            return f"no room {segs[3]!r} in {space_display(user, space)!r}"
        return Loc("room", user, name=space, room=rid)
    if cat == "assets":                                        # legacy: rows scoped to a bare user
        if len(segs) == 2:
            return Loc("assets", user)
        return _asset_loc(user, "", segs[2])
    if cat != "agents":
        return f"unknown category {cat!r} (agents|spaces)"
    if len(segs) == 2:
        return Loc("agents", user)

    agent = segs[2]
    if agent not in agents(user):
        return f"no agent {agent!r} for {user!r}"
    if len(segs) == 3:
        return Loc("agent", user, agent)

    scope = f"{user}/agents/{agent}"
    sub = segs[3]
    if sub == "assets":
        if len(segs) == 4:
            return Loc("assets", user, agent)
        return _asset_loc(user, agent, segs[4])
    if sub == "worlds":                                        # shortcut → the active session's worlds
        return resolve(f"/{scope}/sessions/{_h()._active_sid_for(scope)}/" + "/".join(segs[3:]))
    if sub == "state":                                         # agent-wide memory: outlives every session
        if len(segs) == 4:                                     # (specs/agents.md §7.4). `sid` empty = this one
            return Loc("state", user, agent)
        doc = "/".join(segs[4:])
        if doc not in _h().sessions.agent_state(scope).list():
            return f"no agent-wide state doc {doc!r} for {agent}"
        return Loc("statedoc", user, agent, "", doc)
    if sub != "sessions":
        return f"unknown category {sub!r} (worlds|sessions|state|assets)"
    if len(segs) == 4:
        return Loc("sessions", user, agent)

    # By id OR by display title, like every other addressable thing in a path (a world resolves either
    # way below, and so does a space). `dir` prints the title right there in the row, so refusing it here
    # made the listing a liar: `rename "Session 1" Home` came back "no session 'Session 1'".
    # `_resolve_sid` is the same resolver the /session/* endpoints use, so the shell and the API agree on
    # what a reference means. It stays dir-based — a session can hold worlds before anything writes its
    # `session.json`, and such a session is still a real, listable, deletable place.
    sid = _h()._resolve_sid(scope, segs[4])
    # The Loc carries the resolved ID, not the reference — for worlds and spaces as well as sessions, so
    # that one `Loc` means one thing whoever typed what. A rename can then never move a resolved location
    # out from under the command holding it, and `loc_path` is stable where `display_path` is readable.
    if sid is None:
        return f"no session {segs[4]!r} for {scope}"
    if len(segs) == 5:
        return Loc("session", user, agent, sid)
    if segs[5] == "state":
        # Listed as a child of a session since the namespace existed, and refused by this resolver the
        # whole time — so `dir` offered somewhere you could not go. It is the agent's own memory
        # (specs/agents.md §7.4) and worth reading when an agent behaves oddly.
        if len(segs) == 6:
            return Loc("state", user, agent, sid)
        doc = "/".join(segs[6:])
        if doc not in _state_store(f"{user}/agents/{agent}", sid).list():
            return f"no state doc {doc!r} in {sid}"
        return Loc("statedoc", user, agent, sid, doc)
    if segs[5] != "worlds":
        return f"unknown category {segs[5]!r} (worlds|state)"
    if len(segs) == 6:
        return Loc("worlds", user, agent, sid)
    # Verify it: without this, any trailing segments resolve to a `world` Loc and `cd`/`show` succeed on
    # a world that doesn't exist (worlds are flat now, so a name never spans segments).
    ref = "/".join(segs[6:])
    wid = _h()._session_worlds(f"{user}/agents/{agent}", sid).resolve(ref)
    if wid is None:
        return f"no world {ref!r} in {sid}"
    return Loc("world", user, agent, sid, wid)

def _asset_loc(user: str, agent: str, ref: str):
    """An asset reference → a `Loc`, or an error string. The id is the address, but a LABEL is what a
    listing shows, so a label is accepted when it names exactly one thing.

    An ambiguous label refuses and lists the candidates instead of guessing. That is deliberately
    different from a glob, which confirms a SET: a glob is intentionally plural — you typed `*` — while
    a bare name is a request for one thing, so offering to act on three would be answering a question
    nobody asked. The live catalog has four assets sharing one label and three more pairs, so this is
    the common case, not a corner."""
    if _h().library and _h().library.get(ref):
        return Loc("asset", user, agent, name=ref)             # an id always wins
    want = loose(ref)
    hits = [r for r in asset_rows(user, agent, limit=10_000)
            if r["kind"] == "asset" and loose(r["label"]) == want]
    if not hits:
        return f"no asset {ref!r} for {user!r}"
    if len(hits) == 1:
        return Loc("asset", user, agent, name=ref_of(hits[0]))
    lines = "\n".join(f"  {ref_of(r)}   {' · '.join(r.get('cells') or [])}" for r in hits)
    return f"{len(hits)} assets are called {ref!r} — name one:\n{lines}"


# What makes a path segment a PATTERN rather than a name. Deliberately no `**`: worlds are flat and the
# tree is four levels deep, so a recursive form would only ever mean "everything", which `dir` at the
# root already answers badly enough.
_GLOB = re.compile(r"[*?\[]")


def is_glob(segment: str) -> bool:
    return bool(_GLOB.search(segment or ""))


def _glob_key(s: str) -> str:
    """`loose`, but keeping the pattern characters — so `Kitchen *` and `kitchen*` mean the same thing
    for the same reason `Kitchen Table` and `kitchen-table` do."""
    s = re.sub(r"[\s_-]+", " ", fold_accents(s or "").strip().lower())
    return re.sub(r"[^a-z0-9 *?\[\]!^-]", "", s).strip()


def match(path: str, *, limit: int = 200):
    """Every location `path` names — a list of `Loc`, or an error string.

    A pattern is allowed in the LAST segment only, and expands against that container's DISPLAY names
    through the same folded key everything else matches on. Anything without a pattern is one `resolve`,
    so callers can use this everywhere and only the plural cases differ.

    `limit` is how many CANDIDATES to expand against, and it has to be passed through: with the default
    200 against 775 assets, `dir *idle*` searched a first page and matched whatever happened to be on
    it. Worse than the truncated listing it mirrors, because the `… (more than 200)` marker is a `note`
    row and the loop below skips notes — so the glob was silently narrow with nothing on screen saying
    so."""
    segs = _split(path)
    if not segs or not is_glob(segs[-1]):
        loc = resolve(path)
        return loc if isinstance(loc, str) else [loc]
    parent = resolve("/" + "/".join(segs[:-1]))
    if isinstance(parent, str):
        return parent
    want = _glob_key(segs[-1])
    out = []
    for row in children(parent, limit=limit):
        if row.get("kind") in ("category", "note", "shortcut"):
            continue
        if not fnmatch.fnmatchcase(_glob_key(row["label"]), want):
            continue
        loc = resolve(loc_path(parent) + "/" + ref_of(row))
        if not isinstance(loc, str):
            out.append(loc)
    return out


def loc_path(loc: Loc) -> str:
    """The canonical path for a `Loc` — what a shortcut resolves to, and what `cd` should remember."""
    p = {"root": "/", "user": f"/{loc.user}", "agents": f"/{loc.user}/agents",
         "spaces": f"/{loc.user}/spaces", "space": f"/{loc.user}/spaces/{loc.name}",
         "room": f"/{loc.user}/spaces/{loc.name}/{loc.room}",
         "agent": f"/{loc.user}/agents/{loc.agent}"}.get(loc.kind)
    if p:
        return p
    if loc.kind in ("assets", "asset"):
        base = f"/{loc.user}/agents/{loc.agent}/assets" if loc.agent else f"/{loc.user}/assets"
        return f"{base}/{loc.name}" if loc.kind == "asset" else base
    base = f"/{loc.user}/agents/{loc.agent}/sessions"
    if loc.kind == "sessions":
        return base
    if loc.kind == "session":
        return f"{base}/{loc.sid}"
    if loc.kind in ("state", "statedoc"):
        leaf = f"/{loc.name}" if loc.kind == "statedoc" else ""
        if not loc.sid:                                        # agent-wide (§7.4) — beside sessions/
            return f"/{loc.user}/agents/{loc.agent}/state{leaf}"
        return f"{base}/{loc.sid}/state{leaf}"
    return f"{base}/{loc.sid}/worlds" + (f"/{loc.name}" if loc.kind == "world" else "")

def label_of(loc: Loc) -> str:
    """The display name of whatever `loc` points at — its last path segment, in names."""
    if loc.kind == "world":
        try:
            return _h()._session_worlds(loc.scope, loc.sid).name_of(loc.name)
        except (OSError, ValueError, AttributeError):
            return loc.name
    if loc.kind == "space":
        return space_display(loc.user, loc.name)
    if loc.kind == "room":
        return room_display_name(space_rooms(loc.user, loc.name)[0], loc.room)
    if loc.kind == "session":
        return session_meta(loc.scope, loc.sid).get("title") or loc.sid
    if loc.kind == "asset":
        rec = (_h().library.get(loc.name) or {}) if _h().library else {}
        return (rec.get("label") or "").strip() or loc.name
    return {"root": "/", "user": loc.user, "agent": loc.agent}.get(loc.kind, loc.kind)


def display_path(loc: Loc) -> str:
    """The same location as `loc_path`, written in NAMES — what a person is shown and types back.

    `loc_path` is the canonical form and holds ids, so it survives a rename; this one is readable and
    does not. Both are returned by `/admin/{tree,show}` so a caller can remember the first and print the
    second (docs/backlogs/agents.md, phase 3)."""
    parts = loc_path(loc).split("/")
    # The session segment, wherever it sits — under `/worlds` and `/state` as well as at the leaf.
    # Rewriting only the leaf left `cd worlds` reading `sessions/session-1/worlds` while a world one
    # level down read `sessions/Session 1/worlds/<name>`: the same session, two names, one path.
    if loc.sid and "sessions" in parts:
        i = parts.index("sessions") + 1
        if i < len(parts) and parts[i] == loc.sid:
            parts[i] = session_meta(loc.scope, loc.sid).get("title") or loc.sid
    # Assets keep their id at the leaf. Everything else has a name that resolves, so showing the name is
    # showing an address; an asset label is neither unique nor guaranteed, so a label-valued path would
    # print something you cannot type back. `disk`/`dir` show the label in their own name column instead.
    if loc.kind in ("world", "space", "session", "room"):
        parts[-1] = label_of(loc)
    if loc.kind == "room":                                     # …and the space it is in
        parts[-2] = space_display(loc.user, loc.name)
    return "/".join(parts)


def node(label: str, kind: str, *cells: str, ref: str = "", active: bool = False) -> dict:
    """One listing row. `label` is what a person READS; `ref` is what they TYPE and what the server
    addresses the row by.

    They were one field until 2026-09-04, which is why the asset listing had to lead with an id: the
    row's display text was also its key, so `leaf_row` matched on it and the bulk delete passed it
    straight to `library.delete`. Anything renameable can keep them identical — a world's name IS how you
    address it — so `ref` is omitted unless it differs, and readers fall back to `label`.

    `cells` are the remaining columns, **already stringified but not yet laid out**: how wide they sit and
    whether they show at all is the renderer's business, and a terminal and a voice client answer that
    differently. They used to arrive as one pre-composed `detail` string, which is why no two listings
    ever lined up. Their meaning per listing is `COLUMNS`."""
    n: dict = {"label": label, "kind": kind}
    if ref and ref != label:
        n["ref"] = ref
    cells = tuple(c for c in cells)
    if any(cells):
        n["cells"] = list(cells)
    if active:
        n["active"] = True
    return n


def ref_of(row: dict) -> str:
    """What to address a row by — its `ref` where display and key differ, else its label."""
    return row.get("ref") or row.get("label", "")

# The header for each listing, `label` first. A kind absent here lists names only (users, categories,
# agents) and gets no header — a single column needs no explaining. `id` is appended by the renderer in
# long mode, and always for assets, where the id is genuinely the address rather than a curiosity.
COLUMNS = {
    "sessions": ["name", "worlds", "vis"],
    "worlds": ["name", "entities", "space"],
    "spaces": ["name", "surfaces", "geo", "vis"],
    "space": ["name", "surfaces", "size"],                    # a space lists its rooms
    "rooms": ["name", "surfaces", "size"],
    "assets": ["name", "type", "vis"],
    "state": ["name", "holds", "entries", "size"],
}


def columns_for(kind: str) -> list[str]:
    return list(COLUMNS.get(kind, []))


def _plural(n: int, noun: str, many: str = "") -> str:
    """`1 world` / `2 worlds`. The listing said "1 entities" for two years because the count and its noun
    were composed by f-string at each site."""
    return f"{n} {noun}" if n == 1 else f"{n} {many or noun + 's'}"


def world_label(scope: str, sid: str, ref: str) -> str:
    """A session's active-world reference → the name a person recognises.

    Resolves an id OR a name, because the field holds both in the wild: `/session/new` used to write the
    world's NAME while `_ensure_session` and the id migration wrote its ID. Newly written values are ids;
    this coerces the rest at read time rather than rewriting anyone's disk."""
    if not ref:
        return "—"
    try:
        wdir = _h()._session_worlds(scope, sid)
        wid = wdir.resolve(ref)
        return wdir.name_of(wid) if wid else ref
    except (OSError, ValueError, AttributeError):
        return ref


def space_label(env_space: str, world_owner: str = "") -> str:
    """`environment.space` → the space's display name. The stored form is `<owner>/<space-id>` (ids, so a
    rename strands nothing — `SpaceStore.rename`), which is unreadable in a listing. VOID reads as what it
    means to a person rather than as its sentinel."""
    ref = (env_space or "").strip()
    if not ref:
        return "?"
    if ref == VOID:
        # Verbatim, not "outdoor": a space could legitimately BE called outdoor, and a listing that
        # renders a sentinel as an ordinary word makes the two indistinguishable. The angle brackets say
        # "this is not a name".
        return VOID
    owner, _, sid = ref.rpartition("/")
    if not owner:
        return ref
    try:
        name = _h().spaces.name_of(owner, sid)
    except (OSError, ValueError, AttributeError):
        name = sid
    return name if owner == world_owner or not world_owner else f"{owner}'s {name}"


def world_row(scope: str, sid: str, ref: str) -> dict:
    """`ref` is an id or a name; the row is always LED by the name."""
    wdir = _h()._session_worlds(scope, sid)
    wid = wdir.resolve(ref)
    name = wdir.name_of(wid) if wid else ref
    live = scope == _h().active_scope and sid == _h().active_sid and wid == _h().active_world
    try:
        doc = wdir.load(wid or ref).doc
    except (OSError, ValueError):
        doc = {}
    env = doc.get("environment") or {}
    n = len(doc.get("entities") or [])
    space = space_label(env.get("space"), scope.split("/", 1)[0])
    return node(name, "world", _plural(n, "entity", "entities"), space, ref=wid or "", active=live)

def session_meta(scope: str, sid: str) -> dict:
    try:
        return _h().sessions.load_meta(scope, sid) or {}
    except (OSError, ValueError):                              # no session.json yet — still a real session
        return {}

def session_row(scope: str, sid: str) -> dict:
    """Led by the TITLE, like a world row is led by its name — that's what you address it as, and titles
    are renameable and unique now. The id rides in `ref`: it is the stable handle when a title is in flux,
    and what a just-created session answers to before anyone names it, but it is not what you read a list
    for. `dir -l` and `disk` show it."""
    meta = session_meta(scope, sid)
    live = scope == _h().active_scope and sid == _h().active_sid
    nw = len(_h()._session_worlds(scope, sid).list())
    vis = "public" if meta.get("public", True) else "private"
    title = meta.get("title") or sid
    return node(title, "session", _plural(nw, "world"), vis, ref=sid, active=live)

def _last_world_label(sp: dict) -> str:
    """A space's back-reference is a world ID; show the name a person would recognise."""
    ls, lw = sp.get("last_scope"), sp.get("last_world")
    if not ls or not lw:
        return "—"
    try:
        return f"{ls} / {_h().worlds.name_of(ls, lw)}"
    except (OSError, ValueError):
        return f"{ls} / {lw}"

def space_row(user: str, ref: str) -> dict:
    sid = _h().spaces.resolve(user, ref) or ref
    try:
        sp = _h().spaces.load(user, sid)
    except (OSError, ValueError):
        sp = {}
    name = (sp.get("name") or "").strip() or sid          # label by NAME; the id shows in `show`
    live = user == _h().active_space_owner and sid == _h().active_space
    geo = "geo✓" if sp.get("geolocation") else "geo✗"
    vis = "public" if sp.get("public", True) else "private"
    return node(name, "space", _plural(len(sp.get("surfaces") or []), "surface"), geo, vis,
                ref=sid, active=live)

def space_display(user: str, sid: str) -> str:
    try:
        return _h().spaces.name_of(user, sid)
    except (OSError, ValueError, AttributeError):
        return sid


def _space_is_live(user: str, sid: str) -> bool:
    h = _h()
    return user == getattr(h, "active_space_owner", None) and sid == getattr(h, "active_space", None) \
        and not h._no_space()


def space_rooms(user: str, sid: str) -> tuple[dict, list[dict]]:
    """A space's rooms and real surfaces → `(rooms, surfaces)`.

    From the LIVE world when the space is the active one: a rename or a fresh scan lands there first and
    reaches the space file on the next save, so reading the file would show a room by its old name for a
    moment after you renamed it. Any other space is only on disk."""
    h = _h()
    if _space_is_live(user, sid):
        doc = h.store.doc
        return ((doc.get("environment") or {}).get("rooms") or {},
                [e for e in doc.get("entities") or [] if (e.get("meta") or {}).get("real")])
    try:
        sp = h.spaces.load(user, sid)
    except (OSError, ValueError):
        return {}, []
    return sp.get("rooms") or {}, sp.get("surfaces") or []


def _room_members(surfaces: list[dict], rid: str) -> list[dict]:
    return [e for e in surfaces if (e.get("meta") or {}).get("room") == rid]


def _room_size(rec: dict) -> str:
    bd = rec.get("boundary") or {}
    size = bd.get("size")
    if not (isinstance(size, list) and len(size) == 2):
        return ""
    return f"{size[0]:.1f} × {size[1]:.1f} m"


def room_rows(user: str, sid: str) -> list[dict]:
    """A space's rooms, in the order the scan numbered them.

    A room record with no surfaces and no name is LEFT OVER — the scan that made it saw floors the device
    later replaced — so it is folded into one note rather than listed as a place you could stand in. It
    still resolves by path, and a named one is always listed, so nothing a user chose is hidden."""
    rooms, surfaces = space_rooms(user, sid)
    h = _h()
    here = set()
    if _space_is_live(user, sid):
        by_floor = {rec.get("floor"): rid for rid, rec in rooms.items() if rec.get("floor")}
        here = {by_floor.get(f) for f in (getattr(h, "standing", {}) or {}).values()}
    rows, empty = [], []
    for rid in sorted(rooms, key=lambda r: (rooms[r].get("n") or 0, r)):
        rec, n = rooms[rid], len(_room_members(surfaces, rid))
        if not n and not (rec.get("name") or "").strip():
            empty.append(room_display_name(rooms, rid))
            continue
        rows.append(node(room_display_name(rooms, rid), "room", _plural(n, "surface"), _room_size(rec),
                         ref=rid, active=rid in here))
    if empty:
        rows.append(node(f"({_plural(len(empty), 'empty room record')}: {', '.join(empty)})", "note"))
    return rows


def _describe(v) -> str:
    """One line for a value of unknown shape — its size when it has one, itself when it is small."""
    if isinstance(v, dict):
        return "{" + ", ".join(list(v)[:6]) + ("…" if len(v) > 6 else "") + "}"
    if isinstance(v, list):
        return f"[{_plural(len(v), 'item')}]"
    text = json.dumps(v) if not isinstance(v, str) else v
    return text if len(text) <= 60 else text[:59] + "…"


def _state_store(scope: str, sid: str):
    """A state Loc's store: the session's, or — with no `sid` — the agent-wide one (§7.4)."""
    return _h().sessions.state(scope, sid) if sid else _h().sessions.agent_state(scope)


def _state_dir(scope: str, sid: str):
    return _h().sessions.state_dir(scope, sid) if sid else _h().sessions.agent_state_dir(scope)


def state_row(scope: str, sid: str, doc: str) -> dict:
    """A state doc, summarised by what it holds — the shape is the agent's, not ours (§7.4), so the only
    honest summary is its size and how many top-level entries it has."""
    store = _state_store(scope, sid)
    try:
        data = store.read(doc)
    except (OSError, ValueError):
        data = None
    n = len(data) if isinstance(data, (dict, list)) else 0
    kind = "object" if isinstance(data, dict) else "list" if isinstance(data, list) else "value"
    try:
        size = store._path(doc).stat().st_size
    except OSError:
        size = 0
    return node(doc, "statedoc", kind, _plural(n, "entry", "entries"), f"{size} B")


def asset_rows(user: str, agent: str, limit: int = 200) -> list[dict]:
    """Assets whose scope is exactly `<user>/agents/<agent>` — the same hard boundary `agent_of()`
    enforces. `agent=""` selects the legacy rows scoped to a bare user."""
    want = f"{user}/agents/{agent}" if agent else user
    out = []
    for r in _h().library.by_user(user, limit=10_000):
        if (r.get("scope") or "") != want:
            continue
        vis = "public" if r.get("public", 1) else "private"
        # Led by the LABEL, like every other row. The id stays as `ref`, because it is genuinely the
        # address here: labels are auto-generated by the caption backfill and are neither unique nor
        # guaranteed present, so an ambiguous one is refused rather than guessed at.
        out.append(node((r.get("label") or "").strip() or "(unlabelled)", "asset",
                        r.get("kind") or "?", vis, ref=r["id"]))
        if len(out) >= limit:
            out.append(node(f"… (more than {limit})", "note"))
            break
    return out

def cap_rows(rows: list[dict], limit: int) -> list[dict]:
    """Truncate a listing and say so, in the same shape `asset_rows` uses.

    Exists so the cap can be applied AFTER filtering. It used to be applied inside `asset_rows`, which
    meant `dir --kind animation` filtered an arbitrary first-200 slice of 775 assets and showed 98 of
    364 — and `--with jane_export` found none of her 21 clips, because they were past the cut. A filter
    that silently narrows its own input is worse than no filter.
    """
    if len(rows) <= limit:
        return rows
    return rows[:limit] + [node(f"… (more than {limit})", "note")]


def children(loc: Loc, *, limit: int = 200) -> list[dict]:
    """One level below `loc` — never recursive."""
    if loc.kind == "root":
        return [node(u, "user", active=(u == active_user())) for u in all_users()]
    if loc.kind == "user":
        return [node("agents", "category"), node("spaces", "category")] + \
               ([node("assets", "category", "legacy (no agent)")] if asset_rows(loc.user, "") else [])
    if loc.kind == "agents":
        return [node(a, "agent", active=(f"{loc.user}/agents/{a}" == _h().active_scope))
                for a in agents(loc.user)]
    if loc.kind == "agent":
        sid = _h()._active_sid_for(loc.scope)
        return [node("sessions", "category"), node("state", "category"), node("assets", "category"),
                node("worlds", "shortcut", f"→ sessions/{sid}/worlds" if sid else "→ (no active session)")]
    if loc.kind == "sessions":
        return [session_row(loc.scope, s) for s in _h().sessions.list(loc.scope)]
    if loc.kind == "session":
        return [node("worlds", "category"), node("state", "category")]
    if loc.kind == "state":
        return [state_row(loc.scope, loc.sid, d) for d in _state_store(loc.scope, loc.sid).list()]
    if loc.kind == "worlds":
        return [world_row(loc.scope, loc.sid, n) for n in _h()._session_worlds(loc.scope, loc.sid).list()]
    if loc.kind == "spaces":
        return [space_row(loc.user, n) for n in _h().spaces.list(loc.user)]
    if loc.kind == "space":
        return room_rows(loc.user, loc.name)
    if loc.kind == "assets":
        return asset_rows(loc.user, loc.agent, limit=limit)
    return []                                                  # a leaf: world/room/asset/user item

def _attribute_rows(rec: dict) -> list[list]:
    """The `attributes` bag, one row per SCALAR. `show` reported nine columns and none of them, so
    `rig_sig`, `duration_s`, `clip_kind` and `parts` — the facts that decide which of six near-identical
    assets you want — were only reachable by querying SQL by hand.

    Scalars get a row each; a nested value is summarised rather than dumped, because a clip's
    `travel_deg` is six joints and `parts` is fifteen meshes and neither reads as a field."""
    import json as _json
    try:
        attrs = _json.loads(rec.get("attributes") or "{}")
    except (TypeError, ValueError):
        return []
    if not isinstance(attrs, dict) or not attrs:
        return []
    rows: list[list] = []
    for key in sorted(attrs):
        value = attrs[key]
        if isinstance(value, bool):
            text = "yes" if value else "no"
        elif isinstance(value, (int, float, str)) or value is None:
            text = "—" if value is None or value == "" else str(value)
        elif isinstance(value, dict):
            text = f"{{{_plural(len(value), 'key')}}}: " + ", ".join(list(value)[:6])
            if len(value) > 6:
                text += ", …"
        elif isinstance(value, list):
            text = ", ".join(str(v) for v in value[:6]) + (", …" if len(value) > 6 else "") or "—"
        else:
            text = str(value)
        rows.append([key, text])
    return [["attributes", _plural(len(attrs), "key")]] + rows


def _link_rows(asset_id: str) -> list[list]:
    """One row per relation type and direction — the asset's neighbourhood.

    Grouped by type rather than listed per edge: a figure has 21 `shipped_with` clips and a set has 107
    parts, so an edge list is a wall. The arrow is the DIRECTION, which is the thing that separates "the
    clips that shipped with her" from "the set she belongs to"."""
    lib = _h().library
    if lib is None:
        return []
    try:
        edges = lib.relations_of(asset_id)
    except Exception:                                   # noqa: BLE001 — show must not fail on a link
        return []
    if not edges:
        return [["links", "none"]]
    groups: dict = {}
    for e in edges:
        groups.setdefault((e["type"], e["direction"]), []).append(e["other"])
    rows: list[list] = [["links", _plural(len(edges), "edge")]]
    for (rel, direction), others in sorted(groups.items()):
        kinds: dict = {}
        names: list[str] = []
        for oid in others:
            rec = lib.get(oid) or {}
            kinds[rec.get("kind") or "?"] = kinds.get(rec.get("kind") or "?", 0) + 1
            names.append(rec.get("label") or oid)
        arrow = "→" if direction == "out" else "←"
        shown = ", ".join(sorted(names)[:4]) + (f", +{len(names) - 4}" if len(names) > 4 else "")
        rows.append([f"  {arrow} {rel}",
                     f"{len(others):>3}  {'/'.join(sorted(kinds))}  {shown}"])
    return rows


def leaf_row(loc: Loc) -> Optional[dict]:
    """The one-line row for a leaf, so `dir <leaf>` shows the item rather than nothing."""
    if loc.kind == "world":
        return world_row(loc.scope, loc.sid, loc.name)
    if loc.kind == "session":
        return session_row(loc.scope, loc.sid)
    if loc.kind == "space":
        return space_row(loc.user, loc.name)
    if loc.kind == "room":
        return next((r for r in room_rows(loc.user, loc.name) if ref_of(r) == loc.room), None) or \
            node(label_of(loc), "room", "0 surfaces", ref=loc.room)
    if loc.kind == "asset":
        return next((r for r in asset_rows(loc.user, loc.agent) if ref_of(r) == loc.name), None)
    if loc.kind == "statedoc":
        return state_row(loc.scope, loc.sid, loc.name)
    return None

def _stat(role: str, path, note: str = "", *, required: bool = True) -> dict:
    """One on-disk thing. Reports what is ACTUALLY there rather than what the catalog claims: row and
    blob drift apart (the live install carries 436 MB of files no row points at), so a path composed
    from a record and never checked is a path that lies."""
    p = Path(path)
    entry: dict = {"role": role, "path": str(p)}
    if note:
        entry["note"] = note
    try:
        st = p.stat()
        entry["size"] = st.st_size if p.is_file() else None
        entry["mtime"] = st.st_mtime
    except OSError:
        # Absent-and-expected is a fault worth naming; absent-and-not-yet-written is ordinary. A session
        # that nobody has spoken in HAS no transcript, and calling that "missing" sends you looking for a
        # bug. A blob a catalog row points at is the other case.
        entry["missing" if required else "absent"] = True
    return entry


def files(loc: Loc) -> list[dict]:
    """Every real thing `loc` is made of on disk (shell `disk`).

    Deliberately a LIST, because "the file" is a lie for three of the six kinds. A session is a
    directory of four things. An asset is a `library.db` row plus a blob — and, for a model downloaded
    from poly.pizza, plus a `.json` sidecar carrying the licence and attribution, which a file-only
    answer would silently drop. Only a world and a space are single documents."""
    h = _h()
    if loc.kind == "world":
        p = h._session_worlds(loc.scope, loc.sid).path_of(loc.name)
        return [_stat("doc", p)] if p else []
    if loc.kind == "session":
        return [_stat("dir", h.sessions.dir(loc.scope, loc.sid)),
                _stat("meta", h.sessions.meta_path(loc.scope, loc.sid)),
                _stat("transcript", h.sessions.transcript_path(loc.scope, loc.sid), required=False),
                _stat("state", h.sessions.state_dir(loc.scope, loc.sid), required=False)]
    if loc.kind in ("space", "room"):                          # a room is a record in its space's doc
        p = h.spaces.path_of(loc.user, loc.name)
        return [_stat("doc", p, f"rooms.{loc.room}" if loc.kind == "room" else "")] if p else []
    if loc.kind == "asset":
        rec = h.library.get(loc.name) if h.library else None
        out = []
        fn = (rec or {}).get("filename") or loc.name
        if fn:
            out.append(_stat("blob", Path(h.ASSET_CACHE) / fn))
            side = Path(h.ASSET_CACHE) / (Path(fn).stem + ".json")
            if side.exists():                                  # poly.pizza writes licence + attribution here
                out.append(_stat("sidecar", side))
        out.append(_stat("row", h.library.path, f"assets.id = {loc.name!r}") if h.library
                   else {"role": "row", "path": "?", "missing": True})
        src = (rec or {}).get("source")
        if src:
            out.append({"role": "source", "path": src})
        return out
    if loc.kind == "statedoc":
        return [_stat("doc", _state_store(loc.scope, loc.sid)._path(loc.name))]
    if loc.kind == "state":
        return [_stat("dir", _state_dir(loc.scope, loc.sid), required=False)]
    if loc.kind in ("worlds",):
        return [_stat("dir", h.sessions.worlds_dir(loc.scope, loc.sid))]
    if loc.kind in ("sessions",):
        return [_stat("dir", h.sessions.dir(loc.scope, "").parent)]
    if loc.kind == "spaces":
        return [_stat("dir", h.spaces.dir_of(loc.user))]
    if loc.kind in ("assets",):
        return [_stat("dir", h.ASSET_CACHE, "shared by every user — assets are content-addressed")]
    if loc.kind == "agent":
        return [_stat("dir", Path(h.USERS_DIR) / loc.user / "agents" / loc.agent)]
    if loc.kind in ("user", "agents"):
        base = Path(h.USERS_DIR) / loc.user
        return [_stat("dir", base / "agents" if loc.kind == "agents" else base)]
    return [_stat("dir", h.USERS_DIR)]


def _world_refs() -> tuple[set, int, Optional[str]]:
    """Every asset id any world on disk references → `(ids, docs scanned, error)`. An unreadable document
    is an ERROR, not a document that references nothing — see `garbage`."""
    h = _h()
    # The root the REPOSITORIES are using, not the module-level `USERS_DIR` — they can disagree (a test
    # points the repositories at a tmp tree and leaves the constant alone), and a sweep that scans a
    # different tree from the one it is deleting against would call live assets garbage.
    users = Path(getattr(h.sessions, "root", None) or h.USERS_DIR)
    refs: set = set()
    scanned = 0
    for doc in sorted(users.rglob("*.json")) if users.is_dir() else []:
        try:
            refs |= h._referenced_asset_ids(json.loads(doc.read_text()))
        except (OSError, ValueError) as exc:
            return refs, scanned, (f"unreadable {doc.name} ({exc}) — sweep aborted rather than treat it as "
                                   f"referencing nothing")
        scanned += 1
    return refs, scanned, None


def assets_placed(asset_ids: "set[str]") -> dict:
    """How many documents on disk reference each of `asset_ids` → `{counts: {id: n}, docs}`: the bulk form of
    `asset_uses`, one walk for a whole selection (a walk per id reads every world each time)."""
    h = _h()
    users = Path(getattr(h.sessions, "root", None) or h.USERS_DIR)
    counts: dict[str, int] = {}
    scanned = 0
    for doc_path in sorted(users.rglob("*.json")) if users.is_dir() else []:
        try:
            doc = json.loads(doc_path.read_text())
        except (OSError, ValueError):
            continue
        scanned += 1
        for i in h._referenced_asset_ids(doc) & asset_ids:
            counts[i] = counts.get(i, 0) + 1
    return {"counts": counts, "docs": scanned}


def asset_uses(asset_id: str) -> dict:
    """Where `asset_id` is placed → `{uses: [...], docs, error}` — the ops Assets tab's "used in".

    The same schema-agnostic walk as `_world_refs` (any `/assets/<id>` string), kept per DOCUMENT and per
    ENTITY rather than unioned, because the question here is "what breaks if this goes", which a keep-set
    cannot answer. A world reads as its name and canonical path; any other document that references the
    asset (a space's surface styling, a session's state) is reported by its path under `users/`, so
    nothing that holds a reference is left out just because it is not a world.

    Reads what is on DISK: the live world reaches it within one autosave, so a placement made seconds ago
    can be missing. Said in the result rather than papered over."""
    h = _h()
    users = Path(getattr(h.sessions, "root", None) or h.USERS_DIR)
    uses: list[dict] = []
    scanned = 0
    for doc_path in sorted(users.rglob("*.json")) if users.is_dir() else []:
        try:
            doc = json.loads(doc_path.read_text())
        except (OSError, ValueError) as exc:
            return {"ok": False, "error": f"unreadable {doc_path.name} ({exc})", "uses": uses, "docs": scanned}
        scanned += 1
        if asset_id not in h._referenced_asset_ids(doc):
            continue
        rel = doc_path.relative_to(users).parts
        entities = [str(e.get("id") or "?") for e in (doc.get("entities") or []) if isinstance(e, dict)
                    and asset_id in h._referenced_asset_ids(e)] if isinstance(doc, dict) else []
        env = asset_id in h._referenced_asset_ids(doc.get("environment") or {}) if isinstance(doc, dict) else False
        # <user>/agents/<agent>/sessions/<sid>/worlds/<wid>.json — a world.
        if len(rel) == 7 and rel[1] == "agents" and rel[3] == "sessions" and rel[5] == "worlds":
            loc = Loc("world", user=rel[0], agent=rel[2], sid=rel[4], name=doc_path.stem)
            live = (loc.scope == h.active_scope and loc.sid == h.active_sid and loc.name == h.active_world)
            uses.append({"kind": "world", "path": loc_path(loc), "display": display_path(loc),
                         "label": label_of(loc), "scope": loc.scope, "live": live,
                         "entities": entities, "environment": env})
        else:
            uses.append({"kind": "document", "path": "/".join(rel), "display": "/".join(rel),
                         "label": doc_path.name, "scope": "", "live": False,
                         "entities": entities, "environment": env})
    return {"ok": True, "uses": uses, "docs": scanned}


# Above this share of local rows, "their files are gone" is far likelier to mean the asset folder is the
# wrong one (an unmounted volume, a mis-set data dir) than that someone deleted them, and the sweep would
# empty the catalog. Small catalogs are exempt — losing 3 of 4 files by hand is plausible.
_DANGLING_LIMIT = 0.5
_DANGLING_FLOOR = 20


def dangling(refs: Optional[set] = None) -> dict:
    """Library rows whose file is no longer in the asset store (shell `gc`).

    The reverse of `garbage`: there a file has no row, here a row has no file — what deleting images by
    hand in the asset folder leaves behind. Such a row still appears in search and in `dir`, and placing
    it yields a broken model or a blank picture. A row that a world still references is reported as such,
    because removing the row does not mend that world; its picture is already gone.

    Refuses outright when the asset folder is missing, or when most rows look dangling — both say the
    folder is wrong, not that the files went."""
    h = _h()
    if not h.library:
        return {"ok": True, "rows": []}
    assets = Path(h.ASSET_CACHE)
    if not assets.is_dir():
        return {"ok": False, "error": f"the asset folder {assets} does not exist — refusing to call every "
                                      f"library entry missing"}
    local = h.library.local_rows()
    gone = [r for r in local if not (assets / r["filename"]).exists()]
    if len(gone) > _DANGLING_FLOOR and len(gone) > _DANGLING_LIMIT * len(local):
        return {"ok": False, "error": f"{len(gone)} of {len(local)} library entries have no file in {assets} "
                                      f"— that looks like the wrong asset folder, not deleted files; nothing "
                                      f"was changed"}
    out = [{"id": r["id"], "kind": r.get("kind") or "?", "label": (r.get("label") or "").strip(),
            "file": r["filename"], "placed": bool(refs and (r["id"] in refs or r["filename"] in refs))}
           for r in gone]
    return {"ok": True, "rows": out}


def garbage() -> dict:
    """Files under `assets/` that nothing points at, and catalog rows whose file is gone (shell `gc`).

    `library.delete` keeps an asset's bytes on purpose — "regenerable, and may still be referenced by a
    placed entity" — so residue accumulates by design and nothing has ever reclaimed it. The live install
    carries 436 MB of it.

    The keep-set is **rows ∪ world references**, and the union is the load-bearing part: the retention
    rule exists precisely because a placed entity can outlive its row, so rows alone would be an unsafe
    keep-set. References come from `server._referenced_asset_ids`, which walks a doc for any
    `/assets/<id>` string and is deliberately schema-agnostic, so new reference sites are covered free.

    Two rules that make it safe to run. Blobs are **global** — `assets/` is one flat store shared by
    every user, while rows are scoped — so this unions references across everyone's worlds, which makes
    it an operator action rather than a per-user one. And it is **conservative on error**: an unreadable
    document aborts the sweep rather than counting as referencing nothing, because the failure mode of
    the alternative is deleting a model that is currently placed in someone's world.

    Lives here rather than beside `library.delete` (where the plan first put it) because the keep-set
    spans the catalog AND every world on disk: `library` knows nothing of worlds or `USERS_DIR`, and this
    module is already bound to a host that has all three.

    Reports only — `sweep` is what removes anything."""
    h = _h()
    refs, scanned, err = _world_refs()
    if err:
        return {"ok": False, "error": err}
    rows = dangling(refs)
    if not rows.get("ok"):
        return rows
    # A row about to be dropped for having no file keeps nothing alive — so its sidecar is collected in
    # the same sweep rather than on the next one.
    gone = {r["id"] for r in rows["rows"]} | {r["file"] for r in rows["rows"]}
    keep = (set(h.library.all_files()) - gone if h.library else set()) | refs
    assets = Path(h.ASSET_CACHE)
    # Never consider the catalog itself. `assets/` is normally a dedicated directory, but nothing
    # enforces that — a configuration that points it at the data root would otherwise offer library.db
    # for deletion, and `gc` is the one command here that removes a file nobody named.
    db = Path(h.library.path) if h.library else None
    protected = {f"{db.name}{suf}" for suf in ("", "-wal", "-shm")} if db else set()
    present = sorted(p for p in assets.iterdir()
                     if p.is_file() and p.name not in protected and not p.name.startswith(".")) \
        if assets.is_dir() else []
    # A sidecar belongs to its blob: kept while the blob is kept, collected with it when it goes.
    kept_stems = {Path(f).stem for f in keep}
    out = []
    for f in present:
        if f.name in keep:
            continue
        if f.suffix == ".json" and f.stem in kept_stems:
            continue
        try:
            out.append({"name": f.name, "size": f.stat().st_size, "mtime": f.stat().st_mtime})
        except OSError:
            continue
    out.sort(key=lambda e: -e["size"])
    return {"ok": True, "files": out, "bytes": sum(e["size"] for e in out),
            "present": len(present), "kept": len(present) - len(out), "docs": scanned,
            "rows": rows["rows"]}


def sweep() -> dict:
    """Delete what `garbage` found — the rows with no file, then the files with no row. Re-computed here
    rather than taking a list from the caller, so a world created between the listing and the confirmation
    cannot lose its asset."""
    found = garbage()
    if not found.get("ok"):
        return found
    h = _h()
    rows_gone = 0
    for r in found.get("rows") or []:
        ok, _ = h.library.delete(r["id"])
        rows_gone += bool(ok)
    assets = Path(h.ASSET_CACHE)
    freed, gone = 0, []
    for entry in found["files"]:
        try:
            (assets / entry["name"]).unlink()
        except OSError:
            continue
        freed += entry["size"]
        gone.append(entry["name"])
    return {"ok": True, "deleted": len(gone), "bytes": freed, "rows_deleted": rows_gone}


def fields(loc: Loc) -> list[list]:
    """Ordered `[key, value]` pairs describing one entry (shell `show`)."""
    if loc.kind == "world":
        try:
            doc = _h()._session_worlds(loc.scope, loc.sid).load(loc.name).doc
        except (OSError, ValueError) as exc:
            return [["error", str(exc)]]
        env = doc.get("environment") or {}
        ents = doc.get("entities") or []
        kinds: dict = {}
        for e in ents:
            c = e.get("components") or {}
            k = ("model" if "gltf-model" in c else "image" if (c.get("material") or {}).get("src")
                 else "grid" if "grid" in c else (c.get("geometry") or {}).get("primitive") or "other")
            kinds[k] = kinds.get(k, 0) + 1
        meta = session_meta(loc.scope, loc.sid)
        wid = _h()._session_worlds(loc.scope, loc.sid).resolve(loc.name)
        return [["world", label_of(loc)], ["id", wid or "?"], ["session", loc.sid], ["scope", loc.scope],
                ["entities", str(len(ents))],
                ["by kind", ", ".join(f"{k}×{v}" for k, v in sorted(kinds.items())) or "—"],
                ["space", space_label(env.get("space"), loc.user)
                    + (f"  ({env['space']})" if env.get("space") and env["space"] != VOID else "")],
                ["sky", (env.get("sky") or {}).get("color") or "—"],
                ["rev", str(doc.get("rev", "?"))],
                ["visibility", "public" if meta.get("public", True) else "private (session)"],
                ["active", "yes" if (loc.scope == _h().active_scope and loc.sid == _h().active_sid
                                     and wid == _h().active_world) else "no"]]
    if loc.kind == "session":
        meta = session_meta(loc.scope, loc.sid)
        wl = _h()._session_worlds(loc.scope, loc.sid).list()
        return [["session", loc.sid], ["title", meta.get("title") or loc.sid], ["scope", loc.scope],
                ["turns", str(len(_h().sessions.read_transcript(loc.scope, loc.sid)))],
                ["llm", meta.get("llm") or "—"],
                ["active world", world_label(loc.scope, loc.sid, meta.get("active_world"))],
                ["worlds", f"{len(wl)}: " + (", ".join(wl) if wl else "—")],
                ["state docs", ", ".join(_h().sessions.state(loc.scope, loc.sid).list()) or "—"],
                ["visibility", "public" if meta.get("public", True) else "private"],
                ["active", "yes" if (loc.scope == _h().active_scope and loc.sid == _h().active_sid) else "no"]]
    if loc.kind == "space":
        sid = _h().spaces.resolve(loc.user, loc.name) or loc.name
        try:
            sp = _h().spaces.load(loc.user, sid)
        except (OSError, ValueError) as exc:
            return [["error", str(exc)]]
        return [["space", (sp.get("name") or "").strip() or sid], ["id", sid], ["owner", loc.user],
                ["surfaces", str(len(sp.get("surfaces") or []))],
                ["geolocation", "yes" if sp.get("geolocation") else "no"],
                ["boundary", "yes" if sp.get("boundary") else "no"],
                ["visibility", "public" if sp.get("public", True) else "private"],
                ["rooms", ", ".join(r["label"] for r in room_rows(loc.user, sid) if r["kind"] == "room") or "—"],
                ["last world", _last_world_label(sp)],
                ["active", "yes" if (loc.user == _h().active_space_owner and sid == _h().active_space) else "no"]]
    if loc.kind == "room":
        return room_fields(loc)
    if loc.kind == "asset":
        r = _h().library.get(loc.name)
        if not r:
            return [["error", f"no asset {loc.name!r}"]]
        rows = [["asset", r["id"]], ["kind", r.get("kind") or "?"], ["label", r.get("label") or "—"],
                ["query", r.get("query") or "—"], ["scope", r.get("scope") or "—"],
                ["visibility", "public" if r.get("public", 1) else "private"],
                ["tags", r.get("tags") or "—"], ["file", r.get("filename") or "—"],
                ["last used", str(r.get("last_used") or "—")]]
        return rows + _attribute_rows(r) + _link_rows(r["id"])
    if loc.kind == "statedoc":
        store = _state_store(loc.scope, loc.sid)
        try:
            data = store.read(loc.name)
        except (OSError, ValueError) as exc:
            return [["error", str(exc)]]
        rows = [["doc", loc.name], ["session", loc.sid or "— (agent-wide)"], ["scope", loc.scope]]
        if isinstance(data, dict):
            # The agent owns this schema, not us (§7.4), so the only honest rendering is the top level
            # with each value described rather than dumped — a map or an inventory can be large.
            for k, v in list(data.items())[:40]:
                rows.append([k, _describe(v)])
            if len(data) > 40:
                rows.append(["…", f"{len(data) - 40} more entries"])
        else:
            rows.append(["value", _describe(data)])
        return rows
    if loc.kind == "user":
        ags = agents(loc.user)
        nsess = sum(len(_h().sessions.list(f"{loc.user}/agents/{a}")) for a in ags)
        nw = sum(len(_h()._session_worlds(f"{loc.user}/agents/{a}", s).list())
                 for a in ags for s in _h().sessions.list(f"{loc.user}/agents/{a}"))
        return [["user", loc.user], ["agents", ", ".join(ags) or "—"], ["sessions", str(nsess)],
                ["worlds", str(nw)], ["spaces", str(len(_h().spaces.list(loc.user)))],
                ["assets", str(_h().library.count_by_user(loc.user))],
                ["active", "yes" if loc.user == active_user() else "no"]]
    if loc.kind == "agent":
        sids = _h().sessions.list(loc.scope)
        return [["agent", loc.agent], ["user", loc.user], ["scope", loc.scope],
                ["sessions", f"{len(sids)}: " + (", ".join(sids) if sids else "—")],
                ["active session", _h()._active_sid_for(loc.scope) or "—"],
                ["assets", str(len(asset_rows(loc.user, loc.agent, limit=10_000)))],
                ["active", "yes" if loc.scope == _h().active_scope else "no"]]
    return [["path", loc_path(loc)], ["kind", loc.kind]]

def _surface_label(e: dict) -> str:
    m = e.get("meta") or {}
    return f"{m.get('semantic', 'surface')} #{m.get('friendly_id', '?')}"


def room_fields(loc: Loc) -> list[list]:
    """`show <room>`: what the room is, how big, what it is made of, and where its doors go.

    Surfaces are grouped by kind, because 24 surface lines is a wall to read and the question is nearly
    always "what's in here" — the labels are kept so `style wall #100` is one glance away. Who is standing
    in it is live, so it is only known for the active space."""
    rooms, surfaces = space_rooms(loc.user, loc.name)
    rec = rooms.get(loc.room) or {}
    members = _room_members(surfaces, loc.room)
    name = room_display_name(rooms, loc.room)
    rows = [["room", name], ["id", loc.room]]
    if (rec.get("name") or "").strip():
        rows.append(["number", f"#{rec.get('n', '?')}"])
    rows += [["space", space_display(loc.user, loc.name)], ["space id", loc.name], ["owner", loc.user]]
    bd = rec.get("boundary") or {}
    size = _room_size(rec)
    rows.append(["size", size or "not measured"])
    h_ = bd.get("height")
    rows.append(["ceiling", f"{h_:.2f} m" if isinstance(h_, (int, float)) else "not measured"])
    rows.append(["floor", rec.get("floor") or "—"])
    rows.append(["surfaces", str(len(members))])
    by: dict = {}
    for e in members:
        by.setdefault((e.get("meta") or {}).get("semantic") or "surface", []).append(e)
    for sem in sorted(by):
        fids = sorted(str((e.get("meta") or {}).get("friendly_id", "?")) for e in by[sem])
        fids.sort(key=lambda f: int(f) if f.isdigit() else 0)
        rows.append([f"  {sem}", f"{len(fids)}: " + ", ".join(f"#{f}" for f in fids)])
    ways = []
    for e in members:
        m = e.get("meta") or {}
        if m.get("semantic") in ("door", "window"):
            to = m.get("leads_to")
            ways.append(f"{_surface_label(e)} → {room_display_name(rooms, to) if to else 'outside'}")
    rows.append(["doors & windows", "; ".join(sorted(ways)) or "—"])
    if _space_is_live(loc.user, loc.name):
        who = sorted(u for u, f in (getattr(_h(), "standing", {}) or {}).items() if f and f == rec.get("floor"))
        rows.append(["standing here", ", ".join(who) or "nobody"])
    else:
        rows.append(["standing here", "— (not the active space)"])
    return rows


def delete(loc: Loc) -> dict:
    au = active_user()
    if loc.kind == "user":
        if loc.user == au:
            return {"ok": False, "error": f"{loc.user!r} is the active user — switch away first"}
        nw, ns, na = _h().worlds.delete_user(loc.user), _h().spaces.delete_user(loc.user), \
            _h().library.delete_by_user(loc.user)
        return {"ok": True, "deleted": f"user {loc.user!r}: {nw} worlds, {ns} spaces, {na} assets"}

    if loc.kind == "world":
        if loc.scope == _h().active_scope and loc.sid == _h().active_sid \
                and _h()._session_worlds(loc.scope, loc.sid).resolve(loc.name) == _h().active_world:
            return {"ok": False, "error": "can't delete the active world — switch away first"}
        ok = _h()._session_worlds(loc.scope, loc.sid).delete(loc.name)
        return {"ok": ok, "deleted": f"world {loc.name!r}"} if ok else \
            {"ok": False, "error": f"no world {loc.name!r}"}
    if loc.kind == "worlds":
        names = _h()._session_worlds(loc.scope, loc.sid).list()
        if loc.scope == _h().active_scope and loc.sid == _h().active_sid and _h().active_world in names:
            return {"ok": False, "error": "the active world is here — switch away first"}
        for n in names:
            _h()._session_worlds(loc.scope, loc.sid).delete(n)
        return {"ok": True, "deleted": f"{len(names)} worlds in {loc.sid}"}

    if loc.kind == "session":
        if loc.scope == _h().active_scope and loc.sid == _h().active_sid:
            return {"ok": False, "error": "can't delete the live session — switch away first"}
        ok = _h().sessions.delete(loc.scope, loc.sid)
        return {"ok": ok, "deleted": f"session {loc.sid!r}"} if ok else \
            {"ok": False, "error": f"no session {loc.sid!r}"}
    if loc.kind == "sessions":
        sids = _h().sessions.list(loc.scope)
        if loc.scope == _h().active_scope and _h().active_sid in sids:
            return {"ok": False, "error": "the live session is here — switch away first"}
        for s in sids:
            _h().sessions.delete(loc.scope, s)
        return {"ok": True, "deleted": f"{len(sids)} sessions in {loc.agent}"}

    if loc.kind == "space":
        sid = _h().spaces.resolve(loc.user, loc.name)
        if sid is None:
            return {"ok": False, "error": f"no space {loc.name!r} for {loc.user!r}"}
        if loc.user == _h().active_space_owner and not _h()._no_space() and sid == _h().active_space:
            return {"ok": False, "error": "can't delete the active space — switch away first"}
        _h().spaces.delete(loc.user, sid)
        return {"ok": True, "deleted": f"space {loc.name!r}"}
    if loc.kind == "spaces":
        if loc.user == _h().active_space_owner and not _h()._no_space() \
                and _h().active_space in _h().spaces.list(loc.user):
            return {"ok": False, "error": "the active space is here — switch away first"}
        return {"ok": True, "deleted": f"{_h().spaces.delete_user(loc.user)} spaces for {loc.user!r}"}

    if loc.kind == "statedoc":
        p = _state_store(loc.scope, loc.sid)._path(loc.name)
        if not p.exists():
            return {"ok": False, "error": f"no state doc {loc.name!r}"}
        p.unlink()
        return {"ok": True, "deleted": f"state doc {loc.name!r} — the agent has forgotten it"}
    if loc.kind == "state":
        store = _state_store(loc.scope, loc.sid)
        docs = store.list()
        for d in docs:
            store._path(d).unlink(missing_ok=True)
        return {"ok": True, "deleted": f"{_plural(len(docs), 'state doc')} in {loc.sid or 'agent-wide state'}"}
    if loc.kind == "asset":
        rec = _h().library.get(loc.name)
        sc = (rec or {}).get("scope") or ""
        if rec is None or not (sc == loc.user or sc.startswith(f"{loc.user}/")):
            return {"ok": False, "error": f"no asset {loc.name!r} for {loc.user!r}"}
        ok, err = _h().library.delete(loc.name)
        return {"ok": ok, "deleted": f"asset {loc.name!r}"} if ok else {"ok": False, "error": err}
    if loc.kind == "assets":
        rows = asset_rows(loc.user, loc.agent, limit=10_000)
        for r in rows:
            _h().library.delete(ref_of(r))
        where = f"{loc.user}/agents/{loc.agent}" if loc.agent else loc.user
        return {"ok": True, "deleted": f"{len(rows)} assets in {where}"}

    if loc.kind == "room":
        return {"ok": False, "error": "rooms come from the scan, not from you — rename one, or rescan the "
                                      "space to change what the rooms are"}
    return {"ok": False, "error": f"can't delete a {loc.kind} — name a world, session, space or asset"}
