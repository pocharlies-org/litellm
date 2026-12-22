"""Run a delta-vs-base lint gate with upstream-owned diagnostics attributed per diagnostic.

Wraps ruff_strict_gate, type_discipline_gate, type_check_gate and test_quality_gate. Each gate's
own HEAD diagnostics, merge-base counts, caps and configuration are reused; the only change is
the ceiling, which becomes the merge-base count plus upstream's signed per-diagnostic delta
(see staticduo_gate_attribution). Any step that cannot be verified falls back to the plain
merge-base ceiling, so the gate is never looser than the upstream gate on fork-owned code.
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Final

from lint_base_counts import (
    NO_CAPS,
    Checker,
    Fetch,
    base_counts_cached,
    default_cache_dir,
    evaluate,
    fetch_ci_base_counts,
    git_in,
    resolve_base_point,
)
from staticduo_gate_attribution import (
    Attributed,
    Attribution,
    Counts,
    Git,
    Points,
    RawDiagnostic,
    Snapshot,
    SnapshotCache,
    Strict,
    anchored,
    byte_anchored,
    attribute,
    cached_snapshot,
    counts,
    file_lines,
    upstream_points,
)

REPO_ROOT: Final = Path(__file__).resolve().parents[2]


@dataclass(frozen=True, slots=True)
class GateAdapter:
    name: str
    checker: Callable[[], Checker]
    head: Callable[[], tuple[RawDiagnostic, ...]]
    tree: Callable[[Path], tuple[RawDiagnostic, ...]]
    base_counts: Callable[[str], Counts]
    caps: Counts = NO_CAPS
    preflight: Callable[[], None] = lambda: None
    byte_anchored: bool = False


def _relative(raw: str, root: Path) -> str | None:
    path: Final = Path(raw)
    absolute: Final = path if path.is_absolute() else root / path
    try:
        return absolute.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return None


def _copied(root: Path, sources: Sequence[Path]) -> None:
    for source in sources:
        target: Path = root / source.relative_to(REPO_ROOT)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(source, target)


def type_discipline() -> GateAdapter:
    import type_discipline_gate as gate

    def tree(root: Path) -> tuple[RawDiagnostic, ...]:
        _copied(root, (gate.CHECKER,))
        return tuple(
            RawDiagnostic(v.file, v.line, v.code) for v in gate._check(root, root / gate.CHECKER.relative_to(REPO_ROOT))
        )

    return GateAdapter(
        name="type-discipline",
        checker=gate.checker_identity,
        head=lambda: tuple(RawDiagnostic(v.file, v.line, v.code) for v in gate.head_violations()),
        tree=tree,
        base_counts=gate.base_counts,
        byte_anchored=True,
    )


def test_quality() -> GateAdapter:
    import test_quality_gate as gate

    def tree(root: Path) -> tuple[RawDiagnostic, ...]:
        _copied(root, (gate.CHECKER,))
        return tuple(
            RawDiagnostic(v.file, v.line, v.code) for v in gate._check(root, root / gate.CHECKER.relative_to(REPO_ROOT))
        )

    return GateAdapter(
        name="test-quality",
        checker=gate.checker_identity,
        head=lambda: tuple(RawDiagnostic(v.file, v.line, v.code) for v in gate.head_violations()),
        tree=tree,
        base_counts=gate.base_counts,
    )


def ruff_strict() -> GateAdapter:
    import ruff_strict_gate as gate

    def tree(root: Path) -> tuple[RawDiagnostic, ...]:
        _copied(root, (gate.BASE_CONFIG, gate.STRICT_CONFIG))
        items: Final = gate._ruff_json(root, root / gate.STRICT_CONFIG.relative_to(REPO_ROOT))
        return tuple(
            RawDiagnostic(path, int(item["location"]["row"]), str(item["code"]))
            for item in items
            if (path := _relative(str(item["filename"]), root)) is not None
        )

    return GateAdapter(
        name="ruff-strict",
        checker=gate.checker_identity,
        head=lambda: tuple(RawDiagnostic(v.file, v.line, v.code) for v in gate.head_violations()),
        tree=tree,
        base_counts=gate.base_counts,
    )


def basedpyright_diagnostics(payload: str, root: Path, uncoded: str) -> tuple[RawDiagnostic, ...]:
    data: Final = json.loads(payload or "{}")
    return tuple(
        RawDiagnostic(path, int(diag.get("range", {}).get("start", {}).get("line", 0)) + 1, diag.get("rule") or uncoded)
        for diag in data.get("generalDiagnostics", [])
        if diag.get("severity") == "error" and (path := _relative(diag.get("file", ""), root)) is not None
    )


def basedpyright() -> GateAdapter:
    import type_check_gate as gate

    def checker() -> Checker:
        # Snapshot fingerprints changed from line anchors to file-byte anchors.
        identity: Final = gate.checker_identity()
        return Checker(identity.name, (*identity.fingerprints, "attribution-bytes-v2"))

    def tree(root: Path) -> tuple[RawDiagnostic, ...]:
        _copied(root, (gate.PYRIGHT_CONFIG,))
        return basedpyright_diagnostics(gate.run_basedpyright(root), root, gate.UNCODED)

    return GateAdapter(
        name="basedpyright",
        checker=checker,
        head=lambda: basedpyright_diagnostics(gate.run_basedpyright(), REPO_ROOT, gate.UNCODED),
        tree=tree,
        base_counts=gate.base_counts,
        caps=gate.ANY_CAPS,
        preflight=gate.ensure_typecheck_env,
        byte_anchored=True,
    )


ADAPTERS: Final[Mapping[str, Callable[[], GateAdapter]]] = MappingProxyType(
    {
        "type-discipline": type_discipline,
        "test-quality": test_quality,
        "ruff-strict": ruff_strict,
        "basedpyright": basedpyright,
    }
)


@contextmanager
def detached_worktree(repo: Path, point: str) -> Iterator[Path]:
    parent: Final = Path(tempfile.mkdtemp(prefix="staticduo_attr_"))
    worktree: Final = parent / "wt"
    try:
        subprocess.run(
            ("git", "worktree", "add", "--detach", str(worktree), point),
            cwd=repo,
            capture_output=True,
            text=True,
            check=True,
        )
        yield worktree
    finally:
        subprocess.run(
            ("git", "worktree", "remove", "--force", str(worktree)), cwd=repo, capture_output=True, check=False
        )
        shutil.rmtree(parent, ignore_errors=True)


def tree_snapshot(repo: Path, adapter: GateAdapter) -> Callable[[str], Snapshot]:
    def compute(point: str) -> Snapshot:
        with detached_worktree(repo, point) as worktree:
            raw = adapter.tree(worktree)
            return byte_anchored(raw, worktree) if adapter.byte_anchored else anchored(raw, file_lines(worktree))

    return compute


def resolve_attribution(
    adapter: GateAdapter,
    git: Git,
    repo: Path,
    base_point: str,
    upstream_ref: str | None,
    head_snapshot: Snapshot,
    base: Counts,
    cache: SnapshotCache,
) -> Attribution:
    if not upstream_ref:
        return Strict("no upstream ref given")
    try:
        return _attributed(adapter, git, repo, base_point, upstream_ref, head_snapshot, base, cache)
    except (OSError, subprocess.CalledProcessError, SystemExit, ValueError, KeyError, TypeError) as exc:
        return Strict(f"could not measure diagnostics at the upstream and fork bases: {exc!r}")


def _attributed(
    adapter: GateAdapter,
    git: Git,
    repo: Path,
    base_point: str,
    upstream_ref: str,
    head_snapshot: Snapshot,
    base: Counts,
    cache: SnapshotCache,
) -> Attribution:
    points: Final = upstream_points(git, base_point, upstream_ref)
    if isinstance(points, Strict):
        return points
    compute: Final = tree_snapshot(repo, adapter)
    snapshots: Final = {
        point: cached_snapshot(cache, point, compute)
        for point in (base_point, points.upstream_at_base, points.upstream_at_head)
    }
    return attribute(
        base,
        counts(head_snapshot),
        snapshots[base_point],
        snapshots[points.upstream_at_base],
        head_snapshot,
        snapshots[points.upstream_at_head],
        points,
    )


def judged(adapter: GateAdapter, head_counts: Counts, base: Counts, attribution: Attribution) -> int:
    ceiling_base: Final = attribution.ceiling_base if isinstance(attribution, Attributed) else base
    match attribution:
        case Attributed(upstream_delta=delta, points=Points(upstream_at_base=old, upstream_at_head=new)):
            moved: Final = {rule: change for rule, change in delta.items() if change}
            sys.stdout.write(
                f"{adapter.name}: upstream delta {old[:12]}..{new[:12]} attributed per diagnostic {moved}\n"
            )
        case Strict(reason=reason):
            sys.stdout.write(
                f"{adapter.name}: upstream attribution unavailable ({reason}); strict merge-base ceiling\n"
            )
    breaches: Final = evaluate(head_counts, ceiling_base, adapter.caps)
    for breach in breaches:
        sys.stdout.write(
            f"  {breach.rule}: total {breach.total} over ceiling {breach.ceiling} "
            f"(fork-owned growth {breach.total - breach.ceiling})\n"
        )
    sys.stdout.write(f"{'FAIL' if breaches else 'OK'}: {adapter.name}\n")
    return 1 if breaches else 0


def run(
    adapter: GateAdapter,
    base_ref: str,
    upstream_ref: str | None,
    repo: Path = REPO_ROOT,
    fetch: Fetch = fetch_ci_base_counts,
) -> int:
    adapter.preflight()
    git: Final = git_in(repo)
    head_raw: Final = adapter.head()
    head_snapshot: Final = (
        byte_anchored(head_raw, repo) if adapter.byte_anchored else anchored(head_raw, file_lines(repo))
    )
    head_counts: Final = counts(head_snapshot)
    if not head_counts and adapter.name == "basedpyright":
        sys.stdout.write("FAIL: basedpyright produced no errors; refusing to certify a vacuous run\n")
        return 1
    base_point: Final = resolve_base_point(base_ref, git)
    checker: Final = adapter.checker()
    base: Final = base_counts_cached(
        checker, base_point, adapter.base_counts, cache_dir=default_cache_dir(git), fetch=fetch
    )
    if not base and adapter.name == "basedpyright":
        sys.stdout.write(f"FAIL: basedpyright produced no errors for the base tree at {base_point[:12]}\n")
        return 1
    cache: Final = SnapshotCache(default_cache_dir(git), checker.key)
    attribution: Final = resolve_attribution(adapter, git, repo, base_point, upstream_ref, head_snapshot, base, cache)
    return judged(adapter, head_counts, base, attribution)


def main(argv: Sequence[str]) -> int:
    parser: Final = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--gate", required=True, choices=tuple(ADAPTERS))
    parser.add_argument("--base", help="Comparison ref (default: origin's current default branch)")
    parser.add_argument("--upstream-ref", help="Fetched upstream ref; omitted or unverifiable means strict")
    args: Final = parser.parse_args(argv)
    from default_branch import resolve_base_ref
    from gate_slot_lock import held_slot

    base_ref: Final = resolve_base_ref(args.base, REPO_ROOT)
    with held_slot():
        return run(ADAPTERS[args.gate](), base_ref, args.upstream_ref)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
