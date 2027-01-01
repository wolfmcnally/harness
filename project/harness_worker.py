"""Named worker creation, Claude trust planning/application, and private receipts."""

from __future__ import annotations

import errno
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import stat
import sys
import tempfile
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


_core = _load_sibling("harness_core", "harness_core.py")


def _worker_cwd(value):
    if (
        not isinstance(value, str)
        or not value
        or len(value) > 4096
        or not Path(value).is_absolute()
    ):
        raise ValueError("cwd")
    try:
        directory = Path(value).resolve(strict=True)
        info = directory.stat()
        if sys.platform == "darwin":
            # realpath preserves case aliases; use the kernel's path for the
            # exact directory descriptor, without changing the caller's cwd.
            import fcntl

            fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                info = os.fstat(fd)
                if os.fpathconf(fd, "PC_PATH_MAX") != 1024:
                    raise OSError("directory-path-bound")
                physical = fcntl.fcntl(fd, fcntl.F_GETPATH, b"\0" * 1024).split(b"\0", 1)[0]
                directory = Path(os.fsdecode(physical))
                current = directory.stat()
                if not directory.is_absolute() or (current.st_dev, current.st_ino) != (
                    info.st_dev,
                    info.st_ino,
                ):
                    raise OSError("directory-changed")
            finally:
                os.close(fd)
        if not stat.S_ISDIR(info.st_mode) or not os.access(directory, os.R_OK | os.X_OK):
            raise OSError("directory")
    except OSError:
        raise _core.Unavailable("cwd-unavailable") from None
    return directory, (info.st_dev, info.st_ino)


def resolve_worker_name(h, cwd, project=None, name=None, constraint=None):
    """Resolve one display name; namespace reservation belongs to the caller."""
    directory, _ = _worker_cwd(cwd)
    prefix = None
    source = "explicit" if name is not None else "project" if project is not None else "generated"
    if name is None:
        prefix = (
            project
            if project is not None
            else re.sub("[^a-z0-9]+", "-", directory.name.lower()).strip("-")
        )
        try:
            h.check_name(prefix)
        except h.HarnessError:
            raise _core.Unavailable("name-prefix-unavailable") from None
        if constraint and (not re.fullmatch(r"[a-z0-9][a-z0-9-]*", prefix) or len(prefix) > 59):
            raise _core.Unavailable("name-constraint-violated")
        try:
            from coolname import generate_slug
        except ImportError:
            raise _core.Unavailable("naming-dependency-unavailable") from None

        for _ in range(5 if constraint else 1):
            name = prefix + "-" + generate_slug(2)
            if not constraint or re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}", name):
                break
    try:
        h.check_name(name)
    except h.HarnessError:
        raise _core.Unavailable("name-constraint-violated") from None
    if constraint and not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}", name):
        raise _core.Unavailable("name-constraint-violated")
    return {"name": name, "source": source, "prefix": prefix, "canonical_cwd": str(directory)}


def _file_stamp(info):
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _safe_directory(directory, *, private=False):
    if directory.resolve(strict=True) != directory:
        raise _core.Unavailable("unsafe-worker-state")
    info = directory.lstat()
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.getuid()
        or stat.S_IMODE(info.st_mode) & (0o077 if private else 0o022)
    ):
        raise _core.Unavailable("unsafe-worker-state")
    return info


def _private_receipts(h):
    root = h.lock_directory().resolve()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    _safe_directory(root, private=True)
    directory = root / "receipts"
    directory.mkdir(mode=0o700, exist_ok=True)
    _safe_directory(directory, private=True)
    return directory


class _WorkerReceipt:
    """Exclusive retained write-ahead evidence, never an authorization token."""

    def __init__(self, path, initial):
        self.path = Path(path)
        _safe_directory(self.path.parent)
        self.directory_fd = os.open(self.path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        self.info = os.fstat(self.directory_fd)
        self.raw = b""
        try:
            fd = os.open(
                self.path.name,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                0o600,
                dir_fd=self.directory_fd,
            )
            # A partial reservation is retained and refuses future replay.
            with os.fdopen(fd, "wb") as stream:
                self.raw = self._encode(initial)
                stream.write(self.raw)
                stream.flush()
                os.fsync(stream.fileno())
            os.fsync(self.directory_fd)
        except BaseException:
            os.close(self.directory_fd)
            raise

    @staticmethod
    def _encode(value):
        raw = (json.dumps(value, ensure_ascii=False, separators=(",", ":")) + "\n").encode()
        if len(raw) > 65536:
            raise _core.Unavailable("worker-receipt-limit")
        return raw

    def save(self, value):
        raw = self._encode(value)
        info = self.path.lstat()
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != 0o600
            or info.st_size != len(self.raw)
            or self.path.read_bytes() != self.raw
            or _file_stamp(self.path.parent.stat())[:2] != _file_stamp(self.info)[:2]
        ):
            raise _core.Unavailable("worker-receipt-changed")
        temporary = ".receipt-" + uuid.uuid4().hex
        fd = os.open(
            temporary,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
            0o600,
            dir_fd=self.directory_fd,
        )
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(
                temporary,
                self.path.name,
                src_dir_fd=self.directory_fd,
                dst_dir_fd=self.directory_fd,
            )
            self.raw = raw
            os.fsync(self.directory_fd)
        finally:
            try:
                os.unlink(temporary, dir_fd=self.directory_fd)
            except FileNotFoundError:
                pass

    def close(self):
        os.close(self.directory_fd)


def _strict_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate-key")
        result[key] = value
    return result


def _check_protected_scope(directory, identity, boundaries, protected_trees):
    """Refuse root, protected boundary ancestors, and protected trees by device/inode."""
    if directory == Path(directory.anchor):
        raise _core.Unavailable("trust-protected-scope")
    for boundary in boundaries:
        try:
            resolved = boundary.resolve(strict=True)
        except OSError:
            resolved = boundary
        if directory == resolved or directory in resolved.parents:
            raise _core.Unavailable("trust-protected-scope")
        try:
            if any(
                identity == _file_stamp(parent.stat())[:2]
                for parent in (resolved, *resolved.parents)
            ):
                raise _core.Unavailable("trust-protected-scope")
        except OSError:
            pass
    for tree in protected_trees:
        if directory == tree or tree in directory.parents:
            raise _core.Unavailable("trust-protected-scope")
        if tree.exists():
            tree_identity = _file_stamp(tree.stat())[:2]
            if any(
                tree_identity == _file_stamp(parent.stat())[:2]
                for parent in (directory, *directory.parents)
            ):
                raise _core.Unavailable("trust-protected-scope")


def _trust_snapshot(cwd):
    """Read exact configuration, without inventing management evidence or permission."""
    directory, identity = _worker_cwd(cwd)
    home = Path.home().resolve(strict=True)
    config = Path(os.environ.get("CLAUDE_CONFIG_DIR") or home).expanduser()
    if not config.is_absolute():
        raise _core.Unavailable("trust-config-selection-unqualified")
    namespace = Path(os.environ.get("CLAUDE_CONFIG_DIR") or home / ".claude").expanduser()
    config_home = namespace.parent if namespace.name == ".claude" else namespace
    _check_protected_scope(
        directory,
        identity,
        (home, config_home.resolve(strict=True)),
        (namespace,),
    )
    if os.environ.get("CLAUDE_CODE_IGNORE_PERSISTED_TRUST") or os.environ.get(
        "CLAUDE_CODE_CUSTOM_OAUTH_URL"
    ):
        raise _core.Unavailable("trust-config-selection-unqualified")
    try:
        config_info = _safe_directory(config)
        config, config_identity = _worker_cwd(str(config))
        if config_identity != _file_stamp(config_info)[:2]:
            raise _core.Unavailable("trust-config-changed")
    except _core.Unavailable as exc:
        if str(exc) == "unsafe-worker-state":
            raise _core.Unavailable("trust-config-unsafe") from None
        raise
    if os.path.lexists(namespace / ".config.json"):
        raise _core.Unavailable("trust-config-selection-unqualified")
    file = config / ".claude.json"
    raw, info, value = b"", None, {}
    try:
        fd = os.open(file, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        pass
    else:
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.getuid()
                or info.st_nlink != 1
                or stat.S_IMODE(info.st_mode) & 0o022
                or info.st_size > _core.MAX_SCAN
            ):
                raise _core.Unavailable("trust-config-unsafe")
            raw = stream.read(_core.MAX_SCAN + 1)
            if len(raw) > _core.MAX_SCAN or _file_stamp(os.fstat(stream.fileno())) != _file_stamp(
                info
            ):
                raise _core.Unavailable("trust-config-changed")
        try:
            value = json.loads(
                raw,
                object_pairs_hook=_strict_object,
                parse_constant=lambda _: (_ for _ in ()).throw(ValueError("constant")),
            )
        except (ValueError, UnicodeError):
            raise _core.Unavailable("trust-config-invalid") from None
    if not isinstance(value, dict) or not isinstance(value.get("projects", {}), dict):
        raise _core.Unavailable("trust-config-invalid")
    project = value.get("projects", {}).get(str(directory), {})
    if not isinstance(project, dict):
        raise _core.Unavailable("trust-config-invalid")
    before = project.get("hasTrustDialogAccepted")
    if before is not None and type(before) is not bool:
        raise _core.Unavailable("trust-config-invalid")
    try:
        _, observed_identity = _worker_cwd(str(directory))
    except (OSError, _core.Unavailable):
        raise _core.Unavailable("trust-directory-changed") from None
    if observed_identity != identity:
        raise _core.Unavailable("trust-directory-changed")
    try:
        if _file_stamp(_safe_directory(config))[:2] != config_identity:
            raise _core.Unavailable("trust-config-changed")
    except _core.Unavailable as exc:
        if str(exc) == "unsafe-worker-state":
            raise _core.Unavailable("trust-config-unsafe") from None
        raise
    try:
        str(directory).encode("utf-8")
    except UnicodeError:
        raise _core.Unavailable("cwd-unavailable") from None
    try:
        str(config).encode("utf-8")
    except UnicodeError:
        raise _core.Unavailable("trust-config-selection-unqualified") from None
    plan = {
        "schema": "harness.worker-trust-plan.v1",
        "canonical_cwd": str(directory),
        "directory_identity": {"device": identity[0], "inode": identity[1]},
        "config_directory": {
            "path": str(config),
            "device": config_identity[0],
            "inode": config_identity[1],
        },
        "file": str(file),
        "key": ["projects", str(directory), "hasTrustDialogAccepted"],
        "before": before,
        "after": True,
        "changed": before is not True,
    }
    encoded = json.dumps(plan, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
        "utf-8"
    )
    plan["plan_sha256"] = hashlib.sha256(encoded).hexdigest()
    return plan, value, raw, info, identity


def _managed_trust_snapshot(cwd, managed_directory):
    directory, identity = _worker_cwd(cwd)
    managed, managed_identity = _worker_cwd(managed_directory)
    if directory != managed or identity != managed_identity:
        raise _core.Unavailable("trust-directory-mismatch")
    snapshot = _trust_snapshot(str(directory))
    if snapshot[-1] != identity:
        raise _core.Unavailable("trust-directory-changed")
    return snapshot


def trust_managed_directory(request, h, budget, result):
    try:
        plan, value, raw, info, identity = _managed_trust_snapshot(
            request["cwd"], request["managed_directory"]
        )
    except OSError:
        raise _core.Unavailable("trust-config-unsafe") from None
    result["data"] = {"plan": plan}
    if request["dry_run"]:
        return
    expected = request["expected_plan_sha256"]
    receipt_path = _private_receipts(h) / (
        "trust-" + hashlib.sha256(request["correlation"].encode()).hexdigest() + ".json"
    )
    binding = hashlib.sha256(json.dumps([plan["file"], plan["key"], expected]).encode()).hexdigest()
    trust = {
        "cwd": plan["key"][1],
        "applied": False,
        "unchanged": False,
        "before_observed": plan["before"],
        "after_observed": None,
        "receipt": str(receipt_path),
    }
    record = {
        "schema": "harness.worker-trust.v1",
        "binding": binding,
        "trust": trust,
        "dispatch": "not_started",
        "status": "unavailable",
        "reason": "trust-not-applied",
        "cleanup": "not_needed",
    }
    try:
        receipt = _WorkerReceipt(receipt_path, record)
    except FileExistsError:
        try:
            old = receipt_path.lstat()
            if (
                not stat.S_ISREG(old.st_mode)
                or old.st_nlink != 1
                or old.st_uid != os.getuid()
                or stat.S_IMODE(old.st_mode) != 0o600
                or old.st_size > 65536
            ):
                raise ValueError("receipt")
            stored = json.loads(receipt_path.read_bytes())
            if not isinstance(stored, dict):
                raise ValueError("receipt")
            if (
                stored.get("schema") != "harness.worker-trust.v1"
                or stored.get("status") not in {"ok", "unavailable", "uncertain"}
                or stored.get("dispatch") not in {"not_started", "possible"}
                or stored.get("cleanup") not in {"not_needed", "failed"}
                or not isinstance(stored.get("reason"), str)
                or len(stored["reason"]) > 200
                or not isinstance(stored.get("trust"), dict)
            ):
                raise ValueError("receipt")
            if stored.get("binding") != binding:
                raise _core.Unavailable("trust-receipt-mismatch")
            retained = stored["trust"]
            if (
                set(retained) != set(trust)
                or retained["cwd"] != trust["cwd"]
                or retained["receipt"] != str(receipt_path)
                or any(type(retained[k]) is not bool for k in ("applied", "unchanged"))
                or any(
                    retained[k] is not None and type(retained[k]) is not bool
                    for k in ("before_observed", "after_observed")
                )
            ):
                raise ValueError("receipt")
            result.update(
                status=stored["status"],
                reason="trust-receipt-exists",
                dispatch=stored["dispatch"],
                cleanup=stored["cleanup"],
                data={
                    "trust": stored["trust"],
                    "receipt_outcome": {"status": stored["status"], "reason": stored["reason"]},
                },
            )
            return
        except (ValueError, KeyError, TypeError):
            raise _core.Unavailable("trust-receipt-invalid") from None
    lock, lock_info, stage, possible = Path(plan["file"] + ".lock"), None, None, False
    config_fd = None
    result["data"] = {"trust": trust}
    try:
        budget.left()
        if plan["plan_sha256"] != expected:
            raise _core.Unavailable("trust-plan-changed")
        try:
            lock.mkdir(mode=0o700)
        except FileExistsError:
            raise _core.Unavailable("trust-config-busy") from None
        lock_info = lock.lstat()
        started = time.monotonic()
        fresh, value, raw, info, identity = _managed_trust_snapshot(
            request["cwd"], request["managed_directory"]
        )
        if fresh["plan_sha256"] != expected:
            raise _core.Unavailable("trust-plan-changed")
        config_fd = os.open(lock.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        descriptor_identity = _file_stamp(os.fstat(config_fd))[:2]
        expected_identity = (
            fresh["config_directory"]["device"],
            fresh["config_directory"]["inode"],
        )
        if (
            descriptor_identity != expected_identity
            or descriptor_identity != _file_stamp(lock.parent.stat())[:2]
        ):
            raise _core.Unavailable("trust-config-changed")
        if fresh["before"] is True:
            trust.update(unchanged=True, after_observed=True)
        else:
            value.setdefault("projects", {}).setdefault(fresh["key"][1], {})[
                "hasTrustDialogAccepted"
            ] = True
            data = (
                json.dumps(value, ensure_ascii=False, allow_nan=False, indent=2) + "\n"
            ).encode()
            if len(data) > _core.MAX_SCAN:
                raise _core.Unavailable("trust-config-limit")
            stage = ".harness-trust-" + uuid.uuid4().hex
            fd = os.open(
                stage, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600, dir_fd=config_fd
            )
            with os.fdopen(fd, "wb") as stream:
                os.fchmod(stream.fileno(), stat.S_IMODE(info.st_mode) if info else 0o600)
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            last, _, current, current_info, current_identity = _managed_trust_snapshot(
                request["cwd"], request["managed_directory"]
            )
            if (
                last != fresh
                or current != raw
                or current_identity != identity
                or (None if current_info is None else _file_stamp(current_info))
                != (None if info is None else _file_stamp(info))
            ):
                raise _core.Unavailable("trust-config-changed")
            budget.left()
            if time.monotonic() - started > 1:
                raise _core.Unavailable("trust-write-deadline")
            record.update(dispatch="possible", status="uncertain", reason="trust-write-unverified")
            receipt.save(record)
            budget.left()
            if (
                time.monotonic() - started > 1
                or _file_stamp(lock.lstat())[:2] != _file_stamp(lock_info)[:2]
            ):
                raise _core.Unavailable("trust-write-refused")
            possible = True
            result.update(dispatch="possible", status="uncertain", reason="trust-write-unverified")
            os.replace(stage, Path(fresh["file"]).name, src_dir_fd=config_fd, dst_dir_fd=config_fd)
            stage = None
            os.fsync(config_fd)
            after, after_value, _, _, after_identity = _managed_trust_snapshot(
                request["cwd"], request["managed_directory"]
            )
            if after["before"] is not True or after_value != value or after_identity != identity:
                raise _core.Unavailable("trust-write-unverified")
            trust.update(applied=True, after_observed=True)
        result.update(status="ok", reason="ok")
        record.update(status="ok", reason="ok")
        receipt.save(record)
    except (OSError, ValueError, _core.Unavailable, TimeoutError) as exc:
        reason = (
            "trust-write-unverified"
            if possible
            else str(exc)
            if isinstance(exc, _core.Unavailable)
            else "trust-preparation-unavailable"
        )
        result.update(status="uncertain" if possible else "unavailable", reason=reason)
        record.update(status=result["status"], reason=reason, dispatch=result["dispatch"])
        try:
            receipt.save(record)
        except (OSError, ValueError, _core.Unavailable):
            result.update(
                status="uncertain" if possible else "unavailable",
                reason="worker-receipt-unavailable",
            )
    finally:
        try:
            if stage is not None:
                os.unlink(stage, dir_fd=config_fd)
            if lock_info is not None:
                if _file_stamp(lock.lstat())[:2] != _file_stamp(lock_info)[:2]:
                    raise OSError("owned lock changed")
                lock.rmdir()
        except OSError:
            result.update(cleanup="failed", reason="trust-cleanup-unverified")
            record.update(status=result["status"], reason=result["reason"], cleanup="failed")
            try:
                receipt.save(record)
            except (OSError, ValueError, _core.Unavailable):
                result["reason"] = "worker-receipt-unavailable"
        finally:
            if config_fd is not None:
                os.close(config_fd)
            receipt.close()


def new_worker_creation(
    h,
    vendor,
    prompt,
    model,
    effort,
    *,
    cwd,
    name=None,
    project=None,
    receipt_path=None,
    input_correlation=None,
    execution_mode=None,
):
    """One creation attempt. Persistent intent and native identity are separate."""
    if execution_mode is not None and (vendor != "agy" or execution_mode != "auto"):
        raise ValueError("execution-mode")
    if receipt_path is not None and os.path.lexists(receipt_path):
        raise _core.Unavailable("creation-receipt-exists")
    chosen = resolve_worker_name(h, cwd, project, name)
    directory, identity = _worker_cwd(chosen["canonical_cwd"])
    operation_id = uuid.uuid4().hex
    path = (
        Path(receipt_path)
        if receipt_path is not None
        else _private_receipts(h) / ("new-" + operation_id + ".json")
    )
    if not path.is_absolute():
        raise ValueError("receipt-path")
    path = path.parent.resolve(strict=True) / path.name
    record = {
        "schema": "harness.creation.v1",
        "operation_id": operation_id,
        "vendor": vendor,
        **chosen,
        "receipt": str(path),
        "creation": "not_started",
        "session_id": None,
        "naming": "requested",
        "status": "unavailable",
        "reason": "creation-not-started",
    }
    if vendor in {"agy", "grok"}:
        record.update(
            input_state="not_requested" if prompt is None else "not_started",
            input_correlation=(input_correlation or uuid.uuid4().hex)
            if prompt is not None
            else None,
        )
    receipt = _WorkerReceipt(path, record)
    try:
        if vendor == "agy":
            try:
                _core._agy_module()._require_pinned_runtime()
            except _core._agy_module().Unavailable as exc:
                raise _core.Unavailable(str(exc)) from None
        elif vendor == "grok":
            try:
                _core._grok_module()._require_pinned_runtime()
            except _core._grok_module().Unavailable as exc:
                raise _core.Unavailable(str(exc)) from None
        else:
            _core.require_qualified_runtime_if_pinned(
                vendor, shutil.which(h.cli(vendor)) or h.cli(vendor)
            )
        if vendor in {"claude", "agy", "grok"}:
            request = {
                "protocol": _core.PROTOCOL,
                "operation": "worker_trust",
                "target": {"vendor": vendor},
                "cwd": str(directory),
                "managed_directory": str(directory),
                "dry_run": True,
            }
            preflight = _core._api_module().handle_request(request, h)
            record["trust_preflight"] = preflight
            record["trust"] = preflight
            receipt.save(record)
            if preflight["status"] != "ok" or preflight["cleanup"] != "not_needed":
                raise _core.Unavailable(preflight["reason"])
            plan = preflight["data"]["plan"]
            if plan["directory_identity"] != {"device": identity[0], "inode": identity[1]}:
                raise _core.Unavailable("cwd-changed")
            record["trust_plan"] = plan
            receipt.save(record)
            request.update(
                dry_run=False,
                expected_plan_sha256=plan["plan_sha256"],
                correlation=operation_id,
            )
            outcome = _core._api_module().handle_request(request, h)
            record["trust"] = outcome
            receipt.save(record)
            if outcome["status"] != "ok" or outcome.get("cleanup") == "failed":
                raise _core.Unavailable(outcome["reason"])
            if vendor == "agy":
                _, before_launch, _, _, _ = _core._agy_call(
                    "trust_snapshot",
                    _core._agy_api(),
                    str(directory),
                    str(directory),
                )
                observed_identity = (
                    before_launch["directory_identity"]["device"],
                    before_launch["directory_identity"]["inode"],
                )
            elif vendor == "grok":
                _, before_launch, _, _, _ = _core._grok_call(
                    "trust_snapshot",
                    _core._agy_api(),
                    str(directory),
                    str(directory),
                )
                observed_identity = (
                    before_launch["directory_identity"]["device"],
                    before_launch["directory_identity"]["inode"],
                )
            else:
                before_launch, _, _, _, observed_identity = _managed_trust_snapshot(
                    str(directory), str(directory)
                )
            record["trust_before_launch"] = before_launch["before"]
            if (
                before_launch["before"] is not True
                or observed_identity != identity
                or before_launch["config_directory"] != plan["config_directory"]
            ):
                raise _core.Unavailable("trust-before-launch-unverified")
        if _worker_cwd(str(directory))[1] != identity:
            raise _core.Unavailable("cwd-changed")
        record.update(creation="possible", status="uncertain", reason="creation-unverified")
        receipt.save(record)
        try:
            if vendor == "agy":
                native_id = _core._agy_call(
                    "new",
                    _core._agy_api(),
                    h,
                    prompt,
                    chosen["name"],
                    model,
                    effort,
                    cwd=str(directory),
                    input_correlation=record["input_correlation"],
                    execution_mode=execution_mode,
                    creation_evidence=record.setdefault("creation_settings", {}),
                )
                if prompt is not None:
                    record["input_state"] = "possible"
            elif vendor == "grok":
                native_id = _core._grok_call(
                    "new",
                    _core._agy_api(),
                    h,
                    prompt,
                    chosen["name"],
                    model,
                    effort,
                    cwd=str(directory),
                    input_correlation=record["input_correlation"],
                    creation_evidence=record.setdefault("creation_settings", {}),
                )
                if prompt is not None:
                    record["input_state"] = "possible"
            else:
                native = {"claude": h.claude_new, "codex": h.codex_new}[vendor]
                native_id = native(prompt, chosen["name"], model, effort, cwd=str(directory))
            record.update(
                session_id=h.sid(native_id),
                creation="created",
                status="ok",
                reason="ok",
                naming="verified"
                if vendor in {"codex", "grok"}
                else "harness-metadata"
                if vendor == "agy"
                else "requested",
            )
        except (h.HarnessError, OSError, TimeoutError) as exc:
            pre_create_reason = getattr(exc, "pre_create_reason", None) or getattr(
                exc, "model_resolution_reason", None
            )
            if pre_create_reason is not None:
                # Only the Codex pre-thread/start path can supply this evidence.
                record.update(
                    creation="not_started",
                    status="uncertain"
                    if record.get("trust", {}).get("dispatch") == "possible"
                    else "unavailable",
                    reason=pre_create_reason,
                )
            created = getattr(exc, "created_session_id", None)
            if created is not None:
                record.update(
                    session_id=h.sid(created),
                    creation="created",
                    naming=getattr(exc, "naming_outcome", None) or "unverified",
                    reason="naming-unverified"
                    if getattr(exc, "naming_outcome", None)
                    else str(exc)
                    if vendor in {"agy", "grok"}
                    else "created-input-unverified",
                )
                if vendor in {"agy", "grok"} and str(exc) in {
                    "agy-created-input-unverified",
                    "grok-created-input-unverified",
                }:
                    record["input_state"] = "possible"
                if vendor in {"agy", "grok"} and getattr(exc, "input_state", None) is not None:
                    record["input_state"] = exc.input_state
            # Never infer no effect from a failed launcher, or echo vendor output.
        receipt.save(record)
    except (OSError, ValueError, _core.Unavailable, TimeoutError) as exc:
        effect_possible = (
            record["creation"] != "not_started"
            or record.get("trust", {}).get("dispatch", "not_started") == "possible"
        )
        record.update(
            status="uncertain" if effect_possible else "unavailable",
            reason=str(exc)
            if isinstance(exc, _core.Unavailable)
            else "creation-unverified"
            if effect_possible
            else "creation-preparation-unavailable",
        )
        try:
            receipt.save(record)
        except (OSError, ValueError, _core.Unavailable):
            record.update(status="uncertain", reason="worker-receipt-unavailable")
    finally:
        receipt.close()
    return record
