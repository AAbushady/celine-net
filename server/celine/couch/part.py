"""The couch as the start-up sees it (core/parts.py): the routes and the user's seat at a
co-op game, and while Playing is on the look at the game helper that tells the pages
whether the agent plays, its quick voice and the seat's word to the agent when the user
left."""
from __future__ import annotations

from ..core.parts import Part, Run
from ..core.services import Services
from . import api, seat, watch
from .talker import Talker


def _wire(services: Services) -> None:
    services.seat = seat.Seat(services.cfg)


def _runs(services: Services) -> dict[str, Run]:
    banner = watch.Banner(services.cfg, services.store)
    return {"couch": Run(banner.run, features=("play",), on_stop=banner.off),
            "couch_talker": Run(Talker(services, banner).run, features=("play",)),
            "couch_seat": Run(services.seat.run, features=("play",), on_stop=services.seat.off)}


part = Part(name="couch", routes=(api.router, seat.ws_router), wire=_wire, runs=_runs)
