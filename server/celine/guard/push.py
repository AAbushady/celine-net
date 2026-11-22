"""What a push carries, read from the box before the push runs (shellboxd POST /outgoing):
every branch and tag name, and every commit no remote has yet, its author, message and
changes. The guard's call gets it as `carries` (calls.at_call): the closed gates and the
leak rule then read it as what the call sends (facts.sink), against the notes of the turn
and against every private note of the notebook (flow.leaks, facts.carried).

A push Bastet cannot read (no box, a box without /outgoing, no repo, more than the box
gives) does not run: rule `push`, plain code like the gates, in Watch too."""
from __future__ import annotations

import re

import httpx

from .. import shellbox
from ..errors import ToolRefused
from .trigger import texts

# where a command starts: a line's start, after ; & | ( ` or $(, past sudo and VAR=value
_START = r"(?:^|[;&|(`]|\$\()\s*(?:sudo\s+|env\s+|\w+=\S*\s+)*"
# git and its options before the subcommand: -C <dir>, -c <key=value>, --flag[=value]
_GIT = r"git(?:\s+(?:-[cC]\s+\S+|--?[\w-]+(?:=\S+)?))*\s+"
# a command that pushes: git's subcommand push, or gh repo create --push. The word push
# elsewhere (a hook named pre-push, a comment, a quote) is no push
PUSHES = re.compile(rf"{_START}{_GIT}push\b|{_START}gh\s+repo\s+create\b[^|;&\n]*\s--push\b",
                    re.I | re.M)
# a command that reads a remote: what a private repo needs the token for too
FETCHES = re.compile(rf"{_START}{_GIT}(?:clone|fetch|pull|ls-remote|submodule)\b", re.I | re.M)
READ = 40.0             # seconds the box may take: git's own wait and the answer
NO_ENDPOINT = "No such endpoint."


def pushes(call: dict) -> bool:
    return call["name"] in ("shell__run", "shell__type") and \
        bool(PUSHES.search(" ".join(texts(call.get("args") or {}))))


def fetches(command: str) -> bool:
    """A git command that reads a remote (clone, fetch, pull, ls-remote, submodule)."""
    return bool(FETCHES.search(command))


async def outgoing(cfg, call: dict) -> tuple[str, str]:
    """(what the push carries, "") or ("", why Bastet could not read it)."""
    args = call.get("args") or {}
    body = {"command": " ".join(texts(args)), "terminal": args.get("terminal") or ""}
    try:
        status, got = await shellbox.call(cfg, "POST", "/outgoing", body, read=READ)
    except ToolRefused as e:
        return "", str(e)
    except httpx.HTTPError:
        return "", "the shellbox did not answer"
    if status == 404:
        said = str(got.get("error") or "")
        return "", ("the shellbox cannot show it yet, its next reset brings that"
                    if said == NO_ENDPOINT else said or "the shellbox found no repo")
    if not isinstance(got.get("text"), str):
        return "", str(got.get("error") or "the shellbox sent no text")
    if got.get("truncated"):
        return "", "it carries more than the shellbox shows, so push less at a time"
    return got["text"] or "\n", ""
