# Fork ledger

`fork-ledger.json` lists every upstream file that the fork modifies or deletes, relative to the merge-base with upstream. Each entry names the capability it serves and where that patch should end up. The goal is to shrink the set of patched upstream files, because those patches are where nightly upstream merges conflict

## Commands

```sh
python litellm/scripts/staticduo_fork_ledger.py check --upstream-ref upstream/main
python litellm/scripts/staticduo_fork_ledger.py preview --upstream-ref upstream/main
python litellm/scripts/staticduo_fork_ledger.py summary
```

`check` exits 1 when an upstream file is patched without a ledger entry, or when an entry names a file that is no longer patched. Run it after fetching upstream, on the integration branch and again on the final candidate. A new entry needs a capability and a target chosen by whoever adds the patch

`preview` runs `git merge-tree --write-tree` in memory against the fetched upstream, without a worktree or checkout, and groups the files that would conflict by capability and target. Conflicts in files outside the ledger show up as `unledgered`. Use it before creating the nightly worktree to plan the night and to record the expected conflict count

## Targets

| Target | Meaning |
|---|---|
| `core` | the patch changes core semantics and stays in the fork |
| `seam` | the fork logic moves into the extension behind the named seam, leaving a small stable hook in core |
| `extension` | the fork logic moves into the extension through an existing public LiteLLM interface (callbacks, `CustomGuardrail`, `model_info`, cost map) |
| `upstream` | a general fix to propose upstream. Proposals are documented here and only opened upstream when explicitly requested |
| `hygiene` | the file should return to upstream bytes (CI, metadata, generated files, cosmetic edits) |

Seams: `routes` (lazily mounted fork routes), `route_acl` (route lists for fork endpoints), `mcp_events` (LazyMCP mount, cache invalidation and tool filtering), `exception_mapper` (provider errors to HTTP and SSE frames), `request_origin` (internal requests in admission and limiters), `credentials` (per-deployment OAuth profiles), `cost_catalog` (price catalog overlay on reload) and `retry_classifier` (Rust router retry decision)

The first classification comes from path rules over the 2026-12-11 delta and should be refined capability by capability as each one is migrated

## Merge discipline

The upstream merge commit only resolves conflicts by combining both sides. New fork logic goes in separate commits on the same branch, after the merge, so it shows up in history with its own message. Review each resolution with `git show --remerge-diff <merge>` and keep that output with the nightly evidence. `rerere` can be enabled with `rerere.autoUpdate=false`, so a reused resolution stays visible in the working tree and still goes through every gate. Measured over 39 nightly merges, only 6% of conflict hunks repeated, so its value is mostly for retries of the same night

## Pending decision: merge-aware lint baselines

The type-discipline, ruff-strict, basedpyright and test-quality gates compare whole-tree counts against the merge-base with fork main. An upstream merge that brings new violations in upstream code therefore fails them, and past nightlies fixed that by editing upstream files (`Final` annotations, suppressions, whitespace). 55 upstream files are marked `cosmetic` because they carry only that kind of edit. A merge-aware baseline would add upstream's own per-rule delta to the ceiling, so fork code stays gated exactly as today while upstream code is judged as upstream's CI judges it. Until that is approved the gates stay as they are and those files keep their edits; they are marked `hygiene` here
