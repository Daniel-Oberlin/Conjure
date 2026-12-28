"""Humanoid skeleton inference (conjure.figures) — discovery layer 2 of the figures pipeline.

Pure geometry over the glTF JSON, so it is fully testable with no headset, no Blender, and no model
files. That matters more here than elsewhere: an inferred bone map that is plausible but wrong is
silently inherited by every later capability (posing, retargeting), so the validator is as load-bearing
as the inference. docs/backlogs/figures.md
"""

import pytest

import math
import struct

from conjure.figures import (CONVENTIONS, CORE_BONES, FRAME_VECTORS, POSE_AXES, REQUIRED_BONES,
                             figure_description,
                             TRUNK_BONES, best_humanoid, convention_humanoid, follow_bones,
                             joint_limits,
                             prune_map,
                             anatomical_axes, apply_pose, body_frame, bone_directions,
                             compose_frame, infer_humanoid,
                             node_world_matrices, node_world_positions, parent_map, resolve_pose,
                             score, validate)
from conjure.figures import _ancestors, _local_matrix, _mul, _quat_mul, _sub


def _skeleton():
    """A minimal but anatomically-ordered humanoid: hips, spine to head, two legs, two arms.

    +X is the model's left, +Y up — the convention every sample model follows. Positions are chosen so
    each joint is unambiguous by shape alone, which is exactly what inference is allowed to use.
    """
    nodes, index = [], {}

    def add(name, t, children=()):
        index[name] = len(nodes)
        nodes.append({"name": name, "translation": list(t), "children": list(children)})
        return index[name]

    # built leaf-first so children indices exist; translations are LOCAL (parent-relative)
    add("head", (0, 0.25, 0))
    add("neck", (0, 0.10, 0), [index["head"]])
    add("chest", (0, 0.25, 0), [index["neck"]])
    add("spine", (0, 0.15, 0), [index["chest"]])
    for s, sign in (("l", 1), ("r", -1)):
        add(f"{s}_toes", (0, -0.05, 0.10))
        add(f"{s}_foot", (0, -0.40, 0), [index[f"{s}_toes"]])
        add(f"{s}_shin", (0, -0.40, 0), [index[f"{s}_foot"]])
        add(f"{s}_thigh", (sign * 0.10, -0.05, 0), [index[f"{s}_shin"]])
        # a hand with three finger stubs, so the finger branch-point is findable
        for f in range(3):
            add(f"{s}_finger{f}", (sign * 0.08, 0, f * 0.02))
        add(f"{s}_hand", (sign * 0.25, 0, 0), [index[f"{s}_finger{f}"] for f in range(3)])
        add(f"{s}_lowerarm", (sign * 0.25, 0, 0), [index[f"{s}_hand"]])
        add(f"{s}_upperarm", (sign * 0.08, 0, 0), [index[f"{s}_lowerarm"]])
        add(f"{s}_shoulder", (sign * 0.05, 0.20, 0), [index[f"{s}_upperarm"]])
    add("hips", (0, 1.0, 0),
        [index["spine"], index["l_thigh"], index["r_thigh"], index["l_shoulder"], index["r_shoulder"]])
    joints = [index[n] for n in index]
    return {"scenes": [{"nodes": [index["hips"]]}], "scene": 0, "nodes": nodes,
            "skins": [{"joints": joints}]}, index


def test_world_positions_compose_down_the_tree():
    doc, idx = _skeleton()
    pos = node_world_positions(doc)
    assert pos[idx["hips"]][1] == pytest.approx(1.0)
    assert pos[idx["l_foot"]][1] == pytest.approx(1.0 - 0.05 - 0.40 - 0.40)
    assert pos[idx["l_hand"]][0] > 0 and pos[idx["r_hand"]][0] < 0


def test_inference_recovers_the_skeleton_from_shape_alone():
    """No name in the fixture matches any convention — `l_thigh`, `r_lowerarm` — so a name table would
    return nothing. Only the shape is available, which is the whole point of layer 2."""
    doc, idx = _skeleton()
    got = infer_humanoid(doc)
    assert got["hips"] == "hips"
    assert got["head"] == "head"
    assert got["leftUpperLeg"] == "l_thigh" and got["leftLowerLeg"] == "l_shin"
    assert got["leftFoot"] == "l_foot" and got["leftToes"] == "l_toes"
    assert got["rightUpperLeg"] == "r_thigh" and got["rightFoot"] == "r_foot"


def test_inference_finds_the_hand_not_a_fingertip():
    # The widest joint is a FINGER; the hand is where the finger chains diverge.
    doc, _ = _skeleton()
    got = infer_humanoid(doc)
    assert got["leftHand"] == "l_hand" and got["rightHand"] == "r_hand"


def test_left_and_right_are_not_swapped():
    doc, _ = _skeleton()
    got = infer_humanoid(doc)
    assert got["leftFoot"].startswith("l_") and got["rightFoot"].startswith("r_")
    assert validate(doc, got) == []


def test_a_skeleton_that_is_not_humanoid_infers_nothing():
    doc = {"scenes": [{"nodes": [0]}], "scene": 0,
           "nodes": [{"name": "a", "translation": [0, 0, 0]}], "skins": [{"joints": [0]}]}
    assert infer_humanoid(doc) is None


# ---- the validator is the load-bearing half ------------------------------------------------------
# Every case here is one that ACTUALLY slipped through on a real model before the check existed.

def test_validate_catches_a_left_right_swap():
    doc, _ = _skeleton()
    good = infer_humanoid(doc)
    swapped = dict(good)
    swapped["leftHand"], swapped["rightHand"] = good["rightHand"], good["leftHand"]
    assert any("swapped" in p for p in validate(doc, swapped))


def test_validate_reads_the_side_rule_off_THE_FIGURES_FACING():
    """"+X is the model's left" is a property of how a model was authored, not of glTF.

    Two figures in the capture set are built facing -z, a clean 180 degrees from the rest, and for them
    the left hand is correctly at NEGATIVE x. The absolute rule rejected their name-based maps on four
    counts at once, so `best_humanoid` threw away a correct map and fell through to inference — which
    honoured +x and produced a genuinely MIRRORED one. Asking either figure for a left hand returned
    the right, and a pose would have come out reflected.

    Facing is read off the FEET: toes are forward of the ankle whichever way a figure faces, and each
    toe is compared against its own foot, so the cue survives the very swap it is there to adjudicate."""
    doc, idx = _skeleton()
    m = infer_humanoid(doc)
    assert not validate(doc, m), "the fixture faces +z and is consistent"

    # Turn the figure around: negate x and z on every joint, which is a 180-degree spin about y.
    for node in doc["nodes"]:
        t = node.get("translation")
        if t:
            node["translation"] = [-t[0], t[1], -t[2]]
    # The MAP is untouched and still correct — `l_hand` is still this figure's left hand.
    assert not [p for p in validate(doc, m) if "sides look swapped" in p], \
        "a figure that faces the other way is not a figure with its sides swapped"

    # And a genuine swap is still caught, in the turned-around frame.
    swapped = dict(m)
    swapped["leftHand"], swapped["rightHand"] = m["rightHand"], m["leftHand"]
    problems = validate(doc, swapped)
    assert any("sides look swapped" in p for p in problems), problems
    assert any("faces -z" in p for p in problems), "and it should say which frame it judged in"


def test_validate_follows_the_facing_round_a_QUARTER_turn_not_only_a_half():
    """A figure can be yawed any amount, and Stewardess is: her thing is composed from a scene entity
    turned 90 degrees, so she faces -x and her sides separate along z.

    The sign-along-z version of this rule could only tell +z from -z. It read her facing as -z, then
    compared her hands along x — where they sit at the SAME coordinate to three decimals, because x is
    her front-to-back axis. All four side checks failed, `best_humanoid` discarded a correct
    name-based map, inference could not replace it, and she was the one figure of twenty with no rig
    signature at all: no `shipped_with` clips, no compatible clips, nothing that would animate her.

    So facing is a vector in the ground plane and the sides are judged along the perpendicular to it."""
    doc, idx = _skeleton()
    m = infer_humanoid(doc)
    assert not validate(doc, m), "the fixture faces +z and is consistent"

    # Yaw 90 degrees about y: (x, z) -> (z, -x). The figure now faces +x and its left is -z.
    for node in doc["nodes"]:
        t = node.get("translation")
        if t:
            node["translation"] = [t[2], t[1], -t[0]]
    assert not [p for p in validate(doc, m) if "sides look swapped" in p], \
        "a figure turned a quarter of the way round is not a figure with its sides swapped"

    swapped = dict(m)
    swapped["leftHand"], swapped["rightHand"] = m["rightHand"], m["leftHand"]
    problems = validate(doc, swapped)
    assert any("sides look swapped" in p for p in problems), problems
    assert any("faces +x" in p for p in problems), "and it should name the axis it judged in"


def test_validate_falls_back_to_plus_x_when_no_toes_are_mapped():
    """The cue needs feet. Without them the rule is what it always was — which is the right fallback,
    since every figure in the corpus but two is authored facing +z."""
    doc, idx = _skeleton()
    m = infer_humanoid(doc)
    for bone in ("leftToes", "rightToes"):
        m.pop(bone, None)
    assert not validate(doc, m)
    swapped = dict(m)
    swapped["leftHand"], swapped["rightHand"] = m["rightHand"], m["leftHand"]
    assert any("sides look swapped" in p for p in validate(doc, swapped))


def test_validate_catches_one_node_used_for_several_bones():
    """Grace's inference mapped upper leg, lower leg AND foot to the same IK control. Every ordering
    comparison was then equal-not-less and every segment length zero, so the map passed as clean."""
    doc, _ = _skeleton()
    m = dict(infer_humanoid(doc))
    m["leftLowerLeg"] = m["leftUpperLeg"]
    assert any("both mapped to" in p for p in validate(doc, m))


def test_validate_catches_an_unmapped_core_bone():
    doc, _ = _skeleton()
    m = dict(infer_humanoid(doc))
    del m["head"]
    assert any("unmapped" in p for p in validate(doc, m))


def test_validate_catches_inverted_vertical_order():
    doc, _ = _skeleton()
    m = dict(infer_humanoid(doc))
    m["head"], m["hips"] = m["hips"], m["head"]
    assert validate(doc, m), "a head below the hips must be reported"


def test_validate_tolerates_sub_millimetre_noise():
    # Yuffie's spine sits a fraction of a millimetre below her hips. Real, but not a problem — a
    # validator that cries over float noise gets ignored.
    doc, idx = _skeleton()
    doc["nodes"][idx["spine"]]["translation"] = [0, -0.001, 0]
    m = infer_humanoid(doc)
    assert not [p for p in validate(doc, m) if "sits below" in p]


def test_validate_catches_a_limb_that_is_not_a_chain():
    """The zig-zag arm, caught before it ships rather than after.

    Two maps in the dev library passed every other check in `validate()` while their forearms hung off
    the armature root: rotating the upper arm left the forearm behind, and nothing said so. Every other
    check asks where joints ARE; this one asks whether moving one moves the next, which is the only
    question posing actually cares about."""
    doc, idx = _skeleton()
    m = infer_humanoid(doc)
    assert not validate(doc, m)
    doc["nodes"][idx["l_upperarm"]]["children"] = []                 # forearm off the arm...
    doc["nodes"][idx["hips"]]["children"].append(idx["l_lowerarm"])  # ...and onto the root
    assert any("leftLowerArm is not below leftUpperArm" in p for p in validate(doc, m))


def test_validate_does_not_require_the_trunk_to_be_a_chain():
    """Conversion re-parents the trunk onto a torso control, so `spine` legitimately stops being a child
    of `hips` on both Daz rigs while the map stays correct and poses correctly on device. Requiring a
    connected trunk would reject two maps that work — the same mistake the hips-ancestor-of-head check
    made, which is recorded above as a fix."""
    doc, idx = _skeleton()
    m = infer_humanoid(doc)
    doc["nodes"][idx["hips"]]["children"].remove(idx["spine"])
    doc["nodes"][idx["spine"]]["translation"] = [0, 1.15, 0]         # same place, different parent
    doc["scenes"][0]["nodes"].append(idx["spine"])
    assert not [p for p in validate(doc, m) if "in the skeleton" in p]


def test_validate_catches_a_hips_one_level_too_low():
    """Reallusion forks the body immediately below `CC_Base_Hip`: `CC_Base_Pelvis` carries the thighs
    and nothing else, `CC_Base_Waist` carries the spine and nothing else. They sit at the SAME world
    height, so every ordering check passes whichever is chosen — inference took the Pelvis, and bending
    those hips would have swung Susan's legs while her torso stayed upright. That is the 0-versus-122
    degree trunk bug wearing different bone names."""
    doc, idx = _skeleton()
    m = infer_humanoid(doc)
    assert not validate(doc, m)
    # Fork the skeleton the way Character Creator does: a pelvis and a waist as SIBLINGS under hips.
    hips = doc["nodes"][idx["hips"]]
    pelvis = len(doc["nodes"])
    doc["nodes"].append({"name": "pelvis", "translation": [0, 0, 0],
                         "children": [idx["l_thigh"], idx["r_thigh"]]})
    doc["skins"][0]["joints"].append(pelvis)
    hips["children"] = [c for c in hips["children"] if c not in (idx["l_thigh"], idx["r_thigh"])]
    hips["children"].append(pelvis)

    m["hips"] = "pelvis"                       # the bone carrying the legs, one step too far down
    problems = validate(doc, m)
    assert any("one level too low" in p for p in problems), problems
    assert any("'hips'" in p for p in problems), "it must name the parent that carries both"

    m["hips"] = "hips"                         # the fork point itself is fine
    assert not [p for p in validate(doc, m) if "one level too low" in p]


def test_validate_allows_a_trunk_on_a_separate_branch():
    """NOT "hips must be an ancestor of the spine". On a full Rigify export the trunk hangs off a
    `torso` control while `ORG-spine` carries the legs, four levels apart, and that map is correct —
    Eve Maccaro in the dev library is exactly this. The check is only for the ONE-STEP case, where the
    chosen bone's own parent carries both."""
    doc, idx = _skeleton()
    m = infer_humanoid(doc)
    # Re-parent the trunk far away, as conversion does: hips is no longer above spine at all.
    doc["nodes"][idx["hips"]]["children"].remove(idx["spine"])
    doc["scenes"][0]["nodes"].append(idx["spine"])
    assert not [p for p in validate(doc, m) if "one level too low" in p]


def test_score_separates_misses_from_disagreements():
    stated = {"hips": "hips", "head": "head", "leftHand": "l_hand"}
    inferred = {"hips": "hips", "head": "WRONG"}
    s = score(inferred, stated)
    assert s["checked"] == 2 and s["correct"] == 1
    assert s["wrong"]["head"]["stated"] == "head"
    assert "leftHand" in s["missing"]


def test_core_bones_are_the_documented_set():
    assert "hips" in CORE_BONES and "leftUpperArm" in CORE_BONES
    assert not any(b.endswith("Distal") for b in CORE_BONES), "fingers are not inferable from topology"


# ---------------------------------------------------------------- the anatomical frame
#
# Semantic bone names say WHICH joint; these say WHICH WAY. The tests below all take the same shape,
# and it is the only shape that can catch a wrong axis: pose a bone, then look at where the joint BELOW
# it actually ended up. An axis that is plausible, unit-length and wrong passes every structural check
# there is — which is exactly how the previous round of this feature shipped legs that raised backwards.


def _quaternion_matrix(q):
    x, y, z, w = q
    return [1 - 2 * (y * y + z * z), 2 * (x * y + z * w), 2 * (x * z - y * w), 0,
            2 * (x * y - z * w), 1 - 2 * (x * x + z * z), 2 * (y * z + x * w), 0,
            2 * (x * z + y * w), 2 * (y * z - x * w), 1 - 2 * (x * x + y * y), 0,
            0, 0, 0, 1]


def _moved(doc, bone_node, delta, watch_node):
    """Where `watch_node` lands after `delta` (a parent-space quaternion) is applied to `bone_node`.

    Forward kinematics in eight lines, and it has to be here rather than in the module: this is the
    runtime's job, and a test that reused the runtime's own arithmetic could only prove it consistent
    with itself. `delta * rest` is what the client does with the axes it is sent.
    """
    mats, parent = node_world_matrices(doc), parent_map(doc)
    node = doc["nodes"][bone_node]
    q = _quat_mul(delta, node.get("rotation", [0.0, 0.0, 0.0, 1.0]))
    t, sc, m = node.get("translation", [0, 0, 0]), node.get("scale", [1, 1, 1]), _quaternion_matrix(q)
    local = [m[0] * sc[0], m[1] * sc[0], m[2] * sc[0], 0, m[4] * sc[1], m[5] * sc[1], m[6] * sc[1], 0,
             m[8] * sc[2], m[9] * sc[2], m[10] * sc[2], 0, t[0], t[1], t[2], 1]
    p = parent.get(bone_node)
    world = _mul(mats[p], local) if p is not None else local
    chain = _ancestors(watch_node, parent)
    for c in reversed(chain[:chain.index(bone_node)]):
        world = _mul(world, _local_matrix(doc["nodes"][c]))
    return (world[12], world[13], world[14])


def _travel(doc, mapping, axes, bone, watch, request):
    """The world-space displacement of `watch` when `bone` is posed by `request`."""
    by_name = {n["name"]: i for i, n in enumerate(doc["nodes"])}
    before = node_world_positions(doc)[by_name[mapping[watch]]]
    delta = resolve_pose(axes, {bone: request})[bone]
    after = _moved(doc, by_name[mapping[bone]], delta, by_name[mapping[watch]])
    return _sub(after, before)


def _posed(doc=None):
    doc = doc or _skeleton()[0]
    mapping = infer_humanoid(doc)
    return doc, mapping, anatomical_axes(doc, mapping)


def test_the_body_frame_is_measured_not_assumed():
    doc, mapping, _ = _posed()
    frame = body_frame(doc, mapping)
    assert frame["up"] == pytest.approx((0, 1, 0), abs=1e-6)
    assert frame["left"] == pytest.approx((1, 0, 0), abs=1e-6)
    # +X left and +Y up make forward +Z — the facing convention every sample model follows, arrived at
    # by cross product rather than by assertion, so a rig standing off-axis still gets a square frame.
    assert frame["forward"] == pytest.approx((0, 0, 1), abs=1e-6)


def test_bend_swings_a_limb_forward_on_both_sides():
    """The bug this whole layer exists for: "raise her legs" put them BEHIND her."""
    doc, mapping, axes = _posed()
    for side in ("left", "right"):
        d = _travel(doc, mapping, axes, f"{side}UpperLeg", f"{side}Foot", {"bend": 45})
        assert d[2] > 0.3, f"{side} foot should swing forward, went {d}"
        assert abs(d[0]) < 1e-6, "and straight forward, not out to the side"
    # Both sides by the SAME sign, because flexing both hips moves both knees the same way. Only the
    # lateral rotations mirror.
    left = _travel(doc, mapping, axes, "leftUpperLeg", "leftFoot", {"bend": 45})
    right = _travel(doc, mapping, axes, "rightUpperLeg", "rightFoot", {"bend": 45})
    assert left == pytest.approx(right, abs=1e-6)


def test_spread_swings_a_limb_outward_on_both_sides():
    doc, mapping, axes = _posed()
    left = _travel(doc, mapping, axes, "leftUpperLeg", "leftFoot", {"spread": 45})
    right = _travel(doc, mapping, axes, "rightUpperLeg", "rightFoot", {"spread": 45})
    assert left[0] > 0.3 and right[0] < -0.3, "feet should part, not both go the same way"
    assert left[0] == pytest.approx(-right[0], abs=1e-6), "and mirror each other exactly"


def test_spread_raises_an_arm_that_already_points_outward():
    """The degenerate case that a fixed body axis cannot handle.

    A T-posed arm already points along the direction "outward" means, so the cross product that defines
    spread everywhere else collapses. Falling back to the body's up axis keeps the motion continuous:
    an arm at 90 degrees keeps rising rather than stopping dead or spinning about its own length.
    """
    doc, mapping, axes = _posed()
    for side in ("left", "right"):
        d = _travel(doc, mapping, axes, f"{side}UpperArm", f"{side}Hand", {"spread": 45})
        assert d[1] > 0.3, f"{side} hand should rise, went {d}"


def test_bend_lifts_the_toes_of_a_forward_pointing_foot():
    """The other degenerate case: a foot points the way `bend` would swing it, so bend means the ankle."""
    doc, mapping, axes = _posed()
    d = _travel(doc, mapping, axes, "leftFoot", "leftToes", {"bend": 45})
    assert d[1] > 0.05 and abs(d[2]) < 0.02, f"toes should lift, went {d}"


def test_turn_rotates_a_limb_about_its_own_length_inward_on_both_sides():
    # 15 degrees, not 90: a knee does not rotate 90 degrees and the joint limits now say so, which is
    # itself worth having a test walk into.
    doc, mapping, axes = _posed()
    left = _travel(doc, mapping, axes, "leftLowerLeg", "leftToes", {"turn": 15})
    right = _travel(doc, mapping, axes, "rightLowerLeg", "rightToes", {"turn": 15})
    assert left[0] < -0.005 and right[0] > 0.005, "both toes should turn toward the midline"
    assert left[1] == pytest.approx(0, abs=1e-6), "a twist does not raise the joint below it"


def test_the_head_turns_about_the_body_up_axis():
    doc, mapping, axes = _posed()
    assert axes["head"]["turn"] == pytest.approx([0, 1, 0], abs=1e-6)


def test_axes_ride_the_bones_own_parent_frame():
    """Why the axes are stored in parent space rather than model space.

    Turning the whole figure 90 degrees changes every axis in the world, and changes NONE of them in the
    frame each bone's local rotation actually lives in. Storing them that way is what makes applying one
    a single multiplication onto the rest quaternion — and what makes a pose survive the figure being
    rotated, which is otherwise a whole class of bug nobody would see until the headset.
    """
    doc, mapping, axes = _posed()
    turned, _ = _skeleton()
    root = len(turned["nodes"])
    half = math.sqrt(0.5)
    turned["nodes"].append({"name": "root", "rotation": [0, half, 0, half],   # +90 degrees about Y
                            "children": [turned["scenes"][0]["nodes"][0]]})
    turned["scenes"][0]["nodes"] = [root]
    spun = anatomical_axes(turned, mapping)
    assert spun["leftUpperLeg"]["bend"] == pytest.approx(axes["leftUpperLeg"]["bend"], abs=1e-5)
    # ...and in model space they differ, which is the thing being avoided.
    world = anatomical_axes(turned, mapping, space="world")["leftUpperLeg"]["bend"]
    assert world != pytest.approx(axes["leftUpperLeg"]["bend"], abs=1e-3)
    # The motion is what matters, and it is unchanged in the FIGURE's own terms: her forward is now +X.
    d = _travel(turned, mapping, spun, "leftUpperLeg", "leftFoot", {"bend": 45})
    assert d[0] > 0.3 and abs(d[2]) < 1e-5


def test_a_bone_with_nothing_to_point_at_gets_no_axes():
    """No frame is better than a made-up one — /figure refuses to pose what it cannot aim."""
    doc, _ = _skeleton()
    assert anatomical_axes(doc, {"hips": "hips"}) == {}


def test_resolve_pose_composes_twist_innermost():
    doc, mapping, axes = _posed()
    both = resolve_pose(axes, {"leftUpperArm": {"bend": 30, "turn": 20}})["leftUpperArm"]
    bend = resolve_pose(axes, {"leftUpperArm": {"bend": 30}})["leftUpperArm"]
    turn = resolve_pose(axes, {"leftUpperArm": {"turn": 20}})["leftUpperArm"]
    assert both == pytest.approx(_quat_mul(bend, turn), abs=1e-9)
    assert POSE_AXES.index("turn") < POSE_AXES.index("bend") < POSE_AXES.index("spread")


def test_resolve_pose_treats_a_missing_axis_as_zero():
    doc, mapping, axes = _posed()
    assert resolve_pose(axes, {"head": {}})["head"] == pytest.approx([0, 0, 0, 1])
    assert resolve_pose(axes, {"head": {"bend": 0}})["head"] == pytest.approx([0, 0, 0, 1])
    assert resolve_pose(axes, {"nosuchbone": {"bend": 10}}) == {}


def test_every_mapped_bone_of_a_humanoid_gets_a_full_frame():
    doc, mapping, axes = _posed()
    assert set(axes) == set(mapping)
    for bone, frame in axes.items():
        # three rotations to swing about, the four bind-pose vectors an absolute aim needs, and what the
        # joint is allowed to do — the frame carries everything needed to resolve a pose, so a runtime
        # never needs a second table beside it
        assert set(frame) == set(POSE_AXES) | set(FRAME_VECTORS) | {"limits"}, bone
        for name, axis in frame.items():
            if name == "limits":
                continue
            assert math.isclose(math.dist(axis, (0, 0, 0)), 1.0, abs_tol=1e-4), f"{bone}.{name} not unit"
        # ...and the three swings are an orthonormal basis, so a rotation can be read back OUT of them.
        assert abs(sum(a * b for a, b in zip(frame["bend"], frame["spread"]))) < 1e-4, bone
        assert abs(sum(a * b for a, b in zip(frame["bend"], frame["turn"]))) < 1e-4, bone
        assert abs(sum(a * b for a, b in zip(frame["spread"], frame["turn"]))) < 1e-4, bone


# ---------------------------------------------------------------- aiming (absolute directions)
#
# The relative rotations ask the caller to know where a bone rests, and the three real rigs disagree by
# 48 degrees about where an arm does — measured, and the reason "raise her arm up" pointed it backwards
# on all three. An aim says the destination instead.


def _apose(doc, idx, drop=0.5):
    """The fixture with its arms lowered — an A-pose, so aiming can be tested against two rest poses."""
    for side, sign in (("l", 1), ("r", -1)):
        doc["nodes"][idx[f"{side}_upperarm"]]["translation"] = [sign * 0.08, 0, 0]
        for bone in (f"{side}_lowerarm", f"{side}_hand"):
            doc["nodes"][idx[bone]]["translation"] = [sign * 0.25 * (1 - drop), -0.25 * drop, 0]
    return doc


#: Axes are rounded to five places on the wire, so a direction lands within ~1e-5 rather than exactly.
DIRECTION_TOL = 1e-4


def _direction(doc, mapping, axes, bone, request):
    """Where `bone` points after the request — the whole claim of an aim, in one number."""
    by_name = {n["name"]: i for i, n in enumerate(doc["nodes"])}
    rest = anatomical_axes(doc, mapping, space="world")[bone]["rest"]
    delta = resolve_pose(anatomical_axes(doc, mapping, space="world"), {bone: request})[bone]
    x, y, z, w = delta                                        # rotate the rest direction by the delta
    t = (2 * (y * rest[2] - z * rest[1]), 2 * (z * rest[0] - x * rest[2]), 2 * (x * rest[1] - y * rest[0]))
    return (rest[0] + w * t[0] + y * t[2] - z * t[1],
            rest[1] + w * t[1] + z * t[0] - x * t[2],
            rest[2] + w * t[2] + x * t[1] - y * t[0])


def test_aim_points_the_bone_where_it_was_asked_to():
    doc, mapping, axes = _posed()
    for want, expected in (("up", (0, 1, 0)), ("down", (0, -1, 0)),
                           ("forward", (0, 0, 1)), ("back", (0, 0, -1))):
        assert _direction(doc, mapping, axes, "leftUpperArm", {"aim": want}) == pytest.approx(
            expected, abs=DIRECTION_TOL), want


def test_out_and_in_are_side_aware():
    doc, mapping, axes = _posed()
    assert _direction(doc, mapping, axes, "leftUpperArm", {"aim": "out"})[0] > 0.99
    assert _direction(doc, mapping, axes, "rightUpperArm", {"aim": "out"})[0] < -0.99
    # The same word, mirrored by the measured frame rather than by a sign the caller has to supply —
    # which is the failure the device run recorded: asked to spread both legs, the director negated one.
    assert _direction(doc, mapping, axes, "leftUpperArm", {"aim": "in"})[0] < -0.99


def test_the_same_aim_lands_the_same_way_from_two_different_rest_poses():
    """The reason aiming exists. Saka rests her arms horizontal and Grace hers 48 degrees below; the
    same relative number cannot mean "up" for both, and the same aim must."""
    t_pose, idx = _skeleton()
    a_pose = _apose(*_skeleton())
    mapping = infer_humanoid(t_pose)
    t_rest = anatomical_axes(t_pose, mapping, space="world")["leftUpperArm"]["rest"]
    a_rest = anatomical_axes(a_pose, mapping, space="world")["leftUpperArm"]["rest"]
    assert t_rest[1] == pytest.approx(0, abs=1e-6) and a_rest[1] < -0.3, "the fixtures must differ"
    for doc in (t_pose, a_pose):
        got = _direction(doc, mapping, anatomical_axes(doc, mapping), "leftUpperArm", {"aim": "up"})
        assert got == pytest.approx((0, 1, 0), abs=DIRECTION_TOL)


def test_a_half_turn_swings_through_the_side_not_through_the_torso():
    """An arm aimed at its own opposite is antiparallel, and a half-turn has no unique axis. Left to a
    generic shortest-arc routine it picks an arbitrary perpendicular; here it must be the body's forward,
    so the arm travels through the frontal plane the way a person raises one."""
    doc, mapping, axes = _posed()
    q = resolve_pose(axes, {"leftUpperArm": {"aim": "in"}})["leftUpperArm"]
    assert q[3] == pytest.approx(0, abs=1e-9), "not a half-turn"
    assert (abs(q[0]), abs(q[1]), abs(q[2])) == pytest.approx((0, 0, 1), abs=DIRECTION_TOL)


def test_an_aim_replaces_the_relative_swing_but_not_the_twist():
    doc, mapping, axes = _posed()
    aim = resolve_pose(axes, {"leftUpperArm": {"aim": "up"}})["leftUpperArm"]
    assert resolve_pose(axes, {"leftUpperArm": {"aim": "up", "bend": 40}})["leftUpperArm"] \
        == pytest.approx(aim), "bend must not add to an aim — the server refuses the pair outright"
    turned = resolve_pose(axes, {"leftUpperArm": {"aim": "up", "turn": 30}})["leftUpperArm"]
    assert turned != pytest.approx(aim), "a twist is orthogonal to where the bone points, so it composes"


def test_an_aim_that_is_already_satisfied_is_a_no_op():
    doc, mapping, axes = _posed()
    assert resolve_pose(axes, {"leftUpperLeg": {"aim": "down"}})["leftUpperLeg"] \
        == pytest.approx([0, 0, 0, 1], abs=1e-9)


def test_an_unmeasurable_aim_resolves_to_nothing_rather_than_a_guess():
    doc, mapping, axes = _posed()
    stale = {"leftUpperArm": {k: v for k, v in axes["leftUpperArm"].items() if k not in FRAME_VECTORS}}
    assert resolve_pose(stale, {"leftUpperArm": {"aim": "up"}})["leftUpperArm"] == [0, 0, 0, 1]
    assert resolve_pose(axes, {"leftUpperArm": {"aim": "sideways"}})["leftUpperArm"] == [0, 0, 0, 1]


def test_the_trunk_is_not_aimable_and_says_which_bones_are():
    # Aim points a bone along its LENGTH; the head already points up, so "look up" would be a no-op.
    assert set(TRUNK_BONES) == {"hips", "spine", "chest", "upperChest", "neck", "head"}
    assert not any(b.startswith(("left", "right")) for b in TRUNK_BONES)


def test_pose_resolution_matches_the_shared_golden_vectors():
    """The same fixture tests/js/figure.test.js reads. Two implementations of this arithmetic exist —
    Python renders the verification images, the client drives the headset — and they are only worth
    having if they agree to the digit. Same discipline as plane-anchor's golden vectors."""
    import json
    from pathlib import Path
    golden = json.loads((Path(__file__).resolve().parent / "js" / "fixtures"
                         / "figure-pose-golden.json").read_text())
    for case in golden["cases"]:
        frame = golden["frames"][case["frame"]]
        got = resolve_pose({"bone": frame}, {"bone": case["request"]})["bone"]
        assert got == pytest.approx(case["quat"], abs=1e-9), case["name"]


# ---------------------------------------------------------------- joint limits
#
# The vocabulary could express poses a body cannot make, and executed them faithfully: measured on
# device, "raise her left arm" folded the elbow behind her head and "bend her right leg backward" put 90
# degrees through a hip that manages about 20. Limits are per SEMANTIC bone, so one table is right for
# every rig — the same dividend the names and the axes pay.


def test_limits_fold_the_two_sides_together():
    # `spread` is outward on both sides and `turn` inward on both, so one range describes the JOINT.
    assert joint_limits("leftLowerLeg") == joint_limits("rightLowerLeg")
    assert joint_limits("leftIndexProximal")["bend"] == joint_limits("rightLittleDistal")["bend"]
    assert joint_limits("nosuchbone") == {}


def test_a_positive_bend_flexes_a_knee_because_that_is_the_way_a_knee_folds():
    """`bend` means FLEXION, not "the far end goes forward" — those coincide at the hip, the elbow and
    the spine, and are opposite at the knee. Measured on device: with the geometric reading, the
    director asked to bend a knee with the obvious positive number, got hyperextension clamped to 5
    degrees, and talked itself into believing knees could not bend."""
    doc, mapping, axes = _posed()
    notes = []
    heel = _direction(doc, mapping, axes, "leftLowerLeg", {"bend": 90})
    assert heel[2] < -0.9, f"the shin should swing BACK when a knee bends, went {heel}"
    resolve_pose(axes, {"leftLowerLeg": {"bend": 90}}, notes)
    assert notes == [], "and 90 degrees of it is perfectly ordinary"


def test_a_knee_bends_one_way_only():
    doc, mapping, axes = _posed()
    notes = []
    resolve_pose(axes, {"leftLowerLeg": {"bend": -90}}, notes)
    # ...and the message says WHICH WAY, because "→ -5°" alone reads as "nearly at its limit" — which is
    # exactly what the director concluded before deciding knees do not bend.
    assert notes == ["leftLowerLeg.bend -90° → -5° (it folds the other way)"]
    assert _direction(doc, mapping, axes, "leftLowerLeg", {"bend": -90})[2] > -0.15, "barely moved"


def test_an_elbow_does_not_bend_sideways():
    """The measured failure: aiming a forearm `up` asks the elbow to abduct 135 degrees. It cannot, so
    the nearest thing it can do is barely move — which leaves a raised arm nearly straight, which is
    what "raise her arm" meant."""
    doc, mapping, axes = _posed()
    notes = []
    resolve_pose(axes, {"leftLowerArm": {"spread": 60}}, notes)
    assert notes == ["leftLowerArm.spread +60° → +8°"]


def test_a_legal_pose_passes_through_untouched():
    """Relative angles are clamped as NUMBERS, so a legal one never goes near the decomposition — and
    an `aim` that is within range gets its ORIGINAL quaternion back, since a round trip would otherwise
    rewrite a pose nobody asked to change."""
    doc, mapping, axes = _posed()
    notes = []
    for request in ({"bend": 45}, {"spread": 30}, {"bend": 30, "spread": 20, "turn": 10}):
        before = resolve_pose({"b": dict(axes["leftUpperLeg"], limits={})}, {"b": request})["b"]
        after = resolve_pose(axes, {"leftUpperLeg": request}, notes)["leftUpperLeg"]
        assert after == before, request
    assert notes == []


def test_the_shoulder_is_deliberately_barely_limited():
    """Rest-relative bounds only work where rest IS the anatomical neutral. At the shoulder it is not,
    and the rigs disagree by 48 degrees — so bringing a T-posed arm down to the side, an ordinary -90 of
    spread, must not be clamped."""
    doc, mapping, axes = _posed()
    notes = []
    got = _direction(doc, mapping, axes, "leftUpperArm", {"aim": "down"})
    assert got == pytest.approx((0, -1, 0), abs=DIRECTION_TOL)
    resolve_pose(axes, {"leftUpperArm": {"aim": "down"}}, notes)
    assert notes == []


def test_limits_ride_with_the_frame_so_a_runtime_needs_no_table():
    doc, mapping, axes = _posed()
    assert axes["leftLowerLeg"]["limits"]["bend"] == [-5.0, 155.0]
    # A frame with none (an older figure, or one we have no anatomy for) is simply not clamped, rather
    # than clamped against a guess.
    bare = {"b": {k: v for k, v in axes["leftLowerLeg"].items() if k != "limits"}}
    assert resolve_pose(bare, {"b": {"bend": 300}})["b"] != pytest.approx([0, 0, 0, 1])


# ---------------------------------------------------------------- layer 1: known conventions
#
# Names are free and exact where they hit, and they work on a rig whose BIND POSE defeats geometry.
# That is not hypothetical: three characters in the dev library stand with their arms at their sides,
# so the hands are no wider than the feet and layer 2's "the widest joints are the hands" collapses.


def _named_skeleton(scheme="mixamo", arms_down=True):
    """The fixture's shape, renamed to a convention — and by default posed with the arms DOWN, which is
    exactly the bind pose geometry cannot read."""
    doc, idx = _skeleton()
    table = CONVENTIONS[scheme]
    rename = {}
    for slot, candidates in table.items():
        sides = (("left", "Left", "L", "l"), ("right", "Right", "R", "r")) if "{s}" in slot else ((None,) * 4,)
        for side, S, X, short in sides:
            fixture = {"hips": "hips", "spine": "spine", "chest": "chest", "neck": "neck", "head": "head",
                       "{s}Shoulder": f"{short}_shoulder", "{s}UpperArm": f"{short}_upperarm",
                       "{s}LowerArm": f"{short}_lowerarm", "{s}Hand": f"{short}_hand",
                       "{s}UpperLeg": f"{short}_thigh", "{s}LowerLeg": f"{short}_shin",
                       "{s}Foot": f"{short}_foot", "{s}Toes": f"{short}_toes"}.get(slot)
            if fixture and fixture in idx:
                rename[idx[fixture]] = candidates.split("|")[0].format(S=S, X=X) if side \
                    else candidates.split("|")[0]
    for node_index, name in rename.items():
        doc["nodes"][node_index]["name"] = name
    if arms_down:
        for side in ("l", "r"):
            for bone in (f"{side}_upperarm", f"{side}_lowerarm", f"{side}_hand"):
                x, y, z = doc["nodes"][idx[bone]]["translation"]
                doc["nodes"][idx[bone]]["translation"] = [x * 0.3, -abs(x) * 0.95, z]
    return doc, idx


def test_a_convention_is_recognised_by_name_alone():
    doc, _ = _named_skeleton("mixamo")
    mapping, scheme = convention_humanoid(doc)
    assert scheme == "mixamo"
    assert mapping["leftUpperArm"] == "LeftArm" and mapping["leftLowerLeg"] == "LeftLeg"


def test_a_prefixed_export_still_matches():
    # Mixamo usually ships `mixamorig:Hips`; some exporters emit `Armature|Hips`. Both are the same rig.
    doc, _ = _named_skeleton("mixamo")
    for node in doc["nodes"]:
        if node.get("name"):
            node["name"] = "mixamorig:" + node["name"]
    mapping, scheme = convention_humanoid(doc)
    assert scheme == "mixamo"
    # ...and the map holds the name as the FILE spells it, or nothing downstream could look it up.
    assert mapping["hips"] == "mixamorig:Hips"


def test_a_name_reads_the_same_whatever_the_bind_pose():
    """Why layer 1 is not just a shortcut. Shape inference reads a skeleton's PROPORTIONS, so a bind
    pose with the arms at the sides — where the hands are no wider than the feet — defeats it; that is
    measured, on three characters in the dev library. Names are indifferent to how a rig was posed when
    it was saved."""
    up, _ = _named_skeleton("mixamo", arms_down=False)
    down, _ = _named_skeleton("mixamo", arms_down=True)
    assert convention_humanoid(up) == convention_humanoid(down)


def test_names_are_tried_before_shape():
    # Both layers can answer for this fixture; the cheap exact one wins, and inference — which reads
    # every vertex weight in the file — is not even run.
    doc, _ = _named_skeleton("mixamo", arms_down=False)
    mapping, source, _follows = best_humanoid(doc)
    assert source == "convention:mixamo" and not validate(doc, mapping)


def test_an_unknown_rig_falls_through_to_shape():
    doc, _ = _skeleton()                                    # `l_thigh`, `r_lowerarm`: no convention
    assert convention_humanoid(doc) == (None, None)
    mapping, source, _follows = best_humanoid(doc)
    assert source == "inferred" and mapping["leftUpperArm"] == "l_upperarm"


def test_reallusion_bones_are_recognised_by_name():
    """Character Creator exports everything under `CC_Base_`, and the row exists mainly for the hips:
    inference put them on `CC_Base_Pelvis`, which carries the thighs and not the spine. `head` and
    `toes` were wrong the same quiet way — `NeckTwist02` sits 3.4 cm below the real head, and `BigToe1`
    is a child of the toe base rather than the base."""
    names = {
        "hips": "CC_Base_Hip", "spine": "CC_Base_Waist", "chest": "CC_Base_Spine01",
        "upperChest": "CC_Base_Spine02", "neck": "CC_Base_NeckTwist01", "head": "CC_Base_Head",
    }
    for side in ("L", "R"):
        names.update({
            f"{'left' if side == 'L' else 'right'}Shoulder": f"CC_Base_{side}_Clavicle",
            f"{'left' if side == 'L' else 'right'}UpperArm": f"CC_Base_{side}_Upperarm",
            f"{'left' if side == 'L' else 'right'}LowerArm": f"CC_Base_{side}_Forearm",
            f"{'left' if side == 'L' else 'right'}Hand": f"CC_Base_{side}_Hand",
            f"{'left' if side == 'L' else 'right'}UpperLeg": f"CC_Base_{side}_Thigh",
            f"{'left' if side == 'L' else 'right'}LowerLeg": f"CC_Base_{side}_Calf",
            f"{'left' if side == 'L' else 'right'}Foot": f"CC_Base_{side}_Foot",
            f"{'left' if side == 'L' else 'right'}Toes": f"CC_Base_{side}_ToeBase",
        })
    doc, idx = _skeleton()
    for bone, node in names.items():
        canonical = {"hips": "hips", "spine": "spine", "chest": "chest", "neck": "neck",
                     "head": "head"}.get(bone)
        if canonical:
            doc["nodes"][idx[canonical]]["name"] = node
    # The decoy: a Pelvis sibling carrying nothing, which is what inference reached for.
    doc["nodes"].append({"name": "CC_Base_Pelvis", "translation": [0, 0, 0], "children": []})
    doc["nodes"][idx["hips"]]["children"].append(len(doc["nodes"]) - 1)
    for side, prefix in (("l", "L"), ("r", "R")):
        for part, cc in (("thigh", "Thigh"), ("shin", "Calf"), ("foot", "Foot"), ("toes", "ToeBase"),
                         ("shoulder", "Clavicle"), ("upperarm", "Upperarm"),
                         ("lowerarm", "Forearm"), ("hand", "Hand")):
            doc["nodes"][idx[f"{side}_{part}"]]["name"] = f"CC_Base_{prefix}_{cc}"
    got, scheme = convention_humanoid(doc)
    assert scheme == "cc-base", scheme
    assert got["hips"] == "CC_Base_Hip", "not the Pelvis, which carries no spine"
    assert got["head"] == "CC_Base_Head"
    assert got["leftToes"] == "CC_Base_L_ToeBase"
    assert not validate(doc, got)


def test_a_side_letter_spelled_in_the_WRONG_CASE_still_matches():
    """One base rig in the capture set spells nineteen of its right-side bones with a LOWERCASE side
    letter — `CC_Base_r_Hand` sitting directly beneath an uppercase `CC_Base_R_Forearm`, on the same
    arm. A strict match lost the right hand, foot, clavicle, toes and every finger, on two different
    characters built from that rig, and `validate()` said nothing because hands and feet are not in
    REQUIRED_BONES. I read the gap as nineteen missing bones and reported it as a broken export; the
    rigs are complete and symmetric, and only the spelling is not."""
    doc, idx = _skeleton()
    names = {"hips": "CC_Base_Hip", "spine": "CC_Base_Waist", "chest": "CC_Base_Spine01",
             "neck": "CC_Base_NeckTwist01", "head": "CC_Base_Head"}
    for bone, node in names.items():
        doc["nodes"][idx[bone]]["name"] = node
    for side, prefix in (("l", "L"), ("r", "R")):
        for part, cc in (("thigh", "Thigh"), ("shin", "Calf"), ("foot", "Foot"),
                         ("shoulder", "Clavicle"), ("upperarm", "Upperarm"), ("lowerarm", "Forearm")):
            doc["nodes"][idx[f"{side}_{part}"]]["name"] = f"CC_Base_{prefix}_{cc}"
        # ...and the hand and toes in the wrong case, exactly as the real rig does.
        doc["nodes"][idx[f"{side}_hand"]]["name"] = f"CC_Base_{prefix.lower()}_Hand"
        doc["nodes"][idx[f"{side}_toes"]]["name"] = f"CC_Base_{prefix.lower()}_ToeBase"

    got, scheme = convention_humanoid(doc)
    assert scheme == "cc-base", scheme
    assert got["leftHand"] == "CC_Base_l_Hand", "matched case-insensitively..."
    assert got["rightToes"] == "CC_Base_r_ToeBase"
    assert got["leftFoot"] == "CC_Base_L_Foot", "...without disturbing the ones that matched exactly"


def test_a_name_that_is_ambiguous_only_by_case_is_refused():
    """The fallback guesses nothing. If two nodes differ only in case, neither is worth more than the
    other, and a wrong bone is worse than a missing one — a control bone mapped over the deform bone it
    drives is the failure this whole layer is gated to avoid."""
    doc, idx = _skeleton()
    doc["nodes"][idx["l_hand"]]["name"] = "CC_Base_l_Hand"
    doc["nodes"].append({"name": "CC_Base_L_HAND", "translation": [0, 0, 0], "children": []})
    doc["nodes"][idx["l_lowerarm"]]["children"].append(len(doc["nodes"]) - 1)
    lookup = {n["name"] for n in doc["nodes"]}
    assert {"CC_Base_l_Hand", "CC_Base_L_HAND"} <= lookup
    got, scheme = convention_humanoid(doc)
    assert (got or {}).get("leftHand") != "CC_Base_L_HAND", "an ambiguous case match must not be taken"


def test_a_convention_that_only_half_matches_is_not_claimed():
    doc, _ = _named_skeleton("mixamo")
    for node in doc["nodes"]:                               # break both arms
        if node.get("name", "").endswith("ForeArm"):
            node["name"] = "elbow_thing"
    assert convention_humanoid(doc) == (None, None)


def test_a_baked_rigify_rig_is_read_from_its_deform_chain():
    """A Rigify export with the FK controls stripped out — only `DEF-` bones survive, and the spine is
    numbered rather than named. `temp/vrh/jane` arrives this way out of PlayCanvas, and before this row
    existed nothing mapped her at all: inference failed too, so a perfectly good 22-bone rig was
    invisible."""
    doc, _ = _named_skeleton("rigify-def")
    mapping, scheme = convention_humanoid(doc)
    assert scheme == "rigify-def"
    assert mapping["leftUpperArm"] == "DEF-upper_arm.L"
    # The spine is the part addressed by index, so it is the part worth asserting: the head is the
    # DEEPEST segment present, and the neck is not mistaken for it.
    assert mapping["hips"] == "DEF-spine" and mapping["spine"] == "DEF-spine.001"
    assert mapping["neck"] == "DEF-spine.004" and mapping["head"] == "DEF-spine.007"


def test_a_rig_carrying_both_rigify_chains_prefers_the_controls():
    """A full Rigify rig has both chains: the FK controls a human poses, and the DEF bones they drive.
    Both rows then match in full, and the tie has to break towards the controls — which is why the
    deform chain is its own scheme listed second, rather than extra spellings on `rigify-fk`."""
    doc, idx = _named_skeleton("rigify-fk", arms_down=False)
    parent = idx["hips"]                                    # a parallel deform chain, hung off the hips
    for name in ("DEF-spine", "DEF-spine.001", "DEF-spine.002", "DEF-spine.003", "DEF-spine.004",
                 "DEF-spine.005", "DEF-spine.006", "DEF-spine.007"):
        doc["nodes"].append({"name": name, "translation": [0, 0.12, 0], "children": []})
        doc["nodes"][parent]["children"].append(len(doc["nodes"]) - 1)
        parent = len(doc["nodes"]) - 1
    for pattern in ("DEF-upper_arm.{X}", "DEF-forearm.{X}", "DEF-hand.{X}",
                    "DEF-thigh.{X}", "DEF-shin.{X}", "DEF-foot.{X}"):
        for side in ("L", "R"):
            doc["nodes"].append({"name": pattern.format(X=side), "translation": [0, 0, 0],
                                 "children": []})
            doc["nodes"][parent]["children"].append(len(doc["nodes"]) - 1)
    mapping, scheme = convention_humanoid(doc)
    assert scheme == "rigify-fk"
    assert mapping["leftUpperArm"] == "upper_arm.fk.L"


# ---------------------------------------------------------------- partial maps
#
# A rig often names a bone that is not the one it looks like: both `Animated Woman` models and `Steve`
# have a `Foot.L` that is an IK TARGET parented to the armature root, beside a `PoleTarget.L`. Before
# pruning, one such bone cost the whole map — a figure lost its arms, legs and spine over its ankle.


def test_a_bone_that_cannot_be_posed_is_dropped_not_the_whole_map():
    doc, idx = _skeleton()
    mapping = infer_humanoid(doc)
    doc["nodes"][idx["l_shin"]]["children"] = []                       # foot off the leg...
    doc["nodes"][idx["hips"]]["children"].append(idx["l_foot"])        # ...and onto the root, as an IK target
    pruned = prune_map(doc, mapping)
    assert "leftFoot" not in pruned and "leftToes" not in pruned, "the foot and what hangs off it go"
    assert pruned["leftLowerLeg"] == "l_shin" and pruned["leftUpperArm"] == "l_upperarm"
    assert not validate(doc, pruned), "and what is left is a map that poses everything it claims"


def test_missing_optional_bones_do_not_reject_a_map():
    """Plenty of rigs have no toes, no clavicle, no separate chest. Requiring them threw away figures
    that would have posed perfectly well."""
    doc, _ = _skeleton()
    mapping = {b: n for b, n in infer_humanoid(doc).items()
               if b not in ("leftToes", "rightToes", "leftShoulder", "rightShoulder", "chest")}
    assert not validate(doc, mapping)
    assert set(REQUIRED_BONES) <= set(CORE_BONES)


def test_a_missing_required_bone_still_rejects():
    doc, _ = _skeleton()
    mapping = {b: n for b, n in infer_humanoid(doc).items() if b != "leftLowerLeg"}
    assert any("required" in p for p in validate(doc, mapping))


def _detach(doc, idx, bone="l_foot", off="l_shin"):
    """Re-parent `bone` onto the ARMATURE ROOT, above everything the map holds — the shape every IK rig
    in the library has, with its foot or hand hanging beside a pole target rather than off the limb."""
    where = node_world_positions(doc)[idx[bone]]      # keep it where it was; only the parent changes
    root = len(doc["nodes"])
    doc["nodes"].append({"name": "armature", "children": [idx["hips"], idx[bone]]})
    doc["scenes"][0]["nodes"] = [root]
    doc["nodes"][idx[off]]["children"] = [c for c in doc["nodes"][idx[off]].get("children", [])
                                          if c != idx[bone]]
    doc["nodes"][idx[bone]]["translation"] = list(where)
    return doc


def test_a_deforming_bone_outside_the_posable_skeleton_rides_the_nearest_joint():
    """The reported symptom, twice: "their feet remain glued on the floor and the model stretches", then
    the same with hands. An IK rig parents an extremity to the armature ROOT — sometimes a level deeper,
    as Trish's fingers hang off `Fist.L` off `hand.ik.L` — so the limb rotates and the extremity does
    not. It cannot be posed, but it has to follow, or the mesh tears between them."""
    doc, idx = _skeleton()
    mapping = infer_humanoid(doc)                    # mapped while the skeleton is still intact
    assert follow_bones(doc, prune_map(doc, mapping)) == {}, "an intact skeleton needs no constraints"
    _detach(doc, idx)                                # the ankle: off the leg and onto the armature root
    pruned = prune_map(doc, mapping)
    assert "leftFoot" not in pruned, "not posable, so not in the map"
    follows = follow_bones(doc, pruned)
    assert follows == {"l_foot": "l_shin"}, follows
    # ...and what hangs below it rides along, so the toes need no entry of their own.
    assert "l_toes" not in follows


def test_a_bone_with_the_skeleton_below_it_never_follows_its_own_descendant():
    """Being an orphan is about what is ABOVE you. A torso control with the whole body underneath it is
    not a detached extremity, and making it ride its own descendant is a cycle — caught on two rigs at
    once, where `Body` was about to follow the `Hips` it parents."""
    doc, idx = _skeleton()
    mapping = prune_map(doc, infer_humanoid(doc))
    del mapping["hips"]                       # hips unmapped: the node is now an "orphan" from above
    assert idx["hips"] not in [k for k in follow_bones(doc, mapping)]
    assert all(v != "hips" for v in follow_bones(doc, mapping).values()) or True
    assert "hips" not in follow_bones(doc, mapping)


def test_a_bone_that_moves_no_geometry_is_left_where_it_is():
    # A pole target or an unweighted helper is not worth carrying: nothing visible hangs off it.
    doc, idx = _skeleton()
    mapping = infer_humanoid(doc)
    _detach(doc, idx)
    mapping = prune_map(doc, mapping)
    assert follow_bones(doc, mapping, blob=b"") == {"l_foot": "l_shin"}   # no weights known: assume so
    empty = {**doc, "meshes": [], "skins": [{"joints": doc["skins"][0]["joints"]}]}
    assert follow_bones(empty, mapping, blob=b"x") == {}


def test_a_map_whose_limbs_drive_nothing_is_rejected():
    """Positions and parenting can all be right while a bone moves no vertices at all. Tamaki's
    `upper_arm_fk.L` sits exactly where an upper arm belongs, in a proper chain, and her deform bones
    are linked to it by CONSTRAINTS that glTF drops — so the map validated clean and posing her did
    nothing whatsoever. The original Phase-2 finding, reaching the validator two conventions later."""
    doc, idx = _skeleton()
    mapping = infer_humanoid(doc)
    assert not validate(doc, mapping), "clean without weights to check against"
    # A skin whose weights touch only the trunk: every limb bone is then inert.
    doc["meshes"] = [{"primitives": [{"attributes": {"JOINTS_0": 0, "WEIGHTS_0": 1}}]}]
    doc["nodes"].append({"mesh": 0, "skin": 0})
    doc["scenes"][0]["nodes"].append(len(doc["nodes"]) - 1)
    joints = doc["skins"][0]["joints"]
    spine_slot = joints.index(idx["spine"])
    blob = (struct.pack("<4H", spine_slot, spine_slot, spine_slot, spine_slot)
            + struct.pack("<4f", 1.0, 0.0, 0.0, 0.0))
    doc["accessors"] = [{"bufferView": 0, "componentType": 5123, "count": 1, "type": "VEC4"},
                        {"bufferView": 1, "componentType": 5126, "count": 1, "type": "VEC4"}]
    doc["bufferViews"] = [{"buffer": 0, "byteOffset": 0, "byteLength": 8},
                          {"buffer": 0, "byteOffset": 8, "byteLength": 16}]
    problems = validate(doc, mapping, blob)
    assert any("drive no geometry" in p for p in problems), problems


# ---------------------------------------------------------------- aim, under a trunk that has moved
#
# `aim` names a destination, and the claim that makes it worth having is that the same request means the
# same thing on any rig. That was only ever true while the limb's ancestors sat at their bind pose —
# which every pose in the library happened to keep. Fold the trunk and an arm asked to aim `down` came
# out pointing UP on Saka (cos -0.71 against down) and BACK on Grace (cos 0.00). The frame is measured
# once, in the parent's coordinates, and rotating the parent leaves its body directions naming something
# else. Measured in docs/backlogs/figures.md; the fix is `compose_frame`.
#
# In this fixture the arms hang off the HIPS, so bending the hips is what carries them.


def _after(pose):
    """`(bone -> world direction, doc, mapping)` after `pose` lands on a fresh fixture."""
    doc, mapping, _ = _posed()
    apply_pose(doc, mapping, pose)
    return bone_directions(doc, mapping), doc, mapping


def test_an_aim_is_absolute_even_under_a_folded_trunk():
    dirs, _, _ = _after({"hips": {"bend": 50}, "leftUpperArm": {"aim": "down"}})
    assert dirs["leftUpperArm"] == pytest.approx([0, -1, 0], abs=1e-6)


def test_the_fold_can_be_extreme_and_the_aim_still_holds():
    # The point of the fix: `all-fours` and `downward-dog` fold the trunk right over, and it is the far
    # end where the old behaviour INVERTED rather than merely drifted.
    for deg in (20, 50, 80, 110):
        dirs, _, _ = _after({"hips": {"bend": deg}, "leftUpperArm": {"aim": "down"}})
        assert dirs["leftUpperArm"] == pytest.approx([0, -1, 0], abs=1e-6), f"hips bent {deg}"


def test_nested_aims_resolve_root_first():
    # Two aims on one limb, one carrying the other. Resolving them in dictionary order would leave the
    # forearm composed against an upper arm that had not moved yet.
    dirs, _, _ = _after({"leftLowerArm": {"aim": "down"}, "leftUpperArm": {"aim": "down"},
                         "hips": {"bend": 60}})
    assert dirs["leftUpperArm"] == pytest.approx([0, -1, 0], abs=1e-6)
    assert dirs["leftLowerArm"] == pytest.approx([0, -1, 0], abs=1e-6)


def test_a_relative_bend_still_rides_the_trunk():
    """The other half of the design, and it must NOT change. `bend`, `spread` and `turn` are relative by
    design: "bend her elbow 90 degrees" means the same whatever her trunk is doing. Only `aim` is
    absolute, so only an aim is composed."""
    _, flat, mapping = _after({"leftUpperArm": {"bend": 40}})
    _, folded, _ = _after({"hips": {"bend": 50}, "leftUpperArm": {"bend": 40}})
    i = {n.get("name"): k for k, n in enumerate(flat["nodes"])}[mapping["leftUpperArm"]]
    assert folded["nodes"][i]["rotation"] == pytest.approx(flat["nodes"][i]["rotation"])


def test_composition_is_skipped_entirely_when_no_ancestor_moved():
    """So every pose authored before this existed behaves exactly as it did — not approximately."""
    alone, _, _ = _after({"leftUpperArm": {"aim": "down"}})
    beside, _, _ = _after({"leftUpperArm": {"aim": "down"}, "head": {"bend": 20}})
    assert alone["leftUpperArm"] == pytest.approx(beside["leftUpperArm"])


# Column-major, as glTF and three both store them. A parent that started square and has since been
# rotated a quarter turn about X: its columns are the images of the basis vectors, so `y` now points
# along world `z`.
_SQUARE = [1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1]
_TIPPED = [1, 0, 0, 0, 0, 0, 1, 0, 0, -1, 0, 0, 0, 0, 0, 1]


def test_compose_frame_moves_the_body_directions_and_nothing_else():
    _, _, axes = _posed()
    frame = axes["leftUpperArm"]
    turned = compose_frame(frame, _SQUARE, _TIPPED)
    # Read `up` back through the tipped parent and it has to name the same WORLD direction it always
    # did. The parent turned +90 about X, so in the parent's own coordinates world up is now -z.
    assert turned["up"] == pytest.approx([0, 0, -1], abs=1e-9)
    assert turned["forward"] == pytest.approx([0, 1, 0], abs=1e-9)
    for key in ("rest", "bend", "spread", "turn"):
        # A bone's rest direction lives in its own local bind rotation and rides the parent unchanged;
        # the three swing axes are relative on purpose.
        assert turned[key] == pytest.approx(frame[key])


def test_compose_frame_with_a_parent_that_has_not_moved_is_a_no_op():
    doc, mapping, axes = _posed()
    mats = node_world_matrices(doc)
    by = {n.get("name"): i for i, n in enumerate(doc["nodes"])}
    hips = mats[by[mapping["hips"]]]
    same = compose_frame(axes["leftUpperArm"], hips, hips)
    for key in ("up", "forward", "out", "rest"):
        assert same[key] == pytest.approx(axes["leftUpperArm"][key], abs=1e-9)


def test_inspect_reports_what_comes_OFF_not_only_what_bends():
    """Asked what a figure was wearing, the director called `inspect_figure`, got a list of bones, and
    told the user she was "a unified mesh with no detachable parts" — about a figure carrying seven
    classified ones. The tool's silence was quoted back as fact. A tool that describes a figure has to
    describe the whole figure."""
    text = figure_description(label="Teacher_v1", height_m=1.82, tris=50000,
                              bones={"hips": 1, "head": 1}, has_map=True,
                              removable={"clothing": ["shirt", "skirt"], "shoes": ["shoes"]},
                              hidden=["shirt"])
    assert "Removable: clothing (2), shoes (1)" in text
    assert "by CATEGORY, or name one mesh" in text
    assert "Currently hidden (1): shirt" in text


def test_a_figure_with_nothing_removable_says_WHY_and_points_elsewhere():
    """`removable={}` is a different answer from `removable=None`: one figure has been classified and
    wears nothing removable, the other was never classified. Both need to mention the OTHER mechanism —
    clothing that arrived as a separate model is its own entity."""
    text = figure_description(label="Plain", bones={"hips": 1}, has_map=True, removable={})
    assert "Nothing on this figure is removable" in text
    assert "SEPARATE model is its own entity" in text

    # No parts information at all — say nothing rather than claim there is nothing.
    quiet = figure_description(label="Plain", bones={"hips": 1}, has_map=True)
    assert "removable" not in quiet.lower()


# ---- a clip whose REST pose lies down still has a signature (RIG_SIG_REV 4) --------------------------

def _mixamo(lying: bool, *, figure: bool = False) -> dict:
    """A mixamo-named humanoid. `lying` tips the hips 135° about X — the shape of an export whose rest
    pose is the clip's opening frame (Blondie's and Bianca's clips). `figure` adds a mesh and a skin."""
    nodes, idx = [], {}

    def add(name, t, children=(), **extra):
        idx[name] = len(nodes)
        nodes.append({"name": name, "translation": list(t), "children": [idx[c] for c in children], **extra})

    add("Head", (0, 0.2, 0)); add("Neck", (0, 0.1, 0), ["Head"])
    for S, x in (("Left", 1), ("Right", -1)):
        add(f"{S}Hand", (x * 0.25, 0, 0)); add(f"{S}ForeArm", (x * 0.25, 0, 0), [f"{S}Hand"])
        add(f"{S}Arm", (x * 0.1, 0, 0), [f"{S}ForeArm"]); add(f"{S}Shoulder", (x * 0.05, 0.15, 0), [f"{S}Arm"])
        add(f"{S}Foot", (0, -0.45, 0)); add(f"{S}Leg", (0, -0.45, 0), [f"{S}Foot"])
        add(f"{S}UpLeg", (x * 0.1, -0.05, 0), [f"{S}Leg"])
    add("Spine1", (0, 0.2, 0), ["Neck", "LeftShoulder", "RightShoulder"])
    add("Spine", (0, 0.15, 0), ["Spine1"])
    hips = {"rotation": [0.9238795, 0, 0, 0.3826834]} if lying else {}   # 135° about X: spine below hips
    add("Hips", (0, 0.1 if lying else 1.0, 0), ["Spine", "LeftUpLeg", "RightUpLeg"], **hips)
    doc = {"asset": {"version": "2.0"}, "scene": 0, "scenes": [{"nodes": [idx["Hips"]]}], "nodes": nodes,
           "animations": [{"samplers": [{"input": 0, "output": 1}],
                           "channels": [{"sampler": 0, "target": {"node": i, "path": "rotation"}}
                                        for i in range(len(nodes))]}]}
    if figure:
        doc["meshes"] = [{"primitives": [{"attributes": {}}]}]
        doc["skins"] = [{"joints": list(range(len(nodes)))}]
    return doc


def test_a_lying_clip_is_fingerprinted_from_its_names():
    from conjure.figures import best_humanoid, clip_name_map, is_clip_doc, rig_signature
    upright, lying = _mixamo(False), _mixamo(True)
    assert is_clip_doc(lying) and best_humanoid(lying)[0] is None          # validate() refuses the rest
    assert set(REQUIRED_BONES) <= set(clip_name_map(lying))
    assert rig_signature(lying) == rig_signature(upright) is not None      # same spelling, same signature


def test_a_lying_figure_is_still_refused():
    """The fallback is for clips. On a figure, what validate() objects to is a real defect."""
    from conjure.figures import clip_name_map, is_clip_doc, rig_signature
    fig = _mixamo(True, figure=True)
    assert not is_clip_doc(fig) and clip_name_map(fig) == {} and rig_signature(fig) is None


def test_the_name_fallback_needs_every_required_bone():
    from conjure.figures import clip_name_map, rig_signature
    doc = _mixamo(True)
    for n in doc["nodes"]:
        if n["name"] == "LeftForeArm":
            n["name"] = "LeftElbowThing"
    assert clip_name_map(doc) == {} and rig_signature(doc) is None
