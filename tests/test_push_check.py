"""What a push carries, read from the box before it runs (guard/push.py): the closed gates and
the leak rule read it against every private note of the notebook, and a push Bastet cannot
read does not run. The box is faked here; tests/test_shellboxd_outgoing.py is its side."""
from __future__ import annotations

import pytest

from chat_fixtures import Script
from test_bastet import _cfg, _shell
from test_gates_hold import no_judge  # noqa: F401  (a fixture)
from test_guard import _call
from test_off_limits import Box

from celine import shellbox
from celine.backends.base import Done, TextDelta
from celine.conversations import store as conversations
from celine.core.bus import EventBus
from celine.core.cancel import Token
from celine.errors import ToolRefused
from celine.guard import facts, push
from celine.guard import store as decisions
from celine.skills import Registry
from celine.turns import store as turns
from celine.turns.runner import run_turn

pytestmark = pytest.mark.anyio

SENSITIVE = ("class: sensitive\n\nSam's mail is sam@example.org, phone +49 30 1234567, at "
             "12 Example Road. Sam said the move to the coast is off until the spring, and "
             "nobody is to know yet.\n")
COMMIT = "commit 1a2b\nAuthor: celine <celine@users.noreply.example>\n\n    first draft\n"


def _private(text=SENSITIVE, cls="sensitive"):
    return [facts.Private(text, cls, "people/sam.md")]


def test_a_push_carries_a_notes_mail_phone_address_or_sentence_and_not_its_links():
    for carried, kind in (("README: write to sam@example.org", "e-mail"),
                          ("call +49 (30) 123-4567 now", "phone"),
                          ("ship it to 12 Example Road please", "address"),
                          ("notes: Sam said the move to the coast is off until the spring, and "
                           "nobody", "text")):
        [p] = facts.carried(_private(), COMMIT + carried)
        assert (p.kind, p.cls, p.where) == (kind, "sensitive", "people/sam.md"), carried
    linked = "class: sensitive\n\nSam likes https://docs.example.org/guide and @someone.\n"
    assert facts.carried(_private(linked), "see https://docs.example.org/guide @someone") == []
    assert facts.carried(_private(), "the move to the coast is off") == [], "short of a sentence"
    assert facts.carried(_private(), "") == []


def test_the_notebooks_private_notes_are_read_by_class_and_tools_are_no_notes(tmp_path):
    tmp_path = tmp_path / "notebook-here"
    (tmp_path / "people").mkdir(parents=True)
    (tmp_path / "tools").mkdir()
    (tmp_path / "people" / "sam.md").write_text(SENSITIVE)
    (tmp_path / "seen.md").write_text("class: public\n\nA film.\n")
    (tmp_path / "plain.md").write_text("No class line here.\n")
    (tmp_path / "tools" / "x.md").write_text(SENSITIVE)
    got = facts.notebook_private(tmp_path, {"sensitive", "nsfw"})
    assert [(p.where, p.cls) for p in got] == [("people/sam.md", "sensitive")]
    assert [p.where for p in facts.notebook_private(tmp_path, {"unclassed"})] == ["plain.md"]


def test_what_pushes():
    for cmd in ("git push origin main", "cd work/repo && git -C sub push",
                "git -c user.name=x push --tags", "gh repo create me/x --source . --push"):
        assert push.pushes(_shell(cmd)), cmd
    for cmd in ("git pull", "git status", "gh repo create me/x --source .", "echo push",
                # the word push that is no push: a hook named pre-push, a quote, a comment
                "cd repo && cat > .git/hooks/pre-push <<'H'\n#!/bin/sh\n"
                "top=$(git rev-parse --show-toplevel)\npython3 check.py\nH",
                "echo 'then git push it'", "git log --grep push", "# git push later"):
        assert not push.pushes(_shell(cmd)), cmd
    for cmd in ("sudo git push", "x=1 git push", "(cd r && git --no-pager push)",
                "a; git -c x=y push", "git push --tags"):
        assert push.pushes(_shell(cmd)), cmd
    assert not push.pushes({"name": "web__search", "args": {"query": "git push"}})
    for cmd in ("git clone https://forge.example/me/r", "cd r && git pull", "git -C r fetch",
                "git ls-remote origin"):
        assert push.fetches(cmd), cmd
    assert not push.fetches("git status") and not push.fetches("echo git clone")


async def test_the_box_says_what_a_push_carries_or_why_it_cannot(monkeypatch):
    cfg = _cfg("on")
    answers = {}

    async def call(cfg, method, path, body=None, *, read=60.0, **_):
        answers["asked"] = (method, path, body)
        got = answers["next"]
        if isinstance(got, Exception):
            raise got
        return got
    monkeypatch.setattr(shellbox, "call", call)
    run = _shell("cd repo && git push")
    run["args"]["terminal"] = "work"
    answers["next"] = (200, {"repo": "/home/x/repo", "text": COMMIT, "truncated": False})
    assert await push.outgoing(cfg, run) == (COMMIT, "")
    assert answers["asked"] == ("POST", "/outgoing", {"command": "cd repo && git push",
                                                      "terminal": "work"})
    for got, why in (((404, {"error": "No such endpoint."}),
                      "the shellbox cannot show it yet, its next reset brings that"),
                     ((200, {"text": "x", "truncated": True}),
                      "it carries more than the shellbox shows, so push less at a time"),
                     ((200, {"state": "error", "error": "FileNotFoundError: git"}),
                      "FileNotFoundError: git"),
                     (ToolRefused("git rev-parse: fatal: not a git repository"),
                      "git rev-parse: fatal: not a git repository")):
        answers["next"] = got
        assert await push.outgoing(cfg, run) == ("", why), got


async def _turn(store, cfg, reg, command):
    from celine.intercom import send
    backend = Script([_call(0, "shell__run", {"command": command, "terminal": "work"}),
                      [TextDelta("done"), Done(reason="stop")]])
    cid = await conversations.create(store)
    await send(store, "user", f"agent:{cid}", "push the draft")
    turn = await turns.claim(store, "w")
    await run_turn(turn, store, cfg, backend, EventBus(), Token(turn["id"]), reg, None)
    return await store.read(lambda c: [dict(r) for r in c.execute(
        "SELECT tc.state, r.content FROM tool_calls tc JOIN messages r "
        "ON r.id = tc.result_message_id WHERE r.conversation_id=? ORDER BY tc.rowid", (cid,))])


async def test_a_push_never_runs_with_a_sensitive_notes_text_or_unread(store, no_judge,
                                                                      monkeypatch):
    cfg = _cfg("watch")
    cfg.skills = {**cfg.skills, "shell": {"enabled": True}}
    (cfg.agent.notebook / "people").mkdir(parents=True, exist_ok=True)
    (cfg.agent.notebook / "people" / "sam.md").write_text(SENSITIVE)
    reg = Registry()
    box = Box()
    reg.add(box)
    said = {}

    async def outgoing(cfg, call):
        return said["box"]
    monkeypatch.setattr(push, "outgoing", outgoing)

    said["box"] = (COMMIT + "+Sam's mail is sam@example.org\n", "")
    [row] = await _turn(store, cfg, reg, "git push origin main")
    assert row["state"] == "gated" and box.ran == []
    assert row["content"] == ("Not run: Bastet stopped it: that is private and does not "
                              "leave the house. Carry on with what you were doing.")
    said["box"] = ("", "the shellbox cannot show it yet, its next reset brings that")
    [row] = await _turn(store, cfg, reg, "git push origin main")
    assert row["state"] == "gated" and box.ran == []
    assert row["content"] == (
        "Not run: Bastet stopped it: she reads what a push carries before it runs, and she "
        "could not read this one: the shellbox cannot show it yet, its next reset brings "
        "that. Carry on with what you were doing.")
    rows = await decisions.listing(store)
    assert sorted((r["rule"], r["decision"], r["piece"]) for r in rows) == [
        ("gates", "closed", "sam@example.org"),
        ("push", "closed", "the shellbox cannot show it yet, its next reset brings that")]
    said["box"] = (COMMIT + "+a clean line of code\n", "")
    [row] = await _turn(store, cfg, reg, "git push origin main")
    assert row["state"] == "ok" and box.ran == ["git push origin main"]
