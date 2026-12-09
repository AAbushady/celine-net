"""The couch as the start-up sees it (core/parts.py): the routes, and the look at the game
helper that tells the pages whether the agent plays, while Playing is on."""
from __future__ import annotations

from ..core.parts import Part, Run
from ..core.services import Services
from . import api, watch


def _runs(services: Services) -> dict[str, Run]:
    banner = watch.Banner(services.cfg, services.store)
    return {"couch": Run(banner.run, features=("play",), on_stop=banner.off)}


part = Part(name="couch", routes=(api.router,), runs=_runs)
