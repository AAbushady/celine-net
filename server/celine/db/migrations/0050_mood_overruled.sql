-- The agent's own feeling outranks the appraisal's read of the same moment (mind__feel): the
-- read stays, marked with the feeling that overruled it, and the mood is worked out without
-- it; so are the needs the read moved, but for one the agent kept. `was`: what the agent says
-- the feeling was then, when it gave that. NULL: it stands.
ALTER TABLE moods ADD COLUMN overruled_by INTEGER REFERENCES moods(id);
ALTER TABLE moods ADD COLUMN was TEXT;
ALTER TABLE needs ADD COLUMN overruled_by INTEGER REFERENCES moods(id);
