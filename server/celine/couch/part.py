"""The couch as the start-up sees it (core/parts.py): the routes, the look at the game
helper that tells the pages whether the agent plays, and its quick voice, while Playing is
on."""
from __future__ import annotations

from ..core.parts import Part, Run
from ..core.services import Services
from . import api, watch
from .talker import Talker


def _runs(services: Services) -> dict[str, Run]:
    banner = watch.Banner(services.cfg, services.store)
    return {"couch": Run(banner.run, features=("play",), on_stop=banner.off),
            "couch_talker": Run(Talker(services, banner).run, features=("play",))}


part = Part(name="couch", routes=(api.router,), runs=_runs)
