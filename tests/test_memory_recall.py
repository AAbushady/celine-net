"""[your memory] (skills/recall.py): the sections of the notes whose keys come up in the
talk, graded by embedding similarity, only at or over the floor, at most the cap, the
best first, each once per branch until it changes; not for notes it carries in full,
`load: off`, left out here, outside a sub-agent's folder, one a read in view shows whole,
nor with automatic context off; an embedding model that does not answer is said, with
nothing instead."""
from __future__ import annotations

import json
import math
import os
import threading
from collections import OrderedDict
from datetime import datetime

import pytest

from chat_fixtures import until, user_says
from notes_fixtures import notes_cfg, select_turn, write_notes

from celine.conversations import store as conversations, tree
from celine.kb.embed import SemanticError
from celine.skills import recall

pytestmark = pytest.mark.anyio

NOOR = ("keys: Noor, climbing\n\nNoor is a friend.\n\n## Climbing\nNoor climbs every "
        "weekend.\n\n## Work\nShe bakes bread at the bakery.\n\n## Empty\n")
WORDS = ("climb", "bakery", "friend")


def _vec(t):
    """How often each of WORDS comes up, plus a little of everything."""
    return [t.lower().count(w) for w in WORDS] + [0.01]


class Model:
    """The embedding model: every text it was given, in calls."""

    def __init__(self):
        self.calls: list[list[str]] = []

    def __call__(self, cfg):
        def embed(texts):
            self.calls.append(texts)
            return [_vec(t) for t in texts]
        return ("fake", 0), "", embed


@pytest.fixture(autouse=True)
def model(monkeypatch):
    m = Model()
    monkeypatch.setattr(recall, "_model", m)
    monkeypatch.setattr(recall, "_kept", OrderedDict())
    return m


def _cfg(tmp_path, **context):
    cfg = notes_cfg(tmp_path)
    cfg.context.update(context)
    cfg.r = lambda key: None
    return cfg


async def _say(store, cfg, cid, text):
    mid, tid, _ = await user_says(store, cid, text)
    return await recall.block(cfg, store, cid, tid, {"id": mid, "content": text})


async def _answer(store, cid, text="ok"):
    """The agent's reply to the newest message."""
    mid, tid = await store.read(lambda c: c.execute(
        "SELECT id, turn_id FROM messages WHERE conversation_id=? AND role='user' "
        "ORDER BY rowid DESC LIMIT 1", (cid,)).fetchone())
    reply = await tree.start_assistant_message(store, cid, mid, tid)
    await tree.finish_assistant_message(store, cid, reply, text, None)
    await store.write(lambda c: c.execute("UPDATE turns SET state='done'"))


async def test_sections_come_back_graded_best_first_over_the_floor(store, tmp_path):
    cfg = _cfg(tmp_path)
    await write_notes(store, cfg, {"people/noor.md": NOOR, "lore/plain.md": "Noor climbing."})
    cid = await conversations.create(store)
    text, report = await _say(store, cfg, cid, "is NOOR climbing today?")
    assert text.startswith(recall.HEAD + " ")
    assert text.index("### people/noor.md#Climbing (by key, 1.00, ") < \
        text.index("### people/noor.md (by key, 0.")
    assert "bakery" not in text and "lore/plain.md" not in text, "below the floor; no keys"
    states = {c["id"]: c["state"] for c in report["candidates"]}
    assert states == {"people/noor.md#Climbing": recall.SHOWN, "people/noor.md": recall.SHOWN,
                      "people/noor.md#Work": recall.BELOW}
    assert report["candidates"][0]["key"] == "noor" and report["floor"] == 0.5
    assert math.isclose(report["candidates"][-1]["score"], 0.01, abs_tol=0.01)
    assert "—" not in text and "–" not in text


async def test_at_most_the_cap_and_each_section_once_until_it_changes(store, tmp_path):
    cfg = _cfg(tmp_path, memory_sections=1)
    await write_notes(store, cfg, {"people/noor.md": NOOR})
    cid = await conversations.create(store)
    text, report = await _say(store, cfg, cid, "noor climbing?")
    assert "#Climbing" in text and "Noor is a friend" not in text
    assert [c["state"] for c in report["candidates"]] == [recall.SHOWN, recall.NO_ROOM,
                                                          recall.BELOW]
    await store.write(lambda c: c.execute(
        "INSERT INTO message_context(message_id, text, report) VALUES("
        "(SELECT id FROM messages WHERE role='user'), ?, ?)",
        (text, json.dumps({"notebook": report}))))
    await _answer(store, cid, "she is, ask her")
    text, report = await _say(store, cfg, cid, "climbing with noor again")
    assert "#Climbing" not in text and "Noor is a friend" in text, "the next one has room"
    assert report["candidates"][0]["state"] == recall.BEFORE, "shown before on this branch"
    assert report["candidates"][1]["state"] == recall.SHOWN
    await write_notes(store, cfg, {"people/noor.md": NOOR.replace("every weekend",
                                                                  "on Sundays")})
    text, _ = await _say(store, cfg, cid, "noor climbing")
    assert "on Sundays" in text, "it changed: it comes back"


async def test_the_agents_last_reply_counts_and_the_token_cap_holds(store, tmp_path):
    cfg = _cfg(tmp_path, memory_tokens=5)
    await write_notes(store, cfg, {"people/noor.md": NOOR})
    cid = await conversations.create(store)
    await select_turn(store, cfg, None, cid, 1, "hi")
    await store.write(lambda c: c.execute("UPDATE messages SET content='Noor went "
                                          "climbing' WHERE role='assistant'"))
    text, report = await _say(store, cfg, cid, "and then?")
    assert text == "" and {c["state"] for c in report["candidates"]} == {
        recall.NO_ROOM, recall.BELOW}


async def test_never_carried_off_left_out_outside_the_folder_or_with_auto_off(
        store, tmp_path):
    cfg = _cfg(tmp_path)
    await write_notes(store, cfg, {
        "people/noor.md": NOOR, "people/joe.md": "keys: noor\n\nJoe climbs.",
        "lore/tower.md": "keys: noor\nload: off\n\nThe climb.",
        "agents/scout/noor.md": "keys: noor\n\nThe scout climbs.",
        "skills/web.md": "keys: noor\n\nSearch noor on the web."})
    cid = await conversations.create(store)
    _, report = await _say(store, cfg, cid, "noor climbing")
    assert {c["id"].split("#")[0] for c in report["candidates"]} == {
        "people/noor.md", "agents/scout/noor.md"}, \
        "joe's note is always loaded; load: off; a skill's note comes with its load"
    await store.write(lambda c: c.execute("UPDATE conversations SET notes_off=? WHERE id=?",
                                          (json.dumps(["agents/scout/noor.md",
                                                       "people/noor.md"]), cid)))
    assert await _say(store, cfg, cid, "noor climbing") is None, "left out"
    sub = await conversations.create(store, agent_of=cid, agent_name="scout",
                                     notebook_folder="agents/scout")
    _, report = await _say(store, cfg, sub, "noor climbing")
    assert [c["id"] for c in report["candidates"]] == ["agents/scout/noor.md"]
    off = await conversations.create(store)
    await store.write(lambda c: c.execute(
        "UPDATE conversations SET auto_context=0 WHERE id=?", (off,)))
    assert await _say(store, cfg, off, "noor climbing") is None


async def test_an_embedding_model_that_does_not_answer_is_said(store, tmp_path,
                                                                monkeypatch):
    def down(cfg):
        raise SemanticError("No embedding model is set.")
    monkeypatch.setattr(recall, "_model", down)
    cfg = _cfg(tmp_path)
    await write_notes(store, cfg, {"people/noor.md": NOOR})
    cid = await conversations.create(store)
    text, report = await _say(store, cfg, cid, "noor")
    assert text == f"{recall.HEAD} no notes came with this message: No embedding model is set."
    assert report["error"] and len(report["candidates"]) == 3


async def test_a_section_is_embedded_once_until_it_changes(store, tmp_path, model):
    """Every message embedded every section again: twenty took longer than the 10 s a
    message waits on a CPU embedder, so most messages had no memory."""
    cfg = _cfg(tmp_path)
    await write_notes(store, cfg, {"people/noor.md": NOOR})
    cid = await conversations.create(store)
    await _say(store, cfg, cid, "noor climbing")
    assert len(model.calls) == 1 and len(model.calls[0]) == 4, "the talk and three sections"
    await _answer(store, cid)
    text, _ = await _say(store, cfg, cid, "climbing with noor again")
    assert model.calls[1] == ["climbing with noor again\nok"], "the talk alone"
    await _answer(store, cid)
    await write_notes(store, cfg, {"people/noor.md": NOOR.replace("every weekend",
                                                                  "on Sundays")})
    await _say(store, cfg, cid, "noor climbing")
    assert len(model.calls[2]) == 2 and "on Sundays" in model.calls[2][1], \
        "the talk and the section that changed"


async def test_a_message_that_stops_waiting_leaves_the_vectors_to_the_next(
        store, tmp_path, monkeypatch):
    go = threading.Event()

    def slow(cfg):
        def embed(texts):
            go.wait()
            return [_vec(t) for t in texts]
        return ("fake", 0), "", embed
    monkeypatch.setattr(recall, "_model", slow)
    monkeypatch.setattr(recall, "EMBED_SECONDS", 0.05)
    cfg = _cfg(tmp_path)
    await write_notes(store, cfg, {"people/noor.md": NOOR})
    cid = await conversations.create(store)
    text, report = await _say(store, cfg, cid, "noor climbing")
    assert text == f"{recall.HEAD} no notes came with this message: {recall.LATE}"
    assert recall._late, "the call goes on"
    go.set()
    await until(lambda: not recall._late)
    assert len(recall._kept) == 3
    await _answer(store, cid)
    text, _ = await _say(store, cfg, cid, "noor climbing")
    assert "### people/noor.md#Climbing" in text


async def test_one_long_note_leaves_room_for_every_other(store, tmp_path):
    """Sections are capped per note before the cut, so a note with many sections does
    not crowd out the other notes its keys brought up."""
    cfg = _cfg(tmp_path)
    long = "keys: noor\n\n" + "".join(f"## Day {i}\nA friend.\n\n" for i in range(60))
    await write_notes(store, cfg, {"a/diary.md": long, "people/noor.md": NOOR})
    cid = await conversations.create(store)
    text, report = await _say(store, cfg, cid, "noor climbing")
    ids = [c["id"] for c in report["candidates"]]
    assert sum(i.startswith("a/diary.md") for i in ids) == recall.NOTE_SECTIONS
    assert "people/noor.md#Climbing" in ids and "### people/noor.md#Climbing" in text
    assert len(ids) <= recall.CANDIDATES


async def test_a_note_this_chats_own_call_changed_last_says_so(store, tmp_path):
    """Its own account of this chat comes back marked as its own (recall.OWN): a call of
    the conversation wrote the note and nothing changed it since. Another chat reads the
    same section without the mark, and so does this one once the note is newer than
    its call."""
    cfg = _cfg(tmp_path)
    cfg.timezone = "UTC"
    await write_notes(store, cfg, {"people/noor.md": NOOR})
    cid, other = await conversations.create(store), await conversations.create(store)
    assert await _say(store, cfg, cid, "hello") is None
    await _answer(store, cid)

    def wrote(c, at):
        reply = c.execute("SELECT id FROM messages WHERE conversation_id=? AND "
                          "role='assistant'", (cid,)).fetchone()[0]
        c.execute("INSERT OR REPLACE INTO tool_calls(id, message_id, name, arguments, state, "
                  "display, finished_at, mutating) VALUES('k1', ?, 'notebook__edit', '{}', "
                  "'ok', ?, ?, 1)", (reply, json.dumps({"path": "people/noor.md"}), at))
    await store.write(lambda c: wrote(c, "2099-01-01T10:00:00.000+00:00"))
    text, _ = await _say(store, cfg, cid, "is noor climbing today?")
    mark = f", {recall.OWN}, Thu 1 Jan 10:00)\n"
    assert "### people/noor.md#Climbing (by key, 1.00, " in text and text.count(mark) == 2, text
    theirs, _ = await _say(store, cfg, other, "is noor climbing today?")
    assert "### people/noor.md#Climbing (by key, 1.00, " in theirs and recall.OWN not in theirs
    # the note is newer than the call: someone else changed it last
    await _answer(store, cid)
    await store.write(lambda c: wrote(c, "2000-01-01T10:00:00.000+00:00"))
    later, _ = await _say(store, cfg, cid, "noor climbing again?")
    assert "### people/noor.md#Climbing (by key, 1.00, " in later and recall.OWN not in later
    # a call that failed, a read and another skill's call changed nothing of the note
    await store.write(lambda c: c.execute(
        "UPDATE tool_calls SET finished_at='2099-01-01T10:00:00.000+00:00', state='error'"))
    assert await store.read(lambda c: recall.own_changes(c, cid)) == {}
    await store.write(lambda c: c.execute(
        "UPDATE tool_calls SET state='ok', mutating=0, name='notebook__read'"))
    assert await store.read(lambda c: recall.own_changes(c, cid)) == {}
    await store.write(lambda c: c.execute(
        "UPDATE tool_calls SET mutating=1, name='shell__write'"))
    assert await store.read(lambda c: recall.own_changes(c, cid)) == {}
    await store.write(lambda c: c.execute("UPDATE tool_calls SET name='mind__think'"))
    assert await store.read(lambda c: recall.own_changes(c, cid)) == {
        "people/noor.md": "2099-01-01T10:00:00.000+00:00"}


async def test_a_section_says_the_feeling_kept_with_its_text(store, tmp_path):
    """[your memory] names what it felt as it wrote a section (skills/note_feelings.py), the
    feeling of that very text only; the order stays the similarity's."""
    from celine.skills import note_feelings
    cfg = _cfg(tmp_path)
    await write_notes(store, cfg, {"people/noor.md": NOOR})
    await note_feelings.keep(store, "people/noor.md", None, NOOR, "glad", "c0")
    old = NOOR.replace("every weekend", "on Sundays")
    await note_feelings.keep(store, "people/noor.md", NOOR, old, "worried", "c0")
    cid = await conversations.create(store)
    text, _ = await _say(store, cfg, cid, "is noor climbing today?")
    assert '### people/noor.md#Climbing (by key, 1.00, ' in text
    assert text.count(', you felt "glad")\n') == 2 and "worried" not in text, text
    assert text.index("#Climbing") < text.index("### people/noor.md ("), "similarity first"


READ_AT = "2026-10-01T10:00:00.000+00:00"


def _mtime(cfg, rel: str, at: str) -> None:
    t = datetime.fromisoformat(at).timestamp()
    os.utime(cfg.agent.notebook / rel, (t, t))


def _read(c, cid: str, whole: bool, rel: str = "people/noor.md") -> None:
    """The one notebook__read (`r1`) of `rel`, by the newest reply in `cid`, ended at
    READ_AT."""
    reply = c.execute("SELECT id FROM messages WHERE conversation_id=? AND role='assistant' "
                      "ORDER BY rowid DESC LIMIT 1", (cid,)).fetchone()[0]
    c.execute("INSERT OR REPLACE INTO tool_calls(id, message_id, name, arguments, state, "
              "display, finished_at) VALUES('r1', ?, 'notebook__read', ?, 'ok', ?, ?)",
              (reply, json.dumps({"path": rel}),
               json.dumps({"path": rel, "whole": whole}), READ_AT))


async def test_a_note_a_read_in_view_shows_whole_stays_out(store, tmp_path, monkeypatch):
    """Its text is in view as that read's result, so its sections under [your memory]
    would be its words twice. It comes back when the read showed only part of it, the
    note changed after the read, the last request shortened the read, or a summary
    covers it."""
    from celine.turns import context
    cfg = _cfg(tmp_path)
    await write_notes(store, cfg, {"people/noor.md": NOOR})
    _mtime(cfg, "people/noor.md", "2026-10-01T09:00:00+00:00")
    cid = await conversations.create(store)
    assert await _say(store, cfg, cid, "hello") is None
    await _answer(store, cid)
    await store.write(lambda c: _read(c, cid, whole=True))
    assert await _say(store, cfg, cid, "is noor climbing today?") is None, "read whole"
    await _answer(store, cid)
    assert await _say(store, cfg, cid, "and noor at the bakery?") is None, "still in view"
    await _answer(store, cid)

    await store.write(lambda c: _read(c, cid, whole=False))
    text, _ = await _say(store, cfg, cid, "noor climbing?")
    assert "### people/noor.md#Climbing (" in text, "a read of part of it"
    await _answer(store, cid)

    await store.write(lambda c: c.execute("UPDATE tool_calls SET display=? WHERE id='r1'",
                                          (json.dumps({"path": "people/noor.md",
                                                       "whole": True}),)))
    _mtime(cfg, "people/noor.md", "2026-10-01T10:00:01+00:00")
    text, _ = await _say(store, cfg, cid, "noor climbing?")
    assert "### people/noor.md#Climbing (" in text, "changed after the read"
    await _answer(store, cid)

    _mtime(cfg, "people/noor.md", "2026-10-01T09:00:00+00:00")
    monkeypatch.setitem(context._unseen, cid, frozenset({"people/noor.md"}))
    text, _ = await _say(store, cfg, cid, "noor climbing?")
    assert "### people/noor.md#Climbing (" in text, "the last request shortened the read"
    await _answer(store, cid)
    monkeypatch.delitem(context._unseen, cid)
    assert await _say(store, cfg, cid, "noor climbing?") is None
    await _answer(store, cid)

    await store.write(lambda c: c.execute(
        "INSERT INTO compactions(id, conversation_id, through_message_id, trigger, "
        "covers_messages, created_at) VALUES('k', ?, "
        "(SELECT message_id FROM tool_calls WHERE id='r1'), 'auto', 4, ?)", (cid, READ_AT)))
    text, _ = await _say(store, cfg, cid, "noor climbing?")
    assert "### people/noor.md#Climbing (" in text, "a summary covers the read"
