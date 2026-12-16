#!/usr/bin/env bash
# Phase 6 isolated smoke and guarded deployment entry point.
# Run from a clean checkout, as the intended non-root reader UID.
set -Eeuo pipefail

HERE="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
MODE="${1:---check}"
case "$MODE" in
    --prepare)
        [[ $# == 2 ]] || { echo "Usage: $0 --prepare CONFIG.json"; exit 2; }
        exec python3 "$HERE/cutover.py" --config "$2" prepare
        ;;
    --verify|--apply|--retry|--rollback|--accept)
        [[ $# == 2 ]] || { echo "Usage: $0 $MODE DEPLOYMENT_DIR"; exit 2; }
        exec python3 "$2/cutover.py" --deployment "$2" "${MODE#--}"
        ;;
esac
REPO="$(git -C "$HERE" rev-parse --show-toplevel)"
if [[ $# -gt 1 || ( "$MODE" != --check && "$MODE" != --smoke ) ]]; then
    echo "Usage: $0 --check | --smoke | --prepare CONFIG | --verify/--apply/--retry/--rollback/--accept DEPLOYMENT_DIR"
    exit 2
fi
if [[ "$(id -u)" == 0 || "$(uname -m)" != x86_64 ]]; then
    echo "Run as intended non-root reader on x86_64 Linux." >&2
    exit 2
fi
for tool in git python3 docker findmnt fusermount3 base64 sha256sum; do
    command -v "$tool" >/dev/null || { echo "Missing tool: $tool"; exit 2; }
done
test -r /dev/fuse && test -w /dev/fuse
docker info --format 'Docker cgroup driver={{.CgroupDriver}} version={{.CgroupVersion}}'
docker compose version
export RAR_STREAM_UID="$(id -u)" RAR_STREAM_GID="${RAR_STREAM_GID:-$(id -g)}"
if ! [[ "$RAR_STREAM_GID" =~ ^[1-9][0-9]*$ ]] || ! id -G | tr ' ' '\n' | grep -Fx "$RAR_STREAM_GID" >/dev/null; then
    echo "Reader GID must be one of the caller's groups." >&2
    exit 2
fi
printf 'Reader UID/GID: %s:%s\n' "$RAR_STREAM_UID" "$RAR_STREAM_GID"
printf 'Checkout: %s\n' "$(git -C "$REPO" rev-parse HEAD)"
test -z "$(git -C "$REPO" status --porcelain --untracked-files=normal)" || {
    echo 'Require an unmodified committed checkout.' >&2; exit 2;
}
echo "Preflight passed; no production changes."
[[ "$MODE" == --smoke ]] || exit 0

WORK="$(mktemp -d /tmp/rar-stream-smoke.XXXXXXXX)"
PROJECT="rar-stream-smoke-$(id -u)-${WORK##*.}"
PROJECT="${PROJECT,,}"
export RAR_STREAM_PUBLICATION="$WORK/publication" RAR_STREAM_VIEWS="$WORK/views"
mkdir -p "$RAR_STREAM_PUBLICATION"/{compressed,uncompressed} "$RAR_STREAM_VIEWS/switch-compressed" "$WORK/context"
MOUNT="$RAR_STREAM_VIEWS/switch-compressed"
export RAR_STREAM_SOURCE_FSTYPES="$(findmnt -rn -T "$WORK" -o FSTYPE)"
export RAR_STREAM_SOURCE_ID="$(findmnt -rn -T "$WORK" -o SOURCE)"
case "$RAR_STREAM_SOURCE_FSTYPES" in
    ext4|xfs|btrfs|tmpfs) ;;
    *) echo "Refusing smoke test on non-local/unreviewed filesystem."; rmdir "$MOUNT" "$RAR_STREAM_VIEWS" "$RAR_STREAM_PUBLICATION"/{compressed,uncompressed} "$RAR_STREAM_PUBLICATION" "$WORK/context" "$WORK"; exit 2;;
esac
export RAR_STREAM_IMAGE="rar-stream-reuse:smoke-${PROJECT}"
compose() { docker compose -p "$PROJECT" -f "$HERE/reader-compose.yaml" "$@"; }
active=0
cleanup() {
    status=$?
    trap - EXIT
    set +e
    if (( active )); then
        if [[ "$(findmnt -rn -M "$MOUNT" -o SOURCE)" == rar-stream-reuse ]]; then
            compose exec -T reader python /app/docs/rar-stream-reuse/integration/mount.py stop
        fi
        if (( status != 0 )); then
            compose logs --tail 100 reader
        fi
        compose down --timeout 20
        down_status=$?
        if (( down_status != 0 )); then
            echo "Container cleanup failed; leaving $WORK for inspection." >&2
            exit 1
        fi
    fi
    if [[ "$(findmnt -rn -M "$MOUNT" -o SOURCE)" == rar-stream-reuse ]]; then
        fusermount3 -u "$MOUNT"
    fi
    if findmnt -rn -o TARGET | grep -E "^$WORK(/|$)" >/dev/null; then
        echo "Mount remains; leaving $WORK for inspection." >&2
        exit 1
    fi
    rm -rf --one-file-system -- "$WORK"
    # Keep a successful candidate for review; discard only our own unique
    # failed candidate tag, not shared base images/build caches.
    if (( status != 0 )) && docker image inspect "$RAR_STREAM_IMAGE" >/dev/null 2>&1; then
        docker image rm "$RAR_STREAM_IMAGE" || echo "Failed image retained: $RAR_STREAM_IMAGE" >&2
    fi
    echo "Smoke containers and temporary files removed."
    exit "$status"
}
trap cleanup EXIT

echo "=== Building pinned-source local candidate ==="
git -C "$REPO" archive HEAD LICENSE ratarmount core/ratarmountcore docs/rar-stream-reuse/integration |
    tar -xf - -C "$WORK/context"
python3 "$HERE/fetch-build-assets.py" "$WORK/context"
docker pull python:3.12-slim-bookworm
BASE="$(docker image inspect python:3.12-slim-bookworm --format '{{index .RepoDigests 0}}')"
[[ "$BASE" == *@sha256:* ]]
docker build --build-arg "BASE_IMAGE=$BASE" \
    --build-arg "READER_UID=$RAR_STREAM_UID" --build-arg "READER_GID=$RAR_STREAM_GID" -t "$RAR_STREAM_IMAGE" \
    -f "$WORK/context/docs/rar-stream-reuse/integration/Dockerfile" "$WORK/context"
docker image inspect "$RAR_STREAM_IMAGE" --format 'Candidate image ID={{.Id}}'
echo "Base image: $BASE"
docker run --rm --network none --user "$RAR_STREAM_UID:$RAR_STREAM_GID" --entrypoint python "$RAR_STREAM_IMAGE" -c \
    'import os,pwd,grp,rarfile,mfusepy; u=pwd.getpwuid(os.getuid()); assert u.pw_gid == os.getgid(); print("Reader account",u.pw_name,grp.getgrgid(os.getgid()).gr_name); print("rarfile",rarfile.__version__); print("FUSE Python import PASS")'

echo "=== Testing the actual completion publisher on local files ==="
mkdir "$WORK/completed" "$WORK/staging"
mkdir "$WORK/completed/release"
base64 -d "$HERE/smoke-fixture.rar.b64" > "$WORK/completed/release/fixture.rar"
printf 'ordinary synthetic data\n' > "$WORK/completed/plain.bin"
export PYTHONPATH="$WORK/context/wheelhouse/rarfile-4.5-py3-none-any.whl"
for name in release plain.bin release; do
    TR_TORRENT_DIR="$WORK/completed" TR_TORRENT_NAME="$name" \
        python3 "$HERE/publish.py" --server "$RAR_STREAM_PUBLICATION" --stage "$WORK/staging" \
        --lock "$WORK/lock" hook --allow "$WORK/completed"
done
test "$(stat -c '%d:%i' "$WORK/completed/release/fixture.rar")" = \
     "$(stat -c '%d:%i' "$RAR_STREAM_PUBLICATION/compressed/release/fixture.rar")"

echo "=== Starting guarded local FUSE service ==="
compose config --quiet
active=1
compose up -d
READER_CID="$(compose ps --all -q reader)"
test -n "$READER_CID"
for i in $(seq 1 60); do
    if [[ "$(docker inspect --format '{{.State.Running}}' "$READER_CID")" != true ]]; then
        echo "Reader exited before FUSE mount became ready." >&2
        exit 1
    fi
    [[ "$(findmnt -rn -M "$MOUNT" -o SOURCE)" != rar-stream-reuse ]] || break
    sleep 1
done
[[ "$(findmnt -rn -M "$MOUNT" -o SOURCE)" == rar-stream-reuse ]]
findmnt -rn -M "$MOUNT" -o SOURCE,FSTYPE,OPTIONS
compose exec -T reader python /app/docs/rar-stream-reuse/integration/mount.py check
echo "=== Sibling consumer binds: read and checksum ==="
probe() {
    docker run --rm --network none --user "$RAR_STREAM_UID:$RAR_STREAM_GID" \
        --mount "type=bind,source=$RAR_STREAM_PUBLICATION/uncompressed,target=/library/uncompressed,readonly" \
        --mount "type=bind,source=$MOUNT,target=/library/compressed,readonly" \
        --entrypoint python "$RAR_STREAM_IMAGE" -c '
import hashlib, os, pathlib, sys
root = pathlib.Path("/library")
expected = "aaae55a5677665a2244fbc293dd92c1600825df63ee8b1e84c6d4c679df7f34c"
assert (root/"uncompressed/plain/plain.bin").read_bytes() == b"ordinary synthetic data\n"
for name in sys.argv[1:]:
    f = root/"compressed"/name/"fixture.rar/payload.bin"
    assert f.is_file(), f
    assert hashlib.sha256(f.read_bytes()).hexdigest() == expected
    for offset in (0, 65536, 4096):
        with f.open("rb") as stream:
            assert os.pread(stream.fileno(), 1024, offset) == (b"synthetic ratarmount fixture\n"*4096)[offset:offset+1024]
    print("READ/HASH PASS:", name)
' "$@"
}
probe release
mkdir "$WORK/completed/late"
cp "$WORK/completed/release/fixture.rar" "$WORK/completed/late/fixture.rar"
TR_TORRENT_DIR="$WORK/completed" TR_TORRENT_NAME=late \
    python3 "$HERE/publish.py" --server "$RAR_STREAM_PUBLICATION" --stage "$WORK/staging" \
    --lock "$WORK/lock" hook --allow "$WORK/completed"
probe release late
echo "SMOKE PASS: actual Docker/FUSE host propagation, sibling binds, routing and late discovery."
