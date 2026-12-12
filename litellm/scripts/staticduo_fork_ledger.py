"""Track the upstream files the StaticDuo fork patches, preview upstream merge conflicts and record merge resolutions."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Final, Literal, Self

from pydantic import BaseModel, ConfigDict, model_validator

LEDGER_PATH: Final = Path("litellm/extensions/staticduo-litellm/fork-ledger.json")

Capability = Literal[
    "anthropic",
    "auth_management",
    "build_ci",
    "chatgpt_codex",
    "core_hubs",
    "cosmetic",
    "cost_accounting",
    "generated",
    "guardrails",
    "hosted_vllm",
    "lazymcp",
    "provider_fixes",
    "realtime_live",
    "responses_sse",
    "router_rust",
    "schema",
]
Target = Literal["core", "extension", "hygiene", "seam", "upstream"]
Seam = Literal[
    "cost_catalog",
    "credentials",
    "exception_mapper",
    "mcp_events",
    "request_origin",
    "retry_classifier",
    "route_acl",
    "routes",
]


class LedgerEntry(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    path: str
    capability: Capability
    target: Target
    seam: Seam | None = None

    @model_validator(mode="after")
    def _seam_only_for_seam_target(self) -> Self:
        if (self.target == "seam") != (self.seam is not None):
            raise ValueError(f"{self.path}: seam must be set exactly when target is 'seam'")
        return self


class Ledger(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    schema_version: Literal[1]
    entries: tuple[LedgerEntry, ...]

    @model_validator(mode="after")
    def _sorted_unique_paths(self) -> Self:
        paths: Final = tuple(entry.path for entry in self.entries)
        if paths != tuple(sorted(frozenset(paths))):
            raise ValueError("ledger entries must be sorted by path without duplicates")
        return self

    def by_path(self) -> Mapping[str, LedgerEntry]:
        return {entry.path: entry for entry in self.entries}


class LedgerDrift(BaseModel):
    model_config = ConfigDict(frozen=True)

    unledgered: tuple[str, ...]
    stale: tuple[str, ...]


class ConflictGroup(BaseModel):
    model_config = ConfigDict(frozen=True)

    key: str
    paths: tuple[str, ...]


class MergePreview(BaseModel):
    model_config = ConfigDict(frozen=True)

    ref: str
    upstream_ref: str
    conflicts: int
    by_capability: tuple[ConflictGroup, ...]
    by_target: tuple[ConflictGroup, ...]


class RemergeEvidence(BaseModel):
    model_config = ConfigDict(frozen=True)

    merge: str
    parents: tuple[str, ...]
    files: tuple[str, ...]
    hunks: int


def git(repo: Path, *args: str, ok_codes: frozenset[int] = frozenset({0})) -> str:
    result: Final = subprocess.run(("git", "-C", str(repo), *args), capture_output=True, text=True, check=False)
    if result.returncode not in ok_codes:
        raise RuntimeError(f"git {' '.join(args)} failed: {result.stderr.strip()}")
    return result.stdout


def patched_upstream_files(repo: Path, ref: str, upstream_ref: str) -> frozenset[str]:
    base: Final = git(repo, "merge-base", ref, upstream_ref).strip()
    changed: Final = git(repo, "diff", "--name-only", "--no-renames", "--diff-filter=MD", base, ref)
    return frozenset(line for line in changed.splitlines() if line)


def ledger_drift(ledger: Ledger, patched: frozenset[str]) -> LedgerDrift:
    ledgered: Final = frozenset(entry.path for entry in ledger.entries)
    return LedgerDrift(unledgered=tuple(sorted(patched - ledgered)), stale=tuple(sorted(ledgered - patched)))


def merge_conflicts(repo: Path, ref: str, upstream_ref: str) -> tuple[str, ...]:
    output: Final = git(
        repo,
        "merge-tree",
        "--write-tree",
        "--name-only",
        "--no-messages",
        ref,
        upstream_ref,
        ok_codes=frozenset({0, 1}),
    )
    return tuple(sorted(frozenset(line for line in output.splitlines()[1:] if line)))


def remerge_evidence(repo: Path, ref: str) -> tuple[RemergeEvidence, str]:
    merge: Final = git(repo, "rev-parse", "--verify", f"{ref}^{{commit}}").strip()
    parents: Final = tuple(git(repo, "rev-list", "--parents", "-n", "1", merge).split()[1:])
    if len(parents) < 2:
        raise RuntimeError(f"{ref} is not a merge commit")
    diff: Final = git(repo, "show", "--remerge-diff", "--no-color", "--format=", merge)
    lines: Final = diff.splitlines()
    files: Final = tuple(
        sorted(frozenset(line.rsplit(" b/", 1)[1] for line in lines if line.startswith("diff --git a/")))
    )
    hunks: Final = sum(1 for line in lines if line.startswith("@@"))
    return RemergeEvidence(merge=merge, parents=parents, files=files, hunks=hunks), diff


def _grouped(pairs: Iterable[tuple[str, str]]) -> tuple[ConflictGroup, ...]:
    materialized: Final = tuple(pairs)
    keys: Final = sorted(frozenset(key for key, _ in materialized))
    return tuple(
        ConflictGroup(key=key, paths=tuple(sorted(path for k, path in materialized if k == key))) for key in keys
    )


def merge_preview(ledger: Ledger, conflicts: Sequence[str], ref: str, upstream_ref: str) -> MergePreview:
    entries: Final = ledger.by_path()
    unpatched: Final = "unledgered"
    return MergePreview(
        ref=ref,
        upstream_ref=upstream_ref,
        conflicts=len(conflicts),
        by_capability=_grouped(
            (entries[path].capability if path in entries else unpatched, path) for path in conflicts
        ),
        by_target=_grouped((entries[path].target if path in entries else unpatched, path) for path in conflicts),
    )


def summary(ledger: Ledger) -> Mapping[str, Mapping[str, int]]:
    return {
        "capability": dict(sorted(Counter(entry.capability for entry in ledger.entries).items())),
        "target": dict(sorted(Counter(entry.target for entry in ledger.entries).items())),
        "seam": dict(sorted(Counter(entry.seam for entry in ledger.entries if entry.seam).items())),
    }


def load_ledger(repo: Path) -> Ledger:
    return Ledger.model_validate_json((repo / LEDGER_PATH).read_text())


def _parser() -> argparse.ArgumentParser:
    parser: Final = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("check", "preview", "remerge", "summary"))
    parser.add_argument("--repo", type=Path, default=Path.cwd())
    parser.add_argument("--ref", default="HEAD")
    parser.add_argument("--upstream-ref", default="upstream/main")
    parser.add_argument("--diff-out", type=Path, help="remerge: also write the full remerge diff to this file")
    return parser


def main(argv: Sequence[str]) -> int:
    args: Final = _parser().parse_args(argv)
    match args.command:
        case "remerge":
            evidence, diff = remerge_evidence(args.repo, args.ref)
            if args.diff_out is not None:
                _ = args.diff_out.write_text(diff)
            sys.stdout.write(evidence.model_dump_json(indent=2) + "\n")
            return 0
        case "summary":
            sys.stdout.write(json.dumps(summary(load_ledger(args.repo)), indent=2) + "\n")
            return 0
        case "preview":
            conflicts: Final = merge_conflicts(args.repo, args.ref, args.upstream_ref)
            sys.stdout.write(
                merge_preview(load_ledger(args.repo), conflicts, args.ref, args.upstream_ref).model_dump_json(indent=2)
                + "\n"
            )
            return 0
        case _:
            drift: Final = ledger_drift(
                load_ledger(args.repo), patched_upstream_files(args.repo, args.ref, args.upstream_ref)
            )
            sys.stdout.write(drift.model_dump_json(indent=2) + "\n")
            return 1 if drift.unledgered or drift.stale else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
