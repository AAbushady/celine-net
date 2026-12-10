"""A run's corrections (routines__amend, #172): the agent's correction of a finished run's
result is kept beside the run and shows above the result, newest first, in routines__read
and routines__list, in the run routes' answers and in {{result:<routine>}} for the runs
after it; the result stays as the run gave it. A run that is unknown or not finished, and
an empty text, are refused."""
from __future__ import annotations

import json
from datetime import date
from types import SimpleNamespace

import pytest

from celine.boot import load
from celine.conversations import store as conversations
from celine.schedules import Schedule, fill, runs as runs_mod, skill as skill_mod
from celine.schedules.skill import Routines
from celine.skills import ToolContext
from runs_fixtures import add_run

pytestmark = pytest.mark.anyio

RESULT = "Plans for the weekend.\nThe museum opens at 09:00."
FIRST = "The museum opens at 10:00, not 09:00.\nIt closes at 17:00."
SECOND = "The ferry runs on Sunday too."
EARLY, LATE = "2026-10-11T09:15:00.000+00:00", "2026-10-11T10:40:00.000+00:00"
SHOWN = ("  Your correction, written Sun 11 Oct 10:40: The ferry runs on Sunday too.\n"
         "  Your correction, written Sun 11 Oct 09:15: The museum opens at 10:00, not 09:00.\n"
         "    It closes at 17:00.\n"
         "  result: The museum opens at 09:00.")


@pytest.fixture
def cfg():
    c = load()
    c.timezone = "UTC"
    c.schedules = {"world": Schedule("world", "World", "0 2 * * *", "Go."),
                   "review": Schedule("review", "Review", "0 3 * * *", "Read {{result:world}}")}
    return c


async def _skill(store, cfg, monkeypatch, at: list[str]):
    """The routines skill in a chat, its clock giving the times of `at` in turn."""
    cid = await conversations.create(store, "Weekend")
    skill = Routines(cfg)
    skill.app = SimpleNamespace(cfg=cfg)
    times = iter(at)
    monkeypatch.setattr(skill_mod, "now", lambda: next(times))
    return skill, ToolContext(cid, "t", "k", store, cfg, None)   # type: ignore[arg-type]


async def _amends(store) -> list[tuple]:
    return await store.read(lambda c: [tuple(r) for r in c.execute(
        "SELECT run_id, text, at, conversation_id FROM run_amends ORDER BY id")])


async def test_an_amend_shows_above_the_result_and_the_result_stays(store, cfg, monkeypatch):
    await store.write(lambda c: add_run(c, "r1", "world", result=RESULT))
    skill, ctx = await _skill(store, cfg, monkeypatch, [EARLY, LATE])
    out = await skill.amend(ctx, "run:r1", FIRST)
    assert not out.is_error and out.content == \
        "Saved. It shows above the result of run:r1 (World Sat 10 Oct 02:00)."
    out = await skill.amend(ctx, "r1", f"  {SECOND}\n")
    assert out.content == ("Saved. It shows above the result of run:r1 (World Sat 10 Oct "
                           "02:00), the newest of its 2 corrections.")
    assert await _amends(store) == [("r1", FIRST, EARLY, ctx.conversation_id),
                                    ("r1", SECOND, LATE, ctx.conversation_id)], \
        "a later one stacks on the earlier, with when and where it was written"
    assert await store.read(lambda c: c.execute(
        "SELECT result FROM runs WHERE id = 'r1'").fetchone()[0]) == RESULT, "never changed"

    read = (await skill.read(ctx, "world")).content
    assert f"- run:r1 Sat 10 Oct 02:00 done\n{SHOWN}" in read, read
    listed = (await skill.list(ctx, runs=1)).content
    assert listed == f"- run:r1 World Sat 10 Oct 02:00 done\n{SHOWN}"

    told = await store.read(lambda c: [json.loads(d)["run"] for (d,) in c.execute(
        "SELECT data FROM global_events WHERE type = 'run.state' ORDER BY id")])
    assert [len(r["amends"]) for r in told] == [1, 2], "the page hears of each"
    assert await skill.ask_card({"run": "r1", "text": SECOND}) is None, \
        "Bastet's card shows its arguments whole"


async def test_a_wrong_run_an_unfinished_run_and_an_empty_text_are_refused(
        store, cfg, monkeypatch):
    def runs(c):
        add_run(c, "r1", "world", result=RESULT)
        add_run(c, "r10", "review", slot="2026-10-10T03:00:00.000+00:00", state="running")
        add_run(c, "abc123", "world", slot="2026-10-11T02:00:00.000+00:00", state="failed",
                error="No answer")
        add_run(c, "abc456", "world", slot="2026-10-12T02:00:00.000+00:00", state="waiting")
    await store.write(runs)
    skill, ctx = await _skill(store, cfg, monkeypatch, [EARLY, LATE])
    refused = {
        "run:zz": "Not saved: there is no run 'run:zz' (routines__read lists the runs).",
        " ": "Not saved: there is no run '' (routines__read lists the runs).",
        "abc": "Not saved: more than one run's id starts with 'abc', so give more of it.",
        "r10": "Not saved: run:r10 is running and has no result to correct until it finishes.",
        "run:abc4": "Not saved: run:abc456 is waiting and has no result to correct until it "
                    "finishes.",
    }
    for key, why in refused.items():
        out = await skill.amend(ctx, key, SECOND)
        assert out.is_error and out.content == why, key
    out = await skill.amend(ctx, "r1", " \n ")
    assert out.is_error and out.content == "Not saved: the text is empty."
    assert await _amends(store) == []

    assert not (await skill.amend(ctx, "r1", SECOND)).is_error, "r1 itself, not r10"
    assert not (await skill.amend(ctx, "run:abc1", FIRST)).is_error, \
        "a failed run has finished: a prefix names it"
    assert [a[0] for a in await _amends(store)] == ["r1", "abc123"]


async def test_a_later_run_reads_the_correction_before_the_result(store, cfg, monkeypatch):
    def runs(c):
        add_run(c, "r1", "world", result=RESULT, error="The note was written before 2 later "
                                                      "tool calls.")
        add_run(c, "r2", "review", slot="2026-10-10T03:00:00.000+00:00", state="failed",
                error="No answer")
    await store.write(runs)
    skill, ctx = await _skill(store, cfg, monkeypatch, [EARLY, LATE, LATE])
    before = await store.read(lambda c: runs_mod.results(c, "2026-10-10", cfg, None))
    for rid, text in (("r1", FIRST), ("r1", SECOND), ("r2", "Its note is complete.")):
        assert not (await skill.amend(ctx, rid, text)).is_error
    res = await store.read(lambda c: runs_mod.results(c, "2026-10-10", cfg, None))
    assert res["world"] == (
        f"Your correction, written Sun 11 Oct 10:40: {SECOND}\n\n"
        f"Your correction, written Sun 11 Oct 09:15: {FIRST}\n\n"
        f"The result as the run gave it:\n{before['world']}")
    assert res["review"] == ("Your correction, written Sun 11 Oct 10:40: Its note is "
                             "complete.\n\nThe result as the run gave it:\n(no result: No "
                             "answer)")
    filled = fill(cfg, cfg.schedules["review"].prompt, date(2026, 10, 10), res)
    assert filled.startswith(f"Read Your correction, written Sun 11 Oct 10:40: {SECOND}")


async def test_the_run_routes_carry_the_corrections_newest_first(tmp_path, monkeypatch, store):
    from settings_fixtures import client
    from test_routines_fail import _api
    app, cfg = await _api(tmp_path, monkeypatch, store)
    cfg.timezone = "UTC"
    cfg.schedules = {"world": Schedule("world", "World", "0 2 * * *", "Go.")}
    await store.write(lambda c: add_run(c, "r1", "world", result=RESULT))
    skill, ctx = await _skill(store, cfg, monkeypatch, [EARLY, LATE])
    await skill.amend(ctx, "r1", FIRST)
    await skill.amend(ctx, "r1", SECOND)
    amends = [{"text": SECOND, "at": LATE, "conversation_id": ctx.conversation_id},
              {"text": FIRST, "at": EARLY, "conversation_id": ctx.conversation_id}]
    async with client(app) as api:
        one = (await api.get("/api/runs/r1")).json()["run"]
        listed = (await api.get("/api/runs?day=2026-10-10")).json()["runs"]
    for run in (one, listed[0]):
        assert [{k: a[k] for k in ("text", "at", "conversation_id")} for a in run["amends"]] \
            == amends
        assert run["result"] == RESULT
