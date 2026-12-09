"""Models of the experiment files: Infra, ServiceDeployment, Site and a site's local file.

Keys: scenario template (doc/20261129-scenario-template.md), sections 3.1 and 3.3.
Rules: S1 plan (doc/20261130-plan-scenario-input.md), section 5. Unknown keys are
errors. The Scenario model comes later, with the experiment part.

Python 3.9: write Optional[X], not X | None (pydantic cannot evaluate the latter).
"""

import ipaddress
import re
from typing import Annotated, Any, Dict, List, Literal, Optional, Tuple, Type, Union

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Discriminator,
    Field,
    FiniteFloat,
    Tag,
    WithJsonSchema,
    model_validator,
)

from .units import Duration, Percent, Rate, duration_ms

API_VERSION = "sagely/v1alpha1"
FIRST_NUMBER = 101  # drone numbers and sysids: 101 to 239 (design sketch 4.2)
LAST_NUMBER = 239
MAX_DRONES = LAST_NUMBER - FIRST_NUMBER + 1


def _text_type(
    pattern: str, rule: str, reserved: Optional[Dict[str, str]] = None
) -> Any:
    regex = re.compile(pattern)
    reserved = reserved or {}

    def check(value: str) -> str:
        if value in reserved:
            raise ValueError(f"{value!r} is reserved: {reserved[value]}")
        if len(value) > 63 or not regex.match(value):
            raise ValueError(f"{value!r} is not a valid name: {rule}")
        return value

    return Annotated[
        str,
        AfterValidator(check),
        WithJsonSchema({"type": "string", "pattern": pattern, "maxLength": 63}),
    ]


# Group, cluster, host and label names end up in container and host names.
Name = _text_type(
    r"^[a-z][a-z0-9-]*$",
    "use lowercase letters, digits and '-', and start with a letter",
)
GroupName = _text_type(
    r"^[a-z][a-z0-9-]*$",
    "use lowercase letters, digits and '-', and start with a letter",
    reserved={
        "all": "in a timeline it means every group",
        "same": "in callers it means the group itself",
    },
)
ServiceName = _text_type(
    r"^[a-z][a-z0-9_-]*$",
    "use lowercase letters, digits, '_' and '-', and start with a letter",
)
PlainName = _text_type(r"^[A-Za-z0-9_-]+$", "use letters, digits, '_' and '-'")

_DOCKER = r"^(unix|ssh|tcp)://\S+$"


def _docker_endpoint(value: str) -> str:
    if not re.match(_DOCKER, value):
        raise ValueError(
            f"{value!r} is not a Docker endpoint: "
            "write unix:///var/run/docker.sock, ssh://host or tcp://host:port"
        )
    return value


DockerEndpoint = Annotated[
    str,
    AfterValidator(_docker_endpoint),
    WithJsonSchema(
        {
            "type": "string",
            "pattern": _DOCKER,
            "description": "unix:///var/run/docker.sock, ssh://host or tcp://host:port",
        }
    ),
]


def _unique(values: List[Any]) -> List[Any]:
    twice = [v for i, v in enumerate(values) if v in values[:i]]
    if twice:
        raise ValueError(f"{twice[0]!r} is listed twice")
    return values


def _unique_list(item: Any) -> Any:
    return Annotated[List[item], AfterValidator(_unique)]


class Strict(BaseModel):
    """Unknown keys are errors."""

    model_config = ConfigDict(extra="forbid")


class Metadata(Strict):
    name: Name = Field(description="Equal to the file name without .yml.")
    description: Optional[str] = None


class _Header(Strict):
    apiVersion: Literal["sagely/v1alpha1"]
    kind: str
    metadata: Metadata


# ---------------------------------------------------------------- infra


class Camera(Strict):
    width: int = Field(ge=1, description="pixels")
    height: int = Field(ge=1, description="pixels")
    rate_hz: float = Field(gt=0, description="frames per second")


class Spawn(Strict):
    """Drone j of the group (j = 0, 1, ...) starts at origin + j * step."""

    origin: Tuple[FiniteFloat, FiniteFloat, FiniteFloat] = Field(
        description="[x, y, z] of the group's first drone in the world, in meters"
    )
    yaw: FiniteFloat = Field(
        0.0, description="radians, the same for every drone of the group"
    )
    step: Tuple[FiniteFloat, FiniteFloat] = Field(
        description="[dx, dy] from one drone to the next, in meters"
    )


class CompanionLabels(Strict):
    labels: _unique_list(Name) = Field(
        min_length=1, description="hosts with the role companions and all these labels"
    )


def _companion_tag(value: Any) -> Optional[str]:
    if value == "with_airframe":
        return "<with_airframe>"
    if isinstance(value, (dict, CompanionLabels)):
        return "<labels>"
    return None


Companion = Annotated[
    Union[
        Annotated[Literal["with_airframe"], Tag("<with_airframe>")],
        Annotated[CompanionLabels, Tag("<labels>")],
    ],
    Discriminator(
        _companion_tag,
        custom_error_type="companion",
        custom_error_message="must be with_airframe or {labels: [...]}",
    ),
]


class DroneGroup(Strict):
    size: int = Field(ge=0, le=MAX_DRONES, description="number of drones in the group")
    spares: int = Field(
        0,
        ge=0,
        le=MAX_DRONES,
        description="drones that join later, once the GCS accepts them "
        "(doc/20261203-design-join-and-missions.md, 4.1)",
    )
    model: PlainName = Field(
        description="Gazebo model of the airframe, e.g. x500_sagely_cam"
    )
    camera: Optional[Camera] = Field(None, description="default: the model's camera")
    spawn: Optional[Spawn] = Field(
        None, description="default: today's layout (S1 plan, 5)"
    )
    companion: Companion = Field(
        "with_airframe",
        description="where the drone's containers run: with_airframe, or {labels: [...]}",
    )

    @model_validator(mode="after")
    def _has_a_drone(self) -> "DroneGroup":
        if self.size + self.spares == 0:
            raise ValueError("a group needs a drone or a spare: give size or spares")
        return self


class ClusterSpec(Strict):
    workers: int = Field(0, ge=0, description="nodes besides the k3s server")


class Link(Strict):
    """netem values added on one hop. Empty: nothing added."""

    delay: Optional[Duration] = None
    jitter: Optional[Duration] = None
    loss: Optional[Percent] = None
    rate: Optional[Rate] = None

    @model_validator(mode="after")
    def _jitter_needs_delay(self) -> "Link":
        if (
            self.jitter is not None
            and self.delay is None
            and duration_ms(self.jitter) > 0
        ):
            raise ValueError("jitter needs a delay: netem adds it to the delay")
        return self


class Links(Strict):
    radio: Optional[Link] = Field(
        None, description="drone <-> base station; the rate is shared"
    )
    uav_uav: Optional[Link] = Field(None, description="drone <-> drone")
    backhaul: Optional[Link] = Field(
        None, description="base station <-> cloud, on top of the WAN"
    )


class InfraBody(Strict):
    """What exists: groups of drones, clusters, links (template 3.1)."""

    world: PlainName = Field("drones_world", description="Gazebo world")
    drones: Dict[GroupName, DroneGroup] = Field(
        default_factory=dict,
        description="groups of drones; their order sets the drone numbers, from 101",
    )
    clusters: Dict[Name, ClusterSpec] = Field(
        default_factory=dict, description="built by infrastructure/"
    )
    registry: Literal["ground", "edge"] = Field("ground", description="D16")
    links: Links = Field(
        default_factory=Links, description="hops with netem (testbed 4)"
    )


class InfraFile(InfraBody, _Header):
    model_config = ConfigDict(title="SAGELY infra file")
    kind: Literal["Infra"]


# ----------------------------------------------------------- deployment


class GroupServices(Strict):
    services: _unique_list(ServiceName) = Field(default_factory=list)
    send_to: Optional[Name] = Field(None, description="a cluster of the infra")
    callers: _unique_list(Name) = Field(
        default_factory=list,
        description="groups that may call this group's services; same = the group itself (D17)",
    )


class App(Strict):
    replicas: int = Field(1, ge=1)
    send_to: Optional[Name] = Field(None, description="another cluster of the infra")


class ClusterApps(Strict):
    apps: Dict[ServiceName, App] = Field(default_factory=dict)


class Policy(Strict):
    initial: Optional[str] = Field(None, description="Rego file of the first policy")
    size_kb: Optional[int] = Field(
        None, ge=1, description="policy size (ICWS experiments)"
    )


class DeploymentBody(Strict):
    """What runs on the infra: services, apps, parameters, policy (template 3.1)."""

    drones: Dict[GroupName, GroupServices] = Field(
        default_factory=dict, description="groups of the infra"
    )
    clusters: Dict[Name, ClusterApps] = Field(
        default_factory=dict, description="clusters of the infra"
    )
    params: Dict[ServiceName, Dict[str, Any]] = Field(
        default_factory=dict,
        description="values per service, e.g. client: {upload_hz: 1} and gcs: "
        "{active_timeout: 180}; generate checks these two, the others once "
        "services have contracts (D18)",
    )
    policy: Policy = Field(default_factory=Policy)


class DeploymentFile(DeploymentBody, _Header):
    model_config = ConfigDict(title="SAGELY service deployment file")
    kind: Literal["ServiceDeployment"]


# ----------------------------------------------------------------- site

Role = Literal["gazebo", "airframes", "companions", "ground"]


class Host(Strict):
    docker: DockerEndpoint
    arch: Literal["amd64", "arm64"]
    profile: Optional[Name] = Field(
        None, description="hardware profile, for service variants"
    )
    labels: _unique_list(Name) = Field(default_factory=list)
    roles: _unique_list(Role) = Field(min_length=1)
    max_drones: Optional[int] = Field(
        None, ge=1, description="airframes and companions are counted separately"
    )
    nic: Optional[str] = Field(
        None, min_length=1, description="parent card of swarm_net (D20)"
    )

    @model_validator(mode="after")
    def _limit_needed(self) -> "Host":
        if self.max_drones is None and {"airframes", "companions"} & set(self.roles):
            raise ValueError(
                "max_drones is needed for a host with the role airframes or companions"
            )
        return self


def _net_pattern(value: str) -> str:
    if value.count("N") != 1 or not re.match(r"^[0-9.N]+/\d+$", value):
        raise ValueError(
            f"{value!r} must hold one N for the drone number, e.g. 10.44.N.0/24"
        )
    for number in (FIRST_NUMBER, LAST_NUMBER):
        try:
            ipaddress.IPv4Network(value.replace("N", str(number)))
        except ValueError as e:
            raise ValueError(f"{value!r} with N = {number} is not a network: {e}")
    return value


NetPattern = Annotated[
    str,
    AfterValidator(_net_pattern),
    WithJsonSchema(
        {
            "type": "string",
            "pattern": r"^[0-9.]*N[0-9.]*/[0-9]+$",
            "description": "a network with N for the drone number, e.g. 10.44.N.0/24",
        }
    ),
]


class SimNet(Strict):
    driver: Literal["bridge", "overlay"] = Field(
        "bridge",
        description="bridge: Gazebo runs on its host, and every drone there; "
        "overlay: a Docker swarm network across hosts, with Gazebo in a "
        "container (D13, D26)",
    )
    subnet: ipaddress.IPv4Network = ipaddress.IPv4Network("10.42.0.0/16")


class SwarmNet(Strict):
    driver: Literal["bridge", "macvlan", "ipvlan", "overlay"] = Field(
        "bridge",
        description="bridge: the drones and the ground on one host; macvlan or "
        "ipvlan: on the lab switch, from each host's wired card (D20); overlay: "
        "a Docker swarm network across hosts, like an overlay sim_net (D13)",
    )
    subnet: ipaddress.IPv4Network = ipaddress.IPv4Network("10.43.0.0/16")
    gateway: Optional[ipaddress.IPv4Address] = None

    @model_validator(mode="after")
    def _gateway_inside(self) -> "SwarmNet":
        if self.gateway is not None and self.gateway not in self.subnet:
            raise ValueError(f"the gateway {self.gateway} is not in {self.subnet}")
        return self


class PatternNet(Strict):
    pattern: NetPattern


class Network(Strict):
    manager: Optional[Name] = Field(
        None, description="host of the Docker swarm manager (D13)"
    )
    lan_mbit: Optional[float] = Field(
        None, gt=0, description="LAN speed, for the camera check"
    )
    sim_net: SimNet = Field(default_factory=SimNet)
    swarm_net: SwarmNet = Field(default_factory=SwarmNet)
    pod_nets: PatternNet = Field(
        default_factory=lambda: PatternNet(pattern="10.44.N.0/24")
    )
    link_nets: PatternNet = Field(
        default_factory=lambda: PatternNet(pattern="10.45.N.0/24")
    )


class Ground(Strict):
    host: Name = Field(description="the host with the role ground (D19)")


class SiteBody(Strict):
    """The simulation machines of one lab (template 3.3)."""

    hosts: Dict[Name, Host] = Field(min_length=1)
    network: Network = Field(default_factory=Network)
    ground: Optional[Ground] = None


class SiteFile(SiteBody, _Header):
    model_config = ConfigDict(title="SAGELY site file")
    kind: Literal["Site"]


class HostLocal(Strict):
    docker: Optional[DockerEndpoint] = None
    nic: Optional[str] = Field(None, min_length=1)


class SiteLocal(Strict):
    """<site>.local.yml: private values only, merged on top of <site>.yml."""

    model_config = ConfigDict(title="SAGELY site local file")
    hosts: Dict[Name, HostLocal] = Field(default_factory=dict)


# The kinds that can be checked now, by their `kind` value.
FILE_MODELS: Dict[str, Type[BaseModel]] = {
    "Infra": InfraFile,
    "ServiceDeployment": DeploymentFile,
    "Site": SiteFile,
}
LATER_KINDS = {"Scenario": "the Scenario model comes with the experiment part"}

# experiments/schema/<name>.schema.json
SCHEMA_FILES: Dict[str, Type[BaseModel]] = {
    "infra": InfraFile,
    "deployment": DeploymentFile,
    "site": SiteFile,
}
