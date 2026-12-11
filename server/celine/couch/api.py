"""The couch over HTTP: the banner's state, the agent's game as the couch shows it, its
frame and the replay of its last move (watch.py). Only a game of the agent's own is shown."""
from __future__ import annotations

from typing import Literal

from fastapi import APIRouter
from fastapi.responses import Response
from pydantic import Field

from ..core.dto import Answer
from ..core.route_params import TheConfig, TheStore
from ..errors import NotFound
from . import watch

router = APIRouter(prefix="/api")


class CouchState(Answer):
    """Whether the agent plays a game of its own on the game helper now (the banner); the
    same as the event couch.state."""
    playing: bool
    game: str | None
    seat: bool = Field(description="a co-op game: the user can play Port 1 (seat.py)")
    conversation_id: str | None = Field(description="the conversation it plays from")


class CouchLine(Answer):
    """One line of the chat in the conversation it plays from: a message of the user's,
    the agent's text or a line of its quick voice (talker.py, never in the transcript),
    cut to watch.TALK_CHARS characters."""
    id: str
    by: Literal["user", "agent", "quick"]
    text: str
    at: str = Field(description="when it landed in the conversation, or its quick voice said it")
    intercom_id: int | None = Field(description="the intercom message it came as: the send's "
                                                "intercom_id for a message of the user's")


class CouchNow(Answer):
    """The agent's game as the couch shows it; `playing` false and the rest empty while it
    plays none of its own."""
    playing: bool
    game: str | None
    role: str | None
    seat: bool = Field(description="a co-op game: the user can play Port 1 (seat.py)")
    system: str | None = Field(description="the console it is for, such as PS1 or GBA: which "
                                           "buttons Port 1 has")
    step: int | None = Field(description="its move: one per action it took")
    since_s: float | None = Field(description="seconds since its last move")
    action: str | None = Field(description="its last move")
    reason: str | None = Field(description="its reason for its last move")
    wake: str | None = Field(description="what handed control back to it")
    events: list[str] = Field(description="the last plays, oldest first")
    signals: str | None = Field(description="the game's signals, ' | ' between two")
    ram: str | None = Field(description="the game's numbers, ' | ' between two")
    has_frame: bool = Field(description="the game has a picture (frame); else `digest`")
    digest: str | None = Field(description="the game as text, for a game with no picture")
    clip_step: int | None = Field(description="the move whose replay is kept")
    conversation_id: str | None = Field(description="the conversation it plays from")
    talk: list[CouchLine] = Field(description="the chat there, oldest first: the last "
                                              "TALK_LINES of the last TALK_WINDOW (watch.py)")


NOT_PLAYING_NOW = CouchNow(
    playing=False, game=None, role=None, seat=False, system=None, step=None, since_s=None, action=None, reason=None,
    wake=None, events=[], signals=None, ram=None, has_frame=False, digest=None, clip_step=None,
    conversation_id=None, talk=[])


class CouchReplay(Answer):
    """The agent's last move, every second frame of it."""
    step: int = Field(description="the move it replays")
    fps: float = Field(description="frames per second to play it at")
    frames: list[str] = Field(description="JPEG frames, base64")


@router.get("/couch/status")
async def couch_status(store: TheStore, cfg: TheConfig) -> CouchState:
    """The banner's state, from the helper's /health: nobody is marked as watching."""
    return CouchState(**await watch.state(cfg, store))


@router.get("/couch")
async def couch_now(store: TheStore, cfg: TheConfig) -> CouchNow:
    """The agent's game now. Each ask marks the user as watching for a while: the page
    asks only while it shows the couch."""
    now = await watch.now(cfg, store)
    return CouchNow(**now) if now is not None else NOT_PLAYING_NOW


@router.get("/couch/frame")
async def couch_frame(cfg: TheConfig) -> Response:
    """The agent's game's picture now (PNG). The page adds ?step= to ask again after a
    move."""
    png = await watch.frame(cfg)
    if png is None:
        raise NotFound("frame")
    return Response(png, media_type="image/png", headers={"Cache-Control": "no-store"})


@router.get("/couch/replay")
async def couch_replay(cfg: TheConfig) -> CouchReplay:
    """The replay of the agent's last move, kept while someone watches."""
    clip = await watch.replay(cfg)
    if clip is None:
        raise NotFound("replay")
    return CouchReplay(**clip)
