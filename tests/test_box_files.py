"""Files between the app and its shellbox: the real daemon's PUT and GET /file in a temp
home, served on a local port, against box_files.py and shell__send."""
from __future__ import annotations

from chat_fixtures import user_says

import getpass
import hashlib
import importlib.util
import json
import os
import threading
from dataclasses import replace
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

from celine import attachments, box_files
from celine.boot import load
from celine.conversations import store as conversations, tree
from celine.skills import ToolContext
from celine.skills.shell import Shell
from celine.turns import store as turns

pytestmark = pytest.mark.anyio

ROOT = Path(__file__).parent.parent
KEY = "k" * 24


@pytest.fixture
def home(tmp_path, monkeypatch, stack_key):
    monkeypatch.setenv("HOME", str(tmp_path))
    spec = importlib.util.spec_from_file_location("shellboxd_files",
                                                  ROOT / "shellbox" / "shellboxd.py")
    d = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(d)
    h = tmp_path / "home"
    h.mkdir()
    d.HOME, d.USER, d.AS_AGENT = h, getpass.getuser(), {}
    d.KEY_HASH = hashlib.sha256(KEY.encode()).hexdigest()
    server = ThreadingHTTPServer(("127.0.0.1", 0), d.Handler)
    threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
    # a load() seeds the address from it
    monkeypatch.setenv("CELINE_SHELL_URL", f"http://127.0.0.1:{server.server_port}")
    stack_key("shell", KEY)
    yield h
    server.shutdown()


@pytest.fixture
def cfg(tmp_path):
    return load()


async def test_an_upload_lands_in_uploads_once_per_bytes(home, tmp_path):
    src = tmp_path / "game.zip"
    src.write_bytes(os.urandom(3 * 1024 * 1024 + 7))
    sha = hashlib.sha256(src.read_bytes()).hexdigest()[:12]
    first = await box_files.copy_upload(load(), src, "game.zip")
    assert first == f"~/uploads/{sha}/game.zip"
    landed = home / "uploads" / sha / "game.zip"
    assert landed.read_bytes() == src.read_bytes()
    assert os.getxattr(landed, "user.celine.origin") == b"upload:game.zip"
    assert landed.stat().st_mode & 0o777 == 0o644
    # the same bytes again: the file there stays as it is, the agent's edits too
    landed.write_bytes(b"her edit")
    assert await box_files.copy_upload(load(), src, "game.zip") == first
    assert landed.read_bytes() == b"her edit"
    assert [p.name for p in (home / "uploads").iterdir()] == [sha]
    assert [p.name for p in (home / "uploads" / sha).iterdir()] == ["game.zip"]
    # other bytes under the same name land beside it, never over it
    src.write_bytes(b"other")
    other = await box_files.copy_upload(load(), src, "game.zip")
    assert other != first and landed.read_bytes() == b"her edit"


async def test_no_copy_while_the_shellbox_is_off(home, tmp_path, monkeypatch):
    from celine.settings import features
    cfg = load()
    monkeypatch.setattr(features, "on", lambda cfg, f: f != "shellbox")
    src = tmp_path / "x"
    src.write_bytes(b"x")
    box_files.copy_later(cfg, src, "x")
    assert not box_files._tasks


async def test_nasty_names_land_as_plain_files_in_uploads(home, tmp_path):
    src = tmp_path / "x"
    src.write_bytes(b"x")
    up = home / "uploads" / hashlib.sha256(b"x").hexdigest()[:12]
    for name, plain in (("../../etc/x", "x"), (".bashrc", "bashrc"), ("a\x1b\nb", "ab")):
        assert await box_files.copy_upload(load(), src, name) == \
            f"~/uploads/{up.name}/{plain}"
        assert (up / plain).read_bytes() == b"x"
    assert not (home / ".bashrc").exists()


async def test_a_path_out_of_the_agents_home_is_refused(home, tmp_path):
    src = tmp_path / "x"
    src.write_bytes(b"x")
    with pytest.raises(RuntimeError, match="outside the home folder"):
        await box_files.put(load(), src, "../escape")
    (home / "out").symlink_to(tmp_path)
    with pytest.raises(RuntimeError, match="outside the home folder"):
        await box_files.put(load(), src, "out/escape")
    assert not (tmp_path / "escape").exists()


async def test_a_box_error_that_is_not_json_says_the_boxs_words(monkeypatch, stack_key):
    import httpx
    monkeypatch.setenv("CELINE_SHELL_URL", "http://box.test")
    stack_key("shell", KEY)
    t = httpx.MockTransport(lambda r: httpx.Response(500, text="disk on fire"))
    with pytest.raises(RuntimeError, match="^The shellbox returned 500: disk on fire$"):
        await box_files.put(load(), b"x", "a.txt", transport=t)


async def test_the_agents_line_says_where_it_is_in_its_box(cfg):
    line = attachments.render(cfg, [{"role": "user", "content": "here", "attachments": [
        {"id": "a", "filename": "game.zip", "kind": "binary", "sha256": "0" * 64,
         "bytes": 48 * 1048576, "media_type": "application/zip",
         "box_path": "/home/celine/uploads/game.zip"}]}])[0]["content"]
    assert line.endswith("[attachment game.zip, 48.0 MB, application/zip, in your box at "
                         "~/uploads/game.zip]")


async def test_send_attaches_the_agents_file_to_the_conversation(home, cfg, store):
    data = os.urandom(2 * 1024 * 1024)
    (home / "out").mkdir()
    (home / "out" / "report.md").write_bytes(data)
    cid = await conversations.create(store)
    _, tid, _ = await user_says(store, cid, "send it")
    mid = await tree.start_assistant_message(store, cid, None, tid)
    await turns.record_tool_calls(store, cid, mid, [{"id": "c1", "name": "shell__send",
                                                     "arguments": "{}"}])
    sh = Shell(cfg)
    sh.cfg.user = "Joe"
    ctx = ToolContext(conversation_id=cid, turn_id=tid, tool_call_id="c1", store=store,
                      config=cfg, emit=None)
    out = await sh.send(ctx, path=["~/out/report.md"])
    row = await attachments.get(store, out.display["attachments"][0]["id"])
    assert not out.is_error and out.content == \
        f"Sent Joe report.md (2.0 MB), short id {row['id'][:8]}."
    assert row["message_id"] == mid
    assert attachments.blob_path(cfg, row["sha256"]).read_bytes() == data
    # its message holds it from now on, and the open conversation is told so
    [ev] = await store.read(lambda c: [json.loads(r["data"]) for r in c.execute(
        "SELECT data FROM events WHERE conversation_id=? AND type='message.attachments'",
        (cid,))])
    assert ev["message_id"] == mid
    assert [(a["id"], a["filename"], a["batch_id"]) for a in ev["attachments"]] == \
        [(row["id"], "report.md", None)]
    missing = await sh.send(ctx, path="nope.txt")
    assert missing.is_error and missing.content == "No file nope.txt in the shellbox home."
    many = await sh.send(ctx, path=[f"f{n}" for n in range(6)])
    assert many.is_error and "zip -r ~/out/files.zip" in many.content


async def test_send_keeps_to_the_attachment_limit(home, cfg, store, monkeypatch):
    (home / "big.bin").write_bytes(b"x" * 3_000_000)
    real = cfg.r
    monkeypatch.setattr(cfg, "r", lambda k: 2_000_000 if k == "max_attachment_bytes"
                        else real(k))
    cid = await conversations.create(store)
    _, tid, _ = await user_says(store, cid, "send it")
    mid = await tree.start_assistant_message(store, cid, None, tid)
    await turns.record_tool_calls(store, cid, mid, [{"id": "c1", "name": "shell__send",
                                                     "arguments": "{}"}])
    ctx = ToolContext(conversation_id=cid, turn_id=tid, tool_call_id="c1", store=store,
                      config=cfg, emit=None)
    out = await Shell(cfg).send(ctx, path="big.bin")
    # the size it names is what had come when the stream was cut
    assert out.is_error and out.content.startswith("big.bin is ") and out.content.endswith(
        "The limit is 2 MB. Share it instead (shell__share), or zip it smaller.")
    assert await store.read(lambda c: c.execute(
        "SELECT count(*) FROM attachments").fetchone()[0]) == 0


async def test_get_file_copies_its_own_track_into_its_home_by_id_or_title(home, cfg, store):
    data = b"ID3" + os.urandom(2 * 1024 * 1024 - 3)
    await store.write(lambda c: c.execute(
        "INSERT INTO media_batches(id, kind, state, items, created_at) VALUES('b1', 'music', 'done', '[]', 'x')"))
    row = await attachments.save_generated(cfg, store, data, "tower_hum-58178951067900.mp3", "audio/mpeg",
                                           None, in_message=False, batch_id="b1")
    items = [{"index": 0, "title": "Tower Hum", "attachment": {"id": row["id"]}}]
    await store.write(lambda c: c.execute("UPDATE media_batches SET items = ? WHERE id = 'b1'",
                                          (json.dumps(items),)))
    cid = await conversations.create(store)
    ctx = ToolContext(conversation_id=cid, turn_id="t1", tool_call_id="c1", store=store, config=cfg, emit=None)
    where = f"~/uploads/{hashlib.sha256(data).hexdigest()[:12]}/tower_hum-58178951067900.mp3"
    out = await Shell(cfg).get_file(ctx, file=row["id"][:8])
    assert not out.is_error and out.content == f"tower_hum-58178951067900.mp3 (2.0 MB) is in your box at {where}."
    assert (home / where[2:]).read_bytes() == data
    (home / where[2:]).write_bytes(b"its own edit")
    out = await Shell(cfg).get_file(ctx, file=["Tower Hum", "0123abcd"])
    assert out.is_error is False and out.content.splitlines()[0].endswith(where + ".")
    assert (home / where[2:]).read_bytes() == b"its own edit", "the same bytes are not sent again"
    assert out.content.splitlines()[1].startswith("There is no file 0123abcd of yours:")


async def test_get_file_copies_a_page_its_call_saved_by_its_name_or_id(home, cfg, store):
    """A file one of its calls saved (web__read_page with save) is its own: by its name in
    this conversation or by its short id it lands in the box; a name nothing here has
    says there is no such file and no such track."""
    cid = await conversations.create(store)
    _, tid, _ = await user_says(store, cid, "keep the tide page")
    mid = await tree.start_assistant_message(store, cid, None, tid)
    await turns.record_tool_calls(store, cid, mid, [{"id": "c1", "name": "web__read_page",
                                                     "arguments": "{}"}])
    data = b"<html>" + os.urandom(4096) + b"</html>"
    row = await attachments.save_generated(cfg, store, data, "Tide_Tables.html", "text/html",
                                           "c1", in_message=False)
    ctx = ToolContext(conversation_id=cid, turn_id=tid, tool_call_id="c2", store=store,
                      config=cfg, emit=None)
    where = f"~/uploads/{hashlib.sha256(data).hexdigest()[:12]}/Tide_Tables.html"
    for ref in ("Tide_Tables.html", "tide_tables.HTML", row["id"][:8]):
        out = await Shell(cfg).get_file(ctx, file=ref)
        assert not out.is_error and out.content.endswith(f"is in your box at {where}."), ref
    assert (home / where[2:]).read_bytes() == data
    out = await Shell(cfg).get_file(ctx, file="Harbour_Chart.html")
    assert out.is_error and out.content.startswith(
        "There is no file called 'Harbour_Chart.html' in this conversation and no track by "
        "that title:")
    elsewhere = await conversations.create(store)
    out = await Shell(cfg).get_file(replace(ctx, conversation_id=elsewhere),
                                    file="Tide_Tables.html")
    assert out.is_error, "a name is looked up in its own conversation only"


PNG =bytes.fromhex("89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c489"
                    "0000000d4944415478da63f8ffff3f0005fe02fea7d6a4b50000000049454e44ae426082")


async def _look_ctx(store):
    cid = await conversations.create(store)
    _, tid, _ = await user_says(store, cid, "look")
    mid = await tree.start_assistant_message(store, cid, None, tid)
    await turns.record_tool_calls(store, cid, mid, [{"id": "c2", "name": "shell__look",
                                                     "arguments": "{}"}])
    return ToolContext(conversation_id=cid, turn_id=tid, tool_call_id="c2", store=store,
                       config=None, emit=None)


async def test_look_hands_the_image_to_a_model_that_sees(home, cfg, store, monkeypatch):
    (home / "shot.png").write_bytes(PNG)

    async def sees(cfg, ctx):
        return True
    monkeypatch.setattr(attachments, "turn_sees_images", sees)
    out = await Shell(cfg).look(await _look_ctx(store), path="shot.png")
    assert not out.is_error and len(out.images) == 1
    row = await attachments.get(store, out.images[0])
    assert attachments.blob_path(cfg, row["sha256"]).read_bytes() == PNG


async def test_the_image_follows_the_tool_message_as_a_user_message(home, cfg, store,
                                                                   monkeypatch):
    """The chat templates take image parts in user turns only: the tool message keeps
    the file line, the image comes in the user message after it (a browser shot's way)."""
    from celine.skills import ToolResult
    from celine.turns import context
    from fake_backend import FakeBackend

    async def sees(cfg, ctx):
        return True
    monkeypatch.setattr(attachments, "turn_sees_images", sees)
    (home / "shot.png").write_bytes(PNG)
    ctx = await _look_ctx(store)
    out = await Shell(cfg).look(ctx, path="shot.png")
    mid = await store.read(lambda c: c.execute(
        "SELECT message_id FROM tool_calls WHERE id='c2'").fetchone()[0])
    await turns.finish_tool_call(store, ctx.conversation_id, mid, "c2", "shell__look",
                                 ToolResult(content=out.content, images=out.images), "ok")
    await user_says(store, ctx.conversation_id, "and now?")
    built = await context.build(store, cfg, FakeBackend(), ctx.conversation_id, system="S",
                                tools=[])
    at = [m["role"] for m in built.messages].index("tool")
    tool, after = built.messages[at], built.messages[at + 1]
    assert tool["content"] == out.content + "\n[the image follows]"
    assert after["role"] == "user" and after["origin"][0]["note"] == "screen"
    assert [p["type"] for p in after["content"]] == ["text", attachments.IMAGE]
    assert after["content"][1]["attachment"]["id"] == out.images[0]


async def test_a_file_kept_with_the_call_is_a_files_block(home, cfg, store, monkeypatch):
    from celine.skills import ToolResult

    async def sees(cfg, ctx):
        return True
    monkeypatch.setattr(attachments, "turn_sees_images", sees)
    (home / "shot.png").write_bytes(PNG)
    ctx = await _look_ctx(store)
    out = await Shell(cfg).look(ctx, path="shot.png")
    # a file the display names already (a browser shot) stays out of the block
    named = await attachments.save_generated(cfg, store, b"x" * 8, "named.png", "image/png",
                                             "c2", in_message=False)
    mid = await store.read(lambda c: c.execute(
        "SELECT message_id FROM tool_calls WHERE id='c2'").fetchone()[0])
    await turns.finish_tool_call(store, ctx.conversation_id, mid, "c2", "shell__look",
                                 ToolResult(content=out.content, images=out.images,
                                            display={**out.display, "shot": named}),
                                 "ok")
    display = await store.read(lambda c: json.loads(c.execute(
        "SELECT display FROM tool_calls WHERE id='c2'").fetchone()[0]))
    [block] = display["blocks"]
    assert block["type"] == "files" and block["where"] == "under"
    assert [(f["id"], f["filename"], f["kind"]) for f in block["files"]] == \
        [(out.images[0], "shot.png", "image")]
    # a display that has its block already (a job's, settled again) keeps it as it is
    assert await store.read(lambda c: attachments.with_files(c, "c2", display)) == display


async def test_look_describes_it_for_a_model_that_does_not(home, cfg, store, monkeypatch):
    from celine import vision
    (home / "shot.png").write_bytes(PNG)
    asked = []

    async def sees(cfg, ctx):
        return False

    async def ask(llm, png, question, answer_as, **kw):
        asked.append((png, question))
        return type("A", (), {"model": "eyes", "value": "a red dot"})()
    monkeypatch.setattr(attachments, "turn_sees_images", sees)
    monkeypatch.setattr(vision, "ask", ask)
    out = await Shell(cfg).look(await _look_ctx(store), path="shot.png",
                                question="what colour?")
    assert out.images is None and out.content == "shot.png: Description by eyes: a red dot"
    assert asked == [(PNG, "what colour?")]


class _Docs:
    def __init__(self, *shas: str):
        self.held = set(shas)

    async def shas(self) -> set[str]:
        return self.held


async def test_uploads_follow_the_app_and_a_copy_goes_when_its_bytes_leave(
        home, cfg, store, tmp_path, monkeypatch):
    import time

    from chat_fixtures import upload
    from celine.settings import features
    monkeypatch.setattr(features, "on", lambda cfg, f: True)

    async def copied(data: bytes, life: str | None = None) -> str:
        row = await upload(cfg, store, data, f"{data.decode()}.png", "image/png")
        if life:
            await store.write(lambda c: c.execute(
                "UPDATE attachments SET life=?, life_at='2026-11-01T00:00:00+00:00' WHERE id=?",
                (life, row["id"])))
        src = tmp_path / data.decode()
        src.write_bytes(data)
        return (await box_files.copy_in(cfg, src, "x.png")).split("/")[2]

    message, temporary, kept, cleared = (await copied(b"message"), await copied(b"made", "temporary"),
                                         await copied(b"kept", "kept"), await copied(b"gone", "cleared"))
    src = tmp_path / "doc"
    src.write_bytes(b"a document")
    doc = (await box_files.copy_in(cfg, src, "doc.pdf")).split("/")[2]
    src.write_bytes(b"a chat that was purged")
    purged = (await box_files.copy_in(cfg, src, "old.png")).split("/")[2]
    (home / "uploads" / "notes").mkdir()
    docs = _Docs(hashlib.sha256(b"a document").hexdigest())

    later = time.time() + 2 * box_files.MIRROR_MARGIN
    assert await box_files.mirror(cfg, store, docs, now=time.time()) == 0, \
        "a folder that changed within the hour stays: a copy may be on its way"
    assert await box_files.mirror(cfg, store, docs, now=later) == 2
    left = sorted(p.name for p in (home / "uploads").iterdir())
    assert left == sorted([message, temporary, kept, doc, "notes"]), \
        "what the app holds stays; a cleared file and one no row holds go"
    assert cleared not in left and purged not in left
    assert await box_files.mirror(cfg, store, docs, now=later) == 0


def test_the_box_removes_only_its_upload_folders(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    spec = importlib.util.spec_from_file_location("shellboxd_uploads",
                                                  ROOT / "shellbox" / "shellboxd.py")
    d = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(d)
    d.HOME = tmp_path
    up = tmp_path / "uploads"
    (up / "0123456789ab").mkdir(parents=True)
    (up / "0123456789ab" / "a.png").write_bytes(b"x")
    outside = tmp_path / "work"
    outside.mkdir()
    (outside / "keep.txt").write_text("hers")
    (up / "abcdefabcdef").symlink_to(outside)
    (up / "notes").mkdir()
    assert [f["name"] for f in d.upload_folders()] == ["0123456789ab"]
    assert d.remove_upload("0123456789ab") is True and not (up / "0123456789ab").exists()
    assert d.remove_upload("abcdefabcdef") is False and (outside / "keep.txt").exists(), \
        "a link is never followed"
    for bad in ("../work", "notes", ""):
        with pytest.raises(d.Problem):
            d.remove_upload(bad)
    up.rename(tmp_path / "real")
    up.symlink_to(outside)
    with pytest.raises(d.Problem):
        d.upload_folders()


async def test_export_copies_notes_into_its_box_byte_for_byte_with_their_sha(home, cfg, store):
    from celine.skills.notebook import Notebook
    nb = Notebook(cfg)
    await nb.seed(store)
    cid = await conversations.create(store)
    ctx = ToolContext(conversation_id=cid, turn_id="t1", tool_call_id="c1", store=store, config=cfg, emit=None)
    await nb.write(ctx, "review/a.md", "N=3\nM=2\nno newline at its end", "counts")
    disk = (cfg.agent.notebook / "review/a.md").read_bytes()
    out = await nb.export(ctx, ["review/a.md", "review/b.md"])
    assert not out.is_error
    assert out.content.splitlines() == [
        f"review/a.md: 4 lines, {len(disk):,} bytes, sha256 {hashlib.sha256(disk).hexdigest()}, "
        f"in your box at ~/notebook-export/review/a.md",
        "review/b.md does not exist."]
    copy = home / "notebook-export" / "review" / "a.md"
    assert copy.read_bytes() == disk
    copy.write_bytes(b"its own edit")
    await nb.write(ctx, "review/a.md", "changed", "counts", mode="replace")
    assert not (await nb.export(ctx, "review/a.md")).is_error
    assert copy.read_bytes() == (cfg.agent.notebook / "review/a.md").read_bytes(), "a new export replaces the copy"
    sub = await conversations.create(store, agent_of=cid, agent_name="scout", notebook_folder="agents/scout")
    sub_ctx = ToolContext(conversation_id=sub, turn_id="t2", tool_call_id="c2", store=store, config=cfg, emit=None)
    out = await nb.export(sub_ctx, "review/a.md")
    assert out.is_error and out.content == "review/a.md is outside your folder agents/scout."


async def test_a_day_listing_lands_in_its_box_as_the_results_own_bytes(home, cfg, store):
    """A listing retyped into the box by its model lost a row, and the report blamed the
    listing (bug 144): the app puts it there itself, every time, short or empty."""
    from celine.skills.conversations import PastConversations
    cfg.timezone = "UTC"
    skill = PastConversations(cfg)
    a = await conversations.create(store, "Groceries")
    here = await conversations.create(store, "The review")
    await store.write(lambda c: tree.append(c, store, a, None, "user", "buy milk", "user"))
    day = (await store.read(lambda c: c.execute(
        "SELECT max(created_at) FROM messages WHERE conversation_id = ?", (a,)).fetchone()[0]))[:10]
    ctx = ToolContext(conversation_id=here, turn_id="t", tool_call_id="x", store=store, config=cfg, emit=None)
    out = (await skill.list_day(ctx, day)).content
    body, last = out.rsplit("\n", 1)
    assert a[:8] in body
    assert last == f"[the whole listing, 1 conversation, is in your box at ~/past-conversations/{day}.txt]"
    assert (home / "past-conversations" / f"{day}.txt").read_bytes() == body.encode()
    none = f"No run conversation of yours has messages on {day}."
    out = (await skill.list_day(ctx, day, kind="run")).content
    assert out == f"{none}\n[the whole listing, 0 conversations, is in your box at ~/past-conversations/{day}-run.txt]"
    assert (home / "past-conversations" / f"{day}-run.txt").read_text() == none


async def test_a_listing_that_changed_keeps_the_one_it_replaced_the_newest_few(
        home, cfg, store, monkeypatch):
    """A review built on a day's listing was checked against its bytes, and the next
    listing of that day overwrote them (bug 164): one with other bytes is kept beside it,
    named by when it was written, the newest LISTINGS_KEPT; the same bytes change nothing."""
    from celine.skills import conversations as past
    cfg.timezone = "UTC"
    monkeypatch.setattr(past, "LISTINGS_KEPT", 2)
    skill = past.PastConversations(cfg)
    a = await conversations.create(store, "Kites")
    here = await conversations.create(store, "The review")
    await store.write(lambda c: tree.append(c, store, a, None, "user", "the red one", "user"))
    day = (await store.read(lambda c: c.execute(
        "SELECT max(created_at) FROM messages WHERE conversation_id = ?", (a,)).fetchone()[0]))[:10]
    ctx = ToolContext(conversation_id=here, turn_id="t", tool_call_id="x", store=store, config=cfg, emit=None)
    folder = home / "past-conversations"
    listing = folder / f"{day}.txt"
    first = (await skill.list_day(ctx, day)).content
    os.utime(listing, (1_767_225_600, 1_767_225_600))          # 2026-01-01 00:00 UTC
    again = (await skill.list_day(ctx, day)).content
    assert again == first and sorted(p.name for p in folder.iterdir()) == [f"{day}.txt"]
    assert listing.stat().st_mtime == 1_767_225_600, "the same bytes leave the file as it is"

    old = listing.read_bytes()
    for i, n in enumerate(("a second", "a third", "a fourth")):
        os.utime(listing, (1_767_225_600 + 60 * i, 1_767_225_600 + 60 * i))
        await store.write(lambda c, n=n: tree.append(c, store, a, None, "user", n, "user"))
        out = (await skill.list_day(ctx, day)).content
        stamp = f"20260101T00{i:02d}00Z"
        assert out.endswith(f"is in your box at ~/past-conversations/{day}.txt; the listing it "
                            f"replaced is kept at ~/past-conversations/{day}@{stamp}.txt]")
        if i == 0:
            assert (folder / f"{day}@{stamp}.txt").read_bytes() == old
    assert sorted(p.name for p in folder.iterdir()) == [
        f"{day}.txt", f"{day}@20260101T000100Z.txt", f"{day}@20260101T000200Z.txt"], \
        "the newest two copies stay"
    assert listing.read_bytes() == out.rsplit("\n", 1)[0].encode()


async def _picnic(store) -> tuple[str, str]:
    """(a conversation with one outside call, k1, the asking one)."""
    a = await conversations.create(store, "Picnic")
    here = await conversations.create(store, "The review")
    label = json.dumps({"outside": {"source": "example.org/park", "by": None}})

    def chat(c):
        m = tree.append(c, store, a, None, "user", "when does the park open", "user")
        r = tree.append(c, store, a, m["id"], "assistant", "", "model")
        res = tree.append(c, store, a, r["id"], "tool", "The park opens at nine.", "model")
        c.execute("INSERT INTO tool_calls(id, message_id, result_message_id, name, arguments, "
                  "state, display) VALUES('k1', ?, ?, 'web__read_page', ?, 'ok', ?)",
                  (r["id"], res["id"], '{"url": "example.org/park"}', label))
        tree.append(c, store, a, res["id"], "assistant", "It opens at nine.", "model")
    await store.write(chat)
    return a, here


async def test_a_read_and_a_raw_call_land_in_its_box_as_the_results_own_bytes(home, cfg, store):
    """Review runs quote transcripts word for word, and their model retyped every slice it
    read (bug 168): a read's slice and a raw call land in its box as the result's own bytes,
    each call in a file of its own, a slice with other bytes keeping the one it replaced."""
    from celine.skills.conversations import PastConversations
    skill = PastConversations(cfg)
    a, here = await _picnic(store)
    ctx = ToolContext(conversation_id=here, turn_id="t", tool_call_id="x", store=store, config=cfg, emit=None)
    folder = home / "past-conversations"
    read = folder / f"{a}.txt"
    out = (await skill.read(ctx, a[:8])).content
    body, last = out.rsplit("\n", 1)
    assert "It opens at nine." in body and "The park opens at nine." not in body
    assert last == f"[this slice is in your box at ~/past-conversations/{a}.txt]"
    assert read.read_bytes() == body.encode()
    os.utime(read, (1_767_225_600, 1_767_225_600))          # 2026-01-01 00:00 UTC
    assert (await skill.read(ctx, a[:8])).content == out
    assert sorted(p.name for p in folder.iterdir()) == [f"{a}.txt"], "the same bytes keep no copy"

    full = (await skill.read(ctx, a[:8], tools="full")).content
    body, last = full.rsplit("\n", 1)
    assert "The park opens at nine." in body
    assert last == (f"[this slice is in your box at ~/past-conversations/{a}.txt; the slice it "
                    f"replaced is kept at ~/past-conversations/{a}@20260101T000000Z.txt]")
    assert read.read_bytes() == body.encode()
    assert (folder / f"{a}@20260101T000000Z.txt").read_bytes() == out.rsplit("\n", 1)[0].encode()

    raw = (await skill.read_tool_call(ctx, "k1")).content
    body, last = raw.rsplit("\n", 1)
    call = folder / f"{a}-call-k1.txt"
    assert last == f"[the whole call is in your box at ~/past-conversations/{a}-call-k1.txt]"
    assert call.read_bytes() == body.encode() and body.endswith("result:\nThe park opens at nine.")
    assert os.getxattr(call, "user.celine.origin") == b"example.org/park", \
        "an outside call's text is outside text to a command that reads its copy"
    assert read.read_bytes() == full.rsplit("\n", 1)[0].encode(), "a call never replaces the slice"

    names = sorted(p.name for p in folder.iterdir())
    assert (await skill.read(ctx, "nobody")).is_error
    assert (await skill.read_tool_call(ctx, "k9")).is_error
    assert sorted(p.name for p in folder.iterdir()) == names, "an error writes nothing"


async def test_a_read_too_long_for_the_room_keeps_room_for_its_box_line(home, cfg, store):
    """The line naming the box's copy comes after a slice cut to the room, and the result
    backstop still takes the result whole."""
    from celine.skills import ToolResult
    from celine.skills.conversations import PastConversations
    from celine.turns.tools import _capped
    from parts_fixtures import ROOM
    a = await conversations.create(store, "Long letter")
    await store.write(lambda c: tree.append(c, store, a, None, "user", "word " * 4000, "user"))
    ctx = ToolContext(conversation_id="x", turn_id="t", tool_call_id="x", store=store, config=cfg,
                      emit=None, max_output_tokens=ROOM)
    out = (await PastConversations(cfg).read(ctx, a[:8])).content
    assert out.endswith(f"\n[this slice is in your box at ~/past-conversations/{a}.txt]")
    assert _capped(ToolResult(content=out), {"max_output_tokens": ROOM}).content == out
    assert (home / "past-conversations" / f"{a}.txt").read_bytes() == out.rsplit("\n", 1)[0].encode()


async def test_no_shellbox_no_line_and_a_box_that_fails_says_so(cfg, store, monkeypatch):
    import httpx
    from celine.skills.conversations import PastConversations
    monkeypatch.delenv("CELINE_SHELL_URL", raising=False)
    skill = PastConversations(cfg)
    a, here = await _picnic(store)
    ctx = ToolContext(conversation_id=here, turn_id="t", tool_call_id="x", store=store, config=cfg, emit=None)
    slice_, call = (await skill.read(ctx, a[:8])).content, (await skill.read_tool_call(ctx, "k1")).content
    assert slice_.endswith("</message>") and call.endswith("The park opens at nine.")

    monkeypatch.setenv("CELINE_SHELL_URL", "http://shellbox:8770")

    async def down(*args, **kw):
        raise httpx.ConnectError("refused")
    monkeypatch.setattr(box_files, "put", down)
    assert (await skill.read(ctx, a[:8])).content == \
        slice_ + "\n[the slice did not reach your box: the shellbox is not reachable]"

    async def full(*args, **kw):
        raise RuntimeError("The home disk has 0 MB left and the file is 1 MB.")
    monkeypatch.setattr(box_files, "put", full)
    assert (await skill.read_tool_call(ctx, "k1")).content == \
        call + "\n[the call did not reach your box: The home disk has 0 MB left and the file is 1 MB.]"


def test_keep_takes_a_number_up_to_a_hundred(home):
    import httpx
    r = httpx.put(os.environ["CELINE_SHELL_URL"] + "/file", params={"path": "a.txt", "keep": "x"},
                  content=b"a", headers={"Authorization": f"Bearer {KEY}"})
    assert r.status_code == 400 and r.json()["error"] == "keep is a number from 0 to 100."
    assert not (home / "a.txt").exists()

async def test_a_list_of_paths_sent_as_one_string_still_exports_every_note(home, cfg, store):
    """The call as it arrives on the wire. `path` takes a string or a list, and while its
    schema named no type a model wrote the list as one string, so the call exported no
    note and named one with a comma in its name. The test above it passes a real list in
    Python, which is why it never saw this."""
    from celine.core.bus import EventBus
    from celine.core.cancel import Token
    from celine.skills import Registry
    from celine.skills.notebook import Notebook
    from celine.turns.runner import run_turn
    from jobs_fixtures import tool_texts, two_shot

    nb = Notebook(cfg)
    await nb.seed(store)
    cid = await conversations.create(store)
    ctx = ToolContext(conversation_id=cid, turn_id="t1", tool_call_id="c1", store=store,
                      config=cfg, emit=None)
    for name in ("review/a.md", "review/b.md"):
        await nb.write(ctx, name, "its own lines", "counts")
    registry = Registry()
    registry.add(nb)
    await user_says(store, cid, "go")
    turn = await turns.claim(store, "w")
    sent = json.dumps({"path": '["review/a.md", "review/b.md"]'})
    await run_turn(turn, store, cfg, two_shot("notebook__export", sent), EventBus(),
                   Token(turn["id"]), registry)
    said = (await tool_texts(store, cid))[-1]
    assert "review/a.md:" in said and "review/b.md:" in said, said
    assert "its own lines" in (home / "notebook-export/review/b.md").read_text()
