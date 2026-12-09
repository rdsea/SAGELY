"""Placement: the host of each drone's airframe and companion (S1 plan, section 9).

- Airframes: every drone, in group order, goes on the hosts with the role
  airframes, in file order, up to max_drones per host. The spares come after
  all the drones (J1): they take the room that is left, and need it as much.
- Companions: `with_airframe` puts the companion on its airframe's host, which
  then needs the role companions. `{labels: [...]}` uses the hosts with the
  role companions and all the labels, in file order, up to max_drones per
  host. with_airframe companions are placed first, because they cannot move.
- max_drones limits airframes and companions separately.
- Camera frames that cross the LAN must stay below 70 % of lan_mbit (S1 plan,
  section 7).
"""

from collections import Counter
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

from .checks import Finding
from .schema import InfraBody, SiteBody

DroneKey = Tuple[str, int]  # (group, index in the group)

# Raw RGB frames over gz-transport: 3 bytes per pixel. 640x480 at 10 Hz: 74 Mbit/s.
_BITS_PER_PIXEL = 24
CAMERA_WARN_SHARE = 0.7


def drone_order(infra: InfraBody) -> List[DroneKey]:
    """Every drone, in group order. Drone k of this list gets the number 101 + k."""
    return [
        (group, j) for group, spec in infra.drones.items() for j in range(spec.size)
    ]


def spare_order(infra: InfraBody) -> List[DroneKey]:
    """Every spare, in group order. They come after all the drones of
    drone_order, so spares never change a drone's number. A spare's index goes
    on after its group's drones."""
    return [
        (group, j)
        for group, spec in infra.drones.items()
        for j in range(spec.size, spec.size + spec.spares)
    ]


def _total(infra: InfraBody, group: str) -> int:
    spec = infra.drones[group]
    return spec.size + spec.spares


def _count(infra: InfraBody) -> str:
    """'4 drones', or '4 drones and 2 spares'."""
    drones = sum(spec.size for spec in infra.drones.values())
    spares = sum(spec.spares for spec in infra.drones.values())
    text = f"{drones} drones"
    if spares:
        text += f" and {spares} spare{'' if spares == 1 else 's'}"
    return text


@dataclass
class Placed:
    gazebo: Optional[str] = None
    ground: Optional[str] = None
    airframe: Dict[DroneKey, str] = field(default_factory=dict)
    companion: Dict[DroneKey, str] = field(default_factory=dict)


def place(
    infra: InfraBody, site: SiteBody, site_name: str
) -> Tuple[Placed, List[Finding]]:
    found: List[Finding] = []
    drones = drone_order(infra) + spare_order(infra)
    placed = Placed(
        gazebo=_holder(site, "gazebo"),
        ground=site.ground.host if site.ground else _holder(site, "ground"),
    )
    if placed.ground is None:
        found.append(
            _site("no host has the role ground; plan needs one for the GCS (D19)")
        )
    if drones and placed.gazebo is None:
        found.append(_site("no host has the role gazebo"))
    placed.airframe = _airframes(infra, site, site_name, drones, found)
    placed.companion = _companions(
        infra, site, site_name, drones, placed.airframe, found
    )
    if not found:
        found += _camera_traffic(infra, site, placed)
    return placed, found


def _holder(site: SiteBody, role: str) -> Optional[str]:
    return next((name for name, h in site.hosts.items() if role in h.roles), None)


def _site(message: str) -> Finding:
    return Finding(("hosts",), message, source="site")


def _airframes(
    infra: InfraBody,
    site: SiteBody,
    site_name: str,
    drones: List[DroneKey],
    found: List[Finding],
) -> Dict[DroneKey, str]:
    hosts = {
        name: host.max_drones or 0
        for name, host in site.hosts.items()
        if "airframes" in host.roles
    }
    if drones and not hosts:
        found.append(_site("no host has the role airframes"))
        return {}
    free = dict(hosts)
    placed = {}
    for key in drones:
        host = next((name for name in hosts if free[name] > 0), None)
        if host is not None:
            placed[key] = host
            free[host] -= 1
    missing = Counter(group for group, j in drones if (group, j) not in placed)
    for group, count in missing.items():
        found.append(
            Finding(
                ("drones", group),
                f"no room for {_part(count, _total(infra, group), 'airframe')}: the "
                f"infra has {_count(infra)}, and the hosts of site {site_name} with the "
                f"role airframes hold {sum(hosts.values())} ({_limits(hosts)})",
                source="infra",
            )
        )
    return placed


def _companions(
    infra: InfraBody,
    site: SiteBody,
    site_name: str,
    drones: List[DroneKey],
    airframe: Dict[DroneKey, str],
    found: List[Finding],
) -> Dict[DroneKey, str]:
    """Placed even when some airframes do not fit, so that every error shows."""
    placed: Dict[DroneKey, str] = {}
    used: Counter = Counter()
    for key in drones:
        if infra.drones[key[0]].companion == "with_airframe" and key in airframe:
            placed[key] = airframe[key]
            used[airframe[key]] += 1
    for group, spec in infra.drones.items():
        if spec.companion != "with_airframe":
            continue
        hosts = _unique(
            airframe[(group, j)]
            for j in range(spec.size + spec.spares)
            if (group, j) in airframe
        )
        lacking = [h for h in hosts if "companions" not in site.hosts[h].roles]
        if lacking:
            found.append(
                Finding(
                    ("drones", group, "companion"),
                    f"with_airframe runs the drones' containers on {', '.join(lacking)}, "
                    f"but on site {site_name} {_has(lacking)} no role companions",
                    source="infra",
                )
            )

    missing: Counter = Counter()
    for key in drones:
        companion = infra.drones[key[0]].companion
        if companion == "with_airframe":
            continue
        candidates = _with_labels(site, companion.labels)
        host = next(
            (h for h in candidates if used[h] < (site.hosts[h].max_drones or 0)),
            None,
        )
        if host is None:
            missing[key[0]] += 1
            continue
        placed[key] = host
        used[host] += 1
    for group, count in missing.items():
        labels = infra.drones[group].companion.labels
        candidates = _with_labels(site, labels)
        which = f"the role companions and the labels [{', '.join(labels)}]"
        if not candidates:
            message = f"no host of site {site_name} has {which}"
        else:
            limits = {h: site.hosts[h].max_drones or 0 for h in candidates}
            message = (
                f"no room for {_part(count, _total(infra, group), 'companion')}: "
                f"the hosts of site {site_name} with {which} hold "
                f"{sum(limits.values())} ({_limits(limits)})"
            )
            others = sum(1 for k, h in placed.items() if h in limits and k[0] != group)
            if others:
                message += f", and other groups use {others} of them"
        found.append(Finding(("drones", group, "companion"), message, source="infra"))
    return placed


def _camera_traffic(infra: InfraBody, site: SiteBody, placed: Placed) -> List[Finding]:
    """Frames go from Gazebo's host to each camera bridge on a companion host."""
    lan = site.network.lan_mbit
    if lan is None or placed.gazebo is None:
        return []
    mbit = 0.0
    cameras = 0
    for (group, _), host in placed.companion.items():
        camera = infra.drones[group].camera
        if camera is not None and host != placed.gazebo:
            mbit += (
                camera.width * camera.height * camera.rate_hz * _BITS_PER_PIXEL / 1e6
            )
            cameras += 1
    if mbit < CAMERA_WARN_SHARE * lan:
        return []
    return [
        Finding(
            ("network", "lan_mbit"),
            f"the frames of {cameras} cameras cross the LAN from {placed.gazebo}: "
            f"{mbit:.0f} Mbit/s, {100 * mbit / lan:.0f}% of lan_mbit; "
            f"keep it below {100 * CAMERA_WARN_SHARE:.0f}%",
            "error" if mbit > lan else "warning",
            source="site",
        )
    ]


def _with_labels(site: SiteBody, labels: List[str]) -> List[str]:
    return [
        name
        for name, host in site.hosts.items()
        if "companions" in host.roles and set(labels) <= set(host.labels)
    ]


def _unique(names) -> List[str]:
    out: List[str] = []
    for name in names:
        if name not in out:
            out.append(name)
    return out


def _part(count: int, size: int, word: str) -> str:
    """'its 2 airframes', or '1 of its 6 companions'."""
    plural = word if size == 1 else word + "s"
    if count == size:
        return f"its {size} {plural}" if size > 1 else f"its {word}"
    return f"{count} of its {size} {plural}"


def _limits(limits: Dict[str, int]) -> str:
    return ", ".join(f"{name}: {n}" for name, n in limits.items())


def _has(names: List[str]) -> str:
    return "it has" if len(names) == 1 else "they have"
