/* When each picture of a live game is drawn (lib/seat.ts): with its sound while the sound
   plays, else at the game's own pace. A tick brings two pictures at once, so the first is
   drawn as it comes and the second a thirtieth of a second later: no picture waits longer
   than it must. Pure, no imports: playout.check.mjs runs it before every build. */

/** one picture that waits: `at` where its sound is (seconds, lib/sound.ts), null without
    sound; `came` when it was ready (ms) */
export type Waiting = { at: number | null; came: number }

/** between two pictures (ms), and while more than one still waits: the wait goes again */
const EVERY = 1000 / 30, HURRY = 1000 / 60
/** a picture due this soon is drawn now (ms): under half a frame of the screen */
const SOON = 7
/** past this a picture is drawn whatever its sound does (ms): the sound may have stopped */
const LONG = 250

export class Playout {
  private next = 0

  /** how many of `waiting` (oldest first) are over at `now` (ms): the last of them is
      drawn, and one before it comes too late to be seen. `heard`: where the
      sound plays (Sound.heard) */
  due(waiting: readonly Waiting[], now: number, heard: number | null): number {
    const first = waiting[0]
    if (!first) return 0
    if (first.at !== null && heard !== null) {
      let n = 0
      for (const p of waiting) {
        if (p.at === null || (p.at > heard + SOON / 1000 && now - p.came < LONG)) break
        n++
      }
      if (n > 0) this.next = now + EVERY
      return n
    }
    if (now < this.next - SOON) return 0
    // behind by more than a picture (a pause): the pace starts again here
    const from = now - this.next > EVERY ? now : this.next
    this.next = from + (waiting.length > 2 ? HURRY : EVERY)
    return 1
  }
}
