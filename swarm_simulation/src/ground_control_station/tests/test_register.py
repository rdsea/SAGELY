"""Step J4 (doc/20261203-design-join-and-missions.md, 4.4 to 4.7): a spare
asks to join, onboard.rego decides, you answer, and the gcs waits to see the
drone work before it lets it reach the clusters.

The decisions come from a real opa process with the gcs's policies, as in the
ground project (these tests skip without the opa binary). SPIRE is FakeSpire
(test_spire.py), and etcd's joins are J2's Joins, driven by hand.

The last tests run the drone's side: its helper (client_drone/register.py),
against the real door in uvicorn, and onboard.sh, which runs the helper.
"""

import asyncio
import contextlib
import json
import os
import shutil
import socket
import stat
import subprocess
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional

import httpx
import pytest
import requests
import uvicorn

from gcs.api import make_app
from gcs.config import Settings
from gcs.discovery import Clusters
from gcs.door import make_door
from gcs.etcd import WAITS_FOR_PX4, EtcdPlan, Joins
from gcs.fleet import Drone, Fleet
from gcs.link import Link
from gcs.onboard import GroupSettings, Onboarding, Slot, load_slots
from gcs.opa import OpaData
from gcs.register import (
    OnboardSettings,
    Registrations,
    arp_mac,
    client_uri,
    last_forwarded,
    load_onboard_seed,
)
from gcs.registry import ETCD, Registry
from gcs.spire import UPLINK_ID, Identity, SpireServer, uav_id

from test_spire import SOCKET, FakeSpire  # isort: skip

# test_client puts the client's package on sys.path.
from test_client import OnLoop, until  # isort: skip

from client_drone import register as helper  # noqa: E402
from client_drone.member import Door  # noqa: E402

PROJECT = Path(__file__).resolve().parent.parent
POLICIES = [PROJECT / "policy" / "door.rego", PROJECT / "policy" / "onboard.rego"]
needs_opa = pytest.mark.skipif(
    shutil.which("opa") is None, reason="needs the opa binary"
)


def envoy(n: int) -> str:
    """The address of drone n's Envoy, which calls the door with SPIRE."""
    return f"10.43.0.{n}"


def mac(n: int) -> str:
    """Docker's MAC for drone n's Envoy (02:42: and its address), which
    generate lists for the gcs."""
    return f"02:42:0a:2b:00:{n:02x}"


LISTS = OnboardSettings(
    addresses=[envoy(n) for n in (105, 106, 107, 108)],
    macs=[mac(n) for n in (105, 106, 107, 108)],
)


class Clock:
    def __init__(self, now: float) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


class Message:
    """What Fleet.update reads of one MAVLink message from PX4."""

    def __init__(self, kind: str, sysid: int, **fields: Any) -> None:
        self.kind, self.sysid = kind, sysid
        self.__dict__.update(fields)

    def get_type(self) -> str:
        return self.kind

    def get_srcSystem(self) -> int:
        return self.sysid

    def get_srcComponent(self) -> int:
        return 1


def heartbeat(n: int, state: int = 3) -> Message:
    """PX4's HEARTBEAT: state 3 is standby (its preflight checks pass)."""
    return Message(
        "HEARTBEAT",
        n,
        type=2,
        autopilot=12,
        base_mode=0,
        custom_mode=0,
        system_status=state,
    )


def position(n: int) -> Message:
    return Message(
        "GLOBAL_POSITION_INT",
        n,
        lat=473976000,
        lon=85480000,
        alt=488000,
        relative_alt=0,
    )


def slot(n: int, group: str = "survey", asks: bool = True) -> Slot:
    return Slot(
        name=f"drone_{n}",
        sysid=n,
        group=group,
        model="x500",
        address=f"10.43.1.{n}",
        host="ws1",
        mavlink_port=15000 + n,
        asks=asks,
    )


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="module")
def opa_url():
    """opa with the gcs's two policies, as the ground project runs it."""
    if shutil.which("opa") is None:
        pytest.skip("needs the opa binary")
    port = free_port()
    process = subprocess.Popen(
        ["opa", "run", "--server", f"--addr=127.0.0.1:{port}", *map(str, POLICIES)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    url = f"http://127.0.0.1:{port}"
    deadline = time.monotonic() + 15
    while True:
        try:
            with urllib.request.urlopen(f"{url}/health", timeout=1):
                break
        except OSError:
            assert process.poll() is None, "opa stopped"
            assert time.monotonic() < deadline, "opa did not start"
            time.sleep(0.05)
    yield url
    process.terminate()
    process.wait(timeout=10)


class Ground:
    """drone_101 and drone_102 of drones.json, in survey, start etcd. The
    spares drone_105 and drone_106 (survey), and drone_107 and drone_108
    (inspect), ask to join; drone_103 does not (J1)."""

    def __init__(
        self,
        tmp_path: Path,
        opa_url: str,
        db: Any = ":memory:",
        seed: Any = LISTS,
        active_timeout: float = 180.0,
    ) -> None:
        self.tmp_path = tmp_path
        self.clock, self.wall = Clock(100.0), Clock(5000.0)
        self.fleet = Fleet(
            [
                Drone(
                    name=f"drone_{n}", sysid=n, group="survey", address=f"10.43.1.{n}"
                )
                for n in (101, 102)
            ],
            clock=self.clock,
        )
        self.registry = Registry(self.fleet, db, lost_after=6.0, wall=self.wall)
        self.slots = {
            s.name: s
            for s in (
                slot(103, asks=False),
                slot(105),
                slot(106),
                slot(107, "inspect"),
                slot(108, "inspect"),
            )
        }
        groups = {
            "survey": GroupSettings(max_drones=6, models=["x500"]),
            "inspect": GroupSettings(max_drones=3, models=["x500"]),
        }
        self.changes: List[int] = []
        self.onboarding = Onboarding(
            self.fleet,
            self.registry,
            self.slots,
            groups,
            changed=lambda: self.changes.append(1),
        )
        plan = EtcdPlan(
            ("drone_101", "drone_102"),
            ("drone_105", "drone_106", "drone_107", "drone_108"),
        )
        self.joins = Joins(plan, self.fleet, self.registry, self.slots)
        self.spire = FakeSpire(now=5000.0)
        self.identity = Identity(
            SpireServer(SOCKET, run=self.spire), self.fleet, self.registry, self.slots
        )
        self.opa = OpaData(opa_url, self.fleet)
        self.arp_file = tmp_path / "arp"
        self.arp: Dict[str, str] = {envoy(n): mac(n) for n in (105, 106, 107, 108)}
        self.write_arp()
        self.asks = Registrations(
            self.fleet,
            self.registry,
            self.onboarding,
            self.opa,
            seed,
            self.joins,
            self.identity,
            self.arp_file,
            active_timeout,
        )
        link = Link(("127.0.0.1", 9), 250, self.fleet.update)  # not opened
        self.operator_app = make_app(
            self.fleet,
            link,
            self.registry,
            Clusters([]),
            Settings(),
            self.onboarding,
            self.opa,
            self.joins,
            self.identity,
            self.asks,
        )
        self.door_app = make_door(self.registry, Clusters([]), self.joins, self.asks)

    def write_arp(self) -> None:
        lines = [
            "IP address       HW type     Flags       HW address            Mask     Device"
        ]
        for address, hw in self.arp.items():
            lines.append(
                f"{address:<16} 0x1         0x2         {hw}     *        eth0"
            )
        self.arp_file.write_text("\n".join(lines) + "\n")

    @contextlib.asynccontextmanager
    async def http(self):
        door = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.door_app), base_url="http://door"
        )
        operator = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.operator_app), base_url="http://gcs"
        )
        async with door, operator:
            yield door, operator

    @staticmethod
    def headers(
        n: int, group: str = "survey", svid: Any = None, source: Any = None
    ) -> Dict[str, str]:
        """What the door's Envoy passes to the gcs: the drone's header, the
        SVID's SPIFFE ID, and the caller's address."""
        name = f"drone_{n}"
        headers = {"Authorization": f"Basic {name}:{group}"}
        if svid is not False:
            uri = svid or uav_id(name)
            headers["x-forwarded-client-cert"] = f"By={UPLINK_ID};Hash=3f1a;URI={uri}"
        headers["x-forwarded-for"] = source or envoy(n)
        return headers

    async def ask(
        self, door: httpx.AsyncClient, n: int, group: str = "survey", **change: Any
    ) -> httpx.Response:
        body = {
            "name": f"drone_{n}",
            "sysid": n,
            "group": group,
            "model": "x500",
            "time": self.wall.now,
        }
        svid, source = change.pop("svid", None), change.pop("source", None)
        body.update(change)
        return await door.post(
            "/register", json=body, headers=self.headers(n, group, svid, source)
        )

    def kinds(self, *wanted: str) -> List[tuple]:
        return [
            (e["kind"], e["drone"])
            for e in self.registry.events(0, 1000)
            if e["kind"] in wanted
        ]

    async def connects(self, address: str) -> bool:
        """The uplink's question for a TCP connection to a cluster (door.rego),
        with opa's data as the gcs writes it."""
        assert await self.opa.write()
        peer = {"address": {"socketAddress": {"address": address, "portValue": 41000}}}
        ground = {
            "address": {"socketAddress": {"address": "10.43.255.1", "portValue": 9080}}
        }
        return await self.opa.query(
            "gcs/door/allow", {"attributes": {"source": peer, "destination": ground}}
        )

    def etcd_join(self, n: int) -> None:
        """The spare's entrypoint asks to join etcd (J2), and drone_101 adds it."""
        name = f"drone_{n}"
        self.registry.heard("drone_101")
        self.joins.ask(name)
        cluster = ",".join(f"drone_{m}=http://10.43.1.{m}:2380" for m in (101, 102, n))
        result = {"member_id": "8e9e05c52164694d", "cluster": cluster, "replaced": None}
        assert self.joins.result(
            "drone_101", {"id": f"{name}:1:add", "ok": True, "result": result}
        )

    def etcd_commands(self, name: str = "drone_101") -> List[str]:
        return [json.loads(c)["op"] for c in self.registry.commands(name, ETCD)]


def run(scenario) -> None:
    asyncio.run(scenario())


# ------------------------------------------------------------ the whole way


@needs_opa
def test_a_spare_asks_you_accept_and_it_becomes_active(tmp_path, opa_url):
    async def scenario():
        g = Ground(tmp_path, opa_url)
        async with g.http() as (door, operator):
            answer = await g.ask(door, 105)
            assert answer.status_code == 202, answer.text
            assert answer.json() == {
                "state": "pending",
                "drone": "drone_105",
                "reasons": ["you accept this group's drones"],
            }
            assert (
                await door.get("/register", headers=g.headers(105))
            ).status_code == 202
            [asked] = (await operator.get("/onboarding")).json()["drones"]
            assert (asked["drone"], asked["state"]) == ("drone_105", "pending")
            assert asked["seen"] == {
                "principal": "spiffe://sagely/uav/drone_105",
                "source": "10.43.0.105",
                "mac": "02:42:0a:2b:00:69",
            }
            assert g.fleet.get("drone_105") is None
            # J1's admit is not the way for a spare that asks.
            answer = await operator.post("/slots/drone_105/admit")
            assert answer.status_code == 409 and "asks to join" in answer.text

            answer = await operator.post("/onboarding/drone_105/accept")
            assert answer.status_code == 200, answer.text
            assert (answer.json()["state"], answer.json()["by"]) == (
                "accepted",
                "operator",
            )
            answer = await door.get("/register", headers=g.headers(105))
            assert answer.status_code == 200
            assert answer.json() == {
                "state": "accepted",
                "drone": "drone_105",
                "group": "survey",
                "mavlink": {"sysid": 105, "port": 15105},
            }
            drone = g.fleet.get("drone_105")
            assert drone is not None and drone.stage == "accepted"
            # Accepted, not active: no commands, and no way to the clusters.
            answer = await operator.post(
                "/drones/drone_105/commands", json={"do": "hold"}
            )
            assert answer.status_code == 409 and "not active yet" in answer.text
            assert await g.connects("10.43.1.105") is False
            assert await g.connects("10.43.1.101") is True

            # Its entrypoint joins etcd; the learner waits for PX4.
            g.etcd_join(105)
            assert g.etcd_commands() == []
            assert g.joins.view()["joins"][0]["why"] == WAITS_FOR_PX4
            await g.asks.check()
            [waiting] = (await operator.get("/onboarding")).json()["drones"]
            assert waiting["ready"] is False
            assert "no HEARTBEAT from its autopilot" in waiting["waits"]

            # PX4 runs, has a position, and its preflight checks pass: ready.
            g.fleet.update(heartbeat(105))
            g.fleet.update(position(105))
            await g.asks.check()
            g.joins.advance()
            assert g.etcd_commands() == ["promote"]
            assert g.joins.result(
                "drone_101", {"id": "drone_105:1:promote", "ok": True}
            )
            await g.asks.check()
            assert drone.stage == "accepted"  # its client has not called yet
            [waiting] = (await operator.get("/onboarding")).json()["drones"]
            assert waiting["waits"] == ["its client has not called the door"]

            # Its client starts, and sends a heartbeat: active.
            g.registry.heartbeat("drone_105", "survey", "drone_101")
            await g.asks.check()
            assert drone.stage == "active"
            assert await g.connects("10.43.1.105") is True
            answer = await door.get("/register", headers=g.headers(105))
            assert answer.json()["state"] == "active"
            assert g.kinds("asks", "accepted", "ready", "active") == [
                ("asks", "drone_105"),
                ("accepted", "drone_105"),
                ("ready", "drone_105"),
                ("active", "drone_105"),
            ]

    run(scenario)


@needs_opa
def test_px4_that_does_not_pass_its_checks_is_not_ready(tmp_path, opa_url):
    async def scenario():
        g = Ground(tmp_path, opa_url)
        async with g.http() as (door, operator):
            await operator.post("/onboarding/drone_105/accept")
            await g.ask(door, 105)
            g.fleet.update(heartbeat(105, state=0))  # uninit: checks fail
            g.fleet.update(position(105))
            await g.asks.check()
            assert g.asks.may_promote("drone_105") is False
            [record] = (await operator.get("/onboarding")).json()["drones"]
            assert (
                "PX4 is uninit, not standby: its preflight checks do not pass yet"
                in (record["waits"])
            )

    run(scenario)


# ---------------------------------------------------------------- refusals


@needs_opa
def test_each_condition_refuses(tmp_path, opa_url):
    async def scenario():
        g = Ground(tmp_path, opa_url)
        async with g.http() as (door, _):

            async def refused(n: int, **change: Any) -> List[str]:
                answer = await g.ask(door, n, **change)
                assert answer.status_code == 403, answer.text
                assert answer.json()["state"] == "refused"
                assert answer.json()["by"] == "policy"
                return answer.json()["reasons"]

            # 1. The address: the call comes from elsewhere.
            assert await refused(105, source="10.43.0.200") == [
                "address 10.43.0.200 is not in the GCS's list",
                "the ground sees no MAC for 10.43.0.200",
            ]
            # 2. The MAC: not the one in the list for that address.
            g.arp[envoy(105)] = "02:42:ac:11:00:02"
            g.write_arp()
            assert await refused(105) == ["MAC 02:42:ac:11:00:02 is not known"]
            del g.arp[envoy(105)]
            g.write_arp()
            assert await refused(105) == ["the ground sees no MAC for 10.43.0.105"]
            g.arp[envoy(105)] = mac(105)
            g.write_arp()
            # 3. The name: taken, and off the pattern (the SVID is the name's).
            g.asks.set_settings(
                LISTS.model_copy(update={"name_pattern": "^uav_[0-9]+$"})
            )
            assert await refused(105) == ["name drone_105 does not match ^uav_[0-9]+$"]
            g.asks.set_settings(LISTS)
            # 4. The group.
            assert await refused(105, group="relay") == ["the GCS has no group relay"]
            # J1's checks: room and model; and the plan's MAVLink ID and model.
            assert await refused(105, model="rc_cessna") == [
                "group survey does not take rc_cessna",
                "the plan gives drone_105 the model x500, not rc_cessna",
            ]
            assert await refused(105, sysid=106) == [
                "the plan gives drone_105 the MAVLink ID 105, not 106"
            ]
            # The SVID: none, or another drone's.
            assert await refused(105, svid=False) == ["the call has no SVID"]
            assert await refused(105, svid="spiffe://sagely/uav/drone_106") == [
                "the SVID is spiffe://sagely/uav/drone_106, not "
                "spiffe://sagely/uav/drone_105"
            ]
            # A refusal by the policy lasts until the drone asks again.
            assert (await g.ask(door, 105)).status_code == 202

    run(scenario)


@needs_opa
def test_a_name_that_is_taken_and_a_full_group(tmp_path, opa_url):
    async def scenario():
        g = Ground(tmp_path, opa_url)
        async with g.http() as (door, operator):
            # drone_101 of drones.json is there already, and has no slot.
            g.arp[envoy(101)] = mac(101)
            g.write_arp()
            g.asks.set_settings(
                LISTS.model_copy(
                    update={
                        "addresses": [*LISTS.addresses, envoy(101)],
                        "macs": [*LISTS.macs, mac(101)],
                    }
                )
            )
            answer = await g.ask(door, 101)
            assert answer.status_code == 403
            assert answer.json()["reasons"] == [
                "a drone named drone_101 is there already",
                "the plan has no slot drone_101",
            ]
            assert g.fleet.get("drone_101").stage == "active"  # untouched

            await operator.put(
                "/groups/survey/settings", json={"max_drones": 2, "models": ["x500"]}
            )
            answer = await g.ask(door, 105)
            assert answer.json()["reasons"] == ["group survey is full: 2 of 2 drones"]

    run(scenario)


@needs_opa
def test_the_same_refusal_is_one_event(tmp_path, opa_url):
    async def scenario():
        g = Ground(tmp_path, opa_url)
        async with g.http() as (door, _):
            for _ in range(3):
                await g.ask(door, 105, group="relay")
            await g.ask(door, 105, group="nowhere")
            assert g.kinds("refused") == [("refused", "drone_105")] * 2

    run(scenario)


@needs_opa
def test_the_door_checks_the_body_against_the_header(tmp_path, opa_url):
    async def scenario():
        g = Ground(tmp_path, opa_url)
        async with g.http() as (door, _):
            body = {
                "name": "drone_106",
                "sysid": 106,
                "group": "survey",
                "model": "x500",
            }
            answer = await door.post("/register", json=body, headers=g.headers(105))
            assert answer.status_code == 403
            assert answer.json() == {
                "detail": "drone_105 asks for itself only, not for drone_106"
            }
            answer = await door.post("/register", json={**body, "colour": "red"},
                                     headers=g.headers(106))  # fmt: skip
            assert answer.status_code == 422
            answer = await door.post("/register", json=body, headers={})
            assert answer.status_code == 401
            answer = await door.get("/register", headers=g.headers(106))
            assert (answer.status_code, answer.json()["state"]) == (404, "none")

    run(scenario)


@needs_opa
def test_without_opa_every_ask_is_refused(tmp_path, opa_url):
    async def scenario():
        g = Ground(tmp_path, f"http://127.0.0.1:{free_port()}")
        async with g.http() as (door, _):
            answer = await g.ask(door, 105)
            assert answer.status_code == 403
            [reason] = answer.json()["reasons"]
            assert reason.startswith("no decision: opa: ")
            assert g.fleet.get("drone_105") is None

    run(scenario)


# -------------------------------------------------------------- your calls


@needs_opa
def test_your_refusal_lasts_until_you_forget_it(tmp_path, opa_url):
    async def scenario():
        g = Ground(tmp_path, opa_url)
        async with g.http() as (door, operator):
            await g.ask(door, 105)
            answer = await operator.post("/onboarding/drone_105/refuse")
            assert (answer.json()["state"], answer.json()["by"]) == (
                "refused",
                "operator",
            )
            answer = await g.ask(door, 105)
            assert answer.status_code == 403
            assert answer.json()["reasons"] == ["you refused it"]
            assert (await operator.delete("/onboarding/drone_105")).json() == {
                "forgotten": "drone_105"
            }
            assert (await g.ask(door, 105)).status_code == 202
            assert (await operator.delete("/onboarding/drone_199")).status_code == 404
            # You change your mind: accept after a refusal.
            await operator.post("/onboarding/drone_105/refuse")
            answer = await operator.post("/onboarding/drone_105/accept")
            assert answer.json()["state"] == "accepted"
            # Joined: refuse and forget do not take it out.
            assert (
                await operator.post("/onboarding/drone_105/refuse")
            ).status_code == 409
            assert (await operator.delete("/onboarding/drone_105")).status_code == 409
            assert (
                await operator.post("/onboarding/drone_105/accept")
            ).status_code == 409

    run(scenario)


@needs_opa
def test_you_accept_before_it_asks(tmp_path, opa_url):
    async def scenario():
        g = Ground(tmp_path, opa_url)
        async with g.http() as (door, operator):
            answer = await operator.post("/onboarding/drone_106/accept")
            assert (answer.json()["state"], answer.json()["approved"]) == (
                "approved",
                True,
            )
            assert g.fleet.get("drone_106") is None
            answer = await g.ask(door, 106)
            assert answer.status_code == 200, answer.text
            assert answer.json()["state"] == "accepted"
            [record] = [
                d
                for d in (await operator.get("/onboarding")).json()["drones"]
                if d["drone"] == "drone_106"
            ]
            assert record["by"] == "operator"
            # Your conditions still hold for it.
            answer = await operator.post("/onboarding/drone_105/accept")
            g.arp[envoy(105)] = "02:42:00:00:00:01"
            g.write_arp()
            answer = await g.ask(door, 105)
            assert answer.status_code == 403
            assert answer.json()["reasons"] == ["MAC 02:42:00:00:00:01 is not known"]
            # Not a slot that asks: drone_103 joins by J1's admit.
            assert (
                await operator.post("/onboarding/drone_103/accept")
            ).status_code == 404
            assert (
                await operator.post("/onboarding/drone_199/accept")
            ).status_code == 404
            assert (await operator.post("/slots/drone_103/admit")).status_code == 200

    run(scenario)


@needs_opa
def test_a_group_accept(tmp_path, opa_url):
    async def scenario():
        g = Ground(tmp_path, opa_url)
        async with g.http() as (door, operator):
            assert (await g.ask(door, 107, group="inspect")).status_code == 202
            answer = await operator.post("/onboarding/groups/inspect/accept")
            assert answer.json() == {
                "group": "inspect",
                "accept": "policy",
                "accepted": ["drone_107"],
                "not_accepted": {},
            }
            group = (await operator.get("/groups/inspect")).json()
            assert group["settings"]["accept"] == "policy"
            assert group["members"] == ["drone_107"]
            # Its next drone: the policy alone accepts it.
            answer = await g.ask(door, 108, group="inspect")
            assert answer.status_code == 200
            [record] = [
                d
                for d in (await operator.get("/onboarding")).json()["drones"]
                if d["drone"] == "drone_108"
            ]
            assert record["by"] == "policy"
            # survey still asks you.
            assert (await g.ask(door, 105)).status_code == 202
            # A spare of survey that asks for inspect goes to you too.
            await operator.delete("/onboarding/drone_105")
            answer = await g.ask(door, 105, group="inspect")
            assert answer.status_code == 202
            assert answer.json()["reasons"] == [
                "it asks to join inspect, but the plan has it in survey"
            ]
            answer = await operator.post("/onboarding/groups/relay/accept")
            assert answer.status_code == 404

    run(scenario)


@needs_opa
def test_your_lists(tmp_path, opa_url):
    async def scenario():
        g = Ground(tmp_path, opa_url, seed=None)
        async with g.http() as (door, operator):
            # No lists yet: every address is refused.
            answer = await g.ask(door, 105)
            assert (
                "address 10.43.0.105 is not in the GCS's list"
                in answer.json()["reasons"]
            )
            answer = await operator.put(
                "/onboarding/settings",
                json={"addresses": [envoy(105)], "macs": ["02:42:0A:2B:00:69"]},
            )
            assert answer.json() == {
                "addresses": ["10.43.0.105"],
                "macs": ["02:42:0a:2b:00:69"],
                "name_pattern": "^drone_[0-9]{3}$",
            }
            assert (await g.ask(door, 105)).status_code == 202
            for wrong in (
                {"addresses": ["10.43.0"]},
                {"macs": ["02:42"]},
                {"name_pattern": "(("},
                {"colour": "red"},
            ):
                answer = await operator.put("/onboarding/settings", json=wrong)
                assert answer.status_code == 422, wrong
            assert g.kinds("onboard_settings") == [("onboard_settings", None)]

    run(scenario)


# ------------------------------------------------------- failure, restart


@needs_opa
def test_a_drone_that_does_not_work_in_time_fails(tmp_path, opa_url):
    async def scenario():
        g = Ground(tmp_path, opa_url, active_timeout=120.0)
        async with g.http() as (door, operator):
            token = (await operator.post("/spire/tokens/drone_105")).json()["token"]
            g.spire.attest(token)  # its agent got its SVID
            await operator.post("/onboarding/drone_105/accept")
            assert (await g.ask(door, 105)).status_code == 200
            g.etcd_join(105)
            g.wall.now += 60
            await g.asks.check()
            assert g.fleet.get("drone_105") is not None
            g.wall.now += 61
            await g.asks.check()
            # Out of the fleet; a member removes its learner; SPIRE evicts its
            # agent, so that it cannot renew its SVID.
            assert g.fleet.get("drone_105") is None
            assert g.etcd_commands() == ["remove"]
            assert g.spire.agents == set()
            answer = await door.get("/register", headers=g.headers(105))
            assert answer.status_code == 403
            assert answer.json()["state"] == "failed"
            assert answer.json()["reasons"][0] == "not active within 120 s"
            assert "no HEARTBEAT from its autopilot" in answer.json()["reasons"]
            # It stays failed until you forget it.
            assert (await g.ask(door, 105)).json()["state"] == "failed"
            assert (
                await operator.post("/onboarding/drone_105/accept")
            ).status_code == 409
            await operator.delete("/onboarding/drone_105")
            assert (await g.ask(door, 105)).status_code == 202
            assert g.kinds("failed", "left", "spire_evicted") == [
                ("failed", "drone_105"),
                ("left", "drone_105"),
                ("spire_evicted", "drone_105"),
            ]

    run(scenario)


@needs_opa
def test_a_joined_drone_that_asks_again(tmp_path, opa_url):
    """Its container restarted: no new decision of yours."""

    async def scenario():
        g = Ground(tmp_path, opa_url)
        async with g.http() as (door, operator):
            await operator.post("/onboarding/drone_105/accept")
            await g.ask(door, 105)
            answer = await g.ask(door, 105)
            assert (answer.status_code, answer.json()["state"]) == (200, "accepted")
            # Full groups do not stop it: it does not count against itself.
            await operator.put(
                "/groups/survey/settings", json={"max_drones": 3, "models": ["x500"]}
            )
            assert (await g.ask(door, 105)).status_code == 200
            # A refusal stops it again (its PX4 waits), but does not take it
            # out of the fleet: you decide.
            g.arp[envoy(105)] = "02:42:00:00:00:01"
            g.write_arp()
            for _ in range(2):
                answer = await g.ask(door, 105)
                assert answer.status_code == 403
                assert answer.json() == {
                    "state": "refused",
                    "drone": "drone_105",
                    "by": "policy",
                    "joined": "accepted",
                    "reasons": ["MAC 02:42:00:00:00:01 is not known"],
                }
            answer = await door.get("/register", headers=g.headers(105))
            assert answer.status_code == 403
            assert g.fleet.get("drone_105").stage == "accepted"
            refusals = [
                e["detail"]
                for e in g.registry.events(0, 1000)
                if e["kind"] == "refused"
            ]
            assert len(refusals) == 1 and refusals[0]["joined"] == "accepted"
            g.arp[envoy(105)] = mac(105)
            g.write_arp()
            assert (await g.ask(door, 105)).status_code == 200
            # It leaves: it asks again from the start, and you decide again.
            assert (await operator.delete("/drones/drone_105")).status_code == 200
            assert (await g.ask(door, 105)).status_code == 202

    run(scenario)


@needs_opa
def test_the_requests_outlive_a_restart(tmp_path, opa_url):
    async def scenario():
        db = tmp_path / "gcs.db"
        g = Ground(tmp_path, opa_url, db=db)
        async with g.http() as (door, operator):
            await g.ask(door, 106)
            await operator.post("/onboarding/drone_105/accept")
            await g.ask(door, 105)
        g.registry.close()

        again = Ground(tmp_path, opa_url, db=db, seed=None)
        drone = again.fleet.get("drone_105")
        assert drone is not None and drone.stage == "accepted"
        states = {d["drone"]: d["state"] for d in again.asks.view()["drones"]}
        assert states == {"drone_105": "accepted", "drone_106": "pending"}
        assert again.asks.settings() == LISTS  # kept, not the seed's
        async with again.http() as (door, operator):
            assert (
                await operator.post("/onboarding/drone_106/accept")
            ).status_code == 200

    run(scenario)


def test_without_spire_no_requests(tmp_path):
    async def scenario():
        fleet = Fleet([])
        registry = Registry(fleet)
        door = make_door(registry, Clusters([]))
        app = make_app(fleet, Link(("127.0.0.1", 9), 250, fleet.update), registry,
                       Clusters([]), Settings())  # fmt: skip
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=door), base_url="http://door"
        ) as http:
            answer = await http.get(
                "/register", headers={"Authorization": "Basic drone_105:survey"}
            )
            assert answer.status_code == 404
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://gcs"
        ) as http:
            assert (await http.get("/onboarding")).status_code == 404

    run(scenario)


# ------------------------------------------------------- what the gcs sees


def test_the_spiffe_id_from_envoys_header():
    uri = "spiffe://sagely/uav/drone_105"
    assert client_uri(f"By={UPLINK_ID};Hash=abc;URI={uri}") == uri
    assert client_uri(f'By="{UPLINK_ID}";Hash=abc;URI="{uri}"') == uri
    assert client_uri(f"uri={uri}") == uri
    # Envoy appends its own element: the last one counts.
    assert client_uri(f"URI=spiffe://evil/x,By={UPLINK_ID};URI={uri}") == uri
    # A quoted value may hold a comma or a semicolon.
    assert client_uri('Subject="CN=a,O=b;c";URI=spiffe://sagely/uav/d') == (
        "spiffe://sagely/uav/d"
    )
    # An X509-SVID has exactly one URI SAN.
    assert client_uri(f"URI={uri};URI=spiffe://sagely/uav/drone_106") == ""
    for nothing in (None, "", f"By={UPLINK_ID};Hash=abc"):
        assert client_uri(nothing) == ""


def test_the_callers_address():
    assert last_forwarded("10.43.0.105") == "10.43.0.105"
    assert last_forwarded("1.2.3.4, 10.43.0.105") == "10.43.0.105"
    for nothing in (None, "", "10.43.0.105, not-an-address", "10.43.0"):
        assert last_forwarded(nothing) == ""


def test_the_mac_from_the_neighbour_table(tmp_path):
    table = tmp_path / "arp"
    table.write_text(
        "IP address       HW type     Flags       HW address            Mask     Device\n"
        "10.43.0.105      0x1         0x2         02:42:0A:2B:00:69     *        eth0\n"
        "10.43.0.106      0x1         0x0         00:00:00:00:00:00     *        eth0\n"
        "10.46.0.1        0x1         0x2         02:42:aa:bb:cc:dd     *        eth1\n"
    )
    assert arp_mac(table, "10.43.0.105") == "02:42:0a:2b:00:69"
    assert arp_mac(table, "10.43.0.106") == ""  # incomplete
    assert arp_mac(table, "10.43.0.107") == ""
    assert arp_mac(table, "") == ""
    assert arp_mac(tmp_path / "none", "10.43.0.105") == ""


def test_the_seed_file(tmp_path):
    path = tmp_path / "onboard.json"
    path.write_text(json.dumps({"addresses": ["10.43.0.105"], "macs": [mac(105)]}))
    assert load_onboard_seed(path) == OnboardSettings(
        addresses=["10.43.0.105"], macs=[mac(105)]
    )
    for text, says in [
        ("{", "onboard.json"),
        (json.dumps({"addresses": ["x"]}), "addresses: .*4 octets"),
        (json.dumps({"macs": ["02:42"]}), "macs: .*write a MAC"),
        (json.dumps({"name_pattern": "(("}), "name_pattern"),
        (json.dumps({"lists": []}), "lists"),
    ]:
        path.write_text(text)
        with pytest.raises(ValueError, match=says):
            load_onboard_seed(path)


def test_a_slot_says_whether_it_asks(tmp_path):
    entry = {
        "name": "drone_105",
        "sysid": 105,
        "group": "survey",
        "model": "x500",
        "address": "10.43.1.105",
        "host": "ws1",
        "mavlink_port": 15105,
    }
    path = tmp_path / "slots.json"
    path.write_text(json.dumps({"slots": [entry, {**entry, "name": "drone_106",
                                                  "sysid": 106, "asks": True}]}))  # fmt: skip
    slots = load_slots(path)
    assert (slots["drone_105"].asks, slots["drone_106"].asks) == (False, True)
    path.write_text(json.dumps({"slots": [{**entry, "asks": "yes"}]}))
    with pytest.raises(ValueError, match="asks: write true or false"):
        load_slots(path)


def test_the_settings_from_the_environment():
    settings = Settings.from_env(
        {
            "GCS_ONBOARD": "/etc/gcs/onboard/onboard.json",
            "GCS_ARP": "/tmp/arp",
            "GCS_ACTIVE_TIMEOUT": "240",
        }
    )
    assert settings.onboard == Path("/etc/gcs/onboard/onboard.json")
    assert settings.arp == Path("/tmp/arp")
    assert settings.active_timeout == 240.0
    assert Settings().arp == Path("/proc/net/arp")
    for wrong in ("5", "x", "99999"):
        with pytest.raises(ValueError, match="GCS_ACTIVE_TIMEOUT"):
            Settings.from_env({"GCS_ACTIVE_TIMEOUT": wrong})


# -------------------------------------------------- etcd waits for PX4 (J2)


def test_the_promote_waits_until_may_promote_says_so():
    from test_etcd import Setup, added  # isort: skip

    s = Setup()
    ready = {"drone_103": False}
    s.joins.may_promote = lambda name: ready.get(name, True)
    s.admit(103)
    s.heard("drone_101")
    s.joins.ask("drone_103")
    s.joins.result("drone_101", {"id": "drone_103:1:add", "ok": True,
                                 "result": added()})  # fmt: skip
    assert s.commands("drone_101") == []
    assert s.why("drone_103") == WAITS_FOR_PX4
    # No learner timeout while it waits for PX4: the onboarding's time limit
    # takes care of a drone that never gets ready.
    s.wall.now += 500
    s.heard("drone_101")
    s.joins.advance()
    assert s.state("drone_103") == "learner" and s.commands("drone_101") == []
    ready["drone_103"] = True
    s.joins.advance()
    assert [c["op"] for c in s.commands("drone_101")] == ["promote"]
    assert s.why("drone_103") == "its PX4 is ready; drone_101 promotes it"
    # The learner's time to catch up starts with the promote.
    s.wall.now += 100
    s.heard("drone_101")
    s.joins.advance()
    assert s.state("drone_103") == "learner"
    s.wall.now += 21
    s.heard("drone_101")
    s.joins.advance()
    assert s.state("drone_103") == "failed"


# -------------------------------------------------- the drone's helper (J4)

REQUEST = helper.Request(
    name="drone_105",
    sysid=105,
    group="survey",
    model="x500",
    server_url="http://10.44.105.4:1342",
)
ACCEPTED = {
    "state": "accepted",
    "drone": "drone_105",
    "group": "survey",
    "mavlink": {"sysid": 105, "port": 15105},
}
ONBOARD = Path(__file__).resolve().parents[3] / "scripts" / "onboard.sh"


class FakeDoor:
    """Door.call's answers, in turn."""

    name = "drone_105"

    def __init__(self, answers: List[Any]) -> None:
        self.answers = answers
        self.calls: List[tuple] = []

    def call(self, method: str, path: str, group: str, **kwargs: Any) -> Any:
        self.calls.append((method, path, group, kwargs.get("json")))
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


def http_error(status: int, body: Optional[Dict[str, Any]] = None):
    response = requests.Response()
    response.status_code = status
    response.encoding = "utf-8"
    response._content = b"" if body is None else json.dumps(body).encode()
    return requests.HTTPError(response=response)


class Sleeps:
    def __init__(self, clock: Clock) -> None:
        self.clock, self.pauses = clock, []

    def __call__(self, seconds: float) -> None:
        self.pauses.append(seconds)
        self.clock.now += seconds


def test_the_helper_waits_for_you_then_starts():
    door = FakeDoor(
        [
            {"state": "pending", "drone": "drone_105", "reasons": ["you accept"]},
            {"state": "pending", "drone": "drone_105", "reasons": ["you accept"]},
            {**ACCEPTED, "extra": "ignored"},
        ]
    )
    clock = Clock(0.0)
    answer = helper.register(
        door, REQUEST, 60, sleep=Sleeps(clock), clock=clock, wall=lambda: 5000.0
    )
    assert answer == ACCEPTED
    assert door.calls == [
        (
            "POST",
            "/register",
            "survey",
            {
                "name": "drone_105",
                "sysid": 105,
                "group": "survey",
                "model": "x500",
                "time": 5000.0,
            },
        ),
        ("GET", "/register", "survey", None),
        ("GET", "/register", "survey", None),
    ]


def test_the_helper_asks_again_after_each_refusal():
    door = FakeDoor(
        [
            http_error(403),  # opa at the door: no SVID yet
            http_error(
                403,
                {"state": "refused", "by": "policy", "reasons": ["MAC x is not known"]},
            ),
            {"state": "approved", "drone": "drone_105", "reasons": []},
            http_error(404, {"state": "none", "why": "ask first"}),  # a new gcs
            requests.ConnectionError("no route"),
            http_error(403, {"state": "failed", "by": "policy", "reasons": ["late"]}),
            ACCEPTED,
        ]
    )
    clock = Clock(0.0)
    sleeps = Sleeps(clock)
    assert helper.register(door, REQUEST, 600, sleep=sleeps, clock=clock) == ACCEPTED
    assert [method for method, *_ in door.calls] == [
        "POST",
        "POST",
        "POST",
        "GET",
        "POST",
        "POST",
        "POST",
    ]
    assert sleeps.pauses == [10.0, 30.0, 3.0, 3.0, 10.0, 30.0]


def test_the_helper_takes_only_a_clean_accept():
    assert helper.accepted(ACCEPTED, REQUEST) == ACCEPTED
    assert (
        helper.accepted({**ACCEPTED, "state": "active"}, REQUEST)["state"] == "active"
    )
    for wrong in (
        {**ACCEPTED, "drone": "drone_106"},
        {**ACCEPTED, "group": "a b"},
        {**ACCEPTED, "group": None},
        {**ACCEPTED, "mavlink": None},
        {**ACCEPTED, "mavlink": {"sysid": 106, "port": 15105}},
        {**ACCEPTED, "state": "pending"},
        "accepted",
    ):
        assert helper.accepted(wrong, REQUEST) is None, wrong
    # It asks again after an accept that it cannot use.
    door = FakeDoor([{**ACCEPTED, "drone": "drone_106"}, ACCEPTED])
    clock = Clock(0.0)
    sleeps = Sleeps(clock)
    assert helper.register(door, REQUEST, 60, sleep=sleeps, clock=clock) == ACCEPTED
    assert [method for method, *_ in door.calls] == ["POST", "POST"]


def test_the_helper_gives_up_when_the_time_is_up():
    clock = Clock(0.0)
    door = FakeDoor([{"state": "pending", "drone": "drone_105"}] * 10)
    assert helper.register(door, REQUEST, 5, sleep=Sleeps(clock), clock=clock) is None


def test_the_helper_reads_its_entry(tmp_path):
    config = tmp_path / "client_config.yaml"
    entry = {
        "device_id": "drone_105",
        "group_id": "survey",
        "server_url": "http://10.44.105.4:1342/",
        "sysid": 105,
        "model": "x500",
        "ds_path": "/root/drone/src/data/val_images",
    }
    config.write_text(json.dumps({"drone_105": entry}))  # YAML reads JSON
    assert helper.load(str(config), "drone_105") == REQUEST
    for change, says in [
        ({"sysid": None}, "has no sysid"),
        ({"model": ""}, "has no model"),
        ({"sysid": "105"}, "sysid '105' is not from 1 to 255"),
        ({"sysid": True}, "sysid True is not from 1 to 255"),
        ({"sysid": 256}, "sysid 256"),
        ({"group_id": "a b"}, "is not a group name"),
    ]:
        config.write_text(json.dumps({"drone_105": {**entry, **change}}))
        with pytest.raises(ValueError, match=says):
            helper.load(str(config), "drone_105")
    with pytest.raises(ValueError, match="no entry for drone 'drone_106'"):
        helper.load(str(config), "drone_106")
    assert helper.main(["drone_106", "--config", str(config)]) == 2
    config.write_text("drone_105: [")
    assert helper.main(["drone_105", "--config", str(config)]) == 2


def test_the_accept_file(tmp_path):
    out = tmp_path / "accepted.json"
    helper.write(str(out), ACCEPTED)
    assert json.loads(out.read_text()) == ACCEPTED
    assert stat.S_IMODE(out.stat().st_mode) == 0o644
    assert os.listdir(tmp_path) == ["accepted.json"]  # no scratch file left


class EnvoyDoor(Door):
    """The helper's calls as the gcs gets them through the two Envoys: the
    uplink adds the SVID's SPIFFE ID and the caller's address."""

    def headers(self, group: str) -> Dict[str, str]:
        n = int(self.name.rsplit("_", 1)[1])
        return {
            **super().headers(group),
            "x-forwarded-client-cert": f"By={UPLINK_ID};Hash=3f;URI={uav_id(self.name)}",
            "x-forwarded-for": envoy(n),
        }


@needs_opa
def test_a_spare_asks_through_the_real_door(tmp_path, opa_url):
    g = Ground(tmp_path, opa_url)
    port = free_port()
    server = uvicorn.Server(
        uvicorn.Config(
            g.door_app,
            host="127.0.0.1",
            port=port,
            log_level="warning",
            lifespan="off",
        )
    )
    loop = asyncio.new_event_loop()
    thread = threading.Thread(
        target=loop.run_until_complete, args=(server.serve(),), daemon=True
    )
    thread.start()
    try:
        until(lambda: server.started, "the door opens")
        url = f"http://127.0.0.1:{port}"
        door = EnvoyDoor(url, "drone_105")
        request = helper.Request("drone_105", 105, "survey", "x500", url)
        answers: Dict[str, Any] = {}

        def ask() -> None:
            answers["drone_105"] = helper.register(door, request, 15, poll=0.05)

        worker = threading.Thread(target=ask, daemon=True)
        worker.start()
        asks = OnLoop(g.asks, loop)
        until(lambda: asks.answer("drone_105").status == 202, "drone_105 waits")
        accept = g.asks.accept("drone_105")
        asyncio.run_coroutine_threadsafe(accept, loop).result(5)
        worker.join(10)
        assert answers["drone_105"] == ACCEPTED
        # A drone that is not in the plan is refused, with the reasons.
        stranger = EnvoyDoor(url, "drone_109")
        with pytest.raises(requests.HTTPError) as refused:
            stranger.call(
                "POST",
                "/register",
                "survey",
                json={
                    "name": "drone_109",
                    "sysid": 109,
                    "group": "survey",
                    "model": "x500",
                },  # fmt: skip
            )
        body = refused.value.response.json()
        assert refused.value.response.status_code == 403
        assert "the plan has no slot drone_109" in body["reasons"]
    finally:
        server.should_exit = True
        thread.join(5)
        if not thread.is_alive():
            loop.close()


def test_the_onboard_script(tmp_path):
    """onboard.sh asks until the helper ends with 0, then stops; a drone
    that has the file asks nothing."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    calls = tmp_path / "calls"
    fakes = {
        # The helper: no accept at its first run, then an accept.
        "python3": f"""#!/bin/sh
echo "$@" >>{calls}
[ "$(wc -l <{calls})" -ge 2 ] || exit 1
echo '{{"state": "accepted"}}' >"$5"
""",
        "sleep": "#!/bin/sh\nexit 0\n",
    }
    for name, text in fakes.items():
        (bin_dir / name).write_text(text)
        (bin_dir / name).chmod(0o755)
    out = tmp_path / "accepted.json"
    environment = {"PATH": f"{bin_dir}:/usr/bin:/bin"}

    def onboard(*args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["bash", str(ONBOARD), *args],
            env=environment,
            capture_output=True,
            text=True,
            timeout=20,
        )

    result = onboard("drone_105", str(out))
    assert result.returncode == 0, result.stderr
    assert (
        calls.read_text().splitlines()
        == [f"-m client_drone.register drone_105 --out {out}"] * 2
    )
    assert json.loads(out.read_text()) == {"state": "accepted"}
    assert "Not accepted yet. Asking again..." in result.stdout
    result = onboard("drone_105", str(out))
    assert result.returncode == 0
    assert "drone_105 is accepted already" in result.stdout
    assert len(calls.read_text().splitlines()) == 2
    assert onboard().returncode == 1
