"""A video preset follows a motion clip through {{motion}} (comfyui/presets.py), and {{clip}}
is a sound preset's alone. A preset of the user's own in settings/video_presets (beside
celine.db) whose task is sound and that takes a picture too could never run, since a sound
keeps its clip's picture: its clip becomes its motion, and its task video. A file that does
not parse, or that has another shape, stays as it is; run again, it writes nothing."""
from __future__ import annotations

import tomllib
from pathlib import Path


def up(conn, db_path) -> None:
    from celine.settings.files import write_toml
    folder = Path(db_path).parent / "settings" / "video_presets"
    if not folder.is_dir():
        return
    for path in sorted(folder.glob("*.toml")):
        try:
            data = tomllib.loads(path.read_text(encoding="utf-8"))
        except (tomllib.TOMLDecodeError, OSError, UnicodeDecodeError):
            continue
        params = data.get("parameters")
        if data.get("task") != "sound" or not isinstance(params, dict) \
                or "clip" not in params or "image" not in params or "motion" in params:
            continue
        moved = {("motion" if k == "clip" else k): v for k, v in params.items()}
        write_toml(path, {**data, "task": "video", "parameters": moved})
