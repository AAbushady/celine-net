"""The game helper as the couch sees it, with the app's key.

/health says whether the game the helper runs is the app's own (`yours`): a guest's game
is never shown. Asked every EVERY seconds while Playing is on, it is the banner's state
(`state`), told to every page when it changes (Banner). /watch/now.json marks the user as
watching for a while, and the agent's game turns then open with a line saying so: it is
asked only for a page that has the couch open (GET /api/couch), never from a loop here.
The frame and the replay mark nothing. A helper that is off, does not answer or answers
with an error is "not playing", quietly. Beside the game the couch shows the chat of the
conversation it plays from (`talk`), its quick voice's lines in it (talker.py)."""
from __future__ import annotations

import logging
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any

import anyio
import httpx

from ..core.event_types import COUCH_STATE
from ..core.ids import iso
from ..core.store import Store
from ..settings import features, services as services_mod
from ..skills import play
from ..turns.compact import one_line
from . import quick

log = logging.getLogger(__name__)

EVERY = 3.0             # seconds between two looks at /health for the banner
HEALTH_READ = 2.5       # seconds; /health answers at once
WATCH_READ = 10.0       # seconds for the watch view and the frame
REPLAY_READ = 30.0      # seconds for a replay: up to 300 JPEG frames
TALK_LINES = 12         # the most lines of its chat the couch shows
TALK_WINDOW = timedelta(minutes=30)     # how far back they go
TALK_CHARS = 600        # each line cut to this many characters

NOT_PLAYING: dict[str, Any] = {"playing": False, "game": None, "seat": False, "conversation_id": None}

# the session a call names: act's session_id as play.py's _clean_id reads it (whitespace and
# a leading "#" off), start's as its result's display holds it
_NAMED = {
    "play__act": "ltrim(trim(CASE WHEN json_valid(t.arguments) THEN json_extract(t.arguments, '$.session_id') "
                 "END, char(32, 9, 10, 13)), '#')",
    "play__start": "CASE WHEN json_valid(t.display) THEN json_extract(t.display, '$.session') END",
}


def played_from(c: sqlite3.Connection, sid: str) -> str | None:
    """The conversation the agent plays session `sid` from: that of the newest play__act or
    play__start call that names it, or None. One query per tool, each walking its index
    (tool_calls_name) from the newest call to the first that names it."""
    found = []
    for name, named in _NAMED.items():
        row = c.execute(
            "SELECT t.started_at, m.conversation_id FROM tool_calls t JOIN messages m ON m.id = t.message_id "
            f"WHERE t.name = ? AND {named} = ? ORDER BY t.started_at DESC LIMIT 1", (name, sid)).fetchone()
        if row is not None:
            found.append((row[0] or "", row[1]))
    return max(found)[1] if found else None


# the newest lines first: messages_conv walked back from the newest message, no sort
TALK_SQL = ("SELECT id, role, content, created_at, intercom_id FROM messages "
            "WHERE conversation_id = ? AND created_at >= ? "
            "AND trim(content, char(32, 9, 10, 13)) <> '' "
            "AND (role = 'assistant' OR (role = 'user' AND author = 'user')) "
            "ORDER BY created_at DESC LIMIT ?")


def talk(c: sqlite3.Connection, cid: str, at: datetime) -> list[dict[str, Any]]:
    """The chat of conversation `cid` at time `at`, oldest first: the user's own messages,
    the agent's text (its steps without words and its reasoning stay out) and its quick
    voice's lines (quick.py, `by` "quick"), from the last TALK_WINDOW, at most TALK_LINES,
    each cut to TALK_CHARS. One query for the messages (TALK_SQL), one for the lines."""
    since = iso(at - TALK_WINDOW)
    said = [{"id": r["id"], "by": "user" if r["role"] == "user" else "agent",
             "text": one_line(r["content"], TALK_CHARS), "at": r["created_at"],
             "intercom_id": r["intercom_id"]}
            for r in c.execute(TALK_SQL, (cid, since, TALK_LINES)).fetchall()]
    said += [{"id": q["id"], "by": "quick", "text": one_line(q["text"], TALK_CHARS),
              "at": q["at"], "intercom_id": None} for q in quick.recent(c, cid, since, TALK_LINES)]
    return sorted(said, key=lambda line: line["at"])[-TALK_LINES:]


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _played(c: sqlite3.Connection, sid: str) -> tuple[str | None, list[dict[str, Any]]]:
    """The conversation it plays session `sid` from, and its chat."""
    cid = played_from(c, sid)
    return cid, talk(c, cid, _now()) if cid is not None else []


async def _get(cfg: Any, path: str, read: float) -> httpx.Response | None:
    """GET `path` on the game helper; None when it did not answer."""
    at = play.address(cfg)
    try:
        async with services_mod.client(cfg, play.SERVICE, read) as client:
            return await client.get(at + path)
    except httpx.HTTPError:
        return None


async def _answer(cfg: Any, path: str, read: float) -> dict[str, Any] | None:
    """The helper's JSON object at `path`; None while Playing is off, or when it did not
    answer, refused or answered something else."""
    if not features.on(cfg, "play"):
        return None
    r = await _get(cfg, path, read)
    if r is None or r.status_code != 200:
        return None
    try:
        data = r.json()
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def _text(v: Any) -> str | None:
    return v if isinstance(v, str) and v else None


# the game's numbers by their names: p1_hp is Port 1's, self_hp the agent's, opp_hp the other's
SIDE = re.compile(r"\b(p1|p2|self|opp)_(\w+?)=")


def _numbers(v: Any, players: list[str], agent: int) -> str | None:
    """The game's numbers with the players' names for its sides ("Sam hp=91"); as they came
    for a game started without names. `agent`: the agent's place in `players`."""
    text = _text(v)
    if text is None or len(players) != 2 or not all(players):
        return text
    who = {"p1": players[0], "p2": players[1], "self": players[agent], "opp": players[1 - agent]}
    return SIDE.sub(lambda m: f"{who[m[1]]} {m[2].replace('_', ' ')}=", text)


def _int(v: Any) -> int | None:
    return v if isinstance(v, int) and not isinstance(v, bool) else None


def _number(v: Any) -> float | None:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


async def _ours(cfg: Any) -> dict[str, Any] | None:
    """The helper's /health while the game it runs is the app's own, else None."""
    h = await _answer(cfg, "/health", HEALTH_READ)
    return h if h is not None and h.get("yours") is True and _text(h.get("session_id")) else None


def _seat(h: dict[str, Any]) -> bool:
    """The game of a /health or /watch/now.json is co-op: Port 1 is the user's (seat.py)."""
    return h.get("mode") == "coop"


async def seat(cfg: Any) -> str | None:
    """The session of the app's own game whose Port 1 the user can take, or None."""
    h = await _ours(cfg)
    return h["session_id"] if h is not None and _seat(h) else None


async def state(cfg: Any, store: Store) -> dict[str, Any]:
    """The banner's state: the agent plays a game of its own on the helper now, which,
    whether the user can play with it, and the conversation it plays from. /health only:
    nobody is marked as watching."""
    h = await _ours(cfg)
    if h is None:
        return NOT_PLAYING
    sid = h["session_id"]
    return {"playing": True, "game": _text(h.get("game")), "seat": _seat(h),
            "conversation_id": await store.read(lambda c: played_from(c, sid))}


async def now(cfg: Any, store: Store) -> dict[str, Any] | None:
    """The agent's game as the couch shows it (the helper's /watch/now.json, which marks
    the user as watching), with the conversation it plays from and its chat; None while it
    plays none of its own."""
    w = await _answer(cfg, "/watch/now.json", WATCH_READ)
    sid = _text(w.get("sid")) if w is not None else None
    if w is None or w.get("playing") is not True or w.get("yours") is not True or sid is None:
        return None
    cid, said = await store.read(lambda c: _played(c, sid))
    events, names = w.get("events"), w.get("players")
    players = [n for n in names if isinstance(n, str)] if isinstance(names, list) else []
    agent = 1 if w.get("mode") == "coop" else 0
    return {
        "playing": True,
        "game": _text(w.get("game")),
        "role": _text(w.get("role")),
        "seat": _seat(w),
        "system": _text(w.get("system")),
        "step": _int(w.get("step")),
        "since_s": _number(w.get("since_s")),
        "action": _text(w.get("action")),
        "reason": _text(w.get("reason")),
        "wake": _text(w.get("wake")),
        "events": [e for e in events if isinstance(e, str)] if isinstance(events, list) else [],
        "signals": _numbers(w.get("signals"), players, agent),
        "ram": _numbers(w.get("ram"), players, agent),
        "has_frame": w.get("has_frame") is True,
        "digest": _text(w.get("digest")),
        "clip_step": _int(w.get("clip_step")),
        "conversation_id": cid,
        "talk": said,
    }


async def frame(cfg: Any) -> bytes | None:
    """The agent's game's frame now (PNG), or None: none, or not its game."""
    if await _ours(cfg) is None:
        return None
    r = await _get(cfg, "/watch/frame.png", WATCH_READ)
    return r.content if r is not None and r.status_code == 200 else None


async def replay(cfg: Any) -> dict[str, Any] | None:
    """The replay of the agent's last move ({step, fps, frames}: base64 JPEG frames), or
    None: none yet, or not its game."""
    if await _ours(cfg) is None:
        return None
    clip = await _answer(cfg, "/watch/clip.json", REPLAY_READ)
    if clip is None:
        return None
    step, fps, frames = _int(clip.get("step")), _number(clip.get("fps")), clip.get("frames")
    if step is None or fps is None or fps <= 0 or not isinstance(frames, list) \
            or not all(isinstance(f, str) for f in frames):
        return None
    return {"step": step, "fps": fps, "frames": frames}


class Banner:
    """What every page was told last (couch.state), so a page hears each change once. It
    starts at not playing: a page loads the state itself (GET /api/couch/status). A game
    that was playing ends for the pages only after MISSES looks in a row find none, so a
    moment's lost connection to the helper leaves the couch open."""

    MISSES = 2

    def __init__(self, cfg: Any, store: Store):
        self.cfg, self.store = cfg, store
        self.told: dict[str, Any] = NOT_PLAYING
        self.missed = 0

    def tell(self, now: dict[str, Any]) -> None:
        if now != self.told:
            self.told = now
            self.store.emit_global({"type": COUCH_STATE, **now})

    async def look(self) -> None:
        now = await state(self.cfg, self.store)
        if now["playing"] or not self.told["playing"]:
            self.missed = 0
            self.tell(now)
            return
        self.missed += 1
        if self.missed >= self.MISSES:
            self.missed = 0
            self.tell(now)

    async def run(self) -> None:
        """Every EVERY seconds while Playing is on."""
        while True:
            try:
                await self.look()
            except Exception:
                log.exception("couch state not read", extra={"event": "couch.state_failed"})
            await anyio.sleep(EVERY)

    async def off(self) -> None:
        """Playing was switched off: the pages hear that it plays nothing."""
        self.tell(NOT_PLAYING)
