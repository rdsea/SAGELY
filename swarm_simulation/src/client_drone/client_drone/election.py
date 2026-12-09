"""The group's leader election in etcd (step W6; services design, 10.4).

The client before W6 took python-etcd3's lock, but the lock did not hold.
Lock.__enter__ runs the with-body even when acquire() gives up after 10 s, and
nothing refreshed the lock's 60 s lease. So during a failover, several drones
could name themselves leader.

Here the key /election/<group>/leader holds the leader's name, on a lease of
`ttl` seconds:
- a drone wins when it creates the key. One etcd transaction does it, so one
  drone wins;
- the leader refreshes the lease every ttl/6 seconds;
- when the leader stops (it crashed, or lost etcd), etcd deletes the key
  `ttl` seconds after the last refresh, and the next campaign wins;
- a leader that etcd has not confirmed for ttl/2 seconds steps down. Its lease
  lives at least `ttl` seconds after that confirmation, so it has stepped down
  before another drone can win: two drones never lead at once.

For the last point, each etcd call must end within ttl/2 seconds: client.py
gives the etcd client a timeout of 1 s.

The etcd object is a python-etcd3 client (0.12.0, as in the drone image), or
anything with its get, lease, transaction and transactions.
"""

import logging
import time
from typing import Any, Callable, Optional

log = logging.getLogger(__name__)


def leader_key(group: str) -> str:
    return f"/election/{group}/leader"


def text(value: Any) -> Optional[str]:
    """A value from etcd as text."""
    if value is None:
        return None
    return value.decode() if isinstance(value, bytes) else str(value)


class Election:
    """One drone's part in its group's election. One thread calls step()
    every tick (0.5 s); resign() gives the lead away."""

    def __init__(
        self,
        etcd: Any,
        name: str,
        ttl: float = 6,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.etcd = etcd
        self.name = name
        self.ttl = ttl  # etcd takes whole seconds: client.py passes an int
        self.clock = clock
        self.group: Optional[str] = None  # the group that this drone leads
        self.lease: Any = None  # while it leads
        self.confirmed = 0.0  # etcd confirmed the lease at or after this time
        self.refreshed = 0.0  # the last refresh started then
        self.leader: Optional[str] = None  # the leader it last read; None: unknown
        self._etcd_ok = True  # to log only the changes

    @property
    def leads(self) -> bool:
        return self.lease is not None

    def step(self, group: str) -> bool:
        """One round: keep the lead, lose it, or try to win it. Returns
        whether this drone leads `group`."""
        if self.lease is not None and group != self.group:
            self.resign()  # it moved: Member resigns first, this is a safeguard
        try:
            leads = self._hold() if self.lease is not None else self._campaign(group)
        except Exception as e:  # etcd cannot be reached, or a call timed out
            self._etcd(False, e)
            if self.lease is not None and self._unconfirmed():
                return self._drop_unconfirmed()
            return self.lease is not None
        self._etcd(True)
        return leads

    def resign(self) -> None:
        """Give the lead away now. Revoking the lease deletes the key, so
        another drone wins at its next round, without waiting for the ttl."""
        if self.lease is not None:
            self._end()
            log.info("%s resigned as leader of group %s", self.name, self.group)

    # ------------------------------------------------------------ the rounds

    def _unconfirmed(self) -> bool:
        return self.clock() - self.confirmed > self.ttl / 2

    def _drop_unconfirmed(self) -> bool:
        return self._drop(f"etcd has not confirmed its lease for {self.ttl / 2:g} s")

    def _campaign(self, group: str) -> bool:
        etcd = self.etcd
        key = leader_key(group)
        holder = text(etcd.get(key)[0])
        if holder == self.name:
            # Its own key, from before: an earlier run of this client, or a
            # lease it gave up without reaching etcd. Clear it, then campaign.
            etcd.transaction(
                compare=[etcd.transactions.value(key) == self.name],
                success=[etcd.transactions.delete(key)],
                failure=[],
            )
            holder = None
        if holder is not None:
            self.leader = holder
            return False
        start = self.clock()  # etcd grants the lease after this
        lease = etcd.lease(self.ttl)
        won, _ = etcd.transaction(
            compare=[etcd.transactions.create(key) == 0],
            success=[etcd.transactions.put(key, self.name, lease=lease)],
            failure=[],
        )
        if not won:
            _revoke(lease)
            self.leader = None  # another drone won just now; read it next round
            return False
        self.lease, self.group, self.leader = lease, group, self.name
        self.confirmed = self.refreshed = start
        log.info("%s leads group %s", self.name, group)
        return True

    def _hold(self) -> bool:
        # The time is checked before and after each call: a call can take up
        # to its timeout.
        if self._unconfirmed():
            return self._drop_unconfirmed()
        now = self.clock()
        if now - self.refreshed >= self.ttl / 6:
            self.refreshed = now
            answers = self.lease.refresh()
            if not answers or answers[0].TTL <= 0:
                return self._drop("its lease expired")
            self.confirmed = now
        holder = text(self.etcd.get(leader_key(self.group))[0])
        if holder != self.name:
            # Someone deleted the key (etcdctl del), or etcd expired it.
            return self._drop(f"the leader key names {holder or 'nobody'}")
        if self._unconfirmed():
            return self._drop_unconfirmed()
        return True

    def _drop(self, why: str) -> bool:
        log.warning("%s stops leading group %s: %s", self.name, self.group, why)
        self._end()
        return False

    def _end(self) -> None:
        lease, self.lease, self.leader = self.lease, None, None
        _revoke(lease)

    def _etcd(self, ok: bool, error: Optional[Exception] = None) -> None:
        if ok != self._etcd_ok:
            if ok:
                log.info("%s reaches etcd again", self.name)
            else:
                log.warning("%s cannot reach etcd: %s", self.name, error)
        self._etcd_ok = ok


def _revoke(lease: Any) -> None:
    """Revoke a lease if etcd can be reached; else it expires by itself."""
    try:
        lease.revoke()
    except Exception as e:
        log.info("could not revoke lease %s (it expires by itself): %s", lease.id, e)
