-- The hash of each note's text as the index last read it (skills/notebook_index.py
-- content_hash), so startup's reconcile sees an edit outside the app that keeps the
-- length. An entry from before has '' until the next reconcile fills it in from its file
-- (notebook_index.refresh), its summary and last touch kept.
ALTER TABLE notebook_index ADD COLUMN content TEXT NOT NULL DEFAULT '';
