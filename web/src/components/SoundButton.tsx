/* Sound on or off, for a live sound (lib/sound.ts): Mute while it plays, Unmute while it does
   not, by your choice or the browser's. */
import { Volume2, VolumeX } from 'lucide-react'
import { IconButton } from '../ui'

export function SoundButton({ on, onChange }: {
  /** it plays now */
  on: boolean
  /** called in the tap, so a browser lets the sound start */
  onChange: (on: boolean) => void
}) {
  return <IconButton icon={on ? Volume2 : VolumeX} label={on ? 'Mute' : 'Unmute'} onClick={() => onChange(!on)} />
}
