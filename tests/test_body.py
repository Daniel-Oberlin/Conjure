"""The participant's body tools in conjure.mind_mcp (move / look_at / look view+map), against a fake body —
the real one is a headless browser (conjure/body.py), exercised by hand against a live world server."""

import json
import math

import pytest

import conjure.mind_mcp as mm
from conjure.body import BodyError


class FakeBody:
    def __init__(self):
        self.p, self.yaw, self.pitch = [0.0, 1.6, 0.0], 0.0, 0.0
        self.entities = {"lamp": {"p": [0.0, 1.0, -5.0], "size": [1.0, 2.0, 1.0]}}

    async def call(self, fn, *args):
        if fn == "pose":
            return {"p": list(self.p), "yaw": self.yaw, "pitch": self.pitch}
        if fn == "place":
            o = args[0]
            if o.get("p"):
                self.p = list(o["p"])
            if o.get("yaw") is not None:
                self.yaw = o["yaw"]
            if o.get("pitch") is not None:
                self.pitch = o["pitch"]
            return await self.call("pose")
        if fn == "lookAt":
            t = args[0]
            dx, dy, dz = t[0] - self.p[0], t[1] - self.p[1], t[2] - self.p[2]
            self.yaw = math.degrees(math.atan2(-dx, -dz))
            self.pitch = math.degrees(math.atan2(dy, math.hypot(dx, dz)))
            return await self.call("pose")
        if fn == "target":
            return self.entities.get(args[0])
        raise AssertionError(fn)

    async def picture(self, what, opts):
        return b"\xff\xd8jpeg"


@pytest.fixture
def body(monkeypatch):
    b = FakeBody()
    monkeypatch.setattr(mm, "BODY", b)
    return b


async def test_move_forward_follows_the_facing(body):
    body.yaw = 90.0                                         # facing -x
    out = json.loads(await mm.move(forward_m=2.0))
    assert out["p"][0] == pytest.approx(-2.0) and out["p"][2] == pytest.approx(0.0)
    out = json.loads(await mm.move(right_m=1.0))            # right of facing -x is -z
    assert out["p"][2] == pytest.approx(-1.0)


async def test_move_to_an_entity_stands_off_and_faces_it(body):
    out = json.loads(await mm.move(to="lamp", distance_m=2.0))
    # from the origin towards the lamp at z=-5 (half-width 0.5): stops 2.5 m short, on our side
    assert out["p"][2] == pytest.approx(-2.5) and out["yaw"] == pytest.approx(0.0, abs=1e-6)
    assert out["facing"]["entity"] == "lamp"


async def test_move_to_an_unknown_entity_says_so(body):
    assert "no entity 'nope'" in await mm.move(to="nope")


async def test_look_view_returns_a_picture_and_the_pose(body):
    out = await mm.look(what="view")
    assert isinstance(out, list) and out[0].data == b"\xff\xd8jpeg"
    assert json.loads(out[1])["you"]["p"] == [0.0, 1.6, 0.0]


async def test_look_view_without_a_body_explains(monkeypatch):
    class Broken:
        async def picture(self, *a):
            raise BodyError("the world server isn't answering")
    monkeypatch.setattr(mm, "BODY", Broken())
    assert (await mm.look(what="view")).startswith("no picture: the world server")
