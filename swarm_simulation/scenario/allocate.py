"""Allocation: drone numbers, addresses, ports and spawn poses (S1 plan, section 9).

Drone k (from 0, in group order over all groups) gets the number n = 101 + k:
name drone_<n>, sysid n, PX4 instance n - 1 (Plan A D1). The addresses follow
design sketch 4.2 inside the site's networks, here with the default subnets:

    sim_net     10.42.0.n      PX4 (the airframe)
                10.42.255.1    gazebo
    swarm_net   10.43.0.n      Envoy: the drone's radio address
                10.43.1.n      today's drone container, until D8 (ground services plan, 6)
                10.43.255.1    the ground (D19)
    pod net     10.44.n.0/24   the site's pod_nets pattern with N = n
    link net    10.45.n.0/24   the site's link_nets pattern with N = n

MAVLink of drone n reaches the ground on UDP port 15000 + n.

The spares (J1) get the numbers after all the drones, so spares never change a
drone's number, address or port. A spare's index in its group goes on after
the group's drones, and so does its spawn pose.

Spawn: drone j of a group starts at origin + j * step. A group without `spawn`
uses the old generator's layout (generate_configs.py, replaced in W3), counted
by drone number: drone n
starts at (268.08, -128.22, 3.86) + (n - 101) * (2, 2), with yaw -0.7.
"""

import ipaddress
import math
from dataclasses import dataclass
from typing import Dict, List, Set, Tuple

from .checks import Finding
from .place import drone_order, spare_order
from .schema import FIRST_NUMBER, InfraBody, Network, Spawn

MAVLINK_BASE_PORT = 15000
DEFAULT_SPAWN = Spawn(origin=(268.08, -128.22, 3.86), yaw=-0.7, step=(2.0, 2.0))
MIN_SPACING_M = 1.0
_SECOND_BLOCK = 256  # x.y.1.n
_SERVICE = 255 * 256 + 1  # x.y.255.1

Pose = Tuple[float, float, float, float, float, float]  # x, y, z, roll, pitch, yaw


@dataclass(frozen=True)
class Allocated:
    group: str
    index: int  # in the group, like TOSCA's $node_index
    number: int  # n: the sysid
    pose: Pose
    addresses: Dict[str, str]  # sim_net, swarm_net, swarm_net_drone, pod_net, link_net
    spare: bool = False  # joins later, once the GCS accepts it (J1)

    @property
    def name(self) -> str:
        return f"drone_{self.number}"

    @property
    def px4_instance(self) -> int:
        return self.number - 1

    @property
    def mavlink_port(self) -> int:
        return MAVLINK_BASE_PORT + self.number


def allocate(
    infra: InfraBody, network: Network
) -> Tuple[List[Allocated], Dict[str, str], List[Finding]]:
    """The drones, then the spares, the addresses of gazebo and the ground, and
    any problems."""
    sim = network.sim_net.subnet
    swarm = network.swarm_net.subnet
    found: List[Finding] = []
    drones = []
    regular = drone_order(infra)
    for k, (group, j) in enumerate(regular + spare_order(infra)):
        n = FIRST_NUMBER + k
        drones.append(
            Allocated(
                group=group,
                index=j,
                number=n,
                pose=_pose(infra.drones[group].spawn, j, k),
                addresses={
                    "sim_net": str(sim.network_address + n),
                    "swarm_net": str(swarm.network_address + n),
                    "swarm_net_drone": str(swarm.network_address + _SECOND_BLOCK + n),
                    "pod_net": network.pod_nets.pattern.replace("N", str(n)),
                    "link_net": network.link_nets.pattern.replace("N", str(n)),
                },
                spare=k >= len(regular),
            )
        )
    special = {
        "gazebo": str(sim.network_address + _SERVICE),
        "ground": str(swarm.network_address + _SERVICE),
    }
    found += _check_addresses(drones, special, network)
    found += _check_overlaps(drones, network)
    found += _check_spacing(drones, infra)
    return drones, special, found


def _pose(spawn, j: int, k: int) -> Pose:
    if spawn is None:
        spawn, i = DEFAULT_SPAWN, k
    else:
        i = j
    x = spawn.origin[0] + i * spawn.step[0]
    y = spawn.origin[1] + i * spawn.step[1]
    return (_round(x), _round(y), _round(spawn.origin[2]), 0.0, 0.0, _round(spawn.yaw))


def _round(value: float) -> float:
    return round(value, 6) + 0.0  # + 0.0 turns -0.0 into 0.0


def _check_addresses(
    drones: List[Allocated], special: Dict[str, str], network: Network
) -> List[Finding]:
    """Every address must be a host address of its subnet, and not its gateway."""
    found = []
    checks = (
        ("sim_net", network.sim_net.subnet, None, ["gazebo"], ["sim_net"]),
        (
            "swarm_net",
            network.swarm_net.subnet,
            network.swarm_net.gateway,
            ["ground"],
            ["swarm_net", "swarm_net_drone"],
        ),
    )
    label = {"gazebo": "gazebo's address", "ground": "the ground's address"}
    for net, subnet, gateway, services, keys in checks:
        wanted = [(label[name], special[name]) for name in services]
        wanted += [
            (f"{d.name}'s address", d.addresses[k]) for d in drones for k in keys
        ]
        for what, text in wanted:
            address = ipaddress.IPv4Address(text)
            if address == gateway:
                message = f"{what} {address} is the gateway of {net}"
            elif address not in subnet or address in (
                subnet.network_address,
                subnet.broadcast_address,
            ):
                message = (
                    f"{what} {address} is not a host address of {subnet}: "
                    "the address plan needs a /16 (design sketch 4.2)"
                )
            else:
                continue
            found.append(Finding(("network", net), message, source="site"))
            break
    return found


def _check_overlaps(drones: List[Allocated], network: Network) -> List[Finding]:
    """sim_net, swarm_net, the pod nets and the link nets must not overlap."""
    sim = network.sim_net.subnet
    swarm = network.swarm_net.subnet
    found = []
    if sim.overlaps(swarm):
        found.append(
            Finding(
                ("network", "swarm_net"),
                f"swarm_net {swarm} overlaps sim_net {sim}",
                source="site",
            )
        )
    nets = {
        key: [(d.name, ipaddress.IPv4Network(d.addresses[key])) for d in drones]
        for key in ("pod_net", "link_net")
    }
    path = {"pod_net": "pod_nets", "link_net": "link_nets"}
    for key, own in nets.items():
        for other_name, other in (("sim_net", sim), ("swarm_net", swarm)):
            hit = next(((d, net) for d, net in own if net.overlaps(other)), None)
            if hit:
                found.append(
                    Finding(
                        ("network", path[key]),
                        f"the {key.replace('_', ' ')} of {hit[0]}, {hit[1]}, "
                        f"overlaps {other_name} {other}",
                        source="site",
                    )
                )
    hit = next(
        (
            (a, pod, b, link)
            for a, pod in nets["pod_net"]
            for b, link in nets["link_net"]
            if pod.overlaps(link)
        ),
        None,
    )
    if hit:
        found.append(
            Finding(
                ("network", "link_nets"),
                f"the link net of {hit[2]}, {hit[3]}, overlaps the pod net of "
                f"{hit[0]}, {hit[1]}",
                source="site",
            )
        )
    return found


def _check_spacing(drones: List[Allocated], infra: InfraBody) -> List[Finding]:
    """Drones that start too close collide at once. One finding per pair of groups."""
    found = []
    seen: Set[Tuple[str, str]] = set()
    for b, later in enumerate(drones):
        for first in drones[:b]:
            pair = (first.group, later.group)
            if pair in seen:
                continue
            distance = math.hypot(
                later.pose[0] - first.pose[0], later.pose[1] - first.pose[1]
            )
            if distance >= MIN_SPACING_M:
                continue
            seen.add(pair)
            where = ("drones", later.group)
            if infra.drones[later.group].spawn is not None:
                where += ("spawn",)
            other = first.name
            if first.group != later.group:
                other += f" (group {first.group})"
            found.append(
                Finding(
                    where,
                    f"{later.name} starts {distance:.2f} m from {other}; "
                    f"keep drones at least {MIN_SPACING_M:g} m apart",
                    source="infra",
                )
            )
    return found
