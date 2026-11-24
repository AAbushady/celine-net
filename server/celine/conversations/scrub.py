"""A secret the app meets in a conversation (a vault tool's new token, turns/runner.py) is
**** from then on (errors.learn), and here also in what the conversation kept before: the
page that showed it, the thinking and calls that held it, the requests, raw answers and
events of its replies in log.db, and its newest request on disk."""
from __future__ import annotations

import json
import zlib

MASK = "****"


def forms(values: list[str]) -> list[str]:
    """Each value as written, as a JSON string holds it, and as a JSON string inside a JSON
    string holds it (a call's arguments in a stored request); the longest first."""
    out: set[str] = set()
    for v in values:
        once = json.dumps(v, ensure_ascii=False)[1:-1]
        out |= {v, once, json.dumps(once, ensure_ascii=False)[1:-1]}
    return sorted(out, key=len, reverse=True)


def _out(text: str, found: list[str]) -> str:
    for f in found:
        text = text.replace(f, MASK)
    return text


def _rows(c, found: list[str], table: str, cols: tuple[str, ...], where: str,
          key: str) -> None:
    holds = " OR ".join(["instr({0}, ?) > 0"] * len(found))
    for col in cols:
        rows = c.execute(f"SELECT rowid, {col} FROM {table} WHERE {where} AND "
                         f"({holds.format(col)})", [key, *found]).fetchall()
        c.executemany(f"UPDATE {table} SET {col} = ? WHERE rowid = ?",
                      [(_out(text, found), rowid) for rowid, text in rows])


def _write(c, cid: str, found: list[str]) -> None:
    """Inside one write: conversation `cid`'s rows in celine.db and log.db."""
    mine = "message_id IN (SELECT id FROM main.messages WHERE conversation_id = ?)"
    _rows(c, found, "main.messages", ("content", "reasoning", "meta"), "conversation_id = ?", cid)
    _rows(c, found, "main.tool_calls", ("arguments", "display", "withheld_output"), mine, cid)
    _rows(c, found, "log.raw_responses", ("body",), mine, cid)
    _rows(c, found, "log.events", ("data",), "conversation_id = ?", cid)
    for rowid, body in c.execute(f"SELECT rowid, body FROM log.requests WHERE {mine}",
                                 (cid,)).fetchall():
        text = zlib.decompress(body).decode()
        if (new := _out(text, found)) != text:
            c.execute("UPDATE log.requests SET body = ? WHERE rowid = ?",
                      (zlib.compress(new.encode()), rowid))


def _walk(value, found: list[str]):
    if isinstance(value, str):
        return _out(value, found)
    if isinstance(value, list):
        value[:] = [_walk(v, found) for v in value]
    elif isinstance(value, dict):
        for k in value:
            value[k] = _walk(value[k], found)
    return value


async def secrets(store, cid: str, values: list[str], messages: list[dict]) -> None:
    """`values` as **** wherever conversation `cid` kept them, and in `messages`, the
    request a turn sends again with its next steps (in place)."""
    if not values:
        return
    found = forms(values)
    _walk(messages, found)
    await store.write(lambda c: _write(c, cid, found))
    request = store.db_path.parent / "requests" / f"{cid}.json"
    try:
        text = request.read_text(encoding="utf-8")
    except FileNotFoundError:
        return
    if (new := _out(text, found)) != text:
        request.write_text(new, encoding="utf-8")
