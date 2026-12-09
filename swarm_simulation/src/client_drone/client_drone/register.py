"""A spare's first step (step J4; the gcs's register.py). onboard.sh runs it
before the spare's PX4 and etcd start:

    python3 -m client_drone.register <drone> [--config PATH] [--out FILE]

It asks the gcs's drone door to join (POST /register), through the drone's
Envoy, which adds mTLS with the drone's SVID (J3). Then it reads the answer
(GET /register) until the gcs accepts the drone. It writes the answer to the
out file, which PX4 and etcd wait for, and ends with 0. It ends with 1 when
the time is up, and onboard.sh asks again.

It says its name, MAVLink ID, group and model (client_config.yaml, from
generate), and its clock. The gcs sees the rest itself: the SVID, and the
address and MAC of the drone's Envoy.

- 200: accepted. 202: it waits for you (pending), or you accepted it before
  it asked (approved): it reads the answer every few seconds.
- 403 with reasons: the gcs refused it. The policy's refusal lasts until it
  asks again, so it asks again after a pause. Your refusal, and a failure,
  last until you forget it on the gcs: it keeps asking, so that it goes on
  once you do.
- 403 without reasons: the door's opa refused the call. Its SPIRE agent has
  no SVID yet (./spire_tokens.sh), or the SVID names another drone.
- 404: the gcs has no request from it (a new gcs container), or takes no
  requests (it runs without SPIRE).
"""

import argparse
import json
import logging
import os
import sys
import tempfile
import time
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional

import requests
import yaml

from .member import GROUP_NAME, Door

log = logging.getLogger("register")

POLL = 3.0  # s between GETs while the gcs waits for you
REFUSED_PAUSE = 30.0  # s before it asks again after a refusal
ERROR_PAUSE = 10.0  # s after an answer that it cannot use, or none
OUT = "/run/sagely/accepted.json"


@dataclass(frozen=True)
class Request:
    """What the drone says about itself, from its entry in client_config.yaml."""

    name: str
    sysid: int
    group: str
    model: str
    server_url: str  # the drone door, through the drone's Envoy

    def body(self, now: float) -> Dict[str, Any]:
        return {
            "name": self.name,
            "sysid": self.sysid,
            "group": self.group,
            "model": self.model,
            "time": now,
        }


def load(path: str, drone_id: str) -> Request:
    """The drone's entry: device_id, group_id, server_url, sysid and model."""
    with open(path) as f:
        data = yaml.safe_load(f) or {}
    entry = data.get(drone_id) if isinstance(data, dict) else None
    if not isinstance(entry, dict):
        raise ValueError(f"{path} has no entry for drone {drone_id!r}")
    need = ("device_id", "group_id", "server_url", "sysid", "model")
    missing = [key for key in need if entry.get(key) in (None, "")]
    if missing:
        raise ValueError(f"{path}: {drone_id} has no {', '.join(missing)}")
    sysid = entry["sysid"]
    if isinstance(sysid, bool) or not isinstance(sysid, int) or not 0 < sysid < 256:
        raise ValueError(f"{path}: {drone_id}: sysid {sysid!r} is not from 1 to 255")
    group = str(entry["group_id"])
    if not GROUP_NAME.match(group):
        raise ValueError(f"{path}: {drone_id}: group_id {group!r} is not a group name")
    return Request(
        name=str(entry["device_id"]),
        sysid=sysid,
        group=group,
        model=str(entry["model"]),
        server_url=str(entry["server_url"]).rstrip("/"),
    )


def accepted(answer: Any, request: Request) -> Optional[Dict[str, Any]]:
    """The gcs's accept, checked; None if it is not one to start with."""
    if not isinstance(answer, dict) or answer.get("state") not in (
        "accepted",
        "active",
    ):
        return None
    group = answer.get("group")
    mavlink = answer.get("mavlink")
    if (
        answer.get("drone") != request.name
        or not isinstance(group, str)
        or not GROUP_NAME.match(group)
        or not isinstance(mavlink, dict)
        or mavlink.get("sysid") != request.sysid
    ):
        return None
    return {
        "state": answer["state"],
        "drone": request.name,
        "group": group,
        "mavlink": {"sysid": request.sysid, "port": mavlink.get("port")},
    }


def _body(response: Optional[requests.Response]) -> Any:
    if response is None:
        return None
    try:
        return response.json()
    except ValueError:
        return None


def _reasons(answer: Dict[str, Any]) -> str:
    reasons = answer.get("reasons")
    if isinstance(reasons, list) and reasons:
        return "; ".join(str(r) for r in reasons)
    return "no reason given"


def register(
    door: Door,
    request: Request,
    timeout: float,
    poll: float = POLL,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    wall: Callable[[], float] = time.time,
) -> Optional[Dict[str, Any]]:
    """Ask, then read the answer until the gcs accepts the drone. None when
    the time is up."""
    deadline = clock() + timeout
    asked = False
    said = None
    while clock() < deadline:
        pause = poll
        try:
            if asked:
                answer = door.call("GET", "/register", request.group)
            else:
                body = request.body(wall())
                answer = door.call("POST", "/register", request.group, json=body)
                asked = True
        except requests.HTTPError as e:
            status = None if e.response is None else e.response.status_code
            body = _body(e.response)
            state = body.get("state") if isinstance(body, dict) else None
            asked = False  # it asks again
            if status == 403 and state in ("refused", "failed"):
                by = body.get("by") or "the gcs"
                what = f"{state} by {by}: {_reasons(body)}"
                pause = REFUSED_PAUSE
            elif status == 403:
                what = (
                    "the door refuses the call (403): its SPIRE agent has no SVID "
                    "yet, or the SVID names another drone"
                )
                pause = ERROR_PAUSE
            elif status == 404 and state == "none":
                what = "the gcs has no request from it: it asks again"
            else:
                text = "" if e.response is None else e.response.text[:200]
                what = f"the gcs answers {status}: {text}"
                pause = ERROR_PAUSE
        except (requests.RequestException, ValueError) as e:
            what = f"cannot reach the gcs: {e}"
            asked, pause = False, ERROR_PAUSE
        else:
            state = answer.get("state") if isinstance(answer, dict) else None
            if state in ("accepted", "active"):
                good = accepted(answer, request)
                if good is not None:
                    log.info("%s: %s in group %s", door.name, state, good["group"])
                    return good
                what = f"the gcs's answer is not one to start with: {answer!r:.200}"
                asked, pause = False, ERROR_PAUSE
            elif state in ("pending", "approved"):
                what = f"waits ({state}): {_reasons(answer)}"
            else:
                what = f"the gcs's answer is not one it knows: {answer!r:.200}"
                asked, pause = False, ERROR_PAUSE
        if what != said:
            log.info("%s: %s", door.name, what)
            said = what
        sleep(min(pause, max(0.0, deadline - clock())))
    return None


def write(path: str, answer: Dict[str, Any]) -> None:
    """At once: PX4 and etcd start when the file has content."""
    folder = os.path.dirname(path) or "."
    fd, scratch = tempfile.mkstemp(dir=folder, prefix=".accepted.")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(answer, f)
            f.write("\n")
        os.chmod(scratch, 0o644)
        os.replace(scratch, path)
    except BaseException:
        os.unlink(scratch)
        raise


def main(argv: Optional[List[str]] = None) -> int:
    logging.basicConfig(
        level=logging.INFO, format="%(levelname)s %(name)s: %(message)s"
    )
    parser = argparse.ArgumentParser(prog="python3 -m client_drone.register")
    parser.add_argument("drone")
    parser.add_argument("--config", default="../config/client_config.yaml")
    parser.add_argument("--out", default=OUT)
    parser.add_argument("--timeout", type=float, default=600.0)
    args = parser.parse_args(argv)
    try:
        request = load(args.config, args.drone)
    except (OSError, ValueError, yaml.YAMLError) as e:
        print(f"register: {e}", file=sys.stderr)
        return 2
    door = Door(request.server_url, request.name)
    answer = register(door, request, args.timeout)
    if answer is None:
        print(f"register: not accepted within {args.timeout:g} s", file=sys.stderr)
        return 1
    try:
        write(args.out, answer)
    except OSError as e:
        print(f"register: {args.out}: {e}", file=sys.stderr)
        return 2
    print(json.dumps(answer))
    return 0


if __name__ == "__main__":
    sys.exit(main())
