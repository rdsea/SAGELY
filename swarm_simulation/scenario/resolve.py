"""Find and read the inputs of `plan`: an infra, a deployment, a site, and
infrastructure/input.yml (S1 plan, sections 6 and 9; ground services plan, section 2).

- A file is given by its path, or by its name in experiments/<folder>/.
- The site `local` is built in (template 3.3): this machine with every role and
  max_drones 4. A file experiments/sites/local.yml replaces it.
- A site's local file (`lab.local.yml`) is checked, but plan does not use it:
  it holds only private values (docker, nic), and the placement must not
  depend on them. The same holds for infrastructure/input.local.yml (the
  clusters' addresses); generate reads it for the gateways.
"""

import platform
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any, Dict, List, Literal, Optional
from urllib.parse import urlsplit

import yaml
from pydantic import AfterValidator, Field, model_validator

from .checks import suggest
from .files import (
    EXPERIMENTS,
    LOCAL_SUFFIXES,
    REPO_ROOT,
    check_file,
    file_stem,
    is_local_file,
    problem_at,
    validate,
)
from .schema import API_VERSION, Name, SiteFile, Strict
from .yamlio import Document, LoadError, Problem, load

CLUSTER_INPUT = REPO_ROOT / "infrastructure" / "input.yml"
SERVICES_DIR = (
    REPO_ROOT / "swarm_simulation" / "services"
)  # one folder per service (D18)
LOCAL_SITE = "local"
LOCAL_MAX_DRONES = 4
_PLAIN_NAME = re.compile(r"^[A-Za-z0-9_-]+$")
_LATER = {"Scenario": "; scenarios come with the experiment part"}


class UsageError(Exception):
    """plan was given a file that does not exist (exit code 2)."""


@dataclass
class Input:
    """One input of plan: a checked file, or the built-in site."""

    role: str  # infra, deployment, site, clusters
    name: str
    model: Any
    file: Optional[Path] = None  # None: built in
    doc: Optional[Document] = None


def show(path: Path) -> str:
    """A path relative to the repo when it is inside it, so outputs do not
    depend on where the repo is."""
    try:
        return path.resolve().relative_to(REPO_ROOT).as_posix()
    except ValueError:
        return str(path)


def find(arg: str, folder: str, what: str) -> Path:
    """`arg` is a path, or a name in experiments/<folder>/."""
    path = Path(arg)
    if path.is_file():
        return path
    if path.exists():
        raise UsageError(f"{arg}: not a file")
    if _PLAIN_NAME.match(arg):
        candidate = EXPERIMENTS / folder / f"{arg}.yml"
        if candidate.is_file():
            return _from_here(candidate)
        known = sorted(
            file_stem(p)
            for p in (EXPERIMENTS / folder).glob("*.yml")
            if not is_local_file(p)
        )
        hint = suggest(arg, known, "names")
        raise UsageError(f"no {what} {arg!r} in experiments/{folder}/{hint}")
    raise UsageError(f"{arg}: no such file")


def _from_here(path: Path) -> Path:
    """Relative to the current folder when below it, for shorter messages."""
    try:
        return path.relative_to(Path.cwd())
    except ValueError:
        return path


def find_site(arg: str) -> Optional[Path]:
    """The site file, or None for the built-in site `local`."""
    if arg == LOCAL_SITE and not (EXPERIMENTS / "sites" / "local.yml").is_file():
        return None
    return find(arg, "sites", "site")


def read(path: Path, role: str, kind: str, problems: List[Problem]) -> Optional[Input]:
    """Check one file; add its problems. None if it has errors or another kind."""
    result = check_file(path)
    if result.kind is not None and result.kind != kind:
        article = "an" if kind[0] in "AEIOU" else "a"
        shown = "a site's local file" if result.kind == "SiteLocal" else result.kind
        line = result.doc.line_of(("kind",)) if result.doc else None
        problems.append(
            Problem(
                f"plan needs {article} {kind} file here, not {shown}"
                + _LATER.get(result.kind, ""),
                str(path),
                line,
            )
        )
        return None
    problems.extend(result.problems)
    if not result.ok or result.model is None:
        return None
    return Input(role, result.model.metadata.name, result.model, path, result.doc)


def read_site(path: Optional[Path], problems: List[Problem]) -> Optional[Input]:
    """The site, and a check of its local file. None: the site has errors."""
    if path is None:
        return Input("site", LOCAL_SITE, builtin_local_site())
    site = read(path, "site", "Site", problems)
    for suffix in LOCAL_SUFFIXES:
        local = path.with_name(file_stem(path) + suffix)
        if local.is_file():
            problems.extend(check_file(local).problems)
    return site


def builtin_local_site() -> SiteFile:
    """--site local: this machine with every role (template 3.3). swarm_net is a
    normal bridge (testbed D20); the networks have the default address plan."""
    arch = {"x86_64": "amd64", "amd64": "amd64", "aarch64": "arm64", "arm64": "arm64"}
    return SiteFile.model_validate(
        {
            "apiVersion": API_VERSION,
            "kind": "Site",
            "metadata": {
                "name": LOCAL_SITE,
                "description": "built in: this machine with every role",
            },
            "hosts": {
                LOCAL_SITE: {
                    "docker": "unix:///var/run/docker.sock",
                    "arch": arch.get(platform.machine().lower(), "amd64"),
                    "roles": ["gazebo", "airframes", "companions", "ground"],
                    "max_drones": LOCAL_MAX_DRONES,
                }
            },
            "ground": {"host": LOCAL_SITE},
        }
    )


# ------------------------------------------------- infrastructure/input.yml
#
# The clusters of the infra files, and how the ground's uplink reaches each
# one's gateway (infrastructure/README.md): a k3s cluster by its kubeconfig, a
# machine with plain containers by its address. The lab's addresses go into
# input.local.yml (gitignored), which may hold nothing else.

# A Docker network that the ground may join; its own two are not.
NETWORK_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
GROUND_NETWORKS = ("swarm_net", "ground_net")
LOOPBACK = ("127.0.0.1", "localhost", "::1")
_HOST = re.compile(r"^[A-Za-z0-9]([A-Za-z0-9.-]{0,251}[A-Za-z0-9])?$")
LOCAL_NOTE_CLUSTERS = "input.local.yml holds only clusters.<cluster>.address"


def _host(value: str) -> str:
    if not _HOST.match(value):
        raise ValueError(
            f"{value!r} is not an address: write an IPv4 address or a host name, "
            "without http:// and without a port"
        )
    return value


def _network(value: str) -> str:
    if not NETWORK_NAME.match(value) or value in GROUND_NETWORKS:
        raise ValueError(f"{value!r} is not a Docker network for the ground to join")
    return value


Address = Annotated[str, AfterValidator(_host)]
NetworkName = Annotated[str, AfterValidator(_network)]


class ClusterEntry(Strict):
    """One cluster of infrastructure/input.yml: how it is built, and where the
    ground's uplink finds its gateway."""

    provider: Literal["cpouta", "lan", "kind", "docker"] = Field(
        description="cpouta: built by cPouta-to-k3s; lan: k3s built by "
        "infrastructure/edge; kind: kind on one machine; docker: containers on one "
        "machine, no cluster"
    )
    kubeconfig: Optional[str] = Field(
        None,
        min_length=1,
        description="the cluster's kubeconfig, from infrastructure/ (gitignored); "
        "not for provider docker",
    )
    address: Optional[Address] = Field(
        None,
        description="the gateway's address; by default the kubeconfig's server. "
        "Write the lab's addresses in input.local.yml",
    )
    port: int = Field(80, ge=1, le=65535, description="the gateway's plain-HTTP port")
    network: Optional[NetworkName] = Field(
        None,
        description="a Docker network that the ground joins to reach the gateway, "
        "e.g. minikube or kind",
    )

    @model_validator(mode="after")
    def _reach(self) -> "ClusterEntry":
        if self.provider == "docker" and self.kubeconfig is not None:
            raise ValueError(
                "provider docker is no cluster and has no kubeconfig; give its "
                "machine's address"
            )
        if self.provider != "docker" and self.kubeconfig is None:
            raise ValueError(
                f"provider {self.provider} needs kubeconfig: the path of the "
                "cluster's kubeconfig"
            )
        return self


class ClusterInputFile(Strict):
    clusters: Dict[Name, ClusterEntry] = Field(min_length=1)


class ClusterLocalEntry(Strict):
    address: Address


class ClusterLocalFile(Strict):
    """input.local.yml (gitignored): the lab's addresses, merged on top."""

    clusters: Dict[Name, ClusterLocalEntry] = Field(default_factory=dict)


def read_clusters(path: Path, problems: List[Problem]) -> Optional[Input]:
    """infrastructure/input.yml, or None when it is missing or has errors."""
    if not path.is_file():
        return None
    try:
        doc = load(path)
    except LoadError as e:
        problems.append(e.problem)
        return None
    model = validate(doc, ClusterInputFile, problems)
    if model is None:
        return None
    return Input("clusters", show(path), model, path, doc)


def local_path(path: Path) -> Path:
    """The local file of `path`, whether it exists or not: input.local.yml."""
    for suffix in LOCAL_SUFFIXES:
        local = path.with_name(file_stem(path) + suffix)
        if local.is_file():
            return local
    return path.with_name(file_stem(path) + LOCAL_SUFFIXES[0])


def read_cluster_local(clusters: Input, problems: List[Problem]) -> Dict[str, str]:
    """The addresses in the local file of infrastructure/input.yml, by cluster."""
    local = local_path(clusters.file)
    if not local.is_file():
        return {}
    try:
        doc = load(local)
    except LoadError as e:
        problems.append(e.problem)
        return {}
    model = validate(doc, ClusterLocalFile, problems, note=LOCAL_NOTE_CLUSTERS)
    if model is None:
        return {}
    known = list(clusters.model.clusters)
    addresses = {}
    for name, entry in model.clusters.items():
        if name not in known:
            problems.append(
                problem_at(
                    doc,
                    ("clusters", name),
                    f"no cluster {name!r} in {clusters.name}"
                    f"{suggest(name, known, 'clusters')}",
                )
            )
            continue
        addresses[name] = entry.address
    return addresses


class KubeconfigError(Exception):
    """A kubeconfig without a usable server. The message never quotes the file."""


def kubeconfig_server(path: Path) -> str:
    """The host of the API server of the kubeconfig's current context. Only this
    value is read out: a kubeconfig holds credentials, so no message quotes it."""
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError):
        raise KubeconfigError("cannot be read as a kubeconfig") from None
    if not isinstance(data, dict):
        raise KubeconfigError("is not a kubeconfig")

    def by_name(key: str, inner: str) -> Dict[str, Any]:
        entries = data.get(key)
        if not isinstance(entries, list):
            return {}
        return {
            e["name"]: e.get(inner)
            for e in entries
            if isinstance(e, dict) and isinstance(e.get("name"), str)
        }

    contexts = by_name("contexts", "context")
    clusters = by_name("clusters", "cluster")
    current = data.get("current-context")
    context = contexts.get(current) if isinstance(current, str) else None
    if isinstance(context, dict):
        name = context.get("cluster")
    elif len(clusters) == 1:
        name = next(iter(clusters))
    else:
        raise KubeconfigError("has no current context")
    cluster = clusters.get(name) if isinstance(name, str) else None
    server = cluster.get("server") if isinstance(cluster, dict) else None
    try:
        host = urlsplit(server).hostname if isinstance(server, str) else None
    except ValueError:
        host = None
    if not host:
        raise KubeconfigError("has no server address")
    return host
