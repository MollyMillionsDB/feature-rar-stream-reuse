#!/usr/bin/env python3
"""Guarded host installer for the reviewed sibling-bind Docker topology.

Prepare and verify without changing live services or remote data. Apply requires
an explicit, verified manifest and exclusive writer maintenance window.
No private host configuration is committed in this project.
"""

import argparse
import collections
import copy
import fcntl
import hashlib
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import time
import urllib.request
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
WHEEL_NAME = "rarfile-4.5-py3-none-any.whl"
WHEEL_HASH = "c74341f4b9a3a3ebb35ef396d59daf059eb028f34995a7162950a41d97b84de9"
RUNTIME_FILES = ("mount.py", "route.py", "publish.py", "completion.py", "reconcile.py")


class Held(RuntimeError):
    """Stop instead of guessing through an unexpected live state."""


def need(condition, message):
    if not condition:
        raise Held(message)


def command(*args, capture=False, cwd=None, timeout=180, check=True):
    return subprocess.run(
        list(map(str, args)),
        text=True,
        check=check,
        cwd=cwd,
        stdout=subprocess.PIPE if capture else None,
        stderr=subprocess.PIPE if capture else None,
        timeout=timeout,
    )


def output(*args, **kw):
    return command(*args, capture=True, **kw).stdout.strip()


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def write(path, content, mode=0o600):
    tmp = path.with_name(path.name + ".new")
    need(not os.path.lexists(tmp), f"unexpected temporary file: {tmp}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        os.fchmod(f.fileno(), mode)
        f.write(content)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def write_json(path, value, mode=0o600):
    write(path, json.dumps(value, indent=2) + "\n", mode)


def load(path):
    return json.loads(path.read_text())


def exact_dir(path):
    need(
        path.is_dir() and path.resolve(strict=True) == path,
        f"not a canonical directory: {path}",
    )


def exact_file(path):
    need(
        path.is_file() and path.resolve(strict=True) == path,
        f"not a canonical regular file: {path}",
    )


def mount_entries(path, text=None):
    if text is None:
        text = Path("/proc/self/mountinfo").read_text()
    result = []
    for line in text.splitlines():
        left, right = line.split(" - ", 1)
        a, b = left.split(), right.split()
        name = re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), a[4])
        if name == str(path):
            result.append((b[0], b[1], a[5].split(",")))
    return result


def data_mount(path, fs, identity):
    rows = [r for r in mount_entries(path) if r[0] != "autofs"]
    need(
        len(rows) == 1 and rows[0][:2] == (fs, identity),
        f"unexpected mounted data source at {path}: {rows}",
    )


def fuse_ready(path, fsname):
    rows = mount_entries(path)
    return (
        len(rows) == 1
        and rows[0][0] in ("fuse", "fuse.rar2fs")
        and rows[0][1] == fsname
        and (fsname != "rar-stream-reuse" or "ro" in rows[0][2])
    )


def safe_path(value):
    need(
        isinstance(value, str) and re.fullmatch(r"/[A-Za-z0-9_./-]+", value),
        "expected a simple absolute path",
    )
    path = Path(value)
    need(path != Path("/") and ".." not in path.parts, "unsafe path")
    return path


def safe_relative(value):
    need(
        isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_./-]+", value),
        "unsafe relative path",
    )
    path = Path(value)
    need(
        not path.is_absolute() and ".." not in path.parts and path != Path("."),
        "unsafe relative path",
    )
    return path


def safe_name(value):
    need(
        isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_.-]+", value),
        "unsafe service/container name",
    )
    return value


def compose_block(original, old_source, target, new_mounts):
    """Change one reviewed long-form bind only; preserve unrelated YAML/comments."""
    lines = original.splitlines(keepends=True)
    matches = []
    for start, line in enumerate(lines):
        match = re.fullmatch(r"( +)- type: bind\s*\n?", line)
        if not match:
            continue
        indent = match[1]
        end = start + 1
        while end < len(lines):
            current = lines[end]
            if not current.strip() or current.lstrip().startswith("#"):
                break
            if len(current) - len(current.lstrip(" ")) <= len(indent):
                break
            end += 1
        block = "".join(lines[start:end])
        if re.search(
            r"^\s*source:\s*" + re.escape(str(old_source)) + r"\s*$", block, re.M
        ) and re.search(r"^\s*target:\s*" + re.escape(target) + r"\s*$", block, re.M):
            matches.append((start, end, indent))
    need(
        len(matches) == 1,
        "original library bind is not the expected unique long-form block",
    )
    start, end, indent = matches[0]
    new = []
    for src, dst in new_mounts:
        new.extend(
            [
                f"{indent}- type: bind\n",
                f"{indent}  source: {json.dumps(str(src))}\n",
                f"{indent}  target: {json.dumps(dst)}\n",
                f"{indent}  read_only: true\n",
                f"{indent}  bind:\n",
                f"{indent}    create_host_path: false\n",
            ]
        )
    return "".join(lines[:start] + new + lines[end:])


def validate_compose(before, after, service, old_source, target, new_mounts):
    a, b = copy.deepcopy(before), copy.deepcopy(after)
    va = a["services"][service].pop("volumes")
    vb = b["services"][service].pop("volumes")
    need(a == b, "proposed Compose changes unrelated configuration")
    olds = [v for v in va if v["target"] == target]
    need(
        len(olds) == 1
        and olds[0]["type"] == "bind"
        and olds[0]["source"] == str(old_source),
        "original Compose library bind differs from reviewed setup",
    )
    keep = [v for v in va if v["target"] != target]
    expected = {dst: str(src) for src, dst in new_mounts}
    added = [v for v in vb if v["target"] in expected]
    need(len(added) == len(expected), "missing or duplicate sibling bind")
    need(
        [v for v in vb if v["target"] not in expected] == keep,
        "proposed Compose changes unrelated bind mounts",
    )
    for v in added:
        need(
            v["type"] == "bind"
            and v["source"] == expected[v["target"]]
            and v.get("read_only") is True
            and v.get("bind", {}).get("create_host_path") is False,
            "candidate bind lacks expected scope/read-only/create-host-path guard",
        )


class Installation:
    def __init__(self, config):
        self.c = config
        self.d = safe_path(config["deployment_dir"])
        self.runtime = self.d / "runtime"
        self.host_mount = safe_path(config["host_data_mount"])
        self.downloads = safe_path(config["host_downloads"])
        self.container_downloads = safe_path(config["container_downloads"])
        self.rel = safe_relative(config["publication_relative"])
        self.server = self.downloads / self.rel
        self.remote = self.container_downloads / self.rel
        self.stage = self.remote.parent / ".server-staging"
        self.sources = [
            self.container_downloads / safe_relative(p)
            for p in config["completion_roots"]
        ]
        need(len(set(self.sources)) == 2, "expected two distinct completion roots")
        self.excluded = config.get("excluded_legacy_names", [])
        need(
            isinstance(self.excluded, list)
            and all(
                isinstance(name, str)
                and name
                and name not in (".", "..", "uncompressed", "compressed")
                and "/" not in name
                and "\x00" not in name
                for name in self.excluded
            )
            and len(set(self.excluded)) == len(self.excluded),
            "exclusions must be unique exact legacy directory names, not reserved names",
        )
        self.views = safe_path(config["view_parent"])
        self.view = self.views / "switch-compressed"
        self.stored_mount = safe_path(config["stored_mount"])
        self.stored_parent = safe_path(config["stored_library_parent"])
        self.compose = safe_path(config["consumer_compose"])
        self.consumer = safe_name(config["consumer_container"])
        self.consumer_service = safe_name(config["consumer_service"])
        self.unit = safe_name(config["consumer_unit"])
        self.reader_unit = safe_name(config["reader_unit"])
        self.reader = safe_name(config["reader_container"])
        self.publisher = safe_name(config["publisher_container"])
        self.scripts = safe_path(config["publisher_scripts"])
        self.remote_scripts = safe_path(config["container_scripts"])
        self.hook = self.scripts / safe_name(config["hook_filename"])
        self.hook_log = safe_name(config["hook_log_filename"])
        self.hook_dir = self.scripts / "rar-stream"
        self.lock = self.scripts / "rar-stream.lock"
        self.hook_env = self.scripts / "rar-stream-hook.env"
        self.dropin = (
            Path("/etc/systemd/system")
            / (self.unit + ".d")
            / "60-rar-stream-reuse.conf"
        )
        self.unit_file = Path("/etc/systemd/system") / self.reader_unit
        self.state = self.d / "state.json"
        self.manifest = self.d / "verified.json"
        self.uid, self.gid = int(config["uid"]), int(config["gid"])
        need(
            self.uid > 0
            and self.gid > 0
            and self.uid == config["uid"]
            and self.gid == config["gid"],
            "invalid reader identity",
        )
        self.tag = config["candidate_image"]
        self.image = config["candidate_image_id"]
        self.new_tag = config["deployment_image"]
        need(
            re.fullmatch(r"sha256:[0-9a-f]{64}", self.image),
            "image content ID required",
        )
        self.target = str(safe_path(config["library_target"]))
        self.binds = [
            (self.stored_parent / "uncompressed", self.target + "/uncompressed"),
            (self.view, self.target + "/compressed"),
        ]
        self.app_state = [safe_path(p) for p in config["consumer_state_paths"]]
        need(
            self.app_state
            and len(set(self.app_state)) == len(self.app_state)
            and all(p.parent == self.compose.parent for p in self.app_state),
            "application backup paths must be distinct immediate local Compose children",
        )
        need(
            config["data_type"] == "nfs4" and config["serialized_rename"] is True,
            "this installer requires reviewed NFS4 and exclusive writer authorization",
        )
        need(
            self.host_mount in self.downloads.parents
            and self.stored_mount in self.stored_parent.parents,
            "unexpected host mount layout",
        )
        need(
            self.d.parent != self.compose.parent and self.d.parent.is_dir(),
            "invalid deployment location",
        )
        need(
            self.server != self.views
            and self.server not in self.views.parents
            and self.views not in self.server.parents,
            "source and view must be disjoint",
        )
        for value in (
            config["host_data_id"],
            config["container_data_id"],
            config["reader_data_id"],
        ):
            need(
                isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_.:/-]+", value),
                "invalid NFS identity",
            )

    def save_state(self, **updates):
        value = load(self.state) if self.state.exists() else {}
        value.update(updates)
        write_json(self.state, value)

    def state_is(self, *phases):
        need(
            load(self.state).get("phase") in phases,
            f"expected state {', '.join(phases)}",
        )

    def inspect(self, container):
        return json.loads(output("docker", "inspect", container))[0]

    def image_check(self, tag=None):
        need(
            output("docker", "image", "inspect", tag or self.tag, "--format", "{{.Id}}")
            == self.image,
            "tested local reader image identity changed or absent",
        )

    def host_data(self):
        exact_dir(self.downloads)
        data_mount(self.host_mount, self.c["data_type"], self.c["host_data_id"])
        exact_dir(self.server)
        need(
            self.server.stat().st_dev == self.downloads.stat().st_dev,
            "nested/unexpected publication filesystem",
        )

    def cleanup_job(self):
        """Stop only a recorded, unique installer one-shot; never race rollback."""
        job = load(self.state).get("active_job")
        if not job:
            return
        need(
            re.fullmatch(r"rar-stream-installer-[0-9a-f]{32}", job),
            "invalid recorded installer container name",
        )

        def listed():
            names = output(
                "docker",
                "container",
                "ls",
                "-a",
                "--filter",
                f"name=^/{job}$",
                "--format",
                "{{.Names}}",
            ).splitlines()
            need(names in ([], [job]), "unexpected installer container lookup")
            return bool(names)

        if listed():
            command("docker", "stop", "--timeout", "15", job, check=False)
            if listed():
                command("docker", "container", "rm", job, check=False)
            need(not listed(), f"installer job remains: {job}; stop before rollback")
        self.save_state(active_job=None)

    def docker_run(
        self,
        script,
        args,
        *,
        writable=False,
        manifest=None,
        extra=(),
        timeout=180,
        progress=False,
        check=True,
    ):
        # After cutover, use the permanent alias; preparation uses the
        # exact candidate image previously verified by the Docker smoke test.
        tag = (
            self.new_tag
            if load(self.state).get("phase") in ("applied", "accepted")
            else self.tag
        )
        self.image_check(tag)
        self.cleanup_job()
        job = "rar-stream-installer-" + uuid.uuid4().hex
        cli = [
            "docker",
            "run",
            "--rm",
            "--name",
            job,
            "--pull",
            "never",
            "--network",
            "none",
            "--read-only",
            "--user",
            f"{self.uid}:{self.gid}",
            "--cpus",
            "1",
            "--memory",
            "512m",
            "--pids-limit",
            "64",
            "--tmpfs",
            "/tmp:rw,nosuid,nodev,size=32m,mode=1777",
            "--mount",
            f"type=bind,source={self.downloads},target={self.container_downloads}"
            + ("" if writable else ",readonly"),
            "--mount",
            f"type=bind,source={self.runtime},target=/installer,readonly",
        ]
        if writable:
            cli += ["--mount", f"type=bind,source={self.lock},target=/publication-lock"]
        if manifest:
            cli += [
                "--mount",
                f"type=bind,source={manifest},target=/manifest.json,readonly",
            ]
        cli += list(extra)
        # Persist the exact job name before launch. Even if the Docker CLI
        # is interrupted, rollback must not proceed while a writer can run.
        self.save_state(active_job=job)
        try:
            return subprocess.run(
                list(
                    map(str, [*cli, "--entrypoint", "python", tag, "-B", script, *args])
                ),
                text=True,
                check=check,
                stdout=subprocess.PIPE,
                stderr=None if progress else subprocess.PIPE,
                timeout=timeout,
            )
        finally:
            self.cleanup_job()

    def reconcile(self, action, manifest=None):
        writable = action in ("apply", "rollback", "finalize")
        args = [
            "--server",
            self.remote,
            "--stage",
            self.stage,
            "--lock",
            "/publication-lock",
            "--data-mount",
            self.container_downloads,
            "--data-type",
            self.c["data_type"],
            "--data-id",
            self.c["container_data_id"],
            "--serialized-rename",
        ]
        for source in self.sources:
            args += ["--source", source]
        for name in self.excluded:
            args += ["--exclude-legacy", name]
        args += [action]
        if manifest:
            args += ["/manifest.json"]
        return self.docker_run(
            "/installer/reconcile.py",
            args,
            writable=writable,
            manifest=manifest,
            timeout=24 * 3600 if action == "verify" else 600,
            progress=action in ("verify", "check", "apply", "rollback", "finalize"),
            check=action != "plan",
        )

    def config_json(self, path):
        return json.loads(
            output(
                "docker",
                "compose",
                "--project-directory",
                self.compose.parent,
                "-f",
                path,
                "config",
                "--format",
                "json",
                cwd=self.compose.parent,
            )
        )

    def preflight(self):
        self.host_data()
        self.image_check()
        exact_file(self.compose)
        exact_file(self.hook)
        exact_dir(self.scripts)
        need(
            command(
                "docker", "image", "inspect", self.new_tag, capture=True, check=False
            ).returncode
            != 0,
            "deployment image tag already exists",
        )
        need(
            command(
                "docker", "container", "inspect", self.reader, capture=True, check=False
            ).returncode
            != 0,
            "reader container name already exists",
        )
        settings = load(self.scripts.parent / "settings.json")
        need(
            settings.get("script-torrent-done-enabled") is True
            and settings.get("script-torrent-done-filename")
            == str(self.remote_scripts / self.hook.name),
            "Transmission completion hook setting differs from reviewed baseline",
        )
        need(
            not any(
                os.path.lexists(p)
                for p in (
                    self.unit_file,
                    self.dropin,
                    self.hook_dir,
                    self.hook_env,
                    self.lock,
                )
            ),
            "existing installer unit, hook package or lock; inspect before proceeding",
        )
        for p in self.app_state:
            exact_dir(p)
            need(
                output("findmnt", "-rn", "-T", p, "-o", "FSTYPE")
                in ("ext4", "xfs", "btrfs"),
                f"application backup must be on local storage: {p}",
            )
            need(
                not any(
                    line.split()[4].startswith(str(p) + "/")
                    for line in Path("/proc/self/mountinfo").read_text().splitlines()
                ),
                f"nested mount in application state: {p}",
            )
        need(
            output("systemctl", "is-active", self.unit) == "active",
            "consumer startup unit is not active",
        )
        need(fuse_ready(self.stored_mount, "rar2fs"), "existing rar2fs mount not ready")
        for container in (self.consumer, self.publisher):
            need(
                self.inspect(container)["State"]["Running"], f"{container} not running"
            )
        consumer = self.inspect(self.consumer)
        mounts = {m["Destination"]: m for m in consumer["Mounts"]}
        need(
            mounts.get(self.target, {}).get("Source") == str(self.stored_parent),
            "live consumer library mount is not baseline",
        )
        need(
            all(
                str(p) in {m["Source"] for m in mounts.values()} for p in self.app_state
            ),
            "application backup paths are not actual consumer bind sources",
        )
        need(
            consumer["HostConfig"]["RestartPolicy"]["Name"] in ("no", ""),
            "consumer must be managed by its startup unit, not Docker restart policy",
        )
        publisher = {
            m["Destination"]: m for m in self.inspect(self.publisher)["Mounts"]
        }
        need(
            publisher.get(str(self.container_downloads), {}).get("Source")
            == str(self.downloads),
            "publisher source bind differs from reviewed setup",
        )
        need(
            any(
                self.scripts
                == Path(m["Source"]) / self.remote_scripts.relative_to(Path(dst))
                for dst, m in publisher.items()
                if Path(dst) in self.remote_scripts.parents
                or Path(dst) == self.remote_scripts
            ),
            "publisher scripts mapping differs from reviewed setup",
        )
        need(
            output(
                "docker",
                "exec",
                "--user",
                f"{self.uid}:{self.gid}",
                self.publisher,
                "python3",
                "-c",
                "import os; print(f'{os.getuid()}:{os.getgid()}')",
            )
            == f"{self.uid}:{self.gid}",
            "publisher runtime identity mismatch",
        )
        if self.views.exists():
            exact_dir(self.views)
            need(not mount_entries(self.view), "existing compressed mount")
            need(not any(self.views.iterdir()), "unexpected files in view parent")
        parent = self.views if self.views.exists() else self.views.parent
        need(
            "shared"
            in output("findmnt", "-rn", "-T", parent, "-o", "PROPAGATION").split(","),
            "view parent must reside on a shared mount",
        )
        service_commands = output(
            "systemctl", "show", self.unit, "-p", "ExecStart", "-p", "ExecStop"
        )
        need(
            f"docker wait {self.consumer}" in service_commands
            and f"docker stop {self.consumer}" in service_commands,
            "consumer service does not manage the expected container",
        )
        need(
            not output("systemctl", "show", self.unit, "-p", "DropInPaths", "--value"),
            "existing consumer unit drop-ins require manual review",
        )

    def fetch_wheel(self):
        destination = self.runtime / WHEEL_NAME
        if destination.exists():
            need(sha(destination) == WHEEL_HASH, "cached wheel checksum mismatch")
            return
        with urllib.request.urlopen(
            "https://pypi.org/pypi/rarfile/4.5/json", timeout=30
        ) as resp:
            meta = json.load(resp)
        url = next(
            item["url"]
            for item in meta["urls"]
            if item["filename"] == WHEEL_NAME
            and item["digests"]["sha256"] == WHEEL_HASH
        )
        with urllib.request.urlopen(url, timeout=30) as resp:
            data = resp.read(1024 * 1024)
        need(hashlib.sha256(data).hexdigest() == WHEEL_HASH, "wheel checksum mismatch")
        destination.write_bytes(data)
        destination.chmod(0o644)

    def render(self):
        # Private generated Compose files remain root-readable only.
        original = self.compose.read_text()
        candidate = self.d / "consumer.new.yml"
        write(
            candidate,
            compose_block(original, self.stored_parent, self.target, self.binds),
        )
        validate_compose(
            self.config_json(self.compose),
            self.config_json(candidate),
            self.consumer_service,
            self.stored_parent,
            self.target,
            self.binds,
        )
        reader_compose = (HERE / "reader-compose.yaml").read_text()
        need(
            reader_compose.count("  reader:\n") == 1, "reader Compose template changed"
        )
        write(
            self.d / "reader-compose.yaml",
            reader_compose.replace(
                "  reader:\n", f"  reader:\n    container_name: {self.reader}\n"
            ),
        )
        env = {
            "RAR_STREAM_IMAGE": self.new_tag,
            "RAR_STREAM_UID": self.uid,
            "RAR_STREAM_GID": self.gid,
            "RAR_STREAM_PUBLICATION": self.server,
            "RAR_STREAM_VIEWS": self.views,
            "RAR_STREAM_SOURCE_FSTYPES": self.c["data_type"],
            "RAR_STREAM_SOURCE_ID": self.c["reader_data_id"],
        }
        write(
            self.d / "reader.env",
            "".join(f"{key}={value}\n" for key, value in env.items()),
        )
        host_command = f"/usr/bin/python3 {self.d}/cutover.py --deployment {self.d}"
        write(
            self.d / "reader.service",
            f"""[Unit]
Description=Guarded compressed archive FUSE reader
Requires=docker.service
After=docker.service network-online.target
Wants=network-online.target
RequiresMountsFor={self.host_mount}

[Service]
Type=simple
Restart=no
TimeoutStartSec=180
TimeoutStopSec=60
ExecStartPre={host_command} reader-start
ExecStart=/usr/bin/docker wait {self.reader}
ExecStop={host_command} reader-stop

[Install]
WantedBy=multi-user.target
""",
        )
        write(
            self.d / "consumer.dropin.conf",
            f"""[Unit]
BindsTo={self.reader_unit}
After={self.reader_unit}
PartOf={self.reader_unit}

[Service]
ExecStartPre=
ExecStartPre={host_command} consumer-wait
ExecStartPre=/usr/bin/docker compose -f {self.compose} up -d --force-recreate
""",
        )
        # Validate reader Compose interpolation now, without creating any mounts.
        self.reader_compose("config", "--quiet")
        write(
            self.d / "hook.sh", (HERE / "completion-hook.sh.example").read_text(), 0o755
        )
        hook_env = {
            "RAR_STREAM_HOOK_DIR": self.remote_scripts / "rar-stream",
            "PUBLICATION_ROOT": self.remote,
            "STAGING_ROOT": self.stage,
            "LOCK_FILE": self.remote_scripts / "rar-stream.lock",
            "HOOK_LOG": self.remote_scripts / self.hook_log,
            "DATA_MOUNT": self.container_downloads,
            "DATA_TYPE": self.c["data_type"],
            "DATA_ID": self.c["container_data_id"],
            "COMPLETED_ROOT_A": self.sources[0],
            "COMPLETED_ROOT_B": self.sources[1],
            "SERIALIZED_RENAME": 1,
            "COMPLETION_RPC": "http://127.0.0.1:9091/transmission/rpc",
        }
        write(
            self.d / "hook.env",
            "".join(
                f"{key}={shlex.quote(str(value))}\n" for key, value in hook_env.items()
            ),
            0o644,
        )

    def probe_source(self):
        # Inspect actual subdirectory bind identities using the same tested image.
        script = (
            "from pathlib import Path; import sys,json; sys.path.insert(0,'/installer'); "
            "from mount import mounts_at; "
            "print(json.dumps([mounts_at(Path(sys.argv[1])),mounts_at(Path('/source'))]))"
        )
        result = self.docker_run(
            "-c",
            [script, self.container_downloads],
            extra=(
                "--mount",
                f"type=bind,source={self.server},target=/source,readonly",
            ),
        )
        actual = json.loads(result.stdout)
        print("NFS bind identities:", actual)
        for entries, identity in zip(
            actual, (self.c["container_data_id"], self.c["reader_data_id"])
        ):
            need(
                len(entries) == 1
                and entries[0][:2] == [self.c["data_type"], identity]
                and "ro" in entries[0][2],
                "unexpected read-only NFS bind identity",
            )

    def prepare(self):
        # A failed plan can be regenerated without touching production.
        if self.d.exists():
            self.state_is("prepared", "verified")
            need(
                load(self.d / "config.json") == self.c,
                "existing preparation uses different configuration",
            )
            need(
                (self.d / "cutover.py").read_bytes() == Path(__file__).read_bytes(),
                "preparation uses different installer revision",
            )
        else:
            self.d.mkdir(mode=0o700)
            self.runtime.mkdir(mode=0o755)
            write_json(self.d / "config.json", self.c)
            for name in RUNTIME_FILES:
                shutil.copyfile(HERE / name, self.runtime / name)
                (self.runtime / name).chmod(0o644)
            shutil.copyfile(__file__, self.d / "cutover.py")
            (self.d / "cutover.py").chmod(0o700)
            self.save_state(phase="prepared")
        self.preflight()
        self.render()
        self.fetch_wheel()
        self.probe_source()
        result = self.reconcile("plan")
        need(
            bool(result.stdout), result.stderr or "manifest plan failed without output"
        )
        value = json.loads(result.stdout)
        write_json(self.d / "plan.json", value, 0o644)
        self.save_state(
            phase="prepared", compose_hash=sha(self.compose), hook_hash=sha(self.hook)
        )
        print(
            "PLAN:",
            dict(
                collections.Counter(
                    (r["kind"] + ":" + r["route"]) for r in value["rows"]
                )
            ),
        )
        for name in value["excluded"]:
            print("excluded (retained in place):", name)
        for row in value["rows"]:
            print(
                row["kind"],
                row["route"],
                row["name"],
                ("— " + row["reason"]) if row["route"] == "hold" else "",
            )
        need(
            result.returncode == 0, "manifest contains holds; no migration can proceed"
        )
        print("Prepared without production changes. Review plan, then verify.")

    def verify(self):
        self.state_is("prepared")
        self.host_data()
        # Output is captured privately by the local runner; no archive payload written.
        result = self.reconcile("verify", self.d / "plan.json")
        if result.stderr:
            print(result.stderr, end="")
        value = json.loads(result.stdout)
        need(value["verified"] is True, "recovery verification did not pass")
        write_json(self.manifest, value, 0o644)
        self.save_state(phase="verified", manifest_hash=sha(self.manifest))
        print("RECOVERY VERIFICATION PASSED; no production changes.")

    def reader_compose(self, *args):
        return command(
            "docker",
            "compose",
            "--project-name",
            self.reader,
            "--project-directory",
            self.d,
            "--env-file",
            self.d / "reader.env",
            "-f",
            self.d / "reader-compose.yaml",
            *args,
        )

    def reader_start(self):
        self.host_data()
        self.image_check(self.new_tag)
        need(
            not mount_entries(self.view)
            and self.view.is_dir()
            and not any(self.view.iterdir()),
            "compressed mountpoint already occupied",
        )
        self.reader_compose("up", "-d", "--force-recreate")
        try:
            for _ in range(90):
                if fuse_ready(self.view, "rar-stream-reuse"):
                    command(
                        "docker",
                        "exec",
                        self.reader,
                        "python",
                        "/app/docs/rar-stream-reuse/integration/mount.py",
                        "check",
                    )
                    return
                if not self.inspect(self.reader)["State"]["Running"]:
                    raise Held("reader container exited before mount readiness")
                time.sleep(1)
            raise Held("reader mount readiness timeout")
        except Exception:
            self.reader_stop()
            raise

    def reader_stop(self):
        rows = mount_entries(self.view)
        if rows:
            need(
                fuse_ready(self.view, "rar-stream-reuse"),
                "refusing to unmount unexpected filesystem",
            )
            command(
                "docker",
                "exec",
                self.reader,
                "python",
                "/app/docs/rar-stream-reuse/integration/mount.py",
                "stop",
            )
            need(
                not mount_entries(self.view),
                "reader mount remains; manual recovery required",
            )
        self.reader_compose("down", "--timeout", "20")

    def consumer_wait(self):
        for _ in range(120):
            if (
                fuse_ready(self.stored_mount, "rar2fs")
                and fuse_ready(self.view, "rar-stream-reuse")
                and all(path.is_dir() for path, _ in self.binds)
            ):
                return
            time.sleep(1)
        raise Held("both real FUSE mounts and scoped directories must be ready")

    def backup(self):
        backup = self.d / "backup"
        backup.mkdir(mode=0o700)
        for p, name in [(self.compose, "consumer.yml"), (self.hook, "hook.sh")]:
            shutil.copy2(p, backup / name)
            v = p.stat()
            write_json(
                backup / (name + ".stat"),
                {"uid": v.st_uid, "gid": v.st_gid, "mode": stat.S_IMODE(v.st_mode)},
            )
        command(
            "tar",
            "--acls",
            "--xattrs",
            "--numeric-owner",
            "--one-file-system",
            "-C",
            "/",
            "-cpf",
            backup / "consumer-state.tar",
            *[str(p).lstrip("/") for p in self.app_state],
            timeout=600,
        )
        need(
            (backup / "consumer-state.tar").stat().st_size > 0,
            "empty application backup",
        )
        command("tar", "-tf", backup / "consumer-state.tar", capture=True, timeout=600)
        self.save_state(backed_up=True)

    def restore(self, name, target):
        backup = self.d / "backup"
        metadata = load(backup / (name + ".stat"))
        write(target, (backup / name).read_text(), metadata["mode"])
        os.chown(target, metadata["uid"], metadata["gid"])

    def restore_app(self):
        backup = self.d / "backup"
        for p in self.app_state:
            exact_dir(p)
            failed = backup / ("failed-" + p.name)
            need(
                not os.path.lexists(failed) and p.stat().st_dev == backup.stat().st_dev,
                "cannot preserve current application state for safe restore",
            )
        for p in self.app_state:
            os.rename(p, backup / ("failed-" + p.name))
        command(
            "tar",
            "--acls",
            "--xattrs",
            "--numeric-owner",
            "-C",
            "/",
            "-xpf",
            backup / "consumer-state.tar",
            timeout=600,
        )

    def stop_clients(self):
        command("systemctl", "stop", self.unit)
        need(
            not self.inspect(self.consumer)["State"]["Running"],
            "consumer is still running",
        )
        if self.inspect(self.publisher)["State"]["Running"]:
            command("docker", "stop", "--timeout", "30", self.publisher)
        need(
            not self.inspect(self.publisher)["State"]["Running"],
            "publisher still running",
        )

    def create_hook(self):
        self.hook_dir.mkdir(mode=0o755)
        for name in ("publish.py", "mount.py", "route.py", "completion.py", WHEEL_NAME):
            shutil.copyfile(self.runtime / name, self.hook_dir / name)
            (self.hook_dir / name).chmod(0o644)
        write(self.hook_env, (self.d / "hook.env").read_text(), 0o644)
        with self.lock.open("x"):
            pass
        self.lock.chmod(0o660)
        os.chown(self.lock, self.uid, self.gid)

    def create_publication(self):
        code = (
            "import sys; from pathlib import Path; sys.path.insert(0,'/installer'); "
            "from mount import check_source; from publish import layout; "
            "server,stage,root=map(Path,sys.argv[1:4]);check_source(server,root,[sys.argv[4]],sys.argv[5]);"
            "roots=layout(server,stage,allow_missing=True);"
            "paths=[stage,*roots.values()];"
            "assert all(not p.exists() or not any(p.iterdir()) for p in paths);"
            "[(p.mkdir(mode=0o2775),p.chmod(0o2775)) for p in paths if not p.exists()];"
            "layout(server,stage)"
        )
        self.docker_run(
            "-c",
            [
                code,
                self.remote,
                self.stage,
                self.container_downloads,
                self.c["data_type"],
                self.c["container_data_id"],
            ],
            writable=True,
        )

    def check_consumer(self):
        live = self.inspect(self.consumer)
        need(live["State"]["Running"], "consumer not running")
        mounts = {m["Destination"]: m for m in live["Mounts"]}
        need(self.target not in mounts, "old broad library bind remains")
        for path, target in self.binds:
            need(
                mounts.get(target, {}).get("Source") == str(path)
                and mounts[target]["RW"] is False,
                f"consumer bind not as planned: {target}",
            )
        info = output("docker", "exec", self.consumer, "cat", "/proc/self/mountinfo")
        for (_, target), required in zip(self.binds, ("rar2fs", "rar-stream-reuse")):
            need(
                any(
                    row[1] == required and "ro" in row[2]
                    for row in mount_entries(target, info)
                ),
                f"consumer has wrong mounted filesystem at {target}",
            )
        command(
            "docker",
            "exec",
            "--user",
            f"{self.uid}:{self.gid}",
            self.consumer,
            "sh",
            "-c",
            'test -r "$1" && test -r "$2"',
            "sh",
            self.binds[0][1],
            self.binds[1][1],
        )

    def apply(self):
        self.state_is("verified")
        self.preflight()
        state = load(self.state)
        need(
            sha(self.compose) == state["compose_hash"]
            and sha(self.hook) == state["hook_hash"]
            and sha(self.manifest) == state["manifest_hash"],
            "configuration/verified manifest changed",
        )
        # No production modifications before this point. Withdraw old writers.
        self.save_state(
            phase="applying", migration_started=False, app_may_have_started=False
        )
        try:
            print("Stopping consumer and completion publisher...", flush=True)
            self.stop_clients()
            print(
                "Rechecking verified manifest identities (no archive reads)...",
                flush=True,
            )
            print(self.reconcile("check", self.manifest).stdout, end="")
            print("Backing up local application state...", flush=True)
            self.backup()
            self.create_hook()
            self.create_publication()
            print("Publishing reviewed groups...", flush=True)
            self.save_state(migration_started=True)
            print(self.reconcile("apply", self.manifest).stdout, end="")
            # All data moves are now verified before changing live configuration.
            if not self.views.exists():
                self.views.mkdir(mode=0o755)
            self.view.mkdir(mode=0o755)
            os.chown(self.view, self.uid, self.gid)
            tag_check = command(
                "docker", "image", "inspect", self.new_tag, capture=True, check=False
            )
            need(tag_check.returncode != 0, "deployment image tag already exists")
            command("docker", "tag", self.image, self.new_tag)
            self.save_state(tag_created=True)
            write(self.hook, (self.d / "hook.sh").read_text(), 0o755)
            old_mode = load(self.d / "backup/hook.sh.stat")
            os.chown(self.hook, old_mode["uid"], old_mode["gid"])
            write(
                self.compose,
                (self.d / "consumer.new.yml").read_text(),
                load(self.d / "backup/consumer.yml.stat")["mode"],
            )
            old_mode = load(self.d / "backup/consumer.yml.stat")
            os.chown(self.compose, old_mode["uid"], old_mode["gid"])
            write(self.unit_file, (self.d / "reader.service").read_text(), 0o644)
            self.dropin.parent.mkdir(exist_ok=True)
            write(self.dropin, (self.d / "consumer.dropin.conf").read_text(), 0o644)
            command("systemctl", "daemon-reload")
            command("systemd-analyze", "verify", self.unit_file, timeout=120)
            command("systemctl", "start", self.reader_unit)
            self.save_state(app_may_have_started=True)
            command("systemctl", "start", self.unit, timeout=240)
            self.check_consumer()
            command("systemctl", "enable", self.reader_unit)
            command("docker", "start", self.publisher)
            self.save_state(phase="applied")
            print(
                "CUTOVER APPLIED. Validate the existing single library; accept only after functional tests."
            )
        except (Exception, KeyboardInterrupt) as error:
            print(
                f"CUTOVER FAILED: {type(error).__name__}: {error}; attempting guarded rollback",
                file=sys.stderr,
                flush=True,
            )
            try:
                self.rollback()
            except Exception as rollback_error:
                raise Held(
                    f"automatic rollback held: {rollback_error}; preserve state at {self.d}"
                ) from error
            raise

    def retry(self):
        """Reuse verified evidence only following a pre-mutation rollback."""
        self.state_is("rolled-back")
        state = load(self.state)
        need(
            not any(
                state.get(key)
                for key in (
                    "migration_started",
                    "backed_up",
                    "app_may_have_started",
                    "tag_created",
                )
            )
            and not (self.d / "backup").exists(),
            "cannot reuse verification after production changes; inspect rollback state",
        )
        self.cleanup_job()
        need(
            not output(
                "docker",
                "ps",
                "--filter",
                f"ancestor={self.image}",
                "--format",
                "{{.Names}}",
            ),
            "an older reader-image job is still running; inspect before retrying",
        )
        self.preflight()
        need(
            sha(self.compose) == state["compose_hash"]
            and sha(self.hook) == state["hook_hash"]
            and sha(self.manifest) == state["manifest_hash"],
            "configuration/verified manifest changed",
        )
        self.save_state(phase="verified")
        self.apply()

    def rollback(self):
        self.state_is("applying", "applied")
        state = load(self.state)
        self.cleanup_job()
        self.stop_clients()
        if self.unit_file.exists():
            command("systemctl", "stop", self.reader_unit)
            need(not mount_entries(self.view), "reader mount remains; stop rollback")
            command("systemctl", "disable", self.reader_unit)
        if state.get("migration_started"):
            need(
                sha(self.manifest) == state["manifest_hash"],
                "verified manifest changed",
            )
            print(self.reconcile("rollback", self.manifest).stdout, end="")
        if state.get("backed_up"):
            self.restore("consumer.yml", self.compose)
            self.restore("hook.sh", self.hook)
            if state.get("app_may_have_started"):
                self.restore_app()
        for p in (self.dropin, self.unit_file):
            if p.exists():
                p.unlink()
        command("systemctl", "daemon-reload")
        command("systemctl", "start", self.unit, timeout=240)
        command("docker", "start", self.publisher)
        self.save_state(phase="rolled-back")
        print(
            "ROLLBACK COMPLETE. Recovery links and local backup retained for review; originals untouched."
        )

    def accept(self):
        self.state_is("applied")
        self.check_consumer()
        print(self.reconcile("finalize", self.manifest).stdout, end="")
        self.save_state(phase="accepted")
        self.image_check(self.new_tag)
        if (
            self.tag != self.new_tag
            and command(
                "docker", "image", "inspect", self.tag, capture=True, check=False
            ).returncode
            == 0
        ):
            self.image_check(self.tag)
            command("docker", "image", "rm", self.tag)
        print(
            "ACCEPTED. Empty legacy placeholders removed. Local recovery backup retained."
        )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--config", type=Path)
    source.add_argument("--deployment", type=Path)
    parser.add_argument(
        "action",
        choices=(
            "prepare",
            "verify",
            "apply",
            "retry",
            "rollback",
            "accept",
            "reader-start",
            "reader-stop",
            "consumer-wait",
        ),
    )
    args = parser.parse_args()
    try:
        need(os.geteuid() == 0, "run host installer as root")
        if args.config:
            need(
                args.action == "prepare",
                "--config is only used for initial preparation",
            )
            inst = Installation(load(args.config))
        else:
            need(
                args.action != "prepare",
                "use the pinned checkout and --config to prepare",
            )
            inst = Installation(load(args.deployment / "config.json"))
            need(inst.d == args.deployment, "deployment directory mismatch")
        action = getattr(inst, args.action.replace("-", "_"))
        if args.action in ("verify", "apply", "retry", "rollback", "accept"):
            with (inst.d / "installer.lock").open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                action()
        else:
            action()
        return 0
    except KeyboardInterrupt:
        print(
            "Installer interrupted; inspect the saved phase before proceeding.",
            file=sys.stderr,
        )
        return 130
    except subprocess.CalledProcessError as err:
        # Docker/Compose stderr may include private configuration; do not dump
        # resolved config to the terminal. Archive test names remain local.
        print(
            f"Installer command failed: {err.returncode} ({err.cmd[0]})",
            file=sys.stderr,
        )
        if err.stderr and "reconciliation held:" in err.stderr:
            print(err.stderr, file=sys.stderr)
        return 2
    except (Held, OSError, ValueError, KeyError, subprocess.SubprocessError) as err:
        print(f"Installer held: {err}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
