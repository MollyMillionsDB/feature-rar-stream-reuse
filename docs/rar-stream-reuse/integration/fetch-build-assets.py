"""Fetch only the known wheels and the verified Linux x86-64 UnRAR binary."""

import hashlib
import json
import pathlib
import sys
import tarfile
import urllib.request

WHEELS = {
    "rarfile": (
        "4.5",
        "c74341f4b9a3a3ebb35ef396d59daf059eb028f34995a7162950a41d97b84de9",
    ),
    "mfusepy": (
        "3.2.0",
        "5cbcb155f8483e27b4bd2ac8d2b4b8c36b84b353847bef616ee8f447475baa6a",
    ),
}
RAR_HASH = "1dbbfaf1a9697826ee1c52cfdfa10667ff6713500d96926383a8771b3eeee222"


def fetch(url, digest, path):
    with urllib.request.urlopen(url, timeout=60) as response:
        data = response.read(16 * 1024 * 1024 + 1)
    if len(data) > 16 * 1024 * 1024 or hashlib.sha256(data).hexdigest() != digest:
        raise RuntimeError(f"asset size or digest mismatch: {path.name}")
    path.write_bytes(data)


def main(root):
    wheels = root / "wheelhouse"
    wheels.mkdir()
    for name, (version, digest) in WHEELS.items():
        with urllib.request.urlopen(
            f"https://pypi.org/pypi/{name}/{version}/json", timeout=30
        ) as response:
            metadata = json.load(response)
        filename = f"{name}-{version}-py3-none-any.whl"
        url = next(
            item["url"]
            for item in metadata["urls"]
            if item["filename"] == filename and item["digests"]["sha256"] == digest
        )
        fetch(url, digest, wheels / filename)
    archive = root / "rarlinux.tar.gz"
    fetch("https://www.rarlab.com/rar/rarlinux-x64-700.tar.gz", RAR_HASH, archive)
    with tarfile.open(archive, "r:gz") as tar:
        for name, target in (
            ("rar/unrar", "unrar"),
            ("rar/license.txt", "unrar-license.txt"),
        ):
            member = tar.getmember(name)
            if not member.isfile():
                raise RuntimeError(f"unexpected archive entry: {name}")
            with tar.extractfile(member) as source:
                (root / target).write_bytes(source.read())
    (root / "unrar").chmod(0o755)
    archive.unlink()


if __name__ == "__main__":
    main(pathlib.Path(sys.argv[1]))
