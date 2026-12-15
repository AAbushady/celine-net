"""Images and music against a fake ComfyUI: a batch under one GPU lease (one unload, one
free at its end, before the lease is released), a failed item that fails only its slot,
a Stop, its call that returns at once and fills in place without a job or waking it,
or waits with wait=true, which images an edit may start from, a model by its id or its
file and what a preset takes, the routes, the preset files, and the user's presets (an
upload with placeholders, an edit of a shipped one and its reset). A ComfyUI that starts on demand behind the comfy helper: the batch
waits for the helper's lease, renews it while held and releases it at its end; a call
with wait=true returns a batch that waits for the GPU, and the app's notice says when
it is done. Fake servers only."""
from __future__ import annotations

from chat_fixtures import Scripted, until, user_says

import contextlib
import json
from datetime import datetime, timezone

import anyio
import httpx
import pytest

from celine.backends.llm import LLM
from celine.backends.router import Router
from celine.boot import load
from celine.conversations import store as conversations, tree
from celine.core.bus import EventBus
from celine.core.services import Services
from celine.comfyui import api as comfy_api, batches as batches_mod, frames as frames_mod, \
    presets, server
from celine.image_catalog import Catalog, Resource
from celine.jobs.jobs import Jobs
from celine.skills import Registry, ToolContext, build as build_registry
from celine.skills.images import ImageGenerator
from celine.skills.clips import VideoGenerator
from celine.skills.music import MusicGenerator
from celine.turns import store as turns
from celine.core.cancel import Token
from celine.turns.runner import run_turn
from celine import attachments
from settings_fixtures import client, scratch

pytestmark = pytest.mark.anyio

PROVIDERS = {
    "swap": {"kind": "llama-swap", "label": "llama-swap", "base_url": "http://swap:1/v1",
             "models": {"big": {"caps": ["chat", "tools"]}}},
    "comfy": {"kind": "comfyui", "label": "ComfyUI", "base_url": "http://comfy:8188",
              "options": {"shares_gpu_with": "swap"},
              "models": {"anima-turbo": {"label": "Anima turbo"},
                         "krea2-turbo": {"label": "Krea 2 turbo"},
                         "krea2-identity-edit": {"label": "Krea 2 identity edit"},
                         "moss-image-edit": {"label": "MOSS-Image edit"},
                         "yue2": {"label": "YuE2"},
                         "wan2.2-5b": {"label": "Wan 2.2 5B"},
                         "ltx2.3-22b": {"label": "LTX 2.3 22B"},
                         "ltx2.3-22b-sound": {"label": "LTX 2.3 22B sound"},
                         "ltx2.3-22b-sync": {"label": "LTX 2.3 22B lip sync"}}},
}
ROLES = {"chat": {"chain": ["swap/big"]},
         "image_generation": {"chain": ["comfy/anima-turbo", "comfy/krea2-turbo",
                                        "comfy/krea2-identity-edit",
                                        "comfy/moss-image-edit"]},
         "music_generation": {"chain": ["comfy/yue2"]},
         "video_generation": {"chain": ["comfy/wan2.2-5b", "comfy/ltx2.3-22b",
                                        "comfy/ltx2.3-22b-sound",
                                        "comfy/ltx2.3-22b-sync"]}}


def png(w: int, h: int) -> bytes:
    return (b"\x89PNG\r\n\x1a\n" + (13).to_bytes(4, "big") + b"IHDR"
            + w.to_bytes(4, "big") + h.to_bytes(4, "big") + b"\x08\x02\x00\x00\x00" + b"x" * 64)


class Fake:
    """A ComfyUI at comfy and a llama-swap at swap. Prompts are p1, p2, ..."""

    def __init__(self):
        self.calls: list[str] = []
        self.bodies: dict[str, list] = {}
        self.graphs: list[dict] = []
        self.hang = False
        self.fail: set[str] = set()
        self.lacks: dict[str, str] = {}     # node class -> an input whose file is not there
        self.dead = False                   # ComfyUI answers its probe, then nothing else
        self.lm = 404                       # LoRA-Manager's answer: 404 not installed
        self.answer: dict[str, httpx.Response] = {}     # path -> what ComfyUI answers
        self.llm: LLM | None = None
        self.lease_at_free: bool | None = None
        self.queued = anyio.Event()
        self.uploaded = b""                 # the last clip that went up, as it came

    def __call__(self, request: httpx.Request) -> httpx.Response:
        host, path, method = request.url.host, request.url.path, request.method
        self.calls.append(f"{host} {method} {path}")
        if request.headers.get("content-type") == "application/json":
            self.bodies.setdefault(f"{host} {path}", []).append(json.loads(request.content))
        if host == "comfy" and self.dead and path != "/system_stats":
            raise httpx.ConnectError("refused", request=request)
        if host == "comfy" and path in self.answer:
            return self.answer[path]
        if host == "swap":
            if path == "/running":
                return httpx.Response(200, json={"running": []})
            return httpx.Response(200, json={"msg": "ok", "data": []})
        if path.startswith("/api/lm/"):
            return httpx.Response(self.lm, text="oops")
        if path.startswith("/object_info/"):
            cls = path.rsplit("/", 1)[1]
            spec = {"input": {"required": {}}}
            if cls in self.lacks:            # a combo whose list lacks the preset's file
                spec["input"]["required"][self.lacks[cls]] = [["something-else.safetensors"]]
            return httpx.Response(200, json={cls: spec})
        if path == "/upload/image":           # a clip goes up as a clip, kept as it came
            name = "celine-src.png"
            if b'.mp4"' in request.content:
                name, body = "celine-in.mp4", request.content
                start = body.find(b"\x00\x00\x00\x18ftypmp42")
                self.uploaded = body[start:body.find(b".mp4", start) + 4]
            return httpx.Response(200, json={"name": name, "subfolder": "", "type": "input"})
        if path == "/prompt":
            self.graphs.append(json.loads(request.content)["prompt"])
            self.queued.set()
            return httpx.Response(200, json={"prompt_id": f"p{len(self.graphs)}"})
        if path == "/queue" and method == "GET":
            return httpx.Response(200, json={"queue_running": [[1, f"p{len(self.graphs)}"]],
                                             "queue_pending": []})
        if path.startswith("/history/"):
            pid = path.rsplit("/", 1)[1]
            if self.hang:
                return httpx.Response(200, json={})
            if pid in self.fail:
                return httpx.Response(200, json={pid: {"status": {
                    "status_str": "error", "completed": False, "messages": [
                        ["execution_error", {"node_type": "KSampler",
                                             "exception_message": "CUDA out of memory."}]]},
                    "outputs": {}}})
            g = self.graphs[-1]
            out = {"audio": [{"filename": "celine_1.mp3", "type": "output"}]} \
                if "10" in g and "style" in g["10"]["inputs"] \
                else {"images": [{"filename": "ComfyUI_temp_1.png", "type": "temp"}]}
            outputs = {"9": out}
            if any(n["class_type"] == "SaveVideo" for n in g.values()):
                # the clip under `images` as SaveVideo lists it, then its stills; a short
                # clip's last two can be the same frame. A clip LoadVideo was given comes
                # first, as ComfyUI lists it: a preview of type input
                loaded = [n["inputs"]["file"] for n in g.values()
                          if n["class_type"] == "LoadVideo"]
                outputs = {**({"5": {"images": [{"filename": loaded[0], "type": "input"}],
                                     "animated": [True]}} if loaded else {}),
                           "12": {"images": [{"filename": f"clip_{len(self.graphs)}.mp4",
                                              "type": "output",
                                              "metadata": {"kind": "video", "width": 1280,
                                                           "height": 704, "duration": 2.04}}],
                                  "animated": [True]},
                           "20": {"images": [{"filename": f"still_{n}.png", "type": "temp"}
                                             for n in (1, 2, 3, 3)]}}
            return httpx.Response(200, json={pid: {
                "status": {"status_str": "success", "completed": True, "messages": []},
                "outputs": outputs}})
        if path == "/view":
            name = request.url.params["filename"]
            if name == "celine-in.mp4":            # the clip it was given, as it came
                return httpx.Response(200, content=self.uploaded,
                                      headers={"content-type": "video/mp4"})
            if name.endswith(".mp4"):              # each clip its own bytes
                return httpx.Response(200, content=b"\x00\x00\x00\x18ftypmp42" + b"x" * 64
                                      + name.encode(), headers={"content-type": "video/mp4"})
            if name.startswith("still_"):
                return httpx.Response(200, content=png(1280, 704) + name.encode(),
                                      headers={"content-type": "image/png"})
            if name.endswith(".mp3"):
                return httpx.Response(200, content=b"ID3" + b"x" * 64,
                                      headers={"content-type": "audio/mpeg"})
            return httpx.Response(200, content=png(832, 1216),
                                  headers={"content-type": "image/png"})
        if path == "/free":
            self.lease_at_free = bool(self.llm and self.llm.scheduler.running)
        return httpx.Response(200)

    def count(self, what: str) -> int:
        return self.calls.count(what)


@pytest.fixture
async def app(tmp_path, monkeypatch, store):
    scratch(tmp_path, monkeypatch, providers=PROVIDERS, roles=ROLES)
    monkeypatch.setattr(server, "POLL", 0.01)
    cfg = load()
    fake = Fake()
    llm = LLM(cfg, router=Router(cfg, transport=httpx.MockTransport(fake)))
    fake.llm = llm
    async with anyio.create_task_group() as tg:
        services = Services(cfg=cfg, store=store, llm=llm, bus=EventBus())
        services.batches = batches_mod.Batches(services, tg)
        services.fake = fake
        yield services
        tg.cancel_scope.cancel()


async def _call(store, cid, call_id, tool="image_generator__generate"):
    """A tool call row in a reply of `cid`, as a turn records it."""
    _, tid, _ = await user_says(store, cid, "go")
    mid = await tree.start_assistant_message(store, cid, None, tid)
    await turns.record_tool_calls(store, cid, mid, [{"id": call_id, "name": tool,
                                                     "arguments": "{}"}])

    async def emit(line, **data):
        pass
    return ToolContext(cid, tid, call_id, store, None, emit), mid


# ---- a batch -------------------------------------------------------------------------

async def test_a_batch_runs_under_one_lease_and_frees_once_at_its_end(app, store):
    fake = app.fake
    b = await app.batches.create("images", [{"prompt": "1girl, solo\nShe reads.",
                                             "seed": 7}], count=2)
    assert [i["state"] for i in b["items"]] == ["waiting", "waiting"]
    assert [i["seed"] for i in b["items"]] == [7, 8], "count: one seed each"
    b = await app.batches.run(b["id"])
    assert b["state"] == "done" and [i["state"] for i in b["items"]] == ["done", "done"]
    assert fake.count("swap POST /api/models/unload") == 1
    assert fake.count("comfy POST /prompt") == 2 and fake.count("comfy POST /free") == 1
    assert fake.calls.index("comfy POST /free") > fake.calls.index("comfy POST /prompt")
    assert fake.lease_at_free is True, "ComfyUI frees its memory before the lease ends"
    assert app.llm.scheduler.running == [] and app.llm.scheduler.waiting == []
    assert fake.graphs[0]["4"]["inputs"]["text"] == "1girl, solo\nShe reads."
    assert fake.graphs[1]["7"]["inputs"]["seed"] == 8
    att = b["items"][0]["attachment"]
    assert (att["width"], att["height"], att["media_type"]) == (832, 1216, "image/png")
    assert (await attachments.get(store, att["id"])) is not None
    assert list((app.cfg.data_dir / "images").rglob("*.png")), "kept as a file too"
    assert (await batches_mod.get(store, b["id"]))["items"] == b["items"]


async def test_a_failed_item_fails_its_slot_and_the_rest_are_made(app):
    fake = app.fake
    fake.fail = {"p1"}
    b = await app.batches.create("images", [
        {"prompt": "a"}, {"prompt": "b", "preset": "nope"}, {"prompt": "c"},
        {"prompt": "d", "width": 9000, "height": 9000}])
    assert [i["state"] for i in b["items"]] == ["waiting", "failed", "waiting", "failed"]
    assert "no preset 'nope' for new images" in b["items"][1]["error"]
    assert "9000x9000 is outside the limits" in b["items"][3]["error"], "failed, not scaled"
    b = await app.batches.run(b["id"])
    assert [i["state"] for i in b["items"]] == ["failed", "failed", "done", "failed"]
    assert b["items"][0]["error"] == "ComfyUI failed in KSampler: CUDA out of memory."
    assert fake.count("comfy POST /free") == 1 and app.llm.scheduler.running == []


async def test_an_error_answer_fails_the_item_with_comfyuis_words(app):
    app.fake.answer["/prompt"] = httpx.Response(503, json={"error": "the queue is paused"})
    b = await app.batches.create("images", [{"prompt": "a"}])
    b = await app.batches.run(b["id"])
    assert b["items"][0]["error"] == "ComfyUI at comfy:8188 returned 503: the queue is paused"


async def test_a_refused_workflow_that_is_not_json_says_comfyuis_words(app):
    app.fake.answer["/prompt"] = httpx.Response(400, text="invalid prompt")
    b = await app.batches.run((await app.batches.create("images", [{"prompt": "a"}]))["id"])
    assert b["items"][0]["error"] == "ComfyUI refused the workflow: invalid prompt."


async def test_the_probe_says_what_comfyui_answered(app, monkeypatch):
    import types
    shim = types.SimpleNamespace(**{k: getattr(httpx, k) for k in dir(httpx)
                                    if not k.startswith("__")})
    shim.AsyncClient = lambda **kw: httpx.AsyncClient(transport=httpx.MockTransport(
        lambda r: httpx.Response(502, text="<title>502 Bad Gateway</title>")), **kw)
    monkeypatch.setattr(server, "httpx", shim)
    out = await server.probe_images(app.cfg, app)
    assert out == {"state": "missing",
                   "detail": "ComfyUI at comfy:8188 returned 502: 502 Bad Gateway",
                   "why": "ComfyUI at comfy:8188 returned 502: 502 Bad Gateway"}


async def test_a_stop_interrupts_the_item_and_leaves_the_rest_unmade(app):
    fake = app.fake
    fake.hang = True
    b = await app.batches.create("images", [{"prompt": "a"}, {"prompt": "b"}])
    app.batches.start(b["id"])
    await fake.queued.wait()
    assert app.llm.scheduler.running and app.llm.scheduler.running[0].exclusive
    assert await app.batches.stop(b["id"]) is True
    b = await batches_mod.get(app.store, b["id"])
    assert b["state"] == "stopped" and [i["state"] for i in b["items"]] == ["stopped"] * 2
    assert fake.bodies["comfy /interrupt"] == [{"prompt_id": "p1"}]
    assert fake.bodies["comfy /queue"] == [{"delete": ["p1"]}]
    assert fake.count("comfy POST /free") == 1 and app.llm.scheduler.running == []
    assert await app.batches.stop(b["id"]) is False, "not running any more"


async def test_a_restart_stops_what_it_cut(app, store):
    b = await app.batches.create("images", [{"prompt": "a"}])
    assert await batches_mod.sweep(store) == 1
    b = await batches_mod.get(store, b["id"])
    assert b["state"] == "stopped" and b["items"][0]["state"] == "stopped"


async def test_music_turns_the_instrumental_lora_off_for_a_song(app):
    b = await app.batches.create("music", [
        {"style": "dream pop, airy female vocals", "lyrics": "[Verse 1]\nla",
         "instrumental": False, "title": "Glass Rain", "duration": 120}])
    b = await app.batches.run(b["id"])
    [item] = b["items"]
    assert item["state"] == "done" and item["attachment"]["filename"].startswith("glass_rain-")
    g = app.fake.graphs[0]
    assert g["14"]["inputs"]["lora_1"]["on"] is False
    assert g["10"]["inputs"]["max_duration"] == 120.0
    assert g["10"]["inputs"]["seed"] == g["5"]["inputs"]["seed"] == item["seed"]


async def test_a_track_says_how_long_it_lasts_and_how_long_it_took_to_make(app, monkeypatch):
    from celine.skills.music import item_line
    asked = []

    async def lasts(data, ext):
        asked.append(ext)
        return 95.62
    monkeypatch.setattr(frames_mod, "lasts", lasts)
    b = await app.batches.run((await app.batches.create("music", [
        {"style": "ambient drone", "title": "Harbor Lights"}]))["id"])
    [item] = b["items"]
    assert asked == ["mp3"] and item["lasts"] == 95.6
    assert item_line({**item, "seconds": 41.0}, app.cfg).endswith(
        "Harbor Lights (instrumental), seed " + str(item["seed"]) + ", 1:36 long, made in 41 s.")

    async def unread(data, ext):
        raise frames_mod.FramesError("ffprobe is not in the app's image.")
    monkeypatch.setattr(frames_mod, "lasts", unread)
    b = await app.batches.run((await app.batches.create("music", [{"style": "ambient"}]))["id"])
    [item] = b["items"]
    assert item["state"] == "done" and "lasts" not in item, "the track stands without its length"
    assert ", made in " in item_line(item, app.cfg) and " long, " not in item_line(item, app.cfg)


async def test_one_lease_per_gpu_and_a_busy_gpu_fails_the_rest_at_once(app, monkeypatch):
    from celine.backends.queue import QueueTimeout
    s = app.llm.router.s
    monkeypatch.setitem(s.providers, "comfy2", {**s.providers["comfy"], "label": "ComfyUI 2"})
    leases, busy = [], False

    @contextlib.asynccontextmanager
    async def gpu_lease(pid, **_):
        leases.append(pid)
        if busy:
            raise QueueTimeout("busy")
        yield
    monkeypatch.setattr(app.llm, "gpu_lease", gpu_lease)

    async def note(*_a, **_k):
        pass
    b = {"kind": "images", "conversation_id": None}
    async with contextlib.AsyncExitStack() as stack:
        servers = batches_mod._Servers(app.batches, b, stack, app.batches.tg, None)
        await servers.get("comfy", note)
        await servers.get("comfy2", note)
    assert leases == ["swap"], "two servers on one GPU: one lease"
    leases.clear()
    busy = True
    async with contextlib.AsyncExitStack() as stack:
        servers = batches_mod._Servers(app.batches, b, stack, app.batches.tg, None)
        for pid in ("comfy", "comfy2", "comfy"):
            with pytest.raises(presets.ImageError, match="stayed busy with llama-swap"):
                await servers.get(pid, note)
    assert leases == ["swap"], "the GPU is asked once, the rest fail at once"


async def test_music_made_outside_a_chat_says_nothing_of_hearing_it(app, store):
    skill = MusicGenerator(app.cfg)
    skill.app = app
    for kind, said in (("background", False), ("chat", True)):
        ctx, _ = await _call(store, await conversations.create(store, kind=kind), "m1",
                             "music_generator__generate")
        r = await skill.generate(ctx, items=[{"style": "ambient"}])
        assert ("hears each one in this conversation" in r.content) is said, kind
        await skill.stop(ctx, batch=r.content.split()[1])


async def test_a_clip_is_stored_with_its_stills_kept_with_it_and_looked_at(app, store,
                                                                         monkeypatch):
    skill = VideoGenerator(app.cfg)
    skill.app = app
    cid = await conversations.create(store)
    ctx, _ = await _call(store, cid, "v1", "video_generator__generate")
    r = await skill.generate(ctx, items=[{"prompt": "She turns to the window.",
                                          "seconds": 2}], wait=True)
    assert not r.is_error, r.content
    [b] = await batches_mod.list_batches(store, "video", conversation=cid)
    [item] = b["items"]
    assert item["state"] == "done" and (item["length"], item["fps"]) == (49, 24)
    g = app.fake.graphs[0]
    assert g["8"]["inputs"]["length"] == 49 and g["11"]["inputs"]["fps"] == 24
    assert "7" not in g and "start_image" not in g["8"]["inputs"], "no picture: no start"
    clip = item["attachment"]
    assert clip["media_type"] == "video/mp4" and clip["filename"].endswith(".mp4")
    assert (clip["width"], clip["height"], clip["duration"]) == (1280, 704, 2.04)
    assert len(item["frames"]) == 3, "the same last frame is stored once"
    assert not await attachments.images(store, cid), "its stills are not the chat's images"

    out = await skill.keep(ctx, clips=[clip["id"][:8]])
    assert not out.is_error, out.content
    for f in [clip, *item["frames"]]:
        assert (await attachments.get(store, f["id"]))["life"] == "kept", f["filename"]

    async def sees(*_a):
        return True
    monkeypatch.setattr(attachments, "turn_sees_images", sees)
    look = await skill.look(ctx, clips=[clip["id"][:8]])
    assert "3 stills, first to last: She turns to the window." in look.content
    assert [s["id"] for s in look.display["see"]] == [f["id"] for f in item["frames"]]

    # frames sampled from the clip itself, each with its time, kept with the call alone
    asked = []

    async def sample(data: bytes, n: int):
        asked.append((len(data) > 0, n))
        return 49, [frames_mod.Frame(i, round(i / 24, 2), b"\xff\xd8 frame %d" % i)
                    for i in frames_mod.picks(49, n)]
    monkeypatch.setattr(frames_mod, "sample", sample)
    look = await skill.look(ctx, clips=[clip["id"][:8]], frames=3)
    assert not look.is_error and asked == [(True, 3)], look.content
    assert "3 of its 49 frames, first to last: She turns to the window." in look.content
    assert look.content.splitlines()[-3:] == ["   frame 1: 0 s (frame 1 of 49)",
                                              "   frame 2: 1 s (frame 25 of 49)",
                                              "   frame 3: 2 s (frame 49 of 49)"]
    seen = look.display["see"]
    assert len(seen) == 3 and all(s["media_type"] == "image/jpeg" for s in seen)
    assert not await attachments.images(store, cid), "kept with the call, not the chat's"
    too_many = await skill.look(ctx, clips=[clip["id"][:8]], frames=frames_mod.MOST + 1)
    assert too_many.is_error and f"at most {frames_mod.MOST}" in too_many.content

    async def broken(data: bytes, n: int):
        raise frames_mod.FramesError("ffmpeg is not in the app's image.")
    monkeypatch.setattr(frames_mod, "sample", broken)
    look = await skill.look(ctx, clips=[clip["id"][:8]], frames=4)
    assert look.is_error and "its frames could not be sampled: ffmpeg is not" in look.content

    # from a picture: the picture goes up and starts the clip, its shape sets the size
    made_ctx, _ = await _call(store, cid, "i1")
    pic = ImageGenerator(app.cfg)
    pic.app = app
    await pic.generate(made_ctx, items=[{"prompt": "1girl"}], wait=True)
    [ib] = await batches_mod.list_batches(store, "images", conversation=cid)
    src = ib["items"][0]["attachment"]
    ctx2, _ = await _call(store, cid, "v2", "video_generator__generate")
    r = await skill.generate(ctx2, items=[{"prompt": "Her hair moves.",
                                           "source": src["id"][:8]}], wait=True)
    assert not r.is_error, r.content
    g = app.fake.graphs[-1]
    assert g["7"]["inputs"]["image"] == "celine-src.png" and g["8"]["inputs"]["start_image"]
    assert g["8"]["inputs"]["width"] < g["8"]["inputs"]["height"], "the picture's shape"


async def test_an_ltx_clip_switches_its_picture_nodes_off_without_a_picture(app, store):
    """LTX's picture nodes cannot simply go like Wan's start image: without a picture
    `no_image` switches them to a blank and bypasses them; with one, the picture runs
    through them."""
    skill = VideoGenerator(app.cfg)
    skill.app = app
    cid = await conversations.create(store)
    ctx, _ = await _call(store, cid, "v1", "video_generator__generate")
    r = await skill.generate(ctx, items=[{"prompt": "Rain on the window.", "seconds": 2,
                                          "preset": "ltx2.3-22b"}], wait=True)
    assert not r.is_error, r.content
    g = app.fake.graphs[-1]
    assert "12" not in g and "on_false" not in g["14"]["inputs"], "no picture: its node goes"
    assert g["14"]["inputs"]["switch"] is True
    assert g["18"]["inputs"]["bypass"] is True and g["29"]["inputs"]["bypass"] is True
    assert g["17"]["inputs"]["length"] == g["19"]["inputs"]["frames_number"] == 49, "8n + 1"
    assert g["10"]["inputs"]["values.a"] == 1280 and g["11"]["inputs"]["values.a"] == 704

    made_ctx, _ = await _call(store, cid, "i1")
    pic = ImageGenerator(app.cfg)
    pic.app = app
    await pic.generate(made_ctx, items=[{"prompt": "1girl"}], wait=True)
    [ib] = await batches_mod.list_batches(store, "images", conversation=cid)
    src = ib["items"][0]["attachment"]
    ctx2, _ = await _call(store, cid, "v2", "video_generator__generate")
    r = await skill.generate(ctx2, items=[{"prompt": "Her hair moves.", "preset": "ltx2.3-22b",
                                           "source": src["id"][:8]}], wait=True)
    assert not r.is_error, r.content
    g = app.fake.graphs[-1]
    assert g["12"]["inputs"]["image"] == "celine-src.png" and g["14"]["inputs"]["on_false"]
    assert g["14"]["inputs"]["switch"] is False
    assert g["18"]["inputs"]["bypass"] is False and g["29"]["inputs"]["bypass"] is False
    ltx = presets.of("video")["ltx2.3-22b"]
    assert "no_image" not in [x["name"] for x in presets.view(ltx)["parameters"]]
    assert not any(f["key"] == "default.no_image" for f in presets.fields(ltx))


async def test_a_clip_takes_a_second_picture_where_its_preset_has_one(app, store):
    """Bug #149: a first-last-frame workflow takes its end frame through {{image2}}. With
    source2 both pictures go up, each into its own node; without it the end frame's node
    goes; source2 to a preset without {{image2}} fails naming the presets that take one."""
    import tomllib
    folder = presets.folder("video")
    data = tomllib.loads((folder / "wan2.2-5b.toml").read_text(encoding="utf-8"))
    wf = json.loads((folder / "wan2.2-5b.json").read_text(encoding="utf-8"))
    wf["21"] = {"class_type": "LoadImage", "inputs": {"image": "end.png"}}
    wf["8"]["inputs"]["end_image"] = ["21", 0]
    data["parameters"]["image2"] = {"inputs": [["21", "image"]]}
    presets.save("video", "wan2.2-5b", data, wf, "edited")
    wan = presets.of("video")["wan2.2-5b"]
    assert "Takes a second picture as `source2`" in presets.docs(wan, True)
    assert "image2" not in [x["name"] for x in presets.view(wan)["parameters"]]

    cid = await conversations.create(store)
    made_ctx, _ = await _call(store, cid, "i1")
    pic = ImageGenerator(app.cfg)
    pic.app = app
    await pic.generate(made_ctx, items=[{"prompt": "a room"}], wait=True)
    [ib] = await batches_mod.list_batches(store, "images", conversation=cid)
    src = ib["items"][0]["attachment"]["id"][:8]
    skill = VideoGenerator(app.cfg)
    skill.app = app

    ctx, _ = await _call(store, cid, "v1", "video_generator__generate")
    r = await skill.generate(ctx, items=[{"prompt": "The light moves.", "source": src,
                                          "source2": src}], wait=True)
    assert not r.is_error and f"Second picture {src}." in r.content, r.content
    g = app.fake.graphs[-1]
    assert g["7"]["inputs"]["image"] == g["21"]["inputs"]["image"] == "celine-src.png"
    assert g["8"]["inputs"]["start_image"] == ["7", 0]
    assert g["8"]["inputs"]["end_image"] == ["21", 0]

    ctx, _ = await _call(store, cid, "v2", "video_generator__generate")
    r = await skill.generate(ctx, items=[{"prompt": "The light moves.", "source": src}],
                             wait=True)
    assert not r.is_error, r.content
    g = app.fake.graphs[-1]
    assert "21" not in g and "end_image" not in g["8"]["inputs"], "no end frame: its node goes"
    assert g["8"]["inputs"]["start_image"] == ["7", 0]

    ctx, _ = await _call(store, cid, "v3", "video_generator__generate")
    r = await skill.generate(ctx, items=[{"prompt": "The light moves.", "source": src,
                                          "source2": src, "preset": "ltx2.3-22b"}],
                             wait=True)
    assert "takes no second picture: leave source2 out, or use wan2.2-5b." in r.content, \
        r.content


async def test_a_clip_follows_the_motion_of_another_clip_where_its_preset_takes_one(
        app, store, monkeypatch):
    """Bug #183: a character swap takes a driving clip through {{motion}}. The clip goes up
    into its node, and the new clip has its frames at their rate (or `seconds` of them) and
    the picture's shape; a clip in the box comes in first. Motion to a preset without it, a
    preset with it and no motion, a picture as the motion and more seconds than the motion
    clip has each fail with the reason."""
    import tomllib
    from celine import box_files
    probed: list[str] = []

    async def stream(data: bytes, ext: str):
        probed.append(ext)
        return frames_mod.Stream(frames=99, fps=16.0, width=832, height=480)
    monkeypatch.setattr(frames_mod, "stream", stream)

    async def boxed(cfg, rel, *, transport=None):
        if rel != "~/moves/dance.mp4":
            raise FileNotFoundError(f"No file {rel} in the shellbox home.")
        yield b"\x00\x00\x00\x18ftypmp42 a dance"
    monkeypatch.setattr(box_files, "stream", boxed)

    cid = await conversations.create(store)
    made_ctx, _ = await _call(store, cid, "i1")
    pic = ImageGenerator(app.cfg)
    pic.app = app
    await pic.generate(made_ctx, items=[{"prompt": "a dancer"}], wait=True)
    [ib] = await batches_mod.list_batches(store, "images", conversation=cid)
    src = ib["items"][0]["attachment"]["id"][:8]
    skill = VideoGenerator(app.cfg)
    skill.app = app
    ctx, _ = await _call(store, cid, "v0", "video_generator__generate")
    r = await skill.generate(ctx, items=[{"prompt": "She dances."}], wait=True)
    assert not r.is_error, r.content
    [vb] = await batches_mod.list_batches(store, "video", conversation=cid)
    moves = vb["items"][0]["attachment"]["id"][:8]

    folder = presets.folder("video")
    data = tomllib.loads((folder / "wan2.2-5b.toml").read_text(encoding="utf-8"))
    wf = json.loads((folder / "wan2.2-5b.json").read_text(encoding="utf-8"))
    wf["21"] = {"class_type": "LoadVideo", "inputs": {"file": "drive.mp4"}}
    data["parameters"]["motion"] = {"inputs": [["21", "file"]]}
    presets.save("video", "wan2.2-5b", data, wf, "edited")
    wan = presets.of("video")["wan2.2-5b"]
    assert wan.task == "video" and "Follows a motion clip" in presets.docs(wan, True)
    assert "motion" not in [x["name"] for x in presets.view(wan)["parameters"]]

    async def made(call: str, item: dict) -> tuple[str, dict]:
        ctx, _ = await _call(store, cid, call, "video_generator__generate")
        r = await skill.generate(ctx, items=[item], wait=True)
        b = (await batches_mod.list_batches(store, "video", conversation=cid))[0]
        return r.content, b

    said, b = await made("v1", {"prompt": "She dances.", "source": src, "motion": moves})
    item = b["items"][0]
    assert item["state"] == "done" and f"Motion of clip {moves} (" in said, said
    assert item["preset"] == "wan2.2-5b" and item["motion"]["id"].startswith(moves)
    assert (item["length"], item["fps"]) == (97, 16.0), "its frames at their rate, 4n + 1"
    assert item["height"] > item["width"], "the picture's shape, not the motion clip's"
    g = app.fake.graphs[-1]
    assert g["21"]["inputs"]["file"] == "celine-in.mp4", "the motion clip went up into its node"
    assert g["7"]["inputs"]["image"] == "celine-src.png"
    assert (g["8"]["inputs"]["length"], g["11"]["inputs"]["fps"]) == (97, 16.0)
    shown = comfy_api.Batch.model_validate(batches_mod.view(b)).items[0]
    assert shown.motion is not None, "the page's answer has it"

    said, b = await made("v2", {"prompt": "She dances.", "source": src, "motion": moves,
                                "seconds": 2})
    assert b["items"][0]["length"] == 33, said
    said, b = await made("v3", {"prompt": "She dances.", "source": src,
                                "motion": "~/moves/dance.mp4"})
    assert b["items"][0]["state"] == "done" and "(dance.mp4)." in said, said
    assert probed[-1] == "mp4"

    said, _ = await made("v4", {"prompt": "She dances.", "source": src, "motion": moves,
                                "seconds": 10})
    assert "has 99 frames (6.2 s): a clip that follows it lasts that long at most." in said
    said, _ = await made("v5", {"prompt": "She dances.", "motion": moves,
                                "preset": "ltx2.3-22b"})
    assert "follows no motion clip: leave motion out, or use wan2.2-5b." in said, said
    said, _ = await made("v6", {"prompt": "She dances.", "preset": "wan2.2-5b"})
    assert "follows a motion clip: give motion, a clip's short id" in said, said
    said, _ = await made("v7", {"prompt": "She dances.", "motion": src})
    assert "is not a clip: motion is a clip's short id or a video file" in said, said


async def test_a_clip_moves_to_a_track_from_the_second_it_is_given(app, store, monkeypatch):
    """A clip with a track goes to the preset that takes one, also when another comes first
    in the list: the track goes up into its node, cut from track_start for the clip's own
    seconds, and the clip keeps it as its sound. A track can be an audio file in its box,
    brought in first. A track to a preset without one, a preset with one and no track, a
    picture as the track and a window past the track's end each fail with the reason."""
    import io
    import wave
    from celine import box_files
    wav = io.BytesIO()
    with wave.open(wav, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(8000)
        w.writeframes(b"\x00\x00" * 8000)
    boxed: list[str] = []

    async def stream(cfg, rel, *, transport=None):
        boxed.append(rel)
        if rel != "~/song/vocals.wav":
            raise FileNotFoundError(f"No file {rel} in the shellbox home.")
        yield wav.getvalue()
    monkeypatch.setattr(box_files, "stream", stream)

    cid = await conversations.create(store)
    made_ctx, _ = await _call(store, cid, "i1")
    pic = ImageGenerator(app.cfg)
    pic.app = app
    await pic.generate(made_ctx, items=[{"prompt": "a stage"}], wait=True)
    [ib] = await batches_mod.list_batches(store, "images", conversation=cid)
    src = ib["items"][0]["attachment"]["id"][:8]
    tune_ctx, _ = await _call(store, cid, "m1", "music_generator__generate")
    tune = MusicGenerator(app.cfg)
    tune.app = app
    await tune.generate(tune_ctx, items=[{"style": "synth pop", "title": "Neon"}], wait=True)
    [mb] = await batches_mod.list_batches(store, "music", conversation=cid)
    track = mb["items"][0]["attachment"]["id"][:8]
    skill = VideoGenerator(app.cfg)
    skill.app = app

    ctx, _ = await _call(store, cid, "v1", "video_generator__generate")
    r = await skill.generate(ctx, items=[{"prompt": "She sings.", "source": src, "seconds": 5,
                                          "track": track, "track_start": 12.5}], wait=True)
    assert not r.is_error, r.content
    assert f"To track {track} (neon-" in r.content and "from 12.5 s." in r.content, r.content
    [vb] = await batches_mod.list_batches(store, "video", conversation=cid)
    item = vb["items"][0]
    assert item["preset"] == "ltx2.3-22b-sync" and item["track_start"] == 12.5
    assert item["length"] == 121 and item["fps"] == 24
    g = app.fake.graphs[-1]
    assert g["48"]["inputs"]["audio"] == "celine-src.png", "the track went up into its node"
    assert g["50"]["inputs"]["start_index"] == 12.5
    assert g["49"]["inputs"]["values.a"] == 121 and g["49"]["inputs"]["values.b"] == 24
    assert g["38"]["inputs"]["audio"] == ["50", 0], "the clip keeps the cut track"
    shown = comfy_api.Batch.model_validate(batches_mod.view(vb)).items[0]
    assert shown.track is not None and shown.track_start == 12.5, "the page's answer has it"

    ctx, _ = await _call(store, cid, "v2", "video_generator__generate")
    r = await skill.generate(ctx, items=[{"prompt": "She sings.", "source": src,
                                          "track": "~/song/vocals.wav"}], wait=True)
    assert not r.is_error and "(vocals.wav) from 0 s." in r.content, r.content
    assert boxed == ["~/song/vocals.wav"]
    missing = await skill.generate(ctx, items=[{"prompt": "She sings.",
                                                "track": "~/song/gone.wav"}])
    assert missing.is_error and missing.content == "No file ~/song/gone.wav in the shellbox home."

    for item, why in (
            ({"track": track, "preset": "wan2.2-5b"},
             "Wan 2.2 5B moves to no track: leave track out, or use ltx2.3-22b-sync."),
            ({"preset": "ltx2.3-22b-sync"},
             "LTX 2.3 22B lip sync moves to a track: give track, a track's short id or an "
             "audio file in your box."),
            ({"track": src}, "is not a sound file: track is a track or an audio file"),
            ({"track": track, "track_start": -1}, "track_start is the second the clip starts")):
        ctx, _ = await _call(store, cid, f"x{len(why)}", "video_generator__generate")
        r = await skill.generate(ctx, items=[{"prompt": "She sings.", **item}], wait=True)
        assert why in r.content, r.content

    async def lasts(data: bytes, ext: str) -> float:
        return 8.0
    monkeypatch.setattr(frames_mod, "lasts", lasts)
    ctx, _ = await _call(store, cid, "v9", "video_generator__generate")
    r = await skill.generate(ctx, items=[{"prompt": "She sings.", "seconds": 5, "track": track,
                                          "track_start": 4}], wait=True)
    assert "lasts 8.0 s: from 4 s it has 4.0 s, and the clip lasts 5.0 s. Start it sooner" \
        in r.content, r.content

    ctx, _ = await _call(store, cid, "v10", "video_generator__generate")
    r = await skill.generate(ctx, items=[{"prompt": "Snow falls."}], wait=True)
    assert not r.is_error, r.content
    [last, *_] = await batches_mod.list_batches(store, "video", conversation=cid)
    assert last["items"][0]["preset"] == "wan2.2-5b", "no track: a preset without one"


async def test_two_batches_made_in_the_same_millisecond_list_the_later_one_first(store):
    """A millisecond is coarse: two batches can share their created_at. Their ids are
    random, so the later one is first by the order they were made in, never by id."""
    at = "2026-10-05T10:00:00.000+00:00"
    for bid in ("f" * 32, "0" * 32):        # made in this order, which their ids reverse
        await batches_mod._insert(store, {
            "id": bid, "kind": "video", "conversation_id": None, "tool_call_id": None,
            "state": "done", "items": [], "created_at": at, "finished_at": at})
    listed = await batches_mod.list_batches(store, "video")
    assert [b["id"] for b in listed] == ["0" * 32, "f" * 32]


# ---- ComfyUI's templates (comfyui/templates.py) ---------------------------------------------

def _spec(*required: tuple) -> dict:
    return {"input": {"required": dict(required)}, "input_order": {"required": [n for n, _ in required]}}


TEMPLATE_INFO = {
    "CheckpointLoaderSimple": _spec(("ckpt_name", [["base.safetensors"]])),
    "LoraLoaderModelOnly": _spec(("model", ["MODEL", {}]), ("lora_name", [["style.safetensors"]]),
                                 ("strength_model", ["FLOAT", {"default": 1.0}])),
    "CLIPTextEncode": _spec(("text", ["STRING", {"multiline": True}]), ("clip", ["CLIP", {}])),
    "KSampler": _spec(("model", ["MODEL", {}]),
                      ("seed", ["INT", {"default": 0, "control_after_generate": True}]),
                      ("steps", ["INT", {"default": 20}]), ("cfg", ["FLOAT", {"default": 8.0}]),
                      ("sampler_name", [["euler", "dpmpp_2m"]]), ("scheduler", [["normal", "karras"]]),
                      ("positive", ["CONDITIONING", {}]), ("negative", ["CONDITIONING", {}]),
                      ("latent_image", ["LATENT", {}]), ("denoise", ["FLOAT", {"default": 1.0}]),
                      ("shift", ["FLOAT", {"default": 3.0}])),
    "LoadImage": _spec(("image", [["a.png"], {"image_upload": True}])),
    "ResizeImageMaskNode": _spec(
        ("input", ["COMFY_MATCHTYPE_V3", {}]),
        ("resize_type", ["COMFY_DYNAMICCOMBO_V3", {"options": [
            {"key": "scale dimensions", "inputs": {"required": {"width": ["INT", {}],
                                                                "height": ["INT", {}]}}},
            {"key": "scale by multiplier", "inputs": {"required": {"multiplier": ["FLOAT", {}]}}}]}]),
        ("scale_method", ["COMBO", {"options": ["lanczos", "area"]}])),
    "VAEEncode": _spec(("pixels", ["IMAGE", {}]), ("vae", ["VAE", {}])),
    "VAEDecode": _spec(("samples", ["LATENT", {}]), ("vae", ["VAE", {}])),
    "SaveImage": _spec(("images", ["IMAGE", {}]), ("filename_prefix", ["STRING", {}])),
    "ImageCompare": _spec(("compare_view", ["IMAGECOMPARE", {"socketless": True}])),
}


def _template_page() -> dict:
    """An invented template as ComfyUI's page saves it: a bypassed LoRA and a reroute between the model
    and the sampler, the page's own primitive on the seed, a subgraph holding the prompt's encoder with the
    prompt on its node, a resize by a dynamic choice, a note and a page view."""
    def n(nid, typ, inputs=(), outputs=(), widgets=None, mode=0, **kw):
        return {"id": nid, "type": typ, "mode": mode, "inputs": list(inputs), "outputs": list(outputs),
                "widgets_values": widgets if widgets is not None else [], **kw}
    links = [[1, 1, 0, 2, 0, "MODEL"], [4, 2, 0, 3, 0, "MODEL"], [5, 3, 0, 4, 0, "MODEL"],
             [6, 10, 0, 4, 1, "CONDITIONING"], [7, 5, 0, 4, 2, "CONDITIONING"],
             [8, 6, 0, 4, 3, "LATENT"], [9, 9, 0, 4, 4, "INT"], [10, 1, 1, 5, 0, "CLIP"],
             [11, 7, 0, 6, 0, "IMAGE"], [12, 1, 2, 6, 1, "VAE"], [13, 8, 0, 7, 0, "IMAGE"],
             [14, 1, 1, 10, 0, "CLIP"], [15, 4, 0, 13, 0, "LATENT"], [16, 1, 2, 13, 1, "VAE"],
             [17, 13, 0, 14, 0, "IMAGE"]]
    nodes = [
        n(1, "CheckpointLoaderSimple", widgets=["base.safetensors"]),
        n(2, "LoraLoaderModelOnly", [{"name": "model", "type": "MODEL", "link": 1}],
          [{"name": "MODEL", "type": "MODEL", "links": [4]}], ["fancy.safetensors", 0.7], mode=4,
          properties={"models": [{"name": "fancy.safetensors", "url": "https://example.org/fancy",
                                  "directory": "loras"}]}),
        n(3, "Reroute", [{"name": "", "type": "*", "link": 4}], [{"name": "", "type": "*", "links": [5]}]),
        n(4, "KSampler", [{"name": "model", "type": "MODEL", "link": 5},
                          {"name": "positive", "type": "CONDITIONING", "link": 6},
                          {"name": "negative", "type": "CONDITIONING", "link": 7},
                          {"name": "latent_image", "type": "LATENT", "link": 8},
                          {"name": "seed", "type": "INT", "widget": {"name": "seed"}, "link": 9}],
          [{"name": "LATENT", "type": "LATENT", "links": [15]}],
          [123, "randomize", 25, 6.5, "dpmpp_2m", "karras", 0.8]),
        n(5, "CLIPTextEncode", [{"name": "clip", "type": "CLIP", "link": 10}],
          [{"name": "CONDITIONING", "type": "CONDITIONING", "links": [7]}], ["blurry"]),
        n(6, "VAEEncode", [{"name": "pixels", "type": "IMAGE", "link": 11},
                           {"name": "vae", "type": "VAE", "link": 12}]),
        n(7, "ResizeImageMaskNode", [{"name": "input", "type": "IMAGE,MASK", "link": 13}],
          widgets=["scale dimensions", 640, 480, "lanczos"]),
        n(8, "LoadImage", widgets=["photo.png", "image"]),
        n(9, "PrimitiveNode", outputs=[{"name": "INT", "type": "INT", "links": [9]}],
          widgets=[777, "fixed"]),
        n(10, "sg-one", [{"name": "clip", "type": "CLIP", "link": 14},
                         {"name": "text", "label": "prompt", "type": "STRING", "widget": {"name": "text"},
                          "link": None}],
          [{"name": "CONDITIONING", "type": "CONDITIONING", "links": [6]}], ["a red fox in snow"]),
        n(11, "Note", widgets=["Load the models first."]),
        n(12, "ImageCompare", widgets=[{"a": 1}]),
        n(13, "VAEDecode", [{"name": "samples", "type": "LATENT", "link": 15},
                            {"name": "vae", "type": "VAE", "link": 16}]),
        n(14, "SaveImage", [{"name": "images", "type": "IMAGE", "link": 17}], widgets=["fox"])]
    sub = {"id": "sg-one", "inputs": [{"name": "clip", "type": "CLIP", "linkIds": [101]},
                                      {"name": "text", "type": "STRING", "linkIds": [102]}],
           "outputs": [{"name": "CONDITIONING", "type": "CONDITIONING", "linkIds": [103]}],
           "nodes": [n(50, "CLIPTextEncode", [{"name": "text", "type": "STRING", "widget": {"name": "text"},
                                               "link": 102},
                                              {"name": "clip", "type": "CLIP", "link": 101}],
                       [{"name": "CONDITIONING", "type": "CONDITIONING", "links": [103]}], [""])],
           "links": [{"id": 101, "origin_id": -10, "origin_slot": 0, "target_id": 50, "target_slot": 1},
                     {"id": 102, "origin_id": -10, "origin_slot": 1, "target_id": 50, "target_slot": 0},
                     {"id": 103, "origin_id": 50, "origin_slot": 0, "target_id": -20, "target_slot": 0}]}
    return {"nodes": nodes, "links": links, "definitions": {"subgraphs": [sub]}}


def test_a_template_comes_out_in_api_format_as_its_page_runs_it():
    """comfyui/templates.api: widget values named by the class's inputs (a seed's "after generate" and an
    upload's value passed over, a dynamic choice with its option's inputs, a widget newer than the
    template at its default), a subgraph's node under its node's id with the value on its node, a bypassed
    node and a reroute passed through, the page's primitive's value in its place, notes gone and the
    page's view left out and named."""
    from celine.comfyui import templates as templates_mod
    res = templates_mod.api(_template_page(), TEMPLATE_INFO)
    assert res.problems == []
    assert set(res.graph) == {"1", "4", "5", "6", "7", "8", "10:50", "13", "14"}
    assert res.graph["4"] == {"class_type": "KSampler", "inputs": {
        "seed": 777, "steps": 25, "cfg": 6.5, "sampler_name": "dpmpp_2m", "scheduler": "karras",
        "denoise": 0.8, "shift": 3.0, "model": ["1", 0], "positive": ["10:50", 0],
        "negative": ["5", 0], "latent_image": ["6", 0]}}
    assert res.graph["10:50"]["inputs"] == {"text": "a red fox in snow", "clip": ["1", 1]}
    assert res.graph["7"]["inputs"] == {"resize_type": "scale dimensions", "resize_type.width": 640,
                                        "resize_type.height": 480, "scale_method": "lanczos",
                                        "input": ["8", 0]}
    assert res.graph["8"]["inputs"] == {"image": "photo.png"}
    assert res.placed == {"prompt": ["10:50 text"]}
    assert res.left_out == ["12 (ImageCompare)"]
    assert templates_mod.missing_files(res, TEMPLATE_INFO) == [], "the bypassed LoRA's file is not asked"

    page = _template_page()
    page["nodes"][1]["mode"] = 0                        # the LoRA on: its file is one ComfyUI lacks
    res = templates_mod.api(page, TEMPLATE_INFO)
    assert res.graph["4"]["inputs"]["model"] == ["2", 0], "through the reroute"
    assert templates_mod.missing_files(res, TEMPLATE_INFO) == [
        {"name": "fancy.safetensors", "url": "https://example.org/fancy", "directory": "loras"}]
    del TEMPLATE_INFO["VAEEncode"]
    try:
        res = templates_mod.api(_template_page(), TEMPLATE_INFO)
        assert "Node 6 is VAEEncode, which this ComfyUI does not have." in res.problems
    finally:
        TEMPLATE_INFO["VAEEncode"] = _spec(("pixels", ["IMAGE", {}]), ("vae", ["VAE", {}]))


def test_a_subgraph_value_shown_from_an_inner_widget_reaches_every_input_it_feeds():
    """A subgraph's node that shows its values as inner nodes' widgets (the page's proxyWidgets, no
    widgets_values of its own): each value is the shown widget's, and reaches a math node's sockets too; a
    socket whose link leads to no value is named (bug 184)."""
    from celine.comfyui import templates as templates_mod
    info = {**TEMPLATE_INFO,
            "PrimitiveInt": _spec(("value", ["INT", {"control_after_generate": "fixed"}])),
            "ComfyMathExpression": _spec(
                ("expression", ["STRING", {"multiline": True}]),
                ("values", ["COMFY_AUTOGROW_V3", {"template": {"input": {"required": {
                    "value": ["FLOAT,INT,BOOLEAN", {}]}}}, "names": ["a", "b", "c"], "min": 1}]))}

    def n(nid, typ, inputs=(), widgets=(), mode=0):
        return {"id": nid, "type": typ, "mode": mode, "inputs": list(inputs), "outputs": [],
                "widgets_values": list(widgets)}

    def widget(name, lid):
        return {"name": name, "type": "INT", "widget": {"name": name}, "link": lid}

    def socket(name, lid):
        return {"name": name, "type": "FLOAT,INT,BOOLEAN", "link": lid}

    def link(lid, origin, slot, target, tslot):
        return {"id": lid, "origin_id": origin, "origin_slot": slot, "target_id": target, "target_slot": tslot}

    sub = {"id": "sg-two", "inputs": [{"name": "length", "type": "INT"}, {"name": "overlap", "type": "INT"}],
           "nodes": [n(64, "PrimitiveInt", [widget("value", 201)], [17, "fixed"]),
                     n(60, "PrimitiveInt", [widget("value", 202)], [49, "fixed"]),
                     n(61, "PrimitiveInt", [widget("value", 203)], [3, "fixed"]),
                     n(62, "ComfyMathExpression", [socket("values.a", 204), socket("values.b", 205),
                                                   socket("values.c", 206), socket("values.d", None)],
                       ["(a - b) * c"]),
                     n(63, "PrimitiveInt", widgets=[2, "fixed"], mode=2)],
           "links": [link(201, -10, 0, 64, 0), link(202, -10, 0, 60, 0), link(203, -10, 1, 61, 0),
                     link(204, -10, 0, 62, 0), link(205, -10, 1, 62, 1), link(206, 63, 0, 62, 2)]}
    shell = n(20, "sg-two", [{"name": "length", "label": "frames", "type": "INT",
                              "widget": {"name": "length"}, "link": None}])
    shell["properties"] = {"proxyWidgets": [["60", "value"], ["61", "value"]]}
    res = templates_mod.api({"nodes": [shell], "links": [], "definitions": {"subgraphs": [sub]}}, info)
    assert res.graph["20:62"]["inputs"] == {"expression": "(a - b) * c", "values.a": 49, "values.b": 3}
    assert res.graph["20:64"]["inputs"] == {"value": 49}, "the shown widget's value, not its own"
    assert res.placed == {"frames": ["20:64 value", "20:60 value", "20:62 values.a"],
                          "overlap": ["20:61 value", "20:62 values.b"]}
    assert res.problems == ["Node 20:62 (ComfyMathExpression) has no values.c: the link into it leads to "
                            "no value."]


async def test_the_templates_are_listed_and_one_is_read_as_a_workflow(app, store):
    """list_templates lists the ones that run here, by words; read_template gives one in API format with
    where its values went, the files it reads and saves and those ComfyUI lacks, in parts when long."""
    from celine.comfyui import proposals, templates as templates_mod
    templates_mod._index.clear()
    proposals._infos.clear()
    page = _template_page()
    page["nodes"][1]["mode"] = 0
    index = [{"type": "image", "title": "Image", "templates": [
        {"name": "image_fox", "title": "Fox in snow", "description": "A fox from a photo.",
         "tags": ["Image to Image"], "models": ["Base"], "size": 7 * 2 ** 30,
         "io": {"inputs": [{"nodeId": 8, "nodeType": "LoadImage", "mediaType": "image"}],
                "outputs": [{"nodeId": 14, "nodeType": "SaveImage", "mediaType": "image"}]}},
        {"name": "api_fox_cloud", "title": "Fox in the cloud", "openSource": False},
        {"name": "image_paid", "title": "Paid fox", "openSource": False}]},
        {"type": "video", "title": "Video", "templates": [{"name": "video_owl", "title": "Owl"}]}]
    app.fake.answer["/templates/index.json"] = httpx.Response(200, json=index)
    app.fake.answer["/templates/image_fox.json"] = httpx.Response(200, json=page)
    app.fake.answer["/object_info"] = httpx.Response(200, json=TEMPLATE_INFO)
    cid = await conversations.create(store)
    ctx, _ = await _call(store, cid, "t1", "image_generator__list_templates")
    skill = ImageGenerator(app.cfg)
    skill.app = app

    r = await skill.list_templates(ctx, search="fox")
    assert not r.is_error, r.content
    assert "- `image_fox`: Fox in snow (Base, 7 GB of models). A fox from a photo." in r.content
    assert "cloud" not in r.content and "Paid" not in r.content and "Owl" not in r.content
    r = await skill.list_templates(ctx, search="owl")
    assert "`video_owl`" in r.content, "no image one holds it: any kind's"

    r = await skill.read_template(ctx, name="image_fox")
    assert not r.is_error, r.content
    assert "Where the template's own values went, each a place for a placeholder: prompt: 10:50 text." \
        in r.content
    assert "It reads: image at node 8 (LoadImage)." in r.content
    assert "It saves: image at node 14 (SaveImage)." in r.content
    assert ("Files it names that this ComfyUI lacks, each for request_model under its folder: "
            "fancy.safetensors (loras) from https://example.org/fancy.") in r.content
    assert "Left out, as they only show on ComfyUI's page: 12 (ImageCompare)." in r.content
    assert '"class_type": "KSampler"' in r.content and '"10:50"' in r.content
    r = await skill.read_template(ctx, name="image_owl")
    assert r.is_error and r.content == ("There is no template 'image_owl' that runs here: "
                                        "list_templates lists them.")


async def test_a_made_image_goes_into_documents_with_its_note(app, store, tmp_path,
                                                             monkeypatch):
    """user_documents__add_file: a copy of an image it made lands at the path it gave, its
    ending added, credited to it, with its note beside it from the batch's record and its
    own line; the same picture again is a second copy, never one replaced; a folder it may
    not write in refuses with the reason."""
    import errno
    from types import SimpleNamespace
    from chat_fixtures import until_sync
    from celine.kb import KBs
    from celine.settings import general
    from celine.skills.documents import UserDocuments
    kbs = KBs(SimpleNamespace(data_dir=tmp_path, problems=[], kb={
        "documents": {"kind": "documents", "title": "Documents", "chunk_over_kb": 0}},
        r=lambda key: general.value({}, key)), lambda *a: None)
    kb = kbs.documents()
    kb.describer = lambda system, user: ("A picture.", "fake")
    app.kbs = kbs
    cid = await conversations.create(store)
    made_ctx, _ = await _call(store, cid, "i1")
    pic = ImageGenerator(app.cfg)
    pic.app = app
    await pic.generate(made_ctx, items=[{"prompt": "a lamp at dusk", "seed": 7}], wait=True)
    [b] = await batches_mod.list_batches(store, "images", conversation=cid)
    aid = b["items"][0]["attachment"]["id"][:8]
    docs = UserDocuments(app.cfg)
    docs.app = app
    ctx, _ = await _call(store, cid, "d1", "user_documents__add_file")

    r = await docs.add_file(ctx, file=aid, path="shelf/me/dusk", note="For the shelf.")
    assert not r.is_error, r.content
    assert r.content.startswith("Added shelf/me/dusk.png, document ")
    assert (kb.root / "shelf/me/dusk.png").read_bytes()[:4] == b"\x89PNG"
    assert kb.find_path("shelf/me/dusk.png")["author"] == "celine"
    note = (kb.root / "shelf/me/dusk.png.md").read_text()
    assert note.startswith("# dusk.png\n\n- Made by ") and "with the preset" in note
    assert "- Prompt: a lamp at dusk\n" in note and "- Seed: 7\n" in note
    assert note.endswith("\n\nFor the shelf.\n")

    again = await docs.add_file(ctx, file=aid, path="shelf/me/dusk.png")
    assert not again.is_error and again.content.startswith("Added shelf/me/dusk (2).png"), \
        again.content
    assert (kb.root / "shelf/me/dusk.png.md").read_text() == note, "the first note stays"

    def read_only(*_a, **_k):
        raise OSError(errno.EROFS, "Read-only file system")
    monkeypatch.setattr(type(kb), "add_file", read_only)
    shut = await docs.add_file(ctx, file=aid, path="shelf/other/dusk.png")
    assert shut.is_error and shut.content == ("shelf/other/dusk.png cannot be written: "
                                              "Read-only file system.")
    until_sync(lambda: not kbs.tasks.running("documents", "documents")
               and not kbs.tasks.running("documents", "describe"), 15)


async def test_a_clip_gets_its_sound_as_a_new_clip_and_the_silent_one_stays(app, store,
                                                                          monkeypatch):
    """video_generator__add_sound: the clip goes up to a sound preset, its picture as it was;
    the model's 8n + 1 frames cut a 4n + 1 clip short; the new clip is the one the workflow
    saved (not the clip LoadVideo lists as its input) and has a sound track, it names the
    one it is for, and the silent one is still there. A result without a sound track
    fails with that reason (bug #66: the input came back as the made clip)."""
    skill = VideoGenerator(app.cfg)
    skill.app = app
    tracks = {"n": 1}

    async def audio_streams(data: bytes) -> int:
        return tracks["n"]
    monkeypatch.setattr(frames_mod, "audio_streams", audio_streams)
    cid = await conversations.create(store)
    ctx, _ = await _call(store, cid, "v1", "video_generator__generate")
    r = await skill.generate(ctx, items=[{"prompt": "Snow blows across.", "seconds": 2.2}],
                             wait=True)
    assert not r.is_error, r.content
    [b] = await batches_mod.list_batches(store, "video", conversation=cid)
    silent = b["items"][0]
    assert silent["length"] == 53 and silent["fps"] == 24, "Wan's 4n + 1 frames"
    sid = silent["attachment"]["id"]

    ctx2, _ = await _call(store, cid, "s1", "video_generator__add_sound")
    r = await skill.add_sound(ctx2, clip=sid[:8], prompt="Wind howls, snow hisses. No music.",
                          wait=True)
    assert not r.is_error, r.content
    g = app.fake.graphs[-1]
    assert g["5"]["inputs"]["file"] == "celine-in.mp4", "the clip went up"
    assert g["7"]["inputs"]["length"] == g["10"]["inputs"]["frames_number"] == 49, "8n + 1"
    assert g["10"]["inputs"]["frame_rate"] == g["22"]["inputs"]["fps"] == 24
    assert g["12"]["inputs"]["text"] == "Wind howls, snow hisses. No music."
    assert f"Sound for clip {sid[:8]}." in r.content
    batches = await batches_mod.list_batches(store, "video", conversation=cid)
    sounded = batches[0]["items"][0]
    assert sounded["preset"] == "ltx2.3-22b-sound" and sounded["sound_for"]["id"] == sid
    shown = comfy_api.Batch.model_validate(batches_mod.view(batches[0])).items[0].sound_for
    assert shown is not None and shown.id == sid, "the page's answer holds it (Media failed on it)"
    assert sounded["attachment"]["id"] != sid
    assert sounded["attachment"]["sha256"] != silent["attachment"]["sha256"], \
        "the clip the workflow saved, not the one it was given"
    assert (await attachments.get(store, sid))["id"] == sid, "the silent clip stays"

    tracks["n"] = 0
    ctx3, _ = await _call(store, cid, "s2", "video_generator__add_sound")
    r = await skill.add_sound(ctx3, clip=sid[:8], prompt="Rain.", wait=True)
    batches = await batches_mod.list_batches(store, "video", conversation=cid)
    [failed] = batches[0]["items"]
    assert failed["state"] == "failed" and "without a sound track" in failed["error"]

    missing = await skill.add_sound(ctx2, clip="deadbeef", prompt="rain")
    assert missing.is_error
    sound = presets.of("video")["ltx2.3-22b-sound"]
    assert sound.task == "sound" and "size" not in presets.view(sound)
    assert "clip" not in [x["name"] for x in presets.view(sound)["parameters"]]
    assert "Gives one of your clips its sound" in presets.docs(sound, False)


# ---- its call ------------------------------------------------------------------------

async def test_the_agents_call_returns_at_once_fills_in_place_and_never_wakes_it(app, store):
    skill = ImageGenerator(app.cfg)
    skill.app = app
    reg = Registry()
    reg.add(skill)
    cid = await conversations.create(store)
    await user_says(store, cid, "draw two")
    turn = await turns.claim(store, "w")
    call = ("image_generator__generate",
            json.dumps({"items": [{"prompt": "1girl"}, {"prompt": "2girls"}]}))
    async with anyio.create_task_group() as tg:
        jobs = Jobs(store, app.cfg, lambda: None, tg)
        app.fake.hang = True                  # still at work when the turn is done
        await run_turn(turn, store, app.cfg, Scripted([call]), EventBus(),
                       Token(turn["id"]), reg, jobs)
        [said] = await store.read(lambda c: [r[0] for r in c.execute(
            "SELECT content FROM messages WHERE conversation_id=? AND role='tool'",
            (cid,))])
        assert said.startswith("Batch ") and "started: 2 images" in said
        assert not jobs.handles, "a batch is no job"
        [b] = await batches_mod.list_batches(store, "images", conversation=cid)
        assert b["state"] == "running"
        app.fake.hang = False
        with anyio.fail_after(3):
            await app.batches.wait(b["id"])
        tg.cancel_scope.cancel()
    row = await store.read(lambda c: dict(c.execute(
        "SELECT state, display FROM tool_calls").fetchone()))
    display = json.loads(row["display"])
    assert row["state"] == "ok" and [i["state"] for i in display["items"]] == ["done"] * 2
    # it fills in place, quietly: no job, no message, no new turn
    assert await store.read(lambda c: c.execute(
        "SELECT (SELECT count(*) FROM jobs) + (SELECT count(*) FROM intercom WHERE kind='job') "
        "+ (SELECT count(*) FROM turns WHERE state='queued')").fetchone()[0]) == 0
    events = await store.read(lambda c: [r[0] for r in c.execute(
        "SELECT type FROM events WHERE conversation_id=?", (cid,))])
    assert events.count("images.batch") >= 4, "every change is an event"


async def test_an_edit_starts_from_the_agents_images_never_from_yours_elsewhere(app, store):
    skill = ImageGenerator(app.cfg)
    skill.app = app
    here, other = await conversations.create(store), await conversations.create(store)
    ctx, _ = await _call(store, here, "c1")

    # an image you sent in another conversation is not its own to hand over here
    up = await attachments.add(store, "f" * 64, 10, "image/png", "you.png", "image")
    await user_says(store, other, "mine", attachment_ids=[up["id"]])
    r = await skill.generate(ctx, items=[{"prompt": "make it night", "source": up["id"]}])
    assert r.is_error and "that you may use" in r.content and app.fake.graphs == []

    # its own image from any conversation is fine; it belongs to the call that made it
    made_ctx, mid = await _call(store, other, "c2")
    made = await skill.generate(made_ctx, items=[{"prompt": "1girl"}], wait=True)
    assert "is done: 1 of 1 made" in made.content and not made.is_error
    [b] = await batches_mod.list_batches(store, "images", conversation=other)
    img = b["items"][0]["attachment"]
    assert img["id"] in [r["id"] for r in await attachments.images(store, other)]
    r = await skill.generate(ctx, items=[{"prompt": "make it night",
                                          "source": img["id"][:8]}])
    item = (await batches_mod.list_batches(store, "images", conversation=here))[0]["items"][0]
    assert not r.is_error and item["source"]["id"] == img["id"]
    assert item["preset"] == "krea2-identity-edit", "a source makes it an edit"
    listed = (await skill.list_images(made_ctx)).content
    assert f"{img['id'][:8]}" in listed and "prompt: 1girl" in listed


async def test_an_edit_of_three_images_finds_the_preset_that_takes_them(app, store):
    import hashlib
    skill = ImageGenerator(app.cfg)
    skill.app = app
    cid = await conversations.create(store)
    ids = []
    for n in range(3):
        data = png(800 + n, 1200)
        sha = hashlib.sha256(data).hexdigest()
        path = attachments.blob_path(app.cfg, sha)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        ids.append((await attachments.add(store, sha, len(data), "image/png",
                                          f"{n}.png", "image"))["id"])
    await user_says(store, cid, "these", attachment_ids=ids)
    ctx, _ = await _call(store, cid, "c1")
    prompt = "Dress the woman in image 1 in the coat from image 2, on the bridge in image 3."
    r = await skill.generate(ctx, items=[{"prompt": prompt, "source": ids[0][:8],
                                          "source2": ids[1][:8], "source4": ids[2][:8]}],
                             wait=True)
    [item] = (await batches_mod.list_batches(store, "images", conversation=cid))[0]["items"]
    assert not r.is_error and item["state"] == "done"
    assert item["preset"] == "moss-image-edit", "the first editor takes one image"
    assert [item[k]["id"] for k in ("source", "source2", "source3")] == ids
    assert "source4" not in item
    assert (item["width"], item["height"]) == (832, 1248), "the first image's shape"
    assert "source, source2, source4 became source, source2, source3" in r.content
    assert f"Edited from {ids[0][:8]}, {ids[1][:8]} and {ids[2][:8]}." in r.content
    assert app.fake.count("comfy POST /upload/image") == 3
    graph = app.fake.graphs[-1]
    edit, negative = graph["6"]["inputs"], graph["7"]["inputs"]
    assert edit["prompt"] == prompt and graph["9"]["inputs"]["width"] == 832
    assert "5" not in graph and "16" not in graph and "images.image_3" not in edit \
        and "images.image_3" not in negative, "a missing image's node goes, with its scaling"
    assert edit["images.image_2"] == negative["images.image_2"] == ["15", 0]
    assert graph["15"]["inputs"]["image"] == ["4", 0]
    assert graph["4"]["inputs"]["image"] == "celine-src.png"

    r = await skill.generate(ctx, items=[{"prompt": "x", "preset": "krea2-identity-edit",
                                          "source": ids[0][:8], "source2": ids[1][:8]}])
    assert r.is_error and "Krea 2 identity edit takes 1 source image. 2 images: " \
        "moss-image-edit or qwen2.1-image-edit." in r.content


async def test_a_lora_is_checked_against_the_catalog_and_a_broken_one_says_why(app):
    item = {"prompt": "a", "preset": "krea2-turbo", "loras": ["krea_2/nope"]}
    b = await app.batches.create("images", [item])
    assert "Krea 2 turbo has no LoRA 'krea_2/nope'." in b["items"][0]["error"]
    from celine import image_catalog
    image_catalog._cache.clear()
    app.fake.lm = 500
    b = await app.batches.create("images", [item])
    assert b["items"][0]["error"] == "LoRA-Manager at comfy:8188 returned 500: oops"


UNETS = ["krea2/fast_q8.safetensors", "krea2/full_bf16.safetensors",
         "other/video_v2.safetensors"]


def _unets(fake: Fake) -> None:
    """ComfyUI lists UNETS for UNETLoader, which the catalog reads too; the shipped
    presets' own model files are none of them."""
    from celine import image_catalog
    image_catalog._cache.clear()
    fake.answer["/object_info/UNETLoader"] = httpx.Response(200, json={"UNETLoader": {
        "input": {"required": {"unet_name": [UNETS]}}}})


async def test_an_items_model_is_the_file_its_workflow_gets_and_the_one_checked(app):
    """#161: the slot named the item's model, then the run failed on the preset's own
    default, which the check read from the preset's workflow. #160: a default given by its
    id, as list_presets shows it, failed as a file ComfyUI does not have."""
    fake, p = app.fake, presets.of("images")["krea2-turbo"]
    _unets(fake)
    b = await app.batches.create("images", [
        {"prompt": "a", "preset": "krea2-turbo", "model": "krea2/full_bf16"},
        {"prompt": "b", "preset": "krea2-turbo", "model": "krea2/fast_q8.safetensors"},
        {"prompt": "c", "preset": "krea2-turbo"}])
    assert [i.get("model") for i in b["items"]] == ["krea2/full_bf16", "krea2/fast_q8", None]
    b = await app.batches.run(b["id"])
    assert [i["state"] for i in b["items"]] == ["done", "done", "failed"]
    assert [g["3"]["inputs"]["unet_name"] for g in fake.graphs] == [
        "krea2/full_bf16.safetensors", "krea2/fast_q8.safetensors"]
    assert b["items"][2]["error"] == (f"The preset Krea 2 turbo needs {p.default('model')} "
                                      f"(UNETLoader), which ComfyUI does not have.")

    data, wf = presets.edited(p, {"default.model": "krea2/fast_q8"})
    p = presets.save("images", p.id, data, wf, "edited")
    info = {n["class_type"]: {"input": {"required": {}}} for n in p.workflow.values()}
    info["UNETLoader"] = {"input": {"required": {"unet_name": [UNETS]}}}
    assert p.missing(info) is None, "a proposal's card and a new ComfyUI read it the same way"
    b = await app.batches.run((await app.batches.create(
        "images", [{"prompt": "d", "preset": "krea2-turbo"}]))["id"])
    assert b["items"][0]["state"] == "done"
    assert fake.graphs[-1]["3"]["inputs"]["unet_name"] == "krea2/fast_q8.safetensors"


async def test_a_preset_without_models_says_so_in_its_guide_its_list_and_its_items(
        tmp_path, monkeypatch, store):
    """#162: Qwen 2.1 takes LoRAs and no model. Its guide line said it takes a model, and
    list_presets listed every model of the server for it: a catalog with no model
    prefixes matched them all."""
    comfy = {**PROVIDERS["comfy"], "models": {**PROVIDERS["comfy"]["models"],
                                              "qwen2.1-smart": {"label": "Qwen 2.1"}}}
    scratch(tmp_path, monkeypatch, providers={**PROVIDERS, "comfy": comfy}, roles={
        **ROLES, "image_generation": {"chain": ["comfy/qwen2.1-smart", "comfy/krea2-turbo"]}})
    cfg = load()
    fake = Fake()
    _unets(fake)
    gen = ImageGenerator(cfg)
    gen.app = Services(cfg=cfg, store=store, bus=EventBus(),
                       llm=LLM(cfg, router=Router(cfg, transport=httpx.MockTransport(fake))))
    ctx = ToolContext("c", "t", "x", store, None, None)  # type: ignore[arg-type]
    qwen = presets.of("images")["qwen2.1-smart"]
    assert "Takes up to 2 LoRAs (list_presets lists them)." in presets.docs(qwen, True)
    assert "Takes a model" not in presets.docs(qwen, True)
    assert "Takes a model and up to 4 LoRAs (list_presets lists them)." in presets.docs(
        presets.of("images")["krea2-turbo"], False)

    out = await gen.list_presets(ctx, kind="model", preset="qwen2.1-smart")
    assert (out.is_error, out.content) == (True, "Qwen 2.1 takes no model choice.")
    out = await gen.list_presets(ctx, kind="model")
    assert out.content.startswith("models of Krea 2 turbo (`krea2-turbo`):"), \
        "no preset given: the first that takes a model"
    assert "`krea2/fast_q8`" in out.content and "other/" not in out.content
    assert Catalog([Resource("model", UNETS[2], "Video", "base")]).list(
        "model", qwen.models) == [], "no prefix names no file"
    with pytest.raises(presets.ImageError, match=r"^Qwen 2\.1 takes no model choice\.$"):
        presets.choose(qwen, Catalog([]), model="krea2/fast_q8", loras=None)



# ---- the routes ----------------------------------------------------------------------

async def test_the_routes_list_presets_and_run_a_batch_of_the_user(app, store):
    from fastapi import FastAPI
    from celine.errors import install_error_handler
    web = FastAPI()
    install_error_handler(web)
    web.include_router(comfy_api.router)
    web.state.services = app
    async with client(web) as c:
        got = (await c.get("/api/generation-presets?kind=images")).json()["presets"]
        krea = next(p for p in got if p["id"] == "krea2-turbo")
        assert krea["ref"] == "comfy/krea2-turbo" and "workflow" not in krea
        qwen = next(p for p in got if p["id"] == "qwen2.1-image-edit")
        assert qwen["ref"] is None, "a preset no role names has no ref"
        assert (await c.get("/api/generation-presets?kind=music")).json()["presets"][0]["id"] == "yue2"

        r = await c.post("/api/batches", json={"kind": "images", "items": [{"prompt": "1girl"}]})
        bid = r.json()["id"]
        assert r.json()["conversation_id"] is None
        async def ended():
            return (await c.get(f"/api/batches/{bid}")).json()["state"] != "running"
        await until(ended, 3)
        b = (await c.get(f"/api/batches/{bid}")).json()
        assert b["items"][0]["state"] == "done"
        assert (await c.get("/api/batches?kind=images")).json()["batches"][0]["id"] == bid
        assert (await c.post(f"/api/batches/{bid}/stop")).json() == {"stopped": False}
        assert (await c.get("/api/batches?kind=music")).json()["batches"] == []
        r = await c.post("/api/batches", json={"kind": "images", "items": [{"prompt": "a"}] * 3,
                                                       "count": 6})
        assert r.status_code == 400 and r.json()["error"]["message"] == (
            "A batch holds at most 16 images (items times count); this one asks for 18.")
    # the user's batch has no message: its image stays (gc keeps it)
    att = b["items"][0]["attachment"]
    await attachments.gc(app.cfg, store, at=datetime(2100, 1, 1, tzinfo=timezone.utc))
    assert await attachments.get(store, att["id"]) is not None


# ---- preset files --------------------------------------------------------------------

def test_every_shipped_preset_loads_and_a_broken_one_says_why(tmp_path):
    for kind in presets.FOLDERS:
        found, problems = presets.load(kind)
        assert found and problems == []
    assert presets.of("images")["krea2-turbo"].default("mode") == "direct"
    (tmp_path / "bad.json").write_text(json.dumps({"1": {"class_type": "X", "inputs": {}}}))
    (tmp_path / "bad.toml").write_text(
        'label = "Bad"\nfamily = "X"\ngood_at = "x"\nprompting = "x"\nexample = "x"\n'
        'workflow = "bad.json"\ncolour = "red"\n'
        '[parameters.prompt]\ninputs = [["1", "text"]]\n'
        '[parameters.wings]\ninputs = [["1", "w"]]\n')
    found, problems = presets.load_dir("images", tmp_path)
    assert found == {}
    said = [p.message for p in problems]
    assert "colour is not a preset setting." in said
    assert "parameters.prompt: the workflow has no input 1 > text." in said
    assert any(s.startswith("parameters.wings is not a parameter") for s in said)
    assert "parameters.seed is missing." in said
    assert all(p.file == f"config/{tmp_path.name}/bad.toml" for p in problems)


async def test_the_agents_guide_gets_the_presets_from_their_files(app):
    docs = ImageGenerator(app.cfg).docs["presets"]
    assert "### `anima-turbo`: Anima turbo (Anima), new images, the default" in docs
    assert "—" not in docs
    assert "YuE2" in MusicGenerator(app.cfg).docs["presets"]


async def test_an_unknown_preset_errors_and_lists_the_presets(app):
    gen = ImageGenerator(app.cfg)
    gen.app = app
    ctx = ToolContext("c", "t", "x", app.store, None, None)  # type: ignore[arg-type]
    for name in ("nope", "KREA2-TURBO"):
        out = await gen.list_presets(ctx, kind="lora", preset=name)
        assert out.is_error and "krea2-turbo" in out.content, name
    listed = (await gen.list_presets(ctx)).content.splitlines()
    krea = next(line for line in listed if line.startswith("- `krea2-turbo`"))
    assert krea.endswith('Its files: list_presets(kind="lora", preset="krea2-turbo") and '
                         'list_presets(kind="model", preset="krea2-turbo").'), \
        "the list says which presets have files to ask about (bug 69)"
    assert not any("Its files" in line for line in listed if line.startswith("- `anima-turbo`"))


async def test_the_agents_item_is_taken_as_given_and_what_does_not_fit_fails(app):
    b = await app.batches.create("images", [
        "a cat on a roof",
        {"prompt": "b", "variant": "krea2-turbo"},
        {"prompt": "c", "size": "832x1216", "steps": 20},
        {"prompt": "d", "seed": "7", "variant": "expand"},
        {"prompt": "e", "preset": "anima-turbo", "variant": "expand"},
    ])
    one, two, three, four, five = b["items"]
    assert one["state"] == "waiting" and one["prompt"] == "a cat on a roof"
    assert two["error"] == "Anima turbo has no variant 'krea2-turbo': it has none.", \
        "no preset has it: the first one says why"

    assert "Field 'size' is not an item field" in three["error"]
    assert "Field 'steps' is not an item field" in three["error"]
    assert (four["state"], four["preset"], four["seed"]) == ("waiting", "krea2-turbo", 7), \
        "no preset named: the first that has the variant"
    assert five["error"] == "Anima turbo has no variant 'expand': it has none."


async def test_the_agents_prompt_reaches_the_workflow_byte_for_byte(app):
    prompt = "  1girl, camera, photo, 16:9 widescreen, 4k,, wallpaper size\n\"quoted\"  "
    b = await app.batches.create("images", [{"prompt": prompt}])
    assert b["items"][0]["prompt"] == prompt and "warnings" not in b["items"][0]
    b = await app.batches.run(b["id"])
    assert b["items"][0]["state"] == "done"
    assert app.fake.graphs[0]["4"]["inputs"]["text"] == prompt


def test_shares_gpu_with_names_a_llama_swap_provider():
    from celine.settings.files import Invalid
    from celine.settings.registry import validate_providers
    assert validate_providers(PROVIDERS)["comfy"]["options"]["shares_gpu_with"] == "swap"
    with pytest.raises(Invalid):
        validate_providers({**PROVIDERS, "swap": {**PROVIDERS["swap"], "kind": "ollama"}})


def test_a_lora_chain_and_a_model_go_into_the_graph():
    p = presets.of("images")["krea2-turbo"]
    graph = {"prompt": "x", "seed": 1, "width": 64, "height": 64}
    cat = Catalog([
        Resource("model", "krea2/turbo/krea2_turbo_mxfp8.safetensors", "Krea 2 turbo",
                 "base", turbo=True),
        Resource("model", "krea2/krea2_raw_bf16.safetensors", "Krea 2 raw", "base",
                 turbo=False, settings={"steps": 30}),
        Resource("lora", "krea_2/custom/my_character_v1.safetensors", "My character", "character",
                 triggers=("mychar",), strength=0.9),
        Resource("lora", "krea_2/candid.safetensors", "Candid", "realism"),
    ])
    c = presets.choose(p, cat, model=None, loras=["my_character_v1", "krea_2/candid:2"])
    g = presets.attach(p.build(graph), p, c)
    assert g["celine_lora_1"]["inputs"]["model"] == ["3", 0]
    assert g["celine_lora_2"]["inputs"]["model"] == ["celine_lora_1", 0]
    assert g["8"]["inputs"]["model"] == ["celine_lora_2", 0]
    assert g["celine_lora_1"]["inputs"]["strength_model"] == 0.9      # its default
    assert g["celine_lora_2"]["inputs"]["strength_model"] == 2        # its own, as given
    assert g["5"]["inputs"]["text"] == ["celine_triggers", 0]
    assert g["celine_triggers"]["inputs"]["string_a"] == "mychar"
    assert c.recipe()["loras"] == ["krea_2/custom/my_character_v1:0.9", "krea_2/candid:2"]

    c = presets.choose(p, cat, model="krea2/krea2_raw_bf16", loras=None)
    g = presets.attach(p.build({**graph, "mode": "expand"}), p, c)
    assert g["3"]["inputs"]["unet_name"] == "krea2/krea2_raw_bf16.safetensors"
    assert g["8"]["inputs"]["steps"] == 30, "the model's own setting"
    assert g["8"]["inputs"]["cfg"] == 3.5, "the rest of the preset's full settings"
    assert g["11"]["inputs"]["value"] == "expand", "a mode word becomes the node's value"
    assert "celine_triggers" not in g


def test_krea2_turbo_encodes_the_prompt_as_written_or_its_rewrite_by_the_variant():
    p = presets.of("images")["krea2-turbo"]
    assert p.default("mode") == "direct"
    assert list(p.parameters["mode"].choices) == ["direct", "expand", "gently"]
    g = p.build({"prompt": "a cat", "seed": 7, "width": 1024, "height": 768,
                 "mode": "gently"})
    assert g["2"]["inputs"]["value"] == "a cat" and g["18"]["inputs"]["prompt"] == ["2", 0]
    assert g["8"]["inputs"]["seed"] == g["18"]["inputs"]["sampling_mode.seed"] == 7
    assert (g["7"]["inputs"]["width"], g["7"]["inputs"]["height"]) == (1024, 768)
    assert g["11"]["inputs"]["value"] == "gently"
    # the encoder takes the prompt as written when the variant is direct, else the rewrite
    assert g["5"]["inputs"]["text"] == ["14", 0]
    assert (g["12"]["inputs"]["string_a"], g["12"]["inputs"]["string_b"]) == (["11", 0],
                                                                              "direct")
    assert g["14"]["inputs"] == {"switch": ["12", 0], "on_false": ["18", 0],
                                 "on_true": ["2", 0]}
    # the rewrite's system prompt: gently's when the variant is gently, else expand's
    assert (g["13"]["inputs"]["string_a"], g["13"]["inputs"]["string_b"]) == (["11", 0],
                                                                              "gently")
    assert g["17"]["inputs"] == {"switch": ["13", 0], "on_false": ["15", 0],
                                 "on_true": ["16", 0]}
    assert g["18"]["inputs"]["system_prompt"] == ["17", 0]
    assert g["15"]["inputs"]["value"].startswith("You write prompts for an image model")


def test_moss_image_fills_comfyuis_own_moss_nodes():
    p = presets.of("images")["moss-image"]
    g = p.build({"prompt": "a", "negative": "b", "seed": 3, "width": 1024, "height": 768})
    assert (g["4"]["inputs"]["text"], g["5"]["inputs"]["text"]) == ("a", "b")
    assert g["8"]["inputs"]["seed"] == 3 and g["8"]["inputs"]["model"] == ["7", 0]
    assert (g["6"]["inputs"]["width"], g["6"]["inputs"]["height"]) == (1024, 768)
    assert g["2"]["inputs"]["type"] == "moss_image"


# ---- the user's presets (Settings, Media) -------------------------------------

UPLOAD = {
    "1": {"class_type": "CLIPTextEncode", "inputs": {"text": "{{prompt}}", "clip": ["4", 1]}},
    "2": {"class_type": "EmptyLatentImage", "inputs": {"width": "{{width:640}}",
                                                       "height": "{{ height:512 }}"}},
    "3": {"class_type": "KSampler", "inputs": {"seed": "{{seed}}", "steps": 8,
                                               "positive": ["1", 0], "latent_image": ["2", 0]}},
    "4": {"class_type": "CheckpointLoaderSimple", "inputs": {"ckpt_name": "flux.safetensors"}},
    "9": {"class_type": "SaveImage", "inputs": {"images": ["3", 0]}},
}


@contextlib.asynccontextmanager
async def _web(app):
    from fastapi import FastAPI
    from celine.errors import install_error_handler
    web = FastAPI()
    install_error_handler(web)
    from celine.api import presets as presets_api
    web.include_router(comfy_api.router)
    web.include_router(presets_api.router)
    web.state.services = app
    app.registry = app.registry or build_registry(app)
    async with client(web) as c:
        yield c


def _user_files(kind="images"):
    root = presets.user_folder(kind)
    return sorted(p.name for p in root.iterdir()) if root.is_dir() else []


async def test_an_uploaded_workflow_is_a_preset_its_batch_runs_end_to_end(app):
    async with _web(app) as c:
        r = await c.post("/api/generation-presets", json={
            "kind": "images", "label": "My Flux", "workflow": json.dumps(UPLOAD)})
        assert r.status_code == 201, r.text
        mine = r.json()
        assert mine["id"] == "my-flux" and mine["origin"] == "own" and mine["task"] == "generate"
        assert mine["size"]["width"] == 640 and mine["size"]["height"] == 512
        assert mine["ref"] == "comfy/my-flux", "on at once, at the end of its role"
        assert _user_files() == ["my-flux.json", "my-flux.toml"]
        assert "my-flux" in ImageGenerator(app.cfg).docs["presets"]

        r = await c.post("/api/batches", json={"kind": "images", "items": [
            {"prompt": "a cat on a windowsill", "preset": "my-flux", "seed": 7}]})
        bid = r.json()["id"]

        async def ended():
            return (await c.get(f"/api/batches/{bid}")).json()["state"] != "running"
        await until(ended, 3)
        assert (await c.get(f"/api/batches/{bid}")).json()["items"][0]["state"] == "done"
        g = app.fake.graphs[-1]
        assert g["1"]["inputs"]["text"] == "a cat on a windowsill"
        assert g["3"]["inputs"]["seed"] == 7
        assert (g["2"]["inputs"]["width"], g["2"]["inputs"]["height"]) == (640, 512)

        # the download is the upload again: its placeholders, with their defaults
        down = await c.get("/api/generation-presets/my-flux/workflow")
        assert 'filename="my-flux.json"' in down.headers["content-disposition"]
        back = down.json()
        assert back["1"]["inputs"]["text"] == "{{prompt}}"
        assert back["2"]["inputs"]["width"] == "{{width:640}}"
        r = await c.post("/api/generation-presets", json={
            "kind": "images", "label": "My Flux", "workflow": down.text})
        assert r.json()["id"] == "my-flux-2"

        r = await c.delete("/api/generation-presets/my-flux")
        assert r.json() == {"deleted": True}
        assert "comfy/my-flux" not in app.cfg.settings.chain("image_generation")
        assert "my-flux" not in app.cfg.settings.providers["comfy"]["models"]
        assert "my-flux.toml" not in _user_files()


async def test_an_upload_names_each_missing_placeholder_and_saves_nothing(app):
    wf = {k: json.loads(json.dumps(v)) for k, v in UPLOAD.items()}
    wf["3"]["inputs"]["seed"] = 42
    wf["1"]["inputs"]["clip_l"] = "{{promt}}"
    async with _web(app) as c:
        r = await c.post("/api/generation-presets", json={
            "kind": "images", "label": "Broken", "workflow": json.dumps(wf)})
    assert r.status_code == 400
    said = r.json()["error"]["message"]
    assert "{{seed}} is missing: put it as the value of the input that takes the seed." in said
    assert "{{promt}} is not a placeholder of image presets." in said
    assert _user_files() == []
    assert "broken" not in presets.of("images")


async def test_the_ui_format_is_refused_with_how_to_export_the_api_format(app):
    graph = {"last_node_id": 9, "nodes": [{"id": 1, "type": "KSampler"}], "links": []}
    async with _web(app) as c:
        r = await c.post("/api/generation-presets", json={
            "kind": "music", "label": "Song", "workflow": json.dumps(graph)})
    assert r.status_code == 400
    assert "Export (API)" in r.json()["error"]["message"]
    assert _user_files("music") == []


async def test_a_shipped_preset_is_edited_and_reset_to_shipped(app):
    async with _web(app) as c:
        got = (await c.get("/api/generation-presets?kind=images")).json()["presets"]
        krea = next(p for p in got if p["id"] == "krea2-turbo")
        assert krea["origin"] == "shipped" and krea["values"]["default.mode"] == "direct"
        assert {f["key"] for f in krea["fields"]} >= {"label", "default.width", "variants",
                                                      "catalog.loras", "catalog.full.steps"}
        values = {**krea["values"], "label": "Krea fast", "default.width": 1024,
                  "default.mode": "gently", "catalog.full.steps": "30"}
        r = await c.put("/api/generation-presets/krea2-turbo", json={"values": values})
        assert r.status_code == 200, r.text
        edited = r.json()
        assert edited["origin"] == "edited" and edited["label"] == "Krea fast"
        assert edited["size"]["width"] == 1024 and edited["values"]["default.mode"] == "gently"
        p = presets.of("images")["krea2-turbo"]
        assert p.workflow["11"]["inputs"]["value"] == "gently"
        assert p.full_settings == {"steps": 30, "cfg": 3.5}
        assert sorted(_user_files()) == ["krea2-turbo.json", "krea2-turbo.toml"]

        r = await c.put("/api/generation-presets/krea2-turbo",
                        json={"values": {**values, "default.mode": "loud"}})
        assert r.status_code == 400 and "loud is not a variant" in r.json()["error"]["message"]
        r = await c.put("/api/generation-presets/krea2-turbo/workflow",
                        json={"workflow": json.dumps({"2": {"class_type": "X", "inputs": {
                            "brief": "{{prompt}}", "seed": "{{seed}}", "width": "{{width:1}}",
                            "height": "{{height:1}}"}},
                            "9": {"class_type": "SaveImage", "inputs": {}}})})
        assert r.status_code == 400
        assert "catalog.lora_after: the workflow has no node 3." in r.json()["error"]["message"]
        assert presets.of("images")["krea2-turbo"].label == "Krea fast", "nothing half-saved"

        r = await c.post("/api/generation-presets/krea2-turbo/reset")
        assert r.json()["origin"] == "shipped" and r.json()["label"] == "Krea 2 turbo"
        assert _user_files() == []
        assert presets.of("images")["krea2-turbo"].default("mode") == "direct"
        r = await c.delete("/api/generation-presets/krea2-turbo")
        assert r.status_code == 400, "a shipped preset is reset, never deleted"


async def test_a_workflow_without_a_save_node_is_refused_and_saves_nothing(app):
    wf = {k: json.loads(json.dumps(v)) for k, v in UPLOAD.items() if k != "9"}
    async with _web(app) as c:
        r = await c.post("/api/generation-presets", json={
            "kind": "images", "label": "No Save", "workflow": json.dumps(wf)})
    assert r.status_code == 400
    assert "The workflow has no output node, so its runs save nothing. Add a SaveImage node." in r.json()["error"]["message"]
    assert _user_files() == []
    assert "no-save" not in presets.of("images")


async def test_a_workflow_replaced_without_a_save_node_keeps_the_preset_as_it_was(app):
    async with _web(app) as c:
        up = await c.post("/api/generation-presets", json={
            "kind": "images", "label": "My Flux", "workflow": json.dumps(UPLOAD)})
        assert up.status_code == 201, up.text
        before = (await c.get("/api/generation-presets/my-flux/workflow")).json()
        wf = {k: json.loads(json.dumps(v)) for k, v in UPLOAD.items() if k != "9"}
        r = await c.put("/api/generation-presets/my-flux/workflow",
                        json={"workflow": json.dumps(wf)})
        assert r.status_code == 400
        assert "The workflow has no output node, so its runs save nothing. Add a SaveImage node." in r.json()["error"]["message"]
        assert (await c.get("/api/generation-presets/my-flux/workflow")).json() == before


# of the classes the refusal names, the ones a shipped preset of the kind really
# uses. music is left out: SaveAudio is a core ComfyUI node, and the shipped
# preset ends in SaveAudioAdvanced.
SUGGESTED_SHIPPED = ("images", "video")


def test_every_shipped_preset_has_an_output_node():
    for kind in presets.FOLDERS:
        found, problems = presets.load(kind)
        assert found and problems == []
        for pid, p in found.items():
            assert presets.has_output_node(p.workflow), kind + "/" + pid + " has no output node."
        # where the list says so, the class the refusal names is the class_type of
        # a node in some shipped workflow of that kind, compared by class name
        if kind in SUGGESTED_SHIPPED:
            folder = presets.CONFIG_DIR / presets.FOLDERS[kind]
            classes = {node["class_type"] for f in folder.glob("*.json")
                       for node in json.loads(f.read_text()).values()
                       if isinstance(node, dict) and "class_type" in node}
            assert presets.SUGGESTED[kind] in classes, kind


async def test_a_music_workflow_without_an_output_node_is_named_by_a_class_that_exists(app):
    wf = {"1": {"class_type": "KSampler", "inputs": {
              "seed": "{{seed:1}}", "style": "{{style}}", "lyrics": "{{lyrics}}"}}}
    async with _web(app) as c:
        r = await c.post("/api/generation-presets", json={
            "kind": "music", "label": "No Out", "workflow": json.dumps(wf)})
    assert r.status_code == 400
    # ComfyUI has no SaveMusic class: the hint must name a class that exists
    assert "Add a SaveAudio node" in r.json()["error"]["message"]
    assert "SaveMusic" not in r.json()["error"]["message"]
    assert _user_files("music") == []
    assert "no-out" not in presets.of("music")


async def test_a_workflow_ending_in_save_latent_or_preview_any_is_still_refused(app):
    """Both are output nodes to ComfyUI, but their ui keys (latents, text) are not
    ones the app collects, so a run of such a workflow still saves nothing."""
    for cls in ("SaveLatent", "PreviewAny"):
        wf = {**{k: json.loads(json.dumps(v)) for k, v in UPLOAD.items() if k != "9"},
              "9": {"class_type": cls, "inputs": {}}}
        async with _web(app) as c:
            r = await c.post("/api/generation-presets", json={
                "kind": "images", "label": "Latent Only", "workflow": json.dumps(wf)})
        assert r.status_code == 400, cls + " passed as an output node"
        assert "The workflow has no output node" in r.json()["error"]["message"]
        assert "latent-only" not in presets.of("images")


async def test_a_batch_call_while_the_batches_are_down_is_an_error_result():
    from types import SimpleNamespace as NS

    from celine.skills.images import batch_generate, batch_stop
    app, ctx = NS(batches=None), NS(conversation_id="c", tool_call_id="t", time_left=None)
    got = await batch_generate(app, ctx, "images", [{"prompt": "a cat"}], 1, False,
                               lambda b, started: "")
    assert (got.is_error, got.content) == (True, "Images are off.")
    got = await batch_stop(app, ctx, "music", "b1", lambda b, started: "")
    assert (got.is_error, got.content) == (True, "Music is off.")


async def test_the_note_names_a_wait_in_the_queue_and_counts_it_apart(monkeypatch):
    """A render that waited behind another prompt counted that wait as its own time
    ("86 s"), and nothing named it."""
    from celine.comfyui import server
    from celine.skills.images import took

    class Queue:
        def __init__(self):
            self.looks = [(True, 2), (True, 0), (False, 0)]     # (waits, ahead)

        async def history(self, prompt_id):
            return {"status": {"completed": True}} if not self.looks else None

        async def position(self, prompt_id):
            return self.looks.pop(0)

        async def running(self):
            return None

        async def progress(self, prompt_id):
            return None                     # a ComfyUI without the comfy helper
    notes: list[str] = []
    queued: list[float] = []

    async def note(line, **kw):
        notes.append(line)
        if "queued" in kw:
            queued.append(kw["queued"])
    ticks = iter(range(0, 1000, 10))
    monkeypatch.setattr(server, "_mono", lambda: float(next(ticks)))
    server.POLL, poll = 0, server.POLL
    try:
        await server._follow(Queue(), "p1", note, 600)
    finally:
        server.POLL = poll
    assert notes[:3] == ["Waiting in the queue, 2 ahead", "Waiting in the queue", ""]
    assert queued == [20.0], "the two looks it waited in line, nothing after"
    assert took({"seconds": 59.4, "queued": 26.6}) == "59 s, after 27 s in ComfyUI's queue"
    assert took({"seconds": 29.1, "queued": 0.4}) == "29 s"
    item = {"index": 0, "state": "done", "seed": 1, "seconds": 59.4, "queued": 26.6}
    assert comfy_api.BatchItem.model_validate(
        {**item, "state": "running", "steps": {"value": 3, "max": 20}}).steps.value == 3
    assert comfy_api.BatchItem.model_validate(item).queued == 26.6, "its answer says it"


async def test_while_it_is_made_the_note_says_its_steps_from_the_comfy_helper():
    from celine.comfyui import server

    heard = [{"class": "UNETLoader"}, {"class": "KSampler", "value": 3, "max": 20},
             {"class": "KSampler", "value": 20, "max": 20}, {"class": "VAEDecode"},
             {"class": "ImageFromBatch"}]

    class Running:
        async def history(self, prompt_id):
            return {"status": {"completed": True}} if not heard else None

        async def position(self, prompt_id):
            return False, 0

        async def progress(self, prompt_id):
            return heard.pop(0)
    notes: list[tuple[str, dict | None]] = []

    async def note(line, steps=None, **_):
        notes.append((line, steps))
    server.POLL, poll = 0, server.POLL
    try:
        await server._follow(Running(), "p1", note, 600)
    finally:
        server.POLL = poll
    assert notes == [("Loading the model", None),
                     ("Step 3 of 20", {"value": 3, "max": 20}),
                     ("Step 20 of 20", {"value": 20, "max": 20}),
                     ("Decoding", None)], "a node that says nothing leaves the last words"


@pytest.mark.parametrize("looks, said", [
    # a long clip that keeps stepping runs past the limit to its end
    ([{"node": "9", "value": n, "max": 40} for n in range(1, 41)], None),
    # one stuck on a step stops after the limit without a new one
    ([{"node": "9", "value": 3, "max": 40}] * 40,
     "ComfyUI made no progress for 100 s. The prompt was stopped."),
    # without the helper's word, the limit is on the whole run
    ([None] * 40, "ComfyUI did not finish within 100 s. The prompt was stopped."),
])
async def test_a_prompt_stops_when_it_stops_moving_not_when_it_is_long(monkeypatch, looks,
                                                                        said):
    """Bug #58: a 14B clip that was still making progress was stopped at 600 s and its
    work thrown away."""
    from celine.comfyui import server

    class Long:
        def __init__(self):
            self.looks = list(looks)

        async def history(self, prompt_id):
            return {"status": {"completed": True}} if not self.looks else None

        async def position(self, prompt_id):
            return False, 0

        async def progress(self, prompt_id):
            return self.looks.pop(0)

    async def note(*_a, **_k):
        pass
    ticks = iter(range(0, 10_000, 10))          # each look 10 s after the last
    monkeypatch.setattr(server, "_mono", lambda: float(next(ticks)))
    server.POLL, poll = 0, server.POLL
    try:
        if said is None:
            await server._follow(Long(), "p1", note, 100)      # 400 s in all, never stuck
        else:
            with pytest.raises(presets.ImageError) as e:
                await server._follow(Long(), "p1", note, 100)
            assert str(e.value) == said
    finally:
        server.POLL = poll


@pytest.mark.parametrize("ahead, said", [
    # the clip ahead keeps stepping: this one waits as long as it takes
    ([{"node": "9", "value": n, "max": 40} for n in range(1, 41)], None),
    # the one ahead is stuck: this one stops too
    ([{"node": "9", "value": 3, "max": 40}] * 40,
     "ComfyUI made no progress for 100 s. The prompt was stopped."),
])
async def test_a_wait_in_the_queue_behind_a_prompt_that_moves_is_no_stall(monkeypatch, ahead,
                                                                          said):
    """A clip waited in ComfyUI's queue behind another that was still making progress, and
    was stopped at the limit before it ever ran."""
    from celine.comfyui import server

    class Behind:
        def __init__(self):
            self.ahead = list(ahead)

        async def history(self, prompt_id):
            return {"status": {"completed": True}} if not self.ahead else None

        async def position(self, prompt_id):
            return True, 0

        async def running(self):
            return "other"

        async def progress(self, prompt_id):
            assert prompt_id == "other", "it looks at the prompt ahead of it"
            return self.ahead.pop(0)

    async def note(*_a, **_k):
        pass
    ticks = iter(range(0, 10_000, 10))
    monkeypatch.setattr(server, "_mono", lambda: float(next(ticks)))
    server.POLL, poll = 0, server.POLL
    try:
        if said is None:
            await server._follow(Behind(), "p1", note, 100)
        else:
            with pytest.raises(presets.ImageError) as e:
                await server._follow(Behind(), "p1", note, 100)
            assert str(e.value) == said
    finally:
        server.POLL = poll


# ---- a new ComfyUI provider ------------------------------------------------------------

async def test_a_new_comfyui_fills_its_preset_roles_with_what_its_server_can_run(
        tmp_path, monkeypatch, store):
    from celine import saves
    scratch(tmp_path, monkeypatch, providers={"swap": PROVIDERS["swap"]},
            roles={"chat": {"chain": ["swap/big"]}})
    cfg = load()
    fake = Fake()
    services = Services(cfg=cfg, store=store, bus=EventBus(),
                        llm=LLM(cfg, router=Router(cfg, transport=httpx.MockTransport(fake))))
    services.registry = build_registry(services)
    images = presets.of("images")
    # the server has every UNET file but the one of anima-turbo
    unets = sorted({n["inputs"]["unet_name"]
                    for p in [*images.values(), *presets.of("video").values()]
                    if p.id != "anima-turbo"
                    for n in p.workflow.values() if n["class_type"] == "UNETLoader"})
    fake.answer["/object_info/UNETLoader"] = httpx.Response(
        200, json={"UNETLoader": {"input": {"required": {"unet_name": [unets]}}}})
    await saves.provider(services, "comfy", {"kind": "comfyui", "label": "ComfyUI",
                                             "base_url": "http://comfy:8188"})
    s = cfg.settings
    assert set(s.providers["comfy"]["models"]) == \
        set(images) | set(presets.of("music")) | set(presets.of("video"))
    assert s.chain("image_generation") == [f"comfy/{p}" for p in images if p != "anima-turbo"]
    assert s.chain("music_generation") == [f"comfy/{p}" for p in presets.of("music")]
    assert s.chain("video_generation") == [f"comfy/{p}" for p in presets.of("video")]


# ---- a ComfyUI that starts on demand, behind the comfy helper ------------------------

OD_PROVIDERS = {
    "swap": PROVIDERS["swap"],
    "od": {"kind": "comfyui", "label": "ComfyUI", "base_url": "http://helper:8791",
           "options": {"on_demand": True},
           "models": {"anima-turbo": {"label": "Anima turbo"}, "yue2": {"label": "YuE2"}}},
}
OD_ROLES = {"chat": {"chain": ["swap/big"]},
            "image_generation": {"chain": ["od/anima-turbo"]},
            "music_generation": {"chain": ["od/yue2"]}}
BUSY = "The GPU is in use (20,112 MiB of 24,564 MiB taken)."


class Helper:
    """The comfy helper at helper:8791: its leases, then the fake ComfyUI behind it.
    `states`: what each answer about a lease says, in order, the last one for good.
    `log`: every request it took, "<method> <path>"."""

    def __init__(self, fake: Fake):
        self.fake = fake
        self.states = ["ready"]
        self.ahead = 0
        self.why = {"waiting": BUSY, "starting": "ComfyUI is starting.",
                    "failed": "The image celine-comfy is missing."}
        self.held: set[str] = set()
        self.n = 0
        self.log: list[str] = []
        self.keys: set[str | None] = set()
        self.forget = False         # the next look at a lease answers 404: a restart
        self.down = False           # it refuses connections
        self.refused = 0            # the connections it refused
        self.error: int | None = None   # it answers every request with this status
        self.answer: dict[str, httpx.Response] = {}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.host != "helper":
            return self.fake(request)
        if self.down:
            self.refused += 1
            raise httpx.ConnectError("refused", request=request)
        path, method = request.url.path, request.method
        self.log.append(f"{method} {path}")
        self.keys.add(request.headers.get("authorization"))
        if self.error:
            return httpx.Response(self.error, text="The helper is restarting.")
        if path == "/leases" and method == "POST":
            self.n += 1
            self.held.add(f"L{self.n}")
            return self._lease(f"L{self.n}")
        if path.startswith("/leases/"):
            lid = path.rsplit("/", 1)[1]
            if method == "DELETE":
                was = lid in self.held
                self.held.discard(lid)
                return httpx.Response(200, json={"released": was})
            if self.forget or lid not in self.held:
                self.forget = False
                self.held.discard(lid)
                self.log.append(f"404 {lid}")
                return httpx.Response(404, json={"error": f"There is no lease {lid}."})
            return self._lease(lid)
        if path in self.answer:
            return self.answer[path]
        return self.fake(request)

    def _lease(self, lid: str) -> httpx.Response:
        state = self.states.pop(0) if len(self.states) > 1 else self.states[0]
        return httpx.Response(200, json={
            "id": lid, "state": state, "why": self.why.get(state),
            "ahead": self.ahead if state == "waiting" else 0})


class Clock:
    """batches.clock, standing still until the test moves it."""

    def __init__(self):
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


@pytest.fixture
async def od(tmp_path, monkeypatch, store):
    """The app with its ComfyUI behind the comfy helper, the app's key saved for it, an
    intercom, and a fixed clock for the batches and the helper's outages."""
    from celine.intercom import Intercom
    from celine.settings.secrets import set_key
    scratch(tmp_path, monkeypatch, providers=OD_PROVIDERS, roles=OD_ROLES)
    for name in ("POLL", "LEASE_POLL", "LEASE_RENEW"):
        monkeypatch.setattr(server, name, 0.01)
    clock = Clock()
    monkeypatch.setattr(batches_mod, "clock", clock)
    monkeypatch.setattr(server, "clock", clock)
    cfg = load()
    set_key(cfg.settings.secrets_root, "od", "k3y")
    fake = Fake()
    helper = Helper(fake)
    llm = LLM(cfg, router=Router(cfg, transport=httpx.MockTransport(helper)))
    async with anyio.create_task_group() as tg:
        services = Services(cfg=cfg, store=store, llm=llm, bus=EventBus())
        services.intercom = Intercom(store)
        services.batches = batches_mod.Batches(services, tg)
        services.fake, services.helper, services.clock = fake, helper, clock
        yield services
        tg.cancel_scope.cancel()


async def _item(store, bid: str, n: int = 0) -> dict:
    return (await batches_mod.get(store, bid))["items"][n]


async def _notices(store) -> list[tuple[str, str]]:
    return await store.read(lambda c: [(r[0], r[1]) for r in c.execute(
        "SELECT to_addr, text FROM intercom WHERE from_addr='system:app' AND kind='notice' "
        "ORDER BY id")])


def test_on_demand_is_a_switch():
    from celine.settings.files import Invalid
    from celine.settings.registry import validate_providers
    assert validate_providers(OD_PROVIDERS)["od"]["options"]["on_demand"] is True
    with pytest.raises(Invalid, match="true or false"):
        validate_providers({"od": {**OD_PROVIDERS["od"], "options": {"on_demand": "yes"}}})


def test_settings_asks_for_the_key_of_a_comfyui_that_starts_on_demand():
    from celine.settings.registry import key_state
    assert key_state("od", OD_PROVIDERS["od"], None) == {
        "state": "not set", "display": {"words": "Not set", "tone": "muted"}, "set_at": None,
        "required": False, "asked": True}
    assert key_state("comfy", PROVIDERS["comfy"], None)["asked"] is False


async def test_a_batch_waits_for_the_gpu_then_runs_under_the_helpers_lease(od):
    helper, store = od.helper, od.store
    helper.states, helper.ahead = ["waiting"], 1
    b = await od.batches.create("images", [{"prompt": "a"}, {"prompt": "b"}])
    od.batches.start(b["id"])
    await until(lambda: od.batches.waits_for_gpu(b["id"]))
    item = await _item(store, b["id"])
    assert item["note"] == f"Waiting for the GPU, 1 ahead. {BUSY[:-1]}"
    assert od.fake.graphs == [], "nothing goes to ComfyUI while the batch waits"
    od.clock.t += 754
    helper.states = ["starting", "ready"]
    await od.batches.wait(b["id"])
    b = await batches_mod.get(store, b["id"])
    assert [i["state"] for i in b["items"]] == ["done", "done"]
    assert [i["seconds"] for i in b["items"]] == [0, 0], "the wait is not an item's time"
    assert helper.log.count("POST /leases") == 1, "one lease for the whole batch"
    assert helper.log.index("POST /free") < helper.log.index("DELETE /leases/L1"), \
        "ComfyUI frees its memory before the lease is released"
    assert [x for x in helper.log if "/leases" in x][-1] == "DELETE /leases/L1"
    assert helper.keys == {"Bearer k3y"}, "every request carries the app's key"
    assert await _notices(store) == [], "a batch of the user's own reports nothing"
    assert od.batches.gpu == {} and od.batches.waited == {}


async def test_a_lease_that_failed_fails_every_item_with_the_helpers_sentence(od):
    od.helper.states = ["waiting", "failed"]
    b = await od.batches.create("images", [{"prompt": "a"}, {"prompt": "b"}])
    b = await od.batches.run(b["id"])
    assert [i["error"] for i in b["items"]] == ["The image celine-comfy is missing."] * 2
    assert od.helper.log.count("POST /leases") == 1, "the second item fails at once"
    assert "DELETE /leases/L1" in od.helper.log and od.fake.graphs == []


async def test_a_helper_that_does_not_answer_fails_the_item_as_comfyui_does(od):
    b = await od.batches.create("images", [{"prompt": "a"}])
    od.helper.down = True
    b = await od.batches.run(b["id"])
    assert b["items"][0]["error"] == "ComfyUI at helper:8791 refused the connection."


async def test_a_helper_restart_while_the_batch_waits_asks_for_a_new_lease(od):
    helper = od.helper
    helper.states = ["waiting"]
    b = await od.batches.create("images", [{"prompt": "a"}])
    od.batches.start(b["id"])
    await until(lambda: od.batches.waits_for_gpu(b["id"]))
    helper.forget, helper.states = True, ["ready"]
    await od.batches.wait(b["id"])
    assert (await _item(od.store, b["id"]))["state"] == "done"
    assert helper.log.count("POST /leases") == 2 and "404 L1" in helper.log
    assert "DELETE /leases/L2" in helper.log and "DELETE /leases/L1" not in helper.log


SILENT = "The comfy helper does not answer and the batch keeps waiting."


def _note_is(od, bid: str, note: str):
    """A check for `until`: the batch's first item has this note."""
    async def check() -> bool:
        return (await _item(od.store, bid)).get("note") == note
    return check


async def test_a_helper_that_stops_answering_while_the_batch_waits_is_waited_out(od):
    helper, store = od.helper, od.store
    helper.states, helper.ahead = ["waiting"], 1
    b = await od.batches.create("images", [{"prompt": "a"}])
    od.batches.start(b["id"])
    await until(lambda: od.batches.waits_for_gpu(b["id"]))
    helper.down = True
    await until(_note_is(od, b["id"], SILENT))
    assert (await _item(store, b["id"]))["state"] == "running"
    assert od.batches.waits_for_gpu(b["id"]), "it still waits for the GPU"
    od.clock.t += 60
    helper.down, helper.error = False, 503            # it starts again: 503 for a while
    looked = helper.log.count("GET /leases/L1")
    await until(lambda: helper.log.count("GET /leases/L1") > looked + 1)
    assert (await _item(store, b["id"]))["note"] == SILENT
    od.clock.t += server.LEASE_OUTAGE - 61             # 119 s since the first look it missed
    looked = helper.log.count("GET /leases/L1")
    await until(lambda: helper.log.count("GET /leases/L1") > looked + 1)
    helper.error, helper.states = None, ["ready"]
    await od.batches.wait(b["id"])
    assert (await _item(store, b["id"]))["state"] == "done"
    assert helper.log.count("POST /leases") == 1, "the lease it held all along"
    assert "DELETE /leases/L1" in helper.log


async def test_a_helper_that_stays_silent_fails_the_item_as_a_helper_that_is_not_there(od):
    helper, store = od.helper, od.store
    helper.states = ["waiting"]
    b = await od.batches.create("images", [{"prompt": "a"}, {"prompt": "b"}])
    od.batches.start(b["id"])
    await until(lambda: od.batches.waits_for_gpu(b["id"]))
    helper.down = True
    await until(_note_is(od, b["id"], SILENT))
    od.clock.t += server.LEASE_OUTAGE
    await od.batches.wait(b["id"])
    b = await batches_mod.get(store, b["id"])
    assert [i["error"] for i in b["items"]] == [
        "ComfyUI at helper:8791 refused the connection."] * 2
    assert od.fake.graphs == [] and not od.batches.waits_for_gpu(b["id"])


async def test_a_helper_restart_in_the_outage_asks_for_a_new_lease(od):
    helper = od.helper
    helper.states = ["starting"]
    b = await od.batches.create("images", [{"prompt": "a"}])
    od.batches.start(b["id"])
    await until(_note_is(od, b["id"], "Waiting for the GPU. ComfyUI is starting"))
    helper.down = True
    await until(_note_is(od, b["id"], SILENT))
    assert not od.batches.waits_for_gpu(b["id"]), "a lease that starts waits for no GPU"
    helper.down, helper.forget, helper.states = False, True, ["ready"]
    await od.batches.wait(b["id"])
    assert (await _item(od.store, b["id"]))["state"] == "done"
    assert helper.log.count("POST /leases") == 2 and "404 L1" in helper.log
    assert "DELETE /leases/L2" in helper.log


async def test_a_stop_ends_the_wait_and_releases_the_lease(od, store):
    od.helper.states = ["waiting"]
    skill = ImageGenerator(od.cfg)
    skill.app = od
    ctx, _ = await _call(store, await conversations.create(store), "c1")
    r = await skill.generate(ctx, items=[{"prompt": "a"}])
    bid = r.content.split()[1]
    await until(lambda: any(od.batches.waits_for_gpu(k) for k in od.batches.running))
    r = await skill.stop(ctx, batch=bid)
    assert r.content.startswith(f"Batch {bid} is stopped: 0 of 1 made.")
    assert od.helper.log[-1] == "DELETE /leases/L1" and od.fake.graphs == []
    assert await _notices(store) == [], "it stopped it and heard how it ended"


async def test_the_lease_is_renewed_while_held_and_released_after_an_error_or_a_stop(od):
    fake, helper = od.fake, od.helper
    helper.answer["/prompt"] = httpx.Response(500, json={"error": "out of memory"})
    b = await od.batches.run((await od.batches.create("images", [{"prompt": "a"}]))["id"])
    assert b["items"][0]["error"] == "ComfyUI at helper:8791 returned 500: out of memory"
    assert helper.log[-1] == "DELETE /leases/L1"

    del helper.answer["/prompt"]
    fake.hang = True
    b = await od.batches.create("images", [{"prompt": "a"}, {"prompt": "b"}])
    od.batches.start(b["id"])
    await fake.queued.wait()
    await until(lambda: helper.log.count("GET /leases/L2") >= 2)
    assert await od.batches.stop(b["id"]) is True
    assert [x for x in helper.log if "/leases" in x][-1] == "DELETE /leases/L2"
    assert fake.bodies["helper /interrupt"] == [{"prompt_id": "p1"}]
    assert (await batches_mod.get(od.store, b["id"]))["state"] == "stopped"


async def test_a_lease_the_helper_lost_while_held_is_asked_for_again(od):
    fake, helper = od.fake, od.helper
    fake.hang = True
    b = await od.batches.create("images", [{"prompt": "a"}, {"prompt": "b"}])
    od.batches.start(b["id"])
    await fake.queued.wait()
    helper.forget = True
    await until(lambda: "404 L1" in helper.log)
    fake.hang = False
    await od.batches.wait(b["id"])
    b = await batches_mod.get(od.store, b["id"])
    assert [i["state"] for i in b["items"]] == ["done", "done"]
    posts = [n for n, x in enumerate(helper.log) if x == "POST /leases"]
    assert len(posts) == 2 and posts[0] < helper.log.index("404 L1") < posts[1], \
        "the second item takes a new lease"
    assert "DELETE /leases/L2" in helper.log


async def test_wait_true_returns_a_batch_that_waits_and_the_app_says_when_it_is_done(
        od, store, monkeypatch):
    from celine.skills.images import GPU_LATER
    monkeypatch.setattr(batches_mod, "GPU_TRY", 0.0)
    od.helper.states = ["waiting"]
    skill = ImageGenerator(od.cfg)
    skill.app = od
    cid = await conversations.create(store)
    ctx, _ = await _call(store, cid, "c1")
    r = await skill.generate(ctx, items=[{"prompt": "a"}], wait=True)
    bid = r.content.split()[1]
    assert not r.is_error and r.content.startswith(f"Batch {bid} is running: 0 of 1 made.")
    assert f": Waiting for the GPU. {BUSY}\n" in r.content
    assert r.content.endswith("\n" + GPU_LATER)
    od.clock.t += 754
    od.helper.states = ["ready"]
    [b] = await batches_mod.list_batches(store, "images", conversation=cid)
    await od.batches.wait(b["id"])
    [(to, text)] = await _notices(store)
    made = (await _item(store, b["id"]))["attachment"]["id"][:8]
    assert to == f"agent:{cid}"
    assert text == (f"Batch {bid} waited 12 min for the GPU and is done: 1 of 1 made.\n"
                    f"1. image {made}: Anima turbo, 832x1216, seed "
                    f"{b['items'][0]['seed']}, 0 s.")


async def test_a_call_hears_once_when_its_batch_is_done_and_how_long_it_waited(od, store):
    """A batch that did not wait for the GPU said nothing when it was done, so the agent
    never heard its pictures were ready."""
    skill = MusicGenerator(od.cfg)
    skill.app = od
    cid = await conversations.create(store)
    ctx, _ = await _call(store, cid, "m1", "music_generator__generate")
    od.helper.states = ["starting", "ready"]          # ComfyUI comes up: no wait for the GPU
    r = await skill.generate(ctx, items=[{"style": "ambient"}])
    assert "When it is done, a message from the app says what was made." in r.content
    [first] = await batches_mod.list_batches(store, "music", conversation=cid)
    await od.batches.wait(first["id"])
    [(to, text)] = await _notices(store)
    assert to == f"agent:{cid}" and text.startswith(
        f"Batch {first['id'][:8]} is done: 1 of 1 made.\n1. track "), "no wait, none named"

    import math
    from types import SimpleNamespace
    turn_clock = SimpleNamespace(deadline=100.0)
    od.llm.turn_clock[ctx.turn_id] = turn_clock
    od.helper.states = ["waiting"]
    await skill.generate(ctx, items=[{"style": "ambient"}])
    [b] = [x for x in await batches_mod.list_batches(store, "music", conversation=cid)
           if x["state"] == "running"]
    await until(lambda: od.batches.waits_for_gpu(b["id"]))
    assert turn_clock.deadline == math.inf, "the wait for the GPU is not the turn's work"
    od.clock.t += 30
    od.helper.states = ["ready"]
    await od.batches.wait(b["id"])
    assert 100.0 < turn_clock.deadline < math.inf
    (to, text) = (await _notices(store))[-1]
    assert len(await _notices(store)) == 2, "one notice each"
    assert to == f"agent:{cid}" and text.startswith(
        f"Batch {b['id'][:8]} waited 30 s for the GPU and is done: 1 of 1 made.\n1. track ")


def test_frames_are_picked_evenly_from_the_first_to_the_last_once_each():
    assert frames_mod.picks(121, 5) == [0, 30, 60, 90, 120]
    assert frames_mod.picks(10, 1) == [0] and frames_mod.picks(1, 4) == [0]
    assert frames_mod.picks(4, 12) == [0, 1, 2, 3], "no frame twice"
    assert frames_mod.picks(0, 3) == []


def test_a_video_presets_frame_step_is_its_own():
    """Wan takes 4n + 1 frames and LTX 8n + 1: a video preset says its step ([frames] step,
    4 when left out), and the editor shows it."""
    import tomllib
    from pathlib import Path
    root = Path(presets.__file__).resolve().parents[3] / "config" / "video_presets"
    data = tomllib.loads((root / "wan2.2-5b.toml").read_text(encoding="utf-8"))
    workflow = json.loads((root / "wan2.2-5b.json").read_text(encoding="utf-8"))
    bad: list[str] = []
    wan = presets.build("video", "wan", dict(data), workflow, bad)
    assert wan is not None and wan.frame_step == 4, bad
    ltx = presets.build("video", "ltx", {**data, "frames": {"step": 8}}, workflow, bad)
    assert ltx is not None and ltx.frame_step == 8 and bad == []
    assert presets.values(ltx)["frames.step"] == 8
    assert any(f["key"] == "frames.step" for f in presets.fields(ltx))
    assert presets.build("video", "x", {**data, "frames": {"step": 0}}, workflow, bad) is None
    assert any(b.startswith("frames has step") for b in bad)
