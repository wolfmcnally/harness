"""Closed public Python library surface for Harness operations.

Public exports (exact __all__):
- execute(request) -> dict: bounded harness.v1 mapping-to-mapping dispatch.
- create_worker(...): domain worker creation with explicit model/effort and receipt.
- act_on_session(...): existing-session actions including resolution, locking,
  recheck, controls, log/snapshot and interactive terminal attach.
- resolve_scope(...): pre-discovery validation and exact target or provider-page
  resolution under one shared deadline.
- HarnessError: domain exception for human/library workflows.

Importing this module performs no discovery, process launch, settings access or input.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from contextlib import contextmanager
import importlib.util
import json
import math
import os
from pathlib import Path
import re
import sys
from typing import Any
import uuid

__all__ = (
    "HarnessError",
    "act_on_session",
    "create_worker",
    "execute",
    "resolve_scope",
)

_PROVIDERS = frozenset({"claude", "codex", "agy", "grok"})
_SESSION_ACTIONS = frozenset(
    {
        "attach",
        "steer",
        "rename",
        "stop",
        "cancel",
        "permission",
        "log",
        "snapshot",
        "context",
        "settings",
        "compact",
        "compact-status",
    }
)
_CONTROL_ACTIONS = frozenset({"context", "settings", "compact", "compact-status"})


def _load_runtime():
    cached = sys.modules.get("harness_runtime")
    if cached is not None:
        return cached
    path = Path(__file__).resolve().with_name("harness_runtime.py")
    spec = importlib.util.spec_from_file_location("harness_runtime", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules["harness_runtime"] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop("harness_runtime", None)
        raise
    return module


_runtime = _load_runtime()
HarnessError = _runtime.HarnessError


def _api():
    return _runtime._local_api_module()


@contextmanager
def _isolated_operation(*, reset: bool = False):
    previous = dict(vars(_runtime._operation))
    if reset:
        vars(_runtime._operation).clear()
    try:
        yield
    except Exception as exc:
        if _runtime.pexpect is not None and isinstance(exc, _runtime.pexpect.ExceptionPexpect):
            raise HarnessError(f"PTY error; result may be uncertain: {exc}") from None
        raise
    finally:
        vars(_runtime._operation).clear()
        vars(_runtime._operation).update(previous)


def _remaining_timeout(budget, maximum: float | None = None) -> float:
    left = budget.left()
    if maximum is not None:
        left = min(maximum, left)
    if left < 0.1:
        raise HarnessError("deadline-exceeded")
    return left


def execute(request: Mapping[str, Any]) -> dict[str, Any]:
    """Execute one bounded harness.v1 request mapping and return the classified result.

    For a valid requested `max_bytes`, the bound includes the compact UTF-8 JSON
    encoding (`ensure_ascii=False`, separators `(`,`, `:`)`) plus one trailing
    newline byte. Invalid or non-mapping input returns the classified `invalid`
    envelope with `target` and `correlation` set to `None`.
    """
    payload = (
        dict(request) if isinstance(request, Mapping) and not isinstance(request, dict) else request
    )
    with _isolated_operation(reset=True):
        return _api().handle_request(payload, _runtime)


def create_worker(
    provider: str,
    prompt: str,
    *,
    model: str,
    effort: str,
    cwd: str | None = None,
    name: str | None = None,
    project: str | None = None,
    receipt_path: str | None = None,
    execution_mode: str | None = None,
) -> dict[str, Any]:
    """Create a new worker through the shared creation and receipt core."""
    if provider not in _PROVIDERS:
        raise HarnessError(
            "new requires claude, codex, agy or grok immediately after the subcommand"
        )
    for flag, value in (("model", model), ("effort", effort)):
        if not _runtime.check_setting(value):
            raise HarnessError(f"--{flag} requires an explicit nonempty value")
    if provider == "codex" and not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]*", effort):
        raise HarnessError("Invalid Codex effort level")
    checked_prompt = _runtime.check_prompt_utf8(prompt)
    if provider == "claude" and "\0" in checked_prompt:
        raise HarnessError("prompt contains terminal-control characters")
    checked_name = _runtime.check_name(name) if name is not None else None
    creation_cwd = str(Path.cwd().resolve(strict=True))
    if cwd is not None:
        if not isinstance(cwd, str) or not cwd.strip():
            raise HarnessError("--cwd requires an accessible directory")
        directory = Path(cwd).expanduser().resolve(strict=True)
        if not directory.is_dir() or not os.access(directory, os.R_OK | os.X_OK):
            raise HarnessError("--cwd requires an accessible directory")
        creation_cwd = str(directory)
    with _isolated_operation(reset=True):
        api = _api()
        try:
            return api.new_worker_creation(
                _runtime,
                provider,
                checked_prompt,
                model,
                effort,
                cwd=creation_cwd,
                name=checked_name,
                project=project,
                receipt_path=receipt_path,
                execution_mode=execution_mode,
            )
        except api.Unavailable as exc:
            raise HarnessError(str(exc)) from None


def resolve_scope(
    operation: str,
    *,
    provider: str | None = None,
    session_ids: Sequence[str] | None = None,
    endpoint: str | None = None,
    components: Sequence[str] | None = None,
    limit: int = 100,
    timeout_seconds: float = 25.0,
    max_bytes: int = 32768,
) -> dict[str, Any]:
    """Validate before discovery and resolve exact scoped targets or provider pages.

    Supported operations:
    - `"sessions"`: validates before any provider call, queries bounded provider
      pages under one shared budget (`[provider]` or `["claude", "codex"]`), and
      synthesizes a classified `unavailable` / `deadline-exceeded` row when the
      shared budget runs out. Returns `{"providers": [...], "coverage": "bounded-provider-pages"}`.
    - `"quiescence"` / `"maintenance_plan"` (or `"maintenance-plan"`): validates
      non-discovery fields and 1..50 unique full UUIDs before discovery, resolves
      each exact target under one shared budget, and returns
      `{"targets": [...], "timeout_seconds": remaining}`.
    """
    normalized = operation.replace("-", "_")
    if provider is not None and provider not in _PROVIDERS:
        raise HarnessError(f"unsupported provider: {provider!r}")
    if provider in {"claude", "agy", "grok"} and endpoint is not None:
        raise HarnessError("--endpoint restricts the target to codex")
    with _isolated_operation(reset=True):
        api = _api()
        if normalized == "sessions":
            if endpoint is not None:
                raise HarnessError("--endpoint is not supported for sessions")
            request: dict[str, Any] = {
                "protocol": "harness.v1",
                "operation": "sessions",
                "timeout_seconds": timeout_seconds,
                "limit": limit,
                "max_bytes": max_bytes,
            }
            if provider:
                request["target"] = {"vendor": provider}
            # Independently bounded provider pages, validated before any provider call.
            api.validate(dict(request, target={"vendor": provider or "claude"}), _runtime)
            outcomes = []
            budget = api.Budget(timeout_seconds)
            for item_provider in [provider] if provider else ["claude", "codex"]:
                try:
                    left = budget.left()
                except TimeoutError:
                    left = 0.0
                if left < 0.1:
                    row = dict(request, target={"vendor": item_provider})
                    outcome = api.response(row)
                    outcome.update(
                        status="unavailable", reason="deadline-exceeded", target=row["target"]
                    )
                    outcomes.append(outcome)
                    continue
                row = dict(request, target={"vendor": item_provider}, timeout_seconds=left)
                outcomes.append(api.handle_request(row, _runtime))
            return {"providers": outcomes, "coverage": "bounded-provider-pages"}
        if normalized not in {"quiescence", "maintenance_plan"}:
            raise HarnessError(f"unsupported scoped operation: {operation!r}")
        raw_ids = list(session_ids or ())
        if not raw_ids and normalized == "maintenance_plan":
            if endpoint is not None:
                raise HarnessError("--endpoint requires a session scope")
            return {"targets": [], "timeout_seconds": timeout_seconds}
        ids = [_runtime.sid(value) for value in raw_ids]
        if not 1 <= len(ids) <= 50 or len(ids) != len(set(ids)):
            raise HarnessError("scope requires 1..50 unique session IDs")
        check: dict[str, Any] = {
            "protocol": "harness.v1",
            "operation": "maintenance_plan",
            "timeout_seconds": timeout_seconds,
            "max_bytes": max_bytes,
        }
        if provider and normalized != "quiescence":
            check["target"] = {"vendor": provider}
        if normalized != "quiescence" and components is not None:
            check["components"] = list(components)
        api.validate(check, _runtime)
        budget = api.Budget(timeout_seconds)
        targets = []
        action_name = operation.replace("_", "-")
        for session_id in ids:
            binding = api.resolve_cli_target(
                _runtime,
                session_id,
                provider,
                endpoint,
                budget=budget,
                action=action_name,
            )
            target: dict[str, Any] = {"vendor": binding["vendor"], "session_id": session_id}
            if binding["vendor"] == "codex":
                target["endpoint"] = binding["endpoint"]
            targets.append(target)
        return {"targets": targets, "timeout_seconds": _remaining_timeout(budget)}


def act_on_session(
    action: str,
    session_id: str,
    *,
    provider: str | None = None,
    endpoint: str | None = None,
    prompt: str | None = None,
    name: str | None = None,
    lines: int | None = None,
    timeout_seconds: float | None = None,
    cols: int | None = None,
    rows: int | None = None,
    model: str | None = None,
    effort: str | None = None,
    execution_mode: str | None = None,
    turn_id: str | None = None,
    item_id: str | None = None,
    boundary_id: str | None = None,
) -> dict[str, Any]:
    """Resolve, lock, recheck and run one existing-session action, including terminal attach."""
    if action not in _SESSION_ACTIONS:
        raise HarnessError(f"unsupported session action: {action!r}")
    if provider is not None and provider not in _PROVIDERS:
        raise HarnessError(f"unsupported provider: {provider!r}")
    if provider in {"claude", "agy", "grok"} and endpoint is not None:
        raise HarnessError("--endpoint restricts the target to codex")
    canonical_id = _runtime.sid(session_id)
    # Validate independent fields before any discovery subprocess.
    if action == "settings" and execution_mode is not None and provider != "agy":
        raise HarnessError("--execution-mode requires an explicit agy target")
    if action == "settings" and execution_mode is not None and execution_mode != "auto":
        raise HarnessError("unsupported --execution-mode")
    if action == "steer":
        if prompt is None:
            raise HarnessError("prompt cannot be empty")
        _runtime.check_prompt_utf8(prompt)
        if provider == "claude":
            _runtime.check_prompt(prompt)
    if action == "rename":
        if name is None:
            raise HarnessError("name must be a nonempty single line with no control characters")
        _runtime.check_name(name)
    log_lines = 10 if lines is None else lines
    if action == "log" and (type(log_lines) is not int or log_lines < 1):
        raise HarnessError("--n must be a positive integer")
    if action in _CONTROL_ACTIONS | {"snapshot"}:
        timeout = (
            (10.0 if action == "snapshot" else 25.0) if timeout_seconds is None else timeout_seconds
        )
        maximum = 120 if action == "compact" else 25
        minimum = 1 if action == "snapshot" else 0.1
        if (
            isinstance(timeout, bool)
            or not isinstance(timeout, (int, float))
            or not math.isfinite(timeout)
            or not minimum <= timeout <= maximum
        ):
            raise HarnessError(f"--timeout must be between {minimum} and {maximum} seconds")
    else:
        timeout = 25.0 if timeout_seconds is None else timeout_seconds
        if (
            isinstance(timeout, bool)
            or not isinstance(timeout, (int, float))
            or not math.isfinite(timeout)
            or timeout <= 0
        ):
            raise HarnessError("--timeout must be a positive finite number")
    if action == "snapshot" and provider == "claude" and (cols is not None or rows is not None):
        raise HarnessError("--cols/--rows apply only to codex")
    if action == "snapshot":
        for key, value, minimum, maximum in (("cols", cols, 20, 500), ("rows", rows, 10, 200)):
            if value is not None and (type(value) is not int or not minimum <= value <= maximum):
                raise HarnessError(f"--{key} must be {minimum} to {maximum}")
    if action in {"attach", "permission"} and (
        not _runtime.sys.stdin.isatty() or not _runtime.sys.stdout.isatty()
    ):
        raise HarnessError(f"{action} requires terminal stdin and stdout")
    with _isolated_operation(reset=True):
        if provider is not None or endpoint is not None:
            # Refuse a cooperating busy target before even read-only vendor setup.
            with _runtime.session_lock(provider or "codex", canonical_id):
                pass
        api = _api()
        budget = api.Budget(timeout)
        binding = api.resolve_cli_target(
            _runtime, canonical_id, provider, endpoint, budget=budget, action=action
        )
        vendor = binding["vendor"]
        if action in {"cancel", "permission"} and vendor not in {"agy", "grok"}:
            raise HarnessError(f"{action} is unavailable for this provider")
        if vendor in {"agy", "grok"}:
            if action == "attach":
                acp_mod = api.core._agy_module() if vendor == "agy" else api.core._grok_module()
                try:
                    acp_mod.attach_session(canonical_id, budget)
                except acp_mod.Unavailable as exc:
                    raise HarnessError(str(exc)) from None
                return {"vendor": vendor, "session_id": canonical_id}
            if action == "permission":
                acp_mod = api.core._agy_module() if vendor == "agy" else api.core._grok_module()
                try:
                    resolved = acp_mod.resolve_permission_tty(canonical_id, budget)
                except acp_mod.Unavailable as exc:
                    raise HarnessError(str(exc)) from None
                return {"vendor": vendor, "session_id": canonical_id, "result": resolved}
            if action == "compact-status" and (turn_id is not None or item_id is not None):
                raise HarnessError(
                    f"{vendor} compact-status requires --boundary-id; turn/item IDs are Codex-only"
                )
            if action == "snapshot":
                raise HarnessError(f"{vendor} terminal snapshot is unavailable")
            operation = {
                "steer": "deliver",
                "log": "trace",
                "context": "context_usage",
                "settings": "settings_read",
                "compact-status": "compact_status",
            }.get(action, action)
            request: dict[str, Any] = {
                "protocol": "harness.v1",
                "operation": operation,
                "target": {"vendor": vendor, "session_id": canonical_id},
            }
            if action == "steer":
                request.update(prompt=prompt, correlation=uuid.uuid4().hex)
            if action == "log":
                request["limit"] = min(500, log_lines)
                request["max_bytes"] = 262144
            if action == "settings":
                for key, value in (
                    ("model", model),
                    ("effort", effort),
                    ("execution_mode", execution_mode),
                ):
                    if value is not None:
                        request[key], request["operation"] = value, "settings_update"
            if action == "rename":
                request["name"] = name
            if action == "compact-status":
                request["compaction"] = {"boundary_id": boundary_id}
            if action == "steer":
                maximum = (
                    api.GROK_DELIVERY_TIMEOUT if vendor == "grok" else api.AGY_DELIVERY_TIMEOUT
                )
                if timeout_seconds is None:
                    # Discovery already consumed part of the original operation budget.
                    budget.deadline += maximum - timeout
            else:
                maximum = 120 if action == "compact" else 25
            request["timeout_seconds"] = _remaining_timeout(budget, maximum)
            outcome = api.handle_request(request, _runtime)
            if action == "log":
                if outcome["status"] != "ok" or "reason" in outcome["data"].get("native", {}):
                    raise HarnessError(
                        outcome["data"].get("native", {}).get("reason", outcome["reason"])
                    )
                rendered_lines = []
                for row in outcome["data"]["records"]:
                    content = row.get("content", "")
                    if not isinstance(content, str):
                        content = json.dumps(content, ensure_ascii=False)
                    rendered_lines.extend((f"[{row['type']}] {content}").splitlines())
                return {
                    "vendor": vendor,
                    "session_id": canonical_id,
                    "text": "\n".join(rendered_lines[-log_lines:]),
                    "partial": bool(outcome["partial"]),
                    "truncated": bool(outcome["truncated"]),
                }
            return {"vendor": vendor, "session_id": canonical_id, "result": outcome}
        if action == "snapshot" and vendor == "claude" and (cols is not None or rows is not None):
            raise HarnessError("--cols/--rows apply only to codex")
        if action == "compact-status":
            if vendor == "claude" and (turn_id is not None or item_id is not None):
                raise HarnessError("--turn-id/--item-id apply only to codex")
            if vendor == "codex" and boundary_id is not None:
                raise HarnessError("--boundary-id applies only to claude")
        _runtime._operation.binding = binding
        _runtime._operation.setup_budget = budget
        _runtime._operation.action = action
        if action == "attach":
            _runtime.interactive_attach(binding, api, budget)
            return {"vendor": vendor, "session_id": canonical_id}
        if action == "log":
            if binding["path"] is None:
                raise HarnessError("saved-trace-required")
            text = _runtime.transcript_tail(
                Path(binding["path"]),
                log_lines,
                _runtime.claude_trace_record if vendor == "claude" else None,
                expected_identity=binding.get("storage_identity"),
            )
            return {
                "vendor": vendor,
                "session_id": canonical_id,
                "text": text,
                "partial": False,
                "truncated": False,
            }
        if action == "snapshot":
            request = {
                "protocol": "harness.v1",
                "operation": "snapshot",
                "target": {"vendor": vendor, "session_id": canonical_id},
                "timeout_seconds": _remaining_timeout(budget),
            }
            if vendor == "codex":
                request["target"]["endpoint"] = binding["endpoint"]
                request.update(allow_attach=True, rows=rows or 40, cols=cols or 132)
            outcome = api.handle_request(request, _runtime)
            if outcome["status"] != "ok":
                raise HarnessError(outcome["reason"])
            return {
                "vendor": vendor,
                "session_id": canonical_id,
                "text": outcome["data"]["text"],
                "partial": bool(outcome["partial"]),
                "truncated": bool(outcome["truncated"]),
            }
        if action in {"steer", "rename", "stop"}:
            functions = {
                "claude": {
                    "steer": _runtime.claude_steer,
                    "rename": _runtime.claude_rename,
                    "stop": _runtime.claude_stop,
                },
                "codex": {
                    "steer": _runtime.codex_steer,
                    "rename": _runtime.codex_rename,
                    "stop": _runtime.codex_stop,
                },
            }
            values: list[Any] = [canonical_id]
            if action == "steer":
                if vendor == "claude":
                    _runtime.check_prompt(prompt)
                values.append(prompt)
            elif action == "rename":
                values.append(name)
            functions[vendor][action](
                *values, **({"endpoint": binding["endpoint"]} if vendor == "codex" else {})
            )
            return {"vendor": vendor, "session_id": canonical_id}
        operation = {
            "context": "context_usage",
            "settings": "settings_read",
            "compact": "compact",
            "compact-status": "compact_status",
        }[action]
        request = {
            "protocol": "harness.v1",
            "operation": operation,
            "target": {"vendor": vendor, "session_id": canonical_id},
        }
        if vendor == "codex":
            request["target"]["endpoint"] = binding["endpoint"]
        else:
            request["allow_interactive"] = True
        if action == "settings":
            for key, value in (("model", model), ("effort", effort)):
                if value is not None:
                    request[key], request["operation"] = value, "settings_update"
        if action == "compact-status":
            request["compaction"] = (
                {"turn_id": turn_id, "item_id": item_id}
                if vendor == "codex"
                else {"boundary_id": boundary_id}
            )
        request["timeout_seconds"] = _remaining_timeout(budget)
        outcome = api.handle_request(request, _runtime)
        return {"vendor": vendor, "session_id": canonical_id, "result": outcome}
