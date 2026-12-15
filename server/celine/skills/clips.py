"""Video with ComfyUI: one batch per call (comfyui/batches.py), the same way as images and
music.

The agent's call starts the batch in the app's task group and returns at once with one slot
per clip; the batch fills the slots in place as each clip is made, and a message from the
app says when it is done. A clip may start from a picture (`source`, named as an image
edit's source is). `look` shows it a clip: the stills its preset saves with each clip (the
first frame, two in between and the last), the way image_generator's look shows a picture,
with no copy kept; or, with `frames`, that many frames sampled evenly from the clip itself
(comfyui/frames.py), each with its time, kept with the call alone, so it sees how a clip
moves and not only where it starts and ends.
"""
from __future__ import annotations

from typing import Annotated, Required, TypedDict

import httpx

from .. import attachments, vision
from ..errors import CelineError
from ..comfyui import batches as batches_mod, frames as frames_mod, life, presets as presets_mod
from . import ToolContext, ToolResult, guide, tool, described
from .images import (LABEL, MODEL_FILE, MODEL_KIND, MODEL_KINDS, MODEL_WHY, NODE, NODE_PRESET, NODE_REPO,
                     NODE_SEARCH, NODE_WHY, PRESET_PART, PROPOSE_WHY, REPLACES, REPORTS,
                     TEMPLATE_NAME, TEMPLATE_PART, TEMPLATE_SEARCH, VALUES, WAIT, WORKFLOW,
                     Generator, batch_generate, batch_keep, batch_read, batch_stop,
                     model_request, node_look_up, node_request, preset_propose, preset_read,
                     settled_head, template_list, template_read, took)

SHORT = batches_mod.SHORT


def _label_size(i: dict) -> tuple[str, str]:
    """A slot's preset label and its size, "1280x704"."""
    p = presets_mod.of("video").get(i.get("preset", ""))
    att = i.get("attachment") or {}
    return (p.label if p else i.get("preset") or "",
            f"{att.get('width', i.get('width'))}x{att.get('height', i.get('height'))}")


class Item(TypedDict, total=False):
    prompt: Required[Annotated[str, "What happens in the clip: the subject, the motion, the "
                                    "place and the light, the camera (the guide shows how)."]]
    source: Annotated[str, "A picture the clip starts from, named as an image edit's source "
                           "is: an image's short id, portrait for your portrait, or the file "
                           "name of one {{username}} attached here. Empty: from the prompt "
                           "alone."]
    source2: Annotated[str, "A second picture, for a preset that takes one (its line in "
                            "the guide says so), such as the frame a first-last-frame "
                            "clip ends on; named as source is."]
    track: Annotated[str, "A track the clip moves to and keeps as its sound, for a preset "
                          "that takes one (its line in the guide says so): a track's short "
                          "id, or an audio file in your box, like ~/song/vocals.wav. A voice "
                          "alone gives the closest lip sync."]
    track_start: Annotated[float, "The second of the track the clip starts at. Default 0."]
    motion: Annotated[str, "A clip whose motion the clip follows, for a preset that takes "
                           "one (its line in the guide says so): a clip's short id, or a "
                           "video file in your box, like ~/moves/dance.mp4. The clip has its "
                           "frames and their rate, or seconds of them."]
    seconds: Annotated[float, "How long the clip lasts. Empty: the preset's default."]
    negative: Annotated[str, "What to keep out of it, when the preset reads a negative "
                             "prompt."]
    width: Annotated[int, "In pixels. Empty: the preset's, or the picture's shape."]
    height: Annotated[int, "In pixels."]
    preset: Annotated[str, "A video preset id. Empty: the first of the Video generation "
                           "list."]


def item_line(i: dict, cfg, lives: bool = False) -> str:
    """One slot of a batch (as batches.view gives it), as it reads it; `lives`: when it is
    cleared or that it is kept."""
    n = i["index"] + 1
    if i["state"] == "failed":
        return f"{n}. failed: {i['error']}"
    if i["state"] == "stopped":
        return f"{n}. stopped before it was made."
    label, size = _label_size(i)
    length = i.get("length") or 0
    secs = f"{length / i['fps']:.1f} s" if length and i.get("fps") else "its preset's length"
    src = f" From picture {i['source']['id'][:SHORT]}." if i.get("source") else \
        f" Sound for clip {i['sound_for']['id'][:SHORT]}." if i.get("sound_for") else ""
    if i.get("source2"):
        src += f" Second picture {i['source2']['id'][:SHORT]}."
    if i.get("track"):
        src += (f" To track {i['track']['id'][:SHORT]} ({i['track']['filename']}) from "
                f"{i.get('track_start') or 0:g} s.")
    if i.get("motion"):
        src += f" Motion of clip {i['motion']['id'][:SHORT]} ({i['motion']['filename']})."
    if i["state"] != "done":
        return (f"{n}. {label}, {size}, {secs}, seed {i['seed']}: "
                f"{i.get('note') or i['state']}.{src}")
    att = i["attachment"]
    lived = life.words(cfg, att.get("life")) if lives else ""
    frames = len(i.get("frames") or [])
    return (f"{n}. clip {att['id'][:SHORT]}: {label}, {size}, {secs}, seed {i['seed']}, "
            f"{took(i)}.{src} {frames} stills for video_generator__look."
            + (f" {lived}" if lived else ""))


def batch_text(b: dict, cfg, *, started: bool, chat: bool = True,
               waited: float | None = None, lives: bool = False) -> str:
    """A batch as it reads it; started in a chat (`chat`), the user sees it there.
    `waited`: the seconds it waited for the GPU (images.settled_head)."""
    items = batches_mod.view(b)["items"]
    if started:
        sees = f" {cfg.user} sees each one in this conversation when it is done." if chat \
            else ""
        head = (f"Batch {b['id'][:SHORT]} started: {len(items)} clip"
                f"{'s' if len(items) != 1 else ''}, made one after the other, minutes "
                f"each.{sees} {REPORTS} video_generator__read shows the batch.")
    else:
        head = settled_head(b, waited)
    return "\n".join([head] + [item_line(i, cfg, lives) for i in items])


class VideoGenerator(Generator):
    name = "video_generator"
    guide = guide("video_generator")
    description = described()
    role = "video"

    def _text(self, b: dict, started: bool, chat: bool = True,
              waited: float | None = None, lives: bool = False) -> str:
        return batch_text(b, self.cfg, started=started, chat=chat, waited=waited,
                          lives=lives)

    @property
    def docs(self) -> dict[str, str]:
        """The presets of the role, from their files, shown after the guide."""
        found = self._presets()
        return {"presets": "\n\n".join(presets_mod.docs(p, n == 0)
                                       for n, p in enumerate(found))} if found else {}

    @tool(read_only=False, destructive=False, open_world=True, timeout=batches_mod.WAIT_MAX)
    async def generate(
        self,
        ctx: ToolContext,
        items: Annotated[list[Item], "The clips, in order: each from its prompt, or with "
                                     "source from a picture, with track moving to a "
                                     "track, and with motion following a clip's motion."],
        count: Annotated[int, "How many clips of each item, each with its own seed. "
                              "Default 1."] = 1,
        wait: Annotated[bool, WAIT] = False,
    ) -> ToolResult:
        """Make short video clips with ComfyUI: from a prompt, or from a picture brought to
        life (`source`), moving as another clip moves (`motion`). Load the guide first: it has the prompt rules. The call returns at
        once with the batch id and one slot per clip; a clip takes minutes. The clips are
        made one after the other and appear in this conversation as each is done;
        {{username}} sees them there. When the batch is done, one message from the app
        says what was made (none when wait=true already returned it done). You see a clip
        through its stills with video_generator__look. video_generator__read shows a
        batch, video_generator__stop stops one. What you make is cleared after the number
        of days set in Settings unless video_generator__keep keeps it. Returns: the batch
        id and each slot."""
        from .places import place_of
        brought = await self._box_files(ctx, items)
        if isinstance(brought, str):
            return ToolResult(content=brought, is_error=True)
        chat = await ctx.store.read(lambda c: place_of(c, ctx.conversation_id)) == "chat"
        return await batch_generate(self.app, ctx, "video", brought, count, wait,
                                    lambda b, s, waited=None: self._text(b, s, chat, waited))

    async def _box_files(self, ctx: ToolContext, items: list) -> list | str:
        """The items with each track and motion clip that is a file in its box (~/ or /)
        brought into the app as a file of this call, named by its id from then on; the
        sentence why one did not come, else."""
        from .. import box_files
        out, got = [], {}
        for item in items:
            item = dict(item) if isinstance(item, dict) else item
            for key in ("track", "motion"):
                ref = str(item.get(key) or "").strip() if isinstance(item, dict) else ""
                if not ref.startswith(("~/", "/")):
                    continue
                if ref not in got:
                    try:
                        row = await attachments.save_stream(
                            self.cfg, ctx.store, box_files.stream(self.cfg, ref),
                            ref.rsplit("/", 1)[-1], None, tool_call_id=ctx.tool_call_id,
                            in_message=False, limit=int(self.cfg.r("max_attachment_bytes")))
                    except (FileNotFoundError, RuntimeError) as e:
                        return str(e)
                    except CelineError as e:
                        return e.message
                    except httpx.HTTPError as e:
                        return (f"Your box did not answer ({type(e).__name__}), so {ref} did "
                                f"not come.")
                    got[ref] = row["id"]
                item[key] = got[ref]
            out.append(item)
        return out

    @tool(read_only=False, destructive=False, open_world=True, timeout=batches_mod.WAIT_MAX)
    async def add_sound(
        self,
        ctx: ToolContext,
        clip: Annotated[str, "The clip's short id, like f5ef648c, from a batch's lines."],
        prompt: Annotated[str, "What is heard, in the order it is heard: the sounds of what "
                               "moves, of the place, a voice if any (the guide shows how)."],
        negative: Annotated[str, "What to keep out of the sound, when the preset reads a "
                                 "negative prompt."] = "",
        seed: Annotated[int | None, "The same seed and prompt give the same sound. Empty: "
                                    "a new one."] = None,
        preset: Annotated[str, "A sound preset id. Empty: the first sound preset of the "
                               "Video generation list."] = "",
        wait: Annotated[bool, WAIT] = False,
    ) -> ToolResult:
        """Give one of your clips its sound with ComfyUI: the picture stays as it was, and
        the prompt says what is heard. Load the guide first: it has the prompt rules. The
        call returns at once with the batch id and its slot; the sound takes minutes. The
        clip with its sound is a new clip in this conversation, and the silent one stays,
        so another prompt can try again. When it is done, one message from the app says
        so (none when wait=true already returned it done). Returns: the batch id and its
        slot."""
        got = await life.find(ctx.store, "video", clip.strip())
        if isinstance(got, str):
            return ToolResult(content=got, is_error=True)
        row = await attachments.get(ctx.store, got["id"]) or {}
        if row.get("life") == "cleared":
            return ToolResult(content=attachments.cleared_line(
                self.cfg, "video", row["id"], row["life_at"], ""), is_error=True)
        item: dict = {"clip": got["id"], "prompt": prompt, "negative": negative,
                      "preset": preset}
        if seed is not None:
            item["seed"] = seed
        from .places import place_of
        chat = await ctx.store.read(lambda c: place_of(c, ctx.conversation_id)) == "chat"
        return await batch_generate(self.app, ctx, "video", [item], 1, wait,
                                    lambda b, s, waited=None: self._text(b, s, chat, waited))

    @tool()
    async def read(
        self,
        ctx: ToolContext,
        batch: Annotated[str, "The batch id from generate, like 3f2a9c1e."],
    ) -> ToolResult:
        """A batch's state: each slot, waiting, being made, made (with its clip's short
        id and when it is cleared, or that it is kept), failed (with why) or stopped.
        Returns: one line per clip."""
        return await batch_read(ctx, "video", batch, self._text)

    @tool(read_only=False, destructive=False)
    async def stop(
        self,
        ctx: ToolContext,
        batch: Annotated[str, "The batch id from generate, like 3f2a9c1e."],
    ) -> ToolResult:
        """Stop a batch: the clip being made is interrupted, the ones after it are not
        made. What was made stays. Returns: the batch."""
        return await batch_stop(self.app, ctx, "video", batch, self._text)

    @tool(read_only=False, destructive=False)
    async def keep(
        self,
        ctx: ToolContext,
        clips: Annotated[list[str], "The clips' short ids, like f5ef648c, from a batch's "
                                    "lines."],
        let_go: Annotated[bool, "True: let them go, so they are cleared after their days "
                                "again. Default false: keep them."] = False,
    ) -> ToolResult:
        """Keep clips you made, so they are never cleared (their stills with them); what
        is not kept is cleared after the number of days set in Settings. Returns: one line
        per clip."""
        return await batch_keep(self.cfg, ctx, "video", clips, let_go)

    @tool()
    async def look(
        self,
        ctx: ToolContext,
        clips: Annotated[list[str] | None, "The clips' short ids, like f5ef648c, from a "
                                           "batch's lines."] = None,
        batch: Annotated[str, "A batch id from generate: every clip it made, in "
                              "order."] = "",
        question: Annotated[str | None, "What you want to know, when your model cannot see "
                                        "images and another describes the stills."] = None,
        frames: Annotated[int | None, "How many frames to sample from each clip, evenly "
                                      "from its first to its last, each with its time: "
                                      f"what moves and when. {frames_mod.MOST} at most of "
                                      "all the clips together. Left out: the four stills "
                                      "its preset saved."] = None,
    ) -> ToolResult:
        """Look at clips you made: for each clip its four stills (its first frame, two
        in between and its last), or with `frames` that many frames sampled from the clip
        itself, each with its time, in order. Four stills show where a clip starts and
        ends, not how it moves: before you say what moves, when or for how long, look
        with frames. Example: video_generator__look(clips=["f5ef648c"], frames=12).
        Returns: one line per clip and per frame, or their descriptions when your model
        cannot see images."""
        refs = [str(r).strip() for r in clips or () if str(r).strip()]
        lines: list[str] = []
        batch = (batch or "").strip()
        if batch:
            try:
                b = await batches_mod.find(ctx.store, "video", batch)
            except presets_mod.ImageError as e:
                lines.append(str(e))
            else:
                lines.append(settled_head(b, None))
                refs = [i["attachment"]["id"] for i in b["items"]
                        if i["state"] == "done" and i.get("attachment")] + refs
        elif not refs:
            return ToolResult(content="Give clips, by their short ids, or a batch id.",
                              is_error=True)
        if frames is not None and not 1 <= frames * len(refs) <= frames_mod.MOST:
            return ToolResult(content=f"frames times the clips is at most "
                                      f"{frames_mod.MOST}: {frames} frames of {len(refs)} "
                                      f"clip{'' if len(refs) == 1 else 's'} is "
                                      f"{frames * len(refs)}.", is_error=True)
        sees = await attachments.turn_sees_images(self.cfg, ctx)
        llm = self.app.llm if self.app is not None else None
        shown: list[dict] = []
        done: set[str] = set()
        for ref in refs:
            got = await life.find(ctx.store, "video", ref)
            if isinstance(got, str):
                lines.append(got)
                continue
            if got["id"] in done:
                continue
            done.add(got["id"])
            row = await attachments.get(ctx.store, got["id"]) or {}
            if row.get("life") == "cleared":
                lines.append(attachments.cleared_line(self.cfg, "video", row["id"],
                                                      row["life_at"], ""))
                continue
            item = await batches_mod.made_item(ctx.store, got["id"])
            if frames is not None:
                lines += await self._sampled(ctx, got["id"], row, item or {}, frames,
                                             len(done), shown, sees, llm, question)
                continue
            stills = [f for f in (item or {}).get("frames") or []
                      if attachments.blob_path(self.cfg, f["sha256"]).exists()]
            n = len(done)
            if not stills:
                lines.append(f"{n}. clip {got['id'][:SHORT]}: its stills are no longer "
                             f"stored.")
                continue
            label, size = _label_size(item or {})
            lines.append(f"{n}. clip {got['id'][:SHORT]}: {label}, {size}, "
                         f"{len(stills)} stills, first to last: "
                         f"{(item or {}).get('prompt') or ''}".rstrip())
            for k, f in enumerate(stills, 1):
                shown.append({x: f[x] for x in ("id", "filename", "sha256", "media_type")})
                if not sees:
                    data = attachments.blob_path(self.cfg, f["sha256"]).read_bytes()
                    lines.append(f"   still {k}: " + await vision.describe(
                        llm, data, ctx.conversation_id, ctx.turn_id, question))
        if not shown:
            return ToolResult(content="\n".join(lines), is_error=True)
        return ToolResult(content="\n".join(lines),
                          display={"count": len(shown), **({"see": shown} if sees else {})})

    async def _sampled(self, ctx: ToolContext, aid: str, row: dict, item: dict, n: int,
                       k: int, shown: list[dict], sees: bool, llm, question) -> list[str]:
        """Clip `aid`'s lines with `n` frames sampled from it (comfyui/frames.py), each
        kept with the call alone (as browser__look keeps a screen) and named in `shown`."""
        short = aid[:SHORT]
        path = attachments.blob_path(self.cfg, row.get("sha256") or "")
        if not path.exists():
            return [f"{k}. clip {short}: its file is no longer stored."]
        try:
            total, got = await frames_mod.sample(path.read_bytes(), n)
        except frames_mod.FramesError as e:
            return [f"{k}. clip {short}: its frames could not be sampled: {e}"]
        label, size = _label_size(item)
        lines = [f"{k}. clip {short}: {label}, {size}, {len(got)} of its {total} frames, "
                 f"first to last: {item.get('prompt') or ''}".rstrip()]
        for j, f in enumerate(got, 1):
            kept = await attachments.save_generated(
                self.cfg, ctx.store, f.jpeg, f"{short}-{f.index:04d}.jpg", "image/jpeg",
                ctx.tool_call_id or None, in_message=False)
            shown.append({x: kept[x] for x in ("id", "filename", "sha256", "media_type")})
            line = f"   frame {j}: {f.seconds:g} s (frame {f.index + 1} of {total})"
            if not sees:
                line += ": " + await vision.describe(llm, f.jpeg, ctx.conversation_id,
                                                      ctx.turn_id, question)
            lines.append(line)
        return lines

    # ---- model files (comfyui/model_files.py) --------------------------------------------

    @tool(read_only=False, destructive=False, open_world=True)
    async def request_model(
        self,
        ctx: ToolContext,
        preset: Annotated[str, "The video preset the file is for, by its id, like a preset of "
                               "yours that names files ComfyUI lacks."],
        kind: Annotated[MODEL_KINDS, MODEL_KIND],
        file: Annotated[str, MODEL_FILE],
        why: Annotated[str, MODEL_WHY],
    ) -> ToolResult:
        """Ask {{username}} to download a file a video preset needs, from Hugging Face or
        Civitai, through the comfy helper: a diffusion model, a LoRA, a VAE, a text or
        audio encoder, a model patch or a CLIP vision model the preset's workflow names and
        ComfyUI lacks goes where the workflow names it. image_generator__search_models and read_model find the file. Then it waits for
        {{username}}'s approval; the call returns at once. A message from the app says when
        the file is ready, or why it did not come. Example:
        video_generator__request_model(preset="wan2.2-14b-i2v", kind="vae",
        file="hf:Comfy-Org/Wan_2.2_ComfyUI_Repackaged/split_files/vae/wan_2.1_vae.safetensors",
        why="The VAE the 14B image-to-video preset decodes with.").
        Returns: what was asked for, or why nothing was."""
        return await model_request(self.app, ctx, preset, kind, file, why)

    # ---- presets of its own (comfyui/proposals.py) ---------------------------------------

    @tool()
    async def read_preset(
        self,
        ctx: ToolContext,
        preset: Annotated[str, "A video preset id, like wan2.2-5b."],
        part: Annotated[int | None, PRESET_PART] = None,
    ) -> ToolResult:
        """Read a video preset as Settings' editor has it: its values, what each field is,
        and its workflow with its placeholders, the way propose_preset takes them.
        Example: video_generator__read_preset(preset="wan2.2-5b"). Returns: JSON, a long
        one in parts."""
        return await preset_read(self.cfg, ctx, "video", preset, part)

    @tool(open_world=True)
    async def look_up_node(
        self,
        ctx: ToolContext,
        node: Annotated[str, NODE] = "",
        search: Annotated[str, NODE_SEARCH] = "",
    ) -> ToolResult:
        """Look up a node of ComfyUI, for a workflow you write: one class's inputs with
        their types and choices and its outputs, or the classes that match some words.
        Example: video_generator__look_up_node(node="SaveVideo"). Returns: the node, or
        one line per class."""
        return await node_look_up(self.app, "video", node, search)

    @tool(open_world=True)
    async def list_templates(
        self,
        ctx: ToolContext,
        search: Annotated[str, TEMPLATE_SEARCH] = "",
    ) -> ToolResult:
        """List ComfyUI's own workflow templates that run on this machine, to make a preset
        of: each with its models, what it does and its tags. Most of what ComfyUI can do has
        a template, so look here first. Example:
        video_generator__list_templates(search="lip sync"). Returns: one line per template."""
        return await template_list(self.app, "video", search)

    @tool(open_world=True)
    async def read_template(
        self,
        ctx: ToolContext,
        name: Annotated[str, TEMPLATE_NAME],
        part: Annotated[int | None, TEMPLATE_PART] = None,
    ) -> ToolResult:
        """Read one of ComfyUI's templates as a workflow in API format, to make a preset of:
        where its own values went (each a place for a placeholder), the files it reads and
        saves, the model files this ComfyUI lacks with where each comes from, and the
        workflow. Put the placeholders in, name files this ComfyUI has or ask for the ones
        it lacks, and propose it. Returns: the head and the workflow, a long one in parts."""
        return await template_read(self.app, ctx, "video", name, part)

    @tool(read_only=False, destructive=False, open_world=True)
    async def request_node(
        self,
        ctx: ToolContext,
        repo: Annotated[str, NODE_REPO],
        why: Annotated[str, NODE_WHY],
        preset: Annotated[str, NODE_PRESET] = "",
    ) -> ToolResult:
        """Ask {{username}} to add a custom node pack to ComfyUI, for what no node of its
        own (look_up_node) and no template (list_templates) does. The card shows the
        repository, its commit and the Python packages it installs; the call waits for the
        answer. Approved, ComfyUI's image is built with the pack and checked, and used only
        when every node loads: a message from the app says when it is in, with its nodes,
        or why not. Returns: the answer and what happens next."""
        return await node_request(self.app, ctx, "video", repo, why, preset)

    @tool(read_only=False, destructive=False, open_world=True)
    async def propose_preset(
        self,
        ctx: ToolContext,
        label: Annotated[str, LABEL],
        workflow: Annotated[dict, WORKFLOW],
        why: Annotated[str, PROPOSE_WHY],
        values: Annotated[dict | None, VALUES] = None,
        replaces: Annotated[str, REPLACES] = "",
    ) -> ToolResult:
        """Propose a video preset of your own: a ComfyUI workflow with the app's
        placeholders ({{prompt}}, {{negative}}, {{seed}}, {{width:1280}}, {{height:704}},
        {{length:121}}, {{fps:24}}, {{image}} for a start picture, {{image2}} for a second
        one, such as the frame it ends on, {{audio}} and {{audio_start}} for a track the
        clip moves to and where it starts in it) and its texts. Checked at
        once as Settings checks an uploaded workflow and an edit; then it waits until
        {{username}} approves it, and is saved as one of {{username}}'s presets, on, at the
        end of the Video generation list. With replaces, it replaces a preset you proposed
        before; a preset that came with the app or one {{username}} made is never replaced.
        Returns: the preset's id, or every problem, or why nothing was saved."""
        return await preset_propose(self.app, ctx, "video", label, workflow, values,
                                    replaces, why)
