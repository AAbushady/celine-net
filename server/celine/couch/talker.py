"""The quick voice: while the agent plays a game of its own, a quick model call says one
short line on the couch while its game turn goes on, since that turn takes minutes between
words. The agent designed it; its rules:

1. It answers what the user writes while the game turn runs, a few words each time (the
   messages that came together get one line). When a round ends (a game result whose
   PACE, EVENTS or TALLY line names the sensor's round_won or round_lost) while the user
   watches (the result opens with WATCHING:), it may react, at most once a round, and
   may answer with SKIP: then nothing shows.
2. It reacts and never measures, never narrates the move and writes no essay
   (talker.md, TOKENS). A line holding a number that is in none of its inputs is dropped
   and logged, never shown (`unsourced`). A line for the user that comes after the agent's
   own words to them is dropped too: the game turn answered first.
3. Its inputs: the agent's persona and talk (its row), its rules (talker.md, editable
   on Settings, Prompts), the conversation's newest RESULTS game results (their moves,
   reasons and first lines), the couch's chat (watch.talk) and what it answers. No
   notebook, no tools, no other memory.
4. Its lines are rows of their own (quick.py): the couch shows them in their own
   register, and the agent's next game step lists them as its quick voice's words
   (skills/play.py Play._heard). They are never words of the conversation's transcript.

One call each, on the conversation's chat model: thinking off, interactive and first in
its priority, at most TOKENS tokens, dropped after STALE seconds. It looks every EVERY
seconds while the banner says the agent plays (watch.Banner) and the conversation it
plays from has a live turn, one call at a time, so what comes during a call is answered
together at the next look. Settings, the agent's page, Behaviour: Quick voice (general
`quick_voice`) and Round reactions (`quick_reactions`); with Quick voice off it asks
nothing."""
from __future__ import annotations

import json
import logging
import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

import anyio

from .. import prompts
from ..backends.base import BackendError
from ..backends.queue import Priority
from ..core.ids import iso
from ..core.services import Services
from ..core.statuses import LIVE_TURNS_SQL
from ..settings.thinking import OFF
from ..skills import play
from ..turns.compact import complete, one_line
from . import quick, watch

log = logging.getLogger(__name__)

EVERY = 1.0                         # seconds between two looks while it plays
FRESH = timedelta(seconds=90)       # a message older than this is past its moment
STALE = 90.0                        # seconds a line may take, its wait for the model included
SECONDS = 30.0                      # seconds of the model's own work
TOKENS = 80                         # the most tokens of one line
RESULTS = 3                         # the newest game results it reads
RESULT_LINES = 8                    # the first lines of each it reads
LINE_CHARS = 200                    # each line it reads cut to this many characters
SAID_CHARS = 600                    # each message it answers cut to this many characters
SKIP = "skip"                       # its answer to a round end worth no word: nothing shows
LABEL = "Quick voice"               # who its calls are for in the model queue
ROUND = re.compile(r"\b(round_won|round_lost)\b")
EVENT_LINES = ("PACE:", "EVENTS:", "TALLY:")     # where a game result names its events
NUMBER = re.compile(r"\d+")
# what it reads, before each part (talker.md names them)
GAME_HEAD = "Your last moves, the newest last:"
CHAT_HEAD = "The chat on the couch, the newest last:"
WROTE_HEAD = "{user} wrote just now:"
ROUND_HEAD = "The round just ended. The game says:"

LIVE_SQL = (f"SELECT id, created_at FROM turns WHERE conversation_id = ? AND state IN "
            f"{LIVE_TURNS_SQL} ORDER BY created_at LIMIT 1")
# the user's own messages to the conversation with ids in (?, ?], sent after its turn
# began and fresh: the intercom's key walked from the last look
SAID_SQL = ("SELECT i.id, i.text, i.created_at FROM intercom i WHERE i.id > ? AND i.id <= ? "
            "AND i.from_addr = 'user' AND i.kind = 'message' AND i.due_at IS NULL AND "
            "i.cancelled_at IS NULL AND trim(i.text) <> '' AND i.created_at > ? AND "
            "i.created_at >= ? AND EXISTS (SELECT 1 FROM intercom_deliveries d WHERE "
            "d.intercom_id = i.id AND d.conversation_id = ?) ORDER BY i.id")
_GAME = ",".join("?" * len(play.GAME_STEPS))
_RESULT = ("SELECT tc.id, tc.name, tc.arguments, tc.started_at, tc.finished_at, r.content "
           "FROM tool_calls tc JOIN messages m ON m.id = tc.message_id "
           "JOIN messages r ON r.id = tc.result_message_id "
           f"WHERE tc.name IN ({_GAME}) AND tc.started_at >= ? AND m.conversation_id = ? ")
NEW_SQL = _RESULT + "AND tc.finished_at > ? ORDER BY tc.finished_at"
NEWEST_SQL = _RESULT + "ORDER BY tc.started_at DESC LIMIT ?"
# the agent's own words in the conversation after a time
SPOKE_SQL = ("SELECT 1 FROM messages WHERE conversation_id = ? AND created_at > ? AND "
             "role = 'assistant' AND author = 'model' AND trim(content, char(32, 9, 10, 13)) <> '' "
             "LIMIT 1")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def ends(content: str | None) -> list[str]:
    """A game result's lines that name its events (EVENT_LINES) when one of them names a
    round's end; else none."""
    lines = [line.strip() for line in (content or "").splitlines()
             if line.lstrip().startswith(EVENT_LINES)]
    return lines if any(ROUND.search(line) for line in lines) else []


def watched(content: str | None) -> bool:
    """The game result says the user watches (the helper opens it with WATCHING:)."""
    return any(line.startswith("WATCHING:") for line in (content or "").splitlines())


def unsourced(text: str, inputs: str) -> list[str]:
    """The numbers of `text` that are in none of its inputs."""
    known = set(NUMBER.findall(inputs))
    return [n for n in NUMBER.findall(text) if n not in known]


def silent(text: str | None) -> bool:
    """It said nothing: no words, or SKIP alone."""
    t = (text or "").strip()
    return not t or t.strip(".!").strip().lower() == SKIP


@dataclass
class _Mark:
    """What it read of one conversation: the intercom's newest message at its last look,
    the newest game result it read (when its call started and finished), and whether the
    next round end is a new round (the last result it read named none)."""
    heard: int
    started: str
    finished: str
    armed: bool


def _results(c: sqlite3.Connection, cid: str, since: str, most: int) -> list[sqlite3.Row]:
    """The newest `most` game results of `cid` whose call started from `since` on, newest
    first."""
    return c.execute(NEWEST_SQL, (*play.GAME_STEPS, since, cid, most)).fetchall()


def _first(c: sqlite3.Connection, cid: str, turn_at: str) -> _Mark:
    """Its first look at `cid`: the game results there already are read, and the messages
    it answered before (a restart) stay answered."""
    newest = _results(c, cid, turn_at, 1)
    if not newest:
        return _Mark(quick.answered(c, cid), turn_at, turn_at, True)
    r = newest[0]
    return _Mark(quick.answered(c, cid), r["started_at"], r["finished_at"], not ends(r["content"]))


def _args(arguments: str | None) -> dict[str, Any]:
    try:
        args = json.loads(arguments or "{}")
    except ValueError:
        return {}
    return args if isinstance(args, dict) else {}


def _move(r: sqlite3.Row, user: str) -> str:
    """One game result as it reads it: the move and its reason, then the result's first
    RESULT_LINES lines (not the lines Play._heard opened it with, nor its ACTIONS and
    WATCHING lines)."""
    args = _args(r["arguments"])
    move = str(args.get("action") or "") if r["name"] == "play__act" else ""
    head = f"- {one_line(move or r['name'].removeprefix('play__'), LINE_CHARS)}"
    if reason := str(args.get("reason") or "").strip():
        head += f" (your reason: {one_line(reason, LINE_CHARS)})"
    lines = [one_line(line, LINE_CHARS) for line in (r["content"] or "").splitlines()
             if line.strip() and not line.startswith(("ACTIONS:", "WATCHING:"))
             and not play.opened(line, user)][:RESULT_LINES]
    return "\n".join([head, *(f"  {line}" for line in lines)])


def _request(c: sqlite3.Connection, cfg: Any, cid: str, said: list[sqlite3.Row],
             round_lines: list[str], at: datetime) -> tuple[str, str]:
    """(the system prompt, what it reads): its rules (talker.md), then its persona and talk;
    the newest game results, the couch's chat and what it answers."""
    agent = getattr(cfg, "agent", None)
    system = "\n\n".join(p for p in (
        prompts.fill(cfg, __file__, "talker.md").strip(),
        cfg.substitute(agent.persona).strip() if agent is not None else "",
        cfg.substitute(agent.talk_text).strip() if agent is not None else "") if p)
    parts: list[str] = []
    if results := _results(c, cid, iso(at - watch.TALK_WINDOW), RESULTS):
        parts.append("\n".join([GAME_HEAD, *(_move(r, cfg.user) for r in reversed(results))]))
    answering = {s["id"] for s in said}
    who = {"user": cfg.user, "agent": "You", "quick": "You (quick voice)"}
    if chat := [line for line in watch.talk(c, cid, at) if line["intercom_id"] not in answering]:
        parts.append("\n".join([CHAT_HEAD, *(f"{who[line['by']]}: {line['text']}" for line in chat)]))
    if said:
        parts.append("\n".join([WROTE_HEAD.format(user=cfg.user),
                                *(f'"{one_line(s["text"], SAID_CHARS)}"' for s in said)]))
    if round_lines:
        parts.append("\n".join([ROUND_HEAD, *round_lines]))
    return system, "\n\n".join(parts)


class Talker:
    """The quick voice of the conversation the agent plays from (`banner.told`: watch.Banner's
    state as the pages last heard it)."""

    def __init__(self, services: Services, banner: Any):
        self.services = services
        self.banner = banner
        self.cid: str | None = None
        self.mark: _Mark | None = None

    async def run(self) -> None:
        """Every EVERY seconds while Playing is on."""
        while True:
            try:
                await self.look()
            except Exception:
                log.exception("quick voice failed", extra={"event": "couch.quick_failed"})
            await anyio.sleep(EVERY)

    async def look(self) -> None:
        """One look: what is new in the conversation it plays from, and a line for it."""
        cfg = self.services.cfg
        if not cfg.r("quick_voice"):
            return
        told = self.banner.told
        cid = told.get("conversation_id") if told.get("playing") else None
        if not cid:
            return
        if cid != self.cid:
            self.cid, self.mark = cid, None
        at = _now()
        reactions = bool(cfg.r("quick_reactions"))
        found = await self.services.store.read(lambda c: self._found(c, cid, at, reactions))
        if found is None:
            return
        said, result, round_lines = found
        if said or round_lines:
            await self._speak(cid, said, result, round_lines, at)

    def _found(self, c: sqlite3.Connection, cid: str, at: datetime, reactions: bool
               ) -> tuple[list[sqlite3.Row], sqlite3.Row | None, list[str]] | None:
        """(the user's messages to answer, the game result with a new round's end and its
        lines about it), the mark moved past both; None while `cid` has no live turn."""
        turn = c.execute(LIVE_SQL, (cid,)).fetchone()
        if turn is None:
            return None
        if self.mark is None:
            self.mark = _first(c, cid, turn["created_at"])
        mark = self.mark
        top = c.execute("SELECT max(id) FROM intercom").fetchone()[0] or 0
        said = c.execute(SAID_SQL, (mark.heard, top, turn["created_at"], iso(at - FRESH),
                                    cid)).fetchall()
        mark.heard = max(mark.heard, top)
        new_round = None
        for r in c.execute(NEW_SQL, (*play.GAME_STEPS, mark.started, cid, mark.finished)):
            ended = bool(ends(r["content"]))
            if ended and mark.armed:
                new_round = r
            mark.armed = not ended
            mark.started = max(mark.started, r["started_at"])
            mark.finished = max(mark.finished, r["finished_at"])
        if new_round is None or not reactions or not watched(new_round["content"]):
            return said, None, []
        return said, new_round, ends(new_round["content"])

    async def _speak(self, cid: str, said: list[sqlite3.Row], result: sqlite3.Row | None,
                     round_lines: list[str], at: datetime) -> None:
        """One call and its line, kept when it says something, every number in it is in
        its inputs and, for the user, the agent did not answer them first."""
        cfg, store = self.services.cfg, self.services.store
        kind = "message" if said else "round"
        about = {"conversation": cid, "kind": kind}
        system, ask = await store.read(lambda c: _request(c, cfg, cid, said, round_lines, at))
        backend = self.services.dispatcher.bound(
            cid, role="chat", priority=Priority.INTERACTIVE, thinking=OFF,
            body={"max_tokens": TOKENS}, fallback=False, lane=f"quick-{cid}", label=LABEL,
            first=True)
        if backend is None:
            log.warning("quick voice: no chat model", extra={"event": "couch.quick_failed", **about})
            return
        text: str | None = None
        try:
            with anyio.move_on_after(STALE) as late:
                text = await complete(backend, [{"role": "system", "content": system},
                                                {"role": "user", "content": ask}], SECONDS,
                                      errors=True)
        except BackendError as e:
            log.warning("quick voice: the model failed", extra={
                "event": "couch.quick_failed", "error": str(e)[:300], **about})
            return
        if late.cancelled_caught:
            log.info("quick voice: no line within its time", extra={"event": "couch.quick_stale", **about})
            return
        if silent(text):
            log.info("quick voice said nothing", extra={"event": "couch.quick_silent", **about})
            return
        line = text or ""
        if missing := unsourced(line, f"{system}\n{ask}"):
            log.warning("quick voice line dropped: a number in none of its inputs",
                        extra={"event": "couch.quick_dropped", "numbers": missing, **about})
            return
        event = ", ".join(sorted(set(ROUND.findall("\n".join(round_lines))))) or None

        def keep(c: sqlite3.Connection) -> str | None:
            if said and c.execute(SPOKE_SQL, (cid, said[-1]["created_at"])).fetchone():
                return None
            return quick.add(c, cid, line, iso(_now()), kind,
                             intercom_ids=[s["id"] for s in said],
                             tool_call_id=result["id"] if result is not None else None,
                             event=event)
        if await store.write(keep) is None:
            log.info("quick voice line dropped: the agent answered first",
                     extra={"event": "couch.quick_late", **about})
            return
        log.info("quick voice said a line", extra={"event": "couch.quick_said", **about})
