"""Compressed and plain transcript streaming, receipt boundaries, discovery, and CLI target resolution."""

from __future__ import annotations

import base64
from collections import deque
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
import errno
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import select
import shutil
import stat
import subprocess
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


_core = _load_sibling("harness_core", "harness_core.py")


def _exact_paths(root, vendor, sid, budget):
    """Visit native directory layouts, not a bounded namespace-wide file walk."""
    if not root.is_dir():
        return
    suffixes = (sid + ".jsonl", sid + ".jsonl.zst")
    try:
        if vendor == "claude":
            with os.scandir(root) as entries:
                for entry in entries:
                    budget.left()
                    if not entry.is_dir(follow_symlinks=False):
                        continue
                    for suffix in suffixes:
                        path = Path(entry.path) / suffix
                        if path.is_file() and not path.is_symlink():
                            yield path
        else:
            stack = [(root, 0)]
            while stack:
                directory, depth = stack.pop()
                with os.scandir(directory) as entries:
                    for entry in entries:
                        budget.left()
                        if entry.is_dir(follow_symlinks=False):
                            # Codex native layouts: root files or YYYY/MM/DD.
                            if (
                                depth < 3
                                and entry.name.isdigit()
                                and len(entry.name) == (4 if depth == 0 else 2)
                            ):
                                stack.append((Path(entry.path), depth + 1))
                        elif entry.is_file(follow_symlinks=False) and any(
                            entry.name.endswith(suffix) for suffix in suffixes
                        ):
                            yield Path(entry.path)
    except OSError:
        raise _core.Unavailable("storage-lookup-incomplete") from None


def _locate(request, h, budget, result):
    vendor, sid = request["target"]["vendor"], request["target"]["session_id"]
    roots = (
        [(_core._root(h, vendor), "saved")]
        if vendor == "claude"
        else [
            (h.codex_home() / "sessions", "active"),
            (h.codex_home() / "archived_sessions", "archived"),
        ]
    )
    found = [
        (path, state) for root, state in roots for path in _exact_paths(root, vendor, sid, budget)
    ]
    if len(found) > 1:
        raise _core.Unavailable("ambiguous-session-storage")
    return found[0] if found else (None, None)


def _zstd_executable():
    """Use caller selection first, then an existing conventional macOS install."""
    executable = shutil.which("zstd")
    if executable is None and sys.platform == "darwin":
        executable = shutil.which("zstd", path=_core.ZSTD_MACOS_SEARCH_PATH)
    if executable is None:
        raise _core.Unavailable("zstd-unavailable")
    return os.path.abspath(executable)


def _open_zstd(arguments, **kwargs):
    try:
        return subprocess.Popen([_zstd_executable(), "-dc", *arguments], **kwargs)
    except OSError as exc:
        if exc.errno in {errno.ENOENT, errno.ENOTDIR, errno.EACCES, errno.EPERM, errno.ENOEXEC}:
            raise _core.Unavailable("zstd-unavailable") from None
        raise


def _zstd_eof(process, budget):
    """Natural EOF must observe exit; deliberate bounded-prefix cleanup skips this."""
    try:
        code = process.wait(timeout=budget.left())
    except subprocess.TimeoutExpired:
        raise TimeoutError("deadline") from None
    if code != 0:
        raise _core.Unavailable("compressed-storage-unavailable")


def _lines(
    path,
    budget,
    result,
    scan_limit=_core.MAX_SCAN,
    tail=False,
    start_offset=None,
    identity=None,
    line_limit=_core.MAX_LINE,
):
    """Stream complete bounded records; discard overlong lines without allocating them."""
    process, stream = None, None
    source = path.open("rb")
    try:
        if (
            identity is not None
            and (os.fstat(source.fileno()).st_dev, os.fstat(source.fileno()).st_ino) != identity
        ):
            raise _core.Unavailable("append-receipt-unqualified")
        if path.suffix == ".zst":
            process = _open_zstd(
                [], stdin=source, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL
            )
            stream = process.stdout
        else:
            stream = source
        total = 0
        dropping = False
        if start_offset is not None:
            if process:
                stream.close()
                process.kill()
                process.wait(timeout=0.1)
                raise _core.Unavailable("append-receipt-unqualified")
            stream.seek(start_offset)
        if tail and process is None:
            size = os.fstat(stream.fileno()).st_size
            if size > scan_limit:
                stream.seek(size - scan_limit)
                dropping = True
                result["partial"] = result["truncated"] = True
        # Compressed records cannot be seeked: stream a bounded larger prefix while
        # retaining a bounded record ring in the consumer. Gaps remain explicit.
        if tail and process:
            scan_limit = 64 * 1024 * 1024
        pending = bytearray()
        while True:
            budget.left()
            if process:
                ready, _, _ = select.select([stream], [], [], min(0.05, budget.left()))
                if not ready:
                    continue
                part = os.read(stream.fileno(), min(65536, scan_limit - total + 1))
            else:
                part = stream.read(min(65536, scan_limit - total + 1))
            if not part:
                if process:
                    _zstd_eof(process, budget)
                break
            total += len(part)
            if total > scan_limit:
                result["partial"] = result["truncated"] = True
                break
            for segment in part.splitlines(keepends=True):
                if not dropping:
                    pending.extend(segment)
                    if len(pending) > line_limit:
                        dropping = True
                        pending.clear()
                        result["partial"] = result["truncated"] = True
                if segment.endswith(b"\n"):
                    if not dropping:
                        try:
                            value = json.loads(pending)
                            if isinstance(value, dict):
                                yield value
                        except (ValueError, UnicodeDecodeError):
                            result["partial"] = True
                    pending.clear()
                    dropping = False
        if pending or dropping:
            result["partial"] = True
    finally:
        source.close()
        if stream is not None:
            stream.close()
        if process:
            if process.poll() is None:
                process.kill()
            try:
                process.wait(timeout=0.1)
            except subprocess.TimeoutExpired:
                pass


def _text(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list) and all(isinstance(part, dict) for part in content):
        if not all(
            part.get("type") in {"text", "input_text", "output_text"}
            and isinstance(part.get("text"), str)
            for part in content
        ):
            return None
        return "".join(part["text"] for part in content)
    return None


def _record(rec, vendor, session_id):
    if rec.get("sessionId", session_id) != session_id:
        return None
    if vendor == "claude":
        if rec.get("sessionId") != session_id:
            return None
        kind = rec.get("type")
        if kind == "queue-operation":
            if rec.get("operation") in {"remove", "delete", "clear"}:
                kind = "queue-remove"
            elif rec.get("operation") == "dequeue":
                kind = "queue-dequeue"
            text, role = rec.get("content"), "user"
        elif kind in {"user", "assistant"}:
            message = rec.get("message")
            text = _text(message.get("content")) if isinstance(message, dict) else None
            role = kind
        else:
            return None
        native_id = rec.get("uuid")
    else:
        payload = rec.get("payload")
        if not isinstance(payload, dict):
            return None
        if (
            rec.get("type") == "response_item"
            and payload.get("type") == "message"
            and payload.get("role") in {"user", "assistant"}
        ):
            text, role = _text(payload.get("content")), payload["role"]
            kind = role
        elif rec.get("type") == "event_msg" and payload.get("type") == "user_message":
            text, role, kind = payload.get("message"), "user", "user-event"
        else:
            return None
        native_id = payload.get("id")
    if not isinstance(text, str):
        return None
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return None  # malformed native text cannot poison all later valid receipts
    return {
        "kind": kind,
        "role": role,
        "text": text,
        "timestamp": _core._string(rec.get("timestamp"), 200),
        "native_item_id": _core._string(native_id, 200),
    }


def _records(request, h, budget, result):
    path, state = _locate(request, h, budget, result)
    if path is None:
        return [], state
    vendor, sid = request["target"]["vendor"], request["target"]["session_id"]
    verified = vendor != "codex"
    needs_header_pass = vendor == "codex" and path.suffix != ".zst"
    if needs_header_pass:
        try:
            needs_header_pass = path.stat().st_size > _core.MAX_SCAN
        except OSError:
            needs_header_pass = True
    if needs_header_pass:
        for raw in _lines(path, budget, result, 65536, line_limit=_core.CODEX_MAX_LINE):
            if raw.get("type") == "session_meta":
                if not isinstance(raw.get("payload"), dict) or raw["payload"].get("id") != sid:
                    raise _core.Unavailable("storage-identity-mismatch")
                verified = True
                break
        if not verified:
            raise _core.Unavailable("storage-identity-unverified")
    records = deque()
    retained = 0
    header_bytes = 0
    for raw in _lines(
        path,
        budget,
        result,
        tail=True,
        line_limit=_core.CODEX_MAX_LINE if vendor == "codex" else _core.MAX_LINE,
    ):
        if vendor == "codex":
            if raw.get("type") == "session_meta":
                if not isinstance(raw.get("payload"), dict) or raw["payload"].get("id") != sid:
                    raise _core.Unavailable("storage-identity-mismatch")
                verified = True
            elif not verified:
                header_bytes += len(json.dumps(raw, ensure_ascii=False).encode())
                if header_bytes > 65536:
                    raise _core.Unavailable("storage-identity-unverified")
        item = _record(raw, vendor, sid)
        if item:
            size = len(json.dumps(item, ensure_ascii=False).encode())
            records.append((item, size))
            retained += size
            while retained > _core.MAX_SCAN or len(records) > 5000:
                retained -= records.popleft()[1]
                result["truncated"] = True
    if not verified:
        raise _core.Unavailable("storage-identity-unverified")
    return [item for item, _ in records], state


def _receipt_payload(text, vendor, prompt):
    """Match exact native input, including the qualified whole Claude envelope.

    Do not strip text or search inside arbitrary markup. The record remains
    unchanged for identity/fingerprinting and trace retrieval.
    """
    if text == prompt:
        return True, None
    if vendor == "claude":
        # User-supplied wrapper delimiters make a mapped interpretation ambiguous.
        # Exact plain text above remains valid, including wrapper-looking prompts.
        if "<pasted_content" in prompt or "</pasted_content" in prompt:
            return False, None
        profiles = (
            (
                "claude-pasted-content-v1",
                r'\n\n<pasted_content id="([0-9a-f]{4})">\n(.*)\n</pasted_content id="\1">\n',
            ),
            (
                "claude-pasted-content-v2",
                r'<pasted_content id="([0-9a-f]{4})">\n(.*)\n</pasted_content id="\1">',
            ),
        )
        for profile, grammar in profiles:
            wrapped = re.fullmatch(grammar, text, re.DOTALL)
            if wrapped is not None and wrapped.group(2) == prompt:
                return True, profile
    return False, None


def _evidence(request, h, budget, result, records=None):
    if records is None:
        records, _ = _records(request, h, budget, result)
    found = []
    for item in records:
        if item["role"] != "user":
            continue
        matched, transform = _receipt_payload(
            item["text"], request["target"]["vendor"], request["prompt"]
        )
        if not matched:
            continue
        if item["kind"] == "queue-remove":
            found = [entry for entry in found if entry["kind"] != "queued"]
            continue
        if item["kind"] == "queue-dequeue":
            for entry in found:
                if entry["kind"] == "queued":
                    entry["queue_state"] = "consumption-unverified"
            continue
        if item["kind"] == "user-event":
            continue  # An activity event is neither queue acceptance nor user-input proof.
        if transform == "claude-pasted-content-v2" and item["kind"] == "user":
            # The compact native representation is qualified only with a full
            # canonical user-item identity. Queue records remain queue evidence.
            native_id = item["native_item_id"]
            try:
                canonical_id = str(uuid.UUID(native_id)) if isinstance(native_id, str) else None
            except ValueError:
                canonical_id = None
            if canonical_id is None or canonical_id != native_id:
                continue
        fingerprint = hashlib.sha256(json.dumps(item, sort_keys=True).encode()).hexdigest()
        found.append(
            {
                "kind": "queued" if item["kind"] == "queue-operation" else "user-input",
                "session_id": request["target"]["session_id"],
                "native_item_id": item["native_item_id"]
                if item["native_item_id"] is not None and len(item["native_item_id"]) <= 200
                else None,
                "fingerprint": fingerprint,
                "submitted_content_sha256": hashlib.sha256(
                    request["prompt"].encode("utf-8")
                ).hexdigest(),
                "native_text_sha256": hashlib.sha256(item["text"].encode("utf-8")).hexdigest(),
                "source": "vendor-transcript",
                "observed_at": _core.now(),
            }
        )
        if transform is not None:
            found[-1]["payload_transform"] = transform
    selected = found[-100:]
    positive = [item for item in found if item["kind"] == "user-input"]
    if positive and not any(item["kind"] == "user-input" for item in selected):
        selected[0] = positive[-1]
    return selected


def _receipt(result, evidence):
    if not evidence:
        return
    result["evidence"] = evidence
    result["dispatch"] = (
        "confirmed" if any(e["kind"] == "user-input" for e in evidence) else "queued"
    )
    result["status"] = "ok"
    result["reason"] = (
        "native-input-observed" if result["dispatch"] == "confirmed" else "native-queue-observed"
    )


def _receipt_boundary(request, h, budget, result, *, path=None):
    """Fence delivery receipts to a pre-input append boundary, not historical visibility."""
    if path is None:
        path, _ = _locate(request, h, budget, result)
    if path is None or path.suffix == ".zst":
        return None
    with path.open("rb") as stream:
        info = os.fstat(stream.fileno())
        start = max(0, info.st_size - 1024)
        stream.seek(start)
        anchor = stream.read(info.st_size - start)
    if anchor and not anchor.endswith(b"\n"):
        return None
    return path, info.st_dev, info.st_ino, info.st_size, anchor


def _appended_evidence(request, h, budget, result, boundary):
    if boundary is None:
        result["partial"] = True
        return []
    path, dev, ino, offset, anchor = boundary
    try:
        with path.open("rb") as stream:
            info = os.fstat(stream.fileno())
            if (info.st_dev, info.st_ino) != (dev, ino) or info.st_size < offset:
                result["partial"] = True
                return []
            if info.st_size == offset:
                return []
            stream.seek(offset - len(anchor))
            if stream.read(len(anchor)) != anchor:
                result["partial"] = True
                return []
    except OSError:
        result["partial"] = True
        return []
    current, _ = _locate(request, h, budget, result)
    if current != path:
        result["partial"] = True
        return []
    records = []
    for raw in _lines(
        path,
        budget,
        result,
        start_offset=offset,
        identity=(dev, ino),
        line_limit=_core.CODEX_MAX_LINE
        if request["target"]["vendor"] == "codex"
        else _core.MAX_LINE,
    ):
        item = _record(raw, request["target"]["vendor"], request["target"]["session_id"])
        if item:
            records.append(item)
    final = path.stat()
    if (final.st_dev, final.st_ino) != (dev, ino) or final.st_size < offset:
        result["partial"] = True
        return []
    return _evidence(request, h, budget, result, records)


def _optional_boundary(request, h, budget, result, mandatory_seconds=0):
    available = budget.left() - mandatory_seconds
    if available <= 0:
        return None
    try:
        observation_budget = _core.Budget(min(0.2, available))
        identity = None
        if request["target"]["vendor"] == "codex":
            identity = _snapshot_storage_identity(request, h, observation_budget, result)
        boundary = (
            _receipt_boundary(request, h, observation_budget, result, path=identity[0])
            if identity is not None
            else _receipt_boundary(request, h, observation_budget, result)
        )
        if (
            identity is not None
            and boundary is not None
            and (boundary[0], boundary[1], boundary[2]) != identity
        ):
            result["partial"] = True
            return None
        return boundary
    except Exception:
        result["partial"] = True
        return None


def _codex_is_loaded(connection, sid, budget, result, *, complete=False):
    cursor, seen, loaded = None, set(), False
    for _ in range(5):
        budget.left()
        params = {"limit": 100}
        if cursor is not None:
            params["cursor"] = cursor
        page = connection.request("thread/loaded/list", params)
        rows = page.get("data")
        if not isinstance(rows, list) or not all(isinstance(row, str) for row in rows):
            raise _core.Unavailable("native-schema")
        if sid in rows:
            if not complete:
                return True
            loaded = True
        cursor = page.get("nextCursor")
        if cursor is None:
            return loaded
        if not isinstance(cursor, str) or not cursor or len(cursor) > 4096 or cursor in seen:
            result["partial"] = True
            raise _core.Unavailable("native-loaded-list-incomplete")
        seen.add(cursor)
    result["partial"] = True
    raise _core.Unavailable("native-loaded-list-incomplete")


def _codex_read_thread(connection, sid):
    raw = connection.request("thread/read", {"threadId": sid, "includeTurns": False})
    thread = raw.get("thread")
    if not isinstance(thread, dict) or thread.get("id") != sid:
        raise _core.Unavailable("native-identity-mismatch")
    if not isinstance(thread.get("status"), dict) or thread.get("turns") != []:
        raise _core.Unavailable("native-schema")
    return thread


def _cli_header(path, vendor, sid, budget, before):
    """Read only a bounded native identity prefix from the exact opened inode."""
    fd, process = None, None
    limit = 65536 if vendor == "claude" else _core.CODEX_MAX_LINE + 1
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        opened = os.fstat(fd)
        if not stat.S_ISREG(opened.st_mode) or (opened.st_dev, opened.st_ino) != (
            before.st_dev,
            before.st_ino,
        ):
            raise _core.Unavailable("ownership-storage-changed")
        read_fd = fd
        if path.suffix == ".zst":
            process = _open_zstd([], stdin=fd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            read_fd = process.stdout.fileno()
        data = bytearray()
        consumed, identified = 0, False
        while consumed <= limit:
            budget.left()
            if process and not select.select([read_fd], [], [], min(0.05, budget.left()))[0]:
                continue
            part = os.read(read_fd, min(65536, limit + 1 - consumed))
            if not part:
                if process:
                    _zstd_eof(process, budget)
                break
            consumed += len(part)
            if consumed > limit:
                if identified:
                    return None  # identity verified; no header cwd within the prefix
                raise _core.Unavailable("ownership-storage-header-limit")
            data.extend(part)
            while b"\n" in data:
                raw, _, rest = data.partition(b"\n")
                data = bytearray(rest)
                try:
                    record = json.loads(raw)
                except (ValueError, UnicodeDecodeError):
                    raise _core.Unavailable("ownership-storage-header-invalid") from None
                if not isinstance(record, dict):
                    raise _core.Unavailable("ownership-storage-header-invalid")
                if vendor == "claude":
                    native_id, metadata = record.get("sessionId"), record
                else:
                    metadata = (
                        record.get("payload") if record.get("type") == "session_meta" else None
                    )
                    if metadata is not None and not isinstance(metadata, dict):
                        raise _core.Unavailable("ownership-storage-header-invalid")
                    native_id = metadata.get("id") if metadata else None
                if native_id is not None:
                    if native_id != sid:
                        raise _core.Unavailable("ownership-storage-identity")
                    identified = True
                    cwd = _core._string(metadata.get("cwd"))
                    if vendor != "claude" or cwd is not None:
                        return cwd
        if identified:
            # A Claude header may carry no cwd; only a rosterless resume needs one,
            # and it derives the session's own project directory itself.
            return None
        raise _core.Unavailable("ownership-storage-identity")
    finally:
        if process:
            if process.poll() is None:
                process.kill()
            try:
                process.wait(timeout=0.25)
            finally:
                process.stdout.close()
        if fd is not None:
            os.close(fd)


def _cli_storage(h, vendor, sid, budget):
    """Exact native-layout scan; incomplete coverage never becomes absence."""
    roots = (
        [(h.claude_home() / "projects", "saved", 1)]
        if vendor == "claude"
        else [
            (h.codex_home() / "sessions", "active", 3),
            (h.codex_home() / "archived_sessions", "archived", 0),
        ]
    )
    # Ownership must cover the namespace, rather than inherit inventory's page
    # size. Stream under the caller's setup deadline and retain only one match.
    matches = []

    def walk_claude(root):
        budget.left()
        try:
            info = root.lstat()
        except FileNotFoundError:
            return
        if not stat.S_ISDIR(info.st_mode):
            raise _core.Unavailable("ownership-storage-coverage")
        with os.scandir(root) as entries:
            for entry in entries:
                budget.left()
                if entry.is_symlink():
                    raise _core.Unavailable("ownership-storage-symlink")
                if not entry.is_dir(follow_symlinks=False):
                    continue
                for suffix in (sid + ".jsonl", sid + ".jsonl.zst"):
                    candidate = Path(entry.path) / suffix
                    try:
                        cinfo = candidate.lstat()
                    except FileNotFoundError:
                        continue
                    if stat.S_ISLNK(cinfo.st_mode):
                        raise _core.Unavailable("ownership-storage-symlink")
                    if not stat.S_ISREG(cinfo.st_mode):
                        raise _core.Unavailable("ownership-storage-coverage")
                    yield candidate
        after = root.lstat()
        if (info.st_dev, info.st_ino, info.st_mtime_ns) != (
            after.st_dev,
            after.st_ino,
            after.st_mtime_ns,
        ):
            raise _core.Unavailable("ownership-storage-changed")

    def walk(root, depth):
        budget.left()
        try:
            info = root.lstat()
        except FileNotFoundError:
            return
        if not stat.S_ISDIR(info.st_mode):
            raise _core.Unavailable("ownership-storage-coverage")
        with os.scandir(root) as entries:
            for entry in entries:
                budget.left()
                if entry.is_symlink():
                    raise _core.Unavailable("ownership-storage-symlink")
                if entry.is_dir(follow_symlinks=False):
                    if depth:
                        yield from walk(Path(entry.path), depth - 1)
                elif entry.name.endswith((sid + ".jsonl", sid + ".jsonl.zst")):
                    if not entry.is_file(follow_symlinks=False):
                        raise _core.Unavailable("ownership-storage-coverage")
                    if vendor == "codex" and not entry.name.startswith("rollout-"):
                        continue
                    yield Path(entry.path)
        after = root.lstat()
        if (info.st_dev, info.st_ino, info.st_mtime_ns) != (
            after.st_dev,
            after.st_ino,
            after.st_mtime_ns,
        ):
            raise _core.Unavailable("ownership-storage-changed")

    for root, state, depth in roots:
        iterator = walk_claude(root) if vendor == "claude" else walk(root, depth)
        for path in iterator:
            before = path.lstat()
            cwd = _cli_header(path, vendor, sid, budget, before)
            after = path.lstat()
            if (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) != (
                after.st_dev,
                after.st_ino,
                after.st_size,
                after.st_mtime_ns,
            ):
                raise _core.Unavailable("ownership-storage-changed")
            matches.append(
                {
                    "path": str(path.absolute()),
                    "storage_identity": (after.st_dev, after.st_ino),
                    "state": state,
                    "cwd": cwd,
                }
            )
            if len(matches) > 1:
                raise _core.Unavailable("ambiguous-session-storage")
    budget.left()
    return matches[0] if matches else None


def _cli_provider_target(h, vendor, sid, endpoint, budget, *, saved_action=None):
    if vendor in {"agy", "grok"}:
        mod = _core._agy_module() if vendor == "agy" else _core._grok_module()
        namespace = mod.Namespace.selected()
        try:
            row = mod.load(namespace, sid)
        except FileNotFoundError:
            return None
        except mod.Unavailable as exc:
            raise _core.Unavailable(str(exc)) from None
        return {
            "vendor": vendor,
            "session_id": sid,
            "namespace": str(namespace.config),
            "cwd": row["cwd"],
            "path": str(mod.record_path(namespace, sid)),
            "endpoint": None,
            "state": row["frontend"],
            "executable": row["executable"]["path"],
            "executable_target": row["executable"]["path"],
        }
    executable = shutil.which(h.cli(vendor))
    if not executable:
        raise _core.Unavailable("ownership-executable-unavailable")
    try:
        executable_target = str(Path(executable).resolve(strict=True))
    except OSError:
        raise _core.Unavailable("ownership-executable-unavailable") from None
    _core.require_qualified_runtime_if_pinned(vendor, executable)
    saved = _cli_storage(h, vendor, sid, budget)
    target = {
        "vendor": vendor,
        "session_id": sid,
        "executable": executable,
        "executable_target": executable_target,
        "namespace": str(_core._root(h, vendor).resolve()),
        "endpoint": None,
        "path": None,
        "storage_identity": None,
        "state": None,
    }
    if saved:
        target.update(saved)
    if vendor == "claude":
        rows = _core._roster(h, budget, strict=True)
        # Unknown roster identities can hide a second owner; do not discard them.
        for row in rows:
            try:
                if h.sid(row.get("sessionId")) != row["sessionId"]:
                    raise ValueError()
            except Exception:
                raise _core.Unavailable("ownership-roster-identity") from None
        found = [row for row in rows if row["sessionId"] == sid]
        if len(found) > 1:
            raise _core.Unavailable("ambiguous-native-identity")
        if found:
            row = found[0]
            # An interactive row has no management id; it is bound by UUID and storage
            # alone, so passive reads work. Active commands refuse it in _claude_ready.
            identity = (
                _core._native_identity(row)
                if row.get("kind") == "background"
                else {
                    "native_id": _core._string(row.get("id"), 200),
                    "start_identity": _core._start_identity(row.get("startedAt")),
                }
            )
            # The live roster cwd governs; a historical header cwd is not ownership.
            native_cwd = _core._string(row.get("cwd"))
            if not native_cwd:
                raise _core.Unavailable("native-schema")
            if identity["native_id"] is not None and (
                sum(other.get("id") == identity["native_id"] for other in rows) != 1
            ):
                raise _core.Unavailable("ambiguous-native-identity")
            target.update(
                job=dict(row),
                cwd=native_cwd,
                job_identity=(
                    row.get("kind"),
                    identity["native_id"],
                    identity["start_identity"],
                    _core._pid(row.get("pid")),
                ),
                state="running" if _core._pid(row.get("pid")) else "stopped",
            )
        return target if saved or found else None
    if (
        endpoint is None
        and saved
        and (saved_action == "log" or (saved_action == "stop" and saved["state"] == "archived"))
    ):
        return target
    proxy = _core._proxy_module()
    endpoint = endpoint or _core._codex_default_endpoint(h)
    target["endpoint"] = endpoint
    try:
        with proxy.CodexProxy(h, budget, endpoint) as connection:
            scratch = {"partial": False}
            # For ownership, complete enumeration matters even when the target is found early.
            loaded = _codex_is_loaded(connection, sid, budget, scratch, complete=True)
            if not loaded and saved is None:
                return None
            thread = connection.request(
                "thread/read", {"threadId": sid, "includeTurns": False}
            ).get("thread")
            if not isinstance(thread, dict) or thread.get("id") != sid:
                raise _core.Unavailable("native-identity-mismatch")
            native_path = thread.get("path")
            if saved:
                if not isinstance(native_path, str):
                    raise _core.Unavailable("native-storage-association-mismatch")
                native_file = Path(native_path)
                try:
                    native_info = native_file.lstat()
                except FileNotFoundError:
                    raise _core.Unavailable("native-storage-association-mismatch") from None
                if (
                    not native_file.is_absolute()
                    or not stat.S_ISREG(native_info.st_mode)
                    or (native_info.st_dev, native_info.st_ino) != saved["storage_identity"]
                    or native_file.resolve() != Path(saved["path"]).resolve()
                ):
                    raise _core.Unavailable("native-storage-association-mismatch")
            elif native_path is not None or not loaded:
                raise _core.Unavailable("native-storage-association-unverified")
            if _codex_is_loaded(connection, sid, budget, scratch) != loaded:
                raise _core.Unavailable("native-disposition-changed")
            target.update(loaded=loaded, endpoint_identity=connection.endpoint_identity)
    except getattr(proxy, "ProxyUnavailable", ()) as exc:
        raise _core.Unavailable(exc.reason) from None
    return target


def resolve_cli_target(h, sid, vendor=None, endpoint=None, *, budget=None, action=None):
    """Private CLI inference. Wire targets remain explicit and unchanged."""
    budget = budget or _core.Budget(25)
    try:
        if h.sid(sid) != sid or vendor not in (None, "claude", "codex", "agy", "grok"):
            raise ValueError("session-target")
        if endpoint is not None:
            if vendor in {"claude", "agy", "grok"}:
                raise ValueError("endpoint-with-claude")
            proxy = _core._proxy_module()
            try:
                proxy.validate_endpoint(endpoint)
            except getattr(proxy, "ProxyUnavailable", ()) as exc:
                raise _core.Unavailable(exc.reason) from None
            vendor = "codex"
        matches, gaps = [], []
        for provider in [vendor] if vendor else ["claude", "codex"]:
            try:
                target = _cli_provider_target(
                    h,
                    provider,
                    sid,
                    endpoint,
                    budget,
                    saved_action=action if vendor is not None else None,
                )
                if target:
                    matches.append(target)
            except (
                _core.Unavailable,
                h.HarnessError,
                OSError,
                ValueError,
                subprocess.SubprocessError,
            ) as exc:
                reason = getattr(exc, "reason", str(exc))
                gaps.append(provider + ":" + reason)
        if gaps:
            raise _core.Unavailable("ownership-incomplete (" + "; ".join(gaps) + ")")
        if len(matches) != 1:
            raise _core.Unavailable("ambiguous-session-owner" if matches else "unknown-session")
        budget.left()
        return matches[0]
    except (
        _core.Unavailable,
        h.HarnessError,
        OSError,
        ValueError,
        subprocess.SubprocessError,
    ) as exc:
        raise h.HarnessError(getattr(exc, "reason", str(exc))) from None


def recheck_cli_target(h, binding, budget, action):
    current = resolve_cli_target(
        h,
        binding["session_id"],
        binding["vendor"],
        binding["endpoint"],
        budget=budget,
        action=action,
    )
    keys = (
        "vendor",
        "session_id",
        "executable",
        "executable_target",
        "namespace",
        "endpoint",
        "path",
        "storage_identity",
        "cwd",
        "state",
        "job_identity",
        "endpoint_identity",
        "loaded",
    )
    if any(current.get(key) != binding.get(key) for key in keys):
        raise h.HarnessError("session-association-changed")
    return current


def _snapshot_storage_identity(request, h, budget, result):
    path, state = _locate(request, h, budget, result)
    if path is None or state != "active":
        raise _core.Unavailable("snapshot-active-storage-required")
    info = path.stat()
    for record in _lines(
        path,
        budget,
        result,
        65536,
        identity=(info.st_dev, info.st_ino),
        line_limit=_core.CODEX_MAX_LINE,
    ):
        if record.get("type") == "session_meta":
            payload = record.get("payload")
            if (
                not isinstance(payload, dict)
                or payload.get("id") != request["target"]["session_id"]
            ):
                raise _core.Unavailable("storage-identity-mismatch")
            after = path.stat()
            if (after.st_dev, after.st_ino) != (info.st_dev, info.st_ino):
                raise _core.Unavailable("storage-identity-changed")
            return path, info.st_dev, info.st_ino
    raise _core.Unavailable("storage-identity-unavailable")


def _snapshot_evidence(text, runs, room):
    """The newest text that fits ROOM encoded bytes, with its style runs re-based.

    Six bytes are reserved per character (the JSON escape bound) and the runs are
    measured as encoded, so the response never exceeds its byte bound.
    """
    keep = max(0, room) // 6
    while True:
        start = len(text) - min(keep, len(text))
        tail = text[start:]
        kept = [[max(a - start, 0), b - start, fg, faint] for a, b, fg, faint in runs if b > start]
        size = 6 * len(tail) + len(json.dumps(kept, ensure_ascii=False).encode("utf-8"))
        if size <= room or not tail:
            return tail, kept if tail else [], start > 0
        # Shrink in proportion to the overrun; dense styling costs more than six bytes a character.
        keep = max(0, min(len(tail) - 1, len(tail) * max(room, 0) // size))


def _trace(request, h, budget, result):
    records, state = _records(request, h, budget, result)
    if state is None:
        raise _core.Unavailable("unknown-session")
    limit = request.get("limit", 100)
    result["truncated"] |= len(records) > limit
    result["data"] = {"records": records[-limit:], "state": state}


SESSION_SORT_KEYS = ("updated_at", "created_at", "name", "cwd", "session_id")


SESSION_TIME_KEYS = {"updated_at", "created_at"}


SESSION_PUBLIC = ("session_id", "name", "cwd", "state", "updated_at", "created_at", "managed")


SESSION_MAX_FILES = 200000


SESSION_MAX_CURSOR = 16384


EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


MICROSECOND = timedelta(microseconds=1)


def _utc(micros):
    return (
        None
        if micros is None
        else (EPOCH + micros * MICROSECOND).isoformat(timespec="microseconds")
    )


def _micros(value):
    """Exact integer microseconds of an ISO-8601 instant; an explicit offset or Z is required."""
    if not isinstance(value, str) or len(value) > 64:
        raise ValueError("instant")
    parsed = datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith(("Z", "z")) else value)
    if parsed.tzinfo is None:
        raise ValueError("instant")
    return (parsed - EPOCH) // MICROSECOND


def _stat_micros(st):
    return st.st_mtime_ns // 1000


def _uuid7_micros(sid):
    value = uuid.UUID(sid)
    return (value.int >> 80) * 1000 if value.version == 7 else None


def _session_order(row, key):
    """Total order shared by sorting and keyset cursors: (known, value, UUID tie-break)."""
    value = row.get(key)
    if key in SESSION_TIME_KEYS:
        micros = _micros(value) if value is not None else None
        return (micros is not None, micros if micros is not None else 0, row["session_id"])
    return (value is not None, str(value or "").casefold(), row["session_id"])


def _session_params_digest(request):
    params = {
        "vendor": request["target"]["vendor"],
        "sort": request.get("sort", "updated_at"),
        "descending": request.get("descending", False),
        "query": request.get("query", ""),
        "state": request.get("state"),
        "since": request.get("since"),
        "until": request.get("until"),
    }
    return hashlib.sha256(
        json.dumps(params, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()[:32]


def _session_cursor(request, row):
    payload = {
        "v": 1,
        "p": _session_params_digest(request),
        "o": list(_session_order(row, request.get("sort", "updated_at"))),
    }
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _decode_session_cursor(request):
    """Return the resume position; the cursor is bound to the request's sort/filter parameters."""
    raw = request["cursor"]
    if not isinstance(raw, str) or not raw or len(raw) > SESSION_MAX_CURSOR:
        raise ValueError("cursor")
    payload = json.loads(base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)))
    if (
        not isinstance(payload, dict)
        or payload.get("v") != 1
        or payload.get("p") != _session_params_digest(request)
    ):
        raise ValueError("cursor")
    order = payload.get("o")
    if not (
        isinstance(order, list)
        and len(order) == 3
        and type(order[0]) is bool
        and isinstance(order[2], str)
    ):
        raise ValueError("cursor")
    expected = int if request.get("sort", "updated_at") in SESSION_TIME_KEYS else str
    if type(order[1]) is not expected:
        raise ValueError("cursor")
    return tuple(order)


def _scan_tree(root, budget, result, counter, depth):
    """Stat-only walk, newest names first, so a file cap drops the oldest. Never follows symlinks."""
    try:
        with os.scandir(root) as listing:
            entries = sorted(listing, key=lambda entry: entry.name, reverse=True)
    except OSError:
        result["partial"] = True
        return
    for entry in entries:
        if counter["capped"]:
            return
        budget.left()
        try:
            if entry.is_symlink():
                if result.get("_inventory_strict"):
                    result["partial"] = True
                continue
            if entry.is_dir(follow_symlinks=False):
                if depth > 0:
                    yield from _scan_tree(entry.path, budget, result, counter, depth - 1)
                continue
            if not entry.is_file(follow_symlinks=False) or not entry.name.endswith(
                (".jsonl", ".jsonl.zst")
            ):
                continue
            st = entry.stat(follow_symlinks=False)
        except OSError:
            if result.get("_inventory_strict"):
                result["partial"] = True
            continue
        counter["files"] += 1
        if counter["files"] > SESSION_MAX_FILES:
            counter["capped"] = True
            result["partial"] = True
            return
        yield entry, st


def _session_candidates(h, vendor, budget, result, skipped):
    """Cheap pass: native roster, index, filenames and stat only. No transcript reads."""
    sessions = {}
    counter = {"files": 0, "capped": False}
    if vendor == "claude":
        for row in (
            _core._roster(h, budget, strict=True)
            if result.get("_inventory_strict")
            else _core._roster(h, budget)
        ):
            sid = row.get("sessionId")
            try:
                if h.sid(sid) != sid:
                    continue
            except Exception:
                if result.get("_inventory_strict"):
                    result["partial"] = True
                continue
            started = row.get("startedAt")
            if sid in sessions and result.get("_inventory_strict"):
                skipped["duplicate"] += 1
                result["partial"] = True
            created = started * 1000 if type(started) is int and started > 0 else None
            sessions[sid] = {
                "session_id": sid,
                "name": _core._string(row.get("name")),
                "cwd": _core._string(row.get("cwd")),
                "state": "running"
                if _core._pid(row.get("pid"))
                else _core._string(row.get("state"), 100),
                "updated_at": None,
                "created_at": _utc(created),
                "managed": bool(_core._pid(row.get("pid")) and row.get("kind") == "background"),
                "_path": None,
                "_verified": True,
            }
        # The native roster excludes transcript-only sessions. Native layout is
        # projects/<project>/<uuid>.jsonl[.zst]; deeper files (subagents) are not sessions.
        root = _core._root(h, vendor)
        if root.is_dir():
            pattern = re.compile("(" + h.UUID_RE.pattern + r")\.jsonl(?:\.zst)?", re.I)
            for entry, st in _scan_tree(root, budget, result, counter, 1):
                match = pattern.fullmatch(entry.name)
                if not match:
                    skipped["not_session"] += 1
                    continue
                sid = h.sid(match.group(1))
                if sid != match.group(1):
                    skipped["not_session"] += 1
                    continue
                updated = _utc(_stat_micros(st))
                row = sessions.get(sid)
                if row is None:
                    sessions[sid] = {
                        "session_id": sid,
                        "name": None,
                        "cwd": None,
                        "state": "saved",
                        "updated_at": updated,
                        "created_at": None,
                        "managed": None,
                        "_path": Path(entry.path),
                        "_verified": False,
                    }
                elif row["updated_at"] is None or _micros(updated) > _micros(row["updated_at"]):
                    # Roster row, or the same UUID saved under several projects: newest wins.
                    row["updated_at"] = updated
                    if not row["_verified"]:
                        row["_path"] = Path(entry.path)
        return sessions
    base = h.codex_home()
    names = {}
    index = base / "session_index.jsonl"
    if index.is_file() and not index.is_symlink():
        for rec in _lines(index, budget, result):
            if isinstance(rec.get("id"), str) and isinstance(rec.get("thread_name"), str):
                names[rec["id"]] = rec["thread_name"]
    pattern = re.compile(r"rollout-.*-(" + h.UUID_RE.pattern + r")\.jsonl(?:\.zst)?", re.I)
    for root, state, depth in (
        (base / "sessions", "active", 3),
        (base / "archived_sessions", "archived", 0),
    ):
        if not root.is_dir() or root.is_symlink():
            continue
        for entry, st in _scan_tree(root, budget, result, counter, depth):
            match = pattern.fullmatch(entry.name)
            if not match:
                skipped["not_session"] += 1
                continue
            sid = h.sid(match.group(1))
            if sid in sessions:
                skipped["duplicate"] += 1
                result["partial"] = True
                continue
            sessions[sid] = {
                "session_id": sid,
                "name": _core._string(names.get(sid)),
                "cwd": None,
                "state": state,
                "updated_at": _utc(_stat_micros(st)),
                "created_at": _utc(_uuid7_micros(sid)),
                "managed": None,
                "_path": Path(entry.path),
                "_verified": False,
            }
    return sessions


def _verify_session(row, vendor, budget):
    """Bounded header read for one returned row: exact native identity, then cwd.

    A deliberate prefix read is not a response gap, so it uses scratch flags.
    """
    scratch = {"partial": False, "truncated": False}
    sid = row["session_id"]
    if vendor == "claude":
        valid, cwd = False, None
        for rec in _lines(row["_path"], budget, scratch, 65536):
            native_sid = rec.get("sessionId")
            if native_sid is not None:
                if native_sid != sid:
                    return "identity_mismatch"
                valid = True
                cwd = _core._string(rec.get("cwd")) or cwd
        if not valid:
            return "unverified"
    else:
        meta = None
        for rec in _lines(
            row["_path"], budget, scratch, _core.CODEX_MAX_LINE + 1, line_limit=_core.CODEX_MAX_LINE
        ):
            if rec.get("type") == "session_meta":
                meta = rec.get("payload") if isinstance(rec.get("payload"), dict) else {}
                break
        if not meta:
            return "unverified"
        if meta.get("id") != sid:
            return "identity_mismatch"
        cwd = _core._string(meta.get("cwd"))
    row["cwd"], row["_verified"] = cwd, True
    return None


def _session_cheap_match(row, query):
    return any(query in str(row.get(k) or "").casefold() for k in ("session_id", "name", "cwd"))


def _sessions(request, h, budget, result):
    vendor = request["target"]["vendor"]
    if vendor == "agy":
        _core._agy_call("handle", _core._agy_api(), h, request, result, budget)
        return
    if vendor == "grok":
        _core._grok_call("handle", _core._agy_api(), h, request, result, budget)
        return
    key = request.get("sort", "updated_at")
    descending = request.get("descending", False)
    limit = request.get("limit", 100)
    query, state = request.get("query", "").casefold(), request.get("state")
    since = _micros(request["since"]) if "since" in request else None
    until = _micros(request["until"]) if "until" in request else None
    reserve = min(0.5, budget.left() * 0.2)
    skipped = {
        "not_session": 0,
        "duplicate": 0,
        "identity_mismatch": 0,
        "unverified": 0,
        "unreadable": 0,
        "decompressor_unavailable": 0,
        "decompression_failed": 0,
    }

    def admit(row):
        if state and row["state"] != state:
            return False
        if since is not None or until is not None:
            updated = _micros(row["updated_at"]) if row["updated_at"] else None
            if (
                updated is None
                or (since is not None and updated < since)
                or (until is not None and updated > until)
            ):
                return False
        return True

    def verify(row):
        """None when verified; otherwise the skip category. TimeoutError propagates."""
        if row["_verified"]:
            return None
        try:
            failure = _verify_session(row, vendor, budget)
        except _core.Unavailable as exc:
            failure = {
                "zstd-unavailable": "decompressor_unavailable",
                "compressed-storage-unavailable": "decompression_failed",
            }.get(str(exc), "unreadable")
        except TimeoutError:
            raise
        except OSError:
            failure = "unreadable"
        if failure:
            skipped[failure] += 1
            if failure != "unverified":
                result["partial"] = True
        return failure

    rows = [
        row
        for row in _session_candidates(h, vendor, budget, result, skipped).values()
        if admit(row)
    ]
    total = len(rows)
    if key == "cwd":
        # cwd is known only after a header read, so this order needs every header first.
        rows = [row for row in rows if verify(row) is None]
    rows.sort(key=lambda row: _session_order(row, key), reverse=descending)
    if "cursor" in request:
        after = _decode_session_cursor(request)
        rows = [
            row
            for row in rows
            if (
                _session_order(row, key) < after if descending else _session_order(row, key) > after
            )
        ]

    page, last_examined, stop = [], None, None
    for row in rows:
        if len(page) >= limit:
            stop = "limit"
            break
        try:
            if budget.left() <= reserve:
                raise TimeoutError("deadline")
            failure = verify(row)
        except TimeoutError:
            stop = "deadline"
            break
        last_examined = row
        if failure or (query and not _session_cheap_match(row, query)):
            continue
        page.append({name: row[name] for name in SESSION_PUBLIC})

    if stop is None:
        next_cursor = None
    elif last_examined is not None:
        next_cursor = _session_cursor(request, last_examined)
    else:
        next_cursor = request.get("cursor")
    result["truncated"] |= stop == "limit"
    result["partial"] |= stop == "deadline"
    result["data"] = {
        "sessions": page,
        "next_cursor": next_cursor,
        "complete": stop is None,
        "total_candidates": total,
        "total_matched": len(page) if stop is None and "cursor" not in request else None,
        "skipped": skipped,
        "unsupported_fields": [] if vendor == "claude" else ["managed"],
    }
    if vendor == "codex":
        # Observation only: the managed daemon route; no daemon start or socket check.
        result["data"]["default_endpoint"] = _core._codex_default_endpoint(h)
