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
import struct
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
        self._permission_rpcs = {}
        self.elicitations = {}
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
        auto_review = _extract_auto_review(params, action)
        entry = {
            "request_id": key if len(encode(key)) <= 1024 else None,
            "request_sha256": digest(value),
            "callback": params if len(encode(params)) <= MAX_ACTION_BYTES else None,
            "action": action if len(encode(action)) <= MAX_ACTION_BYTES else None,
            "action_complete": complete,
            "observed_at": now(),
        }
        if auto_review is not None and len(encode(auto_review)) <= MAX_ACTION_BYTES:
            entry["auto_review"] = auto_review
        self.permissions[key] = entry
        self._permission_rpcs[key] = value

    def elicitation(self, value):
        key, params = value["id"], value.get("params", {})
        if key in self.elicitations or len(self.elicitations) >= MAX_PENDING:
            raise Unavailable("agy-permission-limit-or-duplicate")
        self.elicitations[key] = {
            "request_id": key if len(encode(key)) <= 1024 else None,
            "method": value["method"],
            "request_sha256": digest(value),
            "params": params if len(encode(params)) <= MAX_ACTION_BYTES else None,
            "observed_at": now(),
        }

    def resolve_permission(self, request_id, request_sha256, option_id):
        """Consume one still-pending permission callback with an offered one-shot option."""
        if request_id not in self.permissions:
            raise Unavailable("agy-permission-not-pending")
        pending = self.permissions[request_id]
        if (
            pending.get("request_sha256") != request_sha256
            or not pending.get("action_complete")
            or not isinstance(pending.get("callback"), dict)
        ):
            raise Unavailable("agy-permission-custody-mismatch")
        options = pending["callback"].get("options", [])
        matched = [
            opt
            for opt in options
            if opt.get("optionId") == option_id and opt.get("kind") in {"allow_once", "reject_once"}
        ]
        if len(matched) != 1:
            raise Unavailable("agy-permission-option-unavailable")
        self.permissions.pop(request_id)
        self._permission_rpcs.pop(request_id, None)
        self.write(
            {
                "jsonrpc": "2.0",
                "id": request_id,
                "result": {"outcome": {"outcome": "selected", "optionId": option_id}},
            }
        )
        return matched[0]

    def permission_observation(self, generation, fenric=None):
        rows = []
        has_availability = False
        for key, pending in self.permissions.items():
            row = dict(pending)
            if fenric is not None:
                avail = fenric.availability_for(key)
                if avail is not None:
                    row["availability"] = dict(avail)
                    has_availability = True
            rows.append(row)
        resolution = "external-operator-channel" if has_availability else "unavailable"
        if has_availability:
            reason = "fenric-remote-available"
        elif fenric is not None and fenric.status_reason:
            reason = fenric.status_reason
        else:
            reason = "authenticated-human-route-unavailable"
        result = {
            "schema": "harness.agy-permissions.v1",
            "session_id": self.session_id,
            "generation": generation,
            "state": "observed",
            "observed_count": len(rows),
            "omitted_count": 0,
            "requests": rows,
            "resolution": resolution,
            "reason": reason,
            "observed_at": now(),
        }
        if self.elicitations:
            result["elicitations"] = [dict(row) for row in self.elicitations.values()]
        return result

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
                self._permission_rpcs.pop(key, None)
            while self.elicitations:
                if time.monotonic() >= deadline:
                    raise TimeoutError("agy-cancel-drain-deadline")
                key = next(iter(self.elicitations))
                self.write(
                    {
                        "jsonrpc": "2.0",
                        "id": key,
                        "error": {"code": -32800, "message": "cancelled"},
                    }
                )
                del self.elicitations[key]
        finally:
            self.draining_cancel = False
        if not self.permissions and not self.elicitations and not self.has_active_prompt():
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
                    elif "id" in value and isinstance(value["method"], str) and value["method"]:
                        if type(value["id"]) not in {int, str}:
                            raise Unavailable("agy-invalid-native-request-id")
                        self.elicitation(value)
                    elif value["method"] != "session/update":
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
                "clientInfo": {"name": "harness", "version": "0.3.2"},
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
        # Native startup may wait on backend readiness before loading a retained session.
        setup = self.request(method, params, 300 if session_id else 15)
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


def _extract_auto_review(params, action):
    for container in (params, action):
        if not isinstance(container, dict):
            continue
        meta = container.get("_meta")
        if isinstance(meta, dict):
            antigravity = meta.get("antigravity")
            if isinstance(antigravity, dict) and antigravity.get("autoReview") is not None:
                return antigravity["autoReview"]
    return None


def _extract_grok_tool_meta(params, action):
    tool_call = params.get("toolCall") if isinstance(params, dict) else None
    containers = (tool_call, action, params) if isinstance(tool_call, dict) else (action, params)
    for container in containers:
        if not isinstance(container, dict):
            continue
        meta = container.get("_meta")
        if isinstance(meta, dict) and meta.get("x.ai/tool") is not None:
            return meta["x.ai/tool"]
    return None


def _fenric_config_candidates(vendor="agy"):
    env_key = f"HARNESS_{vendor.upper()}_FENRIC_CONFIG"
    explicit = os.environ.get(env_key)
    if explicit:
        return [Path(explicit).expanduser()]
    shared_explicit = os.environ.get("HARNESS_FENRIC_CONFIG")
    if shared_explicit:
        return [Path(shared_explicit).expanduser()]
    state = os.environ.get("HARNESS_STATE_DIR")
    base = Path(state).expanduser() if state else Path.home() / ".local" / "state" / "harness"
    return [base / f"{vendor}-fenric.json", base / "fenric.json"]


def _fenric_config_path(vendor="agy"):
    candidates = _fenric_config_candidates(vendor)
    for candidate in candidates:
        if os.path.lexists(candidate):
            return candidate
    return candidates[0]


def _load_fenric_config(vendor="agy"):
    """Read optional owner-only Fenric host config. Absence returns (None, None)."""
    path = _fenric_config_path(vendor)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None, None
    except OSError:
        return None, "fenric-config-unavailable"
    try:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_nlink != 1
            or stat.S_IMODE(info.st_mode) != 0o600
            or info.st_size > 65536
        ):
            return None, "fenric-config-unsafe"
        raw = os.read(fd, 65537)
    finally:
        os.close(fd)
    try:
        cfg = json.loads(raw.decode("utf-8"), object_pairs_hook=strict_object)
    except (ValueError, UnicodeError):
        return None, "fenric-config-invalid"
    allowed_schemas = {"harness.fenric.v1", f"harness.{vendor}-fenric.v1"}
    if (
        not isinstance(cfg, dict)
        or cfg.get("schema") not in allowed_schemas
        or not isinstance(cfg.get("python"), str)
        or not Path(cfg["python"]).is_absolute()
        or not Path(cfg["python"]).is_file()
        or not isinstance(cfg.get("host_label"), str)
        or not cfg["host_label"].strip()
        or not isinstance(cfg.get("expected_remote_login"), str)
        or not cfg["expected_remote_login"].strip()
        or not isinstance(cfg.get("principal_policy"), str)
        or not cfg["principal_policy"].strip()
    ):
        return None, "fenric-config-invalid"
    lifetime = cfg.get("lifetime_ms", 1_800_000)
    allow_local = cfg.get("allow_local_surface", False)
    if (
        type(lifetime) is not int
        or not 1_000 <= lifetime <= 3_600_000
        or type(allow_local) is not bool
    ):
        return None, "fenric-config-invalid"
    return {
        "python": cfg["python"],
        "host_label": cfg["host_label"],
        "expected_remote_login": cfg["expected_remote_login"],
        "principal_policy": cfg["principal_policy"],
        "lifetime_ms": lifetime,
        "allow_local_surface": allow_local,
    }, None


def _fenric_write_frame(sock, message):
    body = encode(message)
    frame = struct.pack(">I", len(body)) + body
    sock.setblocking(True)
    sock.settimeout(2.0)
    try:
        sock.sendall(frame)
    finally:
        sock.setblocking(False)


def _compact_preview(text, limit):
    multiline = "\n" in text or "\r" in text
    compact = " ".join(text.split())
    if len(compact) > limit:
        return compact[: limit - 1].rstrip() + "…", True
    return compact, multiline


def _acp_permission_presentation(params, action, *, provider_label, metadata_heading, metadata):
    raw_input = action.get("rawInput")
    input_dict = raw_input if isinstance(raw_input, dict) else {}
    meta_dict = metadata if isinstance(metadata, dict) else {}

    title = action.get("title").strip() if isinstance(action.get("title"), str) else ""
    tool_name = (
        meta_dict.get("tool_name").strip() if isinstance(meta_dict.get("tool_name"), str) else ""
    )
    kind = action.get("kind").strip() if isinstance(action.get("kind"), str) else ""

    description = ""
    for key in ("description", "explanation", "summary"):
        val = input_dict.get(key)
        if isinstance(val, str) and val.strip():
            description = val.strip()
            break
    review_note = ""
    for key in ("reason", "summary", "message"):
        val = meta_dict.get(key)
        if isinstance(val, str) and val.strip():
            review_note = val.strip()
            break

    command = ""
    for key in ("command", "cmd", "CommandLine"):
        val = input_dict.get(key)
        if isinstance(val, str) and val.strip():
            command = val
            break

    target = ""
    for key in ("path", "file_path", "target_file", "target_path", "cwd", "url"):
        val = input_dict.get(key)
        if isinstance(val, str) and val.strip():
            target = val.strip()
            break
    if not target and isinstance(action.get("locations"), list):
        for loc in action["locations"]:
            if isinstance(loc, dict) and isinstance(loc.get("path"), str) and loc["path"].strip():
                target = loc["path"].strip()
                break
            if isinstance(loc, str) and loc.strip():
                target = loc.strip()
                break

    lines = [f"{provider_label} requests one-time approval for a pending action."]
    if title and tool_name and tool_name.lower() not in title.lower():
        lines.append(f"Action: {title} ({tool_name})")
    elif title:
        lines.append(f"Action: {title}")
    elif tool_name:
        lines.append(f"Action: {tool_name}")
    elif kind:
        lines.append(f"Action: {kind}")
    if description:
        preview, _ = _compact_preview(description, 200)
        lines.append(f"Summary: {preview}")
    if review_note:
        preview, _ = _compact_preview(review_note, 200)
        lines.append(f"Review note: {preview}")
    if command:
        preview, clipped = _compact_preview(command, 140)
        suffix = " (full command in Details below)" if clipped else ""
        lines.append(f"Command: {preview}{suffix}")
    elif target:
        preview, _ = _compact_preview(target, 160)
        lines.append(f"Target: {preview}")
    lines.append(
        "Allowing runs this exact action once with unchanged input. "
        "No future permissions are granted."
    )
    if any(opt["kind"] in {"allow_always", "reject_always"} for opt in params["options"]):
        lines.append(
            "Session-wide or persistent alternatives are information only; "
            "they cannot be selected here."
        )
    lines.append("Expand Details below to inspect the exact command, parameters, and full request.")

    summary = {
        k: action[k]
        for k in ("title", "kind", "rawInput", "content", "locations")
        if action.get(k) not in (None, {}, [], "")
    }
    detail_parts = []
    if command:
        detail_parts.append("Exact command (untrusted action data):\n" + command)
    detail_parts.append("Action (untrusted action data):\n" + encode(summary).decode("utf-8"))
    if metadata is not None:
        detail_parts.append(f"{metadata_heading}\n" + encode(metadata).decode("utf-8"))
    return "\n".join(lines), "\n\n".join(detail_parts)


def _fenric_build_permission_request(child, key, generation, cfg, project_name, *, vendor="agy"):
    pending = child.permissions[key]
    rpc = child._permission_rpcs[key]
    params = pending["callback"]
    action = pending["action"]
    options = params["options"]
    one_shot = [opt for opt in options if opt["kind"] in {"allow_once", "reject_once"}]
    if not one_shot:
        return None
    choices = [opt["optionId"] for opt in one_shot]
    allow_once_count = sum(1 for opt in one_shot if opt["kind"] == "allow_once")
    reject_once_count = sum(1 for opt in one_shot if opt["kind"] == "reject_once")
    provider_label = "Grok Build" if vendor == "grok" else "Antigravity"
    if vendor == "grok":
        metadata_heading = "Tool metadata:"
        metadata = _extract_grok_tool_meta(params, action)
    else:
        metadata_heading = "Auto-review escalation metadata:"
        metadata = _extract_auto_review(params, action)
    message, action_details = _acp_permission_presentation(
        params,
        action,
        provider_label=provider_label,
        metadata_heading=metadata_heading,
        metadata=metadata,
    )
    spec = {
        "verb": "ask",
        "title": "Approve exactly one pending action",
        "message": message,
        "details": action_details,
        "details_label": "Details — exact command and action data",
        "questions": [
            {
                "id": "decision",
                "prompt": "Choose what happens to this action",
                "kind": "choice",
                "options": [
                    {
                        "id": opt["optionId"],
                        "label": (
                            (
                                "Allow once"
                                if allow_once_count == 1
                                else f"Allow once ({opt['name']})"
                            )
                            if opt["kind"] == "allow_once"
                            else (
                                "Reject once"
                                if reject_once_count == 1
                                else f"Reject once ({opt['name']})"
                            )
                        ),
                        "detail": (
                            "Allow this exact action once."
                            if opt["kind"] == "allow_once"
                            else "Reject this action once."
                        ),
                    }
                    for opt in one_shot
                ],
            }
        ],
    }
    issued = int(time.time() * 1000)
    expires = issued + cfg["lifetime_ms"]
    hostname = socket.gethostname()
    allowed_surfaces = ["local", "remote"] if cfg["allow_local_surface"] else ["remote"]
    expected = [
        {
            "surface": "remote",
            "observed_subject": cfg["expected_remote_login"],
            "authentication_basis": "tailscale_user_login",
            "node": hostname,
            "session": None,
        }
    ]
    if cfg["allow_local_surface"]:
        expected.insert(
            0,
            {
                "surface": "local",
                "observed_subject": str(os.getuid()),
                "authentication_basis": "local_process_uid",
                "node": hostname,
                "session": None,
            },
        )
    context = {
        "protocol": "fenric.operator-response.v1",
        "interaction_id": str(uuid.uuid4()),
        "audience": f"harness.{vendor}-permission",
        "host": hostname,
        "environment": f"{vendor}-acp",
        "project": project_name or vendor,
        "participant": None,
        "session": child.session_id,
        "native": {
            "harness": vendor,
            "route": f"{vendor}.permission",
            "method": "session/request_permission",
            "request_id": key,
            "thread_id": None,
            "turn_id": None,
            "item_id": None,
            "tool_use_id": action["toolCallId"],
            "approval_id": None,
            "started_at_ms": None,
            "agent_id": None,
        },
        "kind": "approval",
        "original": {"rpc": rpc, "action": action},
        "response_schema": {"type": "string", "enum": choices},
        "choices": choices,
        "scope": {"category": "one-call-tool", "tool": "session/request_permission"},
        "principal_policy": cfg["principal_policy"],
        "allowed_surfaces": allowed_surfaces,
        "issued_at_ms": issued,
        "expires_at_ms": expires,
        "destination": None,
        "presentation": {"mapping": f"fenric.{vendor}-permission.v1", "spec": spec},
        "expected_observations": expected,
    }
    transport = {
        "adapter_instance": f"harness-{vendor}",
        "host_generation": generation,
        "renderer_instance": str(uuid.uuid4()),
        "channel_id": str(uuid.uuid4()),
    }
    return {
        "type": "request",
        "context": context,
        "decision_digest": digest(context),
        "transport": transport,
    }


class FenricBridge:
    """Optional, zero-import host bridge to Fenric for live ACP permission callbacks."""

    def __init__(self, *, vendor="agy"):
        self.vendor = vendor
        self.cfg, self.status_reason = _load_fenric_config(vendor)
        self.sessions = {}
        self._exhausted = set()  # ACP permission key -> state dict

    def sockets(self):
        return [entry["sock"] for entry in self.sessions.values() if entry.get("sock") is not None]

    def availability_for(self, key):
        entry = self.sessions.get(key)
        return entry.get("availability") if entry else None

    def _close_entry(self, key, *, invalidate_reason=None):
        entry = self.sessions.pop(key, None)
        if not entry:
            return
        sock = entry.get("sock")
        if sock is not None:
            if invalidate_reason is not None and not entry.get("settled"):
                try:
                    _fenric_write_frame(
                        sock,
                        {
                            "type": "invalidate",
                            "interaction_id": entry["request"]["context"]["interaction_id"],
                            "transport": entry["request"]["transport"],
                            "reason": invalidate_reason,
                        },
                    )
                except OSError:
                    pass
            try:
                sock.close()
            except OSError:
                pass
        proc = entry.get("process")
        if proc is not None:
            try:
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=1.0)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait(timeout=1.0)
            except OSError:
                pass

    def invalidate(self, key, reason="cancelled"):
        self._close_entry(key, invalidate_reason=reason)

    def close_all(self, reason="cancelled"):
        for key in list(self.sessions):
            self._close_entry(key, invalidate_reason=reason)

    def _start_for(self, child, key, generation, project_name):
        if self.cfg is None or key in self.sessions or key in self._exhausted:
            return
        pending = child.permissions.get(key)
        if not pending or not pending.get("action_complete") or key not in child._permission_rpcs:
            return
        request = _fenric_build_permission_request(
            child, key, generation, self.cfg, project_name, vendor=self.vendor
        )
        if request is None:
            return
        parent_sock = child_sock = None
        proc = None
        try:
            parent_sock, child_sock = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
            os.set_inheritable(child_sock.fileno(), True)
            fenric_env = {
                k: v
                for k, v in os.environ.items()
                if k not in {"__PYVENV_LAUNCHER__", "VIRTUAL_ENV", "PYTHONHOME", "PYTHONPATH"}
            }
            fenric_env.setdefault("TERM", "dumb")
            proc = subprocess.Popen(
                [
                    self.cfg["python"],
                    "-I",
                    "-B",
                    "-c",
                    (
                        "import socket, sys; "
                        "from fenric.interaction import run_integrated; "
                        "run_integrated(socket.socket(fileno=int(sys.argv[1])))"
                    ),
                    str(child_sock.fileno()),
                ],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env=fenric_env,
                pass_fds=(child_sock.fileno(),),
                start_new_session=True,
            )
            child_sock.close()
            child_sock = None
            _fenric_write_frame(parent_sock, request)
            parent_sock.setblocking(False)
            self.sessions[key] = {
                "process": proc,
                "sock": parent_sock,
                "buffer": bytearray(),
                "request": request,
                "request_sha256": pending["request_sha256"],
                "availability": None,
                "settled": False,
                "failed": False,
            }
        except (OSError, ValueError):
            self.status_reason = "fenric-unavailable"
            for sock in (parent_sock, child_sock):
                if sock is not None:
                    try:
                        sock.close()
                    except OSError:
                        pass
            if proc is not None:
                try:
                    proc.terminate()
                except OSError:
                    pass

    def _consume_frames(self, child, key, entry):
        sock = entry["sock"]
        buf = entry["buffer"]
        while True:
            try:
                chunk = sock.recv(65536)
            except BlockingIOError:
                break
            except OSError:
                entry["failed"] = True
                break
            if not chunk:
                entry["failed"] = True
                break
            buf.extend(chunk)
            if len(buf) > 1 << 20:
                entry["failed"] = True
                break
        changed = False
        while len(buf) >= 4:
            length = struct.unpack(">I", buf[:4])[0]
            if not 0 < length <= (1 << 20):
                entry["failed"] = True
                break
            if len(buf) < 4 + length:
                break
            raw = bytes(buf[4 : 4 + length])
            del buf[: 4 + length]
            try:
                frame = json.loads(raw.decode("utf-8"), object_pairs_hook=strict_object)
            except (ValueError, UnicodeError):
                entry["failed"] = True
                break
            ftype = frame.get("type")
            req = entry["request"]
            ctx = req["context"]
            if ftype == "availability":
                if (
                    frame.get("interaction_id") == ctx["interaction_id"]
                    and frame.get("transport") == req["transport"]
                    and frame.get("surface") == "remote"
                ):
                    if frame.get("state") == "available" and isinstance(
                        frame.get("protected_capability"), str
                    ):
                        entry["availability"] = {
                            "schema": "fenric.availability.v1",
                            "interaction_id": ctx["interaction_id"],
                            "url": frame["protected_capability"],
                            "expires_at_ms": ctx["expires_at_ms"],
                            "host_label": self.cfg["host_label"],
                        }
                        changed = True
                    elif frame.get("state") == "unavailable":
                        entry["availability"] = None
                        changed = True
            elif ftype == "response":
                resp = frame.get("response")
                entry["settled"] = True
                changed = True
                delivered = False
                if (
                    isinstance(resp, dict)
                    and resp.get("interaction_id") == ctx["interaction_id"]
                    and resp.get("decision_digest") == req["decision_digest"]
                    and resp.get("transport") == req["transport"]
                    and resp.get("expires_at_ms") == ctx["expires_at_ms"]
                    and int(time.time() * 1000) < ctx["expires_at_ms"]
                    and resp.get("collection") == "answered"
                    and isinstance(resp.get("answer"), str)
                    and resp["answer"] in ctx["choices"]
                    and self._observation_valid(ctx, resp.get("observation"))
                ):
                    try:
                        child.resolve_permission(key, entry["request_sha256"], resp["answer"])
                        delivered = True
                    except Unavailable:
                        delivered = False
                common = {
                    "interaction_id": ctx["interaction_id"],
                    "decision_digest": req["decision_digest"],
                    "transport": req["transport"],
                    "settlement_id": resp.get("settlement_id", "")
                    if isinstance(resp, dict)
                    else "",
                }
                try:
                    _fenric_write_frame(
                        sock, {"type": "worker_receipt", **common, "outcome": "received"}
                    )
                    _fenric_write_frame(
                        sock,
                        {
                            "type": "delivery_disposition",
                            **common,
                            "native": ctx["native"],
                            "outcome": "delivered" if delivered else "refused",
                            "evidence": "callback-return" if delivered else "not-submitted",
                        },
                    )
                except OSError:
                    pass
                entry["failed"] = True
                break
            elif ftype == "terminal":
                entry["failed"] = True
                break
        return changed

    @staticmethod
    def _observation_valid(ctx, obs):
        if not isinstance(obs, dict):
            return False
        keys = ("surface", "observed_subject", "authentication_basis", "node", "session")
        return (
            {k: obs.get(k) for k in keys} in ctx["expected_observations"]
            and obs.get("surface") in ctx["allowed_surfaces"]
            and obs.get("policy_ref") == ctx["principal_policy"]
            and isinstance(obs.get("observed_at_ms"), int)
            and ctx["issued_at_ms"] <= obs["observed_at_ms"] < ctx["expires_at_ms"]
        )

    def sync(self, child, generation, project_name):
        """Start Fenric for new complete permissions, process frames, and clean stale ones."""
        changed = False
        for key in list(self._exhausted):
            if key not in child.permissions:
                self._exhausted.discard(key)
        for key in list(self.sessions):
            if key not in child.permissions:
                self._close_entry(key, invalidate_reason="host-resolved")
                changed = True
        if self.cfg is not None:
            for key in list(child.permissions):
                if key not in self.sessions and key not in self._exhausted:
                    self._start_for(child, key, generation, project_name)
                    if key in self.sessions:
                        changed = True
        for key in list(self.sessions):
            entry = self.sessions.get(key)
            if entry is None:
                continue
            if self._consume_frames(child, key, entry):
                changed = True
            if entry["failed"] or (entry["process"].poll() is not None and not entry["buffer"]):
                self._exhausted.add(key)
                if not entry["settled"]:
                    self.status_reason = "fenric-unavailable"
                self._close_entry(key)
                changed = True
        return changed
