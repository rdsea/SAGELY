"""generate: placement.yml gives the files that run it (step W3; ground
services plan, sections 3 and 6).

It reads placement.yml with load_placement() and no other experiment file. The
clusters' gateways come from the infrastructure/input.yml that plan read, and
its local file: a kubeconfig's server, or an address (infrastructure/README.md).
Options give the rest: the drone image, the images that the clients upload, and
gateways that override input.yml (--gateway).

Written into the folder of placement.yml, or --out:
    README.md          the commands, host by host
    networks.sh        creates sim_net and swarm_net on a host, once (testbed T4)
    gazebo.sh          Gazebo in a container, from the Gazebo image (a copy)
    ground/            the ground project: uplink, gcs_router, gcs and its opa (section 3)
    drones/drone_<n>/  one compose project per drone
    shared/            what the client drones mount: client code, scripts, images
    policy_push.yaml   targets of the old ICWS policy push (send_FTP_px4.py)
    policy_push.sh     runs that push in Gazebo's network

The folder needs no repo, so it runs on any host. With an overlay sim_net
(D13), Gazebo and the drones can be on different hosts: networks.sh starts a
Docker swarm on the site's network.manager, and the other hosts join it.

Until D8, a drone keeps today's containers: drone_<n> (PX4, the XRCE agent,
etcd and the client), envoy_<n>, opa_<n> and backend_<n>. The bugs of section 6
are fixed on the way:
    B1  each client gets its entry in client_config.yaml
    B2  one etcd cluster across the drones; each member advertises its own address
    B3  px4 -i <sysid - 1>
    B4  Gazebo's address and the poses come from the placement
    B5  a mounted px4-rc.mavlink sends the GCS link to gcs_router, port 15000 + n
    B6  the client calls the clusters through the uplink, with data_url for uploads
    B7  no host ports: each drone has its own addresses

Step W5 (doc/20261201-design-services.md): the clients' registry calls go to
the gcs's drone door, a listener of the uplink that opa guards. With
`registry: edge` (D16) they go to the edge, as before.

Step W6: each client gets send_to, the cluster of its group's uploads, and
asks the door's GET /services for the cluster's URL through the uplink. The
edge has no /services, so with `registry: edge` a client keeps a fixed
data_url.

Step J3, with --spire (doc/20261203-design-join-and-missions.md, 4.3): a SPIRE
server in the ground project, and a SPIRE agent with each drone that runs the
client. The client calls the door through its drone's Envoy, which adds mTLS
with the drone's SVID; the uplink's door takes only such calls. The gcs makes
the join tokens, which spire_tokens.sh copies into the drones' folders.
"""

import hashlib
import ipaddress
import json
import os
import shutil
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple
from urllib.parse import urlsplit

import yaml
from pydantic import ValidationError

from . import resolve
from .files import EXPERIMENTS, REPO_ROOT
from .plan import PlacedDrone, Placement, groups_of, load_placement, title
from .resolve import GROUND_NETWORKS, NETWORK_NAME, UsageError, show
from .yamlio import Problem

# ------------------------------------------------------------------ constants

# The drones keep today's images until D8. The ground uses the pins of D15.
DRONE_IMAGE = "hongtringuyen/client_drone_ros2_px4:secassured_poc"
# Gazebo only, for amd64 and arm64 (swarm_simulation/docker/gazebo): Gazebo
# Harmonic with DRONE_IMAGE's PX4 models. gazebo.sh's default image.
GAZEBO_IMAGE = "hongtringuyen/sagely-gazebo:harmonic"
DRONE_ENVOY_IMAGE = "envoyproxy/envoy:v1.40.2"  # as the uplink's (was v1.23-latest)
OPA_IMAGE = "openpolicyagent/opa:latest-envoy"
BACKEND_IMAGE = "hashicorp/http-echo:0.2.3"
UPLINK_IMAGE = "envoyproxy/envoy:v1.40.2"
PAUSE_IMAGE = "registry.k8s.io/pause:3.10.1"
ROUTER_IMAGE = "sagely/mavlink-router:v4"
# Copied into ground/, so that the ground's folder works on another machine.
ROUTER_DOCKERFILE = (
    REPO_ROOT / "swarm_simulation" / "docker" / "mavlink-router" / "Dockerfile"
)
# The gcs (steps W4 to W6): its folder is copied into ground/gcs/ and built there.
GCS_IMAGE = "sagely/gcs:0.7.0"
GCS_SOURCE = REPO_ROOT / "swarm_simulation" / "src" / "ground_control_station"
GCS_SYSID = 250  # one of GROUND_SYSIDS
GCS_ROUTER_PORT = 14551  # gcs_router's endpoint for the gcs, on the ground's loopback
GCS_OPERATOR_PORT = 8000  # the operator door; the ground PC publishes it on 127.0.0.1
# The drone door (W5): drones call the uplink on the radio address, port
# ground.ports.gcs (1342); it asks opa, then passes the call to the gcs here.
GCS_DOOR_PORT = 1343
# The door's opa (D15's pin; -static also runs on arm64). On the ground's
# loopback only: on the radio address, a drone could replace the policy.
ONBOARD = "ground/onboard"  # the spares' slots and the gcs's first groups (J1)
IN_GCS_ONBOARD = "/etc/gcs/onboard"
GCS_OPA_IMAGE = "openpolicyagent/opa:1.22.2-envoy-static"
GCS_OPA_API = 8181
GCS_OPA_GRPC = 9191  # Envoy's ext_authz calls
GCS_POLICY = GCS_SOURCE / "policy" / "door.rego"
# J4: the gcs asks it whether a spare may join, and when it is active.
GCS_ONBOARD_POLICY = GCS_SOURCE / "policy" / "onboard.rego"
NAME_PATTERN = "^drone_[0-9]{3}$"  # the gcs's first name pattern (J4)
# s: an accepted spare that is not active by then fails. The deployment may
# set another: params: {gcs: {active_timeout: 300}}.
GCS_ACTIVE_TIMEOUT = 180
GCS_PARAMS = ("active_timeout",)  # the keys of params.gcs
# J4: the MAC of an asking spare's Envoy on swarm_net, for the gcs's first
# list: Docker's own for its address, 02:42 and the 4 bytes of the address
# (libnetwork's GenerateMACFromIP, on an overlay and a macvlan). generate does
# not set it: in the first lab run (2026-12-06), an Envoy with another MAC
# (02:5a and the address) could not reach the ground on the overlay (its
# calls timed out), while the Envoys with Docker's MAC could.
ENVOY_MAC_PREFIX = "02:42"

# J3, with --spire: identity with SPIRE (doc/20261203-design-join-and-missions.md,
# 4.3). Facts from SPIRE 1.16.0's sources: the images are FROM scratch with
# static binaries; the server runs as 1000:1000 and makes its admin socket
# 0770; the agent runs as root and makes its socket 0777.
SPIRE_VERSION = "1.16.0"
SPIRE_SERVER_IMAGE = f"ghcr.io/spiffe/spire-server:{SPIRE_VERSION}"
SPIRE_AGENT_IMAGE = f"ghcr.io/spiffe/spire-agent:{SPIRE_VERSION}"
SPIRE_PORT = 8081  # the server, on the ground's swarm_net address: the agents call it
TRUST_DOMAIN = "sagely"
SPIRE_SERVER_GROUP = "1000"  # the gcs joins it, for the server's admin socket
# An Envoy with an SVID runs as this uid (its image's ENVOY_UID): the agent's
# selector, unix:uid:101 (gcs/spire.py).
ENVOY_UID = "101"
UPLINK_ID = f"spiffe://{TRUST_DOMAIN}/ground/uplink"
IN_GCS_SPIRE = "/run/spire/server"  # the server's admin socket, in the gcs
IN_UPLINK_SDS = "/run/spire/uplink"  # the uplink's certificate, which the gcs mints
AGENT_SOCKETS = "/run/spire/agent/public"  # the agent's Workload API and SDS
DOOR_EGRESS_PORT = 1342  # the drone's Envoy, on its pod: the client's way to the door
SPIRE_TOKENS = "spire_tokens.sh"
# A cluster that speaks HTTP/2 without TLS: gRPC to opa, or to a SPIRE agent.
_HTTP2 = {
    "envoy.extensions.upstreams.http.v3.HttpProtocolOptions": {
        "@type": "type.googleapis.com/envoy.extensions.upstreams.http.v3.HttpProtocolOptions",
        "explicit_http_config": {"http2_protocol_options": {}},
    }
}

# Repo files that each client drone mounts, so that fixes need no image
# rebuild. generate copies them into the build's shared/, with the images: the
# build then runs on a machine without this repo (the drones on the GCS
# machine, D13). A fix takes a new generate.
SCRIPTS = REPO_ROOT / "swarm_simulation" / "scripts"
CLIENT_PACKAGE = (
    REPO_ROOT / "swarm_simulation" / "src" / "client_drone" / "client_drone"
)
SHARED_SCRIPTS = ("entrypoint_etcd.sh", "trigger_request.sh", "onboard.sh")
SHARED = "shared"
SHARED_IMAGES = f"{SHARED}/images"
_FROM_DRONE = f"../../{SHARED}"  # from drones/<name>/, the compose file's folder
IMAGE_SUFFIXES = (".jpg", ".jpeg")  # what the client uploads (member.py)
DEFAULT_IMAGES = REPO_ROOT / "swarm_simulation" / "image"
DEFAULT_POLICY = REPO_ROOT / "swarm_simulation" / "policy" / "policy.rego"
_POLICY_PLANE = REPO_ROOT / "src/sagely/policy_controlplane/policy_change_management"
POLICY_SENDER = _POLICY_PLANE / "src" / "send_FTP_px4.py"
POLICY_DECLINE = _POLICY_PLANE / "policy" / "policy_drone_decline.rego"  # for the check
# The old ICWS push runs in a container in Gazebo's network: the drones send
# their acks to Gazebo's address. The drone image lacks only tqdm.
PUSH_TQDM = "tqdm==4.67.1"
# Gazebo in a container from GAZEBO_IMAGE (design sketch D7). On an
# overlay sim_net it must be: a host is not on an overlay itself (D13).
GAZEBO_SCRIPT = SCRIPTS / "gazebo.sh"

# Paths inside today's drone image (swarm_simulation/Dockerfile).
_APP = "/root/drone/src/object_classification"
IN_DRONE = {
    "client_config": f"{_APP}/config/client_config.yaml",
    "entrypoint_etcd": f"{_APP}/scripts/entrypoint_etcd.sh",
    "trigger_request": f"{_APP}/scripts/trigger_request.sh",
    "onboard": f"{_APP}/scripts/onboard.sh",  # J4: a spare asks to join first
    "etcdctl": f"{_APP}/scripts/etcdctl",
    "cluster_dir": f"{_APP}/client_drone",
    "images": "/root/drone/src/data/val_images",
    "logs": "/root/drone/logs",
    "tmuxinator": "/root/.config/tmuxinator/ros2_px4_gazebo.yaml",
    "px4": "/root/PX4-Autopilot/build/px4_sitl_default/bin/px4",
    # First in PATH, so that PX4 sources our px4-rc.mavlink (B5, design sketch 2.2).
    "rc_dir": "/opt/sagely/rc",
    # The repo's client_drone package; trigger_request.sh runs it from here.
    "py_dir": "/opt/sagely/py",
    # J4: the gcs's accept, a tmpfs. The spare's PX4 and etcd wait for it.
    "accepted_dir": "/run/sagely",
    "accepted": "/run/sagely/accepted.json",
}

POD_HOST = {"drone": 2, "envoy": 4, "opa": 5, "backend": 11}  # design sketch 4.2
# The ground's operator side (section 3). Its gateway is the ground PC: QGC.
GROUND_NET = ipaddress.IPv4Network("10.46.0.0/24")
GROUND_NET_GATEWAY = GROUND_NET.network_address + 1
GROUND_NET_GROUND = GROUND_NET.network_address + 2
QGC_PORT = 14550
GROUND_SYSIDS = "245,250,251,255"  # ground tools (Plan A, section 8); QGC is 255
GZ_PARTITION = "relay"
ETCD_PEER_PORT = 2380
PX4_POLICY_PORT = 14560  # the old push enters PX4 here (px4-rc.mavlink line 35)
RECEIVE_FTP_PORT = 14561
POLICY_ACK_BASE = 16000  # the sender hears drone n's result on 16000 + n

HEADER = (
    "# Written by ./swarmctl generate from placement.yml. Do not edit: change the\n"
    "# inputs, then run plan and generate again.\n"
)


@dataclass(frozen=True)
class Airframe:
    sim_model: str  # PX4_SIM_MODEL
    autostart: int  # PX4_SYS_AUTOSTART


# PX4's Gazebo airframes (ROMFS/px4fmu_common/init.d-posix/airframes, v1.17.0).
AIRFRAMES = {
    "x500": Airframe("gz_x500", 4001),
    "x500_depth": Airframe("gz_x500_depth", 4002),
    "x500_mono_cam": Airframe("gz_x500_mono_cam", 4010),
}
# Planned models that do not exist yet fly as a stand-in.
STAND_INS = {"x500_sagely_cam": ("x500", "design sketch 5.3")}
KNOWN_SERVICES = ("client",)


# ------------------------------------------------------------------- options


@dataclass(frozen=True)
class Gateway:
    host: str
    port: int

    def __str__(self) -> str:
        return f"{self.host}:{self.port}"


@dataclass
class Options:
    image: str = DRONE_IMAGE
    images: Path = DEFAULT_IMAGES
    gateways: Dict[Tuple[str, str], Gateway] = field(default_factory=dict)
    uplink_networks: List[str] = field(default_factory=list)
    spire: bool = False  # J3: identity with SPIRE, and mTLS to the door


def parse_gateway(text: str) -> Tuple[str, str, Gateway]:
    """CLUSTER=http://HOST[:PORT] or CLUSTER=https://HOST[:PORT]."""
    cluster, _, url = text.partition("=")
    parts = urlsplit(url)
    try:
        port = parts.port
    except ValueError:  # not a number, or above 65535
        port = 0
    if (
        not cluster
        or parts.scheme not in ("http", "https")
        or not parts.hostname
        or port == 0
        or parts.path not in ("", "/")
        or parts.query
        or parts.fragment
        or parts.username
    ):
        raise UsageError(
            f"--gateway {text}: write CLUSTER=http://HOST[:PORT] or "
            "CLUSTER=https://HOST[:PORT], with PORT from 1 to 65535"
        )
    default = 80 if parts.scheme == "http" else 443
    return cluster, parts.scheme, Gateway(parts.hostname, port or default)


def make_options(
    gateways: List[str],
    uplink_networks: List[str],
    image: str = DRONE_IMAGE,
    images: Path = DEFAULT_IMAGES,
    spire: bool = False,
) -> Options:
    options = Options(image=image, images=images, spire=spire)
    for text in gateways:
        cluster, scheme, gateway = parse_gateway(text)
        if (cluster, scheme) in options.gateways:
            raise UsageError(
                f"--gateway {text}: {cluster} has an {scheme} gateway already"
            )
        options.gateways[(cluster, scheme)] = gateway
    for name in uplink_networks:
        if not NETWORK_NAME.match(name) or name in GROUND_NETWORKS:
            raise UsageError(
                f"--uplink-network {name}: not a Docker network name to add"
            )
        if name not in options.uplink_networks:
            options.uplink_networks.append(name)
    return options


# ------------------------------------------------------------------ reading


def read_placement(path: Path) -> Tuple[Optional[Placement], List[Problem]]:
    """placement.yml through load_placement(); problems instead of exceptions."""
    if not path.is_file():
        raise UsageError(f"{path}: {'not a file' if path.exists() else 'no such file'}")
    name = show(path)
    try:
        return load_placement(path), []
    except OSError as e:
        raise UsageError(f"{path}: {e.strerror}")
    except UnicodeDecodeError:
        return None, [Problem("not a text file", file=name)]
    except yaml.YAMLError as e:
        return None, [Problem(f"not YAML: {e}", file=name)]
    except ValidationError as e:
        problems = []
        for error in e.errors():
            where = ".".join(str(part) for part in error["loc"]) or "(top)"
            problems.append(Problem(error["msg"], file=name, path=where))
        problems.append(
            Problem("write it again with ./swarmctl plan ... --out", file=name)
        )
        return None, problems


# ----------------------------------------------------------------- generate


@dataclass
class Generated:
    files: Dict[str, str] = field(default_factory=dict)  # path in the folder -> text
    # path in the folder -> a file to copy there: the clients' images
    copies: Dict[str, Path] = field(default_factory=dict)
    folders: List[str] = field(default_factory=list)  # empty folders to create
    problems: List[Problem] = field(default_factory=list)
    summary: List[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return all(p.severity != "error" for p in self.problems)


class _Context:
    """The placement, the options, and what the checks found out."""

    def __init__(self, placement: Placement, options: Options) -> None:
        self.p = placement
        # A copy: the gateways from input.yml are added to it.
        self.o = replace(
            options,
            gateways=dict(options.gateways),
            uplink_networks=list(options.uplink_networks),
        )
        self.missing: Dict[str, str] = {}  # cluster -> why it has no gateway
        self.problems: List[Problem] = []
        # The client drones: etcd's first members.
        self.clients = [d for d in placement.drones if "client" in d.services]
        # The spares of client groups join etcd through the gcs (J2), so only
        # with registry: ground; else they start PX4 only.
        self.client_spares = (
            [d for d in placement.spares if "client" in d.services]
            if placement.registry == "ground"
            else []
        )
        self.airframes: Dict[str, Airframe] = {}
        # drone -> (server_url, the uploads' cluster, its URL through the uplink)
        self.urls: Dict[str, Tuple[str, str, str]] = {}
        self.used: Dict[str, List[str]] = {}  # cluster -> groups whose clients call it
        self.uploads: List[str] = []  # the clusters that the clients upload to
        self.policy_text = ""
        self.rate: Any = 1
        self.active_timeout: Any = GCS_ACTIVE_TIMEOUT  # params.gcs.active_timeout

    def error(self, message: str) -> None:
        self.problems.append(Problem(message))

    def warn(self, message: str) -> None:
        self.problems.append(Problem(message, severity="warning"))


def generate(placement: Placement, options: Optional[Options] = None) -> Generated:
    """The files that run a placement, as texts (nothing is written here)."""
    c = _Context(placement, options or Options())
    _check(c)
    out = Generated(problems=c.problems)
    if not out.ok:
        return out
    p = placement
    for drone in _airframes(c):
        out.files.update(_drone_files(c, drone))
        out.folders.append(f"drones/{drone.name}/logs")
    if c.clients or c.client_spares:
        out.files.update(_shared_files())
        out.copies.update(_image_copies(c))
        out.folders.append(SHARED_IMAGES)  # compose needs it, even empty
    out.files["ground/compose.yml"] = _yaml(_ground_compose(c))
    out.files["ground/uplink.yaml"] = _yaml(_uplink(c))
    out.files["ground/gcs_router.conf"] = _router_conf(c)
    out.files["ground/mavlink-router/Dockerfile"] = ROUTER_DOCKERFILE.read_text(
        encoding="utf-8"
    )
    out.files["ground/drones.json"] = _gcs_drones(c)
    out.files[f"{ONBOARD}/slots.json"] = _slots(c)
    out.files[f"{ONBOARD}/groups.json"] = _group_seed(c)
    out.files[f"{ONBOARD}/etcd.json"] = _etcd_plan(c)
    for name, text in gcs_source().items():
        out.files[f"ground/gcs/{name}"] = text
    out.files["ground/opa/door.rego"] = GCS_POLICY.read_text(encoding="utf-8")
    if c.o.spire:
        out.files["ground/spire/server.conf"] = _server_conf(c)
        out.files["ground/opa/onboard.rego"] = GCS_ONBOARD_POLICY.read_text(
            encoding="utf-8"
        )
        out.files[f"{ONBOARD}/onboard.json"] = _onboard_seed(c)
        if _spire_drones(c):
            out.files[SPIRE_TOKENS] = _tokens_script(c)
    out.files["networks.sh"] = _networks_script(c)
    if p.gazebo is not None and _airframes(c):
        out.files["gazebo.sh"] = GAZEBO_SCRIPT.read_text(encoding="utf-8")
    if c.clients:
        out.files["policy_push.yaml"] = _policy_push(c)
        out.files["policy_push.sh"] = _policy_push_script(c)
    out.files["README.md"] = _readme(c)
    out.summary = _summary(c)
    return out


# -------------------------------------------------------------------- checks


def _check(c: _Context) -> None:
    p = c.p
    groups = groups_of(p.drones)
    if _airframes(c) and p.gazebo is None:
        c.error("the placement has drones but no Gazebo host")
        return
    overlays = _overlay_names(c)
    if overlays and p.networks.manager is None:
        verb = "is an overlay" if len(overlays) == 1 else "are overlays"
        c.error(
            f"{_and(overlays)} {verb}, but the placement names no swarm manager "
            "(network.manager in the site); run plan again"
        )
        return
    hosts = _swarm_net_hosts(c)
    if p.networks.swarm_net.driver == "bridge" and len(hosts) > 1:
        c.error(
            f"swarm_net is a bridge, but the drones and the ground are on "
            f"{_and(hosts)}; a bridge stays on one host: make swarm_net a macvlan "
            f"or an ipvlan in the site (D20)"
        )
    for group, drones in groups_of(_airframes(c)).items():
        _check_hosts(c, group, drones)
        _check_model(c, group, drones[0].model)
    for group, spares in groups_of(p.spares).items():
        if "client" in spares[0].services and p.registry != "ground":
            c.warn(
                f"group {group}: the spares {_span(spares)} start PX4 only, without "
                f"the client: they join etcd through the gcs, so only with "
                f"registry: ground (J2)"
            )
    for group, drones in groups.items():
        extra = [s for s in drones[0].services if s not in KNOWN_SERVICES]
        if extra:
            what = "service" if len(extra) == 1 else "services"
            verb = "is" if len(extra) == 1 else "are"
            c.warn(
                f"group {group}: {what} {', '.join(extra)} {verb} not built yet (D18); "
                f"{_span(drones)} run without {'it' if len(extra) == 1 else 'them'}"
            )
    for cluster, _scheme in c.o.gateways:
        if cluster not in p.clusters:
            known = ", ".join(p.clusters) or "none"
            c.error(
                f"--gateway {cluster}: no cluster {cluster} in the placement ({known})"
            )
    if "gcs" not in p.ground.ports:
        c.error(
            f"the ground has no port gcs for the drone door (ports: "
            f"{', '.join(p.ground.ports)}); run plan again"
        )
        return
    if c.o.spire:
        if p.registry != "ground":
            c.error(
                "--spire: the drones' certificates are for the gcs's drone door, "
                "so it needs registry: ground"
            )
            return
        if SPIRE_PORT in p.ground.ports.values():
            c.error(
                f"--spire: the SPIRE server's port {SPIRE_PORT} is a port of the "
                "ground already"
            )
            return
        if not (c.clients or c.client_spares):
            c.warn(
                "--spire: no drone runs the client, so no drone gets a SPIRE agent; "
                "only the ground runs SPIRE"
            )
        if c.client_spares and p.networks.swarm_net.driver == "ipvlan":
            c.error(
                f"--spire: the spares {_span(c.client_spares)} ask to join, and the "
                "gcs checks the MAC of each one's Envoy (J4); on an ipvlan swarm_net, "
                "all containers have their host's MAC: make swarm_net a macvlan or "
                "an overlay in the site"
            )
            return
    if c.clients or c.client_spares:
        _check_clients(c, groups_of(c.clients + c.client_spares))
    _check_gcs_params(c)
    _read_policy(c)


def _check_gcs_params(c: _Context) -> None:
    """The deployment's params.gcs: the gcs's own values (J4)."""
    params = c.p.params.get("gcs", {})
    unknown = [key for key in params if key not in GCS_PARAMS]
    if unknown:
        c.error(
            f"params.gcs: no key {', '.join(unknown)}; the gcs takes "
            f"{', '.join(GCS_PARAMS)}"
        )
    if "active_timeout" not in params:
        return
    seconds = params["active_timeout"]
    if (
        isinstance(seconds, bool)
        or not isinstance(seconds, (int, float))
        or not 10 <= seconds <= 3600
    ):
        c.error(
            f"params.gcs.active_timeout: {seconds!r} is not seconds from 10 to 3600"
        )
        return
    c.active_timeout = seconds
    if not _asking(c):
        c.warn(
            "params.gcs.active_timeout: no spare asks to join, so the gcs does not "
            "use it; with --spire, the spares of client groups ask (J4)"
        )


def _check_hosts(c: _Context, group: str, drones: List[PlacedDrone]) -> None:
    split = [d for d in drones if d.companion_host != d.airframe_host]
    if split:
        hosts = ", ".join(sorted({d.companion_host for d in split}))
        c.error(
            f"group {group}: the companions of {_span(split)} are on {hosts}, not next to "
            f"their airframes; until D8 a drone is one compose project on one host, "
            f"so this step needs companion: with_airframe"
        )
    if _overlay(c):
        return  # sim_net spans the hosts (D13)
    gazebo = c.p.gazebo.host
    away = [d for d in drones if d.airframe_host != gazebo]
    if away:
        hosts = ", ".join(sorted({d.airframe_host for d in away}))
        c.error(
            f"group {group}: the airframes of {_span(away)} are on {hosts}, but Gazebo is "
            f"on {gazebo}; sim_net is a bridge on Gazebo's host until it spans hosts (D13)"
        )


def _check_model(c: _Context, group: str, model: str) -> None:
    if model in AIRFRAMES:
        c.airframes[model] = AIRFRAMES[model]
        return
    if model in STAND_INS:
        stand_in, where = STAND_INS[model]
        c.airframes[model] = AIRFRAMES[stand_in]
        c.warn(
            f"group {group}: model {model} is not built yet ({where}); its drones fly "
            f"{stand_in} ({AIRFRAMES[stand_in].sim_model}) until it is"
        )
        return
    known = ", ".join(list(AIRFRAMES) + list(STAND_INS))
    c.error(f"group {group}: no PX4 airframe for model {model} (known: {known})")


def _check_clients(c: _Context, groups: Dict[str, List[PlacedDrone]]) -> None:
    p = c.p
    params = p.params.get("client", {})
    rate = params.get("upload_hz", 1)
    if isinstance(rate, bool) or not isinstance(rate, (int, float)) or rate <= 0:
        c.error(f"params.client.upload_hz: {rate!r} is not a rate above 0")
    c.rate = rate
    platform = "edge" if "edge" in p.clusters else None
    if p.registry == "edge" and platform is None:
        c.error(
            "registry: edge, but the placement has no cluster edge; "
            "write registry: ground (D16)"
        )
        return
    # The registry calls (leader, heartbeat, counter, commands): the gcs's
    # drone door (W5), or the edge's service_discovery (registry: edge).
    door = f"http://{p.ground.address}:{p.ground.ports['gcs']}"
    for group, drones in groups.items():
        first = drones[0]
        if "client" not in first.services:
            continue
        data = first.send_to or platform
        if data is None:
            c.error(
                f"group {group} runs the client, but it has no send_to, and the "
                f"placement has no cluster edge for its uploads"
            )
            continue
        urls: Dict[str, str] = {}
        for cluster in [data] if p.registry == "ground" else [data, "edge"]:
            port = p.ground.ports.get(f"{cluster}_http")
            if port is None:
                c.error(
                    f"group {group}: the ground has no plain-HTTP port for cluster "
                    f"{cluster} (ports: {', '.join(p.ground.ports)})"
                )
                break
            urls[cluster] = f"http://{p.ground.address}:{port}"
            users = c.used.setdefault(cluster, [])
            if group not in users:
                users.append(group)
        else:
            for drone in drones:
                if p.registry != "ground":
                    server = urls["edge"]
                elif c.o.spire:
                    # J3: through its Envoy, which adds mTLS with its SVID.
                    server = f"http://{_pod(drone, 'envoy')}:{DOOR_EGRESS_PORT}"
                else:
                    server = door
                c.urls[drone.name] = (server, data, urls[data])
            if data not in c.uploads:
                c.uploads.append(data)
    _gateways_from_input(c, list(c.used))
    for cluster, users in c.used.items():
        if (cluster, "http") not in c.o.gateways:
            port = p.ground.ports[f"{cluster}_http"]
            why = c.missing.get(cluster)
            fix = "build it first (infrastructure/README.md), or add" if why else "add"
            c.warn(
                f"no gateway for cluster {cluster}"
                + (f" ({why})" if why else "")
                + f": the uplink does not forward port {port}, so the clients of "
                f"group {', '.join(users)} cannot reach it; {fix} "
                f"--gateway {cluster}=http://HOST[:PORT]"
            )
    images = c.o.images
    if not images.is_dir():
        c.error(f"--images {images}: no such folder")
    elif not any(
        f.suffix.lower() in IMAGE_SUFFIXES for f in images.iterdir() if f.is_file()
    ):
        c.warn(
            f"{show(images)} has no .jpg files, so the clients will not upload; "
            f"give a folder of images with --images"
        )


def _gateways_from_input(c: _Context, names: List[str]) -> None:
    """The gateways of `names` that --gateway does not give: from the
    infrastructure/input.yml that plan read, and its local file. A k3s cluster's
    gateway is its kubeconfig's server, port 80, unless an address is given."""
    source = c.p.sources.clusters
    names = [n for n in names if (n, "http") not in c.o.gateways]
    if source is None or source.file is None or not names:
        return
    path = Path(source.file)
    if not path.is_absolute():
        path = REPO_ROOT / path
    if not path.is_file():
        c.warn(f"{source.file} is gone since plan read it; run plan again")
        return
    if source.sha256 and _sha256(path) != source.sha256:
        c.warn(f"{source.file} changed after plan read it; run plan again")
    problems: List[Problem] = []
    clusters = resolve.read_clusters(path, problems)
    addresses = resolve.read_cluster_local(clusters, problems) if clusters else {}
    c.problems.extend(problems)
    if clusters is None:
        return
    local = show(resolve.local_path(path))
    for name in names:
        entry = clusters.model.clusters.get(name)
        if entry is None:  # plan checked it: input.yml changed since (warned above)
            continue
        host = addresses.get(name) or entry.address
        if host is None and entry.kubeconfig is not None:
            kubeconfig = Path(entry.kubeconfig).expanduser()
            if not kubeconfig.is_absolute():
                kubeconfig = path.parent / kubeconfig
            if not kubeconfig.is_file():
                c.missing[name] = f"{show(kubeconfig)} does not exist yet"
                continue
            try:
                host = resolve.kubeconfig_server(kubeconfig)
            except resolve.KubeconfigError as e:
                c.error(f"cluster {name}: {show(kubeconfig)} {e}")
                continue
            if host in resolve.LOOPBACK:
                c.error(
                    f"cluster {name}: the server in {show(kubeconfig)} is {host}, not "
                    f"an address that the ground reaches; write clusters.{name}.address "
                    f"in {local}"
                )
                continue
        if host is None:
            c.error(
                f"cluster {name} (provider docker) needs its machine's address: write "
                f"clusters.{name}.address in {local}"
            )
            continue
        c.o.gateways[(name, "http")] = Gateway(host, entry.port)
        if entry.network is not None and entry.network not in c.o.uplink_networks:
            c.o.uplink_networks.append(entry.network)


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _read_policy(c: _Context) -> None:
    initial = c.p.policy.initial
    path = DEFAULT_POLICY if initial is None else EXPERIMENTS / initial
    if not path.is_file():
        c.error(f"policy.initial: {initial} is not a file in experiments/")
        return
    c.policy_text = path.read_text(encoding="utf-8")


# --------------------------------------------------------------- the drones


def _drone_files(c: _Context, d: PlacedDrone) -> Dict[str, str]:
    base = f"drones/{d.name}"
    files = {
        f"{base}/compose.yml": _yaml(_drone_compose(c, d)),
        f"{base}/envoy.yaml": _yaml(_drone_envoy(c, d)),
        f"{base}/tmuxinator.yml": _yaml(_tmuxinator(c, d)),
        f"{base}/px4-rc.mavlink": _rc_file(c, d),
        f"{base}/policy.rego": c.policy_text,
    }
    if _runs_client(c, d):
        files[f"{base}/client_config.yaml"] = _yaml(_client_config(c, d))
    if _spire(c, d):
        files[f"{base}/spire-agent.conf"] = _agent_conf(c, d)
        files[f"{base}/spire/README.md"] = _boot_readme(d)
    return files


def _runs_client(c: _Context, d: PlacedDrone) -> bool:
    """A client drone, or a spare that joins etcd with its client (J2)."""
    return d in c.clients or d in c.client_spares


def _spire(c: _Context, d: PlacedDrone) -> bool:
    """J3: the drone has a SPIRE agent, and its client calls the door
    through its Envoy, with mTLS. Only the client calls the door."""
    return c.o.spire and _runs_client(c, d)


def _spire_drones(c: _Context) -> List[PlacedDrone]:
    return [d for d in _airframes(c) if _spire(c, d)]


def _asks(c: _Context, d: PlacedDrone) -> bool:
    """J4: a spare with SPIRE asks to join itself (POST /register) before
    its PX4 and etcd start. A spare without the client has no SPIRE agent:
    you admit it (J1)."""
    return c.o.spire and d in c.client_spares


def _asking(c: _Context) -> List[PlacedDrone]:
    return [d for d in c.p.spares if _asks(c, d)]


def _envoy_mac(d: PlacedDrone) -> str:
    """J4: the MAC that Docker gives the drone's Envoy on swarm_net, e.g.
    02:42:0a:2b:00:69 for 10.43.0.105. The gcs checks the MAC that the ground
    sees for the caller's address against its list (onboard.rego)."""
    octets = ipaddress.IPv4Address(d.addresses.swarm_net).packed
    return ":".join([ENVOY_MAC_PREFIX, *(f"{b:02x}" for b in octets)])


def _volume(source: str, target: str, read_only: bool = False) -> Dict[str, Any]:
    return {
        "type": "volume",
        "source": source,
        "target": target,
        "read_only": read_only,
    }


def _pod(d: PlacedDrone, member: str) -> str:
    network = ipaddress.IPv4Network(d.addresses.pod_net)
    return str(network.network_address + POD_HOST[member])


def _bind(source: Any, target: str, read_only: bool = True) -> Dict[str, Any]:
    return {
        "type": "bind",
        "source": str(source),
        "target": target,
        "read_only": read_only,
    }


def _drone_compose(c: _Context, d: PlacedDrone) -> Dict[str, Any]:
    n = d.sysid
    volumes = [
        _bind("./tmuxinator.yml", IN_DRONE["tmuxinator"]),
        _bind("./px4-rc.mavlink", f"{IN_DRONE['rc_dir']}/px4-rc.mavlink"),
        _bind("./logs", IN_DRONE["logs"], read_only=False),
    ]
    # Each drone's ROS 2 graph stays inside its container (D10, G6).
    environment = {"ROS_AUTOMATIC_DISCOVERY_RANGE": "LOCALHOST"}
    if _runs_client(c, d):
        shared = _FROM_DRONE
        volumes += [
            _bind("./client_config.yaml", IN_DRONE["client_config"]),
            _bind(f"{shared}/images", IN_DRONE["images"]),
            _bind(f"{shared}/scripts/entrypoint_etcd.sh", IN_DRONE["entrypoint_etcd"]),
            _bind(f"{shared}/scripts/trigger_request.sh", IN_DRONE["trigger_request"]),
            _bind(f"{shared}/client_drone", f"{IN_DRONE['py_dir']}/client_drone"),
        ]
        if _asks(c, d):
            volumes.append(_bind(f"{shared}/scripts/onboard.sh", IN_DRONE["onboard"]))
        environment["OPA_URL"] = (
            f"http://{_pod(d, 'opa')}:8181/v1/policies/policy/policy.rego"
        )
        # receive_ftp sends its result straight to the sender, which runs in
        # Gazebo's network (policy_push.sh).
        environment["POLICY_ACK_URL"] = (
            f"udpout:{c.p.gazebo.address}:{POLICY_ACK_BASE + n}"
        )
    compose: Dict[str, Any] = {
        "name": d.name,
        "networks": {
            "pod": {
                "name": f"{d.name}_pod",
                "ipam": {"config": [{"subnet": d.addresses.pod_net}]},
            },
            "sim_net": {"external": True},
            "swarm_net": {"external": True},
        },
        "services": {
            "drone": {
                "image": c.o.image,
                "container_name": d.name,
                "hostname": d.name,
                "networks": {
                    "sim_net": {"ipv4_address": d.addresses.sim_net},
                    "swarm_net": {"ipv4_address": d.addresses.swarm_net_drone},
                    "pod": {"ipv4_address": _pod(d, "drone")},
                },
                "environment": environment,
                "volumes": volumes,
                "stdin_open": True,
                "tty": True,
                "entrypoint": ["tmuxinator"],
                "command": ["start", "-p", IN_DRONE["tmuxinator"]],
            },
            "envoy": {
                "image": DRONE_ENVOY_IMAGE,
                "container_name": f"envoy_{n}",
                "volumes": [_bind("./envoy.yaml", "/etc/envoy/envoy.yaml")],
                "networks": {
                    "pod": {"ipv4_address": _pod(d, "envoy")},
                    "swarm_net": {"ipv4_address": d.addresses.swarm_net},
                },
            },
            "opa": {
                "image": OPA_IMAGE,
                "container_name": f"opa_{n}",
                # OPA trims the leading /, so the policy's id is policy/policy.rego:
                # the policy push (OPA_URL) replaces it.
                "volumes": [_bind("./policy.rego", "/policy/policy.rego")],
                "command": [
                    "run",
                    "--server",
                    "--log-level=debug",
                    "--log-format=json-pretty",
                    "--addr=0.0.0.0:8181",
                    "--set=plugins.envoy_ext_authz_grpc.addr=:9191",
                    "--set=decision_logs.console=true",
                    "--set=plugins.envoy_ext_authz_grpc.path=envoy/authz/allow",
                    "/policy/policy.rego",
                ],
                "networks": {"pod": {"ipv4_address": _pod(d, "opa")}},
            },
            "backend": {
                "image": BACKEND_IMAGE,
                "container_name": f"backend_{n}",
                "command": ["-listen=:8080", "-text=hello from backend"],
                "networks": {"pod": {"ipv4_address": _pod(d, "backend")}},
            },
        },
    }
    if _spire(c, d):
        services = compose["services"]
        # The agent's selector is the uid that asks: this Envoy's.
        services["envoy"]["environment"] = {"ENVOY_UID": ENVOY_UID}
        services["envoy"]["volumes"].append(
            _volume("spire_sockets", AGENT_SOCKETS, read_only=True)
        )
        services["spire_agent"] = {
            "image": SPIRE_AGENT_IMAGE,
            "container_name": f"spire_agent_{n}",
            # The Envoy's network, so that the agent reaches the server from
            # the drone's radio address; and its processes, so that the agent
            # sees the uid of the Envoy that asks for its SVID (unix attestor).
            "network_mode": "service:envoy",
            "pid": "service:envoy",
            "depends_on": ["envoy"],
            "command": ["-config", "/etc/spire/agent/agent.conf"],
            "volumes": [
                _bind("./spire-agent.conf", "/etc/spire/agent/agent.conf"),
                # The join token and the server's bundle, from the gcs.
                _bind("./spire", "/etc/spire/agent/boot"),
                # Its key and SVID: a restart needs no new token.
                _volume("spire_agent", "/var/lib/spire/agent"),
                _volume("spire_sockets", AGENT_SOCKETS),
            ],
            # It stops while spire/token is missing; then it tries again.
            "restart": "unless-stopped",
        }
        compose["volumes"] = {"spire_agent": {}, "spire_sockets": {}}
    if _asks(c, d):
        services = compose["services"]
        # J4: the gcs's accept, in memory: a new container asks again. The
        # Envoy keeps Docker's MAC, which the gcs's list holds (_envoy_mac).
        services["drone"]["tmpfs"] = [IN_DRONE["accepted_dir"]]
    return compose


def _static_cluster(
    name: str, host: str, port: int, timeout: str, **extra: Any
) -> Dict[str, Any]:
    return {
        "name": name,
        "connect_timeout": timeout,
        "type": "STRICT_DNS",
        "lb_policy": "ROUND_ROBIN",
        **extra,
        "load_assignment": {
            "cluster_name": name,
            "endpoints": [
                {
                    "lb_endpoints": [
                        {
                            "endpoint": {
                                "address": {
                                    "socket_address": {
                                        "address": host,
                                        "port_value": port,
                                    }
                                }
                            }
                        }
                    ]
                }
            ],
        },
    }


def _drone_envoy(c: _Context, d: PlacedDrone) -> Dict[str, Any]:
    """Today's envoy.j2: calls into the drone on port 8000, checked by OPA.
    With --spire (J3), also the client's way out to the door, with mTLS."""
    listeners: List[Dict[str, Any]] = [
        {
            "name": "http",
            "address": {"socket_address": {"address": "0.0.0.0", "port_value": 8000}},
            "filter_chains": [
                {
                    "filters": [
                        {
                            "name": "envoy.filters.network.http_connection_manager",
                            "typed_config": {
                                "@type": "type.googleapis.com/envoy.extensions.filters.network.http_connection_manager.v3.HttpConnectionManager",
                                "stat_prefix": "ingress_http",
                                "route_config": {
                                    "name": "local_route",
                                    "virtual_hosts": [
                                        {
                                            "name": "backend",
                                            "domains": ["*"],
                                            "routes": [
                                                {
                                                    "match": {"prefix": "/"},
                                                    "route": {
                                                        "cluster": "drone_backend"
                                                    },
                                                }
                                            ],
                                        }
                                    ],
                                },
                                "http_filters": [
                                    {
                                        "name": "envoy.filters.http.ext_authz",
                                        "typed_config": {
                                            "@type": "type.googleapis.com/envoy.extensions.filters.http.ext_authz.v3.ExtAuthz",
                                            "grpc_service": {
                                                "envoy_grpc": {
                                                    "cluster_name": "opa_ext_authz"
                                                }
                                            },
                                            "transport_api_version": "V3",
                                        },
                                    },
                                    {
                                        "name": "envoy.filters.http.router",
                                        "typed_config": {
                                            "@type": "type.googleapis.com/envoy.extensions.filters.http.router.v3.Router"
                                        },
                                    },
                                ],
                            },
                        }
                    ]
                }
            ],
        }
    ]
    clusters = [
        _static_cluster("drone_backend", _pod(d, "backend"), 8080, "2s"),
        _static_cluster(
            "opa_ext_authz",
            _pod(d, "opa"),
            9191,
            "1s",
            typed_extension_protocol_options=_HTTP2,
        ),
    ]
    envoy: Dict[str, Any] = {}
    if _spire(c, d):
        # SDS needs the node's id and cluster (Envoy's checkLocalInfo).
        envoy["node"] = {"id": d.name, "cluster": "sagely_drones"}
        listeners.append(_door_egress(d))
        clusters += [_door_upstream(c, d), _agent_cluster()]
    envoy["static_resources"] = {"listeners": listeners, "clusters": clusters}
    # Only inside the container: on the radio, any drone could stop this Envoy.
    envoy["admin"] = {
        "address": {"socket_address": {"address": "127.0.0.1", "port_value": 8001}}
    }
    return envoy


def _door_egress(d: PlacedDrone) -> Dict[str, Any]:
    """J3: the client calls the door here, on the drone's pod network, in
    plain HTTP. Envoy passes the bytes on, inside mTLS (_door_upstream)."""
    return {
        "name": "to_gcs",
        "address": {
            "socket_address": {
                "address": _pod(d, "envoy"),
                "port_value": DOOR_EGRESS_PORT,
            }
        },
        "filter_chains": [
            {
                "filters": [
                    {
                        "name": "envoy.filters.network.tcp_proxy",
                        "typed_config": {
                            "@type": "type.googleapis.com/envoy.extensions.filters.network.tcp_proxy.v3.TcpProxy",
                            "stat_prefix": "to_gcs",
                            "cluster": "gcs_door",
                        },
                    }
                ]
            }
        ],
    }


def _agent_sds(name: str) -> Dict[str, Any]:
    """A secret from the drone's SPIRE agent: its SVID by its SPIFFE ID, or
    the trust domain's bundle by the trust domain's ID."""
    return {
        "name": name,
        "sds_config": {
            "resource_api_version": "V3",
            "api_config_source": {
                "api_type": "GRPC",
                "transport_api_version": "V3",
                "grpc_services": [{"envoy_grpc": {"cluster_name": "spire_agent"}}],
            },
        },
    }


def _door_upstream(c: _Context, d: PlacedDrone) -> Dict[str, Any]:
    """J3: the uplink's door, with the drone's SVID. The uplink must show
    the uplink's own SPIFFE ID: another drone's SVID is from the same CA."""
    cluster = _static_cluster(
        "gcs_door", c.p.ground.address, c.p.ground.ports["gcs"], "2s"
    )
    cluster["type"] = "STATIC"
    cluster["transport_socket"] = {
        "name": "envoy.transport_sockets.tls",
        "typed_config": {
            "@type": "type.googleapis.com/envoy.extensions.transport_sockets.tls.v3.UpstreamTlsContext",
            "common_tls_context": {
                "tls_certificate_sds_secret_configs": [
                    _agent_sds(f"spiffe://{TRUST_DOMAIN}/uav/{d.name}")
                ],
                "combined_validation_context": {
                    "default_validation_context": {
                        "match_typed_subject_alt_names": [
                            {"san_type": "URI", "matcher": {"exact": UPLINK_ID}}
                        ]
                    },
                    "validation_context_sds_secret_config": _agent_sds(
                        f"spiffe://{TRUST_DOMAIN}"
                    ),
                },
            },
        },
    }
    return cluster


def _agent_cluster() -> Dict[str, Any]:
    """The drone's SPIRE agent: SDS over gRPC on its socket."""
    return {
        "name": "spire_agent",
        "connect_timeout": "1s",
        "type": "STATIC",
        "typed_extension_protocol_options": _HTTP2,
        "load_assignment": {
            "cluster_name": "spire_agent",
            "endpoints": [
                {
                    "lb_endpoints": [
                        {
                            "endpoint": {
                                "address": {
                                    "pipe": {"path": f"{AGENT_SOCKETS}/api.sock"}
                                }
                            }
                        }
                    ]
                }
            ],
        },
    }


def _agent_conf(c: _Context, d: PlacedDrone) -> str:
    return f"""# Written by ./swarmctl generate for {d.name} (step J3). Do not edit.
# Its SPIRE agent (SPIRE {SPIRE_VERSION}). At its first start it attests once,
# with the join token in spire/token, and trusts the server through
# spire/bundle.pem. Both come from the gcs: ./{SPIRE_TOKENS} writes them.
agent {{
    data_dir = "/var/lib/spire/agent"
    log_level = "INFO"
    server_address = "{c.p.ground.address}"
    server_port = "{SPIRE_PORT}"
    socket_path = "{AGENT_SOCKETS}/api.sock"
    trust_domain = "{TRUST_DOMAIN}"
    trust_bundle_path = "/etc/spire/agent/boot/bundle.pem"
    join_token_file = "/etc/spire/agent/boot/token"
}}

plugins {{
    NodeAttestor "join_token" {{
        plugin_data {{}}
    }}
    # The agent's key, in its data volume: a restart needs no new token.
    KeyManager "disk" {{
        plugin_data {{
            directory = "/var/lib/spire/agent"
        }}
    }}
    # The caller's uid, from /proc: the agent shares its Envoy's processes.
    WorkloadAttestor "unix" {{
        plugin_data {{}}
    }}
}}
"""


def _boot_readme(d: PlacedDrone) -> str:
    return f"""# {d.name}'s SPIRE files (step J3)

`./{SPIRE_TOKENS}` writes two files here, from the gcs: `token`, a join
token that works once, and `bundle.pem`, the SPIRE server's CA certificates.
The drone's agent attests with them at its first start. Its key and its SVID
stay in the volume `{d.name}_spire_agent`, so a restart needs no new token;
after `docker compose down -v`, it needs one.

Keep both files. The agent reads `token` at every start, and does not start
without it, though a used token is worthless.
"""


def _tmuxinator(c: _Context, d: PlacedDrone) -> Dict[str, Any]:
    windows: List[Dict[str, Any]] = [
        {
            "Micro_XRCE_Agent": {
                "root": "/root/Micro-XRCE-DDS-Agent",
                "layout": "even-vertical",
                "panes": ["MicroXRCEAgent udp4 -p 8888"],
            }
        },
        {
            "PX4_Autopilot": {
                "root": "/root/PX4-Autopilot",
                "layout": "even-vertical",
                "panes": [_px4_command(c, d)],
            }
        },
    ]
    if _runs_client(c, d):
        windows.append(
            {
                "Drone_Cluster": {
                    "root": IN_DRONE["cluster_dir"],
                    "panes": [_etcd_command(c, d)],
                }
            }
        )
    if _asks(c, d):
        # J4: first, it asks the gcs to join; PX4 and etcd wait for the accept.
        onboard = f"bash {IN_DRONE['onboard']} {d.name}"
        windows.insert(
            0, {"Onboard": {"root": IN_DRONE["cluster_dir"], "panes": [onboard]}}
        )
    return {"name": "px4_ros2_gazebo", "root": "/root", "windows": windows}


def _after_accept(c: _Context, d: PlacedDrone) -> str:
    """J4: an asking spare's PX4 and etcd start once the gcs accepts it."""
    if not _asks(c, d):
        return ""
    return f"until [ -s {IN_DRONE['accepted']} ]; do sleep 1; done; "


def _px4_command(c: _Context, d: PlacedDrone) -> str:
    airframe = c.airframes[d.model]
    pose = ",".join(repr(value) for value in d.pose)
    settings = [
        f"GZ_PARTITION={GZ_PARTITION}",
        f"GZ_RELAY={c.p.gazebo.address}",
        f"GZ_IP={d.addresses.sim_net}",
        f'PX4_GZ_MODEL_POSE="{pose}"',
        "PX4_GZ_STANDALONE=1",
        f"PX4_SYS_AUTOSTART={airframe.autostart}",
        f"PX4_SIM_MODEL={airframe.sim_model}",
        f"PATH={IN_DRONE['rc_dir']}:$PATH",
    ]
    return (
        _after_accept(c, d)
        + "sleep 3 && "
        + " ".join(settings)
        + f" {IN_DRONE['px4']} -i {d.px4_instance}"
    )


def _etcd_command(c: _Context, d: PlacedDrone) -> str:
    if d in c.client_spares:
        # J2: it asks the gcs, which has a member add it as a learner.
        return (
            _after_accept(c, d)
            + f"sleep 6 && bash {IN_DRONE['entrypoint_etcd']} {d.name} --join "
            f"{d.addresses.swarm_net_drone}"
        )
    members = ",".join(
        f"{m.name}=http://{m.addresses.swarm_net_drone}:{ETCD_PEER_PORT}"
        for m in c.clients
    )
    return (
        f"sleep 6 && bash {IN_DRONE['entrypoint_etcd']} {d.name} '{members}' "
        f"{d.addresses.swarm_net_drone}"
    )


def _client_config(c: _Context, d: PlacedDrone) -> Dict[str, Any]:
    server_url, cluster, data_url = c.urls[d.name]
    entry: Dict[str, Any] = {
        "device_id": d.name,
        "group_id": d.group,
        # leader, heartbeat, counter, commands: the gcs's drone door (W5)
        "server_url": server_url,
    }
    if c.p.registry == "ground":
        # Image uploads: the leader asks the door's GET /services for this
        # cluster's URL through the uplink (W6).
        entry["send_to"] = cluster
    else:
        entry["data_url"] = data_url  # the edge has no /services
    entry.update(ds_path=IN_DRONE["images"], rate=c.rate, etcd_host="127.0.0.1:2379")
    if c.p.registry == "ground":
        # J2: a member runs the gcs's etcd commands with it, so that spares join.
        entry["etcdctl"] = IN_DRONE["etcdctl"]
    if _asks(c, d):
        # J4: what the spare says when it asks to join (client_drone/register.py).
        entry.update(sysid=d.sysid, model=d.model)
    return {d.name: entry}


def _rc_file(c: _Context, d: PlacedDrone) -> str:
    stream = "mavlink stream -r {rate} -s {name} -u $udp_gcs_port_local"
    streams = [
        (50, "POSITION_TARGET_LOCAL_NED"),
        (50, "LOCAL_POSITION_NED"),
        (50, "GLOBAL_POSITION_INT"),
        (50, "ATTITUDE"),
        (50, "ATTITUDE_QUATERNION"),
        (50, "ATTITUDE_TARGET"),
        (50, "SERVO_OUTPUT_RAW_0"),
        (20, "RC_CHANNELS"),
        (10, "OPTICAL_FLOW_RAD"),
    ]
    lines = [
        "#!/bin/sh",
        f"# Written by ./swarmctl generate for {d.name} (sysid {d.sysid}). Do not edit.",
        "# PX4 sources this file instead of its own px4-rc.mavlink, because its",
        "# folder comes first in PATH (B5; design sketch 2.2).",
        "# shellcheck disable=SC2154",
        "",
        "udp_offboard_port_local=$((14580 + px4_instance))",
        "udp_offboard_port_remote=$((14540 + px4_instance))",
        '[ "$px4_instance" -gt 9 ] && udp_offboard_port_remote=14549',
        "udp_onboard_payload_port_local=$((14280 + px4_instance))",
        "udp_onboard_payload_port_remote=$((14030 + px4_instance))",
        "udp_onboard_gimbal_port_local=$((13030 + px4_instance))",
        "udp_onboard_gimbal_port_remote=$((13280 + px4_instance))",
        "udp_gcs_port_local=$((18570 + px4_instance))",
        "",
        f"# GCS link: to gcs_router on the ground, UDP {d.mavlink_port} (ground services plan, 5.2)",
        f"mavlink start -x -u $udp_gcs_port_local -o {d.mavlink_port} -t {c.p.ground.address} -r 4000000 -f",
    ]
    lines += [stream.format(rate=rate, name=name) for rate, name in streams]
    lines += [
        "",
        "# Old policy push (ICWS; Plan A phase 0): the sender, on this host, sends",
        f"# MAVLink FTP to port {PX4_POLICY_PORT} at the drone's sim_net address. PX4 echoes",
        f"# it to receive_ftp on {RECEIVE_FTP_PORT}. receive_ftp sends its result straight",
        "# to the sender (POLICY_ACK_URL): PX4 never forwards a message back out of",
        "# the link it came in on.",
        f"mavlink start -x -u {PX4_POLICY_PORT} -o {RECEIVE_FTP_PORT} -t 127.0.0.1 -f",
        "",
        "# API/offboard link, camera and gimbal: as in PX4's own file",
        "mavlink start -x -u $udp_offboard_port_local -r 4000000 -f -m onboard -o $udp_offboard_port_remote",
        "mavlink start -x -u $udp_onboard_payload_port_local -r 4000 -f -m onboard -o $udp_onboard_payload_port_remote",
        "mavlink start -x -u $udp_onboard_gimbal_port_local -r 400000 -m gimbal -o $udp_onboard_gimbal_port_remote",
        "",
        "# SIH display link: as in PX4's own file",
        'if [ "$PX4_SIMULATOR" = "sihsim" ]; then',
        "  udp_sihsim_port_local=$((19450 + px4_instance))",
        "  udp_sihsim_port_remote=$((19410 + px4_instance))",
        "  mavlink start -x -u $udp_sihsim_port_local -r 400000 -m custom -o $udp_sihsim_port_remote",
        "  mavlink stream -r 200 -s HIL_ACTUATOR_CONTROLS -u $udp_sihsim_port_local",
        "  mavlink stream -r 25 -s HIL_STATE_QUATERNION -u $udp_sihsim_port_local",
        "fi",
    ]
    return "\n".join(lines) + "\n"


# --------------------------------------------------------------- the ground


def _ground_compose(c: _Context) -> Dict[str, Any]:
    p = c.p
    networks: Dict[str, Any] = {
        # The default route goes to the network whose name sorts first:
        # ground_net, so that the uplink reaches the gateways through the PC.
        "ground_net": {
            "name": "ground_net",
            "ipam": {
                "config": [
                    {"subnet": str(GROUND_NET), "gateway": str(GROUND_NET_GATEWAY)}
                ]
            },
        },
        "swarm_net": {"external": True},
    }
    attached: Dict[str, Any] = {
        "swarm_net": {"ipv4_address": p.ground.address},
        # The gateway network: the default route, and the published port of
        # the gcs's operator door, go through ground_net (Docker 28+).
        "ground_net": {"ipv4_address": str(GROUND_NET_GROUND), "gw_priority": 1},
    }
    for name in c.o.uplink_networks:
        networks[name] = {"external": True}
        attached[name] = {}
    compose: Dict[str, Any] = {
        "name": "ground",
        "networks": networks,
        "services": {
            # Holds the ground's one radio address; the others share its network.
            "ground": {
                "image": PAUSE_IMAGE,
                "container_name": "ground",
                "networks": attached,
                # The gcs's operator door, on the ground PC only (section 3).
                "ports": [f"127.0.0.1:{GCS_OPERATOR_PORT}:{GCS_OPERATOR_PORT}"],
                "restart": "unless-stopped",
            },
            # Forwarding to the clusters, and the gcs's drone door (W5).
            "uplink": {
                "image": UPLINK_IMAGE,
                "container_name": "uplink",
                "network_mode": "service:ground",
                "depends_on": ["ground", "opa"],
                "volumes": [_bind("./uplink.yaml", "/etc/envoy/envoy.yaml")],
                "restart": "unless-stopped",
            },
            # Decides for the drone door: a drone calls in its own name only.
            # Its data is drones.json: each drone's name and address.
            "opa": {
                "image": GCS_OPA_IMAGE,
                "container_name": "gcs_opa",
                "network_mode": "service:ground",
                "depends_on": ["ground"],
                "command": [
                    "run",
                    "--server",
                    f"--addr=127.0.0.1:{GCS_OPA_API}",
                    f"--set=plugins.envoy_ext_authz_grpc.addr=127.0.0.1:{GCS_OPA_GRPC}",
                    "--set=plugins.envoy_ext_authz_grpc.path=gcs/door/allow",
                    "--set=decision_logs.console=true",
                    "/policy/door.rego",
                    "/etc/gcs/drones.json",
                ],
                "volumes": [
                    _bind("./opa/door.rego", "/policy/door.rego"),
                    _bind("./drones.json", "/etc/gcs/drones.json"),
                ],
                "restart": "unless-stopped",
            },
            "gcs_router": {
                "image": ROUTER_IMAGE,
                "build": {"context": "./mavlink-router"},
                "container_name": "gcs_router",
                "network_mode": "service:ground",
                "depends_on": ["ground"],
                "volumes": [
                    _bind("./gcs_router.conf", "/etc/mavlink-router/main.conf")
                ],
                "restart": "unless-stopped",
            },
            # Control (W4) on the operator door, on ground_net only, so drones
            # cannot reach it. The registry and discovery (W5) on the drone
            # door, on the loopback, behind the uplink and opa.
            # J1: the gcs adds and removes drones at runtime, and gives opa
            # the new list through opa's API on the loopback.
            "gcs": {
                "image": GCS_IMAGE,
                "build": {"context": "./gcs"},
                "container_name": "gcs",
                "network_mode": "service:ground",
                "depends_on": ["ground", "gcs_router", "opa"],
                "environment": _gcs_environment(c),
                "volumes": [
                    _bind("./drones.json", "/etc/gcs/drones.json"),
                    _bind("./onboard", IN_GCS_ONBOARD),
                ],
                "restart": "unless-stopped",
            },
        },
    }
    if c.o.spire:
        _ground_spire(c, compose)
    return compose


def _ground_spire(c: _Context, compose: Dict[str, Any]) -> None:
    """J3: the SPIRE server; the gcs, which calls it and mints the uplink's
    certificate; and the uplink, whose door then takes mTLS only."""
    services = compose["services"]
    services["spire_server"] = {
        "image": SPIRE_SERVER_IMAGE,
        "container_name": "spire_server",
        # It listens on the ground's radio address, for the drones' agents.
        "network_mode": "service:ground",
        "depends_on": ["ground"],
        "command": ["-config", "/etc/spire/server/server.conf"],
        "volumes": [
            _bind("./spire/server.conf", "/etc/spire/server/server.conf"),
            # Its CA keys, and the agents and entries that it knows.
            _volume("spire_server", "/var/lib/spire/server"),
            _volume("spire_admin", "/tmp/spire-server/private"),
        ],
        # The image has no shell: the command itself (exec form).
        "healthcheck": {
            "test": ["CMD", "/opt/spire/bin/spire-server", "healthcheck"],
            "interval": "5s",
            "timeout": "3s",
            "retries": 12,
        },
        "restart": "unless-stopped",
    }
    # J4: the gcs asks opa about each spare that asks to join (onboard.rego).
    opa = services["opa"]
    opa["command"].insert(
        opa["command"].index("/policy/door.rego") + 1, "/policy/onboard.rego"
    )
    opa["volumes"].append(_bind("./opa/onboard.rego", "/policy/onboard.rego"))
    gcs = services["gcs"]
    gcs["group_add"] = [SPIRE_SERVER_GROUP]  # the admin socket is 0770
    gcs["volumes"] += [
        _volume("spire_admin", IN_GCS_SPIRE),
        _volume("uplink_sds", IN_UPLINK_SDS),
    ]
    gcs["depends_on"] = {
        **{name: {"condition": "service_started"} for name in gcs["depends_on"]},
        "spire_server": {"condition": "service_healthy"},
    }
    # Healthy once the uplink's certificate is there: the uplink waits for it.
    gcs["healthcheck"] = {
        "test": ["CMD", "test", "-s", f"{IN_UPLINK_SDS}/svid.json"],
        "interval": "5s",
        "timeout": "3s",
        "retries": 3,
        "start_period": "120s",
    }
    uplink = services["uplink"]
    uplink["volumes"].append(_volume("uplink_sds", IN_UPLINK_SDS, read_only=True))
    uplink["depends_on"] = {
        **{name: {"condition": "service_started"} for name in uplink["depends_on"]},
        "gcs": {"condition": "service_healthy"},
    }
    # Both in memory only. The socket's folder belongs to the server's user,
    # and the SDS folder to the gcs's (65534), which writes the files there.
    tmpfs = {"driver": "local", "driver_opts": {"type": "tmpfs", "device": "tmpfs"}}
    compose["volumes"] = {
        "spire_server": {},
        "spire_admin": {
            **tmpfs,
            "driver_opts": {
                **tmpfs["driver_opts"],
                "o": f"size=1m,uid={SPIRE_SERVER_GROUP},gid={SPIRE_SERVER_GROUP},mode=0750",
            },
        },
        "uplink_sds": {
            **tmpfs,
            "driver_opts": {
                **tmpfs["driver_opts"],
                "o": "size=1m,uid=65534,gid=65534,mode=0755",
            },
        },
    }


def _server_conf(c: _Context) -> str:
    return f"""# Written by ./swarmctl generate (step J3). Do not edit.
# The SPIRE server (SPIRE {SPIRE_VERSION}), next to the gcs. The drones' agents
# call it on the ground's radio address; the gcs calls its admin socket.
server {{
    bind_address = "{c.p.ground.address}"
    bind_port = "{SPIRE_PORT}"
    trust_domain = "{TRUST_DOMAIN}"
    data_dir = "/var/lib/spire/server"
    log_level = "INFO"
    # A drone that was off for days still trusts the server, and renews: the
    # CA lives 30 days, and an agent's own SVID a week. A workload's SVID
    # lives an hour, and its agent renews it.
    ca_ttl = "720h"
    agent_ttl = "168h"
    default_x509_svid_ttl = "1h"
}}

plugins {{
    DataStore "sql" {{
        plugin_data {{
            database_type = "sqlite3"
            connection_string = "/var/lib/spire/server/datastore.sqlite3"
        }}
    }}
    # The CA's keys, in the server's volume: a restart keeps the trust domain.
    KeyManager "disk" {{
        plugin_data {{
            keys_path = "/var/lib/spire/server/keys.json"
        }}
    }}
    NodeAttestor "join_token" {{
        plugin_data {{}}
    }}
}}
"""


def _tokens_script(c: _Context) -> str:
    """J3: asks the gcs for each drone's join token, over ssh, and writes it
    with the bundle into the drone's folder."""
    names = " ".join(d.name for d in _spire_drones(c) if d in c.clients)
    port = GCS_OPERATOR_PORT
    if names:
        default = f"[ $# -gt 0 ] || set -- {names}"
    else:
        default = (
            f'[ $# -gt 0 ] || {{ echo "{SPIRE_TOKENS}: name the spares" >&2; exit 2; }}'
        )
    return f"""#!/bin/sh
# Written by ./swarmctl generate (step J3). Do not edit.
# Asks the gcs for a SPIRE join token for each drone, and writes it with the
# SPIRE server's bundle into drones/<drone>/spire/. Run it here, on the
# machine of the drones' folders, after the ground runs and before the drones
# start. The gcs's operator door listens on the ground PC's 127.0.0.1:{port}
# only, so the script calls it over ssh:
#
#   ./{SPIRE_TOKENS} <user>@<ground PC> [drone ...]
#
# Without drone names: {names or "the drones that run the client"}. Name a
# spare before you start it. A token works once, within an hour. A new token
# evicts the drone's earlier agent: its container then needs
# `docker compose ... down -v` and `up -d`.
set -eu
cd "$(dirname "$0")"
ground=${{1:?usage: ./{SPIRE_TOKENS} <user>@<ground PC> [drone ...]}}
shift
{default}
for drone in "$@"; do
  case $drone in
  *[!A-Za-z0-9_.-]* | "") echo "{SPIRE_TOKENS}: not a drone name: $drone" >&2; exit 2 ;;
  esac
  folder=drones/$drone/spire
  if [ ! -d "$folder" ]; then
    echo "{SPIRE_TOKENS}: no $folder: $drone has no SPIRE agent in this build" >&2
    exit 1
  fi
  # The name expands here, on purpose: the case above checked it.
  # shellcheck disable=SC2029
  ssh "$ground" "curl -sS -X POST http://127.0.0.1:{port}/spire/tokens/$drone" |
    python3 -c '
import json, os, sys
folder = sys.argv[1]
text = sys.stdin.read()
try:
    answer = json.loads(text)
    token, bundle = answer["token"], answer["bundle"]
except (ValueError, KeyError, TypeError):
    sys.exit("the gcs said: " + (text.strip() or "nothing"))
old = os.umask(0o077)
with open(os.path.join(folder, "token"), "w") as f:
    f.write(token + "\\n")
os.umask(old)
with open(os.path.join(folder, "bundle.pem"), "w") as f:
    f.write(bundle)
' "$folder"
  echo "$drone: $folder/token and bundle.pem (the token works once, within an hour)"
done
"""


def _gcs_environment(c: _Context) -> Dict[str, str]:
    environment = {
        "GCS_DRONES": "/etc/gcs/drones.json",
        "GCS_ROUTER": f"127.0.0.1:{GCS_ROUTER_PORT}",
        "GCS_OPERATOR": f"{GROUND_NET_GROUND}:{GCS_OPERATOR_PORT}",
        "GCS_DOOR": f"127.0.0.1:{GCS_DOOR_PORT}",
        "GCS_SYSID": str(GCS_SYSID),
        "GCS_SLOTS": f"{IN_GCS_ONBOARD}/slots.json",
        "GCS_GROUPS": f"{IN_GCS_ONBOARD}/groups.json",
        "GCS_OPA": f"http://127.0.0.1:{GCS_OPA_API}",
        "GCS_ETCD": f"{IN_GCS_ONBOARD}/etcd.json",
    }
    if c.o.spire:
        environment["GCS_SPIRE"] = f"{IN_GCS_SPIRE}/api.sock"
        environment["GCS_SPIRE_SDS"] = IN_UPLINK_SDS
        # J4: the first lists of addresses and MACs, for onboard.rego, and
        # the seconds from accept to active (params.gcs.active_timeout).
        environment["GCS_ONBOARD"] = f"{IN_GCS_ONBOARD}/onboard.json"
        environment["GCS_ACTIVE_TIMEOUT"] = f"{c.active_timeout:g}"
    clusters = _cluster_urls(c)
    if clusters:
        environment["GCS_CLUSTERS"] = " ".join(f"{n}={u}" for n, u in clusters)
    return environment


def _cluster_urls(c: _Context) -> List[Tuple[str, str]]:
    """Discovery (W5): each cluster that the uplink forwards over plain HTTP."""
    urls = []
    for cluster in c.p.clusters:
        port = c.p.ground.ports.get(f"{cluster}_http")
        if port is not None and (cluster, "http") in c.o.gateways:
            urls.append((cluster, f"http://{c.p.ground.address}:{port}"))
    return urls


def _gcs_drones(c: _Context) -> str:
    """The gcs's drone list (static mode until W5): each drone's radio address.
    The spares are not in it: they join at runtime (J1)."""
    drones = [
        {
            "name": d.name,
            "sysid": d.sysid,
            "group": d.group,
            "address": d.addresses.swarm_net_drone,
        }
        for d in c.p.drones
    ]
    return json.dumps({"drones": drones}, indent=2) + "\n"


def _slots(c: _Context) -> str:
    """The spares' slots (J1): what the plan says about each spare. The gcs
    admits a spare only into a slot of this file."""
    slots = []
    for d in c.p.spares:
        slot: Dict[str, Any] = {
            "name": d.name,
            "sysid": d.sysid,
            "group": d.group,
            "model": d.model,
            "address": d.addresses.swarm_net_drone,
            "host": d.airframe_host,
            "mavlink_port": d.mavlink_port,
        }
        if _asks(c, d):
            slot["asks"] = True  # J4: it asks to join itself; no admit
        slots.append(slot)
    return json.dumps({"slots": slots}, indent=2) + "\n"


def _onboard_seed(c: _Context) -> str:
    """J4: the gcs's first lists for onboard.rego: the addresses and MACs of
    the asking spares' Envoys, and the name pattern. The gcs reads the file
    only when it has no lists yet; you change them on the gcs
    (PUT /onboarding/settings)."""
    asking = _asking(c)
    seed = {
        "addresses": [d.addresses.swarm_net for d in asking],
        "macs": [_envoy_mac(d) for d in asking],
        "name_pattern": NAME_PATTERN,
    }
    return json.dumps(seed, indent=2) + "\n"


def _group_seed(c: _Context) -> str:
    """The infra file's groups, as the gcs's first group settings (J1). The
    gcs owns its groups: it reads this file only for the groups it does not
    know yet. You change them, or add groups, through the gcs."""
    groups = {
        group: {"max_drones": len(members), "models": [members[0].model]}
        for group, members in groups_of(_airframes(c)).items()
    }
    return json.dumps({"groups": groups}, indent=2) + "\n"


def _etcd_plan(c: _Context) -> str:
    """etcd's members for the gcs (J2): the client drones start the cluster,
    and the spares of client groups join it later, through the gcs."""
    plan = {
        "members": [d.name for d in c.clients],
        "spares": [d.name for d in c.client_spares],
        "peer_port": ETCD_PEER_PORT,
    }
    return json.dumps(plan, indent=2) + "\n"


def gcs_source() -> Dict[str, str]:
    """The gcs's build folder as texts: its Dockerfile, project file and package."""
    names = ["Dockerfile", ".dockerignore", "pyproject.toml"]
    names += sorted(
        path.relative_to(GCS_SOURCE).as_posix()
        for path in (GCS_SOURCE / "gcs").glob("*.py")
    )
    return {name: (GCS_SOURCE / name).read_text(encoding="utf-8") for name in names}


def _shared_files() -> Dict[str, str]:
    """shared/ as texts: what the client drones mount, and the old push."""
    files = {
        f"{SHARED}/scripts/{name}": (SCRIPTS / name).read_text(encoding="utf-8")
        for name in SHARED_SCRIPTS
    }
    for path in sorted(CLIENT_PACKAGE.glob("*.py")):
        files[f"{SHARED}/client_drone/{path.name}"] = path.read_text(encoding="utf-8")
    for path in (POLICY_SENDER, POLICY_DECLINE):
        files[f"{SHARED}/push/{path.name}"] = path.read_text(encoding="utf-8")
    return files


def _image_copies(c: _Context) -> Dict[str, Path]:
    """shared/images/: the images of --images that the clients upload."""
    return {
        f"{SHARED_IMAGES}/{path.name}": path
        for path in sorted(c.o.images.iterdir())
        if path.is_file() and path.suffix.lower() in IMAGE_SUFFIXES
    }


def _uplink_routes(c: _Context) -> List[Tuple[str, int, Gateway]]:
    """(listener name, port on the ground, gateway) for each forwarded port."""
    routes = []
    for cluster in c.p.clusters:
        for scheme, key in (("https", cluster), ("http", f"{cluster}_http")):
            port = c.p.ground.ports.get(key)
            gateway = c.o.gateways.get((cluster, scheme))
            if port is not None and gateway is not None:
                routes.append((f"to_{key}", port, gateway))
    return routes


def _uplink(c: _Context) -> Dict[str, Any]:
    """Envoy as a TCP proxy (section 4): TLS stays end to end. opa checks each
    new connection first (J1): only the drones in its data get through, and
    the ground itself."""
    listeners, clusters = [], []
    for name, port, gateway in _uplink_routes(c):
        log = (
            f"%START_TIME% {name} %DOWNSTREAM_REMOTE_ADDRESS_WITHOUT_PORT% "
            "%UPSTREAM_HOST% %BYTES_RECEIVED% %BYTES_SENT% %DURATION%\n"
        )
        listeners.append(
            {
                "name": name,
                "address": {
                    "socket_address": {
                        "address": c.p.ground.address,
                        "port_value": port,
                    }
                },
                "filter_chains": [
                    {
                        "filters": [
                            {
                                # No HTTP here: opa gets the connection's source
                                # address only (door.rego, step J1).
                                "name": "envoy.filters.network.ext_authz",
                                "typed_config": {
                                    "@type": "type.googleapis.com/envoy.extensions.filters.network.ext_authz.v3.ExtAuthz",
                                    "stat_prefix": name,
                                    "transport_api_version": "V3",
                                    "grpc_service": {
                                        "envoy_grpc": {"cluster_name": "gcs_opa"},
                                        "timeout": "0.5s",
                                    },
                                    # No answer from opa: close the connection.
                                    "failure_mode_allow": False,
                                },
                            },
                            {
                                "name": "envoy.filters.network.tcp_proxy",
                                "typed_config": {
                                    "@type": "type.googleapis.com/envoy.extensions.filters.network.tcp_proxy.v3.TcpProxy",
                                    "stat_prefix": name,
                                    "cluster": name,
                                    # One line when a connection opens, one when it closes.
                                    "access_log_options": {
                                        "flush_access_log_on_connected": True
                                    },
                                    "access_log": [
                                        {
                                            "name": "envoy.access_loggers.stdout",
                                            "typed_config": {
                                                "@type": "type.googleapis.com/envoy.extensions.access_loggers.stream.v3.StdoutAccessLog",
                                                "log_format": {
                                                    "text_format_source": {
                                                        "inline_string": log
                                                    }
                                                },
                                            },
                                        }
                                    ],
                                },
                            },
                        ]
                    }
                ],
            }
        )
        is_address = _is_address(gateway.host)
        extra: Dict[str, Any] = {} if is_address else {"dns_lookup_family": "V4_ONLY"}
        cluster = _static_cluster(name, gateway.host, gateway.port, "5s", **extra)
        cluster["type"] = "STATIC" if is_address else "LOGICAL_DNS"
        clusters.append(cluster)
    listeners.append(_door_listener(c))
    clusters.append(_loopback_cluster("gcs_door", GCS_DOOR_PORT))
    clusters.append(
        _loopback_cluster(
            "gcs_opa", GCS_OPA_GRPC, typed_extension_protocol_options=_HTTP2
        )
    )
    uplink: Dict[str, Any] = {}
    if c.o.spire:
        # Its SDS files need the node's id and cluster (Envoy's checkLocalInfo).
        uplink["node"] = {"id": "uplink", "cluster": "sagely_ground"}
    uplink["static_resources"] = {"listeners": listeners, "clusters": clusters}
    uplink["admin"] = {
        "address": {"socket_address": {"address": "127.0.0.1", "port_value": 9901}}
    }
    return uplink


def _loopback_cluster(name: str, port: int, **extra: Any) -> Dict[str, Any]:
    cluster = _static_cluster(name, "127.0.0.1", port, "1s", **extra)
    cluster["type"] = "STATIC"
    return cluster


def _door_listener(c: _Context) -> Dict[str, Any]:
    """The gcs's drone door (W5): each call is checked by opa, then goes to the
    gcs on the loopback. One log line per call, with opa's 403s."""
    log = (
        "%START_TIME% drone_door %DOWNSTREAM_REMOTE_ADDRESS_WITHOUT_PORT% "
        "%REQ(:METHOD)% %REQ(:PATH)% %RESPONSE_CODE% %RESPONSE_FLAGS% %DURATION%"
        + (" %DOWNSTREAM_PEER_URI_SAN%" if c.o.spire else "")
        + "\n"
    )
    listener = {
        "name": "drone_door",
        "address": {
            "socket_address": {
                "address": c.p.ground.address,
                "port_value": c.p.ground.ports["gcs"],
            }
        },
        "filter_chains": [
            {
                "filters": [
                    {
                        "name": "envoy.filters.network.http_connection_manager",
                        "typed_config": {
                            "@type": "type.googleapis.com/envoy.extensions.filters.network.http_connection_manager.v3.HttpConnectionManager",
                            "stat_prefix": "drone_door",
                            # The caller's own address, never X-Forwarded-For:
                            # opa matches it to the drone's name.
                            "use_remote_address": True,
                            "access_log": [
                                {
                                    "name": "envoy.access_loggers.stdout",
                                    "typed_config": {
                                        "@type": "type.googleapis.com/envoy.extensions.access_loggers.stream.v3.StdoutAccessLog",
                                        "log_format": {
                                            "text_format_source": {"inline_string": log}
                                        },
                                    },
                                }
                            ],
                            "route_config": {
                                "name": "drone_door",
                                "virtual_hosts": [
                                    {
                                        "name": "gcs",
                                        "domains": ["*"],
                                        "routes": [
                                            {
                                                "match": {"prefix": "/"},
                                                "route": {
                                                    "cluster": "gcs_door",
                                                    "timeout": "5s",
                                                },
                                            }
                                        ],
                                    }
                                ],
                            },
                            "http_filters": [
                                {
                                    "name": "envoy.filters.http.ext_authz",
                                    "typed_config": {
                                        "@type": "type.googleapis.com/envoy.extensions.filters.http.ext_authz.v3.ExtAuthz",
                                        "transport_api_version": "V3",
                                        "grpc_service": {
                                            "envoy_grpc": {"cluster_name": "gcs_opa"},
                                            "timeout": "0.5s",
                                        },
                                        # No answer from opa: refuse the call.
                                        "failure_mode_allow": False,
                                    },
                                },
                                {
                                    "name": "envoy.filters.http.router",
                                    "typed_config": {
                                        "@type": "type.googleapis.com/envoy.extensions.filters.http.router.v3.Router"
                                    },
                                },
                            ],
                        },
                    }
                ]
            }
        ],
    }
    if c.o.spire:
        listener["filter_chains"][0]["transport_socket"] = _door_tls()
        # J4: the gcs reads the SVID's SPIFFE ID from x-forwarded-client-cert.
        # Envoy sets the header itself, and drops one that a drone sends.
        manager = listener["filter_chains"][0]["filters"][0]["typed_config"]
        manager["forward_client_cert_details"] = "SANITIZE_SET"
        manager["set_current_client_cert_details"] = {"uri": True}
    return listener


def _file_sds(name: str, file: str) -> Dict[str, Any]:
    """A secret from a file that the gcs writes; Envoy reloads it when a
    file is moved into the folder."""
    return {
        "name": name,
        "sds_config": {
            "resource_api_version": "V3",
            "path_config_source": {
                "path": f"{IN_UPLINK_SDS}/{file}",
                "watched_directory": {"path": IN_UPLINK_SDS},
            },
        },
    }


def _door_tls() -> Dict[str, Any]:
    """J3: the door takes calls with a drone's SVID only. The certificate
    and the bundle are the gcs's SDS files (gcs/spire.py: uplink,
    spire_bundle). opa then checks the SVID's name (door.rego)."""
    return {
        "name": "envoy.transport_sockets.tls",
        "typed_config": {
            "@type": "type.googleapis.com/envoy.extensions.transport_sockets.tls.v3.DownstreamTlsContext",
            "require_client_certificate": True,
            "common_tls_context": {
                "tls_certificate_sds_secret_configs": [
                    _file_sds("uplink", "svid.json")
                ],
                "combined_validation_context": {
                    "default_validation_context": {
                        "match_typed_subject_alt_names": [
                            {
                                "san_type": "URI",
                                "matcher": {"prefix": f"spiffe://{TRUST_DOMAIN}/uav/"},
                            }
                        ]
                    },
                    "validation_context_sds_secret_config": _file_sds(
                        "spire_bundle", "bundle.json"
                    ),
                },
            },
        },
    }


def _router_conf(c: _Context) -> str:
    p = c.p
    lines = [
        "; Written by ./swarmctl generate from placement.yml. Do not edit.",
        "; gcs_router: MAVLink between the drones and the ground tools (Plan A;",
        "; ground services plan, 5.2). mavlink-router v4.",
        "",
        "[General]",
        "; Off: a TCP server would listen on the radio address too.",
        "TcpServerPort = 0",
        "",
        f"; QGroundControl on the ground PC, through ground_net (UDP {QGC_PORT})",
        "[UdpEndpoint qgc]",
        "Mode = Normal",
        f"Address = {GROUND_NET_GATEWAY}",
        f"Port = {QGC_PORT}",
        "",
        f"; The gcs (sysid {GCS_SYSID}), on the ground's own loopback: it sends first,",
        "; and gcs_router answers it.",
        "[UdpEndpoint gcs]",
        "Mode = Server",
        "Address = 127.0.0.1",
        f"Port = {GCS_ROUTER_PORT}",
        "",
        "; One port per drone: only its own sysid comes in, and only the",
        "; ground's messages go out, not the other drones' telemetry. A spare's",
        "; port is open from the start, because mavlink-router reads this file",
        "; once; the gcs ignores the spare's sysid until it joins (J1).",
    ]
    for d in _airframes(c):
        lines += [
            f"[UdpEndpoint {d.name}]",
            "Mode = Server",
            f"Address = {p.ground.address}",
            f"Port = {d.mavlink_port}",
            f"AllowSrcSysIn = {d.sysid}",
            f"AllowSrcSysOut = {GROUND_SYSIDS}",
            "",
        ]
    return "\n".join(lines)


# ------------------------------------------------------------ scripts, docs


def _unique(names: Iterable[str]) -> List[str]:
    order: List[str] = []
    for name in names:
        if name not in order:
            order.append(name)
    return order


def _airframes(c: _Context) -> List[PlacedDrone]:
    """The drones, then the spares: each has its own folder, PX4 and place in
    Gazebo, and needs the networks on its host (J1)."""
    return c.p.drones + c.p.spares


def _overlay(c: _Context) -> bool:
    """sim_net is a Docker swarm overlay across hosts (D13)."""
    return c.p.networks.sim_net.driver == "overlay"


def _sim_hosts(c: _Context) -> List[str]:
    """The hosts with a container on sim_net: Gazebo's first, then the drones'."""
    p = c.p
    if p.gazebo is None or not _airframes(c):
        return []
    return _unique([p.gazebo.host] + [d.airframe_host for d in _airframes(c)])


def _swarm_net_hosts(c: _Context) -> List[str]:
    """The hosts with a container on swarm_net: the drones' and the ground's."""
    return _unique([d.airframe_host for d in _airframes(c)] + [c.p.ground.host])


def _swarm_net_overlay(c: _Context) -> bool:
    """swarm_net is a Docker swarm overlay too: then its hosts need no shared
    switch, and no wired card but the manager's."""
    return c.p.networks.swarm_net.driver == "overlay"


def _overlay_names(c: _Context) -> List[str]:
    """The overlay networks that have containers on them."""
    names = []
    if _overlay(c) and _sim_hosts(c):
        names.append("sim_net")
    if _swarm_net_overlay(c):
        names.append("swarm_net")
    return names


def _swarm_hosts(c: _Context) -> List[str]:
    """The hosts with a container on an overlay: they are in the swarm."""
    hosts = _sim_hosts(c) if _overlay(c) else []
    if _swarm_net_overlay(c):
        hosts = hosts + _swarm_net_hosts(c)
    return _unique(hosts)


def _swarm(c: _Context) -> bool:
    """The run needs a Docker swarm: an overlay with containers on it (D13)."""
    return bool(_swarm_hosts(c))


def _workers(c: _Context) -> List[str]:
    """The swarm's hosts other than its manager: each one joins it."""
    return [h for h in _swarm_hosts(c) if h != c.p.networks.manager]


def _hosts(c: _Context) -> List[str]:
    """The hosts that take part: the swarm's manager first, then Gazebo's."""
    manager = [c.p.networks.manager] if _swarm(c) else []
    return _unique(manager + _sim_hosts(c) + _swarm_net_hosts(c))


_SWITCH_DRIVERS = ("macvlan", "ipvlan")  # swarm_net on each host's wired card


def _needs_nic(c: _Context, host: str) -> bool:
    """networks.sh needs the host's wired card: the swarm manager's address,
    and the parent of a macvlan or ipvlan swarm_net."""
    if _swarm(c) and host == c.p.networks.manager:
        return True
    on_switch = c.p.networks.swarm_net.driver in _SWITCH_DRIVERS
    return on_switch and host in _swarm_net_hosts(c)


def _overlay_addresses(subnet: ipaddress.IPv4Network) -> Tuple[str, str]:
    """An overlay's gateway, x.y.255.254, and the range of its dynamic
    addresses, x.y.128.0/24. Docker gives each host's load balancer on the
    overlay a dynamic address: the range keeps those away from the fixed ones
    (the drones' x.y.0.n and x.y.1.n; Gazebo's or the ground's x.y.255.1)."""
    gateway = subnet.broadcast_address - 1
    dynamic = ipaddress.IPv4Network((int(subnet.network_address) + 128 * 256, 24))
    return str(gateway), str(dynamic)


def _host_networks(c: _Context, host: str) -> List[str]:
    """networks.sh's lines for one host."""
    p = c.p
    lines = []
    sim = p.networks.sim_net.subnet
    swarm = p.networks.swarm_net
    if _swarm(c):
        manager = p.networks.manager
        if host == manager:
            lines += ['need_nic "$host" "the swarm"', "swarm_manager"]
            if "sim_net" in _overlay_names(c):
                gateway, dynamic = _overlay_addresses(sim)
                lines.append(
                    f"ensure sim_net overlay {sim} {gateway} --attachable --ip-range {dynamic}"
                )
            if _swarm_net_overlay(c):
                # --internal: no way out through swarm_net, as with the unused
                # gateway of a macvlan (D20). The ground leaves by ground_net.
                derived, dynamic = _overlay_addresses(swarm.subnet)
                gateway = str(swarm.gateway or derived)
                lines.append(
                    f"ensure swarm_net overlay {swarm.subnet} {gateway} --attachable "
                    f"--internal --ip-range {dynamic}"
                )
            workers = _workers(c)
            if workers:
                lines.append(f"swarm_join {' '.join(workers)}")
        elif host in _swarm_hosts(c):
            lines.append(f"swarm_worker {manager}")
    if not _overlay(c) and host in _sim_hosts(c):
        # Gazebo shares this host's network, so sim_net's gateway is Gazebo's
        # address (gazebo.sh).
        lines.append(f"ensure sim_net bridge {sim} {p.gazebo.address}")
    if host in _swarm_net_hosts(c) and not _swarm_net_overlay(c):
        gateway = str(swarm.gateway) if swarm.gateway else '""'
        ensure = f"ensure swarm_net {swarm.driver} {swarm.subnet} {gateway}"
        if swarm.driver == "bridge":
            lines.append(ensure)
        else:
            mode = " -o ipvlan_mode=l2" if swarm.driver == "ipvlan" else ""
            lines.append('need_nic "$host" swarm_net')
            lines.append(f'{ensure} -o parent="$nic"{mode}')
    return lines


NETWORKS_HEAD = """\
#!/bin/sh
# Written by ./swarmctl generate from placement.yml. Do not edit.
# Creates the shared Docker networks of one host, once (testbed T4).
# Usage: ./networks.sh HOST [NIC]
#   NIC: the host's wired card: the parent of a macvlan swarm_net (D20), and
#        the address of the swarm's manager (D13). It is in the site's local
#        file, never in placement.yml.
set -eu
host=${1:?usage: ./networks.sh HOST [NIC]}
nic=${2:-}

# need_nic HOST WHAT: stop unless the wired card is given.
need_nic() {
  if [ -z "$nic" ]; then
    echo "error: $2 needs the wired card of $1: ./networks.sh $1 NIC" >&2
    exit 2
  fi
}

# ensure NAME DRIVER SUBNET GATEWAY [OPTION...]: create the network, or check
# that it has this driver and these addresses ("" as GATEWAY: any).
ensure() {
  name=$1 driver=$2 subnet=$3 gateway=$4
  shift 4
  want="$driver $subnet${gateway:+ $gateway}"
  if docker network inspect "$name" >/dev/null 2>&1; then
    have=$(docker network inspect -f '{{.Driver}} {{range .IPAM.Config}}{{.Subnet}} {{.Gateway}}{{end}}' "$name")
    # shellcheck disable=SC2086 # split into: driver, subnet, gateway
    set -- $have
    if [ "$1" != "$driver" ] || [ "${2:-}" != "$subnet" ] ||
      { [ -n "$gateway" ] && [ "${3:-}" != "$gateway" ]; }; then
      echo "error: $name exists as '$have', not '$want'." >&2
      echo "       Stop the containers on it, then: docker network rm $name" >&2
      exit 1
    fi
    echo "$name: ok ($have)"
  else
    docker network create -d "$driver" "$@" --subnet "$subnet" ${gateway:+--gateway "$gateway"} "$name" >/dev/null
    echo "$name: created ($want)"
  fi
}
"""

SWARM_FUNCTIONS = """
# The Docker swarm of the overlays (D13). Its manager creates them; each other
# host joins the swarm once. Between the hosts, Docker needs TCP 2377, TCP and
# UDP 7946, and UDP 4789 (the overlays' VXLAN).
swarm_state() {
  docker info -f '{{.Swarm.LocalNodeState}}'
}

# need_rootful: stop on rootless Docker. It has no overlay networks, and the
# other hosts cannot reach it: its join works, then each container on an
# overlay fails after 20 s ("context deadline exceeded").
need_rootful() {
  case "$(docker info -f '{{.SecurityOptions}}')" in
  *name=rootless*)
    echo "error: $host runs rootless Docker. It has no overlay networks, and the" >&2
    echo "       other hosts cannot reach it. Use Docker's normal daemon instead." >&2
    exit 1
    ;;
  esac
}

swarm_manager() {
  need_rootful
  state=$(swarm_state)
  if [ "$state" = inactive ]; then
    docker swarm init --advertise-addr "$nic" >/dev/null
    echo "swarm: started; $host is its manager"
  elif [ "$state" = active ] && [ "$(docker info -f '{{.Swarm.ControlAvailable}}')" = true ]; then
    echo "swarm: ok ($host is a manager)"
  else
    echo "error: $host is in a swarm ($state), but not as a manager." >&2
    echo "       Leave it first: docker swarm leave" >&2
    exit 1
  fi
}

# swarm_join HOST...: print the command that joins each other host, once.
swarm_join() {
  token=$(docker swarm join-token -q worker)
  address=$(docker info -f '{{.Swarm.NodeAddr}}')
  for other in "$@"; do
    echo "swarm: on $other, once (ADDRESS: its lab address):"
    echo "  docker swarm join --advertise-addr ADDRESS --token $token $address:2377"
  done
}

# swarm_worker MANAGER: stop unless this host is in the swarm.
swarm_worker() {
  need_rootful
  if [ "$(swarm_state)" != active ]; then
    echo "error: $host is not in the swarm yet. On $1, ./networks.sh $1 NIC" >&2
    echo "       prints the command that joins it." >&2
    exit 1
  fi
  addr=$(docker info -f '{{.Swarm.NodeAddr}}')
  echo "swarm: ok ($host is in it; the others reach it at $addr)"
  echo "       That must be $host's lab address. If not: docker swarm leave, then"
  echo "       join again with --advertise-addr <$host's lab address>."
}
"""


def _networks_script(c: _Context) -> str:
    hosts = _hosts(c)
    text = NETWORKS_HEAD + (SWARM_FUNCTIONS if _swarm(c) else "")
    text += '\ncase "$host" in\n'
    for host in hosts:
        text += f"{host})\n"
        text += "".join(f"  {line}\n" for line in _host_networks(c, host))
        text += "  ;;\n"
    text += "*)\n"
    text += f'  echo "error: no host $host here (hosts: {", ".join(hosts)})" >&2\n'
    text += "  exit 2\n  ;;\nesac\n"
    return text


def _policy_push(c: _Context) -> str:
    targets = [
        {
            "name": d.name,
            "uav": f"udpout:{d.addresses.sim_net}:{PX4_POLICY_PORT}",
            "local_port": f"udp:0.0.0.0:{POLICY_ACK_BASE + d.sysid}",
        }
        for d in c.clients
    ]
    head = (
        HEADER
        + f"# Targets of the old ICWS policy push ({SHARED}/push/{POLICY_SENDER.name}).\n"
        + f"# policy_push.sh runs it on {c.p.gazebo.host}, in Gazebo's network: the drones\n"
        + "# send their acks to Gazebo's address. README.md has the commands.\n"
    )
    return head + yaml.safe_dump(
        {"uavs": targets}, sort_keys=False, default_flow_style=False, width=4096
    )


def _policy_push_script(c: _Context) -> str:
    """policy_push.sh: the old push, in a container in Gazebo's network. It
    runs as the user, so that results/ is the user's."""
    return f"""\
#!/bin/sh
# Written by ./swarmctl generate from placement.yml. Do not edit.
# The old ICWS policy push ({SHARED}/push/{POLICY_SENDER.name}) to the drones of
# policy_push.yaml. It runs in Gazebo's network, because the drones send their
# acks to Gazebo's address ({c.p.gazebo.address}). Run it on {c.p.gazebo.host}, with Gazebo running.
# The timings go to results/.
# Usage: ./policy_push.sh POLICY.rego
set -eu
file=${{1:?usage: ./policy_push.sh POLICY.rego}}
if [ ! -f "$file" ]; then
  echo "error: no file $file" >&2
  exit 2
fi
if ! docker container inspect gazebo >/dev/null 2>&1; then
  echo "error: no container gazebo here: start Gazebo first (README.md, step 2)" >&2
  exit 1
fi
here=$(cd "$(dirname "$0")" && pwd)
name=$(basename "$file")
policy="$(cd "$(dirname "$file")" && pwd)/$name"
# The drone image has pymavlink and PyYAML; tqdm goes to /tmp/py.
push="pip install -q --no-cache-dir --disable-pip-version-check --target /tmp/py {PUSH_TQDM}"
push="$push && PYTHONPATH=/tmp/py exec python3 {SHARED}/push/{POLICY_SENDER.name}"
push="$push --uav-config policy_push.yaml -f /policy/$name"
exec docker run --rm --network container:gazebo --user "$(id -u):$(id -g)" \\
  -e HOME=/tmp -v "$here:/build" -w /build -v "$policy:/policy/$name:ro" \\
  --entrypoint sh {c.o.image} -c "$push"
"""


def _and(names: List[str]) -> str:
    """'a', 'a and b', 'a, b and c'."""
    if len(names) < 2:
        return "".join(names)
    return ", ".join(names[:-1]) + " and " + names[-1]


def _readme(c: _Context) -> str:
    p = c.p
    hosts = _hosts(c)
    drone_hosts = sorted({d.airframe_host for d in p.drones})
    swarm = p.networks.swarm_net
    in_swarm = _swarm(c)
    out: List[str] = [
        f"# Run {title(p)}",
        "",
        "Written by `./swarmctl generate` from `placement.yml` (step W3 of",
        "`doc/20261130-plan-ground-services.md`). Do not edit this folder: change the",
        "inputs, then run `plan` and `generate` again.",
        "",
        "Run the commands in this folder, on the host that each step names. The",
    ]
    if c.clients or c.client_spares:
        out += [
            "folder needs no repo: the drones mount the client code, two scripts and the",
            f"images from `{SHARED}/`.",
        ]
    else:
        out.append("folder needs no repo.")
    out.append("")
    if len(hosts) > 1:
        out += [
            f"{_and(hosts)} each need this whole folder. Copy it to the ones that are",
            "not this machine, and again after each generate:",
            "",
            "    rsync -a ./ USER@HOST:sagely-build/",
            "",
        ]
    out += [
        "## 1. Networks, once per host",
        "",
        "| Host | Command |",
        "|---|---|",
    ]
    out += [
        f"| {host} | `./networks.sh {host}{' NIC' if _needs_nic(c, host) else ''}` |"
        for host in hosts
    ]
    out.append("")
    if in_swarm:
        manager = p.networks.manager
        workers = _workers(c)
        nets = _and(_overlay_names(c))
        what = (
            f"{nets} is a Docker swarm overlay"
            if len(_overlay_names(c)) == 1
            else f"{nets} are Docker swarm overlays"
        )
        if workers:
            out += [
                f"{what} across the hosts (D13). Run networks.sh",
                f"on {manager} first: it starts the swarm, creates {nets}, and prints the",
                f"command that joins {_and(workers)} to the swarm. Run that command on",
                f"{_and(workers)}, then networks.sh there.",
            ]
        else:
            out += [
                f"{what} (D13): {manager} starts the swarm and",
                f"creates {nets}.",
            ]
        out += [
            "Between the hosts, Docker needs TCP 2377, TCP and UDP 7946, and UDP 4789.",
            "",
        ]
    if any(_needs_nic(c, host) for host in hosts):
        if swarm.driver in _SWITCH_DRIVERS:
            out += [
                "NIC is the host's wired card, from the site's local file. swarm_net is",
                f"{swarm.driver} there, so a host cannot reach its own containers on it.",
                "",
            ]
        else:
            out += [
                "NIC is the host's wired card, from the site's local file. The swarm",
                "uses its address.",
                "",
            ]
    out += [
        "If a network exists with other addresses, the script stops. The old",
        "`swarm_net` of `network_setup.sh` (192.168.132.0/24) must go first: stop its",
        "containers, then `docker network rm swarm_net`.",
        "",
    ]
    step = 2
    if p.gazebo is not None and _airframes(c):
        g = p.gazebo
        flags = f"--world {g.world} --ip {g.address}"
        if c.o.image != DRONE_IMAGE:
            # The Gazebo image holds DRONE_IMAGE's models: take the other's.
            flags += f" --image {c.o.image}"
            source = [
                "Gazebo runs in a container from the drone image, so that its version",
                "is PX4's (design sketch R3, D7).",
            ]
        else:
            source = [
                "Gazebo runs in a container from the Gazebo image: Gazebo Harmonic, with",
                "the drone image's PX4 models, for amd64 and arm64 (design sketch R3, D7).",
            ]
        if _overlay(c):
            where = f"It joins sim_net at {g.address}."
        else:
            where = f"It shares the host's network: {g.host} is {g.address} on sim_net."
        out += [
            f"## {step}. Gazebo, on {g.host}",
            "",
            *source,
            where,
            "Start it before the drones. The script prints `gazebo: ready` once the",
            "world runs.",
            "",
            f"    ./gazebo.sh {flags}",
            "",
            "`--gui` also opens Gazebo's window. The script uses the GPU through",
            "`/dev/dri` or NVIDIA's runtime, and else renders on the CPU (`--help`).",
            f"The world is `~/.simulation-gazebo/worlds/{g.world}.sdf` on {g.host}.",
            "",
        ]
        step += 1
    out += [f"## {step}. The ground, on {p.ground.host}", ""]
    port = GCS_OPERATOR_PORT
    validate = (
        '    docker run --rm -v "$PWD/ground/uplink.yaml:/etc/envoy/envoy.yaml:ro" '
        + (f"-v ground_uplink_sds:{IN_UPLINK_SDS}:ro " if c.o.spire else "")
        + f"{UPLINK_IMAGE} --mode validate -c /etc/envoy/envoy.yaml"
    )
    if c.o.spire:
        out += [
            "With SPIRE (step J3), start the gcs first: its SPIRE server starts",
            "before it, and the gcs mints the uplink's certificate. Then Envoy can",
            "check the uplink's file, with that certificate; it prints",
            "`configuration ... OK`. Then start the rest:",
            "",
            "    docker compose -f ground/compose.yml up -d --build --wait gcs",
            validate,
            "    docker compose -f ground/compose.yml up -d",
            "",
        ]
    else:
        out += [
            "Envoy can check the uplink's file first, without starting; it prints",
            "`configuration ... OK`:",
            "",
            validate,
            "",
            "Then:",
            "",
            "    docker compose -f ground/compose.yml up -d --build",
            "",
        ]
    out += [
        f"The first run builds `{ROUTER_IMAGE}` from `ground/mavlink-router/` and",
        f"`{GCS_IMAGE}` from `ground/gcs/`. The gcs's operator door is on",
        f"{p.ground.host}'s `127.0.0.1:{port}`: `curl -s localhost:{port}/drones`. From",
        f"another machine: `ssh -L {port}:127.0.0.1:{port} <user>@{p.ground.host}`.",
        "",
        f"The drones call the gcs's drone door, `{p.ground.address}:{p.ground.ports['gcs']}`: "
        "the uplink asks",
        "`gcs_opa` about each call, then passes it to the gcs.",
    ]
    if c.o.spire:
        out += [
            "With SPIRE, the door takes only calls with a drone's certificate",
            "(mTLS), and opa checks that the call names the certificate's drone.",
            f"The SPIRE server listens on `{p.ground.address}:{SPIRE_PORT}` for the drones'",
            "agents. The gcs mints the uplink's certificate every 10 minutes:",
            f"`curl -s localhost:{port}/spire` shows when, and the tokens it made.",
        ]
    if p.registry == "edge" and c.clients:
        out += [
            "With `registry: edge`, the clients call the edge's service_discovery",
            "instead (D16).",
        ]
    out += [
        "",
        "The uplink forwards:",
        "",
    ]
    routes = _uplink_routes(c)
    for name, port, gateway in routes:
        out.append(f"- `{p.ground.address}:{port}` ({name}) to `{gateway}`")
    if not routes:
        out += [
            "- nothing. Give each cluster in `infrastructure/input.yml`, or give its",
            "  gateway to generate; for today's minikube edge on the same machine:",
            "  `--gateway edge=http://192.168.49.2 --uplink-network minikube`.",
        ]
    out.append("")
    step += 1
    if c.o.spire and _spire_drones(c):
        out += _tokens_section(c, step)
        step += 1
    if p.drones:
        out += [f"## {step}. The drones, on {', '.join(drone_hosts)}", ""]
        for host in drone_hosts:
            here = " ".join(d.name for d in p.drones if d.airframe_host == host)
            if len(drone_hosts) > 1:
                out += [f"On {host}:", ""]
            out += [
                f"    for d in {here}; do docker compose -f drones/$d/compose.yml up -d; done",
                "",
            ]
        if c.clients:
            out += [
                "Start and stop the drones together: each etcd member keeps its data in",
                "its container, so a drone made again cannot join the others.",
                "",
            ]
        if c.o.spire and _spire_drones(c):
            first = _spire_drones(c)[0]
            out += [
                "Each drone's SPIRE agent attests first: `docker logs "
                f"spire_agent_{first.sysid}` says",
                "`Node attestation was successful`, or `SVID loaded` after a restart.",
                "Its Envoy then has the drone's certificate. Envoy can check a drone's",
                "file first, as the uplink's:",
                "",
                f'    docker run --rm -v "$PWD/drones/{first.name}/envoy.yaml:/etc/envoy/envoy.yaml:ro" '
                f"{DRONE_ENVOY_IMAGE} --mode validate -c /etc/envoy/envoy.yaml",
                "",
                "If a drone's Envoy restarts alone, restart its `spire_agent` too: the",
                "agent shares the Envoy's processes.",
                "",
            ]
        step += 1
    if p.spares:
        out += _spares_section(c, step)
        step += 1
    out += [f"## {step}. Checks (steps W3 to W6, done when)", ""]
    out += _checks(c)
    step += 1
    out += [f"## {step}. Stop", ""]
    stops: Dict[str, List[str]] = {}
    for host in sorted({d.airframe_host for d in _airframes(c)}):
        here = " ".join(d.name for d in _airframes(c) if d.airframe_host == host)
        stops.setdefault(host, []).append(
            f"for d in {here}; do docker compose -f drones/$d/compose.yml down; done"
        )
    stops.setdefault(p.ground.host, []).append(
        "docker compose -f ground/compose.yml down"
    )
    if p.gazebo is not None and _airframes(c):
        stops.setdefault(p.gazebo.host, []).append("./gazebo.sh --stop")
    for host, commands in stops.items():
        if len(stops) > 1:
            out += [f"On {host}:", ""]
        out += [f"    {command}" for command in commands] + [""]
    if in_swarm:
        manager = p.networks.manager
        workers = _workers(c)
        leave = f"`docker swarm leave` on {_and(workers)}, then " if workers else ""
        out += [
            "The swarm and the networks stay for the next run. To leave the swarm:",
            f"{leave}`docker swarm leave --force` on {manager}.",
            "",
        ]
    return "\n".join(out)


def _spares_section(c: _Context, step: int) -> List[str]:
    """The README's section on the spares: you admit one (J1), or, with SPIRE,
    it asks to join, and you accept it (J4). Then it starts."""
    p = c.p
    port = GCS_OPERATOR_PORT
    asking = _asking(c)
    admitted = [d for d in p.spares if not _asks(c, d)]
    groups = groups_of(p.spares)
    which = "; ".join(
        f"{_span(spares)} in group {group}" for group, spares in groups.items()
    )
    until = "it joins" if asking else "you admit it into"
    out = [
        f"## {step}. Spares: drones that join later (steps "
        + ("J1 to J4)" if asking else "J1 and J2)"),
        "",
        f"The spares are {which}. Their folders are ready, and gcs_router has",
        f"their MAVLink ports. The gcs ignores a spare until {until} one",
        "of its groups. The gcs owns the groups: it checks the group's room and",
        "models, then adds the drone to its list and to opa's data.",
        "",
    ]
    joining = c.client_spares
    plain = [d for d in p.spares if d not in joining]
    if joining:
        verb = "runs" if len(joining) == 1 else "run"
        out += [
            f"{_span(joining)} {verb} the client, so each joins etcd (J2): its",
            "entrypoint asks the gcs, the gcs has a running drone add it as a",
            "learner, then promote it once it has caught up. Then its client starts,",
            "in the group that you chose. One spare joins at a time, and etcd adds",
            "one only while all its voting members are up. To see each join, and",
            f"what it waits for: `curl -s localhost:{port}/etcd`.",
            "",
        ]
    if plain:
        verb = "starts" if len(plain) == 1 else "start"
        out += [
            f"{_span(plain)} {verb} PX4 only: it appears in Gazebo, and the gcs",
            "commands it.",
            "",
        ]
    if asking:
        out += _asking_steps(c, asking)
    if admitted:
        first, other = admitted[0], admitted[-1]  # other: for the group example
        out += [
            f"On {p.ground.host}, admit one:"
            if not asking
            else "The other spares have no SPIRE agent, so they do not ask: you\n"
            f"admit them (J1). On {p.ground.host}:",
            "",
            f"    curl -s -X POST localhost:{port}/slots/{first.name}/admit",
            "",
            f"Then start it, on {first.airframe_host}:",
            "",
            f"    docker compose -f drones/{first.name}/compose.yml up -d",
            "",
            f"`curl -s localhost:{port}/slots` lists the slots, and",
            f"`curl -s localhost:{port}/groups` the groups with their settings. A group",
            "of your own, and a spare admitted into it"
            + (
                ":"
                if other is not first
                else f", in place of the first admit of {first.name}:"
            ),
            "",
            f"    curl -s -X PUT localhost:{port}/groups/inspect/settings \\",
            "      -H 'Content-Type: application/json' \\",
            f'      -d \'{{"max_drones": 3, "models": ["{other.model}"]}}\'',
            f"    curl -s -X POST localhost:{port}/slots/{other.name}/admit \\",
            "      -H 'Content-Type: application/json' -d '{\"group\": \"inspect\"}'",
            "",
        ]
    first = p.spares[0]
    out += [
        f"To let a spare go: `curl -s -X DELETE localhost:{port}/drones/{first.name}`,",
        "then stop its project. A spare in etcd leaves etcd first: a member",
        "removes it, so that it does not count against etcd's majority. The gcs",
        "keeps the spares that joined when it restarts, but not after",
        "`docker compose down`.",
        "",
    ]
    if c.o.spire and c.client_spares:
        out += [
            "With SPIRE, the gcs also evicts the spare's agent when it leaves. To",
            "join again, it needs a new token, and its project `down -v`, then `up -d`;",
            "then it asks again.",
            "",
        ]
    return out


def _asking_steps(c: _Context, asking: List[PlacedDrone]) -> List[str]:
    """J4: a spare asks to join, the policy checks it, and you accept it."""
    p = c.p
    port = GCS_OPERATOR_PORT
    first = asking[0]
    verb = "asks" if len(asking) == 1 else "ask"
    return [
        f"With SPIRE, {_span(asking)} {verb} to join (J4). A spare's first step, its",
        "Onboard window, calls the gcs's `POST /register` through its Envoy, with",
        "the drone's certificate; its PX4 and etcd wait for the answer. The gcs",
        "puts the request to its policy, `ground/opa/onboard.rego`. The policy",
        "refuses a spare when its Envoy's address or MAC is not in the gcs's lists",
        f"(at first, `{ONBOARD}/onboard.json`), when its name does not match the",
        "pattern or another drone has it, or when the gcs does not have its group,",
        "or the group is full or does not take its model. When all pass, you",
        "decide, unless its group says `accept: policy`.",
        "",
        f"On {first.airframe_host}, get its join token, then start it:",
        "",
        f"    ./{SPIRE_TOKENS} <user>@{p.ground.host} {first.name}",
        f"    docker compose -f drones/{first.name}/compose.yml up -d",
        "",
        f"On {p.ground.host}, see its request (`pending`, with the address and MAC",
        "that the ground saw), then accept it:",
        "",
        f"    curl -s localhost:{port}/onboarding",
        f"    curl -s -X POST localhost:{port}/onboarding/{first.name}/accept",
        "",
        "Its PX4 starts, and it appears in Gazebo. Once PX4 passes its preflight",
        "checks, a member promotes its etcd learner. The spare is `active` once",
        "its etcd member votes and its client calls the gcs: only then does it",
        "take commands and reach the clusters. If it is not active within",
        f"{c.active_timeout:g} s, it fails and leaves; `/onboarding` says what it",
        "waited for. The deployment sets the time: `params.gcs.active_timeout`.",
        "",
        "You may accept a spare before it asks, the same way, or refuse one",
        f"(`.../onboarding/{first.name}/refuse`). To let a whole group in, so that",
        "its spares need you no more:",
        "",
        f"    curl -s -X POST localhost:{port}/onboarding/groups/{first.group}/accept",
        "",
    ]


def _tokens_section(c: _Context, step: int) -> List[str]:
    """The README's section on the join tokens (J3)."""
    p = c.p
    drones = [d for d in _spire_drones(c) if d in c.clients]
    hosts = sorted({d.airframe_host for d in drones})
    out = [
        f"## {step}. Join tokens for the drones' SPIRE agents (step J3)",
        "",
        "Each drone that runs the client has a SPIRE agent. At its first start,",
        "the agent attests to the SPIRE server with a join token from the gcs,",
        "once, and its Envoy then gets the drone's certificate,",
        f"`spiffe://{TRUST_DOMAIN}/uav/<drone>`. The client calls the door through",
        "its Envoy, which adds mTLS. After the ground runs, get the tokens: the",
        "script asks the gcs over ssh, and writes `drones/<drone>/spire/token` and",
        "`bundle.pem`.",
        "",
    ]
    for host in hosts:
        here = [d.name for d in drones if d.airframe_host == host]
        if len(hosts) > 1:
            out += [f"On {host}:", ""]
            out += [f"    ./{SPIRE_TOKENS} <user>@{p.ground.host} {' '.join(here)}", ""]
        else:
            out += [
                f"On {host}, for {_span(drones)}:",
                "",
                f"    ./{SPIRE_TOKENS} <user>@{p.ground.host}",
                "",
            ]
    if not drones:
        out += [
            "No drone runs the client from the start: each spare gets its token",
            "before it starts (next sections).",
            "",
        ]
    out += [
        "A token works once, within an hour. The agent keeps its key and its",
        "certificate in its volume, so `stop`, `start` and `up -d` need no new",
        "token; `down -v` does.",
        "",
    ]
    return out


def _checks(c: _Context) -> List[str]:
    """The numbered list of the README's checks."""
    p = c.p
    items: List[Tuple[List[str], List[str]]] = []  # (text lines, code lines)
    if c.clients:
        addresses = ", ".join(d.addresses.swarm_net_drone for d in c.clients)
        names = " and ".join(f"`to_{cluster}_http`" for cluster in c.uploads)
        if p.registry == "ground":
            # The registry calls take the drone door: only the uploads pass
            # here, and only a group's leader uploads (D34).
            text = [
                f"Uploads pass the uplink: `docker logs uplink` on {p.ground.host} has",
                f"{names} lines from each group's leader (check 2), one of",
                f"{addresses}.",
            ]
        else:
            text = [
                f"Uploads pass the uplink: `docker logs uplink` on {p.ground.host} has",
                f"{names} lines from {addresses}.",
            ]
        items.append((text, []))
        for group, members in groups_of(c.clients).items():
            names = " ".join(d.name for d in members)
            hosts = ", ".join(sorted({d.airframe_host for d in members}))
            items.append(
                (
                    [
                        f"One leader of group {group}, on {hosts}: each drone prints "
                        "the same name."
                    ],
                    [
                        f"for d in {names}; do docker exec $d {IN_DRONE['etcdctl']} "
                        f"get /election/{group}/leader --print-value-only; done"
                    ],
                )
            )
    if p.drones:
        items.append(
            (
                [
                    f"QGC: start QGroundControl on {p.ground.host}. It listens on UDP "
                    f"{QGC_PORT} and",
                    f"shows the vehicles {p.drones[0].sysid} to {p.drones[-1].sysid}.",
                ],
                [],
            )
        )
        items += _gcs_checks(c)
        items += _registry_checks(c)
        items += _group_checks(c)
    asking = _asking(c)
    if asking:
        first = asking[0]
        items.append(
            (
                [
                    f"A spare asks first (J4): before you accept {first.name}, "
                    "`/onboarding` lists it",
                    "as `pending`, and Gazebo has no such drone. After the accept: "
                    "`accepted`, then",
                    "`active`, and `/drones` lists it with its stage.",
                ],
                [f"curl -s localhost:{GCS_OPERATOR_PORT}/onboarding"],
            )
        )
    if c.clients:
        first = c.clients[0]
        gazebo, there = p.gazebo.host, first.airframe_host
        opa = f"curl -s http://{_pod(first, 'opa')}:8181/v1/policies/policy/policy.rego"
        if there == gazebo:
            text = [
                f"The old policy push works, on {gazebo}. Push a policy that",
                "denies all calls, read it in one drone's OPA, then push the first",
                "policy back. Each push prints `Received OPA status 200` per drone.",
            ]
        else:
            text = [
                f"The old policy push works. On {gazebo}, push a policy that denies all",
                f"calls; read it in {first.name}'s OPA on {there}; then, on {gazebo}, push",
                "the first policy back. Each push prints `Received OPA status 200` per",
                "drone.",
            ]
            opa += f"   # on {there}"
        items.append(
            (
                text,
                [
                    f"./policy_push.sh {SHARED}/push/{POLICY_DECLINE.name}",
                    opa,
                    f"./policy_push.sh drones/{first.name}/policy.rego",
                ],
            )
        )
    out: List[str] = []
    for number, (text, code) in enumerate(items, 1):
        head = f"{number}. "
        indent = " " * len(head)  # Markdown: the item's text starts here
        out.append(f"{head}{text[0]}")
        out += [f"{indent}{line}" for line in text[1:]]
        if code:
            out += [""] + [f"{indent}    {line}" for line in code] + [""]
    if out and out[-1] != "":
        out.append("")
    return out


def _gcs_checks(c: _Context) -> List[Tuple[List[str], List[str]]]:
    """The gcs's checks (step W4): state, a group command, the closed door."""
    p = c.p
    first, last = p.drones[0], p.drones[-1]
    port = GCS_OPERATOR_PORT
    post = (
        f"curl -s -X POST localhost:{port}/groups/{first.group}/commands "
        "-H 'content-type: application/json' -d"
    )
    return [
        (
            [
                f"The gcs sees the drones: on {p.ground.host}, `/drones` lists "
                f"{first.name} to {last.name}",
                'with `"connected": true`, their mode and their position.',
            ],
            [f"curl -s localhost:{port}/drones"],
        ),
        (
            [
                f"A group command gives one result per drone, on {p.ground.host}. The "
                "drones climb once",
                "design-sketch step 0 is done; until then PX4 may refuse, and `reason` "
                "says why.",
            ],
            [
                f"""{post} '{{"do": "takeoff", "alt": 10}}'""",
                f"""{post} '{{"do": "land"}}'""",
            ],
        ),
        (
            [
                f"A drone cannot reach the operator door: on {first.airframe_host}, this "
                "must fail",
                "(connection refused).",
            ],
            [
                f"docker exec {first.name} timeout 2 bash -c "
                f"'</dev/tcp/{p.ground.address}/{port}'"
            ],
        ),
    ]


def _registry_checks(c: _Context) -> List[Tuple[List[str], List[str]]]:
    """The drone door's checks (step W5): opa, the registry, a lost drone."""
    p = c.p
    first, last = p.drones[0], p.drones[-1]
    other = p.drones[1] if len(p.drones) > 1 else None
    port = GCS_OPERATOR_PORT
    url = (
        f"http://{p.ground.address}:{p.ground.ports['gcs']}"
        f"/get-counter?group_id={first.group}"
    )

    def call(name: str) -> str:
        return (
            f"docker exec {first.name} curl -s -o /dev/null -w '%{{http_code}}\\n' "
            f"-H 'Authorization: Basic {name}:{first.group}' '{url}'"
        )

    checks: List[Tuple[List[str], List[str]]] = []
    spire = [d for d in _spire_drones(c) if d in c.clients]
    if spire:
        # J3: through the drone's Envoy, with its certificate. Without it,
        # the door does not even answer.
        first = spire[0]
        others = [d for d in p.drones if d is not first]
        other = others[0] if others else None
        door = f"http://{p.ground.address}:{p.ground.ports['gcs']}"
        url = c.urls[first.name][0] + f"/get-counter?group_id={first.group}"
        direct = f"{door}/get-counter?group_id={first.group}"
        checks.append(
            (
                [
                    f"The door takes calls with a drone's certificate only, on "
                    f"{first.airframe_host}: through",
                    f"{first.name}'s Envoy, this prints 200, then 403 (opa: its "
                    "certificate names",
                    f"{first.name}, not {other.name if other else 'another drone'}). "
                    "Straight to the door, without a",
                    "certificate, curl prints 000: the TLS handshake fails. The "
                    "uplink's log",
                    f"(`docker logs uplink` on {p.ground.host}) ends each call with "
                    "the caller's SPIFFE ID.",
                ],
                [call(first.name)]
                + ([call(other.name)] if other else [])
                + [
                    f"docker exec {first.name} curl -s -o /dev/null -w "
                    f"'%{{http_code}}\\n' -H 'Authorization: Basic {first.name}:"
                    f"{first.group}' '{direct}'"
                ],
            )
        )
        other = None  # the address check below is the one without SPIRE
    if other is not None:
        checks.append(
            (
                [
                    f"The drone door lets a drone call in its own name only, on "
                    f"{first.airframe_host}: this",
                    f"prints 200, then 403 (opa: {first.name} cannot call as "
                    f"{other.name}).",
                ],
                [call(first.name), call(other.name)],
            )
        )
    if c.clients and p.registry == "ground":
        checks.append(
            (
                [
                    f"The registry follows the groups, on {p.ground.host}: each "
                    "group's leader is the one of",
                    "check 2, and its counter grows. Every drone calls (W6): in "
                    "`/drones`, each",
                    "`client_last_seen` stays under 3 s.",
                ],
                [
                    f"curl -s localhost:{port}/groups",
                    f"curl -s localhost:{port}/drones",
                ],
            )
        )
    compose = f"docker compose -f drones/{last.name}/compose.yml"
    checks.append(
        (
            [
                f"A stopped drone is lost within 10 s. Stop {last.name} on "
                f"{last.airframe_host}; then, on {p.ground.host},",
                'its `/drones` entry shows `"lost": true`, and `/events` has '
                "`lost`. Start it again: `stop`",
                "and `start` keep the container, so its etcd member joins again.",
            ],
            [
                f"{compose} stop",
                f"curl -s localhost:{port}/drones/{last.name}",
                f"curl -s localhost:{port}/events",
                f"{compose} start",
            ],
        )
    )
    return checks


def _group_checks(c: _Context) -> List[Tuple[List[str], List[str]]]:
    """The group checks (step W6): a drone moves, a leader stops."""
    p = c.p
    if not c.clients or p.registry != "ground":
        return []
    group, members = next(iter(groups_of(c.clients).items()))
    if len(members) < 2:
        return []
    mover = members[-1]
    taken = {d.group for d in p.drones}
    other = f"{group}_b"
    while other in taken:
        other += "_b"
    port = GCS_OPERATOR_PORT
    move = (
        f"curl -s -X POST localhost:{port}/drones/{mover.name}/group "
        "-H 'content-type: application/json' -d"
    )
    checks: List[Tuple[List[str], List[str]]] = [
        (
            [
                "A drone moves to another group, and both groups have a leader, on "
                f"{p.ground.host}.",
                f"Move {mover.name} to {other}. After 10 s, `/groups` shows {group} "
                f"and {other} with a",
                f"leader each, and {mover.name} leads {other}. Then move it back.",
            ],
            [
                f"""{move} '{{"group": "{other}"}}'""",
                f"curl -s localhost:{port}/groups",
                f"""{move} '{{"group": "{group}"}}'""",
            ],
        )
    ]
    # etcd keeps its majority when one drone stops. 15 s: the lease's 6 s, and
    # if the drone held etcd's raft leader, a raft election that extends the
    # lease once more.
    if len(p.drones) >= 3:
        hosts = ", ".join(sorted({d.airframe_host for d in members}))
        compose = "docker compose -f drones/LEADER/compose.yml"
        checks.append(
            (
                [
                    "A stopped leader gives one new leader within 15 s, and the "
                    "registry follows it.",
                    "`LEADER` is the `leader` that the first command prints; run "
                    "`compose` on its",
                    f"host ({hosts}). The third command names another drone, and the "
                    "counter goes on.",
                ],
                [
                    f"curl -s localhost:{port}/groups/{group}",
                    f"{compose} stop",
                    f"curl -s localhost:{port}/groups/{group}",
                    f"{compose} start",
                ],
            )
        )
    return checks


def _summary(c: _Context) -> List[str]:
    p = c.p
    lines = [title(p)]

    def row(label: str, text: str) -> None:
        lines.append(f"  {label:<11} {text}")

    routes = _uplink_routes(c)
    forwards = "; ".join(f"{port} -> {gateway}" for _, port, gateway in routes)
    row(
        "ground",
        f"{p.ground.host}: uplink and gcs_router at {p.ground.address}"
        + (f"; uplink {forwards}" if forwards else "; uplink forwards nothing"),
    )
    row(
        "gcs",
        f"{p.ground.host}: {len(p.drones)} drones in ground/drones.json; "
        f"operator door 127.0.0.1:{GCS_OPERATOR_PORT}; drone door "
        f"{p.ground.address}:{p.ground.ports['gcs']} with opa",
    )
    if p.gazebo is not None and _airframes(c):
        net = "the overlay sim_net" if _overlay(c) else "sim_net, in its host's network"
        row("gazebo", f"{p.gazebo.host}: ./gazebo.sh, at {p.gazebo.address} on {net}")
    if _swarm(c):
        workers = _workers(c)
        row(
            "swarm",
            f"manager {p.networks.manager}"
            + (f"; joins it: {', '.join(workers)}" if workers else ""),
        )
    for host in sorted({d.airframe_host for d in p.drones}):
        here = [d for d in p.drones if d.airframe_host == host]
        models = ", ".join(sorted({c.airframes[d.model].sim_model for d in here}))
        row(
            "drones",
            f"{host}: {_span(here)}, PX4 {models} as instances "
            f"{here[0].px4_instance}-{here[-1].px4_instance}",
        )
    for host in sorted({d.airframe_host for d in p.spares}):
        here = [d for d in p.spares if d.airframe_host == host]
        asks = [d for d in here if _asks(c, d)]
        if len(asks) == len(here):
            what = "they ask to join, and start once accepted (J4)"
        elif asks:
            verb = "asks" if len(asks) == 1 else "ask"
            what = (
                f"{_span(asks)} {verb} to join (J4); the others start once the gcs "
                "admits them"
            )
        else:
            what = "they start once the gcs admits them"
        row("spares", f"{host}: {_span(here)}, in {ONBOARD}/slots.json; {what}")
    if c.clients:
        row("etcd", f"one cluster: {_span(c.clients)}")
    if c.client_spares:
        spares = _span(c.client_spares)
        once = "accepted" if c.o.spire else "admitted"
        row(
            "etcd join",
            f"{spares} join it through the gcs, once {once} (J2)"
            if c.clients
            else f"{spares}: the first one {once} starts it; the others join (J2)",
        )
    if c.o.spire:
        agents = _spire_drones(c)
        row(
            "identity",
            f"SPIRE {SPIRE_VERSION} on {p.ground.host}, port {SPIRE_PORT}; "
            + (
                f"agents with {_span(agents)}; tokens: ./{SPIRE_TOKENS}; "
                if agents
                else "no agents; "
            )
            + "the door takes mTLS only (J3)",
        )
    asking = _asking(c)
    if asking:
        verb = "asks" if len(asking) == 1 else "ask"
        row(
            "onboarding",
            f"{_span(asking)} {verb} to join; ground/opa/onboard.rego checks each, "
            f"then you accept it; active within {c.active_timeout:g} s, or it fails; "
            f"first lists in {ONBOARD}/onboard.json (J4)",
        )
    if c.clients:
        row("push", f"policy_push.yaml: {len(c.clients)} targets")
    if c.clients or c.client_spares:
        images = len(_image_copies(c))
        row(
            "shared",
            f"client code, {len(SHARED_SCRIPTS)} scripts, "
            f"{images} image{'' if images == 1 else 's'} "
            f"from {show(c.o.images)}",
        )
    return lines


# ------------------------------------------------------------------- writing


def write_generated(generated: Generated, out_dir: Path) -> List[Problem]:
    """Write the files. Returns warnings about drone folders that the
    placement no longer has."""
    for rel, text in generated.files.items():
        target = out_dir / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
        if rel.endswith(".sh"):
            target.chmod(0o755)
    for rel, source in generated.copies.items():
        target = out_dir / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        if not _copied_already(source, target):
            shutil.copyfile(source, target)
    for rel in generated.folders:
        (out_dir / rel).mkdir(parents=True, exist_ok=True)
    # The images of an earlier generate that this one does not copy. Files are
    # replaced in place: a running drone keeps its mount of shared/.
    images = out_dir / SHARED_IMAGES
    if images.is_dir():
        keep = {out_dir / rel for rel in generated.copies}
        for path in images.iterdir():
            if path.is_file() and path not in keep:
                path.unlink()
    problems = []
    drones = out_dir / "drones"
    for folder in sorted(drones.iterdir()) if drones.is_dir() else []:
        if (
            folder.is_dir()
            and f"drones/{folder.name}/compose.yml" not in generated.files
        ):
            problems.append(
                Problem(
                    f"drones/{folder.name} is not in this placement: stop it, then remove the folder",
                    file=show(out_dir),
                    severity="warning",
                )
            )
    return problems


def _copied_already(source: Path, target: Path) -> bool:
    """The target is the source, or a copy that is newer and of its size."""
    if not target.is_file():
        return False
    if os.path.samefile(source, target):  # --images was this folder's shared/images
        return True
    have, want = target.stat(), source.stat()
    return have.st_size == want.st_size and have.st_mtime >= want.st_mtime


# ------------------------------------------------------------------- helpers


class _Dumper(yaml.SafeDumper):
    """Writes a string with a newline in double quotes: "...\\n"."""


def _string(dumper: yaml.SafeDumper, value: str) -> yaml.ScalarNode:
    style = '"' if "\n" in value else None
    return dumper.represent_scalar("tag:yaml.org,2002:str", value, style=style)


_Dumper.add_representer(str, _string)


def _yaml(data: Any) -> str:
    return HEADER + yaml.dump(
        data,
        Dumper=_Dumper,
        sort_keys=False,
        default_flow_style=False,
        width=4096,
        allow_unicode=True,
    )


def _span(drones: List[PlacedDrone]) -> str:
    if len(drones) == 1:
        return drones[0].name
    numbers = [d.sysid for d in drones]
    if numbers == list(range(numbers[0], numbers[0] + len(numbers))):
        return f"{drones[0].name}-{numbers[-1]}"
    return ", ".join(d.name for d in drones)


def _is_address(host: str) -> bool:
    try:
        ipaddress.IPv4Address(host)
        return True
    except ValueError:
        return False
