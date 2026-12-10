"""Exercise a sealed P5 handoff, locally or in two separate environments."""
from __future__ import annotations

import argparse
from contextlib import ExitStack
from hashlib import sha256
import json
from pathlib import Path
import platform
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "src")]

from scripts.acceptance_p2 import _guard_local_testing
from scripts.acceptance_p4 import _Console, _certificate, _command, _require, _wait
from scripts.acceptance_p5 import _PILOT
from suwan.tasks.handoff_bundle import TICKET_NAME


def _command_p5(home, name, *args, expected_exit=0):
    return _command(home, name, *args, expected_exit=expected_exit, launcher=_PILOT)


def _authority(stack, home, control, owner, epoch, openssl):
    cert, key = _certificate(openssl, home)
    for member in ("a", "b"):
        witness = _Console(stack, home, "witness", "--control-dir", control, "--member", member, launcher=_PILOT)
        _require(witness.ready["state"] == "witnessing", "witness did not become active")
    coordinator = _Console(stack, home, "serve", "--control-dir", control, "--member", owner, "--epoch", epoch,
                           "--cert-file", cert, "--key-file", key, "--port", 0, launcher=_PILOT)
    return coordinator, cert


def _worker(stack, home, control, coordinator, cert, task_id, owner, epoch, node):
    token = home / f"{node}.token"
    pair = _command_p5(home, "pair", "--control-dir", control, "--member", owner, "--epoch", epoch,
                       "--node", node, "--token-file", token)
    _require(pair["state"] == "paired", "worker did not pair on its own host")
    worker = _Console(stack, home, "worker", "--data-dir", home / node, "--port", coordinator.ready["port"],
                      "--node", node, "--task", task_id, "--token-file", token, "--ca-file", cert, launcher=_PILOT)
    _require(worker.ready["lifecycle"] == "active", "worker did not become active")
    return worker


def _claim(worker):
    return _wait(lambda: worker.send("claim"), lambda reply: reply.get("result") is not None,
                 "worker could not claim the expected step")["result"]


def _prepare(target: Path):
    target.mkdir(parents=True, exist_ok=True)
    return _command_p5(target, "prepare-handoff", "--control-dir", target / "control", "--owner", "b")


def _export(ticket: Path, bundle: Path, openssl: Path) -> dict:
    with tempfile.TemporaryDirectory(prefix="suwan-p5-handoff-source-") as folder, ExitStack() as stack:
        home = Path(folder)
        control = home / "control"
        _command_p5(home, "init", "--control-dir", control, "--owner", "a")
        coordinator, cert = _authority(stack, home, control, "a", 1, openssl)
        task_id = coordinator.send("start")["task_id"]
        source = _worker(stack, home, control, coordinator, cert, task_id, "a", 1, "source-worker")
        first = _claim(source)
        _require(source.send("complete")["result"], "source did not save the first checkpoint")
        pending = _claim(source)
        _require(pending["task_id"] != first["task_id"], "checkpoint did not advance before export")
        exported = _command_p5(home, "export-handoff", "--control-dir", control, "--member", "a", "--epoch", 1,
                               "--ticket-file", ticket, "--output", bundle)
        _require(exported["source_retired"] and bundle.is_file(), "source did not retire before publication")
        _require(coordinator.send("cancel").get("reason") == "authority_stale",
                 "a still-live retired source could cancel the report")
        rejected = source.send("complete")
        _require(not rejected.get("result") and rejected.get("reason") == "authority_stale",
                 "a still-live retired source could accept a result")
        check = _command_p5(home, "status", "--control-dir", control)
        _require(check["retired"] and not check["writes_available"], "retirement was not durable")
        source.send("quit")
        coordinator.send("quit")
        return {"platform": platform.system(), "report_id": task_id, "leased_step": pending["task_id"],
                "previous_generation": pending["generation"], "source_retired_and_live_write_denied": True,
                "bundle_sha256": sha256(bundle.read_bytes()).hexdigest()}


def _resume(target: Path, bundle: Path, expected: dict, openssl: Path) -> dict:
    _require(sha256(bundle.read_bytes()).hexdigest() == expected["bundle_sha256"], "handoff bundle changed in transit")
    control = target / "control"
    with tempfile.TemporaryDirectory(prefix="suwan-p5-transport-copy-") as folder:
        copied = Path(folder) / "control"
        copied.mkdir()
        (copied / TICKET_NAME).write_bytes((control / TICKET_NAME).read_bytes())
        denied = _command_p5(target, "import-handoff", "--control-dir", copied, "--bundle", bundle, expected_exit=1)
        _require(denied.get("reason") == "FileNotFoundError" and not (copied / "authority.sqlite3").exists(),
                 "a copy of the transport files could activate another target")
    imported = _command_p5(target, "import-handoff", "--control-dir", control, "--bundle", bundle)
    _require(imported["task_id"] == expected["report_id"] and imported["epoch"] == 2,
             "target did not activate the same report under the next epoch")
    _require(not (control / "workspace" / "node_pairing.sqlite3").exists(),
             "source pairing data was carried to the target")
    duplicate = _command_p5(target, "import-handoff", "--control-dir", control, "--bundle", bundle)
    _require(duplicate == {**imported, "state": "handoff_already_imported"},
             "duplicate import did not acknowledge the same authority")
    with tempfile.TemporaryDirectory(prefix="suwan-p5-handoff-target-") as folder, ExitStack() as stack:
        home = Path(folder)
        coordinator, cert = _authority(stack, home, control, "b", 2, openssl)
        worker = _worker(stack, home, control, coordinator, cert, imported["task_id"], "b", 2, "target-worker")
        reclaimed = _claim(worker)
        _require(reclaimed["task_id"] == expected["leased_step"]
                 and reclaimed["generation"] > expected["previous_generation"], "target did not re-fence the old lease")
        _require(worker.send("complete")["result"], "target could not complete the inherited step")
        for _ in range(2):
            _claim(worker)
            _require(worker.send("complete")["result"], "target could not finish the report")
        restored = _wait(lambda: worker.send("restore"), lambda reply: reply.get("status") == "restored",
                         "target worker could not verify the final report")
        digest = sha256(Path(restored["path"]).read_bytes()).hexdigest()
        final = coordinator.send("status")
        _require(final["state"] == "succeeded" and final["task_id"] == expected["report_id"]
                 and final["artifact"]["sha256"] == restored["sha256"] == digest,
                 "target report or digest does not match the restored artifact")
        submitted = [event for event in coordinator.send("events")["events"] if event["event"] == "submitted"]
        _require(len(submitted) == len({event["task_id"] for event in submitted}) == 4
                 and [event["node_id"] for event in submitted] == ["source-worker"] + ["target-worker"] * 3,
                 "the report did not finish with four unique effective commits")
        worker.send("quit")
        coordinator.send("quit")
    return {**expected, "target_platform": platform.system(), "target_epoch": imported["epoch"],
            "target_reclaimed_generation": reclaimed["generation"], "report_sha256": digest,
            "effective_submissions": len(submitted), "pairing_recreated_on_target": True,
            "duplicate_import_acknowledged_without_activation": True, "transport_files_alone_cannot_activate": True}


def _write(path: Path, result: dict) -> None:
    with path.open("x", encoding="utf-8") as stream:
        json.dump(result, stream, ensure_ascii=False, indent=2)
        stream.write("\n")


def main():
    network = _guard_local_testing()
    parser = argparse.ArgumentParser(description=__doc__)
    roles = parser.add_subparsers(dest="role", required=True)
    roles.add_parser("prepare").add_argument("--target", type=Path, required=True)
    export = roles.add_parser("export")
    export.add_argument("--ticket", type=Path, required=True)
    export.add_argument("--bundle", type=Path, required=True)
    resume = roles.add_parser("resume")
    resume.add_argument("--target", type=Path, required=True)
    resume.add_argument("--bundle", type=Path, required=True)
    resume.add_argument("--source-evidence", type=Path, required=True)
    local = roles.add_parser("local")
    for command in (export, resume, local):
        command.add_argument("--openssl", type=Path, required=True)
        command.add_argument("--evidence", type=Path, required=True)
    args = parser.parse_args()
    if args.role == "prepare":
        print(json.dumps(_prepare(args.target.resolve())))
        return
    openssl = args.openssl.resolve(strict=True)
    if args.role == "export":
        result = _export(args.ticket.resolve(strict=True), args.bundle.resolve(), openssl)
    elif args.role == "resume":
        expected = json.loads(args.source_evidence.read_text(encoding="utf-8"))
        result = _resume(args.target.resolve(), args.bundle.resolve(strict=True), expected, openssl)
    else:
        with tempfile.TemporaryDirectory(prefix="suwan-p5-handoff-") as folder:
            home = Path(folder)
            prepared = _prepare(home / "target")
            bundle = home / "handoff.zip"
            expected = _export(Path(prepared["ticket_file"]), bundle, openssl)
            result = _resume(home / "target", bundle, expected, openssl)
    _require(network["blocked_attempts"] == 0, "acceptance attempted to reach a non-loopback address")
    _write(args.evidence, result)
    print(f"P5 handoff passed. {args.evidence}")


if __name__ == "__main__":
    main()
