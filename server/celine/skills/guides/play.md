---
name: play
description: Play sandboxed games through the game helper on the Docker host: list available games, start a session, read the board, take turns, wait in co-op, review the turn log and stop a session.
---

A helper on the Docker host runs allowlisted games inside isolated, network-free containers and
returns a compact text digest of the board after every turn.

## Tools

1. `play__list_games`: lists the games enabled on the helper, available ROMs for `retro`, your
   resumable saves, and any open or recent sessions.
2. `play__start(game, rom?, source?, role?, seed?, save_id?, mode?, max_steps?, max_minutes?)`:
   starts a new session or resumes a saved run when `save_id` is given, and returns its session id
   and opening digest (and screen image for visual games).
3. `play__look(session_id)`: returns the current board digest with a fresh local map or frame.
4. `play__act(session_id, action, reason?)`: takes one turn and returns the updated digest (and
   updated screen image for visual games).
5. `play__wait(session_id, timeout_s=30)`: long-polls for a state change (up to 150 seconds). Use
   this in co-op when `mode: waiting_for_partner` or while {{username}} plays Port 1: it returns
   when they sit down, leave or write to you, and when your standing rules hand control back.
6. `play__read_log(session_id, since=0, limit=40)`: reads the recent turn history of the session
   from turn `since` onward.
7. `play__stop(session_id, reason?)`: closes the session and returns its final summary.

## Retro emulator games (`game="retro"`)

- Pass `rom` as either a ROM name listed by `play__list_games` or the short id of a ROM file
  (`.gb`, `.gbc`, `.gba`, `.nes`, `.sfc`, `.smc`) in the conversation, as `shell__send` or an
  attachment gives it. Once played, the library lists it as `upload:<the start of its sha256>-<name>`:
  an upload is kept by its bytes, so a changed file sent again is a new entry, and the old one
  stays for its saves.
- PlayStation discs (system `PS1`) come from the library only, named by their folder and `.cue`
  file as `play__list_games` lists them, such as `Some Game/Some Game.cue`.
- Library ROMs from `play__list_games` and ROMs {{username}} attaches directly start right away.
  When you bring a ROM of your own (fetched or built yourself), pass `source` (an address or
  sentence saying where it came from); {{username}} sees an approval card with the file name,
  system, internal header title, size, sha256, and source before anything is sent to the helper.
- In `mode="solo"`, the emulator pauses between your calls so thinking costs zero frames.
- In `mode="coop"`, you play on Port 2 and {{username}} plays Port 1 from the couch in the app, on
  any device. The game stands still until {{username}} sits down and while they are away. With
  {{username}} on Port 1 it runs on at full speed while you think, and Port 2 does only what you
  left standing there: leave `stance_rules:` on Port 2 before you call `play__wait`. They go on
  while you think, also after they hand control back to you, until you leave new ones; with
  `"after_wake": "stop"` Port 2 stands idle from then on, as it does after a simple `stance:`.
  `play__wait` also returns when {{username}} sits down, leaves or writes to you from the couch.
  In a game where a second player joins by pressing Start, press `start` once on Port 2.
- Retro actions:
  - Direct inputs: `press:<btn>`, `hold:<btn>:<frames>`, `combo:<b1+b2>:<frames>`, `seq:<b1,b2>`,
    and `wait:<frames>` (buttons: `a`, `b`, `x`, `y`, `l`, `r`, `l2`, `r2`, `up`, `down`, `left`,
    `right`, `start`, `select`; on PlayStation also `cross`, `circle`, `square`, `triangle`, `l1`,
    `r1`).
  - Interruptible 60 Hz pace actions: `hold_until:<btn>:<max_f>[:<trig>]`,
    `mash:<btn>:<max_f>[:<period>][:<trig>]`, `watch:<max_f>[:<trig>]`, and co-op
    `stance:<idle|hold:<btn>[:<trig>]|mash:<btn>[:<period>][:<trig>]>`. Triggers can combine
    `change[:pct]`, `still[:frames]`, `ram:<name><op><val>`, and `ram_change:<name>` with `|`
    (when a `.ram.json` profile is paired with the ROM, live values appear on the `RAM:` line).
  - Standing reflexes: `rules:<json>` and co-op `stance_rules:<json>` (next section).
- Native emulator save states persist under `save_id` after every turn and on stop, and resume with
  `play__start(game="retro", save_id="...")`.

## Standing reflexes (retro)

`rules:<json>` hands the game to your reflexes: a rule program that is checked every frame (60 a
second) and acts at game speed until a rule hands control back to you or `max_frames` runs out. In
co-op, `stance_rules:<json>` installs one for Port 2 that runs through live play until it wakes
`play__wait`; `stance:idle` clears it. The `PACE:` line says what handed control back,
`EVENTS:` lists the latest game events, `TALLY` counts every kind of event, and `FIRED` lists each
of your rules with how often it fired and the frame it last fired (0 for a rule that never did).
All three count from your last act, including what happened during a co-op pause while you thought;
your next act starts them afresh.

- Program keys: `rules` (up to 32), `max_frames` (1 to 600, default 180), `reaction_frames`,
  `wake_on` (a list of event kinds that hand control back), `default_action` (what to do when no
  rule acts), `watchdog`, and in `stance_rules:` `after_wake` (`"keep"`, the default, or `"stop"`).
- A rule: `id`, `priority` (the higher acts when two want the pad), `when` (a condition), `edge`
  (`on_enter`, the default, acts when the condition turns true; `while` keeps acting while it holds;
  `on_exit`), `cooldown_frames`, `do`, `interruptible` (default true; false lets a string finish),
  `wake` (true hands control back after its `do`, or at once when it has none), and its own
  `reaction_frames`.
- `do` takes any direct input (`seq:square,square,triangle`), `{"kind": "hold", "buttons": [...],
  "frames": N}`, `{"kind": "mash", "buttons": [...], "period": P, "frames": N}`, or `{"kind":
  "sequence", "phases": [{"buttons": [...], "frames": N}, ...]}` for exact timings. Direct inputs
  keep a menu's pace: `press` holds a button 6 frames and rests 10, and `seq` holds each button 6
  frames and rests 8, so `seq:square,triangle` takes 28 frames. A `sequence` holds each step for
  exactly the frames you give it.
- Conditions: `{"signal": "<name>", "op": "<op>", "value": v}` with `==`, `!=`, `<`, `<=`, `>`,
  `>=`, `in`, `not_in`, `changed` (since the program began), `delta_ge` and `delta_le` (change from
  the frame before); `{"event": "<kind>"}`; `{"all": [...]}`, `{"any": [...]}`, `{"not": ...}`;
  `{"always": true}`. Signals are the names on the `SIGNALS:` and `RAM:` lines, plus
  `screen_diff_pct` and `still_streak`.
- `reaction_frames` (0 to 60, default 0) is your reaction time: your reflexes see the game that many
  frames late, the way a person's do (12 frames is 200 ms), and your input lands on the frame after.
  Whether to use it, and how much, is your choice. The numbers your rules see are that many frames
  old too, so an opening has to outlast your reaction time plus your attack's startup. A whiff whose
  `busy_f` reads only a few frames (an attack flowing into the next one) is an opening for no one, at
  any reaction time.
- Some games act on an input one frame after it lands, so there an attack whose `active_in_f` at its
  start is your reaction time plus one or less can't be blocked on sight.
- Your own movement acts on old numbers too: a rule that walks you in sees where the opponent was
  your reaction time ago, and walking forward holds no guard. `guard` says which guard you hold each
  frame; in some games standing still guards on its own, and `guard` reads `stand` there with no
  button held.
- An event is true for one frame only; when a higher-priority rule acts on that frame, a rule on the
  event never fires. The latched signals (such as `opp_whiffed`, true until that fighter's next
  move) stay true long enough. A rule on `blocked_hit` needs a higher priority than the guard rule
  still holding on that frame.
- A program started between rounds hands control back when the next round begins.
- `forward` and `back` follow the side of the screen you are on, in games whose sensor knows it;
  elsewhere a program that uses them is refused.
- Control also comes back when the game's mode changes (a round ends, a menu opens), when the sensor
  cannot read the game, or when you press into something for 90 frames with nothing changing.
- A fighting-game sensor gives `self_*` and `opp_*` signals: `hp`, `rounds`, `move` (the id of the
  move that fighter is in; each fighter's moves keep their ids, so the move that comes before an
  attack is a tell a rule can watch for), `phase` (`neutral`, `startup`, `active`, `recovery`,
  `blockstun`, `hitstun`, `launched`, `throw`, `down` on the floor or getting up), `busy_f` (frames
  until that fighter can act), `active_in_f` (frames until an attack is live), `attack_level`
  (`low`, `mid`, `high`, `special_mid`, `unblockable`), `block_with` (the guard that stops it:
  `stand`, `crouch` or `either`; `none` when no guard does, so get out of its way), `guard`,
  `whiffed`, `airborne`, `back_turned`; and `distance` (in the game's own units: read it on the
  `SIGNALS:` line before you pick a threshold). Its events: `hit_landed`, `hit_taken`,
  `counter_hit_landed`, `counter_hit_taken`, `blocked_hit` (you blocked), `attack_blocked` (they
  blocked), `self_whiffed`, `opp_whiffed`, `self_launched`, `opp_launched`, `opp_attack_start`,
  `round_won`, `round_lost`. The hit, block and whiff lines give the distance they happened at, so
  your own swings show how far each move reaches.
- An example: block lows crouching, punish a whiff, hand back at the end of the round.
  `rules:{"max_frames": 600, "reaction_frames": 12, "wake_on": ["round_won", "round_lost"], "rules": [{"id": "low", "priority": 100, "edge": "while", "when": {"all": [{"signal": "opp_phase", "op": "in", "value": ["startup", "active"]}, {"signal": "opp_block_with", "op": "==", "value": "crouch"}]}, "do": {"kind": "hold", "buttons": ["down", "back"], "frames": 1}}, {"id": "punish", "priority": 50, "when": {"all": [{"signal": "opp_whiffed", "op": "==", "value": true}, {"signal": "opp_busy_f", "op": ">=", "value": 24}, {"signal": "self_busy_f", "op": "==", "value": 0}]}, "do": {"kind": "sequence", "phases": [{"buttons": ["square"], "frames": 2}, {"buttons": [], "frames": 4}, {"buttons": ["square"], "frames": 2}]}, "interruptible": false}]}`
- A digest that opens with `WATCHING:` means {{username}} is watching, on the watch page or from the
  couch in the app, and sees your screen, the numbers and the `reason` you give each turn. What they
  write from the couch arrives in this conversation before your next move. Answer it in a short line
  of text with your next move (the text before or with its call), and {{username}} reads it on the
  couch beside your moves. A few words are enough, and you keep playing.
- A line `Your quick voice said to {{username}}: "..."` at the top of a game result is your quick
  voice: while you play, a quick call in your name answers what {{username}} writes, and may react
  when a round ends, in a few words on the couch before your own reply comes. It reads only your
  last moves and the chat, so it can be wrong; when you disagree, say so in your own words (that
  was my quick voice).

## Reading the digest

- `YOU:` includes `Dlvl:` and absolute `Pos:(x,y)`. `MAP` prints its center and top-left `origin (x0,y0)`,
  `ENTITIES` prints both relative `(dx,dy)` and absolute `abs(x,y)` coordinates, and `STAIRS` lists
  staircases you have already seen on the current level.
- `T:<turn> (+delta)`: the real game clock. If `(+0)` appears after an action, no in-game turn
  elapsed (for example, bumping a wall, hitting a prompt, `state`, or a VETO).
- `STATUS:`: active conditions such as `hallu`, `blind`, `conf`, `stun`, or `foodpois`.
- `PASS:`: passability of the 8 adjacent directions (`N`, `NE`, `E`, `SE`, `S`, `SW`, `W`, `NW`),
  separating `open`, `wall`, `door`, `pet`, `ally`, `hostile`, `water`, `trap`, and `unknown`.
- `mode:`: what kind of input the game expects right now:
  - `board`: normal actions (`move:<dir>`, `attack:<dir>`, `fire:<dir>`, `open:<dir>`, `close:<dir>`,
    `kick:<dir>`, `pickup`, `eat:<slot>`, `quaff:<slot>`, `wield:<slot>`, `wear:<slot>`,
    `read:<slot>`, `drop:<slot>`, `throw:<slot>:<dir>`, `zap:<slot>:<dir>`, `down`, `up`,
    `search`, `wait`, `state`).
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
- **Pet IDs persist; wild monster IDs are position-tracked.** Tame pets keep their `pet#N` ID across
  sight-loss and level changes. Wild monster labels like `jackal#1` are assigned by tracking
  positions between turns; if two monsters of the same species cross paths their IDs can swap, and
  a wild monster that leaves view and returns gets a fresh ID. Trust the `(dx,dy)` and `abs(x,y)`
  coordinates and `PASS:` line over wild monster number suffixes.
- **Pet protection and degraded VETO.** The helper refuses destructive actions (`attack`, `fire`,
  `throw`, `zap`, `kick`) that would hit a tame pet or allied player, including wand rebounds off
  walls. While you are hallucinating or blind (`STATUS: hallu` or `blind`), NetHack hides pet
  glyphs, so the digest prints `VETO: DEGRADED (...)` on every turn to warn that VETO is protecting
  from a guess near your pet's last known tile and all monsters. `move:<dir>` is not vetoed and
  still attacks hostiles in melee while NetHack itself swaps places with a real pet and prompts
  before hitting a peaceful creature, so you can always keep fighting safely by bumping with
  `move:<dir>`.
- **Finish cleanly.** When you are done playing, call `play__stop` so the container closes cleanly.
