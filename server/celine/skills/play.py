"""Playing sandboxed games through the game helper on the Docker host (a small server outside this repo,
the "play" service). Each game runs inside its own isolated container with no network access; the helper
translates the game screen into a compact text digest, tracks nearby entities and enforces a tool-side
veto on destructive actions aimed at tame pets or allied players.

The helper's address is a service (settings/services.py); the app's key for it is <data>/keys/play.key,
whose sha256 (play.hash) the helper checks."""
from __future__ import annotations

import re
from collections.abc import AsyncIterator
from pathlib import Path, PurePosixPath
from typing import Annotated, Any
from urllib.parse import urlsplit

import anyio
import httpx

from .. import approvals as approvals_mod, attachments, vision
from ..comfyui import life
from ..core.ids import now
from ..settings import services as services_mod
from ..turns.compact import one_line
from . import ToolContext, ToolResult, described, guide, tool

SERVICE = "play"
DEFAULT_READ = 20.0         # seconds for status, games, log and stop calls
START_READ = 60.0           # seconds for starting a game container and reading turn 0
ACT_READ = 35.0             # seconds for taking one turn (above the helper's own runner cap)
UPLOAD_READ = 120.0         # seconds for streaming a ROM attachment to the helper
WAIT_MAX = 150              # longest wait the helper takes (seconds)
WAIT_READ_PAD = 20.0        # HTTP read headroom above timeout_s on wait
ROM_MAX = 64 << 20          # largest ROM upload accepted (64 MiB)
# what the user wrote while the agent played, and what its quick voice said to them on the
# couch (couch/talker.py), open the next game result (Play._heard)
GAME_STEPS = ("play__start", "play__look", "play__act", "play__wait")
HEARD_CHARS = 600
WROTE = '{user} wrote while you played: "{text}"'
QUICK = 'Your quick voice said to {user}: "{text}"'
ANSWER = ("Answer {user} in a short line of text with your next move (they read it beside "
          "your moves), then keep playing.")
# play__start's result for a game with a second seat (couch/seat.py)
PORT_1 = ("Port 1 is {user}'s, from the couch in the app on any device. The game stands still until "
          "they sit down, and play__wait returns when they do.")
COMPUTER = "the computer"     # the other side of a solo game, in its play-by-play
ROM_SYSTEMS: dict[str, str] = {
    ".gb": "GB",
    ".gbc": "GBC",
    ".gba": "GBA",
    ".nes": "NES",
    ".sfc": "SNES",
    ".smc": "SNES",
}
ROM_EXTS = frozenset(ROM_SYSTEMS)
SESSION_ID = re.compile(r"[A-Za-z0-9._-]+")
SHORT_ID = re.compile(r"[0-9a-f]{4,32}")
# a sent file's short id written the way play__list_games names the library's uploads,
# "upload:<short id>-<name>"; the library's own carry 12 characters of the ROM's sha256
SENT_AS_LISTED = re.compile(r"(?:upload:)?([0-9a-f]{8})(?:-.+)?")


def _clean_ascii_title(raw: bytes) -> str | None:
    head = raw.split(b"\x00", 1)[0]
    chars = [chr(b) for b in head if 32 <= b < 127]
    text = "".join(chars).strip()
    return text if len(text) >= 2 else None


def rom_header_title(ext: str, path: Path) -> str | None:
    """Read the internal ROM title where the system has one (GB/GBC 0x134, GBA 0xA0, SNES internal header;
    NES has none)."""
    ext = ext.lower()
    if ext == ".nes":
        return None
    try:
        size = path.stat().st_size
        with path.open("rb") as fh:
            if ext in (".gb", ".gbc"):
                if size < 0x144:
                    return None
                fh.seek(0x134)
                raw = fh.read(16)
                if len(raw) < 16:
                    return None
                return _clean_ascii_title(raw[:15] if raw[15] in (0x80, 0xC0) else raw[:16])
            if ext == ".gba":
                if size < 0xAC:
                    return None
                fh.seek(0xA0)
                raw = fh.read(12)
                return _clean_ascii_title(raw) if len(raw) == 12 else None
            if ext in (".sfc", ".smc"):
                base = 512 if size % 1024 == 512 else 0
                fallback: str | None = None
                for rel in (0x7FC0, 0xFFC0, 0x40FFC0):
                    off = base + rel
                    if off + 32 > size:
                        continue
                    fh.seek(off)
                    chunk = fh.read(32)
                    if len(chunk) < 32:
                        continue
                    title = _clean_ascii_title(chunk[:21])
                    if not title:
                        continue
                    comp = int.from_bytes(chunk[28:30], "little")
                    chk = int.from_bytes(chunk[30:32], "little")
                    if (comp ^ chk) == 0xFFFF:
                        return title
                    if fallback is None:
                        fallback = title
                return fallback
    except OSError:
        return None
    return None


def address(cfg: Any) -> str:
    return services_mod.url(cfg, SERVICE) or services_mod.default(SERVICE)


def opened(line: str, user: str) -> bool:
    """Whether `line` of a game result is one of those Play._heard opened it with."""
    return line == ANSWER.format(user=user) or any(
        line.startswith(form.split("{text}")[0].format(user=user)) for form in (WROTE, QUICK))


# a quick line not told yet, from a time on, whose messages have all landed in the turn
_TELL_SQL = ("SELECT q.id, q.text, q.at FROM quick_lines q WHERE q.conversation_id = ? AND "
             "q.told_at IS NULL AND q.at >= ? AND NOT EXISTS (SELECT 1 FROM "
             "json_each(q.intercom_ids) j JOIN intercom_deliveries d ON d.intercom_id = j.value "
             "AND d.conversation_id = q.conversation_id WHERE d.state = 'pending') ORDER BY q.at")


def told(c, cid: str, since: str) -> list[Any]:
    """The quick voice's lines of `cid` (couch/quick.py) from `since` on that the agent was not
    told yet, oldest first, each marked told. A line that answered a message still waiting
    for the turn waits too, so the agent reads the user's words before its quick voice's
    answer to them. A line from before `since` is marked told unread: it is no news."""
    rows = c.execute(_TELL_SQL, (cid, since)).fetchall()
    ids = [r["id"] for r in rows]
    c.execute(f"UPDATE quick_lines SET told_at = ? WHERE conversation_id = ? AND told_at IS NULL "
              f"AND (at < ? OR id IN ({','.join('?' * len(ids))}))", (now(), cid, since, *ids))
    return rows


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
                    params: dict[str, Any] | None = None, read: float = DEFAULT_READ,
                    content: Any = None, headers: dict[str, str] | None = None) -> dict[str, Any]:
        at = address(self.cfg)
        try:
            async with services_mod.client(self.cfg, SERVICE, read, transport=self.transport) as client:
                r = await client.request(method, at + path, json=json, params=params, content=content,
                                         headers=headers)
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

    async def _frame_stream(self, sid: str) -> AsyncIterator[bytes]:
        at = address(self.cfg)
        async with services_mod.client(self.cfg, SERVICE, 30.0, transport=self.transport) as client:
            async with client.stream("GET", f"{at}/sessions/{sid}/frame.png") as r:
                if r.status_code != 200:
                    raise HelperError(f"Frame for session #{sid} is not available.")
                async for chunk in r.aiter_bytes():
                    yield chunk

    async def _heard(self, ctx: ToolContext) -> str:
        """What the user wrote into this conversation during this turn since its last game
        step, then what its quick voice said on the couch meanwhile (couch/talker.py, each
        line once: `told`), as lines that open the next game result; it answers the user's
        in words. Mid-game a message lands as a plain line between steps and reads like an
        order: it was acted on and never answered. The message that started the turn is not
        repeated. "" for none."""
        if ctx.store is None or not ctx.conversation_id or not ctx.turn_id:
            return ""
        cid, user = ctx.conversation_id, self.cfg.user

        def fn(c) -> tuple[list[str], list[str]]:
            turn = c.execute("SELECT root_message_id, created_at FROM turns WHERE id=?",
                             (ctx.turn_id,)).fetchone()
            if turn is None:
                return [], []
            last = c.execute(
                "SELECT max(tc.started_at) FROM tool_calls tc JOIN messages m ON m.id = "
                "tc.message_id WHERE m.conversation_id=? AND tc.id <> ? AND tc.name IN "
                f"({','.join('?' * len(GAME_STEPS))})",
                (cid, ctx.tool_call_id or "", *GAME_STEPS)).fetchone()[0]
            since = max(x for x in (turn[1], last) if x)
            wrote = [WROTE.format(user=user, text=one_line(r[0], HEARD_CHARS)) for r in c.execute(
                "SELECT content FROM messages WHERE conversation_id=? AND role='user' AND "
                "author='user' AND created_at > ? AND id IS NOT ? AND trim(content) <> '' "
                "ORDER BY created_at", (cid, since, turn[0]))]
            return wrote, [QUICK.format(user=user, text=one_line(q["text"], HEARD_CHARS))
                           for q in told(c, cid, turn[1])]
        wrote, said = await ctx.store.write(fn)
        if not wrote and not said:
            return ""
        return "\n".join([*wrote, *said, *([ANSWER.format(user=user)] if wrote else [])]) + "\n\n"

    async def _with_frame(
        self,
        ctx: ToolContext,
        sid: str,
        got: dict[str, Any],
        text: str,
        *,
        display: dict[str, Any] | None = None,
    ) -> ToolResult:
        text = await self._heard(ctx) + text
        if not got.get("has_frame") or not sid or ctx.store is None:
            return ToolResult(content=text, display=display)
        turn = got.get("turn", 0)
        name = f"play-{sid}-{turn}.png"
        try:
            row = await attachments.save_stream(
                self.cfg, ctx.store, self._frame_stream(sid), name, "image/png",
                tool_call_id=ctx.tool_call_id, in_message=False,
                limit=int(self.cfg.r("max_attachment_bytes")),
            )
        except (HelperError, httpx.HTTPError) as e:
            return ToolResult(content=f"{text}\nFrame unavailable ({e}).", display=display)
        sees = await attachments.turn_sees_images(self.cfg, ctx)
        if sees:
            return ToolResult(content=text, images=[row["id"]], display=display)
        data = attachments.blob_path(self.cfg, row["sha256"]).read_bytes()
        llm = getattr(getattr(self, "app", None), "llm", None)
        said = await vision.describe(llm, data, ctx.conversation_id, ctx.turn_id, None)
        return ToolResult(content=f"{text}\nScreen: {said}", display=display)

    async def _upload_rom_attachment(self, ctx: ToolContext, ref: str, source: str | None) -> str:
        """Resolve a short attachment id, ask for approval when the agent brought it (user-attached ROMs need
        no card), and stream it to PUT /roms/<sha256> on the helper."""
        row = await life.own(self.cfg, ctx.store, ref, ctx.conversation_id)
        if isinstance(row, str):
            raise HelperError(row)
        path = attachments.blob_path(self.cfg, row["sha256"])
        if not path.is_file():
            raise HelperError(f"{row['filename']} is no longer on disk.")
        ext = PurePosixPath(row["filename"]).suffix.lower()
        if ext not in ROM_EXTS:
            allowed = ", ".join(sorted(ROM_EXTS))
            raise HelperError(f"{row['filename']} is not a supported ROM ({allowed}).")
        size = int(row["bytes"])
        if size <= 0 or size > ROM_MAX:
            raise HelperError(f"{row['filename']} is {attachments.size(size)}; ROM uploads are capped at "
                              f"{attachments.size(ROM_MAX)}.")

        # User-attached ROMs (origin starts with "upload:") need no approval card; ROMs the agent brought do.
        origin = str(row.get("origin") or "")
        if not origin.startswith("upload:"):
            src = (source or "").strip()
            if not src:
                raise HelperError(
                    "Pass source (an address or sentence saying where you got this ROM) when bringing a ROM of your own."
                )
            approvals = getattr(getattr(self, "app", None), "approvals", None)
            if approvals is None:
                raise HelperError(f"{self.cfg.user} cannot be asked right now; nothing was sent to the game helper.")
            facts: list[approvals_mod.Fact] = [
                ("File", str(row["filename"])),
                ("System", ROM_SYSTEMS[ext]),
            ]
            title = rom_header_title(ext, path)
            if title:
                facts.append(("Title", title))
            facts.append(("Size", attachments.size(size)))
            facts.append(("SHA-256", str(row["sha256"])))
            if src.startswith("https://") and " " not in src:
                facts.append(("Source", src, src))
            else:
                facts.append(("Source", src))
            no = await approvals.ask(
                "rom", ctx.conversation_id, f"play the ROM {row['filename']}",
                facts=facts, call=ctx.tool_call_id or None,
            )
            if no is not None:
                raise HelperError(no)

        async def chunks() -> AsyncIterator[bytes]:
            async with await anyio.open_file(path, "rb") as f:
                while chunk := await f.read(1 << 20):
                    yield chunk

        uploaded = await self._call(
            "PUT", f"/roms/{row['sha256']}",
            params={"ext": ext.lstrip("."), "name": row["filename"]},
            content=chunks(),
            headers={"Content-Length": str(path.stat().st_size)},
            read=UPLOAD_READ,
        )
        return str(uploaded.get("rom") or f"sha256:{row['sha256']}")

    @tool(read_only=True)
    async def list_games(self, ctx: ToolContext) -> ToolResult:
        """List the games available on the game helper and any open or recent sessions."""
        try:
            got = await self._call("GET", "/games")
        except HelperError as e:
            return ToolResult(content=str(e), is_error=True)
        allowlist = got.get("allowlist") or []
        roms = got.get("roms") or []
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
        if roms:
            lines.append("")
            lines.append("Available ROMs:")
            for r in roms:
                if isinstance(r, dict):
                    rname = r.get("rom") or "?"
                    sys_name = r.get("system") or "ROM"
                    src = r.get("source") or "dropin"
                    lines.append(f"- {rname} ({sys_name}, {src})")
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
        game: Annotated[str, "The game id from play__list_games, such as \"nethack\" or \"retro\"."],
        rom: Annotated[str | None, "For game \"retro\": a ROM name from play__list_games, or the short id of a ROM "
                                   "file (.gb, .gbc, .gba, .nes, .sfc, .smc) in this conversation as shell__send "
                                   "or an attachment gives it, such as \"3f9a0c2e\"."] = None,
        source: Annotated[str | None, "Where you got the ROM (an https link or short sentence). Required when "
                                      "bringing a ROM of your own for approval; omit for library ROMs or ROMs "
                                      "{{username}} attached."] = None,
        role: Annotated[str | None, "Optional starting role or character class, such as \"Ranger\" or \"Valkyrie\"."] = None,
        seed: Annotated[int | None, "Optional integer seed to start a fresh run on a specific layout from turn 0."] = None,
        save_id: Annotated[str | None, "Optional save id from play__list_games or play__stop to resume a saved run."] = None,
        mode: Annotated[str, "Session mode: \"solo\" (default) or \"coop\" when supported by the game."] = "solo",
        max_steps: Annotated[int | None, "Optional step cap for this session."] = None,
        max_minutes: Annotated[int | None, "Optional wall-clock minute cap for this session."] = None,
    ) -> ToolResult:
        """Start a new game session or resume a saved run inside an isolated container and return its opening state."""
        game_id = game.strip()
        body: dict[str, Any] = {"game": game_id, "mode": mode.strip() or "solo"}
        if game_id.lower() == "retro":       # Port 1 and Port 2 by name: its lines say who did what
            coop = body["mode"].lower() == "coop"
            body["players"] = [self.cfg.user, self.cfg.name] if coop else [self.cfg.name, COMPUTER]
        if save_id is not None and save_id.strip():
            cleaned_save = _clean_id(save_id)
            if cleaned_save is None:
                return ToolResult(content="save_id must contain only letters, digits, dots, hyphens or underscores.",
                                  is_error=True)
            body["save_id"] = cleaned_save
        if (rom is not None and rom.strip()) or (source is not None and source.strip()):
            if game_id.lower() != "retro":
                return ToolResult(content="rom and source are only for game \"retro\".", is_error=True)
        if rom is not None and rom.strip():
            rom_ref = rom.strip()
            short = rom_ref.lower() if SHORT_ID.fullmatch(rom_ref.lower()) else None
            if short is None and ctx.store is not None and \
                    (m := SENT_AS_LISTED.fullmatch(rom_ref.lower())) and isinstance(
                        await life.own(self.cfg, ctx.store, m[1], ctx.conversation_id), dict):
                short = m[1]
            if short is not None and ctx.store is not None:
                try:
                    rom_ref = await self._upload_rom_attachment(ctx, short, source)
                except HelperError as e:
                    return ToolResult(content=str(e), is_error=True)
            body["rom"] = rom_ref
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
        if got.get("seed") is not None and body["game"] != "retro":
            meta_parts.append(f"seed {got['seed']}")
        if got.get("resumed") and got_save:
            head = f"Resumed save #{got_save} as session #{sid} ({', '.join(meta_parts)})."
        elif got_save and got_save != sid:
            head = f"Started session #{sid} (save #{got_save}, {', '.join(meta_parts)})."
        else:
            head = f"Started session #{sid} ({', '.join(meta_parts)})."
        if got.get("coop_url"):         # the helper opened a second seat
            head += " " + PORT_1.format(user=self.cfg.user)
        return await self._with_frame(ctx, sid, got, _format_digest(got, header=head),
                                      display={"session": sid} if sid else None)

    @tool(read_only=True)
    async def look(
        self,
        ctx: ToolContext,
        session_id: Annotated[str, "The session id from play__start or play__list_games."],
    ) -> ToolResult:
        """Read the current state of a session, including a fresh local map or frame."""
        sid = _clean_id(session_id)
        if sid is None:
            return ToolResult(content="session_id is required.", is_error=True)
        try:
            got = await self._call("GET", f"/sessions/{sid}/state")
        except HelperError as e:
            return ToolResult(content=str(e), is_error=True)
        return await self._with_frame(ctx, sid, got, _format_digest(got))

    @tool(read_only=False, destructive=False, open_world=True)
    async def act(
        self,
        ctx: ToolContext,
        session_id: Annotated[str, "The session id from play__start or play__list_games."],
        action: Annotated[str, "The action to take (NetHack: \"move:e\", \"attack:nw\", \"fire:s\", \"open:n\", "
                               "\"pickup\", \"eat:f\", \"wield:a\", \"wait\", \"state\", \"more\", \"reply:y\"; "
                               "Retro: \"press:a\", \"hold:right:30\", \"combo:b+right:20\", \"seq:down,a\", "
                               "\"wait:30\", \"hold_until:right:180:change:4\", \"mash:a:60:6\", "
                               "\"watch:120:change:3\", \"stance:mash:a:6:change:3\", \"stance:idle\", "
                               "\"rules:<json>\" for standing reflexes, see the play guide)."],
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
        return await self._with_frame(ctx, sid, got, _format_digest(got))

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
            return ToolResult(content=await self._heard(ctx) + note)
        return await self._with_frame(ctx, sid, got, _format_digest(got))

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
