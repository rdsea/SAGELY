"""The operator door (ground services plan, 5.1): drone state, groups, events
and commands.

Only the operator reaches it. In the ground project it listens on the ground's
ground_net address, which the ground PC publishes on its own 127.0.0.1:8000.
Drones reach only the radio address, where it does not listen.
"""

import asyncio
from typing import Any, Dict, List, Literal, Optional

from fastapi import FastAPI, HTTPException, Path, Query
from pydantic import BaseModel, ConfigDict, Field

from . import __doc__ as about
from . import __version__
from .commands import run
from .config import Settings
from .discovery import Clusters
from .etcd import Joins
from .fleet import Drone, Fleet
from .link import Link
from .onboard import NAME, GroupSettings, Onboarding, Refused
from .opa import OpaData
from .register import ACTIVE, OnboardSettings, Registrations
from .registry import MOVE, TASK, Registry
from .spire import Identity, NotPlanned, SpireError


class Command(BaseModel):
    model_config = ConfigDict(extra="forbid")

    do: Literal["arm", "disarm", "takeoff", "land", "rtl", "hold"]
    alt: float = Field(
        10.0, gt=0, le=120, description="takeoff only: metres above home"
    )


class Move(BaseModel):
    model_config = ConfigDict(extra="forbid")

    group: str = Field(pattern=NAME, description="the group that the drone joins")


class TaskParameters(BaseModel):
    model_config = ConfigDict(extra="forbid")

    counter_increment: int = Field(
        ge=0, le=1000, description="what the leader adds to the counter, every 5 s"
    )


class Admit(BaseModel):
    model_config = ConfigDict(extra="forbid")

    group: Optional[str] = Field(
        None, pattern=NAME, description="another group than the slot's"
    )


def make_app(
    fleet: Fleet,
    link: Link,
    registry: Registry,
    clusters: Clusters,
    settings: Settings,
    onboarding: Optional[Onboarding] = None,
    opa: Optional[OpaData] = None,
    joins: Optional[Joins] = None,
    identity: Optional[Identity] = None,
    registrations: Optional[Registrations] = None,
) -> FastAPI:
    app = FastAPI(
        title="SAGELY GCS",
        version=__version__,
        description=(about or "").strip(),
    )
    if onboarding is None:  # no spares, and no group settings yet
        onboarding = Onboarding(fleet, registry, {}, {})

    def drone_or_404(name: str) -> Drone:
        drone = fleet.get(name)
        if drone is None:
            raise HTTPException(404, f"no drone {name}")
        return drone

    def view(drone: Drone) -> Dict[str, Any]:
        return {**fleet.view(drone), **registry.drone_view(drone)}

    def not_active(drone: Drone) -> Optional[str]:
        """Why the drone takes no commands (J4); None if it takes them."""
        if drone.stage == ACTIVE:
            return None
        return (
            f"{drone.name} is {drone.stage}, not active yet: GET /onboarding says "
            "what the gcs waits for"
        )

    def group_names() -> List[str]:
        """The groups with drones or a leader, and the ones you defined."""
        return sorted(set(registry.group_names()) | set(onboarding.groups()))

    def group_view(group: str) -> Dict[str, Any]:
        defined = onboarding.settings(group)
        return {
            **registry.group_view(group),
            "settings": None if defined is None else defined.model_dump(),
        }

    @app.get("/health")
    async def health() -> Dict[str, Any]:
        """The link to gcs_router, vehicles that are not in the drone list,
        the clusters (discovery), and the writes of opa's data."""
        return {
            "messages": link.messages,
            "connected": sum(fleet.connected(d) for d in fleet.all()),
            "drones": len(fleet.all()),
            "unknown_sysids": sorted(fleet.unknown),
            "clusters": clusters.view(),
            "opa": None if opa is None else opa.view(),
        }

    @app.get("/drones")
    async def drones() -> List[Dict[str, Any]]:
        """Every drone: its state from MAVLink, and from the registry."""
        return [view(d) for d in fleet.all()]

    @app.get("/drones/{name}")
    async def drone(name: str) -> Dict[str, Any]:
        return view(drone_or_404(name))

    @app.post("/drones/{name}/commands")
    async def command_drone(name: str, command: Command) -> Dict[str, Any]:
        """One command to one drone. Returns {name: {"result": ...}}. A drone
        that asked to join takes commands once it is active (J4): 409 before."""
        target = drone_or_404(name)
        why = not_active(target)
        if why is not None:
            raise HTTPException(409, why)
        return {
            target.name: await run(
                link, fleet, target, command.do, command.alt, settings
            )
        }

    @app.post("/groups/{group}/commands")
    async def command_group(group: str, command: Command) -> Dict[str, Any]:
        """One command to every drone of a group at once: one result per drone.
        A drone that is not active yet gets none (J4)."""
        members = fleet.group(group)
        if not members:
            raise HTTPException(404, f"no group {group}")
        ready = [d for d in members if not_active(d) is None]
        results = await asyncio.gather(
            *(run(link, fleet, d, command.do, command.alt, settings) for d in ready)
        )
        answer: Dict[str, Any] = {d.name: r for d, r in zip(ready, results)}
        for drone in members:
            if drone not in ready:
                answer[drone.name] = {
                    "result": "not_active",
                    "reason": not_active(drone),
                }
        return answer

    @app.get("/groups")
    async def groups() -> List[Dict[str, Any]]:
        """Every group: its leader, its counter, its drones, and its settings."""
        return [group_view(g) for g in group_names()]

    @app.get("/groups/{group}")
    async def group(group: str) -> Dict[str, Any]:
        if group not in group_names():
            raise HTTPException(404, f"no group {group}")
        return group_view(group)

    @app.put("/groups/{group}/settings")
    async def group_settings(
        body: GroupSettings, group: str = Path(pattern=NAME)
    ) -> Dict[str, Any]:
        """Define a group, or change its settings: how many drones it may
        hold, which models it takes, and who accepts a drone that asks to join:
        you (operator, the default) or the policy alone (J4)."""
        onboarding.set_settings(group, body)
        return group_view(group)

    @app.get("/slots")
    async def slots() -> List[Dict[str, Any]]:
        """The spares that generate prepared, and whether each has joined."""
        return onboarding.slots_view()

    @app.post("/slots/{name}/admit")
    async def admit(name: str, body: Optional[Admit] = None) -> Dict[str, Any]:
        """Admit a spare into its slot's group, or into another group. The gcs
        checks the group's room and models, and that no drone has the slot's
        MAVLink ID or address. Then the spare's MAVLink counts, and opa lets
        it call the door and the clusters. Refused: 409, with the reasons."""
        if name not in onboarding.slots:
            raise HTTPException(404, f"no slot {name}")
        if registrations is not None and onboarding.slots[name].asks:
            raise HTTPException(
                409,
                {
                    "refused": [
                        f"{name} asks to join itself (J4): accept it with "
                        f"POST /onboarding/{name}/accept, before or after it asks"
                    ]
                },
            )
        try:
            drone = onboarding.admit(name, body.group if body else None)
        except Refused as e:
            raise HTTPException(409, {"refused": e.reasons}) from None
        return view(drone)

    @app.delete("/drones/{name}")
    async def remove(name: str) -> Dict[str, Any]:
        """A spare that joined leaves: out of the fleet, its group and opa's
        data. Its slot is free again. A spare in etcd (J2) leaves etcd too: a
        member removes it, so stop its containers after this. With SPIRE
        (J3), its agent is evicted: it needs a new token to join again. A
        drone that asked to join (J4) must ask again."""
        drone_or_404(name)
        try:
            drone = onboarding.remove(name)
        except Refused as e:
            raise HTTPException(409, {"refused": e.reasons}) from None
        if registrations is not None:
            registrations.left(name)
        if joins is not None:
            joins.leave(name)
        answer: Dict[str, Any] = {"left": drone.name, "group": drone.group}
        if identity is not None:
            answer["spire_agent"] = await identity.leave(name)
        return answer

    @app.post("/spire/tokens/{name}")
    async def spire_token(
        name: str,
        ttl: int = Query(3600, ge=60, le=86400, description="seconds it is valid"),
    ) -> Dict[str, Any]:
        """A join token for a drone or a slot of the plan (J3), and the trust
        bundle. Copy both to the drone's folder (spire/token and
        spire/bundle.pem) before you start it: its SPIRE agent attests with
        the token, once. A new token evicts the drone's earlier agent."""
        if identity is None:
            raise HTTPException(404, "the gcs runs without SPIRE (GCS_SPIRE)")
        try:
            return await identity.token(name, ttl)
        except NotPlanned as e:
            raise HTTPException(404, str(e)) from None
        except SpireError as e:
            raise HTTPException(502, f"the SPIRE server: {e}") from None

    @app.get("/spire")
    async def spire() -> Dict[str, Any]:
        """The uplink's certificate (when it was minted, or why not), and
        the tokens that the gcs made, with their ages."""
        if identity is None:
            raise HTTPException(404, "the gcs runs without SPIRE (GCS_SPIRE)")
        return identity.view()

    def need_registrations() -> Registrations:
        if registrations is None:
            raise HTTPException(
                404, "the gcs takes no requests to join: it runs without SPIRE"
            )
        return registrations

    @app.get("/onboarding")
    async def onboarding_view() -> Dict[str, Any]:
        """Your lists, each group's accept, and each drone that asked to join
        (J4): pending (it waits for you), approved, accepted, active, refused
        or failed, with the reasons; and what an accepted drone waits for."""
        return need_registrations().view()

    @app.put("/onboarding/settings")
    async def onboarding_settings(body: OnboardSettings) -> Dict[str, Any]:
        """Your lists: the addresses that a drone may ask from, the MACs that
        the ground may see for them, and the name pattern."""
        asks = need_registrations()
        asks.set_settings(body)
        return asks.settings().model_dump()

    @app.post("/onboarding/groups/{group}/accept")
    async def onboarding_group(group: str = Path(pattern=NAME)) -> Dict[str, Any]:
        """The group's drones need you no more: its accept becomes policy,
        and its waiting drones are accepted now, if they pass."""
        try:
            return await need_registrations().accept_group(group)
        except KeyError:
            raise HTTPException(
                404, f"no group {group}: define it first (PUT /groups/{group}/settings)"
            ) from None

    @app.post("/onboarding/{name}/accept")
    async def onboarding_accept(name: str) -> Dict[str, Any]:
        """Accept a drone that waits; or one that has not asked yet, so that
        it joins when it asks, if it passes your conditions. 409 with the
        reasons when the policy refuses it."""
        try:
            return await need_registrations().accept(name)
        except KeyError:
            raise HTTPException(404, f"no drone {name} that asks to join") from None
        except Refused as e:
            raise HTTPException(409, {"refused": e.reasons}) from None

    @app.post("/onboarding/{name}/refuse")
    async def onboarding_refuse(name: str) -> Dict[str, Any]:
        """Refuse a drone, before or after it asks. It stays refused until you
        accept it, or forget it."""
        try:
            return await need_registrations().refuse(name)
        except KeyError:
            raise HTTPException(404, f"no drone {name} that asks to join") from None
        except Refused as e:
            raise HTTPException(409, {"refused": e.reasons}) from None

    @app.delete("/onboarding/{name}")
    async def onboarding_forget(name: str) -> Dict[str, Any]:
        """Forget a drone's request: it may ask again, and the policy decides
        again. Not for a drone that joined: DELETE /drones/<name>."""
        try:
            need_registrations().forget(name)
        except KeyError:
            raise HTTPException(404, f"no request from {name}") from None
        except Refused as e:
            raise HTTPException(409, {"refused": e.reasons}) from None
        return {"forgotten": name}

    @app.get("/etcd")
    async def etcd() -> Dict[str, Any]:
        """etcd's first members, the spares that may join, and each join:
        its state, the member that runs its command, and why it waits."""
        if joins is None:
            raise HTTPException(404, "the gcs has no etcd plan (GCS_ETCD)")
        return joins.view()

    @app.post("/drones/{name}/group", status_code=202)
    async def move(name: str, body: Move) -> Dict[str, Any]:
        """Move a drone to another group. Its client gets the command within
        3 s, leaves its group's election, and joins the other group's."""
        drone = drone_or_404(name)
        if body.group == drone.group:
            raise HTTPException(409, f"{name} is in group {body.group} already")
        data = {"new_group_id": body.group}
        registry.add_command(MOVE, data, drone=name)
        return {"queued": MOVE, "for": name, "command": data}

    @app.post("/groups/{group}/task-parameters", status_code=202)
    async def task_parameters(group: str, body: TaskParameters) -> Dict[str, Any]:
        """Set the group's task parameters. Every member reads them, so a new
        leader goes on with them; they stay until you set others."""
        if group not in group_names():
            raise HTTPException(404, f"no group {group}")
        data = body.model_dump()
        registry.add_command(TASK, data, group=group)
        return {"queued": TASK, "for": f"every member of {group}", "command": data}

    @app.get("/events")
    async def events(
        after: int = Query(0, ge=0, description="the last event id you have"),
        limit: int = Query(100, ge=1, le=1000),
    ) -> List[Dict[str, Any]]:
        """What happened, oldest first: joined, lost, back, leader, leader_lost,
        leader_back, group, gcs_started; since J1 also admitted, refused,
        left and group_settings; since J2 etcd, with the join's state; since
        J3 spire_token and spire_evicted; since J4 asks, approved, accepted,
        ready, active, failed, forgotten and onboard_settings. The cloud gets
        them in W10."""
        return registry.events(after, limit)

    return app
