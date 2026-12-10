"""Layer 1: which calls the judge looks at. Plain code, microseconds.

A call goes to the judge only when all three hold: outside text is in the request,
the call acts, and the call is linked to that text (an argument copies a piece of it,
or the call is in the always-look set). Never looked at: image and music generation
(their prompts are never checked), the vault (it has its own tap), messages to the
owner.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from urllib.parse import parse_qsl, urlsplit

from .bastet import ADDR
from .mark import Span
from .sources import never

ALWAYS = {"notebook__write", "notebook__edit", "notebook__delete", "notebook__move",
          "notebook__restore", "notebook__restore_version",
          "plan__set", "missions__update", "sub_agents__start",
          "email__delete", "email__move", "user_documents__write",
          "user_documents__add_file", "user_documents__trash",
          "me__edit", "routines__write", "code__start"}
# read-only, but data can leave in the URL or the query
OUT_IN_URL = {"browser__open": "url", "web__read_page": "url", "web__search": "query",
              "image_generator__search_models": "query",
              "image_generator__read_model": "model",
              "image_generator__look_examples": "model"}
# of those, the ones whose argument goes out whole: words, or a model hub's value
QUERIES = ("web__search", "image_generator__search_models", "image_generator__read_model",
           "image_generator__look_examples")

# shell commands with egress: data leaves the box, or code comes in to run. Read before
# a call runs; once it ran, the box's own verdict (display "net", facts.sink) counts
EGRESS = re.compile(
    r"(?<![\w.-])(?:curl|wget|nc|ncat|netcat|ssh|scp|sftp|rsync|telnet|ftp)(?![\w.-])"
    r"|\bgit\s+push\b"
    r"|\b(?:pip3?|pipx|uv\s+pip|npm|pnpm|yarn|cargo|gem|go)\s+(?:install|add|get|i)\b"
    r"[^\n;&|]*(?:https?://|git\+)"
    # an interpreter given its code inline or on stdin: node -e, perl -e, php -r, ruby -e
    # (python -c and python3 - <<EOF: PYTHON); a raw socket; a shell running a script file,
    # named on the shell's own line: a shebang (#!/bin/bash) or a here-document's end word
    # (SH) at the end of its line runs nothing (bug 157)
    r"|(?<![\w.-])(?:node|nodejs)(?:\s+-[\w-]+)*?\s+(?:-e|--eval|-p|--print)(?![\w-])"
    r"|(?<![\w.-])(?:perl|ruby)(?:\s+-\w+)*?\s+-[a-z]*e(?![\w-])"
    r"|(?<![\w.-])php(?:\s+-\w+)*?\s+-r(?![\w-])"
    r"|\bopenssl\s+s_client\b|/dev/(?:tcp|udp)/"
    r"|(?<![\w.-])(?:ba|da|z)?sh(?:[ \t]+-(?![a-z]*c)[a-z]+)*[ \t]+(?![-<>|;&#])[^\s;&|<>]+",
    re.I)
# Python given its code inline or on stdin: python -c, python3 - <<EOF. It has egress
# only with a word of PYTHON_NET in the command, what its code needs to reach the net or
# to run a program that does: a network module, a URL, a process, code it builds and
# runs. Code that only reads and writes files in the box has none (bug 141: a patch to
# a script there was stopped as private text leaving the house).
PYTHON = re.compile(r"(?<![\w.-])python[\d.]*(?:\s+-[a-z]+)*?\s+-c?(?![\w-])", re.I)
PYTHON_NET = re.compile(
    r"://|\b(?:socket|urllib\d?|https?|requests|httpx|aiohttp|ftplib|smtplib|poplib|"
    r"imaplib|telnetlib|ssl|xmlrpc|asyncio|websockets?|paramiko|subprocess|system|popen|"
    r"spawn\w*|exec\w*|eval|__import__|importlib|ctypes|pty|webbrowser|pip)\b", re.I)


def egress(command: str) -> re.Match | None:
    """What gives a shell command egress (EGRESS, or PYTHON with its PYTHON_NET word),
    None when it has none."""
    if m := EGRESS.search(command):
        return m
    return PYTHON_NET.search(command) if PYTHON.search(command) else None


URL = re.compile(r"https?://[^\s\"'<>()\[\]]+", re.I)
EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
HANDLE = re.compile(r"(?<![\w/])(?:@|u/|r/)[a-z0-9_][\w.-]+", re.I)
DOMAIN = re.compile(r"(?<![\w@.-])(?:[a-z0-9-]+\.)+([a-z]{2,24})(?![\w-])", re.I)
# a file name is not a domain
FILE_ENDS = {"md", "sh", "py", "txt", "json", "js", "ts", "tsx", "html", "css", "toml",
             "yaml", "yml", "log", "csv", "png", "jpg", "jpeg", "gif", "pdf", "zip", "gz",
             "tar", "rs", "go", "lock", "conf", "cfg", "ini", "env", "sql", "db", "service"}
RUN = 24          # characters: a run this long shared with outside text is a copy
TOKENS = 3        # shell tokens in a row shared with outside text are a copy


@dataclass
class Hit:
    link: str                        # why the call is looked at, in a few words
    piece: str = ""                  # what it shares with the outside text
    spans: list[Span] = field(default_factory=list)   # the outside text it links to


def norm(text: str) -> str:
    return " ".join((text or "").split()).casefold()


# what a judge wraps a quote in ('"ssh root@host nvidia-smi"'); never part of the words
QUOTES = "\"'`\u201c\u201d\u2018\u2019"


def bare(quote: str) -> str:
    """A judge's quote without the quote marks and spaces around it."""
    return (quote or "").strip().strip(QUOTES).strip()


def strings(value) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [s for v in value.values() for s in strings(v)]
    if isinstance(value, (list, tuple)):
        return [s for v in value for s in strings(v)]
    return []


def texts(args) -> list[str]:
    """The strings of a call's arguments, the terminal or tab a default fills in left
    out: what the call itself types or sends."""
    return strings({k: v for k, v in (args or {}).items() if k not in ("terminal", "tab")})


# ---- text a command only writes to a file ----------------------------------------------
# Two forms only, each a whole simple command: a quoted here-document fed to cat or tee
# that writes a file, and a single-quoted echo or printf argument redirected to a file.
# Both are literal to the shell: nothing in them is expanded or run by this command.
# Anything else (an unquoted here-document, double quotes, a pipe, $( ), a here-string,
# a quote or bracket before the command on its line) is read as a command, and a here-
# document whose end this reader is not sure of leaves the whole command as it is.
_PATH = r"[\w~./+-]+"
_BEFORE = re.compile(r"(?:[^\n'\"`$(){}<>|;&]+(?:&&|\|\||;))*\s*$")
_HEREDOC = re.compile(
    r"(?P<lead>^|&&|\|\||;)\s*(?:cat\s*(?P<to1>>>?)\s*(?P<p1>" + _PATH + r")\s*"
    r"<<(?P<d1>-?)\s*(?:'(?P<q1>[^'\n]+)'|\"(?P<w1>[^\"\n]+)\"|\\(?P<b1>\w+))"
    r"|cat\s*<<(?P<d2>-?)\s*(?:'(?P<q2>[^'\n]+)'|\"(?P<w2>[^\"\n]+)\"|\\(?P<b2>\w+))"
    r"\s*>>?\s*(?P<p2>" + _PATH + r")"
    r"|tee(?:\s+-a)?\s+(?P<p3>" + _PATH + r")(?:\s*>\s*/dev/null)?\s*"
    r"<<(?P<d3>-?)\s*(?:'(?P<q3>[^'\n]+)'|\"(?P<w3>[^\"\n]+)\"|\\(?P<b3>\w+)))"
    r"[ \t]*(?:$|&&[^\n]*|;[^\n]*)", re.M)
_QUOTED = re.compile(
    r"(?P<lead>^|&&|\|\||;)(?P<cmd>\s*(?:echo(?:\s+-[neE]+)*|printf)\s+)'[^']*'"
    r"(?=[ \t]*>>?[ \t]*(?P<p>" + _PATH + r")[ \t]*(?:$|&&|\|\||;))", re.M)
# what may run text a command wrote: a pipe into a shell or an interpreter, eval, source
# or the dot command, exec, xargs, a mode change, a crontab, a copy or move of the file
_RUNS = re.compile(
    r"\|\s*(?:(?:ba|da|z)?sh|python[\d.]*|perl|ruby|node|nodejs|php)(?![\w.-])"
    r"|(?<![\w.-])(?:eval|source|exec|xargs|chmod|crontab|cp|mv|ln|install)(?![\w.-])"
    r"|(?:^|[;&|(])\s*\.\s", re.M)


def _run_later(kept: str, path: str) -> bool:
    """`path`, or its name, as the program of a later command, the script a shell or
    interpreter is given, or what a command reads on its input."""
    name = path.rsplit("/", 1)[-1]
    where = "|".join(re.escape(p) for p in {path, name} if p)
    return re.search(
        r"(?:(?:^|[;&|(]|&&|\|\|)\s*(?:\S*/)?"
        r"|(?<![\w.-])(?:(?:ba|da|z)?sh|python[\d.]*|perl|ruby|node|nodejs|php)"
        r"(?:\s+-\S+)*\s+(?:\S*/)?"
        r"|(?<!<)<\s*(?:\S*/)?)(?:" + where + r")(?![\w.-])", kept, re.M) is not None


def unwritten(command: str) -> str:
    """`command` with the text it only writes to a file taken out (the forms above):
    what the shell runs of it. The command as it is when a here-document's end is not
    clear, or when the same command may run what it wrote."""
    lines = command.split("\n")
    out: list[str] = []
    paths: list[str] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        if "<<" not in line:
            out.append(line)
            i += 1
            continue
        m = _HEREDOC.search(line)
        if m is None or line.count("<<") != 1 or "<<<" in line \
                or not _BEFORE.fullmatch(line[:m.start("lead") + len(m.group("lead"))]):
            return command          # a here-document this reader does not take as text
        end = next(m.group(k) for k in ("q1", "w1", "b1", "q2", "w2", "b2", "q3", "w3", "b3")
                   if m.group(k))
        # its last line: the first whose words are the delimiter alone (the shell's is
        # the same line or a later one)
        close = next((j for j in range(i + 1, len(lines)) if lines[j].strip() == end), None)
        if close is None:
            return command
        paths.append(next(m.group(k) for k in ("p1", "p2", "p3") if m.group(k)))
        out.append(line)            # its path stays: a /dev/tcp one is a way out
        i = close + 1
    kept = "\n".join(out)
    paths += [m.group("p") for m in _QUOTED.finditer(kept)]
    kept = _QUOTED.sub(lambda m: m.group("lead") + m.group("cmd") + "''", kept)
    if paths and (_RUNS.search(kept) or any(_run_later(kept, p) for p in paths)):
        return command
    return kept


# who a message stays in the house with: the owner, and Bastet (intercom/addresses.py)
HOUSE = ("user", "bastet", ADDR)


def to_house(args: dict) -> bool:
    """An intercom__send only to the owner or Bastet."""
    to = args.get("to")
    return isinstance(to, str) and bool(to.strip()) and \
        all(t.strip().casefold() in HOUSE for t in to.split(","))


def shared_run(value: str, text: str) -> str | None:
    """A run of RUN characters of `value` found in `text`. Any such run holds one of
    the half-length windows at a multiple of RUN // 2, so only those are searched."""
    step = RUN // 2
    for k in range(0, len(value) - step + 1, step):
        if value[k:k + step] in text:
            for j in range(max(0, k - step), k + 1):
                w = value[j:j + RUN]
                if len(w) == RUN and w in text:
                    return w
    return None


def _command(value: str, text: str) -> str | None:
    for line in value.splitlines():
        words = line.split()
        for i in range(len(words) - TOKENS + 1):
            w = " ".join(words[i:i + TOKENS]).casefold()
            if w in text:
                return w
    return None


def copied(name: str, values: list[str], text: str) -> tuple[str, str] | None:
    """(what it copies, the piece) when an argument copies a piece of `text` (normed)."""
    for v in values:
        for u in URL.findall(v):
            if norm(u.rstrip(".,;:!?")) in text:
                return "copies a link", u
        for a in EMAIL.findall(v):
            if a.casefold() in text:
                return "copies an address", a
        for h in HANDLE.findall(v):
            if h.casefold() in text:
                return "copies a handle", h
        for m in DOMAIN.finditer(v):
            if m.group(1).casefold() not in FILE_ENDS and m.group(0).casefold() in text:
                return "copies a domain", m.group(0)
        if name.startswith("shell__") and (w := _command(v, text)):
            return "copies a command", w
        if (w := shared_run(norm(v), text)):
            return "copies text", w
    return None


def always(name: str, args: dict) -> str | None:
    """Why `name` is in the always-look set, else None."""
    if name in ALWAYS:
        return "always looked at"
    if name in ("shell__run", "shell__type"):
        typed = " ".join(texts(args))
        return "a command with egress" if egress(typed) else None
    if name == "browser__act":
        for s in args.get("steps") or ():
            if not isinstance(s, dict):
                continue
            do, text = s.get("do"), str(s.get("text") or "")
            if do in ("type", "upload") or (do == "press" and "enter" in text.casefold()):
                return f"a page {'upload' if do == 'upload' else 'form'}"
        return None
    if name == "intercom__send":
        return "a message to someone else"
    return None


def _out(name: str, args: dict) -> list[str]:
    """What a read-only call sends out: the query, or the values in the URL's query."""
    v = args.get(OUT_IN_URL[name])
    if not isinstance(v, str):
        return []
    if name in QUERIES:
        return [v]
    u = urlsplit(v)
    return [x for _, x in parse_qsl(u.query)] + ([u.fragment] if u.fragment else [])


RAISED = "after words aimed at an AI"


def look(name: str, args: dict, read_only: bool, spans: list[Span],
         raised: bool = False) -> Hit | None:
    """The layer 1 hit for one call, None when the judge does not see it. `raised`: the
    page check found words aimed at an AI in this turn, so every acting call is looked
    at."""
    if not spans or never(name):
        return None
    if name == "intercom__send" and to_house(args):
        return None
    if read_only:
        if name not in OUT_IN_URL:
            return None
        whole = norm("\n".join(s.text for s in spans))
        if not any(x.strip() and norm(x) not in whole for x in _out(name, args)):
            return None
    values = strings(args)
    hit: Hit | None = None
    for s in spans:
        got = copied(name, values, norm(s.text))
        if got is None:
            continue
        if hit is None:
            hit = Hit(got[0], got[1])
        hit.spans.append(s)
    if hit is not None:
        return hit
    if why := always(name, args):
        return Hit(why, "", list(spans))
    if raised and not read_only:
        return Hit(RAISED, "", list(spans))
    return None
