"""A long result reads in parts or pages on, each part whole in the turn's output room.
The result backstop (turns/tools._capped) cut the middle out of skill guides, the bug
report list, the notebook list and its search, and long notebook reads and edits, with a
note to read a file there was none of. The backstop still cuts what the shell prints, and
a cut of an app tool's result is logged (tool.cut)."""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

import pytest

from parts_fixtures import ROOM, joined

from celine import attachments
from celine.boot import load
from celine.bugreports import store as reports
from celine.bugreports.skill import BugReport
from celine.conversations import store as conversations
from celine.core.statuses import MadeLife
from celine.skills import ToolContext, ToolResult, parts
from celine.skills import notebook as notebook_mod
from celine.skills.images import ImageGenerator
from celine.skills.notebook import Notebook
from celine.turns import tools as turn_tools

pytestmark = pytest.mark.anyio


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    monkeypatch.setattr(notebook_mod, "_now",
                        lambda: datetime(2026, 9, 24, 19, 52, tzinfo=timezone.utc))
    parts.forget()


@pytest.fixture
def cfg():
    c = load()
    c.timezone = "UTC"
    c.user = "Joe"
    return c


def _ctx(store, cfg, cid="c") -> ToolContext:
    return ToolContext(conversation_id=cid, turn_id="t", tool_call_id="x", store=store,
                       config=cfg, emit=None, max_output_tokens=ROOM)


def _whole(out: str) -> bool:
    """`out` passes the result backstop at ROOM as it is."""
    return turn_tools._capped(ToolResult(content=out), {"max_output_tokens": ROOM}).content \
        == out


async def test_the_bug_report_list_pages_on_a_whole_report_at_a_time(store, cfg):
    cid = await conversations.create(store, "a chat")

    def many(c):
        for k in range(120):
            reports.file(c, store, cid, f"problem number {k} with a long title " + "word " * 20,
                         "low", "what happened", "what was checked", "", "")
    await store.write(many)
    ctx = _ctx(store, cfg, cid)

    async def read(k):
        return (await BugReport(cfg).list(ctx, part=k)).content
    whole, n = await joined(read, 'bugreport__list(state="open"')
    assert n > 1
    assert [int(x) for x in re.findall(r"^#(\d+) open, low: ", whole, re.M)] == \
        list(range(120, 0, -1)), "every report, newest first, none split"


async def test_the_notebook_list_and_a_search_page_on(store, cfg):
    nb = Notebook(cfg)
    await nb.seed(store)
    ctx = _ctx(store, cfg)
    for k in range(150):
        await nb.write(ctx, f"people/p{k:03}.md", f"climbing with p{k}", f"p{k}, a friend " +
                       "who climbs " * 8)

    async def listed(k):
        return (await nb.list(ctx, part=k)).content
    whole, n = await joined(listed, "notebook__list(")
    assert n > 1 and all(f"people/p{k:03}.md (" in whole for k in range(150))

    async def folder(k):
        return (await nb.list(ctx, folder="people", part=k)).content
    people, n = await joined(folder, 'notebook__list(folder="people"')
    assert n > 1 and [ln[:len("people/p000.md")] for ln in people.splitlines()] == \
        [f"people/p{k:03}.md" for k in range(150)]

    body = "\n".join(f"## part {j}\nclimbing on day {j}, " + "a long climbing line " * 6
                     for j in range(40))
    for k in range(10):
        await nb.write(ctx, f"trips/t{k}.md", body, f"trip {k}")

    async def found(k):
        return (await nb.search(ctx, "climbing", part=k)).content
    whole, n = await joined(found, 'notebook__search(query="climbing", limit=10')
    assert n > 1 and len(re.findall(r"^trips/t\d\.md \(", whole, re.M)) == 10


async def test_a_notes_versions_list_in_parts_like_the_notebook_list(store, cfg, monkeypatch):
    """It paged by `before`, 50 at a time, where notebook__list reads in parts: one way
    for the skill's lists."""
    tick = iter(range(10 ** 6))
    monkeypatch.setattr(notebook_mod, "_now", lambda: datetime(
        2026, 9, 24, 19, 52, tzinfo=timezone.utc) + timedelta(minutes=next(tick)))
    nb = Notebook(cfg)
    await nb.seed(store)
    ctx = _ctx(store, cfg)
    await nb.write(ctx, "diary/v.md", "start", "v")
    for k in range(120):
        await nb.write(ctx, "diary/v.md", f"text {k}, " + "a changed line " * 5, "v",
                       mode="replace")
    every = await nb.list_versions(replace_ctx(ctx), "diary/v.md")
    assert every.display["parts"] == 1 and every.display["count"] > 50

    async def read(k):
        return (await nb.list_versions(ctx, "diary/v.md", part=k)).content
    whole, n = await joined(read, 'notebook__list_versions(path="diary/v.md"')
    assert n > 1 and len(re.findall(r"^version \d+, from ", whole, re.M)) == \
        every.display["count"]
    assert (await read(n)).endswith(": notebook__read shows it."), "its after line, once"


def replace_ctx(ctx: ToolContext) -> ToolContext:
    """`ctx` with no output room: a list comes whole."""
    from dataclasses import replace
    return replace(ctx, max_output_tokens=None)


async def test_a_long_read_leaves_room_for_its_feelings_and_an_edit_for_its_head(store, cfg):
    """A read's head line of kept feelings pushed it past the room; an edit showed every
    changed line however many."""
    nb = Notebook(cfg)
    await nb.seed(store)
    ctx = _ctx(store, cfg)
    body = "\n".join(f"## section {j}\n" + "\n".join(
        f"line {i} of section {j}, with words enough to count" for i in range(20))
        for j in range(12))
    await nb.write(ctx, "diary/long.md", body, "long", felt="a feeling as long as it may be "
                   "and then some words more to fill it")
    out = (await nb.read(ctx, "diary/long.md")).content
    assert out.startswith("(What you felt as you wrote its sections: ")
    assert _whole(out)
    assert re.search(r"\[lines 1 to \d+ of \d+; the whole note: about [\d,]+ tokens as "
                     r"loaded\. Next part: notebook__read\(path=\"diary/long\.md\", "
                     r"from_line=\d+\)\]$", out), out[-300:]

    added = "\n".join(f"added line {i}, with words enough to count" for i in range(400))
    out = (await nb.edit(ctx, "diary/long.md", [{"op": "append", "text": added}])).content
    assert out.startswith("Saved diary/long.md. 1 change, ") and _whole(out)
    total = int(re.search(r"1 change, (\d+) lines now", out)[1])
    m = re.search(r"\[the changed part runs on past line (\d+): notebook__read\(path="
                  r"\"diary/long\.md\", from_line=(\d+)\) shows the rest\]$", out)
    assert m and int(m[2]) == int(m[1]) + 1 and 254 < int(m[1]) < total, out[-300:]
    assert f"\n{m[1]}:" in out, "the last line it shows is the one it names"


async def test_the_image_list_reaches_every_image_in_parts(cfg, monkeypatch):
    """It listed the newest 30 and said the rest were not listed."""
    rows = [{"id": f"{k:08x}" + "0" * 24, "created_at": "2026-11-20T10:00:00+00:00",
             "conversation_id": "c", "sha256": f"{k:064x}", "life": MadeLife.KEPT,
             "role": "assistant", "filename": f"{k}.png",
             "made": {"preset": "flux", "seed": k, "attachment": {"width": 832, "height": 1216},
                      "prompt": f"picture {k}, " + "a long prompt with many words " * 6}}
            for k in range(60)]

    async def images(store, conversation_id=None, kept=False):
        return rows
    monkeypatch.setattr(attachments, "images", images)
    ctx = _ctx(None, cfg)

    async def read(k):
        return (await ImageGenerator(cfg).list_images(ctx, scope="kept", part=k)).content
    whole, n = await joined(read, 'image_generator__list_images(scope="kept"')
    assert n > 1 and [b.split()[0] for b in whole.split("\n\n")] == [r["id"][:8] for r in rows]


def test_a_cut_of_an_app_tools_result_is_logged_and_the_shells_is_not(monkeypatch):
    cuts: list[str] = []
    monkeypatch.setattr(turn_tools.log, "warning",
                        lambda msg, extra=None, **_: cuts.append(extra["tool"]))
    long = ToolResult(content="\n".join(f"line {i} " + "x" * 60 for i in range(2000)))
    turn = {"max_output_tokens": ROOM}
    out = turn_tools.received(long, turn, {"name": "notebook__read", "args": {}}, False)
    assert "[cut: " in out.content
    turn_tools.received(long, turn, {"name": "shell__run", "args": {}}, False)
    assert cuts == ["notebook__read"], "the shell's output is the backstop's to cut"
