"""Trusted backup controller, durable pause recovery and independent monitoring.

Only the explicit CLI operates on a host. Importing this module has no effects.
Raw subprocess output, source names and credential values never reach diagnostics.
"""

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
import pwd
from pathlib import Path
import re
import shutil
import signal
import socket
import stat
import subprocess
import tempfile
import time
from urllib.request import build_opener, HTTPRedirectHandler, ProxyHandler, Request
from uuid import uuid4

from scripts.backup_capture import CaptureError, capture_with_pause, open_root, recover_pause, require, validate_policy

STATE = Path("/var/lib/haven-backup")
CONFIG = Path("/etc/haven-backup")
LOCK = Path("/run/lock/haven-maintenance.lock")
TOOLS = Path("/usr/local/lib/haven-backup")
DASHBOARD_WEB = Path("/var/lib/haven-web")
LEGACY_DASHBOARD_SNAPSHOT = Path("/var/lib/haven/web/dashboard/snapshot.json")
BACKUP_LOCK_WAIT_SECONDS = 60
INTERRUPT_GRACE_SECONDS = 20
RESTIC_COMMAND_TIMEOUT = 5 * 60
RESTIC_FULL_CHECK_TIMEOUT = 15 * 60
UPLOADED_STAGES = {"uploaded", "verifying"}
IDENTIFIER = re.compile(r"[0-9a-f]{64}")
URL = re.compile(r"https://hc-ping\.com/[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")


class CommandError(CaptureError):
    def __init__(self, exit_code):
        super().__init__("command_failed")
        self.exit_code = exit_code


def now():
    return datetime.now(timezone.utc).isoformat()


def protected_directory(path):
    fd = open_root(path)
    try:
        info = os.fstat(fd)
        require(info.st_uid == os.geteuid() and stat.S_IMODE(info.st_mode) == 0o700, "private_directory_required")
    finally:
        os.close(fd)


def read_private(path, limit=1024 * 1024, *, owner_uid=None, mode=0o600):
    """Require trusted ancestors and a bounded, owned, single-link regular file."""
    if owner_uid is None:
        owner_uid = os.geteuid()
    parent = open_root(path.parent)
    try:
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        try:
            info = os.fstat(fd)
            require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_uid == owner_uid
                    and stat.S_IMODE(info.st_mode) == mode and info.st_size <= limit, "private_file_required")
            value = os.read(fd, limit + 1)
            require(len(value) <= limit, "private_file_too_large")
            return value
        finally:
            os.close(fd)
    finally:
        os.close(parent)


def save(path, value):
    """Atomic replace plus file and parent fsync; never leave an unflushed intent."""
    protected_directory(path.parent)
    fd, temporary = tempfile.mkstemp(prefix=".write-", dir=path.parent)
    try:
        with os.fdopen(fd, "w") as stream:
            json.dump(value, stream, sort_keys=True)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        directory = open_root(path.parent)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        Path(temporary).unlink(missing_ok=True)


def load(path):
    return json.loads(read_private(path))


@contextmanager
def maintenance_lock(path=LOCK, *, wait_seconds=0):
    parent = open_root(path.parent)
    try:
        fd = os.open(path.name, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=parent)
    finally:
        os.close(parent)
    try:
        info = os.fstat(fd)
        require(stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid()
                and stat.S_IMODE(info.st_mode) == 0o600 and info.st_nlink == 1, "invalid_maintenance_lock")
        deadline = time.monotonic() + wait_seconds
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise CaptureError("maintenance_busy") from None
                time.sleep(min(1, remaining))
        yield
    finally:
        os.close(fd)


class PauseJournal:
    def __init__(self, state, units=None):
        self.path = state / "resume.json"
        self.units = units or ("haven.service",)

    def pending(self):
        if not self.path.exists():
            require(not self.path.is_symlink(), "invalid_pause_journal")
            return False
        value = load(self.path)
        if value == {"resume": "haven.service", "schema_version": 1}:
            self.units = ("haven.service",)
        else:
            from scripts.wishlist_operations import UNITS, WEB_UPGRADE_UNITS
            if value == {"resume": list(WEB_UPGRADE_UNITS), "schema_version": 3}:
                self.units = WEB_UPGRADE_UNITS
            else:
                require(value == {"resume": list(UNITS), "schema_version": 2}, "invalid_pause_journal")
                self.units = UNITS
        return True

    def arm(self):
        save(self.path, {"schema_version": 1, "resume": "haven.service"} if self.units == ("haven.service",)
             else {"schema_version": 3 if "haven-wishlist-collector.timer" in self.units else 2, "resume": list(self.units)})

    def disarm(self):
        self.path.unlink()
        directory = open_root(self.path.parent)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)


def command(argv, *, timeout=30, cwd=None, env=None):
    # Give restic time to release its lock before forcing a timed-out process down.
    with subprocess.Popen(argv, cwd=cwd,
                          env=env or {"PATH": "/usr/sbin:/usr/bin:/bin", "LANG": "C.UTF-8"},
                          stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE) as process:
        try:
            output, _ = process.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            process.send_signal(signal.SIGINT)
            try:
                process.communicate(timeout=INTERRUPT_GRACE_SECONDS)
            except subprocess.TimeoutExpired:
                process.kill()
                process.communicate()
            raise CaptureError("command_timeout") from None
        if process.returncode != 0:
            raise CommandError(process.returncode)
    require(len(output) <= 8 * 1024 * 1024, "command_output_limit")
    return output


class SystemController:
    def __init__(self, settings, *, unit="haven.service"):
        self.settings = settings
        self.unit = unit
        self.units = (unit,)
        if settings.get("wishlist_enabled", False) and unit == "haven.service":
            from scripts.wishlist_operations import UNITS
            self.units = UNITS

    def state(self):
        output = command(["/usr/bin/systemctl", "show", self.unit, "-p", "ActiveState", "-p", "SubState", "-p", "MainPID",
                          "-p", "ControlGroup", "-p", "TasksCurrent"])
        return dict(line.split("=", 1) for line in output.decode().splitlines() if "=" in line)

    def healthy(self):
        if self.state().get("SubState") != "running":
            return False
        try:
            # PID 1 starts a fixed unprivileged, network-denied read-only check.
            # No setuid helper or additional capabilities enter the backup unit.
            command(["/usr/bin/systemctl", "start", "haven-backup-health.service"], timeout=30)
            if len(self.units) > 1:
                from scripts.wishlist_health import check_socket
                for unit, path, user in (
                    ("haven-wishlist.service", "/run/haven-wishlist/ingress.sock", "haven-wishlist"),
                    ("haven-wishlist-language.service", "/run/haven-wishlist-language/request.sock", "haven-language"),
                ):
                    require(b"SubState=running" in command(["/usr/bin/systemctl", "show", unit, "-p", "SubState"]),
                            "wishlist_not_running")
                    check_socket(Path(path), pwd.getpwnam(user).pw_uid)
            return True
        except (CaptureError, OSError, ValueError, subprocess.TimeoutExpired):
            return False

    def stop(self):
        for unit in self.units:
            command(["/usr/bin/systemctl", "stop", unit], timeout=195)

    def stopped(self):
        if len(self.units) > 1:
            return all(SystemController(self.settings, unit=unit)._stopped_one() for unit in self.units)
        return self._stopped_one()

    def _stopped_one(self):
        state = self.state()
        stopped = (state.get("ActiveState") in {"inactive", "failed"} and state.get("MainPID") == "0"
                   and (state.get("ControlGroup") == "" or state.get("TasksCurrent") == "0"))
        if not stopped:
            # Only fixed systemd states cross diagnostics, never source values.
            allowed = {"active", "inactive", "failed", "activating", "deactivating", "reloading", "running", "dead", "stop", "stop-sigterm"}
            print(json.dumps({"check": "stopped", "active_state": state.get("ActiveState") if state.get("ActiveState") in allowed else "unknown",
                              "sub_state": state.get("SubState") if state.get("SubState") in allowed else "unknown",
                              "has_main_process": state.get("MainPID") != "0"}), flush=True)
        return stopped

    def start(self):
        for unit in reversed(self.units):
            command(["/usr/bin/systemctl", "start", unit], timeout=195)
        for _ in range(12):
            if self.healthy():
                return
            time.sleep(2)
        raise CaptureError("service_resume_failed")


def settings_from(config):
    return validate_settings(load(config / "settings.json"))


def validate_settings(settings):
    require(set(settings) - {"wishlist_enabled", "wishlist_collection_enabled"} == {"schema_version", "repository", "repository_id", "restic_sha256", "source_home",
                              "runtime_source", "runtime_python", "public_revision", "private_revision", "hostname"}
            and settings["schema_version"] == 1, "invalid_backup_settings")
    require("wishlist_enabled" not in settings or type(settings["wishlist_enabled"]) is bool, "invalid_backup_settings")
    require("wishlist_collection_enabled" not in settings or type(settings["wishlist_collection_enabled"]) is bool,
            "invalid_backup_settings")
    require(not settings.get("wishlist_collection_enabled", False) or settings.get("wishlist_enabled", False),
            "wishlist_monitor_requires_wishlist")
    require(re.fullmatch(r"s3:https://s3\.fr-par\.scw\.cloud/[a-z0-9][a-z0-9-]{1,61}[a-z0-9]/[a-z][a-z0-9-]{0,31}",
                         settings["repository"]), "invalid_repository")
    for field in ("repository_id", "restic_sha256"):
        require(IDENTIFIER.fullmatch(settings[field]), "invalid_backup_settings")
    for field in ("public_revision", "private_revision"):
        require(re.fullmatch(r"[0-9a-f]{40}", settings[field]), "invalid_backup_settings")
    require(settings["source_home"] == "/var/lib/haven/.hermes"
            and settings["runtime_source"] == "/var/lib/haven/releases/hermes-bf0203a-785f2646"
            and settings["runtime_python"] == "/var/lib/haven/telegram/venv/bin/python"
            and re.fullmatch(r"[a-z][a-z0-9-]{0,62}", settings["hostname"]), "unsupported_backup_profile")
    return settings


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *_args, **_kwargs):
        return None


def ping(config, name, suffix=""):
    require(name in {"backup", "service"} and suffix in {"", "/start", "/fail"}, "invalid_monitor_request")
    value = read_private(config / (name + ".url"), 128).decode("ascii").removesuffix("\n")
    require(URL.fullmatch(value), "invalid_monitor_url")
    opener = build_opener(ProxyHandler({}), NoRedirect())
    with opener.open(Request(value + suffix, data=b"", method="POST"), timeout=10) as response:
        require(response.status == 200 and response.read(16) == b"OK", "monitor_request_failed")


class Repository:
    def __init__(self, settings, config, work, binary=TOOLS / "restic"):
        self.settings, self.config, self.work, self.binary = settings, config, work, binary
        require(not binary.is_symlink() and hashlib.sha256(binary.read_bytes()).hexdigest() == settings["restic_sha256"],
                "restic_pin_mismatch")
        self.environment = {"PATH": "/usr/bin:/bin", "HOME": str(work), "TMPDIR": str(work), "LANG": "C.UTF-8",
                            "AWS_DEFAULT_REGION": "fr-par", "AWS_EC2_METADATA_DISABLED": "true",
                            "AWS_SHARED_CREDENTIALS_FILE": "/nonexistent", "AWS_CONFIG_FILE": "/nonexistent"}
        for name, variable in (("access-key", "AWS_ACCESS_KEY_ID"), ("secret-key", "AWS_SECRET_ACCESS_KEY")):
            value = read_private(config / name, 130).decode("ascii").removesuffix("\n")
            require(re.fullmatch(r"[A-Za-z0-9_+/=-]{8,128}", value), "invalid_storage_credential")
            self.environment[variable] = value
        require(32 <= len(read_private(config / "password", 258).rstrip(b"\n")) <= 256, "invalid_repository_password")

    def run(self, *arguments):
        timeout = RESTIC_FULL_CHECK_TIMEOUT if arguments == ("check", "--read-data") else RESTIC_COMMAND_TIMEOUT
        return command([str(self.binary), "--no-cache", "--repo", self.settings["repository"],
                        "--password-file", str(self.config / "password"), "--stuck-request-timeout", "20s",
                        "-o", "s3.region=fr-par", "-o", "s3.bucket-lookup=path", "-o", "s3.connections=2",
                        "-o", "s3.retries=1", "-o", "s3.storage-class=STANDARD", *arguments],
                       timeout=timeout, cwd=self.work, env=self.environment)

    def identity(self):
        config = json.loads(self.run("cat", "config"))
        require(config.get("id") == self.settings["repository_id"] and config.get("version") == 2, "repository_identity_mismatch")

    def snapshots(self, run_id):
        rows = json.loads(self.run("snapshots", "--json", "--tag", "haven-run-" + run_id, "--host", self.settings["hostname"]))
        require(isinstance(rows, list) and len(rows) <= 1, "ambiguous_snapshot")
        for row in rows:
            require(IDENTIFIER.fullmatch(row["id"]) and row["hostname"] == self.settings["hostname"]
                    and set(row.get("tags", [])) == {"haven-production", "haven-run-" + run_id}, "snapshot_identity_mismatch")
        return rows


def validate_payload(payload, expected_digest):
    """Validate exact restored file set, digests and SQLite integrity without starting it."""
    from contextlib import closing
    import sqlite3
    manifest_path = payload / "restore-manifest.json"
    require(hashlib.sha256(read_private(manifest_path, 4 * 1024 * 1024)).hexdigest() == expected_digest, "restore_manifest_mismatch")
    manifest = json.loads(manifest_path.read_bytes())
    components = {"home": {"capture": manifest["capture"], "policy": manifest["policy"]}}
    additional = manifest.get("additional", {})
    require(isinstance(additional, dict) and (not additional or set(additional) == {"wishlist", "language"}),
            "invalid_restore_components")
    components.update(additional)
    expected_files = {}
    for prefix, component in components.items():
        validate_policy(component["policy"])
        for name, row in component["capture"]["files"].items():
            require(isinstance(name, str) and str(Path(name)) == name and not Path(name).is_absolute()
                    and all(part not in {".", ".."} for part in Path(name).parts), "invalid_restore_path")
            expected_files[prefix + "/" + name] = row
    actual = set()
    require(not payload.is_symlink() and payload.is_dir(), "invalid_restore_tree")
    for path in payload.rglob("*"):
        info = path.lstat()
        require((stat.S_ISREG(info.st_mode) and info.st_nlink == 1)
                or stat.S_ISDIR(info.st_mode), "invalid_restore_type")
        name = path.relative_to(payload).as_posix()
        if name == "restore-manifest.json":
            continue
        if name in components:
            require(path.is_dir(), "invalid_restore_tree")
            continue
        require(name in expected_files, "unexpected_restore_path")
        expected = expected_files[name]
        actual.add(name)
        require(stat.S_IMODE(info.st_mode) == (0o700 if expected["kind"] == "directory" else 0o600), "restore_mode_mismatch")
        if expected["kind"] == "file":
            require(stat.S_ISREG(info.st_mode) and hashlib.sha256(path.read_bytes()).hexdigest() == expected["sha256"], "restore_hash_mismatch")
        else:
            require(stat.S_ISDIR(info.st_mode), "invalid_restore_type")
    require(actual == set(expected_files), "missing_restore_paths")
    for prefix, component in components.items():
        for name in component["policy"]["sqlite"]:
            if name in component["capture"]["files"]:
                path = payload / prefix / name
                with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True, timeout=1)) as db:
                    db.execute("PRAGMA trusted_schema=OFF")
                    require(db.execute("PRAGMA integrity_check").fetchall() == [("ok",)], "restored_database_invalid")
                if prefix == "wishlist":
                    from scripts.wishlist_operations import database_status
                    database_status(path)
    return manifest


def clear_workspace(state):
    path = state / "work"
    if path.exists() or path.is_symlink():
        protected_directory(path)
        require(shutil.rmtree.avoids_symlink_attacks, "safe_cleanup_unavailable")
        shutil.rmtree(path)


def finish_snapshot(repo, journal, state, config):
    expected = journal.get("snapshot_id")
    if journal["stage"] in UPLOADED_STAGES or expected is not None:
        require(isinstance(expected, str) and IDENTIFIER.fullmatch(expected), "snapshot_identity_mismatch")
    rows = repo.snapshots(journal["run_id"])
    if not rows and journal["stage"] == "uploading" and expected is None:
        journal.update(stage="interrupted_without_snapshot", finished_at_utc=now())
        save(state / "run.json", journal)
        return
    require(len(rows) == 1, "snapshot_not_found")
    snapshot = rows[0]["id"]
    require(expected is None or snapshot == expected, "snapshot_identity_mismatch")
    journal.update(stage="verifying", snapshot_id=snapshot)
    save(state / "run.json", journal)
    repo.run("check", "--read-data")
    destination = repo.work / "restored"
    if destination.exists():
        shutil.rmtree(destination)
    repo.run("restore", snapshot, "--target", str(destination), "--verify")
    manifest = validate_payload(destination / "payload", journal["manifest_sha256"])
    require(manifest["run_id"] == journal["run_id"], "restore_run_mismatch")
    accepted = {"schema_version": 1, "snapshot_id": snapshot, "run_id": journal["run_id"],
                "captured_at_utc": manifest["capture"]["captured_at_utc"], "verified_at_utc": now(),
                "manifest_sha256": journal["manifest_sha256"], "restored_and_verified": True}
    save(state / "accepted.json", accepted)
    journal.update(stage="accepted", finished_at_utc=now())
    save(state / "run.json", journal)
    ping(config, "backup")


def recover(settings, state):
    # ExecStopPost and boot recovery hold the same lock as every backup/maintenance.
    journal = PauseJournal(state)
    if journal.pending():
        controller = SystemController(settings)
        controller.units = journal.units
        recover_pause(controller, journal)
    clear_workspace(state)


def backup(settings, state, config, policy):
    recover(settings, state)
    previous = load(state / "run.json") if (state / "run.json").exists() else {}
    if previous.get("stage") in UPLOADED_STAGES:
        resume_snapshot(settings, state, config, previous)
        return
    require(previous.get("stage") != "uploading", "reconcile_required")
    validate_policy(policy)
    work = state / "work"
    work.mkdir(mode=0o700)
    require(shutil.disk_usage(work).free >= 768 * 1024 * 1024, "insufficient_staging_space")
    journal = {"schema_version": 1, "run_id": uuid4().hex, "stage": "preflight", "started_at_utc": now()}
    save(state / "run.json", journal)
    repo = Repository(settings, config, work)
    repo.identity()  # Reject missing/wrong password or wrong repository before pausing.
    ping(config, "backup", "/start")
    payload = work / "payload"
    payload.mkdir(mode=0o700)
    journal["stage"] = "capturing"
    save(state / "run.json", journal)
    try:
        controller = SystemController(settings)
        additional = {}
        if settings.get("wishlist_enabled", False):
            from scripts.wishlist_operations import BASE, LANGUAGE_HOME, DOMAIN_POLICY, LANGUAGE_POLICY
            additional["components"] = {
                "wishlist": {"source": BASE, "policy": DOMAIN_POLICY},
                "language": {"source": LANGUAGE_HOME, "policy": LANGUAGE_POLICY},
            }
        receipt = capture_with_pause(controller, PauseJournal(state, controller.units),
                                     Path(settings["source_home"]), payload / "home", policy, **additional)
    except CaptureError as error:
        if str(error) == "unreviewed_source_path" and hasattr(error, "relative_path"):
            journal["unreviewed_source_path"] = error.relative_path
            save(state / "run.json", journal)
        raise
    manifest = {"schema_version": 1, "run_id": journal["run_id"], "capture": receipt, "policy": policy,
                "provenance": {key: settings[key] for key in ("public_revision", "private_revision", "runtime_source", "runtime_python")}}
    if "additional" in receipt:
        manifest["additional"] = receipt.pop("additional")
    save(payload / "restore-manifest.json", manifest)
    journal.update(stage="uploading", manifest_sha256=hashlib.sha256((payload / "restore-manifest.json").read_bytes()).hexdigest())
    save(state / "run.json", journal)  # An uncertain upload is reconciled, never retried blindly.
    try:
        output = repo.run("backup", "--json", "--host", settings["hostname"], "--tag", "haven-production",
                          "--tag", "haven-run-" + journal["run_id"], "payload")
    except CommandError as error:
        if error.exit_code == 3:
            journal.update(stage="rejected_partial_snapshot", exit_code=3, finished_at_utc=now())
            save(state / "run.json", journal)
        raise
    summaries = [row for row in map(json.loads, output.splitlines()) if row.get("message_type") == "summary"]
    require(len(summaries) == 1 and IDENTIFIER.fullmatch(summaries[0].get("snapshot_id", "")), "incomplete_snapshot")
    journal.update(stage="uploaded", snapshot_id=summaries[0]["snapshot_id"])
    save(state / "run.json", journal)
    finish_snapshot(repo, journal, state, config)
    clear_workspace(state)


def reconcile(settings, state, config):
    recover(settings, state)
    resume_snapshot(settings, state, config, load(state / "run.json"))


def resume_snapshot(settings, state, config, journal):
    run_id = journal.get("run_id")
    require(journal.get("stage") in UPLOADED_STAGES | {"uploading"}
            and isinstance(run_id, str) and re.fullmatch(r"[a-f0-9]{32}", run_id), "no_uncertain_upload")
    work = state / "work"
    work.mkdir(mode=0o700)
    repo = Repository(settings, config, work)
    repo.identity()
    finish_snapshot(repo, journal, state, config)
    clear_workspace(state)


def dashboard_fresh():
    try:
        try:
            marker = read_private(DASHBOARD_WEB / "dashboard-active", 8)
        except FileNotFoundError:
            path = LEGACY_DASHBOARD_SNAPSHOT
        else:
            require(marker == b"1\n", "dashboard_marker")
            path = DASHBOARD_WEB / "dashboard-input/snapshot.json"
        # The exporter runs as the coordinator identity. The monitor only takes
        # the timestamp from a bounded, regular input and never follows links.
        snapshot = json.loads(read_private(path, 65536, owner_uid=pwd.getpwnam("haven").pw_uid, mode=0o640))
        timestamp = datetime.fromisoformat(snapshot["generated_at_utc"])
        return timestamp.utcoffset() is not None and 0 <= time.time() - timestamp.timestamp() < 120
    except (OSError, CaptureError, ValueError, TypeError, KeyError, OverflowError, RecursionError):
        return False


def monitor(settings, state, config):
    require(SystemController(settings).healthy(), "coordinator_unhealthy")
    accepted = load(state / "accepted.json")
    require(accepted.get("restored_and_verified") is True
            and 0 <= time.time() - datetime.fromisoformat(accepted["captured_at_utc"]).timestamp() <= 86400,
            "backup_missing_or_stale")
    require(dashboard_fresh(), "dashboard_stale")
    if settings.get("wishlist_collection_enabled", False):
        from scripts.wishlist_observability import health, read_snapshot
        problems = health(read_snapshot())
        require(not problems, "wishlist_collection_unhealthy")
    ping(config, "service")


def maintenance_daemon():
    with maintenance_lock():
        address = os.environ.get("NOTIFY_SOCKET", "")
        require(address.startswith(("/", "@")), "systemd_notification_required")
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as connection:
            connection.connect("\0" + address[1:] if address.startswith("@") else address)
            connection.sendall(b"READY=1")
        while True:
            signal.pause()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("backup", "recover", "reconcile", "monitor", "maintenance"))
    args = parser.parse_args(argv)
    os.umask(0o077)
    try:
        require(os.geteuid() == 0, "root_required")
        if args.mode == "maintenance":
            maintenance_daemon()
        else:
            protected_directory(STATE)
            if args.mode == "recover":
                # A pending fixed-service resume must survive damaged/missing
                # backup settings or credentials. Native admission still applies.
                with maintenance_lock():
                    recover({}, STATE)
            elif args.mode == "monitor":
                protected_directory(CONFIG)
                settings = settings_from(CONFIG)
                try:
                    with maintenance_lock():
                        monitor(settings, STATE, CONFIG)
                except CaptureError as error:
                    if str(error) != "maintenance_busy":
                        raise
                    # A bounded pause is not an outage. Do not forge a heartbeat;
                    # a prolonged maintenance window still expires externally.
                    print('{"result":"deferred","code":"maintenance_busy"}')
                    return 0
            else:
                protected_directory(CONFIG)
                settings = settings_from(CONFIG)
                with maintenance_lock(wait_seconds=BACKUP_LOCK_WAIT_SECONDS if args.mode == "backup" else 0):
                    if args.mode == "backup":
                        backup(settings, STATE, CONFIG, load(CONFIG / "capture.json"))
                    elif args.mode == "reconcile":
                        reconcile(settings, STATE, CONFIG)
        print(json.dumps({"result": "passed", "operation": args.mode}))
        return 0
    except Exception as error:
        if isinstance(error, CaptureError) and str(error) == "maintenance_busy":
            print('{"result":"deferred","code":"maintenance_busy"}')
            return 1
        if args.mode in {"backup", "monitor"}:
            try:
                ping(CONFIG, "service" if args.mode == "monitor" else "backup", "/fail")
            except Exception:
                pass
        # CaptureError codes are internal literals; unknown exceptions stay opaque.
        code = str(error) if isinstance(error, CaptureError) else "operation_failed"
        print(json.dumps({"result": "failed", "operation": args.mode, "code": code}))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
