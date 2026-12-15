"""ComfyUI's own workflow templates, for presets of the agent's: the index to choose one from, and one template
turned into the API format a preset holds.

The comfy helper keeps the templates of ComfyUI's image (celine-comfy, templates.py): GET /templates/index.json
lists each template with its title, description, tags, models and the files it reads and saves, and GET
/templates/<name>.json gives one as ComfyUI's page draws it, a graph of nodes and links with each node's widget
values as a bare list. `api` turns that into {id: {class_type, inputs}} with what ComfyUI says of its nodes
(/object_info): each widget value is named by the node's inputs in their order, a subgraph's nodes come out
under its node's id ("340:286"), with what goes in and out of it wired through (a value its node shows as an
inner node's widget reaches every input it feeds with that widget's value), and what only the page draws
goes: notes, reroutes (their links pass through), the page's own primitives (their value goes into what they
feed), the page's views (PAGE_VIEWS, named in `left_out`), nodes that are off (mode 2) and nodes bypassed
(mode 4: what feeds one goes on to what it fed, by type).
What it could not place is said, not guessed, a linked input left without a value too. Only templates that run
on this machine are listed: none of ComfyUI's paid cloud nodes."""
from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from typing import Any

from . import presets as presets_mod, server as server_mod
from .presets import ImageError

TTL = 3600.0                            # seconds the index is reused
SHOWN = 30                              # templates one listing shows at most
WIDGETS = ("INT", "FLOAT", "STRING", "BOOLEAN", "COMBO")
# the values the page saves after some widgets: a seed's "after generate", an upload button, a player
EXTRAS = ("fixed", "randomize", "increment", "decrement", "image", "video", "audio", None)
PAGE_ONLY = ("Note", "MarkdownNote", "Reroute", "PrimitiveNode")
PAGE_VIEWS = ("ImageCompare", "PreviewAny")     # nodes that show something on the page and make nothing
KINDS = {"images": ("image",), "music": ("audio",), "video": ("video",)}
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,160}")
_index: dict[str, tuple[float, list[dict[str, Any]]]] = {}


# ---- the index ------------------------------------------------------------------------------------------------

async def _get(comfy: server_mod.Comfy, path: str) -> Any:
    r = await comfy.client.get(f"{comfy.url}{path}")
    if r.status_code in (404, 503):
        try:
            why = r.json().get("error")
        except ValueError:
            why = None
        raise ImageError(why or f"The comfy helper has no {path} ({r.status_code}).")
    try:
        return server_mod._ok(r).json()
    except ValueError:
        raise ImageError(f"The comfy helper answered {path} with something that is not JSON.") from None


async def index(comfy: server_mod.Comfy) -> list[dict[str, Any]]:
    """Every template that runs here (not a paid cloud one), each with its category's `type` (image, video,
    audio, 3d, ...) as `kind`, reused for TTL seconds."""
    hit = _index.get(comfy.url)
    if hit is not None and time.monotonic() - hit[0] < TTL:
        return hit[1]
    data = await _get(comfy, "/templates/index.json")
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for cat in data if isinstance(data, list) else []:
        for t in cat.get("templates") or []:
            name = str(t.get("name") or "")
            if (not name or name in seen or name.startswith("api_") or t.get("openSource") is False):
                continue
            seen.add(name)
            out.append({**t, "kind": str(cat.get("type") or ""), "category": str(cat.get("title") or "")})
    _index[comfy.url] = (time.monotonic(), out)
    return out


def _gb(size: Any) -> str:
    return f", {size / 2 ** 30:.0f} GB of models" if isinstance(size, (int, float)) and size > 2 ** 30 else ""


def line(t: dict[str, Any]) -> str:
    models = ", ".join(str(m) for m in t.get("models") or [])
    tags = ", ".join(str(x) for x in t.get("tags") or [])
    return (f"- `{t['name']}`: {t.get('title') or t['name']}" + (f" ({models}{_gb(t.get('size'))})" if models
                                                                 else "")
            + f". {str(t.get('description') or '').strip()}" + (f" Tags: {tags}." if tags else ""))


def matches(t: dict[str, Any], kind: str, words: list[str]) -> bool:
    if kind and t["kind"] not in KINDS.get(kind, (kind,)):
        return False
    hay = " ".join(str(x) for x in (t["name"], t.get("title"), t.get("description"), t["category"],
                                    *(t.get("tags") or []), *(t.get("models") or []))).lower()
    return all(w in hay for w in words)


# ---- one template in API format ---------------------------------------------------------------------------------

@dataclass
class Graph:
    """One graph of the page's file: the top one or a subgraph's definition."""
    nodes: dict[int, dict[str, Any]]
    links: dict[int, tuple[int, int, int, int]]       # id -> (origin node, slot, target node, slot)
    inputs: list[dict[str, Any]] = field(default_factory=list)      # a subgraph's inputs, in order
    into: dict[tuple[int, int], int] = field(default_factory=dict)  # (target node, slot) -> link id


def _graph(nodes: list | None, links: list | None, inputs: list | None = None) -> Graph:
    table: dict[int, tuple[int, int, int, int]] = {}
    for lk in links or []:
        if isinstance(lk, dict):
            table[int(lk["id"])] = (int(lk["origin_id"]), int(lk["origin_slot"]), int(lk["target_id"]),
                                    int(lk["target_slot"]))
        elif isinstance(lk, list) and len(lk) >= 5:
            table[int(lk[0])] = (int(lk[1]), int(lk[2]), int(lk[3]), int(lk[4]))
    g = Graph({int(n["id"]): n for n in nodes or []}, table, list(inputs or []))
    for lid, (_o, _s, t, ts) in table.items():
        g.into[(t, ts)] = lid
    return g


CONTROL = ("fixed", "randomize", "increment", "decrement")     # a seed's "after generate", saved after it
UPLOADS = ("image_upload", "video_upload", "audio_upload", "upload")


def _opts(spec: Any) -> dict[str, Any]:
    return spec[1] if isinstance(spec, list) and len(spec) > 1 and isinstance(spec[1], dict) else {}


def _type(spec: list) -> str:
    """The widget's type: the one it shows when the input takes several ("FLOAT,INT"), COMBO for a list."""
    if isinstance(spec[0], list):
        return "COMBO"
    return str(_opts(spec).get("widgetType") or spec[0])


def _widget(spec: Any) -> bool:
    """Whether an /object_info input spec is a widget (a value on the node, saved in its widgets_values), not
    a socket: a value type, a choice, or one of the page's own widgets (socketless, or with a widgetType)."""
    if not isinstance(spec, list) or not spec:
        return False
    opts = _opts(spec)
    if opts.get("forceInput"):
        return False
    return (isinstance(spec[0], list) or spec[0] in WIDGETS or spec[0] == "COMFY_DYNAMICCOMBO_V3"
            or bool(opts.get("socketless")) or bool(opts.get("widgetType")))


def _fits(spec: list, value: Any) -> bool:
    typ = _type(spec)
    if typ in ("COMBO", "COMFY_DYNAMICCOMBO_V3"):
        return isinstance(value, str) or value in (presets_mod.options(spec) or [])
    if typ == "BOOLEAN":
        return isinstance(value, bool)
    if typ == "INT":
        return isinstance(value, int) and not isinstance(value, bool)
    if typ == "FLOAT":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if typ == "STRING":
        return isinstance(value, str)
    return True                         # one of the page's own widgets: a colour, a painter, a box


def _ordered(entry: dict[str, Any]) -> list[tuple[str, Any]]:
    """A class's inputs as (name, spec) in the order its node shows them, hidden ones left out."""
    inputs = entry.get("input") or {}
    order = entry.get("input_order") or {}
    out = []
    for part in ("required", "optional"):
        specs = inputs.get(part) or {}
        for name in order.get(part) or list(specs):
            if name in specs:
                out.append((name, specs[name]))
    return out


def widget_values(cls: str, entry: dict[str, Any], values: list) -> tuple[dict[str, Any], list[str]]:
    """A node's widget values named by its class's inputs, in their order: a seed's "after generate" and an
    upload button's value that the page saves after them passed over, a dynamic choice followed by its chosen
    option's own inputs ("resize_type.width"), and a required widget the template predates given its default,
    as ComfyUI's page gives it. -> (values by name, what did not fit)."""
    out: dict[str, Any] = {}
    bad: list[str] = []
    queue = list(values)

    def take(name: str, spec: list) -> None:
        while queue and not _fits(spec, queue[0]) and queue[0] in EXTRAS:
            queue.pop(0)
        if not queue:
            return
        value = queue.pop(0)
        if not _fits(spec, value):
            bad.append(f"{cls}'s {name} got {json.dumps(value)[:60]}, which is not a "
                       f"{_type(spec).lower()}")
        out[name] = value
        opts = _opts(spec)
        if opts.get("control_after_generate") and queue and queue[0] in CONTROL:
            queue.pop(0)
        if any(opts.get(k) for k in UPLOADS):
            while queue and queue[0] in ("image", "video", "audio", None, ""):
                queue.pop(0)
        if spec[0] == "COMFY_DYNAMICCOMBO_V3":
            chosen = next((o for o in opts.get("options") or [] if o.get("key") == value), None)
            for part in ("required", "optional"):
                for sub, sspec in ((chosen or {}).get("inputs", {}).get(part) or {}).items():
                    if _widget(sspec):
                        take(f"{name}.{sub}", sspec)

    for name, spec in _ordered(entry):
        if _widget(spec):
            take(name, spec)
    for name, spec in ((entry.get("input") or {}).get("required") or {}).items():
        if name not in out and _widget(spec) and "default" in _opts(spec):
            out[name] = _opts(spec)["default"]
    return out, bad


@dataclass
class Result:
    graph: dict[str, dict[str, Any]] = field(default_factory=dict)
    problems: list[str] = field(default_factory=list)
    placed: dict[str, list[str]] = field(default_factory=dict)  # a subgraph value's label -> the inputs it fed
    files: list[dict[str, str]] = field(default_factory=list)   # model files the template names, with sources
    left_out: list[str] = field(default_factory=list)           # the page's views, left out


def api(page: dict[str, Any], info: dict[str, Any]) -> Result:
    """The template `page` (as ComfyUI's page saves it) in API format, with /object_info's `info` (module
    docstring)."""
    res = Result()
    defs = {str(s["id"]): s for s in (page.get("definitions") or {}).get("subgraphs") or []}
    graphs: dict[str, Graph] = {sid: _graph(s.get("nodes"), s.get("links"), s.get("inputs"))
                                for sid, s in defs.items()}
    top = _graph(page.get("nodes"), page.get("links"))
    seen_files: set[str] = set()

    # a scope is (graph, path of instance ids, the instance's scope above it or None, the instance node)
    def resolve_link(scope: tuple, lid: int, depth: int = 0) -> tuple | None:
        g = scope[0]
        if lid not in g.links or depth > 200:
            return None
        origin, slot, _t, _ts = g.links[lid]
        return resolve_out(scope, origin, slot, depth + 1)

    def resolve_out(scope: tuple, nid: int, slot: int, depth: int) -> tuple | None:
        """What an output feeds: ("link", api id, slot), ("value", v) or None (nothing)."""
        g, path, parent, inst = scope
        if nid == -10:                                  # a subgraph's input
            return resolve_sg_input(scope, slot, depth)
        node = g.nodes.get(nid)
        if node is None:
            return None
        typ = str(node.get("type"))
        mode = node.get("mode", 0)
        if mode == 2:
            return None
        if typ == "Reroute":
            lid = g.into.get((nid, 0))
            return resolve_link(scope, lid, depth) if lid is not None else None
        if typ == "PrimitiveNode":
            wv = node.get("widgets_values") or []
            return ("value", wv[0]) if wv else None
        if typ in defs and mode != 4:                   # a subgraph's output
            inner_scope = (graphs[typ], path + (nid,), scope, node)
            lid = next((lk for lk, (_o, _s, t, ts) in graphs[typ].links.items() if t == -20 and ts == slot), None)
            return resolve_link(inner_scope, lid, depth) if lid is not None else None
        if mode == 4:                                   # bypassed: the input of the same type goes on
            outs = node.get("outputs") or []
            want = str(outs[slot].get("type")) if slot < len(outs) else ""
            ins = node.get("inputs") or []
            order = sorted(range(len(ins)), key=lambda i: (i != slot, i))
            for i in order:
                if str(ins[i].get("type")) == want and ins[i].get("link") is not None:
                    return resolve_link(scope, int(ins[i]["link"]), depth)
            return None
        return ("link", ":".join(str(x) for x in path + (nid,)), slot)

    def resolve_sg_input(scope: tuple, k: int, depth: int) -> tuple | None:
        g, path, parent, inst = scope
        if parent is None or k >= len(g.inputs):
            return None
        name = g.inputs[k].get("name")
        for i, entry in enumerate(inst.get("inputs") or []):
            if entry.get("name") == name and entry.get("link") is not None:
                return resolve_link(parent, int(entry["link"]), depth)
        widgets = [x for x in g.inputs if str(x.get("type")) in WIDGETS]
        values = inst.get("widgets_values") or []
        for x, v in zip(widgets, values):
            if x.get("name") == name:
                return ("value", v)
        return promoted(scope, k)

    def promoted(scope: tuple, k: int) -> tuple | None:
        """The value of a subgraph input its node shows as an inner node's widget (the page's proxyWidgets,
        which save no widgets_values on the subgraph's node): that widget's value on the inner node it feeds,
        the shown one first."""
        g, _path, _parent, inst = scope
        shown = [(str(p[0]), str(p[1])) for p in (inst.get("properties") or {}).get("proxyWidgets") or []
                 if isinstance(p, list) and len(p) == 2]
        found: list[tuple[bool, Any]] = []
        for o, s, t, ts in g.links.values():
            node = g.nodes.get(t)
            ins = (node or {}).get("inputs") or []
            if o != -10 or s != k or node is None or ts >= len(ins):
                continue
            widget = str((ins[ts].get("widget") or {}).get("name") or "")
            entry = info.get(str(node.get("type")))
            wv = node.get("widgets_values")
            if not widget or entry is None or not isinstance(wv, list):
                continue
            named, _bad = widget_values(str(node.get("type")), entry, list(wv))
            if widget in named:
                found.append(((str(t), widget) not in shown, named[widget]))
        return ("value", min(found, key=lambda f: f[0])[1]) if found else None

    def walk(scope: tuple) -> None:
        g, path, _parent, _inst = scope
        for nid, node in g.nodes.items():
            typ = str(node.get("type"))
            if typ in defs:
                if node.get("mode", 0) not in (2, 4):
                    walk((graphs[typ], path + (nid,), scope, node))
                continue
            if typ in PAGE_ONLY or node.get("mode", 0) in (2, 4):
                continue
            aid = ":".join(str(x) for x in path + (nid,))
            if typ in PAGE_VIEWS:
                res.left_out.append(f"{aid} ({typ})")
                continue
            for m in (node.get("properties") or {}).get("models") or []:
                if isinstance(m, dict) and m.get("name") and m["name"] not in seen_files:
                    seen_files.add(m["name"])
                    res.files.append({k: str(m.get(k) or "") for k in ("name", "url", "directory")})
            entry = info.get(typ)
            if entry is None:
                res.problems.append(f"Node {aid} is {typ}, which this ComfyUI does not have.")
                res.graph[aid] = {"class_type": typ, "inputs": {}}
                continue
            inputs, bad = widget_values(typ, entry, list(node.get("widgets_values") or [])
                                        if isinstance(node.get("widgets_values"), list) else [])
            res.problems += [f"Node {aid}: {b}." for b in bad]
            declared = {n for part in ("required", "optional") for n in (entry.get("input") or {}).get(part) or {}}
            for i, slot in enumerate(node.get("inputs") or []):
                if slot.get("link") is None:
                    continue
                got = resolve_link(scope, int(slot["link"]))
                name = str(slot.get("name"))
                if got is None:
                    if name not in inputs and name not in declared:
                        res.problems.append(f"Node {aid} ({typ}) has no {name}: the link into it leads to no "
                                            f"value.")
                    continue
                if got[0] == "link":
                    inputs[name] = [got[1], got[2]]
                else:
                    inputs[name] = got[1]
                    label = _label(scope, slot, int(slot["link"]))
                    if label:
                        res.placed.setdefault(label, []).append(f"{aid} {name}")
            res.graph[aid] = {"class_type": typ, "inputs": inputs}

    walk((top, (), None, None))
    _check(res, info)
    return res


def _label(scope: tuple, slot: dict, lid: int) -> str | None:
    """The label of the subgraph value a link brings in, when it comes straight from a subgraph's input."""
    g, _path, _parent, inst = scope
    origin = g.links.get(lid, (None,))[0]
    if origin != -10 or inst is None:
        return None
    k = g.links[lid][1]
    if k >= len(g.inputs):
        return None
    x = g.inputs[k]
    name = x.get("name")
    for entry in inst.get("inputs") or []:
        if entry.get("name") == name:
            return str(entry.get("label") or x.get("label") or name)
    return str(x.get("label") or name)


def _check(res: Result, info: dict[str, Any]) -> None:
    """Every required input of every node has a value or a link to a node that is there."""
    for aid, node in res.graph.items():
        entry = info.get(node["class_type"])
        if entry is None:
            continue
        for name, spec in ((entry.get("input") or {}).get("required") or {}).items():
            value = node["inputs"].get(name)
            if isinstance(spec, list) and spec and spec[0] in ("COMFY_AUTOGROW_V3",):
                continue
            if value is None:
                res.problems.append(f"Node {aid} ({node['class_type']}) has no {name}.")
            elif isinstance(value, list) and len(value) == 2 and value[0] not in res.graph:
                res.problems.append(f"Node {aid} ({node['class_type']}) takes {name} from node {value[0]}, "
                                    f"which is not there.")


async def read(comfy: server_mod.Comfy, name: str, info: dict[str, Any]) -> tuple[dict[str, Any], Result]:
    """One template's index entry and its API format."""
    name = name.strip()
    if name.endswith(".json"):
        name = name[:-5]
    entry = next((t for t in await index(comfy) if t["name"] == name), None)
    if entry is None or not NAME.fullmatch(name):
        raise ImageError(f"There is no template {name!r} that runs here: list_templates lists them.")
    page = await _get(comfy, f"/templates/{name}.json")
    if not isinstance(page, dict) or not isinstance(page.get("nodes"), list):
        raise ImageError(f"The template {name} is not a workflow ComfyUI's page draws.")
    return entry, api(page, info)


def missing_files(res: Result, info: dict[str, Any]) -> list[dict[str, str]]:
    """The files the template names that no loader of this ComfyUI lists, with where they come from."""
    have: set[str] = set()
    for entry in info.values():
        for _name, spec in _ordered(entry):
            choices = presets_mod.options(spec)
            if choices:
                have.update(str(c).rsplit("/", 1)[-1] for c in choices)
    return [f for f in res.files if f["name"].rsplit("/", 1)[-1] not in have]
