"""past_conversations__find_writer: who first wrote some words in the app, and where, by
quotes.py's lookup; and a quote a note gives with its source, checked against that
message when the note is saved. The agent credited the user with a line of its own while
the transcript was open; the record settles it."""
from __future__ import annotations

import pytest

from chat_fixtures import user_says

from celine.boot import load
from celine.conversations import store as conversations, tree
from celine.intercom import store as rows
from celine.skills import ToolContext, tool_rows
from celine.skills.conversations import PastConversations
from celine.skills.notebook import Notebook

pytestmark = pytest.mark.anyio

LINE = "try the next one whenever"


@pytest.fixture
def cfg():
    c = load()
    c.user = "Sam"
    c.timezone = "UTC"
    return c


def _at(c, mid: str, at: str) -> None:
    c.execute("UPDATE messages SET created_at=? WHERE id=?",
              (f"2026-10-01T{at}:00.000+00:00", mid))


async def _recipes(store) -> str:
    """The user's recipes with typos at 21:00, its reply that cleans one up at 21:01, and
    a line of its own at 21:27."""
    cid = await conversations.create(store, "Recipes")

    def fn(c):
        m = tree.append(c, store, cid, None, "user",
                        "the second recipie is better tbh, the sause is grate", "user")
        r = tree.append(c, store, cid, m["id"], "assistant",
                        "The sauce is great, noted.", "model")
        s = tree.append(c, store, cid, r["id"], "assistant", f"\n\n{LINE}.", "model")
        for row, at in ((m, "21:00"), (r, "21:01"), (s, "21:27")):
            _at(c, row["id"], at)
    await store.write(fn)
    return cid


async def _ask(store, cfg, words: str, here: str, turn: str = "t"):
    ctx = ToolContext(conversation_id=here, turn_id=turn, tool_call_id="x", store=store,
                      config=cfg, emit=None)
    return await PastConversations(cfg).find_writer(ctx, words)


async def test_its_own_line_the_users_line_and_a_cleaned_up_one(store, cfg):
    dish = await _recipes(store)
    here = await conversations.create(store, "Daydream")
    name = cfg.substitute("{{name}}")
    where = f'"Recipes" (conversation {dish[:8]}, #{{}}, Thu 1 Oct {{}})'

    own = await _ask(store, cfg, "  Try the next one, whenever! ", here)
    assert not own.is_error
    assert own.content == (f"First written by {name} (yours) in {where.format(3, '21:27')}.\n"
                           "Sam never wrote these words.")
    assert own.display == {"words": "Try the next one, whenever!", "who": "agent"}
    assert tool_rows.sentence("past_conversations__find_writer",
                              {"words": "Try the next one, whenever!"}, own.display) == \
        'Looked up who wrote "Try the next one, whenever!"'

    theirs = await _ask(store, cfg, "the second recipie is better", here)
    assert theirs.content == f"First written by Sam in {where.format(1, '21:00')}."

    # its reply wrote the words first, with the user's typos cleaned up
    cleaned = await _ask(store, cfg, "the sauce is great", here)
    assert cleaned.content == (
        f"First written by {name} (yours) in {where.format(2, '21:01')}.\n"
        f"Sam wrote words like them earlier, in {where.format(1, '21:00')}.")


async def test_nobodys_words_a_short_phrase_and_what_this_turn_wrote(store, cfg):
    await _recipes(store)
    here = await conversations.create(store, "Daydream")
    none = await _ask(store, cfg, "send me another one later", here)
    assert none.content == (
        'No message or intercom message in this app holds "send me another one later".\n'
        "Nor did Sam write anything like them. The match needs the exact words: try a "
        "shorter piece if the wording may be off.")
    short = await _ask(store, cfg, "the sauce", here)
    assert short.is_error and short.content == (
        "That is too short to tell apart. Give at least 3 words and 12 characters, in their "
        "exact words.")

    # the reply that asks, in this turn, is no source of its own words
    def reply(c):
        m = tree.append(c, store, here, None, "assistant",
                        'you said "the kettle sings at noon"', "model", turn_id="t-now")
        _at(c, m["id"], "23:30")
    await store.write(reply)
    asked = await _ask(store, cfg, "the kettle sings at noon", here, turn="t-now")
    assert asked.content.startswith("No message or intercom message in this app holds ")
    later = await _ask(store, cfg, "the kettle sings at noon", here, turn="t-next")
    assert later.content == (
        f"First written by {cfg.substitute('{{name}}')} (yours) in \"Daydream\" "
        f"(conversation {here[:8]}, #1, Thu 1 Oct 23:30).\nSam never wrote these words.")


async def test_the_question_that_started_the_turn_is_no_source_of_its_words(store, cfg):
    here = await conversations.create(store, "Chat")

    def ask(c):
        m = tree.append(c, store, here, None, "user",
                        'did I ever say "the kettle sings at noon"?', "user")
        return tree.queue_turn(c, store, here, m["id"])[0]
    turn = await store.write(ask)
    got = await _ask(store, cfg, "the kettle sings at noon", here, turn=turn)
    assert got.content.startswith("No message or intercom message in this app holds ")
    assert "Nor did Sam write anything like them." in got.content


async def test_a_tools_result_a_sub_agent_and_a_message_through_the_intercom(store, cfg):
    film = await conversations.create(store, "Film")

    def fn(c):
        m = tree.append(c, store, film, None, "user", "watch it with me", "user")
        r = tree.append(c, store, film, m["id"], "assistant", "", "model")
        t = tree.append(c, store, film, r["id"], "tool",
                        "12:40 Come on, you old bucket of bolts!", "model")
        c.execute("INSERT INTO tool_calls(id, message_id, result_message_id, name, arguments, "
                  "state) VALUES('w1', ?, ?, 'video__watch', '{}', 'ok')", (r["id"], t["id"]))
        s = tree.append(c, store, film, t["id"], "assistant",
                        "Come on, you old bucket of bolts, ha.", "model")
        for row, at in ((m, "20:00"), (r, "20:01"), (t, "20:02"), (s, "20:03")):
            _at(c, row["id"], at)
    await store.write(fn)
    here = await conversations.create(store, "Daydream")
    shown = await _ask(store, cfg, "you old bucket of bolts", here)
    assert shown.content == (
        f'First shown to you by a tool: the result of call w1 (video__watch) in "Film" '
        f"(conversation {film[:8]}, #2, Thu 1 Oct 20:02).\nSam never wrote these words.")

    sub = await conversations.create(store, "scout", agent_of=here, agent_name="scout",
                                     access="read")

    def report(c):
        m = tree.append(c, store, sub, None, "assistant", "three maps of the north coast",
                        "model")
        _at(c, m["id"], "22:00")
    await store.write(report)
    theirs = await _ask(store, cfg, "three maps of the north coast", here)
    assert theirs.content.startswith(f'First written by scout in "scout" (conversation '
                                     f"{sub[:8]}, #1, Thu 1 Oct 22:00).")
    mine = await _ask(store, cfg, "three maps of the north coast", sub)
    assert mine.content.startswith("First written by scout (yours) in ")

    # the user's message comes through the intercom: it is read where it landed
    barn = await conversations.create(store, "Barn")
    await user_says(store, barn, "the owls nest in the old barn")
    await store.write(lambda c: (
        c.execute("UPDATE messages SET created_at='2026-10-01T23:00:00.000+00:00' WHERE "
                  "conversation_id=?", (barn,)),
        c.execute("UPDATE intercom SET created_at='2026-10-01T22:59:59.000+00:00' WHERE "
                  "text='the owls nest in the old barn'")))
    owls = await _ask(store, cfg, "owls nest in the old barn", here)
    assert owls.content == (f'First written by Sam in "Barn" (conversation {barn[:8]}, #1, '
                            f"Thu 1 Oct 22:59).")

    # another sender on the intercom, by its address
    mail = await store.write(lambda c: rows.insert(
        c, "system:email", f"agent:{here}", "notice", "the parcel arrives on friday",
        created_at="2026-10-01T23:10:00.000+00:00"))
    parcel = await _ask(store, cfg, "the parcel arrives on friday", here)
    assert parcel.content.startswith(f"First written by the intercom sender system:email in "
                                     f"intercom message #{mail} (Thu 1 Oct 23:10).")


async def test_a_quote_with_its_source_in_a_note_is_checked_against_the_message(store, cfg):
    """A note's `Sam (1a2b3c4d #1): "..."` is checked when it is saved: the message is
    there, holds the words and is the named writer's. What is wrong is said in the
    save's answer, and the note keeps what was written."""
    dish = await _recipes(store)
    here = await conversations.create(store, "Daydream", kind="mission")
    ctx = ToolContext(here, "t", "x", store, cfg, None)
    nb = Notebook(cfg)
    await nb.seed(store)
    where = f'"Recipes" (conversation {dish[:8]}, #{{}}, Thu 1 Oct {{}})'
    good = (await nb.write(ctx, "people/sam-food.md",
                           f'Sam ({dish[:8]} #1): "the second recipie is better"\n'
                           f'I ({dish} #3): "{LINE}"', "food")).content
    assert "Quote check" not in good

    text = (f'- Sam ({dish[:8]} #3): "{LINE}"\n'
            f'- Sam ({dish[:8]} #1): "the pasta was cold"\n'
            f'- Sam ({dish[:8]} #9): "the sauce is great"\n'
            f'- Sam (deadbeef #2): "the sauce is great"\n')
    out = (await nb.write(ctx, "people/sam-dinner.md", text, "dinner")).content
    assert (f' Quote check: The quote "{LINE}", given to Sam, is from '
            f"{where.format(3, '21:27')}, which you wrote.") in out
    assert (f' Quote check: The quote "the pasta was cold" is not in '
            f"{where.format(1, '21:00')}, where Sam wrote \"the second recipie is better "
            f'tbh, the sause is grate".') in out
    assert (f' Quote check: The quote "the sauce is great" names #9 of "Recipes" '
            f"(conversation {dish[:8]}), which has 3 messages.") in out
    assert out.count("Quote check:") == 3, "at most three findings at once"
    held = (await nb.read(ctx, "people/sam-dinner.md")).content
    assert f'Sam ({dish[:8]} #3): "{LINE}"' in held, "the note keeps what was written"

    unknown = (await nb.write(ctx, "people/sam-lunch.md",
                              'Sam (deadbeef #2): "the sauce is great"', "lunch")).content
    assert (' Quote check: The quote "the sauce is great" names conversation deadbeef, and '
            "no conversation has that id.") in unknown
    edited = (await nb.edit(ctx, "people/sam-food.md", [
        {"op": "append", "text": f'Sam ({dish[:8]} #2): "The sauce is great, noted."'}])).content
    assert (f' Quote check: The quote "The sauce is great, noted.", given to Sam, is from '
            f"{where.format(2, '21:01')}, which you wrote.") in edited
