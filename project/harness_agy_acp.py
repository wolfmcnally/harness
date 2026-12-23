"""Antigravity ACP JSON-RPC subprocess driver, socket framing, and settings readback."""

from __future__ import annotations

from collections import deque
from datetime import datetime, timezone
import hashlib
import importlib.util
import itertools
import json
import os
from pathlib import Path
import re
import selectors
import signal
import socket
import stat
import subprocess
import sys
import time
import uuid

MAX_JSON = 262144
# A tool update can carry both sides of an edit as escaped file text.
# 1 MiB fits two 64 KiB texts even at six JSON bytes per input byte.
MAX_NATIVE_FRAME = 1024 * 1024
MAX_SETTINGS = 1048576
MAX_PENDING = 8
MAX_EVENTS = 32
MAX_NATIVE_TAIL = 1048576
NATIVE_SCAN_SECONDS = 1.0
IDLE_SECONDS = 60


class Unavailable(RuntimeError):
    pass


class CleanupUnverified(Unavailable):
    """Owned discovery transport did not establish its required cleanup."""


class NativeWriteError(Unavailable):
    def __init__(self, reason, possible):
        super().__init__(reason)
        self.possible = possible


class NativeRejected(Unavailable):
    """A correlated terminal native error, distinct from a lost reply."""


def now():
    return datetime.now(timezone.utc).isoformat()


def encode(value):
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode()


def _reject_json_constant(_value):
    raise ValueError("json-constant")


def file_sha256(path):
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def digest(value):
    return hashlib.sha256(encode(value)).hexdigest()


def strict_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate-key")
        result[key] = value
    return result


def directory(value, *, private=False):
    path = Path(value).expanduser().absolute()
    info = path.lstat()
    if (
        path.resolve(strict=True) != path
        or not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.getuid()
        or stat.S_IMODE(info.st_mode) & (0o077 if private else 0o022)
    ):
        raise Unavailable("agy-unsafe-directory")
    return info


def stamp(info):
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


SETTINGS = {"model": "model", "effort": "thought_level", "execution_mode": "mode"}
MAX_ACTION_BYTES = 16384


def merge_action(previous, update):
    # ACP null/omitted raw values leave the previous value unchanged.
    return {
        **previous,
        **{
            key: value
            for key, value in update.items()
            if key not in {"rawInput", "rawOutput"} or value is not None
        },
    }


def action_identity(action):
    return {
        key: action.get(key)
        for key in ("toolCallId", "rawInput", "content", "locations", "detail_omitted")
    }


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


class ACP:
    """One owned bounded JSON-lines connection; no automatic prompt retry."""

    def __init__(self, namespace, cwd, *, verified_executable=None):
        argv = namespace.argv()
        self.runtime_guard = None
        if verified_executable is not None:
            if (argv[0], file_sha256(argv[0])) != verified_executable:
                raise Unavailable("agy-runtime-changed")
        else:
            core = _core_module()
            try:
                pinned = core.require_qualified_runtime_if_pinned("agy", argv[0])
            except core.Unavailable:
                raise Unavailable("agy-runtime-changed") from None
            if isinstance(pinned, dict) and pinned.get("authentic_replacement"):
                self.runtime_guard = pinned
        self.process = subprocess.Popen(
            argv,
            cwd=cwd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )
        self.selector = selectors.DefaultSelector()
        for name in ("stdout", "stderr"):
            self.selector.register(getattr(self.process, name), selectors.EVENT_READ, name)
        self.buffer = bytearray()
        self.scanned_prefix = 0
        self.receive_failure = None
        self.next_id = 0
        self.pending = {}
        self.permissions = {}
        self.tool_calls = {}
        self.cancelling = False
        self.writing = False
        self.draining_cancel = False
        self.write_closed = False
        self.events = deque(maxlen=MAX_EVENTS)
        self.event_count = 0
        self.output_bytes = 0
        self.session_id = None
        self.closed = False
        self.close_started = False
        self.poisoned = False
        self.setup_deadline = None
        self.observations = {}
        self.capabilities = {}

    def observe_update(self, update):
        """Extract bounded native facts before the lossy diagnostic event ring."""
        if not isinstance(update, dict):
            return
        kind = update.get("sessionUpdate")
        observed = now()
        if kind in {"tool_call", "tool_call_update"}:
            key = update.get("toolCallId")
            if not isinstance(key, str) or not key or len(key.encode()) > 1024:
                return
            previous = self.tool_calls.get(key, {})
            action = merge_action(previous, update)
            action.pop("sessionUpdate", None)
            if len(encode(action)) > MAX_ACTION_BYTES:
                action = {"toolCallId": key, "detail_omitted": True}
            if key not in self.tool_calls and len(self.tool_calls) >= MAX_EVENTS:
                del self.tool_calls[next(iter(self.tool_calls))]
            self.tool_calls[key] = action
            for pending in self.permissions.values():
                held = pending["action"]
                if held is not None and held.get("toolCallId") == key:
                    revised = merge_action(held, update)
                    if action_identity(revised) != action_identity(held):
                        pending["action_complete"] = False
            return
        if kind == "usage_update":
            used, size = update.get("used"), update.get("size")
            valid = type(used) is int and used >= 0 and type(size) is int and size > 0
            self.observations["usage"] = {
                "used_tokens": used if valid else None,
                "capacity_tokens": size if valid else None,
                "source": "native-ACP-usage-update",
                "observed_at": observed,
            }
        elif kind == "config_option_update":
            try:
                self.observe_options(update.get("configOptions"))
            except Unavailable:
                # Diagnostic notifications cannot cancel an unrelated active
                # prompt. Setup/setter replies still use the strict reader.
                self.observations["settings"] = {
                    "config_options": [],
                    "source": "native-ACP-config-options-invalid",
                    "observed_at": observed,
                    "valid": False,
                }
        elif kind == "session_info_update":
            title = update.get("title")
            if isinstance(title, str) and len(title) <= 1024:
                self.observations["title"] = {
                    "value": title,
                    "source": "native-ACP-session-info-update",
                    "observed_at": observed,
                }
        elif kind == "available_commands_update":
            commands = update.get("availableCommands")
            if (
                isinstance(commands, list)
                and len(commands) <= 128
                and all(
                    isinstance(row, dict)
                    and isinstance(row.get("name"), str)
                    and 0 < len(row["name"]) <= 128
                    for row in commands
                )
            ):
                self.observations["commands"] = {
                    "names": [row["name"] for row in commands],
                    "source": "native-ACP-available-commands",
                    "observed_at": observed,
                }

    def observe_options(self, options):
        if (
            not isinstance(options, list)
            or len(options) > 64
            or any(not isinstance(option, dict) for option in options)
            or len(encode(options)) > 32768
        ):
            raise Unavailable("agy-invalid-native-options")
        selected = [option for option in options if option.get("id") in SETTINGS.values()]
        if len({option["id"] for option in selected}) != len(selected):
            raise Unavailable("agy-invalid-native-options")
        self.observations["settings"] = {
            "config_options": selected,
            "source": "native-ACP-config-options",
            "observed_at": now(),
        }

    def event(self, message, truncated):
        self.event_count += 1
        # Keep the entire message only when it fits one bounded event.
        self.events.append(
            {
                "sequence": self.event_count,
                "observed_at": now(),
                "message": None if truncated else message,
                "truncated": truncated,
            }
        )

    def permission(self, value):
        key, params = value["id"], value["params"]
        if key in self.permissions or len(self.permissions) >= MAX_PENDING:
            raise Unavailable("agy-permission-limit-or-duplicate")
        tool = params.get("toolCall")
        options = params.get("options")
        if (
            not isinstance(tool, dict)
            or not isinstance(tool.get("toolCallId"), str)
            or not tool["toolCallId"]
            or not isinstance(options, list)
            or not 0 < len(options) <= 64
            or any(
                not isinstance(row, dict)
                or not isinstance(row.get("optionId"), str)
                or not row["optionId"]
                or not isinstance(row.get("name"), str)
                or not row["name"]
                or row.get("kind")
                not in {"allow_once", "allow_always", "reject_once", "reject_always"}
                for row in options
            )
            or len({row["optionId"] for row in options}) != len(options)
        ):
            raise Unavailable("agy-invalid-permission-request")
        action = merge_action(self.tool_calls.get(tool["toolCallId"], {}), tool)
        complete = (
            len(encode(params)) <= MAX_ACTION_BYTES
            and len(encode(action)) <= MAX_ACTION_BYTES
            and not action.get("detail_omitted")
            and any(
                action.get(field) not in (None, {}, [], "")
                for field in ("rawInput", "content", "locations")
            )
        )
        self.permissions[key] = {
            "request_id": key if len(encode(key)) <= 1024 else None,
            "request_sha256": digest(value),
            "callback": params if len(encode(params)) <= MAX_ACTION_BYTES else None,
            "action": action if len(encode(action)) <= MAX_ACTION_BYTES else None,
            "action_complete": complete,
            "observed_at": now(),
        }

    def permission_observation(self, generation):
        rows = []
        for pending in self.permissions.values():
            rows.append(dict(pending))
        return {
            "schema": "harness.agy-permissions.v1",
            "session_id": self.session_id,
            "generation": generation,
            "state": "observed",
            "observed_count": len(rows),
            "omitted_count": 0,
            "requests": rows,
            "resolution": "unavailable",
            "reason": "authenticated-human-route-unavailable",
            "observed_at": now(),
        }

    def drain_cancel(self):
        if not self.cancelling or self.writing or self.draining_cancel or self.write_closed:
            return
        self.draining_cancel = True
        deadline = time.monotonic() + 3
        try:
            while self.permissions:
                if time.monotonic() >= deadline:
                    raise TimeoutError("agy-cancel-drain-deadline")
                key = next(iter(self.permissions))
                self.write(
                    {"jsonrpc": "2.0", "id": key, "result": {"outcome": {"outcome": "cancelled"}}}
                )
                del self.permissions[key]
        finally:
            self.draining_cancel = False
        if not self.permissions and not self.has_active_prompt():
            self.cancelling = False

    def has_active_prompt(self):
        return any(
            row["method"] == "session/prompt" and row["state"] == "possible"
            for row in self.pending.values()
        )

    def frame(self, message):
        body = encode(message) + b"\n"
        if len(body) > MAX_JSON:
            raise Unavailable("agy-message-limit")
        return body

    def write(self, message, guard=None):
        body = self.frame(message)
        if self.poisoned or self.receive_failure or self.write_closed or self.writing:
            raise NativeWriteError("agy-native-write-poisoned", False)
        # The pipe is bounded; use nonblocking writes with an actual deadline.
        fd = self.process.stdin.fileno()
        os.set_blocking(fd, False)
        end = time.monotonic() + 3
        offset = 0
        if self.setup_deadline is not None:
            end = min(end, self.setup_deadline)
        self.writing = True
        try:
            while offset < len(body):
                if guard is not None:
                    guard()
                if time.monotonic() >= end:
                    raise TimeoutError("agy-write-deadline")
                try:
                    count = os.write(fd, body[offset:])
                    if count <= 0:
                        raise Unavailable("agy-native-write")
                    offset += count
                except BlockingIOError:
                    self.pump(min(0.01, max(0, end - time.monotonic())))
        except (OSError, ValueError, Unavailable, TimeoutError) as exc:
            self.poisoned = offset > 0
            raise NativeWriteError(str(exc), offset > 0) from exc
        finally:
            self.writing = False

    def send(self, method, params, guard=None):
        if len(self.pending) >= MAX_PENDING:
            raise Unavailable("agy-pending-limit")
        message = {"jsonrpc": "2.0", "id": self.next_id + 1, "method": method, "params": params}
        self.frame(message)  # Reject oversized encoding before registering an outstanding request.
        self.next_id += 1
        key = self.next_id
        self.pending[key] = {
            "method": method,
            "params": params,
            "state": "possible",
            "result": None,
        }
        try:
            self.write(message, guard=guard)
        except NativeWriteError as exc:
            if not exc.possible:
                del self.pending[key]
            raise
        return key

    def _fail_receive(self, reason):
        # Cleanup must not send on this connection or consume a later frame.
        self.receive_failure = reason
        raise Unavailable(reason) from None

    def _decode_frame(self, line):
        try:
            value = json.loads(
                line.decode("utf-8"),
                object_pairs_hook=strict_object,
                parse_constant=_reject_json_constant,
            )
            truncated = len(encode(value)) > 4096
        except (ValueError, RecursionError):
            self._fail_receive("agy-invalid-native-message")
        if not isinstance(value, dict) or value.get("jsonrpc") != "2.0":
            self._fail_receive("agy-invalid-native-message")
        if len(line) + 1 > MAX_JSON:
            params = value.get("params")
            update = params.get("update") if isinstance(params, dict) else None
            if (
                value.get("method") != "session/update"
                or {"id", "result", "error"}.intersection(value)
                or not isinstance(update, dict)
                or update.get("sessionUpdate") not in ("tool_call", "tool_call_update")
                or not isinstance(update.get("toolCallId"), str)
                or not 0 < len(update["toolCallId"].encode()) <= 1024
            ):
                self._fail_receive("agy-message-limit")
        return value, truncated

    def pump(self, seconds=0):
        if self.receive_failure:
            raise Unavailable(self.receive_failure)
        for selected, _ in self.selector.select(seconds):
            native = selected.data == "stdout"
            read_size = min(65536, MAX_NATIVE_FRAME - len(self.buffer)) if native else 65536
            chunk = os.read(selected.fileobj.fileno(), read_size)
            if not chunk:
                self.selector.unregister(selected.fileobj)
                if native and self.buffer:
                    self._fail_receive("agy-native-frame-truncated")
                continue
            self.output_bytes += len(chunk)
            if self.output_bytes > 64 * 1024 * 1024:
                raise Unavailable("agy-native-output-limit")
            if not native:
                # Drain without publishing native diagnostics or retaining secrets.
                continue
            # A handler can reject a decoded frame and leave later frames for cleanup.
            scan_from, self.scanned_prefix = self.scanned_prefix, 0
            self.buffer.extend(chunk)
            while (newline := self.buffer.find(b"\n", scan_from)) >= 0:
                value, truncated = self._decode_frame(self.buffer[:newline])
                del self.buffer[: newline + 1]
                scan_from = 0
                if "method" in value:
                    params = value.get("params", {})
                    if (
                        not self.session_id
                        or not isinstance(params, dict)
                        or params.get("sessionId") != self.session_id
                    ):
                        self._fail_receive("agy-native-identity-mismatch")
                    if value["method"] == "session/request_permission" and "id" in value:
                        if type(value["id"]) not in {int, str}:
                            raise Unavailable("agy-invalid-native-request-id")
                        self.permission(value)
                    elif value["method"] != "session/update" or "id" in value:
                        raise Unavailable("agy-server-method-unavailable")
                    if value["method"] == "session/update":
                        self.observe_update(params.get("update"))
                else:
                    if ("result" in value) == ("error" in value):
                        raise Unavailable("agy-invalid-native-response")
                    key = value.get("id")
                    if type(key) is not int or key not in self.pending:
                        raise Unavailable("agy-uncorrelated-native-response")
                    row = self.pending[key]
                    if row["state"] != "possible":
                        raise Unavailable("agy-duplicate-native-response")
                    row.update(
                        state="error" if "error" in value else "completed",
                        result=value.get("result"),
                        native_error=value.get("error"),
                    )
                    if row["state"] == "completed" and row["method"] in {
                        "session/new",
                        "session/resume",
                        "session/set_config_option",
                    }:
                        if row["method"] in {"session/new", "session/resume"}:
                            native_id = value.get("result", {}).get("sessionId", self.session_id)
                            try:
                                valid = (
                                    isinstance(native_id, str)
                                    and str(uuid.UUID(native_id)) == native_id
                                )
                            except ValueError:
                                valid = False
                            if not valid or (self.session_id and native_id != self.session_id):
                                raise Unavailable("agy-native-identity-mismatch")
                            self.session_id = native_id
                        # Observe in wire order; a later notification must win.
                        self.observe_options(value.get("result", {}).get("configOptions"))
                self.event(value, truncated)
            if len(self.buffer) == MAX_NATIVE_FRAME:
                self._fail_receive("agy-message-limit")
            self.scanned_prefix = len(self.buffer)
        self.drain_cancel()
        if self.process.poll() is not None and not any(
            row["state"] != "possible" for row in self.pending.values()
        ):
            raise Unavailable("agy-native-exited")

    def request(self, method, params, seconds, guard=None):
        end = time.monotonic() + seconds
        if self.setup_deadline is not None:
            end = min(end, self.setup_deadline)
        if time.monotonic() >= end:
            raise TimeoutError("agy-native-deadline")
        key = self.send(method, params, guard=guard)
        while self.pending[key]["state"] == "possible":
            if time.monotonic() >= end:
                raise TimeoutError("agy-native-deadline")
            self.pump(min(0.05, max(0, end - time.monotonic())))
        row = self.pending.pop(key)
        if row["state"] == "error":
            raise NativeRejected("agy-native-rejected")
        if row["state"] != "completed" or not isinstance(row["result"], dict):
            raise Unavailable("agy-native-rejected")
        return row["result"]

    def initialize(self):
        initialized = self.request(
            "initialize",
            {
                "protocolVersion": 1,
                "clientCapabilities": {},
                "clientInfo": {"name": "harness", "version": "0.1.4"},
            },
            15,
        )
        if initialized.get("protocolVersion") != 1:
            raise Unavailable("agy-protocol-unavailable")
        capabilities = initialized.get("agentCapabilities", {})
        if not isinstance(capabilities, dict) or len(encode(capabilities)) > 8192:
            raise Unavailable("agy-native-capabilities-invalid")
        if self.runtime_guard is not None:
            self._verify_server_progression(
                initialized,
                server_name=self.runtime_guard.get("server_name"),
                prior_version=self.runtime_guard.get("min_version"),
            )
        self.capabilities = capabilities
        return initialized

    @staticmethod
    def _verify_server_progression(
        initialized, *, server_name, prior_version=None, expected_version=None
    ):
        server = initialized.get("agentInfo")
        if not isinstance(server, dict) or server.get("name") != server_name:
            raise Unavailable("agy-runtime-upgrade-unqualified")
        observed_version = server.get("version")
        if expected_version is not None and observed_version != expected_version:
            raise Unavailable("agy-runtime-upgrade-unqualified")
        core = _core_module()
        if prior_version is not None:
            allowed, _ = core.version_upgrade_allowed("agy", prior_version, observed_version)
            if not allowed:
                raise Unavailable("agy-runtime-upgrade-unqualified")
        elif core.parse_provider_version("agy", observed_version) is None:
            raise Unavailable("agy-runtime-upgrade-unqualified")

    def setup(
        self,
        cwd,
        *,
        session_id=None,
        model=None,
        effort=None,
        execution_mode=None,
        deadline=None,
        verified_runtime=None,
        min_version=None,
    ):
        self.setup_deadline = deadline
        initialized = self.initialize()
        if verified_runtime is not None and verified_runtime.get("server_name") is not None:
            self._verify_server_progression(
                initialized,
                server_name=verified_runtime["server_name"],
                prior_version=verified_runtime.get("min_version"),
                expected_version=verified_runtime.get("version"),
            )
        elif min_version is not None:
            self._verify_server_progression(
                initialized,
                server_name="Antigravity ACP Server",
                prior_version=min_version,
            )
        method = "session/new"
        params = {"cwd": cwd, "mcpServers": []}
        if session_id:
            capabilities = initialized.get("agentCapabilities", {})
            sessions = (
                capabilities.get("sessionCapabilities", {})
                if isinstance(capabilities, dict)
                else {}
            )
            if not isinstance(sessions, dict) or "resume" not in sessions:
                raise Unavailable("agy-resume-unavailable")
            method = "session/resume"
            params["sessionId"] = session_id
            self.session_id = session_id
        # A retained session can need longer to load. request() also applies the caller deadline.
        setup = self.request(method, params, 20 if session_id else 15)
        native_id = setup.get("sessionId", session_id)
        if (
            not isinstance(native_id, str)
            or str(uuid.UUID(native_id)) != native_id
            or (session_id and native_id != session_id)
        ):
            raise Unavailable("agy-native-identity-mismatch")
        self.session_id = native_id
        fields = {
            field: wanted
            for field, wanted in (
                ("model", model),
                ("effort", effort),
                ("execution_mode", execution_mode),
            )
            if wanted is not None
        }
        settings_selection(self, fields)
        for field, wanted in fields.items():
            self.pump(0)
            self.set_option(field, wanted)
        options = self.observations["settings"]["config_options"]
        if any(
            settings_readback(self, fields)[field] != wanted for field, wanted in fields.items()
        ):
            raise Unavailable("agy-session-setting-unverified")
        self.setup_deadline = None
        return {
            "session_id": native_id,
            "server": initialized.get("agentInfo"),
            "config_options": options,
            "capabilities": self.capabilities,
        }

    def set_option(self, field, wanted):
        def guard():
            if self.permissions or self.has_active_prompt():
                raise Unavailable("agy-session-not-idle")
            settings_selection(self, {field: wanted})

        reply = self.request(
            "session/set_config_option",
            {"sessionId": self.session_id, "configId": SETTINGS[field], "value": wanted},
            10,
            guard=guard,
        )
        # The correlated acknowledgment and newest wire-order snapshot must both agree.
        options = reply.get("configOptions")
        if (
            not isinstance(options, list)
            or len(
                [
                    x
                    for x in options
                    if isinstance(x, dict)
                    and x.get("id") == SETTINGS[field]
                    and x.get("currentValue") == wanted
                ]
            )
            != 1
        ):
            raise Unavailable("agy-session-setting-unverified")
        if settings_readback(self, {field})[field] != wanted:
            raise Unavailable("agy-session-setting-unverified")

    def cancel(self):
        self.cancelling = True
        self.write(
            {"jsonrpc": "2.0", "method": "session/cancel", "params": {"sessionId": self.session_id}}
        )
        self.drain_cancel()

    def process_tree(self):
        """Map the owned tree and group before deciding any signal's scope."""
        observed = subprocess.run(
            ["ps", "-axo", "pid=,ppid=,pgid=,lstart=,comm="],
            capture_output=True,
            text=True,
            check=True,
            timeout=3,
        )
        if len(observed.stdout) > 8 * 1024 * 1024:
            raise Unavailable("agy-process-map-limit")
        rows = {}
        for line in observed.stdout.splitlines():
            fields = line.split(None, 8)
            if len(fields) < 9:
                raise Unavailable("agy-process-map-invalid")
            pid, parent, group = map(int, fields[:3])
            rows[pid] = {
                "pid": pid,
                "parent": parent,
                "group": group,
                "start": " ".join(fields[3:8]),
                "command": fields[8],
            }
        owned = {self.process.pid}
        while True:
            expanded = owned | {pid for pid, row in rows.items() if row["parent"] in owned}
            if expanded == owned:
                break
            owned = expanded
        group = {pid for pid, row in rows.items() if row["group"] == self.process.pid}
        selected = {pid: rows[pid] for pid in owned | group if pid in rows}
        return selected, group <= owned and all(
            row["group"] == self.process.pid for row in selected.values()
        )

    def _drain_raw(self, timeout):
        for selected, _ in self.selector.select(max(0.0, timeout)):
            try:
                chunk = os.read(selected.fileobj.fileno(), 65536)
            except OSError:
                chunk = b""
            if not chunk:
                try:
                    self.selector.unregister(selected.fileobj)
                except (KeyError, ValueError):
                    pass

    def close(self):
        """Close this owned connection, verifying descendants as well as its parent."""
        if self.closed:
            return
        if self.close_started:
            raise Unavailable("agy-cleanup-outcome-uncertain")
        self.close_started = True
        initial, _ = self.process_tree()
        failure = None
        try:
            self.setup_deadline = None  # Cleanup owns a separate finite reserve.
            if (
                self.session_id
                and self.process.poll() is None
                and not self.poisoned
                and not self.receive_failure
            ):
                self.cancel()
                self.request("session/close", {"sessionId": self.session_id}, 5)
        except (OSError, ValueError, Unavailable, TimeoutError) as exc:
            failure = exc
        finally:
            self.write_closed = True
            try:
                self.process.stdin.close()
            except OSError:
                pass
            end = time.monotonic() + 5
            while self.process.poll() is None and time.monotonic() < end:
                try:
                    self._drain_raw(0.05)
                except (OSError, ValueError, Unavailable, TimeoutError):
                    pass
            try:
                for sig in (signal.SIGTERM, signal.SIGKILL):
                    self.process.poll()
                    members, safe = self.process_tree()
                    if not members:
                        break
                    root = members.get(self.process.pid)
                    if root is not None:
                        safe = (
                            safe
                            and root["parent"] == os.getpid()
                            and root == initial.get(self.process.pid)
                        )
                    else:
                        # A root may exit before its helpers. Signal only the same
                        # isolated group whose every remaining identity we mapped.
                        safe = all(
                            row["group"] == self.process.pid
                            and pid in initial
                            and row["start"] == initial[pid]["start"]
                            for pid, row in members.items()
                        )
                    if not safe:
                        raise Unavailable("agy-cleanup-custody-unverified")
                    try:
                        os.killpg(self.process.pid, sig)
                    except ProcessLookupError:
                        pass
                    end = time.monotonic() + 3
                    while time.monotonic() < end:
                        self.process.poll()  # Reap our direct child before group observation.
                        if not self.process_tree()[0]:
                            break
                        time.sleep(0.02)
            finally:
                self.selector.close()
                for pipe in (self.process.stdout, self.process.stderr):
                    if pipe is not None:
                        try:
                            pipe.close()
                        except OSError:
                            pass
        self.process.poll()
        current, _ = self.process_tree()
        # A terminal parent alone cannot establish descendant cleanup. Check
        # initial identities too, including descendants now reparented elsewhere.
        table = subprocess.run(
            ["ps", "-axo", "pid=,lstart="], capture_output=True, text=True, check=True, timeout=3
        ).stdout
        starts = {
            int(row.split(None, 1)[0]): " ".join(row.split(None, 1)[1].split())
            for row in table.splitlines()
            if row.strip()
        }
        if current or any(
            starts.get(pid) == row["start"]
            for pid, row in initial.items()
            if pid != self.process.pid
        ):
            raise Unavailable("agy-cleanup-descendants-unverified")
        self.closed = True
        if failure is not None:
            raise Unavailable("agy-native-close-unverified") from failure


def socket_path(ns, session_id):
    return ns.state_root() / ("s" + digest(session_id)[:16])


def socket_line(connection, deadline):
    """One finite frame; incoming chatter cannot renew the whole-call deadline."""
    body = bytearray()
    while b"\n" not in body:
        left = deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError("agy-socket-deadline")
        connection.settimeout(left)
        chunk = connection.recv(min(65536, MAX_JSON + 1 - len(body)))
        if not chunk:
            raise Unavailable("agy-frontend-response-lost")
        body.extend(chunk)
        if len(body) > MAX_JSON:
            raise Unavailable("agy-message-limit")
    line, _, trailing = body.partition(b"\n")
    if trailing:
        raise Unavailable("agy-multiple-socket-frames")
    value = json.loads(line, object_pairs_hook=strict_object)
    if not isinstance(value, dict):
        raise Unavailable("agy-invalid-socket-object")
    return value


def socket_request(ns, record, operation, seconds=5, **fields):
    deadline = time.monotonic() + seconds
    target = socket_path(ns, record["session_id"])
    info = target.lstat()
    if (
        not stat.S_ISSOCK(info.st_mode)
        or info.st_uid != os.getuid()
        or stat.S_IMODE(info.st_mode) != 0o600
    ):
        raise Unavailable("agy-unsafe-socket")
    body = encode({"nonce": record["nonce"], "operation": operation, **fields}) + b"\n"
    if len(body) > MAX_JSON:
        raise Unavailable("agy-message-limit")
    with socket.socket(socket.AF_UNIX) as client:
        client.settimeout(max(0.001, deadline - time.monotonic()))
        client.connect(str(target))
        client.settimeout(max(0.001, deadline - time.monotonic()))
        client.sendall(body)
        value = socket_line(client, deadline)
        if not isinstance(value, dict) or value.get("nonce") != record["nonce"]:
            raise Unavailable("agy-frontend-identity-mismatch")
        return value


def require_mode(child, wanted, *, pump=True):
    if pump:
        child.pump(0)
    if (
        wanted is not None
        and settings_readback(child, {"execution_mode"})["execution_mode"] != wanted
    ):
        raise Unavailable("agy-required-mode-mismatch")


def settings_selection(child, fields):
    """Validate the whole requested change before the first native mutation."""
    options = child.observations.get("settings", {}).get("config_options", [])
    for field, option_id in SETTINGS.items():
        if field not in fields:
            continue
        option = next((row for row in options if row.get("id") == option_id), {})
        choices = option.get("options", [])
        flattened = []
        if not isinstance(choices, list) or len(choices) > 256:
            raise Unavailable("agy-session-settings-unavailable")
        for row in choices:
            if not isinstance(row, dict):
                raise Unavailable("agy-invalid-native-options")
            group = row.get("options")
            if group is None:
                flattened.append(row.get("value"))
            elif isinstance(group, list) and len(group) <= 256:
                flattened.extend(x.get("value") for x in group if isinstance(x, dict))
            else:
                raise Unavailable("agy-invalid-native-options")
        if fields[field] not in flattened:
            raise Unavailable("agy-session-setting-unadvertised")
    return [(SETTINGS[field], fields[field]) for field in SETTINGS if field in fields]


def settings_readback(child, fields):
    """Resolve only explicitly selected fields from a complete native readback."""
    options = child.observations.get("settings", {}).get("config_options", [])
    values = {row["id"]: row.get("currentValue") for row in options}
    selected = {}
    for field in fields:
        value = values.get(SETTINGS.get(field))
        if field not in SETTINGS or not isinstance(value, str) or not 0 < len(value) <= 1024:
            raise Unavailable("agy-settings-readback-unresolved")
        selected[field] = value
    return selected
