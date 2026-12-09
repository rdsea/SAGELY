"""Step J1 (doc/20261203-design-join-and-missions.md): the groups that the gcs
defines, the spares' slots, drones that join and leave at runtime, and opa's
data, which follows the fleet."""

import asyncio
import http.server
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import httpx
import pytest
from pymavlink.dialects.v20 import common as mavlink

from gcs.api import make_app
from gcs.config import Settings
from gcs.discovery import Clusters
from gcs.fleet import Drone, Fleet
from gcs.link import Link
from gcs.onboard import (
    GroupSettings,
    Onboarding,
    Refused,
    Slot,
    load_groups,
    load_slots,
)
from gcs.opa import OpaData
from gcs.registry import MOVE, Registry

PROJECT = Path(__file__).resolve().parent.parent

SLOTS = {
    "slots": [
        {
            "name": "drone_103",
            "sysid": 103,
            "group": "survey",
            "model": "x500_sagely_cam",
            "address": "10.43.1.103",
            "host": "ws1",
            "mavlink_port": 15103,
        },
        {
            "name": "drone_104",
            "sysid": 104,
            "group": "survey",
            "model": "x500_sagely_cam",
            "address": "10.43.1.104",
            "host": "ws1",
            "mavlink_port": 15104,
        },
        {
            "name": "drone_105",
            "sysid": 105,
            "group": "inspect",
            "model": "x500",
            "address": "10.43.1.105",
            "host": "ws1",
            "mavlink_port": 15105,
        },
    ]
}
SEED = {
    "groups": {
        "survey": {"max_drones": 3, "models": ["x500_sagely_cam"]},
        "inspect": {"max_drones": 1, "models": ["x500"]},
    }
}


def files(tmp_path: Path):
    slots, groups = tmp_path / "slots.json", tmp_path / "groups.json"
    slots.write_text(json.dumps(SLOTS))
    groups.write_text(json.dumps(SEED))
    return slots, groups


def ground(tmp_path: Path, db=":memory:"):
    """drone_101 and drone_102 of drones.json, in survey; the three slots."""
    fleet = Fleet(
        [
            Drone(name=f"drone_{n}", sysid=n, group="survey", address=f"10.43.1.{n}")
            for n in (101, 102)
        ]
    )
    registry = Registry(fleet, db)
    slots, groups = files(tmp_path)
    changes = []
    onboarding = Onboarding(
        fleet,
        registry,
        load_slots(slots),
        load_groups(groups),
        changed=lambda: changes.append(1),
    )
    return fleet, registry, onboarding, changes


def kinds(registry: Registry):
    return [(e["kind"], e["drone"], e["group"]) for e in registry.events()]


class Heartbeat:
    """What Fleet.update reads of PX4's HEARTBEAT."""

    type = mavlink.MAV_TYPE_QUADROTOR
    autopilot = mavlink.MAV_AUTOPILOT_PX4
    base_mode = 0
    custom_mode = 0
    system_status = 3

    def __init__(self, sysid: int) -> None:
        self.sysid = sysid

    def get_type(self) -> str:
        return "HEARTBEAT"

    def get_srcSystem(self) -> int:
        return self.sysid

    def get_srcComponent(self) -> int:
        return 1


# ------------------------------------------------------------------ the files


def test_the_files_of_generate(tmp_path):
    slots, groups = files(tmp_path)
    assert load_slots(slots)["drone_105"] == Slot(
        name="drone_105",
        sysid=105,
        group="inspect",
        model="x500",
        address="10.43.1.105",
        host="ws1",
        mavlink_port=15105,
    )
    assert load_groups(groups)["inspect"] == GroupSettings(
        max_drones=1, models=["x500"]
    )


@pytest.mark.parametrize(
    "text, message",
    [
        ('{"slot": []}', 'write {"slots": [...]}'),
        ('{"slots": [{"name": "drone_103"}]}', "slots[0]: write the keys"),
        (
            json.dumps({"slots": [SLOTS["slots"][0], SLOTS["slots"][0]]}),
            "slot drone_103 is there twice",
        ),
        (
            json.dumps({"slots": [{**SLOTS["slots"][0], "sysid": 300}]}),
            "slots[0]: sysid: write a number from 1 to 255",
        ),
        (
            json.dumps({"slots": [{**SLOTS["slots"][0], "mavlink_port": 0}]}),
            "slots[0]: mavlink_port: write a port number",
        ),
    ],
)
def test_a_wrong_slots_file_says_where(tmp_path, text, message):
    path = tmp_path / "slots.json"
    path.write_text(text)
    with pytest.raises(
        ValueError, match=message.replace("[", r"\[").replace("(", r"\(")
    ):
        load_slots(path)


def test_a_wrong_groups_file_says_where(tmp_path):
    path = tmp_path / "groups.json"
    path.write_text('{"groups": {"survey": {"max_drones": -1, "models": ["x500"]}}}')
    with pytest.raises(ValueError, match="groups.survey.max_drones: Input should be"):
        load_groups(path)
    path.write_text('{"groups": {"survey": {"max_drones": 2, "models": []}}}')
    with pytest.raises(ValueError, match="groups.survey.models: List should have"):
        load_groups(path)
    path.write_text(
        '{"groups": {"survey": {"max_drones": 2, "models": ["x"], "a": 1}}}'
    )
    with pytest.raises(ValueError, match="groups.survey.a: Extra inputs"):
        load_groups(path)


# --------------------------------------------------------- join and leave


def test_a_spare_joins_and_leaves(tmp_path):
    fleet, registry, onboarding, changes = ground(tmp_path)
    # Before it joins, its MAVLink counts for nothing.
    fleet.update(Heartbeat(103))
    assert fleet.get("drone_103") is None and fleet.unknown == {103}

    drone = onboarding.admit("drone_103")
    assert (drone.name, drone.sysid, drone.group, drone.address) == (
        "drone_103",
        103,
        "survey",
        "10.43.1.103",
    )
    assert [d.name for d in fleet.group("survey")] == [
        "drone_101",
        "drone_102",
        "drone_103",
    ]
    assert fleet.unknown == set()
    fleet.update(Heartbeat(103))
    assert fleet.connected(drone)
    assert changes == [1]  # opa's data must follow
    assert ("admitted", "drone_103", "survey") in kinds(registry)
    assert [(s["name"], s["joined"]) for s in onboarding.slots_view()] == [
        ("drone_103", True),
        ("drone_104", False),
        ("drone_105", False),
    ]

    with pytest.raises(Refused, match="drone_103 has joined already"):
        onboarding.admit("drone_103")
    with pytest.raises(KeyError):
        onboarding.admit("drone_199")

    # It leads its group, has a command waiting, then leaves.
    registry.notify_leader("drone_103", "survey")
    registry.add_command(MOVE, {"new_group_id": "x"}, drone="drone_103")
    left = onboarding.remove("drone_103")
    assert left.name == "drone_103" and fleet.get("drone_103") is None
    assert registry.leader("survey") is None
    assert registry.commands("drone_103", MOVE) == []
    assert ("left", "drone_103", "survey") in kinds(registry)
    assert changes == [1, 1]
    fleet.update(Heartbeat(103))
    assert fleet.unknown == {103}  # ignored again
    # Its slot is free: it may join again.
    assert onboarding.admit("drone_103").name == "drone_103"


def test_the_group_decides(tmp_path):
    """The gcs checks the group's room, its models, and twins."""
    fleet, registry, onboarding, changes = ground(tmp_path)
    onboarding.admit("drone_103")
    with pytest.raises(Refused) as refused:
        onboarding.admit("drone_104")  # survey holds 3
    assert refused.value.reasons == ["group survey is full: 3 of 3 drones"]
    with pytest.raises(Refused) as refused:
        onboarding.admit("drone_104", "inspect")
    assert refused.value.reasons == ["group inspect takes x500, not x500_sagely_cam"]
    with pytest.raises(Refused) as refused:
        onboarding.admit("drone_104", "nowhere")
    assert refused.value.reasons == [
        "the gcs has no group nowhere; define it first: PUT /groups/nowhere/settings"
    ]
    assert ("refused", "drone_104", "survey") in kinds(registry)

    # You define a group, and the spare joins it rather than its own.
    onboarding.set_settings(
        "relay", GroupSettings(max_drones=2, models=["x500_sagely_cam"])
    )
    drone = onboarding.admit("drone_104", "relay")
    assert drone.group == "relay"
    events = registry.events()
    assert (events[-1]["kind"], events[-1]["detail"]) == (
        "admitted",
        {"planned": "survey"},
    )
    assert [e["kind"] for e in events].count("group_settings") == 1

    # A drone of drones.json stays.
    with pytest.raises(Refused, match="drone_101 is in drones.json"):
        onboarding.remove("drone_101")
    assert fleet.get("drone_101") is not None


def test_a_twin_is_refused(tmp_path):
    fleet, registry, onboarding, changes = ground(tmp_path)
    fleet.add(Drone(name="other", sysid=105, group="inspect", address="10.43.1.9"))
    with pytest.raises(Refused) as refused:
        onboarding.admit("drone_105")
    assert refused.value.reasons == [
        "group inspect is full: 1 of 1 drones",
        "other has the MAVLink ID 105 and the address 10.43.1.9; the slot wants "
        "105 and 10.43.1.105",
    ]


def test_the_gcs_keeps_its_groups_and_spares_when_it_restarts(tmp_path):
    db = tmp_path / "gcs.db"
    fleet, registry, onboarding, _ = ground(tmp_path, db)
    onboarding.set_settings(
        "survey", GroupSettings(max_drones=5, models=["x500_sagely_cam"])
    )
    onboarding.admit("drone_103")
    onboarding.admit("drone_105")
    registry.heartbeat("drone_103", "relay", "")  # its client moved it
    registry.close()

    fleet, registry, onboarding, _ = ground(tmp_path, db)
    assert [(d.name, d.group) for d in fleet.all()] == [
        ("drone_101", "survey"),
        ("drone_102", "survey"),
        ("drone_103", "relay"),
        ("drone_105", "inspect"),
    ]
    # Your settings win over generate's seed; the seed still fills in the rest.
    assert onboarding.settings("survey").max_drones == 5
    assert onboarding.settings("inspect").max_drones == 1
    registry.close()

    # A slot that a new generate no longer has: the spare does not come back.
    (tmp_path / "slots.json").write_text(json.dumps({"slots": SLOTS["slots"][:1]}))
    fleet = Fleet([])
    registry = Registry(fleet, db)
    Onboarding(fleet, registry, load_slots(tmp_path / "slots.json"), {})
    assert [d.name for d in fleet.all()] == ["drone_103"]
    assert registry.events()[-1]["kind"] == "left"
    assert registry.events()[-1]["detail"] == {"why": "no slot"}
    registry.close()


# ------------------------------------------------------- the operator door


def test_the_operator_door_admits_spares(tmp_path):
    async def scenario():
        fleet, registry, onboarding, _ = ground(tmp_path)
        link = Link(("127.0.0.1", 9), 250, fleet.update)  # not opened
        app = make_app(fleet, link, registry, Clusters([]), Settings(), onboarding)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://gcs"
        ) as http:
            slots = (await http.get("/slots")).json()
            assert [(s["name"], s["group"], s["joined"]) for s in slots] == [
                ("drone_103", "survey", False),
                ("drone_104", "survey", False),
                ("drone_105", "inspect", False),
            ]
            # inspect has no drone yet, but the gcs defines it.
            groups = {g["name"]: g for g in (await http.get("/groups")).json()}
            assert groups["inspect"]["members"] == []
            assert groups["inspect"]["settings"] == {
                "max_drones": 1,
                "models": ["x500"],
                "accept": "operator",
            }

            answer = await http.post("/slots/drone_105/admit")
            assert answer.status_code == 200, answer.text
            assert (answer.json()["name"], answer.json()["group"]) == (
                "drone_105",
                "inspect",
            )
            assert (await http.get("/drones/drone_105")).status_code == 200

            answer = await http.post("/slots/drone_105/admit")
            assert answer.status_code == 409
            assert answer.json() == {
                "detail": {"refused": ["drone_105 has joined already"]}
            }
            assert (await http.post("/slots/drone_199/admit")).status_code == 404
            answer = await http.post("/slots/drone_103/admit", json={"group": "a b"})
            assert answer.status_code == 422

            answer = await http.put(
                "/groups/relay/settings",
                json={"max_drones": 2, "models": ["x500_sagely_cam"]},
            )
            assert answer.status_code == 200
            assert answer.json()["settings"] == {
                "max_drones": 2,
                "models": ["x500_sagely_cam"],
                "accept": "operator",
            }
            assert (
                await http.put("/groups/relay/settings", json={"max_drones": 2})
            ).status_code == 422
            assert (
                await http.put(
                    "/groups/a%20b/settings", json={"max_drones": 2, "models": ["x"]}
                )
            ).status_code == 422
            answer = await http.post("/slots/drone_103/admit", json={"group": "relay"})
            assert answer.json()["group"] == "relay"
            assert (await http.get("/groups/relay")).json()["members"] == ["drone_103"]

            answer = await http.delete("/drones/drone_103")
            assert answer.json() == {"left": "drone_103", "group": "relay"}
            assert (await http.get("/drones/drone_103")).status_code == 404
            assert (await http.delete("/drones/drone_101")).status_code == 409
            assert (await http.delete("/drones/drone_199")).status_code == 404
            assert (await http.get("/health")).json()["opa"] is None

    asyncio.run(scenario())


# ------------------------------------------------------------- opa's data


class FakeOpa(http.server.BaseHTTPRequestHandler):
    """opa's PUT /v1/data/drones: keeps each body."""

    bodies: list = []

    def do_PUT(self) -> None:
        length = int(self.headers["Content-Length"])
        FakeOpa.bodies.append((self.path, json.loads(self.rfile.read(length))))
        self.send_response(204)
        self.end_headers()

    def log_message(self, *args) -> None:
        pass


def test_opa_gets_the_drones_at_start_and_on_each_change(tmp_path):
    async def scenario():
        FakeOpa.bodies = []
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeOpa)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            fleet, registry, onboarding, _ = ground(tmp_path)
            opa = OpaData(f"http://127.0.0.1:{server.server_port}", fleet, period=60)
            onboarding.changed = opa.changed
            task = asyncio.create_task(opa.run())
            await until(lambda: len(FakeOpa.bodies) == 1)
            path, body = FakeOpa.bodies[0]
            assert path == "/v1/data/drones"
            assert [d["name"] for d in body] == ["drone_101", "drone_102"]
            assert body[0] == {
                "name": "drone_101",
                "sysid": 101,
                "group": "survey",
                "address": "10.43.1.101",
                "stage": "active",
            }
            onboarding.admit("drone_105")  # no wait for the period
            await until(lambda: len(FakeOpa.bodies) == 2)
            assert [d["name"] for d in FakeOpa.bodies[1][1]] == [
                "drone_101",
                "drone_102",
                "drone_105",
            ]
            assert opa.view()["writes"] == 2 and opa.view()["error"] is None
            task.cancel()
        finally:
            server.shutdown()

        # No opa: the write fails, says why, and the next one tries again.
        closed = socket.socket()
        closed.bind(("127.0.0.1", 0))
        port = closed.getsockname()[1]
        opa = OpaData(f"http://127.0.0.1:{port}", fleet, timeout=0.5)
        assert await opa.write() is False
        assert "refused" in opa.view()["error"].lower()
        closed.close()

    asyncio.run(scenario())


async def until(condition, timeout: float = 3.0) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "timed out"
        await asyncio.sleep(0.02)


def test_the_settings_from_the_environment():
    settings = Settings.from_env(
        {
            "GCS_SLOTS": "/etc/gcs/onboard/slots.json",
            "GCS_GROUPS": "/etc/gcs/onboard/groups.json",
            "GCS_OPA": "http://127.0.0.1:8181/",
        }
    )
    assert settings.slots == Path("/etc/gcs/onboard/slots.json")
    assert settings.groups == Path("/etc/gcs/onboard/groups.json")
    assert settings.opa == "http://127.0.0.1:8181"
    for wrong in ("127.0.0.1:8181", "http://127.0.0.1", "http://opa:8181/v1/data"):
        with pytest.raises(ValueError, match="GCS_OPA"):
            Settings.from_env({"GCS_OPA": wrong})


# ---------------------------------- the gcs and a real opa, as in the ground


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def call(url: str, method: str = "GET", body=None):
    data = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(
        url, data=data, method=method, headers={"Content-Type": "application/json"}
    )
    try:
        with urllib.request.urlopen(request, timeout=2) as answer:
            text = answer.read()
            return answer.status, json.loads(text) if text else None
    except urllib.error.HTTPError as e:
        return e.code, None


def connection(source: str):
    """opa's input for a TCP connection to the uplink's way to a cluster."""
    peer = {"address": {"socketAddress": {"address": source, "portValue": 41000}}}
    ground = {
        "address": {"socketAddress": {"address": "10.43.255.1", "portValue": 9080}}
    }
    return {"input": {"attributes": {"source": peer, "destination": ground}}}


@pytest.mark.skipif(shutil.which("opa") is None, reason="needs the opa binary")
def test_an_admitted_spare_gets_through_opa(tmp_path):
    """J1's done-when, without Docker: opa starts with drones.json, as in the
    ground project; after an admit, opa lets the spare through, with no
    restart. An address that has not joined stays out."""
    drones = tmp_path / "drones.json"
    drones.write_text(
        json.dumps(
            {
                "drones": [
                    {
                        "name": "drone_101",
                        "sysid": 101,
                        "group": "survey",
                        "address": "10.43.1.101",
                    }
                ]
            }
        )
    )
    slots, groups = files(tmp_path)
    api = free_port()
    opa = subprocess.Popen(
        [
            "opa",
            "run",
            "--server",
            f"--addr=127.0.0.1:{api}",
            str(PROJECT / "policy" / "door.rego"),
            str(drones),
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    operator = free_port()
    gcs = subprocess.Popen(
        [sys.executable, "-m", "gcs"],
        env={
            **os.environ,
            "GCS_DRONES": str(drones),
            "GCS_DB": str(tmp_path / "gcs.db"),
            "GCS_ROUTER": f"127.0.0.1:{free_port()}",
            "GCS_OPERATOR": f"127.0.0.1:{operator}",
            "GCS_DOOR": f"127.0.0.1:{free_port()}",
            "GCS_SLOTS": str(slots),
            "GCS_GROUPS": str(groups),
            "GCS_OPA": f"http://127.0.0.1:{api}",
        },
        cwd=tmp_path,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    decide = f"http://127.0.0.1:{api}/v1/data/gcs/door/allow"
    try:
        deadline = time.monotonic() + 15
        while True:
            try:
                ready = call(f"http://127.0.0.1:{operator}/health")[0] == 200
                health = call(f"http://127.0.0.1:{operator}/health")[1]
                if ready and health["opa"]["writes"] >= 1:
                    break
            except OSError:
                pass
            assert gcs.poll() is None, gcs.communicate()[0]
            assert time.monotonic() < deadline, "the gcs did not write to opa"
            time.sleep(0.1)
        assert call(decide, "POST", connection("10.43.1.101"))[1] == {"result": True}
        assert call(decide, "POST", connection("10.43.1.105"))[1] == {"result": False}

        status, _ = call(f"http://127.0.0.1:{operator}/slots/drone_105/admit", "POST")
        assert status == 200
        deadline = time.monotonic() + 5
        while call(decide, "POST", connection("10.43.1.105"))[1] != {"result": True}:
            assert time.monotonic() < deadline, "opa did not get the spare"
            time.sleep(0.05)
        assert call(decide, "POST", connection("10.43.1.106"))[1] == {"result": False}

        status, _ = call(f"http://127.0.0.1:{operator}/drones/drone_105", "DELETE")
        assert status == 200
        deadline = time.monotonic() + 5
        while call(decide, "POST", connection("10.43.1.105"))[1] != {"result": False}:
            assert time.monotonic() < deadline, "opa kept the spare"
            time.sleep(0.05)
        gcs.send_signal(signal.SIGTERM)
        output, _ = gcs.communicate(timeout=10)
        assert gcs.returncode == 0, output
    finally:
        for process in (gcs, opa):
            if process.poll() is None:
                process.kill()
                process.communicate()
