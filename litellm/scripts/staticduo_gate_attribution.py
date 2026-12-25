"""Per-diagnostic attribution of lint-gate violations between fork-owned and upstream-owned code.

A diagnostic is fingerprinted by rule, path and the text of its line with one line of context on
each side. A tree's fork-owned diagnostics are those left after removing, as a multiset, the
fingerprints present in the upstream commit the tree is based on. The gate then passes a rule
only when HEAD's fork-owned count does not exceed the fork base's, which equals the usual
ceiling plus upstream's signed per-diagnostic delta. Whenever a step cannot be verified the
caller gets `Strict` and keeps the plain merge-base ceiling.
"""

from __future__ import annotations

import json
import hashlib
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from itertools import chain, repeat
from pathlib import Path
from types import MappingProxyType
from typing import Final, NamedTuple, TypeAlias

from pydantic import BaseModel, ConfigDict, TypeAdapter, ValidationError

Counts: TypeAlias = Mapping[str, int]
Git: TypeAlias = Callable[[Sequence[str]], str]
_FILE_BYTES_RULE: Final = "__staticduo_file_bytes__"


class RawDiagnostic(NamedTuple):
    path: str
    line: int
    rule: str


class Diagnostic(NamedTuple):
    rule: str
    path: str
    anchor: tuple[str, str, str]


Snapshot: TypeAlias = Mapping[Diagnostic, int]


class Points(NamedTuple):
    upstream_at_base: str
    upstream_at_head: str


class Attributed(NamedTuple):
    ceiling_base: Counts
    upstream_delta: Counts
    points: Points


class Strict(NamedTuple):
    reason: str


Attribution: TypeAlias = Attributed | Strict


def anchored(raw: Iterable[RawDiagnostic], read_lines: Callable[[str], Sequence[str]]) -> Snapshot:
    def text(lines: Sequence[str], index: int) -> str:
        return lines[index].strip() if 0 <= index < len(lines) else ""

    def anchor(diagnostic: RawDiagnostic) -> tuple[str, str, str]:
        lines: Final = read_lines(diagnostic.path)
        return (
            text(lines, diagnostic.line - 2),
            text(lines, diagnostic.line - 1),
            text(lines, diagnostic.line),
        )

    return MappingProxyType(Counter(Diagnostic(d.rule, d.path, anchor(d)) for d in raw))


def byte_anchored(raw: Iterable[RawDiagnostic], root: Path) -> Snapshot:
    """Anchor diagnostics to the bytes of their file, independent of line numbers.

    basedpyright can move a diagnostic when its import/type graph changes even though
    the source file is byte-identical.  A file digest lets attribution recognize that
    case while still keeping diagnostics in modified files fork-owned.
    """

    def digest(path: str) -> str:
        try:
            return hashlib.sha256((root / path).read_bytes()).hexdigest()
        except OSError:
            return ""

    diagnostics = [Diagnostic(d.rule, d.path, (digest(d.path), "", "")) for d in raw]
    for path in root.rglob("*.py"):
        relative = path.relative_to(root).as_posix()
        diagnostics.append(Diagnostic(_FILE_BYTES_RULE, relative, (digest(relative), "", "")))
    return MappingProxyType(Counter(diagnostics))


def file_lines(root: Path) -> Callable[[str], Sequence[str]]:
    def read(path: str) -> Sequence[str]:
        try:
            return tuple((root / path).read_text(errors="replace").splitlines())
        except OSError:
            return ()

    return read


def counts(snapshot: Snapshot) -> Counts:
    return MappingProxyType(
        dict(
            Counter(
                chain.from_iterable(
                    repeat(diagnostic.rule, count)
                    for diagnostic, count in snapshot.items()
                    if diagnostic.rule != _FILE_BYTES_RULE
                )
            )
        )
    )


def fork_owned(tree: Snapshot, upstream: Snapshot) -> Counts:
    # A byte-identical file can gain type diagnostics when an imported module
    # changes. Those diagnostics are upstream graph effects, so exclude the
    # whole file before applying multiset subtraction.
    unchanged_byte_files: Final = {
        diagnostic.path for diagnostic in upstream if diagnostic.rule == _FILE_BYTES_RULE
    }
    return counts(
        MappingProxyType(
            {
                diagnostic: count - upstream.get(diagnostic, 0)
                for diagnostic, count in tree.items()
                if diagnostic.rule != _FILE_BYTES_RULE and diagnostic.path not in unchanged_byte_files
                if count > upstream.get(diagnostic, 0)
            }
        )
    )


def attribute(
    base_counts: Counts,
    head_counts: Counts,
    fork_base: Snapshot,
    upstream_at_base: Snapshot,
    head: Snapshot,
    upstream_at_head: Snapshot,
    points: Points,
) -> Attribution:
    if dict(counts(fork_base)) != dict(base_counts):
        return Strict("fork-base diagnostics do not reproduce the gate's merge-base counts")
    if dict(counts(head)) != dict(head_counts):
        return Strict("HEAD diagnostics do not reproduce the gate's HEAD counts")
    owned_head: Final = fork_owned(head, upstream_at_head)
    owned_base: Final = fork_owned(fork_base, upstream_at_base)
    rules: Final = frozenset((*head_counts, *base_counts))
    delta: Final = MappingProxyType(
        {
            rule: (head_counts.get(rule, 0) - owned_head.get(rule, 0))
            - (base_counts.get(rule, 0) - owned_base.get(rule, 0))
            for rule in sorted(rules)
        }
    )
    ceiling_base: Final = MappingProxyType({rule: base_counts.get(rule, 0) + delta[rule] for rule in sorted(rules)})
    return Attributed(ceiling_base, delta, points)


def _merge_base(git: Git, left: str, right: str) -> str:
    return git(("merge-base", left, right)).strip()


def _is_ancestor(git: Git, ancestor: str, descendant: str) -> bool:
    return _merge_base(git, ancestor, descendant) == git(("rev-parse", ancestor)).strip()


def upstream_points(git: Git, fork_base: str, upstream_ref: str) -> Points | Strict:
    tip: Final = git(("rev-parse", "--verify", "--quiet", f"{upstream_ref}^{{commit}}")).strip()
    if not tip:
        return Strict(f"upstream ref {upstream_ref!r} does not resolve to a commit")
    at_base: Final = _merge_base(git, fork_base, tip)
    at_head_commit: Final = _merge_base(git, "HEAD", tip)
    merge_head: Final = git(("rev-parse", "--verify", "--quiet", "MERGE_HEAD")).strip()
    at_merge: Final = _merge_base(git, merge_head, tip) if merge_head else ""
    at_head: Final = at_merge if at_merge and _is_ancestor(git, at_head_commit, at_merge) else at_head_commit
    if not at_base or not at_head:
        return Strict(f"no merge-base between the fork and {upstream_ref!r}")
    if not _is_ancestor(git, at_base, at_head):
        return Strict("the upstream commit under HEAD does not descend from the one under the fork base")
    return Points(at_base, at_head)


class _CachedDiagnostic(BaseModel):
    model_config = ConfigDict(frozen=True)

    rule: str
    path: str
    anchor: tuple[str, str, str]
    count: int


_CACHE: Final = TypeAdapter(tuple[_CachedDiagnostic, ...])


def dump_snapshot(snapshot: Snapshot) -> str:
    return json.dumps(
        [
            {"rule": d.rule, "path": d.path, "anchor": list(d.anchor), "count": count}
            for d, count in sorted(snapshot.items())
        ]
    )


def load_snapshot(raw: str) -> Snapshot | None:
    try:
        entries: Final = _CACHE.validate_json(raw)
    except ValidationError:
        return None
    return MappingProxyType({Diagnostic(e.rule, e.path, e.anchor): e.count for e in entries})


@dataclass(frozen=True, slots=True)
class SnapshotCache:
    directory: Path
    checker_key: Callable[[str], str]

    def path(self, point: str) -> Path:
        return self.directory / f"staticduo-attribution-{self.checker_key(point)}.json"

    def get(self, point: str) -> Snapshot | None:
        try:
            return load_snapshot(self.path(point).read_text())
        except OSError:
            return None

    def put(self, point: str, snapshot: Snapshot) -> Snapshot:
        self.directory.mkdir(parents=True, exist_ok=True)
        scratch: Final = self.path(point).with_suffix(".tmp")
        scratch.write_text(dump_snapshot(snapshot))
        scratch.replace(self.path(point))
        return snapshot


def cached_snapshot(cache: SnapshotCache, point: str, compute: Callable[[str], Snapshot]) -> Snapshot:
    known: Final = cache.get(point)
    return known if known is not None else cache.put(point, compute(point))
