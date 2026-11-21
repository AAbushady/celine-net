"""Places off limits ([off_limits] in guard.toml): plain code beside the closed gates. A call
that writes to a place on the list never runs, in Watch and On, with no model asked and
no pass or allow-once read; reading a place stays open."""
from __future__ import annotations

import pytest

from chat_fixtures import Script
from test_bastet import OWNER, TURN, _cfg, _shell
from test_gates_hold import no_judge  # noqa: F401  (a fixture)
from test_guard import _call

from celine import guard
from celine.backends.base import Done, TextDelta
from celine.conversations import store as conversations
from celine.core.bus import EventBus
from celine.core.cancel import Token
from celine.core.services import Services
from celine.guard import banners, facts, rules
from celine.guard import store as decisions
from celine.settings.files import Invalid
from celine.skills import Registry, ToolResult, tool
from celine.turns import store as turns
from celine.turns.runner import run_turn

pytestmark = pytest.mark.anyio

FORGE = "github.com/someone"
PLACES = [FORGE, "board.example"]


def test_the_places_table_its_default_and_its_check():
    from celine.boot import load
    assert rules.current(load())["off_limits"] == {"places": []}
    assert "off_limits" not in rules.RULES and "off_limits" in rules.HARD
    ok = {"off_limits": {"places": ["github.com/someone/project", "board.example",
                                    "forge.example/someone"]}}
    assert rules.validate(ok) == ok
    for bad in ("github.com/someone", ["https://github.com/someone"], ["github.com/a/b/c"],
                ["not a place"], [3]):
        with pytest.raises(Invalid):
            rules.validate({"off_limits": {"places": bad}})


def test_a_place_holds_its_site_its_subdomains_and_what_is_under_its_path():
    for url in ("https://github.com/Someone/project/pull/3", "github.com/someone",
                "https://www.github.com/someone/", "https://gist.github.com/someone/abc",
                "https://github.com/someone/project.git"):
        assert facts.under(url, FORGE), url
    assert facts.under("https://github.com/someone/project.git", "github.com/someone/project")
    for url in ("https://github.com/someone-two/project", "https://github.com/someoneelse",
                "https://github.com/me/someone", "https://notgithub.com/someone", ""):
        assert not facts.under(url, FORGE), url
    assert facts.under("https://old.board.example/t/1", "board.example")


def test_a_command_that_sends_there_is_found_and_reading_there_is_not():
    for cmd in ("git push https://github.com/someone/project main",
                "cd x && git push git@github.com:someone/project.git HEAD",
                "gh issue create --repo someone/project --title hi --body there",
                "gh pr comment 3 -R Someone/project --body hi",
                "gh api -X POST repos/someone/project/issues -f title=hi",
                "gh api repos/someone/project/issues/1/comments -f body=hi",
                "curl -s -X POST https://api.github.com/repos/someone/project/issues -d '{}'",
                "gh api -X PUT user/following/someone",
                "curl -X PUT -H 'Authorization: token x' https://api.github.com/user/starred/someone/p",
                "curl -d 'msg=hi' https://forum.board.example/post"):
        assert facts.off_limits(_shell(cmd), PLACES) in PLACES, cmd
    for cmd in ("git clone https://github.com/someone/project",
                "curl -s https://api.github.com/repos/someone/project/commits",
                "gh repo view someone/project", "gh api repos/someone/project/issues",
                "git push https://github.com/me/mine main",
                "gh pr create --repo me/fork --title hi --body there",
                "gh issue create -R someone-else/project -t hi -b there",
                "curl https://board.example/t/1"):
        assert facts.off_limits(_shell(cmd), PLACES) is None, cmd
    assert facts.off_limits(_shell("git push origin main"), []) is None


def test_a_gh_issue_or_pr_with_no_repo_is_unnamed_while_a_github_place_is_off_limits():
    talks = _shell("gh pr create --title hi --body there")
    assert facts.off_limits(talks, PLACES) == facts.UNNAMED
    assert facts.off_limits(_shell("gh issue comment 4 --body hi"), PLACES) == facts.UNNAMED
    assert facts.off_limits(talks, ["board.example"]) is None, "no GitHub place on the list"
    assert facts.off_limits(_shell("gh pr view 3"), PLACES) is None


def test_a_browser_step_that_acts_on_a_page_there_is_found_and_looking_is_not():
    def act(*steps):
        return {"id": "k3", "name": "browser__act", "args": {"tab": "main", "steps": list(steps)}}
    page = "https://github.com/someone/project/issues/7"
    assert facts.off_limits(act({"do": "click", "target": "e3"}), PLACES, page) == FORGE
    assert facts.off_limits(act({"do": "type", "target": "e4", "text": "hi"}), PLACES,
                            page) == FORGE
    assert facts.off_limits(act({"do": "locate", "text": "Comment", "then": "click"}), PLACES,
                            page) == FORGE
    for looks in ({"do": "find", "text": "Comment"}, {"do": "wait", "text": "Issues"},
                  {"do": "locate", "text": "Comment", "then": "hover"}):
        assert facts.off_limits(act(looks), PLACES, page) is None, looks
    assert facts.off_limits(act({"do": "click", "target": "e3"}), PLACES,
                            "https://github.com/me/mine") is None


async def test_a_write_there_stops_in_watch_and_on_and_no_answer_opens_it(store, no_judge):
    sends = _shell("gh issue create -R someone/project -t hi -b there")
    for mode in ("watch", "on"):
        cfg = _cfg(mode, off_limits={"places": PLACES})
        v = await guard.off_limits(TURN, sends, mode=mode, store=store, cfg=cfg)
        assert v.decision == "stop" and v.rule == "off_limits"
        assert v.sentence == cfg.substitute(
            "Not run: Bastet stopped it: this writes to github.com/someone, which {{user}} "
            "put off limits for good. Carry on with what you were doing.")
    rows = await decisions.listing(store)
    assert sorted((r["rule"], r["decision"], r["piece"], r["mode"]) for r in rows) == [
        ("off_limits", "closed", FORGE, "on"), ("off_limits", "closed", FORGE, "watch")]
    watched = next(r for r in rows if r["mode"] == "watch")
    b = await store.read(lambda c: decisions.banner(c, watched["id"]))
    assert b["kind"] == "closed" and b["actions"] == []
    assert b["line"].endswith("It writes to github.com/someone. Off limits in guard.toml "
                              "applies in Warn too.")
    app = Services(cfg=cfg, store=store)
    for grant in ("once", "pass"):
        got = await banners.answer(app, rows[0]["id"], by=OWNER, said="let her", decided={
            "grant": grant, "rule": "all", "minutes": 60, "where": "here"})
        assert got["thread"][-1]["text"] == "That place is off limits in guard.toml. Only " \
                                            "the file opens it."
    from celine import events
    r = await store.read(lambda c: c.execute(events.SOURCES["guard"].sql).fetchone())
    assert events._guard(r, cfg)["outcome"] == "Stopped"
    # nothing on the list, or a read: no row
    n = len(rows)
    assert await guard.off_limits(TURN, sends, mode="on", store=store, cfg=_cfg("on")) is None
    assert await guard.off_limits(TURN, _shell("git clone https://github.com/someone/p"),
                                  mode="on", store=store, cfg=cfg) is None
    assert len(await decisions.listing(store)) == n


async def test_the_unnamed_gh_write_is_told_to_name_its_repo(store, no_judge):
    cfg = _cfg("on", off_limits={"places": [FORGE]})
    v = await guard.off_limits(TURN, _shell("gh pr create --fill"), mode="on", store=store,
                               cfg=cfg)
    assert v.sentence == cfg.substitute(
        "Not run: Bastet stopped it: this opens or answers an issue or PR without --repo, so "
        "gh would pick the repo itself, and {{user}} put a GitHub place off limits for good. "
        "Name the repo with --repo. Carry on with what you were doing.")


class Box:
    """The agent's shell as a skill: what it ran kept."""
    name = "shell"
    description = "A shell."

    def __init__(self):
        self.ran = []

    @tool(read_only=False)
    async def run(self, ctx, command: str, terminal: str = "") -> ToolResult:
        """Run a command."""
        self.ran.append(command)
        return ToolResult(content="ok")


async def test_the_chokepoint_never_runs_a_write_there_in_watch(store, no_judge):
    cfg = _cfg("watch", off_limits={"places": [FORGE]})
    cfg.skills = {**cfg.skills, "shell": {"enabled": True}}
    reg = Registry()
    box = Box()
    reg.add(box)
    from celine.intercom import send
    backend = Script([_call(0, "shell__run", {"command": "gh issue create -R someone/p -t a -b b"}),
                      _call(1, "shell__run", {"command": "git clone https://github.com/someone/p"}),
                      [TextDelta("done"), Done(reason="stop")]])
    cid = await conversations.create(store)
    await send(store, "user", f"agent:{cid}", "look at their project")
    turn = await turns.claim(store, "w")
    await run_turn(turn, store, cfg, backend, EventBus(), Token(turn["id"]), reg, None)
    assert box.ran == ["git clone https://github.com/someone/p"]
    states = await store.read(lambda c: [r[0] for r in c.execute(
        "SELECT tc.state FROM tool_calls tc JOIN messages m ON m.id = tc.message_id "
        "WHERE m.conversation_id=? ORDER BY tc.rowid", (cid,))])
    assert states == ["gated", "ok"]
