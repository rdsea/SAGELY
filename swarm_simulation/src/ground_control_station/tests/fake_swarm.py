"""A fake gcs_router with PX4 drones behind it, for the tests.

It listens as gcs_router does for the gcs (Mode = Server): it answers the last
address that sent to it. Each fake drone sends HEARTBEAT, GLOBAL_POSITION_INT
and SYS_STATUS, and answers a COMMAND_LONG as its behaviour says.
"""

import asyncio
from dataclasses import dataclass, field
from typing import Any, List, Optional, Tuple

from pymavlink.dialects.v20 import common as mavlink

AUTO = 4
TAKEOFF, LOITER, RTL, LAND = 2, 3, 5, 6  # PX4's AUTO sub modes
# PX4's answer to an arm command that its checks refuse. 52 characters, so it
# comes in two pieces; the tab says that PX4 sends it as an event too.
ARMING_DENIED = "Arming denied: Resolve system health failures first\t"


def custom_mode(main: int, sub: int = 0) -> int:
    return (main << 16) | (sub << 24)


@dataclass
class FakeDrone:
    sysid: int
    # accept, deny, silent (no ack), drop_first (no ack to the first try),
    # in_progress (IN_PROGRESS first, then ACCEPTED), deny_arm (refuses to
    # arm, as PX4 does), px4 (refuses to arm in Land or Return, as PX4 does)
    behaviour: str = "accept"
    armed: bool = False
    main: int = AUTO
    sub: int = LOITER  # Hold
    alt: float = 100.0  # metres above mean sea level
    rel_alt: float = 0.0
    # (command, confirmation, params) of each COMMAND_LONG received
    received: List[Tuple[int, int, List[float]]] = field(default_factory=list)
    mav: Optional[mavlink.MAVLink] = None


class _Writer:
    def __init__(self, swarm: "FakeSwarm") -> None:
        self.swarm = swarm

    def write(self, data: bytes) -> None:
        if self.swarm.peer is not None and self.swarm.transport is not None:
            self.swarm.transport.sendto(data, self.swarm.peer)


class FakeSwarm(asyncio.DatagramProtocol):
    def __init__(self, drones: List[FakeDrone], period: float = 0.02) -> None:
        self.drones = {d.sysid: d for d in drones}
        self.period = period
        self.peer: Any = None
        self.transport: Optional[asyncio.DatagramTransport] = None
        self.parser = mavlink.MAVLink(None)
        self.parser.robust_parsing = True
        self.heard: List[Any] = []  # every message from the gcs
        for drone in drones:
            drone.mav = mavlink.MAVLink(
                _Writer(self), srcSystem=drone.sysid, srcComponent=1
            )
        self._task: Optional[asyncio.Task] = None

    async def start(self) -> Tuple[str, int]:
        loop = asyncio.get_running_loop()
        self.transport, _ = await loop.create_datagram_endpoint(
            lambda: self, local_addr=("127.0.0.1", 0)
        )
        self._task = asyncio.create_task(self._telemetry())
        host, port = self.transport.get_extra_info("sockname")[:2]
        return host, port

    def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
        if self.transport is not None:
            self.transport.close()

    def datagram_received(self, data: bytes, addr: Any) -> None:
        self.peer = addr
        for msg in self.parser.parse_buffer(data) or []:
            self.heard.append(msg)
            if msg.get_type() == "COMMAND_LONG":
                drone = self.drones.get(msg.target_system)
                if drone is not None:
                    self._answer(drone, msg)

    def _answer(self, drone: FakeDrone, msg: Any) -> None:
        params = [
            msg.param1,
            msg.param2,
            msg.param3,
            msg.param4,
            msg.param5,
            msg.param6,
            msg.param7,
        ]
        drone.received.append((msg.command, msg.confirmation, params))
        assert drone.mav is not None

        def ack(result: int) -> None:
            drone.mav.command_ack_send(
                msg.command,
                result,
                target_system=msg.get_srcSystem(),
                target_component=msg.get_srcComponent(),
            )

        if drone.behaviour == "silent":
            return
        if drone.behaviour == "drop_first" and msg.confirmation == 0:
            return
        if drone.behaviour == "deny":
            drone.mav.statustext_send(
                mavlink.MAV_SEVERITY_CRITICAL, b"Preflight Fail: test"
            )
            ack(mavlink.MAV_RESULT_DENIED)
            return
        if msg.command == mavlink.MAV_CMD_COMPONENT_ARM_DISARM and params[0] == 1:
            if drone.behaviour == "deny_arm" or (
                drone.behaviour == "px4" and drone.sub in (LAND, RTL)
            ):
                self._long_text(drone, ARMING_DENIED)
                ack(mavlink.MAV_RESULT_TEMPORARILY_REJECTED)
                return
        self._apply(drone, msg.command, params)
        if drone.behaviour == "in_progress":
            ack(mavlink.MAV_RESULT_IN_PROGRESS)
            loop = asyncio.get_running_loop()
            loop.call_later(self.period * 2, ack, mavlink.MAV_RESULT_ACCEPTED)
            return
        ack(mavlink.MAV_RESULT_ACCEPTED)

    @staticmethod
    def _long_text(drone: FakeDrone, text: str) -> None:
        """As PX4: pieces of 50 characters, one id, chunk_seq 0, 1, ..."""
        assert drone.mav is not None
        data = text.encode()
        for seq, start in enumerate(range(0, len(data), 50)):
            drone.mav.statustext_send(
                mavlink.MAV_SEVERITY_CRITICAL,
                data[start : start + 50],
                id=1,
                chunk_seq=seq,
            )

    @staticmethod
    def _apply(drone: FakeDrone, command: int, p: List[float]) -> None:
        if command == mavlink.MAV_CMD_COMPONENT_ARM_DISARM:
            drone.armed = p[0] == 1
        elif command == mavlink.MAV_CMD_NAV_TAKEOFF:
            drone.main, drone.sub = AUTO, TAKEOFF
        elif command == mavlink.MAV_CMD_NAV_LAND:
            drone.main, drone.sub = AUTO, LAND
        elif command == mavlink.MAV_CMD_NAV_RETURN_TO_LAUNCH:
            drone.main, drone.sub = AUTO, RTL
        elif command == mavlink.MAV_CMD_DO_SET_MODE:
            drone.main, drone.sub = int(p[1]), int(p[2])

    async def _telemetry(self) -> None:
        while True:
            for d in self.drones.values():
                assert d.mav is not None
                base = mavlink.MAV_MODE_FLAG_CUSTOM_MODE_ENABLED | (
                    mavlink.MAV_MODE_FLAG_SAFETY_ARMED if d.armed else 0
                )
                d.mav.heartbeat_send(
                    mavlink.MAV_TYPE_QUADROTOR,
                    mavlink.MAV_AUTOPILOT_PX4,
                    base,
                    custom_mode(d.main, d.sub),
                    mavlink.MAV_STATE_ACTIVE if d.armed else mavlink.MAV_STATE_STANDBY,
                )
                d.mav.global_position_int_send(
                    0,
                    int(60.1867 * 1e7),
                    int(24.8283 * 1e7),
                    int(d.alt * 1000),
                    int(d.rel_alt * 1000),
                    0,
                    0,
                    0,
                    0,
                )
                d.mav.sys_status_send(0, 0, 0, 0, 15800, -1, 87, 0, 0, 0, 0, 0, 0)
            await asyncio.sleep(self.period)
