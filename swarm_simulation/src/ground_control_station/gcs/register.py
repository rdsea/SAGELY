"""Onboarding, step J4 (doc/20261203-design-join-and-missions.md, 4.4 to 4.7):
a spare asks to join, a policy decides, and you answer.

1. The spare's onboarding step (client_drone/register.py) calls POST /register
   through its Envoy, with mTLS (J3). Its PX4 and etcd wait for the answer.
   The door's opa lets a drone with an SVID call /register in its own name
   (door.rego).
2. The gcs puts the call to opa: onboard.rego's decision. The input holds:
   - what the drone says: its name, MAVLink ID, group and model;
   - what the gcs sees: the SVID's SPIFFE ID (Envoy's
     x-forwarded-client-cert), the call's source address (the last
     x-forwarded-for, which Envoy adds), and the MAC that the ground has for
     that address (its neighbour table, /proc/net/arp);
   - the plan: the drone's slot;
   - the gcs's state and settings: the drones there now, the group's count,
     the lists of addresses and MACs, the name pattern, and the groups.
   opa answers refuse, ask, or accept.
3. ask: the drone waits (pending), and asks GET /register every few seconds.
   You accept or refuse it on the operator door. You may also accept a drone
   before it asks (approved), or a whole group: then the group says
   accept: policy, and the policy alone accepts its drones.
4. accept: the drone joins the fleet as accepted, and its onboarding step lets
   PX4 and etcd start.
5. Every second, the gcs puts what it sees of each accepted drone to opa:
   onboard.rego's status. ready: PX4's HEARTBEAT, a position, and PX4's
   preflight checks; then a member may promote its etcd learner (etcd.py).
   active: also its etcd member votes, and its client sends heartbeats. Only
   an active drone reaches the clusters (door.rego) and takes commands. A
   drone that is not active within active_timeout fails: it leaves the fleet
   and etcd, and SPIRE evicts its agent.

A refusal by the policy lasts until the drone asks again. Yours, and a
failure, last until you forget the drone (DELETE /onboarding/<name>).

The records are in the registry's SQLite file, with wall-clock times, so they
outlive a restart of the gcs. A new gcs container starts empty (docker compose
down): a spare that had joined must ask again, so restart its container.
"""

import asyncio
import ipaddress
import json
import logging
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from .etcd import Joins
from .fleet import Drone, Fleet
from .onboard import NAME, Onboarding, Refused
from .opa import OpaData, OpaError
from .registry import Registry
from .spire import Identity

log = logging.getLogger("gcs.register")

SCHEMA = """
CREATE TABLE IF NOT EXISTS onboard_settings (
    name TEXT PRIMARY KEY,
    data TEXT NOT NULL
);
-- A drone that asked to join, or that you accepted or refused before it asked.
CREATE TABLE IF NOT EXISTS registrations (
    drone    TEXT PRIMARY KEY,
    state    TEXT NOT NULL,
    since    REAL NOT NULL,
    by       TEXT,
    reasons  TEXT NOT NULL,
    approved INTEGER NOT NULL DEFAULT 0,
    request  TEXT,
    seen     TEXT,
    asked    REAL,
    ready    INTEGER NOT NULL DEFAULT 0,
    waits    TEXT NOT NULL
);
"""

# A record's states.
PENDING = "pending"  # it asked: it waits for you
APPROVED = "approved"  # you accepted it before it asked
ACCEPTED = "accepted"  # it joined: the gcs waits to see it work
ACTIVE = "active"  # it works: it reaches the clusters and takes commands
REFUSED = "refused"  # by the policy, or by you
FAILED = "failed"  # not active in time: it left

POLICY, OPERATOR = "policy", "operator"
DEFAULT_PATTERN = "^drone_[0-9]{3}$"
_MAC = re.compile(r"^[0-9a-f]{2}(:[0-9a-f]{2}){5}$")


class OnboardSettings(BaseModel):
    """The GCS's lists for onboard.rego. Without them, every drone is
    refused."""

    model_config = ConfigDict(extra="forbid")

    addresses: List[str] = Field(
        default_factory=list,
        max_length=1000,
        description="the addresses that a drone may ask from; with SPIRE, "
        "the drone's Envoy calls",
    )
    macs: List[str] = Field(
        default_factory=list,
        max_length=1000,
        description="the MACs that the ground may see for those addresses",
    )
    name_pattern: str = Field(
        DEFAULT_PATTERN,
        min_length=1,
        max_length=200,
        description="a regular expression for the drones' names; opa runs it "
        "(Go's syntax)",
    )

    @field_validator("addresses")
    @classmethod
    def _addresses(cls, value: List[str]) -> List[str]:
        return [str(ipaddress.IPv4Address(text)) for text in value]

    @field_validator("macs")
    @classmethod
    def _macs(cls, value: List[str]) -> List[str]:
        macs = [text.lower() for text in value]
        for mac in macs:
            if not _MAC.match(mac):
                raise ValueError(f"{mac}: write a MAC as 02:42:0a:2b:00:69")
        return macs

    @field_validator("name_pattern")
    @classmethod
    def _pattern(cls, value: str) -> str:
        try:
            re.compile(value)
        except re.error as e:
            raise ValueError(f"not a regular expression: {e}") from None
        return value


def load_onboard_seed(path: Path) -> OnboardSettings:
    """ground/onboard/onboard.json, from generate: {addresses, macs,
    name_pattern}. The gcs reads it only when it has no lists yet."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return OnboardSettings.model_validate(data)
    except json.JSONDecodeError as e:
        raise ValueError(f"{path}: {e}") from None
    except ValidationError as e:
        error = e.errors()[0]
        where = ".".join(str(part) for part in error["loc"]) or "(top)"
        raise ValueError(f"{path}: {where}: {error['msg']}") from None


class RegisterRequest(BaseModel):
    """What the drone says when it asks to join (POST /register)."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(pattern=NAME)
    sysid: int = Field(ge=1, le=255, description="its MAVLink ID")
    group: str = Field(pattern=NAME, description="the group that it asks to join")
    model: str = Field(min_length=1, max_length=100, description="e.g. x500")
    time: Optional[float] = Field(None, description="its clock, in Unix time")


@dataclass(frozen=True)
class Seen:
    """What the gcs sees of the call itself."""

    principal: str  # the SVID's SPIFFE ID; "" for a call without one
    source: str  # the call's source address; "" if Envoy gave none
    mac: str  # the ground's MAC for that address; "" if it has none


# ------------------------------------------------ what the gcs sees of a call


def _split(text: str, separator: str) -> List[str]:
    """Split on the separator, but not inside double quotes."""
    parts: List[str] = []
    current: List[str] = []
    quoted = escaped = False
    for char in text:
        if escaped:
            escaped = False
        elif char == "\\" and quoted:
            escaped = True
        elif char == '"':
            quoted = not quoted
        elif char == separator and not quoted:
            parts.append("".join(current))
            current = []
            continue
        current.append(char)
    parts.append("".join(current))
    return parts


def client_uri(header: Optional[str]) -> str:
    """The SPIFFE ID in Envoy's x-forwarded-client-cert, e.g.
    By=spiffe://sagely/ground/uplink;Hash=...;URI=spiffe://sagely/uav/drone_105.
    The door's Envoy sets the header itself (SANITIZE_SET), and only for a
    call with a client certificate. "" without one, or with more than one URI:
    an X509-SVID has exactly one."""
    if not header:
        return ""
    last = _split(header, ",")[-1]  # Envoy's own element
    uris = []
    for pair in _split(last, ";"):
        key, _, value = pair.partition("=")
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] == '"':
            value = value[1:-1].replace('\\"', '"')
        if key.strip().lower() == "uri":
            uris.append(value)
    return uris[0] if len(uris) == 1 else ""


def last_forwarded(header: Optional[str]) -> str:
    """The last address in x-forwarded-for: the connection's peer, which the
    door's Envoy adds (use_remote_address). "" if there is none."""
    if not header:
        return ""
    try:
        return str(ipaddress.IPv4Address(header.split(",")[-1].strip()))
    except ValueError:
        return ""


def arp_mac(table: Path, address: str) -> str:
    """The MAC that the ground's neighbour table has for the address: a
    complete entry (flag 0x2) of /proc/net/arp. The gcs shares the ground's
    network, so it sees the ground's table. "" when there is none."""
    if not address:
        return ""
    try:
        lines = table.read_text(encoding="ascii", errors="replace").splitlines()
    except OSError:
        return ""
    for line in lines[1:]:
        fields = line.split()
        if len(fields) < 4 or fields[0] != address:
            continue
        try:
            flags = int(fields[2], 16)
        except ValueError:
            continue
        mac = fields[3].lower()
        if flags & 0x2 and _MAC.match(mac) and mac != "00:00:00:00:00:00":
            return mac
    return ""


# ----------------------------------------------------------------- records


@dataclass
class Record:
    drone: str
    state: str
    since: float  # wall time: the state began
    by: Optional[str] = None  # policy or operator: who decided
    reasons: List[str] = field(default_factory=list)  # why it waits, or was refused
    approved: bool = False  # you accepted it: it needs no ask
    request: Optional[Dict[str, Any]] = None  # what it said, last time
    seen: Optional[Dict[str, str]] = None  # what the gcs saw of that call
    asked: Optional[float] = None  # wall time of its last POST /register
    ready: bool = False  # stage 2: PX4 ready, so etcd may promote it
    waits: List[str] = field(default_factory=list)  # stage 2: what it waits for


@dataclass(frozen=True)
class Answer:
    """The door's answer to the drone: its status code and body."""

    status: int
    body: Dict[str, Any]


class Registrations:
    def __init__(
        self,
        fleet: Fleet,
        registry: Registry,
        onboarding: Onboarding,
        opa: OpaData,
        seed: Optional[OnboardSettings] = None,
        joins: Optional[Joins] = None,
        identity: Optional[Identity] = None,
        arp: Path = Path("/proc/net/arp"),
        active_timeout: float = 180.0,
    ) -> None:
        self.fleet = fleet
        self.registry = registry
        self.onboarding = onboarding
        self.opa = opa
        self.joins = joins
        self.identity = identity
        self.arp = arp
        self.active_timeout = active_timeout
        self.wall = registry.wall
        self.db = registry.db
        self.db.executescript(SCHEMA)
        if seed is not None:
            self.db.execute(
                "INSERT OR IGNORE INTO onboard_settings VALUES ('lists', ?)",
                (seed.model_dump_json(),),
            )
        # One decision at a time: two asks at once could both join.
        self._lock = asyncio.Lock()
        # After a restart: an accepted drone that joined is accepted still.
        for record in self._rows():
            drone = fleet.get(record.drone)
            if record.state in (ACCEPTED, ACTIVE) and drone is None:
                self._delete(record.drone)  # its slot is gone
            elif record.state == ACCEPTED and drone is not None:
                drone.stage = ACCEPTED
        if joins is not None:
            joins.may_promote = self.may_promote

    # ------------------------------------------------------- the settings

    def settings(self) -> OnboardSettings:
        row = self.db.execute(
            "SELECT data FROM onboard_settings WHERE name = 'lists'"
        ).fetchone()
        return (
            OnboardSettings()
            if row is None
            else OnboardSettings.model_validate_json(row[0])
        )

    def set_settings(self, settings: OnboardSettings) -> None:
        before = self.settings()
        self.db.execute(
            "INSERT INTO onboard_settings VALUES ('lists', ?) "
            "ON CONFLICT(name) DO UPDATE SET data = excluded.data",
            (settings.model_dump_json(),),
        )
        self.registry.event(
            "onboard_settings",
            None,
            None,
            {"settings": settings.model_dump(), "before": before.model_dump()},
        )

    # ------------------------------------------------------- the drone's calls

    async def ask(self, request: RegisterRequest, seen: Seen) -> Answer:
        """POST /register: the drone asks to join, or asks again."""
        name = request.name
        async with self._lock:
            record = self._get(name)
            if record is not None and (
                record.state == FAILED
                or (record.state == REFUSED and record.by == OPERATOR)
            ):
                return self._answer(record)  # until you forget it
            now = self.wall()
            if record is None or (
                record.state in (ACCEPTED, ACTIVE) and self.fleet.get(name) is None
            ):
                record = Record(name, PENDING, now)
            record.request = request.model_dump()
            record.seen = asdict(seen)
            record.asked = now
            return await self._settle(record)

    def answer(self, name: str) -> Answer:
        """GET /register: the drone's state, as its last POST left it."""
        record = self._get(name)
        if record is None:
            return Answer(404, {"state": "none", "why": "ask first: POST /register"})
        return self._answer(record)

    # ---------------------------------------------------------- your calls

    async def accept(self, name: str) -> Dict[str, Any]:
        """You accept a drone that waits, or one that has not asked yet.
        Raises KeyError for no such slot, and Refused with the reasons."""
        async with self._lock:
            record = self._record_for_you(name)
            if record.state in (ACCEPTED, ACTIVE):
                raise Refused([f"{name} has joined already"])
            if record.state == FAILED:
                raise Refused(
                    [
                        f"{name} failed its checks: forget it first "
                        f"(DELETE /onboarding/{name}), then give it a new join token"
                    ]
                )
            record.approved = True
            if record.request is None:  # it has not asked yet
                record.state, record.by, record.since = APPROVED, OPERATOR, self.wall()
                record.reasons = []
                self._save(record)
                self.registry.event("approved", name, self._group(record))
                return self._view(record)
            await self._settle(record)
            if record.state != ACCEPTED:
                raise Refused(record.reasons)
            return self._view(record)

    async def refuse(self, name: str) -> Dict[str, Any]:
        """You refuse a drone, before or after it asks. It stays refused until
        you accept it, or forget it."""
        async with self._lock:
            record = self._record_for_you(name)
            if record.state in (ACCEPTED, ACTIVE):
                raise Refused(
                    [f"{name} has joined: DELETE /drones/{name} takes it out"]
                )
            record.state, record.by, record.since = REFUSED, OPERATOR, self.wall()
            record.reasons, record.approved = ["you refused it"], False
            self._save(record)
            self.registry.event("refused", name, self._group(record), {"by": OPERATOR})
            return self._view(record)

    def forget(self, name: str) -> None:
        """The record goes: the drone may ask again, and the policy decides
        again. Raises KeyError, and Refused for a drone that joined."""
        record = self._get(name)
        if record is None:
            raise KeyError(name)
        if record.state in (ACCEPTED, ACTIVE):
            raise Refused([f"{name} has joined: DELETE /drones/{name} takes it out"])
        self._delete(name)
        self.registry.event(
            "forgotten", name, self._group(record), {"was": record.state}
        )

    def left(self, name: str) -> None:
        """The drone left the fleet (DELETE /drones/<name>): it asks again
        next time, with a new join token."""
        self._delete(name)

    async def accept_group(self, group: str) -> Dict[str, Any]:
        """The group's drones need you no more: its setting accept becomes
        policy, and its waiting drones are decided again now. Raises KeyError
        for a group that the gcs does not have."""
        settings = self.onboarding.settings(group)
        if settings is None:
            raise KeyError(group)
        async with self._lock:
            if settings.accept != POLICY:
                self.onboarding.set_settings(
                    group, settings.model_copy(update={"accept": POLICY})
                )
            accepted: List[str] = []
            refused: Dict[str, List[str]] = {}
            for record in self._rows():
                if record.state != PENDING or self._group(record) != group:
                    continue
                await self._settle(record)
                if record.state == ACCEPTED:
                    accepted.append(record.drone)
                else:
                    refused[record.drone] = record.reasons
            return {
                "group": group,
                "accept": POLICY,
                "accepted": accepted,
                "not_accepted": refused,
            }

    def _record_for_you(self, name: str) -> Record:
        """The drone's record, or a new one for a slot that asks."""
        record = self._get(name)
        if record is not None:
            return record
        slot = self.onboarding.slots.get(name)
        if slot is None or not slot.asks:
            raise KeyError(name)
        return Record(name, PENDING, self.wall())

    # -------------------------------------------------------- the decision

    async def _settle(self, record: Record) -> Answer:
        """Ask opa, then act on its decision. The lock is held."""
        kind, reasons = await self._decide(record)
        name = record.drone
        group = self._group(record)
        stored = self._get(name)
        before = None if stored is None else (stored.state, stored.by, stored.reasons)
        if self._rejoins(record):
            # It joined by asking, and asks again: its container restarted. It
            # keeps its state. A refusal stops it again (its PX4 waits), but
            # does not take it out of the fleet: you see the event, and
            # DELETE /drones/<name> does.
            reasons = [] if kind == "accept" else reasons
            if reasons and (before is None or before[2] != reasons):
                self.registry.event(
                    "refused",
                    name,
                    group,
                    {
                        "by": POLICY,
                        "reasons": reasons,
                        "joined": record.state,
                        "seen": record.seen,
                    },
                )
            record.reasons = reasons
            self._save(record)
            return self._answer(record)
        if kind == "accept":
            try:
                self.onboarding.enter(name, group or "", ACCEPTED)
            except (KeyError, ValueError) as e:
                kind, reasons = "refuse", [f"it cannot join the fleet: {e}"]
        now = self.wall()
        if kind == "accept":
            record.by = OPERATOR if record.approved else POLICY
            record.state, record.since, record.reasons = ACCEPTED, now, []
            record.ready, record.waits = False, []
            self._save(record)
            self.registry.event("accepted", name, group, {"by": record.by})
        elif kind == "ask":
            new = before is None or before[0] != PENDING
            if new:
                record.since = now
            record.state, record.by, record.reasons = PENDING, None, reasons
            self._save(record)
            if new:
                self.registry.event(
                    "asks", name, group, {"reasons": reasons, "seen": record.seen}
                )
        else:
            if before is None or before[0] != REFUSED:
                record.since = now
            record.state, record.by, record.reasons = REFUSED, POLICY, reasons
            self._save(record)
            if before != (REFUSED, POLICY, reasons):
                self.registry.event(
                    "refused",
                    name,
                    group,
                    {"by": POLICY, "reasons": reasons, "seen": record.seen},
                )
        return self._answer(record)

    def _rejoins(self, record: Record) -> bool:
        """It joined by asking, and asks again."""
        return (
            record.state in (ACCEPTED, ACTIVE)
            and self.fleet.get(record.drone) is not None
        )

    async def _decide(self, record: Record) -> Tuple[str, List[str]]:
        """opa's decision: refuse, ask or accept, and the reasons. Anything
        but a clean answer refuses."""
        try:
            result = await self.opa.query("gcs/onboard/decision", self._input(record))
        except OpaError as e:
            return "refuse", [f"no decision: {e}"]
        kind = result.get("result") if isinstance(result, dict) else None
        reasons = result.get("reasons") if isinstance(result, dict) else None
        if (
            kind not in ("refuse", "ask", "accept")
            or not isinstance(reasons, list)
            or not all(isinstance(r, str) for r in reasons)
        ):
            return "refuse", [
                f"opa's decision is not one the gcs can use: {result!r:.200}"
            ]
        return kind, sorted(reasons)

    def _input(self, record: Record) -> Dict[str, Any]:
        """onboard.rego's input for the drone's last call."""
        name = record.drone
        request = record.request or {}
        seen = record.seen or {}
        group = request.get("group")
        rejoins = self._rejoins(record)
        # A drone that asks again is not counted against itself. Any other
        # drone with its name, e.g. one of drones.json, takes the name.
        others = [d for d in self.fleet.all() if not (rejoins and d.name == name)]
        slot = self.onboarding.slots.get(name)
        groups = self.onboarding.groups()
        return {
            "principal": seen.get("principal", ""),
            "source": seen.get("source", ""),
            "mac": seen.get("mac", ""),
            "request": {k: request.get(k) for k in ("name", "sysid", "group", "model")},
            "slot": None
            if slot is None
            else {"sysid": slot.sysid, "group": slot.group, "model": slot.model},
            "state": {
                "drones": sorted(d.name for d in others),
                "members": sum(d.group == group for d in others),
                # You accepted it, or it joined before and asks again.
                "approved": record.approved or rejoins,
            },
            "settings": {
                **self.settings().model_dump(),
                "groups": {g: s.model_dump() for g, s in groups.items()},
            },
        }

    # ------------------------------------------------------------ stage 2

    def may_promote(self, name: str) -> bool:
        """etcd.py asks: a drone that asked to join is promoted once the gcs
        sees its PX4 ready. The others at once (J2)."""
        record = self._get(name)
        if record is None or record.state != ACCEPTED:
            return True
        return record.ready

    async def check(self) -> None:
        """Stage 2, for each accepted drone: ready, active, or failed."""
        async with self._lock:
            for record in self._rows():
                if record.state == ACCEPTED:
                    await self._check_one(record)

    async def _check_one(self, record: Record) -> None:
        name = record.drone
        drone = self.fleet.get(name)
        if drone is None:  # it left: DELETE /drones/<name>
            self._delete(name)
            return
        ready, active, waits = await self._status(drone)
        now = self.wall()
        accepted_for = round(now - record.since, 1)
        if ready and not record.ready:
            record.ready = True
            self.registry.event("ready", name, drone.group, {"after": accepted_for})
        record.waits = waits
        if active:
            record.state, record.since, record.waits = ACTIVE, now, []
            drone.stage = ACTIVE
            self._save(record)
            self.registry.event("active", name, drone.group, {"after": accepted_for})
            self.onboarding.changed()  # opa: it reaches the clusters now
            return
        if now - record.since > self.active_timeout:
            await self._fail(record, drone, waits)
            return
        self._save(record)

    async def _status(self, drone: Drone) -> Tuple[bool, bool, List[str]]:
        """onboard.rego's status: ready, active, and what it waits for."""
        name = drone.name
        joins = self.joins
        in_etcd = joins is not None and name in joins.plan.spares
        beat = self.registry.beat_seen.get(name)
        slot = self.onboarding.slots.get(name)
        status_input = {
            "seen": {
                "heartbeat": self.fleet.connected(drone),
                "position": drone.position is not None,
                "px4": drone.state or "unknown",
                "etcd": joins.state_of(name)
                if joins is not None and in_etcd
                else "none",
                "client": beat is not None
                and self.registry.clock() - beat <= self.registry.lost_after,
            },
            # A spare that asks runs the client: register.py is its package.
            "plan": {"etcd": in_etcd, "client": bool(slot is not None and slot.asks)},
        }
        try:
            result = await self.opa.query("gcs/onboard/status", status_input)
        except OpaError as e:
            return False, False, [f"no status: {e}"]
        if not isinstance(result, dict):
            return (
                False,
                False,
                [f"opa's status is not one the gcs can use: {result!r:.200}"],
            )
        waits = result.get("waits")
        waits = (
            sorted(w for w in waits if isinstance(w, str))
            if isinstance(waits, list)
            else []
        )
        return result.get("ready") is True, result.get("active") is True, waits

    async def _fail(self, record: Record, drone: Drone, waits: List[str]) -> None:
        """Not active in time: out of the fleet and etcd, and SPIRE evicts its
        agent, so that it cannot renew its SVID."""
        name, group = record.drone, drone.group
        record.state, record.since, record.by = FAILED, self.wall(), POLICY
        record.reasons = [f"not active within {self.active_timeout:g} s", *waits]
        self._save(record)
        self.registry.event("failed", name, group, {"reasons": record.reasons})
        try:
            self.onboarding.remove(name)
        except (KeyError, Refused) as e:
            log.warning("%s failed, but it did not leave the fleet: %s", name, e)
        if self.joins is not None:
            self.joins.leave(name)
        if self.identity is not None:
            await self.identity.leave(name)

    async def run(self, period: float = 1.0) -> None:
        while True:
            await self.check()
            await asyncio.sleep(period)

    # ------------------------------------------------------------- views

    def _answer(self, record: Record) -> Answer:
        name = record.drone
        if record.state in (ACCEPTED, ACTIVE) and record.reasons:
            # It joined, but the policy refused its last ask: it stays stopped.
            return Answer(
                403,
                {
                    "state": REFUSED,
                    "drone": name,
                    "by": POLICY,
                    "joined": record.state,
                    "reasons": record.reasons,
                },
            )
        if record.state in (ACCEPTED, ACTIVE):
            drone = self.fleet.get(name)
            slot = self.onboarding.slots.get(name)
            return Answer(
                200,
                {
                    "state": record.state,
                    "drone": name,
                    "group": None if drone is None else drone.group,
                    "mavlink": None
                    if slot is None
                    else {"sysid": slot.sysid, "port": slot.mavlink_port},
                },
            )
        if record.state in (PENDING, APPROVED):
            return Answer(
                202, {"state": record.state, "drone": name, "reasons": record.reasons}
            )
        return Answer(
            403,
            {
                "state": record.state,
                "drone": name,
                "by": record.by,
                "reasons": record.reasons,
            },
        )

    def _view(self, record: Record, now: Optional[float] = None) -> Dict[str, Any]:
        now = self.wall() if now is None else now
        return {
            "drone": record.drone,
            "state": record.state,
            "by": record.by,
            "approved": record.approved,
            "reasons": record.reasons,
            "ready": record.ready,
            "waits": record.waits,
            "since": round(now - record.since, 1),  # seconds ago
            "asked": None if record.asked is None else round(now - record.asked, 1),
            "request": record.request,
            "seen": record.seen,
        }

    def view(self) -> Dict[str, Any]:
        """GET /onboarding: your lists, each group's accept, and each drone
        that asked: its state, and why."""
        now = self.wall()
        return {
            "settings": self.settings().model_dump(),
            "accept": {g: s.accept for g, s in self.onboarding.groups().items()},
            "active_timeout": self.active_timeout,
            "drones": [self._view(r, now) for r in self._rows()],
        }

    def _group(self, record: Record) -> Optional[str]:
        drone = self.fleet.get(record.drone)
        if drone is not None:
            return drone.group
        if record.request is not None:
            return record.request.get("group")
        slot = self.onboarding.slots.get(record.drone)
        return None if slot is None else slot.group

    # ----------------------------------------------------------- storage

    _COLUMNS = (
        "drone, state, since, by, reasons, approved, request, seen, asked, ready, waits"
    )

    def _rows(self) -> List[Record]:
        rows = self.db.execute(
            f"SELECT {self._COLUMNS} FROM registrations ORDER BY drone"
        ).fetchall()
        return [self._record(row) for row in rows]

    def _get(self, name: str) -> Optional[Record]:
        row = self.db.execute(
            f"SELECT {self._COLUMNS} FROM registrations WHERE drone = ?", (name,)
        ).fetchone()
        return None if row is None else self._record(row)

    @staticmethod
    def _record(row: Tuple[Any, ...]) -> Record:
        (
            drone,
            state,
            since,
            by,
            reasons,
            approved,
            request,
            seen,
            asked,
            ready,
            waits,
        ) = row
        return Record(
            drone=drone,
            state=state,
            since=since,
            by=by,
            reasons=json.loads(reasons),
            approved=bool(approved),
            request=None if request is None else json.loads(request),
            seen=None if seen is None else json.loads(seen),
            asked=asked,
            ready=bool(ready),
            waits=json.loads(waits),
        )

    def _save(self, record: Record) -> None:
        self.db.execute(
            f"INSERT OR REPLACE INTO registrations ({self._COLUMNS}) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                record.drone,
                record.state,
                record.since,
                record.by,
                json.dumps(record.reasons),
                int(record.approved),
                None if record.request is None else json.dumps(record.request),
                None if record.seen is None else json.dumps(record.seen),
                record.asked,
                int(record.ready),
                json.dumps(record.waits),
            ),
        )

    def _delete(self, name: str) -> None:
        self.db.execute("DELETE FROM registrations WHERE drone = ?", (name,))
