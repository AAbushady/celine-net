/* The app's live sound: pieces of 16-bit PCM as they arrive, through one AudioContext and
   the audio thread (pcm.worklet.ts), and where in them it plays, so a picture can be drawn
   with its sound. The couch's seat (lib/seat.ts) plays its game through it.

   A browser starts sound only from a tap: `start` is called in one. Where it still refuses
   (or has no audio thread: a page over plain http) `start` says so, and the caller goes on
   without sound. */
import { LEAD } from './pcm'
import type { Piece } from './pcm.worklet'
import workletUrl from './pcm.worklet.ts?worker&url'
import { usePref } from './prefs'

/** sound on or off, kept on this device, for everything that plays live sound */
export const useSoundPref = () => usePref('sound', true)

/** how long a browser has to say whether it lets the sound start (ms) */
const ASK = 1500
/** a guess of where it plays that is this far off (seconds) starts again at the new one */
const FAR = 0.05

export class Sound {
  private ctx: AudioContext | null = null
  private node: AudioWorkletNode | null = null
  /** seconds of sound given so far */
  private given = 0
  /** where it plays, less the page's clock (seconds); null before the first piece */
  private offset: number | null = null
  private onChange: (playing: boolean) => void

  /** `onChange`: the browser stopped the sound or let it go on (a phone call) */
  constructor(onChange: (playing: boolean) => void) { this.onChange = onChange }

  get playing() { return this.node !== null && this.ctx?.state === 'running' }

  /** asks the browser for sound; call it in a tap. -> whether it plays */
  async start(): Promise<boolean> {
    if (typeof AudioContext === 'undefined' || typeof AudioWorkletNode === 'undefined') return false
    const ctx = this.ctx ??= new AudioContext({ latencyHint: 'interactive' })
    try {
      // in the tap itself: nothing is awaited before it
      const resumed = ctx.resume().catch(() => {})
      await ctx.audioWorklet.addModule(workletUrl)
      if (this.ctx !== ctx) return false    // stopped meanwhile
      if (this.node === null) {
        this.node = new AudioWorkletNode(ctx, 'pcm', { numberOfInputs: 0, outputChannelCount: [2] })
        this.node.port.onmessage = (e: MessageEvent<number>) => this.at(e.data)
        this.node.connect(ctx.destination)
        ctx.onstatechange = () => this.onChange(this.playing)
      }
      // a refused resume() may never settle
      await Promise.race([resumed, new Promise(done => window.setTimeout(done, ASK))])
    } catch {
      return false
    }
    return this.playing
  }

  /** one piece: its buffer goes to the audio thread and is gone here. -> where it begins
      and how long it is, in seconds of all the sound given; null when nothing plays */
  play(pcm: Int16Array<ArrayBuffer>, channels: number, rate: number): { at: number; long: number } | null {
    if (!this.node || !this.playing || pcm.length < channels) return null
    const at = this.given, long = Math.floor(pcm.length / channels) / rate, now = performance.now() / 1000
    this.given += long
    // nothing waits: this piece plays after the lead (pcm.ts), and the audio thread says the rest
    if (this.offset === null || this.offset + now > at) this.offset = at - LEAD - now
    this.node.port.postMessage({ pcm, channels, rate } satisfies Piece, [pcm.buffer])
    return { at, long }
  }

  /** what it plays at page time `now` (ms), in seconds of all the sound given; null when
      nothing plays. The speakers' own lag (a few hundredths of a second, more for a
      wireless headset) is left out: nobody notices sound that little after its picture,
      and the picture answers a button that much sooner */
  heard(now: number): number | null {
    return this.offset === null || !this.playing ? null : this.offset + now / 1000
  }

  stop() {
    const ctx = this.ctx
    this.ctx = this.node = this.offset = null
    this.given = 0
    if (!ctx) return
    ctx.onstatechange = null
    // the tenth of a second that still waits plays out and fades
    window.setTimeout(() => { ctx.close().catch(() => {}) }, 200)
  }

  /** the audio thread said where it plays; its words come unevenly, so the guess is smoothed */
  private at(position: number) {
    const offset = position - performance.now() / 1000
    this.offset = this.offset === null || Math.abs(offset - this.offset) > FAR ? offset
      : this.offset + (offset - this.offset) * 0.1
  }
}
