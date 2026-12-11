"""The user's seat at Port 1 of a co-op game (couch/seat.py), against a fake game helper, a
fake page and a clock that moves only when the seat sleeps or a tick costs time: the
clock's pace, what stops it, the buttons of a tick, its sound, what the agent hears, the
one seat, and how a seat ends."""
from __future__ import annotations

import base64
import json
import struct
from contextlib import asynccontextmanager

import anyio
import httpx
import pytest
from chat_fixtures import until_sync
from fastapi import FastAPI
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from celine import keys
from celine.boot import load
from celine.core.services import Services
from celine.couch import seat as seat_mod
from celine.couch.seat import AHEAD, AWAY, RETRY_EVERY, Pace, Pad, Page, Seat
from celine.settings import services as services_mod

pytestmark = pytest.mark.anyio

OURS = "0a1b2c3d4e5f"
COST = 0.007                # seconds one tick takes the helper
TICK = 4 / 60               # seconds between two ticks of a game at 60 frames a second
ORIGIN = {"origin": "http://127.0.0.1:8766", "host": "127.0.0.1:8766"}


class Time:
    """The seat's clock: it moves when the seat sleeps and when the helper works."""

    def __init__(self) -> None:
        self.at = 1000.0

    def __call__(self) -> float:
        return self.at

    async def sleep(self, seconds: float) -> None:
        self.at += seconds
        await anyio.sleep(0)


class FakeHelper:
    """A co-op game of the app's own on the game helper: /health and the partner route."""

    def __init__(self, key: str, time: Time) -> None:
        self.key, self.time = key, time
        self.mode: str | None = "coop"
        self.yours = True
        self.stance = "idle"
        self.status = 200
        self.down = False
        self.cost = COST
        self.fps = 60.0
        self.ticks: list[dict] = []         # each call: its body, and when it came

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"] == f"Bearer {self.key}"
        if self.down:
            raise httpx.ConnectError("refused", request=request)
        if request.url.path == "/health":
            return httpx.Response(200, json={
                "ok": True, "game": "retro", "session_id": OURS, "yours": self.yours, "mode": self.mode})
        assert (request.method, request.url.path) == ("POST", f"/sessions/{OURS}/partner")
        if self.status != 200:
            return httpx.Response(self.status, json={"error": "Not now."})
        body = json.loads(request.content)
        n = len(self.ticks)
        self.ticks.append({**body, "at": self.time.at})
        self.time.at += self.cost
        pictures = [f"tick {n} picture {i}".encode() for i in range(body["frames"] // 2)]
        heard = {"sound": base64.b64encode(struct.pack("<4h", n, n + 2, -n, -n)).decode(),
                 "sound_rate": 32768} if body.get("sound") else {}
        return httpx.Response(200, json={
            "ok": True, "turn": 4 * n, "p2_stance": self.stance, "wake_ai": False, "digest": "",
            "frames": [base64.b64encode(p).decode() for p in pictures] if body.get("view") else [],
            "fps": 30, "game_fps": self.fps, **heard})

    @property
    def callouts(self) -> list[str]:
        return [t["callout"] for t in self.ticks if t.get("callout")]


class FakePage:
    """The page's side of the socket. It draws each picture at once while `draws` is left."""

    def __init__(self, draws: int = 0) -> None:
        self._to, self._from = anyio.create_memory_object_stream[dict](1000)
        self.draws = draws
        self.pictures: list[bytes] = []
        self.sounds: list[bytes] = []
        self.order: list[int] = []          # the type of each binary message, as it came
        self.heard: list[dict] = []
        self.closed = False

    def says(self, kind: str, **more) -> None:
        self._to.send_nowait({"type": "websocket.receive", "text": json.dumps({"type": kind, **more})})

    def goes(self) -> None:
        self._to.send_nowait({"type": "websocket.disconnect"})

    async def receive(self) -> dict:
        return await self._from.receive()

    async def send_bytes(self, data: bytes) -> None:
        self.order.append(data[0])
        if data[0] == seat_mod.SOUND:
            self.sounds.append(data)
            return
        self.pictures.append(data[1:])
        if len(self.pictures) <= self.draws:
            self.says("seen", frames=len(self.pictures))

    async def send_json(self, data: dict) -> None:
        self.heard.append(data)

    async def close(self, code: int = 1000) -> None:
        self.closed = True


@pytest.fixture
def time() -> Time:
    return Time()


@pytest.fixture
def cfg():
    c = load()
    c.user = "Joe"
    return c


@pytest.fixture
def helper(cfg, time, monkeypatch) -> FakeHelper:
    h = FakeHelper(keys.read(cfg.data_dir, "play"), time)
    real = services_mod.client
    monkeypatch.setattr(services_mod, "client", lambda c, sid, read, **kw: real(
        c, sid, read, transport=httpx.MockTransport(h)))
    return h


@pytest.fixture
def seat(cfg, time) -> Seat:
    return Seat(cfg, clock=time, sleep=time.sleep)


async def settled() -> None:
    """Everything that can run without the page or the clock has run."""
    for _ in range(400):
        await anyio.sleep(0)


@asynccontextmanager
async def sitting(seat: Seat, *pages: FakePage):
    """The pages sit down one after the other; what still sits at the end is cancelled."""
    async with anyio.create_task_group() as tg:
        for page in pages:
            tg.start_soon(seat.sit, Page(page))
            await settled()
        yield tg
        tg.cancel_scope.cancel()


@pytest.mark.parametrize("fps", [60.0, 59.73])
async def test_the_clock_ticks_four_frames_at_the_games_own_pace(seat, helper, time, fps):
    helper.fps = fps
    page = FakePage(draws=60)
    async with sitting(seat, page):
        pass
    assert len(helper.ticks) == (60 + AHEAD) / 2
    assert {t["frames"] for t in helper.ticks} == {4} and all(t["live"] for t in helper.ticks)
    # the first answer names the game's pace, and the second tick was planned before it
    ticks = [t["at"] for t in helper.ticks[1:]]
    assert [at - ticks[0] for at in ticks] == pytest.approx(
        [n * 4 / fps for n in range(len(ticks))]), "a tick's own time never moves the next one"
    assert page.pictures[:3] == [b"tick 0 picture 0", b"tick 0 picture 1", b"tick 1 picture 0"]


def test_a_late_tick_is_made_up_and_a_stall_is_not():
    pace = Pace(10.0)
    assert pace.wait(10.0) == 0
    assert pace.wait(10.01) == pytest.approx(TICK - 0.01)
    assert pace.wait(10.0 + 2 * TICK + 0.02) == 0, "late by less than a tick: at once"
    assert pace.wait(10.0 + 2 * TICK + 0.03) == pytest.approx(TICK - 0.03), "and on the old schedule again"
    assert pace.wait(15.0) == 0
    assert pace.wait(15.0) == pytest.approx(TICK), "five seconds gone: a new schedule, nothing caught up"


async def test_the_clock_waits_for_a_page_that_is_behind(seat, helper, time):
    page = FakePage()
    async with sitting(seat, page):
        assert len(helper.ticks) == AHEAD / 2 and len(page.pictures) == AHEAD
        time.at += 5
        await settled()
        assert len(helper.ticks) == AHEAD / 2, "the game stands still while nothing is drawn"
        page.says("seen", frames=2)
        await settled()
        assert len(helper.ticks) == AHEAD / 2 + 1
        page.says("seen", frames=10_000)          # never more than it was sent
        await settled()
        assert len(helper.ticks) == AHEAD + 1


async def test_a_hidden_page_stops_the_game_and_lets_every_button_go(seat, helper):
    page = FakePage()
    async with sitting(seat, page):
        page.says("pad", buttons=["right"])
        page.says("away", away=True)
        page.says("seen", frames=AHEAD)
        await settled()
        ticks = len(helper.ticks)
        assert ticks == AHEAD / 2
        page.says("away", away=False)
        await settled()
        assert len(helper.ticks) > ticks
        assert helper.ticks[ticks]["buttons"] == []


async def test_the_game_stands_still_while_the_user_types_and_goes_on_after(seat, helper):
    page = FakePage()
    async with sitting(seat, page):
        page.says("pad", buttons=["right"])
        page.says("hold", on=True)
        page.says("seen", frames=AHEAD)
        await settled()
        ticks = len(helper.ticks)
        page.says("wake")                          # the message is sent: the agent hears at the next tick
        await settled()
        assert len(helper.ticks) == ticks
        page.says("hold", on=False)
        await settled()
        assert len(helper.ticks) > ticks
        assert (helper.ticks[ticks]["buttons"], helper.ticks[ticks]["wake"]) == ([], True)


async def test_a_tick_holds_the_buttons_held_now_and_a_tap_counts_for_one(seat, helper):
    page = FakePage()
    async with sitting(seat, page):
        page.says("pad", buttons=["right", "a", "turbo", 7])
        page.says("pad", buttons=["right"])
        page.says("seen", frames=2)
        await settled()
        page.says("seen", frames=4)
        await settled()
        assert [t["buttons"] for t in helper.ticks[AHEAD // 2:]] == [["a", "right"], ["right"]]


def test_a_button_let_go_is_gone_at_the_next_tick():
    pad = Pad()
    pad.hold(["up"])
    assert pad.take() == ["up"]
    pad.hold(["up", "a"])
    pad.hold(["a"])
    assert pad.take() == ["a"], "up counted at its tick already"


def test_a_direction_and_its_opposite_are_never_both_pressed():
    pad = Pad()
    pad.hold(["left"])
    pad.hold(["right", "b"])
    assert pad.take() == ["b", "right"], "left was let go: the one held now counts"
    pad.hold(["left", "right", "up"])
    assert pad.take() == ["up"], "both held: neither"
    assert pad.take() == ["up"], "held still"
    pad.hold("left")
    assert pad.take() == [], "no list of buttons: nothing held"


async def test_the_pictures_come_at_the_size_the_page_shows(seat, helper):
    page = FakePage()
    async with sitting(seat, page):
        page.says("view", full=True)
        page.says("seen", frames=2)
        await settled()
        assert [t["view"] for t in helper.ticks] == [True] * (AHEAD // 2) + ["full"]


async def test_the_sound_comes_before_its_pictures_while_the_page_plays_it(seat, helper):
    page = FakePage()
    async with sitting(seat, page):
        before = len(helper.ticks)
        assert not any(t["sound"] for t in helper.ticks) and page.sounds == []
        page.says("sound", on=True)
        page.says("view", full=True)
        page.says("seen", frames=2)
        await settled()
        assert helper.ticks[-1]["sound"] is True
        n = before
        assert page.sounds == [struct.pack("<BBxxI4h", 2, 2, 32768, n, n + 2, -n, -n)]
        assert page.order[-3:] == [seat_mod.SOUND, seat_mod.PICTURE, seat_mod.PICTURE]

        page.says("view", full=False)           # a small screen: one channel
        page.says("seen", frames=4)
        await settled()
        n += 1
        assert page.sounds[1:] == [struct.pack("<BBxxI2h", 2, 1, 32768, n + 1, -n)]

        page.says("sound", on=False)
        page.says("seen", frames=6)
        await settled()
        assert helper.ticks[-1]["sound"] is False and len(page.sounds) == 2


def test_two_channels_mix_down_to_one():
    pcm = struct.pack("<8h", 0, 0, 100, 200, -32768, -32768, 32767, 32767)
    assert struct.unpack("<4h", seat_mod.mono(pcm)) == (0, 150, -32768, 32767)
    assert seat_mod.mono(b"") == b""


async def test_the_page_hears_the_rules_on_port_2_when_they_change(seat, helper):
    page = FakePage()
    async with sitting(seat, page):
        assert page.heard == [{"type": "stance", "stance": "idle"}]
        helper.stance = "stance_rules: low, punish"
        page.says("seen", frames=2)
        await settled()
        assert page.heard[1:] == [{"type": "stance", "stance": "low, punish"}]


async def test_the_agent_hears_once_that_the_user_sat_down_and_that_they_left(seat, helper, time):
    page = FakePage(draws=20)
    async with sitting(seat, page):
        assert helper.ticks[0]["callout"] == "Joe sat down to play."
        assert len(helper.callouts) == 1
        page.says("pad", buttons=["right"])
        page.says("leave")
        await settled()
        assert helper.callouts[1:] == ["Joe stopped playing, and the game stands still."]
        last = helper.ticks[-1]
        assert last["buttons"] == [] and last["frames"] == 1 and not last.get("view")
        assert page.closed and not [m for m in page.heard if m["type"] == "end"]

        ticks = len(helper.ticks)
        time.at += 60
        await seat.look()
        await settled()
        assert len(helper.ticks) == ticks, "nothing runs while nobody sits there"


async def test_a_page_that_comes_back_at_once_tells_the_agent_nothing(seat, helper, time):
    first, again = FakePage(), FakePage()
    async with sitting(seat, first) as tg:
        first.goes()
        await settled()
        time.at += AWAY - 1
        await seat.look()
        tg.start_soon(seat.sit, Page(again))
        await settled()
        assert again.pictures and len(helper.callouts) == 1
        again.goes()
        await settled()
        await seat.look()
        assert len(helper.callouts) == 1
        time.at += AWAY
        await seat.look()
        assert helper.callouts[1:] == ["Joe stopped playing, and the game stands still."]


async def test_a_message_from_the_couch_ends_the_agents_wait_at_the_next_tick(seat, helper):
    page = FakePage()
    async with sitting(seat, page):
        page.says("wake")
        page.says("seen", frames=4)
        await settled()
        assert [t["wake"] for t in helper.ticks] == [False] * (AHEAD // 2) + [True, False]


async def test_a_second_page_takes_the_seat_and_the_first_hears_it(seat, helper):
    first, second = FakePage(), FakePage()
    async with sitting(seat, first, second):
        assert first.closed and first.heard[-1] == {
            "type": "end", "state": "taken",
            "display": {"words": "You joined the game on another page.", "tone": "muted"}}
        ticks = len(helper.ticks)
        first.says("pad", buttons=["a"])
        first.says("seen", frames=AHEAD)
        await settled()
        assert len(helper.ticks) == ticks
        second.says("pad", buttons=["b"])
        second.says("seen", frames=2)
        await settled()
        assert helper.ticks[-1]["buttons"] == ["b"] and not second.closed
        assert len(helper.callouts) == 1, "the user is still at Port 1: the agent hears nothing"


@pytest.mark.parametrize("what", ["solo", "guest", "down"])
async def test_only_a_co_op_game_of_the_agents_own_has_a_seat(seat, helper, what):
    helper.mode = "solo" if what == "solo" else "coop"
    helper.yours = what != "guest"
    helper.down = what == "down"
    page = FakePage()
    async with sitting(seat, page):
        assert page.heard == [{"type": "end", "state": "none", "display": {
            "words": "No co-op game is running.", "tone": "muted"}}]
        assert page.closed and helper.ticks == [] and seat.page is None


async def test_a_lost_answer_is_asked_again_for_a_moment(seat, helper, time):
    page = FakePage()
    async with sitting(seat, page):
        ticks, at = len(helper.ticks), time.at
        helper.status = 502
        page.says("pad", buttons=["a"])
        page.says("pad", buttons=[])
        page.says("seen", frames=2)
        while time.at < at + 1:
            await anyio.sleep(0)
        assert not page.closed
        helper.status = 200
        await settled()
        assert len(helper.ticks) == ticks + 1 and helper.ticks[-1]["buttons"] == ["a"]

        at = time.at
        helper.down = True
        page.says("seen", frames=4)
        await settled()
        assert page.heard[-1] == {"type": "end", "state": "lost", "display": {
            "words": "The game helper stopped answering.", "tone": "error"}}
        assert page.closed
        assert time.at - at == pytest.approx(seat_mod.RETRY_FOR, abs=RETRY_EVERY + TICK)


@pytest.mark.parametrize(("status", "state", "words"), [
    (409, "over", "The game ended."), (404, "over", "The game ended."),
    (403, "refused", "The game helper refused your seat.")])
async def test_a_refused_tick_ends_the_seat_at_once(seat, helper, time, status, state, words):
    page = FakePage()
    async with sitting(seat, page):
        helper.status, at = status, time.at
        page.says("seen", frames=2)
        await settled()
        assert page.closed and page.heard[-1]["state"] == state
        assert page.heard[-1]["display"]["words"] == words and time.at - at < RETRY_EVERY
        # a game that is over has nobody to tell
        time.at += AWAY
        await seat.look()
        assert len(helper.callouts) == 1


async def test_playing_switched_off_ends_the_seat(seat, helper):
    page = FakePage()
    async with sitting(seat, page):
        await seat.off()
        await settled()
        assert page.closed and page.heard[-1]["state"] == "over"


def test_the_socket_takes_the_apps_own_pages_only(cfg, helper):
    app = FastAPI()
    app.state.services = Services(cfg=cfg, seat=Seat(cfg))
    app.state.allowed_origins = {ORIGIN["origin"]}
    app.include_router(seat_mod.ws_router)
    with TestClient(app) as client:
        with pytest.raises(WebSocketDisconnect) as e:
            with client.websocket_connect("/ws/couch/seat", headers={"origin": "http://evil", "host": "evil"}):
                pass
        assert e.value.code == 1008 and helper.ticks == []
        with client.websocket_connect("/ws/couch/seat", headers=ORIGIN) as sock:
            assert sock.receive_json() == {"type": "stance", "stance": "idle"}
            assert sock.receive_bytes() == seat_mod.picture(b"tick 0 picture 0")
            sock.send_json({"type": "ping"})
            sock.send_json({"type": "pad", "buttons": ["start"]})
            sock.send_json({"type": "seen", "frames": 2})
            until_sync(lambda: helper.ticks[-1]["buttons"] == ["start"])
            sock.send_json({"type": "leave"})
            until_sync(lambda: len(helper.callouts) == 2)
