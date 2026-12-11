"""The couch against a fake game helper: the banner's state follows /health and shows only
the agent's own games, the pages hear a change once, the conversation is the newest act or
start that names the session, the routes proxy the watch view, the frame and the replay
(the status never asks the watch view, which marks the user as watching), and the watch
view brings the recent chat of that conversation."""
from __future__ import annotations

import json

import httpx
import pytest
from fastapi import FastAPI

from celine import keys
from celine.boot import load
from celine.conversations import store as conversations
from celine.core.ids import new_id
from celine.core.services import Services
from celine.couch import api as couch_api, quick, watch
from celine.errors import install_error_handler
from celine.settings import files as settings_files, services as services_mod

pytestmark = pytest.mark.anyio

OURS = "0a1b2c3d4e5f"
GUEST = "9f8e7d6c5b4a"


class FakeHelper:
    """The game helper's /health and /watch, as the app's key sees them."""

    def __init__(self, key: str) -> None:
        self.key = key
        self.seen: list[str] = []
        self.down = False
        self.session: str | None = None
        self.yours = False
        self.mode = "solo"
        self.step = 7
        self.clip_step: int | None = None
        self.frame: bytes | None = None

    def plays(self, session: str | None, yours: bool = True) -> None:
        self.session, self.yours = session, yours

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if self.down:
            raise httpx.ConnectError("refused", request=request)
        path = request.url.path
        self.seen.append(path)
        assert request.headers["authorization"] == f"Bearer {self.key}"
        playing = self.session is not None
        if path == "/health":
            return httpx.Response(200, json={
                "ok": True, "busy": playing, "game": "retro" if playing else None,
                "caller": "app" if self.yours else "guest", "session_id": self.session,
                "yours": playing and self.yours, "mode": self.mode if playing else None,
                "allowlist": ["nethack", "retro"]})
        if path == "/watch/now.json":
            if not playing:
                return httpx.Response(200, json={"playing": False})
            return httpx.Response(200, json={
                "playing": True, "sid": self.session, "player": "app", "yours": self.yours,
                "game": "retro", "role": "GBA:demo-quest.gba", "mode": self.mode, "system": "GBA",
                "stance": "idle", "step": self.step, "since_s": 4.5,
                "action": "press:a", "reason": "open the door", "wake": "", "events": ["hit the slime", 3],
                "signals": "hp 12 | foe 4", "ram": "x 10 | y 20", "has_frame": True, "digest": "",
                "clip_step": self.clip_step})
        if path == "/watch/clip.json":
            if self.clip_step is None:
                return httpx.Response(404, json={"error": "No replay for this session yet."})
            return httpx.Response(200, json={"step": self.clip_step, "fps": 30, "frames": ["AAA=", "BBB="]})
        if path == "/watch/frame.png":
            if self.frame is None:
                return httpx.Response(404, json={"error": "No frame available for this session."})
            return httpx.Response(200, content=self.frame, headers={"content-type": "image/png"})
        return httpx.Response(404, json={"error": "Not found."})


@pytest.fixture
def cfg():
    return load()


@pytest.fixture
def helper(cfg, monkeypatch) -> FakeHelper:
    h = FakeHelper(keys.read(cfg.data_dir, "play"))
    real = services_mod.client
    monkeypatch.setattr(services_mod, "client", lambda c, sid, read, **kw: real(
        c, sid, read, transport=httpx.MockTransport(h)))
    return h


async def _calls(store, *rows: tuple[str, str, str, str | None, str | None]) -> None:
    """Tool calls (conversation, name, started_at, arguments, display), each on its own message."""
    def fn(c):
        for cid, name, at, args, display in rows:
            mid = new_id()
            c.execute("INSERT INTO messages(id, conversation_id, role, author, content, created_at) "
                      "VALUES(?, ?, 'assistant', 'model', '', ?)", (mid, cid, at))
            c.execute("INSERT INTO tool_calls(id, message_id, name, arguments, state, display, started_at) "
                      "VALUES(?, ?, ?, ?, 'ok', ?, ?)", (new_id(), mid, name, args or "{}", display, at))
    await store.write(fn)


async def test_the_banner_follows_health_and_shows_only_the_agents_own_games(store, cfg, helper):
    assert await watch.state(cfg, store) == watch.NOT_PLAYING

    cid = await conversations.create(store, "a quiet evening")
    await _calls(store, (cid, "play__start", "2026-03-11T10:00:00Z", None, json.dumps({"session": OURS})))
    helper.plays(OURS)
    assert await watch.state(cfg, store) == {
        "playing": True, "game": "retro", "seat": False, "conversation_id": cid}
    helper.mode = "coop"
    assert (await watch.state(cfg, store))["seat"] is True, "a co-op game: the user can play"

    helper.plays(GUEST, yours=False)
    assert await watch.state(cfg, store) == watch.NOT_PLAYING

    helper.plays(OURS)
    helper.down = True
    assert await watch.state(cfg, store) == watch.NOT_PLAYING

    helper.down = False
    settings_files.write(cfg.data_dir / "settings", "features", {"shares": True, "play": False})
    off = load()
    seen = len(helper.seen)
    assert await watch.state(off, store) == watch.NOT_PLAYING
    assert len(helper.seen) == seen, "Playing is off: the helper is not asked"
    assert "/watch/now.json" not in helper.seen


async def test_the_pages_hear_each_change_once(store, cfg, helper, monkeypatch):
    told: list[dict] = []
    monkeypatch.setattr(store, "emit_global", told.append)
    banner = watch.Banner(cfg, store)

    await banner.look()
    await banner.look()
    assert told == []

    cid = await conversations.create(store, "a quiet evening")
    await _calls(store, (cid, "play__act", "2026-03-11T10:00:00Z", json.dumps({"session_id": OURS}), None))
    helper.plays(OURS)
    await banner.look()
    await banner.look()
    assert told == [{"type": "couch.state", "playing": True, "game": "retro", "seat": False,
                     "conversation_id": cid}]

    # its game is over for the pages only at the second look in a row that finds none: a
    # moment's lost connection keeps the couch open
    helper.plays(GUEST, yours=False)
    await banner.look()
    assert len(told) == 1
    await banner.look()
    assert told[1:] == [{"type": "couch.state", "playing": False, "game": None, "seat": False,
                         "conversation_id": None}]

    await banner.off()
    assert len(told) == 2, "switched off while it plays nothing: nothing to tell"
    helper.plays(OURS)
    await banner.look()
    await banner.off()
    assert [t["playing"] for t in told] == [True, False, True, False]
    assert "/watch/now.json" not in helper.seen


async def test_the_conversation_is_the_newest_act_or_start_naming_the_session(store):
    first = await conversations.create(store, "first")
    second = await conversations.create(store, "second")
    other = await conversations.create(store, "other")

    def found():
        return store.read(lambda c: watch.played_from(c, OURS))

    assert await found() is None
    await _calls(store, (first, "play__start", "2026-03-11T10:00:00Z", None, json.dumps({"session": OURS})))
    assert await found() == first
    # act's session_id as play.py cleans it; a call that names another session, a look and
    # arguments that are not JSON change nothing
    await _calls(store,
                 (second, "play__act", "2026-03-11T10:00:05Z", json.dumps({"session_id": f" #{OURS} "}), None),
                 (other, "play__act", "2026-03-11T10:00:06Z", json.dumps({"session_id": GUEST}), None),
                 (other, "play__look", "2026-03-11T10:00:07Z", json.dumps({"session_id": OURS}), None),
                 (other, "play__act", "2026-03-11T10:00:08Z", "{not json", "not json either"))
    assert await found() == second
    await _calls(store, (first, "play__start", "2026-03-11T10:00:09Z", None, json.dumps({"session": OURS})))
    assert await found() == first


def _app(store, cfg) -> FastAPI:
    app = FastAPI()
    app.state.services = Services(cfg=cfg, store=store)
    install_error_handler(app)
    app.include_router(couch_api.router)
    return app


def test_the_games_numbers_carry_the_players_names():
    said = "self_hp=91 | opp_phase=recovery | opp_busy_f=28 | distance=1934 | p1_rounds=1"
    assert watch._numbers(said, ["Joe", "Mia"], 1) == (
        "Mia hp=91 | Joe phase=recovery | Joe busy f=28 | distance=1934 | Joe rounds=1")
    assert watch._numbers(said, ["Mia", "the computer"], 0).startswith("Mia hp=91 | the computer phase=")
    assert watch._numbers(said, [], 0) == said, "a game started without names"
    assert watch._numbers(None, ["Joe", "Mia"], 1) is None


async def test_the_routes_proxy_the_watch_its_frame_and_its_replay(store, cfg, helper):
    cid = await conversations.create(store, "a quiet evening")
    await _calls(store, (cid, "play__act", "2026-03-11T10:00:00Z", json.dumps({"session_id": OURS}), None))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=_app(store, cfg)),
                                 base_url="http://test") as c:
        status = (await c.get("/api/couch/status")).json()
        assert status == {"playing": False, "game": None, "seat": False, "conversation_id": None}
        now = (await c.get("/api/couch")).json()
        assert now["playing"] is False and now["conversation_id"] is None and now["events"] == []
        assert (await c.get("/api/couch/frame")).status_code == 404
        assert (await c.get("/api/couch/replay")).status_code == 404

        helper.plays(OURS)
        helper.seen.clear()
        assert (await c.get("/api/couch/status")).json() == {
            "playing": True, "game": "retro", "seat": False, "conversation_id": cid}
        assert helper.seen == ["/health"], "the status never marks the user as watching"

        now = (await c.get("/api/couch")).json()
        assert now == {
            "playing": True, "game": "retro", "role": "GBA:demo-quest.gba", "seat": False,
            "system": "GBA", "step": 7, "since_s": 4.5,
            "action": "press:a", "reason": "open the door", "wake": None, "events": ["hit the slime"],
            "signals": "hp 12 | foe 4", "ram": "x 10 | y 20", "has_frame": True, "digest": None,
            "clip_step": None, "conversation_id": cid, "talk": []}
        assert helper.seen[-1] == "/watch/now.json"
        helper.mode = "coop"
        assert (await c.get("/api/couch")).json()["seat"] is True

        assert (await c.get("/api/couch/replay")).status_code == 404
        helper.clip_step = 7
        replay = await c.get("/api/couch/replay")
        assert replay.json() == {"step": 7, "fps": 30.0, "frames": ["AAA=", "BBB="]}

        assert (await c.get("/api/couch/frame?step=7")).status_code == 404
        helper.frame = b"\x89PNG a frame"
        frame = await c.get("/api/couch/frame?step=7")
        assert frame.status_code == 200 and frame.content == b"\x89PNG a frame"
        assert frame.headers["content-type"] == "image/png"

        # a guest's game: nothing of it shows, though the helper would answer
        helper.plays(GUEST, yours=False)
        assert (await c.get("/api/couch/status")).json()["playing"] is False
        assert (await c.get("/api/couch")).json()["playing"] is False
        assert (await c.get("/api/couch/frame?step=8")).status_code == 404
        assert (await c.get("/api/couch/replay")).status_code == 404

        helper.down = True
        assert (await c.get("/api/couch/status")).json()["playing"] is False
        assert (await c.get("/api/couch")).json()["playing"] is False


async def _said(store, cid: str, *rows: tuple) -> dict[str, int]:
    """Messages of `cid` (role, author, content, reasoning, created_at, sent); `sent`: it
    came as the user's intercom message, which is made for it. -> those intercom ids, by
    content."""
    def fn(c):
        ids = {}
        for role, author, content, reasoning, at, sent in rows:
            iid = None
            if sent:
                iid = ids[content] = c.execute(
                    "INSERT INTO intercom(created_at, from_addr, to_addr, kind, text) "
                    "VALUES(?, 'user', ?, 'message', ?) RETURNING id",
                    (at, f"agent:{cid}", content)).fetchone()[0]
            c.execute("INSERT INTO messages(id, conversation_id, role, author, content, reasoning, "
                      "intercom_id, created_at) VALUES(?, ?, ?, ?, ?, ?, ?, ?)",
                      (new_id(), cid, role, author, content, reasoning, iid, at))
        return ids
    return await store.write(fn)


async def test_the_couch_shows_both_sides_of_its_chat(store, cfg, helper, clock, monkeypatch):
    monkeypatch.setattr(watch, "_now", lambda: clock.at)
    cid = await conversations.create(store, "a quiet evening")
    other = await conversations.create(store, "another chat")
    # its play__act: a step without words
    await _calls(store, (cid, "play__act", clock.iso(-1500), json.dumps({"session_id": OURS}), None))
    moves = [("user", "user", f"Move {n}?", None, clock.iso(-1400 + 100 * n), False) if n % 2 else
             ("assistant", "model", f"Move {n} it is.", None, clock.iso(-1400 + 100 * n), False)
             for n in range(10)]
    long = "Take the long way round the lake. " * 25
    ids = await _said(
        store, cid,
        ("user", "user", "Which way to the tower?", None, clock.iso(-1801), False),
        *moves,
        ("assistant", "model", "", "The slime is slow, so I go round it.", clock.iso(-120), False),
        ("tool", "model", "WATCHING: you are watched. HP 12.", None, clock.iso(-119), False),
        ("user", "intercom", "A note from the guard.", None, clock.iso(-110), False),
        ("assistant", "model", "  \n ", None, clock.iso(-100), False),
        ("user", "user", long, None, clock.iso(-90), False),
        ("assistant", "model", "Upstairs,\nthen the bridge.", "First the key.", clock.iso(-60), False),
        ("user", "user", "Mind the bats!", None, clock.iso(-5), True))
    await _said(store, other, ("user", "user", "Not on the couch.", None, clock.iso(-1), False))
    helper.plays(OURS)

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=_app(store, cfg)),
                                 base_url="http://test") as c:
        talk = (await c.get("/api/couch")).json()["talk"]
    # of the 13 lines of the last half hour the newest 12, oldest first: no step without
    # words, no reasoning, no tool result, nobody else's message
    assert [(t["by"], t["text"]) for t in talk] == [
        *(("user", f"Move {n}?") if n % 2 else ("agent", f"Move {n} it is.") for n in range(1, 10)),
        ("user", " ".join(long.split())[:watch.TALK_CHARS - 1].rstrip() + "…"),
        ("agent", "Upstairs, then the bridge."),
        ("user", "Mind the bats!")]
    assert len(talk) == watch.TALK_LINES
    assert talk[-1]["at"] == clock.iso(-5) and talk[-1]["intercom_id"] == ids["Mind the bats!"]
    assert talk[0]["intercom_id"] is None and len({t["id"] for t in talk}) == len(talk)

    # it walks its index back from the newest message, with no sort of its own
    plan = " ".join(r[3] for r in await store.read(lambda c: c.execute(
        f"EXPLAIN QUERY PLAN {watch.TALK_SQL}", (cid, clock.iso(), watch.TALK_LINES)).fetchall()))
    assert "messages_conv" in plan and "TEMP B-TREE" not in plan


async def test_the_quick_voices_lines_show_in_the_chat_in_their_place(store, cfg, helper, clock,
                                                                    monkeypatch):
    monkeypatch.setattr(watch, "_now", lambda: clock.at)
    cid = await conversations.create(store, "a quiet evening")
    await _calls(store, (cid, "play__act", clock.iso(-300), json.dumps({"session_id": OURS}), None))
    await _said(store, cid, ("user", "user", "Mind the bats!", None, clock.iso(-30), True),
                ("assistant", "model", "Got them.", None, clock.iso(-5), False))
    await store.write(lambda c: (quick.add(c, cid, "Bats, ugh.", clock.iso(-20), "message"),
                                 quick.add(c, cid, "Too old to show.", clock.iso(-1900), "round")))
    helper.plays(OURS)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=_app(store, cfg)),
                                 base_url="http://test") as c:
        talk = (await c.get("/api/couch")).json()["talk"]
    assert [(t["by"], t["text"], t["intercom_id"] is None) for t in talk] == [
        ("user", "Mind the bats!", False), ("quick", "Bats, ugh.", True),
        ("agent", "Got them.", True)]
