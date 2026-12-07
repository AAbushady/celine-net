-- The notebook's section vectors (skills/note_vectors.py), for [your memory] and
-- notebook__search by meaning: each section of each note as [your memory] cuts it
-- (skills/recall.py sections), a long one in chunks, embedded once in the background by
-- the Topic search model. New tables only: the index's entries stay as they are, and the
-- first pass of the feature's runner fills these in.

-- per note, the text its sections were cut from: notebook_index.content and the names
-- cfg.substitute filled in
CREATE TABLE notebook_vec_notes (
  path TEXT PRIMARY KEY,
  cut  TEXT NOT NULL
);

-- per chunk of a section, the hash of what is embedded for it: its `path#heading` and its
-- text
CREATE TABLE notebook_vec_sections (
  path    TEXT NOT NULL,
  nth     INTEGER NOT NULL,     -- the section's place in the note, from 0
  chunk   INTEGER NOT NULL,     -- the chunk's place in its section, from 0
  heading TEXT NOT NULL,        -- "" for the lines before the first heading
  hash    TEXT NOT NULL,
  PRIMARY KEY (path, nth, chunk)
);
CREATE INDEX notebook_vec_sections_hash ON notebook_vec_sections(hash);

-- one vector per embedded text, int8 with its own scale (kb/embed.quantize)
CREATE TABLE notebook_vecs (
  hash TEXT PRIMARY KEY,
  int8 BLOB NOT NULL
);

-- `model`: the fingerprint and width of the model that made the vectors; `ready`: '1' once
-- the first full pass under it is done
CREATE TABLE notebook_vec_meta (
  key   TEXT PRIMARY KEY,
  value TEXT NOT NULL
);
