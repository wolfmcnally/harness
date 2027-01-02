"""Owned Grok Build ACP transport and exact-workspace preparation.

Native messages are evidence of the emitting connection, not per-input receipts.
No native permission request is approved by this adapter.
"""

from __future__ import annotations

from collections import deque
import hashlib
import importlib.util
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
_acp = _load_sibling("harness_grok_acp", "harness_grok_acp.py")
_store = _load_sibling("harness_grok_store", "harness_grok_store.py")
harness_lock = _store.harness_lock

MAX_JSON = _acp.MAX_JSON
MAX_SETTINGS = _acp.MAX_SETTINGS
MAX_PENDING = _acp.MAX_PENDING
MAX_EVENTS = _acp.MAX_EVENTS
IDLE_SECONDS = _acp.IDLE_SECONDS
SETTINGS = _acp.SETTINGS

Unavailable = _acp.Unavailable
CleanupUnverified = _acp.CleanupUnverified
NativeWriteError = _acp.NativeWriteError
NativeRejected = _acp.NativeRejected

now = _acp.now
encode = _acp.encode
file_sha256 = _acp.file_sha256
digest = _acp.digest
strict_object = _acp.strict_object
socket_path = _acp.socket_path
socket_line = _acp.socket_line
socket_request = _acp.socket_request
settings_selection = _acp.settings_selection
settings_readback = _acp.settings_readback
GrokACP = _acp.GrokACP
FenricBridge = _acp.FenricBridge

directory = _store.directory
Namespace = _store.Namespace
executable = _store.executable
read_private = _store.read_private
write_private = _store.write_private
record_path = _store.record_path
load = _store.load
save = _store.save
native_updates = _store.native_updates
prompt_history_snapshot = _store.prompt_history_snapshot
read_signals = _store.read_signals
read_summary = _store.read_summary
read_latest_inference = _store.read_latest_inference
read_permission_posture = _store.read_permission_posture
input_boundary = _store.input_boundary
input_evidence = _store.input_evidence
compaction_observation = _store.compaction_observation
managed_sessions = _store.managed_sessions


def trust_snapshot(*args, **kwargs):
    return _store.trust_snapshot(*args, **kwargs)


trust = _store.trust

MAX_EXECUTABLE_HISTORY = 16


def runtime_source():
    base = Path(__file__).resolve()
    return digest(
        {
            name: file_sha256(base.with_name(name))
            for name in (
                "harness_grok.py",
                "harness_grok_acp.py",
                "harness_grok_store.py",
                "harness_agy_acp.py",
            )
        }
    )


def _require_pinned_runtime(exe=None):
    target = exe if exe is not None else executable()
    try:
        return _core.require_qualified_runtime_if_pinned("grok", target)
    except _core.Unavailable:
        raise Unavailable("grok-runtime-changed") from None


def _authorize_resume_executable(record, exe):
    recorded = record.get("executable")
    if not isinstance(recorded, dict) or not isinstance(recorded.get("path"), str):
        raise Unavailable("grok-runtime-changed")
    prior_path = recorded["path"]
    if prior_path != exe and not _core._replacement_location_matches(
        "grok", {prior_path}, Path(exe)
    ):
        raise Unavailable("grok-runtime-changed")
    pinned = _require_pinned_runtime(exe)
    if pinned is not None:
        return pinned
    try:
        live = _core.verify_executable_provenance("grok", exe)
    except _core.Unavailable:
        raise Unavailable("grok-runtime-changed") from None
    if (
        prior_path != exe or (recorded.get("sha256") and live["sha256"] != recorded["sha256"])
    ) and isinstance(recorded.get("version"), str):
        live = {**live, "min_version": recorded["version"]}
    return live


def bootstrap(
    ns,
    cwd,
    *,
    session_id=None,
    name=None,
    model=None,
    effort=None,
    seconds=50,
    lifecycle=None,
    delivery_key=None,
):
    if seconds <= 0:
        raise Unavailable("grok-startup-deadline")
    deadline = time.monotonic() + seconds
    exe = executable()
    exe_sha = file_sha256(exe)
    runtime_min_version = None
    predecessor = load(ns, session_id) if session_id is not None else None
    verified_runtime = None
    if predecessor is not None:
        verified_runtime = _authorize_resume_executable(predecessor, exe)
        if verified_runtime["path"] != exe or verified_runtime["sha256"] != exe_sha:
            raise Unavailable("grok-runtime-changed")
        runtime_min_version = verified_runtime.get("min_version")
    else:
        pinned = _require_pinned_runtime(exe)
        if isinstance(pinned, dict) and pinned.get("authentic_replacement"):
            runtime_min_version = pinned.get("min_version")
    root = ns.state_root(create=True)
    intent = root / ("launch-" + uuid.uuid4().hex + ".json")
    token = uuid.uuid4().hex
    reconcile_settings = False
    if predecessor is not None:
        reconcile_settings = bool(predecessor.get("settings_uncertain"))
        selected_settings = predecessor.get("selected_settings", {})
        model = model if model is not None else selected_settings.get("model")
        effort = effort if effort is not None else selected_settings.get("effort")
        if reconcile_settings:
            model = effort = None
    value = {
        "namespace": str(ns.home),
        "cwd": cwd,
        "session_id": session_id,
        "name": name,
        "model": model,
        "effort": effort,
        "nonce": token,
        "state": "not_started",
        "startup_deadline": deadline,
        "reconcile_settings": reconcile_settings,
        "verified_runtime": verified_runtime,
        "expected_executable": {"path": exe, "sha256": exe_sha},
        "runtime_min_version": runtime_min_version,
    }
    if delivery_key is not None:
        value["delivery_key"] = delivery_key
    write_private(intent, value, exclusive=True)
    if session_id is not None:
        if (
            predecessor["cwd"] != cwd
            or predecessor["frontend"] not in {"closed", "failed"}
            or predecessor["cleanup"] != "completed"
        ):
            raise Unavailable("grok-frontend-outcome-uncertain")
        predecessor.update(
            nonce=token,
            launch_intent=str(intent),
            frontend="starting",
            cleanup="pending",
            activity="unknown",
            observed_at=now(),
        )
        save(ns, predecessor)
    if lifecycle is not None:
        lifecycle.update(attempted=True, outcome="uncertain", intent=str(intent))
        if delivery_key is not None:
            lifecycle["generation"] = token
    try:
        process = subprocess.Popen(
            [sys.executable, "-E", "-s", str(Path(__file__).resolve()), "--frontend", str(intent)],
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError:
        value.update(state="failed", reason="grok-frontend-not-started", cleanup="completed")
        write_private(intent, value)
        if session_id is not None:
            predecessor.update(frontend="failed", cleanup="completed")
            save(ns, predecessor)
        raise Unavailable("grok-frontend-not-started") from None
    observed = value
    while time.monotonic() < deadline:
        raw, _ = read_private(intent, atomic_snapshot=True)
        observed = json.loads(raw, object_pairs_hook=strict_object)
        if observed.get("nonce") != token:
            raise Unavailable("grok-startup-identity-mismatch")
        if observed.get("state") == "ready":
            record = load(ns, observed["session_id"])
            if lifecycle is not None:
                lifecycle.update(outcome="confirmed", session_id=record["session_id"])
            return record
        if observed.get("state") == "failed" or process.poll() is not None:
            error = Unavailable(observed.get("reason", "grok-startup-unverified"))
            error.created_session_id = observed.get("session_id")
            error.launch_intent = str(intent)
            raise error
        time.sleep(0.02)
    error = Unavailable("grok-startup-uncertain")
    error.created_session_id = observed.get("session_id")
    error.launch_intent = str(intent)
    raise error


def new(
    api,
    h,
    prompt,
    name,
    model,
    effort,
    cwd,
    *,
    input_correlation=None,
    creation_evidence=None,
):
    ns = Namespace.selected()
    try:
        deadline = getattr(h._operation, "deadline", None)
        record = bootstrap(
            ns,
            cwd,
            name=name,
            model=model,
            effort=effort,
            seconds=deadline - time.monotonic() if deadline is not None else 50,
        )
    except Unavailable as exc:
        raise h.HarnessError(
            str(exc), created_session_id=getattr(exc, "created_session_id", None)
        ) from None
    if creation_evidence is not None:
        creation_evidence.update(record["creation_settings"])
    if prompt is None:
        return record["session_id"]
    try:
        with harness_lock.session_lock("grok", record["session_id"], ns.config):
            answer = socket_request(
                ns,
                record,
                "deliver",
                prompt=prompt,
                correlation=input_correlation or uuid.uuid4().hex,
            )
            if answer.get("status") != "ok":
                error = h.HarnessError(
                    answer.get("reason", "grok-input-unverified"),
                    created_session_id=record["session_id"],
                )
                error.input_state = answer.get("dispatch", "possible")
                raise error
    except Exception as exc:
        if getattr(exc, "input_state", None) is not None:
            raise
        raise h.HarnessError(
            "grok-created-input-unverified", created_session_id=record["session_id"]
        ) from exc
    return record["session_id"]


def create(api, h, request, result):
    """A repeated canonical creation request observes its first durable receipt."""
    ns = Namespace.selected()
    cwd, cwd_identity = api._worker_cwd(request["cwd"])
    if str(cwd) != request["cwd"] or request["managed_directory"] != str(cwd):
        raise Unavailable("creation-directory-mismatch")
    selection = {
        key: request.get(key)
        for key in ("cwd", "managed_directory", "model", "effort", "name", "project")
    }
    selection["submitted_content_sha256"] = (
        hashlib.sha256(request["prompt"].encode()).hexdigest() if "prompt" in request else None
    )
    selection["namespace"] = str(ns.config)
    selection["directory_identity"] = list(cwd_identity)
    request_sha = digest(selection)
    root = api._private_receipts(h)
    key = digest([str(ns.config), request["correlation"]])
    intent_path = root / ("create-" + key + ".json")
    receipt_path = root / ("created-" + key + ".json")
    with harness_lock.namespace_lock("grok-create", ns.config, request["correlation"]):
        repeated = intent_path.exists()
        if repeated:
            raw, _ = read_private(intent_path)
            intent = json.loads(raw, object_pairs_hook=strict_object)
            if intent != {
                "schema": "harness.create-intent.v1",
                "request_sha256": request_sha,
                "receipt": str(receipt_path),
            }:
                raise Unavailable("creation-correlation-mismatch")
            try:
                raw, _ = read_private(receipt_path, MAX_SETTINGS)
            except FileNotFoundError:
                result.update(
                    status="uncertain", dispatch="possible", reason="creation-receipt-incomplete"
                )
                result["data"]["creation"] = {
                    "state": "possible",
                    "session_id": None,
                    "receipt": str(receipt_path),
                    "reconciled": True,
                }
                return
            record = json.loads(raw, object_pairs_hook=strict_object)
            if (
                record.get("schema") != "harness.creation.v1"
                or record.get("vendor") != "grok"
                or record.get("canonical_cwd") != str(cwd)
                or record.get("receipt") != str(receipt_path)
            ):
                raise Unavailable("creation-receipt-invalid")
        else:
            write_private(
                intent_path,
                {
                    "schema": "harness.create-intent.v1",
                    "request_sha256": request_sha,
                    "receipt": str(receipt_path),
                },
                exclusive=True,
            )
            record = api.new_worker_creation(
                h,
                "grok",
                request.get("prompt"),
                request["model"],
                request["effort"],
                cwd=str(cwd),
                name=request.get("name"),
                project=request.get("project"),
                receipt_path=str(receipt_path),
                input_correlation="create-input-" + key,
            )
        state = record.get("creation")
        if state not in {"not_started", "possible", "created"}:
            raise Unavailable("creation-receipt-invalid")
        native_settings = None
        sid = record.get("session_id")
        if sid is not None:
            try:
                current = load(ns, sid)
                native_settings = current.get("observations", {}).get("settings")
                if native_settings is not None:
                    selected = {
                        row["id"]: row.get("currentValue")
                        for row in native_settings["config_options"]
                    }
                    native_settings = {
                        **native_settings,
                        "model": selected.get("model"),
                        "effort": selected.get("reasoning_effort"),
                        "scope": "current-observation",
                        "generation": current["nonce"],
                        "creation": record.get("creation_settings"),
                    }
            except (OSError, ValueError, Unavailable):
                pass
        trust_possible = record.get("trust", {}).get("dispatch") == "possible"
        result.update(
            status=record["status"],
            reason=record["reason"],
            dispatch="possible" if state != "not_started" or trust_possible else "not_started",
        )
        result["data"]["creation"] = {
            "state": state,
            "session_id": sid,
            "name": record["name"],
            "cwd": str(cwd),
            "receipt": str(receipt_path),
            "reconciled": repeated,
            "requested_settings": {"model": request["model"], "effort": request["effort"]},
            "native_settings": native_settings,
            "input": {
                "state": record["input_state"],
                "correlation": record["input_correlation"],
            },
        }


def native_sessions(api, ns, budget):
    """Bounded metadata-only discovery, never session/new/load/resume."""
    directory(ns.home)
    child = None
    rows, seen, cursors = {}, 0, set()
    with ns.settings_lock(shared=True):
        try:
            child = GrokACP(ns, str(ns.config))
            child.setup_deadline = budget.deadline
            child.initialize()
            sessions = child.capabilities.get("sessionCapabilities", {})
            if not isinstance(sessions, dict) or "list" not in sessions:
                raise Unavailable("grok-native-list-unavailable")
            cursor = None
            for _ in range(16):
                params = {"cursor": cursor} if cursor is not None else {}
                page = child.request("session/list", params, budget.left())
                values = page.get("sessions")
                if not isinstance(values, list):
                    raise Unavailable("grok-native-list-invalid")
                seen += len(values)
                if seen > 4096:
                    return list(rows.values()), False, "grok-native-list-limit"
                for value in values:
                    if not isinstance(value, dict):
                        raise Unavailable("grok-native-list-invalid")
                    sid, cwd = value.get("sessionId"), value.get("cwd")
                    if (
                        not isinstance(sid, str)
                        or str(uuid.UUID(sid)) != sid
                        or not isinstance(cwd, str)
                        or len(cwd) > 4096
                        or "\0" in cwd
                        or not Path(cwd).is_absolute()
                    ):
                        raise Unavailable("grok-native-list-invalid")
                    title, updated = value.get("title"), value.get("updatedAt")
                    if title is not None and (not isinstance(title, str) or len(title) > 1024):
                        raise Unavailable("grok-native-list-invalid")
                    if updated is not None:
                        api._micros(updated)
                    row = {
                        "session_id": sid,
                        "cwd": cwd,
                        "name": title,
                        "state": "saved",
                        "created_at": None,
                        "updated_at": updated,
                        "managed": False,
                    }
                    if sid in rows and rows[sid] != row:
                        raise Unavailable("grok-native-list-ambiguous")
                    rows[sid] = row
                cursor = page.get("nextCursor")
                if cursor is None:
                    return list(rows.values()), True, None
                if (
                    not isinstance(cursor, str)
                    or not cursor
                    or len(cursor) > 4096
                    or cursor in cursors
                ):
                    raise Unavailable("grok-native-list-cursor-invalid")
                cursors.add(cursor)
            return list(rows.values()), False, "grok-native-list-page-limit"
        finally:
            if child is not None:
                try:
                    child.close()
                except (
                    OSError,
                    ValueError,
                    Unavailable,
                    TimeoutError,
                    subprocess.SubprocessError,
                ) as exc:
                    raise CleanupUnverified("grok-native-list-cleanup-unverified") from exc


def retain_observations(child, record):
    by_id = {
        attempt["request_id"]: attempt
        for attempt in record["attempts"]
        if attempt.get("generation") == record["nonce"]
    }
    completed = [
        (request_id, pending)
        for request_id, pending in list(child.pending.items())
        if pending["method"] == "session/prompt" and pending["state"] != "possible"
    ]
    for request_id, pending in completed:
        attempt = by_id.get(request_id)
        if attempt is not None:
            terminal = pending["result"]
            attempt.update(
                state=pending["state"],
                terminal={"stopReason": terminal.get("stopReason")}
                if isinstance(terminal, dict)
                else None,
                observed_at=now(),
            )
        del child.pending[request_id]
    record.update(
        events=list(child.events),
        event_count=child.event_count,
        observations={**record.get("observations", {}), **child.observations},
    )
    return bool(completed)


def activity_result(record, answer, result):
    state = answer.get("activity") if answer else "unknown"
    if state not in {"idle", "executing", "awaiting_approval"}:
        state = "unknown"
    result["data"].update(
        exists=True,
        session_id=record["session_id"],
        cwd=record["cwd"],
        name=record["name"],
        identity={"session_id": record["session_id"], "namespace": record["namespace"]},
        activity={
            "state": state,
            "reason": "native-" + state.replace("_", "-") + "-observed"
            if state != "unknown"
            else "grok-frontend-unavailable",
            "observed_at": answer.get("observed_at") if answer else None,
            "source": "owned-ACP-connection" if answer else "frontend-unavailable",
            "last_activity_at": None,
            "last_activity_reason": "native-activity-time-unqualified",
        },
        external_client_race_possible=True,
        running_versions={"cli": None, "daemon": None, "desktop": None},
    )
    result["data"]["permissions"] = answer.get("permissions") if answer else None
    if result["data"]["permissions"] is None:
        result["data"]["permissions"] = {
            "schema": "harness.grok-permissions.v1",
            "state": "unavailable",
            "observed_count": None,
            "omitted_count": None,
            "requests": [],
            "resolution": "unavailable",
            "reason": "grok-frontend-unavailable",
        }
    if state == "unknown":
        result.update(partial=True, reason="grok-activity-unknown")


_SESSION_OPS = {
    "deliver",
    "cancel",
    "stop",
    "observe",
    "activity",
    "trace",
    "reconcile",
    "context_usage",
    "settings_read",
    "settings_update",
    "rename",
    "compact",
    "compact_status",
}


def _handle_sessions(api, ns, request, result, budget):
    skipped = {
        name: 0
        for name in (
            "not_session",
            "duplicate",
            "identity_mismatch",
            "unverified",
            "unreadable",
            "decompressor_unavailable",
            "decompression_failed",
        )
    }
    rows = [
        {
            "session_id": row["session_id"],
            "cwd": row["cwd"],
            "name": row["name"],
            "state": "saved",
            "created_at": row["created_at"],
            "updated_at": row.get("observed_at", row["created_at"]),
            "managed": True,
        }
        for row in managed_sessions(ns, skipped)
    ]
    native_complete, native_reason = False, None
    try:
        native_rows, native_complete, native_reason = native_sessions(api, ns, budget)
        result["cleanup"] = "ok"
        merged = {row["session_id"]: row for row in rows}
        for row in native_rows:
            managed = merged.get(row["session_id"])
            if managed is not None:
                if row["cwd"] != managed["cwd"]:
                    raise Unavailable("grok-native-list-ambiguous")
                row = {
                    **row,
                    "managed": True,
                    "created_at": managed["created_at"],
                    "name": row["name"] if row["name"] is not None else managed["name"],
                }
            merged[row["session_id"]] = row
        rows = list(merged.values())
    except (
        OSError,
        ValueError,
        Unavailable,
        TimeoutError,
        harness_lock.LockUnavailable,
    ) as exc:
        native_complete = False
        if isinstance(exc, CleanupUnverified):
            result["cleanup"] = "failed"
        native_reason = (
            "grok-native-list-busy"
            if isinstance(exc, harness_lock.LockUnavailable) and exc.reason == "session-busy"
            else str(exc)
            if isinstance(exc, (Unavailable, harness_lock.LockUnavailable))
            else "grok-native-list-unavailable"
        )
    query = request.get("query", "").casefold()
    rows = [
        row
        for row in rows
        if (not query or api._session_cheap_match(row, query))
        and (not request.get("state") or row["state"] == request["state"])
        and (
            "since" not in request
            or row["updated_at"] is not None
            and api._micros(row["updated_at"]) >= api._micros(request["since"])
        )
        and (
            "until" not in request
            or row["updated_at"] is not None
            and api._micros(row["updated_at"]) <= api._micros(request["until"])
        )
    ]
    total = len(rows)
    key = request.get("sort", "updated_at")
    descending = request.get("descending", False)
    rows.sort(key=lambda row: api._session_order(row, key), reverse=descending)
    if "cursor" in request:
        after = api._decode_session_cursor(request)
        rows = [
            row
            for row in rows
            if (
                api._session_order(row, key) < after
                if descending
                else api._session_order(row, key) > after
            )
        ]
    page = rows[: request.get("limit", 100)]
    result["data"] = {
        "sessions": page,
        "next_cursor": api._session_cursor(request, page[-1]) if len(rows) > len(page) else None,
        "complete": native_complete and not any(skipped.values()),
        "total_candidates": total,
        "total_matched": total if native_complete and not any(skipped.values()) else None,
        "skipped": skipped,
        "unsupported_fields": [],
        "coverage": "native-session-list-and-Harness-owned-records",
        "native_discovery_complete": native_complete,
        "coverage_gaps": [native_reason] if native_reason else [],
    }
    result["partial"] = not result["data"]["complete"]
    result["truncated"] = len(rows) > request.get("limit", 100)


def _live_session_info_if_running(ns, record, budget):
    if record["frontend"] in {"closed", "failed"} and record["cleanup"] == "completed":
        return None
    try:
        answer = socket_request(ns, record, "session_info", min(budget.left(), 3))
        if answer.get("status") == "ok" and isinstance(answer.get("info"), dict):
            return answer["info"]
    except (OSError, ValueError, Unavailable, TimeoutError):
        pass
    return None


def _handle_observation_op(ns, session_id, record, op, request, result, budget):
    cwd = record["cwd"]
    if op == "compact_status":
        result["data"]["compaction"] = compaction_observation(
            ns, cwd, session_id, request["compaction"]["boundary_id"]
        )
        if result["data"]["compaction"]["terminal"] != "completed":
            result.update(status="uncertain", reason="compaction-terminal-unresolved")
        else:
            result["reason"] = "compaction-terminal-observed"
        return
    observations = record.get("observations", {})
    settings = observations.get("settings", {})
    options = settings.get("config_options", [])
    values = {row["id"]: row.get("currentValue") for row in options}
    if op == "context_usage":
        live_info = _live_session_info_if_running(ns, record, budget)
        usage = observations.get("usage", {})
        used = usage.get("used_tokens")
        total = usage.get("capacity_tokens")
        source = usage.get("source", "native-ACP-usage-unobserved")
        observed_at = usage.get("observed_at")
        model = values.get("model")
        if isinstance(live_info, dict) and isinstance(live_info.get("context"), dict):
            ctx = live_info["context"]
            if type(ctx.get("used")) is int and type(ctx.get("total")) is int:
                used = ctx["used"]
                total = ctx["total"]
                source = "native-ACP-session-info"
                observed_at = now()
            if isinstance(live_info.get("model"), str):
                model = live_info["model"]
        if observed_at is None:
            signals = read_signals(ns, cwd, session_id)
            if isinstance(signals, dict) and type(signals.get("contextTokensUsed")) is int:
                used = signals["contextTokensUsed"]
                total = (
                    signals.get("contextWindowTokens")
                    if type(signals.get("contextWindowTokens")) is int
                    else total
                )
                source = "native-signals-json"
                observed_at = now()
        result["data"]["context"] = {
            "used_tokens": used,
            "capacity_tokens": total,
            "model": model,
            "source": source,
            "observed_at": observed_at,
            "units": "tokens",
            "freshness": "last-observed" if observed_at else "unknown",
        }
        if not observed_at:
            result.update(status="unavailable", reason="grok-native-observation-unavailable")
        return
    inference_model, inference_effort, inference_observed_at = read_latest_inference(
        ns, cwd, session_id
    )
    summary = read_summary(ns, cwd, session_id)
    model_val = values.get("model") or (
        summary.get("current_model_id") if isinstance(summary, dict) else None
    )
    effort_val = values.get("reasoning_effort") or (
        summary.get("reasoning_effort") if isinstance(summary, dict) else None
    )
    observed_at = settings.get("observed_at") or (
        summary.get("updated_at") if isinstance(summary, dict) else None
    )
    permissions = read_permission_posture(ns, cwd)
    result["data"]["settings"] = {
        "model": model_val,
        "effort": effort_val,
        "permission_mode": permissions["permission_mode"],
        "permissions": permissions,
        "config_options": options,
        "inference_model": inference_model,
        "inference_effort": inference_effort,
        "inference_model_observed_at": inference_observed_at,
        "source": settings.get("source")
        or ("native-summary-json" if summary else "native-ACP-settings-unobserved"),
        "observed_at": observed_at,
        "effect_scope": "last_observed_session",
    }
    if not observed_at:
        result.update(status="unavailable", reason="grok-native-observation-unavailable")


def _trim_oldest(api, result, items, cap, *, keep_min=0):
    dropped = 0
    if len(items) > keep_min and api._encoded(result) > cap:
        excess = api._encoded(result) - cap
        saved = 0
        while dropped < len(items) - keep_min and saved < excess:
            saved += len(encode(items[dropped])) + 1
            dropped += 1
        if dropped:
            del items[:dropped]
        while len(items) > keep_min and api._encoded(result) > cap:
            items.pop(0)
            dropped += 1
    return dropped


def _trim_trace_result(api, result, cap):
    records = result["data"]["records"]
    if records and api._encoded(result) > cap:
        result["truncated"] = result["partial"] = True
        if len(records) > 1:
            result["data"]["native"]["prefix_omitted"] = True
            _trim_oldest(api, result, records, cap, keep_min=1)
        if len(records) == 1 and api._encoded(result) > cap:
            original = records[0]
            content = original.get("content", "")
            if not isinstance(content, str):
                content = encode(content).decode()
            projected = {
                key: original[key]
                for key in ("step_index", "created_at", "type")
                if key in original
            }
            projected.update(
                content="", truncated=True, original_record_bytes=len(encode(original))
            )
            records[0] = projected
            result["data"]["native"]["record_content_truncated"] = True
            low, high = 0, len(content)
            while low < high:
                middle = (low + high + 1) // 2
                projected["content"] = content[:middle]
                if api._encoded(result) <= cap:
                    low = middle
                else:
                    high = middle - 1
            projected["content"] = content[:low]
    events = result["data"]["events"]
    if events and api._encoded(result) > cap:
        result["data"]["events_truncated"] = True
        result["truncated"] = True
        _trim_oldest(api, result, events, cap)
    attempts = result["data"]["attempts"]
    if attempts and api._encoded(result) > cap:
        result["truncated"] = True
        result["data"]["attempts_omitted"] += _trim_oldest(api, result, attempts, cap)


def _resume_cleanup(ns, session_id, record, request):
    correlation = request.get("correlation")
    receipt = record.get("launch_intent")
    if not (
        correlation
        and receipt
        and record.get("frontend") == "failed"
        and record.get("cleanup") == "completed"
    ):
        return None
    root = ns.state_root()
    intent_path = Path(receipt)
    if intent_path.parent != root or not re.fullmatch(
        r"launch-[0-9a-f]{32}\.json", intent_path.name
    ):
        return None
    try:
        raw, _ = read_private(intent_path, atomic_snapshot=True)
        intent = json.loads(raw, object_pairs_hook=strict_object)
        if not (
            isinstance(intent, dict)
            and intent.get("failed_before_ready") is True
            and intent.get("state") == "failed"
            and intent.get("cleanup") == "completed"
            and intent.get("namespace") == str(ns.home)
            and intent.get("session_id") == session_id
            and intent.get("cwd") == record["cwd"]
            and intent.get("nonce") == record["nonce"]
            and intent.get("delivery_key") == digest([correlation, request["prompt"]])
        ):
            return None
    except (OSError, ValueError, Unavailable):
        return None
    try:
        (root / ("attempt-" + digest([session_id, correlation]) + ".json")).lstat()
    except FileNotFoundError:
        return {"attempted": True, "outcome": "failed", "generation": record["nonce"]}
    except OSError:
        pass
    return None


def _handle_trace_or_reconcile(api, ns, session_id, record, op, request, result):
    if op == "reconcile":
        resume = _resume_cleanup(ns, session_id, record, request)
        if resume is not None:
            result.update(
                cleanup="ok",
                reason="grok-resume-cleanup-observed",
                data={"lifecycle": {"resume": resume}},
            )
            return
    result["data"] = {
        "events": record["events"],
        "event_count": record["event_count"],
        "events_truncated": record["event_count"] > len(record["events"]),
        "attempts": record["attempts"],
        "attempt_count": record.get("attempt_count", len(record["attempts"])),
        "attempts_omitted": record.get("attempt_count", len(record["attempts"]))
        - len(record["attempts"]),
        "possible_attempts_retained": sum(a["state"] == "possible" for a in record["attempts"]),
        "cleanup": record.get("cleanup"),
        "failure_reason": record.get("failure_reason"),
        "source": "retained-owned-ACP-connection",
        "native_input_confirmed": False,
    }
    uncorrelated = record.get("observations", {}).get("uncorrelated_response")
    if uncorrelated is not None:
        result["data"]["uncorrelated_response"] = uncorrelated
    try:
        try:
            native = native_updates(ns, record["cwd"], session_id, request.get("limit", 100))
        except FileNotFoundError:
            native = prompt_history_snapshot(
                ns, record["cwd"], session_id, request.get("limit", 100)
            )
        result["data"].update(
            native={
                key: value for key, value in native.items() if key not in {"records", "raw_records"}
            },
            records=[{k: v for k, v in row.items() if k != "raw"} for row in native["records"]],
        )
        result["partial"] |= native["prefix_omitted"] or native["incomplete_final_row"]
    except (OSError, ValueError, Unavailable) as exc:
        result["data"]["native"] = {
            "source": "vendor-updates",
            "reason": str(exc)
            if isinstance(exc, Unavailable)
            else "grok-native-updates-unavailable",
            "records": [],
        }
        result["data"]["records"] = []
        result["partial"] = True
    if op == "reconcile":
        result.update(
            status="uncertain", dispatch="possible", reason="grok-native-input-unconfirmed"
        )
        api._receipt(result, input_evidence(ns, record["cwd"], session_id, record, request))
        result["data"]["native_input_confirmed"] = result["dispatch"] == "confirmed"
    _trim_trace_result(api, result, request.get("max_bytes", 32768) - 1)


def _ensure_live_frontend(ns, session_id, record, request, result, budget):
    op = request["operation"]
    try:
        answer = (
            None
            if record["frontend"] in {"closed", "failed"} and record["cleanup"] == "completed"
            else socket_request(ns, record, "status", min(budget.left(), 2))
        )
    except (FileNotFoundError, ConnectionRefusedError):
        answer = None
    except (OSError, ValueError, Unavailable, TimeoutError):
        if op not in {"observe", "activity"}:
            raise
        answer = None
    if answer is not None:
        return record, answer
    if op in {"observe", "activity"}:
        activity_result(record, None, result)
        return record, None
    if op not in {"deliver", "settings_update", "compact", "rename"}:
        if (
            op == "stop"
            and record["frontend"] in {"closed", "failed"}
            and record["cleanup"] == "completed"
        ):
            return record, None
        result["data"] = {"activity": {"state": "unknown", "source": "frontend-unavailable"}}
        raise Unavailable("grok-frontend-unavailable")
    if record["frontend"] not in {"closed", "failed"} or record["cleanup"] != "completed":
        raise Unavailable("grok-frontend-outcome-uncertain")
    lifecycle = result["data"].setdefault("lifecycle", {}).setdefault("resume", {})
    record = bootstrap(
        ns,
        record["cwd"],
        session_id=session_id,
        seconds=budget.left(),
        lifecycle=lifecycle,
        delivery_key=digest([request["correlation"], request["prompt"]])
        if op == "deliver"
        else None,
        **record.get("selected_settings", {}),
    )
    return record, socket_request(ns, record, "status", min(budget.left(), 2))


def _handle_live_command(api, ns, session_id, record, op, request, answer, result, budget):
    if op in {"observe", "activity"}:
        activity_result(record, answer, result)
        return
    fields = {}
    if op == "compact":
        correlation = request.get("correlation") or "compact-" + uuid.uuid4().hex
        fields = {"correlation": correlation}
        result["data"]["compaction"] = {
            "attempted": True,
            "acknowledged": False,
            "terminal": "unknown",
            "boundary_id": digest([session_id, correlation]),
            "source": "native-updates-checkpoint",
        }
        result.update(status="uncertain", dispatch="possible", reason="grok-compaction-unverified")
    elif op == "settings_update":
        if answer.get("activity") != "idle":
            raise Unavailable("grok-session-not-idle")
        fields = {key: request[key] for key in SETTINGS if key in request}
        result.update(dispatch="possible", status="uncertain", reason="grok-settings-unverified")
    elif op == "rename":
        fields = {"name": request["name"]}
        result.update(dispatch="possible", status="uncertain", reason="grok-rename-unverified")
    elif op == "deliver":
        if not request.get("correlation"):
            raise Unavailable("grok-correlation-required")
        fields = {"prompt": request["prompt"], "correlation": request["correlation"]}
        result.update(dispatch="possible", status="uncertain", reason="grok-input-unverified")
    answer = socket_request(ns, record, op, min(budget.left(), 10), **fields)
    result["data"].update({key: value for key, value in answer.items() if key != "nonce"})
    result.update(status=answer["status"], reason=answer["reason"])
    if op in {"settings_update", "rename"}:
        result["dispatch"] = answer.get("dispatch", "possible")
    if op == "compact":
        result["dispatch"] = answer.get("dispatch", "possible")
        boundary_id = result["data"]["compaction"]["boundary_id"]
        result["data"]["compaction"]["attempted"] = result["dispatch"] != "not_started"
        if result["dispatch"] == "possible":
            result["data"]["compaction"] = compaction_observation(
                ns, record["cwd"], session_id, boundary_id
            )
            completed = result["data"]["compaction"]["terminal"] == "completed"
            result.update(
                status="ok" if completed else "uncertain",
                reason="compaction-terminal-observed"
                if completed
                else "compaction-terminal-unresolved",
            )
    if op == "deliver":
        result["dispatch"] = answer.get("dispatch", "possible")
        if result["dispatch"] == "possible":
            if answer["status"] == "ok":
                result["reason"] = "grok-native-input-unconfirmed"
            else:
                result["status"] = "uncertain"
            api._receipt(
                result,
                input_evidence(ns, record["cwd"], session_id, load(ns, session_id), request),
            )
            result["data"]["native_input_confirmed"] = result["dispatch"] == "confirmed"
    if op == "stop":
        deadline = time.monotonic() + min(budget.left(), 10)
        while time.monotonic() < deadline:
            current = load(ns, session_id)
            if current["frontend"] in {"closed", "failed"}:
                result["cleanup"] = "ok" if current["cleanup"] == "completed" else "failed"
                if current["cleanup"] != "completed":
                    raise Unavailable("grok-cleanup-unverified")
                return
            time.sleep(0.02)
        result["cleanup"] = "failed"
        raise Unavailable("grok-cleanup-unverified")


def handle(api, h, request, result, budget):
    op = request["operation"]
    if op == "create":
        create(api, h, request, result)
        return
    if op == "worker_trust":
        trust(api, h, request, result)
        return
    ns = Namespace.selected()
    if op == "sessions":
        _handle_sessions(api, ns, request, result, budget)
        return
    if op not in _SESSION_OPS:
        raise Unavailable("grok-operation-unavailable")
    if op == "deliver" and not request.get("correlation"):
        raise Unavailable("grok-correlation-required")
    session_id = request["target"]["session_id"]
    with harness_lock.session_lock("grok", session_id, ns.config):
        try:
            record = load(ns, session_id)
        except FileNotFoundError:
            if op == "observe":
                result["data"]["exists"] = False
                result.update(status="unavailable", reason="unknown-session")
                return
            raise
        if op in {"compact_status", "context_usage", "settings_read"}:
            _handle_observation_op(ns, session_id, record, op, request, result, budget)
            return
        if op in {"trace", "reconcile"}:
            _handle_trace_or_reconcile(api, ns, session_id, record, op, request, result)
            return
        record, answer = _ensure_live_frontend(ns, session_id, record, request, result, budget)
        if answer is None:
            return
        _handle_live_command(api, ns, session_id, record, op, request, answer, result, budget)


def _frontend_load_predecessor(ns, intent_path, intent, cwd):
    predecessor = load(ns, intent["session_id"])
    if (
        predecessor["cwd"] != cwd
        or predecessor["frontend"] != "starting"
        or predecessor["cleanup"] != "pending"
        or predecessor["nonce"] != intent["nonce"]
        or predecessor.get("launch_intent") != str(intent_path)
    ):
        raise Unavailable("grok-startup-identity-mismatch")
    return predecessor


def _frontend_prepare_record(ns, intent, cwd, resuming, record, child, setup, reconciled_settings):
    sid = setup["session_id"]
    if resuming:
        if load(ns, sid) != record:
            raise Unavailable("grok-startup-identity-mismatch")
        if intent.get("reconcile_settings"):
            record.update(
                selected_settings=reconciled_settings,
                settings_uncertain=False,
                settings_pending_fields=[],
            )
        previous_count = record["event_count"]
        current_events = list(child.events)
        for event in current_events:
            event["sequence"] += previous_count
        child.events = deque([*record["events"], *current_events], maxlen=MAX_EVENTS)
        child.event_count += previous_count
    else:
        if record_path(ns, sid).exists():
            raise Unavailable("grok-session-already-owned")
        info = Path(cwd).stat()
        record = {
            "schema": "harness.grok-session.v1",
            "namespace": str(ns.config),
            "session_id": sid,
            "cwd": cwd,
            "directory_identity": [info.st_dev, info.st_ino],
            "name": intent["name"],
            "events": [],
            "event_count": 0,
            "attempts": [],
            "attempt_count": 0,
            "created_at": now(),
        }
    exe = executable()
    exe_sha = file_sha256(exe)
    verified = intent.get("verified_runtime")
    if verified is not None and (verified["path"] != exe or verified["sha256"] != exe_sha):
        raise Unavailable("grok-runtime-changed")
    new_source = runtime_source()
    if resuming and (
        not isinstance(record.get("executable"), dict)
        or record["executable"].get("sha256") != exe_sha
        or record.get("runtime_source") != new_source
    ):
        history = list(record.get("executable_history", []))
        history.append(
            {
                "executable": record.get("executable"),
                "runtime_source": record.get("runtime_source"),
                "server": record.get("native", {}).get("server"),
                "replaced_at": now(),
            }
        )
        record["executable_history"] = history[-MAX_EXECUTABLE_HISTORY:]
    if verified is not None:
        server = setup.get("server")
        observed_version = server.get("version") if isinstance(server, dict) else None
        exe_record = {
            "path": exe,
            "sha256": exe_sha,
            "version": observed_version,
            "provenance": verified["provenance"],
        }
    else:
        exe_record = {"path": exe, "sha256": exe_sha}
        server = setup.get("server")
        if isinstance(server, dict) and isinstance(server.get("version"), str):
            exe_record["version"] = server["version"]
        observed_prov = _core.observe_executable_provenance("grok", exe)
        if observed_prov.get("verified") and observed_prov.get("sha256") == exe_sha:
            exe_record["provenance"] = observed_prov["provenance"]
    record.update(
        nonce=intent["nonce"],
        frontend="starting",
        cleanup="pending",
        pid=os.getpid(),
        executable=exe_record,
        runtime_source=new_source,
        native={key: value for key, value in setup.items() if key != "config_options"},
        selected_settings=record["selected_settings"]
        if intent.get("reconcile_settings")
        else {key: intent[key] for key in SETTINGS if intent.get(key) is not None},
    )
    record["creation_settings"] = record.get("creation_settings") or {
        **child.observations.get("settings", {}),
        "generation": record["nonce"],
        "scope": "original-creation-before-input",
    }
    return sid, record


def _frontend_bind_listener(ns, sid, intent_path, intent, resuming):
    endpoint = socket_path(ns, sid)
    if len(os.fsencode(endpoint)) >= 104:
        raise Unavailable("grok-socket-path-limit")
    if endpoint.exists():
        info = endpoint.lstat()
        if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid():
            raise Unavailable("grok-unsafe-socket")
        predecessor = load(ns, sid)
        if (
            not resuming
            or predecessor["frontend"] != "starting"
            or predecessor["cleanup"] != "pending"
            or predecessor["nonce"] != intent["nonce"]
            or predecessor.get("launch_intent") != str(intent_path)
        ):
            raise Unavailable("grok-frontend-outcome-uncertain")
        endpoint.unlink()
    listener = socket.socket(socket.AF_UNIX)
    listener.bind(str(endpoint))
    endpoint.chmod(0o600)
    listener.listen(4)
    listener.setblocking(False)
    return listener


def _frontend_settings_update(ns, child, record, command, activity, response, state):
    if activity != "idle":
        raise Unavailable("grok-session-not-idle")
    fields = {key: command[key] for key in SETTINGS if key in command}
    if not fields:
        raise Unavailable("grok-invalid-settings")
    settings_selection(child, fields)
    retained = set(record["selected_settings"]) | set(fields)
    settings_readback(child, retained)
    record["settings_uncertain"] = True
    record["settings_pending_fields"] = sorted(retained)
    save(ns, record)
    response["dispatch"] = "possible"
    for field, wanted in fields.items():
        child.pump(0)
        if child.permissions or child.has_active_prompt():
            raise Unavailable("grok-session-not-idle")
        child.set_option(field, wanted)
        actual = settings_readback(child, retained)
        record["selected_settings"] = actual
        state["settings_applied"] += 1
    actual = settings_readback(child, fields)
    if actual != fields:
        raise Unavailable("grok-session-setting-unverified")
    record["selected_settings"].update(fields)
    record["settings_uncertain"] = False
    record["settings_pending_fields"] = []
    retain_observations(child, record)
    save(ns, record)
    response["settings"] = record["observations"]["settings"]


def _frontend_deliver_or_compact(ns, sid, child, record, op, command, activity, response, state):
    if op == "compact":
        if activity != "idle":
            raise Unavailable("grok-session-not-idle")
        if "compact" not in child.observations.get("commands", {}).get("names", []):
            raise Unavailable("grok-compact-unadvertised")
    prompt = "/compact" if op == "compact" else command["prompt"]
    correlation = command["correlation"]
    if (
        not isinstance(prompt, str)
        or not 0 < len(prompt.encode()) <= 65536
        or not isinstance(correlation, str)
        or not 0 < len(correlation) <= 200
    ):
        raise Unavailable("grok-invalid-input")
    attempt_path = ns.state_root() / ("attempt-" + digest([sid, correlation]) + ".json")
    if attempt_path.exists():
        raise Unavailable("grok-attempt-exists")
    if len(child.pending) >= MAX_PENDING:
        raise Unavailable("grok-pending-limit")
    params = {"sessionId": sid, "prompt": [{"type": "text", "text": prompt}]}
    child.frame(
        {
            "jsonrpc": "2.0",
            "id": child.next_id + 1,
            "method": "session/prompt",
            "params": params,
        }
    )
    signals = read_signals(ns, record["cwd"], sid) if op == "compact" else None
    before_compactions = (
        signals.get("compactionCount")
        if isinstance(signals, dict) and type(signals.get("compactionCount")) is int
        else None
    )
    row = {
        "kind": op,
        "correlation": correlation,
        "prompt_sha256": hashlib.sha256(prompt.encode()).hexdigest(),
        "native_boundary": input_boundary(ns, record["cwd"], sid),
        "before_compaction_count": before_compactions,
        "state": "possible",
        "request_id": child.next_id + 1,
        "observed_at": now(),
        "generation": record["nonce"],
    }
    write_private(attempt_path, {"session_id": sid, **row}, exclusive=True)
    record["attempt_count"] = record.get("attempt_count", len(record["attempts"])) + 1
    record["attempts"].append(row)
    record["attempts"] = record["attempts"][-32:]
    save(ns, record)
    state["row"] = row
    state["attempt_path"] = attempt_path
    response["dispatch"] = "possible"
    state["send_entered"] = True
    child.send("session/prompt", params)
    response.update(dispatch="possible", native_input_confirmed=False, correlation=correlation)


def _frontend_dispatch_command(ns, sid, child, record, connection, fenric=None):
    deadline = time.monotonic() + 2
    response = {
        "nonce": record["nonce"],
        "status": "unavailable",
        "reason": "grok-invalid-frontend-request",
        "dispatch": "not_started",
    }
    state = {"row": None, "attempt_path": None, "send_entered": False, "settings_applied": 0}
    op = None
    stopping = False
    reset_idle = False
    try:
        command = socket_line(connection, deadline)
        child.pump(0)
        if fenric is not None:
            fenric.sync(child, record["nonce"], Path(record["cwd"]).name)
        retain_observations(child, record)
        active = child.has_active_prompt()
        activity = (
            "awaiting_approval"
            if (child.permissions or child.elicitations)
            else "executing"
            if active
            else "idle"
        )
        op = command.get("operation")
        allowed = {"nonce", "operation"} | (
            {"prompt", "correlation"}
            if op == "deliver"
            else {"correlation"}
            if op == "compact"
            else {"name"}
            if op == "rename"
            else {"request_id", "request_sha256", "option_id"}
            if op == "resolve_permission"
            else set(command) & SETTINGS.keys()
            if op == "settings_update"
            else set()
        )
        if (
            set(command) != allowed
            or command.get("nonce") != record["nonce"]
            or op
            not in {
                "status",
                "session_info",
                "deliver",
                "cancel",
                "stop",
                "rename",
                "settings_update",
                "compact",
                "resolve_permission",
            }
        ):
            raise Unavailable("grok-invalid-frontend-request")
        response.update(status="ok", reason="ok", activity=activity, observed_at=now())
        if op in {"deliver", "settings_update", "compact"} and record.get("settings_uncertain"):
            raise Unavailable("grok-settings-outcome-uncertain")
        if op == "status":
            response["permissions"] = child.permission_observation(record["nonce"], fenric=fenric)
            while len(encode(response)) > 65536 and response["permissions"]["requests"]:
                response["permissions"]["requests"].pop()
                response["permissions"]["omitted_count"] += 1
        elif op == "session_info":
            response["info"] = child.session_info()
            retain_observations(child, record)
            save(ns, record)
        elif op == "rename":
            target_name = command["name"]
            if not isinstance(target_name, str) or not 0 < len(target_name) <= 200:
                raise Unavailable("grok-invalid-name")
            same_identity = child.session_id == record["session_id"]
            if record.get("name") == target_name:
                response["rename"] = {
                    "requested": target_name,
                    "requested_name": target_name,
                    "observed_name": target_name,
                    "observed_match": True,
                    "no_op": True,
                    "attempted": False,
                    "acknowledged": False,
                    "association_preserved": same_identity,
                    "source": "native-ACP-rename",
                }
                response["dispatch"] = "not_started"
            else:
                response["dispatch"] = "possible"
                child.rename_session(target_name, record["cwd"])
                record["name"] = target_name
                retain_observations(child, record)
                save(ns, record)
                response["rename"] = {
                    "requested": target_name,
                    "requested_name": target_name,
                    "observed_name": target_name,
                    "observed_match": True,
                    "no_op": False,
                    "attempted": True,
                    "acknowledged": True,
                    "association_preserved": child.session_id == record["session_id"],
                    "source": "native-ACP-rename",
                }
        elif op == "resolve_permission":
            chosen = child.resolve_permission(
                command["request_id"], command["request_sha256"], command["option_id"]
            )
            if fenric is not None:
                fenric.invalidate(command["request_id"], reason="host-resolved")
            response["resolved"] = True
            response["option"] = chosen
            response["dispatch"] = "possible"
        elif op == "settings_update":
            _frontend_settings_update(ns, child, record, command, activity, response, state)
        elif op in {"deliver", "compact"}:
            _frontend_deliver_or_compact(
                ns, sid, child, record, op, command, activity, response, state
            )
        elif op == "cancel":
            if fenric is not None:
                fenric.close_all("cancelled")
            child.cancel()
        elif op == "stop":
            if fenric is not None:
                fenric.close_all("cancelled")
            stopping = True
        reset_idle = op not in {"status", "session_info"}
    except (OSError, ValueError, Unavailable, TimeoutError) as exc:
        if (
            op == "settings_update"
            and isinstance(exc, NativeWriteError)
            and not exc.possible
            and not state["settings_applied"]
        ):
            record["settings_uncertain"] = False
            record["settings_pending_fields"] = []
            save(ns, record)
            response["dispatch"] = "not_started"
        if isinstance(exc, NativeRejected) and op == "settings_update":
            record["settings_uncertain"] = False
            record["settings_pending_fields"] = []
            save(ns, record)
            if not state["settings_applied"]:
                response["dispatch"] = "not_started"
        if state["row"] is not None and (
            (isinstance(exc, NativeWriteError) and not exc.possible) or not state["send_entered"]
        ):
            state["row"].update(state="not_started", reason=str(exc))
            write_private(state["attempt_path"], {"session_id": sid, **state["row"]})
            save(ns, record)
            response["dispatch"] = "not_started"
        response.update(
            status="uncertain" if response["dispatch"] == "possible" else "unavailable",
            reason=str(exc) if isinstance(exc, Unavailable) else "grok-frontend-request-unverified",
        )
    try:
        connection.settimeout(max(0.001, deadline - time.monotonic()))
        connection.sendall(encode(response) + b"\n")
    except OSError:
        pass
    if child.receive_failure:
        raise Unavailable(child.receive_failure)
    if child.poisoned:
        raise Unavailable("grok-native-write-poisoned")
    return stopping, reset_idle


def _frontend_record_failure(
    ns, intent_path, intent, child, record, resuming, native_spawn_possible, exc
):
    cleanup = (
        "unverified"
        if native_spawn_possible
        else "completed"
        if record is not None and resuming
        else "not_needed"
    )
    if child and child.session_id:
        intent["session_id"] = child.session_id
    if child:
        if not child.close_started:
            try:
                child.close()
            except (
                OSError,
                ValueError,
                Unavailable,
                TimeoutError,
                subprocess.SubprocessError,
            ):
                pass
        cleanup = "completed" if child.closed else "unverified"
        if record:
            retain_observations(child, record)
    reason = (
        str(exc)
        if isinstance(exc, (Unavailable, TimeoutError))
        else exc.reason
        if isinstance(exc, harness_lock.LockUnavailable)
        else "grok-frontend-failed"
    )
    if record and (not resuming or load(ns, record["session_id"])["nonce"] == intent["nonce"]):
        record.update(
            frontend="failed",
            cleanup=cleanup,
            activity="unknown",
            observed_at=now(),
            failure_reason=reason,
        )
        save(ns, record)
    if "delivery_key" in intent:
        intent["failed_before_ready"] = intent["state"] == "not_started"
    intent.update(state="failed", reason=reason, cleanup=cleanup)
    write_private(intent_path, intent)


def _cwd_trusted(ns, cwd):
    raw, _ = _store.read_native_file(ns.trust_file, MAX_SETTINGS)
    doc = _store.tomllib.loads(raw.decode("utf-8"))
    entry = doc.get("folders", {}).get(cwd, {}) if isinstance(doc, dict) else {}
    return isinstance(entry, dict) and entry.get("trusted") is True


def frontend(intent_path):
    """Internal finite worker; the caller supplies only its own private intent."""
    intent_path = Path(intent_path)
    directory(intent_path.parent, private=True)
    raw, _ = read_private(intent_path)
    intent = json.loads(raw, object_pairs_hook=strict_object)
    ns = Namespace(Path(intent["namespace"]))
    if intent_path.parent != ns.state_root():
        raise Unavailable("grok-intent-namespace-mismatch")
    cwd = intent["cwd"]
    resuming = intent["session_id"] is not None
    child = listener = loop_selector = record = None
    fenric = None
    native_spawn_possible = False
    try:
        if resuming:
            record = _frontend_load_predecessor(ns, intent_path, intent, cwd)
        if time.monotonic() >= intent["startup_deadline"]:
            raise Unavailable("grok-startup-deadline")
        reconciled_settings = None
        with ns.settings_lock(shared=True):
            if not _cwd_trusted(ns, cwd):
                raise Unavailable("grok-trust-before-launch-unverified")
            if time.monotonic() >= intent["startup_deadline"]:
                raise Unavailable("grok-startup-deadline")
            expected = intent.get("expected_executable")
            exe_now = executable()
            exe_now_sha = file_sha256(exe_now)
            if (
                not isinstance(expected, dict)
                or exe_now != expected.get("path")
                or exe_now_sha != expected.get("sha256")
            ):
                raise Unavailable("grok-runtime-changed")
            native_spawn_possible = True
            child = GrokACP(ns, cwd, verified_executable=(exe_now, exe_now_sha))
            setup = child.setup(
                cwd,
                session_id=intent["session_id"],
                model=intent["model"],
                effort=intent["effort"],
                deadline=intent["startup_deadline"],
                verified_runtime=intent.get("verified_runtime"),
                min_version=intent.get("runtime_min_version"),
            )
            if not resuming and intent.get("name"):
                try:
                    child.rename_session(intent["name"], cwd)
                except (Unavailable, TimeoutError):
                    pass
            if intent.get("reconcile_settings"):
                fields = set(record.get("selected_settings", {})) | set(
                    record.get("settings_pending_fields", [])
                )
                reconciled_settings = settings_readback(child, fields)
            intent["session_id"] = setup["session_id"]
            write_private(intent_path, intent)
            if time.monotonic() >= intent["startup_deadline"]:
                raise Unavailable("grok-startup-deadline")
            if not _cwd_trusted(ns, cwd):
                raise Unavailable("grok-trust-after-launch-unverified")
        sid, record = _frontend_prepare_record(
            ns, intent, cwd, resuming, record, child, setup, reconciled_settings
        )
        listener = _frontend_bind_listener(ns, sid, intent_path, intent, resuming)
        loop_selector = selectors.DefaultSelector()
        loop_selector.register(listener, selectors.EVENT_READ, "listener")
        loop_selector.register(child.process.stdout, selectors.EVENT_READ, "stdout")
        loop_selector.register(child.process.stderr, selectors.EVENT_READ, "stderr")
        record["frontend"] = "running"
        save(ns, record)
        intent.update(state="ready", session_id=sid)
        write_private(intent_path, intent)
        idle_since = time.monotonic()
        last_saved = last_state = None
        stopping = False
        fenric = FenricBridge(vendor="grok")
        registered_fenric = set()
        project_name = Path(cwd).name
        while not stopping:
            if child.process.poll() is not None:
                raise Unavailable("grok-native-exited")
            child.pump(0)
            fenric_changed = fenric.sync(child, record["nonce"], project_name)
            current_fenric = set(fenric.sockets())
            for stale in registered_fenric - current_fenric:
                try:
                    loop_selector.unregister(stale)
                except (KeyError, ValueError):
                    pass
            for fresh in current_fenric - registered_fenric:
                try:
                    loop_selector.register(fresh, selectors.EVENT_READ, "fenric")
                except (KeyError, ValueError):
                    pass
            registered_fenric = current_fenric
            for pipe in (child.process.stdout, child.process.stderr):
                if pipe is not None:
                    try:
                        child.selector.get_key(pipe)
                    except KeyError:
                        try:
                            loop_selector.unregister(pipe)
                        except (KeyError, ValueError):
                            pass
            completed = retain_observations(child, record)
            active = child.has_active_prompt()
            activity = (
                "awaiting_approval"
                if (child.permissions or child.elicitations)
                else "executing"
                if active
                else "idle"
            )
            state_key = (
                activity,
                child.event_count,
                record.get("attempt_count", 0),
                len(child.permissions),
                len(child.elicitations),
                len(child.pending),
            )
            if last_saved is None or completed or fenric_changed or state_key != last_state:
                record.update(
                    events=list(child.events),
                    event_count=child.event_count,
                    activity=activity,
                    observed_at=now(),
                )
                projection = encode(
                    {key: value for key, value in record.items() if key != "observed_at"}
                )
                if projection != last_saved:
                    save(ns, record)
                    last_saved = projection
                last_state = state_key
            if active or child.permissions or child.elicitations:
                idle_since = time.monotonic()
                wait = 0.25
            else:
                remaining_idle = IDLE_SECONDS - (time.monotonic() - idle_since)
                if remaining_idle <= 0:
                    break
                wait = min(0.25, remaining_idle)
            events = loop_selector.select(wait)
            if not any(selected.data == "listener" for selected, _ in events):
                continue
            try:
                connection, _ = listener.accept()
            except BlockingIOError:
                continue
            connection.setblocking(True)
            with connection:
                stopping, reset_idle = _frontend_dispatch_command(
                    ns, sid, child, record, connection, fenric=fenric
                )
                if reset_idle:
                    idle_since = time.monotonic()
        fenric.close_all("cancelled")
        child.close()
        retain_observations(child, record)
        child = None
        record.update(frontend="closed", cleanup="completed", activity="unknown", observed_at=now())
        save(ns, record)
    except BaseException as exc:
        if fenric is not None:
            fenric.close_all("cancelled")
        _frontend_record_failure(
            ns, intent_path, intent, child, record, resuming, native_spawn_possible, exc
        )
        child = None
        raise
    finally:
        if fenric is not None:
            fenric.close_all("cancelled")
        if loop_selector:
            loop_selector.close()
        if listener:
            listener.close()
        if child:
            child.close()


def attach_session(session_id, budget):
    """Idle/closed-only interactive takeover via `grok --resume <UUID>`."""
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise Unavailable("attach-requires-tty")
    ns = Namespace.selected()
    with harness_lock.session_lock("grok", session_id, ns.config):
        try:
            record = load(ns, session_id)
        except FileNotFoundError:
            raise Unavailable("unknown-session") from None
        try:
            answer = (
                None
                if record["frontend"] in {"closed", "failed"} and record["cleanup"] == "completed"
                else socket_request(ns, record, "status", min(budget.left(), 2))
            )
        except (FileNotFoundError, ConnectionRefusedError):
            answer = None
        if answer is not None:
            if answer.get("activity") != "idle":
                raise Unavailable("grok-session-active-cannot-attach")
            socket_request(ns, record, "stop", min(budget.left(), 5))
            deadline = time.monotonic() + min(budget.left(), 10)
            while time.monotonic() < deadline:
                record = load(ns, session_id)
                if record["frontend"] in {"closed", "failed"}:
                    break
                time.sleep(0.02)
        if record["frontend"] not in {"closed", "failed"} or record["cleanup"] != "completed":
            raise Unavailable("grok-cleanup-unverified")
        exe = executable()
        _require_pinned_runtime(exe)
        cwd = record["cwd"]
        env = ns.env()
    budget.left()
    previous_signals = {}
    try:
        for name in ("SIGPIPE", "SIGXFZ", "SIGXFSZ"):
            sig = getattr(signal, name, None)
            if sig is not None:
                previous_signals[sig] = signal.signal(sig, signal.SIG_DFL)
        os.chdir(cwd)
        os.execvpe(exe, [exe, "--resume", session_id], env)
    finally:
        for sig, previous in previous_signals.items():
            signal.signal(sig, previous)


def resolve_permission_tty(session_id, budget):
    """CLI-only local-TTY one-shot permission resolver (graceful fallback when Fenric is absent)."""
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise Unavailable("permission-requires-tty")
    ns = Namespace.selected()
    with harness_lock.session_lock("grok", session_id, ns.config):
        try:
            record = load(ns, session_id)
        except FileNotFoundError:
            raise Unavailable("unknown-session") from None
        try:
            status = socket_request(ns, record, "status", min(budget.left(), 2))
        except (FileNotFoundError, ConnectionRefusedError):
            raise Unavailable("grok-frontend-unavailable") from None
        perms = status.get("permissions") or {}
        requests = perms.get("requests") or []
        if not requests:
            raise Unavailable("grok-no-pending-permissions")
        target = requests[0]
        if not target.get("action_complete") or not isinstance(target.get("callback"), dict):
            raise Unavailable("grok-permission-action-incomplete")
        one_shot = [
            opt
            for opt in target["callback"].get("options", [])
            if opt.get("kind") in {"allow_once", "reject_once"}
        ]
        if not one_shot:
            raise Unavailable("grok-permission-no-oneshot-options")
        print(f"\nSession: {session_id} ({record['cwd']})", file=sys.stderr)
        print(f"Request: {target['request_id']} ({target['request_sha256'][:12]})", file=sys.stderr)
        print(
            "Action:", json.dumps(target["action"], indent=2, ensure_ascii=False), file=sys.stderr
        )
        if target.get("tool_meta") is not None:
            print(
                "Tool metadata:",
                json.dumps(target["tool_meta"], ensure_ascii=False),
                file=sys.stderr,
            )
        for idx, opt in enumerate(one_shot, 1):
            print(f"  [{idx}] {opt['name']} ({opt['kind']})", file=sys.stderr)
        print("  [0] Abort without answering", file=sys.stderr)
        try:
            with open("/dev/tty", "r", encoding="utf-8") as tty:
                sys.stderr.write("Select option number: ")
                sys.stderr.flush()
                raw = tty.readline().strip()
        except OSError:
            raw = input("Select option number: ").strip()
        if not raw.isdigit():
            raise Unavailable("grok-permission-aborted")
        choice_idx = int(raw)
        if choice_idx == 0:
            raise Unavailable("grok-permission-aborted")
        if not 1 <= choice_idx <= len(one_shot):
            raise Unavailable("grok-permission-invalid-choice")
        chosen = one_shot[choice_idx - 1]
        answer = socket_request(
            ns,
            record,
            "resolve_permission",
            min(budget.left(), 5),
            request_id=target["request_id"],
            request_sha256=target["request_sha256"],
            option_id=chosen["optionId"],
        )
        if answer.get("status") != "ok":
            raise Unavailable(answer.get("reason", "grok-permission-resolve-failed"))
        return {
            "status": "ok",
            "session_id": session_id,
            "request_id": target["request_id"],
            "option_id": chosen["optionId"],
            "kind": chosen["kind"],
        }


if __name__ == "__main__":
    if len(sys.argv) != 3 or sys.argv[1] != "--frontend":
        raise SystemExit("internal frontend requires one private launch intent")
    frontend(sys.argv[2])
