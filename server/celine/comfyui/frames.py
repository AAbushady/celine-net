"""A clip's frames, sampled at even times by ffmpeg (in the app's image), so the agent sees
how a clip it made moves: `sample` gives each frame's index, its time and a JPEG of it, the
longer side at most EDGE pixels. Nothing here is stored; video_generator__look keeps what it
shows with its call. `lasts` reads how long a track or a clip lasts, `stream` how many
frames a clip has, their rate and its size."""
from __future__ import annotations

import json
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path

import anyio

EDGE = 768                  # px of a sampled frame's longer side, at most
MOST = 24                   # frames one look samples of all its clips together
SECONDS = 60.0              # one ffprobe or ffmpeg run, at most


class FramesError(Exception):
    """The sentence why a clip's frames could not be sampled."""


@dataclass(frozen=True)
class Frame:
    index: int              # its frame number, from 0
    seconds: float          # its time in the clip
    jpeg: bytes


@dataclass(frozen=True)
class Stream:
    """A clip's picture as ffprobe reads it."""
    frames: int
    fps: float
    width: int
    height: int


def picks(total: int, n: int) -> list[int]:
    """`n` frame numbers spread evenly from the first to the last of `total`, each once."""
    if total <= 0 or n <= 0:
        return []
    if n == 1 or total == 1:
        return [0]
    return sorted({round(k * (total - 1) / (n - 1)) for k in range(n)})


async def _run(*cmd: str) -> bytes:
    if shutil.which(cmd[0]) is None:
        raise FramesError(f"{cmd[0]} is not in the app's image.")
    try:
        with anyio.fail_after(SECONDS):
            done = await anyio.run_process(list(cmd), check=False)
    except TimeoutError:
        raise FramesError(f"{cmd[0]} did not finish within {SECONDS:.0f} s.") from None
    if done.returncode != 0:
        last = (done.stderr or b"").decode(errors="replace").strip().splitlines()
        raise FramesError(f"{cmd[0]} failed: {last[-1] if last else done.returncode}")
    return done.stdout


async def lasts(data: bytes, ext: str) -> float:
    """How many seconds the track or clip `data`, a file of type `ext` ("mp3"), lasts."""
    with tempfile.TemporaryDirectory(prefix="celine-frames-") as tmp:
        f = Path(tmp) / f"file.{ext}"
        f.write_bytes(data)
        out = await _run("ffprobe", "-v", "error", "-show_entries", "format=duration",
                         "-of", "default=noprint_wrappers=1:nokey=1", str(f))
    try:
        return float(out.decode().strip())
    except ValueError:
        raise FramesError("ffprobe found no length in the file.") from None


async def audio_streams(data: bytes) -> int:
    """How many audio streams the clip `data`, an MP4, has."""
    with tempfile.TemporaryDirectory(prefix="celine-frames-") as tmp:
        clip = Path(tmp) / "clip.mp4"
        clip.write_bytes(data)
        probe = json.loads(await _run("ffprobe", "-v", "error", "-select_streams", "a",
                                      "-show_entries", "stream=index", "-of", "json", str(clip)))
        return len(probe.get("streams") or [])


async def _probe(clip: Path) -> Stream:
    """The first video stream of the file `clip`: its frames counted, their rate, its size."""
    probe = json.loads(await _run(
        "ffprobe", "-v", "error", "-select_streams", "v:0", "-count_packets", "-show_entries",
        "stream=nb_read_packets,avg_frame_rate,width,height", "-of", "json", str(clip)))
    try:
        s = probe["streams"][0]
        num, _, den = str(s["avg_frame_rate"]).partition("/")
        return Stream(int(s["nb_read_packets"]), float(num) / float(den or 1),
                      int(s["width"]), int(s["height"]))
    except (KeyError, IndexError, ValueError, ZeroDivisionError):
        raise FramesError("ffprobe found no video stream in the clip.") from None


async def stream(data: bytes, ext: str) -> Stream:
    """The picture of the clip `data`, a file of type `ext` ("mp4"): its frames, their rate
    and its size."""
    with tempfile.TemporaryDirectory(prefix="celine-frames-") as tmp:
        clip = Path(tmp) / f"clip.{ext}"
        clip.write_bytes(data)
        got = await _probe(clip)
    if got.frames <= 0 or got.fps <= 0:
        raise FramesError("ffprobe found no frames in the clip.")
    return got


async def sample(data: bytes, n: int) -> tuple[int, list[Frame]]:
    """(how many frames the clip `data`, an MP4, has; `n` of them, spread evenly from its
    first to its last)."""
    with tempfile.TemporaryDirectory(prefix="celine-frames-") as tmp:
        clip = Path(tmp) / "clip.mp4"
        clip.write_bytes(data)
        got = await _probe(clip)
        total, fps = got.frames, got.fps
        chosen = picks(total, n)
        select = "+".join(f"eq(n\\,{i})" for i in chosen)
        await _run("ffmpeg", "-v", "error", "-i", str(clip), "-vf",
                   f"select='{select}',scale={EDGE}:{EDGE}:force_original_aspect_ratio=decrease",
                   "-fps_mode", "vfr", "-q:v", "3", str(Path(tmp) / "f%03d.jpg"))
        files = sorted(Path(tmp).glob("f*.jpg"))
        if len(files) != len(chosen):
            raise FramesError(f"ffmpeg gave {len(files)} of the {len(chosen)} frames asked for.")
        return total, [Frame(i, round(i / fps, 2) if fps > 0 else 0.0, f.read_bytes())
                       for i, f in zip(chosen, files)]
