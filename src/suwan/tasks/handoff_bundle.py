"""Authenticate and stage a bounded offline P5 report handoff."""

from dataclasses import dataclass, field
from hashlib import sha256
import hmac
import json
import os
from pathlib import Path
import re
from secrets import token_hex
import stat
from struct import Struct
from tempfile import TemporaryDirectory
from zipfile import BadZipFile, ZIP_STORED, ZipFile, ZipInfo

from suwan.adapters.artifacts import _publish_no_replace


TICKET_NAME = "handoff-ticket.json"
TARGET_STATE_NAME = "handoff-target-state.json"
MANIFEST_NAME = "manifest.json"
DATABASES = frozenset({"report_tasks.sqlite3", "node_tasks.sqlite3", "replica.sqlite3"})
SOURCES = frozenset({"sources/S01-初版公告.md", "sources/S02-报名统计.txt", "sources/S03-最终变更.md"})
_REQUIRED = DATABASES | SOURCES
_REPORT = re.compile(r"reports/report-[0-9a-f]{32}\.md")
_DIGEST = re.compile(r"[0-9a-f]{64}")
_VERSION = 1
_MEMBERS = ("a", "b")
_MAX_EPOCH = 2**63 - 2
_MANIFEST_LIMIT = 8192
_CHUNK = 64 * 1024
_DB_LIMIT = 16 * 1024 * 1024
_ASSET_LIMIT = 4 * 1024 * 1024
_BUNDLE_LIMIT = 64 * 1024 * 1024 + 64 * 1024
_END_OF_ZIP = Struct("<4s4H2IH")
_MAC_DOMAIN = b"suwan-p5-handoff-v1\0"
_TARGET_TICKET_DOMAIN = b"suwan-p5-target-ticket-v1\0"


class HandoffBundleError(ValueError):
    """A handoff ticket or bundle is unsafe or invalid."""


@dataclass(frozen=True, slots=True)
class Ticket:
    owner: str
    _secret: str = field(repr=False)

    def __post_init__(self) -> None:
        if self.owner not in _MEMBERS or not isinstance(self._secret, str) or not _DIGEST.fullmatch(self._secret):
            raise HandoffBundleError("invalid handoff ticket")

    @property
    def identifier(self) -> str:
        return sha256(self._serialized()).hexdigest()

    def _serialized(self) -> bytes:
        return _canonical({"version": _VERSION, "owner": self.owner, "secret": self._secret})

    def _manifest_mac(self, manifest: dict) -> str:
        return hmac.digest(bytes.fromhex(self._secret), _MAC_DOMAIN + _canonical(manifest), "sha256").hex()


def _canonical(value: dict) -> bytes:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")


def _object(pairs: list[tuple[str, object]]) -> dict:
    value = dict(pairs)
    if len(value) != len(pairs):
        raise HandoffBundleError("duplicate handoff field")
    return value


def _decode(raw: bytes) -> dict:
    try:
        parsed = json.loads(raw.decode("utf-8"), object_pairs_hook=_object)
    except (UnicodeError, ValueError, RecursionError) as exc:
        raise HandoffBundleError("invalid handoff JSON") from exc
    if not isinstance(parsed, dict):
        raise HandoffBundleError("invalid handoff object")
    return parsed


def _directory(path: Path) -> Path:
    path = Path(os.path.abspath(path))
    if path.resolve() != path or (path.exists() and not path.is_dir()):
        raise HandoffBundleError("invalid handoff directory")
    return path


def _file_info(path: Path) -> os.stat_result:
    path = Path(os.path.abspath(path))
    info = path.stat(follow_symlinks=False)
    if path.resolve() != path or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise HandoffBundleError("invalid handoff file")
    return info


def _private_file(path: Path):
    _directory(path.parent)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
    try:
        return os.fdopen(fd, "wb")
    except BaseException:
        os.close(fd)
        raise


def _sync(stream) -> None:
    stream.flush()
    os.fsync(stream.fileno())


def create_ticket(path: Path, owner: str) -> Ticket:
    ticket = Ticket(owner, token_hex(32))
    with _private_file(path) as stream:
        stream.write(ticket._serialized())
        _sync(stream)
    return ticket


def _read_secret_record(path: Path) -> dict:
    info = _file_info(path)
    with path.open("rb") as stream:
        if not os.path.samestat(info, os.fstat(stream.fileno())):
            raise HandoffBundleError("handoff credential changed")
        raw = stream.read(513)
    if len(raw) > 512:
        raise HandoffBundleError("handoff credential is too large")
    return _decode(raw)


def read_ticket(path: Path) -> Ticket:
    value = _read_secret_record(path)
    if set(value) != {"version", "owner", "secret"} or type(value["version"]) is not int or value["version"] != _VERSION:
        raise HandoffBundleError("unsupported handoff ticket")
    return Ticket(value["owner"], value["secret"])


def destination_ticket(state_path: Path) -> Ticket:
    """Derive the signing ticket from destination state that stays on this host."""
    value = _read_secret_record(state_path)
    if (set(value) != {"version", "owner", "seed"} or type(value["version"]) is not int
            or value["version"] != _VERSION or value["owner"] not in _MEMBERS
            or not isinstance(value["seed"], str) or not _DIGEST.fullmatch(value["seed"])):
        raise HandoffBundleError("unsupported handoff destination state")
    owner = value["owner"]
    secret = hmac.digest(bytes.fromhex(value["seed"]), _TARGET_TICKET_DOMAIN + owner.encode("ascii"), "sha256")
    return Ticket(owner, secret.hex())


def _publish_secret(path: Path, contents: bytes) -> None:
    parent = _directory(path.parent)
    with TemporaryDirectory(prefix=".p5-prepare-", dir=parent) as temporary:
        stage = Path(temporary) / "credential"
        with _private_file(stage) as stream:
            stream.write(contents)
            _sync(stream)
        _publish_no_replace(stage, path)


def prepare_target(state_path: Path, ticket_path: Path, owner: str) -> Ticket:
    """Persist destination state before publishing a transport ticket that can be retried."""
    if owner not in _MEMBERS or Path(os.path.abspath(state_path)) == Path(os.path.abspath(ticket_path)):
        raise HandoffBundleError("invalid handoff destination preparation")

    try:
        ticket = destination_ticket(state_path)
    except FileNotFoundError:
        if ticket_path.exists() or ticket_path.is_symlink():
            raise FileExistsError("a handoff ticket already exists without destination state")
        contents = _canonical({"version": _VERSION, "owner": owner, "seed": token_hex(32)})
        try:
            _publish_secret(state_path, contents)
        except FileExistsError:
            # A concurrent preparation may have published the destination seed.
            pass
        ticket = destination_ticket(state_path)

    if ticket.owner != owner:
        raise HandoffBundleError("handoff destination state belongs to a different owner")
    try:
        _publish_secret(ticket_path, ticket._serialized())
    except FileExistsError:
        if read_ticket(ticket_path) != ticket:
            raise FileExistsError("the existing handoff ticket does not match destination state") from None
    return ticket


def _verify_names(names: set[str]) -> None:
    optional = names - _REQUIRED
    if not _REQUIRED <= names or len(optional) > 1 or any(not _REPORT.fullmatch(name) for name in optional):
        raise HandoffBundleError("unexpected handoff workspace files")


def _workspace_files(workspace: Path) -> list[str]:
    names = set()
    for entry in workspace.iterdir():
        if entry.name in {"sources", "reports"}:
            for child in _directory(entry).iterdir():
                names.add(f"{entry.name}/{child.name}")
        else:
            names.add(entry.name)
    _verify_names(names)
    return sorted(names)


def _limit(name: str) -> int:
    return _DB_LIMIT if name in DATABASES else _ASSET_LIMIT


def _copy_bytes(reader, writer, limit: int) -> tuple[int, str]:
    length = 0
    digest = sha256()
    while block := reader.read(min(_CHUNK, limit - length + 1)):
        length += len(block)
        if length > limit:
            raise HandoffBundleError("handoff member exceeds its size limit")
        digest.update(block)
        writer.write(block)
    return length, digest.hexdigest()


def _check_source(source_owner: str, source_epoch: int) -> None:
    if source_owner not in _MEMBERS or type(source_epoch) is not int or not 1 <= source_epoch <= _MAX_EPOCH:
        raise HandoffBundleError("invalid source authority")


def write_bundle(staging_workspace: Path, output_file: Path, ticket: Ticket, source_owner: str, source_epoch: int) -> None:
    """Write and sync a new private stage. The caller publishes only after sealing authority."""
    _check_source(source_owner, source_epoch)
    workspace = _directory(staging_workspace)
    names = _workspace_files(workspace)
    files = []
    with _private_file(output_file) as stream:
        with ZipFile(stream, "w", compression=ZIP_STORED, allowZip64=False) as archive:
            for name in names:
                source = workspace / name
                info = _file_info(source)
                if info.st_size > _limit(name):
                    raise HandoffBundleError("handoff member exceeds its size limit")
                member = ZipInfo(name)
                member.external_attr = (stat.S_IFREG | 0o600) << 16
                with source.open("rb") as reader, archive.open(member, "w") as writer:
                    if not os.path.samestat(info, os.fstat(reader.fileno())):
                        raise HandoffBundleError("handoff stage changed")
                    length, digest = _copy_bytes(reader, writer, _limit(name))
                files.append({"name": name, "size": length, "sha256": digest})
            manifest = {
                "version": _VERSION,
                "source_owner": source_owner,
                "source_epoch": source_epoch,
                "target_owner": ticket.owner,
                "ticket_id": ticket.identifier,
                "files": files,
            }
            envelope = {"manifest": manifest, "hmac_sha256": ticket._manifest_mac(manifest)}
            archive.writestr(ZipInfo(MANIFEST_NAME), _canonical(envelope))
        _sync(stream)


def _preflight_zip(stream, size: int) -> int:
    # The writer produces a small ordinary ZIP without offsets, split disks,
    # comments or ZIP64. Bound the directory before ZipFile allocates entries.
    if not _END_OF_ZIP.size <= size <= _BUNDLE_LIMIT:
        raise HandoffBundleError("invalid handoff archive size")
    stream.seek(-_END_OF_ZIP.size, os.SEEK_END)
    header = stream.read(_END_OF_ZIP.size)
    if len(header) != _END_OF_ZIP.size:
        raise HandoffBundleError("archive changed during verification")
    signature, disk, catalog_disk, disk_count, count, directory_size, directory_offset, comment = _END_OF_ZIP.unpack(header)
    if (signature != b"PK\x05\x06" or disk or catalog_disk or comment or disk_count != count
            or not len(_REQUIRED) + 1 <= count <= len(_REQUIRED) + 2
            or not 0 < directory_size <= 4096
            or directory_offset + directory_size != size - _END_OF_ZIP.size):
        raise HandoffBundleError("invalid handoff archive directory")
    return count


def _verified_manifest(archive: ZipFile, ticket: Ticket, expected_count: int) -> tuple[dict, list[dict]]:
    entries = {item.filename: item for item in archive.infolist()}
    if len(entries) != len(archive.infolist()) or len(entries) != expected_count or MANIFEST_NAME not in entries:
        raise HandoffBundleError("invalid handoff archive entries")
    _verify_names(set(entries) - {MANIFEST_NAME})
    for name, item in entries.items():
        limit = _MANIFEST_LIMIT if name == MANIFEST_NAME else _limit(name)
        if (item.orig_filename != name or item.compress_type != ZIP_STORED or item.flag_bits & ~0x800
                or item.compress_size != item.file_size or item.file_size > limit or item.extra
                or stat.S_IFMT(item.external_attr >> 16) not in {0, stat.S_IFREG}):
            raise HandoffBundleError("unsupported handoff archive member")
    envelope = _decode(archive.read(MANIFEST_NAME))
    if set(envelope) != {"manifest", "hmac_sha256"}:
        raise HandoffBundleError("invalid handoff manifest")
    manifest, signature = envelope["manifest"], envelope["hmac_sha256"]
    required = {"version", "source_owner", "source_epoch", "target_owner", "ticket_id", "files"}
    if (not isinstance(manifest, dict) or set(manifest) != required or type(manifest["version"]) is not int
            or manifest["version"] != _VERSION or not isinstance(signature, str)
            or not _DIGEST.fullmatch(signature) or manifest["target_owner"] != ticket.owner
            or manifest["ticket_id"] != ticket.identifier):
        raise HandoffBundleError("handoff manifest does not match this destination")
    _check_source(manifest["source_owner"], manifest["source_epoch"])
    files = manifest["files"]
    if not isinstance(files, list) or len(files) != len(entries) - 1:
        raise HandoffBundleError("invalid handoff member list")
    names = set()
    for record in files:
        if not isinstance(record, dict) or set(record) != {"name", "size", "sha256"}:
            raise HandoffBundleError("invalid handoff file record")
        name, size, digest = record["name"], record["size"], record["sha256"]
        if (not isinstance(name, str) or name == MANIFEST_NAME or name not in entries or name in names
                or type(size) is not int or size != entries[name].file_size
                or not isinstance(digest, str) or not _DIGEST.fullmatch(digest)):
            raise HandoffBundleError("invalid handoff file metadata")
        names.add(name)
    if not hmac.compare_digest(signature, ticket._manifest_mac(manifest)):
        raise HandoffBundleError("handoff manifest signature does not match")
    return manifest, files


def read_bundle(path: Path, staging_workspace: Path, ticket: Ticket) -> dict:
    """Authenticate the manifest and copy verified members to an unpublished, empty stage."""
    workspace = _directory(staging_workspace)
    if workspace.exists() and any(workspace.iterdir()):
        raise HandoffBundleError("handoff import requires an empty stage")
    info = _file_info(path)
    try:
        with path.open("rb") as stream:
            if not os.path.samestat(info, os.fstat(stream.fileno())):
                raise HandoffBundleError("handoff archive changed")
            count = _preflight_zip(stream, info.st_size)
            with ZipFile(stream, "r") as archive:
                manifest, files = _verified_manifest(archive, ticket, count)
                workspace.mkdir(parents=True, exist_ok=True)
                for record in files:
                    name = record["name"]
                    target = workspace / name
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with archive.open(name, "r") as reader, _private_file(target) as writer:
                        length, digest = _copy_bytes(reader, writer, record["size"])
                        if length != record["size"] or digest != record["sha256"]:
                            raise HandoffBundleError("handoff member digest does not match")
                        _sync(writer)
    except (BadZipFile, NotImplementedError, EOFError) as exc:
        raise HandoffBundleError("invalid handoff archive") from exc
    return manifest
