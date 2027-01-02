"""Grok Build private state storage, native session readers, and folder trust."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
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
import tomllib
import urllib.parse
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
_base = _load_sibling("harness_agy_acp", "harness_agy_acp.py")
_worker = _load_sibling("harness_worker", "harness_worker.py")

MAX_JSON = _base.MAX_JSON
MAX_SETTINGS = _base.MAX_SETTINGS
MAX_NATIVE_TAIL = _base.MAX_NATIVE_TAIL
NATIVE_SCAN_SECONDS = _base.NATIVE_SCAN_SECONDS
Unavailable = _base.Unavailable
now = _base.now
encode = _base.encode
_reject_json_constant = _base._reject_json_constant
file_sha256 = _base.file_sha256
digest = _base.digest
strict_object = _base.strict_object
stamp = _base.stamp


def directory(value, *, private=False):
    path = Path(value).expanduser().absolute()
    info = path.lstat()
    if (
        path.resolve(strict=True) != path
        or not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.getuid()
        or stat.S_IMODE(info.st_mode) & (0o077 if private else 0o022)
    ):
        raise Unavailable("grok-unsafe-directory")
    return info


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
            raise Unavailable("grok-unsafe-file")
        body = os.read(fd, maximum + 1)
        after = os.fstat(fd)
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
            raise Unavailable("grok-file-changed")
        return body, info
    finally:
        os.close(fd)


def read_native_file(path, maximum=MAX_SETTINGS):
    """Read an owner-only non-group/world-writable native file without following symlinks."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_nlink != 1
            or stat.S_IMODE(info.st_mode) & 0o022
            or info.st_size > maximum
        ):
            raise Unavailable("grok-native-file-unsafe")
        body = os.read(fd, maximum + 1)
        after = os.fstat(fd)
        if len(body) > maximum or stamp(after) != stamp(info):
            raise Unavailable("grok-native-file-changed")
        return body, info
    finally:
        os.close(fd)


def write_private(path, value, *, exclusive=False):
    body = encode(value) + b"\n"
    if len(body) > MAX_JSON:
        raise Unavailable("grok-record-limit")
    directory(path.parent, private=True)
    temporary = path if exclusive else path.with_name(".grok-" + uuid.uuid4().hex)
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(body)
            stream.flush()
            os.fsync(stream.fileno())
        if not exclusive:
            os.replace(temporary, path)
        dir_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    finally:
        if not exclusive and temporary.exists():
            temporary.unlink()


@dataclass(frozen=True)
class Namespace:
    """One selection for GROK_HOME, ACP argv, locks and managed records."""

    home: Path

    @classmethod
    def selected(cls):
        raw = (
            os.environ.get("HARNESS_GROK_HOME")
            or os.environ.get("GROK_HOME")
            or str(Path.home() / ".grok")
        )
        home = Path(raw).expanduser()
        if not home.is_absolute():
            raise Unavailable("grok-config-selection-unqualified")
        return cls(home)

    @property
    def config(self):
        return self.home

    @property
    def trust_file(self):
        return self.home / "trusted_folders.toml"

    @property
    def sessions_dir(self):
        return self.home / "sessions"

    @property
    def key(self):
        return hashlib.sha256(os.fsencode(self.config)).hexdigest()

    def argv(self):
        return [executable(), "agent", "--no-leader", "stdio"]

    def env(self):
        return {**os.environ, "GROK_HOME": str(self.home)}

    @contextmanager
    def settings_lock(self, *, shared=False):
        with harness_lock.namespace_lock("grok-settings", self.config, shared=shared):
            yield

    def state_root(self, *, create=False):
        root = harness_lock.lock_directory() / "grok" / self.key[:24]
        if create:
            harness_lock.lock_directory().mkdir(mode=0o700, parents=True, exist_ok=True)
            root.parent.mkdir(mode=0o700, exist_ok=True)
            root.mkdir(mode=0o700, exist_ok=True)
        if root.exists():
            for path in (harness_lock.lock_directory(), root.parent, root):
                directory(path, private=True)
        return root


def executable():
    selected = os.environ.get("HARNESS_GROK_BIN", "grok")
    found = shutil.which(selected)
    if found is None or not Path(found).is_file():
        raise Unavailable("grok-executable-unavailable")
    return str(Path(found).resolve(strict=True))


def _encode_cwd_variants(cwd):
    primary = urllib.parse.quote(cwd, safe="-_.~")
    alt = urllib.parse.quote(cwd, safe="")
    return [primary] if primary == alt else [primary, alt]


def session_directory(ns, cwd, session_id):
    """Locate and verify the safe owner-only native session directory."""
    if str(uuid.UUID(session_id)) != session_id:
        raise Unavailable("grok-native-identity-mismatch")
    identities = []
    home_info = directory(ns.home)
    identities.append((ns.home, (home_info.st_dev, home_info.st_ino)))
    sessions_info = directory(ns.sessions_dir)
    identities.append((ns.sessions_dir, (sessions_info.st_dev, sessions_info.st_ino)))
    for encoded in _encode_cwd_variants(cwd):
        cwd_dir = ns.sessions_dir / encoded
        if not os.path.lexists(cwd_dir):
            continue
        cwd_info = directory(cwd_dir)
        sdir = cwd_dir / session_id
        if not os.path.lexists(sdir):
            continue
        sdir_info = directory(sdir)
        return sdir, [
            *identities,
            (cwd_dir, (cwd_info.st_dev, cwd_info.st_ino)),
            (sdir, (sdir_info.st_dev, sdir_info.st_ino)),
        ]
    raise FileNotFoundError(ns.sessions_dir / _encode_cwd_variants(cwd)[0] / session_id)


def cwd_directory(ns, cwd):
    """Locate and verify the safe owner-only per-cwd sessions directory."""
    identities = []
    home_info = directory(ns.home)
    identities.append((ns.home, (home_info.st_dev, home_info.st_ino)))
    sessions_info = directory(ns.sessions_dir)
    identities.append((ns.sessions_dir, (sessions_info.st_dev, sessions_info.st_ino)))
    for encoded in _encode_cwd_variants(cwd):
        cwd_dir = ns.sessions_dir / encoded
        if not os.path.lexists(cwd_dir):
            continue
        cwd_info = directory(cwd_dir)
        return cwd_dir, [
            *identities,
            (cwd_dir, (cwd_info.st_dev, cwd_info.st_ino)),
        ]
    raise FileNotFoundError(ns.sessions_dir / _encode_cwd_variants(cwd)[0])


def agent_host_session_directory(ns, session_id):
    """Locate and verify a Grok unified agent-host session directory."""
    if str(uuid.UUID(session_id)) != session_id:
        raise Unavailable("grok-native-identity-mismatch")
    identities = []
    home_info = directory(ns.home)
    identities.append((ns.home, (home_info.st_dev, home_info.st_ino)))
    ah_root = ns.home / "agent-host"
    ah_info = directory(ah_root)
    identities.append((ah_root, (ah_info.st_dev, ah_info.st_ino)))
    ah_sessions = ah_root / "sessions"
    ah_sessions_info = directory(ah_sessions)
    identities.append((ah_sessions, (ah_sessions_info.st_dev, ah_sessions_info.st_ino)))
    sdir = ah_sessions / session_id
    if not os.path.lexists(sdir):
        raise FileNotFoundError(sdir)
    sdir_info = directory(sdir)
    return sdir, [*identities, (sdir, (sdir_info.st_dev, sdir_info.st_ino))]


def _normalize_update_record(row, index):
    method = row.get("method")
    params = row.get("params") if isinstance(row.get("params"), dict) else {}
    update = params.get("update") if isinstance(params.get("update"), dict) else {}
    kind = update.get("sessionUpdate") or method or "event"
    meta = update.get("_meta") if isinstance(update.get("_meta"), dict) else {}
    created = (
        meta.get("timestamp")
        if isinstance(meta.get("timestamp"), str)
        else row.get("timestamp")
        if isinstance(row.get("timestamp"), str)
        else None
    )
    content = update.get("content")
    if (
        isinstance(content, dict)
        and content.get("type") == "text"
        and isinstance(content.get("text"), str)
    ):
        text = content["text"]
    elif isinstance(content, str):
        text = content
    else:
        text = update
    return {
        "step_index": index,
        "created_at": created,
        "type": str(kind),
        "method": method,
        "content": text,
        "raw": row,
    }


def _normalize_prompt_history_record(row, index):
    return {
        "step_index": index,
        "created_at": row.get("timestamp") if isinstance(row.get("timestamp"), str) else None,
        "type": "user_prompt",
        "method": "prompt_history",
        "content": row.get("prompt") if isinstance(row.get("prompt"), str) else row,
        "raw": row,
    }


def _read_append_jsonl(
    path,
    identities,
    session_id,
    limit=100,
    *,
    boundary=None,
    anchor=False,
    source="vendor-updates",
    normalizer=_normalize_update_record,
    row_filter=None,
):
    """Read an append-only native JSONL tail with full-prefix anti-tamper verification."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        before = os.fstat(fd)
        if (
            not stat.S_ISREG(before.st_mode)
            or before.st_uid != os.getuid()
            or before.st_nlink != 1
            or stat.S_IMODE(before.st_mode) & 0o022
        ):
            raise Unavailable("grok-native-file-unsafe")
        deadline = time.monotonic() + NATIVE_SCAN_SECONDS

        def read_at(offset, length):
            body = bytearray()
            while len(body) < length:
                if time.monotonic() >= deadline:
                    raise Unavailable("grok-native-scan-deadline")
                chunk = os.pread(fd, min(65536, length - len(body)), offset + len(body))
                if not chunk:
                    raise Unavailable("grok-native-file-shrunk")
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
            if boundary.get("absent"):
                start = 0
                if boundary["path"] != str(path):
                    raise Unavailable("grok-native-append-boundary-unverified")
            else:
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
                    raise Unavailable("grok-native-append-boundary-unverified")
                prefix = prefix_hash(start)
                if prefix != boundary["snapshot_sha256"]:
                    raise Unavailable("grok-native-append-boundary-unverified")
        elif anchor:
            prefix = prefix_hash(before.st_size)
        end = min(before.st_size, start + MAX_NATIVE_TAIL)
        body = read_at(start, end - start)
        if (
            prefix is not None
            and prefix_hash(start if boundary is not None else before.st_size) != prefix
        ):
            raise Unavailable("grok-native-append-boundary-unverified")
        if boundary is not None and read_at(start, end - start) != body:
            raise Unavailable("grok-native-append-boundary-unverified")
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
            raise Unavailable("grok-native-file-changed")
        for selected_directory, identity in identities:
            info = directory(selected_directory)
            if (info.st_dev, info.st_ino) != identity:
                raise Unavailable("grok-native-directory-changed")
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
        parsed_rows = []
        line_offset = offset
        for line in lines:
            row = json.loads(line, object_pairs_hook=strict_object)
            if not isinstance(row, dict):
                raise Unavailable("grok-native-updates-invalid")
            if row_filter is None or row_filter(row):
                parsed_rows.append((row, line_offset))
            line_offset += len(line)
        selected_rows = parsed_rows[:limit] if boundary is not None else parsed_rows[-limit:]
        records, raw_records, offsets = [], [], []
        for idx, (row, row_offset) in enumerate(selected_rows):
            raw_records.append(row)
            records.append(normalizer(row, idx))
            offsets.append(row_offset)
        return {
            "records": records,
            "raw_records": raw_records,
            "source": source,
            "session_id": session_id,
            "path": str(path),
            "file_identity": [before.st_dev, before.st_ino],
            "directory_identities": [[str(p), list(identity)] for p, identity in identities],
            "snapshot_bytes": before.st_size,
            "snapshot_sha256": snapshot_sha256,
            "record_offsets": offsets,
            "prefix_omitted": bool(boundary is None and (start or len(parsed_rows) > limit)),
            "suffix_omitted": bool(
                boundary is not None and (end < before.st_size or len(parsed_rows) > limit)
            ),
            "incomplete_final_row": incomplete and end == before.st_size,
            "observed_at": now(),
        }
    finally:
        os.close(fd)


def native_updates(ns, cwd, session_id, limit=100, *, boundary=None, anchor=False):
    """Read an owned session's native updates.jsonl tail; never follow symlinks."""
    sdir, identities = session_directory(ns, cwd, session_id)
    return _read_append_jsonl(
        sdir / "updates.jsonl",
        identities,
        session_id,
        limit,
        boundary=boundary,
        anchor=anchor,
        source="vendor-updates",
        normalizer=_normalize_update_record,
    )


def prompt_history_snapshot(ns, cwd, session_id, limit=100, *, boundary=None, anchor=False):
    """Read Grok unified per-cwd prompt_history.jsonl filtered to one session_id."""
    if str(uuid.UUID(session_id)) != session_id:
        raise Unavailable("grok-native-identity-mismatch")
    cdir, identities = cwd_directory(ns, cwd)
    return _read_append_jsonl(
        cdir / "prompt_history.jsonl",
        identities,
        session_id,
        limit,
        boundary=boundary,
        anchor=anchor,
        source="vendor-prompt-history",
        normalizer=_normalize_prompt_history_record,
        row_filter=lambda row: row.get("session_id") == session_id,
    )


def read_signals(ns, cwd, session_id):
    try:
        sdir, _ = session_directory(ns, cwd, session_id)
        raw, _ = read_native_file(sdir / "signals.json", MAX_JSON)
        doc = json.loads(raw.decode("utf-8"), object_pairs_hook=strict_object)
        return doc if isinstance(doc, dict) else None
    except (OSError, ValueError, Unavailable):
        pass
    try:
        ah_dir, _ = agent_host_session_directory(ns, session_id)
    except (OSError, ValueError, Unavailable):
        return None
    out = {}
    try:
        raw, _ = read_native_file(ah_dir / "usage.json", MAX_JSON)
        usage = json.loads(raw.decode("utf-8"), object_pairs_hook=strict_object)
        sess = usage.get("session") if isinstance(usage, dict) else None
        if isinstance(sess, dict):
            if type(sess.get("inputTokens")) is int:
                out["contextTokensUsed"] = sess["inputTokens"]
            if type(sess.get("turnCount")) is int:
                out["turnCount"] = sess["turnCount"]
    except (OSError, ValueError, Unavailable):
        pass
    try:
        raw, _ = read_native_file(ah_dir / "grok-session-tally", MAX_JSON)
        tally = json.loads(raw.decode("utf-8"), object_pairs_hook=strict_object)
        if isinstance(tally, dict) and type(tally.get("compactions")) is int:
            out["compactionCount"] = tally["compactions"]
    except (OSError, ValueError, Unavailable):
        pass
    return out or None


def read_summary(ns, cwd, session_id):
    try:
        sdir, _ = session_directory(ns, cwd, session_id)
        raw, _ = read_native_file(sdir / "summary.json", MAX_JSON)
        doc = json.loads(raw.decode("utf-8"), object_pairs_hook=strict_object)
        if not isinstance(doc, dict):
            return None
        info = doc.get("info")
        if isinstance(info, dict) and info.get("id") not in (None, session_id):
            return None
        return doc
    except (OSError, ValueError, Unavailable):
        pass
    try:
        ah_dir, _ = agent_host_session_directory(ns, session_id)
        raw, _ = read_native_file(ah_dir / "meta.json", MAX_JSON)
        doc = json.loads(raw.decode("utf-8"), object_pairs_hook=strict_object)
        if not isinstance(doc, dict) or doc.get("sessionId") not in (None, session_id):
            return None
        return doc
    except (OSError, ValueError, Unavailable):
        return None


def read_latest_inference(ns, cwd, session_id):
    """Read latest assistant model_id / reasoning_effort from chat_history or agent-host."""
    try:
        sdir, _ = session_directory(ns, cwd, session_id)
        path = sdir / "chat_history.jsonl"
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            info = os.fstat(fd)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.getuid()
                or info.st_nlink != 1
                or stat.S_IMODE(info.st_mode) & 0o022
            ):
                return None, None, None
            start = max(0, info.st_size - MAX_NATIVE_TAIL)
            body = os.pread(fd, info.st_size - start, start)
        finally:
            os.close(fd)
        if start:
            split = body.find(b"\n")
            body = body[split + 1 :] if split >= 0 else b""
        for line in reversed(body.splitlines()):
            if not line.strip():
                continue
            try:
                row = json.loads(line.decode("utf-8"), object_pairs_hook=strict_object)
            except (ValueError, UnicodeError):
                continue
            if not isinstance(row, dict):
                continue
            role = row.get("role")
            if role not in {"assistant", "Assistant"} and "model_id" not in row:
                continue
            model_id = row.get("model_id")
            if isinstance(model_id, str) and model_id:
                effort = row.get("reasoning_effort")
                observed = row.get("timestamp") or row.get("created_at")
                return (
                    model_id,
                    effort if isinstance(effort, str) and effort else None,
                    observed if isinstance(observed, str) else None,
                )
        return None, None, None
    except (OSError, ValueError, Unavailable):
        pass
    try:
        ah_dir, _ = agent_host_session_directory(ns, session_id)
    except (OSError, ValueError, Unavailable):
        return None, None, None
    model_id = effort = observed = None
    try:
        raw, _ = read_native_file(ah_dir / "usage.json", MAX_JSON)
        usage = json.loads(raw.decode("utf-8"), object_pairs_hook=strict_object)
        if isinstance(usage, dict):
            sess = usage.get("session")
            if isinstance(sess, dict) and isinstance(sess.get("primaryModelId"), str):
                model_id = sess["primaryModelId"] or None
            if isinstance(usage.get("updatedAt"), str):
                observed = usage["updatedAt"]
    except (OSError, ValueError, Unavailable):
        pass
    if model_id is None:
        try:
            raw, _ = read_native_file(ah_dir / "grok-session-model", 1024)
            text = raw.decode("utf-8").strip()
            if text:
                model_id = text
        except (OSError, ValueError, Unavailable):
            pass
    try:
        raw, _ = read_native_file(ah_dir / "grok-session-effort", 1024)
        lines = [ln.strip() for ln in raw.decode("utf-8").splitlines() if ln.strip()]
        if lines:
            effort = lines[-1]
    except (OSError, ValueError, Unavailable):
        pass
    return model_id, effort, observed


def _prompt_history_boundary(ns, cwd, session_id):
    try:
        snapshot = prompt_history_snapshot(ns, cwd, session_id, 1, anchor=True)
        if snapshot["snapshot_sha256"] is None or snapshot["incomplete_final_row"]:
            return None
        return {
            key: snapshot[key]
            for key in (
                "path",
                "file_identity",
                "directory_identities",
                "snapshot_bytes",
                "snapshot_sha256",
            )
        } | {"absent": False}
    except FileNotFoundError:
        encoded = _encode_cwd_variants(cwd)[0]
        return {
            "path": str(ns.sessions_dir / encoded / "prompt_history.jsonl"),
            "file_identity": None,
            "directory_identities": None,
            "snapshot_bytes": 0,
            "snapshot_sha256": hashlib.sha256(b"").hexdigest(),
            "absent": True,
        }
    except (OSError, ValueError, Unavailable):
        return None


def input_boundary(ns, cwd, session_id):
    """Optional pre-input full-file anchor; supports legacy updates and unified prompt_history."""
    ph = _prompt_history_boundary(ns, cwd, session_id)
    try:
        snapshot = native_updates(ns, cwd, session_id, 1, anchor=True)
        if snapshot["snapshot_sha256"] is None or snapshot["incomplete_final_row"]:
            raise Unavailable("grok-native-append-boundary-unavailable")
        result = {
            key: snapshot[key]
            for key in (
                "path",
                "file_identity",
                "directory_identities",
                "snapshot_bytes",
                "snapshot_sha256",
            )
        } | {"absent": False}
    except FileNotFoundError:
        encoded = _encode_cwd_variants(cwd)[0]
        result = {
            "path": str(ns.sessions_dir / encoded / session_id / "updates.jsonl"),
            "file_identity": None,
            "directory_identities": None,
            "snapshot_bytes": 0,
            "snapshot_sha256": hashlib.sha256(b"").hexdigest(),
            "absent": True,
        }
    except (OSError, ValueError, Unavailable):
        return {"prompt_history": ph} if ph is not None else None
    if ph is not None:
        result["prompt_history"] = ph
    return result


def _extract_user_messages(session_id, raw_records, offsets):
    """Yield (text, first_offset, items) for user_message_chunk runs."""
    pending_prompt_id = None
    pending_chunks = []
    pending_items = []
    pending_offset = None

    def flush():
        nonlocal pending_prompt_id, pending_chunks, pending_items, pending_offset
        if pending_items:
            out = ("".join(pending_chunks), pending_offset, list(pending_items))
        else:
            out = None
        pending_prompt_id = None
        pending_chunks = []
        pending_items = []
        pending_offset = None
        return out

    for row, offset in zip(raw_records, offsets):
        params = row.get("params") if isinstance(row.get("params"), dict) else {}
        update = params.get("update") if isinstance(params.get("update"), dict) else {}
        is_user = (
            row.get("method") == "session/update"
            and params.get("sessionId") == session_id
            and update.get("sessionUpdate") == "user_message_chunk"
            and isinstance(update.get("content"), dict)
            and update["content"].get("type") == "text"
            and isinstance(update["content"].get("text"), str)
        )
        if not is_user:
            flushed = flush()
            if flushed is not None:
                yield flushed
            continue
        meta = update.get("_meta") if isinstance(update.get("_meta"), dict) else {}
        pid = meta.get("promptId") if isinstance(meta.get("promptId"), str) else None
        if pending_items and (pid is None or pid != pending_prompt_id):
            flushed = flush()
            if flushed is not None:
                yield flushed
        if not pending_items:
            pending_prompt_id = pid
            pending_offset = offset
        pending_chunks.append(update["content"]["text"])
        pending_items.append(row)
        if pid is None:
            flushed = flush()
            if flushed is not None:
                yield flushed
    flushed = flush()
    if flushed is not None:
        yield flushed


def input_evidence(ns, cwd, session_id, record, request):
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
    if "path" in boundary:
        try:
            snapshot = native_updates(ns, cwd, session_id, 4096, boundary=boundary)
            if snapshot["suffix_omitted"]:
                return []
            matched = []
            for text, offset, items in _extract_user_messages(
                session_id, snapshot["raw_records"], snapshot["record_offsets"]
            ):
                if text == request["prompt"]:
                    projection = {
                        "session_id": session_id,
                        "path": snapshot["path"],
                        "file_identity": snapshot["file_identity"],
                        "byte_offset": offset,
                        "native_items": items,
                    }
                    meta = items[0].get("params", {}).get("update", {}).get("_meta", {})
                    prompt_id = meta.get("promptId") if isinstance(meta, dict) else None
                    matched.append(
                        {
                            "kind": "user-input",
                            "session_id": session_id,
                            "native_item_id": prompt_id if isinstance(prompt_id, str) else None,
                            "fingerprint": digest(projection),
                            "source": "vendor-updates",
                            "submitted_content_sha256": prompt_hash,
                            "native_text_sha256": hashlib.sha256(text.encode()).hexdigest(),
                            "payload_transform": "grok-user-request-v1",
                            "observed_at": snapshot["observed_at"],
                        }
                    )
            return matched if len(matched) == 1 else []
        except FileNotFoundError:
            pass
        except (OSError, ValueError, KeyError, Unavailable):
            return []
    ph_boundary = boundary.get("prompt_history")
    if not isinstance(ph_boundary, dict):
        return []
    try:
        snapshot = prompt_history_snapshot(ns, cwd, session_id, 4096, boundary=ph_boundary)
        if snapshot["suffix_omitted"]:
            return []
        matched = []
        for row, offset in zip(snapshot["raw_records"], snapshot["record_offsets"]):
            text = row.get("prompt")
            if row.get("session_id") == session_id and text == request["prompt"]:
                projection = {
                    "session_id": session_id,
                    "path": snapshot["path"],
                    "file_identity": snapshot["file_identity"],
                    "byte_offset": offset,
                    "native_items": [row],
                }
                ts = row.get("timestamp")
                matched.append(
                    {
                        "kind": "user-input",
                        "session_id": session_id,
                        "native_item_id": ts if isinstance(ts, str) else None,
                        "fingerprint": digest(projection),
                        "source": "vendor-prompt-history",
                        "submitted_content_sha256": prompt_hash,
                        "native_text_sha256": hashlib.sha256(text.encode()).hexdigest(),
                        "payload_transform": "grok-user-request-v1",
                        "observed_at": snapshot["observed_at"],
                    }
                )
        return matched if len(matched) == 1 else []
    except (OSError, ValueError, KeyError, Unavailable):
        return []


def _format_toml_value(value):
    if type(value) is bool:
        return "true" if value else "false"
    if type(value) is int:
        return str(value)
    if type(value) is str:
        return json.dumps(value, ensure_ascii=False)
    raise Unavailable("trust-config-invalid")


def _encode_trusted_folders_toml(doc):
    """Deterministically serialize trusted_folders.toml preserving unrelated entries."""
    lines = []
    for key, value in doc.items():
        if key == "folders":
            continue
        lines.append(f"{key} = {_format_toml_value(value)}")
    if lines:
        lines.append("")
    folders = doc.get("folders", {})
    for folder_path in sorted(folders):
        entry = folders[folder_path]
        if not isinstance(entry, dict):
            raise Unavailable("trust-config-invalid")
        lines.append(f"[folders.{json.dumps(folder_path, ensure_ascii=False)}]")
        for sub_key in sorted(entry):
            lines.append(f"{sub_key} = {_format_toml_value(entry[sub_key])}")
        lines.append("")
    rendered = ("\n".join(lines).rstrip() + "\n").encode("utf-8")
    if tomllib.loads(rendered.decode("utf-8")) != doc:
        raise Unavailable("trust-config-invalid")
    return rendered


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
    try:
        parent = directory(ns.home)
    except FileNotFoundError:
        raise Unavailable("grok-config-directory-unavailable") from None
    try:
        raw, info = read_native_file(ns.trust_file, MAX_SETTINGS)
        value = tomllib.loads(raw.decode("utf-8"))
    except FileNotFoundError:
        raw, info, value = None, None, {}
    except (ValueError, UnicodeError, tomllib.TOMLDecodeError):
        raise Unavailable("trust-config-invalid") from None
    if not isinstance(value, dict):
        raise Unavailable("trust-config-invalid")
    folders = value.get("folders", {})
    if not isinstance(folders, dict) or any(
        not isinstance(path_key, str)
        or not Path(path_key).is_absolute()
        or not isinstance(entry, dict)
        or (entry.get("trusted") is not None and type(entry.get("trusted")) is not bool)
        for path_key, entry in folders.items()
    ):
        raise Unavailable("trust-config-invalid")
    existing = folders.get(str(canonical), {})
    before = existing.get("trusted") is True
    plan = {
        "schema": "harness.grok-trust-plan.v1",
        "canonical_cwd": str(canonical),
        "directory_identity": {"device": identity[0], "inode": identity[1]},
        "config_directory": {
            "path": str(ns.config),
            "device": parent.st_dev,
            "inode": parent.st_ino,
        },
        "file": str(ns.trust_file),
        "key": ["folders", str(canonical), "trusted"],
        "before": before,
        "after": True,
        "changed": not before,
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
    receipt_path = api._private_receipts(h) / (
        "grok-trust-" + digest([ns.key, request["correlation"]]) + ".json"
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
                folders = dict(value.get("folders", {}))
                folders[plan["canonical_cwd"]] = {
                    **folders.get(plan["canonical_cwd"], {}),
                    "trusted": True,
                    "decided_at": int(time.time()),
                }
                updated = {**value, "folders": folders}
                body = _encode_trusted_folders_toml(updated)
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
                    receipt.save({"plan": plan, "trust": outcome, "effect": "possible"})
                    result.update(
                        dispatch="possible", status="uncertain", reason="trust-write-unverified"
                    )
                    os.replace(
                        temp_name,
                        ns.trust_file.name,
                        src_dir_fd=config_fd,
                        dst_dir_fd=config_fd,
                    )
                    temp_created = False
                    os.fsync(config_fd)
                    observed, _ = read_private(ns.trust_file, MAX_SETTINGS)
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
        raise Unavailable("grok-session-id")
    return ns.state_root() / (session_id + ".json")


def _verify_workspace_cwd(ns, raw_cwd):
    if not isinstance(raw_cwd, str) or "\0" in raw_cwd:
        raise Unavailable("grok-directory-changed")
    try:
        canonical, identity = _worker._worker_cwd(raw_cwd)
        if str(canonical) != raw_cwd:
            raise Unavailable("grok-directory-changed")
        fd = os.open(canonical, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            info = os.fstat(fd)
            if (
                not stat.S_ISDIR(info.st_mode)
                or (info.st_dev, info.st_ino) != identity
                or info.st_uid != os.getuid()
                or stat.S_IMODE(info.st_mode) & 0o002
            ):
                raise Unavailable("grok-directory-changed")
        finally:
            os.close(fd)
        _worker._check_protected_scope(canonical, identity, (Path.home(), ns.home), (ns.home,))
    except (OSError, ValueError, _worker._core.Unavailable):
        raise Unavailable("grok-directory-changed") from None


def load(ns, session_id):
    path = record_path(ns, session_id)
    raw, _ = read_private(path, atomic_snapshot=True)
    value = json.loads(raw, object_pairs_hook=strict_object)
    if (
        value.get("schema") != "harness.grok-session.v1"
        or value.get("session_id") != session_id
        or value.get("namespace") != str(ns.config)
    ):
        raise Unavailable("grok-record-identity-mismatch")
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


def compaction_observation(ns, cwd, session_id, boundary_id):
    """Read one saved request and independent native compaction checkpoint."""
    if not isinstance(boundary_id, str) or not re.fullmatch(r"[0-9a-f]{64}", boundary_id):
        raise Unavailable("grok-compaction-identity-invalid")
    raw, _ = read_private(ns.state_root() / ("attempt-" + boundary_id + ".json"))
    attempt = json.loads(raw, object_pairs_hook=strict_object)
    if (
        attempt.get("session_id") != session_id
        or attempt.get("kind") != "compact"
        or digest([session_id, attempt.get("correlation")]) != boundary_id
    ):
        raise Unavailable("grok-compaction-identity-mismatch")
    data = {
        "attempted": attempt["state"] != "not_started",
        "acknowledged": False,
        "terminal": "unknown",
        "boundary_id": boundary_id,
        "source": "native-updates-checkpoint",
        "checkpoint_fingerprint": None,
        "checkpoint_id": None,
    }
    boundary = attempt.get("native_boundary")
    if not boundary or not data["attempted"]:
        return data
    input_seen = False
    try:
        snapshot = native_updates(ns, cwd, session_id, 4096, boundary=boundary)
        for row, offset in zip(snapshot["raw_records"], snapshot["record_offsets"]):
            params = row.get("params") if isinstance(row.get("params"), dict) else {}
            if params.get("sessionId") not in (None, session_id):
                continue
            update = params.get("update") if isinstance(params.get("update"), dict) else {}
            kind = update.get("sessionUpdate")
            if row.get("method") == "session/update" and kind == "user_message_chunk":
                content = update.get("content")
                if (
                    isinstance(content, dict)
                    and content.get("type") == "text"
                    and content.get("text") == "/compact"
                ):
                    input_seen = True
                    data["acknowledged"] = True
            elif (
                input_seen
                and row.get("method") == "_x.ai/session/update"
                and kind == "compaction_checkpoint"
            ):
                checkpoint_id = update.get("checkpoint_id") or update.get("checkpointId")
                data.update(
                    terminal="completed",
                    checkpoint_id=checkpoint_id if isinstance(checkpoint_id, str) else None,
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
                return data
    except FileNotFoundError:
        ph_boundary = boundary.get("prompt_history") if isinstance(boundary, dict) else None
        if isinstance(ph_boundary, dict):
            try:
                ph = prompt_history_snapshot(ns, cwd, session_id, 4096, boundary=ph_boundary)
                for row in ph["raw_records"]:
                    if row.get("session_id") == session_id and row.get("prompt") == "/compact":
                        input_seen = True
                        data["acknowledged"] = True
                        break
            except (OSError, ValueError, KeyError, Unavailable):
                pass
    except (OSError, ValueError, KeyError, Unavailable):
        return data
    before_count = attempt.get("before_compaction_count")
    if input_seen and type(before_count) is int:
        signals = read_signals(ns, cwd, session_id)
        after_count = signals.get("compactionCount") if isinstance(signals, dict) else None
        if type(after_count) is int and after_count > before_count:
            data.update(
                terminal="completed",
                source="native-signals-compaction-count",
                checkpoint_fingerprint=digest(
                    {
                        "session_id": session_id,
                        "compactionCount": after_count,
                        "boundary_id": boundary_id,
                    }
                ),
            )
            return data
    return data


def _read_grok_toml_permissions(path, kind):
    try:
        raw, _ = read_native_file(path, MAX_SETTINGS)
        doc = tomllib.loads(raw.decode("utf-8"))
    except (
        FileNotFoundError,
        OSError,
        ValueError,
        UnicodeError,
        tomllib.TOMLDecodeError,
        Unavailable,
    ):
        return None
    if not isinstance(doc, dict):
        return None
    ui = doc.get("ui") if isinstance(doc.get("ui"), dict) else {}
    perm = doc.get("permission") if isinstance(doc.get("permission"), dict) else {}
    mode = ui.get("permission_mode")
    if not isinstance(mode, str) or not mode.strip():
        mode = None
    allow = perm.get("allow") if isinstance(perm.get("allow"), list) else []
    ask = perm.get("ask") if isinstance(perm.get("ask"), list) else []
    deny = perm.get("deny") if isinstance(perm.get("deny"), list) else []
    compat = doc.get("compat") if isinstance(doc.get("compat"), dict) else {}
    claude_compat = compat.get("claude") if isinstance(compat.get("claude"), dict) else {}
    claude_rules_disabled = claude_compat.get("rules") is False
    return {
        "path": str(path),
        "kind": kind,
        "permission_mode": mode,
        "allow_count": len(allow),
        "ask_count": len(ask),
        "deny_count": len(deny),
        "_claude_rules_disabled": claude_rules_disabled,
    }


def _read_claude_json_permissions(path, kind):
    try:
        raw, _ = read_native_file(path, MAX_SETTINGS)
        doc = json.loads(raw.decode("utf-8"))
    except (FileNotFoundError, OSError, ValueError, UnicodeError, Unavailable):
        return None
    if not isinstance(doc, dict):
        return None
    perm = doc.get("permissions") if isinstance(doc.get("permissions"), dict) else {}
    mode = perm.get("defaultMode")
    if not isinstance(mode, str) or not mode.strip():
        mode = None
    allow = perm.get("allow") if isinstance(perm.get("allow"), list) else []
    ask = perm.get("ask") if isinstance(perm.get("ask"), list) else []
    deny = perm.get("deny") if isinstance(perm.get("deny"), list) else []
    if mode is None and not (allow or ask or deny):
        return None
    return {
        "path": str(path),
        "kind": kind,
        "permission_mode": mode,
        "allow_count": len(allow),
        "ask_count": len(ask),
        "deny_count": len(deny),
    }


_PERMISSION_MODE_PRECEDENCE = (
    "grok-project-config",
    "grok-user-config",
    "claude-project-local-settings",
    "claude-project-settings",
    "claude-user-settings",
)


def read_permission_posture(ns, cwd):
    """Read-only inspection of Grok Build permission mode and loaded rule sources."""
    sources = []
    claude_rules_disabled = False
    user_grok = _read_grok_toml_permissions(ns.home / "config.toml", "grok-user-config")
    if user_grok is not None:
        claude_rules_disabled = claude_rules_disabled or user_grok.pop("_claude_rules_disabled")
        if (
            user_grok["permission_mode"] is not None
            or user_grok["allow_count"]
            or user_grok["ask_count"]
            or user_grok["deny_count"]
        ):
            sources.append(user_grok)
    project_root = Path(cwd) if cwd else None
    if project_root is not None:
        proj_grok = _read_grok_toml_permissions(
            project_root / ".grok" / "config.toml", "grok-project-config"
        )
        if proj_grok is not None:
            claude_rules_disabled = claude_rules_disabled or proj_grok.pop("_claude_rules_disabled")
            if (
                proj_grok["permission_mode"] is not None
                or proj_grok["allow_count"]
                or proj_grok["ask_count"]
                or proj_grok["deny_count"]
            ):
                sources.append(proj_grok)
    if not claude_rules_disabled:
        claude_dir_env = os.environ.get("CLAUDE_CONFIG_DIR")
        if claude_dir_env:
            claude_dir = Path(claude_dir_env).expanduser()
        else:
            claude_dir = ns.home.parent / ".claude"
        user_claude = _read_claude_json_permissions(
            claude_dir / "settings.json", "claude-user-settings"
        )
        if user_claude is not None:
            sources.append(user_claude)
        if project_root is not None:
            for rel, kind in (
                (".claude/settings.json", "claude-project-settings"),
                (".claude/settings.local.json", "claude-project-local-settings"),
            ):
                entry = _read_claude_json_permissions(project_root / rel, kind)
                if entry is not None:
                    sources.append(entry)

    by_kind = {row["kind"]: row for row in sources}
    effective_mode = "default"
    mode_source = "built-in-default"
    for kind in _PERMISSION_MODE_PRECEDENCE:
        row = by_kind.get(kind)
        if row is not None and row["permission_mode"] is not None:
            effective_mode = row["permission_mode"]
            mode_source = row["path"]
            break

    return {
        "permission_mode": effective_mode,
        "permission_mode_source": mode_source,
        "precedence_order": list(_PERMISSION_MODE_PRECEDENCE),
        "rule_sources": sources,
        "allow_rule_count": sum(row["allow_count"] for row in sources),
        "ask_rule_count": sum(row["ask_count"] for row in sources),
        "deny_rule_count": sum(row["deny_count"] for row in sources),
        "source": "native-config-inspection",
    }


def managed_sessions(ns, skipped=None):
    root = ns.state_root()
    if not root.exists():
        return []
    paths = list(itertools.islice(root.glob("????????-????-????-????-????????????.json"), 1001))
    if len(paths) > 1000:
        if skipped is None:
            raise Unavailable("grok-managed-inventory-limit")
        skipped["unverified"] += 1
        paths = paths[:1000]
    rows = []
    for path in paths:
        if path.name.startswith("launch-") or path.name.startswith("attempt-"):
            continue
        try:
            rows.append(load(ns, path.stem))
        except (OSError, ValueError, KeyError, TypeError, AttributeError, Unavailable) as exc:
            if skipped is None:
                raise Unavailable("grok-managed-inventory-incomplete") from exc
            key = (
                "unreadable"
                if isinstance(exc, OSError)
                else "identity_mismatch"
                if isinstance(exc, Unavailable)
                else "unverified"
            )
            skipped[key] += 1
    return rows
