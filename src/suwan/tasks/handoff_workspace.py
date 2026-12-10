"""Make the fixed P5 fixture portable while its source authority is sealed."""

from contextlib import closing, contextmanager
from hashlib import sha256
import os
from pathlib import Path
import re
import sqlite3
import stat
from time import monotonic

from suwan.services.report_replication import replicated_input
from suwan.services.report_task import _strict_report_json
from suwan.tasks import node_store, replica_store, report_store


_DATABASE_LIMIT = 16 * 1024 * 1024
_FILE_LIMIT = 4 * 1024 * 1024
_MAX_EVENTS = 128
_DATABASES = {
    "report_tasks.sqlite3": report_store,
    "node_tasks.sqlite3": node_store,
    "replica.sqlite3": replica_store,
}
# Fix the handoff format to the synthetic acceptance fixture. Deliberate
# changes to scripts/_report_fixture.py need a new portable fixture version.
_INSTRUCTION = "d0b957a8ee5d7e8aa4c18920cd87e6303ecce72cf352d0246055f6f2d63b4d4d"
_REPORT = "32dc73d8c8782e5204b369ce7f7aef04b2a3a5934962040c208f4c8b90871b7b"
_SOURCES = (
    ("S01-初版公告.md", "48c1cff8a7198a69ccc2c7615cd37cc01c6cc3781a59d2f138c797e51d971e08", 4),
    ("S02-报名统计.txt", "4bf0fb4a3409c37cb6e2053876fadcee3fd95b5bf9fe63d006c1e99b0a2868af", 3),
    ("S03-最终变更.md", "aa4ce3446ec89b0374540ac2e557b0aa30409dec69ffc4aa689f73c6b5254683", 5),
)
_RESULTS = {
    "S01-1": "b21395bf9a9fa538014ee760bfe241ba48be4d4724dc69e52c6cbb1f8d27960f",
    "S02-1": "8102081213d3f16659c3849c994213563e43af4aaa8019c048ec5688cc4b445b",
    "S03-1": "482d30f647b4913b0756c4e24a3c4f4ce14cba20060af685e394da671c7b824e",
    "summary": "d5e5eb79e284b323c40a9a33dcaf3affdd9ff7237c21304e115ec46df3bdaa52",
}


def _fixture_plan() -> list[dict]:
    plan = [
        {"id": name[:3] + "-1", "kind": "extract", "source_id": name[:3], "first_line": 1, "last_line": lines}
        for name, _, lines in _SOURCES
    ]
    plan.extend(({"id": "summary", "kind": "synthesize"}, {"id": "publish", "kind": "publish"}))
    return plan


_PLAN = _fixture_plan()


def _absolute(path: Path) -> Path:
    canonical = Path(os.path.abspath(path))
    if canonical.resolve() != canonical or canonical.is_junction():
        raise ValueError("handoff directory redirects to another location")
    return canonical


def _regular(path: Path, limit: int) -> os.stat_result:
    info = path.lstat()
    if (path.resolve() != path or path.is_junction() or not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1 or not 0 < info.st_size <= limit):
        raise ValueError("invalid or oversized handoff file")
    return info


def _verified_file(path: Path, expected: str) -> bytes:
    info = _regular(path, _FILE_LIMIT)
    with path.open("rb") as stream:
        if not os.path.samestat(info, os.fstat(stream.fileno())):
            raise ValueError("handoff file changed before opening")
        raw = stream.read(_FILE_LIMIT + 1)
    if len(raw) > _FILE_LIMIT or sha256(raw).hexdigest() != expected:
        raise ValueError("handoff content does not match its expected digest")
    return raw


@contextmanager
def _database(path: Path, *, write: bool = False):
    mode = "rw" if write else "ro"
    with closing(sqlite3.connect(f"{path.as_uri()}?mode={mode}", uri=True, timeout=1)) as db, db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA trusted_schema = OFF")
        yield db


def _snapshot(source: Path, destination: Path) -> None:
    _regular(source, _DATABASE_LIMIT)
    for suffix in ("-wal", "-shm", "-journal"):
        sidecar = source.with_name(source.name + suffix)
        if sidecar.exists() or sidecar.is_symlink():
            _regular(sidecar, _DATABASE_LIMIT)
    deadline = monotonic() + 5

    def progress(status, remaining, total):
        if status in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED) or monotonic() > deadline:
            raise ValueError("could not snapshot the sealed handoff database")

    with _database(source) as src, closing(sqlite3.connect(destination)) as dst:
        if src.execute("PRAGMA page_count").fetchone()[0] * src.execute("PRAGMA page_size").fetchone()[0] > _DATABASE_LIMIT:
            raise ValueError("handoff database exceeds its size bound")
        src.backup(dst, pages=64, progress=progress)
        if dst.execute("PRAGMA journal_mode = DELETE").fetchone()[0] != "delete":
            raise ValueError("handoff snapshot requires a standalone database")


def _check_databases(root: Path) -> None:
    for name, store in _DATABASES.items():
        path = root / name
        _regular(path, _DATABASE_LIMIT)
        with _database(path) as db:
            identity = db.execute("PRAGMA application_id").fetchone()[0]
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if (identity, version) != (store._APPLICATION_ID, store._SCHEMA_VERSION):
                raise ValueError("unsupported handoff database format")
            if db.execute("PRAGMA integrity_check(1)").fetchone()[0] != "ok" or db.execute(
                "PRAGMA foreign_key_check"
            ).fetchone() is not None:
                raise ValueError("handoff database integrity check failed")


def _fingerprint(value) -> str:
    return sha256(report_store._json(value).encode("utf-8")).hexdigest()


def _fixture_result(step_id: str, value) -> None:
    if _fingerprint(value) != _RESULTS[step_id]:
        raise ValueError("handoff contains a result outside the fixed fixture")


def _reference_path(root: Path | None, relative: str) -> str:
    return relative if root is None else str(root / relative)


def _check_progress(task, steps, tail, claims) -> None:
    state = task["state"]
    if tail is None or any(tail[key] != task[key] for key in ("revision", "state", "reason", "source_id")):
        raise ValueError("handoff report state does not match its last event")
    positions = [row["position"] for row in steps]
    if positions != list(range(len(steps))) or any(row["task_id"] != task["id"] for row in steps):
        raise ValueError("handoff report step order is invalid")
    remaining = [row for row in steps if row["state"] != "completed"]
    if not remaining:
        if state != "succeeded" or tail["step_id"] != steps[-1]["id"] or tail["attempt"] != steps[-1]["attempt"]:
            raise ValueError("handoff report has no pending step or publication receipt")
        return
    first, *later = remaining
    if any(row["state"] == "completed" for row in steps[first["position"] + 1:]):
        raise ValueError("handoff completed steps must form a prefix")
    if state == "cancelled":
        valid = all(row["state"] == "cancelled" for row in remaining)
    else:
        allowed = {"ready": {"pending"}, "paused": {"pending"}, "running": {"running"},
                   "unknown": {"unknown"}, "failed": {"pending", "failed"}}
        valid = first["state"] in allowed.get(state, set()) and all(row["state"] == "pending" for row in later)
    if not valid:
        raise ValueError("handoff report and step states disagree")
    if state == "running" and (
        (tail["step_id"], tail["attempt"], tail["call_key"]) != (first["id"], first["attempt"], first["call_key"])
        or (first["id"], first["attempt"]) not in {(step, attempt) for step, attempt, _ in claims}
    ):
        raise ValueError("handoff running step has no matching claim")


def _fixture_report(root: Path, paths: Path | None):
    store = report_store.ReportTaskStore(root / "report_tasks.sqlite3")
    with _database(store.path) as db:
        tasks = db.execute("SELECT * FROM report_task LIMIT 2").fetchall()
        if len(tasks) != 1:
            raise ValueError("handoff requires one fixture report")
        task = tasks[0]
        if (not re.fullmatch("[a-f0-9]{32}", task["id"]) or task["request_key"] != "p2-fixture-report"
                or sha256(task["instruction"].encode("utf-8")).hexdigest() != _INSTRUCTION):
            raise ValueError("handoff requires the frozen fixture report")
        sources = [{"id": name[:3], "path": _reference_path(paths, f"sources/{name}"), "sha256": digest,
                    "scope": "local", "line_numbering": "physical"} for name, digest, _ in _SOURCES]
        if (_strict_report_json(task["sources_json"]) != sources
                or task["input_sha256"] != _fingerprint([task["instruction"], sources, _PLAN])):
            raise ValueError("handoff report input or source references do not match")
        steps = db.execute("SELECT * FROM report_step ORDER BY position LIMIT 6").fetchall()
        if [_strict_report_json(row["spec_json"]) for row in steps] != _PLAN:
            raise ValueError("handoff fixture step plan does not match")
        claims = {(row["step_id"], row["attempt"], row["revision"]) for row in db.execute(
            "SELECT step_id, attempt, revision FROM report_event WHERE event = 'claimed'"
        )}
        tail = db.execute("SELECT * FROM report_event WHERE task_id = ? ORDER BY revision DESC LIMIT 1",
                          (task["id"],)).fetchone()
        _check_progress(task, steps, tail, claims)
    artifact = f"reports/report-{task['id']}.md" if task["state"] == "succeeded" else None
    if artifact is not None and (task["artifact_path"], task["artifact_sha256"]) != (
        _reference_path(paths, artifact), _REPORT,
    ):
        raise ValueError("handoff artifact receipt does not match the frozen report")
    results = {}
    for row, spec in zip(steps, _PLAN, strict=True):
        step_id = spec["id"]
        if row["id"] != step_id:
            raise ValueError("handoff step identity does not match its receipt")
        if row["state"] != "completed":
            continue
        result = _strict_report_json(row["result_json"])
        if spec["kind"] == "publish":
            if artifact is None or result != {"path": _reference_path(paths, artifact), "sha256": _REPORT}:
                raise ValueError("handoff publication does not match the report receipt")
        else:
            value = result
            if spec["kind"] == "extract":
                if not isinstance(result, dict) or set(result) != {"findings"}:
                    raise ValueError("handoff extraction result has an invalid shape")
                value = result["findings"]
            _fixture_result(step_id, value)
            results[step_id] = (row["attempt"], _fingerprint(result))
    if artifact is not None and steps[-1]["state"] != "completed":
        raise ValueError("handoff artifact has no completed publication step")
    return task, sources, artifact, claims, results


def _assert_history(root: Path, task, claims: set, results: dict, artifact: str | None, *, prune: bool) -> None:
    replica = replica_store.ReplicaStore(root / "replica.sqlite3")
    events = replica.events(0, _MAX_EVENTS + 1)
    if len(events) != replica.cursor or len(events) > _MAX_EVENTS:
        raise ValueError("handoff replica history is oversized or incomplete")
    sources = [{"source_id": name[:3], "sha256": digest, "line_numbering": "physical"} for name, digest, _ in _SOURCES]
    checkpoints = {}
    saw_artifact = False
    for event in events:
        if event["task_id"] != task["id"]:
            raise ValueError("handoff replica contains another task")
        payload = event["payload"]
        if event["kind"] == "artifact":
            if (artifact is None or saw_artifact or payload != {"format": 1, "version": task["revision"], "sha256": _REPORT}
                    or event["objects"] != [_REPORT] or event["event_key"] != f"report:{task['id']}:artifact:{task['revision']}"
                    or replica.get_blob(_REPORT) is None):
                raise ValueError("handoff replica artifact does not match its report")
            saw_artifact = True
            continue
        step = payload["step"]
        step_id = step["id"]
        key = f"report:{task['id']}:{step_id}:{step['attempt']}"
        if (event["event_key"] != key or (step_id, step["attempt"], step["version"]) not in claims
                or payload["instruction"] != task["instruction"] or payload["plan"] != _PLAN
                or payload["sources"] != sources or any(
                    results.get(item["id"]) != (item["attempt"], item["sha256"]) for item in payload["checkpoints"]
                )):
            raise ValueError("handoff checkpoint does not match the report's history")
        replicated_input(replica, event, step)
        checkpoints[key] = event

    queue = node_store.NodeTaskStore(root / "node_tasks.sqlite3")
    with _database(queue.path) as db:
        tasks = db.execute("SELECT * FROM node_task LIMIT ?", (_MAX_EVENTS + 1,)).fetchall()
    if len(tasks) > _MAX_EVENTS:
        raise ValueError("handoff task queue is oversized")
    for row in tasks:
        event = checkpoints.get(row["task_id"])
        if event is None:
            raise ValueError("handoff delegation has no checkpoint")
        spec = event["payload"]["step"]
        if (row["version"] != spec["version"] or node_store._decode_node_object(row["payload_json"])
                != {"operation": "replicated_report", "checkpoint_seq": event["seq"], "step": spec}):
            raise ValueError("handoff delegation does not match its checkpoint")
        if row["state"] == "succeeded":
            result = node_store._decode_node_object(row["result_json"])
            if set(result) != {"value"}:
                raise ValueError("handoff delegation contains an invalid result")
            _fixture_result(spec["id"], result["value"])
    with _database(replica.path, write=prune) as db:
        query = "FROM replica_blob WHERE sha256 NOT IN (SELECT sha256 FROM replica_reference)"
        if prune:
            db.execute("DELETE " + query)
        elif db.execute("SELECT 1 " + query + " LIMIT 1").fetchone() is not None:
            raise ValueError("handoff replica contains objects outside the committed report")


def _rewrite(root: Path, task, sources: list[dict], artifact: str | None, final: Path | None) -> None:
    new_sources = [{**item, "path": _reference_path(final, f"sources/{name}")}
                   for item, (name, _, _) in zip(sources, _SOURCES, strict=True)]
    new_path = _reference_path(final, artifact) if artifact is not None else None
    with _database(root / "report_tasks.sqlite3", write=True) as db:
        db.execute(
            "UPDATE report_task SET sources_json = ?, input_sha256 = ?, artifact_path = ? WHERE id = ?",
            (report_store._json(new_sources), _fingerprint([task["instruction"], new_sources, _PLAN]),
             new_path, task["id"]),
        )
        if artifact is not None:
            db.execute(
                "UPDATE report_step SET result_json = ? WHERE task_id = ? AND id = 'publish'",
                (report_store._json({"path": new_path, "sha256": _REPORT}), task["id"]),
            )


def _assets(source: Path, destination: Path | None, artifact: str | None) -> None:
    files = {f"sources/{name}": digest for name, digest, _ in _SOURCES}
    if artifact is not None:
        files[artifact] = _REPORT
    for name, digest in files.items():
        try:
            contents = _verified_file(source / name, digest)
        except (OSError, ValueError) as exc:
            if destination is None or name != artifact:
                raise
            try:
                contents = replica_store.ReplicaStore(destination / "replica.sqlite3").get_blob(digest)
            except replica_store.ReplicaIntegrityError as error:
                raise ValueError("handoff original report and replica are unavailable") from error
            if contents is None:
                raise ValueError("handoff original report and replica are unavailable") from exc
        if destination is not None:
            output = destination / name
            output.parent.mkdir(exist_ok=True)
            with output.open("xb") as stream:
                stream.write(contents)
            if name == artifact:
                replica_store.ReplicaStore(destination / "replica.sqlite3").put_blob(contents, digest)


def _check_entries(root: Path, artifact: str | None) -> None:
    names = set(_DATABASES) | {"sources"}
    if artifact is not None:
        names.add("reports")
    if {path.name for path in root.iterdir()} != names:
        raise ValueError("unexpected handoff workspace contents")
    for directory in ("sources", "reports") if artifact is not None else ("sources",):
        path = root / directory
        if _absolute(path) != path:
            raise ValueError("unexpected handoff directory")
        expected = {name for name, _, _ in _SOURCES} if directory == "sources" else {Path(artifact).name}
        if {child.name for child in path.iterdir()} != expected:
            raise ValueError("unexpected handoff asset")


def freeze_workspace(source_workspace: Path, staging: Path) -> None:
    """Export a sealed workspace to an empty staging directory using SQLite backup."""
    source, root = _absolute(source_workspace), _absolute(staging)
    if root.is_relative_to(source) or source.is_relative_to(root):
        raise ValueError("handoff source and staging must be independent directories")
    root.mkdir(exist_ok=True)
    if any(root.iterdir()):
        raise ValueError("handoff staging directory is not empty")
    for name in _DATABASES:
        _snapshot(source / name, root / name)
    _check_databases(root)
    task, sources, artifact, claims, results = _fixture_report(root, source)
    _assets(source, root, artifact)
    _assert_history(root, task, claims, results, artifact, prune=True)
    _rewrite(root, task, sources, artifact, None)
    # Remove stale pages so unreferenced objects and original paths do not
    # travel in otherwise unused portions of the SQLite files.
    for name in _DATABASES:
        with _database(root / name, write=True) as db:
            db.execute("VACUUM")
    _check_entries(root, artifact)


def bind_workspace(staging: Path, destination_workspace: Path) -> str:
    """Bind a verified portable staging copy to the final, untouched destination."""
    root, final = _absolute(staging), _absolute(destination_workspace)
    if root.is_relative_to(final) or final.is_relative_to(root):
        raise ValueError("handoff staging and destination must be independent directories")
    # Reject unexpected SQLite sidecars before allowing SQLite to inspect any
    # database. The single publication filename is verified again from its row.
    artifact_dir = _absolute(root / "reports")
    candidate = None
    if artifact_dir.exists():
        names = [path.name for path in artifact_dir.iterdir()]
        if len(names) != 1 or re.fullmatch(r"report-[a-f0-9]{32}\.md", names[0]) is None:
            raise ValueError("handoff artifact name is invalid")
        candidate = f"reports/{names[0]}"
    _check_entries(root, candidate)
    _check_databases(root)
    task, sources, artifact, claims, results = _fixture_report(root, None)
    if artifact != candidate:
        raise ValueError("handoff workspace does not match its artifact receipt")
    _assert_history(root, task, claims, results, artifact, prune=False)
    _assets(root, None, artifact)
    _rewrite(root, task, sources, artifact, final)
    return task["id"]
