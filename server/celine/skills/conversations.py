"""The agent's own past conversations in this app: search them, list the newest or a day of
them (of one kind or all), read one (by id, run:<id>, a mission's or a trigger's name),
read one tool call raw, look up who wrote some words first. A whole day fits its context
this way: the day is an index first (one entry per conversation), a read is a slice of
one conversation with each tool call one line, and a raw call is read only when it
matters. A read gives each message as a block with its writer named where it starts
(`block`), so a long message that quotes the other side still says whose it is."""
from __future__ import annotations

import json
import sqlite3
from collections import Counter
import datetime as dt
from typing import Annotated, Literal

import httpx

from ..conversations import store as conversations, tree
from ..core.ids import iso
from ..turns.compact import one_line
from . import ToolContext, ToolResult, guide, knob, parts, tool, described
from ..clock import zone
from .. import attachments as files
from . import quotes
from .gating import NO_TOOL
from ..guard import classify, facts as guard_facts
from ..guard.mark import unclosed
from ..guard.sources import clean
from ..guard.trigger import strings


def block(n: int, at: str, who: str, yours: bool, body: str) -> str:
    """One whole message as the agent reads it back: `<message n="137" at="2026-12-09
    23:08" from="Sam">`, its text, `</message>`, with yours="yes" on its own. A closing
    tag in the text is broken (guard/mark.unclosed), so the text cannot end its block
    early."""
    own = ' yours="yes"' if yours else ""
    return (f'<message n="{n}" at="{at}" from="{clean(who)}"{own}>\n'
            f'{unclosed(body, "message")}\n</message>')


def said_by(who: str, yours: bool) -> str:
    """Who wrote a one-line snippet: "from Sam", "from Tink (yours)"."""
    return f"from {who} (yours)" if yours else f"from {who}"


def sub_agents(c: sqlite3.Connection, cids) -> dict[str, str]:
    """The name of each of `cids` that is a sub-agent's conversation, whose replies are
    that sub-agent's and not the agent's own (skills/quotes.py); the agent's own
    conversations are left out."""
    cids = [x for x in dict.fromkeys(cids) if x]
    if not cids:
        return {}
    return {r[0]: r[1] or "a sub-agent" for r in c.execute(
        f"SELECT id, agent_name FROM conversations WHERE agent_of IS NOT NULL AND id IN "
        f"({','.join('?' * len(cids))})", cids)}


def writer(cfg, role: str, author: str | None, cid: str, subs: dict[str, str],
           here: str | None) -> tuple[str, bool]:
    """Who wrote a message of conversation `cid`, by name, and whether the reader in
    `here` wrote it: the user's name, the agent's for the replies of its own
    conversations, a sub-agent's for its own (`subs`, sub_agents). "you" would read as
    the user, whom the agent calls "you" when it talks."""
    if author == "intercom":
        return "the intercom", False        # an agent, a job, a notice: not the user's words
    if role == "user":
        return cfg.user, False
    if cid in subs:
        return subs[cid], cid == here
    return cfg.substitute("{{name}}"), here not in subs


def _pictures(c: sqlite3.Connection, display: str | None, result_id: str | None) -> int:
    """How many images a stored result took to the model with it (turns/context.py
    calls_wire): its image files and the pictures its display names (`see`). The stored
    text holds none of them."""
    shown = json.loads(display) if display else {}
    n = len(shown.get("see") or ())
    if result_id:
        n += sum(1 for f in files.of_message(c, result_id)
                 if str(f.get("media_type") or "").startswith("image/"))
    return n


def _picture_line(n: int) -> str:
    """The line a read-back puts where a result's images were."""
    return (f"[{'an image' if n == 1 else f'{n} images'} came with this result to the "
            f"model; a read-back holds its text only]")


# Settings, Advanced, read at use (cfg.r)
KNOBS = (
    knob("past_conversations.max_results", "Matches per search", None, 1, 1000, 20,
         "The most matches one search of past conversations brings."),
    knob("past_conversations.snippet_chars", "Snippet length", "characters", 40, 10_000, 240,
         "How much text each match shows around the words found."),
)
READ_TOKENS = 8000          # one read, before the result cap
LISTINGS = "past-conversations"     # the folder in its box home a listing, a read, a call land in
LISTINGS_KEPT = 20          # earlier copies of one file there kept beside it
FRAME = 200                 # a read's head and its earlier: and later: lines
LINE = 120                  # characters of a first or last line in the day's index
LISTED = 50                 # conversations past_conversations__list gives at most
HERE_MOST = 5               # matches in the current conversation a search shows

# a conversation's kind as the agent reads it: chat, mission, run (a Routine's), task (a
# background task, a trigger's), sub-agent
KIND_SQL = ("(CASE WHEN c.agent_of IS NOT NULL THEN 'sub-agent' WHEN c.kind = 'background' "
            "THEN CASE WHEN c.trigger_key LIKE 'run:%' THEN 'run' ELSE 'task' END "
            "ELSE c.kind END)")
Kind = Literal["chat", "mission", "run", "task", "sub-agent"]
KIND_HELP = "Only conversations of this kind: chat, mission, run (a Routine's), task (a " \
            "background task, one per trigger), sub-agent."


# The job a call was handed to (tool_calls tc LEFT JOIN jobs j): the call's own result is the
# line that said the job began, and how it ended and what it brought are the job's. Its result
# whole, as its message brought it (the row keeps the start of it).
JOB_SQL = ("j.id AS job, j.state AS job_state, coalesce((SELECT i.text FROM intercom i, "
           "json_each(i.data, '$.jobs') je WHERE i.kind = 'job' AND je.value = j.id LIMIT 1), "
           "j.result) AS job_result")


def _job(k) -> str:
    """", job 406381a2 failed" after how a call ended, when it was handed to a job."""
    return f", job {k['job'][:8]} {k['job_state']}" if k["job"] else ""


def _kept_class(r, chat: str) -> str | None:
    """The class of a call read again: the class its result had when it ran (a web page's
    public, a note's its own, a video list's none) and its arguments', the words the model
    wrote in that chat, so the chat's class (`chat`), unless there are none or they went
    out with the call (facts.SENT_OUT). A failed call's error or a job's result can repeat
    its arguments: they take the chat's class too. Once every call read again took its
    chat's class, and a film's title from a video list read back stopped a web search."""
    if r["state"] == "ok" and not r["job"]:
        ran = json.loads(r["display"] or "{}").get("class")
    else:
        ran = chat
    try:
        said = any(s.strip() for s in strings(json.loads(r["arguments"] or "{}")))
    except ValueError:
        said = bool((r["arguments"] or "").strip())
    words = chat if said and r["name"] not in guard_facts.SENT_OUT else None
    return guard_facts.strictest([ran, words])


def _named(name: str) -> str:
    """A call's stored name on one line: a control character in it as its escape (a model
    ended a name with a newline, which split its day's row in two, bug 147), so the name
    shows as it was sent and a row stays one line."""
    return "".join(ch if ch.isprintable() else repr(ch)[1:-1] for ch in name)


def _call_name(k) -> str:
    """A call's name as _named shows it, with " (no such tool)" after it when the call
    was refused for naming a tool that does not exist: the name stays as it was sent, and
    the row says that call never ran (bug 171)."""
    gone = k["state"] == "error" and (k["result"] or "").startswith(NO_TOOL.format(name=k["name"]))
    return _named(k["name"]) + (" (no such tool)" if gone else "")


def _calls(calls: list[dict]) -> str:
    """"5 tool calls (3 shell__run, notebook__read, web__search), 1 failed (shell__run)"."""
    names = Counter(_call_name(c) for c in calls)
    failed = [c for c in calls if c["state"] in ("error", "interrupted")]
    out = f"{len(calls)} tool calls"
    if names:
        out += f" ({', '.join(f'{n} {k}' if k > 1 else n for n, k in names.most_common())})"
    if failed:
        out += f", {len(failed)} failed ({', '.join(_call_name(c) for c in failed)})"
    return out


def _items(c: sqlite3.Connection, cid: str) -> list[dict]:
    """The conversation's active path as it reads it: one item per user message and
    per answer with words or tools, numbered from 1, each with its tool calls."""
    chain = tree.path(c, cid)
    ids = [m["id"] for m in chain if m["role"] == "assistant"]
    calls: dict[str, list[dict]] = {}
    if ids:
        marks = ",".join("?" * len(ids))
        for r in c.execute(
                f"SELECT tc.id, tc.message_id, tc.name, tc.state, tc.arguments, "
                f"tc.display, tc.result_message_id, m.content AS result, {JOB_SQL} "
                f"FROM tool_calls tc LEFT JOIN messages m ON m.id = tc.result_message_id "
                f"LEFT JOIN jobs j ON j.id = tc.job_id WHERE tc.message_id IN ({marks}) "
                f"ORDER BY tc.rowid", ids):
            calls.setdefault(r["message_id"], []).append(
                {**dict(r), "pictures": _pictures(c, r["display"], r["result_message_id"])})
    out: list[dict] = []
    for m in chain:
        mine = calls.get(m["id"], []) if m["role"] == "assistant" else []
        if m["role"] in ("user", "assistant") and ((m["content"] or "").strip() or mine):
            out.append({"n": len(out) + 1, "message": m, "calls": mine})
    return out


DRAFT = "(a draft, not a source)"
CUT = ("failed", "interrupted", "aborted")


def _ended(c: sqlite3.Connection, cid: str, key: str | None) -> str:
    """How a conversation ended, when that makes its words a draft: a run's is "run World
    news, failed: Stopped at its time limit of 3 hours. (a draft, not a source)" (or "..., done";
    a run that wrote nothing gets no draft mark). Any other one whose last turn ended
    failed, interrupted or aborted is "last turn failed", no more: a chat the user
    stopped holds their words and its own, real ones (such chats can be whole talks). "" for
    the rest."""
    last = c.execute("SELECT state FROM turns WHERE conversation_id=? "
                     "ORDER BY created_at DESC LIMIT 1", (cid,)).fetchone()
    cut = bool(last and last["state"] in CUT)
    parts = (key or "").split(":")
    if len(parts) == 2 and parts[0] == "run":
        run = c.execute("SELECT label, state, error FROM runs WHERE id=?",
                        (parts[1],)).fetchone()
        if run is not None:
            how = f"failed: {run['error']}" if run["state"] == "failed" else run["state"]
            wrote = c.execute("SELECT 1 FROM messages WHERE conversation_id=? AND "
                              "role='assistant' AND content != '' LIMIT 1", (cid,)).fetchone()
            # a run that died on a 502 before a word has nothing to call a draft
            draft = f" {DRAFT}" if wrote and (cut or run["state"] == "failed") else ""
            return f"run {run['label']}, {how}{draft}"
    return f"last turn {last['state']}" if cut else ""


def _archived(row, lock: bool) -> str:
    """", archived" after the id of a conversation the user archived, while that locks
    it (`lock`, conversations/store.lock_archived): its tasks are not its own to pick up."""
    return ", archived" if lock and row["archived_at"] else ""


def _in_box(name: str, what: str, subject: str, kept: str = "") -> str:
    """The line a result ends with once its text is in its box at
    ~/past-conversations/<name>.txt, with `kept` the copy of the file it replaced."""
    kept = f"; the {what} it replaced is kept at ~/{kept}" if kept else ""
    return f"\n[{subject} is in your box at ~/{LISTINGS}/{name}.txt{kept}]"


def _box_room(cfg, name: str, what: str, subject: str) -> int:
    """Tokens a result keeps for the line _to_box adds, at its longest (the copy it
    replaced named too); 0 with no shellbox."""
    from .. import shellbox
    from ..backends import tokens
    if not shellbox.url(cfg):
        return 0
    copy = f"{LISTINGS}/{name}@20260101T000000Z-99.txt"
    return tokens.estimate(_in_box(name, what, subject, copy), "tool") + 1


async def _to_box(cfg, text: str, name: str, what: str, subject: str,
                  origin: str = "") -> str:
    """A result's body into its box at ~/past-conversations/<name>.txt, for a command to
    count or search its bytes: a day's whole listing, a read's slice, a raw call. One there
    with other bytes is kept beside it as <name>@<when it was written, UTC>.txt, the newest
    LISTINGS_KEPT of them, so work built on an earlier one can still be checked against its
    bytes (bug 164); the same bytes leave it as it is. `what` names the text in the line
    ("listing"), `subject` is the line's words before "is in your box"; `origin` tags the
    file with where an outside call's text came from, for the guard (box_files.put).
    -> the line the result ends with; "" with no shellbox."""
    from .. import box_files, shellbox
    if not shellbox.url(cfg):
        return ""
    try:
        put = await box_files.put(cfg, text.encode(), f"{LISTINGS}/{name}.txt",
                                  origin=origin, keep=LISTINGS_KEPT)
    except httpx.HTTPError:
        return f"\n[the {what} did not reach your box: the shellbox is not reachable]"
    except RuntimeError as e:
        return f"\n[the {what} did not reach your box: {e}]"
    return _in_box(name, what, subject, put.get("kept") or "")


class PastConversations:
    name = "past_conversations"
    guide = guide("past_conversations")
    description = described()

    def __init__(self, cfg):
        self.cfg = cfg

    async def message_context(self, ctx: ToolContext, message: dict):
        """The quote check at the end of a message the user typed: the words its reply
        before it gave the user that it wrote itself (skills/quotes.py). Only the agent
        reads it; the chat shows nothing."""
        user, tz = self.cfg.user, zone(self.cfg)

        def fn(c: sqlite3.Connection) -> list[str]:
            r = c.execute("SELECT author FROM messages WHERE id=?", (message["id"],)).fetchone()
            if r is None or r[0] != "user":
                return []           # "you" in its reply is the user only where they typed
            return [quotes.line(c, m, user, tz, "in your last reply")
                    for m in quotes.of_reply(c, message["id"], user)]
        lines = await ctx.store.read(fn)
        if not lines:
            return None
        return "\n".join([quotes.HEAD, *lines]), {"quotes": len(lines)}

    def _at(self, iso: str | None, fmt: str = "%Y-%m-%d %H:%M") -> str:
        """A stored UTC time in the app's time zone, as list_day takes days."""
        if not iso:
            return ""
        return dt.datetime.fromisoformat(iso).astimezone(zone(self.cfg)).strftime(fmt)

    @tool()
    async def search(
        self,
        ctx: ToolContext,
        query: Annotated[str, "The words. FTS5 syntax works: quotes, OR, prefix*."],
        limit: Annotated[int | None, "The most matches, default 20."] = None,
    ) -> ToolResult:
        """Search your earlier conversations with {{username}} in this app, by word search,
        and the earlier messages of this one, each with its message number. Do not use it
        for their WhatsApp or Discord chats: use chat_archive. Returns: one line per match:
        date, title, conversation id, who wrote it ("from {{username}}", or "from {{name}}
        (yours)" for your own), snippet; then this conversation's matches. An archived
        conversation is over: leave its tasks."""
        most = int(self.cfg.r("past_conversations.max_results"))
        n = min(int(limit or most), most)
        chars = int(self.cfg.r("past_conversations.snippet_chars"))
        tokens_ = max(8, min(64, chars // 5))
        hits = await conversations.search(
            ctx.store, query, exclude=ctx.conversation_id, limit=n, snippet_tokens=tokens_)
        here = await self._here(ctx, query, tokens_)
        if not hits:
            return ToolResult(content="\n".join(
                [f"No earlier conversation contains {query!r}. For their chats, use the "
                 f"Messages archive."] + (here or ["Nor does this conversation."])),
                display={"hits": 0})
        lines = []
        here_ = ctx.conversation_id
        lock, cls, subs = await ctx.store.read(lambda c: (
            conversations.lock_archived(c), classify.of(c, [h["conversation_id"] for h in hits]),
            sub_agents(c, [*(h["conversation_id"] for h in hits), here_])))
        for h in hits:
            day = self._at(h["created_at"], "%Y-%m-%d")
            who = writer(self.cfg, h["role"], h["author"], h["conversation_id"], subs, here_)
            lines.append(f"[{day}] {h['title'] or 'Untitled'} (conversation "
                         f"{h['conversation_id'][:8]}{_archived(h, lock)}), "
                         f"{said_by(*who)}: ...{h['snippet']}...")
        return ToolResult(content="\n".join(lines + here),
                          display={"hits": len(hits), "class": cls})

    async def _here(self, ctx: ToolContext, query: str, snippet_tokens: int) -> list[str]:
        """This conversation's matches, each with its number as past_conversations__read
        counts (an older part may be in your context only as a summary), or [] for none."""
        cid = ctx.conversation_id
        if not cid:
            return []
        hits = await conversations.search(ctx.store, query, limit=HERE_MOST,
                                          snippet_tokens=snippet_tokens, within=cid)
        if not hits:
            return []
        numbers, subs = await ctx.store.read(lambda c: (
            {i["message"]["id"]: i["n"] for i in _items(c, cid)}, sub_agents(c, [cid])))
        out = ["This conversation holds it:"]
        for h in sorted(hits, key=lambda h: numbers.get(h["message_id"], 0)):
            n = numbers.get(h["message_id"])
            if n is None:
                continue
            who = writer(self.cfg, h["role"], h["author"], cid, subs, cid)
            out.append(f"#{n} {self._at(h['created_at'])} {said_by(*who)}: "
                       f"...{h['snippet']}... (past_conversations__read(conversation=\"{cid[:8]}\", "
                       f"start={n}))")
        return out if len(out) > 1 else []

    @tool()
    async def list_day(
        self,
        ctx: ToolContext,
        date: Annotated[str, "The day, such as 2026-01-09, in the app's time zone."],
        kind: Annotated[Kind | None, KIND_HELP] = None,
    ) -> ToolResult:
        """Every conversation of yours with messages on one day, as an index: id, kind,
        title, the message numbers of that day, turns, the tool calls with their names
        and the ones that failed, a run's try with its outcome (a failed one is a draft,
        not a source), a last turn that failed or was cut, the first and the last line,
        each after who wrote it ("from {{username}}", or "from {{name}} (yours)").
        The current conversation is left out of the list, and one line after it counts its
        turns and tool calls of that day. An archived one is marked: it is over, read it
        and leave its tasks. Read one further with past_conversations__read. The whole
        listing also lands in your shellbox at ~/past-conversations/<date>[-<kind>].txt,
        the bytes of this result before its last line, for a command to count or search;
        an earlier listing there with other bytes is kept beside it as
        <date>[-<kind>]@<when it was written, UTC>.txt, the newest 20."""
        try:
            day = dt.date.fromisoformat(str(date).strip())
        except ValueError:
            return ToolResult(content=f"{date!r} is not a day. Use 2026-01-09.",
                              is_error=True)
        tz = zone(self.cfg)
        lo, hi = (iso(dt.datetime.combine(d, dt.time(), tz))
                  for d in (day, day + dt.timedelta(days=1)))
        here = ctx.conversation_id
        rows, mine, lock = await ctx.store.read(lambda c: (
            self._day(c, lo, hi, here, kind), self._mine(c, lo, hi, here, kind),
            conversations.lock_archived(c)))
        of = f" {kind}" if kind else ""
        box = f"{day}{f'-{kind}' if kind else ''}"
        if not rows and mine is None:
            text = f"No{of} conversation of yours has messages on {day}."
            return ToolResult(content=text + await _to_box(
                self.cfg, text, box, "listing", "the whole listing, 0 conversations,"))
        out = [f"{day}: {len(rows)} conversation{'s' if len(rows) != 1 else ''}" if rows
               else f"{day}: no other{of} conversation of yours has messages then"]
        for r in rows:
            line = (f"- {r['id'][:8]} {r['kind']} \"{r['title'] or 'Untitled'}\""
                    f"{_archived(r, lock)}: #{r['first']} to #{r['last']}, {r['turns']} turns, "
                    f"{_calls(r['calls'])}")
            if r["ended"]:
                line += f", {r['ended']}"
            out += [line, f"  first{r['first_line']}", f"  last{r['last_line']}"]
        if mine is not None:
            out.append(f"- this conversation, left out of the list: {mine['turns']} turns, "
                       f"{_calls(mine['calls'])}")
        text = "\n".join(out)
        saved = await _to_box(self.cfg, text, box, "listing", f"the whole listing, {len(rows)} "
                              f"conversation{'s' if len(rows) != 1 else ''},")
        from ..backends import tokens
        # counted as the result backstop counts a tool result (turns/tools.py _capped), so
        # the backstop never cuts rows out of its middle; the line naming the box's copy
        # keeps its room
        budget = int(ctx.max_output_tokens or READ_TOKENS) - \
            (tokens.estimate(saved, "tool") + 1 if saved else 0)
        cut, shown, total = tokens.cut_to(text, budget, "tool")
        if shown < total:
            def note(listed: int) -> str:
                left = f"{len(rows) - listed} of the day's {len(rows)}{of} conversations " \
                       f"did not fit"
                return f"\n[{left}]" if kind else \
                    f"\n[{left}: list the day one kind at a time with kind]"
            cut, _, _ = tokens.cut_to(text, budget - tokens.estimate(note(0), "tool") - 1,
                                      "tool")
            cut += note(sum(1 for ln in cut.splitlines()
                            if ln.startswith("- ") and not ln.startswith("- this conversation")))
        return ToolResult(content=cut + saved,
                          display={"day": str(day), "conversations": len(rows)})

    @tool()
    async def list(
        self,
        ctx: ToolContext,
        kind: Annotated[Kind | None, KIND_HELP] = None,
        limit: Annotated[int, f"How many, at most {LISTED}."] = 10,
    ) -> ToolResult:
        """Your newest conversations by their last activity, of every kind or one.
        Returns: one line each: id, kind, title, when it started and when it last moved,
        a mission's status, a run's outcome, a last turn that failed or was cut, and its
        last line after who wrote it ("from {{username}}", or "from {{name}} (yours)").
        The current conversation is left out. An archived one is marked: it is over, read
        it and leave its tasks. Read one with past_conversations__read."""
        from ..conversations.store import last_said
        n = min(max(int(limit or 10), 1), LISTED)
        here = ctx.conversation_id

        def fn(c):
            rows = c.execute(
                f"SELECT c.id, c.title, {KIND_SQL} AS kind, c.trigger_key, c.created_at, "
                "c.updated_at, c.archived_at, c.active_leaf_id, mi.status FROM conversations c "
                "LEFT JOIN missions mi ON mi.conversation_id = c.id WHERE c.id != ? AND "
                f"c.trashed_at IS NULL AND {KIND_SQL} = coalesce(?, {KIND_SQL}) AND "
                "c.active_leaf_id IS NOT NULL ORDER BY c.updated_at DESC, c.id DESC LIMIT ?",
                (here, kind, n)).fetchall()
            return [{**dict(r), "ended": _ended(c, r["id"], r["trigger_key"]),
                     "last": last_said(c, r["active_leaf_id"])} for r in rows], \
                conversations.lock_archived(c), sub_agents(c, [*(r["id"] for r in rows), here])
        rows, lock, subs = await ctx.store.read(fn)
        if not rows:
            return ToolResult(content=f"No {kind + ' ' if kind else ''}conversations yet.",
                              display={"conversations": 0})
        lines = []
        for r in rows:
            facts = [f"started {self._at(r['created_at'])}", f"last {self._at(r['updated_at'])}"]
            facts += [f"mission {r['status'].replace('_', ' ')}"] if r["status"] else []
            facts += [r["ended"]] if r["ended"] else []
            said, last = r["last"], ""
            if said and said["line"]:
                who = writer(self.cfg, said["role"], said["author"], r["id"], subs, here)
                last = f"\n  last, {said_by(*who)}: {said['line']}"
            lines.append(f"- {r['id'][:8]} {r['kind']} \"{r['title'] or 'Untitled'}\""
                         f"{_archived(r, lock)}: {', '.join(facts)}" + last)
        return ToolResult(content=self.cfg.substitute("\n".join(lines)),
                          display={"conversations": len(rows)})

    def _mine(self, c: sqlite3.Connection, lo: str, hi: str, here: str,
              kind: str | None) -> dict | None:
        """The current conversation's turns and tool calls between lo and hi, None when it
        has no message then or is not of `kind`."""
        if kind and (c.execute(f"SELECT {KIND_SQL} FROM conversations c WHERE c.id = ?",
                               (here,)).fetchone() or [None])[0] != kind:
            return None
        items = [i for i in _items(c, here) if lo <= i["message"]["created_at"] < hi]
        if not items:
            return None
        turns = c.execute("SELECT count(*) FROM turns WHERE conversation_id = ? AND "
                          "created_at >= ? AND created_at < ?", (here, lo, hi)).fetchone()[0]
        return {"turns": turns, "calls": [k for i in items for k in i["calls"]]}

    def _day(self, c: sqlite3.Connection, lo: str, hi: str, here: str,
             kind: str | None = None) -> list[dict]:
        out = []
        rows = c.execute(
            f"SELECT c.id, c.title, {KIND_SQL} AS kind, c.trigger_key, c.archived_at "
            "FROM messages m JOIN conversations c ON c.id = m.conversation_id "
            "WHERE m.created_at >= ? AND m.created_at < ? "
            "AND m.role IN ('user', 'assistant') AND c.id != ? "
            f"AND c.trashed_at IS NULL AND {KIND_SQL} = coalesce(?, {KIND_SQL}) "
            "GROUP BY c.id "
            "ORDER BY min(m.created_at)", (lo, hi, here, kind)).fetchall()
        subs = sub_agents(c, [*(r["id"] for r in rows), here])
        for r in rows:
            items = [i for i in _items(c, r["id"])
                     if lo <= i["message"]["created_at"] < hi]
            if not items:
                continue                      # that day's messages are off the path
            said = [i for i in items if (i["message"]["content"] or "").strip()]
            turns = c.execute("SELECT count(*) FROM turns WHERE conversation_id = ? AND "
                              "created_at >= ? AND created_at < ?",
                              (r["id"], lo, hi)).fetchone()[0]

            def line(i, cid=r["id"]) -> str:
                m = i["message"]
                who = writer(self.cfg, m["role"], m["author"], cid, subs, here)
                return f", {said_by(*who)}: {one_line(m['content'], LINE)}"
            out.append({**dict(r), "first": items[0]["n"], "last": items[-1]["n"],
                        "ended": _ended(c, r["id"], r["trigger_key"]),
                        "turns": turns, "calls": [k for i in items for k in i["calls"]],
                        "first_line": line(said[0]) if said else ": (tools only)",
                        "last_line": line(said[-1]) if said else ": (tools only)"})
        return out

    async def _find(self, ctx: ToolContext, key: str):
        """The conversation `key` names: run:<id> (a Routine's run), a mission's name, a
        trigger's name (its background task), else the start of a conversation id."""
        key = str(key or "").strip()
        cols = ("SELECT id, title, created_at, archived_at, trigger_key FROM conversations "
                "WHERE trashed_at IS NULL AND ")

        def fn(c):
            if key.lower().startswith("run:"):
                return c.execute(cols + "id IN (SELECT conversation_id FROM runs WHERE id "
                                 "LIKE ? || '%') LIMIT 2", (key[4:].strip(),)).fetchall()
            name = " ".join(key.split())          # a mission's name, as missions__list shows it
            ids = [r[0] for r in c.execute(
                "SELECT m.conversation_id FROM missions m JOIN conversations c ON c.id = "
                "m.conversation_id WHERE c.trashed_at IS NULL AND (lower(m.name) = lower(?) "
                "OR lower(c.title) = lower(?))",
                (name, name))] or [
                r[0] for r in c.execute("SELECT id FROM conversations WHERE trigger_key = ?",
                                        (f"trigger:{key}",))]
            if ids:
                return c.execute(cols + f"id IN ({','.join('?' * len(ids))}) LIMIT 2",
                                 ids).fetchall()
            return c.execute(cols + "id LIKE ? || '%' LIMIT 2", (key,)).fetchall()
        rows = await ctx.store.read(fn) if key else []
        if len(rows) == 1:
            return rows[0], None
        what = "matches more than one conversation" if rows else "names no conversation"
        return None, ToolResult(
            content=f"{key!r} {what}. It takes a conversation id (past_conversations__list, "
                    f"past_conversations__search, past_conversations__list_day), run:<id> "
                    f"(routines__read), a mission's name (missions__list) or a trigger's "
                    f"name (routines__list).", is_error=True)

    @tool()
    async def read(
        self,
        ctx: ToolContext,
        conversation: Annotated[str, "A conversation id (8 characters are enough), "
                                     "run:<id> for a Routine's run, a mission's name, or "
                                     "a trigger's name for its background task."],
        start: Annotated[int | None, "The first message number to read, reading on from "
                                     "it. Left out: the end of the conversation, read "
                                     "back from `end`."] = None,
        end: Annotated[int | None, "The last message number to read. The `earlier:` line "
                                   "gives it."] = None,
        tools: Annotated[Literal["names", "full"], "names: each tool call one line with "
                         "its id and how it ended. full: with its arguments and its "
                         "result."] = "names",
    ) -> ToolResult:
        """Read one earlier conversation in order: {{username}}'s messages, your answers,
        and the tools you used. Each message is one block from <message n="its number"
        at="its time" from="who wrote it"> to </message>, its tool calls inside it; your
        own carry yours="yes". A long one comes in slices: `earlier:` and `later:` lines
        read on. A tool call's id reads it raw with past_conversations__read_tool_call.
        The slice also lands in your shellbox at
        ~/past-conversations/<conversation id>.txt, the bytes of this result before its
        last line, for a command to grep or count."""
        from ..backends import tokens
        conv, wrong = await self._find(ctx, conversation)
        if wrong:
            return wrong
        cid, here = conv["id"], ctx.conversation_id
        box = (cid, "slice", "this slice")                 # its copy in the box (_to_box)
        items, ended, lock, cls, subs = await ctx.store.read(
            lambda c: (_items(c, cid), _ended(c, cid, conv["trigger_key"]),
                       conversations.lock_archived(c), classify.of(c, [cid]),
                       sub_agents(c, [cid, here])))
        lines = [self._item(i, tools, writer(self.cfg, i["message"]["role"],
                                             i["message"]["author"], cid, subs, here))
                 for i in items]
        # counted as the result backstop counts a tool result (turns/tools.py _capped), so
        # the backstop never cuts messages out of a slice's middle; FRAME holds its head
        # and its earlier: and later: lines, `budget` keeps room for the line naming its
        # copy in the box
        budget = min(READ_TOKENS, int(ctx.max_output_tokens or READ_TOKENS)) - \
            _box_room(self.cfg, *box)
        lo = max(1, int(start)) if start else None
        hi = min(len(items), int(end)) if end else len(items)
        picked: list[int] = []
        spent = 0
        order = range(lo, hi + 1) if lo else range(hi, 0, -1)
        for n in order:
            cost = tokens.estimate(lines[n - 1] + "\n", "tool")
            if picked and spent + cost > budget - FRAME:
                break
            picked.append(n)
            spent += cost
        picked.sort()
        out = [f"conversation {cid[:8]}{_archived(conv, lock)}: {conv['title'] or 'Untitled'}, "
               f"started {self._at(conv['created_at'], '%Y-%m-%d')}, {len(items)} messages"
               + (f", {ended}" if ended else "")]
        out += [lines[n - 1] for n in picked] or ["(no messages)"]
        if picked and picked[0] > 1:
            out.append(f"earlier: past_conversations__read(conversation=\"{cid[:8]}\", "
                       f"end={picked[0] - 1})")
        if picked and picked[-1] < len(items):
            out.append(f"later: past_conversations__read(conversation=\"{cid[:8]}\", "
                       f"start={picked[-1] + 1})")
        text, _, _ = tokens.cut_to("\n".join(out), budget, "tool")
        return ToolResult(content=text + await _to_box(self.cfg, text, *box),
                          display={"conversation": cid, "title": conv["title"] or "Untitled",
                                   "messages": len(picked), "class": cls})

    def _item(self, i: dict, tools: str, who: tuple[str, bool]) -> str:
        """One message of a read as its block (`block`), its tool calls inside it."""
        m = i["message"]
        text = (m["content"] or "").strip()
        out = [text] if text else []
        for k in i["calls"]:
            n = k["pictures"]
            out.append(f"    call {k['id']} {_call_name(k)} {k['state']}{_job(k)}"
                       + (f", {'an image' if n == 1 else f'{n} images'} with its result"
                          if n else ""))
            if tools == "full":
                out.append(f"      arguments: {k['arguments']}")
                out.append("      result: " + (k["result"] or "(none)").replace(
                    "\n", "\n      "))
                if first := next((x.strip() for x in (k["job_result"] or "").splitlines()
                                  if x.strip()), ""):
                    out.append(f"      job result, first line: {first}")
                if n:
                    out.append("      " + _picture_line(n))
        return block(i["n"], self._at(m["created_at"]), *who, "\n".join(out))

    @tool()
    async def find_sent(
        self,
        ctx: ToolContext,
        text: Annotated[str, "A piece of the text in its exact words, a line or a few "
                             "words. Capitals and spacing do not matter."],
        conversation: Annotated[str | None, "Left out: this conversation. Else as "
                                            "past_conversations__read takes it."] = None,
    ) -> ToolResult:
        """Check whether a text was ever sent to you. The app keeps every request it
        sent to your model word for word, and everything you wrote. Use it when you
        remember something that you cannot find in the messages, before you treat it as
        something that happened or as something the app put in front of you.
        Example: past_conversations__find_sent(text="can't you even remember the evening")
        Returns: where the text first reached you from (a message, the block the app put
        under it, a tool's result, the summary, your instructions) and when, or that
        nothing sent to you holds it, and where you first wrote it yourself."""
        from ..turns import sent as record
        text = " ".join(str(text or "").split())
        if len(text) < record.MIN:
            return ToolResult(content=f"That is too short to tell apart. Give at least "
                                      f"{record.MIN} characters of the text, in its exact "
                                      f"words.", is_error=True)
        cid = ctx.conversation_id
        if conversation:
            conv, wrong = await self._find(ctx, conversation)
            if wrong:
                return wrong
            cid = conv["id"]
        got = await record.first_sent(ctx.store, cid, text)
        own, part = await ctx.store.read(lambda c: (record.own_first(c, cid, text),
                                                    record.message_part(c, cid, text)))
        at = lambda iso_: self._at(iso_, "%a %-d %b %H:%M")     # noqa: E731
        quoted = f'"{text}"' if len(text) <= 80 else f'"{text[:77]}..."'
        wrote = None
        if own is not None:
            how = {"reply": "your reply", "thinking": "your thinking",
                   "call": f"the arguments of your call {own['name']}"}[own["kind"]]
            wrote = f"at {at(own['at'])}, in {how}"
        first = got["first"]
        origin = first["kinds"][0] if first else None      # the earliest piece that held it
        mine = origin is not None and origin[0] in ("own", "call")
        if not got["searched"]:
            lines = [f"What was sent to you cannot be checked for {quoted}."
                     + (f" You wrote it yourself, first {wrote}." if wrote else "")]
        elif first is None:
            lines = [f"Nothing the app sent you holds {quoted}. You wrote it yourself, first "
                     f"{wrote}." if wrote else
                     f"Nothing the app sent you in this conversation holds {quoted}, and "
                     f"nothing you wrote here does. The match needs the exact words: try a "
                     f"shorter piece if the wording may be off."]
        else:
            still = ("It is still in what is sent to you now." if got["now"] else
                     "It is no longer in what is sent to you.")
            if mine:
                lines = [(f"You wrote {quoted} first yourself: {wrote}. Nothing the app sent "
                          f"you before that holds it." if wrote else
                          f"{quoted} first reached you as your own earlier words, and the "
                          f"reply that wrote it is no longer on this conversation's path."),
                         f"From {at(first['at'])} on the app sent it back to you as your "
                         f"own earlier words. {still}"]
            else:
                lines = [f"The app sent you {quoted}. It first reached you in "
                         f"{self._source(origin, part, at(first['at']), at)}.", still]
                if part is not None and origin[0] not in ("instructions", "summary", "result"):
                    lines.append(await self._number(ctx, cid, part["id"]))
                if origin[0] == "summary":
                    lines.append("A summary can be wrong: past_conversations__read reads the "
                                 "messages it stands for.")
        if not got["searched"]:
            lines.append("The app keeps no request of this conversation any more.")
        else:
            lines.append(f"{got['searched']} requests of this conversation were searched, "
                         f"the oldest from {at(got['oldest'])}."
                         + (f" {got['skipped']} older ones were not." if got["skipped"] else ""))
        return ToolResult(content="\n".join(lines), display={
            "conversation": cid, "sent": first is not None and not mine,
            "own": own is not None})

    @tool()
    async def find_writer(
        self,
        ctx: ToolContext,
        words: Annotated[str, "The words as they were written, a few or a line. Capitals "
                              "and punctuation do not matter."],
    ) -> ToolResult:
        """Look up who first wrote some words in this app, in any conversation or on the
        intercom: {{username}}, you, a sub-agent or someone else, or the tool's result
        that showed them to you. Before you say who said something you are not sure of,
        look it up.
        Example: past_conversations__find_writer(words="try the next one whenever")
        Returns: who wrote them first and where (a conversation's title, its id, the
        message number past_conversations__read takes, the time), and whether
        {{username}} ever wrote words like them."""
        text = " ".join(str(words or "").split())
        n = quotes.norm(text)
        if len(n) < quotes.MIN_CHARS or len(n.split()) < quotes.MIN_WORDS:
            return ToolResult(content=f"That is too short to tell apart. Give at least "
                                      f"{quotes.MIN_WORDS} words and {quotes.MIN_CHARS} "
                                      f"characters, in their exact words.", is_error=True)
        user, tz, here = self.cfg.user, zone(self.cfg), ctx.conversation_id
        before = iso(dt.datetime.now(dt.timezone.utc))

        def fn(c: sqlite3.Connection):
            # what this turn wrote: the call itself and the reply that asks
            asking = {r[0] for r in c.execute(
                "SELECT id FROM messages WHERE turn_id = ? AND role <> 'user'",
                (ctx.turn_id,))}
            first = quotes.written_first(c, n, asking, set(), before)
            like = quotes.users_like(c, n, before)
            # the message that started this turn ("did I ever say ...?") holds the words
            # because it asks about them: it is no source of them, and with nothing written
            # before it, nobody wrote them
            root = (c.execute("SELECT root_message_id FROM turns WHERE id=?",
                              (ctx.turn_id,)).fetchone() or [None])[0]
            if root is not None and first is not None and first["message_id"] == root:
                first = None
            if root is not None and like is not None and like["message_id"] == root:
                like = None

            def at(f: dict) -> str:
                return quotes.place(c, f["at"], f["conversation_id"], f["message_id"],
                                    f["intercom_id"], tz)
            if like is not None and (first is None or like["at"] < first["at"]):
                like_at = f"earlier, in {at(like)}" if first else f"in {at(like)}"
            else:
                like_at = f"later, in {at(like)}" if like else None
            if first is None:
                return None, None, like_at
            if first["who"] == "tool":
                k = c.execute("SELECT id, name FROM tool_calls WHERE result_message_id = ?",
                              (first["message_id"],)).fetchone()
                return "tool", (f"First shown to you by a tool: the result of call {k['id']} "
                                f"({_named(k['name'])}) in {at(first)}." if k else
                                f"First shown to you by a tool's result in {at(first)}."), like_at
            name, yours = self._first_author(c, first, here)
            return first["who"], (f"First written by {name}{' (yours)' if yours else ''} in "
                                  f"{at(first)}."), like_at
        who, said, like_at = await ctx.store.read(fn)
        quoted = f'"{text}"' if len(text) <= 80 else f'"{text[:77]}..."'
        if said is None:
            lines = [f"No message or intercom message in this app holds {quoted}.",
                     f"{user} wrote words like them {like_at}." if like_at else
                     f"Nor did {user} write anything like them. The match needs the exact "
                     f"words: try a shorter piece if the wording may be off."]
        elif who == "user":
            lines = [said]
        else:
            lines = [said, f"{user} wrote words like them {like_at}." if like_at else
                     f"{user} never wrote these words."]
        return ToolResult(content="\n".join(lines), display={"words": text, "who": who})

    def _first_author(self, c: sqlite3.Connection, first: dict,
                      here: str) -> tuple[str, bool]:
        """Who wrote the words quotes.written_first found (not a tool), by name, and
        whether the reader in `here` did: a sub-agent's words are its own, not the
        agent's. Any other sender is named by its stored intercom address, such as
        system:email: intercom/ imports skills/, so skills/ does not import its names."""
        subs = sub_agents(c, [here])
        if first["who"] == "user":
            return self.cfg.user, False
        if first["who"] == "agent":
            return self.cfg.substitute("{{name}}"), here not in subs
        if first["message_id"]:            # a sub-agent's reply, or what the intercom brought
            r = c.execute("SELECT m.role, m.conversation_id, i.from_addr FROM messages m "
                          "LEFT JOIN intercom i ON i.id = m.intercom_id WHERE m.id = ?",
                          (first["message_id"],)).fetchone()
            addr = f"agent:{r['conversation_id']}" if r["role"] == "assistant" else r["from_addr"]
        else:
            addr = (c.execute("SELECT from_addr FROM intercom WHERE id = ?",
                              (first["intercom_id"],)).fetchone() or [None])[0]
        addr = addr or ""
        sub = addr.removeprefix("agent:")
        name = sub_agents(c, [sub]).get(sub) if addr.startswith("agent:") else None
        who = name or (f"the intercom sender {addr}" if addr else "an unknown sender")
        return who, addr == f"agent:{here}"

    async def _number(self, ctx: ToolContext, cid: str, mid: str) -> str:
        """Where the message `mid` is to read: its number on the conversation's path, or that
        it is on an earlier branch, off the path every read and search follows."""
        n = await ctx.store.read(lambda c: next(
            (i["n"] for i in _items(c, cid) if i["message"]["id"] == mid), None))
        if n is None:
            return ("That message is on an earlier branch of the conversation, off the path "
                    "that past_conversations__read and __search follow.")
        return (f"It is message #{n} of the conversation: past_conversations__read("
                f"conversation=\"{cid[:8]}\", start={n}) reads it.")

    def _source(self, kind: tuple[str, str | None], part: dict | None, by: str, at) -> str:
        """Where a text reached it from, in a sentence's words: a piece of a request
        (turns/sent.py find) with the time that request ended (`by`), and for a message
        the stored part that held it, with the message's own time."""
        what, name = kind
        if what == "instructions":
            return f"your instructions (your persona and the skill texts), by {by}"
        if what == "summary":
            return (f"the summary of earlier messages in your instructions, which a model "
                    f"wrote, by {by}")
        if what == "result":
            return f"the result of {name}, by {by}" if name else f"a tool's result, by {by}"
        if part is None:
            return f"a message to you, by {by}"
        of = f"the message of {at(part['at'])}"
        if part["part"] == "text":
            return (f"the message {self.cfg.user} wrote at {at(part['at'])}"
                    if part["author"] == "user" else
                    f"a message that came to you through the intercom at {at(part['at'])}")
        if part["part"] == "block":
            note = f", from your note {part['note']}" if part["note"] else ""
            return (f"the [{part['label']}] block the app put under {of}{note}"
                    if part["label"] else f"what the app put under {of}")
        return (f"the [{part['label']}] line the app put under {of}" if part["label"] else
                f"the app's own lines under {of} (the time, where else you work, your "
                f"plan, your notebook's index)")

    @tool()
    async def read_tool_call(
        self,
        ctx: ToolContext,
        id: Annotated[str, "A tool call's id, from a `call <id>` line of "  # noqa: A002
                           "past_conversations__read."],
        part: Annotated[int | None, "Which part of a long call, from 1; the last line says "
                                    "when another follows. Default 1."] = None,
    ) -> ToolResult:
        """One tool call of an earlier conversation, raw: its tool, how it ended, its
        arguments and its whole result, a long one in parts that joined are the call. A
        call that went on as a job: how the job ended and the job's result after it. The
        whole call also lands in your shellbox at
        ~/past-conversations/<conversation id>-call-<id>.txt, for a command to grep or
        count."""
        def fn(c: sqlite3.Connection):
            r = c.execute(
                "SELECT tc.id, tc.name, tc.state, tc.arguments, tc.started_at, tc.display, "
                f"tc.result_message_id, m.content AS result, a.conversation_id, {JOB_SQL} "
                "FROM tool_calls tc JOIN messages a ON "
                "a.id = tc.message_id JOIN conversations cv ON cv.id = a.conversation_id "
                "LEFT JOIN messages m ON m.id = tc.result_message_id "
                "LEFT JOIN jobs j ON j.id = tc.job_id "
                "WHERE tc.id = ? AND cv.trashed_at IS NULL", (str(id).strip(),)).fetchone()
            if r is None:
                return None, 0, None
            return (r, _pictures(c, r["display"], r["result_message_id"]),
                    classify.of(c, [r["conversation_id"]]))
        r, pictures, chat = await ctx.store.read(fn)
        if r is None:
            return ToolResult(content=f"There is no tool call {id!r}. The `call <id>` lines "
                                      f"of past_conversations__read give the ids.",
                              is_error=True)
        try:
            args = json.dumps(json.loads(r["arguments"] or "{}"), indent=1,
                              ensure_ascii=False)
        except ValueError:
            args = r["arguments"]
        text = (f"call {r['id']} {_call_name(r)} {r['state']}{_job(r)}, conversation "
                f"{r['conversation_id'][:8]}, {self._at(r['started_at'])}"
                f"\narguments:\n{args}\nresult:\n{r['result'] or '(none)'}"
                + (f"\njob result:\n{r['job_result']}" if r["job_result"] else ""))
        # an outside call read again is outside text again, with its label (guard/), and
        # so is its copy in the box to a command that reads it (shellboxd's origin tag)
        label = json.loads(r["display"] or "{}").get("outside")
        saved = await _to_box(self.cfg, text, f"{r['conversation_id']}-call-{r['id']}", "call",
                              "the whole call", origin=str(label.get("source") or "outside")
                              if isinstance(label, dict) else "")
        cut, _, _ = parts.read(text, part, ctx, cap=READ_TOKENS,
                               call=f"past_conversations__read_tool_call(id=\"{r['id']}\"",
                               after=[*([_picture_line(pictures)] if pictures else []),
                                      *([saved.lstrip("\n")] if saved else [])])
        return ToolResult(content=cut, display={"tool_call": r["id"], "name": r["name"],
                                                "class": _kept_class(r, chat),
                                                **({"outside": label} if label else {})})
