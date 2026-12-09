"""The registry (step W5; services design, 3.2): the drones' clients, the
groups' leaders and counters, the commands that wait for the clients, and the
events for the cloud (W10).

The drones are the ones in drones.json, and since step J1 the spares that you
admit at runtime (onboard.py). Each drone's client calls the drone door.
There, opa has matched the name in the call's header to the caller's address,
so the registry gets names it can use.

The group works as today (D34): etcd elects a leader in each group, the leader
tells the registry, and only the leader updates the group's counter. Unlike
the edge's context_management, a new leader keeps the counter, so the group
goes on from where it was.

Since W6, every drone's client calls: each sends a heartbeat every 2 s and
polls its commands. A follower's heartbeat names the leader it knows, so a
leader that names another has stepped down. A group's task parameters stay
until replaced, so every member has them, and a new leader goes on with them.

What must outlive a restart of the gcs is in SQLite: the groups, each drone's
group, the commands and the events; onboard.py adds the groups' settings and
the spares that joined. The times are not: they come from the monotonic
clock, the same as the MAVLink times. A new container starts empty.
"""

import asyncio
import json
import sqlite3
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, Union

from .fleet import Drone, Fleet

SCHEMA = """
CREATE TABLE IF NOT EXISTS groups (
    name    TEXT PRIMARY KEY,
    leader  TEXT,
    counter INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS members (
    drone TEXT PRIMARY KEY,
    grp   TEXT NOT NULL
);
-- A command waits for one drone (drone) until it has run it, or stays for
-- every member of a group (grp) until replaced.
CREATE TABLE IF NOT EXISTS commands (
    id    INTEGER PRIMARY KEY AUTOINCREMENT,
    drone TEXT,
    grp   TEXT,
    kind  TEXT NOT NULL,
    data  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS events (
    id     INTEGER PRIMARY KEY AUTOINCREMENT,
    at     REAL NOT NULL,
    kind   TEXT NOT NULL,
    drone  TEXT,
    grp    TEXT,
    detail TEXT NOT NULL
);
"""

# The commands that the client polls. The first goes to one drone; the second,
# the group's task parameters, to every member of a group.
MOVE = "change-group-or-id"
TASK = "change-task-parameter"
KINDS = (MOVE, TASK)
# Step J2 (etcd.py): a change to etcd's members, for one member's client to
# run. Each has an id in its data; the client posts its result, and the gcs
# deletes the command then.
ETCD = "etcd"


class NotLeader(Exception):
    """A drone did what only its group's leader may do."""


class Registry:
    def __init__(
        self,
        fleet: Fleet,
        db: Union[str, Path] = ":memory:",
        lost_after: float = 6.0,
        leader_timeout: float = 15.0,
        wall: Callable[[], float] = time.time,
    ) -> None:
        self.fleet = fleet
        self.clock = fleet.clock
        self.wall = wall
        self.lost_after = lost_after
        self.leader_timeout = leader_timeout
        # One connection, used from the event loop's thread only.
        self.db = sqlite3.connect(
            str(db), isolation_level=None, check_same_thread=False
        )
        self.db.executescript(SCHEMA)
        self.client_seen: Dict[str, float] = {}  # drone -> its client's last call
        # drone -> its client's last heartbeat. A spare's etcd helper calls the
        # door too (J2), but only the client sends heartbeats (J4: active).
        self.beat_seen: Dict[str, float] = {}
        self.leader_seen: Dict[str, float] = {}  # group -> its leader's last call
        self._alive: Dict[str, bool] = {}  # drone -> alive at the last check
        self._leader_lost: Set[str] = set()  # groups whose leader the check found lost
        now = self.clock()
        groups = dict(self.db.execute("SELECT drone, grp FROM members").fetchall())
        for drone in fleet.all():
            if drone.name in groups:
                drone.group = groups[drone.name]  # it moved before the restart
            else:
                self.db.execute(
                    "INSERT INTO members VALUES (?, ?)", (drone.name, drone.group)
                )
        # A leader from before a restart gets a full leader_timeout to call.
        for (group,) in self.db.execute(
            "SELECT name FROM groups WHERE leader IS NOT NULL"
        ).fetchall():
            self.leader_seen[group] = now
        self._event("gcs_started", None, None, {"drones": len(fleet.all())})

    def close(self) -> None:
        self.db.close()

    # -------------------------------------------------- joining and leaving

    def join(self, drone: Drone, restore: bool = False) -> None:
        """A drone that joined the fleet at runtime (J1). With restore, the gcs
        started again: the record of its group wins, as the drone may have
        moved since it joined."""
        row = self.db.execute(
            "SELECT grp FROM members WHERE drone = ?", (drone.name,)
        ).fetchone()
        if restore and row is not None:
            drone.group = row[0]
            return
        self.db.execute(
            "INSERT INTO members VALUES (?, ?) "
            "ON CONFLICT(drone) DO UPDATE SET grp = excluded.grp",
            (drone.name, drone.group),
        )

    def leave(self, drone: Drone) -> None:
        """A drone that left the fleet (J1): its group, its own commands and
        its lead go. Its group's commands stay, for the other members."""
        self.db.execute("DELETE FROM members WHERE drone = ?", (drone.name,))
        self.db.execute("DELETE FROM commands WHERE drone = ?", (drone.name,))
        if self.leader(drone.group) == drone.name:
            self._set_leader(drone.group, None)
        self.client_seen.pop(drone.name, None)
        self.beat_seen.pop(drone.name, None)
        self._alive.pop(drone.name, None)

    def event(
        self,
        kind: str,
        drone: Optional[str],
        group: Optional[str],
        detail: Optional[Dict[str, Any]] = None,
    ) -> None:
        """An event from another part of the gcs, e.g. the onboarding."""
        self._event(kind, drone, group, detail)

    # ---------------------------------------------------------- the clients

    def heard(self, name: str) -> None:
        """Any call from a drone's client, through the drone door."""
        now = self.clock()
        self.client_seen[name] = now
        drone = self.fleet.get(name)
        if drone is not None and self.leader(drone.group) == name:
            self.leader_seen[drone.group] = now
            if drone.group in self._leader_lost:
                self._leader_lost.discard(drone.group)
                self._event("leader_back", name, drone.group)

    def notify_leader(self, name: str, group: str) -> None:
        """The drone won its group's election in etcd (member.py: _count)."""
        self._member(name, group)
        self._set_leader(group, name)

    def heartbeat(self, name: str, group: str, leader: str) -> bool:
        """Every drone sends one (W6). The leader names itself; a follower
        names the leader it knows, or nobody. True when the registry takes the
        drone as its group's leader."""
        self.beat_seen[name] = self.clock()
        self._member(name, group)
        if leader != name:
            if self.leader(group) == name:
                # It led, and now names another: it stepped down in etcd. The
                # next leader tells the registry, or claims the group with its
                # own heartbeat.
                self._set_leader(group, None)
            return False
        return self._claims_lead(name, group)

    def update_counter(self, name: str, group: str, counter: int) -> None:
        """The leader's progress (member.py: _count). Raises NotLeader for
        others. Unlike the other calls, it does not move the drone to the
        group that it names: an update that was on its way when the drone
        moved names the group that the drone left (W6). The heartbeats say
        where a drone is."""
        drone = self.fleet.get(name)
        if drone is not None and drone.group != group:
            raise NotLeader(f"{name} is in group {drone.group}, not in {group}")
        if not self._claims_lead(name, group):
            raise NotLeader(
                f"{name} does not lead group {group}; {self.leader(group)} does"
            )
        self.db.execute(
            "UPDATE groups SET counter = ? WHERE name = ?", (counter, group)
        )

    def leader(self, group: str) -> Optional[str]:
        row = self.db.execute(
            "SELECT leader FROM groups WHERE name = ?", (group,)
        ).fetchone()
        return None if row is None else row[0]

    def counter(self, group: str) -> int:
        row = self.db.execute(
            "SELECT counter FROM groups WHERE name = ?", (group,)
        ).fetchone()
        return 0 if row is None else row[0]

    def _member(self, name: str, group: str) -> None:
        """The client says that its drone is in this group."""
        drone = self.fleet.get(name)
        if drone is None or drone.group == group:
            return
        before = drone.group
        drone.group = group
        self.db.execute("UPDATE members SET grp = ? WHERE drone = ?", (group, name))
        self._event("group", name, group, {"from": before})
        if self.leader(before) == name:
            self._set_leader(before, None)  # it left: etcd elects another

    def _claims_lead(self, name: str, group: str) -> bool:
        """The drone acts as its group's leader. It is one if the group has
        no leader, or a lost one: its notify-leader was lost, or the gcs
        restarted."""
        current = self.leader(group)
        if current == name:
            return True
        if current is not None and not self._leader_gone(group, current):
            return False
        self._set_leader(group, name)
        return True

    def _set_leader(self, group: str, name: Optional[str]) -> None:
        before = self.leader(group)
        # The counter stays: the new leader goes on from it.
        self.db.execute(
            "INSERT INTO groups (name, leader) VALUES (?, ?) "
            "ON CONFLICT(name) DO UPDATE SET leader = excluded.leader",
            (group, name),
        )
        if name is not None:
            self.leader_seen[group] = self.clock()
        self._leader_lost.discard(group)
        if name != before:
            self._event("leader", name, group, {"before": before})

    # --------------------------------------------------------- the commands

    def add_command(
        self,
        kind: str,
        data: Dict[str, Any],
        drone: Optional[str] = None,
        group: Optional[str] = None,
        replace: bool = True,
    ) -> None:
        """Queue a command for a drone, or set one for every member of a
        group. It replaces a waiting one of the same kind and target, unless
        replace is False (etcd commands)."""
        if (drone is None) == (group is None):
            raise ValueError("a command goes to a drone or to a group")
        if replace:
            self.db.execute(
                "DELETE FROM commands WHERE kind = ? AND drone IS ? AND grp IS ?",
                (kind, drone, group),
            )
        self.db.execute(
            "INSERT INTO commands (drone, grp, kind, data) VALUES (?, ?, ?, ?)",
            (drone, group, kind, json.dumps(data)),
        )

    def commands(self, name: str, kind: str, group: Optional[str] = None) -> List[str]:
        """The drone's commands, as JSON texts, oldest first: its own, and
        its group's. A group's command stays, so a drone that joins the group
        later, or whose client restarts, reads it too.

        The group is the one that the client names in the call (the door
        passes it), else the registry's record. Right after a move, the
        client's is ahead of the record until its next heartbeat (W6)."""
        rows = self.db.execute(
            "SELECT data FROM commands WHERE kind = ? AND (drone = ? OR grp = ?) "
            "ORDER BY id",
            (kind, name, group or self._group_of(name)),
        )
        return [data for (data,) in rows.fetchall()]

    def delete_commands(self, name: str, kind: str, group: Optional[str] = None) -> int:
        """The client has run them. Its own go; its group's stay for the other
        members. Returns how many it had. The group as for commands()."""
        deleted = self.db.execute(
            "DELETE FROM commands WHERE kind = ? AND drone = ?", (kind, name)
        ).rowcount
        (standing,) = self.db.execute(
            "SELECT COUNT(*) FROM commands WHERE kind = ? AND grp = ?",
            (kind, group or self._group_of(name)),
        ).fetchone()
        return deleted + standing

    def delete_command(self, kind: str, drone: str, command_id: str) -> bool:
        """One of the drone's commands, by the id in its data (J2)."""
        rows = self.db.execute(
            "SELECT id, data FROM commands WHERE kind = ? AND drone = ?", (kind, drone)
        ).fetchall()
        for number, data in rows:
            try:
                found = json.loads(data).get("id") == command_id
            except (ValueError, AttributeError):
                found = False
            if found:
                self.db.execute("DELETE FROM commands WHERE id = ?", (number,))
                return True
        return False

    def task_parameters(self, group: str) -> Optional[Dict[str, Any]]:
        """The group's task parameters, if it has any."""
        row = self.db.execute(
            "SELECT data FROM commands WHERE kind = ? AND grp = ?", (TASK, group)
        ).fetchone()
        return None if row is None else json.loads(row[0])

    def _group_of(self, name: str) -> Optional[str]:
        drone = self.fleet.get(name)
        return None if drone is None else drone.group  # NULL matches no group

    # ----------------------------------------------------- the check, events

    def alive(self, drone: Drone, now: Optional[float] = None) -> bool:
        """Its autopilot or its client was heard in the last lost_after seconds."""
        now = self.clock() if now is None else now
        heard = [
            t for t in (drone.seen, self.client_seen.get(drone.name)) if t is not None
        ]
        return bool(heard) and now - max(heard) <= self.lost_after

    def _leader_gone(
        self, group: str, leader: str, now: Optional[float] = None
    ) -> bool:
        """The leader made no call for leader_timeout seconds, or the last
        check found its drone lost. A drone not heard since the gcs started
        is not lost yet: after a restart, its leader gets leader_timeout."""
        now = self.clock() if now is None else now
        seen = self.leader_seen.get(group)
        if seen is None or now - seen > self.leader_timeout:
            return True
        return self._alive.get(leader) is False

    def check(self) -> None:
        """Note the drones that came and went, and the leaders that went quiet."""
        now = self.clock()
        for drone in self.fleet.all():
            alive = self.alive(drone, now)
            before = self._alive.get(drone.name)
            if before is None and not alive:
                continue  # not heard yet
            if alive and before is None:
                self._event("joined", drone.name, drone.group)
            elif alive and before is False:
                self._event("back", drone.name, drone.group)
            elif not alive and before:
                self._event("lost", drone.name, drone.group)
            self._alive[drone.name] = alive
        rows = self.db.execute(
            "SELECT name, leader FROM groups WHERE leader IS NOT NULL"
        ).fetchall()
        for group, leader in rows:
            if group not in self._leader_lost and self._leader_gone(group, leader, now):
                self._leader_lost.add(group)
                self._event("leader_lost", leader, group)

    async def run(self, period: float = 1.0) -> None:
        while True:
            self.check()
            await asyncio.sleep(period)

    def _event(
        self,
        kind: str,
        drone: Optional[str],
        group: Optional[str],
        detail: Optional[Dict[str, Any]] = None,
    ) -> None:
        self.db.execute(
            "INSERT INTO events (at, kind, drone, grp, detail) VALUES (?, ?, ?, ?, ?)",
            (self.wall(), kind, drone, group, json.dumps(detail or {})),
        )

    def events(self, after: int = 0, limit: int = 100) -> List[Dict[str, Any]]:
        """The events after the one numbered `after`, oldest first."""
        rows = self.db.execute(
            "SELECT id, at, kind, drone, grp, detail FROM events "
            "WHERE id > ? ORDER BY id LIMIT ?",
            (after, limit),
        ).fetchall()
        return [
            {
                "id": number,
                "at": round(at, 3),
                "kind": kind,
                "drone": drone,
                "group": group,
                "detail": json.loads(detail),
            }
            for number, at, kind, drone, group, detail in rows
        ]

    # ------------------------------------------------------------ the views

    def drone_view(self, drone: Drone) -> Dict[str, Any]:
        now = self.clock()
        seen = self.client_seen.get(drone.name)
        return {
            "lost": not self.alive(drone, now),
            "client_last_seen": None if seen is None else round(now - seen, 1),
            "leader": self.leader(drone.group) == drone.name,
        }

    def group_names(self) -> List[str]:
        names = {d.group for d in self.fleet.all()}
        names.update(n for (n,) in self.db.execute("SELECT name FROM groups"))
        return sorted(names)

    def group_view(self, group: str) -> Dict[str, Any]:
        now = self.clock()
        leader = self.leader(group)
        seen = self.leader_seen.get(group)
        return {
            "name": group,
            "leader": leader,
            "leader_lost": leader is not None and self._leader_gone(group, leader, now),
            "leader_last_seen": None
            if leader is None or seen is None
            else round(now - seen, 1),
            "counter": self.counter(group),
            "task_parameters": self.task_parameters(group),
            "members": [d.name for d in self.fleet.group(group)],
        }
