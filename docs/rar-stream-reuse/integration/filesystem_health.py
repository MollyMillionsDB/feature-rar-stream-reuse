#!/usr/bin/env python3
"""Read-only filesystem topology monitor; periodic one-shot, independent notification transport."""

import argparse
import fcntl
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time


class CheckError(RuntimeError):
    pass


def run(*args, timeout=4):
    p = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
    if p.returncode:
        raise CheckError(f"{args[0]} query failed")
    return p.stdout


def unescape(value):
    return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), value)


def mounts(content):
    result = []
    for line in content.splitlines():
        left, right = line.split(" - ", 1)
        a, b = left.split(), right.split()
        result.append(dict(device=a[2], root=unescape(a[3]), target=unescape(a[4]),
                           options=a[5].split(","), type=b[0], source=unescape(b[1])))
    return result


def exact(rows, target, type_, source, *, ignore_autofs=False, stacked=False):
    candidates = [m for m in rows if m["target"] == target
                  and not (ignore_autofs and m["type"] == "autofs")]
    matched = [m for m in candidates if (m["type"], m["source"]) == (type_, source)]
    if len(matched) != 1 or (not stacked and len(candidates) != 1):
        raise CheckError("expected mount missing, wrong or ambiguous")
    return matched[0]


def check_bind(host, view, expected_root, readonly):
    if (view["device"], view["root"]) != (host["device"], expected_root):
        raise CheckError("stale or wrong mount identity")
    if readonly and "ro" not in view["options"]:
        raise CheckError("consumer mount is not read-only")


def container(name):
    fields = '{{.Id}}\t{{json .State}}\t{{.RestartCount}}\t{{.HostConfig.RestartPolicy.Name}}'
    id_, state, restarts, policy = run("docker", "inspect", "--type", "container", "--format", fields, name).strip().split("\t")
    return {"id": id_, "state": json.loads(state), "restarts": int(restarts), "policy": policy}


def service(name):
    output = run("systemctl", "show", name, "-p", "LoadState", "-p", "ActiveState", "-p", "Restart")
    return dict(line.split("=", 1) for line in output.splitlines() if "=" in line)


def collect(config):
    """No directory traversal or payload access, including for unavailable mounts."""
    issues, starts, names, unknown = {}, {}, {}, set()
    try:
        table = mounts(Path("/proc/self/mountinfo").read_text())
    except (OSError, ValueError, IndexError):
        keys = ({f"NFS {r[0]}" for r in config["nfs"]}
                | {f"FUSE {r[0]}" for r in config["fuse"]}
                | {r[0] for r in config["containers"]}
                | {r[1] for r in config["containers"] if r[1]}
                | {f"{r[0]} namespace" for r in config["containers"]}
                | {f"{r[0]} {r[1]}" for r in config["bindings"]})
        return {"monitor": "host mount metadata unavailable"}, {}, keys
    host = {}
    for path, source in config["nfs"]:
        try:
            exact(table, path, "nfs4", source, ignore_autofs=True)
        except CheckError as error:
            issues[f"NFS {path}"] = str(error)
    for path, type_, source in config["fuse"]:
        try:
            host[path] = exact(table, path, type_, source)
        except CheckError as error:
            issues[f"FUSE {path}"] = str(error)
    for name, unit, policy, health in config["containers"]:
        try:
            c = container(name)
            state = c["state"]
            starts[name] = [c["id"], state["StartedAt"], c["restarts"]]
            if not state["Running"]:
                issues[name] = "container not running"
            elif c["policy"] != policy:
                issues[name] = "container restart policy differs from expected"
            elif health and (state.get("Health") or {}).get("Status") != "healthy":
                issues[name] = "container health check not healthy"
            if state["Running"]:
                try:
                    names[name] = mounts(Path(f"/proc/{int(state['Pid'])}/mountinfo").read_text())
                except (OSError, ValueError, IndexError):
                    issues[f"{name} namespace"] = "mount metadata unavailable"
            else:
                unknown.add(f"{name} namespace")
        except (CheckError, OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
            issues[name] = "container inspection unavailable"
            unknown.add(f"{name} namespace")
        if unit:
            try:
                status = service(unit)
                if status.get("LoadState") != "loaded" or status.get("ActiveState") != "active":
                    issues[unit] = "systemd unit not active"
            except (CheckError, OSError, subprocess.SubprocessError, ValueError):
                issues[unit] = "systemd unit inspection unavailable"
    # Producer namespace may have backing filesystem stacked beneath FUSE;
    # consumer namespace must unambiguously be the current host FUSE superblock.
    for name, dest, path, root, readable, producer in config["bindings"]:
        if name not in names or path not in host:
            unknown.add(f"{name} {dest}")
            continue  # parent error already reports why this cannot be examined
        h = host[path]
        try:
            view = exact(names[name], dest, h["type"], h["source"], stacked=producer)
            check_bind(h, view, root, readable)
        except CheckError as error:
            issues[f"{name} {dest}"] = str(error)
    return issues, starts, unknown


def restart_issues(state, starts, now, boot_id, window, limit):
    hist = state.setdefault("restart_history", {})
    previous = state.get("starts", {})
    if state.get("boot_id") != boot_id:
        hist.clear()
        previous = {}
    result = {}
    for name, sample in starts.items():
        events = [[ts, count] for ts, count in hist.get(name, [])
                  if 0 <= now - ts <= window]
        old = previous.get(name)
        if old is not None:
            count = max(0, sample[2] - old[2]) if sample[0] == old[0] else 0
            if sample[:2] != old[:2]:
                count = max(count, 1)
            if count:
                events.append([now, count])
        hist[name] = events
        total = sum(count for _, count in events)
        if total >= limit:
            result[f"{name} restart frequency"] = f"at least {limit} starts/restarts within {window // 60} min"
    state["starts"] = {**previous, **starts}
    state["boot_id"] = boot_id
    return result


def transition(state, issues, threshold, unknown=()):
    """Per-check consecutive failure debounce; one healthy observation clears."""
    stable = state.setdefault("stable", {})
    old = stable.copy()
    counts = state.get("counts", {})
    for key in list(counts):
        if key not in issues:
            counts.pop(key)
    for key, reason in issues.items():
        counts[key] = min(threshold, counts.get(key, 0) + 1)
        if counts[key] >= threshold or key in stable:
            stable[key] = reason
    for key in list(stable):
        if key not in issues and key not in unknown:
            stable.pop(key)
    state["counts"] = counts
    return old != stable


def message(stable, announced):
    new = {k: v for k, v in stable.items() if announced.get(k) != v}
    cleared = sorted(set(announced) - set(stable))
    lines = [f"FAIL: {k}: {v}" for k, v in sorted(new.items())]
    lines += [f"RECOVERED: {k}" for k in cleared]
    if not lines:
        return None
    text = "\n".join(lines)
    if len(text) > 1100:
        text = text[:1050] + "\nAdditional details available in local status."
    return ("warning" if stable else "recovery", text)


def atomic_json(path, obj):
    fd, temp = tempfile.mkstemp(prefix=".state-", dir=path.parent)
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(obj, f, indent=2, sort_keys=True)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp, path)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)


def run_once(config, statefile, issues, starts, now, boot_id, dispatch, unknown=()):
    state = json.loads(statefile.read_text()) if statefile.exists() else {}
    issues = dict(issues)
    issues.update(restart_issues(state, starts, now, boot_id,
                                 config["restart_window_seconds"], config["restart_limit"]))
    unknown = set(unknown) | {f"{row[0]} restart frequency" for row in config["containers"] if row[0] not in starts}
    changed = transition(state, issues, config["failure_threshold"], unknown)
    state["observed"] = issues
    state["unknown"] = sorted(unknown)
    state["checked_at"] = now
    if changed:
        print("Filesystem health changed: " + json.dumps(state["stable"], sort_keys=True), flush=True)
    alert = message(state["stable"], state.get("announced", {}))
    if not alert:
        state.pop("retry_after", None)
        state["delivery_status"] = "current"
    else:
        state["delivery_status"] = "pending"
    atomic_json(statefile, state)
    if alert and now >= state.get("retry_after", 0):
        if dispatch(*alert):
            state["announced"] = state["stable"].copy()
            state.pop("retry_after", None)
            state["delivery_status"] = "accepted"
            print("Filesystem health notification accepted", flush=True)
        else:
            state["retry_after"] = now + config["retry_seconds"]
            state["delivery_status"] = "retry pending"
            print("Filesystem health notification failed; bounded retry pending", flush=True)
        atomic_json(statefile, state)
    return state


def config_load(path):
    c = json.loads(path.read_text())
    limits = {"failure_threshold": (1, 10), "restart_window_seconds": (60, 3600),
              "restart_limit": (2, 20), "retry_seconds": (60, 3600)}
    for k, (low, high) in limits.items():
        if type(c.get(k)) is not int or not low <= c[k] <= high:
            raise CheckError(f"invalid {k}")
    for k, n in {"nfs": 2, "fuse": 3, "containers": 4, "bindings": 6}.items():
        if not isinstance(c.get(k), list) or not c[k] or any(not isinstance(row, list) or len(row) != n for row in c[k]):
            raise CheckError(f"invalid {k} config")
    paths = {r[0] for r in c["fuse"]}
    names = {r[0] for r in c["containers"]}
    if any(row[0] not in names or row[2] not in paths for row in c["bindings"]):
        raise CheckError("binding references unknown host mount/container")
    if not isinstance(c.get("notify_command"), list) or not c["notify_command"] or any(not isinstance(v, str) or not v for v in c["notify_command"]):
        raise CheckError("invalid notification command")
    return c


def dispatch(config, severity, text):
    try:
        p = subprocess.run(config["notify_command"] + ["--level", severity, text],
                           capture_output=True, timeout=12)
        return p.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def test_notifications(config):
    """Explicit synthetic failure/recovery using real configured transport, never live state."""
    with tempfile.TemporaryDirectory(prefix="filesystem-health-test-") as directory:
        path = Path(directory) / "status.json"
        now = time.time()
        test = {"SYNTHETIC TEST": "simulated stale filesystem bind; no production fault"}
        threshold = config["failure_threshold"]
        send = lambda level, text: dispatch(config, level, text)
        for i in range(threshold):
            state = run_once(config, path, test, {}, now + i, "synthetic", send)
        if state.get("announced") != test:
            raise CheckError("synthetic warning not accepted; production state unchanged")
        time.sleep(2)  # Space the two messages to respect the per-chat send limit.
        state = run_once(config, path, {}, {}, now + threshold, "synthetic", send)
        if state.get("announced") != {} or state.get("delivery_status") != "accepted":
            raise CheckError("synthetic recovery not accepted; production state unchanged")
    print("SYNTHETIC NOTIFICATION PASS: warning and recovery accepted; no production changes.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--state-dir", type=Path, required=True)
    parser.add_argument("action", choices=["check", "run", "status", "test-notifications"])
    args = parser.parse_args()
    try:
        config = config_load(args.config)
        path = args.state_dir / "status.json"
        if args.action == "test-notifications":
            test_notifications(config)
            return 0
        if args.action == "status":
            print(path.read_text(), end="")
            return 0
        if args.action == "check":
            issues, _, unknown = collect(config)
            print(json.dumps({"healthy": not issues and not unknown,
                              "issues": issues, "unknown": sorted(unknown)}, indent=2))
            return 2 if issues or unknown else 0
        args.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        with (args.state_dir / "lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            issues, starts, unknown = collect(config)
            run_once(config, path, issues, starts, time.time(),
                     Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
                     lambda level, text: dispatch(config, level, text), unknown)
        return 0
    except (CheckError, OSError, ValueError, TypeError, KeyError) as e:
        print(f"MONITOR HELD: {e if isinstance(e, CheckError) else type(e).__name__}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
