/* Your seat at Port 1 of a co-op game, WS /ws/couch/seat (server/celine/couch/seat.py has
   every message). The server is the game's clock: it runs a tick with the buttons this page
   holds and sends the tick's sound and pictures back. Here: the buttons from the keyboard, a
   gamepad and the pad on the screen, told on each change; the pictures decoded in order and
   drawn with their sound (lib/playout.ts), each told as seen, so the game waits for a slow
   page; the sound through lib/sound.ts. Every button is let go when the page is hidden or
   loses the focus, and when you leave. A lost connection is taken up again. */
import { useCallback, useEffect, useRef, useState } from 'react'
import type { Display } from './api.gen'
import { buttonOf, read, type Button } from './gamepad'
import { isTyping } from './keys'
import { Playout, type Waiting } from './playout'
import { backoffMs } from './socket'
import { Sound, useSoundPref } from './sound'

/** playing: pictures come. reconnecting: the connection went, the game stands still */
export type SeatState = 'off' | 'joining' | 'playing' | 'reconnecting'

/** a binary message's first byte: what it holds */
const PICTURE = 1, SOUND = 2
/** the sound's head: its type, its channels, two empty bytes, its rate */
const SOUND_HEAD = 8
/** pictures in one tick */
const IN_TICK = 2

type Hears = {
  state: (s: SeatState) => void
  stance: (s: string) => void
  end: (why: Display) => void
  picture: (img: ImageBitmap) => void
  sounding: (on: boolean) => void
}

const visible = () => document.visibilityState === 'visible'

class Link {
  private hears: Hears
  private full: boolean
  private sock: WebSocket | null = null
  private attempt = 0
  private retry: number | undefined
  private over = false
  /** what each source holds: the keyboard, a gamepad, a side of the pad on the screen */
  private held = new Map<string, readonly Button[]>()
  private keys = new Set<string>()
  private told = ''
  private sound = new Sound(on => this.heard(on))
  private wantsSound = false
  private paused = false
  /** the sound of the tick whose pictures come now, and how many of them came */
  private piece: { at: number; long: number; pictures: number } | null = null
  private decoded: Promise<void> = Promise.resolve()
  private waiting: (Waiting & { img: ImageBitmap | null })[] = []
  private playout = new Playout()
  private seen = 0
  private frame = 0

  constructor(full: boolean, hears: Hears) {
    this.full = full
    this.hears = hears
  }

  open() {
    document.addEventListener('visibilitychange', this.onVisibility)
    document.addEventListener('focusin', this.onFocus)
    window.addEventListener('blur', this.release)
    window.addEventListener('keydown', this.onKeyDown)
    window.addEventListener('keyup', this.onKeyUp)
    this.frame = requestAnimationFrame(this.onFrame)
    this.connect()
  }

  /** you leave, or the couch closes */
  leave() {
    if (this.over) return
    this.release()
    this.say({ type: 'leave' })
    this.close()
  }

  hold(source: string, buttons: readonly Button[]) {
    if (buttons.length) this.held.set(source, buttons)
    else this.held.delete(source)
    this.tell()
  }

  wake() { this.say({ type: 'wake' }) }

  /** you type to the agent: the game stands still until you are done */
  pause(on: boolean) {
    this.paused = on
    this.say({ type: 'hold', on })
  }

  show(full: boolean) {
    this.full = full
    this.say({ type: 'view', full })
  }

  /** sound on or off; on is called in a tap (lib/sound.ts) */
  async play(on: boolean) {
    this.wantsSound = on
    if (on) await this.sound.start()
    if (!this.over) this.heard(this.sound.playing)
  }

  /** the sound plays or not: the server asks the game for it only while it does */
  private heard(playing: boolean) {
    const on = playing && this.wantsSound
    this.say({ type: 'sound', on })
    this.hears.sounding(on)
  }

  private say(message: Record<string, unknown>) {
    if (this.sock?.readyState === WebSocket.OPEN) this.sock.send(JSON.stringify(message))
  }

  private connect = () => {
    window.clearTimeout(this.retry)
    const proto = location.protocol === 'https:' ? 'wss' : 'ws'
    const sock = this.sock = new WebSocket(`${proto}://${location.host}/ws/couch/seat`)
    sock.binaryType = 'arraybuffer'
    sock.onopen = () => {
      this.drop()
      this.seen = 0
      this.told = ''
      this.say({ type: 'view', full: this.full })
      this.heard(this.sound.playing)
      if (!visible()) this.say({ type: 'away', away: true })
      if (this.paused) this.say({ type: 'hold', on: true })
      this.tell()
    }
    sock.onmessage = e => {
      if (this.sock !== sock) return
      if (e.data instanceof ArrayBuffer) this.onBinary(sock, e.data)
      else this.onText(String(e.data))
    }
    sock.onclose = () => {
      if (this.over || this.sock !== sock) return
      this.sock = null
      this.hears.state('reconnecting')
      // a hidden page comes back when it shows (onVisibility)
      if (visible()) this.retry = window.setTimeout(this.connect, backoffMs(this.attempt++))
    }
  }

  private close() {
    this.over = true
    window.clearTimeout(this.retry)
    cancelAnimationFrame(this.frame)
    document.removeEventListener('visibilitychange', this.onVisibility)
    document.removeEventListener('focusin', this.onFocus)
    window.removeEventListener('blur', this.release)
    window.removeEventListener('keydown', this.onKeyDown)
    window.removeEventListener('keyup', this.onKeyUp)
    this.sock?.close()
    this.sock = null
    this.sound.stop()
    this.drop()
  }

  private drop() {
    for (const p of this.waiting) p.img?.close()
    this.waiting = []
    this.piece = null
  }

  // ---- what comes ----------------------------------------------------------------------

  private onText(text: string) {
    let m: { type?: unknown; stance?: unknown; display?: Display }
    try { m = JSON.parse(text) as typeof m } catch { return }
    if (m.type === 'stance') this.hears.stance(String(m.stance))
    if (m.type === 'end' && m.display) {
      this.close()
      this.hears.end(m.display)
    }
  }

  private onBinary(sock: WebSocket, data: ArrayBuffer) {
    const kind = new Uint8Array(data, 0, 1)[0]
    if (kind === SOUND) {
      const head = new DataView(data)
      const piece = this.sound.play(new Int16Array(data.slice(SOUND_HEAD)), head.getUint8(1), head.getUint32(4, true))
      this.piece = piece && { ...piece, pictures: 0 }
      return
    }
    if (kind !== PICTURE) return
    const piece = this.piece
    const at = piece && piece.at + piece.long * piece.pictures / IN_TICK
    if (piece && ++piece.pictures === IN_TICK) this.piece = null
    // decoded side by side, queued in the order they came; one that is no picture counts
    // as seen, so the game goes on
    const img = createImageBitmap(new Blob([new Uint8Array(data, 1)], { type: 'image/jpeg' })).catch(() => null)
    this.decoded = this.decoded.then(async () => {
      const ready = await img
      if (this.over || this.sock !== sock) { ready?.close(); return }
      this.waiting.push({ img: ready, at, came: performance.now() })
    })
  }

  private onFrame = (now: number) => {
    this.frame = requestAnimationFrame(this.onFrame)
    if (document.hasFocus()) this.readPads()
    const over = this.waiting.splice(0, this.playout.due(this.waiting, now, this.sound.heard(now)))
    if (!over.length) return
    const shown = over.filter(p => p.img !== null).at(-1)
    if (shown?.img) {
      this.hears.picture(shown.img)
      if (this.seen === 0) { this.attempt = 0; this.hears.state('playing') }
    }
    for (const p of over) p.img?.close()
    this.seen += over.length
    this.say({ type: 'seen', frames: this.seen })
  }

  // ---- the buttons ---------------------------------------------------------------------

  private tell() {
    const buttons = [...new Set([...this.held.values()].flat())].sort()
    const all = buttons.join()
    if (all === this.told) return
    this.told = all
    this.say({ type: 'pad', buttons })
  }

  private release = () => {
    this.keys.clear()
    this.held.clear()
    this.tell()
  }

  private readPads() {
    const pads = navigator.getGamepads?.() ?? []
    this.hold('gamepad', pads.flatMap(p => (p?.connected ? read(p) : [])))
  }

  private holdKeys() {
    this.hold('keys', [...this.keys].flatMap(code => buttonOf(code) ?? []))
  }

  private onKeyDown = (e: KeyboardEvent) => {
    const button = buttonOf(e.code)
    if (!button || e.ctrlKey || e.metaKey || e.altKey || isTyping(e.target)) return
    // Enter on a button of the page presses that button
    if (e.code === 'Enter' && e.target instanceof Element && e.target.closest('button, a')) return
    e.preventDefault()
    if (e.repeat) return
    this.keys.add(e.code)
    this.holdKeys()
  }

  private onKeyUp = (e: KeyboardEvent) => {
    // a Mac says nothing of a key let go while Command is down
    if (e.key === 'Meta') this.keys.clear()
    else if (!this.keys.delete(e.code)) return
    this.holdKeys()
  }

  /** the message box takes the keys: what they held is let go */
  private onFocus = (e: FocusEvent) => {
    if (!isTyping(e.target)) return
    this.keys.clear()
    this.holdKeys()
  }

  private onVisibility = () => {
    if (!visible()) this.release()
    this.say({ type: 'away', away: !visible() })
    if (visible() && this.sock === null && !this.over) this.connect()
  }
}

export type Seat = {
  state: SeatState
  /** the standing rules the agent left on Port 2, "idle" for none */
  stance: string | null
  /** why the server ended your seat */
  end: Display | null
  /** call it in a tap: the sound starts there */
  join: () => void
  leave: () => void
  /** the buttons a side of the pad on the screen holds */
  hold: (source: string, buttons: readonly Button[]) => void
  /** the agent's wait ends: you wrote to it */
  wake: () => void
  /** the game stands still while you type to the agent */
  pause: (on: boolean) => void
  sounding: boolean
  setSound: (on: boolean) => void
}

/** your seat; `picture` gets each picture as it is due, and is done with it when it
    returns. `full`: pictures at full size */
export function useSeat(picture: (img: ImageBitmap) => void, full: boolean): Seat {
  const [state, setState] = useState<SeatState>('off')
  const [stance, setStance] = useState<string | null>(null)
  const [end, setEnd] = useState<Display | null>(null)
  const [wanted, setWanted] = useSoundPref()
  const [sounding, setSounding] = useState(false)
  const link = useRef<Link | null>(null)
  const draw = useRef(picture)
  draw.current = picture

  const gone = useCallback(() => {
    link.current = null
    setState('off')
    setStance(null)
    setSounding(false)
  }, [])
  const join = useCallback(() => {
    if (link.current) return
    const l = link.current = new Link(full, {
      state: setState, stance: setStance, sounding: setSounding,
      end: why => { gone(); setEnd(why) },
      picture: img => draw.current(img),
    })
    setEnd(null)
    setState('joining')
    l.open()
    if (wanted) void l.play(true)
  }, [full, gone, wanted])
  const leave = useCallback(() => { link.current?.leave(); gone() }, [gone])
  const hold = useCallback((source: string, buttons: readonly Button[]) => link.current?.hold(source, buttons), [])
  const wake = useCallback(() => link.current?.wake(), [])
  const pause = useCallback((on: boolean) => link.current?.pause(on), [])
  const setSound = useCallback((on: boolean) => { setWanted(on); void link.current?.play(on) }, [setWanted])

  useEffect(() => link.current?.show(full), [full])
  useEffect(() => () => link.current?.leave(), [])
  return { state, stance, end, join, leave, hold, wake, pause, sounding, setSound }
}
