"""The gcs, steps W5 and W6 (services design, 3.2, 6 and 10): the registry, the
drone door with the client's calls, the operator door's new parts, discovery,
the door's OPA policy, and both doors in one process. test_client.py runs the
client itself against the door."""

import asyncio
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import httpx
import pytest

from gcs import __version__
from gcs.api import make_app
from gcs.config import Settings
from gcs.discovery import Clusters
from gcs.door import make_door
from gcs.fleet import Drone, Fleet
from gcs.link import Link
from gcs.registry import MOVE, TASK, NotLeader, Registry

HERE = Path(__file__).resolve().parent
PROJECT = HERE.parent


class Clock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


def swarm(*groups: str, clock=None, db=":memory:"):
    """A fleet with drone_101, drone_102, ... in these groups, and its registry."""
    clock = clock or Clock()
    drones = [
        Drone(
            name=f"drone_{101 + i}",
            sysid=101 + i,
            group=g,
            address=f"10.43.1.{101 + i}",
        )
        for i, g in enumerate(groups)
    ]
    fleet = Fleet(drones, clock=clock)
    return clock, fleet, Registry(fleet, db, lost_after=6.0, leader_timeout=15.0)


def kinds(registry: Registry, after: int = 0):
    return [(e["kind"], e["drone"], e["group"]) for e in registry.events(after)]


def last_event(registry: Registry) -> int:
    events = registry.events(0, 1000)
    return events[-1]["id"] if events else 0


# ------------------------------------------------------------- the registry


def test_a_new_leader_keeps_the_counter():
    _, _, registry = swarm("survey", "survey")
    registry.notify_leader("drone_101", "survey")
    registry.update_counter("drone_101", "survey", 7)
    registry.notify_leader("drone_102", "survey")
    # The edge's context_management set it back to 0 here.
    assert (registry.leader("survey"), registry.counter("survey")) == ("drone_102", 7)
    assert kinds(registry) == [
        ("gcs_started", None, None),
        ("leader", "drone_101", "survey"),
        ("leader", "drone_102", "survey"),
    ]
    assert registry.events()[2]["detail"] == {"before": "drone_101"}


def test_only_the_leader_updates_the_counter():
    _, _, registry = swarm("survey", "survey")
    registry.notify_leader("drone_101", "survey")
    with pytest.raises(
        NotLeader, match="drone_102 does not lead group survey; drone_101"
    ):
        registry.update_counter("drone_102", "survey", 99)
    registry.update_counter("drone_101", "survey", 1)
    assert registry.counter("survey") == 1
    assert (registry.counter("other"), registry.leader("other")) == (0, None)


def test_a_leader_that_the_registry_missed_is_taken():
    clock, _, registry = swarm("survey", "survey")
    # Its notify-leader was lost, or the gcs restarted: its heartbeat is enough.
    assert registry.heartbeat("drone_101", "survey", "drone_101") is True
    assert registry.leader("survey") == "drone_101"
    # Another drone that claims the group while the leader lives is not taken.
    registry.heard("drone_101")
    assert registry.heartbeat("drone_102", "survey", "drone_102") is False
    with pytest.raises(NotLeader):
        registry.update_counter("drone_102", "survey", 5)
    # A follower's heartbeat (W6) names its leader: it only shows that it lives.
    assert registry.heartbeat("drone_102", "survey", "drone_101") is False
    # Once the leader is silent for leader_timeout, the claim is taken.
    clock.now += 16
    registry.update_counter("drone_102", "survey", 5)
    assert (registry.leader("survey"), registry.counter("survey")) == ("drone_102", 5)


def test_a_leader_that_names_another_has_stepped_down():
    _, _, registry = swarm("survey", "survey")
    registry.notify_leader("drone_101", "survey")
    registry.heard("drone_101")
    start = last_event(registry)
    # drone_101 lost its lease in etcd, and calls on as a follower. drone_102
    # won, but its notify-leader was lost.
    assert registry.heartbeat("drone_101", "survey", "drone_102") is False
    assert registry.leader("survey") is None
    assert registry.heartbeat("drone_102", "survey", "drone_102") is True
    assert registry.leader("survey") == "drone_102"
    assert kinds(registry, start) == [
        ("leader", None, "survey"),
        ("leader", "drone_102", "survey"),
    ]
    # A follower that names nobody (it has not read the leader yet) changes
    # nothing, and neither does a late heartbeat of the old leader.
    assert registry.heartbeat("drone_101", "survey", "") is False
    assert registry.heartbeat("drone_103", "survey", "drone_101") is False
    assert registry.leader("survey") == "drone_102"


def test_a_late_counter_update_does_not_move_a_drone_back():
    """An update that was on its way when the leader moved names the group it
    left (W6). The heartbeats say where a drone is."""
    _, fleet, registry = swarm("survey", "survey")
    registry.notify_leader("drone_101", "survey")
    registry.update_counter("drone_101", "survey", 3)
    assert registry.heartbeat("drone_101", "relay", "drone_101") is True
    start = last_event(registry)
    with pytest.raises(NotLeader, match="is in group relay"):
        registry.update_counter("drone_101", "survey", 4)
    assert fleet.get("drone_101").group == "relay"
    assert registry.leader("relay") == "drone_101"
    assert registry.leader("survey") is None
    assert registry.counter("survey") == 3
    assert kinds(registry, start) == []


def test_a_moved_drone_reads_the_commands_of_its_new_group_at_once():
    """The door takes the group from the call's header. Right after a move,
    it is ahead of the registry's record until the next heartbeat (W6)."""

    async def scenario():
        _, fleet, registry = swarm("survey", "survey")
        registry.add_command(TASK, {"counter_increment": 2}, group="survey")
        registry.add_command(TASK, {"counter_increment": 7}, group="relay")
        url = "/get-command/drone_102/change-task-parameter"
        async with door_client(registry) as http:
            before = await http.get(url, headers=as_drone("drone_102"))
            after = await http.get(url, headers=as_drone("drone_102", "relay"))
            assert [json.loads(c) for c in before.json()["command"]] == [
                {"counter_increment": 2}
            ]
            assert [json.loads(c) for c in after.json()["command"]] == [
                {"counter_increment": 7}
            ]
            assert fleet.get("drone_102").group == "survey"  # reading moves nothing
            # The group's stay: the delete answers 200, and removes nothing.
            moved = as_drone("drone_102", "relay")
            assert (await http.delete(url, headers=moved)).status_code == 200
            assert registry.task_parameters("relay") == {"counter_increment": 7}
            # Without a group in the header, the registry's record counts.
            answer = await http.get(url, headers={"Authorization": "Basic drone_102:"})
            assert answer.json() == before.json()

    asyncio.run(scenario())


def test_a_drone_that_moves_leaves_its_old_group_without_a_leader():
    _, fleet, registry = swarm("survey", "survey")
    registry.notify_leader("drone_101", "survey")
    start = last_event(registry)
    registry.notify_leader("drone_101", "relay")
    assert fleet.get("drone_101").group == "relay"
    assert (registry.leader("survey"), registry.leader("relay")) == (None, "drone_101")
    assert kinds(registry, start) == [
        ("group", "drone_101", "relay"),
        ("leader", None, "survey"),
        ("leader", "drone_101", "relay"),
    ]
    assert registry.group_names() == ["relay", "survey"]


def test_a_drones_command_waits_for_it_and_a_groups_stays_for_every_member():
    _, _, registry = swarm("survey", "survey", "relay")
    registry.notify_leader("drone_101", "survey")
    registry.add_command(MOVE, {"new_group_id": "relay"}, drone="drone_102")
    registry.add_command(MOVE, {"new_group_id": "other"}, drone="drone_102")  # replaces
    registry.add_command(TASK, {"counter_increment": 2}, group="survey")
    registry.add_command(TASK, {"counter_increment": 3}, group="survey")  # replaces
    assert registry.commands("drone_102", MOVE) == ['{"new_group_id": "other"}']
    assert registry.commands("drone_101", MOVE) == []
    # The group's task parameters are for every member, leader or not (W6).
    for drone in ("drone_101", "drone_102"):
        assert registry.commands(drone, TASK) == ['{"counter_increment": 3}']
    assert registry.commands("drone_103", TASK) == []  # in another group
    assert registry.task_parameters("survey") == {"counter_increment": 3}
    # A drone's command goes once it has run it; its group's stays.
    assert registry.delete_commands("drone_102", MOVE) == 1
    assert registry.delete_commands("drone_102", MOVE) == 0
    assert registry.delete_commands("drone_102", TASK) == 1
    assert registry.commands("drone_102", TASK) == ['{"counter_increment": 3}']
    # A drone that joins the group later reads them too.
    registry.heartbeat("drone_103", "survey", "drone_101")
    assert registry.commands("drone_103", TASK) == ['{"counter_increment": 3}']
    with pytest.raises(ValueError):
        registry.add_command(MOVE, {}, drone="drone_101", group="survey")


def test_lost_back_and_a_lost_leader():
    clock, fleet, registry = swarm("survey", "survey")
    one, two = fleet.get("drone_101"), fleet.get("drone_102")
    start = last_event(registry)
    registry.check()
    assert kinds(registry, start) == []  # nothing heard yet
    one.seen = two.seen = clock.now  # their autopilots' HEARTBEATs
    registry.heard("drone_101")
    registry.notify_leader("drone_101", "survey")
    registry.check()
    assert kinds(registry, start) == [
        ("leader", "drone_101", "survey"),
        ("joined", "drone_101", "survey"),
        ("joined", "drone_102", "survey"),
    ]
    # drone_101 stops: no HEARTBEAT, no call. drone_102 goes on.
    start = last_event(registry)
    clock.now += 7
    two.seen = clock.now
    registry.check()
    assert kinds(registry, start) == [
        ("lost", "drone_101", "survey"),
        ("leader_lost", "drone_101", "survey"),
    ]
    assert registry.drone_view(one) == {
        "lost": True,
        "client_last_seen": 7.0,
        "leader": True,
    }
    view = registry.group_view("survey")
    assert (view["leader"], view["leader_lost"], view["leader_last_seen"]) == (
        "drone_101",
        True,
        7.0,
    )
    registry.check()  # once only
    assert len(registry.events(start)) == 2
    # It comes back.
    start = last_event(registry)
    one.seen = clock.now
    registry.heard("drone_101")
    registry.check()
    assert kinds(registry, start) == [
        ("leader_back", "drone_101", "survey"),
        ("back", "drone_101", "survey"),
    ]


def test_a_leader_whose_client_stops_is_lost_after_the_leader_timeout():
    clock, fleet, registry = swarm("survey")
    drone = fleet.get("drone_101")
    registry.notify_leader("drone_101", "survey")
    for _ in range(15):  # PX4 goes on, the client does not
        clock.now += 1
        drone.seen = clock.now
        registry.check()
    assert "leader_lost" not in [e["kind"] for e in registry.events()]
    clock.now += 1
    drone.seen = clock.now
    registry.check()
    assert kinds(registry)[-1] == ("leader_lost", "drone_101", "survey")
    assert registry.drone_view(drone)["lost"] is False


def test_the_state_outlives_a_restart(tmp_path):
    db = tmp_path / "gcs.db"
    clock, fleet, registry = swarm("survey", "survey", db=db)
    registry.notify_leader("drone_101", "survey")
    registry.update_counter("drone_101", "survey", 42)
    registry.notify_leader("drone_102", "relay")
    registry.add_command(TASK, {"counter_increment": 3}, group="survey")
    registry.close()

    clock, fleet, registry = swarm("survey", "survey", db=db)
    assert fleet.get("drone_102").group == "relay"  # not the group of drones.json
    assert (registry.leader("survey"), registry.counter("survey")) == ("drone_101", 42)
    assert registry.commands("drone_101", TASK) == ['{"counter_increment": 3}']
    # A leader from before the restart gets a full leader_timeout to call.
    assert registry.group_view("survey")["leader_lost"] is False
    assert [e["kind"] for e in registry.events()].count("gcs_started") == 2


# ----------------------------------------------------------- the drone door


def door_client(registry: Registry, clusters: Clusters = Clusters([])):
    transport = httpx.ASGITransport(app=make_door(registry, clusters))
    return httpx.AsyncClient(transport=transport, base_url="http://10.43.255.1:1342")


def as_drone(name: str, group: str = "survey"):
    # Not base64, as the edge's OPA policy expected.
    return {"Authorization": f"Basic {name}:{group}"}


def client_value(answer: dict, key: str):
    """How the client reads /get-counter and /get-leader: the edge answered
    some values as [value]."""
    value = answer[key]
    if isinstance(value, list) and len(value) == 1:
        return value[0]
    return value


def test_the_calls_of_the_client_before_w6():
    """The requests of the client before W6, as it sent them, with server_url
    the door. The client of W6 sends the same (member.py: Door)."""

    async def scenario():
        _, _, registry = swarm("survey", "survey")
        leader = as_drone("drone_101")
        body = {"leader_id": "drone_101", "group_id": "survey"}
        async with door_client(registry) as http:
            # wait_edge_alive: any 2xx before the group exists.
            answer = await http.get(
                "/get-counter", headers=leader, params={"group_id": "survey"}
            )
            assert answer.status_code == 200
            assert client_value(answer.json(), "counter") == 0
            # notify_edge_server
            answer = await http.post("/notify-leader", headers=leader, json=body)
            assert answer.status_code == 200
            # send_heartbeat
            answer = await http.post("/heartbeat", headers=leader, json=body)
            assert answer.json() == {
                "message": "Heartbeat received",
                "leader_id": "drone_101",
            }
            # update_counter: get, then post cur + increment
            for _ in range(3):
                answer = await http.get(
                    "/get-counter", headers=leader, params={"group_id": "survey"}
                )
                current = client_value(answer.json(), "counter")
                answer = await http.post(
                    "/update-counter",
                    headers=leader,
                    json={**body, "counter": current + 1},
                )
                assert answer.status_code == 200
            assert registry.counter("survey") == 3
            # get_leader
            answer = await http.get(
                "/get-leader", headers=leader, params={"group_id": "survey"}
            )
            assert client_value(answer.json(), "leader_id") == "drone_101"
            # poll_commands: read, run, delete. The group's task parameters
            # stay for every member (W6), so they come again, the same.
            registry.add_command(TASK, {"counter_increment": 2}, group="survey")
            url = "/get-command/drone_101/change-task-parameter"
            answer = await http.get(url, headers=leader)
            command = answer.json().get("command")
            assert json.loads(command[0]) == {"counter_increment": 2}
            assert (await http.delete(url, headers=leader)).status_code == 200
            assert (await http.get(url, headers=leader)).json() == {"command": command}
            # change-group-or-id: nothing waits; a delete of nothing is a 404
            url = "/get-command/drone_101/change-group-or-id"
            assert (await http.get(url, headers=leader)).json() == {"command": []}
            assert (await http.delete(url, headers=leader)).status_code == 404

    asyncio.run(scenario())


def test_the_door_refuses_what_a_drone_may_not_do():
    async def scenario():
        _, _, registry = swarm("survey", "survey")
        registry.notify_leader("drone_101", "survey")
        follower = as_drone("drone_102")
        async with door_client(registry) as http:
            for headers in (
                {},
                {"Authorization": "Bearer x"},
                {"Authorization": "Basic drone_102"},
            ):
                answer = await http.get(
                    "/get-counter", headers=headers, params={"group_id": "survey"}
                )
                assert answer.status_code == 401
            answer = await http.get(
                "/get-counter",
                headers=as_drone("drone_999"),
                params={"group_id": "survey"},
            )
            assert answer.status_code == 403
            # A drone names only itself as a leader, and counts only as the leader.
            claim = {"leader_id": "drone_101", "group_id": "survey"}
            assert (
                await http.post("/notify-leader", headers=follower, json=claim)
            ).status_code == 403
            assert (
                await http.post(
                    "/update-counter", headers=follower, json={**claim, "counter": 9}
                )
            ).status_code == 403
            own = {"leader_id": "drone_102", "group_id": "survey", "counter": 9}
            answer = await http.post("/update-counter", headers=follower, json=own)
            assert answer.status_code == 400
            assert registry.counter("survey") == 0
            # It reads only its own commands, of the two kinds.
            assert (
                await http.get(
                    "/get-command/drone_101/change-group-or-id", headers=follower
                )
            ).status_code == 403
            assert (
                await http.get("/get-command/drone_102/fly", headers=follower)
            ).status_code == 404
            assert (await http.get("/drones", headers=follower)).status_code == 404
            assert (await http.get("/docs", headers=follower)).status_code == 404
            # Bodies as the edge had them.
            assert (
                await http.post(
                    "/heartbeat", headers=follower, json={"group_id": "survey"}
                )
            ).status_code == 422

    asyncio.run(scenario())


def test_a_follower_is_seen_but_does_not_lead():
    async def scenario():
        clock, fleet, registry = swarm("survey", "survey")
        registry.notify_leader("drone_101", "survey")
        async with door_client(registry) as http:
            clock.now += 2
            answer = await http.post(
                "/heartbeat",
                headers=as_drone("drone_102"),
                json={"leader_id": "drone_101", "group_id": "survey"},
            )
        assert answer.json() == {
            "message": "Heartbeat received; not the leader",
            "leader_id": "drone_101",
        }
        assert registry.drone_view(fleet.get("drone_102")) == {
            "lost": False,
            "client_last_seen": 0.0,
            "leader": False,
        }

    asyncio.run(scenario())


def test_discovery_on_the_door():
    async def scenario():
        _, _, registry = swarm("survey")
        clusters = Clusters([("edge", "http://10.43.255.1:8080")])
        async with door_client(registry, clusters) as http:
            answer = await http.get("/services", headers=as_drone("drone_101"))
        assert answer.json() == {
            "clusters": {
                "edge": {
                    "url": "http://10.43.255.1:8080",
                    "answers": None,
                    "checked": None,
                }
            }
        }

    asyncio.run(scenario())


# ------------------------------------------------------- the operator door


def test_the_operator_door_shows_and_changes_the_groups():
    async def scenario():
        clock, fleet, registry = swarm("survey", "survey", "relay")
        registry.heard("drone_101")  # the door does this for every call
        registry.notify_leader("drone_101", "survey")
        registry.update_counter("drone_101", "survey", 4)
        link = Link(("127.0.0.1", 9), 250, fleet.update)  # not opened: no commands here
        app = make_app(fleet, link, registry, Clusters([]), Settings())
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://gcs"
        ) as http:
            drones = (await http.get("/drones")).json()
            assert [(d["name"], d["leader"], d["lost"]) for d in drones] == [
                ("drone_101", True, False),
                ("drone_102", False, True),
                ("drone_103", False, True),
            ]
            assert (await http.get("/groups")).json() == [
                {
                    "name": "relay",
                    "leader": None,
                    "leader_lost": False,
                    "leader_last_seen": None,
                    "counter": 0,
                    "task_parameters": None,
                    "members": ["drone_103"],
                    "settings": None,  # the gcs has none for it: no seed here
                },
                {
                    "name": "survey",
                    "leader": "drone_101",
                    "leader_lost": False,
                    "leader_last_seen": 0.0,
                    "counter": 4,
                    "task_parameters": None,
                    "members": ["drone_101", "drone_102"],
                    "settings": None,
                },
            ]
            assert (await http.get("/groups/nowhere")).status_code == 404

            answer = await http.post("/drones/drone_102/group", json={"group": "relay"})
            assert answer.status_code == 202
            assert answer.json() == {
                "queued": MOVE,
                "for": "drone_102",
                "command": {"new_group_id": "relay"},
            }
            assert registry.commands("drone_102", MOVE) == ['{"new_group_id": "relay"}']
            assert (
                await http.post("/drones/drone_102/group", json={"group": "survey"})
            ).status_code == 409
            assert (
                await http.post("/drones/drone_999/group", json={"group": "relay"})
            ).status_code == 404
            assert (
                await http.post("/drones/drone_102/group", json={"group": "a b"})
            ).status_code == 422

            answer = await http.post(
                "/groups/survey/task-parameters", json={"counter_increment": 2}
            )
            assert answer.status_code == 202
            assert answer.json()["for"] == "every member of survey"
            assert registry.commands("drone_102", TASK) == ['{"counter_increment": 2}']
            view = (await http.get("/groups/survey")).json()
            assert view["task_parameters"] == {"counter_increment": 2}
            assert (
                await http.post(
                    "/groups/nowhere/task-parameters", json={"counter_increment": 2}
                )
            ).status_code == 404
            assert (
                await http.post(
                    "/groups/survey/task-parameters", json={"counter_increment": -1}
                )
            ).status_code == 422

            events = (await http.get("/events")).json()
            assert [e["kind"] for e in events] == ["gcs_started", "leader"]
            assert (
                await http.get("/events", params={"after": events[0]["id"]})
            ).json() == events[1:]
            assert (await http.get("/events", params={"limit": 1})).json() == events[:1]
            assert (await http.get("/openapi.json")).json()["info"][
                "version"
            ] == __version__

    asyncio.run(scenario())


# --------------------------------------------------------------- discovery


def test_discovery_asks_each_gateway():
    async def scenario():
        async def gateway(reader, writer):  # Istio's gateway: 404 for "/"
            await reader.readline()
            writer.write(b"HTTP/1.1 404 Not Found\r\ncontent-length: 0\r\n\r\n")
            await writer.drain()
            writer.close()

        async def cut(reader, writer):  # the uplink, when it cannot reach the gateway
            writer.close()

        up = await asyncio.start_server(gateway, "127.0.0.1", 0)
        down = await asyncio.start_server(cut, "127.0.0.1", 0)
        closed = socket.socket()
        closed.bind(("127.0.0.1", 0))
        urls = [
            ("edge", f"http://127.0.0.1:{up.sockets[0].getsockname()[1]}"),
            ("cloud", f"http://127.0.0.1:{down.sockets[0].getsockname()[1]}"),
            ("other", f"http://127.0.0.1:{closed.getsockname()[1]}"),
        ]
        clock = Clock()
        clusters = Clusters(urls, timeout=1.0, clock=clock)
        assert clusters.view()["edge"]["answers"] is None
        await clusters.check()
        clock.now += 3
        view = clusters.view()
        assert {name: v["answers"] for name, v in view.items()} == {
            "edge": True,
            "cloud": False,
            "other": False,
        }
        assert view["edge"] == {"url": urls[0][1], "answers": True, "checked": 3.0}
        up.close()
        down.close()
        closed.close()

    asyncio.run(scenario())


# ---------------------------------------------------------------- the policy


@pytest.mark.skipif(shutil.which("opa") is None, reason="needs the opa binary")
def test_the_door_policy():
    result = subprocess.run(
        ["opa", "test", str(PROJECT / "policy")], capture_output=True, text=True
    )
    assert result.returncode == 0, result.stdout + result.stderr


# ------------------------------------------------------- one process, two doors


def free_port(kind=socket.SOCK_STREAM) -> int:
    with socket.socket(socket.AF_INET, kind) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def get(url: str, headers=None):
    request = urllib.request.Request(url, headers=headers or {})
    try:
        with urllib.request.urlopen(request, timeout=2) as answer:
            return answer.status, json.loads(answer.read())
    except urllib.error.HTTPError as e:
        return e.code, None


def test_python_m_gcs_serves_both_doors_and_stops_on_sigterm(tmp_path):
    drones = tmp_path / "drones.json"
    drones.write_text(
        json.dumps({"drones": [{"name": "drone_101", "sysid": 101, "group": "survey"}]})
    )
    operator, door = free_port(), free_port()
    env = {
        **os.environ,
        "GCS_DRONES": str(drones),
        "GCS_DB": str(tmp_path / "gcs.db"),
        "GCS_ROUTER": f"127.0.0.1:{free_port(socket.SOCK_DGRAM)}",
        "GCS_OPERATOR": f"127.0.0.1:{operator}",
        "GCS_DOOR": f"127.0.0.1:{door}",
    }
    process = subprocess.Popen(
        [sys.executable, "-m", "gcs"],
        env=env,
        cwd=tmp_path,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        deadline = time.monotonic() + 15
        while True:
            try:
                status, _ = get(f"http://127.0.0.1:{operator}/health")
                if status == 200:
                    status, body = get(
                        f"http://127.0.0.1:{door}/get-counter?group_id=survey",
                        as_drone("drone_101"),
                    )
                    if status == 200:
                        break
            except OSError:
                pass
            assert process.poll() is None, process.communicate()[0]
            assert time.monotonic() < deadline, "the doors did not open"
            time.sleep(0.1)
        assert body == {"counter": 0}
        # Each door serves its own paths only.
        assert get(f"http://127.0.0.1:{door}/drones")[0] == 404
        assert get(f"http://127.0.0.1:{operator}/get-counter?group_id=survey")[0] == 404
        process.send_signal(signal.SIGTERM)
        output, _ = process.communicate(timeout=10)
        assert process.returncode == 0, output
    finally:
        if process.poll() is None:
            process.kill()
            process.communicate()
