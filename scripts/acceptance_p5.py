"""Verify authority handoff and witness loss with native processes on one host."""
from __future__ import annotations

import argparse
from contextlib import ExitStack
from hashlib import sha256
import json
from pathlib import Path
import ssl
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "src")]

from scripts.acceptance_p2 import _guard_local_testing, _processor
from scripts.acceptance_p3 import _work_input
from scripts.acceptance_p4 import _Console, _certificate, _command, _require, _wait
from suwan.tasks.node_protocol import NodeClient, NodeProtocolError
from suwan.tasks.replica_store import ReplicaStore

_HOST = "127.0.0.1"
_AGENT = "suwan-p5-report"
_PILOT = [
    sys.executable, "-B", "-X", "utf8", "-c",
    "from scripts.acceptance_p2 import _guard_local_testing;"
    "_guard_local_testing();"
    "from scripts.lan_p5 import main;"
    "raise SystemExit(main())",
]


def _expect_protocol_error(action, code):
    try:
        action()
    except NodeProtocolError as exc:
        _require(exc.code == code, f"expected {code}, got {exc.code}")
        return
    raise RuntimeError(f"the coordinator did not return {code}")


def _experiment(home: Path, openssl: Path) -> dict:
    cert, key = _certificate(openssl, home)
    control = home / "control"
    token_a, token_b = home / "worker-a.token", home / "worker-b.token"
    p5_args = ("--control-dir", control)

    def p5_command(role, *args, expected_exit=0):
        return _command(home, role, *p5_args, *args, expected_exit=expected_exit, launcher=_PILOT)

    def status():
        return p5_command("status")

    p5_command("init", "--owner", "a")
    initial = status()
    _require((initial["owner"], initial["epoch"]) == ("a", 1) and not initial["writes_available"],
             "an initialized but empty control group permitted writes")

    with ExitStack() as stack:
        def witness(member):
            console = _Console(stack, home, "witness", *p5_args, "--member", member, launcher=_PILOT)
            _require(console.ready.get("state") == "witnessing", "witness did not join")
            return console

        def coordinator(member, epoch):
            return _Console(stack, home, "serve", *p5_args, "--member", member, "--epoch", epoch,
                            "--cert-file", cert, "--key-file", key, "--port", 0, launcher=_PILOT)

        def worker_args(server, task_id, node, token, folder):
            return ("worker", "--data-dir", folder, "--host", _HOST, "--port", server.ready["port"],
                    "--agent-id", _AGENT, "--node", node, "--token-file", token, "--ca-file", cert,
                    "--task", task_id)

        def worker(server, task_id, node, token):
            executor = _Console(stack, home, *worker_args(server, task_id, node, token, home / node),
                                launcher=_PILOT)
            _require(executor.ready.get("lifecycle") == "active", "paired executor did not become active")
            return executor

        def claim(executor):
            return _wait(lambda: executor.send("claim"), lambda reply: reply.get("result") is not None,
                         "the report step was not claimable")["result"]

        witness_a = witness("a")
        one = status()
        _require(one["online"] == {"a": True, "b": False} and not one["writes_available"],
                 "one witness was enough to start writing")
        alone = p5_command("serve", "--member", "a", "--epoch", 1, "--cert-file", cert, "--key-file", key,
                           "--port", 0, expected_exit=1)
        _require(alone.get("reason") == "authority_unavailable", "server started with one witness")
        witness_b = witness("b")
        _require(status()["writes_available"], "two live witnesses did not enable changes")

        for name, token in (("worker-a", token_a), ("worker-b", token_b)):
            paired = p5_command("pair", "--member", "a", "--epoch", 1, "--node", name, "--token-file", token)
            _require(paired["state"] == "paired", "fixture worker could not pair")
        owner_a = coordinator("a", 1)
        report_id = owner_a.send("start")["task_id"]
        failed_folder = home / "failed-worker"
        failed_args = worker_args(owner_a, report_id, "worker-b", token_a, failed_folder)
        failed_worker = _command(home, *failed_args, expected_exit=1, launcher=_PILOT)
        _require(failed_worker.get("reason") == "not_paired" and not (failed_folder / "replica.sqlite3").exists(),
                 "a rejected executor reported a successful join")
        first_worker = worker(owner_a, report_id, "worker-a", token_a)
        first = claim(first_worker)
        _require(first_worker.send("complete")["result"], "owner A did not accept the first checkpoint")
        pending = claim(first_worker)
        _require(first["task_id"] != pending["task_id"], "the first checkpoint was granted again")

        context = ssl.create_default_context(cafile=cert)

        def receipt_client(server):
            return NodeClient(server.ready["port"], agent_id=_AGENT, node_id=pending["node_id"],
                              instance_id=pending["instance_id"], token=token_a.read_text(encoding="ascii").strip(),
                              host=_HOST, tls_context=context)

        old_client = receipt_client(owner_a)
        local = ReplicaStore(home / "worker-a" / "replica.sqlite3")
        pending_result = _processor(_work_input(local, pending["payload"]))
        witness_b.process.kill()
        witness_b.process.wait(timeout=5)
        frozen = status()
        _require(frozen["online"] == {"a": True, "b": False} and not frozen["writes_available"],
                 "witness exit did not freeze writes")
        _require(owner_a.send("cancel").get("reason") == "authority_unavailable",
                 "owner A accepted a cancel without both witnesses")
        blocked = first_worker.send("complete")
        _require(blocked.get("result") is False and blocked.get("reason") == "authority_unavailable",
                 "the existing worker could complete a step while writes were frozen")
        _expect_protocol_error(lambda: old_client.submit(pending, pending_result), "authority_unavailable")
        denied = p5_command("transfer", "--member", "a", "--epoch", 1, "--to", "b", expected_exit=1)
        _require(denied.get("reason") == "authority_unavailable" and status()["epoch"] == 1,
                 "a one-witness transfer changed the epoch")

        rejoined_b = witness("b")
        _require(status()["writes_available"] and old_client.renew(pending),
                 "the same owner or worker lease did not resume after the witness returned")
        p5_command("transfer", "--member", "a", "--epoch", 1, "--to", "b")
        promoted = status()
        _require((promoted["owner"], promoted["epoch"]) == ("b", 2), "handoff did not advance the epoch")
        _expect_protocol_error(lambda: old_client.submit(pending, pending_result), "authority_stale")

        owner_b = coordinator("b", 2)
        _require(owner_a.process.poll() is None and owner_a.process.pid != owner_b.process.pid,
                 "old and new coordinators were not independently live")
        _require(owner_a.send("cancel").get("reason") == "authority_stale",
                 "old live coordinator could still cancel under the new epoch")
        _require(receipt_client(owner_b).submit(pending, pending_result) is False,
                 "new coordinator accepted the previous epoch's lease")
        _require(owner_b.send("status")["task_id"] == report_id, "handoff created a different report")

        replacement = worker(owner_b, report_id, "worker-b", token_b)
        reclaimed = claim(replacement)
        _require(reclaimed["task_id"] == pending["task_id"] and reclaimed["generation"] > pending["generation"],
                 "replacement did not reclaim the same step with a fresh grant")
        _require(replacement.send("drain") == {"lifecycle": "draining"},
                 "the worker did not begin draining an outstanding lease")
        _require(replacement.send("claim") == {"result": None, "status": "draining"},
                 "a draining worker was allowed to take another step")
        drained = replacement.send("complete")
        _require(drained["result"] and drained["lifecycle"] == "drained",
                 "a draining worker could not commit its held lease and become drained")
        _require(replacement.send("claim") == {"result": None, "status": "drained"},
                 "a drained worker was allowed to take another step")
        replacement.send("quit")
        restarted = worker(owner_b, report_id, "worker-b", token_b)
        _require(restarted.process.pid != replacement.process.pid, "a drained process did not exit")
        for _ in range(2):
            claim(restarted)
            _require(restarted.send("complete")["result"], "replacement could not complete the report")
        restored = _wait(lambda: restarted.send("restore"), lambda reply: reply.get("status") == "restored",
                         "replacement could not restore the original report")
        digest = sha256(Path(restored["path"]).read_bytes()).hexdigest()
        final = owner_b.send("status")
        _require(final["state"] == "succeeded" and final["task_id"] == report_id,
                 "new coordinator did not finish the original report")
        _require(digest == restored["sha256"] == final["artifact"]["sha256"],
                 "restored and registered report digests differ")
        submitted = [event for event in owner_b.send("events")["events"] if event["event"] == "submitted"]
        _require(len({event["task_id"] for event in submitted}) == len(submitted) == 4,
                 "expected four unique committed report steps")
        _require([event["node_id"] for event in submitted] == ["worker-a", "worker-b", "worker-b", "worker-b"],
                 "an old or unexpected worker committed a step")

        restarted.send("quit")
        first_worker.send("quit")
        owner_b.send("quit")
        owner_a.send("quit")
        rejoined_b.send("quit")
        witness_a.send("quit")
        _require(not status()["writes_available"], "exited witnesses still looked online")

    return {
        "scope": "same host and local control disk; independent processes; HTTPS loopback; synthetic report",
        "one_witness_prevented_start_and_transfer": True,
        "witness_process_exit_froze_cancel_and_submit": True,
        "witness_rejoin_resumed_current_owner": True,
        "authority_transition": [{"owner": "a", "epoch": 1}, {"owner": "b", "epoch": 2}],
        "old_live_coordinator_rejected_submit_and_cancel": True,
        "new_coordinator_rejected_old_lease": True,
        "failed_worker_start_did_not_join": True,
        "draining_worker_completed_held_lease_and_refused_new_claims": True,
        "drained_worker_exited_and_new_process_rejoined": True,
        "report_id": report_id,
        "report_sha256": digest,
        "effective_step_submissions": len(submitted),
        "stopped_witnesses_shown_offline": True,
    }


def main() -> None:
    guard = _guard_local_testing()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--openssl", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True, help="new directory for acceptance evidence")
    args = parser.parse_args()
    openssl = args.openssl.resolve(strict=True)
    args.output.mkdir(parents=True, exist_ok=False)
    with tempfile.TemporaryDirectory(prefix="suwan-p5-pilot-") as temp:
        evidence = _experiment(Path(temp), openssl)
    _require(guard["blocked_attempts"] == 0, "P5 acceptance attempted non-local access")
    result = args.output / "acceptance.json"
    result.write_text(json.dumps(evidence, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"P5 local authority pilot passed. {result}")


if __name__ == "__main__":
    main()
