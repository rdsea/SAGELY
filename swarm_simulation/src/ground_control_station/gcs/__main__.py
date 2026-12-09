"""python -m gcs: the link to gcs_router, the registry, then both doors."""

import asyncio
import contextlib
import logging
import signal
import sqlite3
import sys
from typing import Iterator, List, Optional

import uvicorn

from .api import make_app
from .config import Settings
from .discovery import Clusters
from .door import make_door
from .etcd import Joins, load_plan
from .fleet import Fleet
from .link import Link
from .onboard import Onboarding, load_groups, load_slots
from .opa import OpaData
from .register import OnboardSettings, Registrations, load_onboard_seed
from .registry import Registry
from .spire import Identity, SpireServer

log = logging.getLogger("gcs")


class _Server(uvicorn.Server):
    """A uvicorn server that leaves the signals to serve(): two servers share
    one process, and both must stop."""

    @contextlib.contextmanager
    def capture_signals(self) -> Iterator[None]:
        yield


def main() -> int:
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s"
    )
    try:
        settings = Settings.from_env()
        fleet = Fleet.load(settings.drones, link_timeout=settings.link_timeout)
        registry = Registry(
            fleet,
            settings.db,
            lost_after=settings.lost_after,
            leader_timeout=settings.leader_timeout,
        )
        onboarding = Onboarding(
            fleet,
            registry,
            load_slots(settings.slots) if settings.slots else {},
            load_groups(settings.groups) if settings.groups else {},
        )
        joins = (
            Joins(load_plan(settings.etcd), fleet, registry, onboarding.slots)
            if settings.etcd
            else None
        )
        identity = (
            Identity(
                SpireServer(settings.spire, settings.spire_bin),
                fleet,
                registry,
                onboarding.slots,
                settings.spire_sds,
            )
            if settings.spire
            else None
        )
        seed = load_onboard_seed(settings.onboard) if settings.onboard else None
    except (OSError, ValueError, sqlite3.Error) as e:
        print(f"gcs: {e}", file=sys.stderr)
        return 2
    try:
        asyncio.run(serve(settings, fleet, registry, onboarding, joins, identity, seed))
    finally:
        registry.close()
    return 0


async def serve(
    settings: Settings,
    fleet: Fleet,
    registry: Registry,
    onboarding: Optional[Onboarding] = None,
    joins: Optional[Joins] = None,
    identity: Optional[Identity] = None,
    seed: Optional[OnboardSettings] = None,
) -> None:
    link = Link(settings.router, settings.sysid, fleet.update)
    clusters = Clusters(settings.clusters)
    await link.open()
    tasks = [asyncio.create_task(registry.run()), asyncio.create_task(clusters.run())]
    opa = None
    registrations = None
    if onboarding is not None and settings.opa:
        opa = OpaData(settings.opa, fleet)
        onboarding.changed = opa.changed
        # J4: with SPIRE, a spare asks to join itself, and opa decides.
        if identity is not None:
            registrations = Registrations(
                fleet,
                registry,
                onboarding,
                opa,
                seed,
                joins,
                identity,
                settings.arp,
                settings.active_timeout,
            )
        tasks.append(asyncio.create_task(opa.run()))
    if registrations is not None:
        tasks.append(asyncio.create_task(registrations.run()))
    if joins is not None:
        tasks.append(asyncio.create_task(joins.run()))
    if identity is not None:
        tasks.append(asyncio.create_task(identity.run()))
    servers: List[uvicorn.Server] = [
        _Server(
            uvicorn.Config(
                make_app(
                    fleet,
                    link,
                    registry,
                    clusters,
                    settings,
                    onboarding,
                    opa,
                    joins,
                    identity,
                    registrations,
                ),
                host=settings.operator[0],
                port=settings.operator[1],
            )
        ),
        _Server(
            uvicorn.Config(
                make_door(registry, clusters, joins, registrations),
                host=settings.door[0],
                port=settings.door[1],
            )
        ),
    ]

    def stop() -> None:
        for server in servers:
            server.should_exit = True

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop)
    log.info(
        "%d drones, %d slots, %d spares that join etcd; SPIRE %s; requests to "
        "join %s; MAVLink to gcs_router at %s:%d as sysid %d; operator door "
        "%s:%d; drone door %s:%d",
        len(fleet.all()),
        len(onboarding.slots) if onboarding else 0,
        len(joins.plan.spares) if joins else 0,
        f"at {settings.spire}" if identity else "off",
        "on" if registrations else "off",
        *settings.router,
        settings.sysid,
        *settings.operator,
        *settings.door,
    )
    try:
        await asyncio.gather(*(server.serve() for server in servers))
    finally:
        for task in tasks:
            task.cancel()
        link.close()


if __name__ == "__main__":
    sys.exit(main())
