"""The play skill against a fake game helper: listing games, starting a session, reading state,
taking turns, safety VETO answers, reading logs, co-op waits, stopping, error handling, the probe,
and the app's key for the helper."""
from __future__ import annotations

import json

import httpx
import pytest

from celine import keys
from celine.boot import load
from celine.settings import services as services_mod
from celine.skills import ToolContext
from celine.skills import play as play_mod
from celine.skills.play import Play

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
        ]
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
            return httpx.Response(200, json={"ok": True, "busy": False, "allowlist": ["nethack"]})
        if (method, path) == ("GET", "/games"):
            return httpx.Response(200, json={"allowlist": self.allowlist, "saves": self.saves,
                                             "sessions": self.sessions})
        if (method, path) == ("POST", "/sessions"):
            body = json.loads(request.content)
            self.posted.append(body)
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
    assert "Viewer: http://127.0.0.1:8793/view/sess01?token=tok1" in started.content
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


async def test_bad_inputs_and_helper_errors_come_through_cleanly(store, cfg):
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
