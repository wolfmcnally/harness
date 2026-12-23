"""ACP and exact-workspace proofs with isolated files and a fake native CLI."""

import json
import io
from contextlib import redirect_stdout, redirect_stderr
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from _support import SID, load_cli, load_harness

h = load_harness()
cli = load_cli()


FAKE = r"""#!PYTHON
import json, os, sys, uuid
from pathlib import Path
root = Path(sys.argv[sys.argv.index('--gemini-dir') + 1])
(root / 'argv.json').write_text(json.dumps(sys.argv))
journal = root / 'native.jsonl'
sid = None
pending = []
options = [{'id': 'mode', 'currentValue': 'default', 'options': [{'value': 'default'}, {'value': 'auto'}]}, {'id': 'model', 'currentValue': 'fixture-model', 'options': [{'value': 'fixture-model'}, {'value': 'reject-settings'}]}, {'id': 'thought_level', 'currentValue': 'low', 'options': [{'value': 'low'}, {'value': 'medium'}]}]
def emit(value):
    print(json.dumps(dict(jsonrpc='2.0', **value)), flush=True)
for line in sys.stdin:
    request = json.loads(line)
    with journal.open('a') as stream:
        stream.write(json.dumps(request) + '\n')
    method = request.get('method')
    params = request.get('params', {})
    identifier = request.get('id')
    if method == 'initialize':
        emit({'id': identifier, 'result': {'protocolVersion': 1, 'agentCapabilities': {'sessionCapabilities': {'resume': {}, 'close': {}, 'list': {}}}}})
    elif method == 'session/list':
        page_file = root / 'list-pages.json'
        pages = json.loads(page_file.read_text()) if page_file.exists() else {'': {'sessions': []}}
        emit({'id': identifier, 'result': pages[params.get('cursor', '')]})
    elif method in ('session/new', 'session/resume'):
        if method == 'session/resume' and (root / 'stall-resume').exists():
            continue
        if method == 'session/resume' and (root / 'reject-resume').exists():
            emit({'id': identifier, 'error': {'code': -32002, 'message': 'session not found'}})
            continue
        sid = params.get('sessionId') or str(uuid.uuid4())
        if (root / 'transcript-enabled').exists():
            logs = root / 'antigravity-cli' / 'brain' / sid / '.system_generated' / 'logs'
            logs.mkdir(parents=True, exist_ok=True)
            (logs / 'transcript.jsonl').touch()
        reply = dict(jsonrpc='2.0', id=identifier, result={'sessionId': sid, 'configOptions': options if not (root / 'startup-invalid-options').exists() else None})
        if (root / 'startup-notice').exists():
            notice = dict(jsonrpc='2.0', method='session/update', params={'sessionId': sid, 'update': {'sessionUpdate':'usage_update', 'used':1, 'size':100}})
            sys.stdout.write(json.dumps(reply) + '\n' + json.dumps(notice) + '\n'); sys.stdout.flush()
        else:
            print(json.dumps(reply), flush=True)
    elif method == 'session/set_config_option':
        if (root / 'lose-config-reply').exists():
            sys.exit(0)
        if (root / 'missing-config-readback').exists():
            emit({'id': identifier, 'result': {'configOptions': []}})
            continue
        if (root / 'reject-config').exists():
            emit({'id': identifier, 'error': {'code': -32602, 'message': 'synthetic rejection'}})
            continue
        for option in options:
            if option['id'] == params['configId'] and params['value'] != 'reject-settings': option['currentValue'] = params['value']
        reply = dict(jsonrpc='2.0', id=identifier, result={'configOptions': options})
        if params['configId'] == 'mode' and (root / 'contrary-mode').exists():
            changed = json.loads(json.dumps(options))
            changed[0]['currentValue'] = 'default'
            notice = dict(jsonrpc='2.0', method='session/update', params={'sessionId': sid, 'update': {'sessionUpdate': 'config_option_update', 'configOptions': changed}})
            sys.stdout.write(json.dumps(reply) + '\n' + json.dumps(notice) + '\n');sys.stdout.flush()
        else:
            print(json.dumps(reply), flush=True)
    elif method == 'session/prompt':
        text = params['prompt'][0]['text']
        if (root / 'transcript-enabled').exists():
            native = root / 'antigravity-cli' / 'brain' / sid / '.system_generated' / 'logs' / 'transcript.jsonl'
            prior = native.read_text().splitlines()
            content = '<USER_REQUEST>\n' + text + '\n</USER_REQUEST>\n<ADDITIONAL_METADATA>\nThe current local time is: 2026-11-24T10:39:03-07:00.\n</ADDITIONAL_METADATA>\n'
            with native.open('a') as stream:
                stream.write(json.dumps({'step_index': len(prior), 'created_at': '2026-11-24T17:39:03Z', 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'status': 'DONE', 'content': content}) + '\n')
        if text.startswith('edit-frame-'):
            update = dict(jsonrpc='2.0', method='session/update', params={'sessionId': sid, 'update': {
                'sessionUpdate': 'tool_call_update', 'toolCallId': 'edit-one', 'status': 'completed',
                'content': [{'type': 'diff', 'path': str(root / 'sample.py'),
                             'oldText': 'before = True\n' * 11000, 'newText': 'after = True\n' * 11000}]
            }})
            frame = json.dumps(update).encode()
            if text == 'edit-frame-limit':
                frame = frame.ljust(1024 * 1024, b' ')
            elif text == 'edit-frame-boundary':
                frame = frame.ljust(1024 * 1024 - 1, b' ')
            elif text == 'edit-frame-malformed':
                frame = b'{"jsonrpc":"2.0",' + frame[1:]
            elif text == 'edit-frame-wrong-session':
                update['params']['sessionId'] = str(uuid.uuid4())
                frame = json.dumps(update).encode()
            elif text == 'edit-frame-response':
                frame = json.dumps(dict(jsonrpc='2.0', id=identifier, result=update)).encode()
            elif text == 'edit-frame-permission':
                frame = json.dumps(dict(jsonrpc='2.0', id='edit-permission', method='session/request_permission', params={
                    'sessionId': sid, 'toolCall': update['params']['update'],
                    'options': [{'optionId': 'allow', 'kind': 'allow_once', 'name': 'Allow once'}],
                })).encode()
            if text == 'edit-frame-truncated':
                sys.stdout.buffer.write(frame)
                sys.stdout.flush()
                os.close(sys.stdout.fileno())
                continue
            notice = dict(jsonrpc='2.0', method='session/update', params={'sessionId': sid, 'update': {
                'sessionUpdate': 'agent_message_chunk', 'content': {'type': 'text', 'text': 'after-edit'}
            }})
            reply = dict(jsonrpc='2.0', id=identifier, result={'stopReason': 'end_turn'})
            sys.stdout.buffer.write(frame + b'\n' + (json.dumps(notice) + '\n' + json.dumps(reply) + '\n').encode())
            sys.stdout.flush()
        elif text == 'observations':
            if (root / 'compact-enabled').exists():
                emit({'method': 'session/update', 'params': {'sessionId': sid, 'update': {'sessionUpdate': 'available_commands_update', 'availableCommands': [{'name': 'compact'}]}}})
            emit({'method': 'session/update', 'params': {'sessionId': sid, 'update': {'sessionUpdate': 'usage_update', 'used': 12345, 'size': 1048576}}})
            emit({'method': 'session/update', 'params': {'sessionId': sid, 'update': {'sessionUpdate': 'config_option_update', 'configOptions': options, 'padding': 'x' * 5000}}})
            for i in range(40):
                emit({'method': 'session/update', 'params': {'sessionId': sid, 'update': {'sessionUpdate': 'agent_message_chunk', 'content': {'type': 'text', 'text': str(i)}}}})
            emit({'id': identifier, 'result': {'stopReason': 'end_turn'}})
        elif text == '/compact' and (root / 'compact-enabled').exists():
            if (root / 'transcript-enabled').exists() and not (root / 'compact-no-checkpoint').exists():
                with native.open('a') as stream:
                    step = len(prior) + 1
                    if (root / 'canceled-step-in-transcript').exists():
                        stream.write(json.dumps({'step_index': step, 'created_at': '2026-11-24T17:39:04Z', 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'CANCELED', 'content': 'partial'}) + '\n')
                        step += 1
                    stream.write(json.dumps({'step_index': step, 'created_at': '2026-11-24T17:39:05Z', 'source': 'SYSTEM', 'type': 'CHECKPOINT', 'status': 'DONE', 'content': 'native summary'}) + '\n')
            emit({'id': identifier, 'result': {'stopReason': 'end_turn'}})
        elif text == 'wrong-session':
            emit({'method': 'session/update', 'params': {'sessionId': str(uuid.uuid4()), 'update': {}}})
        elif text == 'permission-many':
            pending.append(identifier)
            for n in range(8):
                emit({'id': 'many-' + str(n), 'method':'session/request_permission', 'params':{'sessionId':sid, 'toolCall':{'toolCallId':'many-call-' + str(n), 'rawInput':{'command':'x' * 5000}}, 'options':[{'optionId':'deny', 'kind':'reject_once', 'name':'Reject once'}]}})
        elif text == 'permission-multihunk':
            pending.append(identifier)
            emit({'id': 'perm-mh-1', 'method': 'session/request_permission', 'params': {'sessionId': sid, 'toolCall': {'toolCallId': 'mh-call-1', 'title': 'Edit file (2 hunks)', 'content': [{'type': 'diff', 'path': '/tmp/a.py', 'oldText': 'x = 1', 'newText': 'x = 2'}, {'type': 'diff', 'path': '/tmp/a.py', 'oldText': 'y = 1', 'newText': 'y = 2'}]}, 'options': [{'optionId': 'allow', 'kind': 'allow_once', 'name': 'Allow once'}, {'optionId': 'deny', 'kind': 'reject_once', 'name': 'Reject once'}]}})
        elif text == 'permission-multihunk-oversized':
            pending.append(identifier)
            emit({'id': 'perm-mh-big', 'method': 'session/request_permission', 'params': {'sessionId': sid, 'toolCall': {'toolCallId': 'mh-call-big', 'title': 'Edit file (large)', 'content': [{'type': 'diff', 'path': '/tmp/a.py', 'oldText': 'a' * 10000, 'newText': 'b' * 10000}]}, 'options': [{'optionId': 'deny', 'kind': 'reject_once', 'name': 'Reject once'}]}})
        elif text in ('permission', 'permission-detail'):
            if text == 'permission-detail':
                emit({'method': 'session/update', 'params': {'sessionId': sid, 'update': {'sessionUpdate': 'tool_call', 'toolCallId': 'call-one', 'rawInput': {'command': 'git status --short'}, 'title': 'Read repository state'}}})
                for i in range(40):
                    emit({'method': 'session/update', 'params': {'sessionId': sid, 'update': {'sessionUpdate': 'agent_message_chunk', 'content': {'type':'text','text':str(i)}}}})
            pending.append(identifier)
            emit({'id': 'permission-one', 'method': 'session/request_permission', 'params': {'sessionId': sid, 'toolCall': {'toolCallId': 'call-one'}, 'options': [{'optionId': 'allow', 'kind': 'allow_once', 'name': 'Allow once'}, {'optionId': 'deny', 'kind': 'reject_once', 'name': 'Reject once'}]}})
        elif text.startswith('hold'):
            if text == 'hold-invalid-options':
                emit({'method': 'session/update', 'params': {'sessionId': sid, 'update': {'sessionUpdate': 'config_option_update', 'configOptions': [{'id': 'model'}] * 65}}})
            pending.append(identifier)
        else:
            emit({'id': identifier, 'result': {'stopReason': 'end_turn'}})
    elif method == 'session/cancel':
        if (root / 'late-permission').exists():
            emit({'id': 'late-one', 'method': 'session/request_permission', 'params': {'sessionId': sid, 'toolCall': {'toolCallId': 'late-call'}, 'options': [{'optionId': 'deny', 'kind': 'reject_once', 'name': 'Reject once'}]}})
        for item in reversed(pending):
            emit({'id': item, 'result': {'stopReason': 'cancelled'}})
        pending.clear()
    elif method == 'session/close':
        emit({'id': identifier, 'result': {}})
"""


class AgyTests(unittest.TestCase):
    def setUp(self):
        # Short, private root keeps the actual Unix socket within macOS's bound.
        temporary = tempfile.TemporaryDirectory(prefix="ha-", dir="/tmp")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.root.chmod(0o700)
        self.cwd = self.root / "workspace"
        self.cwd.mkdir()
        self.home = self.root / "gemini"
        self.home.mkdir(mode=0o700)
        self.config = self.home / "antigravity-cli"
        self.config.mkdir(mode=0o700)
        self.settings = self.config / "settings.json"
        self.seed = {
            "trustedWorkspaces": [str(self.root / "unrelated")],
            "preserve": {"value": "original"},
        }
        self.settings.write_text(json.dumps(self.seed))
        self.settings.chmod(0o600)
        self.binary = self.root / "fake-agy"
        self.binary.write_text(FAKE.replace("#!PYTHON", "#!" + sys.executable))
        self.binary.chmod(0o700)
        environment = patch.dict(
            os.environ,
            {
                "HARNESS_AGY_HOME": str(self.home),
                "HARNESS_STATE_DIR": str(self.root / "state"),
                "HARNESS_AGY_BIN": str(self.binary),
            },
        )
        environment.start()
        self.addCleanup(environment.stop)
        self.api = h._local_api_module()
        self.agy = self.api.core._agy_module()
        self.ns = self.agy.Namespace.selected()

    def trust_request(self, **fields):
        return {
            "protocol": "harness.v1",
            "operation": "worker_trust",
            "target": {"vendor": "agy"},
            "cwd": str(self.cwd),
            "managed_directory": str(self.cwd),
            "dry_run": True,
            **fields,
        }

    def call(self, request):
        return self.api.handle_request(request, h)

    def apply(self, plan, correlation="trust-first"):
        return self.call(
            self.trust_request(
                dry_run=False, expected_plan_sha256=plan["plan_sha256"], correlation=correlation
            )
        )

    def trust_fixture(self):
        plan = self.call(self.trust_request())["data"]["plan"]
        result = self.apply(plan)
        self.assertEqual(result["status"], "ok", result)

    def request(self, session_id, operation, **fields):
        return self.call(
            {
                "protocol": "harness.v1",
                "operation": operation,
                "target": {"vendor": "agy", "session_id": session_id},
                **fields,
            }
        )

    def test_exact_trust_preserves_other_settings_and_noop_bytes(self):
        before = self.settings.read_bytes()
        preflight = self.call(self.trust_request())
        self.assertEqual(self.settings.read_bytes(), before, "preflight must not write")
        result = self.apply(preflight["data"]["plan"])
        self.assertTrue(result["data"]["trust"]["applied"], "exact entry was applied")
        self.assertEqual(
            json.loads(self.settings.read_bytes()),
            {**self.seed, "trustedWorkspaces": [*self.seed["trustedWorkspaces"], str(self.cwd)]},
            "only exact trust entry changes",
        )
        after = self.settings.read_bytes()
        unchanged = self.apply(self.call(self.trust_request())["data"]["plan"], "trust-noop")
        self.assertTrue(unchanged["data"]["trust"]["unchanged"], "existing entry is unchanged")
        self.assertEqual(self.settings.read_bytes(), after, "no-op retains exact settings bytes")

    def test_unsafe_config_and_scope_never_produce_a_plan(self):
        cases = [
            b'{"trustedWorkspaces":false}',
            b'{"trustedWorkspaces":[],"trustedWorkspaces":[]}',
            b"[]",
            b'{"trustedWorkspaces":["relative"]}',
        ]
        for body in cases:
            with self.subTest(body=body.decode("utf-8", "replace")):
                self.settings.write_bytes(body)
                result = self.call(self.trust_request())
                self.assertEqual(
                    (result["status"], result["dispatch"], result["data"]),
                    ("unavailable", "not_started", {}),
                    "invalid configuration cannot yield plan",
                )
                self.assertEqual(
                    self.settings.read_bytes(), body, "invalid configuration is preserved"
                )
        self.settings.unlink()
        other = self.config / "other.json"
        other.write_text("{}")
        other.chmod(0o600)
        self.settings.symlink_to(other)
        result = self.call(self.trust_request())
        self.assertEqual(result["status"], "unavailable", "linked configuration is refused")
        mismatch = self.call(self.trust_request(managed_directory=str(self.root)))
        self.assertEqual(
            mismatch["reason"], "trust-directory-mismatch", "management join precedes config read"
        )

    def test_changed_plan_and_receipt_refuse_without_replacing_settings(self):
        plan = self.call(self.trust_request())["data"]["plan"]
        self.trust_fixture()
        changed = self.apply(plan, "stale-plan")
        self.assertEqual(changed["reason"], "trust-plan-changed", "stale trust plan refuses")
        fresh = self.call(self.trust_request())["data"]["plan"]
        before = self.settings.read_bytes()
        repeated = self.apply(fresh)
        self.assertEqual(
            repeated["reason"], "trust-receipt-exists", "correlation cannot replay an effect"
        )
        self.assertEqual(
            self.settings.read_bytes(), before, "refused replay does not replace settings"
        )

    def connection(self):
        child = self.agy.ACP(self.ns, str(self.cwd))
        self.addCleanup(child.close)
        setup = child.setup(str(self.cwd), model="fixture-model", effort="low")
        return child, setup["session_id"]

    def saved_record(self, session_id=SID):
        self.ns.state_root(create=True)
        info = self.cwd.stat()
        record = {
            "schema": "harness.agy-session.v1",
            "namespace": str(self.ns.config),
            "session_id": session_id,
            "cwd": str(self.cwd),
            "directory_identity": [info.st_dev, info.st_ino],
            "name": "saved-fixture",
            "created_at": self.agy.now(),
            "frontend": "closed",
            "cleanup": "completed",
            "events": [],
            "event_count": 0,
            "attempts": [],
        }
        self.agy.save(self.ns, record)
        return record

    def test_native_tail_has_finite_append_snapshot_and_rejects_path_races(self):
        self.saved_record()
        logs = self.config / "brain" / SID / ".system_generated" / "logs"
        logs.mkdir(parents=True)
        native = logs / "transcript.jsonl"
        rows = [
            {
                "step_index": i,
                "created_at": "2026-11-24T00:00:00Z",
                "type": "USER_INPUT",
                "content": str(i),
            }
            for i in range(6)
        ]
        body = b"".join(self.agy.encode(row) + b"\n" for row in rows)
        native.write_bytes(body + b'{"partial":')
        tail = self.request(SID, "trace", limit=2)
        self.assertEqual(
            [row["content"] for row in tail["data"]["records"]],
            ["4", "5"],
            "native tail honors limit rather than event ring",
        )
        self.assertTrue(
            tail["data"]["native"]["incomplete_final_row"],
            "partial native row cannot become evidence",
        )
        native.write_bytes(body)
        read = os.pread
        appended = False

        def growing(fd, size, offset):
            nonlocal appended
            chunk = read(fd, size, offset)
            if not appended:
                appended = True
                with native.open("ab") as stream:
                    stream.write(
                        self.agy.encode({**rows[-1], "step_index": 6, "content": "later"}) + b"\n"
                    )
            return chunk

        with patch.object(self.agy.os, "pread", side_effect=growing):
            snapshot = self.agy.native_transcript(self.ns, SID, 2)
        self.assertEqual(
            [row["content"] for row in snapshot["records"]],
            ["4", "5"],
            "append cannot extend the fixed snapshot",
        )

        def shrinking(fd, size, offset):
            chunk = read(fd, size, offset)
            native.write_bytes(b"")
            return chunk

        with patch.object(self.agy.os, "pread", side_effect=shrinking):
            with self.assertRaisesRegex(self.agy.Unavailable, "native-file-changed"):
                self.agy.native_transcript(self.ns, SID)
        native.unlink()
        other = self.root / "other.jsonl"
        other.write_bytes(body)
        native.symlink_to(other)
        with self.assertRaises(OSError, msg="native transcript links must not be followed"):
            self.agy.native_transcript(self.ns, SID)

    def test_native_receipt_requires_one_new_whole_input_after_unchanged_boundary(self):
        import hashlib

        record = self.saved_record()
        logs = self.config / "brain" / SID / ".system_generated" / "logs"
        logs.mkdir(parents=True)
        native = logs / "transcript.jsonl"
        prompt = "literal café\nsecond line"
        content = (
            "<USER_REQUEST>\n" + prompt + "\n</USER_REQUEST>\n"
            "<ADDITIONAL_METADATA>\nThe current local time is: 2026-11-24T10:39:03-07:00.\n"
            "</ADDITIONAL_METADATA>\n<USER_SETTINGS_CHANGE>\nModel was selected.\n"
            "</USER_SETTINGS_CHANGE>"
        )
        item = {
            "step_index": 0,
            "created_at": "2026-11-24T17:39:03Z",
            "source": "USER_EXPLICIT",
            "type": "USER_INPUT",
            "status": "DONE",
            "content": content,
        }
        baseline = self.agy.encode(item) + b"\n"
        native.write_bytes(baseline)
        record["attempts"] = [
            {
                "correlation": "once",
                "prompt_sha256": hashlib.sha256(prompt.encode()).hexdigest(),
                "state": "possible",
                "native_boundary": self.agy.input_boundary(self.ns, SID),
            }
        ]
        self.agy.save(self.ns, record)
        reconcile = lambda: self.request(SID, "reconcile", prompt=prompt, correlation="once")
        self.assertEqual(
            reconcile()["dispatch"], "possible", "historical same-text input is not new"
        )
        appended = self.agy.encode({**item, "step_index": 1}) + b"\n"
        with native.open("ab") as stream:
            stream.write(appended)
        confirmed = reconcile()
        self.assertEqual(confirmed["dispatch"], "confirmed", "exact new native item confirms input")
        evidence = confirmed["evidence"][0]
        self.assertEqual(evidence["source"], "vendor-transcript")
        self.assertIsNone(evidence["native_item_id"], "no fabricated native item UUID")
        self.assertEqual(
            evidence["submitted_content_sha256"], hashlib.sha256(prompt.encode()).hexdigest()
        )
        self.assertEqual(
            evidence["native_text_sha256"], hashlib.sha256(content.encode()).hexdigest()
        )
        self.assertNotEqual(
            evidence["fingerprint"],
            evidence["submitted_content_sha256"],
            "receipt fingerprints the native projection, not its submitted prompt",
        )
        native.write_bytes(baseline + appended[:-1])
        self.assertEqual(
            reconcile()["dispatch"], "possible", "partial last row is not input evidence"
        )
        native.write_bytes(baseline + appended + self.agy.encode({**item, "step_index": 2}) + b"\n")
        self.assertEqual(
            reconcile()["dispatch"], "possible", "duplicate matching appends are ambiguous"
        )
        native.write_bytes(
            baseline.replace(b"Model was selected", b"Model now selected") + appended
        )
        self.assertEqual(
            reconcile()["dispatch"], "possible", "same-inode history rewrite fails the anchor"
        )
        native.unlink()
        native.write_bytes(baseline + appended)
        self.assertEqual(
            reconcile()["dispatch"], "possible", "replacement cannot reuse the old anchor"
        )
        self.assertFalse(
            self.agy.native_input_text("prefix" + content, prompt), "no substring matching"
        )
        self.assertFalse(
            self.agy.native_input_text(content + "suffix", prompt), "no suffix stripping"
        )
        self.assertFalse(
            self.agy.native_input_text(
                content.replace(prompt, prompt + "<USER_REQUEST>"),
                prompt + "<USER_REQUEST>",
            ),
            "caller delimiters cannot be interpreted as native framing",
        )

    def test_long_native_history_keeps_forward_receipts_and_refuses_changed_prefix(self):
        import hashlib

        record = self.saved_record()
        logs = self.config / "brain" / SID / ".system_generated" / "logs"
        logs.mkdir(parents=True)
        native = logs / "transcript.jsonl"
        row = {
            "step_index": 0,
            "created_at": "2026-11-24T00:00:00Z",
            "type": "MODEL",
            "content": "x" * 700,
        }
        baseline = b"".join(self.agy.encode({**row, "step_index": i}) + b"\n" for i in range(1500))
        native.write_bytes(baseline)
        prompt = "long-session-input"
        record["attempts"] = [
            {
                "correlation": "long-once",
                "prompt_sha256": hashlib.sha256(prompt.encode()).hexdigest(),
                "state": "possible",
                "native_boundary": self.agy.input_boundary(self.ns, SID),
            }
        ]
        self.agy.save(self.ns, record)
        content = (
            "<USER_REQUEST>\n"
            + prompt
            + "\n</USER_REQUEST>\n<ADDITIONAL_METADATA>\nThe current local time is: 2026-11-24T00:00:00Z.\n</ADDITIONAL_METADATA>"
        )
        appended = (
            self.agy.encode(
                {
                    **row,
                    "step_index": 1500,
                    "type": "USER_INPUT",
                    "source": "USER_EXPLICIT",
                    "status": "DONE",
                    "content": content,
                }
            )
            + b"\n"
        )
        appended += b"".join(
            self.agy.encode({**row, "step_index": i}) + b"\n" for i in range(1501, 1651)
        )
        native.write_bytes(baseline + appended)
        result = lambda: self.request(SID, "reconcile", prompt=prompt, correlation="long-once")
        self.assertEqual(
            result()["dispatch"],
            "confirmed",
            "large old history and later model rows must not hide the new input",
        )
        native.write_bytes(baseline.replace(b"x", b"y", 1) + appended)
        self.assertEqual(
            result()["dispatch"], "possible", "streamed anchor still detects an old-prefix rewrite"
        )
        native.write_bytes(baseline + appended)
        with patch.object(self.agy.time, "monotonic", side_effect=[0, 2]):
            with self.assertRaisesRegex(self.agy.Unavailable, "agy-native-scan-deadline"):
                self.agy.native_transcript(self.ns, SID, anchor=True)

    def test_frontend_saves_native_anchor_and_missing_log_never_blocks_input(self):
        self.trust_fixture()
        (self.home / "transcript-enabled").touch()
        record = self.agy.bootstrap(self.ns, str(self.cwd))
        sid = record["session_id"]
        try:
            delivered = self.request(
                sid, "deliver", prompt="independent-native", correlation="native-one"
            )
            end = time.monotonic() + 3
            while delivered["dispatch"] == "possible" and time.monotonic() < end:
                delivered = self.request(
                    sid, "reconcile", prompt="independent-native", correlation="native-one"
                )
                time.sleep(0.02)
            self.assertEqual(
                delivered["dispatch"], "confirmed", "native append independently confirms the send"
            )
            logs = self.config / "brain" / sid / ".system_generated" / "logs" / "transcript.jsonl"
            logs.unlink()
            (self.home / "transcript-enabled").unlink()
            missing = self.request(
                sid, "deliver", prompt="missing-history", correlation="native-two"
            )
            self.assertEqual(
                missing["dispatch"],
                "possible",
                "history is optional observation, not input admission",
            )
            end = time.monotonic() + 3
            while True:
                native_inputs = [
                    json.loads(row)["params"]["prompt"][0]["text"]
                    for row in (self.home / "native.jsonl").read_text().splitlines()
                    if json.loads(row).get("method") == "session/prompt"
                ]
                if len(native_inputs) >= 2 or time.monotonic() >= end:
                    break
                time.sleep(0.02)
            self.assertEqual(
                native_inputs, ["independent-native", "missing-history"], "no probe or replay input"
            )
        finally:
            stopped = self.request(sid, "stop")
            self.assertEqual(stopped["cleanup"], "ok", "the owned synthetic frontend is reaped")

    def test_maintenance_preserves_agy_unknowns_without_guessed_feed_or_execution(self):
        sid = SID
        self.agy.save(self.ns, self.saved_record(sid))
        with (
            patch.object(
                self.api.maintenance,
                "_installed_cli",
                return_value={"version": "1.5.16", "source": "fixture"},
            ),
            patch.object(
                self.api.maintenance,
                "_fetch_release",
                side_effect=AssertionError("no qualified agy release source"),
            ),
            patch.object(
                self.agy, "ACP", side_effect=AssertionError("maintenance cannot start a driver")
            ),
        ):
            result = self.call(
                {
                    "protocol": "harness.v1",
                    "operation": "maintenance_plan",
                    "target": {"vendor": "agy"},
                    "components": ["cli"],
                    "scope": {"targets": [{"vendor": "agy", "session_id": sid}]},
                    "max_bytes": 8192,
                }
            )
        component = result["data"]["components"][0]
        self.assertEqual(component["vendor"], "agy")
        self.assertEqual(component["reason"], "release-source-unqualified")
        self.assertIsNone(component["source"], "docs are not latest-release evidence")
        self.assertEqual(component["comparison"], "unknown")
        self.assertIsNone(
            result["data"]["scope"]["quiescent"], "closed frontend cannot prove quiescence"
        )
        self.assertFalse(result["data"]["execution"]["supported"])

    def test_compact_needs_advertised_idle_and_native_checkpoint_never_replays(self):
        self.trust_fixture()
        (self.home / "transcript-enabled").touch()
        (self.home / "compact-enabled").touch()
        record = self.agy.bootstrap(self.ns, str(self.cwd))
        sid = record["session_id"]

        def idle():
            self.wait_idle(sid, timeout=3)

        try:
            refused = self.request(sid, "compact", correlation="unadvertised")
            self.assertEqual(
                (refused["dispatch"], refused["reason"]),
                ("not_started", "agy-compact-unadvertised"),
            )
            self.request(sid, "deliver", prompt="observations", correlation="advertise")
            idle()
            compact = self.request(sid, "compact", correlation="one-compact")
            boundary = compact["data"]["compaction"]["boundary_id"]
            idle()
            completed = self.request(sid, "compact_status", compaction={"boundary_id": boundary})
            observed = completed["data"]["compaction"]
            self.assertEqual(
                observed["terminal"],
                "completed",
                "native checkpoint, not ACP reply, completes compaction",
            )
            self.assertRegex(observed["checkpoint_fingerprint"], "^[0-9a-f]{64}$")
            self.assertEqual(completed["dispatch"], "not_started", "status is a read, never input")
            self.request(sid, "deliver", prompt="after-compact", correlation="after-compact")
            idle()
            self.assertEqual(
                self.request(sid, "compact_status", compaction={"boundary_id": boundary})["data"][
                    "compaction"
                ],
                observed,
                "later input cannot undo an already completed checkpoint",
            )
            duplicate = self.request(sid, "compact", correlation="one-compact")
            self.assertEqual(
                duplicate["dispatch"], "not_started", "same correlation cannot compact twice"
            )
            self.assertEqual(duplicate["reason"], "agy-attempt-exists")
            (self.home / "compact-no-checkpoint").touch()
            uncertain = self.request(sid, "compact", correlation="no-checkpoint")
            idle()
            receipt = {"boundary_id": uncertain["data"]["compaction"]["boundary_id"]}
            unresolved = self.request(sid, "compact_status", compaction=receipt)
            self.assertEqual(
                unresolved["status"],
                "uncertain",
                "terminal native response alone cannot prove compaction",
            )
            self.assertEqual(unresolved["data"]["compaction"]["terminal"], "unknown")
            logs = self.config / "brain" / sid / ".system_generated" / "logs" / "transcript.jsonl"
            rows = [json.loads(line) for line in logs.read_text().splitlines()]
            unrelated = dict(rows[-1], step_index=rows[-1]["step_index"] + 1)
            checkpoint = {
                "step_index": unrelated["step_index"] + 1,
                "created_at": "2026-11-24T17:39:05Z",
                "source": "SYSTEM",
                "type": "CHECKPOINT",
                "status": "DONE",
                "content": "unrelated",
            }
            with logs.open("a") as stream:
                stream.write(json.dumps(unrelated) + "\n" + json.dumps(checkpoint) + "\n")
            self.assertEqual(
                self.request(sid, "compact_status", compaction=receipt)["data"]["compaction"][
                    "terminal"
                ],
                "unknown",
                "intervening input makes correlation ambiguous",
            )
            self.request(sid, "deliver", prompt="hold-active", correlation="active")
            active = self.request(sid, "compact", correlation="while-active")
            self.assertEqual(
                (active["dispatch"], active["reason"]), ("not_started", "agy-session-not-idle")
            )
            inputs = [
                json.loads(line)["params"]["prompt"][0]["text"]
                for line in (self.home / "native.jsonl").read_text().splitlines()
                if json.loads(line).get("method") == "session/prompt"
            ]
            self.assertEqual(
                inputs.count("/compact"),
                2,
                "only the two new admitted requests reached native input",
            )
        finally:
            self.assertEqual(self.request(sid, "stop")["cleanup"], "ok")

    def test_unsent_compact_failure_is_durable_and_never_replayed(self):
        import threading
        from unittest.mock import Mock

        self.trust_fixture()
        (self.home / "compact-enabled").touch()
        real_spawn, real_send = subprocess.Popen, self.agy.ACP.send
        workers, failures, injected, fault_preconditions = [], [], [], []

        def run_frontend(intent):
            try:
                self.agy.frontend(intent)
            except BaseException as exc:
                failures.append(exc)

        def spawn(argv, **kwargs):
            if "--frontend" not in argv:
                return real_spawn(argv, **kwargs)
            worker = threading.Thread(target=run_frontend, args=(argv[-1],))
            workers.append(worker)
            worker.start()
            return Mock(poll=lambda: None if worker.is_alive() else 0)

        def send(child, method, params, guard=None):
            if method == "session/prompt" and params["prompt"][0]["text"] == "/compact":
                fault_preconditions.append(
                    (
                        child.session_id,
                        child.poisoned,
                        any(row["state"] == "possible" for row in child.pending.values()),
                    )
                )
                injected.append(method)
                raise self.agy.NativeWriteError("synthetic-unsent-frame", False)
            return real_send(child, method, params, guard=guard)

        with (
            patch.object(subprocess, "Popen", side_effect=spawn),
            patch.object(self.agy.ACP, "send", send),
        ):
            sid = self.agy.bootstrap(self.ns, str(self.cwd))["session_id"]
            try:
                self.request(sid, "deliver", prompt="observations", correlation="advertise-unsent")
                self.until(
                    lambda: (
                        self.agy.load(self.ns, sid).get("activity") == "idle"
                        and all(
                            row["state"] != "possible"
                            for row in self.agy.load(self.ns, sid)["attempts"]
                        )
                    )
                )
                failed = self.request(sid, "compact", correlation="unsent-compact")
                self.assertEqual(
                    [facts[0] for facts in fault_preconditions],
                    [sid],
                    "fault reaches the exact active session",
                )
                self.assertFalse(
                    fault_preconditions[0][1], "fault precedes every byte of this frame"
                )
                self.assertFalse(
                    fault_preconditions[0][2], "fixture has no earlier outstanding native request"
                )
                boundary = failed["data"]["compaction"]["boundary_id"]
                self.assertEqual(
                    failed["dispatch"],
                    "not_started",
                    "provably unsent native frame is not dispatched",
                )
                status = self.request(sid, "compact_status", compaction={"boundary_id": boundary})
                self.assertFalse(
                    status["data"]["compaction"]["attempted"],
                    "durable compact receipt retains the actual unsent failure",
                )
                duplicate = self.request(sid, "compact", correlation="unsent-compact")
                self.assertEqual(duplicate["reason"], "agy-attempt-exists", "no automatic resend")
                self.assertEqual(len(injected), 1, "the fault window was reached exactly once")
                journal = [
                    json.loads(line)
                    for line in (self.home / "native.jsonl").read_text().splitlines()
                ]
                self.assertFalse(
                    any(
                        row.get("method") == "session/prompt"
                        and row["params"]["prompt"][0]["text"] == "/compact"
                        for row in journal
                    ),
                    "no compact bytes reached the independent native protocol journal",
                )
            finally:
                self.request(sid, "stop")
                for worker in workers:
                    worker.join(timeout=5)
                self.assertFalse(
                    any(worker.is_alive() for worker in workers), "owned driver reaped"
                )
        self.assertFalse(failures, "supervised synthetic frontend ended cleanly")

    def test_native_projections_survive_oversized_events_and_ring_rollover(self):
        child, sid = self.connection()
        request_id = child.send(
            "session/prompt",
            {"sessionId": sid, "prompt": [{"type": "text", "text": "observations"}]},
        )
        self.until(lambda: child.pending[request_id]["state"] == "completed", child)
        record = self.saved_record(sid)
        self.agy.retain_observations(child, record)
        self.agy.save(self.ns, record)
        self.assertGreater(
            child.event_count, self.agy.MAX_EVENTS, "fixture crosses the real ring boundary"
        )
        context = self.request(sid, "context_usage")["data"]["context"]
        self.assertEqual(
            (context["used_tokens"], context["capacity_tokens"]),
            (12345, 1048576),
            "native usage survives dropped ring events",
        )
        self.assertEqual(
            self.request(sid, "settings_read")["data"]["settings"]["model"],
            "fixture-model",
            "oversized update keeps independent selected options",
        )
        child.observe_update({"sessionUpdate": "usage_update", "used": True, "size": 10})
        self.assertIsNone(
            child.observations["usage"]["used_tokens"], "boolean usage is unknown, not one token"
        )

    def test_auto_creation_wire_order_and_original_receipt(self):
        # CLI forwards into the same creation core; invalid provider settings
        # must refuse before any discovery route.
        from unittest.mock import Mock

        fake = Mock(return_value={"status": "ok", "session_id": SID})
        with patch.object(self.api, "new_worker_creation", fake), redirect_stdout(io.StringIO()):
            self.assertEqual(
                cli.main(
                    [
                        "new",
                        "agy",
                        "--model",
                        "fixture-model",
                        "--effort",
                        "low",
                        "--execution-mode",
                        "auto",
                        "READY",
                    ]
                ),
                0,
            )
        self.assertEqual(fake.call_args.kwargs["execution_mode"], "auto")
        with (
            patch.object(self.api, "resolve_cli_target") as resolve,
            redirect_stderr(io.StringIO()),
        ):
            self.assertEqual(cli.main(["settings", "claude", "--execution-mode", "auto", SID]), 1)
        resolve.assert_not_called()
        request = {
            "protocol": "harness.v1",
            "operation": "create",
            "target": {"vendor": "agy"},
            "cwd": str(self.cwd),
            "managed_directory": str(self.cwd),
            "model": "fixture-model",
            "effort": "low",
            "name": "auto-fixture",
            "correlation": "auto-create",
            "prompt": "READY",
        }
        created = self.call(request)
        self.assertEqual(created["status"], "ok", created)
        sid = created["data"]["creation"]["session_id"]
        try:
            proof = created["data"]["creation"]["native_settings"]["creation"]
            self.assertEqual(proof["required_execution_mode"], "auto")
            self.assertEqual(
                next(x["currentValue"] for x in proof["config_options"] if x["id"] == "mode"),
                "auto",
            )
            self.wait_idle(sid)
            changed = self.request(sid, "settings_update", effort="medium")
            self.assertEqual(changed["status"], "ok", changed)
            repeated = self.call(request)
            self.assertEqual(repeated["data"]["creation"]["native_settings"]["creation"], proof)
            self.assertEqual(repeated["data"]["creation"]["native_settings"]["effort"], "medium")
            self.assertEqual(
                repeated["data"]["creation"]["native_settings"]["generation"], proof["generation"]
            )
            oversized = json.loads(json.dumps(created))
            snapshots = oversized["data"]["creation"]["native_settings"]
            snapshots["config_options"] = [{"padding": "x" * 17000}]
            snapshots["creation"]["config_options"] = [{"padding": "x" * 17000}]
            self.api._bound(oversized, 8191)
            self.assertEqual(
                oversized["data"]["creation"]["session_id"],
                sid,
                "creation identity survives optional settings truncation",
            )
            self.assertEqual(
                oversized["data"]["creation"]["native_settings"]["creation"]["execution_mode"],
                "auto",
            )
            journal = [
                json.loads(line) for line in (self.home / "native.jsonl").read_text().splitlines()
            ]
            mode_index = next(
                i
                for i, r in enumerate(journal)
                if r.get("method") == "session/set_config_option"
                and r["params"]["configId"] == "mode"
            )
            prompt_index = next(
                i for i, r in enumerate(journal) if r.get("method") == "session/prompt"
            )
            self.assertLess(
                mode_index, prompt_index, "Auto setter precedes normal omitted-mode input"
            )
            self.assertEqual(
                sum(r.get("method") == "session/prompt" for r in journal),
                1,
                "creation reconciliation never repeats input",
            )
            self.assertEqual(
                self.call({**request, "execution_mode": "default"})["dispatch"], "not_started"
            )
            self.assertEqual(
                self.call({**request, "execution_mode": "auto"})["reason"],
                "creation-correlation-mismatch",
            )
        finally:
            self.request(sid, "stop")
        (self.home / "contrary-mode").touch()
        refused = self.call({**request, "correlation": "contrary", "prompt": "MUST_NOT_SEND"})
        self.assertNotEqual(refused["status"], "ok", refused)
        journal = [
            json.loads(line) for line in (self.home / "native.jsonl").read_text().splitlines()
        ]
        self.assertEqual(
            sum(row.get("method") == "session/prompt" for row in journal),
            1,
            "contrary mode never sends the second prompt",
        )

    def test_required_auto_reconnect_never_replays_uncertain_setter(self):
        self.trust_fixture()
        record = self.agy.bootstrap(
            self.ns, str(self.cwd), model="fixture-model", effort="low", execution_mode="auto"
        )
        sid = record["session_id"]
        try:
            (self.home / "lose-config-reply").touch()
            failed = self.request(sid, "settings_update", effort="medium")
            self.assertNotEqual(failed["status"], "ok")
            self.request(sid, "stop")
            (self.home / "lose-config-reply").unlink()
            resumed = self.request(
                sid, "deliver", prompt="MUST_NOT_SEND", correlation="auto-reconnect"
            )
            self.assertNotEqual(resumed["status"], "ok", resumed)
            self.request(sid, "stop")
            again = self.request(
                sid, "deliver", prompt="MUST_NOT_SEND_AGAIN", correlation="successive-reconnect"
            )
            self.assertNotEqual(again["status"], "ok", again)
            journal = [
                json.loads(line) for line in (self.home / "native.jsonl").read_text().splitlines()
            ]
            index = next(
                i for i, row in enumerate(journal) if row.get("method") == "session/resume"
            )
            self.assertFalse(
                any(
                    row.get("method") in {"session/set_config_option", "session/prompt"}
                    for row in journal[index + 1 :]
                )
            )
        finally:
            self.request(sid, "stop")

    def test_mode_guard_rechecks_after_backpressure_and_correlated_reply(self):
        child, sid = self.connection()
        options = child.observations["settings"]["config_options"]
        auto = json.loads(json.dumps(options))
        auto[0]["currentValue"] = "auto"
        child.observe_options(auto)

        def drift(_seconds=0):
            child.observe_options(options)

        with (
            patch.object(child, "pump", side_effect=drift),
            patch.object(self.agy.os, "write", side_effect=BlockingIOError()) as write,
        ):
            with self.assertRaises(self.agy.NativeWriteError) as error:
                child.send(
                    "session/prompt",
                    {"sessionId": sid, "prompt": [{"type": "text", "text": "NO"}]},
                    guard=lambda: self.agy.require_mode(child, "auto", pump=False),
                )
            self.assertFalse(error.exception.possible, "zero-byte drift refuses before input")
            self.assertEqual(
                write.call_count, 1, "mode drift is rechecked before retrying a blocked frame"
            )
        child.observe_options(auto)
        # A later matching notification cannot launder the setter's mismatching reply.
        with patch.object(child, "request", return_value={"configOptions": options}):
            with self.assertRaisesRegex(self.agy.Unavailable, "agy-session-setting-unverified"):
                child.set_option("execution_mode", "auto")
        withdrawn = json.loads(json.dumps(auto))
        withdrawn[0]["options"] = [{"value": "default"}]
        child.observe_options(withdrawn)
        with patch.object(self.agy.os, "write") as write:
            with self.assertRaises(self.agy.NativeWriteError):
                child.set_option("execution_mode", "auto")
            write.assert_not_called()

    def test_startup_identity_precedes_options_and_same_read_notification(self):
        (self.home / "startup-notice").touch()
        child, sid = self.connection()
        self.assertEqual(
            child.session_id, sid, "setup response binds UUID before following notification"
        )
        self.assertEqual(child.observations["usage"]["used_tokens"], 1)
        child.close()
        (self.home / "startup-invalid-options").touch()
        failed = self.agy.ACP(self.ns, str(self.cwd))
        self.addCleanup(failed.close)
        with self.assertRaisesRegex(self.agy.Unavailable, "invalid-native-options"):
            failed.setup(str(self.cwd))
        self.assertIsNotNone(
            failed.session_id, "allocated UUID survives invalid setup options for exact cleanup"
        )

    def test_permission_sparse_action_and_cancel_single_writer(self):
        child, sid = self.connection()

        def callback(key, call, **detail):
            return {
                "jsonrpc": "2.0",
                "id": key,
                "params": {
                    "sessionId": sid,
                    "toolCall": {"toolCallId": call, **detail},
                    "options": [{"optionId": "deny", "name": "Reject", "kind": "reject_once"}],
                },
            }

        child.observe_update(
            {
                "sessionUpdate": "tool_call",
                "toolCallId": "first",
                "rawInput": {"command": "git status"},
            }
        )
        child.permission(callback("A", "first", rawInput=None))
        self.assertTrue(
            child.permissions["A"]["action_complete"], "null sparse input preserves known action"
        )
        child.observe_update(
            {
                "sessionUpdate": "tool_call_update",
                "toolCallId": "first",
                "rawInput": {"command": "different"},
            }
        )
        child.observe_update(
            {
                "sessionUpdate": "tool_call_update",
                "toolCallId": "first",
                "rawInput": {"command": "git status"},
            }
        )
        self.assertFalse(
            child.permissions["A"]["action_complete"],
            "changed action stays incomplete after restoration",
        )
        child.permission(callback("B", "second", rawInput={"command": "pwd"}))
        for n in range(child.event_count + self.agy.MAX_EVENTS + 1):
            child.observe_update({"sessionUpdate": "tool_call", "toolCallId": str(n)})
        self.assertTrue(
            child.permissions["B"]["action_complete"],
            "unrelated eviction cannot invalidate held action",
        )
        with self.assertRaisesRegex(self.agy.Unavailable, "duplicate"):
            child.permission(callback("A", "first"))
        invalid = callback("bad", "first")
        invalid["params"]["options"][0].pop("name")
        with self.assertRaisesRegex(self.agy.Unavailable, "invalid-permission"):
            child.permission(invalid)
        child.permission(callback("large", "large", rawInput="x" * 20000))
        self.assertFalse(
            child.permissions["large"]["action_complete"],
            "oversized callback cannot claim complete action",
        )
        child.permissions.pop("large")
        chunks = []
        attempts = 0

        def write(_fd, body):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                chunks.append(bytes(body[:5]))
                return 5
            if attempts == 2:
                raise BlockingIOError()
            chunks.append(bytes(body))
            return len(body)

        def pump(_seconds=0):
            if "C" not in child.permissions:
                child.permission(callback("C", "third"))
            child.drain_cancel()

        child.cancelling = True
        with (
            patch.object(self.agy.os, "write", side_effect=write),
            patch.object(child, "pump", side_effect=pump),
        ):
            child.drain_cancel()
        replies = [json.loads(line) for line in b"".join(chunks).splitlines()]
        self.assertEqual(
            [row["id"] for row in replies],
            ["A", "B", "C"],
            "one noninterleaved cancelled reply per callback under backpressure",
        )
        self.assertTrue(
            all(row["result"] == {"outcome": {"outcome": "cancelled"}} for row in replies)
        )
        self.assertFalse(child.permissions)

    def test_permission_observation_and_late_cancel_are_generation_bound(self):
        self.trust_fixture()
        record = self.agy.bootstrap(self.ns, str(self.cwd))
        sid = record["session_id"]
        try:
            self.request(sid, "deliver", prompt="permission", correlation="permission-detail")
            observed = self.until(
                lambda: (
                    res
                    if (res := self.request(sid, "activity"))["data"]["permissions"][
                        "observed_count"
                    ]
                    == 1
                    else None
                ),
                timeout=3,
            )
            permissions = observed["data"]["permissions"]
            self.assertEqual(permissions["generation"], record["nonce"])
            self.assertFalse(
                permissions["requests"][0]["action_complete"],
                "reference-only callback is incomplete",
            )
            self.assertEqual(
                permissions["requests"][0]["callback"]["toolCall"]["toolCallId"], "call-one"
            )
            self.assertEqual(permissions["resolution"], "unavailable")
            self.assertEqual(
                self.request(sid, "settings_update", execution_mode="auto")["reason"],
                "agy-session-not-idle",
            )
            (self.home / "late-permission").touch()
            self.request(sid, "cancel")
            observed = self.until(
                lambda: (
                    res
                    if (res := self.request(sid, "activity"))["data"]["permissions"][
                        "observed_count"
                    ]
                    == 0
                    and res["data"]["activity"]["state"] == "idle"
                    else None
                ),
                timeout=3,
            )
            self.assertEqual(observed["data"]["permissions"]["observed_count"], 0)

            def late_journal():
                rows = [
                    json.loads(line)
                    for line in (self.home / "native.jsonl").read_text().splitlines()
                ]
                return (
                    rows
                    if any(row.get("id") == "late-one" and "result" in row for row in rows)
                    else None
                )

            journal = self.until(late_journal, timeout=3)
            for key in ("permission-one", "late-one"):
                responses = [r for r in journal if r.get("id") == key and "result" in r]
                self.assertEqual(
                    [r["result"] for r in responses], [{"outcome": {"outcome": "cancelled"}}]
                )
        finally:
            self.request(sid, "stop")
        saved = self.request(sid, "observe", max_bytes=1024)
        self.assertEqual(saved["data"]["permissions"]["state"], "unavailable")
        self.assertLessEqual(len((json.dumps(saved, ensure_ascii=False) + "\n").encode()), 1024)

    def test_permission_action_survives_ring_and_total_reply_bound(self):
        self.trust_fixture()
        record = self.agy.bootstrap(self.ns, str(self.cwd))
        sid = record["session_id"]
        try:
            self.request(
                sid, "deliver", prompt="permission-detail", correlation="rollover-permission"
            )
            observed = self.until(
                lambda: (
                    res
                    if (res := self.request(sid, "activity"))["data"]["permissions"][
                        "observed_count"
                    ]
                    == 1
                    else None
                ),
                timeout=3,
            )
            row = observed["data"]["permissions"]["requests"][0]
            self.assertTrue(row["action_complete"])
            self.assertEqual(row["action"]["rawInput"], {"command": "git status --short"})
            self.until(
                lambda: self.agy.load(self.ns, sid)["event_count"] > self.agy.MAX_EVENTS,
                timeout=3,
            )
            self.assertGreater(self.agy.load(self.ns, sid)["event_count"], self.agy.MAX_EVENTS)
            self.request(sid, "cancel")
            self.wait_idle(sid)
            self.request(sid, "deliver", prompt="permission-many", correlation="many-callbacks")
            self.until(
                lambda: self.request(sid, "activity")["data"]["permissions"]["observed_count"] == 8
            )
            frontend_trimmed = self.request(sid, "observe", max_bytes=262144)
            self.assertGreater(frontend_trimmed["data"]["permissions"]["omitted_count"], 0)
            self.assertTrue(
                frontend_trimmed["partial"] and frontend_trimmed["truncated"],
                "frontend omissions propagate without further public trimming",
            )
            trimmed = self.request(sid, "observe", max_bytes=1024, correlation='雪"\\' * 30)
            queue = trimmed["data"]["permissions"]
            self.assertTrue(
                trimmed["partial"] and trimmed["truncated"],
                "frontend omissions propagate to public flags",
            )
            self.assertEqual(
                (queue["session_id"], queue["generation"]),
                (sid, record["nonce"]),
                "bounded positive queue retains exact connection binding",
            )
            self.assertGreater(queue["omitted_count"], 0)
            oversized = {
                **observed["data"]["permissions"],
                "observed_count": 8,
                "requests": [{**row, "callback": {"native": '雪"\\' * 3000}} for _ in range(8)],
            }
            for operation, cap in (("observe", 1024), ("activity", 8192)):
                answer = {
                    "nonce": record["nonce"],
                    "status": "ok",
                    "activity": "awaiting_approval",
                    "permissions": oversized,
                }
                with patch.object(self.agy, "socket_request", return_value=answer):
                    # Exercise actual RPC serialization, including envelope and newline.
                    request = {
                        "protocol": "harness.v1",
                        "operation": operation,
                        "target": {"vendor": "agy", "session_id": sid},
                        "max_bytes": cap,
                    }
                    from types import SimpleNamespace

                    output = io.BytesIO()
                    with (
                        patch.object(
                            sys,
                            "stdin",
                            SimpleNamespace(buffer=io.BytesIO(json.dumps(request).encode())),
                        ),
                        patch.object(sys, "stdout", SimpleNamespace(buffer=output)),
                    ):
                        cli.main(["rpc"])
                    raw = output.getvalue()
                self.assertLessEqual(len(raw), cap)
                summary = json.loads(raw)["data"]["permissions"]
                self.assertEqual(summary["observed_count"], 8)
                self.assertGreater(summary["omitted_count"], 0)
            with patch.object(
                self.agy, "socket_request", side_effect=TimeoutError("bounded status")
            ):
                unknown = self.request(sid, "observe")
            self.assertEqual(unknown["data"]["permissions"]["state"], "unavailable")
            self.assertIsNone(unknown["data"]["permissions"]["observed_count"])
        finally:
            self.request(sid, "stop")

    def test_settings_are_idle_only_and_reapplied_on_exact_resume(self):
        self.trust_fixture()
        record = self.agy.bootstrap(self.ns, str(self.cwd), model="fixture-model", effort="low")
        sid = record["session_id"]
        try:
            updated = self.request(sid, "settings_update", effort="medium")
            self.assertEqual(updated["status"], "ok", updated)
            self.request(sid, "deliver", prompt="hold-settings", correlation="hold-settings")
            busy = self.request(sid, "settings_update", effort="low")
            self.assertEqual(
                (busy["dispatch"], busy["reason"]),
                ("not_started", "agy-session-not-idle"),
                "active mutation must not reach native settings",
            )
            self.assertEqual(self.request(sid, "stop")["cleanup"], "ok")
            resumed = self.request(sid, "deliver", prompt="READY", correlation="after-settings")
            self.assertEqual(resumed["status"], "ok", resumed)
            selected = self.agy.load(self.ns, sid)["selected_settings"]
            self.assertEqual(
                selected,
                {"model": "fixture-model", "effort": "medium"},
                "explicit settings persist across closed frontend",
            )
            journal = [
                json.loads(line) for line in (self.home / "native.jsonl").read_text().splitlines()
            ]
            resume_index = next(
                i for i, row in enumerate(journal) if row.get("method") == "session/resume"
            )
            after = [
                row["params"]
                for row in journal[resume_index:]
                if row.get("method") == "session/set_config_option"
            ]
            self.assertEqual(
                [(row["configId"], row["value"]) for row in after],
                [("model", "fixture-model"), ("thought_level", "medium")],
                "same-session reconnect reapplies verified selections before new input",
            )
        finally:
            self.request(sid, "stop")

    def test_rejected_settings_and_cleaned_resume_recover_without_replaying_setter(self):
        self.trust_fixture()
        record = self.agy.bootstrap(self.ns, str(self.cwd), model="fixture-model", effort="low")
        sid = record["session_id"]
        try:
            marker = self.home / "reject-config"
            marker.touch()
            rejected = self.request(sid, "settings_update", effort="medium")
            self.assertEqual(
                (rejected["dispatch"], rejected["reason"]),
                ("not_started", "agy-native-rejected"),
                "correlated native rejection is not an unknown mutation",
            )
            accepted = self.request(sid, "deliver", prompt="READY", correlation="after-rejection")
            self.assertEqual(
                accepted["status"], "ok", "native rejection must not permanently block later input"
            )
            marker.unlink()
            self.wait_idle(sid, timeout=3)
            mismatch = self.request(sid, "settings_update", model="reject-settings")
            self.assertEqual(
                mismatch["dispatch"],
                "possible",
                "mismatching readback remains an uncertain setter outcome: " + json.dumps(mismatch),
            )
            blocked = self.request(sid, "deliver", prompt="NO", correlation="still-uncertain")
            self.assertEqual(
                blocked["reason"],
                "agy-settings-outcome-uncertain",
                "unresolved live mutation still blocks input",
            )
            self.assertEqual(self.request(sid, "stop")["cleanup"], "ok")
            resumed = self.request(sid, "deliver", prompt="READY", correlation="readback-resume")
            self.assertEqual(
                resumed["status"],
                "ok",
                "cleaned exact-ID readback resolves the uncertain setting: " + json.dumps(resumed),
            )
            journal = [
                json.loads(line) for line in (self.home / "native.jsonl").read_text().splitlines()
            ]
            resumed_rows = journal[
                next(i for i, row in enumerate(journal) if row.get("method") == "session/resume") :
            ]
            self.assertFalse(
                any(row.get("method") == "session/set_config_option" for row in resumed_rows),
                "resume must not replay either old or uncertain setters",
            )
            self.assertEqual(
                self.agy.load(self.ns, sid)["selected_settings"],
                {"model": "fixture-model", "effort": "low"},
                "native current values replace uncertain requested values",
            )
        finally:
            self.request(sid, "stop")

    def test_lost_or_missing_settings_readback_keeps_uncertainty_until_cleaned_resume(self):
        self.trust_fixture()
        for mode in ("lose-config-reply", "missing-config-readback"):
            with self.subTest(mode=mode):
                sid = self.agy.bootstrap(
                    self.ns, str(self.cwd), model="fixture-model", effort="low"
                )["session_id"]
                marker = self.home / mode
                try:
                    marker.touch()
                    result = self.request(sid, "settings_update", effort="medium")
                    self.assertEqual(
                        result["dispatch"], "possible", "no verified readback means possible effect"
                    )
                    saved = self.agy.load(self.ns, sid)
                    self.assertTrue(
                        saved["settings_uncertain"],
                        "lost or incomplete reply retains durable latch",
                    )
                    if mode == "missing-config-readback":
                        blocked = self.request(sid, "deliver", prompt="NO", correlation=mode)
                        self.assertEqual(
                            blocked["reason"],
                            "agy-settings-outcome-uncertain",
                            "incomplete native options cannot release the live mutation fence",
                        )
                        self.assertEqual(self.request(sid, "stop")["cleanup"], "ok")
                    else:
                        self.until(lambda: self.agy.load(self.ns, sid)["cleanup"] == "completed")
                    marker.unlink()
                    before = (self.home / "native.jsonl").read_text().splitlines()
                    resumed = self.request(
                        sid, "deliver", prompt="READY", correlation="resume-" + mode
                    )
                    self.assertEqual(
                        resumed["status"], "ok", "cleaned reconnect reads actual complete options"
                    )
                    tail = [
                        json.loads(line)
                        for line in (self.home / "native.jsonl")
                        .read_text()
                        .splitlines()[len(before) :]
                    ]
                    self.assertFalse(
                        any(row.get("method") == "session/set_config_option" for row in tail),
                        "neither lost nor incomplete setter is replayed on reconnect",
                    )
                    self.assertFalse(
                        self.agy.load(self.ns, sid)["settings_uncertain"],
                        "only complete current readback clears the durable latch",
                    )
                finally:
                    marker.unlink(missing_ok=True)
                    self.request(sid, "stop")

    def test_invalid_settings_notification_does_not_cancel_held_prompt(self):
        self.trust_fixture()
        sid = self.agy.bootstrap(self.ns, str(self.cwd))["session_id"]
        try:
            self.request(
                sid, "deliver", prompt="hold-invalid-options", correlation="invalid-notification"
            )
            observed = self.until(
                lambda: (
                    res
                    if (res := self.request(sid, "settings_read"))["data"]
                    .get("settings", {})
                    .get("source")
                    == "native-ACP-config-options-invalid"
                    else None
                ),
                timeout=3,
            )
            activity = self.request(sid, "activity")
            self.assertEqual(
                activity["data"]["activity"]["state"],
                "executing",
                "invalid diagnostic update cannot cancel active work",
            )
            self.assertIsNone(
                observed["data"]["settings"]["model"],
                "invalid projection is unknown, never stale settings",
            )
            journal = [
                json.loads(line) for line in (self.home / "native.jsonl").read_text().splitlines()
            ]
            self.assertFalse(
                any(row.get("method") == "session/cancel" for row in journal),
                "diagnostic parse failure emits no native cancel",
            )
        finally:
            self.assertEqual(self.request(sid, "stop")["cleanup"], "ok")

    def test_closed_existence_and_scoped_unknown_never_use_claude_roster(self):
        self.saved_record()
        with patch.object(
            self.api.core, "_roster", side_effect=AssertionError("agy routed to Claude")
        ) as roster:
            observed = self.request(SID, "observe")
            scoped = self.call(
                {
                    "protocol": "harness.v1",
                    "operation": "quiescence",
                    "scope": {"targets": [{"vendor": "agy", "session_id": SID}]},
                }
            )
        self.assertTrue(
            observed["data"]["exists"], "saved owned identity exists without a frontend"
        )
        self.assertEqual(
            observed["data"]["activity"]["state"], "unknown", "closed cannot imply native idle"
        )
        self.assertIsNone(
            scoped["data"]["scope"]["quiescent"], "unknown member cannot certify quiescence"
        )
        roster.assert_not_called()

    def test_structured_creation_reconciles_without_relaunch_and_binds_request(self):
        creation_request = {
            "protocol": "harness.v1",
            "operation": "create",
            "target": {"vendor": "agy"},
            "cwd": str(self.cwd),
            "managed_directory": str(self.cwd),
            "model": "fixture-model",
            "effort": "low",
            "name": "created-fixture",
            "correlation": "create-once",
        }
        created = self.call(creation_request)
        self.assertEqual(created["status"], "ok", created)
        sid = created["data"]["creation"]["session_id"]
        try:
            repeated = self.call({**creation_request, "timeout_seconds": 5})
            self.assertEqual(
                repeated["data"]["creation"]["session_id"],
                sid,
                "repeated creation retains first native identity",
            )
            self.assertTrue(
                repeated["data"]["creation"]["reconciled"], "repeat observes its existing receipt"
            )
            self.assertEqual(
                repeated["data"]["creation"]["input"]["state"],
                "not_requested",
                "creation without a prompt sends no input",
            )
            mismatch = self.call({**creation_request, "prompt": "different"})
            self.assertEqual(
                (mismatch["dispatch"], mismatch["reason"]),
                ("not_started", "creation-correlation-mismatch"),
                "changed request cannot reuse launch intent",
            )
            journal = [
                json.loads(line) for line in (self.home / "native.jsonl").read_text().splitlines()
            ]
            self.assertEqual(
                sum(row.get("method") == "session/new" for row in journal),
                1,
                "public retry cannot create a duplicate worker",
            )
            self.assertFalse(
                any(row.get("method") == "session/prompt" for row in journal),
                "optional prompt absence stays literal",
            )
        finally:
            self.request(sid, "stop")

    def test_creation_keeps_identity_after_input_failure_and_never_replays(self):
        import hashlib

        creation_request = {
            "protocol": "harness.v1",
            "operation": "create",
            "target": {"vendor": "agy"},
            "cwd": str(self.cwd),
            "managed_directory": str(self.cwd),
            "model": "fixture-model",
            "effort": "low",
            "name": "failed-input-fixture",
            "correlation": "failed-input",
            "prompt": "READY",
        }
        request = self.agy.socket_request

        def failed_input(ns, record, operation, *args, **kwargs):
            if operation == "deliver":
                raise self.agy.Unavailable("fixture-lost-reply")
            return request(ns, record, operation, *args, **kwargs)

        with patch.object(self.agy, "socket_request", side_effect=failed_input):
            first = self.call(creation_request)
        sid = first["data"]["creation"]["session_id"]
        try:
            self.assertEqual(
                (first["status"], first["dispatch"]),
                ("uncertain", "possible"),
                "later input failure cannot relabel a created worker as not-started",
            )
            self.assertEqual(
                first["data"]["creation"]["state"],
                "created",
                "native identity survives the later failure",
            )
            expected_correlation = (
                "create-input-"
                + hashlib.sha256(
                    json.dumps(
                        [str(self.config), creation_request["correlation"]],
                        ensure_ascii=False,
                        sort_keys=True,
                        separators=(",", ":"),
                    ).encode()
                ).hexdigest()
            )
            self.assertEqual(
                first["data"]["creation"]["input"]["correlation"],
                expected_correlation,
                "initial input has an exact durable reconciliation correlation",
            )
            again = self.call(creation_request)
            self.assertEqual(
                again["data"]["creation"]["session_id"],
                sid,
                "failed input creation is reconciled, never replayed",
            )
            journal = [
                json.loads(line) for line in (self.home / "native.jsonl").read_text().splitlines()
            ]
            self.assertEqual(
                sum(row.get("method") == "session/new" for row in journal),
                1,
                "failure retry must not launch",
            )
        finally:
            self.request(sid, "stop")

    def test_startup_settings_failure_is_not_mislabeled_as_input(self):
        request = {
            "protocol": "harness.v1",
            "operation": "create",
            "target": {"vendor": "agy"},
            "cwd": str(self.cwd),
            "managed_directory": str(self.cwd),
            "model": "reject-settings",
            "effort": "low",
            "correlation": "startup-settings-failure",
        }
        result = self.call(request)
        self.assertEqual(
            result["reason"],
            "agy-session-setting-unverified",
            "startup setting failure keeps its actual reason",
        )
        self.assertEqual(
            result["data"]["creation"]["input"],
            {"state": "not_requested", "correlation": None},
            "no prompt requested means no possible input",
        )
        self.assertIsNotNone(
            result["data"]["creation"]["session_id"],
            "known native identity survives startup failure",
        )

    def test_interrupted_creation_keeps_pending_intent_without_relaunch(self):
        creation_request = {
            "protocol": "harness.v1",
            "operation": "create",
            "target": {"vendor": "agy"},
            "cwd": str(self.cwd),
            "managed_directory": str(self.cwd),
            "model": "fixture-model",
            "effort": "low",
            "name": "interrupted-fixture",
            "correlation": "interrupted-create",
        }

        seam = {}

        def interrupted(*args, **kwargs):
            intents = list((self.root / "state" / "receipts").glob("create-*.json"))
            seam["intents"] = intents
            seam["receipt_exists"] = (
                Path(json.loads(intents[0].read_text())["receipt"]).exists()
                if len(intents) == 1
                else None
            )
            seam["native_exists"] = (self.home / "native.jsonl").exists()
            raise SystemExit("fixture orchestration interruption")

        with patch.object(self.api.worker, "new_worker_creation", side_effect=interrupted):
            with self.assertRaisesRegex(SystemExit, "fixture orchestration interruption"):
                self.call(creation_request)
        self.assertEqual(len(seam["intents"]), 1, "interruption reached durable creation intent")
        self.assertFalse(seam["receipt_exists"], "terminal receipt not yet written")
        self.assertFalse(seam["native_exists"], "native creation not invoked")
        with patch.object(self.api, "new_worker_creation") as forbidden_creation:
            repeated = self.call(creation_request)
            self.assertEqual(
                (repeated["status"], repeated["dispatch"], repeated["reason"]),
                ("uncertain", "possible", "creation-receipt-incomplete"),
                "missing terminal receipt cannot authorize a repeated launch",
            )
            self.assertEqual(repeated["data"]["creation"]["state"], "possible")
            self.assertIsNone(repeated["data"]["creation"]["session_id"])
            self.assertTrue(repeated["data"]["creation"]["reconciled"])
            mismatch = self.call({**creation_request, "prompt": "changed"})
            self.assertEqual(mismatch["reason"], "creation-correlation-mismatch")
            forbidden_creation.assert_not_called()
        self.assertFalse(
            (self.home / "native.jsonl").exists(), "reconciliation made no native call"
        )
        self.assertEqual(
            json.loads(self.settings.read_text()), self.seed, "no trust effect occurred"
        )

    def test_cli_forwards_agy_controls_and_prints_requested_native_tail(self):
        seen = []

        def answer(request, harness):
            seen.append(request)
            return {
                "status": "ok",
                "reason": "ok",
                "partial": False,
                "truncated": False,
                "data": {"native": {}, "records": [{"type": "MODEL", "content": "old\nnew\nlast"}]},
            }

        cases = [
            ["log", "agy", SID, "--n", "2"],
            ["settings", "agy", SID, "--model", "fixture-model", "--effort", "medium"],
            ["rename", "agy", SID, "renamed"],
            ["compact-status", "agy", SID, "--boundary-id", "boundary"],
        ]
        with (
            patch.object(
                self.api, "resolve_cli_target", return_value={"vendor": "agy", "session_id": SID}
            ),
            patch.object(self.api, "handle_request", side_effect=answer),
        ):
            outputs = []
            for argv in cases:
                vendor, action, args = cli.parse_cli(argv)
                output = io.StringIO()
                with redirect_stdout(output), redirect_stderr(io.StringIO()):
                    cli._cli_existing(vendor, action, args)
                outputs.append(output.getvalue())
        self.assertEqual(
            outputs[0],
            "new\nlast\n",
            "log emits the requested native tail rather than raw JSON or all lines",
        )
        self.assertEqual(seen[0]["limit"], 2, "native read limit is forwarded")
        self.assertEqual(
            (seen[1]["operation"], seen[1]["model"], seen[1]["effort"]),
            ("settings_update", "fixture-model", "medium"),
            "CLI selections reach the shared control",
        )
        self.assertEqual(seen[2]["name"], "renamed", "rename value reaches native route")
        self.assertEqual(
            seen[3]["compaction"],
            {"boundary_id": "boundary"},
            "status preserves exact boundary selector",
        )
        with patch.object(
            self.api, "resolve_cli_target", return_value={"vendor": "agy", "session_id": SID}
        ):
            for argv, reason in [
                (
                    ["snapshot", "agy", SID, "--rows", "30", "--cols", "100"],
                    "snapshot is unavailable",
                ),
                (
                    ["compact-status", "agy", SID, "--boundary-id", "boundary", "--turn-id", SID],
                    "Codex-only",
                ),
            ]:
                vendor, action, args = cli.parse_cli(argv)
                with self.assertRaisesRegex(h.HarnessError, reason):
                    cli._cli_existing(vendor, action, args)

    def until(self, predicate, child=None, timeout=5):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            value = predicate()
            if value:
                return value
            if child:
                child.pump(0.02)
            else:
                time.sleep(0.02)
        self.fail("bounded observation did not reach intended state")

    def wait_idle(self, sid, timeout=5):
        def ready():
            row = self.agy.load(self.ns, sid)
            return row.get("activity") == "idle" and all(
                a["state"] != "possible" for a in row["attempts"]
            )

        return self.until(ready, timeout=timeout)

    def test_acp_interleaves_requests_and_cancel_never_grants_permission(self):
        child, sid = self.connection()
        first = child.send(
            "session/prompt", {"sessionId": sid, "prompt": [{"type": "text", "text": "hold-first"}]}
        )
        second = child.send(
            "session/prompt", {"sessionId": sid, "prompt": [{"type": "text", "text": "permission"}]}
        )
        self.until(lambda: bool(child.permissions), child)
        child.cancel()
        self.until(
            lambda: all(child.pending[i]["state"] == "completed" for i in (first, second)), child
        )
        self.assertEqual(
            [child.pending[i]["result"]["stopReason"] for i in (first, second)],
            ["cancelled", "cancelled"],
            "out-of-order terminals join their own requests",
        )
        journal = [
            json.loads(line) for line in (self.home / "native.jsonl").read_text().splitlines()
        ]
        outcomes = [
            row["result"]["outcome"] for row in journal if row.get("id") == "permission-one"
        ]
        self.assertEqual(
            outcomes, [{"outcome": "cancelled"}], "only non-granting permission outcome is emitted"
        )
        self.assertEqual(
            sum(row.get("method") == "session/cancel" for row in journal),
            1,
            "cancel is one distinct native operation",
        )

    def test_other_session_update_cannot_satisfy_this_connection(self):
        child, sid = self.connection()
        child.send(
            "session/prompt",
            {"sessionId": sid, "prompt": [{"type": "text", "text": "wrong-session"}]},
        )
        with self.assertRaisesRegex(self.agy.Unavailable, "agy-native-identity-mismatch"):
            self.until(lambda: False, child)

    def wait_for_edit_frame_outcome(self, sid):
        def ready():
            row = self.agy.load(self.ns, sid)
            if row["frontend"] == "failed" or any(
                attempt["state"] == "completed" for attempt in row["attempts"]
            ):
                return row
            return None

        return self.until(ready)

    def test_large_edit_frame_keeps_order_and_bounded_retention_through_delivery(self):
        self.trust_fixture()
        record = self.agy.bootstrap(self.ns, str(self.cwd))
        sid = record["session_id"]
        try:
            self.request(sid, "deliver", prompt="edit-frame-boundary", correlation="large-edit")
            settled = self.wait_for_edit_frame_outcome(sid)
            self.assertEqual(
                (settled["frontend"], settled.get("failure_reason")),
                ("running", None),
                "a valid large edit must leave the managed frontend running",
            )
            edit, follow_on, terminal = settled["events"][-3:]
            self.assertEqual(
                (edit["message"], edit["truncated"]),
                (None, True),
                "large edit must keep only its truncation marker",
            )
            notice = (follow_on["message"] or {}).get("params", {})
            attempt = settled["attempts"][-1]
            self.assertEqual(
                (
                    notice.get("sessionId"),
                    notice.get("update", {}).get("content", {}).get("text"),
                    (terminal["message"] or {}).get("id"),
                    attempt["terminal"],
                ),
                (sid, "after-edit", attempt["request_id"], {"stopReason": "end_turn"}),
                "later event and correlated terminal must follow the edit in wire order",
            )
        finally:
            self.request(sid, "stop")

    def test_invalid_large_native_frames_fail_closed_without_replaying_prompt(self):
        self.trust_fixture()
        for case, reason in (
            ("limit", "agy-message-limit"),
            ("malformed", "agy-invalid-native-message"),
            ("truncated", "agy-native-frame-truncated"),
            ("wrong-session", "agy-native-identity-mismatch"),
            ("response", "agy-message-limit"),
            ("permission", "agy-message-limit"),
        ):
            with self.subTest(frame=case):
                record = self.agy.bootstrap(self.ns, str(self.cwd))
                sid = record["session_id"]
                prompt = "edit-frame-" + case
                try:
                    self.request(sid, "deliver", prompt=prompt, correlation=case)
                    failed = self.wait_for_edit_frame_outcome(sid)
                    self.assertEqual(
                        (
                            failed.get("failure_reason"),
                            failed["cleanup"],
                            failed["attempts"][-1]["state"],
                        ),
                        (reason, "completed", "possible"),
                        "bad frame must fail with its reason and preserve the possible attempt",
                    )
                    duplicate = self.request(sid, "deliver", prompt=prompt, correlation=case)
                    native = [
                        json.loads(line)
                        for line in (self.home / "native.jsonl").read_text().splitlines()
                    ]
                    prompts = [
                        row["params"]["prompt"][0]["text"]
                        for row in native
                        if row.get("method") == "session/prompt"
                        and row["params"]["sessionId"] == sid
                    ]
                    callback_replies = [
                        row["id"] for row in native if row.get("id") == "edit-permission"
                    ]
                    self.assertEqual(
                        (duplicate["dispatch"], prompts, callback_replies),
                        ("not_started", [prompt], []),
                        "bad frame must never cause a prompt replay or permission response",
                    )
                finally:
                    self.request(sid, "stop")

    def test_managed_create_stop_resume_and_duplicate_input(self):
        self.trust_fixture()
        record = self.agy.bootstrap(
            self.ns, str(self.cwd), name="owned-fixture", model="fixture-model", effort="low"
        )
        sid = record["session_id"]
        try:
            first = self.request(sid, "deliver", prompt="hold-first", correlation="input-one")
            self.assertEqual(
                first["dispatch"], "possible", "ACP write is not native input confirmation"
            )
            repeated = self.request(sid, "deliver", prompt="hold-first", correlation="input-one")
            self.assertEqual(
                (repeated["status"], repeated["dispatch"], repeated["reason"]),
                ("unavailable", "not_started", "agy-attempt-exists"),
                "same correlation cannot duplicate prompt: " + json.dumps(repeated),
            )
            self.assertEqual(
                self.request(sid, "stop")["cleanup"], "ok", "owned stop cleanup is attested"
            )
            closed = self.agy.load(self.ns, sid)
            self.assertEqual(
                closed["attempts"][0].get("terminal"),
                {"stopReason": "cancelled"},
                "stop preserves observed prompt terminal",
            )
            prior_count = closed["event_count"]
            socket_request = self.agy.socket_request

            def closing_listener(ns, record, operation, *args, **kwargs):
                if record["frontend"] == "closed":
                    raise self.agy.Unavailable("agy-frontend-response-lost")
                return socket_request(ns, record, operation, *args, **kwargs)

            with patch.object(self.agy, "socket_request", side_effect=closing_listener):
                resumed = self.request(sid, "deliver", prompt="READY", correlation="input-two")
            self.assertEqual(resumed["status"], "ok", resumed)
            self.assertEqual(
                resumed["data"]["lifecycle"]["resume"]["outcome"],
                "confirmed",
                "revival is separate native evidence",
            )
            self.assertGreater(
                self.agy.load(self.ns, sid)["event_count"],
                prior_count,
                "event count survives revival",
            )
            journal = [
                json.loads(line) for line in (self.home / "native.jsonl").read_text().splitlines()
            ]
            self.assertEqual(
                sum(row.get("method") == "session/new" for row in journal),
                1,
                "revival does not create another session",
            )
            self.assertEqual(
                [
                    row["params"]["sessionId"]
                    for row in journal
                    if row.get("method") == "session/resume"
                ],
                [sid],
                "resume preserves exact native identity",
            )
            self.assertEqual(
                [
                    row["params"]["prompt"][0]["text"]
                    for row in journal
                    if row.get("method") == "session/prompt"
                ],
                ["hold-first", "READY"],
                "reconnect never replays prior input",
            )
        finally:
            stopped = self.request(sid, "stop")
            self.assertIn(stopped["cleanup"], {"ok", "not_needed"}, stopped)
            self.assertEqual(self.agy.load(self.ns, sid)["cleanup"], "completed")

    def test_diagnostics_and_unsupported_operations_never_start_a_provider(self):
        self.trust_fixture()
        record = self.agy.bootstrap(self.ns, str(self.cwd))
        existing = record["session_id"]
        self.assertEqual(self.request(existing, "stop")["cleanup"], "ok")
        with patch.object(
            subprocess, "Popen", side_effect=AssertionError("diagnostic launched a process")
        ) as forbidden:
            for operation in (
                "observe",
                "activity",
                "trace",
                "reconcile",
                "snapshot",
                "compact",
                "rename",
            ):
                fields = (
                    {"prompt": "READY"}
                    if operation == "reconcile"
                    else {"name": "another-name"}
                    if operation == "rename"
                    else {}
                )
                result = self.request(SID, operation, **fields)
                self.assertEqual(
                    result["status"],
                    "unavailable",
                    "missing owned identity never wakes",
                )
                self.assertEqual(
                    result["dispatch"], "not_started", "diagnostic has no native effect"
                )
            for operation in ("observe", "activity", "trace", "cancel", "stop"):
                result = self.request(existing, operation)
                self.assertEqual(
                    result["dispatch"], "not_started", "closed diagnostic never resumes"
                )
                self.assertNotEqual(result["status"], "invalid", result)
            forbidden.assert_not_called()

    def test_failed_settings_preserves_the_created_native_identity(self):
        self.trust_fixture()
        with self.assertRaises(self.agy.Unavailable) as caught:
            self.agy.bootstrap(self.ns, str(self.cwd), model="reject-settings", effort="low")
        journal = [
            json.loads(line) for line in (self.home / "native.jsonl").read_text().splitlines()
        ]
        closed = [
            row["params"]["sessionId"] for row in journal if row.get("method") == "session/close"
        ]
        self.assertEqual(
            closed,
            [caught.exception.created_session_id],
            "failed setup retains the exact closed native identity",
        )
        intents = [json.loads(p.read_bytes()) for p in self.ns.state_root().glob("launch-*.json")]
        self.assertEqual(
            [(row["state"], row["session_id"]) for row in intents],
            [("failed", closed[0])],
            "failure intent is recoverable without a new launch",
        )

    def test_managed_pages_filter_and_retain_native_coverage_gap(self):
        from datetime import datetime, timezone
        import uuid

        self.ns.state_root(create=True)
        info = self.cwd.stat()
        ids = [str(uuid.uuid4()) for _ in range(3)]
        for sid, name in zip(ids, ("match-a", "match-b", "other")):
            self.agy.save(
                self.ns,
                {
                    "schema": "harness.agy-session.v1",
                    "namespace": str(self.ns.config),
                    "session_id": sid,
                    "cwd": str(self.cwd),
                    "directory_identity": [info.st_dev, info.st_ino],
                    "name": name,
                    "created_at": datetime.now(timezone.utc).isoformat(),
                },
            )
        request = {
            "protocol": "harness.v1",
            "operation": "sessions",
            "target": {"vendor": "agy"},
            "query": "match-",
            "sort": "name",
            "limit": 1,
        }
        with patch.object(
            self.agy, "native_sessions", return_value=([], False, "fixture-list-unavailable")
        ):
            first = self.call(request)
            second = self.call(dict(request, cursor=first["data"]["next_cursor"]))
        self.assertEqual(
            [row["name"] for result in (first, second) for row in result["data"]["sessions"]],
            ["match-a", "match-b"],
            "query and cursor cannot skip or replay managed sessions",
        )
        self.assertTrue(
            all(result["partial"] and not result["data"]["complete"] for result in (first, second)),
            "owned records cannot prove complete native discovery",
        )

    def test_native_discovery_pages_before_filtering_without_loading_sessions(self):
        self.saved_record()
        second = "00000000-0000-4000-8000-000000000002"
        native = lambda sid, title: {
            "sessionId": sid,
            "cwd": str(self.cwd),
            "title": title,
            "updatedAt": "2026-11-24T00:00:00Z",
        }
        pages = {
            "": {"sessions": [native(SID, "match-z")], "nextCursor": "second"},
            "second": {"sessions": [native(second, "match-a")]},
        }
        (self.home / "list-pages.json").write_text(json.dumps(pages))
        request = {
            "protocol": "harness.v1",
            "operation": "sessions",
            "target": {"vendor": "agy"},
            "sort": "name",
            "query": "match",
            "limit": 1,
        }
        first = self.call(request)
        self.assertTrue(
            first["data"]["native_discovery_complete"],
            "all native pages are observed before Harness keyset sort",
        )
        later = self.call({**request, "cursor": first["data"]["next_cursor"]})
        self.assertEqual(
            [row["name"] for answer in (first, later) for row in answer["data"]["sessions"]],
            ["match-a", "match-z"],
            "native page boundary cannot skip earlier-sorting results",
        )
        journal = [
            json.loads(line)["method"]
            for line in (self.home / "native.jsonl").read_text().splitlines()
        ]
        self.assertEqual(
            journal,
            ["initialize", "session/list", "session/list"] * 2,
            "discovery never creates, loads or resumes a native session",
        )
        pages["second"]["nextCursor"] = "second"
        (self.home / "list-pages.json").write_text(json.dumps(pages))
        incomplete = self.call(request)
        self.assertFalse(
            incomplete["data"]["complete"], "repeated native cursor cannot claim complete discovery"
        )
        self.assertIn(
            "agy-native-list-cursor-invalid",
            incomplete["data"]["coverage_gaps"],
            "native coverage refusal remains explicit",
        )
        pages["second"] = {"sessions": [native(SID, "conflicting-title")]}
        (self.home / "list-pages.json").write_text(json.dumps(pages))
        ambiguous = self.call(request)
        self.assertIn(
            "agy-native-list-ambiguous",
            ambiguous["data"]["coverage_gaps"],
            "conflicting native UUID rows are never silently merged",
        )

    def test_discovery_contention_preserves_managed_rows_and_other_providers(self):
        self.saved_record()
        claude_home, codex_home = self.root / "claude", self.root / "codex"
        claude_home.mkdir()
        codex_home.mkdir()
        with (
            patch.object(h, "claude_home", return_value=claude_home),
            patch.object(h, "codex_home", return_value=codex_home),
            patch.object(
                self.api.maintenance,
                "_installed_cli",
                return_value={"version": None, "source": "fixture"},
            ),
            patch.object(self.api.maintenance, "_installed_desktop", return_value=None),
            patch.object(self.api.core, "_roster", return_value=[]),
            self.ns.settings_lock(),
        ):
            sessions = self.call(
                {"protocol": "harness.v1", "operation": "sessions", "target": {"vendor": "agy"}}
            )
            inventory = self.call({"protocol": "harness.v1", "operation": "inventory"})
            explicit_inventory = self.call(
                {"protocol": "harness.v1", "operation": "inventory", "target": {"vendor": "agy"}}
            )
        self.assertEqual(
            [row["session_id"] for row in sessions["data"]["sessions"]],
            [SID],
            "busy native discovery retains managed session identities",
        )
        self.assertIn(
            "agy-native-list-busy",
            sessions["data"]["coverage_gaps"],
            "contention is an explicit native discovery gap",
        )
        self.assertEqual(
            [row["vendor"] for row in inventory["data"]["providers"]],
            ["claude", "codex"],
            "one busy provider cannot erase other provider inventory",
        )
        self.assertEqual(
            [row["vendor"] for row in explicit_inventory["data"]["providers"]], ["agy"]
        )
        self.assertIn(
            {"vendor": "agy", "reason": "agy-native-list-busy"},
            explicit_inventory["data"]["coverage_gaps"],
        )
        self.assertEqual(
            inventory["cleanup"],
            "not_needed",
            "pre-launch contention has no owned cleanup uncertainty",
        )
        with self.agy.harness_lock.session_lock("agy", SID, self.ns.config):
            scoped = self.call(
                {
                    "protocol": "harness.v1",
                    "operation": "quiescence",
                    "scope": {"targets": [{"vendor": "agy", "session_id": SID}]},
                }
            )
        self.assertEqual(
            (scoped["data"]["scope"]["members"][0]["reason"], scoped["cleanup"]),
            ("session-busy", "not_needed"),
            "session-lock contention is unknown activity, not unknown cleanup",
        )

    def test_large_native_log_retains_useful_content_and_attempt_evidence(self):
        record = self.saved_record()
        record["attempts"] = [{"correlation": "retained-attempt", "state": "possible"}]
        self.agy.save(self.ns, record)
        logs = self.config / "brain" / SID / ".system_generated" / "logs"
        logs.mkdir(parents=True)
        (logs / "transcript.jsonl").write_bytes(
            self.agy.encode(
                {
                    "step_index": 1,
                    "created_at": "2026-11-24T00:00:00Z",
                    "type": "MODEL",
                    "content": "useful " * 15000,
                }
            )
            + b"\n"
        )
        result = self.request(SID, "trace", max_bytes=8192)
        self.assertTrue(
            result["data"]["records"][0]["content"],
            "oversized newest native row still has useful bounded display content",
        )
        self.assertEqual(
            result["data"]["attempts"][0]["correlation"],
            "retained-attempt",
            "native bulk cannot evict critical managed attempt evidence",
        )
        self.assertTrue(
            result["data"]["records"][0]["truncated"],
            "shortened native display row is explicitly marked",
        )
        self.assertLessEqual(
            len(self.agy.encode(result)),
            8192,
            "total serialized log reply includes metadata within caller bound",
        )

    def test_native_discovery_cleanup_refusal_is_not_reported_as_not_needed(self):
        agy = self.agy
        close = agy.ACP.close

        def unverified(child):
            close(child)  # Reap the synthetic child; model an unverified protocol close.
            raise agy.Unavailable("agy-native-close-unverified")

        with patch.object(agy.ACP, "close", unverified):
            answer = self.call(
                {"protocol": "harness.v1", "operation": "sessions", "target": {"vendor": "agy"}}
            )
        self.assertEqual(
            answer["cleanup"], "failed", "discovery transport cleanup failure remains visible"
        )
        self.assertFalse(answer["data"]["complete"], "failed cleanup cannot qualify discovery")
        self.assertIn("agy-native-list-cleanup-unverified", answer["data"]["coverage_gaps"])

    def test_native_config_directory_modes_preserve_permissions(self):
        self.home.chmod(0o755)
        self.config.chmod(0o755)
        result = self.call(self.trust_request())
        self.assertEqual(
            result["status"], "ok", "native owned non-writable config directories are safe"
        )
        self.assertEqual(
            self.config.stat().st_mode & 0o777,
            0o755,
            "preflight never changes directory permissions",
        )
        self.config.chmod(0o777)
        result = self.call(self.trust_request())
        self.assertEqual(
            (result["status"], result["dispatch"], result["data"]),
            ("unavailable", "not_started", {}),
            "others-writable configuration cannot yield a plan",
        )
        self.config.rename(self.home / "config-away")
        missing = self.call(self.trust_request())
        self.assertEqual(
            missing["reason"],
            "agy-config-directory-unavailable",
            "missing native config has named refusal",
        )

    def test_socket_trickle_cannot_renew_the_total_deadline(self):
        import socket
        import threading

        reader, writer = socket.socketpair()

        def trickle():
            try:
                for part in [b" "] * 8 + [b"{}\n"]:
                    writer.sendall(part)
                    time.sleep(0.03)
            except OSError:
                pass
            finally:
                writer.close()

        peer = threading.Thread(target=trickle)
        peer.start()
        try:
            with self.assertRaises(TimeoutError, msg="trickle cannot extend whole-call deadline"):
                self.agy.socket_line(reader, time.monotonic() + 0.07)
        finally:
            reader.close()
            peer.join(2)
        self.assertFalse(peer.is_alive(), "finite peer cleanup completed")
        reader, writer = socket.socketpair()
        try:
            writer.sendall(b"{}\n{}\n")
            with self.assertRaisesRegex(self.agy.Unavailable, "agy-multiple-socket-frames"):
                self.agy.socket_line(reader, time.monotonic() + 1)
        finally:
            reader.close()
            writer.close()

    def test_inventory_reports_managed_gap_without_failing_public_status(self):
        with (
            patch.object(self.api.maintenance, "_installed_cli", return_value=None),
            patch.object(
                self.agy, "native_sessions", return_value=([], False, "agy-native-list-unavailable")
            ),
        ):
            result = self.call(
                {"protocol": "harness.v1", "operation": "inventory", "target": {"vendor": "agy"}}
            )
        self.assertEqual(result["status"], "ok", "empty agy inventory must not fail public status")
        self.assertIn(
            "agy-native-list-unavailable",
            result["data"]["providers"][0]["coverage_gaps"],
        )

    def test_encoded_prompt_limit_precedes_pending_or_attempt(self):
        child, sid = self.connection()
        before = dict(child.pending)
        with self.assertRaisesRegex(self.agy.Unavailable, "agy-message-limit"):
            child.send(
                "session/prompt",
                {"sessionId": sid, "prompt": [{"type": "text", "text": "\x01" * 65536}]},
            )
        self.assertEqual(
            child.pending, before, "no pending request before complete encoding validation"
        )
        child.request(
            "session/prompt", {"sessionId": sid, "prompt": [{"type": "text", "text": "READY"}]}, 2
        )

    def test_live_runtime_drift_allows_stop_but_unknown_cleanup_never_revives(self):
        self.trust_fixture()
        record = self.agy.bootstrap(self.ns, str(self.cwd))
        sid = record["session_id"]
        stopped = False
        try:
            record["runtime_source"] = "different-source"
            self.agy.save(self.ns, record)
            self.assertEqual(
                self.request(sid, "activity")["status"],
                "ok",
                "live nonce remains observable despite artifact drift",
            )
            self.assertEqual(
                self.request(sid, "stop")["cleanup"],
                "ok",
                "runtime drift cannot strand owned cleanup",
            )
            stopped = True
            record = self.agy.load(self.ns, sid)
            record.update(frontend="failed", cleanup="unverified")
            self.agy.save(self.ns, record)
            with patch.object(
                subprocess, "Popen", side_effect=AssertionError("unverified cleanup launched again")
            ):
                result = self.request(
                    sid, "deliver", prompt="READY", correlation="uncertain-cleanup"
                )
            self.assertEqual(
                result["reason"],
                "agy-frontend-outcome-uncertain",
                "unknown native cleanup blocks a second connection",
            )
        finally:
            if not stopped:
                self.request(sid, "stop")

    def test_stale_managed_record_does_not_hide_valid_rows(self):
        import uuid

        self.ns.state_root(create=True)
        info = self.cwd.stat()
        valid, stale = str(uuid.uuid4()), str(uuid.uuid4())
        row = {
            "schema": "harness.agy-session.v1",
            "namespace": str(self.ns.config),
            "cwd": str(self.cwd),
            "directory_identity": [info.st_dev, info.st_ino],
            "name": "fixture",
            "created_at": self.agy.now(),
        }
        self.agy.save(self.ns, {**row, "session_id": valid})
        link = self.root / "stale-link"
        link.symlink_to(self.cwd)
        self.agy.save(self.ns, {**row, "session_id": stale, "cwd": str(link)})
        result = self.call(
            {"protocol": "harness.v1", "operation": "sessions", "target": {"vendor": "agy"}}
        )
        self.assertEqual(
            [r["session_id"] for r in result["data"]["sessions"]],
            [valid],
            "valid managed rows survive stale neighbor",
        )
        self.assertEqual(
            result["data"]["skipped"]["identity_mismatch"], 1, "stale identity gap is counted"
        )
        self.assertTrue(result["partial"], "gap cannot claim complete inventory")

    def test_creation_checks_binary_and_trust_before_one_native_start(self):
        before = self.settings.read_bytes()
        with patch.dict(os.environ, {"HARNESS_AGY_BIN": str(self.root / "absent")}):
            missing = self.api.new_worker_creation(
                h, "agy", "READY", "fixture-model", "low", cwd=str(self.cwd), name="agy-test"
            )
        self.assertEqual(
            missing["reason"], "agy-executable-unavailable", "missing binary refuses before trust"
        )
        self.assertEqual(
            self.settings.read_bytes(), before, "missing executable cannot change trust"
        )
        observed = []

        def launch(*args, **kwargs):
            observed.append(json.loads(self.settings.read_bytes()))
            return SID

        with patch.object(self.agy, "new", side_effect=launch):
            result = self.api.new_worker_creation(
                h, "agy", "READY", "fixture-model", "low", cwd=str(self.cwd), name="agy-test"
            )
        self.assertEqual(len(observed), 1, "one creation invokes one native launch")
        self.assertIn(
            str(self.cwd), observed[0]["trustedWorkspaces"], "exact trust precedes native launch"
        )
        self.assertEqual(result["session_id"], SID, "creation retains exact native identity")
        import contextlib
        import io

        self.settings.write_bytes(before)
        observed.clear()
        output = io.StringIO()
        with patch.object(self.agy, "new", side_effect=launch), contextlib.redirect_stdout(output):
            code = cli.main(
                [
                    "new",
                    "agy",
                    "READY",
                    "--model",
                    "fixture-model",
                    "--effort",
                    "low",
                    "--cwd",
                    str(self.cwd),
                    "--name",
                    "agy-cli",
                    "--json",
                ]
            )
        self.assertEqual(code, 0, "direct CLI uses the same qualified creation core")
        self.assertEqual(len(observed), 1, "CLI launches once")
        self.assertIn(str(self.cwd), observed[0]["trustedWorkspaces"], "CLI trusts exact cwd first")
        self.assertEqual(json.loads(output.getvalue())["session_id"], SID)

    def test_partial_native_write_poison_closes_instead_of_sending_again(self):
        child, sid = self.connection()
        original_write = os.write
        writes = []

        def broken_write(fd, body):
            writes.append(len(body))
            if len(writes) == 1:
                return original_write(fd, body[:1])
            raise BrokenPipeError("fixture partial write")

        with patch.object(os, "write", side_effect=broken_write):
            with self.assertRaises(self.agy.NativeWriteError) as caught:
                child.send(
                    "session/prompt",
                    {"sessionId": sid, "prompt": [{"type": "text", "text": "READY"}]},
                )
        self.assertTrue(caught.exception.possible, "partial native frame must remain possible")
        with self.assertRaisesRegex(self.agy.Unavailable, "agy-native-write-poisoned"):
            child.send("session/prompt", {"sessionId": sid, "prompt": []})
        child.close()
        self.assertTrue(child.closed, "poisoned native stream is cleaned without more frames")

    def test_reconcile_binds_failed_resume_cleanup_to_the_pre_input_delivery(self):
        self.trust_fixture()
        sid = self.agy.bootstrap(self.ns, str(self.cwd))["session_id"]
        self.assertEqual(self.request(sid, "stop")["cleanup"], "ok")
        (self.home / "stall-resume").touch()
        delivery = {"prompt": "Never submitted", "correlation": "stalled-resume"}
        initial = self.request(sid, "deliver", timeout_seconds=1, **delivery)
        self.assertEqual(
            (initial["status"], initial["dispatch"], initial["reason"]),
            ("uncertain", "not_started", "agy-startup-uncertain"),
        )
        initial_resume = initial["data"]["lifecycle"]["resume"]
        receipt = Path(initial_resume["intent"])
        self.until(lambda: json.loads(receipt.read_bytes())["state"] == "failed")
        result = self.request(sid, "reconcile", **delivery)
        self.assertEqual(
            (result["dispatch"], result["cleanup"]),
            ("not_started", "ok"),
            "EXACT_PREINPUT_CLEANUP_MISSING",
        )
        self.assertFalse(result["partial"] or result["truncated"])
        self.assertEqual(
            result["data"]["lifecycle"]["resume"]["generation"],
            initial_resume["generation"],
        )
        for change in ({"correlation": "different"}, {"prompt": "Different bytes"}):
            result = self.request(sid, "reconcile", **{**delivery, **change})
            self.assertEqual((result["status"], result["dispatch"]), ("uncertain", "possible"))
        journal = [
            json.loads(line) for line in (self.home / "native.jsonl").read_text().splitlines()
        ]
        self.assertNotIn("session/prompt", [row.get("method") for row in journal])
        key = self.agy.digest([sid, delivery["correlation"]])
        (self.ns.state_root() / f"attempt-{key}.json").touch()
        result = self.request(sid, "reconcile", **delivery)
        self.assertEqual((result["status"], result["dispatch"]), ("uncertain", "possible"))

    def test_startup_deadline_reaches_frontend_and_retains_resume_intent(self):
        self.trust_fixture()
        self.binary.write_text(
            FAKE.replace("#!PYTHON", "#!" + sys.executable).replace(
                "for line in sys.stdin:",
                "import time; time.sleep(1.0); sys.exit(0)\nfor line in sys.stdin:",
            )
        )
        lifecycle = {}
        with self.assertRaises(self.agy.Unavailable) as caught:
            self.agy.bootstrap(self.ns, str(self.cwd), seconds=0.25, lifecycle=lifecycle)
        self.assertEqual(
            str(caught.exception),
            "agy-startup-uncertain",
            "caller deadline remains uncertain until owned cleanup",
        )
        self.assertEqual(
            (lifecycle["attempted"], lifecycle["outcome"]),
            (True, "uncertain"),
            "attempted lifecycle cannot be reported untouched",
        )
        intent_path = Path(caught.exception.launch_intent)
        self.until(lambda: json.loads(intent_path.read_bytes()).get("state") == "failed")
        terminal = json.loads(intent_path.read_bytes())
        self.assertIn(
            terminal["cleanup"],
            {"completed", "not_needed"},
            "expired setup records positive cleanup or proves no native startup",
        )
        self.assertNotIn(
            terminal["reason"],
            {"agy-frontend-failed", "ok"},
            "specific startup failure is retained",
        )
        journal_path = self.home / "native.jsonl"
        if journal_path.exists():
            journal = [json.loads(line) for line in journal_path.read_text().splitlines()]
        else:
            # Import/scheduling can exhaust the deadline before the fake CLI
            # receives initialize. Positive terminal intent is still required.
            self.assertIsNone(terminal["session_id"], "no identity was created before expiry")
            journal = []
        self.assertFalse(
            any(row.get("method") == "session/new" for row in journal),
            "expired initialization cannot create later",
        )

    def test_uncertain_resume_is_fenced_before_spawn_and_stale_intent_cannot_launch(self):
        self.trust_fixture()
        self.binary.write_text(
            FAKE.replace("#!PYTHON", "#!" + sys.executable).replace(
                "if method == 'initialize':",
                "if method == 'initialize':\n        if (root / 'slow').exists():\n            import time; time.sleep(0.4)",
            )
        )
        sid = self.agy.bootstrap(self.ns, str(self.cwd))["session_id"]
        self.assertEqual(self.request(sid, "stop")["cleanup"], "ok")
        (self.home / "slow").touch()
        real_spawn = subprocess.Popen
        observed = []
        deferred = []

        def spawn(argv, **kwargs):
            starting = self.agy.load(self.ns, sid)
            self.assertEqual(
                (starting["frontend"], starting["cleanup"]),
                ("starting", "pending"),
                "resume is durable before any frontend spawn",
            )
            intent = json.loads(Path(argv[-1]).read_bytes())
            self.assertEqual(starting["nonce"], intent["nonce"], "fence binds exact generation")
            self.assertEqual(starting["launch_intent"], argv[-1], "fence binds launch receipt")
            observed.append(starting)
            deferred.append((argv, kwargs))
            # Hold the frontend before exec, not for an assumed scheduling
            # interval. No real process exists until after the fenced assertion.
            from unittest.mock import Mock

            return Mock(poll=lambda: None)

        with patch.object(subprocess, "Popen", side_effect=spawn):
            with self.assertRaisesRegex(self.agy.Unavailable, "agy-startup-uncertain") as caught:
                self.agy.bootstrap(self.ns, str(self.cwd), session_id=sid, seconds=0.08)
        intent_path = Path(caught.exception.launch_intent)
        with patch.object(subprocess, "Popen") as forbidden:
            response = self.request(sid, "deliver", prompt="NEVER", correlation="pending-resume")
            self.assertEqual(response["reason"], "agy-frontend-outcome-uncertain")
            forbidden.assert_not_called()
        self.assertEqual(len(deferred), 1)
        expired = real_spawn(deferred[0][0], **deferred[0][1])
        self.assertNotEqual(expired.wait(timeout=5), 0, "expired frontend cannot start native work")
        self.until(
            lambda: (
                json.loads(intent_path.read_bytes()).get("state") == "failed"
                and self.agy.load(self.ns, sid)["frontend"] == "failed"
            )
        )
        terminal = self.agy.load(self.ns, sid)
        self.assertEqual(
            (terminal["frontend"], terminal["cleanup"], terminal["nonce"]),
            ("failed", "completed", observed[0]["nonce"]),
            "only this generation's verified cleanup releases startup fencing",
        )
        with patch.object(self.agy, "ACP") as forbidden:
            with self.assertRaisesRegex(self.agy.Unavailable, "agy-startup-identity-mismatch"):
                self.agy.frontend(intent_path)
            forbidden.assert_not_called()
        self.assertEqual(
            self.agy.load(self.ns, sid), terminal, "stale intent cannot rewrite record"
        )
        (self.home / "slow").unlink()
        resumed = self.agy.bootstrap(self.ns, str(self.cwd), session_id=sid)
        try:
            self.assertEqual(resumed["session_id"], sid, "cleaned failure permits exact resume")
        finally:
            self.assertEqual(self.request(sid, "stop")["cleanup"], "ok")

    def test_session_attempt_ring_does_not_impose_lifetime_input_quota(self):
        self.trust_fixture()
        record = self.agy.bootstrap(self.ns, str(self.cwd))
        sid = record["session_id"]
        try:
            for index in range(33):
                response = self.request(
                    sid, "deliver", prompt="READY", correlation="ring-" + str(index)
                )
                self.assertEqual(
                    response["status"], "ok", "completed history is not a lifetime input quota"
                )
                self.until(
                    lambda: (
                        self.request(sid, "activity")["data"].get("activity", {}).get("state")
                        == "idle"
                    )
                )
            trace = self.request(sid, "trace", max_bytes=1024)
            self.assertEqual(
                trace["data"]["attempt_count"], 33, "cumulative attempt count is retained"
            )
            self.assertGreater(
                trace["data"]["attempts_omitted"], 0, "bounded history reports an explicit gap"
            )
            self.assertLessEqual(
                self.api.core._encoded(trace) + 1, 1024, "entire evidence envelope remains bounded"
            )
        finally:
            self.assertEqual(self.request(sid, "stop")["cleanup"], "ok")

    def test_trust_final_compare_and_lost_readback_keep_effect_truth(self):
        plan = self.call(self.trust_request())["data"]["plan"]
        snapshot = self.agy._store.trust_snapshot
        calls = []
        changed = {**self.seed, "independent": "native-save"}

        def concurrent_save(*args, **kwargs):
            calls.append(1)
            if len(calls) == 3:
                self.settings.write_text(json.dumps(changed))
            return snapshot(*args, **kwargs)

        with patch.object(self.agy._store, "trust_snapshot", side_effect=concurrent_save):
            refused = self.apply(plan, "raced")
        self.assertEqual(
            (refused["reason"], refused["dispatch"]),
            ("trust-config-changed", "not_started"),
            "final compare preserves concurrent save",
        )
        self.assertEqual(
            json.loads(self.settings.read_bytes()),
            changed,
            "prewrite refusal cannot replace independent settings",
        )
        plan = self.call(self.trust_request())["data"]["plan"]
        replace = os.replace

        def lose_readback(source, target, **kwargs):
            replace(source, target, **kwargs)
            if Path(target) == self.settings or (
                kwargs.get("dst_dir_fd") is not None and target == self.settings.name
            ):
                self.settings.write_text(json.dumps(changed))

        with patch.object(os, "replace", side_effect=lose_readback):
            uncertain = self.apply(plan, "lost-readback")
        self.assertEqual(
            (uncertain["status"], uncertain["dispatch"], uncertain["reason"]),
            ("uncertain", "possible", "trust-write-unverified"),
            "possible trust write cannot become untouched refusal",
        )
        self.assertTrue(
            Path(uncertain["data"]["trust"]["receipt"]).is_file(),
            "possible effect retains its exact receipt",
        )

    def test_settings_lock_contention_and_protected_scope_are_explicit(self):
        for scope in (Path.home(), Path("/"), self.home):
            response = self.call(self.trust_request(cwd=str(scope), managed_directory=str(scope)))
            self.assertEqual(
                response["reason"],
                "trust-protected-scope",
                "protected scope cannot yield trust plan",
            )
            self.assertNotIn("plan", response["data"])
        plan = self.call(self.trust_request())["data"]["plan"]
        with self.ns.settings_lock():
            response = self.apply(plan, "busy")
        self.assertEqual(
            (response["status"], response["dispatch"], response["reason"]),
            ("unavailable", "not_started", "session-busy"),
            "namespace contention retains typed reason",
        )

    def test_public_delivery_preserves_frontend_possible_failure(self):
        self.trust_fixture()
        record = self.agy.bootstrap(self.ns, str(self.cwd))
        sid = record["session_id"]
        try:

            def reply(ns, record, operation, *args, **kwargs):
                return (
                    {"status": "ok", "activity": "idle"}
                    if operation == "status"
                    else {
                        "status": "unavailable",
                        "reason": "agy-native-write",
                        "dispatch": "possible",
                    }
                )

            with patch.object(self.agy, "socket_request", side_effect=reply):
                response = self.request(
                    sid, "deliver", prompt="READY", correlation="possible-input"
                )
            self.assertEqual(
                (response["status"], response["dispatch"], response["reason"]),
                ("uncertain", "possible", "agy-native-write"),
                "frontend failure after possible bytes preserves uncertainty and reason",
            )
        finally:
            self.assertEqual(self.request(sid, "stop")["cleanup"], "ok")

    def test_native_parent_exit_cleans_preobserved_same_group_helper(self):
        fixture = FAKE.replace("#!PYTHON", "#!" + sys.executable).replace(
            "if method == 'initialize':",
            "if method == 'initialize':\n        import subprocess\n        helper = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(2)'])\n        (root / 'helper.pid').write_text(str(helper.pid))",
        )
        self.binary.write_text(fixture)
        child = self.agy.ACP(self.ns, str(self.cwd))
        child.setup(str(self.cwd))
        failure = None
        try:
            child.close()
        except self.agy.Unavailable as exc:
            failure = str(exc)
        finally:
            # The disposable helper has its own two-second exit deadline even
            # when challenging the old broken cleanup implementation.
            end = time.monotonic() + 3
            while child.process_tree()[0] and time.monotonic() < end:
                child.process.poll()
                time.sleep(0.02)
        self.assertIsNone(failure, "parent exit cannot abandon its preobserved owned helper")
        self.assertTrue(child.closed, "group cleanup is positively attested")

    def test_existing_provider_endpoint_and_control_contracts_remain_explicit(self):
        request = {
            "protocol": "harness.v1",
            "operation": "observe",
            "target": {"vendor": "claude", "session_id": SID, "endpoint": "unix:///fixture"},
        }
        self.api.validate(request, h)
        with self.assertRaises(ValueError, msg="Claude activity still rejects endpoint"):
            self.api.validate({**request, "operation": "activity"}, h)
        for vendor in ("claude", "codex"):
            _, action, args = cli.parse_cli(["cancel", vendor, SID])
            with patch.object(
                self.api, "resolve_cli_target", return_value={"vendor": vendor, "session_id": SID}
            ):
                with self.assertRaisesRegex(
                    h.HarnessError,
                    "cancel is unavailable",
                    msg="CLI cancel cannot traceback or invoke another provider",
                ):
                    cli._cli_existing(vendor, action, args)
            result = self.call(
                {
                    "protocol": "harness.v1",
                    "operation": "cancel",
                    "target": {
                        "vendor": vendor,
                        "session_id": SID,
                        **({"endpoint": "unix:///fixture"} if vendor == "codex" else {}),
                    },
                }
            )
            self.assertEqual(
                (result["status"], result["dispatch"], result["reason"]),
                ("unavailable", "not_started", "operation-unavailable"),
                "new control cannot fall through to another native provider",
            )

    def test_atomic_record_replacement_keeps_coherent_private_snapshot(self):
        self.ns.state_root(create=True)
        info = self.cwd.stat()
        row = {
            "schema": "harness.agy-session.v1",
            "namespace": str(self.ns.config),
            "session_id": SID,
            "cwd": str(self.cwd),
            "directory_identity": [info.st_dev, info.st_ino],
            "name": "before",
        }
        self.agy.save(self.ns, row)
        read = os.read

        def replace_during_read(fd, maximum):
            self.agy.save(self.ns, {**row, "name": "after"})
            return read(fd, maximum)

        with patch.object(os, "read", side_effect=replace_during_read):
            observed = self.agy.load(self.ns, SID)
        self.assertEqual(
            observed["name"], "before", "atomic unlink preserves coherent open snapshot"
        )
        self.assertEqual(
            self.agy.load(self.ns, SID)["name"],
            "after",
            "next observation sees complete replacement",
        )
        fstat = os.fstat
        replaced = []

        def replace_before_first_stat(fd):
            if not replaced:
                replaced.append(True)
                self.agy.save(self.ns, {**row, "name": "newest"})
            return fstat(fd)

        with patch.object(os, "fstat", side_effect=replace_before_first_stat):
            observed = self.agy.load(self.ns, SID)
        self.assertEqual(
            observed["name"], "after", "unlink before first stat retains the opened snapshot"
        )
        self.assertEqual(
            self.agy.load(self.ns, SID)["name"],
            "newest",
            "replacement before first stat is visible on the next read",
        )

    def test_tos_supported_acp_boundary_and_no_bypass_flags(self):
        self.trust_fixture()
        record = self.agy.bootstrap(
            self.ns, str(self.cwd), model="fixture-model", effort="low", execution_mode="auto"
        )
        sid = record["session_id"]
        try:
            argv = json.loads((self.home / "argv.json").read_text())
            self.assertEqual(
                argv[1:],
                ["acp", "--gemini-dir", str(self.home), "--app-data-dir", "antigravity-cli"],
                "supported ACP argv only, with no bypass or spoofing flags",
            )
            journal = [
                json.loads(line) for line in (self.home / "native.jsonl").read_text().splitlines()
            ]
            init = next(row for row in journal if row.get("method") == "initialize")
            self.assertEqual(
                init["params"],
                {
                    "protocolVersion": 1,
                    "clientCapabilities": {},
                    "clientInfo": {"name": "harness", "version": "0.1.1"},
                },
                "initialize must identify harness honestly with empty clientCapabilities",
            )
            created = next(row for row in journal if row.get("method") == "session/new")
            self.assertEqual(created["params"]["mcpServers"], [])
            with patch.object(self.api.maintenance, "_fetch_release") as fetch:
                rel = self.call(
                    {
                        "protocol": "harness.v1",
                        "operation": "release_check",
                        "target": {"vendor": "agy"},
                        "components": ["cli"],
                    }
                )
            fetch.assert_not_called()
            self.assertEqual(rel["data"]["components"][0]["reason"], "release-source-unqualified")
        finally:
            self.request(sid, "stop")

    def test_clean_auto_resume_restores_confirmed_mode_and_preserves_non_auto(self):
        self.trust_fixture()
        record = self.agy.bootstrap(
            self.ns, str(self.cwd), model="fixture-model", effort="low", execution_mode="auto"
        )
        sid = record["session_id"]
        try:
            self.assertEqual(self.request(sid, "stop")["cleanup"], "ok")
            resumed = self.request(sid, "deliver", prompt="AFTER-STOP", correlation="auto-revive-1")
            self.assertEqual(
                resumed["status"],
                "ok",
                "clean Auto revival restores confirmed mode on fresh ACP connection",
            )
            self.assertEqual(
                self.agy.load(self.ns, sid)["selected_settings"]["execution_mode"],
                "auto",
            )
            journal = [
                json.loads(line) for line in (self.home / "native.jsonl").read_text().splitlines()
            ]
            resume_index = next(
                i for i, row in enumerate(journal) if row.get("method") == "session/resume"
            )
            setters = [
                (row["params"]["configId"], row["params"]["value"])
                for row in journal[resume_index:]
                if row.get("method") == "session/set_config_option"
            ]
            self.assertIn(("mode", "auto"), setters)
            self.assertEqual(self.request(sid, "stop")["cleanup"], "ok")
            (self.home / "reject-config").touch()
            blocked = self.request(
                sid, "deliver", prompt="MUST_NOT_SEND", correlation="auto-revive-rejected"
            )
            self.assertNotEqual(blocked["status"], "ok")
            journal = [
                json.loads(line) for line in (self.home / "native.jsonl").read_text().splitlines()
            ]
            self.assertFalse(
                any(
                    row.get("method") == "session/prompt"
                    and row["params"]["prompt"][0]["text"] == "MUST_NOT_SEND"
                    for row in journal
                ),
                "rejected Auto restore on resume must fail closed without sending prompt",
            )
        finally:
            if (self.home / "reject-config").exists():
                (self.home / "reject-config").unlink()
            self.request(sid, "stop")
        non_auto = self.agy.bootstrap(
            self.ns, str(self.cwd), model="fixture-model", effort="low", execution_mode=None
        )
        sid2 = non_auto["session_id"]
        try:
            self.assertEqual(self.request(sid2, "stop")["cleanup"], "ok")
            (self.home / "native.jsonl").unlink()
            revived = self.request(sid2, "deliver", prompt="KEEP-DEFAULT", correlation="non-auto-1")
            self.assertEqual(revived["status"], "ok", revived)
            journal = [
                json.loads(line) for line in (self.home / "native.jsonl").read_text().splitlines()
            ]
            setters = [
                row["params"]["configId"]
                for row in journal
                if row.get("method") == "session/set_config_option"
            ]
            self.assertNotIn("mode", setters, "non-Auto session revival never promotes mode")
        finally:
            self.request(sid2, "stop")

    def test_1_5_22_canceled_transcript_rows_multihunk_permission_and_resume_rejection(self):
        self.trust_fixture()
        (self.home / "transcript-enabled").touch()
        (self.home / "compact-enabled").touch()
        (self.home / "canceled-step-in-transcript").touch()
        record = self.agy.bootstrap(
            self.ns, str(self.cwd), model="fixture-model", effort="low", execution_mode="auto"
        )
        sid = record["session_id"]
        try:
            self.assertEqual(
                self.request(sid, "deliver", prompt="observations", correlation="obs-1")["status"],
                "ok",
            )
            self.until(lambda: self.request(sid, "observe")["data"]["activity"]["state"] == "idle")
            # Canceled step before CHECKPOINT does not break compact_status or reconcile.
            compacted = self.request(sid, "compact", correlation="cmp-cancel-row")
            boundary_id = compacted["data"]["compaction"]["boundary_id"]
            status = (
                compacted
                if compacted["data"]["compaction"]["terminal"] == "completed"
                else self.until(
                    lambda: (
                        res
                        if (
                            res := self.request(
                                sid, "compact_status", compaction={"boundary_id": boundary_id}
                            )
                        )["data"]["compaction"]["terminal"]
                        == "completed"
                        else None
                    )
                )
            )
            self.assertEqual(status["data"]["compaction"]["terminal"], "completed", status)
            self.until(lambda: self.request(sid, "observe")["data"]["activity"]["state"] == "idle")
            reconciled = self.request(sid, "reconcile", prompt="observations", correlation="obs-1")
            self.assertEqual(reconciled["dispatch"], "confirmed", reconciled)
            # Multi-hunk edit_file permission preview (within and exceeding MAX_ACTION_BYTES).
            self.request(sid, "deliver", prompt="permission-multihunk", correlation="mh-1")
            observed = self.until(
                lambda: (
                    res
                    if (res := self.request(sid, "observe"))["data"]["permissions"][
                        "observed_count"
                    ]
                    == 1
                    else None
                )
            )
            req = observed["data"]["permissions"]["requests"][0]
            self.assertTrue(
                req["action_complete"],
                "multihunk diff preview establishes complete action inspection",
            )
            self.assertEqual(len(req["action"]["content"]), 2)
            self.assertEqual(self.request(sid, "cancel")["status"], "ok")
            self.until(lambda: self.request(sid, "observe")["data"]["activity"]["state"] == "idle")
            self.request(
                sid, "deliver", prompt="permission-multihunk-oversized", correlation="mh-big"
            )
            observed = self.until(
                lambda: (
                    res
                    if (res := self.request(sid, "observe"))["data"]["permissions"][
                        "observed_count"
                    ]
                    == 1
                    else None
                )
            )
            big = observed["data"]["permissions"]["requests"][0]
            self.assertFalse(big["action_complete"])
            self.assertIsNone(big["action"])
            self.assertEqual(self.request(sid, "cancel")["status"], "ok")
            self.until(lambda: self.request(sid, "observe")["data"]["activity"]["state"] == "idle")
            journal = [
                json.loads(line) for line in (self.home / "native.jsonl").read_text().splitlines()
            ]
            perm_replies = [row for row in journal if row.get("id") in {"perm-mh-1", "perm-mh-big"}]
            self.assertEqual(len(perm_replies), 2)
            self.assertTrue(
                all(row["result"] == {"outcome": {"outcome": "cancelled"}} for row in perm_replies),
                "multihunk permission cancel emits only cancelled",
            )
            # JSON-RPC -32002 on session/resume fails cleanly without session/new fallback.
            self.assertEqual(self.request(sid, "stop")["cleanup"], "ok")
            (self.home / "native.jsonl").unlink()
            (self.home / "reject-resume").touch()
            rejected = self.request(
                sid, "deliver", prompt="AFTER-32002", correlation="resume-32002"
            )
            self.assertNotEqual(rejected["status"], "ok")
            self.assertEqual(rejected["reason"], "agy-native-rejected")
            journal = [
                json.loads(line) for line in (self.home / "native.jsonl").read_text().splitlines()
            ]
            self.assertFalse(
                any(row.get("method") == "session/new" for row in journal),
                "resume -32002 rejection refuses without new-session fallback",
            )
        finally:
            if (self.home / "reject-resume").exists():
                (self.home / "reject-resume").unlink()
            self.request(sid, "stop")

    def test_agy_close_terminates_garbage_stdout_child_and_pump_splits_adjacent_frames(self):
        script = self.root / "garbage-agy"
        script.write_text(
            "#!"
            + sys.executable
            + "\nimport signal, sys, time\n"
            + "for _ in sys.stdin:\n    pass\n"
            + "sys.stdout.write('NOT-JSON-GARBAGE\\n')\n"
            + "sys.stdout.flush()\n"
            + "time.sleep(30)\n"
        )
        script.chmod(0o700)
        with patch.dict(os.environ, {"HARNESS_AGY_BIN": str(script)}):
            child = self.agy.ACP(self.ns, str(self.cwd))
            try:
                child.close()
            finally:
                if child.process.poll() is None:
                    child.process.kill()
                    child.process.wait(timeout=2)
        self.assertTrue(child.closed)
        self.assertIsNotNone(child.process.poll())
        self.assertTrue(child.process.stdout.closed)
        self.assertTrue(child.process.stderr.closed)

        # Adjacent valid frames whose combined pipe read exceeds MAX_JSON still parse cleanly.
        import threading
        from types import SimpleNamespace

        r_fd, w_fd = os.pipe()
        writer = os.fdopen(w_fd, "wb", buffering=0)
        reader = os.fdopen(r_fd, "rb", buffering=0)
        dummy = object.__new__(self.agy.ACP)
        dummy.session_id = SID
        dummy.process = SimpleNamespace(poll=lambda: None)
        dummy.buffer = bytearray()
        dummy.scanned_prefix = 0
        dummy.receive_failure = None
        dummy.output_bytes = 0
        dummy.pending = {
            0: {"method": "session/prompt", "state": "possible"},
            1: {"method": "session/prompt", "state": "possible"},
            2: {"method": "session/prompt", "state": "possible"},
        }
        dummy.events = []
        dummy.event_count = 0
        dummy.permissions = {}
        dummy.observations = {}
        dummy.cancelling = False
        dummy.draining_cancel = False
        dummy.write_closed = True
        dummy.setup_deadline = None
        dummy.selector = self.agy.selectors.DefaultSelector()
        dummy.selector.register(reader, self.agy.selectors.EVENT_READ, "stdout")

        def safe_write(payload):
            try:
                writer.write(payload)
            except OSError:
                pass

        try:
            frame0 = (
                json.dumps({"jsonrpc": "2.0", "id": 0, "result": {"pad": "z" * 65450}}).encode()
                + b"\n"
            )
            frame1 = (
                json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"pad": "a" * 230000}}).encode()
                + b"\n"
            )
            frame2 = (
                json.dumps({"jsonrpc": "2.0", "id": 2, "result": {"pad": "b" * 60000}}).encode()
                + b"\n"
            )
            self.assertGreater(len(frame1) + len(frame2), self.agy.MAX_JSON)
            feeder = threading.Thread(
                target=safe_write, args=(frame0 + frame1 + frame2,), daemon=True
            )
            feeder.start()
            for _ in range(50):
                dummy.pump(0.05)
                if dummy.pending[2]["state"] == "completed":
                    break
            feeder.join(timeout=2)
            self.assertEqual(dummy.pending[0]["state"], "completed")
            self.assertEqual(dummy.pending[1]["state"], "completed")
            self.assertEqual(dummy.pending[2]["state"], "completed")
        finally:
            dummy.selector.close()
            if not reader.closed:
                reader.close()
            if not writer.closed:
                writer.close()

    def test_agy_unavailable_is_translated_at_api_and_cli_seams(self):
        # 1. Post-apply trust_snapshot failure in new_worker_creation translates and persists receipt.
        real_snapshot = self.agy._store.trust_snapshot
        calls = [0]

        def fail_on_recheck(*args, **kwargs):
            calls[0] += 1
            if calls[0] == 5:
                raise self.agy.Unavailable("trust-config-invalid")
            return real_snapshot(*args, **kwargs)

        receipt_path = self.root / "creation-receipt.json"
        with patch.object(self.agy._store, "trust_snapshot", side_effect=fail_on_recheck):
            outcome = self.api.new_worker_creation(
                h,
                "agy",
                "hello",
                "fixture-model",
                "low",
                cwd=str(self.cwd),
                receipt_path=str(receipt_path),
            )
        self.assertEqual(outcome["status"], "uncertain")
        self.assertEqual(outcome["reason"], "trust-config-invalid")
        persisted = json.loads(receipt_path.read_text())
        self.assertEqual(persisted["status"], "uncertain")

        # 2. Quiescence translates AGY Unavailable without poisoning cleanup to unknown.
        self.saved_record()
        with patch.object(
            self.agy, "load", side_effect=self.agy.Unavailable("agy-directory-changed")
        ):
            quiescence = self.call(
                {
                    "protocol": "harness.v1",
                    "operation": "quiescence",
                    "scope": {"targets": [{"vendor": "agy", "session_id": SID}]},
                }
            )
        self.assertEqual(quiescence["cleanup"], "not_needed")
        member = quiescence["data"]["scope"]["members"][0]
        self.assertEqual(member["cleanup"], "not_needed")
        self.assertEqual(member["reason"], "observation-unavailable-or-deadline")

        # 3. Inventory translates AGY Unavailable into provider coverage gap.
        with patch.object(
            self.agy, "handle", side_effect=self.agy.Unavailable("agy-unsafe-directory")
        ):
            inv = self.call(
                {
                    "protocol": "harness.v1",
                    "operation": "inventory",
                }
            )
        self.assertEqual(inv["status"], "ok")
        self.assertTrue(inv["partial"])

        # 4. CLI session_lock translates AGY Unavailable into HarnessError.
        with (
            patch.dict(os.environ, {"HARNESS_AGY_HOME": "relative/path"}),
            self.assertRaises(h.HarnessError),
        ):
            with h.session_lock("agy", SID):
                pass

    def test_agy_record_save_trims_events_tracks_pending_and_checks_correlation_before_revival(
        self,
    ):
        record = self.saved_record()
        # Missing correlation on deliver refuses before reviving a stopped frontend.
        with patch.object(self.agy, "bootstrap", side_effect=AssertionError("must not revive")):
            refused = self.request(SID, "deliver", prompt="no correlation")
        self.assertEqual(
            (refused["status"], refused["dispatch"], refused["reason"]),
            ("unavailable", "not_started", "agy-correlation-required"),
        )

        # save() trims oldest events while preserving event_count to stay within MAX_JSON.
        record["events"] = [{"seq": i, "pad": "x" * 10000} for i in range(30)]
        record["event_count"] = 30
        self.assertGreater(len(self.agy.encode(record)), self.agy.MAX_JSON)
        self.agy.save(self.ns, record)
        reloaded = self.agy.load(self.ns, SID)
        self.assertEqual(reloaded["event_count"], 30)
        self.assertLess(len(reloaded["events"]), 30)

        # retain_observations sweeps terminal prompts even after ring eviction.
        child = object.__new__(self.agy.ACP)
        child.pending = {
            10: {"method": "session/prompt", "state": "completed", "result": {"stopReason": "ok"}},
            11: {"method": "session/prompt", "state": "possible", "result": None},
        }
        child.events = []
        child.event_count = 0
        child.observations = {}
        reloaded["attempts"] = []
        self.assertTrue(child.has_active_prompt())
        self.assertTrue(self.agy.retain_observations(child, reloaded))
        self.assertNotIn(10, child.pending)
        self.assertIn(11, child.pending)
        self.assertTrue(child.has_active_prompt())
        child.pending[11]["state"] = "completed"
        self.assertFalse(child.has_active_prompt())

    def test_agy_trust_blocks_inode_case_alias_and_json_nan_constants(self):
        # Case-aliased or inode-identical HARNESS_AGY_HOME cannot bypass protected-scope.
        ns_stat = self.home.stat()
        with patch.object(
            self.api.worker,
            "_worker_cwd",
            return_value=(Path("/nonmatching/case/alias"), (ns_stat.st_dev, ns_stat.st_ino)),
        ):
            refused = self.call(self.trust_request())
        self.assertEqual(
            (refused["status"], refused["reason"]),
            ("unavailable", "trust-protected-scope"),
        )
        # Non-standard JSON NaN constant in settings.json fails with trust-config-invalid.
        self.settings.write_text('{"trustedWorkspaces": [], "bad": NaN}')
        invalid = self.call(self.trust_request())
        self.assertEqual(
            (invalid["status"], invalid["reason"]),
            ("unavailable", "trust-config-invalid"),
        )

    def test_legacy_record_survives_renumbered_device_and_preserves_identity_settings_transport(
        self,
    ):
        self.trust_fixture()
        record = self.agy.bootstrap(
            self.ns,
            str(self.cwd),
            name="outreach-fixture",
            model="fixture-model",
            effort="low",
            execution_mode="auto",
        )
        sid = record["session_id"]
        stopped = False
        try:
            first = self.request(sid, "deliver", prompt="READY", correlation="before-upgrade")
            self.assertEqual(first["status"], "ok", first)
            stop = self.request(sid, "stop")
            self.assertEqual((stop["status"], stop["cleanup"]), ("ok", "ok"), stop)
            stopped = True

            # Simulate a macOS upgrade/reboot renumbering st_dev (and also a recreated dir inode)
            # on the persisted legacy record without hand-editing trust or reattaching.
            raw_path = self.agy.record_path(self.ns, sid)
            persisted = json.loads(raw_path.read_text())
            old_dev, old_ino = persisted["directory_identity"]
            for variant, mutator in (
                (
                    "renumbered-device",
                    lambda row: {**row, "directory_identity": [old_dev + 99, old_ino]},
                ),
                (
                    "changed-device-and-inode",
                    lambda row: {**row, "directory_identity": [old_dev + 199, old_ino + 777]},
                ),
                (
                    "omitted-directory-identity",
                    lambda row: {k: v for k, v in row.items() if k != "directory_identity"},
                ),
            ):
                with self.subTest(variant=variant):
                    self.agy.write_private(raw_path, mutator(persisted))
                    listed = self.call(
                        {
                            "protocol": "harness.v1",
                            "operation": "sessions",
                            "target": {"vendor": "agy"},
                        }
                    )
                    managed = [r for r in listed["data"]["sessions"] if r["session_id"] == sid]
                    self.assertEqual(len(managed), 1, listed)
                    self.assertTrue(managed[0]["managed"])
                    self.assertEqual(listed["data"]["skipped"]["identity_mismatch"], 0, listed)

                    observed = self.request(sid, "observe")
                    self.assertEqual(observed["status"], "ok", observed)
                    self.assertTrue(observed["data"]["exists"])
                    self.assertEqual(observed["data"]["session_id"], sid)
                    self.assertEqual(observed["data"]["cwd"], str(self.cwd))
                    self.assertEqual(observed["data"]["name"], "outreach-fixture")

                    settings = self.request(sid, "settings_read")
                    self.assertEqual(settings["status"], "ok", settings)
                    self.assertEqual(settings["data"]["settings"]["model"], "fixture-model")
                    self.assertEqual(settings["data"]["settings"]["effort"], "low")
                    self.assertEqual(settings["data"]["settings"]["execution_mode"], "auto")

                    traced = self.request(sid, "trace")
                    self.assertEqual(traced["status"], "ok", traced)
                    self.assertGreaterEqual(traced["data"]["attempt_count"], 1)

            # Deliver after renumbered device revives cleanly with retained identity and settings.
            self.agy.write_private(
                raw_path, {**persisted, "directory_identity": [old_dev + 99, old_ino]}
            )
            resumed = self.request(sid, "deliver", prompt="READY", correlation="after-upgrade")
            stopped = False
            self.assertEqual(resumed["status"], "ok", resumed)
            self.assertEqual(resumed["data"]["lifecycle"]["resume"]["outcome"], "confirmed")
            self.assertEqual(resumed["data"]["lifecycle"]["resume"]["session_id"], sid)
            settings_after = self.request(sid, "settings_read")
            self.assertEqual(settings_after["status"], "ok", settings_after)
            self.assertEqual(settings_after["data"]["settings"]["execution_mode"], "auto")
            stop_after = self.request(sid, "stop")
            self.assertEqual((stop_after["status"], stop_after["cleanup"]), ("ok", "ok"))
            stopped = True
        finally:
            if not stopped:
                self.request(sid, "stop")

    def test_workspace_path_anchor_rejects_unsafe_substitutions_and_wrong_scope_or_trust(self):
        self.trust_fixture()
        self.saved_record()
        raw_path = self.agy.record_path(self.ns, SID)
        base = json.loads(raw_path.read_text())

        # 1. Symlink leaf substitution at approved path refuses before dispatch/read.
        decoy = self.root / "decoy"
        decoy.mkdir()
        self.cwd.rmdir()
        self.cwd.symlink_to(decoy)
        try:
            for op in ("observe", "settings_read", "trace"):
                res = self.request(SID, op)
                self.assertEqual(
                    (res["status"], res["reason"]),
                    ("unavailable", "agy-directory-changed"),
                    (op, res),
                )
        finally:
            self.cwd.unlink()
            self.cwd.mkdir()

        # 2. Symlink ancestor in stored cwd refuses.
        link_parent = self.root / "link-parent"
        link_parent.symlink_to(self.root / "decoy")
        sub = decoy / "child"
        sub.mkdir()
        self.agy.write_private(raw_path, {**base, "cwd": str(link_parent / "child")})
        res = self.request(SID, "settings_read")
        self.assertEqual((res["status"], res["reason"]), ("unavailable", "agy-directory-changed"))

        # 3. Regular file substitution at approved path refuses.
        self.agy.write_private(raw_path, base)
        self.cwd.rmdir()
        self.cwd.write_text("not-a-directory")
        try:
            res = self.request(SID, "settings_read")
            self.assertEqual(
                (res["status"], res["reason"]), ("unavailable", "agy-directory-changed")
            )
        finally:
            self.cwd.unlink()
            self.cwd.mkdir()

        # 4. Missing workspace refuses cleanly as agy-directory-changed (never exists=False).
        self.cwd.rmdir()
        try:
            obs = self.request(SID, "observe")
            self.assertEqual(
                (obs["status"], obs["reason"]), ("unavailable", "agy-directory-changed")
            )
            self.assertNotEqual(obs["data"].get("exists"), False)
        finally:
            self.cwd.mkdir()

        # 5. Relative path, NUL byte, protected scope (root / AGY home / inside AGY home) refuse.
        for bad_cwd in (
            "relative/dir",
            str(self.cwd) + "\x00bad",
            "/",
            str(self.home),
            str(self.config),
        ):
            with self.subTest(bad_cwd=bad_cwd):
                self.agy.write_private(raw_path, {**base, "cwd": bad_cwd})
                res = self.request(SID, "settings_read")
                self.assertEqual(
                    (res["status"], res["reason"]),
                    ("unavailable", "agy-directory-changed"),
                    (bad_cwd, res),
                )

        # 6. macOS case-alias path refuses when filesystem is case-insensitive.
        if sys.platform == "darwin":
            alias = str(self.cwd.with_name(self.cwd.name.upper()))
            if Path(alias).exists():
                self.agy.write_private(raw_path, {**base, "cwd": alias})
                res = self.request(SID, "settings_read")
                self.assertEqual(
                    (res["status"], res["reason"]), ("unavailable", "agy-directory-changed")
                )

        # 7. World-writable directory and wrong owner refuse.
        self.agy.write_private(raw_path, base)
        self.cwd.chmod(0o777)
        try:
            res = self.request(SID, "settings_read")
            self.assertEqual(
                (res["status"], res["reason"]), ("unavailable", "agy-directory-changed")
            )
        finally:
            self.cwd.chmod(0o755)

        cwd_identity = (self.cwd.stat().st_dev, self.cwd.stat().st_ino)
        real_fstat = os.fstat

        def foreign_fstat(fd):
            st = real_fstat(fd)
            if (st.st_dev, st.st_ino) == cwd_identity:
                values = list(st)
                values[4] = os.getuid() + 1
                return os.stat_result(values)
            return st

        with patch.object(os, "fstat", side_effect=foreign_fstat):
            res = self.request(SID, "settings_read")
            self.assertEqual(
                (res["status"], res["reason"]), ("unavailable", "agy-directory-changed")
            )

        # 8. Removing workspace from trustedWorkspaces refuses revival before native spawn.
        live_record = self.agy.bootstrap(
            self.ns, str(self.cwd), model="fixture-model", effort="low", execution_mode="auto"
        )
        live_sid = live_record["session_id"]
        self.assertEqual(self.request(live_sid, "stop")["cleanup"], "ok")
        self.settings.write_text(json.dumps(self.seed))
        self.settings.chmod(0o600)
        untrusted = self.request(live_sid, "deliver", prompt="READY", correlation="untrusted")
        self.assertEqual(
            (untrusted["status"], untrusted["dispatch"], untrusted["reason"]),
            ("uncertain", "not_started", "agy-trust-before-launch-unverified"),
        )
        self.assertEqual(self.agy.load(self.ns, live_sid)["cleanup"], "completed")

    def test_clean_revival_accepts_pinned_predecessor_and_refuses_unknown_or_uncertain_runtime(
        self,
    ):
        self.trust_fixture()
        record = self.agy.bootstrap(
            self.ns,
            str(self.cwd),
            name="predecessor-fixture",
            model="fixture-model",
            effort="low",
            execution_mode="auto",
        )
        sid = record["session_id"]
        predecessor_source = "9eefc074dd627bab44caae1c7a89d6ebcbfd6021fe8bf106e6c5dd50feefd11f"
        stopped = False
        try:
            first = self.request(sid, "deliver", prompt="READY", correlation="pred-before")
            self.assertEqual(first["status"], "ok", first)
            stop = self.request(sid, "stop")
            self.assertEqual((stop["status"], stop["cleanup"]), ("ok", "ok"), stop)
            stopped = True

            raw_path = self.agy.record_path(self.ns, sid)
            clean_closed = json.loads(raw_path.read_text())
            old_dev, old_ino = clean_closed["directory_identity"]

            # 1. Unknown/arbitrary runtime_source refuses fail-closed before spawn.
            self.agy.write_private(raw_path, {**clean_closed, "runtime_source": "0" * 64})
            with patch.object(
                subprocess, "Popen", side_effect=AssertionError("unknown runtime spawned")
            ):
                unknown = self.request(sid, "deliver", prompt="READY", correlation="pred-unknown")
            self.assertEqual(
                (unknown["status"], unknown["dispatch"], unknown["reason"]),
                ("unavailable", "not_started", "agy-runtime-changed"),
            )

            # 2. Changed executable digest refuses even from pinned predecessor.
            self.agy.write_private(
                raw_path,
                {
                    **clean_closed,
                    "runtime_source": predecessor_source,
                    "executable": {**clean_closed["executable"], "sha256": "1" * 64},
                },
            )
            with patch.object(
                subprocess, "Popen", side_effect=AssertionError("changed executable spawned")
            ):
                bad_exe = self.request(sid, "deliver", prompt="READY", correlation="pred-bad-exe")
            self.assertEqual(
                (bad_exe["status"], bad_exe["dispatch"], bad_exe["reason"]),
                ("unavailable", "not_started", "agy-runtime-changed"),
            )

            # 3. Uncertain settings refuse predecessor handoff.
            self.agy.write_private(
                raw_path,
                {
                    **clean_closed,
                    "runtime_source": predecessor_source,
                    "settings_uncertain": True,
                },
            )
            with patch.object(
                subprocess, "Popen", side_effect=AssertionError("uncertain settings spawned")
            ):
                uncertain_settings = self.request(
                    sid, "deliver", prompt="READY", correlation="pred-uncertain-settings"
                )
            self.assertEqual(
                (
                    uncertain_settings["status"],
                    uncertain_settings["dispatch"],
                    uncertain_settings["reason"],
                ),
                ("unavailable", "not_started", "agy-runtime-changed"),
            )

            # 4. Pending/possible attempt refuses predecessor handoff.
            self.agy.write_private(
                raw_path,
                {
                    **clean_closed,
                    "runtime_source": predecessor_source,
                    "attempts": [
                        *clean_closed["attempts"],
                        {"correlation": "pending-attempt", "state": "possible"},
                    ],
                },
            )
            with patch.object(
                subprocess, "Popen", side_effect=AssertionError("pending attempt spawned")
            ):
                pending = self.request(sid, "deliver", prompt="READY", correlation="pred-pending")
            self.assertEqual(
                (pending["status"], pending["dispatch"], pending["reason"]),
                ("unavailable", "not_started", "agy-runtime-changed"),
            )

            # 5. Unverified cleanup refuses predecessor handoff.
            self.agy.write_private(
                raw_path,
                {
                    **clean_closed,
                    "runtime_source": predecessor_source,
                    "frontend": "failed",
                    "cleanup": "unverified",
                },
            )
            with patch.object(
                subprocess, "Popen", side_effect=AssertionError("unverified cleanup spawned")
            ):
                unverified = self.request(
                    sid, "deliver", prompt="READY", correlation="pred-unverified"
                )
            self.assertEqual(
                (unverified["status"], unverified["dispatch"], unverified["reason"]),
                ("unavailable", "not_started", "agy-frontend-outcome-uncertain"),
            )

            # 6. Clean closed predecessor with renumbered device revives and updates runtime_source.
            self.agy.write_private(
                raw_path,
                {
                    **clean_closed,
                    "runtime_source": predecessor_source,
                    "directory_identity": [old_dev + 99, old_ino],
                },
            )
            revived = self.request(sid, "deliver", prompt="READY", correlation="pred-revive")
            stopped = False
            self.assertEqual(revived["status"], "ok", revived)
            self.assertEqual(revived["data"]["lifecycle"]["resume"]["outcome"], "confirmed")
            self.assertEqual(revived["data"]["lifecycle"]["resume"]["session_id"], sid)
            reloaded = self.agy.load(self.ns, sid)
            self.assertEqual(reloaded["runtime_source"], self.agy.runtime_source())
            self.assertEqual(reloaded["required_mode"], "auto")
            self.assertEqual(len(reloaded.get("executable_history", [])), 1)
            self.assertEqual(
                reloaded["executable_history"][0]["runtime_source"], predecessor_source
            )
            stop_after = self.request(sid, "stop")
            self.assertEqual((stop_after["status"], stop_after["cleanup"]), ("ok", "ok"))
            stopped = True
        finally:
            if not stopped:
                self.request(sid, "stop")

    def test_qualified_vendor_executable_upgrade_and_negative_controls(self):
        self.trust_fixture()
        shipped_source = "9da3e449df92d8c4cf3c4836418bdb0e687df3535c2c7181183b9e2f140e47ad"
        v010_source = "3908a3e7f33b30c171e1b9ab403f3064ee18575cf9cec162453b51bb0c2b82d5"
        old_script = FAKE.replace("#!PYTHON", "#!" + sys.executable).replace(
            "'protocolVersion': 1,",
            "'protocolVersion': 1, 'agentInfo': {'name': 'Antigravity ACP Server', 'version': '1.6.1'},",
            1,
        )
        new_script = FAKE.replace("#!PYTHON", "#!" + sys.executable).replace(
            "'protocolVersion': 1,",
            "'protocolVersion': 1, 'agentInfo': {'name': 'Antigravity ACP Server', 'version': '1.6.2'},",
            1,
        )
        self.binary.write_text(old_script)
        self.binary.chmod(0o755)
        old_sha = self.agy.file_sha256(self.binary)
        exe_path = str(self.binary.resolve(strict=True))

        def prov(cdhash, *, team_id="EQHXZ8M8AV", identifier="cli"):
            return {
                "scheme": "macos-codesign-v1",
                "identifier": identifier,
                "team_id": team_id,
                "authorities": [
                    f"Developer ID Application: Google LLC ({team_id})",
                    "Developer ID Certification Authority",
                    "Apple Root CA",
                ],
                "cdhash": cdhash,
                "hardened_runtime": True,
            }

        old_prov = prov("24b9b8e10b598e447231db847cf039d4896ba272")
        new_prov = prov("31d1cc7a7c3b064b93c1c8cca8db0f428cb8e5a9")
        manifest_path = self.agy._core.qualified_runtimes_path()

        def write_manifest(entries, *, mode=0o600):
            manifest_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            manifest_path.parent.chmod(0o700)
            payload = {
                "schema": "harness.qualified-runtimes.v1",
                "providers": {"agy": {"qualified_executables": entries}},
            }
            if manifest_path.is_symlink() or manifest_path.exists():
                manifest_path.unlink()
            manifest_path.write_text(json.dumps(payload), encoding="utf-8")
            manifest_path.chmod(mode)

        record = self.agy.bootstrap(
            self.ns,
            str(self.cwd),
            name="upgrade-fixture",
            model="fixture-model",
            effort="low",
            execution_mode="auto",
        )
        sid = record["session_id"]
        stopped = False
        try:
            first = self.request(sid, "deliver", prompt="BEFORE-UPGRADE", correlation="upg-1")
            self.assertEqual(first["status"], "ok", first)
            stop = self.request(sid, "stop")
            self.assertEqual((stop["status"], stop["cleanup"]), ("ok", "ok"), stop)
            stopped = True

            raw_path = self.agy.record_path(self.ns, sid)
            legacy_closed = json.loads(raw_path.read_text())
            # Emulate exact legacy 6188ee4e6ff9 record shape: executable path/sha256 only,
            # native.server Antigravity ACP Server 1.6.1, cleanup completed,
            # settings_uncertain absent, and multiple completed attempts.
            legacy_closed["executable"] = {"path": exe_path, "sha256": old_sha}
            legacy_closed["runtime_source"] = shipped_source
            legacy_closed.pop("settings_uncertain", None)
            legacy_closed.pop("settings_pending_fields", None)
            legacy_closed["attempts"] = [
                {
                    "kind": "deliver",
                    "correlation": f"legacy-completed-{idx}",
                    "prompt_sha256": "a" * 64,
                    "native_boundary": None,
                    "state": "completed",
                    "request_id": idx + 1,
                    "observed_at": legacy_closed["observed_at"],
                    "generation": legacy_closed["nonce"],
                }
                for idx in range(7)
            ]
            legacy_closed["attempt_count"] = 7

            # Replace binary in place at the exact same canonical path (1.6.1 -> 1.6.2).
            self.binary.write_text(new_script)
            self.binary.chmod(0o755)
            new_sha = self.agy.file_sha256(self.binary)
            self.assertNotEqual(old_sha, new_sha)

            old_entry = {
                "path": exe_path,
                "sha256": old_sha,
                "version": "1.6.1",
                "server_name": "Antigravity ACP Server",
                "provenance": old_prov,
                "qualified_at": "2026-12-22T07:50:00+00:00",
            }
            new_entry = {
                "path": exe_path,
                "sha256": new_sha,
                "version": "1.6.2",
                "server_name": "Antigravity ACP Server",
                "provenance": new_prov,
                "qualified_at": "2026-12-22T07:50:00+00:00",
            }

            # 1. No manifest + legacy unattested record refuses BEFORE spawn or codesign (no self-bootstrap).
            self.agy.write_private(raw_path, legacy_closed)
            with (
                patch.object(subprocess, "Popen", side_effect=AssertionError("unqualified spawn")),
                patch.object(
                    self.agy._core,
                    "_codesign_provenance",
                    side_effect=AssertionError("unqualified codesign"),
                ),
            ):
                no_manifest = self.request(sid, "deliver", prompt="AFTER", correlation="upg-no-man")
            self.assertEqual(
                (no_manifest["status"], no_manifest["dispatch"], no_manifest["reason"]),
                ("unavailable", "not_started", "agy-runtime-changed"),
            )

            # 2. Same-cdhash byte swap (even with trusted predecessor in manifest) refuses before spawn.
            write_manifest([old_entry])
            with (
                patch.object(subprocess, "Popen", side_effect=AssertionError("same-cdhash spawn")),
                patch.object(self.agy._core, "_codesign_provenance", return_value=old_prov),
            ):
                same_cdhash = self.request(
                    sid, "deliver", prompt="AFTER", correlation="upg-same-cdhash"
                )
            self.assertEqual(
                (same_cdhash["status"], same_cdhash["dispatch"], same_cdhash["reason"]),
                ("unavailable", "not_started", "agy-runtime-changed"),
            )

            # 3. Unqualified old record digest (missing from manifest) refuses before probe.
            write_manifest([new_entry])
            with patch.object(subprocess, "Popen", side_effect=AssertionError("unqual old spawn")):
                unqualified_old = self.request(
                    sid, "deliver", prompt="AFTER", correlation="upg-unqual-old"
                )
            self.assertEqual(
                (unqualified_old["status"], unqualified_old["dispatch"], unqualified_old["reason"]),
                ("unavailable", "not_started", "agy-runtime-changed"),
            )

            # 4. Unsafe manifest mode (0644) refuses fail-closed before spawn.
            write_manifest([old_entry, new_entry], mode=0o644)
            with patch.object(subprocess, "Popen", side_effect=AssertionError("unsafe manifest")):
                unsafe_man = self.request(
                    sid, "deliver", prompt="AFTER", correlation="upg-unsafe-man"
                )
            self.assertEqual(
                (unsafe_man["status"], unsafe_man["dispatch"], unsafe_man["reason"]),
                ("unavailable", "not_started", "agy-runtime-changed"),
            )

            # 5. Anti-rollback: downgrade (1.6.2 -> 1.6.1) and same-version swap refuse before spawn.
            for bad_label, bad_old_ver, bad_new_ver in (
                ("downgrade", "1.6.2", "1.6.1"),
                ("same-version", "1.6.1", "1.6.1"),
            ):
                with self.subTest(version_case=bad_label):
                    self.agy.write_private(
                        raw_path,
                        {
                            **legacy_closed,
                            "native": {
                                **legacy_closed["native"],
                                "server": {
                                    "name": "Antigravity ACP Server",
                                    "version": bad_old_ver,
                                },
                            },
                        },
                    )
                    write_manifest(
                        [
                            {**old_entry, "version": bad_old_ver},
                            {**new_entry, "version": bad_new_ver},
                        ]
                    )
                    with patch.object(
                        subprocess, "Popen", side_effect=AssertionError(bad_label + " spawned")
                    ):
                        res = self.request(
                            sid, "deliver", prompt="AFTER", correlation="upg-" + bad_label
                        )
                    self.assertEqual(
                        (res["status"], res["dispatch"], res["reason"]),
                        ("unavailable", "not_started", "agy-runtime-changed"),
                    )

            # 6. Live codesign failure (e.g. wrapper script / unsigned / wrong cdhash) refuses.
            self.agy.write_private(raw_path, legacy_closed)
            write_manifest([old_entry, new_entry])
            with patch.object(
                self.agy, "bootstrap", side_effect=AssertionError("unsigned spawned")
            ):
                # Real codesign on our fake Python script fails strict Mach-O verification!
                unsigned = self.request(sid, "deliver", prompt="AFTER", correlation="upg-unsigned")
            self.assertEqual(
                (unsigned["status"], unsigned["dispatch"], unsigned["reason"]),
                ("unavailable", "not_started", "agy-runtime-changed"),
            )

            # 7. Unsupported host (non-macOS) refuses changed executable fail-closed.
            with (
                patch.object(self.agy._core.sys, "platform", "linux"),
                patch.object(subprocess, "Popen", side_effect=AssertionError("linux spawned")),
            ):
                non_macos = self.request(sid, "deliver", prompt="AFTER", correlation="upg-linux")
            self.assertEqual(
                (non_macos["status"], non_macos["dispatch"], non_macos["reason"]),
                ("unavailable", "not_started", "agy-runtime-changed"),
            )

            # 8. Missing legacy native.server refuses fail-closed before spawn.
            self.agy.write_private(
                raw_path,
                {**legacy_closed, "native": {**legacy_closed["native"], "server": None}},
            )
            with (
                patch.object(self.agy._core, "_codesign_provenance", return_value=new_prov),
                patch.object(subprocess, "Popen", side_effect=AssertionError("no server spawned")),
            ):
                no_server = self.request(
                    sid, "deliver", prompt="AFTER", correlation="upg-no-server"
                )
            self.assertEqual(
                (no_server["status"], no_server["dispatch"], no_server["reason"]),
                ("unavailable", "not_started", "agy-runtime-changed"),
            )

            # 9. Dirty state (uncertain settings / possible attempt) refuses even with valid manifest.
            for dirty_label, dirty_patch in (
                ("uncertain-settings", {"settings_uncertain": True}),
                (
                    "possible-attempt",
                    {
                        "attempts": [
                            *legacy_closed["attempts"],
                            {"correlation": "pending-x", "state": "possible"},
                        ]
                    },
                ),
            ):
                with self.subTest(dirty=dirty_label):
                    self.agy.write_private(raw_path, {**legacy_closed, **dirty_patch})
                    with (
                        patch.object(self.agy._core, "_codesign_provenance", return_value=new_prov),
                        patch.object(
                            subprocess, "Popen", side_effect=AssertionError("dirty spawned")
                        ),
                    ):
                        dirty_res = self.request(
                            sid, "deliver", prompt="AFTER", correlation="upg-" + dirty_label
                        )
                    self.assertEqual(
                        (dirty_res["status"], dirty_res["dispatch"], dirty_res["reason"]),
                        ("unavailable", "not_started", "agy-runtime-changed"),
                    )

            # 10. ACP initialize version mismatch fails BEFORE session/resume with clean rollback.
            bad_acp_script = FAKE.replace("#!PYTHON", "#!" + sys.executable).replace(
                "'protocolVersion': 1,",
                "'protocolVersion': 1, 'agentInfo': {'name': 'Antigravity ACP Server', 'version': '1.6.9'},",
                1,
            )
            self.binary.write_text(bad_acp_script)
            self.binary.chmod(0o755)
            bad_acp_sha = self.agy.file_sha256(self.binary)
            self.agy.write_private(raw_path, legacy_closed)
            write_manifest([old_entry, {**new_entry, "sha256": bad_acp_sha}])
            journal = self.home / "native.jsonl"
            before_journal_lines = len(journal.read_text().splitlines())
            with patch.object(self.agy._core, "_codesign_provenance", return_value=new_prov):
                acp_mismatch = self.request(
                    sid, "deliver", prompt="AFTER", correlation="upg-acp-mismatch"
                )
            self.assertEqual(
                (acp_mismatch["status"], acp_mismatch["dispatch"], acp_mismatch["reason"]),
                ("uncertain", "not_started", "agy-runtime-upgrade-unqualified"),
            )
            after_methods = [
                json.loads(line).get("method")
                for line in journal.read_text().splitlines()[before_journal_lines:]
            ]
            self.assertIn("initialize", after_methods)
            self.assertNotIn("session/resume", after_methods)
            failed_rec = self.agy.load(self.ns, sid)
            self.assertEqual(failed_rec["cleanup"], "completed")
            self.assertEqual(failed_rec["executable"]["sha256"], old_sha)
            self.assertEqual(failed_rec["runtime_source"], shipped_source)
            self.assertNotIn("executable_history", failed_rec)

            # 10b. Real native interface failure on an authentic upgrade (missing resume capability)
            # is reported directly by the requested operation with clean rollback and zero input.
            broken_iface_script = (
                FAKE.replace("#!PYTHON", "#!" + sys.executable)
                .replace(
                    "'protocolVersion': 1,",
                    "'protocolVersion': 1, 'agentInfo': {'name': 'Antigravity ACP Server', 'version': '1.6.3'},",
                    1,
                )
                .replace("'resume': {},", "", 1)
            )
            self.binary.write_text(broken_iface_script)
            self.binary.chmod(0o755)
            self.agy.write_private(raw_path, legacy_closed)
            write_manifest([old_entry])
            prov_163 = prov("42e2dd8b8d4c175c04d2d9ddb9ec10539dc9f6b0")
            with patch.object(self.agy._core, "_codesign_provenance", return_value=prov_163):
                iface_fail = self.request(
                    sid, "deliver", prompt="AFTER", correlation="upg-iface-fail"
                )
            self.assertEqual(
                (iface_fail["status"], iface_fail["dispatch"], iface_fail["reason"]),
                ("uncertain", "not_started", "agy-resume-unavailable"),
            )
            iface_rec = self.agy.load(self.ns, sid)
            self.assertEqual(iface_rec["cleanup"], "completed")
            self.assertEqual(iface_rec["executable"]["sha256"], old_sha)
            self.assertNotIn("executable_history", iface_rec)

            # 11. Positive control: combined shipped 6188ee4e6ff9 + qualified 1.6.1 -> 1.6.2 upgrade.
            self.binary.write_text(new_script)
            self.binary.chmod(0o755)
            self.agy.write_private(raw_path, legacy_closed)
            write_manifest([old_entry, new_entry])
            before_journal_lines = len(journal.read_text().splitlines())
            with patch.object(self.agy._core, "_codesign_provenance", return_value=new_prov):
                revived = self.request(
                    sid, "deliver", prompt="AFTER-UPGRADE", correlation="upg-ok-shipped"
                )
            stopped = False
            self.assertEqual(revived["status"], "ok", revived)
            self.assertEqual(revived["data"]["lifecycle"]["resume"]["outcome"], "confirmed")
            self.assertEqual(revived["data"]["lifecycle"]["resume"]["session_id"], sid)
            reloaded = self.agy.load(self.ns, sid)
            self.assertEqual(reloaded["runtime_source"], self.agy.runtime_source())
            self.assertEqual(reloaded["executable"]["sha256"], new_sha)
            self.assertEqual(reloaded["executable"]["version"], "1.6.2")
            self.assertEqual(reloaded["executable"]["provenance"], new_prov)
            self.assertEqual(reloaded["required_mode"], "auto")
            self.assertEqual(len(reloaded["executable_history"]), 1)
            self.assertEqual(
                reloaded["executable_history"][0]["executable"],
                {"path": exe_path, "sha256": old_sha},
            )
            self.assertEqual(reloaded["executable_history"][0]["runtime_source"], shipped_source)
            # Confirm no old prompt was replayed on revival.
            new_prompts = [
                json.loads(line)["params"]["prompt"][0]["text"]
                for line in journal.read_text().splitlines()[before_journal_lines:]
                if json.loads(line).get("method") == "session/prompt"
            ]
            self.assertEqual(new_prompts, ["AFTER-UPGRADE"])
            stop2 = self.request(sid, "stop")
            self.assertEqual((stop2["status"], stop2["cleanup"]), ("ok", "ok"))
            stopped = True

            # 11b. Pinned host manifest must also refuse absent/invalid AGY binaries BEFORE spawn
            # on creation, native listing (sessions), exact-digest resume, and adapter-only resume.
            write_manifest([])
            with patch.object(
                subprocess, "Popen", side_effect=AssertionError("pinned empty manifest spawned agy")
            ):
                pinned_create = self.call(
                    {
                        "protocol": "harness.v1",
                        "operation": "create",
                        "target": {"vendor": "agy"},
                        "cwd": str(self.cwd),
                        "managed_directory": str(self.cwd),
                        "model": "fixture-model",
                        "effort": "low",
                        "execution_mode": "auto",
                        "name": "pinned-refuse",
                        "prompt": "NEVER",
                        "correlation": "upg-pinned-create",
                    }
                )
                self.assertEqual(
                    (pinned_create["status"], pinned_create["dispatch"], pinned_create["reason"]),
                    ("unavailable", "not_started", "agy-runtime-changed"),
                )
                pinned_sessions = self.call(
                    {
                        "protocol": "harness.v1",
                        "operation": "sessions",
                        "target": {"vendor": "agy"},
                    }
                )
                self.assertIn(
                    "agy-runtime-changed",
                    pinned_sessions["data"]["coverage_gaps"],
                )
                pinned_exact = self.request(
                    sid, "deliver", prompt="NEVER", correlation="upg-pinned-exact"
                )
                self.assertEqual(
                    (pinned_exact["status"], pinned_exact["dispatch"], pinned_exact["reason"]),
                    ("unavailable", "not_started", "agy-runtime-changed"),
                )
                pinned_v010_snapshot = json.loads(raw_path.read_text())
                self.agy.write_private(
                    raw_path, {**pinned_v010_snapshot, "runtime_source": v010_source}
                )
                pinned_adapter = self.request(
                    sid, "deliver", prompt="NEVER", correlation="upg-pinned-adapter"
                )
                self.assertEqual(
                    (
                        pinned_adapter["status"],
                        pinned_adapter["dispatch"],
                        pinned_adapter["reason"],
                    ),
                    ("unavailable", "not_started", "agy-runtime-changed"),
                )
            self.agy.write_private(raw_path, pinned_v010_snapshot)
            write_manifest([old_entry, new_entry])

            # 11c. Second same-ID operation after upgrade (settings_update + deliver):
            # uses exact-match path with pinned manifest verified without duplicating history or replaying input.
            before_second_lines = len(journal.read_text().splitlines())
            with patch.object(self.agy._core, "_codesign_provenance", return_value=new_prov):
                second_settings = self.request(sid, "settings_update", effort="medium")
                stopped = False
                self.assertEqual(second_settings["status"], "ok", second_settings)
                second_deliver = self.request(
                    sid, "deliver", prompt="SECOND-SAME-ID", correlation="upg-ok-second"
                )
            self.assertEqual(second_deliver["status"], "ok", second_deliver)
            reloaded_second = self.agy.load(self.ns, sid)
            self.assertEqual(reloaded_second["selected_settings"]["effort"], "medium")
            self.assertEqual(reloaded_second["required_mode"], "auto")
            self.assertEqual(len(reloaded_second["executable_history"]), 1)
            second_prompts = [
                json.loads(line)["params"]["prompt"][0]["text"]
                for line in journal.read_text().splitlines()[before_second_lines:]
                if json.loads(line).get("method") == "session/prompt"
            ]
            self.assertEqual(second_prompts, ["SECOND-SAME-ID"])
            stop2b = self.request(sid, "stop")
            self.assertEqual((stop2b["status"], stop2b["cleanup"]), ("ok", "ok"))
            stopped = True

            # 11d. Ordinary routine vendor patch (1.6.2 -> 1.6.3) WITHOUT any manual manifest entry:
            # manifest still holds only [1.6.1, 1.6.2]; authentic signed 1.6.3 resumes seamlessly.
            script_163 = FAKE.replace("#!PYTHON", "#!" + sys.executable).replace(
                "'protocolVersion': 1,",
                "'protocolVersion': 1, 'agentInfo': {'name': 'Antigravity ACP Server', 'version': '1.6.3'},",
                1,
            )
            self.binary.write_text(script_163)
            self.binary.chmod(0o755)
            sha_163 = self.agy.file_sha256(self.binary)
            before_163_lines = len(journal.read_text().splitlines())
            with patch.object(self.agy._core, "_codesign_provenance", return_value=prov_163):
                revived_163 = self.request(
                    sid, "deliver", prompt="AUTO-PATCH-163", correlation="upg-auto-163"
                )
            stopped = False
            self.assertEqual(revived_163["status"], "ok", revived_163)
            reloaded_163 = self.agy.load(self.ns, sid)
            self.assertEqual(reloaded_163["executable"]["sha256"], sha_163)
            self.assertEqual(reloaded_163["executable"]["version"], "1.6.3")
            self.assertEqual(reloaded_163["executable"]["provenance"], prov_163)
            self.assertEqual(reloaded_163["required_mode"], "auto")
            self.assertEqual(len(reloaded_163["executable_history"]), 2)
            prompts_163 = [
                json.loads(line)["params"]["prompt"][0]["text"]
                for line in journal.read_text().splitlines()[before_163_lines:]
                if json.loads(line).get("method") == "session/prompt"
            ]
            self.assertEqual(prompts_163, ["AUTO-PATCH-163"])
            stop_163 = self.request(sid, "stop")
            self.assertEqual((stop_163["status"], stop_163["cleanup"]), ("ok", "ok"))
            stopped = True

            # Second same-session operation on the unpinned authentic 1.6.3 binary (manifest
            # still holds only [1.6.1, 1.6.2]): resumes cleanly without new manual pinning or
            # duplicating executable_history.
            before_163_second = len(journal.read_text().splitlines())
            with patch.object(self.agy._core, "_codesign_provenance", return_value=prov_163):
                second_163_settings = self.request(sid, "settings_update", effort="low")
                stopped = False
                self.assertEqual(second_163_settings["status"], "ok", second_163_settings)
                second_163_deliver = self.request(
                    sid, "deliver", prompt="AUTO-PATCH-163-SECOND", correlation="upg-auto-163-2"
                )
            self.assertEqual(second_163_deliver["status"], "ok", second_163_deliver)
            reloaded_163_second = self.agy.load(self.ns, sid)
            self.assertEqual(reloaded_163_second["selected_settings"]["effort"], "low")
            self.assertEqual(reloaded_163_second["required_mode"], "auto")
            self.assertEqual(reloaded_163_second["executable"]["version"], "1.6.3")
            self.assertEqual(len(reloaded_163_second["executable_history"]), 2)
            prompts_163_second = [
                json.loads(line)["params"]["prompt"][0]["text"]
                for line in journal.read_text().splitlines()[before_163_second:]
                if json.loads(line).get("method") == "session/prompt"
            ]
            self.assertEqual(prompts_163_second, ["AUTO-PATCH-163-SECOND"])
            stop_163_second = self.request(sid, "stop")
            self.assertEqual((stop_163_second["status"], stop_163_second["cleanup"]), ("ok", "ok"))
            stopped = True

            # 11e. Anti-rollback on unlisted/pinned downgrade (1.6.3 -> 1.6.2) refuses before resume.
            self.binary.write_text(new_script)
            self.binary.chmod(0o755)
            with patch.object(self.agy._core, "_codesign_provenance", return_value=new_prov):
                rollback_refused = self.request(
                    sid, "deliver", prompt="NEVER-ROLLBACK", correlation="upg-rollback-163-162"
                )
            self.assertEqual(
                (
                    rollback_refused["status"],
                    rollback_refused["dispatch"],
                    rollback_refused["reason"],
                ),
                ("unavailable", "not_started", "agy-runtime-changed"),
            )
            self.assertEqual(self.agy.load(self.ns, sid)["executable"]["version"], "1.6.3")

            # 11f. Routine vendor patch (1.6.3 -> 1.6.4) with NO manifest at all, anchored by
            # the session record's own verified embedded provenance (trusted predecessor).
            manifest_path.unlink()
            script_164 = FAKE.replace("#!PYTHON", "#!" + sys.executable).replace(
                "'protocolVersion': 1,",
                "'protocolVersion': 1, 'agentInfo': {'name': 'Antigravity ACP Server', 'version': '1.6.4'},",
                1,
            )
            prov_164 = prov("53f3ee9c9e5d286d15e3e0eec0fd21640ed007c1")
            self.binary.write_text(script_164)
            self.binary.chmod(0o755)
            sha_164 = self.agy.file_sha256(self.binary)
            with patch.object(self.agy._core, "_codesign_provenance", return_value=prov_164):
                revived_164 = self.request(
                    sid, "deliver", prompt="AUTO-PATCH-164", correlation="upg-auto-164"
                )
            stopped = False
            self.assertEqual(revived_164["status"], "ok", revived_164)
            self.assertEqual(self.agy.load(self.ns, sid)["executable"]["sha256"], sha_164)
            self.assertEqual(self.agy.load(self.ns, sid)["executable"]["version"], "1.6.4")
            stop_164 = self.request(sid, "stop")
            self.assertEqual((stop_164["status"], stop_164["cleanup"]), ("ok", "ok"))
            stopped = True

            # 12. Positive controls: pinned predecessor adapter (74ad7a5c...) and v0.1.0 adapter-only resumes.
            prior_adapter_source = (
                "74ad7a5c0e0c7a4db8e223422234d783a941cce112b51aae4b90e06a70b633b0"
            )
            for prior_label, prior_src in (
                ("pinned-predecessor", prior_adapter_source),
                ("v010", v010_source),
            ):
                with self.subTest(prior_adapter=prior_label):
                    snap = json.loads(raw_path.read_text())
                    self.agy.write_private(raw_path, {**snap, "runtime_source": prior_src})
                    adapter_revived = self.request(
                        sid,
                        "deliver",
                        prompt=f"ADAPTER-{prior_label}",
                        correlation=f"upg-ok-{prior_label}",
                    )
                    stopped = False
                    self.assertEqual(adapter_revived["status"], "ok", adapter_revived)
                    reloaded_a = self.agy.load(self.ns, sid)
                    self.assertEqual(reloaded_a["runtime_source"], self.agy.runtime_source())
                    self.assertEqual(
                        reloaded_a["executable_history"][-1]["runtime_source"], prior_src
                    )
                    stop_a = self.request(sid, "stop")
                    self.assertEqual((stop_a["status"], stop_a["cleanup"]), ("ok", "ok"))
                    stopped = True
        finally:
            if not stopped:
                self.request(sid, "stop")


if __name__ == "__main__":
    unittest.main()
