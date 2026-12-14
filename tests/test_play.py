"""The play skill against a fake game helper: listing games, starting a session, reading state,
taking turns, safety VETO answers, reading logs, co-op waits, stopping, error handling, the probe,
and the app's key for the helper."""
from __future__ import annotations

import json

from types import SimpleNamespace

import httpx
import pytest

from celine import attachments, keys
from celine.boot import load
from celine.conversations import store as conversations, tree, view
from celine.core.services import Services
from celine.couch import quick
from celine.intercom import Intercom
from celine.intercom.skill import IntercomSkill
from celine.settings import services as services_mod
from celine.skills import ToolContext
from celine.skills import play as play_mod
from celine.skills.play import Play, rom_header_title

pytestmark = pytest.mark.anyio


OPENING_DIGEST = (
    "NETHACK (NLE 3.6.6) | seed:1042 | step 0/200 | time 0/60m | mode: board | turn: Ranger | hash: a1b2c3d4\n"
    "YOU: Ranger Lv1 | Dlvl:1 | HP 15/15 | Pw 2/2 | AC 7 | Gold 0 | T:1 (+0) | Hungry:no | STATUS: ok\n"
    "PASS: N:open NE:wall E:open SE:open S:open SW:open W:open NW:pet\n"
    "MSG:\n"
    "- Welcome to the dungeon!\n"
    "ENTITIES (map char | dx,dy from @):\n"
    "- [1] pet#1: little dog called Pebble (tame) at (-1,-1) d=1\n"
    "- [a] newt#1: newt (hostile) at (+2,+0) d=2\n"
    "ACTIONS: move:<dir>, attack:<dir>, fire:<dir>, open:<dir>, wait, state"
)

MOVED_DIGEST = (
    "NETHACK (NLE 3.6.6) | seed:1042 | step 1/200 | time 0/60m | mode: board | turn: Ranger | hash: e5f60718\n"
    "YOU: Ranger Lv1 | Dlvl:1 | HP 15/15 | Pw 2/2 | AC 7 | Gold 0 | T:2 (+1) | Hungry:no | STATUS: ok\n"
    "PASS: N:open NE:wall E:hostile SE:open S:open SW:open W:open NW:open\n"
    "CHANGES: moved (+1,+0)\n"
    "ENTITIES (map char | dx,dy from @):\n"
    "- [1] pet#1: little dog called Pebble (tame) at (-2,-1) d=2\n"
    "- [a] newt#1: newt (hostile) at (+1,+0) d=1\n"
    "ACTIONS: move:<dir>, attack:<dir>, fire:<dir>, wait, state"
)

VETO_DIGEST = (
    "NETHACK (NLE 3.6.6) | step 1/200 | mode: board | T:2 (+0) | VETO\n"
    "VETO: refused fire:nw because tame pet#1 (little dog called Pebble) is on the ray at (-1,-1). No turn elapsed.\n"
    "ACTIONS: move:<dir>, fire:<safe_dir>, wait, state"
)


class FakeGameHelper:
    """An in-memory game helper speaking the play helper's HTTP contract."""

    def __init__(self) -> None:
        self.seen: list[str] = []
        self.posted: list[dict] = []
        self.wait_changed = False
        self.allowlist: list[dict] = [
            {"game": "nethack", "modes": ["solo"], "description": "NetHack 3.6.6 in NLE"},
            {"game": "retro", "modes": ["solo", "coop"], "description": "Libretro consoles"},
        ]
        self.roms: list[dict] = [
            {"rom": "demo-quest.gb", "system": "GB", "source": "dropin", "bytes": 32768},
        ]
        self.uploads: list[dict] = []
        self.saves: list[dict] = [
            {"save_id": "save01", "game": "nethack", "role": "Ranger", "seed": 1042,
             "status": "active", "steps": 12, "turn": 9, "dlvl": 1, "hp": 14, "hpmax": 15},
        ]
        self.sessions: list[dict] = [
            {"session_id": "sess01", "game": "nethack", "role": "Ranger", "seed": 1042,
             "status": "running", "step": 1, "turn": 2},
        ]

    def __call__(self, request: httpx.Request) -> httpx.Response:
        method, path = request.method, request.url.path
        self.seen.append(f"{method} {path}?{request.url.query.decode()}")
        assert request.headers["authorization"].startswith("Bearer ")

        if (method, path) == ("GET", "/health"):
            return httpx.Response(200, json={"ok": True, "busy": False, "allowlist": ["nethack", "retro"]})
        if (method, path) == ("GET", "/games"):
            return httpx.Response(200, json={"allowlist": self.allowlist, "roms": self.roms,
                                             "saves": self.saves, "sessions": self.sessions})
        if method == "PUT" and path.startswith("/roms/"):
            sha = path.rsplit("/", 1)[1]
            data = request.read()
            ext = request.url.params.get("ext") or "gb"
            name = request.url.params.get("name") or "rom.gb"
            self.uploads.append({"sha": sha, "ext": ext, "name": name, "data": data})
            return httpx.Response(201, json={"rom": f"upload:{sha[:12]}-{name}", "sha256": sha, "system": ext.upper()})
        if (method, path) == ("GET", "/sessions/retro01/frame.png"):
            return httpx.Response(200, content=b"\x89PNG retro frame", headers={"content-type": "image/png"})
        if (method, path) == ("POST", "/sessions"):
            body = json.loads(request.content)
            self.posted.append(body)
            if body.get("game") == "retro":
                coop = body.get("mode") == "coop"
                return httpx.Response(201, json={
                    "session_id": "retro01",
                    "save_id": body.get("save_id") or "retro01",
                    "resumed": bool(body.get("save_id")),
                    "status": "running",
                    "game": "retro",
                    "rom": body.get("rom"),
                    "system": "GBA",
                    "role": f"GBA:{body.get('rom')}",
                    "step": 0,
                    "turn": 30,
                    "state_hash": "11223344",
                    "has_frame": True,
                    "viewer_url": "http://127.0.0.1:8793/view/retro01?token=vtok",
                    "coop_url": "http://127.0.0.1:8793/coop/retro01?token=ctok" if coop else None,
                    "digest": "RETRO (GBA / mGBA) | step 0/200 | mode: coop | frame: 30 | hash: 11223344",
                })
            if body.get("game") != "nethack":
                return httpx.Response(400, json={"error": f"game {body.get('game')!r} is not in the allowlist."})
            resumed = bool(body.get("save_id"))
            save_id = body.get("save_id") or "sess01"
            return httpx.Response(201, json={
                "session_id": "sess02" if resumed else "sess01",
                "save_id": save_id,
                "resumed": resumed,
                "status": "running",
                "game": "nethack",
                "role": body.get("role") or "Ranger",
                "seed": body.get("seed") if body.get("seed") is not None else 1042,
                "step": 0,
                "turn": 9 if resumed else 1,
                "steps_left": 200,
                "minutes_left": 60,
                "state_hash": "a1b2c3d4",
                "viewer_url": "http://127.0.0.1:8793/view/sess01?token=tok1",
                "save_snapshot": "/saves/save01/snapshots/1" if resumed else None,
                "digest": MOVED_DIGEST if resumed else OPENING_DIGEST,
            })
        if (method, path) == ("GET", "/sessions/sess01/state"):
            return httpx.Response(200, json={
                "session_id": "sess01",
                "status": "running",
                "step": 1,
                "turn": 2,
                "state_hash": "e5f60718",
                "digest": MOVED_DIGEST,
            })
        if (method, path) == ("POST", "/sessions/sess01/act"):
            body = json.loads(request.content)
            self.posted.append(body)
            action = body.get("action")
            if action == "fire:nw":
                return httpx.Response(200, json={
                    "session_id": "sess01",
                    "status": "running",
                    "step": 1,
                    "turn": 2,
                    "turn_delta": 0,
                    "state_hash": "e5f60718",
                    "outcome": "veto",
                    "vetoed": True,
                    "digest": VETO_DIGEST,
                })
            if action == "move:e":
                return httpx.Response(200, json={
                    "session_id": "sess01",
                    "status": "running",
                    "step": 1,
                    "turn": 2,
                    "turn_delta": 1,
                    "state_hash": "e5f60718",
                    "outcome": "ok",
                    "vetoed": False,
                    "digest": MOVED_DIGEST,
                })
            return httpx.Response(400, json={"error": f"unknown action: {action}"})
        if (method, path) == ("GET", "/sessions/sess01/wait"):
            if not self.wait_changed:
                return httpx.Response(200, json={"changed": False, "note": "No change before timeout."})
            return httpx.Response(200, json={
                "changed": True,
                "status": "running",
                "step": 2,
                "turn": 3,
                "state_hash": "e5f60718",
                "digest": MOVED_DIGEST,
            })
        if (method, path) == ("GET", "/sessions/sess01/log"):
            return httpx.Response(200, json={
                "session_id": "sess01",
                "game": "nethack",
                "seed": 1042,
                "status": "running",
                "latest_turn": 2,
                "entries": [
                    {"step": 1, "turn": 2, "action": "move:e", "outcome": "ok",
                     "state_hash": "e5f60718", "summary_line": "moved (+1,+0)"},
                    {"step": 1, "turn": 2, "action": "fire:nw", "outcome": "veto",
                     "state_hash": "e5f60718", "summary_line": "refused fire:nw near pet#1"},
                ],
            })
        if (method, path) == ("POST", "/sessions/sess01/stop"):
            body = json.loads(request.content)
            self.posted.append(body)
            return httpx.Response(200, json={
                "session_id": "sess01",
                "status": "closed",
                "steps": 1,
                "minutes": 0,
                "turn": 2,
                "outcome": "stopped",
                "save_snapshot": None,
                "summary": "nethack (Ranger, seed:1042) closed after 1 steps, 0m, T:2 (finished run).",
            })
        return httpx.Response(404, json={"error": "Session not found."})


@pytest.fixture
def cfg():
    return load()


def _ctx(store, cfg, cid="c1") -> ToolContext:
    async def emit(*_a, **_k):
        return None
    return ToolContext(conversation_id=cid, turn_id="t1", tool_call_id="call1", store=store, config=cfg,
                       emit=emit, max_output_tokens=8000)


def _play(cfg, helper) -> Play:
    return Play(cfg, transport=httpx.MockTransport(helper))


async def test_games_start_state_act_veto_log_wait_and_stop(store, cfg):
    h = FakeGameHelper()
    p = _play(cfg, h)
    ctx = _ctx(store, cfg)

    listed = await p.list_games(ctx)
    assert not listed.is_error
    assert "- nethack (modes: solo): NetHack 3.6.6 in NLE" in listed.content
    assert "Resumable saves:" in listed.content
    assert "#save01 nethack (Ranger, seed 1042): T:9, Dlvl:1, HP 14/15, 12 steps" in listed.content
    assert "#sess01 nethack (Ranger, seed 1042): running, step 1, T:2" in listed.content

    started = await p.start(ctx, "nethack", role="Ranger", seed=1042, max_steps=100)
    assert not started.is_error
    assert started.display == {"session": "sess01"}
    assert started.content.startswith("Started session #sess01 (nethack, Ranger, seed 1042).")
    assert "Viewer" not in started.content and "tok1" not in started.content
    assert "little dog called Pebble" in started.content
    assert h.posted[-1] == {"game": "nethack", "mode": "solo", "role": "Ranger", "seed": 1042, "max_steps": 100}

    resumed = await p.start(ctx, "nethack", save_id="#save01")
    assert not resumed.is_error
    assert resumed.display == {"session": "sess02"}
    assert resumed.content.startswith("Resumed save #save01 as session #sess02 (nethack, Ranger, seed 1042).")
    assert h.posted[-1] == {"game": "nethack", "mode": "solo", "save_id": "save01"}

    st = await p.look(ctx, "#sess01")
    assert not st.is_error and "CHANGES: moved (+1,+0)" in st.content
    assert "GET /sessions/sess01/state?" in h.seen

    moved = await p.act(ctx, "sess01", "move:e", reason="approach newt")
    assert not moved.is_error and "T:2 (+1)" in moved.content
    assert h.posted[-1] == {"action": "move:e", "reason": "approach newt"}

    vetoed = await p.act(ctx, "sess01", "fire:nw")
    assert not vetoed.is_error
    assert "VETO: refused fire:nw" in vetoed.content and "pet#1" in vetoed.content

    logged = await p.read_log(ctx, "sess01", since=1, limit=10)
    assert not logged.is_error
    assert "#sess01 nethack (seed 1042, running, latest T:2):" in logged.content
    assert "- step 1 T:2 [ok] move:e: moved (+1,+0)" in logged.content
    assert "- step 1 T:2 [veto] fire:nw: refused fire:nw near pet#1" in logged.content
    assert "GET /sessions/sess01/log?since=1&limit=10" in h.seen

    no_change = await p.wait(ctx, "sess01", timeout_s=5)
    assert not no_change.is_error and no_change.content == "No change before timeout."
    assert "GET /sessions/sess01/wait?timeout_s=5" in h.seen

    h.wait_changed = True
    changed = await p.wait(ctx, "sess01", timeout_s=5)
    assert not changed.is_error and "CHANGES: moved (+1,+0)" in changed.content

    stopped = await p.stop(ctx, "sess01", reason="finished run")
    assert not stopped.is_error
    assert stopped.content == "nethack (Ranger, seed:1042) closed after 1 steps, 0m, T:2 (finished run)."
    assert h.posted[-1] == {"reason": "finished run"}


async def test_what_the_user_writes_while_it_plays_opens_the_next_game_result(store, cfg):
    """A message that lands mid-game opens the next game result with the ask to answer in
    words; the message that started the turn is not repeated, nor one already shown."""
    cfg.user = "Sam"
    cid = await conversations.create(store, "Game night")
    p = _play(cfg, FakeGameHelper())

    def start(c):
        m = tree.append(c, store, cid, None, "user", "Play a round!", "user")
        c.execute("UPDATE messages SET created_at='2026-10-01T20:00:00.000+00:00' WHERE id=?",
                  (m["id"],))
        tid = tree.queue_turn(c, store, cid, m["id"])[0]
        c.execute("UPDATE turns SET created_at='2026-10-01T20:00:01.000+00:00' WHERE id=?", (tid,))
        return tid, m["id"]
    turn, root = await store.write(start)
    ctx = ToolContext(conversation_id=cid, turn_id=turn, tool_call_id="call1", store=store,
                      config=cfg, emit=None, max_output_tokens=8000)
    first = await p.act(ctx, "sess01", "move:e")
    assert "wrote while you played" not in first.content, "the turn's own message"

    def land(c, text: str, at: str, call: str | None = None):
        m = tree.append(c, store, cid, root, "user", text, "user")
        c.execute("UPDATE messages SET created_at=? WHERE id=?", (f"2026-10-01T{at}.000+00:00", m["id"]))
        if call:        # the game step that already showed it
            a = tree.append(c, store, cid, m["id"], "assistant", "", "model")
            c.execute("INSERT INTO tool_calls(id, message_id, name, arguments, state, started_at) "
                      "VALUES(?,?,?,?,?,?)", (call, a["id"], "play__act", "{}", "ok",
                                               f"2026-10-01T{at[:-2]}59.000+00:00"))
    await store.write(lambda c: land(c, "you got this", "20:01:00"))
    heard = await p.act(ctx, "sess01", "move:e")
    assert heard.content.startswith(
        'Sam wrote while you played: "you got this"\nAnswer Sam in a short line of text with '
        "your next move (they read it beside your moves), then keep playing.\n\n")
    await store.write(lambda c: land(c, "shown already", "20:02:00", call="seen1"))
    again = await p.act(ctx, "sess01", "move:e")
    assert "wrote while you played" not in again.content
    p = _play(cfg, FakeGameHelper())
    ctx = _ctx(store, cfg)

    bad_game = await p.start(ctx, "chess")
    assert bad_game.is_error and "not in the allowlist" in bad_game.content

    bad_save = await p.start(ctx, "nethack", save_id="../bad")
    assert bad_save.is_error and "save_id" in bad_save.content

    bad_id = await p.look(ctx, "../escape")
    assert bad_id.is_error and bad_id.content == "session_id is required."

    bad_wait = await p.wait(ctx, "sess01", timeout_s=999)
    assert bad_wait.is_error and "between 1 and 150" in bad_wait.content

    bad_log = await p.read_log(ctx, "sess01", since=-1)
    assert bad_log.is_error and "0 or greater" in bad_log.content

    def down(request):
        raise httpx.ConnectError("refused", request=request)

    out = await Play(cfg, transport=httpx.MockTransport(down)).list_games(ctx)
    assert out.is_error and out.content.endswith(
        "did not answer GET /games (ConnectError). Nothing took the connection: it runs on the Docker host, "
        f"and {cfg.user} can start it."
    ), out.content

    def slow(request):
        raise httpx.ReadTimeout("timed out", request=request)

    timed = await Play(cfg, transport=httpx.MockTransport(slow)).look(ctx, "sess01")
    assert timed.is_error and "ReadTimeout" in timed.content and "can start it" not in timed.content

    for code in (401, 403):
        denied = await Play(cfg, transport=httpx.MockTransport(lambda _r, c=code: httpx.Response(c))).list_games(ctx)
        assert denied.is_error and denied.content == "The game helper does not take the app's key."


async def test_probe_states_and_play_key_generation(cfg, monkeypatch, tmp_path):
    assert services_mod.DEFAULTS["play"] == "http://host.docker.internal:8793"
    assert services_mod.ENV["play"] == "CELINE_PLAY_URL"

    written = keys.ensure(tmp_path / "var")
    assert "play.key" in written or (tmp_path / "var" / "keys" / "play.key").exists()
    key = keys.read(tmp_path / "var", "play")
    assert keys.key_hash(tmp_path / "var", "play") == keys.sha256(key)

    real_client = httpx.AsyncClient

    def _patch(handler):
        class Client(real_client):
            def __init__(self, *a, **kw):
                kw["transport"] = httpx.MockTransport(handler)
                super().__init__(*a, **kw)
        monkeypatch.setattr(httpx, "AsyncClient", Client)

    # 1. Unset (no saved URL, helper unreachable)
    cfg.settings.services.pop("play", None)
    monkeypatch.delenv("CELINE_PLAY_URL", raising=False)
    _patch(lambda r: (_ for _ in ()).throw(httpx.ConnectError("refused", request=r)))
    got = await play_mod.probe(cfg, None)
    assert got["state"] == "unset"

    # 2. Ready (answers 200 on /health)
    calls: list[tuple[str, str]] = []
    _patch(lambda r: (calls.append((r.url.path, r.headers.get("authorization", ""))), httpx.Response(200))[1])
    got = await play_mod.probe(cfg, None)
    assert got["state"] == "ready" and got["url"] == "http://host.docker.internal:8793"
    assert calls == [("/health", f"Bearer {keys.read(cfg.data_dir, 'play')}")]

    # 3. Bad key (401 and 403)
    for code in (401, 403):
        _patch(lambda _r, c=code: httpx.Response(c))
        got = await play_mod.probe(cfg, None)
        assert got["state"] == "missing" and got.get("key") is True

    # 4. Helper error (500)
    _patch(lambda _r: httpx.Response(500))
    got = await play_mod.probe(cfg, None)
    assert got["state"] == "missing" and "error 500" in got["detail"]

    # 5. Saved URL unreachable -> missing (not unset)
    cfg.settings.services["play"] = {"url": "http://127.0.0.1:8793"}
    _patch(lambda r: (_ for _ in ()).throw(httpx.ConnectError("refused", request=r)))
    got = await play_mod.probe(cfg, None)
    assert got["state"] == "missing" and "url" not in got


def test_rom_header_title_reads_gb_gba_snes_and_skips_nes(tmp_path):
    # GB / GBC title at 0x134 (with GBC flag 0x80 at 0x143)
    gb = bytearray(0x200)
    gb[0x134 : 0x134 + 11] = b"POCKET_DEMO"
    gb[0x143] = 0x80
    gb_p = tmp_path / "demo.gbc"
    gb_p.write_bytes(gb)
    assert rom_header_title(".gbc", gb_p) == "POCKET_DEMO"

    # GBA title at 0xA0 (12 bytes)
    gba = bytearray(0x100)
    gba[0xA0 : 0xA0 + 10] = b"STAR_QUEST"
    gba_p = tmp_path / "quest.gba"
    gba_p.write_bytes(gba)
    assert rom_header_title(".gba", gba_p) == "STAR_QUEST"

    # SNES LoROM internal header with 512-byte copier header + valid complement/checksum
    snes = bytearray(512 + 0x8000)
    off = 512 + 0x7FC0
    snes[off : off + 13] = b"HARBOR_KNIGHT"
    snes[off + 28 : off + 30] = (0x1234).to_bytes(2, "little")
    snes[off + 30 : off + 32] = (0x1234 ^ 0xFFFF).to_bytes(2, "little")
    snes_p = tmp_path / "knight.smc"
    snes_p.write_bytes(snes)
    assert rom_header_title(".smc", snes_p) == "HARBOR_KNIGHT"

    # NES has no internal title header
    nes_p = tmp_path / "hopper.nes"
    nes_p.write_bytes(b"NES\x1a" + b"\x00" * 64)
    assert rom_header_title(".nes", nes_p) is None


async def test_retro_rom_upload_approval_card_user_bypass_and_frame_attachment(store, cfg, monkeypatch):
    # Build a synthetic GBA ROM with header title "POCKET_Q" at 0xA0
    gba_bytes = bytearray(0x100)
    gba_bytes[0xA0 : 0xA0 + 8] = b"POCKET_Q"

    await store.write(lambda c: (
        c.execute("INSERT INTO conversations(id, title, created_at, updated_at) VALUES('c1', 't', 'x', 'x')"),
        c.execute("INSERT INTO messages(id, conversation_id, role, author, content, created_at) "
                  "VALUES('m_user', 'c1', 'user', 'user', 'try this rom', 'x')"),
        c.execute("INSERT INTO media_batches(id, kind, state, items, created_at) "
                  "VALUES('b1', 'music', 'done', '[]', 'x')"),
    ))
    rom_row = await attachments.save_generated(
        cfg, store, bytes(gba_bytes), "pocket-quest.gba", "application/octet-stream", None,
        in_message=False, batch_id="b1",
    )
    bad_row = await attachments.save_generated(
        cfg, store, b"MZ-NOT-A-ROM", "nope.exe", "application/octet-stream", None,
        in_message=False, batch_id="b1",
    )
    # A ROM attached directly by the user on a user message (origin starts with "upload:")
    user_gb = bytearray(0x200)
    user_gb[0x134 : 0x134 + 8] = b"USER_ROM"
    user_row = await attachments.save_generated(
        cfg, store, bytes(user_gb), "user-game.gb", "application/octet-stream", None, in_message=True,
    )
    await store.write(lambda c: c.execute(
        "UPDATE attachments SET message_id = 'm_user' WHERE id = ?", (user_row["id"],)))

    saved_frames: list[tuple[str, str]] = []

    async def sees(_cfg, _ctx):
        return True

    async def keep(_cfg, _store, chunks, name, media, **kw):
        data = b"".join([c async for c in chunks])
        assert data.startswith(b"\x89PNG") and media == "image/png" and kw["in_message"] is False
        saved_frames.append((name, media))
        return {"id": f"img{len(saved_frames)}", "sha256": "s"}

    monkeypatch.setattr(attachments, "turn_sees_images", sees)
    monkeypatch.setattr(attachments, "save_stream", keep)

    asked: list[dict] = []
    decision = {"reply": f"{cfg.user} denied it; nothing was done."}

    class FakeApprovals:
        async def ask(self, kind, conversation, action, *, facts=(), call=None, **_kw):
            asked.append({"kind": kind, "conversation": conversation, "action": action, "facts": list(facts),
                          "call": call})
            return decision["reply"]

    h = FakeGameHelper()
    p = _play(cfg, h)
    p.app = SimpleNamespace(approvals=FakeApprovals())
    ctx = _ctx(store, cfg)

    listed = await p.list_games(ctx)
    assert "Available ROMs:" in listed.content
    assert "- demo-quest.gb (GB, dropin)" in listed.content

    # 1. Unsupported ROM extension refused locally before card or helper
    refused = await p.start(ctx, "retro", rom=bad_row["id"][:8], source="https://example.org/nope")
    assert refused.is_error and "not a supported ROM" in refused.content
    assert asked == [] and h.uploads == []

    # 2. Agent-brought ROM without source refused before card
    no_src = await p.start(ctx, "retro", rom=rom_row["id"][:8])
    assert no_src.is_error and "source" in no_src.content
    assert asked == [] and h.uploads == []

    # 3. Agent-brought ROM denied -> card had filename, system, title, size, sha256, source; nothing uploaded!
    denied = await p.start(ctx, "retro", rom=rom_row["id"][:8], source="https://homebrew.example/pocket-quest")
    assert denied.is_error and denied.content == f"{cfg.user} denied it; nothing was done."
    assert len(asked) == 1 and h.uploads == []
    card = asked[0]
    assert card["kind"] == "rom" and card["action"] == "play the ROM pocket-quest.gba"
    fact_map = {f[0]: f for f in card["facts"]}
    assert fact_map["File"][1] == "pocket-quest.gba"
    assert fact_map["System"][1] == "GBA"
    assert fact_map["Title"][1] == "POCKET_Q"
    assert fact_map["SHA-256"][1] == rom_row["sha256"]
    assert fact_map["Source"] == ("Source", "https://homebrew.example/pocket-quest",
                                  "https://homebrew.example/pocket-quest")

    # 4. Agent-brought ROM approved -> streams to PUT /roms/<sha256>, starts co-op, attaches frame.png
    decision["reply"] = None
    started = await p.start(ctx, "retro", rom=rom_row["id"][:8],
                            source="https://homebrew.example/pocket-quest", mode="coop")
    assert not started.is_error
    assert len(asked) == 2 and len(h.uploads) == 1
    assert h.uploads[0]["ext"] == "gba" and h.uploads[0]["data"] == bytes(gba_bytes)
    assert started.content.startswith(
        f"Started session #retro01 (retro, GBA:upload:{rom_row['sha256'][:12]}-pocket-quest.gba). "
        f"Port 1 is {cfg.user}'s, from the couch in the app on any device. The game stands still "
        "until they sit down, and play__wait returns when they do.\n")
    assert "127.0.0.1" not in started.content and "ctok" not in started.content
    assert h.posted[-1]["players"] == [cfg.user, cfg.name], "the game's lines say who did what"
    assert started.images == ["img1"]
    assert saved_frames == [("play-retro01-30.png", "image/png")]

    # 5. User-attached ROM -> uploads directly with NO approval card!
    user_started = await p.start(ctx, "retro", rom=user_row["id"][:8], mode="solo")
    assert not user_started.is_error and "Port 1" not in user_started.content
    assert len(asked) == 2, "user-attached ROM must not show an approval card"
    assert len(h.uploads) == 2 and h.uploads[1]["ext"] == "gb"

    # 6. rom or source with a non-retro game is refused before any approval card or upload
    wrong_game = await p.start(ctx, "nethack", rom=rom_row["id"][:8], source="https://homebrew.example/pocket-quest")
    assert wrong_game.is_error and "only for game \"retro\"" in wrong_game.content
    assert len(asked) == 2 and len(h.uploads) == 2

    # 7. A sent file's short id written like the library's uploads is that file; a library name passes on
    short = user_row["id"][:8]
    for shape in (f"upload:{short}-user-game.gb", f"{short}-user-game.gb", f"upload:{short}"):
        again = await p.start(ctx, "retro", rom=shape)
        assert not again.is_error, shape
        assert h.posted[-1]["rom"] == f"upload:{user_row['sha256'][:12]}-user-game.gb"
    assert len(h.uploads) == 5 and len(asked) == 2
    await p.start(ctx, "retro", rom="upload:0123456789ab-other.gb")
    assert h.posted[-1]["rom"] == "upload:0123456789ab-other.gb" and len(h.uploads) == 5


async def test_intercom_self_sent_rom_still_requires_approval_card(store, cfg):
    """A ROM saved by an agent call and delivered back via intercom__send(to='me') lands on a
    role='user' message with author='intercom' and must still ask for the approval card."""
    cid = await conversations.create(store, "rom-test")
    # Save a ROM on an agent tool call in this conversation
    mid = await tree.start_assistant_message(store, cid, None, "turn1")
    await store.write(lambda c: c.execute(
        "INSERT INTO tool_calls(id, message_id, name, arguments, state) VALUES('tc1', ?, 'web__fetch', '{}', 'ok')",
        (mid,),
    ))
    gb = bytearray(0x200)
    gb[0x134 : 0x134 + 9] = b"SELF_SENT"
    saved = await attachments.save_generated(
        cfg, store, bytes(gb), "self-sent.gb", "application/octet-stream", "tc1",
        in_message=False,
    )

    # Carry that ROM to "me" over intercom: draft_of copies it onto a role='user', author='intercom' message
    intercom_skill = IntercomSkill(cfg)
    intercom_skill.app = Services(intercom=Intercom(store))
    ic_ctx = _ctx(store, cfg, cid=cid)
    sent = await intercom_skill.send(ic_ctx, to="me", text="carrying my rom", attachments=[saved["id"][:8]])
    assert not sent.is_error, sent.content

    snap = await view.snapshot(store, cid)
    delivered_msgs = [m for m in snap["messages"] if m["role"] == "user" and m.get("attachments")]
    assert len(delivered_msgs) == 1
    assert delivered_msgs[0]["author"] == "intercom"
    copy_id = delivered_msgs[0]["attachments"][0]["id"]
    assert copy_id != saved["id"]

    # Attempting play__start on the delivered copy's id must NOT skip the approval card
    asked: list[dict] = []

    class DenyApprovals:
        async def ask(self, kind, conversation, action, *, facts=(), call=None, **_kw):
            asked.append({"kind": kind, "action": action, "facts": list(facts)})
            return f"{cfg.user} denied it; nothing was done."

    h = FakeGameHelper()
    p = _play(cfg, h)
    p.app = SimpleNamespace(approvals=DenyApprovals())
    ctx = _ctx(store, cfg, cid=cid)

    no_src = await p.start(ctx, "retro", rom=copy_id[:8])
    assert no_src.is_error and "source" in no_src.content
    assert asked == [] and h.uploads == []

    denied = await p.start(ctx, "retro", rom=copy_id[:8], source="https://homebrew.example/self-sent")
    assert denied.is_error and denied.content == f"{cfg.user} denied it; nothing was done."
    assert len(asked) == 1 and asked[0]["kind"] == "rom"
    assert h.uploads == []


async def test_the_next_game_result_lists_what_its_quick_voice_said_once(store, cfg):
    """A line of its quick voice (couch/talker.py) opens the next game result as its quick
    voice's words, in time order with what the user wrote, once; a line from before the turn
    is no news. Only the user's own words ask for an answer."""
    cfg.user = "Sam"
    cid = await conversations.create(store, "Game night")
    p = _play(cfg, FakeGameHelper())

    def start(c):
        m = tree.append(c, store, cid, None, "user", "Play a round!", "user")
        c.execute("UPDATE messages SET created_at='2026-10-01T20:00:00.000+00:00' WHERE id=?",
                  (m["id"],))
        tid = tree.queue_turn(c, store, cid, m["id"])[0]
        c.execute("UPDATE turns SET created_at='2026-10-01T20:00:01.000+00:00' WHERE id=?", (tid,))
        quick.add(c, cid, "An old line.", "2026-10-01T19:00:00.000+00:00", "message")
        quick.add(c, cid, "Ha, that was close.", "2026-10-01T20:00:30.000+00:00", "round")
        return tid, m["id"]
    turn, root = await store.write(start)
    ctx = ToolContext(conversation_id=cid, turn_id=turn, tool_call_id="call1", store=store,
                      config=cfg, emit=None, max_output_tokens=8000)
    first = await p.act(ctx, "sess01", "move:e")
    assert first.content.startswith('Your quick voice said to Sam: "Ha, that was close."\n\n')
    assert "An old line." not in first.content and "Answer Sam" not in first.content

    def land(c):
        m = tree.append(c, store, cid, root, "user", "Did you see that?", "user")
        c.execute("UPDATE messages SET created_at='2026-10-01T20:01:00.000+00:00' WHERE id=?",
                  (m["id"],))
        quick.add(c, cid, "I did, wow.", "2026-10-01T20:01:02.000+00:00", "message")
    await store.write(land)
    heard = await p.act(ctx, "sess01", "move:e")
    assert heard.content.startswith(
        'Sam wrote while you played: "Did you see that?"\n'
        'Your quick voice said to Sam: "I did, wow."\n'
        "Answer Sam in a short line of text with your next move (they read it beside your "
        "moves), then keep playing.\n\n")

    def shown(c):       # the game step that showed them
        a = tree.append(c, store, cid, root, "assistant", "", "model")
        c.execute("INSERT INTO tool_calls(id, message_id, name, arguments, state, started_at) "
                  "VALUES('seen2', ?, 'play__act', '{}', 'ok', '2026-10-01T20:01:30.000+00:00')",
                  (a["id"],))
    await store.write(shown)
    again = await p.act(ctx, "sess01", "move:e")
    assert "quick voice" not in again.content and "wrote while you played" not in again.content

    # a line that answered a message still waiting for the turn waits with it
    sent = await Intercom(store).send("user", f"agent:{cid}", "Left or right?")
    assert sent is not None and sent["message_id"] is None
    await store.write(lambda c: quick.add(c, cid, "Left, always left.",
                                          "2026-10-01T20:02:05.000+00:00", "message",
                                          intercom_ids=[sent["intercom_id"]]))
    held = await p.act(ctx, "sess01", "move:e")
    assert "quick voice" not in held.content

    def landed(c):
        c.execute("UPDATE intercom_deliveries SET state='delivered' WHERE intercom_id=?",
                  (sent["intercom_id"],))
        m = tree.append(c, store, cid, root, "user", "Left or right?", "user")
        c.execute("UPDATE messages SET created_at='2026-10-01T20:02:10.000+00:00' WHERE id=?",
                  (m["id"],))
    await store.write(landed)
    answered = await p.act(ctx, "sess01", "move:e")
    assert answered.content.startswith(
        'Sam wrote while you played: "Left or right?"\n'
        'Your quick voice said to Sam: "Left, always left."\nAnswer Sam ')
    told = await store.read(lambda c: [r[0] for r in c.execute(
        "SELECT told_at FROM quick_lines WHERE conversation_id=?", (cid,))])
    assert len(told) == 4 and all(told)


