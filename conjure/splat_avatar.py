"""Splat avatars: a rigged Gaussian-splat person, imported as a FIGURE whose body is splats.

An avatar arrives as a folder from splat-lab / the LHM++ exporter (the layout is splat-lab's README, "The
avatar"):

    avatar.ply           rest-pose Gaussians, Inria 3DGS layout, SMPL-X space (+Y up, facing +Z, metres,
                         origin near the pelvis, feet about 1.3 m below it)
    skin.bin             per splat, 4 × uint16 joint indices then 4 × float32 weights, in .ply order
    skeleton.json        the 55 SMPL-X joints (name, parent), `zero_pose_joints` and `rest_pose`
    avatar_80k.ply + skin_80k.bin, avatar_40k.ply + skin_40k.bin    optional reduced variants

**Where avatars come from.** A local folder (`python -m conjure.splat_avatar <folder>`), or PULLED from
Avatar Studio on another machine (`--from pop-os [name ...]`). Avatar Studio serves only its finished
avatars, read-only, through an allow-list server on the tailnet: `GET /avatars.json` lists them
(`[{name, lods, real_person, ...}]`), and `GET /export/<name>/<file>` serves the import files and nothing
else. Real people's avatars (`real_person: true`) are refused unless the user passes `--real-person-ok`,
and are then always cataloged private: their consent covers private use only.

**Why a figure and not a new kind of thing.** Everything Conjure can already do to a person — pose a bone
by name, play a captured clip, retarget a clip from another rig, grab, ground on the floor — runs on a
glTF node tree with a humanoid map. So the import writes the avatar's SKELETON as a small GLB (the
SMPL-X joints in the .ply's rest pose, with a stated VRM humanoid map) and catalogs THAT as the model. The
ordinary model importer then derives what every figure gets: the humanoid map, anatomical axes, rig
signature, bounds. The client loads the GLB like any figure, and the `splat-avatar` component draws the
splats instead of a mesh, skinning each one from the joints' live transforms
(client/splat-avatar.js). The splat files ride beside it as content-addressed side files named in
`attributes.splat`.

**The bounds mesh.** A figure is a glTF with a skin AND a skinned mesh: `glb_bounds` measures a figure by
skinning its vertices, and with no mesh there is nothing to measure, so the avatar would import as a
prop of unknown size. The GLB therefore carries a skinned box around the splats (12 triangles, every
corner bound to the pelvis) plus one loose vertex at each joint, bound to that joint, so that every bone
drives some geometry (`figures.validate` rejects a map whose limbs move nothing, and without a validated
map there is no rig signature, and so no clips). `splat-avatar` hides all of it on load. It being a real SkinnedMesh matters to the
client too: its skeleton's bind inverses are the rest pose the splats are skinned from, and they cannot be
disturbed by a pose applied before the splats arrive.

**Feet on y = 0.** The .ply's origin is near the pelvis. The joints hang under a root node, `splat_root`,
lifted so the soles stand on the model's y = 0 like every other figure; the client parents the splats
to that same node, so the lift applies to both.
"""
from __future__ import annotations

import json
import math
import struct
from typing import Optional

#: The root node every joint hangs under (and the client parents the splats to).
ROOT_NODE = "splat_root"

#: Conjure's humanoid bone names (VRM 0.x spelling, which conjure.figures uses) → SMPL-X joints. The same
#: map splat-lab's scripts/conjure_clips.py retargets Conjure's clips through.
HUMANOID: dict[str, str] = {
    "hips": "pelvis", "spine": "spine1", "chest": "spine2", "upperChest": "spine3",
    "neck": "neck", "head": "head", "jaw": "jaw", "leftEye": "left_eye_smplhf", "rightEye": "right_eye_smplhf",
}
for _side in ("left", "right"):
    HUMANOID.update({
        f"{_side}Shoulder": f"{_side}_collar", f"{_side}UpperArm": f"{_side}_shoulder",
        f"{_side}LowerArm": f"{_side}_elbow", f"{_side}Hand": f"{_side}_wrist",
        f"{_side}UpperLeg": f"{_side}_hip", f"{_side}LowerLeg": f"{_side}_knee",
        f"{_side}Foot": f"{_side}_ankle", f"{_side}Toes": f"{_side}_foot",
    })
    for _finger, _smpl in (("Thumb", "thumb"), ("Index", "index"), ("Middle", "middle"), ("Ring", "ring"),
                           ("Little", "pinky")):
        for _k, _joint in enumerate(("Proximal", "Intermediate", "Distal")):
            HUMANOID[f"{_side}{_finger}{_joint}"] = f"{_side}_{_smpl}{_k + 1}"

#: Variant suffixes the exporter writes, largest first. "" is the full build.
VARIANTS = ("", "80k", "40k")


class SplatAvatarError(ValueError):
    """The folder isn't a usable splat avatar (missing file, counts that disagree, unreadable .ply)."""


# ---------------------------------------------------------------------------- .ply

def ply_header(data: bytes) -> tuple[int, list[tuple[str, str]], int]:
    """`(vertex_count, [(type, name), …], body_offset)` for a binary little-endian PLY of one element."""
    end = data.find(b"end_header\n")
    if not data.startswith(b"ply") or end < 0:
        raise SplatAvatarError("not a PLY file")
    count, props = None, []
    for line in data[:end].decode("ascii", "replace").splitlines():
        parts = line.split()
        if parts[:2] == ["format", "ascii"]:
            raise SplatAvatarError("ASCII PLY is not supported (the exporter writes binary_little_endian)")
        if parts[:2] == ["element", "vertex"]:
            count = int(parts[2])
        elif parts[:1] == ["property"] and count is not None and len(parts) == 3:
            props.append((parts[1], parts[2]))
    if count is None:
        raise SplatAvatarError("PLY has no vertex element")
    return count, props, end + len(b"end_header\n")


def ply_bounds(data: bytes, trim: float = 0.001) -> tuple[list[float], list[float]]:
    """The splat centres' box, trimmed by `trim` at each end per axis: a few stray Gaussians far from the
    body (floaters) would otherwise set a figure's height, and so its placement and grab box."""
    import numpy as np
    count, props, off = ply_header(data)
    sizes = {"float": "f4", "double": "f8", "uchar": "u1", "char": "i1", "ushort": "u2", "short": "i2",
             "uint": "u4", "int": "i4", "float32": "f4", "uint8": "u1"}
    try:
        dtype = np.dtype([(name, "<" + sizes[t]) for t, name in props])
    except KeyError as exc:
        raise SplatAvatarError(f"PLY property type {exc} not supported") from exc
    v = np.frombuffer(data, dtype=dtype, count=count, offset=off)
    lo, hi = [], []
    for axis in ("x", "y", "z"):
        col = v[axis].astype("f8")
        lo.append(round(float(np.quantile(col, trim)), 4))
        hi.append(round(float(np.quantile(col, 1 - trim)), 4))
    return lo, hi


# ---------------------------------------------------------------------------- skeleton GLB

def _aa_to_quat(v) -> list[float]:
    a = math.sqrt(sum(x * x for x in v))
    if a < 1e-12:
        return [0.0, 0.0, 0.0, 1.0]
    s = math.sin(a / 2) / a
    return [v[0] * s, v[1] * s, v[2] * s, math.cos(a / 2)]


def _mat(t, q) -> list[float]:
    """Column-major 4×4 of translation `t` and unit quaternion `q` (x, y, z, w)."""
    x, y, z, w = q
    return [1 - 2 * (y * y + z * z), 2 * (x * y + z * w), 2 * (x * z - y * w), 0.0,
            2 * (x * y - z * w), 1 - 2 * (x * x + z * z), 2 * (y * z + x * w), 0.0,
            2 * (x * z + y * w), 2 * (y * z - x * w), 1 - 2 * (x * x + y * y), 0.0,
            float(t[0]), float(t[1]), float(t[2]), 1.0]


def _mul(a: list[float], b: list[float]) -> list[float]:
    return [sum(a[k * 4 + r] * b[c * 4 + k] for k in range(4)) for c in range(4) for r in range(4)]


def _rigid_inverse(m: list[float]) -> list[float]:
    """Inverse of a rotation + translation (no scale), column-major."""
    r = [m[0], m[4], m[8], m[1], m[5], m[9], m[2], m[6], m[10]]      # transpose of the 3×3
    t = m[12:15]
    ti = [-(r[0] * t[0] + r[3] * t[1] + r[6] * t[2]),
          -(r[1] * t[0] + r[4] * t[1] + r[7] * t[2]),
          -(r[2] * t[0] + r[5] * t[1] + r[8] * t[2])]
    return [r[0], r[1], r[2], 0.0, r[3], r[4], r[5], 0.0, r[6], r[7], r[8], 0.0, ti[0], ti[1], ti[2], 1.0]


def skeleton_glb(skeleton: dict, bbox_min: list[float], bbox_max: list[float]) -> bytes:
    """The avatar's skeleton as a figure GLB: `splat_root` (lifting the soles from `bbox_min[1]` to 0) over
    the SMPL-X joints in the .ply's rest pose, a stated humanoid map, and a skinned bounds box."""
    joints = skeleton["joints"]
    zero = skeleton["zero_pose_joints"]
    rest = skeleton["rest_pose"]
    n = len(joints)
    if len(zero) != n or len(rest) != n:
        raise SplatAvatarError(f"skeleton.json: {n} joints but {len(zero)} zero-pose positions and "
                               f"{len(rest)} rest rotations")
    lift = -float(bbox_min[1])

    # Node 0 is the root, joints are 1..n in skeleton order (so skin joint k is node k + 1), the bounds
    # mesh is the last node.
    nodes: list[dict] = [{"name": ROOT_NODE, "translation": [0.0, lift, 0.0], "children": []}]
    world: list[list[float]] = []                        # each joint's rest transform in model space
    root_m = _mat([0.0, lift, 0.0], [0.0, 0.0, 0.0, 1.0])
    for i, j in enumerate(joints):
        p = j["parent"]
        off = [zero[i][k] - (zero[p][k] if p >= 0 else 0.0) for k in range(3)]
        q = _aa_to_quat(rest[i])
        nodes.append({"name": j["name"], "translation": off, "rotation": q})
        local = _mat(off, q)
        world.append(_mul(world[p] if p >= 0 else root_m, local))
        if p >= 0:
            nodes[p + 1].setdefault("children", []).append(i + 1)
        else:
            nodes[0]["children"].append(i + 1)

    # The bounds box, in model space (the lifted frame), every corner bound to the pelvis (joint 0).
    lo = [bbox_min[0], bbox_min[1] + lift, bbox_min[2]]
    hi = [bbox_max[0], bbox_max[1] + lift, bbox_max[2]]
    corners = [[lo[0] if i & 1 else hi[0], lo[1] if i & 2 else hi[1], lo[2] if i & 4 else hi[2]]
               for i in range(8)]
    # …then one vertex per joint at its rest position, bound to it alone (no triangle uses them).
    points = corners + [w[12:15] for w in world]
    count = len(points)
    pos = b"".join(struct.pack("<3f", *c) for c in points)
    jnt = struct.pack("<4H", 0, 0, 0, 0) * 8 + b"".join(struct.pack("<4H", k, 0, 0, 0) for k in range(n))
    wgt = struct.pack("<4f", 1.0, 0.0, 0.0, 0.0) * count
    plo = [min(c[k] for c in points) for k in range(3)]
    phi = [max(c[k] for c in points) for k in range(3)]
    ibm = b"".join(struct.pack("<16f", *_rigid_inverse(w)) for w in world)
    # The box's 12 triangles (corner i has bit 0 = x low, bit 1 = y low, bit 2 = z low).
    faces = [(0, 1, 3), (0, 3, 2), (4, 6, 7), (4, 7, 5), (0, 4, 5), (0, 5, 1),
             (2, 3, 7), (2, 7, 6), (0, 2, 6), (0, 6, 4), (1, 5, 7), (1, 7, 3)]
    idx = b"".join(struct.pack("<3H", *f) for f in faces)
    blob = pos + jnt + wgt + ibm + idx
    o_pos, o_jnt, o_wgt = 0, len(pos), len(pos) + len(jnt)
    o_ibm = o_wgt + len(wgt)
    o_idx = o_ibm + len(ibm)
    mesh_node = len(nodes)
    nodes.append({"name": "splat_bounds", "mesh": 0, "skin": 0})
    index = {j["name"]: i + 1 for i, j in enumerate(joints)}
    doc = {
        "asset": {"version": "2.0", "generator": "conjure.splat_avatar"},
        "scene": 0,
        "scenes": [{"nodes": [0, mesh_node]}],
        "nodes": nodes,
        "meshes": [{"name": "splat_bounds", "primitives": [{
            "attributes": {"POSITION": 0, "JOINTS_0": 1, "WEIGHTS_0": 2}, "indices": 4}]}],
        "skins": [{"name": "smplx", "joints": list(range(1, n + 1)), "inverseBindMatrices": 3,
                   "skeleton": 0}],
        "accessors": [
            {"bufferView": 0, "componentType": 5126, "count": count, "type": "VEC3", "min": plo, "max": phi},
            {"bufferView": 1, "componentType": 5123, "count": count, "type": "VEC4"},
            {"bufferView": 2, "componentType": 5126, "count": count, "type": "VEC4"},
            {"bufferView": 3, "componentType": 5126, "count": n, "type": "MAT4"},
            {"bufferView": 4, "componentType": 5123, "count": len(faces) * 3, "type": "SCALAR"},
        ],
        "bufferViews": [
            {"buffer": 0, "byteOffset": o_pos, "byteLength": len(pos)},
            {"buffer": 0, "byteOffset": o_jnt, "byteLength": len(jnt)},
            {"buffer": 0, "byteOffset": o_wgt, "byteLength": len(wgt)},
            {"buffer": 0, "byteOffset": o_ibm, "byteLength": len(ibm)},
            {"buffer": 0, "byteOffset": o_idx, "byteLength": len(idx)},
        ],
        "buffers": [{"byteLength": len(blob)}],
        "extensionsUsed": ["VRMC_vrm"],
        "extensions": {"VRMC_vrm": {"specVersion": "1.0", "humanoid": {
            "humanBones": {bone: {"node": index[name]} for bone, name in HUMANOID.items() if name in index}}}},
    }
    from .figures import write_glb
    return write_glb(doc, blob)


# ---------------------------------------------------------------------------- the folder

def plan(files: dict[str, bytes]) -> dict:
    """Check an avatar folder's files and work out what to store.

    `files` maps a filename (as in the folder) to its bytes. Returns `{"glb": bytes, "side": {name: bytes},
    "variants": {variant: {"ply": name, "skin": name, "splats": count}}, "joints": [names], "bbox_min",
    "bbox_max"}`, where `side` holds the .ply/.bin files to store beside the GLB."""
    if "skeleton.json" not in files:
        raise SplatAvatarError("no skeleton.json")
    try:
        skeleton = json.loads(files["skeleton.json"])
    except ValueError as exc:
        raise SplatAvatarError(f"skeleton.json: {exc}") from exc
    joints = [j["name"] for j in skeleton.get("joints") or []]
    if not joints:
        raise SplatAvatarError("skeleton.json has no joints")

    variants: dict[str, dict] = {}
    side: dict[str, bytes] = {}
    for v in VARIANTS:
        suffix = f"_{v}" if v else ""
        ply, skin = f"avatar{suffix}.ply", f"skin{suffix}.bin"
        if ply not in files and skin not in files:
            continue
        if ply not in files or skin not in files:
            raise SplatAvatarError(f"{ply} and {skin} come as a pair; only one is here")
        count = ply_header(files[ply])[0]
        rows = len(files[skin]) // (4 * 2 + 4 * 4)
        if rows * (4 * 2 + 4 * 4) != len(files[skin]) or rows != count:
            raise SplatAvatarError(f"{skin} has {len(files[skin])} bytes: {rows} rows for {count} splats in {ply}")
        variants[v or "full"] = {"ply": ply, "skin": skin, "splats": count}
        side[ply], side[skin] = files[ply], files[skin]
    if "full" not in variants:
        raise SplatAvatarError("no avatar.ply + skin.bin")

    bbox_min, bbox_max = ply_bounds(files["avatar.ply"])
    glb = skeleton_glb(skeleton, bbox_min, bbox_max)
    return {"glb": glb, "side": side, "variants": variants, "joints": joints,
            "bbox_min": bbox_min, "bbox_max": bbox_max}


def splat_attributes(stored: dict[str, str], p: dict) -> dict:
    """`attributes.splat` for the catalog row: each variant's stored asset ids (`stored` maps a folder
    filename to its asset id), the joint order skin.bin's indices refer to, and the root node name."""
    return {
        "format": "smplx-lbs",
        "root": ROOT_NODE,
        "joints": p["joints"],
        "variants": {v: {"ply": stored[d["ply"]], "skin": stored[d["skin"]], "splats": d["splats"]}
                     for v, d in p["variants"].items()},
    }


def wanted_files(names: list[str]) -> list[str]:
    """Which of a folder's filenames the import reads (everything else — clips, meshes, verify renders —
    stays behind)."""
    keep = {"skeleton.json"}
    for v in VARIANTS:
        suffix = f"_{v}" if v else ""
        keep |= {f"avatar{suffix}.ply", f"skin{suffix}.bin"}
    return [n for n in names if n in keep]


#: Named Avatar Studio servers for `--from`; a full URL works too. `CONJURE_AVATAR_STUDIO_URL` overrides.
STUDIO_SOURCES = {"pop-os": "https://pop-os.tailff2ea7.ts.net:8443"}


def studio_url(source: str) -> str:
    """The base URL for a `--from` value: an http(s) URL as given, else a name in STUDIO_SOURCES (the env
    var `CONJURE_AVATAR_STUDIO_URL` wins over the table, for a server that moved)."""
    import os

    if source.startswith(("http://", "https://")):
        return source.rstrip("/")
    env = os.environ.get("CONJURE_AVATAR_STUDIO_URL")
    if env:
        return env.rstrip("/")
    if source not in STUDIO_SOURCES:
        raise SplatAvatarError(f"unknown source {source!r}; known: {', '.join(STUDIO_SOURCES)} (or give a URL)")
    return STUDIO_SOURCES[source]


def studio_files(entry: dict) -> list[str]:
    """The files to fetch for one avatars.json entry. The server's own `files` allow-list wins, narrowed
    to what the import reads (`wanted_files`); without one, the skeleton plus a .ply and skin per listed
    LOD (`lods` holds suffixes: "" is the full set, "_80k" / "80k" a reduced one). LODs the import does
    not know (e.g. "_160k") are skipped."""
    if entry.get("files"):
        return wanted_files(list(entry["files"]))
    names = ["skeleton.json"]
    for lod in entry.get("lods") or [""]:
        v = str(lod).lstrip("_")
        if v not in VARIANTS:
            continue
        suffix = f"_{v}" if v else ""
        names += [f"avatar{suffix}.ply", f"skin{suffix}.bin"]
    return names


def pull_refusal(entry: dict, real_person_ok: bool) -> Optional[str]:
    """Why an entry may not be pulled, or None. A real person's avatar needs the explicit flag."""
    if entry.get("stage"):
        return "is a build stage, not a finished avatar"
    if entry.get("real_person") and not real_person_ok:
        return "is a real person's avatar: pass --real-person-ok (it is then imported private)"
    return None


def pull(entry: dict, fetch) -> dict[str, bytes]:
    """Fetch one avatar's files with `fetch(relative_path) -> bytes` (injected, so tests need no network)."""
    name = entry["name"]
    return {n: fetch(f"export/{name}/{n}") for n in studio_files(entry)}


def describe(p: dict) -> str:
    """One line for the CLI: splat counts and height."""
    h = p["bbox_max"][1] - p["bbox_min"][1]
    counts = ", ".join(f"{v} {d['splats']:,}" for v, d in p["variants"].items())
    return f"{h:.2f} m tall; splats: {counts}"


def main(argv: Optional[list[str]] = None) -> int:
    """`python -m conjure.splat_avatar <folder> --label "…"`: send one avatar folder to the world server's
    /library/import_splat_avatar. `--from pop-os` lists Avatar Studio's finished avatars; `--from pop-os
    NAME …` pulls and imports those. The server builds the figure, stores the splats and catalogs it."""
    import argparse
    import base64
    import sys
    from pathlib import Path

    import httpx

    from .config import DEFAULT_USER, get_settings, scope_for

    ap = argparse.ArgumentParser(prog="python -m conjure.splat_avatar",
                                 description="Import a splat avatar (avatar.ply, skin.bin, skeleton.json) into "
                                             "the library as a figure, from a folder or from Avatar Studio.")
    ap.add_argument("targets", nargs="*",
                    help="a folder (e.g. splat-lab/public/models/dress), or with --from the avatar names")
    ap.add_argument("--from", dest="source", help="pull from Avatar Studio: a name (pop-os) or a URL; "
                                                  "with no names, list what it has")
    ap.add_argument("--label", help="catalog name (default: the folder or avatar name)")
    ap.add_argument("--notes", help="notes to record")
    ap.add_argument("--creator", help="creator to record")
    ap.add_argument("--private", action="store_true",
                    help="catalog it private to the owning agent's scope (public=0)")
    ap.add_argument("--real-person-ok", action="store_true",
                    help="allow pulling an avatar of a real person; it is always imported private")
    ap.add_argument("--real-person", action="store_true",
                    help="a local folder that is a real person's avatar: imported private, never publishable")
    ap.add_argument("--user", default=DEFAULT_USER, help="owning user (asset scope)")
    ap.add_argument("--agent", default="builder", help="owning agent (asset scope)")
    ap.add_argument("--dry-run", action="store_true", help="check the files and report; write nothing")
    a = ap.parse_args(argv)

    s = get_settings()
    headers = {"X-Conjure-User": a.user, "X-Conjure-Scope": scope_for(a.user, a.agent)}

    def send(name: str, files: dict[str, bytes], private: bool, real_person: bool = False) -> bool:
        try:
            p = plan(files)
        except SplatAvatarError as exc:
            print(f"{name}: {exc}", file=sys.stderr)
            return False
        print(f"{name}: {describe(p)}{' (private)' if private else ''}", file=sys.stderr)
        if a.dry_run:
            return True
        body = {"label": a.label or name, "notes": a.notes, "creator": a.creator, "public": not private,
                "real_person": real_person, "files": {n: base64.b64encode(b).decode() for n, b in files.items()}}
        try:
            r = httpx.post(f"{s.world_url}/library/import_splat_avatar", json=body, headers=headers,
                           timeout=300.0)
            r.raise_for_status()
            out = r.json()
        except httpx.HTTPError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return False
        if not out.get("ok"):
            print(f"error: {out.get('error')}", file=sys.stderr)
            return False
        print(f"  ✓ {name} → {out['id']}")
        return True

    if not a.source:
        if len(a.targets) != 1:
            ap.error("give one folder, or --from SOURCE [names]")
        folder = Path(a.targets[0]).expanduser()
        if not folder.is_dir():
            print(f"not a folder: {folder}", file=sys.stderr)
            return 1
        names = wanted_files(sorted(p.name for p in folder.iterdir() if p.is_file()))
        return 0 if send(folder.name, {n: (folder / n).read_bytes() for n in names},
                         a.private or a.real_person, a.real_person) else 1

    try:
        base = studio_url(a.source)
    except SplatAvatarError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    if a.label and len(a.targets) > 1:
        ap.error("--label names one avatar; pull them one at a time to label each")
    with httpx.Client(base_url=base, timeout=300.0) as http:
        try:
            r = http.get("/avatars.json")
            r.raise_for_status()
            listing = [e for e in r.json() if not e.get("stage")]
        except (httpx.HTTPError, ValueError) as exc:
            print(f"cannot list {base}: {exc}", file=sys.stderr)
            return 1
        if not a.targets:
            for e in listing:
                lods = ", ".join(str(x).lstrip("_") or "full" for x in e.get("lods") or [""])
                flag = "  real person: private only" if e.get("real_person") else ""
                print(f"{e['name']:<20} {lods}{flag}")
            return 0
        by_name = {e["name"]: e for e in listing}
        ok = True
        for name in a.targets:
            entry = by_name.get(name)
            if entry is None:
                print(f"{name}: not among {base}'s finished avatars", file=sys.stderr)
                ok = False
                continue
            why = pull_refusal(entry, a.real_person_ok)
            if why:
                print(f"{name}: {why}", file=sys.stderr)
                ok = False
                continue

            def fetch(path: str) -> bytes:
                resp = http.get(f"/{path}")
                resp.raise_for_status()
                return resp.content

            try:
                files = pull(entry, fetch)
            except httpx.HTTPError as exc:
                print(f"{name}: download failed: {exc}", file=sys.stderr)
                ok = False
                continue
            real = bool(entry.get("real_person"))
            ok = send(name, files, a.private or real, real) and ok
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
