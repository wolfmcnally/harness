"""Grok Build ACP JSON-RPC subprocess driver, settings readback, and Fenric bridge."""

from __future__ import annotations

from collections import deque
import importlib.util
import json
import os
from pathlib import Path
import selectors
import signal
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


_base = _load_sibling("harness_agy_acp", "harness_agy_acp.py")
_core = _load_sibling("harness_core", "harness_core.py")

MAX_JSON = _base.MAX_JSON
MAX_NATIVE_FRAME = _base.MAX_NATIVE_FRAME
MAX_SETTINGS = _base.MAX_SETTINGS
MAX_PENDING = _base.MAX_PENDING
MAX_EVENTS = _base.MAX_EVENTS
MAX_ACTION_BYTES = _base.MAX_ACTION_BYTES
IDLE_SECONDS = _base.IDLE_SECONDS

Unavailable = _base.Unavailable
CleanupUnverified = _base.CleanupUnverified
NativeWriteError = _base.NativeWriteError
NativeRejected = _base.NativeRejected

now = _base.now
encode = _base.encode
_reject_json_constant = _base._reject_json_constant
file_sha256 = _base.file_sha256
digest = _base.digest
strict_object = _base.strict_object
merge_action = _base.merge_action
action_identity = _base.action_identity
socket_path = _base.socket_path
socket_line = _base.socket_line
socket_request = _base.socket_request
_extract_grok_tool_meta = _base._extract_grok_tool_meta
FenricBridge = _base.FenricBridge

SETTINGS = {"model": "model", "effort": "reasoning_effort"}


def _synthesized_options_from_models(models_block):
    """Fallback option projection if a Grok Build release omits configOptions."""
    if not isinstance(models_block, dict):
        return None
    current = models_block.get("currentModelId")
    avail = models_block.get("availableModels")
    if not isinstance(current, str) or not isinstance(avail, list):
        return None
    options = []
    for row in avail:
        if isinstance(row, dict) and isinstance(row.get("modelId"), str):
            options.append({"value": row["modelId"], "name": row.get("name", row["modelId"])})
    if not options:
        return None
    return [{"id": "model", "category": "model", "currentValue": current, "options": options}]


class GrokACP:
    """One owned bounded JSON-lines ACP connection to `grok agent --no-leader stdio`."""

    def __init__(self, namespace, cwd, *, verified_executable=None):
        argv = namespace.argv()
        self.runtime_guard = None
        if verified_executable is not None:
            if (argv[0], file_sha256(argv[0])) != verified_executable:
                raise Unavailable("grok-runtime-changed")
        else:
            try:
                pinned = _core.require_qualified_runtime_if_pinned("grok", argv[0])
            except _core.Unavailable:
                raise Unavailable("grok-runtime-changed") from None
            if isinstance(pinned, dict) and pinned.get("authentic_replacement"):
                self.runtime_guard = pinned
        self.process = subprocess.Popen(
            argv,
            cwd=cwd,
            env=namespace.env(),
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
        self._pre_new_session_id = None
        self.closed = False
        self.close_started = False
        self.poisoned = False
        self.setup_deadline = None
        self.observations = {}
        self.capabilities = {}

    def observe_update(self, update):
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

    def observe_xai_update(self, update):
        if not isinstance(update, dict):
            return
        kind = update.get("sessionUpdate")
        observed = now()
        if kind == "turn_completed":
            usage = update.get("usage")
            if isinstance(usage, dict):
                used = usage.get("contextTokensUsed") or usage.get("inputTokens")
                total = usage.get("contextWindowTokens")
                if type(used) is int and used >= 0:
                    prev = self.observations.get("usage", {})
                    self.observations["usage"] = {
                        "used_tokens": used,
                        "capacity_tokens": total
                        if type(total) is int and total > 0
                        else prev.get("capacity_tokens"),
                        "source": "native-ACP-turn-completed",
                        "observed_at": observed,
                    }
        elif kind == "session_info_update":
            title = update.get("title")
            if isinstance(title, str) and len(title) <= 1024:
                self.observations["title"] = {
                    "value": title,
                    "source": "native-ACP-xai-session-info-update",
                    "observed_at": observed,
                }

    def observe_options(self, options):
        if (
            not isinstance(options, list)
            or len(options) > 64
            or any(not isinstance(option, dict) for option in options)
            or len(encode(options)) > 32768
        ):
            raise Unavailable("grok-invalid-native-options")
        selected = [option for option in options if option.get("id") in SETTINGS.values()]
        if len({option["id"] for option in selected}) != len(selected):
            raise Unavailable("grok-invalid-native-options")
        self.observations["settings"] = {
            "config_options": selected,
            "source": "native-ACP-config-options",
            "observed_at": now(),
        }

    def event(self, message, truncated):
        self.event_count += 1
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
            raise Unavailable("grok-permission-limit-or-duplicate")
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
            raise Unavailable("grok-invalid-permission-request")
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
        tool_meta = _extract_grok_tool_meta(params, action)
        entry = {
            "request_id": key if len(encode(key)) <= 1024 else None,
            "request_sha256": digest(value),
            "callback": params if len(encode(params)) <= MAX_ACTION_BYTES else None,
            "action": action if len(encode(action)) <= MAX_ACTION_BYTES else None,
            "action_complete": complete,
            "observed_at": now(),
        }
        if tool_meta is not None and len(encode(tool_meta)) <= MAX_ACTION_BYTES:
            entry["tool_meta"] = tool_meta
        self.permissions[key] = entry
        self._permission_rpcs[key] = value

    def elicitation(self, value):
        key, params = value["id"], value.get("params", {})
        if key in self.elicitations or len(self.elicitations) >= MAX_PENDING:
            raise Unavailable("grok-permission-limit-or-duplicate")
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
            raise Unavailable("grok-permission-not-pending")
        pending = self.permissions[request_id]
        if (
            pending.get("request_sha256") != request_sha256
            or not pending.get("action_complete")
            or not isinstance(pending.get("callback"), dict)
        ):
            raise Unavailable("grok-permission-custody-mismatch")
        options = pending["callback"].get("options", [])
        matched = [
            opt
            for opt in options
            if opt.get("optionId") == option_id and opt.get("kind") in {"allow_once", "reject_once"}
        ]
        if len(matched) != 1:
            raise Unavailable("grok-permission-option-unavailable")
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
            "schema": "harness.grok-permissions.v1",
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
                    raise TimeoutError("grok-cancel-drain-deadline")
                key = next(iter(self.permissions))
                self.write(
                    {"jsonrpc": "2.0", "id": key, "result": {"outcome": {"outcome": "cancelled"}}}
                )
                del self.permissions[key]
                self._permission_rpcs.pop(key, None)
            while self.elicitations:
                if time.monotonic() >= deadline:
                    raise TimeoutError("grok-cancel-drain-deadline")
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
            raise Unavailable("grok-message-limit")
        return body

    def write(self, message, guard=None):
        body = self.frame(message)
        if self.poisoned or self.receive_failure or self.write_closed or self.writing:
            raise NativeWriteError("grok-native-write-poisoned", False)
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
                    raise TimeoutError("grok-write-deadline")
                try:
                    count = os.write(fd, body[offset:])
                    if count <= 0:
                        raise Unavailable("grok-native-write")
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
            raise Unavailable("grok-pending-limit")
        message = {"jsonrpc": "2.0", "id": self.next_id + 1, "method": method, "params": params}
        self.frame(message)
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
            self._fail_receive("grok-invalid-native-message")
        if not isinstance(value, dict) or value.get("jsonrpc") != "2.0":
            self._fail_receive("grok-invalid-native-message")
        if len(line) + 1 > MAX_JSON:
            params = value.get("params")
            update = params.get("update") if isinstance(params, dict) else None
            if (
                value.get("method") not in {"session/update", "_x.ai/session/update"}
                or {"id", "result", "error"}.intersection(value)
                or not isinstance(update, dict)
            ):
                self._fail_receive("grok-message-limit")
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
                    self._fail_receive("grok-native-frame-truncated")
                continue
            self.output_bytes += len(chunk)
            if self.output_bytes > 64 * 1024 * 1024:
                raise Unavailable("grok-native-output-limit")
            if not native:
                continue
            scan_from, self.scanned_prefix = self.scanned_prefix, 0
            self.buffer.extend(chunk)
            while (newline := self.buffer.find(b"\n", scan_from)) >= 0:
                value, truncated = self._decode_frame(self.buffer[:newline])
                del self.buffer[: newline + 1]
                scan_from = 0
                if "method" in value:
                    method = value["method"]
                    params = value.get("params", {})
                    if method == "session/request_permission" and "id" in value:
                        if (
                            not self.session_id
                            or not isinstance(params, dict)
                            or params.get("sessionId") != self.session_id
                        ):
                            self._fail_receive("grok-native-identity-mismatch")
                        if type(value["id"]) not in {int, str}:
                            raise Unavailable("grok-invalid-native-request-id")
                        self.permission(value)
                    elif "id" in value and isinstance(method, str) and method:
                        if (
                            not self.session_id
                            or not isinstance(params, dict)
                            or params.get("sessionId") != self.session_id
                        ):
                            self._fail_receive("grok-native-identity-mismatch")
                        if type(value["id"]) not in {int, str}:
                            raise Unavailable("grok-invalid-native-request-id")
                        self.elicitation(value)
                    elif method == "session/update":
                        if not isinstance(params, dict):
                            self._fail_receive("grok-native-identity-mismatch")
                        incoming_sid = params.get("sessionId")
                        if self.session_id is None and any(
                            row["method"] == "session/new" and row["state"] == "possible"
                            for row in self.pending.values()
                        ):
                            try:
                                valid_pre = (
                                    isinstance(incoming_sid, str)
                                    and str(uuid.UUID(incoming_sid)) == incoming_sid
                                )
                            except ValueError:
                                valid_pre = False
                            if not valid_pre or (
                                self._pre_new_session_id is not None
                                and incoming_sid != self._pre_new_session_id
                            ):
                                self._fail_receive("grok-native-identity-mismatch")
                            self._pre_new_session_id = incoming_sid
                        elif not self.session_id or incoming_sid != self.session_id:
                            self._fail_receive("grok-native-identity-mismatch")
                        self.observe_update(params.get("update"))
                    elif isinstance(method, str) and method.startswith("_x.ai/"):
                        if (
                            isinstance(params, dict)
                            and "sessionId" in params
                            and self.session_id
                            and params.get("sessionId") != self.session_id
                        ):
                            self._fail_receive("grok-native-identity-mismatch")
                        if method == "_x.ai/session/update" and isinstance(params, dict):
                            self.observe_xai_update(params.get("update"))
                    else:
                        raise Unavailable("grok-server-method-unavailable")
                else:
                    if ("result" in value) == ("error" in value):
                        raise Unavailable("grok-invalid-native-response")
                    key = value.get("id")
                    if type(key) is str and key == "skills-reload":
                        # Grok Build's internal skill file watcher emits an unsolicited
                        # JSON-RPC response with string id "skills-reload". Record it as
                        # an observed event rather than aborting the active turn.
                        pass
                    else:
                        if type(key) is not int or key not in self.pending:
                            self.observations["uncorrelated_response"] = {
                                "received_id": key,
                                "pending_ids": sorted(self.pending),
                                "has_result": "result" in value,
                                "has_error": "error" in value,
                                "observed_at": now(),
                            }
                            self.event(value, truncated)
                            raise Unavailable("grok-uncorrelated-native-response")
                        row = self.pending[key]
                        if row["state"] != "possible":
                            raise Unavailable("grok-duplicate-native-response")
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
                            res = (
                                value.get("result") if isinstance(value.get("result"), dict) else {}
                            )
                            if row["method"] in {"session/new", "session/resume"}:
                                native_id = res.get("sessionId", self.session_id)
                                try:
                                    valid = (
                                        isinstance(native_id, str)
                                        and str(uuid.UUID(native_id)) == native_id
                                    )
                                except ValueError:
                                    valid = False
                                if (
                                    not valid
                                    or (self.session_id and native_id != self.session_id)
                                    or (
                                        row["method"] == "session/new"
                                        and self._pre_new_session_id is not None
                                        and native_id != self._pre_new_session_id
                                    )
                                ):
                                    raise Unavailable("grok-native-identity-mismatch")
                                self.session_id = native_id
                                self._pre_new_session_id = None
                            opts = res.get("configOptions")
                            if opts is None and row["method"] in {
                                "session/new",
                                "session/resume",
                            }:
                                opts = _synthesized_options_from_models(res.get("models"))
                            if opts is not None:
                                self.observe_options(opts)
                self.event(value, truncated)
            if len(self.buffer) == MAX_NATIVE_FRAME:
                self._fail_receive("grok-message-limit")
            self.scanned_prefix = len(self.buffer)
        self.drain_cancel()
        if self.process.poll() is not None and not any(
            row["state"] != "possible" for row in self.pending.values()
        ):
            raise Unavailable("grok-native-exited")

    def request(self, method, params, seconds, guard=None):
        end = time.monotonic() + seconds
        if self.setup_deadline is not None:
            end = min(end, self.setup_deadline)
        if time.monotonic() >= end:
            raise TimeoutError("grok-native-deadline")
        key = self.send(method, params, guard=guard)
        while self.pending[key]["state"] == "possible":
            if time.monotonic() >= end:
                raise TimeoutError("grok-native-deadline")
            self.pump(min(0.05, max(0, end - time.monotonic())))
        row = self.pending.pop(key)
        if row["state"] == "error":
            raise NativeRejected("grok-native-rejected")
        if row["state"] != "completed" or not isinstance(row["result"], dict):
            raise Unavailable("grok-native-rejected")
        return row["result"]

    def initialize(self):
        initialized = self.request(
            "initialize",
            {
                "protocolVersion": 1,
                "clientCapabilities": {},
                "clientInfo": {"name": "harness", "version": "0.3.4"},
            },
            15,
        )
        if initialized.get("protocolVersion") != 1:
            raise Unavailable("grok-protocol-unavailable")
        capabilities = initialized.get("agentCapabilities", {})
        if not isinstance(capabilities, dict) or len(encode(capabilities)) > 8192:
            raise Unavailable("grok-native-capabilities-invalid")
        meta = initialized.get("_meta")
        if isinstance(meta, dict):
            commands = meta.get("availableCommands")
            if isinstance(commands, list) and len(commands) <= 128:
                names = [
                    row["name"]
                    for row in commands
                    if isinstance(row, dict)
                    and isinstance(row.get("name"), str)
                    and 0 < len(row["name"]) <= 128
                ]
                if names:
                    self.observations["commands"] = {
                        "names": names,
                        "source": "native-ACP-initialize-commands",
                        "observed_at": now(),
                    }
        if self.runtime_guard is not None:
            self._verify_server_progression(
                initialized,
                prior_version=self.runtime_guard.get("min_version"),
            )
        self.capabilities = capabilities
        return initialized

    @staticmethod
    def _server_info(initialized):
        info = initialized.get("agentInfo")
        if isinstance(info, dict) and isinstance(info.get("version"), str):
            return info
        meta = initialized.get("_meta")
        version = meta.get("agentVersion") if isinstance(meta, dict) else None
        if isinstance(version, str) and version:
            return {"name": "Grok Build", "version": version}
        return info if isinstance(info, dict) else None

    @classmethod
    def _verify_server_progression(cls, initialized, *, prior_version=None, expected_version=None):
        server = cls._server_info(initialized)
        observed_version = server.get("version") if isinstance(server, dict) else None
        if not isinstance(observed_version, str):
            raise Unavailable("grok-runtime-upgrade-unqualified")
        if expected_version is not None and observed_version != expected_version:
            raise Unavailable("grok-runtime-upgrade-unqualified")
        if prior_version is not None:
            allowed, _ = _core.version_upgrade_allowed("grok", prior_version, observed_version)
            if not allowed:
                raise Unavailable("grok-runtime-upgrade-unqualified")
        elif _core.parse_provider_version("grok", observed_version) is None:
            raise Unavailable("grok-runtime-upgrade-unqualified")

    def setup(
        self,
        cwd,
        *,
        session_id=None,
        model=None,
        effort=None,
        deadline=None,
        verified_runtime=None,
        min_version=None,
    ):
        self.setup_deadline = deadline
        initialized = self.initialize()
        if verified_runtime is not None and verified_runtime.get("version") is not None:
            self._verify_server_progression(
                initialized,
                prior_version=verified_runtime.get("min_version"),
                expected_version=verified_runtime.get("version"),
            )
        elif min_version is not None:
            self._verify_server_progression(initialized, prior_version=min_version)
        method = "session/new"
        params = {"cwd": cwd, "mcpServers": []}
        if session_id:
            sessions = self.capabilities.get("sessionCapabilities", {})
            if not isinstance(sessions, dict) or "resume" not in sessions:
                raise Unavailable("grok-resume-unavailable")
            method = "session/resume"
            params["sessionId"] = session_id
            self.session_id = session_id
        setup = self.request(method, params, 300 if session_id else 15)
        native_id = setup.get("sessionId", session_id)
        if (
            not isinstance(native_id, str)
            or str(uuid.UUID(native_id)) != native_id
            or (session_id and native_id != session_id)
        ):
            raise Unavailable("grok-native-identity-mismatch")
        self.session_id = native_id
        fields = {
            field: wanted
            for field, wanted in (("model", model), ("effort", effort))
            if wanted is not None
        }
        settings_selection(self, fields)
        current = settings_readback(self, fields) if fields else {}
        for field, wanted in fields.items():
            if current.get(field) == wanted:
                continue
            self.pump(0)
            self.set_option(field, wanted)
        options = self.observations.get("settings", {}).get("config_options", [])
        if fields and any(
            settings_readback(self, fields)[field] != wanted for field, wanted in fields.items()
        ):
            raise Unavailable("grok-session-setting-unverified")
        self.setup_deadline = None
        return {
            "session_id": native_id,
            "server": self._server_info(initialized),
            "config_options": options,
            "capabilities": self.capabilities,
        }

    def set_option(self, field, wanted):
        def guard():
            if self.permissions or self.has_active_prompt():
                raise Unavailable("grok-session-not-idle")
            settings_selection(self, {field: wanted})

        reply = self.request(
            "session/set_config_option",
            {"sessionId": self.session_id, "configId": SETTINGS[field], "value": wanted},
            10,
            guard=guard,
        )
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
            raise Unavailable("grok-session-setting-unverified")
        if settings_readback(self, {field})[field] != wanted:
            raise Unavailable("grok-session-setting-unverified")

    def rename_session(self, title, cwd):
        reply = self.request(
            "_x.ai/session/rename",
            {"sessionId": self.session_id, "title": title, "cwd": cwd},
            10,
        )
        if reply.get("success") is not True:
            raise Unavailable("grok-rename-unverified")
        self.observations["title"] = {
            "value": title,
            "source": "native-ACP-rename",
            "observed_at": now(),
        }
        return reply

    def session_info(self):
        reply = self.request("_x.ai/session/info", {"sessionId": self.session_id}, 10)
        info = reply.get("result") if isinstance(reply.get("result"), dict) else reply
        if not isinstance(info, dict):
            raise Unavailable("grok-session-info-invalid")
        ctx = info.get("context")
        if isinstance(ctx, dict):
            used = ctx.get("used")
            total = ctx.get("total")
            if type(used) is int and used >= 0 and type(total) is int and total > 0:
                self.observations["usage"] = {
                    "used_tokens": used,
                    "capacity_tokens": total,
                    "compaction_count": ctx.get("compactionCount")
                    if type(ctx.get("compactionCount")) is int
                    else None,
                    "source": "native-ACP-session-info",
                    "observed_at": now(),
                }
        return info

    def cancel(self):
        self.cancelling = True
        self.write(
            {"jsonrpc": "2.0", "method": "session/cancel", "params": {"sessionId": self.session_id}}
        )
        self.drain_cancel()

    def process_tree(self):
        observed = subprocess.run(
            ["ps", "-axo", "pid=,ppid=,pgid=,lstart=,comm="],
            capture_output=True,
            text=True,
            check=True,
            timeout=3,
        )
        if len(observed.stdout) > 8 * 1024 * 1024:
            raise Unavailable("grok-process-map-limit")
        rows = {}
        for line in observed.stdout.splitlines():
            fields = line.split(None, 8)
            if len(fields) < 9:
                raise Unavailable("grok-process-map-invalid")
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
        owned_groups = {rows[pid]["group"] for pid in owned if pid in rows}
        owned_groups.add(self.process.pid)
        group_members = {pid for pid, row in rows.items() if row["group"] in owned_groups}
        selected = {pid: rows[pid] for pid in owned | group_members if pid in rows}
        safe = group_members <= owned and all(
            pgid in owned for pgid in owned_groups if pgid in rows or pgid == self.process.pid
        )
        return selected, safe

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
        if self.closed:
            return
        if self.close_started:
            raise Unavailable("grok-cleanup-outcome-uncertain")
        self.close_started = True
        initial, _ = self.process_tree()
        failure = None
        try:
            self.setup_deadline = None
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
                        safe = all(
                            row["group"] in initial
                            and pid in initial
                            and row["start"] == initial[pid]["start"]
                            for pid, row in members.items()
                        )
                    if not safe:
                        raise Unavailable("grok-cleanup-custody-unverified")
                    target_groups = {row["group"] for row in members.values()}
                    if self.process.pid in members:
                        target_groups.add(self.process.pid)
                    for pgid in sorted(target_groups):
                        try:
                            os.killpg(pgid, sig)
                        except ProcessLookupError:
                            pass
                    end = time.monotonic() + 3
                    while time.monotonic() < end:
                        self.process.poll()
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
            raise Unavailable("grok-cleanup-descendants-unverified")
        self.closed = True
        if failure is not None:
            raise Unavailable("grok-native-close-unverified") from failure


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
            raise Unavailable("grok-session-settings-unavailable")
        for row in choices:
            if not isinstance(row, dict):
                raise Unavailable("grok-invalid-native-options")
            group = row.get("options")
            if group is None:
                flattened.append(row.get("value"))
            elif isinstance(group, list) and len(group) <= 256:
                flattened.extend(x.get("value") for x in group if isinstance(x, dict))
            else:
                raise Unavailable("grok-invalid-native-options")
        if fields[field] not in flattened:
            raise Unavailable("grok-session-setting-unadvertised")
    return [(SETTINGS[field], fields[field]) for field in SETTINGS if field in fields]


def settings_readback(child, fields):
    """Resolve only explicitly selected fields from a complete native readback."""
    options = child.observations.get("settings", {}).get("config_options", [])
    values = {row["id"]: row.get("currentValue") for row in options}
    selected = {}
    for field in fields:
        value = values.get(SETTINGS.get(field))
        if field not in SETTINGS or not isinstance(value, str) or not 0 < len(value) <= 1024:
            raise Unavailable("grok-settings-readback-unresolved")
        selected[field] = value
    return selected
