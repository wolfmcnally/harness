"""Provider inventory, activity, update execution, release checks, quiescence, and maintenance plans."""

from __future__ import annotations

from contextlib import nullcontext
from datetime import datetime
import hashlib
import importlib.util
import json
import math
import os
from pathlib import Path
import plistlib
import re
import select
import shutil
import socket
import ssl
import stat
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request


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


def _inventory_path(path, *, directory=True):
    """Observe absence separately from inaccessible or unsafe metadata roots."""
    observation = {
        "path": str(path),
        "source": "local-filesystem-lstat",
        "observed_at": _core.now(),
    }
    try:
        mode = path.lstat().st_mode
        observation["state"] = (
            "present"
            if (stat.S_ISDIR(mode) if directory else stat.S_ISREG(mode))
            else "unsupported-file-type"
        )
    except FileNotFoundError:
        observation["state"] = "absent"
    except OSError:
        observation["state"] = "unreadable"
    return observation


def _installed_cli(h, vendor, budget):
    observation = {
        "executable": None,
        "version": None,
        "source": "installed-cli--version",
        "observed_at": _core.now(),
        "reason": None,
    }
    try:
        command = h.cli(vendor)
        executable = shutil.which(command)
        if executable is None:
            # An explicit file can be present but not executable.
            observation["reason"] = (
                "executable-inaccessible"
                if os.sep in command and Path(command).exists()
                else "executable-not-found"
            )
            return observation
        executable = os.path.abspath(executable)
        observation["executable"] = executable
        text = (
            _core._run(h, vendor, ["--version"], budget, executable=executable)
            .decode("utf-8")
            .strip()
        )
        # Keep the vendor's single-line version text rather than guessing semver.
        if not text or len(text) > 200 or any(ord(c) < 32 or ord(c) == 127 for c in text):
            raise _core.Unavailable("version-schema")
        observation["version"] = text
    except FileNotFoundError:
        observation["reason"] = "executable-not-found"
    except PermissionError:
        observation["reason"] = "executable-inaccessible"
    except TimeoutError:
        observation["reason"] = "deadline-exceeded"
    except (OSError, UnicodeError, _core.Unavailable) as exc:
        observation["reason"] = (
            str(exc) if isinstance(exc, _core.Unavailable) else "version-unavailable"
        )
    observation["observed_at"] = _core.now()
    return observation


def _installed_desktop(vendor):
    apps, bundle_id = {
        "claude": (("Claude",), "com.anthropic.claudefordesktop"),
        "codex": (("Codex", "ChatGPT"), "com.openai.codex"),
        "agy": (("Antigravity",), "com.google.antigravity"),
        "grok": (("Grok Build",), "ai.x.grok-build"),
    }[vendor]
    observation = {
        "version": None,
        "source": "installed-app-info-plist",
        "observed_at": _core.now(),
        "reason": "unsupported-platform",
        "bundles": [],
    }
    if sys.platform != "darwin":
        return observation
    for base, app in (
        (base, app)
        for base in (Path("/Applications"), Path.home() / "Applications")
        for app in apps
    ):
        path = base / (app + ".app") / "Contents" / "Info.plist"
        entry = _inventory_path(path, directory=False)
        observation["bundles"].append(entry)
        if entry["state"] != "present":
            continue
        try:
            if path.stat().st_size > _core.MAX_LINE:
                raise ValueError("plist-size")
            value = plistlib.loads(path.read_bytes())
            version = _core._string(value.get("CFBundleShortVersionString"), 200)
            if value.get("CFBundleIdentifier") != bundle_id or version is None:
                raise ValueError("plist-identity")
            entry.update(version=version, bundle_id=bundle_id)
        except (OSError, ValueError, TypeError, AttributeError, plistlib.InvalidFileException):
            entry["state"] = "unverified"
    found = [x for x in observation["bundles"] if "version" in x]
    if len(found) == 1 and all(x["state"] in {"present", "absent"} for x in observation["bundles"]):
        observation.update(version=found[0]["version"], reason=None)
    else:
        observation["reason"] = (
            "app-not-found"
            if all(x["state"] == "absent" for x in observation["bundles"])
            else "app-version-unverified"
        )
    return observation


def _validate_update(request):
    allowed = {
        "protocol",
        "operation",
        "target",
        "correlation",
        "timeout_seconds",
        "max_bytes",
        "components",
        "dry_run",
    }
    components = request.get("components", ["cli"])
    if (
        set(request) - allowed
        or not isinstance(components, list)
        or not 1 <= len(components) <= 2
        or any(not isinstance(c, str) or c not in {"cli", "daemon"} for c in components)
        or len(set(components)) != len(components)
        or type(request.get("dry_run", False)) is not bool
        or request.get("max_bytes", 32768) < 8192
    ):
        raise ValueError("update-fields")


def _update_child(argv, budget, *, env=None):
    """One owned updater leader; surviving descendants are never role-guessed.

    Vendors may start services in the updater group or leave inherited pipes
    open. Group membership is not proof that a process is a disposable helper.
    """
    budget.left()
    output, diagnostic = bytearray(), bytearray()
    reason, cleanup, exited_at = None, "not_needed", None
    descendants = None
    with tempfile.TemporaryDirectory(prefix="harness-update-") as cwd:
        process = subprocess.Popen(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=cwd,
            env=env,
            start_new_session=True,
        )
        streams = {process.stdout: output, process.stderr: diagnostic}
        try:
            while streams:
                if process.poll() is not None:
                    exited_at = exited_at or time.monotonic()
                    if time.monotonic() - exited_at >= 0.2:
                        reason = "update-descendant-pipes-unverified"
                        break
                ready, _, _ = select.select(list(streams), [], [], min(0.05, budget.left()))
                for stream in ready:
                    part = os.read(stream.fileno(), 65536)
                    if not part:
                        streams.pop(stream)
                    else:
                        streams[stream].extend(part)
                    if len(output) + len(diagnostic) > _core.MAX_LINE:
                        raise _core.Unavailable("update-output-limit")
            process.wait(timeout=budget.left())
        except (TimeoutError, subprocess.TimeoutExpired):
            reason = "update-deadline"
        except _core.Unavailable as exc:
            reason = str(exc)
        finally:
            # Only the known leader is disposable. Never signal its process
            # group: descendants may be a vendor-restarted native service.
            try:
                if process.poll() is None:
                    cleanup = "ok"
                    process.terminate()
                    try:
                        process.wait(timeout=0.5)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait(timeout=1)
                else:
                    process.wait(timeout=1)
            except (OSError, subprocess.TimeoutExpired):
                cleanup = "failed"
            try:
                os.killpg(process.pid, 0)
            except ProcessLookupError:
                descendants = False
            except OSError:
                descendants = None
                if cleanup != "failed":
                    cleanup = "unknown"
                reason = reason or "update-descendants-unobserved"
            else:
                descendants = True
                if cleanup != "failed":
                    cleanup = "unknown"
                reason = reason or "update-descendants-not-signalled"
            process.stdout.close()
            process.stderr.close()
    return {
        "exit_code": process.returncode,
        "reason": reason,
        "stdout": bytes(output[: _core.MAX_LINE]),
        "cleanup": cleanup,
        "diagnostics": {
            "stdout_bytes": len(output),
            "stderr_bytes": len(diagnostic),
            "stdout_sha256": hashlib.sha256(output).hexdigest(),
            "stderr_sha256": hashlib.sha256(diagnostic).hexdigest(),
            "stderr_present": bool(diagnostic),
            "owned_updater_pid": process.pid,
            "surviving_group_members": descendants,
            "descendant_signals_sent": False,
        },
    }


def _daemon_version(h, budget, executable):
    try:
        value = json.loads(
            _core._run(
                h, "codex", ["app-server", "daemon", "version"], budget, executable=executable
            )
        )
        if not isinstance(value, dict):
            raise ValueError()
        state = value.get("status")
        installed = _core._string(value.get("managedCodexVersion"), 200)
        running = _core._string(value.get("appServerVersion"), 200)
        path = _core._string(value.get("managedCodexPath"))
        endpoint = _core._string(value.get("socketPath"))
        if state not in {"running", "notRunning"} or not path or not Path(path).is_absolute():
            raise ValueError()
        if state == "running" and (not running or not endpoint or not Path(endpoint).is_absolute()):
            raise ValueError()
        if state == "notRunning" and running is not None:
            raise ValueError()
        return {
            "installed_version": installed,
            "running_version": running,
            "state": state,
            "managed_path": path,
            "endpoint": endpoint,
            "reason": None if installed else "daemon-package-version-unavailable",
            "source": "codex-app-server-daemon-version",
            "observed_at": _core.now(),
        }
    except (OSError, ValueError, TypeError, _core.Unavailable, TimeoutError):
        return {
            "installed_version": None,
            "running_version": None,
            "state": "unknown",
            "source": "codex-app-server-daemon-version",
            "observed_at": _core.now(),
            "reason": "daemon-version-unavailable",
        }


def _update_observation(h, vendor, component, budget, executable):
    if component == "cli":
        value = _installed_cli(h, vendor, budget)
        return {
            "installed_version": value["version"],
            "running_version": None,
            "source": value["source"],
            "observed_at": value["observed_at"],
            "executable": value["executable"],
            "state": "unknown",
            "reason": value["reason"] or "running-clients-version-not-observed",
        }
    return _daemon_version(h, budget, executable)


def _brew_environment():
    return {
        **os.environ,
        "HOMEBREW_NO_AUTO_UPDATE": "1",
        "HOMEBREW_NO_INSTALL_CLEANUP": "1",
        "HOMEBREW_NO_ANALYTICS": "1",
    }


def _require_update_child(child, row):
    row["native_exit_code"] = child["exit_code"]
    row["diagnostics"] = child["diagnostics"]
    row["cleanup"] = child["cleanup"]
    if child["reason"] or child["exit_code"] != 0 or child["cleanup"] == "failed":
        raise _core.Unavailable(child["reason"] or "native-updater-failed")


def _update(request, h, budget, result):
    vendor = request["target"]["vendor"]
    components = [c for c in ("cli", "daemon") if c in request.get("components", ["cli"])]
    dry_run = request.get("dry_run", False)
    rows = [
        {
            "component": c,
            "attempted": False,
            "route": None,
            "before": None,
            "after": None,
            "outcome": "not-attempted",
            "version_change": "unknown",
            "restoration": "not-observed",
            "reason": None,
        }
        for c in components
    ]
    result["data"]["update"] = data = {
        "vendor": vendor,
        "components": components,
        "dry_run": dry_run,
        "rows": rows,
        "cooperative_lock_scope": "host-provider; HARNESS_STATE_DIR must match across callers",
        "impact": "Caller must own the complete maintenance window and pause dispatch; native clients/automatic updaters can race.",
        "qualification": {
            "cli": "native-route; prior-source-installed-target-evidence; current-source-equivalence-only; running-clients-unobserved",
            "daemon": "source-and-offline-only; live-service-and-session-continuity-unqualified",
        },
        "session_continuity": "unqualified-no-session-replay",
        "coupled_components": ["claude-supervisor-and-idle-worker-native-auto-migration"]
        if vendor == "claude"
        else [],
    }
    module = h._lock_module()
    contexts = {}
    try:
        # Read-only dry-run takes no lock and creates no lock directory.
        lock = nullcontext() if dry_run else module.provider_update_lock(vendor)
        with lock:
            if sys.platform != "darwin":
                raise _core.Unavailable("update-macos-only")
            executable = shutil.which(h.cli(vendor))
            if executable:
                executable = os.path.abspath(executable)
            for row in rows:
                component = row["component"]
                context = {}
                contexts[component] = context
                try:
                    if not executable:
                        raise _core.Unavailable("update-executable-not-found")
                    if component == "daemon" and vendor == "claude":
                        raise _core.Unavailable(
                            "claude-daemon-coupled-to-cli-no-independent-update"
                        )
                    if component == "daemon" and vendor == "agy":
                        raise _core.Unavailable("agy-daemon-update-unsupported")
                    if component == "daemon" and vendor == "grok":
                        raise _core.Unavailable("grok-daemon-update-unsupported")
                    row["before"] = _update_observation(
                        h,
                        vendor,
                        component,
                        budget,
                        executable,
                    )
                    if not row["before"]["installed_version"]:
                        raise _core.Unavailable("installed-component-version-unavailable")
                    args = ["update"] if component == "cli" else ["app-server", "daemon", "update"]
                    row["route"] = {"argv": [executable, *args], "readiness": "help-observed"}
                    help_text = _core._run(
                        h,
                        vendor,
                        [*args, "--help"],
                        budget,
                        merge_stderr=True,
                        executable=executable,
                    ).decode()
                    if not re.search(r"(?i)\busage:.*\bupdate\b", help_text):
                        raise _core.Unavailable("native-update-help-unverified")
                    if component == "cli" and vendor == "claude":
                        native = Path.home() / ".local/share/claude/versions"
                        if not Path(executable).resolve().is_relative_to(native.resolve()):
                            raise _core.Unavailable(
                                "claude-installation-method-unqualified-use-actual-package-manager"
                            )
                    if component == "daemon" and row["before"]["state"] == "unknown":
                        raise _core.Unavailable("daemon-disposition-unavailable")
                    if component == "cli":
                        context["before_provenance"] = _core.observe_executable_provenance(
                            vendor, executable
                        )
                    context["argv"] = [executable, *args]
                    row["outcome"] = "planned" if dry_run else "preflight-ready"
                except (OSError, ValueError, UnicodeError, _core.Unavailable, TimeoutError) as exc:
                    row.update(
                        reason=str(exc)
                        if isinstance(exc, _core.Unavailable)
                        else "update-preflight-unavailable",
                        outcome="unavailable",
                    )
            if any(row["reason"] for row in rows):
                result.update(
                    status="unavailable", partial=True, reason="update-selection-unavailable"
                )
                return
            if dry_run:
                data["restoration"] = "not-observed-dry-run"
                return
            reserve = min(30, max(0.05, budget.left() * 0.2))
            execution = _core.Budget(max(0.001, budget.left() - reserve))
            execution.deadline = min(execution.deadline, budget.deadline - reserve)
            for row in rows:
                component = row["component"]
                context = contexts[component]
                try:
                    row["restoration"] = "unverified"
                    execution.left()
                    row.update(attempted=True, outcome="native-update-attempted")
                    result["dispatch"] = "possible"
                    native_env = _brew_environment()
                    if vendor == "codex":
                        # These describe the caller's launcher, not the
                        # selected executable. Its own shim can set them.
                        for key in (
                            "CODEX_MANAGED_BY_VITE_PLUS",
                            "CODEX_MANAGED_BY_PNPM",
                            "CODEX_MANAGED_BY_NPM",
                            "CODEX_MANAGED_BY_BUN",
                        ):
                            native_env.pop(key, None)
                    child = _update_child(context["argv"], execution, env=native_env)
                    _require_update_child(child, row)
                    if component == "daemon":
                        try:
                            native = json.loads(child["stdout"])
                            if native["status"] not in {"updated", "noUpdate", "unsupported"}:
                                raise ValueError()
                            row["native_status"] = native["status"]
                            context["native"] = native
                            if native["status"] == "unsupported":
                                raise _core.Unavailable("native-daemon-update-unsupported")
                        except (ValueError, KeyError, TypeError):
                            raise _core.Unavailable("native-daemon-update-schema") from None
                    row["outcome"] = "native-updater-completed"
                except (OSError, ValueError, _core.Unavailable, TimeoutError) as exc:
                    row["reason"] = (
                        str(exc)
                        if isinstance(exc, _core.Unavailable)
                        else "update-execution-unverified"
                    )
                    row["outcome"] = "uncertain" if row["attempted"] else "unavailable"
                # Read-only reconciliation always uses the reserved total budget.
                try:
                    row["after"] = _update_observation(
                        h,
                        vendor,
                        component,
                        budget,
                        executable,
                    )
                    before, after = row["before"], row["after"]
                    if after["installed_version"] is None:
                        if component == "cli":
                            row["runtime_qualification"] = "installed-unqualified"
                            row["runtime_qualification_reason"] = (
                                after.get("reason") or "update-after-version-unavailable"
                            )
                        raise _core.Unavailable("update-after-version-unavailable")
                    row["version_change"] = (
                        "unchanged"
                        if before["installed_version"] == after["installed_version"]
                        else "changed"
                    )
                    if before["installed_version"] != after["installed_version"]:
                        old_v = _core.parse_provider_version(vendor, before["installed_version"])
                        new_v = _core.parse_provider_version(vendor, after["installed_version"])
                        if old_v is not None and new_v is not None and new_v < old_v:
                            raise _core.Unavailable("update-version-downgrade-unqualified")
                    before_prov = context.get("before_provenance")
                    if component == "cli":
                        after_prov = _core.observe_executable_provenance(vendor, executable)
                        qual_state, qual_reason = _core.classify_runtime_qualification(
                            vendor,
                            executable,
                            after["installed_version"],
                            observed_provenance=after_prov,
                            prior_provenance=before_prov,
                            prior_version=before["installed_version"],
                            prior_sha256=before_prov.get("sha256") if before_prov else None,
                        )
                        row["runtime_qualification"] = qual_state
                        row["runtime_qualification_reason"] = qual_reason
                        if before_prov and before_prov.get("verified"):
                            spec = _core.PROVIDER_EXECUTABLE_SPECS.get(vendor, {})
                            continuity = (
                                ("scheme", "team_id", "authorities", "hardened_runtime")
                                if "identifier_re" in spec
                                else (
                                    "scheme",
                                    "identifier",
                                    "team_id",
                                    "authorities",
                                    "hardened_runtime",
                                )
                            )
                            if not after_prov.get("verified") or any(
                                before_prov["provenance"][k] != after_prov["provenance"][k]
                                for k in continuity
                            ):
                                raise _core.Unavailable("update-executable-provenance-unqualified")
                            if after_prov.get("sha256") != before_prov.get("sha256"):
                                if after_prov["provenance"].get("cdhash") == before_prov[
                                    "provenance"
                                ].get("cdhash"):
                                    raise _core.Unavailable(
                                        "update-executable-provenance-unqualified"
                                    )
                                allowed, _ = _core.version_upgrade_allowed(
                                    vendor,
                                    before["installed_version"],
                                    after["installed_version"],
                                )
                                if not allowed:
                                    raise _core.Unavailable(
                                        "update-executable-provenance-unqualified"
                                    )
                    if component == "daemon" and not row["reason"]:
                        native = context["native"]
                        if (
                            native.get("installedVersion") != after["installed_version"]
                            or native.get("managedCodexPath") != after.get("managed_path")
                            or native.get("runningVersion") != after["running_version"]
                            or before["state"] != after["state"]
                            or (
                                after["state"] == "running"
                                and after["installed_version"] != after["running_version"]
                            )
                        ):
                            raise _core.Unavailable("daemon-restoration-unverified")
                        row["restoration"] = "native-service-state-and-version-verified"
                    if component == "daemon" and after["state"] != before["state"]:
                        row["restoration"] = "prior-running-state-lost"
                        raise _core.Unavailable(component + "-prior-running-state-not-restored")
                except (OSError, ValueError, _core.Unavailable, TimeoutError) as exc:
                    row["reason"] = row["reason"] or (
                        str(exc)
                        if isinstance(exc, _core.Unavailable)
                        else "update-after-observation-unavailable"
                    )
                if row["reason"]:
                    result.update(
                        status="uncertain" if result["dispatch"] == "possible" else "unavailable",
                        partial=True,
                        reason=row["reason"],
                    )
                    break
            data["restoration"] = "component-results-only; session/client-usability-unqualified"
    except module.LockUnavailable as exc:
        result.update(
            status="unavailable",
            reason="update-in-progress" if exc.reason == "session-busy" else "update-" + exc.reason,
        )
    except (OSError, _core.Unavailable, TimeoutError) as exc:
        result.update(
            status="uncertain" if result["dispatch"] == "possible" else "unavailable",
            partial=True,
            reason=str(exc) if isinstance(exc, _core.Unavailable) else "update-unavailable",
        )
    finally:
        for row in rows:
            if "cleanup" in row:
                result["cleanup"] = _core._cleanup_worst(result["cleanup"], row["cleanup"])


def _bound_update(result, cap):
    if _core._encoded(result) <= cap:
        return
    update = result["data"].get("update", {})
    update["rows"] = [
        {
            k: row.get(k)
            for k in (
                "component",
                "attempted",
                "outcome",
                "version_change",
                "reason",
                "restoration",
            )
        }
        for row in update.get("rows", [])
    ]
    result["data"] = {"update": update}
    result.update(
        status="uncertain" if result["dispatch"] == "possible" else "unavailable",
        reason="update-response-limit",
        truncated=True,
        partial=True,
    )
    if _core._encoded(result) > cap:
        result["data"] = {"update": {"rows": update["rows"], "details": "response-limit"}}


def _running_versions():
    return {"cli": None, "daemon": None, "desktop": None, "reason": "running-version-not-observed"}


def _inventory(request, h, budget, result):
    vendors = [request["target"]["vendor"]] if request.get("target") else ["claude", "codex"]
    data = {
        "host": {
            "name": socket.gethostname(),
            "source": "local-hostname",
            "observed_at": _core.now(),
        },
        "providers": [],
        "sessions": [],
        "complete": False,
        "coverage_gaps": [],
    }
    result["data"] = data
    # Initialize every provider before potentially slow subprocesses or scans.
    for vendor in vendors:
        base = (
            _core._agy_module().Namespace.selected().config
            if vendor == "agy"
            else _core._grok_module().Namespace.selected().config
            if vendor == "grok"
            else h.claude_home()
            if vendor == "claude"
            else h.codex_home()
        )
        paths = (
            [(base, True)]
            if vendor == "agy"
            else [(base, True), (base / "sessions", True)]
            if vendor == "grok"
            else [(base, True), (base / "projects", True)]
            if vendor == "claude"
            else [
                (base, True),
                (base / "sessions", True),
                (base / "archived_sessions", True),
                (base / "session_index.jsonl", False),
            ]
        )
        data["providers"].append(
            {
                "vendor": vendor,
                "namespace": [_inventory_path(p, directory=d) for p, d in paths],
                "installed_cli": None,
                "installed_desktop": _installed_desktop(vendor),
                "running_versions": _running_versions(),
                "owning_endpoint": None,
                "endpoint_reason": "not-observed",
                "complete": False,
                "coverage_gaps": [],
                "skipped": {},
            }
        )
    metadata_end = time.monotonic() + budget.left() * 0.4
    for index, provider in enumerate(data["providers"]):
        share = max(0.001, (metadata_end - time.monotonic()) / (len(vendors) - index))
        child = _core.Budget(share)
        child.deadline = min(child.deadline, budget.deadline)
        provider["installed_cli"] = _installed_cli(h, provider["vendor"], child)
    remaining_rows = request.get("limit", 100)
    for index, provider in enumerate(data["providers"]):
        vendor = provider["vendor"]
        slots = len(vendors) - index
        limit = (remaining_rows + slots - 1) // slots
        scratch = {"data": {}, "partial": False, "truncated": False, "_inventory_strict": True}
        gaps = provider["coverage_gaps"]
        if any(x["state"] not in {"present", "absent"} for x in provider["namespace"]):
            gaps.append("namespace-inaccessible-or-unsafe")
        elif not limit:
            gaps.append("row-limit")
        else:
            try:
                child = _core.Budget(budget.left() / slots)
                child.deadline = min(child.deadline, budget.deadline)
                _storage._sessions(
                    {
                        "operation": "sessions",
                        "target": {"vendor": vendor},
                        "limit": limit,
                        "sort": "updated_at",
                        "descending": True,
                    },
                    h,
                    child,
                    scratch,
                )
                page = scratch["data"]
                rows = page["sessions"]
                for row in rows:
                    data["sessions"].append(
                        {
                            **row,
                            "vendor": vendor,
                            "enumeration_disposition": row["state"],
                            "disposition_source": "native-metadata-enumeration",
                            "observed_at": _core.now(),
                            "owning_endpoint": None,
                        }
                    )
                remaining_rows -= len(rows)
                provider["skipped"] = page["skipped"]
                if vendor in {"agy", "grok"}:
                    gaps.extend(page.get("coverage_gaps", []))
                if page["skipped"]["decompressor_unavailable"]:
                    gaps.append("zstd-unavailable")
                if page["skipped"]["decompression_failed"]:
                    gaps.append("compressed-storage-unavailable")
                if scratch["truncated"]:
                    gaps.append("row-or-scan-limit")
                    result["truncated"] = True
                if scratch["partial"] or any(
                    page["skipped"][k]
                    for k in ("duplicate", "identity_mismatch", "unverified", "unreadable")
                ):
                    gaps.append("enumeration-incomplete")
                if not page["complete"] and not gaps:
                    gaps.append("enumeration-incomplete")
            except TimeoutError:
                gaps.append("deadline-exceeded")
            except h._lock_module().LockUnavailable as exc:
                gaps.append(exc.reason)
            except (_core.Unavailable, OSError, ValueError):
                gaps.append("native-enumeration-unavailable")
        provider["complete"] = not gaps
        data["coverage_gaps"].extend({"vendor": vendor, "reason": gap} for gap in gaps)
    data["complete"] = all(p["complete"] for p in data["providers"])
    result["partial"] = not data["complete"]


def _activity(request, h, budget, result):
    vendor, sid = request["target"]["vendor"], request["target"]["session_id"]
    if vendor == "agy":
        _core._agy_call(
            "handle",
            _core._agy_api(),
            h,
            {**request, "operation": "activity"},
            result,
            budget,
        )
        return
    if vendor == "grok":
        _core._grok_call(
            "handle",
            _core._agy_api(),
            h,
            {**request, "operation": "activity"},
            result,
            budget,
        )
        return
    activity = {
        "state": "unknown",
        "native_status": None,
        "source": "native-thread-status" if vendor == "codex" else "native-agent-roster",
        "observed_at": None,
        "last_activity_at": None,
        "last_activity_reason": "native-activity-time-unqualified",
        "reason": "native-state-unqualified",
    }
    data = {
        "identity": {"session_id": sid},
        "storage_disposition": {"state": None, "reason": "storage-not-observed"},
        "activity": activity,
        "running_versions": _running_versions(),
        "coverage_gaps": [],
        "external_client_race_possible": True,
    }
    result["data"] = data
    needs_input = False
    try:
        if vendor == "codex":
            proxy = _core._proxy_module()
            owned_proxy = proxy.CodexProxy(h, budget, request["target"]["endpoint"])
            try:
                with owned_proxy as connection:
                    loaded = _storage._codex_is_loaded(connection, sid, budget, result)
                    if not loaded:
                        raise _core.Unavailable("native-session-not-loaded")
                    before = _storage._codex_read_thread(connection, sid)
                    state, turn, _ = _providers._codex_input_state(connection, sid, thread=before)
                    after = _storage._codex_read_thread(connection, sid)
                    if (
                        not _storage._codex_is_loaded(connection, sid, budget, result)
                        or before["status"] != after["status"]
                        or state != after["status"].get("type")
                    ):
                        raise _core.Unavailable("native-state-raced")
                    activity["native_status"] = after["status"]
                    data["identity"]["endpoint"] = request["target"]["endpoint"]
                    data["identity"]["turn_id"] = turn
                    # Awaiting flag spellings are unqualified. Nonempty/absent
                    # flags cannot imply executing, even with an in-progress turn.
                    if state == "idle":
                        activity.update(state="idle", reason="native-idle-observed")
                    elif after["status"].get("activeFlags") == []:
                        activity.update(
                            state="executing", reason="native-in-progress-turn-observed"
                        )
                    else:
                        activity["reason"] = "native-active-flags-unqualified"
            except proxy.ProxyUnavailable as exc:
                raise _core.Unavailable(exc.reason) from None
            finally:
                result["cleanup"] = owned_proxy.cleanup
                if owned_proxy.cleanup == "failed":
                    activity.update(state="unknown", reason="proxy-cleanup-unverified")
        else:

            def roster_row():
                rows = [r for r in _core._roster(h, budget) if r.get("sessionId") == sid]
                if len(rows) != 1:
                    raise _core.Unavailable(
                        "ambiguous-native-identity" if rows else "unknown-session"
                    )
                return rows[0]

            before, after = roster_row(), roster_row()
            keys = ("sessionId", "id", "pid", "startedAt", "kind", "status", "state")
            if any(before.get(k) != after.get(k) for k in keys):
                raise _core.Unavailable("native-identity-or-state-changed")
            data["identity"].update(
                **_core._native_identity(after), pid=_core._pid(after.get("pid"))
            )
            data["native_job_state"] = _core._string(after.get("state"), 100)
            activity["native_status"] = _core._string(after.get("status"), 100)
            data["native_waiting_for"] = (
                _core._string(after.get("waitingFor"), 100)
                if before.get("waitingFor") == after.get("waitingFor")
                else None
            )
            needs_input = (
                after.get("kind") == "background"
                and bool(_core._pid(after.get("pid")))
                and bool(_core._string(after.get("id"), 200))
                and _core._start_identity(after.get("startedAt")) is not None
                and after.get("state") == "blocked"
                and after.get("status") == "waiting"
                and data["native_waiting_for"]
                in {
                    "input needed",
                    "permission prompt",
                    "sandbox request",
                    "worker request",
                    "dialog open",
                }
            )
            if (
                after.get("kind") == "background"
                and _core._pid(after.get("pid"))
                and _core._string(after.get("id"), 200)
                and _core._start_identity(after.get("startedAt")) is not None
                and after.get("state") in {"working", "done"}
                and after.get("status") == "idle"
            ):
                activity.update(state="idle", reason="native-background-idle-observed")
        budget.left()
        activity["observed_at"] = _core.now()
        if needs_input:
            activity["attention"] = "needs_input"
    except (_core.Unavailable, TimeoutError, OSError, ValueError) as exc:
        activity.update(
            state="unknown",
            reason=str(exc)
            if isinstance(exc, _core.Unavailable)
            else "deadline-exceeded"
            if isinstance(exc, TimeoutError)
            else "native-unavailable",
        )
    if activity["state"] == "unknown":
        result.update(status="unavailable", partial=True, reason=activity["reason"])
        data["coverage_gaps"] = [activity["reason"]]


def _validate_maintenance(request, h):
    op = request["operation"]
    allowed = {"protocol", "operation", "correlation", "timeout_seconds", "max_bytes"}
    if op != "quiescence":
        allowed |= {"target", "components"}
    if op != "release_check":
        allowed.add("scope")
    if set(request) - allowed or request.get("max_bytes", 32768) < 8192:
        raise ValueError("maintenance-fields-or-budget")
    components = request.get("components", ["cli", "daemon", "desktop"])
    if (
        not isinstance(components, list)
        or not components
        or any(not isinstance(x, str) or x not in {"cli", "daemon", "desktop"} for x in components)
        or len(components) != len(set(components))
    ):
        raise ValueError("components")
    scope = request.get("scope")
    if scope is None:
        if op == "quiescence" or "scope" in request:
            raise ValueError("scope")
        return
    if not isinstance(scope, dict) or set(scope) != {"targets"}:
        raise ValueError("scope")
    targets = scope["targets"]
    if not isinstance(targets, list) or not 1 <= len(targets) <= 50:
        raise ValueError("scope-targets")
    seen = set()
    for target in targets:
        # Reuse the exact existing read-only target schema; no observation here.
        _core._api_module().validate(
            {"protocol": _core.PROTOCOL, "operation": "activity", "target": target}, h
        )
        key = (target["vendor"], target["session_id"])
        if key in seen or (
            request.get("target") and request["target"]["vendor"] != target["vendor"]
        ):
            raise ValueError("scope-association")
        seen.add(key)


class _NoReleaseRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise _core.Unavailable("release-redirect-refused")


def _release_document(vendor, value):
    """Accept only stable full CLI releases from the fixed repository or vendor feed."""
    if vendor == "grok":
        if not isinstance(value, str):
            raise ValueError("release-schema")
        version = value.strip()
        if not re.fullmatch(r"\d+\.\d+\.\d+", version):
            raise ValueError("release-identity")
        return {"tag": version, "version": version, "published_at": None}
    if vendor == "agy":
        if not isinstance(value, dict) or value.get("schemaVersion") != 1:
            raise ValueError("release-schema")
        latest = value.get("latest")
        cli = latest.get("cli") if isinstance(latest, dict) else None
        if not isinstance(cli, dict):
            raise ValueError("release-schema")
        version = cli.get("version")
        date = cli.get("date")
        if (
            not isinstance(version, str)
            or not re.fullmatch(r"\d+\.\d+\.\d+", version)
            or not isinstance(date, str)
            or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date)
        ):
            raise ValueError("release-identity")
        published = date + "T00:00:00Z"
        datetime.fromisoformat(published[:-1] + "+00:00")
        return {"tag": version, "version": version, "published_at": published}
    if (
        not isinstance(value, dict)
        or value.get("draft") is not False
        or value.get("prerelease") is not False
    ):
        raise ValueError("release-schema")
    tag = value.get("tag_name")
    pattern = r"v(\d+\.\d+\.\d+)" if vendor == "claude" else r"rust-v(\d+\.\d+\.\d+)"
    match = re.fullmatch(pattern, tag) if isinstance(tag, str) and len(tag) < 100 else None
    repository = "anthropics/claude-code" if vendor == "claude" else "openai/codex"
    if not match or value.get("html_url") != f"https://github.com/{repository}/releases/tag/{tag}":
        raise ValueError("release-identity")
    published = value.get("published_at")
    if not isinstance(published, str) or len(published) > 50 or not published.endswith("Z"):
        raise ValueError("release-time")
    datetime.fromisoformat(published[:-1] + "+00:00")
    return {"tag": tag, "version": match[1], "published_at": published}


def _release_http(vendor, seconds):
    """Runs only in the owned helper. Parent deadline also bounds DNS and trickle."""
    budget = _core.Budget(seconds)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoReleaseRedirect())
    accept = (
        "text/plain"
        if vendor == "grok"
        else "application/json"
        if vendor == "agy"
        else "application/vnd.github+json"
    )
    request = urllib.request.Request(
        _core.RELEASE_SOURCES[vendor],
        headers={"User-Agent": "Harness-release-check", "Accept": accept},
    )
    try:
        with opener.open(request, timeout=budget.left()) as stream:
            if stream.status != 200 or stream.geturl() != _core.RELEASE_SOURCES[vendor]:
                raise _core.Unavailable("release-http-status")
            raw = stream.read(_core.MAX_LINE + 1)
            if len(raw) > _core.MAX_LINE:
                raise _core.Unavailable("release-response-limit")
            decoded = raw.decode("utf-8")
            release = _release_document(
                vendor, decoded if vendor == "grok" else json.loads(decoded)
            )
            budget.left()
            return {"release": release, "reason": None, "response_bytes": len(raw)}
    except urllib.error.HTTPError as exc:
        limited = exc.code == 429 or (
            exc.code == 403
            and (
                exc.headers.get("X-RateLimit-Remaining") == "0"
                or exc.headers.get("Retry-After") is not None
            )
        )
        rate = {}
        if limited:
            for key in ("Retry-After", "X-RateLimit-Reset"):
                text = exc.headers.get(key)
                if isinstance(text, str) and re.fullmatch(r"[0-9]{1,20}", text):
                    rate[key] = text
        return {
            "release": None,
            "reason": "release-rate-limited" if limited else "release-http-status",
            "http_status": exc.code,
            "rate_limit": rate,
        }
    except Exception as exc:
        cause = exc.reason if isinstance(exc, urllib.error.URLError) else exc
        reason = (
            str(exc)
            if isinstance(exc, _core.Unavailable)
            else (
                "deadline-exceeded"
                if isinstance(cause, TimeoutError)
                else "release-tls-unverified"
                if isinstance(cause, ssl.SSLError)
                else "release-invalid-document"
                if isinstance(exc, (ValueError, UnicodeError))
                else "release-network-unavailable"
            )
        )
        return {"release": None, "reason": reason}


def _fetch_release(vendor, budget):
    """No caller URL or credential input; one child, no retry or descendants."""
    outcome = {"release": None, "reason": "release-helper-unavailable", "cleanup": "not_needed"}
    child = None
    try:
        child = subprocess.Popen(
            [
                sys.executable,
                "-I",
                str(Path(__file__).resolve()),
                "--release-fetch",
                vendor,
                str(budget.left()),
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        raw = bytearray()
        while True:
            ready, _, _ = select.select([child.stdout], [], [], min(0.05, budget.left()))
            if not ready:
                continue
            chunk = os.read(child.stdout.fileno(), 4096)
            if not chunk:
                break
            raw.extend(chunk)
            if len(raw) > 4096:
                raise _core.Unavailable("release-helper-output-limit")
        child.wait(timeout=budget.left())
        if child.returncode:
            raise _core.Unavailable("release-helper-refused")
        value = json.loads(raw)
        if not isinstance(value, dict) or set(value) - {
            "release",
            "reason",
            "response_bytes",
            "http_status",
            "rate_limit",
        }:
            raise _core.Unavailable("release-helper-schema")
        outcome.update(value)
    except (TimeoutError, subprocess.TimeoutExpired):
        outcome["reason"] = "deadline-exceeded"
    except (OSError, ValueError, _core.Unavailable) as exc:
        outcome["reason"] = (
            str(exc) if isinstance(exc, _core.Unavailable) else "release-helper-unavailable"
        )
    finally:
        if child is not None:
            outcome["cleanup"] = "unknown"
            try:
                if child.poll() is None:
                    child.kill()
                child.wait(timeout=0.25)
                outcome["cleanup"] = "ok"
            except (OSError, subprocess.TimeoutExpired):
                outcome.update(
                    release=None, reason="release-helper-cleanup-failed", cleanup="failed"
                )
            child.stdout.close()
    return outcome


def _quiescence(request, h, budget, result):
    targets = request["scope"]["targets"]
    scope = {
        "digest": hashlib.sha256(
            json.dumps(targets, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest(),
        "requested": len(targets),
        "observed": 0,
        "quiescent": None,
        "observation_started_at": _core.now(),
        "observation_finished_at": None,
        "coverage": "explicit-targets-only-sequential-native-activity",
        "cooperative_lock_state": "not-observed",
        "external_client_race_possible": True,
        "members": [
            {"target": t, "state": "unknown", "reason": "not-observed", "cleanup": "not_needed"}
            for t in targets
        ],
        "coverage_gaps": [],
    }
    result["data"]["scope"] = scope
    for index, member in enumerate(scope["members"]):
        try:
            child = _core.Budget(budget.left() / (len(targets) - index))
            child.deadline = min(child.deadline, budget.deadline)
            scratch = _core.response({"operation": "activity"})
            _activity({"target": member["target"]}, h, child, scratch)
            activity = scratch["data"]["activity"]
            member.update(
                state=activity["state"],
                reason=activity["reason"],
                observed_at=activity["observed_at"],
                source=activity["source"],
                identity=scratch["data"]["identity"],
                cleanup=scratch["cleanup"],
            )
            result["cleanup"] = _core._cleanup_worst(result["cleanup"], scratch["cleanup"])
            if (
                scratch["partial"]
                or scratch["truncated"]
                or scratch["cleanup"] not in {"ok", "not_needed"}
            ):
                if member["state"] != "unknown":
                    member.update(state="unknown", reason="member-incomplete")
        except h._lock_module().LockUnavailable as exc:
            member.update(state="unknown", reason=exc.reason, cleanup="not_needed")
        except (TimeoutError, OSError, ValueError, _core.Unavailable):
            member["reason"] = "observation-unavailable-or-deadline"
        except Exception:
            # An unexpected observation failure cannot certify cleanup or idle.
            member.update(state="unknown", reason="observation-error", cleanup="unknown")
            result["cleanup"] = _core._cleanup_worst(result["cleanup"], "unknown")
        if member["state"] != "unknown":
            scope["observed"] += 1
        else:
            scope["coverage_gaps"].append({"member": index, "reason": member["reason"]})
    states = [m["state"] for m in scope["members"]]
    if "executing" in states:
        scope["quiescent"] = False
    elif all(s == "idle" for s in states):
        scope["quiescent"] = True
    scope["observation_finished_at"] = _core.now()
    result["partial"] |= bool(scope["coverage_gaps"])
    if scope["quiescent"] is None:
        result.update(status="unavailable", reason="scope-activity-unknown")
    else:
        result["reason"] = "scoped-native-activity-observed"


def _grok_installed_channel(raw_version):
    if not isinstance(raw_version, str):
        return None
    match = re.search(r"\[([a-z0-9_-]+)\]\s*$", raw_version.strip())
    return match.group(1) if match else None


def _fetch_grok_cli_release(h, executable, budget):
    """Query native `grok update --check --json` for non-stable channels (e.g. unified)."""
    if not executable:
        return {"release": None, "reason": "executable-not-found", "cleanup": "not_needed"}
    try:
        raw = _core._run(h, "grok", ["update", "--check", "--json"], budget, executable=executable)
        if len(raw) > _core.MAX_LINE:
            return {"release": None, "reason": "release-response-limit", "cleanup": "ok"}
        doc = json.loads(raw.decode("utf-8"))
        if not isinstance(doc, dict) or doc.get("error"):
            return {"release": None, "reason": "release-invalid-document", "cleanup": "ok"}
        latest = doc.get("latestVersion")
        if not isinstance(latest, str) or not re.fullmatch(r"\d+\.\d+\.\d+", latest.strip()):
            return {"release": None, "reason": "release-identity", "cleanup": "ok"}
        ver = latest.strip()
        return {
            "release": {"tag": ver, "version": ver, "published_at": None},
            "reason": None,
            "cleanup": "ok",
        }
    except TimeoutError:
        return {"release": None, "reason": "deadline-exceeded", "cleanup": "unknown"}
    except (OSError, ValueError, UnicodeError, _core.Unavailable) as exc:
        reason = str(exc) if isinstance(exc, _core.Unavailable) else "release-invalid-document"
        return {"release": None, "reason": reason, "cleanup": "ok"}


def _release_rows(request, h, budget, result):
    vendors = [request["target"]["vendor"]] if request.get("target") else ["claude", "codex"]
    components = request.get("components", ["cli", "daemon", "desktop"])
    rows = [
        {
            "vendor": v,
            "component": c,
            "distribution": (
                "vendor-releases-json"
                if c == "cli" and v == "agy"
                else "vendor-text-version"
                if c == "cli" and v == "grok"
                else "github-release"
                if c == "cli" and v in _core.RELEASE_SOURCES
                else None
            ),
            "channel": "published" if c == "cli" and v in _core.RELEASE_SOURCES else None,
            "native_channel_suitability": "unknown",
            "source": _core.RELEASE_SOURCES.get(v) if c == "cli" else None,
            "retrieved_at": None,
            "release": None,
            "installed": None,
            "running": {"version": None, "reason": "running-version-not-observed"},
            "comparison": "unknown",
            "reason": "not-observed" if c == "cli" else "release-source-unqualified",
        }
        for v in vendors
        for c in components
    ]
    result["data"]["components"] = rows
    if request["operation"] == "maintenance_plan":
        for row in rows:
            row.update(
                impact="shared-daemon-and-hosted-sessions"
                if row["vendor"] == "codex" and row["component"] == "daemon"
                else "component-and-session-impact-unqualified",
                full_impact_known=False,
                restart_required="unknown",
                preservation="unqualified",
            )
    for index, vendor in enumerate(vendors):
        try:
            child = _core.Budget(budget.left() / (len(vendors) - index))
            child.deadline = min(child.deadline, budget.deadline)
            for row in (r for r in rows if r["vendor"] == vendor):
                if row["component"] == "desktop":
                    row["installed"] = _installed_desktop(vendor)
                if row["component"] != "cli":
                    continue
                local = _core.Budget(child.left() * 0.25)
                local.deadline = min(local.deadline, child.deadline)
                row["installed"] = _installed_cli(h, vendor, local)
                if vendor not in _core.RELEASE_SOURCES:
                    # Official command/help documentation is not a fixed
                    # published-version feed. Keep the unsupported comparison
                    # explicit rather than guessing a channel or updater.
                    row["reason"] = "release-source-unqualified"
                    continue
                grok_channel = (
                    _grok_installed_channel(row["installed"].get("version"))
                    if vendor == "grok" and isinstance(row["installed"], dict)
                    else None
                )
                if vendor == "grok" and grok_channel and grok_channel != "stable":
                    row["distribution"] = "vendor-cli-update-check"
                    row["channel"] = grok_channel
                    row["source"] = "grok update --check --json"
                    fetched = _fetch_grok_cli_release(h, row["installed"].get("executable"), child)
                else:
                    if vendor == "grok" and grok_channel == "stable":
                        row["channel"] = "stable"
                    fetched = _fetch_release(vendor, child)
                result["cleanup"] = _core._cleanup_worst(result["cleanup"], fetched["cleanup"])
                row.update({k: v for k, v in fetched.items() if k != "cleanup"})
                if row["release"] is not None:
                    row["retrieved_at"] = _core.now()
                raw = row["installed"]["version"]
                pattern = (
                    r"(\d+\.\d+\.\d+) \(Claude Code\)"
                    if vendor == "claude"
                    else r"codex-cli (\d+\.\d+\.\d+)"
                    if vendor == "codex"
                    else r"grok (\d+\.\d+\.\d+)(?: \([0-9a-f]+(?:, public \d+\.\d+\.\d+)?\))?(?: \[[^\]]+\])?"
                    if vendor == "grok"
                    else r"(\d+\.\d+\.\d+)"
                )
                version = re.fullmatch(pattern, raw) if isinstance(raw, str) else None
                if row["release"] is not None and version:
                    installed = tuple(map(int, version[1].split(".")))
                    published = tuple(map(int, row["release"]["version"].split(".")))
                    row["comparison"] = (
                        "older"
                        if installed < published
                        else "newer"
                        if installed > published
                        else "equal"
                    )
                elif row["release"] is not None:
                    row["reason"] = "installed-version-unparsed-or-unavailable"
        except TimeoutError:
            for row in rows:
                if row["vendor"] == vendor and row["reason"] == "not-observed":
                    row["reason"] = "deadline-exceeded"
        except Exception:
            result["cleanup"] = _core._cleanup_worst(result["cleanup"], "unknown")
            for row in rows:
                if row["vendor"] == vendor and row["reason"] == "not-observed":
                    row["reason"] = "release-observation-error"
    result["partial"] |= any(row["reason"] is not None for row in rows)
    if result["partial"]:
        result.update(status="unavailable", reason="release-evidence-incomplete")
    else:
        result["reason"] = "published-release-evidence-observed"


def _maintenance(request, h, budget, result):
    if request["operation"] == "maintenance_plan":
        result["data"].update(
            execution={"supported": False, "reason": "native-upgrade-execution-unqualified"},
            session_coverage="explicit-targets-only"
            if request.get("scope")
            else "unknown-no-scope",
            steps=[
                "pause-own-dispatch-and-drain",
                "recheck-native-activity-and-coverage",
                "verify-installation-mechanism-and-channel",
                "qualify-execution-and-preservation-before-apply",
                "independently-verify-running-version-session-identity-and-history",
            ],
        )
    if request["operation"] != "quiescence":
        # If scope exists, reserve half of the shared deadline for activity.
        child = _core.Budget(
            max(0, budget.deadline - time.monotonic()) * (0.5 if request.get("scope") else 1)
        )
        child.deadline = min(child.deadline, budget.deadline)
        _release_rows(request, h, child, result)
    if request.get("scope"):
        _quiescence(request, h, budget, result)
    # A successful scope sample cannot erase incomplete release evidence.
    if any(r["reason"] is not None for r in result["data"].get("components", [])):
        result.update(status="unavailable", partial=True, reason="maintenance-evidence-incomplete")


def _bound_maintenance(result, cap):
    if _core._encoded(result) <= cap:
        return
    data = result["data"]
    scope = data.get("scope")
    if scope is not None:
        data["scope"] = {k: scope[k] for k in ("digest", "requested", "observed")}
        data["scope"].update(
            quiescent=None,
            members=[],
            coverage_gaps=["response-limit"],
            cooperative_lock_state="not-observed",
            external_client_race_possible=True,
        )
    if "components" in data:
        data["components"] = [
            {
                "vendor": row["vendor"],
                "component": row["component"],
                "comparison": "unknown",
                "reason": "response-limit",
            }
            for row in data["components"]
        ]
    result.update(status="unavailable", reason="response-limit", partial=True, truncated=True)


def _bound_inventory(result, cap):
    data = result["data"]
    metadata_compacted = False
    while _core._encoded(result) > cap and data["sessions"]:
        counts = {p["vendor"]: 0 for p in data["providers"]}
        for row in data["sessions"]:
            counts[row["vendor"]] += 1
        if max(counts.values()) <= 1 and not metadata_compacted:
            # Retain one row per nonempty provider when those rows fit; bulky
            # metadata must not evict a provider before explicit compression.
            data["providers"] = [
                {
                    "vendor": p["vendor"],
                    "complete": False,
                    "coverage_gaps": list(dict.fromkeys([*p["coverage_gaps"], "response-limit"])),
                }
                for p in data["providers"]
            ]
            data["complete"] = False
            data["coverage_gaps"].append({"reason": "response-limit"})
            result["partial"] = result["truncated"] = True
            metadata_compacted = True
            continue
        vendor = max(counts, key=counts.get)
        # Rows are newest first per provider; drop its oldest retained row.
        index = next(
            i
            for i in range(len(data["sessions"]) - 1, -1, -1)
            if data["sessions"][i]["vendor"] == vendor
        )
        removed = data["sessions"].pop(index)
        provider = next(p for p in data["providers"] if p["vendor"] == removed["vendor"])
        provider["complete"] = data["complete"] = False
        if "response-limit" not in provider["coverage_gaps"]:
            provider["coverage_gaps"].append("response-limit")
            data["coverage_gaps"].append({"vendor": provider["vendor"], "reason": "response-limit"})
        result["partial"] = result["truncated"] = True
    if _core._encoded(result) > cap:
        # Long local namespace paths must not erase the fact of missing coverage.
        data["complete"] = False
        data["coverage_gaps"].append({"reason": "response-limit"})
        data["providers"] = [
            {
                "vendor": p["vendor"],
                "complete": False,
                "coverage_gaps": list(dict.fromkeys([*p["coverage_gaps"], "response-limit"])),
            }
            for p in data["providers"]
        ]
        result["partial"] = result["truncated"] = True


if __name__ == "__main__":
    # Private subprocess boundary, never a caller-selected URL or executable.
    if (
        len(sys.argv) != 4
        or sys.argv[1] != "--release-fetch"
        or sys.argv[2] not in _core.RELEASE_SOURCES
    ):
        sys.exit(2)
    duration = float(sys.argv[3])
    if not math.isfinite(duration) or not 0 < duration <= 25:
        sys.exit(2)
    print(json.dumps(_release_http(sys.argv[2], duration), separators=(",", ":")))
