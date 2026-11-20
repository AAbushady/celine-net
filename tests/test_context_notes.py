"""A turn that fills the context: its oldest notebook results go as stubs too, never at a
turn's start and never its newest results, the stored rows untouched; a note whose newest
read went so is edited or replaced only after it is read again (turns/context.py
_age_notes and unseen, skills/notebook.py)."""
from __future__ import annotations

import json

from chat_fixtures import user_says
from compaction_fixtures import Model

import pytest

from celine.boot import load
from celine.conversations import store as conversations, tree
from celine.skills import ToolContext, ToolResult
from celine.skills.notebook import Notebook
from celine.turns import compact, context, store as turns

pytestmark = pytest.mark.anyio


@pytest.fixture
def cfg():
    return load()

WINDOW = 20_000
LINE = "the harbour master logs the tide at six, the ferry waits for the pilot boat\n"


async def _reads(store, cid: str, paths: list[str], lines: int = 70) -> None:
    """A turn at work: the prompt, then one reply per note it read, each with its result."""
    await user_says(store, cid, "merge the harbour notes")
    turn = await turns.claim(store, "w")
    tid, parent = turn["id"], turn["root_message_id"]
    for i, path in enumerate(paths):
        mid = await tree.start_assistant_message(store, cid, parent, tid)
        await tree.finish_assistant_message(store, cid, mid, "")
        call = {"id": f"{tid}:{i}", "name": "notebook__read", "mutating": False,
                "arguments": json.dumps({"path": path}), "mode": "blocking"}
        await turns.record_tool_calls(store, cid, mid, [call])
        await turns.finish_tool_call(store, cid, mid, call["id"], "notebook__read",
                                     ToolResult(content=f"{path}\n" + LINE * lines), "ok", None)
        parent = await tree.active_leaf(store, cid)


def _results(messages: list[dict]) -> list[str]:
    return [m["content"] for m in messages if m["role"] == "tool"]


async def test_a_full_turn_shortens_its_oldest_note_reads_and_only_then(store, cfg):
    cid = await conversations.create(store)
    paths = [f"harbour/n{i}.md" for i in range(16)] + ["harbour/n0.md"]
    await _reads(store, cid, paths)
    b = Model(window=WINDOW)

    start = await context.build(store, cfg, b, cid, system="sys", tools=[])
    assert not any(t.startswith(compact.STUB_HEAD) for t in _results(start.messages)), \
        "a turn's start never shortens a note read"
    assert start.estimate > context.POLICY.turn_at * WINDOW, "the reads fill the context"

    built = await context.build(store, cfg, b, cid, system="sys", tools=[], mode="turn")
    texts = _results(built.messages)
    stubbed = [t.startswith(compact.STUB_HEAD) for t in texts]
    n = sum(stubbed)
    assert stubbed == [True] * n + [False] * (len(texts) - n), "the oldest first"
    assert 0 < n < len(texts) - 2, "as few as make room, never the newest two"
    assert built.estimate <= context.POLICY.turn_at * WINDOW, "the turn goes on"
    assert all(t.endswith(compact.NOTE_GONE) for t, s in zip(texts, stubbed) if s)
    assert any("shortened" in a and "notebook" in a for a in built.actions), built.actions

    gone = {f"harbour/n{i}.md" for i in range(1, n)}
    assert context.unseen(cid) == gone, "n0 was read again after: its text is in view"
    rows = await store.read(lambda c: [r[0] for r in c.execute(
        "SELECT content FROM messages WHERE role='tool' ORDER BY created_at")])
    assert len(rows) == len(paths) and all(r.count(LINE) == 70 for r in rows), \
        "the stored rows stay whole"

    again = await context.build(store, cfg, b, cid, system="sys", tools=[], mode="turn")
    assert json.dumps(again.messages) == json.dumps(built.messages), "the same request again"
    await context.build(store, cfg, b, cid, system="sys", tools=[])
    assert context.unseen(cid) == frozenset(), "a new turn starts with every read whole"


async def test_a_note_whose_read_was_shortened_changes_only_after_it_is_read_again(
        store, cfg):
    cid = await conversations.create(store)
    nb = Notebook(cfg)
    ctx = ToolContext(cid, "t", "x", store, cfg, None)  # type: ignore[arg-type]
    path = "harbour/n1.md"
    await nb.write(ctx, path, "# tides\nhigh at six\nlow at noon", "the tides")
    await _reads(store, cid, [f"harbour/n{i}.md" for i in range(16)])
    await context.build(store, cfg, Model(window=WINDOW), cid, system="sys", tools=[],
                        mode="turn")
    assert path in context.unseen(cid)

    refused = await nb.edit(ctx, path, [{"op": "delete", "start": "3:zz"}], "the tides")
    assert refused.is_error and refused.content == (
        "Nothing changed in harbour/n1.md: your read of it was shortened to make room in "
        "this turn. notebook__read shows it again; change it after that.")
    assert (await nb.write(ctx, path, "gone", "the tides", mode="replace")).is_error
    assert "high at six" in (cfg.agent.notebook / path).read_text(), "the note as it was"

    added = await nb.edit(ctx, path, [{"op": "append", "text": "slack at three"}])
    assert not added.is_error, "adding at its end needs none of its text"
    assert not (await nb.write(ctx, path, "calm by night", "the tides", mode="append")).is_error

    assert not (await nb.read(ctx, path)).is_error
    assert path not in context.unseen(cid)
    out = await nb.write(ctx, path, "# tides\nhigh at seven", "the tides", mode="replace")
    assert not out.is_error, out.content
