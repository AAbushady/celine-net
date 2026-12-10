"""The quick voice's lines (couch/talker.py) in the table quick_lines: rows of their own,
never messages of the conversation's tree. The couch shows them in its chat (watch.talk),
and the agent's next game step lists the ones it was not told yet and marks them told
(skills/play.py told, there because the couch imports the play skill)."""
from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable

from ..core.ids import new_id

KINDS = ("message", "round")


def add(c: sqlite3.Connection, cid: str, text: str, at: str, kind: str, *,
        intercom_ids: Iterable[int] = (), tool_call_id: str | None = None,
        event: str | None = None) -> str:
    """One line of conversation `cid`, as the model wrote it. -> its id."""
    if kind not in KINDS:
        raise ValueError(f"a quick line's kind is one of {KINDS}, not {kind!r}")
    lid = new_id()
    c.execute("INSERT INTO quick_lines(id, conversation_id, text, at, kind, intercom_ids, "
              "tool_call_id, event) VALUES(?, ?, ?, ?, ?, ?, ?, ?)",
              (lid, cid, text, at, kind, json.dumps(sorted(intercom_ids)), tool_call_id, event))
    return lid


def recent(c: sqlite3.Connection, cid: str, since: str, most: int) -> list[sqlite3.Row]:
    """The newest `most` lines of `cid` from `since` on, oldest first."""
    rows = c.execute("SELECT id, text, at FROM quick_lines WHERE conversation_id = ? AND at >= ? "
                     "ORDER BY at DESC LIMIT ?", (cid, since, most)).fetchall()
    return rows[::-1]


def answered(c: sqlite3.Connection, cid: str) -> int:
    """The newest of the user's intercom messages a line of `cid` answered; 0 for none."""
    row = c.execute("SELECT max(j.value) FROM quick_lines q, json_each(q.intercom_ids) j "
                    "WHERE q.conversation_id = ?", (cid,)).fetchone()
    return int(row[0] or 0)
