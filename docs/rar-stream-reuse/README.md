# Compressed RAR stream reuse

## Status and baseline

**Phase 1 prototype complete; Phase 2 pending owner approval.** Opt-in candidate validated in isolated tests only. No production deployment or upstream submission.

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

## Implemented prototype

Enable with `ratarmount --foreground --rar-stream-reuse [other options] ARCHIVE MOUNTPOINT` or core keyword `rarStreamReuse=True` through `open_mount_source`. Omit the option for the upstream reader. The flag is experimental; foreground is mandatory to prevent forking an initialized decoder or timer during recursive discovery. Programmatic callers must not fork a live pool. Stored members, encrypted archives, redirected/symlink entries and file-like archive inputs use the original backend. No new dependencies, daemon, decompression algorithm or extracted-file spool.

- [rar_stream.py](../../core/ratarmountcore/mountsource/formats/rar_stream.py): one process-wide retained decoder and rolling history (maximum **64 MiB**, lazily allocated; **1 MiB** decode chunks; **30 s** idle expiry). These are fixed prototype defaults, with a parameterized pool for tests; tune only after real measurements. The bound covers retained history and one eligible stream, not caller output buffers, kernel cache, decoder-native memory or readers on the original path.
- [rar.py](../../core/ratarmountcore/mountsource/formats/rar.py): opt-in applies to regular unencrypted `-m1..5` members of path-backed archives. Each source/member owns a unique pool key; each open returns a separate logical cursor, and the decoder starts lazily on the first read. Forward gaps are decoded in bounded chunks (not backend seek, so rarfile's EOF checksum stays enabled); nearby backwards reads use the ring; out-of-window seeks or switching members/sources close and replay. No read is padded with invented data.
- Archive inputs must be immutable for the mount lifetime. Snapshot every known regular volume's device/inode/size/mtime/ctime at source construction; recheck all on each eligible logical open and at most once per second during reads (also after long reads). A detected mutation/removal invalidates that source until remount; discard its retained state and fail with ESTALE. This is conservative (hardlink/metadata changes can require a remount), not a transactional snapshot or protection from NFS attribute-cache delays.
- A mutex serializes decoder use and eviction across independent readers. Close on EOF, member switch, read/launch error, cancellation reaching Python, source exit or idle expiry. History may persist after EOF/handle close until expiry. On failed decoder close, do not launch another until cleanup succeeds. Uses rarfile's existing blocking close/wait; cannot forcibly preempt a hung native read/close or guarantee shutdown after SIGKILL. A timer only expires *idle* state, not in-flight I/O.
- Logical seek follows normal file semantics (negative seeks rejected; beyond EOF allowed, reads return empty). Backwards seeks beyond the history remain expensive; alternating large members can cause replay. This design does not implement indexed RAR decompression. Actual NFS stat overhead, UnRAR subprocess behavior, multiple simultaneous transfer workloads and FUSE integration need verification. Upstream FUSE handle-table lifetime also merits Phase 3 inspection (`release` closes the handle but does not remove its entry).

**End-product acceptance:** byte equality against independent extraction, reliable complete transfers of compressed multipart RAR4/RAR5 without persistent extracted copies, throughput near the normal uncompressed reference (target 8–12 MB/s), bounded resource use without unacceptable impact on concurrent services, safe errors/rollback and no stored/default regression. Unit tests alone are insufficient; upstream submission optional and separately authorized.

## Phase gates

Each phase requires owner approval before beginning. The next phase is planned from accepted results, not automatically started. Implement/test locally or in an authorized isolated runner, not on production. Owner-assisted environment validation is a separate acceptance checkpoint when needed.

| Phase | Objective | Exit evidence |
| --- | --- | --- |
| 1 — prototype | Confirm source lifecycle, design and implement a minimal opt-in reusable reader, including independent handles, bounded history, error/cleanup and measurable replay. | Deterministic isolated tests proving returned bytes, fewer decoder launches and replay bytes, seek/reopen behavior, bounds, cancellation/failure; existing default behavior unchanged. Explicit limitations and next validation plan. |
| 2 — real RAR validation | Exercise actual rarfile/UnRAR with generated multipart RAR4/RAR5 fixtures, stored and solid where supported, and compare with reference extraction. | Hash/byte equality across reads, missing/corrupt volumes, repeated opens, large offsets, idle cleanup and stored/default regressions; real test evidence and configuration. |
| 3 — end-to-end readiness | Test range-serving pattern and FUSE integration in a disposable runner; measure throughput, amplification and resources. Produce a reproducible installation/test package. | Correct across complete transfers; sustained throughput near the uncompressed baseline (target 8–12 MB/s in reference deployment), bounded resources and reproducible test/report. Owner-assisted reference-device test separately required before deployment approval. |
| 4 — integration preparation | Design deployment/routing, startup ordering, rollback and upstreamable patch review based on measured results. | Documented safe deploy/rollback and known limitations; explicit owner approval required to deploy or submit upstream. |

Preliminary effort: Phase 1 3–5 h, Phase 2 2–4 h, Phase 3 1–3 h plus transfers, Phase 4 3–6 h; contingency for unexpected behavior. These are engineering estimates, not elapsed-time guarantees. Re-estimate at each gate.

## Phase 1 — verified evidence

Python 3.12.16 on Linux; rarfile 4.5 (original PipeReader with instrumented synthetic process), pytest 8.4.2, mfusepy 3.2.0, ruff 0.14.14, black 26.12.0, mypy 1.19.1. No real UnRAR executable or `/dev/fuse` in runner. Implementation is based on the pinned upstream revision.

| Synthetic workload | Default | Reuse |
| --- | ---: | ---: |
| 8 separate 8 MiB sequential range opens | 8 launches | 1 launch |
| Bytes decoded / delivered | 288 / 64 MiB (4.5×) | 64 / 64 MiB (1×) |
| Sample bytes | exact | exact |

Measured 87.5% fewer launches and 77.8% fewer decoder bytes; **not a transfer-speed benchmark**. Test cases cover ring wrap, reads larger than history, cached/backward/forward/random seeks, independent/interleaved and concurrent handles, archive/member switching, actual child-process reaping with synthetic stdout, idle timeout, source exit, cancellation, short reads, CRC mismatch, launch/close failure, changed/missing later volume, unsupported/default paths and CLI option plumbing/foreground guard. One actual upstream stored RAR fixture confirms direct reads and symlink; actual compressed fixture is only classified, not decoded. Recursive folder options propagate to the RAR source.

Reproduce from repository root (project-local venv; no install into system interpreter):

```sh
python3 -m venv .venv
.venv/bin/python -m pip install pytest==8.4.2 pytest-order==1.3.0 rarfile==4.5 mfusepy==3.2.0 \
  rapidgzip==0.15.2 indexed_gzip==1.10.3 indexed_zstd==1.7.2 python-xz==0.4.0 \
  ruff==0.14.14 black==26.12.0 mypy==1.19.1

RATARMOUNT_CHECK_OVERRIDES=1 PYTHONPATH=.:core .venv/bin/python -m pytest -q -s \
  core/tests/test_RarStreamReuse.py core/tests/test_RarMountSource.py tests/test_rar_stream_cli.py \
  core/tests/test_ZipMountSource.py core/tests/test_UnionMountSource.py \
  core/tests/test_SubvolumesMountSource.py core/tests/test_factory.py
```

**47 passed**, including related upstream regressions, with the optional TAR/BZIP2/etc. backends installed above. The initial wider run without those dependencies failed 10 unrelated tests; the dependency-complete rerun passed. Ruff, Black and mypy passed on the seven changed/new Python files using upstream settings (`tests/.ruff.toml`, `--line-length 120 --skip-string-normalization --target-version=py39`, `tests/.mypy.ini` with `MYPYPATH=core`). Full upstream CI, real compressed RAR and FUSE tests not established. Temporary environment is reproducible and removable.

## Phase 2 — proposed, pending GO

1. Obtain/verify suitable RAR creation and UnRAR binaries in an isolated runner; record versions and source/licensing. If unavailable, identify a reproducible authorized environment; do not use production storage.
2. Generate deterministic synthetic fixtures spanning RAR4/RAR5, compressed/stored, solid/non-solid, multipart/single-volume. Include members larger than history and a long-prefix/late-offset case. Establish independent reference bytes/hashes.
3. Exercise real `RarMountSource` reads with feature on/off, range reopen patterns, backward seeks and mixed members; instrument child launches, bytes, durations, process cleanup and memory. Validate missing/corrupt volumes, idle expiry, source mutation and default/stored behavior. Reconcile any defects within this backend scope.
4. Commit fixture-generation instructions, focused tests and measured findings. Pass only with reference equality and materially reduced actual repeated decode work, bounded retained state and no new regressions; otherwise report blockers and revised plan. FUSE/HTTP and reference-device throughput belong to Phase 3.

Re-estimate: 2–4 engineering hours plus fixture generation and tool acquisition contingency. No owner action expected unless an authorized isolated runner is required.

## Next action

Await owner approval for Phase 2. Phase 1 exit evidence is recorded above; no Phase 2 testing, deployment or upstream publication authorized. See [AGENTS.md](../../AGENTS.md).
