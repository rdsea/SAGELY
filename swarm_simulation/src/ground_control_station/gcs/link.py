"""The gcs's MAVLink link to gcs_router (ground services plan, 5.2).

One UDP socket on the ground's loopback reaches every drone by its sysid:
gcs_router listens there (Mode = Server) and answers the last sender. The gcs
sends its HEARTBEAT once a second, so gcs_router knows it from the start.

Commands follow the MAVLink command protocol: a COMMAND_LONG to (sysid, 1),
then wait for its COMMAND_ACK. Without an ack, send again with confirmation + 1.
"""

import asyncio
import logging
from typing import Any, Callable, Dict, Optional, Sequence, Tuple

from pymavlink.dialects.v20 import common as mavlink

from .config import Address

log = logging.getLogger("gcs.link")

# MAV_RESULT. IN_PROGRESS (5) is not final: the drone is still working.
RESULTS = {
    0: "accepted",
    1: "temporarily_rejected",
    2: "denied",
    3: "unsupported",
    4: "failed",
    6: "cancelled",
}
IN_PROGRESS = 5
AUTOPILOT = 1


class _Writer:
    """pymavlink packs a message and calls write(); this sends it to gcs_router."""

    def __init__(self) -> None:
        self.transport: Optional[asyncio.DatagramTransport] = None

    def write(self, data: bytes) -> None:
        if self.transport is not None and not self.transport.is_closing():
            self.transport.sendto(data)


class Link(asyncio.DatagramProtocol):
    def __init__(
        self,
        router: Address,
        sysid: int,
        on_message: Callable[[Any], None],
        heartbeat_period: float = 1.0,
    ) -> None:
        self.router = router
        self.on_message = on_message
        self.heartbeat_period = heartbeat_period
        self._writer = _Writer()
        self.mav = mavlink.MAVLink(
            self._writer,
            srcSystem=sysid,
            srcComponent=mavlink.MAV_COMP_ID_MISSIONPLANNER,
        )
        self.mav.robust_parsing = True
        self.messages = 0  # messages received, for /health
        self._waiting: Dict[Tuple[int, int], asyncio.Queue] = {}
        self._locks: Dict[int, asyncio.Lock] = {}
        self._heartbeat: Optional[asyncio.Task] = None

    @property
    def sysid(self) -> int:
        return self.mav.srcSystem

    async def open(self) -> None:
        loop = asyncio.get_running_loop()
        transport, _ = await loop.create_datagram_endpoint(
            lambda: self, remote_addr=self.router
        )
        self._writer.transport = transport  # type: ignore[assignment]
        self._heartbeat = asyncio.create_task(self._heartbeats())

    def close(self) -> None:
        if self._heartbeat is not None:
            self._heartbeat.cancel()
        if self._writer.transport is not None:
            self._writer.transport.close()

    # ------------------------------------------------------------ receiving

    def datagram_received(self, data: bytes, addr: Any) -> None:
        try:
            messages = self.mav.parse_buffer(data) or []
        except Exception as e:  # a broken packet must not stop the link
            log.debug("bad packet from %s: %s", addr, e)
            return
        for msg in messages:
            if msg.get_type() == "BAD_DATA":
                continue
            self.messages += 1
            if msg.get_type() == "COMMAND_ACK":
                self._ack(msg)
            self.on_message(msg)

    def error_received(self, exc: Exception) -> None:
        # ICMP "port unreachable" while gcs_router is not up yet.
        log.debug("link: %s", exc)

    def _ack(self, msg: Any) -> None:
        if msg.target_system not in (0, self.sysid):
            return  # the ack of another ground tool's command
        queue = self._waiting.get((msg.get_srcSystem(), msg.command))
        if queue is not None:
            queue.put_nowait(msg)

    # -------------------------------------------------------------- sending

    async def _heartbeats(self) -> None:
        while True:
            self.mav.heartbeat_send(
                mavlink.MAV_TYPE_GCS,
                mavlink.MAV_AUTOPILOT_INVALID,
                0,
                0,
                mavlink.MAV_STATE_ACTIVE,
            )
            await asyncio.sleep(self.heartbeat_period)

    async def command(
        self,
        sysid: int,
        command: int,
        params: Sequence[float] = (),
        timeout: float = 1.0,
        retries: int = 3,
    ) -> str:
        """Send a command to a drone's autopilot. Returns its MAV_RESULT, in
        lower case ("accepted", "denied", ...), or "timeout"."""
        if len(params) > 7:
            raise ValueError("a COMMAND_LONG has 7 parameters")
        values = [float(p) for p in params] + [0.0] * (7 - len(params))
        # One command at a time per drone, so that acks cannot be mixed up.
        lock = self._locks.setdefault(sysid, asyncio.Lock())
        async with lock:
            key = (sysid, command)
            queue: asyncio.Queue = asyncio.Queue()
            self._waiting[key] = queue
            try:
                for confirmation in range(retries):
                    self.mav.command_long_send(
                        sysid, AUTOPILOT, command, confirmation, *values
                    )
                    result = await self._result(queue, timeout)
                    if result is not None:
                        return result
                return "timeout"
            finally:
                del self._waiting[key]

    async def _result(self, queue: asyncio.Queue, timeout: float) -> Optional[str]:
        """The final result of one try, or None if no ack came in time."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while True:
            left = deadline - loop.time()
            if left <= 0:
                return None
            try:
                ack = await asyncio.wait_for(queue.get(), left)
            except asyncio.TimeoutError:
                return None
            if ack.result == IN_PROGRESS:
                deadline = loop.time() + timeout  # still working: wait, do not resend
                continue
            return RESULTS.get(ack.result, f"result {ack.result}")
