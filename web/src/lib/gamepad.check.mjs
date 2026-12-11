// node --experimental-strip-types src/lib/gamepad.check.mjs (runs before every build)
import assert from 'node:assert/strict'
import { buttonOf, controls, padOf, read, shapeOf, toward } from './gamepad.ts'

const buttons = p => [...p.face, ...p.left, ...p.right, p.select, p.start].map(k => k.button).sort()

// each console shows the buttons it has, under the names on its own pad
assert.deepEqual(buttons(padOf('GB')), ['a', 'b', 'select', 'start'])
assert.deepEqual(buttons(padOf('NES')), ['a', 'b', 'select', 'start'])
assert.deepEqual(buttons(padOf('GBA')), ['a', 'b', 'l', 'r', 'select', 'start'])
assert.deepEqual(buttons(padOf('SNES')), ['a', 'b', 'l', 'r', 'select', 'start', 'x', 'y'])
assert.deepEqual(buttons(padOf('PS1')), ['a', 'b', 'l', 'l2', 'r', 'r2', 'select', 'start', 'x', 'y'])
assert.deepEqual(Object.fromEntries(padOf('PS1').face.map(k => [k.button, k.shape])),
  { b: 'cross', a: 'circle', y: 'square', x: 'triangle' })
assert.deepEqual(padOf('PS1').left.map(k => k.label), ['L1', 'L2'])
for (const unknown of [null, '', 'Some console']) {
  assert.deepEqual(buttons(padOf(unknown)), buttons(padOf('PS1')), 'a console nobody named has every button')
  assert.ok(padOf(unknown).face.every(k => !k.shape))
}

// a television's console fills 4:3 whatever it draws; a handheld's picture keeps its shape
assert.equal(shapeOf('PS1', 368, 480), 0.75)
assert.equal(shapeOf('SNES', 256, 224), 0.75)
assert.equal(shapeOf('GBA', 240, 160), 160 / 240)
assert.equal(shapeOf(null, 320, 200), 200 / 320)

// the keys: both hands' sets, each key one button, every button of every pad has one
assert.deepEqual(['ArrowUp', 'KeyW', 'KeyZ', 'KeyK', 'KeyX', 'KeyL', 'Enter', 'Backspace'].map(buttonOf),
  ['up', 'up', 'b', 'b', 'a', 'a', 'start', 'select'])
assert.equal(buttonOf('KeyT'), undefined)
assert.equal(buttonOf('Escape'), undefined, 'Escape stays the way out')
const listed = controls(padOf('PS1'))
assert.deepEqual(listed[0], { name: 'D-pad', keys: ['Arrow keys', 'W A S D'] })
assert.deepEqual(listed.find(c => c.name === 'Cross'), { name: 'Cross', keys: ['K', 'Z'] })
assert.ok(listed.every(c => c.keys.length > 0))
assert.equal(controls(padOf('GB')).length, 5)
const keys = controls(padOf(null)).slice(1).flatMap(c => c.keys)
assert.equal(new Set(keys).size, keys.length, 'no key is listed for two buttons')

// a thumb on the d-pad: eight ways, 45 degrees each, nothing in the middle
const at = degrees => toward(Math.cos(degrees * Math.PI / 180), Math.sin(degrees * Math.PI / 180), 0.25)
assert.deepEqual(toward(0, 0, 0.25), [])
assert.deepEqual(toward(0.1, -0.2, 0.25), [])
assert.deepEqual([0, 20, -20].map(at), [['right'], ['right'], ['right']])
assert.deepEqual([45, 25, 65].map(at), [['down', 'right'], ['down', 'right'], ['down', 'right']])
assert.deepEqual([90, 180, -90].map(at), [['down'], ['left'], ['up']])
assert.deepEqual([-45, -135, 135].map(at), [['up', 'right'], ['up', 'left'], ['down', 'left']])
assert.deepEqual(toward(3, 0.2, 0.25), ['right'], 'a thumb past the edge still points')

// a gamepad in the standard mapping
const pad = (pressed = [], axes = [0, 0, 0, 0], values = {}) => ({
  axes, buttons: Array.from({ length: 17 }, (_, i) => ({ pressed: pressed.includes(i), value: values[i] ?? 0 })),
})
assert.deepEqual(read(pad()), [])
assert.deepEqual(read(pad([0, 1, 2, 3])), ['b', 'a', 'y', 'x'])
assert.deepEqual(read(pad([4, 5, 8, 9])), ['l', 'r', 'select', 'start'])
assert.deepEqual(read(pad([12, 15])), ['up', 'right'])
assert.deepEqual(read(pad([], [0, 0], { 6: 0.7, 7: 0.3 })), ['l2'], 'a trigger counts from half way')
assert.deepEqual(read(pad([], [0.1, -0.1])), [], 'a stick at rest presses nothing')
assert.deepEqual(read(pad([], [-0.8, 0.8])), ['down', 'left'])
assert.deepEqual(read(pad([14], [-1, 0])), ['left'], 'the stick and the d-pad agree: once')
assert.deepEqual(read(pad([10, 11, 16])), [], 'the sticks and the logo press nothing')
assert.deepEqual(read({ buttons: [], axes: [] }), [])

console.log('gamepad: ok')
