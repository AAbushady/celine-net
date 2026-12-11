/* Sound that comes in pieces, played without a gap: the small buffer between the pieces as
   they arrive and the sound card that asks for samples. It runs on the audio thread
   (pcm.worklet.ts); lib/sound.ts is the page's side of it. Pure, no imports: pcm.check.mjs
   runs it before every build.

   A piece that comes while nothing plays waits LEAD seconds first, so the next one may
   come that much late. Run dry, it is silent and starts again the same way; each time it
   ran dry the wait grows a little, to LEAD_MOST, and shrinks back while the sound flows.
   Past MOST seconds waiting the oldest go, and a wait that stays longer than it needs is
   played a little faster, so a delay never grows. Every jump in the sound (a start, an
   end, a drop) is smoothed over a few milliseconds: no click. */

/** seconds of silence before the first piece */
export const LEAD = 0.04
export const LEAD_MOST = 0.1
/** what running dry once adds, and what every piece takes off again */
const LEAD_UP = 0.02, LEAD_DOWN = 0.0002
/** seconds waiting past which the oldest go */
export const MOST = 0.2
/** the most the pace gives to hold the wait: a hundredth, too little to hear */
const BEND = 0.01
/** what stays of a jump after each sample: a hundredth after 3 ms at 48 kHz */
const SMOOTH = 0.97
/** a jump this small is over */
const NOTHING = 1e-5

export class Pcm {
  /** one second of each side, a ring; `read` and `written` count samples and never wrap */
  private left = new Float32Array(1)
  private right = new Float32Array(1)
  private rate = 0
  private read = 0
  private written = 0
  /** samples of silence before the next piece */
  private wait = 0
  private lead = LEAD
  /** the samples still waiting as a piece comes, smoothed: the pace holds it at the lead */
  private spare = 0
  /** seconds of sound before this ring: the rate changed */
  private before = 0
  /** the last sample given to each side, and what is left of the last jump */
  private lastLeft = 0
  private lastRight = 0
  private jumpLeft = 0
  private jumpRight = 0
  private sounding = false
  private cut = false

  /** nothing left to play */
  get dry() { return this.read >= this.written }

  /** samples that wait to be played, with the silence before them */
  private get waiting() { return this.dry ? 0 : this.written - this.read + this.wait }

  /** seconds waiting */
  get level() { return this.rate ? this.waiting / this.rate : 0 }

  /** where it plays, in seconds of all the sound it was given; in the silence before a
      piece it runs up to that piece's start */
  get position() { return this.before + (this.rate ? (this.read - this.wait) / this.rate : 0) }

  /** one piece: 16-bit samples, left then right, or one channel for both sides */
  push(pcm: Int16Array, channels: number, rate: number) {
    if (rate !== this.rate) this.open(rate)
    const n = Math.floor(pcm.length / channels), size = this.left.length
    if (n === 0 || n > size / 2) return
    this.lead = Math.max(LEAD, this.lead - LEAD_DOWN)
    if (this.dry) {
      if (this.written > 0) this.lead = Math.min(LEAD_MOST, this.lead + LEAD_UP)
      this.read = this.written
      this.wait = this.spare = this.lead * rate
    } else {
      this.spare += (this.waiting - this.spare) * 0.2
    }
    for (let i = 0; i < n; i++) {
      const at = (this.written + i) % size
      this.left[at] = pcm[i * channels]! / 32768
      this.right[at] = pcm[i * channels + channels - 1]! / 32768
    }
    this.written += n
    if (this.waiting > MOST * rate) {
      this.read = Math.max(this.read, this.written - n - this.lead * rate)
      this.wait = 0
      this.spare = this.lead * rate
      this.cut = true
    }
  }

  /** the next samples for the sound card, at its own rate */
  fill(left: Float32Array, right: Float32Array, outRate: number) {
    const size = this.left.length, lead = this.lead * this.rate
    const over = lead > 0 ? Math.max(-1, Math.min(1, (this.spare - lead) / lead)) : 0
    const step = (this.rate / outRate) * (1 + BEND * over)
    for (let i = 0; i < left.length; i++) {
      let a = 0, b = 0
      const sounding = !this.dry && this.wait <= 0
      if (sounding) {
        const at = Math.floor(this.read), part = this.read - at
        const next = Math.min(at + 1, this.written - 1)
        a = this.left[at % size]! * (1 - part) + this.left[next % size]! * part
        b = this.right[at % size]! * (1 - part) + this.right[next % size]! * part
        this.read = Math.min(this.read + step, this.written)
      } else if (this.wait > 0) {
        this.wait = Math.max(0, this.wait - step)
      }
      if (sounding !== this.sounding || this.cut) {
        this.jumpLeft = this.lastLeft - a
        this.jumpRight = this.lastRight - b
        this.sounding = sounding
        this.cut = false
      }
      left[i] = this.lastLeft = a + this.jumpLeft
      right[i] = this.lastRight = b + this.jumpRight
      this.jumpLeft = Math.abs(this.jumpLeft) < NOTHING ? 0 : this.jumpLeft * SMOOTH
      this.jumpRight = Math.abs(this.jumpRight) < NOTHING ? 0 : this.jumpRight * SMOOTH
    }
  }

  private open(rate: number) {
    this.before += this.rate ? this.written / this.rate : 0
    this.rate = rate
    this.left = new Float32Array(rate)
    this.right = new Float32Array(rate)
    this.read = this.written = this.wait = this.spare = 0
    this.cut = true
  }
}
