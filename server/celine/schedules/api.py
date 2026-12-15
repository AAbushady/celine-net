"""Schedules and their runs. A schedule write is
schedules/edit.py's, the same as its own (schedules/skill.py). The schedule list, a saved
schedule and every answer that holds a run are models here (core/dto.py), and the page's
types are written from them."""
from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Literal

from fastapi import APIRouter, Request
from pydantic import Field

from ..core.dto import Answer, Display, FilterOption
from ..core.ids import iso
from ..core.statuses import SCHEDULED, WAITING_FOR_YOU, RunState
from ..errors import CelineError, NotFound
from ..settings import files, seed
from ..settings.files import Invalid
from ..settings.registry import ROLES
from ..clock import zone
from ..core.route_params import TheConfig, TheServices, TheStore
from . import VARIABLES, fill, run_date, run_roles, shown, words
from .runs import IDLE_MINUTES, LATE_MINUTES, ROW, STOPPED, _repeated, first_slot, notebook, \
    results, view as run_view

router = APIRouter(prefix="/api")
DAYS = 14                       # the past days the page shows
PLANNED = 100                   # the slots of one schedule the rest of a day lists at most
# a field's "?" on the schedule page (ui Help): at most two sentences, filled by the server;
# what runs.py does (_fail, _idle_skip), the period in the Routines page's word (day)
HELP = {
    "on_fail": "Retry runs a failed run again after 15 minutes, 1 hour and 4 hours for the "
               "same day, never past the next run, unless it was stopped or over the time "
               "limit. Skip ends it with no notice.",
    "idle_only": f"A run starts only when nobody used the app in the last {IDLE_MINUTES} "
                 "minutes, else it is skipped at once; so is one still waiting for another "
                 f"reason {LATE_MINUTES} minutes after its time. Run now and Retry are not "
                 "skipped for this.",
    "wall_minutes": "The most minutes one run may work; waiting for a model busy with other "
                    "work does not count. Empty uses the Routine time limit in Settings, "
                    "Advanced.",
    "tool_rounds": "The most tool rounds one turn of a run may take; its sub-agents keep "
                   "theirs. Empty uses Tool rounds per turn in Settings, Advanced.",
    "note_as_written": "On: a note the run writes itself stays as it last wrote it, and its "
                       "final answer is the run's result alone. Off: when the run works on "
                       "after writing its note, its final answer is added under the note.",
}
OnFail = Literal["retry", "skip"]


class Schedule(Answer):
    """One schedule as the Routines page shows and edits it."""
    name: str
    label: str = Field(description="as written, {{username}} and {{name}} kept: what the "
                                   "editor edits and PUTs back")
    title: str = Field(description="the label filled, what the page shows")
    summary: str = Field(description="one sentence under its name in the onboarding, '' for none")
    cron: str
    time: str | None = Field(description='"02:00" for a daily one, else null')
    every: str = Field(description='when it runs, in words ("Daily at 02:00", "Sundays at '
                                   '07:00"), else the cron line')
    prompt: str
    after: list[str] = Field(description="the schedules whose runs of the same day it runs after")
    reviewer: str = Field(description="the reviewer prompt's file, '' for none")
    reviewer_prompt: str
    turns: int
    note: str = Field(description="a notebook path with variables, '' for none")
    role: str
    on: bool
    idle_only: bool = Field(description="it starts only while nobody uses the app")
    daytime: bool = Field(description="its dates are the calendar date of its slot, not the night's")
    wall_minutes: int | None = Field(description="the most minutes a run may work, null for "
                                                 "the Routine time limit")
    tool_rounds: int | None = Field(description="the most tool rounds of one turn of a run, "
                                                "null for Tool rounds per turn")
    on_fail: OnFail = Field(description="When a run fails: retry runs a failed run again up "
                                        "to three times for the same day, skip ends it skipped")
    note_as_written: bool = Field(description="a note the run writes itself stays as it wrote "
                                              "it; its final answer is never added under it")


class SavedSchedule(Schedule):
    """A schedule as saved, and whether the running app loaded it."""
    applied: bool


class OnFailChoice(Answer):
    value: OnFail
    label: str


class ScheduleChoices(Answer):
    """A field's choices, the server's words."""
    on_fail: list[OnFailChoice]


class ScheduleHelp(Answer):
    """A field's "?" text."""
    on_fail: str
    idle_only: str
    wall_minutes: str
    tool_rounds: str
    note_as_written: str


class RoleOption(Answer):
    name: str
    label: str


class ScheduleList(Answer):
    """GET /schedules."""
    schedules: list[Schedule] = Field(description="by time of day")
    roles: list[RoleOption] = Field(description="the chat roles a schedule can run on")
    variables: list[str] = Field(description="the words a prompt can hold")
    today: str = Field(description="the day the page opens on")
    choices: ScheduleChoices
    help: ScheduleHelp


CHOICES = ScheduleChoices(on_fail=[OnFailChoice(value="retry", label="Retry"),
                                   OnFailChoice(value="skip", label="Skip")])


class RunRef(Answer):
    """A run linked to this one: its id and its slot's time of day."""
    id: str
    at: str


class RunAmend(Answer):
    """The agent's correction of a run's result (routines__amend), shown above it."""
    id: int
    text: str
    at: str = Field(description="when it was written")
    conversation_id: str | None = Field(description="the conversation it was written from")


class Run(Answer):
    """One run (runs.view)."""
    id: str
    schedule: str
    label: str
    slot: str = Field(description="the planned time (UTC)")
    at: str = Field(description="the slot's time of day in the app's zone")
    day: str = Field(description="the calendar day that time is on, the day the page lists "
                                 "it under")
    night: str = Field(description="the night its dates and results come from")
    state: RunState
    display: Display = Field(description="its state as the page shows it, the server's "
                                         "words and tone")
    reason: str = Field(description="why it waits or why it was skipped, '' when nothing "
                                    "holds it")
    reason_why: str = Field(description="the reason without the Waiting its state word says")
    conversation_id: str | None
    result: str | None = Field(description="as the run gave it, never changed")
    error: str | None
    amends: list[RunAmend] = Field(description="the agent's corrections of its result, "
                                               "newest first, shown above it")
    created_at: str
    started_at: str | None
    finished_at: str | None
    started_by: Literal["clock", "user", "agent"]
    again_of: RunRef | None = Field(description="the run it runs again (Retry)")
    retried: RunRef | None = Field(description="the run that runs it again")


class ListedRun(Run):
    """A run in a list."""
    asked: bool = Field(description="an approval waits in it or in a sub-agent of it; its "
                                    "display is Waiting for you then")


class PlannedRun(Answer):
    """A slot still to come today: no run yet."""
    schedule: str
    label: str
    slot: str = Field(description="UTC")
    at: str = Field(description="its time of day")
    display: Display


class RunDay(Answer):
    """One of the days the page shows."""
    day: str
    failed: bool = Field(description="the newest try of one of its schedules that day failed")


class RunList(Answer):
    """GET /runs."""
    runs: list[ListedRun] = Field(description="oldest slot first")
    planned: list[PlannedRun] = Field(description="what is still to come today, when the "
                                                  "day is today, else nothing")
    filters: list[FilterOption] = Field(description="the State options of the day's list")
    days: list[RunDay] = Field(description="newest first")
    today: str


class RunDetail(Answer):
    """GET /runs/{id}: the run, and what its schedule asks filled for its date (null for a
    deleted schedule)."""
    run: Run
    prompt: str | None
    reviewer_prompt: str | None
    note: str | None


class OneRun(Answer):
    """A run made, stopped or run again."""
    run: Run


def _folder(cfg):
    return seed.schedules_dir(files.settings_dir(cfg))


def _today(cfg) -> date:
    """The day the page opens on: today's date in the app's zone."""
    return datetime.now(zone(cfg)).date()


def _view(s) -> dict:
    """`label` as written (its {{username}} and {{name}} kept, so a save keeps them),
    `title` the label filled; `every` its cron in words ("Daily at 02:00", schedules.words)."""
    return {"name": s.name, "label": s.label, "title": shown(s), "summary": s.summary,
            "cron": s.cron, "time": s.time, "every": words(s.cron),
            "prompt": s.prompt, "after": list(s.after),
            "reviewer": s.reviewer, "reviewer_prompt": s.reviewer_prompt, "turns": s.turns,
            "note": s.note, "role": s.role, "on": s.on, "idle_only": s.idle_only,
            "daytime": s.daytime, "wall_minutes": s.wall_minutes,
            "tool_rounds": s.tool_rounds, "on_fail": s.on_fail,
            "note_as_written": s.note_as_written}


def _planned(cfg, taken: set[tuple[str, str]], now_: datetime) -> list[dict]:
    """What is still to come on the day of `now_` (a time in the app's zone): every slot of
    a schedule that is on, after `now_` and before midnight, that has no run yet (`taken`:
    the (schedule, slot) of the day's runs), soonest first; each {schedule, label, slot
    (UTC), at (its time of day)}. A schedule with several slots a day gives each of them,
    at most PLANNED; the wall time the clocks repeat is left out, as the scheduler leaves
    it."""
    from croniter import croniter
    out = []
    for s in (getattr(cfg, "schedules", None) or {}).values():
        if not s.on:
            continue
        slots = croniter(s.cron, now_)
        for _ in range(PLANNED):
            at = slots.get_next(datetime)
            if at.date() != now_.date():
                break
            if (s.name, iso(at)) not in taken and not _repeated(at, now_.tzinfo):
                out.append({"schedule": s.name, "label": shown(s), "slot": iso(at),
                            "at": f"{at:%H:%M}", "display": SCHEDULED})
    return sorted(out, key=lambda p: (p["slot"], p["schedule"]))


def _scheduler(services):
    """The running Scheduler: set while Routines is on."""
    if (s := services.schedules) is None:
        raise CelineError("unavailable", "Routines are off.", 409)
    return s


@router.get("/schedules")
async def list_schedules(cfg: TheConfig) -> ScheduleList:
    """Every schedule by time of day, with what its editor needs (ScheduleList)."""
    rows = sorted(cfg.schedules.values(), key=lambda s: (s.time or "99", s.name))
    return ScheduleList(
        schedules=[Schedule(**_view(s)) for s in rows],
        roles=[RoleOption(name=r, label=ROLES[r]["label"]) for r in run_roles()],
        variables=[*VARIABLES, *(f"result:{s.name}" for s in rows)],
        today=_today(cfg).isoformat(), choices=CHOICES,
        help=ScheduleHelp(**{k: cfg.substitute(v) for k, v in HELP.items()}))


@router.put("/schedules/{name}")
async def put_schedule(request: Request, services: TheServices, name: str) -> SavedSchedule:
    """{label, summary, cron or time ("02:00": every day then), prompt, after, reviewer,
    reviewer_prompt, turns, note, role, on, idle_only
    (start only when nobody used the app for IDLE_MINUTES, else skip that run),
    wall_minutes (minutes it may run, null: the Routine time limit),
    tool_rounds (steps one turn of a run may take, null: Tool rounds per turn),
    daytime (true: its dates are the calendar date of its slot, not the night's),
    on_fail (retry or skip), note_as_written (true: a note the run writes itself gets
    nothing added under it); daytime, on_fail and note_as_written left out, the stored
    ones stay}: the
    whole schedule, made or replaced.
    `reviewer_prompt` is the reviewer's text, written to the file `reviewer` names
    (`<name>-reviewer.md` when none is named); empty: no reviewer. -> the schedule as in
    the list, and `applied`."""
    from ..api.deps import json_body
    from .edit import FIELDS, save
    body = await json_body(request, allow=FIELDS)
    s, applied = await save(services, name, body, "user")
    return SavedSchedule(**_view(s), applied=applied)


@router.delete("/schedules/{name}")
async def delete_schedule(cfg: TheConfig, services: TheServices, name: str) -> dict:
    """The schedule goes, its reviewer prompt with it when no other schedule talks with
    it. Its waiting and running runs stop, all its runs stay readable. Refused while
    another schedule follows it."""
    from .. import reload
    from ..settings import write
    every_ = cfg.schedules
    s = every_.get(name)
    if s is None:
        raise NotFound("schedule")
    after = [shown(o) for o in every_.values() if name in o.after]
    if after:
        raise Invalid("after", f"{after[0]} runs after {shown(s)}. Take it out of there first.")
    await _scheduler(services).stop_schedule(name)
    folder = _folder(cfg)
    async with write.lock():
        (folder / f"{name}.toml").unlink(missing_ok=True)
        if s.reviewer and not any(o.reviewer == s.reviewer for o in every_.values()
                                  if o.name != name):
            (folder / s.reviewer).unlink(missing_ok=True)
        applied = reload.apply(services)
    write.publish(services, ["schedules"])
    _scheduler(services).wake()
    return {"deleted": name, "applied": applied}


@router.post("/schedules/{name}/run")
async def run_schedule(cfg: TheConfig, services: TheServices, name: str) -> OneRun:
    """A run of the schedule at this second, waiting like any other."""
    if name not in cfg.schedules:
        raise NotFound("schedule")
    return OneRun(run=Run(**await _scheduler(services).run_now(name, by="user")))


def _date(raw, field: str) -> date:
    try:
        return date.fromisoformat(str(raw))
    except ValueError:
        raise Invalid(field, "The day is a date, such as 2026-01-10.") from None


@router.post("/schedules/preview")
async def preview(request: Request, store: TheStore, cfg: TheConfig, services: TheServices) -> dict:
    """{night, text}: `text` (a prompt, a reviewer prompt or a note path) filled as a run
    of that night gets it, with the results that night has so far and {{mood}} and the
    others as they are now (schedules/variables.py). -> {text}."""
    from ..api.deps import json_body
    body = await json_body(request, need=("night", "text"), allow=("night", "text"))
    night = _date(body["night"], "night")
    if not isinstance(body["text"], str):
        raise Invalid("text", "The text is text.")
    res = await store.read(lambda c: results(c, night.isoformat(), cfg, notebook(cfg)))
    from .variables import extras
    return {"text": fill(cfg, body["text"], night, res,
                         await extras(services, body["text"], night))}


@router.get("/runs")
async def list_runs(services: TheServices, day: str | None = None,
                    schedule: str | None = None, until: str | None = None) -> RunList:
    """The runs of `day` (a calendar date in the app's zone, midnight to midnight: a
    run's `day`; default: today) or of one `schedule` (its newest 50), oldest slot first;
    `planned` what is still to come today, when `day` is today (`_planned`: every slot
    left of every schedule that is on), else nothing; `filters` the State options of the
    day's list (the server's words, counted over the day's runs); `days` the DAYS days up
    to `until` (default and at most today), newest first. A run's `asked`: an approval
    waits in it or in a sub-agent of it (approvals.asked)."""
    from ..approvals import asked
    cfg, store = services.cfg, services.store
    waits = asked(services)
    held = getattr(services.schedules, "held", None)
    today = _today(cfg)
    which = _date(day, "day") if day else today
    last = min(_date(until, "until"), today) if until else today
    first = last - timedelta(days=DAYS - 1)
    def fn(c):
        if schedule is not None:
            rows = c.execute(f"{ROW} WHERE r.schedule = ? ORDER BY r.slot DESC LIMIT 50",
                             (schedule,)).fetchall()[::-1]
        else:
            rows = c.execute(f"{ROW} WHERE r.day = ? ORDER BY r.slot",
                             (which.isoformat(),)).fetchall()
        # each schedule's newest try of each day (a later slot replaces an earlier one)
        newest: dict[tuple[str, str], str] = {}
        for d in c.execute("SELECT day, schedule, state FROM runs WHERE day >= ? AND "
                           "day <= ? ORDER BY slot", (first.isoformat(), last.isoformat())):
            newest[(d["day"], d["schedule"])] = d["state"]
        return [run_view(r, cfg, r["id"] == held) for r in rows], newest
    runs, newest = await store.read(fn)
    failed = {n for (n, _), state in newest.items() if state == "failed"}
    days = [RunDay(day=n, failed=n in failed) for n in
            ((last - timedelta(days=i)).isoformat() for i in range(DAYS))]
    runs = [{**r, "asked": r["conversation_id"] in waits,
             **({"display": WAITING_FOR_YOU} if r["conversation_id"] in waits else {})}
            for r in runs]
    filters = [FilterOption(value="all", label="All", count=len(runs)),
               *(FilterOption(value=s.value, label=s.display["words"],
                              count=sum(1 for r in runs if r["state"] == s))
                 for s in (RunState.RUNNING, RunState.WAITING, RunState.FAILED, RunState.DONE))]
    planned = _planned(cfg, {(r["schedule"], r["slot"]) for r in runs},
                       datetime.now(zone(cfg))) if schedule is None and which == today else []
    return RunList(runs=[ListedRun(**r) for r in runs],
                   planned=[PlannedRun(**p) for p in planned], filters=filters, days=days,
                   today=today.isoformat())


@router.get("/runs/{rid}")
async def get_run(services: TheServices, rid: str) -> RunDetail:
    """The run, and what its schedule asks filled for its date (run_date of its first
    try, first_slot; null for a deleted schedule)."""
    cfg, store = services.cfg, services.store
    def one(c):
        r = c.execute(f"{ROW} WHERE r.id = ?", (rid,)).fetchone()
        return r, r and first_slot(c, r)
    r, slot = await store.read(one)
    if r is None:
        raise NotFound("run")
    s = cfg.schedules.get(r["schedule"])
    res = await store.read(lambda c: results(c, r["night"], cfg, notebook(cfg)))

    def filled(text: str) -> str | None:
        return fill(cfg, text, run_date(s, datetime.fromisoformat(slot), zone(cfg)),
                    res) if s and text else None
    held = getattr(services.schedules, "held", None) == rid
    return RunDetail(run=Run(**run_view(r, cfg, held)), prompt=filled(s.prompt if s else ""),
                     reviewer_prompt=filled(s.reviewer_prompt if s else ""),
                     note=filled(s.note if s else ""))


@router.post("/runs/{rid}/stop")
async def stop_run(services: TheServices, store: TheStore, cfg: TheConfig, rid: str) -> OneRun:
    """A waiting or running run stops, `stopped` "Stopped by <user>"; a running one's
    turn is aborted. 404: no such run; 400: it has finished."""
    exists = await store.read(lambda c: c.execute(
        "SELECT 1 FROM runs WHERE id = ?", (rid,)).fetchone())
    if exists is None:
        raise NotFound("run")
    out = await _scheduler(services).end(rid, "stopped",
                                        cfg.substitute(STOPPED))
    if out is None:
        raise Invalid("run", "The run has finished.")
    return OneRun(run=Run(**out))


@router.post("/runs/{rid}/retry")
async def retry_run(services: TheServices, rid: str) -> OneRun:
    """A failed, skipped or stopped run runs again for its night, now: a new waiting run
    `again_of` it (Scheduler.retry). 404: no such run; 400: it has not ended, it is
    done, it ran again already, or its schedule was deleted."""
    return OneRun(run=Run(**await _scheduler(services).retry(rid)))
