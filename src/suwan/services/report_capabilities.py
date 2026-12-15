"""The three capabilities exposed by the local report workflow."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re
from types import MappingProxyType

from suwan.adapters.http_chat import HTTPChatError, _endpoint


@dataclass(frozen=True, slots=True)
class ReportCapability:
    inputs: tuple[str, ...]
    output: str
    scope: str
    cost: str
    side_effect: str
    retry: str


REPORT_CAPABILITIES = MappingProxyType({
    "read_source": ReportCapability(
        ("selected_path", "source_id", "sha256"), "bounded UTF-8 text", "selected local file",
        "local I/O", "none", "verify the registered path and digest again",
    ),
    "generate": ReportCapability(
        ("approved_destination", "source excerpts", "max_output_tokens"), "validated findings or summary",
        "one approved provider, model and endpoint", "shared model call budget", "external request",
        "reconcile the original receipt before retrying",
    ),
    "publish": ReportCapability(
        ("task_id", "validated summary"), "registered Markdown artifact", "one task-owned local filename",
        "local I/O", "create output without replacing another file", "reuse only identical content",
    ),
})

_FILE_TYPES = frozenset({".txt", ".md", ".markdown"})
_DESTINATION_FIELDS = {"provider", "model", "endpoint"}


def selected_text_path(requested: str | Path) -> Path:
    """Resolve the explicitly selected input before it becomes a stored grant."""
    path = Path(requested).expanduser()
    if path.suffix.lower() not in _FILE_TYPES or path.is_symlink() or path.is_junction():
        raise ValueError("请选择 TXT 或 Markdown 普通文件")
    path = path.resolve(strict=True)
    if path.suffix.lower() not in _FILE_TYPES:
        raise ValueError("资料目标必须为 TXT 或 Markdown 文件")
    return path


def bound_text_path(source: dict) -> Path:
    """Accept only the registered local path and its recorded content identity."""
    path = Path(source["path"])
    digest = source.get("sha256")
    if (source.get("scope") != "local" or not isinstance(digest, str)
            or not re.fullmatch(r"[0-9a-f]{64}", digest)
            or not path.is_absolute() or selected_text_path(path) != path):
        raise ValueError("资料路径或授权记录不匹配")
    return path


def model_destination_allowed(approved: object, current: dict) -> bool:
    """Use the same safe endpoint policy for SDK and standard-library transports."""
    if (not isinstance(approved, dict) or approved != current or set(current) != _DESTINATION_FIELDS
            or any(not isinstance(value, str) or not value.strip() for value in current.values())):
        return False
    try:
        _endpoint(current["endpoint"])
    except HTTPChatError:
        return False
    return True


def report_output_path(directory: Path, task_id: str) -> Path:
    if not re.fullmatch(r"[0-9a-f]{32}", task_id) or directory.resolve() != directory:
        raise ValueError("报告输出目录或任务编号无效")
    return directory / f"report-{task_id}.md"
