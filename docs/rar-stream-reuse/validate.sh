#!/usr/bin/env bash
# Run only in an isolated Linux test environment with authorized RAR/UnRAR executables.
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")/../.."
PYTHON="${RAR_STREAM_PYTHON:-$PWD/.venv/bin/python}"
export RAR_STREAM_TEST_FUSE=0
if [[ "${1:-}" == --fuse ]]; then
    export RAR_STREAM_TEST_FUSE=1
    shift
fi
if [[ $# != 0 ]]; then
    echo "Usage: $0 [--fuse]" >&2
    exit 2
fi
: "${RAR_STREAM_REAL_RAR:?Set the absolute path to the authorized RAR creator}"
: "${RAR_STREAM_REAL_UNRAR:?Set the absolute path to the authorized UnRAR decoder}"
for tool in "$PYTHON" "$RAR_STREAM_REAL_RAR" "$RAR_STREAM_REAL_UNRAR"; do
    if [[ "$tool" != /* || ! -x "$tool" ]]; then
        echo "Expected absolute executable path: $tool" >&2
        exit 2
    fi
done
if [[ "$RAR_STREAM_TEST_FUSE" == 1 ]]; then
    if [[ ! -c /dev/fuse || ! -r /dev/fuse || ! -w /dev/fuse ]]; then
        echo "FUSE validation requested but /dev/fuse is unavailable or inaccessible" >&2
        exit 2
    fi
    command -v fusermount3 >/dev/null
fi
export RATARMOUNT_CHECK_OVERRIDES=1
export PYTHONPATH="$PWD:$PWD/core"
exec "$PYTHON" -m pytest -q -s \
    core/tests/test_RarStreamReuseReal.py core/tests/test_RarStreamReuse.py \
    core/tests/test_RarMountSource.py tests/test_rar_stream_cli.py \
    core/tests/test_ZipMountSource.py core/tests/test_UnionMountSource.py \
    core/tests/test_SubvolumesMountSource.py core/tests/test_factory.py \
    tests/test_rar_stream_handles.py tests/test_rar_stream_http.py tests/test_rar_stream_integration.py
