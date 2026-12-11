"""The user's seat at Port 1 of a co-op game, over one socket of the couch
(WS /ws/couch/seat).

The game helper's co-op game stands still between two calls, so this module is its clock:
while a page has the seat, one tick of FRAMES frames after the other at the pace the game
runs at (Pace) with the buttons held on the page now (Pad), over one client. A tick's
sound and pictures go to the page as binary messages (`sound`, `picture`). The page says
how many pictures it has drawn, and the clock waits while more than AHEAD are still on
their way: the user never plays blind. It waits too while the page is hidden and while the
user types to the agent, and it ends with the socket, so the game stands still until they
are back.

There is one seat. A page that sits down while another has it takes it over, and the first
hears so. The agent hears that the user sat down and that they left as a callout, which
ends its play__wait: at once after Leave, AWAY seconds after a page that just went (a lost
connection, a locked phone), so a page that comes back within them tells it nothing.

The page sends text messages:
- {"type": "pad", "buttons": [...]}: the buttons held now, on each change.
- {"type": "seen", "frames": n}: the pictures it has drawn since it sat down.
- {"type": "view", "full": bool}: pictures at full size with the sound in stereo, or
  halved for a small screen with the sound in mono.
- {"type": "sound", "on": bool}: it plays the game's sound.
- {"type": "away", "away": bool}: it is hidden, or back.
- {"type": "hold", "on": bool}: the user types to the agent, and the game stands still.
- {"type": "wake"}: the agent's play__wait ends at the next tick (the user wrote to it).
- {"type": "leave"}.

It hears {"type": "stance", "stance": ...}, the standing rules the agent left on Port 2
("idle" for none), at the first tick and on each change, and last {"type": "end", "state": ..., "display": ...}
when the seat ends here (SeatEnd)."""
from __future__ import annotations

import base64
import logging
import struct
import time
from array import array
from collections.abc import Awaitable, Callable
from typing import Annotated, Any, NamedTuple, cast

import anyio
import httpx
from fastapi import APIRouter, Depends, WebSocket

from ..api.deps import GONE, page_frames
from ..api.origin import ws_origin_ok
from ..core.route_params import TheServices
from ..core.statuses import SeatEnd
from ..settings import services as services_mod
from ..skills import play
from . import watch

log = logging.getLogger(__name__)
ws_router = APIRouter()      # the socket lives under /ws/, not /api/

FRAMES = 4                  # frames of the game in one tick
FPS = 60.0                  # the game's frames a second until the helper says its own
AHEAD = 10                  # pictures on their way to the page before the clock waits (5 ticks)
CONNECT = 1.0               # seconds to reach the helper: a connection that hangs is tried anew
READ = 10.0                 # seconds for one tick: a move of the agent's may run before it
RETRY_FOR = 3.0             # seconds a tick without an answer is asked again
RETRY_EVERY = 0.25          # seconds between two tries
AWAY = 10.0                 # seconds a page that went has to come back before the agent hears
LOOK = 1.0                  # seconds between two looks whether it has to
BUTTONS = frozenset(("up", "down", "left", "right", "a", "b", "x", "y", "l", "r", "l2", "r2",
                     "start", "select"))
OPPOSITES = (frozenset(("left", "right")), frozenset(("up", "down")))
SAT = "{user} sat down to play."
LEFT = "{user} stopped playing, and the game stands still."
# a binary message's first byte: what it holds
PICTURE, SOUND = 1, 2


def picture(jpeg: bytes) -> bytes:
    """One picture as the page gets it: its type, then the JPEG."""
    return bytes((PICTURE,)) + jpeg


def mono(pcm: bytes) -> bytes:
    """16-bit stereo mixed down to one channel: half the bytes."""
    both = array("h", pcm)
    return array("h", ((left + right) >> 1 for left, right in zip(both[::2], both[1::2]))).tobytes()


def sound(pcm: bytes, rate: int, channels: int) -> bytes:
    """One tick's sound as the page gets it: its type, its channels, two empty bytes and
    its rate (little-endian, so the samples start at a multiple of 4), then the samples,
    16-bit, left then right."""
    return struct.pack("<BBxxI", SOUND, channels, rate) + (mono(pcm) if channels == 1 else pcm)


class Pad:
    """The buttons on Port 1: held now, and pressed since the last tick, so a tap between
    two ticks still counts for one."""

    def __init__(self) -> None:
        self.held: frozenset[str] = frozenset()
        self.pressed: frozenset[str] = frozenset()

    def hold(self, buttons: Any) -> None:
        names = {b for b in buttons if isinstance(b, str)} if isinstance(buttons, list) else set()
        now = BUTTONS & names
        self.pressed |= now - self.held
        self.held = now

    def release(self) -> None:
        self.held = self.pressed = frozenset()

    def take(self) -> list[str]:
        """The buttons of the next tick. A direction and its opposite are never both in
        it, as on a real pad: the one held now counts, and neither when both are held."""
        down = self.held | self.pressed
        for pair in OPPOSITES:
            if pair <= down:
                down -= pair if pair <= self.held else pair - self.held
        self.pressed = frozenset()
        return sorted(down)


class Pace:
    """When each tick is due: every FRAMES / `fps` seconds on one schedule, so a tick a
    little late shortens the next wait and the pace does not drift. After a stall of more
    than a tick (a slow page, a hidden one, a helper that was busy) the schedule starts
    again at now: nothing is caught up."""

    def __init__(self, now: float):
        self.due = now
        self.fps = FPS

    def wait(self, now: float) -> float:
        """Seconds from `now` until the next tick."""
        tick = FRAMES / self.fps
        if now - self.due > tick:
            self.due = now
        wait = max(0.0, self.due - now)
        self.due += tick
        return wait


class Tick(NamedTuple):
    """What the helper answered to one tick."""
    pictures: list[bytes]       # JPEGs, every second frame
    sound: bytes                # 16-bit stereo, b"" for none
    rate: int                   # its samples a second
    fps: float                  # the pace the game runs at
    stance: str                 # the standing rules on Port 2, by their names


class _Ended(Exception):
    """The helper runs no tick for this seat any more."""

    def __init__(self, end: SeatEnd):
        super().__init__(end)
        self.end = end


class Page:
    """One page on the seat: what it said last, and the pictures on their way to it."""

    def __init__(self, ws: WebSocket):
        self.ws = ws
        self.pad = Pad()
        self.scope = anyio.CancelScope()
        self.end: SeatEnd | None = None     # why its seat ended here; None while it has it, or it went
        self.left = False                   # it said leave
        self.away = False
        self.held = False                   # the user types to the agent
        self.full = False
        self.sound = False
        self.wake = False
        self.sent = self.seen = 0           # pictures sent, and drawn
        self._said = anyio.Event()

    @property
    def ready(self) -> bool:
        """The next tick may run: the page shows, nobody types on it, and it is not behind."""
        return not self.away and not self.held and self.sent - self.seen < AHEAD

    async def until_ready(self) -> None:
        while not self.ready:
            await self._said.wait()

    async def listen(self) -> None:
        """What the page says, until it leaves or goes."""
        await page_frames(self.ws, on_message=self._hear)
        self.scope.cancel()

    async def _hear(self, m: dict[str, Any]) -> bool | None:
        match m.get("type"):
            case "pad":
                self.pad.hold(m.get("buttons"))
            case "seen" if isinstance(n := m.get("frames"), int):
                self.seen = max(self.seen, min(n, self.sent))
            case "view":
                self.full = m.get("full") is True
            case "sound":
                self.sound = m.get("on") is True
            case "away":
                self.away = m.get("away") is True
                self.pad.release()
            case "hold":
                self.held = m.get("on") is True
                self.pad.release()
            case "wake":
                self.wake = True
            case "leave":
                self.left = True
                return True
        self._said.set()
        self._said = anyio.Event()
        return None

    async def show(self, tick: Tick) -> None:
        """The tick's sound, then its pictures: the page draws each with its sound."""
        if tick.sound and self.sound:
            await self.ws.send_bytes(sound(tick.sound, tick.rate, 2 if self.full else 1))
        for jpeg in tick.pictures:
            self.sent += 1
            await self.ws.send_bytes(picture(jpeg))

    def stop(self, end: SeatEnd) -> None:
        """Its seat ends here, with the reason it is told."""
        if self.end is None:
            self.end = end
        self.scope.cancel()

    async def close(self) -> None:
        try:
            if self.end is not None:
                await self.ws.send_json({"type": "end", "state": self.end, "display": self.end.display})
            await self.ws.close()
        except GONE:
            log.debug("seat page gone", exc_info=True, extra={"event": "couch.seat_gone"})


class Gone(NamedTuple):
    """A page that left the seat: the game it sat at, and when the agent hears of it."""
    sid: str
    at: float


class Seat:
    """Port 1 of the agent's co-op game, for one page at a time."""

    def __init__(self, cfg: Any, *, clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], Awaitable[None]] = anyio.sleep):
        self.cfg = cfg
        self.clock, self.sleep = clock, sleep
        self.page: Page | None = None       # the newest page that sat down
        self.told: str | None = None        # the game whose agent heard that the user sits there
        self.gone: Gone | None = None

    async def sit(self, page: Page) -> None:
        """`page` plays Port 1 until it leaves, another page takes the seat or the game
        ends."""
        sid = await watch.seat(self.cfg)
        if sid is None:
            page.end = SeatEnd.NONE
            await page.close()
            return
        if self.page is not None:
            self.page.stop(SeatEnd.TAKEN)
        self.page, self.gone = page, None
        with page.scope:
            async with anyio.create_task_group() as tg:
                tg.start_soon(page.listen)
                tg.start_soon(self._run_clock, page, sid)
        if page.end is None and self.page is page:
            self.gone = Gone(sid, self.clock() + (0 if page.left else AWAY))
            await self.look()
        await page.close()

    async def _run_clock(self, page: Page, sid: str) -> None:
        """The ticks of `page`'s seat in game `sid`."""
        pace = Pace(self.clock())
        stance = None
        try:
            async with services_mod.client(self.cfg, play.SERVICE, READ, connect=CONNECT) as client:
                while True:
                    await page.until_ready()
                    await self.sleep(pace.wait(self.clock()))
                    if not page.ready:
                        continue
                    wake, page.wake = page.wake, False
                    tick = await self._step(client, sid, {
                        "buttons": page.pad.take(), "frames": FRAMES, "live": True, "wake": wake,
                        "view": "full" if page.full else True, "sound": page.sound,
                        "callout": "" if self.told == sid else SAT.format(user=self.cfg.user)})
                    self.told = sid
                    pace.fps = tick.fps
                    if tick.stance != stance:
                        stance = tick.stance
                        await page.ws.send_json({"type": "stance", "stance": stance})
                    await page.show(tick)
        except _Ended as e:
            log.info("seat ended", extra={"event": "couch.seat_ended", "state": e.end.value})
            self.told = None
            page.stop(e.end)
        except GONE:                        # the page went: listen() hears it too
            log.debug("seat page gone", exc_info=True, extra={"event": "couch.seat_gone"})

    async def _step(self, client: httpx.AsyncClient, sid: str, body: dict[str, Any]) -> Tick:
        """One call of the helper's partner route. A lost answer is asked again for a
        moment."""
        at, since = play.address(self.cfg), self.clock()
        while True:
            try:
                r = await client.post(f"{at}/sessions/{sid}/partner", json=body)
                if r.status_code == 200:
                    got = r.json()
                    return Tick([base64.b64decode(f) for f in got.get("frames") or []],
                                base64.b64decode(got.get("sound") or ""), int(got.get("sound_rate") or 0),
                                float(got.get("game_fps") or FPS),
                                str(got.get("p2_stance") or "idle").removeprefix("stance_rules:").strip())
                if r.status_code in (404, 409):         # the game stopped, or another one runs
                    raise _Ended(SeatEnd.OVER)
                if r.status_code < 500:
                    raise _Ended(SeatEnd.REFUSED)
            except (httpx.HTTPError, ValueError):
                log.debug("no answer to a tick", exc_info=True, extra={"event": "couch.seat_no_answer"})
            if self.clock() - since >= RETRY_FOR:
                raise _Ended(SeatEnd.LOST)
            await self.sleep(RETRY_EVERY)

    async def look(self) -> None:
        """Tells the agent that the user left Port 1, once it is time."""
        gone = self.gone
        if gone is None or self.clock() < gone.at:
            return
        self.gone = None
        if self.told != gone.sid:
            return
        self.told = None
        try:
            async with services_mod.client(self.cfg, play.SERVICE, READ, connect=CONNECT) as client:
                # one frame, the least the helper runs
                await self._step(client, gone.sid, {"buttons": [], "frames": 1, "live": True,
                                                    "callout": LEFT.format(user=self.cfg.user)})
        except _Ended as e:
            log.info("the agent was not told that the seat is empty",
                     extra={"event": "couch.seat_untold", "state": e.end.value})

    async def run(self) -> None:
        """Every LOOK seconds while Playing is on."""
        while True:
            try:
                await self.look()
            except Exception:
                log.exception("couch seat failed", extra={"event": "couch.seat_failed"})
            await anyio.sleep(LOOK)

    async def off(self) -> None:
        """Playing was switched off: the seat ends."""
        self.told = self.gone = None
        if self.page is not None:
            self.page.stop(SeatEnd.OVER)


def _seat(services: TheServices) -> Seat:
    return cast(Seat, services.seat)


TheSeat = Annotated[Seat, Depends(_seat)]


@ws_router.websocket("/ws/couch/seat")
async def seat_socket(ws: WebSocket, seat: TheSeat) -> None:
    """The user's seat at Port 1 of the agent's co-op game (the module's docstring has the
    messages). Another site's page: 1008."""
    if not ws_origin_ok(ws.headers, ws.app.state.allowed_origins):
        await ws.close(code=1008)
        return
    await ws.accept()
    await seat.sit(Page(ws))
