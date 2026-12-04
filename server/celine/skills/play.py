"""Playing sandboxed games through the game helper on the Docker host (a small server outside this repo,
the "play" service). Each game runs inside its own isolated container with no network access; the helper
translates the game screen into a compact text digest, tracks nearby entities and enforces a tool-side
veto on destructive actions aimed at tame pets or allied players.

The helper's address is a service (settings/services.py); the app's key for it is <data>/keys/play.key,
whose sha256 (play.hash) the helper checks."""
from __future__ import annotations

import re
from typing import Annotated, Any
from urllib.parse import urlsplit

import httpx

from ..settings import services as services_mod
from . import ToolContext, ToolResult, described, guide, tool

SERVICE = "play"
DEFAULT_READ = 20.0         # seconds for status, games, log and stop calls
START_READ = 60.0           # seconds for starting a game container and reading turn 0
ACT_READ = 35.0             # seconds for taking one turn (above the helper's own runner cap)
WAIT_MAX = 150              # longest wait the helper takes (seconds)
WAIT_READ_PAD = 20.0        # HTTP read headroom above timeout_s on wait
SESSION_ID = re.compile(r"[A-Za-z0-9._-]+")


def address(cfg: Any) -> str:
    return services_mod.url(cfg, SERVICE) or services_mod.default(SERVICE)


def _clean_id(session_id: str) -> str | None:
    sid = session_id.strip().lstrip("#")
    if not sid or not SESSION_ID.fullmatch(sid):
        return None
    return sid


class HelperError(Exception):
    """The helper answered with an error, or did not answer (`silent`): the sentence for the model."""

    def __init__(self, text: str, silent: bool = False):
        super().__init__(text)
        self.silent = silent


def unanswered(at: str, method: str, path: str, e: httpx.HTTPError, user: str) -> str:
    """The sentence for a call the helper did not answer: the call and httpx's error. Who can start
    the helper only when nothing took the connection."""
    said = f"The game helper at {urlsplit(at).netloc} did not answer {method} {path} ({type(e).__name__})."
    if isinstance(e, httpx.ConnectError):
        said += f" Nothing took the connection: it runs on the Docker host, and {user} can start it."
    return said


def _format_session_line(s: dict[str, Any]) -> str:
    sid = s.get("session_id") or "?"
    game = s.get("game") or "game"
    role = s.get("role")
    seed = s.get("seed")
    meta = ", ".join(part for part in (str(role) if role else "", f"seed {seed}" if seed is not None else "") if part)
    head = f"#{sid} {game}" + (f" ({meta})" if meta else "")
    status = s.get("status") or "unknown"
    step = s.get("step")
    turn = s.get("turn")
    tail = [str(status)]
    if step is not None:
        tail.append(f"step {step}")
    if turn is not None:
        tail.append(f"T:{turn}")
    if s.get("turn_owner"):
        tail.append(f"turn {s['turn_owner']}")
    return f"{head}: {', '.join(tail)}"


def _format_save_line(s: dict[str, Any]) -> str:
    save_id = s.get("save_id") or "?"
    game = s.get("game") or "game"
    meta_parts: list[str] = []
    if s.get("role"):
        meta_parts.append(str(s["role"]))
    if s.get("seed") is not None:
        meta_parts.append(f"seed {s['seed']}")
    head = f"#{save_id} {game}" + (f" ({', '.join(meta_parts)})" if meta_parts else "")
    bits: list[str] = []
    if s.get("turn") is not None:
        bits.append(f"T:{s['turn']}")
    if s.get("dlvl") is not None:
        bits.append(f"Dlvl:{s['dlvl']}")
    if s.get("hp") is not None and s.get("hpmax") is not None:
        bits.append(f"HP {s['hp']}/{s['hpmax']}")
    if s.get("steps") is not None:
        bits.append(f"{s['steps']} steps")
    return f"{head}: {', '.join(bits)}" if bits else head


def _format_digest(data: dict[str, Any], *, header: str = "") -> str:
    parts: list[str] = []
    if header:
        parts.append(header)
    digest = str(data.get("digest") or "").rstrip()
    if data.get("vetoed") and "VETO" not in digest:
        parts.append(f"VETO: {data.get('outcome') or 'action refused'}")
    if digest:
        parts.append(digest)
    summary = str(data.get("summary") or "").strip()
    if summary and summary not in digest:
        parts.append(f"Summary: {summary}")
    if not parts:
        return f"Session #{data.get('session_id') or '?'}: {data.get('status') or 'ok'}."
    return "\n".join(parts)


class Play:
    name = "play"
    guide = guide("play")
    description = described()

    def __init__(self, cfg: Any, transport: httpx.AsyncBaseTransport | None = None):
        self.cfg = cfg
        self.transport = transport      # tests: a fake helper

    async def _call(self, method: str, path: str, *, json: dict[str, Any] | None = None,
                    params: dict[str, Any] | None = None, read: float = DEFAULT_READ) -> dict[str, Any]:
        at = address(self.cfg)
        try:
            async with services_mod.client(self.cfg, SERVICE, read, transport=self.transport) as client:
                r = await client.request(method, at + path, json=json, params=params)
        except httpx.HTTPError as e:
            raise HelperError(unanswered(at, method, path, e, self.cfg.user), silent=True) from e
        if r.status_code in (401, 403):
            raise HelperError("The game helper does not take the app's key.")
        try:
            data = r.json()
        except ValueError:
            data = {}
        if r.status_code >= 400:
            err = data.get("error") if isinstance(data, dict) else None
            raise HelperError(str(err) if err else f"The game helper answered with error {r.status_code}.")
        return data if isinstance(data, dict) else {}

    @tool(read_only=True)
    async def list_games(self, ctx: ToolContext) -> ToolResult:
        """List the games available on the game helper and any open or recent sessions."""
        try:
            got = await self._call("GET", "/games")
        except HelperError as e:
            return ToolResult(content=str(e), is_error=True)
        allowlist = got.get("allowlist") or []
        saves = got.get("saves") or []
        sessions = got.get("sessions") or []
        lines: list[str] = []
        if allowlist:
            lines.append("Available games:")
            for item in allowlist:
                if isinstance(item, dict):
                    gname = item.get("game") or item.get("id") or "unknown"
                    modes = item.get("modes")
                    mode_text = f" (modes: {', '.join(str(m) for m in modes)})" if modes else ""
                    note = item.get("description") or item.get("note") or ""
                    lines.append(f"- {gname}{mode_text}" + (f": {note}" if note else ""))
                else:
                    lines.append(f"- {item}")
        else:
            lines.append("No games are enabled on the game helper.")
        if saves:
            lines.append("")
            lines.append("Resumable saves:")
            for sv in saves:
                if isinstance(sv, dict):
                    lines.append(f"- {_format_save_line(sv)}")
        if sessions:
            lines.append("")
            lines.append("Sessions:")
            for s in sessions:
                if isinstance(s, dict):
                    lines.append(f"- {_format_session_line(s)}")
        return ToolResult(content="\n".join(lines))

    @tool(read_only=False, destructive=False, open_world=True)
    async def start(
        self,
        ctx: ToolContext,
        game: Annotated[str, "The game id from play__list_games, such as \"nethack\"."],
        role: Annotated[str | None, "Optional starting role or character class, such as \"Ranger\" or \"Valkyrie\"."] = None,
        seed: Annotated[int | None, "Optional integer seed to start a fresh run on a specific layout from turn 0."] = None,
        save_id: Annotated[str | None, "Optional save id from play__list_games or play__stop to resume a saved run."] = None,
        mode: Annotated[str, "Session mode: \"solo\" (default) or \"coop\" when supported by the game."] = "solo",
        max_steps: Annotated[int | None, "Optional step cap for this session."] = None,
        max_minutes: Annotated[int | None, "Optional wall-clock minute cap for this session."] = None,
    ) -> ToolResult:
        """Start a new game session or resume a saved run inside an isolated container and return its opening state."""
        body: dict[str, Any] = {"game": game.strip(), "mode": mode.strip() or "solo"}
        if save_id is not None and save_id.strip():
            cleaned_save = _clean_id(save_id)
            if cleaned_save is None:
                return ToolResult(content="save_id must contain only letters, digits, dots, hyphens or underscores.",
                                  is_error=True)
            body["save_id"] = cleaned_save
        if role is not None and role.strip():
            body["role"] = role.strip()
        if seed is not None:
            body["seed"] = seed
        if max_steps is not None:
            body["max_steps"] = max_steps
        if max_minutes is not None:
            body["max_minutes"] = max_minutes
        try:
            got = await self._call("POST", "/sessions", json=body, read=START_READ)
        except HelperError as e:
            return ToolResult(content=str(e), is_error=True)
        sid = str(got.get("session_id") or "")
        got_save = str(got.get("save_id") or "")
        meta_parts = [str(got.get("game") or body["game"])]
        if got.get("role"):
            meta_parts.append(str(got["role"]))
        if got.get("seed") is not None:
            meta_parts.append(f"seed {got['seed']}")
        if got.get("resumed") and got_save:
            head = f"Resumed save #{got_save} as session #{sid} ({', '.join(meta_parts)})."
        elif got_save and got_save != sid:
            head = f"Started session #{sid} (save #{got_save}, {', '.join(meta_parts)})."
        else:
            head = f"Started session #{sid} ({', '.join(meta_parts)})."
        viewer = str(got.get("viewer_url") or "").strip()
        if viewer:
            head += f" Viewer: {viewer}"
        return ToolResult(content=_format_digest(got, header=head), display={"session": sid} if sid else None)

    @tool(read_only=True)
    async def look(
        self,
        ctx: ToolContext,
        session_id: Annotated[str, "The session id from play__start or play__list_games."],
    ) -> ToolResult:
        """Read the current state of a session, including a fresh local map."""
        sid = _clean_id(session_id)
        if sid is None:
            return ToolResult(content="session_id is required.", is_error=True)
        try:
            got = await self._call("GET", f"/sessions/{sid}/state")
        except HelperError as e:
            return ToolResult(content=str(e), is_error=True)
        return ToolResult(content=_format_digest(got))

    @tool(read_only=False, destructive=False, open_world=True)
    async def act(
        self,
        ctx: ToolContext,
        session_id: Annotated[str, "The session id from play__start or play__list_games."],
        action: Annotated[str, "The action to take, such as \"move:e\", \"attack:nw\", \"fire:s\", \"open:n\", "
                               "\"pickup\", \"eat:f\", \"wield:a\", \"wait\", \"more\", or \"reply:y\"."],
        reason: Annotated[str | None, "Optional short note recorded in the session log for why you chose this action."] = None,
    ) -> ToolResult:
        """Take one action in a running game session and return the resulting state (or a safety VETO if refused)."""
        sid = _clean_id(session_id)
        if sid is None:
            return ToolResult(content="session_id is required.", is_error=True)
        act_str = action.strip()
        if not act_str:
            return ToolResult(content="action is required.", is_error=True)
        body: dict[str, Any] = {"action": act_str}
        if reason is not None and reason.strip():
            body["reason"] = reason.strip()
        try:
            got = await self._call("POST", f"/sessions/{sid}/act", json=body, read=ACT_READ)
        except HelperError as e:
            return ToolResult(content=str(e), is_error=True)
        return ToolResult(content=_format_digest(got))

    @tool(read_only=True, timeout=WAIT_MAX + 30)
    async def wait(
        self,
        ctx: ToolContext,
        session_id: Annotated[str, "The session id from play__start or play__list_games."],
        timeout_s: Annotated[int, f"Seconds to wait for the game state to change (1 to {WAIT_MAX})."] = 30,
    ) -> ToolResult:
        """Long-poll for a game state change, such as waiting for a partner's turn in co-op."""
        sid = _clean_id(session_id)
        if sid is None:
            return ToolResult(content="session_id is required.", is_error=True)
        if timeout_s < 1 or timeout_s > WAIT_MAX:
            return ToolResult(content=f"timeout_s must be between 1 and {WAIT_MAX} seconds.", is_error=True)
        try:
            got = await self._call("GET", f"/sessions/{sid}/wait", params={"timeout_s": timeout_s},
                                   read=float(timeout_s) + WAIT_READ_PAD)
        except HelperError as e:
            return ToolResult(content=str(e), is_error=True)
        if not got.get("changed"):
            note = str(got.get("note") or "No state change before timeout.").strip()
            return ToolResult(content=note)
        return ToolResult(content=_format_digest(got))

    @tool(read_only=True)
    async def read_log(
        self,
        ctx: ToolContext,
        session_id: Annotated[str, "The session id from play__start or play__list_games."],
        since: Annotated[int, "Return entries with turn greater than or equal to this turn number."] = 0,
        limit: Annotated[int, "Maximum number of log entries to return (1 to 200)."] = 40,
    ) -> ToolResult:
        """Read recent turns and outcomes from a session's log."""
        sid = _clean_id(session_id)
        if sid is None:
            return ToolResult(content="session_id is required.", is_error=True)
        if since < 0:
            return ToolResult(content="since must be 0 or greater.", is_error=True)
        if limit < 1 or limit > 200:
            return ToolResult(content="limit must be between 1 and 200.", is_error=True)
        try:
            got = await self._call("GET", f"/sessions/{sid}/log", params={"since": since, "limit": limit})
        except HelperError as e:
            return ToolResult(content=str(e), is_error=True)
        game = got.get("game") or "game"
        seed = got.get("seed")
        status = got.get("status") or "unknown"
        latest = got.get("latest_turn")
        meta = ", ".join(part for part in (
            f"seed {seed}" if seed is not None else "",
            str(status),
            f"latest T:{latest}" if latest is not None else "",
        ) if part)
        lines = [f"#{sid} {game} ({meta}):"]
        entries = got.get("entries") or []
        if not entries:
            lines.append("No log entries.")
        else:
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                step = entry.get("step", "?")
                turn = entry.get("turn", "?")
                outcome = entry.get("outcome") or "ok"
                act_s = entry.get("action") or ""
                summary_line = str(entry.get("summary_line") or "").strip()
                row = f"- step {step} T:{turn} [{outcome}] {act_s}".rstrip()
                if summary_line:
                    row += f": {summary_line}"
                lines.append(row)
        return ToolResult(content="\n".join(lines))

    @tool(read_only=False, destructive=True)
    async def stop(
        self,
        ctx: ToolContext,
        session_id: Annotated[str, "The session id from play__start or play__list_games."],
        reason: Annotated[str | None, "Optional short reason for ending the session."] = None,
    ) -> ToolResult:
        """Stop a running game session and return its final summary."""
        sid = _clean_id(session_id)
        if sid is None:
            return ToolResult(content="session_id is required.", is_error=True)
        body: dict[str, Any] = {}
        if reason is not None and reason.strip():
            body["reason"] = reason.strip()
        try:
            got = await self._call("POST", f"/sessions/{sid}/stop", json=body)
        except HelperError as e:
            return ToolResult(content=str(e), is_error=True)
        summary = str(got.get("summary") or "").strip()
        if summary:
            return ToolResult(content=summary)
        return ToolResult(content=f"Stopped session #{sid} ({got.get('status') or 'closed'}).")


async def probe(cfg: Any, services: Any) -> dict[str, Any]:
    """Settings, Features: the game helper at the saved address (else the default) answers /health
    with the app's key."""
    from ..errors import agent_bad_key, agent_not_set_up, agent_unreachable, bad_key, not_set_up, unreachable_words
    saved = services_mod.url(cfg, SERVICE)
    at = saved or services_mod.default(SERVICE)
    found: dict[str, Any] = {} if saved else {"url": at}
    try:
        async with services_mod.client(cfg, SERVICE, 2.5) as client:
            r = await client.get(at + "/health")
    except httpx.HTTPError as e:
        if not saved:
            return {"state": "unset", "detail": not_set_up("the game helper"),
                    "why": agent_not_set_up("the game helper")}
        return {"state": "missing", "detail": unreachable_words("the game helper", at, e),
                "why": agent_unreachable("the game helper", at)}
    if r.status_code in (401, 403):
        return {"state": "missing", "detail": bad_key("the game helper", at),
                "why": agent_bad_key("the game helper", at), "key": True, **found}
    if r.status_code >= 400:
        return {"state": "missing", "detail": f"The game helper at {urlsplit(at).netloc} answered with error "
                                              f"{r.status_code}.", **found}
    return {"state": "ready", "detail": f"The game helper at {urlsplit(at).netloc} answers.", **found}
