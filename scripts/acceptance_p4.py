"""Exercise the P4 pilot with real HTTPS and three processes on one machine."""
from __future__ import annotations

import argparse
from contextlib import ExitStack, closing
from hashlib import sha256
import json
from pathlib import Path
from queue import Empty, Queue
import sqlite3
import subprocess
import sys
import tempfile
from threading import Thread
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts._offline import isolated_environment

_LOOPBACK = "127.0.0.1"
_PILOT = [
    sys.executable, "-B", "-X", "utf8", "-c",
    "from scripts.acceptance_p2 import _guard_local_testing;"
    "_guard_local_testing();"
    "from scripts.lan_p4 import main;"
    "raise SystemExit(main())",
]


class _Console:
    def __init__(self, stack, home, *args, launcher=_PILOT):
        self._lines = Queue()
        self.process = subprocess.Popen(
            [*launcher, *map(str, args)], cwd=ROOT, env=isolated_environment(home),
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8",
        )
        stack.callback(self.close)
        self._reader = Thread(target=self._read, daemon=True)
        self._reader.start()
        self.ready = self._receive()

    def _read(self):
        for line in self.process.stdout:
            self._lines.put(line)
        self._lines.put(None)

    def _receive(self):
        try:
            line = self._lines.get(timeout=12)
        except Empty as exc:
            raise RuntimeError("P4 process did not reply") from exc
        if line is None:
            self.process.wait(timeout=3)
            raise RuntimeError(f"P4 process closed its console: {self.process.stderr.read().strip()}")
        return json.loads(line)

    def send(self, command):
        self.process.stdin.write(command + "\n")
        self.process.stdin.flush()
        value = self._receive()
        if command == "quit":
            self.process.wait(timeout=8)
            return value
        if value.get("command") != command:
            raise RuntimeError("P4 pilot replied to a different command")
        return value["data"]

    def close(self):
        if self.process.poll() is None:
            self.process.kill()
            self.process.wait(timeout=5)
        self._reader.join(2)
        for pipe in (self.process.stdin, self.process.stdout, self.process.stderr):
            pipe.close()


def _command(home, *args, expected_exit=0, launcher=_PILOT):
    run = subprocess.run(
        [*launcher, *map(str, args)], cwd=ROOT, env=isolated_environment(home), stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8", timeout=15,
    )
    if run.returncode != expected_exit:
        raise RuntimeError(f"P4 command exit code {run.returncode}: {run.stderr.strip()}")
    return json.loads(run.stdout if expected_exit == 0 else run.stderr)


def _wait(operation, predicate, description):
    deadline = time.monotonic() + 16
    while time.monotonic() < deadline:
        result = operation()
        if predicate(result):
            return result
        time.sleep(0.1)
    raise RuntimeError(description)


def _require(condition, note):
    if not condition:
        raise RuntimeError(note)


def _certificate(openssl: Path, home: Path):
    cert, key = home / "test-cert.pem", home / "test-key.pem"
    subprocess.run(
        [str(openssl), "req", "-x509", "-newkey", "rsa:2048", "-nodes",
         "-keyout", str(key), "-out", str(cert), "-days", "1",
         "-subj", f"/CN={_LOOPBACK}", "-addext", f"subjectAltName=IP:{_LOOPBACK}"],
        cwd=home, check=True, timeout=25, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    return cert, key


def _check_invalid_event(authority, folder: Path, sequence: int) -> None:
    """Fail one event query while the same live coordinator stays available."""
    with closing(sqlite3.connect(folder / "node_tasks.sqlite3")) as db:
        saved = db.execute("SELECT at FROM node_task_event WHERE seq = ?", (sequence,)).fetchone()[0]
        with db:
            db.execute("UPDATE node_task_event SET at = ? WHERE seq = ?", (float("inf"), sequence))
        try:
            result = authority.send("events")
            _require(result == {"state": "storage_integrity_error", "reason": "invalid_event_timestamp",
                                "sequence": sequence}, "invalid event did not produce a targeted storage error")
            _require(authority.process.poll() is None and authority.send("status")["state"] == "succeeded",
                     "invalid event closed the live coordinator")
        finally:
            with db:
                db.execute("UPDATE node_task_event SET at = ? WHERE seq = ?", (saved, sequence))


def _experiment(home: Path, openssl: Path) -> dict:
    cert, key = _certificate(openssl, home)
    authority = home / "coordinator"
    token_a, token_b, token_expired = [home / f"{name}.token" for name in ("worker-a", "worker-b", "expired")]
    invalid = _command(home, "pair", "--data-dir", authority, "--node", "worker-a", "--token-file", token_a,
                       "--ttl-seconds", 0, expected_exit=1)
    _require(invalid["reason"] == "ValueError" and not token_a.exists(),
             "invalid pairing input left a credential file")
    for name, token, ttl in (("worker-a", token_a, 900), ("worker-b", token_b, 900), ("expired", token_expired, 1)):
        _require(_command(home, "pair", "--data-dir", authority, "--node", name, "--token-file", token,
                          "--ttl-seconds", ttl)["state"] == "paired", "P4 pairing failed")
    with ExitStack() as stack:
        def coordinator(port):
            return _Console(stack, home, "serve", "--data-dir", authority, "--bind", _LOOPBACK, "--port", port,
                            "--cert-file", cert, "--key-file", key)

        source = coordinator(0)
        port = source.ready["port"]
        task_id = source.send("start")["task_id"]

        def worker_args(name, token):
            return ("worker", "--data-dir", home / name, "--host", _LOOPBACK, "--port", port,
                    "--node", name, "--token-file", token, "--ca-file", cert, "--task", task_id)

        time.sleep(1.05)
        for name, token in (("missing", token_a), ("expired", token_expired)):
            denied = _command(home, *worker_args(name, token), expected_exit=1)
            _require(denied["reason"] == "not_paired", "unpaired or expired node succeeded")

        first = _Console(stack, home, *worker_args("worker-a", token_a))
        second = _Console(stack, home, *worker_args("worker-b", token_b))
        _require(len({source.process.pid, first.process.pid, second.process.pid}) == 3, "expected three processes")

        def claim(worker):
            return _wait(lambda: worker.send("claim"), lambda result: result.get("result") is not None,
                         "P4 step was not claimable")["result"]

        first_step = claim(first)
        _require(first.send("complete")["result"], "first worker did not complete the first checkpoint")
        delegated = claim(first)
        _require(first_step["task_id"] != delegated["task_id"], "the first step was delegated twice")
        _require(_command(home, "revoke", "--data-dir", authority, "--node", "worker-a")["state"] == "revoked",
                 "P4 revocation failed")
        _require(first.send("complete").get("reason") == "not_paired", "revoked worker could complete a step")
        first.process.kill()
        first.process.wait(timeout=5)

        resumed = claim(second)
        _require(resumed["task_id"] == delegated["task_id"] and resumed["generation"] > delegated["generation"],
                 "handoff did not use the same pending step with new execution authority")
        _require(second.send("complete")["result"], "replacement worker could not complete the pending step")
        for _ in range(2):
            claim(second)
            _require(second.send("complete")["result"], "replacement worker failed to finish report")
        restored = _wait(lambda: second.send("restore"), lambda result: result.get("status") == "restored",
                         "report could not be restored")
        digest = sha256(Path(restored["path"]).read_bytes()).hexdigest()
        _require(digest == restored["sha256"], "restored artifact does not match its announcement")
        report = source.send("status")
        _require(report["state"] == "succeeded" and report["task_id"] == task_id and
                 report["artifact"]["sha256"] == digest, "coordinator did not register the same report and digest")
        original = Path(report["artifact"]["path"])
        original_bytes = original.read_bytes()
        original.write_bytes(b"changed synthetic local report")
        try:
            changed = source.send("status")
            _require(changed["local_artifact_status"] == "changed" and changed["replica_status"] == "announced",
                     "status confused a changed local report with its valid replica")
            _require(second.send("restore").get("sha256") == digest,
                     "changing the local report interfered with replica restore")
        finally:
            original.write_bytes(original_bytes)
        records = [row for row in source.send("events")["events"] if row["event"] == "submitted"]
        _require([row["node_id"] for row in records] == ["worker-a", "worker-b", "worker-b", "worker-b"] and
                 len({row["task_id"] for row in records}) == 4, "missing or duplicate effective result")
        _check_invalid_event(source, authority, records[0]["seq"])
        source.send("quit")
        _require(second.send("sync").get("state") == "waiting_for_coordinator", "offline authority did not pause sync")
        export = Path(restored["path"])
        export.unlink()
        _require(second.send("restore").get("sha256") == digest and sha256(export.read_bytes()).hexdigest() == digest,
                 "a warm worker could not export its verified offline replica")
        second.send("quit")
        cold = _Console(stack, home, *worker_args("worker-b", token_b))
        _require(cold.ready["state"] == "waiting_for_coordinator" and cold.ready["task_id"] == task_id,
                 "cold worker did not enter a recoverable waiting state")
        _require(cold.send("status").get("state") == "waiting_for_coordinator",
                 "cold worker did not handle commands while waiting")
        export.unlink()
        _require(cold.send("restore").get("sha256") == digest and sha256(export.read_bytes()).hexdigest() == digest,
                 "a cold worker could not export its verified offline replica")
        export.unlink()
        with closing(sqlite3.connect(home / "worker-b" / "replica.sqlite3")) as db, db:
            db.execute("UPDATE replica_blob SET data = zeroblob(size) WHERE sha256 = ?", (digest,))
        _require(cold.send("restore").get("state") == "waiting_for_coordinator" and not export.exists(),
                 "the offline worker offered an unverified local report")
        rebooted = coordinator(port)
        _wait(lambda: cold.send("sync"), lambda result: "cursor" in result,
              "the same worker did not negotiate again after the authority returned")
        _require(rebooted.send("status")["task_id"] == task_id and
                 cold.send("restore").get("sha256") == digest and sha256(export.read_bytes()).hexdigest() == digest,
                 "authority and cold worker did not verify and recover the report")
        cold.send("quit")
        rebooted.send("quit")
        return {
            "scope": "single-host loopback, three native processes, synthetic input",
            "task_id": task_id, "artifact_sha256": digest, "https_verified": True,
            "unpaired_and_expired_rejected": True, "revoked_result_rejected": True,
            "replacement_after_worker_exit": True,
            "submitted": [{key: row[key] for key in ("seq", "task_id", "node_id", "generation")} for row in records],
            "coordinator_offline_wait_and_restart": True,
            "cold_worker_recovered_without_restart": True,
            "invalid_event_kept_coordinator_running": True,
            "invalid_pairing_left_output_unused": True,
            "changed_local_report_detected_and_replica_restored": True,
            "warm_and_cold_workers_restored_verified_local_report_offline": True,
            "damaged_local_report_was_rejected_offline_and_repaired_after_reconnect": True,
        }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--openssl", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True, help="new directory for acceptance evidence")
    args = parser.parse_args()
    openssl = args.openssl.resolve(strict=True)
    args.output.mkdir(parents=True, exist_ok=False)
    with tempfile.TemporaryDirectory(prefix="suwan-p4-pilot-") as temp:
        evidence = _experiment(Path(temp), openssl)
    result = args.output / "acceptance.json"
    result.write_text(json.dumps(evidence, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"P4 pilot passed. {result}")


if __name__ == "__main__":
    main()
