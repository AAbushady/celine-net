"""[your memory] by meaning (skills/recall.py, skills/note_vectors.py): with Recall by
meaning on and its index ready, a message embeds only its own words, its keyed notes come
as before and the sections of the others come by meaning over their own floor, each line
saying how it came; a note with `recall: keys` comes only by key, a fenced conversation
sees nothing outside its folder, a feeling kept with a section stays on it, and what the
block says when nothing comes tells the cases apart. Until the index is ready, and while
the model that answers is not the index's, recall is keyed and live; another first model
makes every vector again."""
from __future__ import annotations

import dataclasses
import json
import os
import re
import threading
from collections import OrderedDict
from datetime import datetime

import pytest

from chat_fixtures import until, user_says
from notes_fixtures import notes_cfg, write_notes

from celine.conversations import store as conversations, tree
from celine.kb import semantic
from celine.kb.embed import PROBES, truncate
from celine.kb.importers import Unreachable
from celine.skills import note_feelings, note_vectors, recall

pytestmark = pytest.mark.anyio

# the fake model's meanings: each group of words is one dimension
TOPICS = (("kite", "kites", "breeze", "gusts", "flying", "windy"),
          ("tulip", "tulips", "bulb", "bulbs", "planted"),
          ("bread", "dough", "loaf"),
          ("climb", "climbing", "boulder"),
          ("lighthouse", "harbour"),
          ("chess", "openings"))
WORD = re.compile(r"[a-z]+")
NOON = "2026-10-01T12:00:00+00:00"

KITES = ("keys: kite-habits\n\nWhat I do outdoors.\n\n## Weekends\nOn windy Saturdays I go "
         "flying my red kite at the dunes until the gusts drop.\n\n## Gear\nThe spare line "
         "lives in the blue box.\n")
GARDEN = ("keys: plot-notes\n\nThe plot behind the house.\n\n## Paths\nGravel between the "
          "beds, raked in March.\n\n## Spring\nThe tulip bulbs get planted by the shed in "
          "October, ten to a row.\n")
BREAD = "keys: oven-log\n\n## Starter\nThe dough rises overnight before the loaf goes in.\n"
BREEZE = "what do you get up to when the breeze picks up?"


def vec(t: str, base=(0.05, 0.05)) -> list[float]:
    """How often each topic comes up in `t`, and a little of everything (`base`)."""
    words = WORD.findall(t.lower())
    return [float(sum(w in group for w in words)) for group in TOPICS] + list(base)


class Fake:
    """A model of the Topic search role: every request it was given."""

    def __init__(self, ref="home/embed", first=True, base=(0.05, 0.05)):
        self.calls: list[list[str]] = []
        self.base = base
        fp = tuple(tuple(truncate(vec(p, base), 8)) for p in PROBES)
        self.model = note_vectors.Model(
            ref, first, fp, {"url": "http://embedder/v1/embeddings", "model": "embed",
                             "dims": 8, "workers": 1, "query_prefix": ""}, self.embed)

    def embed(self, s, texts):
        self.calls.append(list(texts))
        return [vec(t, self.base) for t in texts]


def use(monkeypatch, *fakes: Fake) -> None:
    """The role's models that answer, in order; the first answers queries, and the live
    path embeds with it too."""
    q = fakes[0]
    monkeypatch.setattr(note_vectors, "_models", lambda cfg: iter([f.model for f in fakes]))
    monkeypatch.setattr(note_vectors, "_query_model", lambda cfg: q.model)
    monkeypatch.setattr(recall, "_model",
                        lambda cfg: ((q.model.ref, 0), "", lambda texts: q.embed({}, texts)))


@pytest.fixture
def home(monkeypatch):
    fake = Fake()
    use(monkeypatch, fake)
    monkeypatch.setattr(semantic, "embeddings_available", lambda cfg: True)
    monkeypatch.setattr(recall, "_kept", OrderedDict())
    return fake


def _cfg(tmp_path):
    cfg = notes_cfg(tmp_path)
    cfg.r = lambda key: None
    return cfg


async def _notes(store, cfg, files: dict[str, str]) -> None:
    await write_notes(store, cfg, files)
    t = datetime.fromisoformat(NOON).timestamp()
    for rel in files:
        os.utime(cfg.agent.notebook / rel, (t, t))


async def _index(store, cfg) -> None:
    while await note_vectors.one_pass(cfg, store):
        pass
    assert await note_vectors.index(cfg, store) is not None


async def _say(store, cfg, cid, text):
    mid, tid, _ = await user_says(store, cid, text)
    return await recall.block(cfg, store, cid, tid, {"id": mid, "content": text})


async def _answer(store, cid):
    mid, tid = await store.read(lambda c: c.execute(
        "SELECT id, turn_id FROM messages WHERE conversation_id=? AND role='user' "
        "ORDER BY rowid DESC LIMIT 1", (cid,)).fetchone())
    reply = await tree.start_assistant_message(store, cid, mid, tid)
    await tree.finish_assistant_message(store, cid, reply, "ok", None)
    await store.write(lambda c: c.execute("UPDATE turns SET state='done'"))


async def test_a_note_known_by_its_own_label_comes_back_by_meaning(store, tmp_path, home):
    """Its only key is the writer's own label (kite-habits); the message says the topic
    in other words. Only the message is embedded, and the note comes by meaning."""
    cfg = _cfg(tmp_path)
    await _notes(store, cfg, {"hobbies/outdoors.md": KITES, "lore/garden.md": GARDEN})
    await _index(store, cfg)
    home.calls.clear()
    cid = await conversations.create(store)
    text, report = await _say(store, cfg, cid, BREEZE)
    assert home.calls == [[BREEZE]], "only its own words"
    assert text.startswith(f"{recall.HEAD} sections of your notes this message brings up")
    assert "### hobbies/outdoors.md#Weekends (by meaning, " in text
    assert "until the gusts drop" in text and "#Gear" not in text and "garden" not in text
    got = {c["id"]: (c["by"], c["state"]) for c in report["candidates"]}
    assert got["hobbies/outdoors.md#Weekends"] == (recall.BY_MEANING, recall.SHOWN)
    assert got["hobbies/outdoors.md#Gear"] == (recall.BY_MEANING, recall.BELOW)
    assert report["meaning_floor"] == 0.675
    assert "\u2014" not in text and "\u2013" not in text


async def test_a_talk_naming_the_keys_of_many_notes_leaves_the_meaning_lane_its_room(
        store, tmp_path, home):
    """The keyed sections of a talk whose words are keys of many notes filled every
    candidate slot, so in a busy chat no section ever came by meaning: each lane keeps
    CANDIDATES of its own, and a keyed note is graded on every section, not its first ones."""
    cfg = _cfg(tmp_path)
    clubs = {f"clubs/night{i:02d}.md": f"keys: pier\n\n## Night {i}\nChess openings for "
             f"the club.\n" for i in range(recall.CANDIDATES + 5)}
    late = ("keys: pier\n\n" + "".join(f"## Tide {i}\nChess openings again.\n\n"
                                       for i in range(recall.NOTE_SECTIONS + 2))
            + "## Lamp\nThe breeze off the pier gets windy at dusk.\n")
    await _notes(store, cfg, {"hobbies/outdoors.md": KITES, "lore/coast.md": late, **clubs})
    await _index(store, cfg)
    cid = await conversations.create(store)
    text, report = await _say(store, cfg, cid, "down at the pier, what do you get up to "
                                               "when the breeze picks up?")
    assert "### hobbies/outdoors.md#Weekends (by meaning, " in text, text
    assert "### lore/coast.md#Lamp (by key, " in text, "the answer past the first sections"
    lanes = [c["by"] for c in report["candidates"]]
    assert lanes.count(recall.BY_KEY) == recall.CANDIDATES and recall.BY_MEANING in lanes


async def _kept(store, cfg, cid, text, at):
    """A user message at `at`, its block stored as turns/message_context.ensure keeps it."""
    mid, tid, _ = await user_says(store, cid, text)
    await store.write(lambda c: c.execute("UPDATE messages SET created_at=? WHERE id=?",
                                          (at, mid)))
    got = await recall.block(cfg, store, cid, tid, {"id": mid, "content": text,
                                                    "created_at": at})
    await store.write(lambda c: c.execute(
        "INSERT INTO message_context(message_id, text, report) VALUES(?,?,?) ON CONFLICT"
        "(message_id) DO UPDATE SET text=excluded.text, report=excluded.report",
        (mid, got[0], json.dumps({"notebook": got[1]}))))
    return got


async def test_the_first_block_of_a_day_counts_yesterdays_sections_and_the_fresh_ones(
        store, tmp_path, home):
    """The first block of a day in the agent's own conversations opens with yesterday's
    count, its days in the app's zone: the sections shown by key and by meaning, and how
    many came from a note changed in the 24 hours before its message. A sub-agent's blocks
    neither count nor carry it, and a later block that day does not."""
    cfg = _cfg(tmp_path)
    cfg.timezone = "America/New_York"
    await _notes(store, cfg, {"hobbies/outdoors.md": KITES, "lore/garden.md": GARDEN})
    t = datetime.fromisoformat("2026-10-05T10:00:00+00:00").timestamp()
    os.utime(cfg.agent.notebook / "lore/garden.md", (t, t))
    await _index(store, cfg)
    one = await conversations.create(store)
    sub = await conversations.create(store, agent_of=one, agent_name="scout")
    tulips = "when do the tulips go in the ground?"
    # Sun 4 Oct, 23:00 in New York
    text, _ = await _kept(store, cfg, one, BREEZE, "2026-10-05T03:00:00.000+00:00")
    assert not text.startswith(f"{recall.HEAD} yesterday"), "nothing to count before it"
    # Mon 5 Oct: the first block counts Sunday
    two = await conversations.create(store)
    text, report = await _kept(store, cfg, two, BREEZE, "2026-10-05T15:00:00.000+00:00")
    assert text.startswith(
        "[your memory] yesterday, Sun 4 Oct, in 1 block: 0 sections of your notes came by "
        "key (0 from notes changed in the 24 hours before) and 2 by meaning (0 from notes "
        "changed in the 24 hours before).\n\n[your memory] sections of your notes"), text
    assert [(s["id"], s["by"], s["changed"]) for s in report["shown"]] == [
        (f"hobbies/outdoors.md{part}", recall.BY_MEANING, "2026-10-01T12:00:00.000+00:00")
        for part in ("", "#Weekends")], "the note's head and the Weekends part"
    text, report = await _kept(store, cfg, await conversations.create(store), tulips,
                               "2026-10-05T16:00:00.000+00:00")
    assert "#Spring (by meaning, " in text and "yesterday" not in text and "day" not in report
    text, _ = await _kept(store, cfg, sub, BREEZE, "2026-10-05T17:00:00.000+00:00")
    assert "#Weekends (by meaning, " in text, "a sub-agent's section, not counted"
    # Mon 5 Oct, 22:00 in New York
    text, _ = await _kept(store, cfg, await conversations.create(store),
                          "what do my plot-notes say about the tulips?",
                          "2026-10-06T02:00:00.000+00:00")
    assert "### lore/garden.md#Spring (by key, " in text and "#Paths" not in text
    # Tue 6 Oct: the sub-agent's first block carries no count, the agent's own does
    await _answer(store, sub)
    text, report = await _kept(store, cfg, sub, "any news from the lighthouse?",
                               "2026-10-06T12:00:00.000+00:00")
    assert text == recall.NOTHING and "day" not in report
    three = await conversations.create(store)
    text, report = await _kept(store, cfg, three, "any news from the lighthouse?",
                               "2026-10-06T13:00:00.000+00:00")
    assert text == (
        "[your memory] yesterday, Mon 5 Oct, in 3 blocks: 1 section of your notes came by "
        "key (1 from notes changed in the 24 hours before) and 3 by meaning (1 from notes "
        "changed in the 24 hours before).\n\n" + recall.NOTHING)
    assert report["day"] == "2026-10-06"
    assert report["yesterday"] == {"blocks": 3, recall.BY_KEY: [1, 1],
                                   recall.BY_MEANING: [3, 1], "unrecorded": 0, "unanswered": 0}
    await _answer(store, three)
    text, report = await _kept(store, cfg, three, "any news from the lighthouse?",
                               "2026-10-06T14:00:00.000+00:00")
    assert text == recall.NOTHING and "day" not in report


async def test_the_count_says_which_kind_of_null_it_is(store, tmp_path, home):
    """A zero is told from an empty day: the count names the sections shown before it
    began (no lane kept) and the blocks the embedding model did not answer for, and a day
    with no block says so. Before the first block there is nothing to count."""
    cfg = _cfg(tmp_path)
    await _notes(store, cfg, {"hobbies/outdoors.md": KITES})
    await _index(store, cfg)

    async def stored(at, report):
        cid = await conversations.create(store)
        mid, _, _ = await user_says(store, cid, "hello")
        await store.write(lambda c: c.execute(
            "UPDATE messages SET created_at=? WHERE id=?", (at, mid)))
        await store.write(lambda c: c.execute(
            "INSERT INTO message_context(message_id, text, report) VALUES(?,?,?) ON "
            "CONFLICT(message_id) DO UPDATE SET text=excluded.text, report=excluded.report",
            (mid, "", json.dumps({"notebook": report}))))
    await stored("2026-10-03T09:00:00.000+00:00",
                 {"shown": [{"id": "hobbies/outdoors.md#Gear", "hash": "0123456789ab"}]})
    await stored("2026-10-03T10:00:00.000+00:00",
                 {"shown": [], "candidates": [], "error": recall.LATE_QUERY})
    text, _ = await _kept(store, cfg, await conversations.create(store), BREEZE,
                          "2026-10-04T12:00:00.000+00:00")
    assert text.startswith(
        "[your memory] yesterday, Sat 3 Oct, in 2 blocks: 0 sections of your notes came by "
        "key (0 from notes changed in the 24 hours before) and 0 by meaning (0 from notes "
        "changed in the 24 hours before), 1 more came before the count began, with no "
        "record of how, and 1 block brought no notes because the embedding model did not "
        "answer.\n\n[your memory] sections of your notes"), text
    text, report = await _kept(store, cfg, await conversations.create(store),
                               "any news from the lighthouse?", "2026-10-06T12:00:00.000+00:00")
    assert text == "[your memory] yesterday, Mon 5 Oct: no message brought a [your memory] " \
                   "block.\n\n" + recall.NOTHING
    assert report["yesterday"]["blocks"] == 0


async def test_the_section_that_holds_the_answer_comes_with_its_date_and_feeling(
        store, tmp_path, home):
    """The answer sits in a later section's body, not in the note's head: that section
    comes back, with the note's date and the feeling kept with its text."""
    cfg = _cfg(tmp_path)
    await _notes(store, cfg, {"lore/garden.md": GARDEN})
    await note_feelings.keep(store, "lore/garden.md", None, GARDEN, "hopeful", "c0")
    await _index(store, cfg)
    cid = await conversations.create(store)
    text, _ = await _say(store, cfg, cid, "when do the tulips go in the ground?")
    assert '### lore/garden.md#Spring (by meaning, 1.00, 1 Oct 2026, you felt "hopeful")\n' \
           "## Spring\nThe tulip bulbs get planted" in text, text
    assert "#Paths" not in text and "The plot behind the house" not in text


async def test_keyed_notes_come_as_before_and_recall_keys_keeps_a_note_to_them(
        store, tmp_path, home):
    """`recall: keys` keeps a note to its keys: no message brings it by meaning, its key
    still does, graded from its stored vectors. The line is a head line, so the feeling
    of the note's top stays on it."""
    kept = KITES.replace("keys: kite-habits\n", "keys: kite-habits\nrecall: keys\n")
    assert note_feelings.hashes(kept) == note_feelings.hashes(KITES)
    cfg = _cfg(tmp_path)
    await _notes(store, cfg, {"hobbies/outdoors.md": kept})
    await _index(store, cfg)
    cid = await conversations.create(store)
    text, report = await _say(store, cfg, cid, BREEZE)
    assert text == recall.NOTHING and report["candidates"] == []
    await _answer(store, cid)
    home.calls.clear()
    text, _ = await _say(store, cfg, cid, "tell me about my kite-habits")
    assert "### hobbies/outdoors.md#Weekends (by key, " in text
    assert home.calls == [["tell me about my kite-habits\nok"]], "the sections are stored"


async def test_what_the_block_says_when_nothing_comes(store, tmp_path, home, monkeypatch):
    """Three lines under the head, one each: nothing in the notes matched; nothing under
    a fenced conversation's folder matched; the model did not answer in time."""
    cfg = _cfg(tmp_path)
    await _notes(store, cfg, {"hobbies/outdoors.md": KITES, "agents/scout/log.md": BREAD})
    await _index(store, cfg)
    cid = await conversations.create(store)
    text, report = await _say(store, cfg, cid, "any news from the lighthouse?")
    assert text == recall.NOTHING == "[your memory] nothing in your notes matched this message."
    assert {c["state"] for c in report["candidates"]} == {recall.BELOW}
    sub = await conversations.create(store, agent_of=cid, agent_name="scout",
                                     notebook_folder="agents/scout")
    text, _ = await _say(store, cfg, sub, "any news from the lighthouse?")
    assert text == "[your memory] nothing under your folder agents/scout matched this message."
    await _answer(store, cid)
    go = threading.Event()

    def held(s, texts):
        go.wait()
        return home.embed(s, texts)
    monkeypatch.setattr(note_vectors, "_query_model",
                        lambda cfg: dataclasses.replace(home.model, embed=held))
    monkeypatch.setattr(recall, "EMBED_SECONDS", 0.05)
    text, report = await _say(store, cfg, cid, "any news from the lighthouse?")
    assert text == recall.NO_NOTES + recall.LATE_QUERY
    assert text == "[your memory] no notes came with this message: the embedding model took " \
                   "more than 10 s"
    assert report["error"] == recall.LATE_QUERY
    go.set()
    await until(lambda: not recall._late)


async def test_a_fenced_conversation_sees_nothing_outside_its_folder(store, tmp_path, home):
    """A sub-agent fenced to agents/scout asks what it can see: a note outside its folder
    that its message names by key and that means the same stays out, by key and by
    meaning; the one under its folder comes."""
    cfg = _cfg(tmp_path)
    outside = "keys: bread, kites\n\n## Baking\nBread dough, a loaf, kites and gusts.\n"
    await _notes(store, cfg, {"lore/mix.md": outside, "hobbies/outdoors.md": KITES,
                              "agents/scout/log.md": BREAD})
    await _index(store, cfg)
    root = await conversations.create(store)
    sub = await conversations.create(store, agent_of=root, agent_name="scout",
                                     notebook_folder="agents/scout")
    text, report = await _say(store, cfg, sub, "what can you see in your notes about bread "
                                               "and dough?")
    ids = [c["id"] for c in report["candidates"]]
    assert ids and all(i.startswith("agents/scout/") for i in ids), ids
    assert "### agents/scout/log.md#Starter (by meaning, " in text
    assert "lore/mix" not in text and "outdoors" not in text


async def test_until_the_index_is_ready_recall_is_keyed_and_live(
        store, tmp_path, home, monkeypatch):
    """Before the first full pass is done, a message with no key brings nothing and a key
    brings its note with the sections embedded live, as with the feature off."""
    cfg = _cfg(tmp_path)
    await _notes(store, cfg, {"hobbies/outdoors.md": KITES, "lore/garden.md": GARDEN})
    cid = await conversations.create(store)
    assert await _say(store, cfg, cid, BREEZE) is None, "no index, no key: no block"
    await _answer(store, cid)
    monkeypatch.setattr(note_vectors, "PASS_CHUNKS", 1)
    assert await note_vectors.one_pass(cfg, store) is True, "work is left"
    assert await note_vectors.index(cfg, store) is None
    home.calls.clear()
    text, _ = await _say(store, cfg, cid, "tell me about my kite-habits")
    assert "### hobbies/outdoors.md#Weekends (by key, " in text
    assert len(home.calls[-1]) > 1, "the talk and the sections, live"
    await _answer(store, cid)
    monkeypatch.setattr(note_vectors, "PASS_CHUNKS", 64)
    await _index(store, cfg)
    text, _ = await _say(store, cfg, cid, BREEZE)
    assert "### hobbies/outdoors.md#Weekends (by meaning, " in text


async def test_another_first_model_makes_every_vector_again(store, tmp_path, home, monkeypatch):
    """A later model whose vectors differ abstains: the index stays, and a message it
    would answer is keyed and live. A new first model takes the index over: every vector
    is made again, and recall by meaning waits until that is done."""
    cfg = _cfg(tmp_path)
    await _notes(store, cfg, {"hobbies/outdoors.md": KITES})
    await _index(store, cfg)
    count = "SELECT count(*) FROM notebook_vecs"
    made = await store.read(lambda c: c.execute(count).fetchone()[0])
    stranger = Fake(ref="spare/embed", first=False, base=(0.05, -0.05))
    use(monkeypatch, stranger)
    with pytest.raises(Unreachable):
        await note_vectors.one_pass(cfg, store)
    assert await note_vectors.index(cfg, store) is not None
    assert await store.read(lambda c: c.execute(count).fetchone()[0]) == made
    cid = await conversations.create(store)
    assert await _say(store, cfg, cid, BREEZE) is None, "keyed and live: no key, no block"
    await _answer(store, cid)

    new = Fake(ref="spare/embed", first=True, base=(0.05, -0.05))
    use(monkeypatch, new)
    monkeypatch.setattr(note_vectors, "PASS_CHUNKS", 1)
    assert await note_vectors.one_pass(cfg, store) is True
    assert await note_vectors.index(cfg, store) is None, "not ready until every vector is made"
    assert await store.read(lambda c: c.execute(count).fetchone()[0]) == 1
    monkeypatch.setattr(note_vectors, "PASS_CHUNKS", 64)
    await _index(store, cfg)
    assert (await note_vectors.index(cfg, store))["ref"] == "spare/embed"
    text, _ = await _say(store, cfg, cid, BREEZE)
    assert "### hobbies/outdoors.md#Weekends (by meaning, " in text


async def test_a_long_section_scores_its_best_chunk_and_shows_from_its_start(
        store, tmp_path, home):
    cfg = _cfg(tmp_path)
    long = "Nothing much happened today, the usual errands.\n" * 60 + \
        "Then the gusts came and the kite went flying.\n"
    pieces = note_vectors.chunks(long.strip())
    assert len(pieces) == 2 and all(len(p) <= note_vectors.CHUNK_CHARS for p in pieces)
    assert "\n".join(pieces) == long.strip()
    await _notes(store, cfg, {"diary/october.md": "keys: october\n\n## Diary\n" + long})
    await _index(store, cfg)
    cid = await conversations.create(store)
    text, _ = await _say(store, cfg, cid, BREEZE)
    assert "### diary/october.md#Diary (by meaning, " in text
    assert 'rest via notebook__read(path="diary/october.md")' in text


async def test_the_feature_row_says_how_far_the_index_is(store, tmp_path, home, monkeypatch):
    from types import SimpleNamespace
    cfg = _cfg(tmp_path)
    await _notes(store, cfg, {"hobbies/outdoors.md": KITES})
    services = SimpleNamespace(store=store)
    assert await note_vectors.probe(cfg, services) == {
        "state": "ready", "detail": "Indexing the notebook."}
    monkeypatch.setattr(note_vectors, "PASS_CHUNKS", 1)
    await note_vectors.one_pass(cfg, store)
    assert await note_vectors.probe(cfg, services) == {
        "state": "ready", "detail": "Indexing the notebook: 1 of 3 sections."}
    monkeypatch.setattr(note_vectors, "PASS_CHUNKS", 64)
    await _index(store, cfg)
    assert await note_vectors.probe(cfg, services) == {
        "state": "ready", "detail": "Ready: 3 sections of the notebook."}
