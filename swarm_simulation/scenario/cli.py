"""swarmctl: check experiment files, place them, write their JSON Schema (S1 plan, section 11).

    ./swarmctl plan     <infra> [--deployment D] [--site S] [--out DIR]
                                    place an infra on a site; --out writes DIR/placement.yml
    ./swarmctl generate <placement.yml> [--out DIR] [--gateway CLUSTER=URL]... [--spire]
                                    write the compose projects that run it (ground plan, W3)
    ./swarmctl check    <file>...   check infra, deployment, site and site-local files
    ./swarmctl schema   [--check]   write experiments/schema/*.schema.json; --check: fail if stale

Exit codes: 0 without errors (warnings are fine), 1 when files have errors, 2 for wrong usage.
"""

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Dict, List, Optional, Type

from pydantic import BaseModel

from .files import EXPERIMENTS, Checked, check_file
from .generate import (
    DEFAULT_IMAGES,
    DRONE_IMAGE,
    generate,
    make_options,
    read_placement,
    write_generated,
)
from .plan import plan_files, write_placement
from .resolve import LOCAL_SITE, UsageError
from .schema import SCHEMA_FILES

SCHEMA_DIR = EXPERIMENTS / "schema"
JSON_SCHEMA_DIALECT = "https://json-schema.org/draft/2020-12/schema"


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="swarmctl",
        description="Check SAGELY experiment files (doc/20261130-plan-scenario-input.md).",
    )
    commands = parser.add_subparsers(dest="command", metavar="command")
    commands.required = True
    plan = commands.add_parser(
        "plan",
        help="place an infra on a site; --out writes placement.yml",
        description="Check an infra, a deployment and a site together; place the "
        "drones on the site's hosts and give them numbers, addresses and ports.",
    )
    plan.add_argument("infra", help="an infra file, or its name in experiments/infra/")
    plan.add_argument(
        "--deployment",
        "-d",
        metavar="D",
        help="a deployment file, or its name in experiments/deployments/",
    )
    plan.add_argument(
        "--site",
        "-s",
        metavar="S",
        default=LOCAL_SITE,
        help="a site file, or its name in experiments/sites/ (default: local, built in)",
    )
    plan.add_argument("--out", type=Path, metavar="DIR", help="write DIR/placement.yml")
    gen = commands.add_parser(
        "generate",
        help="write the compose projects that run a placement.yml",
        description="Read placement.yml (from plan --out). Write the ground project, "
        "one compose project per drone, networks.sh, and README.md with the commands.",
    )
    gen.add_argument("placement", type=Path, help="a placement.yml from plan --out")
    gen.add_argument(
        "--out",
        type=Path,
        metavar="DIR",
        help="write into DIR (default: the folder of placement.yml)",
    )
    gen.add_argument(
        "--image", default=DRONE_IMAGE, help=f"the drone image (default: {DRONE_IMAGE})"
    )
    gen.add_argument(
        "--images",
        type=Path,
        default=DEFAULT_IMAGES,
        metavar="DIR",
        help="the images that the clients upload (default: swarm_simulation/image)",
    )
    gen.add_argument(
        "--gateway",
        action="append",
        default=[],
        metavar="CLUSTER=URL",
        help="where the uplink forwards a cluster's port, e.g. edge=http://192.168.49.2: "
        "http for its plain-HTTP port, https for its TLS port (repeat for more). "
        "Without it, the gateways come from infrastructure/input.yml",
    )
    gen.add_argument(
        "--uplink-network",
        action="append",
        default=[],
        metavar="NAME",
        help="a Docker network that the ground joins to reach a gateway, "
        "e.g. minikube (repeat for more)",
    )
    gen.add_argument(
        "--spire",
        action="store_true",
        help="step J3: identity with SPIRE. A SPIRE server on the ground, an agent "
        "with each drone that runs the client, and mTLS from the drones' Envoy to "
        "the gcs's door (needs registry: ground)",
    )
    check = commands.add_parser("check", help="check infra, deployment and site files")
    check.add_argument("files", nargs="+", type=Path, metavar="file")
    schema = commands.add_parser(
        "schema", help="write experiments/schema/*.schema.json"
    )
    schema.add_argument(
        "--check", action="store_true", help="fail if the files are not current"
    )
    schema.add_argument("--dir", type=Path, default=SCHEMA_DIR, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)

    if args.command == "plan":
        return plan_command(args.infra, args.deployment, args.site, args.out)
    if args.command == "generate":
        return generate_command(
            args.placement,
            args.out,
            args.image,
            args.images,
            args.gateway,
            args.uplink_network,
            args.spire,
        )
    if args.command == "check":
        return check_files(args.files)
    return write_schemas(args.dir, args.check)


def plan_command(
    infra: str, deployment: Optional[str], site: str, out: Optional[Path]
) -> int:
    try:
        result = plan_files(infra, deployment, site)
    except UsageError as e:
        print(f"swarmctl plan: {e}", file=sys.stderr)
        return 2
    for line in result.summary:
        print(line)
    for problem in result.problems:
        print(problem)
    if not result.ok:
        errors = sum(1 for p in result.problems if p.severity == "error")
        print(_count(errors, "error") + ("; nothing written" if out else ""))
        return 1
    if out is not None:
        try:
            target = write_placement(result.placement, out)
        except OSError as e:
            print(f"swarmctl plan: cannot write {out}: {e.strerror}", file=sys.stderr)
            return 2
        print(f"wrote {_show(target)}")
    return 0


def generate_command(
    placement: Path,
    out: Optional[Path],
    image: str,
    images: Path,
    gateways: List[str],
    networks: List[str],
    spire: bool = False,
) -> int:
    try:
        options = make_options(
            gateways, networks, image=image, images=images, spire=spire
        )
        loaded, problems = read_placement(placement)
    except UsageError as e:
        print(f"swarmctl generate: {e}", file=sys.stderr)
        return 2
    if loaded is None:
        for problem in problems:
            print(problem)
        print("nothing written")
        return 1
    result = generate(loaded, options)
    for line in result.summary:
        print(line)
    for problem in result.problems:
        print(problem)
    if not result.ok:
        errors = sum(1 for p in result.problems if p.severity == "error")
        print(_count(errors, "error") + "; nothing written")
        return 1
    target = placement.parent if out is None else out
    try:
        leftovers = write_generated(result, target)
    except OSError as e:
        print(
            f"swarmctl generate: cannot write {target}: {e.strerror}", file=sys.stderr
        )
        return 2
    for problem in leftovers:
        print(problem)
    print(f"wrote {_show(target)}; its README.md has the commands")
    return 0


def check_files(files: List[Path]) -> int:
    missing = [f for f in files if not f.is_file()]
    for f in missing:
        reason = "not a file" if f.exists() else "no such file"
        print(f"swarmctl check: {f}: {reason}", file=sys.stderr)
    if missing:
        return 2
    with_errors = 0
    for f in files:
        result = check_file(f)
        for problem in result.problems:
            print(problem)
        if not result.ok:
            with_errors += 1
        elif result.model is None:
            print(f"skipped: {f} ({result.kind})")
        else:
            print(f"ok: {f} ({describe(result)})")
    if with_errors:
        print(f"{_count(with_errors, 'file')} of {len(files)} with errors")
        return 1
    return 0


def describe(result: Checked) -> str:
    model = result.model
    if result.kind == "Infra":
        drones = sum(group.size for group in model.drones.values())
        return (
            f"Infra {model.metadata.name}: {_count(drones, 'drone')} in "
            f"{_count(len(model.drones), 'group')}; clusters: {_names(model.clusters)}"
        )
    if result.kind == "ServiceDeployment":
        return (
            f"ServiceDeployment {model.metadata.name}: groups: {_names(model.drones)}; "
            f"clusters: {_names(model.clusters)}"
        )
    if result.kind == "Site":
        return f"Site {model.metadata.name}: hosts: {_names(model.hosts)}"
    if result.kind == "SiteLocal":
        return f"local values of hosts: {_names(model.hosts)}"
    return str(result.kind)


def schema_text(model: Type[BaseModel]) -> str:
    schema: Dict[str, object] = {"$schema": JSON_SCHEMA_DIALECT}
    schema.update(model.model_json_schema())
    return json.dumps(schema, indent=2, ensure_ascii=False) + "\n"


def write_schemas(directory: Path, check_only: bool) -> int:
    stale = []
    for name, model in SCHEMA_FILES.items():
        target = directory / f"{name}.schema.json"
        text = schema_text(model)
        if target.is_file() and target.read_text(encoding="utf-8") == text:
            continue
        stale.append(target)
        if not check_only:
            directory.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8")
            print(f"wrote {_show(target)}")
    if check_only:
        for target in stale:
            print(f"error: {_show(target)} is not current; run ./swarmctl schema")
        return 1 if stale else 0
    if not stale:
        print(f"{_show(directory)}: all schema files are current")
    return 0


def _names(mapping: Dict[str, object]) -> str:
    return ", ".join(mapping) or "none"


def _count(n: int, word: str) -> str:
    return f"{n} {word}" + ("" if n == 1 else "s")


def _show(path: Path) -> str:
    """The path relative to the current folder when it is below it, else absolute."""
    absolute = Path(os.path.abspath(path))
    try:
        return str(absolute.relative_to(Path.cwd()))
    except ValueError:
        return str(absolute)
