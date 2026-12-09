"""The operator's commands (ground services plan, 5.2), as MAVLink commands to PX4."""

import asyncio
import math
from typing import Any, Dict

from pymavlink.dialects.v20 import common as mavlink

from .config import Settings
from .fleet import Drone, Fleet
from .link import Link

COMMANDS = ("arm", "disarm", "takeoff", "land", "rtl", "hold")
NAN = math.nan
# PX4's custom mode for Hold: main mode AUTO, sub mode LOITER (px4_custom_mode.h).
AUTO, LOITER = 4, 3
STATUS_WAIT = 0.2  # seconds to wait for PX4's STATUSTEXT after a refusal


async def run(
    link: Link, fleet: Fleet, drone: Drone, do: str, alt: float, settings: Settings
) -> Dict[str, Any]:
    """Run one command on one drone: {"result": ...}, and "reason" when PX4 said why."""
    if do not in COMMANDS:
        raise ValueError(f"unknown command {do!r}")
    if not fleet.connected(drone):
        return {"result": "offline"}
    started = fleet.clock()

    async def send(command: int, *params: float) -> str:
        return await link.command(
            drone.sysid,
            command,
            params,
            timeout=settings.timeout,
            retries=settings.retries,
        )

    arm = mavlink.MAV_CMD_COMPONENT_ARM_DISARM
    if do == "arm":
        result = await send(arm, 1)
    elif do == "disarm":
        result = await send(arm, 0)
    elif do == "takeoff":
        position = drone.position
        if position is None:
            return {"result": "failed", "reason": "no position from the drone yet"}
        # PX4 reads the takeoff altitude above mean sea level: home + alt.
        target = position.alt - position.rel_alt + alt
        # As PX4's own `commander takeoff`: Takeoff mode first, then arm. PX4
        # does not arm in Land, Return and a few other modes
        # (ModeUtil/mode_requirements.cpp), and a `land` leaves a drone that
        # is on the ground in Land.
        result = await send(mavlink.MAV_CMD_NAV_TAKEOFF, 0, 0, 0, NAN, NAN, NAN, target)
        if result == "accepted" and not drone.armed:
            result = await send(arm, 1)
            if result != "accepted":
                return await _answer(fleet, drone, result, started, step="arm")
    elif do == "land":
        result = await send(mavlink.MAV_CMD_NAV_LAND, 0, 0, 0, NAN, NAN, NAN, NAN)
    elif do == "rtl":
        result = await send(mavlink.MAV_CMD_NAV_RETURN_TO_LAUNCH)
    else:  # hold
        result = await send(
            mavlink.MAV_CMD_DO_SET_MODE,
            mavlink.MAV_MODE_FLAG_CUSTOM_MODE_ENABLED,
            AUTO,
            LOITER,
        )
    return await _answer(fleet, drone, result, started)


async def _answer(
    fleet: Fleet, drone: Drone, result: str, started: float, step: str = ""
) -> Dict[str, Any]:
    answer: Dict[str, Any] = {"result": result}
    if step:
        answer["step"] = step
    if result in ("temporarily_rejected", "denied", "failed"):
        # PX4 says why in a STATUSTEXT, often just after the ack.
        if drone.status_seen is None or drone.status_seen < started:
            await asyncio.sleep(STATUS_WAIT)
        if drone.status_seen is not None and drone.status_seen >= started:
            answer["reason"] = drone.status_text
    return answer
