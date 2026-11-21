"""The agent's mind (skills/mind.py): the mood's decay, its own block stored once per message
and only where its mind runs, with no line of what comes to mind, its thoughts, the
appraisal after a chat turn, and index builds in the LLM queue."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from chat_fixtures import user_says

from celine.backends.base import Done, TextDelta
from fake_backend import FakeBackend
from celine.boot import load
from celine.conversations import store as conversations, tree
from celine.skills import Registry, ToolContext
from celine.skills import mind, needs
from celine.turns import context, message_context
from runs_fixtures import add_run

pytestmark = pytest.mark.anyio
T0 = datetime(2026, 10, 16, 7, 12, tzinfo=timezone.utc)


def test_a_mood_fades_halfway_back_in_one_half_life_and_names_its_event():
    base = (0.0, 0.0, 0.0)
    rows = [{"at": T0.isoformat(), "emotion": "angry", "strength": 1.0}]
    at_once = mind.current_mood(rows, base, 6, T0)
    later = mind.current_mood(rows, base, 6, T0 + timedelta(hours=6))
    third = tuple(x / 3 for x in mind.PAD["angry"])
    assert at_once == pytest.approx(third), "a feeling moves the mood a third of its strength"
    assert later == pytest.approx(tuple(x / 2 for x in third))
    # a weak event pulls only part of that
    half = mind.current_mood([{**rows[0], "strength": 0.5}], base, 6, T0)
    assert half == pytest.approx(tuple(x / 6 for x in mind.PAD["angry"]))
    assert mind.mood_words(mind.PAD["angry"], base) == ("irritable", "strong")
    assert mind.mood_words(base, base) == ("neutral", ""), "the middle is in no octant"
    assert mind.mood_words((0.2, 0.2, 0.3), (0.2, 0.2, 0.3))[1] == "slight"
    # relieved after two embarrassed: the middle, never "hostile, strong"
    assert mind.mood_words((-0.02, 0.0, 0.02), (0.2, 0.2, 0.3)) == ("neutral", "")
    rows = [{"at": T0.isoformat(), "emotion": "annoyed", "strength": 0.8,
             "why": "the build broke again"}]
    line = mind.describe_mood(rows, timezone.utc, T0 + timedelta(hours=1))
    assert line.startswith("mood: ") and "annoyed since 07:12: the build broke again" in line
    assert mind.describe_mood([], timezone.utc, T0) == ""


def test_one_feeling_dents_a_good_mood_and_a_run_of_them_turns_it():
    base = mind.BASELINE
    rows = [{"at": (T0 + timedelta(minutes=n)).isoformat(), "emotion": "proud",
             "strength": 0.8} for n in range(10)]
    rows += [{"at": (T0 + timedelta(minutes=10 + n)).isoformat(), "emotion": "annoyed",
              "strength": 0.5} for n in range(6)]

    def word(n: int) -> str:
        upto = rows[:n]
        return mind.mood_words(mind.current_mood(upto, base, 6, mind._at(upto[-1]["at"])),
                               base)[0]
    assert word(10) == "lively"
    assert word(11) == word(12) == "lively", "a refusal on a good day dents it"
    assert word(16) == "irritable", "six in a row turn it"


async def _agent(store, cfg):
    skill = mind.Mind(cfg)
    skill.app = SimpleNamespace(store=store, cfg=cfg, llm=None, registry=None)
    reg = Registry()
    reg.add_specs(skill, [])
    return skill, reg


async def test_a_feeling_in_its_own_words_is_kept_and_shown_and_the_word_moves_the_mood(store):
    """Report #78: mind__feel took only a word of the list. Its own words now are the
    feeling kept and shown; the nearest word stays the point its mood is worked out from."""
    from celine.skills import ToolContext
    cfg = load()
    skill, _ = await _agent(store, cfg)
    cid = await conversations.create(store)
    ctx = ToolContext(cid, "t1", "k1", store, cfg, None)  # type: ignore[arg-type]
    out = await skill.feel(ctx, emotion="embarrassed", strength=0.4, why="the check landed",
                           feeling="  caught out, and  glad it was noticed ")
    assert not out.is_error, out.content
    rows = await store.read(mind._mood_rows)
    assert rows[-1]["emotion"] == "embarrassed"
    assert rows[-1]["words"] == "caught out, and glad it was noticed"
    line = mind.describe_mood(rows, timezone.utc, datetime.now(timezone.utc))
    assert '"caught out, and glad it was noticed" since ' in line and "embarrassed" not in line
    out = await skill.feel(ctx, emotion="embarrassed", strength=0.4, why="x", feeling="w" * 81)
    assert out.is_error and out.content.startswith("feeling is a word or a few, at most 80")
    out = await skill.feel(ctx, emotion="sheepish", strength=0.4, why="x")  # type: ignore[arg-type]
    assert out.is_error and "Your own words go in feeling" in out.content
    assert len(await store.read(mind._mood_rows)) == 1


async def test_the_block_has_its_mood_and_no_comes_to_mind_line(store):
    cfg = load()
    _, reg = await _agent(store, cfg)
    cid = await conversations.create(store)
    await mind.feel(store, "happy", 0.8, "a good morning", "agent")
    _, tid, _ = await user_says(store, cid, "hello")
    chain = await store.read(lambda c: tree.path(c, cid))
    await message_context.ensure(store, cfg, reg, cid, tid, message_context.unsent(chain))
    built = await context.build(store, cfg, FakeBackend(), cid, system="S", tools=[])
    user = [m["content"] for m in built.messages if m["role"] == "user"][0]
    assert "[your mind]\nmood: " in user and "\nnow: " not in user
    assert "comes to mind" not in user
    assert "\nyour status: none set" in user
    report = json.loads(await store.read(lambda c: c.execute(
        "SELECT report FROM message_context").fetchone()[0]))
    assert set(report["mind"]) == {"mood", "gap", "state"}


async def test_the_block_shows_the_agents_status_and_when_it_set_it(store):
    cfg = load()
    _, reg = await _agent(store, cfg)
    cid = await conversations.create(store)
    await mind.store_mood(store, "\U0001f50d\U0001f4da")
    await store.write(lambda c: c.execute("UPDATE kv SET v=json_set(v, '$.set_at', ?) "
                                          "WHERE k='mood'", ("2026-10-16T01:12:00+00:00",)))
    mid, tid, _ = await user_says(store, cid, "hello")
    await store.write(lambda c: c.execute(
        "UPDATE messages SET created_at=? WHERE id=?", (T0.isoformat(), mid)))
    chain = await store.read(lambda c: tree.path(c, cid))
    await message_context.ensure(store, cfg, reg, cid, tid, message_context.unsent(chain))
    built = await context.build(store, cfg, FakeBackend(), cid, system="S", tools=[])
    user = [m["content"] for m in built.messages if m["role"] == "user"][0]
    assert "\nyour status: \U0001f50d\U0001f4da, set 6 hours ago" in user


async def test_a_feeling_or_status_from_another_conversation_says_where(store):
    """Its mood and status are one across its conversations; from another one they say
    which, so the block never passes them off as this conversation's, and a feeling's why
    says whose words it is (bug 104: a reason it gave in one chat, read later as a record
    of another moment)."""
    cfg = load()
    _, reg = await _agent(store, cfg)
    here, other = await conversations.create(store), await conversations.create(store)
    mission = await conversations.create(store, "Harbour plans", kind="mission")
    there, _, _ = await user_says(store, mission, "go")
    await mind.feel(store, "annoyed", 0.9, "the build broke", "agent", there)
    await mind.store_mood(store, "\U0001f527", other)
    _, tid, _ = await user_says(store, here, "hello")
    chain = await store.read(lambda c: tree.path(c, here))
    await message_context.ensure(store, cfg, reg, here, tid, message_context.unsent(chain))
    built = await context.build(store, cfg, FakeBackend(), here, system="S", tools=[])
    user = [m["content"] for m in built.messages if m["role"] == "user"][0]
    assert " in a mission (Harbour plans), as you put it: the build broke" in user
    assert "\nyour status: \U0001f527, set " in user and " in another chat\n" in user + "\n", \
        "an untitled chat has no name to give"
    await mind.feel(store, "guilty", 0.9, "she let the build break", "appraisal", there)
    rows = await store.read(mind._mood_rows)
    line = mind.describe_mood(rows, timezone.utc, datetime.now(timezone.utc), here=here)
    assert line.endswith(" in a mission (Harbour plans), as the appraisal read that turn"), \
        "the read's turn, never its reason"
    mine, _, _ = await user_says(store, here, "still there?")
    await mind.feel(store, "proud", 0.9, "fixed it", "agent", mine)
    rows = await store.read(mind._mood_rows)
    line = mind.describe_mood(rows, timezone.utc, datetime.now(timezone.utc), here=here)
    assert "proud since " in line and " in " not in line.split("proud since ")[1], "from here"


async def test_the_steering_line_shows_only_while_steering_is_on(store):
    cfg = load()
    skill, _ = await _agent(store, cfg)
    on = {"steers": False}
    skill.app.llm = SimpleNamespace(router=SimpleNamespace(
        chain=lambda role, cid: ["brain/big"], steers=lambda pid: on["steers"],
        backend_config=lambda ref: None))
    cid = await conversations.create(store)
    for _ in range(3):
        await mind.feel(store, "lonely", 1.0, "nobody wrote", "agent")
    mid, _, _ = await user_says(store, cid, "hi")
    ctx = ToolContext(cid, "t", "", store, cfg, None)  # type: ignore[arg-type]
    message = {"id": mid, "role": "user", "content": "hi",
               "created_at": datetime.now(timezone.utc).isoformat()}
    text, _ = await skill.message_context(ctx, message)
    assert "steering on this turn" not in text, "steering off: no line"
    on["steers"] = True
    text, report = await skill.message_context(ctx, message)
    line = next(x for x in text.splitlines() if x.startswith("steering on this turn"))
    assert "valence -" in line and "longing" not in line
    assert report["state"]["steer"] == line


async def test_no_block_with_automatic_context_off(store):
    cfg = load()
    _, reg = await _agent(store, cfg)
    off = await conversations.create(store)
    await store.write(lambda c: c.execute(
        "UPDATE conversations SET auto_context=0 WHERE id=?", (off,)))
    await store.write(lambda c: c.execute(
        "INSERT INTO messages(id, conversation_id, role, content, created_at) "
        "VALUES('m1', ?, 'user', 'hi', ?)", (off, T0.isoformat())))
    ctx = ToolContext(off, "t", "", store, cfg, None)  # type: ignore[arg-type]
    assert await reg.message_context(ctx, {"id": "m1", "role": "user", "content": "hi"}) is None


async def test_the_gap_line_shows_after_an_hour(store):
    cfg = load()
    skill, _ = await _agent(store, cfg)
    cid = await conversations.create(store)
    early, later = (T0 - timedelta(hours=9)).isoformat(), T0.isoformat()

    def rows(c):
        c.execute("INSERT INTO messages(id, conversation_id, role, content, created_at) "
                  "VALUES('a', ?, 'user', 'night', ?)", (cid, early))
        c.execute("INSERT INTO messages(id, conversation_id, parent_id, role, content, "
                  "created_at) VALUES('b', ?, 'a', 'user', 'morning', ?)", (cid, later))
    await store.write(rows)
    ctx = ToolContext(cid, "t", "", store, cfg, None)  # type: ignore[arg-type]
    text, report = await skill.message_context(
        ctx, {"id": "b", "role": "user", "content": "morning", "created_at": later})
    assert "last message here 9 hours ago; last talk with " in text
    assert report["gap"].endswith("anywhere 9 hours ago")


async def test_a_thought_goes_into_todays_thoughts_with_the_time(store):
    cfg = load()
    skill, _ = await _agent(store, cfg)
    cid = await conversations.create(store)
    ctx = ToolContext(cid, "t", "x", store, cfg, None)  # type: ignore[arg-type]
    first = await skill.think(ctx, "the build keeps failing on the same test")
    second = await skill.think(ctx, "maybe he forgot")
    rel = first.content.split()[1].removesuffix(".")
    assert first.content.endswith(". 2 lines now, was 0."), "read back, as notebook__write"
    assert second.content.endswith(". 3 lines now, was 2.")
    assert rel.startswith("thoughts/") and rel.endswith(".md")
    text = (cfg.agent.notebook / rel).read_text()
    lines = text.splitlines()
    assert lines[0].startswith("Last changed:")
    assert lines[1].endswith(" the build keeps failing on the same test") and lines[1].startswith("- ")
    assert lines[2].endswith(" maybe he forgot") and len(lines) == 3
    assert (cfg.agent.notebook / ".versions" / rel).is_dir()


async def _chat_turn(store, cid, *, feel=False, said="the build broke again tonight",
                     reply="oh. fun."):
    def fn(c):
        c.execute("INSERT INTO messages(id, conversation_id, role, content, created_at) "
                  "VALUES('u1', ?, 'user', ?, ?)", (cid, said, T0.isoformat()))
        c.execute("INSERT INTO turns(id, conversation_id, root_message_id, state, "
                  "created_at) VALUES('t1', ?, 'u1', 'done', ?)", (cid, T0.isoformat()))
        c.execute("INSERT INTO messages(id, conversation_id, parent_id, role, content, "
                  "turn_id, created_at) VALUES('a1', ?, 'u1', 'assistant', ?, "
                  "'t1', ?)", (cid, reply, T0.isoformat()))
        if feel:
            c.execute("INSERT INTO tool_calls(id, message_id, name, arguments, state) "
                      "VALUES('tc', 'a1', 'mind__feel', '{}', 'ok')")
    await store.write(fn)


async def test_the_appraisal_after_a_chat_turn_sets_its_mood(store):
    from celine.backends.llm import LLM
    cfg = load()
    cid = await conversations.create(store)
    await _chat_turn(store, cid)
    answer = FakeBackend([TextDelta(json.dumps({
        "emotion": "annoyed", "strength": 0.6, "why": "the build again",
        "quote": "the build broke again", "by": cfg.user})), Done(reason="stop")])
    app = SimpleNamespace(store=store, cfg=cfg, llm=LLM(cfg))
    got = await mind.appraise(app, cid, "t1", backend=answer)
    why = f'the build again ({cfg.user}: "the build broke again")'
    assert got == {"emotion": "annoyed", "strength": 0.6, "why": why,
                   "quote": "the build broke again", "by": cfg.user, "needs": []}
    row = await store.read(lambda c: dict(c.execute(
        "SELECT emotion, strength, why, by, message_id FROM moods").fetchone()))
    assert row == {"emotion": "annoyed", "strength": 0.6, "why": why,
                   "by": "appraisal", "message_id": "a1"}
    system = answer.calls[0][0]["content"]
    assert "jealous" in system and "—" not in system
    assert "Most exchanges change nothing" in system
    assert "mood" not in answer.calls[0][1]["content"], "the exchange alone, no mood before"
    assert mind.parse_appraisal('ok {"emotion": "sad", "strength": 2, "why": "x"}') == \
        {"emotion": "sad", "strength": 1.0, "why": "x", "quote": "", "by": "", "needs": []}
    long = "because " * 100
    assert mind.parse_appraisal(json.dumps({"emotion": "sad", "strength": 0.5,
                                            "why": long}))["why"] == long, "taken whole"
    for bad in ('{"emotion": null}', '{"emotion": "meh", "strength": 0.5}', "no json"):
        assert mind.parse_appraisal(bad) is None, bad


async def test_an_appraisal_is_kept_only_on_words_its_speaker_said(store):
    """The appraisal says whose words its reading rests on and copies them: thanks the
    agent gives is never kept as the user's praise of it, and a reading on words nobody
    said (what someone left undone) moves nothing."""
    from celine.backends.llm import LLM
    cfg = load()
    agent = cfg.substitute("{{name}}")
    cid = await conversations.create(store)
    long = "the left bracket was a quarter inch low the whole time " * 3
    await _chat_turn(store, cid, said="the shelves are up! thanks for talking me through it",
                     reply=f"they look level. you kept at it without a single complaint, "
                           f"that was you. {long}")
    app = SimpleNamespace(store=store, cfg=cfg, llm=LLM(cfg))

    async def reads(**reading):
        answer = FakeBackend([TextDelta(json.dumps({"emotion": "proud", "strength": 0.6,
                                                    "why": "praised", **reading})),
                              Done(reason="stop")])
        return await mind.appraise(app, cid, "t1", backend=answer)

    async def moods():
        return await store.read(lambda c: [r[0] for r in c.execute(
            "SELECT why FROM moods ORDER BY id")])

    assert await reads(quote="without a single complaint", by=cfg.user) is None, \
        "the agent's words"
    assert await reads(by=cfg.user) is None, "no words to rest on"
    assert await reads(quote="they look level", by="someone") is None, \
        "no speaker of the exchange"
    assert await moods() == []
    got = await reads(quote="thanks for talking me through it", by=cfg.user.upper())
    assert got["why"] == f'praised ({cfg.user}: "thanks for talking me through it")'
    got = await reads(emotion="affectionate", quote="without a  single complaint", by=agent)
    assert got["why"] == f'praised ({agent}: "without a single complaint")'
    got = await reads(quote=long.strip(), by=agent)
    assert got["why"].endswith('…")') and len(got["why"]) < len(long), "a long quote is cut"
    assert len(await moods()) == 3


def test_with_no_strong_feeling_of_late_the_line_says_what_last_moved_it():
    rows = [{"at": T0.isoformat(), "emotion": "proud", "strength": 0.9, "why": "x",
             "by": "appraisal"}]
    line = mind.describe_mood(rows, timezone.utc, T0 + timedelta(days=2))
    assert line.endswith(" last moved by proud at Fri 07:12, as the appraisal read that turn"), \
        line
    rows = [{**rows[0], "strength": 0.2, "by": "agent", "why": "it held"}]
    line = mind.describe_mood(rows, timezone.utc, T0 + timedelta(minutes=5))
    assert line.endswith(" last moved by proud at 07:12, as you put it: it held"), line


async def _next_turn(store, cid, n: int, minutes: int):
    """Turn t<n> of the chat, `minutes` after T0: its prompt u<n> and its reply a<n>."""
    at = (T0 + timedelta(minutes=minutes)).isoformat()

    def fn(c):
        c.execute("INSERT INTO messages(id, conversation_id, role, content, created_at) "
                  "VALUES(?, ?, 'user', 'and now?', ?)", (f"u{n}", cid, at))
        c.execute("INSERT INTO turns(id, conversation_id, root_message_id, state, created_at) "
                  "VALUES(?, ?, ?, 'done', ?)", (f"t{n}", cid, f"u{n}", at))
        c.execute("INSERT INTO messages(id, conversation_id, parent_id, role, content, turn_id, "
                  "created_at) VALUES(?, ?, ?, 'assistant', 'here', ?, ?)",
                  (f"a{n}", cid, f"u{n}", f"t{n}", at))
    await store.write(fn)


async def test_a_named_feeling_overrules_the_read_before_it_and_one_named_by_its_time(store):
    """The agent's word outranks the appraisal's read of the turn before, and any read of
    the last day it names by its time: each stays, overruled, and the mood is worked out
    without it, in every conversation, also once the feeling that overruled it fades."""
    from celine.clock import zone
    cfg = load()
    skill, _ = await _agent(store, cfg)
    cid, other = await conversations.create(store), await conversations.create(store)
    await _chat_turn(store, cid)
    await mind.feel(store, "annoyed", 0.6, "reads the tease as a jab", "appraisal", "a1")
    await needs.note(store, "autonomy", "stirred", 0.6, "handled for", "appraisal", "a1")
    await needs.note(store, "connection", "met", 0.3, "a tease", "appraisal", "a1")
    await _next_turn(store, cid, 2, 1)
    earlier = datetime.now(timezone.utc) - timedelta(hours=2)
    there, _, _ = await user_says(store, other, "look")
    await store.write(lambda c: c.execute(
        "INSERT INTO moods(at, emotion, strength, why, by, message_id) VALUES "
        "(?, 'hurt', 0.5, 'reads a no as a rebuff', 'appraisal', ?)", (earlier.isoformat(), there)))
    await store.write(lambda c: c.execute(
        "INSERT INTO tool_calls(id, message_id, name, arguments, state) "
        "VALUES('k2', 'a2', 'mind__feel', '{}', 'ok')"))
    ctx = ToolContext(cid, "t2", "k2", store, cfg, None)  # type: ignore[arg-type]
    out = await skill.feel(ctx, emotion="affectionate", strength=0.6, why="that was warmth",
                           overrules=["03:61"])
    assert out.is_error and "Nothing was noted" in out.content
    out = await skill.feel(ctx, emotion="affectionate", strength=0.6, why="x",
                           keep_needs=["hunger"])
    assert out.is_error and out.content.startswith("hunger is not a need")
    assert len(await store.read(mind._mood_rows)) == 2, "nothing noted, nothing overruled"
    hhmm = earlier.astimezone(zone(cfg)).strftime("%H:%M")
    out = await skill.feel(ctx, emotion="affectionate", strength=0.6, why="that was warmth",
                           overrules=[f"Fri {hhmm}"], keep_needs=["Connection"],
                           was={f"Fri {hhmm}": "fond"})
    assert not out.is_error, out.content
    assert "It overrules the appraisal's reads hurt 0.5 at " in out.content
    assert ", it was: fond; annoyed 0.6 at " in out.content, "what it was, read by read"
    assert " with autonomy (connection kept): kept on record, out of your mood and needs." \
        in out.content
    kept = await store.read(lambda c: c.execute(
        "SELECT emotion, overruled_by, was FROM moods WHERE by='appraisal' ORDER BY at"
    ).fetchall())
    mine = await store.read(lambda c: c.execute(
        "SELECT id FROM moods WHERE by='agent'").fetchone()[0])
    assert [tuple(r) for r in kept] == [("hurt", mine, "fond"), ("annoyed", mine, None)], \
        "kept, overruled, each with what it was said to be"
    rows = await store.read(mind._mood_rows)
    assert [r["emotion"] for r in rows] == ["affectionate"], "out of the mood, everywhere"
    standing = await store.read(needs.rows)
    assert [r["need"] for r in standing] == ["connection"], "the need it got right is kept"
    assert await store.read(lambda c: c.execute(
        "SELECT overruled_by FROM needs WHERE need='autonomy'").fetchone()[0]) == mine, \
        "the overruled need stays on the record"
    later = datetime.now(timezone.utc) + timedelta(days=3)
    assert mind.current_mood(rows, mind.BASELINE, 6, later) == pytest.approx(mind.BASELINE, abs=1e-3), \
        "as the feeling fades the mood goes home, never back to the read it overruled"
    line = mind.describe_mood(rows, timezone.utc, datetime.now(timezone.utc), here=cid)
    assert "affectionate since " in line and line.endswith(", as you put it: that was warmth")
    out = await skill.feel(ctx, emotion="content", strength=0.3, why="settled")
    assert not out.is_error and "overrules" not in out.content, \
        "a read overruled once stands overruled"
    out = await skill.feel(ctx, emotion="content", strength=0.3, why="settled",
                           was={"12:00": "fine"})
    assert out.is_error and "was names 12:00, which is not in overrules" in out.content
    out = await skill.feel(ctx, emotion="content", strength=0.3, why="settled",
                           keep_needs=["rest"])
    assert out.is_error and "overrules none" in out.content
    # a read overruled before, named again: the newest word on it stands, what it was and
    # which needs it keeps
    at = await store.read(lambda c: c.execute(
        "SELECT at FROM moods WHERE emotion='annoyed'").fetchone()[0])
    when = datetime.fromisoformat(at).astimezone(zone(cfg)).strftime("%H:%M")
    out = await skill.feel(ctx, emotion="content", strength=0.3, why="set it right",
                           overrules=[when], keep_needs=["autonomy", "connection"],
                           was={when: "wary for him"})
    assert not out.is_error and \
        f"annoyed 0.6 at {when} (autonomy, connection kept), it was: wary for him" in out.content
    newest = await store.read(lambda c: c.execute(
        "SELECT max(id) FROM moods WHERE by='agent'").fetchone()[0])
    assert await store.read(lambda c: tuple(c.execute(
        "SELECT overruled_by, was FROM moods WHERE emotion='annoyed'").fetchone())) == \
        (newest, "wary for him")
    assert sorted(r["need"] for r in await store.read(needs.rows)) == ["autonomy", "connection"]


async def test_a_read_that_comes_in_after_the_feeling_that_answers_it_comes_in_overruled(store):
    from celine.backends.llm import LLM
    cfg = load()
    cid = await conversations.create(store)
    await _chat_turn(store, cid)
    await _next_turn(store, cid, 2, 1)
    mine = await mind.feel(store, "affectionate", 0.6, "that was warmth", "agent", "a2")
    answer = FakeBackend([TextDelta(json.dumps({
        "emotion": "annoyed", "strength": 0.6, "why": "a jab",
        "quote": "the build broke again", "by": cfg.user,
        "needs": [{"need": "autonomy", "change": "stirred", "strength": 0.6}]})),
        Done(reason="stop")])
    app = SimpleNamespace(store=store, cfg=cfg, llm=LLM(cfg))
    assert await mind.appraise(app, cid, "t1", backend=answer) is not None
    row = await store.read(lambda c: c.execute(
        "SELECT emotion, overruled_by FROM moods WHERE by='appraisal'").fetchone())
    assert tuple(row) == ("annoyed", mine)
    assert await store.read(lambda c: [tuple(r) for r in c.execute(
        "SELECT need, overruled_by FROM needs")]) == [("autonomy", mine)], \
        "its need comes in overruled with it"
    assert await store.read(needs.rows) == []
    await _next_turn(store, cid, 3, 2)
    answer = FakeBackend([TextDelta(json.dumps({
        "emotion": "proud", "strength": 0.6, "why": "it built",
        "quote": "and now?", "by": cfg.user})), Done(reason="stop")])
    assert await mind.appraise(app, cid, "t3", backend=answer) is not None
    assert await store.read(lambda c: c.execute(
        "SELECT overruled_by FROM moods WHERE emotion='proud'").fetchone()[0]) is None, \
        "a feeling never outranks a read of a later turn"


async def test_the_agents_own_feeling_wins_over_the_appraisal(store):
    from celine.backends.llm import LLM
    cfg = load()
    cid = await conversations.create(store)
    await _chat_turn(store, cid, feel=True)
    answer = FakeBackend([TextDelta('{"emotion": "happy", "strength": 1}'), Done(reason="stop")])
    app = SimpleNamespace(store=store, cfg=cfg, llm=LLM(cfg))
    assert await mind.appraise(app, cid, "t1", backend=answer) is None
    assert answer.calls == []


async def test_a_sub_agents_turn_in_a_chat_is_not_appraised(store):
    """A sub-agent of a chat works in the chat's place, and its turns are a tool's work,
    not the agent's own moments."""
    from celine.backends.llm import LLM
    cfg = load()
    parent = await conversations.create(store)
    sub = await conversations.create(store, agent_of=parent, kind="agent")
    await _chat_turn(store, sub)
    answer = FakeBackend([TextDelta('{"emotion": "happy", "strength": 1}'), Done(reason="stop")])
    app = SimpleNamespace(store=store, cfg=cfg, llm=LLM(cfg))
    assert await mind.appraise(app, sub, "t1", backend=answer) is None
    assert answer.calls == []


async def test_a_build_batch_takes_a_background_ticket(monkeypatch):
    import asyncio

    import anyio

    from celine.backends.queue import Priority, Scheduler
    from celine.kb import embed

    class Limits:
        def slots(self, endpoint, model):
            return 1

        def endpoint_max(self, endpoint):
            return 0

        def exclusive(self, endpoint):
            return False

    class Sched(Scheduler):
        def __init__(self):
            super().__init__(Limits())
            self.got, self.freed = [], []

        async def acquire(self, t, **kw):
            self.got.append(t)
            return await super().acquire(t, **kw)

        def release(self, t):
            self.freed.append(t)
            super().release(t)
    sched = Sched()
    monkeypatch.setattr(embed, "_queue", (sched, asyncio.get_running_loop()))
    sent = []
    pool = embed.Pool({"url": "http://gpu:8080/v1/embeddings", "model": "qwen3-embedding",
                       "workers": 1}, lambda s, t: sent.append(t) or [[1.0] for _ in t])
    await anyio.to_thread.run_sync(lambda: pool.run([["a"], ["b"]], lambda i, v: None,
                                                    lambda: None))
    assert sent == [["a"], ["b"]]
    t = sched.got[0]
    assert (t.endpoint, t.model, t.priority, t.label) == (
        "http://gpu:8080/v1", "qwen3-embedding", Priority.BACKGROUND, "Search index build")
    with anyio.fail_after(5):           # the releases come through the loop
        while len(sched.freed) < 2:
            await anyio.sleep(0)


async def test_a_status_set_in_a_run_goes_when_its_turn_ends_and_a_chats_stays(store):
    chat = await conversations.create(store)
    run = await conversations.for_trigger(store, "run:r1", "Radar")
    await mind.store_mood(store, "\U0001f440", run)
    assert not await mind.clear_after(store, chat)          # another conversation ended
    assert await mind.clear_after(store, run)
    assert await mind.get_mood(store) is None
    await mind.store_mood(store, "\U0001f440", run)
    await mind.store_mood(store, "☕", chat)             # newer, in the chat
    assert not await mind.clear_after(store, run)
    assert not await mind.clear_after(store, chat)          # a chat's stays
    assert (await mind.get_mood(store))["text"] == "☕"


async def test_a_status_set_in_a_running_run_stays_through_its_turns_until_it_ends(store):
    from celine.schedules import runs
    cfg = load()
    cid = await conversations.for_trigger(store, "run:r2", "Radar")
    agent = await conversations.create(store, agent_of=cid, kind="agent")
    at = T0.isoformat()
    await store.write(lambda c: add_run(c, "r2", "radar", slot=at, state="running",
                                        conversation_id=cid, started_at=at))
    await mind.store_mood(store, "\U0001f440", cid)
    assert not await mind.clear_after(store, cid)            # its turn, the reviewer's next
    await mind.store_mood(store, "\U0001f50d", agent)
    assert not await mind.clear_after(store, agent)          # a sub-agent of the run
    await store.write(lambda c: runs._set(c, store, cfg, "r2", state="stopped",
                                          finished_at=at))
    assert await mind.get_mood(store) is None
