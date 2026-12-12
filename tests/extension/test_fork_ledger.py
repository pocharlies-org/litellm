import subprocess
from collections.abc import Mapping
from pathlib import Path
from typing import Final

import pytest
from pydantic import ValidationError
from staticduo_fork_ledger import (
    LEDGER_PATH,
    Ledger,
    LedgerEntry,
    ledger_drift,
    load_ledger,
    main,
    merge_conflicts,
    merge_preview,
    patched_upstream_files,
    remerge_evidence,
)

ROOT: Final = Path(__file__).resolve().parents[2]


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(("git", "-C", str(repo), *args), capture_output=True, text=True, check=True).stdout


def _commit(repo: Path, files: Mapping[str, str], message: str) -> None:
    for name, content in files.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(content)
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm", message)


@pytest.fixture
def forked_repo(tmp_path: Path) -> Path:
    _git(tmp_path, "init", "-q", "-b", "main")
    _commit(tmp_path, {"core.py": "a = 1\n", "hub.py": "x = 1\ny = 2\n", "gone.py": "z = 1\n"}, "upstream base")
    _git(tmp_path, "branch", "upstream")
    _commit(tmp_path, {"hub.py": "x = 10\ny = 2\n", "fork_only.py": "f = 1\n"}, "fork patch")
    (tmp_path / "gone.py").unlink()
    _commit(tmp_path, {}, "fork deletes an upstream file")
    _git(tmp_path, "checkout", "-q", "upstream")
    _commit(tmp_path, {"hub.py": "x = 2\ny = 2\n", "core.py": "a = 2\n"}, "upstream moves on")
    _git(tmp_path, "checkout", "-q", "main")
    return tmp_path


def _ledger(*entries: LedgerEntry) -> Ledger:
    return Ledger(schema_version=1, entries=entries)


def test_patched_files_are_upstream_files_the_fork_modified_or_deleted(forked_repo: Path):
    assert patched_upstream_files(forked_repo, "main", "upstream") == frozenset({"hub.py", "gone.py"})


def test_drift_reports_unledgered_patches_and_stale_entries():
    ledger: Final = _ledger(
        LedgerEntry(path="hub.py", capability="core_hubs", target="core"),
        LedgerEntry(path="old.py", capability="provider_fixes", target="upstream"),
    )

    drift: Final = ledger_drift(ledger, frozenset({"hub.py", "gone.py"}))

    assert drift.unledgered == ("gone.py",)
    assert drift.stale == ("old.py",)


def test_merge_preview_groups_real_conflicts_by_ledger(forked_repo: Path):
    ledger: Final = _ledger(
        LedgerEntry(path="gone.py", capability="cosmetic", target="hygiene"),
        LedgerEntry(path="hub.py", capability="core_hubs", target="seam", seam="routes"),
    )

    conflicts: Final = merge_conflicts(forked_repo, "main", "upstream")
    preview: Final = merge_preview(ledger, conflicts, "main", "upstream")

    assert conflicts == ("hub.py",)
    assert preview.conflicts == 1
    assert [(group.key, group.paths) for group in preview.by_capability] == [("core_hubs", ("hub.py",))]
    assert [(group.key, group.paths) for group in preview.by_target] == [("seam", ("hub.py",))]


def test_merge_preview_labels_conflicts_outside_the_ledger():
    preview: Final = merge_preview(_ledger(), ("new_upstream_clash.py",), "main", "upstream")

    assert [(group.key, group.paths) for group in preview.by_target] == [("unledgered", ("new_upstream_clash.py",))]


def test_check_command_fails_on_unledgered_patch(forked_repo: Path, capsys: pytest.CaptureFixture[str]):
    (forked_repo / LEDGER_PATH).parent.mkdir(parents=True)
    (forked_repo / LEDGER_PATH).write_text(
        _ledger(LedgerEntry(path="hub.py", capability="core_hubs", target="core")).model_dump_json()
    )

    assert main(("check", "--repo", str(forked_repo), "--ref", "main", "--upstream-ref", "upstream")) == 1
    assert '"gone.py"' in capsys.readouterr().out


@pytest.mark.parametrize(
    "entry",
    [
        {"path": "a.py", "capability": "core_hubs", "target": "seam"},
        {"path": "a.py", "capability": "core_hubs", "target": "core", "seam": "routes"},
        {"path": "a.py", "capability": "unknown", "target": "core"},
    ],
)
def test_entry_contract_rejects_inconsistent_classification(entry: Mapping[str, str]):
    with pytest.raises(ValidationError):
        LedgerEntry.model_validate(entry)


def test_ledger_rejects_unsorted_or_duplicate_paths():
    entry: Final = LedgerEntry(path="a.py", capability="core_hubs", target="core")
    with pytest.raises(ValidationError, match="sorted"):
        _ledger(entry, entry)
    with pytest.raises(ValidationError, match="sorted"):
        _ledger(LedgerEntry(path="b.py", capability="core_hubs", target="core"), entry)


def test_committed_ledger_is_valid():
    assert load_ledger(ROOT).entries


def _resolved_merge(repo: Path) -> tuple[str, str]:
    fork_tip: Final = _git(repo, "rev-parse", "main").strip()
    upstream_tip: Final = _git(repo, "rev-parse", "upstream").strip()
    merged: Final = subprocess.run(
        ("git", "-C", str(repo), "merge", "--no-edit", "upstream"), capture_output=True, text=True, check=False
    )
    assert merged.returncode == 1
    _commit(repo, {"hub.py": "x = 12\ny = 2\n"}, "merge upstream")
    return fork_tip, upstream_tip


def test_remerge_evidence_records_only_the_hand_resolved_conflict(forked_repo: Path):
    fork_tip, upstream_tip = _resolved_merge(forked_repo)

    evidence, diff = remerge_evidence(forked_repo, "main")

    assert evidence.merge == _git(forked_repo, "rev-parse", "main").strip()
    assert evidence.parents == (fork_tip, upstream_tip)
    assert evidence.files == ("hub.py",)
    assert evidence.hunks == 1
    assert "+x = 12" in diff


def test_remerge_command_writes_the_diff_and_rejects_a_plain_commit(
    forked_repo: Path, tmp_path_factory: pytest.TempPathFactory, capsys: pytest.CaptureFixture[str]
):
    _resolved_merge(forked_repo)
    out: Final = tmp_path_factory.mktemp("evidence") / "remerge.diff"

    assert main(["remerge", "--repo", str(forked_repo), "--ref", "main", "--diff-out", str(out)]) == 0
    assert '"files": [\n    "hub.py"\n  ]' in capsys.readouterr().out
    assert "+x = 12" in out.read_text()
    with pytest.raises(RuntimeError, match="not a merge commit"):
        remerge_evidence(forked_repo, "main^1")
