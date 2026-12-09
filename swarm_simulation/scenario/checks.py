"""Checks that a model alone cannot express (S1 plan, section 7).

check_infra, check_deployment and check_site look at one file. check_against_infra
looks at a deployment and its infra together; `plan` runs it (step W2).
"""

import difflib
from dataclasses import dataclass
from typing import Any, List

from .schema import MAX_DRONES, DeploymentBody, InfraBody, SiteBody
from .yamlio import DataPath

# The ground's own services: they run in no group and no cluster, but take
# params too (params.gcs, J4).
GROUND_SERVICES = ("gcs",)


@dataclass(frozen=True)
class Finding:
    """A problem at `path` in one input. `source` names the input when a check
    reads more than one ("infra", "deployment", "site"); empty: the file checked."""

    path: DataPath
    message: str
    severity: str = "error"
    source: str = ""


def suggest(word: Any, choices: List[str], what: str) -> str:
    """'; did you mean 'x'?', or the list of known choices when it is short."""
    if not isinstance(word, str) or not choices:
        return ""
    close = difflib.get_close_matches(word, choices, n=1, cutoff=0.6)
    if close:
        return f"; did you mean {close[0]!r}?"
    if len(choices) <= 10:
        return f"; known {what}: {', '.join(choices)}"
    return ""


def check_infra(infra: InfraBody) -> List[Finding]:
    found = []
    total = sum(group.size + group.spares for group in infra.drones.values())
    if total > MAX_DRONES:
        spares = sum(group.spares for group in infra.drones.values())
        found.append(
            Finding(
                ("drones",),
                f"{total} drones in all{' (with the spares)' if spares else ''}, "
                f"but the numbers 101 to 239 allow at most {MAX_DRONES}",
            )
        )
    return found


def check_deployment(deployment: DeploymentBody) -> List[Finding]:
    found = []
    for cluster, spec in deployment.clusters.items():
        for app, settings in spec.apps.items():
            if settings.send_to == cluster:
                found.append(
                    Finding(
                        ("clusters", cluster, "apps", app, "send_to"),
                        f"the app runs in {cluster} already; send_to names another cluster",
                    )
                )
    used = {s for group in deployment.drones.values() for s in group.services}
    used |= {app for spec in deployment.clusters.values() for app in spec.apps}
    used |= set(GROUND_SERVICES)  # generate checks their params
    for service in deployment.params:
        if service not in used:
            found.append(
                Finding(
                    ("params", service),
                    f"no group or cluster runs {service}",
                    "warning",
                )
            )
    return found


def check_site(site: SiteBody) -> List[Finding]:
    found = []
    for role in ("gazebo", "ground"):
        holders = [name for name, host in site.hosts.items() if role in host.roles]
        for name in holders[1:]:
            found.append(
                Finding(
                    ("hosts", name, "roles"),
                    f"only one host can have the role {role}, and {holders[0]} has it",
                )
            )
    if site.ground is not None:
        host = site.hosts.get(site.ground.host)
        if host is None:
            found.append(
                Finding(("ground", "host"), f"no host {site.ground.host!r} in hosts")
            )
        elif "ground" not in host.roles:
            found.append(
                Finding(
                    ("ground", "host"),
                    f"{site.ground.host} does not have the role ground",
                )
            )
    manager = site.network.manager
    if manager is not None and manager not in site.hosts:
        found.append(Finding(("network", "manager"), f"no host {manager!r} in hosts"))
    for name in ("sim_net", "swarm_net"):
        if getattr(site.network, name).driver == "overlay" and manager is None:
            found.append(
                Finding(
                    ("network", name, "driver"),
                    f"an overlay {name} needs network.manager: the host that "
                    "starts the Docker swarm (D13)",
                )
            )
    return found


def check_against_infra(
    deployment: DeploymentBody, infra: InfraBody, infra_name: str
) -> List[Finding]:
    """Every group and cluster that the deployment names exists in the infra
    (S1 plan, section 7). The findings point into the deployment."""
    found = []
    groups = list(infra.drones)
    clusters = list(infra.clusters)
    where = f"in infra {infra_name}"

    def no_group(path: DataPath, name: str) -> None:
        hint = suggest(name, groups, "groups")
        found.append(
            Finding(path, f"no group {name!r} {where}{hint}", source="deployment")
        )

    def no_cluster(path: DataPath, name: str) -> None:
        hint = suggest(name, clusters, "clusters")
        found.append(
            Finding(path, f"no cluster {name!r} {where}{hint}", source="deployment")
        )

    for group, spec in deployment.drones.items():
        if group not in infra.drones:
            no_group(("drones", group), group)
        if spec.send_to is not None and spec.send_to not in infra.clusters:
            no_cluster(("drones", group, "send_to"), spec.send_to)
        for i, caller in enumerate(spec.callers):
            if caller != "same" and caller not in infra.drones:
                no_group(("drones", group, "callers", i), caller)
    for cluster, spec in deployment.clusters.items():
        if cluster not in infra.clusters:
            no_cluster(("clusters", cluster), cluster)
        for app, settings in spec.apps.items():
            send_to = settings.send_to
            if send_to is not None and send_to not in infra.clusters:
                no_cluster(("clusters", cluster, "apps", app, "send_to"), send_to)
    return found
