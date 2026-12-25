import subprocess
from collections import Counter
from collections.abc import Mapping
from itertools import chain
from pathlib import Path
from types import MappingProxyType
from typing import Final

import pytest
from lint_base_counts import Checker, git_in
from staticduo_attributed_gate import GateAdapter, basedpyright_diagnostics, run
from staticduo_gate_attribution import (
    Attributed,
    Diagnostic,
    Points,
    RawDiagnostic,
    Snapshot,
    Strict,
    anchored,
    attribute,
    byte_anchored,
    fork_owned,
    counts,
    dump_snapshot,
    load_snapshot,
    upstream_points,
)

POINTS: Final = Points("u0", "u1")


def _snap(*lines: str, path: str = "a.py", rule: str = "R1") -> Snapshot:
    return MappingProxyType(Counter(Diagnostic(rule, path, ("", line, "")) for line in lines))


def _judge(fork_base: Snapshot, upstream_base: Snapshot, head: Snapshot, upstream_head: Snapshot) -> Attributed:
    result: Final = attribute(counts(fork_base), counts(head), fork_base, upstream_base, head, upstream_head, POINTS)
    assert isinstance(result, Attributed)
    return result


def _passes(result: Attributed, head: Snapshot) -> bool:
    return all(total <= result.ceiling_base.get(rule, 0) for rule, total in counts(head).items())


def test_upstream_added_violations_raise_the_ceiling_by_exactly_their_count():
    fork_base: Final = _snap("old")
    upstream_head: Final = _snap("old", "new1", "new2")
    head: Final = _snap("old", "new1", "new2")

    result: Final = _judge(fork_base, _snap("old"), head, upstream_head)

    assert result.upstream_delta == {"R1": 2}
    assert _passes(result, head)


def test_upstream_fixes_cannot_hide_a_new_fork_violation():
    fork_base: Final = _snap("upstream_bad", "fork_bad")
    head: Final = _snap("fork_bad", "fork_new")

    result: Final = _judge(fork_base, _snap("upstream_bad"), head, _snap())

    assert result.upstream_delta == {"R1": -1}
    assert not _passes(result, head)


def test_upstream_fixes_alone_still_pass():
    head: Final = _snap("fork_bad")

    assert _passes(_judge(_snap("upstream_bad", "fork_bad"), _snap("upstream_bad"), head, _snap()), head)


def test_fork_only_growth_fails_without_upstream_movement():
    head: Final = _snap("same", "fork_new")

    result: Final = _judge(_snap("same"), _snap("same"), head, _snap("same"))

    assert result.upstream_delta == {"R1": 0}
    assert not _passes(result, head)


def test_fork_trading_one_violation_for_another_keeps_the_existing_net_policy():
    head: Final = _snap("fork_new")

    assert _passes(_judge(_snap("fork_old"), _snap(), head, _snap()), head)


def test_a_conflict_resolution_that_edits_an_upstream_line_makes_it_fork_owned():
    head: Final = _snap("upstream_line_edited_by_fork")

    result: Final = _judge(_snap(), _snap(), head, _snap("upstream_line"))

    assert result.upstream_delta == {"R1": 0}
    assert not _passes(result, head)


def test_a_fork_copy_of_an_upstream_line_is_counted_once_as_fork_owned():
    head: Final = _snap("dup", "dup")

    result: Final = _judge(_snap(), _snap(), head, _snap("dup"))

    assert result.upstream_delta == {"R1": 1}
    assert not _passes(result, head)


def test_restoring_upstream_bytes_is_not_blamed_on_the_fork():
    head: Final = _snap("x = 1")
    fork_base: Final = _snap()

    result: Final = _judge(fork_base, _snap("x = 1"), head, _snap("x = 1"))

    assert result.upstream_delta == {"R1": 1}
    assert _passes(result, head)


def test_rules_are_attributed_independently():
    head: Final = MappingProxyType({**_snap("up", rule="R1"), **_snap("mine", rule="R2")})

    result: Final = _judge(_snap(), _snap(), head, _snap("up", rule="R1"))

    assert result.ceiling_base == {"R1": 1, "R2": 0}


def test_counts_that_do_not_reproduce_the_gate_base_fall_back_to_strict():
    result: Final = attribute(
        MappingProxyType({"R1": 5}), counts(_snap("a")), _snap("a"), _snap(), _snap("a"), _snap(), POINTS
    )

    assert isinstance(result, Strict)
    assert "merge-base counts" in result.reason


def test_head_counts_mismatch_falls_back_to_strict():
    result: Final = attribute(
        counts(_snap("a")), MappingProxyType({"R1": 2}), _snap("a"), _snap(), _snap("a"), _snap(), POINTS
    )

    assert isinstance(result, Strict)


def test_anchor_uses_neighbouring_lines_so_identical_lines_in_other_contexts_differ():
    lines: Final = ("a", "bad", "b", "c", "bad", "d")

    snapshot: Final = anchored((RawDiagnostic("f.py", 2, "R1"), RawDiagnostic("f.py", 5, "R1")), lambda _path: lines)

    assert set(snapshot) == {Diagnostic("R1", "f.py", ("a", "bad", "b")), Diagnostic("R1", "f.py", ("c", "bad", "d"))}


def test_byte_anchor_matches_diagnostics_after_line_moves_in_an_identical_file(tmp_path: Path):
    source = "first\nsecond\nBAD\n"
    (tmp_path / "f.py").write_text(source)
    old = byte_anchored((RawDiagnostic("f.py", 3, "R1"),), tmp_path)
    (tmp_path / "f.py").write_text(source)
    moved = byte_anchored((RawDiagnostic("f.py", 1, "R1"),), tmp_path)

    assert old == moved


def test_byte_identical_file_diagnostics_are_not_fork_owned():
    root = Path("/tmp")
    (root / "f.py").write_text("x = 1\n")
    upstream = byte_anchored((RawDiagnostic("f.py", 3, "R1"),), root)
    tree = byte_anchored((RawDiagnostic("f.py", 3, "R1"), RawDiagnostic("f.py", 4, "R2")), root)

    assert fork_owned(tree, upstream) == {}


def test_snapshot_cache_round_trips_and_rejects_garbage():
    snapshot: Final = _snap("a", "a", "b")

    assert load_snapshot(dump_snapshot(snapshot)) == snapshot
    assert load_snapshot('{"not": "a list"}') is None


def test_basedpyright_payload_keeps_in_tree_errors_only(tmp_path: Path):
    payload: Final = (
        '{"generalDiagnostics": ['
        f'{{"file": "{tmp_path}/x.py", "severity": "error", "rule": "reportAny", "range": {{"start": {{"line": 0}}}}}},'
        f'{{"file": "{tmp_path}/x.py", "severity": "warning", "rule": "reportAny", "range": {{"start": {{"line": 1}}}}}},'
        f'{{"file": "{tmp_path}/y.py", "severity": "error", "range": {{"start": {{"line": 4}}}}}},'
        '{"file": "/elsewhere/z.py", "severity": "error", "rule": "reportAny", "range": {"start": {"line": 0}}}'
        "]}"
    )

    assert basedpyright_diagnostics(payload, tmp_path, "<uncoded>") == (
        RawDiagnostic("x.py", 1, "reportAny"),
        RawDiagnostic("y.py", 5, "<uncoded>"),
    )


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(("git", "-C", str(repo), *args), capture_output=True, text=True, check=True).stdout


def _commit(repo: Path, files: Mapping[str, str], message: str) -> str:
    for name, content in files.items():
        (repo / name).write_text(content)
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm", message)
    return _git(repo, "rev-parse", "HEAD").strip()


def _bad_lines_in(path: Path) -> tuple[RawDiagnostic, ...]:
    return tuple(
        RawDiagnostic(path.name, number, "R1")
        for number, line in enumerate(path.read_text().splitlines(), start=1)
        if "BAD" in line
    )


def _bad_lines(root: Path) -> tuple[RawDiagnostic, ...]:
    return tuple(chain.from_iterable(_bad_lines_in(path) for path in sorted(root.glob("*.py"))))


def _adapter(repo: Path, tree: object = None) -> GateAdapter:
    def measure(point: str) -> Mapping[str, int]:
        with_tree: Final = repo.parent / f"base-{point[:8]}"
        _git(repo, "worktree", "add", "--detach", "-q", str(with_tree), point)
        try:
            return MappingProxyType(dict(Counter(d.rule for d in _bad_lines(with_tree))))
        finally:
            _git(repo, "worktree", "remove", "--force", str(with_tree))

    return GateAdapter(
        name="fake",
        checker=lambda: Checker("fake", ("v1",)),
        head=lambda: _bad_lines(repo),
        tree=tree if callable(tree) else _bad_lines,
        base_counts=measure,
    )


@pytest.fixture
def nightly(tmp_path: Path) -> Path:
    repo: Final = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _commit(repo, {"core.py": "x = 1\nBAD old upstream\n", "fork.py": "f = 1\n"}, "upstream base")
    _git(repo, "branch", "upstream")
    _commit(repo, {"fork.py": "f = 2\n"}, "fork change")
    _git(repo, "checkout", "-q", "upstream")
    _commit(repo, {"core.py": "x = 1\nBAD old upstream\nBAD new upstream 1\nBAD new upstream 2\n"}, "upstream grows")
    _git(repo, "checkout", "-q", "main")
    _git(repo, "branch", "nightly")
    _git(repo, "checkout", "-q", "nightly")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "merge", "-q", "--no-edit", "upstream")
    return repo


def _no_fetch(_checker: Checker, _point: str) -> None:
    return None


def test_nightly_merge_of_upstream_violations_passes_with_attribution(nightly: Path):
    assert run(_adapter(nightly), "main", "upstream", repo=nightly, fetch=_no_fetch) == 0


def test_the_same_merge_fails_strictly_without_an_upstream_ref(nightly: Path):
    assert run(_adapter(nightly), "main", None, repo=nightly, fetch=_no_fetch) == 1


def test_unresolvable_upstream_ref_keeps_the_strict_ceiling(nightly: Path, capsys: pytest.CaptureFixture[str]):
    assert run(_adapter(nightly), "main", "missing/ref", repo=nightly, fetch=_no_fetch) == 1
    assert "does not resolve" in capsys.readouterr().out


def test_fork_violation_added_after_the_merge_still_fails(nightly: Path):
    _commit(nightly, {"fork.py": "f = 2\nBAD fork\n"}, "fork adds a violation")

    assert run(_adapter(nightly), "main", "upstream", repo=nightly, fetch=_no_fetch) == 1


def test_measurement_errors_keep_the_strict_ceiling(nightly: Path, capsys: pytest.CaptureFixture[str]):
    def broken(_root: Path) -> tuple[RawDiagnostic, ...]:
        raise SystemExit("checker crashed")

    assert run(_adapter(nightly, broken), "main", "upstream", repo=nightly, fetch=_no_fetch) == 1
    assert "checker crashed" in capsys.readouterr().out


def test_upstream_points_name_the_upstream_under_each_side(nightly: Path):
    assert upstream_points(git_in(nightly), "main", "upstream") == Points(
        _git(nightly, "rev-parse", "upstream~1").strip(), _git(nightly, "rev-parse", "upstream").strip()
    )


def test_upstream_points_refuse_when_head_sits_on_an_older_upstream(nightly: Path):
    _git(nightly, "checkout", "-q", "main")

    result: Final = upstream_points(git_in(nightly), "nightly", "upstream")

    assert isinstance(result, Strict)


def _ci_checkout(nightly: Path, tmp_path: Path, origin_args: tuple[str, ...], upstream_args: tuple[str, ...]) -> Path:
    _git(nightly, "config", "uploadpack.allowFilter", "true")
    clone: Final = tmp_path / "ci"
    subprocess.run(
        ("git", "clone", "-q", "--no-local", "--depth=1", "--branch", "nightly", f"file://{nightly}", str(clone)),
        capture_output=True,
        check=True,
    )
    _git(clone, "remote", "add", "upstream", f"file://{nightly}")
    _git(clone, "fetch", "-q", "--no-tags", *origin_args, "origin", "+refs/heads/main:refs/remotes/origin/main")
    _git(
        clone, "fetch", "-q", "--no-tags", *upstream_args, "upstream", "+refs/heads/upstream:refs/remotes/upstream/main"
    )
    return clone


def test_a_shallow_ci_checkout_cannot_prove_lineage_and_stays_strict(
    nightly: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    clone: Final = _ci_checkout(nightly, tmp_path, ("--depth=1",), ("--depth=1",))

    assert run(_adapter(clone), "origin/main", "upstream/main", repo=clone, fetch=_no_fetch) == 1
    assert "no merge-base" in capsys.readouterr().out


def test_a_blobless_ci_checkout_with_full_history_attributes_upstream_violations(nightly: Path, tmp_path: Path) -> None:
    clone: Final = _ci_checkout(nightly, tmp_path, ("--filter=blob:none", "--unshallow"), ("--filter=blob:none",))

    assert run(_adapter(clone), "origin/main", "upstream/main", repo=clone, fetch=_no_fetch) == 0
