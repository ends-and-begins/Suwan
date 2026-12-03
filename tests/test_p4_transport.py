"""P4 transport regression tests with a throwaway certificate on IPv4 loopback."""
from __future__ import annotations

from contextlib import contextmanager
from os import pathsep
from pathlib import Path
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
from threading import Thread
import unittest
from unittest.mock import create_autospec, patch

from scripts._offline import isolated_environment
from scripts.acceptance_p2 import _guard_local_testing
from suwan.tasks.node_protocol import NodeClient, NodeProtocolError, _Coordinator, _identity, create_node_server
from suwan.tasks.node_store import NodeTaskStore

_TOKEN = "generated-integration-test-pairing-value"
_IDENTITY = {"agent_id": "fixture", "node_id": "worker-a", "instance_id": "fixture-1", "token": _TOKEN}


def _openssl() -> Path | None:
    if executable := shutil.which("openssl"):
        return Path(executable)
    if sys.platform == "win32" and (git := shutil.which("git")):
        executable = Path(git).resolve().parents[1] / "usr/bin/openssl.exe"
        if executable.is_file():
            return executable
    return None


class P4TransportConfigurationTest(unittest.TestCase):
    def test_lan_endpoints_never_fall_back_to_plaintext(self):
        store = create_autospec(NodeTaskStore, instance=True)
        for host in ("192.168.2.9", "0.0.0.0", "::", "node.test"):
            with self.subTest(host=host):
                with patch("suwan.tasks.node_protocol._NodeServer") as server:
                    with self.assertRaises(ValueError):
                        create_node_server(store, agent_id="fixture", node_tokens={"worker-a": _TOKEN}, host=host)
                    server.assert_not_called()
                with self.assertRaises(ValueError):
                    NodeClient(8080, host=host, **_IDENTITY)

    def test_unverified_client_contexts_are_rejected(self):
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.check_hostname = False
        with self.assertRaisesRegex(ValueError, "verified certificate and hostname"):
            NodeClient(8080, tls_context=context, **_IDENTITY)
        context.verify_mode = ssl.CERT_NONE
        with self.assertRaisesRegex(ValueError, "verified certificate and hostname"):
            NodeClient(8080, tls_context=context, **_IDENTITY)

    def test_authorization_context_covers_mutations_and_denies_revoked_credentials(self):
        store = create_autospec(NodeTaskStore, instance=True)
        active = True
        guard_entered = False

        @contextmanager
        def authorizer(node_id, token):
            nonlocal guard_entered
            guard_entered = True
            try:
                yield active and (node_id, token) == ("worker-a", _TOKEN)
            finally:
                guard_entered = False

        def mutate(*args):
            self.assertTrue(guard_entered)
            return True

        store.submit.side_effect = mutate
        coordinator = _Coordinator(store, "fixture", {}, 10.0, authorize=authorizer)
        identity = _identity("fixture", "worker-a", "fixture-1")
        self.assertEqual(coordinator.execute("handshake", identity, _TOKEN), identity)
        lease = {**identity, "task_id": "task-a", "version": 1, "generation": 1}
        self.assertTrue(coordinator.execute("submit", {**lease, "result": {}}, _TOKEN))
        self.assertFalse(guard_entered)

        active = False
        for operation, payload in (("handshake", identity), ("claim", identity),
                                   ("renew", lease), ("submit", {**lease, "result": {}})):
            with self.subTest(operation=operation), self.assertRaises(NodeProtocolError) as raised:
                coordinator.execute(operation, payload, _TOKEN)
            self.assertEqual(raised.exception.code, "not_paired")
        self.assertEqual(store.submit.call_count, 1)
        store.claim.assert_not_called()
        store.renew.assert_not_called()

    def test_mixed_static_and_live_credentials_are_rejected(self):
        store = create_autospec(NodeTaskStore, instance=True)
        with self.assertRaises(ValueError):
            _Coordinator(store, "fixture", {"worker-a": _TOKEN}, 10.0, authorize=lambda *_: None)


class P4TransportSocketTest(unittest.TestCase):
    def test_real_tls_checks_trust_hostname_and_protocol_before_claim(self):
        executable = _openssl()
        if executable is None:
            self.skipTest("OpenSSL unavailable to generate an ephemeral test certificate")
        root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory(prefix="suwan-p4-tls-") as directory:
            environment = isolated_environment(Path(directory))
            environment["PYTHONPATH"] = pathsep.join((str(root), str(root / "src")))
            result = subprocess.run(
                [sys.executable, "-B", "-X", "utf8", str(Path(__file__).resolve()), str(executable), directory],
                cwd=root, env=environment, capture_output=True, encoding="utf-8", timeout=30, check=False,
            )
        self.assertEqual(result.returncode, 0, result.stderr)


def _run_tls(openssl: str, folder: Path) -> None:
    guard = _guard_local_testing()
    key, certificate = folder / "fixture.key", folder / "fixture.crt"
    subprocess.run(
        [openssl, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1", "-subj", "/CN=127.0.0.1",
         "-addext", "subjectAltName=IP:127.0.0.1", "-keyout", str(key), "-out", str(certificate)],
        cwd=folder, capture_output=True, encoding="utf-8", timeout=10, check=True,
    )
    server_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_context.load_cert_chain(certificate, key)
    client_context = ssl.create_default_context(cafile=str(certificate))
    store = NodeTaskStore(folder / "queue.sqlite3")
    store.enqueue("task-a", 1, {"value": 1})
    checks = unittest.TestCase()
    with create_node_server(store, agent_id="fixture", node_tokens={"worker-a": _TOKEN},
                            host="127.0.0.1", tls_context=server_context) as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.03})
        thread.start()
        port = server.server_port
        try:
            trusted = NodeClient(port, tls_context=client_context, **_IDENTITY)
            checks.assertEqual(trusted.handshake()["node_id"], "worker-a")
            untrusted = NodeClient(port, tls_context=ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT), **_IDENTITY)
            with checks.assertRaises(NodeProtocolError) as raised:
                untrusted.claim()
            checks.assertEqual(raised.exception.code, "tls_verification_failed")

            wrong_name = NodeClient(port, host="wrong-name.invalid", tls_context=client_context, **_IDENTITY)
            resolve = socket.getaddrinfo
            with patch("socket.getaddrinfo", side_effect=lambda host, *a, **k: resolve(
                    "127.0.0.1" if host == "wrong-name.invalid" else host, *a, **k)):
                with checks.assertRaises(NodeProtocolError) as raised:
                    wrong_name.claim()
            checks.assertEqual(raised.exception.code, "tls_verification_failed")

            wrong_protocol = NodeClient(port, tls_context=client_context, **_IDENTITY)
            wrong_protocol._identity["protocol_version"] = 2
            with checks.assertRaises(NodeProtocolError) as raised:
                wrong_protocol.claim()
            checks.assertEqual(raised.exception.code, "protocol_mismatch")
            checks.assertEqual(store.get("task-a")["state"], "ready")
            checks.assertEqual(trusted.claim()["task_id"], "task-a")
            checks.assertEqual(guard["blocked_attempts"], 0)
        finally:
            server.shutdown()
            thread.join(3)


if __name__ == "__main__":
    _run_tls(sys.argv[1], Path(sys.argv[2]))
