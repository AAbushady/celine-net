"""Loads append (skills/meta.py, turns/prompt.py wire_tools): every tool offered here is
in the list, a core skill's with its parameters, every other by name with open
parameters; skills__load answers with the parameters and the skill's part of the prompt
as its result, and the system prompt and the tools never change for it."""
from __future__ import annotations

import json

import pytest

from notes_fixtures import notes_cfg
from test_turn_loop import Replies, _calls, _results, _run

from celine.backends.anthropic import AnthropicBackend
from celine.backends.base import Done, TextDelta
from celine.backends.ollama import OllamaBackend
from celine.backends.openai import build
from celine.boot import load
from celine.config import BackendConfig
from celine.conversations import store as conversations
from celine.skills import Guide, Registry, ToolContext, ToolResult, tool
from celine.conversations import view
from celine.skills.meta import Skills, had
from celine.turns import compactions, loads, prompt, tools

pytestmark = pytest.mark.anyio

RAN: list[dict] = []


def _mac():
    """A skill with large parameters, like an MCP server's: forty tools, and its own part
    of the prompt."""
    class Mac:
        name = "mac"
        description = "Her Mac."

        async def prompt_fragment(self, ctx) -> str:
            return "The Mac is in the living room."

    def make(i: int):
        async def run(self, ctx, command: str, cwd: str = "", timeout_ms: int = 0,
                      shell: str = "") -> ToolResult:
            RAN.append({"tool": i, "command": command})
            return ToolResult(f"ran {command}")
        run.__doc__ = f"Run thing number {i} on the Mac. " + "It explains a lot. " * 60
        return tool(read_only=False)(run)
    for i in range(40):
        setattr(Mac, f"tool{i:02d}", make(i))

    async def version(self, ctx) -> ToolResult:
        RAN.append({"tool": "version"})
        return ToolResult("26.7")
    version.__doc__ = "The macOS version. " + "It explains a lot. " * 60
    Mac.version = tool()(version)
    return Mac()


class Notebook:
    name = "notebook"
    description = "Her notes."

    @tool()
    async def read(self, ctx, path: str) -> ToolResult:
        """Read a note. It returns the note's text."""
        return ToolResult("note")


def _registry(cfg) -> Registry:
    reg = Registry(cfg)
    for s in (Notebook(), _mac()):
        reg.add(s)
    reg.add(Skills(reg, cfg))
    return reg


def _ctx(store, cfg, cid, room=None) -> ToolContext:
    return ToolContext(conversation_id=cid, turn_id="t", tool_call_id="x", store=store,
                       config=cfg, emit=None, max_output_tokens=room)


async def test_every_tool_is_sent_core_in_full_others_by_name(store, tmp_path):
    cfg = notes_cfg(tmp_path)
    reg = _registry(cfg)
    cid = await conversations.create(store)
    got = await loads.select(store, cfg, reg, cid, None)
    specs, _ = await prompt.tool_specs(reg, store, cid, got)
    wire = {t["function"]["name"]: t for t in prompt.wire_tools(specs, reg, {}, cfg)}
    assert wire["mac__tool07"]["function"] == {
        "name": "mac__tool07", "description": "Run thing number 7 on the Mac.",
        "parameters": {"type": "object"}}
    assert wire["notebook__read"] == reg.tools["notebook__read"].as_wire(), \
        "a core skill keeps its parameters"
    assert wire["mac__version"] == reg.tools["mac__version"].as_wire(), \
        "a tool without parameters goes out in full"
    index = reg.index(cfg, got)
    assert "- notebook [core]: Her notes." in index and "- mac: Her Mac." in index


async def test_a_load_appends_and_the_prefix_stays_byte_for_byte(store):
    cfg = load()
    RAN.clear()
    reg = _registry(cfg)
    cid = await conversations.create(store)
    b = Replies([_calls(("skills__load", {"names": ["mac__tool02"]})),
                 _calls(("mac__tool02", {"command": "sw_vers"})),
                 [TextDelta("done"), Done(reason="stop")]])
    await _run(store, cfg, reg, cid, b)
    rows = await _results(store)
    spec = reg.tools["mac__tool02"]
    assert rows[0][:2] == ("skills__load", "ok")
    assert rows[0][2] == ("mac__tool02, with its parameters:\n"
                          + json.dumps(spec.as_wire()["function"], ensure_ascii=False))
    assert rows[1][:2] == ("mac__tool02", "ok") and RAN == [{"tool": 2, "command": "sw_vers"}]
    systems = {json.dumps(c[0]) for c in b.calls}
    tools = {json.dumps(o) for o in b.offered}
    assert len(b.calls) == 3 and len(systems) == 1 and len(tools) == 1, \
        "system prompt and tools are the same bytes in every step"


async def test_a_call_by_name_is_checked_against_the_real_schema(store):
    cfg = load()
    RAN.clear()
    reg = _registry(cfg)
    cid = await conversations.create(store)
    b = Replies([_calls(("mac__tool02", {"cmd": "sw_vers"})),
                 _calls(("mac__tool02", {"command": "sw_vers"})),
                 [TextDelta("done"), Done(reason="stop")]])
    await _run(store, cfg, reg, cid, b)
    rows = await _results(store)
    assert rows[0][:2] == ("mac__tool02", "error")
    assert rows[0][2] == ("invalid arguments: missing command; cmd is not a parameter, did "
                          "you mean command?\nmac__tool02 takes command (a string, required), "
                          "cwd (a string), timeout_ms (a whole number), shell (a string)."
                          "\n\nThe call as sent: mac__tool02(cmd=\"sw_vers\")."), \
        "the name it meant and its parameters in one line, not its description"
    assert rows[1][:2] == ("mac__tool02", "ok") and RAN == [{"tool": 2, "command": "sw_vers"}]


def test_the_one_line_says_an_enum_by_its_values_and_a_list_by_its_items():
    from celine.turns.tools import _takes
    schema = {"type": "object", "required": ["order"], "properties": {
        "order": {"type": "string", "enum": ["best", "first", "last"]},
        "tags": {"type": "array", "items": {"type": "string"}},
        "days": {"anyOf": [{"type": "array", "items": {"type": "integer"}}, {"type": "null"}]},
        "mode": {"anyOf": [{"type": "string", "enum": ["fast", "slow"]}, {"type": "null"}]},
        "parts": {"type": "array", "items": {"type": "object"}},
        "limit": {"type": "integer"}}}
    assert _takes(schema) == ("order (one of best, first, last, required), "
                              "tags (a list of strings), days (a list of whole numbers), "
                              "mode (one of fast, slow), parts (a list of values), "
                              "limit (a whole number)")


async def test_a_skill_loads_with_its_part_and_note_and_a_big_one_by_name(store, tmp_path):
    cfg = notes_cfg(tmp_path)
    reg = _registry(cfg)
    cid = await conversations.create(store)
    (cfg.agent.notebook / "skills").mkdir(parents=True)
    (cfg.agent.notebook / "skills" / "mac.md").write_text("The Mac sleeps at night.")
    meta = reg.skills["skills"]
    out = await meta.load(_ctx(store, cfg, cid), names=["mac", "nope", "mac__x"])
    lines = out.content.split("\n\n")
    assert not out.is_error and lines[:3] == [
        "# mac", "The Mac is in the living room.",
        "Your notes about mac (from your notebook, skills/mac.md):"]
    assert json.dumps(reg.tools["mac__tool39"].as_wire()["function"]) in out.content
    assert "No skill called 'nope' here. The skills are: notebook, mac." in lines
    assert out.display == {"skills": ["mac"], "tools": []}

    out = await meta.load(_ctx(store, cfg, cid, room=500), names="mac")
    assert out.content.startswith("# mac\n\nThe Mac is in the living room.")
    assert out.content.endswith("more than one result holds (500): load the tools you "
                                "need by name, such as mac__tool00.")
    assert '"name": "mac__tool00"' not in out.content


async def test_a_load_counts_everything_it_holds_against_one_result(store, tmp_path):
    from celine.backends import tokens
    cfg = notes_cfg(tmp_path)
    reg = _registry(cfg)
    cid = await conversations.create(store)
    meta = reg.skills["skills"]
    one = tokens.estimate((await meta.load(_ctx(store, cfg, cid), names="mac__tool01"))
                          .content, "tool")
    room = one * 2 + 200          # two tools, and a line for each name after them
    out = await meta.load(_ctx(store, cfg, cid, room=room),
                          names=["mac__tool01", "mac__tool02", "mac__tool03", "mac"])
    assert out.display == {"skills": ["mac"], "tools": ["mac__tool01", "mac__tool02"]}
    assert "\n\nmac__tool03 did not fit in this result (about " in out.content
    assert f"left of {room:,}): load it on its own.\n\n# mac\n\n" in out.content
    assert out.content.endswith("more than one result holds "
                                f"({room:,}): load the tools you need by name, such as "
                                "mac__tool00."), "its part of the prompt, then by name"
    assert tokens.estimate(out.content, "tool") <= room
    assert "file" not in out.content


class Tv:
    """A skill with one small tool and a long guide."""
    name = "tv"
    description = "The TV."
    guide = Guide("tv", description="The TV.", body="Pause before you look away. " * 200)

    @tool()
    async def watch(self, ctx, id: str) -> ToolResult:
        """Watch a film by its id."""
        return ToolResult("watched")


async def test_a_skill_over_one_result_alone_leaves_out_its_notes_then_its_guide(store,
                                                                                tmp_path):
    """Bug 120: a skill named alone whose notes or guide do not fit one result still loads
    its tools' parameters: without the notes, then without the guide too, each named with
    the call that reads it. It is never told to load on its own what it loaded alone."""
    from celine.backends import tokens
    cfg = notes_cfg(tmp_path)
    reg = Registry(cfg)
    for s in (Notebook(), Tv()):
        reg.add(s)
    reg.add(Skills(reg, cfg))
    (cfg.agent.notebook / "skills").mkdir(parents=True)
    (cfg.agent.notebook / "skills" / "tv.md").write_text("A film I liked. " * 600)
    meta = reg.skills["skills"]
    cid = await conversations.create(store)
    params = json.dumps(reg.tools["tv__watch"].as_wire()["function"], ensure_ascii=False)

    async def load(room):
        out = await meta.load(_ctx(store, cfg, cid, room=room), names=["tv"])
        assert not out.is_error and out.display == {"skills": ["tv"], "tools": []}
        assert out.content.endswith(params) and "on its own" not in out.content
        assert room is None or tokens.estimate(out.content, "tool") <= room
        return out.content
    whole = await load(None)
    assert "Pause before you look away." in whole and "A film I liked." in whole

    noted = 'notebook__read(path="skills/tv.md") reads them.'
    out = await load(tokens.estimate(whole, "tool") - 100)
    assert "Pause before you look away." in out and "A film I liked." not in out
    assert "Your notes about tv (skills/tv.md, about " in out and noted in out

    out = await load(tokens.estimate("Pause before you look away. " * 200, "tool") // 2)
    assert "Pause before you look away." not in out and "A film I liked." not in out
    assert out.startswith("# tv\n\nIts guide (about ") and \
        'did not fit in this result: skills__read_guide(name="tv") reads it.' in out
    assert noted in out


def _guided(cfg) -> Registry:
    reg = _registry(cfg)
    reg.skills["mac"].guide = Guide("mac", description="Her Mac.",
                                    body="Wake the Mac before you type.")
    return reg


def _told(request: list[dict]) -> list[str]:
    return [m["content"] for m in request if m.get("role") == "tool"]


async def _had(store, cid) -> set[str]:
    return await store.read(lambda c: had(c, cid))


BROUGHT = ("26.7\n\n[loaded with this call]\n# mac\n\nWake the Mac before you type.\n\n"
           "The Mac is in the living room.\n\nThe parameters of its tools take about ")


async def test_the_first_call_by_name_brings_the_skill_once(store):
    cfg = load()
    reg = _guided(cfg)
    cid = await conversations.create(store)
    b = Replies([_calls(("mac__version", {}), ("mac__version", {})),
                 _calls(("mac__version", {})),
                 [TextDelta("done"), Done(reason="stop")]])
    await _run(store, cfg, reg, cid, b)
    first, together, later = _told(b.calls[2])
    assert first.startswith(BROUGHT)
    assert together == "26.7", "two calls of one batch: one load"
    assert later == "26.7", "once per skill in a conversation"
    assert [r[2] for r in await _results(store)] == ["26.7"] * 3, \
        "the stored result is the tool's; the load is the call's display"
    systems = {json.dumps(c[0]) for c in b.calls}
    assert len(systems) == 1, "nothing goes into the system prompt"
    assert await _had(store, cid) == {"mac"}

    done = await store.read(lambda c: [json.loads(r[0]) for r in c.execute(
        "SELECT data FROM events WHERE conversation_id=? AND type='tool.done' "
        "ORDER BY seq", (cid,))])
    assert done and all("guide" not in (d["display"] or {}) for d in done), \
        "the load stays off the client's event"
    snap = await view.snapshot(store, cid)
    assert not any("guide" in (c["display"] or {})
                   for calls in snap["tool_calls"].values() for c in calls)

    call = await store.read(lambda c: dict(c.execute(
        "SELECT id, name, message_id FROM tool_calls ORDER BY rowid").fetchone()))
    state, again, _ = await tools._replayed(store, {"id": "t"}, call)
    assert tools.marked(again, False).startswith(BROUGHT), "a replay keeps the load"

    sub = await conversations.create(store, "scout", agent_of=cid, agent_name="scout")
    assert await _had(store, sub) == set(), "a sub-agent's conversation has its own"


async def test_a_guide_aged_or_summarised_away_comes_again(store):
    cfg = load()
    reg = _guided(cfg)
    cid = await conversations.create(store)
    b = Replies([_calls(("mac__version", {})), [TextDelta("done"), Done(reason="stop")]])
    await _run(store, cfg, reg, cid, b)
    called = await store.read(lambda c: c.execute(
        "SELECT message_id FROM tool_calls ORDER BY rowid").fetchone()[0])
    assert await _had(store, cid) == {"mac"}
    await compactions.set_aged_through(store, cid, called, {})
    assert await _had(store, cid) == set(), "an aged result goes as a stub"

    b = Replies([_calls(("mac__version", {})), [TextDelta("done"), Done(reason="stop")]])
    await _run(store, cfg, reg, cid, b)
    assert _told(b.calls[1])[-1].startswith(BROUGHT), "it comes again"
    assert await _had(store, cid) == {"mac"}
    last = await store.read(lambda c: c.execute(
        "SELECT active_leaf_id FROM conversations WHERE id=?", (cid,)).fetchone()[0])
    await compactions.save(store, cid, {"through_message_id": last, "trigger": "manual",
                                        "covers_messages": 6, "text": "summary"})
    assert await _had(store, cid) == set(), "a summary covers it"


async def test_the_load_fits_in_the_room_the_result_left(store):
    from celine.backends import tokens
    cfg = load()
    reg = _guided(cfg)
    cid = await conversations.create(store)
    cap = 1000
    turn = {"id": "t", "conversation_id": cid, "max_output_tokens": cap, "guides": {}}
    call = {"id": "x", "name": "mac__version"}
    big = "y " * 3000
    while tokens.estimate(big, "tool") > cap - 20:
        big = big[:-200]
    out = await tools._with_guide(ToolResult(big), turn, call, store, cfg, reg, big)
    assert out.display is None and "mac" not in turn["guides"]["had"], \
        "no room left: it comes with a later call"
    out = await tools._with_guide(ToolResult("26.7"), turn, call, store, cfg, reg, "26.7")
    told = tools.marked(out, False)
    assert told.startswith(BROUGHT) and tokens.estimate(told, "tool") <= cap


async def test_a_loaded_or_read_skill_brings_nothing_with_its_call(store):
    cfg = load()
    reg = _guided(cfg)
    cid = await conversations.create(store)
    b = Replies([_calls(("skills__load", {"names": ["mac"]})),
                 _calls(("mac__version", {})),
                 [TextDelta("done"), Done(reason="stop")]])
    await _run(store, cfg, reg, cid, b)
    loaded, called = _told(b.calls[2])
    assert loaded.startswith("# mac\n\nWake the Mac before you type.\n\n"), \
        "a load brings the guide"
    assert called == "26.7"

    meta = reg.skills["skills"]
    other = await conversations.create(store)
    assert meta.comes_with_calls("mac")
    reg.skills["mac"].guide = None
    assert not meta.comes_with_calls("mac"), "a skill without a guide brings nothing"
    reg.skills["mac"].guide = Guide("mac", description="Her Mac.", body="Wake it.")
    reg.skills["notebook"].guide = Guide("notebook", description="Her notes.",
                                         body="Keep it tidy.")
    assert not meta.comes_with_calls("notebook"), \
        "a core skill's part is in the system prompt: its calls bring nothing"
    loaded = (await meta.load(_ctx(store, cfg, other), names=["notebook"])).content
    assert loaded.startswith("# notebook\n\nKeep it tidy."), "a load still gives its guide"
    b = Replies([_calls(("skills__read_guide", {"name": "mac"})),
                 _calls(("mac__version", {})),
                 [TextDelta("done"), Done(reason="stop")]])
    await _run(store, cfg, reg, other, b)
    assert _told(b.calls[2])[1] == "26.7", "a guide it read counts"


def test_the_name_form_goes_through_every_backend():
    entry = {"type": "function", "function": {
        "name": "mac__run", "description": "Run a command.",
        "parameters": {"type": "object"}}}
    bc = dict(base_url="http://x", model="m")
    openai = build(BackendConfig(id="x", kind="llama-server", label="x", raw={}, **bc))
    assert openai.request_body([], [entry])["tools"] == [entry]
    ollama = OllamaBackend(BackendConfig(id="o", kind="ollama", label="o", raw={}, **bc))
    assert ollama.request_body([], [entry])["tools"] == [entry]
    anthropic = AnthropicBackend(BackendConfig(
        id="a", kind="anthropic", label="a", params={"max_tokens": 10},
        raw={"provider_kind": "anthropic", "tools": True}, **bc))
    assert [{k: t[k] for k in ("name", "description", "input_schema")}
            for t in anthropic.request_body([], [entry])["tools"]] == [
        {"name": "mac__run", "description": "Run a command.",
         "input_schema": {"type": "object"}}]


def test_a_list_or_object_in_a_json_string_is_read_as_one_and_the_guard_sees_it():
    from celine.guard import facts
    from celine.skills.browser import steps_of
    from celine.turns.tools import _lenient
    schema = {"properties": {"steps": {"type": "array"}, "where": {"type": "object"},
                             "name": {"type": "string"}}}
    sent = '[{"do": "type", "target": "e11", "text": "hello"}]'
    args = _lenient({"steps": sent, "where": '{"a": 1}', "name": sent}, schema)
    assert args == {"steps": [{"do": "type", "target": "e11", "text": "hello"}],
                    "where": {"a": 1}, "name": sent}, "a string stays one"
    assert facts.typed(args["steps"]) == ["hello"]
    assert steps_of(args["steps"])[0]["do"] == "type"
    for kept in ("a, b", "[not json", '{"a": 1}', "[" * 100_000):
        assert _lenient({"steps": kept}, schema) == {"steps": kept}
    assert _lenient({"where": "[1]"}, schema) == {"where": "[1]"}


def test_a_list_sent_as_broken_json_is_refused_not_run_as_one_string():
    from celine.turns.tools import _broken_json
    schema = {"properties": {"items": {"type": "array"}, "where": {"type": "object"},
                             "name": {"type": "string"}}}
    # bug 72: a broken list of items ran as one item, its whole text the prompt
    said = _broken_json({"items": '[{"prompt": "a cat", "width": 1376'}, schema)
    assert said is not None and said.startswith("items is a list, and the string sent for "
                                                "it is not valid JSON: ")
    assert _broken_json({"where": "{not json"}, schema).startswith("where is an object")
    assert "nests too deep" in _broken_json({"items": "[" * 100_000}, schema)
    for fine in ({"items": "a cat, a dog"}, {"name": "[not json"}, {"items": '[{"prompt": "a"}]'},
                 {"items": [{"prompt": "a"}]}):
        assert _broken_json(fine, schema) is None, fine


def test_a_string_nested_too_deep_says_so_whatever_the_stack(monkeypatch):
    """On a big C stack Python reads deep JSON to its end and names what is missing there
    (CI): nested past NESTS, the depth is what is wrong; brackets in a string do not nest."""
    import json

    from celine.turns import tools

    def to_the_end(s, *a, **k):
        raise json.JSONDecodeError("Expecting value", s, len(s))
    monkeypatch.setattr(tools.json, "loads", to_the_end)
    schema = {"properties": {"items": {"type": "array"}}}
    assert "nests too deep" in tools._broken_json({"items": "[" * (tools.NESTS + 1)}, schema)
    for shallow in ("[" * tools.NESTS, '["' + "[" * 2000 + '"'):
        assert tools._broken_json({"items": shallow}, schema).startswith(
            "items is a list, and the string sent for it is not valid JSON: Expecting value")


def test_a_plain_value_in_a_string_is_read_as_its_type_and_a_wrong_name_gets_a_hint():
    from celine.turns.tools import _lenient, _meant
    schema = {"properties": {"unread": {"type": "boolean"}, "limit": {"type": "integer"},
                             "every": {"type": "number"}, "name": {"type": "string"}}}
    assert _lenient({"unread": "True", "limit": "10", "every": "1.5", "name": "true"}, schema) \
        == {"unread": True, "limit": 10, "every": 1.5, "name": "true"}, "a string stays one"
    assert _lenient({"unread": "yes", "limit": "ten"}, schema) == {"unread": "yes",
                                                                    "limit": "ten"}
    assert _meant("cmd", ["command", "terminal"], ["command", "terminal", "cwd"]) == "command"
    assert _meant("termnal", [], ["command", "terminal"]) == "terminal"
    assert _meant("zzz", [], ["command"]) is None


# a parameter that takes a string or a list: `path: str | list[str]`, as notebook__export
# and the shell's send, get_file and look all declare it
UNION = {"properties": {"path": {"anyOf": [{"type": "string"},
                                           {"type": "array", "items": {"type": "string"}}]},
                        "only": {"type": "array", "items": {"type": "string"}}}}


def test_a_parameter_of_several_types_ships_each_of_them():
    """The bug: a parameter of several types shipped no type at all, so the model wrote
    the list it meant as one sentence and the tool read it as one path."""
    from celine.skills import derive_schema
    from celine.skills.notebook import Notebook
    from celine.skills.shell import Shell

    def takes(a: str | list[str] | None = None):
        pass

    for name, spec in (("notebook__export", derive_schema(Notebook.export)),
                       ("shell__send", derive_schema(Shell.send)),
                       ("shell__look", derive_schema(Shell.look)),
                       ("shell__get_file", derive_schema(Shell.get_file))):
        p = spec["properties"].get("path") or spec["properties"].get("file")
        assert p["anyOf"] == [{"type": "string"},
                              {"type": "array", "items": {"type": "string"}}], name
        assert "type" not in p, "several kinds: there is no one type to name"
        assert p["description"], "and it still says in words what it takes"
    assert derive_schema(takes)["properties"]["a"]["anyOf"] == [
        {"type": "string"}, {"type": "array", "items": {"type": "string"}}, {"type": "null"}]
    assert derive_schema(Notebook.read)["properties"]["path"]["type"] == "string", \
        "a parameter of one kind is as it was"


def test_a_list_written_as_a_string_for_a_parameter_that_takes_both_is_read_as_a_list():
    from celine.turns.tools import _broken_json, _lenient, mistyped
    assert _lenient({"path": '["a.md", "b.md"]'}, UNION) == {"path": ["a.md", "b.md"]}
    for kept in ("a.md", "a.md, b.md", "true", "10", "[not json"):
        assert _lenient({"path": kept}, UNION) == {"path": kept}, kept
    assert _broken_json({"path": '["a.md", '}, UNION).startswith(
        "path is a list, and the string sent for it is not valid JSON")
    assert _broken_json({"path": "a.md"}, UNION) is None
    assert mistyped({"path": ["a.md"]}, UNION) is None
    assert mistyped({"path": "a.md"}, UNION) is None
    assert mistyped({"path": 192}, UNION) == "path is a string or a list"
    assert mistyped({"path": {"a": 1}}, UNION) == "path is a string or a list"
    assert mistyped({"only": "one path"}, UNION) is None, \
        "a parameter that names a list only is still the tool's to read"


def test_a_parameter_of_several_types_is_named_in_words():
    """A parameter of several kinds names each of them; one that names a list alone keeps
    saying what its items are, as the test above this one holds it to."""
    from celine.turns.tools import _takes
    assert _takes(UNION) == "path (a string or a list), only (a list of strings)"


def test_a_parameter_of_several_kinds_keeps_the_reading_of_a_broken_one():
    """dev grew a recovery for a list sent as text and closed twice (`[{"a": 1}]}]`),
    written for a parameter of one kind. A parameter of several kinds takes a list too, so
    it must get the same reading rather than a refusal: what it takes is several kinds,
    not none of them."""
    from celine.turns.tools import _lenient, _stray
    both = {"properties": {"steps": {"anyOf": [{"type": "string"},
                                               {"type": "array", "items": {"type": "object"}}]}}}
    sent = {"steps": '[{"do": "click"}]}]}'}
    assert _lenient(sent, both) == {"steps": [{"do": "click"}]}
    assert _stray(sent, both) == "\n\n[The app read steps without the `}]}` after its end.]"
    assert _stray({"steps": '[{"do": "click"}]'}, both) == "", "whole JSON says nothing extra"


def test_a_branch_that_names_no_type_takes_anything():
    """A `$ref` or a `{}` (an `Any`) inside an anyOf names no JSON type. Dropping such a
    branch would leave `["string"]` and have mistyped refuse a valid object with "spec is
    a string", so a parameter with one is left to the tool, as it was on dev."""
    from celine.turns.tools import _broken_json, _kinds, _lenient, _says, mistyped
    ref = {"anyOf": [{"type": "string"}, {"$ref": "#/$defs/Spec"}]}
    anyv = {"anyOf": [{"type": "string"}, {}]}
    assert _kinds(ref) == _kinds(anyv) == [], "a kind we cannot name is not a kind we can check"
    assert _says(ref) == "a value", "and it is said as what it is: anything"
    for prop in (ref, anyv):
        schema = {"properties": {"spec": prop}}
        for v in ({"a": 1}, [1, 2], "a string", 192):
            assert mistyped({"spec": v}, schema) is None, v
            assert _lenient({"spec": v}, schema) == {"spec": v}
        assert _broken_json({"spec": '[{"a": '}, schema) is None, \
            "a list it might take as the ref is the tool's to read"


def test_a_list_is_said_by_its_items_whatever_order_the_anyOf_is_in():
    """`str | None` and `None | str` are the same parameter: the array branch is the one
    that says what the items are, not whichever branch happens to come first."""
    from celine.turns.tools import _takes
    first = {"properties": {"tags": {"anyOf": [
        {"type": "array", "items": {"type": "string"}}, {"type": "null"}]}}}
    last = {"properties": {"tags": {"anyOf": [
        {"type": "null"}, {"type": "array", "items": {"type": "string"}}]}}}
    assert _takes(last) == _takes(first) == "tags (a list of strings)"
