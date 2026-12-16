#!/usr/bin/env python3
"""Compare bounded PFS0 header/member samples: stored RAR versus virtual NSP."""

import argparse
from collections import Counter
import json
from pathlib import Path
import re
import struct
import sys

import rarfile

MAX_HEADER = 256 * 1024
MAX_ENTRIES = 256
SAMPLE_SIZE = 4096


def read_at(stream, offset, length):
    stream.seek(offset)
    data = stream.read(length)
    if len(data) != length:
        raise ValueError(f"short read at {offset}: {len(data)}/{length}")
    return data


def comparison(raw, view, offset, size, result, label):
    a = read_at(raw, offset, size)
    b = read_at(view, offset, size)
    result["sampled_bytes_per_side"] += size
    result["samples"] += 1
    if a != b:
        result["mismatches"].append({"offset": offset, "length": size, "kind": label})
    return a, b


def parse_pfs0(data, file_size):
    magic, count, string_size, _ = struct.unpack_from("<4sIII", data, 0)
    if magic != b"PFS0":
        raise ValueError("invalid PFS0 magic")
    header_size = 16 + 24 * count + string_size
    if count > MAX_ENTRIES or header_size > MAX_HEADER or header_size > file_size:
        raise ValueError("PFS0 header outside bounded limits")
    if len(data) != header_size:
        raise ValueError("PFS0 header length mismatch")
    strings = data[16 + 24 * count:]
    entries = []
    for i in range(count):
        offset, size, name_offset, _ = struct.unpack_from("<QQII", data, 16 + 24 * i)
        end = strings.find(b"\x00", name_offset)
        if name_offset >= len(strings) or end < 0:
            raise ValueError("invalid PFS0 name offset")
        name = strings[name_offset:end].decode("utf-8", errors="replace").lower()
        absolute = header_size + offset
        if absolute > file_size or size > file_size - absolute:
            raise ValueError("PFS0 member extends beyond file size")
        entries.append((name, absolute, size))
    return entries


def inspect_samples(raw, view, size):
    result = {"samples": 0, "sampled_bytes_per_side": 0, "mismatches": []}
    first, other = comparison(raw, view, 0, 16, result, "container-prefix")
    if first != other:
        return result
    magic, count, strings, _ = struct.unpack("<4sIII", first)
    if magic != b"PFS0":
        result["structure"] = "both prefixes match but PFS0 magic invalid"
        return result
    header_size = 16 + 24 * count + strings
    if count > MAX_ENTRIES or header_size > MAX_HEADER or header_size > size:
        result["structure"] = "PFS0 header exceeds bounded limits"
        return result
    a, b = comparison(raw, view, 0, header_size, result, "container-header")
    if a != b:
        return result
    try:
        entries = parse_pfs0(a, size)
    except ValueError as exc:
        result["structure"] = str(exc)
        return result
    counts = Counter(Path(name).suffix for name, _, _ in entries)
    result.update({
        "structure": "valid bounded PFS0 table",
        "members": len(entries),
        "nca": counts[".nca"],
        "ncz": counts[".ncz"],
        "cnmt_named": sum(name.endswith((".cnmt.nca", ".cnmt.ncz")) for name, _, _ in entries),
        "ticket_entries": counts[".tik"],
    })
    for name, offset, length in sorted(entries, key=lambda x: x[1]):
        if not name.endswith((".nca", ".ncz")) or not length:
            continue
        # Compare opaque bytes only; no key/decryption/ticket payload access.
        comparison(raw, view, offset, min(length, SAMPLE_SIZE), result, "member-prefix")
    return result


def first_rar(group):
    candidates = []
    for p in group.iterdir():
        name = p.name.lower()
        if not name.endswith(".rar"):
            continue
        part = re.search(r"\.part(\d+)\.rar$", name)
        if part is None or int(part[1]) == 1:
            if p.is_symlink() or not p.is_file():
                raise ValueError("nonregular archive candidate")
            candidates.append(p)
    if len(candidates) != 1:
        raise ValueError(f"expected exactly one first volume; found {len(candidates)}")
    return candidates[0]


def check(raw_root, view_root, relative):
    rel = Path(relative)
    if rel.is_absolute() or ".." in rel.parts or len(rel.parts) != 2 or rel.suffix.lower() != ".nsp":
        raise ValueError("expected exact release/member.nsp relative path")
    group = raw_root / rel.parent
    virtual = view_root / rel
    if group.is_symlink() or virtual.is_symlink() or not virtual.is_file():
        raise ValueError("nonregular group or virtual file")
    first = first_rar(group)
    with rarfile.RarFile(first, errors="strict", crc_check=False) as archive:
        # Exact member basename, reject ambiguity, encryption, redirects and
        # all compressed members. Only the direct stored reader is permitted.
        candidates = [i for i in archive.infolist() if i.is_file() and Path(i.filename).name == rel.name]
        if len(candidates) != 1:
            raise ValueError("member absent or ambiguous")
        info = candidates[0]
        if (archive.needs_password() or info.needs_password() or
                info.compress_type != rarfile.RAR_M0 or info.file_redir or rarfile.FORCE_TOOL):
            raise ValueError("not a directly readable stored RAR member")
        if virtual.stat().st_size != info.file_size:
            raise ValueError("virtual size differs from archive member size")
        with archive.open(info) as raw, virtual.open("rb") as view:
            if not isinstance(raw, rarfile.DirectReader):
                raise ValueError("not direct stored reader")
            return inspect_samples(raw, view, info.file_size)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--raw", type=Path, required=True)
    parser.add_argument("--view", type=Path, required=True)
    parser.add_argument("members", nargs="+")
    args = parser.parse_args()
    failed = False
    # Limit scope and total sampled data; no full payload hash or CRC.
    if len(args.members) > 4:
        parser.error("at most four explicitly named members")
    for relative in args.members:
        try:
            result = check(args.raw, args.view, relative)
            failed |= bool(result["mismatches"]) or result.get("structure") != "valid bounded PFS0 table"
        except (OSError, ValueError, rarfile.Error) as exc:
            result = {"held": str(exc)}
            failed = True
        print(json.dumps({"member": relative, **result}, ensure_ascii=False), flush=True)
    print("SAMPLE REVIEW COMPLETE: not full CRC, decryption or metadata identification.", flush=True)
    return int(failed)


if __name__ == "__main__":
    sys.exit(main())
