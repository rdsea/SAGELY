"""The drone's client, step W6 (services design, 7 and 10.4), against the real
drone door.

The client's package (swarm_simulation/src/client_drone) runs here without
ROS 2: client.py is only the node around member.py and election.py. etcd is
FakeEtcd below, with leases that expire in real time, as etcd's do. The door
runs in uvicorn on a free port, so the client's calls are real HTTP.

W6 is done when a follower moves to another group and both groups have a
leader, and when stopping a leader gives one new leader that the registry
follows. The tests below show both, and more.
"""

import asyncio
import json
import logging
import socket
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Dict, List, Optional, Tuple

import pytest
import uvicorn

from gcs.discovery import Clusters
from gcs.door import make_door
from gcs.fleet import Drone, Fleet
from gcs.registry import MOVE, TASK, Registry

CLIENT_PACKAGE = Path(__file__).resolve().parents[2] / "client_drone"
sys.path.insert(0, str(CLIENT_PACKAGE))

from client_drone.election import Election, leader_key  # noqa: E402
from client_drone.member import (  # noqa: E402
    Member,
    Settings,
    Uploads,
    group_key,
    load,
)

TTL = 1.2  # s; the drones use 6 (client.py), FakeEtcd takes any


# ------------------------------------------------------------------- etcd


class _Compare:
    """etcd3's transactions.create(key) == 0, and transactions.value(key) == v."""

    def __init__(self, target: str, key: str) -> None:
        self.target, self.key, self.value = target, key, None

    def __eq__(self, other):  # type: ignore[override]
        self.value = other
        return self


class _Transactions:
    def create(self, key):
        return _Compare("create", key)

    def value(self, key):
        return _Compare("value", key)

    def put(self, key, value, lease=None):
        return ("put", key, value, lease)

    def delete(self, key):
        return ("delete", key)


class FakeEtcd:
    """The etcd calls that the client makes, in memory. A lease expires
    `ttl` seconds after its last refresh, and takes its keys with it."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.keys: Dict[str, Tuple[str, Optional[int]]] = {}  # key -> (value, lease)
        self.leases: Dict[int, Tuple[float, float]] = {}  # id -> (ttl, expires)
        self.next_id = 1
        self.transactions = _Transactions()

    def _expire(self) -> None:
        now = time.monotonic()
        for lease, (_, expires) in list(self.leases.items()):
            if expires <= now:
                self._drop_lease(lease)

    def _drop_lease(self, lease: int) -> None:
        self.leases.pop(lease, None)
        for key, (_, owner) in list(self.keys.items()):
            if owner == lease:
                del self.keys[key]

    def get(self, key):
        with self.lock:
            self._expire()
            if key not in self.keys:
                return None, None
            value, lease = self.keys[key]
            return value.encode(), SimpleNamespace(lease_id=lease)

    def put(self, key, value, lease=None):
        with self.lock:
            self._expire()
            self.keys[key] = (value, None if lease is None else lease.id)

    def lease(self, ttl):
        with self.lock:
            lease, self.next_id = self.next_id, self.next_id + 1
            self.leases[lease] = (ttl, time.monotonic() + ttl)
            return SimpleNamespace(
                id=lease,
                refresh=lambda: self._refresh(lease),
                revoke=lambda: self._revoke(lease),
            )

    def _refresh(self, lease: int):
        with self.lock:
            self._expire()
            if lease not in self.leases:
                return [SimpleNamespace(ID=lease, TTL=0)]  # as etcd answers
            ttl, _ = self.leases[lease]
            self.leases[lease] = (ttl, time.monotonic() + ttl)
            return [SimpleNamespace(ID=lease, TTL=ttl)]

    def _revoke(self, lease: int) -> None:
        with self.lock:
            self._drop_lease(lease)

    def transaction(self, compare, success=None, failure=None):
        with self.lock:
            self._expire()
            ok = all(self._holds(c) for c in compare)
            for op in (success if ok else failure) or []:
                if op[0] == "put":
                    _, key, value, lease = op
                    self.keys[key] = (value, None if lease is None else lease.id)
                else:
                    self.keys.pop(op[1], None)
            return ok, []

    def _holds(self, c: _Compare) -> bool:
        if c.target == "create":  # create_revision is 0 only for a missing key
            return (c.key not in self.keys) == (c.value == 0)
        held = self.keys.get(c.key)
        return held is not None and held[0] == c.value

    def leader(self, group: str) -> Optional[str]:
        value, _ = self.get(leader_key(group))
        return None if value is None else value.decode()


class Link:
    """One drone's way to etcd. A test can cut it: then every call fails, as
    when the drone loses the etcd majority."""

    def __init__(self, etcd: FakeEtcd) -> None:
        self.etcd = etcd
        self.cut = False
        self.transactions = etcd.transactions

    def _check(self) -> None:
        if self.cut:
            raise ConnectionError("etcd: the link is cut")

    def get(self, key):
        self._check()
        return self.etcd.get(key)

    def put(self, key, value, lease=None):
        self._check()
        return self.etcd.put(key, value, lease)

    def transaction(self, compare, success=None, failure=None):
        self._check()
        return self.etcd.transaction(compare, success, failure)

    def lease(self, ttl):
        self._check()
        inner = self.etcd.lease(ttl)

        def refresh():
            self._check()
            return inner.refresh()

        def revoke():
            self._check()
            return inner.revoke()

        return SimpleNamespace(id=inner.id, refresh=refresh, revoke=revoke)


# ---------------------------------------------------------- the ground side


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def until(condition, what: str, timeout: float = 6.0) -> float:
    """Wait until condition() holds; returns how long it took."""
    start = time.monotonic()
    while not condition():
        assert time.monotonic() - start < timeout, f"not within {timeout} s: {what}"
        time.sleep(0.02)
    return time.monotonic() - start


class OnLoop:
    """The registry's methods, run on the door's event loop. The gcs uses
    the registry's SQLite connection from that thread only; Python's sqlite3
    refuses two threads at once on one connection."""

    def __init__(self, target: Registry, loop: asyncio.AbstractEventLoop) -> None:
        self._target, self._loop = target, loop

    def __getattr__(self, name: str):
        value = getattr(self._target, name)
        if not callable(value):
            return value

        def call(*args, **kwargs):
            async def run():
                return value(*args, **kwargs)

            return asyncio.run_coroutine_threadsafe(run(), self._loop).result(5)

        return call


class Ground:
    """The registry behind the drone door, served on 127.0.0.1, and the
    swarm's etcd."""

    def __init__(self, names: List[str], clusters: Optional[Clusters] = None) -> None:
        drones = [
            Drone(name=n, sysid=101 + i, group="survey", address=f"10.43.1.{101 + i}")
            for i, n in enumerate(names)
        ]
        self.fleet = Fleet(drones)
        registry = Registry(self.fleet)
        self.etcd = FakeEtcd()
        app = make_door(registry, clusters or Clusters([]))
        port = free_port()
        self.url = f"http://127.0.0.1:{port}"
        config = uvicorn.Config(
            app, host="127.0.0.1", port=port, log_level="warning", lifespan="off"
        )
        self.server = uvicorn.Server(config)
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(
            target=self.loop.run_until_complete,
            args=(self.server.serve(),),
            daemon=True,
        )
        self.thread.start()
        until(lambda: self.server.started, "the door opens")
        self.registry = OnLoop(registry, self.loop)
        self.members: Dict[str, Member] = {}
        self.links: Dict[str, Link] = {}

    def member(self, name: str, group: str = "survey", **periods) -> Member:
        settings = Settings(
            name=name,
            group=group,
            server_url=self.url,
            **{
                "ttl": TTL,
                "tick": 0.05,
                "heartbeat": 0.2,
                "commands": 0.2,
                "counter": 0.2,
                "discovery": 0.2,
                **periods,
            },
        )
        link = self.links[name] = Link(self.etcd)
        member = self.members[name] = Member(settings, link)
        return member

    def start(self, *names: str, **periods) -> List[Member]:
        members = [self.member(n, **periods) for n in names]
        for m in members:
            m.start()
        return members

    def leaders(self, group: str = "survey") -> List[str]:
        return [
            name
            for name, m in self.members.items()
            if m.leading and m.group == group and not m._stop.is_set()
        ]

    def settled(self, group: str = "survey") -> Optional[str]:
        """The leader when etcd, the members and the registry agree on one."""
        leaders = self.leaders(group)
        if len(leaders) != 1:
            return None
        leader = leaders[0]
        if self.etcd.leader(group) != leader or self.registry.leader(group) != leader:
            return None
        return leader

    def close(self) -> None:
        for m in self.members.values():
            m.stop()
        self.server.should_exit = True
        self.thread.join(5)
        if not self.thread.is_alive():
            self.loop.close()


@pytest.fixture
def ground():
    grounds: List[Ground] = []

    def make(names=("drone_101", "drone_102", "drone_103", "drone_104"), **kw):
        g = Ground(list(names), **kw)
        grounds.append(g)
        return g

    yield make
    for g in grounds:
        g.close()


class Watch:
    """Samples every 5 ms how many running members lead each group."""

    def __init__(self, ground: Ground) -> None:
        self.ground = ground
        self.most: Dict[str, int] = {}
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self) -> None:
        while not self._stop.is_set():
            for group in ("survey", "relay"):
                n = len(self.ground.leaders(group))
                self.most[group] = max(self.most.get(group, 0), n)
            time.sleep(0.005)

    def stop(self) -> Dict[str, int]:
        self._stop.set()
        self._thread.join()
        return self.most


# ------------------------------------------------------------------ W6 done


def test_one_leader_every_drone_calls_and_the_counter_grows(ground):
    g = ground()
    g.start("drone_101", "drone_102", "drone_103", "drone_104")
    until(lambda: g.settled() is not None, "one leader in etcd and in the registry")
    leader = g.settled()
    until(lambda: g.registry.counter("survey") >= 3, "the leader counts")
    # Every drone calls now (heartbeats, commands), not only the leader.
    seen = g.registry.client_seen
    assert all(time.monotonic() - seen[name] < 1.0 for name in g.members)
    view = g.registry.group_view("survey")
    assert (view["leader"], view["leader_lost"]) == (leader, False)


def test_a_moved_follower_leads_its_new_group_and_both_groups_keep_a_leader(ground):
    g = ground()
    g.start("drone_101", "drone_102", "drone_103", "drone_104")
    until(lambda: g.settled() is not None, "a leader of survey")
    leader = g.settled()
    follower = next(n for n in g.members if n != leader)
    watch = Watch(g)
    # What the operator door's POST /drones/{name}/group queues.
    g.registry.add_command(MOVE, {"new_group_id": "relay"}, drone=follower)
    until(lambda: g.settled("relay") == follower, f"{follower} leads relay")
    assert g.settled("survey") == leader  # the old group keeps its leader
    assert g.fleet.get(follower).group == "relay"
    assert g.registry.commands(follower, MOVE) == []  # done and deleted
    assert json.loads(g.etcd.get(group_key(follower))[0]) == {
        "group": "relay",
        "from": "survey",
    }
    assert watch.stop() == {"survey": 1, "relay": 1}


def test_a_moved_leader_hands_its_group_to_another(ground):
    g = ground()
    g.start("drone_101", "drone_102", "drone_103")
    until(lambda: g.settled() is not None, "a leader of survey")
    leader = g.settled()
    until(lambda: g.registry.counter("survey") >= 2, "the leader counts")
    g.registry.add_command(MOVE, {"new_group_id": "relay"}, drone=leader)
    until(lambda: g.settled("relay") == leader, f"{leader} leads relay")
    until(lambda: g.settled() not in (None, leader), "a new leader of survey")
    counted = g.registry.counter("survey")
    until(lambda: g.registry.counter("survey") > counted, "the new leader counts on")


def test_a_crashed_leader_is_replaced_after_its_lease(ground):
    g = ground()
    g.start("drone_101", "drone_102", "drone_103", "drone_104")
    until(lambda: g.settled() is not None, "a leader of survey")
    leader = g.settled()
    until(lambda: g.registry.counter("survey") >= 2, "the leader counts")
    counted = g.registry.counter("survey")
    g.members[leader].stop(resign=False)  # no revoke: the process died
    took = until(
        lambda: g.settled() not in (None, leader), "one new leader, in the registry too"
    )
    assert took < TTL + 1.0  # the lease, then one round
    assert g.registry.counter("survey") >= counted  # not back to 0
    until(lambda: g.registry.counter("survey") > counted, "the new leader counts on")


def test_a_clean_stop_hands_the_lead_over_at_once(ground):
    g = ground()
    g.start("drone_101", "drone_102", "drone_103")
    until(lambda: g.settled() is not None, "a leader of survey")
    leader = g.settled()
    g.members[leader].stop()  # SIGTERM: it resigns
    took = until(lambda: g.settled() not in (None, leader), "a new leader")
    assert took < TTL / 2  # no wait for the lease


def test_a_leader_cut_off_from_etcd_steps_down_before_another_wins(ground):
    g = ground()
    ttl = 2.0
    g.start("drone_101", "drone_102", "drone_103", ttl=ttl)
    until(lambda: g.settled() is not None, "a leader of survey")
    leader = g.settled()
    watch = Watch(g)
    g.links[leader].cut = True  # it still reaches the registry, but not etcd
    took = until(lambda: not g.members[leader].leading, f"{leader} steps down")
    assert took < ttl  # before its lease can expire
    until(lambda: g.settled() not in (None, leader), "a new leader", timeout=3 * ttl)
    new = g.settled()
    g.links[leader].cut = False
    time.sleep(ttl)  # it comes back as a follower
    assert g.settled() == new
    assert watch.stop()["survey"] == 1  # never two leaders at once


def test_the_task_parameters_reach_every_member_and_a_new_leader(ground):
    g = ground()
    g.start("drone_101", "drone_102", "drone_103")
    until(lambda: g.settled() is not None, "a leader of survey")
    leader = g.settled()
    # What the operator door's POST /groups/survey/task-parameters sets.
    g.registry.add_command(TASK, {"counter_increment": 5}, group="survey")
    until(
        lambda: all(m.counter_increment == 5 for m in g.members.values()),
        "every member has the group's increment",
    )
    g.members[leader].stop()
    until(lambda: g.settled() not in (None, leader), "a new leader")
    start = g.registry.counter("survey")
    until(lambda: g.registry.counter("survey") >= start + 10, "it counts in fives")
    assert (g.registry.counter("survey") - start) % 5 == 0


def test_a_moved_drone_takes_the_task_parameters_of_its_new_group(ground):
    g = ground()
    g.start("drone_101", "drone_102", "drone_103")
    until(lambda: g.settled() is not None, "a leader of survey")
    g.registry.add_command(TASK, {"counter_increment": 5}, group="survey")
    until(
        lambda: all(m.counter_increment == 5 for m in g.members.values()),
        "survey's increment on every member",
    )
    mover = g.members["drone_103"]
    g.registry.add_command(MOVE, {"new_group_id": "relay"}, drone="drone_103")
    until(lambda: g.settled("relay") == "drone_103", "drone_103 leads relay")
    time.sleep(1.0)  # polls and heartbeats go on
    assert mover.counter_increment == 1  # relay has no parameters: the default
    g.registry.add_command(TASK, {"counter_increment": 7}, group="relay")
    until(lambda: mover.counter_increment == 7, "relay's increment")
    assert [g.members[n].counter_increment for n in ("drone_101", "drone_102")] == [
        5,
        5,
    ]


def test_a_move_outlives_a_restart_of_the_client_but_not_a_new_config(ground):
    g = ground()
    (member,) = g.start("drone_101")
    until(lambda: g.settled() == "drone_101", "drone_101 leads survey")
    g.registry.add_command(MOVE, {"new_group_id": "relay"}, drone="drone_101")
    until(lambda: g.settled("relay") == "drone_101", "drone_101 leads relay")
    member.stop()

    again = g.member("drone_101")  # client_config.yaml still says survey
    again.start()
    until(lambda: g.settled("relay") == "drone_101", "drone_101 is back in relay")
    again.stop()

    # A new client_config.yaml names another group: the old move no longer counts.
    other = g.member("drone_101", group="mapping")
    other.start()
    until(lambda: g.settled("mapping") == "drone_101", "drone_101 is in mapping")


# ----------------------------------------------------------- the election


def test_a_stale_leader_key_of_its_own_is_cleared():
    etcd = FakeEtcd()
    old = etcd.lease(60)  # the key of an earlier run of drone_101's client
    etcd.put(leader_key("survey"), "drone_101", lease=old)
    election = Election(etcd, "drone_101", ttl=TTL)
    assert election.step("survey") is True  # clears it, then wins, in one round
    assert etcd.keys[leader_key("survey")][1] == election.lease.id  # its new lease
    other = Election(etcd, "drone_102", ttl=TTL)
    assert other.step("survey") is False
    assert other.leader == "drone_101"


def test_one_campaign_wins():
    etcd = FakeEtcd()
    elections = [Election(etcd, f"drone_{n}", ttl=TTL) for n in range(101, 111)]
    barrier = threading.Barrier(len(elections))
    results: Dict[str, bool] = {}

    def campaign(e: Election) -> None:
        barrier.wait()
        results[e.name] = e.step("survey")

    threads = [threading.Thread(target=campaign, args=(e,)) for e in elections]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    winners = [name for name, won in results.items() if won]
    assert len(winners) == 1
    assert etcd.leader("survey") == winners[0]


# ------------------------------------------------------- uploads, config


class Gateway(BaseHTTPRequestHandler):
    """The edge's gateway, as far as the uploads see it."""

    seen: List[Dict[str, str]] = []

    def do_GET(self):  # discovery's probe: any status line answers
        self.send_response(404)
        self.end_headers()

    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        Gateway.seen.append(
            {
                "path": self.path,
                "authorization": self.headers.get("Authorization", ""),
                "timestamp": self.headers.get("Timestamp", ""),
                "field": str(b'name="file"' in body),
            }
        )
        answer = json.dumps({"label": "tench"}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(answer)))
        self.end_headers()
        self.wfile.write(answer)

    def log_message(self, *args):
        pass


def test_the_leader_uploads_to_the_cluster_that_discovery_names(
    ground, tmp_path, caplog
):
    gateway = ThreadingHTTPServer(("127.0.0.1", 0), Gateway)
    threading.Thread(target=gateway.serve_forever, daemon=True).start()
    Gateway.seen = []
    try:
        edge = f"http://127.0.0.1:{gateway.server_address[1]}"
        clusters = Clusters([("edge", edge)], timeout=1.0)
        asyncio.run(clusters.check())  # the gcs does this every 10 s
        g = ground(["drone_101", "drone_102"], clusters=clusters)
        for name in ("n01440764_tench_n01440764.jpg", "noise.txt"):
            (tmp_path / name).write_bytes(b"\xff\xd8 not really a jpeg")
        members = [g.member(n) for n in ("drone_101", "drone_102")]
        for m in members:
            m.settings.send_to = "edge"
            m.uploads = Uploads(str(tmp_path), rate=20)
        caplog.set_level(logging.INFO, logger="client_drone")
        for m in members:
            m.start()
        until(lambda: g.settled() is not None, "a leader")
        leader = g.settled()
        until(lambda: len(Gateway.seen) >= 3, "uploads reach the gateway")
        first = Gateway.seen[0]
        assert first["path"] == "/preprocessing"
        assert first["authorization"] == f"Basic {leader}:survey"
        assert first["timestamp"].isdigit() and first["field"] == "True"
        assert (
            "Response: {'label': 'tench'}, Synset ID: n01440764, Time: " in caplog.text
        )
    finally:
        gateway.shutdown()


def test_the_upload_url_without_discovery(ground):
    g = ground(["drone_101"])
    member = g.member("drone_101")
    work = threading.Event()
    member.settings.data_url = "http://10.43.255.1:8080/"  # registry: edge
    assert member._upload_url("survey", work) == "http://10.43.255.1:8080/preprocessing"
    member.settings.data_url = None  # an older config: the registry's server
    assert member._upload_url("survey", work) == f"{g.url}/preprocessing"


def test_waits_while_the_cluster_is_unknown(ground, caplog):
    g = ground(["drone_101"])
    member = g.member("drone_101")
    member.settings.send_to = "cloud"
    work = threading.Event()
    threading.Timer(0.5, work.set).start()
    caplog.set_level(logging.WARNING, logger="client_drone")
    assert member._upload_url("survey", work) is None
    assert "the registry knows no cluster cloud (it knows none)" in caplog.text
    assert caplog.text.count("waits to upload") == 1  # said once


def test_the_ros_node_runs_the_member_and_resigns_on_shutdown(
    ground, tmp_path, monkeypatch
):
    """client.py, with stand-ins for rclpy and etcd3: the drone image has the
    real ones, and this machine has neither."""
    g = ground(["drone_101", "drone_102"])
    config = tmp_path / "client_config.yaml"
    config.write_text(
        "drone_101:\n"
        "  device_id: drone_101\n"
        "  group_id: survey\n"
        f"  server_url: {g.url}\n"
        "  send_to: edge\n"
        f"  ds_path: {tmp_path}\n"
        "  rate: 1\n"
        "  etcd_host: 127.0.0.1:2379\n"
    )
    asked: Dict[str, object] = {}

    def etcd_client(host, port, timeout):
        asked.update(host=host, port=port, timeout=timeout)
        return Link(g.etcd)

    class ExternalShutdownException(Exception):
        pass

    params = {"yaml_file": str(config), "drone_id": "drone_101"}

    class Node:
        def __init__(self, name):
            self.values = {}

        def declare_parameter(self, name, default):
            self.values[name] = params.get(name, default)

        def get_parameter(self, name):
            value = SimpleNamespace(string_value=self.values[name])
            return SimpleNamespace(get_parameter_value=lambda: value)

        def get_logger(self):
            return logging.getLogger("rclpy")

        def destroy_node(self):
            pass

    def spin(node):
        until(
            lambda: (
                g.etcd.leader("survey") == g.registry.leader("survey") == "drone_101"
            ),
            "the node's drone leads, in etcd and in the registry",
        )
        raise ExternalShutdownException()  # what SIGTERM does to rclpy.spin

    stand_ins = {
        "etcd3": SimpleNamespace(client=etcd_client),
        "rclpy": SimpleNamespace(
            init=lambda args=None: None, spin=spin, try_shutdown=lambda: None
        ),
        "rclpy.node": SimpleNamespace(Node=Node),
        "rclpy.executors": SimpleNamespace(
            ExternalShutdownException=ExternalShutdownException
        ),
    }
    for name, module in stand_ins.items():
        monkeypatch.setitem(sys.modules, name, module)
    monkeypatch.delitem(sys.modules, "client_drone.client", raising=False)
    from client_drone import client

    assert client.main([]) == 0
    assert asked == {"host": "127.0.0.1", "port": 2379, "timeout": 1}
    assert g.etcd.leader("survey") is None  # it resigned on the way out
    params["drone_id"] = "drone_999"
    assert client.main([]) == 2  # no entry for it in the file


def test_load_reads_the_generated_client_config(tmp_path):
    path = tmp_path / "client_config.yaml"
    path.write_text(
        "drone_101:\n"
        "  device_id: drone_101\n"
        "  group_id: survey\n"
        "  server_url: http://10.43.255.1:1342/\n"
        "  send_to: edge\n"
        "  ds_path: /root/drone/src/data/val_images\n"
        "  rate: 2\n"
        "  etcd_host: 127.0.0.1:2379\n"
    )
    settings, etcd = load(str(path), "drone_101")
    assert (settings.name, settings.group, settings.server_url) == (
        "drone_101",
        "survey",
        "http://10.43.255.1:1342",
    )
    assert (settings.send_to, settings.data_url, settings.rate, etcd) == (
        "edge",
        None,
        2.0,
        "127.0.0.1:2379",
    )
    with pytest.raises(ValueError, match="no entry for drone 'drone_102'"):
        load(str(path), "drone_102")
    path.write_text("drone_101:\n  device_id: drone_101\n  rate: fast\n")
    with pytest.raises(ValueError, match="has no group_id, server_url, ds_path"):
        load(str(path), "drone_101")
