"""Who a message goes to. Stored addresses: `user`, `agent:<conversation id>`,
`team:<conversation id>` (that conversation and its sub-agents), `all` (everyone
working), `system:guard` (Bastet, the guard: she answers the agent, guard/talk.py),
`system:<name>` (a sender only: a host script of the user's, so writing to it, by that
address or its token's name, reaches the user).

`to` takes several, comma separated. The agent's words: `me` (the sender's own conversation),
`parent` (the conversation that started a sub-agent), `team` (the sender's own
sub-agents), `all`, `user`, `bastet`,
a conversation id (whole, or its first SHORT characters or more as the tools show it
when no other conversation starts with them), the name of a sub-agent or mission,
`run:<id>` (a Routine's run) or `routine:<name>` (its newest run with a conversation).
A name goes before a short id. `team` and `all` are expanded into recipients when the
message is sent, the sender left out.

A sub-agent writes up and down its own chain only: to itself, its parent and its own
sub-agents (`_reach`); the user and Bastet hear from it through its parent."""
from __future__ import annotations

import re
import sqlite3

from .. import homes
from ..activity import OWN_BUSY_SQL

SHORT = 8           # the shortest id that addresses a conversation: past_conversations shows 8
HEX = re.compile(r"[0-9a-f]+")


def _conversation(c: sqlite3.Connection, cid: str) -> sqlite3.Row | None:
    return c.execute("SELECT id, agent_of FROM conversations WHERE id=?", (cid,)).fetchone()


def _by_prefix(c: sqlite3.Connection, key: str) -> str | None:
    """The one conversation, not in the Trash, whose id starts with `key` (SHORT hex
    characters or more); None when none or several do."""
    if len(key) < SHORT or not HEX.fullmatch(key):
        return None
    rows = c.execute("SELECT id FROM conversations WHERE id LIKE ? || '%' AND "
                     "trashed_at IS NULL LIMIT 2", (key,)).fetchall()
    return rows[0][0] if len(rows) == 1 else None


def members(c: sqlite3.Connection, root: str) -> list[str]:
    """Conversation `root` and its sub-agents, oldest first."""
    return [root] + [r[0] for r in c.execute(
        "SELECT id FROM conversations WHERE agent_of=? ORDER BY created_at", (root,))]


GUARD = "system:guard"                  # Bastet (guard/bastet.py ADDR)
GUARD_NAMES = ("bastet", GUARD)


class Refused(ValueError):
    """An address nobody but the user may write to; its sentence is the whole answer."""


def _locked(c: sqlite3.Connection, cid: str, sender: str) -> None:
    """Refused: a locked conversation (conversations/store.locked), written to from
    another conversation of its own. The user writes anywhere; what the app or a locked
    conversation sends there is dropped when it would land (deliver.py)."""
    from ..conversations.store import locked
    if not sender.startswith("agent:") or sender == f"agent:{cid}" or \
            locked(c, sender[6:]):
        return
    if why := locked(c, cid):
        raise Refused(why)


REACH = ('A sub-agent writes to "parent", its own sub-agents (by name, or "team" for '
         'all of them) and "me".')


def _reach(c: sqlite3.Connection, cid: str, me: sqlite3.Row | None) -> None:
    """Refused: sub-agent `me` writing to a conversation other than itself, its parent
    and its own sub-agents."""
    if me is None or not me["agent_of"] or cid in (me["id"], me["agent_of"]):
        return
    if c.execute("SELECT 1 FROM conversations WHERE id=? AND agent_of=?",
                 (cid, me["id"])).fetchone() is None:
        raise Refused(REACH)


def _working(c: sqlite3.Connection) -> list[str]:
    """Every conversation with work of its own still to come (busy: activity.py), and
    every active mission; nothing locked."""
    from ..conversations.store import locked_sql
    return [r[0] for r in c.execute(
        f"{OWN_BUSY_SQL} "
        "UNION SELECT conversation_id FROM missions WHERE status='active' "
        f"EXCEPT SELECT id FROM conversations c WHERE {locked_sql()}")]


def _by_name(c: sqlite3.Connection, name: str, me: sqlite3.Row | None) -> str | None:
    """A sub-agent of the sender's own, or a mission, by name."""
    if me is not None and (r := c.execute(
            "SELECT id FROM conversations WHERE agent_of=? AND agent_name=?",
            (me["id"], name)).fetchone()):
        return r[0]
    # by the name people read (a mission the title role named), or the one it was started with
    r = c.execute("SELECT m.conversation_id FROM missions m JOIN conversations c "
                  f"ON c.id = m.conversation_id WHERE {homes.MISSION_NAME} = ? OR m.name = ? "
                  f"ORDER BY {homes.MISSION_NAME} = ? DESC", (name, name, name)).fetchone()
    return r[0] if r else None


def _run(c: sqlite3.Connection, addr: str) -> str | None:
    """The conversation of `run:<id>` or of `routine:<name>`'s newest run that has one.
    ValueError: no such run, or it has not started."""
    kind, _, key = addr.partition(":")
    key = key.strip()
    r = c.execute("SELECT conversation_id FROM runs WHERE id=?", (key,)).fetchone() \
        if kind == "run" else c.execute(
            "SELECT conversation_id FROM runs WHERE schedule=? AND conversation_id IS NOT "
            "NULL ORDER BY slot DESC LIMIT 1", (key,)).fetchone()
    if r is None:
        raise ValueError(f"there is no {'run' if kind == 'run' else 'routine run'} {key!r}")
    if r[0] is None:
        raise ValueError(f"run {key} has not started yet")
    return r[0]


def conversation_of(c: sqlite3.Connection, addr: str) -> str:
    """The one conversation `addr` names: its id (whole, or SHORT characters or more),
    `agent:<id>`, `run:<id>` or a run's bare id (its run's conversation), or
    `routine:<name>`. What a mission reports to (missions/api.py start): the address a
    run is told it has is `run:<id>`. ValueError: it names none."""
    addr = addr.strip()
    if addr.startswith(("run:", "routine:")):
        return _run(c, addr)
    key = addr.removeprefix("agent:")
    if _conversation(c, key) is not None:
        return key
    if (run := c.execute("SELECT conversation_id FROM runs WHERE id=?", (key,)).fetchone()):
        return _run(c, f"run:{key}") if run[0] is None else run[0]
    if (cid := _by_prefix(c, key)) is not None:
        return cid
    raise ValueError(f"{addr!r} is no conversation, run:<id> or routine:<name>")


def resolve(c: sqlite3.Connection, to: str, sender: str,
            store=None) -> tuple[str, list[tuple[str, str | None]]]:
    """-> (`to` as stored, [(recipient address, conversation id or None)]), in the
    order written, once each. ValueError: an address that does not read (Refused: a
    locked conversation, written to by another of its own). KeyError: no such
    conversation."""
    me = _conversation(c, sender[6:]) if sender.startswith("agent:") else None
    stored: list[str] = []
    out: list[tuple[str, str | None]] = []

    def add(cid: str) -> None:
        _reach(c, cid, me)
        _locked(c, cid, sender)
        if f"agent:{cid}" != sender and (f"agent:{cid}", cid) not in out:
            out.append((f"agent:{cid}", cid))

    for word in to.split(","):
        addr = " ".join(word.split())
        if not addr:
            continue
        if addr in ("me", "parent", "team") and me is None:
            raise ValueError(f"`{addr}` needs a conversation that sends")
        if addr == "me":
            addr = sender
        elif addr == "parent":
            if not me["agent_of"]:
                raise ValueError("`parent` is for a sub-agent: this conversation has none")
            addr = f"agent:{me['agent_of']}"
        elif addr == "team":
            addr = f"team:{me['id']}"
        elif addr in GUARD_NAMES and sender.startswith("agent:"):
            addr = GUARD                 # the agent talks to Bastet; anyone else's reply is the user's
        elif addr.startswith("system:") or c.execute(
                "SELECT 1 FROM intercom_tokens WHERE name=?", (addr,)).fetchone():
            addr = "user"
        if addr in ("user", GUARD):
            if me is not None and me["agent_of"]:
                raise Refused(REACH)
            if (addr, None) not in out:
                out.append((addr, None))
        elif addr == "all":
            if me is not None and me["agent_of"]:
                raise Refused(REACH)
            for cid in _working(c):
                add(cid)
        elif addr.startswith("team:"):
            if _conversation(c, addr[5:]) is None:
                raise KeyError(addr[5:])
            for cid in members(c, addr[5:]):
                add(cid)
        else:
            cid = _run(c, addr) if addr.startswith(("run:", "routine:")) else \
                addr[6:] if addr.startswith("agent:") else addr
            if _conversation(c, cid) is None:
                cid = _by_prefix(c, cid) if addr.startswith("agent:") else \
                    _by_name(c, addr, me) or _by_prefix(c, addr)
                if cid is None:
                    if addr.startswith("agent:"):
                        raise KeyError(addr[6:])
                    raise ValueError(f"{addr!r} is not an address")
            _reach(c, cid, me)
            _locked(c, cid, sender)
            addr = f"agent:{cid}"
            # to yourself is a reminder: the sender is not left out here
            if (addr, cid) not in out:
                out.append((addr, cid))
        if addr not in stored:
            stored.append(addr)
    if not stored:
        raise ValueError("no address")
    return ", ".join(stored), out
