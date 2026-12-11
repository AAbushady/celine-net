/* Pad: one half of a gamepad on a touch screen, for a game you play from the page. The left
   half is the shoulder buttons, the d-pad and Select, the right one the shoulder buttons,
   the face buttons and Start; a button the console has not is not drawn. Every finger
   counts by itself. One on the d-pad steers until it lifts, wherever it slides (a diagonal
   holds two directions); one on the buttons presses the button nearest to it, so a thumb
   can roll from one to the next. Nothing on it selects, zooms or opens a menu. `onHold`
   hears what the half holds, on each change, and nothing once it goes. */
import { useCallback, useEffect, useRef, useState, type PointerEvent } from 'react'
import { ChevronDown, ChevronLeft, ChevronRight, ChevronUp, Circle, Square, Triangle, X, type LucideIcon } from 'lucide-react'
import { toward, type Button, type Direction, type PadKey, type PadKeys } from '../lib/gamepad'
import { cx } from './cx'
import { ICON } from './icons'

const ARMS: [Direction, LucideIcon][] = [['up', ChevronUp], ['left', ChevronLeft], ['right', ChevronRight], ['down', ChevronDown]]
const SHAPES: Record<NonNullable<PadKey['shape']>, LucideIcon> = { cross: X, circle: Circle, square: Square, triangle: Triangle }

/** the middle of the d-pad where a thumb rests and points nowhere, of its half width */
const DEAD = 0.2
/** how far from a button's middle a finger still presses it, in button widths */
const REACH = 0.85

export function Pad({ side, keys, onHold }: {
  side: 'left' | 'right'
  /** the console's buttons (lib/gamepad.ts padOf) */
  keys: PadKeys
  onHold: (held: readonly Button[]) => void
}) {
  const box = useRef<HTMLDivElement>(null)
  const dpad = useRef<HTMLDivElement>(null)
  const fingers = useRef(new Map<number, { steers: boolean; on: readonly Button[] }>())
  const [held, setHeld] = useState<readonly Button[]>([])
  const told = useRef('')
  const hold = useRef(onHold)
  hold.current = onHold

  const tell = useCallback(() => {
    const now = [...new Set([...fingers.current.values()].flatMap(f => f.on))].sort()
    if (now.join() === told.current) return
    told.current = now.join()
    setHeld(now)
    hold.current(now)
  }, [])

  const steer = (e: PointerEvent): Button[] => {
    const r = dpad.current!.getBoundingClientRect()
    return toward((e.clientX - r.x) / r.width * 2 - 1, (e.clientY - r.y) / r.height * 2 - 1, DEAD)
  }
  const nearest = (e: PointerEvent): Button[] => {
    let best: Button | null = null, gap = 1
    for (const el of box.current!.querySelectorAll<HTMLElement>('[data-button]')) {
      const r = el.getBoundingClientRect()
      // in widths of the button: a wide shoulder button is reached along its whole width
      const dx = Math.max(0, Math.abs(e.clientX - r.x - r.width / 2) - (r.width - r.height) / 2)
      const off = Math.hypot(dx, e.clientY - r.y - r.height / 2) / (r.height * REACH)
      if (off < gap) { gap = off; best = el.dataset.button as Button }
    }
    return best ? [best] : []
  }

  const down = (e: PointerEvent<HTMLDivElement>) => {
    if (e.button !== 0) return
    e.preventDefault()
    e.currentTarget.setPointerCapture(e.pointerId)
    const steers = !!dpad.current?.contains(e.target as Node)
    fingers.current.set(e.pointerId, { steers, on: steers ? steer(e) : nearest(e) })
    tell()
  }
  const move = (e: PointerEvent) => {
    const f = fingers.current.get(e.pointerId)
    if (!f) return
    f.on = f.steers ? steer(e) : nearest(e)
    tell()
  }
  const up = (e: PointerEvent) => { if (fingers.current.delete(e.pointerId)) tell() }

  // the window lost the focus, or the pad goes: nothing stays pressed
  useEffect(() => {
    const now = fingers.current
    const drop = () => { now.clear(); tell() }
    window.addEventListener('blur', drop)
    return () => { window.removeEventListener('blur', drop); now.clear(); hold.current([]) }
  }, [tell])

  const draw = (k: PadKey, kind: 'round' | 'wide') => {
    const Shape = k.shape && SHAPES[k.shape]
    return (
      <span key={k.button} role="button" aria-label={k.name} data-button={k.button}
            className={cx('pad__key', `pad__key--${kind}`, held.includes(k.button) && 'is-held')}>
        {Shape ? <Shape size={ICON.lg} aria-hidden /> : k.label}
      </span>
    )
  }
  const shoulders = side === 'left' ? [...keys.left].reverse() : keys.right
  return (
    <div ref={box} className={cx('pad', `pad--${side}`)} onPointerDown={down} onPointerMove={move} onPointerUp={up}
         onPointerCancel={up} onLostPointerCapture={up} onContextMenu={e => e.preventDefault()}>
      {shoulders.length > 0 && <div className="pad__row">{shoulders.map(k => draw(k, 'wide'))}</div>}
      {side === 'left' ? (
        <div ref={dpad} className="pad__dpad" role="group" aria-label="D-pad">
          {ARMS.map(([d, Arrow]) => (
            <span key={d} className={cx('pad__arm', `pad__arm--${d}`, held.includes(d) && 'is-held')}><Arrow size={ICON.lg} aria-hidden /></span>
          ))}
          <span className="pad__hub" />
        </div>
      ) : (
        <div className={cx('pad__face', keys.face.length === 2 && 'pad__face--two')}>
          {keys.face.map(k => <span key={k.button} className={`pad__spot pad__spot--${k.button}`}>{draw(k, 'round')}</span>)}
        </div>
      )}
      <div className="pad__row">{draw(side === 'left' ? keys.select : keys.start, 'wide')}</div>
    </div>
  )
}
