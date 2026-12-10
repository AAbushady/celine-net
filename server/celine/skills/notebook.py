"""The notebook: its own space, as files, `var/notebook/` (agent.notebook).

A sub-agent's conversation may be limited to one folder (`conversations.notebook_folder`,
set by sub_agents/skill.py). The limit is enforced here, in every tool and in the index,
never left to the prompt."""
from __future__ import annotations

import asyncio
import difflib
import hashlib
import json
import re
from datetime import datetime, timezone
from fnmatch import fnmatch
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Literal

import httpx

from ..config import CONFIG_DIR
from ..turns.compact import one_line
from . import ToolContext, ToolResult, guide, knob, parts, tool, described
from . import note_feelings, notebook_index, quotes
from .anchors import Edit, EditRefused, apply, is_stamp, lines_of, named, numbered, plan
from ..clock import zone
from ..core.ids import when
from ..errors import ToolRefused

# Settings, Advanced, read at use (cfg.r): the index in every system prompt, capped both
# ways, and both caps are told to it
KNOBS = (
    knob("notebook.index_max_entries", "Notes in the index", None, 1, 10_000, 10,
         "How many notes the notebook index in every system prompt lists."),
    knob("notebook.index_max_chars", "Index length", "characters", 100, 1_000_000, 4000,
         "How long the notebook index in every system prompt may be."),
)
# the seeds ship as config/notebook_seed/<rel>, copied once, its own from then on; it reads
# them and never writes or deletes them (owner "config")
SEEDS = {
    "identity.md": "who you are, written by {{username}}",
    "opinions/README.md": "what goes under opinions/",
    "appearance/README.md": "what goes under appearance/",
}
# its own: created empty once, never protected, never re-created once it deletes them;
# appearance/ only with images on, made at the first start that has it on (the folder is
# the mark: its README is a seed, so the folder stays)
PLACEHOLDERS = {
    "appearance/body.md": "(empty. yours to fill, or leave.)\n",
    "appearance/face.md": "(empty. yours to fill, or leave.)\n",
    "appearance/hair.md": "(empty. yours to fill, or leave.)\n",
    "appearance/clothes.md": "(empty. yours to fill, or leave.)\n",
    "opinions/{{username}}.md": "(what you think of {{username}}. yours.)\n",
    "curious.md": None,            # notebook/curious.md, read when seeded
}
NOTES_HEAD = "[your notes]"   # notes_block's first line (turns/legend.py)
UNNAMED = ("", "User")      # the user's name before the first run sets it
WAITING = "placeholders were created, the ones named after the user wait for a name\n"
EXPORT = "notebook-export"       # the folder in its box home notebook__export copies into
EXPORT_MAX = 50
FELT = ("Optional: what you feel as you write this, in your own words, a word or a few, at "
        f"most {note_feelings.FELT_MAX} characters. It stays with the sections this save makes "
        "or changes, and shows beside them when they come back. Leave it out when you have "
        "nothing to say there.")


class Notebook:
    name = "notebook"
    app = None          # the running app (core/services.py), from skills.build
    guide = guide("notebook")
    description = described()

    def __init__(self, cfg):
        self.cfg = cfg
        self.protected = set(SEEDS)
        # the notes the user marked as theirs, toggled from the browser (kv)
        self.marked: set[str] = set()

    def carry(self, old) -> None:
        """A reload's rebuild keeps the marks (reload.py)."""
        self.marked = set(old.marked)

    @property
    def root(self) -> Path:
        """The agent's notebook, the one notebook."""
        return self.cfg.agent.notebook

    async def message_context(self, ctx: ToolContext, message: dict):
        """`[your memory]`: the sections of its notes a new user message brings up,
        graded (skills/recall.py)."""
        from . import recall
        return await recall.block(self.cfg, ctx.store, ctx.conversation_id, ctx.turn_id,
                                  message)

    async def load_marks(self, store) -> None:
        raw = await store.kv_get("notebook_protected")
        self.marked = set(json.loads(raw)) if raw else set()

    async def mark(self, store, path: str, protected: bool) -> None:
        rel = str(Path(path))
        if protected:
            self.marked.add(rel)
        else:
            self.marked.discard(rel)
        await store.kv_set("notebook_protected", json.dumps(sorted(self.marked)))

    def tag(self, path: str) -> str:
        """What to tell it after a path: nothing when it is its own."""
        owner = self.owner(path)
        if owner == "generated":
            return "  [generated, read-only]"
        if owner:
            return self.cfg.substitute("  [{{username}}'s, you can read it, not change it]")
        return ""

    def owner(self, path: str) -> str | None:
        """'config', 'marked', 'generated', or None when the file is its own."""
        rel = str(Path(path))
        if rel == "tools" or rel.startswith("tools/"):
            return "generated"
        if rel in self.protected:
            return "config"
        if rel in self.marked:
            return "marked"
        return None

    def virtual(self) -> dict[str, str]:
        """The tools/ folder of the notebook browser (for {{username}}, not it): every
        skill's reference."""
        from .toolsdoc import render
        registry = getattr(self.app, "registry", None)      # the running app's
        return render(registry, self.cfg) if registry is not None else {}

    async def seed(self, store) -> list[str]:
        return await self.seed_one(store)

    async def seed_one(self, store) -> list[str]:
        """Write the files {{username}} owns if they are missing. Never overwrites."""
        from ..settings import features
        made = []
        self.root.mkdir(parents=True, exist_ok=True)
        images = features.on(self.cfg, "images")
        looks = images and not (self.root / "appearance").exists()
        for rel, summary in SEEDS.items():
            target = self.root / rel
            if target.exists() or (rel.startswith("appearance/") and not images):
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            # kept as written: {{name}} and {{username}} are filled in when read, so
            # the names set on the first run (after this seed) are the ones it reads
            body = (CONFIG_DIR / "notebook_seed" / rel).read_text()
            target.write_text(body)
            await notebook_index.upsert(store, rel, self.cfg.substitute(summary),
                                         len(body), body)
            made.append(rel)
        for rel, body in PLACEHOLDERS.items():
            if rel.startswith("appearance/") and looks:
                made.append(await self._placeholder(store, rel, body))
        marker = self.root / ".placeholders"
        first = not marker.exists()
        if first or marker.read_text() == WAITING:
            waiting = False
            for rel, body in PLACEHOLDERS.items():
                named = "{{username}}" in rel
                if rel.startswith("appearance/") or (not first and not named):
                    continue
                if named and self.cfg.user in UNNAMED:
                    waiting = True          # named after the user, once there is a name
                    continue
                rel = self.cfg.substitute(rel)
                if not (self.root / rel).exists():
                    made.append(await self._placeholder(store, rel, body))
            marker.write_text(WAITING if waiting else "placeholders were created once\n")
        return made

    async def _placeholder(self, store, rel: str, body: str | None) -> str:
        target = self.root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        body = self.cfg.substitute(body or (CONFIG_DIR / "notebook_seed" / rel).read_text())
        target.write_text(body)
        await notebook_index.upsert(store, rel, "placeholder, not written yet", len(body), body)
        return rel

    async def reconcile(self, store) -> dict[str, int]:
        """The files and the index agree at startup. A
        text file the index does not know (restored from a backup, written outside the
        app) is indexed with a stand-in summary; a file whose text changed outside the
        app (its hash, notebook_index.content_hash) is re-indexed with its summary; an
        entry whose file is gone is dropped. An entry indexed before the index kept a
        hash is re-indexed when its size changed, else only gets its hash and words
        (notebook_index.refresh), so its last touch stays. tools/ is generated and
        skipped."""
        return await self._reconcile_one(store)

    async def _reconcile_one(self, store) -> dict[str, int]:
        rows = {r["path"]: r for r in await notebook_index.list(store)}
        added = changed = removed = 0
        if not self.root.is_dir():
            return {"added": 0, "changed": 0, "removed": 0}
        for f in sorted(self.root.rglob("*")):
            if not f.is_file() or any(part.startswith(".") for part in
                                      f.relative_to(self.root).parts):
                continue
            rel = f.relative_to(self.root).as_posix()
            if self.owner(rel) == "generated":
                continue
            try:
                body = f.read_text()
            except (UnicodeDecodeError, OSError):
                continue
            if rel not in rows:
                await notebook_index.upsert(store, rel, "found on disk, no summary yet",
                                             len(body), body)
                added += 1
            elif (had := rows[rel]["content"]) != notebook_index.content_hash(body):
                if had or rows[rel]["bytes"] != len(body):
                    await notebook_index.upsert(store, rel, rows[rel]["summary"], len(body),
                                                 body)
                    changed += 1
                else:
                    await notebook_index.refresh(store, rel, body)
        for rel in rows:
            if not (self.root / rel).is_file():
                await notebook_index.delete(store, rel)
                removed += 1
        return {"added": added, "changed": changed, "removed": removed}

    def _owned_by_user(self, path: str) -> bool:
        return self.owner(path) is not None

    def identity(self) -> str | None:
        """identity.md with its name and the user's filled in as they are now."""
        p = self.root / "identity.md"
        return self.cfg.substitute(p.read_text()) if p.exists() else None

    def _resolve(self, path: str, folder: str | None = None) -> Path:
        """Confine to the notebook root, symlinks included, and to `folder` when the
        conversation is limited to one. ToolRefused, the tool's answer, when not."""
        p = (self.root / path).resolve()
        if not p.is_relative_to(self.root.resolve()):
            raise ToolRefused(f"{path} is outside your notebook.")
        # the app's own files (.index.db, .versions, .trash: the tools over what the
        # notebook keeps read those) are not notes
        if any(part.startswith(".") for part in p.relative_to(self.root.resolve()).parts):
            raise ToolRefused(f"{path} is not in your notebook: notebook__list shows your "
                              f"notes.")
        if folder and not p.is_relative_to((self.root / folder).resolve()):
            raise ToolRefused(f"{path} is outside your folder {folder}.")
        return p

    def _place(self, path: str, folder: str | None) -> tuple[Path, str]:
        """`_resolve`, and the path relative to the notebook as the index keeps it."""
        p = self._resolve(path, folder)
        return p, p.relative_to(self.root.resolve()).as_posix()

    @tool(read_only=False, destructive=True)
    async def write(
        self,
        ctx: ToolContext,
        path: Annotated[str, "A relative path, such as people/noor.md. Missing folders are "
                             "created."],
        content: Annotated[str, "The text: the whole note (replace) or the text to add "
                                "(append)."],
        summary: Annotated[str, "One line for your index."],
        mode: Annotated[Literal["replace", "append"] | None,
                        "replace or append. Left out, the note must be new."] = None,
        felt: Annotated[str, FELT] = "",
    ) -> ToolResult:
        """Write one note. `replace` creates the note or replaces all its text. `append`
        adds text to its end, starting on a new line. Without a mode it only makes a new note, and a note that
        exists is refused. To change some lines, use notebook__edit. Write what
        {{username}} asks you to remember, their preferences and corrections, your plans,
        your diary. Do not copy chat messages: keep references. Answer first, then write,
        and do not end your reply with only a line that you wrote it. You cannot write
        {{username}}'s notes. Head lines right under the first line steer a note:
        `keys: ram, laptop` loads it when one comes up, `load: always`, `class:
        public, informal, nsfw or sensitive`. Returns: how many lines the note has now,
        how many it had before when it was there already, and its lines with their
        anchors for notebook__edit (an append: the added part)."""
        try:
            p, path = self._place(path, await folder_of(ctx))
        except ToolRefused as e:
            return ToolResult(content=str(e), is_error=True)
        if self.owner(path) == "generated":
            return ToolResult(content="tools/ is not part of your notebook.", is_error=True)
        if self._owned_by_user(path):
            return ToolResult(content=self.cfg.substitute(
                f"{path} is {{{{username}}}}'s, not yours to change. You can read it. "
                f"Write your own version somewhere else if you want one."), is_error=True)
        old = p.read_text() if p.is_file() else None
        if old is not None and mode is None:
            return ToolResult(content=(
                f"{path} exists ({_lines(old)}). Nothing was saved: mode=\"append\" adds "
                f"content to its end, mode=\"replace\" replaces all its text."), is_error=True)
        if old is not None and mode == "replace" and (why := _out_of_view(ctx, path)):
            return ToolResult(content=why, is_error=True)
        p.parent.mkdir(parents=True, exist_ok=True)
        first = 0                                   # an append: the number of its first line
        if mode == "append" and old is not None:
            # the added text starts a line of its own: on a note an earlier write or edit
            # left ending mid-line it was glued onto the last line (bug 91)
            kept = old + ("\n" if old and not old.endswith("\n")
                          and not content.startswith("\n") else "")
            first = len(lines_of(stamped(kept, self.cfg))[0]) + 1
            body = stamped(kept + content, self.cfg)
        else:
            body = stamped(content, self.cfg)
        keep_version(self.root, p, path)
        p.write_text(body)
        await notebook_index.upsert(ctx.store, path, summary, len(body), body)
        now = p.read_text()                         # what the file holds now, read back
        n = _lines(now)
        did = "added to its end" if mode == "append" else "all its text replaced"
        said = (f"Saved {path}, a new note of {n}." if old is None
                else f"Saved {path}, {did}. {n} now, was {len(lines_of(old)[0])}.")
        said += self._shrunk(path, old, now)
        said += await self._felt(ctx, path, old, now, felt)
        said += await self._quote_check(ctx, content)
        # its anchors, so an edit right after needs no read: half the failed edits were on
        # a note the same conversation had just written
        lines = lines_of(now)[0]
        if first:
            shown = numbered(lines, first, len(lines))
            head = "The added part, with its anchors"
        else:
            shown, head = _anchored(lines, path), "The note, with its anchors"
        return ToolResult(content=f"{said} {head}:\n\n" + "\n".join(shown),
                          display={"path": path, "bytes": len(body), "mode": mode})

    @tool()
    async def read(
        self,
        ctx: ToolContext,
        path: Annotated[str, "The path, from your index or notebook__list."],
        from_line: Annotated[int, "Start at this line, for the next part."] = 1,
        to_line: Annotated[int | None, "Stop after this line. Default: the end."] = None,
    ) -> ToolResult:
        """Read one note. Each line comes as `<n>:<hash>| <text>`. `n:hash` is the anchor
        for notebook__edit. Line 1, Last changed, comes plain: the app keeps it. A long
        note comes in parts. Every read ends with the whole note's size in tokens as a
        skill load counts it: to_line=1 measures a note. You can read {{username}}'s
        notes too."""
        try:
            p, path = self._place(path, await folder_of(ctx))
        except ToolRefused as e:
            return ToolResult(content=str(e), is_error=True)
        if self.owner(path) == "generated":
            return ToolResult(content="Skill guides are not notes in your notebook. "
                                      "skills__read_guide(name=\"<skill>\") shows a skill's "
                                      "guide.", is_error=True)
        if p.is_dir():
            return _folder(path)
        if not p.exists():
            return ToolResult(content=f"{path} does not exist.{_near_names(p, path)} "
                                      f"notebook__list shows your notes. notebook__search "
                                      f"finds one by its words.", is_error=True)
        text = p.read_text(newline="")       # reading leaves the index's order alone
        head = ""
        if self._owned_by_user(path):
            text = self.cfg.substitute(text)  # a seeded note names it as it is now
            head = self.cfg.substitute(f"({path} is {{{{username}}}}'s. You can read it, "
                                       f"not change it.)\n\n")
        elif _is_placeholder(text):
            head = f"({path} is yours and still a placeholder. Fill it in whenever you want.)\n\n"
        head += note_feelings.line(await note_feelings.of_note(ctx.store, text))
        lines = lines_of(text)[0]
        first = max(1, from_line)
        from ..backends import tokens
        # its size as a skill load counts it (skills/meta.py `cost`: the text, without the
        # anchors a read adds), on every read, so one line measures a note (24 Nov: a
        # reader with no shell measured notes by reads that failed)
        size = f"about {tokens.estimate(text, 'tool'):,} tokens as loaded"
        if lines and first > len(lines):
            return ToolResult(content=f"{path} has {len(lines)} lines, {size}.", is_error=True)
        if to_line is not None and to_line < first:
            return ToolResult(content=f"to_line ({to_line}) is above from_line ({first}).",
                              is_error=True)
        end = len(lines) if to_line is None else min(len(lines), to_line)
        body = "\n".join(numbered(lines, first, end))
        cut, shown, total = body, 0, 0
        if ctx.max_output_tokens:
            # room for its head (the feelings line can run long) and the line after a
            # cut, so the result backstop never cuts it again in its middle
            after = (f"\n\n[lines {first} to {len(lines)} of {len(lines)}; the whole note: "
                     f"{size}. Next part: notebook__read(path=\"{path}\", "
                     f"from_line={len(lines)}, to_line={end})]")
            room = tokens.estimate(head, "tool") + tokens.estimate(after, "tool") + 2
            cut, shown, total = tokens.cut_to(body, max(500, int(ctx.max_output_tokens) - room))
        if shown < total:
            last = first + cut.count("\n")
            rest = f", to_line={end}" if end < len(lines) else ""
            body = (cut + f"\n\n[lines {first} to {last} of {len(lines)}; the whole note: "
                    f"{size}. Next part: notebook__read(path=\"{path}\", "
                    f"from_line={last + 1}{rest})]")
        elif lines and (first > 1 or end < len(lines)):
            body += f"\n\n[lines {first} to {end} of {len(lines)}; the whole note: {size}]"
        elif lines:
            body += f"\n\n[the whole note: {len(lines)} lines, {size}]"
        if not lines:
            body = "(empty)"
        content = head + body
        from ..turns import context
        context.seen(ctx.conversation_id, path)     # in view again: it may be changed
        # every line shown: [your memory] leaves the note out while this result is in
        # view (skills/recall.py whole_reads)
        whole = first == 1 and end == len(lines) and shown >= total
        return ToolResult(content=content, display={"path": path, "bytes": len(text),
                                                    "owner": self.owner(path),
                                                    "class": class_line(text),
                                                    "whole": whole})

    @tool(read_only=False, destructive=False)
    async def export(
        self,
        ctx: ToolContext,
        path: Annotated[str | list[str], f"A note's path, or a list of up to {EXPORT_MAX}."],
    ) -> ToolResult:
        """Copy notes into your shellbox byte for byte as the app holds them, to work on
        them there with a command (count, grep, compare a copy with its note): each lands
        at ~/notebook-export/<its path>, over what an earlier export left there. Only the
        notes you name go, and a change to a copy stays in the box. Returns: each note's
        lines, bytes and the sha256 the app computed of them, and where it landed."""
        from .. import box_files, shellbox
        from ..errors import agent_not_set_up, agent_unreachable
        refs = [str(x).strip() for x in (path if isinstance(path, list) else [path])
                if str(x or "").strip()]
        if not refs:
            return ToolResult(content="path is a note's path, or a list of them.",
                              is_error=True)
        if len(refs) > EXPORT_MAX:
            return ToolResult(content=f"That is {len(refs)} notes; export at most "
                                      f"{EXPORT_MAX} at once.", is_error=True)
        if not shellbox.url(self.cfg):
            return ToolResult(content=agent_not_set_up("the shellbox"), is_error=True)
        folder = await folder_of(ctx)
        lines, got = [], []
        for ref in refs:
            try:
                p, rel = self._place(ref, folder)
            except ToolRefused as e:
                lines.append(str(e))
                continue
            if self.owner(rel) == "generated":
                lines.append(f"{rel} is a skill guide, not a note.")
                continue
            if p.is_dir():
                lines.append(f"{rel} is a folder. notebook__list(folder=\"{rel}\") shows its "
                             f"notes.")
                continue
            if not p.is_file():
                lines.append(f"{rel} does not exist.{_near_names(p, rel)}")
                continue
            data = p.read_bytes()
            if self._owned_by_user(rel):        # as notebook__read gives it
                data = self.cfg.substitute(data.decode(errors="replace")).encode()
            try:
                await box_files.put(self.cfg, data, f"{EXPORT}/{rel}")
            except httpx.HTTPError:
                return ToolResult(content="\n".join(lines + [agent_unreachable(
                    "the shellbox", shellbox.url(self.cfg))]), is_error=True,
                    display={"paths": got})
            except RuntimeError as e:
                lines.append(f"{rel} did not reach your box: {e}")
                continue
            got.append(rel)
            lines.append(f"{rel}: {_lines(data.decode(errors='replace'))}, {len(data):,} "
                         f"bytes, sha256 {hashlib.sha256(data).hexdigest()}, in your box at "
                         f"~/{EXPORT}/{rel}")
        return ToolResult(content="\n".join(lines), is_error=not got, display={"paths": got})

    @tool(read_only=False, destructive=True)
    async def edit(
        self,
        ctx: ToolContext,
        path: Annotated[str, "The path of an existing note."],
        edits: Annotated[list[Edit], "The changes: replace, insert or delete, each with "
                                     "anchors, or append at the bottom. Empty, with a "
                                     "summary, to change only the index line."],
        summary: Annotated[str, "A new index line. Leave it empty to keep the old "
                                "one."] = "",
        felt: Annotated[str, FELT] = "",
    ) -> ToolResult:
        """Change lines of one note by their anchors from notebook__read. Read the note
        first. All edits in one call refer to the note as you read it. If an anchor does
        not match, nothing changes and you get the current lines."""
        try:
            p, path = self._place(path, await folder_of(ctx))
        except ToolRefused as e:
            return ToolResult(content=str(e), is_error=True)
        if self.owner(path) == "generated":
            return ToolResult(content="tools/ is not part of your notebook.", is_error=True)
        if self._owned_by_user(path):
            return ToolResult(content=self.cfg.substitute(
                f"{path} is {{{{username}}}}'s, not yours to change. You can read it. "
                f"Write your own version somewhere else if you want one."), is_error=True)
        if p.is_dir():
            return _folder(path)
        if not p.exists():
            return ToolResult(content=f"{path} does not exist. notebook__write makes a new "
                                      f"note.", is_error=True)
        if isinstance(edits, str):
            try:                        # the list sent as its JSON text
                edits = json.loads(edits)
            except ValueError:
                pass
        if edits == []:
            if not summary.strip():
                return ToolResult(content=f"Nothing changed in {path}. `edits` needs at least "
                                          f"one edit, or give `summary` alone to change only "
                                          f"its index line.", is_error=True)
            # the index line alone: the note's text stays as it is (bug 117)
            text = p.read_text(newline="")
            await notebook_index.upsert(ctx.store, path, summary, len(text), text)
            return ToolResult(content=f"Saved the summary of {path}. Its text is unchanged.",
                              display={"path": path, "bytes": len(text), "changes": 0})
        adds_only =isinstance(edits, list) and bool(edits) and all(
            isinstance(e, dict) and e.get("op") == "append" for e in edits)
        if not adds_only and (why := _out_of_view(ctx, path)):
            return ToolResult(content=why, is_error=True)
        text = p.read_text(newline="")
        lines, newline, trailing = lines_of(text)
        has_stamp = bool(lines) and is_stamp(lines[0])
        moved: list[str] = []
        try:
            edits = [{**e, "text": _joined(e["text"])}
                     if isinstance(e, dict) and e.get("text") else e for e in named(edits)]
            planned = plan(edits, lines, has_stamp, _texts_before(self.root, path), moved)
        except EditRefused as e:
            return ToolResult(content=f"Nothing changed in {path}. {e}", is_error=True)
        new, regions = apply(lines, planned)
        if has_stamp:
            new[0] = stamp_line(self.cfg)
        else:
            new.insert(0, stamp_line(self.cfg))
            regions = [(a + 1, b + 1) for a, b in regions]
        body = newline.join(new) + (newline if new and (trailing or not lines) else "")
        keep_version(self.root, p, path)
        p.write_text(body, newline="")
        if not summary:
            summary = await notebook_index.summary(ctx.store, path) or ""
        await notebook_index.upsert(ctx.store, path, summary, len(body), body)
        n = len(planned)
        shown = "\n...\n".join("\n".join(numbered(new, a, b)) or "(the note is empty now)"
                                for a, b in regions)
        followed = (f" Anchors read before an earlier save were followed to their lines: "
                    f"{', '.join(moved)}." if moved else "")
        followed += await self._felt(ctx, path, text, body, felt)
        followed += await self._quote_check(ctx, "\n".join(
            e["text"] for e in edits if isinstance(e, dict) and isinstance(e.get("text"), str)))
        said = (f"Saved {path}. {n} {'change' if n == 1 else 'changes'}, {len(new)} lines "
                f"now.{followed} The changed part, with its new anchors:\n\n")
        if ctx.max_output_tokens:
            shown = _shown_to(shown, said, path, len(new), int(ctx.max_output_tokens))
        return ToolResult(content=said + shown,
                          display={"path": path, "bytes": len(body), "changes": n})

    def _shrunk(self, path: str, old: str | None, now: str) -> str:
        """The sentence on how many lines a write dropped and the version that brings them
        back, when it left a note of SHRUNK lines or more with less than half of them; else
        "". A 356-line review became 12 lines and was found only when every anchor refused
        (bug 94)."""
        before, after = len(lines_of(old)[0]) if old else 0, len(lines_of(now)[0])
        if before < SHRUNK or after * 2 >= before:
            return ""
        every = history(self.root.resolve(), path, agent=True)
        kept = every[-2]["id"] if len(every) > 1 else None
        back = (f" notebook__restore_version(path=\"{path}\", version={kept}) brings back "
                f"the text it had." if kept else "")
        return f" That dropped {before - after} of its {before} lines.{back}"

    async def _felt(self, ctx: ToolContext, path: str, old: str | None, new: str,
                    felt: str) -> str:
        """`felt` kept with the sections of `new` this save made or changed
        (note_feelings.keep); what the answer says of it, "" without one. One over
        FELT_MAX characters is not kept and the save stands: a feeling never costs the
        text it came with (bug 106)."""
        if not felt.strip():
            return ""
        if len(felt.strip()) > note_feelings.FELT_MAX:
            return (f" The feeling was not kept: felt is a word or a few, at most "
                    f"{note_feelings.FELT_MAX} characters, and it had {len(felt.strip())}.")
        if await folder_of(ctx):
            return " A sub-agent's feeling is not kept."
        n = await note_feelings.keep(ctx.store, path, old, new, felt, ctx.conversation_id)
        if not n:
            return " No section changed, so the feeling was not kept."
        return f" What you felt is kept with {n} {'section' if n == 1 else 'sections'}."

    async def _quote_check(self, ctx: ToolContext, text: str) -> str:
        """What the answer says of the quotes in `text` (skills/quotes.py), "" for none:
        a quote given with its source that the source does not bear out, and words it
        gives the user that the agent wrote itself; a note says "he" or "she" of the
        user, and a sub-agent's words are not the agent's, so a sub-agent's note gets
        the first only."""
        if not text.strip():
            return ""
        user, tz, sub = self.cfg.user, zone(self.cfg), await folder_of(ctx)

        def fn(c) -> list[str]:
            out = quotes.sourced(c, text, self.cfg, ctx.conversation_id, tz)
            if not sub:
                out += [quotes.line(c, m, user, tz, "in this note")
                        for m in quotes.misquotes(c, text, user, you=False, they=True,
                                                  own=quotes.own_pronoun(self.cfg))]
            return out
        return "".join(f" Quote check: {x}" for x in await ctx.store.read(fn))

    @tool()
    async def search(
        self,
        ctx: ToolContext,
        query: Annotated[str, 'The words to search for. A note matches when it holds '
                              'any of them; "quoted words" match as a phrase.'],
        limit: Annotated[int, "The most notes."] = 10,
        part: Annotated[int | None, "Which part of a long result, from 1. The `later:` "
                                    "line names the next."] = None,
    ) -> ToolResult:
        """Search your notes by word over paths, summaries and text: a note matches when
        it holds any word of the query, the notes with the most and rarest of them first;
        "quoted words" match only as that phrase. With Recall by meaning on, the notes
        whose sections mean what the query asks come too, merged with the word matches.
        Search before you write a fact. Search when {{username}} asks what you
        know. Returns: per note its path, day, summary and keys, then per section that
        matches its heading and its matching line with the lines around it, numbered
        as notebook__read numbers them (`12:` the match, `11-` around it), so you read
        from there or not at all; a note found by meaning alone, its closest section's
        heading and first lines."""
        from . import note_vectors
        folder = await folder_of(ctx)
        index = await note_vectors.index(self.cfg, ctx.store)
        if folder or index is not None:
            hits = [h for h in await notebook_index.search(ctx.store, query, limit * 4)
                    if not folder or _inside(h["path"], folder)]
        else:
            hits = await notebook_index.search(ctx.store, query, limit)
        if index is not None:
            hits = await self._fused(ctx, index, query, folder, hits, limit)
        hits = hits[:limit]
        display = {"hits": len(hits)}
        if hits:                                 # who may see these notes (Bastet)
            from ..guard.facts import strictest
            files = [self.root / h["path"] for h in hits]
            display["class"] = strictest(class_line(f.read_text()) if f.is_file()
                                         else UNCLASSED for f in files)
        if hits:
            tz = zone(self.cfg)
            content = "\n\n".join(
                f"{h['path']} ({_day(h['touched_at'], tz)}) - {one_line(h['summary'])}"
                f"{self.tag(h['path'])}{self._heads(h['path'])}"
                + "".join(f"\n{x}" for x in (self._found(h["path"], h["terms"])
                                             or self._closest(h["path"], h.get("section"))))
                for h in hits)
            content, display["part"], display["parts"] = parts.read(
                content, part, ctx,
                call=f"notebook__search(query={json.dumps(query)}, limit={limit}",
                cap=parts.WHOLE)
        else:
            content = f"No note contains {query!r}."
        return ToolResult(content=content, display=display)

    @tool()
    async def list(
        self,
        ctx: ToolContext,
        folder: Annotated[str | None, "Only notes under this folder, such as "
                                      "people."] = None,
        part: Annotated[int | None, "Which part of a long list, from 1. The `later:` line "
                                    "names the next."] = None,
    ) -> ToolResult:
        """List your notes, each with the day it last changed, its summary and its head
        lines ([keys: ...], [class], or [no keys]), all or one folder. A note without a
        tag is yours. A long list comes in parts."""
        limit = await folder_of(ctx)
        if limit:
            if folder:
                try:
                    self._resolve(folder, limit)
                except ToolRefused as e:
                    return ToolResult(content=str(e), is_error=True)
            else:
                folder = limit
        rows = await notebook_index.list(ctx.store, folder)
        tz = zone(self.cfg)
        lines = [f"{r['path']} ({_day(r['touched_at'], tz)}) - {r['summary']}"
                 f"{self.tag(r['path'])}{self._heads(r['path'])}" for r in rows]
        if not lines:
            if limit or folder:
                return ToolResult(content=f"{folder} is empty. Write whatever you want in it.")
            return ToolResult(content="Your notebook is empty. Write whatever you want in it.")
        text, k, n = parts.read("\n".join(lines), part, ctx, call="notebook__list(" + (
            f"folder={json.dumps(folder)}" if folder else ""), cap=parts.WHOLE)
        return ToolResult(content=text, display={"count": len(lines), "part": k, "parts": n})

    @tool(read_only=False, destructive=True)
    async def delete(
        self,
        ctx: ToolContext,
        path: Annotated[str, "The path of the note."],
    ) -> ToolResult:
        """Delete one of your notes: it moves to the trash, and notebook__restore brings it
        back. {{username}}'s notes cannot be deleted."""
        try:
            p, path = self._place(path, await folder_of(ctx))
        except ToolRefused as e:
            return ToolResult(content=str(e), is_error=True)
        if self.owner(path) == "generated":
            return ToolResult(content="tools/ is not part of your notebook.", is_error=True)
        if self._owned_by_user(path):
            return ToolResult(content=self.cfg.substitute(
                f"{path} is {{{{username}}}}'s. It stays."), is_error=True)
        if p.is_dir():
            return _folder(path)
        if not p.exists():
            return ToolResult(content=f"{path} does not exist. notebook__list shows your "
                                      f"notes.", is_error=True)
        tid = trash(self.root, p, path, "agent")
        await notebook_index.delete(ctx.store, path)
        return ToolResult(content=f"Moved {path} to the trash as {tid}: "
                                  f"notebook__restore(id=\"{tid}\") brings it back.",
                          display={"path": path})

    @tool(read_only=False, destructive=True)
    async def move(
        self,
        ctx: ToolContext,
        src: Annotated[str, "The note or folder to move."],
        dst: Annotated[str, "The full new path. Missing folders are created."],
    ) -> ToolResult:
        """Change the path of a note or a folder. Your index follows. {{username}}'s notes
        do not move."""
        folder = await folder_of(ctx)
        try:
            (a, src), (b, dst) = self._place(src, folder), self._place(dst, folder)
        except ToolRefused as e:
            return ToolResult(content=str(e), is_error=True)
        for rel in (src, dst):
            if rel == "tools" or rel.startswith("tools/"):
                return ToolResult(content="tools/ is not part of your notebook.",
                                  is_error=True)
        users = [p for p in sorted(self.protected | self.marked) if _inside(p, src)]
        if users:
            return ToolResult(content=self.cfg.substitute(
                f"{users[0]} is {{{{username}}}}'s. It stays where it is."), is_error=True)
        if a == self.root.resolve() or (folder and a == (self.root / folder).resolve()):
            return ToolResult(content="That is the whole folder you work in. Move what is "
                                      "inside it instead.", is_error=True)
        if not a.exists():
            return ToolResult(content=f"{src} does not exist. notebook__list shows your "
                                      f"notes.", is_error=True)
        if b.exists():
            return ToolResult(content=f"{dst} already exists. Pick another path, or move "
                                      f"that one away first.", is_error=True)
        if a.is_dir() and b.is_relative_to(a):
            return ToolResult(content="A folder cannot move into itself.", is_error=True)
        move_note(self.root, a, b, src, dst)
        n = await notebook_index.move(ctx.store, src, dst)
        return ToolResult(content=f"Moved {src} to {dst} ({n} index "
                                  f"{'entry' if n == 1 else 'entries'} followed)",
                          display={"src": src, "dst": dst, "entries": n})

    @tool()
    async def list_versions(
        self,
        ctx: ToolContext,
        path: Annotated[str, "The note's path, also of a deleted note."],
        part: Annotated[int | None, "Which part of a long list, from 1. The `later:` line "
                                    "names the next."] = None,
    ) -> ToolResult:
        """List the earlier texts of one note, newest first: each change keeps the text the
        note had, also after the note is deleted. The texts from before {{username}}
        deleted the note or its folder are {{username}}'s and left out, until {{username}}
        restores it. Each as `version
        3, from Tue 10 Nov 14:02, 1,204 characters: "<the line that changed>"`;
        notebook__read_version reads one. A long list comes in parts. Example:
        notebook__list_versions(path="people/noor.md")."""
        try:
            p, path = self._place(path, await folder_of(ctx))
        except ToolRefused as e:
            return ToolResult(content=str(e), is_error=True)
        if p.is_dir():
            return _folder(path)
        root, tz = self.root.resolve(), zone(self.cfg)
        page = versions(root, path, agent=True, size=None)
        line = user_line(root, path)
        lines = [f"version {v['id']}, from {when(v['at'], tz)}, {v['size']:,} characters: "
                 f"\"{v['change']}\"" for v in page["versions"]]
        if lines:
            lines.insert(0, f"The earlier texts of {path}, newest first. notebook__read_"
                            f"version(path=\"{path}\", version=<n>) reads one:")
        elif not line:
            lines.append(f"The notebook keeps no earlier text of {path}.")
        after = []
        if line:
            after.append(self.cfg.substitute(
                f"{{{{username}}}} deleted {path} on {when(str(_kept_at(line)), tz)}, so its "
                f"texts from before then are {{{{username}}}}'s."))
        gone = [e for e in trashed(root) if _inside(path, e["path"])]
        if (now := page["current"]) is not None:
            after.append(f"Its text now is version {now['id']}, from "
                         f"{when(now['at'], tz)}: notebook__read shows it.")
        elif gone and gone[0]["by"] == "agent" and not p.exists():
            after.append(f"{path} itself is in the trash: {_read_deleted(gone[0])} "
                         f"reads the text it had when it was deleted.")
        display = {"path": path, "count": len(page["versions"])}
        if not lines:
            return ToolResult(content="\n".join(after), display=display)
        text, display["part"], display["parts"] = parts.read(
            "\n".join(lines), part, ctx, call=f"notebook__list_versions(path={json.dumps(path)}",
            after=after, cap=parts.WHOLE)
        return ToolResult(content=text, display=display)

    @tool()
    async def read_version(
        self,
        ctx: ToolContext,
        path: Annotated[str, "The note's path."],
        version: Annotated[int, "The version's number, from notebook__list_versions."],
        from_line: Annotated[int, "Start at this line, for the next part."] = 1,
    ) -> ToolResult:
        """Read one earlier text of a note that notebook__list_versions lists, as it was
        then, in plain lines without anchors: it is not the note as it is now.
        notebook__write saves it as a note again. Example:
        notebook__read_version(path="people/noor.md", version=3)."""
        try:
            p, path = self._place(path, await folder_of(ctx))
        except ToolRefused as e:
            return ToolResult(content=str(e), is_error=True)
        every = history(self.root.resolve(), path, agent=True)
        found = next((v for v in every if v["id"] == version), None)
        if found is None:
            return ToolResult(content=f"{path} has no version {version}: notebook__list_"
                                      f"versions(path=\"{path}\") lists its versions.",
                              is_error=True)
        if p.is_file() and found is every[-1]:
            return ToolResult(content=f"Version {version} is the text {path} has now: "
                                      f"notebook__read shows it.", is_error=True)
        text = found["text"]
        if self._owned_by_user(path):
            text = self.cfg.substitute(text)  # a seeded note names it as it is now
        head = (f"[version {version} of {path}, the note's text from "
                f"{when(found['at'], zone(self.cfg))}: an earlier text, not the note now]")
        return _earlier(head, text, from_line, ctx,
                        f"notebook__read_version(path=\"{path}\", version={version}",
                        {"path": path, "version": version, "class": class_line(text)})

    @tool(read_only=False, destructive=True)
    async def restore_version(
        self,
        ctx: ToolContext,
        path: Annotated[str, "The note's path."],
        version: Annotated[int, "The version's number, from notebook__list_versions."],
    ) -> ToolResult:
        """Put one of your notes back as one of its earlier texts, in one call: its text now
        is kept as a version first, so this is undone the same way. Its index line stays.
        Example: notebook__restore_version(path="people/noor.md", version=3)."""
        try:
            p, path = self._place(path, await folder_of(ctx))
        except ToolRefused as e:
            return ToolResult(content=str(e), is_error=True)
        if self.owner(path) == "generated":
            return ToolResult(content="tools/ is not part of your notebook.", is_error=True)
        if self._owned_by_user(path):
            return ToolResult(content=self.cfg.substitute(
                f"{path} is {{{{username}}}}'s, not yours to change."), is_error=True)
        if p.is_dir():
            return _folder(path)
        every = history(self.root.resolve(), path, agent=True)
        found = next((v for v in every if v["id"] == version), None)
        if found is None:
            return ToolResult(content=f"{path} has no version {version}: notebook__list_"
                                      f"versions(path=\"{path}\") lists its versions.",
                              is_error=True)
        old = p.read_text() if p.is_file() else None
        if old is not None and found is every[-1]:
            return ToolResult(content=f"Version {version} is the text {path} has now.",
                              is_error=True)
        p.parent.mkdir(parents=True, exist_ok=True)
        body = stamped(found["text"], self.cfg)
        keep_version(self.root, p, path)
        p.write_text(body)
        summary = await notebook_index.summary(ctx.store, path) or NO_SUMMARY
        await notebook_index.upsert(ctx.store, path, summary, len(body), body)
        n = _lines(p.read_text())
        was = f", was {len(lines_of(old)[0])}" if old is not None else ""
        return ToolResult(content=f"Restored {path} to version {version}: {n} now{was}. "
                                  f"notebook__read shows it.",
                          display={"path": path, "version": version, "bytes": len(body)})

    @tool()
    async def list_deleted(
        self,
        ctx: ToolContext,
        folder: Annotated[str | None, "Only what was deleted under this folder, such as "
                                      "people."] = None,
    ) -> ToolResult:
        """List what the trash holds, newest first: each deleted note or folder with its
        id, the path it was at, who deleted it and when, as `2026-11-10_140210_123456:
        people/noor.md, deleted by you Tue 10 Nov 14:02`. notebook__read_deleted reads a
        note you deleted and notebook__restore brings it back; what {{username}} deleted is
        {{username}}'s. Example: notebook__list_deleted(folder="people")."""
        limit = await folder_of(ctx)
        try:
            where = self._place(folder, limit)[1] if folder else limit
        except ToolRefused as e:
            return ToolResult(content=str(e), is_error=True)
        tz, user = zone(self.cfg), self.cfg.substitute("{{username}}")
        rows = [e for e in trashed(self.root.resolve())
                if not where or _inside(e["path"], where)]
        if not rows:
            return ToolResult(content=f"The trash holds nothing from {where}." if where
                              else "The trash is empty.")
        lines = [f"{e['id']}: {e['path']}{' (a folder)' if e['kind'] == 'dir' else ''}, "
                 f"deleted by {'you' if e['by'] == 'agent' else user} {when(e['at'], tz)}"
                 for e in rows]
        return ToolResult(content="\n".join(lines), display={"count": len(lines)})

    @tool()
    async def read_deleted(
        self,
        ctx: ToolContext,
        id: Annotated[str, "Its id, from notebook__list_deleted."],
        from_line: Annotated[int, "Start at this line, for the next part."] = 1,
    ) -> ToolResult:
        """Read a note you deleted, in the trash, as it was when you deleted it, in plain
        lines without anchors, and leave it there; what {{username}} deleted is
        {{username}}'s. Example: notebook__read_deleted(id="2026-11-10_140210_123456")."""
        try:
            entry = await self._deleted(ctx, id)
        except ToolRefused as e:
            return ToolResult(content=str(e), is_error=True)
        path = entry["path"]
        if entry["by"] != "agent":
            held = ("its text is {{username}}'s and stays" if entry["kind"] == "file"
                    else "the notes in it are {{username}}'s and stay")
            return ToolResult(content=self.cfg.substitute(
                f"{{{{username}}}} deleted {path}, so {held} in the trash."), is_error=True)
        # its own delete takes one note, never a folder
        text = (self.root.resolve() / ".trash" / id / path).read_text(errors="replace")
        if self._owned_by_user(path):
            text = self.cfg.substitute(text)
        head = (f"[{path} as it was when you deleted it, {when(entry['at'], zone(self.cfg))}: "
                f"a text in the trash, not a note in your notebook now]")
        return _earlier(head, text, from_line, ctx, _read_deleted(entry)[:-1],
                        {"path": path, "class": class_line(text)})

    @tool(read_only=False, destructive=False)
    async def restore(
        self,
        ctx: ToolContext,
        id: Annotated[str, "Its id, from notebook__list_deleted."],
    ) -> ToolResult:
        """Bring a note you deleted back from the trash to its path, into your index
        again. What {{username}} deleted, and {{username}}'s notes, stay in the trash for
        {{username}}. Example: notebook__restore(id="2026-11-10_140210_123456")."""
        try:
            entry = await self._deleted(ctx, id)
        except ToolRefused as e:
            return ToolResult(content=str(e), is_error=True)
        path = entry["path"]
        if entry["by"] != "agent" or self._owned_by_user(path):
            why = (f"{{{{username}}}} deleted {path}" if entry["by"] != "agent"
                   else f"{path} is {{{{username}}}}'s")
            return ToolResult(content=self.cfg.substitute(
                f"{why}, so it stays in the trash for {{{{username}}}} to bring back."),
                is_error=True)
        try:
            await untrash(ctx.store, self.root.resolve(), id, "agent")
        except FileExistsError:
            return ToolResult(content=f"A note is at {path} now, so nothing changed: "
                                      f"{_read_deleted(entry)} shows the deleted text, and "
                                      f"notebook__write saves it under another path.",
                              is_error=True)
        p = self.root / path                        # what came back, read back
        if not p.is_file():
            return ToolResult(content=f"{path} was taken out of the trash, and no note is "
                                      f"there now.", is_error=True)
        listed = await notebook_index.summary(ctx.store, path) is not None
        return ToolResult(content=f"Restored {path} from the trash: {_lines(p.read_text())}, "
                                  + ("back in your index." if listed else "not in your index."),
                          display={"path": path})

    async def _deleted(self, ctx: ToolContext, tid: str) -> dict:
        """The trash's entry `tid` (trashed); ToolRefused, the tool's answer, when there is
        none or it lies outside the conversation's folder."""
        entry = next((e for e in trashed(self.root.resolve()) if e["id"] == tid), None)
        if entry is None:
            raise ToolRefused(f"The trash has no {tid}: notebook__list_deleted shows what "
                              f"it holds.")
        self._place(entry["path"], await folder_of(ctx))
        return entry

    async def _fused(self, ctx: ToolContext, index: dict, query: str, folder: str | None,
                     hits: list[dict], limit: int) -> list[dict]:
        """`hits`, the word search's, merged by reciprocal rank (kb/retrieve/fusion.py)
        with the notes whose closest section is at least `memory_meaning_floor` similar
        to the query (skills/note_vectors.py); the word hits alone when the query cannot
        be embedded now. A note found by meaning alone carries its closest section's
        heading."""
        from ..kb.embed import SemanticError
        from ..kb.retrieve.fusion import rrf
        from ..turns.loads import shares
        from . import note_vectors
        try:
            qv = await asyncio.to_thread(note_vectors.query, self.cfg, index, query, None)
        except SemanticError:
            return hits
        scored = await ctx.store.read(lambda c: note_vectors.scores(c, qv, folder))
        rows = {r["path"]: r for r in await notebook_index.list(ctx.store, folder)}
        floor = shares(self.cfg)["memory_meaning_floor"]
        best: dict[str, dict] = {}
        for (rel, _), got in scored.items():
            if rel in rows and got["score"] >= floor and \
                    (rel not in best or got["score"] > best[rel]["score"]):
                best[rel] = got
        near = sorted(best, key=lambda rel: -best[rel]["score"])[:limit * 4]
        known = {h["path"]: h for h in hits}
        return [known.get(str(rel)) or {"path": rel, "summary": rows[rel]["summary"],
                                        "touched_at": rows[rel]["touched_at"], "terms": [],
                                        "section": best[str(rel)]["heading"]}
                for rel, _ in rrf([list(known), near])]

    def _closest(self, rel: str, heading: str | None) -> list[str]:
        """A note found by meaning alone, as the search shows it: the heading of its
        closest section and its first lines, numbered as notebook__read numbers them."""
        p = self.root / rel
        if heading is None or not p.is_file():
            return []
        text = p.read_text(newline="")
        if self._owned_by_user(rel):
            text = self.cfg.substitute(text)
        lines = lines_of(text)[0]
        start = 2 if lines and is_stamp(lines[0]) else 1
        if heading:
            start = next((n + 1 for n in range(1, len(lines) + 1)
                          if (m := _HEADING.match(lines[n - 1])) and m[1] == heading), start)
        out = [f"  ## {heading} (by meaning)" if heading else "  (top of the note, by meaning)"]
        none = re.compile(r"(?!)")
        for k in range(start, len(lines) + 1):
            line = lines[k - 1]
            if len(out) > 2 * SEARCH_CONTEXT + 1 or _HEADING.match(line):
                break
            if line.strip() and (heading or not _HEAD_LINE.match(line)):
                out.append(f"  {k}- {_around(line, none)}")
        return out

    def _found(self, rel: str, terms: list[str]) -> list[str]:
        """The sections of a note where search terms stand, as the search shows them:
        heading, then the first matching line with up to SEARCH_CONTEXT lines of that
        section around it (blank ones left out), at most SEARCH_SECTIONS sections, then
        the headings of the others. The stamp and the head lines (up to the first blank
        line) are not searched: the head line of the note says them."""
        p = self.root / rel
        if not terms or not p.is_file():
            return []
        text = p.read_text(newline="")
        if self._owned_by_user(rel):
            text = self.cfg.substitute(text)
        lines = lines_of(text)[0]
        body = next((n + 1 for n, x in enumerate(lines, 1) if not x.strip()), 1)
        word = re.compile(r"(?<!\w)(?:" + "|".join(map(re.escape, terms)) + r")(?!\w)", re.I)
        # section start -> (heading, its first line, its first matching line)
        found: dict[int, tuple[str, int, int]] = {}
        start, heading = body, ""
        for n in range(body, len(lines) + 1):
            line = lines[n - 1]
            if m := _HEADING.match(line):
                start, heading = n, m[1]
            elif start not in found and word.search(line):
                found[start] = (heading, start + 1 if heading else body, n)
        out = []
        shown = list(found.values())
        for heading, first, n in shown[:SEARCH_SECTIONS]:
            out.append(f"  ## {heading}" if heading else "  (top of the note)")
            for k in range(max(first, n - SEARCH_CONTEXT), min(len(lines), n + SEARCH_CONTEXT) + 1):
                line = lines[k - 1]
                if k != n and (not line.strip() or _HEADING.match(line)):
                    continue
                out.append(f"  {k}{':' if k == n else '-'} {_around(line, word)}")
        rest = [h or "(top of the note)" for h, _, _ in shown[SEARCH_SECTIONS:]]
        if rest:
            out.append(f"  also in: {', '.join(rest)}")
        return out

    def _heads(self, rel: str) -> str:
        """` [keys: a, b] [class]` of one note, ` [no keys]` without keys."""
        head = note_head(self.root, rel) or ""
        keys, cls = keys_line(head), class_line(head)
        out = f" [keys: {', '.join(keys)}]" if keys else " [no keys]"
        return out + (f" [{cls}]" if cls != UNCLASSED else "")

    async def prompt_fragment(self, ctx: ToolContext) -> str | None:
        if identity := self.identity():
            return self.cfg.substitute(
                "identity.md, from your notebook ({{username}} wrote it, you read it):\n\n"
            ) + identity.strip()
        return None

    async def tail_part(self, ctx: ToolContext) -> str | None:
        """Its notebook's index, for the tail of a turn (turns/prompt.py tail_text): it
        changes as it writes, so it stays out of the system prompt."""
        return await build_index_fragment(ctx.store, self.cfg, self.tag,
                                          await folder_of(ctx), ctx.loaded_notes)


SEARCH_SECTIONS = 3     # sections of one note a search shows
SEARCH_CONTEXT = 1      # lines before and after a matching line (ripgrep -C)
SEARCH_WIDTH = 160      # characters of one shown line
_HEADING = re.compile(r"^## +(.+?)\s*$")
_HEAD_LINE = re.compile(r"^\s*(?:-{3,}|(?:load|keys|class|recall)\s*:.*)\s*$", re.I)


def _around(line: str, word) -> str:
    """One line as a search shows it: whole when short, else SEARCH_WIDTH characters
    around its first match, cut ends marked."""
    line = line.rstrip()
    if len(line) <= SEARCH_WIDTH:
        return line
    m = word.search(line)
    a = max(0, (m.start() if m else 0) - SEARCH_WIDTH // 3)
    b = a + SEARCH_WIDTH
    return ("..." if a else "") + line[a:b] + ("..." if b < len(line) else "")


def _day(at: str | None, tz) -> str:
    """"16 Oct": the day a stored time falls on in the app zone."""
    if not at:
        return "?"
    return f"{datetime.fromisoformat(at).astimezone(tz):%-d %b}"


async def folder_of(ctx: ToolContext) -> str | None:
    """The notebook folder this conversation is limited to (a sub-agent's), or None
    for the whole notebook."""
    def fn(c):
        r = c.execute("SELECT notebook_folder FROM conversations WHERE id=?",
                      (ctx.conversation_id,)).fetchone()
        return r["notebook_folder"] if r else None
    return await ctx.store.read(fn)


def _joined(text) -> str:
    """An edit's `text` as one string: a list of lines, as it sometimes sends it, is
    joined."""
    return "\n".join(map(str, text)) if isinstance(text, list) else text


def _near_names(p: Path, path: str) -> str:
    """For a note that does not exist: up to 5 notes in its folder whose names share its
    first word or its month, as " radar/ has: radar/a.md, radar/b.md."."""
    folder = p.parent
    if not folder.is_dir():
        return ""
    date = re.search(r"\d{4}-\d{2}", p.stem)
    start = re.split(r"[-_. ]", p.stem)[0]
    names = sorted((f.name for f in folder.iterdir() if f.is_file()
                    and not f.name.startswith(".")
                    and ((start and f.name.startswith(start))
                         or (date and date[0] in f.name))), reverse=True)[:5]
    if not names:
        return ""
    where = path.rsplit("/", 1)[0] + "/" if "/" in path else ""
    return f" {where or 'Your notebook'} has: {', '.join(where + n for n in names)}."


EARLIER = 10        # a note's earlier texts an edit's stale anchor is looked for in


def _texts_before(root: Path, rel: str) -> list[list[str]]:
    """The note's last EARLIER texts before this one (keep_version), newest first, as
    lines."""
    folder = root / ".versions" / rel
    files = sorted(folder.glob("*.md"), reverse=True)[:EARLIER] if folder.is_dir() else []
    return [lines_of(f.read_text(errors="replace", newline=""))[0] for f in files]


WRITE_SHOWN = 120           # lines of a written note its answer shows whole
WRITE_ENDS = 40             # of a longer one, the first and the last this many


def _anchored(lines: list[str], path: str) -> list[str]:
    """A written note's lines as notebook__read shows them: whole up to WRITE_SHOWN, else
    its first and last WRITE_ENDS and the read that shows the rest."""
    n = len(lines)
    if n <= WRITE_SHOWN:
        return numbered(lines, 1, n)
    gap = (f"... lines {WRITE_ENDS + 1} to {n - WRITE_ENDS} are left out here: "
           f"notebook__read(path=\"{path}\", from_line={WRITE_ENDS + 1}) shows them")
    return numbered(lines, 1, WRITE_ENDS) + [gap] + numbered(lines, n - WRITE_ENDS + 1, n)


def _lines(text: str) -> str:
    """How many lines notebook__read shows of `text`, as "12 lines"."""
    n = len(lines_of(text)[0])
    return f"{n} line" if n == 1 else f"{n} lines"


def _folder(path: str) -> ToolResult:
    return ToolResult(content=f"{path} is a folder. notebook__list(folder=\"{path}\") "
                              f"shows its notes.", is_error=True)


def _out_of_view(ctx: ToolContext, path: str) -> str | None:
    """The refusal of a change to note `path` whose read this turn's context shortened to
    make room (turns/context.py unseen): it is changed only once it is in view again."""
    from ..turns import context
    if path not in context.unseen(ctx.conversation_id):
        return None
    return (f"Nothing changed in {path}: your read of it was shortened to make room in this "
            f"turn. notebook__read shows it again; change it after that.")


def _shown_to(shown: str, said: str, path: str, lines: int, out: int) -> str:
    """The changed part an edit's answer shows after `said`, cut where the answer would
    pass the turn's output room `out`, with the read that shows the rest: the result
    backstop never cuts it in its middle."""
    from ..backends import tokens
    after = (f"\n\n[the changed part runs on past line {lines}: notebook__read(path="
             f"\"{path}\", from_line={lines}) shows the rest]")
    room = tokens.estimate(said, "tool") + tokens.estimate(after, "tool") + 2
    cut, s, t = tokens.cut_to(shown, max(500, out - room))
    if s >= t:
        return shown
    last = next((int(m[1]) for ln in reversed(cut.splitlines())
                 if (m := re.match(r"(\d+):", ln))), None)
    if last is None:
        return cut
    return cut + (f"\n\n[the changed part runs on past line {last}: notebook__read(path="
                  f"\"{path}\", from_line={last + 1}) shows the rest]")


def _read_deleted(entry: dict) -> str:
    """The call that reads the note of trash entry `entry` (trashed)."""
    return f"notebook__read_deleted(id=\"{entry['id']}\")"


def _earlier(head: str, text: str, from_line: int, ctx: ToolContext, call: str,
             display: dict) -> ToolResult:
    """An earlier text of a note as its readers show it: `head`, then its lines from
    `from_line` as they are, without anchors; a long one in parts, each ending with
    `call` (without its closing parenthesis) for the next."""
    lines = text.splitlines()
    first = max(1, from_line)
    if lines and first > len(lines):
        return ToolResult(content=f"The text has {len(lines)} lines.", is_error=True)
    body = "\n".join(lines[first - 1:]) or "(empty)"
    if ctx.max_output_tokens:
        from ..backends import tokens
        after = (f"\n\n[lines {first} to {len(lines)} of {len(lines)}. Next part: "
                 f"{call}, from_line={len(lines)})]")
        room = tokens.estimate(f"{head}\n\n", "tool") + tokens.estimate(after, "tool") + 2
        cut, shown, total = tokens.cut_to(body, max(500, int(ctx.max_output_tokens) - room))
        if shown < total:
            last = first + cut.count("\n")
            body = (cut + f"\n\n[lines {first} to {last} of {len(lines)}. Next part: "
                    f"{call}, from_line={last + 1})]")
    return ToolResult(content=f"{head}\n\n{body}", display=display)


def _inside(path: str, folder: str) -> bool:
    folder = folder.rstrip("/")
    return path == folder or path.startswith(folder + "/")


def _is_placeholder(text: str) -> bool:
    text = unstamped(text)
    return text.strip().startswith("(") and "yours" in text[:120]


# Line 1 of every note: when it last changed, in the app's time zone. The code writes it
# on every change (its tools and the notebook browser); its edits cannot touch it, and a
# stamp inside what it writes is replaced. A note without one gets it on its next change.
def _now() -> datetime:
    return datetime.now(timezone.utc)


# What the notebook keeps: a note's earlier texts in .versions/<path>/<time>.md and what
# was deleted in .trash/<time>/<path>, each named by when it was kept (KEPT_AT, UTC). The
# notebook browser's routes (api/notebook.py) and its tools read and restore them through
# the functions here. What the user deleted is the user's: its text in the trash, and the
# texts its notes had before (USER_LINE), are for the user's page only, until the user's
# Restore gives them back.
KEPT_AT = "%Y-%m-%d_%H%M%S_%f"
BY_AGENT = ".deleted-by-agent"      # in .trash/<time>/: the agent's notebook__delete
USER_LINE = ".deleted-by-user"      # in .versions/<path>/: the user's newest delete, <time>
VERSIONS_PAGE = 50


def keep_version(root: Path, p: Path, rel: str) -> None:
    """Copy the current text to .versions/<path>/<time>.md before it changes."""
    if p.is_file():
        dest = root / ".versions" / rel / f"{_now():{KEPT_AT}}.md"
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(p.read_bytes())


def move_note(root: Path, a: Path, b: Path, src: str, dst: str) -> None:
    """A note or folder to its new path; its .versions history follows."""
    b.parent.mkdir(parents=True, exist_ok=True)
    a.rename(b)
    old = root / ".versions" / src
    if old.exists():
        new = root / ".versions" / dst
        new.parent.mkdir(parents=True, exist_ok=True)
        old.rename(new)


def trash(root: Path, p: Path, rel: str, by: Literal["agent", "user"]) -> str:
    """A note or folder into .trash/<time>/<path>, never deleted. The agent's own delete
    marks the <time> folder with BY_AGENT; the user's draws the line in the .versions of
    each note it takes (USER_LINE), and its earlier texts there stay the user's. -> its
    id, the <time>."""
    tid = f"{_now():{KEPT_AT}}"
    notes = [rel] if p.is_file() else [f"{rel}/{f.relative_to(p).as_posix()}"
                                       for f in p.rglob("*") if f.is_file()]
    dest = root / ".trash" / tid / rel
    dest.parent.mkdir(parents=True, exist_ok=True)
    p.rename(dest)
    if by == "agent":
        (root / ".trash" / tid / BY_AGENT).touch()
    for note in notes if by == "user" else []:
        if (kept := root / ".versions" / note).is_dir():
            (kept / USER_LINE).write_text(tid)
    return tid


def user_line(root: Path, rel: str) -> str | None:
    """When the user last deleted note `rel` (itself or a folder that held it), as its
    trash folder is named; None when the user never did, or restored it since. The line
    moves with the note's .versions."""
    f = root / ".versions" / rel / USER_LINE
    return f.read_text().strip() if f.is_file() else None


def _kept_at(name: str) -> str | None:
    """The time a version or a trash folder is named by (`2026-01-09_141502_123456`) as
    ISO, UTC; None for any other name."""
    try:
        return datetime.strptime(name, KEPT_AT).replace(tzinfo=timezone.utc).isoformat()
    except ValueError:
        return None


def mtime(p: Path) -> str:
    """When the file last changed, ISO, UTC."""
    return datetime.fromtimestamp(p.stat().st_mtime, timezone.utc).isoformat(timespec="seconds")


def _change(old: str, new: str) -> str:
    """What changed from `old` to `new`, in one line: the first line added or changed,
    else the first line taken out; the Last changed line never counts."""
    a = [x for x in old.splitlines() if x.strip() and not is_stamp(x)]
    b = [x for x in new.splitlines() if x.strip() and not is_stamp(x)]
    added = removed = ""
    for op, i1, _, j1, _ in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        if op in ("replace", "insert") and not added:
            added = b[j1]
        if op == "delete" and not removed:
            removed = a[i1]
    return (added or removed).strip().lstrip("#").strip()[:200]


def history(root: Path, rel: str, agent: bool = False) -> list[dict]:
    """Every text note `rel` had, oldest first, its text now last while the note exists:
    {id (1, 2, ...), at (when it became the note's text), by, change, size, text}. The
    copies in .versions/<path>/ are named by when each was replaced, and stay when the
    note is deleted. With `agent`, as its tools see it: without the copies replaced before
    the user's line (user_line), each other text under its own id. `root` is resolved and
    `rel` checked by the caller."""
    p, d = root / rel, root / ".versions" / rel
    kept = sorted((f for f in d.glob("*.md") if _kept_at(f.stem)), key=lambda f: f.stem) \
        if d.is_dir() else []
    texts = [f.read_text(errors="replace") for f in kept]
    times = [_kept_at(f.stem) for f in kept]
    if p.is_file():
        texts.append(p.read_text(errors="replace"))
        times.append(mtime(p))
    line = user_line(root, rel) if agent else None
    out, before, cut = [], "", False
    for i, text in enumerate(texts):
        if line and i < len(kept) and kept[i].stem <= line:
            cut = True          # the user's: no text, change or time of it shows below
            continue
        # a copy is named by when it was replaced: it became the text when the one
        # before it was replaced (the first: its own time, the best known; the first
        # after the user's line: the line's)
        at = _kept_at(line) if cut and line else times[i - 1] if i else times[0]
        out.append({"id": i + 1, "at": at, "by": "", "change": _change(before, text),
                    "size": len(text), "text": text})
        before, cut = text, False
    return out


def versions(root: Path, rel: str, q: str = "", before: int | None = None,
             agent: bool = False, size: int | None = VERSIONS_PAGE) -> dict:
    """A note's History, as every long text's (web/src/lib/texts.ts): {versions: [{id, at,
    by, change, size}], current, total, next}. `versions` are the texts it had before,
    newest first, `size` a page (None: all of them, as its tool lists them in parts), the
    next page `before` the last id; `current` is the text it has now, the newest of all
    (null for a deleted note, when `q`, which looks in the changes, misses it, or for a
    page after the first); `total` counts both. `agent`: as its tools see it (history)."""
    # note: reads every copy on each page; an index once a note has thousands
    every = [{k: v for k, v in r.items() if k != "text"} for r in history(root, rel, agent)]
    now = every.pop() if every and (root / rel).is_file() else None
    rows = [r for r in reversed(every)
            if (before is None or r["id"] < before) and q.lower() in r["change"].lower()]
    page = rows if size is None else rows[:size]
    show_now = now is not None and before is None and q.lower() in now["change"].lower()
    return {"versions": page, "current": now if show_now else None,
            "total": len(every) + (now is not None),
            "next": page[-1]["id"] if len(rows) > len(page) else None}


def trashed(root: Path) -> list[dict]:
    """What .trash holds, newest first: {id (its <time> folder), path (where it was),
    kind, at (when it was deleted, ISO, UTC), by ("agent" when its notebook__delete moved
    it there, else "user")}. A delete moved one note or folder to .trash/<time>/<path>."""
    t = root / ".trash"
    out = []
    for d in sorted(t.iterdir(), reverse=True) if t.is_dir() else []:
        p, parts = d, []
        while p.is_dir() and len(kids := [k for k in p.iterdir()
                                          if k.name != BY_AGENT]) == 1:
            p = kids[0]
            parts.append(p.name)
        if d.is_dir() and parts and (at := _kept_at(d.name)):
            out.append({"id": d.name, "path": "/".join(parts),
                        "kind": "dir" if p.is_dir() else "file", "at": at,
                        "by": "agent" if (d / BY_AGENT).exists() else "user"})
    return out


async def untrash(store, root: Path, tid: str, by: Literal["agent", "user"]) -> dict:
    """The note or folder deleted as `tid` back where it was, each note indexed again with
    NO_SUMMARY. The user's restore gives each note back with its earlier texts: its line
    (USER_LINE) goes. -> its entry (trashed). LookupError when the trash has no `tid`,
    FileExistsError (the path) when something is at its path now."""
    entry = next((e for e in trashed(root) if e["id"] == tid), None)
    if entry is None:
        raise LookupError(tid)
    dst = root / entry["path"]
    try:
        if dst.exists():
            raise FileExistsError
        dst.parent.mkdir(parents=True, exist_ok=True)   # a note where a folder goes: taken
    except (FileExistsError, NotADirectoryError):
        raise FileExistsError(entry["path"]) from None
    src = root / ".trash" / tid / entry["path"]
    src.rename(dst)
    (root / ".trash" / tid / BY_AGENT).unlink(missing_ok=True)
    # the folders it was in, empty now
    for d in [*src.parents][:len(Path(entry["path"]).parts)]:
        d.rmdir()
    for f in [dst] if dst.is_file() else sorted(x for x in dst.rglob("*") if x.is_file()):
        rel = f.relative_to(root).as_posix()
        if by == "user":
            (root / ".versions" / rel / USER_LINE).unlink(missing_ok=True)
        try:
            text = f.read_text()
        except UnicodeDecodeError:
            continue
        await notebook_index.upsert(store, rel, NO_SUMMARY, len(text), text)
    return entry


def stamp_line(cfg) -> str:
    return f"Last changed: {_now().astimezone(zone(cfg)):%Y-%m-%d %H:%M}"


def unstamped(text: str) -> str:
    """`text` without its Last changed line."""
    first, _, rest = text.partition("\n")
    return rest if is_stamp(first) else text


def stamped(text: str, cfg) -> str:
    """`text` with a fresh stamp as its first line, in place of one it already has."""
    newline = "\r\n" if "\r\n" in text else "\n"
    return stamp_line(cfg) + newline + unstamped(text)


CLASSES = ("public", "informal", "nsfw", "sensitive")   # who may see a note (gates)
UNCLASSED = "unclassed"     # a note without a class line: the leak rule judges its text


def head_line(text: str, key: str) -> list[str] | None:
    """What a note's `key:` head line says, lowercased and split at commas; None without
    one. Head lines are those before its first blank line, after the Last changed line
    (a `---` line around them is fine): `load:`, `keys:`, `class:`, `recall:`."""
    pat = re.compile(rf"^\s*{re.escape(key)}\s*:\s*(.*?)\s*$", re.I)
    for line in unstamped(text).lstrip("\r\n").splitlines():
        if not line.strip():
            break
        if m := pat.match(line):
            return [w.strip().lower() for w in m[1].split(",") if w.strip()]
    return None


def load_line(text: str) -> list[str] | None:
    """What a note's `load:` line says: ["always"] or ["off"]; None without one
    (turns/loads.py)."""
    return head_line(text, "load")


def keys_line(text: str) -> list[str]:
    """The words of a note's `keys:` line: it loads when one comes up in the talk."""
    return head_line(text, "keys") or []


def class_line(text: str) -> str:
    """A note's class (CLASSES) from its `class:` line; UNCLASSED without a valid one."""
    v = head_line(text, "class") or []
    return v[0] if len(v) == 1 and v[0] in CLASSES else UNCLASSED


def inside(path: str, folder: str | None) -> bool:
    """Whether note `path` is in `folder` (a sub-agent's); every note is without one."""
    if not folder:
        return True
    folder = folder.rstrip("/")
    return path == folder or path.startswith(folder + "/")


def read_note(root: Path, rel: str, head: bool = False) -> str | None:
    """A note's text (its first 2,000 characters with `head`), None when it is gone or
    outside the notebook."""
    p = (root / rel).resolve()
    if not p.is_file() or not p.is_relative_to(root.resolve()):
        return None
    with p.open(encoding="utf-8", errors="replace") as f:
        return (f.read(2000) if head else f.read()).strip()


def carried_text(text: str) -> str:
    """What it carries of a note: everything before a `## earlier` heading (the older
    voice samples, conversations/samples.py, stay in the file, not in its context)."""
    at = text.find("\n## earlier\n")
    return text if at < 0 else text[:at].rstrip()


def load_of(rel: str, head: str, user: str) -> str | None:
    """What a note's head says: "always", "off", or None. The notes on the
    user, `people/<user>.md` and `people/<user>-*.md`, are always loaded (not
    `people/<user>s-<name>.md`)."""
    load = load_line(head)
    if load is not None:
        return "always" if "always" in load else "off"
    mine = user and (rel == f"people/{user}.md" or fnmatch(rel, f"people/{user}-*.md"))
    return "always" if mine else None


def note_head(root: Path, rel: str) -> str | None:
    """A note's head (read_note with `head`), read again only when its mtime or size
    changed: every turn start and every message look at each note's head lines, so a
    note costs a stat there, not a read."""
    try:
        st = (root / rel).stat()
    except OSError:
        return None
    return _head_at(root, rel, st.st_mtime_ns, st.st_size)


@lru_cache(maxsize=4096)
def _head_at(root: Path, rel: str, mtime: int, size: int) -> str | None:
    return read_note(root, rel, head=True)


SKILL_NOTE = re.compile(r"skills/[^/]+\.md")    # its note on a skill, which comes with it


def recall_head(root: Path, rel: str, user: str) -> str | None:
    """The head of a note that may come up on its own, in [your memory] (skills/recall.py)
    and a routine's {{on_mind}} (schedules/variables.py); None for a note it carries in
    full or with `load: off` (load_of), and for its note on a skill (SKILL_NOTE), which
    comes with skills__load and skills__read_guide."""
    if SKILL_NOTE.fullmatch(rel):
        return None
    head = note_head(root, rel)
    if head is None or load_of(rel, head, user) is not None:
        return None
    return head


def recall_keys(root: Path, rel: str, user: str) -> list[str]:
    """The keys a note comes up by on its own (recall_head)."""
    head = recall_head(root, rel, user)
    return keys_line(head) if head is not None else []


def keys_only(head: str) -> bool:
    """A note whose `recall: keys` line keeps it to its keys: it never comes up by
    meaning (skills/recall.py)."""
    return "keys" in (head_line(head, "recall") or [])


def without_load(text: str) -> str:
    """A note as the notes block shows it: without its `load:` head line, which only says
    why it is in the block."""
    lines = text.splitlines()
    end = next((i for i, x in enumerate(lines) if not x.strip() and i), len(lines))
    return "\n".join(x for i, x in enumerate(lines)
                     if i >= end or not re.match(r"\s*load\s*:", x, re.I)).strip()


def notes_block(cfg, notes: list[dict]) -> str | None:
    """The notes it always carries (turns/loads.py) as one block, by path so the block
    changes only where a note comes or goes, each without its `load:` line; the ones the
    user left out here named in one line."""
    from ..turns.loads import OFF_HERE
    loaded = sorted((n for n in notes if n["state"] == "included"), key=lambda n: n["path"])
    off = [n["path"] for n in notes if n["why"] == OFF_HERE]
    if not loaded and not off:
        return None
    parts = [cfg.substitute(
        f"{NOTES_HEAD} you always carry: your notes about {{{{username}}}} and the ones "
        "you set to load always. A keys line in a note names the words that bring it "
        "back. Read any other note with notebook__read.")]
    parts += [f"### {n['path']}\n{without_load(n['text'])}" for n in loaded]
    if off:
        parts.append(cfg.substitute(f"Left out by {{{{username}}}} in this conversation: "
                                    f"{', '.join(off)}."))
    return "\n\n".join(parts)


async def build_index_fragment(store, cfg, tag=lambda path: "",
                               folder: str | None = None,
                               loaded: frozenset[str] = frozenset()) -> str | None:
    """The agent's index, injected every turn. Capped two ways, and both caps are told to.
    `map.md` at the root (of `folder`, when the conversation is limited to one) comes
    first whenever it exists: its own table of contents. In a limited conversation
    only entries inside the folder are shown. The notes `loaded` in full are left out:
    they are in its request already (the always ones in the system prompt, the others
    in the tail)."""
    max_entries = int(cfg.r("notebook.index_max_entries"))
    max_chars = int(cfg.r("notebook.index_max_chars"))

    rows = [r for r in await notebook_index.list(store, folder, order="touched")
            if r["path"] not in loaded]
    total = len(rows)
    if not total:
        return None
    map_path = f"{folder.rstrip('/')}/map.md" if folder else "map.md"
    rows.sort(key=lambda r: r["path"] != map_path)       # stable: map.md first

    lines: list[str] = []
    used = shown = crowded = 0
    for row in rows:
        if shown >= max_entries:
            break
        line = f"    {row['path']} - {row['summary']}{tag(row['path'])}"
        if used + len(line) > max_chars:
            crowded += 1
            continue
        lines.append(line)
        used += len(line)
        shown += 1

    hidden = max(0, total - shown)
    where = f"Your notebook, limited to {folder}" if folder else "Your notebook"
    which = (f"all {total} notes" if shown == total else
             f"the {shown} notes you changed last, of {total}")
    head = cfg.substitute(
        f"{where}: {which}, newest first. Every note "
        f"without a tag is yours, written by you. The tagged notes are "
        f"{{{{username}}}}'s or generated:")
    out = [head, "", *lines, ""]
    if hidden:
        out.append(f"{hidden} more {'entry is' if hidden == 1 else 'entries are'} "
                   f"not shown. notebook__search finds them.")
    if crowded:
        out.append(f"{crowded} did not fit in your index budget "
                   f"({max_chars} characters). Shorter summaries let more of them fit.")
    return "\n".join(out)


NO_SUMMARY = "(no summary yet)"
SHRUNK = 20             # a note this long that a write left with under half its lines is said


async def write_note(cfg, store, ch, p: Path, rel: str, text: str) -> str:
    """A note in its notebook (`ch` is its row) written by you: the text it had is kept
    in .versions first (its notebook's history), the new one stamped and indexed."""
    keep_version(ch.notebook.resolve(), p, rel)
    p.parent.mkdir(parents=True, exist_ok=True)
    content = stamped(text, cfg)
    p.write_text(content)
    summary = await notebook_index.summary(store, rel) or NO_SUMMARY
    await notebook_index.upsert(store, rel, summary, len(content), content)
    return content
