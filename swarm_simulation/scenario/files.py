"""Load one experiment file: the YAML, the model of its kind, then its own checks.

Every problem is reported as `file:line: path: message` (S1 plan, sections 4 and 7).
"""

from dataclasses import dataclass, field
from pathlib import Path
from typing import (
    Annotated,
    Any,
    List,
    Optional,
    Tuple,
    Type,
    Union,
    get_args,
    get_origin,
)

from pydantic import BaseModel, ValidationError

from . import checks
from .checks import suggest as _suggest
from .schema import FILE_MODELS, LATER_KINDS, SiteLocal
from .yamlio import DataPath, Document, LoadError, Problem, format_path, load

REPO_ROOT = Path(__file__).resolve().parents[2]
EXPERIMENTS = REPO_ROOT / "experiments"
LOCAL_SUFFIXES = (".local.yml", ".local.yaml")
LOCAL_NOTE = "a local file holds only hosts.<host>.docker and hosts.<host>.nic"

# experiments/<folder>/ holds files of one kind
FOLDER_KINDS = {
    "infra": "Infra",
    "deployments": "ServiceDeployment",
    "sites": "Site",
    "scenarios": "Scenario",
}
_CHECKS = {
    "Infra": checks.check_infra,
    "ServiceDeployment": checks.check_deployment,
    "Site": checks.check_site,
}


@dataclass
class Checked:
    """The result of checking one file."""

    file: str
    kind: Optional[str] = None  # Infra, ServiceDeployment, Site, SiteLocal, Scenario
    model: Optional[BaseModel] = None
    doc: Optional[Document] = None
    problems: List[Problem] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return all(p.severity != "error" for p in self.problems)


def is_local_file(path: Union[str, Path]) -> bool:
    return Path(path).name.endswith(LOCAL_SUFFIXES)


def file_stem(path: Union[str, Path]) -> str:
    """'experiments/infra/edge-cloud.yml' -> 'edge-cloud'."""
    name = Path(path).name
    for suffix in LOCAL_SUFFIXES + (".yml", ".yaml"):
        if name.endswith(suffix):
            return name[: -len(suffix)]
    return name


def problem_at(
    doc: Document, path: DataPath, message: str, severity: str = "error"
) -> Problem:
    return Problem(message, doc.file, doc.line_of(path), format_path(path), severity)


def check_file(path: Union[str, Path]) -> Checked:
    """Check one infra, deployment, site or site-local file."""
    result = Checked(str(path))
    try:
        doc = load(path)
    except LoadError as e:
        result.problems.append(e.problem)
        return result
    result.doc = doc
    if not isinstance(doc.data, dict):
        result.problems.append(
            problem_at(doc, (), "the file must hold keys and values")
        )
        return result
    if is_local_file(path):
        _check_local(Path(path), doc, result)
        return result

    kind = doc.data.get("kind")
    known = list(FILE_MODELS) + list(LATER_KINDS)
    if "kind" not in doc.data:
        result.problems.append(
            problem_at(doc, (), f"missing key 'kind': {', '.join(known)}")
        )
        return result
    if kind not in known:
        result.problems.append(
            problem_at(
                doc, ("kind",), f"unknown kind {kind!r}{_suggest(kind, known, 'kinds')}"
            )
        )
        return result
    result.kind = kind
    folder_kind = _folder_kind(Path(path))
    if folder_kind is not None and folder_kind != kind:
        result.problems.append(
            problem_at(doc, ("kind",), f"a file in this folder must be a {folder_kind}")
        )
    if kind in LATER_KINDS:
        result.problems.append(
            problem_at(
                doc, ("kind",), f"not checked yet: {LATER_KINDS[kind]}", "warning"
            )
        )
        return result

    model = validate(doc, FILE_MODELS[kind], result.problems)
    if model is None:
        return result
    result.model = model
    stem = file_stem(path)
    if model.metadata.name != stem:
        result.problems.append(
            problem_at(
                doc,
                ("metadata", "name"),
                f"{model.metadata.name!r} must equal the file name, {stem!r}",
            )
        )
    for finding in _CHECKS[kind](model):
        result.problems.append(
            problem_at(doc, finding.path, finding.message, finding.severity)
        )
    return result


def _folder_kind(path: Path) -> Optional[str]:
    folder = path.resolve().parent
    if folder.parent != EXPERIMENTS.resolve():
        return None
    return FOLDER_KINDS.get(folder.name)


def _check_local(path: Path, doc: Document, result: Checked) -> None:
    result.kind = "SiteLocal"
    local = validate(doc, SiteLocal, result.problems, note=LOCAL_NOTE)
    if local is None:
        return
    result.model = local
    site_path = path.with_name(file_stem(path) + ".yml")
    try:
        site_hosts = load(site_path).data.get("hosts")
    except (LoadError, AttributeError):
        site_hosts = None
    if not isinstance(site_hosts, dict):
        result.problems.append(
            problem_at(
                doc,
                (),
                f"cannot read the hosts of {site_path.name}; not compared",
                "warning",
            )
        )
        return
    for host in local.hosts:
        if host not in site_hosts:
            hint = _suggest(host, list(site_hosts), "hosts")
            result.problems.append(
                problem_at(
                    doc, ("hosts", host), f"no host {host!r} in {site_path.name}{hint}"
                )
            )


def validate(
    doc: Document,
    model: Type[BaseModel],
    problems: List[Problem],
    note: Optional[str] = None,
) -> Optional[BaseModel]:
    """Validate the data of `doc` with `model`; add any errors to `problems`."""
    try:
        return model.model_validate(doc.data)
    except ValidationError as error:
        found = []
        for item in error.errors(include_url=False):
            path, rest = _split_loc(doc.data, item["loc"])
            message = _message(item, path, rest, model, note)
            problem = problem_at(doc, path, message)
            if problem not in found:
                found.append(problem)
        problems.extend(sorted(found, key=lambda p: p.line or 0))
        return None


def _is_tag(part: Any) -> bool:
    """pydantic's parts of an error location that are not keys of the file."""
    return part == "[key]" or (
        isinstance(part, str) and part.startswith("<") and part.endswith(">")
    )


def _split_loc(data: Any, loc: Tuple[Any, ...]) -> Tuple[DataPath, DataPath]:
    """Split pydantic's location into the part that is in the file and the rest."""
    path: List[Any] = []
    rest: List[Any] = []
    node = data
    for part in loc:
        if _is_tag(part):
            continue
        if not rest and isinstance(node, dict) and part in node:
            path.append(part)
            node = node[part]
        elif (
            not rest
            and isinstance(node, list)
            and type(part) is int
            and 0 <= part < len(node)
        ):
            path.append(part)
            node = node[part]
        else:
            rest.append(part)
    return tuple(path), tuple(rest)


def _message(
    item: Any,
    path: DataPath,
    rest: DataPath,
    model: Type[BaseModel],
    note: Optional[str],
) -> str:
    kind = item["type"]
    if kind == "extra_forbidden":
        message = "unknown key" + _suggest(path[-1], _keys_at(model, path[:-1]), "keys")
        return f"{message} ({note})" if note else message
    if kind == "missing":
        if rest and isinstance(rest[-1], str):
            return f"missing key {rest[-1]!r}"
        return "too few values"
    message = item["msg"]
    for prefix in ("Value error, ", "Assertion failed, "):
        if message.startswith(prefix):
            message = message[len(prefix) :]
    message = message.replace("Input should be", "must be")
    value = item.get("input")
    if kind not in ("value_error", "companion") and not rest and _is_scalar(value):
        message += f" (got {value!r})"
    return message


def _is_scalar(value: Any) -> bool:
    return value is None or isinstance(value, (str, int, float, bool))


def _unwrap(annotation: Any) -> List[Any]:
    """Annotated[X, ...] -> [X]; Union[X, Y] and Optional[X] -> [X, Y]."""
    origin = get_origin(annotation)
    if origin is Annotated:
        return _unwrap(get_args(annotation)[0])
    if origin is Union:
        return [t for arg in get_args(annotation) for t in _unwrap(arg)]
    return [annotation]


def _is_model(annotation: Any) -> bool:
    return isinstance(annotation, type) and issubclass(annotation, BaseModel)


def _keys_at(model: Type[BaseModel], path: DataPath) -> List[str]:
    """The keys that the models allow at `path`, for 'did you mean'."""
    types: List[Any] = [model]
    for part in path:
        found = []
        for annotation in (t for a in types for t in _unwrap(a)):
            origin = get_origin(annotation)
            if _is_model(annotation) and part in annotation.model_fields:
                found.append(annotation.model_fields[part].annotation)
            elif origin is dict:
                found.append(get_args(annotation)[1])
            elif origin is list:
                found.append(get_args(annotation)[0])
            elif (
                origin is tuple
                and type(part) is int
                and part < len(get_args(annotation))
            ):
                found.append(get_args(annotation)[part])
        types = found
    keys: List[str] = []
    for annotation in (t for a in types for t in _unwrap(a)):
        if _is_model(annotation):
            keys += [k for k in annotation.model_fields if k not in keys]
    return keys
