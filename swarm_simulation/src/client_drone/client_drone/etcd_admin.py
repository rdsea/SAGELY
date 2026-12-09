"""etcd's members, through etcdctl (step J2; doc/20261203-design-join-and-missions.md,
4.6 and 4.8).

The gcs asks a running member's client to add a spare as a learner, to promote
it once it is in sync, and to remove a member. python-etcd3 0.12.0 (the drone
image's) knows neither learners nor promote, so this runs the image's etcdctl
(v3.6.0) with -w json.

A member is found by its peer URL: the gcs and etcd both know it before the
member starts, and an added member has no name until it runs. So each step
can run twice:
- add removes a member with the same peer URL first: one left from an earlier
  try (the spare's data is gone, or the answer to the gcs was lost);
- promote of a voting member, and remove of a missing one, have nothing to do.

etcd v3.6.0 refuses some changes for a while (server.go):
- an add, unless this member was connected to all voting members in the last
  5 s ("unhealthy cluster"): every member must be up;
- a promote, until the learner has 90 % of the leader's log ("in sync with
  leader").
NotReady says so. The client tries a promote or a remove again at its next
poll; the gcs decides about an add.
"""

import json
import subprocess
from typing import Any, Callable, Dict, List, Optional

# etcdserver's texts (api/v3rpc/rpctypes/error.go, v3.6.0) for a refusal that
# can pass later.
NOT_READY = (
    "can only promote a learner member which is in sync with leader",
    "not enough started members",
    "unhealthy cluster",
)


class EtcdctlError(Exception):
    """etcdctl failed, or etcd refused."""


class NotReady(EtcdctlError):
    """etcd refuses for now: the learner is behind, or a member is down."""


def hex_id(member_id: int) -> str:
    """etcdctl's member promote and remove take the ID in hex."""
    return format(member_id, "x")


def initial_cluster(members: List[Dict[str, Any]], new_id: int, name: str) -> str:
    """The --initial-cluster list for the new member, as `etcdctl member add`
    prints it in ETCD_INITIAL_CLUSTER: every member's peer URLs, with the new
    member's name (member_command.go)."""
    parts = []
    for member in members:
        member_name = name if member.get("ID") == new_id else member.get("name", "")
        for url in member.get("peerURLs") or []:
            parts.append(f"{member_name}={url}")
    return ",".join(parts)


class EtcdAdmin:
    def __init__(
        self,
        etcdctl: str,
        endpoint: str = "http://127.0.0.1:2379",
        timeout: float = 5.0,
        run: Callable[..., Any] = subprocess.run,
    ) -> None:
        self.etcdctl = etcdctl
        self.endpoint = endpoint
        self.timeout = timeout
        self.run = run

    def _call(self, *args: str) -> str:
        command = [
            self.etcdctl,
            f"--endpoints={self.endpoint}",
            f"--command-timeout={max(1, int(self.timeout))}s",
            *args,
        ]
        try:
            done = self.run(
                command, capture_output=True, text=True, timeout=self.timeout + 2
            )
        except (OSError, subprocess.TimeoutExpired) as e:
            raise EtcdctlError(f"etcdctl: {e}") from None
        if done.returncode != 0:
            text = " ".join((done.stderr or done.stdout or "").split())
            if any(reason in text for reason in NOT_READY):
                raise NotReady(text)
            raise EtcdctlError(text or f"etcdctl ended with {done.returncode}")
        return done.stdout

    def _json(self, *args: str) -> Dict[str, Any]:
        out = self._call(*args, "-w", "json")
        try:
            answer = json.loads(out)
        except ValueError:
            raise EtcdctlError(
                f"etcdctl {args[0]} {args[1]}: no JSON: {out!r}"
            ) from None
        if not isinstance(answer, dict):
            raise EtcdctlError(f"etcdctl {args[0]} {args[1]}: {answer!r}")
        return answer

    def members(self) -> List[Dict[str, Any]]:
        """`member list`: ID (a number), name, peerURLs, isLearner (absent
        when false)."""
        return self._json("member", "list").get("members") or []

    def find(self, peer_url: str) -> Optional[Dict[str, Any]]:
        return next(
            (m for m in self.members() if peer_url in (m.get("peerURLs") or [])),
            None,
        )

    def add(self, name: str, peer_url: str) -> Dict[str, Any]:
        """Add a learner. Returns its ID, the --initial-cluster list that its
        etcd starts with, and the ID of the member it replaced, if any."""
        old = self.find(peer_url)
        if old is not None:
            self._call("member", "remove", hex_id(old["ID"]))
        answer = self._json(
            "member", "add", name, "--learner", f"--peer-urls={peer_url}"
        )
        member = answer.get("member") or {}
        if not isinstance(member.get("ID"), int):
            raise EtcdctlError(f"member add: no member in {answer!r}")
        return {
            "member_id": hex_id(member["ID"]),
            "cluster": initial_cluster(answer.get("members") or [], member["ID"], name),
            "replaced": None if old is None else hex_id(old["ID"]),
        }

    def promote(self, peer_url: str) -> str:
        """Make the learner a voting member. Raises NotReady while it is
        behind."""
        member = self.find(peer_url)
        if member is None:
            raise EtcdctlError(f"no member has the peer URL {peer_url}")
        if not member.get("isLearner"):
            return "votes already"
        self._call("member", "promote", hex_id(member["ID"]))
        return "promoted"

    def remove(self, peer_url: str) -> str:
        member = self.find(peer_url)
        if member is None:
            return "not a member"
        self._call("member", "remove", hex_id(member["ID"]))
        return "removed"
