"""P4 operator controls report a temporarily unavailable coordinator as waiting."""
from contextlib import redirect_stdout
from io import StringIO
import json
from unittest import TestCase
from unittest.mock import Mock, patch

from scripts.lan_p4 import _console, _handshake_wait_reason, _queue_events
from suwan.tasks.node_protocol import NodeProtocolError


class P4ConsoleTest(TestCase):
    def test_refused_connection_keeps_worker_console_ready_to_retry(self):
        sync = Mock(side_effect=(ConnectionRefusedError(), {"cursor": 2}))
        output = StringIO()
        with patch("sys.stdin", StringIO("sync\nsync\nquit\n")), redirect_stdout(output):
            _console({"sync": sync})
        self.assertEqual([json.loads(line) for line in output.getvalue().splitlines()], [
            {"command": "sync", "data": {"state": "waiting_for_coordinator", "reason": "coordinator_unreachable"}},
            {"command": "sync", "data": {"cursor": 2}},
            {"state": "stopped"},
        ])

    def test_rejected_pairing_has_its_own_operator_status(self):
        output = StringIO()
        with patch("sys.stdin", StringIO("status\n")), redirect_stdout(output):
            _console({"status": Mock(side_effect=NodeProtocolError("not_paired"))})
        self.assertEqual(json.loads(output.getvalue()), {
            "command": "status", "data": {"state": "protocol_error", "reason": "not_paired"},
        })

    def test_unserializable_result_does_not_close_command_loop(self):
        output = StringIO()
        command = Mock(side_effect=({"value": float("inf")}, {"state": "idle"}))
        with patch("sys.stdin", StringIO("status\nstatus\nquit\n")), redirect_stdout(output):
            _console({"status": command})
        self.assertEqual([json.loads(line) for line in output.getvalue().splitlines()], [
            {"command": "status", "data": {"state": "command_failed", "reason": "invalid_command_response"}},
            {"command": "status", "data": {"state": "idle"}},
            {"state": "stopped"},
        ])

    def test_event_query_marks_invalid_timestamp_with_sequence(self):
        queue = Mock()
        queue.events.return_value = [{"seq": 17, "at": 1000, "expires_at": float("inf")}]
        self.assertEqual(_queue_events(queue), {
            "state": "storage_integrity_error", "reason": "invalid_event_timestamp", "sequence": 17,
        })

    def test_initial_handshake_retries_network_errors_but_keeps_pairing_rejections(self):
        client = Mock()
        client.handshake.side_effect = [
            ConnectionRefusedError(), NodeProtocolError("connection_unavailable"),
            None, NodeProtocolError("not_paired"),
        ]
        self.assertEqual(_handshake_wait_reason(client), "coordinator_unreachable")
        self.assertEqual(_handshake_wait_reason(client), "connection_unavailable")
        self.assertIsNone(_handshake_wait_reason(client))
        with self.assertRaises(NodeProtocolError) as rejected:
            _handshake_wait_reason(client)
        self.assertEqual(rejected.exception.code, "not_paired")
