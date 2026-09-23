"""Local planning, verified transfer, and concurrent download execution."""

from __future__ import annotations

import gzip
import hashlib
import http.client
import json
import logging
import math
import random
import re
import shutil
import socket
import subprocess
import tarfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from collections import Counter
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass
from enum import Enum, auto
from pathlib import Path, PurePosixPath

from core import (
    USER_AGENT,
    DownloadResult,
    DownloadRunSummary,
    DownloadTask,
    LocalFile,
    Options,
    PlanSummary,
    RemoteFile,
    compare_versions,
    human_bytes,
    logical_base_name,
    parse_version,
)
from lasp_limiter import LASP_HOST, LASP_MAX_CONCURRENT_REQUESTS, LaspRequestLimiter
from lasp_progress import LaspProgressRenderer, LaspProgressTracker


CHUNK_SIZE = 1024 * 1024
CONTENT_RANGE_RE = re.compile(r"bytes\s+(\d+)-(\d+)/(\d+)", re.IGNORECASE)
CURL_HTTP_CODE_RE = re.compile(r"CURL_HTTP_CODE:(\d{3})")
HTTP_STATUS_LINE_RE = re.compile(r"^HTTP/\S+\s+(\d{3})(?:\s|$)", re.IGNORECASE)
RETRIABLE_HTTP_CODES = {408, 425, 429}
ERROR_CONTENT_TYPES = ("text/html", "application/json", "application/xml", "text/xml")
CDF_MAGICS = {bytes.fromhex("cdf30001"), bytes.fromhex("cdf26002"), bytes.fromhex("0000ffff")}
CURL_LOCAL_ERROR_CODES = {23, 26, 27, 37}
CURL_PERMANENT_ERROR_CODES = {1, 2, 3, 4, 43, 47, 48, 58, 59, 60, 77, 90, 91, 98, 100}
CURL_RESUME_ERROR_CODES = {33, 36}
LASP_BATCH_ENDPOINT = "https://lasp.colorado.edu/mms/sdc/public/files/api/v1/download/science"
ZIP_CONTENT_TYPES = ("application/zip", "application/x-zip-compressed")
NMDB_DATA_LINE_RE = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2};", re.MULTILINE)


class DownloadError(RuntimeError):
    """Base class for transfer failures."""


class NmdbNoDataError(DownloadError):
    """NMDB 已明确返回该时段没有数据。"""


class TransientDownloadError(DownloadError):
    """A remote transfer can be attempted again."""


class RestartDownloadError(TransientDownloadError):
    """The partial file is stale and the next attempt must start at zero."""


class PermanentDownloadError(DownloadError):
    """Retrying the same request cannot fix the failure."""


class LocalFileError(DownloadError):
    """A local filesystem problem should stop the run."""


class DownloadSourceUnavailable(DownloadError):
    """A transient transfer failure requires the current tree target to change source."""

    def __init__(self, source: str, target: str, message: object) -> None:
        self.source = source
        self.target = target
        self.detail = str(message)
        super().__init__(f"{source} 在 {target} 下载失败: {message}")


class BatchValidationError(TransientDownloadError):
    """A complete batch response was not safe to commit and may be retried."""


class NmdbRequestLimiter:
    """约束共享 NMDB 请求的最小启动间隔。"""

    def __init__(self, min_interval_seconds: float) -> None:
        self.min_interval_seconds = min_interval_seconds
        self._lock = threading.Lock()
        self._next_start = 0.0

    def wait_for_turn(self, cancel_event: threading.Event | None = None) -> None:
        with self._lock:
            delay = max(0.0, self._next_start - time.monotonic())
            if delay:
                if cancel_event is not None:
                    if cancel_event.wait(delay):
                        raise KeyboardInterrupt
                else:
                    time.sleep(delay)
            self._next_start = time.monotonic() + self.min_interval_seconds


class NmdbResponseStatus(Enum):
    """NMDB CGI 响应的内容状态。"""

    DATA = auto()
    EMPTY = auto()
    NO_DATA = auto()
    INVALID = auto()


@dataclass(frozen=True)
class LaspBatchPlan:
    batches: tuple[tuple[DownloadTask, ...], ...]
    individual: tuple[DownloadTask, ...]

    @property
    def batch_file_count(self) -> int:
        return sum(len(batch) for batch in self.batches)


@dataclass(frozen=True)
class LaspBatchOutcome:
    results: tuple[DownloadResult, ...]
    zip_bytes: int
    network_duration_seconds: float


def plan_lasp_batches(tasks: list[DownloadTask], options: Options) -> LaspBatchPlan:
    """Group eligible post-build_tasks MMS LASP downloads without guessing sizes."""

    if not options.lasp_batch_enabled:
        return LaspBatchPlan((), tuple(tasks))

    max_bytes = options.lasp_batch_max_mib * 1024 * 1024
    target_bytes = options.lasp_batch_target_mib * 1024 * 1024
    candidates = [
        task
        for task in tasks
        if task.action == "download"
        and task.source == "official"
        and task.mission.lower() == "mms"
        and task.file_name.lower().endswith(".cdf")
        and task.size is not None
        and task.size <= max_bytes
    ]
    duplicate_names = {
        name for name, count in Counter(task.file_name for task in candidates).items() if count > 1
    }
    eligible_ids = {id(task) for task in candidates if task.file_name not in duplicate_names}
    groups: list[tuple[DownloadTask, ...]] = []
    current: list[DownloadTask] = []
    current_bytes = 0

    def emit() -> None:
        nonlocal current, current_bytes
        if current:
            groups.append(tuple(current))
        current = []
        current_bytes = 0

    for task in tasks:
        if id(task) not in eligible_ids:
            continue
        assert task.size is not None
        if current and (
            current_bytes >= target_bytes
            or len(current) >= options.lasp_batch_max_files
            or current_bytes + task.size > max_bytes
        ):
            emit()
        current.append(task)
        current_bytes += task.size
        if len(current) >= options.lasp_batch_max_files:
            emit()
    emit()

    batches = tuple(group for group in groups if len(group) >= 2)
    batched_ids = {id(task) for group in batches for task in group}
    individual = tuple(task for task in tasks if id(task) not in batched_ids)
    return LaspBatchPlan(batches, individual)


def now_text() -> str:
    from datetime import datetime

    return datetime.now().strftime("%H:%M:%S")


def ensure_within_root(root: Path, path: Path) -> Path:
    try:
        root_resolved = root.resolve(strict=False)
        path_resolved = path.resolve(strict=False)
        path_resolved.relative_to(root_resolved)
    except (OSError, ValueError) as exc:
        raise LocalFileError(f"下载路径越出 download_dir: {path}") from exc
    if path_resolved == root_resolved:
        raise LocalFileError(f"下载文件不能直接覆盖 download_dir: {path}")
    return path_resolved


def _cdf_prefix_ok(prefix: bytes) -> bool:
    return len(prefix) >= 8 and prefix[:4] in CDF_MAGICS


def _cef_prefix_ok(prefix: bytes) -> bool:
    if not prefix:
        return False
    stripped = prefix.lstrip().lower()
    if stripped.startswith((b"<html", b"<!doctype", b"{", b"[", b"<?xml")):
        return False
    upper = prefix.upper()
    return b"CEF" in upper or b"FILE_FORMAT_VERSION" in upper


def _drain(handle) -> None:
    while handle.read(CHUNK_SIZE):
        pass


def validate_data_file(path: Path, *, deep: bool = False) -> bool:
    """Perform suffix-aware structural checks without scientific parsing."""

    try:
        if not path.is_file() or path.stat().st_size <= 0:
            return False
        lower = path.name.lower()
        if lower.endswith((".part", ".tmp")):
            lower = lower.rsplit(".", 1)[0]
        if lower.endswith(".cdf"):
            with path.open("rb") as handle:
                return _cdf_prefix_ok(handle.read(8))
        if lower.endswith(".cef"):
            with path.open("rb") as handle:
                return _cef_prefix_ok(handle.read(64 * 1024))
        if lower.endswith(".cdf.gz"):
            with gzip.open(path, "rb") as handle:
                prefix = handle.read(8)
                if deep:
                    _drain(handle)
                return _cdf_prefix_ok(prefix)
        if lower.endswith(".cef.gz"):
            with gzip.open(path, "rb") as handle:
                prefix = handle.read(64 * 1024)
                if deep:
                    _drain(handle)
                return _cef_prefix_ok(prefix)
        if lower.endswith(".tgz"):
            with tarfile.open(path, "r:gz") as archive:
                if deep:
                    members = archive.getmembers()
                else:
                    members = [archive.next()]
            return bool(members and members[0] is not None)
        if lower.endswith(".zip"):
            with zipfile.ZipFile(path) as archive:
                if deep:
                    return archive.testzip() is None and bool(archive.infolist())
                return bool(archive.infolist())
        if lower.endswith(".gz"):
            with gzip.open(path, "rb") as handle:
                if not handle.read(1):
                    return False
                if deep:
                    _drain(handle)
            return True
        return True
    except (OSError, EOFError, gzip.BadGzipFile, tarfile.TarError, zipfile.BadZipFile):
        return False


def inspect_nmdb_response(path: Path) -> NmdbResponseStatus:
    """识别 NMDB 数据、空结果、明确无数据和异常响应。"""

    try:
        text = path.read_text(encoding="utf-8-sig", errors="replace")
    except OSError as exc:
        raise LocalFileError(f"无法读取 NMDB 临时文件 {path}: {exc}") from exc
    if "no data available" in text.casefold():
        return NmdbResponseStatus.NO_DATA
    stripped = text.lstrip()
    if stripped.startswith("<") or "QUERY RESULTS SUMMARY" not in text:
        return NmdbResponseStatus.INVALID
    if NMDB_DATA_LINE_RE.search(text) is not None:
        return NmdbResponseStatus.DATA
    return NmdbResponseStatus.EMPTY


def local_file_from_path(download_dir: Path, path: Path) -> LocalFile | None:
    if path.name.endswith((".part", ".tmp", ".part.meta")):
        return None
    try:
        rel_path = path.relative_to(download_dir)
        ensure_within_root(download_dir, path)
        size = path.stat().st_size
    except (OSError, ValueError, LocalFileError):
        return None
    version_text, version = parse_version(path.name)
    return LocalFile(path, rel_path, path.name, version_text, version, size, (*rel_path.parent.parts, logical_base_name(path.name)))


def build_local_index(remote_files: list[RemoteFile], download_dir: Path) -> dict[tuple[str, ...], list[LocalFile]]:
    index: dict[tuple[str, ...], list[LocalFile]] = {}
    directories = {download_dir / item.local_rel_path.parent for item in remote_files}
    for directory in directories:
        ensure_within_root(download_dir, directory / "placeholder")
        if not directory.is_dir():
            continue
        try:
            paths = tuple(directory.iterdir())
        except OSError as exc:
            raise LocalFileError(f"无法读取本地目录 {directory}: {exc}") from exc
        for path in paths:
            if not path.is_file():
                continue
            local = local_file_from_path(download_dir, path)
            if local is not None:
                index.setdefault(local.logical_key, []).append(local)
    return index


def size_matches(local: LocalFile | Path, expected: int | None) -> bool:
    path = local.path if isinstance(local, LocalFile) else local
    try:
        size = path.stat().st_size
    except OSError:
        return False
    if size <= 0 or (expected is not None and size != expected):
        return False
    return validate_data_file(path, deep=expected is None)


def _dedupe_remote_files(remote_files: list[RemoteFile]) -> list[RemoteFile]:
    unique: dict[Path, RemoteFile] = {}
    for remote in remote_files:
        existing = unique.get(remote.local_rel_path)
        if existing is None:
            unique[remote.local_rel_path] = remote
        elif existing.remote_url != remote.remote_url:
            raise PermanentDownloadError(
                f"多个远程文件会写入同一路径: {remote.local_rel_path}\n{existing.remote_url}\n{remote.remote_url}"
            )
    return list(unique.values())


def build_tasks(remote_files: list[RemoteFile], options: Options) -> tuple[list[DownloadTask], PlanSummary]:
    remote_files = _dedupe_remote_files(remote_files)
    local_index = build_local_index(remote_files, options.download_dir)
    tasks: list[DownloadTask] = []
    skipped_existing = skipped_newer = skipped_policy = need_download = need_update = unknown_warnings = 0
    total_bytes = 0
    missing_size = False

    for remote in remote_files:
        local_path = options.download_dir / remote.local_rel_path
        ensure_within_root(options.download_dir, local_path)
        temp_path = local_path.with_name(local_path.name + ".part")
        local_versions = tuple(local_index.get(remote.logical_key, ()))
        action, reason = "download", ""
        replace_candidates: tuple[LocalFile, ...] = ()

        if remote.version is None:
            exact = local_file_from_path(options.download_dir, local_path) if local_path.exists() else None
            if exact is not None and size_matches(exact, remote.size):
                action, reason = "skip", "已存在同名完整文件"
                skipped_existing += 1
            else:
                if local_versions:
                    unknown_warnings += 1
                need_download += 1
        else:
            newer = [item for item in local_versions if item.version is not None and compare_versions(item.version, remote.version) > 0 and size_matches(item, None)]
            same = [item for item in local_versions if item.version is not None and compare_versions(item.version, remote.version) == 0 and size_matches(item, remote.size)]
            older = [item for item in local_versions if item.version is not None and compare_versions(item.version, remote.version) < 0]
            if newer:
                action, reason = "skip", "本地已有完整的更高版本"
                skipped_newer += 1
                replace_candidates = tuple(older) if options.overwrite_lower_version else ()
            elif same:
                action, reason = "skip", "本地已有同版本完整文件"
                skipped_existing += 1
                replace_candidates = tuple(older) if options.overwrite_lower_version else ()
            elif older and not options.overwrite_lower_version:
                action, reason = "skip", "本地只有低版本，但 overwrite_lower_version=False"
                skipped_policy += 1
            else:
                replace_candidates = tuple(older)
                need_download += 1
                need_update += int(bool(older))

        if action == "download":
            if remote.size is None:
                missing_size = True
            else:
                total_bytes += remote.size

        tasks.append(
            DownloadTask(
                source=remote.source,
                mission=remote.mission,
                spacecraft=remote.spacecraft,
                user_path=remote.user_path,
                resolved_remote_dir=remote.resolved_remote_dir,
                remote_url=remote.remote_url,
                local_path=local_path,
                temp_path=temp_path,
                file_name=remote.file_name,
                year=remote.year,
                month=remote.month,
                version_text=remote.version_text,
                version=remote.version,
                size=remote.size,
                logical_key=remote.logical_key,
                action=action,
                skip_reason=reason,
                local_versions=local_versions,
                replace_candidates=replace_candidates,
            )
        )

    return tasks, PlanSummary(
        total_remote_files=len(remote_files),
        skipped_existing=skipped_existing,
        skipped_newer_exists=skipped_newer,
        skipped_lower_version_policy=skipped_policy,
        need_download=need_download,
        need_update=need_update,
        unknown_version_warnings=unknown_warnings,
        total_download_bytes=None if missing_size else total_bytes,
    )


def remove_lower_versions(files: tuple[LocalFile, ...], root: Path, logger: logging.Logger) -> int:
    removed = 0
    seen: set[Path] = set()
    for item in files:
        if item.path in seen:
            continue
        seen.add(item.path)
        ensure_within_root(root, item.path)
        try:
            item.path.unlink()
            removed += 1
            logger.info("removed lower version: %s", item.path)
        except FileNotFoundError:
            pass
        except OSError as exc:
            raise LocalFileError(f"无法清理低版本 {item.path}: {exc}") from exc
    return removed


def retry_wait(attempt: int, retry_after: str | None = None) -> float:
    if retry_after:
        try:
            value = float(retry_after)
            if math.isfinite(value) and value >= 0:
                return min(300.0, value)
        except ValueError:
            pass
    return min(120.0, (2 ** attempt) + random.uniform(0.0, 1.0))


def _header_length(headers, name: str) -> int | None:
    raw = headers.get(name)
    if raw is None:
        return None
    try:
        value = int(raw)
    except (TypeError, ValueError) as exc:
        raise PermanentDownloadError(f"无效 {name}: {raw!r}") from exc
    if value < 0:
        raise PermanentDownloadError(f"无效 {name}: {raw!r}")
    return value


def _parse_content_range(value: str | None) -> tuple[int, int, int]:
    match = CONTENT_RANGE_RE.fullmatch((value or "").strip())
    if not match:
        raise PermanentDownloadError(f"缺失或无效 Content-Range: {value!r}")
    start, end, total = (int(match.group(index)) for index in (1, 2, 3))
    if start > end or end >= total:
        raise PermanentDownloadError(f"无效 Content-Range: {value!r}")
    return start, end, total


def _response_validator(headers) -> tuple[str, str] | None:
    etag = headers.get("ETag")
    if etag and not etag.lstrip().startswith("W/"):
        return "ETag", etag.strip()
    last_modified = headers.get("Last-Modified")
    if last_modified:
        return "Last-Modified", last_modified.strip()
    return None


def _prepare_response(
    response,
    resume_from: int,
    expected_size: int | None,
    resume_validator: tuple[str, str] | None,
    file_name: str,
    *,
    allow_error_content_type: bool = False,
) -> tuple[str, int | None, int | None]:
    status = response.getcode()
    content_type = response.headers.get("Content-Type", "").lower()
    lower_name = file_name.lower()
    expected_document = (
        ("text/html" in content_type and lower_name.endswith((".html", ".htm")))
        or ("application/json" in content_type and lower_name.endswith(".json"))
        or (
            any(marker in content_type for marker in ("application/xml", "text/xml"))
            and lower_name.endswith(".xml")
        )
    )
    if (
        any(marker in content_type for marker in ERROR_CONTENT_TYPES)
        and not expected_document
        and not allow_error_content_type
    ):
        raise PermanentDownloadError(f"服务器返回错误文档 Content-Type={content_type}")
    response_length = _header_length(response.headers, "Content-Length")

    if resume_from:
        if status == 200:
            if expected_size is not None and response_length is not None and response_length != expected_size:
                raise PermanentDownloadError(
                    f"目录大小与响应 Content-Length 不一致: {expected_size} != {response_length}"
                )
            total = response_length if response_length is not None else expected_size
            return "wb", total, response_length
        if status != 206:
            raise PermanentDownloadError(f"Range 请求收到异常 HTTP {status}")
        response_validator = _response_validator(response.headers)
        if resume_validator is None or response_validator != resume_validator:
            raise RestartDownloadError(
                f"续传校验标识不一致: expected={resume_validator!r}, response={response_validator!r}"
            )
        start, end, total = _parse_content_range(response.headers.get("Content-Range"))
        if start != resume_from or end != total - 1:
            raise PermanentDownloadError(
                f"Content-Range 与断点不一致: 请求 {resume_from}，响应 {start}-{end}/{total}"
            )
        segment_length = end - start + 1
        if response_length is not None and response_length != segment_length:
            raise PermanentDownloadError(
                f"Content-Length 与 Content-Range 不一致: {response_length} != {segment_length}"
            )
        if expected_size is not None and total != expected_size:
            raise RestartDownloadError(f"续传总大小已变化: listing={expected_size}, response={total}")
        return "ab", total, response_length

    if status != 200:
        raise PermanentDownloadError(f"未请求 Range 却收到 HTTP {status}")
    if expected_size is not None and response_length is not None and response_length != expected_size:
        raise PermanentDownloadError(
            f"目录大小与响应 Content-Length 不一致: {expected_size} != {response_length}"
        )
    total = response_length if response_length is not None else expected_size
    return "wb", total, response_length


def _write_response(response, part_path: Path, mode: str, expected_response_bytes: int | None, cancel_event: threading.Event | None) -> int:
    try:
        handle = part_path.open(mode)
    except OSError as exc:
        raise LocalFileError(f"无法写入临时文件 {part_path}: {exc}") from exc
    received = 0
    reader = getattr(response, "read1", response.read)
    with handle:
        while True:
            if cancel_event is not None and cancel_event.is_set():
                raise KeyboardInterrupt
            try:
                chunk = reader(CHUNK_SIZE)
            except (OSError, http.client.HTTPException) as exc:
                raise TransientDownloadError(f"响应提前中断: {exc}") from exc
            if not chunk:
                break
            try:
                handle.write(chunk)
            except OSError as exc:
                raise LocalFileError(f"写入临时文件失败 {part_path}: {exc}") from exc
            received += len(chunk)
    if expected_response_bytes is not None and received != expected_response_bytes:
        raise TransientDownloadError(f"响应提前结束: 收到 {received} bytes，应为 {expected_response_bytes} bytes")
    return received


def _resume_metadata_path(part_path: Path) -> Path:
    return part_path.with_name(part_path.name + ".meta")


def _remove_path(path: Path, description: str) -> None:
    try:
        path.unlink()
    except FileNotFoundError:
        pass
    except OSError as exc:
        raise LocalFileError(f"无法删除{description} {path}: {exc}") from exc


def _remove_resume_metadata(part_path: Path) -> None:
    _remove_path(_resume_metadata_path(part_path), "断点元数据")


def _unlink_part(part_path: Path) -> None:
    _remove_path(part_path, "无效临时文件")
    _remove_resume_metadata(part_path)


def _write_resume_metadata(part_path: Path, url: str, header: str, value: str) -> None:
    metadata_path = _resume_metadata_path(part_path)
    temp_path = metadata_path.with_name(metadata_path.name + ".tmp")
    payload = {"url": url, "validator_header": header, "validator_value": value}
    try:
        temp_path.write_text(json.dumps(payload, ensure_ascii=True), encoding="utf-8")
        temp_path.replace(metadata_path)
    except OSError as exc:
        _remove_path(temp_path, "临时断点元数据")
        raise LocalFileError(f"无法写入断点元数据 {metadata_path}: {exc}") from exc


def _load_resume_metadata(part_path: Path, url: str) -> tuple[str, str] | None:
    metadata_path = _resume_metadata_path(part_path)
    try:
        payload = json.loads(metadata_path.read_text(encoding="utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("metadata must be an object")
        header = payload.get("validator_header")
        value = payload.get("validator_value")
        if (
            payload.get("url") != url
            or header not in {"ETag", "Last-Modified"}
            or not isinstance(value, str)
            or not value.strip()
        ):
            raise ValueError("metadata does not match the request")
        return header, value
    except FileNotFoundError:
        _unlink_part(part_path)
        return None
    except OSError as exc:
        raise LocalFileError(f"无法读取断点元数据 {metadata_path}: {exc}") from exc
    except (ValueError, TypeError, json.JSONDecodeError):
        _unlink_part(part_path)
        return None


def _curl_header_path(part_path: Path) -> Path:
    return part_path.with_name(part_path.name + ".headers.tmp")


def _parse_curl_header_blocks(raw_headers: str) -> list[tuple[int, dict[str, str]]]:
    """Parse curl --dump-header output into individual HTTP response blocks."""

    blocks: list[tuple[int, dict[str, str]]] = []
    status: int | None = None
    headers: dict[str, str] = {}
    last_name: str | None = None

    def finish_block() -> None:
        nonlocal status, headers, last_name
        if status is not None:
            blocks.append((status, headers))
        status = None
        headers = {}
        last_name = None

    for raw_line in raw_headers.splitlines():
        line = raw_line.rstrip("\r")
        match = HTTP_STATUS_LINE_RE.match(line)
        if match:
            finish_block()
            status = int(match.group(1))
            continue
        if status is None:
            continue
        if not line:
            finish_block()
            continue
        if line[:1].isspace() and last_name is not None:
            headers[last_name] = f"{headers[last_name]} {line.strip()}"
            continue
        if ":" not in line:
            continue
        name, value = line.split(":", 1)
        last_name = name.strip().lower()
        headers[last_name] = value.strip()

    finish_block()
    return blocks


def _curl_http_code(stdout: str) -> int | None:
    matches = CURL_HTTP_CODE_RE.findall(stdout)
    if not matches:
        return None
    value = int(matches[-1])
    return value or None


def _select_final_curl_header_block(
    blocks: list[tuple[int, dict[str, str]]],
    final_http_code: int | None,
) -> tuple[int, dict[str, str]] | None:
    if final_http_code is not None:
        for block in reversed(blocks):
            if 100 <= block[0] < 200:
                continue
            return block if block[0] == final_http_code else None
        return None
    # curl can be terminated before --write-out runs. Only the last actual data
    # response is eligible; redirect and informational validators are ignored.
    for block in reversed(blocks):
        if 100 <= block[0] < 200:
            continue
        return block if block[0] in {200, 206} else None
    return None


def _curl_response_validator(headers: dict[str, str]) -> tuple[str, str] | None:
    etag = headers.get("etag")
    if etag and not etag.lstrip().startswith("W/"):
        return "ETag", etag.strip()
    last_modified = headers.get("last-modified")
    if last_modified:
        return "Last-Modified", last_modified.strip()
    return None


def _curl_header_length(headers: dict[str, str], name: str) -> int | None:
    raw = headers.get(name.lower())
    if raw is None:
        return None
    try:
        value = int(raw)
    except (TypeError, ValueError) as exc:
        raise PermanentDownloadError(f"无效 {name}: {raw!r}") from exc
    if value < 0:
        raise PermanentDownloadError(f"无效 {name}: {raw!r}")
    return value


def _prepare_curl_response(
    status: int,
    headers: dict[str, str],
    resume_from: int,
    expected_size: int | None,
    resume_validator: tuple[str, str] | None,
    file_name: str,
) -> int | None:
    content_type = headers.get("content-type", "").lower()
    lower_name = file_name.lower()
    expected_document = (
        ("text/html" in content_type and lower_name.endswith((".html", ".htm")))
        or ("application/json" in content_type and lower_name.endswith(".json"))
        or (
            any(marker in content_type for marker in ("application/xml", "text/xml"))
            and lower_name.endswith(".xml")
        )
    )
    if any(marker in content_type for marker in ERROR_CONTENT_TYPES) and not expected_document:
        raise PermanentDownloadError(f"服务器返回错误文档 Content-Type={content_type}")

    response_length = _curl_header_length(headers, "Content-Length")
    if resume_from:
        if status == 200:
            raise RestartDownloadError("Range 请求收到 HTTP 200，必须从头下载")
        if status == 416:
            raise RestartDownloadError("HTTP 416，断点无效")
        if status != 206:
            raise PermanentDownloadError(f"Range 请求收到异常 HTTP {status}")
        response_validator = _curl_response_validator(headers)
        if resume_validator is None or response_validator != resume_validator:
            raise RestartDownloadError(
                f"续传校验标识不一致: expected={resume_validator!r}, response={response_validator!r}"
            )
        start, end, total = _parse_content_range(headers.get("content-range"))
        if start != resume_from or end != total - 1:
            raise PermanentDownloadError(
                f"Content-Range 与断点不一致: 请求 {resume_from}，响应 {start}-{end}/{total}"
            )
        segment_length = end - start + 1
        if response_length is not None and response_length != segment_length:
            raise PermanentDownloadError(
                f"Content-Length 与 Content-Range 不一致: {response_length} != {segment_length}"
            )
        if expected_size is not None and total != expected_size:
            raise RestartDownloadError(f"续传总大小已变化: listing={expected_size}, response={total}")
        return total

    if status != 200:
        raise PermanentDownloadError(f"未请求 Range 却收到 HTTP {status}")
    if expected_size is not None and response_length is not None and response_length != expected_size:
        raise PermanentDownloadError(
            f"目录大小与响应 Content-Length 不一致: {expected_size} != {response_length}"
        )
    return response_length if response_length is not None else expected_size


def _curl_error(returncode: int, http_status: int | None, stderr: str) -> DownloadError:
    detail = " ".join(stderr.strip().split())[-1000:]
    suffix = f": {detail}" if detail else ""
    if returncode == 22 and http_status is not None:
        if http_status in RETRIABLE_HTTP_CODES or 500 <= http_status < 600:
            return TransientDownloadError(f"HTTP {http_status}{suffix}")
        return PermanentDownloadError(f"HTTP {http_status}{suffix}")
    if returncode in CURL_LOCAL_ERROR_CODES:
        return LocalFileError(f"curl 本地错误 {returncode}{suffix}")
    if returncode in CURL_PERMANENT_ERROR_CODES:
        return PermanentDownloadError(f"curl 退出码 {returncode}{suffix}")
    return TransientDownloadError(f"curl 退出码 {returncode}{suffix}")


def _stop_curl_process(process: subprocess.Popen[str]) -> tuple[str, str]:
    if process.poll() is None:
        try:
            process.terminate()
        except ProcessLookupError:
            pass
    try:
        return process.communicate(timeout=5)
    except subprocess.TimeoutExpired:
        try:
            process.kill()
        except ProcessLookupError:
            pass
        return process.communicate()


def _run_curl_process(
    args: list[str],
    cancel_event: threading.Event | None,
) -> tuple[int, str, str, bool]:
    try:
        process = subprocess.Popen(
            args,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            shell=False,
        )
    except OSError as exc:
        raise LocalFileError(f"无法启动系统 curl: {exc}") from exc

    interrupted = False
    stdout = stderr = ""
    while True:
        if cancel_event is not None and cancel_event.is_set():
            interrupted = True
            stdout, stderr = _stop_curl_process(process)
            break
        try:
            stdout, stderr = process.communicate(timeout=0.2)
            break
        except subprocess.TimeoutExpired:
            continue
        except KeyboardInterrupt:
            interrupted = True
            stdout, stderr = _stop_curl_process(process)
            break
    return process.returncode if process.returncode is not None else -1, stdout or "", stderr or "", interrupted


def _read_curl_header_blocks(header_path: Path) -> list[tuple[int, dict[str, str]]]:
    try:
        raw_headers = header_path.read_text(encoding="iso-8859-1")
    except FileNotFoundError:
        return []
    except OSError as exc:
        raise LocalFileError(f"无法读取 curl 响应头 {header_path}: {exc}") from exc
    return _parse_curl_header_blocks(raw_headers)


def _save_curl_resume_metadata(
    part_path: Path,
    url: str,
    status: int | None,
    headers: dict[str, str] | None,
    resume_validator: tuple[str, str] | None,
) -> None:
    if status not in {200, 206} or headers is None:
        return
    try:
        if not part_path.is_file() or part_path.stat().st_size <= 0:
            return
    except OSError as exc:
        raise LocalFileError(f"无法读取临时文件状态 {part_path}: {exc}") from exc
    response_validator = _curl_response_validator(headers)
    if response_validator is None:
        return
    if status == 206 and response_validator != resume_validator:
        return
    if status == 200 and resume_validator is not None:
        return
    _write_resume_metadata(part_path, url, *response_validator)


def _commit_curl_part(
    task: DownloadTask,
    expected_size: int | None,
    cancel_event: threading.Event | None,
) -> int:
    if task.local_path.exists() and size_matches(task.local_path, expected_size):
        return 0
    if cancel_event is not None and cancel_event.is_set():
        raise KeyboardInterrupt
    try:
        task.temp_path.replace(task.local_path)
        _remove_resume_metadata(task.temp_path)
        return task.local_path.stat().st_size
    except OSError as exc:
        raise LocalFileError(f"无法提交下载文件 {task.local_path}: {exc}") from exc


def _zip_entry_is_unsafe(filename: str) -> bool:
    normalized = filename.replace("\\", "/")
    if not normalized or normalized.startswith(("/", "//")) or re.match(r"^[A-Za-z]:", normalized):
        return True
    return ".." in PurePosixPath(normalized).parts


def _build_lasp_batch_url(tasks: tuple[DownloadTask, ...]) -> str:
    names = [task.file_name for task in tasks]
    if len(names) < 2 or len(set(names)) != len(names):
        raise BatchValidationError("LASP batch 必须包含至少两个 basename 唯一的文件")
    for name in names:
        if (
            not name
            or name in {".", ".."}
            or "/" in name
            or "\\" in name
            or "\x00" in name
            or "," in name
            or re.match(r"^[A-Za-z]:", name)
        ):
            raise BatchValidationError(f"LASP batch 文件名不是安全 basename: {name!r}")
    query = urllib.parse.urlencode({"files": ",".join(names)}, safe=",")
    return f"{LASP_BATCH_ENDPOINT}?{query}"


def _batch_workspace(options: Options, tasks: tuple[DownloadTask, ...]) -> Path:
    digest = hashlib.sha256("\n".join(task.file_name for task in tasks).encode("utf-8")).hexdigest()[:20]
    workspace = options.download_dir / ".batch_tmp" / f"batch_{digest}"
    ensure_within_root(options.download_dir, workspace)
    return workspace


def _clear_batch_workspace(options: Options, workspace: Path) -> None:
    ensure_within_root(options.download_dir, workspace)
    try:
        shutil.rmtree(workspace)
    except FileNotFoundError:
        pass
    except OSError as exc:
        raise LocalFileError(f"无法清理 LASP batch 临时目录 {workspace}: {exc}") from exc


def _validate_and_stage_batch(
    zip_path: Path,
    headers: dict[str, str],
    tasks: tuple[DownloadTask, ...],
    options: Options,
    files_dir: Path,
) -> dict[str, Path]:
    content_type = headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if content_type not in ZIP_CONTENT_TYPES:
        raise BatchValidationError(f"LASP batch 响应不是 ZIP Content-Type: {content_type or 'missing'}")
    if not zipfile.is_zipfile(zip_path):
        raise BatchValidationError("LASP batch 响应未通过 zipfile.is_zipfile()")

    task_by_name = {task.file_name: task for task in tasks}
    expected = set(task_by_name)
    staged: dict[str, Path] = {}
    try:
        with zipfile.ZipFile(zip_path) as archive:
            infos = archive.infolist()
            unsafe = sorted({info.filename for info in infos if _zip_entry_is_unsafe(info.filename)})
            if unsafe:
                raise BatchValidationError(f"LASP batch 包含不安全 ZIP 路径: {unsafe}")
            duplicate_entries = sorted(
                name for name, count in Counter(info.filename for info in infos).items() if count > 1
            )
            if duplicate_entries:
                raise BatchValidationError(f"LASP batch 包含重复 ZIP entry: {duplicate_entries}")

            file_infos = [info for info in infos if not info.is_dir()]
            basenames = [PurePosixPath(info.filename.replace("\\", "/")).name for info in file_infos]
            duplicate_basenames = sorted(
                name for name, count in Counter(basenames).items() if count > 1
            )
            if duplicate_basenames:
                raise BatchValidationError(f"LASP batch 包含重复 basename: {duplicate_basenames}")
            actual = set(basenames)
            if actual != expected:
                raise BatchValidationError(
                    f"LASP batch 文件集合不一致: missing={sorted(expected - actual)}, "
                    f"unexpected={sorted(actual - expected)}"
                )

            try:
                bad_crc = archive.testzip()
            except (OSError, RuntimeError, zipfile.BadZipFile) as exc:
                raise BatchValidationError(f"LASP batch CRC 检查失败: {exc}") from exc
            if bad_crc is not None:
                raise BatchValidationError(f"LASP batch CRC 检查失败: {bad_crc}")

            try:
                files_dir.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                raise LocalFileError(f"无法创建 batch staging 目录 {files_dir}: {exc}") from exc
            for info, basename in zip(file_infos, basenames):
                task = task_by_name[basename]
                normalized = info.filename.replace("\\", "/")
                parts = PurePosixPath(normalized).parts
                if len(parts) != 1:
                    try:
                        local_rel = task.local_path.relative_to(options.download_dir)
                    except ValueError as exc:
                        raise LocalFileError(f"batch 目标路径越出 download_dir: {task.local_path}") from exc
                    expected_rest = local_rel.parts[1:] if local_rel.parts[:1] == ("mms",) else ()
                    if parts[:2] != ("mms", "data") or tuple(parts[2:]) != expected_rest:
                        raise BatchValidationError(
                            f"ZIP entry 与 DownloadTask.local_path 不一致: {info.filename!r} -> {task.local_path}"
                        )
                if task.size is None or info.file_size != task.size:
                    raise BatchValidationError(
                        f"ZIP member 大小不一致 {basename}: ZIP={info.file_size}, expected={task.size}"
                    )

                staged_path = files_dir / f"{basename}.part"
                ensure_within_root(options.download_dir, staged_path)
                try:
                    with archive.open(info, "r") as source_handle, staged_path.open("wb") as output_handle:
                        shutil.copyfileobj(source_handle, output_handle, length=CHUNK_SIZE)
                    staged_size = staged_path.stat().st_size
                except OSError as exc:
                    raise LocalFileError(f"无法写入 batch staging 文件 {staged_path}: {exc}") from exc
                except (RuntimeError, zipfile.BadZipFile) as exc:
                    raise BatchValidationError(f"无法流式提取 ZIP member {basename}: {exc}") from exc
                if staged_size != task.size:
                    raise BatchValidationError(
                        f"staging 大小不一致 {basename}: staged={staged_size}, expected={task.size}"
                    )
                if not validate_data_file(staged_path):
                    raise BatchValidationError(f"staging CDF 结构校验失败: {basename}")
                staged[basename] = staged_path
    except zipfile.BadZipFile as exc:
        raise BatchValidationError(f"LASP batch ZIP 无效: {exc}") from exc
    return staged


def _commit_staged_batch(
    tasks: tuple[DownloadTask, ...],
    staged: dict[str, Path],
    options: Options,
    logger: logging.Logger,
    cancel_event: threading.Event | None,
    duration_seconds: float,
) -> tuple[DownloadResult, ...]:
    results: list[DownloadResult] = []
    for task in tasks:
        if cancel_event is not None and cancel_event.is_set():
            raise KeyboardInterrupt
        staged_path = staged[task.file_name]
        ensure_within_root(options.download_dir, task.local_path)
        try:
            task.local_path.parent.mkdir(parents=True, exist_ok=True)
            staged_path.replace(task.local_path)
            written = task.local_path.stat().st_size
        except OSError as exc:
            raise LocalFileError(f"无法提交 batch 文件 {task.local_path}: {exc}") from exc
        _unlink_part(task.temp_path)
        removed = (
            remove_lower_versions(task.replace_candidates, options.download_dir, logger)
            if options.overwrite_lower_version
            else 0
        )
        results.append(
            DownloadResult(
                "downloaded",
                task.file_name,
                task.user_path,
                task.source,
                written,
                removed,
                duration_seconds,
                "LASP batch 已验证/已保存",
            )
        )
    return tuple(results)


def _download_lasp_batch(
    tasks: tuple[DownloadTask, ...],
    options: Options,
    console,
    logger: logging.Logger,
    cancel_event: threading.Event,
    lasp_limiter: LaspRequestLimiter,
    batch_index: int,
    batch_total: int,
) -> LaspBatchOutcome:
    curl_path = shutil.which("curl")
    if curl_path is None:
        raise LocalFileError("MMS SDC (LASP) batch 文件传输需要系统 curl，但当前 PATH 中未找到 curl")
    url = _build_lasp_batch_url(tasks)
    workspace = _batch_workspace(options, tasks)
    last_error: DownloadError | None = None

    for attempt in range(1, options.max_retries + 1):
        if cancel_event.is_set():
            raise KeyboardInterrupt
        _clear_batch_workspace(options, workspace)
        try:
            workspace.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise LocalFileError(f"无法创建 LASP batch 临时目录 {workspace}: {exc}") from exc
        zip_path = workspace / "batch.zip.part"
        header_path = workspace / "response.headers.tmp"
        files_dir = workspace / "files"
        args = [
            curl_path,
            "--disable",
            "--location",
            "--fail",
            "--retry",
            "0",
            "--connect-timeout",
            str(options.timeout_seconds),
            "--speed-limit",
            "20480",
            "--speed-time",
            "120",
            "--silent",
            "--show-error",
            "--user-agent",
            USER_AGENT,
            "--dump-header",
            str(header_path),
            "--output",
            str(zip_path),
            "--write-out",
            "\nCURL_HTTP_CODE:%{http_code}\n",
            url,
        ]

        cooldown = None
        network_started = 0.0
        network_duration = 0.0
        try:
            lasp_limiter.acquire(cancel_event)
            try:
                network_started = time.monotonic()
                returncode, stdout, stderr, interrupted = _run_curl_process(args, cancel_event)
                network_duration = time.monotonic() - network_started
                blocks = _read_curl_header_blocks(header_path)
                final_http_code = _curl_http_code(stdout)
                final_block = _select_final_curl_header_block(blocks, final_http_code)
                status = final_block[0] if final_block is not None else final_http_code
                headers = final_block[1] if final_block is not None else None
                if status == 429:
                    retry_after_value = headers.get("retry-after") if headers is not None else None
                    cooldown = lasp_limiter.record_429(retry_after_value)
            finally:
                lasp_limiter.release()
        except BaseException:
            _clear_batch_workspace(options, workspace)
            raise

        if interrupted:
            _clear_batch_workspace(options, workspace)
            raise KeyboardInterrupt

        try:
            if cooldown is not None:
                logger.warning(
                    "LASP batch rate limited host=%s HTTP=429 attempt=%s/%s files=%s cooldown=%.3fs",
                    LASP_HOST,
                    attempt,
                    options.max_retries,
                    len(tasks),
                    cooldown.seconds,
                )
                if options.progress:
                    console.print(
                        f"[{now_text()}] LASP batch 返回 HTTP 429，全局暂停 {cooldown.seconds:.0f}s "
                        f"（{attempt}/{options.max_retries}）"
                    )
                raise TransientDownloadError("LASP batch HTTP 429")
            if returncode != 0:
                raise _curl_error(returncode, status, stderr)
            if final_block is None or status != 200 or headers is None:
                raise BatchValidationError(f"LASP batch 缺失有效 HTTP 200 响应头: HTTP={status}")

            try:
                zip_bytes = zip_path.stat().st_size
            except OSError as exc:
                raise LocalFileError(f"无法读取 LASP batch ZIP 大小 {zip_path}: {exc}") from exc
            staged = _validate_and_stage_batch(zip_path, headers, tasks, options, files_dir)
            results = _commit_staged_batch(
                tasks, staged, options, logger, cancel_event, network_duration
            )
            lasp_limiter.record_success()
            if options.progress:
                speed = zip_bytes / network_duration if network_duration > 0 else 0.0
                source_bytes = sum(task.size or 0 for task in tasks)
                console.print(
                    f"[LASP batch {batch_index}/{batch_total}] 下载完成  {len(tasks)} files  "
                    f"{human_bytes(source_bytes)} source files  ZIP {human_bytes(zip_bytes)}  "
                    f"{human_bytes(speed)}/s  CRC PASS  validated {len(results)}/{len(tasks)}"
                )
            _clear_batch_workspace(options, workspace)
            return LaspBatchOutcome(results, zip_bytes, network_duration)
        except LocalFileError:
            _clear_batch_workspace(options, workspace)
            raise
        except KeyboardInterrupt:
            _clear_batch_workspace(options, workspace)
            raise
        except (PermanentDownloadError, TransientDownloadError) as exc:
            last_error = exc
            _clear_batch_workspace(options, workspace)
            logger.warning(
                "LASP batch failed attempt=%s/%s files=%s error=%s",
                attempt,
                options.max_retries,
                len(tasks),
                exc,
            )
            if isinstance(exc, PermanentDownloadError) or attempt >= options.max_retries:
                raise
            delay = 0.0 if cooldown is not None else retry_wait(attempt)
            if options.progress and cooldown is None:
                console.print(
                    f"[{now_text()}] 重试 LASP batch {attempt + 1}/{options.max_retries}  {exc}，等待 {delay:.0f}s"
                )
            if cancel_event.wait(delay):
                raise KeyboardInterrupt

    raise last_error or TransientDownloadError("LASP batch 超过最大尝试次数")


def _download_mms_sdc_with_curl(
    task: DownloadTask,
    url: str,
    expected_size: int | None,
    source: str,
    options: Options,
    console,
    logger: logging.Logger,
    max_attempts: int,
    cancel_event: threading.Event | None,
    lasp_limiter: LaspRequestLimiter,
    progress_tracker: LaspProgressTracker | None = None,
) -> int:
    curl_path = shutil.which("curl")
    if curl_path is None:
        raise LocalFileError("MMS SDC (LASP) 文件传输需要系统 curl，但当前 PATH 中未找到 curl")

    part_path = task.temp_path
    header_path = _curl_header_path(part_path)
    controlled_restart_used = False

    def restart_partial(reason: object) -> TransientDownloadError:
        nonlocal controlled_restart_used
        _unlink_part(part_path)
        error = TransientDownloadError(f"{reason}，已清理 .part")
        if controlled_restart_used:
            raise error
        controlled_restart_used = True
        return error

    for attempt in range(1, max_attempts + 1):
        if cancel_event is not None and cancel_event.is_set():
            raise KeyboardInterrupt
        resume_validator: tuple[str, str] | None = None
        try:
            part_exists = part_path.exists()
            part_size = part_path.stat().st_size if part_exists else 0
        except OSError as exc:
            raise LocalFileError(f"无法读取临时文件状态 {part_path}: {exc}") from exc

        if options.resume and part_exists and part_size > 0:
            resume_validator = _load_resume_metadata(part_path, url)
            resume_from = part_size if resume_validator is not None else 0
        else:
            resume_from = 0
            if not part_exists:
                _remove_resume_metadata(part_path)
            elif part_size <= 0 or not options.resume:
                _unlink_part(part_path)

        if expected_size is not None and resume_from > expected_size:
            _unlink_part(part_path)
            resume_from = 0
            resume_validator = None
        if expected_size is not None and resume_from == expected_size and resume_from > 0:
            if validate_data_file(part_path):
                return _commit_curl_part(task, expected_size, cancel_event)
            _unlink_part(part_path)
            resume_from = 0
            resume_validator = None

        _remove_path(header_path, "curl 临时响应头")
        args = [
            curl_path,
            "--disable",
            "--location",
            "--fail",
            "--continue-at",
            "-",
            "--connect-timeout",
            str(options.timeout_seconds),
            "--retry",
            "0",
            "--speed-limit",
            "20480",
            "--speed-time",
            "120",
            "--silent",
            "--show-error",
            "--dump-header",
            str(header_path),
            "--output",
            str(part_path),
            "--write-out",
            "\nCURL_HTTP_CODE:%{http_code}\n",
        ]
        if resume_from:
            args.extend(("--header", f"If-Range: {resume_validator[1]}"))
        args.append(url)

        cooldown = None
        if progress_tracker is not None:
            progress_tracker.waiting_for_limiter(task, attempt, max_attempts)
        lasp_limiter.acquire(cancel_event)
        if progress_tracker is not None:
            progress_tracker.start_transfer(task, attempt, max_attempts)
        try:
            returncode, stdout, stderr, interrupted = _run_curl_process(args, cancel_event)
            blocks = _read_curl_header_blocks(header_path)
            final_http_code = _curl_http_code(stdout)
            final_block = _select_final_curl_header_block(blocks, final_http_code)
            status = final_block[0] if final_block is not None else final_http_code
            headers = final_block[1] if final_block is not None else None
            if status == 429:
                retry_after_value = headers.get("retry-after") if headers is not None else None
                cooldown = lasp_limiter.record_429(retry_after_value)
                if progress_tracker is not None:
                    progress_tracker.cooldown(task, cooldown.seconds)
        finally:
            try:
                if progress_tracker is not None:
                    progress_tracker.transfer_stopped(task)
            finally:
                lasp_limiter.release()
                _remove_path(header_path, "curl 临时响应头")

        if cooldown is not None:
            logger.warning(
                "LASP rate limited source=official host=%s HTTP=429 attempt=%s/%s "
                "Retry-After=%r global_cooldown=%.3fs next_allowed_request=%s file=%s",
                LASP_HOST,
                attempt,
                max_attempts,
                cooldown.retry_after,
                cooldown.seconds,
                cooldown.next_allowed_utc.isoformat(),
                task.file_name,
            )
            if options.progress and progress_tracker is None:
                console.print(
                    f"[{now_text()}] LASP 返回 HTTP 429，全局暂停 {cooldown.seconds:.0f}s "
                    f"（{attempt}/{max_attempts}，{task.file_name}）"
                )

        response_validator = _curl_response_validator(headers) if headers is not None else None
        invalid_resumed_object = bool(
            resume_from
            and (
                status == 200
                or (status == 206 and response_validator != resume_validator)
            )
        )
        resume_validation_error: DownloadError | None = None
        try:
            post_transfer_size = part_path.stat().st_size if part_path.exists() else 0
        except OSError as exc:
            raise LocalFileError(f"无法读取临时文件状态 {part_path}: {exc}") from exc
        if resume_from and post_transfer_size > resume_from and not invalid_resumed_object:
            if status == 429:
                # curl --fail does not write the 429 response body. Keep any
                # progress already appended to a trusted, validator-bound part.
                pass
            elif status != 206 or headers is None:
                invalid_resumed_object = True
            else:
                try:
                    _prepare_curl_response(
                        status,
                        headers,
                        resume_from,
                        expected_size,
                        resume_validator,
                        task.file_name,
                    )
                except DownloadError as exc:
                    resume_validation_error = exc
        if interrupted:
            if invalid_resumed_object or resume_validation_error is not None:
                _unlink_part(part_path)
            else:
                _save_curl_resume_metadata(part_path, url, status, headers, resume_validator)
            raise KeyboardInterrupt

        error: TransientDownloadError | None = None
        retry_after = headers.get("retry-after") if headers is not None else None
        restart_reason: str | None = None
        if resume_from and status == 416:
            restart_reason = "HTTP 416，断点无效"
        elif resume_from and returncode in CURL_RESUME_ERROR_CODES:
            restart_reason = f"curl 续传失败，退出码 {returncode}"
        elif resume_from and status == 200:
            restart_reason = "Range 请求收到 HTTP 200，必须从头下载"
        elif invalid_resumed_object:
            restart_reason = (
                f"续传校验标识不一致: expected={resume_validator!r}, response={response_validator!r}"
            )
        elif resume_validation_error is not None:
            restart_reason = str(resume_validation_error)

        if restart_reason is not None:
            error = restart_partial(restart_reason)
        elif returncode != 0:
            _save_curl_resume_metadata(part_path, url, status, headers, resume_validator)
            curl_error = _curl_error(returncode, status, stderr)
            if not isinstance(curl_error, TransientDownloadError):
                raise curl_error
            error = curl_error
        else:
            if final_block is None or status is None or headers is None:
                raise PermanentDownloadError("curl 未返回可解析的最终 HTTP 响应头")
            try:
                total_size = _prepare_curl_response(
                    status,
                    headers,
                    resume_from,
                    expected_size,
                    resume_validator,
                    task.file_name,
                )
            except (RestartDownloadError, PermanentDownloadError) as exc:
                if not resume_from:
                    raise
                error = restart_partial(exc)

            if error is None:
                try:
                    actual_size = part_path.stat().st_size
                except OSError as exc:
                    raise LocalFileError(f"无法检查临时文件 {part_path}: {exc}") from exc
                if total_size is not None and actual_size != total_size:
                    _save_curl_resume_metadata(part_path, url, status, headers, resume_validator)
                    error = TransientDownloadError(
                        f"大小校验失败: 本地 {actual_size} bytes, 远程 {total_size} bytes"
                    )
                elif not validate_data_file(part_path, deep=total_size is None):
                    if resume_from:
                        error = restart_partial(f"续传后文件结构校验失败: {task.file_name}")
                    else:
                        _unlink_part(part_path)
                        raise PermanentDownloadError(f"文件结构校验失败: {task.file_name}")
                else:
                    written = _commit_curl_part(task, expected_size, cancel_event)
                    lasp_limiter.record_success()
                    return written

        logger.warning("download failed source=%s attempt=%s file=%s error=%s", source, attempt, task.file_name, error)
        if attempt >= max_attempts:
            raise error
        delay = 0.0 if cooldown is not None else retry_wait(attempt, retry_after)
        if progress_tracker is not None:
            progress_tracker.retry(task, attempt + 1, max_attempts, delay, error)
        if options.progress:
            if progress_tracker is None and cooldown is None:
                console.print(f"[{now_text()}] 重试 {attempt + 1}/{max_attempts}  {task.file_name}  {error}，等待 {delay:.0f}s")
        if cancel_event is not None:
            if cancel_event.wait(delay):
                raise KeyboardInterrupt
        else:
            time.sleep(delay)

    raise TransientDownloadError("超过最大尝试次数")


def download_from_url(
    task: DownloadTask,
    url: str,
    expected_size: int | None,
    source: str,
    options: Options,
    console,
    logger: logging.Logger,
    attempt_limit: int | None = None,
    cancel_event: threading.Event | None = None,
    lasp_limiter: LaspRequestLimiter | None = None,
    progress_tracker: LaspProgressTracker | None = None,
    nmdb_limiter: NmdbRequestLimiter | None = None,
) -> int:
    ensure_within_root(options.download_dir, task.local_path)
    ensure_within_root(options.download_dir, task.temp_path)
    try:
        task.local_path.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise LocalFileError(f"无法创建下载目录 {task.local_path.parent}: {exc}") from exc

    if task.local_path.exists() and size_matches(task.local_path, expected_size):
        return 0

    part_path = task.temp_path
    max_attempts = attempt_limit if attempt_limit is not None else options.max_retries
    is_nmdb = task.source == "official" and task.mission.lower() == "nmdb"
    if task.source == "official" and task.mission.lower() == "mms":
        if lasp_limiter is None:
            raise RuntimeError("MMS SDC download requires the shared LASP limiter")
        return _download_mms_sdc_with_curl(
            task,
            url,
            expected_size,
            source,
            options,
            console,
            logger,
            max_attempts,
            cancel_event,
            lasp_limiter,
            progress_tracker,
        )
    for attempt in range(1, max_attempts + 1):
        if cancel_event is not None and cancel_event.is_set():
            raise KeyboardInterrupt
        if is_nmdb:
            if nmdb_limiter is None:
                raise RuntimeError("NMDB download requires the shared NMDB limiter")
            # NMDB CGI 不支持 Range；任何旧 .part 都必须丢弃并从零开始。
            _unlink_part(part_path)
            nmdb_limiter.wait_for_turn(cancel_event)
        resume_validator: tuple[str, str] | None = None
        try:
            part_exists = part_path.exists()
            part_size = part_path.stat().st_size if part_exists else 0
        except OSError as exc:
            raise LocalFileError(f"无法读取临时文件状态 {part_path}: {exc}") from exc
        if not is_nmdb and options.resume and part_exists and part_size > 0:
            resume_validator = _load_resume_metadata(part_path, url)
            resume_from = part_size if resume_validator is not None else 0
        else:
            resume_from = 0
            if not part_exists:
                _remove_resume_metadata(part_path)
            elif part_size <= 0:
                _unlink_part(part_path)
            elif not options.resume:
                _remove_resume_metadata(part_path)
        if expected_size is not None and resume_from > expected_size:
            _unlink_part(part_path)
            resume_from = 0
            resume_validator = None

        headers = {"User-Agent": USER_AGENT}
        if resume_from:
            headers["Range"] = f"bytes={resume_from}-"
            headers["If-Range"] = resume_validator[1]
        request = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=options.timeout_seconds) as response:
                mode, total_size, response_length = _prepare_response(
                    response,
                    resume_from,
                    expected_size,
                    resume_validator,
                    task.file_name,
                    allow_error_content_type=is_nmdb,
                )
                if mode == "wb":
                    # A new validator must never coexist with bytes from an older object.
                    _unlink_part(part_path)
                    response_validator = _response_validator(response.headers)
                    if response_validator is not None and not is_nmdb:
                        _write_resume_metadata(part_path, url, *response_validator)
                _write_response(response, part_path, mode, response_length, cancel_event)

            try:
                actual_size = part_path.stat().st_size
            except OSError as exc:
                raise LocalFileError(f"无法检查临时文件 {part_path}: {exc}") from exc
            if total_size is not None and actual_size != total_size:
                raise TransientDownloadError(f"大小校验失败: 本地 {actual_size} bytes, 远程 {total_size} bytes")
            if not validate_data_file(part_path, deep=total_size is None):
                _unlink_part(part_path)
                if resume_from:
                    raise RestartDownloadError(f"续传后文件结构校验失败，已清理断点: {task.file_name}")
                raise PermanentDownloadError(f"文件结构校验失败: {task.file_name}")
            if is_nmdb:
                nmdb_status = inspect_nmdb_response(part_path)
                if nmdb_status is NmdbResponseStatus.NO_DATA:
                    _unlink_part(part_path)
                    raise NmdbNoDataError(f"NMDB 该时段无数据: {task.file_name}")
                if nmdb_status is NmdbResponseStatus.INVALID:
                    _unlink_part(part_path)
                    raise TransientDownloadError(f"NMDB 响应内容校验失败: {task.file_name}")
                if nmdb_status is NmdbResponseStatus.EMPTY:
                    station = task.local_path.parent.name
                    logger.warning(f"NMDB 台站 {station} 年份 {task.year} 无数据行，保留响应文件")
            if cancel_event is not None and cancel_event.is_set():
                raise KeyboardInterrupt
            try:
                _remove_resume_metadata(part_path)
                part_path.replace(task.local_path)
                return task.local_path.stat().st_size
            except OSError as exc:
                raise LocalFileError(f"无法提交下载文件 {task.local_path}: {exc}") from exc

        except urllib.error.HTTPError as exc:
            if exc.code == 416 and resume_from:
                _unlink_part(part_path)
                error: DownloadError = TransientDownloadError("HTTP 416，断点无效，已清理 .part")
            elif exc.code in RETRIABLE_HTTP_CODES or 500 <= exc.code < 600:
                error = TransientDownloadError(f"HTTP {exc.code}")
            else:
                raise PermanentDownloadError(f"HTTP {exc.code}") from exc
            retry_after = exc.headers.get("Retry-After") if exc.headers else None
        except PermanentDownloadError:
            raise
        except LocalFileError:
            raise
        except RestartDownloadError as exc:
            _unlink_part(part_path)
            error = exc
            retry_after = None
        except TransientDownloadError as exc:
            error = exc
            retry_after = None
        except (urllib.error.URLError, TimeoutError, socket.timeout, ConnectionError, http.client.IncompleteRead) as exc:
            error = TransientDownloadError(str(exc))
            retry_after = None
        except OSError as exc:
            raise LocalFileError(f"本地文件操作失败: {exc}") from exc

        logger.warning("download failed source=%s attempt=%s file=%s error=%s", source, attempt, task.file_name, error)
        if attempt >= max_attempts:
            raise error
        delay = retry_wait(attempt, retry_after)
        if options.progress:
            console.print(f"[{now_text()}] 重试 {attempt + 1}/{max_attempts}  {task.file_name}  {error}，等待 {delay:.0f}s")
        if cancel_event is not None:
            if cancel_event.wait(delay):
                raise KeyboardInterrupt
        else:
            time.sleep(delay)

    raise TransientDownloadError("超过最大尝试次数")


def execute_task(
    task: DownloadTask,
    options: Options,
    console,
    logger: logging.Logger,
    cancel_event: threading.Event,
    lasp_limiter: LaspRequestLimiter | None = None,
    progress_tracker: LaspProgressTracker | None = None,
    nmdb_limiter: NmdbRequestLimiter | None = None,
) -> DownloadResult:
    started = time.time()
    if task.action == "skip":
        removed = remove_lower_versions(task.replace_candidates, options.download_dir, logger) if options.overwrite_lower_version else 0
        try:
            size = task.local_path.stat().st_size if task.local_path.exists() else 0
        except OSError as exc:
            raise LocalFileError(f"无法读取已存在文件 {task.local_path}: {exc}") from exc
        return DownloadResult("skipped", task.file_name, task.user_path, task.source, size, removed, time.time() - started, task.skip_reason)

    try:
        written = download_from_url(
            task,
            task.remote_url,
            task.size,
            task.source,
            options,
            console,
            logger,
            cancel_event=cancel_event,
            lasp_limiter=lasp_limiter,
            progress_tracker=progress_tracker,
            nmdb_limiter=nmdb_limiter,
        )
        removed = remove_lower_versions(task.replace_candidates, options.download_dir, logger) if options.overwrite_lower_version else 0
        return DownloadResult("downloaded", task.file_name, task.user_path, task.source, written, removed, time.time() - started, "下载完成")
    except NmdbNoDataError:
        return DownloadResult(
            "skipped",
            task.file_name,
            task.user_path,
            task.source,
            0,
            0,
            time.time() - started,
            "NMDB 该时段无数据",
        )
    except LocalFileError:
        raise
    except TransientDownloadError:
        raise
    except DownloadError as exc:
        logger.error("download failed file=%s source=%s error=%s", task.file_name, task.source, exc)
        return DownloadResult("failed", task.file_name, task.user_path, task.source, 0, 0, time.time() - started, str(exc))


def execute_downloads(
    tasks: list[DownloadTask],
    options: Options,
    console,
    logger: logging.Logger,
    label: str | None = None,
    lasp_limiter: LaspRequestLimiter | None = None,
    nmdb_limiter: NmdbRequestLimiter | None = None,
) -> DownloadRunSummary:
    summary = DownloadRunSummary(total=len(tasks))
    if not tasks:
        return summary
    if lasp_limiter is None and any(
        task.action == "download"
        and task.source == "official"
        and task.mission.lower() == "mms"
        for task in tasks
    ):
        raise RuntimeError("MMS SDC downloads require the shared LASP limiter")
    has_nmdb_downloads = any(
        task.action == "download"
        and task.source == "official"
        and task.mission.lower() == "nmdb"
        for task in tasks
    )
    if has_nmdb_downloads and nmdb_limiter is None:
        nmdb_limiter = NmdbRequestLimiter(options.nmdb_min_request_interval_seconds)
    if options.progress:
        prefix = f"[下载 {label}] " if label else ""
        console.print(
            f"{prefix}开始: {len(tasks)} 个文件，通用并发 {options.max_concurrent}，"
            f"MMS LASP individual 最多 {LASP_MAX_CONCURRENT_REQUESTS}，"
            f"每文件最多尝试 {options.max_retries} 次"
        )

    cancel_event = threading.Event()
    batch_plan = plan_lasp_batches(tasks, options)
    individual_tasks = list(batch_plan.individual)
    batch_fallback_tasks: list[DownloadTask] = []
    completed = 0
    try:
        for batch_index, batch in enumerate(batch_plan.batches, 1):
            try:
                outcome = _download_lasp_batch(
                    batch,
                    options,
                    console,
                    logger,
                    cancel_event,
                    lasp_limiter,
                    batch_index,
                    len(batch_plan.batches),
                )
            except LocalFileError:
                raise
            except DownloadError as exc:
                logger.warning(
                    "LASP batch exhausted; falling back to individual public/data files=%s error=%s",
                    len(batch),
                    exc,
                )
                if options.progress:
                    console.print(
                        f"[LASP batch {batch_index}/{len(batch_plan.batches)}] 失败，"
                        f"回退到 individual public/data（{len(batch)} files）"
                    )
                batch_fallback_tasks.extend(batch)
                continue
            for result in outcome.results:
                completed += 1
                summary.record(result)
                if options.progress:
                    console.print(f"[{completed}/{len(tasks)}] {now_text()}  已验证/已保存  {result.file_name}")
    except KeyboardInterrupt:
        cancel_event.set()
        raise

    individual_tasks = batch_fallback_tasks + individual_tasks
    lasp_individual_tasks = [
        task
        for task in individual_tasks
        if task.action == "download"
        and task.source == "official"
        and task.mission.lower() == "mms"
    ]
    lasp_individual_task_ids = {id(task) for task in lasp_individual_tasks}
    progress_tracker = None
    progress_renderer = None
    if options.progress and lasp_individual_tasks:
        assert lasp_limiter is not None
        progress_tracker = LaspProgressTracker(
            planned_total=len(tasks),
            downloaded=summary.downloaded,
            skipped=summary.skipped,
            failed=summary.failed,
        )
        for task in individual_tasks:
            progress_tracker.register(task)
        progress_renderer = LaspProgressRenderer(progress_tracker, lasp_limiter, logger)
        progress_renderer.start()

    task_iter = iter(individual_tasks)
    pending: dict = {}
    only_lasp = bool(lasp_individual_tasks) and all(
        task.action == "skip"
        or (task.source == "official" and task.mission.lower() == "mms")
        for task in individual_tasks
    )
    if has_nmdb_downloads:
        worker_count = 1
    elif only_lasp:
        worker_count = min(options.max_concurrent, LASP_MAX_CONCURRENT_REQUESTS)
    else:
        worker_count = options.max_concurrent
    pool = ThreadPoolExecutor(max_workers=worker_count)

    def submit_next() -> bool:
        if cancel_event.is_set():
            return False
        try:
            task = next(task_iter)
        except StopIteration:
            return False
        future = pool.submit(
            execute_task,
            task,
            options,
            console,
            logger,
            cancel_event,
            lasp_limiter,
            progress_tracker,
            nmdb_limiter,
        )
        pending[future] = task
        return True

    try:
        for _ in range(min(worker_count, len(individual_tasks))):
            submit_next()
        while pending:
            done, _ = wait(pending, return_when=FIRST_COMPLETED)
            for future in done:
                task = pending.pop(future)
                try:
                    result = future.result()
                except TransientDownloadError as exc:
                    if progress_tracker is not None and id(task) in lasp_individual_task_ids:
                        progress_tracker.failed(task, exc)
                    raise DownloadSourceUnavailable(task.source, task.user_path, exc) from exc
                completed += 1
                summary.record(result)
                is_lasp_task = (
                    task.source == "official" and task.mission.lower() == "mms"
                )
                if progress_tracker is not None:
                    if result.status == "downloaded" and id(task) in lasp_individual_task_ids:
                        progress_tracker.completed(task)
                    elif result.status == "downloaded":
                        speed = result.bytes_written / result.duration_seconds if result.duration_seconds > 0 else 0.0
                        progress_tracker.completed_external(
                            task,
                            result.bytes_written,
                            result.duration_seconds,
                            f"[{completed}/{len(tasks)}] {now_text()}  下载完成  {result.file_name}  "
                            f"({human_bytes(result.bytes_written)}, {human_bytes(speed)}/s)",
                        )
                    elif result.status == "skipped":
                        event_text = None
                        if not is_lasp_task:
                            event_text = (
                                f"[{completed}/{len(tasks)}] {now_text()}  已存在跳过  "
                                f"{result.file_name}  ({human_bytes(result.bytes_written)})"
                            )
                        progress_tracker.skipped(task, result.bytes_written, event_text)
                    elif result.status == "failed":
                        if is_lasp_task:
                            progress_tracker.failed(task, result.message)
                        else:
                            progress_tracker.failed_external(
                                task,
                                result.message,
                                f"[{completed}/{len(tasks)}] {now_text()}  下载失败  "
                                f"{result.file_name}  ({result.message})",
                            )
                if options.progress:
                    if progress_tracker is not None:
                        pass
                    elif result.status == "downloaded":
                        speed = result.bytes_written / result.duration_seconds if result.duration_seconds > 0 else 0.0
                        if is_lasp_task:
                            console.print(
                                f"✓ {result.file_name} — {human_bytes(result.bytes_written)}, "
                                f"avg {human_bytes(speed)}/s"
                            )
                        else:
                            console.print(
                                f"[{completed}/{len(tasks)}] {now_text()}  下载完成  "
                                f"{result.file_name}  ({human_bytes(result.bytes_written)}, "
                                f"{human_bytes(speed)}/s)"
                            )
                    elif result.status == "skipped":
                        if is_lasp_task:
                            console.print(
                                f"↷ 已存在  {result.file_name} — {human_bytes(result.bytes_written)}"
                            )
                        else:
                            console.print(
                                f"[{completed}/{len(tasks)}] {now_text()}  已存在跳过  "
                                f"{result.file_name}  ({human_bytes(result.bytes_written)})"
                            )
                    else:
                        console.print(f"[{completed}/{len(tasks)}] {now_text()}  下载失败  {result.file_name}  ({result.message})")
                submit_next()
    except KeyboardInterrupt:
        cancel_event.set()
        for future in pending:
            future.cancel()
        pool.shutdown(wait=False, cancel_futures=True)
        raise
    except Exception:
        cancel_event.set()
        for future in pending:
            future.cancel()
        pool.shutdown(wait=True, cancel_futures=True)
        raise
    else:
        pool.shutdown(wait=True)
    finally:
        if progress_renderer is not None:
            progress_renderer.stop()
    return summary
