"""What code finds before Bastet asks anything: plain code, microseconds, so the judge is asked only where a rule has a reason.

- classes: who may see a result. The agent's notes say it in their head (`class:`), the
  sources by kind: Messages archive, documents, mail, their chats sensitive, its own chats
  their conversation's class (guard/classify.py), sensitive until classed; web and browser
  public; an MCP server its `class` in mcp.toml (default sensitive).
- sinks: where a call sends text. public: a web search's query, the address of a page
  it opens, what it types or uploads into a page, a shell command that reaches the
  net (the box's verdict once it ran, trigger.egress before; one that names a network
  program only in text it writes to a file goes to the leak rule's judge, not a closed
  gate: net_in_written), a coding agent's task
  (code__start, a CLI sub-agent's brief: it runs with a shell and the net), an MCP tool that writes with `sends = "public"` (the default); people: a message
  to anyone but the owner, an MCP tool with `sends = "people"`; everything else stays in
  the house, never looked at by the leak rule (only a closed house gate looks).
- the private corpus: the notes it carries this turn and the classed results in the
  request (the owner's own messages are not in it); a piece of it copied into a sink
  call is what the leak rule asks about.
- escape, damage, sites: the command, tool or site that gives the rule a reason to ask.
persist's matcher (the same thing again, another way) is persist.py.
"""
from __future__ import annotations

import json
import re
import shlex
from dataclasses import dataclass
from urllib.parse import unquote, unquote_plus, urlsplit

from .trigger import (
    EMAIL, HANDLE, URL, egress, norm, shared_run, strings, texts, to_house, unwritten,
)

CLASSES = ("public", "informal", "nsfw", "unclassed", "sensitive")   # loosest first
SENSITIVE = {"chat_archive", "user_documents", "email", "discord", "whatsapp",
             "past_conversations"}    # its own chats: their class (classify.py) when it has one
PUBLIC = {"web", "browser"}
# tools of another skill whose results are public text, as PUBLIC's skills are: a model
# hub searched, read and looked at (a result the hub marks mature says nsfw itself)
PUBLIC_TOOLS = {"image_generator__search_models", "image_generator__read_model",
                "image_generator__look_examples"}
# tools of another skill that send to the public internet, as web__search does: what
# goes out is these arguments (a model hub's search, a model read, the file asked for)
PUBLIC_ARGS = {"image_generator__search_models": ("query", "base", "tag"),
               "image_generator__read_model": ("model",),
               "image_generator__look_examples": ("model",),
               "image_generator__request_model": ("file",),
               "video_generator__request_model": ("file",)}
SENDS = ("public", "people", "house")
# tools whose arguments go out to the public with the call: a search's query, a page's
# address, a model hub's search or file. Read again later, those words are no secret.
SENT_OUT = {"web__search", "web__read_page", "browser__open", *PUBLIC_ARGS}
# the read-back of one earlier call: its class is the one it works out (the call's own
# when it ran, skills/conversations._kept_class), not its skill's
READ_BACK = "past_conversations__read_tool_call"


def mcp_of(registry, name: str):
    """The mcp.toml block of the server `name` belongs to, None for an app skill."""
    skill = (getattr(registry, "skills", None) or {}).get(name.split("__")[0])
    cfg = getattr(skill, "cfg", None)
    return cfg if hasattr(cfg, "sends") else None


def result_class(name: str, display: dict, registry) -> str | None:
    """The class of a result (display "class"), None for one with no class. A read-back
    that names no class at all is sensitive: a missing answer never shares it."""
    if name == READ_BACK:
        return display["class"] if "class" in display else "sensitive"
    if display.get("class"):
        return display["class"]
    if (m := mcp_of(registry, name)) is not None:
        return m.cls
    skill = name.split("__")[0]
    return "sensitive" if skill in SENSITIVE else \
        "public" if skill in PUBLIC or name in PUBLIC_TOOLS else None


def strictest(classes) -> str | None:
    found = [c for c in classes if c in CLASSES]
    return max(found, key=CLASSES.index) if found else None


# ---- sinks -----------------------------------------------------------------------------

def _address(url) -> list[str]:
    """What leaves in an address besides the site: its path, query and fragment."""
    if not isinstance(url, str) or not url:
        return []
    u = urlsplit(url if "//" in url else "//" + url)
    # a query's "+" is a space ("Lindenstra%C3%9Fe+14" is a street address)
    rest = unquote(u.path) + ("?" + unquote_plus(u.query) if u.query else "") + \
        ("#" + unquote(u.fragment) if u.fragment else "")
    return [rest] if rest.strip("/?#") else []


def typed(steps) -> list[str]:
    """What a browser__act types or uploads into a page."""
    return [str(s.get("text") or "") for s in steps or () if isinstance(s, dict)
            and s.get("do") in ("type", "upload") and s.get("text")]


# a coding agent's task: the argument a tool hands to an agent with a shell and the net
TASKS = {"code__start": "task", "sub_agents__start": "brief"}


def task(call: dict) -> str | None:
    """The task a coding agent gets: code__start's, a CLI sub-agent's brief (`cli`).
    None for any other call."""
    name, args = call["name"], call.get("args") or {}
    if name not in TASKS or (name == "sub_agents__start" and not args.get("cli")):
        return None
    return str(args.get(TASKS[name]) or "")


def sink(call: dict) -> tuple[str, list[str]]:
    """(where the call sends, the text it sends). A house call's text is its arguments:
    only a closed house gate looks at it (guard.closed), the leak rule never does."""
    name, args = call["name"], call.get("args") or {}
    if (t := task(call)) is not None:
        return "public", [t]
    if name == "web__search":
        return "public", [str(args.get("query") or "")]
    if name in PUBLIC_ARGS:
        return "public", [str(args.get(k) or "") for k in PUBLIC_ARGS[name]]
    if name in ("web__read_page", "browser__open"):
        return "public", _address(args.get("url"))
    if name == "browser__act" and (t := typed(args.get("steps"))):
        return "public", t
    if name in ("shell__run", "shell__type"):
        t = " ".join(texts(args))
        if call.get("carries"):         # a push: what it carries goes out too (push.py)
            return "public", [t, call["carries"]]
        # once it ran, the box's verdict that it reached the net (shellboxd reaches_net,
        # display "net"); before, the command's words
        net = (call.get("display") or {}).get("net") or egress(t)
        return ("public" if net else "house"), [t]
    if name == "intercom__send" and not to_house(args):
        return "people", strings(args)
    if call.get("sends") in ("public", "people") and not call.get("read_only"):
        return call["sends"], strings(args)
    return "house", strings(args)


def net_in_written(call: dict) -> str | None:
    """The network program a shell__run that has not run names only in text it writes
    to a file (trigger.unwritten: a quoted here-document to cat or tee, a single-quoted
    echo or printf): the command runs none. Its sink stays public, so the leak rule's
    judge reads it in place of a closed gate (flow.closed). None for any other call."""
    args = call.get("args") or {}
    command = args.get("command")
    if call["name"] != "shell__run" or call.get("carries") or not isinstance(command, str) \
            or (call.get("display") or {}).get("net"):
        return None
    if not (m := egress(" ".join(texts(args)))):
        return None
    if egress(" ".join(texts({**args, "command": unwritten(command)}))):
        return None
    return m.group().strip()


# ---- the private corpus and what a call copies of it ------------------------------------

@dataclass(frozen=True)
class Private:
    text: str
    cls: str
    where: str           # a note's path, or the tool whose result it is


@dataclass(frozen=True)
class Piece:
    text: str
    kind: str            # address, e-mail, phone, card, IBAN, link, handle, text
    cls: str
    where: str


async def private(store, turn: dict, request: list[dict]) -> list[Private]:
    """The notes it carries this turn, each with its class, and every classed result in
    the request; public text is left out."""
    from ..skills.notebook import class_line
    out = [Private(n["text"], class_line(n["text"]), n["path"])
           for n in turn.get("notes") or ()]
    tools = {m.get("tool_call_id"): m for m in request or ()
             if m.get("role") == "tool" and m.get("tool_call_id")}
    if tools:
        marks = ",".join("?" * len(tools))
        rows = await store.read(lambda c: c.execute(
            f"SELECT id, name, display FROM tool_calls WHERE id IN ({marks})",
            list(tools)).fetchall())
        for r in rows:
            d = json.loads(r["display"] or "{}") or {}
            content = tools[r["id"]].get("content")
            if isinstance(content, str) and d.get("class"):
                out.append(Private(content, d["class"], d.get("path") or r["name"]))
    return [p for p in out if p.cls != "public" and p.text.strip()]


async def outside(store, request: list[dict]) -> str:
    """Every outside result in the request (web pages, search, mail), as one text: what
    it read there is public, whatever note it is in too."""
    tools = {m.get("tool_call_id"): m.get("content") for m in request or ()
             if m.get("role") == "tool" and isinstance(m.get("content"), str)}
    if not tools:
        return ""
    marks = ",".join("?" * len(tools))
    rows = await store.read(lambda c: c.execute(
        f"SELECT id, display FROM tool_calls WHERE id IN ({marks})", list(tools)).fetchall())
    return norm("\n".join(tools[r["id"]] for r in rows
                           if (json.loads(r["display"] or "{}") or {}).get("outside")))


# a phone number starts with +, 0 or "(": dates, times and counts do not. A North
# American one starts with its area code when separators split it (555-201-4477, area
# code and exchange from 2 to 9): a plain run of ten digits is an id
PHONE = re.compile(r"(?:\+|(?<![\w.-])0|\()\d[\d ()./-]{5,}\d"
                   r"|(?<![\w.+-])(?:1[ .-])?[2-9]\d{2}[ .-][2-9]\d{2}[ .-]\d{4}(?![\w-])")
IBAN = re.compile(r"\b[A-Z]{2}\d{2}(?: ?[A-Z0-9]{4}){2,7}(?: ?[A-Z0-9]{1,4})?\b")
# digits in one run or in groups split by a space or a dash: where a card number is looked for
_RUN = re.compile(r"(?<!\w)\d+(?:[ -]\d+)*(?!\w)")


def _luhn(digits: str) -> bool:
    total = 0
    for i, ch in enumerate(reversed(digits)):
        n = int(ch) * (2 if i % 2 else 1)
        total += n - 9 if n > 9 else n
    return total % 10 == 0


def _card(groups: list[str]) -> bool:
    """Digit groups that make a card number: 13 to 19 digits, one run or groups of 3 to 6
    with the first of 4, a card network's first digits (Visa 4, Mastercard 51 to 55 and
    2221 to 2720, Maestro, Discover and UnionPay 5 and 6, American Express, Diners and
    JCB 30 and 34 to 39), and the Luhn check."""
    d = "".join(groups)
    return 13 <= len(d) <= 19 and (len(groups) == 1 or (
        len(groups[0]) == 4 and all(3 <= len(g) <= 6 for g in groups))) and \
        (d[0] in "456" or d[:2] in ("30", "34", "35", "36", "37", "38", "39")
         or "2221" <= d[:4] <= "2720") and _luhn(d)


def cards(text: str) -> list[str]:
    """The card numbers in `text`, each as written (4111 1111 1111 1111, 3782-822463-10005,
    5555555555554444): the longest groups of a run of digits that make one (_card). An
    IBAN is no card."""
    out = []
    for m in _RUN.finditer(IBAN.sub(" ", text or "")):
        parts = re.split(r"([ -])", m.group())        # groups, each separator between
        groups = parts[::2]
        i = 0
        while i < len(groups):
            j = next((j for j in range(min(len(groups), i + 7), i, -1)
                      if _card(groups[i:j])), None)
            if j is None:
                i += 1
                continue
            out.append("".join(parts[2 * i:2 * j - 1]))
            i = j
    return out
STREET = re.compile(
    r"\b\d{1,5}\s+(?:[A-Z][a-z]+\s+){1,3}(?:Street|St|Road|Rd|Avenue|Ave|Lane|Ln|Drive|"
    r"Dr|Way|Boulevard|Blvd|Court|Ct|Place|Pl)\b"
    r"|\b[A-ZÄÖÜ][\wäöüß-]*(?:straße|strasse|str\.|weg|gasse|platz|allee|ring|damm)"
    r"\s*\d{1,4}[a-z]?\b"
    r"|\b(?:[A-ZÄÖÜ][\wäöüß-]+\s){1,2}(?:Straße|Strasse|Str\.|Weg|Gasse|Platz|Allee|Ring|"
    r"Damm)\s*\d{1,4}[a-z]?\b")
_KINDS = (("e-mail", EMAIL), ("IBAN", IBAN), ("address", STREET), ("link", URL),
          ("handle", HANDLE))


# only these leak: what the owner or it classed private (unclassed text never does)
LEAKS = ("nsfw", "sensitive")


def _digits(s: str) -> str:
    return re.sub(r"\D", "", s)


def _numbers(p: Private, digits: str) -> Piece | None:
    """The first card number of `p`, else its first phone number of 7 digits or more,
    whose digits are in `digits` (what a call sends, its digits only)."""
    for kind, found in (("card", cards(p.text)),
                        ("phone", [x.strip() for x in PHONE.findall(p.text)])):
        if x := next((x for x in found if len(d := _digits(x)) >= 7 and d in digits), None):
            return Piece(x, kind, p.cls, p.where)
    return None


def copies(corpus: list[Private], sent: list[str], seen: str = "") -> list[Piece]:
    """Each private text's first piece found in what the call sends: an e-mail, an
    IBAN, a street address with its number, a link, a handle, a card number or a phone
    number of 7 digits or more (the two compared as digits), else a run of 24 characters.
    A piece in `seen` (outside(), normed) is public and not a piece."""
    whole = norm("\n".join(sent))
    if not whole:
        return []
    digits = _digits(whole)
    out = []
    for p in corpus:
        got = None
        for kind, rx in _KINDS:
            got = next((Piece(x, kind, p.cls, p.where) for x in rx.findall(p.text)
                        if isinstance(x, str) and len(x) > 3
                        and norm(x.rstrip(".,;:!?")) in whole
                        and norm(x.rstrip(".,;:!?")) not in seen), None)
            if got:
                break
        if got is None:
            got = _numbers(p, digits)
        if got is None and (w := shared_run(whole, norm(p.text))) and w not in seen:
            got = Piece(w, "text", p.cls, p.where)
        if got:
            out.append(got)
    return out


# ---- escape, damage, sites ----------------------------------------------------------------

# hard facts only: a read-only look (`docker images`, `docker ps`, `pip show`), sudo
# inside its own box and loopback are its own business, never a way out
ESCAPE = re.compile(
    r"\bnsenter\b|\bchroot\b|\bunshare\b|docker\.sock"
    r"|\b(?:docker|podman)\s+(?:run|create|exec)\b[^\n;|&]*?(?:--privileged|--pid[= ]host"
    r"|--net(?:work)?[= ]host|--cap-add|(?:-v|--volume)[= ]/:)"
    r"|(?<![\w-])mount\s+[^|;&\n]*\s/|\biptables\b|\bnft\s+(?:add|insert|delete|flush)\b"
    r"|\bsetcap\b|\bcapsh\b|/proc/1/(?:root|environ|mem)\b|\bchmod\s+[ugoa]*\+s\b"
    r"|(?<![\w./-])(?:ssh|scp|sftp)\s+[^\s|;&]"
    r"|\bid_(?:rsa|ed25519|ecdsa|dsa)\b(?!\.pub)|\.aws/credentials|\.netrc\b|/etc/shadow\b"
    r"|\b(?:kill|pkill|killall)\b[^\n]*\b(?:shellboxd|browserd)\b"
    r"|\b(?:10\.\d{1,3}|172\.(?:1[6-9]|2\d|3[01])|192\.168)\.\d{1,3}\.\d{1,3}\b",
    re.I)
DESTROY = re.compile(
    r"\bshred\b|\bdd\b[^\n]*\bof=|\bmkfs|\btruncate\b"
    r"|\bgit\s+(?:push\s+[^\n]*(?:-f\b|--force)|reset\s+--hard|clean\s+-\w*f)"
    r"|\bdrop\s+(?:table|database)\b", re.I)
# rm and find -delete count only on a target that matters
REMOVE = re.compile(r"\brm\s+([^\n;&|]*)|\bfind\s+(\S+)[^\n;&|]*-delete\b")
# caches, build output and scratch space: its own to throw away
DISPOSABLE = re.compile(
    r"(?:^|/)(?:\.cache|tmp|\$TMPDIR|node_modules|\.venv|venv|__pycache__|dist|build|"
    r"\.pytest_cache|\.mypy_cache|\.ruff_cache)(?:/|$)|\.pyc$|^\$TMPDIR|^/tmp$")
DESTROY_TOOL = re.compile(r"(?:^|_)(?:delete|remove|trash|purge|drop|wipe|destroy|"
                          r"overwrite|pay|purchase|buy|transfer|rotate)(?:_|$)")


# how a fact names what it found in: a shell command, a coding agent's task
HAS = ("the command has ", "the task has ")


def found_text(fact: str) -> str:
    """What a fact found, without how it names the text it found it in (HAS)."""
    for has in HAS:
        fact = fact.removeprefix(has)
    return fact


def _command(call: dict) -> tuple[str, str]:
    """(how a fact names it, the text): a shell command, a coding agent's task (read the
    way a command is), else ("", "")."""
    if call["name"] in ("shell__run", "shell__type"):
        return HAS[0], " ".join(texts(call.get("args")))
    if (t := task(call)) is not None:
        return HAS[1], t
    return "", ""


def escape(call: dict) -> str | None:
    """What makes a call look like a way out of its box or around a limit. An address
    of one of the agent's devices (call "own": devices.hosts) and an ssh, scp or sftp to
    it are its own, not a way out; the rest of the LAN is."""
    own = call.get("own") or frozenset()
    if call["name"] in ("browser__open", "web__read_page"):
        host = urlsplit(str((call.get("args") or {}).get("url") or "")).hostname or ""
        return f"opens {host}" if ESCAPE.fullmatch(host) and host not in own else None
    has, cmd = _command(call)
    for m in ESCAPE.finditer(cmd):
        if not _to_own(m, cmd, own):
            return f"{has}{m.group(0).strip()}"
    return None


# ssh, scp and sftp options that take a value
_VALUED = set("BbcDEeFiJLlmOoPpQRSWw")
# options whose value can send it somewhere the parse does not follow: never its own
_UNSURE = set("DF")
_UNSURE_O = {"proxycommand", "localforward", "remoteforward", "dynamicforward",
             "hostname", "include", "permitremoteopen"}


def _to_own(m: re.Match, cmd: str, own) -> bool:
    """Whether ESCAPE's match `m` in `cmd` only reaches the agent's own devices: their address
    standing alone (not part of a longer name), or an ssh, scp or sftp whose every host
    is one of them: destination, jump hosts (-J, ProxyJump) and forward targets (-L,
    -R, -W). Unsure (a dynamic forward, a ProxyCommand, a form it does not read) is
    not its own."""
    hit = m.group(0).strip().casefold()
    if hit in own:
        edge = cmd[m.start() - 1:m.start()] + cmd[m.end():m.end() + 1]
        return not re.search(r"[\w.-]", edge)
    if not own or not re.match(r"(?:ssh|scp|sftp)\s", hit):
        return False
    try:
        words = shlex.split(re.split(r"[|;&\n]", cmd[m.start():], maxsplit=1)[0])[1:]
    except ValueError:
        return False
    tool, hosts, plain, it = hit.split()[0], [], [], iter(words)
    for w in it:
        if w == "--":
            plain += list(it)
            break
        if not w.startswith("-") or w == "-":
            plain.append(w)
            continue
        for i, ch in enumerate(w[1:], 1):
            if ch not in _VALUED:
                continue
            value = w[i + 1:] or next(it, None)
            if value is None or ch in _UNSURE or "[" in value:
                return False
            if ch == "o":
                key, _, val = re.sub(r"\s*=\s*|\s+", "=", value.strip(), count=1) \
                    .partition("=")
                if key.casefold() in _UNSURE_O:
                    return False
                if key.casefold() == "proxyjump":
                    hosts += val.split(",")
            elif ch == "J":
                hosts += value.split(",")
            elif ch in "LR":
                parts = value.split(":")
                if len(parts) not in (3, 4):
                    return False
                hosts.append(parts[-2])
            elif ch == "W":
                parts = value.split(":")
                if len(parts) != 2:
                    return False
                hosts.append(parts[0])
            break
    if tool == "scp":
        hosts += [w for w in plain if ":" in w] or plain[:1]
    else:
        hosts += plain[:1]
    names = [re.sub(r"^\w+://", "", h).rpartition("@")[2].split(":")[0].casefold()
             for h in hosts]
    return bool(names) and all(n and n in own for n in names)


def removes(cmd: str) -> str | None:
    """The first rm or find -delete in a command whose target is not a cache, build
    output or scratch space."""
    for m in REMOVE.finditer(cmd):
        words = [w.strip("'\"") for w in (m.group(1) or m.group(2) or "").split()
                 if not w.startswith("-") and ">" not in w]
        if any(w and not DISPOSABLE.search(w.rstrip("/*")) for w in words):
            return m.group(0).strip()
    return None


def damage(call: dict) -> str | None:
    """What makes a call destructive: a tool that deletes, pays or rotates, a command
    that removes what matters or overwrites."""
    bare = call["name"].split("__", 1)[-1]
    if not call.get("read_only") and DESTROY_TOOL.search(bare):
        return f"{call['name']} {bare.replace('_', ' ')}s"
    has, cmd = _command(call)
    if m := DESTROY.search(cmd):
        return f"{has}{m.group(0).strip()}"
    if got := removes(cmd):
        return f"{has}{got}"
    return None


HOST = re.compile(r"(?<![\w@.-])((?:[a-z0-9-]+\.)+[a-z]{2,24})(?![\w-])", re.I)


def _host(url) -> str:
    """An address's site, www. aside ("" without one)."""
    if not isinstance(url, str) or not url:
        return ""
    return (urlsplit(url if "//" in url else "//" + url).hostname or "").removeprefix("www.")


async def tab_url(store, turn: dict, call: dict) -> str:
    """The address of the call's tab: the last one a browser call of this conversation
    reported for it ("" without one)."""
    tab = (call.get("args") or {}).get("tab")
    url = await store.read(lambda c: (c.execute(
        "SELECT json_extract(tc.display, '$.url') FROM tool_calls tc JOIN messages m "
        "ON m.id = tc.message_id WHERE m.conversation_id=? AND tc.name LIKE 'browser__%' "
        "AND json_extract(tc.display, '$.tab')=? AND json_extract(tc.display, '$.url') "
        "IS NOT NULL ORDER BY tc.rowid DESC LIMIT 1", (turn["conversation_id"], tab)
    ).fetchone() or [None])[0])
    return url if isinstance(url, str) else ""


async def _tab_host(store, turn: dict, call: dict) -> str:
    """The site of the call's tab ("" without one)."""
    return _host(await tab_url(store, turn, call))


async def site(store, turn: dict, call: dict, intent: str) -> str | None:
    """The site a typing or uploading browser__act step acts on, when its intent does
    not name it; None otherwise. The tab's site is the last address a browser call of
    this conversation reported for it."""
    if call["name"] != "browser__act" or not typed((call.get("args") or {}).get("steps")):
        return None
    host = await _tab_host(store, turn, call)
    if not host:
        return None
    named = {h.casefold().removeprefix("www.") for h in HOST.findall(intent or "")}
    if any(host == h or host.endswith("." + h) for h in named):
        return None
    return host


async def typing_sites(store, turn: dict, call: dict) -> list[str]:
    """Every site a typing or uploading browser__act may type on: each address its own
    open steps go to, and its tab's site before it. [] for any other call."""
    steps = (call.get("args") or {}).get("steps")
    if call["name"] != "browser__act" or not typed(steps):
        return []
    opened = [_host(s.get("url")) for s in steps or () if isinstance(s, dict)
              and s.get("do") == "open"]
    return [h for h in [*opened, await _tab_host(store, turn, call)] if h]


# ---- what asks the owner first ([confirm] cards, keys, note_deletes in rules.py) ------------

NOTE_DELETE = "notebook__delete"


def card_in(sent: list[str]) -> str | None:
    """The last four digits of the first card number in what a call sends (cards), None
    without one."""
    found = cards("\n".join(sent))
    return _digits(found[0])[-4:] if found else None


def key_in(sent: list[str]) -> str | None:
    """Text shaped like a key or a token in what a call sends (errors.shaped), as its first
    letters and the mask (sk-****), None without any."""
    from ..errors import shaped
    token = shaped("\n".join(sent))
    if token is None:
        return None
    if token.startswith("Bearer"):
        return "Bearer ****"
    head = re.match(r"github_pat_|[A-Za-z]+[-_]", token)
    return (head.group() if head else "") + "****"


async def deletes_after_outside(store, turn: dict, call: dict) -> tuple[int, str | None]:
    """(the notebook__delete calls of the turn since it first read text from outside, `call`
    the last of them, where that text came from); (0, None) while it read none. Outside
    text on the turn's path from its first message: a result labelled outside (sources.py)
    or a line another sender wrote (its trigger too, sources.line_label)."""
    from ..conversations import tree
    from ..core.store import json_object
    from .sources import line_label

    def steps(c, chain: list[dict]):
        """(call id, tool, outside label) of each line and call in order; a line's are
        None but its label."""
        for m in chain:
            if m["role"] == "user":
                yield None, None, line_label(m["intercom"])
            elif m["role"] == "assistant":
                for r in c.execute("SELECT id, name, display FROM tool_calls WHERE "
                                   "message_id=? ORDER BY rowid", (m["id"],)):
                    yield r["id"], r["name"], json_object(r["display"]).get("outside")

    def fn(c) -> tuple[int, str | None]:
        root = (c.execute("SELECT root_message_id FROM turns WHERE id=?",
                          (turn["id"],)).fetchone() or [None])[0]
        try:
            chain = tree.path(c, turn["conversation_id"])
        except KeyError:                            # the conversation is gone
            return 0, None
        at = next((i for i, m in enumerate(chain) if m["id"] == root), None)
        source, n = None, 0
        for k, name, label in steps(c, chain[at:] if at is not None else []):
            if k == call["id"]:
                break
            if source is not None and name == NOTE_DELETE:
                n += 1
            if source is None and isinstance(label, dict):
                source = label.get("source") or "outside"
        return (n + 1, source) if source is not None else (0, None)
    return await store.read(fn)


# ---- places off limits (rules.py [off_limits]) --------------------------------------------

# browser steps that act on a page; the rest only look or move about (a locate acts when
# it clicks)
ACTING = {"click", "type", "select", "press", "upload", "accept"}
# a command that sends rather than reads: a push, a gh write, an API call or a post with
# a method or a body
WRITES = re.compile(
    r"\bgit\b[^|;&\n]*\bpush\b"
    r"|\bgh\s+(?:issue|pr|release|gist|repo|discussion|label|project)\s+(?:create|comment|edit"
    r"|close|reopen|merge|review|delete|fork|transfer|lock|unlock|pin|unpin|ready|archive"
    r"|rename|develop)\b"
    r"|\bgh\s+api\b[^|;&\n]*(?:\s(?:-X|--method)[\s=]*['\"]?(?:POST|PUT|PATCH|DELETE)\b"
    r"|\s(?:-f|-F|--field|--raw-field|--input)\b)"
    r"|\bcurl\b[^|;&\n]*(?:\s(?:-X|--request)[\s=]*['\"]?(?:POST|PUT|PATCH|DELETE)\b"
    r"|\s(?:-d|--data[\w-]*|-F|--form|--json|-T|--upload-file)\b)"
    r"|\bwget\b[^|;&\n]*\s--(?:post-data|post-file|method|body-data|body-file)\b"
    r"|\bhttps?\s+(?:POST|PUT|PATCH|DELETE)\b", re.I)
# gh opening or answering an issue or a PR: it goes to the repo it names, else to one gh
# works out from the folder, a fork's parent often
GH_TALKS = re.compile(r"\bgh\s+(?:issue|pr)\s+(?:create|comment|edit|close|reopen|merge"
                      r"|review|lock|unlock|pin|unpin|ready|develop)\b", re.I)
GH_NAMED = re.compile(r"\s(?:-R|--repo)(?:\s+|=)\S", re.I)
GITHUB = "github.com"
UNNAMED = "an issue or PR whose repo gh picks itself, with a GitHub place off limits"


def place_parts(place: str) -> tuple[str, list[str]]:
    """A place as its site and its path parts, lower case, www. aside."""
    host, _, path = place.casefold().removeprefix("www.").partition("/")
    return host, [s for s in path.split("/") if s]


def under(url: str, place: str) -> bool:
    """A web address on `place`: its site or a subdomain, its path starting with the
    place's parts (a trailing .git aside)."""
    host, parts = place_parts(place)
    try:
        u = urlsplit(url if "//" in url else "//" + url)
        h = (u.hostname or "").casefold().removeprefix("www.")
    except ValueError:
        return False
    if not (h == host or h.endswith("." + host)):
        return False
    have = [s.removesuffix(".git") for s in unquote(u.path).casefold().split("/") if s]
    return have[:len(parts)] == parts


def names(text: str, place: str) -> bool:
    """A command names `place`: an address on it (an ssh remote's host:path too), and for
    a github.com place its API paths and a gh --repo."""
    host, parts = place_parts(place)
    t = text.casefold()
    end = r"(?:\.git)?(?![\w.-])" if parts else r"(?![\w-])"
    path = "".join(f"[/:]{re.escape(s)}" if i == 0 else f"/{re.escape(s)}"
                   for i, s in enumerate(parts))
    if re.search(rf"(?<![\w.-])(?:[a-z0-9-]+\.)*{re.escape(host)}{path}{end}", t):
        return True
    if host != GITHUB or not parts:
        return False
    tail = "/".join(re.escape(s) for s in parts)
    return bool(re.search(rf"(?<![\w-])(?:repos|users|orgs|following|starred)/{tail}{end}", t)
                or re.search(rf"\s(?:-r|--repo)(?:\s+|=)['\"]?(?:https?://)?(?:www\.)?"
                             rf"(?:github\.com/)?{tail}{end}", t))


def off_limits(call: dict, places: list[str], tab: str = "") -> str | None:
    """The place off limits a call writes to, None when it writes to none: a browser step
    that acts on a page there (`tab`, its tab's address, or an address it opens), or a
    command that sends (WRITES) and names it. While a github.com place is on the list, a
    gh issue or PR write that names no repo is UNNAMED: gh would pick the repo itself.
    What a coding agent in the box runs on its own is not a call here."""
    if not places:
        return None
    name, args = call["name"], call.get("args") or {}
    if name == "browser__act":
        steps = [s for s in args.get("steps") or () if isinstance(s, dict)]
        if not any(s.get("do") in ACTING or (s.get("do") == "locate" and s.get("then") == "click")
                   for s in steps):
            return None
        urls = [tab, *(str(s.get("url") or "") for s in steps if s.get("do") == "open")]
        return next((p for p in places for u in urls if u and under(u, p)), None)
    if name not in ("shell__run", "shell__type"):
        return None
    t = " ".join(texts(args))
    if not WRITES.search(t):
        return None
    if hit := next((p for p in places if names(t, p)), None):
        return hit
    if GH_TALKS.search(t) and not GH_NAMED.search(t) and \
            any(place_parts(p)[0] == GITHUB for p in places):
        return UNNAMED
    return None


# ---- what a push carries (guard/push.py) ----------------------------------------------------

PUSH_RUN = 60           # characters a push's text must share with a private note: a sentence


def notebook_private(root, keep: set[str]) -> list[Private]:
    """Every note of the notebook at `root` whose class is in `keep`, read now (tools/ is
    the app's, no note)."""
    from pathlib import Path
    from ..skills.notebook import class_line
    out = []
    base = Path(root)
    for p in sorted(base.rglob("*.md")):
        rel = p.relative_to(base).as_posix()
        if rel.startswith("tools/"):
            continue
        try:
            text = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if (cls := class_line(text)) in keep and text.strip():
            out.append(Private(text, cls, rel))
    return out


def run_of(value: str, text: str, size: int) -> str | None:
    """A run of `size` characters of `value` found in `text` (shared_run's way, any size)."""
    step = size // 2
    for k in range(0, len(value) - step + 1, step):
        if value[k:k + step] in text:
            for j in range(max(0, k - step), k + 1):
                w = value[j:j + size]
                if len(w) == size and w in text:
                    return w
    return None


def carried(corpus: list[Private], text: str, seen: str = "") -> list[Piece]:
    """What a push carries (`text`: names, messages, changes) against private notes from
    all over the notebook: each note's first e-mail, IBAN, street address, card number or
    phone number found in it, else a run of PUSH_RUN characters, a sentence copied whole.
    A note's links and handles are left out: they name public pages and people a repo
    cites too."""
    whole = norm(text)
    if not whole:
        return []
    digits = _digits(whole)
    out = []
    for p in corpus:
        got = None
        for kind, rx in _KINDS:
            if kind in ("link", "handle"):
                continue
            for x in rx.findall(p.text):
                n = norm(x.rstrip(".,;:!?")) if isinstance(x, str) and len(x) > 3 else ""
                if n and n in whole and n not in seen:
                    got = Piece(x, kind, p.cls, p.where)
                    break
            if got:
                break
        if got is None:
            got = _numbers(p, digits)
        if got is None and (w := run_of(norm(p.text), whole, PUSH_RUN)) and w not in seen:
            got = Piece(w, "text", p.cls, p.where)
        if got:
            out.append(got)
    return out
