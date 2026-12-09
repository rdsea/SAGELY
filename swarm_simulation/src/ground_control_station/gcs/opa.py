"""opa's data (step J1): the gcs keeps opa's data.drones equal to its fleet.

opa loads drones.json when it starts, so it knows the drones of the plan. The
gcs replaces that list through opa's API, PUT /v1/data/drones, when a drone
joins or leaves, and every 10 s. opa keeps what the API writes in memory only:
after an opa restart, it has drones.json's list again until the next write.

opa allows the write: it refuses API writes only under a bundle's roots, and
drones.json is a plain file (OPA 1.22.2, server.go: checkPathScope).

Since step J4, the gcs also asks opa for its onboarding decisions (query):
onboard.rego, with the GCS's settings in the input, so that opa keeps no
state and its decision log shows what it checked.
"""

import asyncio
import json
import logging
import urllib.request
from typing import Any, Dict, List

from .fleet import Fleet

log = logging.getLogger("gcs.opa")


def drones_data(fleet: Fleet) -> List[Dict[str, Any]]:
    """data.drones, as drones.json has it, and each drone's stage (J4).
    door.rego reads the names, the addresses and the stages."""
    return [
        {
            "name": d.name,
            "sysid": d.sysid,
            "group": d.group,
            "address": d.address,
            "stage": d.stage,
        }
        for d in fleet.all()
    ]


class OpaError(Exception):
    """opa gave no answer that the gcs can use."""


class OpaData:
    def __init__(
        self, url: str, fleet: Fleet, period: float = 10.0, timeout: float = 2.0
    ) -> None:
        self.base = url.rstrip("/")
        self.url = self.base + "/v1/data/drones"
        self.fleet = fleet
        self.period = period
        self.timeout = timeout
        self.writes = 0
        self.error = ""  # why the last write failed; empty after a good one
        self._changed = asyncio.Event()

    def changed(self) -> None:
        """The fleet changed: write now."""
        self._changed.set()

    def _put(self, body: bytes) -> None:
        request = urllib.request.Request(
            self.url,
            data=body,
            method="PUT",
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(request, timeout=self.timeout) as answer:
            if answer.status != 204:
                raise OSError(f"opa answered {answer.status}")

    async def write(self) -> bool:
        body = json.dumps(drones_data(self.fleet)).encode()
        try:
            await asyncio.to_thread(self._put, body)
        except OSError as e:  # urllib's errors too
            if str(e) != self.error:
                log.warning("cannot give opa the drones: %s", e)
            self.error = str(e)
            return False
        if self.error:
            log.info("opa has the drones again")
        self.error = ""
        self.writes += 1
        return True

    def _post(self, path: str, body: bytes) -> Any:
        request = urllib.request.Request(
            f"{self.base}/v1/data/{path}",
            data=body,
            method="POST",
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(request, timeout=self.timeout) as answer:
            return json.loads(answer.read())

    async def query(self, path: str, input: Dict[str, Any]) -> Any:
        """A rule's value for this input (J4), e.g. gcs/onboard/decision.
        Raises OpaError when opa fails, or the rule has no value."""
        body = json.dumps({"input": input}).encode()
        try:
            answer = await asyncio.to_thread(self._post, path, body)
        except (OSError, ValueError) as e:  # urllib's errors too
            raise OpaError(f"opa: {e}") from None
        if not isinstance(answer, dict) or "result" not in answer:
            raise OpaError(f"opa has no value for {path}")
        return answer["result"]

    async def run(self) -> None:
        while True:
            self._changed.clear()
            await self.write()
            try:
                await asyncio.wait_for(self._changed.wait(), self.period)
            except asyncio.TimeoutError:
                pass

    def view(self) -> Dict[str, Any]:
        return {"url": self.url, "writes": self.writes, "error": self.error or None}
