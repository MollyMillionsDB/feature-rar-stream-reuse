# Compressed RAR stream reuse

## Status and baseline

**Setup complete; Phase 1 pending owner approval.** No implementation, production deployment, or upstream submission.

| Component | Reference |
| --- | --- |
| Upstream | [mxmlnkn/ratarmount](https://github.com/mxmlnkn/ratarmount) |
| Project branch | `feature/rar-stream-reuse` |
| Pinned upstream baseline | [4f533c656b7bddcb49f42c78463f80d0e9bd6be7](https://github.com/mxmlnkn/ratarmount/commit/4f533c656b7bddcb49f42c78463f80d0e9bd6be7) (`core-v0.11.1`) |
| Versions at baseline | Ratarmount 1.3.0, ratarmountcore 0.11.1; reference rarfile 4.5, UnRAR 7.00 |
| Compatibility | Python >=3.9 (upstream policy); Linux initial validation target |

The pinned core tag is two commits ahead of the CLI release `v1.3.0` (ee9292870fef2f8c28bc6cc66ee7ae76b78438a2); the differences are confined to core's change log, recursive automount and version. This matches the pair of installed reference versions without tracking a moving branch. Keep `master` and upstream release configuration unmodified.

## Problem and intended behavior

FUSE callers may open, seek, read and close the same compressed RAR member repeatedly, including sequential HTTP range workloads. [FuseMount](../../ratarmount/FuseMount.py) holds one backend reader per logical handle; [RarMountSource](../../core/ratarmountcore/mountsource/formats/rar.py) opens a new rarfile stream per handle. [rarfile 4.5](https://github.com/markokr/rarfile/blob/v4.5/rarfile.py#L2437-L2535) implements compressed seeks via forward decode/discard or restart on backward seek. Reopening for successive increasing offsets therefore repeats the decoded prefix.

Prior isolated synthetic reproduction using rarfile 4.5's actual PipeReader seek logic: eight 8 MiB sequential ranges produced 288 MiB of decoder output and eight launches when reopening each time, versus 64 MiB and one launch when retaining the forward reader. Position-dependent synthetic bytes matched. This is mechanism evidence, not a RAR/FUSE performance benchmark. Relevant precedent: [rar2fs #169](https://github.com/hasse69/rar2fs/issues/169).

**Goal:** make the common sequential/near-sequential workload efficient while retaining correct file semantics, bounded memory, robust failures and existing behavior when disabled. No full extracted-file copy, extra daemon, archive modification, or new decompression algorithm in the first design. True compressed-RAR random access remains inherently dependent on previously decoded state.

**Candidate HLD (not implemented):** share a compressed member's forward decoder across logical readers; maintain independent positions, a bounded recent decoded history, archive/member identity, idle expiration and deterministic shutdown. Start with one active decoder and a configurable conservative memory budget (initial 64 MiB proposal). Reuse forward state, serve already-cached nearby backwards requests, restart on out-of-window backwards requests; report failures rather than silently fabricate content. Defer the exact interface, synchronization, invalidation and scope of supported member types to Phase 1; keep stored RARs and other backends unchanged. Failure of reuse to address the measured access pattern may justify a separately proposed bounded temporary cache, not an automatic fallback to full extraction.

## Phase gates

Each phase requires owner approval before beginning. The next phase is planned from accepted results, not automatically started. Implement/test locally or in an authorized isolated runner, not on production. Owner-assisted environment validation is a separate acceptance checkpoint when needed.

| Phase | Objective | Exit evidence |
| --- | --- | --- |
| 1 — prototype | Confirm source lifecycle, design and implement a minimal opt-in reusable reader, including independent handles, bounded history, error/cleanup and measurable replay. | Deterministic isolated tests proving returned bytes, fewer decoder launches and replay bytes, seek/reopen behavior, bounds, cancellation/failure; existing default behavior unchanged. Explicit limitations and next validation plan. |
| 2 — real RAR validation | Exercise actual rarfile/UnRAR with generated multipart RAR4/RAR5 fixtures, stored and solid where supported, and compare with reference extraction. | Hash/byte equality across reads, missing/corrupt volumes, repeated opens, large offsets, idle cleanup and stored/default regressions; real test evidence and configuration. |
| 3 — end-to-end readiness | Test range-serving pattern and FUSE integration in a disposable runner; measure throughput, amplification and resources. Produce a reproducible installation/test package. | Correct across complete transfers; sustained throughput near the uncompressed baseline (target 8–12 MB/s in reference deployment), bounded resources and reproducible test/report. Owner-assisted reference-device test separately required before deployment approval. |
| 4 — integration preparation | Design deployment/routing, startup ordering, rollback and upstreamable patch review based on measured results. | Documented safe deploy/rollback and known limitations; explicit owner approval required to deploy or submit upstream. |

Preliminary effort: Phase 1 3–5 h, Phase 2 2–4 h, Phase 3 1–3 h plus transfers, Phase 4 3–6 h; contingency for unexpected behavior. These are engineering estimates, not elapsed-time guarantees. Re-estimate at each gate.

## Phase 1 — proposed, pending GO

1. Trace the pinned source open/read/close, RAR member classification and option plumbing. Define cursor and cache ownership, exact memory/decoder bounds, timeout and cleanup policy, and honest unsupported cases.
2. Establish focused reproducible baseline tests with a deterministic instrumented decoder. Model repeated logical opens and ascending ranges, readahead, short/backward seeks, interleaved cursors and decoder errors. Capture launches and decoded/delivered bytes.
3. Implement a small opt-in core adapter and minimal necessary configuration wiring; keep baseline behavior unchanged when off. Verify byte correctness, boundaries, resource cleanup and reuse through tests. If the design is unsuitable, stop with evidence and propose a revised approach.
4. Commit reviewable code, tests and updated design/reference; report actual results and limits. Propose Phase 2 only after Phase 1 reaches its gate.

Existing test entry points: `core/tests/test_RarMountSource.py`, `core/tests/`, `tests/test_cli.py`, `.github/workflows/tests.yml`. Use a project-local virtual environment and pin tested dependencies; avoid installing into the system interpreter. The precise validated test commands and fixture-generation instructions will be recorded with each implemented component. Full FUSE/UnRAR and CI availability are not yet established; synthetic unit tests do not require a FUSE mount.

## Next action

Await owner approval for Phase 1. Do not modify the source code before approval. See [AGENTS.md](../../AGENTS.md) for phase, documentation and safety rules.
