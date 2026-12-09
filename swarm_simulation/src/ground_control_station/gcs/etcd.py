"""Spares that join the drones' etcd cluster (step J2;
doc/20261203-design-join-and-missions.md, 4.8).

The drones that run the client share one etcd cluster. generate starts it with
the client drones of drones.json: the first members. A spare of a client group
joins it at runtime, after you admit it:

1. Its entrypoint has no etcd data, so it asks the drone door:
   POST /etcd/join.
2. The gcs picks a member whose client calls the door, and queues it an etcd
   command: add the spare as a learner. The member's client runs etcdctl
   (client_drone/etcd_admin.py) and posts the result to
   POST /command-result/<member>.
3. The spare asks GET /etcd/join until the answer is ready: the cluster to
   start with. Its etcd starts as a learner: it gets the data, but does not
   vote.
4. The gcs queues a promote. The member tries it at each poll; etcd takes it
   when the learner has caught up with the leader. A spare that asked to join
   (J4, register.py) is promoted only once the gcs sees its PX4 ready
   (may_promote), so that a drone whose PX4 fails never votes.
5. As a voting member, the spare's etcd passes the entrypoint's health check,
   and the spare's client starts.

etcd takes one learner at a time (--max-learners, 1 by default), so one spare
joins at a time. With no first members, the first spare starts a new cluster
on its own.

When a spare leaves (DELETE /drones/<name>), the gcs asks a member to remove
it from etcd, so that a stopped spare does not count against the majority.

The joins are in the registry's SQLite file. Their deadlines use the wall
clock, so they outlive a restart of the gcs.
"""

import asyncio
import json
import re
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from .fleet import Fleet
from .onboard import NAME, Slot
from .registry import ETCD, Registry

SCHEMA = """
CREATE TABLE IF NOT EXISTS etcd_joins (
    drone    TEXT PRIMARY KEY,
    attempt  INTEGER NOT NULL,
    state    TEXT NOT NULL,
    op       TEXT,
    executor TEXT,
    queued   REAL,
    since    REAL NOT NULL,
    cluster  TEXT,
    fresh    INTEGER NOT NULL DEFAULT 0,
    member   TEXT,
    why      TEXT
);
"""

# A join's states.
WAITING = "waiting"  # for a member's client, or for another spare's join
ADDING = "adding"  # a member adds it as a learner
LEARNER = "learner"  # its etcd may start; a member promotes it once in sync
VOTING = "voting"  # done: a member like the first ones
FAILED = "failed"  # the spare asks again (POST /etcd/join)
LEAVING = "leaving"  # it left the fleet: a member removes it from etcd

ADD, PROMOTE, REMOVE = "add", "promote", "remove"
WAITS_FOR_PX4 = (
    "its etcd starts as a learner; a member promotes it once the gcs sees its "
    "PX4 ready (J4)"
)

_NAME = re.compile(NAME)
_MEMBER_ID = re.compile(r"^[0-9a-f]{1,16}$")
_CLUSTER_ITEM = re.compile(
    r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,62}=http://[0-9.]+:[0-9]{1,5}$"
)


class NotJoining(Exception):
    """The drone is not a spare that joins etcd."""


@dataclass(frozen=True)
class EtcdPlan:
    """ground/onboard/etcd.json, from generate."""

    members: Tuple[str, ...]  # the first members: client drones of drones.json
    spares: Tuple[str, ...]  # the spares of client groups: they join at runtime
    peer_port: int = 2380


def load_plan(path: Path) -> EtcdPlan:
    """{"members": [names], "spares": [names], "peer_port": 2380}."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        raise ValueError(f"{path}: {e}") from None
    if not isinstance(data, dict) or set(data) != {"members", "spares", "peer_port"}:
        raise ValueError(f"{path}: write the keys members, spares and peer_port")
    names = {}
    for key in ("members", "spares"):
        listed = data[key]
        if not isinstance(listed, list) or not all(
            isinstance(n, str) and _NAME.match(n) for n in listed
        ):
            raise ValueError(f"{path}: {key}: write a list of drone names")
        names[key] = tuple(listed)
    port = data["peer_port"]
    if isinstance(port, bool) or not isinstance(port, int) or not 0 < port < 65536:
        raise ValueError(f"{path}: peer_port: write a port number")
    both = set(names["members"]) & set(names["spares"])
    if both:
        raise ValueError(f"{path}: {', '.join(sorted(both))}: a member or a spare")
    return EtcdPlan(names["members"], names["spares"], port)


@dataclass
class Join:
    drone: str
    attempt: int
    state: str
    since: float  # wall time: the state began
    op: Optional[str] = None  # the command on its way to a member
    executor: Optional[str] = None  # that member
    queued: Optional[float] = None  # wall time: the command was queued
    cluster: Optional[str] = None  # --initial-cluster for the spare's etcd
    fresh: bool = False  # it starts a new cluster
    member: Optional[str] = None  # its member ID in etcd, in hex
    why: Optional[str] = None  # what it waits for, or why it failed

    @property
    def command_id(self) -> str:
        return f"{self.drone}:{self.attempt}:{self.op}"


class Joins:
    def __init__(
        self,
        plan: EtcdPlan,
        fleet: Fleet,
        registry: Registry,
        slots: Dict[str, Slot],
        add_timeout: float = 30.0,
        learner_timeout: float = 120.0,
        may_promote: Callable[[str], bool] = lambda name: True,
    ) -> None:
        missing = [n for n in plan.members if fleet.get(n) is None]
        if missing:
            raise ValueError(f"etcd plan: {', '.join(missing)} not in drones.json")
        missing = [n for n in plan.spares if n not in slots]
        if missing:
            raise ValueError(f"etcd plan: {', '.join(missing)} not in the slots")
        self.plan = plan
        self.fleet = fleet
        self.registry = registry
        self.slots = slots
        self.add_timeout = add_timeout  # s without the add's result: another member
        self.learner_timeout = learner_timeout  # s for the learner to catch up
        # J4: whether a member may promote the drone's learner now.
        self.may_promote = may_promote
        self.wall = registry.wall
        self.db = registry.db
        self.db.executescript(SCHEMA)

    # ------------------------------------------------------- the spare's calls

    def ask(self, name: str) -> Dict[str, Any]:
        """POST /etcd/join: the spare has no etcd data. It joins, or joins
        again: an earlier attempt and its command go."""
        if name not in self.plan.spares:
            raise NotJoining(
                f"{name} is not a spare of a client group, so it does not join etcd"
            )
        row = self._get(name)
        if row is not None and row.op is not None:
            self._drop(row)
        attempt = 1 if row is None else row.attempt + 1
        self._save(Join(name, attempt, WAITING, self.wall(), why="it just asked"))
        self._event(name, WAITING, {"attempt": attempt})
        self.advance()
        return self.answer(name)

    def answer(self, name: str) -> Dict[str, Any]:
        """GET /etcd/join: what the spare's entrypoint starts etcd with."""
        row = self._get(name)
        if row is None:
            return {"state": "none", "why": "ask first: POST /etcd/join"}
        if row.state in (LEARNER, VOTING):
            drone = self.fleet.get(name)
            return {
                "state": "ready",
                "initial_cluster_state": "new" if row.fresh else "existing",
                "initial_cluster": row.cluster,
                # Its client starts in its group: etcd's /nodes/<name>/group
                # (member.py), which the entrypoint writes.
                "group": drone.group if drone else self.slots[name].group,
                "planned": self.slots[name].group,
            }
        if row.state == FAILED:
            return {"state": "failed", "why": row.why}
        return {"state": "waiting", "why": row.why}

    # ------------------------------------------------------ the member's calls

    def result(self, executor: str, report: Dict[str, Any]) -> bool:
        """POST /command-result/<executor>: what a member's client did. False
        for a result that no join waits for: an old one."""
        row = next(
            (
                r
                for r in self._rows()
                if r.op is not None
                and r.executor == executor
                and r.command_id == report.get("id")
            ),
            None,
        )
        if row is None:
            return False
        op, error = row.op, report.get("error") or "no reason given"
        if report.get("ok"):
            self._done(row, report.get("result"))
        elif report.get("retry"):
            row.why = f"{op} on {executor}: {error}"  # it tries again at its next poll
            self._save(row)
        else:
            self._drop(row)
            self._fail(row, f"{op} on {executor} failed: {error}")
        self.advance()
        return True

    def _done(self, row: Join, result: Any) -> None:
        op, executor, now = row.op, row.executor or "", self.wall()
        self._drop(row)
        if op == ADD:
            cluster = result.get("cluster") if isinstance(result, dict) else None
            member = result.get("member_id") if isinstance(result, dict) else None
            items = cluster.split(",") if isinstance(cluster, str) else []
            own = f"{row.drone}={self._peer_url(row.drone)}"
            if own not in items or not isinstance(member, str):
                self._fail(row, f"add: the answer has no member or cluster: {result!r}")
                return
            # A member that never started has no name, and etcd refuses such
            # a list (etcdctl member add prints it the same way).
            unnamed = [item for item in items if not _CLUSTER_ITEM.match(item)]
            if unnamed or not _MEMBER_ID.match(member):
                self._fail(
                    row,
                    f"add: etcd has a member that never started ({', '.join(unnamed)}); "
                    "remove it on a member: etcdctl member list, then member remove <ID>",
                )
                return
            row.state, row.since, row.cluster, row.member = (
                LEARNER,
                now,
                cluster,
                member,
            )
            if self.may_promote(row.drone):
                row.why = f"its etcd starts as a learner; then {executor} promotes it"
                self._queue(row, PROMOTE, executor)
            else:
                row.why = WAITS_FOR_PX4
                self._save(row)
            self._event(row.drone, LEARNER, {"member_id": member})
        elif op == PROMOTE:
            row.state, row.since, row.why = VOTING, now, None
            self._save(row)
            self._event(row.drone, VOTING, {"member_id": row.member})
        elif row.state == LEAVING:  # REMOVE
            self._delete(row.drone)
            self._event(row.drone, "left", {})
        else:  # REMOVE after a failure: it stays failed
            self._save(row)

    def _fail(self, row: Join, why: str) -> None:
        """The join failed. A learner may stay in etcd and block the next
        join (one learner at a time), so a member removes it. When the add
        itself failed, the remove finds nothing: no harm."""
        if row.state == LEAVING:
            # The drone left the fleet; nobody asks again. Say so, and stop.
            self._delete(row.drone)
            self._event(
                row.drone,
                "remove_failed",
                {"why": why, "fix": "etcdctl member remove <ID>, on a member"},
            )
            return
        learner = row.state in (ADDING, LEARNER)
        row.state, row.since, row.why = FAILED, self.wall(), why
        row.op = row.executor = row.queued = None
        self._save(row)
        self._event(row.drone, FAILED, {"why": why})
        if learner:
            executor = self._executor(row.drone)
            if executor is not None:
                self._queue(row, REMOVE, executor)

    # --------------------------------------------------------- the operator

    def leave(self, name: str) -> None:
        """The drone left the fleet (DELETE /drones/<name>). Unless it never
        got as far as an add, a member removes it from etcd."""
        row = self._get(name)
        if row is None:
            return
        if row.op is not None:
            self._drop(row)
        if row.state == WAITING:
            self._delete(name)
            return
        row.state, row.since, row.why = LEAVING, self.wall(), "a member removes it"
        row.op = row.executor = row.queued = None
        self._save(row)
        self._event(name, LEAVING, {})
        self.advance()

    def state_of(self, name: str) -> str:
        """The drone's join state (J4: the gcs waits for voting); "none"
        before its entrypoint asks."""
        row = self._get(name)
        return "none" if row is None else row.state

    def view(self) -> Dict[str, Any]:
        now = self.wall()
        joins = []
        for row in self._rows():
            entry = asdict(row)
            entry["since"] = round(now - row.since, 1)  # seconds ago
            entry["queued"] = None if row.queued is None else round(now - row.queued, 1)
            joins.append(entry)
        return {
            "members": list(self.plan.members),
            "spares": list(self.plan.spares),
            "joins": joins,
        }

    # ----------------------------------------------------------- the steps

    def advance(self) -> None:
        """Start the next join, and move commands away from members that
        stopped calling. The gcs runs it every second, and after each call."""
        now = self.wall()
        rows = self._rows()
        busy = next((r for r in rows if self._has_learner(r)), None)
        for row in rows:
            if row.state == WAITING:
                if busy is not None:
                    self._wait(
                        row,
                        f"{busy.drone} joins first: etcd takes one learner at a time",
                    )
                elif self._no_cluster(rows):
                    self._start_cluster(row)
                else:
                    executor = self._executor(row.drone)
                    if executor is None:
                        self._wait(row, "no member's client calls the gcs")
                    else:
                        row.state, row.since = ADDING, now
                        row.why = f"{executor} adds it as a learner"
                        self._queue(row, ADD, executor)
                        busy = row
            elif row.state == LEARNER and row.op is None:
                self._promote_when_ready(row, now)
            elif row.state == LEARNER and now - row.since > self.learner_timeout:
                self._drop(row)
                self._fail(
                    row,
                    f"the learner did not catch up within {self.learner_timeout:g} s: "
                    "is its etcd running?",
                )
            elif row.state == LEAVING and row.op is None:
                executor = self._executor(row.drone)
                if executor is None:
                    self._wait(row, "no member's client calls the gcs")
                else:
                    self._queue(row, REMOVE, executor)
            elif row.op is not None:
                late = row.op == ADD and now - (row.queued or now) > self.add_timeout
                if late or not self._calls(row.executor):
                    self._reroute(row, late)

    def _promote_when_ready(self, row: Join, now: float) -> None:
        """J4: the learner waits until the gcs sees its PX4 ready. Then a
        member promotes it, and its time to catch up starts."""
        if not self.may_promote(row.drone):
            self._wait(row, WAITS_FOR_PX4)
            return
        executor = self._executor(row.drone)
        if executor is None:
            self._wait(row, "no member's client calls the gcs")
            return
        row.since = now
        row.why = f"its PX4 is ready; {executor} promotes it"
        self._queue(row, PROMOTE, executor)

    def _reroute(self, row: Join, late: bool) -> None:
        """The member stopped calling, or did not answer: the command goes to
        another, or to the same one again."""
        executor = self._executor(row.drone)
        if executor is None:
            self._wait(row, f"{row.executor} stopped calling; no other member calls")
            return
        before, op = row.executor, row.op or ""
        self._drop(row)
        if late:
            row.why = (
                f"no answer from {before} within {self.add_timeout:g} s: does its "
                f"client know etcd commands (J2)? Now {executor}"
            )
        self._queue(row, op, executor)

    def _start_cluster(self, row: Join) -> None:
        """No member at all: the spare starts a new cluster, on its own."""
        row.state, row.since, row.fresh = VOTING, self.wall(), True
        row.cluster = f"{row.drone}={self._peer_url(row.drone)}"
        row.why = None
        self._save(row)
        self._event(row.drone, VOTING, {"new_cluster": True})

    # ------------------------------------------------------------- helpers

    @staticmethod
    def _has_learner(row: Join) -> bool:
        """Its learner is, or may be, in etcd. A leaving drone may have been
        one, until a member removes it."""
        return row.state in (ADDING, LEARNER, LEAVING) or (
            row.state == FAILED and row.op == REMOVE
        )

    def _no_cluster(self, rows: List[Join]) -> bool:
        return not self.plan.members and not any(
            r.state in (ADDING, LEARNER, VOTING, LEAVING) for r in rows
        )

    def _executor(self, joining: str) -> Optional[str]:
        """The voting member whose client called last, within lost_after."""
        voting = [r.drone for r in self._rows() if r.state == VOTING]
        best: Optional[Tuple[float, str]] = None
        for name in [*self.plan.members, *voting]:
            seen = self.registry.client_seen.get(name)
            if name == joining or not self._calls(name) or seen is None:
                continue
            if best is None or seen > best[0]:
                best = (seen, name)
        return None if best is None else best[1]

    def _calls(self, name: Optional[str]) -> bool:
        """Its client called the door within lost_after."""
        if name is None or self.fleet.get(name) is None:
            return False
        seen = self.registry.client_seen.get(name)
        return seen is not None and self.registry.clock() - seen <= (
            self.registry.lost_after
        )

    def _peer_url(self, name: str) -> str:
        return f"http://{self.slots[name].address}:{self.plan.peer_port}"

    def _queue(self, row: Join, op: str, executor: str) -> None:
        row.op, row.executor, row.queued = op, executor, self.wall()
        data = {
            "id": row.command_id,
            "op": op,
            "name": row.drone,
            "peer_url": self._peer_url(row.drone),
        }
        # Not replacing: a member may have commands for other spares.
        self.registry.add_command(ETCD, data, drone=executor, replace=False)
        self._save(row)

    def _drop(self, row: Join) -> None:
        """Take the join's command out of its member's queue."""
        if row.op is not None and row.executor is not None:
            self.registry.delete_command(ETCD, row.executor, row.command_id)
        row.op = row.executor = row.queued = None

    def _wait(self, row: Join, why: str) -> None:
        if row.why != why:
            row.why = why
            self._save(row)

    def _event(self, name: str, state: str, detail: Dict[str, Any]) -> None:
        drone = self.fleet.get(name)
        group = drone.group if drone else self.slots[name].group
        self.registry.event("etcd", name, group, {"state": state, **detail})

    # ------------------------------------------------------------- storage

    _COLUMNS = (
        "drone, attempt, state, since, op, executor, queued, cluster, fresh, "
        "member, why"
    )

    def _rows(self) -> List[Join]:
        rows = self.db.execute(
            f"SELECT {self._COLUMNS} FROM etcd_joins ORDER BY since, drone"
        ).fetchall()
        return [self._join(row) for row in rows]

    def _get(self, name: str) -> Optional[Join]:
        row = self.db.execute(
            f"SELECT {self._COLUMNS} FROM etcd_joins WHERE drone = ?", (name,)
        ).fetchone()
        return None if row is None else self._join(row)

    @staticmethod
    def _join(row: Tuple[Any, ...]) -> Join:
        values = list(row)
        values[8] = bool(values[8])  # fresh
        return Join(*values)

    def _save(self, row: Join) -> None:
        self.db.execute(
            f"INSERT OR REPLACE INTO etcd_joins ({self._COLUMNS}) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                row.drone,
                row.attempt,
                row.state,
                row.since,
                row.op,
                row.executor,
                row.queued,
                row.cluster,
                int(row.fresh),
                row.member,
                row.why,
            ),
        )

    def _delete(self, name: str) -> None:
        self.db.execute("DELETE FROM etcd_joins WHERE drone = ?", (name,))

    async def run(self, period: float = 1.0) -> None:
        while True:
            self.advance()
            await asyncio.sleep(period)
