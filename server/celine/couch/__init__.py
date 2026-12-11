"""The couch: the user watches the agent play a game on the game helper (skills/play.py) and
writes to it while it plays.

- watch.py: the helper's /health as the banner's state, told to every page on a change
  (couch.state), and its watch view, its frame and the replay of the agent's last move.
- seat.py: the user's seat at Port 1 of a co-op game, WS /ws/couch/seat: the game's clock
  while they play, their buttons and its pictures.
- api.py: GET /api/couch/status, /api/couch, /api/couch/frame, /api/couch/replay.
- talker.py: its quick voice, a quick model call that answers the user in a few words
  while the game turn goes on; quick.py keeps its lines.

What the user writes from the couch goes to the conversation the agent plays from, through
POST /api/conversations/{cid}/messages: a turn that runs reads it at its next step. The
couch shows that conversation's recent chat, both sides and the quick voice's lines
(watch.talk)."""
