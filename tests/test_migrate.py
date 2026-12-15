"""Migrations: 0001_schema is the whole schema of celine.db, log/0001_schema that of
log.db, notebook/0001_schema that of the notebook's index; later files apply on top in
order; a database older than its first file is refused."""
from __future__ import annotations

import shutil
import sqlite3

import pytest

import celine.db.migrate as m
from celine.db.migrate import MIGRATIONS_DIR, log_path, migrate, migrate_all, notebook_db

EXPECTED_TABLES = {
    "conversations", "messages", "tool_calls", "turns", "jobs",
    "tool_overrides", "blobs", "attachments", "mcp_tools", "kv",
    "identities", "identity_members", "terminals",
    "missions", "messages_fts", "artifacts", "artifact_versions",
    "artifact_errors", "artifact_data", "shares", "intercom", "intercom_deliveries",
    "intercom_archive",
    "message_context", "media_batches", "context_state", "runs", "moods",
    "guard_decisions", "agent", "text_versions", "compactions", "freezes", "guard_passes", "work",
    "tabs", "bugreports", "plans", "push_subscriptions", "model_grants", "model_requests", "needs",
    "quick_lines", "run_amends",
}
LOG_TABLES = {"events", "global_events", "raw_responses", "requests", "terminal_commands"}
NOTEBOOK_TABLES = {"notebook_index", "notebook_fts"}
LATEST = 57


def _version(db) -> int:
    c = sqlite3.connect(db)
    try:
        return c.execute("PRAGMA user_version").fetchone()[0]
    finally:
        c.close()


def _tables(db) -> set[str]:
    c = sqlite3.connect(db)
    try:
        return {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    finally:
        c.close()


def test_a_fresh_database_gets_every_table_and_its_words_are_searchable(tmp_path):
    db = tmp_path / "celine.db"
    assert migrate_all(db) == LATEST and _version(db) == LATEST
    tables = _tables(db)
    assert EXPECTED_TABLES <= tables and not (LOG_TABLES | NOTEBOOK_TABLES) & tables
    logs = _tables(log_path(db))
    assert LOG_TABLES <= logs and not (EXPECTED_TABLES | NOTEBOOK_TABLES) & logs
    notes = _tables(notebook_db(db))
    assert NOTEBOOK_TABLES <= notes and not (EXPECTED_TABLES | LOG_TABLES) & notes
    for f, n in ((log_path(db), 2), (notebook_db(db), 3)):
        assert sqlite3.connect(f).execute("PRAGMA user_version").fetchone() == (n,)
    c = sqlite3.connect(db)
    c.execute("INSERT INTO conversations(id, title, next_seq, created_at, updated_at) "
              "VALUES('c1', 't', 1, 'x', 'x')")
    c.execute("INSERT INTO messages(id, conversation_id, role, content, created_at) "
              "VALUES('m1', 'c1', 'user', 'find the lighthouse photo', 'x')")
    assert c.execute("SELECT count(*) FROM messages_fts WHERE messages_fts MATCH "
                     "'lighthouse'").fetchone() == (1,)
    assert c.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    c.commit()
    c.close()
    c = sqlite3.connect(db)
    c.execute(f"PRAGMA user_version = {LATEST + 1}")
    c.commit()
    c.close()
    with pytest.raises(RuntimeError, match="only knows"):
        migrate(db)                     # a database from a newer build is left alone


def test_the_schema_never_runs_twice_and_an_older_database_is_refused(tmp_path, monkeypatch):
    d = tmp_path / "migrations"
    d.mkdir()
    (d / "0002_schema.sql").write_text("CREATE TABLE kv(k TEXT PRIMARY KEY, v TEXT NOT NULL);\n")
    monkeypatch.setattr(m, "MIGRATIONS_DIR", d)
    db = tmp_path / "celine.db"
    assert migrate(db) == 2
    (d / "0002_schema.sql").write_text("this is not sql;")
    assert migrate(db) == 2, "the schema never runs twice"
    c = sqlite3.connect(db)
    c.execute("PRAGMA user_version = 1")
    c.commit()
    c.close()
    with pytest.raises(RuntimeError, match="older than 0002_schema.sql"):
        migrate(db)


def test_later_migrations_apply_in_order_on_top_of_the_schema(tmp_path, monkeypatch):
    d = tmp_path / "migrations"
    d.mkdir()
    shutil.copy(MIGRATIONS_DIR / "0001_schema.sql", d)
    monkeypatch.setattr(m, "MIGRATIONS_DIR", d)
    db = tmp_path / "celine.db"
    assert migrate(db) == 1
    (d / "0003_second.sql").write_text("ALTER TABLE later ADD COLUMN b TEXT;\n")
    (d / "0002_first.sql").write_text("CREATE TABLE later(a TEXT);\n")
    assert migrate(db) == 3 and _version(db) == 3
    c = sqlite3.connect(db)
    assert [r[1] for r in c.execute("PRAGMA table_info(later)")] == ["a", "b"]
    c.close()


def test_a_migration_that_breaks_foreign_keys_is_rolled_back(tmp_path, monkeypatch):
    d = tmp_path / "migrations"
    d.mkdir()
    (d / "0001_init.sql").write_text(
        "CREATE TABLE kv(k TEXT PRIMARY KEY, v TEXT);\n"
        "CREATE TABLE a(id INTEGER PRIMARY KEY);\n"
        "CREATE TABLE b(a_id INTEGER REFERENCES a(id));\n")
    (d / "0002_broken.sql").write_text("INSERT INTO b VALUES (7);\n")
    monkeypatch.setattr(m, "MIGRATIONS_DIR", d)
    db = tmp_path / "x.db"
    for _ in range(2):
        with pytest.raises(RuntimeError, match="broken foreign key"):
            migrate(db)
    c = sqlite3.connect(db)
    assert c.execute("PRAGMA user_version").fetchone() == (1,)
    assert c.execute("SELECT count(*) FROM b").fetchone() == (0,)


def test_a_run_has_one_try(tmp_path):
    db = tmp_path / "celine.db"
    assert migrate(db) == LATEST
    c = sqlite3.connect(db)
    cols = {r[1] for r in c.execute("PRAGMA table_info(runs)")}
    assert not cols & {"attempt", "attempts", "not_before"}
    assert "tries" not in {r[1] for r in c.execute("PRAGMA table_info(work)")}
    assert {"conversation_id", "started_at", "finished_at"} <= cols
    c.close()


def test_0002_drops_the_message_trash_and_keeps_what_followed(tmp_path, monkeypatch):
    d = tmp_path / "migrations"
    d.mkdir()
    shutil.copy(MIGRATIONS_DIR / "0001_schema.sql", d)
    monkeypatch.setattr(m, "MIGRATIONS_DIR", d)
    db = tmp_path / "celine.db"
    assert migrate(db) == 1
    c = sqlite3.connect(db)
    c.execute("INSERT INTO conversations(id, title, next_seq, created_at, updated_at, "
              "active_leaf_id) VALUES('c', 't', 1, 'x', 'x', 'm4')")
    for mid, parent, trashed in (("m1", None, None), ("m2", "m1", "x"), ("m3", "m2", "x"),
                                 ("m4", "m3", None), ("t1", None, "x")):
        c.execute("INSERT INTO messages(id, conversation_id, parent_id, role, content, "
                  "created_at, trashed_at) VALUES(?, 'c', ?, 'user', ?, 'x', ?)",
                  (mid, parent, mid, trashed))
    c.commit()
    c.close()
    shutil.copy(MIGRATIONS_DIR / "0002_no_message_trash.sql", d)
    assert migrate(db) == 2
    c = sqlite3.connect(db)
    assert c.execute("SELECT id, parent_id FROM messages ORDER BY id").fetchall() == \
        [("m1", None), ("m4", "m1")], "the trashed ones go, what followed them stays"
    assert "trashed_at" not in {r[1] for r in c.execute("PRAGMA table_info(messages)")}
    assert c.execute("SELECT active_leaf_id FROM conversations").fetchone() == ("m4",)
    c.close()


def test_a_file_is_copied_before_a_migration_changes_it_and_the_last_copies_kept(
        tmp_path, monkeypatch):
    d = tmp_path / "migrations"
    d.mkdir()
    (d / "0001_init.sql").write_text("CREATE TABLE kv(k TEXT PRIMARY KEY, v TEXT);\n")
    monkeypatch.setattr(m, "MIGRATIONS_DIR", d)
    db = tmp_path / "x.db"
    assert migrate(db) == 1
    assert not list(tmp_path.glob("x.db.pre-*")), "a new file has nothing to keep"
    for n in range(2, 7):
        (d / f"{n:04d}_step.sql").write_text(f"INSERT INTO kv VALUES('{n}', 'x');\n")
        assert migrate(db) == n
    assert migrate(db) == 6, "nothing to apply, nothing copied"
    assert sorted(p.name for p in tmp_path.glob("x.db.pre-*")) == \
        [f"x.db.pre-{n}.bak" for n in range(6 - m.COPIES_KEPT + 1, 7)]
    c = sqlite3.connect(tmp_path / "x.db.pre-6.bak")
    assert c.execute("PRAGMA user_version").fetchone() == (5,)
    assert [r[0] for r in c.execute("SELECT k FROM kv ORDER BY k")] == ["2", "3", "4", "5"]


def test_a_retry_after_a_failed_upgrade_keeps_the_copy_from_before_it(tmp_path, monkeypatch):
    d = tmp_path / "migrations"
    d.mkdir()
    (d / "0001_init.sql").write_text("CREATE TABLE kv(k TEXT PRIMARY KEY);\nINSERT INTO kv VALUES('a');\n")
    monkeypatch.setattr(m, "MIGRATIONS_DIR", d)
    db = tmp_path / "x.db"
    assert migrate(db) == 1
    (d / "0002_drop.sql").write_text("DELETE FROM kv;\n")
    (d / "0003_bad.sql").write_text("INSERT INTO nope VALUES(1);\n")
    for _ in range(2):
        with pytest.raises(sqlite3.OperationalError):
            migrate(db)
    c = sqlite3.connect(tmp_path / "x.db.pre-3.bak")
    assert c.execute("SELECT k FROM kv").fetchall() == [("a",)]


def _notebook_chain(tmp_path, upto: int):
    """The notebook index's migrations up to `upto`, in a folder of their own."""
    d = tmp_path / f"notebook-{upto}"
    d.mkdir()
    for p in sorted(m.NOTEBOOK_MIGRATIONS.glob("*.sql"))[:upto]:
        shutil.copy(p, d)
    return d


def test_notebook_0002_keeps_every_entry_with_an_empty_hash(tmp_path):
    """An index from before the text hash upgrades in place: its entries and their words
    stay, each hash '' until startup's reconcile fills it in (skills/notebook.py)."""
    db = tmp_path / "notebook" / ".index.db"
    assert migrate(db, _notebook_chain(tmp_path, 1)) == 1
    c = sqlite3.connect(db)
    c.execute("INSERT INTO notebook_index(path, summary, bytes, touched_at, created_at) "
              "VALUES('lore/sea.md', 'the sea', 5, 't1', 't0')")
    c.execute("INSERT INTO notebook_fts(path, summary, body) "
              "VALUES('lore/sea.md', 'the sea', 'waves')")
    c.commit()
    c.close()
    assert migrate(db, _notebook_chain(tmp_path, 2)) == 2
    c = sqlite3.connect(db)
    assert c.execute("SELECT path, summary, bytes, touched_at, created_at, content "
                     "FROM notebook_index").fetchall() == \
        [("lore/sea.md", "the sea", 5, "t1", "t0", "")]
    assert c.execute("SELECT path FROM notebook_fts WHERE notebook_fts MATCH 'waves'"
                     ).fetchall() == [("lore/sea.md",)]
    c.close()
    assert (db.parent / ".index.db.pre-2.bak").is_file(), "copied before"


def test_notebook_0003_adds_the_section_vectors_and_keeps_the_index(tmp_path):
    """An index at version 2 upgrades in place: its entries, words and hashes stay, and
    the section vectors' tables come empty, for Recall by meaning's first pass
    (skills/note_vectors.py)."""
    db = tmp_path / "notebook" / ".index.db"
    assert migrate(db, _notebook_chain(tmp_path, 2)) == 2
    c = sqlite3.connect(db)
    c.execute("INSERT INTO notebook_index(path, summary, bytes, touched_at, created_at, "
              "content) VALUES('lore/sea.md', 'the sea', 5, 't1', 't0', 'h1')")
    c.execute("INSERT INTO notebook_fts(path, summary, body) "
              "VALUES('lore/sea.md', 'the sea', 'waves')")
    c.commit()
    c.close()
    assert migrate(db, m.NOTEBOOK_MIGRATIONS) == 3
    c = sqlite3.connect(db)
    assert c.execute("SELECT path, summary, bytes, touched_at, created_at, content "
                     "FROM notebook_index").fetchall() == \
        [("lore/sea.md", "the sea", 5, "t1", "t0", "h1")]
    assert c.execute("SELECT path FROM notebook_fts WHERE notebook_fts MATCH 'waves'"
                     ).fetchall() == [("lore/sea.md",)]
    for table in ("notebook_vec_notes", "notebook_vec_sections", "notebook_vecs",
                  "notebook_vec_meta"):
        assert c.execute(f"SELECT count(*) FROM {table}").fetchone() == (0,), table
    assert c.execute("PRAGMA integrity_check").fetchone() == ("ok",)
    c.close()
    assert (db.parent / ".index.db.pre-3.bak").is_file(), "copied before"


def test_0004_gives_each_sub_agent_call_the_link_of_its_conversation(tmp_path, monkeypatch):
    """A sub-agent's call names where its conversation opens (homes.of), as its display
    does from now on."""
    import json
    d = tmp_path / "migrations"
    d.mkdir()
    for f in ("0001_schema.sql", "0002_no_message_trash.sql", "0003_turn_end_hooks.sql"):
        shutil.copy(MIGRATIONS_DIR / f, d)
    monkeypatch.setattr(m, "MIGRATIONS_DIR", d)
    db = tmp_path / "celine.db"
    assert migrate(db) == 3
    c = sqlite3.connect(db)
    for cid, kind, agent_of, key, at in (
            ("chat", "chat", None, None, "x"), ("mis", "mission", None, None, "x"),
            ("run", "background", None, "run:r1:1", "x"),
            ("task", "background", None, None, "2026-10-21T10:00:00+00:00"),
            ("s-chat", "agent", "chat", None, "x"), ("s-mis", "agent", "mis", None, "x"),
            ("s-run", "agent", "run", None, "x"), ("s-task", "agent", "task", None, "x"),
            ("br", "background", None, "bridge:whatsapp", "x"), ("s-br", "agent", "br", None, "x")):
        c.execute("INSERT INTO conversations(id, kind, agent_of, trigger_key, created_at, "
                  "updated_at) VALUES(?, ?, ?, ?, ?, 'x')", (cid, kind, agent_of, key, at))
    c.execute("INSERT INTO runs(id, schedule, label, slot, night, state, conversation_id, "
              "created_at) VALUES('r1', 'diary', 'Diary', '2026-10-22T12:00:00+00:00', "
              "'2026-10-22', 'done', 'run', 'x')")
    c.execute("INSERT INTO messages(id, conversation_id, role, created_at) "
              "VALUES('m', 'chat', 'assistant', 'x')")
    subs = ("s-chat", "s-mis", "s-run", "s-task", "gone")
    for i, sub in enumerate((*subs, "s-br")):
        c.execute("INSERT INTO tool_calls(id, message_id, name, arguments, state, display) "
                  "VALUES(?, 'm', 'sub_agents__start', '{}', 'ok', ?)",
                  (f"c{i}", json.dumps({"name": "helper", "conversation_id": sub})))
    c.execute("INSERT INTO tool_calls(id, message_id, name, arguments, state, display) "
              "VALUES('other', 'm', 'notebook__read', '{}', 'ok', ?)",
              (json.dumps({"conversation_id": "chat"}),))
    c.commit()
    c.close()
    shutil.copy(next(MIGRATIONS_DIR.glob("0004_*.sql")), d)
    assert migrate(db) == 4
    c = sqlite3.connect(db)
    c.row_factory = sqlite3.Row
    shown = [json.loads(r[0]) for r in c.execute(
        "SELECT display FROM tool_calls WHERE id != 'other'")]
    got = {x["conversation_id"]: x.get("link", "-") for x in shown}
    assert got.pop("s-br") == "/chat/s-br", "a bridged chat's (a chat after 0005) opens with the agent's chats"
    # the links as homes.of gave them when this step was written (a run's by its night)
    assert got == {"s-chat": "/chat/s-chat", "s-mis": "/mission/s-mis",
                   "s-run": "/routines/2026-10-22/task/s-run",
                   "s-task": "/routines/2026-10-21/task/s-task", "gone": None}
    assert "link" not in json.loads(c.execute(
        "SELECT display FROM tool_calls WHERE id='other'").fetchone()[0]), "only the agent's calls"
    c.close()


def test_0005_makes_the_bridged_chats_plain_chats_and_drops_what_only_the_bridge_read(
        tmp_path, monkeypatch):
    """The bridge is gone: its conversations are chats like any other, and the marks it
    left in intercom rows and image batches go."""
    import json
    d = tmp_path / "migrations"
    d.mkdir()
    for f in sorted(MIGRATIONS_DIR.glob("000[1-4]_*.sql")):
        shutil.copy(f, d)
    monkeypatch.setattr(m, "MIGRATIONS_DIR", d)
    db = tmp_path / "celine.db"
    assert migrate(db) == 4
    c = sqlite3.connect(db)
    for cid, kind, key in (("wa", "background", "bridge:whatsapp"),
                           ("run", "background", "run:r1:1"), ("chat", "chat", None)):
        c.execute("INSERT INTO conversations(id, title, kind, trigger_key, created_at, "
                  "updated_at) VALUES(?, ?, ?, ?, 'x', 'x')", (cid, cid, kind, key))
    for i, data in enumerate(({"via": "whatsapp"}, {"via": "whatsapp", "sent": ["K1"]},
                              {"urgent": True}, {"source": "x"})):
        c.execute("INSERT INTO intercom(id, created_at, from_addr, to_addr, kind, data) "
                  "VALUES(?, 'x', 'user', 'agent:wa', 'message', ?)", (i + 1, json.dumps(data)))
    items = [{"state": "done", "bridged": True}, {"state": "failed"}]
    c.execute("INSERT INTO media_batches(id, kind, conversation_id, state, items, created_at) "
              "VALUES('b1', 'images', 'wa', 'done', ?, 'x')", (json.dumps(items),))
    c.commit()
    c.close()
    shutil.copy(next(MIGRATIONS_DIR.glob("0005_*.sql")), d)
    assert migrate(db) == 5
    c = sqlite3.connect(db)
    assert c.execute("SELECT id, kind, trigger_key FROM conversations ORDER BY id").fetchall() \
        == [("chat", "chat", None), ("run", "background", "run:r1:1"), ("wa", "chat", None)]
    assert [json.loads(r[0]) for r in c.execute("SELECT data FROM intercom ORDER BY id")] \
        == [{}, {}, {}, {"source": "x"}]
    assert json.loads(c.execute("SELECT items FROM media_batches").fetchone()[0]) == \
        [{"state": "done"}, {"state": "failed"}]
    c.close()


def test_a_python_step_runs_up_with_no_transaction_open_once(tmp_path):
    d = tmp_path / "migrations"
    d.mkdir()
    (d / "0001_init.sql").write_text("CREATE TABLE old(a TEXT);\nINSERT INTO old VALUES ('x');\n")
    (d / "0002_move.py").write_text(
        "def up(conn, db_path):\n"
        "    assert not conn.in_transaction\n"
        "    other = db_path.with_name('other.db')\n"
        "    conn.execute('ATTACH ? AS o', (str(other),))\n"
        "    if conn.execute(\"SELECT 1 FROM main.sqlite_master WHERE name = 'old'\").fetchone():\n"
        "        conn.execute('BEGIN')\n"
        "        conn.execute('CREATE TABLE IF NOT EXISTS o.moved(a TEXT)')\n"
        "        conn.execute('INSERT INTO o.moved SELECT a FROM main.old')\n"
        "        conn.execute('DROP TABLE main.old')\n"
        "        conn.execute('COMMIT')\n"
        "    conn.execute('DETACH o')\n")
    db = tmp_path / "x.db"
    assert migrate(db, d) == 2 and _version(db) == 2
    assert "old" not in _tables(db)
    c = sqlite3.connect(tmp_path / "other.db")
    assert c.execute("SELECT a FROM moved").fetchall() == [("x",)]
    c.close()
    # a crash between its commit and the bump runs it again: nothing moves twice
    c = sqlite3.connect(db)
    c.execute("PRAGMA user_version = 1")
    c.commit()
    c.close()
    assert migrate(db, d) == 2 and _version(db) == 2
    c = sqlite3.connect(tmp_path / "other.db")
    assert c.execute("SELECT count(*) FROM moved").fetchone() == (1,)
    c.close()


def test_0006_gives_each_call_with_its_own_files_a_files_block(tmp_path, monkeypatch):
    """Old rows read like new ones: a shell look's files leave display.attachments for
    the block; a browser shot its display names stays out of it; a call without files
    of its own is not touched. Run twice, the same."""
    import json
    d = tmp_path / "migrations"
    d.mkdir()
    for f in sorted(MIGRATIONS_DIR.glob("000[1-5]_*.sql")):
        shutil.copy(f, d)
    monkeypatch.setattr(m, "MIGRATIONS_DIR", d)
    db = tmp_path / "celine.db"
    assert migrate(db) == 5
    c = sqlite3.connect(db)
    c.execute("INSERT INTO conversations(id, kind, created_at, updated_at) "
              "VALUES('c', 'chat', 'x', 'x')")
    c.execute("INSERT INTO messages(id, conversation_id, role, created_at) "
              "VALUES('m', 'c', 'assistant', 'x')")
    look = {"paths": ["a.png"], "attachments": [{"id": "a1", "filename": "a.png"}]}
    shot = {"tab": "main", "shot": {"id": "a2"}}
    for cid, name, display in (("look", "shell__look", look), ("shot", "browser__look", shot),
                               ("send", "shell__send", {"attachments": [{"id": "a3"}]})):
        c.execute("INSERT INTO tool_calls(id, message_id, name, arguments, state, display) "
                  "VALUES(?, 'm', ?, '{}', 'ok', ?)", (cid, name, json.dumps(display)))
    c.execute("INSERT INTO blobs(sha256, bytes, media_type, width, height, created_at) "
              "VALUES('s1', 5, 'image/png', 4, 3, 'x')")
    for aid, call, mid in (("a1", "look", None), ("a2", "shot", None), ("a3", None, "m")):
        c.execute("INSERT INTO attachments(id, message_id, tool_call_id, sha256, filename, "
                  "kind, state, created_at) VALUES(?, ?, ?, 's1', 'a.png', 'image', 'ready', "
                  "'x')", (aid, mid, call))
    c.commit()
    c.close()
    shutil.copy(next(MIGRATIONS_DIR.glob("0006_*.py")), d)
    for _ in range(2):
        assert migrate(db) == 6
        c = sqlite3.connect(db)
        shown = {r[0]: json.loads(r[1]) for r in c.execute("SELECT id, display FROM tool_calls")}
        c.execute("PRAGMA user_version = 5")
        c.commit()
        c.close()
        assert shown["look"] == {"paths": ["a.png"], "blocks": [{
            "type": "files", "where": "under", "files": [{
                "id": "a1", "filename": "a.png", "kind": "image", "sha256": "s1", "bytes": 5,
                "media_type": "image/png", "width": 4, "height": 3}]}]}
        assert shown["shot"] == shot
        assert shown["send"] == {"attachments": [{"id": "a3"}]}


def test_0015_takes_keep_thinking_out_of_the_saved_models_once(tmp_path):
    import importlib.util
    import tomllib
    spec = importlib.util.spec_from_file_location(
        "m0015", MIGRATIONS_DIR / "0015_no_keep_thinking.py")
    step = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(step)
    db = tmp_path / "celine.db"
    step.up(None, db)                                  # no settings: nothing to do
    assert not (tmp_path / "settings").exists()
    path = tmp_path / "settings" / "providers.toml"
    path.parent.mkdir()
    path.write_text('[providers.gpu]\nkind = "llama-server"\n\n'
                    '[providers.gpu.models.big]\ncontext = 32768\nkeep_thinking = 1\n\n'
                    '[providers.gpu.models.small]\ncontext = 8192\n')
    step.up(None, db)
    got = tomllib.loads(path.read_text())
    assert got["providers"]["gpu"]["models"] == {"big": {"context": 32768},
                                                 "small": {"context": 8192}}
    before = path.read_bytes()
    step.up(None, db)
    assert path.read_bytes() == before, "run again, it writes nothing"
    assert not list(path.parent.glob("*.tmp")), "written atomically, no temp file left"
    migrate_all(db)
    assert path.read_bytes() == before, "the runner applies it to a fresh database too"


def test_0025_makes_a_step_model_set_before_the_agents_once():
    import importlib.util
    import json
    spec = importlib.util.spec_from_file_location(
        "m0025", MIGRATIONS_DIR / "0025_model_grants.py")
    step = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(step)
    c = sqlite3.connect(":memory:", isolation_level=None)
    c.execute("CREATE TABLE plans (conversation_id TEXT PRIMARY KEY, steps TEXT)")
    c.execute("INSERT INTO plans VALUES('c', ?)", (json.dumps(
        [{"title": "Read", "model": None}, {"title": "Dig", "model": "or/glm"}]),))
    for _ in range(2):
        step.up(c, None)
        assert json.loads(c.execute("SELECT steps FROM plans").fetchone()[0]) == [
            {"title": "Read", "model": None, "by": None},
            {"title": "Dig", "model": "or/glm", "by": "her"}]
    assert c.execute("SELECT count(*) FROM model_grants").fetchone() == (0,)


def test_the_agents_stored_persona_gets_the_lines_the_shipped_one_has():
    import importlib.util

    from celine.agent import BASE, base_persona
    spec = importlib.util.spec_from_file_location(
        "m0017", MIGRATIONS_DIR / "0017_persona_lines.py")
    step = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(step)
    shipped = (BASE / "persona.md").read_text()
    old = shipped.replace(step.ADDED, "").rstrip() + step.DUPLICATE + "\n\n" + \
        (BASE / "owner.md").read_text()
    assert step.changed(old) == base_persona()
    assert step.changed(base_persona()) == base_persona(), "run again, it writes nothing"


def test_the_agents_stored_persona_gets_the_training_line_once():
    import importlib.util

    from celine.agent import base_persona
    spec = importlib.util.spec_from_file_location(
        "m0019", MIGRATIONS_DIR / "0019_persona_training_line.py")
    step = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(step)
    old = base_persona().replace(step.ADDED, "")
    assert step.changed(old) == base_persona()
    assert step.changed(base_persona()) == base_persona(), "run again, it writes nothing"
    assert step.changed("my own persona") == "my own persona"


def test_0026_renames_the_table_and_its_values_and_a_saved_she_becomes_its_name(
        tmp_path, monkeypatch):
    import json
    d = tmp_path / "migrations"
    d.mkdir()
    for f in sorted(MIGRATIONS_DIR.iterdir()):
        if f.suffix in (".sql", ".py") and f.name < "0026":
            shutil.copy(f, d)
    monkeypatch.setattr(m, "MIGRATIONS_DIR", d)
    db = tmp_path / "celine.db"
    assert migrate_all(db) == 25
    c = sqlite3.connect(db)
    c.execute("INSERT INTO her(id, name, pronouns, color, persona, talk, updated_at) "
              "VALUES(1, 'Tink', 'they', 'rose', 'You are {{name}}. {{She}} hums.', NULL, 'x')")
    c.execute("INSERT INTO text_versions(of, text, by, change, size, created_at) "
              "VALUES('her:persona', 'Ask {{them}} about {{her}} day.', 'her', '', 1, 'x')")
    c.execute("INSERT INTO kv(k, v) VALUES('bastet:talk', 'You watch {{herself}}.')")
    c.execute("INSERT INTO moods(at, emotion, strength, by) VALUES('x', 'calm', 0.5, 'her')")
    c.execute("INSERT INTO runs(id, schedule, label, slot, night, state, created_at, "
              "started_by) VALUES('r1', 'diary', 'Diary', 's', 'n', 'done', 'x', 'her')")
    c.execute("INSERT INTO conversations(id, created_at, updated_at) VALUES('c', 'x', 'x')")
    c.execute("INSERT INTO plans(conversation_id, steps, updated_at) VALUES('c', ?, 'x')",
              (json.dumps([{"title": "Dig", "by": "her"}, {"title": "Read", "by": "user"}]),))
    c.commit()
    c.close()
    log = sqlite3.connect(log_path(db))
    log.execute("INSERT INTO global_events(type, data, created_at) VALUES('her.hold', "
                "'{\"hold\": null}', 'x')")
    log.commit()
    log.close()
    (tmp_path / "prompts").mkdir()
    (tmp_path / "prompts" / "turns.title.md").write_text("Name {{her}} chat.")
    (tmp_path / "settings" / "schedules").mkdir(parents=True)
    (tmp_path / "settings" / "schedules" / "diary.toml").write_text(
        'prompt = "{{She}} writes."\n')
    shutil.copy(MIGRATIONS_DIR / "0026_agent_word.py", d)
    for _ in range(2):                                # run again, the same
        assert migrate_all(db) == 26
        c = sqlite3.connect(db)
        assert "her" not in _tables(db)
        assert c.execute("SELECT name, persona FROM agent").fetchone() == (
            "Tink", "You are {{name}}. {{name}} hums.")
        assert c.execute("SELECT of, text, by FROM text_versions").fetchone() == (
            "agent:persona", "Ask {{name}} about {{name}} day.", "agent")
        assert c.execute("SELECT v FROM kv WHERE k='bastet:talk'").fetchone() == (
            "You watch {{name}}.",)
        assert c.execute("SELECT by FROM moods").fetchone() == ("agent",)
        assert c.execute("SELECT started_by FROM runs").fetchone() == ("agent",)
        c.execute("UPDATE runs SET started_by='agent' WHERE id='r1'")   # the CHECK takes it
        with pytest.raises(sqlite3.IntegrityError):
            c.execute("UPDATE runs SET started_by='her' WHERE id='r1'")
        assert [s["by"] for s in json.loads(c.execute("SELECT steps FROM plans").fetchone()[0])] \
            == ["agent", "user"]
        c.close()
        assert sqlite3.connect(log_path(db)).execute(
            "SELECT type FROM global_events").fetchone() == ("agent.hold",)
        assert (tmp_path / "prompts" / "turns.title.md").read_text() == "Name {{name}} chat."
        assert (tmp_path / "settings" / "schedules" / "diary.toml").read_text() == \
            'prompt = "{{name}} writes."\n'


def test_0027_names_the_reviewer_keys_and_moves_its_prompt_file(tmp_path, monkeypatch):
    import importlib.util
    import tomllib
    d = tmp_path / "migrations"
    d.mkdir()
    for f in sorted(MIGRATIONS_DIR.iterdir()):
        if f.suffix in (".sql", ".py") and f.name < "0027":
            shutil.copy(f, d)
    monkeypatch.setattr(m, "MIGRATIONS_DIR", d)
    db = tmp_path / "celine.db"
    assert migrate_all(db) == 26
    folder = tmp_path / "settings" / "schedules"
    folder.mkdir(parents=True)
    (folder / "talk.toml").write_text(
        '# kept\nlabel = "Talk"\npartner = "talk-partner.md"\nrounds = 3\nprompt = "Go."\n')
    (folder / "talk-partner.md").write_text("You review.\n")
    (folder / "mentor.toml").write_text(   # a prompt line that reads like a key
        'label = "M"\npartner = "mentor.md"\nprompt = """\nrounds = 9\n"""\n')
    (folder / "plain.toml").write_text('label = "P"\nprompt = "Go."\n')
    shutil.copy(MIGRATIONS_DIR / "0027_reviewer_keys.py", d)
    assert migrate_all(db) == 27
    talk = '# kept\nlabel = "Talk"\nreviewer = "talk-reviewer.md"\nturns = 3\nprompt = "Go."\n'
    assert (folder / "talk.toml").read_text() == talk
    assert (folder / "talk-reviewer.md").read_text() == "You review.\n"
    assert not (folder / "talk-partner.md").exists()
    assert tomllib.loads((folder / "mentor.toml").read_text()) == {
        "label": "M", "reviewer": "mentor.md", "prompt": "rounds = 9\n"}
    assert (folder / "plain.toml").read_text() == 'label = "P"\nprompt = "Go."\n'
    spec = importlib.util.spec_from_file_location("m0027", d / "0027_reviewer_keys.py")
    step = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(step)
    before = {p.name: p.stat().st_mtime_ns for p in folder.iterdir()}
    step.up(None, db)                                 # run again, it writes nothing
    assert {p.name: p.stat().st_mtime_ns for p in folder.iterdir()} == before


def test_0028_keeps_a_missions_check_in_time_and_reads_its_old_check_ins(tmp_path, monkeypatch):
    d = tmp_path / "migrations"
    d.mkdir()
    for f in sorted(MIGRATIONS_DIR.iterdir()):
        if f.suffix in (".sql", ".py") and f.name < "0028":
            shutil.copy(f, d)
    monkeypatch.setattr(m, "MIGRATIONS_DIR", d)
    db = tmp_path / "celine.db"
    assert migrate_all(db) == 27
    at = "2026-11-01T10:00:00.000+00:00"
    c = sqlite3.connect(db)
    c.execute("INSERT INTO conversations(id, created_at, updated_at, kind) "
              "VALUES('m1', ?, ?, 'mission')", (at, at))
    c.execute("INSERT INTO missions(conversation_id, name, terminal, status, created_at, "
              "updated_at) VALUES('m1', 'Prices', 'prices', 'needs_you', ?, ?)", (at, at))
    for iid, data in ((1, '{"check_in": true}'), (2, '{}')):   # a check-in, a question
        c.execute("INSERT INTO intercom(id, created_at, from_addr, to_addr, kind, text, data) "
                  "VALUES(?, ?, 'agent:m1', 'user', 'report', 'x', ?)", (iid, at, data))
        c.execute("INSERT INTO intercom_deliveries(intercom_id, to_addr, state) "
                  "VALUES(?, 'user', 'pending')", (iid,))
    c.commit()
    c.close()
    shutil.copy(MIGRATIONS_DIR / "0028_mission_check_ins.sql", d)
    assert migrate_all(db) == 28
    c = sqlite3.connect(db)
    assert c.execute("SELECT checked_in_at FROM missions").fetchone() == (at,)
    assert dict(c.execute("SELECT intercom_id, state FROM intercom_deliveries")) == {
        1: "read", 2: "pending"}, "a check-in stops waiting, a question still waits"
    c.close()


def test_0030_gives_every_run_the_calendar_day_of_its_slot_in_the_apps_zone(tmp_path, monkeypatch):
    import importlib.util
    from zoneinfo import ZoneInfo
    d = tmp_path / "migrations"
    d.mkdir()
    for f in sorted(MIGRATIONS_DIR.iterdir()):
        if f.suffix in (".sql", ".py") and f.name < "0030":
            shutil.copy(f, d)
    monkeypatch.setattr(m, "MIGRATIONS_DIR", d)
    db = tmp_path / "celine.db"
    assert migrate_all(db) == 29
    (tmp_path / "settings").mkdir()
    (tmp_path / "settings" / "general.toml").write_text('timezone = "America/New_York"\n')
    rows = (("evening", "2026-11-09T22:00:00.000+00:00", "2026-11-10"),   # 17:00 on the 9th
            ("late", "2026-11-10T03:00:00.000+00:00", "2026-11-10"),      # 22:00 on the 9th
            ("early", "2026-11-10T06:00:00.000+00:00", "2026-11-10"),     # 01:00 on the 10th
            ("clocks", "2026-11-01T04:30:00.000+00:00", "2026-11-01"))    # 00:30, the clocks go back
    c = sqlite3.connect(db)
    for rid, slot, night in rows:
        c.execute("INSERT INTO runs(id, schedule, label, slot, night, state, created_at) "
                  "VALUES(?, ?, 'A run', ?, ?, 'done', ?)", (rid, rid, slot, night, slot))
    c.commit()
    c.close()
    shutil.copy(MIGRATIONS_DIR / "0030_run_day.py", d)
    assert migrate_all(db) == 30
    c = sqlite3.connect(db, isolation_level=None)
    assert dict(c.execute("SELECT id, day FROM runs")) == {
        "evening": "2026-11-09", "late": "2026-11-09", "early": "2026-11-10",
        "clocks": "2026-11-01"}, "the date of its slot where the app is, whatever its night"
    assert [tuple(r) for r in c.execute("SELECT id, slot, night FROM runs ORDER BY id")] == \
        sorted(rows), "nothing else in the row changed"
    assert "runs_day" in {r[1] for r in c.execute("PRAGMA index_list(runs)")}
    spec = importlib.util.spec_from_file_location("run_day", MIGRATIONS_DIR / "0030_run_day.py")
    step = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(step)
    c.execute("UPDATE runs SET day = 'kept' WHERE id = 'early'")
    step.up(c, db)
    assert c.execute("SELECT day FROM runs WHERE id = 'early'").fetchone() == ("kept",), \
        "run again, it writes nothing over a day that is there"
    c.close()
    assert step._zone(tmp_path / "nowhere" / "celine.db") == ZoneInfo("UTC"), "no setting: UTC"


def test_0031_gives_every_mission_report_its_status_heading_and_note_once(tmp_path, monkeypatch):
    import importlib.util
    import json
    d = tmp_path / "migrations"
    d.mkdir()
    for f in sorted(MIGRATIONS_DIR.iterdir()):
        if f.suffix in (".sql", ".py") and f.name < "0031":
            shutil.copy(f, d)
    monkeypatch.setattr(m, "MIGRATIONS_DIR", d)
    db = tmp_path / "celine.db"
    assert migrate_all(db) == 30
    at = "2026-11-01T10:00:00.000+00:00"
    reports = {1: "Mission Night needs you: which of the two flats?\nThe first is cheaper.",
               2: "Mission Night done.",
               3: "Mission Flaky tests stopped by Sam.",
               4: "Mission Night stopped: Ran over 3 hours",
               5: "It went another way"}
    c = sqlite3.connect(db)
    for iid, text in reports.items():
        c.execute("INSERT INTO intercom(id, created_at, from_addr, to_addr, kind, text, data) "
                  "VALUES(?, ?, 'agent:m1', 'agent:c1', 'report', ?, '{\"mission\": \"m1\"}')",
                  (iid, at, text))
    c.execute("INSERT INTO intercom(id, created_at, from_addr, to_addr, kind, text, data) "
              "VALUES(9, ?, 'agent:s1', 'agent:c1', 'report', 'Mission accomplished.', '{}')", (at,))
    c.commit()
    c.close()
    shutil.copy(MIGRATIONS_DIR / "0031_mission_report_facts.py", d)
    assert migrate_all(db) == 31
    c = sqlite3.connect(db, isolation_level=None)
    got = {i: json.loads(raw) for i, raw in c.execute("SELECT id, data FROM intercom")}
    assert got[1] == {"mission": "m1", "status": "needs_you",
                      "heading": "Mission Night is waiting for you",
                      "note": "which of the two flats?\nThe first is cheaper."}
    assert (got[2]["status"], got[2]["heading"], got[2]["note"]) == ("done", "Mission Night is done", "")
    assert (got[3]["status"], got[3]["heading"]) == ("stopped", "Mission Flaky tests is stopped")
    assert (got[4]["status"], got[4]["note"]) == ("stopped", "Ran over 3 hours")
    assert got[5] == {"mission": "m1", "status": None, "heading": "It went another way", "note": ""}
    assert got[9] == {}, "a sub-agent's report is no mission's"
    assert dict(c.execute("SELECT id, text FROM intercom WHERE id < 9")) == reports, "the text stays"
    spec = importlib.util.spec_from_file_location("report_facts", MIGRATIONS_DIR / "0031_mission_report_facts.py")
    step = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(step)
    c.execute("UPDATE intercom SET data = ? WHERE id = 2",
              (json.dumps({**got[2], "heading": "kept"}),))
    step.up(c, db)
    assert json.loads(c.execute("SELECT data FROM intercom WHERE id = 2").fetchone()[0])["heading"] == "kept"
    c.close()


def test_0032_marks_its_own_deletes_and_draws_the_users_lines_once(tmp_path, monkeypatch):
    """The trash's older entries: a note its notebook__delete moved there is the agent's;
    every other one is the user's and draws the line in the .versions of its notes."""
    import importlib.util
    d = tmp_path / "migrations"
    d.mkdir()
    for f in sorted(MIGRATIONS_DIR.iterdir()):
        if f.suffix in (".sql", ".py") and f.name < "0032":
            shutil.copy(f, d)
    monkeypatch.setattr(m, "MIGRATIONS_DIR", d)
    db = tmp_path / "celine.db"
    assert migrate_all(db) == 31
    notebook = tmp_path / "notebook"
    trash, kept = notebook / ".trash", notebook / ".versions"
    held = {"2026-11-10_140210_123456": ["people/noor.md"],         # its delete, ok
            "2026-11-10_150000_000000": ["people/sam.md"],          # the user's: no call
            "2026-11-10_160000_000000": ["lore/sea.md"],            # its delete failed
            "2026-11-10_170000_000000": ["lore/a.md", "lore/b.md"],  # a folder
            "2026-11-10_180000_000000": ["lore/sea.md"]}            # the user's again
    for tid, notes in held.items():
        for rel in notes:
            (trash / tid / rel).parent.mkdir(parents=True, exist_ok=True)
            (trash / tid / rel).write_text("x")
    for rel in ("people/noor.md", "people/sam.md", "lore/sea.md", "lore/a.md"):
        (kept / rel).mkdir(parents=True)
        (kept / rel / "2026-11-10_120000_000000.md").write_text("before")
    c = sqlite3.connect(db)
    c.execute("INSERT INTO conversations(id, kind, created_at, updated_at) "
              "VALUES('chat', 'chat', 'x', 'x')")
    c.execute("INSERT INTO messages(id, conversation_id, role, created_at) "
              "VALUES('m', 'chat', 'assistant', 'x')")
    for n, (path, state, start, end) in enumerate((
            ("people/noor.md", "ok", "14:02:10.000", "14:02:10.123"),
            ("lore/sea.md", "error", "15:59:59.900", "16:00:00.100"),
            ("lore", "ok", "16:59:59.900", "17:00:00.100"))):
        c.execute("INSERT INTO tool_calls(id, message_id, name, arguments, state, display, "
                  "started_at, finished_at) VALUES(?, 'm', 'notebook__delete', ?, ?, ?, ?, ?)",
                  (f"t{n}", f'{{"path": "./{path}"}}', state, f'{{"path": "{path}"}}',
                   f"2026-11-10T{start}+00:00", f"2026-11-10T{end}+00:00"))
    c.commit()
    c.close()
    step_file = MIGRATIONS_DIR / "0032_notebook_deleters.py"
    shutil.copy(step_file, d)
    assert migrate_all(db) == 32

    def marks():
        return ({p.parent.name for p in trash.glob("*/.deleted-by-agent")},
                {p.parent.relative_to(kept).as_posix(): p.read_text()
                 for p in kept.rglob(".deleted-by-user")})
    agents, lines = marks()
    assert agents == {"2026-11-10_140210_123456"}
    assert lines == {"people/sam.md": "2026-11-10_150000_000000",
                     "lore/sea.md": "2026-11-10_180000_000000",
                     "lore/a.md": "2026-11-10_170000_000000"}, \
        "the user's newest delete of each note it held; no line where no text was kept"
    assert (trash / "2026-11-10_140210_123456/people/noor.md").read_text() == "x"
    spec = importlib.util.spec_from_file_location("notebook_deleters", step_file)
    step = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(step)
    c = sqlite3.connect(db, isolation_level=None)
    step.up(c, db)
    c.close()
    assert marks() == (agents, lines)


def test_0033_gives_what_a_batch_made_its_life_from_when_it_was_made_once(tmp_path, monkeypatch):
    import hashlib
    import importlib.util
    import os
    d = tmp_path / "migrations"
    d.mkdir()
    for f in sorted(MIGRATIONS_DIR.iterdir()):
        if f.suffix in (".sql", ".py") and f.name < "0033":
            shutil.copy(f, d)
    monkeypatch.setattr(m, "MIGRATIONS_DIR", d)
    db = tmp_path / "celine.db"
    assert migrate_all(db) == 32
    (tmp_path / "settings").mkdir()
    (tmp_path / "settings" / "general.toml").write_text('timezone = "Europe/Berlin"\n')
    files = {"img": b"\x89PNG one", "late": b"\x89PNG two", "song": b"ID3 three",
             "lost": b"\x89PNG four", "own": b"mine"}
    sha = {k: hashlib.sha256(v).hexdigest() for k, v in files.items()}
    for k, data in files.items():
        blob = tmp_path / "blobs" / sha[k][:2] / sha[k][2:4] / sha[k]
        blob.parent.mkdir(parents=True, exist_ok=True)
        blob.write_bytes(data)
    # each made at the time, its copy in the dated folder of its day where the app is
    made = {"img": ("2026-11-09T12:00:00.000+00:00", "images/2026-11-09/13-00-01_a-1.png"),
            "late": ("2026-11-09T22:59:59.900+00:00", "images/2026-11-10/00-00-00_a-2.png"),
            "song": ("2026-11-09T12:00:00.000+00:00", "music/2026-11-09/13-00-03_s-3.mp3"),
            "lost": ("2026-11-09T12:00:00.000+00:00", None)}
    c = sqlite3.connect(db)
    c.execute("INSERT INTO media_batches(id, kind, state, items, created_at) "
              "VALUES('bi', 'images', 'done', '[]', 'x'), ('bm', 'music', 'done', '[]', 'x')")
    for k, (at, entry) in made.items():
        c.execute("INSERT INTO blobs(sha256, bytes, media_type, created_at) VALUES(?,?,?,?)",
                  (sha[k], len(files[k]), "image/png", at))
        name = entry.rsplit("_", 1)[1] if entry else "a-4.png"
        c.execute("INSERT INTO attachments(id, sha256, filename, kind, state, created_at, "
                  "batch_id) VALUES(?, ?, ?, 'image', 'ready', ?, ?)",
                  (k, sha[k], name, at, "bm" if k == "song" else "bi"))
        if entry:
            (tmp_path / entry).parent.mkdir(parents=True, exist_ok=True)
            (tmp_path / entry).write_bytes(files[k])
    (tmp_path / "images/2026-11-09/13-00-02_a-1.png").write_bytes(b"other bytes, same name")
    c.execute("INSERT INTO blobs(sha256, bytes, media_type, created_at) VALUES(?, 4, "
              "'image/png', 'x')", (sha["own"],))
    c.execute("INSERT INTO attachments(id, sha256, filename, kind, state, created_at) "
              "VALUES('own', ?, 'mine.png', 'image', 'ready', 'x')", (sha["own"],))
    c.commit()
    c.close()
    shutil.copy(MIGRATIONS_DIR / "0033_made_life.py", d)
    assert migrate_all(db) == 33
    c = sqlite3.connect(db, isolation_level=None)
    rows = {r[0]: r[1:] for r in c.execute(
        "SELECT id, life, life_at, folder_path FROM attachments")}
    assert rows == {
        "img": ("temporary", made["img"][0], made["img"][1]),
        "late": ("temporary", made["late"][0], made["late"][1]),
        "song": ("temporary", made["song"][0], made["song"][1]),
        "lost": ("temporary", made["lost"][0], None),
        "own": (None, None, None)}, "its life from when it was made; yours has none"
    for k in ("img", "late", "song"):
        blob = tmp_path / "blobs" / sha[k][:2] / sha[k][2:4] / sha[k]
        assert os.path.samefile(blob, tmp_path / made[k][1]), "its copy is now a link"
    assert (tmp_path / "images/2026-11-09/13-00-02_a-1.png").read_bytes() == \
        b"other bytes, same name"
    assert "attachments_life" in {r[1] for r in c.execute("PRAGMA index_list(attachments)")}
    with pytest.raises(sqlite3.IntegrityError):
        c.execute("UPDATE attachments SET life = 'gone' WHERE id = 'img'")
    spec = importlib.util.spec_from_file_location("made_life", MIGRATIONS_DIR / "0033_made_life.py")
    step = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(step)
    c.execute("UPDATE attachments SET life = 'kept', life_at = 'then' WHERE id = 'img'")
    step.up(c, db)
    assert c.execute("SELECT life, life_at FROM attachments WHERE id = 'img'").fetchone() == \
        ("kept", "then"), "run again, it writes nothing new"
    c.close()


def test_0035_names_a_seen_browser_shot_in_the_list_of_pictures_its_result_takes(
        tmp_path, monkeypatch):
    """A browser screen meant to be seen (`see: true` beside its shot) names its shot in
    `see`; a shot only shown to the user and every other display stay as they were."""
    import json
    d = tmp_path / "migrations"
    d.mkdir()
    for f in sorted(MIGRATIONS_DIR.iterdir()):
        if f.suffix in (".sql", ".py") and f.name < "0035":
            shutil.copy(f, d)
    monkeypatch.setattr(m, "MIGRATIONS_DIR", d)
    db = tmp_path / "celine.db"
    assert migrate(db) == 34
    shot = {"id": "a1", "sha256": "s1", "filename": "g-plain.png", "media_type": "image/png",
            "bytes": 5, "width": 1440, "height": 900}
    displays = {"seen": {"tab": "g", "shot": shot, "see": True},
                "asked": {"tab": "g", "shot": shot, "question": "What is the score?"},
                "batch": {"id": "b1", "items": []}, "none": None}
    c = sqlite3.connect(db)
    c.execute("INSERT INTO conversations(id, kind, created_at, updated_at) "
              "VALUES('c', 'chat', 'x', 'x')")
    c.execute("INSERT INTO messages(id, conversation_id, role, created_at) "
              "VALUES('m', 'c', 'assistant', 'x')")
    for cid, display in displays.items():
        c.execute("INSERT INTO tool_calls(id, message_id, name, arguments, state, display) "
                  "VALUES(?, 'm', 'browser__look', '{}', 'ok', ?)",
                  (cid, json.dumps(display) if display else None))
    c.commit()
    c.close()
    shutil.copy(MIGRATIONS_DIR / "0035_seen_pictures.sql", d)
    assert migrate(db) == 35
    c = sqlite3.connect(db)
    shown = {r[0]: json.loads(r[1]) if r[1] else None
             for r in c.execute("SELECT id, display FROM tool_calls")}
    c.close()
    assert shown == {**displays, "seen": {"tab": "g", "shot": shot, "see": [shot]}}


def test_0049_gives_a_made_track_how_long_its_file_lasts_once(tmp_path, monkeypatch):
    """A track whose file ffprobe reads gets `lasts`; one whose file is gone and one that has
    it already stay as they were."""
    import hashlib
    import json
    import os
    d = tmp_path / "migrations"
    d.mkdir()
    for f in sorted(MIGRATIONS_DIR.iterdir()):
        if f.suffix in (".sql", ".py") and f.name < "0049":
            shutil.copy(f, d)
    monkeypatch.setattr(m, "MIGRATIONS_DIR", d)
    db = tmp_path / "celine.db"
    assert migrate(db) == 48
    sha = {k: hashlib.sha256(k.encode()).hexdigest() for k in ("hum", "gone", "had")}
    for k in ("hum", "had"):
        blob = tmp_path / "blobs" / sha[k][:2] / sha[k][2:4] / sha[k]
        blob.parent.mkdir(parents=True, exist_ok=True)
        blob.write_bytes(b"ID3 " + k.encode())
    items = [{"index": 0, "title": "Harbor Lights", "seconds": 41.0, "attachment": {"sha256": sha["hum"]}},
             {"index": 1, "title": "Lost", "seconds": 30.0, "attachment": {"sha256": sha["gone"]}},
             {"index": 2, "title": "Had", "seconds": 20.0, "lasts": 61.0, "attachment": {"sha256": sha["had"]}},
             {"index": 3, "title": "Failed", "state": "failed"}]
    c = sqlite3.connect(db)
    c.execute("INSERT INTO media_batches(id, kind, state, items, created_at) VALUES('b', 'music', 'done', ?, 'x')",
              (json.dumps(items),))
    c.commit()
    c.close()
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    probe = bin_ / "ffprobe"
    probe.write_text("#!/bin/sh\necho 95.62\n")
    probe.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_}{os.pathsep}{os.environ['PATH']}")
    shutil.copy(MIGRATIONS_DIR / "0049_track_lengths.py", d)
    assert migrate(db) == 49
    c = sqlite3.connect(db)
    got = json.loads(c.execute("SELECT items FROM media_batches").fetchone()[0])
    c.close()
    assert [i.get("lasts") for i in got] == [95.6, None, 61.0, None]
    assert [i["seconds"] for i in got[:3]] == [41.0, 30.0, 20.0], "how long it took to make stays"


def test_0051_hides_the_secrets_a_vault_tool_was_given_wherever_they_were_kept(tmp_path, monkeypatch):
    """A token, a 2FA key and recovery codes the model wrote into vault calls become ****
    in the calls, in a call read back, in the reasoning, in log.db's raw answers and
    requests, and in the newest request kept; the rest of each text stays."""
    import json
    import zlib
    d = tmp_path / "migrations"
    d.mkdir()
    for f in sorted(MIGRATIONS_DIR.iterdir()):
        if f.suffix in (".sql", ".py") and f.name < "0051":
            shutil.copy(f, d)
    monkeypatch.setattr(m, "MIGRATIONS_DIR", d)
    db = tmp_path / "celine.db"
    assert migrate_all(db) == 50
    token, key, codes = "github_pat_" + "k3" * 20, "JBSW Y3DP EHPK 3PXP", "aaaa-11111 bbbb-22222"
    token_call = json.dumps({"name": "example-forge", "token": token})
    code_call = json.dumps({"name": "example-forge", "key": key, "recovery_codes": codes})
    c = sqlite3.connect(db)
    for cid in ("setup", "reader", "other"):
        c.execute("INSERT INTO conversations(id, kind, created_at, updated_at) "
                  "VALUES(?, 'chat', 'x', 'x')", (cid,))
    c.executemany("INSERT INTO messages(id, conversation_id, role, content, reasoning, "
                  "created_at) VALUES(?, ?, ?, ?, ?, 'x')", [
                      ("a1", "setup", "assistant", "", f"The key is {key.replace(' ', '')}.", ),
                      ("r1", "reader", "tool", f"arguments: {code_call}", None),
                      ("o1", "other", "assistant", "A plain reply.", None)])
    c.executemany("INSERT INTO tool_calls(id, message_id, name, arguments, state) "
                  "VALUES(?, 'a1', ?, ?, 'ok')", [("t1", "vault__set_token", token_call),
                                                 ("t2", "vault__set_code", code_call)])
    c.commit()
    c.close()
    log = sqlite3.connect(log_path(db))
    body = json.dumps({"messages": [{"role": "assistant", "tool_calls": [
        {"function": {"arguments": code_call}}]}]})
    log.execute("INSERT INTO requests(message_id, step, turn_id, provider, model, body, "
                "created_at) VALUES('a1', 0, 't', 'p', 'm', ?, 'x')", (zlib.compress(body.encode()),))
    log.execute("INSERT INTO raw_responses(message_id, body) VALUES('a1', ?)",
                (json.dumps({"arguments": token_call}),))
    log.commit()
    log.close()
    kept = tmp_path / "requests" / "setup.json"
    kept.parent.mkdir()
    kept.write_text(json.dumps([{"text": f"vault__set_code({code_call})"}]))
    shutil.copy(MIGRATIONS_DIR / "0051_vault_secrets_hidden.py", d)
    assert migrate(db) == 51
    c = sqlite3.connect(db)
    texts = [*(r[0] for r in c.execute("SELECT arguments FROM tool_calls")),
             *(r[0] or "" for r in c.execute("SELECT content || ' ' || coalesce(reasoning, '') "
                                             "FROM messages"))]
    c.close()
    log = sqlite3.connect(log_path(db))
    texts += [zlib.decompress(r[0]).decode() for r in log.execute("SELECT body FROM requests")]
    texts += [r[0] for r in log.execute("SELECT body FROM raw_responses")]
    log.close()
    texts.append(kept.read_text())
    secrets = (token, key, key.replace(" ", ""), "aaaa-11111", "bbbb-22222")
    assert not [t for t in texts if any(s in t for s in secrets)]
    assert json.loads(texts[0]) == {"name": "example-forge", "token": "****"}
    assert json.loads(texts[1]) == {"name": "example-forge", "key": "****",
                                    "recovery_codes": "****"}
    assert "The key is ****." in texts[2] and "A plain reply." in texts[4]


def test_0052_hides_every_github_token_a_page_showed_wherever_it_was_kept(tmp_path, monkeypatch):
    """A new token on a page, the same token in a data: address and a part of another in
    the reasoning become **** in the messages, the calls, log.db's requests, raw answers and
    events, and the newest request kept; the rest of each text and a word that only starts
    like one stay."""
    import json
    import zlib
    d = tmp_path / "migrations"
    d.mkdir()
    for f in sorted(MIGRATIONS_DIR.iterdir()):
        if f.suffix in (".sql", ".py") and f.name < "0052":
            shutil.copy(f, d)
    monkeypatch.setattr(m, "MIGRATIONS_DIR", d)
    db = tmp_path / "celine.db"
    assert migrate_all(db) == 51
    token, part = "github_pat_" + "k3" * 41, "github_pat_" + "Q9" * 11
    classic = "ghp_" + "Zx" * 18
    c = sqlite3.connect(db)
    for cid in ("tokens", "other"):
        c.execute("INSERT INTO conversations(id, kind, created_at, updated_at) "
                  "VALUES(?, 'chat', 'x', 'x')", (cid,))
    c.executemany("INSERT INTO messages(id, conversation_id, role, content, reasoning, "
                  "created_at) VALUES(?, ?, ?, ?, ?, 'x')", [
                      ("p1", "tokens", "tool", f"Your new token: {token}. Copy it now.", None),
                      ("a1", "tokens", "assistant", "", f"It starts {part} and goes on."),
                      ("o1", "other", "assistant", "A plain reply about ghp_short.", None)])
    c.execute("INSERT INTO tool_calls(id, message_id, name, arguments, state) VALUES("
              "'t1', 'a1', 'browser__open', ?, 'ok')",
              (json.dumps({"url": f"data:text/plain,{token}", "also": classic}),))
    c.commit()
    c.close()
    log = sqlite3.connect(log_path(db))
    body = json.dumps({"messages": [{"role": "tool", "content": f"Your new token: {token}."}]})
    log.execute("INSERT INTO requests(message_id, step, turn_id, provider, model, body, "
                "created_at) VALUES('a1', 0, 't', 'p', 'm', ?, 'x')", (zlib.compress(body.encode()),))
    log.execute("INSERT INTO raw_responses(message_id, body) VALUES('a1', ?)",
                (json.dumps({"reasoning": f"It starts {part}"}),))
    log.execute("INSERT INTO events(conversation_id, seq, type, data, created_at) VALUES("
                "'tokens', 1, 'tool.forming', ?, 'x')", (json.dumps({"preview": token[:40]}),))
    log.commit()
    log.close()
    kept = tmp_path / "requests" / "tokens.json"
    kept.parent.mkdir()
    kept.write_text(json.dumps([{"text": f"Your new token: {token}."}]))
    shutil.copy(MIGRATIONS_DIR / "0052_github_tokens_hidden.py", d)
    assert migrate(db) == 52
    c = sqlite3.connect(db)
    texts = [*(r[0] for r in c.execute("SELECT arguments FROM tool_calls")),
             *(r[0] or "" for r in c.execute("SELECT content || ' ' || coalesce(reasoning, '') "
                                             "FROM messages ORDER BY id"))]
    c.close()
    log = sqlite3.connect(log_path(db))
    texts += [zlib.decompress(r[0]).decode() for r in log.execute("SELECT body FROM requests")]
    texts += [r[0] for r in log.execute("SELECT body FROM raw_responses")]
    texts += [r[0] for r in log.execute("SELECT data FROM events")]
    log.close()
    texts.append(kept.read_text())
    assert not [t for t in texts if any(s in t for s in (token[:40], part, classic))]
    assert json.loads(texts[0]) == {"url": "data:text/plain,****", "also": "****"}
    assert texts[1:4] == [" It starts **** and goes on.", "A plain reply about ghp_short. ",
                          "Your new token: ****. Copy it now. "]


def test_0057_makes_an_own_sound_preset_that_takes_a_picture_follow_its_clip_once(tmp_path):
    """A preset of the user's own with task sound, {{clip}} and a picture is a clip that
    follows a motion clip: its clip becomes motion, its task video. A sound preset without a
    picture, one that has motion already and a file that does not parse stay as they are."""
    import importlib.util
    import tomllib
    spec = importlib.util.spec_from_file_location(
        "m0057", next(MIGRATIONS_DIR.glob("0057_*.py")))
    step = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(step)
    db = tmp_path / "celine.db"
    step.up(None, db)                                  # no presets: nothing to do
    folder = tmp_path / "settings" / "video_presets"
    folder.mkdir(parents=True)
    head = 'label = "X"\nworkflow = "x.json"\n'
    swap = head + ('task = "sound"\n[parameters.image]\ninputs = [["3", "image"]]\n'
                   '[parameters.clip]\ninputs = [["15", "file"]]\n'
                   '[parameters.fps]\ninputs = [["20", "fps"], ["27", "fps"]]\n')
    sound = head + 'task = "sound"\n[parameters.clip]\ninputs = [["5", "file"]]\n'
    both = swap + '[parameters.motion]\ninputs = [["9", "file"]]\n'
    for name, text in (("swap", swap), ("sound", sound), ("both", both), ("bad", "not [")):
        (folder / f"{name}.toml").write_text(text)
    step.up(None, db)
    got = tomllib.loads((folder / "swap.toml").read_text())
    assert got["task"] == "video" and "clip" not in got["parameters"]
    assert got["parameters"]["motion"] == {"inputs": [["15", "file"]]}
    assert got["parameters"]["fps"] == {"inputs": [["20", "fps"], ["27", "fps"]]}
    assert (got["label"], got["workflow"]) == ("X", "x.json")
    for name, text in (("sound", sound), ("both", both), ("bad", "not [")):
        assert (folder / f"{name}.toml").read_text() == text, name
    before = (folder / "swap.toml").read_bytes()
    step.up(None, db)
    assert (folder / "swap.toml").read_bytes() == before, "run again, it writes nothing"
