"""Batches: the one way images and music are made.

A batch is a list of items, rendered in order under one GPU lease. Celine starts one
with its generate tool, the user with POST /api/batches;
either way it runs in the app's task group, no job and with no deadline but each item's
ComfyUI timeout.
`create` checks every item and stores the batch with one slot per item: an item that
cannot be made (an unknown preset, a size outside the limits, a source it may not
use) is failed in its slot at once with the sentence why, and the rest go on. `run`
renders the items that wait, one after the other:

1. Before the first item of a ComfyUI provider: its GPU lease, when the provider shares
   its GPU with a llama-swap provider (backends/llm.py `gpu_lease`): this app's
   requests there finish, new ones wait, llama-swap unloads its models. The lease is
   held to the end of the batch: one unload and one reload per batch. Then, for a
   provider that starts on demand, the comfy helper's lease (server.lease): the batch
   waits in line until the helper has the GPU and ComfyUI is up, with no limit of its
   own (a Stop ends it), and holds the lease to its end. While either lease waits, the
   item's note says "Waiting for the GPU" and the clock of the turn that started the
   batch stands still. Queue-based load leveling: the batches line up in front of the
   one GPU, and a busy GPU makes a batch wait, never fail. A comfy helper that stops
   answering while the batch waits (a restart) is looked at again for
   server.LEASE_OUTAGE seconds before the item fails.
2. Each item: an edit uploads its source image (POST /upload/image), the workflow is
   queued (POST /prompt), followed until it ends, and what it made is fetched
   (server.run). A failed item (ComfyUI refused or failed, the timeout, a model or LoRA
   the catalog lacks) is one failed slot; the next item goes on.
3. What an item made is an attachment: of the message that holds its call (its image
   list and edits find it), or of the batch alone (one the user started). It also has an
   entry in images/<date>/ or music/<date>/, a hard link to its blob, and a life: it is
   cleared after its days unless kept (life.py).
4. At the end, also after a Stop, an error or a restart's cut: ComfyUI frees its models
   and memory (POST /free), then the leases are released.
5. A batch of the agent's call that settled after its call returned: its conversation
   gets one notice from the app, what was made and, when it had to wait for the comfy
   helper's GPU, how long it waited (`begin`'s `report`). It wakes the agent as a job's
   result does. A batch its call still waited for, or one it stopped itself, says
   nothing: its call or its stop said how it ended.

"""
from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import re
import secrets
import sqlite3
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any
from uuid import uuid4

import anyio
import anyio.abc
import httpx

from .. import homes
from ..attachments import blob_path, image_size
from ..core.ids import new_id, now, when
from ..core.statuses import MadeLife
from ..settings.registry import provider_headers
from . import life, presets as presets_mod, server as server_mod
from .presets import ImageError
from ..core.event_types import IMAGES_BATCH, MUSIC_BATCH, VIDEO_BATCH

if TYPE_CHECKING:
    from .frames import Stream

log = logging.getLogger("celine.comfyui")

KINDS = ("images", "music", "video")
EVENTS = {"images": IMAGES_BATCH, "music": MUSIC_BATCH, "video": VIDEO_BATCH}
UNITS = {"images": "images", "music": "tracks", "video": "clips"}
# a source picture's long edge at most, as a multiple of the long edge of what is made:
# a 12-megapixel photo took minutes to encode for a 1024px edit and changed nothing in it
SOURCE_SCALE = 2
# a clip's pictures: the field of its item and the parameter it fills
CLIP_PICTURES = tuple(zip(presets_mod.SOURCES[:2], presets_mod.IMAGES[:2]))
SHORT = 8                   # a batch's and an image's short id: the first characters
STOP_WAIT = 15.0            # seconds a Stop waits for the batch to settle
WAIT_MAX = 3600.0           # seconds its call with wait=true holds its turn at most
ANSWER = 5.0                # seconds of its turn kept to answer after such a wait
GPU_TRY = 20.0              # seconds such a call waits before it returns a batch that
                            # waits for the GPU
clock = time.monotonic      # the clock of an item's time and a batch's wait for the GPU
_EXT = {"image/jpeg": ".jpg", "image/webp": ".webp"}    # a media type's file name end, else .png
_CLIP_EXT = {"video/webm": ".webm"}                     # a clip's, else .mp4


def _smaller(data: bytes, media_type: str, edge: int) -> tuple[bytes, str]:
    """`data` as it is when its long edge is at most `edge`, else scaled down to it (its
    camera turn applied) as a JPEG. A picture PIL cannot read goes as it is."""
    import io

    from PIL import Image, ImageOps
    try:
        with Image.open(io.BytesIO(data)) as im:
            if max(im.size) <= edge:
                return data, media_type
            im = ImageOps.exif_transpose(im).convert("RGB")
            im.thumbnail((edge, edge), Image.Resampling.LANCZOS)
            out = io.BytesIO()
            im.save(out, "JPEG", quality=92)
            return out.getvalue(), "image/jpeg"
    except (OSError, ValueError):
        return data, media_type


def view(b: dict) -> dict:
    """One shape for a batch wherever it appears: the routes (api.Batch), the event, the
    display of the call that started it. `link`: where its conversation opens (homes.of),
    None for the user's own. A made item's attachment has its `life` (life.view) from the
    rows, read with the batch (`lives`, never stored in its items)."""
    lives = b.get("lives") or {}
    out = {k: b.get(k) for k in ("id", "kind", "conversation_id", "link", "tool_call_id",
                                 "state", "created_at", "finished_at")}
    out["items"] = [_with_life(i, lives) for i in b["items"]]
    return out


def _with_life(item: dict, lives: dict[str, dict]) -> dict:
    a = item.get("attachment")
    if not a or a.get("id") not in lives:
        return item
    return {**item, "attachment": {**a, "life": lives[a["id"]]}}


def _link(c: sqlite3.Connection, cid: str | None) -> str | None:
    return homes.of(c, cid)["link"] if cid else None


def _row(c: sqlite3.Connection, r: sqlite3.Row) -> dict:
    d = dict(r)
    d["items"] = json.loads(d["items"])
    d["link"] = _link(c, d["conversation_id"])
    d["lives"] = life.lives(c, d["id"])
    return d


async def get(store, bid: str) -> dict | None:
    def fn(c: sqlite3.Connection) -> dict | None:
        r = c.execute("SELECT * FROM media_batches WHERE id=?", (bid,)).fetchone()
        return _row(c, r) if r else None
    return await store.read(fn)


async def made_item(store, aid: str) -> dict | None:
    """The item of the batch that made the image, track or clip `aid` (a clip's stills
    under `frames`), as stored; None for none."""
    def fn(c: sqlite3.Connection) -> dict | None:
        r = c.execute("SELECT mb.items FROM attachments a JOIN media_batches mb ON "
                      "mb.id = a.batch_id WHERE a.id = ?", (aid,)).fetchone()
        for item in json.loads(r["items"]) if r else []:
            if (item.get("attachment") or {}).get("id") == aid:
                return item
        return None
    return await store.read(fn)


async def find(store, kind: str, ref: str) -> dict:
    """A batch of `kind` by its id or the start of it. Raises ImageError with the
    sentence why not."""
    ref = (ref or "").strip().lower()
    if not re.fullmatch(r"[0-9a-f]{4,32}", ref):
        raise ImageError(f"{ref or 'An empty id'} is not a batch id: use the {SHORT} "
                         f"characters from its result.")

    def fn(c: sqlite3.Connection) -> list[dict]:
        return [_row(c, r) for r in c.execute(
            "SELECT * FROM media_batches WHERE kind=? AND substr(id, 1, ?)=? LIMIT 2",
            (kind, len(ref), ref))]
    rows = await store.read(fn)
    if not rows:
        raise ImageError(f"There is no batch {ref}.")
    if len(rows) > 1:
        raise ImageError(f"Several batches start with {ref}: use all {SHORT} characters.")
    return rows[0]


async def list_batches(store, kind: str, conversation: str | None = None,
                       limit: int = 50) -> list[dict]:
    """Newest first, and of two made in the same millisecond the later one first (their
    ids are random, so the rowid orders them); `conversation` keeps one conversation's."""
    def fn(c: sqlite3.Connection) -> list[dict]:
        where, args = "kind=?", [kind]
        if conversation:
            where += " AND conversation_id=?"
            args.append(conversation)
        return [_row(c, r) for r in c.execute(
            f"SELECT * FROM media_batches WHERE {where} ORDER BY created_at DESC, rowid DESC "
            "LIMIT ?", (*args, limit))]
    return await store.read(fn)


def _publish(store, c: sqlite3.Connection, b: dict) -> None:
    b["lives"] = life.lives(c, b["id"])
    v = view(b)
    if b["tool_call_id"]:
        c.execute("UPDATE tool_calls SET display=? WHERE id=?",
                  (json.dumps(v, ensure_ascii=False), b["tool_call_id"]))
    if b["conversation_id"]:
        store.event(c, b["conversation_id"], EVENTS[b["kind"]], {"batch": v})
    else:
        store.global_event(c, EVENTS[b["kind"]], {"batch": v})


async def _insert(store, b: dict) -> None:
    def fn(c: sqlite3.Connection) -> None:
        c.execute("INSERT OR REPLACE INTO media_batches(id,kind,conversation_id,"
                  "tool_call_id,state,"
                  "items,created_at,finished_at) VALUES(?,?,?,?,?,?,?,?)",
                  (b["id"], b["kind"], b["conversation_id"], b["tool_call_id"],
                   b["state"], json.dumps(b["items"], ensure_ascii=False),
                   b["created_at"], b["finished_at"]))
        b["link"] = _link(c, b["conversation_id"])
        _publish(store, c, b)
    await store.write(fn)


async def _save(store, b: dict, drop: tuple[str, ...] = ()) -> None:
    """The batch as it is now, published; `drop`: attachments it no longer shows (a
    cleared one made again), their rows gone in the same write."""
    def fn(c: sqlite3.Connection) -> None:
        if c.execute("UPDATE media_batches SET state=?, items=?, finished_at=? WHERE id=?",
                     (b["state"], json.dumps(b["items"], ensure_ascii=False),
                      b["finished_at"], b["id"])).rowcount == 0:
            return                      # gone with its conversation
        c.executemany("DELETE FROM attachments WHERE id=? AND batch_id=?",
                      [(aid, b["id"]) for aid in drop])
        _publish(store, c, b)
    await store.write(fn)


def publish_stored(store, c: sqlite3.Connection, bid: str) -> None:
    """Inside a write: batch `bid` as stored, published again (its call's display and its
    event), after a change to the lives of what it made (life.py)."""
    r = c.execute("SELECT * FROM media_batches WHERE id=?", (bid,)).fetchone()
    if r is not None:
        _publish(store, c, _row(c, r))


async def sweep(store) -> int:
    """At startup: a batch the restart cut is stopped, its unfinished items too."""
    def fn(c: sqlite3.Connection) -> int:
        rows = [_row(c, r) for r in c.execute(
            "SELECT * FROM media_batches WHERE state='running'")]
        for b in rows:
            _settle(b)
            c.execute("UPDATE media_batches SET state=?, items=?, finished_at=? "
                      "WHERE id=?", (b["state"], json.dumps(b["items"], ensure_ascii=False),
                                     b["finished_at"], b["id"]))
            if b["tool_call_id"]:
                c.execute("UPDATE tool_calls SET display=? WHERE id=?",
                          (json.dumps(view(b), ensure_ascii=False), b["tool_call_id"]))
        return len(rows)
    return await store.write(fn)


def _cleared(b: dict, item: dict) -> bool:
    """A done item whose file was cleared (life.py), by the lives read with the batch."""
    a = item.get("attachment") or {}
    got = (b.get("lives") or {}).get(a.get("id"))
    return item["state"] == "done" and got is not None and got["state"] == MadeLife.CLEARED


def _settle(b: dict) -> None:
    """The end of a batch: what did not finish is stopped."""
    for item in b["items"]:
        if item["state"] in ("waiting", "running"):
            item["state"] = "stopped"
        item.pop("note", None)
    b["state"] = "stopped" if any(i["state"] == "stopped" for i in b["items"]) else "done"
    b["finished_at"] = now()


# ---- the images an edit starts from (and image_generator__look shows) ------------------

async def named_image(cfg, store, ref: str, cid: str | None, own: bool) -> dict:
    """The image `ref` names, as an edit's source takes it: its portrait (portrait,
    portrait:<its name>, or its name alone); else, for its own call (`own`), one it made (an
    attachment of its own message, in any conversation) or one the user attached to
    conversation `cid`, by its id or the start of it; for the user's batch, any image
    attachment by its id. Raises ImageError with the sentence why not."""
    from .. import attachments
    if face := portrait_image(cfg, ref):
        return face
    wanted = ref.strip().lower()
    if not own:
        row = await attachments.get(store, wanted)
        if row is None or row["kind"] != "image":
            raise ImageError(f"There is no image {wanted}.")
        if row["life"] == MadeLife.CLEARED:
            from ..clock import zone
            raise ImageError(f"The image was cleared on "
                             f"{when(row['life_at'], zone(cfg))}: Retry on it "
                             f"makes it again.")
        return row
    row = await attachments.agent_image(store, wanted, cid, cfg)
    if isinstance(row, str):
        raise ImageError(row)
    return row


def portrait_image(cfg, ref: str) -> dict | None:
    """`portrait`, `portrait:<its name>`, or its name alone: its portrait as an edit's
    source, read from `cfg.agent` (agent.set_portrait keeps it current); None for a ref
    that names no portrait. Raises ImageError when it has none, or when the ref is
    `portrait:` with another name: its own is the one portrait there is."""
    from .. import agent
    key = ref.strip().casefold()
    if key not in ("portrait", f"portrait:{cfg.name.casefold()}", cfg.name.casefold()):
        if key.startswith("portrait:"):
            raise ImageError(f"There is no portrait of {ref.strip()[9:]}: the one portrait "
                             f"is yours, portrait:{cfg.name}.")
        return None
    got = agent.portrait_file(cfg)
    if got is None:
        raise ImageError(f"{cfg.name} has no portrait. appearance__set_portrait sets it.")
    return {"id": "portrait", "sha256": cfg.agent.portrait,
            "filename": f"portrait{_EXT.get(got[1], '.png')}", "media_type": got[1]}


BATCH_MAX = 16          # slots in one batch: items times count


class TooMany(Exception):
    """A batch past BATCH_MAX: the sentence says so."""


class Batches:
    """Creates, runs and stops batches. The running app holds one (core/services.py),
    with its task group, where every batch runs."""

    def __init__(self, app, tg=None):
        self.app = app                  # core/services.py: cfg, store, llm, intercom
        self.tg = tg
        self.running: dict[str, tuple[anyio.CancelScope, anyio.Event]] = {}
        # a running batch -> set while it waits for the comfy helper's GPU; a fresh one
        # replaces it when it stops waiting (_gpu_wait)
        self.gpu: dict[str, anyio.Event] = {}
        self.waited: dict[str, float] = {}      # a running batch -> its seconds of that wait
        self.awaited: set[str] = set()          # the batches whose call waits for them now
        self.reports: dict[str, Callable[[dict, float | None], str]] = {}  # begin's `report`

    # ---- create ----------------------------------------------------------------------

    async def create(self, kind: str, items: list[dict], *, count: int = 1,
                     conversation_id: str | None = None,
                     tool_call_id: str | None = None, clip: bool = False) -> dict:
        """The batch with one slot per item (each item `count` times, with its own
        seed), stored. A batch of its call takes a source only from its
        rules. TooMany past BATCH_MAX slots; with `clip` the first BATCH_MAX are made
        instead and the first slot says so."""
        items = items if isinstance(items, list) else [items] if items else []
        count = _int(count) or 1
        n = len(items) * count
        clipped = None
        if n > BATCH_MAX and clip:
            clipped = (f"Only the first {BATCH_MAX} of the {n} images were queued: a "
                       f"batch holds {BATCH_MAX}.")
        elif n > BATCH_MAX:
            raise TooMany(f"A batch holds at most {BATCH_MAX} {UNITS[kind]} (items times "
                          f"count); this one asks for {n}.")
        router = self.app.llm.router
        ordered = await router.order(presets_mod.ROLES[kind])
        slots: list[dict] = []
        for raw in items:
            raw = raw if isinstance(raw, (dict, str)) else {}
            for k in range(count):
                if len(slots) >= BATCH_MAX:
                    break
                slots.append(await self._slot(kind, raw, len(slots), k, ordered,
                                              conversation_id, tool_call_id is not None))
        if clipped and slots:
            slots[0].setdefault("warnings", []).insert(0, clipped)
        b = {"id": new_id(), "kind": kind, "conversation_id": conversation_id,
             "tool_call_id": tool_call_id, "state": "running", "created_at": now(),
             "finished_at": None, "items": slots}
        if not any(i["state"] == "waiting" for i in slots):
            _settle(b)
        await _insert(self.app.store, b)
        return b

    async def _slot(self, kind: str, raw: dict, index: int, k: int, ordered,
                    cid: str | None, own: bool) -> dict:
        bad: list[str] = []
        if kind == "images":
            raw, bad = tidy(raw)
        elif not isinstance(raw, dict):
            raw = {}
        given = _int(raw.get("seed"), positive=False)
        seed = given + k if given is not None else secrets.randbelow(2 ** 48)
        if kind == "images":
            item = {"index": index, "state": "waiting", "prompt": str(raw.get("prompt") or ""),
                    "seed": seed}
            for key in ("negative", "model", "mode"):
                if raw.get(key):
                    item[key] = str(raw[key])
            if raw.get("loras"):
                item["loras"] = list(raw["loras"])
        elif kind == "video":
            item = {"index": index, "state": "waiting", "prompt": str(raw.get("prompt") or ""),
                    "seed": seed}
            if raw.get("negative"):
                item["negative"] = str(raw["negative"])
        else:
            item = {"index": index, "state": "waiting", "style": str(raw.get("style") or ""),
                    "lyrics": str(raw.get("lyrics") or ""),
                    "title": str(raw.get("title") or "track"),
                    "instrumental": raw.get("instrumental") is not False, "seed": seed}
        try:
            if bad:
                raise ImageError(" ".join(bad))
            if kind == "music" and raw.get("duration") is not None:
                d = raw["duration"]
                if isinstance(d, bool) or not isinstance(d, (int, float)) or d <= 0:
                    raise ImageError("The duration is a number of seconds.")
                item["duration"] = d
            if kind == "images":
                await self._image_slot(item, raw, ordered, cid, own)
            elif kind == "video" and raw.get("clip"):
                await self._sound_slot(item, raw, ordered)
            elif kind == "video":
                await self._clip_slot(item, raw, ordered, cid, own)
            else:
                if not item["style"].strip():
                    raise ImageError("The style is empty.")
                p, pid = self._pick(kind, ordered, None, "music", [])
                item.update(preset=p.id, provider=pid)
                if p.takes("duration"):
                    item.setdefault("duration", p.default("duration"))
        except ImageError as e:
            item.update(state="failed", error=str(e))
        return item

    async def _image_slot(self, item: dict, raw: dict, ordered, cid, own: bool) -> None:
        """The agent's item as it gave it, checked: the prompt goes to the workflow as it is;
        what does not fit the preset fails the item with the sentence why."""
        if not item["prompt"].strip():
            raise ImageError("The prompt is empty.")
        given = [k for k in presets_mod.SOURCES if raw.get(k)]
        names = presets_mod.SOURCES[:len(given)]
        for key, name in zip(given, names):
            got = await named_image(self.app.cfg, self.app.store, str(raw[key]), cid, own)
            item[name] = {k: got[k] for k in ("id", "sha256", "filename", "media_type")}
        source = item.get("source")
        warn = item.setdefault("warnings", []).append
        if list(names) != given:
            warn(f"The images were taken in order: {', '.join(given)} became "
                 f"{', '.join(names)}.")
        task = "edit" if source else "generate"
        wants = ([item["model"]] if item.get("model") else []) + [
            r for r, _ in presets_mod.parse_loras(item.get("loras"))]
        name = str(raw.get("preset") or "").strip() or None
        mode = item.get("mode")

        def fits(q: presets_mod.Preset) -> bool:
            return q.images >= len(given) and (not mode or (
                "mode" in q.parameters and mode in q.parameters["mode"].choices))
        p, pid = self._pick("images", ordered, name, task, wants, fits)
        if len(given) > p.images:
            takes = [q.id for q in presets_mod.of("images").values()
                     if q.images >= len(given)]
            raise ImageError(f"{p.label} takes {p.images} source image"
                             f"{'s' if p.images > 1 else ''}. {len(given)} images: "
                             f"{' or '.join(takes) or 'a preset that takes them'}.")
        if mode and not fits(p):
            choices = list(p.parameters["mode"].choices) if "mode" in p.parameters else []
            raise ImageError(f"{p.label} has no variant {mode!r}" + (
                f": its variants are {', '.join(choices)}." if choices else
                ": it has none."))
        item.update(preset=p.id, provider=pid)
        if item.get("negative") and not p.takes("negative"):
            warn(f"{p.label} reads no negative prompt, so it is not used: say what you "
                 f"want instead.")
        if item.get("model") or item.get("loras"):
            await self._choose_now(item, p, pid)
        shape = None
        if source:
            path = blob_path(self.app.cfg, source["sha256"])
            shape = image_size(path.read_bytes()) if path.exists() else None
        item["width"], item["height"] = p.fit(raw.get("width"), raw.get("height"), shape)
        if not item["warnings"]:
            item.pop("warnings")

    async def _clip_slot(self, item: dict, raw: dict, ordered, cid, own: bool) -> None:
        """A clip as the agent gave it, checked like an image: its prompt as it is, a start
        picture (`source`) as an edit's source is named, its length from `seconds` (or from
        the motion clip it follows), its size fitted to the preset (and to the picture's
        shape when it has one, else the motion clip's)."""
        if not item["prompt"].strip():
            raise ImageError("The prompt is empty.")
        pictures = [(key, image) for key, image in CLIP_PICTURES if raw.get(key)]
        for key, _ in pictures:
            got = await named_image(self.app.cfg, self.app.store, str(raw[key]), cid, own)
            item[key] = {k: got[k] for k in ("id", "sha256", "filename", "media_type")}
        track = str(raw.get("track") or "").strip()
        motion = str(raw.get("motion") or "").strip()
        name = str(raw.get("preset") or "").strip() or None
        p, pid = self._pick("video", ordered, name, "video", [],
                            lambda q: all(q.takes(image) for _, image in pictures)
                            and q.takes("audio") == bool(track)
                            and q.takes("motion") == bool(motion))
        if raw.get("source") and not p.takes("image"):
            raise ImageError(f"{p.label} starts from no picture: leave source out.")
        if raw.get("source2") and not p.takes("image2"):
            raise ImageError(f"{p.label} takes no second picture: leave source2 out, or use "
                             f"{_takers('image2')}.")
        if track and not p.takes("audio"):
            raise ImageError(f"{p.label} moves to no track: leave track out, or use "
                             f"{_takers('audio')}.")
        if p.takes("audio") and not track:
            raise ImageError(f"{p.label} moves to a track: give track, a track's short id or "
                             f"an audio file in your box.")
        if motion and not p.takes("motion"):
            raise ImageError(f"{p.label} follows no motion clip: leave motion out, or use "
                             f"{_takers('motion')}.")
        if p.takes("motion") and not motion:
            raise ImageError(f"{p.label} follows a motion clip: give motion, a clip's short id "
                             f"or a video file in your box.")
        item.update(preset=p.id, provider=pid)
        moves = await self._motion(item, motion, cid) if motion else None
        fps = float(raw.get("fps") or (moves.fps if moves else p.default("fps")))
        step = p.frame_step         # the model takes frame_step * n + 1 frames (Wan 4, LTX 8)
        frames = int(p.default("length"))
        if raw.get("seconds") is not None:
            s = raw["seconds"]
            if isinstance(s, bool) or not isinstance(s, (int, float)) or s <= 0:
                raise ImageError("seconds is how long the clip lasts, a number above 0.")
            frames = int(round(s * fps / step)) * step + 1
        elif moves:                 # the whole motion clip, as far as one clip goes
            frames = (min(moves.frames, presets_mod.FRAMES_MAX) - 1) // step * step + 1
        if frames > presets_mod.FRAMES_MAX:
            raise ImageError(f"{frames} frames is past the most a clip has, "
                             f"{presets_mod.FRAMES_MAX} ({presets_mod.FRAMES_MAX / fps:.0f} s "
                             f"at {fps:g} a second).")
        frames = max(5, frames)
        if moves and frames > moves.frames:
            raise ImageError(f"{item['motion']['filename']} has {moves.frames} frames "
                             f"({moves.frames / moves.fps:.1f} s): a clip that follows it "
                             f"lasts that long at most.")
        item.update(length=frames, fps=fps)
        if item.get("negative") and not p.takes("negative"):
            item.pop("negative")
        if track:
            await self._track(item, track, raw.get("track_start"), cid)
        shape = (moves.width, moves.height) if moves else None
        if first := item.get("source") or item.get("source2"):
            path = blob_path(self.app.cfg, first["sha256"])
            shape = image_size(path.read_bytes()) if path.exists() else shape
        item["width"], item["height"] = p.fit(raw.get("width"), raw.get("height"), shape)

    async def _motion(self, item: dict, ref: str, cid: str | None) -> Stream:
        """The clip a clip follows the motion of (`ref`: a clip's short id, or a file of its
        own as shell__get_file names one) into the item, and its picture as ffprobe reads
        it: its frames, their rate and its size."""
        from . import frames
        row = await life.own(self.app.cfg, self.app.store, ref, cid)
        if isinstance(row, str):
            raise ImageError(row)
        if not str(row.get("media_type") or "").startswith("video/"):
            raise ImageError(f"{row['filename']} is not a clip: motion is a clip's short id or "
                             f"a video file, like an MP4.")
        path = blob_path(self.app.cfg, row["sha256"])
        if not path.exists():
            raise ImageError(f"The file of {row['filename']} is no longer stored.")
        data = await anyio.to_thread.run_sync(path.read_bytes)
        try:
            got = await frames.stream(data, _suffix(row["filename"], "mp4"))
        except frames.FramesError as e:
            raise ImageError(f"{row['filename']} could not be read as a clip: {e}") from None
        item["motion"] = {k: row[k] for k in ("id", "sha256", "filename", "media_type")}
        return got

    async def _track(self, item: dict, ref: str, start: Any, cid: str | None) -> None:
        """The track a clip moves to (`ref`, a file of its own as shell__get_file names one)
        and the second it starts at in it, checked against the track's length when ffprobe
        reads it: the clip's window lies inside the track."""
        from . import frames
        if start is None:
            start = 0.0
        if isinstance(start, bool) or not isinstance(start, (int, float)) or start < 0:
            raise ImageError("track_start is the second the clip starts at in its track, "
                             "a number from 0.")
        row = await life.own(self.app.cfg, self.app.store, ref, cid)
        if isinstance(row, str):
            raise ImageError(row)
        if not str(row.get("media_type") or "").startswith("audio/"):
            raise ImageError(f"{row['filename']} is not a sound file: track is a track or an "
                             f"audio file, like a WAV, MP3 or FLAC.")
        path = blob_path(self.app.cfg, row["sha256"])
        if not path.exists():
            raise ImageError(f"The file of {row['filename']} is no longer stored.")
        lasts = None
        try:
            data = await anyio.to_thread.run_sync(path.read_bytes)
            lasts = await frames.lasts(data, _suffix(row["filename"]))
        except frames.FramesError:
            pass                        # its length unread: ComfyUI cuts what it has
        clip = (item["length"] - 1) / item["fps"]
        if lasts is not None and start + clip > lasts:
            raise ImageError(f"{row['filename']} lasts {lasts:.1f} s: from {start:g} s it has "
                             f"{max(lasts - start, 0):.1f} s, and the clip lasts {clip:.1f} s. "
                             f"Start it sooner, or make the clip shorter.")
        item["track"] = {k: row[k] for k in ("id", "sha256", "filename", "media_type")}
        item["track_start"] = float(start)

    async def _sound_slot(self, item: dict, raw: dict, ordered) -> None:
        """A clip's sound: one of its clips (`clip`, its attachment's id) keeps its picture,
        its rate and its size, and a sound preset makes what the prompt says is heard. The
        model takes frame_step * n + 1 frames: a clip with more ends up to frame_step frames
        sooner."""
        if not item["prompt"].strip():
            raise ImageError("The prompt is empty.")
        aid = str(raw["clip"])
        src = await made_item(self.app.store, aid)
        att = (src or {}).get("attachment") or {}
        if src is None or not att.get("sha256") or not src.get("length") or not src.get("fps"):
            raise ImageError(f"There is no clip {aid[:SHORT]}.")
        name = str(raw.get("preset") or "").strip() or None
        p, pid = self._pick("video", ordered, name, "sound", [])
        step = p.frame_step
        frames = (int(src["length"]) - 1) // step * step + 1
        if frames <= step:
            raise ImageError(f"Clip {aid[:SHORT]} has {src['length']} frames, fewer than "
                             f"{p.label} takes ({step * 2 + 1} at least).")
        item.update(preset=p.id, provider=pid, length=frames, fps=float(src["fps"]),
                    width=att.get("width") or src.get("width"),
                    height=att.get("height") or src.get("height"),
                    sound_for={k: att[k] for k in ("id", "sha256", "filename", "media_type")})
        if item.get("negative") and not p.takes("negative"):
            item.pop("negative")

    async def _choose_now(self, item: dict, p, pid: str) -> None:
        """The model and LoRAs checked when the batch is made, not when the image
        renders: what is wrong fails now, where it sees it. The ids are stored as
        resolved."""
        from .. import image_catalog
        router = self.app.llm.router
        prov = router.s.providers.get(pid) or {}
        try:
            cat = await image_catalog.load(prov["base_url"],
                                           provider_headers(router.s, pid),
                                           transport=router.transport)
        except (httpx.HTTPError, ValueError) as e:
            raise ImageError(f"ComfyUI did not list its models ({type(e).__name__}).") \
                from None
        choice = presets_mod.choose(p, cat, model=item.get("model"),
                                    loras=item.get("loras"))
        item.pop("model", None)
        item.pop("loras", None)
        item.update({k: v for k, v in choice.recipe().items() if k != "triggers"})

    def _pick(self, kind: str, ordered, name: str | None, task: str,
              wants: list[str], fits=None) -> tuple[presets_mod.Preset, str]:
        """The preset asked for (by id or label), or the first of the role for the task
        that can answer: one that `fits` the item (its images, its variant) and whose
        catalog has the model or LoRA asked for, else the first. -> (preset, provider
        id)."""
        s = self.app.llm.router.s
        found = presets_mod.of(kind)

        def of_task(ref: str) -> bool:
            p = found.get(s.split(ref)[1])
            return p is not None and p.task == task

        chain = [r for r in ordered.chain if of_task(r)]
        refs = [r for r in ordered.refs if of_task(r)]
        what = {"generate": "new images", "edit": "image edits", "music": "music",
                "video": "video", "sound": "sound for clips"}[task]
        if not chain:
            raise ImageError(f"No preset for {what} is set. {self.app.cfg.user} chooses "
                             f"presets in Settings, Media.")
        if not name:
            if not refs:
                raise ImageError(" ".join(dict.fromkeys(
                    why for ref, why in ordered.skipped if ref in chain))
                    or "No preset can answer now.")
            if fits:
                refs = [r for r in refs if fits(found[s.split(r)[1]])] or refs
            if wants:
                refs = [r for r in refs if any(presets_mod.owns(found[s.split(r)[1]], w)
                                               for w in wants)] or refs
            ref = refs[0]
        else:
            want = str(name).strip().lower()
            ref = next((r for r in chain if want in (
                s.split(r)[1].lower(), str((s.model(r) or {}).get("label", "")).lower())),
                None)
            if ref is None:
                names = ", ".join(dict.fromkeys(s.split(r)[1] for r in chain))
                raise ImageError(f"There is no preset {name!r} for {what}. The presets "
                                 f"are: {names}.")
            if ref not in refs:
                raise ImageError(dict(ordered.skipped).get(ref)
                                 or f"{found[s.split(ref)[1]].label} cannot answer now.")
        pid, pname = s.split(ref)
        return found[pname], pid

    # ---- run -------------------------------------------------------------------------

    def start(self, bid: str) -> None:
        """The batch runs on in the app's task group; `wait` and `stop` reach it at
        once."""
        self.running[bid] = (anyio.CancelScope(), anyio.Event())
        self.tg.start_soon(self.run, bid)

    async def wait(self, bid: str) -> None:
        """Until the batch has settled; at once when it does not run."""
        hit = self.running.get(bid)
        if hit is not None:
            await hit[1].wait()

    async def begin(self, b: dict, *, wait: bool, time_left: float | None,
                    wrote=None, report: Callable[[dict, float | None], str] | None = None
                    ) -> dict:
        """The agent's call's batch, started; with `wait`, waited for as long as its turn's
        time allows, ANSWER seconds kept to answer, until `wrote` is set (the user's
        message, ToolContext.user_wrote), and past GPU_TRY seconds only while it does not
        wait for the GPU (_made). `report(batch, seconds)`: the words of the notice its
        conversation gets when the batch settles after the call returned (seconds: its wait
        for the comfy helper's GPU, None when it had none). -> the batch as it is then."""
        from ..core.cancel import until_set
        if b["state"] != "running":
            return b
        if report is not None:
            self.reports[b["id"]] = report
        self.start(b["id"])
        if wait:
            limit = WAIT_MAX if time_left is None else min(WAIT_MAX, time_left - ANSWER)
            self.awaited.add(b["id"])
            try:
                with anyio.move_on_after(max(0.0, limit)):
                    await until_set(lambda: self._made(b["id"]), wrote)
            finally:
                self.awaited.discard(b["id"])
            b = await get(self.app.store, b["id"])
        return b

    async def _made(self, bid: str) -> None:
        """Until the batch settles; past GPU_TRY seconds, until then or until it waits for
        the GPU: its call returns it as it is, and it is made when the GPU is free."""
        from ..core.cancel import until_set
        hit = self.running.get(bid)
        if hit is None:
            return
        ended = hit[1]
        with anyio.move_on_after(GPU_TRY):
            await ended.wait()
        if not ended.is_set():
            await until_set(ended.wait, self.gpu.setdefault(bid, anyio.Event()))

    def waits_for_gpu(self, bid: str) -> bool:
        """Batch `bid` waits for the comfy helper's GPU now."""
        ev = self.gpu.get(bid)
        return ev is not None and ev.is_set()

    def _gpu_wait(self, bid: str, waits: bool) -> None:
        ev = self.gpu.get(bid)
        if waits:
            if ev is None:
                ev = self.gpu[bid] = anyio.Event()
            ev.set()
        elif ev is not None and ev.is_set():
            self.gpu[bid] = anyio.Event()

    async def run(self, bid: str) -> dict:
        """Renders what waits (the module docstring) and returns the settled batch. The
        renewal of a lease runs in the batch's own task group, so it ends with the
        batch."""
        store = self.app.store
        scope, ended = self.running.setdefault(bid, (anyio.CancelScope(), anyio.Event()))
        b = None
        try:
            b = await get(store, bid)
            if b is None or b["state"] != "running":
                return b
            turn = await self._turn_of(b)
            with scope:
                async with anyio.create_task_group() as tg, \
                        contextlib.AsyncExitStack() as stack:
                    servers = _Servers(self, b, stack, tg, turn)
                    for item in b["items"]:
                        if item["state"] == "waiting":
                            await self._one(b, item, servers)
        finally:
            self.running.pop(bid, None)
            waited = self.waited.pop(bid, None)
            report = self.reports.pop(bid, None)
            with anyio.CancelScope(shield=True):
                if b is not None and b["state"] == "running":
                    _settle(b)
                    await _save(store, b)
                # a call still waiting for the batch gets it settled: no notice then
                if report is not None and b is not None and bid not in self.awaited:
                    await self._notice(b, report, waited)
                ended.set()
                self.gpu.pop(bid, None)
        return b

    async def _notice(self, b: dict, report: Callable[[dict, float | None], str],
                      waited: float | None) -> None:
        """The notice from the app to the conversation of the agent's call whose batch
        settled after the call returned (the module docstring, 5), with the batch as
        stored (the lives of what it made)."""
        try:
            b = await get(self.app.store, b["id"]) or b
            await self.app.intercom.send("system:app", f"agent:{b['conversation_id']}",
                                         report(b, waited), kind="notice")
        except KeyError:
            pass                            # its conversation is gone
        except Exception:
            log.exception("batch notice failed", extra={"event": "comfyui.notice_failed",
                                                        "batch": b["id"]})

    async def retry(self, bid: str, index: int) -> dict:
        """Makes one failed, stopped or cleared item again, as it was asked (its prompt,
        preset, size and seed), together with every other failed or stopped item of the
        batch, and runs the batch for them. What a cleared item made goes with its row: made
        again, it is a new file with a new life (life.py). ImageError with the sentence why
        not: the batch is still running, the item is done and not cleared, or it never
        reached a preset (its own error says why). -> the batch as it is then."""
        b = await get(self.app.store, bid)
        if b is None:
            raise ImageError("There is no such batch.")
        if b["state"] == "running" or bid in self.running:
            raise ImageError("The batch is still running.")
        item = next((i for i in b["items"] if i["index"] == index), None)
        cleared = item is not None and _cleared(b, item)
        if item is None or not (cleared or item["state"] in ("failed", "stopped")):
            raise ImageError("Only a failed, stopped or cleared item can be made again.")
        if "preset" not in item:
            raise ImageError(item.get("error") or "This item cannot be made again.")
        drop = (item["attachment"]["id"],) if cleared else ()
        # one Retry makes every other failed or stopped item again too (a ComfyUI crash
        # usually takes the whole rest of the batch with it)
        for it in b["items"]:
            if it is not item and (it["state"] not in ("failed", "stopped")
                                   or "preset" not in it):
                continue
            for k in ("error", "seconds", "queued", "note", "attachment", "lasts"):
                it.pop(k, None)
            it["state"] = "waiting"
        b.update(state="running", finished_at=None)
        # held as running before the first await: a second Retry at once is refused
        self.running[bid] = (anyio.CancelScope(), anyio.Event())
        try:
            await _save(self.app.store, b, drop)
        except BaseException:
            self.running.pop(bid, None)
            # the runner never started: a batch left "running" could not be stopped or retried
            _settle(b)
            with anyio.CancelScope(shield=True):
                await _save(self.app.store, b)
            raise
        self.tg.start_soon(self.run, bid)
        return b

    async def stop(self, bid: str, *, told: bool = False) -> bool:
        """Stops a running batch: the item in ComfyUI is interrupted, the rest are not
        made. Waits until it has settled. `told`: the agent stops it and hears how it
        ended, so its conversation gets no notice. False when it was not running."""
        hit = self.running.get(bid)
        if hit is None:
            return False
        if told:
            self.reports.pop(bid, None)
        hit[0].cancel()
        with anyio.move_on_after(STOP_WAIT):
            await hit[1].wait()
        return True

    async def _turn_of(self, b: dict) -> str | None:
        """The agent's turn that started the batch: the GPU wait is credited to its clock."""
        if not b["tool_call_id"]:
            return None
        return await self.app.store.read(lambda c: (c.execute(
            "SELECT m.turn_id FROM tool_calls tc JOIN messages m ON m.id = tc.message_id "
            "WHERE tc.id=?", (b["tool_call_id"],)).fetchone() or [None])[0])

    async def _one(self, b: dict, item: dict, servers: "_Servers") -> None:
        store = self.app.store
        item["state"] = "running"
        await _save(store, b)

        async def note(line: str, queued: float | None = None,
                       steps: dict[str, int] | None = None, **_) -> None:
            if queued is not None:          # its seconds in ComfyUI's queue (server._follow)
                item["queued"] = round(item.get("queued", 0.0) + queued, 1)
            changed = item.get("note") != line or item.get("steps") != steps
            item["note"] = line
            if steps:
                item["steps"] = steps
            else:
                item.pop("steps", None)
            if changed:
                await _save(store, b)

        started = clock()
        router = self.app.llm.router
        try:
            await servers.get(item["provider"], note)     # the wait for the GPU is not
            started = clock()                               # the item's time
            if b["kind"] == "images":
                await self._image(b, item, servers, note)
            elif b["kind"] == "video":
                await self._clip(b, item, servers, note)
            else:
                await self._song(b, item, servers, note)
            item["state"] = "done"
            router.note_ok(f"{item['provider']}/{item['preset']}")
        except ImageError as e:
            item.update(state="failed", error=str(e))
        except (httpx.ConnectError, httpx.ConnectTimeout) as e:
            sentence = router._unreachable_sentence(item["provider"], e)
            router.note_unreachable(item["provider"], sentence)
            item.update(state="failed", error=sentence)
        except httpx.HTTPError as e:
            item.update(state="failed", error=f"ComfyUI stopped answering "
                                              f"({type(e).__name__}).")
        except Exception as e:              # one item, never the batch
            log.exception("item failed", extra={"event": "comfyui.item_failed",
                                                "batch": b["id"]})
            item.update(state="failed", error=f"It failed: {type(e).__name__}: {e}")
        # its own time: the wait for the GPU and in ComfyUI's queue are not the item's
        item["seconds"] = round(max(0.0, clock() - started - item.get("queued", 0.0)), 1)
        item.pop("note", None)
        item.pop("steps", None)
        await _save(store, b)

    def _preset(self, kind: str, item: dict) -> presets_mod.Preset:
        p = presets_mod.of(kind).get(item["preset"])
        if p is None:
            raise ImageError(f"The preset {item['preset']} is gone from Settings, "
                             f"Media.")
        return p

    async def _image(self, b: dict, item: dict, servers: "_Servers", note) -> None:
        p = self._preset("images", item)
        comfy, timeout = await servers.get(item["provider"], note)
        values: dict[str, Any] = {"prompt": item["prompt"], "seed": item["seed"],
                                  "width": item["width"], "height": item["height"]}
        if item.get("negative") and p.takes("negative"):
            values["negative"] = item["negative"]
        if item.get("mode"):
            values["mode"] = item["mode"]
        choice = presets_mod.Choice()
        if item.get("model") or item.get("loras"):
            choice = presets_mod.choose(p, await servers.catalog(item["provider"]),
                                        model=item.get("model"), loras=item.get("loras"))
        sources = [(name, item[key]) for key, name in
                   zip(presets_mod.SOURCES, presets_mod.IMAGES) if item.get(key)]
        if sources:
            await note("Sending the source image" + ("s" if len(sources) > 1 else "")
                       + " to ComfyUI")
        for name, src in sources:
            data, media = await self._source(src, max(item["width"], item["height"]))
            values[name] = await comfy.upload(
                data, f"celine-{uuid4().hex[:16]}{_EXT.get(media, '.png')}", media)
        graph = p.build(values)
        for name in presets_mod.IMAGES[1:]:     # an image not given: its node goes
            if p.takes(name) and name not in values:
                graph = presets_mod.unwire(graph, p.parameters[name].inputs[0][0])
        graph = await servers.check(item["provider"], p, presets_mod.attach(graph, p, choice))
        data, media_type = await server_mod.run(comfy, graph, note, timeout)
        w, h = image_size(data) or (item["width"], item["height"])
        ext = _EXT.get(media_type, ".png")
        row = await self._store(b, data, f"{p.id}-{item['seed']}{ext}", media_type)
        item["attachment"] = {**row, "width": w, "height": h}
        item.update(choice.recipe())

    async def _source(self, src: dict, edge: int) -> tuple[bytes, str]:
        """A source picture's bytes for ComfyUI: as stored, or scaled down (JPEG) when its
        long edge is past SOURCE_SCALE times `edge`, the long edge of what is made."""
        path = blob_path(self.app.cfg, src["sha256"])
        if not path.exists():
            raise ImageError(f"The file of {src['filename']} is no longer stored.")
        data = await anyio.to_thread.run_sync(path.read_bytes)
        return await anyio.to_thread.run_sync(_smaller, data, src["media_type"],
                                              edge * SOURCE_SCALE)

    async def _send(self, comfy, f: dict, end: str) -> str:
        """A stored file of an item (`f`: id, sha256, filename, media_type) uploaded to
        ComfyUI as it is, under a name of its own ending in `end`. -> the name ComfyUI
        gives it."""
        path = blob_path(self.app.cfg, f["sha256"])
        if not path.exists():
            raise ImageError(f"The file of {f['filename']} is no longer stored.")
        data = await anyio.to_thread.run_sync(path.read_bytes)
        return await comfy.upload(data, f"celine-{uuid4().hex[:16]}{end}", f["media_type"])

    async def _clip(self, b: dict, item: dict, servers: "_Servers", note) -> None:
        """One clip: its start picture uploaded (scaled down when large), the clip whose
        motion it follows, or for a sound the clip it is for, the workflow run, the clip stored as the item's attachment and its
        stills (the frames its look shows) beside it, bound to the batch and out of the
        conversation's images."""
        from .. import attachments
        p = self._preset("video", item)
        comfy, timeout = await servers.get(item["provider"], note)
        values: dict[str, Any] = {"prompt": item["prompt"], "seed": item["seed"],
                                  "width": item["width"], "height": item["height"],
                                  "length": item["length"], "fps": item["fps"]}
        if item.get("negative") and p.takes("negative"):
            values["negative"] = item["negative"]
        if heard := item.get("sound_for"):
            await note("Sending the clip to ComfyUI")
            values["clip"] = await self._send(comfy, heard, _CLIP_EXT.get(
                heard["media_type"], ".mp4"))
        if moves := item.get("motion"):
            await note("Sending the motion clip to ComfyUI")
            values["motion"] = await self._send(comfy, moves,
                                                f".{_suffix(moves['filename'], 'mp4')}")
        pictures = [(image, item[key]) for key, image in CLIP_PICTURES if item.get(key)]
        if pictures:
            await note("Sending " + " and ".join(
                "the start picture" if image == "image" else "the second picture"
                for image, _ in pictures) + " to ComfyUI")
        for image, src in pictures:
            data, media = await self._source(src, max(item["width"], item["height"]))
            values[image] = await comfy.upload(
                data, f"celine-{uuid4().hex[:16]}{_EXT.get(media, '.png')}", media)
        if track := item.get("track"):
            await note("Sending the track to ComfyUI")
            values["audio"] = await self._send(comfy, track, f".{_suffix(track['filename'])}")
            values["audio_start"] = item.get("track_start", 0.0)
        if p.takes("no_image"):
            values["no_image"] = "image" not in values
        graph = p.build(values)
        for _, image in CLIP_PICTURES:                      # no picture: its node goes
            if p.takes(image) and image not in values:
                graph = presets_mod.unwire(graph, p.parameters[image].inputs[0][0])
        graph = await servers.check(item["provider"], p, graph)
        refs = await server_mod.run_refs(comfy, graph, note, timeout)
        clip = next((r for r in refs if server_mod.is_video(r)), None)
        if clip is None:
            raise ImageError("The workflow finished without a clip.")
        data, media_type = await comfy.output(clip)
        if heard:
            await self._heard(data, heard)
        meta = clip.get("metadata") or {}
        ext = ".webm" if "webm" in media_type else ".mp4"
        row = await self._store(b, data, f"{p.id}-{item['seed']}{ext}",
                                media_type if media_type.startswith("video/") else "video/mp4")
        item["attachment"] = {**row, "width": meta.get("width") or item["width"],
                              "height": meta.get("height") or item["height"]}
        if isinstance(meta.get("duration"), (int, float)):
            item["attachment"]["duration"] = round(float(meta["duration"]), 2)
        frames: list[dict] = []
        for n, ref in enumerate(r for r in refs if r is not clip):
            fdata, fmedia = await comfy.output(ref)
            if any(f["sha256"] == hashlib.sha256(fdata).hexdigest() for f in frames):
                continue                # a short clip's later frames can be the same last one
            got = await attachments.save_generated(
                self.app.cfg, self.app.store, fdata, f"{p.id}-{item['seed']}-frame{n + 1}"
                f"{_EXT.get(fmedia, '.png')}", fmedia, b["tool_call_id"], in_message=False,
                batch_id=b["id"])
            frames.append({k: got[k] for k in ("id", "sha256", "filename", "media_type")})
        item["frames"] = frames

    @staticmethod
    async def _heard(data: bytes, heard: dict) -> None:
        """A sound's clip is made only when it is not the clip it was made for and it has a
        sound track: ImageError naming which, else nothing."""
        from . import frames
        if hashlib.sha256(data).hexdigest() == heard["sha256"]:
            raise ImageError("The workflow gave back the clip it was given, with no sound "
                             "made for it.")
        try:
            tracks = await frames.audio_streams(data)
        except frames.FramesError as e:
            raise ImageError(f"Its sound track could not be checked: {e}") from None
        if not tracks:
            raise ImageError("The workflow made a clip without a sound track.")

    async def _song(self, b: dict, item: dict, servers: "_Servers", note) -> None:
        p = self._preset("music", item)
        comfy, timeout = await servers.get(item["provider"], note)
        values = {"style": item["style"], "lyrics": item["lyrics"], "seed": item["seed"],
                  "instrumental": item["instrumental"]}
        if "duration" in item:              # a preset without one leaves it out
            values["duration"] = float(item["duration"])
        graph = await servers.check(item["provider"], p, p.build(values))
        data, media_type = await server_mod.run(comfy, graph, note, timeout)
        slug = re.sub(r"[^a-z0-9]+", "_", item["title"].lower()).strip("_")[:32] or "track"
        ext = ".mp3" if "mpeg" in media_type or "mp3" in media_type else ".flac"
        from . import frames
        try:
            item["lasts"] = round(await frames.lasts(data, ext[1:]), 1)
        except frames.FramesError as e:     # the track stands; its lines name no length
            log.warning("track length not read", extra={"event": "comfyui.track_length",
                                                         "batch": b["id"], "why": str(e)})
        item["attachment"] = await self._store(b, data, f"{slug}-{item['seed']}{ext}",
                                               media_type)

    async def _store(self, b: dict, data: bytes, name: str, media_type: str) -> dict:
        """What an item made: an attachment of the batch (and of its call's message), and
        its entry in the dated folder (life.dated)."""
        from .. import attachments
        cfg, store = self.app.cfg, self.app.store
        row = await attachments.save_generated(cfg, store, data, name, media_type,
                                               b["tool_call_id"], batch_id=b["id"])
        entry = await anyio.to_thread.run_sync(life.dated, cfg, row["sha256"], b["kind"], name)
        await store.write(lambda c: c.execute(
            "UPDATE attachments SET folder_path=? WHERE id=?", (entry, row["id"])))
        return {k: row[k] for k in ("id", "sha256", "filename", "media_type", "bytes")}


class _Servers:
    """The ComfyUI servers one batch uses: a client each, the lease of its GPU taken
    before its first item (once per GPU, which several servers may share) and held to
    the end of the batch, then the comfy helper's lease of a server that starts on
    demand, its catalog. A GPU whose lease timed out, or a helper whose lease failed,
    fails every later item on it at once; a helper's lease that was lost is asked for
    again before the next item. At the end each server frees its models (bounded, also
    after a Stop), then the leases are released and the clients closed."""

    def __init__(self, batches: Batches, b: dict, stack: contextlib.AsyncExitStack,
                 tg: anyio.abc.TaskGroup, turn_id: str | None):
        self.batches = batches
        self.app = batches.app
        self.b = b
        self.stack = stack
        self.tg = tg                            # the batch's: a lease's renewal runs here
        self.turn_id = turn_id
        self.clients: dict[str, tuple[server_mod.Comfy, float]] = {}
        self.catalogs: dict[str, Any] = {}
        self.info: dict[str, dict] = {}          # provider -> its /object_info entries so far
        self.gpus: dict[str, str | None] = {}   # leased GPU -> None, or why it is not
        self.leases: dict[str, server_mod.Lease] = {}    # provider -> the helper's lease
        self.refused: dict[str, str] = {}       # provider -> why the helper's lease failed

    async def get(self, pid: str, note) -> tuple[server_mod.Comfy, float]:
        if pid in self.clients:
            held = self.leases.get(pid)
            if held is not None and held.lost:
                comfy = self.clients[pid][0]
                await self._lease(pid, comfy, note)
                self.stack.push_async_callback(_free, comfy)
            return self.clients[pid]
        from ..backends.queue import QueueTimeout
        router = self.app.llm.router
        s = router.s
        p = s.providers.get(pid)
        if p is None:
            raise ImageError(f"The provider {pid} is gone from Settings.")
        opts = p.get("options") or {}
        shared = opts.get("shares_gpu_with") or None
        if self.gpus.get(shared):
            raise ImageError(self.gpus[shared])
        comfy = server_mod.Comfy(p["base_url"], provider_headers(s, pid), router.transport)
        self.stack.push_async_callback(_shielded, comfy.close)
        if shared and shared not in self.gpus:
            async def waiting(_pos) -> None:
                await note("Waiting for the GPU")
            try:
                await self.stack.enter_async_context(self.app.llm.gpu_lease(
                    shared, label=self.b["kind"], conversation_id=self.b["conversation_id"],
                    turn_id=self.turn_id, on_wait=waiting))
            except QueueTimeout:
                label = (s.providers.get(shared) or {}).get("label", shared)
                self.gpus[shared] = f"The GPU stayed busy with {label} requests."
                raise ImageError(self.gpus[shared]) from None
            self.gpus[shared] = None
        if opts.get("on_demand"):
            await self._lease(pid, comfy, note)
        self.stack.push_async_callback(_free, comfy)
        self.clients[pid] = (comfy, float(opts.get("timeout") or 600.0))
        return self.clients[pid]

    async def _lease(self, pid: str, comfy: server_mod.Comfy, note) -> None:
        """The comfy helper's lease (server.lease), held to the end of the batch. While it
        waits or starts, the item's note says so (server.lease's note) and the turn's
        clock stands still; while it waits, the batch waits for the GPU
        (Batches.waits_for_gpu), and that time from its request to its end is the
        batch's wait (Batches.waited)."""
        if pid in self.refused:
            raise ImageError(self.refused[pid])
        batches, bid = self.batches, self.b["id"]
        waited = False

        async def on_wait(line: str, waits: bool) -> None:
            nonlocal waited
            waited = waited or waits
            await note(line)                        # stored before a call reads it
            batches._gpu_wait(bid, waits)

        t0 = clock()
        try:
            with self.app.llm.turn_paused(self.turn_id):
                self.leases[pid] = await self.stack.enter_async_context(server_mod.lease(
                    comfy, bid, self.b["kind"], on_wait, self.tg))
        except ImageError as e:
            self.refused[pid] = str(e)
            raise
        finally:
            batches._gpu_wait(bid, False)
            if waited:
                batches.waited[bid] = batches.waited.get(bid, 0.0) + clock() - t0

    async def check(self, pid: str, p: presets_mod.Preset,
                    graph: dict[str, Any]) -> dict[str, Any]:
        """Before a prompt is queued: `graph`, p's workflow as built for its item, with
        every file it names as ComfyUI lists it (Preset.files), else ImageError saying
        which node or file the server lacks. Asked once per node class per batch."""
        comfy, _ = self.clients[pid]
        info = self.info.setdefault(pid, {})
        want = {n["class_type"] for n in graph.values()} - set(info)
        if want:
            info.update(await comfy.object_info(want))
        return p.files(graph, info)

    async def catalog(self, pid: str):
        if pid not in self.catalogs:
            from .. import image_catalog
            router = self.app.llm.router
            p = router.s.providers[pid]
            try:
                self.catalogs[pid] = await image_catalog.load(
                    p["base_url"], provider_headers(router.s, pid),
                    transport=router.transport)
            except (httpx.ConnectError, httpx.ConnectTimeout):
                raise
            except (httpx.HTTPError, ValueError) as e:
                raise ImageError(f"ComfyUI did not list its models ({type(e).__name__}).") \
                    from None
        return self.catalogs[pid]


async def _shielded(fn) -> None:
    with anyio.CancelScope(shield=True), anyio.move_on_after(server_mod.CLEANUP_SECONDS):
        await fn()


async def _free(comfy: server_mod.Comfy) -> None:
    try:
        await _shielded(comfy.free)
    except httpx.HTTPError as e:
        log.info("comfyui free failed", extra={"event": "comfyui.free_failed",
                                               "error": type(e).__name__})


# ---- its items, tidied ---------------------------------------------------------------

ITEM_KEYS = ("prompt", *presets_mod.SOURCES, "preset", "negative", "width", "height", "seed",
             "model", "loras", "variant")


def _suffix(filename: str, none: str = "wav") -> str:
    """A sound file's or a clip's ending as ComfyUI and ffprobe read it ("mp3"): letters
    and digits only, `none` when it has none."""
    end = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    return re.sub(r"[^a-z0-9]", "", end)[:5] or none


def _takers(param: str) -> str:
    """The video presets that take `param`, or how to make one."""
    takes = [q.id for q in presets_mod.of("video").values() if q.takes(param)]
    return " or ".join(takes) if takes else f"a preset with {{{{{param}}}}} (propose_preset)"


def _int(v: Any, positive: bool = True) -> int | None:
    """A whole number from an int, a float or a digit string; None otherwise."""
    if isinstance(v, bool):
        return None
    if isinstance(v, str) and re.fullmatch(r"\s*-?\d+(\.0+)?\s*", v):
        v = float(v)
    if isinstance(v, (int, float)) and (v > 0 or not positive):
        return int(v)
    return None


def tidy(raw: dict | str) -> tuple[dict, list[str]]:
    """The agent's item as the batch reads it, and what is wrong with it, in sentences: an
    unknown field, a number that is none, loras that are no list. A string is the
    prompt. The texts are kept as it wrote them; `variant` is the preset's mode."""
    if isinstance(raw, str):
        return {"prompt": raw}, []
    out: dict[str, Any] = {}
    bad: list[str] = []
    for key, v in raw.items():
        if key in ITEM_KEYS:
            out[key] = v
        elif v not in (None, "", [], {}):
            bad.append(f"Field '{key}' is not an item field (fields: "
                       f"{', '.join(ITEM_KEYS)}).")
    for k in ("width", "height", "seed"):
        if k in out:
            n = _int(out[k], positive=k != "seed")
            if n is None and out[k] not in (None, "", 0):
                bad.append(f"{k} {out[k]!r} is not a number.")
            out[k] = n
    v = out.get("loras")
    if isinstance(v, list):
        out["loras"] = [str(x) for x in v]
    elif v not in (None, "", [], {}):
        bad.append("loras is a list of LoRA ids.")
    for k in ("prompt", "negative", *presets_mod.SOURCES, "preset", "model", "variant"):
        if k in out and out[k] is not None and not isinstance(out[k], str):
            out[k] = str(out[k])
    if "variant" in out:
        out["mode"] = out.pop("variant")
    return out, bad
