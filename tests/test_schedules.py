"""Schedules and runs (schedules/): the variables come from the run's night, missed slots
are caught up, a run waits for the runs it follows, for a model of its role and for the
user's chat, a run has one try (it waits for its model, fails once, resumes after a
restart), a reviewer and it alternate, the answer is written to the note and read by the
next run of the night."""
from __future__ import annotations

import json
import os
from contextlib import asynccontextmanager
import tomllib
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import anyio
import pytest

from celine import boot
from celine.backends.base import BackendError, Done, TextDelta, ToolCallDelta
from fake_backend import FakeBackend
from celine.boot import load
from celine.conversations import store as conversations, view
from celine.core.bus import EventBus
from celine.core.ids import iso
from celine.core.services import Services
from celine.intercom import Intercom
from celine.intercom.skill import IntercomSkill
from celine.schedules import Schedule, fill, runs as runs_mod
from celine.schedules.runs import CHECKED, MISSED, Scheduler
from celine.skills import Registry
from celine.skills.conversations import PastConversations
from celine.skills.notebook import Notebook
from celine.turns.dispatcher import Dispatcher
from chat_fixtures import until, user_says
from runs_fixtures import add_run

pytestmark = pytest.mark.anyio
UTC = timezone.utc


@pytest.fixture
def cfg():
    c = load()
    c.timezone = "UTC"
    c.settings.general.update({"max_concurrent_turns": 2})
    c.settings.features["done"] = True       # the onboarding is done: routines run
    c.user = "Joe"
    return c


def _s(name, cron="0 2 * * *", prompt="Go.", **kw) -> Schedule:
    return Schedule(name, kw.pop("label", name.title()), cron, prompt, **kw)


class Clock:
    def __init__(self, at: datetime):
        self.at = at

    def __call__(self) -> datetime:
        return self.at


def _app(store, cfg, backend=None, llm=None):
    reg = Registry()
    reg.add(Notebook(cfg))
    reg.add(PastConversations(cfg))
    reg.add(IntercomSkill(cfg))
    app = Services(cfg=cfg, store=store, registry=reg, llm=llm)
    app.dispatcher = SimpleNamespace(backend_factory=lambda: backend)
    app.intercom = Intercom(store)
    for s in reg.skills.values():
        s.app = app
    return app


@asynccontextmanager
async def _scheduler(store, cfg, app, backend, clock, routed=False):
    """A dispatcher and a scheduler on `clock`; `routed`: the run's backend comes from the
    router, not from the dispatcher's factory."""
    async with anyio.create_task_group() as tg:
        d = Dispatcher(store, cfg, EventBus(), lambda: backend, app.registry)
        await d.start(tg)
        app.dispatcher = SimpleNamespace(backend_factory=None, notify=d.notify,
                                         on_end=d.on_end) if routed else d
        app.intercom = Intercom(store, d.notify)
        sched = Scheduler(app, clock)
        sched._tg = tg
        yield sched
        await d.stop()
        tg.cancel_scope.cancel()


async def _runs(store) -> list[dict]:
    return await store.read(lambda c: [dict(r) for r in c.execute(
        "SELECT * FROM runs ORDER BY night, slot")])


async def test_the_variables_come_from_the_night_not_the_clock(cfg):
    text = ("{{date}} {{day_before}} {{weekday}} {{username}} {{name}} {{pronouns}} "
            "[{{result:world}}] [{{result:nope}}]")
    assert fill(cfg, text, date(2026, 10, 10), {"world": "Rain."}) == (
        f"2026-10-10 2026-10-09 Saturday Joe {cfg.name} she/her [Rain.] [(none)]")


async def test_missed_slots_are_made_oldest_first_and_older_than_a_week_skipped(
        store, cfg):
    cfg.schedules = {"world": _s("world"), "off": _s("off", on=False)}
    clock = Clock(datetime(2026, 10, 10, 11, tzinfo=UTC))
    sched = Scheduler(_app(store, cfg), clock)
    await sched.make_due()
    assert await _runs(store) == [], "the first look makes nothing that passed"
    await store.kv_set(CHECKED, iso(clock.at - timedelta(days=9)))
    await sched.make_due()
    got = [(r["night"], r["state"], r["reason"]) for r in await _runs(store)]
    assert got == [("2026-10-02", "skipped", MISSED), ("2026-10-03", "skipped", MISSED)] + [
        (f"2026-10-{d:02d}", "waiting", "") for d in range(4, 11)]
    assert all(r["finished_at"] for r in await _runs(store) if r["state"] == "skipped"), \
        "a missed slot is finished"
    await sched.make_due()
    assert len(await _runs(store)) == 9, "a slot has one run"


async def test_no_routine_runs_before_the_onboarding_is_done(store, cfg):
    """A fresh install at 18:58 with Radar at 09:00 and 17:00: switching Routines on
    during the onboarding makes no run, not the 17:00 that passed nor a slot that comes
    while it goes on; a run made by hand waits. Once done, the next slot runs."""
    cfg.settings.features.pop("done")
    cfg.schedules = {"radar": _s("radar", "0 9,17 * * *")}
    clock = Clock(datetime(2026, 10, 10, 18, 58, tzinfo=UTC))
    sched = Scheduler(_app(store, cfg), clock)
    started: list[str] = []
    sched._start = lambda r: started.append(r["schedule"])
    await sched.tick()
    assert await _runs(store) == []
    clock.at = datetime(2026, 10, 11, 9, 1, tzinfo=UTC)
    await sched.run_now("radar")
    await sched.tick()
    assert [r["slot"] for r in await _runs(store)] == [iso(clock.at.replace(microsecond=0))], \
        "the 09:00 slot during the onboarding is not made"
    assert started == [], "nothing starts before the onboarding is done"
    cfg.settings.features["done"] = True
    clock.at = datetime(2026, 10, 11, 17, 0, 30, tzinfo=UTC)
    await sched.tick()
    assert [r["slot"][11:16] for r in await _runs(store)] == ["09:01", "17:00"]
    assert started, "once it is done, the waiting runs start"


async def test_a_slot_that_passed_while_routines_were_off_is_never_caught_up(store, cfg):
    """Routines on until 08:00, off over the 09:00 slot, on again at 10:00: nothing is
    made for 09:00; the 17:00 slot is."""
    cfg.schedules = {"radar": _s("radar", "0 9,17 * * *")}
    clock = Clock(datetime(2026, 10, 10, 8, tzinfo=UTC))
    sched = Scheduler(_app(store, cfg), clock)
    await sched.make_due()
    await sched.forget()                  # Routines switched off (core/runners.py)
    clock.at = datetime(2026, 10, 10, 10, tzinfo=UTC)
    await sched.make_due()
    assert await _runs(store) == []
    clock.at = datetime(2026, 10, 10, 17, 1, tzinfo=UTC)
    await sched.make_due()
    assert [r["slot"][11:16] for r in await _runs(store)] == ["17:00"]


def test_a_cron_line_reads_in_words_and_any_other_shape_as_itself():
    from celine.schedules import words
    assert [words(c) for c in (
        "0 10-23/2 * * *", "0 9,17 * * *", "0 3 * * 0", "30 4 * * *", "0 8 * * 6,0",
        "0 9-17 * * 1-5", "0 1,13,20 * * *", "0 */2 * * *", "0 3 1 * *", "*/5 * * * *",
        "0 3/5 * * *", "0 5/2 * * *", "0 */5 * * *", "0 */7 * * *", "0 */9 * * *",
        "0 */6 * * *", "0 1-23/2 * * *",
    )] == [
        "Every 2 hours from 10:00 to 22:00", "Daily at 09:00 and 17:00", "Sundays at 03:00",
        "Daily at 04:30", "Weekends at 08:00", "Weekdays, every hour from 09:00 to 17:00",
        "Daily at 01:00, 13:00 and 20:00", "Every 2 hours", "0 3 1 * *", "*/5 * * * *",
        "Daily at 03:00, 08:00, 13:00, 18:00 and 23:00", "Every 2 hours from 05:00 to 23:00",
        "Daily at 00:00, 05:00, 10:00, 15:00 and 20:00", "Daily at 00:00, 07:00, 14:00 and 21:00",
        "Daily at 00:00, 09:00 and 18:00", "Every 6 hours", "Every 2 hours from 01:00 to 23:00"]
    for path in (Path(__file__).parents[1] / "config" / "schedules").glob("*.toml"):
        cron = tomllib.loads(path.read_text())["cron"]
        assert words(cron) != cron, f"{path.name}: {cron} in words"


async def test_slots_past_max_slots_are_made_by_the_next_look(store, cfg, monkeypatch):
    monkeypatch.setattr(runs_mod, "MAX_SLOTS", 3)
    cfg.schedules = {"tick": _s("tick", "0 * * * *")}
    clock = Clock(datetime(2026, 10, 10, 11, 30, tzinfo=UTC))
    sched = Scheduler(_app(store, cfg), clock)
    await store.kv_set(CHECKED, iso(clock.at - timedelta(hours=5)))
    await sched.make_due()
    assert len(await _runs(store)) == 3
    await sched.make_due()
    assert len(await _runs(store)) == 5, "no slot is dropped"


async def test_the_night_the_clocks_go_back_runs_two_am_once(store, cfg):
    cfg.timezone = "Europe/Berlin"
    cfg.schedules = {"tidy": _s("tidy", "0 2 * * *")}
    clock = Clock(datetime(2026, 10, 25, 3, tzinfo=UTC))
    await store.kv_set(CHECKED, iso(datetime(2026, 10, 24, 12, tzinfo=UTC)))
    await Scheduler(_app(store, cfg), clock).make_due()
    assert len(await _runs(store)) == 1


class Router:
    def __init__(self):
        self.why: str | None = "llama-swap does not answer"

    async def can_answer(self, role, probe=True):
        return self.why

    async def wait_change(self, timeout):
        await anyio.sleep(timeout)


async def test_a_run_waits_for_a_model_and_for_what_it_follows_then_runs_its_own_night(
        store, cfg):
    cfg.schedules = {"world": _s("world", prompt="News of {{day_before}}?"),
                     "day": _s("day", "0 3 * * *", "Day after [{{result:world}}]",
                               after=("world",))}
    router = Router()
    clock = Clock(datetime(2026, 10, 9, 1, tzinfo=UTC))
    backend = FakeBackend(echo=True)
    app = _app(store, cfg, backend, llm=SimpleNamespace(router=router))
    async with _scheduler(store, cfg, app, backend, clock, routed=True) as sched:
        await sched.make_due()
        clock.at = datetime(2026, 10, 10, 1, tzinfo=UTC)   # the host was off all night
        await sched.tick()
        rows = await _runs(store)
        assert [(r["night"], r["schedule"], r["state"]) for r in rows] == [
            ("2026-10-09", "world", "waiting"), ("2026-10-09", "day", "waiting")]
        assert rows[0]["reason"] == "Waiting for a model. llama-swap does not answer"
        assert rows[1]["reason"] == "Runs after World"

        router.why = None                                 # the next day, Nix is on
        await sched.tick()
        assert sched.current == rows[0]["id"]
        await until(lambda: _state(store, rows[0]["id"], "done"))
        await sched.tick()
        await until(lambda: _state(store, rows[1]["id"], "done"))
    world, day = await _runs(store)
    assert "News of 2026-10-08?" in world["result"], "its own night, not today"
    assert f"[{world['result']}]" in day["result"], "the result of the same night"
    cid = world["conversation_id"]
    assert cid not in [r["id"] for r in await conversations.background(
        store)], "a run is in Nights, not under Background tasks"
    title = await store.read(lambda c: c.execute("SELECT title FROM conversations WHERE id = ?",
                                                 (cid,)).fetchone()[0])
    assert title == "World, Fri 9 Oct", "the night in words"
    assert cid not in [c["id"] for c in await conversations.list(store)]


async def test_a_run_after_a_routine_that_failed_names_its_retry_and_when(store, cfg):
    """Self-review failed and runs again at 02:20 UTC: Reflection, which runs after it,
    says so in the retry's own words and its time in the app's zone, then that it runs."""
    cfg.timezone = "Europe/Berlin"                       # 02:00 UTC is 04:00 there
    cfg.schedules = {"review": _s("review", label="Self-review"),
                     "reflect": _s("reflect", label="Reflection", after=("review",))}
    await store.write(lambda c: (
        add_run(c, "f1", "review", state="failed"),
        add_run(c, "a1", "review", slot="2026-10-10T02:20:00.000+00:00", night="2026-10-10",
                state="waiting", reason="Retry of the 04:00 run", again_of="f1"),
        add_run(c, "r1", "reflect", state="waiting")))

    async def reason() -> str:
        return await store.read(lambda c: c.execute(
            "SELECT reason FROM runs WHERE id = 'r1'").fetchone()[0])
    clock = Clock(datetime(2026, 10, 10, 2, 10, tzinfo=UTC))
    backend = Hanging()
    async with _scheduler(store, cfg, _app(store, cfg, backend), backend, clock) as sched:
        await sched.tick()
        assert await reason() == "Runs after Self-review (retry of the 04:00 run, set for 04:20)"
        clock.at = datetime(2026, 10, 10, 2, 20, tzinfo=UTC)
        await sched.tick()
        assert sched.current == "a1", "the retry starts in the same look"
        assert await reason() == "Runs after Self-review (retry of the 04:00 run, running now)"
        await until(lambda: _live(store, "a1"))
        await sched.tick()
        assert await reason() == "Runs after Self-review (retry of the 04:00 run, running now)"
        await sched.end("a1", "stopped", "Stopped by Joe")
        await until(lambda: _idle(sched))


async def _state(store, rid, state) -> bool:
    r = await store.read(lambda c: c.execute("SELECT state FROM runs WHERE id = ?",
                                             (rid,)).fetchone())
    return r["state"] == state


async def test_a_renamed_routine_renames_its_runs_and_a_deleted_one_keeps_the_last_name(store, cfg):
    cfg.schedules = {"world": _s("world", label="World news")}
    sched = Scheduler(_app(store, cfg), Clock(datetime(2026, 10, 10, 14, tzinfo=UTC)))
    run = await sched.run_now("world")

    async def stored() -> str:
        return await store.read(lambda c: c.execute(
            "SELECT label FROM runs WHERE id = ?", (run["id"],)).fetchone()[0])
    assert await stored() == "World news"
    cfg.schedules = {"world": _s("world", label="The world")}
    await sched.make_due()
    assert await stored() == "The world", "Events, crumbs and approvals read the row's label"
    cfg.schedules = {}
    await sched.make_due()
    assert await stored() == "The world", "a run whose schedule is gone keeps the last one"


def test_today_lists_every_slot_still_to_come(cfg):
    from zoneinfo import ZoneInfo

    from celine.schedules import api as schedules_api
    ny = ZoneInfo("America/New_York")
    cfg.schedules = {"daydream": _s("daydream", "0 10-22/2 * * *"), "world": _s("world"),
                     "off": _s("off", "0 23 * * *", on=False)}
    now_ = datetime(2026, 11, 10, 9, 45, tzinfo=ny)
    taken = {("daydream", iso(datetime(2026, 11, 10, 14, tzinfo=ny)))}     # 14:00 has its run
    got = schedules_api._planned(cfg, taken, now_)
    assert [(p["schedule"], p["at"]) for p in got] == [
        ("daydream", at) for at in ("10:00", "12:00", "16:00", "18:00", "20:00", "22:00")], \
        "each slot left today but the one with its run; not tomorrow's 02:00, not a schedule that is off"
    assert got[0] == {"schedule": "daydream", "label": "Daydream",
                      "slot": "2026-11-10T15:00:00.000+00:00", "at": "10:00",
                      "display": {"words": "Scheduled", "tone": "muted"}}
    late = schedules_api._planned(cfg, set(), datetime(2026, 11, 10, 22, 0, tzinfo=ny))
    assert late == [], "at 22:00 the 22:00 slot has come, and nothing is left today"


async def test_a_moment_before_noon_is_that_dates_night_from_noon_the_next(store, cfg):
    from zoneinfo import ZoneInfo

    from celine.schedules import night_of, night_start, run_date
    berlin = ZoneInfo("Europe/Berlin")
    at17 = datetime(2026, 10, 10, 17, tzinfo=berlin)
    assert run_date(_s("radar", daytime=True), at17, berlin) == date(2026, 10, 10), \
        "a daytime job writes under today"
    assert run_date(_s("watch"), at17, berlin) == date(2026, 10, 11), "a night job its night"
    assert night_of(datetime(2026, 10, 10, 11, 59, tzinfo=berlin), berlin) == date(2026, 10, 10)
    assert night_of(datetime(2026, 10, 10, 12, 0, tzinfo=berlin), berlin) == date(2026, 10, 11)
    assert night_of(datetime(2026, 10, 10, 10, 30, tzinfo=UTC), berlin) == date(2026, 10, 11)
    assert night_start(date(2026, 10, 11), berlin) == datetime(2026, 10, 10, 12, tzinfo=berlin)
    cfg.schedules = {"world": _s("world", "0 23 * * *")}
    sched = Scheduler(_app(store, cfg), Clock(datetime(2026, 10, 10, 14, tzinfo=UTC)))
    now = await sched.run_now("world")
    assert (now["night"], now["day"]) == ("2026-10-11", "2026-10-10"), \
        "Run now: tonight's dates, listed under the calendar day of its slot"
    await store.kv_set(CHECKED, iso(datetime(2026, 10, 10, 14, tzinfo=UTC)))
    sched.now = Clock(datetime(2026, 10, 10, 23, 30, tzinfo=UTC))
    await sched.make_due()
    assert {r["night"] for r in await _runs(store)} == {"2026-10-11"}, "23:00 too"
    sched.now = Clock(datetime(2026, 10, 10, 22, 59, 30, tzinfo=UTC))
    assert sched.until_next() == 30, "it wakes at the next slot"


class Hanging(FakeBackend):
    async def stream(self, messages, tools, body=None):
        await anyio.sleep_forever()
        yield  # unreachable: makes this a generator


async def test_stop_ends_a_waiting_run_and_aborts_a_running_one(
        store, cfg):
    cfg.schedules = {"world": _s("world")}
    clock = Clock(datetime(2026, 10, 10, 2, tzinfo=UTC))
    backend = Hanging()
    app = _app(store, cfg, backend)
    await store.kv_set(CHECKED, iso(clock.at))
    async with _scheduler(store, cfg, app, backend, clock) as sched:
        waiting = await sched.run_now("world")
        stopped = await sched.end(waiting["id"], "stopped", cfg.substitute(runs_mod.STOPPED))
        assert (stopped["state"], stopped["reason"]) == ("stopped", "Stopped by Joe")
        assert await sched.end(waiting["id"], "stopped", "again") is None, "it has finished"

        clock.at += timedelta(minutes=1)
        run = await sched.run_now("world")
        await sched.tick()
        await until(lambda: _live(store, run["id"]))
        out = await sched.end(run["id"], "stopped", "Stopped by Joe")
        assert (out["state"], out["reason"]) == ("stopped", "Stopped by Joe")
        cid = out["conversation_id"]
        await until(lambda: _quiet(store, cid))
        assert (await store.read(lambda c: runs_mod.outcome(c, cid)))[0] == "aborted"
        await until(lambda: _idle(sched))
        [row] = [r for r in await _runs(store) if r["id"] == run["id"]]
        assert row["state"] == "stopped", "the cancelled try writes nothing after"


async def _live(store, rid) -> bool:
    r = await store.read(lambda c: c.execute(
        "SELECT state, conversation_id FROM runs WHERE id = ?", (rid,)).fetchone())
    return r["state"] == "running" and bool(r["conversation_id"]) and \
        not await _quiet(store, r["conversation_id"])


async def _quiet(store, cid) -> bool:
    from celine.activity import busy
    return await store.read(lambda c: not busy(c, cid))


async def _idle(sched) -> bool:
    return sched.current is None


class Failing(FakeBackend):
    async def stream(self, messages, tools, body=None):
        raise BackendError("the model broke")
        yield  # unreachable: makes this a generator


async def test_a_model_error_fails_the_run_then_three_runs_again_then_one_notice(
        store, cfg):
    cfg.schedules = {"world": _s("world")}
    backend = Failing()
    app = _app(store, cfg, backend)
    clock = Clock(datetime(2026, 10, 10, 2, tzinfo=UTC))
    async with _scheduler(store, cfg, app, backend, clock) as sched:
        run = await sched.run_now("world")
        await sched.tick()
        await until(lambda: _state(store, run["id"], "failed"))
        await until(lambda: _idle(sched))
        first, again = await _runs(store)
        assert first["state"] == "failed" and "the model broke" in first["error"]
        assert await _turns(store, first["conversation_id"]) == 1, "no second turn in it"
        assert (again["state"], again["again_of"], again["night"]) == (
            "waiting", first["id"], first["night"])
        assert again["reason"] == "Retry of the 02:00 run"
        await sched.tick()
        assert sched.current is None, "it waits for its time"

        for wait in runs_mod.RUN_AGAIN:
            assert again["slot"] == iso(clock.at + wait)
            assert await _notices(store) == 0, "a failure with a run again tells nothing yet"
            clock.at += wait
            await sched.tick()
            await until(lambda: _state(store, again["id"], "failed"))
            await until(lambda: _idle(sched))
            again = (await _runs(store))[-1]
        await sched.tick()
    rows = await _runs(store)
    assert [r["state"] for r in rows] == ["failed"] * 4, "it runs again three times"
    assert [r["again_of"] for r in rows[1:]] == [r["id"] for r in rows[:-1]]
    assert len({r["conversation_id"] for r in rows}) == 4, "each a fresh run"
    assert await _notices(store) == 1


async def _notices(store) -> int:
    return await store.read(lambda c: c.execute(
        "SELECT count(*) FROM global_events WHERE type = 'notice'").fetchone()[0])


async def _turns(store, cid) -> int:
    return await store.read(lambda c: c.execute(
        "SELECT count(*) FROM turns WHERE conversation_id = ?", (cid,)).fetchone()[0])


class Unreachable(FakeBackend):
    """The model server is down for the first call (the Router notes it), up after."""

    def __init__(self, router):
        super().__init__(echo=True)
        self.router, self.down = router, True

    async def stream(self, messages, tools, body=None):
        if self.down:
            self.down = False
            self.router.why = "llama-swap does not answer"
            e = BackendError("llama-swap refused the connection")
            e.unreachable = True
            raise e
        async for ev in super().stream(messages, tools, body):
            yield ev


async def test_an_unreachable_model_leaves_the_run_waiting_and_its_turn_goes_on_once_it_answers(
        store, cfg):
    cfg.schedules = {"world": _s("world", prompt="News of {{day_before}}?")}
    router = Router()
    router.why = None
    backend = Unreachable(router)
    app = _app(store, cfg, backend, llm=SimpleNamespace(router=router))
    async with _scheduler(store, cfg, app, backend, Clock(datetime(2026, 10, 10, 2, tzinfo=UTC)),
                          routed=True) as sched:
        run = await sched.run_now("world")
        await sched.tick()
        await until(lambda: _state(store, run["id"], "waiting"))
        await until(lambda: _idle(sched))
        [row] = await _runs(store)
        assert row["reason"] == "Waiting for a model. llama-swap does not answer"
        cid = row["conversation_id"]
        assert cid and await _turns(store, cid) == 1
        await sched.tick()
        [row] = await _runs(store)
        assert row["state"] == "waiting" and sched.current is None, "still down"
        router.why = None                        # the Router sees it answer
        await sched.tick()
        await until(lambda: _state(store, run["id"], "done"))
    [row] = await _runs(store)
    assert row["conversation_id"] == cid, "the same conversation"
    assert await _turns(store, cid) == 1, "the failed turn was continued, not asked again"
    assert "News of 2026-10-09?" in row["result"]


class NoModel(FakeBackend):
    """The turn gets no model (the Router finds none that answers), though the Router's
    state reads up by the time the run looks."""

    def __init__(self):
        super().__init__(echo=True)
        self.first = True

    async def stream(self, messages, tools, body=None):
        if self.first:
            self.first = False
            from celine.backends.router import NoModel as Gone
            raise Gone("gpu-box does not answer.")
        async for ev in super().stream(messages, tools, body):
            yield ev


async def test_a_turn_that_got_no_model_leaves_the_run_waiting_not_failed(store, cfg):
    cfg.schedules = {"world": _s("world", prompt="News of {{day_before}}?")}
    router = Router()
    router.why = None
    backend = NoModel()
    app = _app(store, cfg, backend, llm=SimpleNamespace(router=router))
    async with _scheduler(store, cfg, app, backend, Clock(datetime(2026, 10, 10, 2, tzinfo=UTC)),
                          routed=True) as sched:
        run = await sched.run_now("world")
        await sched.tick()
        await until(lambda: _state(store, run["id"], "waiting"))
        await until(lambda: _idle(sched))
        [row] = await _runs(store)
        assert row["reason"] == "Waiting for a model. gpu-box does not answer."
        await sched.tick()
        await until(lambda: _state(store, run["id"], "done"))
    [row] = await _runs(store)
    assert await _turns(store, row["conversation_id"]) == 1, "continued, not asked again"


async def test_time_waiting_for_a_model_does_not_count_against_the_ceiling(store, cfg):
    """A run whose calls wait for a model (a slot, a busy server, a GPU lease) past its
    limit is still running: the limit counts work. Past it with no wait, it fails."""
    from celine.backends.llm import HeldClock, paused
    cfg.schedules = {"world": _s("world")}
    clock = Clock(datetime(2026, 10, 10, 2, tzinfo=UTC))
    sched = Scheduler(_app(store, cfg, FakeBackend(echo=True)), clock)
    cid = await conversations.for_trigger(store, "run:r1", "World news")
    await store.write(lambda c: add_run(c, "r1", "world", label="World news", slot=iso(clock.at),
                                        night="2026-10-09", state="running", conversation_id=cid))
    sched.current = "r1"
    sched._clock, sched._over = HeldClock(timedelta(minutes=30), clock), "Ran over 30 minutes"
    with paused(None, sched._clock):            # its sub-agent waits for a slot
        clock.at += timedelta(minutes=50)
        await sched._watch()
        assert sched._clock.left() is None, "no ceiling to wake for while held"
    await sched._watch()
    assert sched.current == "r1", "50 minutes waiting for a model are not work"
    assert sched._clock.left() == timedelta(minutes=30)
    clock.at += timedelta(minutes=31)
    await sched._watch()
    [row] = await _runs(store)
    assert row["state"] == "failed" and row["error"] == "Ran over 30 minutes"


async def test_a_run_whose_limit_ends_while_a_request_waits_names_the_request(store, cfg):
    from celine import approvals as ap
    from celine.backends.llm import HeldClock
    cfg.schedules = {"world": _s("world")}
    clock = Clock(datetime(2026, 10, 10, 2, tzinfo=UTC))
    app = _app(store, cfg, FakeBackend(echo=True))
    sched = Scheduler(app, clock)
    cid = await conversations.for_trigger(store, "run:r1", "World news")
    await store.write(lambda c: add_run(c, "r1", "world", label="World news", slot=iso(clock.at),
                                        night="2026-10-09", state="running", conversation_id=cid))
    app.approvals = SimpleNamespace(lapsed=lambda root: ap.ASK_LAPSED.format(
        user="Sam", who="Tink", action="open the vault", at="01:40") if root == cid else None)
    sched.current = "r1"
    sched._clock, sched._over = HeldClock(timedelta(minutes=30), clock), "Ran over 30 minutes"
    clock.at += timedelta(minutes=31)
    await sched._watch()
    [row] = await _runs(store)
    assert row["state"] == "failed" and row["error"] == (
        "The time limit ran out before Sam answered whether Tink may open the vault, asked "
        "at 01:40. Nothing was done, and nothing waits for an answer.")


async def test_a_run_stopped_at_its_limit_names_the_sub_agents_it_cut_off(store, cfg):
    """Its answer can come while a sub-agent still works; the run waits for the report,
    and when the limit stops it first, the reason names what the stop ended (bug 102)."""
    from celine.backends.llm import HeldClock
    cfg.schedules = {"world": _s("world")}
    clock = Clock(datetime(2026, 10, 10, 2, tzinfo=UTC))
    sched = Scheduler(_app(store, cfg, FakeBackend(echo=True)), clock)
    cid = await conversations.for_trigger(store, "run:r1", "World news")
    await store.write(lambda c: add_run(c, "r1", "world", label="World news", slot=iso(clock.at),
                                        night="2026-10-09", state="running", conversation_id=cid))
    for name, state in (("harbour notes", "done"), ("tide reader", "streaming")):
        sub = await conversations.create(store, agent_of=cid, agent_name=name, kind="agent")
        await store.write(lambda c, sub=sub, name=name, state=state: c.execute(
            "INSERT INTO turns(id, conversation_id, state, created_at) VALUES(?, ?, ?, ?)",
            (f"t-{name}", sub, state, iso(clock.at))))
    sched.current = "r1"
    sched._clock = HeldClock(timedelta(minutes=30), clock)
    sched._over = "Stopped at its time limit of 30 minutes."
    clock.at += timedelta(minutes=31)
    await sched._watch()
    [row] = await _runs(store)
    assert row["state"] == "failed" and row["error"] == (
        "Stopped at its time limit of 30 minutes, with 1 sub-agent still working: tide reader.")


async def test_whoami_in_a_run_and_under_it_says_the_minutes_used_of_its_limit(store, cfg):
    """Bug 112: the clock is readable from inside the run, its sub-agents too."""
    from celine.schedules.runs import RunClock
    cfg.schedules = {"world": _s("world")}
    clock = Clock(datetime(2026, 10, 10, 2, tzinfo=UTC))
    sched = Scheduler(_app(store, cfg, FakeBackend(echo=True)), clock)
    cid = await conversations.for_trigger(store, "run:r1", "World news")
    sub = await conversations.create(store, agent_of=cid, agent_name="scout", kind="agent")
    chat = await conversations.create(store, "plans")
    await store.write(lambda c: add_run(c, "r1", "world", slot=iso(clock.at),
                                        night="2026-10-10", state="running", conversation_id=cid))
    sched.current = "r1"
    sched._clock = RunClock(timedelta(minutes=60), clock, lambda: None)
    clock.at += timedelta(minutes=42, seconds=30)
    line = ("Run: World, 42 of its 60 minutes used, 18 left. Its clock stands still only while "
            "a call of the run waits for the model and none of its calls is answered.")
    assert await sched.clock_line(cid) == line
    assert await sched.clock_line(sub) == line, "a sub-agent reads the run's clock"
    assert await sched.clock_line(chat) is None, "no run, no line"


async def test_a_run_is_told_to_wrap_up_once_before_its_limit(store, cfg):
    """Bug 112: ten minutes before a 60-minute limit, one notice lands in the run's
    conversation; the limit itself still stops it."""
    from celine.schedules.runs import RunClock
    cfg.schedules = {"world": _s("world")}
    clock = Clock(datetime(2026, 10, 10, 2, tzinfo=UTC))
    app = _app(store, cfg, FakeBackend(echo=True))
    sent: list[tuple[str, str, str]] = []

    async def send(frm, to, text, **kw):
        sent.append((frm, to, text))

    async def cancel_scheduled(cid):
        pass
    app.intercom = SimpleNamespace(send=send, cancel_scheduled=cancel_scheduled,
                                   drop_notices=cancel_scheduled)
    sched = Scheduler(app, clock)
    cid = await conversations.for_trigger(store, "run:r1", "World news")
    await store.write(lambda c: add_run(c, "r1", "world", slot=iso(clock.at),
                                        night="2026-10-10", state="running", conversation_id=cid))
    sched.current = "r1"
    sched._clock = RunClock(timedelta(minutes=60), clock, lambda: None)
    sched._over = "Stopped at its time limit of 60 minutes."
    clock.at += timedelta(minutes=49)
    await sched._watch()
    assert sent == [], "eleven minutes left: not yet"
    clock.at += timedelta(minutes=2)
    await sched._watch()
    await sched._watch()
    assert sent == [("system:app", f"agent:{cid}", runs_mod.WRAP_UP_TEXT.format(n=9))], "once"
    clock.at += timedelta(minutes=10)
    await sched._watch()
    [row] = await _runs(store)
    assert row["state"] == "failed" and row["error"] == "Stopped at its time limit of 60 minutes."


async def test_a_wrap_up_still_waiting_for_the_turn_at_the_limit_never_lands(store, cfg):
    """Bug 119: the run's turn sat in one call past its wrap-up notice and its limit. The
    end cancels the notice before it stops the turn, whose end lets what waited land: no
    turn after the run is told its limit is still ahead. Another's message still lands."""
    from celine.intercom import deliver
    from celine.schedules.runs import RunClock
    cfg.schedules = {"world": _s("world")}
    clock = Clock(datetime(2026, 10, 10, 2, tzinfo=UTC))
    app = _app(store, cfg, FakeBackend(echo=True))

    async def abort(cid, reason=None):      # its turn ends at the stop
        await store.write(lambda c: c.execute("UPDATE turns SET state='aborted' WHERE id='t1'"))
        await deliver.deliver_idle(store, cid)
    app.dispatcher = SimpleNamespace(backend_factory=None, abort_conversation=abort)
    sched = Scheduler(app, clock)
    cid = await conversations.for_trigger(store, "run:r1", "World news")
    await store.write(lambda c: add_run(c, "r1", "world", slot=iso(clock.at),
                                        night="2026-10-10", state="running", conversation_id=cid))
    await store.write(lambda c: c.execute(
        "INSERT INTO turns(id, conversation_id, state, created_at) VALUES('t1', ?, 'tools', ?)",
        (cid, iso(clock.at))))
    sched.current = "r1"
    sched._clock = RunClock(timedelta(minutes=60), clock, lambda: None)
    sched._over = "Stopped at its time limit of 60 minutes."
    clock.at += timedelta(minutes=51)
    await sched._watch()
    await app.intercom.send("user", f"agent:{cid}", "and the harbour?")
    clock.at += timedelta(minutes=10)
    await sched._watch()
    [row] = await _runs(store)
    assert row["state"] == "failed"
    got = await store.read(lambda c: [tuple(r) for r in c.execute(
        "SELECT i.from_addr, d.state, i.cancelled_at IS NOT NULL FROM intercom i "
        "JOIN intercom_deliveries d ON d.intercom_id = i.id ORDER BY i.id")])
    assert got == [("system:app", "cancelled", 1), ("user", "delivered", 0)]
    said = await store.read(lambda c: [r[0] for r in c.execute(
        "SELECT content FROM messages WHERE conversation_id=?", (cid,))])
    assert said == ["and the harbour?"]


async def test_the_next_run_hears_that_its_routines_last_run_did_not_finish(store, cfg):
    """Bug 112: the next shift reads its note, which the stop never reached; its prompt
    says how the last run ended. A slot that never began does not count, a done run says
    nothing."""
    cfg.schedules = {"world": _s("world")}
    cut = "Stopped at its time limit of 60 minutes, with 1 sub-agent still working: v1."

    def rows(c):
        add_run(c, "r1", "world", slot="2026-10-09T02:00:00.000+00:00", state="failed",
                error=cut, started_at="2026-10-09T02:05:00.000+00:00")
        add_run(c, "r2", "world", slot="2026-10-09T14:00:00.000+00:00", state="skipped",
                reason="The app was in use")
        add_run(c, "r3", "world", slot="2026-10-10T02:00:00.000+00:00", state="running",
                started_at="2026-10-10T02:00:00.000+00:00")
    await store.write(rows)
    last = await store.read(lambda c: runs_mod.cut_short(c, cfg, "world", "r3"))
    assert last == {"at": "Fri 9 Oct 02:00", "why": cut}
    await store.write(lambda c: c.execute("UPDATE runs SET state = 'done', error = NULL "
                                          "WHERE id = 'r1'"))
    assert await store.read(lambda c: runs_mod.cut_short(c, cfg, "world", "r3")) is None


def test_two_overlapping_waits_move_a_run_clock_by_their_union():
    from celine.backends.llm import HeldClock, paused
    now = [0.0]
    run = HeldClock(100.0, lambda: now[0])
    with paused(None, run):                 # a turn waits from 0 to 30
        now[0] = 10.0
        with paused(None, run):             # its sub-agent from 10 to 50
            now[0] = 30.0
        assert run.left() is None, "held while one still waits"
        now[0] = 50.0
    assert run.deadline == 150.0, "50 seconds of waiting, counted once"
    assert run.left() == 100.0


async def test_a_run_waits_on_its_own_model_when_only_a_later_one_answers(
        tmp_path, monkeypatch):
    """The role's chain is [a server that is down, one that answers]: the run runs on
    the first alone, so it waits for it, in the server's words."""
    import httpx
    from celine.backends.router import Router
    from settings_fixtures import scratch
    scratch(tmp_path, monkeypatch, providers={
        "gpu": {"kind": "llama-swap", "label": "5090", "base_url": "http://gpu:1/v1",
                "models": {"big": {"label": "Heretic", "caps": ["chat", "tools"]}}},
        "lan": {"kind": "ollama", "label": "lan", "base_url": "http://lan:2/v1",
                "models": {"small": {"caps": ["chat", "tools"]}}}},
        roles={"chat": {"chain": ["gpu/big", "lan/small"]}})
    cfg = load()

    def reply(request):
        if request.url.host == "gpu":
            raise httpx.ConnectError("refused", request=request)
        return httpx.Response(200, json={"models": []})
    router = Router(cfg, None, transport=httpx.MockTransport(reply))
    await router.check_all()
    app = SimpleNamespace(cfg=cfg, llm=SimpleNamespace(router=router),
                          dispatcher=SimpleNamespace(backend_factory=None))
    sched = Scheduler(app, Clock(datetime(2026, 10, 10, 2, tzinfo=UTC)))
    assert await sched._model_why("chat") == \
        "Waiting for Heretic on 5090. 5090 at gpu:1 refused the connection."


async def test_a_run_is_over_only_once_its_sub_agents_have_reported(store):
    """The agent may hand conversations to sub-agents and end its turn: the run waits for
    their reports (each wakes it) before it takes its answer."""
    from celine.intercom import send
    from celine.turns import store as turns
    run = await conversations.for_trigger(store, "run:r:1", "Self-review")
    sub = await conversations.create(store, "scout", agent_of=run, agent_name="scout")
    assert await store.read(lambda c: runs_mod.finished(c, run))
    out = await send(store, f"agent:{run}", f"agent:{sub}", "Review the groceries chat.",
                     kind="brief")
    assert not await store.read(lambda c: runs_mod.finished(c, run)), "it works"
    await turns.claim(store, "w")
    await turns.transition(store, out["turn_id"], sub, "done")
    assert not await store.read(lambda c: runs_mod.finished(c, run)), "not reported yet"
    rep = await send(store, f"agent:{sub}", f"agent:{run}", "It went fine.", kind="report")
    assert not await store.read(lambda c: runs_mod.finished(c, run)), "the report wakes the agent"
    await turns.claim(store, "w")
    await turns.transition(store, rep["turn_id"], run, "done")
    assert await store.read(lambda c: runs_mod.finished(c, run))


async def test_the_mentor_runs_on_its_own_role_once_that_has_a_model(store, cfg):
    """The mentor answered on the run's own role, so a stronger mentor meant a stronger
    model for the agent's turns too. The Mentor role, set, is the mentor's alone."""
    from celine.backends.base import BackendError
    from celine.schedules import run_roles
    bound: list[tuple[str, bool]] = []

    def bind(fixed, **kw):
        bound.append((kw["role"], kw["fallback"]))
        return kw["role"]
    sched = Scheduler(_app(store, cfg, llm=SimpleNamespace(bind=bind)))
    s = _s("reflection", reviewer="mentor.md", reviewer_prompt="Be fair.", role="chat")
    cfg.settings.roles = {**cfg.settings.roles, "mentor": {"chain": []}}
    sched._reviewer_backend("c", s)
    cfg.settings.roles = {**cfg.settings.roles, "mentor": {"chain": ["or/strong"]}}
    sched._reviewer_backend("c", s)
    assert bound == [("chat", False), ("mentor", True)], "the Mentor list walks on a failure"
    assert "mentor" not in run_roles(), "a routine's own turns never run on it"

    # every Mentor model failed: the run's own model says this line and every one after
    said: list[str] = []

    async def line(backend, cid, system, history, tools, steps):
        if backend == "mentor":
            raise BackendError("The mentor's server refused the connection.")
        said.append(system)
        return f"line {len(said)}"
    sched._line = line
    ask = sched._reviewer("c", s)
    assert [await ask("one", [], {}, 100), await ask("two", [], {}, 12)] == ["line 1", "line 2"]
    assert said == ["one", "two"] and bound[-1] == ("chat", False)

    # a Mentor model that answered nothing after reading the night (24 Nov): the run's own
    # model says the line, without the mentor's reads, which may not fit its window
    async def blank(backend, cid, system, history, tools, steps):
        if backend == "mentor":
            history += [{"role": "assistant", "content": "", "tool_calls": [
                {"id": "c0", "type": "function",
                 "function": {"name": "past_conversations__read", "arguments": "{}"}}]},
                {"role": "tool", "tool_call_id": "c0", "content": "the whole night"}]
            return ""
        return f"its own line after {[m['content'] for m in history]}"
    sched._line = blank
    history = [{"role": "user", "content": "How I am."}]
    assert await sched._reviewer("c", s)("one", history, {}, 100) == \
        "its own line after ['How I am.']"
    assert bound[-1] == ("chat", False)
    cfg.settings.roles = {**cfg.settings.roles, "mentor": {"chain": []}}
    sched._line = lambda *a: (_ for _ in ()).throw(BackendError("down"))
    with pytest.raises(BackendError):
        await sched._reviewer("c", s)("one", [], {}, 100)


class Reader(FakeBackend):
    """A reviewer that reads whenever it may: a list_day call while tools come, its line
    when none do. Keeps, per request, whether it had tools and the end of its system."""

    def __init__(self, window: int = 1_000_000):
        super().__init__()
        self.context_window = window
        self.asked: list[tuple[bool, str]] = []

    async def stream(self, messages, tools, body=None):
        self.asked.append((bool(tools), messages[0]["content"].rsplit("\n", 1)[-1]))
        out = _calls(("past_conversations__list_day", {"date": "2026-10-09"})) if tools \
            else [TextDelta("What did you skip?"), Done(reason="stop")]
        for ev in out:
            yield ev


async def test_the_reviewer_reads_until_its_steps_or_its_room_are_used_then_is_asked_its_line(
        store, cfg):
    """The mentor had 12 reading steps before each line and was cut off without a word:
    on a long night it read on, lost its tools and answered nothing (24 Nov)."""
    backend = Reader()
    sched = Scheduler(_app(store, cfg, backend))
    tools = sched._reviewer_tools()
    over = runs_mod._say(cfg, "read_over.md")
    history: list[dict] = []
    assert await sched._line(backend, "c", "Line 1.", history, tools, 3) == "What did you skip?"
    assert backend.asked == [(True, "Line 1.")] * 3 + [(False, over)]
    assert [m["role"] for m in history] == ["assistant", "tool"] * 3, "it keeps what it read"

    # a full room ends the reading before the steps do: Settings' Mentor reading size, and
    # at most READ_SHARE of its window
    assert (cfg.r("mentor_read_steps"), cfg.r("mentor_read_tokens")) == (100, 500_000)
    backend.asked.clear()
    cfg.settings.general["mentor_read_tokens"] = 1000
    assert await sched._line(backend, "c", "Line 2.", history, tools, 12) == "What did you skip?"
    assert backend.asked == [(False, over)]
    del cfg.settings.general["mentor_read_tokens"]
    small = Reader(window=100)
    assert await sched._line(small, "c", "Line 3.", [], tools, 12) == "What did you skip?"
    assert small.asked == [(False, over)]


async def test_a_reviewer_that_answers_nothing_ends_the_talk_and_the_agent_is_told(store, cfg):
    cfg.schedules = {"reflection": _s("reflection", "0 5 * * *", "Session about {{day_before}}.",
                                      label="Reflection", reviewer="mentor.md",
                                      reviewer_prompt="You are the mentor.", turns=3)}

    class Mute(Session):
        async def stream(self, messages, tools, body=None):
            if messages[0]["content"].startswith("You are the mentor"):
                self.reviewer.append((messages[0]["content"], []))
                yield Done(reason="stop")
                return
            async for ev in super().stream(messages, tools, body):
                yield ev
    backend = Mute()
    async with _scheduler(store, cfg, _app(store, cfg, backend), backend,
                          Clock(datetime(2026, 10, 10, 5, tzinfo=UTC))) as sched:
        run = await sched.run_now("reflection")
        await sched.tick()
        await until(lambda: _state(store, run["id"], "done"))
    cid = (await _runs(store))[0]["conversation_id"]
    said = [((m["intercom"] or {}).get("from") or m["role"], m["content"])
            for m in (await view.snapshot(store, cid))["messages"]
            if m["role"] in ("user", "assistant") and m["content"]]
    assert "system:mentor" not in [w for w, _ in said]
    assert said[-2][1].startswith("The talk ended at line 1: mentor answered nothing.\n\n"
                                  "The talk with mentor is over.")
    [row] = await _runs(store)
    assert row["state"] == "done" and row["result"] == "The entry.\nThe end."
    assert row["error"] == "The talk ended at line 1: mentor answered nothing.", \
        "Routines shows it, not a talk that went as set (bug 127)"


async def test_when_its_own_model_plays_the_mentor_the_agent_is_told_from_which_line(store, cfg):
    """A line from the run's own model came under the mentor's name, so she could not
    know whose it was (bug 127)."""
    cfg.schedules = {"reflection": _s("reflection", "0 5 * * *", "Session about {{day_before}}.",
                                      label="Reflection", reviewer="mentor.md",
                                      reviewer_prompt="You are the mentor.", turns=2)}
    cfg.settings.roles = {**cfg.settings.roles, "mentor": {"chain": ["or/strong"]}}

    class Blank(Session):
        """The Mentor model answers nothing once; the run's own model plays it after."""
        blank = True

        async def stream(self, messages, tools, body=None):
            if self.blank and messages[0]["content"].startswith("You are the mentor"):
                self.blank = False
                yield Done(reason="stop")
                return
            async for ev in super().stream(messages, tools, body):
                yield ev
    backend = Blank()
    async with _scheduler(store, cfg, _app(store, cfg, backend), backend,
                          Clock(datetime(2026, 10, 10, 5, tzinfo=UTC))) as sched:
        run = await sched.run_now("reflection")
        await sched.tick()
        await until(lambda: _state(store, run["id"], "done"))
    [row] = await _runs(store)
    said = [((m["intercom"] or {}).get("from") or m["role"], m["content"])
            for m in (await view.snapshot(store, row["conversation_id"]))["messages"]
            if m["role"] in ("user", "assistant") and m["content"]]
    own = "From line 1 on, mentor's lines come from your own model: mentor's model answered nothing."
    at = said.index(("system:schedules", own))
    assert said[at + 1] == ("system:mentor", "Question 1."), "told before its first line"
    assert [t for w, t in said if w == "system:mentor"] == ["Question 1.", "Question 2."]
    assert row["error"] == ("From line 1 on, mentor's lines came from the run's own model: "
                            "mentor's model answered nothing.")


async def test_a_run_is_over_though_it_timed_a_message_to_itself_for_another_day(store):
    """The agent sent itself a reminder for the next night into the run's conversation:
    the run waited for it until that day, with every other run behind it. A mission
    still counts it, as work that comes."""
    from celine import activity
    from celine.intercom import send
    run = await conversations.for_trigger(store, "run:r:1", "Reflection")
    await send(store, f"agent:{run}", f"agent:{run}", "Read the three numbers.",
               due_at=iso(datetime(2100, 1, 1, tzinfo=UTC)))
    assert await store.read(lambda c: runs_mod.finished(c, run))
    assert await store.read(lambda c: activity.busy(c, run)), "a mission waits for it"


async def test_a_run_that_was_running_at_the_stop_runs_on_in_its_conversation(store, cfg):
    """A graceful stop ends its turn `interrupted`; the next start's scheduler picks the
    run up where it was and continues that turn: the same conversation, the same turn."""
    class Hang(FakeBackend):
        """Hangs until the restart; answers after it."""
        def __init__(self):
            super().__init__(echo=True)
            self.hang = True
            self.asked = anyio.Event()

        async def stream(self, messages, tools, body=None):
            if self.hang:
                self.asked.set()
                await anyio.sleep_forever()
            async for ev in super().stream(messages, tools, body):
                yield ev

    from celine.turns import store as turns
    cfg.schedules = {"world": _s("world", prompt="News of {{day_before}}?")}
    clock = Clock(datetime(2026, 10, 10, 2, 30, tzinfo=UTC))
    backend = Hang()
    app = _app(store, cfg, backend)
    await store.kv_set(CHECKED, iso(clock.at))
    async with anyio.create_task_group() as tg:
        d = Dispatcher(store, cfg, EventBus(), lambda: backend, app.registry)
        app.dispatcher = d
        app.intercom = d.intercom = Intercom(store, d.notify)
        await d.start(tg)
        sched = Scheduler(app, clock)
        sched._tg = tg
        run = await sched.run_now("world")
        await sched.tick()
        await until(lambda: _live(store, run["id"]))
        await backend.asked.wait()                  # its turn runs
        await d.stop(grace=0.2)
        tg.cancel_scope.cancel()
    [row] = await _runs(store)
    cid = row["conversation_id"]
    assert row["state"] == "running" and cid
    assert (await store.read(lambda c: runs_mod.outcome(c, cid)))[0] == "interrupted"

    backend.hang = False                            # the next start
    await turns.sweep(store, app.registry)
    assert await store.write(sched._interrupted) == [row], "the run runs on"
    async with anyio.create_task_group() as tg:
        d = Dispatcher(store, cfg, EventBus(), lambda: backend, app.registry)
        app.dispatcher = d
        app.intercom = d.intercom = Intercom(store, d.notify)
        await d.start(tg)
        sched = Scheduler(app, clock)
        await sched.run(tg)
        assert sched.current == run["id"]
        await until(lambda: _state(store, run["id"], "done"))
        await d.stop()
        tg.cancel_scope.cancel()
    [row] = await _runs(store)
    assert row["conversation_id"] == cid, "the same conversation, no new one"
    assert await _turns(store, cid) == 1, "the same turn, continued"
    assert "News of 2026-10-09?" in row["result"]
    assert await store.read(lambda c: c.execute(
        "SELECT count(*) FROM conversations WHERE trigger_key LIKE 'run:%'").fetchone()[0]) == 1


def _calls(*calls):
    return [ToolCallDelta(index=i, id=f"c{i}", name=n, arguments=json.dumps(a))
            for i, (n, a) in enumerate(calls)] + [Done(reason="stop")]


class Session(FakeBackend):
    """The reviewer reads the day first, then asks "Question <n>."; it answers each
    line, and its final answer is two lines: The entry. The end."""

    def __init__(self):
        super().__init__()
        self.reviewer: list[tuple[str, list[str]]] = []

    async def stream(self, messages, tools, body=None):
        system = messages[0]["content"] if messages[0]["role"] == "system" else ""
        if system.startswith("You are the mentor"):
            self.reviewer.append((system, [t["function"]["name"] for t in tools]))
            lines = [m for m in messages if m["role"] == "assistant"
                     and not m.get("tool_calls")]
            out = _calls(("past_conversations__list_day", {"date": "2026-10-09"})) \
                if len(self.reviewer) == 1 else \
                [TextDelta(f"Question {len(lines) + 1}."), Done(reason="stop")]
        else:
            last = str([m for m in messages if m["role"] == "user"][-1]["content"])
            out = [TextDelta("The entry.\nThe end." if "The talk with mentor is over" in last
                             else f"Answer to {last.strip().splitlines()[-1]}"),
                   Done(reason="stop")]
        for ev in out:
            yield ev


async def test_a_reviewer_and_the_agent_alternate_up_to_the_turns_then_its_answer_is_the_note(
        store, cfg):
    cfg.schedules = {
        "review": _s("review", "0 4 * * *"),
        "reflection": _s("reflection", "0 5 * * *", "Session about {{day_before}}.",
                      label="Reflection", after=("review",), reviewer="mentor.md",
                      reviewer_prompt="You are the mentor. Review: {{result:review}}",
                      turns=3, note="diary/{{day_before}}-session.md")}
    night = "2026-10-10"
    await store.write(lambda c: add_run(c, "r", "review", slot="2026-10-10T04:00:00.000+00:00",
                                        night=night, result="A good day."))
    backend = Session()
    async with _scheduler(store, cfg, _app(store, cfg, backend), backend,
                          Clock(datetime(2026, 10, 10, 5, tzinfo=UTC))) as sched:
        run = await sched.run_now("reflection")
        await sched.tick()
        await until(lambda: _state(store, run["id"], "done"))
    row = next(r for r in await _runs(store) if r["schedule"] == "reflection")
    assert row["result"] == "The entry.\nThe end."
    cid = row["conversation_id"]
    said = [((m["intercom"] or {}).get("from") or m["role"], m["content"])
            for m in (await view.snapshot(store, cid))["messages"]
            if m["role"] in ("user", "assistant") and m["content"]]
    assert said[0][0] == "system:schedules" and said[0][1].startswith(
        "Session about 2026-10-09.")
    early = "Write diary/2026-10-09-session.md first, before the work"
    assert early in said[0][1], "with the prompt: the note first, kept current"
    assert early not in said[-2][1] and "whole result of this run" in said[-2][1], \
        "after the talk: only what the result is"
    assert [w for w, _ in said[1:]] == ["assistant"] + [
        "system:mentor", "assistant"] * 3 + ["system:schedules", "assistant"]
    assert [t for w, t in said if w == "system:mentor"] == [
        "Question 1.", "Question 2.", "Question 3."]
    from celine.guard.sources import line_label
    lines = [m["intercom"] for m in (await view.snapshot(store, cid))["messages"]
             if (m["intercom"] or {}).get("from") == "system:mentor"]
    assert lines and all(line_label(iv) is None for iv in lines), \
        "the reviewer's lines are the house's, never outside text for Bastet"
    first, tools = backend.reviewer[0]
    assert "Review: A good day." in first and "This is line 1 of at most 3." in first
    assert "past_conversations__list_day" in tools and "notebook__write" not in tools
    assert runs_mod._say(cfg, "last_line.md") in backend.reviewer[-1][0]
    note = cfg.agent.notebook / "diary" / "2026-10-09-session.md"
    assert note.read_text().endswith("The entry.\nThe end.")


async def test_the_api_ships_four_schedules_and_edits_previews_runs_and_deletes(
        tmp_path, monkeypatch, store):
    import tomllib

    from celine.schedules import api as schedules_api
    from settings_fixtures import client, make_app, scratch
    var = scratch(tmp_path, monkeypatch)
    cfg = boot.load()
    app = make_app(cfg, store)
    app.include_router(schedules_api.router)
    services = app.state.services
    services.schedules = Scheduler(services)
    async with client(app) as api:
        got = (await api.get("/api/schedules")).json()
        by_name = {s["name"]: s for s in got["schedules"]}
        reflection = by_name["reflection"]
        assert (reflection["time"], reflection["after"]) == ("05:00", ["self-review"])
        assert reflection["every"] == "Daily at 05:00" and reflection["turns"] == 8
        assert reflection["reviewer"] == "mentor.md" and "neutral and direct" in \
            reflection["reviewer_prompt"]
        day = by_name["user-day"]
        assert (day["label"], day["title"]) == ("{{username}}'s day", f"{cfg.user}'s day"), \
            "the label as written, the title filled"
        assert "result:self-review" in got["variables"]
        assert [r["name"] for r in got["roles"]] == ["chat", "tasks", "small"], \
            "the roles a schedule may run on"
        for s in got["schedules"]:
            for text in (s["prompt"], s["reviewer_prompt"]):
                assert "—" not in text and " · " not in text

        body = {"label": "Morning", "time": "07:30", "prompt": "Plan {{date}}.",
                "after": [], "reviewer_prompt": "", "turns": 3, "note": "", "role": "chat",
                "on": True}
        r = await api.put("/api/schedules/morning", json=body)
        assert r.status_code == 200 and r.json()["cron"] == "30 7 * * *"
        saved = tomllib.loads((var / "settings" / "schedules" / "morning.toml").read_text())
        assert saved["prompt"] == "Plan {{date}}." and saved["reviewer"] == ""
        assert await store.read(lambda c: c.execute(
            "SELECT by FROM text_versions WHERE of='routine:morning:prompt'").fetchone()[0]) \
            == "user", "the prompt goes into its history"
        for bad, field in (({"time": "25:00"}, "time"), ({"after": ["nope"]}, "after"),
                           ({"note": "../x.md"}, "note"), ({"turns": 0}, "turns"),
                           ({"role": "roleplay"}, "role")):
            r = await api.put("/api/schedules/morning", json={**body, **bad})
            assert r.status_code == 400 and r.json()["error"]["detail"]["field"] == field
        r = await api.put("/api/schedules/user-day", json={**body, "label": day["label"],
                                                          "after": ["world"]})
        assert (r.json()["label"], r.json()["title"]) == (day["label"], day["title"])
        assert tomllib.loads((var / "settings" / "schedules" / "user-day.toml").read_text()
                             )["label"] == "{{username}}'s day", "the placeholder is kept"
        weekly = {k: v for k, v in body.items() if k != "time"} | {"cron": "30 9 * * 1"}
        r = await api.put("/api/schedules/morning", json=weekly)
        assert r.json()["every"] == "Mondays at 09:30", "in words, not the cron line"
        r = await api.put("/api/schedules/world", json={**body, "after": ["reflection"]})
        assert r.status_code == 400 and r.json()["error"]["message"] == \
            "Reflection already runs after Morning.", "the circle in words"

        r = await api.post("/api/schedules/preview", json={
            "night": "2026-10-10", "text": "{{day_before}} [{{result:world}}]"})
        assert r.json() == {"text": "2026-10-09 [(none)]"}

        run = (await api.post("/api/schedules/morning/run")).json()["run"]
        assert run["state"] == "waiting" and run["label"] == "Morning"
        listed = (await api.get(f"/api/runs?day={run['day']}")).json()
        assert [x["id"] for x in listed["runs"]] == [run["id"]]
        assert len(listed["days"]) == 14 and listed["days"][0]["day"] == listed["today"]
        assert (await api.get("/api/runs?day=Friday")).json()["error"]["detail"]["field"] == "day"
        assert isinstance(listed["planned"], list), "today comes with what is still to come"
        assert listed["runs"][0]["display"] == {"words": "Queued", "tone": "muted"}, \
            "a run carries its state as the page shows it"
        assert listed["filters"][:3] == [
            {"value": "all", "label": "All", "count": 1},
            {"value": "running", "label": "Running", "count": 0},
            {"value": "waiting", "label": "Queued", "count": 1}], "the State options are the server's"
        assert (await api.get("/api/runs?day=2026-01-20")).json()["planned"] == [], "today only"
        earlier = (await api.get("/api/runs?until=2026-01-20")).json()["days"]
        assert [earlier[0]["day"], earlier[-1]["day"]] == ["2026-01-20", "2026-01-07"]
        one = (await api.get(f"/api/runs/{run['id']}")).json()
        assert one["prompt"] == f"Plan {run['night']}."

        r = await api.delete("/api/schedules/world")
        assert r.status_code == 400 and "runs after" in r.json()["error"]["message"]
        assert (await api.delete("/api/schedules/morning")).json()["deleted"] == "morning"
        assert "morning" not in [s["name"] for s in (await api.get(
            "/api/schedules")).json()["schedules"]]
        gone = (await api.get(f"/api/runs/{run['id']}")).json()["run"]
        assert (gone["label"], gone["state"], gone["reason"]) == (
            "Morning", "skipped", runs_mod.DELETED), "deleting stops its runs, the label stays"
        r = await api.post(f"/api/runs/{run['id']}/stop")
        assert r.status_code == 400, "it has finished"
        assert (await api.post("/api/runs/nope/stop")).status_code == 404


class Writer(FakeBackend):
    """A real run: a lead-in line beside the notebook__write of
    the whole note, then its last reply. `script` maps words of
    the newest message to its step, a list of events or a callable that makes it."""

    def __init__(self, script: dict):
        super().__init__()
        self.script = script

    async def stream(self, messages, tools, body=None):
        self.calls.append(messages)
        last = json.dumps(messages[-1]["content"])
        step = next(v for k, v in self.script.items() if k in last)
        if callable(step):
            step = step()
        if isinstance(step, Exception):
            raise step
        for ev in step:
            yield ev


def _write(note: str, content: str) -> list:
    return [ToolCallDelta(index=0, id="w", name="notebook__write", arguments=json.dumps(
        {"path": note, "content": content, "summary": "The review.", "mode": "replace"})),
        Done(reason="tool_calls")]


NOTE = "diary/2026-10-10-review.md"     # {{date}} on _one_run's clock


async def _one_run(store, cfg, backend, clock=None, *skills, as_written=False) -> dict:
    """One run of a self-review with a note; `skills` beside the notebook's; `as_written`
    its note_as_written."""
    cfg.schedules = {"review": _s("review", "0 4 * * *", "Review the night.",
                                  label="Self-review", note="diary/{{date}}-review.md",
                                  note_as_written=as_written)}
    app = _app(store, cfg, backend)
    for skill in skills:
        app.registry.add(skill)
        skill.app = app
    async with _scheduler(store, cfg, app, backend,
                          clock or Clock(datetime(2026, 10, 10, 4, tzinfo=UTC))) as sched:
        run = await sched.run_now("review")
        await sched.tick()
        await until(lambda: _state(store, run["id"], "done"))
    [row] = await _runs(store)
    return row


async def test_a_note_the_agent_wrote_is_the_result_not_the_line_beside_the_write(store, cfg):
    review = "# Self-review\n\nWent well: the search.\nDid not: the mail."
    backend = Writer({"Review the night": [TextDelta("Writing the review now."),
                                           *_write(NOTE, review)],
                      "Saved": [TextDelta("It is written."), Done(reason="stop")]})
    row = await _one_run(store, cfg, backend)
    note = (cfg.agent.notebook / NOTE).read_text()
    assert note.endswith(review), "nothing is written over the note it wrote"
    assert "Writing the review now" not in note
    assert row["result"] == review, "the note is the result the next run reads"
    assert "It is written" not in note, "her last reply adds nothing to it"
    assert len(backend.calls) == 2, "the write did not end its turn"


async def test_a_lead_in_beside_another_write_goes_on_to_the_answer(store, cfg):
    """A write of another note does not end the run's turn: its answer is the note."""
    backend = Writer({"Review the night": [TextDelta("Merged the notes, now the review."),
                                           *_write("thoughts/x.md", "The merge.")],
                      "Saved": [TextDelta("The review."), Done(reason="stop")]})
    row = await _one_run(store, cfg, backend)
    assert (cfg.agent.notebook / NOTE).read_text().endswith("The review.")
    assert row["state"] == "done" and row["result"] == "The review." and not row["error"]


async def test_nothing_said_after_another_write_leaves_the_note_unwritten(store, cfg):
    """Her lead-in beside a write of another note is no answer: with nothing after it the
    note is not written, the run says so, the lead-in stays its result as it came."""
    backend = Writer({"Review the night": [TextDelta("Merged the notes:"),
                                           *_write("thoughts/x.md", "The merge.")],
                      "Saved": [Done(reason="stop")]})
    row = await _one_run(store, cfg, backend)
    assert not (cfg.agent.notebook / NOTE).exists()
    assert row["state"] == "done" and row["result"] == "Merged the notes:"
    assert row["error"] == (f"The note {NOTE} was not written: the run ended with a tool "
                            "call and no answer after it.")


async def test_a_note_the_agent_wrote_then_went_on_past_gets_its_answer_under_it(
        store, cfg, monkeypatch):
    """Bug 89: the agent writes its note first, reads on, then answers: the answer is the
    result and goes under the note. Bug 94: the app put it in place of what the run wrote,
    and a whole review written before the run's last steps was lost to a 12-line answer:
    what the agent wrote stays, its index line too."""
    from celine.skills import notebook_index
    from celine.skills.notebook import unstamped
    from celine.turns import store as turns
    clock = Clock(datetime(2026, 10, 10, 4, tzinfo=UTC))
    monkeypatch.setattr(turns, "now", lambda: iso(clock.at))
    draft = "# Self-review\n\nStatus: started, nothing done yet."
    note = cfg.agent.notebook / NOTE
    note.parent.mkdir(parents=True, exist_ok=True)
    note.write_text("# Reviews\n\nThe night before.\n")

    def read_it():
        os.utime(note, (clock.at.timestamp(), clock.at.timestamp()))
        clock.at += timedelta(minutes=1)
        return [ToolCallDelta(index=0, id="r", name="notebook__read",
                              arguments=json.dumps({"path": NOTE})),
                Done(reason="tool_calls")]
    backend = Writer({"Review the night": _write(NOTE, draft),     # no text: it goes on
                      "Saved": read_it,
                      "Status": [TextDelta("Diagnosis: the mail."), Done(reason="stop")]})
    row = await _one_run(store, cfg, backend, clock)
    assert (row["state"], row["result"], row["error"]) == ("done", "Diagnosis: the mail.", None)
    kept = unstamped(note.read_text())
    assert kept.startswith(draft + "\n\n## 2026-10-10 "), kept
    assert kept.endswith("\n\nDiagnosis: the mail.\n")
    assert await notebook_index.summary(store, NOTE) == "The review.", "its own index line"
    told = json.dumps(backend.calls[0][-1]["content"])
    assert "the app adds your final answer under what you wrote there" in told, \
        "the run is told what the app does with a note it went on past"


async def test_a_note_kept_as_written_gets_nothing_added_after_the_runs_last_call(
        store, cfg, monkeypatch):
    """Bug #182: the self-review writes its note, exports and lints it as its last step,
    then answers. With note_as_written the app adds nothing under the note, so what the
    lint read is what stays; the answer is the result alone."""
    from celine.skills.notebook import unstamped
    from celine.turns import store as turns
    clock = Clock(datetime(2026, 10, 10, 4, tzinfo=UTC))
    monkeypatch.setattr(turns, "now", lambda: iso(clock.at))
    review = "# Self-review\n\nWent well: the search.\nDid not: the mail."
    note = cfg.agent.notebook / NOTE

    def lint():
        os.utime(note, (clock.at.timestamp(), clock.at.timestamp()))
        clock.at += timedelta(minutes=1)
        return [ToolCallDelta(index=0, id="r", name="notebook__read",
                              arguments=json.dumps({"path": NOTE})),
                Done(reason="tool_calls")]
    backend = Writer({"Review the night": _write(NOTE, review),
                      "Saved": lint,
                      "Went well": [TextDelta("Joe, the night went well."),
                                    Done(reason="stop")]})
    row = await _one_run(store, cfg, backend, clock, as_written=True)
    assert (row["state"], row["result"], row["error"]) == \
        ("done", "Joe, the night went well.", None)
    assert unstamped(note.read_text()).strip() == review, "nothing added under the note"
    told = json.dumps(backend.calls[0][-1]["content"])
    assert "stays exactly as you last wrote it, whatever calls come after" in told
    assert "adds your final answer under" not in told


async def test_a_note_the_agent_wrote_then_went_on_past_with_no_answer_stays_and_says_so(
        store, cfg, monkeypatch):
    """Cut before its answer, the note it wrote as a log is how far it got, and the run's
    error says the note is older than its later calls."""
    from celine.skills.notebook import unstamped
    from celine.turns import store as turns
    clock = Clock(datetime(2026, 10, 10, 4, tzinfo=UTC))
    monkeypatch.setattr(turns, "now", lambda: iso(clock.at))
    draft = "# Self-review\n\nRead the mail runs, the search runs are next."
    note = cfg.agent.notebook / NOTE

    def read_it():
        os.utime(note, (clock.at.timestamp(), clock.at.timestamp()))
        clock.at += timedelta(minutes=1)
        return [ToolCallDelta(index=0, id="r", name="notebook__read",
                              arguments=json.dumps({"path": NOTE})),
                Done(reason="tool_calls")]
    backend = Writer({"Review the night": _write(NOTE, draft),
                      "Saved thoughts/x.md": [Done(reason="stop")],
                      "Saved": read_it,
                      "the search runs": [TextDelta("Merging first."),
                                          *_write("thoughts/x.md", "The merge.")]})
    row = await _one_run(store, cfg, backend, clock)
    assert (row["state"], row["result"]) == ("done", draft)
    assert row["error"] == f"The note {NOTE} was last written before 1 later tool call: " \
                           "notebook__read."
    assert unstamped(note.read_text()).strip() == draft, "its note stays as it wrote it"


async def test_its_status_and_another_note_after_the_note_say_nothing_about_it(store, cfg):
    """Bug #63: the self-review writes its note, sets its status, writes its diary and
    answers. Nothing came into the run after the note, so the run says nothing of it."""
    from celine.skills import mind
    review = "# Self-review\n\nWent well: the search."

    def call(name: str, args: dict) -> list:
        return [ToolCallDelta(index=0, id=name, name=name, arguments=json.dumps(args)),
                Done(reason="tool_calls")]
    backend = Writer({"Review the night": _write(NOTE, review),
                      f"Saved {NOTE}": call("mind__set_status", {"text": "\U0001f319"}),
                      "Shown:": _write("diary/2026-10-10.md", "A quiet night."),
                      "Saved diary/2026-10-10.md": [TextDelta("Done."), Done(reason="stop")]})
    row = await _one_run(store, cfg, backend, None, mind.Mind(cfg))
    calls = await store.read(lambda c: [tuple(r) for r in c.execute(
        "SELECT name, state FROM tool_calls ORDER BY rowid")])
    assert [s for _, s in calls] == ["ok"] * 3, calls
    assert (row["state"], row["result"], row["error"]) == ("done", review, None)


async def test_a_new_note_gets_its_answer_whole(store, cfg):
    backend = Writer({"Review the night": [TextDelta("Went well: the search.\nDid not: the mail."),
                                           Done(reason="stop")]})
    row = await _one_run(store, cfg, backend)
    from celine.skills.notebook import unstamped
    note = unstamped((cfg.agent.notebook / NOTE).read_text())
    assert note.strip() == "Went well: the search.\nDid not: the mail." == row["result"]
    assert len(backend.calls) == 1, "its first final answer is the result: no second ask"
    asked = json.dumps(backend.calls[0][-1]["content"])
    assert f"Write {NOTE} first, before the work" in asked, \
        "the note first and kept current, so a run cut short leaves how far it got"


async def test_a_note_the_agent_wrote_again_keeps_its_text_not_the_closing_line(store, cfg):
    """The note was there with the same text the agent writes: its write still makes it its
    own, its closing line is not appended."""
    review = "# Self-review\n\nWent well: the search."
    note = cfg.agent.notebook / NOTE
    note.parent.mkdir(parents=True, exist_ok=True)
    note.write_text(review)
    backend = Writer({"Review the night": [TextDelta("Got the whole picture now."),
                                           *_write(NOTE, review)],
                      "Saved": [TextDelta("It is written."), Done(reason="stop")]})
    row = await _one_run(store, cfg, backend)
    from celine.skills.notebook import unstamped
    assert unstamped(note.read_text()) == review, "the note the agent wrote stays as it wrote it"
    assert row["result"] == review


async def test_a_note_the_agent_did_not_write_gets_its_answer_appended(store, cfg):
    """A note there already (the day's earlier runs of a routine that runs more than once
    a day) is asked for this run's part at its end, where "write it first" led a run to
    replace the earlier runs' parts with its own."""
    note = cfg.agent.notebook / NOTE
    note.parent.mkdir(parents=True, exist_ok=True)
    note.write_text("# Reviews\n")
    backend = Writer({"Review the night": [TextDelta("Went well: the search."),
                                           Done(reason="stop")]})
    row = await _one_run(store, cfg, backend)
    assert note.read_text().endswith("Went well: the search.\n")
    asked = json.dumps(backend.calls[0][-1]["content"])
    assert f"{NOTE} is there already and holds what earlier runs wrote" in asked
    assert 'mode \\"append\\"' in asked and f"Write {NOTE} first" not in asked
    assert row["result"] == "Went well: the search."


async def test_a_log_note_the_agent_adds_to_gives_only_what_it_added(store, cfg):
    note = cfg.agent.notebook / NOTE
    note.parent.mkdir(parents=True, exist_ok=True)
    note.write_text("# Reviews\n\nThe night before.\n")
    added = "\n## Tonight\n\nWent well: the search.\n"
    backend = Writer({"Review the night": [TextDelta("Adding tonight."), *[
        ToolCallDelta(index=0, id="w", name="notebook__write", arguments=json.dumps(
            {"path": NOTE, "content": added, "mode": "append",
             "summary": "Reviews."})), Done(reason="tool_calls")]],
        "Saved": [TextDelta("Added."), Done(reason="stop")]})
    row = await _one_run(store, cfg, backend)
    assert note.read_text().endswith("The night before.\n" + added), "nothing more appended"
    assert row["result"] == added.strip(), "the result is tonight's part"


async def test_a_stop_of_a_turn_that_never_ran_still_tells_its_end(store, cfg):
    """A run is over when its conversation is quiet, looked at after every turn end: a
    queued turn a Stop ends at once tells its end too, no worker would."""
    d = Dispatcher(store, cfg, EventBus())
    heard = []

    async def listen(cid, turn):
        heard.append((cid, turn))
    d.on_end(listen)
    cid = await conversations.create(store, "Run")
    _, tid, _ = await user_says(store, cid, "go")
    assert await d.abort_conversation(cid) == tid
    assert heard == [(cid, tid)]


async def test_a_run_stopped_before_it_begins_stays_stopped_and_nothing_takes_the_app_down(
        store, cfg):
    """The scheduler's `running` write only takes a run still waiting or running: a Stop
    that landed between the run's start and that write leaves no zombie row, and a
    second running run fails instead of raising into the lifespan."""
    cfg.schedules = {"world": _s("world"), "other": _s("other")}
    app = _app(store, cfg, FakeBackend(echo=True))
    sched = Scheduler(app, Clock(datetime(2026, 10, 10, 2, tzinfo=UTC)))
    run = await sched.run_now("world")
    stale = await store.read(lambda c: dict(c.execute(
        "SELECT * FROM runs WHERE id = ?", (run["id"],)).fetchone()))
    await sched.end(run["id"], "stopped", "Stopped by Joe")
    with anyio.move_on_after(3):          # a run taken anyway waits for a turn forever
        await sched._run_as(run["id"], stale)
    [row] = await _runs(store)
    assert row["state"] == "stopped", "no running row without a task"

    other = await sched.run_now("other")
    await store.write(lambda c: c.execute(
        "UPDATE runs SET state = 'running' WHERE id = ?", (run["id"],)))
    taken = await store.read(lambda c: dict(c.execute(
        "SELECT * FROM runs WHERE id = ?", (other["id"],)).fetchone()))
    with anyio.fail_after(3):
        await sched._run_as(other["id"], taken)
    got = await store.read(lambda c: c.execute(
        "SELECT state FROM runs WHERE id = ?", (other["id"],)).fetchone()[0])
    assert got == "failed", "one running run at most, and no exception"


class HangsOnce(FakeBackend):
    """The first call waits until it is stopped; every later one answers."""

    def __init__(self):
        super().__init__(echo=True)
        self.hung = False

    async def stream(self, messages, tools, body=None):
        if not self.hung:
            self.hung = True
            await anyio.sleep_forever()
        async for ev in super().stream(messages, tools, body):
            yield ev


async def test_a_freeze_leaves_the_run_in_flight_waiting_and_the_unfreeze_runs_it_on(
        store, cfg):
    from celine.guard import freeze
    from test_bastet import OWNER
    cfg.schedules = {"world": _s("world")}
    backend = HangsOnce()
    app = _app(store, cfg, backend)
    async with _scheduler(store, cfg, app, backend,
                          Clock(datetime(2026, 10, 10, 2, tzinfo=UTC))) as sched:
        run = await sched.run_now("world")
        await sched.tick()
        await until(lambda: backend.hung)          # its turn streams
        await freeze.freeze(app, by="user", why="a test")
        await until(lambda: _state(store, run["id"], "waiting"))
        await until(lambda: _idle(sched))
        await sched.tick()
        [row] = await _runs(store)
        assert (row["state"], row["reason"]) == ("waiting", runs_mod.FROZEN), \
            "it waits, not failed, and does not start while frozen"
        await freeze.unfreeze(app, by=OWNER)
        await sched.tick()
        await until(lambda: _state(store, run["id"], "done"))
    [row] = await _runs(store)
    assert await _turns(store, row["conversation_id"]) == 1, "the cut turn went on"


async def test_routines_list_and_read_tell_a_run_in_the_app_zone(store, cfg):
    from celine.schedules.skill import Routines
    from celine.skills import ToolContext
    cfg.timezone = "Europe/Berlin"
    cfg.schedules = {"world": _s("world")}
    run_cid = await conversations.create(store, "run")
    await store.write(lambda c: add_run(c, "r", "world", slot="2026-10-30T01:00:00.000+00:00",
                                        state="waiting", conversation_id=run_cid))
    skill = Routines(cfg)
    skill.app = SimpleNamespace(cfg=cfg)
    ctx = ToolContext(conversation_id="c", turn_id="t", tool_call_id="x", store=store,
                      config=cfg, emit=None)  # type: ignore[arg-type]
    listed = (await skill.list(ctx)).content
    assert listed.endswith(", last run Fri 30 Oct 02:00 waiting"), listed
    assert "- run:r Fri 30 Oct 02:00 waiting" in (await skill.read(ctx, "world")).content


async def test_a_later_run_hears_which_of_tonights_notes_are_not_there(store, cfg, tmp_path):
    """A run done without its note: its result carries the error, and a later run of the
    night is told which notes are missing, with why, so it does not read an empty path as
    if it held something. A note that is there, a skipped run and its own are not listed."""
    cfg.schedules = {"review": _s("review", note="diary/{{date}}-review.md"),
                     "world": _s("world", note="diary/{{date}}-world.md"),
                     "dream": _s("dream", note="dream/{{date}}.md"),
                     "merge": _s("merge", note="diary/{{date}}-merge.md")}
    root = tmp_path / "nb"
    (root / "diary").mkdir(parents=True)
    (root / "diary" / "2026-10-10-world.md").write_text("news")
    lost = ("The note diary/2026-10-10-review.md was not written: the run ended with a tool call "
            "and no answer after it.")
    def three(c):
        add_run(c, "r1", "review", slot="2026-10-10T01:00:00.000+00:00", result="Reviewing the night.",
                error=lost)
        add_run(c, "r2", "world", slot="2026-10-10T02:00:00.000+00:00", result="The news.")
        add_run(c, "r3", "dream", slot="2026-10-10T03:00:00.000+00:00", state="skipped")
    await store.write(three)
    res = await store.read(lambda c: runs_mod.results(c, "2026-10-10", cfg, root))
    assert res["review"] == f"Reviewing the night.\n\n({lost})"
    assert res["world"] == "The news."
    gone = await store.read(lambda c: runs_mod.unwritten(c, cfg, "2026-10-10", "merge", root))
    assert gone == [f"- diary/2026-10-10-review.md (Review, its run of Sat 10 Oct 01:00): {lost}"]
    assert await store.read(lambda c: runs_mod.unwritten(
        c, cfg, "2026-10-10", "review", root)) == [], "its own is not listed"


async def test_a_run_that_ended_without_an_answer_names_the_note_it_left(store, cfg, tmp_path):
    """Bug 133: Review wrote its whole note, failed, and its retry stopped at its time
    limit; the run after it read only "(no result: ...)" and took the note for lost. Its
    result names the note under the first try's date, when it was written and its lines.
    A run whose note is not there says only why."""
    cfg.timezone = "Europe/Berlin"                       # 03:33 UTC is 05:33 there
    cfg.schedules = {"review": _s("review", note="diary/{{date}}-review.md"),
                     "world": _s("world", note="diary/{{date}}-world.md")}
    root = tmp_path / "nb"
    (root / "diary").mkdir(parents=True)
    note = root / "diary" / "2026-10-10-review.md"
    note.write_text("# Review\n\nEvery talk of the night.\n")
    at = datetime(2026, 10, 10, 3, 33, tzinfo=timezone.utc).timestamp()
    os.utime(note, (at, at))
    stopped = "Stopped at its time limit of 180 minutes, with 1 sub-agent still working: audit."

    def three(c):
        add_run(c, "r1", "review", slot="2026-10-10T01:00:00.000+00:00", state="failed",
                error="No answer")
        add_run(c, "r2", "review", slot="2026-10-10T01:20:00.000+00:00", state="failed",
                error=stopped, again_of="r1")
        add_run(c, "r3", "world", slot="2026-10-10T02:00:00.000+00:00", state="failed",
                error="No answer")
    await store.write(three)
    res = await store.read(lambda c: runs_mod.results(c, "2026-10-10", cfg, root))
    assert res["review"] == (f"(no result: {stopped} Its note diary/2026-10-10-review.md is in "
                             f"the notebook, written 10 Oct 05:33, 3 lines.)")
    assert res["world"] == "(no result: No answer)"
    assert await store.read(lambda c: runs_mod.results(c, "2026-10-10", cfg, None)) == {
        "review": f"(no result: {stopped})", "world": "(no result: No answer)"}, "no notebook"

    def again(c):
        add_run(c, "r4", "world", slot="2026-10-10T02:40:00.000+00:00", state="failed",
                error="The model broke", again_of="r3")
    await store.write(again)
    (root / "diary" / "2026-10-10-world.md").write_text("News.")
    os.utime(root / "diary" / "2026-10-10-world.md", (at, at))
    assert (await store.read(lambda c: runs_mod.results(c, "2026-10-10", cfg, root)))["world"] \
        == ("(no result: The model broke. Its note diary/2026-10-10-world.md is in the notebook, "
            "written 10 Oct 05:33, 1 line.)"), "the latest run counts; a why without a stop"


async def test_a_daytime_routines_note_is_looked_for_under_its_own_runs_date(store, cfg, tmp_path):
    """Bug 113: the night of 10 Oct holds a daytime routine's run of 9 Oct 22:00, run
    again at 02:15; both write under 9 Oct. A run of that night's morning looks for the
    note there, never under its own date, and a note missing there names the run."""
    cfg.schedules = {"dream": _s("dream", cron="0 10-23/2 * * *", daytime=True,
                                 note="diary/{{date}}-dream.md"),
                     "review": _s("review", note="diary/{{date}}-review.md")}
    root = tmp_path / "nb"
    (root / "diary").mkdir(parents=True)

    def two(c):
        add_run(c, "r1", "dream", slot="2026-10-09T22:00:00.000+00:00", night="2026-10-10",
                state="failed", error="The model broke.")
        add_run(c, "r2", "dream", slot="2026-10-10T02:15:00.000+00:00", night="2026-10-10",
                again_of="r1", result="An hour of free time.")
    await store.write(two)

    async def gone() -> list[str]:
        return await store.read(lambda c: runs_mod.unwritten(c, cfg, "2026-10-10", "review",
                                                              root))
    assert await gone() == ["- diary/2026-10-09-dream.md (Dream, its run of Sat 10 Oct 02:15): "
                            "the run left no note"]
    (root / "diary" / "2026-10-09-dream.md").write_text("The hour.")
    assert await gone() == [], "the note its run wrote, under the date it filled in"
