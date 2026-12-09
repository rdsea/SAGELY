"""Settings, from the environment. The ground project's compose file sets them."""

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping, Optional, Tuple
from urllib.parse import urlsplit

Address = Tuple[str, int]


def host_port(text: str, name: str) -> Address:
    """HOST:PORT, as in GCS_ROUTER=127.0.0.1:14551."""
    host, sep, port = text.rpartition(":")
    if not sep or not host or not port.isdigit() or not 0 < int(port) < 65536:
        raise ValueError(f"{name}={text!r}: write HOST:PORT, with PORT from 1 to 65535")
    return host, int(port)


def cluster_urls(text: str) -> Tuple[Tuple[str, str], ...]:
    """GCS_CLUSTERS="edge=http://10.43.255.1:8080 cloud=http://10.43.255.1:9080"."""
    clusters = []
    for item in text.split():
        name, _, url = item.partition("=")
        parts = urlsplit(url)
        try:
            port = parts.port
        except ValueError:
            port = None
        if not name or parts.scheme != "http" or not parts.hostname or not port:
            raise ValueError(
                f"GCS_CLUSTERS: {item!r}: write NAME=http://HOST:PORT, "
                "with a space between clusters"
            )
        if name in dict(clusters):
            raise ValueError(f"GCS_CLUSTERS: {name} is there twice")
        clusters.append((name, url))
    return tuple(clusters)


def opa_url(text: str) -> str:
    """GCS_OPA=http://127.0.0.1:8181: opa's API, on the ground's loopback."""
    parts = urlsplit(text)
    try:
        port = parts.port
    except ValueError:
        port = None
    if (
        parts.scheme != "http"
        or not parts.hostname
        or not port
        or parts.path.strip("/")
    ):
        raise ValueError(f"GCS_OPA={text!r}: write http://HOST:PORT")
    return text.rstrip("/")


@dataclass(frozen=True)
class Settings:
    # The drones of the placement (static mode, ground services plan 5.2).
    drones: Path = Path("/etc/gcs/drones.json")
    # gcs_router's endpoint for the gcs, on the ground's own loopback.
    router: Address = ("127.0.0.1", 14551)
    # The operator door. In the ground project: the ground_net address, which
    # the ground PC publishes on its own 127.0.0.1:8000.
    operator: Address = ("127.0.0.1", 8000)
    # The drone door (W5). Drones call the uplink's Envoy on 10.43.255.1:1342;
    # it asks opa, then passes the call here, on the ground's own loopback.
    door: Address = ("127.0.0.1", 1343)
    # The registry's state. A restart of the gcs keeps it; a new container
    # (docker compose down, then up) starts empty.
    db: Path = Path("/var/lib/gcs/gcs.db")
    # Discovery (W5): the clusters that the uplink reaches, as (name, URL).
    clusters: Tuple[Tuple[str, str], ...] = ()
    # Onboarding (J1): the spares' slots, the first settings of the groups,
    # and opa's API, where the gcs writes the drones that join and leave.
    slots: Optional[Path] = None
    groups: Optional[Path] = None
    opa: Optional[str] = None
    # etcd's joins (J2): the first members, and the spares that join later.
    etcd: Optional[Path] = None
    # Identity (J3): the SPIRE server's admin socket, the folder of the
    # uplink's SDS files, and the spire-server command.
    spire: Optional[Path] = None
    spire_sds: Optional[Path] = None
    spire_bin: str = "spire-server"
    # Onboarding (J4): the first lists of addresses and MACs, and the name
    # pattern; the ground's neighbour table, for the MAC of a drone that asks;
    # and the seconds that an accepted drone has to become active.
    onboard: Optional[Path] = None
    arp: Path = Path("/proc/net/arp")
    active_timeout: float = 180.0
    # The gcs's MAVLink system id. gcs_router passes only the ground's ids
    # (245, 250, 251, 255) to the drones (Plan A, section 8).
    sysid: int = 250
    timeout: float = 1.0  # seconds to wait for a COMMAND_ACK, per try
    retries: int = 3  # tries per command
    # Seconds without the autopilot's HEARTBEAT: not connected (no commands).
    link_timeout: float = 3.0
    # Seconds without anything from a drone, its autopilot or its client: lost.
    lost_after: float = 6.0
    # Seconds without a call from a group's leader: the leader is lost.
    # A leader's client calls every 2 s: its heartbeats (member.py, W6).
    leader_timeout: float = 15.0

    @classmethod
    def from_env(cls, env: Mapping[str, str] = os.environ) -> "Settings":
        values = {}
        if "GCS_DRONES" in env:
            values["drones"] = Path(env["GCS_DRONES"])
        if "GCS_ROUTER" in env:
            values["router"] = host_port(env["GCS_ROUTER"], "GCS_ROUTER")
        if "GCS_OPERATOR" in env:
            values["operator"] = host_port(env["GCS_OPERATOR"], "GCS_OPERATOR")
        if "GCS_DOOR" in env:
            values["door"] = host_port(env["GCS_DOOR"], "GCS_DOOR")
        if "GCS_DB" in env:
            values["db"] = Path(env["GCS_DB"])
        if "GCS_CLUSTERS" in env:
            values["clusters"] = cluster_urls(env["GCS_CLUSTERS"])
        if "GCS_SLOTS" in env:
            values["slots"] = Path(env["GCS_SLOTS"])
        if "GCS_GROUPS" in env:
            values["groups"] = Path(env["GCS_GROUPS"])
        if "GCS_OPA" in env:
            values["opa"] = opa_url(env["GCS_OPA"])
        if "GCS_ETCD" in env:
            values["etcd"] = Path(env["GCS_ETCD"])
        if "GCS_SPIRE" in env:
            values["spire"] = Path(env["GCS_SPIRE"])
        if "GCS_SPIRE_SDS" in env:
            values["spire_sds"] = Path(env["GCS_SPIRE_SDS"])
        if "GCS_SPIRE_BIN" in env:
            values["spire_bin"] = env["GCS_SPIRE_BIN"]
        if "spire_sds" in values and "spire" not in values:
            raise ValueError("GCS_SPIRE_SDS needs GCS_SPIRE: the SPIRE server's socket")
        if "GCS_ONBOARD" in env:
            values["onboard"] = Path(env["GCS_ONBOARD"])
        if "GCS_ARP" in env:
            values["arp"] = Path(env["GCS_ARP"])
        if "GCS_ACTIVE_TIMEOUT" in env:
            text = env["GCS_ACTIVE_TIMEOUT"]
            try:
                seconds = float(text)
            except ValueError:
                seconds = 0.0
            if not 10 <= seconds <= 3600:
                raise ValueError(
                    f"GCS_ACTIVE_TIMEOUT={text!r}: write seconds from 10 to 3600"
                )
            values["active_timeout"] = seconds
        if "GCS_SYSID" in env:
            text = env["GCS_SYSID"]
            if not text.isdigit() or not 1 <= int(text) <= 255:
                raise ValueError(f"GCS_SYSID={text!r}: write a number from 1 to 255")
            values["sysid"] = int(text)
        return cls(**values)
