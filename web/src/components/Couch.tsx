/* The couch: while the agent plays a game of its own on the game helper, a banner across the
   top opens it. On it the game's screen, the agent's move and its reason beside it, the chat
   of the conversation it plays from (the server's, both sides, and its quick voice's lines
   in their own register) and a box that writes to it (a turn that runs reads it at its next
   step). The game is asked once a second while the
   couch is open and the page visible (lib/couch.ts useWatch). A move with a replay plays it,
   every frame decoded first, then shows the still; a game with no picture shows its text.
   When the game ends the couch closes and the banner goes.

   A co-op game has a seat for you (lib/seat.ts): Join game sits you down at Port 1, and the
   game runs live on the same screen until you leave. You play with a keyboard, a gamepad or,
   on a touch screen, the pad beside the picture (under it on a phone held upright). Held
   sideways there is no room for the chat beside it: Chat shows it in the pad's place. */
import { useCallback, useEffect, useRef, useState, type ReactNode, type RefObject } from 'react'
import { Gamepad2, LogOut, MessageCircle, Sofa, Zap } from 'lucide-react'
import {
  Button, ComposerBox, Fold, ICON, IconButton, InlineError, LoadingRow, Notice, Pad, Screen, Sheet, StateWord, SubHead, coarse, cx,
  useLandscape, usePhone, useSmall, useTouch,
} from '../ui'
import { SoundButton } from './SoundButton'
import { conversationApi } from '../lib/api'
import { couchApi, useCouchState, useWatch, type CouchLine, type CouchNow } from '../lib/couch'
import { controls, padOf, shapeOf, type PadKeys } from '../lib/gamepad'
import { isTyping } from '../lib/keys'
import { useName } from '../lib/name'
import { useSeat } from '../lib/seat'
import { useAction } from '../lib/useAction'
import { useStickToBottom } from '../lib/useStickToBottom'
import './Couch.css'

/** answers in a row that find no game before the couch closes: a moment's lost connection keeps it open */
const MISSES = 2

/** the game's name as a person says it: the helper's role without its system and its file's
    ending (GBA:demo-quest.gba is demo-quest), else the game */
const gameTitle = (role: string | null, game: string | null) =>
  role?.replace(/^[A-Za-z0-9]+:/, '').replace(/\.[A-Za-z0-9]{2,4}$/, '') || game

export function Couch() {
  const name = useName()
  const { state, reload } = useCouchState()
  const [open, setOpen] = useState(false)
  // the game ended: the couch closes, and a game started later shows its banner again
  useEffect(() => { if (!state.playing) setOpen(false) }, [state.playing])
  const ended = useCallback(() => { setOpen(false); reload() }, [reload])
  if (!state.playing) return null
  if (open) return <CouchSheet game={state.game} onClose={() => setOpen(false)} onEnded={ended} />
  return name ? (
    <Notice icon={state.seat ? Gamepad2 : Sofa} className="couch-banner"
            title={state.seat ? `Play with ${name}` : `Sit on the couch with ${name}`}
            action={{ label: 'Open', onClick: () => setOpen(true) }} />
  ) : null
}

function CouchSheet({ game, onClose, onEnded }: { game: string | null; onClose: () => void; onEnded: () => void }) {
  const name = useName()
  const { now, error } = useWatch()
  // the last answer with the game stays on screen through a missed one
  const [shown, setShown] = useState<CouchNow | null>(null)
  const misses = useRef(0)
  useEffect(() => {
    if (now === null) return
    if (now.playing) { misses.current = 0; setShown(now); return }
    if (++misses.current >= MISSES) onEnded()
  }, [now, onEnded])
  const title = (shown ? gameTitle(shown.role, shown.game) : game) || name

  const screen = useRef<Projector | null>(null)
  const stage = useRef<HTMLDivElement>(null)
  const small = useSmall(), touch = useTouch(), landscape = useLandscape(), phone = usePhone()
  const seat = useSeat(img => screen.current?.live(img), !small)
  const seated = seat.state !== 'off'
  const pad = padOf(shown?.system ?? null)
  const [chat, setChat] = useState(false)
  const [typing, setTyping] = useState(false)
  // a touch screen shows the pad: at the sides held sideways (the chat takes its place),
  // under the picture upright, gone while the keyboard of the screen is up
  const sideways = seated && touch && landscape
  const padded = seated && touch && !(sideways ? chat : typing)
  // the size of the last picture: its shape is the screen's
  const [size, setSize] = useState({ width: 4, height: 3 })
  // the game has the keys: the page's focus goes to its picture, and from a button back to it
  const toGame = () => stage.current?.focus({ preventScroll: true })
  const join = () => { setChat(false); seat.join(); toGame() }
  // the message box has the keys: the game stands still until you are done with it
  const { pause } = seat
  useEffect(() => { if (seated) pause(typing) }, [seated, typing, pause])
  return (
    <Sheet title={title} size={seated ? 'full' : 'xl'} onClose={onClose} closeButton={!sideways}
           tools={seated && <>
             <SoundButton on={seat.sounding} onChange={on => { seat.setSound(on); toGame() }} />
             {sideways && <IconButton icon={MessageCircle} label="Chat" pressed={chat} onClick={() => setChat(v => !v)} />}
             {sideways ? <IconButton icon={LogOut} label="Leave game" onClick={seat.leave} />
               : <Button icon={phone ? undefined : LogOut} onClick={seat.leave}>Leave game</Button>}
           </>}>
      <div className={cx('couch', seated && 'couch--seated', padded && 'couch--padded', sideways && 'couch--sideways', sideways && chat && 'couch--chat')}
           style={{ '--shape': shapeOf(shown?.system ?? null, size.width, size.height) } as React.CSSProperties}>
        {shown ? (<>
          <div ref={stage} className="couch__stage" tabIndex={-1} role="group" aria-label="Game">
            {shown.has_frame || seated
              ? <Frames screen={screen} step={shown.step} clip={shown.clip_step} live={seated} onSize={setSize} />
              : <Screen mono className="couch__screen">{shown.digest ?? ''}</Screen>}
            {seat.state === 'reconnecting'
              ? <span className="couch__lost" role="status"><StateWord tone="running">Reconnecting</StateWord></span>
              : seated && typing && <span className="couch__lost" role="status"><StateWord>Paused</StateWord></span>}
          </div>
          {shown.seat && !seated && (
            <div className="couch__join">
              <Button variant="primary" icon={Gamepad2} onClick={join}>Join game</Button>
              {seat.end && <span role="status"><StateWord tone={seat.end.tone}>{seat.end.words}</StateWord></span>}
            </div>
          )}
          <div className="couch__side" hidden={sideways && !chat}
               onFocus={e => setTyping(isTyping(e.target))} onBlur={() => { if (document.hasFocus()) setTyping(false) }}>
            {seated && touch
              ? <Plan stance={seat.stance} />
              : <Moves now={shown} error={error}>
                  {seated && <Controls pad={pad} />}
                  <Plan stance={seat.stance} />
                </Moves>}
            {shown.conversation_id && (
              <Talk key={shown.conversation_id} conversation={shown.conversation_id} lines={shown.talk}
                    onSent={seated ? () => { seat.wake(); toGame() } : undefined} onEscape={seated ? toGame : undefined} />
            )}
          </div>
          {padded && <Pad side="left" keys={pad} onHold={held => seat.hold('left', held)} />}
          {padded && <Pad side="right" keys={pad} onHold={held => seat.hold('right', held)} />}
        </>) : error ? <InlineError message={error} /> : <LoadingRow />}
      </div>
    </Sheet>
  )
}

/** the standing rules the agent left on its own side of the game, which play while it thinks;
    nothing while it left none */
function Plan({ stance }: { stance: string | null }) {
  const name = useName()
  return stance && stance !== 'idle' ? <p className="couch__action">{name}'s plan: {stance}</p> : null
}

/** the keys of the game's pad */
function Controls({ pad }: { pad: PadKeys }) {
  return (
    <Fold title="Controls" defaultOpen remember="couch-controls">
      <dl className="couch__controls">
        {controls(pad).map(c => (
          <div key={c.name}><dt>{c.name}</dt><dd>{c.keys.map(k => <kbd key={k}>{k}</kbd>)}</dd></div>
        ))}
      </dl>
    </Fold>
  )
}

/** the game's picture: the still after each move, and before it the move's replay when it
    has one; `live`, your seat's pictures (Projector.live) */
function Frames({ screen, step, clip, live, onSize }: {
  screen: RefObject<Projector | null>
  step: number | null
  clip: number | null
  live: boolean
  onSize: (size: { width: number; height: number }) => void
}) {
  const canvas = useRef<HTMLCanvasElement>(null)
  const [drawn, setDrawn] = useState(false)
  const sized = useRef(onSize)
  sized.current = onSize
  useEffect(() => {
    const p = screen.current = new Projector(canvas.current!, () => setDrawn(true), s => sized.current(s))
    return () => { p.stop(); screen.current = null }
  }, [screen])
  useEffect(() => { screen.current?.follow(step, clip, live) }, [screen, step, clip, live])
  return (
    <Screen className="couch__screen">
      <canvas ref={canvas} className={cx('couch__canvas', !drawn && 'couch__canvas--empty')} />
    </Screen>
  )
}

async function decoded(src: string): Promise<HTMLImageElement> {
  const img = new Image()
  img.src = src
  await img.decode()
  return img
}

/* What the canvas shows. A move made before you came stays its still; a move with a replay
   plays it (every frame decoded before the first is drawn, so each one paints), then the
   still of the newest move. A replay that comes while one plays waits for it. While you play
   it shows your seat's pictures and nothing else, and the last of them stays until the
   agent's next move. */
class Projector {
  private canvas: HTMLCanvasElement
  private onDrawn: () => void
  private onSize: (size: { width: number; height: number }) => void
  private seated = false
  private drawn = false
  private stopped = false
  private playing = false
  private waiting = false
  /** the move the still shows, and the last move whose replay played */
  private step: number | null = null
  private played: number | null = null
  private seen = false
  /** the newest still asked for: an older one that decodes later is dropped */
  private still = 0

  constructor(canvas: HTMLCanvasElement, onDrawn: () => void, onSize: (size: { width: number; height: number }) => void) {
    this.canvas = canvas
    this.onDrawn = onDrawn
    this.onSize = onSize
  }

  stop() { this.stopped = true }

  /** one picture of your seat */
  live(img: ImageBitmap) { if (this.seated) this.draw(img, img.width, img.height) }

  follow(step: number | null, clip: number | null, seated: boolean) {
    const moved = !this.seen || step !== this.step
    const fresh = this.seen && clip !== null && clip === step && this.played !== step
    if ((!this.seen || seated) && clip === step) this.played = step
    this.seen = true
    this.step = step
    this.seated = seated
    if (seated) return
    if (fresh) {
      this.played = step
      void this.replay()
    } else if (moved && !this.playing) {
      this.showStill()
    }
  }

  private async replay() {
    if (this.playing) { this.waiting = true; return }
    this.playing = true
    try {
      do {
        this.waiting = false
        const clip = await couchApi.replay()
        if (this.stopped) return
        const frames = await Promise.all(clip.frames.map(f => decoded(`data:image/jpeg;base64,${f}`)))
        if (this.stopped || this.seated) return
        await this.play(frames, clip.fps)
      } while (this.waiting && !this.stopped)
    } catch {
      // no replay after all: the still
    } finally {
      this.playing = false
    }
    if (!this.stopped) this.showStill()
  }

  private play(frames: HTMLImageElement[], fps: number): Promise<void> {
    return new Promise(done => {
      let start: number | null = null
      let shown = -1
      const tick = (t: number) => {
        if (this.stopped || this.seated) return done()
        start ??= t
        const at = Math.floor((t - start) * fps / 1000)
        const frame = frames[at]
        if (!frame) return done()
        if (at !== shown) { this.draw(frame, frame.naturalWidth, frame.naturalHeight); shown = at }
        requestAnimationFrame(tick)
      }
      requestAnimationFrame(tick)
    })
  }

  private showStill() {
    const n = ++this.still
    decoded(couchApi.frame(this.step)).then(img => {
      if (!this.stopped && !this.seated && !this.playing && n === this.still) this.draw(img, img.naturalWidth, img.naturalHeight)
    }, () => { /* none yet: the last picture stays */ })
  }

  private draw(img: CanvasImageSource, width: number, height: number) {
    const c = this.canvas
    if (c.width !== width || c.height !== height || !this.drawn) {
      c.width = width
      c.height = height
      // a small picture scaled up keeps its pixels; one of 480 lines is smoothed
      c.dataset.lines = height > 300 ? 'many' : 'few'
      this.onSize({ width, height })
    }
    c.getContext('2d')?.drawImage(img, 0, 0)
    if (!this.drawn) { this.drawn = true; this.onDrawn() }
  }
}

/** its move: the move's number, how long it has been thinking, its reason and its move, what
    handed control back to it, the last plays and the game's numbers; `children` over them */
function Moves({ now, error, children }: { now: CouchNow; error: string | null; children?: ReactNode }) {
  const phone = usePhone()
  const numbers = [now.signals, now.ram].flatMap(s => (s ? s.split(' | ') : []))
  const thinking = now.since_s !== null && now.since_s >= 1 ? Math.floor(now.since_s) : null
  return (
    <div className="couch__moves">
      {children}
      <p className="couch__now">
        {now.step !== null && <span>Move {now.step}</span>}
        {thinking !== null && <StateWord tone="running">Thinking for {thinking} s</StateWord>}
      </p>
      {now.reason && <p className="couch__reason">{now.reason}</p>}
      {now.action && <p className="couch__action">{now.action}</p>}
      {now.wake && <p className="couch__wake">Handed back: {now.wake}</p>}
      {now.events.length > 0 && (
        <div>
          <SubHead>Recent</SubHead>
          <ul className="couch__plays">{now.events.map((e, i) => <li key={i}>{e}</li>)}</ul>
        </div>
      )}
      {numbers.length > 0 && (
        <Fold title="Numbers" defaultOpen={!phone} remember="couch-numbers">
          <ul className="couch__numbers">{numbers.map((n, i) => <li key={i}>{n}</li>)}</ul>
        </Fold>
      )}
      {error && <InlineError compact message={error} />}
    </div>
  )
}

/** who said a line: its quick voice is the agent too, so its lines go under its name */
const speaker = (by: CouchLine['by'] | undefined) => (by === undefined ? null : by === 'user' ? 'user' : 'agent')

/** the chat of the conversation it plays from, newest at the bottom, and the box that writes
    to it. A line you sent shows with Sent until its turn reads it and the server's copy takes
    its place. A line of its quick voice (the server's quick model call while it plays) stays
    under its name in a lighter register, with its mark. `onSent` and `onEscape` while you
    play: the line went, and Escape in the box gives the keys back to the game */
function Talk({ conversation, lines, onSent, onEscape }: {
  conversation: string; lines: CouchLine[]; onSent?: () => void; onEscape?: () => void
}) {
  const name = useName()
  const [text, setText] = useState('')
  const [sent, setSent] = useState<{ id: number; text: string }[]>([])
  const send = useAction(async (words: string) => {
    const r = await conversationApi.send(conversation, words)
    setText(t => (t === words ? '' : t))
    setSent(s => [...s, { id: r.intercom_id, text: words }])
    onSent?.()
  })
  const landed = new Set(lines.map(l => l.intercom_id))
  const waiting = sent.filter(s => !landed.has(s.id))
  // a line whose copy came is done with: it stays gone when its copy leaves the chat's window
  useEffect(() => {
    const ids = new Set(lines.map(l => l.intercom_id))
    setSent(s => (s.some(x => ids.has(x.id)) ? s.filter(x => !ids.has(x.id)) : s))
  }, [lines])
  const rows = [
    ...lines.map(l => ({ key: l.id, by: l.by, text: l.text, sent: false })),
    ...waiting.map(s => ({ key: `sent-${s.id}`, by: 'user' as const, text: s.text, sent: true })),
  ]
  const box = useRef<HTMLDivElement>(null)
  const { onScroll } = useStickToBottom(box, [rows.at(-1)?.key], [conversation], [rows.length > 0])
  return (
    <div className="couch__chat">
      {rows.length > 0 && (
        <div ref={box} className="couch__talk" role="log" onScroll={onScroll}>
          <ul className="couch__lines">
            {rows.map((r, i) => (
              <li key={r.key} className="couch__line">
                {speaker(rows[i - 1]?.by) !== speaker(r.by) && <span className="couch__who">{r.by === 'user' ? 'You' : name}</span>}
                <span className={cx('couch__said', r.by === 'quick' && 'couch__said--quick')}>
                  {r.by === 'quick' && <span className="couch__quick" role="img" aria-label="Quick voice" title="Quick voice"><Zap size={ICON.xs} aria-hidden /></span>}
                  {r.text}{r.sent && <> <StateWord>Sent</StateWord></>}
                </span>
              </li>
            ))}
          </ul>
        </div>
      )}
      {send.error && <InlineError compact message={send.error} />}
      <ComposerBox value={text} onChange={setText} placeholder={`Message ${name}`} autoFocus={!coarse()}
                   ready={!!text.trim() && !send.busy} running={send.busy}
                   onKeyDown={e => { if (onEscape && e.key === 'Escape') { e.preventDefault(); e.stopPropagation(); onEscape() } }}
                   onSend={() => void send.run(text)} />
    </div>
  )
}
