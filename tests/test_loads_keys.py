"""Words in the talk (turns/loads.py): a note's `keys:` line, a whole word or phrase in
any case, read again when the note changes, no longer loading the note in full (its
sections come back graded, skills/recall.py); and a routine's {{on_mind}}."""
from __future__ import annotations

import os
from types import SimpleNamespace

import pytest

from notes_fixtures import notes_cfg, select_turn, write_notes

from celine.conversations import store as conversations
from celine.skills import notebook
from celine.turns import loads

pytestmark = pytest.mark.anyio

NOTES = {
    "people/noor.md": "keys: Noor, climbing\n\nNoor climbs every weekend.",
    "opinions/food.md": "keys: art, pineapple pizza\n\nPineapple pizza is great.",
    "lore/tower.md": "keys: lighthouse\nload: off\n\nThe lighthouse.",
    "lore/plain.md": "No keys here. Noor is named in the text only.",
}


def _why(got, path):
    return next(n["why"] for n in got.notes if n["path"] == path)


def test_a_key_is_a_whole_word_or_phrase():
    assert loads.key_in("the artist", ["art"]) is None
    assert loads.key_in("art.", ["art"]) == "art"


async def test_a_key_no_longer_loads_a_note_in_full(store, tmp_path):
    """Its sections come back graded under [your memory] instead (test_memory_recall)."""
    cfg = notes_cfg(tmp_path)
    await write_notes(store, cfg, NOTES)
    cid = await conversations.create(store)
    got = await select_turn(store, cfg, None, cid, 1, "how is NOOR doing?")
    assert got.loaded_notes == frozenset()


async def test_the_head_is_read_again_when_the_note_changes(store, tmp_path):
    """A note's head is kept by its mtime and size (notebook.note_head), so a change of
    either reads it again; the keys a note comes up by on its own (recall_keys) are none
    for a note it carries in full, one with `load: off` and its note on a skill."""
    cfg = notes_cfg(tmp_path)
    await write_notes(store, cfg, {"people/noor.md": "keys: noor\n\nx"})
    root = cfg.agent.notebook
    assert notebook.recall_keys(root, "people/noor.md", "joe") == ["noor"]
    p = root / "people/noor.md"
    st = p.stat()
    p.write_text("keys: noor, mountains\n\nx")
    os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns))
    assert notebook.recall_keys(root, "people/noor.md", "joe") == ["noor", "mountains"], \
        "the same mtime, another size"
    p.write_text("keys: noor, mountain\nload: off\n\nx")
    os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
    assert (notebook.note_head(root, "people/noor.md") or "").endswith("load: off\n\nx")
    assert notebook.recall_keys(root, "people/noor.md", "joe") == []
    await write_notes(store, cfg, {"people/joe.md": "keys: noor\n\nx",
                                   "skills/web.md": "keys: noor\n\nx"})
    assert notebook.recall_keys(root, "people/joe.md", "joe") == [], "carried in full"
    assert notebook.recall_keys(root, "skills/web.md", "joe") == []
    assert notebook.note_head(root, "people/gone.md") is None
    assert notebook.recall_keys(root, "people/gone.md", "joe") == []


async def test_a_routines_on_mind_names_the_notes_its_last_thoughts_key(store, tmp_path):
    from celine.schedules.variables import NONE, on_mind
    cfg = notes_cfg(tmp_path)
    await write_notes(store, cfg, NOTES)
    app = SimpleNamespace(cfg=cfg, store=store)
    assert await on_mind(app) == NONE
    (cfg.agent.notebook / "thoughts").mkdir()
    (cfg.agent.notebook / "thoughts" / "2026-10-16.md").write_text(
        "Last changed: x\n- 10:00 noor went climbing again\n")
    assert await on_mind(app) == "- people/noor.md: a note"
    await write_notes(store, cfg, {
        "people/joe.md": "keys: noor\n\nJoe climbs with Noor.",
        "todo.md": "keys: noor\nload: always\n\nCall Noor.",
        "lore/rope.md": "keys: noor\nload: off\n\nA rope.",
        "skills/web.md": "keys: noor\n\nSearch with care."})
    assert await on_mind(app) == "- people/noor.md: a note", \
        "notes it carries in full, load: off and its note on a skill are not named"
    many = {f"people/p{i}.md": "keys: noor\n\nx" for i in range(10)}
    await write_notes(store, cfg, many)
    assert len((await on_mind(app)).splitlines()) == 8, "the most recently touched 8"
