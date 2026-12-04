---
name: play
description: Play sandboxed games through the game helper on the Docker host: list available games, start a session, read the board, take turns, wait in co-op, review the turn log and stop a session.
---

A helper on the Docker host runs allowlisted games inside isolated, network-free containers and
returns a compact text digest of the board after every turn.

## Tools

1. `play__list_games`: lists the games enabled on the helper, your resumable saves, and any open or
   recent sessions.
2. `play__start(game, role?, seed?, save_id?, mode?, max_steps?, max_minutes?)`: starts a new
   session or resumes a saved run when `save_id` is given, and returns its session id and opening
   digest. If the helper gives a viewer link, you can share it with {{username}} so they can watch
   read-only; it is a loopback address, so it opens only on the PC the helper runs on.
3. `play__look(session_id)`: returns the current board digest with a fresh local map.
4. `play__act(session_id, action, reason?)`: takes one turn and returns the updated digest.
5. `play__wait(session_id, timeout_s=30)`: long-polls for a state change (up to 150 seconds). Use
   this in co-op when `mode: waiting_for_partner` or whenever you are waiting for another player's
   turn to land.
6. `play__read_log(session_id, since=0, limit=40)`: reads the recent turn history of the session
   from turn `since` onward.
7. `play__stop(session_id, reason?)`: closes the session and returns its final summary.

## Reading the digest

- `T:<turn> (+delta)`: the real game clock. If `(+0)` appears after an action, no in-game turn
  elapsed (for example, bumping a wall, hitting a prompt, or a VETO).
- `STATUS:`: active conditions such as `hallu`, `blind`, `conf`, `stun`, or `foodpois`.
- `PASS:`: passability of the 8 adjacent directions (`N`, `NE`, `E`, `SE`, `S`, `SW`, `W`, `NW`),
  separating `open`, `wall`, `door`, `pet`, `ally`, `hostile`, `water`, `trap`, and `unknown`.
- `mode:`: what kind of input the game expects right now:
  - `board`: normal actions (`move:<dir>`, `attack:<dir>`, `fire:<dir>`, `open:<dir>`, `close:<dir>`,
    `kick:<dir>`, `pickup`, `eat:<slot>`, `quaff:<slot>`, `wield:<slot>`, `wear:<slot>`,
    `read:<slot>`, `drop:<slot>`, `throw:<slot>:<dir>`, `zap:<slot>:<dir>`, `down`, `up`,
    `search`, `wait`).
  - `more`: send `more` to clear a `--More--` pause.
  - `prompt` or `menu`: read `MSG:` carefully and send `reply:<key>` (such as `reply:y`, `reply:n`,
    `reply:esc`, or an item slot).
  - `waiting_for_partner`: call `play__wait` until the board updates.
  - `gameover`: call `play__stop` to wrap up cleanly.

## Things to keep in mind

- **Saves persist outside the container after every turn.** Stopping a session or reaching its step
  or time limit keeps the run saved under its `save_id` (shown by `play__list_games` and in the stop
  summary). Pass `save_id` to `play__start` to resume the exact same board, inventory, and pet in a
  fresh container, verified against the saved board hash. If verification ever fails (for example
  after a game engine upgrade), the helper refuses the resume cleanly and keeps the save untouched
  on disk. Passing `seed` without `save_id` starts a fresh run on the same layout from turn 0. A run
  that ends in `gameover` stays ended.
- **Monster IDs are position-tracked best guesses.** Labels like `jackal#1` are assigned by tracking
  positions between turns. If two monsters of the same species cross paths, their IDs can swap; if a
  monster leaves view and returns later, it gets a fresh ID. Trust the `(dx,dy)` coordinates and
  `PASS:` line over the number suffix.
- **Pet protection and degraded VETO.** The helper refuses destructive actions (`attack`, `fire`,
  `throw`, `zap`, `kick`) that would hit a tame pet or allied player, including wand rebounds off
  walls. While you are hallucinating or blind (`STATUS: hallu` or `blind`), NetHack hides pet
  glyphs, so the digest prints `VETO: DEGRADED (...)` on every turn to warn that VETO is protecting
  from a guess near your pet's last known tile and all monsters. `move:<dir>` is not vetoed and
  still attacks hostiles in melee while NetHack itself swaps places with a real pet and prompts
  before hitting a peaceful creature, so you can always keep fighting safely by bumping with
  `move:<dir>`.
- **Finish cleanly.** When you are done playing, call `play__stop` so the container closes cleanly.
