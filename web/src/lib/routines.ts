/* Routines: the schedules (jobs as data, GET/PUT/DELETE /schedules, POST run, POST
   preview) and their runs (GET /runs, GET /runs/{id}, POST stop, POST retry; `run.state`
   on the feed). Every state, reason and time is the server's; the page says them as they are.
   The schedule list, a saved schedule and every answer that holds a run are the server's
   models (api.gen.ts, from server/celine/schedules/api.py). docs/ARCHITECTURE.md, Schedules. */
import { LOCALE } from './format'
import { del, json, post, request } from './api'
import type { Display, OneRun, RunDetail, RunList, RunState, SavedSchedule, Schedule, ScheduleList } from './api.gen'

export type { Run, RunAmend, RunState, Schedule } from './api.gen'
export type OnFail = Schedule['on_fail']

export type ScheduleBody = {
  label: string
  summary: string
  time?: string
  cron?: string
  prompt: string
  after: string[]
  reviewer: string
  reviewer_prompt: string
  turns: number
  note: string
  role: string
  idle_only: boolean
  wall_minutes: number | null
  tool_rounds: number | null
  daytime: boolean
  on: boolean
  /** left out, the stored one stays */
  on_fail?: OnFail
  /** left out, the stored one stays */
  note_as_written?: boolean
}

/** one of the fourteen days: failed when a schedule's newest try that day failed */
export type { RunDay as Day } from './api.gen'

/** `planned`: every slot still to come today, the server's list; empty for another day.
    `filters`: the State options of the day's list with their labels and counts */
export type Runs = RunList

/** GET /schedules: a field's choices and its "?" text, the server's */
export type ScheduleWords = Pick<ScheduleList, 'choices' | 'help'>

export type Trigger = { name: string; label: string; about: string; skill: string; kind: 'event' | 'watch'; on: boolean; fired_at: string | null }

const enc = encodeURIComponent

export const routinesApi = {
  schedules: (signal?: AbortSignal) =>
    request<ScheduleList>('/schedules', { signal }),
  put: (name: string, body: ScheduleBody) =>
    request<SavedSchedule>(`/schedules/${enc(name)}`, json('PUT', body)),
  remove: (name: string) => del<{ deleted: string }>(`/schedules/${enc(name)}`),
  runNow: (name: string) => post<OneRun>(`/schedules/${enc(name)}/run`),
  /** `text` filled as a run with the dates of `night` gets it (the page passes the day it shows) */
  preview: (night: string, text: string, signal?: AbortSignal) =>
    request<{ text: string }>('/schedules/preview', { ...json('POST', { night, text }), signal }).then(r => r.text),
  /** the runs of `day` (default today), the 14 days up to `until` (default today) */
  runs: (day?: string, signal?: AbortSignal, until?: string) => {
    const q = new URLSearchParams({ ...(day && { day }), ...(until && { until }) }).toString()
    return request<Runs>(`/runs${q ? `?${q}` : ''}`, { signal })
  },
  /** one schedule's newest runs, oldest first */
  runsOf: (schedule: string, signal?: AbortSignal) =>
    request<Runs>(`/runs?schedule=${enc(schedule)}`, { signal }).then(r => r.runs),
  run: (id: string, signal?: AbortSignal) => request<RunDetail>(`/runs/${enc(id)}`, { signal }),
  stop: (id: string) => post<OneRun>(`/runs/${enc(id)}/stop`),
  /** a failed, skipped or stopped run runs again now, for its night */
  retry: (id: string) => post<OneRun>(`/runs/${enc(id)}/retry`),
  /** what the events started: their conversations (GET /background), newest first */
  tasks: (signal?: AbortSignal) => request<{ background: EventTask[] }>('/background-conversations', { signal }).then(r => r.background),
  triggers: (signal?: AbortSignal) => request<{ triggers: Trigger[] }>('/triggers', { signal }).then(r => r.triggers),
  setTrigger: (name: string, on: boolean) =>
    request<Trigger & { applied: boolean }>(`/triggers/${enc(name)}`, json('PUT', { on })),
}

/** a server event that changes a run */
export const isRunEvent = (ev: { type: string }) => ev.type === 'run.state' || ev.type === 'approvals.changed'

/** a run that is over: Retry or Run now instead of Stop */
export const FINISHED: (RunState | 'planned')[] = ['done', 'failed', 'skipped', 'stopped']

/** a run that ended unfinished: Retry runs it again, once */
export const RETRIES: RunState[] = ['failed', 'skipped', 'stopped']

/** a day's date as a heading: "Saturday 10 October" */
export const dayWords = (day: string) =>
  new Date(`${day}T12:00:00`).toLocaleDateString(LOCALE, { weekday: 'long', day: 'numeric', month: 'long' })

/** GET /background: the conversation a fired event started (the runs' are under their days) */
export type EventTask = {
  id: string
  title: string
  kind: 'background'
  /** the event's name */
  trigger: string | null
  working: boolean
  /** how it stands as the page shows it, the server's words and tone */
  display: Display
  last_line: string
  updated_at: string
  /** an approval waits in it or in a sub-agent of it */
  asked: boolean
}
