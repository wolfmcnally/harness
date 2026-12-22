"""Bounded, narrowly typed app-server RPC through the vendor's stdio proxy."""

import base64
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import select
import shutil
import stat
import struct
import subprocess
import sys
import uuid


def _core_module():
    cached = sys.modules.get("harness_core")
    if cached is not None:
        return cached
    spec = importlib.util.spec_from_file_location(
        "harness_core", Path(__file__).resolve().with_name("harness_core.py")
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules["harness_core"] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop("harness_core", None)
        raise
    return module


_LIMIT = 4 * 1024 * 1024
_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


class ProxyUnavailable(Exception):
    def __init__(self, reason, may_have_sent=False, native_code=None):
        self.reason = reason
        self.may_have_sent = may_have_sent
        self.native_code = native_code
        super().__init__(reason)


def validate_endpoint(endpoint):
    """Return the exact socket path; syntax checks do not inspect or start it."""
    prefix = "unix://"
    if not isinstance(endpoint, str) or not endpoint.startswith(prefix) or len(endpoint) > 4096:
        raise ProxyUnavailable("invalid-endpoint")
    path = endpoint[len(prefix) :]
    if (
        not path.startswith("/")
        or path.startswith("//")
        or os.path.normpath(path) != path
        or path.endswith("/")
        or any(ord(c) < 32 or ord(c) == 127 for c in path)
    ):
        raise ProxyUnavailable("invalid-endpoint")
    return path


def _endpoint_identity(path):
    """Observe the supplied leaf and its socket target without connecting."""

    def identity(info):
        return (info.st_dev, info.st_ino, info.st_mode, info.st_mtime_ns, info.st_ctime_ns)

    try:
        before = os.lstat(path)
        target = os.stat(path)
        after = os.lstat(path)
    except OSError:
        raise ProxyUnavailable("endpoint-unavailable") from None
    if identity(before) != identity(after):
        raise ProxyUnavailable("endpoint-changed")
    if not stat.S_ISSOCK(target.st_mode):
        raise ProxyUnavailable("endpoint-unavailable")
    return identity(after), identity(target)


class CodexProxy:
    """Own only a CLI proxy; expose bounded observations and explicit typed input."""

    METHODS = frozenset(("thread/loaded/list", "thread/read", "thread/turns/list", "model/list"))

    def __init__(self, h, budget, endpoint):
        self.h, self.budget, self.endpoint = h, budget, endpoint
        self.proc = None
        self.cleanup = "not_needed"
        self.buf = bytearray()
        self.received = 0
        self.sequence = 0
        self.input_attempted = False
        self.input_started = False
        self.name_attempted = False
        self.name_started = False
        self.control_attempted = False
        self.control_started = False
        self.create_attempted = False
        self.create_started = False
        self.events = []

    def _left(self):
        try:
            left = self.budget.left()
        except Exception:
            raise ProxyUnavailable("deadline-exceeded") from None
        if left <= 0:
            raise ProxyUnavailable("deadline-exceeded")
        return left

    def __enter__(self):
        path = validate_endpoint(self.endpoint)
        # Keep the caller's exact alias in argv; never substitute a default or
        # resolved path. Both the published leaf and socket target must persist.
        self.path = path
        self.endpoint_identity = _endpoint_identity(path)
        codex_bin = shutil.which(self.h.cli("codex"))
        core = _core_module()
        try:
            pinned = core.require_qualified_runtime_if_pinned(
                "codex", codex_bin or self.h.cli("codex")
            )
        except core.Unavailable as exc:
            raise ProxyUnavailable(str(exc)) from None
        try:
            self._left()
            self.proc = subprocess.Popen(
                [self.h.cli("codex"), "app-server", "proxy", "--sock", path],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                bufsize=0,
            )
            os.set_blocking(self.proc.stdin.fileno(), False)
            os.set_blocking(self.proc.stdout.fileno(), False)
            self._handshake()
            self._check_endpoint()
            init_reply = self._request(
                "initialize",
                {
                    "clientInfo": {"name": "harness", "version": "1"},
                    "capabilities": {"experimentalApi": True},
                },
            )
            if (
                isinstance(pinned, dict)
                and pinned.get("authentic_replacement")
                and pinned.get("min_version")
                and isinstance(init_reply, dict)
            ):
                user_agent = init_reply.get("userAgent") or init_reply.get("version")
                if isinstance(user_agent, str):
                    match = core._VERSION_SEGMENT_RE.search(user_agent)
                    if match is not None:
                        allowed, _ = core.version_upgrade_allowed(
                            "codex", pinned["min_version"], f"codex-cli {match.group(1)}"
                        )
                        if not allowed:
                            raise ProxyUnavailable("runtime-not-qualified")
            self._send_json({"method": "initialized"})
            self._check_endpoint()
            return self
        except (OSError, ValueError):
            self.close()
            raise ProxyUnavailable("proxy-unavailable") from None
        except BaseException:
            self.close()
            raise

    def _check_endpoint(self):
        try:
            observed = _endpoint_identity(self.path)
        except ProxyUnavailable:
            raise ProxyUnavailable("endpoint-changed") from None
        if observed != self.endpoint_identity:
            raise ProxyUnavailable("endpoint-changed")

    def __exit__(self, *args):
        self.close()

    def close(self):
        if self.proc is None:
            return
        proc, self.proc = self.proc, None
        self.cleanup = "failed"
        # This is our stdio proxy, not the daemon or a vendor session.
        if proc.poll() is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
        for stream in (proc.stdin, proc.stdout):
            if stream:
                stream.close()
        try:
            proc.wait(timeout=0.2)
            self.cleanup = "ok"
        except subprocess.TimeoutExpired:
            pass

    def _write(self, data):
        fd = self.proc.stdin.fileno()
        while data:
            if not select.select([], [fd], [], self._left())[1]:
                raise ProxyUnavailable("deadline-exceeded")
            try:
                count = os.write(fd, data[:65536])
            except BlockingIOError:
                continue
            except OSError:
                raise ProxyUnavailable("proxy-closed") from None
            if not count:
                raise ProxyUnavailable("proxy-closed")
            data = data[count:]

    def _read_more(self):
        fd = self.proc.stdout.fileno()
        if not select.select([fd], [], [], self._left())[0]:
            raise ProxyUnavailable("deadline-exceeded")
        chunk = os.read(fd, min(65536, _LIMIT - self.received + 1))
        if not chunk:
            raise ProxyUnavailable("proxy-closed")
        self.received += len(chunk)
        if self.received > _LIMIT:
            raise ProxyUnavailable("response-too-large")
        self.buf.extend(chunk)

    def _read(self, count):
        while len(self.buf) < count:
            self._read_more()
        result = bytes(self.buf[:count])
        del self.buf[:count]
        return result

    def _handshake(self):
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        self._write(
            (
                "GET / HTTP/1.1\r\nHost: localhost\r\nUpgrade: websocket\r\n"
                "Connection: Upgrade\r\nSec-WebSocket-Key: "
                + key
                + "\r\nSec-WebSocket-Version: 13\r\n\r\n"
            ).encode("ascii")
        )
        while b"\r\n\r\n" not in self.buf:
            if len(self.buf) > 16384:
                raise ProxyUnavailable("invalid-handshake")
            self._read_more()
        end = self.buf.index(b"\r\n\r\n") + 4
        if end > 16384:
            raise ProxyUnavailable("invalid-handshake")
        try:
            lines = self._read(end).decode("ascii").split("\r\n")
            headers = {}
            for line in lines[1:-2]:
                name, value = line.split(":", 1)
                name = name.lower().strip()
                if name in headers:
                    raise ValueError()
                headers[name] = value.strip()
            expected = base64.b64encode(hashlib.sha1((key + _GUID).encode()).digest()).decode()
            if (
                lines[0].split()[:2] != ["HTTP/1.1", "101"]
                or headers.get("sec-websocket-accept") != expected
                or headers.get("upgrade", "").lower() != "websocket"
                or "upgrade"
                not in [v.strip().lower() for v in headers.get("connection", "").split(",")]
            ):
                raise ValueError()
        except (ValueError, UnicodeError):
            raise ProxyUnavailable("invalid-handshake") from None

    def _prepare_frame(self, opcode, payload):
        mask = os.urandom(4)
        length = len(payload)
        if length > _LIMIT:
            raise ProxyUnavailable("request-too-large")
        header = bytes([0x80 | opcode])
        if length < 126:
            header += bytes([0x80 | length])
        elif length <= 65535:
            header += b"\xfe" + struct.pack("!H", length)
        else:
            header += b"\xff" + struct.pack("!Q", length)
        return header + mask + bytes(c ^ mask[i % 4] for i, c in enumerate(payload))

    def _frame(self, opcode, payload):
        self._write(self._prepare_frame(opcode, payload))

    def _send_json(self, value):
        self._frame(1, json.dumps(value, separators=(",", ":")).encode())

    def _message(self):
        parts = bytearray()
        started = False
        for _ in range(128):
            first, second = self._read(2)
            fin, opcode = bool(first & 128), first & 15
            if first & 112 or second & 128:
                raise ProxyUnavailable("invalid-frame")
            length = second & 127
            if length == 126:
                length = struct.unpack("!H", self._read(2))[0]
                if length < 126:
                    raise ProxyUnavailable("invalid-frame")
            elif length == 127:
                length = struct.unpack("!Q", self._read(8))[0]
                if length < 65536 or length >> 63:
                    raise ProxyUnavailable("invalid-frame")
            if length > _LIMIT or len(parts) + length > _LIMIT:
                raise ProxyUnavailable("response-too-large")
            if opcode >= 8 and (not fin or length > 125):
                raise ProxyUnavailable("invalid-frame")
            payload = self._read(length)
            if opcode == 8:
                raise ProxyUnavailable("proxy-closed")
            if opcode == 9:
                self._frame(10, payload)
                continue
            if opcode == 10:
                continue
            if opcode not in (0, 1) or (opcode == 0) != started:
                raise ProxyUnavailable("invalid-frame")
            started = True
            parts.extend(payload)
            if fin:
                try:
                    value = json.loads(parts.decode("utf-8"))
                except (ValueError, UnicodeError, RecursionError):
                    raise ProxyUnavailable("invalid-response") from None
                if not isinstance(value, dict):
                    raise ProxyUnavailable("invalid-response")
                return value
        raise ProxyUnavailable("too-many-messages")

    def _request(self, method, params, before_write=None):
        self.sequence += 1
        request_id = self.sequence
        value = {"id": request_id, "method": method, "params": params}
        if before_write is None:
            self._send_json(value)
        else:
            frame = self._prepare_frame(
                1, json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            )
            self._check_endpoint()
            self._left()
            before_write()
            self._write(frame)
        for _ in range(128):
            value = self._message()
            if "method" in value and "id" in value:
                # Never grant native approval or provide input, even if unsolicited.
                raise ProxyUnavailable("native-input-required")
            if type(value.get("id")) is not int or value["id"] != request_id:
                self._notice(value)
                continue
            if "error" in value:
                error = value["error"]
                code = error.get("code") if isinstance(error, dict) else None
                raise ProxyUnavailable(
                    "native-request-failed", native_code=code if type(code) is int else None
                )
            if not isinstance(value.get("result"), dict):
                raise ProxyUnavailable("invalid-response")
            return value["result"]
        raise ProxyUnavailable("too-many-messages")

    def _notice(self, value):
        """Keep only bounded control metadata, never message/tool contents."""
        if not self.control_started:
            return
        method, params = value.get("method"), value.get("params")
        if not isinstance(params, dict):
            return
        selected = {k: params[k] for k in ("threadId", "turnId") if k in params}
        if method in {"turn/started", "turn/completed"}:
            turn = params.get("turn")
            if not isinstance(turn, dict):
                return
            selected["turn"] = {k: turn[k] for k in ("id", "status", "completedAt") if k in turn}
        elif method in {"item/started", "item/completed"}:
            item = params.get("item")
            if not isinstance(item, dict) or item.get("type") != "contextCompaction":
                return
            selected["item"] = {k: item[k] for k in ("id", "type", "completedAtMs") if k in item}
        else:
            return
        if len(self.events) >= 256:
            raise ProxyUnavailable("control-events-overflow")
        self.events.append({"method": method, "params": selected})

    def take_events(self):
        events, self.events = self.events, []
        return events

    def _fenced_call(self, slot, method, params, before_send, fallback_reason):
        attempted_attr = slot + "_attempted"
        started_attr = slot + "_started"
        if getattr(self, attempted_attr):
            raise ProxyUnavailable(slot + "-already-attempted", getattr(self, started_attr))
        if not callable(before_send):
            raise ProxyUnavailable(
                "control-unavailable" if slot == "control" else "invalid-dispatch-callback"
            )
        if self.proc is None:
            raise ProxyUnavailable(
                "control-unavailable" if slot == "control" else "proxy-unavailable"
            )

        def dispatch():
            setattr(self, attempted_attr, True)
            setattr(self, started_attr, True)
            before_send()

        try:
            result = self._request(method, params, before_write=dispatch)
            self._check_endpoint()
            return result
        except ProxyUnavailable as exc:
            raise ProxyUnavailable(
                exc.reason, getattr(self, started_attr), exc.native_code
            ) from None
        except OSError:
            raise ProxyUnavailable("proxy-closed", getattr(self, started_attr)) from None
        except Exception:
            raise ProxyUnavailable(fallback_reason, getattr(self, started_attr)) from None

    def _control(self, thread_id, method, values, before_send):
        if self.control_attempted:
            raise ProxyUnavailable("control-already-attempted", self.control_started)
        self._thread_id(thread_id)
        return self._fenced_call(
            "control",
            method,
            {"threadId": thread_id, **values},
            before_send,
            "native-control-failed",
        )

    def update_settings(self, thread_id, values, *, before_send):
        if not isinstance(values, dict) or not values or set(values) - {"model", "effort"}:
            raise ProxyUnavailable("invalid-settings")
        if not all(self.h.check_setting(v) for v in values.values()):
            raise ProxyUnavailable("invalid-settings")
        return self._control(thread_id, "thread/settings/update", values, before_send)

    def compact(self, thread_id, *, before_send):
        return self._control(thread_id, "thread/compact/start", {}, before_send)

    def request(self, method, params):
        if method not in self.METHODS:
            raise ProxyUnavailable("method-not-allowed")
        if self.proc is None:
            raise ProxyUnavailable("proxy-unavailable")
        try:
            self._check_endpoint()
            result = self._request(method, params)
            self._check_endpoint()
            return result
        except OSError:
            raise ProxyUnavailable("proxy-closed") from None

    @staticmethod
    def _thread_id(thread_id):
        try:
            if not isinstance(thread_id, str) or str(uuid.UUID(thread_id)) != thread_id:
                raise ValueError()
        except (ValueError, AttributeError):
            raise ProxyUnavailable("invalid-thread-id") from None

    def resume_existing(self, thread_id):
        """Resume exactly one existing identity with all native settings inherited."""
        self._thread_id(thread_id)
        if self.proc is None:
            raise ProxyUnavailable("proxy-unavailable")
        try:
            self._check_endpoint()
            result = self._request("thread/resume", {"threadId": thread_id, "excludeTurns": True})
            self._check_endpoint()
            return result
        except OSError:
            raise ProxyUnavailable("proxy-closed") from None

    def submit_text(self, thread_id, prompt, *, expected_turn_id, client_message_id, before_send):
        """Attempt one literal text input; acknowledgment is not a receipt.

        The callback fences dispatch immediately before the prepared frame is
        written. Any subsequent failure is possibly sent, including native errors.
        Client message IDs carry correlation only; no deduplication is assumed.
        """
        if self.input_attempted:
            raise ProxyUnavailable("input-already-attempted", self.input_started)
        self._thread_id(thread_id)
        try:
            if not isinstance(prompt, str) or len(prompt.encode("utf-8")) > 65536:
                raise ValueError()
        except (ValueError, UnicodeError):
            raise ProxyUnavailable("invalid-prompt") from None
        if expected_turn_id is not None and (
            not isinstance(expected_turn_id, str)
            or not expected_turn_id
            or len(expected_turn_id) > 200
        ):
            raise ProxyUnavailable("invalid-turn-id")
        if client_message_id is not None:
            try:
                self._thread_id(client_message_id)
            except ProxyUnavailable:
                raise ProxyUnavailable("invalid-client-message-id") from None
        params = {
            "threadId": thread_id,
            "input": [{"type": "text", "text": prompt, "text_elements": []}],
        }
        if client_message_id is not None:
            params["clientUserMessageId"] = client_message_id
        method = "turn/start" if expected_turn_id is None else "turn/steer"
        if expected_turn_id is not None:
            params["expectedTurnId"] = expected_turn_id
        return self._fenced_call("input", method, params, before_send, "input-request-failed")

    def start_thread(self, model, effort, cwd, *, before_send):
        """Create one native thread with explicit model and effort; no permission fields.

        Approval, sandbox and other policy fields are omitted so the daemon's configured
        posture applies unchanged. A lost acknowledgment leaves creation uncertain.
        """
        if self.create_attempted:
            raise ProxyUnavailable("create-already-attempted", self.create_started)
        if not all(self.h.check_setting(value) for value in (model, effort)):
            raise ProxyUnavailable("invalid-settings")
        if cwd is not None and (not isinstance(cwd, str) or not cwd.startswith("/")):
            raise ProxyUnavailable("invalid-cwd")
        params = {"model": model, "config": {"model_reasoning_effort": effort}}
        if cwd is not None:
            params["cwd"] = cwd
        return self._fenced_call(
            "create", "thread/start", params, before_send, "create-request-failed"
        )

    def set_name(self, thread_id, name, *, before_send):
        """Set one exact native thread name; lost acknowledgment is uncertain."""
        if self.name_attempted:
            raise ProxyUnavailable("name-already-attempted", self.name_started)
        self._thread_id(thread_id)
        try:
            self.h.check_name(name)
        except self.h.HarnessError:
            raise ProxyUnavailable("invalid-name") from None
        return self._fenced_call(
            "name",
            "thread/name/set",
            {"threadId": thread_id, "name": name},
            before_send,
            "name-request-failed",
        )
