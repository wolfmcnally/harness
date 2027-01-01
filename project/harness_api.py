"""Bounded, generic local-session JSON API. No application routing policy lives here."""

from __future__ import annotations

import hashlib
import importlib.metadata
import importlib.util
import json
import math
from pathlib import Path
import re
import sys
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


core = _load_sibling("harness_core", "harness_core.py")
worker = _load_sibling("harness_worker", "harness_worker.py")
storage = _load_sibling("harness_storage", "harness_storage.py")
providers = _load_sibling("harness_providers", "harness_providers.py")
controls = _load_sibling("harness_controls", "harness_controls.py")
maintenance = _load_sibling("harness_maintenance", "harness_maintenance.py")

# Public core surface and CLI helpers exposed on harness_api.
PROTOCOL = core.PROTOCOL
AGY_DELIVERY_TIMEOUT = 370
GROK_DELIVERY_TIMEOUT = 370
OPERATIONS = core.OPERATIONS
CONTROL_OPERATIONS = core.CONTROL_OPERATIONS
MAINTENANCE_OPERATIONS = core.MAINTENANCE_OPERATIONS
WORKER_OPERATIONS = core.WORKER_OPERATIONS
PROVIDER_OPERATIONS = core.PROVIDER_OPERATIONS
RELEASE_SOURCES = core.RELEASE_SOURCES
MAX_INPUT = core.MAX_INPUT
MAX_PROMPT_BYTES = core.MAX_PROMPT_BYTES
MAX_SCAN = core.MAX_SCAN
MAX_LINE = core.MAX_LINE
CODEX_MAX_LINE = core.CODEX_MAX_LINE

Unavailable = core.Unavailable
Budget = core.Budget
response = core.response
resolve_worker_name = worker.resolve_worker_name
trust_managed_directory = worker.trust_managed_directory
new_worker_creation = worker.new_worker_creation
resolve_cli_target = storage.resolve_cli_target
recheck_cli_target = storage.recheck_cli_target
_zstd_executable = storage._zstd_executable
_claude_cli_attach_job = providers._claude_cli_attach_job
_codex_cli_attach_ready = providers._codex_cli_attach_ready
_codex_cli_steer = providers._codex_cli_steer
_claude_cli_steer = providers._claude_cli_steer
_codex_cli_rename = providers._codex_cli_rename
_claude_cli_rename = providers._claude_cli_rename
_codex_cli_new = providers._codex_cli_new


def _check_abs_dir(value, reason):
    if (
        not isinstance(value, str)
        or not value
        or len(value) > 4096
        or "\0" in value
        or not Path(value).is_absolute()
    ):
        raise ValueError(reason)


def validate(request, h):
    if not isinstance(request, dict) or request.get("protocol") != core.PROTOCOL:
        raise ValueError("protocol")
    op = request.get("operation")
    if not isinstance(op, str) or op not in core.OPERATIONS:
        raise ValueError("operation")
    if set(request) - core.OPERATION_FIELDS[op]:
        raise ValueError("request-fields")
    if "execution_mode" in request and (
        not isinstance(request.get("target"), dict)
        or request["target"].get("vendor") != "agy"
        or op not in {"create", "settings_update"}
        or request["execution_mode"] != "auto"
    ):
        raise ValueError("execution-mode")
    if op == "create":
        if request.get("max_bytes", 32768) < 32768:
            raise ValueError("creation-response-budget")
        for key in ("cwd", "managed_directory"):
            _check_abs_dir(request.get(key), "creation-directory")
        if request["cwd"] != request["managed_directory"]:
            raise ValueError("creation-directory-mismatch")
        for key in ("model", "effort", "correlation"):
            if not h.check_setting(request.get(key)):
                raise ValueError("creation-selection")
        for key in ("name", "project"):
            if key in request:
                h.check_name(request[key])
        if "prompt" in request and (
            not isinstance(request["prompt"], str)
            or not request["prompt"]
            or len(request["prompt"].encode()) > core.MAX_PROMPT_BYTES
        ):
            raise ValueError("prompt")
    elif op in core.WORKER_OPERATIONS:
        if request.get("max_bytes", 32768) < 32768:
            raise ValueError("worker-fields-or-budget")
        for key in ("cwd",) if op == "worker_name" else ("cwd", "managed_directory"):
            _check_abs_dir(request.get(key), "worker-directory")
        if op == "worker_name":
            for key in ("name", "project"):
                if key in request:
                    h.check_name(request[key])
            if "constraint" in request and request["constraint"] != "bus-handle":
                raise ValueError("worker-constraint")
        elif type(request.get("dry_run")) is not bool or request.get("target") not in (
            {"vendor": "claude"},
            {"vendor": "agy"},
            {"vendor": "grok"},
        ):
            raise ValueError("worker-trust-fields")
        elif not request["dry_run"] and (
            not isinstance(request.get("correlation"), str)
            or not request["correlation"].strip()
            or not isinstance(request.get("expected_plan_sha256"), str)
            or not re.fullmatch("[0-9a-f]{64}", request["expected_plan_sha256"])
        ):
            raise ValueError("worker-trust-plan")
    if op in {"inventory", "activity"} and request.get("max_bytes", 32768) < 8192:
        raise ValueError("evidence-fields-or-budget")
    target = request.get("target")
    if op in core.PROVIDER_OPERATIONS and op not in {"update", "create"} and target is None:
        target = {}
    if not isinstance(target, dict):
        raise ValueError("target")
    if set(target) - {"vendor", "session_id", "endpoint"}:
        raise ValueError("target-fields")
    if op in core.PROVIDER_OPERATIONS | {"sessions"} and set(target) - {"vendor"}:
        raise ValueError("target-fields")
    if (
        op in core.PROVIDER_OPERATIONS
        and target
        and target.get("vendor") not in {"claude", "codex", "agy", "grok"}
    ):
        raise ValueError("vendor")
    if (
        target.get("vendor") in {"agy", "grok"}
        or (op == "activity" and target.get("vendor") == "claude")
    ) and "endpoint" in target:
        raise ValueError("target-fields")
    if op in {"update", "create"} and target.get("vendor") not in {
        "claude",
        "codex",
        "agy",
        "grok",
    }:
        raise ValueError("vendor")
    if op in core.WORKER_OPERATIONS and target.get("vendor") not in {
        "claude",
        "codex",
        "agy",
        "grok",
    }:
        raise ValueError("vendor")
    if op == "daemon_ensure":
        if target.get("vendor") != "codex" or set(target) != {"vendor", "endpoint"}:
            raise ValueError("target")
        proxy = core._real_proxy_module()
        try:
            proxy.validate_endpoint(target.get("endpoint"))
        except proxy.ProxyUnavailable:
            raise ValueError("endpoint") from None
    elif op not in core.PROVIDER_OPERATIONS:
        if target.get("vendor") not in {"claude", "codex", "agy", "grok"}:
            raise ValueError("vendor")
        if op != "sessions":
            raw = target.get("session_id")
            if not isinstance(raw, str) or h.sid(raw) != raw:
                raise ValueError("session-id")
        if target.get("vendor") == "codex" and op != "sessions":
            proxy = core._real_proxy_module()
            try:
                proxy.validate_endpoint(target.get("endpoint"))
            except proxy.ProxyUnavailable:
                raise ValueError("endpoint") from None
    correlation = request.get("correlation")
    if correlation is not None and (not isinstance(correlation, str) or len(correlation) > 200):
        raise ValueError("correlation")
    default_seconds, maximum_seconds = 10, 25
    if op == "deliver" and target.get("vendor") in {"agy", "grok"}:
        default_seconds = maximum_seconds = (
            GROK_DELIVERY_TIMEOUT if target.get("vendor") == "grok" else AGY_DELIVERY_TIMEOUT
        )
    elif op == "update":
        default_seconds, maximum_seconds = 600, 1800
    elif op == "compact":
        default_seconds, maximum_seconds = 25, 120
    elif op == "daemon_ensure":
        default_seconds = 25
    seconds = request.get("timeout_seconds", default_seconds)
    if (
        isinstance(seconds, bool)
        or not isinstance(seconds, (int, float))
        or not math.isfinite(seconds)
        or not 0.1 <= seconds <= maximum_seconds
    ):
        raise ValueError("timeout")
    for name, low, high, default in (("max_bytes", 1024, 262144, 32768), ("limit", 1, 500, 100)):
        value = request.get(name, default)
        if type(value) is not int or not low <= value <= high:
            raise ValueError(name)
    if op == "update":
        maintenance._validate_update(request)
    elif "dry_run" in request and op != "worker_trust":
        raise ValueError("update-fields")
    elif op in core.MAINTENANCE_OPERATIONS:
        maintenance._validate_maintenance(request, h)
    elif {"components", "scope"} & set(request):
        raise ValueError("maintenance-fields")
    if "allow_attach" in request and (
        op != "snapshot" or type(request["allow_attach"]) is not bool
    ):
        raise ValueError("allow-attach")
    if op not in {"rename", "create"} and (
        op in core.CONTROL_OPERATIONS
        or {"allow_interactive", "model", "effort", "execution_mode", "compaction"} & set(request)
    ):
        controls._validate_controls(request, h)
    if op == "rename":
        providers._validate_rename(request, h)
    elif "name" in request and op not in {"worker_name", "create"}:
        raise ValueError("name")
    if op == "snapshot":
        for name, low, high, default in (("rows", 10, 200, 40), ("cols", 20, 500, 132)):
            value = request.get(name, default)
            if type(value) is not int or not low <= value <= high:
                raise ValueError(name)
    if op in {"deliver", "reconcile"}:
        prompt = request.get("prompt")
        if (
            not isinstance(prompt, str)
            or not prompt
            or len(prompt.encode("utf-8")) > core.MAX_PROMPT_BYTES
        ):
            raise ValueError("prompt")
        if op == "deliver" and target.get("vendor") == "claude":
            try:
                h.check_prompt(prompt)  # literal PTY framing constraints only
            except h.HarnessError as exc:
                raise ValueError("prompt-terminal-framing") from exc
        if op == "deliver" and request.get("max_bytes", 32768) < 8192:
            raise ValueError("custody-response-budget")
    if op != "sessions" and {"cursor", "since", "until"} & set(request):
        raise ValueError("sessions-fields")
    if op == "sessions":
        if request.get("sort", "updated_at") not in storage.SESSION_SORT_KEYS:
            raise ValueError("sort")
        for key in ("query", "state"):
            if key in request and (not isinstance(request[key], str) or len(request[key]) > 200):
                raise ValueError(key)
        if "descending" in request and type(request["descending"]) is not bool:
            raise ValueError("descending")
        for key in ("since", "until"):
            if key in request:
                storage._micros(request[key])
        if "cursor" in request:
            storage._decode_session_cursor(request)
    envelope = core.response(request)
    envelope.update(target=request.get("target"), correlation=correlation)
    if len(
        json.dumps(envelope, ensure_ascii=False, separators=(",", ":")).encode()
    ) + 256 > request.get("max_bytes", 32768):
        raise ValueError("envelope-limit")
    return target, core.Budget(float(seconds))


# Lifecycle rows whose attempt can change native session state. Setup is mechanical
# only; an attempted attach can itself revive a concurrently stopped session.
LIFECYCLE_SIDE_EFFECTS = ("wake", "revive", "resume", "unarchive", "daemon_start", "attach")


# The only outcomes that positively verify an attempted effect. An attach is verified
# only when the same live process was re-observed after it; anything else may have revived.
LIFECYCLE_VERIFIED = {name: "confirmed" for name in LIFECYCLE_SIDE_EFFECTS} | {
    "attach": "identity_verified"
}


def _lifecycle_uncertain(data):
    """True when any attempted native lifecycle effect is not positively verified."""
    rows = data.get("lifecycle") if isinstance(data, dict) else None
    if not isinstance(rows, dict):
        return False
    return any(
        isinstance(rows.get(name), dict)
        and rows[name].get("attempted")
        and rows[name].get("outcome") != LIFECYCLE_VERIFIED[name]
        for name in LIFECYCLE_SIDE_EFFECTS
    )


def _bound(result, cap, cursor_for=None):
    """Fit a response with linear item sizing; confirmation always retains a receipt.

    cursor_for(last_kept_row_or_None) re-anchors a session page's next_cursor when
    rows are dropped for size, so a dropped row is never skipped by the next page.
    """
    permissions = result["data"].get("permissions")
    if isinstance(permissions, dict):
        if permissions.get("omitted_count"):
            result["partial"] = result["truncated"] = True
        while core._encoded(result) > cap and permissions.get("requests"):
            permissions["requests"].pop()
            permissions["omitted_count"] += 1
            result["partial"] = result["truncated"] = True
        if core._encoded(result) > cap:
            # Retain queue truth even when identity/cwd metadata cannot fit.
            result["data"] = {"permissions": permissions}
            result["partial"] = result["truncated"] = True
        if core._encoded(result) > cap:
            result.update(
                status="unavailable", reason="response-limit", target=None, correlation=None
            )
            result["data"] = {
                "permissions": {
                    **{
                        key: permissions[key]
                        for key in (
                            "schema",
                            "state",
                            "session_id",
                            "generation",
                            "observed_count",
                            "omitted_count",
                        )
                        if key in permissions
                    },
                    "requests": [],
                    "resolution": "unavailable",
                }
            }
    creation = result["data"].get("creation")
    if isinstance(creation, dict) and core._encoded(result) > cap:
        settings = creation.get("native_settings")
        if isinstance(settings, dict):
            for snapshot in (settings, settings.get("creation")):
                if isinstance(snapshot, dict) and "config_options" in snapshot:
                    snapshot.pop("config_options")
                    snapshot["details_omitted"] = True
            result["partial"] = result["truncated"] = True
    data, result["data"] = result["data"], {}
    if len(result["evidence"]) > 10:
        positive = [item for item in result["evidence"] if item["kind"] == "user-input"]
        selected = result["evidence"][-10:]
        if (
            result["dispatch"] == "confirmed"
            and positive
            and not any(item["kind"] == "user-input" for item in selected)
        ):
            selected[0] = positive[-1]
        result["evidence"] = selected
        result["truncated"] = True
    if core._encoded(result) > cap and result["evidence"]:
        user = [e for e in result["evidence"] if e["kind"] == "user-input"]
        item = (user or result["evidence"])[-1]
        result["evidence"] = [
            {
                key: item[key]
                for key in (
                    "kind",
                    "session_id",
                    "native_item_id",
                    "fingerprint",
                    "submitted_content_sha256",
                    "native_text_sha256",
                    "payload_transform",
                    "source",
                )
                if key in item
            }
        ]
        result["truncated"] = True
    if core._encoded(result) > cap:
        # Validation reserves room for one compact positive receipt.
        result.update(
            reason="response-limit", target=None, correlation=None, evidence=[], truncated=True
        )
        if result["dispatch"] != "not_started":
            result["dispatch"], result["status"] = "possible", "uncertain"
        return
    list_key = next(
        (name for name in ("records", "sessions") if isinstance(data.get(name), list)), None
    )
    if list_key:
        rows = data[list_key]
        data[list_key] = []
        result["data"] = data
        remaining = cap - core._encoded(result)
        selected = []
        sequence = reversed(rows) if list_key == "records" else iter(rows)
        for row in sequence:
            size = core._encoded(row) + bool(selected)
            if size > remaining:
                result["truncated"] = True
                break
            selected.append(row)
            remaining -= size
        data[list_key] = list(reversed(selected)) if list_key == "records" else selected
        if len(selected) < len(rows):
            result["truncated"] = True
            if list_key == "sessions" and cursor_for is not None:
                data["complete"], data["total_matched"] = False, None
                while True:
                    data["next_cursor"] = cursor_for(selected[-1] if selected else None)
                    if core._encoded(result) <= cap or not selected:
                        break
                    selected.pop()
    elif core._encoded(data) - 2 <= cap - core._encoded(result):
        result["data"] = data
    elif data:
        result["truncated"] = True
        # Lifecycle side effects must survive truncation: a refusal after a wake,
        # resume or unarchive is never reported as an untouched not_started.
        rows = data.get("lifecycle") if isinstance(data.get("lifecycle"), dict) else {}
        attempted = {
            name: {"attempted": row.get("attempted"), "outcome": row.get("outcome")}
            for name, row in rows.items()
            if name in LIFECYCLE_SIDE_EFFECTS and isinstance(row, dict) and "attempted" in row
        }
        if attempted or "revived" in data:
            result["data"] = {"revived": data.get("revived"), "lifecycle": attempted}
            if core._encoded(result) > cap:
                result["data"] = {}
            if any(row["attempted"] for row in attempted.values()) and not result["data"]:
                result.update(status="uncertain", reason="response-limit")
    if core._encoded(result) > cap:
        # An empty page may still carry an incoming cursor larger than this
        # reply budget. Do not return an oversized or falsely complete page.
        result.update(
            data={},
            partial=True,
            truncated=True,
            reason="response-limit",
            status="unavailable" if result["dispatch"] == "not_started" else "uncertain",
        )


def _capabilities_data(h):
    dependencies = {}
    for name in ("pexpect", "pyte", "ptyprocess", "wcwidth", "coolname"):
        try:
            dependencies[name] = importlib.metadata.version(name)
        except importlib.metadata.PackageNotFoundError:
            dependencies[name] = None
    base = Path(__file__).resolve()
    artifacts = {}
    for source in (
        base.with_name("harness"),
        base.with_name("harness_library.py"),
        base.with_name("harness_runtime.py"),
        base,
        *(
            base.with_name(name)
            for name in (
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
                "harness_grok.py",
                "harness_grok_acp.py",
                "harness_grok_store.py",
                "requirements.txt",
            )
        ),
    ):
        artifacts[source.name] = hashlib.sha256(source.read_bytes()).hexdigest()
    return {
        "protocol": core.PROTOCOL,
        "operations": sorted(core.OPERATIONS),
        "provider_operations": {
            "claude": sorted(core.OPERATIONS - {"cancel", "stop", "create", "daemon_ensure"}),
            "codex": sorted(core.OPERATIONS - {"cancel", "stop", "create", "worker_trust"}),
            "agy": [
                "activity",
                "cancel",
                "capabilities",
                "compact",
                "compact_status",
                "create",
                "context_usage",
                "deliver",
                "inventory",
                "observe",
                "reconcile",
                "sessions",
                "settings_read",
                "settings_update",
                "stop",
                "trace",
                "update",
                "worker_name",
                "worker_trust",
                "quiescence",
                "release_check",
                "maintenance_plan",
            ],
            "grok": [
                "activity",
                "cancel",
                "capabilities",
                "compact",
                "compact_status",
                "create",
                "context_usage",
                "deliver",
                "inventory",
                "observe",
                "reconcile",
                "rename",
                "sessions",
                "settings_read",
                "settings_update",
                "stop",
                "trace",
                "update",
                "worker_name",
                "worker_trust",
                "quiescence",
                "release_check",
                "maintenance_plan",
            ],
        },
        "delivery_idempotent": False,
        "max_request_bytes": core.MAX_INPUT,
        "max_prompt_bytes": core.MAX_PROMPT_BYTES,
        "minimum_claude_delivery_response_bytes": 8192,
        "minimum_delivery_response_bytes": 8192,
        "delivery_shape": {"admission": "none"},
        "prompt_shape": "nonempty-literal-utf8; Claude PTY framing controls excluded",
        "mechanical_completion": "data.mechanical.operation_completed; independent of native receipt",
        "input_profiles": {
            "agy": {
                "transport": "owned-native-ACP",
                "text": "literal-utf8",
                "max_prompt_bytes": core.MAX_PROMPT_BYTES,
                "delivery_timeout_seconds": {
                    "maximum": AGY_DELIVERY_TIMEOUT,
                    "default": AGY_DELIVERY_TIMEOUT,
                },
                "nonempty": True,
                "native_receipt": "qualified-whole-native-item-after-verified-append-boundary",
                "automatic_replay": False,
                "native_permissions": "never-granted",
                "creation_execution_mode": {
                    "default": "auto",
                    "values": ["auto"],
                    "native_readback_required": True,
                    "fallback": False,
                },
                "pending_permissions": {
                    "operations": ["observe", "activity"],
                    "schema": "harness.agy-permissions.v1",
                    "binding": "session-and-connection-generation",
                    "resolution": "unavailable-or-external-operator-channel",
                },
            },
            "grok": {
                "transport": "owned-native-ACP",
                "text": "literal-utf8",
                "max_prompt_bytes": core.MAX_PROMPT_BYTES,
                "delivery_timeout_seconds": {
                    "maximum": GROK_DELIVERY_TIMEOUT,
                    "default": GROK_DELIVERY_TIMEOUT,
                },
                "nonempty": True,
                "native_receipt": "qualified-whole-native-item-after-verified-append-boundary",
                "automatic_replay": False,
                "native_permissions": "never-granted",
                "pending_permissions": {
                    "operations": ["observe", "activity"],
                    "schema": "harness.grok-permissions.v1",
                    "binding": "session-and-connection-generation",
                    "resolution": "unavailable-or-external-operator-channel",
                },
            },
            "codex": {
                "transport": "native-rpc",
                "text": "literal-utf8",
                "max_prompt_bytes": core.MAX_PROMPT_BYTES,
                "nonempty": True,
                "tui_fallback": False,
                "active_turn_precondition": True,
                "idle_start_race_possible": True,
            },
            "claude": {
                "transport": "mechanical-pty",
                "text": "literal-utf8",
                "composer_admission": False,
                "native_interpretation": True,
                "excluded_controls": "C0 except CR/LF/TAB; ESC; DEL",
            },
        },
        "receipt_payload_transforms": {
            "claude": ["claude-pasted-content-v1", "claude-pasted-content-v2"],
            "codex": [],
            "agy": ["agy-user-request-v1"],
            "grok": ["grok-user-request-v1"],
        },
        "receipt_hashes": {
            "submitted_content_sha256": "sha256-exact-prompt-utf8",
            "native_text_sha256": "sha256-exact-native-text-utf8",
            "fingerprint": "sha256-sorted-json-native-item-projection",
        },
        "python": sys.version.split()[0],
        "executable": sys.executable,
        "dependencies": dependencies,
        "artifacts_sha256": artifacts,
        "lock_directory": str(h.lock_directory()),
        "worker_creation": {
            "naming": "cwd-project-and-coolname-two-words; project-prefix/name-full-overrides",
            "constraints": ["bus-handle"],
            "provider_display_name_duplicates": True,
            "registration_reservation": "caller-owned-before-effects",
            "trust": "claude-agy-and-grok-exact-cwd-prelaunch-only; caller-managed-directory-attestation",
            "approval": "receiving-host-action-time; plan-digest-is-not-permission",
            "qualification": "source-and-isolated-offline-only; no-installed-host-qualification",
        },
        "interactive_claude_delivery": False,
        "features": {
            "agy": {
                "shared_revival": True,
                "keyset_sessions": True,
                "native_discovery_coverage": "per-call-bounded-native-list-and-managed-records",
                "trust_apply": True,
                "creation_idempotent": True,
            },
            "grok": {
                "shared_revival": True,
                "keyset_sessions": True,
                "native_discovery_coverage": "per-call-bounded-native-list-and-managed-records",
                "trust_apply": True,
                "creation_idempotent": True,
            },
            "claude": {
                "shared_revival": True,
                "interactive_input": False,
            },
            "codex": {
                "shared_revival": True,
                "active_elsewhere_refusal": True,
                "typed_text": True,
                "native_rpc": True,
                "literal_utf8": True,
                "max_prompt_bytes": core.MAX_PROMPT_BYTES,
            },
        },
        "strict_snapshot": {"claude": "native-terminal-log", "codex": False},
        "attach_snapshot": {"codex": "native-terminal-screen"},
        "snapshot_style": "runs [start, end, fg, faint]; raw terminal evidence, never interpreted",
        "session_controls": {
            "agy": {
                "transport": "owned-native-ACP",
                "reads": "last-observed-native-options-and-usage; nonstarting",
                "requires_idle_for_mutation": True,
                "settings": "advertised-model-and-thinking-options; native-readback",
                "uncertain_settings_recovery": "positively-cleaned-same-ID-resume-readback-without-setters",
                "compact": "owned-frontend-clean-revival-and-native-command-advertisement",
                "compact_terminal": "independent-native-input-then-checkpoint",
                "automatic_replay": False,
                "native_permissions": "never-granted",
            },
            "grok": {
                "transport": "owned-native-ACP",
                "reads": "live-session-info-or-last-observed-native-options-and-signals; nonstarting",
                "requires_idle_for_mutation": True,
                "settings": "advertised-model-and-reasoning-effort-options; native-readback",
                "uncertain_settings_recovery": "positively-cleaned-same-ID-resume-readback-without-setters",
                "compact": "owned-frontend-clean-revival-and-native-command-advertisement",
                "compact_terminal": "independent-native-input-then-compaction-checkpoint",
                "automatic_replay": False,
                "native_permissions": "never-granted",
            },
            "codex": {
                "transport": "official-cli-proxy",
                "requires_loaded": True,
                "settings": "experimental-session-defaults",
                "requires_idle_for_mutation": True,
                "context": "last-observed-native-usage",
                "compact": "native-item-and-terminal",
                "automatic_replay": False,
                "daemon_start": False,
            },
            "claude": {
                "reads": "native-transcript-last-response",
                "settings_update": False,
                "compact_transport": "running-background-native-pty",
                "compact_requires_allow_interactive": True,
                "compact_requires_native_idle": True,
                "compact_terminal": "native-transcript-boundary",
                "screen_interpretation": False,
                "owned_original_stream": False,
            },
            "compact_max_timeout_seconds": 120,
            "confirmed_dispatch": "reserved-for-native-user-input-receipts",
        },
        "session_naming": {
            "agy": {
                "name_source": "native-title-observation-or-Harness-creation-name",
                "qualified_states": [],
                "unavailable_reason": "native-title-setter-unadvertised",
                "rename": False,
            },
            "grok": {
                "transport": "owned-native-ACP",
                "name_source": "native-ACP-rename-and-summary-title",
                "qualified_states": ["running-idle", "running-busy", "closed"],
                "no_op": True,
                "rename": True,
            },
            "codex": {
                "transport": "official-cli-proxy",
                "name_source": "native-thread-metadata",
                "qualified_states": [
                    "loaded-busy",
                    "loaded-idle",
                    "saved-unloaded",
                ],
                "qualification": "native-fixtures-2026-11-09",
                "no_op": True,
            },
            "claude": {
                "transport": "mechanical-pty",
                "requires_allow_interactive": True,
                "name_source": "native-agent-roster",
                "qualified_states": [],
                "no_op": True,
            },
            "daemon_start": False,
            "wake": True,
            "automatic_replay": False,
            "timeout_seconds": {"minimum": 0.1, "maximum": 25, "default": 10},
        },
        "codex_endpoint_observation": True,
        "lifecycle_evidence": {
            "inventory": "bounded-local-snapshot-no-cursors",
            "activity": "exact-native-read-only-observation",
            "qualification": "bounded native observations; vendor/state coverage in qualification report",
            "running_versions": "unknown",
            "last_activity_at": "unknown",
            "external_client_race_possible": True,
        },
        "maintenance_evidence": {
            "release_sources": core.RELEASE_SOURCES,
            "network_operations": ["release_check", "maintenance_plan"],
            "release_channel": "published-github-only",
            "native_channel_suitability": "unknown",
            "execution_supported": False,
            "running_versions": "unknown",
            "quiescence": "explicit-targets-sequential-native-activity-no-barrier",
            "cooperative_lock_state": "not-observed",
            "qualification": "source/state-bound qualification required; operation listing is not qualification",
        },
        "provider_updates": {
            "platform": "macos",
            "explicit_provider": True,
            "components": ["cli", "daemon"],
            "independent_components": {
                "claude": ["cli"],
                "codex": ["cli", "daemon"],
                "agy": ["cli"],
                "grok": ["cli"],
            },
            "desktop_updates": "unsupported",
            "dry_run": "metadata-and-help-only-no-updater",
            "qualification": {
                "cli": "native-route; prior-source-installed-target-evidence; current-source-equivalence-only; running-clients-unobserved",
                "daemon": "source-and-offline-only; live-service-and-session-continuity-unqualified",
            },
            "caller_custody_required": True,
            "automatic_replay": False,
            "timeout_seconds": {"minimum": 0.1, "maximum": 1800, "default": 600},
        },
        "deadline_starts": "complete-request",
        "sessions": {
            "sort_keys": list(storage.SESSION_SORT_KEYS),
            "cursor": "keyset-bound-to-parameters",
            "since_until": "updated_at",
            "header_reads": "returned-page-only",
            "cwd_sort": "requires-every-header",
            "partial_on_deadline": True,
        },
        "snapshot_unavailable_reason": "atomic-existing-only-attach-unqualified",
    }


_AGY_GENERIC_OPS = frozenset(
    {
        "capabilities",
        "worker_name",
        "inventory",
        "quiescence",
        "release_check",
        "maintenance_plan",
        "update",
    }
)


def handle_request(request, h):
    result = core.response(request)
    try:
        target, budget = validate(request, h)
    except Exception:
        result.update(status="invalid", reason="invalid-request", target=None, correlation=None)
        return result
    result.update(target=request.get("target"), correlation=request.get("correlation"))
    op = request["operation"]
    previous = getattr(h._operation, "deadline", None)
    h._operation.deadline = budget.deadline
    try:
        if target.get("vendor") == "agy" and op not in _AGY_GENERIC_OPS:
            try:
                core._agy_module().handle(core._agy_api(), h, request, result, budget)
            except core._agy_module().Unavailable as exc:
                raise core.Unavailable(str(exc)) from None
            except h._lock_module().LockUnavailable as exc:
                raise core.Unavailable(exc.reason) from None
        elif target.get("vendor") == "grok" and op not in _AGY_GENERIC_OPS:
            try:
                core._grok_module().handle(core._agy_api(), h, request, result, budget)
            except core._grok_module().Unavailable as exc:
                raise core.Unavailable(str(exc)) from None
            except h._lock_module().LockUnavailable as exc:
                raise core.Unavailable(exc.reason) from None
        elif op in {"cancel", "stop", "create"}:
            raise core.Unavailable("operation-unavailable")
        elif op == "capabilities":
            result["data"] = _capabilities_data(h)
        elif op == "worker_name":
            result["data"] = worker.resolve_worker_name(
                h,
                request["cwd"],
                request.get("project"),
                request.get("name"),
                request.get("constraint"),
            )
        elif op == "worker_trust":
            worker.trust_managed_directory(request, h, budget, result)
        elif op == "observe":
            providers._observe(request, h, budget, result)
        elif op == "inventory":
            maintenance._inventory(request, h, budget, result)
        elif op == "activity":
            maintenance._activity(request, h, budget, result)
        elif op in core.MAINTENANCE_OPERATIONS:
            maintenance._maintenance(request, h, budget, result)
        elif op == "update":
            maintenance._update(request, h, budget, result)
        elif op == "rename":
            providers._rename(request, h, budget, result)
        elif op in core.CONTROL_OPERATIONS:
            controls._controls(h, request, budget, result)
        elif op == "sessions":
            storage._sessions(request, h, budget, result)
        elif op == "trace":
            storage._trace(request, h, budget, result)
        elif op == "snapshot":
            providers._snapshot(request, h, budget, result)
        elif op == "reconcile":
            result["dispatch"], result["status"], result["reason"] = (
                "possible",
                "uncertain",
                "input-evidence-unresolved",
            )
            storage._receipt(result, storage._evidence(request, h, budget, result))
        elif op == "deliver":
            providers._deliver(request, h, budget, result)
        elif op == "daemon_ensure":
            providers._codex_daemon_ensure_op(request, h, budget, result)
    except Exception as exc:
        mechanical = result["data"].get("mechanical")
        if op == "deliver" and isinstance(mechanical, dict) and not mechanical["errors"]:
            mechanical["errors"].append(
                {"stage": "setup_or_transport", "reason": core._mechanical_error(exc)}
            )
        if result["dispatch"] in {"confirmed", "queued"}:
            pass  # native evidence survives every subsequent setup/cleanup failure
        elif result["dispatch"] == "possible":
            result["status"] = "uncertain"
            if result["reason"] == "ok":
                result["reason"] = (
                    "update-outcome-unverified" if op == "update" else "input-evidence-unresolved"
                )
        else:
            result["status"] = "unavailable"
            result["reason"] = core._classify_error(exc, default="native-unavailable")
        if op in {"trace", "sessions", "inventory"} | core.MAINTENANCE_OPERATIONS or (
            op == "snapshot" and result["reason"] == "deadline-exceeded"
        ):
            result["partial"] = True
    finally:
        h._operation.deadline = previous
    # Input dispatch and native lifecycle certainty are separate: a refusal whose
    # attempted wake, resume, unarchive or attach is not verified is never a safe
    # not_started retry candidate, although no input was sent.
    if (
        result["status"] == "unavailable"
        and result["dispatch"] == "not_started"
        and _lifecycle_uncertain(result["data"])
    ):
        result["status"] = "uncertain"
    cursor_for = None
    if op == "sessions":
        cursor_for = lambda row: (
            storage._session_cursor(request, row) if row is not None else request.get("cursor")
        )
    if op == "rename" and core._encoded(result) > request.get("max_bytes", 32768) - 1:
        result.update(
            status="unavailable" if result["dispatch"] == "not_started" else "uncertain",
            reason="response-limit",
            truncated=True,
        )
    if (
        op in core.CONTROL_OPERATIONS
        and core._encoded(result) > request.get("max_bytes", 32768) - 1
    ):
        settings = result["data"].get("settings")
        if isinstance(settings, dict) and "choices" in settings:
            settings.pop("choices")
            settings["choices_truncated"] = True
            result["truncated"] = True
        if core._encoded(result) > request.get("max_bytes", 32768) - 1:
            result.update(status="uncertain", reason="response-limit", truncated=True)
    if op == "inventory" and "sessions" in result["data"]:
        maintenance._bound_inventory(result, request.get("max_bytes", 32768) - 1)
    if op in core.MAINTENANCE_OPERATIONS:
        maintenance._bound_maintenance(result, request.get("max_bytes", 32768) - 1)
    if op == "update":
        maintenance._bound_update(result, request.get("max_bytes", 32768) - 1)
    _bound(result, request.get("max_bytes", 32768) - 1, cursor_for)
    return result


if __name__ == "__main__":
    # Private subprocess boundary, never a caller-selected URL or executable.
    if len(sys.argv) != 4 or sys.argv[1] != "--release-fetch" or sys.argv[2] not in RELEASE_SOURCES:
        sys.exit(2)
    duration = float(sys.argv[3])
    if not math.isfinite(duration) or not 0 < duration <= 25:
        sys.exit(2)
    print(json.dumps(maintenance._release_http(sys.argv[2], duration), separators=(",", ":")))
