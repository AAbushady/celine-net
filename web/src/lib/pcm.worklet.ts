/* The audio thread's side of lib/sound.ts: the pieces of sound the page gives it, through
   the buffer of pcm.ts, to the sound card; back goes where it plays, about every 20 ms while
   it plays. Built as a file of its own and loaded by audioWorklet.addModule. */
import { Pcm } from './pcm'

// the audio thread's own globals: the DOM types leave them out
declare const sampleRate: number
declare class AudioWorkletProcessor { readonly port: MessagePort }
declare function registerProcessor(name: string, processor: new () => AudioWorkletProcessor): void

/** what the page sends: one piece */
export type Piece = { pcm: Int16Array; channels: number; rate: number }

/** calls of 128 samples between two words of where it plays */
const EVERY = 8

registerProcessor('pcm', class extends AudioWorkletProcessor {
  private pcm = new Pcm()
  private calls = 0

  constructor() {
    super()
    this.port.onmessage = (e: MessageEvent<Piece>) => this.pcm.push(e.data.pcm, e.data.channels, e.data.rate)
  }

  process(_inputs: Float32Array[][], outputs: Float32Array[][]) {
    const [left, right] = outputs[0] ?? []
    if (!left) return true
    this.pcm.fill(left, right ?? left, sampleRate)
    if (!this.pcm.dry && this.calls++ % EVERY === 0) this.port.postMessage(this.pcm.position)
    return true
  }
})
