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

## Seam status

`UPSTREAMING.md` (in Spanish) holds the upstream proposals behind these seams and the `upstream` entries, ordered by expected merge-conflict savings

`routes`: `_lazy_features.py` passes the upstream registry through `contribute_lazy_features`, which inserts, narrows or widens features by name. A missing anchor fails at import, so an upstream rename shows up in the first test run instead of silently dropping a fork route. Core diff: +12/-2

`route_acl`: the `openai_routes` group splices `*contributed_openai_routes()` right after `*MODEL_LIST_ROUTES` and the rest of the list is upstream bytes. Route checks only test membership, so access decisions are unchanged. The one visible difference is order: in the docs-filtered OpenAPI mode the live routes are listed after the model list routes instead of inside the realtime group. Core diff: +2 for the hook. The other 8 fork lines in `_types.py` belong to `request_origin` and to core MCP and spend log fields

`request_origin`: kept inline for now. Upstream's public marker for internal sub-calls, `internal_call_origin` in request metadata, also marks the spend log row as internal and changes its OTel attributes, so reusing it for the realtime observer would change accounting. The fork only needs the parallel request limiter to skip the observer's slot and per-minute count. Upstream proposal: let a request declare that it holds no limiter slot, which would replace `InternalRequestOrigin` and the `internal_realtime_observer` parameter

`exception_mapper`: kept inline for now. `CodexCapacityProxyException.as_stream` answers a streaming Responses request with a 200 SSE `response.failed` frame. That needs the hub's private keepalive SSE headers, and it has to bypass `create_response`, which turns an error first chunk into a JSON error. Moving it to the extension without changing the wire format needs a public helper that streams prebuilt error frames with the standard SSE headers, and that is the upstream proposal. The two `isinstance` branches would then become one registered mapper

`credentials`: no change needed now. `llms/chatgpt/authenticator.py` is already a facade over the extension, and upstream has not touched the file in the last month (0 commits since the merge-base and in the 30 days before 2026-12-11), so it costs nothing at merge time. The seam only becomes worth an upstream proposal (a per-deployment credential resolver instead of one `CHATGPT_TOKEN_DIR` per process) when upstream starts changing that file again

`cost_catalog`: 8 of the 9 overlay operations in `pricing/catalog-v1.json` correct upstream data: they drop `supports_pdf_input` from the four gpt-image-2.5 rows and point their `source` at the model pages instead of the generic pricing page, and upstream main 9dd5f047 still ships the old values. Those belong upstream as a `model_prices_and_context_window.json` fix. The remaining private row, `chatgpt/gpt-live-1-codex`, fits `litellm.register_model`, which upstream replays after every catalog reload. Once the data fix lands upstream, the overlay hooks in `get_model_cost_map.py` can go. Until then they stay, because `register_model` cannot remove a field and `GetModelCostMap.loaded_model_cost_map()` readers would not see registrations

`mcp_events`: each LazyMCP catalog invalidation in `mcp_server_manager.py` is now one call into `compatibility/mcp_events.py`, plus one shared import line. The two call sites keep different failure contracts, so the module exposes one notifier per site instead of a single function. `notify_lazymcp_toolset_changed` absorbs only `ImportError` and `RuntimeError` at debug and leaves any other error to the warning handler of `invalidate_toolset_cache`. `notify_lazymcp_oauth_changed` absorbs every `Exception` at warning, because the credential write has already succeeded. Diff of the file against the merge-base (`git diff --numstat`): +166/-91 before, +154/-91 after, so the seam went from +15 lines in two 6- and 9-line blocks to +3. The hook in `invalidate_toolset_cache` still sits on the line above upstream's `except Exception` (BLE001), as the old block did. It cannot move without changing which handler logs a failure, and the strict-ruff and type-discipline counts for the file are unchanged. `_remove_artifact_name_collisions` in `catalog.py` stays inline. It fixes upstream's artifact tool listing and has nothing to do with LazyMCP. Moving it would tie the extension to `artifact_tools` internals, and its call site in the hot listing function would stay anyway. Upstream proposal: drop listed tools whose names collide with the native artifact tools in the upstream listing path. `server.py` has no inline invalidation, only the LazyMCP mount and its `invalidate_lazymcp_cache` binding, so it is unchanged here

`mcp_events` (gateway, 2026-12-12): the LazyMCP gateway left `server.py`. `compatibility/lazymcp_gateway.py` now owns the LazyMCP MCP server, its stateless session manager, the `/lazymcp` request context (toolset scope and the toolset header guard) and the `tools/list` and `tools/call` handlers. Core keeps three lines: it builds `LazyMCPGateway(__name__)`, starts and stops it next to the upstream session managers, and mounts `lazymcp_gateway.handle_streamable_http` under `/lazymcp` and `/lazymcp/{mcp_server_name}`. The gateway reads core through the `GatewayCoreBindings` protocol, so an upstream rename fails the extension type check and the contract tests in `tests/extension/test_lazymcp_gateway.py` instead of a request. The unused `sse_session_manager`, the request-context helper and the toolset context vars went with it; the vars now live in `staticduo_litellm/lazy/context.py`. Diff of `server.py` against the merge-base: +562 fork lines before, +8/-0 after. The three LazyMCP tests moved from `test_mcp_server.py` to `test_mcp_server_staticduo.py`

## Merge discipline

The upstream merge commit only resolves conflicts by combining both sides. New fork logic goes in separate commits on the same branch, after the merge, so it shows up in history with its own message. Review each resolution with `git show --remerge-diff <merge>` and keep that output with the nightly evidence. `rerere` can be enabled with `rerere.autoUpdate=false`, so a reused resolution stays visible in the working tree and still goes through every gate. Measured over 39 nightly merges, only 6% of conflict hunks repeated, so its value is mostly for retries of the same night

## Upstream attribution in the lint gates

The ruff-strict, type-discipline, basedpyright and test-quality gates count the whole tree against the merge-base with fork main. On their own they blame the fork for every violation an upstream merge brings in, and past nightlies answered that by editing upstream code (`Final` annotations, suppressions, whitespace), which then conflicted on later merges

`litellm/scripts/staticduo_attributed_gate.py --gate <name> --upstream-ref upstream/main` runs the same gate with per-diagnostic attribution. It reuses the gate's own HEAD diagnostics, merge-base counts, caps and configuration, and measures the fork base and the upstream commits under each side with that same configuration in temporary worktrees. Each diagnostic is fingerprinted by rule, path and its line with one line of context on each side. The diagnostics that match, as a multiset, the upstream commit a tree is based on are upstream-owned, and the rest are fork-owned. A rule passes when HEAD's fork-owned count does not exceed the fork base's, which equals the merge-base ceiling plus upstream's signed per-diagnostic delta. So upstream additions raise the ceiling only by the diagnostics that actually reached HEAD unchanged, and upstream fixes lower it, giving the fork no extra headroom. A line the fork edits during a conflict becomes fork-owned, and so does an upstream diagnostic whose neighbouring line the fork changes. Seam hooks therefore go one line away from any upstream diagnostic: the first `route_acl` hook sat right under `openai_routes = [` and turned that upstream RUF012 into a fork-owned one

The gate falls back to the strict merge-base ceiling, and says why, when the upstream ref does not resolve, when the upstream commit under HEAD does not descend from the one under the fork base, when a measurement fails, or when the measured diagnostics do not reproduce the gate's own base or HEAD counts. Measured snapshots are cached under the git common dir next to the gates' count cache

`make lint` and `make check` use it when `UPSTREAM_REF` is set or `upstream/main` resolves, and run the original gates otherwise. Restoring cosmetically patched upstream files depends on it: the 48 files restored on 2026-12-11 would fail the strict ceiling (LIT010 45 to 124, BLE001 7 to 9) while their fork-owned diagnostic count is zero

The `lint` workflow runs the same wrapper for its four gates. A step before them adds `upstream` (BerriAI/litellm), fetches the PR head and the gate base with full history and then upstream `main`, all blobless, and prints the gate base, head and upstream SHAs it verified. Only when both fetches succeed does it pass `--upstream-ref`, so a shallow or failed fetch leaves every gate on the strict merge-base ceiling. GitHub Actions is disabled on the fork, so today the same gates run locally on Fedora against the exact candidate

## Hygiene rounds

The second round, also on 2026-12-11, returned 36 more files to upstream bytes and dropped them from the ledger. Their drift was `Final` on locals and module constants, `kwargs-ok` markers, removed shebangs, removed unused `TYPE_CHECKING` imports and package re-exports, lint-driven rewrites with the same behavior (comprehensions through `chain`, split conditions, extracted helpers, renamed locals and one renamed override parameter no caller passes by keyword), whitespace and CRLF line endings, and a docs sentence a rename had broken. Restored upstream lines add 207 type-discipline diagnostics (LIT010 198, LIT008 6, LIT014 3) and 4 ruff-strict diagnostics (SIM103, ANN003, PLR1714, PLR0916), all upstream-owned under the attributed gates

Files left patched on purpose: workflows, because `pyproject.toml` requires uv 0.11.26 and the fork CI runs them; `.gitignore`, which keeps `.staticeng` secrets out of Git; migration SQL, whose bytes are tied to applied checksums; and annotation edits that follow fork signature changes (the native Anthropic `validate_anthropic_messages_environment` headers, Azure `timeout | None`, MiniMax, Tencent and Topaz overrides) or fork names (`HostedVLLMCodexChatConfig`, `litellm_teammembership`, `mcp_client_ip`, image quality values)

Partial restores: `AGENTS.md` takes upstream's review-bot sentence back and keeps the fork deployment section. The Dockerfile sets `UV_PYTHON_DOWNLOADS=0` in `builder-deps` again, as upstream does. The fork lost it in the 2026-09-10 merge ea16be9031, whose resolution took the fork side of an ENV block where upstream 14f392bb9b had added it, and the 2026-12-01 merge 3f92bf881b put it back only for the FIPS builder. The standard build passes `--python /usr/bin/python3.13`, so the loss had no effect so far. `prometheus.py` takes upstream's `*args, **kwargs` metric factory back. Upstream already forwards `buckets` and `multiprocess_mode` through it, at the merge-base and on upstream main 9dd5f047, so the fork's typed `_MetricFactory` protocol only added a way to break on the next keyword upstream passes. The rest of that file stays: it narrows `NoOpMetric` and validates label maps and sample values

The third round, on 2026-12-11, covered upstream test modules, ranked by how often upstream changed them in the 60 days before the merge-base and since. Of the first 49, 15 returned to upstream bytes and left the ledger. Four only differed by formatting, unused imports, a reworded test-quality marker or a sentence a merge had duplicated. Eleven only had tests the fork added, and those 28 tests moved verbatim into sibling modules. The other 34 change what upstream tests expect, because fork behavior differs, and stay patched until their capability sits behind a seam

## Fork tests in upstream test directories

A test the fork adds to an upstream test module goes in a sibling module named `<module>_staticduo.py` in the same directory, for example `tests/unit/proxy/auth/test_route_checks_staticduo.py`. The sibling is a new file, so it never conflicts on merge and needs no ledger entry, and it inherits the same conftest chain and runs in the same CI shard as its upstream module. Where `test-unit.yml` lists a shard file by file, as in `tests/unit/responses`, the sibling needs its own line next to the upstream module, and `.github/scripts/assert_ci_coverage.py --shards` fails until it has one. It copies the private helpers and fixtures it needs instead of importing them from the upstream module, so an upstream rename cannot break it at import, and the copies carry annotations or documented suppressions so they add no lint diagnostics. Tests that pin fork behavior inside existing upstream tests stay in the upstream module and in the ledger
