// node --experimental-strip-types src/lib/pcm.check.mjs (runs before every build)
import assert from 'node:assert/strict'
import { LEAD, LEAD_MOST, MOST, Pcm } from './pcm.ts'

const RATE = 44100, OUT = 48000, QUANTUM = 128
const TICK = 4 / 60, PIECE = Math.round(TICK * RATE)

// a steady tone in pieces of one tick, `at` the samples before it
const tone = (at, n = PIECE, channels = 2) => Int16Array.from({ length: n * channels },
  (_, i) => Math.round(12000 * Math.sin(2 * Math.PI * 440 * (at + Math.floor(i / channels)) / RATE)))

/** plays `seconds`: pieces come at the times `arrive` gives them. -> what came out, and what
    each quantum saw */
function play(pcm, arrive, seconds, channels = 2) {
  const out = [], seen = []
  let next = 0
  for (let t = 0; t < seconds; t += QUANTUM / OUT) {
    while (next < arrive.length && arrive[next] <= t) { pcm.push(tone(next * PIECE, PIECE, channels), channels, RATE); next++ }
    const left = new Float32Array(QUANTUM), right = new Float32Array(QUANTUM)
    pcm.fill(left, right, OUT)
    assert.deepEqual(left, right, 'the tone is the same on both sides')
    out.push(...left)
    seen.push({ t, level: pcm.level, dry: pcm.dry, position: pcm.position })
  }
  return { out, seen }
}
const steady = (n, late = () => 0) => Array.from({ length: n }, (_, i) => i * TICK + late(i))
const biggest = xs => xs.reduce((m, x, i) => Math.max(m, i ? Math.abs(x - xs[i - 1]) : 0), 0)
// the steepest step of the tone itself, with the smoothing's room
const SLOPE = 12000 / 32768 * 2 * Math.PI * 440 / OUT
const NO_CLICK = SLOPE + 12000 / 32768 * 0.04

// pieces on time: it starts LEAD after the first, never runs dry, and the wait stays put
{
  const { out, seen } = play(new Pcm(), steady(150), 10)
  const first = out.findIndex(x => Math.abs(x) > 1e-4) / OUT
  assert.ok(first >= LEAD - 0.001 && first < LEAD + 0.005, `the first sound after the lead: ${first}`)
  const on = seen.filter(s => s.t > 0.1 && s.t < 9.9)
  assert.ok(on.every(s => !s.dry))
  assert.ok(Math.min(...on.map(s => s.level)) > LEAD - 0.01)
  assert.ok(Math.max(...on.map(s => s.level)) < LEAD + TICK + 0.01)
  assert.ok(biggest(out) < NO_CLICK)
  // the position says where the sound is: 5 seconds in, 5 seconds less the lead
  const mid = seen.find(s => s.t >= 5)
  assert.ok(Math.abs(mid.position - (mid.t - LEAD)) < 0.01)
}

// nothing yet: silence, and no position to run ahead
{
  const pcm = new Pcm(), left = new Float32Array(QUANTUM), right = new Float32Array(QUANTUM)
  pcm.fill(left, right, OUT)
  assert.ok(left.every(x => x === 0) && pcm.dry && pcm.level === 0 && pcm.position === 0)
}

// pieces up to 30 ms late: the lead holds them
{
  let seed = 7
  const rnd = () => (seed = (seed * 1103515245 + 12345) % 2147483648) / 2147483648
  const { out, seen } = play(new Pcm(), steady(300, () => rnd() * 0.03), 20)
  assert.ok(seen.filter(s => s.t > 0.1 && s.t < 19.9).every(s => !s.dry))
  assert.ok(biggest(out) < NO_CLICK)
}

// the clock stops (a hidden page): silence, no click, no loop; then it starts again cleanly
{
  const arrive = [...steady(30), ...steady(30).map(t => t + 5)]
  const { out, seen } = play(new Pcm(), arrive, 8)
  const quiet = out.slice(Math.round(2.3 * OUT), Math.round(5 * OUT))
  assert.ok(quiet.every(x => x === 0), 'not a sound while no piece comes')
  assert.ok(biggest(out) < NO_CLICK, 'no click at the end nor at the start')
  assert.ok(seen.filter(s => s.t > 5.2 && s.t < 6.9).every(s => !s.dry))
}

// a stall of 0.4 s, then all its pieces at once: the oldest go, and the delay is the small one again
{
  const arrive = steady(90).map((t, i) => (i >= 30 && i < 36 ? 36 * TICK : t))
  const { out, seen } = play(new Pcm(), arrive, 6.5)
  assert.ok(seen.every(s => s.level <= MOST + 0.001), 'never more than MOST waiting')
  const after = seen.filter(s => s.t > 2.7 && s.t < 5.9)
  assert.ok(Math.max(...after.map(s => s.level)) < LEAD_MOST + TICK)
  assert.ok(biggest(out) < NO_CLICK, 'the cut does not click')
  // the sound is where the game is: it did not fall behind by the stall
  const late = s => s.t - s.position
  assert.ok(late(after.at(-1)) < LEAD + 0.05)
}

// one piece much too late leaves a longer wait: it shrinks back while the sound flows
{
  const { seen } = play(new Pcm(), steady(600, i => (i === 10 ? 0.06 : 0)), 40)
  const low = (from, to) => Math.min(...seen.filter(s => s.t > from && s.t < to).map(s => s.level))
  assert.ok(low(1, 2) > LEAD + 0.02, 'the late piece left a longer wait')
  assert.ok(low(30, 39) < LEAD + 0.012, `and it went: ${low(30, 39)}`)
  assert.ok(seen.filter(s => s.t > 1 && s.t < 39).every(s => !s.dry))
}

// a sound card a little faster or slower than the game: the wait holds
for (const drift of [0.999, 1.001]) {
  const { seen } = play(new Pcm(), Array.from({ length: 900 }, (_, i) => i * TICK * drift), 900 * TICK * drift - 0.1)
  const on = seen.filter(s => s.t > 1)
  assert.ok(on.every(s => !s.dry && s.level < LEAD_MOST + TICK), `the clocks apart by ${drift}`)
}

// running dry again and again lengthens the wait, but not past its most
{
  const pcm = new Pcm()
  const { seen } = play(pcm, Array.from({ length: 40 }, (_, i) => i * 0.3), 12)
  const peak = Math.max(...seen.filter(s => s.t > 6).map(s => s.level))
  assert.ok(peak > LEAD + TICK + 0.02 && peak <= LEAD_MOST + TICK + 0.001)
}

// one channel plays on both sides, left and right stay apart, and a rate may change
{
  const { out } = play(new Pcm(), steady(30), 1, 1)
  assert.ok(out.some(x => Math.abs(x) > 0.3))
  const pcm = new Pcm(), left = new Float32Array(4800), right = new Float32Array(4800)
  pcm.push(Int16Array.from({ length: 6000 }, (_, i) => (i % 2 ? -8192 : 8192)), 2, 48000)
  pcm.fill(left, right, OUT)
  assert.ok(Math.abs(left[4000] - 0.25) < 0.001 && Math.abs(right[4000] + 0.25) < 0.001)
  const before = pcm.position
  pcm.push(new Int16Array(2 * 2184), 2, 32768)
  assert.ok(pcm.position >= before - LEAD_MOST, 'the position goes on over a change of rate')
  pcm.push(new Int16Array(0), 2, 32768)
}

console.log('pcm: ok')
