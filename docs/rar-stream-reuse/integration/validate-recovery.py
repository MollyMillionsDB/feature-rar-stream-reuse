#!/usr/bin/env python3
"""Bounded idle-window consumer exit and controlled filesystem-producer restart test."""

import argparse
import json
from pathlib import Path
import re
import subprocess
import sys
import time


class Held(RuntimeError):
    pass


def require(condition, message):
    if not condition:
        raise Held(message)


def command(*args, timeout=10):
    p = subprocess.run(args, text=True, capture_output=True, timeout=timeout)
    if p.returncode:
        # Docker/systemd stderr may be useful for the operator; no inspect environment.
        raise Held(f"{args[0]} {args[1]} exited {p.returncode}: {p.stderr.strip()[:500]}")
    return p.stdout.strip()


def inspect(name):
    fields = "{{.Id}}\t{{json .State}}\t{{json .HostConfig.RestartPolicy}}\t{{json .Mounts}}"
    rows = command("docker", "inspect", "--type", "container", "--format", fields, name)
    id_, state, policy, binds = rows.split("\t")
    return {"id": id_, "state": json.loads(state),
            "policy": json.loads(policy)["Name"], "binds": json.loads(binds)}


def unit(unit, prop):
    return command("systemctl", "show", unit, "-p", prop, "--value")


def decoded(s):
    return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), s)


def mount_table(path):
    rows = []
    for line in Path(path).read_text().splitlines():
        a, b = [v.split() for v in line.split(" - ", 1)]
        rows.append({"id": a[0], "dev": a[2], "root": decoded(a[3]),
                     "target": decoded(a[4]), "opts": a[5].split(","),
                     "type": b[0], "source": decoded(b[1])})
    return rows


def mount_exact(table, path, fstype, fsname):
    rows = [r for r in table if r["target"] == path]
    require(len(rows) == 1 and rows[0]["type"] == fstype
            and rows[0]["source"] == fsname, f"missing or ambiguous expected mount {path}")
    return rows[0]


def inside(path, parent):
    return path == parent or path.startswith(parent.rstrip("/") + "/")


def verify_binding(host, view, expected_root):
    require(host["dev"] == view["dev"] and host["type"] == view["type"]
            and host["source"] == view["source"] and view["root"] == expected_root
            and "ro" in view["opts"], f"stale, wrong or writable consumer bind: {view['target']}")


def started(c):
    return c["id"], c["state"]["StartedAt"], c["state"]["Pid"]


def http_ok(name, url, proxy_host):
    args = ["curl", "--noproxy", "*", "-sS", "-o", "/dev/null", "-w", "%{http_code}", "--max-time", "4"]
    if proxy_host and url == "https://" + proxy_host + "/":
        args += ["--resolve", proxy_host + ":443:127.0.0.1", "-k"]
    p = subprocess.run(args + [url], text=True, capture_output=True, timeout=6)
    return p.returncode == 0 and bool(re.fullmatch(r"[23][0-9][0-9]", p.stdout)), p.stdout


def wait_for(label, fn, seconds):
    deadline = time.monotonic() + seconds
    last = "not ready"
    while time.monotonic() < deadline:
        try:
            result = fn()
            if result:
                return result
        except (Held, OSError, subprocess.SubprocessError, ValueError, KeyError) as e:
            last = str(e)
        time.sleep(2)
    raise Held(f"{label} timed out: {last}")


class Recovery:
    def __init__(self, a):
        self.a = a
        self.consumers = dict((container, service) for service, container in a.consumer)
        self.expect = a.expect
        self.urls = {}
        for name, url in a.http:
            self.urls.setdefault(name, []).append(url)

    def verify_sources(self):
        table = mount_table("/proc/self/mountinfo")
        for path, source in self.a.nfs:
            rows = [r for r in table if r["target"] == path and r["type"] != "autofs"]
            require(len(rows) == 1 and rows[0]["type"] == "nfs4" and rows[0]["source"] == source,
                    "source mount identity changed: " + path)
        for _, _, hostpath, _, fstype, fsname in self.expect:
            mount_exact(table, hostpath, fstype, fsname)
        return table

    def verify_consumer(self, name, check_http=False):
        table = self.verify_sources()
        c = inspect(name)
        require(c["policy"] == "no" and c["state"]["Running"], f"{name} not running under systemd")
        service = self.consumers[name]
        require(unit(service, "ActiveState") == "active" and unit(service, "Restart") == "always",
                f"{service} not active with expected restart policy")
        ns = mount_table(f"/proc/{c['state']['Pid']}/mountinfo")
        for n, target, hostpath, root, fstype, fsname in self.expect:
            if n == name:
                verify_binding(mount_exact(table, hostpath, fstype, fsname),
                               mount_exact(ns, target, fstype, fsname), root)
        if check_http:
            for url in self.urls.get(name, []):
                ok, code = http_ok(name, url, self.a.proxy_host)
                require(ok, f"{name} HTTP probe not ready ({code or 'no response'})")
        return c

    def refuse_unreviewed_consumers(self):
        names = command("docker", "ps", "--format", "{{.Names}}").splitlines()
        for name in names:
            if name in self.consumers or name == self.a.producer:
                continue
            for b in inspect(name)["binds"]:
                src = b.get("Source")
                if b["Type"] == "bind" and src and (inside(src, self.a.producer_mount)
                                                     or inside(self.a.producer_mount, src)):
                    raise Held(f"unreviewed container holds producer view: {name}")

    def verify_producer(self):
        table = self.verify_sources()
        producer = inspect(self.a.producer)
        require(producer["state"]["Running"] and producer["policy"] == "unless-stopped",
                "unexpected producer status or restart policy")
        require(producer["state"].get("Health", {}).get("Status") == "healthy",
                "producer health not ready")
        binds = [b for b in producer["binds"]
                 if b["Type"] == "bind" and b["Source"] == self.a.producer_mount
                 and b["Propagation"] == "rshared"]
        require(len(binds) == 1, "producer output bind missing rshared")
        host = mount_exact(table, self.a.producer_mount, "fuse.rar2fs", "rar2fs")
        namespace = mount_table(f"/proc/{producer['state']['Pid']}/mountinfo")
        views = [r for r in namespace if r["target"] == binds[0]["Destination"]
                 and r["type"] == host["type"] and r["source"] == host["source"]]
        require(len(views) == 1 and views[0]["dev"] == host["dev"]
                and views[0]["root"] == "/", "producer/host mount identity mismatch")
        return producer

    def preflight(self):
        self.verify_producer()
        self.refuse_unreviewed_consumers()
        for name in self.consumers:
            self.verify_consumer(name, check_http=True)
        print("PREFLIGHT PASS: expected NFS/FUSE, consumer binds, units and HTTP", flush=True)

    def external_exit(self, name):
        service = self.consumers[name]
        previous = started(self.verify_consumer(name, check_http=True))
        before = int(unit(service, "NRestarts"))
        print(f"Testing {name}: external SIGTERM; wait for systemd auto-restart", flush=True)
        command("docker", "kill", "--signal", "TERM", name)
        def ready():
            current = self.verify_consumer(name, check_http=True)
            return current if started(current) != previous and int(unit(service, "NRestarts")) > before else None
        after = wait_for(name + " automatic recovery", ready, 100)
        print(f"PASS: {name} automatically recovered, new PID={after['state']['Pid']}, "
              "current read-only mounts and HTTP", flush=True)

    def controlled_restart(self):
        self.verify_sources()
        self.refuse_unreviewed_consumers()
        previous = started(self.verify_producer())
        print("Stopping reviewed consumers before controlled producer restart", flush=True)
        command("systemctl", "stop", *self.consumers.values(), timeout=120)
        for name in self.consumers:
            require(not inspect(name)["state"]["Running"], f"consumer still running: {name}")
        self.verify_sources()
        print(f"Restarting only {self.a.producer}", flush=True)
        command("docker", "restart", "--timeout", "30", self.a.producer, timeout=90)
        def producer_ready():
            cur = self.verify_producer()
            return cur if started(cur) != previous else None
        wait_for("producer mount and health", producer_ready, 100)
        print("Producer ready; start both managed consumers", flush=True)
        command("systemctl", "start", *self.consumers.values(), timeout=210)
        for name in self.consumers:
            wait_for(name + " readiness", lambda: self.verify_consumer(name, check_http=True), 100)
        print("PASS: controlled producer restart; both consumer binds match current mounts and HTTP", flush=True)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--consumer", nargs=2, action="append", required=True, metavar=("UNIT", "CONTAINER"))
    p.add_argument("--expect", nargs=6, action="append", required=True,
                   metavar=("CONTAINER", "DEST", "HOST_MOUNT", "ROOT", "TYPE", "SOURCE"))
    p.add_argument("--nfs", nargs=2, action="append", required=True, metavar=("MOUNT", "SOURCE"))
    p.add_argument("--http", nargs=2, action="append", default=[], metavar=("CONTAINER", "URL"))
    p.add_argument("--proxy-host")
    p.add_argument("--producer", required=True)
    p.add_argument("--producer-mount", required=True)
    p.add_argument("--confirm-idle", action="store_true", required=True)
    a = p.parse_args()
    require(len(a.consumer) == 2 and len({x[0] for x in a.consumer}) == 2
            and len({x[1] for x in a.consumer}) == 2, "exactly two distinct consumers required")
    r = Recovery(a)
    for name in r.consumers:
        require(any(row[0] == name for row in a.expect) and r.urls.get(name),
                f"missing mount or HTTP probes for {name}")
    require(a.producer not in r.consumers and any(row[2] == a.producer_mount and row[4:6] == ["fuse.rar2fs", "rar2fs"] for row in a.expect),
            "producer mount must be an expected rar2fs consumer source")
    try:
        r.preflight()
        for name in r.consumers:
            r.external_exit(name)
        r.controlled_restart()
    except (Held, OSError, subprocess.SubprocessError, ValueError, KeyError, KeyboardInterrupt) as e:
        print(f"RECOVERY TEST HELD: {e}", file=sys.stderr, flush=True)
        print("Do not force unmount or retry repeatedly. Inspect named units, containers and actual mounts. "
              "If consumers were stopped, start their units only after the expected producer mounts are verified.",
              file=sys.stderr, flush=True)
        return 2
    print("RECOVERY PASS: external graceful consumer termination and controlled producer restart; "
          "not abrupt reader death, live NFS loss, or cold boot.", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
