"""Root-only, bounded application rollback. OAuth, sessions and databases are never copied."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import pwd
import shutil
import stat
import subprocess
import tempfile


LEGACY_FILES = (
    "/etc/systemd/system/haven.service",
    "/var/lib/haven/.hermes/config.yaml",
    *(f"/var/lib/haven/haven-tools/scripts/{name}.py"
      for name in ("model_contract", "model_probe", "service_runtime", "whatsapp_runtime", "telegram_runtime")),
    "/var/lib/haven/haven-tools/config/whatsapp-runtime.json",
    "/var/lib/haven/haven-tools/config/telegram-runtime.json",
)
CAPABILITY_FILES = LEGACY_FILES + (
    *(f"/var/lib/haven/haven-tools/scripts/{name}.py"
      for name in ("capability_runtime", "capability_gateway", "capability_policy", "prepare_capabilities")),
    *(f"/var/lib/haven/haven-tools/config/{name}"
      for name in ("capabilities.json", "capability-runtime.json", "deterministic-policy.patch")),
    *(f"/var/lib/haven/haven-tools/plugins/haven-capabilities/{name}"
      for name in ("plugin.yaml", "__init__.py")),
    *(f"/var/lib/haven/.hermes/plugins/haven-capabilities/{name}"
      for name in ("plugin.yaml", "__init__.py")),
    *(f"/var/lib/haven/releases/hermes-bf0203a-785f2646/{name}"
      for name in ("agent/agent_init.py", "agent/auxiliary_client.py", "model_tools.py",
                   "tools/registry.py", "cron/scheduler.py", "agent/deterministic_policy.py")),
)
FILES = CAPABILITY_FILES + (
    *(f"/var/lib/haven/haven-tools/scripts/{name}.py" for name in (
        "wishlist_contract", "wishlist_domain", "wishlist_ingress", "wishlist_interpreter",
        "wishlist_language", "wishlist_language_contract", "wishlist_model", "wishlist_money", "wishlist_protocol",
        "wishlist_service", "wishlist_socket", "wishlist_store", "wishlist_telegram", "wishlist_dependencies")),
    "/var/lib/haven/haven-tools/schemas/wishlist-request-v1.schema.json",
    "/var/lib/haven/haven-tools/config/wishlist-runtime.json",
    "/var/lib/haven/haven-tools/config/wishlist-language-runtime.json",
    "/var/lib/haven/haven-tools/requirements-wishlist.txt",
)


def systemctl(*args):
    return subprocess.run(["systemctl", *args, "haven.service"], capture_output=True, text=True, check=False)


def snapshot():
    root = Path(tempfile.mkdtemp(prefix="haven-service-", dir="/root"))
    manifest = {"active": systemctl("is-active").returncode == 0,
                "enabled": systemctl("is-enabled").stdout.strip() == "enabled", "files": []}
    manifest["linger"] = Path("/var/lib/systemd/linger/haven").exists()
    user_manager = f"user@{pwd.getpwnam('haven').pw_uid}.service"
    manifest["user_manager_active"] = subprocess.run(
        ["systemctl", "is-active", user_manager], capture_output=True, check=False).returncode == 0
    for index, name in enumerate(FILES):
        path = Path(name)
        row = {"path": name, "present": path.exists()}
        if path.is_symlink():
            raise ValueError("Unexpected application symlink")
        if row["present"]:
            info = path.stat()
            if not stat.S_ISREG(info.st_mode):
                raise ValueError("Unexpected application file")
            data = path.read_bytes()
            target = root / str(index)
            target.write_bytes(data)
            target.chmod(0o600)
            row.update(uid=info.st_uid, gid=info.st_gid, mode=stat.S_IMODE(info.st_mode),
                       sha256=hashlib.sha256(data).hexdigest())
        manifest["files"].append(row)
    (root / "manifest.json").write_text(json.dumps(manifest))
    (root / "manifest.json").chmod(0o600)
    return root


def read_manifest(root):
    manifest = json.loads((root / "manifest.json").read_text())
    if tuple(row["path"] for row in manifest["files"]) not in (FILES, CAPABILITY_FILES, LEGACY_FILES):
        raise ValueError("Snapshot scope differs")
    # Verify every receipt before changing any live file.
    for index, row in enumerate(manifest["files"]):
        if row["present"] and hashlib.sha256((root / str(index)).read_bytes()).hexdigest() != row["sha256"]:
            raise ValueError("Snapshot contents differ")
    return manifest


def restore(root):
    info = root.lstat()
    if (root.parent != Path("/root") or not root.name.startswith("haven-service-")
            or not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or stat.S_IMODE(info.st_mode) != 0o700):
        raise ValueError("Untrusted application snapshot")
    manifest = read_manifest(root)
    stopped = systemctl("stop")
    if stopped.returncode != 0 and systemctl("is-active").stdout.strip() not in {"inactive", "failed", "unknown"}:
        raise ValueError("Application could not be stopped")
    systemctl("disable")
    for index, row in enumerate(manifest["files"]):
        path = Path(row["path"])
        if path.is_symlink():
            raise ValueError("Refusing live application symlink")
        if row["present"]:
            shutil.copyfile(root / str(index), path)
            path.chmod(row["mode"])
            os.chown(path, row["uid"], row["gid"])
        else:
            path.unlink(missing_ok=True)
    plugin = Path("/var/lib/haven/.hermes/plugins/haven-capabilities")
    if plugin.is_dir() and not plugin.is_symlink() and not any(plugin.iterdir()):
        plugin.rmdir()
    subprocess.run(["systemctl", "daemon-reload"], check=True, capture_output=True)
    systemctl("reset-failed")
    subprocess.run(["loginctl", "enable-linger" if manifest.get("linger") else "disable-linger", "haven"],
                   check=True, capture_output=True)
    if not manifest.get("user_manager_active") and not manifest["active"]:
        subprocess.run(["systemctl", "stop", f"user@{pwd.getpwnam('haven').pw_uid}.service"],
                       check=True, capture_output=True)
    if manifest["enabled"]:
        systemctl("enable").check_returncode()
    if manifest["active"]:
        systemctl("start").check_returncode()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("snapshot", "restore"))
    parser.add_argument("--snapshot", type=Path)
    args = parser.parse_args()
    if os.geteuid() != 0:
        parser.exit(1, "Application snapshots require administrator sudo.\n")
    if args.mode == "snapshot":
        print(json.dumps({"snapshot": str(snapshot())}))
    else:
        if args.snapshot is None:
            parser.error("restore requires an explicit root-only snapshot")
        restore(args.snapshot)
        print(json.dumps({"result": "restored"}))


if __name__ == "__main__":
    main()
