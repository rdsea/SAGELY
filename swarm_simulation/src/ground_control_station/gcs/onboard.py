"""Onboarding, step J1 (doc/20261203-design-join-and-missions.md): the groups
that the gcs defines, the spares' slots, and drones that join and leave at
runtime.

- The gcs owns its groups. Each has settings: how many drones it may hold, and
  which models it takes. generate seeds them from the infra file
  (ground/onboard/groups.json). The gcs reads the seed only for the groups it
  does not know yet, so your changes stay.
- A slot is a spare that generate prepared: its name, MAVLink ID, group,
  model, address and MAVLink port (ground/onboard/slots.json). gcs_router has
  its port from the start; the fleet ignores its ID until it joins.
- You admit a spare (POST /slots/<name>/admit), into its own group or another.
  The gcs checks the group, then adds the drone to its fleet and registry, and
  opa's data follows (opa.py).
- Since step J4, a spare with SPIRE asks to join itself (register.py): its slot
  says `asks`. The policy and you decide, and enter() adds it to the fleet. A
  group's `accept` says who accepts its drones: you (operator), or the policy
  alone (policy).

What must outlive a restart is in the registry's SQLite file: the settings, and
the spares that joined.
"""

import json
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .fleet import Drone, Fleet, parse_drone
from .registry import Registry

SCHEMA = """
CREATE TABLE IF NOT EXISTS group_settings (
    name TEXT PRIMARY KEY,
    data TEXT NOT NULL
);
-- The spares that joined: they join again when the gcs restarts.
CREATE TABLE IF NOT EXISTS joined (
    drone TEXT PRIMARY KEY
);
"""

NAME = r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,62}$"
MAX_DRONES = 139  # the drone numbers 101 to 239 (scenario/schema.py)


class GroupSettings(BaseModel):
    """A group, as the gcs defines it."""

    model_config = ConfigDict(extra="forbid")

    max_drones: int = Field(
        ge=0, le=MAX_DRONES, description="how many drones the group may hold"
    )
    models: List[str] = Field(
        min_length=1, description="the models it takes, e.g. x500"
    )
    accept: Literal["operator", "policy"] = Field(
        "operator",
        description="who accepts a drone that asks to join (J4): you, or the "
        "policy alone",
    )


@dataclass(frozen=True)
class Slot:
    """A spare, as generate prepared it."""

    name: str
    sysid: int
    group: str  # the group of the infra file; you may admit it into another
    model: str
    address: str  # its swarm_net address
    host: str  # the machine of its folder
    mavlink_port: int  # its port on gcs_router
    asks: bool = False  # J4: it asks to join itself (POST /register)


class Refused(Exception):
    """The gcs does not admit the drone, or does not let it go."""

    def __init__(self, reasons: List[str]) -> None:
        super().__init__("; ".join(reasons))
        self.reasons = reasons


def _read(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        raise ValueError(f"{path}: {e}") from None


def load_slots(path: Path) -> Dict[str, Slot]:
    """ground/onboard/slots.json: {"slots": [{name, sysid, group, model,
    address, host, mavlink_port, asks}]}; asks is optional (J4)."""
    data = _read(path)
    entries = data.get("slots") if isinstance(data, dict) else None
    if not isinstance(entries, list):
        raise ValueError(f'{path}: write {{"slots": [...]}}')
    slots: Dict[str, Slot] = {}
    for i, entry in enumerate(entries):
        try:
            slot = _slot(entry)
        except (KeyError, TypeError, ValueError) as e:
            raise ValueError(f"{path}: slots[{i}]: {e}") from None
        if slot.name in slots:
            raise ValueError(f"{path}: slot {slot.name} is there twice")
        slots[slot.name] = slot
    return slots


_SLOT_KEYS = {"name", "sysid", "group", "model", "address", "host", "mavlink_port"}


def _slot(entry: Any) -> Slot:
    if not isinstance(entry, dict):
        raise TypeError("write an object")
    if set(entry) - {"asks"} != _SLOT_KEYS:
        raise ValueError(f"write the keys {sorted(_SLOT_KEYS)}, and asks if it asks")
    asks = entry.get("asks", False)
    if not isinstance(asks, bool):
        raise ValueError("asks: write true or false")
    drone = parse_drone({k: entry[k] for k in ("name", "sysid", "group", "address")})
    for key in ("model", "host"):
        if not isinstance(entry[key], str) or not entry[key]:
            raise ValueError(f"{key}: write a text")
    port = entry["mavlink_port"]
    if isinstance(port, bool) or not isinstance(port, int) or not 0 < port < 65536:
        raise ValueError("mavlink_port: write a port number")
    return Slot(
        name=drone.name,
        sysid=drone.sysid,
        group=drone.group,
        model=entry["model"],
        address=drone.address,
        host=entry["host"],
        mavlink_port=port,
        asks=asks,
    )


def load_groups(path: Path) -> Dict[str, GroupSettings]:
    """ground/onboard/groups.json: {"groups": {name: {max_drones, models}}}."""
    data = _read(path)
    groups = data.get("groups") if isinstance(data, dict) else None
    if not isinstance(groups, dict):
        raise ValueError(f'{path}: write {{"groups": {{...}}}}')
    seed = {}
    for name, entry in groups.items():
        try:
            seed[name] = GroupSettings.model_validate(entry)
        except ValidationError as e:
            error = e.errors()[0]
            where = ".".join(str(part) for part in error["loc"])
            raise ValueError(f"{path}: groups.{name}.{where}: {error['msg']}") from None
    return seed


class Onboarding:
    def __init__(
        self,
        fleet: Fleet,
        registry: Registry,
        slots: Dict[str, Slot],
        seed: Dict[str, GroupSettings],
        changed: Callable[[], None] = lambda: None,
    ) -> None:
        self.fleet = fleet
        self.registry = registry
        self.slots = slots
        self.changed = changed  # the fleet changed: opa's data must follow
        self.db = registry.db
        self.db.executescript(SCHEMA)
        for name, settings in seed.items():
            self.db.execute(
                "INSERT OR IGNORE INTO group_settings VALUES (?, ?)",
                (name, settings.model_dump_json()),
            )
        # The spares that joined before a restart join again, in the group
        # that the registry has for them.
        for (name,) in self.db.execute("SELECT drone FROM joined").fetchall():
            slot = slots.get(name)
            if slot is None or self._twin(slot) is not None:
                why = "no slot" if slot is None else "its slot is taken"
                self.db.execute("DELETE FROM joined WHERE drone = ?", (name,))
                gone = Drone(name=name, sysid=1, group=self._group_of(name) or "")
                registry.leave(gone)
                registry.event("left", name, gone.group or None, {"why": why})
                continue
            drone = self._drone(slot, slot.group)
            registry.join(drone, restore=True)
            fleet.add(drone)

    # ------------------------------------------------------------ the groups

    def groups(self) -> Dict[str, GroupSettings]:
        rows = self.db.execute("SELECT name, data FROM group_settings ORDER BY name")
        return {
            name: GroupSettings.model_validate_json(data)
            for name, data in rows.fetchall()
        }

    def settings(self, group: str) -> Optional[GroupSettings]:
        row = self.db.execute(
            "SELECT data FROM group_settings WHERE name = ?", (group,)
        ).fetchone()
        return None if row is None else GroupSettings.model_validate_json(row[0])

    def set_settings(self, group: str, settings: GroupSettings) -> None:
        """Define a group, or change its settings. A smaller max_drones takes
        no drone out: it stops new ones."""
        before = self.settings(group)
        self.db.execute(
            "INSERT INTO group_settings VALUES (?, ?) "
            "ON CONFLICT(name) DO UPDATE SET data = excluded.data",
            (group, settings.model_dump_json()),
        )
        self.registry.event(
            "group_settings",
            None,
            group,
            {
                "settings": settings.model_dump(),
                "before": None if before is None else before.model_dump(),
            },
        )

    # ------------------------------------------------------------- the slots

    def joined(self) -> List[str]:
        return [name for (name,) in self.db.execute("SELECT drone FROM joined")]

    def slots_view(self) -> List[Dict[str, Any]]:
        """Each slot, and whether its spare has joined."""
        joined = set(self.joined())
        return [
            {**asdict(slot), "joined": slot.name in joined}
            for slot in self.slots.values()
        ]

    def admit(self, name: str, group: Optional[str] = None) -> Drone:
        """Add a spare to the fleet, in its slot's group or in another.
        Raises KeyError for no such slot, and Refused with the reasons."""
        slot = self.slots[name]
        if self.fleet.get(name) is not None:
            raise Refused([f"{name} has joined already"])
        group = group or slot.group
        reasons = self._check(slot, group)
        if reasons:
            self.registry.event("refused", name, group, {"reasons": reasons})
            raise Refused(reasons)
        drone = self._enter(slot, group)
        detail = {} if group == slot.group else {"planned": slot.group}
        self.registry.event("admitted", name, group, detail)
        return drone

    def enter(self, name: str, group: str, stage: str) -> Drone:
        """J4: a spare that asked joins the fleet, once the policy, or you,
        accepted it. The policy checked the group; this checks nothing. Raises
        KeyError for no such slot, and ValueError when the fleet has its name
        or MAVLink ID."""
        return self._enter(self.slots[name], group, stage)

    def _enter(self, slot: Slot, group: str, stage: str = "active") -> Drone:
        drone = self._drone(slot, group)
        drone.stage = stage
        self.fleet.add(drone)
        self.registry.join(drone)
        self.db.execute("INSERT OR IGNORE INTO joined VALUES (?)", (slot.name,))
        self.changed()
        return drone

    def remove(self, name: str) -> Drone:
        """Take a spare that joined out of the fleet. Raises KeyError for no
        such drone, and Refused for a drone of drones.json."""
        drone = self.fleet.get(name)
        if drone is None:
            raise KeyError(name)
        if name not in self.joined():
            raise Refused(
                [
                    f"{name} is in drones.json, so it comes back when the gcs "
                    "starts again; only a spare that joined can leave"
                ]
            )
        self.fleet.remove(name)
        self.registry.leave(drone)
        self.db.execute("DELETE FROM joined WHERE drone = ?", (name,))
        self.registry.event("left", name, drone.group)
        self.changed()
        return drone

    def _check(self, slot: Slot, group: str) -> List[str]:
        settings = self.settings(group)
        if settings is None:
            return [
                f"the gcs has no group {group}; define it first: "
                f"PUT /groups/{group}/settings"
            ]
        reasons = []
        members = len(self.fleet.group(group))
        if members >= settings.max_drones:
            reasons.append(
                f"group {group} is full: {members} of {settings.max_drones} drones"
            )
        if slot.model not in settings.models:
            reasons.append(
                f"group {group} takes {', '.join(settings.models)}, not {slot.model}"
            )
        twin = self._twin(slot)
        if twin is not None:
            reasons.append(
                f"{twin.name} has the MAVLink ID {twin.sysid} and the address "
                f"{twin.address}; the slot wants {slot.sysid} and {slot.address}"
            )
        return reasons

    def _twin(self, slot: Slot) -> Optional[Drone]:
        """Another drone with the slot's MAVLink ID or address."""
        return next(
            (
                d
                for d in self.fleet.all()
                if d.sysid == slot.sysid or (slot.address and d.address == slot.address)
            ),
            None,
        )

    def _group_of(self, name: str) -> Optional[str]:
        row = self.db.execute(
            "SELECT grp FROM members WHERE drone = ?", (name,)
        ).fetchone()
        return None if row is None else row[0]

    @staticmethod
    def _drone(slot: Slot, group: str) -> Drone:
        return Drone(
            name=slot.name, sysid=slot.sysid, group=group, address=slot.address
        )
