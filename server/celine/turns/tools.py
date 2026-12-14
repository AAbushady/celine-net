"""The single chokepoint every tool call resolves through."""
from __future__ import annotations

import inspect
import difflib
import json
import re
import keyword
import logging
from dataclasses import replace
from typing import Any

import anyio

from .. import guard, metrics
from ..errors import crashed, mask, mask_all
from ..guard import calls as bastet_calls, facts as guard_facts, mark
from ..guard import page as guard_page, passes as guard_passes, sources
from ..skills import CORE, META, ToolContext, ToolResult
from ..skills.gating import (NO_TOOL, OFF, READ_ONLY_REFUSAL, down_sentence, is_enabled,
                             read_mode_has)
from ..core.cancel import until_stop
from . import compact, store as turns

log = logging.getLogger("celine.tools")


async def run_tool_calls(turn, calls, store, cfg, registry, overrides,
                         token, jobs=None) -> None:
    """Runs a reply's calls and stores each result (the context builder sends them).

    The calls of one reply run concurrently when each is read-only and blocking, or
    hands work that only adds (not destructive) to a job, like several sub-agents
    started at once. Results are written in call order either way. Every call runs.
    Each call's arguments are parsed once, here (`args`: the object, or None when they
    are not one)."""
    tid, cid = turn["id"], turn["conversation_id"]
    calls = [{**c, "args": parsed(c["arguments"])} for c in calls]
    guarded = guard.enabled(cfg, cid)

    async def write(call, out) -> None:
        state, result, withheld = out
        result = await checked(received(result, turn, call, guarded, registry), turn,
                               call, store, cfg, getattr(registry, "app", None))
        if state not in ("gated", "detached", "cancelled"):
            result = await _with_guide(result, turn, call, store, cfg, registry,
                                       marked(result, guarded))
        withheld = mask(withheld or "") or None
        await turns.finish_tool_call(store, cid, call["message_id"], call["id"],
                                     call["name"], result, state, withheld)
        _seen(registry, cid, call["name"])
        known = registry is not None and registry.get(call["name"]) is not None
        metrics.TOOL_CALLS.labels(call["name"] if known else "unknown", state).inc()
        why = {"reason": compact.one_line(result.content, 200)} \
            if result.is_error or state == "gated" else {}
        log.info("tool done", extra={"event": "tool.done", "turn": tid,
                                     "tool": call["name"], "state": state, **why})
    if _concurrent(calls, registry):
        done: dict[str, tuple] = {}

        async def one(call):
            done[call["id"]] = await _resolve(
                turn, call, store, cfg, registry, overrides, token, jobs)
        async with anyio.create_task_group() as tg:
            for call in calls:
                tg.start_soon(one, call)
        for call in calls:
            if done.get(call["id"]) is not None:     # None: shutdown before it started
                await write(call, done[call["id"]])
        return
    for call in calls:
        out = await _resolve(turn, call, store, cfg, registry, overrides, token, jobs)
        if out is None:                            # shutdown: left pending, settled interrupted
            break
        await write(call, out)


def parsed(arguments: str | None) -> dict | None:
    """A call's arguments as the object they must be; None when they are not one."""
    try:
        args = json.loads(arguments or "{}")
    except json.JSONDecodeError:
        return None
    return args if isinstance(args, dict) else None


def _seen(registry, cid: str, name: str) -> None:
    """A result landed: the approvals name the last one that read from outside
    (celine/approvals.py)."""
    approvals = getattr(getattr(registry, "app", None), "approvals", None)
    if approvals is not None:
        approvals.seen(cid, name)


async def _with_guide(result: ToolResult, turn, call: dict, store, cfg, registry,
                      shown: str) -> ToolResult:
    """A call that reached its tool, of a skill whose guide is not in what it reads
    (skills/meta.py had): the skill's load comes with it (Skills.with_call), in display
    "guide", after the result as it reads it (mark.shown, outside any wrapper), in the
    room the result (`shown`) left of the cap, so one tool message stays inside it.
    `turn["guides"]` holds what it has for the whole turn ({"had": skills}), read once."""
    from ..backends import tokens
    from ..skills.meta import had
    meta = registry.skills.get(META) if registry is not None else None
    spec = registry.get(call["name"]) if meta is not None else None
    if spec is None or not meta.comes_with_calls(spec.skill):
        return result
    cid = turn["conversation_id"]
    cache = turn["guides"]
    if "had" not in cache:
        cache["had"] = await store.read(lambda c: had(c, cid))
    if spec.skill in cache["had"]:
        return result
    cap = turn.get("max_output_tokens")
    room = int(cap) - tokens.estimate(shown + "\n\n", "tool") if cap else None

    async def quiet(note: str, **data) -> None:
        pass
    ctx = ToolContext(conversation_id=cid, turn_id=turn["id"], tool_call_id=call["id"],
                      store=store, config=cfg, emit=quiet, max_output_tokens=room)
    text = await meta.with_call(ctx, spec.skill)
    if text is None:
        return result
    cache["had"].add(spec.skill)
    return replace(result, display={**(result.display or {}),
                                    "guide": {"skill": spec.skill, "text": text}})


def received(result: ToolResult, turn, call: dict, guarded: bool,
             registry=None) -> ToolResult:
    """A result as the runner receives it, from its turn or a job: no known secret in
    it, its text or its row (errors.mask: a key, a vault password), then capped, its
    class written (display "class", guard/facts.py: who may see it), and, while the
    guard is on (`guarded`: Watch or On), labelled when someone else wrote it
    (guard/sources.py: display "outside"). With the guard off no result is labelled.
    `call["args"]`: its arguments as run_tool_calls parsed them."""
    masked = replace(result, content=mask(result.content), display=mask_all(result.display))
    result = _capped(masked, turn)
    if result is not masked and not result.is_error and _own(call["name"], registry):
        # an app tool keeps its own results in the room (skills/parts.py); a cut here is a
        # tool that lost the middle of what it read
        log.warning("an app tool's result was cut in its middle",
                    extra={"event": "tool.cut", "tool": call["name"],
                           "chars": len(masked.content)})
    cls = guard_facts.result_class(call["name"], result.display or {}, registry)
    if cls and not result.is_error:
        result = replace(result, display={**(result.display or {}), "class": cls})
    if not guarded:
        if "outside" in (result.display or {}):     # a skill's own flag (shellboxd's)
            result = replace(result, display={k: v for k, v in result.display.items()
                                              if k != "outside"})
        return result
    if (result.display or {}).get("raised"):
        return result
    label = sources.label(call["name"], call.get("args") or {}, result,
                          guard_facts.mcp_of(registry, call["name"]))
    if label is None:
        return result
    return replace(result, display={**(result.display or {}), "outside": label})


async def checked(result: ToolResult, turn, call: dict, store, cfg, app) -> ToolResult:
    """Bastet's page check on a received result (guard/page.py), while the guard is on
    (Watch or On); with it off the result as it is. In its turn or from a job (`app`:
    the running services, None in a bare runner: no judge, the patterns alone)."""
    gm = guard.mode(cfg, turn["conversation_id"])
    if gm == "off":
        return result
    return await guard_page.check(result, turn=turn, call=call, store=store, cfg=cfg,
                                  llm=getattr(app, "llm", None), mode=gm, app=app)


def marked(result: ToolResult, guarded: bool) -> str:
    """The result's text as it reads it (guard/mark.py shown)."""
    return mark.shown(result.content, result.display, guarded)


BACKSTOPPED = ("shell", "code")    # app skills whose output is a program's, cut here


def _own(name: str, registry) -> bool:
    """An app tool that keeps its results in the turn's output room itself: not the
    shell's or a coding agent's output, not an MCP server's."""
    return name.split("__")[0] not in BACKSTOPPED and guard_facts.mcp_of(registry, name) is None


def _capped(result: ToolResult, turn) -> ToolResult:
    """The backstop for tools that ignore ctx.max_output_tokens (MCP, shell): one result
    never takes more than the cap (tokens.result_cap). Its start and its end are kept,
    the cut line between them says how much is left out and how to get it."""
    cap = turn.get("max_output_tokens")
    if not cap or not result.content:
        return result
    from ..backends import tokens
    head, tail, shown, total = tokens.cut_middle(result.content, int(cap))
    if not tail:
        return result
    return replace(result, content=f"{head}\n\n[cut: {total - shown:,} of {total:,} tokens "
                                   f"left out here, between the start and the end. Page "
                                   f"through it, or read the part you need from its "
                                   f"file.]\n\n{tail}")


def _concurrent(calls, registry) -> bool:
    if len(calls) < 2 or registry is None:
        return False
    for call in calls:
        spec = registry.get(call["name"])
        if spec is None:
            continue                     # answered with an error, touches nothing
        if spec.mode == "blocking" and not spec.mutating:
            continue
        if spec.mode == "detach" and not spec.annotations.destructive:
            continue
        return False
    return True


BACKGROUND_AFTER = 5  # seconds a call it asked into the background runs before it
                      # detaches: a quick one, or one that fails at once, still answers
                      # directly. Nothing detaches unasked: a call runs in its turn to
                      # its end or its time.
TIME_UP = "Not run: the time for this turn is up."
# a call whose arguments hold a secret the app knows (runner: `held`), to a tool that does
# not take one: it never runs with the secret, nor with the mask in its place
HELD = ("Not run: its arguments hold a secret your vault keeps, which you read as ****. A "
        "call with one runs only on the vault's own tools; a form gets one through a "
        "vault: step.")
# a vault tool's secret written as the mask: how its own earlier calls read to the model
MASKED = ("Not run: {arg} is ****, which is how you read a secret the app knows, in your "
          "own earlier calls too. Write it as the site showed it. Once it reads **** on that "
          "page as well, it is out of your reach: make a new one on the site.")


def _masked(args: dict | None, names: tuple[str, ...]) -> str | None:
    """The first of `names` (the arguments a vault tool takes a secret in) that holds
    nothing but the mask."""
    return next((k for k in names if isinstance(v := (args or {}).get(k), str)
                 and v.strip() and not v.strip("* ")), None)


# Every path returns a result: an unanswered tool_call makes the conversation
# unusable on the next request.
async def _resolve(turn, call, store, cfg, registry, overrides, token, jobs):
    """-> (state, ToolResult, withheld_output), or None when the server is shutting
    down and the step has not started (it stays pending until its turn ends
    interrupted). Never raises. The steps, in order: stopped, replayed, frozen (the
    house refuses), offered, valid, Bastet, then the call itself."""
    if token.cancelled:
        return None if token.shutdown else ("cancelled", ToolResult(content="cancelled"),
                                            None)
    if (done := await _replayed(store, turn, call)) is not None:
        return done
    if (shut := await bastet_calls.frozen(store, cfg, call["name"])) is not None:
        return (*shut, None)
    spec = registry.get(call["name"])
    offered = await _offered(turn, spec, registry, store)
    if (no := _not_offered(offered, turn, call["name"], spec, registry, overrides,
                           cfg)) is not None:
        return no
    if call.get("held") is not None:          # a known secret was in what it wrote
        if not spec.secrets:
            return "error", ToolResult(content=HELD, is_error=True, display=dict(APP_SAID)), None
        call = {**call, "args": parsed(call["held"])}     # the vault takes it as written
    if (arg := _masked(call["args"], spec.secrets)) is not None:
        return "error", ToolResult(content=MASKED.format(arg=arg), is_error=True,
                                   display=dict(APP_SAID)), None
    args = _lenient(call["args"], spec.schema)
    if (wrong := _invalid(args, call["arguments"], spec, cfg)) is not None:
        # a tool sent by name: what it takes, in one line, with the error
        full = "" if spec.skill in CORE else f"\n{call['name']} takes {_takes(spec.schema)}."
        return "error", ToolResult(content=f"invalid arguments: {wrong}{full}"
                                           f"{_as_sent(spec, call)}", is_error=True,
                                   display=dict(APP_SAID)), None

    said: list[str] = []

    async def progress(note: str) -> None:
        said.append(note)
        await turns.tool_progress(store, turn["conversation_id"], call["id"], note)
    # Bastet (guard/calls.py), before the time check: its wait for the judge counts on
    # its clock
    gate = await bastet_calls.at_call(turn, call, spec, args, store=store, cfg=cfg,
                                      registry=registry, token=token, jobs=jobs,
                                      progress=progress)
    if said:                    # its "waiting for Bastet" is over: the row says no more
        await progress("")
    if gate.pending:
        return None
    if gate.refusal is not None:
        return (*gate.refusal, None)
    out = await _run_call(turn, call, spec, args, store, cfg, token, jobs)
    if out is None:
        await guard_passes.retell(store, gate.told)   # shutdown: its next result tells them
        return out
    state, result, withheld = out
    if stray := _stray(call["args"], spec.schema):
        result = replace(result, content=result.content + stray)
        out = state, result, withheld
    if state == "error" and not NOT_REFUSED & set(result.display or {}):
        out = state, replace(result, content=result.content + _as_sent(spec, call)), withheld
    if not gate.lines:
        return out
    # after the result, outside any <outside> wrapper and the cap (marked())
    state, result, withheld = out
    return state, replace(result, display={**(result.display or {}),
                                           "bastet": gate.lines}), withheld


# A refused call to a tool that changes something ends with the call as it was sent:
# short values as they are, long ones by their size. A retry the agent types anew keeps
# the fields the refusal was not about (#84: retries dropped `mode` and `path`).
SENT_SHORT = 60         # characters of a string shown as it is
SENT_MOST = 600         # characters of the call as shown; past it lists and objects are
                        # shown by their size
# a refusal the chokepoint writes before the call runs (arguments, a secret): the app's
# own words, never labelled outside text, whatever the tool reads (guard/sources.py label)
APP_SAID = {"app_said": True}
NOT_REFUSED = frozenset({"time_up", "raised", "expired"})    # display keys of a call
                                                             # stopped or crashed


def _as_sent(spec, call) -> str:
    """"\n\nThe call as sent: name(field=value, ...)." for a tool that changes something
    (spec.mutating) whose arguments were an object, else ""."""
    args = call.get("args")
    if not spec.mutating or not isinstance(args, dict):
        return ""
    for deep in (2, 0):
        shown = f"{call['name']}({_fields(args, deep)})"
        if len(shown) <= SENT_MOST:
            break
    return f"\n\nThe call as sent: {shown}."


def _fields(d: dict, deep: int) -> str:
    return ", ".join(f"{k}={_shown(v, deep)}" for k, v in d.items())


def _shown(v, deep: int) -> str:
    """One value as the call shows it: lists and objects field by field `deep` levels
    down, by their size below that."""
    if isinstance(v, str):
        return json.dumps(v, ensure_ascii=False) if len(v) <= SENT_SHORT \
            else f"<{len(v):,} characters>"
    if isinstance(v, dict):
        return "{" + _fields(v, deep - 1) + "}" if deep > 0 else \
            f"<an object with {_listed(list(v))}>" if v else "{}"
    if isinstance(v, list):
        return "[" + ", ".join(_shown(x, deep - 1) for x in v) + "]" if deep > 0 or not v \
            else f"<{len(v)} {'item' if len(v) == 1 else 'items'}>"
    return json.dumps(v)


def _listed(names: list[str]) -> str:
    return ", ".join(names[:-1]) + " and " + names[-1] if len(names) > 1 else names[0]


async def _replayed(store, turn, call):
    """Journal replay: the call id is deterministic, so a crash-repeated step reads its
    old result."""
    done = await turns.existing_tool_result(store, call["id"])
    if done is None:
        return None
    log.info("replayed from journal", extra={"event": "tool.replayed",
                                             "turn": turn["id"], "tool": call["name"]})
    # its display too: what came after its result (mark.shown) comes again
    return done["state"], ToolResult(content=done["content"], display=done["display"]), None


async def _offered(turn, spec, registry, store) -> frozenset[str]:
    """The tools this step has: the turn's, and those of `spec`'s skill when it is
    offered here now but was not at the turn's start (a feature switched on by an
    approval mid-turn): called by name at once, its parameters from skills__load. The
    tools array stays as the turn started (turns/prompt.py wire_tools)."""
    have = turn["offered"]
    if spec is None or spec.wire_name in have:
        return have
    from .loads import offered
    now = await offered(registry, store, turn["conversation_id"], turn["id"])
    return have | {s.wire_name for s in now.get(spec.skill, ())}


def _not_offered(offered, turn, name: str, spec, registry, overrides, cfg):
    """The refusal of a call to a tool this step does not have (`offered`, _offered):
    made up, not offered here, outside a read-only sub-agent's tools, of a skill that is
    down or off. None when it has it."""
    skill = name.split("__")[0]
    if spec is None:
        # a made-up tool of a real skill: name the ones it has
        real = sorted(t for t in offered if t.startswith(skill + "__"))
        return "error", ToolResult(content=(
            f"{NO_TOOL.format(name=name)} The {skill} skill has {', '.join(real)}. "
            f"skills__read_guide(name=\"{skill}\") shows how to use them."
            if real else NO_TOOL.format(name=name)), is_error=True), None
    if name not in offered:
        here = ", ".join(sorted(t for t in offered if t.startswith(skill + "__")))
        if turn.get("read_only") and not read_mode_has(spec):
            text = READ_ONLY_REFUSAL.format(skill=skill, reads=here or "none")
        else:
            text = (f"{name} is not in this conversation; its {skill} tools are: {here}."
                    if here else f"{name} is not in this conversation; it has no {skill} "
                                 f"tools.")
        return "gated", ToolResult(content=text, display={"gated": True, "tool": name}), None
    if why := registry.down(spec.skill):
        return "gated", ToolResult(content=cfg.substitute(down_sentence(spec.skill, why)),
                                   display={"gated": True, "tool": name}), None
    if not is_enabled(spec, overrides, cfg):
        whole = not any(is_enabled(s, overrides, cfg) for s in registry.tools.values()
                        if s.skill == spec.skill)
        return "gated", ToolResult(content=OFF.format(name=spec.skill if whole else name),
                                   display={"gated": True, "tool": name}), None
    return None


def _invalid(args: dict | None, arguments: str | None, spec, cfg) -> str | None:
    """What is wrong with the arguments for `spec`'s schema; None when they fit (after
    _lenient). `arguments`: as it sent them, read again only to say why they are not an
    object."""
    if args is None:
        try:
            json.loads(arguments or "{}")
        except json.JSONDecodeError as e:
            return str(e)
        return "arguments must be an object"
    props = spec.schema.get("properties", {})
    unknown = set(args) - set(props)
    missing = set(spec.schema.get("required", [])) - set(args)
    if unknown or missing:
        parts = []
        for m in sorted(missing):
            opts = (props.get(m) or {}).get("enum")
            desc = (props.get(m) or {}).get("description", "")
            hint = f" (one of {', '.join(map(str, opts))})" if opts else ""
            parts.append(f"missing {m}{hint}" + (f": {cfg.substitute(desc)}" if desc else ""))
        homes = _homes(props)
        housed: dict[str, list[str]] = {}       # where they go -> the names that go there
        for u in sorted(unknown):
            if u in homes:
                housed.setdefault(homes[u], []).append(u)
                continue
            near = _meant(u, sorted(missing), list(props))
            parts.append(f"{u} is not a parameter" + (f", did you mean {near}?" if near else ""))
        for where, names in housed.items():
            them = ", ".join(names[:-1]) + " and " + names[-1] if len(names) > 1 else names[0]
            parts.append(f"{them} {'go' if len(names) > 1 else 'goes'} inside {where}")
        return "; ".join(parts)
    return mistyped(args, spec.schema) or _marked(args) or _broken_json(args, spec.schema)


def _homes(props: dict) -> dict[str, str]:
    """Where a name that is no parameter goes, when it is a field inside one: the fields
    of the items of a list parameter ("each item of items") and of an object parameter
    ("values"), the first parameter that has it."""
    out: dict[str, str] = {}
    for name, prop in props.items():
        for shape in (prop, *(prop.get("anyOf") or ())):     # an MCP server's `X | None`
            items = shape.get("items") if isinstance(shape, dict) else None
            if isinstance(items, dict) and isinstance(items.get("properties"), dict):
                fields, where = items["properties"], f"each item of {name}"
            elif isinstance(shape, dict) and isinstance(shape.get("properties"), dict):
                fields, where = shape["properties"], name
            else:
                continue
            for field in fields:
                out.setdefault(field, where)
    return out


def _marked(args: dict) -> str | None:
    """An argument that ends in the app's own shortening mark (compact.short_arguments):
    the model copied an aged call as the context showed it, sometimes with an id no call
    has. The mark is never content."""
    if (hit := compact.marked(args)) is None:
        return None
    key, cid = hit
    return (f"{key} ends in the mark the app puts on an earlier call's long argument in your "
            f"context (call {cid}), and the app never shortens a call you send, so write {key} "
            f"out in full; past_conversations__read_tool_call(id=\"{cid}\") reads that earlier "
            f"call back when it exists")


def _broken_json(args: dict, schema: dict) -> str | None:
    """A list or object sent as a string that opens like JSON and is not JSON (_lenient
    reads the ones that are): a tool would take it as one plain string, so a broken list of
    items would run as one item with the whole text as its prompt."""
    props = schema.get("properties", {})
    for key, v in args.items():
        wanted = [k for k in _kinds(props.get(key) or {}) if k in _JSON]
        if not wanted or not isinstance(v, str) or v.strip()[:1] not in ("[", "{"):
            continue
        # of the lists and objects it takes, which one the bracket says it meant
        kind = wanted[0] if len(wanted) == 1 else (
            "array" if v.strip().startswith("[") else "object")
        what = "a list" if kind == "array" else "an object"
        deep = f"{key} is {what}, and the string sent for it nests too deep to read"
        try:
            json.loads(v)
        except RecursionError:
            return deep
        except ValueError as e:
            # Python stops on deep JSON only when the C stack runs out, so on a big stack it
            # reads to the end and names what is missing there: the depth is the fault
            return deep if _deeper(v, NESTS) else \
                f"{key} is {what}, and the string sent for it is not valid JSON: {e}"
    return None


NESTS = 1000            # a list or object sent as a string nested deeper is "too deep"


def _deeper(text: str, most: int) -> bool:
    """The brackets of `text`, outside its strings, nest deeper than `most`."""
    depth, quoted, escaped = 0, False, False
    for ch in text:
        if quoted:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                quoted = False
        elif ch == '"':
            quoted = True
        elif ch in "[{":
            depth += 1
            if depth > most:
                return True
        elif ch in "]}":
            depth -= 1
    return False


def _meant(name: str, missing: list[str], props: list[str]) -> str | None:
    """The parameter a wrong name most likely means: a missing one it abbreviates (cmd:
    command), else the closest name of all."""
    def abbreviates(full: str) -> bool:
        it = iter(full.lower())
        return name[:1].lower() == full[:1].lower() and all(c in it for c in name.lower())
    return next((m for m in missing if abbreviates(m)), None) or next(
        iter(difflib.get_close_matches(name, props, 1, 0.5)), None)


# some models send a list or an object as a JSON string
_JSON = {"array": list, "object": dict}


_KEEP = object()      # _as: the string stays the string it is


def _as(kind: str, t: str) -> Any:
    """A string read as the kind the schema names: "true"/"False" for a boolean, "10" for
    a number, a JSON list or object for a list or an object. _KEEP when it is not that."""
    if kind == "boolean" and t.lower() in ("true", "false"):
        return t.lower() == "true"
    if kind == "integer" and re.fullmatch(r"-?\d+", t):
        return int(t)
    if kind == "number" and re.fullmatch(r"-?\d+(\.\d+)?", t):
        return float(t) if "." in t else int(t)
    if kind in _JSON:
        try:
            read = json.loads(t)
        except (ValueError, RecursionError):
            # whole JSON with only closing brackets after its end: the value the model
            # meant, and _stray tells them what the app left off
            return next((got[0] for got in [_closed_twice(t, kind)] if got), _KEEP)
        if isinstance(read, _JSON[kind]):
            return read
    return _KEEP


def _lenient(args: dict | None, schema: dict) -> dict | None:
    """The arguments with a value written as a string read as its type where the schema
    asks for one: "true"/"False" for a boolean, "10" for a number, a JSON list or object
    for a list or an object. Anything else as it came, for _invalid to name. The guard and
    the tool both get this result, so what a step types stays visible to the guard."""
    if not isinstance(args, dict):
        return args
    props, out = schema.get("properties", {}), dict(args)
    for key, v in args.items():
        kinds = _kinds(props.get(key) or {})
        if not isinstance(v, str) or not kinds:
            continue
        t = v.strip()
        takes_a_string = "string" in kinds
        for kind in kinds:
            # a parameter that takes a string too: what it was sent is already a value it
            # takes, so only a list or an object written as one is re-read, never a bool
            # or a number the tool may want as the word it is
            if kind == "string" or (takes_a_string and kind not in _JSON):
                continue
            if (read := _as(kind, t)) is not _KEEP:
                out[key] = read
                break
    return out


def _closed_twice(text: str, kind: str | None) -> tuple[Any, str] | None:
    """A list or object sent as a string whose JSON is whole and then followed only by
    closing brackets, as a model writes `[{...}]}]` when it closes its call's own brackets
    again inside the string: (the value, those brackets); None for anything else, which
    _broken_json refuses."""
    if kind not in _JSON:
        return None
    t = text.strip()
    try:
        read, end = json.JSONDecoder().raw_decode(t)
    except (ValueError, RecursionError):
        return None
    rest = t[end:].strip()
    if not re.fullmatch(r"[\]}\s]+", rest) or not isinstance(read, _JSON[kind]):
        return None
    return read, re.sub(r"\s+", "", rest)


def _closed_in(text: str, prop: dict) -> tuple[Any, str] | None:
    """What a string is when the parameter takes it as a list or an object and it is that,
    closed twice: over every kind the parameter takes, so a parameter of several kinds
    keeps the reading a parameter of one kind has."""
    for kind in _kinds(prop):
        if (got := _closed_twice(text, kind)) is not None:
            return got
    return None


def _stray(args: Any, schema: dict) -> str:
    """The line a result ends with when _lenient read a list or object without the
    closing brackets sent after its end, "" when it did not."""
    if not isinstance(args, dict):
        return ""
    props = schema.get("properties", {})
    left = [f"{key} without the `{got[1]}` after its end"
            for key, v in args.items() if isinstance(v, str)
            and (got := _closed_in(v, props.get(key) or {})) is not None]
    return f"\n\n[The app read {' and '.join(left)}.]" if left else ""


def _takes(schema: dict) -> str:
    """A tool's parameters in one line: each name, its type, required ones marked."""
    props, required = schema.get("properties", {}), set(schema.get("required", []))
    return ", ".join(f"{k} ({_says(p)}" + (", required)" if k in required else ")")
                     for k, p in props.items()) or "no parameters"


def _says(prop: dict) -> str:
    """A parameter's type in words: `one of best, first, last`, `a list of strings`, a
    `string or a list`. An enum or a list is said as itself, whatever else the parameter
    takes; a parameter of several kinds names each of them."""
    parts = [*(prop.get("anyOf") or ()), prop]
    if opts := [o for p in parts for o in p.get("enum") or () if o is not None]:
        return "one of " + ", ".join(map(str, opts))
    branches = [*(prop.get("anyOf") or ())] or [prop]
    arrays = [b for b in branches if _kinds(b) == ["array"]]
    if [k for b in branches for k in _kinds(b)] == ["array"]:
        return "a list of " + _ITEMS.get(
            _kind(arrays[0].get("items") or {}) or "", "values")
    return _names(_kinds(prop))


# A parameter that names one kind only: lists and objects are left to the tools, several
# read a string as one (a comma list). A parameter that names several kinds is checked
# against each of them, so a value that is none of them is named instead of running as
# the string it was sent as.
_PLAIN = {"string", "integer", "number", "boolean"}
_WORD = {"string": "a string", "integer": "a whole number", "number": "a number",
         "boolean": "true or false", "array": "a list", "object": "an object"}
_ITEMS = {"string": "strings", "integer": "whole numbers", "number": "numbers",
          "boolean": "true or false values"}


def _names(kinds: list[str]) -> str:
    """What a parameter takes, in words: "a string", "a string or a list"."""
    words = [_WORD.get(k, "a value") for k in kinds] or ["a value"]
    return words[0] if len(words) == 1 else ", ".join(words[:-1]) + " or " + words[-1]


def _fits(kind: str, v: Any) -> bool:
    """Whether a value is of the type a parameter names. A bool is never an integer."""
    if kind == "string":
        return isinstance(v, str)
    if kind == "boolean":
        return isinstance(v, bool)
    if kind == "integer":
        return isinstance(v, int) and not isinstance(v, bool)
    if kind == "number":
        return isinstance(v, (int, float)) and not isinstance(v, bool)
    if kind == "array":
        return isinstance(v, list)
    if kind == "object":
        return isinstance(v, dict)
    return True


def _kinds(prop: dict) -> list[str]:
    """The JSON types a parameter takes, null left out: its `type`, or those of its
    anyOf (a parameter that takes a string or a list, an MCP server's `X | None`).

    A type LIST is read as the list it is, `{"type": ["string", "null"]}`, which an MCP
    server sends for an optional parameter: wrapping it as if it named one kind would
    answer `[["string", "null"]]` and every caller would raise on the unhashable list.

    Empty when its schema names none, or names one we cannot name: a `$ref` or a bare
    `{}` (an `Any`) inside an anyOf takes anything, and answering with the kinds the
    OTHER branches name would have a parameter that takes a string or a spec refuse a
    valid object with "spec is a string". Empty means leave it to the tool, which is
    what a parameter of several kinds where one is a ref did before: it named several
    kinds, so nothing was checked against it."""
    if prop.get("type"):
        branches = [{"type": k} for k in _as_list(prop["type"])]
    elif prop.get("anyOf"):
        branches = prop["anyOf"]
    else:
        return []
    if any(not b.get("type") for b in branches):
        return [] # a branch that is a ref or an Any takes anything
    kinds = [k for b in branches for k in _as_list(b["type"])]
    return [k for k in kinds if k and k != "null"]


def _as_list(v: Any) -> list:
    """A JSON Schema `type` is a string or, for an optional parameter an MCP server
    sends, a list of them. One place turns it into a list."""
    return v if isinstance(v, list) else [v]


def _kind(prop: dict) -> str | None:
    """A parameter's one JSON type: `type`, or the one not null of a type list or an
    anyOf (an MCP server's optional `str | None`); None when it is several."""
    kinds = _kinds(prop)
    return kinds[0] if len(kinds) == 1 else None


def mistyped(args: dict, schema: dict) -> str | None:
    """The arguments whose value is not of their schema's plain type or not in its
    enum ("find is a string", "what is one of view, locate"), or None. Nothing is
    converted. A null for a parameter that is not required is its default."""
    props, required = schema.get("properties", {}), set(schema.get("required", ()))
    wrong = []
    for key, v in args.items():
        prop, kinds = props.get(key) or {}, _kinds(props.get(key) or {})
        if not kinds or (v is None and key not in required):
            continue
        if len(kinds) == 1 and kinds[0] not in _PLAIN:
            continue                                  # a list or an object on its own
        if not any(_fits(k, v) for k in kinds):
            wrong.append(f"{key} is {_names(kinds)}")
        elif (opts := prop.get("enum")) and v not in opts:
            wrong.append(f"{key} is one of {', '.join(map(str, opts))}")
    return "; ".join(wrong) or None


def _takes_any(fn) -> bool:
    return any(p.kind is inspect.Parameter.VAR_KEYWORD
               for p in inspect.signature(fn).parameters.values())


async def _run_call(turn, call, spec, args, store, cfg, token, jobs):
    """The call itself, after every check: the turn's time, then the tool, in its turn
    or handed to a job."""
    cid, tid, name = turn["conversation_id"], turn["id"], call["name"]
    # the turn's time: nothing starts after it is up, and nothing runs past it
    left = turn["time_left"]() if turn.get("time_left") else None
    if left is not None and left <= 0:
        return "error", ToolResult(content=TIME_UP, is_error=True,
                                   display={"time_up": True}), None

    # a parameter named like a Python keyword is `in` on the wire and `in_` in the
    # coroutine (skills.derive_schema); the schema check above saw the
    # wire form, the call below gets the Python one. A tool that takes **args (MCP)
    # passes them on as they came.
    wire = args
    if not _takes_any(spec.fn):
        args = {k + "_" if keyword.iskeyword(k) else k: v for k, v in args.items()}

    async def emit(note: str, **data) -> None:
        await turns.tool_progress(store, cid, call["id"], note, **data)

    ctx = ToolContext(conversation_id=cid, turn_id=tid, tool_call_id=call["id"],
                      store=store, config=cfg, emit=emit,
                      max_output_tokens=turn.get("max_output_tokens"), time_left=left)

    asked = bool(spec.background and args.get(spec.background) is True)
    if not asked:
        ctx = replace(ctx, user_wrote=getattr(token, "user_wrote", None))
    # the result names the limit that stopped it and where it is set: a model's slow
    # answer must not read as a broken model
    if spec.timeout:
        timeout = float(spec.timeout)
        expired = f"{name} was stopped at its own time limit of {timeout:g} s."
    else:
        timeout = float(cfg.r("tool_timeout_seconds"))
        expired = (f"{name} was stopped at the tool time limit of {timeout:g} s "
                   f"(Settings, Advanced, Tool time limit).")
    if left is not None and left < timeout:
        timeout, expired = left, "Stopped: the time for this turn is up."
    handoff = spec.mode if jobs is not None else "blocking"
    await turns.tool_started(store, cid, call["id"])

    if handoff == "blocking":
        with metrics.TOOL_SECONDS.labels(name).time():
            return await _bounded(spec, ctx, args, timeout, token, name, expired)

    # a detach tool starts once, in the job nursery, so that a call it asked into the
    # background can be handed over without running its side effect twice; unasked, it
    # runs in its turn to its end or its time, and is stopped then
    handle = jobs.begin(spec, ctx, args, call, turn)
    with anyio.move_on_after(min(BACKGROUND_AFTER, timeout) if asked else timeout):
        await handle.done.wait()

    if not handle.done.is_set() and not asked:
        await jobs.stop_handle(handle)
        await handle.done.wait()
        return "error", ToolResult(content=expired, is_error=True,
                                   display={"expired": True}), None

    if handle.done.is_set():
        # no await between the done check and the claim
        if handle.owner is None:
            handle.owner = "turn"
        out = handle.result
        assert out is not None
        if handle.state == "cancelled" or token.cancelled:
            return "cancelled", ToolResult(content="cancelled"), out.content
        return ("error" if out.is_error else "ok"), out, None

    handle.owner = "job"
    job_id = await jobs.promote(handle)
    display = {"job_id": job_id, "tool": name, **(spec.detached_display or {})}
    placeholder = spec.detached or ("running in the background as job {job}. "
                                    "You'll get the result when it finishes.")
    return "detached", ToolResult(content=placeholder.format_map({**wire, "job": job_id[:8]}),
                                  display=display), None


async def _bounded(spec, ctx, args, limit, token, name, expired: str):
    """Run with a deadline; `expired` is the result when it passes. A Stop ends the
    step at once; a shutdown lets it finish (it is kept)."""
    from ..backends.llm import TOOL_CLOCKS
    stopped, out = False, None
    try:
        with anyio.move_on_after(limit) as scope:
            # a wait for a model inside the tool is not its time (backends/llm.credit)
            clocks = TOOL_CLOCKS.set((*TOOL_CLOCKS.get(), scope))
            try:
                stopped, out = await until_stop(lambda: spec.fn(ctx, **args), token,
                                                shutdown_stops=False)
            finally:
                TOOL_CLOCKS.reset(clocks)
        if stopped:
            return "cancelled", ToolResult(content="cancelled"), None
        if scope.cancelled_caught:
            return "error", ToolResult(content=expired, is_error=True,
                                       display={"expired": True}), None
    except Exception as e:
        log.warning("tool raised", exc_info=True,
                    extra={"event": "tool.raised", "tool": name,
                           "error": type(e).__name__})
        # the app's own crash: its text is the app's, never outside text (received)
        return "error", ToolResult(content=crashed(e), is_error=True,
                                   display={"raised": True}), None

    # a shutdown is not a Stop: work that finished is kept as it is
    if token.cancelled and not token.shutdown:
        return "cancelled", ToolResult(content="cancelled"), out.content

    return ("error" if out.is_error else "ok"), out, None
