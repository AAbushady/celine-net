// node --experimental-strip-types src/lib/playout.check.mjs (runs before every build)
import assert from 'node:assert/strict'
import { Playout } from './playout.ts'

const FRAME = 1000 / 60, TICK = 4000 / 60

/** a screen of 60 Hz over `seconds`: two pictures come at each time of `ticks` (ms), each
    with its sound when `heard` is given. -> when each picture was over, and how many at once */
function show(ticks, seconds, heard = null) {
  const playout = new Playout(), waiting = [], drawn = []
  let next = 0, n = 0
  for (let now = 5; now < seconds * 1000; now += FRAME) {
    while (next < ticks.length && ticks[next] <= now) {
      for (const i of [0, 1]) waiting.push({ n: n++, at: heard ? next * TICK / 1000 + i / 30 : null, came: ticks[next] })
      next++
    }
    const over = playout.due(waiting, now, heard ? heard(now) : null)
    for (const p of waiting.splice(0, over)) drawn.push({ n: p.n, now, came: p.came, over })
  }
  return drawn
}
const steady = n => Array.from({ length: n }, (_, i) => i * TICK)
const gaps = drawn => drawn.slice(1).map((d, i) => d.now - drawn[i].now)

// at the game's own pace: every picture, in order, an even thirtieth apart, the first of a
// tick as it comes
{
  const drawn = show(steady(60), 5)
  assert.equal(drawn.length, 120)
  assert.ok(drawn.every((d, i) => d.n === i && d.over === 1))
  assert.ok(gaps(drawn).every(g => g > 2 * FRAME - 1 && g < 2 * FRAME + 1))
  assert.ok(drawn.filter((_, i) => i % 2 === 0).every(d => d.now - d.came < FRAME + 1))
}

// ticks 20 ms late now and then: no picture is lost, none waits long, and the wait goes again
{
  const drawn = show(steady(90).map((t, i) => t + (i % 10 === 5 ? 20 : 0)), 8)
  assert.ok(drawn.every((d, i) => d.n === i))
  assert.ok(Math.max(...drawn.map(d => d.now - d.came)) < 70)
}

// a pause of two seconds: the pace starts again with the first picture after it
{
  const ticks = [...steady(10), ...steady(10).map(t => t + 3000)]
  const drawn = show(ticks, 5)
  assert.equal(drawn.length, 40)
  assert.ok(drawn[20].now - drawn[20].came < FRAME + 1)
  assert.ok(gaps(drawn.slice(20)).every(g => g > FRAME))
}

// with sound: each picture within a frame of its sound, 60 ms behind what came
{
  const drawn = show(steady(60), 5, now => (now - 60) / 1000)
  assert.equal(drawn.length, 120)
  for (const d of drawn) {
    const off = d.now - 60 - d.n * 1000 / 30
    assert.ok(off > -7.1 && off < FRAME, `picture ${d.n} is ${off} ms off its sound`)
  }
}

// the sound jumped ahead (its oldest were dropped): the pictures it passed go with it
{
  const drawn = show(steady(30), 3, now => (now - 60 + (now > 1000 ? 100 : 0)) / 1000)
  assert.ok(drawn.some(d => d.over > 1))
  assert.ok(drawn.every((d, i) => d.n === i))
}

// the sound stopped under them: they are drawn all the same
{
  const drawn = show(steady(30), 4, now => Math.min(now - 60, 500) / 1000)
  assert.equal(drawn.length, 60)
  assert.ok(Math.max(...drawn.map(d => d.now - d.came)) < 250 + 2 * FRAME)
}

console.log('playout: ok')
