"""Offline tests for the Grok Build (`grok`) ACP provider, trust store, and Fenric bridge."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import stat
import sys
import tempfile
import time
import tomllib
import unittest
from unittest.mock import patch
import urllib.parse

PROJECT = Path(__file__).resolve().parents[1]
if str(PROJECT) not in sys.path:
    sys.path.insert(0, str(PROJECT))

import harness_api as api
import harness_core as core
import harness_grok as grok
import harness_runtime as h


FAKE_GROK = r"""#!/usr/bin/env python3
import json
import os
from pathlib import Path
import sys
import urllib.parse
import uuid

argv = sys.argv[1:]
grok_home = Path(os.environ.get("GROK_HOME", str(Path.home() / ".grok")))
grok_home.mkdir(parents=True, exist_ok=True)
(grok_home / "argv.json").write_text(json.dumps(argv))

if argv == ["--version"]:
    print("grok 1.0.122 (6601fc1d2a9d) [stable]")
    raise SystemExit(0)

if argv == ["update", "--help"]:
    print("Usage: grok update [OPTIONS]\nUpdate Grok CLI to the latest version.")
    raise SystemExit(0)

if argv != ["agent", "--no-leader", "stdio"]:
    sys.exit(2)

journal_path = grok_home / "native.jsonl"

def send(obj):
    sys.stdout.write(json.dumps(obj, separators=(",", ":")) + "\n")
    sys.stdout.flush()

def session_dir(cwd, sid):
    encoded = urllib.parse.quote(cwd, safe="-_.~")
    d = grok_home / "sessions" / encoded / sid
    d.mkdir(parents=True, exist_ok=True)
    return d

def config_options(model, effort):
    return [
        {
            "id": "model",
            "category": "model",
            "currentValue": model,
            "options": [
                {"value": "grok-4.7", "name": "Grok 4.7"},
                {"value": "grok-4.6", "name": "Grok 4.6"},
            ],
        },
        {
            "id": "reasoning_effort",
            "category": "thought_level",
            "currentValue": effort,
            "options": [
                {"value": "low", "name": "Low"},
                {"value": "medium", "name": "Medium"},
                {"value": "high", "name": "High"},
                {"value": "xhigh", "name": "Extra High"},
            ],
        },
    ]

state_file = grok_home / "mock_sessions.json"
def load_state():
    if state_file.exists():
        return json.loads(state_file.read_text())
    return {}

def save_state(st):
    state_file.write_text(json.dumps(st))

current_sid = None
current_cwd = None

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    msg = json.loads(line)
    with journal_path.open("a") as j:
        j.write(json.dumps(msg) + "\n")
    method = msg.get("method")
    req_id = msg.get("id")
    params = msg.get("params") or {}

    if method == "initialize":
        send({
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": 1,
                "agentCapabilities": {
                    "loadSession": True,
                    "sessionCapabilities": {"list": {}, "resume": {}, "close": {}},
                },
                "_meta": {
                    "agentVersion": "1.0.122",
                    "availableCommands": [
                        {"name": "compact", "description": "Compact context"},
                        {"name": "context", "description": "Show context"},
                    ],
                },
            },
        })
    elif method == "session/new":
        sid = str(uuid.uuid4())
        cwd = params["cwd"]
        current_sid, current_cwd = sid, cwd
        st = load_state()
        st[sid] = {
            "cwd": cwd,
            "model": "grok-4.7",
            "effort": "high",
            "title": None,
            "compactions": 0,
            "turns": 0,
        }
        save_state(st)
        sdir = session_dir(cwd, sid)
        (sdir / "summary.json").write_text(json.dumps({
            "info": {"id": sid, "cwd": cwd},
            "current_model_id": "grok-4.7",
            "reasoning_effort": "high",
            "generated_title": None,
            "updated_at": "2027-01-01T12:00:00Z",
        }))
        (sdir / "signals.json").write_text(json.dumps({
            "contextTokensUsed": 1200,
            "contextWindowTokens": 500000,
            "compactionCount": 0,
            "turnCount": 0,
        }))
        send({
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "sessionId": sid,
                "modes": None,
                "configOptions": config_options("grok-4.7", "high"),
            },
        })
    elif method == "session/resume":
        sid = params["sessionId"]
        cwd = params["cwd"]
        current_sid, current_cwd = sid, cwd
        st = load_state()
        row = st.get(sid)
        if row is None:
            send({"jsonrpc": "2.0", "id": req_id, "error": {"code": -32001, "message": "unknown"}})
            continue
        send({
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "sessionId": sid,
                "modes": None,
                "configOptions": config_options(row["model"], row["effort"]),
            },
        })
    elif method == "session/list":
        st = load_state()
        rows = [
            {
                "sessionId": sid,
                "cwd": row["cwd"],
                "title": row["title"],
                "updatedAt": "2027-01-01T12:00:00Z",
            }
            for sid, row in st.items()
        ]
        send({"jsonrpc": "2.0", "id": req_id, "result": {"sessions": rows, "nextCursor": None}})
    elif method == "session/set_config_option":
        sid = params["sessionId"]
        cid = params["configId"]
        val = params["value"]
        st = load_state()
        row = st[sid]
        if cid == "model":
            row["model"] = val
        elif cid == "reasoning_effort":
            row["effort"] = val
        save_state(st)
        send({
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {"configOptions": config_options(row["model"], row["effort"])},
        })
    elif method == "_x.ai/session/rename":
        sid = params["sessionId"]
        st = load_state()
        st[sid]["title"] = params["title"]
        save_state(st)
        send({"jsonrpc": "2.0", "id": req_id, "result": {"success": True}})
    elif method == "_x.ai/session/info":
        sid = params["sessionId"]
        st = load_state()
        row = st[sid]
        send({
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "result": {
                    "sessionId": sid,
                    "cwd": row["cwd"],
                    "model": row["model"],
                    "modelFingerprint": "fp-1",
                    "turns": row["turns"],
                    "context": {
                        "used": 4200,
                        "total": 500000,
                        "compactionCount": row["compactions"],
                        "usagePct": 0.84,
                    },
                }
            },
        })
    elif method == "session/prompt":
        sid = params["sessionId"]
        prompt_text = params["prompt"][0]["text"]
        st = load_state()
        row = st[sid]
        sdir = session_dir(row["cwd"], sid)
        user_event = {
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "sessionId": sid,
                "update": {
                    "sessionUpdate": "user_message_chunk",
                    "content": {"type": "text", "text": prompt_text},
                    "_meta": {"promptId": "p-" + str(req_id), "modelId": row["model"]},
                },
            },
        }
        with (sdir / "updates.jsonl").open("a") as u:
            u.write(json.dumps(user_event) + "\n")
        send(user_event)
        if prompt_text == "/compact":
            row["compactions"] += 1
            save_state(st)
            cp_event = {
                "jsonrpc": "2.0",
                "method": "_x.ai/session/update",
                "params": {
                    "sessionId": sid,
                    "update": {
                        "sessionUpdate": "compaction_checkpoint",
                        "checkpoint_id": str(uuid.uuid4()),
                        "auto_compact_completed": True,
                    },
                },
            }
            with (sdir / "updates.jsonl").open("a") as u:
                u.write(json.dumps(cp_event) + "\n")
            send(cp_event)
        else:
            row["turns"] += 1
            save_state(st)
            with (sdir / "chat_history.jsonl").open("a") as ch:
                ch.write(json.dumps({
                    "role": "assistant",
                    "model_id": row["model"] + "-build",
                    "reasoning_effort": row["effort"],
                    "timestamp": "2027-01-01T12:05:00Z",
                }) + "\n")
        (sdir / "signals.json").write_text(json.dumps({
            "contextTokensUsed": 4200,
            "contextWindowTokens": 500000,
            "compactionCount": row["compactions"],
            "turnCount": row["turns"],
        }))
        send({
            "jsonrpc": "2.0",
            "method": "_x.ai/session/update",
            "params": {
                "sessionId": sid,
                "update": {
                    "sessionUpdate": "turn_completed",
                    "stop_reason": "end_turn",
                    "usage": {"contextTokensUsed": 4200, "contextWindowTokens": 500000},
                },
            },
        })
        if prompt_text == "__emit_skills_reload__":
            send({"jsonrpc": "2.0", "id": "skills-reload", "result": {"result": {"reloaded": 1}}})
        elif prompt_text == "__emit_uncorrelated__":
            send({"jsonrpc": "2.0", "id": "bogus-99", "result": {"unexpected": True}})
        send({"jsonrpc": "2.0", "id": req_id, "result": {"stopReason": "end_turn"}})
    elif method == "session/cancel":
        pass
    elif method == "session/close":
        send({"jsonrpc": "2.0", "id": req_id, "result": {"_meta": {"x.ai/closeOutcome": "closed"}}})
        break
"""


class GrokTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="hg-", dir="/tmp")).resolve()
        self.home = self.tmp / "grok-home"
        self.home.mkdir(mode=0o700)
        self.state_dir = self.tmp / "state"
        self.state_dir.mkdir(mode=0o700)
        self.cwd = self.tmp / "workspace"
        self.cwd.mkdir(mode=0o755)
        self.binary = self.tmp / "fake-grok"
        self.binary.write_text(FAKE_GROK)
        self.binary.chmod(0o700)
        self.env_patch = patch.dict(
            os.environ,
            {
                "HARNESS_GROK_BIN": str(self.binary),
                "HARNESS_GROK_HOME": str(self.home),
                "HARNESS_STATE_DIR": str(self.state_dir),
            },
        )
        self.env_patch.start()
        self.ns = grok.Namespace.selected()

    def tearDown(self):
        self.env_patch.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def call(self, request):
        return api.handle_request(request, h)

    def request(self, sid, op, **fields):
        return self.call(
            {
                "protocol": "harness.v1",
                "operation": op,
                "target": {"vendor": "grok", "session_id": sid},
                **fields,
            }
        )

    def wait_idle(self, sid, timeout=5.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            obs = self.request(sid, "activity")
            if obs["data"].get("activity", {}).get("state") == "idle":
                return obs
            time.sleep(0.03)
        self.fail(f"session {sid} did not become idle")

    def test_grok_acp_lifecycle_controls_and_fenric_bridge(self):
        # 1. Create worker (auto-provisions trusted_folders.toml, renames natively, delivers prompt).
        created = self.call(
            {
                "protocol": "harness.v1",
                "operation": "create",
                "target": {"vendor": "grok"},
                "cwd": str(self.cwd),
                "managed_directory": str(self.cwd),
                "model": "grok-4.6",
                "effort": "low",
                "name": "grok-alpha",
                "correlation": "create-corr-1",
                "prompt": "hello grok",
            }
        )
        self.assertEqual(created["status"], "ok", created)
        sid = created["data"]["creation"]["session_id"]
        self.assertTrue(sid)
        self.assertEqual(created["data"]["creation"]["name"], "grok-alpha")
        self.assertEqual(created["data"]["creation"]["native_settings"]["model"], "grok-4.6")
        self.assertEqual(created["data"]["creation"]["native_settings"]["effort"], "low")
        # Verify CLI spawned with exact --no-leader flag.
        argv = json.loads((self.home / "argv.json").read_text())
        self.assertEqual(argv, ["agent", "--no-leader", "stdio"])
        # Verify trusted_folders.toml written atomically with mode 0600.
        trust_doc = tomllib.loads((self.home / "trusted_folders.toml").read_text())
        self.assertTrue(trust_doc["folders"][str(self.cwd)]["trusted"])
        self.assertEqual(stat.S_IMODE((self.home / "trusted_folders.toml").lstat().st_mode), 0o600)

        try:
            self.wait_idle(sid)

            # 2. Idempotent create replay returns same session without spawning twice.
            replayed = self.call(
                {
                    "protocol": "harness.v1",
                    "operation": "create",
                    "target": {"vendor": "grok"},
                    "cwd": str(self.cwd),
                    "managed_directory": str(self.cwd),
                    "model": "grok-4.6",
                    "effort": "low",
                    "name": "grok-alpha",
                    "correlation": "create-corr-1",
                    "prompt": "hello grok",
                }
            )
            self.assertEqual(replayed["data"]["creation"]["session_id"], sid)
            self.assertTrue(replayed["data"]["creation"]["reconciled"])

            # 3. Deliver + confirmed native receipt (grok-user-request-v1).
            delivered = self.request(sid, "deliver", prompt="second prompt", correlation="del-1")
            self.assertEqual(delivered["status"], "ok", delivered)
            self.wait_idle(sid)
            rec = self.request(sid, "reconcile", prompt="second prompt", correlation="del-1")
            self.assertEqual(rec["dispatch"], "confirmed", rec)
            self.assertEqual(rec["evidence"][0]["payload_transform"], "grok-user-request-v1")

            # 3b. Unsolicited "skills-reload" watcher response does not abort an active turn.
            reload_del = self.request(
                sid, "deliver", prompt="__emit_skills_reload__", correlation="del-skills-reload"
            )
            self.assertEqual(reload_del["status"], "ok", reload_del)
            self.wait_idle(sid)
            trace_ok = self.request(sid, "trace")
            self.assertIsNone(trace_ok["data"]["failure_reason"])
            self.assertTrue(
                any(
                    ev.get("message", {}).get("id") == "skills-reload"
                    for ev in trace_ok["data"]["events"]
                ),
                trace_ok["data"]["events"],
            )

            # 4. Native rename (_x.ai/session/rename) and no-op rename.
            renamed = self.request(sid, "rename", name="grok-beta")
            self.assertEqual(renamed["status"], "ok", renamed)
            self.assertEqual(renamed["data"]["rename"]["observed_name"], "grok-beta")
            self.assertFalse(renamed["data"]["rename"]["no_op"])
            self.assertTrue(renamed["data"]["rename"]["association_preserved"])
            noop_rename = self.request(sid, "rename", name="grok-beta")
            self.assertTrue(noop_rename["data"]["rename"]["no_op"])
            self.assertTrue(noop_rename["data"]["rename"]["association_preserved"])

            # 5. settings_read (with inference_model/inference_effort) + settings_update.
            sread = self.request(sid, "settings_read")
            self.assertEqual(sread["status"], "ok", sread)
            self.assertEqual(sread["data"]["settings"]["model"], "grok-4.6")
            self.assertEqual(sread["data"]["settings"]["effort"], "low")
            self.assertEqual(sread["data"]["settings"]["inference_model"], "grok-4.6-build")
            self.assertEqual(sread["data"]["settings"]["inference_effort"], "low")

            supd = self.request(sid, "settings_update", model="grok-4.7", effort="xhigh")
            self.assertEqual(supd["status"], "ok", supd)
            sread2 = self.request(sid, "settings_read")
            self.assertEqual(sread2["data"]["settings"]["model"], "grok-4.7")
            self.assertEqual(sread2["data"]["settings"]["effort"], "xhigh")

            # 6. context_usage (live _x.ai/session/info) + compact + compact_status.
            ctx = self.request(sid, "context_usage")
            self.assertEqual(ctx["status"], "ok", ctx)
            self.assertEqual(ctx["data"]["context"]["used_tokens"], 4200)
            self.assertEqual(ctx["data"]["context"]["capacity_tokens"], 500000)

            comp = self.request(sid, "compact", correlation="cmp-1")
            self.assertIn(comp["status"], {"ok", "uncertain"}, comp)
            self.wait_idle(sid)
            bid = comp["data"]["compaction"]["boundary_id"]
            cstatus = self.request(sid, "compact_status", compaction={"boundary_id": bid})
            self.assertEqual(cstatus["status"], "ok", cstatus)
            self.assertEqual(cstatus["data"]["compaction"]["terminal"], "completed")

            # 7. sessions listing merges native session/list with managed records.
            listed = self.call(
                {"protocol": "harness.v1", "operation": "sessions", "target": {"vendor": "grok"}}
            )
            self.assertEqual(listed["status"], "ok", listed)
            row = next(r for r in listed["data"]["sessions"] if r["session_id"] == sid)
            self.assertTrue(row["managed"])
            self.assertEqual(row["name"], "grok-beta")

            # 8. Stop + offline context_usage fallback + clean revival on deliver.
            stopped = self.request(sid, "stop")
            self.assertEqual(stopped["status"], "ok", stopped)
            self.assertEqual(stopped["cleanup"], "ok")
            ctx_offline = self.request(sid, "context_usage")
            self.assertEqual(ctx_offline["status"], "ok", ctx_offline)
            self.assertEqual(ctx_offline["data"]["context"]["used_tokens"], 4200)

            # Revival works cleanly when provenance verification passes for mock binary.
            with patch.object(
                core,
                "verify_executable_provenance",
                return_value={
                    "path": str(self.binary.resolve()),
                    "sha256": grok.file_sha256(self.binary),
                    "provenance": {"scheme": "mock"},
                },
            ):
                revived = self.request(sid, "deliver", prompt="after stop", correlation="del-2")
            self.assertEqual(revived["status"], "ok", revived)
            self.assertEqual(revived["data"]["lifecycle"]["resume"]["outcome"], "confirmed")
            self.wait_idle(sid)

            # 9. GrokACP permission one-shot enforcement + FenricBridge via shared fenric.json fallback.
            child = grok.GrokACP(self.ns, str(self.cwd))
            try:
                child.session_id = sid
                perm_req = {
                    "jsonrpc": "2.0",
                    "id": 0,
                    "method": "session/request_permission",
                    "params": {
                        "sessionId": sid,
                        "toolCall": {
                            "toolCallId": "grok-tc-1",
                            "kind": "execute",
                            "title": "Run shell command",
                            "rawInput": {"command": "git status"},
                            "_meta": {"x.ai/tool": {"name": "shell", "risk": "external"}},
                        },
                        "options": [
                            {
                                "optionId": "always-allow",
                                "name": "Always allow",
                                "kind": "allow_always",
                            },
                            {"optionId": "allow-once", "name": "Allow once", "kind": "allow_once"},
                            {
                                "optionId": "reject-once",
                                "name": "Reject once",
                                "kind": "reject_once",
                            },
                            {
                                "optionId": "reject-always",
                                "name": "Always reject",
                                "kind": "reject_always",
                            },
                        ],
                    },
                }
                child.permission(perm_req)
                pobs = child.permission_observation("gen-g1")
                self.assertEqual(pobs["schema"], "harness.grok-permissions.v1")
                self.assertEqual(
                    pobs["requests"][0]["tool_meta"], {"name": "shell", "risk": "external"}
                )
                with self.assertRaisesRegex(grok.Unavailable, "grok-permission-option-unavailable"):
                    child.resolve_permission(
                        0, pobs["requests"][0]["request_sha256"], "always-allow"
                    )
                with self.assertRaisesRegex(grok.Unavailable, "grok-permission-option-unavailable"):
                    child.resolve_permission(
                        0, pobs["requests"][0]["request_sha256"], "reject-always"
                    )

                # Shared <HARNESS_STATE_DIR>/fenric.json fallback (no grok-fenric.json present).
                fake_fenric = self.tmp / "fake_fenric.py"
                captured_req_path = self.tmp / "fenric_req.json"
                fake_fenric.write_text(
                    "import json, os, socket, struct, sys, time\n"
                    "fd = int(sys.argv[-1])\n"
                    "sock = socket.fromfd(fd, socket.AF_UNIX, socket.SOCK_STREAM)\n"
                    "def rd():\n"
                    "    n = struct.unpack('>I', sock.recv(4))[0]\n"
                    "    b = bytearray()\n"
                    "    while len(b) < n:\n"
                    "        b.extend(sock.recv(n - len(b)))\n"
                    "    return json.loads(b.decode())\n"
                    "def wr(v):\n"
                    "    d = json.dumps(v, sort_keys=True, separators=(',', ':')).encode()\n"
                    "    sock.sendall(struct.pack('>I', len(d)) + d)\n"
                    "req = rd()\n"
                    f"open({str(captured_req_path)!r}, 'w').write(json.dumps(req))\n"
                    "ctx = req['context']\n"
                    "wr({'type': 'availability', 'interaction_id': ctx['interaction_id'], "
                    "'transport': req['transport'], 'surface': 'remote', 'state': 'available', "
                    "'protected_capability': 'https://fenric.tail.ts.net/d/grok-token'})\n"
                    "time.sleep(0.1)\n"
                    "wr({'type': 'response', 'response': {'protocol': 'fenric.operator-response.v1', "
                    "'interaction_id': ctx['interaction_id'], 'decision_digest': req['decision_digest'], "
                    "'transport': req['transport'], 'expires_at_ms': ctx['expires_at_ms'], "
                    "'settlement_id': 'settle-g1', 'collection': 'answered', 'answer': 'allow-once', "
                    "'observation': {**ctx['expected_observations'][0], 'observation_id': 'obs-g1', "
                    "'observed_at_ms': int(time.time() * 1000), 'policy_ref': ctx['principal_policy']}, "
                    "'effect': {'outcome': 'not_applicable', 'destination': None, 'filled': [], "
                    "'skipped': [], 'detail': 'none', 'destination_confirmed': False}}})\n"
                    "rd(); rd()\n"
                    "wr({'type': 'terminal', 'interaction_id': ctx['interaction_id'], "
                    "'transport': req['transport'], 'state': 'closed'})\n"
                )
                wrapper = self.tmp / "fenric-python"
                wrapper.write_text(
                    f"#!{sys.executable}\n"
                    f"import os, sys\n"
                    f"os.execv({sys.executable!r}, [{sys.executable!r}, {str(fake_fenric)!r}, *sys.argv[1:]])\n"
                )
                wrapper.chmod(0o700)
                shared_cfg = self.state_dir / "fenric.json"
                shared_cfg.write_text(
                    json.dumps(
                        {
                            "schema": "harness.fenric.v1",
                            "python": str(wrapper),
                            "host_label": "MAIN",
                            "expected_remote_login": "wolf@example.com",
                            "principal_policy": "owner-policy-v1",
                        }
                    )
                )
                shared_cfg.chmod(0o600)
                with patch.object(child, "write") as written:
                    bridge = grok.FenricBridge(vendor="grok")
                    bridge.sync(child, "gen-g1", "workspace")
                    seen_url = None
                    deadline = time.monotonic() + 5
                    while time.monotonic() < deadline and 0 in child.permissions:
                        bridge.sync(child, "gen-g1", "workspace")
                        obs_now = child.permission_observation("gen-g1", fenric=bridge)
                        if obs_now["resolution"] == "external-operator-channel":
                            seen_url = obs_now["requests"][0]["availability"]["url"]
                        time.sleep(0.02)
                    bridge.close_all()
                self.assertEqual(seen_url, "https://fenric.tail.ts.net/d/grok-token")
                self.assertNotIn(0, child.permissions)
                self.assertEqual(
                    written.call_args.args[0]["result"]["outcome"],
                    {"outcome": "selected", "optionId": "allow-once"},
                )
                sent_req = json.loads(captured_req_path.read_text())
                self.assertEqual(sent_req["context"]["native"]["harness"], "grok")
                self.assertEqual(sent_req["context"]["native"]["route"], "grok.permission")
                self.assertEqual(
                    sent_req["context"]["presentation"]["mapping"], "fenric.grok-permission.v1"
                )
                self.assertEqual(sent_req["context"]["choices"], ["allow-once", "reject-once"])
                self.assertEqual(
                    sent_req["context"]["expires_at_ms"] - sent_req["context"]["issued_at_ms"],
                    1_800_000,
                )
                self.assertIn("Grok Build", sent_req["context"]["presentation"]["spec"]["message"])
                self.assertNotIn("rawInput", sent_req["context"]["presentation"]["spec"]["message"])
                self.assertIn(
                    "Tool metadata:", sent_req["context"]["presentation"]["spec"]["details"]
                )
                self.assertEqual(
                    sent_req["context"]["presentation"]["spec"]["details_label"],
                    "Details — exact command and action data",
                )
                self.assertEqual(
                    [
                        opt["label"]
                        for opt in sent_req["context"]["presentation"]["spec"]["questions"][0][
                            "options"
                        ]
                    ],
                    ["Allow once", "Reject once"],
                )
            finally:
                child.close()

            # 10. Idle/closed-only attach execs `grok --resume <UUID>`.
            self.assertEqual(self.request(sid, "stop")["cleanup"], "ok")
            with (
                patch.object(sys.stdin, "isatty", return_value=True),
                patch.object(sys.stdout, "isatty", return_value=True),
                patch.object(os, "chdir") as chdir,
                patch.object(os, "execvpe") as execvpe,
            ):
                grok.attach_session(sid, api.Budget(5))
            chdir.assert_called_once_with(str(self.cwd))
            self.assertEqual(execvpe.call_args.args[1][1:], ["--resume", sid])

            # 11. Genuinely uncorrelated response records diagnostic metadata in trace,
            #     and stop succeeds idempotently once the failed frontend finishes cleanup.
            with patch.object(
                core,
                "verify_executable_provenance",
                return_value={
                    "path": str(self.binary.resolve()),
                    "sha256": grok.file_sha256(self.binary),
                    "provenance": {"scheme": "mock"},
                },
            ):
                self.request(
                    sid, "deliver", prompt="__emit_uncorrelated__", correlation="del-uncorr"
                )
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                rec_failed = grok.load(self.ns, sid)
                if rec_failed["frontend"] == "failed" and rec_failed["cleanup"] == "completed":
                    break
                time.sleep(0.03)
            rec_failed = grok.load(self.ns, sid)
            self.assertEqual(rec_failed["frontend"], "failed")
            self.assertEqual(rec_failed["cleanup"], "completed")
            trace_fail = self.request(sid, "trace")
            self.assertEqual(
                trace_fail["data"]["failure_reason"], "grok-uncorrelated-native-response"
            )
            uncorr = trace_fail["data"].get("uncorrelated_response")
            self.assertIsInstance(uncorr, dict)
            self.assertEqual(uncorr["received_id"], "bogus-99")
            self.assertTrue(uncorr["has_result"])
            self.assertFalse(uncorr["has_error"])
            self.assertTrue(uncorr["pending_ids"])
            stopped_failed = self.request(sid, "stop")
            self.assertEqual(stopped_failed["status"], "ok", stopped_failed)
            self.assertEqual(stopped_failed["cleanup"], "not_needed")
        finally:
            self.request(sid, "stop")

    def test_grok_trust_release_check_inventory_and_update(self):
        # 1. Folder trust preserves existing unrelated entries and refuses protected scopes.
        other = self.tmp / "other-project"
        other.mkdir()
        (self.home / "trusted_folders.toml").write_text(
            f"[folders.{json.dumps(str(other))}]\ntrusted = true\ndecided_at = 1700000000\n"
        )
        (self.home / "trusted_folders.toml").chmod(0o600)
        plan_res = self.call(
            {
                "protocol": "harness.v1",
                "operation": "worker_trust",
                "target": {"vendor": "grok"},
                "cwd": str(self.cwd),
                "managed_directory": str(self.cwd),
                "dry_run": True,
            }
        )
        self.assertEqual(plan_res["status"], "ok", plan_res)
        plan = plan_res["data"]["plan"]
        self.assertEqual(plan["schema"], "harness.grok-trust-plan.v1")
        self.assertFalse(plan["before"])
        self.assertTrue(plan["changed"])

        applied = self.call(
            {
                "protocol": "harness.v1",
                "operation": "worker_trust",
                "target": {"vendor": "grok"},
                "cwd": str(self.cwd),
                "managed_directory": str(self.cwd),
                "dry_run": False,
                "correlation": "trust-corr-1",
                "expected_plan_sha256": plan["plan_sha256"],
            }
        )
        self.assertEqual(applied["status"], "ok", applied)
        doc = tomllib.loads((self.home / "trusted_folders.toml").read_text())
        self.assertTrue(doc["folders"][str(other)]["trusted"])
        self.assertTrue(doc["folders"][str(self.cwd)]["trusted"])

        # Protected scope ($HOME) must refuse.
        home_refused = self.call(
            {
                "protocol": "harness.v1",
                "operation": "worker_trust",
                "target": {"vendor": "grok"},
                "cwd": str(Path.home().resolve()),
                "managed_directory": str(Path.home().resolve()),
                "dry_run": True,
            }
        )
        self.assertEqual(home_refused["status"], "unavailable")
        self.assertEqual(home_refused["reason"], "trust-protected-scope")

        # 2. release_check parses vendor-text-version and compares against `grok --version`.
        with patch.object(
            api.maintenance,
            "_fetch_release",
            return_value={
                "release": {"tag": "1.0.123", "version": "1.0.123", "published_at": None},
                "reason": None,
                "cleanup": "ok",
            },
        ):
            rel = self.call(
                {
                    "protocol": "harness.v1",
                    "operation": "release_check",
                    "target": {"vendor": "grok"},
                    "components": ["cli"],
                }
            )
        self.assertEqual(rel["status"], "ok", rel)
        row = rel["data"]["components"][0]
        self.assertEqual(row["distribution"], "vendor-text-version")
        self.assertEqual(row["comparison"], "older")
        self.assertEqual(row["release"]["version"], "1.0.123")
        # Plain-text parser validates strict semver only.
        self.assertEqual(
            api.maintenance._release_document("grok", "1.0.122\n")["version"], "1.0.122"
        )
        with self.assertRaises(ValueError):
            api.maintenance._release_document("grok", "v1.0.122-beta\n")

        # 3. Inventory: explicit grok reports grok CLI; omitted target keeps (claude, codex) only.
        inv_grok = self.call(
            {"protocol": "harness.v1", "operation": "inventory", "target": {"vendor": "grok"}}
        )
        self.assertEqual([p["vendor"] for p in inv_grok["data"]["providers"]], ["grok"])
        self.assertIn("1.0.122", inv_grok["data"]["providers"][0]["installed_cli"]["version"])

        # 4. Update dry-run plans CLI and refuses daemon.
        upd_cli = self.call(
            {
                "protocol": "harness.v1",
                "operation": "update",
                "target": {"vendor": "grok"},
                "components": ["cli"],
                "dry_run": True,
            }
        )
        self.assertEqual(upd_cli["status"], "ok", upd_cli)
        self.assertEqual(upd_cli["data"]["update"]["rows"][0]["outcome"], "planned")

        upd_daemon = self.call(
            {
                "protocol": "harness.v1",
                "operation": "update",
                "target": {"vendor": "grok"},
                "components": ["daemon"],
                "dry_run": True,
            }
        )
        self.assertEqual(upd_daemon["status"], "unavailable")
        self.assertEqual(
            upd_daemon["data"]["update"]["rows"][0]["reason"], "grok-daemon-update-unsupported"
        )

        # 5. Permission posture gives Grok configs precedence over Claude settings,
        #    while still falling back to Claude when Grok configs omit permission_mode.
        (self.home / "config.toml").write_text(
            '[ui]\npermission_mode = "default"\n\n'
            '[permission]\nallow = ["Bash", "Read"]\nask = ["Bash(sudo*)"]\n'
        )
        (self.home / "config.toml").chmod(0o600)
        claude_dir = self.home.parent / ".claude"
        claude_dir.mkdir(exist_ok=True)
        (claude_dir / "settings.json").write_text(
            json.dumps({"permissions": {"defaultMode": "auto", "allow": ["mcp__demo"]}})
        )
        (claude_dir / "settings.json").chmod(0o600)
        ns = grok.Namespace(self.home)
        posture = grok.read_permission_posture(ns, str(self.cwd))
        self.assertEqual(posture["permission_mode"], "default")
        self.assertEqual(posture["permission_mode_source"], str(self.home / "config.toml"))
        self.assertEqual(
            posture["precedence_order"],
            [
                "grok-project-config",
                "grok-user-config",
                "claude-project-local-settings",
                "claude-project-settings",
                "claude-user-settings",
            ],
        )
        self.assertEqual(posture["allow_rule_count"], 3)
        self.assertEqual(posture["ask_rule_count"], 1)
        self.assertEqual(posture["deny_rule_count"], 0)
        self.assertEqual(
            [row["kind"] for row in posture["rule_sources"]],
            ["grok-user-config", "claude-user-settings"],
        )
        # Project Grok config overrides user Grok config.
        (self.cwd / ".grok").mkdir(exist_ok=True)
        (self.cwd / ".grok" / "config.toml").write_text('[ui]\npermission_mode = "acceptEdits"\n')
        (self.cwd / ".grok" / "config.toml").chmod(0o600)
        posture_proj = grok.read_permission_posture(ns, str(self.cwd))
        self.assertEqual(posture_proj["permission_mode"], "acceptEdits")
        self.assertEqual(
            posture_proj["permission_mode_source"], str(self.cwd / ".grok" / "config.toml")
        )
        # Without Grok permission_mode, Claude defaultMode acts as fallback.
        (self.cwd / ".grok" / "config.toml").unlink()
        (self.home / "config.toml").write_text('[permission]\nallow = ["Bash"]\n')
        posture_fallback = grok.read_permission_posture(ns, str(self.cwd))
        self.assertEqual(posture_fallback["permission_mode"], "auto")
        self.assertEqual(
            posture_fallback["permission_mode_source"], str(claude_dir / "settings.json")
        )

        # 6. Misleading vendor option label on allow_once normalizes to "Allow once",
        #    and raw JSON stays inside collapsed details rather than the main summary.
        import harness_agy_acp as agy_acp

        class _FakeChild:
            session_id = "019d0000-0000-7000-8000-000000000099"
            permissions = {
                0: {
                    "callback": {
                        "sessionId": "019d0000-0000-7000-8000-000000000099",
                        "toolCall": {
                            "toolCallId": "tc-1",
                            "title": "Run shell command",
                            "kind": "execute",
                            "rawInput": {
                                "command": "git status\ngit log -n 5",
                                "description": "Inspect git repository status",
                            },
                            "_meta": {
                                "x.ai/tool": {
                                    "tool_name": "run_terminal_command",
                                    "read_only": False,
                                }
                            },
                        },
                        "options": [
                            {
                                "optionId": "allow-once",
                                "name": "Yes, and don't ask again for bash commands",
                                "kind": "allow_once",
                            },
                            {
                                "optionId": "allow-always",
                                "name": "Always allow",
                                "kind": "allow_always",
                            },
                            {
                                "optionId": "reject-once",
                                "name": "No",
                                "kind": "reject_once",
                            },
                        ],
                    },
                    "action": {
                        "toolCallId": "tc-1",
                        "title": "Run shell command",
                        "kind": "execute",
                        "rawInput": {
                            "command": "git status\ngit log -n 5",
                            "description": "Inspect git repository status",
                        },
                    },
                }
            }
            _permission_rpcs = {
                0: {
                    "jsonrpc": "2.0",
                    "id": 0,
                    "method": "session/request_permission",
                    "params": permissions[0]["callback"],
                }
            }

        cfg = {
            "lifetime_ms": 1_800_000,
            "allow_local_surface": True,
            "expected_remote_login": "operator@example.com",
            "principal_policy": "owner-policy-v1",
        }
        req = agy_acp._fenric_build_permission_request(
            _FakeChild(), 0, "gen-1", cfg, "demo", vendor="grok"
        )
        spec = req["context"]["presentation"]["spec"]
        self.assertIn("Summary: Inspect git repository status", spec["message"])
        self.assertIn("(full command in Details below)", spec["message"])
        self.assertNotIn("rawInput", spec["message"])
        self.assertNotIn("don't ask again", spec["message"])
        self.assertIn("git status\ngit log -n 5", spec["details"])
        self.assertIn("Tool metadata:", spec["details"])
        self.assertEqual(
            [opt["label"] for opt in spec["questions"][0]["options"]],
            ["Allow once", "Reject once"],
        )

        # 7. Grok unified binary compatibility: version parsing, strict codesign identifier,
        #    owned downloads replacement matching, and agent-host storage fallbacks.
        self.assertEqual(
            core.parse_provider_version(
                "grok", "grok 2.0.31 (6601fc1d2a9d, public 1.0.122) [unified]"
            ),
            (2, 0, 31),
        )
        self.assertEqual(core.version_upgrade_allowed("grok", "1.0.122", "2.0.31"), (True, "ok"))
        self.assertEqual(
            core.version_upgrade_allowed("grok", "2.0.31", "1.0.122"),
            (False, "executable-version-downgrade"),
        )
        base_prov = {
            "scheme": "macos-codesign-v1",
            "team_id": "5Y6N3AJ54S",
            "authorities": list(core.PROVIDER_EXECUTABLE_SPECS["grok"]["authorities"]),
            "cdhash": "a" * 40,
            "hardened_runtime": True,
        }
        self.assertTrue(
            core._validate_provenance_object("grok", {**base_prov, "identifier": "xai-grok-pager"})
        )
        self.assertTrue(
            core._validate_provenance_object(
                "grok", {**base_prov, "identifier": "agent-host-2.0.31-macos-aarch64"}
            )
        )
        self.assertFalse(
            core._validate_provenance_object("grok", {**base_prov, "identifier": "agent-host-evil"})
        )
        dl = self.home / "downloads"
        dl.mkdir(mode=0o755)
        old_bin = dl / "grok-macos-aarch64"
        new_bin = dl / "agent-host-2.0.31-macos-aarch64"
        old_bin.write_bytes(b"old")
        new_bin.write_bytes(b"new")
        outside = self.tmp / "agent-host-2.0.31-macos-aarch64"
        outside.write_bytes(b"out")
        self.assertTrue(core._replacement_location_matches("grok", {str(old_bin)}, new_bin))
        self.assertFalse(core._replacement_location_matches("grok", {str(old_bin)}, outside))
        self.assertEqual(core._read_only_candidate_version("grok", new_bin), "2.0.31")

        # Unified agent-host session storage & prompt_history.jsonl receipt verification.
        ah_sid = "1e987640-bbb8-4a3c-bf0d-e2cab60a082b"
        ah_cwd = self.tmp / "unified-ws"
        ah_cwd.mkdir()
        ah_dir = self.home / "agent-host" / "sessions" / ah_sid
        ah_dir.mkdir(parents=True)
        (ah_dir / "meta.json").write_text(json.dumps({"sessionId": ah_sid, "title": "u-test"}))
        (ah_dir / "usage.json").write_text(
            json.dumps(
                {
                    "updatedAt": "2027-01-02T08:24:09+00:00",
                    "session": {
                        "inputTokens": 20244,
                        "turnCount": 2,
                        "primaryModelId": "grok-4.7",
                    },
                }
            )
        )
        (ah_dir / "grok-session-tally").write_text(json.dumps({"toolCalls": 1, "compactions": 1}))
        (ah_dir / "grok-session-effort").write_text("grok-4.7\nlow\n")
        self.assertEqual(grok.read_summary(ns, str(ah_cwd), ah_sid)["title"], "u-test")
        sigs = grok.read_signals(ns, str(ah_cwd), ah_sid)
        self.assertEqual(sigs["contextTokensUsed"], 20244)
        self.assertEqual(sigs["compactionCount"], 1)
        self.assertEqual(
            grok.read_latest_inference(ns, str(ah_cwd), ah_sid),
            ("grok-4.7", "low", "2027-01-02T08:24:09+00:00"),
        )
        boundary = grok.input_boundary(ns, str(ah_cwd), ah_sid)
        self.assertTrue(boundary["prompt_history"]["absent"])
        encoded_ah = urllib.parse.quote(str(ah_cwd), safe="-_.~")
        ph_dir = self.home / "sessions" / encoded_ah
        ph_dir.mkdir(parents=True, exist_ok=True)
        ph_file = ph_dir / "prompt_history.jsonl"
        ph_file.write_text(
            json.dumps(
                {
                    "timestamp": "2027-01-02T08:24:04Z",
                    "session_id": ah_sid,
                    "prompt": "unified hello",
                    "is_bash": False,
                }
            )
            + "\n"
        )
        rec_stub = {
            "attempts": [
                {
                    "prompt_sha256": grok._store.hashlib.sha256(b"unified hello").hexdigest(),
                    "state": "possible",
                    "correlation": "u-corr-1",
                    "native_boundary": boundary,
                }
            ]
        }
        ev = grok.input_evidence(
            ns,
            str(ah_cwd),
            ah_sid,
            rec_stub,
            {"prompt": "unified hello", "correlation": "u-corr-1"},
        )
        self.assertEqual(len(ev), 1)
        self.assertEqual(ev[0]["source"], "vendor-prompt-history")
        self.assertEqual(ev[0]["payload_transform"], "grok-user-request-v1")

        # 8. process_tree accepts owned descendant sub-process-groups (as spawned by unified
        #    agent-host) while failing closed if a descendant shares an unrelated process group.
        import subprocess
        import types

        fake_acp = object.__new__(grok.GrokACP)
        fake_acp.process = types.SimpleNamespace(pid=100)
        ps_owned_subgroup = (
            "  100    50   100 Fri Jan  2 01:00:00 2027 agent-host\n"
            "  101   100   101 Fri Jan  2 01:00:01 2027 /bin/sh\n"
            "  102   101   101 Fri Jan  2 01:00:01 2027 node\n"
        )
        with patch.object(
            subprocess,
            "run",
            return_value=types.SimpleNamespace(stdout=ps_owned_subgroup, returncode=0),
        ):
            members, safe = fake_acp.process_tree()
        self.assertTrue(safe)
        self.assertEqual(set(members), {100, 101, 102})

        ps_foreign_group = (
            "   50     1    50 Fri Jan  2 00:59:00 2027 unrelated\n"
            "  100    50   100 Fri Jan  2 01:00:00 2027 agent-host\n"
            "  101   100    50 Fri Jan  2 01:00:01 2027 escaped\n"
        )
        with patch.object(
            subprocess,
            "run",
            return_value=types.SimpleNamespace(stdout=ps_foreign_group, returncode=0),
        ):
            _, safe_foreign = fake_acp.process_tree()
        self.assertFalse(safe_foreign)

        # 9. release_check detects non-stable Grok channels (e.g. [unified]) and uses
        #    read-only `grok update --check --json` instead of the 1.0.x stable feed.
        unified_bin = self.tmp / "fake-grok-unified"
        unified_bin.write_text(
            "#!/usr/bin/env python3\n"
            "import json, sys\n"
            "if sys.argv[1:] == ['--version']:\n"
            "    print('grok 2.0.31 (6601fc1d2a9d, public 1.0.122) [unified]')\n"
            "elif sys.argv[1:] == ['update', '--check', '--json']:\n"
            "    print(json.dumps({'currentVersion': '2.0.31', 'installedVersion': '2.0.31', "
            "'latestVersion': '2.0.32', 'updateAvailable': True}))\n"
            "else:\n"
            "    sys.exit(2)\n"
        )
        unified_bin.chmod(0o700)
        with (
            patch.dict(os.environ, {"HARNESS_GROK_BIN": str(unified_bin)}),
            patch.object(api.maintenance, "_fetch_release") as stable_fetch,
        ):
            rel_u = self.call(
                {
                    "protocol": "harness.v1",
                    "operation": "release_check",
                    "target": {"vendor": "grok"},
                    "components": ["cli"],
                }
            )
        stable_fetch.assert_not_called()
        self.assertEqual(rel_u["status"], "ok", rel_u)
        urow = rel_u["data"]["components"][0]
        self.assertEqual(urow["channel"], "unified")
        self.assertEqual(urow["distribution"], "vendor-cli-update-check")
        self.assertEqual(urow["source"], "grok update --check --json")
        self.assertEqual(urow["release"]["version"], "2.0.32")
        self.assertEqual(urow["comparison"], "older")


if __name__ == "__main__":
    unittest.main()
