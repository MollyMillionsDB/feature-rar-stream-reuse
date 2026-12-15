# Compressed RAR stream reuse

## Status and baseline

**Phase 3 isolated end-to-end validation complete; Phase 4 preparation pending owner approval.** Actual reference-device throughput and service impact remain unverified. No production deployment or upstream submission.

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
- Logical seek follows normal file semantics (negative seeks rejected; beyond EOF allowed, reads return empty). Backwards seeks beyond the history remain expensive; alternating large members can cause replay. This design does not implement indexed RAR decompression. Actual NFS stat overhead and arbitrary concurrent multi-file transfer workloads need reference-environment verification. Phase 3 fixes the demonstrated upstream FUSE handle-table leak: release removes the entry before closing its associated reader or descriptor and rejects repeated release with ESTALE. This fix applies with or without the opt-in flag; unrelated mount behavior is preserved.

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

## Phase 2 — verified real RAR evidence

No prototype changes were needed. [Real archive tests](../../core/tests/test_RarStreamReuseReal.py) generate deterministic data in temporary directories; no vendor binaries, test archives or extracted payloads are committed. Linux, Python 3.12.16, rarfile 4.5; RAR 6.24 creates both RAR4 and RAR5, UnRAR 7.00 reads them. Vendor HTTPS downloads (local SHA-256, not independently signature-verified):

| Tool package | SHA-256 |
| --- | --- |
| [RAR 6.24](https://www.rarlab.com/rar/rarlinux-x64-624.tar.gz) | `88e22a8e84125c947637bbf28c746e338a0a63279d80f9f9d7373603875db1eb` |
| [UnRAR 7.00](https://www.rarlab.com/rar/rarlinux-x64-700.tar.gz) | `1dbbfaf1a9697826ee1c52cfdfa10667ff6713500d96926383a8771b3eeee222` |

RAR creation used the vendor's authorized evaluation version (40-day trial); UnRAR is freeware under its own licence. Obtain tools under their licences; do not redistribute binaries with the tests. Extract in a disposable tools directory, then run with the Phase 1 dependencies installed and absolute executable paths:

```sh
export RAR_STREAM_REAL_RAR=/absolute/path/to/rar-6.24/rar
export RAR_STREAM_REAL_UNRAR=/absolute/path/to/unrar-7.00/unrar
RATARMOUNT_CHECK_OVERRIDES=1 PYTHONPATH=.:core .venv/bin/python -m pytest -q -s \
  core/tests/test_RarStreamReuseReal.py core/tests/test_RarStreamReuse.py \
  core/tests/test_RarMountSource.py tests/test_rar_stream_cli.py \
  core/tests/test_ZipMountSource.py core/tests/test_UnionMountSource.py \
  core/tests/test_SubvolumesMountSource.py core/tests/test_factory.py
```

The real tests are opt-in: skipped when neither tool is configured, fail on incomplete/invalid tool configuration. Allow several GiB of temporary space for generated data and cleanup after testing.

**64 passed in 62.70 s (17 real tests + 47 focused regressions).** Ruff, Black and mypy passed on the new harness. Coverage: seven RAR4/RAR5 fixtures spanning methods m0–m5, old/new volume numbering, single/multipart, solid/non-solid; independent reference SHA-256 against generated bytes; forward/backward reads, independent cursors and switching members; actual missing/corrupt volumes, later-volume removal (ESTALE), real child reaping after idle expiry and injected cancellation, recovery, stored and disabled paths. A 2,056 MiB member with boundary markers was read and independently verified beyond 2 GiB with one decoder launch and 64 MiB retained history.

Measured workload: twelve separate increasing 8 MiB opens on a 96 MiB member inside a solid multipart archive (RAR4 m1, 13 volumes; RAR5 m5, 10 volumes). Fresh worker per baseline/candidate, local filesystem. Pipe output includes skipped/replayed bytes delivered by rarfile's reader, not all internal solid-prefix decompression. CPU is child user+system time; RSS sampled on Linux every 20 ms, Python high-water from getrusage.

| Metric | RAR4 default → reuse | RAR5 default → reuse |
| --- | ---: | ---: |
| Native child launches | 12 → 1 | 12 → 1 |
| Native pipe output | 624 → 96 MiB | 624 → 96 MiB |
| Wall time | 7.854 → 1.742 s | 3.055 → 1.116 s |
| Native child CPU | 7.423 → 1.274 s | 6.612 → 1.089 s |
| Python CPU | 0.628 → 0.512 s | 0.468 → 0.510 s |
| Python peak RSS | 62.3 → 127.1 MiB | 63.9 → 132.8 MiB |
| Native child sampled peak RSS | 6.8 → 6.8 MiB | 11.6 → 11.6 MiB |
| Peak active native children | 1 → 1 | 1 → 1 |
| Retained history | 0 → 64 MiB | 0 → 64 MiB |

All range-stream SHA-256 values match independent extraction: `b7117adeefce153a7cb172b261918f083567792cc75b899ee58b7478cda2c037`. Actual pipe output falls 84.6%, decoder launches fall 91.7%, native CPU falls approximately 83–84%. The measured wall-time improvement is 4.5× (RAR4) and 2.7× (RAR5). Python memory grows as expected from the bounded ring; no extracted-file spool. These are local backend measurements, not FUSE, NFS, HTTP or reference-device transfer-speed evidence. Full upstream CI and real FUSE remain unverified; this runner has no /dev/fuse. Native reads/cleanup can still block; CRC validation occurs on reaching the member end, not pre-validation of every partial read.

## Phase 3 — isolated end-to-end validation

[HTTP harness](../../tests/test_rar_stream_http.py) serves generated RAR4/RAR5 fixtures over actual loopback HTTP 206 responses (8 MiB sequential range opens, 256 KiB callback reads), and compares SHA-256 of every complete 96 MiB transfer with the independent reference. One client and two overlapping clients in lockstep; separate early/late, overlapping and backward seek probes. Baseline uses original reader; plain reference uses normal file reads; candidate uses retained decoder. Callback mode calls the actual `FuseMount` open/read/release methods serially, matching its single-threaded kernel callback model, **without** kernel filesystem caching. Kernel mode uses the real CLI and Linux FUSE, then reads the mounted file with open/pread/close per HTTP request. All listeners bind loopback only.

Demonstrated unrelated handle-table leak: four real open/read/release cycles retained four closed table entries before the fix. [Handle tests](../../tests/test_rar_stream_handles.py) verify 1,000 cycles, stale/double-release error and actual OS descriptor close. [FuseMount.py](../../ratarmount/FuseMount.py) now removes each released handle, closes it, and returns success (0). The HTTP disconnect test verifies release on aborted transfer, subsequent correct read and native cleanup. No additional decoder implementation changes.

**Native callback/HTTP evidence:** 70 tests passed / 4 kernel cases skipped in the aggregate host regression run (64 prior + 4 HTTP + 2 handle); final focused run 7 passed / 4 skipped, including added abort test; **71 distinct non-kernel tests passed**. Focused Ruff, Black, mypy and shell syntax checks passed. The kernel tests are explicitly separate, not included in that count.

Final measurements with native decoder, callbacks, real loopback clients and competing VM work on the host. Child CPU counts user+system; Python process peak is Linux VmHWM (not inherited pre-exec getrusage high-water). Full independent SHA-256 equal in every case; raw output byte amplification measured at the rarfile pipe.

| Workload | Plain MiB/s | Original → reuse MiB/s | Native child CPU s | Python peak RSS MiB |
| --- | ---: | ---: | ---: | ---: |
| RAR4, one client | 414.11 | 11.22 → 50.05 | 8.157 → 1.369 | 64.5 → 126.2 |
| RAR5, one client | 526.83 | 15.03 → 60.21 | 9.089 → 1.316 | 61.1 → 125.4 |
| RAR4, two clients | 341.14 | 7.19 → 56.65 | 24.015 → 2.126 | 88.0 → 147.2 |
| RAR5, two clients | 188.51 | 10.60 → 70.64 | 23.204 → 1.775 | 81.9 → 145.5 |

One client: 12 → 1 child launches, 624 → 96 MiB pipe output (96 MiB delivered). Two clients: 24 → 1 launches, 1248 → 96 MiB pipe output (192 MiB delivered, ~92.3% less output and ~91–92% less child CPU). Native timing differs from an earlier lighter-load run (single candidate 65.05/125.52 MiB/s; concurrent candidate 120.44/212.72 MiB/s). Do not interpret these as device benchmarks.

Under the final run's uncontrolled competing software-VM load, periodic background probe p95 completion lateness was 35.47/5.09 ms for plain RAR4/RAR5 reference, 4.57/9.50 ms for original, and 76.98/206.13 ms for reuse; earlier lighter-load runs had reuse p95 4.84/2.60 ms. The candidate uses substantially less total decode CPU, but shorter, more intensive bursts and variable host contention can raise instantaneous latency; no assertion of negligible background impact. A controlled target-device service/load measurement remains required.

Peak retained history stays 64 MiB; native processes reaped and no temporary decoder files or extracted-file spool remain. The concurrent workload has a periodic 1 MiB SHA-256 task (20 ms interval) to sample completion lateness, not a Minecraft/TPS test. Aggregate delivery counts both independent streams; values are not per-client rates. The same-member lockstep pattern favors reuse; distant/interleaved members, initial metadata reads, and out-of-window backwards seeks still replay. Unrestricted loopback plain-file throughput is much higher than compressed throughput; 8–12 MB/s target on the reference network is not established by local speed. CPU/RSS and lateness cannot prove service-level performance on other hardware.

**Kernel FUSE evidence:** The native runner lacks /dev/fuse, host mount capabilities and a verifiable Actions runner. Booted a disposable QEMU 10.0.13 TCG (software emulation) guest using Debian Linux 6.12.117+deb13-amd64, 2 virtual CPUs, ~2.5–3 GiB RAM, libfuse3 3.17.2, copied Python 3.12.16/rarfile 4.5/mfusepy 3.2.0 stack, UnRAR 7.00. Guest network absent except loopback; readonly 9p share contained only generated fixtures/tools/code, copied fixture data into guest tmpfs. No host FUSE permissions or production changes required. Ran the same kernel harness functions with the already verified generated 96 MiB fixtures. Each case delivers two independent complete copies (192 MiB total) and then verifies seek probes and successful unmount/foreground process exit.

| Actual guest FUSE / HTTP case | Original elapsed / aggregate MiB/s | Reuse elapsed / aggregate MiB/s |
| --- | ---: | ---: |
| RAR4 solid multipart m1 | 117.010 s / 1.64 | 12.391 s / 15.49 |
| RAR5 solid multipart m5 | 76.147 s / 2.52 | 9.974 s / 19.25 |

Exact independent SHA-256 per delivered stream: `b7117adeefce153a7cb172b261918f083567792cc75b899ee58b7478cda2c037`. All four actual FUSE cases passed full transfer, seek probes and orderly unmount. RAR5 original and reuse ran in the same guest; the final guest powered down with explicit exit status 0. Different VM runs and host contention mean the RAR4 timing ratio is illustrative, not a controlled speedup or a target-device prediction. The initial guest's second mount exceeded the original 30 s harness startup wait and raced cleanup; increased the startup bound to 120 s, check kernel mountinfo without stat on possibly disconnected FUSE paths, and terminate/clean up only the test-owned mount on failure. Subsequent optimized mounts succeeded using local-in-guest runtime. No decoder algorithm change or production configuration change.

### Reproduction / test package

Use a disposable FUSE-capable Linux host/VM (Python 3.12.16 used here, libfuse3/fusermount3; no production mount). Clone this branch; install Phase 1's pinned dependencies in the checkout venv, supply authorized RAR and UnRAR binaries as in Phase 2, then use [validate.sh](validate.sh):

```sh
git clone --branch feature/rar-stream-reuse https://github.com/MollyMillionsDB/feature-rar-stream-reuse.git
cd feature-rar-stream-reuse
python3 -m venv .venv
.venv/bin/python -m pip install pytest==8.4.2 pytest-order==1.3.0 rarfile==4.5 mfusepy==3.2.0 \
  rapidgzip==0.15.2 indexed_gzip==1.10.3 indexed_zstd==1.7.2 python-xz==0.4.0
export RAR_STREAM_REAL_RAR=/absolute/path/to/rar-6.24/rar
export RAR_STREAM_REAL_UNRAR=/absolute/path/to/unrar-7.00/unrar
bash docs/rar-stream-reuse/validate.sh           # real decoder + HTTP callbacks; kernel cases skip
bash docs/rar-stream-reuse/validate.sh --fuse    # also require real kernel FUSE
```

The script uses source checkout modules (`PYTHONPATH`), not a globally installed or packaged replacement. It fails on missing tool paths or unavailable requested FUSE. Mount tests create empty temporary mountpoints; mount foreground, access through local HTTP only, unmount and check exit. Provide several GiB of disposable free space; generated fixtures and reference files are test-only, not production extraction. Remove temporary directories/venv when no longer needed. No vendor tools or generated binary fixtures committed. If an explicit FUSE case fails, retain logs and address it; do not label a skipped or failed mount as passing. Full upstream CI unavailable/unverified.

## Phase 4 — proposed, pending GO

1. Reconcile integration constraints in private operational documentation and map compressed-vs-stored routing with immutable source hardlinks. Design one user-visible library where feasible; avoid duplicate scans, startup races, partial downloads, and disturbing existing media mounts. Define classification failure behavior and reconciling existing content before deployment.
2. Design a minimal reproducible installation and service configuration, with pinned versions, mount readiness, bounded resource expectations, observability and deterministic rollback. Review handling of concurrent transfers and large/mixed archives, identify open issues that would block deployment, and assess upstreamable patch separation (no upstream changes or publication).
3. Specify a reference-device acceptance checkpoint using owner-authorized, disposable test data first. Confirm actual application range pattern, complete metadata/installation and correct bytes, sustain 8–12 MB/s or comparable uncompressed reference on the target network, and observe CPU, memory, I/O and competing service behavior. No reference-device execution or production changes until separately approved and storage safety confirmed.

Estimate 3–6 engineering hours plus reference-device tests and contingency. Deployment and upstream submission separate approval gates.

## Next action

Await Phase 4 GO. The isolated Phase 3 results support proceeding to preparation, not deployment; actual application, NFS, network and competing-service measurements must pass at the separate reference-device checkpoint. See [AGENTS.md](../../AGENTS.md).
