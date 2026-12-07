"""The notebook's section vectors: [your memory] (skills/recall.py) and notebook__search
find a note by what it means, and a message embeds only its own words, never a note's.

The unit is a section as [your memory] cuts and shows it (recall.sections of the note's
text with cfg.substitute filled in), the cut note_feelings keeps its feelings by. What is
embedded for a section is what recall embeds live: its `path#heading` and its text. A
section over CHUNK_CHARS is embedded in chunks cut at line ends, each with the section's
id; the section scores its best chunk's similarity and is shown whole.

Rows, in the notebook's index (db/migrations/notebook/0003_section_vectors.sql):
notebook_vec_notes, the text each note was cut from (notebook_index.content and the names
cfg.substitute fills in); notebook_vec_sections, its chunks and the hash of what each
embeds; notebook_vecs, one vector per hash (kb/embed.quantize), so a section that did not
change keeps its vector through any edit around it; notebook_vec_meta, the model that made
them and whether the first full pass under it is done.

The runner (`run`, skills/part.py, while Recall by meaning is on) looks every
IDLE_SECONDS for notes whose text changed, cuts them again and embeds what has no vector
yet in requests of BATCH chunks, one in flight, each on a BACKGROUND ticket of the LLM
queue (kb/embed.Pool): a message's query waits behind at most one of them on an embedding
server with one slot. Until the first full pass is done (`index`), [your memory] is keyed
and embeds live, as with the feature off.

The first model of the Topic search role owns the vectors: its fingerprint and width
(kb/embed.stored_probes) are kept, and when it gives other vectors or another width, every
vector is made again under it, and the index is not ready until that is done. A later model
of the role adds vectors or answers a query only while its vectors match
(kb/embed.matches); else it abstains: the runner waits, and [your memory] embeds live."""
from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Any

import anyio

from ..kb.embed import Pool, SemanticError, Vec, embed_sync, matches, quantize, stored_probes

log = logging.getLogger("celine.skills.note_vectors")

FEATURE = "recall_meaning"
CHUNK_CHARS = 2000       # a longer section is embedded in chunks of at most this
BATCH = 4                # chunks in one request: a query waits behind one such request
PASS_NOTES = 32          # notes cut again in one pass
PASS_CHUNKS = 64         # chunks embedded in one pass; then the changed notes go first
IDLE_SECONDS = 5.0       # between passes with nothing left to do
WAIT_SECONDS = 60.0      # after a pass no model could do
CALL_SECONDS = 300.0     # one query's request, after the message stopped waiting
NAMES = "{{username}}\n{{name}}\n{{pronouns}}"   # what cfg.substitute fills in a note


class Mismatch(SemanticError):
    """The model that answers now gives other vectors than the index's."""


@dataclass(frozen=True)
class Model:
    """One model of the Topic search role that answers: its request settings
    (kb/semantic.Embedder.s), its fingerprint, and the call that embeds a batch."""
    ref: str
    first: bool                  # the role's first model, which owns the vectors
    fp: tuple
    s: dict[str, Any]
    embed: Callable[[dict[str, Any], list[str]], list[list[float]]] = embed_sync

    @property
    def width(self) -> int:
        """The width of its vectors in the index: [embeddings] dims, or its own when
        fewer, a multiple of 8."""
        dims = min(int(self.s.get("dims", 1024)), len(self.fp[0]))
        return dims - dims % 8


def _models(cfg) -> Iterator[Model]:
    """The role's models that answer now, in order, each with its fingerprint."""
    from ..backends.router import app_router
    from ..kb import semantic
    ordered = app_router(cfg).order_sync("embeddings")
    first = ordered.chain[0] if ordered.chain else None
    for ref in ordered.refs:
        try:
            e = semantic.Embedder(cfg, ref)
        except SemanticError:
            continue
        yield Model(ref, ref == first, e.fp, e.s)


def _query_model(cfg) -> Model:
    """The first model of the role that answers now (kb/semantic.query_embedder), or its
    SemanticError when none does."""
    from ..kb import semantic
    e = semantic.query_embedder(cfg)
    return Model(e.ref, False, e.fp, e.s)


# ---- the cut ----------------------------------------------------------------------------

def _hash(text: str) -> str:
    return hashlib.sha1(text.encode()).hexdigest()[:16]


def chunks(text: str) -> list[str]:
    """A section's text in pieces of at most CHUNK_CHARS, cut at line ends (a longer line
    at the limit); a shorter section is one piece, as it is."""
    if len(text) <= CHUNK_CHARS:
        return [text]
    out: list[str] = []
    cur = ""
    for line in text.split("\n"):
        while len(line) > CHUNK_CHARS:
            if cur.strip():
                out.append(cur)
            cur = ""
            out.append(line[:CHUNK_CHARS])
            line = line[CHUNK_CHARS:]
        if cur and len(cur) + 1 + len(line) > CHUNK_CHARS:
            out.append(cur)
            cur = line
        else:
            cur = f"{cur}\n{line}" if cur else line
    if cur.strip():
        out.append(cur)
    return [p.strip() for p in out if p.strip()]


def cut(cfg, rel: str, text: str) -> list[dict]:
    """A note's chunks: {nth, chunk, heading, payload, hash} for each piece of each of its
    sections (recall.sections of the text with cfg.substitute filled in), `payload` what
    is embedded for it and `hash` its hash."""
    from .recall import sections
    rows = []
    for nth, (heading, part) in enumerate(sections(cfg.substitute(text))):
        sid = f"{rel}#{heading}" if heading else rel
        for k, piece in enumerate(chunks(part)):
            payload = f"{sid}\n{piece}"
            rows.append({"nth": nth, "chunk": k, "heading": heading, "payload": payload,
                         "hash": _hash(payload)})
    return rows


def hashes(rows: list[dict]) -> dict[int, list[str]]:
    """{section: its chunks' hashes in order} of a note's `cut`."""
    out: dict[int, list[str]] = {}
    for r in rows:
        out.setdefault(r["nth"], []).append(r["hash"])
    return out


# ---- the index's model ------------------------------------------------------------------

def _get(c: sqlite3.Connection, key: str) -> str | None:
    r = c.execute("SELECT value FROM notebook_vec_meta WHERE key=?", (key,)).fetchone()
    return r[0] if r else None


def _put(c: sqlite3.Connection, key: str, value: str) -> None:
    c.execute("INSERT INTO notebook_vec_meta(key, value) VALUES(?, ?) "
              "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))


def _meta(c: sqlite3.Connection) -> dict | None:
    """{dims, probes, ref} of the model that owns the vectors; None before the first."""
    m = _get(c, "model")
    return json.loads(m) if m else None


def index_of(c: sqlite3.Connection) -> dict | None:
    """The index's model once its first full pass is done, else None."""
    return _meta(c) if _get(c, "ready") == "1" else None


async def index(cfg, store) -> dict | None:
    """index_of while Recall by meaning is on: what [your memory] and notebook__search
    score by; None and they work as without it."""
    from ..settings import features
    if not features.on(cfg, FEATURE):
        return None
    return await store.read(index_of)


def _own(c: sqlite3.Connection, m: Model) -> None:
    """`m` takes the index over: every vector goes, and the index is ready again once all
    of them are made under it."""
    c.execute("DELETE FROM notebook_vecs")
    _put(c, "model", json.dumps({"dims": m.width, "probes": stored_probes(m.fp, m.width),
                                 "ref": m.ref}))
    _put(c, "ready", "0")


def _pick(cfg, meta: dict | None) -> tuple[Model, bool]:
    """(the model that adds vectors now, whether it takes the index over). The role's
    first model owns the index: it takes it over when the vectors are not its own. A
    later model adds to it only while its vectors match. Unreachable when none can now."""
    from ..kb.importers import Unreachable
    for m in _models(cfg):
        if meta is not None and m.width == meta["dims"] and matches(meta["probes"], m.fp):
            return m, False
        if m.first:
            return m, True
    raise Unreachable("No Topic search model that makes the notebook's vectors answers now.")


# ---- the query side ---------------------------------------------------------------------

def query(cfg, index: dict, text: str, timeout: float | None = CALL_SECONDS) -> Vec:
    """`text` as a vector of the index: embedded by the first model of the role that
    answers, with its query instruction ([embeddings] query_prefix), at the index width;
    `timeout` the request's most seconds, None for the Search embedding time limit
    (Settings, Advanced). Mismatch when that model's vectors are not the index's;
    SemanticError when none answers."""
    m = _query_model(cfg)
    if m.width != index["dims"] or not matches(index["probes"], m.fp):
        raise Mismatch(f"{m.ref} gives other vectors than the notebook's index")
    s = {**m.s, "timeout": timeout} if timeout else m.s
    v = m.embed(s, [str(m.s.get("query_prefix", "")) + text])[0]
    return quantize(v, index["dims"], m.fp)


def scores(c: sqlite3.Connection, qv: Vec, folder: str | None = None
           ) -> dict[tuple[str, int], dict]:
    """{(note, section): {score, heading, hashes}} for every section with a vector, under
    `folder` when one is given: its best chunk's cosine with `qv`, and the hashes of its
    chunks in order, which a caller checks against the note as it is now (`cut`)."""
    args: list[Any] = [qv.int8]
    where = ""
    if folder:
        p = folder.rstrip("/") + "/"
        where = "WHERE substr(s.path, 1, ?) = ? "
        args += [len(p), p]
    out: dict[tuple[str, int], dict] = {}
    for r in c.execute(
            "SELECT s.path, s.nth, s.heading, s.hash, "
            "1 - vec_distance_cosine(vec_int8(v.int8), vec_int8(?)) AS score "
            "FROM notebook_vec_sections s JOIN notebook_vecs v ON v.hash = s.hash "
            f"{where}ORDER BY s.path, s.nth, s.chunk", args):
        x = out.setdefault((r["path"], r["nth"]), {"score": -1.0, "heading": r["heading"],
                                                   "hashes": []})
        x["hashes"].append(r["hash"])
        x["score"] = max(x["score"], round(float(r["score"]), 3))
    return out


# ---- the runner -------------------------------------------------------------------------

def _work(c: sqlite3.Connection, names: str, most: int | None) -> list[tuple[str, str]]:
    """(note, its notebook_index.content) of the notes with work, at most `most`: a text
    not cut as it is now, or a chunk without a vector."""
    sql = ("SELECT i.path, i.content FROM notebook_index i "
           "LEFT JOIN notebook_vec_notes n ON n.path = i.path "
           "WHERE n.cut IS NULL OR n.cut != i.content || ':' || ? OR EXISTS ("
           "  SELECT 1 FROM notebook_vec_sections s LEFT JOIN notebook_vecs v "
           "  ON v.hash = s.hash WHERE s.path = i.path AND v.hash IS NULL) "
           "ORDER BY i.path")
    args: list[Any] = [names]
    if most is not None:
        sql += " LIMIT ?"
        args.append(most)
    return [(r[0], r[1]) for r in c.execute(sql, args)]


def _drop_gone(c: sqlite3.Connection) -> None:
    """The rows of notes the index no longer has, and the vectors no section uses."""
    for table in ("notebook_vec_notes", "notebook_vec_sections"):
        c.execute(f"DELETE FROM {table} WHERE path NOT IN (SELECT path FROM notebook_index)")
    c.execute("DELETE FROM notebook_vecs WHERE hash NOT IN "
              "(SELECT hash FROM notebook_vec_sections)")


def _recut(c: sqlite3.Connection, rel: str, key: str, rows: list[dict]) -> list[str]:
    """Note `rel`'s chunks as cut now, from the text `key` names; -> the hashes among
    them without a vector."""
    c.execute("DELETE FROM notebook_vec_sections WHERE path=?", (rel,))
    c.executemany("INSERT INTO notebook_vec_sections(path, nth, chunk, heading, hash) "
                  "VALUES(?, ?, ?, ?, ?)",
                  [(rel, r["nth"], r["chunk"], r["heading"], r["hash"]) for r in rows])
    c.execute("INSERT INTO notebook_vec_notes(path, cut) VALUES(?, ?) "
              "ON CONFLICT(path) DO UPDATE SET cut=excluded.cut", (rel, key))
    have = {h for (h,) in c.execute(
        f"SELECT hash FROM notebook_vecs WHERE hash IN ({','.join('?' * len(rows))})",
        [r["hash"] for r in rows])} if rows else set()
    return [r["hash"] for r in rows if r["hash"] not in have]


def _batch(m: Model, texts: list[str]) -> list[list[float]]:
    """One request of `texts` on a BACKGROUND ticket (kb/embed.Pool)."""
    out: list[list[float]] = []
    Pool({**m.s, "workers": 1}, m.embed).run([texts], lambda i, vecs: out.extend(vecs),
                                            lambda: None)
    return out


async def one_pass(cfg, store, look: bool = True) -> bool:
    """Cut the notes whose text changed again and embed what has no vector yet, at most
    PASS_CHUNKS chunks; the index is ready once nothing is left. -> whether work is left.
    The model is asked only when there is work, or with `look` (a model that changed
    takes the index over then). Unreachable when no model can make the vectors now."""
    from ..kb import semantic
    from ..kb.importers import Unreachable
    from . import notebook
    if not semantic.embeddings_available(cfg):
        raise Unreachable("No Topic search model is set.")
    names = _hash(cfg.substitute(NAMES))
    root = cfg.agent.notebook
    if not look and not await store.read(lambda c: _work(c, names, 1)) and \
            await store.read(lambda c: _get(c, "ready")) == "1":
        return False
    await store.write(_drop_gone)
    meta = await store.read(_meta)
    m, takes = await anyio.to_thread.run_sync(_pick, cfg, meta)
    if takes:
        await store.write(lambda c: _own(c, m))
        log.info("notebook vectors made under a new model",
                 extra={"event": "notebook.vectors.owner", "model": m.ref, "dims": m.width})
    todo = await store.read(lambda c: _work(c, names, PASS_NOTES))
    payloads: dict[str, str] = {}
    for rel, content in todo:
        text = await anyio.to_thread.run_sync(notebook.read_note, root, rel)
        rows = cut(cfg, rel, text) if text is not None else []
        key = f"{content}:{names}"
        lacking = await store.write(lambda c, rel=rel, key=key, rows=rows:
                                    _recut(c, rel, key, rows))
        by_hash = {r["hash"]: r["payload"] for r in rows}
        for h in lacking:
            if len(payloads) < PASS_CHUNKS:
                payloads.setdefault(h, by_hash[h])
    jobs = list(payloads.items())
    for i in range(0, len(jobs), BATCH):
        batch = jobs[i:i + BATCH]
        vecs = await anyio.to_thread.run_sync(_batch, m, [p for _, p in batch])
        if len(vecs) != len(batch) or any(len(v) < m.width for v in vecs):
            raise SemanticError(f"{m.ref} returned vectors of another width")
        made = [(h, quantize(v, m.width).int8) for (h, _), v in zip(batch, vecs)]
        await store.write(lambda c, made=made: c.executemany(
            "INSERT OR REPLACE INTO notebook_vecs(hash, int8) VALUES(?, ?)", made))
    await store.write(_drop_gone)
    left = bool(await store.read(lambda c: _work(c, names, 1)))
    if not left and await store.read(lambda c: _get(c, "ready")) != "1":
        await store.write(lambda c: _put(c, "ready", "1"))
        log.info("notebook vectors ready", extra={"event": "notebook.vectors.ready"})
    if jobs:
        log.info("notebook sections embedded", extra={"event": "notebook.vectors.embedded",
                                                      "chunks": len(jobs)})
    return left


async def run(cfg, store) -> None:
    """Recall by meaning's runner (skills/part.py): a pass, the next one at once while
    work is left, after IDLE_SECONDS when none is, after WAIT_SECONDS when no model could
    do it. The model is asked at least every WAIT_SECONDS, so a new first model of the
    role takes the index over without a note changing."""
    from ..kb.importers import Unreachable
    looked = float("-inf")
    while True:
        look = anyio.current_time() - looked >= WAIT_SECONDS
        if look:
            looked = anyio.current_time()
        try:
            delay = 0.0 if await one_pass(cfg, store, look) else IDLE_SECONDS
        except (Unreachable, SemanticError) as e:
            log.debug("notebook vectors wait", extra={"reason": str(e)})
            delay = WAIT_SECONDS
        except Exception:
            log.exception("notebook vectors pass failed",
                          extra={"event": "notebook.vectors.failed"})
            delay = WAIT_SECONDS
        await anyio.sleep(delay)


# ---- Settings, Features -----------------------------------------------------------------

def _status(c: sqlite3.Connection) -> tuple[int, int]:
    """(sections, the ones whose every chunk has a vector)."""
    r = c.execute(
        "SELECT count(*), coalesce(sum(done), 0) FROM (SELECT min(v.hash IS NOT NULL) AS done "
        "FROM notebook_vec_sections s LEFT JOIN notebook_vecs v ON v.hash = s.hash "
        "GROUP BY s.path, s.nth)").fetchone()
    return int(r[0]), int(r[1])


async def probe(cfg, services) -> dict[str, str]:
    """Settings, Features: a Topic search model is picked, and how far the index is."""
    from ..kb import semantic
    if not semantic.embeddings_available(cfg):
        return {"state": "unset", "detail": "Pick a Topic search model in Settings, Models."}
    store = getattr(services, "store", None)
    if store is None:                            # celine doctor: no app
        return {"state": "ready", "detail": "A Topic search model is picked."}
    ready = await store.read(index_of) is not None
    total, done = await store.read(_status)
    if ready:
        return {"state": "ready", "detail": f"Ready: {total:,} sections of the notebook."}
    if not total:
        return {"state": "ready", "detail": "Indexing the notebook."}
    return {"state": "ready",
            "detail": f"Indexing the notebook: {done:,} of {total:,} sections."}
