"""The agent's mind.

- The agent's own block: the `message_context` hook adds to the end of a new user message, once
  (the cache prefix never changes), its mood, its status and when it was set (so it sees
  one gone stale), the gap since the last talk, a new model and what is down. The time is not in it: the message's own stamp says when it was
  sent and the tail says now (clock.now_line). The block only when something in it
  changed since the last whole block on this branch that it still sees (its report's
  `state` in `message_context`, so it holds across a restart; a compaction or the
  history limit in between makes the next one whole), after a pause here or with an
  unfreeze; else nothing. Its first line is HEAD, as the legend at the top
  of its prompt names it (turns/legend.py). Only in its chats, missions and background
  jobs, and never with automatic context off (`conversations.auto_context`). The agent's notes
  come back in their own block, `[your memory]` (skills/recall.py).
- The agent's mood: the `moods` rows (append-only), each a word of PAD with a strength;
  a feeling moves the mood a third of its strength toward its point (MOVE), so one
  feeling dents a mood and only a run of them turns it, and `current_mood` decays toward
  its baseline by real hours (agent.toml), a baseline its
  pressing needs pull (skills/needs.py pull). After each finished chat turn the `small`
  role appraises the exchange: a feeling, and the needs it met or stirred; `mind__feel`
  in that turn wins over it, and outranks the appraisal's read of the turn before and any
  read it names by its time: such a read stays, overruled (`overruled_by`, with `was`, the
  feeling the agent says it was), and the mood and needs are worked out without it, but
  for a need the agent kept (`keep_needs`). The mood line names an appraisal's read by the turn it read,
  never by its reason: the appraiser names the feeling well and what it is about badly.
- The agent's needs (skills/needs.py): slow pressures under its mood. The block says the
  notable ones in felt words after its mood ("what pulls at you: ..."), the private one
  only in its chats.
- The agent's mood on screen: `mind__set_status(text)` sets the 1 to 24 emojis or the kaomoji next
  to its name in the chat head (kv `mood`, GET /api/agent/mood, global event `mood`). One
  set outside a chat goes when that conversation's turn ends, one in a routine's run when
  the run ends (clear_after, run_ended).
- The agent's thoughts: `mind__think(text)` appends "- HH:MM text" to thoughts/<date>.md in its
  notebook.
"""
from __future__ import annotations

import functools
import json
import logging
import math
import re
import sqlite3
import tomllib
from datetime import datetime, timedelta, timezone
from typing import Annotated, Literal

from .. import prompts
from ..core.ids import clock, iso, now
from . import ToolContext, ToolResult, guide, needs, tool, described
from .places import offered
from ..clock import zone
from ..core.event_types import MOOD
from ..guard import awareness

log = logging.getLogger("celine.skills.mind")

APPRAISE_SECONDS = 30.0
APPRAISE_FRESH = 300.0     # an appraisal that waited longer (an outage) is dropped
FEELING_MAX = 80           # characters of a feeling in its own words (mind__feel)
OVERRULE_HOURS = 24        # how far back mind__feel can name an appraisal's read by its time
QUOTE_SHOWN = 120          # characters of the words an appraisal rests on, kept in its why
HALF_LIFE_H = 6.0
BASELINE = (0.2, 0.2, 0.3)
MOVE = 1 / 3        # of a feeling's strength: how far it moves the mood toward its point
GAP_HERE_H, GAP_ANYWHERE_H = 1, 6
GAP_STEPS_H = (12, 24, 48, 96, 168)
HEAD = "[your mind]"       # the block's first line (turns/legend.py)

# emotion word -> (pleasure, arousal, dominance), after ALMA's OCC to PAD table
PAD: dict[str, tuple[float, float, float]] = {
    "jealous": (-0.5, 0.6, 0.3), "hurt": (-0.6, 0.3, -0.5), "angry": (-0.5, 0.6, 0.6),
    "annoyed": (-0.4, 0.3, 0.3), "bored": (-0.3, -0.6, -0.2), "lonely": (-0.5, -0.3, -0.5),
    "anxious": (-0.4, 0.6, -0.5), "embarrassed": (-0.4, 0.4, -0.6),
    "proud": (0.4, 0.3, 0.3), "happy": (0.6, 0.4, 0.3), "excited": (0.6, 0.7, 0.3),
    "affectionate": (0.6, 0.3, 0.1), "grateful": (0.4, 0.2, -0.3),
    "relieved": (0.2, -0.3, 0.4), "curious": (0.3, 0.5, 0.2), "smug": (0.4, 0.1, 0.6),
    "sad": (-0.6, -0.3, -0.4), "guilty": (-0.4, 0.1, -0.5), "content": (0.5, -0.3, 0.2),
    "tender": (0.5, -0.1, 0.0), "longing": (0.0, 0.4, -0.3), "flustered": (0.2, 0.6, -0.4),
    "wistful": (-0.1, -0.3, -0.2),
}
Emotion = Literal["jealous", "hurt", "angry", "annoyed", "bored", "lonely", "anxious",
                  "embarrassed", "proud", "happy", "excited", "affectionate",
                  "grateful", "relieved", "curious", "smug", "sad", "guilty", "content",
                  "tender", "longing", "flustered", "wistful"]
# the PAD octant a mood is in: signs of (pleasure, arousal, dominance)
OCTANTS = {(1, 1, 1): "lively", (1, 1, 0): "clingy", (1, 0, 1): "relaxed",
           (1, 0, 0): "soft", (0, 1, 1): "irritable", (0, 1, 0): "anxious",
           (0, 0, 1): "cold", (0, 0, 0): "bored"}



# ---- mood ---------------------------------------------------------------------------------

def _at(v) -> datetime:
    return v if isinstance(v, datetime) else datetime.fromisoformat(v)


def _toward(m, base, hours: float, half_life_h: float):
    k = 0.5 ** (max(0.0, hours) / half_life_h)
    return tuple(b + (x - b) * k for x, b in zip(m, base))


def current_mood(rows, baseline, half_life_h: float, now_: datetime):
    """The agent's mood at `now_` as a PAD point: from `baseline`, each event (oldest first,
    {at, emotion, strength}) pulls the mood toward its word's point by MOVE of its
    strength, and between events and up to now the mood decays toward the baseline with
    `half_life_h`."""
    m, last = tuple(baseline), None
    for r in rows:
        at = _at(r["at"])
        if last is not None:
            m = _toward(m, baseline, (at - last).total_seconds() / 3600, half_life_h)
        s = MOVE * min(1.0, max(0.0, float(r["strength"])))
        m = tuple(x + s * (p - x) for x, p in zip(m, PAD[r["emotion"]]))
        last = at
    if last is not None:
        m = _toward(m, baseline, (_at(now_) - last).total_seconds() / 3600, half_life_h)
    return m


NEUTRAL = 0.15      # a mood this close to the middle is in no octant: its signs are noise


def mood_words(m, baseline) -> tuple[str, str]:
    """(the octant word of `m`, slight, clear or strong by its distance to the baseline);
    ("neutral", "") within NEUTRAL of the middle, where a sign is only noise (relieved
    after embarrassed came to (-0.02, 0.00, 0.02) and read "irritable, strong")."""
    if math.dist(m, (0.0, 0.0, 0.0)) < NEUTRAL:
        return "neutral", ""
    word = OCTANTS[tuple(int(x >= 0) for x in m)]
    d = math.dist(m, baseline)
    return word, "slight" if d < 0.15 else "clear" if d < 0.4 else "strong"


# steering (affect.py): what its state pushes into the model while it writes, on the
# server's calibration (0.25 to 0.5 a tint, 1.0 unmistakable, past it its words degrade)
STEER_MOST = 0.75           # the most one push is
DOMINANCE_MOST = 0.5        # dominance bends it sooner than the rest
STEER_LEAST = 0.1           # a smaller push is left out
# the need behind each push of a need; a need pushes only above where needs start
NEED_PUSHES = (("rest", "tired"), ("connection", "lonely"))


def pushes(point: tuple[float, ...] | None, levels: dict[str, float]) -> list[dict]:
    """The pushes its state gives a reply. Its mood (a PAD point, None without a feeling yet)
    outside NEUTRAL pushes valence, arousal and dominance by its coordinates; a need above
    where needs start pushes its direction by how far it is above (rest: tired, connection:
    lonely). Each at most STEER_MOST (dominance DOMINANCE_MOST); a push under STEER_LEAST is
    left out; longing is never pushed."""
    out: dict[str, float] = {}
    if point is not None and math.dist(point, (0.0, 0.0, 0.0)) >= NEUTRAL:
        p, a, d = point
        out["valence"], out["arousal"] = p * STEER_MOST, a * STEER_MOST
        out["dominance"] = max(-DOMINANCE_MOST, min(DOMINANCE_MOST, d * STEER_MOST))
    for need, name in NEED_PUSHES:
        level = levels.get(need)
        if level is not None and level > needs.START:
            out[name] = (level - needs.START) / (1 - needs.START) * STEER_MOST
    return [{"name": n, "scale": round(max(-STEER_MOST, min(STEER_MOST, s)), 3)}
            for n, s in out.items() if abs(s) >= STEER_LEAST]


@functools.cache
def _knobs() -> tuple[tuple[float, ...], float]:
    """(mood_baseline, mood_half_life_h) from the shipped agent.toml (config/agent/), read
    once. A broken value is the package's bug: it raises, naming the file."""
    from ..agent import BASE
    raw = tomllib.loads((BASE / "agent.toml").read_text())
    base = raw.get("mood_baseline", BASELINE)
    half = raw.get("mood_half_life_h", HALF_LIFE_H)
    if not (isinstance(base, (list, tuple)) and len(base) == 3 and all(
            isinstance(x, (int, float)) and -1 <= x <= 1 for x in base)):
        raise ValueError(f"{BASE / 'agent.toml'}: mood_baseline is three numbers from -1 to 1")
    if not (isinstance(half, (int, float)) and half > 0):
        raise ValueError(f"{BASE / 'agent.toml'}: mood_half_life_h is a number of hours over 0")
    return tuple(float(x) for x in base), float(half)


def _mood_rows(c: sqlite3.Connection) -> list[dict]:
    """The newest 50 feelings that stand (an overruled read is left out), oldest first, each
    with who named it, the conversation it was felt in, that one's kind and its name (a
    sub-agent's, else its title; None for a feeling with no message)."""
    return [dict(r) for r in c.execute(
        "SELECT * FROM (SELECT f.id, f.at, f.emotion, f.strength, f.why, f.words, f.by, "
        "m.conversation_id AS cid, cv.kind AS kind, "
        "coalesce(cv.agent_name, cv.title) AS called FROM moods f "
        "LEFT JOIN messages m ON m.id = f.message_id "
        "LEFT JOIN conversations cv ON cv.id = m.conversation_id "
        "WHERE f.overruled_by IS NULL "
        "ORDER BY f.at DESC, f.id DESC LIMIT 50) ORDER BY at, id")]


# where a feeling or a status came from, by the kind of its conversation, when it is not the
# one the agent reads it in: its mood and status are one across its conversations
ELSEWHERE = {"chat": "in another chat", "mission": "in a mission",
             "agent": "in one of your agents", "background": "in a background run"}


def elsewhere(cid: str | None, kind: str | None, here: str | None,
              called: str | None = None) -> str:
    """" in another chat" for something from a conversation other than `here`, with its name
    when it has one (" in another chat (Harbour plans)"), "" for one from `here` or from
    none."""
    if not (cid and cid != here and kind in ELSEWHERE):
        return ""
    name = " ".join((called or "").split())
    return f" {ELSEWHERE[kind]}" + (f" ({name})" if name else "")


def source(r: dict, tz, now_: datetime, here: str | None, when: str) -> str:
    """A feeling and where it came from, by who named it (moods.by): its own reason ("as
    you put it: why"), or for the appraisal's read the turn it read and never its reason,
    which names the feeling well and what it is about badly ("as the appraisal read that
    turn"). `when`: "since" or "at"."""
    name = f'"{r["words"]}"' if r.get("words") else r["emotion"]
    out = (f"{name} {when} {clock(_at(r['at']), tz, now_)}"
           + elsewhere(r.get("cid"), r.get("kind"), here, r.get("called")))
    if r.get("by") == "appraisal":
        return out + ", as the appraisal read that turn"
    why = " ".join(str(r["why"] or "").split())
    if not why:
        return out
    return out + (f", as you put it: {why}" if r.get("by") == "agent" else f": {why}")


def _set_in(c: sqlite3.Connection, shown: dict, here: str | None) -> str:
    """Where its status was set, when that is another conversation than `here`."""
    cid = shown.get("conversation")
    row = c.execute("SELECT kind, coalesce(agent_name, title) FROM conversations WHERE id=?",
                    (cid,)).fetchone() if cid else None
    return elsewhere(cid, row[0] if row else None, here, row[1] if row else None)


def describe_mood(rows, tz, now_: datetime, base: tuple[float, ...] | None = None,
                  here: str | None = None) -> str:
    """"mood: irritable, clear. annoyed since 21:10, as you put it: why", "" without any row:
    its newest strong feeling and where it came from (source), and a feeling from another
    conversation than `here` says which ("annoyed since 21:10 in a mission (Prices), as the
    appraisal read that turn"). With no strong feeling of the last hours, the newest one
    that moved it ("last moved by proud at 09:12, ..."). `base`: the resting point its
    needs pull it to (_of), else agent.toml's."""
    if not rows:
        return ""
    shipped, half = _knobs()
    base = base or shipped
    word, how = mood_words(current_mood(rows, base, half, now_), base)
    out = f"mood: {word}, {how}." if how else f"mood: {word}."
    for r in reversed(rows):
        if float(r["strength"]) > 0.3 and (now_ - _at(r["at"])).total_seconds() < 4 * half * 3600:
            return f"{out} {source(r, tz, now_, here, 'since')}"
    return f"{out} last moved by {source(rows[-1], tz, now_, here, 'at')}"


def _read(c: sqlite3.Connection) -> tuple[list[dict], list[dict]]:
    return _mood_rows(c), needs.rows(c)


def _of(cfg, read: tuple[list[dict], list[dict]], now_: datetime,
        place: str, here: str | None = None) -> tuple[str, tuple[float, ...] | None, list[str]]:
    """(its mood in words, resting where its needs pull it, a feeling from elsewhere than
    conversation `here` saying where; its mood as a point, None without a feeling yet; the
    needs it feels, in words) at `now_` in `place`."""
    mood_rows, need_rows = read
    lv = needs.levels(need_rows, now_)
    shipped, half = _knobs()
    base = needs.pull(shipped, lv, place)
    m = current_mood(mood_rows, base, half, now_) if mood_rows else None
    return (describe_mood(mood_rows, zone(cfg), now_, base, here), m,
            needs.felt(lv, place, m, cfg.user))


def _sync(app) -> tuple[list[dict], list[dict]]:
    from ..core.store import connect
    c = connect(app.cfg.db_path)
    try:
        c.row_factory = sqlite3.Row
        return _read(c)
    finally:
        c.close()


def mood_line(app) -> str:
    """The agent's mood now as one line for its context ("" when it has none yet), outside
    its chats. Sync: reads the database directly."""
    return _of(app.cfg, _sync(app), datetime.now(timezone.utc), "background")[0]


def needs_line(app) -> str:
    """The needs it feels now, outside its chats, as one line ("" when none is notable).
    Sync: reads the database directly."""
    return "; ".join(_of(app.cfg, _sync(app), datetime.now(timezone.utc), "background")[2])


async def _state(store, cfg, now_: datetime, place: str,
                 here: str | None = None) -> tuple[str, tuple[float, ...] | None, list[str]]:
    return _of(cfg, await store.read(_read), now_, place, here)


async def point_and_levels(store, now_: datetime,
                           place: str) -> tuple[tuple[float, ...] | None, dict[str, float]]:
    """Its mood as a point (None without a feeling yet), resting where its needs pull it in
    `place`, and each need's level, at `now_`: what steers its replies (pushes)."""
    mood_rows, need_rows = await store.read(_read)
    lv = needs.levels(need_rows, now_)
    shipped, half = _knobs()
    base = needs.pull(shipped, lv, place)
    return (current_mood(mood_rows, base, half, now_) if mood_rows else None), lv


async def _mood_now(store, cfg, now_: datetime, place: str = "background") -> str:
    return (await _state(store, cfg, now_, place))[0]


async def feel(store, emotion: str, strength: float, why: str, by: str,
               message_id: str | None = None, words: str | None = None,
               overruled_by: int | None = None) -> int:
    """One mood row (never deleted), its id. `words`: the feeling in the agent's own words,
    shown in place of `emotion`, which stays the point the mood is worked out from.
    `overruled_by`: an appraisal's read that comes in overruled already (overruling)."""
    return await store.write(lambda c: c.execute(
        "INSERT INTO moods(at, emotion, strength, why, by, message_id, words, overruled_by) "
        "VALUES(?,?,?,?,?,?,?,?)",
        (now(), emotion, min(1.0, max(0.0, float(strength))), why, by,
         message_id, words or None, overruled_by)).lastrowid)


# ---- the agent's word over the appraisal's read ----------------------------------------------

TIME_SAID = re.compile(r"(\d{1,2}):(\d{2})\s*$")


def _turn_beside(c: sqlite3.Connection, cid: str, tid: str, after: bool) -> str | None:
    """The turn of conversation `cid` right after turn `tid` (`after`), else right before it."""
    r = c.execute(
        f"SELECT id FROM turns WHERE conversation_id=? AND created_at {'>' if after else '<'} "
        f"(SELECT created_at FROM turns WHERE id=?) ORDER BY created_at "
        f"{'' if after else 'DESC'} LIMIT 1", (cid, tid)).fetchone()
    return r[0] if r else None


def _read_of(c: sqlite3.Connection, tid: str | None) -> int | None:
    """The appraisal's read of turn `tid` that stands, by its row id."""
    r = c.execute("SELECT f.id FROM moods f JOIN messages m ON m.id = f.message_id WHERE "
                  "f.by='appraisal' AND f.overruled_by IS NULL AND m.turn_id=? "
                  "ORDER BY f.id DESC LIMIT 1", (tid,)).fetchone() if tid else None
    return r[0] if r else None


def _read_at(c: sqlite3.Connection, said: str, tz, now_: datetime) -> int | None:
    """The newest of the appraisal's reads of the last OVERRULE_HOURS at the clock time `said`
    ends with ("19:46", "Fri 19:46"), by its row id: one overruled already too, which the
    newest word on it takes over (bug 111: so a wrong `was` can be set right)."""
    m = TIME_SAID.search(said)
    if m is None:
        return None
    hhmm = f"{int(m[1]):02d}:{m[2]}"
    for rid, at in c.execute("SELECT id, at FROM moods WHERE by='appraisal' AND at >= ? "
                             "ORDER BY at DESC, id DESC",
                             (iso(now_ - timedelta(hours=OVERRULE_HOURS)),)):
        if _at(at).astimezone(tz).strftime("%H:%M") == hhmm:
            return rid
    return None


def overruling(c: sqlite3.Connection, cid: str, tid: str) -> int | None:
    """The agent's own feeling that overrules the appraisal's read of turn `tid`, which comes
    in after it: one it named in the next turn of the conversation."""
    nxt = _turn_beside(c, cid, tid, after=True)
    r = c.execute("SELECT f.id FROM moods f JOIN messages m ON m.id = f.message_id WHERE "
                  "f.by='agent' AND m.turn_id=? ORDER BY f.id DESC LIMIT 1",
                  (nxt,)).fetchone() if nxt else None
    return r[0] if r else None


def _overruled(c: sqlite3.Connection, ids: set[int]) -> list[dict]:
    """The reads `ids`, oldest first: at, emotion, strength, was, and the needs each moved,
    each with whether it was kept."""
    out = []
    for rid, at, emotion, strength, mid, was in (c.execute(
            f"SELECT id, at, emotion, strength, message_id, was FROM moods WHERE id IN "
            f"({','.join('?' * len(ids))}) ORDER BY at", tuple(ids)) if ids else []):
        moved = [(n, by is None) for n, by in c.execute(
            "SELECT need, overruled_by FROM needs WHERE by='appraisal' AND message_id=? "
            "ORDER BY id", (mid,))] if mid else []
        out.append({"id": rid, "at": at, "emotion": emotion, "strength": strength,
                    "was": was, "needs": moved})
    return out


def _overruled_words(r: dict, tz, now_: datetime) -> str:
    """"annoyed 0.5 at 19:46 with autonomy (competence kept), it was: fond": an overruled
    read, with what the agent says it was."""
    gone = [n for n, kept in r["needs"] if not kept]
    kept = [n for n, k in r["needs"] if k]
    return (f"{r['emotion']} {r['strength']:g} at {clock(_at(r['at']), tz, now_)}"
            + (f" with {', '.join(gone)}" if gone else "")
            + (f" ({', '.join(kept)} kept)" if kept else "")
            + (f", it was: {r['was']}" if r["was"] else ""))


async def store_mood(store, text: str, conversation: str | None = None) -> dict:
    """The agent's mood on screen, stored (kv `mood`) and sent as the global event `mood`;
    `conversation`: the one it was set in (clear_after, run_ended)."""
    mood = {"text": text, "set_at": now(), "conversation": conversation}

    def fn(c: sqlite3.Connection) -> None:
        c.execute("INSERT INTO kv(k, v) VALUES('mood', ?) "
                  "ON CONFLICT(k) DO UPDATE SET v=excluded.v", (json.dumps(mood),))
        store.global_event(c, MOOD, {"mood": mood})

    await store.write(fn)
    return mood


def _drop(c: sqlite3.Connection, store, goes) -> bool:
    """Inside a write: the mood on screen goes when `goes(the conversation it was set
    in)` holds. -> whether it went."""
    raw = c.execute("SELECT v FROM kv WHERE k='mood'").fetchone()
    at = json.loads(raw[0]).get("conversation") if raw else None
    if not at or not goes(at):
        return False
    c.execute("DELETE FROM kv WHERE k='mood'")
    store.global_event(c, MOOD, {"mood": None})
    return True


async def clear_after(store, cid: str) -> bool:
    """A turn of `cid` ended: a mood on screen set in it goes when `cid` is not a chat
    (a trigger's work, a mission), so background work leaves no status behind. One set
    in a routine's run (or a sub-agent of it) stays while that run is waiting or running:
    it goes when the run ends (run_ended). A mood set since elsewhere stays."""
    from .. import homes
    from .places import place_of

    def goes(c: sqlite3.Connection, at: str) -> bool:
        if at != cid or place_of(c, at) == "chat":
            return False
        key = (homes.root(c, at) or {"trigger_key": None})["trigger_key"] or ""
        return not (key.startswith("run:") and c.execute(
            "SELECT 1 FROM runs WHERE id=? AND state IN ('waiting', 'running')",
            (key[4:],)).fetchone())
    return await store.write(lambda c: _drop(c, store, lambda at: goes(c, at)))


def run_ended(c: sqlite3.Connection, store, cid: str) -> bool:
    """Inside a write: the run in conversation `cid` ended; a mood on screen set in it or
    in a sub-agent of it goes."""
    from .. import homes
    return _drop(c, store, lambda at: (homes.root(c, at) or {"id": None})["id"] == cid)


async def get_mood(store) -> dict | None:
    raw = await store.kv_get("mood")
    return json.loads(raw) if raw else None


def start(app) -> None:
    """At startup: the appraisal after a chat turn (app.dispatcher.on_end), a work item
    (work.py, `appraisal`), and the shadow appraisal of the turns it leaves out
    (skills/mind_shadow.py, `shadow_appraisal`)."""
    from . import mind_shadow
    if "mind" in app.registry.skills:
        app.dispatcher.on_end(lambda cid, turn_id: _ended(app, cid, turn_id))
        app.dispatcher.on_end(lambda cid, turn_id: mind_shadow.ended(app, cid, turn_id))
        app.dispatcher.on_end(lambda cid, _turn: clear_after(app.store, cid))
        app.dispatcher.on_end(lambda cid, turn_id: needs.after_turn(app, cid, turn_id))
        app.dispatcher.work.handle("appraisal", ("small",), lambda p: _appraise_item(app, p))
        app.dispatcher.work.handle("shadow_appraisal", ("small",), lambda p: mind_shadow.appraise(
            app, p["conversation_id"], p["turn_id"]))


def _ago(seconds: float) -> str:
    if seconds < 3600:
        n = max(1, round(seconds / 60))
        return f"{n} minute{'s' if n != 1 else ''} ago"
    h = seconds / 3600
    if h < 48:
        n = max(1, round(h))
        return f"{n} hour{'s' if n != 1 else ''} ago"
    n = round(h / 24)
    return f"{n} days ago"


def _facts(c: sqlite3.Connection, cid: str, tid: str, mid: str, at: str,
           limit: int | None) -> dict:
    """What the block needs from the database, in one read."""
    from .places import place_of
    conv = c.execute("SELECT auto_context FROM conversations WHERE id=?", (cid,)).fetchone()
    # the model of its last reply before this message: up the tree
    model, pid, hops = None, mid, 0
    while pid and hops < 200:
        r = c.execute("SELECT parent_id, role, content, turn_id FROM messages WHERE id=?",
                      (pid,)).fetchone()
        if r is None:
            break
        if r[1] == "assistant" and (r[2] or "").strip():
            t = c.execute("SELECT model FROM turns WHERE id=?", (r[3],)).fetchone()
            model = t[0] if t else None
            break
        pid, hops = r[0], hops + 1
    here = c.execute("SELECT max(created_at) FROM messages WHERE conversation_id=? AND "
                     "id<>? AND created_at<?", (cid, mid, at)).fetchone()[0]
    anywhere = c.execute(
        "SELECT max(m.created_at) FROM messages m JOIN conversations v ON v.id = "
        "m.conversation_id WHERE m.role='user' AND v.kind='chat' AND v.trigger_key IS "
        "NULL AND m.id<>? AND m.created_at<?",
        (mid, at)).fetchone()[0]
    # the state of the last whole block on this branch it still sees (only a whole
    # block's report has one)
    from ..turns.message_context import last_report
    last = last_report(c, cid, mid, "$.mind.state", limit)
    return {"place": place_of(c, cid, tid), "auto": bool(conv[0]) if conv else False,
            "model": model, "here": here, "anywhere": anywhere, "last": last}


def _gap_bucket(hours: float | None) -> int:
    """How long since the last talk anywhere, coarsely: 0 under GAP_ANYWHERE_H, then one
    step at each of GAP_STEPS_H, so the block does not come back every hour."""
    return 0 if hours is None or hours <= GAP_ANYWHERE_H else \
        1 + sum(hours >= h for h in GAP_STEPS_H)


class Mind:
    name = "mind"
    guide = guide("mind")
    description = described()

    def __init__(self, cfg):
        self.cfg = cfg
        self.app = None

    async def prompt_fragment(self, ctx: ToolContext) -> str:
        """The places in its app, as the user sees them, and its status next to its name
        (skills/mind_places.md)."""
        return prompts.fill(self.cfg, __file__, "mind_places.md")

    async def message_context(self, ctx: ToolContext, message: dict):
        """The block at the end of a new user message (module docstring): (text, report)
        or None where its mind does not run."""
        cfg, store = self.cfg, ctx.store
        at = message.get("created_at") or now()
        from ..turns.message_context import history_limit
        f = await store.read(lambda c: _facts(c, ctx.conversation_id, ctx.turn_id,
                                              message["id"], at, history_limit(cfg)))
        if not offered("mind", f["place"]) or not f["auto"]:
            return None
        tz, now_ = zone(cfg), _at(at)
        lines = [HEAD]
        here = ctx.conversation_id
        mood, _point, felt = await _state(store, cfg, now_, f["place"], here)
        if mood:
            lines.append(mood)
        if felt:
            lines.append("what pulls at you: " + "; ".join(felt))
        steering = await self._steering(store, here, now_, f["place"])
        if steering:
            lines.append(steering)
        shown = await get_mood(store)
        status_h = (now_ - _at(shown["set_at"])).total_seconds() / 3600 if shown else None
        set_in = await store.read(lambda c: _set_in(c, shown, here)) if shown else ""
        lines.append(f"your status: {shown['text']}, set {_ago(status_h * 3600)}{set_in}"
                     if shown else "your status: none set")
        gap = []
        here_h = (now_ - _at(f["here"])).total_seconds() / 3600 if f["here"] else None
        anywhere_h = (now_ - _at(f["anywhere"])).total_seconds() / 3600 \
            if f["anywhere"] else None
        if here_h is not None and here_h > GAP_HERE_H:
            gap.append(f"last message here {_ago(here_h * 3600)}")
        if anywhere_h is not None and anywhere_h > GAP_ANYWHERE_H:
            gap.append(cfg.substitute("last talk with {{username}} anywhere ")
                       + _ago(anywhere_h * 3600))
        if gap:
            lines.append("; ".join(gap))
        model = self._model_now(ctx.conversation_id)
        if model and f["model"] and model != f["model"]:
            lines.append(f"model now: {model}")
        if down := self._down(f["place"]):
            lines.append(f"down now: {', '.join(down)}")
        if unfrozen := await awareness.unfrozen_line(store, cfg, tz):
            lines.append(unfrozen)
        if bastet := await awareness.line(store, cfg, tz, ctx.conversation_id, at):
            lines.append(bastet)
        # the block only when something in it changed since the last whole one it sees
        # (a pause here is always news); else nothing, the report alone
        state = {"mood": mood, "needs": felt, "gap": _gap_bucket(anywhere_h), "model": model,
                 "down": down, "bastet": bastet, "steer": steering,
                 "status": [shown["text"] if shown else None, _gap_bucket(status_h)]}
        full = state != f["last"] or bool(unfrozen) or (
            here_h is not None and here_h > GAP_HERE_H)
        if not full:
            return "", {"mood": None, "gap": None}
        report = {"mood": mood or None, "gap": "; ".join(gap) or None, "state": state}
        return "\n".join(lines) if len(lines) > 1 else "", report

    def _model_now(self, cid: str) -> str | None:
        llm = getattr(self.app, "llm", None)
        if llm is None:
            return None
        chain = llm.router.chain("chat", cid)
        bc = llm.router.backend_config(chain[0]) if chain else None
        return bc.model if bc is not None else None

    async def _steering(self, store, cid: str, now_: datetime, place: str) -> str:
        """The pushes its state adds to this turn's model (pushes, sent by affect.fields), as
        one line, when the provider of the conversation's first model has Feeling steering
        on; else ""."""
        llm = getattr(self.app, "llm", None)
        chain = llm.router.chain("chat", cid) if llm is not None else []
        if not chain or not llm.router.steers(chain[0].partition("/")[0]):
            return ""
        given = pushes(*await point_and_levels(store, now_, place))
        if not given:
            return ""
        return ("steering on this turn, the app's pushes from your mood and needs: "
                + ", ".join(f"{p['name']} {p['scale']:+.2f}" for p in given))

    def _down(self, place: str) -> list[str]:
        from ..settings.tools_meta import SKILLS
        from .places import offered
        reg = getattr(self.app, "registry", None)
        if reg is None:
            return []
        out = []
        for name in reg.skills:
            if offered(name, place) and reg.down(name):
                label = SKILLS.get(name, {}).get("label") or name.replace("_", " ")
                out.append(self.cfg.substitute(label))
        return out

    @tool(read_only=False, destructive=False)
    async def think(self, ctx: ToolContext,
                    text: Annotated[str, "The thought, in your own words."]) -> ToolResult:
        """Write a thought of yours down: it goes into thoughts/<today>.md in your
        notebook with the time. For you, not an answer. Example:
        mind__think(text="the build keeps failing on the same test")."""
        from . import notebook as nb
        from .notebook import folder_of
        tz = zone(self.cfg)
        local = datetime.now(timezone.utc).astimezone(tz)
        folder = await folder_of(ctx)
        rel = (f"{folder.rstrip('/')}/" if folder else "") + f"thoughts/{local:%Y-%m-%d}.md"
        root = self.cfg.agent.notebook
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        line = f"- {local:%H:%M} {' '.join(text.split())}\n"
        old = p.read_text() if p.exists() else ""
        body = nb.stamped(old + ("" if not old or old.endswith("\n") else "\n") + line, self.cfg)
        nb.keep_version(root, p, rel)
        p.write_text(body)
        from . import notebook_index
        await notebook_index.upsert(ctx.store, rel, f"your thoughts on {local:%-d %b %Y}",
                                    len(body), body)
        # what the file holds now, read back
        n = len(nb.lines_of(p.read_text())[0])
        was = len(nb.lines_of(old)[0]) if old else 0
        return ToolResult(content=f"Saved {rel}. {n} lines now, was {was}.",
                          display={"path": rel})

    @tool(read_only=False, destructive=False)
    async def set_status(self, ctx: ToolContext,
                     text: Annotated[str, "Emojis or a kaomoji."]) -> ToolResult:
        """Set the emojis or the kaomoji shown next to your name, whenever your mood or
        what you are doing changes, during a reply too. Example:
        mind__set_status(text="\U0001f319\u2615\u2728")."""
        await store_mood(ctx.store, text, ctx.conversation_id)
        shown = await get_mood(ctx.store)           # what is shown now, read back
        if not shown:
            return ToolResult(content="Nothing is shown: the status was not stored.",
                              is_error=True)
        return ToolResult(content=f"Shown: {shown['text']}", display={"text": shown["text"]})

    @tool(read_only=False, destructive=False)
    async def feel(self, ctx: ToolContext,
                   emotion: Annotated[Emotion, "The word of the list nearest to how you "
                                               "feel: your mood is worked out from it."],
                   strength: Annotated[float, "How strongly, from 0 to 1."],
                   why: Annotated[str, "Why, in a few words."],
                   feeling: Annotated[str, "Optional: how you feel in your own words, a "
                                           "word or a few. It is what is kept and shown as "
                                           "your feeling, in place of the word."] = "",
                   overrules: Annotated[list[str] | None, "Optional: earlier reads of the "
                                        "appraisal your feeling answers, by the times your "
                                        "mood line or mind__list_appraisals give them, like "
                                        "[\"19:46\"], from the last day."] = None,
                   keep_needs: Annotated[list[str] | None, "Optional: needs an overruled read "
                                         "got right, which keep counting, like "
                                         "[\"autonomy\"]."] = None,
                   was: Annotated[dict | None, "Optional: what you felt at a read you name in "
                                               "overrules, by the same time, a word or a few "
                                               "each, like {\"19:46\": \"fond\", \"20:13\": "
                                               "\"wary for him\"}. Kept with that read."] = None,
                   ) -> ToolResult:
        """Say how you feel now. It sets your mood, which fades over hours. When no word
        of the list says it, give your own words in feeling and the nearest word in
        emotion. Your feeling outranks the appraisal's read of the turn before this one in
        this conversation, and the reads you name in overrules: each stays on record,
        overruled, and your mood and needs are worked out without it, but for the needs you
        keep. A read you overruled before can be named again: your newest word on it
        stands. Example: mind__feel(emotion="curious", strength=0.7, why="{{username}}
        mentioned a project I want to hear more about"), or mind__feel(emotion=
        "embarrassed", feeling="caught out, and glad it was noticed", strength=0.4,
        why="my mistake was pointed out kindly"), or mind__feel(emotion="affectionate",
        strength=0.6, why="that line was warmth", overrules=["19:46"],
        was={"19:46": "fond"}).
        Returns: the reads it overruled, each with what you said it was, and your mood now."""
        if emotion not in PAD:
            return ToolResult(content=f"{emotion} is not one of the words: "
                                      f"{', '.join(PAD)}. Your own words go in feeling, "
                                      f"with the nearest of these in emotion.", is_error=True)
        feeling = " ".join(feeling.split())
        said = [" ".join(str(t).split()) for t in overrules or []]
        if not isinstance(was, (dict, type(None))):
            return ToolResult(content="was takes each read by its time, like {\"19:46\": "
                                      "\"fond\"}. Nothing was noted.", is_error=True)
        felt_then = {" ".join(str(t).split()): " ".join(str(w).split())
                     for t, w in (was or {}).items()}
        if stray := [t for t in felt_then if t not in said]:
            return ToolResult(content=f"was names {stray[0]}, which is not in overrules: each "
                                      f"time in was is a read you overrule. Nothing was noted.",
                              is_error=True)
        for field, text in (("feeling", feeling), *(("was", w) for w in felt_then.values())):
            if len(text) > FEELING_MAX:
                return ToolResult(content=f"{field} is a word or a few, at most {FEELING_MAX} "
                                          f"characters, and this one has {len(text)}. Nothing "
                                          f"was noted.", is_error=True)
        keep = [" ".join(str(n).split()).lower() for n in keep_needs or []]
        if unknown := [n for n in keep if n not in needs.NEEDS]:
            return ToolResult(content=f"{unknown[0]} is not a need: {', '.join(needs.NEEDS)}. "
                                      f"Nothing was noted.", is_error=True)
        now_, tz = datetime.now(timezone.utc), zone(self.cfg)

        def reads(c: sqlite3.Connection) -> tuple[str | None, int | None, dict[str, int | None]]:
            mid = (c.execute("SELECT message_id FROM tool_calls WHERE id=?",
                             (ctx.tool_call_id,)).fetchone() or [None])[0]
            before = _turn_beside(c, ctx.conversation_id, ctx.turn_id, after=False)
            return mid, _read_of(c, before), {t: _read_at(c, t, tz, now_) for t in said}
        mid, last, named = await ctx.store.read(reads)
        if missing := [t for t, rid in named.items() if rid is None]:
            return ToolResult(content=f"No read of the appraisal at {missing[0]} in the last "
                                      f"{OVERRULE_HOURS} hours. Nothing was noted.",
                              is_error=True)
        ids = {rid for rid in (last, *named.values()) if rid is not None}
        if not ids and keep:
            return ToolResult(content="keep_needs goes with a read you overrule, and this "
                                      "feeling overrules none. Nothing was noted.", is_error=True)
        # what it was, read by read (bug 111: one value given to every read was false for all
        # but one); a read named again without one keeps what it had
        then = {named[t]: w for t, w in felt_then.items() if w}
        fid = await feel(ctx.store, emotion, strength, why, "agent", mid, feeling)

        def overrule(c: sqlite3.Connection) -> list[dict]:
            if ids:
                for rid in ids:
                    c.execute("UPDATE moods SET overruled_by=?, was=coalesce(?, was) WHERE id=?",
                              (fid, then.get(rid), rid))
                these, kept = ",".join("?" * len(ids)), ",".join("?" * len(keep))
                reads_of = f"by='appraisal' AND message_id IN (SELECT message_id FROM moods " \
                           f"WHERE id IN ({these}))"
                c.execute(f"UPDATE needs SET overruled_by=? WHERE {reads_of} AND need NOT IN "
                          f"({kept})", (fid, *ids, *keep))
                # a need kept now that an earlier word let go counts again: the newest word stands
                c.execute(f"UPDATE needs SET overruled_by=NULL WHERE {reads_of} AND need IN "
                          f"({kept})", (*ids, *keep))
            return _overruled(c, ids)
        overruled = await ctx.store.write(overrule)
        if emotion in needs.FEEL:
            from .places import place_of
            need, change = needs.FEEL[emotion]
            place = await ctx.store.read(lambda c: place_of(c, ctx.conversation_id,
                                                            ctx.turn_id))
            if need not in needs.PRIVATE or place == "chat":
                await needs.note(ctx.store, need, change, strength / 2, why, "agent", mid)
        mood = await _mood_now(ctx.store, self.cfg, datetime.now(timezone.utc))
        out = ["Noted."]
        if overruled:
            out.append(f"It overrules the appraisal's {'read' if len(overruled) == 1 else 'reads'} "
                       + "; ".join(_overruled_words(r, tz, now_) for r in overruled)
                       + ": kept on record, out of your mood and needs.")
        if mood:
            out.append(mood)
        return ToolResult(content=" ".join(out),
                          display={"emotion": emotion, "strength": strength,
                                   **({"feeling": feeling} if feeling else {}),
                                   **({"overruled": len(overruled)} if overruled else {})})


    @tool()
    async def list_appraisals(self, ctx: ToolContext,
                              days: Annotated[float, "How far back, in days."] = 1,
                              ) -> ToolResult:
        """What moved your mood, and what the appraiser read into your own turns: the
        feelings you named yourself, each moving your mood; the appraisal's reads after a
        chat turn where you named no feeling, each moving your mood and your needs; its
        reads your own feeling overruled, kept and out of your mood and needs but for a need
        you kept; and the shadow reads
        of your own time, routine runs, missions and the chat turns where you named your
        feeling, beside what you named there, which move nothing. Returns: those four, one
        line each, newest first."""
        from . import mind_shadow
        if days <= 0:
            return ToolResult(content="days is a number over 0.", is_error=True)
        return ToolResult(content=await ctx.store.read(
            lambda c: mind_shadow.view(c, self.cfg, days)))


# ---- the appraisal after a chat turn ----------------------------------------------------------


def _sub_agent(c: sqlite3.Connection, cid: str) -> bool:
    """A sub-agent's conversation: its turns are a tool's work, not the agent's own moments."""
    row = c.execute("SELECT kind FROM conversations WHERE id=?", (cid,)).fetchone()
    return row is not None and row[0] == "agent"


def _turn_facts(c: sqlite3.Connection, cid: str, tid: str) -> dict | None:
    """The exchange of a finished chat turn of its own, or None when it is not one to
    appraise (another place, a sub-agent's, not done, or it said how it feels)."""
    from .places import place_of
    t = c.execute("SELECT state, root_message_id FROM turns WHERE id=?", (tid,)).fetchone()
    if t is None or t[0] != "done":
        return None
    if place_of(c, cid, tid) != "chat" or _sub_agent(c, cid):
        return None
    if c.execute("SELECT 1 FROM tool_calls tc JOIN messages m ON m.id = tc.message_id "
                 "WHERE m.turn_id=? AND tc.name='mind__feel'", (tid,)).fetchone():
        return None
    said = c.execute("SELECT content FROM messages WHERE id=?", (t[1],)).fetchone()
    reply = c.execute("SELECT id, content FROM messages WHERE turn_id=? AND role='assistant' "
                      "AND coalesce(content,'')<>'' ORDER BY created_at DESC, rowid DESC "
                      "LIMIT 1", (tid,)).fetchone()
    if said is None or reply is None:
        return None
    return {"said": said[0] or "", "reply": reply[1], "reply_id": reply[0]}


def appraisal_prompt(cfg, said: str, reply: str) -> tuple[str, str]:
    """The exchange alone: its mood before is left out, so a mood does not carry itself
    from one exchange to the next."""
    system = prompts.fill(cfg, __file__, "mind_appraisal.md", emotions=", ".join(PAD))
    user = cfg.substitute(f"{{{{username}}}}: {said}\n\n{{{{name}}}}: {reply}")
    return system, user


def parse_appraisal(text: str | None) -> dict | None:
    """{"emotion", "strength", "why", "quote", "by", "needs"} from the answer: `emotion`
    None when it named no feeling (or no strength for it), `quote` and `by` the words the
    reading rests on and who said them, as written (anchored checks them), `needs` the
    list as the model wrote it (needs.appraised checks each); None when it named neither,
    or is unreadable."""
    m = re.search(r"\{.*\}", text or "", re.S)
    if not m:
        return None
    try:
        got = json.loads(m.group(0))
    except ValueError:
        return None
    if not isinstance(got, dict):
        return None
    s = got.get("strength")
    named = got.get("emotion") in PAD and isinstance(s, (int, float)) and \
        not isinstance(s, bool)
    listed = got.get("needs") if isinstance(got.get("needs"), list) else []
    if not named and not listed:
        return None
    return {"emotion": got["emotion"] if named else None,
            "strength": min(1.0, max(0.0, float(s))) if named else 0.0,
            "why": str(got.get("why") or ""), "quote": str(got.get("quote") or ""),
            "by": str(got.get("by") or ""), "needs": listed}


def anchored(cfg, got: dict, said: str, reply: str) -> dict | None:
    """`got` (parse_appraisal) with its why ending in the words it rests on and their
    speaker, `thanks for the help (Sam: "thanks for talking me through it")`, when its
    quote is words of the speaker `by` names (needs.quoted): the user's in `said`, the
    agent's in `reply`. None when it names no speaker of the exchange or the words are not
    that speaker's: who said what is never guessed."""
    speakers = {cfg.substitute(k): text for k, text in (("{{username}}", said),
                                                        ("{{name}}", reply))}
    by = " ".join(got.get("by", "").split()).casefold()
    who = next((n for n in speakers if n.casefold() == by), None)
    quote = " ".join(got.get("quote", "").split())
    if who is None or not needs.quoted(quote, speakers[who]):
        return None
    if len(quote) > QUOTE_SHOWN:
        quote = quote[:QUOTE_SHOWN - 1].rstrip() + "…"
    return {**got, "why": f'{got["why"]} ({who}: "{quote}")'.strip()}


def small_model(app, cid: str, backend=None):
    """The `small` role bound for one appraisal in conversation `cid` (background,
    thinking off); None without a small model. `backend`: a fixed one (tests)."""
    from ..backends.queue import Priority
    from ..settings.thinking import OFF
    llm = app.llm
    d = getattr(app, "dispatcher", None)
    if backend is None and d is not None and d.backend_factory is not None:
        backend = d.backend_factory()       # a test: never a real model
    if llm is None or (backend is None and not llm.router.chain("small", cid)):
        return None
    return llm.bind(backend, role="small", priority=Priority.BACKGROUND,
                    conversation_id=cid, lane=f"feeling-{cid}", thinking=OFF, voice=False)


async def appraise(app, cid: str, tid: str, backend=None) -> dict | None:
    """One call on the `small` role (background, thinking off, 30 s) after a finished
    chat turn of its own, as a work item (work.py, `appraisal`); the mood row it gives,
    None when a reading's words are not its speaker's (anchored), which keeps nothing.
    A model error is raised: no host up defers the item, another is a try.
    `backend`: a fixed one (tests)."""
    from ..turns.compact import complete
    store, cfg = app.store, app.cfg
    f = await store.read(lambda c: _turn_facts(c, cid, tid))
    if f is None:
        return None
    small = small_model(app, cid, backend)
    if small is None:
        log.info("feeling skipped", extra={"event": "mind.appraisal_skipped",
                                           "conversation": cid, "why": "no small model"})
        return None
    system, user = appraisal_prompt(cfg, f["said"], f["reply"])
    text = await complete(small, [{"role": "system", "content": system},
                                  {"role": "user", "content": user}], APPRAISE_SECONDS,
                          errors=True)
    if text is None:
        log.info("feeling skipped", extra={"event": "mind.appraisal_skipped",
                                           "conversation": cid, "turn": tid,
                                           "why": "the small model wrote nothing"})
        return None
    parsed = parse_appraisal(text)
    if parsed is None:
        return None
    got = anchored(cfg, parsed, f["said"], f["reply"])
    if got is None:
        log.info("feeling not kept", extra={"event": "mind.appraisal_unanchored",
                                            "conversation": cid, "turn": tid,
                                            "why": "its quote is not words of its speaker"})
        return None
    if got["emotion"]:
        # a feeling the agent named in the next turn came first: the read comes in overruled
        over = await store.read(lambda c: overruling(c, cid, tid))
        await feel(store, got["emotion"], got["strength"], got["why"], "appraisal",
                   f["reply_id"], overruled_by=over)
    else:
        over = None
    if got["needs"]:
        now_ = datetime.now(timezone.utc)
        read = await store.read(_read)
        _mood, point, _felt = _of(cfg, read, now_, "chat")
        lv = needs.levels(read[1], now_)
        for need, change, s in needs.appraised(got["needs"], "chat", lv, point,
                                               f"{f['said']}\n{f['reply']}"):
            await needs.note(store, need, change, s, got["why"], "appraisal", f["reply_id"],
                             overruled_by=over)
    return got


async def _ended(app, cid: str, turn_id: str | None) -> None:
    """A chat turn of its own ended: its appraisal goes to the work queue."""
    if turn_id is None or await app.store.read(
            lambda c: _turn_facts(c, cid, turn_id)) is None:
        return
    pool = app.dispatcher.work
    await pool.put("appraisal", {"conversation_id": cid, "turn_id": turn_id,
                                 "at": pool.clock().isoformat()}, conversation_id=cid)


async def _appraise_item(app, p: dict) -> None:
    """The `appraisal` work item. One that waited out an outage is finished without a
    call: its mood now is not that old exchange's."""
    waited = (app.dispatcher.work.clock() - datetime.fromisoformat(p["at"])).total_seconds()
    if waited > APPRAISE_FRESH:
        log.info("feeling skipped", extra={"event": "mind.appraisal_skipped",
                                           "conversation": p["conversation_id"],
                                           "why": f"waited {waited:.0f} s"})
        return
    await appraise(app, p["conversation_id"], p["turn_id"])

