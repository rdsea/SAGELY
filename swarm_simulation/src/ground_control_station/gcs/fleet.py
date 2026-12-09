"""The drones and their state, from MAVLink (ground services plan, 5.2).

The drones come from a file that ./swarmctl generate writes from the placement
(static mode). Since step J1, spares join and leave at runtime (onboard.py).
The registry (W5) keeps each drone's group up to date from its client.
"""

import json
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set

from pymavlink.dialects.v20 import common as mavlink

AUTOPILOT = 1  # the component id of PX4's autopilot

# PX4's custom modes (px4_custom_mode.h): the main mode is in bits 16-23 of
# HEARTBEAT.custom_mode, the sub mode of AUTO in bits 24-31.
MAIN_AUTO = 4
MAIN_MODES = {
    1: "manual",
    2: "altctl",
    3: "posctl",
    5: "acro",
    6: "offboard",
    7: "stabilized",
    8: "rattitude",
    9: "simple",
    10: "termination",
}
AUTO_MODES = {
    1: "ready",
    2: "takeoff",
    3: "hold",  # AUTO_LOITER; PX4 and QGC call it Hold
    4: "mission",
    5: "rtl",
    6: "land",
    8: "follow_target",
    9: "precland",
    10: "vtol_takeoff",
}
STATES = {
    0: "uninit",
    1: "boot",
    2: "calibrating",
    3: "standby",
    4: "active",
    5: "critical",
    6: "emergency",
    7: "poweroff",
    8: "termination",
}


def mode_name(autopilot: int, custom_mode: int) -> str:
    """PX4's flight mode, in lower case, e.g. "hold" or "posctl"."""
    if autopilot != mavlink.MAV_AUTOPILOT_PX4:
        return f"custom {custom_mode}"
    main = (custom_mode >> 16) & 0xFF
    sub = (custom_mode >> 24) & 0xFF
    if main == MAIN_AUTO:
        return AUTO_MODES.get(sub, f"auto {sub}")
    return MAIN_MODES.get(main, f"main {main}")


@dataclass
class Position:
    lat: float  # degrees
    lon: float  # degrees
    alt: float  # metres above mean sea level
    rel_alt: float  # metres above home


@dataclass
class Battery:
    percent: Optional[int]
    voltage: Optional[float]


@dataclass
class Drone:
    name: str
    sysid: int
    group: str  # from drones.json; the registry follows the client's moves (W5)
    address: str = ""  # the drone's radio address
    # J4: a drone that asked to join is "accepted" until the gcs sees it work;
    # then "active". Only an active drone reaches the clusters and takes
    # commands. The others are active from the start.
    stage: str = "active"
    seen: Optional[float] = None  # clock time of the autopilot's last HEARTBEAT
    armed: bool = False
    mode: str = ""
    state: str = ""
    position: Optional[Position] = None
    battery: Optional[Battery] = None
    status_text: str = ""  # PX4's last STATUSTEXT, e.g. why it denied a command
    status_seen: Optional[float] = None
    # The pieces of a long STATUSTEXT so far: its text, id and last chunk_seq.
    status_pieces: str = ""
    status_id: int = 0
    status_seq: int = 0


class Fleet:
    def __init__(
        self,
        drones: List[Drone],
        link_timeout: float = 3.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._by_name: Dict[str, Drone] = {}
        self._by_sysid: Dict[int, Drone] = {}
        for drone in drones:
            if drone.name in self._by_name:
                raise ValueError(f"drone {drone.name} is listed twice")
            if drone.sysid in self._by_sysid:
                other = self._by_sysid[drone.sysid].name
                raise ValueError(
                    f"{drone.name} and {other} have the same sysid {drone.sysid}"
                )
            self._by_name[drone.name] = drone
            self._by_sysid[drone.sysid] = drone
        self.link_timeout = link_timeout
        self.clock = clock
        self.unknown: Set[int] = set()  # vehicles heard that are not in the list

    @classmethod
    def load(cls, path: Path, **kwargs: Any) -> "Fleet":
        """The file of ./swarmctl generate: {"drones": [{name, sysid, group, address}]}."""
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as e:
            raise ValueError(f"{path}: {e}") from None
        entries = data.get("drones") if isinstance(data, dict) else None
        if not isinstance(entries, list):
            raise ValueError(f'{path}: write {{"drones": [...]}}')
        drones = []
        for i, entry in enumerate(entries):
            try:
                drones.append(parse_drone(entry))
            except (KeyError, TypeError, ValueError) as e:
                raise ValueError(f"{path}: drones[{i}]: {e}") from None
        return cls(drones, **kwargs)

    def add(self, drone: Drone) -> None:
        """A drone that joins at runtime (J1). Its MAVLink counts from now on."""
        if drone.name in self._by_name:
            raise ValueError(f"drone {drone.name} is in the list already")
        if drone.sysid in self._by_sysid:
            other = self._by_sysid[drone.sysid].name
            raise ValueError(f"{other} has the sysid {drone.sysid} already")
        self._by_name[drone.name] = drone
        self._by_sysid[drone.sysid] = drone
        self.unknown.discard(drone.sysid)

    def remove(self, name: str) -> Drone:
        """A drone that leaves (J1). Its MAVLink is ignored from now on."""
        drone = self._by_name.pop(name)
        del self._by_sysid[drone.sysid]
        return drone

    def get(self, name: str) -> Optional[Drone]:
        return self._by_name.get(name)

    def by_sysid(self, sysid: int) -> Optional[Drone]:
        return self._by_sysid.get(sysid)

    def all(self) -> List[Drone]:
        return list(self._by_name.values())

    def group(self, group: str) -> List[Drone]:
        return [d for d in self._by_name.values() if d.group == group]

    def connected(self, drone: Drone) -> bool:
        """The autopilot's HEARTBEAT came in the last link_timeout seconds."""
        return drone.seen is not None and self.clock() - drone.seen <= self.link_timeout

    def update(self, msg: Any) -> None:
        """Take one message from the link."""
        kind = msg.get_type()
        drone = self._by_sysid.get(msg.get_srcSystem())
        if drone is None:
            if kind == "HEARTBEAT" and msg.type != mavlink.MAV_TYPE_GCS:
                self.unknown.add(msg.get_srcSystem())
            return
        if kind == "HEARTBEAT":
            # Only the autopilot's: a camera or another component has its own.
            if msg.get_srcComponent() != AUTOPILOT or msg.type == mavlink.MAV_TYPE_GCS:
                return
            drone.seen = self.clock()
            drone.armed = bool(msg.base_mode & mavlink.MAV_MODE_FLAG_SAFETY_ARMED)
            drone.mode = mode_name(msg.autopilot, msg.custom_mode)
            drone.state = STATES.get(msg.system_status, str(msg.system_status))
        elif kind == "GLOBAL_POSITION_INT":
            drone.position = Position(
                lat=msg.lat / 1e7,
                lon=msg.lon / 1e7,
                alt=msg.alt / 1000,
                rel_alt=msg.relative_alt / 1000,
            )
        elif kind == "SYS_STATUS":
            drone.battery = Battery(
                percent=None if msg.battery_remaining < 0 else msg.battery_remaining,
                voltage=None
                if msg.voltage_battery == 0xFFFF
                else msg.voltage_battery / 1000,
            )
        elif kind == "STATUSTEXT":
            # PX4 sends a long text in pieces of 50 characters: one id, and
            # chunk_seq 0, 1, ... (MAVLink 2). Join them; id 0 is a whole text.
            piece = msg.id
            follows = (
                piece != 0
                and piece == drone.status_id
                and msg.chunk_seq == drone.status_seq + 1
            )
            drone.status_pieces = (drone.status_pieces if follows else "") + msg.text
            drone.status_id, drone.status_seq = piece, msg.chunk_seq
            # PX4 ends a text with a tab when it also sends it as an event.
            drone.status_text = drone.status_pieces.rstrip("\t")
            drone.status_seen = self.clock()

    def view(self, drone: Drone) -> Dict[str, Any]:
        """A drone, as the API shows it."""
        now = self.clock()
        position = drone.position
        battery = drone.battery
        return {
            "name": drone.name,
            "sysid": drone.sysid,
            "group": drone.group,
            "address": drone.address,
            "stage": drone.stage,
            "connected": self.connected(drone),
            "last_seen": None if drone.seen is None else round(now - drone.seen, 1),
            "armed": drone.armed,
            "mode": drone.mode,
            "state": drone.state,
            "position": None
            if position is None
            else {
                "lat": round(position.lat, 7),
                "lon": round(position.lon, 7),
                "alt": round(position.alt, 2),
                "rel_alt": round(position.rel_alt, 2),
            },
            "battery": None
            if battery is None
            else {"percent": battery.percent, "voltage": battery.voltage},
            "status_text": drone.status_text,
        }


def parse_drone(entry: Any) -> Drone:
    """One entry of drones.json, checked."""
    if not isinstance(entry, dict):
        raise TypeError("write an object")
    unknown = set(entry) - {"name", "sysid", "group", "address"}
    if unknown:
        raise ValueError(f"unknown keys {sorted(unknown)}")
    name, sysid, group = entry["name"], entry["sysid"], entry["group"]
    address = entry.get("address", "")
    if not isinstance(name, str) or not name:
        raise ValueError("name: write a text")
    if isinstance(sysid, bool) or not isinstance(sysid, int) or not 1 <= sysid <= 255:
        raise ValueError("sysid: write a number from 1 to 255")
    if not isinstance(group, str) or not group:
        raise ValueError("group: write a text")
    if not isinstance(address, str):
        raise ValueError("address: write a text")
    return Drone(name=name, sysid=sysid, group=group, address=address)
