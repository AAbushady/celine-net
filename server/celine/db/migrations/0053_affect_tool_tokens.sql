-- A reading keeps how many of its text_tokens are tool call markup (affect.tool_tokens), NULL when
-- its server did not say: a reply's `text` reading runs on through the markup of the calls it
-- makes, and each probe's `words` summary reads the rest.
ALTER TABLE affect_readings ADD COLUMN tool_tokens INTEGER;
