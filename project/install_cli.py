#!/usr/bin/env python3
"""Install a CLI launcher for an existing, qualified isolated Harness runtime.

No dependency installation, provider operation or trust/configuration change.
"""

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import stat
import subprocess
import sys
import tempfile


def install(python, entrypoint, destination, expected_link=None, expected_sha256=None):
    python, entrypoint, destination = map(Path, (python, entrypoint, destination))
    if not all(p.is_absolute() for p in (python, entrypoint, destination)):
        raise ValueError("All paths must be absolute")
    # Keep the venv interpreter path: resolving its symlink selects the base Python.
    if not python.is_file() or not os.access(python, os.X_OK):
        raise ValueError("Isolated interpreter is unavailable")
    entrypoint = entrypoint.resolve(strict=True)
    for name in (
        "harness",
        "harness_library.py",
        "harness_runtime.py",
        "harness_api.py",
        "harness_core.py",
        "harness_worker.py",
        "harness_storage.py",
        "harness_providers.py",
        "harness_controls.py",
        "harness_maintenance.py",
        "harness_proxy.py",
        "harness_lock.py",
        "harness_agy.py",
        "harness_agy_acp.py",
        "harness_agy_store.py",
        "requirements.txt",
    ):
        if not (entrypoint.parent / name).is_file():
            raise ValueError("Incomplete Harness artifact")
    if entrypoint.name != "harness":
        raise ValueError("Entrypoint must be the artifact's harness file")
    pins = {}
    for line in (entrypoint.parent / "requirements.txt").read_text().splitlines():
        if not line or line.startswith("#"):
            continue
        match = re.fullmatch(r"([a-z]+)==([0-9.]+) --hash=sha256:[0-9a-f]{64}", line)
        if not match:
            raise ValueError("Unqualified dependency manifest")
        pins[match[1]] = match[2]
    if set(pins) != {"pexpect", "ptyprocess", "pyte", "wcwidth", "coolname"}:
        raise ValueError("Incomplete dependency manifest")
    probe = """import importlib.metadata, json, runpy, sys
from pathlib import Path
assert sys.version_info >= (3, 11), 'Python 3.11+ required'
assert sys.prefix != sys.base_prefix, 'Isolated virtual environment required'
entrypoint = Path(sys.argv[1])
sys.path.insert(0, str(entrypoint.parent))
import pexpect, ptyprocess, pyte, wcwidth, coolname
assert all(Path(m.__file__).resolve().is_relative_to(Path(sys.prefix).resolve())
           for m in (pexpect, ptyprocess, pyte, wcwidth, coolname)), 'Dependency outside isolated runtime'
import harness_library, harness_runtime, harness_api, harness_core, harness_worker, harness_storage, harness_providers, harness_controls, harness_maintenance, harness_proxy, harness_lock, harness_agy, harness_agy_acp, harness_agy_store
runpy.run_path(str(entrypoint), run_name='harness_install_probe')
pins = json.loads(sys.argv[2])
assert all(importlib.metadata.version(k) == v for k, v in pins.items()), 'Dependency version mismatch'
print(json.dumps({'python': sys.executable, 'prefix': sys.prefix, 'dependencies': pins}))
"""
    checked = subprocess.run(
        [str(python), "-E", "-s", "-c", probe, str(entrypoint), json.dumps(pins)],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=30,
    )
    if checked.returncode:
        raise ValueError("Isolated runtime dependency probe failed; launcher unchanged")
    runtime = json.loads(checked.stdout)
    parent = destination.parent.resolve(strict=True)
    info = parent.stat()
    if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o022:
        raise ValueError("Launcher parent must be owned and not group/world writable")
    destination = parent / destination.name
    body = (
        "#!/bin/sh\n# Harness: exact isolated interpreter and artifact; no ambient Python.\nexec "
        + shlex.quote(str(python))
        + " -E -s "
        + shlex.quote(str(entrypoint))
        + ' "$@"\n'
    ).encode()

    def observe():
        try:
            before = destination.lstat()
        except FileNotFoundError:
            return None
        if stat.S_ISLNK(before.st_mode):
            value = ("link", os.readlink(destination))
        elif stat.S_ISREG(before.st_mode) and before.st_nlink == 1 and before.st_uid == os.getuid():
            value = ("file", hashlib.sha256(destination.read_bytes()).hexdigest())
        else:
            raise ValueError("Unsafe existing launcher")
        return (before.st_dev, before.st_ino, before.st_mtime_ns, before.st_ctime_ns, value)

    before = observe()
    digest = hashlib.sha256(body).hexdigest()
    if (
        before is not None
        and before[-1] == ("file", digest)
        and stat.S_IMODE(destination.stat().st_mode) == 0o755
    ):
        return {
            "state": "unchanged",
            "destination": str(destination),
            "sha256": digest,
            "runtime": runtime,
        }
    if before is not None and before[-1] not in {
        ("link", expected_link),
        ("file", expected_sha256),
    }:
        raise ValueError("Existing launcher differs; supply its exact expected link or SHA256")
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=parent, prefix=".harness-launcher-", delete=False
        ) as f:
            temporary = Path(f.name)
            f.write(body)
            f.flush()
            os.fchmod(f.fileno(), 0o755)
            os.fsync(f.fileno())
        if observe() != before:
            raise ValueError("Launcher changed during preparation; no replacement")
        os.replace(temporary, destination)
        temporary = None
        fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    finally:
        if temporary is not None:
            temporary.unlink()
    if destination.is_symlink() or destination.read_bytes() != body:
        raise ValueError("Launcher replacement readback unavailable; inspect before repeating")
    return {
        "state": "installed",
        "destination": str(destination),
        "sha256": digest,
        "runtime": runtime,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--python", required=True, help="Absolute existing qualified venv interpreter"
    )
    parser.add_argument("--entrypoint", required=True, help="Absolute qualified project/harness")
    parser.add_argument(
        "--destination", required=True, help="Absolute CLI path, existing safe parent"
    )
    expected = parser.add_mutually_exclusive_group()
    expected.add_argument("--expected-link", help="Exact prior symlink target when replacing it")
    expected.add_argument(
        "--expected-sha256", help="Exact prior launcher file hash when replacing it"
    )
    args = parser.parse_args()
    try:
        result = install(
            args.python, args.entrypoint, args.destination, args.expected_link, args.expected_sha256
        )
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print(f"harness install: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
