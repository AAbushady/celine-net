"""Shadow appraisal (skills/mind_shadow.py): the turns the appraisal after a chat turn leaves
out are read on the same role, from the agent's words and the app's own rows of its tool
calls, never its thinking or the run's prompt; kept in `shadow_feelings`, also when nothing
is named, beside what the agent named; never moving the mood or the needs; a sub-agent's
turn and a chat turn the live appraisal reads are left out."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from celine.backends.base import Done, TextDelta
from fake_backend import FakeBackend
from celine.backends.llm import LLM
from celine.boot import load
from celine.conversations import store as conversations
from celine.skills import mind_shadow
from runs_fixtures import add_run

import pytest

pytestmark = pytest.mark.anyio

T0 = datetime(2026, 11, 14, 15, 0, tzinfo=timezone.utc)


async def _turn(store, cid, *, feel=False, failed_call=True):
    """A finished turn: the prompt, a reply with thinking, a call, and a last reply."""
    def fn(c):
        at = T0.isoformat()
        c.execute("INSERT INTO messages(id, conversation_id, role, content, created_at) "
                  "VALUES('u1', ?, 'user', 'Your mood: tender. This is your own time.', ?)",
                  (cid, at))
        c.execute("INSERT INTO turns(id, conversation_id, root_message_id, state, "
                  "created_at) VALUES('t1', ?, 'u1', 'done', ?)", (cid, at))
        c.execute("INSERT INTO messages(id, conversation_id, parent_id, role, content, "
                  "reasoning, turn_id, created_at) VALUES('a1', ?, 'u1', 'assistant', "
                  "'trying the build once more', 'SECRET DRAFT', 't1', ?)", (cid, at))
        c.execute("INSERT INTO messages(id, conversation_id, parent_id, role, content, "
                  "turn_id, created_at) VALUES('r1', ?, 'a1', 'tool', "
                  "'make: *** [all] Error 2', 't1', ?)", (cid, at))
        c.execute("INSERT INTO tool_calls(id, message_id, result_message_id, name, "
                  "arguments, state) VALUES('tc1', 'a1', 'r1', 'shell__run', ?, ?)",
                  (json.dumps({"command": "make"}), "error" if failed_call else "ok"))
        if feel:
            c.execute("INSERT INTO tool_calls(id, message_id, name, arguments, state) "
                      "VALUES('tc2', 'a1', 'mind__feel', ?, 'ok')",
                      (json.dumps({"emotion": "proud", "strength": 0.6, "why": "it built"}),))
        c.execute("INSERT INTO messages(id, conversation_id, parent_id, role, content, "
                  "turn_id, created_at) VALUES('a2', ?, 'r1', 'assistant', "
                  "'it finally built after two days', 't1', ?)",
                  (cid, (T0 + timedelta(seconds=1)).isoformat()))
    await store.write(fn)


async def _daydream(store):
    cid = await conversations.create(store, "run", trigger_key="run:r1", kind="background")
    await store.write(lambda c: add_run(c, "r1", "daydream", label="Daydream",
                                        conversation_id=cid))
    return cid


def _app(store, cfg):
    return SimpleNamespace(store=store, cfg=cfg, llm=LLM(cfg))


def _says(answer: str):
    return FakeBackend([TextDelta(answer), Done(reason="stop")])


async def test_its_own_time_is_read_from_its_words_and_the_apps_rows_and_kept_apart(store):
    cfg = load()
    cid = await _daydream(store)
    await _turn(store, cid, feel=True)
    answer = _says('{"emotion": "relieved", "strength": 0.5, "why": "it built", "needs": '
                   '[{"need": "competence", "change": "met", "strength": 0.4}, '
                   '{"need": "intimacy", "change": "stirred", "strength": 0.9}]}')
    row = await mind_shadow.appraise(_app(store, cfg), cid, "t1", backend=answer)
    assert row is not None and row["kind"] == "own time" and row["emotion"] == "relieved"
    assert json.loads(row["needs"]) == [{"need": "competence", "change": "met",
                                         "strength": 0.4}], "intimacy only in a chat"
    assert row["named"] == "proud 0.6: it built"
    user = answer.calls[0][1]["content"]
    assert "own time (Daydream)" in user and "trying the build once more" in user
    assert "it finally built after two days" in user
    assert "Error 2" in user, "a failed call's first result line, as its row says it"
    assert "SECRET DRAFT" not in user and "tender" not in user, "no thinking, no prompt"
    assert "competence" in answer.calls[0][0]["content"]
    assert "intimacy" not in answer.calls[0][0]["content"]
    assert await store.read(lambda c: c.execute("SELECT count(*) FROM moods").fetchone()[0]) \
        == 0
    assert await store.read(lambda c: c.execute("SELECT count(*) FROM needs").fetchone()[0]) \
        == 0, "nothing moved"
    text = await store.read(lambda c: mind_shadow.view(c, cfg, 1, T0 + timedelta(hours=1)))
    assert text.startswith("1 of your turns read in shadow (own time 1), the appraisal named "
                           "a feeling in 1. The shadow readings moved nothing; what you named "
                           "in those turns moved your mood."), text
    assert "relieved 0.5 (it built); needs: competence met 0.4. You named: proud 0.6: " \
           "it built." in text


async def test_nothing_named_is_kept_and_an_unreadable_answer_is_not(store):
    cfg = load()
    cid = await _daydream(store)
    await _turn(store, cid)
    row = await mind_shadow.appraise(_app(store, cfg), cid, "t1",
                                     backend=_says('{"emotion": null, "needs": []}'))
    assert row is not None and row["emotion"] is None and row["named"] is None
    assert await mind_shadow.appraise(_app(store, cfg), cid, "t1",
                                      backend=_says("no idea")) is None
    assert await store.read(lambda c: c.execute(
        "SELECT count(*) FROM shadow_feelings").fetchone()[0]) == 1


async def test_a_chat_turn_is_read_only_when_it_named_its_feeling_and_a_sub_agent_never(store):
    cfg = load()
    chat = await conversations.create(store)
    await _turn(store, chat)
    assert await store.read(lambda c: mind_shadow.facts(c, chat, "t1")) is None, \
        "the live appraisal reads it"
    await store.write(lambda c: c.execute(
        "INSERT INTO tool_calls(id, message_id, name, arguments, state) VALUES('tc2', 'a1', "
        "'mind__feel', ?, 'ok')", (json.dumps({"emotion": "proud", "strength": 0.6}),)))
    agent = cfg.substitute("{{name}}")
    answer = _says(json.dumps({"emotion": "annoyed", "strength": 0.3, "why": "the build",
                               "quote": "it finally built", "by": agent}))
    row = await mind_shadow.appraise(_app(store, cfg), chat, "t1", backend=answer)
    assert row is not None and row["kind"] == "chat" and row["named"] == "proud 0.6"
    assert row["emotion"] == "annoyed" and row["why"] == f'the build ({agent}: "it finally built")'
    assert "jealous" in answer.calls[0][0]["content"], "the live appraisal's own prompt"
    unsaid = _says('{"emotion": "annoyed", "strength": 0.3, "why": "the build"}')
    row = await mind_shadow.appraise(_app(store, cfg), chat, "t1", backend=unsaid)
    assert row is not None and row["emotion"] is None and row["why"] == "", \
        "kept as the live appraisal keeps it: no words of its speaker, nothing named"
    sub = await conversations.create(store, agent_of=chat, kind="agent")
    assert await store.read(lambda c: mind_shadow.facts(c, sub, "t1")) is None


async def test_the_list_shows_what_moved_its_mood_then_what_it_overruled_then_the_shadow(store):
    """mind__list_appraisals: the feelings the agent named itself, which moved its mood,
    with the reads each overruled; the live appraisal's readings that moved the mood and
    the needs; the reads its own feeling overruled, which moved the needs only; then the
    shadow ones, which moved nothing themselves."""
    cfg = load()
    at = (T0 + timedelta(minutes=5)).isoformat()
    later = (T0 + timedelta(minutes=8)).isoformat()
    chat = await conversations.create(store)

    def fn(c):
        for mid in ("reply1", "reply2", "reply3", "reply4"):
            c.execute("INSERT INTO messages(id, conversation_id, role, content, created_at) "
                      "VALUES (?, ?, 'assistant', 'a reply', ?)", (mid, chat, at))
        c.execute("INSERT INTO moods(at, emotion, strength, why, by, message_id) VALUES "
                  "(?, 'annoyed', 0.5, 'reads the joke as a jab', 'appraisal', 'reply1')", (at,))
        c.execute("INSERT INTO needs(at, need, change, strength, why, by, message_id) VALUES "
                  "(?, 'connection', 'met', 0.3, 'reads the joke as a jab', 'appraisal', "
                  "'reply1')", (at,))
        c.execute("INSERT INTO needs(at, need, change, strength, why, by, message_id) VALUES "
                  "(?, 'novelty', 'met', 0.2, 'a new game', 'appraisal', 'reply2')", (at,))
        c.execute("INSERT INTO needs(at, need, change, strength, why, by, message_id) VALUES "
                  "(?, 'autonomy', 'stirred', 0.6, 'reads the joke as a jab', 'appraisal', "
                  "'reply1')", (at,))
        own = c.execute("INSERT INTO moods(at, emotion, strength, why, by, message_id, words) "
                        "VALUES (?, 'affectionate', 0.6, 'the tease was fond', 'agent', "
                        "'reply4', 'warm, not cross')", (later,)).lastrowid
        c.execute("UPDATE moods SET overruled_by=?, was='fond' WHERE message_id='reply1'",
                  (own,))
        c.execute("UPDATE needs SET overruled_by=? WHERE need='autonomy'", (own,))
        c.execute("INSERT INTO moods(at, emotion, strength, why, by, message_id) VALUES "
                  "(?, 'curious', 0.7, 'a new game', 'agent', 'reply3')", (at,))
        c.execute("INSERT INTO shadow_feelings(at, kind, emotion, strength, why, needs, named) "
                  "VALUES (?, 'own time', 'relieved', 0.4, 'it built', '[]', 'proud 0.6')", (at,))
    await store.write(fn)
    text = await store.read(lambda c: mind_shadow.view(c, cfg, 1, T0 + timedelta(hours=1)))
    from celine.clock import zone
    first, then = (datetime.fromisoformat(t).astimezone(zone(cfg)).strftime("%a %-d %b %H:%M")
                   for t in (at, later))
    own, moved, overruled, shadow = text.split("\n\n")[::2]
    assert own == "2 feelings you named yourself, each moving your mood:", text
    mine = text.split("\n\n")[1]
    assert mine.startswith(f'- {then}: "warm, not cross" (affectionate) 0.6: the tease was '
                           f"fond. It overruled the appraisal's read annoyed 0.5 at {first} "
                           f"(it was: fond)."), mine
    assert f"- {first}: curious 0.7: a new game." in mine
    assert moved == ("1 of your chat turns read by the appraisal as they ended, each reading "
                     "moving your mood or your needs:"), text
    assert "chat: no feeling (a new game); needs: novelty met 0.2." in text
    assert overruled == ("1 of the appraisal's reads overruled by your own feeling, kept here "
                         "and out of your mood and needs, but for a need you kept:"), text
    assert ("chat: annoyed 0.5 (reads the joke as a jab); needs: connection met 0.3 (kept), "
            f'autonomy stirred 0.6. Overruled by your "warm, not cross" (affectionate) at '
            f"{then}; it was: fond.") in text
    assert shadow.startswith("1 of your turns read in shadow (own time 1), the appraisal named "
                             "a feeling in 1. The shadow readings moved nothing; what you "
                             "named in those "
                             "turns moved your mood."), shadow


async def test_off_it_queues_nothing(store):
    cfg = load()
    cid = await _daydream(store)
    await _turn(store, cid)
    put: list = []
    r = cfg.r
    cfg.r = lambda k: False if k == "shadow_appraisal" else r(k)
    app = _app(store, cfg)
    app.dispatcher = SimpleNamespace(work=SimpleNamespace(put=lambda *a, **k: put.append(a)))
    await mind_shadow.ended(app, cid, "t1")
    assert put == []
