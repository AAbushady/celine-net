"""The turn loop's ends: a step with words and a note goes on, a tool that fails
twice the same way is out, a step runs at most 12 calls, no tool goes out as an empty
stub, and Continue on a capped turn gets a fresh budget."""
from __future__ import annotations

import json

import pytest

from chat_fixtures import until, user_says

from celine.backends.base import Done, TextDelta, ToolCallDelta
from fake_backend import FakeBackend
from celine.boot import load
from celine.conversations import store as conversations, tree
from celine.core.bus import EventBus
from celine.skills import Registry, ToolResult, tool
from celine.skills.meta import Skills
from celine.turns import store as turns
from celine.core.cancel import Token
from celine.turns.runner import run_turn

pytestmark = pytest.mark.anyio


@pytest.fixture
def cfg():
    return load()


class Replies(FakeBackend):
    """Replies in order (the last one again when they run out); records the tools each
    request offered and the fields it added."""

    def __init__(self, replies):
        super().__init__()
        self.replies = replies
        self.offered: list[list[dict]] = []
        self.bodies: list[dict | None] = []

    async def stream(self, messages, tools, body=None):
        self.calls.append(messages)
        self.offered.append(list(tools or []))
        self.bodies.append(body)
        for ev in self.replies[min(len(self.calls), len(self.replies)) - 1]:
            yield ev


def _calls(*calls) -> list:
    out = [ToolCallDelta(index=i, id=f"c{i}", name=n, arguments=json.dumps(a))
           for i, (n, a) in enumerate(calls)]
    return out + [Done(reason="tool_calls")]


class Notebook:
    name = "notebook"
    description = "Her notes."

    @tool(read_only=False)
    async def write(self, ctx, path: str, text: str) -> ToolResult:
        """Write a note."""
        return ToolResult(f"wrote {path}")


class Web:
    name = "web"
    description = "Searches the web."

    @tool()
    async def search(self, ctx, query: str) -> ToolResult:
        """Search."""
        return ToolResult("Search failed: the search server did not answer.", is_error=True)


class Browser:
    name = "browser"
    description = "A browser."
    status = "down"
    error = "Not set up: see Settings, Tools."

    @tool()
    async def open(self, ctx, url: str) -> ToolResult:
        """Open a page."""
        return ToolResult("page")


def _registry(cfg, *skills) -> Registry:
    reg = Registry(cfg)
    for s in skills:
        reg.add(s)
    reg.add(Skills(reg, cfg))
    return reg


async def _run(store, cfg, reg, cid, backend) -> dict:
    await user_says(store, cid, "hello there")
    turn = await turns.claim(store, "w")
    await run_turn(turn, store, cfg, backend, EventBus(), Token(turn["id"]), reg)
    return turn


async def _results(store) -> list[tuple[str, str, str]]:
    return await store.read(lambda c: [tuple(r) for r in c.execute(
        "SELECT tc.name, tc.state, m.content FROM tool_calls tc JOIN messages m ON "
        "m.id = tc.result_message_id ORDER BY tc.rowid")])


async def test_words_beside_a_note_do_not_end_the_turn(store, cfg):
    """A model that narrates writes a lead-in beside the write: what it was about to do
    still runs."""
    reg = _registry(cfg, Notebook())
    cid = await conversations.create(store)
    b = Replies([[TextDelta("Writing the note, then telling Joe."), *_calls(
        ("notebook__write", {"path": "a.md", "text": "x"}))],
        [TextDelta("Told him."), Done(reason="stop")]])
    turn = await _run(store, cfg, reg, cid, b)
    assert len(b.calls) == 2
    state, texts = await store.read(lambda c: (
        c.execute("SELECT state FROM turns WHERE id=?", (turn["id"],)).fetchone()[0],
        [r[0] for r in c.execute("SELECT content FROM messages WHERE role='assistant' AND "
                                 "conversation_id=? ORDER BY created_at, rowid", (cid,))]))
    assert state == "done" and texts == ["Writing the note, then telling Joe.", "Told him."]


async def test_nothing_more_to_say_after_a_note_leaves_the_answer_standing(store, cfg):
    """An answer, a note beside it, then an empty reply: the turn is done and the message
    counts as answered."""
    reg = _registry(cfg, Notebook())
    cid = await conversations.create(store)
    b = Replies([[TextDelta("Sure, noted."), *_calls(
        ("notebook__write", {"path": "a.md", "text": "x"}))],
        [Done(reason="stop")]])
    turn = await _run(store, cfg, reg, cid, b)
    assert len(b.calls) == 2
    state, texts = await store.read(lambda c: (
        c.execute("SELECT state FROM turns WHERE id=?", (turn["id"],)).fetchone()[0],
        [r[0] for r in c.execute("SELECT content FROM messages WHERE role='assistant' AND "
                                 "conversation_id=? ORDER BY created_at, rowid", (cid,))]))
    assert state == "done" and texts == ["Sure, noted."], "the empty reply leaves no row"
    assert await store.read(lambda c: tree.unanswered(c, cid)) is None


async def test_an_empty_reply_with_nothing_said_before_it_still_fails(store, cfg):
    reg = _registry(cfg, Notebook())
    cid = await conversations.create(store)
    b = Replies([_calls(("notebook__write", {"path": "a.md", "text": "x"})),
                 [Done(reason="stop")]])
    turn = await _run(store, cfg, reg, cid, b)
    assert await store.read(lambda c: tuple(c.execute(
        "SELECT state, reason_code FROM turns WHERE id=?", (turn["id"],)).fetchone())) == \
        ("failed", "empty_reply")


async def test_a_tool_that_fails_the_same_way_stays_usable(store, cfg):
    reg = _registry(cfg, Web())
    cid = await conversations.create(store)
    b = Replies([_calls(("web__search", {"query": "cats"})),
                 _calls(("web__search", {"query": "dogs"})),
                 _calls(("web__search", {"query": "birds"})),
                 [TextDelta("I could not search."), Done(reason="stop")]])
    await _run(store, cfg, reg, cid, b)
    rows = await _results(store)
    assert len(rows) == 3
    assert not any(r[2].startswith("Not run") for r in rows)


async def test_a_step_runs_every_call(store, cfg):
    reg = _registry(cfg, Notebook())
    cid = await conversations.create(store)
    many = [("notebook__write", {"path": f"n{i}.md", "text": "x"}) for i in range(30)]
    b = Replies([_calls(*many), [TextDelta("ok"), Done(reason="stop")]])
    await _run(store, cfg, reg, cid, b)
    rows = await _results(store)
    assert [r[1] for r in rows] == ["ok"] * 30


async def test_a_down_skill_sends_no_tool_and_says_why(store, cfg):
    reg = _registry(cfg, Browser(), Notebook())
    cid = await conversations.create(store)
    b = Replies([_calls(("browser__open", {})), [TextDelta("ok"), Done(reason="stop")]])
    await _run(store, cfg, reg, cid, b)
    sent = [t["function"] for t in b.offered[0]]
    assert not [t for t in sent if t["name"].startswith("browser__")]
    assert all(t["parameters"].get("properties") for t in sent)
    rows = await _results(store)
    assert rows[0][2] == "browser is down: Not set up: see Settings, Tools. Work without it."
    tail = b.calls[0][-1]["content"]
    assert "browser is down: Not set up: see Settings, Tools. Work without it." in tail, \
        "said in the tail, the system prompt stays as it was"
    assert "browser is down" not in b.calls[0][0]["content"]


async def test_load_refuses_a_down_skill(store, cfg):
    from celine.skills import ToolContext
    reg = _registry(cfg, Browser())
    cid = await conversations.create(store)
    ctx = ToolContext(conversation_id=cid, turn_id="t", tool_call_id="x", store=store,
                      config=cfg, emit=None)
    out = await reg.skills["skills"].load(ctx, names=["browser"])
    assert out.is_error and out.content == (
        "browser is down: Not set up: see Settings, Tools. Its tools stay out.")


async def test_continue_on_a_capped_turn_gets_a_fresh_step_budget(store, cfg):
    cfg.settings.general.update({"max_tool_iterations": 2})
    reg = _registry(cfg, Notebook())
    cid = await conversations.create(store)
    # every reply writes a note without answering: the turn caps after two steps
    b = Replies([_calls(("notebook__write", {"path": "a.md", "text": "x"}))])
    turn = await _run(store, cfg, reg, cid, b)
    state = await store.read(lambda c: c.execute(
        "SELECT state FROM turns WHERE id=?", (turn["id"],)).fetchone()[0])
    assert state == "capped" and len(b.calls) == 3, "two steps, then the last one"
    assert [s for _, s, _ in await _results(store)] == ["ok", "ok", "interrupted"], \
        "the call made after the limit is kept, never run"
    await turns.continue_turn(store, cid, turn["id"], reg)
    again = await turns.claim(store, "w")
    assert again["cap_base"] == 3
    await run_turn(again, store, cfg, b, EventBus(), Token(again["id"]), reg)
    assert len(b.calls) == 6               # two more steps and a last one, not none


async def test_at_the_step_limit_her_last_step_says_where_the_work_stands(store, cfg):
    """The step after the limit has the app's line last, in that request only, with the
    same tools (the cached prefix holds) and tool_choice none, so its reply is words; her
    words end the turn done, the limit its reason_code, and the line is stored nowhere."""
    cfg.settings.general.update({"max_tool_iterations": 2})
    reg = _registry(cfg, Notebook())
    cid = await conversations.create(store)
    write = _calls(("notebook__write", {"path": "a.md", "text": "x"}))
    b = Replies([write, write,
                 [TextDelta("Wrote a.md twice; b.md is left."), Done(reason="stop")]])
    turn = await _run(store, cfg, reg, cid, b)
    line = b.calls[-1][-1]
    assert len(b.calls) == 3 and line["role"] == "user" and \
        "reached its limit of 2 steps" in line["content"]
    assert not any("limit of" in str(m.get("content")) for m in b.calls[1])
    assert b.offered[-1] == b.offered[0]
    assert b.bodies == [None, None, {"tool_choice": "none"}]
    state, code, reason, stored = await store.read(lambda c: (
        *c.execute("SELECT state, reason_code, reason FROM turns WHERE id=?",
                   (turn["id"],)).fetchone(),
        [r[0] for r in c.execute("SELECT content FROM messages WHERE conversation_id=?",
                                 (cid,))]))
    assert (state, code, reason) == ("done", "max_tool_iterations",
                                     "reached its limit of 2 steps")
    assert "Wrote a.md twice; b.md is left." in stored
    assert not any("limit of" in (s or "") for s in stored)
    assert [s for _, s, _ in await _results(store)] == ["ok", "ok"]


async def test_a_routines_own_tool_rounds_take_the_place_of_the_setting(store, cfg):
    """A run's turn gets its schedule's `tool_rounds` (schedules/runs.binding): more steps
    than Tool rounds per turn allows, and its limit line names them."""
    cfg.settings.general.update({"max_tool_iterations": 1})
    reg = _registry(cfg, Notebook())
    cid = await conversations.create(store)
    write = _calls(("notebook__write", {"path": "a.md", "text": "x"}))
    b = Replies([write, write, write, [TextDelta("Three writes."), Done(reason="stop")]])
    await user_says(store, cid, "hello there")
    turn = await turns.claim(store, "w")
    await run_turn(turn, store, cfg, b, EventBus(), Token(turn["id"]), reg, rounds=3)
    assert len(b.calls) == 4 and "reached its limit of 3 steps" in b.calls[-1][-1]["content"]
    assert [s for _, s, _ in await _results(store)] == ["ok", "ok", "ok"]


class Writes(FakeBackend):
    """A long note at every step, words once the app's line says it is the last."""

    async def stream(self, messages, tools, body=None):
        self.calls.append(messages)
        if "reached its limit" in str(messages[-1].get("content")):
            yield TextDelta("Wrote four parts; the fifth is left.")
            yield Done(reason="stop")
            return
        n = len(self.calls)
        for ev in _calls(("notebook__write", {"path": f"part{n}.md",
                                              "text": f"part {n} " + "word " * 5000})):
            yield ev


async def test_a_turn_that_fills_the_context_takes_its_last_step(store, cfg):
    """A routine's run of 87 steps grew to 147,000 tokens on a window of 120,000: nothing
    of one turn can be summarised while it goes on. Past 85 % of the window after the
    build, the turn takes its last step, the limit its reason_code."""
    reg = _registry(cfg, Notebook())
    cid = await conversations.create(store)
    b = Writes()
    b.context_window = 40_000
    turn = await _run(store, cfg, reg, cid, b)
    state, code, reason = await store.read(lambda c: tuple(c.execute(
        "SELECT state, reason_code, reason FROM turns WHERE id=?", (turn["id"],)).fetchone()))
    assert (state, code, reason) == ("done", "context_full",
                                     "reached its limit of 40,000 tokens of context")
    assert 2 < len(b.calls) < 20, "after a few steps, long before the step limit"
    assert "40,000 tokens of context" in b.calls[-1][-1]["content"]
    assert all(s == "ok" for _, s, _ in await _results(store))


async def test_a_summary_that_fails_mid_turn_ends_it_with_its_last_step(store, cfg,
                                                                       monkeypatch):
    """A routine of 91 steps failed with nothing when the summary of its older messages
    ran out of time, twice. While the request as it is and its last words fit the
    window, the turn takes its last step on it, nothing left out; when they do not, it
    fails with why."""
    from celine.turns import compact, context
    real = context.build

    async def build(*a, **kw):
        if kw.get("mode") == "turn":
            raise compact.SummaryFailed("the model did not finish its reply within 600 "
                                        "seconds.")
        return await real(*a, **kw)
    monkeypatch.setattr(context, "build", build)
    for fits, want in ((True, ("done", "context_full")), (False, ("failed", "summary_failed"))):
        monkeypatch.setattr(context, "fits_last_step", lambda *a, fits=fits: fits)
        cid = await conversations.create(store)
        b = Writes()
        b.context_window = 40_000
        turn = await _run(store, cfg, _registry(cfg, Notebook()), cid, b)
        state, code, reason = await store.read(lambda c: tuple(c.execute(
            "SELECT state, reason_code, reason FROM turns WHERE id=?",
            (turn["id"],)).fetchone()))
        assert (state, code) == want, reason
        if fits:
            assert "40,000 tokens of context" in b.calls[-1][-1]["content"]
        else:
            assert "could not be summarised" in reason


def test_a_last_step_fits_with_its_words_and_the_margin():
    from celine.turns import context
    b = FakeBackend()
    b.context_window = 100_000
    assert context.fits_last_step([{"role": "user", "content": "word " * 1000}], [], b)
    assert not context.fits_last_step([{"role": "user", "content": "word " * 90_000}], [], b)


async def test_an_empty_last_step_ends_the_turn_capped_with_no_empty_row(store, cfg):
    cfg.settings.general.update({"max_tool_iterations": 1})
    reg = _registry(cfg, Notebook())
    cid = await conversations.create(store)
    b = Replies([_calls(("notebook__write", {"path": "a.md", "text": "x"})),
                 [Done(reason="stop")]])
    turn = await _run(store, cfg, reg, cid, b)
    state, code, replies = await store.read(lambda c: (
        *c.execute("SELECT state, reason_code FROM turns WHERE id=?",
                   (turn["id"],)).fetchone(),
        c.execute("SELECT count(*) FROM messages WHERE role='assistant' AND "
                  "conversation_id=?", (cid,)).fetchone()[0]))
    assert (state, code, replies) == ("capped", "max_tool_iterations", 1)


async def test_tool_results_reach_the_agent_as_the_tool_made_them(store, cfg):
    cfg.agent.talk = "a chat.\n\n## how I sound\n\nshort and dry, a little formal\nmore\n"
    reg = _registry(cfg, Notebook())
    cid = await conversations.create(store)
    b = Replies([_calls(("notebook__write", {"path": "a.md", "text": "x"}),
                        ("notebook__write", {"path": "b.md", "text": "y"})),
                 [TextDelta("done"), Done(reason="stop")]])
    await _run(store, cfg, reg, cid, b)
    tools = [m for m in b.calls[1] if m["role"] == "tool"]
    assert [t["content"] for t in tools] == ["wrote a.md", "wrote b.md"]


async def test_a_stop_before_any_word_leaves_no_empty_reply(store, cfg):
    import anyio
    cid = await conversations.create(store)
    await user_says(store, cid, "hello there")
    turn = await turns.claim(store, "w")
    token = Token(turn["id"])
    slow = FakeBackend([TextDelta("late"), Done(reason="stop")], delay=3600)
    async with anyio.create_task_group() as tg:
        tg.start_soon(run_turn, turn, store, cfg, slow, EventBus(), token, None)
        await until(lambda: slow.calls)          # asked, no word yet
        token.cancel()
    state, replies, leaf, user = await store.read(lambda c: (
        c.execute("SELECT state FROM turns WHERE id=?", (turn["id"],)).fetchone()[0],
        c.execute("SELECT count(*) FROM messages WHERE role='assistant'").fetchone()[0],
        c.execute("SELECT active_leaf_id FROM conversations WHERE id=?", (cid,)).fetchone()[0],
        c.execute("SELECT id FROM messages WHERE role='user'").fetchone()[0]))
    assert (state, replies, leaf) == ("aborted", 0, user)


class Edits:
    name = "pages"
    description = "Pages."

    @tool(read_only=False)
    async def edit(self, ctx, path: str, edits: list[dict]) -> ToolResult:
        """Edit a page."""
        return ToolResult(f"{len(edits)} edits to {path}: {', '.join(e['op'] for e in edits)}")


async def test_a_list_sent_as_text_and_closed_twice_runs_and_its_result_says_what_was_left(
        store, cfg):
    """A model wrote edits as `[{...}]}]`, closing its call's own brackets again inside the
    string, and each such call was refused: a whole list followed only by closing brackets
    runs as the list, and its result says what the app left off. Other broken JSON is
    still refused."""
    reg = _registry(cfg, Edits())
    cid = await conversations.create(store)
    whole = '[{"op": "insert", "text": "a"}, {"op": "delete"}]'
    b = Replies([_calls(("pages__edit", {"path": "a.md", "edits": whole + "}]"})),
                 _calls(("pages__edit", {"path": "a.md", "edits": whole + " ] }"})),
                 _calls(("pages__edit", {"path": "a.md", "edits": whole + ', "x"]'})),
                 [TextDelta("done"), Done(reason="stop")]])
    await _run(store, cfg, reg, cid, b)
    rows = await store.read(lambda c: [tuple(r) for r in c.execute(
        "SELECT tc.state, m.content FROM tool_calls tc JOIN messages m ON "
        "m.id = tc.result_message_id ORDER BY tc.rowid")])
    assert rows[0] == ("ok", "2 edits to a.md: insert, delete\n\n"
                             "[The app read edits without the `}]` after its end.]")
    assert rows[1] == ("ok", "2 edits to a.md: insert, delete\n\n"
                             "[The app read edits without the `]}` after its end.]")
    assert rows[2][0] == "error" and \
        "edits is a list, and the string sent for it is not valid JSON: Extra data" in rows[2][1]
