"""Step J2: spares that join the drones' etcd (gcs/etcd.py), the client's
etcdctl commands (client_drone/etcd_admin.py), and the spare's join helper
(client_drone/join.py).

etcdctl is FakeEtcdctl below: the member commands of etcdctl v3.6.0, with
their JSON and their error texts, on a cluster in memory. The last test runs
the real door in uvicorn, a member's real client, and the spare's helper.
"""

import asyncio
import json
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Tuple

import httpx
import pytest
import requests
import uvicorn

from gcs.discovery import Clusters
from gcs.door import make_door
from gcs.etcd import EtcdPlan, Joins, NotJoining, load_plan
from gcs.fleet import Drone, Fleet
from gcs.onboard import Slot
from gcs.registry import ETCD, Registry

# test_client puts the client's package on sys.path.
from test_client import FakeEtcd, Link, OnLoop, free_port, until  # isort: skip

from client_drone import join as join_helper  # noqa: E402
from client_drone.etcd_admin import (  # noqa: E402
    EtcdAdmin,
    EtcdctlError,
    NotReady,
    initial_cluster,
)
from client_drone.member import Door, Member, Settings  # noqa: E402

PEER = "http://10.43.1.{}:2380"
IN_SYNC = "etcdserver: can only promote a learner member which is in sync with leader"


class Clock:
    def __init__(self, now: float = 100.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def slot(n: int, group: str = "survey") -> Slot:
    return Slot(
        name=f"drone_{n}",
        sysid=n,
        group=group,
        model="x500",
        address=f"10.43.1.{n}",
        host="ws1",
        mavlink_port=15000 + n,
    )


class Setup:
    """drone_101 and drone_102 of drones.json start etcd; the spares
    drone_103 (survey) and drone_104 (inspect) join it."""

    def __init__(
        self,
        members: Tuple[str, ...] = ("drone_101", "drone_102"),
        db: str = ":memory:",
        **timeouts: float,
    ) -> None:
        self.clock, self.wall = Clock(), Clock(5000.0)
        drones = [
            Drone(name=f"drone_{n}", sysid=n, group="survey", address=f"10.43.1.{n}")
            for n in (101, 102)
        ]
        self.fleet = Fleet(drones, clock=self.clock)
        self.registry = Registry(self.fleet, db, lost_after=6.0, wall=self.wall)
        self.slots = {"drone_103": slot(103), "drone_104": slot(104, "inspect")}
        plan = EtcdPlan(members, ("drone_103", "drone_104"))
        self.joins = Joins(plan, self.fleet, self.registry, self.slots, **timeouts)

    def admit(self, n: int, group: Optional[str] = None) -> None:
        s = self.slots[f"drone_{n}"]
        drone = Drone(name=s.name, sysid=n, group=group or s.group, address=s.address)
        self.fleet.add(drone)
        self.registry.join(drone)

    def heard(self, *names: str) -> None:
        for name in names:
            self.registry.heard(name)

    def commands(self, name: str) -> List[Dict[str, Any]]:
        return [json.loads(c) for c in self.registry.commands(name, ETCD)]

    def state(self, name: str) -> Optional[str]:
        rows = [j for j in self.joins.view()["joins"] if j["drone"] == name]
        return rows[0]["state"] if rows else None

    def why(self, name: str) -> Optional[str]:
        return next(j["why"] for j in self.joins.view()["joins"] if j["drone"] == name)

    def etcd_events(self) -> List[Tuple[Optional[str], str]]:
        return [
            (e["drone"], e["detail"]["state"])
            for e in self.registry.events(0, 1000)
            if e["kind"] == "etcd"
        ]


CLUSTER = ",".join(f"drone_{n}={PEER.format(n)}" for n in (101, 102, 103))


def added(member_id: str = "8e9e05c52164694d", cluster: str = CLUSTER):
    return {"member_id": member_id, "cluster": cluster, "replaced": None}


# ---------------------------------------------------------------- the plan


def test_the_plan_file(tmp_path):
    path = tmp_path / "etcd.json"
    path.write_text(
        json.dumps(
            {"members": ["drone_101"], "spares": ["drone_103"], "peer_port": 2380}
        )
    )
    assert load_plan(path) == EtcdPlan(("drone_101",), ("drone_103",), 2380)
    for bad, says in [
        ({"members": [], "spares": []}, "write the keys"),
        ({"members": ["-x"], "spares": [], "peer_port": 2380}, "members: write a list"),
        ({"members": [], "spares": [1], "peer_port": 2380}, "spares: write a list"),
        ({"members": [], "spares": [], "peer_port": 0}, "peer_port"),
        (
            {"members": ["drone_103"], "spares": ["drone_103"], "peer_port": 2380},
            "drone_103: a member or a spare",
        ),
    ]:
        path.write_text(json.dumps(bad))
        with pytest.raises(ValueError, match=says):
            load_plan(path)


def test_the_plan_must_match_the_drones_and_the_slots():
    s = Setup()
    with pytest.raises(ValueError, match="drone_109 not in drones.json"):
        Joins(EtcdPlan(("drone_109",), ()), s.fleet, s.registry, s.slots)
    with pytest.raises(ValueError, match="drone_105 not in the slots"):
        Joins(EtcdPlan((), ("drone_105",)), s.fleet, s.registry, s.slots)


# ---------------------------------------------------------------- the joins


def test_a_spare_joins_as_a_learner_then_votes():
    s = Setup()
    s.admit(103)
    s.heard("drone_101")
    assert s.joins.ask("drone_103") == {
        "state": "waiting",
        "why": "drone_101 adds it as a learner",
    }
    assert s.commands("drone_101") == [
        {
            "id": "drone_103:1:add",
            "op": "add",
            "name": "drone_103",
            "peer_url": "http://10.43.1.103:2380",
        }
    ]
    assert s.joins.result("drone_101", {"id": "drone_103:1:add", "ok": True,
                                        "result": added()})  # fmt: skip
    # The answer that the spare's etcd starts with.
    assert s.joins.answer("drone_103") == {
        "state": "ready",
        "initial_cluster_state": "existing",
        "initial_cluster": CLUSTER,
        "group": "survey",
        "planned": "survey",
    }
    # The add went; the promote waits for the same member.
    [promote] = s.commands("drone_101")
    assert (promote["id"], promote["op"]) == ("drone_103:1:promote", "promote")
    # etcd refuses until the learner has caught up: the command stays.
    report = {"id": "drone_103:1:promote", "ok": False, "retry": True, "error": IN_SYNC}
    assert s.joins.result("drone_101", report)
    assert s.commands("drone_101") == [promote]
    assert s.why("drone_103") == f"promote on drone_101: {IN_SYNC}"
    report = {"id": "drone_103:1:promote", "ok": True, "result": {"done": "promoted"}}
    assert s.joins.result("drone_101", report)
    assert s.commands("drone_101") == []
    assert s.state("drone_103") == "voting"
    assert s.etcd_events() == [
        ("drone_103", "waiting"),
        ("drone_103", "learner"),
        ("drone_103", "voting"),
    ]
    # A drone that votes can add the next one.
    s.admit(104)
    s.heard("drone_103")
    s.clock.now += 7  # drone_101's client is lost
    s.heard("drone_103")
    s.joins.ask("drone_104")
    assert [c["op"] for c in s.commands("drone_103")] == ["add"]


def test_it_joins_the_group_that_you_chose():
    s = Setup()
    s.admit(103, group="inspect")
    s.heard("drone_101")
    s.joins.ask("drone_103")
    s.joins.result("drone_101", {"id": "drone_103:1:add", "ok": True,
                                 "result": added()})  # fmt: skip
    answer = s.joins.answer("drone_103")
    assert (answer["group"], answer["planned"]) == ("inspect", "survey")


def test_a_spare_waits_for_a_members_client():
    s = Setup()
    s.admit(103)
    assert s.joins.ask("drone_103") == {
        "state": "waiting",
        "why": "no member's client calls the gcs",
    }
    s.heard("drone_102")
    s.joins.advance()
    assert [c["op"] for c in s.commands("drone_102")] == ["add"]


def test_one_spare_joins_at_a_time():
    s = Setup()
    s.admit(103)
    s.admit(104)
    s.heard("drone_101")
    s.joins.ask("drone_103")
    assert s.joins.ask("drone_104") == {
        "state": "waiting",
        "why": "drone_103 joins first: etcd takes one learner at a time",
    }
    assert [c["name"] for c in s.commands("drone_101")] == ["drone_103"]
    s.joins.result("drone_101", {"id": "drone_103:1:add", "ok": True,
                                 "result": added()})  # fmt: skip
    assert s.state("drone_104") == "waiting"  # drone_103 is a learner still
    s.joins.result("drone_101", {"id": "drone_103:1:promote", "ok": True})
    # Not replaced: drone_104's add comes after.
    assert [(c["name"], c["op"]) for c in s.commands("drone_101")] == [
        ("drone_104", "add")
    ]


def test_a_learner_that_does_not_catch_up_fails_and_goes():
    s = Setup(learner_timeout=120.0)
    s.admit(103)
    s.heard("drone_101")
    s.joins.ask("drone_103")
    s.joins.result("drone_101", {"id": "drone_103:1:add", "ok": True,
                                 "result": added()})  # fmt: skip
    s.wall.now += 121
    s.heard("drone_101")
    s.joins.advance()
    assert s.joins.answer("drone_103") == {
        "state": "failed",
        "why": "the learner did not catch up within 120 s: is its etcd running?",
    }
    # A member removes the learner, which would block the next join.
    assert [c["op"] for c in s.commands("drone_101")] == ["remove"]
    s.joins.result("drone_101", {"id": "drone_103:1:remove", "ok": True})
    assert s.commands("drone_101") == []
    assert s.state("drone_103") == "failed"
    # The spare asks again: attempt 2.
    s.joins.ask("drone_103")
    assert [c["id"] for c in s.commands("drone_101")] == ["drone_103:2:add"]


def test_an_add_that_etcd_refuses_fails():
    s = Setup()
    s.admit(103)
    s.heard("drone_101")
    s.joins.ask("drone_103")
    error = "etcdserver: too many learner members in cluster"
    s.joins.result("drone_101", {"id": "drone_103:1:add", "ok": False, "error": error})
    assert s.joins.answer("drone_103") == {
        "state": "failed",
        "why": f"add on drone_101 failed: {error}",
    }


def test_an_add_whose_cluster_has_a_member_that_never_started_fails():
    s = Setup()
    s.admit(103)
    s.heard("drone_101")
    s.joins.ask("drone_103")
    cluster = CLUSTER + ",=http://10.43.1.109:2380"
    s.joins.result("drone_101", {"id": "drone_103:1:add", "ok": True,
                                 "result": added(cluster=cluster)})  # fmt: skip
    answer = s.joins.answer("drone_103")
    assert answer["state"] == "failed"
    assert "a member that never started (=http://10.43.1.109:2380)" in answer["why"]
    # The learner that the add made goes again.
    assert [c["op"] for c in s.commands("drone_101")] == ["remove"]


def test_a_command_moves_when_its_member_stops_calling():
    s = Setup()
    s.admit(103)
    s.heard("drone_101", "drone_102")
    s.clock.now += 1
    s.heard("drone_101")
    s.joins.ask("drone_103")
    assert [c["op"] for c in s.commands("drone_101")] == ["add"]
    s.clock.now += 6.5  # drone_101's client: 6.5 s; drone_102's: 7.5 s
    s.heard("drone_102")
    s.joins.advance()
    assert s.commands("drone_101") == []
    assert [c["id"] for c in s.commands("drone_102")] == ["drone_103:1:add"]
    # The old member's late result counts no more.
    assert not s.joins.result("drone_101", {"id": "drone_103:1:add", "ok": True,
                                            "result": added()})  # fmt: skip
    assert s.state("drone_103") == "adding"


def test_an_add_without_an_answer_goes_again():
    s = Setup(add_timeout=30.0)
    s.admit(103)
    s.heard("drone_101")
    s.joins.ask("drone_103")
    s.wall.now += 31
    s.heard("drone_101")  # its client calls, but does not run the command
    s.joins.advance()
    assert s.why("drone_103") == (
        "no answer from drone_101 within 30 s: does its client know etcd commands "
        "(J2)? Now drone_101"
    )
    assert [c["id"] for c in s.commands("drone_101")] == ["drone_103:1:add"]


def test_asking_again_starts_a_new_attempt():
    s = Setup()
    s.admit(103)
    s.heard("drone_101")
    s.joins.ask("drone_103")
    s.joins.ask("drone_103")  # e.g. the spare's container is new: no data
    assert [c["id"] for c in s.commands("drone_101")] == ["drone_103:2:add"]
    assert not s.joins.result("drone_101", {"id": "drone_103:1:add", "ok": True})


def test_with_no_first_members_the_first_spare_starts_the_cluster():
    s = Setup(members=())
    s.admit(103)
    s.admit(104)
    assert s.joins.ask("drone_103") == {
        "state": "ready",
        "initial_cluster_state": "new",
        "initial_cluster": "drone_103=http://10.43.1.103:2380",
        "group": "survey",
        "planned": "survey",
    }
    # The next one joins it, once drone_103's client calls.
    assert s.joins.ask("drone_104")["why"] == "no member's client calls the gcs"
    s.heard("drone_103")
    s.joins.advance()
    assert [c["op"] for c in s.commands("drone_103")] == ["add"]


def test_a_spare_that_leaves_leaves_etcd():
    s = Setup()
    s.admit(103)
    s.heard("drone_101")
    s.joins.ask("drone_103")
    s.joins.result("drone_101", {"id": "drone_103:1:add", "ok": True,
                                 "result": added()})  # fmt: skip
    s.joins.result("drone_101", {"id": "drone_103:1:promote", "ok": True})
    s.fleet.remove("drone_103")  # DELETE /drones/drone_103 (onboard.py)
    s.joins.leave("drone_103")
    assert s.state("drone_103") == "leaving"
    assert [(c["op"], c["name"]) for c in s.commands("drone_101")] == [
        ("remove", "drone_103")
    ]
    s.joins.result("drone_101", {"id": "drone_103:1:remove", "ok": True,
                                 "result": {"done": "removed"}})  # fmt: skip
    assert s.state("drone_103") is None
    assert s.etcd_events()[-2:] == [("drone_103", "leaving"), ("drone_103", "left")]


def test_a_spare_that_never_got_an_add_just_goes():
    s = Setup()
    s.admit(103)
    s.joins.ask("drone_103")  # no member calls: it waits
    s.joins.leave("drone_103")
    assert s.state("drone_103") is None
    assert s.commands("drone_101") == []


def test_only_a_spare_of_a_client_group_joins():
    s = Setup()
    with pytest.raises(NotJoining, match="drone_101 is not a spare"):
        s.joins.ask("drone_101")


def test_the_joins_outlive_a_restart(tmp_path):
    db = str(tmp_path / "gcs.db")
    s = Setup(db=db)
    s.admit(103)
    s.heard("drone_101")
    s.joins.ask("drone_103")
    s.joins.result("drone_101", {"id": "drone_103:1:add", "ok": True,
                                 "result": added()})  # fmt: skip
    s.registry.close()
    again = Setup(db=db)
    again.admit(103)
    assert again.joins.answer("drone_103")["initial_cluster"] == CLUSTER
    assert [c["op"] for c in again.commands("drone_101")] == ["promote"]


# ------------------------------------------------------------------ the door


def as_drone(name: str, group: str = "survey") -> Dict[str, str]:
    return {"Authorization": f"Basic {name}:{group}"}


def test_the_door_paths():
    async def scenario():
        s = Setup()
        s.admit(103)
        s.heard("drone_101")
        transport = httpx.ASGITransport(
            app=make_door(s.registry, Clusters([]), s.joins)
        )
        async with httpx.AsyncClient(
            transport=transport, base_url="http://10.43.255.1:1342"
        ) as http:
            answer = await http.post("/etcd/join", headers=as_drone("drone_103"))
            assert answer.status_code == 200, answer.text
            assert answer.json()["why"] == "drone_101 adds it as a learner"
            listed = await http.get(
                "/get-command/drone_101/etcd", headers=as_drone("drone_101")
            )
            [command] = [json.loads(c) for c in listed.json()["command"]]
            # A member posts a result in its own name only.
            report = {"id": command["id"], "ok": True, "result": added()}
            other = await http.post(
                "/command-result/drone_101", json=report, headers=as_drone("drone_102")
            )
            assert other.status_code == 403
            done = await http.post(
                "/command-result/drone_101", json=report, headers=as_drone("drone_101")
            )
            assert done.json() == {"taken": True}
            state = await http.get("/etcd/join", headers=as_drone("drone_103"))
            assert state.json()["state"] == "ready"
            # etcd commands go with their result, not with DELETE.
            gone = await http.delete(
                "/get-command/drone_101/etcd", headers=as_drone("drone_101")
            )
            assert gone.status_code == 404
            # A drone that is no spare of a client group.
            refused = await http.post("/etcd/join", headers=as_drone("drone_102"))
            assert refused.status_code == 409

    asyncio.run(scenario())


def test_without_a_plan_the_door_has_no_joins():
    async def scenario():
        s = Setup()
        transport = httpx.ASGITransport(app=make_door(s.registry, Clusters([])))
        async with httpx.AsyncClient(
            transport=transport, base_url="http://10.43.255.1:1342"
        ) as http:
            answer = await http.post("/etcd/join", headers=as_drone("drone_101"))
            assert answer.status_code == 404
            assert "no etcd plan" in answer.json()["detail"]

    asyncio.run(scenario())


# ------------------------------------------------------- etcdctl, in memory


class FakeEtcdctl:
    """etcdctl v3.6.0's member commands: -w json as json.Marshal writes the
    answers (ID a number; name, clientURLs and isLearner left out when
    empty), and errors on stderr with exit code 1."""

    def __init__(self, members: List[Tuple[str, str]]) -> None:
        self.members: Dict[int, Dict[str, Any]] = {}
        self.next_id = 0x8E9E05C52164694D
        for name, url in members:
            self._new(url, name)
        self.synced: set = set()  # learners that have caught up
        self.calls: List[List[str]] = []
        self.lock = threading.Lock()

    def _new(self, url: str, name: str = "") -> Dict[str, Any]:
        member: Dict[str, Any] = {"ID": self.next_id, "peerURLs": [url]}
        self.next_id += 0x1111
        if name:
            member.update(name=name, clientURLs=["http://127.0.0.1:2379"])
        else:
            member["isLearner"] = True
        self.members[member["ID"]] = member
        return member

    def start(self, url: str, name: str) -> None:
        """The learner's etcd started and caught up."""
        with self.lock:
            for member in self.members.values():
                if url in member["peerURLs"]:
                    member.update(name=name, clientURLs=["http://127.0.0.1:2379"])
            self.synced.add(url)

    def learners(self) -> List[str]:
        return [m.get("name", "") for m in self.members.values() if m.get("isLearner")]

    def voters(self) -> List[str]:
        return [m["name"] for m in self.members.values() if not m.get("isLearner")]

    def __call__(self, command, capture_output, text, timeout):
        assert capture_output and text and command[0] == "etcdctl"
        args = [a for a in command[1:] if not a.startswith("--")]
        args += [a for a in command[1:] if a.startswith("--peer-urls=")]
        assert command[1] == "--endpoints=http://127.0.0.1:2379"
        with self.lock:
            self.calls.append(args)
            self.last = list(command)
            return self._run(args)

    @staticmethod
    def _ok(out: str):
        return SimpleNamespace(returncode=0, stdout=out, stderr="")

    @staticmethod
    def _error(text: str):
        return SimpleNamespace(returncode=1, stdout="", stderr=f"Error: {text}\n")

    def _run(self, args: List[str]):
        header = {"cluster_id": 1, "member_id": 2, "raft_term": 3}
        if args[:2] == ["member", "list"]:
            assert args[2:4] == ["-w", "json"]
            listed = list(self.members.values())
            return self._ok(json.dumps({"header": header, "members": listed}))
        if args[:2] == ["member", "add"]:
            assert args[3:5] == ["-w", "json"] and "--learner" in self.last
            url = args[-1].split("=", 1)[1]
            if any(url in m["peerURLs"] for m in self.members.values()):
                return self._error("etcdserver: Peer URLs already exists")
            if self.learners():
                return self._error("etcdserver: too many learner members in cluster")
            member = self._new(url)
            listed = list(self.members.values())
            return self._ok(
                json.dumps({"header": header, "member": member, "members": listed})
            )
        member = self.members.get(int(args[2], 16))
        if member is None:
            return self._error("etcdserver: member not found")
        if args[:2] == ["member", "promote"]:
            if not member.get("isLearner"):
                return self._error("etcdserver: can only promote a learner member")
            if member["peerURLs"][0] not in self.synced:
                return self._error(IN_SYNC)
            del member["isLearner"]
            return self._ok(f"Member {args[2]} promoted in cluster 1\n")
        if args[:2] == ["member", "remove"]:
            del self.members[member["ID"]]
            return self._ok(f"Member {args[2]} removed from cluster 1\n")
        return self._error(f"unknown command {args}")


def first_two() -> FakeEtcdctl:
    return FakeEtcdctl(
        [("drone_101", PEER.format(101)), ("drone_102", PEER.format(102))]
    )


def test_etcdctl_add_then_promote():
    fake = first_two()
    admin = EtcdAdmin("etcdctl", run=fake)
    answer = admin.add("drone_103", PEER.format(103))
    new = fake.next_id - 0x1111
    assert answer == {
        "member_id": format(new, "x"),
        "cluster": CLUSTER,  # as etcdctl prints ETCD_INITIAL_CLUSTER
        "replaced": None,
    }
    assert fake.calls[1] == [
        "member", "add", "drone_103", "-w", "json", "--peer-urls=" + PEER.format(103)
    ]  # fmt: skip
    with pytest.raises(NotReady, match="in sync with leader"):
        admin.promote(PEER.format(103))
    fake.start(PEER.format(103), "drone_103")
    assert admin.promote(PEER.format(103)) == "promoted"
    assert admin.promote(PEER.format(103)) == "votes already"
    assert fake.voters() == ["drone_101", "drone_102", "drone_103"]
    assert admin.remove(PEER.format(103)) == "removed"
    assert admin.remove(PEER.format(103)) == "not a member"


def test_etcdctl_add_replaces_a_member_with_the_same_peer_url():
    fake = first_two()
    admin = EtcdAdmin("etcdctl", run=fake)
    first = admin.add("drone_103", PEER.format(103))
    again = admin.add("drone_103", PEER.format(103))  # e.g. the answer was lost
    assert again["replaced"] == first["member_id"]
    assert fake.learners() == [""] and len(fake.members) == 3


def test_etcdctl_errors():
    fake = first_two()
    admin = EtcdAdmin("etcdctl", run=fake)
    admin.add("drone_103", PEER.format(103))
    with pytest.raises(EtcdctlError, match="too many learner members") as e:
        admin.add("drone_104", PEER.format(104))
    assert not isinstance(e.value, NotReady)
    with pytest.raises(EtcdctlError, match="no member has the peer URL"):
        admin.promote(PEER.format(109))

    def missing(*args, **kwargs):
        raise FileNotFoundError("etcdctl")

    with pytest.raises(EtcdctlError, match="etcdctl: etcdctl"):
        EtcdAdmin("etcdctl", run=missing).members()


def test_initial_cluster_names_the_new_member():
    members = [
        {"ID": 1, "name": "drone_101", "peerURLs": [PEER.format(101)]},
        {"ID": 9, "peerURLs": [PEER.format(103)], "isLearner": True},
    ]
    assert initial_cluster(members, 9, "drone_103") == (
        f"drone_101={PEER.format(101)},drone_103={PEER.format(103)}"
    )


# ------------------------------------------------------- the join helper


class FakeDoor:
    """Door.call's answers, in turn."""

    name = "drone_103"

    def __init__(self, answers: List[Any]) -> None:
        self.answers = answers
        self.calls: List[str] = []

    def call(self, method: str, path: str, group: str, **kwargs: Any) -> Any:
        self.calls.append(f"{method} {path}")
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


def http_error(status: int):
    response = requests.Response()
    response.status_code = status
    return requests.HTTPError(response=response)


READY = {
    "state": "ready",
    "initial_cluster_state": "existing",
    "initial_cluster": CLUSTER,
    "group": "inspect",
    "planned": "survey",
}


def test_the_helper_waits_for_the_admit_then_for_the_answer():
    door = FakeDoor(
        [
            http_error(403),  # not admitted yet: opa refuses
            {"state": "waiting", "why": "drone_101 adds it as a learner"},
            {"state": "waiting", "why": "drone_101 adds it as a learner"},
            READY,
        ]
    )
    clock = Clock(0.0)
    line = join_helper.join(
        door, "survey", timeout=60, sleep=lambda s: None, clock=clock
    )
    assert line == f"existing {CLUSTER} inspect survey"
    assert door.calls == [
        "POST /etcd/join",
        "POST /etcd/join",  # asks again once let in
        "GET /etcd/join",
        "GET /etcd/join",
    ]


def test_the_helper_asks_again_after_a_failure():
    door = FakeDoor([{"state": "failed", "why": "x"}, READY])
    assert join_helper.join(door, "survey", 60, sleep=lambda s: None, clock=Clock())
    assert door.calls == ["POST /etcd/join", "POST /etcd/join"]


def test_the_helper_takes_only_a_clean_answer():
    bad = dict(READY, initial_cluster="drone_101=http://x; rm -rf /")
    assert join_helper.line(bad) is None
    assert join_helper.line(dict(READY, group="a b")) is None
    assert join_helper.line(dict(READY, initial_cluster_state="old")) is None
    assert join_helper.line(READY) == f"existing {CLUSTER} inspect survey"


def test_the_helper_gives_up_when_the_time_is_up():
    clock = Clock(0.0)

    def sleep(seconds: float) -> None:
        clock.now += seconds

    door = FakeDoor([{"state": "waiting", "why": "x"}] * 10)
    assert join_helper.join(door, "survey", timeout=5, sleep=sleep, clock=clock) is None


# ------------------------------------------- the real door, client and helper


class Ground:
    """The door with its joins in uvicorn, which advance every 50 ms."""

    def __init__(self) -> None:
        drones = [
            Drone(name=f"drone_{n}", sysid=n, group="survey", address=f"10.43.1.{n}")
            for n in (101, 102)
        ]
        self.fleet = Fleet(drones)
        registry = Registry(self.fleet)
        slots = {"drone_103": slot(103)}
        plan = EtcdPlan(("drone_101", "drone_102"), ("drone_103",))
        joins = Joins(plan, self.fleet, registry, slots)
        app = make_door(registry, Clusters([]), joins)
        port = free_port()
        self.url = f"http://127.0.0.1:{port}"
        config = uvicorn.Config(
            app, host="127.0.0.1", port=port, log_level="warning", lifespan="off"
        )
        self.server = uvicorn.Server(config)
        self.loop = asyncio.new_event_loop()

        async def serve() -> None:
            task = asyncio.create_task(joins.run(period=0.05))
            try:
                await self.server.serve()
            finally:
                task.cancel()

        self.thread = threading.Thread(
            target=self.loop.run_until_complete, args=(serve(),), daemon=True
        )
        self.thread.start()
        until(lambda: self.server.started, "the door opens")
        self.registry = OnLoop(registry, self.loop)
        self.joins = OnLoop(joins, self.loop)

    def admit(self, n: int) -> None:
        drone = Drone(
            name=f"drone_{n}", sysid=n, group="survey", address=f"10.43.1.{n}"
        )

        async def run() -> None:
            self.fleet.add(drone)
            self.registry._target.join(drone)

        asyncio.run_coroutine_threadsafe(run(), self.loop).result(5)

    def close(self) -> None:
        self.server.should_exit = True
        self.thread.join(5)
        if not self.thread.is_alive():
            self.loop.close()


def test_a_spare_joins_through_the_real_door():
    ground = Ground()
    fake = first_two()
    etcd = FakeEtcd()
    settings = Settings(
        name="drone_101",
        group="survey",
        server_url=ground.url,
        ttl=1.2,
        tick=0.05,
        heartbeat=0.1,
        commands=0.1,
        counter=0.2,
        discovery=0.2,
    )
    member = Member(settings, Link(etcd), admin=EtcdAdmin("etcdctl", run=fake))
    member.start()
    try:
        ground.admit(103)
        until(lambda: "drone_101" in ground.registry.client_seen, "drone_101 calls")
        door = Door(ground.url, "drone_103")
        line = join_helper.join(door, "survey", timeout=10, poll=0.05)
        assert line == f"existing {CLUSTER} survey survey"
        assert fake.learners() == [""]  # added; its etcd has not started yet
        # The member tries the promote at each poll; etcd takes it once the
        # learner has caught up.
        until(
            lambda: (ground.joins.view()["joins"][0]["why"] or "").endswith(IN_SYNC),
            "etcd refuses the promote for now",
        )
        fake.start(PEER.format(103), "drone_103")
        until(
            lambda: ground.joins.view()["joins"][0]["state"] == "voting",
            "drone_103 votes",
        )
        assert fake.voters() == ["drone_101", "drone_102", "drone_103"]
        assert ground.registry.commands("drone_101", ETCD) == []
    finally:
        member.stop()
        ground.close()


def test_the_module_runs(tmp_path):
    """python3 -m client_drone.join: the entrypoint's call. A config without
    the drone ends with 2."""
    config = tmp_path / "client_config.yaml"
    config.write_text("drone_101: {}\n")
    assert join_helper.main(["drone_103", "--config", str(config)]) == 2


def test_the_package_has_no_ros_imports():
    """join.py runs before etcd and the client: it needs no ROS 2."""
    source = Path(join_helper.__file__).read_text(encoding="utf-8")
    assert "rclpy" not in source
