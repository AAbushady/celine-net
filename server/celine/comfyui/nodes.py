"""Custom node packs the agent asks for (request_node on the media skills): code from a GitHub repository that
runs inside ComfyUI, for what no node of ComfyUI's own and no template does.

1. The comfy helper looks at the repository (celine-comfy nodes.py, POST /nodes/look): its head commit and the
   Python packages its requirements.txt names. One already in ComfyUI is said so, with no card.
2. The user is asked inside the call (approvals, kind node), with the repository, the commit, the packages and
   the agent's reason.
3. Approved: the helper builds ComfyUI's image with the pack (POST /nodes), checks that every node of the new
   image loads and that it keeps every node the one in use has, and switches to it only then. The build is
   followed every FOLLOW seconds in the model files' task group, outside any turn, and when it ends the
   conversation gets one notice from the app: the nodes the pack brought, or why nothing changed with the end
   of what the build printed. A build the app stopped following (a restart) ends without its notice; asking
   again says the pack is in, or asks anew."""
from __future__ import annotations

import logging
import time
from typing import Any

import anyio
import httpx

from . import model_files
from .presets import ImageError
from .server import HelperRefused

log = logging.getLogger("celine.comfyui.nodes")

FOLLOW = 15.0               # seconds between looks at a build
FOLLOW_FOR = 3 * 3600.0     # how long a build is followed at most
SHOWN = 12                  # node classes a notice names
WHY_MIN = 10                # characters of a reason, at least
NOBODY = "Nothing was asked: nobody is here to approve it."


def ended(job: dict[str, Any], name: str) -> str:
    """The notice for a build that ended, ready or failed."""
    if job.get("state") == "ready":
        added = [str(x) for x in job.get("added") or []]
        more = f" and {len(added) - SHOWN} more" if len(added) > SHOWN else ""
        return (f"The ComfyUI node pack {name} is in, with {len(added)} node"
                f"{'' if len(added) == 1 else 's'}: {', '.join(added[:SHOWN])}{more}. ComfyUI "
                f"runs with them from its next start, and look_up_node shows them once it has "
                f"started on them: a preset of yours can use them.")
    lines = [str(x) for x in job.get("log") or [] if str(x).strip()][-6:]
    tail = f" The build's last lines: {' | '.join(lines)}" if lines else ""
    return (f"The ComfyUI node pack {name} was not added: {job.get('why') or 'the build failed'}"
            f"{tail} ComfyUI runs as it did.")


async def request(app, ctx, *, repo: str, why: str, preset: str = "") -> tuple[str, bool, dict]:
    """request_node: the look, the card, the build handed over (module docstring). -> (the result's text,
    whether it is an error, its display)."""
    approvals = getattr(app, "approvals", None)
    if approvals is None:
        return NOBODY, True, {}
    if len((why or "").strip()) < WHY_MIN:
        return (f"Nothing was asked: say in why what the pack does that no node or template here "
                f"does, so {app.cfg.user} can judge it."), True, {}
    try:
        pid = model_files.helper_provider(app)
        async with model_files.client(app, pid) as comfy:
            look = await comfy.node_look(repo)
    except ImageError as e:
        return str(e), True, {}
    except httpx.HTTPError as e:
        return model_files.unreachable(app, pid, e), True, {}
    name, commit = str(look["name"]), str(look["commit"])
    if look.get("installed"):
        return (f"{name} is in ComfyUI already: look_up_node shows its nodes."), False, {"node": name}
    packages = [str(x) for x in look.get("requirements") or []]
    facts: list = [("Repository", look["repo"], look["repo"]), ("Commit", commit[:12]),
                   ("Python packages", ", ".join(packages) or "none")]
    if preset.strip():
        facts.append(("For the preset", preset.strip()))
    if no := await approvals.ask("node", ctx.conversation_id, f"add the ComfyUI node pack {name}",
                                 facts=facts, why=why, call=ctx.tool_call_id or None):
        return no, True, {"node": name}
    holder = f"{ctx.conversation_id}:{ctx.tool_call_id or ''}"
    try:
        async with model_files.client(app, pid) as comfy:
            job = await comfy.node_build(str(look["repo"]), commit, holder, why.strip())
    except HelperRefused as e:
        return f"{app.cfg.user} approved it, but the comfy helper refused the build: {e}", True, \
            {"node": name}
    except (ImageError, httpx.HTTPError) as e:
        why_not = str(e) if isinstance(e, ImageError) else model_files.unreachable(app, pid, e)
        return f"{app.cfg.user} approved it, but the build did not start: {why_not}", True, \
            {"node": name}
    tg = getattr(getattr(app, "model_files", None), "tg", None)
    if tg is not None:
        tg.start_soon(follow, app, pid, str(job["id"]), name, ctx.conversation_id)
    return (f"{app.cfg.user} approved it. The comfy helper builds ComfyUI with {name} at "
            f"{commit[:12]} and checks that every node loads, which takes minutes. A message from "
            f"the app says when it is in, or why not."), False, {"node": name, "job": job["id"]}


async def follow(app, pid: str, jid: str, name: str, conversation: str) -> None:
    """The build of job `jid` looked at until it ends, then the notice."""
    end = time.monotonic() + FOLLOW_FOR
    text = (f"The build of the ComfyUI node pack {name} did not end within "
            f"{FOLLOW_FOR / 3600:.0f} hours; request_node with the same repo says whether it is in.")
    while time.monotonic() < end:
        await anyio.sleep(FOLLOW)
        try:
            async with model_files.client(app, pid) as comfy:
                job = await comfy.node_job(jid)
        except (ImageError, httpx.HTTPError):
            continue                    # a helper that restarts is looked at again next round
        if job is None:
            text = (f"The comfy helper no longer knows the build of the ComfyUI node pack {name}; "
                    f"request_node asks again.")
            break
        if job.get("state") in ("ready", "failed"):
            text = ended(job, name)
            break
    try:
        await app.intercom.send("system:app", f"agent:{conversation}", text, kind="notice")
    except Exception:
        log.exception("node pack notice failed", extra={"event": "comfyui.node_notice_failed",
                                                         "job": jid})
