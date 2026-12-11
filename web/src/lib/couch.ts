/* The couch: the agent playing a game of its own on the game helper, watched from the app
   (server/celine/couch). GET /api/couch/status and the event couch.state say whether it
   plays (the banner). GET /api/couch is the game now with the recent chat of the
   conversation it plays from (its quick voice's lines in it, `by` quick), and every ask
   tells the agent you watch, so it is asked only while the couch is on screen and the page
   is visible (useWatch). The types are the server's route models (api.gen.ts). */
import { useEffect, useState } from 'react'
import { request } from './api'
import type { CouchLine, CouchNow, CouchReplay, CouchState } from './api.gen'
import { useServerEvents } from './bus'
import { errorText } from './format'
import { useResource } from './useResource'

export type { CouchLine, CouchNow, CouchReplay, CouchState }

export const couchApi = {
  status: (signal?: AbortSignal) => request<CouchState>('/couch/status', { signal }),
  /** the game now; the agent hears that you watch */
  now: (signal?: AbortSignal) => request<CouchNow>('/couch', { signal }),
  /** its last move, every second frame */
  replay: () => request<CouchReplay>('/couch/replay'),
  /** its picture after move `step` (the step makes each move its own address) */
  frame: (step: number | null) => `/api/couch/frame?step=${step ?? 0}`,
}

const OFF: CouchState = { playing: false, game: null, seat: false, conversation_id: null }

/** whether it plays a game of its own: the server's state, then each couch.state. `reload`:
    the couch found the game over first, so the server's state is asked again */
export function useCouchState(): { state: CouchState; reload: () => void } {
  const res = useResource(signal => couchApi.status(signal), [], { onReconnect: true })
  const { set, reload } = res
  useServerEvents(ev => {
    if (ev.type !== 'couch.state') return
    set({
      playing: ev.playing === true,
      game: typeof ev.game === 'string' ? ev.game : null,
      seat: ev.seat === true,
      conversation_id: typeof ev.conversation_id === 'string' ? ev.conversation_id : null,
    })
  })
  return { state: res.data ?? OFF, reload }
}

/** how often the couch asks for the game */
const EVERY = 1000

const visible = () => document.visibilityState === 'visible'

/** the game now, asked once a second while the page is visible; a hidden tab or a locked
    phone asks nothing, so the agent is never told you watch when you do not */
export function useWatch(): { now: CouchNow | null; error: string | null } {
  const [now, setNow] = useState<CouchNow | null>(null)
  const [error, setError] = useState<string | null>(null)
  useEffect(() => {
    let timer: number | undefined
    let asking: AbortController | null = null
    let gone = false
    const ask = () => {
      timer = undefined
      if (gone || asking || !visible()) return
      const ctl = asking = new AbortController()
      couchApi.now(ctl.signal)
        .then(n => { if (!ctl.signal.aborted) { setNow(n); setError(null) } },
              e => { if (!ctl.signal.aborted) setError(errorText(e)) })
        .finally(() => {
          if (asking === ctl) asking = null
          if (!gone && visible() && timer === undefined) timer = window.setTimeout(ask, EVERY)
        })
    }
    const onVisibility = () => {
      if (visible()) { if (timer === undefined) ask(); return }
      window.clearTimeout(timer)
      timer = undefined
      asking?.abort()
      asking = null
    }
    document.addEventListener('visibilitychange', onVisibility)
    ask()
    return () => {
      gone = true
      document.removeEventListener('visibilitychange', onVisibility)
      window.clearTimeout(timer)
      asking?.abort()
    }
  }, [])
  return { now, error }
}
