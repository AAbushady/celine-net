/* Written from the server's route models (server/celine/page_types.py). Do not edit:
   change the model and write it again with
   `uv run python -m celine.page_types > web/src/lib/api.gen.ts`. */

export type AI = {
  state: "pending" | "done" | "failed" | "skipped"
  model: string | null
  generated_at: number | null
  error: string | null
  stale: boolean
}

export type AgentIn = {
  brief: string
  name: string
  access?: string | null
  folder?: string | null
  model?: string | null
  cli?: string | null
  device?: string | null
}

/** Where a sub-agent stands (sub_agents/store.py `look` works it out; nothing stores it). */
export type AgentState = "queued" | "working" | "done" | "stopped" | "failed" | "paused"

export type AskBody = {
  of: string
  prompt: string
  text?: string
}

export type Backlink = {
  id: number
  path: string
  title: string
}

/** A batch of images, tracks or clips (batches.view). */
export type Batch = {
  id: string
  kind: "images" | "music" | "video"
  conversation_id: string | null
  /** where its conversation opens; null for yours */
  link: string | null
  tool_call_id: string | null
  state: "running" | "done" | "stopped"
  created_at: string
  finished_at: string | null
  items: BatchItem[]
}

/** One slot of a batch: the request and what became of it. */
export type BatchItem = {
  index: number
  state: "waiting" | "running" | "done" | "failed" | "stopped"
  seed: number
  preset?: string | null
  provider?: string | null
  attachment?: MadeFile | null
  seconds?: number | null
  /** the seconds it waited in ComfyUI's queue */
  queued?: number | null
  /** why it failed */
  error?: string | null
  /** what a running item does now */
  note?: string | null
  /** a running item's steps, while its node counts them */
  steps?: Steps | null
  warnings?: string[] | null
  prompt?: string | null
  negative?: string | null
  width?: number | null
  height?: number | null
  mode?: string | null
  model?: string | null
  loras?: string[] | null
  triggers?: string[] | null
  source?: SourceFile | null
  source2?: SourceFile | null
  source3?: SourceFile | null
  source4?: SourceFile | null
  style?: string | null
  lyrics?: string | null
  title?: string | null
  instrumental?: boolean | null
  duration?: number | null
  /** a made track's seconds */
  lasts?: number | null
  /** a clip's frames */
  length?: number | null
  fps?: number | null
  frames?: Still[] | null
  /** the clip this one gives its sound */
  sound_for?: SourceFile | null
  /** the track a clip moves to and keeps as its sound */
  track?: SourceFile | null
  /** the second of its track the clip starts at */
  track_start?: number | null
  /** the clip whose motion a clip follows */
  motion?: SourceFile | null
}

export type BatchItemPatch = {
  kept: boolean
}

export type BatchList = {
  batches: Batch[]
}

export type Body_upload_api_documents_post = {
  files: string[]
  paths?: string[]
  modes?: string[]
  folder?: string
  title?: string
  description?: string
}

export type Body_upload_attachment_api_attachments_post = {
  file: string
}

export type BranchBody = {
  message_id: string
}

export type BulkIn = {
  what: "conversations" | "documents" | "folders" | "notes" | "chats" | "terminals"
  action: "archive" | "unarchive" | "trash" | "restore" | "purge"
  ids?: string[]
  older_than?: number | null
  kind?: ("chat" | "mission") | null
  dry_run?: boolean
}

export type Call = {
  tool: string
  args?: Record<string, unknown>
}

/** Only the fields sent are changed; `name: null` clears your name. */
export type ChatPatch = {
  name?: string | null
  trashed?: boolean | null
}

/** Whether the comfy helper keeps a Civitai key; the key never comes back. */
export type CivitaiKey = {
  state: KeyState
  display: Display
}

export type CivitaiKeyIn = {
  key: string
}

export type CodeIn = {
  code: string
}

export type ContinueBody = {
  wait?: boolean
}

/** One conversation of a path from the top down (homes.path). */
export type ConversationCrumb = {
  id: string
  kind: "chat" | "mission" | "run" | "background" | "agent"
  name: string
  link: string | null
}

export type ConversationPatch = {
  title?: string | null
  pinned?: boolean | null
  notes_off?: string[] | null
}

/** One line of the chat in the conversation it plays from: a message of the user's, the agent's text or a line of its quick voice (talker.py, never in the transcript), cut to watch.TALK_CHARS characters. */
export type CouchLine = {
  id: string
  by: "user" | "agent" | "quick"
  text: string
  /** when it landed in the conversation, or its quick voice said it */
  at: string
  /** the intercom message it came as: the send's intercom_id for a message of the user's */
  intercom_id: number | null
}

/** The agent's game as the couch shows it; `playing` false and the rest empty while it plays none of its own. */
export type CouchNow = {
  playing: boolean
  game: string | null
  role: string | null
  /** a co-op game: the user can play Port 1 (seat.py) */
  seat: boolean
  /** the console it is for, such as PS1 or GBA: which buttons Port 1 has */
  system: string | null
  /** its move: one per action it took */
  step: number | null
  /** seconds since its last move */
  since_s: number | null
  /** its last move */
  action: string | null
  /** its reason for its last move */
  reason: string | null
  /** what handed control back to it */
  wake: string | null
  /** the last plays, oldest first */
  events: string[]
  /** the game's signals, ' | ' between two */
  signals: string | null
  /** the game's numbers, ' | ' between two */
  ram: string | null
  /** the game has a picture (frame); else `digest` */
  has_frame: boolean
  /** the game as text, for a game with no picture */
  digest: string | null
  /** the move whose replay is kept */
  clip_step: number | null
  /** the conversation it plays from */
  conversation_id: string | null
  /** the chat there, oldest first: the last TALK_LINES of the last TALK_WINDOW (watch.py) */
  talk: CouchLine[]
}

/** The agent's last move, every second frame of it. */
export type CouchReplay = {
  /** the move it replays */
  step: number
  /** frames per second to play it at */
  fps: number
  /** JPEG frames, base64 */
  frames: string[]
}

/** Whether the agent plays a game of its own on the game helper now (the banner); the same as the event couch.state. */
export type CouchState = {
  playing: boolean
  game: string | null
  /** a co-op game: the user can play Port 1 (seat.py) */
  seat: boolean
  /** the conversation it plays from */
  conversation_id: string | null
}

export type CredentialIn = {
  kind: string
  secret: string
  label?: string
}

export type CredentialList = {
  credentials: CredentialRow[]
}

/** One way to log in. `works_at`: a passkey's host, where it works (None for one from before, until its next use). `removable`: another way to log in is left that works at an address the app answers at. */
export type CredentialRow = {
  id: string
  kind: "passkey" | "password" | "pin"
  label: string
  created_at: number
  last_used_at: number | null
  this_session: boolean
  works_at: string | null
  removable: boolean
}

export type Crumb = {
  name: string
  path: string
}

export type DefaultModes = {
  modes: ("chunked" | "full_file")[]
}

export type DefaultModesBody = {
  files: PickedFile[]
}

export type Deleted = {
  deleted: number
  id: number
}

/** A status as the page shows it (core/statuses.py). */
export type Display = {
  words: string
  tone: Tone
}

export type EditBody = {
  text: string
}

export type Existing = {
  name: string
  item: Item
  asked: ("chunked" | "full_file") | null
}

/** One State option of a list: the value a row's `filter` holds, the label the page shows and how many of the rows sent fall under it. */
export type FilterOption = {
  value: string
  label: string
  count: number
}

export type Finish = {
  ceremony: string
  credential: Record<string, unknown>
}

export type Folder = {
  path: string
  name: string
  items: number
  size: number
  updated_at: number
  added_at: number
  trashed_at: number | null
}

export type FolderPage = {
  folder: Folder
  breadcrumbs: Crumb[]
  folders: Folder[]
  items: Item[]
  next: string | null
}

export type FolderPatch = {
  name?: string | null
  folder?: string | null
  trashed?: boolean | null
}

export type GroupOut = {
  name: string
  addresses: string[]
  threads: number
  waiting: number
  items: ThreadOut[]
  more: number
}

export type ImageItemIn = {
  prompt: string
  source?: string | null
  preset?: string | null
  negative?: string | null
  width?: number | null
  height?: number | null
  seed?: number | null
  model?: string | null
  loras?: string[] | null
  mode?: string | null
}

export type ImagesIn = {
  kind: "images"
  items: ImageItemIn[]
  count?: number
}

export type ImpersonateBody = {
  start?: string
}

export type IncludeBody = {
  key: string
}

export type Item = {
  id: number
  path: string
  folder: string
  name: string
  title: string
  file_title: string
  user_title: string | null
  user_description: string | null
  ai_description: string | null
  ai: AI
  kind: string
  mode: "chunked" | "full_file"
  mime: string | null
  size: number
  pages: number | null
  n_segments: number
  n_chars: number
  n_words: number
  state: "pending" | "ready" | "failed"
  error: string | null
  sha256: string
  added_at: number
  updated_at: number
  author: "user" | "celine"
  trashed: boolean
}

export type ItemDetail = {
  id: number
  path: string
  folder: string
  name: string
  title: string
  file_title: string
  user_title: string | null
  user_description: string | null
  ai_description: string | null
  ai: AI
  kind: string
  mode: "chunked" | "full_file"
  mime: string | null
  size: number
  pages: number | null
  n_segments: number
  n_chars: number
  n_words: number
  state: "pending" | "ready" | "failed"
  error: string | null
  sha256: string
  added_at: number
  updated_at: number
  author: "user" | "celine"
  trashed: boolean
  backlinks: Backlink[]
}

export type ItemPatch = {
  title?: string | null
  description?: string | null
  mode?: ("chunked" | "full_file") | null
  name?: string | null
  folder?: string | null
  trashed?: boolean | null
}

export type ItemsPage = {
  items: Item[]
  next: string | null
}

/** Whether a key is kept: a provider's (settings/registry.key_state), the Civitai key the comfy helper keeps (comfyui/model_files.civitai_key). */
export type KeyState = "set" | "not set"

export type Keys = {
  p256dh: string
  auth: string
}

/** How long what an item made stays (life.py). */
export type Life = {
  state: MadeLife
  display: Display
  /** when it took this state: made or let go, kept, cleared */
  at: string
}

export type LinkBody = {
  refs: string[]
  name: string
}

/** A run in a list. */
export type ListedRun = {
  id: string
  schedule: string
  label: string
  /** the planned time (UTC) */
  slot: string
  /** the slot's time of day in the app's zone */
  at: string
  /** the calendar day that time is on, the day the page lists it under */
  day: string
  /** the night its dates and results come from */
  night: string
  state: RunState
  /** its state as the page shows it, the server's words and tone */
  display: Display
  /** why it waits or why it was skipped, '' when nothing holds it */
  reason: string
  /** the reason without the Waiting its state word says */
  reason_why: string
  conversation_id: string | null
  /** as the run gave it, never changed */
  result: string | null
  error: string | null
  /** the agent's corrections of its result, newest first, shown above it */
  amends: RunAmend[]
  created_at: string
  started_at: string | null
  finished_at: string | null
  started_by: "clock" | "user" | "agent"
  /** the run it runs again (Retry) */
  again_of: RunRef | null
  /** the run that runs it again */
  retried: RunRef | null
  /** an approval waits in it or in a sub-agent of it; its display is Waiting for you then */
  asked: boolean
}

export type LoginIn = {
  method: string
  secret: string
}

/** What an item made: its attachment. */
export type MadeFile = {
  id: string
  sha256: string
  filename: string
  media_type: string
  bytes: number
  width?: number | null
  height?: number | null
  /** a clip's seconds */
  duration?: number | null
  life?: Life | null
}

/** How long an image or track a batch made stays (attachments.life, comfyui/life.py): temporary until its days are up, kept until it is let go, or cleared. */
export type MadeLife = "temporary" | "kept" | "cleared"

export type MayType = {
  may_type: boolean
}

export type MessageIn = {
  to: string
  text?: string
  subject?: string | null
  reply_to?: number | null
  in?: string | null
  at?: string | null
  until?: string | null
}

/** Each given only to change it. `steps` (its plan's, a step's model changed) go to its plan (plans/store.py), not to it as a message. */
export type MissionEdit = {
  name?: string | null
  brief?: string | null
  report_to?: string | null
  time_limit?: string | null
  min_time?: string | null
  check_in?: string | null
  steps?: StepIn[] | null
}

/** The brief; with no name it has one from the brief; `model` its chat model (a ref), else the default. */
export type MissionIn = {
  name?: string | null
  model?: string | null
  brief?: string
  report_to?: string | null
  time_limit?: string | null
  min_time?: string | null
  check_in?: string | null
}

/** Where a mission stands (missions.status). */
export type MissionStatus = "active" | "needs_you" | "done" | "stopped"

/** A model file that came by request, or a request still on its way (model_files.py). */
export type ModelFile = {
  /** where it is under the models folder */
  path: string
  /** what a batch's loras or model takes */
  id: string
  kind: ("lora" | "model" | "checkpoint" | "vae" | "text_encoder" | "latent_upscaler" | "audio_encoder" | "model_patch" | "clip_vision") | null
  /** bytes */
  size: number | null
  /** when it came, or when it was asked for */
  at: string | null
  preset: string | null
  preset_label: string | null
  /** where it came from: huggingface.co, civitai.red */
  site: string | null
  /** the hub's title, or the Hugging Face repo */
  title: string | null
  /** its page */
  address: string | null
  request: string | null
  state: ModelFileState
  display: Display
  /** bytes downloaded, while it downloads */
  done: number | null
  removable: boolean
}

export type ModelFileList = {
  files: ModelFile[]
  /** bytes free on the models disk */
  free: number | null
}

/** Where a model file the agent asked for stands (model_requests.state, comfyui/model_files.py): its request waits for the user, was denied or not answered; the comfy helper downloads it, has it and waits for ComfyUI to list it, has it listed, or failed. */
export type ModelFileState = "asked" | "denied" | "unanswered" | "fetching" | "listing" | "ready" | "failed"

export type MusicIn = {
  kind: "music"
  items: MusicItemIn[]
  count?: number
}

export type MusicItemIn = {
  style: string
  lyrics?: string | null
  title?: string | null
  instrumental?: boolean
  duration?: number | null
  seed?: number | null
}

export type NewFolder = {
  path: string
}

export type NewMessage = {
  text?: string
  attachments?: string[]
}

export type NotebookChange = {
  path?: string | null
  protected?: boolean | null
}

export type NotebookPath = {
  path: string
}

export type NotebookTrash = {
  trash: TrashedNote[]
}

export type NotebookWrite = {
  content: string
}

export type On = {
  on: boolean
}

export type OnFailChoice = {
  value: "retry" | "skip"
  label: string
}

/** A run made, stopped or run again. */
export type OneRun = {
  run: Run
}

export type Override = {
  enabled: boolean
  client_seq?: number
}

export type PersonBody = {
  name?: string | null
  about?: string | null
  aliases?: string[] | null
}

export type PersonPatch = {
  name?: string | null
}

export type PickedFile = {
  name: string
  size: number
}

/** A slot still to come today: no run yet. */
export type PlannedRun = {
  schedule: string
  label: string
  /** UTC */
  slot: string
  /** its time of day */
  at: string
  display: Display
}

export type ReadIn = {
  ids: number[]
}

export type RegisterCredentialIn = {
  kind: string
  secret: string
  label?: string
  code: string
}

export type ReindexBody = {
  describe?: boolean
}

export type Reindexed = {
  ok: boolean
  item: Item
}

export type Rejected = {
  name: string
  reason: string
}

export type Removed = {
  removed: boolean
}

/** A sub-agent's report up: the intercom message's id and its text. */
export type Report = {
  id: number
  text: string
}

export type RoleOption = {
  name: string
  label: string
}

/** One run (runs.view). */
export type Run = {
  id: string
  schedule: string
  label: string
  /** the planned time (UTC) */
  slot: string
  /** the slot's time of day in the app's zone */
  at: string
  /** the calendar day that time is on, the day the page lists it under */
  day: string
  /** the night its dates and results come from */
  night: string
  state: RunState
  /** its state as the page shows it, the server's words and tone */
  display: Display
  /** why it waits or why it was skipped, '' when nothing holds it */
  reason: string
  /** the reason without the Waiting its state word says */
  reason_why: string
  conversation_id: string | null
  /** as the run gave it, never changed */
  result: string | null
  error: string | null
  /** the agent's corrections of its result, newest first, shown above it */
  amends: RunAmend[]
  created_at: string
  started_at: string | null
  finished_at: string | null
  started_by: "clock" | "user" | "agent"
  /** the run it runs again (Retry) */
  again_of: RunRef | null
  /** the run that runs it again */
  retried: RunRef | null
}

/** The agent's correction of a run's result (routines__amend), shown above it. */
export type RunAmend = {
  id: number
  text: string
  /** when it was written */
  at: string
  /** the conversation it was written from */
  conversation_id: string | null
}

export type RunBody = {
  text?: string
}

/** One of the days the page shows. */
export type RunDay = {
  day: string
  /** the newest try of one of its schedules that day failed */
  failed: boolean
}

/** GET /runs/{id}: the run, and what its schedule asks filled for its date (null for a deleted schedule). */
export type RunDetail = {
  run: Run
  prompt: string | null
  reviewer_prompt: string | null
  note: string | null
}

/** GET /runs. */
export type RunList = {
  /** oldest slot first */
  runs: ListedRun[]
  /** what is still to come today, when the day is today, else nothing */
  planned: PlannedRun[]
  /** the State options of the day's list */
  filters: FilterOption[]
  /** newest first */
  days: RunDay[]
  today: string
}

/** A run linked to this one: its id and its slot's time of day. */
export type RunRef = {
  id: string
  at: string
}

/** Where a routine's run stands (runs.state). */
export type RunState = "waiting" | "running" | "done" | "failed" | "skipped" | "stopped"

/** A schedule as saved, and whether the running app loaded it. */
export type SavedSchedule = {
  name: string
  /** as written, {{username}} and {{name}} kept: what the editor edits and PUTs back */
  label: string
  /** the label filled, what the page shows */
  title: string
  /** one sentence under its name in the onboarding, '' for none */
  summary: string
  cron: string
  /** "02:00" for a daily one, else null */
  time: string | null
  /** when it runs, in words ("Daily at 02:00", "Sundays at 07:00"), else the cron line */
  every: string
  prompt: string
  /** the schedules whose runs of the same day it runs after */
  after: string[]
  /** the reviewer prompt's file, '' for none */
  reviewer: string
  reviewer_prompt: string
  turns: number
  /** a notebook path with variables, '' for none */
  note: string
  role: string
  on: boolean
  /** it starts only while nobody uses the app */
  idle_only: boolean
  /** its dates are the calendar date of its slot, not the night's */
  daytime: boolean
  /** the most minutes a run may work, null for the Routine time limit */
  wall_minutes: number | null
  /** the most tool rounds of one turn of a run, null for Tool rounds per turn */
  tool_rounds: number | null
  /** When a run fails: retry runs a failed run again up to three times for the same day, skip ends it skipped */
  on_fail: "retry" | "skip"
  /** a note the run writes itself stays as it wrote it; its final answer is never added under it */
  note_as_written: boolean
  applied: boolean
}

/** One schedule as the Routines page shows and edits it. */
export type Schedule = {
  name: string
  /** as written, {{username}} and {{name}} kept: what the editor edits and PUTs back */
  label: string
  /** the label filled, what the page shows */
  title: string
  /** one sentence under its name in the onboarding, '' for none */
  summary: string
  cron: string
  /** "02:00" for a daily one, else null */
  time: string | null
  /** when it runs, in words ("Daily at 02:00", "Sundays at 07:00"), else the cron line */
  every: string
  prompt: string
  /** the schedules whose runs of the same day it runs after */
  after: string[]
  /** the reviewer prompt's file, '' for none */
  reviewer: string
  reviewer_prompt: string
  turns: number
  /** a notebook path with variables, '' for none */
  note: string
  role: string
  on: boolean
  /** it starts only while nobody uses the app */
  idle_only: boolean
  /** its dates are the calendar date of its slot, not the night's */
  daytime: boolean
  /** the most minutes a run may work, null for the Routine time limit */
  wall_minutes: number | null
  /** the most tool rounds of one turn of a run, null for Tool rounds per turn */
  tool_rounds: number | null
  /** When a run fails: retry runs a failed run again up to three times for the same day, skip ends it skipped */
  on_fail: "retry" | "skip"
  /** a note the run writes itself stays as it wrote it; its final answer is never added under it */
  note_as_written: boolean
}

/** A field's choices, the server's words. */
export type ScheduleChoices = {
  on_fail: OnFailChoice[]
}

/** A field's "?" text. */
export type ScheduleHelp = {
  on_fail: string
  idle_only: string
  wall_minutes: string
  tool_rounds: string
  note_as_written: string
}

/** GET /schedules. */
export type ScheduleList = {
  /** by time of day */
  schedules: Schedule[]
  /** the chat roles a schedule can run on */
  roles: RoleOption[]
  /** the words a prompt can hold */
  variables: string[]
  /** the day the page opens on */
  today: string
  choices: ScheduleChoices
  help: ScheduleHelp
}

export type Segment = {
  id: number
  ref: string
  seq: number
  kind: string
  page: number | null
  heading: string | null
  t_ms: number | null
  speaker: string | null
  text: string
}

export type Segments = {
  segments: Segment[]
  has_before: boolean
  has_after: boolean
}

/** A file an item starts from: the image an edit starts from (an attachment, or the agent's portrait, id portrait), the clip a sound preset makes the audio for, or the track a clip moves to. */
export type SourceFile = {
  id: string
  sha256: string
  filename: string
  media_type: string
}

export type Started = {
  conversation_id: string
  resumed: boolean
}

/** A step of its plan as the page sends it back (plans/store.py). */
export type StepIn = {
  title: string
  state?: string
  checkpoint?: string
  model?: string | null
}

/** Where a running item's node is: step `value` of `max`. */
export type Steps = {
  value: number
  max: number
}

/** A frame a clip's preset saved beside it: what its look shows. */
export type Still = {
  id: string
  sha256: string
  filename: string
  media_type: string
}

export type Stopped = {
  stopped: boolean
}

/** One sub-agent as the overview shows it (store.agents_of). */
export type SubAgent = {
  id: string
  /** the conversation that started it */
  parent: string
  name: string
  access: ("read" | "work") | null
  folder: string | null
  /** its model's label */
  model: string | null
  /** its agent CLI in the box */
  cli: string | null
  /** the device it runs on */
  device: string | null
  /** at work: queued, or something will still come of it */
  working: boolean
  state: AgentState
  display: Display
  /** why it failed, stopped or paused */
  reason: string | null
  /** the State option of the list it falls under */
  filter: AgentState
  /** the tool its live turn runs */
  step: string | null
  /** that step in words */
  step_words: string | null
  /** its latest report */
  report: Report | null
  /** its last words, before a report */
  last: string | null
  created_at: string
  updated_at: string
  /** where it lives, its root's home */
  home: "agent" | "missions" | "routines"
  /** the app path that opens it */
  link: string
}

/** A sub-agents list with the State options of its rows. */
export type SubAgentList = {
  agents: SubAgent[]
  filters: FilterOption[]
}

/** Everything under the top of a conversation's chain. */
export type SubAgentTree = {
  top: string
  /** where the top came from, a mission's run */
  origin: ConversationCrumb[]
  agents: TreeAgent[]
  missions: TreeMission[]
  /** what the top and everything under it took */
  total: Work
}

/** `enabled: false` pauses a running subscription; starting is POST .../start. */
export type SubPut = {
  enabled?: boolean | null
  settings?: Record<string, unknown> | null
  guild_name?: string | null
  icon?: string | null
}

/** A browser's PushSubscription as toJSON() gives it, and the notice kinds it takes. */
export type SubscriptionBody = {
  endpoint: string
  keys: Keys
  kinds: string[]
}

export type Target = {
  message_id: string
}

export type TargetSet = {
  set: Record<string, boolean>
}

export type TerminalMessage = {
  text?: string
  conversation_id?: string | null
  command_id?: string | null
}

export type TextBody = {
  text: string
}

export type ThreadOut = {
  thread: number
  name: string
  subject: string | null
  source: Record<string, unknown> | null
  count: number
  unread: number
  last: Record<string, unknown>
}

export type ThreadsIn = {
  threads: number[]
}

export type ThreadsPage = {
  groups: GroupOut[]
  next: string | null
}

export type TokenBody = {
  token: string
}

export type TokenIn = {
  name: string
}

/** The tone a status is shown in (the page's StateWord tones). */
export type Tone = "running" | "warn" | "error" | "success" | "muted"

export type Trash = {
  folders: Folder[]
  items: Item[]
}

/** A deleted note or folder in the trash (skills/notebook.py trashed), as its notebook__list_deleted shows it too. */
export type TrashedNote = {
  id: string
  path: string
  kind: "file" | "dir"
  at: string
  by: "agent" | "user"
}

/** One sub-agent in the tree under a top conversation (store.tree_of). */
export type TreeAgent = {
  id: string
  kind: "agent"
  parent: string
  /** 1: started by the top conversation */
  depth: number
  name: string
  state: AgentState
  display: Display
  /** why it failed, stopped or paused */
  reason: string | null
  step_words: string | null
  /** the newest model that answered, as its label */
  model: string | null
  prompt_tokens: number
  completion_tokens: number
  seconds: number
  link: string
}

/** A mission the top or one of its sub-agents started, in the same tree. */
export type TreeMission = {
  id: string
  kind: "mission"
  parent: string
  depth: number
  name: string
  state: MissionStatus
  display: Display
  /** its note while it waits for you or stopped */
  reason: string | null
  step_words: string | null
  model: string | null
  prompt_tokens: number
  completion_tokens: number
  seconds: number
  link: string
}

export type UploadIn = {
  kind: "images" | "music" | "video"
  label: string
  workflow: string
}

export type UploadResult = {
  items: Item[]
  existing: Existing[]
  rejected: Rejected[]
  task: string | null
}

export type ValuesIn = {
  values: Record<string, unknown>
}

export type VideoIn = {
  kind: "video"
  items: VideoItemIn[]
  count?: number
}

export type VideoItemIn = {
  prompt: string
  source?: string | null
  preset?: string | null
  negative?: string | null
  seconds?: number | null
  width?: number | null
  height?: number | null
  seed?: number | null
}

/** What turns took: tokens in and out as the servers counted them, and run time. */
export type Work = {
  prompt_tokens: number
  completion_tokens: number
  seconds: number
}

export type WorkflowIn = {
  workflow: string
}

export type Written = {
  path: string
  text: string
  item: Item | null
}

export type celine__browser__api__Control = {
  action: string
  tab?: string | null
}

export type celine__terminals__api__Control = {
  action: string
}
