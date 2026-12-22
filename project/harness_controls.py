"""Session controls: context usage, settings read/update, and compaction for Codex and Claude."""

from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import sys
import time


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
_storage = _load_sibling("harness_storage", "harness_storage.py")
_providers = _load_sibling("harness_providers", "harness_providers.py")


def _validate_controls(request, h):
    op = request["operation"]
    vendor = request["target"]["vendor"]
    if op in _core.CONTROL_OPERATIONS and set(request) - _core.OPERATION_FIELDS[op]:
        raise ValueError("control-fields")
    if "allow_interactive" in request and (
        op not in _core.CONTROL_OPERATIONS
        or vendor != "claude"
        or type(request["allow_interactive"]) is not bool
    ):
        raise ValueError("allow-interactive")
    for key in ("model", "effort"):
        if key in request:
            if op != "settings_update" or not h.check_setting(request[key]):
                raise ValueError(key)
    if op == "settings_update" and not {"model", "effort", "execution_mode"} & request.keys():
        raise ValueError("empty-settings")
    if op in _core.CONTROL_OPERATIONS and request.get("max_bytes", 32768) < 8192:
        raise ValueError("control-response-budget")
    if "compaction" in request:
        receipt = request["compaction"]
        keys = {"turn_id", "item_id"} if vendor == "codex" else {"boundary_id"}
        if (
            op != "compact_status"
            or not isinstance(receipt, dict)
            or set(receipt) != keys
            or any(
                not isinstance(v, str)
                or not v
                or len(v) > 200
                or any(ord(c) < 33 or ord(c) == 127 for c in v)
                for v in receipt.values()
            )
        ):
            raise ValueError("compaction")
    elif op == "compact_status":
        raise ValueError("compaction")


def _control_integer(value):
    return value if type(value) is int and value >= 0 else None


def _control_settings(thread):
    return {
        "model": thread.get("model") if isinstance(thread.get("model"), str) else None,
        "effort": thread.get("reasoningEffort")
        if isinstance(thread.get("reasoningEffort"), str)
        else None,
    }


def _control_codex_settings(connection, request, result, thread):
    data = result["data"]["settings"] = {
        "before": _control_settings(thread),
        "observed": _control_settings(thread),
        "requested": {k: request[k] for k in ("model", "effort") if k in request},
        "acknowledged": False,
        "effect_scope": "session_defaults",
        "source": "native-thread-metadata",
        "inference_observed": False,
        "idle_race_possible": True,
    }
    data["choices"] = _providers._control_catalog(connection)
    if request["operation"] == "settings_read":
        result["reason"] = "session-settings-observed"
        return
    resolved = dict(data["requested"])
    if "model" in resolved:
        resolved["model"] = _providers._resolve_codex_model(resolved["model"], data["choices"])
    data["resolved"] = resolved
    desired = {**data["before"], **data["resolved"]}
    matches = [x for x in data["choices"] if x["model"] == desired["model"]]
    if len(matches) != 1:
        raise _core.Unavailable("unsupported-model")
    effective = desired["effort"]
    if effective is None:
        effective = matches[0]["default_effort"]
    if effective == "ultra" or effective not in matches[0]["efforts"]:
        raise _core.Unavailable("unsupported-effort")
    sid = request["target"]["session_id"]
    current = _storage._codex_read_thread(connection, sid)
    if _control_settings(current) != data["before"]:
        raise _core.Unavailable("native-settings-raced")
    if current["status"].get("type") != "idle":
        raise _core.Unavailable("native-session-not-idle")
    protected_keys = ("cwd", "approvalPolicy", "approvalsReviewer", "sandbox")
    protected = {k: current[k] for k in protected_keys if k in current}
    changed = {k: v for k, v in data["resolved"].items() if v != data["before"][k]}
    if not changed:
        data.update(applied=True, no_op=True)
        result["reason"] = "session-settings-unchanged"
        return

    def dispatched():
        result["dispatch"] = "possible"

    connection.update_settings(sid, changed, before_send=dispatched)
    data["acknowledged"] = True
    after = _storage._codex_read_thread(connection, sid)
    data["observed"] = _control_settings(after)
    compared = {
        k: after[k] == protected[k] if k in protected and k in after else None
        for k in protected_keys
    }
    data["protected_settings_comparisons"] = compared
    data["protected_settings_match"] = (
        False
        if False in compared.values()
        else True
        if all(v is True for v in compared.values())
        else None
    )
    if any(data["observed"][k] != v for k, v in data["resolved"].items()):
        raise _core.Unavailable("native-settings-readback-mismatch")
    if any(
        data["observed"][k] != v for k, v in data["before"].items() if k not in data["requested"]
    ):
        raise _core.Unavailable("native-settings-raced")
    if data["protected_settings_match"] is False:
        raise _core.Unavailable("native-settings-raced")
    data["applied"] = True
    result["reason"] = "session-settings-observed"


def _control_codex_context(h, connection, request, budget, result, thread):
    data = result["data"]["context"] = {
        "used_tokens": None,
        "capacity_tokens": None,
        "model": _control_settings(thread)["model"],
        "turn_id": None,
        "source": "native-rollout-token-count",
        "observed_at": None,
        "units": "tokens",
        "estimation": "native-context-estimate",
        "freshness": "unknown",
        "cumulative_usage": None,
    }
    try:
        identity = _storage._snapshot_storage_identity(request, h, budget, result)
    except _core.Unavailable as exc:
        if str(exc) != "snapshot-active-storage-required":
            raise
        result["reason"] = "context-usage-unknown"
        return
    path, dev, ino = identity
    initial = path.stat()
    latest, context_model, turn_id = None, None, None
    for record in _storage._lines(
        path, budget, result, tail=True, identity=(dev, ino), line_limit=_core.CODEX_MAX_LINE
    ):
        payload = record.get("payload")
        if not isinstance(payload, dict):
            continue
        if record.get("type") == "turn_context":
            context_model = payload.get("model")
            turn_id = payload.get("turn_id")
        if record.get("type") == "event_msg" and payload.get("type") == "token_count":
            info = payload.get("info")
            if isinstance(info, dict):
                latest = (info, record.get("timestamp"), context_model, turn_id)
    after = path.stat()
    if (after.st_dev, after.st_ino) != (dev, ino) or after.st_size < initial.st_size:
        raise _core.Unavailable("storage-identity-changed")
    if latest is None:
        result["reason"] = "context-usage-unknown"
        return
    info, timestamp, model, native_turn = latest
    recent, total = info.get("last_token_usage"), info.get("total_token_usage")
    if not isinstance(recent, dict):
        raise _core.Unavailable("native-context-schema")
    data.update(
        used_tokens=_control_integer(recent.get("total_tokens")),
        capacity_tokens=_control_integer(info.get("model_context_window")),
        observed_at=timestamp if isinstance(timestamp, str) else None,
        model=model if isinstance(model, str) else None,
        turn_id=native_turn if isinstance(native_turn, str) else None,
        freshness="last-observed",
        cumulative_usage={
            k: _control_integer(total.get(k))
            for k in (
                "input_tokens",
                "cached_input_tokens",
                "cache_write_input_tokens",
                "output_tokens",
                "reasoning_output_tokens",
                "total_tokens",
            )
        }
        if isinstance(total, dict)
        else None,
    )
    current = _storage._codex_read_thread(connection, request["target"]["session_id"])
    data["current_model"] = _control_settings(current)["model"]
    data["model_matches_current"] = model is not None and model == data["current_model"]
    if not data["model_matches_current"]:
        data["freshness"] = "model-unverified" if model is None else "model-changed"
    result["reason"] = "context-usage-observed"


def _control_turns(connection, sid, wanted=None, *, view="full"):
    def page(params):
        response = connection.request("thread/turns/list", params)
        rows = response.get("data")
        if (
            not isinstance(rows, list)
            or len(rows) > 1
            or any(
                not isinstance(row, dict)
                or not _core._string(row.get("id"), 200)
                or not isinstance(row.get("items"), list)
                for row in rows
            )
        ):
            raise _core.Unavailable("native-schema")
        return response, rows

    cursor, seen = None, set()
    for _ in range(50 if wanted is not None else 1):
        params = {
            "threadId": sid,
            "limit": 1,
            "sortDirection": "desc",
            "itemsView": "summary" if wanted is not None else view,
        }
        if cursor is not None:
            params["cursor"] = cursor
        response, rows = page(params)
        for row in rows:
            if wanted is None or row["id"] == wanted:
                if wanted is not None and view == "full":
                    _, full = page({**params, "itemsView": "full"})
                    if len(full) != 1 or full[0]["id"] != wanted:
                        raise _core.Unavailable("native-state-raced")
                    row = full[0]
                yield row
        if wanted is None or any(x["id"] == wanted for x in rows):
            return
        cursor = response.get("nextCursor")
        if cursor is None:
            return
        if not _core._string(cursor, 4096) or cursor in seen:
            raise _core.Unavailable("native-turns-incomplete")
        seen.add(cursor)
    raise _core.Unavailable("native-turns-incomplete")


def _control_codex_status(connection, request, result):
    sid = request["target"]["session_id"]
    receipt = request["compaction"]
    data = result["data"]["compaction"] = {
        **receipt,
        "terminal": "unknown",
        "source": "native-turn-history",
    }
    before = _storage._codex_read_thread(connection, sid)
    rows = list(_control_turns(connection, sid, receipt["turn_id"]))
    after = _storage._codex_read_thread(connection, sid)
    if before["status"] != after["status"]:
        result.update(status="uncertain", reason="native-state-raced")
        return
    if not rows:
        result.update(status="uncertain", reason="compaction-not-observed")
        return
    turn = rows[0]
    item = [
        x
        for x in turn["items"]
        if isinstance(x, dict)
        and x.get("id") == receipt["item_id"]
        and x.get("type") == "contextCompaction"
    ]
    data["native_status"] = turn.get("status")
    completed = _control_integer(turn.get("completedAt"))
    if (
        not item
        or completed is None
        or turn.get("status") not in ("completed", "failed", "interrupted")
    ):
        result.update(status="uncertain", reason="compaction-terminal-unresolved")
        return
    # Active metadata plus the early interrupted history shape is contradictory.
    if after["status"].get("type") == "active" and turn.get("status") == "interrupted":
        result.update(status="uncertain", reason="native-state-conflict")
        return
    data.update(terminal=turn["status"], completed_at=completed)
    result["reason"] = "compaction-terminal-observed"


def _control_codex_compact(connection, request, budget, result, thread):
    sid = request["target"]["session_id"]
    baseline = {turn["id"] for turn in _control_turns(connection, sid, view="summary")}
    if _storage._codex_read_thread(connection, sid)["status"].get("type") != "idle":
        raise _core.Unavailable("native-session-not-idle")
    connection.take_events()
    data = result["data"]["compaction"] = {
        "attempted": False,
        "acknowledged": False,
        "terminal": "unknown",
        "turn_id": None,
        "item_id": None,
        "source": "native-turn-history",
        "external_client_race_possible": True,
    }

    def dispatched():
        data["attempted"] = True
        result["dispatch"] = "possible"

    connection.compact(sid, before_send=dispatched)
    data["acknowledged"] = True
    completed_items, terminal_turns = set(), {}
    previous = None
    for _ in range(480):
        budget.left()
        latest = list(_control_turns(connection, sid, view="summary"))
        rows = []
        if latest and latest[0]["id"] not in baseline:
            rows = list(_control_turns(connection, sid, latest[0]["id"]))
        for event in connection.take_events():
            params = event["params"]
            if params.get("threadId") != sid:
                continue
            if event["method"] == "item/completed":
                item = params.get("item", {})
                completed_items.add((params.get("turnId"), item.get("id")))
            if event["method"] == "turn/completed":
                native_turn = params.get("turn", {})
                terminal_turns[native_turn.get("id")] = native_turn.get("status")
        found = []
        for turn in rows:
            if turn["id"] in baseline:
                continue
            for item in turn["items"]:
                if (
                    isinstance(item, dict)
                    and item.get("type") == "contextCompaction"
                    and _core._string(item.get("id"), 200)
                ):
                    found.append((turn, item["id"]))
        if len(found) > 1:
            raise _core.Unavailable("compaction-correlation-ambiguous")
        if found:
            turn, item_id = found[0]
            data.update(turn_id=turn["id"], item_id=item_id, native_status=turn.get("status"))
            event_status = terminal_turns.get(turn["id"])
            if (turn["id"], item_id) in completed_items and event_status in {
                "completed",
                "failed",
                "interrupted",
            }:
                data.update(terminal=event_status, source="native-compaction-events")
                result["reason"] = "compaction-terminal-observed"
                return
            stamp = (turn["id"], item_id, turn.get("status"), turn.get("completedAt"))
            state = _storage._codex_read_thread(connection, sid)["status"].get("type")
            if (
                stamp == previous
                and _control_integer(turn.get("completedAt")) is not None
                and turn.get("status") in {"completed", "failed", "interrupted"}
                and state == "idle"
            ):
                data.update(
                    terminal=turn["status"], completed_at=turn["completedAt"], reconciled=True
                )
                result["reason"] = "compaction-terminal-observed"
                return
            previous = stamp
        time.sleep(min(0.25, budget.left()))
    raise _core.Unavailable("compaction-observation-limit")


def _control_codex(h, request, budget, result, proxy):
    sid = request["target"]["session_id"]
    with proxy.CodexProxy(h, budget, request["target"]["endpoint"]) as connection:
        result["data"]["lifecycle"] = {
            "revive_requested": False,
            "daemon_start_requested": False,
            "identity_changed": False,
            "idle_race_possible": True,
            "unarchive": {"attempted": False, "outcome": "not_requested"},
            "resume": {"attempted": False, "outcome": "not_requested"},
        }
        if request["operation"] == "compact_status":
            # A passive receipt read never revives: it needs the thread already loaded.
            if not _storage._codex_is_loaded(connection, sid, budget, result):
                raise _core.Unavailable("native-session-not-loaded")
        else:
            # The one Codex revival path: unarchive and resume the exact saved thread.
            _providers._codex_bind_existing(connection, request, h, budget, result)
        result["data"]["lifecycle"]["revive_requested"] = result["data"].get("revived", False)
        thread = _storage._codex_read_thread(connection, sid)
        op = request["operation"]
        if op in ("settings_read", "settings_update"):
            _control_codex_settings(connection, request, result, thread)
        elif op == "context_usage":
            _control_codex_context(h, connection, request, budget, result, thread)
        elif op == "compact_status":
            _control_codex_status(connection, request, result)
        else:
            if thread["status"].get("type") != "idle":
                raise _core.Unavailable("native-session-not-idle")
            _control_codex_compact(connection, request, budget, result, thread)


def _control_new_boundaries(h, request, budget, result, boundary):
    if boundary is None:
        raise _core.Unavailable("compaction-append-fence-unavailable")
    path, dev, ino, offset, anchor = boundary
    current, _ = _storage._locate(request, h, budget, result)
    if current != path:
        raise _core.Unavailable("storage-identity-changed")
    with path.open("rb") as stream:
        info = os.fstat(stream.fileno())
        if (info.st_dev, info.st_ino) != (dev, ino) or info.st_size < offset:
            raise _core.Unavailable("storage-identity-changed")
        stream.seek(offset - len(anchor))
        if stream.read(len(anchor)) != anchor:
            raise _core.Unavailable("storage-identity-changed")
    found = []
    for record in _storage._lines(path, budget, result, start_offset=offset, identity=(dev, ino)):
        if record.get("sessionId") not in (None, request["target"]["session_id"]):
            raise _core.Unavailable("native-identity-mismatch")
        if (
            record.get("type") == "system"
            and record.get("subtype") == "compact_boundary"
            and record.get("sessionId") == request["target"]["session_id"]
            and record.get("compactMetadata", {}).get("trigger") == "manual"
        ):
            found.append(record)
    final = path.stat()
    if (final.st_dev, final.st_ino) != (dev, ino) or final.st_size < offset:
        raise _core.Unavailable("storage-identity-changed")
    return found


def _control_claude_latest(h, request, budget, result):
    """Latest durable same-session main-thread response record; never screen text."""
    sid = request["target"]["session_id"]
    path, _ = _storage._locate(request, h, budget, result)
    if path is None:
        return None, False
    if path.suffix == ".zst":
        # A compressed transcript can only be prefix-scanned; its newest record is unknown.
        result["partial"] = True
        return None, False
    initial = path.stat()
    latest, compacted_after = None, False
    # A tail window that starts mid-file is the intended read of the newest records, so
    # its flags stay local; the window bounds every record, so none is dropped as overlong.
    window = {"partial": False, "truncated": False}
    records = _storage._lines(
        path,
        budget,
        window,
        tail=True,
        identity=(initial.st_dev, initial.st_ino),
        line_limit=_core.MAX_SCAN,
    )
    for record in records:
        if record.get("sessionId") != sid or record.get("isSidechain") is True:
            continue
        message = record.get("message")
        if (
            record.get("type") == "assistant"
            and isinstance(message, dict)
            and isinstance(message.get("usage"), dict)
            and isinstance(message.get("model"), str)
            and message["model"] != "<synthetic>"
        ):
            latest, compacted_after = record, False
        elif (
            latest is not None
            and record.get("type") == "system"
            and record.get("subtype") == "compact_boundary"
        ):
            compacted_after = True
    after = path.stat()
    if (after.st_dev, after.st_ino) != (initial.st_dev, initial.st_ino) or (
        after.st_size < initial.st_size
    ):
        raise _core.Unavailable("storage-identity-changed")
    return latest, compacted_after


def _control_claude_read(h, request, budget, result):
    op = request["operation"]
    latest, compacted_after = _control_claude_latest(h, request, budget, result)
    freshness = (
        "unknown" if latest is None else "compacted-since" if compacted_after else "last-response"
    )
    message = latest["message"] if latest is not None else {}
    stamp = latest.get("timestamp") if latest is not None else None
    if op == "context_usage":
        usage = message.get("usage", {})
        parts = [
            _control_integer(usage.get(k))
            for k in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
        ]
        result["data"]["context"] = {
            "used_tokens": sum(parts) if latest is not None and None not in parts else None,
            "capacity_tokens": None,
            "model": message.get("model") if latest is not None else None,
            "turn_id": latest.get("uuid") if latest is not None else None,
            "units": "tokens",
            "estimation": "native-request-input-tokens",
            "freshness": freshness,
            "observed_at": stamp if isinstance(stamp, str) else None,
            "source": "native-transcript-usage",
            "cumulative_usage": None,
            # Quantities only the screen ever showed; the transcript does not record them.
            "display": None,
            "native_percent": None,
            "compaction_reserve_tokens": None,
            "auto_compaction_window_tokens": None,
        }
        observed = latest is not None and None not in parts
        result["reason"] = "context-usage-observed" if observed else "context-usage-unknown"
        return
    requested = latest.get("requestedModel") if latest is not None else None
    effort = latest.get("effort") if latest is not None else None
    observed = {
        "model": requested if isinstance(requested, str) else None,
        "effort": effort if isinstance(effort, str) else None,
    }
    result["data"]["settings"] = {
        "observed": observed,
        "source": "native-transcript-request",
        "freshness": freshness,
        "observed_at": stamp if isinstance(stamp, str) else None,
        "effect_scope": "last_response",
        "choices": None,
        "inference_observed": latest is not None,
        "unavailable_fields": [k for k, v in observed.items() if v is None],
    }
    result["partial"] |= None in observed.values()
    result["reason"] = "session-control-observed" if latest is not None else "settings-unknown"


def _control_claude_boundary(h, request, budget, result):
    """Read-only exact boundary reconciliation from the durable transcript."""
    sid, wanted = request["target"]["session_id"], request["compaction"]["boundary_id"]
    data = result["data"]["compaction"] = {
        **request["compaction"],
        "terminal": "unknown",
        "source": "native-transcript-boundary",
    }
    path, _ = _storage._locate(request, h, budget, result)
    rows = []
    if path is not None:
        rows = [
            record
            # The whole transcript, past the default prefix cap, within the request deadline.
            for record in _storage._lines(path, budget, result, scan_limit=1 << 62)
            if record.get("type") == "system"
            and record.get("subtype") == "compact_boundary"
            and record.get("uuid") == wanted
        ]
    if any(row.get("sessionId") != sid for row in rows):
        raise _core.Unavailable("native-identity-mismatch")
    if len(rows) == 1 and (rows[0].get("compactMetadata") or {}).get("trigger") == "manual":
        metadata = rows[0]["compactMetadata"]
        data.update(
            terminal="completed",
            boundary_counts={
                k: _control_integer(metadata.get(k)) for k in ("preTokens", "postTokens")
            },
        )
        result["reason"] = "compaction-terminal-observed"
        return
    result.update(status="uncertain", reason="compaction-terminal-unresolved")


def _control_claude(h, request, budget, result):
    op = request["operation"]
    if op in ("context_usage", "settings_read"):
        _control_claude_read(h, request, budget, result)
        return
    if op == "compact_status":
        _control_claude_boundary(h, request, budget, result)
        return
    if op == "settings_update":
        # The native setters are interactive pickers; operating them would mean
        # interpreting the screen. No structured native settings setter is owned.
        raise _core.Unavailable("claude-structured-settings-control-unavailable")
    if not request.get("allow_interactive"):
        raise _core.Unavailable("owned-claude-control-stream-unavailable")
    # Compact needs an active session: revive through the one shared path, then
    # wait for the revived worker's own idle state before any input.
    _providers._claude_ready(request, h, budget, result)
    while True:
        try:
            job = _providers._control_claude_job(h, request, budget)
            break
        except _core.Unavailable as exc:
            if str(exc) != "native-session-not-idle" or not result["data"].get("revived"):
                raise
            time.sleep(min(0.25, budget.left()))
    boundary = _storage._receipt_boundary(request, h, budget, result)
    if boundary is None:
        raise _core.Unavailable("compaction-append-fence-unavailable")
    data = result["data"]["compaction"] = {
        "attempted": False,
        "acknowledged": False,
        "terminal": "unknown",
        "boundary_id": None,
        "source": "native-transcript-boundary",
    }
    wake = result["data"].get("lifecycle", {}).get("wake")
    lifecycle = result["data"]["lifecycle"] = {
        "wake": wake,
        "temporary_viewer": True,
        "revive_requested": bool(result["data"].get("revived")),
        "identity_changed": False,
        "idle_race_possible": True,
        "unsubmitted_input": False,
    }
    p = None
    try:
        # Mechanical attach: process liveness and terminal input mode only.
        lifecycle["attach"] = {"attempted": True, "outcome": "possible"}
        p, _ = h.claude_attach(job)
        _providers._control_claude_job(h, request, budget, job)
        lifecycle["attach"]["outcome"] = "identity_verified"
        result["data"]["native_identity"] = _core._native_identity(job)
        for text in ("/compact", "\r"):
            _providers._control_claude_job(h, request, budget, job, require_idle=True)
            h.wait_terminal_input(p, min(2.0, budget.left()))
            result["dispatch"] = "possible"
            data["attempted"] = True
            # Until the submission byte is written, typed bytes may sit in the composer.
            lifecycle["unsubmitted_input"] = True
            h.send_terminal(p, text)
        lifecycle["unsubmitted_input"] = False
        while True:
            rows = _control_new_boundaries(h, request, budget, result, boundary)
            if len(rows) > 1:
                raise _core.Unavailable("compaction-correlation-ambiguous")
            if rows:
                break
            if not h.pump(p, min(0.25, budget.left())):
                raise _core.Unavailable("native-terminal-exited")
        row = rows[0]
        if not _core._string(row.get("uuid"), 200):
            raise _core.Unavailable("native-compaction-schema")
        data.update(
            acknowledged=True,
            terminal="completed",
            boundary_id=row["uuid"],
            boundary_counts={
                k: _control_integer(row["compactMetadata"].get(k))
                for k in ("preTokens", "postTokens")
            },
        )
        _providers._control_claude_job(h, request, budget, job, require_idle=False)
        result["reason"] = "compaction-terminal-observed"
    finally:
        if p is not None:
            try:
                h.close_tui(p)  # only the owned viewer; no native keys
                result["cleanup"] = "failed" if lifecycle["unsubmitted_input"] else "ok"
            except Exception:
                result["cleanup"] = "failed"


def _controls(h, request, budget, result):
    proxy = _core._proxy_module() if request["target"]["vendor"] == "codex" else None
    with _core._session_lock(request, h):
        try:
            if request["target"]["vendor"] == "codex":
                _control_codex(h, request, budget, result, proxy)
            else:
                _control_claude(h, request, budget, result)
        except Exception as exc:
            reason = _core._classify_error(exc, proxy=proxy, default="native-control-unavailable")
            result.update(
                status="uncertain"
                if result["dispatch"] == "possible" or result["cleanup"] == "failed"
                else "unavailable",
                reason=reason,
            )
            if reason in {"native-identity-changed", "native-identity-mismatch"}:
                lifecycle = result["data"].get("lifecycle")
                if lifecycle is not None:
                    lifecycle["identity_changed"] = True
            if (
                proxy is not None
                and isinstance(exc, proxy.ProxyUnavailable)
                and exc.native_code is not None
            ):
                result["data"]["native_error_code"] = exc.native_code
