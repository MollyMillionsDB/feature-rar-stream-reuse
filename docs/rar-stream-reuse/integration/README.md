# Integration design and runbook — prepared, not deployed

This is an isolated deployment candidate for an existing archive-backed library. The [project reference](../README.md) defines acceptance and phase approvals. No host configuration, application data, existing completion hook or original archive has been changed. Adapt templates to the actual verified environment during the separate reference-device checkpoint. Do not execute migration or enable services solely from this document.

## Architecture

Keep the existing stored-archive filesystem and consumers; add one unprivileged foreground Ratarmount service dedicated to compressed releases. A completed release has exactly one publication location, not two. Both publication roots are on the original download filesystem, sibling directories (not nested).

```text
completed source files (unchanged, still seeding)
            |
       classify headers
            |
       hardlink all files in release (same filesystem, staged)
            |
      +-----+---------------------+
      |                           |
 publication-stored          publication-compressed
      |                           |
 existing rar2fs             Ratarmount reuse (ro)
      |                           |
 /library                 /library/compressed
      +---------- one application library ----------+
```

The existing stored view is the parent read-only bind. Reserve an **empty, real directory** named `compressed` in the stored publication root; bind the separate Ratarmount view on that directory **inside the application container**, never over the raw or host rar2fs mount. The application scans only `/library` (adapt to its existing path); existing stored content paths stay unchanged. Do not register a second library and do not create a third FUSE/union filesystem. Original archive contents remain on their source storage; the mount path is just a virtual view. The broad existing rar2fs source can contain both publication roots: only the stored view enters the application's parent bind. Verify other consumers do not scan the compressed publication root. The [Compose fragment](consumer-compose.yaml.example) is not a standalone Compose stack; ensure the parent and nested target are existing directories and both source binds use `create_host_path: false`. Docker's actual nested mount topology and the application's scanner remain reference-environment gates.

Rationale: per-member routing inside one replacement Ratarmount view would be simpler to start but would replace proven rar2fs reads for all ordinary/stored releases. Separate application libraries were unreliable in the initial POC. Nested kernel binds retain existing paths and readers without an additional filesystem or shop.

## Routing and publication

[route.py](route.py) is read-only. Uses actual rarfile 4.5 header/member metadata, not filename/title or compression ratio. Filename conventions identify first/continuation volumes only. The caller must attest the torrent is complete and its tree immutable; header checks do **not** prove payload CRC or completion. It recognizes RAR4/RAR5, old `.rar/.r00…` and new `.part1.rar/.part01.rar…` (up to six digit first-volume width). Strict parse, complete terminal headers and volume spans, no missing/overlap/orphans, observed file identity stable over scan. Reject symlinks/special files, encrypted or redirected members, unsafe/duplicate archive member names, unknown methods, unsupported numeric split naming, ambiguous or incomplete sets. These are conservative supported-release rules, not a general archive security sandbox. Ordinary extension names are treated as plain data; disguised archives and unrelated compression formats are outside scope.

| Result | Route |
| --- | --- |
| `stored` | No RAR or all regular RAR members m0: existing rar2fs publication |
| `compressed` | Any member m1–m5: **entire** release including all volumes, metadata and ordinary/stored members to compressed publication |
| `hold` | No publication; log/report for operator. Never fall back to rar2fs or silently extract. |

```sh
# Default structured report, exit 0 for known classification, 2 for hold/error.
python route.py classify "/path/to/completed-release"
# Hook-friendly exact route on stdout; JSON diagnostic on stderr.
python route.py classify --route-only "/path/to/completed-release"
# Read-only audit: exact immediate names, classification, conflicting copy or wrong route.
python route.py inventory "/path/to/publication-stored" "/path/to/publication-compressed" --reserved compressed
```

Inventory returns 2 for any review action, wrong route, collision, nonempty sentinel, or error. It models immediate release groups; inspect existing hook's exact path semantics first. If it groups multiple torrents under a category, inventory that namespace explicitly rather than mistaking a shared category for a duplicate. Compare against authoritative completed-torrent records and source device/inode/size, including moved torrents and missing links; inventory alone does not establish source completeness or link identity. Never automatically delete stale entries.

**Completion hook contract (not yet patched):** preserve existing filter, destination-relative release path and owner/group. Validate exact completed source path under approved roots, no symlinks/special files, no reserved sentinel collision. Inspect current hook and interpreter inside container first. `route.py` requires only Python 3.9+ and hash-pinned pure Python rarfile; the FUSE service venv is native and must not be bind-mounted into an incompatible container. If Python exists inside the completion container, install only rarfile for its interpreter in persistent script storage (pinned wheel hash, no auto-download at completion), run classifier as existing daemon UID, then select publication root. If no appropriate Python, evaluate a small persistent runtime in that container or a local host completion-event queue; do not silently add an unverified scheduler/image or rely on host executables inside the container.

Serialize hook and reconciliation using the same local lock. Stage new release directories outside both visible roots, on the same filesystem under the daemon's normal permissions; create hardlinks, never copies. Check target/source device and inode for every file; fail on cross-device, missing source or collision. Verify complete classified group and unchanged identity before publication. Publish entire staged directory via atomic no-overwrite rename (probe NFS support first; if unavailable use a serialized exclusive namespace and safe no-clobber procedure). For a single ordinary file, hardlink creation itself is atomic and refuses overwrite. Repeat of same release must be idempotent and not add another publication; different identity or route requires explicit review. Never mutate torrent source files or hardlink a partially downloaded set. A scanner must not see individual multipart volumes appear over time. Do not enable automatic routing until actual hook, staging, rollback and completion event have been tested. Existing backfill/bootstrap scripts are not substitutes for this contract.

## Runtime (one service, no extraction spool)

Use Linux with working FUSE3, util-linux `umount` (not BusyBox's incompatible subset), `fusermount3`, tested UnRAR 7.00, Python 3.12 used in development. Source checkout and venv are separate from system Python; only rarfile and mfusepy needed for this restricted RAR/folder use case. Runtime wheel hashes pinned from downloaded wheels; not an independent publisher signature check. Do not install an upstream wheel over the modified source.

In a **disposable test directory**, checkout the approved exact feature commit, then:

```sh
python3 -m venv .venv-runtime
.venv-runtime/bin/python -m pip install --only-binary=:all: --require-hashes --no-deps \
  -r docs/rar-stream-reuse/integration/requirements-runtime.txt
PYTHONPATH=.:core .venv-runtime/bin/python -m ratarmount --version
```

For eventual systemd installation, stage checkout and venv at the paths in the [unit template](rar-stream-reuse.service) or adapt both unit/drop-in consistently. Verify the commit hash, exact interpreter and executable versions. Build the venv at final path (not relocatable); make all executable source, venv and parent directories root-owned/non-writable to unprivileged accounts **before** root-controlled unit/consumer prechecks execute code. Environment file root-owned; no credentials required. Set service user/group to the existing storage reader identity, not root; verify source traversal, FUSE device access, `user_allow_other` in fuse.conf and consumer UID/GID permissions. No `sudo` in the service, no `nonempty` or lazy unmount. Avoid systemd sandbox settings creating a private mount namespace or blocking the setuid fusermount helper; the host and Docker daemon need to see the mount. Restrict source/mount roots and enforce the read-only FUSE bind; decoder/temp files only in private runtime directory.

[mount.py](mount.py) obtains source/output paths and expected source mount type/identity from [environment template](rar-stream-reuse.env.example). `start` checks source is under the exact expected data mount, output is disjoint/empty/unmounted and required tools/version/device accessible. Starts with `--foreground --rar-stream-reuse --recursion-depth=1 --lazy --no-file-versions --index-file=:memory: --use-backend rarfile` plus first-volume-only recursive filter; read-only, `allow_other,default_permissions,fsname=rar-stream-reuse`. The output is not an extracted cache. Native rarfile may temporarily build a small compressed helper archive in TMPDIR; it is not a full extracted copy. Service runtime directory disappears on orderly stop.

The recursive view creates archive-named directories and exposes members beneath them; continuation volumes remain ordinary files, not recursively mounted. The application should only index its supported payload extensions. Phase 4 corrects the opted-in lazy listing: on first listing of a directory, mount eligible RAR metadata before advertising entry modes, so `os.walk`/d_type scanners find new release directories without explicitly looking up every file. No payload decode occurs for eligible metadata discovery. Disabled/default mode unchanged. Previously indexed changed/deleted archive entries may remain cached; no in-place change/rename of published archive sets during use. Detected compressed volume identity changes fail ESTALE; stop consumer and controlled remount during reconciliation. FUSE does not guarantee inotify events for external NFS additions; explicit rescan after new completion is required until actual watcher behavior is proven.

## Lifecycle and failure policy

1. Original source available → existing rar2fs ready (unchanged) and new FUSE service ready → existing consumer's startup guard plus new mount check → create consumer with both binds → assert inside-container mount identities and readable known files → scan **one** library.
2. Service `ExecStartPost=mount.py wait` requires exact read-only FUSE fsname and source mount, not an ordinary directory. Existing consumer keeps its own rar2fs check and no independent Docker restart policy. [Drop-in template](consumer-dependency.conf.example) uses BindsTo/After/PartOf and ExecCondition (runs before Compose ExecStartPre; failure skips start). Verify in actual systemd and container mount namespace. Prefer explicit consumer recreation following FUSE remount; a private bind may still reference the old mount.
3. On mount/service failure, inspect logs; consumer dependency stops it on service loss. No auto-restart of the new service initially. **Not a continuous NFS health monitor**: a hung source/read or mounted-but-broken filesystem can remain present; abort trial on detected storage/service distress. On deliberate stop, stop consumer via service manager, confirm no active transfer/container/remaining bind, then stop compressed service. Guard unmounts only its exact named ro FUSE filesystem and never force/lazy unmounts. If busy, check holders and stop; do not delete contents, use nonempty, or mount over unidentified entries. Failed startup/stop may leave an inactive/disconnected mount; manual inspection before retry. A killed native read can block in kernel/decoder cleanup.
4. Controlled recovery: check NFS/source and mounts, review journal and cgroup events; remove only known empty underlying directory entries if needed, restore mount readiness, recreate consumer, verify namespace before scanning. Do not manually restart consumer against missing mounts or scan empty roots.

Trial resource limits: CPUQuota 100% (one core total including decoder children), CPUWeight 50, Nice 5, MemoryHigh 384 MiB / MemoryMax 512 MiB, TasksMax 64, IOWeight 50. These are proposed initial guards, not measured on target. Kernel cache and consumer processes can be accounted elsewhere; NFS traffic is not reliably controlled by local IOWeight. A memory kill/CPU limit may reduce throughput or interrupt reads; never automatically relax caps. Test gates below determine whether to tune or reject.

[observe.sh](observe.sh) samples host load/memory/PSI, unit and cgroup metrics (including CPU of child processes, memory events and I/O counts), and cumulative NFS statistics if available. Bounded 1–3600 s and 5–60 s interval, stdout only, no timer or archive traversal. Capture to a private temporary file and remove after evaluation; inspect new journal/kernel/SMART observations separately on the appropriate hosts. Missing cgroup/PSI/stat tools are visible limitations, not zero activity.

## Migration and rollback (separate approval)

Before a controlled trial or deployment, capture live hook and settings, source/mount paths/UID/GID, current container image/config/volumes and systemd units, application library settings and a consistent app database/config snapshot. Verify backup recoverability; do not expose credentials in a public repo. Capture mount propagation and storage health. Reconfirm temporary POC mounts and app library state. Record only the affected services and which were running.

For eventual cutover: stop application, serialize completion and reconciliation. Create sibling compressed publication and staging dirs plus the reserved empty nested sentinel using existing storage ownership. Run read-only inventory and compare with completed-torrent source inodes; review holds and conflicts. Move only approved complete **publication hardlink groups**, via safe same-filesystem rename with no replacement and a manifest of old/new paths and identity. Original downloads and seeding remain untouched. Existing store-only path stays unchanged; compressed members may have different virtual paths, so back up before application rescan. Do not manually edit application database or clear unrelated library records. Start new mount, recheck both, update the guarded consumer bindings, disable/remove separate temporary test library only after backup; run one-library rescan and verify no duplicate or unexplained removed content. Re-enable verified completion hook after cutover and test one complete authorized fixture and repeat invocation.

Rollback on failed gate: stop consumer first, capture diagnostics; stop new service in order. Restore exact backed-up consumer Compose and startup unit/drop-in plus application library settings/data if necessary (consistent DB restore while stopped; do not overwrite newer unrelated changes without owner decision). Restore original hook and config under same serialization; reverse only manifest-listed moves after verifying identity, source/destination absence/conflicts and same filesystem. Remove only known empty sentinel/staging dirs and trial service files after unmount; preserve unexpected/new content for review. Restart prior active consumers via their existing guards with original binds, verify library and seeding. No restart of unrelated media services or change to existing rar2fs settings required solely by this architecture. If original compressed reads fail under rar2fs, rollback returns to that known limitation, not a complete repair.

## Reference-device acceptance checkpoint (next, separate GO)

Use local generated fixtures before any remote storage stress. Confirm backup/health and owner authorization before remote reads; if storage is unsafe, postpone the remote/application transfer portion. No permanent migration, hook modification, auto-start enablement, upstream change or package publication in this checkpoint.

- Preflight actual kernel/FUSE3, unrar version, service UID/GID, available RAM, cgroup v2, NFS/source and consumer propagation, live hook interpreter/mapping, application image revision, current temporary mounts/library. Capture redacted diagnostics; use read-only inspection. Validate template with systemd-analyze and actual Compose config before start. Test failure guards by **disposable** missing/wrong source or busy output, not by interrupting live storage.
- Generate verified local RAR4 m1 and RAR5 m5/m2 multipart fixtures (small first, then representative >2 GiB if safe) plus stored and plain references; baseline hash from independent extraction/generation. Run [readprobe.py](readprobe.py) on plain and candidate virtual file (8 MiB sequential reopens with 256 KiB pread, expected SHA-256 mandatory, no writes); include near/far/backwards probes and full transfer. Use a bounded shell timeout for trial; a blocked kernel read may not terminate immediately. Compare actual MB/s, not MiB/s or aggregate throughput; record total metadata time separately. One client first, then two clients only if resource headroom. Sample via observe.sh before/during/after. Baseline/reference must use same source/network/workload; local results cannot establish network speed.
- Verify actual Docker nested bind and application scan using disposable consumer/container or owner-approved reversible maintenance window. Prove ordinary/stored paths unchanged, both compressed formats discovered without duplicate registration, new complete addition visible after explicit rescan, and correct complete HTTP range transfer. For actual game application use only owner-authorized content and usual client workflow. Owner confirms real installation and normal service performance before approving production.
- Acceptance: exact full-file independent hash, zero read/parser/mount errors attributable to solution, complete actual application transfer at target **8–12 MB/s or comparable to normal plain/stored reference** (if reference itself is slower, report bottleneck and obtain decision, not pass by assumption); no persistent extraction, no unexplained duplicate/missing content, safe stop/recovery and bounded memory/CPU. Compare competing-service baseline and under-load measurements: no sustained unacceptable lag/TPS degradation, new NFS retransmission/timeouts/kernel errors/SMART worsening, cgroup OOM or sustained pressure. Initial trial stop if memory events show OOM, I/O errors or service health declines, host available memory under 1 GiB or sustained I/O PSI full above 10% for 60 s; these are conservative proposed abort criteria, adjust to actual baseline before trial. If throughput/health fails, stop and investigate one measured cause at a time; rollback, no arbitrary auto-tuning.
- Verify no ongoing child/decoder, stale mount, temporary container, files or timer after trial; record actual results. Separate owner decision then required for production cutover and any upstream work.

## Patch review boundaries

Keep opt-in stream reuse core/CLI tests as one reviewable feature; independent FUSE handle-release leak fix can be upstreamed separately; lazy listing correction is a separate opt-in discovery change with regression. Integration scripts/templates and environment-specific operational notes are not required upstream. Review against pinned baseline; report unverified full CI, license/attribution unchanged, generated fixtures only, no vendor binaries or private environment data committed. No upstream submission without explicit approval.
