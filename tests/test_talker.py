"""The couch's quick voice against a fake model: while a game turn runs it answers the
user's messages with one short line each look (messages that came together get one), reacts
to a round's end once a round and only while the user watches, shows nothing for an empty
or skip answer, drops a line with a number none of its inputs hold or that comes after the
agent's own words, keeps its lines out of the transcript and runs nothing while switched
off."""
from __future__ import annotations

import json
import logging
from types import SimpleNamespace

import pytest

from celine.backends.base import BackendError, Done, TextDelta
from celine.backends.queue import Priority
from celine.boot import load
from celine.conversations import store as conversations, tree
from celine.core.ids import new_id
from celine.core.services import Services
from celine.couch import talker as talker_mod, watch
from celine.couch.talker import Talker
from celine.intercom import Intercom
from celine.settings import files as settings_files
from fake_backend import FakeBackend

pytestmark = pytest.mark.anyio

DIGEST = ("RETRO (PS1 / demo core) | step {step}/200 | time 3/60m | mode: solo\n"
          "FRAME: 4120 (~68.7s) | LAST: P1 seq:square (+28f)\n"
          "SIGNALS: self_hp=74 | opp_hp=31 | distance=180\n"
          "{pace}"
          "ACTIONS: press:<btn>, hold:<btn>:<f>, rules:<json>")
WATCHING = "WATCHING: Sam has the watch page open and sees your screen.\n"
WON = "PACE: woke on round_won after 412f\nEVENTS: P1 wins the round\n"
LOST = "PACE: woke on round_lost after 380f\nEVENTS: P2 wins the round\n"
# a round that ended early in a long pause: only the count since the agent's last act names it
LOST_IN_TALLY = ("PACE: woke on hit_taken after 90f\nEVENTS: P1 hits P2 (mid)\n"
                 "TALLY since frame 3900: hit_taken 5, round_lost 1\n")


class Game:
    """A conversation with a running game turn, its game results and the user's messages,
    on the test's clock."""

    def __init__(self, store, cfg, clock, cid: str, turn: str):
        self.store, self.cfg, self.clock, self.cid, self.turn = store, cfg, clock, cid, turn
        self.intercom = Intercom(store)
        self.step = 0

    async def writes(self, text: str, ago: float = 2) -> int:
        out = await self.intercom.send("user", f"agent:{self.cid}", text,
                                       created_at=self.clock.iso(-ago))
        assert out is not None and out["message_id"] is None, "it waits for the live turn"
        return out["intercom_id"]

    async def result(self, pace: str = "", watched: bool = True, ago: float = 1,
                     action: str = "seq:square,triangle", reason: str = "punish the whiff") -> str:
        """One play__act and its result, finished `ago` seconds ago."""
        self.step += 1
        content = (WATCHING if watched else "") + DIGEST.format(step=self.step, pace=pace)
        call = new_id()

        def fn(c):
            m = tree.append(c, self.store, self.cid, None, "assistant", "", "model")
            r = tree.append(c, self.store, self.cid, m["id"], "tool", content, "model")
            c.execute("INSERT INTO tool_calls(id, message_id, result_message_id, name, arguments, "
                      "state, started_at, finished_at) VALUES(?, ?, ?, 'play__act', ?, 'ok', ?, ?)",
                      (call, m["id"], r["id"], json.dumps({"session_id": "s1", "action": action,
                                                           "reason": reason}),
                       self.clock.iso(-ago - 1), self.clock.iso(-ago)))
        await self.store.write(fn)
        return call

    async def says(self, text: str, ago: float = 1) -> None:
        """The agent's own words in the conversation."""
        def fn(c):
            m = tree.append(c, self.store, self.cid, None, "assistant", text, "model")
            c.execute("UPDATE messages SET created_at=? WHERE id=?", (self.clock.iso(-ago), m["id"]))
        await self.store.write(fn)

    async def lines(self) -> list[dict]:
        return await self.store.read(lambda c: [dict(r) for r in c.execute(
            "SELECT text, kind, intercom_ids, tool_call_id, event, told_at FROM quick_lines "
            "WHERE conversation_id=? ORDER BY at", (self.cid,))])


class Model:
    """The chat model the quick voice binds: what it was bound with and asked, and its
    answers in turn."""

    def __init__(self, *answers: str):
        self.answers = list(answers)
        self.bound: list[dict] = []
        self.asked: list[list[dict]] = []

    def __call__(self, cid: str, **kw):
        self.bound.append({"cid": cid, **kw})
        backend = FakeBackend([TextDelta(self.answers.pop(0)), Done(reason="stop")])
        self.asked.append(backend.calls)
        return backend

    def ask(self, n: int = -1) -> str:
        return self.asked[n][0][1]["content"]

    def system(self, n: int = -1) -> str:
        return self.asked[n][0][0]["content"]


@pytest.fixture
def cfg():
    c = load()
    c.user = "Sam"
    return c


@pytest.fixture
async def game(store, cfg, clock, monkeypatch) -> Game:
    monkeypatch.setattr(talker_mod, "_now", lambda: clock.at)
    cid = await conversations.create(store, "Game night")

    def start(c):
        m = tree.append(c, store, cid, None, "user", "Play a round!", "user")
        c.execute("UPDATE messages SET created_at=? WHERE id=?", (clock.iso(-601), m["id"]))
        tid = tree.queue_turn(c, store, cid, m["id"])[0]
        c.execute("UPDATE turns SET created_at=? WHERE id=?", (clock.iso(-600), tid))
        return tid
    return Game(store, cfg, clock, cid, await store.write(start))


def _talker(game: Game, model: Model, cfg=None, playing: bool = True) -> Talker:
    services = Services(cfg=cfg or game.cfg, store=game.store,
                        dispatcher=SimpleNamespace(bound=model))  # type: ignore[arg-type]
    told = {"playing": playing, "game": "retro" if playing else None,
            "conversation_id": game.cid if playing else None}
    return Talker(services, SimpleNamespace(told=told))


def _general(cfg, **values):
    settings_files.write(cfg.data_dir / "settings", "general", values)
    c = load()
    c.user = cfg.user
    return c


async def test_a_message_gets_one_short_line_shown_on_the_couch(game, clock):
    await game.result()
    model = Model("Ha, thanks! That one was close.")
    talker = _talker(game, model)
    await talker.look()
    assert model.bound == [], "nothing to answer yet"

    iid = await game.writes("Nice dodge!")
    await talker.look()
    assert [b["cid"] for b in model.bound] == [game.cid]
    b = model.bound[0]
    assert (b["role"], b["priority"], b["thinking"], b["body"], b["fallback"], b["first"]) == (
        "chat", Priority.INTERACTIVE, "off", {"max_tokens": talker_mod.TOKENS}, False, True)
    ask, system = model.ask(), model.system()
    assert "this is your quick voice" in system and "Sam watches you from the couch" in system
    assert game.cfg.substitute(game.cfg.agent.persona).strip() in system
    assert 'Sam wrote just now:\n"Nice dodge!"' in ask
    assert "- seq:square,triangle (your reason: punish the whiff)" in ask
    assert "SIGNALS: self_hp=74 | opp_hp=31 | distance=180" in ask
    assert "ACTIONS:" not in ask and "WATCHING:" not in ask

    lines = await game.lines()
    assert [(x["text"], x["kind"], json.loads(x["intercom_ids"]), x["told_at"]) for x in lines] == [
        ("Ha, thanks! That one was close.", "message", [iid], None)]
    talk = await game.store.read(lambda c: watch.talk(c, game.cid, clock.at))
    assert [(t["by"], t["text"]) for t in talk] == [("user", "Play a round!"),
                                                    ("quick", "Ha, thanks! That one was close.")]
    # never a message of the transcript
    said = await game.store.read(lambda c: [r[0] for r in c.execute(
        "SELECT content FROM messages WHERE conversation_id=? AND role='assistant'", (game.cid,))])
    assert "Ha, thanks! That one was close." not in said

    await talker.look()
    assert len(model.bound) == 1, "each message once"


async def test_messages_that_came_together_get_one_line(game, clock):
    model = Model("You two are loud tonight.")
    talker = _talker(game, model)
    old = await game.writes("From long ago.", ago=200)
    first = await game.writes("Go left!", ago=3)
    second = await game.writes("No, right!", ago=2)
    await talker.look()
    assert len(model.bound) == 1
    assert 'Sam wrote just now:\n"Go left!"\n"No, right!"' in model.ask()
    assert "From long ago." not in model.ask()
    lines = await game.lines()
    assert [json.loads(x["intercom_ids"]) for x in lines] == [[first, second]]
    assert old not in json.loads(lines[0]["intercom_ids"])

    # a new talker (a restart) leaves what was answered answered
    again = Model("Again?")
    await _talker(game, again).look()
    assert again.bound == []


async def test_a_round_end_gets_at_most_one_reaction_and_only_while_watched(game, clock):
    model = Model("Yes! Got that one.", "Ugh, they read me.")
    talker = _talker(game, model)
    await game.result(ago=30)
    await talker.look()
    assert model.bound == []

    won = await game.result(pace=WON, ago=20)
    await talker.look()
    assert len(model.bound) == 1
    assert "The round just ended. The game says:\nPACE: woke on round_won after 412f\n" \
           "EVENTS: P1 wins the round" in model.ask()
    lines = await game.lines()
    assert [(x["kind"], x["tool_call_id"], x["event"]) for x in lines] == [("round", won, "round_won")]

    # the same round's end again in the next result (a look): no second reaction
    await game.result(pace=WON, ago=15)
    await talker.look()
    assert len(model.bound) == 1

    # the next round, ended while nobody watches: nothing
    await game.result(ago=12)
    await game.result(pace=LOST, watched=False, ago=10)
    await talker.look()
    assert len(model.bound) == 1

    await game.result(ago=8)
    await game.result(pace=LOST_IN_TALLY, ago=6)
    await talker.look()
    assert len(model.bound) == 2
    assert [x["event"] for x in await game.lines()] == ["round_won", "round_lost"]


async def test_a_message_at_a_round_end_gets_one_line_that_knows_both(game, clock):
    model = Model("Told you we had it!")
    talker = _talker(game, model)
    await game.result(ago=30)
    await talker.look()
    iid = await game.writes("We won it!")
    won = await game.result(pace=WON, ago=1)
    await talker.look()
    assert len(model.bound) == 1
    assert '"We won it!"' in model.ask() and "PACE: woke on round_won" in model.ask()
    lines = await game.lines()
    assert [(x["kind"], json.loads(x["intercom_ids"]), x["tool_call_id"], x["event"])
            for x in lines] == [("message", [iid], won, "round_won")]


async def test_an_empty_or_skip_answer_shows_nothing(game, clock):
    model = Model("  \n", "Skip.")
    talker = _talker(game, model)
    await game.writes("Anything?")
    await talker.look()
    await game.result(ago=10)
    await game.result(pace=WON, ago=1)
    await talker.look()
    assert len(model.bound) == 2
    assert await game.lines() == []
    talk = await game.store.read(lambda c: watch.talk(c, game.cid, clock.at))
    assert [t for t in talk if t["by"] == "quick"] == []


class Failing:
    """A chat model that fails before its first word."""
    name, model, supports_tools = "fake", "fake-1", True

    async def stream(self, messages, tools, body=None):
        raise BackendError("The model server answered with error 500.")
        yield


async def test_a_failed_call_shows_nothing_and_asks_nothing_again(game, clock, caplog):
    bound: list[str] = []

    def failing(cid, **kw):
        bound.append(cid)
        return Failing()
    services = Services(cfg=game.cfg, store=game.store,
                        dispatcher=SimpleNamespace(bound=failing))  # type: ignore[arg-type]
    talker = Talker(services, SimpleNamespace(told={"playing": True, "game": "retro",
                                                    "conversation_id": game.cid}))
    await game.writes("You there?")
    with caplog.at_level(logging.WARNING, logger="celine.couch.talker"):
        await talker.look()
        await talker.look()
    assert bound == [game.cid] and await game.lines() == []
    assert [r.event for r in caplog.records if getattr(r, "event", "").startswith("couch.")] == [
        "couch.quick_failed"]


async def test_a_line_with_a_number_none_of_its_inputs_hold_is_dropped(game, clock, caplog):
    await game.result()
    model = Model("That was hit 4817 for sure.", "Still 74 left, we are fine.")
    talker = _talker(game, model)
    await game.writes("How many hits was that?")
    with caplog.at_level(logging.WARNING, logger="celine.couch.talker"):
        await talker.look()
    assert await game.lines() == []
    dropped = [r for r in caplog.records if getattr(r, "event", None) == "couch.quick_dropped"]
    assert len(dropped) == 1 and dropped[0].numbers == ["4817"]

    await game.writes("And your health?")
    await talker.look()
    assert [x["text"] for x in await game.lines()] == ["Still 74 left, we are fine."]


async def test_a_line_that_comes_after_the_agents_own_answer_is_dropped(game, clock):
    model = Model("On it!")
    talker = _talker(game, model)
    await game.writes("Grab the key!", ago=5)
    await game.says("Grabbing the key now.", ago=1)
    await talker.look()
    assert len(model.bound) == 1
    assert await game.lines() == []


async def test_it_runs_nothing_while_switched_off_idle_or_not_playing(game, clock, cfg):
    model = Model()
    await game.writes("Hello?")
    await _talker(game, model, cfg=_general(cfg, quick_voice=False)).look()
    await _talker(game, model, playing=False).look()
    assert model.bound == []

    # round reactions off: a round's end gets nothing, a message still its line
    model = Model("Hi Sam!", "Hi again!")
    off = _talker(game, model, cfg=_general(cfg, quick_reactions=False))
    await game.result(ago=10)
    await off.look()
    model.bound.clear()
    await game.result(pace=WON, ago=1)
    await off.look()
    assert model.bound == []
    await game.writes("Hi!")
    await off.look()
    assert "The round just ended" not in model.ask()

    # no live turn: nothing
    idle = Model()
    await game.writes("Still there?")
    await game.store.write(lambda c: c.execute("UPDATE turns SET state='done' WHERE id=?",
                                               (game.turn,)))
    await _talker(game, idle).look()
    assert idle.bound == []
