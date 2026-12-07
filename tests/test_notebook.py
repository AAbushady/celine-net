"""The notebook as its space: no path leaves it, a sub-agent stays in its folder,
the user's notes and tools/ are not its own to change, hashline edits refuse stale
anchors, a write says where it saved, web citations are taken out, a note it only read
ages out after one turn."""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone

import pytest

from celine.conversations import store as conversations
from celine.boot import load
from celine.skills import ToolContext
from celine.skills import notebook as notebook_mod
from celine.skills.anchors import line_hash
from celine.skills.notebook import WRITE_ENDS, Notebook
from celine.skills import notebook_index

pytestmark = pytest.mark.anyio

STAMP = "Last changed: 2026-09-24 21:52"     # the fixed clock below, in Europe/Berlin
NOTE = "# food\n- pizza: love it\n- olives: gross\n\n## drinks\n- coffee: yes\n"


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    monkeypatch.setattr(notebook_mod, "_now",
                        lambda: datetime(2026, 9, 24, 19, 52, tzinfo=timezone.utc))


@pytest.fixture
def cfg():
    c = load()
    c.timezone = "Europe/Berlin"
    return c


def _ctx(cid, store, cfg):
    return ToolContext(cid, "t", "x", store, cfg, None)  # type: ignore[arg-type]


def _anchors(out: str) -> dict[int, str]:
    """line number -> `n:hash`, from what notebook__read or notebook__edit showed."""
    return {int(m[1]): f"{m[1]}:{m[2]}"
            for m in re.finditer(r"^(\d+):([0-9a-z]{2})\| ", out, re.M)}


async def _note(nb, ctx, path="opinions/food.md"):
    await nb.write(ctx, path, NOTE, "food")
    return _anchors((await nb.read(ctx, path)).content)


async def test_a_limited_conversation_stays_inside_its_folder(store, cfg):
    nb = Notebook(cfg)
    await nb.seed(store)
    whole = _ctx("c", store, cfg)
    await nb.write(whole, "plans/secret.md", "the big plan", "the plan")
    a = _anchors((await nb.read(whole, "plans/secret.md")).content)
    parent = await conversations.create(store)
    sub = await conversations.create(store, agent_of=parent, agent_name="scout one",
                                          notebook_folder="agents/scout")
    ctx = _ctx(sub, store, cfg)

    assert not (await nb.write(ctx, "agents/scout/new.md", "found it", "finds")).is_error
    for call in (lambda p: nb.read(ctx, p), lambda p: nb.delete(ctx, p),
                 lambda p: nb.list(ctx, p),
                 lambda p: nb.write(ctx, p, "overwritten", "x"),
                 lambda p: nb.edit(ctx, p, [{"op": "delete", "start": a[2]}])):
        for bad in ("plans/secret.md", "agents/other.md", "agents/scout/../../x.md"):
            out = await call(bad)
            assert out.is_error and out.content == (
                f"{bad} is outside your folder agents/scout."), bad
    out = await nb.move(ctx, "agents/scout/new.md", "x.md")
    assert out.is_error and out.content == "x.md is outside your folder agents/scout."
    assert (cfg.agent.notebook / "plans/secret.md").read_text() == f"{STAMP}\nthe big plan"
    assert "plans/" not in (await nb.list(ctx, None)).content
    assert "secret" not in (await nb.search(ctx, "plan")).content
    assert "plans/secret.md" not in await nb.prompt_fragment(ctx)
    # the parent still sees everything
    assert "plans/secret.md" in (await nb.list(_ctx(parent, store, cfg), None)).content


async def test_the_agents_notes_move_and_the_users_and_tools_stay(store, cfg):
    nb = Notebook(cfg)
    await nb.seed(store)
    ctx = _ctx("c", store, cfg)
    await nb.write(ctx, "./scratch/cars.md", "red ones", "cars")
    await nb.write(ctx, "scratch//cars.md", "blue ones", "cars again", mode="replace")
    assert [r["path"] for r in await notebook_index.list(store, None)
            if "cars" in r["path"]] == ["scratch/cars.md"]
    assert not (await nb.move(ctx, "scratch", "sorted/")).is_error
    assert (cfg.agent.notebook / "sorted/cars.md").read_text() == f"{STAMP}\nblue ones"
    assert list((cfg.agent.notebook / ".versions/sorted/cars.md").iterdir()), \
        "the history follows the move"
    assert "sorted/cars.md" in (await nb.search(ctx, "blue")).content
    out = await nb.move(ctx, "sorted/cars.md", "../cars.md")
    assert out.is_error and out.content == "../cars.md is outside your notebook."

    ident = (cfg.agent.notebook / "identity.md").read_text()
    top = _anchors((await nb.read(ctx, "identity.md")).content)[1]
    await nb.mark(store, "sorted/cars.md", True)        # the user's now
    for out in (await nb.write(ctx, "identity.md", "mine now", "x"),
                await nb.edit(ctx, "identity.md", [{"op": "delete", "start": top}]),
                await nb.delete(ctx, "identity.md"),
                await nb.move(ctx, "identity.md", "me.md"),
                await nb.write(ctx, "sorted/cars.md", "mine", "x"),
                await nb.write(ctx, "tools/x.md", "x", "x"),
                await nb.read(ctx, "tools/archive.md"),
                await nb.delete(ctx, "tools/archive.md")):
        assert out.is_error, out.content
    assert (cfg.agent.notebook / "identity.md").read_text() == ident
    assert (cfg.agent.notebook / "sorted/cars.md").read_text() == f"{STAMP}\nblue ones"
    assert not (cfg.agent.notebook / "tools").exists()


async def test_an_anchor_read_before_a_save_follows_its_line_and_a_changed_one_is_refused(
        store, cfg):
    """A third of its failed edits were anchors read before its own last save, the line
    moved down by an insert above it: the line is followed through the note's earlier
    text, never to another line that shares its two-character hash by chance."""
    nb = Notebook(cfg)
    ctx = _ctx("c", store, cfg)
    a = await _note(nb, ctx)
    await nb.edit(ctx, "opinions/food.md", [{"op": "insert", "after": "start",
                                             "text": "updated today"}])
    out = await nb.edit(ctx, "opinions/food.md",
                        [{"op": "replace", "start": a[2], "text": "# FOOD"},
                         {"op": "replace", "start": a[4], "text": "- olives: fine"}])
    assert not out.is_error, out.content
    assert (f"Anchors read before an earlier save were followed to their lines: "
            f"{a[2]} is line 3 now, {a[4]} is line 5 now.") in out.content
    p = cfg.agent.notebook / "opinions/food.md"
    assert p.read_text() == (f"{STAMP}\nupdated today\n# FOOD\n- pizza: love it\n"
                             "- olives: fine\n\n## drinks\n- coffee: yes\n")
    out = await nb.edit(ctx, "opinions/food.md",
                        [{"op": "replace", "start": a[4], "text": "- olives: great"}])
    assert out.is_error and f"{a[4]} does not match" in out.content, "the line it read changed"
    fresh = _anchors((await nb.read(ctx, "opinions/food.md")).content)
    out = await nb.edit(ctx, "opinions/food.md", [
        {"op": "replace", "start": fresh[5], "text": "- olives: good"},
        {"op": "insert", "after": fresh[4], "text": "- pineapple: fine"}])
    assert not out.is_error
    assert p.read_text() == (f"{STAMP}\nupdated today\n# FOOD\n- pizza: love it\n"
                             "- pineapple: fine\n- olives: good\n\n## drinks\n- coffee: yes\n")


async def test_an_insert_under_a_replace_joins_it_and_end_is_the_bottom(store, cfg):
    """Replacing a line and adding one under it in one call was refused as two edits on
    the same lines; "end" was not an anchor; the list came as its JSON text."""
    nb = Notebook(cfg)
    ctx = _ctx("c", store, cfg)
    a = await _note(nb, ctx)
    out = await nb.edit(ctx, "opinions/food.md", json.dumps([
        {"op": "replace", "start": a[3], "text": "- pizza: fine"},
        {"op": "insert", "after": a[3], "text": "- pasta: yes"},
        {"op": "insert", "after": "end", "text": "- tea: no"}]))  # type: ignore[arg-type]
    assert not out.is_error, out.content
    assert (cfg.agent.notebook / "opinions/food.md").read_text() == (
        f"{STAMP}\n# food\n- pizza: fine\n- pasta: yes\n- olives: gross\n\n## drinks\n"
        "- coffee: yes\n- tea: no\n")


async def test_an_anchor_copied_with_its_pipe_is_the_anchor(store, cfg):
    """notebook__read prints `3:ab| text`; an anchor copied with the `|` is still the anchor
    (report #64 blamed two failed edits on it, and both were hashes no line had)."""
    nb = Notebook(cfg)
    ctx = _ctx("c", store, cfg)
    a = await _note(nb, ctx)
    out = await nb.edit(ctx, "opinions/food.md",
                        [{"op": "replace", "start": f"{a[3]}| ", "text": "- pizza: fine"}])
    assert not out.is_error, out.content


async def test_an_anchor_that_does_not_match_names_the_line_as_it_is(store, cfg):
    """The agent sent hashes it made up ("12:xx"): the answer names the anchor the line
    has, the nearest line with that hash when there is one, and the line count past the
    end."""
    nb = Notebook(cfg)
    ctx = _ctx("c", store, cfg)
    a = await _note(nb, ctx)
    nothing = "Nothing changed in opinions/food.md. "

    async def refused(edit: dict) -> str:
        out = await nb.edit(ctx, "opinions/food.md", [edit])
        assert out.is_error and out.content.startswith(nothing), out.content
        return out.content.removeprefix(nothing)

    # "i" is no hash character: a hash no line has
    out = await refused({"op": "replace", "start": "3:ii", "text": "- pizza: fine"})
    assert out.startswith(f"3:ii does not match (line 3 has the anchor {a[3]}). The lines "
                          f"there now:\n"), out
    assert f"{a[3]}| - pizza: love it" in out
    four = a[4].partition(":")[2]
    out = await refused({"op": "delete", "start": f"3:{four}"})
    assert out.startswith(f"3:{four} does not match (line 3 has the anchor {a[3]}; the line "
                          f"with hash {four} nearest to it is 4). The lines there now:\n"), out
    out = await refused({"op": "replace", "start": "20:ii", "text": "x"})
    assert out.startswith("20:ii does not match (the note has 7 lines). The lines there "
                          "now:\n"), out
    assert (cfg.agent.notebook / "opinions/food.md").read_text() == f"{STAMP}\n{NOTE}"


async def test_the_appearance_is_seeded_only_with_images_on(store, cfg):
    nb = Notebook(cfg)
    cfg.settings.features = {**cfg.settings.features, "images": False}
    made = await nb.seed(store)
    assert "identity.md" in made and "curious.md" in made
    assert not any(p.startswith("appearance/") for p in made)
    assert not (cfg.agent.notebook / "appearance").exists()
    cfg.settings.features = {**cfg.settings.features, "images": True}
    assert sorted(await nb.seed(store)) == [
        "appearance/README.md", "appearance/body.md", "appearance/clothes.md",
        "appearance/face.md", "appearance/hair.md"], "turned on later: made at the next start"
    (cfg.agent.notebook / "appearance/body.md").unlink()
    assert await nb.seed(store) == [], "a placeholder it deleted stays deleted"


async def test_the_seed_waits_for_the_names(store, cfg):
    nb = Notebook(cfg)
    cfg.user = "User"                                   # the default, before the first run
    made = await nb.seed(store)
    assert "appearance/README.md" in made and "appearance/body.md" in made
    assert not any(p.startswith("voice/") for p in made), "how it talks is its talk"
    assert not any(p.startswith("opinions/User") for p in made)
    (cfg.agent.notebook / "appearance/body.md").unlink()
    cfg.user = "Joe"                                    # named on the first run
    assert await nb.seed(store) == ["opinions/Joe.md"], "only the named one, nothing it deleted"
    assert "what you think of Joe" in (cfg.agent.notebook / "opinions/Joe.md").read_text()
    assert await nb.seed(store) == []
    ident = (cfg.agent.notebook / "identity.md").read_text()
    assert "swear" not in ident and "crude" not in ident
    assert "you are {{name}}." in ident
    cfg.agent.name = "Mira"           # named on the first run, after the seed
    assert "you are Mira." in nb.identity()
    assert "you are Mira." in (await nb.read(_ctx("c", store, cfg), "identity.md")).content


async def test_a_dotdot_path_is_checked_where_it_lands(store, cfg):
    nb = Notebook(cfg)
    await nb.seed(store)
    ctx = _ctx("c", store, cfg)
    ident = (cfg.agent.notebook / "identity.md").read_text()
    assert (await nb.write(ctx, "opinions/../identity.md", "mine now", "x")).is_error
    assert (await nb.delete(ctx, "opinions/../identity.md")).is_error
    assert (cfg.agent.notebook / "identity.md").read_text() == ident
    await nb.write(ctx, "opinions/../plans/a.md", "a plan", "plan")
    paths = [r["path"] for r in await notebook_index.list(store, None)]
    assert "plans/a.md" in paths and not any(".." in p for p in paths)


async def test_a_folder_or_a_missing_note_is_said_plainly_with_near_names(store, cfg):
    nb = Notebook(cfg)
    await nb.seed(store)
    ctx = _ctx("c", store, cfg)
    for out in (await nb.read(ctx, "opinions"), await nb.delete(ctx, "opinions"),
                await nb.delete(ctx, "nope.md")):
        assert out.is_error and "notebook__list" in out.content, out.content
    assert (cfg.agent.notebook / "opinions/README.md").exists()
    # a missing note points at the names near it
    await nb.write(ctx, "radar/2026-10-21.md", "x", "x")
    await nb.write(ctx, "radar/2026-10-19.md", "y", "y")
    out = await nb.read(ctx, "radar/2026-10-20.md")
    assert out.is_error
    assert "radar/2026-10-21.md" in out.content and "radar/2026-10-19.md" in out.content


async def test_search_takes_plain_words_with_punctuation(store, cfg):
    nb = Notebook(cfg)
    await nb.seed(store)
    ctx = _ctx("c", store, cfg)
    await nb.write(ctx, "people/noor.md", "noor's birthday is in may, send an e-mail", "noor")
    for q in ("noor's birthday", "e-mail", "in may?", "birthday."):
        assert "people/noor.md" in (await nb.search(ctx, q)).content, q


async def test_a_search_matches_any_word_best_first_and_quotes_a_phrase(store, cfg):
    """The live miss: "climbing bouldering hike hiking" found nothing while each word
    alone found notes."""
    nb = Notebook(cfg)
    await nb.seed(store)
    ctx = _ctx("c", store, cfg)
    await nb.write(ctx, "people/noor.md", "Noor goes climbing and bouldering, then hiking.", "noor")
    await nb.write(ctx, "trips/alps.md", "A long hike in the Alps.", "alps")
    await nb.write(ctx, "food.md", "Rock and sushi, then climbing gear.", "food")
    out = (await nb.search(ctx, "climbing bouldering hike hiking")).content
    paths = re.findall(r"^(\S+\.md) ", out, re.M)
    assert set(paths) == {"people/noor.md", "trips/alps.md", "food.md"}, out
    assert paths[0] == "people/noor.md", "the note with the most of the words ranks first"
    out = (await nb.search(ctx, '"climbing and bouldering"')).content
    assert re.findall(r"^(\S+\.md) ", out, re.M) == ["people/noor.md"], out
    assert "No note contains" in (await nb.search(ctx, "OR")).content


async def test_a_search_shows_each_matching_section_with_its_lines_to_read_from(store, cfg):
    nb = Notebook(cfg)
    await nb.seed(store)
    ctx = _ctx("c", store, cfg)
    body = "\n".join([
        "keys: noor, climbing", "", "Noor, a friend from the gym.",
        "## Weekends", "Saturdays are long.", "Noor climbs every weekend at the hall.",
        "She wants outdoor routes.",
        "## Food", "Sushi on Fridays.",
        "## Trips", "A climbing trip to Arco in May.", "", "Tents and ropes.",
        "## Gear", "Her shoes are worn from climbing.",
        "## Plans", "Climbing in Fontainebleau next spring."])
    await nb.write(ctx, "people/noor.md", body, "Noor, a climbing friend")
    out = (await nb.search(ctx, "climbing")).content
    head, *found = out.splitlines()
    assert re.fullmatch(r"people/noor\.md \(\d+ \w+\) - Noor, a climbing friend "
                        r"\[keys: noor, climbing\]", head), head
    assert found == [
        "  ## Weekends",
        "  6- Saturdays are long.",
        "  7: Noor climbs every weekend at the hall.",
        "  8- She wants outdoor routes.",
        "  ## Trips",
        "  12: A climbing trip to Arco in May.",
        "  ## Gear",
        "  16: Her shoes are worn from climbing.",
        "  also in: Plans",
    ], "per section its heading and its match between its neighbours, numbered as "\
       "notebook__read numbers them; the stemmed word found too; the head lines not"
    read = (await nb.read(ctx, "people/noor.md", from_line=7)).content
    assert read.splitlines()[0].startswith("7:") and "Noor climbs" in read.splitlines()[0]


async def test_a_search_finds_notes_by_meaning_once_the_index_is_ready(store, cfg, monkeypatch):
    """With Recall by meaning's index ready (skills/note_vectors.py), the word matches and
    the notes closest in meaning are merged; a note found by meaning alone shows its
    closest section's heading and first lines. Before, words only."""
    from celine.kb import semantic
    from celine.kb.embed import PROBES, truncate
    from celine.skills import note_vectors

    def vec(t: str) -> list[float]:
        t = t.lower()
        return [float(t.count("kite") + t.count("gust")), float(t.count("tulip"))] + [0.05] * 6
    fp = tuple(tuple(truncate(vec(p), 8)) for p in PROBES)
    model = note_vectors.Model("home/embed", True, fp, {
        "url": "http://embedder/v1/embeddings", "model": "embed", "dims": 8,
        "query_prefix": ""}, lambda s, texts: [vec(t) for t in texts])
    monkeypatch.setattr(note_vectors, "_models", lambda c: iter([model]))
    monkeypatch.setattr(note_vectors, "_query_model", lambda c: model)
    monkeypatch.setattr(semantic, "embeddings_available", lambda c: True)
    nb = Notebook(cfg)
    ctx = _ctx("c", store, cfg)
    await nb.write(ctx, "hobbies/outdoors.md", "## Weekends\nFlying the red kite at the "
                   "dunes.\nBack home by dark.\n\n## Gear\nSpare line in the blue box.\n",
                   "outdoors")
    await nb.write(ctx, "lore/garden.md", "## Spring\nTulip bulbs by the shed.\n", "garden")
    assert (await nb.search(ctx, "gusts")).content == "No note contains 'gusts'."
    while await note_vectors.one_pass(cfg, store):
        pass
    out = (await nb.search(ctx, "gusts")).content
    head, *found = out.splitlines()
    assert head.startswith("hobbies/outdoors.md (") and "garden" not in out, out
    assert found[0] == "  ## Weekends (by meaning)"
    assert re.fullmatch(r"  \d+- Flying the red kite at the dunes\.", found[1]), found
    out = (await nb.search(ctx, "tulip gusts")).content
    assert re.findall(r"^(\S+\.md) ", out, re.M) == ["lore/garden.md", "hobbies/outdoors.md"]


async def test_the_stamp_has_no_anchor_and_text_as_a_list_is_joined(store, cfg):
    """The agent's real edits: 27 failed trying to edit line 1 (the stamp), and a text sent as a
    list of lines crashed. Line 1 shows plain, and a list joins instead of crashing."""
    nb = Notebook(cfg)
    ctx = _ctx("c", store, cfg)
    a = await _note(nb, ctx)
    read = (await nb.read(ctx, "opinions/food.md")).content
    assert read.splitlines()[0] == STAMP, "the stamp comes plain, no n:hash"
    assert 1 not in _anchors(read), "line 1 has no anchor to copy"
    out = await nb.edit(ctx, "opinions/food.md",
                        [{"op": "insert", "after": a[2], "text": ["- apples", "- pears"]}])
    assert not out.is_error, out.content
    body = (cfg.agent.notebook / "opinions/food.md").read_text()
    assert "- apples\n- pears" in body and body.splitlines()[0] == STAMP


async def test_an_edit_with_no_edits_and_a_summary_changes_only_the_index_line(store, cfg):
    """Bug 117: a new summary for a note whose text is right was refused ("`edits` needs at
    least one edit"), so it could change only by touching the text."""
    nb = Notebook(cfg)
    ctx = _ctx("c", store, cfg)
    await _note(nb, ctx)
    before = (cfg.agent.notebook / "opinions/food.md").read_text()
    out = await nb.edit(ctx, "opinions/food.md", [], "what I eat and drink")
    assert not out.is_error and out.content == \
        "Saved the summary of opinions/food.md. Its text is unchanged."
    assert (cfg.agent.notebook / "opinions/food.md").read_text() == before
    assert await notebook_index.summary(store, "opinions/food.md") == "what I eat and drink"
    out = await nb.edit(ctx, "opinions/food.md", [])
    assert out.is_error and out.content == (
        "Nothing changed in opinions/food.md. `edits` needs at least one edit, or give "
        "`summary` alone to change only its index line.")
    assert await notebook_index.summary(store, "opinions/food.md") == "what I eat and drink"


async def test_an_edit_of_the_wrong_shape_is_told_the_right_one(store, cfg):
    """A third of the failed edits in two days: an insert with `start` was told "None is
    not an anchor", and an edit with no `op` or with "append" only the three names. Later
    ones: a field no edit has, which the answer names beside the fields of the op, and an
    edit sent as text holding JSON."""
    nb = Notebook(cfg)
    ctx = _ctx("c", store, cfg)
    a = await _note(nb, ctx)
    before = (cfg.agent.notebook / "opinions/food.md").read_text()
    nothing = "Nothing changed in opinions/food.md. "
    out = await nb.edit(ctx, "opinions/food.md", [{"op": "insert", "start": a[2], "text": "x"}])
    assert out.is_error and out.content == nothing + (
        "edit 1 (insert) needs `after` (the anchor of the line the text goes under, "
        "\"start\" for the top or \"end\" for the bottom), and `start` is not a field of "
        "insert, which takes `after` "
        "and `text`.")
    out = await nb.edit(ctx, "opinions/food.md", [{"op": "replace", "start": a[2],
                                                   "lines": "x"}])
    assert out.is_error and out.content == nothing + (
        "edit 1 (replace) needs `text`, and `lines` is not a field of "
        "replace, which takes `start`, `end` and `text`.")
    out = await nb.edit(ctx, "opinions/food.md", [{"op": "replace", "start": a[2]}])
    assert out.is_error and out.content == nothing + "edit 1 (replace) needs `text`."
    out = await nb.edit(ctx, "opinions/food.md", ['{"op": "delete", "start": "3:ab"}'])
    assert out.is_error and out.content == nothing + (
        "edit 1 is text, and an edit is an object with `op` and its fields.")
    out = await nb.edit(ctx, "opinions/food.md", [{"after": a[2], "text": "x"}])
    assert out.is_error and "edit 1 has no `op`" in out.content
    out = await nb.edit(ctx, "opinions/food.md", [{"op": "add", "text": "x"}])
    assert out.is_error and out.content == nothing + (
        'edit 1 has the `op` "add": `op` is "replace", "insert", "delete" or "append" '
        "(at the bottom of the note, with no anchor).")
    assert (cfg.agent.notebook / "opinions/food.md").read_text() == before


async def test_new_text_is_text_and_old_text_is_checked(store, cfg):
    """Bug 82: `new_text` for `text` was the most refused call of a night (7 in one run),
    once with `old_text`, the lines it replaces as it read them. `new_text` is `text` now,
    and `old_text` on a replace or delete must be in the lines start to end."""
    nb = Notebook(cfg)
    ctx = _ctx("c", store, cfg)
    a = await _note(nb, ctx)
    out = await nb.edit(ctx, "opinions/food.md", [
        {"op": "replace", "start": a[3], "new_text": "- pizza: fine",
         "old_text": f"{a[3]}| - pizza: love it"},
        {"op": "append", "new_text": "- tea: no"}])
    assert not out.is_error, out.content
    body = (cfg.agent.notebook / "opinions/food.md").read_text()
    assert "- pizza: fine" in body and "love it" not in body and body.endswith("- tea: no\n")
    a = _anchors((await nb.read(ctx, "opinions/food.md")).content)
    before = (cfg.agent.notebook / "opinions/food.md").read_text()
    out = await nb.edit(ctx, "opinions/food.md", [
        {"op": "delete", "start": a[3], "end": a[4], "old_text": "- pizza: love it"}])
    assert out.is_error and out.content == (
        "Nothing changed in opinions/food.md. edit 1: `old_text` is not in lines 3 to 4. "
        f"The lines there now:\n{a[3]}| - pizza: fine\n{a[4]}| - olives: gross\n\n"
        "Use these anchors and send all the edits again.")
    out = await nb.edit(ctx, "opinions/food.md", [
        {"op": "replace", "start": a[3], "text": "x", "new_text": "y"}])
    assert out.is_error and out.content == (
        "Nothing changed in opinions/food.md. edit 1 has both `text` and `new_text`, which "
        "are one field: send it with `text` alone.")
    assert (cfg.agent.notebook / "opinions/food.md").read_text() == before
    out = await nb.edit(ctx, "opinions/food.md", [
        {"op": "delete", "start": a[3], "old_text": "pizza: fine"}])
    assert not out.is_error, out.content
    assert "pizza" not in (cfg.agent.notebook / "opinions/food.md").read_text()


async def test_felt_says_its_limit(store, cfg):
    """Bug 83: "a word or a few" was all the description said of the 80 characters."""
    from celine.skills.note_feelings import FELT_MAX
    from celine.skills.notebook import FELT
    assert f"at most {FELT_MAX} characters" in FELT


async def test_append_adds_at_the_bottom_with_no_anchor(store, cfg):
    """Bug 77: op "append" was refused, and the refusal sent the agent to read the note
    for its last line's anchor."""
    nb = Notebook(cfg)
    ctx = _ctx("c", store, cfg)
    a = await _note(nb, ctx)
    out = await nb.edit(ctx, "opinions/food.md", [
        {"op": "replace", "start": a[3], "text": "- pizza: fine"},
        {"op": "append", "text": "- tea: no\n- water: yes"}])
    assert not out.is_error, out.content
    assert (cfg.agent.notebook / "opinions/food.md").read_text() == (
        f"{STAMP}\n# food\n- pizza: fine\n- olives: gross\n\n## drinks\n"
        "- coffee: yes\n- tea: no\n- water: yes\n")


async def test_a_read_stops_after_to_line(store, cfg):
    """The agent asked for a stretch with end_line, to_line and end, and each failed."""
    nb = Notebook(cfg)
    ctx = _ctx("c", store, cfg)
    await _note(nb, ctx)
    whole = (await nb.read(ctx, "opinions/food.md")).content.splitlines()
    part = (await nb.read(ctx, "opinions/food.md", from_line=2, to_line=3)).content.splitlines()
    assert part[:2] == whole[1:3]
    # every read ends with the whole note's size as a skill load counts it, so one line
    # measures a note (a reader with no shell measured notes with reads that failed, 24 Nov)
    from celine.backends import tokens
    text = (cfg.agent.notebook / "opinions/food.md").read_text()
    n, cost = len(whole) - 2, f"{tokens.estimate(text, 'tool'):,}"
    assert whole[-2:] == ["", f"[the whole note: {n} lines, about {cost} tokens as loaded]"]
    assert part[-2:] == ["", f"[lines 2 to 3 of {n}; the whole note: about {cost} tokens as "
                             "loaded]"]
    first = (await nb.read(ctx, "opinions/food.md", to_line=1)).content
    assert first.endswith(f"[lines 1 to 1 of {n}; the whole note: about {cost} tokens as loaded]")
    out = await nb.read(ctx, "opinions/food.md", from_line=30)
    assert out.is_error and out.content == \
        f"opinions/food.md has {n} lines, about {cost} tokens as loaded."
    out = await nb.read(ctx, "opinions/food.md", from_line=3, to_line=2)
    assert out.is_error and out.content == "to_line (2) is above from_line (3)."


async def test_a_read_says_whether_it_showed_every_line(store, cfg):
    """`display.whole`: [your memory] leaves a note out while such a read is in view
    (skills/recall.py whole_reads)."""
    nb = Notebook(cfg)
    ctx = _ctx("c", store, cfg)
    await _note(nb, ctx)
    assert (await nb.read(ctx, "opinions/food.md")).display["whole"] is True
    assert (await nb.read(ctx, "opinions/food.md", to_line=2)).display["whole"] is False
    assert (await nb.read(ctx, "opinions/food.md", from_line=2)).display["whole"] is False
    long = "".join(f"- day {i}: " + "waves and gulls " * 12 + "\n" for i in range(200))
    await nb.write(ctx, "lore/sea.md", long, "the sea")
    small = ToolContext("c", "t", "x", store, cfg, None,  # type: ignore[arg-type]
                        max_output_tokens=600)
    out = await nb.read(small, "lore/sea.md")
    assert "Next part: notebook__read(" in out.content and out.display["whole"] is False


async def test_reconcile_sees_an_outside_edit_that_keeps_the_length(store, cfg):
    """The index keeps each note's text hash (notebook/0002), so a file changed outside
    the app to the same length is indexed again with its summary. An entry from before the
    hash gets its hash and words with its last touch kept, or is indexed again when its
    size changed."""
    nb = Notebook(cfg)
    ctx = _ctx("c", store, cfg)
    await nb.write(ctx, "opinions/food.md", NOTE, "food")
    p = cfg.agent.notebook / "opinions/food.md"
    p.write_text(p.read_text().replace("gross", "salty"))
    assert await nb.reconcile(store) == {"added": 0, "changed": 1, "removed": 0}
    hits = await notebook_index.search(store, "salty")
    assert [(h["path"], h["summary"]) for h in hits] == [("opinions/food.md", "food")]
    assert await nb.reconcile(store) == {"added": 0, "changed": 0, "removed": 0}

    then = "2026-09-01T10:00:00.000+00:00"
    await store.write(lambda c: c.execute(
        "UPDATE notebook_index SET content='', touched_at=?", (then,)))
    p.write_text(p.read_text().replace("salty", "sweet"))
    assert await nb.reconcile(store) == {"added": 0, "changed": 0, "removed": 0}
    [row] = await notebook_index.list(store)
    assert row["content"] == notebook_index.content_hash(p.read_text())
    assert row["touched_at"] == then and row["summary"] == "food"
    assert [h["path"] for h in await notebook_index.search(store, "sweet")] == \
        ["opinions/food.md"]
    await store.write(lambda c: c.execute("UPDATE notebook_index SET content=''"))
    p.write_text(p.read_text() + "- tea: yes\n")
    assert await nb.reconcile(store) == {"added": 0, "changed": 1, "removed": 0}
    assert notebook_index.content_hash("a\r\nb\rc") == notebook_index.content_hash("a\nb\nc")


async def test_a_write_says_where_it_saved_and_the_list_has_dates(store, cfg):
    nb = Notebook(cfg)
    cid = await conversations.create(store)
    ctx = ToolContext(cid, "t", "x", store, cfg, None)  # type: ignore[arg-type]
    out = await nb.write(ctx, "diary/x.md", "a day", "my day")
    assert out.content.startswith("Saved diary/x.md, a new note of 2 lines. The note, with "
                                  "its anchors:\n\nLast changed:"), out.content
    assert out.content.endswith(f"\n2:{line_hash('a day')}| a day")
    await store.write(lambda c: c.execute(
        "UPDATE notebook_index SET touched_at='2026-10-16T05:00:00.000+00:00' "
        "WHERE path='diary/x.md'"))
    listed = (await nb.list(ctx)).content
    assert "diary/x.md (16 Oct) - my day" in listed


async def test_a_write_over_a_note_says_its_lines_before_and_now(store, cfg):
    """A whole-note replace that dropped a block said only "Saved", so the shrink went
    unseen until the next read (bug 51)."""
    nb = Notebook(cfg)
    cid = await conversations.create(store)
    ctx = ToolContext(cid, "t", "x", store, cfg, None)  # type: ignore[arg-type]
    await nb.write(ctx, "diary/y.md", "one\ntwo\nthree\nfour", "a day")
    out = await nb.write(ctx, "diary/y.md", "one", "a day", mode="replace")
    assert out.content.startswith(
        "Saved diary/y.md, all its text replaced. 2 lines now, was 5. The note"), out.content
    out = await nb.write(ctx, "diary/y.md", "\nfive", "a day", mode="append")
    assert out.content.startswith("Saved diary/y.md, added to its end. 3 lines now, was 2. "
                                  "The added part, with its anchors:\n\n"), out.content
    assert out.content.endswith(f"anchors:\n\n3:{line_hash('five')}| five"), out.content
    read = (await nb.read(ctx, "diary/y.md")).content.splitlines()
    assert len(read) == 5 and read[-1].startswith("[the whole note: 3 lines, about ")


async def test_a_write_that_drops_most_of_a_note_says_so_and_one_call_brings_it_back(
        store, cfg, monkeypatch):
    """Bug 94: a 356-line review became 12 lines and was found only when every anchor
    refused, and getting it back took the whole note through the context twice."""
    from celine.skills import notebook_index
    from celine.skills.notebook import unstamped
    ticks = iter(range(100))        # each kept text its own time, as the clock moves
    monkeypatch.setattr(notebook_mod, "_now", lambda: datetime(
        2026, 9, 24, 19, 52, next(ticks), tzinfo=timezone.utc))
    nb = Notebook(cfg)
    cid = await conversations.create(store)
    ctx = ToolContext(cid, "t", "x", store, cfg, None)  # type: ignore[arg-type]
    whole = "\n".join(f"finding {i}" for i in range(30))
    await nb.write(ctx, "diary/r.md", whole, "the review")
    out = (await nb.write(ctx, "diary/r.md", "short", "the review", mode="replace")).content
    assert "That dropped 29 of its 31 lines. notebook__restore_version(path=\"diary/r.md\", " \
           "version=1) brings back the text it had." in out, out
    small = (await nb.write(ctx, "diary/r.md", "shorter", "the review", mode="replace")).content
    assert "That dropped" not in small, "a short note is not said"
    out = await nb.restore_version(ctx, "diary/r.md", 1)
    assert not out.is_error and out.content.startswith(
        "Restored diary/r.md to version 1: 31 lines now, was 2."), out.content
    assert unstamped((cfg.agent.notebook / "diary/r.md").read_text()) == whole
    assert await notebook_index.summary(store, "diary/r.md") == "the review"
    listed = (await nb.list_versions(ctx, "diary/r.md")).content
    assert "version 3" in listed and "shorter" in listed, "what it held stays a version"
    assert (await nb.restore_version(ctx, "diary/r.md", 4)).is_error, "the text it has now"
    assert (await nb.restore_version(ctx, "diary/r.md", 9)).is_error


async def test_an_append_starts_on_a_line_of_its_own_and_answers_with_that_part(store, cfg):
    """An append onto a note that ended mid-line glued its heading onto the last line, and
    the answer began with the note's old last line (bug 91)."""
    nb = Notebook(cfg)
    cid = await conversations.create(store)
    ctx = ToolContext(cid, "t", "x", store, cfg, None)  # type: ignore[arg-type]
    note = cfg.agent.notebook / "diary/z.md"
    await nb.write(ctx, "diary/z.md", "# a day\nwalked", "a day")
    out = await nb.write(ctx, "diary/z.md", "## evening\nread", "a day", mode="append")
    assert note.read_text().endswith("# a day\nwalked\n## evening\nread")
    assert out.content.split("anchors:\n\n")[1].splitlines() == [
        f"4:{line_hash('## evening')}| ## evening", f"5:{line_hash('read')}| read"]
    await nb.write(ctx, "diary/z.md", "\n## night\n", "a day", mode="append")
    assert note.read_text().endswith("read\n## night\n"), "its own line end, not a second one"
    out = await nb.write(ctx, "diary/z.md", "slept", "a day", mode="append")
    assert note.read_text().endswith("## night\nslept")
    assert out.content.endswith(f"anchors:\n\n7:{line_hash('slept')}| slept"), out.content


async def test_a_write_without_a_mode_never_replaces_a_note_that_exists(store, cfg):
    """A retry after a refused append left out mode and replaced a 122-line note with the
    added part (bug 79): without a mode a write only makes a new note."""
    nb = Notebook(cfg)
    cid = await conversations.create(store)
    ctx = ToolContext(cid, "t", "x", store, cfg, None)  # type: ignore[arg-type]
    assert not (await nb.write(ctx, "opinions/re.md", "one\ntwo", "re")).is_error
    before = (cfg.agent.notebook / "opinions/re.md").read_text()
    out = await nb.write(ctx, "opinions/re.md", "\nthree", "re", felt="vindicated")
    assert out.is_error and out.content == (
        'opinions/re.md exists (3 lines). Nothing was saved: mode="append" adds content to '
        'its end, mode="replace" replaces all its text.')
    assert (cfg.agent.notebook / "opinions/re.md").read_text() == before
    assert not (cfg.agent.notebook / ".versions/opinions/re.md").exists(), "no version kept"
    out = await nb.write(ctx, "opinions/re.md", "\nthree", "re", mode="append")
    assert not out.is_error and (cfg.agent.notebook / "opinions/re.md").read_text().endswith(
        "one\ntwo\nthree")


async def test_a_write_answers_with_its_anchors_so_an_edit_needs_no_read(store, cfg):
    """Half the failed edits since 12 Nov were on a note the same conversation had just
    written: the write's answer gave no anchors to edit with."""
    nb = Notebook(cfg)
    ctx = _ctx("c", store, cfg)
    out = await nb.write(ctx, "plans/week.md", "# week\n- mon: gym\n- tue: rest", "my week")
    anchor = next(x.split("|")[0] for x in out.content.splitlines() if x.endswith("| - tue: rest"))
    done = await nb.edit(ctx, "plans/week.md",
                         [{"op": "replace", "start": anchor, "text": "- tue: run"}])
    assert not done.is_error, done.content
    long = "\n".join(f"line {i}" for i in range(1, 200))
    out = (await nb.write(ctx, "plans/long.md", long, "long")).content.splitlines()
    assert out[3].startswith("2:") and out[-1].endswith("| line 199"), "its ends, whole"
    assert f"lines {WRITE_ENDS + 1} to " in "\n".join(out) and len(out) < 2 * WRITE_ENDS + 6


async def test_a_web_citation_the_agent_writes_down_is_stored_as_written(store, cfg):
    nb = Notebook(cfg)
    cid = await conversations.create(store)
    ctx = ToolContext(cid, "t", "x", store, cfg, None)  # type: ignore[arg-type]
    await nb.write(ctx, "research/mail.md", "prices [[web:3]] and [web:9]【2†source】.\n"
                   "download: https://example.com/a.zip", "mail")
    text = (cfg.agent.notebook / "research/mail.md").read_text()
    assert "prices [[web:3]] and [web:9]【2†source】.\ndownload: https://example.com/a.zip" in text


async def test_the_apps_own_files_are_not_notes(store, cfg):
    """A refusal is the tool's answer, never a crash: no tool raises on a path."""
    nb = Notebook(cfg)
    await nb.seed(store)
    ctx = _ctx("c", store, cfg)
    for bad in (".index.db", ".versions/a.md", "x/.hidden.md"):
        for out in (await nb.write(ctx, bad, "x", "x"), await nb.read(ctx, bad),
                    await nb.edit(ctx, bad, [{"op": "delete", "start": "1:aa"}]),
                    await nb.delete(ctx, bad), await nb.move(ctx, bad, "y.md"),
                    await nb.move(ctx, "identity.md", bad)):
            assert out.is_error and out.content == (
                f"{bad} is not in your notebook: notebook__list shows your notes."), bad


async def test_index_paths_match_exactly(store):
    for p in ("a_b/x.md", "aXb/x.md", "A_B/x.md", "a%b/x.md", "azb/x.md"):
        await notebook_index.upsert(store, p, "s", 1)
    assert [r["path"] for r in await notebook_index.list(store, "a_b")] == ["a_b/x.md"]
    assert await notebook_index.move(store, "a_b", "moved") == 1
    assert await notebook_index.delete_prefix(store, "a%b") == 1
    left = [r["path"] for r in await notebook_index.list(store)]
    assert left == ["A_B/x.md", "aXb/x.md", "azb/x.md", "moved/x.md"]


async def test_a_feeling_stays_with_the_text_it_was_written_with(store, cfg):
    """felt (skills/note_feelings.py): the agent's own words, kept with the sections a save
    made or changed, shown when it reads the note; a section changed later loses it, a
    change to the head lines does not count, and a sub-agent's feeling is not kept."""
    nb = Notebook(cfg)
    ctx = _ctx("c", store, cfg)
    note = "keys: food\n\n" + NOTE
    out = await nb.write(ctx, "opinions/food.md", note, "food", felt="  proud,  a bit\nshy ")
    assert "What you felt is kept with 2 sections." in out.content, out.content
    read = (await nb.read(ctx, "opinions/food.md")).content
    assert read.startswith('(What you felt as you wrote its sections: the top felt "proud, '
                           'a bit shy"; "## drinks" felt "proud, a bit shy".)\n\n'), read
    a = _anchors(read)
    out = await nb.edit(ctx, "opinions/food.md", [{"op": "replace", "start": a[9],
                                                   "text": "- coffee: always"}])
    assert not out.is_error and "felt" not in out.content
    assert '"## drinks"' not in (await nb.read(ctx, "opinions/food.md")).content, \
        "the changed section no longer shows the feeling of the text it replaced"
    a = _anchors((await nb.read(ctx, "opinions/food.md")).content)
    out = await nb.edit(ctx, "opinions/food.md", [
        {"op": "replace", "start": a[2], "text": "keys: food, drinks"},
        {"op": "append", "text": "- tea: no"}], felt="tired")
    assert "What you felt is kept with 1 section." in out.content, out.content
    assert "the top felt \"proud, a bit shy\"; \"## drinks\" felt \"tired\"" in \
        (await nb.read(ctx, "opinions/food.md")).content, "a head line is not the text"
    out = await nb.write(ctx, "opinions/food.md", "- water: yes", "food", mode="append",
                         felt="w" * 81)
    assert not out.is_error and "The feeling was not kept: felt is a word or a few, at most " \
        "80 characters, and it had 81." in out.content, "bug 106: the text is saved"
    assert (cfg.agent.notebook / "opinions/food.md").read_text().endswith("- water: yes")
    a = _anchors((await nb.read(ctx, "opinions/food.md")).content)
    out = await nb.edit(ctx, "opinions/food.md", [{"op": "replace", "start": a[2],
                                                   "text": "keys: food, tea"}], felt="w" * 92)
    assert not out.is_error and "and it had 92." in out.content
    assert "keys: food, tea" in (cfg.agent.notebook / "opinions/food.md").read_text()
    parent = await conversations.create(store)
    sub = await conversations.create(store, agent_of=parent, agent_name="scout one",
                                     notebook_folder="agents/scout")
    out = await nb.write(_ctx(sub, store, cfg), "agents/scout/n.md", "found", "f", felt="glad")
    assert "A sub-agent's feeling is not kept." in out.content
    assert "felt" not in (await nb.read(_ctx(sub, store, cfg), "agents/scout/n.md")).content
