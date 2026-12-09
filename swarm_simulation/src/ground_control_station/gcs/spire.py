"""Identity with SPIRE (step J3; doc/20261203-design-join-and-missions.md, 4.3).

A SPIRE server runs next to the gcs, in the ground project. The gcs calls it
through its admin socket, with the spire-server command (in the gcs's image):

- A join token for a drone of the plan: you ask for it (POST
  /spire/tokens/<drone>), and copy it to the drone's folder. The drone's SPIRE
  agent attests with it, once, as spiffe://sagely/node/<drone>. The gcs also
  registers the drone's workload: its Envoy (uid 101) gets the SVID
  spiffe://sagely/uav/<drone>, which its calls to the door carry (mTLS).
- The uplink's own certificate, spiffe://sagely/ground/uplink: minted every
  few minutes, and written as two Envoy SDS files that the uplink watches.
  So the ground needs no SPIRE agent of its own.
- When a drone leaves (DELETE /drones/<drone>), or gets a new token, the gcs
  evicts its earlier agent: that agent cannot renew its SVIDs. A token works
  only once, and an unused earlier token loses its alias entry, so that it
  gives no drone's ID.

The gcs asks the server which agents hold a drone's node ID: each token made
an alias entry for it. The server keeps them in its volume; the gcs's own
database is gone after `docker compose down`, and lists only the tokens that
it made, for GET /spire.

spire-server prints JSON with -output json (SPIRE 1.16.0: proto field names,
and int64 numbers as strings). An error is "Error: ..." on stderr, with exit
code 1.
"""

import asyncio
import base64
import binascii
import json
import logging
import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from .fleet import Fleet
from .onboard import Slot
from .registry import Registry

log = logging.getLogger("gcs.spire")

TRUST_DOMAIN = "sagely"
SPIFFE = f"spiffe://{TRUST_DOMAIN}"
UPLINK_ID = f"{SPIFFE}/ground/uplink"
# A join token's agent: SPIRE names it after the token (join_token attestor).
AGENT_PREFIX = f"{SPIFFE}/spire/agent/join_token/"
# The drones' Envoy runs as uid 101: generate sets ENVOY_UID, and the agent
# shares the Envoy's process namespace, so that it sees the caller's uid.
ENVOY_SELECTOR = "unix:uid:101"

# The uplink's SDS files (Envoy's Secret resources), in GCS_SPIRE_SDS.
SECRET = "type.googleapis.com/envoy.extensions.transport_sockets.tls.v3.Secret"
UPLINK_SECRET = "uplink"
BUNDLE_SECRET = "spire_bundle"
SVID_FILE = "svid.json"
BUNDLE_FILE = "bundle.json"

# SPIRE makes a UUID; anything else stays out of file names and IDs.
_TOKEN = re.compile(r"^[A-Za-z0-9._-]{8,200}$")
_ALREADY = 6  # gRPC's AlreadyExists, in a BatchCreateEntry result
_NOT_FOUND = 5  # gRPC's NotFound, in a BatchDeleteEntry result

SCHEMA = """
CREATE TABLE IF NOT EXISTS spire_agents (
    drone   TEXT PRIMARY KEY,
    agent   TEXT NOT NULL,
    expires REAL NOT NULL,
    made    REAL NOT NULL
);
"""


def uav_id(name: str) -> str:
    return f"{SPIFFE}/uav/{name}"


def node_id(name: str) -> str:
    return f"{SPIFFE}/node/{name}"


class SpireError(Exception):
    """spire-server failed, or gave an answer that the gcs cannot use."""


class NotPlanned(Exception):
    """The name is not a drone or a slot of the plan."""


def pem(kind: str, der: bytes) -> str:
    """DER as PEM: CERTIFICATE, or PRIVATE KEY for a PKCS #8 key."""
    body = base64.b64encode(der).decode("ascii")
    lines = [body[i : i + 64] for i in range(0, len(body), 64)]
    return f"-----BEGIN {kind}-----\n" + "\n".join(lines) + f"\n-----END {kind}-----\n"


def _der(text: Any, what: str) -> bytes:
    if not isinstance(text, str) or not text:
        raise SpireError(f"{what}: no base64 text in the answer")
    try:
        return base64.b64decode(text, validate=True)
    except (binascii.Error, ValueError):
        raise SpireError(f"{what}: not base64") from None


def _spiffe(value: Any) -> str:
    """{"trust_domain": "sagely", "path": "/uav/drone_105"} as an ID."""
    if not isinstance(value, dict):
        return ""
    return f"spiffe://{value.get('trust_domain', '')}{value.get('path', '')}"


def _selectors(entry: Dict[str, Any]) -> List[str]:
    return sorted(
        f"{s.get('type', '')}:{s.get('value', '')}"
        for s in entry.get("selectors") or []
        if isinstance(s, dict)
    )


@dataclass(frozen=True)
class Minted:
    """An X509-SVID with its key, and the trust bundle: PEM texts."""

    chain: str
    key: str
    bundle: str


class SpireServer:
    """The spire-server command, on the server's admin socket."""

    def __init__(
        self,
        socket: Path,
        binary: str = "spire-server",
        timeout: float = 10.0,
        run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
    ) -> None:
        self.socket = socket
        self.binary = binary
        self.timeout = timeout
        self._run = run

    def _call(self, *args: str) -> Any:
        command = [self.binary, *args, "-socketPath", str(self.socket)]
        command += ["-output", "json"]
        try:
            done = self._run(
                command, capture_output=True, text=True, timeout=self.timeout
            )
        except (OSError, subprocess.TimeoutExpired) as e:
            raise SpireError(f"spire-server: {e}") from None
        if done.returncode != 0:
            # spire-server writes "Error: " and the error (cmd/spire-server/util).
            text = (done.stderr or done.stdout or "").strip().removeprefix("Error: ")
            raise SpireError(text or f"spire-server exited with {done.returncode}")
        try:
            return json.loads(done.stdout)
        except ValueError:
            raise SpireError(
                f"spire-server {' '.join(args[:2])}: not JSON: {done.stdout[:200]!r}"
            ) from None

    def token(self, agent_id: str, ttl: int) -> Tuple[str, float]:
        """A one-time join token whose agent is also agent_id (SPIRE adds an
        alias entry). Returns the token and when it expires (Unix time)."""
        out = self._call("token", "generate", "-spiffeID", agent_id, "-ttl", str(ttl))
        value = out.get("value") if isinstance(out, dict) else None
        if not isinstance(value, str) or not _TOKEN.match(value):
            raise SpireError(f"token generate: no token in the answer: {out!r:.200}")
        try:
            expires = float(out.get("expires_at"))
        except (TypeError, ValueError):
            raise SpireError("token generate: no expires_at in the answer") from None
        return value, expires

    def entries(self, spiffe_id: str) -> List[Dict[str, Any]]:
        out = self._call("entry", "show", "-spiffeID", spiffe_id)
        found = out.get("entries") if isinstance(out, dict) else None
        if not isinstance(found, list):
            raise SpireError(f"entry show: no entries in the answer: {out!r:.200}")
        return [e for e in found if isinstance(e, dict)]

    def _find(
        self, spiffe_id: str, parent_id: str, selectors: List[str]
    ) -> Optional[str]:
        for entry in self.entries(spiffe_id):
            if (
                _spiffe(entry.get("spiffe_id")) == spiffe_id
                and _spiffe(entry.get("parent_id")) == parent_id
                and _selectors(entry) == sorted(selectors)
                and isinstance(entry.get("id"), str)
            ):
                return entry["id"]
        return None

    def ensure_entry(
        self, spiffe_id: str, parent_id: str, selectors: Iterable[str]
    ) -> str:
        """The workload entry's ID: the one there, or a new one."""
        wanted = list(selectors)
        found = self._find(spiffe_id, parent_id, wanted)
        if found is not None:
            return found
        args = ["entry", "create", "-spiffeID", spiffe_id, "-parentID", parent_id]
        for selector in wanted:
            args += ["-selector", selector]
        out = self._call(*args)
        try:
            result = out["results"][0]
            code = int(result["status"]["code"])
        except (KeyError, IndexError, TypeError, ValueError):
            raise SpireError(f"entry create: an answer without a result: {out!r:.200}")
        if code == 0 and isinstance(result.get("entry", {}).get("id"), str):
            return result["entry"]["id"]
        if code == _ALREADY:  # made meanwhile
            found = self._find(spiffe_id, parent_id, wanted)
            if found is not None:
                return found
        message = result["status"].get("message", "")
        raise SpireError(f"entry create {spiffe_id}: code {code}: {message}")

    def aliases(self, node: str) -> List[Tuple[str, str]]:
        """The alias entries that give the node ID to join-token agents:
        (entry ID, the agent's ID). Each token for the node made one; SPIRE
        deletes it when it evicts the agent."""
        found = []
        for entry in self.entries(node):
            agent = _spiffe(entry.get("parent_id"))
            if (
                _spiffe(entry.get("spiffe_id")) == node
                and agent.startswith(AGENT_PREFIX)
                and isinstance(entry.get("id"), str)
            ):
                found.append((entry["id"], agent))
        return found

    def delete_entry(self, entry_id: str) -> bool:
        """Deletes an entry: False if the server has no such entry. Like
        entry create, it exits 0 and puts a failure in its result."""
        out = self._call("entry", "delete", "-entryID", entry_id)
        try:
            status = out["results"][0]["status"]
            code = int(status["code"])
        except (KeyError, IndexError, TypeError, ValueError):
            raise SpireError(
                f"entry delete: an answer without a result: {out!r:.200}"
            ) from None
        if code == 0:
            return True
        if code == _NOT_FOUND:
            return False
        raise SpireError(
            f"entry delete {entry_id}: code {code}: {status.get('message', '')}"
        )

    def evict(self, agent_id: str) -> bool:
        """Evicts an agent: False if the server has no such agent (its token
        was never used, or it was evicted already)."""
        try:
            self._call("agent", "evict", "-spiffeID", agent_id)
        except SpireError as e:
            if "code = NotFound" in str(e):
                return False
            raise
        return True

    def bundle(self) -> str:
        """The trust domain's CA certificates, as PEM: what an agent trusts
        at its first start (trust_bundle_path)."""
        out = self._call("bundle", "show")
        authorities = out.get("x509_authorities") if isinstance(out, dict) else None
        if not isinstance(authorities, list) or not authorities:
            raise SpireError("bundle show: no x509_authorities in the answer")
        return "".join(
            pem(
                "CERTIFICATE",
                _der(a.get("asn1") if isinstance(a, dict) else None, "bundle"),
            )
            for a in authorities
        )

    def mint(self, spiffe_id: str, ttl: int) -> Minted:
        """An X509-SVID for a workload without an agent: the uplink."""
        out = self._call("x509", "mint", "-spiffeID", spiffe_id, "-ttl", f"{ttl}s")
        if not isinstance(out, dict):
            raise SpireError(f"x509 mint: an answer the gcs cannot read: {out!r:.200}")
        chain = out.get("x509_svid")
        roots = out.get("root_cas")
        if (
            not isinstance(chain, list)
            or not chain
            or not isinstance(roots, list)
            or not roots
        ):
            raise SpireError("x509 mint: no certificates in the answer")
        return Minted(
            chain="".join(pem("CERTIFICATE", _der(c, "x509_svid")) for c in chain),
            key=pem("PRIVATE KEY", _der(out.get("private_key"), "private_key")),
            bundle="".join(pem("CERTIFICATE", _der(r, "root_cas")) for r in roots),
        )


def _secret(name: str, body: Dict[str, Any]) -> str:
    resource = {"@type": SECRET, "name": name, **body}
    return json.dumps({"resources": [resource]}, indent=2) + "\n"


def sds_files(minted: Minted) -> Dict[str, str]:
    """The uplink's two SDS files. The bundle comes first: a drone's new
    SVID may come from a CA that only the new bundle has."""
    return {
        BUNDLE_FILE: _secret(
            BUNDLE_SECRET,
            {"validation_context": {"trusted_ca": {"inline_string": minted.bundle}}},
        ),
        SVID_FILE: _secret(
            UPLINK_SECRET,
            {
                "tls_certificate": {
                    "certificate_chain": {"inline_string": minted.chain},
                    "private_key": {"inline_string": minted.key},
                }
            },
        ),
    }


def write_sds(folder: Path, minted: Minted) -> None:
    """Writes each file next to its place, then moves it there: Envoy reloads
    on a move into the folder (watched_directory), and never reads half a file."""
    for name, text in sds_files(minted).items():
        part = folder / f".{name}.part"
        part.write_text(text, encoding="utf-8")
        # The uplink runs Envoy as its own user (uid 101). Only the gcs and
        # the uplink mount this folder.
        part.chmod(0o644)
        os.replace(part, folder / name)


@dataclass(frozen=True)
class Issued:
    token: str
    agent: str
    expires: float
    bundle: str
    earlier: Optional[str]  # what happened to the drone's earlier agents and tokens


class Identity:
    """Join tokens for the drones of the plan, their workload entries, the
    uplink's certificate, and evictions when drones leave."""

    def __init__(
        self,
        server: SpireServer,
        fleet: Fleet,
        registry: Registry,
        slots: Dict[str, Slot],
        sds: Optional[Path] = None,
        token_ttl: int = 3600,
        mint_ttl: int = 3600,
        mint_every: float = 600.0,
    ) -> None:
        self.server = server
        self.fleet = fleet
        self.registry = registry
        self.slots = slots
        self.sds = sds
        self.token_ttl = token_ttl
        self.mint_ttl = mint_ttl
        self.mint_every = mint_every
        self.wall = registry.wall
        self.db = registry.db
        self.db.executescript(SCHEMA)
        self.minted: Optional[float] = None  # wall time of the last mint
        self.mint_error: Optional[str] = None
        # One change of a drone's agents at a time: two tokens at once would
        # both survive.
        self._lock = asyncio.Lock()

    # ----------------------------------------------------------- the drones

    def planned(self, name: str) -> bool:
        return self.fleet.get(name) is not None or name in self.slots

    def _group(self, name: str) -> Optional[str]:
        drone = self.fleet.get(name)
        if drone is not None:
            return drone.group
        slot = self.slots.get(name)
        return slot.group if slot is not None else None

    async def token(self, name: str, ttl: Optional[int] = None) -> Dict[str, Any]:
        """A join token for a drone of the plan, and the bundle that its agent
        trusts at its first start. A new token first evicts the drone's
        earlier agent, and makes an unused earlier token worthless, so that
        one agent at a time holds the drone's SVID. If that fails, there is
        no new token (SpireError)."""
        if not self.planned(name):
            raise NotPlanned(f"{name} is not a drone or a slot of the plan")
        ttl = self.token_ttl if ttl is None else ttl
        # spire-server blocks: in a thread. The database stays in this one.
        async with self._lock:
            issued = await asyncio.to_thread(self._issue, name, ttl)
        self.db.execute(
            "INSERT OR REPLACE INTO spire_agents VALUES (?, ?, ?, ?)",
            (name, issued.agent, issued.expires, self.wall()),
        )
        detail: Dict[str, Any] = {"expires_at": issued.expires}
        if issued.earlier:
            detail["earlier"] = issued.earlier
        self.registry.event("spire_token", name, self._group(name), detail)
        return {
            "drone": name,
            "token": issued.token,
            "expires_at": issued.expires,
            "spiffe_id": uav_id(name),
            "node_id": node_id(name),
            "bundle": issued.bundle,
        }

    def _issue(self, name: str, ttl: int) -> Issued:
        node = node_id(name)
        self.server.ensure_entry(uav_id(name), node, [ENVOY_SELECTOR])
        earlier = self._cut_off(name)  # before the new token's alias entry
        token, expires = self.server.token(node, ttl)
        bundle = self.server.bundle()
        return Issued(token, AGENT_PREFIX + token, expires, bundle, earlier)

    def _cut_off(self, name: str) -> Optional[str]:
        """Each agent that holds the drone's node ID is evicted, and SPIRE
        deletes its alias entry. A token that was never used keeps its alias
        entry: the gcs deletes it, so that the token gives no drone's ID.
        Says what happened; None if there was nothing. Blocks."""
        what = []
        for entry_id, agent in self.server.aliases(node_id(name)):
            if self.server.evict(agent):
                what.append("evicted")
            elif self.server.delete_entry(entry_id):
                what.append("token revoked")
        return ", ".join(what) or None

    async def leave(self, name: str) -> Optional[str]:
        """The drone left: its agent may renew nothing more, and its unused
        token gives nothing. Returns what happened, for the answer; None if
        the drone had no token."""
        try:
            async with self._lock:
                what = await asyncio.to_thread(self._cut_off, name)
        except SpireError as e:
            what = f"not evicted: {e}"
            log.warning("%s left, but its agent was not evicted: %s", name, e)
        self.db.execute("DELETE FROM spire_agents WHERE drone = ?", (name,))
        if what is not None:
            self.registry.event(
                "spire_evicted", name, self._group(name), {"agent": what}
            )
        return what

    # ----------------------------------------------------------- the uplink

    def mint_uplink(self) -> None:
        """Mints the uplink's SVID and writes its SDS files. Blocks."""
        if self.sds is None:
            return
        write_sds(self.sds, self.server.mint(UPLINK_ID, self.mint_ttl))

    async def run(self, retry: float = 5.0) -> None:
        """Mints the uplink's certificate now, then every mint_every seconds.
        Until the first one, the uplink's door does not listen (the gcs's
        healthcheck waits for the file)."""
        if self.sds is None:
            return
        while True:
            try:
                await asyncio.to_thread(self.mint_uplink)
            except (SpireError, OSError) as e:
                if self.mint_error != str(e):
                    log.warning("the uplink's certificate: %s; trying again", e)
                self.mint_error = str(e)
                await asyncio.sleep(retry)
                continue
            if self.minted is None or self.mint_error:
                log.info("the uplink's certificate is in %s", self.sds)
            self.minted = self.wall()
            self.mint_error = None
            await asyncio.sleep(self.mint_every)

    def view(self) -> Dict[str, Any]:
        now = self.wall()
        agents = [
            {
                "drone": drone,
                "token_made": round(now - made, 1),
                "token_expires_in": round(expires - now, 1),
            }
            for drone, expires, made in self.db.execute(
                "SELECT drone, expires, made FROM spire_agents ORDER BY drone"
            )
        ]
        return {
            "server": str(self.server.socket),
            "uplink": {
                "spiffe_id": UPLINK_ID,
                "sds": None if self.sds is None else str(self.sds),
                "minted_ago": None
                if self.minted is None
                else round(now - self.minted, 1),
                "error": self.mint_error,
            },
            "workload_selector": ENVOY_SELECTOR,
            "tokens": agents,
        }
