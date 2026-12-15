"""The agent's hand on the Routines: routines__list (the routines and the triggers, or the
runs of a calendar day or the newest runs), routines__read, routines__write, routines__run and routines__amend. A write is schedules/edit.py's, the same checks as the Routines page,
recorded as its own (its texts' History by it); a run it starts is `started_by` it
(runs.started_by), so both show as its own in Events and in the routine's history. An
amend is its correction of a finished run's result, kept beside the run (runs.add_amend):
the result stays as it came, and the correction shows above it."""
from __future__ import annotations

import datetime as dt
import difflib
import json
from typing import Annotated

from ..clock import zone
from ..core.ids import now, when
from ..errors import CelineError
from ..skills import ToolContext, ToolResult, guide, tool, described
from ..turns.compact import one_line
from . import shown
from .runs import CORRECTION, ENDED, ROW, add_amend, view as run_view

RUNS_SHOWN = 5
RUNS_MAX = 50       # runs one routines__list(runs=) gives at most
RESULT_LINE = 160   # characters of a run's result's last line
# what routines__write changes when it is given, besides its time or cron
FIELDS = ("label", "prompt", "role", "on", "note", "after", "wall_minutes", "tool_rounds",
          "daytime", "note_as_written")
AROUND = 2          # unchanged lines kept around each change on its card


def _when(s) -> str:
    return f"every day at {s.time}" if s.time else f"cron {s.cron}"


def changed(old, given: dict) -> dict:
    """The routine's fields once routines__write with the arguments `given` is saved:
    `old` (its Schedule, None for a new one) with what `given` holds in place of its own,
    a time or cron given replacing the cron it had."""
    body = old.raw() if old else {}
    if old and old.reviewer_prompt:
        body["reviewer_prompt"] = old.reviewer_prompt
    body.update({k: given[k] for k in FIELDS if given.get(k) is not None})
    time, cron = (str(given.get(k) or "").strip() or None for k in ("time", "cron"))
    if time or cron:                     # the new when replaces the old one
        body.pop("cron", None)
        body.update({k: v for k, v in (("time", time), ("cron", cron)) if v})
    return body


def _typed(key: str, v):
    """A routines__write argument as the tool takes it: a model may send "true" or "180"."""
    if isinstance(v, str) and key in ("on", "daytime", "note_as_written") and \
            v.strip().lower() in ("true", "false"):
        return v.strip().lower() == "true"
    if isinstance(v, str) and key in ("wall_minutes", "tool_rounds") and v.strip().isdigit():
        return int(v)
    return v


def _value(v) -> str:
    """A field's value on a card."""
    if v is None or v == [] or v == "":
        return "none"
    if isinstance(v, list):
        return ", ".join(str(x) for x in v)
    return json.dumps(v) if isinstance(v, bool) else str(v)


def _lines(before: str, after: str) -> tuple[str, int, int]:
    """The lines of `after` that differ from `before`, with AROUND lines kept around
    each change, "- " before a line taken out and "+ " before one put in, each part
    under the line of `after` it starts at. -> (that text, lines put in, lines taken out)."""
    a, b = before.splitlines(), after.splitlines()
    out: list[str] = []
    put = took = 0
    for group in difflib.SequenceMatcher(None, a, b, autojunk=False).get_grouped_opcodes(AROUND):
        out.append(f"Line {group[0][3] + 1}:")
        for tag, i1, i2, j1, j2 in group:
            if tag == "equal":
                out += [f"  {x}" for x in a[i1:i2]]
                continue
            out += [f"- {x}" for x in a[i1:i2]] + [f"+ {x}" for x in b[j1:j2]]
            took, put = took + i2 - i1, put + j2 - j1
        out.append("")
    return "\n".join(out).rstrip(), put, took


def _run_line(r: dict, tz, label: bool = False) -> str:
    """One run (runs.view) as a line: run:<id> (an intercom address that
    past_conversations__read takes too), its routine's label with `label`, its slot, its
    state, who started it, its error or reason, the agent's corrections of its result
    whole, newest first, and under them its result's last line."""
    last = next((x for x in reversed((r["result"] or "").splitlines()) if x.strip()), "")
    fixes = "".join("\n  " + CORRECTION.format(at=when(m["at"], tz), text=m["text"].replace(
        "\n", "\n    ")) for m in r["amends"])
    return (f"- run:{r['id']}" + (f" {r['label']}" if label else "") +
            f" {when(r['slot'], tz)} {r['state']}" +
            (f", started by {r['started_by']}" if r["started_by"] != "clock" else "") +
            (f": {r['error'] or r['reason']}" if r["error"] or r["reason"] else "") + fixes +
            (f"\n  result: {one_line(last, RESULT_LINE)}" if last else ""))


def _named(c, key: str) -> list:
    """The runs whose id is `key` or starts with it, the one that is `key` first; two at
    most."""
    return c.execute("SELECT id, state FROM runs WHERE id = ? OR substr(id, 1, ?) = ? "
                     "ORDER BY id = ? DESC LIMIT 2", (key, len(key), key, key)).fetchall()


class Routines:
    name = "routines"
    guide = guide("routines")
    description = described()

    def __init__(self, cfg):
        self.cfg = cfg

    app = None      # the running app (core/services.py), from skills.build

    def _every(self) -> dict:
        return getattr(self.app.cfg if self.app else self.cfg, "schedules", None) or {}

    @tool()
    async def list(
        self,
        ctx: ToolContext,
        day: Annotated[str | None, "A day, such as 2026-11-08: the runs whose time is "
                                   "on that date, midnight to midnight, every "
                                   "routine's."] = None,
        runs: Annotated[int, f"The newest runs of every routine, this many, at most "
                             f"{RUNS_MAX}."] = 0,
    ) -> ToolResult:
        """List the Routines (name, label, when, on or off, the newest run) and the
        triggers (name, label, on or off, when it last fired, its background task's
        conversation id). With day or runs, runs instead: each run:<id> with its
        routine, time, state, reason, your corrections of its result (routines__amend)
        and its result's last line. A day lists what the Routines page shows under that
        day."""
        tz = zone(ctx.config)
        if day or runs:
            return await self._runs(ctx, day, runs, tz)
        every = self._every()
        # SQLite: the bare columns come from the row of max(slot)
        last = await ctx.store.read(lambda c: {r["schedule"]: dict(r) for r in c.execute(
            "SELECT schedule, state, max(slot) AS slot FROM runs GROUP BY schedule")})
        lines = []
        for s in sorted(every.values(), key=lambda s: (s.time or "99", s.name)):
            r = last.get(s.name)
            lines.append(f"- {s.name}: {shown(s)}, {_when(s)}, {'on' if s.on else 'off'}" +
                         (f", last run {when(r['slot'], tz)} {r['state']}"
                          if r else ", no runs yet"))
        lines = lines or ["No routines."]
        if fires := await self._triggers(ctx, tz):
            lines += ["Triggers:", *fires]
        return ToolResult(content="\n".join(lines), display={"routines": len(every)})

    async def _runs(self, ctx: ToolContext, day: str | None, n: int, tz) -> ToolResult:
        """routines__list's runs: those of the calendar day `day` (a run's `day`), else the
        newest `n`."""
        if day:
            try:
                day = dt.date.fromisoformat(day.strip()).isoformat()
            except ValueError:
                return ToolResult(content=f"{day!r} is not a day. Use 2026-11-08.",
                                  is_error=True)
            sql, args = f"{ROW} WHERE r.day = ? ORDER BY r.slot", (day,)
        else:
            sql, args = f"{ROW} ORDER BY r.slot DESC LIMIT ?", (min(max(n, 1), RUNS_MAX),)
        rows = await ctx.store.read(lambda c: [run_view(r, self.app.cfg)
                                               for r in c.execute(sql, args)])
        if not rows:
            return ToolResult(content=f"No runs on {day}." if day
                              else "No runs yet.", display={"runs": 0})
        return ToolResult(content="\n".join(_run_line(r, tz, label=True) for r in rows),
                          display={"runs": len(rows)})

    async def _triggers(self, ctx: ToolContext, tz) -> list[str]:
        """The triggers the loaded skills declare, one line each."""
        from ..triggers import declared, fired, state
        found = declared(getattr(self.app, "registry", None)).values()
        if not found:
            return []
        names = [t.name for _, t in found]

        def fn(c):
            return {n: (fired(c, n), c.execute(
                "SELECT id FROM conversations WHERE trigger_key = ?",
                (f"trigger:{n}",)).fetchone()) for n in names}
        seen = await ctx.store.read(fn)
        cfg = self.app.cfg
        out = []
        for _, t in found:
            at, conv = seen[t.name]
            out.append(f"- {t.name}: {cfg.substitute(t.label)}, "
                       f"{'on' if state(cfg, t)['on'] else 'off'}, " +
                       (f"last fired {when(at, tz)}" if at else "never fired") +
                       (f", conversation {conv[0][:8]}" if conv else ""))
        return out

    @tool()
    async def read(
        self,
        ctx: ToolContext,
        name: Annotated[str, "The routine's name, as routines__list gives it."],
    ) -> ToolResult:
        """Read one Routine whole (every setting, its prompt and its reviewer prompt)
        and its newest runs: each run:<id> (its address on the intercom, and what
        past_conversations__read takes) with its time, state, reason, your corrections
        of its result (routines__amend) and its result's last line."""
        s = self._every().get(name.strip())
        if s is None:
            return ToolResult(content=f"There is no routine {name!r}: routines__list.",
                              is_error=True)
        settings = {k: v for k, v in s.raw().items() if k != "prompt"}
        runs = await ctx.store.read(lambda c: [run_view(r, self.app.cfg) for r in c.execute(
            f"{ROW} WHERE r.schedule = ? ORDER BY r.slot DESC LIMIT ?",
            (s.name, RUNS_SHOWN))])
        lines = [f"{shown(s)} ({s.name}), {_when(s)}.",
                 "Settings: " + json.dumps(settings, ensure_ascii=False),
                 f"Prompt:\n{s.prompt}"]
        if s.reviewer_prompt:
            lines.append(f"Reviewer prompt ({s.reviewer}):\n{s.reviewer_prompt}")
        lines.append("Newest runs:" if runs else "No runs yet.")
        lines += [_run_line(r, zone(ctx.config)) for r in runs]
        return ToolResult(content="\n".join(lines), display={"routine": s.name})

    @tool(read_only=False, destructive=False)
    async def write(
        self,
        ctx: ToolContext,
        name: Annotated[str, "The routine's name: lowercase letters, digits, - or _. A "
                             "new name makes a new routine."],
        label: Annotated[str | None, "What it is called on the Routines page."] = None,
        prompt: Annotated[str | None, "The whole prompt the run starts with."] = None,
        time: Annotated[str | None, "HH:MM: every day at that time."] = None,
        cron: Annotated[str | None, "A cron line (minute hour day month weekday) when it "
                                    "is not daily."] = None,
        role: Annotated[str | None, "The model role its turns run on, such as chat."] = None,
        on: Annotated[bool | None, "true: it runs at its time; false: it does not. false "
                                   "alone is saved at once and {{username}} is told; "
                                   "every other change waits for their approval."] = None,
        note: Annotated[str | None, "A notebook path its answer is written to, like "
                                    "radar/{{date}}.md. Empty: none."] = None,
        after: Annotated[list[str] | None, "Names of the routines of the same night it "
                                           "runs after."] = None,
        wall_minutes: Annotated[int | None, "The minutes a run may work, waits for a model "
                                            "busy with other work left out; the Routine time "
                                            "limit in Settings caps it."] = None,
        tool_rounds: Annotated[int | None, "The steps one turn of its run may take, in place of "
                                           "Tool rounds per turn in Settings."] = None,
        daytime: Annotated[bool | None, "true: {{date}} is the calendar date of its slot. "
                                        "false: the date of its night, which from 12:00 on "
                                        "is the next date."] = None,
        note_as_written: Annotated[bool | None, "true: a note the run writes itself stays as "
                                                "it last wrote it, whatever calls come after, "
                                                "and its final answer is the result alone. "
                                                "false: when the run works on after writing "
                                                "its note, its final answer is added under "
                                                "it."] = None,
    ) -> ToolResult:
        """Make or change a Routine with the same checks as the Routines page. A change
        changes only what you give; everything else stays as it is. A new routine needs
        label, prompt and time or cron."""
        from ..settings.files import Invalid
        from .edit import save
        name = name.strip()
        old = self._every().get(name)
        time, cron = (time or "").strip() or None, (cron or "").strip() or None
        if old is None:
            missing = [k for k, v in (("label", label), ("prompt", prompt)) if v is None]
            missing += [] if time or cron else ["time or cron"]
            if missing:
                return ToolResult(content=f"Not saved: there is no routine {name!r} yet "
                                          f"(routines__list), and a new one needs "
                                          f"{', '.join(missing)}.", is_error=True)
        body = changed(old, {"label": label, "prompt": prompt, "role": role, "on": on,
                             "note": note, "after": after, "wall_minutes": wall_minutes,
                             "tool_rounds": tool_rounds, "daytime": daytime,
                             "note_as_written": note_as_written, "time": time,
                             "cron": cron})
        try:
            s, applied = await save(self.app, name, body, "agent")
        except Invalid as e:
            return ToolResult(content=f"Not saved ({e.field}): {e.message}", is_error=True)
        except CelineError as e:
            return ToolResult(content=f"Not saved: {e.message}", is_error=True)
        # the routine as the running app holds it after the save, read back
        if applied is False or name not in self._every():
            why = "; ".join(p.message for p in self.app.cfg.problems if p.fatal) or \
                "it is not among the routines it runs"
            return ToolResult(content=f"Saved {name}, but the app did not load it: {why}.",
                              is_error=True, display={"routine": name, "new": old is None})
        s = self._every()[name]
        if old is not None and old.on and not s.on and self.app.intercom is not None:
            await self.app.intercom.send("system:app", "user",
                                         f"Routine {shown(s)} was switched off by "
                                         f"{self.cfg.substitute('{{name}}')}.", kind="notice")
        return ToolResult(content=f"Saved {shown(s)} ({s.name}), {_when(s)}, "
                                  f"{'on' if s.on else 'off'}.",
                          display={"routine": s.name, "new": old is None})

    async def ask_card(self, args: dict
                       ) -> tuple[list[tuple[str, str]], tuple[str, str] | None] | None:
        """Bastet's card for a routines__write with `args` (guard/calls.py), against the
        routine as it is: each field it changes before and after, its prompt's changed
        lines under Details; a new routine's fields, its whole prompt there. -> (facts,
        detail). A call with no name (routines__amend) gets none: its arguments are its
        card."""
        if "name" not in args:
            return None
        name = str(args.get("name") or "").strip()
        old = self._every().get(name)
        before = changed(old, {}) if old else {}
        after = changed(old, {k: _typed(k, v) for k, v in args.items()})
        facts = [("Routine", f"{shown(old)} ({name})") if old else
                 ("New routine", f"{args.get('label') or name} ({name})")]
        for k in dict.fromkeys([*before, *after]):
            if k != "prompt" and before.get(k) != after.get(k):
                facts.append((k, f"{_value(before.get(k))} → {_value(after.get(k))}"
                              if old else _value(after.get(k))))
        was, now = str(before.get("prompt") or ""), str(after.get("prompt") or "")
        if old is None:
            return facts, (("Prompt", now) if now else None)
        if was == now:
            return (facts if len(facts) > 1 else [*facts, ("Changes", "none")]), None
        text, put, took = _lines(was, now)
        facts.append(("prompt", f"{put} line{'' if put == 1 else 's'} added and {took} "
                                f"removed, shown under Details"))
        return facts, ("Prompt changes", text)

    @tool(read_only=False, destructive=False)
    async def run(
        self,
        ctx: ToolContext,
        name: Annotated[str, "The routine's name."],
    ) -> ToolResult:
        """Start a run of a Routine now. It waits like any run and starts when the one
        before it is done. Its address on the intercom is run:<id>."""
        name = name.strip()
        if name not in self._every():
            return ToolResult(content=f"There is no routine {name!r}: routines__list.",
                              is_error=True)
        if self.app.schedules is None:
            return ToolResult(content="Routines are off.",
                              is_error=True)
        run = await self.app.schedules.run_now(name, by="agent")
        return ToolResult(content=f"Run run:{run['id']} of {run['label']} waits to start.",
                          display={"run": run["id"]})

    @tool(read_only=False, destructive=False)
    async def amend(
        self,
        ctx: ToolContext,
        run: Annotated[str, "The run: run:<id> as routines__read and routines__list give "
                            "it; the first 8 characters of its id are enough."],
        text: Annotated[str, "Your correction: the claim in its result that was wrong and "
                             "what is right, in a few sentences."],
    ) -> ToolResult:
        """Correct a finished run's result when a claim in it turns out wrong. The result
        stays as the run gave it; your correction is kept beside it with when you wrote
        it and shows above it: on the Routines page, in routines__read and
        routines__list, and in {{result:<routine>}} for the runs after it. A later
        correction of the same run does not replace an earlier one: they show newest
        first."""
        key, text = run.strip().removeprefix("run:").strip(), text.strip()
        rows = await ctx.store.read(lambda c: _named(c, key)) if key else []
        r = rows[0] if rows and (len(rows) == 1 or rows[0]["id"] == key) else None
        if r is None:
            return ToolResult(content=f"Not saved: more than one run's id starts with "
                                      f"{key!r}, so give more of it." if rows else
                                      f"Not saved: there is no run {run.strip()!r} "
                                      f"(routines__read lists the runs).", is_error=True)
        if r["state"] not in ENDED:
            return ToolResult(content=f"Not saved: run:{r['id']} is {r['state']} and has no "
                                      f"result to correct until it finishes.", is_error=True)
        if not text:
            return ToolResult(content="Not saved: the text is empty.", is_error=True)
        cfg = self.app.cfg
        out = await ctx.store.write(lambda c: add_amend(c, ctx.store, cfg, r["id"], text,
                                                        ctx.conversation_id, now()))
        n = len(out["amends"])
        return ToolResult(content=f"Saved. It shows above the result of run:{r['id']} "
                                  f"({out['label']} {when(out['slot'], zone(ctx.config))})" +
                                  (f", the newest of its {n} corrections." if n > 1 else "."),
                          display={"run": r["id"]})
