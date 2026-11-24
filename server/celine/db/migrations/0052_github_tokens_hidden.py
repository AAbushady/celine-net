"""A GitHub token a page showed the agent (a new one on GitHub's own page, a page it read
back) was kept as the page said it: the app knew it as a secret only once a vault tool
took it, and then only in what was stored after (conversations/scrub.py rewrites what came
before since), so one no vault tool took stayed a live token in plain text. Every run of a
GitHub token's shape (github_pat_, or ghp_, gho_, ghu_, ghs_, ghr_, then 20 characters or
more: a part of one too) becomes **** wherever the app kept it: the calls and messages,
log.db's requests, raw answers and events of the conversations that hold one, and the
newest request kept per conversation. Run again, it finds nothing left to change."""
from __future__ import annotations

import re
import sqlite3
import zlib
from pathlib import Path

TOKEN = re.compile(r"github_pat_[A-Za-z0-9_]{20,}|\bgh[pousr]_[A-Za-z0-9]{20,}")
PREFIXES = ("github_pat_", "ghp_", "gho_", "ghu_", "ghs_", "ghr_")
MASK = "****"
CHUNK = 500         # ids in one IN (...)


def _holds(col: str) -> str:
    return " OR ".join([f"instr({col}, ?) > 0"] * len(PREFIXES))


def _chunks(ids: list[str]):
    for i in range(0, len(ids), CHUNK):
        part = ids[i:i + CHUNK]
        yield part, ",".join("?" * len(part))


def _main(conn) -> set[str]:
    """The calls and messages, in one transaction. -> the conversations they are in."""
    convs: set[str] = set()
    conn.execute("BEGIN")
    try:
        for table, cols, conv in (
                ("tool_calls", ("arguments", "display", "withheld_output"),
                 "(SELECT conversation_id FROM messages WHERE messages.id = tool_calls.message_id)"),
                ("messages", ("content", "reasoning", "meta"), "conversation_id")):
            for col in cols:
                rows = conn.execute(f"SELECT id, {col}, {conv} FROM {table} WHERE {_holds(col)}",
                                    PREFIXES).fetchall()
                changed = [(new, rid, c) for rid, text, c in rows
                           if (new := TOKEN.sub(MASK, text)) != text]
                conn.executemany(f"UPDATE {table} SET {col} = ? WHERE id = ?",
                                 [(new, rid) for new, rid, _ in changed])
                convs |= {c for _, _, c in changed if c}
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    return convs


def _log(path: Path, convs: list[str], mids: list[str]) -> None:
    """log.db: the requests of those conversations' replies (zlib JSON), their raw answers
    and their events, in one transaction."""
    if not path.exists():
        return
    log = sqlite3.connect(path, isolation_level=None)
    try:
        log.execute("BEGIN")
        for part, marks in _chunks(mids):
            for rowid, body in log.execute(
                    f"SELECT rowid, body FROM requests WHERE message_id IN ({marks})",
                    part).fetchall():
                text = zlib.decompress(body).decode()
                if (new := TOKEN.sub(MASK, text)) != text:
                    log.execute("UPDATE requests SET body = ? WHERE rowid = ?",
                                (zlib.compress(new.encode()), rowid))
        for table, col, key, ids in (("raw_responses", "body", "message_id", mids),
                                     ("events", "data", "conversation_id", convs)):
            for part, marks in _chunks(ids):
                rows = log.execute(f"SELECT rowid, {col} FROM {table} WHERE {key} IN ({marks}) "
                                   f"AND ({_holds(col)})", [*part, *PREFIXES]).fetchall()
                log.executemany(f"UPDATE {table} SET {col} = ? WHERE rowid = ?",
                                [(TOKEN.sub(MASK, text), rowid) for rowid, text in rows])
        log.execute("COMMIT")
    except BaseException:
        if log.in_transaction:
            log.execute("ROLLBACK")
        raise
    finally:
        log.close()


def up(conn, db_path) -> None:
    convs = sorted(_main(conn))
    mids = [r[0] for part, marks in _chunks(convs) for r in conn.execute(
        f"SELECT id FROM messages WHERE conversation_id IN ({marks})", part).fetchall()]
    home = Path(db_path).parent
    _log(home / "log.db", convs, mids)
    for f in sorted((home / "requests").glob("*.json")):
        text = f.read_text(encoding="utf-8")
        if (new := TOKEN.sub(MASK, text)) != text:
            f.write_text(new, encoding="utf-8")
