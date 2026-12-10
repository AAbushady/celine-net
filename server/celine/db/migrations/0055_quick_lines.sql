-- The quick voice (couch/talker.py): while the agent plays, a quick model call answers what the
-- user writes and may react once when a round ends. Its lines are rows of their own, never
-- messages of the conversation's tree, which the running turn owns. `kind`: 'message' (it
-- answered the user's messages `intercom_ids`, a JSON list; a round that ended at the same time
-- is in `tool_call_id` and `event` too) or 'round' (it reacted to `event`, the round's end in the
-- game result of `tool_call_id`). `told_at`: when the agent's game step listed it
-- (skills/play.py Play._heard); NULL until then.
CREATE TABLE quick_lines (
  id              TEXT PRIMARY KEY,
  conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
  text            TEXT NOT NULL,
  at              TEXT NOT NULL,
  kind            TEXT NOT NULL CHECK (kind IN ('message', 'round')),
  intercom_ids    TEXT NOT NULL DEFAULT '[]',
  tool_call_id    TEXT REFERENCES tool_calls(id) ON DELETE SET NULL,
  event           TEXT,
  told_at         TEXT
);
CREATE INDEX quick_lines_conv ON quick_lines(conversation_id, at);
