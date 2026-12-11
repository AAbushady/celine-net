/* Port 1 of a co-op game as the page plays it (lib/seat.ts): the buttons each console has
   and what they are called on it, the keys that press them, where a thumb on the d-pad
   points, and a gamepad's reading. The names are the game helper's, by their place on a
   SNES pad: b is the bottom face button, a the right, y the left, x the top. Pure, no
   imports: gamepad.check.mjs runs it before every build. */

export type Direction = 'up' | 'down' | 'left' | 'right'
export type Button = Direction | 'a' | 'b' | 'x' | 'y' | 'l' | 'r' | 'l2' | 'r2' | 'start' | 'select'

/** one button of a console's pad: `label` its letter on the pad, `name` what it is called,
    `shape` drawn in place of the letter */
export type PadKey = { button: Button; label: string; name: string; shape?: 'cross' | 'circle' | 'square' | 'triangle' }
/** a console's pad, beside its d-pad */
export type PadKeys = { face: PadKey[]; left: PadKey[]; right: PadKey[]; select: PadKey; start: PadKey }

const key = (button: Button, label: string, shape?: PadKey['shape'], name = label): PadKey => ({ button, label, name, shape })
const [A, B, X, Y] = [key('a', 'A'), key('b', 'B'), key('x', 'X'), key('y', 'Y')]
const L = key('l', 'L'), R = key('r', 'R')
const FOUR = [X, Y, A, B], TWO = [A, B]
const SHAPES = [key('x', 'Triangle', 'triangle'), key('y', 'Square', 'square'), key('a', 'Circle', 'circle'), key('b', 'Cross', 'cross')]
const L1_L2 = [key('l', 'L1'), key('l2', 'L2')], R1_R2 = [key('r', 'R1'), key('r2', 'R2')]
const ENDS = { select: key('select', 'Select'), start: key('start', 'Start') }

const SYSTEMS: Record<string, PadKeys> = {
  PS1: { face: SHAPES, left: L1_L2, right: R1_R2, ...ENDS },
  SNES: { face: FOUR, left: [L], right: [R], ...ENDS },
  GBA: { face: TWO, left: [L], right: [R], ...ENDS },
  GB: { face: TWO, left: [], right: [], ...ENDS },
  GBC: { face: TWO, left: [], right: [], ...ENDS },
  NES: { face: TWO, left: [], right: [], ...ENDS },
}
/** a console nobody named: every button, by its letter */
const ANY: PadKeys = { face: FOUR, left: L1_L2, right: R1_R2, ...ENDS }

export const padOf = (system: string | null): PadKeys => SYSTEMS[system ?? ''] ?? ANY

/** consoles made for a television: whatever size they draw, it fills a 4:3 screen */
const ON_TV = new Set(['PS1', 'SNES', 'NES'])

/** the shape a picture of `width` by `height` is shown in: its height over its width */
export const shapeOf = (system: string | null, width: number, height: number) => (
  ON_TV.has(system ?? '') ? 3 / 4 : height / width)

/* Two hands' worth of keys: the arrows with the left hand on Z X C V, or W A S D with the
   right hand on J K L I, which sit as the face buttons do. By their place on the keyboard
   (KeyboardEvent.code), so every layout has them in the same spot. */
const CODES: Record<Button, string[]> = {
  up: ['ArrowUp', 'KeyW'], down: ['ArrowDown', 'KeyS'], left: ['ArrowLeft', 'KeyA'], right: ['ArrowRight', 'KeyD'],
  b: ['KeyK', 'KeyZ'], a: ['KeyL', 'KeyX'], y: ['KeyJ', 'KeyC'], x: ['KeyI', 'KeyV'],
  l: ['KeyU', 'KeyQ'], r: ['KeyO', 'KeyE'], l2: ['Digit7', 'Digit1'], r2: ['Digit9', 'Digit3'],
  start: ['Enter'], select: ['Backspace'],
}
const BY_CODE = new Map(Object.entries(CODES).flatMap(([b, codes]) => codes.map(c => [c, b as Button] as const)))

/** the button a key presses, if any */
export const buttonOf = (code: string): Button | undefined => BY_CODE.get(code)

/** the keys of the pad, as the couch lists them: each button's name and its keys */
export function controls(pad: PadKeys): { name: string; keys: string[] }[] {
  const word = (code: string) => code.replace(/^(Key|Digit)/, '')
  return [
    { name: 'D-pad', keys: ['Arrow keys', 'W A S D'] },
    ...[...pad.face, ...pad.left, ...pad.right, pad.start, pad.select].map(k => ({ name: k.name, keys: CODES[k.button].map(word) })),
  ]
}

/** how far off an axis a direction still counts: a half turn cut into eight, 45 degrees each */
const SLANT = Math.tan(Math.PI / 8)

/** where a thumb (or a stick) points: `x` and `y` from the middle, 1 at the edge, down is
    positive; nothing within `dead` of the middle, two directions on a diagonal */
export function toward(x: number, y: number, dead: number): Direction[] {
  if (Math.hypot(x, y) < dead) return []
  const out: Direction[] = []
  if (Math.abs(y) >= Math.abs(x) * SLANT) out.push(y < 0 ? 'up' : 'down')
  if (Math.abs(x) >= Math.abs(y) * SLANT) out.push(x < 0 ? 'left' : 'right')
  return out
}

/** the Gamepad API's standard mapping, by button index */
const STANDARD: Record<number, Button> = {
  0: 'b', 1: 'a', 2: 'y', 3: 'x', 4: 'l', 5: 'r', 6: 'l2', 7: 'r2', 8: 'select', 9: 'start',
  12: 'up', 13: 'down', 14: 'left', 15: 'right',
}
/** a trigger counts from half way, the left stick as the d-pad past half its throw */
const HALF = 0.5

/** what a gamepad presses now */
export function read(pad: { buttons: readonly { pressed: boolean; value: number }[]; axes: readonly number[] }): Button[] {
  const down = new Set<Button>(toward(pad.axes[0] ?? 0, pad.axes[1] ?? 0, HALF))
  pad.buttons.forEach((b, i) => {
    const name = STANDARD[i]
    if (name && (b.pressed || b.value >= HALF)) down.add(name)
  })
  return [...down]
}
