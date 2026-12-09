"""Read YAML files strictly, and keep the line of every key.

S1 plan (doc/20261130-plan-scenario-input.md), section 4:
- a duplicate key is an error (PyYAML would keep the last value without a word);
- every key and list item keeps its line, so messages read `file:line: path: message`;
- a file holds one document. Anchors, aliases and merge keys (`<<`) work as in PyYAML.
"""

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple, Union

import yaml

Key = Union[str, int]
DataPath = Tuple[Any, ...]

_MAP_TAG = "tag:yaml.org,2002:map"
_SEQ_TAG = "tag:yaml.org,2002:seq"
_MERGE_TAG = "tag:yaml.org,2002:merge"
_MAX_VALUES = 100_000  # aliases can make a small file expand without end
_PLAIN_KEY = re.compile(r"^[A-Za-z0-9_-]+$")


@dataclass(frozen=True)
class Problem:
    """One error or warning: `error: file:line: path: message`."""

    message: str
    file: Optional[str] = None
    line: Optional[int] = None
    path: str = ""
    severity: str = "error"

    def __str__(self) -> str:
        where = ""
        if self.file:
            where = self.file + (f":{self.line}" if self.line else "") + ": "
        what = f"{self.path}: " if self.path else ""
        return f"{self.severity}: {where}{what}{self.message}"


class LoadError(Exception):
    """The file cannot be read as YAML; `problem` says where and why."""

    def __init__(self, problem: Problem):
        super().__init__(str(problem))
        self.problem = problem


@dataclass
class Document:
    """The data of one YAML file, with the line of each key and list item."""

    file: str
    data: Any = None
    lines: Dict[DataPath, int] = field(default_factory=dict)

    def line_of(self, path: DataPath) -> Optional[int]:
        """The line of `path`, or of the deepest part of it that is in the file."""
        for end in range(len(path), -1, -1):
            line = self.lines.get(tuple(path[:end]))
            if line is not None:
                return line
        return None


def format_path(path: DataPath) -> str:
    """('timeline', 2, 'link') -> 'timeline[2].link'."""
    out = ""
    for key in path:
        if isinstance(key, bool) or not isinstance(key, (str, int)):
            out += f"[{key!r}]"
        elif isinstance(key, int):
            out += f"[{key}]"
        elif _PLAIN_KEY.match(key):
            out += ("." if out else "") + key
        else:
            out += f"[{json.dumps(key)}]"
    return out


def load(file: Union[str, Path], text: Optional[str] = None) -> Document:
    """Read one YAML file. Raises LoadError with the file and line."""
    name = str(file)
    if text is None:
        try:
            text = Path(file).read_text(encoding="utf-8")
        except OSError as e:
            raise LoadError(Problem(f"cannot read the file: {e.strerror}", name))
    loader = yaml.SafeLoader(text)
    try:
        node = loader.get_single_node()
        if node is None:
            raise LoadError(Problem("the file holds no YAML document", name))
        doc = Document(name)
        builder = _Builder(loader, doc)
        doc.data = builder.build(node, (), doc.lines, set())
        return doc
    except yaml.MarkedYAMLError as e:
        mark = e.problem_mark or e.context_mark
        message = " ".join(part for part in (e.context, e.problem) if part)
        if "expected a single document" in message:
            message = "a file holds one YAML document, but this one has more ('---')"
        raise LoadError(Problem(message, name, mark.line + 1 if mark else None))
    except yaml.YAMLError as e:
        raise LoadError(Problem(str(e), name))
    finally:
        loader.dispose()


class _Builder:
    """Builds Python data from composed YAML nodes, recording lines."""

    def __init__(self, loader: yaml.SafeLoader, doc: Document):
        self.loader = loader
        self.doc = doc
        self.count = 0

    def fail(self, message: str, node: yaml.Node, path: DataPath = ()) -> None:
        raise LoadError(
            Problem(message, self.doc.file, node.start_mark.line + 1, format_path(path))
        )

    def build(
        self,
        node: yaml.Node,
        path: DataPath,
        lines: Dict[DataPath, int],
        active: Set[int],
    ) -> Any:
        self.count += 1
        if self.count > _MAX_VALUES:
            self.fail(
                f"the file expands to more than {_MAX_VALUES} values (aliases?)", node
            )
        if id(node) in active:
            self.fail("an alias refers to the node that contains it", node, path)
        lines.setdefault(path, node.start_mark.line + 1)
        if isinstance(node, yaml.ScalarNode):
            return self.loader.construct_object(node, deep=True)
        if node.tag not in (_MAP_TAG, _SEQ_TAG):
            self.fail(f"YAML tags such as {node.tag} are not supported", node, path)
        active = active | {id(node)}
        if isinstance(node, yaml.SequenceNode):
            return [
                self.build(child, path + (i,), lines, active)
                for i, child in enumerate(node.value)
            ]
        return self.build_mapping(node, path, lines, active)

    def build_mapping(
        self,
        node: yaml.MappingNode,
        path: DataPath,
        lines: Dict[DataPath, int],
        active: Set[int],
    ) -> Dict[Any, Any]:
        own: Dict[Any, Any] = {}
        merges: List[yaml.Node] = []
        for key_node, value_node in node.value:
            if key_node.tag == _MERGE_TAG:
                merges.append(value_node)
                continue
            if not isinstance(key_node, yaml.ScalarNode):
                self.fail(
                    "a key must be a single value, not a list or a mapping",
                    key_node,
                    path,
                )
            key = self.loader.construct_object(key_node, deep=True)
            key_path = path + (key,)
            if key in own:
                self.fail(
                    f"duplicate key (first at line {lines[key_path]})",
                    key_node,
                    key_path,
                )
            lines[key_path] = key_node.start_mark.line + 1
            own[key] = self.build(value_node, key_path, lines, active)

        # Merge keys, exactly as PyYAML's flatten_mapping: the sources of one `<<`
        # are taken in reverse order, so earlier sources win; own keys win over all.
        merged: Dict[Any, Any] = {}
        merged_lines: Dict[Any, Dict[DataPath, int]] = {}
        for value_node in merges:
            sources = (
                value_node.value
                if isinstance(value_node, yaml.SequenceNode)
                else [value_node]
            )
            for source in reversed(sources):
                if not isinstance(source, yaml.MappingNode):
                    self.fail(
                        "'<<' needs a mapping or a list of mappings", source, path
                    )
                if id(source) in active:
                    self.fail(
                        "an alias refers to the node that contains it", source, path
                    )
                source_lines: Dict[DataPath, int] = {}
                built = self.build_mapping(
                    source, path, source_lines, active | {id(source)}
                )
                for key, value in built.items():
                    merged[key] = value
                    merged_lines[key] = source_lines
        if not merged:
            return own
        for key, source_lines in merged_lines.items():
            if key not in own:
                for sub_path, line in source_lines.items():
                    if sub_path[len(path) : len(path) + 1] == (key,):
                        lines.setdefault(sub_path, line)
        merged.update(own)
        return merged
