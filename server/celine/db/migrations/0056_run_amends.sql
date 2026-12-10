-- The agent's corrections of a finished run's result (routines__amend): a claim in it it found
-- wrong later. The run's `result` stays as it came; its corrections show above it, newest
-- first, wherever the result is shown or handed on (schedules/runs.py). `at`: when it was
-- written; `conversation_id`: the conversation it was written from.
CREATE TABLE run_amends (
  id              INTEGER PRIMARY KEY,
  run_id          TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
  text            TEXT NOT NULL,
  at              TEXT NOT NULL,
  conversation_id TEXT REFERENCES conversations(id) ON DELETE SET NULL
);
CREATE INDEX run_amends_run ON run_amends(run_id, at);
