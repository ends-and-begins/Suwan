"""Paired loopback or TLS transport for task coordination and replica reads."""

from __future__ import annotations

from base64 import b64decode, b64encode
from binascii import Error as Base64Error
from collections.abc import Callable
from contextlib import AbstractContextManager, nullcontext
from http.client import HTTPConnection, HTTPException, HTTPSConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from ipaddress import IPv4Address, IPv6Address, ip_address
import json
import math
import re
from secrets import compare_digest
import socket
from socketserver import TCPServer
import sqlite3
import ssl
from typing import Any

from suwan.tasks.authority import AuthorityError
from suwan.tasks.node_store import (
    MAX_LEASE_SECONDS,
    MIN_LEASE_SECONDS,
    InvalidNodeResult,
    NodeObjectTooLarge,
    NodeTaskStore,
    serialize_node_object,
)
from suwan.tasks.replica_store import (
    EMPTY_HISTORY_DIGEST,
    MAX_BLOB_BYTES,
    MAX_EVENT_PAGE,
    ReplicaConflictError,
    ReplicaIntegrityError,
    ReplicaStore,
    _chain_digest,
    _encode_event,
)


_HOST = "127.0.0.1"
_DNS_LABEL = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?")
_VERSION = 1
_CAPABILITY = "report-fixture-v1"
_LIMIT = 256 * 1024
_MAX_EVENT_COUNT = 500
_MAX_SEQUENCE = 2**63 - 1
REPLICA_CHUNK_BYTES = 48 * 1024
_REPLICA_EVENT_BATCH = 32
_PREFIX = "/p2/"
_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_REPORT_ID = re.compile(r"[0-9a-f]{32}")
_REPORT_SOURCE_ID = re.compile(r"S(?:0[1-9]|1[0-2])")
_IDENTITY_FIELDS = frozenset({"agent_id", "node_id", "instance_id", "protocol_version", "capability"})
_LEASE_FIELDS = frozenset({"task_id", "version", "generation"})
_REPORT_STEP_FIELDS = frozenset({"task_id", "id", "kind", "attempt", "version"})
_EVENT_FIELDS = (
    "seq", "event", "task_id", "version", "node_id", "instance_id", "generation", "expires_at", "at",
)
_PAGE_FIELDS = (*_EVENT_FIELDS, "reason")
_REPLICA_EVENT_FIELDS = ("seq", "event_key", "task_id", "kind", "payload", "objects")
_REPLICA_PAGE_FIELDS = frozenset({"after", "prefix_digest", "end_digest", "tail", "events", "blocked_at"})
_REPLICA_CHUNK_FIELDS = frozenset({"sha256", "offset", "total", "data"})
_FAILURE_REASON = re.compile(r"[a-z][a-z0-9_]{0,63}")
_BODY_FIELDS = {
    "handshake": frozenset(),
    "claim": frozenset(),
    "renew": _LEASE_FIELDS,
    "lease-status": _LEASE_FIELDS,
    "submit": _LEASE_FIELDS | {"result"},
    "fail": _LEASE_FIELDS | {"reason", "retryable"},
    "events": frozenset({"after", "limit"}),
    "events_page": frozenset({"after", "limit"}),
    "replica-events": frozenset({"after", "limit"}),
    "replica-page": frozenset({"after", "limit", "prefix_digest"}),
    "replica-object": frozenset({"sha256", "offset"}),
    "replica-claim": frozenset({"checkpoint_seq"}),
}
_MUTATIONS = frozenset({"claim", "replica-claim", "renew", "submit", "fail"})
_ERROR_STATUS = {
    "invalid_request": 400,
    "invalid_result": 422,
    "not_paired": 403,
    "unknown_operation": 404,
    "protocol_mismatch": 409,
    "checkpoint_required": 409,
    "replica_integrity": 409,
    "replica_history_mismatch": 409,
    "replica_history_damaged": 409,
    "replica_history_unsupported": 409,
    "replica_object_unavailable": 404,
    "request_too_large": 413,
    "result_too_large": 413,
    "response_too_large": 413,
    "storage_busy": 503,
    "storage_unavailable": 503,
    "authority_stale": 409,
    "authority_unavailable": 503,
}


class NodeProtocolError(Exception):
    """A bounded error code shared by the coordinator and its clients."""

    def __init__(self, code: str, *, sequence: int | None = None) -> None:
        super().__init__(code)
        self.code = code
        self.sequence = sequence


def _identifier(value: object) -> bool:
    return isinstance(value, str) and _IDENTIFIER.fullmatch(value) is not None


def _token(value: object) -> bool:
    return isinstance(value, str) and 0 < len(value) <= 256 and all(33 <= ord(char) <= 126 for char in value)


def _address(host: str, *, listener: bool) -> IPv4Address | IPv6Address | None:
    if not isinstance(host, str) or not host or len(host) > 253:
        raise ValueError("invalid node host")
    try:
        address = ip_address(host)
    except ValueError as exc:
        if listener or not all(_DNS_LABEL.fullmatch(label) for label in host.removesuffix(".").split(".")):
            raise ValueError("invalid node host") from exc
        return None
    if address.is_unspecified or address.is_multicast:
        raise ValueError("a node host must identify one endpoint")
    return address


def _secure_context(context: ssl.SSLContext, *, client: bool) -> None:
    if not isinstance(context, ssl.SSLContext) or context.minimum_version < ssl.TLSVersion.TLSv1_2:
        raise ValueError("node transport requires TLS 1.2 or newer")
    if client:
        if not context.check_hostname or context.verify_mode != ssl.CERT_REQUIRED:
            raise ValueError("node client requires a verified certificate and hostname")
    elif context.protocol != ssl.PROTOCOL_TLS_SERVER:
        raise ValueError("a server-side TLS context is required")


def _integer(value: object, lower: int, upper: int = _MAX_SEQUENCE) -> bool:
    return type(value) is int and lower <= value <= upper


def _digest(value: object) -> bool:
    return isinstance(value, str) and _SHA256.fullmatch(value) is not None


def _identity(agent_id: str, node_id: str, instance_id: str) -> dict:
    if not all(_identifier(value) for value in (agent_id, node_id, instance_id)):
        raise ValueError("invalid P2 identity")
    return {"agent_id": agent_id, "node_id": node_id, "instance_id": instance_id,
            "protocol_version": _VERSION, "capability": _CAPABILITY}


def _object_pairs(pairs: list[tuple[str, Any]]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON field")
        result[key] = value
    return result


def _finite(value: str) -> float:
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("non-finite JSON number")
    return number


def _json_object(raw: bytes) -> dict:
    value = json.loads(raw.decode("utf-8"), object_pairs_hook=_object_pairs, parse_float=_finite,
                       parse_constant=_finite)
    if type(value) is not dict:
        raise ValueError("P2 message must be a JSON object")
    return value


def _json_bytes(value: dict) -> bytes:
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")


def _length(headers) -> int:
    lengths = headers.get_all("Content-Length", [])
    if (
        headers.get_content_type() != "application/json" or headers.get("Transfer-Encoding") is not None
        or len(lengths) != 1 or re.fullmatch(r"[0-9]{1,8}", lengths[0]) is None
    ):
        raise NodeProtocolError("invalid_request")
    length = int(lengths[0])
    if length > _LIMIT:
        raise NodeProtocolError("request_too_large")
    if length == 0:
        raise NodeProtocolError("invalid_request")
    return length


def _lease(data: dict) -> tuple[str, int, int]:
    task_id, version, generation = data.get("task_id"), data.get("version"), data.get("generation")
    if not (_identifier(task_id) and _integer(version, 1) and _integer(generation, 1)):
        raise NodeProtocolError("invalid_request")
    return task_id, version, generation


def _event_metadata(row: dict, *, include_reason: bool) -> dict:
    metadata = {key: row[key] for key in _EVENT_FIELDS}
    if include_reason:
        metadata["reason"] = row.get("reason")
    return metadata


def _event_page(store: NodeTaskStore, after: int, limit: int) -> dict:
    rows = store.events(after, min(limit + 1, _MAX_EVENT_COUNT))
    events = []
    # Reserve space for the largest possible cursor and either boolean token.
    byte_count = len(_json_bytes({
        "result": {"events": [], "next_after": _MAX_SEQUENCE, "has_more": False},
    }))
    for row in rows[:limit]:
        event = _event_metadata(row, include_reason=True)
        size = len(_json_bytes(event)) + int(bool(events))
        if byte_count + size > _LIMIT:
            if not events:
                raise NodeProtocolError("response_too_large")
            break
        byte_count += size
        events.append(event)
    next_after = events[-1]["seq"] if events else after
    has_more = len(events) < len(rows)
    if len(events) == _MAX_EVENT_COUNT:
        # The store has a fixed ceiling of 500 rows per query.
        has_more = bool(store.events(next_after, 1))
    return {"events": events, "next_after": next_after, "has_more": has_more}


def _event_cursor(rows: object, after: int, limit: int, fields: tuple[str, ...]) -> int:
    if type(rows) is not list or len(rows) > limit:
        raise NodeProtocolError("invalid_response")
    required = set(fields)
    cursor = after
    for row in rows:
        if type(row) is not dict or row.keys() != required or not _integer(row["seq"], cursor + 1):
            raise NodeProtocolError("invalid_response")
        cursor = row["seq"]
    return cursor


def _replica_page(replica: ReplicaStore, after: int, limit: int, prefix_digest: str) -> dict:
    try:
        rows, blocked_at, tail = replica.history_page(after, min(limit, _REPLICA_EVENT_BATCH), prefix_digest)
    except ReplicaConflictError as exc:
        raise NodeProtocolError("replica_history_mismatch") from exc
    except ReplicaIntegrityError as exc:
        raise NodeProtocolError("replica_history_damaged", sequence=exc.sequence) from exc
    page = {"after": after, "prefix_digest": prefix_digest, "end_digest": prefix_digest,
            "tail": tail, "events": [], "blocked_at": blocked_at}
    byte_count = len(_json_bytes({"result": page}))
    for row in rows:
        size = len(_json_bytes(row)) + int(bool(page["events"]))
        if byte_count + size > _LIMIT:
            if not page["events"]:
                raise NodeProtocolError("response_too_large")
            page["blocked_at"] = None
            break
        page["events"].append(row)
        page["end_digest"] = _chain_digest(page["end_digest"], _encode_event(row))
        byte_count += size
    return page


def _replica_chunk(replica: ReplicaStore, sha: str, offset: int) -> dict:
    try:
        found = replica.blob_chunk(sha, offset, REPLICA_CHUNK_BYTES) if replica.is_referenced(sha) else None
    except ReplicaIntegrityError:
        raise
    except ValueError as exc:
        raise NodeProtocolError("invalid_request") from exc
    if found is None:
        raise NodeProtocolError("replica_object_unavailable")
    total, chunk = found
    return {"sha256": sha, "offset": offset, "total": total, "data": b64encode(chunk).decode("ascii")}


def _check_replica_chunk(chunk: object, sha: str, offset: int) -> dict:
    """Check the decoded chunk before the caller assembles it."""
    if type(chunk) is not dict or chunk.keys() != _REPLICA_CHUNK_FIELDS:
        raise NodeProtocolError("invalid_response")
    total, data = chunk["total"], chunk["data"]
    if (
        chunk["sha256"] != sha or not _integer(chunk["offset"], offset, offset)
        or not _integer(total, offset, MAX_BLOB_BYTES)
        or (offset == total and total != 0) or type(data) is not bytes
        or len(data) != min(REPLICA_CHUNK_BYTES, total - offset)
    ):
        raise NodeProtocolError("invalid_response")
    return chunk


def _report_delegation_id(task_id: object, step: object) -> str:
    if (
        not isinstance(task_id, str) or _REPORT_ID.fullmatch(task_id) is None
        or type(step) is not dict or step.get("task_id") != task_id
        or not _integer(step.get("version"), 1) or not _integer(step.get("attempt"), 1)
    ):
        raise NodeProtocolError("invalid_request")
    if step.get("kind") == "extract":
        source = step.get("source_id")
        first, last = step.get("first_line"), step.get("last_line")
        if (
            step.keys() != _REPORT_STEP_FIELDS | {"source_id", "first_line", "last_line"}
            or not isinstance(source, str) or _REPORT_SOURCE_ID.fullmatch(source) is None
            or not _integer(first, 1, 999999) or not _integer(last, first, 999999)
            or step.get("id") != f"{source}-{first}"
        ):
            raise NodeProtocolError("invalid_request")
    elif step.keys() != _REPORT_STEP_FIELDS or (step.get("kind"), step.get("id")) != ("synthesize", "summary"):
        raise NodeProtocolError("invalid_request")
    return f"report:{task_id}:{step['id']}:{step['attempt']}"


class _Coordinator:
    def __init__(
        self, store: NodeTaskStore, agent_id: str, node_tokens: dict[str, str], lease_seconds: float,
        replica: ReplicaStore | None = None,
        replica_claim_guard: Callable[[dict], AbstractContextManager[bool]] | None = None,
        authorize: Callable[[str, str], AbstractContextManager[bool]] | None = None,
        write_guard: Callable[[], AbstractContextManager[None]] | None = None,
    ) -> None:
        tokens = dict(node_tokens)
        if (
            not _identifier(agent_id) or (not tokens if authorize is None else tokens or not callable(authorize))
            or any(not _identifier(node_id) or not _token(token) for node_id, token in tokens.items())
            or len(set(tokens.values())) != len(tokens)
            or type(lease_seconds) not in (int, float) or not MIN_LEASE_SECONDS <= lease_seconds <= MAX_LEASE_SECONDS
        ):
            raise ValueError("invalid P2 coordinator configuration")
        self.store = store
        self.agent_id = agent_id
        self.node_tokens = tokens
        self.lease_seconds = lease_seconds
        self.replica = replica
        self.replica_claim_guard = replica_claim_guard
        self.authorize = authorize
        self.write_guard = write_guard

    def execute(self, operation: str, request: dict, token: str) -> Any:
        fields = _BODY_FIELDS.get(operation)
        if fields is None:
            raise NodeProtocolError("unknown_operation")
        if request.keys() != _IDENTITY_FIELDS | fields:
            raise NodeProtocolError("invalid_request")
        node_id, instance_id = request["node_id"], request["instance_id"]
        if not _identifier(node_id) or not _identifier(instance_id):
            raise NodeProtocolError("invalid_request")
        if request["agent_id"] != self.agent_id or not _token(token):
            raise NodeProtocolError("not_paired")
        if self.authorize is None:
            expected_token = self.node_tokens.get(node_id)
            guard = nullcontext(expected_token is not None and compare_digest(expected_token, token))
        else:
            guard = self.authorize(node_id, token)
        admission = self.write_guard() if self.write_guard is not None and operation in _MUTATIONS else nullcontext()
        # Admission comes before the pairing read guard. Pairing changes take
        # the same lock order, and a stale lease cannot bypass epoch checking.
        with admission, guard as permitted:
            if not permitted:
                raise NodeProtocolError("not_paired")
            return self._execute_paired(operation, request, node_id, instance_id)

    def _execute_paired(self, operation: str, request: dict, node_id: str, instance_id: str) -> Any:
        if not _integer(request["protocol_version"], _VERSION, _VERSION) or request["capability"] != _CAPABILITY:
            raise NodeProtocolError("protocol_mismatch")
        if operation == "handshake":
            return _identity(self.agent_id, node_id, instance_id)
        if operation == "claim":
            if self.replica is not None:
                raise NodeProtocolError("checkpoint_required")
            lease = self.store.claim(node_id, instance_id, self.lease_seconds)
            return {**lease, "lease_seconds": self.lease_seconds} if lease is not None else None
        if operation == "replica-claim":
            return self._claim_replica(node_id, instance_id, request["checkpoint_seq"])
        if operation in {"events", "events_page"}:
            after, limit = request["after"], request["limit"]
            if not _integer(after, 0) or not _integer(limit, 1, _MAX_EVENT_COUNT):
                raise NodeProtocolError("invalid_request")
            if operation == "events_page":
                return _event_page(self.store, after, limit)
            # Retain the original list response for older, small-page callers.
            return [_event_metadata(row, include_reason=False) for row in self.store.events(after, limit)]
        if operation in {"replica-events", "replica-page", "replica-object"}:
            if self.replica is None:
                raise NodeProtocolError("unknown_operation")
            if operation == "replica-events":
                raise NodeProtocolError("replica_history_unsupported")
            if operation == "replica-page":
                after, limit, prefix_digest = request["after"], request["limit"], request["prefix_digest"]
                if not _integer(after, 0) or not _integer(limit, 1, MAX_EVENT_PAGE) or not _digest(prefix_digest):
                    raise NodeProtocolError("invalid_request")
                return _replica_page(self.replica, after, limit, prefix_digest)
            sha, offset = request["sha256"], request["offset"]
            if not _digest(sha) or not _integer(offset, 0, MAX_BLOB_BYTES - 1):
                raise NodeProtocolError("invalid_request")
            return _replica_chunk(self.replica, sha, offset)
        task_id, version, generation = _lease(request)
        lease = (task_id, version, node_id, instance_id, generation)
        if operation == "lease-status":
            work = self.store.get(task_id)
            return work is not None and work["lease_active"] and (
                work["version"], work["node_id"], work["instance_id"], work["generation"]
            ) == (version, node_id, instance_id, generation)
        if operation == "renew":
            return self._lease_action(lease, lambda: self.store.renew(*lease, self.lease_seconds))
        if operation == "fail":
            reason, retryable = request["reason"], request["retryable"]
            if not isinstance(reason, str) or _FAILURE_REASON.fullmatch(reason) is None or type(retryable) is not bool:
                raise NodeProtocolError("invalid_request")
            return self._lease_action(lease, lambda: self.store.fail(*lease, reason, retryable=retryable),
                                      receipt_states=("ready", "failed"))
        result = request["result"]
        if type(result) is not dict:
            raise NodeProtocolError("invalid_result")
        try:
            return self._lease_action(lease, lambda: self.store.submit(*lease, result), receipt_states=("succeeded",))
        except NodeObjectTooLarge as exc:
            raise NodeProtocolError("result_too_large") from exc
        except InvalidNodeResult as exc:
            raise NodeProtocolError("invalid_result") from exc

    def _checkpoint(self, seq: int) -> tuple[dict, str, dict]:
        if self.replica is None:
            raise NodeProtocolError("unknown_operation")
        if not _integer(seq, 1):
            raise NodeProtocolError("invalid_request")
        checkpoint = self.replica.event(seq)
        if checkpoint is None or checkpoint["kind"] != "checkpoint":
            raise NodeProtocolError("invalid_request")
        checkpoint_data = checkpoint["payload"]
        if not _integer(checkpoint_data.get("format"), 1, 1):
            raise NodeProtocolError("invalid_request")
        step = checkpoint_data.get("step")
        task_id = _report_delegation_id(checkpoint["task_id"], step)
        expected = {"operation": "replicated_report", "checkpoint_seq": seq, "step": step}
        return checkpoint, task_id, expected

    def _claim_replica(self, node_id: str, instance_id: str, seq: int) -> dict | None:
        checkpoint, task_id, expected = self._checkpoint(seq)
        work = self.store.get(task_id)
        if work is None:
            return None
        if work["version"] != expected["step"]["version"] or work["payload"] != expected:
            raise NodeProtocolError("invalid_request")
        with self._guard(checkpoint) as active:
            lease = self.store.claim(node_id, instance_id, self.lease_seconds, task_id=task_id) if active else None
        return {**lease, "lease_seconds": self.lease_seconds} if lease is not None else None

    def _guard(self, checkpoint: dict) -> AbstractContextManager[bool]:
        return self.replica_claim_guard(checkpoint) if self.replica_claim_guard is not None else nullcontext(True)

    def _lease_action(self, lease: tuple, action: Callable[[], bool], *, receipt_states: tuple[str, ...] = ()) -> bool:
        if self.replica_claim_guard is None:
            return action()
        task_id, *owner = lease
        work = self.store.get(task_id)
        fields = ("version", "node_id", "instance_id", "generation")
        if work is None or [work[field] for field in fields] != owner:
            return False
        if work["state"] in receipt_states:
            # The store matches the exact receipt and lease without writing a new result.
            return action()
        if not work["lease_active"]:
            return False
        payload = work["payload"]
        checkpoint, expected_task, expected = self._checkpoint(payload.get("checkpoint_seq"))
        if expected_task != task_id or work["version"] != expected["step"]["version"] or payload != expected:
            raise NodeProtocolError("replica_history_mismatch")
        with self._guard(checkpoint) as active:
            if active:
                return action()
            # A concurrent submit can have committed before this guard acquired the P1 lock.
            latest = self.store.get(task_id) if receipt_states else None
            return latest is not None and latest["state"] in receipt_states and action()


class _NodeHandler(BaseHTTPRequestHandler):
    server: _NodeServer

    def do_POST(self) -> None:
        self.close_connection = True
        try:
            if not self.path.startswith(_PREFIX):
                raise NodeProtocolError("unknown_operation")
            headers = self.headers.get_all("Authorization", [])
            if len(headers) != 1 or not headers[0].startswith("Bearer ") or not _token(headers[0][7:]):
                raise NodeProtocolError("not_paired")
            length = _length(self.headers)
            data = self.rfile.read(length)
            if len(data) != length:
                raise NodeProtocolError("invalid_request")
            request = _json_object(data)
            result = self.server.coordinator.execute(self.path[len(_PREFIX):], request, headers[0][7:])
            payload = _json_bytes({"result": result})
            if len(payload) > _LIMIT:
                raise NodeProtocolError("response_too_large")
        except NodeProtocolError as exc:
            error = {"error": exc.code}
            if exc.sequence is not None:
                error["sequence"] = exc.sequence
            self._send(_ERROR_STATUS[exc.code], _json_bytes(error))
        except AuthorityError as exc:
            self._send(_ERROR_STATUS[exc.code], _json_bytes({"error": exc.code}))
        except ReplicaIntegrityError:
            self._send(_ERROR_STATUS["replica_integrity"], b'{"error":"replica_integrity"}')
        except (TypeError, ValueError, RecursionError):
            self._send(_ERROR_STATUS["invalid_request"], b'{"error":"invalid_request"}')
        except sqlite3.Error as exc:
            code = int(getattr(exc, "sqlite_errorcode", 0)) & 0xFF
            error = "storage_busy" if code in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED} else "storage_unavailable"
            self._send(_ERROR_STATUS[error], _json_bytes({"error": error}))
        except OSError:
            self._send(_ERROR_STATUS["storage_unavailable"], b'{"error":"storage_unavailable"}')
        else:
            self._send(200, payload)

    def _send(self, status: int, payload: bytes) -> None:
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(payload)
        except OSError:
            pass

    def send_error(self, code, message=None, explain=None) -> None:
        self.close_connection = True
        self._send(code, b'{"error":"invalid_request"}')

    def log_message(self, format, *args) -> None:
        # The HTTP handler must not log headers, request targets or payloads.
        pass


class _NodeServer(ThreadingHTTPServer):
    daemon_threads = False
    allow_reuse_address = not hasattr(socket, "SO_EXCLUSIVEADDRUSE")
    allow_reuse_port = False
    request_queue_size = 8

    def __init__(
        self, coordinator: _Coordinator, host: str, port: int,
        address: IPv4Address | IPv6Address, tls_context: ssl.SSLContext | None,
    ) -> None:
        self.coordinator = coordinator
        self._tls_context = tls_context
        self.address_family = socket.AF_INET6 if address.version == 6 else socket.AF_INET
        super().__init__((host, port), _NodeHandler)

    def server_bind(self) -> None:
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        TCPServer.server_bind(self)
        self.server_name = self.server_address[0]
        self.server_port = self.server_address[1]

    def get_request(self):
        connection, address = super().get_request()
        connection.settimeout(5.0)
        return connection, address

    def finish_request(self, request, client_address) -> None:
        if self._tls_context is None:
            super().finish_request(request, client_address)
            return
        # The request thread performs the handshake so a slow peer cannot stop the listener.
        try:
            encrypted = self._tls_context.wrap_socket(request, server_side=True)
        except OSError:
            return
        with encrypted:
            super().finish_request(encrypted, client_address)


def create_node_server(
    store: NodeTaskStore, *, agent_id: str, node_tokens: dict[str, str], port: int = 0, lease_seconds: float = 10.0,
    replica: ReplicaStore | None = None,
    replica_claim_guard: Callable[[dict], AbstractContextManager[bool]] | None = None,
    host: str = _HOST,
    tls_context: ssl.SSLContext | None = None,
    authorize: Callable[[str, str], AbstractContextManager[bool]] | None = None,
    write_guard: Callable[[], AbstractContextManager[None]] | None = None,
) -> ThreadingHTTPServer:
    """Bind an explicit address. Only a loopback listener can use plaintext."""
    if not _integer(port, 0, 65535):
        raise ValueError("invalid P2 coordinator port")
    address = _address(host, listener=True)
    if tls_context is not None:
        _secure_context(tls_context, client=False)
    elif not address.is_loopback:
        raise ValueError("non-loopback listeners require TLS")
    coordinator = _Coordinator(store, agent_id, node_tokens, lease_seconds, replica, replica_claim_guard, authorize,
                               write_guard)
    return _NodeServer(coordinator, host, port, address, tls_context)


class NodeClient:
    """One explicit request per operation, with transport ambiguity left to the worker."""

    def __init__(
        self, port: int, *, agent_id: str, node_id: str, instance_id: str, token: str, timeout: float = 2.0,
        host: str = _HOST, tls_context: ssl.SSLContext | None = None,
    ) -> None:
        if (
            not _integer(port, 1, 65535) or not _token(token)
            or type(timeout) not in (int, float) or not 0 < timeout < math.inf
        ):
            raise ValueError("invalid P2 client configuration")
        address = _address(host, listener=False)
        if tls_context is not None:
            _secure_context(tls_context, client=True)
        elif address is None or not address.is_loopback:
            raise ValueError("non-loopback connections require TLS")
        self._port = port
        self._host = host
        self._tls_context = tls_context
        self._timeout = timeout
        self._identity = _identity(agent_id, node_id, instance_id)
        self._token = token

    def _request(self, operation: str, **fields) -> Any:
        try:
            request = _json_bytes({**self._identity, **fields})
        except (TypeError, ValueError, RecursionError) as exc:
            raise NodeProtocolError("invalid_request") from exc
        if len(request) > _LIMIT:
            raise NodeProtocolError("request_too_large")
        if self._tls_context is None:
            connection = HTTPConnection(self._host, self._port, timeout=self._timeout)
        else:
            _secure_context(self._tls_context, client=True)
            connection = HTTPSConnection(self._host, self._port, timeout=self._timeout, context=self._tls_context)
        connected = False
        try:
            connection.connect()
            connected = True
            connection.request("POST", _PREFIX + operation, body=request,
                               headers={"Authorization": "Bearer " + self._token,
                                        "Content-Type": "application/json", "Connection": "close"})
            with connection.getresponse() as response:
                length = _length(response.headers)
                raw = response.read(length)
                if len(raw) != length:
                    raise NodeProtocolError("invalid_response")
                envelope = _json_object(raw)
                status = response.status
        except TimeoutError as exc:
            raise NodeProtocolError("transport_timeout" if connected else "connection_unavailable") from exc
        except ssl.SSLCertVerificationError as exc:
            raise NodeProtocolError("tls_verification_failed") from exc
        except OSError as exc:
            if not connected and isinstance(exc, ConnectionRefusedError):
                raise
            raise NodeProtocolError("transport_interrupted" if connected else "connection_unavailable") from exc
        except (HTTPException, ValueError, RecursionError, NodeProtocolError) as exc:
            raise NodeProtocolError("invalid_response") from exc
        finally:
            connection.close()
        if status == 200 and envelope.keys() == {"result"}:
            return envelope["result"]
        error = envelope.get("error")
        if isinstance(error, str) and _ERROR_STATUS.get(error) == status:
            if envelope.keys() == {"error"}:
                raise NodeProtocolError(error)
            sequence = envelope.get("sequence")
            if error == "replica_history_damaged" and envelope.keys() == {"error", "sequence"} and _integer(sequence, 1):
                raise NodeProtocolError(error, sequence=sequence)
        raise NodeProtocolError("invalid_response")

    def handshake(self) -> dict:
        result = self._request("handshake")
        if result != self._identity:
            raise NodeProtocolError("invalid_response")
        return result

    def claim(self, *, checkpoint_seq: int | None = None) -> dict | None:
        if checkpoint_seq is None:
            result = self._request("claim")
        else:
            if not _integer(checkpoint_seq, 1):
                raise NodeProtocolError("invalid_request")
            result = self._request("replica-claim", checkpoint_seq=checkpoint_seq)
        if result is None:
            return None
        if (
            type(result) is not dict or result.get("state") != "leased"
            or result.get("node_id") != self._identity["node_id"]
            or result.get("instance_id") != self._identity["instance_id"]
            or type(result.get("payload")) is not dict
        ):
            raise NodeProtocolError("invalid_response")
        duration = result.get("lease_seconds")
        if "lease_seconds" in result and (
            type(duration) not in (int, float) or not MIN_LEASE_SECONDS <= duration <= MAX_LEASE_SECONDS
        ):
            raise NodeProtocolError("invalid_response")
        try:
            _lease(result)
            if checkpoint_seq is not None:
                payload = result["payload"]
                step = payload.get("step")
                if (
                    payload.keys() != {"operation", "checkpoint_seq", "step"}
                    or payload["operation"] != "replicated_report"
                    or not _integer(payload["checkpoint_seq"], checkpoint_seq, checkpoint_seq)
                    or type(step) is not dict
                    or result["task_id"] != _report_delegation_id(step.get("task_id"), step)
                    or result["version"] != step["version"]
                ):
                    raise NodeProtocolError("invalid_response")
        except NodeProtocolError as exc:
            raise NodeProtocolError("invalid_response") from exc
        return result

    def _accepted(self, operation: str, task: dict, **fields) -> bool:
        task_id, version, generation = _lease(task)
        result = self._request(operation, task_id=task_id, version=version, generation=generation, **fields)
        if type(result) is not bool:
            raise NodeProtocolError("invalid_response")
        return result

    def renew(self, task: dict) -> bool:
        return self._accepted("renew", task)

    def lease_active(self, task: dict) -> bool:
        return self._accepted("lease-status", task)

    def submit(self, task: dict, result: dict) -> bool:
        try:
            serialize_node_object(result)
        except NodeObjectTooLarge as exc:
            raise NodeProtocolError("result_too_large") from exc
        except ValueError as exc:
            raise NodeProtocolError("invalid_result") from exc
        return self._accepted("submit", task, result=result)

    def fail(self, task: dict, reason: str, *, retryable: bool) -> bool:
        return self._accepted("fail", task, reason=reason, retryable=retryable)

    def events_page(self, after: int = 0, limit: int = 100) -> dict:
        if not _integer(after, 0) or not _integer(limit, 1, _MAX_EVENT_COUNT):
            raise NodeProtocolError("invalid_request")
        try:
            page = self._request("events_page", after=after, limit=limit)
        except NodeProtocolError as exc:
            if exc.code != "unknown_operation":
                raise
            # Earlier coordinators return a list with no continuation metadata.
            # A conservative count puts that response below the old wire quota.
            legacy_limit = min(128, limit)
            rows = self._request("events", after=after, limit=legacy_limit)
            cursor = _event_cursor(rows, after, legacy_limit, _EVENT_FIELDS)
            return {"events": rows, "next_after": cursor, "has_more": len(rows) == legacy_limit}
        if type(page) is not dict or page.keys() != {"events", "next_after", "has_more"}:
            raise NodeProtocolError("invalid_response")
        rows, next_after, has_more = page["events"], page["next_after"], page["has_more"]
        cursor = _event_cursor(rows, after, limit, _PAGE_FIELDS)
        if type(has_more) is not bool or not _integer(next_after, after) or next_after != cursor or (has_more and not rows):
            raise NodeProtocolError("invalid_response")
        return page

    def events(self, after: int = 0, limit: int = 100) -> list[dict]:
        if not _integer(after, 0) or not _integer(limit, 1, _MAX_EVENT_COUNT):
            raise NodeProtocolError("invalid_request")
        events = []
        while len(events) < limit:
            page = self.events_page(after, limit - len(events))
            events.extend(page["events"])
            if not page["has_more"]:
                break
            after = page["next_after"]
        return events

    def replica_page(self, after: int, prefix_digest: str, limit: int = 32) -> dict:
        """Get a bounded, contiguous page bound to the verified local history."""
        if not _integer(after, 0) or not _integer(limit, 1, MAX_EVENT_PAGE) or not _digest(prefix_digest):
            raise NodeProtocolError("invalid_request")
        try:
            page = self._request("replica-page", after=after, limit=limit, prefix_digest=prefix_digest)
        except NodeProtocolError as exc:
            if exc.code in {"unknown_operation", "protocol_mismatch"}:
                raise NodeProtocolError("replica_history_unsupported") from exc
            raise
        if type(page) is not dict or page.keys() != _REPLICA_PAGE_FIELDS:
            raise NodeProtocolError("invalid_response")
        rows, tail, blocked = page["events"], page["tail"], page["blocked_at"]
        cursor = _event_cursor(rows, after, limit, _REPLICA_EVENT_FIELDS)
        if (
            not _integer(page["after"], after, after) or page["prefix_digest"] != prefix_digest
            or cursor != after + len(rows) or not _integer(tail, cursor)
            or (blocked is not None and (not _integer(blocked, cursor + 1, cursor + 1) or blocked > tail))
            or (not rows and blocked is None and tail != after)
        ):
            raise NodeProtocolError("invalid_response")
        end_digest = prefix_digest
        try:
            for row in rows:
                end_digest = _chain_digest(end_digest, _encode_event(row))
        except (TypeError, ValueError, RecursionError) as exc:
            raise NodeProtocolError("invalid_response") from exc
        if page["end_digest"] != end_digest:
            raise NodeProtocolError("invalid_response")
        return page

    def replica_events(
        self, after: int = 0, limit: int = 32, *, prefix_digest: str = EMPTY_HISTORY_DIGEST,
    ) -> list[dict]:
        """Get an anchored page as a list for callers that need only its records."""
        page = self.replica_page(after, prefix_digest, limit)
        if page["blocked_at"] is not None:
            raise NodeProtocolError("replica_history_damaged", sequence=page["blocked_at"])
        return page["events"]

    def replica_chunk(self, sha: str, offset: int = 0) -> dict:
        """Return an authorized chunk of a published object by digest."""
        if not _digest(sha) or not _integer(offset, 0, MAX_BLOB_BYTES - 1):
            raise NodeProtocolError("invalid_request")
        chunk = self._request("replica-object", sha256=sha, offset=offset)
        if type(chunk) is not dict or chunk.keys() != _REPLICA_CHUNK_FIELDS:
            raise NodeProtocolError("invalid_response")
        encoded = chunk["data"]
        if type(encoded) is not str or len(encoded) > ((REPLICA_CHUNK_BYTES + 2) // 3) * 4:
            raise NodeProtocolError("invalid_response")
        try:
            data = b64decode(encoded, validate=True)
        except (Base64Error, ValueError) as exc:
            raise NodeProtocolError("invalid_response") from exc
        return _check_replica_chunk({**chunk, "data": data}, sha, offset)
