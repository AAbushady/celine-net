"""Celine's retrieval: a trashed chat stays out."""
from __future__ import annotations

from celine.kb.retrieve import resolve, retrieve

from kb_fixtures import (
    CTX,
    H,
    T21,
    T22,
    T23,
    WordReranker,
    archive_skill,
    build,
    embed_cfg,
    fake_embed,
)


def test_a_trashed_chat_stays_out_of_meaning_search_too(tmp_path, monkeypatch):
    """The word legs left trashed chats out of an "all" scope; the meaning leg and the
    passage words brought them back."""
    from celine.kb import semantic
    kbs = build(tmp_path)
    wa = kbs.get("whatsapp")
    monkeypatch.setattr(semantic, "embed_sync", fake_embed)
    semantic.build(embed_cfg(), wa, CTX)
    chat, text = wa.file.read_sync(lambda c: c.execute(
        "SELECT chat_id, text FROM passages WHERE text LIKE '%mast%'").fetchone())

    def embed(texts):
        return [fake_embed(None, [text])[0] for _ in texts]
    embed.fp = None                             # type: ignore[attr-defined]
    found = retrieve(kbs, ["zzzq"], resolve(kbs, kb_ids="whatsapp"), about=[text], embed=embed)
    assert chat in {e.chat_id for e in found.episodes}
    wa.file.write_sync(lambda c: c.execute("UPDATE chats SET trashed = 1 WHERE id = ?", (chat,)))
    res = retrieve(kbs, ["zzzq"], resolve(kbs, kb_ids="whatsapp"), about=[text], embed=embed)
    assert chat not in {e.chat_id for e in res.episodes}


def test_a_slow_reranker_costs_a_search_one_budget_then_it_is_ranked_by_fusion(
        tmp_path, monkeypatch):
    """Celine's note: the reranker timing out failed whole searches (each of its three
    queries waited the full timeout, past the tool's own limit)."""
    from types import SimpleNamespace

    import httpx
    from celine.kb.retrieve import rerank
    waited = []
    clock = [100.0]

    def slow(url, json, headers, timeout):
        waited.append(timeout.read)
        clock[0] += 0.15
        return httpx.Response(200, json={"results": []})
    monkeypatch.setattr(rerank.httpx, "post", slow)
    monkeypatch.setattr(rerank, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    kbs = build(tmp_path)
    res = retrieve(kbs, ["celine"], resolve(kbs, kb_ids="whatsapp"),
                   about=["the celine floats", "a new mast", "which sails"],
                   reranker=rerank.HttpReranker("http://r/rerank", "m", timeout=0.2))
    assert len(waited) == 2 and waited[1] < 0.1, "the second call gets what is left"
    assert not res.reranked and res.episodes
    assert any(n.startswith("Reranker unavailable") for n in res.notes)


def test_the_exact_total_counts_what_the_hits_match(tmp_path):
    """The total said 0 next to episodes that matched: it counted on the plain word
    index, which does not fold "ü" to "ue"."""
    kbs = build(tmp_path)
    s = kbs.get("whatsapp").sink()
    grp = s.chat("123-456@g.us", kind="group")
    for i in range(3):
        s.message(grp, f"m{i}", ts=T23 + (i + 1) * H, text="Müller kommt gleich",
                  from_me=True)
    s.close()
    res = retrieve(kbs, ["mueller"], resolve(kbs, kb_ids="whatsapp"), mode="all")
    assert res.totals == {"mueller": 3} and sum(res.years.values()) == 3


def test_a_whatsapp_group_reads_by_its_name_never_its_id(tmp_path):
    from celine.kb.chat import chat_cards
    kbs = build(tmp_path)
    wa = kbs.get("whatsapp")
    gid = wa.file.read_sync(lambda c: c.execute(
        "SELECT id FROM chats WHERE key = '123-456@g.us'").fetchone()[0])
    assert wa.file.read_sync(lambda c: chat_cards(c, {gid}))[gid]["name"] == "Chess club"
    for stored in (None, "123-456@g.us"):          # no subject in the archive
        wa.file.write_sync(lambda c, s=stored: c.execute(
            "UPDATE chats SET name = ? WHERE id = ?", (s, gid)))
        assert wa.file.read_sync(lambda c: chat_cards(c, {gid}))[gid]["name"] == "group 3456"
        assert wa.get_chat(gid)["name"] == "group 3456"


def test_look_up_lists_the_chats_a_person_writes_in(tmp_path, monkeypatch):
    from types import SimpleNamespace
    import anyio
    skill = archive_skill(monkeypatch, build(tmp_path))
    out = anyio.run(lambda: skill.look_up(SimpleNamespace(turn_id=None, store=None),
                                          name="Bea")).content
    assert "their chats, most messages first:" in out
    assert "chat whatsapp:2 Chess club (group), 3 by them" in out
    assert 'written_by=["whatsapp:3"]' in out


def test_a_name_in_written_by_or_scope_is_looked_up_not_refused(tmp_path, monkeypatch):
    from types import SimpleNamespace
    import anyio
    skill = archive_skill(monkeypatch, build(tmp_path))
    ctx = SimpleNamespace(turn_id=None, store=None, max_output_tokens=None, emit=None,
                          conversation_id="c")
    out = anyio.run(lambda: skill.count(ctx, by="person", scope=["Chess club"],
                                        written_by=["Bea"]))
    assert not out.is_error, out.content
    assert "Bea" in out.content and "Chess club" in out.content


def test_a_source_name_in_scope_is_its_source_in_any_case(tmp_path):
    """"ALL" or "Whatsapp" went to the chat names, where one chat that merely contains
    the word was taken as the scope."""
    from celine.skills.archive import check_scope
    kbs = build(tmp_path)
    assert check_scope(kbs, ["whatsapp"])[:2] == ("platforms", ["whatsapp"])
    for word in ("WHATSAPP", "WhatsApp", "Whatsapp"):
        assert check_scope(kbs, [word])[:2] == ("platforms", ["whatsapp"])
    assert check_scope(kbs, ["Discord"])[:2] == ("platforms", ["discord"])
    assert check_scope(kbs, ["ALL"])[0] == "all"
    assert check_scope(kbs, ["Everything"])[0] == "all"
    assert check_scope(kbs, ["Chess club"])[:3] == ("chats", [], ["Chess club"])


def test_a_source_word_that_is_also_a_chat_name_is_refused(tmp_path):
    from celine.skills.archive import check_scope
    kbs = build(tmp_path)
    s = kbs.get("whatsapp").sink()
    named = s.chat("777-1@g.us", kind="group", name="Discord")
    everyone = s.chat("777-2@g.us", kind="group", name="All")
    s.message(named, "n1", ts=T23, text="a group called like the source")
    s.message(everyone, "e1", ts=T23, text="a group called all")
    s.close()
    kind, _, _, bad = check_scope(kbs, ["Discord"])
    assert kind == "" and bad == ("'Discord' names the source discord and the chat "
                                  "whatsapp:4: pass \"discord\" or the chat reference.")
    kind, _, _, bad = check_scope(kbs, ["ALL"])
    assert kind == "" and "names every chat and the chat whatsapp:5" in bad
    assert check_scope(kbs, ["discord"])[:2] == ("platforms", ["discord"])
    assert check_scope(kbs, ["all"])[0] == "all"
    assert check_scope(kbs, ["whatsapp:4"])[:3] == ("chats", [], ["whatsapp:4"])


def test_me_is_an_exact_word_in_written_by(tmp_path):
    from celine.kb.retrieve.scope import resolve
    kbs = build(tmp_path)
    assert resolve(kbs, people=["me"]).me
    try:
        got = resolve(kbs, people=["ME"])
    except ValueError:
        return
    assert not got.me


def test_a_reranker_error_answer_says_its_words(monkeypatch):
    import httpx
    import pytest
    from celine.kb.retrieve import rerank
    monkeypatch.setattr(rerank.httpx, "post", lambda url, json, headers, timeout: httpx.Response(
        400, json={"error": {"message": "the model is not a reranker"}}))
    with pytest.raises(rerank.RerankError, match="^the reranker said 400: the model is not a reranker$"):
        rerank.HttpReranker("http://r/rerank", "m").score("q", ["a doc"])


def test_a_reranker_counts_in_its_providers_hour(tmp_path, monkeypatch):
    """Requests per hour 1 on the reranker's provider: the second call fails with the
    sentence before the server is asked."""
    import httpx
    import pytest
    from celine.boot import load
    from celine.kb.retrieve import rerank
    from settings_fixtures import scratch
    scratch(tmp_path, monkeypatch, roles={"reranker": {"chain": ["rr/rank"]}}, providers={
        "rr": {"kind": "llama-swap", "base_url": "http://rr:8080/v1", "label": "Ranker",
               "options": {"max_per_hour": 1}, "models": {"rank": {"caps": ["rerank"]}}}})
    asked = []
    monkeypatch.setattr(rerank.httpx, "post", lambda url, json, headers, timeout: (
        asked.append(url), httpx.Response(200, json={"results": [{"index": 0,
                                                                   "relevance_score": 1}]}))[1])
    from celine.backends.router import app_router
    cfg = load()
    app_router(cfg).now = lambda: 100.0
    assert rerank.from_config(cfg).score("q", ["a doc"]) == [1.0]
    with pytest.raises(rerank.RerankError, match="^Ranker reached its 1 request this hour.$"):
        rerank.from_config(cfg).score("q", ["a doc"])
    assert asked == ["http://rr:8080/v1/rerank"]


# ---- exact words: counted first, kept, and in time order -------------------------------

def test_words_no_message_has_end_the_search_before_anything_is_embedded(tmp_path):
    """Words nobody typed came back as the nearest windows by meaning, shown as matches."""
    kbs = build(tmp_path)
    asked = []

    def embed(texts):
        asked.append(texts)
        return fake_embed(None, texts)
    embed.fp = None                             # type: ignore[attr-defined]
    res = retrieve(kbs, ["zzzq"], resolve(kbs), embed=embed, reranker=WordReranker())
    assert asked == [] and res.episodes == []
    assert res.totals == {"zzzq": 0} and res.absent == ["zzzq"]


def test_an_absent_word_beside_present_ones_or_a_description_is_named(tmp_path):
    kbs = build(tmp_path)
    for about in (None, ["the boat which floats"]):
        res = retrieve(kbs, ["celine", "zzzq"], resolve(kbs, kb_ids="whatsapp"),
                       about=about, reranker=WordReranker())
        assert res.episodes and res.absent == ["zzzq"]
        assert res.totals == {"celine": 3, "zzzq": 0}
        assert "No message in scope has the exact word zzzq." in res.notes


def test_a_phrase_matches_only_itself_never_any_of_its_words(tmp_path):
    """A phrase with few hits fell back to any of its words, and those lines were marked
    as matches."""
    kbs = build(tmp_path)
    res = retrieve(kbs, ["new clock"], resolve(kbs, kb_ids="whatsapp"))
    assert res.totals == {'"new clock"': 1}
    assert [m.text for e in res.episodes for m in e.lines if m.id in e.hits] == \
        ["i'll bring a new clock"]


def _many_later_mentions(kbs):
    """Eighty messages between the first and the last mention that word search ranks
    above both."""
    s = kbs.get("whatsapp").sink()
    grp = s.chat("900-1@g.us", kind="group", name="Regatta crew")
    for i in range(80):
        s.message(grp, f"r{i}", ts=T22 + (i + 1) * H, text=f"celine celine {i}")
    s.close()


def test_order_first_and_last_bring_the_first_and_last_mention_of_a_word(tmp_path):
    """The earliest (latest) slots were kept for the `about` sentences only: the first
    mention of a word fell below the fifty candidates a busier chat filled."""
    kbs = build(tmp_path)
    _many_later_mentions(kbs)
    first = retrieve(kbs, ["celine"], resolve(kbs, kb_ids="whatsapp"), order="first",
                     reranker=WordReranker())
    assert first.episodes[0].start_ts == T21
    last = retrieve(kbs, ["celine"], resolve(kbs, kb_ids="whatsapp"), order="last",
                    reranker=WordReranker())
    assert last.episodes[0].end_ts == T23 + 5 * H


def test_the_reranker_leaves_out_what_does_not_fit_in_every_mode_but_never_a_word(
        tmp_path, monkeypatch):
    """In best mode the lowest score kept nothing out; in the other modes it dropped the
    windows that had the exact word."""
    from celine.kb import semantic
    kbs = build(tmp_path)
    monkeypatch.setattr(semantic, "embed_sync", fake_embed)
    semantic.build(embed_cfg(), kbs.get("whatsapp"), CTX)

    def embed(texts):
        return fake_embed(None, texts)
    embed.fp = None                             # type: ignore[attr-defined]

    class MastOnly:
        def score(self, query, docs):
            return [1.0 if "mast" in d else -100.0 for d in docs]

    for order, mode in (("best", "best"), ("first", "best"), ("best", "all")):
        res = retrieve(kbs, ["regatta"], resolve(kbs, kb_ids="whatsapp"),
                       about=["a new mast for the boat"], order=order, mode=mode,
                       embed=embed, reranker=MastOnly())
        shown = {m.text for e in res.episodes for m in e.lines}
        assert "my celine needs a new mast" in shown, (order, mode)
        assert "celine regatta on sunday" in shown, (order, mode)
        assert "chess tonight?" not in shown and "unrelated: dinner on friday?" not in shown
        assert res.below > 0
