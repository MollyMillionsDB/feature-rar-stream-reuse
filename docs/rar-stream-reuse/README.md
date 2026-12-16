# Compressed RAR stream reuse

## Status and baseline

**Phases 1–6 complete; reference deployment accepted 2026-12-16.** Complete client install, live completion dispatch/routing, guarded restart and cleanup passed. Independent feature branch; no upstream submission.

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
| 4 — integration preparation | Design deployment/routing, startup ordering, rollback and upstreamable patch review based on measured results. | Tested read-only classifier/inventory, guarded mount, nested kernel bind layout and new-release discovery; documented reference checkpoint and rollback. |
| 5 — reference-device validation | Owner-assisted disposable tests on target hardware/network, then approved reversible application trial. | Exact independent bytes, sustained normal transfer speed and acceptable competing-service performance, actual container/application behavior, safe recovery. No permanent migration. |
| 6 — controlled cutover | Adapt verified completion hook and reconcile only approved hardlink groups; deploy guarded integration. | Actual completion event, idempotency, one complete library, owner acceptance, recovery/rollback and documentation; optional upstream work separately approved. |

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

## Phase 4 — integration preparation

**Approved and completed in isolation; production remains untouched.** Canonical [integration design/runbook](integration/README.md): retain existing rar2fs stored view as parent bind, add one restricted compressed Ratarmount view as a nested read-only bind. One application library; existing stored paths unchanged; compressed and stored publication roots are disjoint siblings on the same filesystem. No duplicate extraction, additional union layer or second shop.

Deliverables: [read-only classifier/inventory](integration/route.py) (RAR4/RAR5 m0–m5, mixed, complete multipart sets, unsafe/unreadable hold; no automatic writes), [guarded mount launcher](integration/mount.py), pinned/hash-checked minimal [runtime requirements](integration/requirements-runtime.txt), systemd, consumer dependency and Compose templates, [full repeated-open readprobe](integration/readprobe.py), [bounded observation](integration/observe.sh), migration/hook contract and rollback. The actual existing completion hook is not patched: verify its runtime/path mapping and atomic publish capability in the reference environment before production routing. Resource limits are proposed initial guards, not confirmed target performance.

**Discovery defect and fix:** a first lazy `list_mode` advertised a RAR as regular (0o100000) until lookup changed it to directory (0o40755), so d_type-based scanners could miss new archives. [AutoMountLayer](../../core/ratarmountcore/mountsource/compositing/automount.py) now resolves eligible RAR metadata while listing opted-in lazy directories; other backends/disabled mode unchanged. The recursive filter excludes new-style continuation files while supporting first-volume names up to six digits. Cached source mutations still require controlled remount; no automatic live reconciliation.

**Isolated verification:** fresh minimal venv (rarfile 4.5, mfusepy 3.2.0) installed using pinned wheel hashes and source checkout CLI version check; systemd-analyze verify of template with substituted real runner paths/user passed; shell syntax, focused Ruff/Black/mypy and git diff check passed. [Focused integration tests](../../tests/test_rar_stream_integration.py) verify routing/header failures, incomplete/orphan/truncated/encrypted sets, mixed methods, inode unchanged, read-only collision inventory, direct stored path in mixed groups, lazy readdir and late additions, default unchanged, mount identity safeguards, reference probe and CLI. Nine selected upstream AutoMountLayer tests passed (three unrelated deep nested compression cases deselected). Aggregate: 88 passed, 4 explicit kernel cases skipped on the native runner (166.63 s); 97 distinct non-kernel tests across the aggregate and nine selected upstream tests. The four Phase 3 kernel cases and separate Phase 4 nested case are actual guest tests, not part of this count.

**Kernel bind verification:** [nested probe](../../tests/rar_stream_nested_probe.py) in disposable QEMU TCG Debian 6.12.117, libfuse3 3.17.2, Python 3.12.16; service UID/GID 1000, separate consumer UID/GID 1001, setuid fusermount3 and user_allow_other in guest. Generated local tmpfs source with complete hardlinked RAR5 m2 multipart and later-added RAR4 m3 single-volume 12 MiB payloads; actual read-only FUSE mount launched through mount.py; ordinary file and both payloads discovered by os.walk below one read-only nested bind layout; SHA-256 per payload `0c8c3662f7a4144ced47ab60270877a4cb178767bffb66adc296b36349745afa` matched independent reference, non-owner read verified, nested binds unmounted, service stopped cleanly, guest exit 0. First guest lacked non-root FUSE device permission; corrected disposable setup. Next guest demonstrated successful reads but BusyBox umount lacked --no-canonicalize required by fusermount3; rerun with normal util-linux umount passed. No mount-guard weakening or forced unmount. This is kernel topology/discovery evidence, not actual Docker/runc, rar2fs, systemd lifecycle, application or NFS deployment. Full upstream CI unavailable/unverified.

Reproduce: run updated [validate.sh](validate.sh) with authorized tools as above; use a **disposable root/FUSE-capable Linux VM only** for nested bind test. Generate fixtures with `pytest --basetemp /disposable/fixtures tests/test_rar_stream_integration.py -k classification` using Phase 2 test environment and tool paths (pytest replaces its basetemp; never point it at existing data). In VM configure non-root fixture user/group, FUSE device accessibility and user_allow_other, util-linux mount/umount, UnRAR 7.00 in PATH; supply generated `real-rar0` directory and the runtime interpreter:

```sh
# As root in disposable VM only, never on a production host.
.venv/bin/python tests/rar_stream_nested_probe.py /disposable/fixtures/real-rar0 --uid 1000 --gid 1000
```

Nested test creates its own tmpfs and mountpoints, no network/production dependencies; no vendor binaries or generated data committed. Cleanup uses only test-owned mounts. For target-system rollout use integration runbook, not this root-only test.

## Phase 6 — revised integration direction (design and isolated preparation evidence)

Use one publication root with disjoint `uncompressed/` (ordinary files and stored RARs) and `compressed/` (any compressed RAR member) subtrees; preserve complete release groups as hardlinks. Bind the stored filesystem view of the former to `/library/uncompressed` and the modified Ratarmount view of the latter to `/library/compressed`. Scan only `/library` as one application library. No parent bind, exclusion rule, sentinel, overlay or second library is required. The stored filesystem may still see the broader source tree; consumer bind scope is the isolation boundary.

Prefer a single containerized deployment with a guarded FUSE mount exported to the host; native service fallback if container mount propagation or lifecycle is not reliable. Prepare a preflight/apply/rollback installer after inspecting the actual completion hook and startup units. Existing published links require a reviewed same-filesystem routing manifest; preserve original seeding files and verify inodes. Application paths change once, so reconcile the library with a controlled rescan. Do not populate missing mounts or expose both views of the same release.

This supersedes the proposed Phase 4 nested layout for the reference installation, not its historical test evidence. The revised candidate [integration runbook](integration/README.md), complete-release publisher, manifest migration/rollback, Dockerfile, Compose and local smoke script are prepared. At the isolated preparation gate, actual target hook/installation was still pending. The publisher preserves existing directory and single-file stem mapping; the tested pure Python wheel imports directly without pip or a container image change. 31 focused publication and integration tests passed with generated real RAR4/RAR5 fixtures (14 publication tests, 17 existing integration tests); focused Ruff/Black/mypy and shell syntax checks passed. Synthetic smoke fixture independently verified by UnRAR 7.00. The target has Python 3.12 and FUSE-capable Docker; native engineering runner lacks Docker/FUSE. Run `bash docs/rar-stream-reuse/integration/install.sh --smoke` on an isolated local target directory before completing the production installer. It does not touch source storage or consumer services; it retains the built candidate image locally. Actual Docker smoke passed at `55b5d7358f8563b31798fced3cd9928eaa9d799b` on 2026-12-16 after adding an NSS account to the minimal image: non-root reader, actual host read-only FUSE propagation, independently verified synthetic payload through sibling consumer binds, late discovery, correct hardlink routing/idempotency and clean teardown. The next gate was the completion-container NFS identity/rename probe and header-only migration manifest. Guarded prepare/verify/apply/rollback/accept were implemented against the restored pre-trial baseline. See accepted cutover evidence below.

## Phase 5 — performance and cleanup evidence

**Reference-device local evidence:** under one-core CPU quota and 512 MiB memory cap, generated 128 MiB RAR4/RAR5 fixtures passed full independent SHA-256 at 63.9/58.4 MB/s. A generated 2,176 MiB RAR4 passed 272 repeated opens and deep/backward probes at 63.5 MB/s; peak cgroup memory 384.6 MiB, soft-limit reclaim events, no hard-limit or OOM events. Global memory PSI full avg10 0%; I/O PSI full avg10 peaked at 33.96%, duration/service impact unverified. These are local results, not network/client benchmarks.

**Reference NFS permission finding:** the guarded FUSE mount started, but kernel `default_permissions` rejected opening a Windows-attribute archive member before payload reads. RAR DOS attributes (e.g. archive bit 0x20) are not POSIX mode bits. For opted-in, eligible path-backed unencrypted sources, normalize Windows/MS-DOS regular member modes to 0440 and directories to 0550, consistently in lookup and listing; preserve Unix metadata, redirections, and disabled/unsupported mode behavior. Source access remains enforced by the service identity and the mount stays read-only. Regression tests generate actual compressed RAR4/RAR5 Windows-attribute fixtures by updating member headers and recalculating their header CRC, compare native extraction SHA-256, modes and full reads for enabled and disabled paths. Both passed, plus 23 focused pre-existing regressions; actual reference kernel/NFS permission retest subsequently passed. No source archive content changed.

**Reference NFS and application evidence:** guarded read-only mount of an existing compressed multipart RAR4 on NFS; 1,025 MiB sequential repeated-open sample at 59.98 MB/s, all four independent 1 MiB reference hashes matched. Windows member mode 0440 verified. Replaced only an existing temporary application bind source while preserving its library path and filename; original Compose file retained for rollback (owner declined a database snapshot). Actual container reader UID/GID verified the first independent hash; no application errors in sampled logs. Client discovered and downloaded the archive-backed title for ~170 s, ~1.2 GB sent by the application, sustained ~7.1 MB/s matching owner-reported normal client throughput. One observed native decoder PID throughout, reaped after idle expiry; Python/native peak sampled RSS ~99/9 MiB. Minimum host available RAM 4,772 MiB; peak memory/I/O PSI full avg10 0/9.34%; cgroup memory peak 384.3 MiB, 3,575 soft-limit events, zero hard-limit or OOM events; zero NFS retransmission increase. Source disk monitored, no new reported SMART sector issues or storage errors. Sample and cancellation passed; at Phase 5 exit full client installation, full reference-environment archive hash, controlled competing-service load, production-shaped sibling Docker binds and hook/ordering recovery were unverified. Phase 6 subsequently closed the application and integration gates under owner-approved storage precautions. Reference trial cleanup verified: remove temporary consumer bind, restart and verify original bind and absence of any temporary container references, unmount both identified FUSE mounts normally, stop temporary service, verify no remaining mounts/processes, remove test directories. All previously active consumer/stored-view services reported running. Original publication/hook untouched. Full-install and production validation were deferred to Phase 6. 

Historical Phase 5 test plan (**reference-device validation**, not production cutover). Confirm storage safety and exact current running configuration; test local generated fixtures first, resource limits and comparable plain/stored workload, then approved disposable NFS/container/application test and reversible real transfer if permitted. Verify one-library discovery, bytes, full throughput near existing 8–12 MB/s reference and competing-service health, safe stop/recovery. No unattended publication, migration or hook replacement. If storage safety is uncertain, defer disk-intensive tests rather than weakening a gate. Sequence: read-only host/storage preflight; isolated local fixture tests and resource baseline; guarded NFS/container/application test; one short client discovery/transfer sample, then a complete installation when the owner has access; cleanup and exit assessment. Short samples are performance evidence only; full integrity and client completion remain required. Estimated 1–3 hours of engineering plus transfers, maintenance window and contingency; re-estimate at checkpoint. Production cutover (Phase 6) and upstream submission remain separate decisions.

### Phase 6 — accepted reference deployment

Reference smoke: actual read-only FUSE, sibling consumer bind, late discovery and publisher passed. Actual NFS publisher namespace: hardlink and ordinary rename passed, kernel no-replace rename unavailable. Exclusive writer and common lock required. New installer prepares metadata-only reconciliation, independently verifies recovered empty groups, and performs a reversible cutover with local backup and dependency guards. Owner-approved missing groups require independent integrity proof, even without completion records. Production apply is gated on actual verified plan; current hardware acceptance does not waive manifest or mount checks. See [integration runbook](integration/README.md). Reference production cutover and one-library rescan passed with scoped read-only binds. The owner confirmed a complete ~15 GB m1 base payload and m1 update installed in one client action in just over 30 minutes, with correct installed version. Both routes were observed in the production consumer; a known compressed-file offset checksum matched. Earlier cutover recovery exposed a Linux protected-hardlink refusal on legacy group-executable setgid regular files; removing only the unnecessary setgid bit from the reviewed recovery files restored link capability. No security guard was disabled. Re-preparation and independent recovery verification passed. Final acceptance evidence (2026-12-16):

- Migration: reviewed 38 of 40 legacy groups; 28 stored, 10 compressed. Two groups containing partial download markers were explicitly excluded and retained outside both visible subtrees. All 15 empty groups recovered from independently integrity-tested source archives; existing groups retained inode identity. An interrupted pre-mutation apply and a subsequent partial-migration permission failure rolled back successfully. Remove setgid only from the 247 reviewed regular recovery files; no blanket chmod/chown, security bypass, or archive-byte modification.
- Live [completion probe](integration/README.md#post-cutover-completion-probe-before-acceptance): actual daemon verified and automatically dispatched completion for both generated private RAR4 m0/m1 fixtures; correct route, original/published inode match, idempotency, exact full payload hashes in both existing consumer FUSE binds, and scoped cleanup passed. No new external download or manual dispatch needed. Separate application catalogue-discovery gate waived by owner; live late filesystem visibility verified.
- Controlled systemd restart: stopping the reader stopped the consumer and unmounted its FUSE view; starting only the consumer brought both services up. Both read-only sibling binds had the expected FUSE identities and known compressed bytes matched. Reverse proxy reload after consumer recreation restored reachability; durable DNS/upstream configuration remains separate. No whole-host reboot or deliberately interrupted NFS test.
- Owner accepted the full installation and `accept` succeeded; 15 verified empty legacy placeholders removed, obsolete smoke image alias and failed deployment directory removed. Both services active, only the permanent reader installation/image remains; current local recovery backup intentionally retained. Actual reader image built from `55b5d7358f8563b31798fced3cd9928eaa9d799b`; cutover runtime at `2eb7242cfc9a29e82ccc3a32243bbe9a62783b87`; completion probe at `679da90f2036068f5b580443604ddc623f93ed11`. Documentation-only closure does not mean the deployed runtime was rebuilt.

Scope of acceptance: real complete compressed RAR4 client install and update, representative RAR4/RAR5 byte-equivalence tests, bounded short reference measurements, automatic routing and controlled startup. Full upstream CI, arbitrary multi-member seeking/competing-service load and cold boot under unavailable NFS are not established. Broad publication/ownership audit, storage maintenance and upstream submission are separate; no further code or production changes implied.
