"""The drone door (step W5; services design, 3.2 and 6): the client's paths,
behind the uplink's Envoy and opa.

Drones call 10.43.255.1:1342. There, Envoy asks opa, and opa matches the drone
name in the call's header to the caller's address. Then Envoy passes the call
here, on the ground's own loopback (127.0.0.1:1343), where no drone reaches.
So the door takes the caller's name from the header that the client sends:
"Authorization: Basic <drone>:<group>" (member.py: Door).

The paths, bodies and answers are the ones of the edge's service_discovery and
context_management, so one client works with both (registry: ground or edge).
A drone may act only in its own name: it names only itself as a leader, and it
reads and deletes only its own commands.

Step J2 adds etcd's joins (etcd.py): a spare asks to join (POST and GET
/etcd/join), and a member's client posts what it did with an etcd command
(POST /command-result/<member>).

Step J4 adds the spares' requests (register.py): a spare asks to join the
fleet (POST /register) before its PX4 starts, and reads the answer (GET
/register). It is not in the fleet yet, so these two paths take its name from
the header without the fleet's check: with SPIRE, door.rego has matched it to
the SVID. The gcs also reads what Envoy adds: the SVID's SPIFFE ID
(x-forwarded-client-cert) and the caller's address (x-forwarded-for).
"""

from typing import Any, Dict, Optional

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from .discovery import Clusters
from .etcd import Joins, NotJoining
from .register import (
    RegisterRequest,
    Registrations,
    Seen,
    arp_mac,
    client_uri,
    last_forwarded,
)
from .registry import ETCD, KINDS, NotLeader, Registry


class LeaderMessage(BaseModel):
    leader_id: str
    group_id: str


class CounterMessage(LeaderMessage):
    counter: int


class CommandResult(BaseModel):
    """What a member's client did with an etcd command (member.py)."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(max_length=200)
    ok: bool
    retry: bool = False  # etcd refuses for now: the client tries again
    result: Optional[Dict[str, Any]] = None
    error: Optional[str] = Field(None, max_length=2000)


def make_door(
    registry: Registry,
    clusters: Clusters,
    joins: Optional[Joins] = None,
    registrations: Optional[Registrations] = None,
) -> FastAPI:
    # No /docs: the drones need none, and opa lets only the paths below through.
    app = FastAPI(
        title="SAGELY GCS: drone door", docs_url=None, redoc_url=None, openapi_url=None
    )

    async def said_name(authorization: str = Header("")) -> str:
        kind, _, credentials = authorization.partition(" ")
        name, sep, _group = credentials.partition(":")
        if kind != "Basic" or not sep or not name:
            raise HTTPException(401, "send Authorization: Basic <drone>:<group>")
        return name

    async def caller(name: str = Depends(said_name)) -> str:
        if registry.fleet.get(name) is None:
            raise HTTPException(403, f"no drone {name}")
        registry.heard(name)
        return name

    async def said_group(authorization: str = Header("")) -> Optional[str]:
        """The group in the call's header: where the client says its drone
        is. Right after a move it is ahead of the registry's record (W6)."""
        credentials = authorization.partition(" ")[2]
        return credentials.partition(":")[2] or None

    def as_itself(name: str, other: str) -> None:
        if other != name:
            raise HTTPException(403, f"{name} cannot act for {other}")

    @app.post("/notify-leader")
    async def notify_leader(
        message: LeaderMessage, name: str = Depends(caller)
    ) -> Dict[str, Any]:
        as_itself(name, message.leader_id)
        registry.notify_leader(name, message.group_id)
        return {"message": "Leader updated successfully"}

    @app.post("/heartbeat")
    async def heartbeat(
        message: LeaderMessage, name: str = Depends(caller)
    ) -> Dict[str, Any]:
        leads = registry.heartbeat(name, message.group_id, message.leader_id)
        return {
            "message": "Heartbeat received"
            if leads
            else "Heartbeat received; not the leader",
            "leader_id": registry.leader(message.group_id),
        }

    @app.post("/update-counter")
    async def update_counter(
        message: CounterMessage, name: str = Depends(caller)
    ) -> Dict[str, Any]:
        as_itself(name, message.leader_id)
        try:
            registry.update_counter(name, message.group_id, message.counter)
        except NotLeader as e:
            raise HTTPException(400, str(e)) from None
        return {"message": "Counter updated"}

    @app.get("/get-counter")
    async def get_counter(group_id: str, name: str = Depends(caller)) -> Dict[str, Any]:
        return {"counter": registry.counter(group_id)}

    @app.get("/get-leader")
    async def get_leader(group_id: str, name: str = Depends(caller)) -> Dict[str, Any]:
        return {"leader_id": registry.leader(group_id)}

    def own_kind(name: str, node: str, kind: str, kinds=KINDS) -> None:
        as_itself(name, node)
        if kind not in kinds:
            raise HTTPException(404, f"no command kind {kind}")

    @app.get("/get-command/{node}/{kind}")
    async def get_command(
        node: str,
        kind: str,
        name: str = Depends(caller),
        group: Optional[str] = Depends(said_group),
    ) -> Dict[str, Any]:
        # etcd commands are read here, and go once the client posts their
        # result: no DELETE.
        own_kind(name, node, kind, KINDS + (ETCD,))
        return {"command": registry.commands(name, kind, group)}

    @app.delete("/get-command/{node}/{kind}")
    async def delete_command(
        node: str,
        kind: str,
        name: str = Depends(caller),
        group: Optional[str] = Depends(said_group),
    ) -> Dict[str, Any]:
        own_kind(name, node, kind)
        if not registry.delete_commands(name, kind, group):
            raise HTTPException(404, "Command not found")
        return {"message": f"Command {kind} deleted"}

    @app.get("/services")
    async def services(name: str = Depends(caller)) -> Dict[str, Any]:
        """Discovery: the clusters, their URLs through the uplink, and whether
        they answer."""
        return {"clusters": clusters.view()}

    def need_joins() -> Joins:
        if joins is None:
            raise HTTPException(404, "the gcs has no etcd plan (GCS_ETCD)")
        return joins

    @app.post("/etcd/join")
    async def etcd_join(name: str = Depends(caller)) -> Dict[str, Any]:
        """A spare's entrypoint: its etcd has no data, so it joins the
        cluster, or joins again (J2). Answers as GET does."""
        try:
            return need_joins().ask(name)
        except NotJoining as e:
            raise HTTPException(409, str(e)) from None

    @app.get("/etcd/join")
    async def etcd_join_state(name: str = Depends(caller)) -> Dict[str, Any]:
        """waiting, with why; ready, with the cluster to start etcd with; or
        failed, with why: then ask again."""
        return need_joins().answer(name)

    @app.post("/command-result/{node}")
    async def command_result(
        node: str, report: CommandResult, name: str = Depends(caller)
    ) -> Dict[str, Any]:
        """A member's client ran an etcd command, or etcd refused it for now."""
        as_itself(name, node)
        return {"taken": need_joins().result(name, report.model_dump())}

    def need_registrations() -> Registrations:
        if registrations is None:
            raise HTTPException(
                404, "the gcs takes no requests to join: it runs without SPIRE"
            )
        return registrations

    @app.post("/register")
    async def register(
        body: RegisterRequest, request: Request, name: str = Depends(said_name)
    ) -> JSONResponse:
        """A spare asks to join, before its PX4 starts (J4). 200: accepted;
        202: it waits for you; 403: refused, with the reasons."""
        asks = need_registrations()
        if body.name != name:
            raise HTTPException(
                403, f"{name} asks for itself only, not for {body.name}"
            )
        source = last_forwarded(request.headers.get("x-forwarded-for"))
        seen = Seen(
            principal=client_uri(request.headers.get("x-forwarded-client-cert")),
            source=source,
            mac=arp_mac(asks.arp, source),
        )
        answer = await asks.ask(body, seen)
        return JSONResponse(answer.body, status_code=answer.status)

    @app.get("/register")
    async def register_state(name: str = Depends(said_name)) -> JSONResponse:
        """The answer to its last request, as POST answers it."""
        answer = need_registrations().answer(name)
        return JSONResponse(answer.body, status_code=answer.status)

    return app
