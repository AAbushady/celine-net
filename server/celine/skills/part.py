"""The skills as the start-up sees them (core/parts.py): the agent's mood is appraised
after a turn, and while Recall by meaning is on, the notebook's sections are embedded in
the background (skills/note_vectors.py)."""
from __future__ import annotations

from ..core.parts import Part, Run
from ..core.services import Services
from . import mind, note_vectors


def _runs(services: Services) -> dict[str, Run]:
    return {note_vectors.FEATURE: Run(lambda: note_vectors.run(services.cfg, services.store))}


part = Part(name="skills", wire=mind.start, runs=_runs)
