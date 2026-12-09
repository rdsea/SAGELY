"""A spare's way into etcd (step J2; the gcs's etcd.py). entrypoint_etcd.sh
runs it when the spare's etcd has no data:

    python3 -m client_drone.join <drone> [--config PATH] [--timeout S]

It asks the gcs's drone door to join (POST /etcd/join), then reads the answer
(GET /etcd/join) until it is ready. Then it prints one line for the
entrypoint: the cluster state (new or existing), the --initial-cluster list,
the drone's group, and its slot's group. It ends with 1 when the time is up,
and the entrypoint asks again.

Until you admit the spare, the uplink's opa refuses its calls (403): it waits.
"""

import argparse
import logging
import re
import sys
import time
from typing import Any, Callable, List, Optional

import requests

from .member import GROUP_NAME, Door, load

log = logging.getLogger("join")

MEMBER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,62}=http://[0-9.]+:[0-9]{1,5}$")
FAILED_PAUSE = 10.0  # s before it asks again after a failed join


def line(answer: Any) -> Optional[str]:
    """The entrypoint's line from a ready answer; None if it is not one."""
    if not isinstance(answer, dict):
        return None
    state = answer.get("initial_cluster_state")
    cluster = answer.get("initial_cluster")
    group, planned = answer.get("group"), answer.get("planned")
    if (
        state not in ("new", "existing")
        or not isinstance(cluster, str)
        or not all(MEMBER.match(item) for item in cluster.split(","))
        or not isinstance(group, str)
        or not GROUP_NAME.match(group)
        or not isinstance(planned, str)
        or not GROUP_NAME.match(planned)
    ):
        return None
    return f"{state} {cluster} {group} {planned}"


def join(
    door: Door,
    group: str,
    timeout: float,
    poll: float = 2.0,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> Optional[str]:
    """Ask, then read the answer until it is ready. None when the time is up."""
    deadline = clock() + timeout
    asked = False
    said = None
    while clock() < deadline:
        pause = poll
        try:
            if asked:
                answer = door.call("GET", "/etcd/join", group)
            else:
                answer = door.call("POST", "/etcd/join", group)
                asked = True
        except requests.HTTPError as e:
            status = None if e.response is None else e.response.status_code
            if status == 403:
                state = "the gcs refuses the call (403): admit the spare first"
            else:
                body = "" if e.response is None else e.response.text[:200]
                state = f"the gcs answers {status}: {body}"
            asked = False  # ask again once it lets the spare in
        except (requests.RequestException, ValueError) as e:
            state = f"cannot reach the gcs: {e}"
        else:
            kind = answer.get("state") if isinstance(answer, dict) else None
            if kind == "ready":
                ready = line(answer)
                if ready is not None:
                    return ready
                state = f"the gcs's answer is not one to start etcd with: {answer!r}"
                asked, pause = False, FAILED_PAUSE
            elif kind == "failed":
                state = f"the join failed: {answer.get('why')}; it asks again"
                asked, pause = False, FAILED_PAUSE
            elif kind == "waiting":
                state = f"waits: {answer.get('why')}"
            else:  # "none": the gcs has no join for it (a new container of the gcs)
                state = f"the gcs has no join for it: {answer!r}"
                asked = False
        if state != said:
            log.info("%s: %s", door.name, state)
            said = state
        sleep(min(pause, max(0.0, deadline - clock())))
    return None


def main(argv: Optional[List[str]] = None) -> int:
    logging.basicConfig(
        level=logging.INFO, format="%(levelname)s %(name)s: %(message)s"
    )
    parser = argparse.ArgumentParser(prog="python3 -m client_drone.join")
    parser.add_argument("drone")
    parser.add_argument("--config", default="../config/client_config.yaml")
    parser.add_argument("--timeout", type=float, default=600.0)
    args = parser.parse_args(argv)
    try:
        settings, _ = load(args.config, args.drone)
    except (OSError, ValueError) as e:
        print(f"join: {e}", file=sys.stderr)
        return 2
    door = Door(settings.server_url, settings.name)
    ready = join(door, settings.group, args.timeout)
    if ready is None:
        print(f"join: no answer within {args.timeout:g} s", file=sys.stderr)
        return 1
    print(ready)
    return 0


if __name__ == "__main__":
    sys.exit(main())
