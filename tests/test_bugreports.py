"""The agent's bug reports (bugreports/): it files one with bugreport__file and it opens its own
Intercom thread to the user at once, from the conversation that filed it; they close it
on the thread (what waits in it is read), Events lists it under Bugs (not twice under
Messages), and any thread continues in a new chat with it."""
from __future__ import annotations

import httpx
import pytest
from fastapi import FastAPI

from celine import events
from celine.bugreports import api, store as reports
from celine.bugreports.skill import BugReport
from celine.boot import load
from celine.conversations import store as conversations
from celine.core.services import Services
from celine.errors import install_error_handler
from celine.intercom import Intercom, api as intercom_api, store as rows
from celine.skills import ToolContext

pytestmark = pytest.mark.anyio


@pytest.fixture
def cfg():
    c = load()
    c.timezone = "UTC"
    c.user = "Joe"
    return c


async def _file(store, cfg, cid, **kw) -> object:
    async def emit(*_a, **_k):
        return None
    ctx = ToolContext(conversation_id=cid, turn_id="", tool_call_id="", store=store,
                      config=cfg, emit=emit, max_output_tokens=8000)
    args = {"title": "read cuts results", "severity": "high",
            "what": "past_conversations__read cut a 9k result.",
            "checked": "read it again: cut at 4k", **kw}
    return await BugReport(cfg).file(ctx, **args)


def _app(store, cfg) -> FastAPI:
    app = FastAPI()
    install_error_handler(app)
    app.state.services = Services(cfg=cfg, store=store, intercom=Intercom(store))
    for r in (api.router, events.router, intercom_api.router):
        app.include_router(r)
    return app


def _http(app) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t")


async def test_a_report_is_a_thread_he_closes_and_events_lists_it_once(store, cfg):
    cid = await conversations.create(store, "a chat")
    out = await _file(store, cfg, cid, where="self-review", wish="keep the whole result")
    assert not out.is_error and out.content.startswith(
        "Filed bug report #1 (high): read cuts results. It went to Joe as message #1.")
    out = await _file(store, cfg, cid, title="  tabs   cap  ", severity="low", what="x")
    assert "Your other open reports: #1 read cuts results." in out.content
    bad = await _file(store, cfg, cid, what=" ")
    assert bad.is_error, "a report needs what happened"

    first = await store.read(lambda c: rows.thread(c, 1))
    assert [(m["from"], m["to"], m["subject"], m["text"]) for m in first] == [
        (f"agent:{cid}", "user", "Bug #1: read cuts results",
         "High: past_conversations__read cut a 9k result.\n\nChecked: read it again: cut at 4k"
         "\n\nWhere: self-review\n\nWish: keep the whole result")]
    waiting = await store.read(lambda c: rows.threads(c, "user", unread=True, received=True))
    assert sorted(t["thread"] for t in waiting) == [1, 2], "each report waits for them"

    async with _http(_app(store, cfg)) as h:
        got = (await h.get("/api/bugreports", params={"state": "open"})).json()["reports"]
        assert [(r["id"], r["title"], r["where"], r["thread"]) for r in got] == [
            (2, "tabs cap", "", 2), (1, "read cuts results", "self-review", 1)]
        async def of(thread):
            return (await h.get("/api/bugreports", params={"thread": thread})).json()["reports"]
        assert [(r["id"], r["state"]) for r in await of(1)] == [(1, "open")]
        assert [r["id"] for r in await of(2)] == [2]
        assert await of(99) == [], "a thread that is no report"
        closed = (await h.post("/api/bugreports/1/close")).json()
        assert closed["state"] == "closed" and closed["closed_at"]
        got = (await h.get("/api/intercom", params={"thread": 1})).json()
        assert got["messages"][0]["unread"] is False, "closing reads its thread"
        assert got["archived"], "a closed report is done: its thread goes to the Archive"
        listed = (await h.get("/api/intercom/threads", params={"with": "all"})).json()
        assert [t["thread"] for g in listed["groups"] for t in g["items"]] == [2]
        assert (await h.post("/api/bugreports/9/close")).status_code == 404
        assert (await h.get("/api/bugreports", params={"state": "x"})).status_code == 400
        ev = (await h.get("/api/events", params={"kind": "bugreport"})).json()
        assert [(e["title"], e["outcome"], e["links"]["open"]) for e in ev["events"]] == [
            ("tabs cap", "Open, low", "/intercom/2"), ("read cuts results", "Closed", "/intercom/1")]
        assert {"id": "bugreport", "label": "Bugs"} in ev["kinds"]
        msgs = (await h.get("/api/events", params={"kind": "message"})).json()["events"]
        assert msgs == [], "a report is under Bugs, not again under Messages"
        await Intercom(store).send(f"agent:{cid}", "user", "one more thing", reply_to=1)
        assert not (await h.get("/api/intercom", params={"thread": 1})).json()["archived"], \
            "something newer brings it back"


async def test_continue_in_a_chat_moves_the_thread_into_a_new_chat_with_the_agent(
        store, cfg, monkeypatch):
    """The thread stayed in the lists beside the chat that carried it."""
    monkeypatch.setitem(rows.NAMES, "agent", "Celine")
    cid = await conversations.create(store, "a chat")
    await _file(store, cfg, cid)
    ic = Intercom(store)
    await ic.send("user", "", "which chat was it?", reply_to=1)
    app = _app(store, cfg)
    async with _http(app) as h:
        assert (await h.post("/api/intercom/threads/99/conversations")).status_code == 404
        r = await h.post("/api/intercom/threads/1/conversations")
        assert r.status_code == 200, r.text
        moved = (await h.get("/api/intercom", params={"thread": 1})).json()["archived"]
    assert moved, "archived until something newer lands in it"
    new = r.json()["conversation_id"]
    assert new != cid
    conv, held, turns = await store.read(lambda c: (
        c.execute("SELECT kind, title FROM conversations WHERE id = ?", (new,)).fetchone(),
        [r[0] for r in c.execute("SELECT content FROM messages WHERE conversation_id = ?",
                                 (new,))],
        c.execute("SELECT count(*) FROM turns WHERE conversation_id = ?", (new,)).fetchone()[0]))
    assert tuple(conv) == ("chat", "Bug #1: read cuts results")
    assert held == [
        "Joe continued Intercom thread #1 in this chat. The thread:\n\n"
        f'[From {rows.NAMES["agent"]} (#1, "Bug #1: read cuts results")]\n'
        "High: past_conversations__read cut a 9k result.\n\nChecked: read it again: cut at 4k\n\n"
        '[From Joe (#2, re #1, "Bug #1: read cuts results")]\nwhich chat was it?']
    assert turns == 0, "it lands without waking it; their first line does"
    notice = await store.read(lambda c: rows.view(c, c.execute(
        "SELECT max(id) FROM intercom").fetchone()[0], new))
    assert (notice["from"], notice["kind"], notice["wake"]) == ("system:app", "notice", False), \
        "the transcript waits for no answer to it"
    assert await store.read(lambda c: rows.threads(c, "user", unread=True,
                                                   received=True)) == [], "read"


async def test_a_report_outlives_the_chat_that_filed_it_purged_from_the_trash(store, cfg):
    cid = await conversations.create(store, "a chat")
    await _file(store, cfg, cid)
    await store.write(lambda c: c.execute(
        "UPDATE conversations SET trashed_at = 'x' WHERE id = ?", (cid,)))
    assert await store.write(lambda c: conversations.purge_sync(c, store, cid)) == [cid]
    r = await store.read(lambda c: reports.get(c, 1))
    assert (r["title"], r["conversation_id"], r["thread"]) == ("read cuts results", None, None)


async def test_a_field_over_its_limit_is_refused_and_names_it_never_cut(store, cfg):
    cid = await conversations.create(store, "x")
    r = await _file(store, cfg, cid, title="t" * 161)
    assert r.is_error and "at most 160 characters" in r.content
    r = await _file(store, cfg, cid, title="t" * 150)
    assert not r.is_error, "her titles ran to 150 and were refused at 120"
    r = await _file(store, cfg, cid, wish="w" * 4001)
    assert r.is_error and "at most 4,000 characters" in r.content
    r = await _file(store, cfg, cid, what="w" * 4000)
    assert not r.is_error


async def test_a_report_like_an_open_one_or_naming_it_is_refused_with_its_thread(store, cfg):
    """#38 and #39 were the same bug filed a minute apart, and corrections of the agent's open
    reports came as new reports; both go to the open report's thread instead."""
    cid = await conversations.create(store, "a chat")
    first = ('Tool time limit (180s) is the wall that kills one models__ask probe; "timed out '
             'after 180s" reads like a broken model')
    again = ("models__ask failed at the 180s tool time limit; error text does not name the "
             "limit, so it reads like a dead model")
    assert not (await _file(store, cfg, cid, title=first)).is_error
    same = await _file(store, cfg, cid, title=again)
    assert same.is_error and same.content.splitlines() == [
        "Nothing filed: it adds to your open report:",
        f"#1 {first} (its thread: message #1)",
        "Add to one with intercom__send(reply_to=<its message>, text=...), or file this as "
        "its own problem with anyway=true."]
    named = await _file(store, cfg, cid, title="Correction to my bug #1: the wall is 300 s")
    assert named.is_error and f"#1 {first}" in named.content
    other = await _file(store, cfg, cid, title="Civitai search cannot be scoped to a video preset")
    assert not other.is_error, "a different problem files"
    forced = await _file(store, cfg, cid, title=again, anyway=True)
    assert forced.content.startswith("Filed bug report #3"), "anyway files it"
    unchecked = await _file(store, cfg, cid, title="tabs cap", checked=" ")
    assert unchecked.is_error and "checked says what you ran or read" in unchecked.content
    await store.write(lambda c: [reports.close(c, store, n) for n in (1, 3)])
    assert not (await _file(store, cfg, cid, title=again)).is_error, \
        "a closed report's problem can come back"


async def test_closing_with_why_tells_the_agent_in_the_thread_and_its_list_shows_it(store, cfg):
    """Close with `why`: the app's line "Report #1 closed: ..." lands in the thread and in
    the conversation that filed it; bugreport__list shows each report's state and the
    last word on it, so it does not file a known or closed problem again."""
    cid = await conversations.create(store, "a chat")
    await _file(store, cfg, cid)
    await _file(store, cfg, cid, title="tabs cap", severity="low", what="x")
    ctx = ToolContext(conversation_id=cid, turn_id="", tool_call_id="", store=store,
                      config=cfg, emit=None, max_output_tokens=8000)
    out = await BugReport(cfg).list(ctx)
    assert out.content.split("\n\n") == ["#2 open, low: tabs cap (" + out.content[out.content.index("(") + 1:out.content.index(")")] + ")",
                                        "#1 open, high: read cuts results (" + out.content[out.content.rindex("(") + 1:out.content.rindex(")")] + ")"]
    async with _http(_app(store, cfg)) as h:
        closed = (await h.post("/api/bugreports/1/close", json={"why": "DNS failed, fixed"})).json()
        assert closed["state"] == "closed"
        again = await h.post("/api/bugreports/1/close", json={"why": "once more"})
        assert again.status_code == 200, "a closed one stays as it is"
        assert (await h.post("/api/bugreports/2/close")).json()["state"] == "closed", "why is optional"
    first = await store.read(lambda c: rows.thread(c, 1))
    assert [(m["from"], m["text"]) for m in first][1:] == [
        ("system:app", "Report #1 closed: DNS failed, fixed")], "the app's line, once"
    said = await store.read(lambda c: c.execute(
        "SELECT content FROM messages WHERE conversation_id=? AND role='user' ORDER BY rowid DESC "
        "LIMIT 1", (cid,)).fetchone()[0])
    assert "Report #1 closed: DNS failed, fixed" in said, "delivered to the conversation that filed it"
    out = await BugReport(cfg).list(ctx, state="closed")
    lines = [ln for ln in out.content.splitlines() if ln]   # a blank line between reports
    assert lines[0].startswith("#2 closed, low: tabs cap (") and len(lines) == 3
    assert lines[1].startswith("#1 closed, high: read cuts results (")
    assert lines[2].startswith("  the app, ") and lines[2].endswith(": Report #1 closed: DNS failed, fixed")
    assert (await BugReport(cfg).list(ctx)).content == "No open reports."
