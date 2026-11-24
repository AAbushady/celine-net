"""The secrets a vault tool takes (vault__set_token's token, vault__set_code's 2FA key and
recovery codes) were stored as the model wrote them: the app knew one only once the vault
kept it, after the reply and its calls were stored (turns/runner.py learns it first since).
Each one becomes **** wherever the app kept it: the calls, the messages of every
conversation that holds one (a call read back with past_conversations__read_tool_call, the
model's reasoning), log.db's raw answers, requests and events of those conversations, and
the newest request kept per conversation. Run again, it finds nothing left to change."""
from __future__ import annotations

import json
import sqlite3
import zlib
from pathlib import Path

TOOLS = {"vault__set_token": ("token",), "vault__set_code": ("key", "recovery_codes")}
SHORTEST = 8        # characters: a shorter piece matches by chance (errors.set_secrets too)
MASK = "****"
CHUNK = 500         # ids in one IN (...)


def _values(conn) -> set[str]:
    """Each secret as written, a 2FA key without its spaces as the vault keeps it, and each
    recovery code on its own."""
    out: set[str] = set()
    for name, raw in conn.execute("SELECT name, arguments FROM tool_calls WHERE name IN (?, ?)",
                                  tuple(TOOLS)).fetchall():
        try:
            args = json.loads(raw)
        except ValueError:
            continue
        for k in TOOLS[name] if isinstance(args, dict) else ():
            v = args.get(k)
            if isinstance(v, str):
                out |= {v, v.replace(" ", ""), *v.replace(",", " ").split()}
    return {v for v in out if len(v.strip("* ")) >= SHORTEST}


def _forms(values: set[str]) -> list[str]:
    """Each value as written, as a JSON string holds it, and as a JSON string inside a JSON
    string holds it (a call's arguments in a stored request); the longest first."""
    out: set[str] = set()
    for v in values:
        once = json.dumps(v, ensure_ascii=False)[1:-1]
        out |= {v, once, json.dumps(once, ensure_ascii=False)[1:-1]}
    return sorted(out, key=len, reverse=True)


def _out(text: str, forms: list[str]) -> str:
    for f in forms:
        text = text.replace(f, MASK)
    return text


def _holds(col: str, forms: list[str]) -> str:
    return " OR ".join([f"instr({col}, ?) > 0"] * len(forms))


def _chunks(ids: list[str]):
    for i in range(0, len(ids), CHUNK):
        part = ids[i:i + CHUNK]
        yield part, ",".join("?" * len(part))


def _main(conn, forms: list[str]) -> set[str]:
    """The calls and messages, in one transaction. -> the conversations they are in."""
    convs: set[str] = set()
    conn.execute("BEGIN")
    try:
        for table, cols, conv in (
                ("tool_calls", ("arguments", "display", "withheld_output"),
                 "(SELECT conversation_id FROM messages WHERE messages.id = tool_calls.message_id)"),
                ("messages", ("content", "reasoning", "meta"), "conversation_id")):
            for col in cols:
                rows = conn.execute(f"SELECT id, {col}, {conv} FROM {table} WHERE "
                                    f"{_holds(col, forms)}", forms).fetchall()
                conn.executemany(f"UPDATE {table} SET {col} = ? WHERE id = ?",
                                 [(_out(text, forms), rid) for rid, text, _ in rows])
                convs |= {c for _, _, c in rows if c}
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    return convs


def _log(path: Path, convs: list[str], mids: list[str], forms: list[str]) -> None:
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
                if (new := _out(text, forms)) != text:
                    log.execute("UPDATE requests SET body = ? WHERE rowid = ?",
                                (zlib.compress(new.encode()), rowid))
        for table, col, key, ids in (("raw_responses", "body", "message_id", mids),
                                     ("events", "data", "conversation_id", convs)):
            for part, marks in _chunks(ids):
                rows = log.execute(f"SELECT rowid, {col} FROM {table} WHERE {key} IN ({marks}) "
                                   f"AND ({_holds(col, forms)})", [*part, *forms]).fetchall()
                log.executemany(f"UPDATE {table} SET {col} = ? WHERE rowid = ?",
                                [(_out(text, forms), rowid) for rowid, text in rows])
        log.execute("COMMIT")
    except BaseException:
        if log.in_transaction:
            log.execute("ROLLBACK")
        raise
    finally:
        log.close()


def up(conn, db_path) -> None:
    forms = _forms(_values(conn))
    if not forms:
        return
    convs = sorted(_main(conn, forms))
    mids = [r[0] for part, marks in _chunks(convs) for r in conn.execute(
        f"SELECT id FROM messages WHERE conversation_id IN ({marks})", part).fetchall()]
    home = Path(db_path).parent
    _log(home / "log.db", convs, mids, forms)
    for f in sorted((home / "requests").glob("*.json")):
        text = f.read_text(encoding="utf-8")
        if (new := _out(text, forms)) != text:
            f.write_text(new, encoding="utf-8")
