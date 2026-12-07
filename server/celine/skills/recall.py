"""What a new user message brings back from its notebook, graded: `[your memory]`.

The notes that may come up (`_notes`): not one it carries in full now (an always note,
one it or the user loaded, its note on a loaded skill) or with `load: off`
(notebook.recall_head), not one left out here or outside a sub-agent's folder, nor one
whose whole text a notebook__read shows on this branch (whole_reads: since the last
compaction, within `history_messages`, not shortened in the last request, and the note
no newer than the read). Each is cut into sections at its `## ` headings (the lines
before the first heading are a section too).

By key: a note whose `keys:` line comes up in the talk (the message and the first
turns/loads.KEY_REPLY characters of its last reply before it; loads.key_in: a whole word
or phrase, any case) brings its first NOTE_SECTIONS sections, taken from every note
alike up to CANDIDATES in all. Each is graded by the cosine similarity of its embedding to
the talk's and comes back at or over `memory_floor`.

By meaning, with Recall by meaning on and its index ready (skills/note_vectors.py): the
sections are embedded in the background, so a message embeds only the talk; every section
of a keyed note is graded from its stored vector, the best CANDIDATES kept, and the
sections of the notes with no key in the talk come too, the best CANDIDATES of their own
(a talk whose words are keys of many notes never fills the meaning lane's room), each at
or over the higher `memory_meaning_floor`; a note with `recall:
keys` never comes this way. A section whose stored vectors are not those of its text now
is not graded until the index has it (NOT_YET). Until the index is ready, and while the
model that answers gives other vectors than the index's, only keys bring notes, and the
talk and their sections are embedded live: a section's vector is kept in memory by its
text and the model that made it (KEPT of them, the least recently used go first), so a
message embeds the talk and only the sections no earlier message embedded, in one call.

The message waits EMBED_SECONDS for its vectors; a live call still running then goes on,
and the next message finds what it made (on a CPU embedder a section takes about a
second). The best come back first, at most `memory_sections` of them in at most
`memory_tokens` tokens (var/settings/context.toml, turns/loads.read_shares), never a
section shown on this branch since the last compaction, unless it changed since. Each
line says how it came (by key or by meaning), its similarity and when the note last
changed; a note this conversation's own calls changed last says so, with when (OWN): what
it says about this conversation is its own account. A section it kept a feeling with
(skills/note_feelings.py) says that feeling in its line; the order never uses it.

What it says when nothing comes, one line under the head: the embedding model did not
answer in time or at all (there is no word-only substitute); and, by meaning, nothing in
the notes matched (NOTHING), or in a sub-agent's conversation nothing under its folder
did (NOTHING_UNDER). Keyed and live, no key in the talk is no block at all.

Once a day, the first block in its own conversations (not a sub-agent's) opens with
yesterday's count (YESTERDAY, days in the app's zone): how many blocks there were, the
sections shown by key and by meaning, and how many of each came from a note changed in
the 24 hours before its message, so a note that only echoes what it just wrote can be
told from one it had not thought of. Each kind of null says itself: sections shown before
the count began, blocks the embedding model did not answer for, a day with no block
(NO_BLOCK).

The block is added to the end of the message once (turns/message_context.py: stored, sent
byte-identically after) by the notebook skill's message_context hook, where its mind runs
(skills/places.py, the mind skill's places) and never with automatic context off. Its report
(`message_context.report.notebook`): the query, the floors, every candidate section with
how it came, its key, score and state (`shown`, `below the floor`, `shown before`, `no
room`, `not indexed yet`), every section shown with how it came and when its note last
changed, the error when the embedding model did not answer, and on the day's first block
`day` and `yesterday` (the count).
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
import sqlite3
import threading
from array import array
from collections import OrderedDict
from datetime import datetime, time, timedelta, timezone
from typing import Callable

from ..clock import zone
from ..core.ids import iso, when

HEAD = "[your memory]"
OWN = "you changed it in this chat"   # on a section's line, before when
SECTION_CHARS = 2000     # a longer section is cut there, with where the rest is
CANDIDATES = 40          # the most sections graded for one message
NOTE_SECTIONS = 8        # the most of them from one note, so every note gets a chance
EMBED_SECONDS = 10.0     # a message waits this long for its vectors
CALL_SECONDS = 300.0     # one embedding call may take this long, after the message stopped waiting
KEPT = 4000              # section vectors kept in memory (about 4 KB each)
LATE = (f"the embedding model took more than {EMBED_SECONDS:g} s; what it makes is kept "
        "for the next message")
LATE_QUERY = f"the embedding model took more than {EMBED_SECONDS:g} s"
NO_NOTES = f"{HEAD} no notes came with this message: "      # and why
NOTHING = f"{HEAD} nothing in your notes matched this message."
NOTHING_UNDER = HEAD + " nothing under your folder {folder} matched this message."
BY_KEY, BY_MEANING = "by key", "by meaning"
SHOWN = "shown"
BELOW = "below the floor"
BEFORE = "shown before"
NO_ROOM = "no room"
NOT_YET = "not indexed yet"
FRESH_SECONDS = 86400.0  # a section from a note changed this long before it came counts as fresh
YESTERDAY = (HEAD + " yesterday, {day}, in {blocks}: {key} of your notes came by key "
             "({key_fresh} from notes changed in the 24 hours before) and {meaning} by "
             "meaning ({meaning_fresh} from notes changed in the 24 hours before){rest}.")
UNRECORDED = "{n} more came before the count began, with no record of how"
UNANSWERED = "{n} brought no notes because the embedding model did not answer"
NO_BLOCK = HEAD + " yesterday, {day}: no message brought a [your memory] block."
_HEADING = re.compile(r"^## +(.+?)\s*$", re.M)


def sections(text: str) -> list[tuple[str, str]]:
    """A note as (heading, text) sections, cut at its `## ` headings; the lines before the
    first heading are a section with the heading "". Empty sections are left out."""
    cuts = [m.start() for m in _HEADING.finditer(text)]
    out = []
    for a, b in zip([0, *cuts], [*cuts, len(text)]):
        part = text[a:b].strip()
        m = _HEADING.match(part)
        heading = m[1] if m else ""
        if part[m.end():].strip() if m else part:
            out.append((heading, part))
    return out


def _cut(text: str, rel: str) -> str:
    if len(text) <= SECTION_CHARS:
        return text
    at = text.rfind("\n", 0, SECTION_CHARS)
    return text[:at if at > 0 else SECTION_CHARS].rstrip() + \
        f'\nrest via notebook__read(path="{rel}")'


def _hash(text: str) -> str:
    return hashlib.sha1(text.encode()).hexdigest()[:12]


def _facts(c: sqlite3.Connection, cid: str, tid: str, mid: str, limit: int | None,
) -> dict | None:
    """What the block needs from the database, in one read: the conversation's switch,
    folder and left-out notes, the place, its last reply before `mid`, the sections shown
    on this branch since the last compaction ({id: hash}), the notes its own calls
    changed (own_changes) and the notes a read in view shows whole (whole_reads)."""
    from .places import place_of
    conv = c.execute("SELECT auto_context, notebook_folder, notes_off, agent_of FROM "
                     "conversations WHERE id=?", (cid,)).fetchone()
    if conv is None:
        return None
    from ..turns.message_context import reports
    reply, shown, replies = "", {}, []
    for id_, role, content, value in reports(c, cid, mid, "$.notebook.shown", limit):
        if role == "assistant":
            replies.append(id_)
            if not reply and content.strip():
                reply = content
        for s in value or ():
            shown.setdefault(s["id"], s["hash"])
    return {"auto": bool(conv[0]), "folder": conv[1],
            "off": set(json.loads(conv[2] or "[]")), "sub": conv[3] is not None,
            "place": place_of(c, cid, tid),
            "reply": reply, "shown": shown, "own": own_changes(c, cid),
            "read": whole_reads(c, replies)}


def whole_reads(c: sqlite3.Connection, replies: list[str]) -> dict[str, str]:
    """{note: when its newest whole read ended}, from the notebook__read calls of the
    replies `replies` that showed every line of their note (`display.whole`)."""
    out: dict[str, str] = {}
    for i in range(0, len(replies), 500):
        part = replies[i:i + 500]
        for path, at in c.execute(
                "SELECT json_extract(display, '$.path'), max(finished_at) FROM tool_calls "
                f"WHERE message_id IN ({','.join('?' * len(part))}) "
                "AND name = 'notebook__read' AND state = 'ok' "
                "AND json_extract(display, '$.whole') GROUP BY 1", part):
            if path and at and at > out.get(path, ""):
                out[path] = at
    return out


def _in_view(read: str | None, mtime: float) -> bool:
    """Whether a read that ended at `read` still shows the note as it is: the file is no
    newer than the read."""
    return read is not None and mtime <= datetime.fromisoformat(read).timestamp()


def own_changes(c: sqlite3.Connection, cid: str) -> dict[str, str]:
    """{note: when the newest call of conversation `cid` that wrote it ended}. A call of
    the notebook or the mind that changed a note names it in its row (`display.path`)."""
    return {r[0]: r[1] for r in c.execute(
        "SELECT json_extract(tc.display, '$.path'), max(tc.finished_at) "
        "FROM tool_calls tc JOIN messages m ON m.id = tc.message_id "
        "WHERE m.conversation_id = ? AND tc.state = 'ok' AND tc.mutating = 1 "
        "AND (tc.name LIKE 'notebook!_!_%' ESCAPE '!' OR tc.name LIKE 'mind!_!_%' ESCAPE '!') "
        "GROUP BY 1", (cid,)) if r[0] and r[1]}


def _own(changed: str | None, mtime: float, cfg) -> str:
    """", you changed it in this chat, Tue 10 Nov 17:25" for a note whose last change is
    this conversation's own call (it ended at `changed`, and the file is no newer)."""
    if not changed or mtime > datetime.fromisoformat(changed).timestamp() + 2:
        return ""
    return f", {OWN}, {when(changed, zone(cfg))}"


_kept: OrderedDict[tuple, array] = OrderedDict()     # (model, text hash) -> vector
_kept_lock = threading.Lock()
_late: set[asyncio.Future] = set()      # calls no message waits for any more, held to their end


def _model(cfg) -> tuple[tuple, str, Callable[[list[str]], list[list[float]]]]:
    """(which vectors it makes: its name and fingerprint, its query prefix, a call that
    embeds texts) of the first model of the Embeddings task that answers; raises
    SemanticError when none does."""
    from ..kb import semantic
    e = semantic.query_embedder(cfg)
    return (e.ref, hash(e.fp)), e.s["query_prefix"], \
        lambda texts: e.embed(texts, timeout=CALL_SECONDS)


def _vectors(cfg, query: str, texts: list[str]) -> tuple[list[float], list[array]]:
    """(the query's vector, each text's), in a thread: the texts' from `_kept`, the query
    and every text not there in one call, which then keeps theirs."""
    key, prefix, embed = _model(cfg)
    hashes = [hashlib.sha1(t.encode()).digest() for t in texts]
    with _kept_lock:
        have = {}
        for h in hashes:
            if (v := _kept.get((key, h))) is not None:
                _kept.move_to_end((key, h))
                have[h] = v
    todo = {h: t for h, t in zip(hashes, texts) if h not in have}
    vecs = embed([prefix + query, *todo.values()])
    with _kept_lock:
        for h, v in zip(todo, vecs[1:]):
            have[h] = _kept[(key, h)] = array("f", v)
        while len(_kept) > KEPT:
            _kept.popitem(last=False)
    return vecs[0], [have[h] for h in hashes]


def _settled(work: asyncio.Future) -> None:
    """A call the message stopped waiting for: its vectors are kept, its error is
    nobody's to say."""
    _late.discard(work)
    if not work.cancelled():
        work.exception()




async def block(cfg, store, cid: str, tid: str, message: dict
                ) -> tuple[str, dict] | None:
    """(the `[your memory]` block, its report) for the new user message `message`: the
    block empty when no section passed and one did before or waits for the index, a
    null line when nothing matched, None when nothing came up keyed and live (no key in
    the talk) or it does not run here."""
    from . import note_vectors
    from .places import offered
    from ..turns import loads
    from ..turns.message_context import history_limit
    s = loads.shares(cfg)
    f = await store.read(lambda c: _facts(c, cid, tid, message["id"], history_limit(cfg)))
    if f is None or not offered("mind", f["place"]) or not f["auto"]:
        return None
    talk = "\n".join([message.get("content") or "", f["reply"][:loads.KEY_REPLY]]).strip()
    notes = await _notes(cfg, store, cid, f, talk)
    index = await note_vectors.index(cfg, store)
    got = None
    if index is not None:
        got = await _by_vectors(cfg, store, f, s, talk, notes, index)
    if got is None:
        got = await _keyed(cfg, store, f, s, talk, notes)
    if got is None or f["sub"]:
        return got
    at = message.get("created_at") or iso(datetime.now(timezone.utc))
    day = await store.read(lambda c: _yesterday(c, zone(cfg), at))
    if day is None:
        return got
    line, counts = day
    text, report = got
    report.update(counts)
    return "\n\n".join(x for x in (line, text) if x), report


def _yesterday(c: sqlite3.Connection, tz, at: str) -> tuple[str, dict] | None:
    """The first block of the day in the agent's own conversations (not a sub-agent's)
    opens with this line (YESTERDAY): how many blocks yesterday had, the sections they
    showed by key and by meaning, how many of each were from a note changed in the
    FRESH_SECONDS before its message, the sections shown before the count began (no lane
    kept, UNRECORDED) and the blocks the embedding model did not answer for (UNANSWERED);
    NO_BLOCK when there was none yesterday. Its report: `day` (today) and `yesterday`
    (the counts). None when a block today has it already, or there was never a block
    before today."""
    d = datetime.fromisoformat(at).astimezone(tz).date()
    today = iso(datetime.combine(d, time(), tz))
    start = iso(datetime.combine(d - timedelta(days=1), time(), tz))
    mine = ("FROM messages m JOIN message_context x ON x.message_id = m.id JOIN conversations "
            "v ON v.id = m.conversation_id WHERE v.agent_of IS NULL AND m.role = 'user' "
            "AND x.report -> '$.notebook' IS NOT NULL ")
    if c.execute("SELECT 1 " + mine + "AND m.created_at >= ? AND x.report ->> "
                 "'$.notebook.day' = ? LIMIT 1", (today, d.isoformat())).fetchone():
        return None
    rows = c.execute("SELECT m.created_at, x.report -> '$.notebook' " + mine +
                     "AND m.created_at >= ? AND m.created_at < ?", (start, today)).fetchall()
    y = d - timedelta(days=1)
    day = f"{y:%a} {y.day} {y:%b}"
    n: dict = {"blocks": len(rows), BY_KEY: [0, 0], BY_MEANING: [0, 0], "unrecorded": 0,
               "unanswered": 0}
    report = {"day": d.isoformat(), "yesterday": n}
    if not rows:
        if c.execute("SELECT 1 " + mine + "AND m.created_at < ? LIMIT 1",
                     (start,)).fetchone() is None:
            return None
        return NO_BLOCK.format(day=day), report
    for created, raw in rows:
        rep = json.loads(raw)
        came = datetime.fromisoformat(created).timestamp()
        n["unanswered"] += "error" in rep
        for s in rep.get("shown", ()):
            if s.get("by") not in (BY_KEY, BY_MEANING):
                n["unrecorded"] += 1
                continue
            n[s["by"]][0] += 1
            n[s["by"]][1] += datetime.fromisoformat(s["changed"]).timestamp() >= \
                came - FRESH_SECONDS
    rest = [UNRECORDED.format(n=n["unrecorded"])] if n["unrecorded"] else []
    if n["unanswered"]:
        rest.append(UNANSWERED.format(n=_count(n["unanswered"], "block")))
    line = YESTERDAY.format(
        day=day, blocks=_count(n["blocks"], "block"), key=_count(n[BY_KEY][0], "section"),
        key_fresh=n[BY_KEY][1], meaning=n[BY_MEANING][0], meaning_fresh=n[BY_MEANING][1],
        rest="".join(f", {'and ' if i == len(rest) - 1 else ''}{x}" for i, x in enumerate(rest)))
    return line, report


def _count(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


async def _notes(cfg, store, cid: str, f: dict, talk: str) -> dict[str, dict]:
    """The notes that may come up for this message, by path: {key, meaning, mtime},
    `key` the one of its keys the talk names (None without), `meaning` whether it may
    come by meaning (no `recall: keys` line)."""
    from . import notebook, notebook_index
    from ..turns import loads
    from ..turns.context import unseen
    root, user = cfg.agent.notebook, (getattr(cfg, "user", "") or "").lower()
    stubbed = unseen(cid)                   # its newest read went short in the last request
    out: dict[str, dict] = {}
    for r in await notebook_index.list(store, f["folder"]):
        rel = r["path"]
        if rel in f["off"] or not notebook.inside(rel, f["folder"]):
            continue
        head = notebook.recall_head(root, rel, user)
        if head is None:
            continue
        try:
            mtime = (root / rel).stat().st_mtime
        except OSError:
            continue
        if rel not in stubbed and _in_view(f["read"].get(rel), mtime):
            continue                        # a read shows all of it on this branch
        out[rel] = {"key": loads.key_in(talk, notebook.keys_line(head)),
                    "meaning": not notebook.keys_only(head), "mtime": mtime}
    return out


def _entries(cfg, f: dict, rel: str, text: str, mtime: float, by: str, key: str | None,
             nths: set[int] | None = None) -> list[dict]:
    """The candidates of one note: its first NOTE_SECTIONS sections, or the ones `nths`
    names, each with its id, how it came, the note's date, its text as shown and the hash
    its feeling is kept by (skills/note_feelings.py)."""
    from . import note_feelings
    date = f"{datetime.fromtimestamp(mtime):%-d %b %Y}" + _own(f["own"].get(rel), mtime, cfg)
    shown = sections(cfg.substitute(text))
    raw = note_feelings.hashes(text)       # a feeling is kept by the text as written
    out = []
    for i, (heading, part) in enumerate(shown):
        if (i >= NOTE_SECTIONS) if nths is None else (i not in nths):
            continue
        sid = f"{rel}#{heading}" if heading else rel
        out.append({"id": sid, "by": by, "key": key, "date": date, "nth": i,
                    "changed": iso(datetime.fromtimestamp(mtime, timezone.utc)),
                    "text": _cut(part, rel), "hash": _hash(part), "score": None,
                    "felt": raw[i][1] if len(raw) == len(shown) else None})
    return out


async def _keyed(cfg, store, f: dict, s: dict, talk: str, notes: dict[str, dict]
                 ) -> tuple[str, dict] | None:
    """[your memory] by key alone, the talk and the sections embedded live."""
    from ..kb.embed import SemanticError, cosine
    from . import notebook
    root = cfg.agent.notebook
    found: list[dict] = []
    for rel, n in notes.items():
        text = notebook.read_note(root, rel) if n["key"] else None
        if text is not None:
            found += _entries(cfg, f, rel, text, n["mtime"], BY_KEY, n["key"])
    if not found:
        return None
    # each note's first section, then each one's second, and so on: the cut takes from
    # every note alike (a stable sort keeps the notes' order within one rank)
    found = sorted(found, key=lambda x: x["nth"])[:CANDIDATES]
    report: dict = {"query": talk, "floor": s["memory_floor"],
                    "candidates": [], "shown": []}
    work = asyncio.ensure_future(asyncio.to_thread(
        _vectors, cfg, talk, [f"{x['id']}\n{x['text']}" for x in found]))
    try:
        try:
            q, vecs = await asyncio.wait_for(asyncio.shield(work), EMBED_SECONDS)
        except TimeoutError:
            _late.add(work)
            work.add_done_callback(_settled)
            raise SemanticError(LATE) from None
    except SemanticError as e:
        report["error"] = str(e)
        report["candidates"] = [{"id": x["id"], "by": x["by"], "key": x["key"]}
                                for x in found]
        # it says that nothing came, so a memory it has cannot be laid at this block's door
        return f"{NO_NOTES}{e}", report
    for x, v in zip(found, vecs):
        x["score"] = round(cosine(q, v), 3)
    return await _render(store, f, s, found, report, None)


async def _by_vectors(cfg, store, f: dict, s: dict, talk: str, notes: dict[str, dict],
                      index: dict) -> tuple[str, dict] | None:
    """[your memory] from the stored section vectors (skills/note_vectors.py): only the
    talk is embedded. The keyed notes' sections first, then the best of the others by
    meaning. None when the model that answers gives other vectors than the index's: the
    message is keyed and live then."""
    from ..kb.embed import SemanticError
    from . import note_vectors, notebook
    report: dict = {"query": talk, "floor": s["memory_floor"],
                    "meaning_floor": s["memory_meaning_floor"], "candidates": [],
                    "shown": []}
    work = asyncio.ensure_future(asyncio.to_thread(note_vectors.query, cfg, index, talk))
    try:
        try:
            qv = await asyncio.wait_for(asyncio.shield(work), EMBED_SECONDS)
        except TimeoutError:
            _late.add(work)
            work.add_done_callback(_settled)
            raise SemanticError(LATE_QUERY) from None
    except note_vectors.Mismatch:
        return None
    except SemanticError as e:
        report["error"] = str(e)
        return f"{NO_NOTES}{e}", report
    scored = await store.read(lambda c: note_vectors.scores(c, qv, f["folder"]))
    root = cfg.agent.notebook
    texts: dict[str, str | None] = {}

    def now(rel: str) -> tuple[str | None, dict[int, list[str]]]:
        """The note's text and its sections' chunk hashes as it is now."""
        if rel not in texts:
            texts[rel] = notebook.read_note(root, rel)
        text = texts[rel]
        return text, note_vectors.hashes(note_vectors.cut(cfg, rel, text)) if text else {}

    found: list[dict] = []
    for rel, n in notes.items():
        if not n["key"]:
            continue
        text, cut = now(rel)
        if text is None:
            continue
        # every section of a keyed note is graded, its vector being stored: a later
        # section's answer comes up as well as the first ones
        for x in _entries(cfg, f, rel, text, n["mtime"], BY_KEY, n["key"], set(cut)):
            got = scored.get((rel, x["nth"]))
            if got is not None and got["hashes"] == cut.get(x["nth"]):
                x["score"] = got["score"]
            found.append(x)
    # the best CANDIDATES by key, then the best CANDIDATES by meaning: a talk whose words
    # are keys of many notes leaves the meaning lane its own room
    found = sorted(found, key=lambda x: (x["score"] is None, -(x["score"] or 0)))[:CANDIDATES]
    per: dict[str, int] = {}
    meaning = 0
    for (rel, nth), got in sorted(scored.items(), key=lambda kv: -kv[1]["score"]):
        n = notes.get(rel)
        if n is None or n["key"] or not n["meaning"] or per.get(rel, 0) >= NOTE_SECTIONS:
            continue
        if meaning >= CANDIDATES:
            break
        per[rel] = per.get(rel, 0) + 1
        meaning += 1
        sid = f"{rel}#{got['heading']}" if got["heading"] else rel
        x: dict = {"id": sid, "by": BY_MEANING, "key": None, "score": got["score"]}
        if got["score"] >= s["memory_meaning_floor"]:
            text, cut = now(rel)
            if text is not None and got["hashes"] == cut.get(nth):
                x = _entries(cfg, f, rel, text, n["mtime"], BY_MEANING, None, {nth})[0]
                x["score"] = got["score"]
            else:
                x["score"] = None              # the note changed since it was indexed
        found.append(x)
    null = NOTHING_UNDER.format(folder=f["folder"]) if f["folder"] else NOTHING
    return await _render(store, f, s, found, report, null)


async def _render(store, f: dict, s: dict, found: list[dict], report: dict,
                  null: str | None) -> tuple[str, dict]:
    """The block and its report from the graded candidates, the best first: each at or
    over its floor (`memory_floor` by key, `memory_meaning_floor` by meaning), not shown
    before on this branch, while there is room. With none shown, `null` when no candidate
    passed its floor or waits for the index, else ""."""
    from ..backends import tokens
    from . import note_feelings
    felt = await store.read(lambda c: note_feelings.felt_of(
        c, [x["felt"] for x in found if x.get("felt")]))
    counter = tokens.counter(None)
    lines, used = [], 0
    for x in sorted(found, key=lambda x: (x["score"] is None, -(x["score"] or 0))):
        floor = s["memory_floor"] if x["by"] == BY_KEY else s["memory_meaning_floor"]
        if x["score"] is None:
            x["state"] = NOT_YET
        elif x["score"] < floor:
            x["state"] = BELOW
        elif f["shown"].get(x["id"]) == x["hash"]:
            x["state"] = BEFORE
        else:
            said = f', you felt "{felt[x["felt"]]}"' if x["felt"] in felt else ""
            entry = (f"### {x['id']} ({x['by']}, {x['score']:.2f}, {x['date']}{said})\n"
                     f"{x['text']}")
            cost = counter.estimate(entry)
            if len(lines) >= s["memory_sections"] or used + cost > s["memory_tokens"]:
                x["state"] = NO_ROOM
            else:
                x["state"] = SHOWN
                lines.append(entry)
                used += cost
                report["shown"].append({"id": x["id"], "hash": x["hash"], "by": x["by"],
                                        "changed": x["changed"]})
        report["candidates"].append({k: x[k] for k in ("id", "by", "key", "score", "state")})
    report["tokens"] = used
    if lines:
        return "\n\n".join([f"{HEAD} sections of your notes this message brings up, the "
                            "best match first (how it came, similarity from 0 to 1, last "
                            "changed):", *lines]), report
    if null is not None and not any(x["state"] in (BEFORE, NOT_YET) for x in found):
        return null, report
    return "", report
