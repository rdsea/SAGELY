"""plan: an infra, a deployment and a site give placement.yml (ground services
plan, section 2; S1 plan, sections 9 and 10).

The models below are the contract with the generator (step W3): it reads
placement.yml with load_placement() and nothing else. Values from *.local.yml
never go into it.
"""

import hashlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional, Tuple, Union

import yaml
from pydantic import ConfigDict, Field

from . import resolve
from .allocate import Allocated, allocate
from .checks import Finding, check_against_infra, suggest
from .files import problem_at
from .place import Placed, place
from .resolve import LOCAL_SITE, Input
from .schema import API_VERSION, App, Camera, Links, Policy, SimNet, Strict, SwarmNet
from .yamlio import Problem

# The ground's ports on swarm_net (ground services plan, sections 3 and 4).
# edge_http and cloud_http: plain HTTP until the gateways have certificates.
GROUND_PORTS = {
    "gcs": 1342,
    "edge": 8443,
    "cloud": 9443,
    "edge_http": 8080,
    "cloud_http": 9080,
}
HEADER = (
    "# Written by ./swarmctl plan. Do not edit: change the inputs and run plan again.\n"
    "# Format: Placement in swarm_simulation/scenario/plan.py.\n"
)


class Addresses(Strict):
    sim_net: str = Field(description="PX4 (the airframe) on sim_net")
    swarm_net: str = Field(description="Envoy: the drone's radio address")
    swarm_net_drone: str = Field(
        description="today's drone container on swarm_net, until D8"
    )
    pod_net: str
    link_net: str


class PlacedDrone(Strict):
    name: str
    group: str
    index: int = Field(description="in the group, from 0")
    sysid: int
    px4_instance: int = Field(description="px4 -i; sysid - 1")
    model: str
    pose: Tuple[float, float, float, float, float, float] = Field(
        description="x, y, z, roll, pitch, yaw"
    )
    camera: Optional[Camera] = Field(None, description="none: the model's camera")
    airframe_host: str
    companion_host: str
    services: List[str] = Field(default_factory=list)
    send_to: Optional[str] = None
    callers: List[str] = Field(
        default_factory=list, description="groups; 'same' is resolved"
    )
    mavlink_port: int = Field(description="UDP port of this drone at the ground")
    addresses: Addresses


class PlacedCluster(Strict):
    provider: Optional[Literal["cpouta", "lan", "kind", "docker"]] = Field(
        None, description="from infrastructure/input.yml; kind on site local"
    )
    workers: int
    apps: Dict[str, App] = Field(default_factory=dict)


class PlacedGazebo(Strict):
    host: str
    address: str = Field(description="on sim_net")
    world: str


class PlacedGround(Strict):
    host: str
    address: str = Field(description="on swarm_net: the one address drones use")
    ports: Dict[str, int]


class PlacedNetworks(Strict):
    """The site's shared networks, for creating them (W3). Each host's nic, the
    parent of a macvlan swarm_net, stays in the site's local file."""

    sim_net: SimNet
    swarm_net: SwarmNet
    manager: Optional[str] = Field(
        None, description="the Docker swarm manager, for an overlay sim_net (D13)"
    )


class SourceFile(Strict):
    name: Optional[str] = None
    file: Optional[str] = Field(None, description="none: built in")
    sha256: Optional[str] = None


class Sources(Strict):
    infra: SourceFile
    deployment: Optional[SourceFile] = None
    site: SourceFile
    clusters: Optional[SourceFile] = None


class Placement(Strict):
    """placement.yml"""

    model_config = ConfigDict(title="SAGELY placement (written by swarmctl plan)")
    apiVersion: Literal["sagely/v1alpha1"] = API_VERSION
    kind: Literal["Placement"] = "Placement"
    sources: Sources
    gazebo: Optional[PlacedGazebo] = None
    ground: PlacedGround
    networks: PlacedNetworks
    drones: List[PlacedDrone] = Field(default_factory=list)
    spares: List[PlacedDrone] = Field(
        default_factory=list,
        description="drones that join later, once the GCS accepts them (J1)",
    )
    clusters: Dict[str, PlacedCluster] = Field(default_factory=dict)
    registry: Literal["ground", "edge"]
    links: Links
    params: Dict[str, Dict[str, Any]] = Field(default_factory=dict)
    policy: Policy


@dataclass
class PlanResult:
    placement: Optional[Placement] = None
    problems: List[Problem] = field(default_factory=list)
    summary: List[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return all(p.severity != "error" for p in self.problems)


def plan_files(
    infra_arg: str,
    deployment_arg: Optional[str] = None,
    site_arg: str = LOCAL_SITE,
    clusters_file: Optional[Path] = None,
    services_dir: Optional[Path] = None,
) -> PlanResult:
    """Find, check and place. Raises resolve.UsageError for a file that does not
    exist. By default, clusters_file is infrastructure/input.yml, and
    services_dir is swarm_simulation/services."""
    clusters_file = clusters_file or resolve.CLUSTER_INPUT
    services_dir = services_dir or resolve.SERVICES_DIR
    infra_path = resolve.find(infra_arg, "infra", "infra")
    deployment_path = (
        resolve.find(deployment_arg, "deployments", "deployment")
        if deployment_arg is not None
        else None
    )
    site_path = resolve.find_site(site_arg)

    result = PlanResult()
    infra = resolve.read(infra_path, "infra", "Infra", result.problems)
    deployment = None
    if deployment_path is not None:
        deployment = resolve.read(
            deployment_path, "deployment", "ServiceDeployment", result.problems
        )
    site = resolve.read_site(site_path, result.problems)
    if infra is None or site is None or (deployment_path and deployment is None):
        return result
    make_plan(infra, deployment, site, clusters_file, services_dir, result)
    return result


def make_plan(
    infra: Input,
    deployment: Optional[Input],
    site: Input,
    clusters_file: Path,
    services_dir: Path,
    result: PlanResult,
) -> None:
    inputs: Dict[str, Optional[Input]] = {
        "infra": infra,
        "deployment": deployment,
        "site": site,
    }
    findings: List[Finding] = []
    if deployment is not None:
        findings += check_against_infra(deployment.model, infra.model, infra.name)
    placed, found = place(infra.model, site.model, site.name)
    findings += found
    drones, special, found = allocate(infra.model, site.model.network)
    findings += found
    cluster_problems: List[Problem] = []
    providers, clusters = _providers(
        infra, site, clusters_file, findings, cluster_problems
    )
    result.problems += [_problem(f, inputs) for f in findings]
    result.problems += cluster_problems
    if deployment is not None:
        result.problems += _manifest_warnings(deployment.model, services_dir)
    if not result.ok:
        return
    result.placement = _assemble(
        infra, deployment, site, clusters, placed, drones, special, providers
    )
    result.summary = summary(result.placement, site)


def _providers(
    infra: Input,
    site: Input,
    clusters_file: Path,
    findings: List[Finding],
    problems: List[Problem],
) -> Tuple[Dict[str, Optional[str]], Optional[Input]]:
    """Each cluster's provider. On site local every cluster is a kind cluster;
    elsewhere it comes from infrastructure/input.yml (infrastructure/README.md).
    Its local file is checked here; only generate uses its addresses."""
    names = list(infra.model.clusters)
    if not names:
        return {}, None
    if site.name == LOCAL_SITE:
        return {name: "kind" for name in names}, None
    providers: Dict[str, Optional[str]] = {name: None for name in names}
    shown = resolve.show(clusters_file)
    if not clusters_file.is_file():
        problems.append(
            Problem(
                f"{shown} not found (infrastructure/README.md): clusters not checked",
                severity="warning",
            )
        )
        return providers, None
    clusters = resolve.read_clusters(clusters_file, problems)
    if clusters is None:
        return providers, None
    addresses = resolve.read_cluster_local(clusters, problems)
    local = resolve.show(resolve.local_path(clusters_file))
    known = list(clusters.model.clusters)
    for name, spec in infra.model.clusters.items():
        entry = clusters.model.clusters.get(name)
        if entry is None:
            findings.append(
                Finding(
                    ("clusters", name),
                    f"no cluster {name!r} in {shown}{suggest(name, known, 'clusters')}",
                    source="infra",
                )
            )
            continue
        providers[name] = entry.provider
        if entry.provider != "docker":
            continue
        if spec.workers:
            findings.append(
                Finding(
                    ("clusters", name, "workers"),
                    f"workers: {spec.workers}, but cluster {name} is provider docker in "
                    f"{shown}: containers on one machine, so 0",
                    source="infra",
                )
            )
        if entry.address is None and name not in addresses:
            problems.append(
                problem_at(
                    clusters.doc,
                    ("clusters", name),
                    f"cluster {name} (provider docker) has no address yet; generate "
                    f"needs clusters.{name}.address in {local}",
                    "warning",
                )
            )
    return providers, clusters


def _problem(finding: Finding, inputs: Dict[str, Optional[Input]]) -> Problem:
    source = inputs.get(finding.source)
    if source is not None and source.doc is not None:
        return problem_at(source.doc, finding.path, finding.message, finding.severity)
    prefix = f"{finding.source} {source.name} (built in): " if source else ""
    return Problem(prefix + finding.message, severity=finding.severity)


def _manifest_warnings(deployment: Any, services_dir: Path) -> List[Problem]:
    services: List[str] = []
    for spec in deployment.drones.values():
        services += [s for s in spec.services if s not in services]
    missing = [s for s in services if not (services_dir / s).is_dir()]
    if not missing:
        return []
    what = "service" if len(missing) == 1 else "services"
    verb = "has" if len(missing) == 1 else "have"
    return [
        Problem(
            f"{what} {', '.join(missing)} {verb} no manifest yet (D18): not checked",
            severity="warning",
        )
    ]


def _assemble(
    infra: Input,
    deployment: Optional[Input],
    site: Input,
    clusters: Optional[Input],
    placed: Placed,
    drones: List[Allocated],
    special: Dict[str, str],
    providers: Dict[str, Optional[str]],
) -> Placement:
    body = infra.model
    services = deployment.model if deployment is not None else None
    placed_drones: List[PlacedDrone] = []
    placed_spares: List[PlacedDrone] = []
    for drone in drones:
        group = body.drones[drone.group]
        runs = services.drones.get(drone.group) if services else None
        key = (drone.group, drone.index)
        (placed_spares if drone.spare else placed_drones).append(
            PlacedDrone(
                name=drone.name,
                group=drone.group,
                index=drone.index,
                sysid=drone.number,
                px4_instance=drone.px4_instance,
                model=group.model,
                pose=drone.pose,
                camera=group.camera,
                airframe_host=placed.airframe[key],
                companion_host=placed.companion[key],
                services=list(runs.services) if runs else [],
                send_to=runs.send_to if runs else None,
                callers=_callers(runs.callers, drone.group) if runs else [],
                mavlink_port=drone.mavlink_port,
                addresses=Addresses(**drone.addresses),
            )
        )
    placed_clusters = {}
    for name, spec in body.clusters.items():
        apps = services.clusters.get(name) if services else None
        placed_clusters[name] = PlacedCluster(
            provider=providers.get(name),
            workers=spec.workers,
            apps=dict(apps.apps) if apps else {},
        )
    gazebo = None
    if placed.gazebo is not None:
        gazebo = PlacedGazebo(
            host=placed.gazebo, address=special["gazebo"], world=body.world
        )
    return Placement(
        sources=Sources(
            infra=_source(infra),
            deployment=_source(deployment) if deployment else None,
            site=_source(site),
            clusters=_source(clusters) if clusters else None,
        ),
        gazebo=gazebo,
        ground=PlacedGround(
            host=placed.ground, address=special["ground"], ports=dict(GROUND_PORTS)
        ),
        networks=PlacedNetworks(
            sim_net=site.model.network.sim_net,
            swarm_net=site.model.network.swarm_net,
            manager=site.model.network.manager,
        ),
        drones=placed_drones,
        spares=placed_spares,
        clusters=placed_clusters,
        registry=body.registry,
        links=body.links,
        params=dict(services.params) if services else {},
        policy=services.policy if services else Policy(),
    )


def _callers(callers: List[str], group: str) -> List[str]:
    out: List[str] = []
    for caller in callers:
        name = group if caller == "same" else caller
        if name not in out:
            out.append(name)
    return out


def _source(given: Input) -> SourceFile:
    if given.file is None:
        return SourceFile(name=given.name)
    name = None if given.role == "clusters" else given.name
    digest = hashlib.sha256(given.file.read_bytes()).hexdigest()
    return SourceFile(name=name, file=resolve.show(given.file), sha256=digest)


# ------------------------------------------------------------------ output


def placement_text(placement: Placement) -> str:
    data = placement.model_dump(mode="json", exclude_none=True)
    if not data["spares"]:
        del data["spares"]  # placements without spares stay as they were
    return HEADER + yaml.safe_dump(
        data, sort_keys=False, default_flow_style=None, width=4096, allow_unicode=True
    )


def write_placement(placement: Placement, out_dir: Path) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    target = out_dir / "placement.yml"
    target.write_text(placement_text(placement), encoding="utf-8")
    return target


def load_placement(path: Union[str, Path]) -> Placement:
    """For the generator (W3): read and validate placement.yml."""
    data = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    return Placement.model_validate(data)


def title(placement: Placement) -> str:
    """`infra + deployment on site`: the first line of plan's and generate's output."""
    sources = placement.sources
    text = f"{sources.infra.name}"
    if sources.deployment is not None:
        text += f" + {sources.deployment.name}"
    text += f" on {sources.site.name}"
    if sources.site.file is None:
        text += " (built in)"
    return text


def summary(placement: Placement, site: Input) -> List[str]:
    head = title(placement)
    if placement.sources.deployment is None:
        head += "; no deployment, so no services"
    lines = [head]

    def row(label: str, text: str) -> None:
        lines.append(f"  {label:<11} {text}")

    for i, (group, members) in enumerate(groups_of(placement.drones).items()):
        first = members[0]
        span = first.name
        if len(members) > 1:
            span += f"-{members[-1].sysid}"
        text = f"{span}: group {group}; " + (", ".join(first.services) or "no services")
        if first.send_to:
            text += f"; send_to {first.send_to}"
        row("drones" if i == 0 else "", text)
    for i, (group, members) in enumerate(groups_of(placement.spares).items()):
        span = members[0].name
        if len(members) > 1:
            span += f"-{members[-1].sysid}"
        row(
            "spares" if i == 0 else "",
            f"{span}: group {group}; join once the gcs admits them",
        )
    limits = {name: host.max_drones for name, host in site.model.hosts.items()}
    for label, attribute in (
        ("airframes", "airframe_host"),
        ("companions", "companion_host"),
    ):
        counts: Dict[str, int] = {}
        for drone in placement.drones + placement.spares:
            host = getattr(drone, attribute)
            counts[host] = counts.get(host, 0) + 1
        if counts:
            row(
                label,
                ", ".join(f"{h} ({n} of max {limits[h]})" for h, n in counts.items()),
            )
    if placement.gazebo is not None:
        gazebo = placement.gazebo
        row("gazebo", f"{gazebo.host} at {gazebo.address}, world {gazebo.world}")
    row("ground", f"{placement.ground.host} at {placement.ground.address}")
    if placement.clusters:
        parts = []
        for name, cluster in placement.clusters.items():
            label = f"{name} ({cluster.provider})" if cluster.provider else name
            apps = [
                app + (f" -> {spec.send_to}" if spec.send_to else "")
                for app, spec in cluster.apps.items()
            ]
            parts.append(f"{label}: {', '.join(apps) or 'no apps'}")
        row("clusters", "; ".join(parts))
    return lines


def groups_of(drones: List[PlacedDrone]) -> Dict[str, List[PlacedDrone]]:
    """The drones by group, in placement order."""
    groups: Dict[str, List[PlacedDrone]] = {}
    for drone in drones:
        groups.setdefault(drone.group, []).append(drone)
    return groups
