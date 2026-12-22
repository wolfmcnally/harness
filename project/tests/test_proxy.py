"""Offline byte-proxy qualification; only owned dummy sockets; no vendor processes or sessions."""

from _support import ByteProxyFixture, ProxyBudget as Budget, load_harness, load_proxy
import json
import os
import socket
from pathlib import Path
import tempfile
import time
import unittest
from unittest import mock

proxy = load_proxy()
name_owner = load_harness()


class ProxyTests(unittest.TestCase):
    def setUp(self):
        self._fixture = ByteProxyFixture()
        self.addCleanup(self._fixture.close)
        self.root = self._fixture.root
        self.record = self._fixture.record
        self.sockpath = self._fixture.sockpath
        self.socket = self._fixture.socket

    def client(self, mode="ok", seconds=2, endpoint=None):
        return self._fixture.client(mode=mode, seconds=seconds, endpoint=endpoint)

    def fails(self, mode, reason, seconds=2):
        with self.assertRaises(proxy.ProxyUnavailable) as caught:
            with self.client(mode, seconds) as client:
                client.request("thread/loaded/list", {})
        self.assertEqual(caught.exception.reason, reason)

    def test_handshake_and_masked_rpc(self):
        with self.client() as client:
            self.assertEqual(
                client.request("thread/loaded/list", {}), {"data": ["exact-id"], "nextCursor": None}
            )
        self.assertIsNone(client.proc)

    def test_fragment_and_ping(self):
        with self.client("fragment") as client:
            self.assertEqual(client.request("thread/loaded/list", {})["data"], ["exact-id"])

    def test_wrong_accept(self):
        self.fails("badaccept", "invalid-handshake")

    def test_oversized(self):
        self.fails("oversized", "response-too-large")

    def test_binary(self):
        self.fails("binary", "invalid-frame")

    def test_unexpected_continuation(self):
        self.fails("continuation", "invalid-frame")

    def test_error_redacted(self):
        self.fails("error", "native-request-failed")

    def test_eof(self):
        self.fails("eof", "proxy-closed")

    def test_notices_bounded(self):
        self.fails("notices", "too-many-messages")

    def test_timeout(self):
        begin = time.monotonic()
        self.fails("timeout", "deadline-exceeded", 0.1)
        self.assertLess(time.monotonic() - begin, 1)

    def test_native_requests_never_answered(self):
        self.fails("native", "native-input-required")
        self.assertFalse(self.record.exists())

    def test_native_request_unit_no_reply(self):
        client = self.client()
        sent = []
        client._send_json = sent.append
        client._message = lambda: {"id": 77, "method": "approval", "params": {}}
        with self.assertRaises(proxy.ProxyUnavailable) as caught:
            client._request("thread/loaded/list", {})
        self.assertEqual(caught.exception.reason, "native-input-required")
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0]["method"], "thread/loaded/list")

    def test_allowlist(self):
        with self.client() as client:
            with self.assertRaises(proxy.ProxyUnavailable) as caught:
                client.request("turn/start", {})
            self.assertEqual(caught.exception.reason, "method-not-allowed")
            self.assertEqual(client.sequence, 1)

    SID = "019a4f65-1234-7000-8000-000000000001"
    CID = "019a4f65-1234-7000-8000-000000000002"

    def submit(self, client, prompt="literal", turn=None, callback=lambda: None):
        return client.submit_text(
            self.SID,
            prompt,
            expected_turn_id=turn,
            client_message_id=self.CID,
            before_send=callback,
        )

    def sent(self):
        return json.loads(self.record.read_text())

    def test_typed_start_exact_literal(self):
        prompt = "  !/?#&\x00\x01\x1b\r\n\t❯› 👩\u200d💻 e\u0301  "
        events = []
        with self.client("typed-ok") as client:
            prepare = client._prepare_frame

            def prepared(op, payload):
                frame = prepare(op, payload)
                events.append("prepared")
                return frame

            client._prepare_frame = prepared
            write = client._write

            def writing(frame):
                self.assertEqual(events, ["prepared", "fenced"])
                events.append("write")
                return write(frame)

            client._write = writing
            self.submit(client, prompt, callback=lambda: events.append("fenced"))
        self.assertEqual(self.sent()["method"], "turn/start")
        self.assertEqual(
            self.sent()["params"],
            {
                "threadId": self.SID,
                "input": [{"type": "text", "text": prompt, "text_elements": []}],
                "clientUserMessageId": self.CID,
            },
        )

    def test_typed_steer_exact_expected_turn(self):
        with self.client("typed-ok") as client:
            self.submit(client, turn="active-turn")
        self.assertEqual(self.sent()["method"], "turn/steer")
        self.assertEqual(self.sent()["params"]["expectedTurnId"], "active-turn")
        self.assertEqual(
            set(self.sent()["params"]),
            {"threadId", "input", "clientUserMessageId", "expectedTurnId"},
        )

    def test_resume_exact_existing_no_overrides(self):
        with self.client("typed-ok") as client:
            client.resume_existing(self.SID)
        self.assertEqual(self.sent()["method"], "thread/resume")
        self.assertEqual(self.sent()["params"], {"threadId": self.SID, "excludeTurns": True})

    def test_set_name_narrow_exact_params_and_first_write_fence(self):
        events = []
        with self.client("typed-ok") as client:
            write = client._write

            def writing(frame):
                self.assertEqual(events, ["before-send"])
                events.append("write")
                return write(frame)

            with mock.patch.object(client, "_write", side_effect=writing):
                client.set_name(
                    self.SID,
                    " synthetic worker 👩\u200d💻 ",
                    before_send=lambda: events.append("before-send"),
                )
        self.assertEqual(self.sent()["method"], "thread/name/set")
        self.assertEqual(
            self.sent()["params"], {"threadId": self.SID, "name": " synthetic worker 👩\u200d💻 "}
        )
        self.assertEqual(events, ["before-send", "write"])

    def test_set_name_validation_sends_nothing(self):
        with self.client("typed-ok") as client:
            for sid, name in [
                ("bad", "worker"),
                (self.SID, ""),
                (self.SID, "x\nworker"),
                (self.SID, "x" * 201),
                (self.SID, "x\x7f"),
                (self.SID, "x\u0085"),
                (self.SID, "x\u2028"),
                (self.SID, "x\ud800"),
            ]:
                with self.subTest(sid=sid, name=ascii(name)):
                    callback = mock.Mock()
                    with mock.patch.object(client, "_write") as write:
                        with self.assertRaises(proxy.ProxyUnavailable) as caught:
                            client.set_name(sid, name, before_send=callback)
                        self.assertFalse(caught.exception.may_have_sent)
                        callback.assert_not_called()
                        write.assert_not_called()

    def test_name_set_response_loss_is_possible_and_cannot_replay(self):
        for mode in ("typed-lost", "typed-error", "typed-approval"):
            with self.subTest(mode=mode), self.client(mode) as client:
                with self.assertRaises(proxy.ProxyUnavailable) as caught:
                    client.set_name(self.SID, "worker", before_send=lambda: None)
                self.assertTrue(caught.exception.may_have_sent)
                self.assertEqual(
                    caught.exception.native_code, -32600 if mode == "typed-error" else None
                )
                self.assertEqual(self.sent()["method"], "thread/name/set")
                with mock.patch.object(client, "_write") as write:
                    with self.assertRaises(proxy.ProxyUnavailable) as second:
                        client.set_name(self.SID, "worker", before_send=lambda: None)
                    self.assertTrue(second.exception.may_have_sent)
                    write.assert_not_called()
        self.assertFalse(Path(str(self.record) + ".reply").exists())

    def test_typed_read_methods(self):
        for method, params in [
            ("thread/read", {"threadId": self.SID, "includeTurns": False}),
            (
                "thread/turns/list",
                {"threadId": self.SID, "limit": 1, "sortDirection": "desc", "itemsView": "summary"},
            ),
        ]:
            with self.client("typed-ok") as client:
                self.assertEqual(client.request(method, params), {})
            self.assertEqual(self.sent()["method"], method)
            self.assertEqual(self.sent()["params"], params)

    def test_typed_failures_remain_possible_and_latched(self):
        for mode, reason in [
            ("typed-lost", "proxy-closed"),
            ("typed-error", "native-request-failed"),
            ("typed-approval", "native-input-required"),
        ]:
            with self.subTest(mode=mode):
                with self.client(mode) as client:
                    with self.assertRaises(proxy.ProxyUnavailable) as caught:
                        self.submit(client)
                    self.assertEqual(caught.exception.reason, reason)
                    self.assertTrue(caught.exception.may_have_sent)
                    with self.assertRaises(proxy.ProxyUnavailable) as second:
                        self.submit(client)
                    self.assertEqual(second.exception.reason, "input-already-attempted")
                    self.assertTrue(second.exception.may_have_sent)
        self.assertFalse(Path(str(self.record) + ".reply").exists())

    def test_callback_failure_latched_without_frame_write(self):
        with self.client("typed-ok") as client:

            def failed():
                raise RuntimeError("private callback detail")

            with mock.patch.object(client, "_write") as write:
                with self.assertRaises(proxy.ProxyUnavailable) as caught:
                    self.submit(client, callback=failed)
                self.assertEqual(caught.exception.reason, "input-request-failed")
                self.assertTrue(caught.exception.may_have_sent)
                write.assert_not_called()
            with self.assertRaises(proxy.ProxyUnavailable):
                self.submit(client)

    def test_partial_write_failure_possible(self):
        with self.client("typed-ok") as client:
            write = client._write

            def partial(frame):
                write(frame[:3])
                raise OSError("private write detail")

            with mock.patch.object(client, "_write", side_effect=partial):
                with self.assertRaises(proxy.ProxyUnavailable) as caught:
                    self.submit(client)
                self.assertEqual(caught.exception.reason, "proxy-closed")
                self.assertTrue(caught.exception.may_have_sent)

    def test_preflight_refusal_before_callback(self):
        for reason in ["endpoint-changed", "deadline-exceeded"]:
            with self.subTest(reason=reason):
                with self.client("typed-ok") as client:
                    callback = mock.Mock()
                    check = "_check_endpoint" if reason == "endpoint-changed" else "_left"
                    with mock.patch.object(
                        client, check, side_effect=proxy.ProxyUnavailable(reason)
                    ):
                        with self.assertRaises(proxy.ProxyUnavailable) as caught:
                            self.submit(client, callback=callback)
                        self.assertFalse(caught.exception.may_have_sent)
                        self.assertFalse(client.input_attempted)
                        callback.assert_not_called()

    def test_typed_validation_before_callback(self):
        with self.client("typed-ok") as client:
            callback = mock.Mock()
            for prompt in ["x" * 65537, "\ud800"]:
                with self.assertRaises(proxy.ProxyUnavailable) as caught:
                    self.submit(client, prompt, callback=callback)
                self.assertEqual(caught.exception.reason, "invalid-prompt")
                self.assertFalse(caught.exception.may_have_sent)
            callback.assert_not_called()
            self.assertFalse(client.input_attempted)

    def test_typed_max_utf8_bytes_preserved(self):
        prompt = "😀" * 16384
        self.assertEqual(len(prompt.encode("utf-8")), 65536)
        with self.client("typed-ok") as client:
            self.submit(client, prompt)
        self.assertEqual(self.sent()["params"]["input"][0]["text"], prompt)

    def test_typed_native_request_has_no_reply_write(self):
        with self.client("typed-approval") as client:
            with mock.patch.object(client, "_write", wraps=client._write) as write:
                with self.assertRaises(proxy.ProxyUnavailable) as caught:
                    self.submit(client)
                self.assertEqual(caught.exception.reason, "native-input-required")
                self.assertEqual(write.call_count, 1)  # input frame only, no approval response

    def test_typed_endpoint_changed_after_write_possible(self):
        link = self.alias()
        other = self.replacement_socket()
        with self.client("typed-ok", endpoint="unix://" + str(link)) as client:
            write = client._write

            def retarget(frame):
                write(frame)
                link.unlink()
                link.symlink_to(other)

            with mock.patch.object(client, "_write", side_effect=retarget):
                with self.assertRaises(proxy.ProxyUnavailable) as caught:
                    self.submit(client)
                self.assertEqual(caught.exception.reason, "endpoint-changed")
                self.assertTrue(caught.exception.may_have_sent)

    def test_client_id_optional(self):
        with self.client("typed-ok") as client:
            client.submit_text(
                self.SID,
                "",
                expected_turn_id=None,
                client_message_id=None,
                before_send=lambda: None,
            )
        self.assertNotIn("clientUserMessageId", self.sent()["params"])
        self.assertEqual(self.sent()["params"]["input"][0]["text"], "")

    def test_endpoint_leaf_rejected_before_child_exec(self):
        regular = self.root / "regular"
        regular.write_text("not a socket")
        link = self.root / "link"
        link.symlink_to(self.root / "missing-target")
        badlink = self.root / "badlink"
        badlink.symlink_to(regular)
        for path in (self.root / "missing", regular, link, badlink):
            with self.subTest(path=str(path)):
                with mock.patch.object(proxy.subprocess, "Popen") as spawn:
                    with self.assertRaises(proxy.ProxyUnavailable) as caught:
                        self.client(endpoint="unix://" + str(path)).__enter__()
                    self.assertEqual(caught.exception.reason, "endpoint-unavailable")
                    spawn.assert_not_called()

    def alias(self):
        link = self.root / "published.sock"
        link.symlink_to(self.sockpath)
        return link

    def replacement_socket(self):
        other = self.root / "replacement.sock"
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(sock.close)
        sock.bind(str(other))
        return other

    def test_socket_alias_preserves_exact_cli_path(self):
        link = self.alias()
        with self.client(endpoint="unix://" + str(link)) as client:
            self.assertEqual(client.request("thread/loaded/list", {})["data"], ["exact-id"])
            self.assertEqual(client.path, str(link))

    def test_alias_retarget_during_handshake_refused(self):
        link = self.alias()
        other = self.replacement_socket()
        client = self.client(endpoint="unix://" + str(link))
        handshake = client._handshake

        def retarget():
            handshake()
            link.unlink()
            link.symlink_to(other)

        client._handshake = retarget
        with self.assertRaises(proxy.ProxyUnavailable) as caught:
            client.__enter__()
        self.assertEqual(caught.exception.reason, "endpoint-changed")
        self.assertIsNone(client.proc)
        self.assertEqual(client.sequence, 0)

    def test_alias_retarget_before_request_refused(self):
        link = self.alias()
        other = self.replacement_socket()
        with self.client(endpoint="unix://" + str(link)) as client:
            link.unlink()
            link.symlink_to(other)
            with self.assertRaises(proxy.ProxyUnavailable) as caught:
                client.request("thread/loaded/list", {})
            self.assertEqual(caught.exception.reason, "endpoint-changed")
            self.assertEqual(client.sequence, 1)

    def test_alias_retarget_during_request_discards_response(self):
        link = self.alias()
        other = self.replacement_socket()
        with self.client(endpoint="unix://" + str(link)) as client:
            request = client._request

            def retarget(method, params):
                result = request(method, params)
                link.unlink()
                link.symlink_to(other)
                return result

            client._request = retarget
            with self.assertRaises(proxy.ProxyUnavailable) as caught:
                client.request("thread/loaded/list", {})
            self.assertEqual(caught.exception.reason, "endpoint-changed")

    def test_endpoint_helper_is_pure(self):
        self.assertEqual(proxy.validate_endpoint("unix:///not-present.sock"), "/not-present.sock")

    def test_compact_wire_is_single_attempt_and_retains_only_control_metadata(self):
        sid = "01a1aaab-9df0-7f00-b89f-ea44e281133f"
        sent = []
        with self.client("typed-compact") as client:
            client.compact(sid, before_send=lambda: sent.append(True))
            events = client.take_events()
            with self.assertRaises(proxy.ProxyUnavailable) as refused:
                client.compact(sid, before_send=lambda: sent.append(True))
        recorded = json.loads(self.record.read_text())
        self.assertEqual(
            (recorded["method"], recorded["params"], sent, refused.exception.reason, events),
            (
                "thread/compact/start",
                {"threadId": sid},
                [True],
                "control-already-attempted",
                [
                    {
                        "method": "item/completed",
                        "params": {
                            "threadId": sid,
                            "turnId": "turn",
                            "item": {"type": "contextCompaction", "id": "compact"},
                        },
                    },
                    {
                        "method": "turn/completed",
                        "params": {"threadId": sid, "turn": {"id": "turn", "status": "completed"}},
                    },
                ],
            ),
        )

    def test_settings_wire_never_sends_permissions_and_keeps_lost_ack_uncertain(self):
        sid = "01a1aaab-9df0-7f00-b89f-ea44e281133f"
        with self.client("typed-ok") as client:
            for label, bad in (
                ("approval-policy", {"approvalPolicy": "never"}),
                ("sandbox", {"sandbox": "danger-full-access"}),
                ("empty", {}),
                ("bad-value", {"effort": "bad\nval"}),
            ):
                with self.subTest(case=label):
                    called = []
                    with self.assertRaises(proxy.ProxyUnavailable) as refused:
                        client.update_settings(sid, bad, before_send=lambda: called.append(True))
                    self.assertEqual(
                        (refused.exception.reason, refused.exception.may_have_sent, called),
                        ("invalid-settings", False, []),
                    )
        self.assertFalse(self.record.exists())
        with self.client("typed-error") as client:
            with self.assertRaises(proxy.ProxyUnavailable) as refused:
                client.update_settings(sid, {"effort": "medium"}, before_send=lambda: None)
        recorded = json.loads(self.record.read_text())
        self.assertEqual(
            (
                recorded["method"],
                recorded["params"],
                refused.exception.may_have_sent,
                refused.exception.native_code,
            ),
            ("thread/settings/update", {"threadId": sid, "effort": "medium"}, True, -32600),
        )
        with self.client("typed-lost") as client:
            with self.assertRaises(proxy.ProxyUnavailable) as lost:
                client.update_settings(sid, {"effort": "medium"}, before_send=lambda: None)
        self.assertEqual(
            (lost.exception.reason, lost.exception.may_have_sent),
            ("proxy-closed", True),
        )

    def test_fenced_call_preserves_native_code_and_maps_control_oserror_to_proxy_closed(self):
        sid = "01a1aaab-9df0-7f00-b89f-ea44e281133f"
        with self.client("typed-error") as client:
            with self.assertRaises(proxy.ProxyUnavailable) as refused:
                client.submit_text(
                    sid,
                    "hello",
                    expected_turn_id=None,
                    client_message_id=None,
                    before_send=lambda: None,
                )
        self.assertEqual(
            (refused.exception.may_have_sent, refused.exception.native_code),
            (True, -32600),
        )
        with self.client("typed-ok") as client:
            with (
                mock.patch.object(client, "_request", side_effect=OSError("broken pipe")),
                self.assertRaises(proxy.ProxyUnavailable) as closed,
            ):
                client.compact(sid, before_send=lambda: None)
        self.assertEqual(closed.exception.reason, "proxy-closed")

    def test_endpoints(self):
        for endpoint in (
            "unix://relative",
            "unix:///tmp/../secret",
            "unix:////tmp/x",
            "http://host",
            "unix:///tmp/x\x00",
            "unix:///tmp/./x",
            "unix:///tmp/x/",
            "unix:///tmp/x\x7f",
            "unix:///",
        ):
            with self.subTest(endpoint=endpoint):
                client = self.client(endpoint=endpoint)
                with self.assertRaises(proxy.ProxyUnavailable) as caught:
                    client.__enter__()
                self.assertEqual(caught.exception.reason, "invalid-endpoint")
                self.assertIsNone(client.proc)


if __name__ == "__main__":
    unittest.main()
