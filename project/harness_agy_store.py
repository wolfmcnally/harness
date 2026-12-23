"""Antigravity private state storage, native transcript parsing, and workspace trust."""

from __future__ import annotations

from collections import deque
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
import hashlib
import importlib.util
import itertools
import json
import os
from pathlib import Path
import re
import shutil
import stat
import sys
import time
import uuid


def _load_sibling(module_name: str, filename: str):
    cached = sys.modules.get(module_name)
    if cached is not None:
        return cached
    spec = importlib.util.spec_from_file_location(
        module_name, Path(__file__).resolve().with_name(filename)
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(module_name, None)
        raise
    return module


harness_lock = _load_sibling("_harness_session_locks", "harness_lock.py")
_acp = _load_sibling("harness_agy_acp", "harness_agy_acp.py")
_worker = _load_sibling("harness_worker", "harness_worker.py")

MAX_JSON = _acp.MAX_JSON
MAX_SETTINGS = _acp.MAX_SETTINGS
MAX_NATIVE_TAIL = _acp.MAX_NATIVE_TAIL
NATIVE_SCAN_SECONDS = _acp.NATIVE_SCAN_SECONDS
Unavailable = _acp.Unavailable
now = _acp.now
encode = _acp.encode
_reject_json_constant = _acp._reject_json_constant
file_sha256 = _acp.file_sha256
digest = _acp.digest
strict_object = _acp.strict_object
directory = _acp.directory
stamp = _acp.stamp


def read_private(path, maximum=MAX_JSON, *, atomic_snapshot=False):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_nlink not in ({0, 1} if atomic_snapshot else {1})
            or stat.S_IMODE(info.st_mode) != 0o600
            or info.st_size > maximum
        ):
            raise Unavailable("agy-unsafe-file")
        body = os.read(fd, maximum + 1)
        after = os.fstat(fd)
        # Replacing a private state file atomically can unlink the open old
        # inode, changing ctime/nlink without changing any bytes being read.
        # Only managed point-in-time snapshots allow that exact transition.
        unlinked_snapshot = (
            atomic_snapshot
            and after.st_nlink == 0
            and (
                info.st_dev,
                info.st_ino,
                info.st_size,
                info.st_mtime_ns,
                info.st_uid,
                info.st_mode,
            )
            == (
                after.st_dev,
                after.st_ino,
                after.st_size,
                after.st_mtime_ns,
                after.st_uid,
                after.st_mode,
            )
        )
        if len(body) > maximum or (stamp(after) != stamp(info) and not unlinked_snapshot):
            raise Unavailable("agy-file-changed")
        return body, info
    finally:
        os.close(fd)


def write_private(path, value, *, exclusive=False):
    body = encode(value) + b"\n"
    if len(body) > MAX_JSON:
        raise Unavailable("agy-record-limit")
    directory(path.parent, private=True)
    temporary = path if exclusive else path.with_name(".agy-" + uuid.uuid4().hex)
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(body)
            stream.flush()
            os.fsync(stream.fileno())
        if not exclusive:
            os.replace(temporary, path)
        fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    finally:
        if not exclusive and temporary.exists():
            temporary.unlink()


def native_transcript(ns, session_id, limit=100, *, boundary=None, anchor=False):
    """Read an owned session's native tail; never follow links or wake a client.

    Native logs may be 0644. Private managed records retain their stricter reader.
    The read ends at the size observed on open, even when native output appends.
    """
    if str(uuid.UUID(session_id)) != session_id:
        raise Unavailable("agy-native-identity-mismatch")
    parent = ns.config
    identities = []
    for selected_directory in (ns.home, parent):
        info = directory(selected_directory)
        identities.append((selected_directory, (info.st_dev, info.st_ino)))
    for part in ("brain", session_id, ".system_generated", "logs"):
        parent = parent / part
        info = directory(parent)
        identities.append((parent, (info.st_dev, info.st_ino)))
    path = parent / "transcript.jsonl"
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        before = os.fstat(fd)
        if (
            not stat.S_ISREG(before.st_mode)
            or before.st_uid != os.getuid()
            or before.st_nlink != 1
            or stat.S_IMODE(before.st_mode) & 0o022
        ):
            raise Unavailable("agy-native-file-unsafe")
        deadline = time.monotonic() + NATIVE_SCAN_SECONDS

        def read_at(offset, length):
            body = bytearray()
            while len(body) < length:
                if time.monotonic() >= deadline:
                    raise Unavailable("agy-native-scan-deadline")
                chunk = os.pread(fd, min(65536, length - len(body)), offset + len(body))
                if not chunk:
                    raise Unavailable("agy-native-file-shrunk")
                body.extend(chunk)
            return body

        def prefix_hash(length):
            state = hashlib.sha256()
            for offset in range(0, length, 65536):
                state.update(read_at(offset, min(65536, length - offset)))
            return state.hexdigest()

        start = max(0, before.st_size - MAX_NATIVE_TAIL)
        prefix = None
        if boundary is not None:
            start = boundary["snapshot_bytes"]
            if (
                boundary["path"] != str(path)
                or boundary["file_identity"] != [before.st_dev, before.st_ino]
                or boundary["directory_identities"]
                != [[str(p), list(identity)] for p, identity in identities]
                or type(start) is not int
                or not 0 <= start <= before.st_size
                or (start and read_at(start - 1, 1) != b"\n")
            ):
                raise Unavailable("agy-native-append-boundary-unverified")
            prefix = prefix_hash(start)
            if prefix != boundary["snapshot_sha256"]:
                raise Unavailable("agy-native-append-boundary-unverified")
        elif anchor:
            prefix = prefix_hash(before.st_size)
        end = min(before.st_size, start + MAX_NATIVE_TAIL)
        body = read_at(start, end - start)
        # Hash the old prefix twice in bounded chunks, rather than retaining an
        # entire growing transcript. A one-second scan deadline fails closed.
        if (
            prefix is not None
            and prefix_hash(start if boundary is not None else before.st_size) != prefix
        ):
            raise Unavailable("agy-native-append-boundary-unverified")
        if boundary is not None and read_at(start, end - start) != body:
            raise Unavailable("agy-native-append-boundary-unverified")
        after = os.fstat(fd)
        selected = path.lstat()
        if (
            (before.st_dev, before.st_ino) != (selected.st_dev, selected.st_ino)
            or after.st_size < before.st_size
            or after.st_uid != before.st_uid
            or after.st_mode != before.st_mode
            or after.st_nlink != 1
            or (after.st_size == before.st_size and stamp(after) != stamp(before))
        ):
            raise Unavailable("agy-native-file-changed")
        for selected_directory, identity in identities:
            info = directory(selected_directory)
            if (info.st_dev, info.st_ino) != identity:
                raise Unavailable("agy-native-directory-changed")
        snapshot_sha256 = (
            prefix if anchor else hashlib.sha256(body).hexdigest() if not start else None
        )
        offset = start
        if start and boundary is None:
            split = body.find(b"\n")
            offset += split + 1 if split >= 0 else len(body)
            body = body[split + 1 :] if split >= 0 else bytearray()
        incomplete = bool(body and not body.endswith(b"\n"))
        if incomplete:
            body = body[: body.rfind(b"\n") + 1]
        lines = body.splitlines(keepends=True)
        records, offsets = [], []
        selected_lines = lines[:limit] if boundary is not None else lines[-limit:]
        if boundary is None:
            offset += sum(len(line) for line in lines[:-limit])
        for line in selected_lines:
            row = json.loads(line, object_pairs_hook=strict_object)
            if (
                not isinstance(row, dict)
                or type(row.get("step_index")) is not int
                or row["step_index"] < 0
                or not isinstance(row.get("created_at"), str)
                or not isinstance(row.get("type"), str)
            ):
                raise Unavailable("agy-native-transcript-invalid")
            records.append(row)
            offsets.append(offset)
            offset += len(line)
        return {
            "records": records,
            "source": "vendor-transcript",
            "session_id": session_id,
            "path": str(path),
            "file_identity": [before.st_dev, before.st_ino],
            "directory_identities": [[str(p), list(identity)] for p, identity in identities],
            "snapshot_bytes": before.st_size,
            "snapshot_sha256": snapshot_sha256,
            "record_offsets": offsets,
            "prefix_omitted": bool(boundary is None and (start or len(lines) > limit)),
            "suffix_omitted": bool(
                boundary is not None and (end < before.st_size or len(lines) > limit)
            ),
            "incomplete_final_row": incomplete and end == before.st_size,
            "observed_at": now(),
        }
    finally:
        os.close(fd)


def input_boundary(ns, session_id):
    """Optional pre-input full-file anchor; absence never blocks native input."""
    try:
        snapshot = native_transcript(ns, session_id, 1, anchor=True)
        if snapshot["snapshot_sha256"] is None or snapshot["incomplete_final_row"]:
            raise Unavailable("agy-native-append-boundary-unavailable")
        return {
            key: snapshot[key]
            for key in (
                "path",
                "file_identity",
                "directory_identities",
                "snapshot_bytes",
                "snapshot_sha256",
            )
        } | {"last_step": snapshot["records"][-1]["step_index"] if snapshot["records"] else -1}
    except (OSError, ValueError, Unavailable):
        return None


def native_input_text(content, prompt):
    """The measured whole native USER_REQUEST layout; no markup stripping."""
    tags = ("USER_REQUEST", "ADDITIONAL_METADATA", "USER_SETTINGS_CHANGE")
    if not isinstance(content, str) or any(
        f"<{tag}" in prompt or f"</{tag}" in prompt for tag in tags
    ):
        return False
    wrapped = re.fullmatch(
        r"<USER_REQUEST>\n(.*)\n</USER_REQUEST>\n"
        r"<ADDITIONAL_METADATA>\nThe current local time is: ([^\n]+)\.\n</ADDITIONAL_METADATA>"
        r"(?:\n<USER_SETTINGS_CHANGE>\n([^<>]*)\n</USER_SETTINGS_CHANGE>)?\n?",
        content,
        re.DOTALL,
    )
    if wrapped is None or wrapped.group(1) != prompt:
        return False
    try:
        timestamp = datetime.fromisoformat(wrapped.group(2).replace("Z", "+00:00"))
        return timestamp.tzinfo is not None
    except ValueError:
        return False


def input_evidence(ns, session_id, record, request):
    """Confirm only one exact, complete new native input after its saved anchor."""
    prompt_hash = hashlib.sha256(request["prompt"].encode()).hexdigest()
    candidates = [
        row
        for row in record["attempts"]
        if row.get("prompt_sha256") == prompt_hash
        and row.get("state") in {"possible", "completed", "error"}
        and ("correlation" not in request or row.get("correlation") == request["correlation"])
    ]
    if len(candidates) != 1 or not candidates[0].get("native_boundary"):
        return []
    boundary = candidates[0]["native_boundary"]
    try:
        snapshot = native_transcript(ns, session_id, 4096, boundary=boundary)
        if snapshot["suffix_omitted"]:
            return []
        matched = []
        last_step = boundary["last_step"]
        for row, offset in zip(snapshot["records"], snapshot["record_offsets"]):
            if row["step_index"] <= last_step:
                return []
            last_step = row["step_index"]
            if (
                row["type"] == "USER_INPUT"
                and row.get("source") == "USER_EXPLICIT"
                and row.get("status") == "DONE"
                and native_input_text(row.get("content"), request["prompt"])
            ):
                # Fingerprint the native item and its storage/step association,
                # separately from either submitted or decoded text hashes.
                projection = {
                    "session_id": session_id,
                    "path": snapshot["path"],
                    "file_identity": snapshot["file_identity"],
                    "byte_offset": offset,
                    "native_item": row,
                }
                matched.append(
                    {
                        "kind": "user-input",
                        "session_id": session_id,
                        "native_item_id": None,
                        "fingerprint": digest(projection),
                        "source": "vendor-transcript",
                        "submitted_content_sha256": prompt_hash,
                        "native_text_sha256": hashlib.sha256(row["content"].encode()).hexdigest(),
                        "payload_transform": "agy-user-request-v1",
                        "observed_at": snapshot["observed_at"],
                    }
                )
        return matched if len(matched) == 1 else []
    except (OSError, ValueError, KeyError, Unavailable):
        return []


@dataclass(frozen=True)
class Namespace:
    """One selection for settings, ACP argv, locks and managed records."""

    home: Path

    @classmethod
    def selected(cls):
        # Do not interpret native extra-directory, permission or sandbox flags.
        home = Path(os.environ.get("HARNESS_AGY_HOME", str(Path.home() / ".gemini"))).expanduser()
        if not home.is_absolute():
            raise Unavailable("agy-config-selection-unqualified")
        return cls(home)

    @property
    def config(self):
        return self.home / "antigravity-cli"

    @property
    def settings(self):
        return self.config / "settings.json"

    @property
    def key(self):
        return hashlib.sha256(os.fsencode(self.config)).hexdigest()

    def argv(self):
        return [
            executable(),
            "acp",
            "--gemini-dir",
            str(self.home),
            "--app-data-dir",
            "antigravity-cli",
        ]

    @contextmanager
    def settings_lock(self, *, shared=False):
        with harness_lock.namespace_lock("agy-settings", self.config, shared=shared):
            yield

    def state_root(self, *, create=False):
        root = harness_lock.lock_directory() / "agy" / self.key[:24]
        if create:
            harness_lock.lock_directory().mkdir(mode=0o700, parents=True, exist_ok=True)
            root.parent.mkdir(mode=0o700, exist_ok=True)
            root.mkdir(mode=0o700, exist_ok=True)
        if root.exists():
            # Verify each managed component, not merely the leaf.
            for path in (harness_lock.lock_directory(), root.parent, root):
                directory(path, private=True)
        return root


def executable():
    selected = os.environ.get("HARNESS_AGY_BIN", "agy")
    found = shutil.which(selected)
    if found is None or not Path(found).is_file():
        raise Unavailable("agy-executable-unavailable")
    return str(Path(found).resolve(strict=True))


def trust_snapshot(api, cwd, managed_directory, namespace=None):
    ns = namespace or Namespace.selected()
    canonical, identity = api._worker_cwd(cwd)
    managed, managed_identity = api._worker_cwd(managed_directory)
    if canonical != managed or identity != managed_identity:
        raise Unavailable("trust-directory-mismatch")
    try:
        api._check_protected_scope(
            canonical,
            identity,
            (Path.home(), ns.home),
            (ns.home,),
        )
    except Exception as exc:
        if str(exc) == "trust-protected-scope":
            raise Unavailable("trust-protected-scope") from None
        raise
    # Native-created config directories may be 0755. They must be owned and
    # non-writable by others; only private state/receipt directories need 0700.
    try:
        directory(ns.home)
        parent = directory(ns.config)
    except FileNotFoundError:
        raise Unavailable("agy-config-directory-unavailable") from None
    try:
        raw, info = read_private(ns.settings, MAX_SETTINGS)
        value = json.loads(
            raw, object_pairs_hook=strict_object, parse_constant=_reject_json_constant
        )
    except FileNotFoundError:
        raw, info, value = None, None, {}
    except (ValueError, UnicodeError):
        raise Unavailable("trust-config-invalid") from None
    if not isinstance(value, dict):
        raise Unavailable("trust-config-invalid")
    trusted = value.get("trustedWorkspaces", [])
    if not isinstance(trusted, list) or any(
        not isinstance(p, str) or not Path(p).is_absolute() for p in trusted
    ):
        raise Unavailable("trust-config-invalid")
    plan = {
        "schema": "harness.agy-trust-plan.v1",
        "canonical_cwd": str(canonical),
        "directory_identity": {"device": identity[0], "inode": identity[1]},
        "config_directory": {
            "path": str(ns.config),
            "device": parent.st_dev,
            "inode": parent.st_ino,
        },
        "file": str(ns.settings),
        "key": ["trustedWorkspaces", str(canonical)],
        "before": str(canonical) in trusted,
        "after": True,
        "changed": str(canonical) not in trusted,
    }
    plan["plan_sha256"] = digest(plan)
    return ns, plan, value, raw, info


def trust(api, h, request, result):
    ns, plan, value, raw, info = trust_snapshot(api, request["cwd"], request["managed_directory"])
    result["data"]["plan"] = plan
    if request["dry_run"]:
        return
    if plan["plan_sha256"] != request["expected_plan_sha256"]:
        raise Unavailable("trust-plan-changed")
    # The existing one-effect receipt is retained on every possible write.
    receipt_path = api._private_receipts(h) / (
        "agy-trust-" + digest([ns.key, request["correlation"]]) + ".json"
    )
    with ns.settings_lock():
        if os.path.lexists(receipt_path):
            raise Unavailable("trust-receipt-exists")
        _, fresh, value, raw, info = trust_snapshot(
            api, request["cwd"], request["managed_directory"], ns
        )
        if fresh != plan:
            raise Unavailable("trust-plan-changed")
        outcome = {
            "cwd": plan["canonical_cwd"],
            "applied": False,
            "unchanged": not plan["changed"],
            "before_observed": plan["before"],
            "after_observed": plan["before"],
            "receipt": str(receipt_path),
        }
        try:
            receipt = api._WorkerReceipt(
                receipt_path, {"plan": plan, "trust": outcome, "effect": "not_started"}
            )
        except FileExistsError:
            raise Unavailable("trust-receipt-exists") from None
        result["data"]["trust"] = outcome
        try:
            if plan["changed"]:
                value["trustedWorkspaces"] = [
                    *value.get("trustedWorkspaces", []),
                    plan["canonical_cwd"],
                ]
                body = encode(value) + b"\n"
                if len(body) > MAX_SETTINGS:
                    raise Unavailable("trust-config-limit")
                temp_name = ".harness-trust-" + uuid.uuid4().hex
                config_fd = os.open(ns.config, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                temp_created = False
                try:
                    fd = os.open(
                        temp_name,
                        os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                        0o600,
                        dir_fd=config_fd,
                    )
                    temp_created = True
                    with os.fdopen(fd, "wb") as stream:
                        stream.write(body)
                        stream.flush()
                        os.fsync(stream.fileno())
                    _, last, _, last_raw, last_info = trust_snapshot(
                        api, request["cwd"], request["managed_directory"], ns
                    )
                    if (
                        last != plan
                        or last_raw != raw
                        or (stamp(last_info) if last_info else None)
                        != (stamp(info) if info else None)
                    ):
                        raise Unavailable("trust-config-changed")
                    # A noncooperating writer can still race this final check.
                    receipt.save({"plan": plan, "trust": outcome, "effect": "possible"})
                    result.update(
                        dispatch="possible", status="uncertain", reason="trust-write-unverified"
                    )
                    os.replace(
                        temp_name,
                        ns.settings.name,
                        src_dir_fd=config_fd,
                        dst_dir_fd=config_fd,
                    )
                    temp_created = False
                    os.fsync(config_fd)
                    observed, _ = read_private(ns.settings, MAX_SETTINGS)
                    if observed != body:
                        raise Unavailable("trust-write-unverified")
                    outcome.update(applied=True, after_observed=True)
                finally:
                    if temp_created:
                        try:
                            os.unlink(temp_name, dir_fd=config_fd)
                        except FileNotFoundError:
                            pass
                        except OSError:
                            result["cleanup"] = "failed"
                            try:
                                receipt.save(
                                    {
                                        "plan": plan,
                                        "trust": outcome,
                                        "effect": "possible"
                                        if result["dispatch"] == "possible"
                                        else "not_started",
                                        "cleanup": "failed",
                                    }
                                )
                            except OSError:
                                pass
                    os.close(config_fd)
            receipt.save({"plan": plan, "trust": outcome, "effect": "verified"})
            result["data"]["trust"] = outcome
            result.update(status="ok", reason="ok")
        finally:
            receipt.close()


def record_path(ns, session_id):
    if str(uuid.UUID(session_id)) != session_id:
        raise Unavailable("agy-session-id")
    return ns.state_root() / (session_id + ".json")


def _verify_workspace_cwd(ns, raw_cwd):
    """Verify the exact approved canonical workspace directory without device/inode pinning."""
    if not isinstance(raw_cwd, str) or "\0" in raw_cwd:
        raise Unavailable("agy-directory-changed")
    try:
        canonical, identity = _worker._worker_cwd(raw_cwd)
        if str(canonical) != raw_cwd:
            raise Unavailable("agy-directory-changed")
        fd = os.open(canonical, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            info = os.fstat(fd)
            if (
                not stat.S_ISDIR(info.st_mode)
                or (info.st_dev, info.st_ino) != identity
                or info.st_uid != os.getuid()
                or stat.S_IMODE(info.st_mode) & 0o002
            ):
                raise Unavailable("agy-directory-changed")
        finally:
            os.close(fd)
        _worker._check_protected_scope(canonical, identity, (Path.home(), ns.home), (ns.home,))
    except (OSError, ValueError, _worker._core.Unavailable):
        raise Unavailable("agy-directory-changed") from None


def load(ns, session_id):
    path = record_path(ns, session_id)
    raw, _ = read_private(path, atomic_snapshot=True)
    value = json.loads(raw, object_pairs_hook=strict_object)
    if (
        value.get("schema") != "harness.agy-session.v1"
        or value.get("session_id") != session_id
        or value.get("namespace") != str(ns.config)
    ):
        raise Unavailable("agy-record-identity-mismatch")
    _verify_workspace_cwd(ns, value.get("cwd"))
    return value


def save(ns, record):
    events = record.get("events")
    if isinstance(events, list) and len(encode(record)) + 1 > MAX_JSON:
        trimmed = list(events)
        while trimmed and len(encode({**record, "events": trimmed})) + 1 > MAX_JSON:
            trimmed.pop(0)
        record["events"] = trimmed
    write_private(record_path(ns, record["session_id"]), record)


def compaction_observation(ns, session_id, boundary_id):
    """Read one saved request and independent native checkpoint; never wake or send."""
    if not isinstance(boundary_id, str) or not re.fullmatch(r"[0-9a-f]{64}", boundary_id):
        raise Unavailable("agy-compaction-identity-invalid")
    raw, _ = read_private(ns.state_root() / ("attempt-" + boundary_id + ".json"))
    attempt = json.loads(raw, object_pairs_hook=strict_object)
    if (
        attempt.get("session_id") != session_id
        or attempt.get("kind") != "compact"
        or digest([session_id, attempt.get("correlation")]) != boundary_id
    ):
        raise Unavailable("agy-compaction-identity-mismatch")
    data = {
        "attempted": attempt["state"] != "not_started",
        "acknowledged": False,
        "terminal": "unknown",
        "boundary_id": boundary_id,
        "source": "native-transcript-checkpoint",
        "checkpoint_fingerprint": None,
        "step_index": None,
    }
    boundary = attempt.get("native_boundary")
    if not boundary or not data["attempted"]:
        return data
    try:
        snapshot = native_transcript(ns, session_id, 4096, boundary=boundary)
        rows = snapshot["records"]
        last = boundary["last_step"]
        input_seen = False
        for row, offset in zip(rows, snapshot["record_offsets"]):
            if row["step_index"] <= last:
                return data
            last = row["step_index"]
            if row["type"] == "USER_INPUT":
                if input_seen or not (
                    row.get("source") == "USER_EXPLICIT"
                    and row.get("status") == "DONE"
                    and native_input_text(row.get("content"), "/compact")
                ):
                    return data
                input_seen = True
                data["acknowledged"] = True
            if not (
                input_seen
                and row["type"] == "CHECKPOINT"
                and row.get("source") == "SYSTEM"
                and row.get("status") == "DONE"
            ):
                continue
            data.update(
                terminal="completed",
                step_index=row["step_index"],
                checkpoint_fingerprint=digest(
                    {
                        "session_id": session_id,
                        "path": snapshot["path"],
                        "file_identity": snapshot["file_identity"],
                        "byte_offset": offset,
                        "native_item": row,
                    }
                ),
            )
            # Later turns do not change the already-completed native interval.
            return data
    except (OSError, ValueError, KeyError, Unavailable):
        pass  # Lost/ambiguous observation never changes or repeats the request.
    return data


def managed_sessions(ns, skipped=None):
    root = ns.state_root()
    if not root.exists():
        return []
    paths = list(itertools.islice(root.glob("????????-????-????-????-????????????.json"), 1001))
    if len(paths) > 1000:
        if skipped is None:
            raise Unavailable("agy-managed-inventory-limit")
        skipped["unverified"] += 1  # At least one omitted; total is unknown.
        paths = paths[:1000]
    rows = []
    for path in paths:
        if path.name.startswith("launch-") or path.name.startswith("attempt-"):
            continue
        try:
            rows.append(load(ns, path.stem))
        except (OSError, ValueError, KeyError, TypeError, AttributeError, Unavailable) as exc:
            if skipped is None:
                raise Unavailable("agy-managed-inventory-incomplete") from exc
            key = (
                "unreadable"
                if isinstance(exc, OSError)
                else "identity_mismatch"
                if isinstance(exc, Unavailable)
                else "unverified"
            )
            skipped[key] += 1
    return rows
