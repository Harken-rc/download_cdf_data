#!/usr/bin/env python3
"""按 config.py 下载公开的 MMS / Cluster 数据文件。"""

from __future__ import annotations

import argparse
import csv
import html
import io
import logging
import random
import re
import socket
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Iterable

try:
    from config import DOWNLOAD_OPTIONS, DOWNLOAD_REQUEST
except Exception as exc:
    print(f"ERROR: 无法读取 config.py: {exc}", file=sys.stderr)
    raise


MAX_CONCURRENT_LIMIT = 5
CHUNK_SIZE = 1024 * 1024
USER_AGENT = "download-data-science-downloader/1.0 (public science data; polite limited concurrency)"
ALLOWED_FILE_SUFFIXES = (
    ".cdf",
    ".cdf.gz",
    ".cef",
    ".cef.gz",
    ".tgz",
)

HREF_RE = re.compile(r'href=["\']([^"\']+)["\']', re.IGNORECASE)
VERSION_RE = re.compile(r"(?P<prefix>[_-])[vV](?P<version>\d+(?:[._]\d+)*)")
DATE_RE = re.compile(r"(?<!\d)(20\d{2}|19\d{2})([01]\d)([0-3]\d)(?!\d)")


class ConfigError(RuntimeError):
    """配置错误。"""


class ResolveError(RuntimeError):
    """目标路径无法解析到远程文件。"""


class AmbiguityError(ResolveError):
    """目标路径匹配到多个远程候选。"""


class DateTargetUnavailable(ResolveError):
    """请求的年份或月份超出远程实际可用范围。"""


class SourceUnavailable(ResolveError):
    """当前数据源不能提供该目标。"""


@dataclass(frozen=True)
class Options:
    download_dir: Path
    source_priority: tuple[str, ...]
    max_concurrent: int
    max_retries: int
    timeout_seconds: int
    confirm_before_download: bool
    resume: bool
    overwrite_lower_version: bool
    progress: bool
    cache_remote_listing: bool
    source_failover_threshold: int
    max_concurrent_was_limited: bool = False
    configured_max_concurrent: int = 0


@dataclass(frozen=True)
class UserTarget:
    parts: tuple[str, ...]
    user_path: str
    year: str | None
    month: str | None
    start_date: date | None = None
    end_date: date | None = None


@dataclass(frozen=True)
class DirectoryEntry:
    name: str
    url: str
    is_dir: bool
    size: int | None = None


@dataclass(frozen=True)
class AlternateUrl:
    source: str
    url: str
    size: int | None
    local_rel_path: Path | None = None
    file_name: str | None = None


@dataclass(frozen=True)
class RemoteFile:
    source: str
    mission: str
    spacecraft: str | None
    user_path: str
    resolved_remote_dir: str
    remote_url: str
    local_rel_path: Path
    file_name: str
    year: str | None
    month: str | None
    version_text: str | None
    version: tuple[int, ...] | None
    size: int | None
    logical_key: tuple[str, ...]
    alternate_urls: tuple[AlternateUrl, ...] = ()


@dataclass(frozen=True)
class LocalFile:
    path: Path
    rel_path: Path
    file_name: str
    version_text: str | None
    version: tuple[int, ...] | None
    size: int
    logical_key: tuple[str, ...]


@dataclass(frozen=True)
class DownloadTask:
    source: str
    mission: str
    spacecraft: str | None
    user_path: str
    resolved_remote_dir: str
    remote_url: str
    local_path: Path
    temp_path: Path
    file_name: str
    year: str | None
    month: str | None
    version_text: str | None
    version: tuple[int, ...] | None
    size: int | None
    alternate_urls: tuple[AlternateUrl, ...]
    logical_key: tuple[str, ...]
    action: str
    skip_reason: str = ""
    local_versions: tuple[LocalFile, ...] = ()
    replace_candidates: tuple[LocalFile, ...] = ()


@dataclass
class ResolveStats:
    remote_dirs: int = 0
    remote_files: int = 0
    remote_lower_versions_skipped: int = 0
    source_unavailable: int = 0
    skipped_date_targets: int = 0
    warnings: list[str] | None = None

    def add_warning(self, message: str) -> None:
        if self.warnings is None:
            self.warnings = []
        self.warnings.append(message)


@dataclass
class PlanSummary:
    total_remote_files: int
    skipped_existing: int
    skipped_newer_exists: int
    skipped_lower_version_policy: int
    need_download: int
    need_update: int
    unknown_version_warnings: int
    total_download_bytes: int | None
    tasks_with_alternate: int


@dataclass
class DownloadResult:
    status: str
    file_name: str
    user_path: str
    source: str
    bytes_written: int = 0
    downloaded: int = 0
    skipped: int = 0
    failed: int = 0
    replaced: int = 0
    removed_lower: int = 0
    switched_source: int = 0
    duration_seconds: float = 0.0
    message: str = ""


@dataclass
class DownloadRunSummary:
    total: int = 0
    downloaded: int = 0
    skipped: int = 0
    failed: int = 0
    replaced: int = 0
    removed_lower: int = 0
    switched_source: int = 0
    bytes_written: int = 0
    failures: list[DownloadResult] = field(default_factory=list)

    def add(self, other: "DownloadRunSummary") -> None:
        self.total += other.total
        self.downloaded += other.downloaded
        self.skipped += other.skipped
        self.failed += other.failed
        self.replaced += other.replaced
        self.removed_lower += other.removed_lower
        self.switched_source += other.switched_source
        self.bytes_written += other.bytes_written
        self.failures.extend(other.failures)


def now_text() -> str:
    return datetime.now().strftime("%H:%M:%S")


def human_bytes(value: int | float | None) -> str:
    if value is None:
        return "未知"
    amount = float(value)
    for unit in ("B", "KB", "MB", "GB", "TB", "PB"):
        if abs(amount) < 1024.0:
            return f"{amount:.1f} {unit}"
        amount /= 1024.0
    return f"{amount:.1f} EB"


def normalize_key(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", value.lower())


def is_year_key(value: object) -> bool:
    return isinstance(value, str) and re.fullmatch(r"\d{4}", value) is not None


def is_month_key(value: object) -> bool:
    return isinstance(value, str) and re.fullmatch(r"0[1-9]|1[0-2]", value) is not None


def split_target_date(parts: tuple[str, ...]) -> tuple[tuple[str, ...], str | None, str | None]:
    if len(parts) >= 2 and is_year_key(parts[-2]) and is_month_key(parts[-1]):
        return parts[:-2], parts[-2], parts[-1]
    if parts and is_year_key(parts[-1]):
        return parts[:-1], parts[-1], None
    return parts, None, None


def parse_version(filename: str) -> tuple[str | None, tuple[int, ...] | None]:
    match = VERSION_RE.search(filename)
    if not match:
        return None, None
    text = match.group("version")
    return text, tuple(int(part) for part in re.split(r"[._]", text))


def strip_data_suffix(filename: str) -> str:
    lower = filename.lower()
    for suffix in ALLOWED_FILE_SUFFIXES:
        if lower.endswith(suffix):
            return filename[: -len(suffix)]
    return Path(filename).stem


def logical_base_name(filename: str) -> str:
    stem = strip_data_suffix(filename)
    return VERSION_RE.sub("", stem)


def compare_versions(left: tuple[int, ...], right: tuple[int, ...]) -> int:
    size = max(len(left), len(right))
    for index in range(size):
        lval = left[index] if index < len(left) else 0
        rval = right[index] if index < len(right) else 0
        if lval > rval:
            return 1
        if lval < rval:
            return -1
    return 0


def infer_year_month(filename: str, rel_parts: Iterable[str], fallback_year: str | None,
                     fallback_month: str | None) -> tuple[str | None, str | None]:
    match = DATE_RE.search(filename)
    if match:
        return match.group(1), match.group(2)

    rel = tuple(rel_parts)
    for index, part in enumerate(rel):
        if is_year_key(part):
            month = None
            if index + 1 < len(rel) and is_month_key(rel[index + 1]):
                month = rel[index + 1]
            return part, month
    return fallback_year, fallback_month


def file_date_from_name(filename: str) -> date | None:
    match = DATE_RE.search(filename)
    if not match:
        return None
    try:
        return date(int(match.group(1)), int(match.group(2)), int(match.group(3)))
    except ValueError:
        return None


def target_date_bounds(target: UserTarget) -> tuple[date | None, date | None]:
    start = target.start_date
    end = target.end_date
    if target.year is not None:
        year = int(target.year)
        if target.month is not None:
            month = int(target.month)
            range_start = date(year, month, 1)
            if month == 12:
                range_end = date(year, 12, 31)
            else:
                range_end = date(year, month + 1, 1) - timedelta(days=1)
        else:
            range_start = date(year, 1, 1)
            range_end = date(year, 12, 31)
        start = max(start, range_start) if start is not None else range_start
        end = min(end, range_end) if end is not None else range_end
    return start, end


def parse_size_text(value: str) -> int | None:
    match = re.fullmatch(r"(?P<num>\d+(?:\.\d+)?)(?P<unit>[KMGTP]?)", value.strip(), re.IGNORECASE)
    if not match:
        return None
    number = float(match.group("num"))
    units = {"": 1, "K": 1024, "M": 1024**2, "G": 1024**3, "T": 1024**4, "P": 1024**5}
    return int(number * units[match.group("unit").upper()])


def parse_size_from_listing_line(line: str, href: str) -> int | None:
    if href not in line:
        return None
    text = html.unescape(re.sub(r"<[^>]+>", " ", line))
    tokens = text.split()
    for token in reversed(tokens):
        parsed = parse_size_text(token)
        if parsed is not None:
            return parsed
    return None


def validate_options(raw: dict) -> Options:
    if not isinstance(raw, dict):
        raise ConfigError("DOWNLOAD_OPTIONS 必须是 dict。")

    required = {
        "download_dir",
        "source_priority",
        "max_concurrent",
        "max_retries",
        "timeout_seconds",
        "confirm_before_download",
        "resume",
        "overwrite_lower_version",
        "progress",
        "cache_remote_listing",
        "source_failover_threshold",
    }
    missing = sorted(required - set(raw))
    if missing:
        raise ConfigError(f"DOWNLOAD_OPTIONS 缺少字段: {', '.join(missing)}")

    source_priority = raw["source_priority"]
    if not isinstance(source_priority, (list, tuple)) or not source_priority:
        raise ConfigError("source_priority 必须是非空 list，例如 ['cdaweb', 'official']。")
    source_priority = tuple(str(item).lower() for item in source_priority)
    invalid_sources = [item for item in source_priority if item not in {"cdaweb", "official"}]
    if invalid_sources:
        raise ConfigError(f"source_priority 包含不支持的数据源: {invalid_sources}")

    max_concurrent = int(raw["max_concurrent"])
    if max_concurrent < 1:
        raise ConfigError("max_concurrent 必须 >= 1。")
    was_limited = max_concurrent > MAX_CONCURRENT_LIMIT
    configured = max_concurrent
    if was_limited:
        max_concurrent = MAX_CONCURRENT_LIMIT

    max_retries = int(raw["max_retries"])
    timeout_seconds = int(raw["timeout_seconds"])
    failover_threshold = int(raw["source_failover_threshold"])
    if max_retries < 1:
        raise ConfigError("max_retries 必须 >= 1。")
    if timeout_seconds < 1:
        raise ConfigError("timeout_seconds 必须 >= 1。")
    if failover_threshold < 1:
        raise ConfigError("source_failover_threshold 必须 >= 1。")

    return Options(
        download_dir=Path(raw["download_dir"]).expanduser(),
        source_priority=source_priority,
        max_concurrent=max_concurrent,
        max_retries=max_retries,
        timeout_seconds=timeout_seconds,
        confirm_before_download=bool(raw["confirm_before_download"]),
        resume=bool(raw["resume"]),
        overwrite_lower_version=bool(raw["overwrite_lower_version"]),
        progress=bool(raw["progress"]),
        cache_remote_listing=bool(raw["cache_remote_listing"]),
        source_failover_threshold=failover_threshold,
        max_concurrent_was_limited=was_limited,
        configured_max_concurrent=configured,
    )


def require_text(raw: dict, field: str) -> str:
    value = raw.get(field)
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"DOWNLOAD_REQUEST['{field}'] 必须是非空字符串。")
    return value.strip()


def normalize_spacecraft(value: object) -> tuple[str, ...]:
    if isinstance(value, str):
        spacecraft = value.strip()
        if not spacecraft:
            raise ConfigError("DOWNLOAD_REQUEST['spacecraft'] 不能为空。")
        return (spacecraft,)
    if isinstance(value, (list, tuple)):
        if not value:
            raise ConfigError("DOWNLOAD_REQUEST['spacecraft'] 列表不能为空。")
        spacecrafts: list[str] = []
        for item in value:
            if not isinstance(item, str) or not item.strip():
                raise ConfigError("DOWNLOAD_REQUEST['spacecraft'] 列表内必须都是非空字符串。")
            spacecrafts.append(item.strip())
        return tuple(spacecrafts)
    raise ConfigError("DOWNLOAD_REQUEST['spacecraft'] 必须是字符串，或字符串列表。")


def parse_config_date(value: object, field: str) -> date:
    if not isinstance(value, str):
        raise ConfigError(f"{field} 必须是 'YYYY-MM-DD' 字符串。")
    try:
        return datetime.strptime(value, "%Y-%m-%d").date()
    except ValueError as exc:
        raise ConfigError(f"{field} 日期格式错误，应为 'YYYY-MM-DD': {value!r}") from exc


def parse_time_range(value: object) -> tuple[date, date]:
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        raise ConfigError("DOWNLOAD_REQUEST['time_range'] 必须写成 ('YYYY-MM-DD', 'YYYY-MM-DD')。")
    start = parse_config_date(value[0], "DOWNLOAD_REQUEST['time_range'][0]")
    end = parse_config_date(value[1], "DOWNLOAD_REQUEST['time_range'][1]")
    if start > end:
        raise ConfigError("DOWNLOAD_REQUEST['time_range'] 开始日期不能晚于结束日期。")
    return start, end


def month_targets(start: date, end: date) -> list[tuple[str, str]]:
    cursor = date(start.year, start.month, 1)
    last = date(end.year, end.month, 1)
    months: list[tuple[str, str]] = []
    while cursor <= last:
        months.append((f"{cursor.year:04d}", f"{cursor.month:02d}"))
        if cursor.month == 12:
            cursor = date(cursor.year + 1, 1, 1)
        else:
            cursor = date(cursor.year, cursor.month + 1, 1)
    return months


def expand_time_range(start: date, end: date) -> list[tuple[str, str | None]]:
    return list(month_targets(start, end))


def month_bounds(year: str, month: str | None) -> tuple[date, date]:
    year_int = int(year)
    if month is None:
        return date(year_int, 1, 1), date(year_int, 12, 31)
    month_int = int(month)
    start = date(year_int, month_int, 1)
    if month_int == 12:
        end = date(year_int, 12, 31)
    else:
        end = date(year_int, month_int + 1, 1) - timedelta(days=1)
    return start, end


def clipped_target_dates(start: date, end: date, year: str, month: str | None) -> tuple[date, date]:
    target_start, target_end = month_bounds(year, month)
    return max(start, target_start), min(end, target_end)


def validate_data_tree(tree: object) -> list[tuple[str, ...]]:
    if not isinstance(tree, dict):
        raise ConfigError("DOWNLOAD_REQUEST['data_tree'] 必须是 dict。")
    if not tree:
        raise ConfigError("DOWNLOAD_REQUEST['data_tree'] 为空，没有下载产品。")

    paths: list[tuple[str, ...]] = []

    def walk(node: object, parts: list[str]) -> None:
        if not isinstance(node, dict):
            raise ConfigError(f"data_tree 中 {'/'.join(parts) or '<root>'} 的值必须是 dict，叶子节点请写 {{}}。")
        if not node:
            if not parts:
                raise ConfigError("DOWNLOAD_REQUEST['data_tree'] 不能只有空根节点。")
            paths.append(tuple(parts))
            return

        for key, child in node.items():
            if not isinstance(key, str) or not key.strip():
                raise ConfigError(f"data_tree 中出现非空字符串以外的 key: {key!r}")
            clean_key = key.strip()
            if is_year_key(clean_key) or is_month_key(clean_key) or clean_key.isdigit():
                raise ConfigError(
                    f"data_tree 中不再写年份/月: {clean_key!r}；请把时间写到 DOWNLOAD_REQUEST['time_range']。"
                )
            walk(child, parts + [clean_key])

    walk(tree, [])
    return paths


def validate_and_expand_request(request: dict) -> list[UserTarget]:
    if not isinstance(request, dict):
        raise ConfigError("DOWNLOAD_REQUEST 必须是 dict。")

    required = {"mission", "spacecraft", "instrument", "time_range", "data_tree"}
    missing = sorted(required - set(request))
    if missing:
        raise ConfigError(f"DOWNLOAD_REQUEST 缺少字段: {', '.join(missing)}")

    mission = require_text(request, "mission")
    spacecrafts = normalize_spacecraft(request["spacecraft"])
    instrument = require_text(request, "instrument")
    start, end = parse_time_range(request["time_range"])
    product_paths = validate_data_tree(request["data_tree"])
    date_parts = expand_time_range(start, end)

    targets: list[UserTarget] = []
    for spacecraft in spacecrafts:
        for product_path in product_paths:
            for year, month in date_parts:
                parts = (mission, spacecraft, instrument, *product_path, year)
                if month is not None:
                    parts = (*parts, month)
                target_start, target_end = clipped_target_dates(start, end, year, month)
                targets.append(UserTarget(parts, "/".join(parts), year, month, target_start, target_end))
    return targets


def setup_logger() -> tuple[logging.Logger, Path]:
    log_path = Path.cwd() / f"download_{datetime.now():%Y%m%d_%H%M%S}.log"
    logger = logging.getLogger("science_downloader")
    logger.setLevel(logging.INFO)
    logger.handlers.clear()
    logger.propagate = False
    handler = logging.FileHandler(log_path, mode="a", encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    logger.addHandler(handler)
    return logger, log_path


class Console:
    def __init__(self) -> None:
        self._lock = threading.Lock()

    def print(self, message: str = "", *, file=None) -> None:
        with self._lock:
            print(message, file=file or sys.stdout, flush=True)


def source_label(source: str) -> str:
    if source == "cdaweb":
        return "CDAWeb"
    if source == "official":
        return "official"
    return source


def short_message(message: object, limit: int = 180) -> str:
    text = " ".join(str(message).split())
    if len(text) <= limit:
        return text
    return text[: limit - 3] + "..."


def target_label(target: UserTarget) -> str:
    if target.year and target.month:
        return f"{target.year}-{target.month}  {target.user_path}"
    if target.year:
        return f"{target.year}  {target.user_path}"
    return target.user_path


class HttpDirectoryAdapter:
    source = "base"

    def __init__(self, options: Options, stats: ResolveStats, logger: logging.Logger) -> None:
        self.options = options
        self.stats = stats
        self.logger = logger
        self._cache: dict[str, tuple[DirectoryEntry, ...]] = {}

    def request(self, url: str) -> urllib.request.Request:
        return urllib.request.Request(url, headers={"User-Agent": USER_AGENT})

    def fetch_text(self, url: str) -> str:
        try:
            with urllib.request.urlopen(self.request(url), timeout=self.options.timeout_seconds) as response:
                return response.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                raise ResolveError(f"远程目录不存在: {url}") from exc
            raise SourceUnavailable(f"{self.source} 目录读取失败 HTTP {exc.code}: {url}") from exc
        except (urllib.error.URLError, TimeoutError, socket.timeout) as exc:
            raise SourceUnavailable(f"{self.source} 目录读取超时或网络失败: {url}: {exc}") from exc

    def list_entries(self, url: str) -> tuple[DirectoryEntry, ...]:
        if self.options.cache_remote_listing and url in self._cache:
            return self._cache[url]

        text = self.fetch_text(url)
        self.stats.remote_dirs += 1
        entries: list[DirectoryEntry] = []
        lines = text.splitlines()
        current_url = url if url.endswith("/") else url + "/"
        for raw_href in HREF_RE.findall(text):
            href = html.unescape(urllib.parse.unquote(raw_href.strip()))
            if not href or href.startswith("?") or href.startswith("#"):
                continue
            if href in {"../", "./", "/"}:
                continue
            absolute = urllib.parse.urljoin(url, raw_href)
            if not absolute.startswith(current_url) or absolute.rstrip("/") == current_url.rstrip("/"):
                continue
            parsed_name = urllib.parse.unquote(urllib.parse.urlparse(absolute).path.rstrip("/").rsplit("/", 1)[-1])
            if not parsed_name:
                continue
            is_dir = raw_href.endswith("/")
            if not is_dir and not parsed_name.lower().endswith(ALLOWED_FILE_SUFFIXES):
                continue
            size = None
            if not is_dir:
                for line in lines:
                    size = parse_size_from_listing_line(line, raw_href)
                    if size is not None:
                        break
            entries.append(DirectoryEntry(parsed_name, absolute if not is_dir else absolute.rstrip("/") + "/", is_dir, size))

        # 部分目录页会重复列出链接；按 URL 去重。
        deduped = {entry.url: entry for entry in entries}
        result = tuple(sorted(deduped.values(), key=lambda item: (not item.is_dir, item.name.lower())))
        if self.options.cache_remote_listing:
            self._cache[url] = result
        time.sleep(random.uniform(0.05, 0.15))
        return result

    def list_dirs(self, url: str) -> list[DirectoryEntry]:
        return [entry for entry in self.list_entries(url) if entry.is_dir]

    def list_files(self, url: str) -> list[DirectoryEntry]:
        return [entry for entry in self.list_entries(url) if not entry.is_dir]

    def match_dir(self, url: str, key: str, user_path: str) -> DirectoryEntry:
        dirs = self.list_dirs(url)
        exact = [entry for entry in dirs if entry.name.lower() == key.lower()]
        if not exact:
            key_norm = normalize_key(key)
            exact = [entry for entry in dirs if normalize_key(entry.name) == key_norm]
        matches = exact
        if not matches:
            key_norm = normalize_key(key)
            matches = [entry for entry in dirs if key_norm in normalize_key(entry.name)]
        if not matches:
            available = ", ".join(entry.name for entry in dirs[:20]) or "无子目录"
            raise ResolveError(
                f"目标路径匹配不到远程目录:\n"
                f"用户配置路径: {user_path}\n"
                f"当前远程目录: {url}\n"
                f"待匹配层级: {key}\n"
                f"可用候选: {available}"
            )
        if len(matches) > 1:
            candidates = "\n".join(f"{index}. {entry.url}" for index, entry in enumerate(matches, 1))
            raise AmbiguityError(
                f"目标路径存在歧义:\n"
                f"用户配置路径: {user_path}\n"
                f"当前远程目录: {url}\n"
                f"待匹配层级: {key}\n"
                f"远程匹配到多个候选路径:\n{candidates}\n"
                f"请把 DOWNLOAD_REQUEST['data_tree'] 写得更具体，直到每一层只能匹配一个远程目录。"
            )
        return matches[0]


class GenericHttpSourceAdapter(HttpDirectoryAdapter):
    root_url = ""

    def target_path_parts(self, target: UserTarget) -> tuple[str, ...]:
        return target.parts[1:]

    def mission_root(self, mission: str) -> str:
        raise NotImplementedError

    def local_rel_parts(self, mission: str, rel_parts: tuple[str, ...]) -> tuple[str, ...]:
        return (mission, *rel_parts)

    def resolve_target(self, target: UserTarget) -> list[RemoteFile]:
        mission = target.parts[0].lower()
        prefix_parts, year, month = split_target_date(self.target_path_parts(target))
        current_url = self.mission_root(mission)
        rel_parts: list[str] = []

        for key in prefix_parts:
            matched = self.match_dir(current_url, key, target.user_path)
            rel_parts.append(matched.name)
            current_url = matched.url

        if year is None:
            files = self.collect_files_recursive(current_url, mission, tuple(rel_parts), target, None, None)
            if not files:
                raise ResolveError(f"{self.source} 没有找到可下载文件: {target.user_path}")
            return files

        try:
            year_entry = self.match_dir(current_url, year, target.user_path)
        except AmbiguityError:
            raise
        except ResolveError as exc:
            raise DateTargetUnavailable(
                f"{self.source} 没有请求年份 {year} 的远程目录: {target.user_path}"
            ) from exc
        rel_parts.append(year_entry.name)
        year_url = year_entry.url

        if month is not None:
            dirs = self.list_dirs(year_url)
            month_dirs = [entry for entry in dirs if entry.name == month]
            if month_dirs:
                rel_month = [*rel_parts, month_dirs[0].name]
                files = self.collect_files_recursive(year_url + month_dirs[0].name + "/", mission, tuple(rel_month), target, year, month)
                if not files:
                    raise DateTargetUnavailable(f"{self.source} 请求月份没有可下载文件: {target.user_path}")
                return files

            direct_files = self.list_files(year_url)
            if direct_files:
                message = f"远程目录没有月份层级，已按年份 {year} 下载: {target.user_path}"
                self.stats.add_warning(message)
                self.logger.warning(message)
                files = self.collect_files_recursive(year_url, mission, tuple(rel_parts), target, year, None)
                if not files:
                    raise DateTargetUnavailable(f"{self.source} 请求月份没有匹配到文件日期: {target.user_path}")
                return files

            available = ", ".join(entry.name for entry in dirs[:20]) or "无子目录"
            raise DateTargetUnavailable(
                f"远程月份目录不存在:\n用户配置路径: {target.user_path}\n"
                f"年份目录: {year_url}\n待匹配月份: {month}\n可用候选: {available}"
            )

        # 用户只写到年份：远程有月份目录就下载全年月份，否则下载年目录下文件。
        dirs = self.list_dirs(year_url)
        month_dirs = [entry for entry in dirs if is_month_key(entry.name)]
        if month_dirs:
            files: list[RemoteFile] = []
            for entry in month_dirs:
                files.extend(self.collect_files_recursive(entry.url, mission, tuple([*rel_parts, entry.name]), target, year, entry.name))
            if not files:
                raise DateTargetUnavailable(f"{self.source} 请求年份没有可下载文件: {target.user_path}")
            return files

        files = self.collect_files_recursive(year_url, mission, tuple(rel_parts), target, year, None)
        if not files:
            raise DateTargetUnavailable(f"{self.source} 请求年份没有可下载文件: {target.user_path}")
        return files

    def collect_files_recursive(
        self,
        url: str,
        mission: str,
        rel_parts: tuple[str, ...],
        target: UserTarget,
        fallback_year: str | None,
        fallback_month: str | None,
    ) -> list[RemoteFile]:
        entries = self.list_entries(url)
        files: list[RemoteFile] = []

        for entry in entries:
            if entry.is_dir:
                files.extend(
                    self.collect_files_recursive(
                        entry.url,
                        mission,
                        (*rel_parts, entry.name),
                        target,
                        fallback_year,
                        fallback_month,
                    )
                )
                continue

            file_day = file_date_from_name(entry.name)
            if (
                file_day is not None
                and target.start_date is not None
                and target.end_date is not None
                and not (target.start_date <= file_day <= target.end_date)
            ):
                continue

            year, month = infer_year_month(entry.name, rel_parts, fallback_year, fallback_month)
            version_text, version = parse_version(entry.name)
            local_parts = self.local_rel_parts(mission, rel_parts)
            local_rel_path = Path(*local_parts) / entry.name
            logical_key = (*local_parts, logical_base_name(entry.name))
            spacecraft = next((part for part in target.parts if re.fullmatch(r"(?:mms|c)\d+", part.lower())), None)
            files.append(
                RemoteFile(
                    source=self.source,
                    mission=mission,
                    spacecraft=spacecraft,
                    user_path=target.user_path,
                    resolved_remote_dir=url,
                    remote_url=entry.url,
                    local_rel_path=local_rel_path,
                    file_name=entry.name,
                    year=year,
                    month=month,
                    version_text=version_text,
                    version=version,
                    size=entry.size,
                    logical_key=logical_key,
                )
            )

        return files


class CdawebSourceAdapter(GenericHttpSourceAdapter):
    source = "cdaweb"
    root_url = "https://cdaweb.gsfc.nasa.gov/pub/data"

    def mission_root(self, mission: str) -> str:
        return f"{self.root_url.rstrip('/')}/{mission}/"


class MmsOfficialSourceAdapter(GenericHttpSourceAdapter):
    source = "official"
    root_url = "https://lasp.colorado.edu/mms/sdc/public/data"

    def mission_root(self, mission: str) -> str:
        if mission != "mms":
            raise SourceUnavailable("MMS official 适配器只支持 mms。")
        return f"{self.root_url.rstrip('/')}/"


CSA_PRODUCT_MAP = {
    ("efw", "efield_3dvect_spinreso_l3_inertialframe"): "CP_EFW_L3_E3D_INERT",
    ("efw", "driftvelo_3dvect_spinreso_l3_inertialframe"): "CP_EFW_L3_V3D_INERT",
}


def csa_time_text(value: str) -> str:
    match = re.match(r"(\d{4}-\d{2}-\d{2})T(\d{2}:\d{2}:\d{2})", value)
    if match:
        return f"{match.group(1)}T{match.group(2)}.000Z"
    return value


def csa_download_url(dataset_id: str, start_time: str, end_time: str) -> str:
    query = urllib.parse.urlencode({
        "DATASET_ID": dataset_id,
        "retrieval_type": "PRODUCT",
        "retrieval_access": "DIRECT",
        "START_DATE": csa_time_text(start_time),
        "END_DATE": csa_time_text(end_time),
    })
    return f"https://csa.esac.esa.int/csa-sl-tap/data?{query}"


def csa_archive_name(file_name: str) -> str:
    return f"{strip_data_suffix(file_name)}.tgz"


class EsaCsaSourceAdapter:
    source = "official"
    tap_url = "https://csa.esac.esa.int/csa-sl-tap/tap/sync"

    def __init__(self, options: Options, stats: ResolveStats, logger: logging.Logger) -> None:
        self.options = options
        self.stats = stats
        self.logger = logger

    def dataset_id_for(self, spacecraft: str, instrument: str, product_parts: tuple[str, ...]) -> str:
        if not re.fullmatch(r"c[1-4]", spacecraft.lower()):
            raise SourceUnavailable(f"CSA official 只支持 Cluster C1-C4，当前是 {spacecraft!r}。")
        product_key = "/".join(product_parts).lower()
        suffix = CSA_PRODUCT_MAP.get((instrument.lower(), product_key))
        if suffix is None:
            raise SourceUnavailable(f"CSA official 尚未配置产品映射: {instrument}/{'/'.join(product_parts)}")
        return f"{spacecraft.upper()}_{suffix}"

    def fetch_csv(self, query: str) -> list[dict[str, str]]:
        url = f"{self.tap_url}?{urllib.parse.urlencode({'REQUEST': 'doQuery', 'LANG': 'ADQL', 'FORMAT': 'csv', 'QUERY': query})}"
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": USER_AGENT}),
                                        timeout=self.options.timeout_seconds) as response:
                text = response.read().decode("utf-8", errors="replace")
        except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, socket.timeout) as exc:
            raise SourceUnavailable(f"CSA TAP 查询失败: {exc}") from exc
        if text.lstrip().startswith("<"):
            raise SourceUnavailable(f"CSA TAP 返回非 CSV 响应: {text[:160]}")
        return list(csv.DictReader(io.StringIO(text)))

    def resolve_target(self, target: UserTarget) -> list[RemoteFile]:
        mission = target.parts[0].lower()
        if mission != "cluster":
            raise SourceUnavailable("ESA CSA official 适配器只支持 cluster。")

        path_parts, _year, _month = split_target_date(target.parts[1:])
        if len(path_parts) < 3:
            raise ResolveError(f"CSA official 目标路径层级不足: {target.user_path}")
        spacecraft = path_parts[0]
        instrument = path_parts[1]
        product_parts = path_parts[2:]
        dataset_id = self.dataset_id_for(spacecraft, instrument, product_parts)
        start, end = target_date_bounds(target)
        if start is None or end is None:
            raise ResolveError(f"CSA official 需要明确的下载日期范围: {target.user_path}")

        query = (
            "SELECT file_oid,dataset_id,file_name,file_path,file_size,file_start_date,file_end_date,logical_file_id "
            "FROM csa.file "
            f"WHERE dataset_id='{dataset_id}' "
            f"AND file_start_date <= '{end:%Y-%m-%d}T23:59:59' "
            f"AND file_end_date >= '{start:%Y-%m-%d}T00:00:00' "
            "ORDER BY file_start_date,file_name"
        )
        rows = self.fetch_csv(query)
        self.stats.remote_dirs += 1
        files: list[RemoteFile] = []
        local_parts = (mission, *path_parts, *(part for part in (target.year, target.month) if part is not None))

        for row in rows:
            original_name = row.get("file_name", "").strip()
            file_start = row.get("file_start_date", "").strip()
            file_end = row.get("file_end_date", "").strip()
            if not original_name or not file_start or not file_end:
                continue
            archive_name = csa_archive_name(original_name)
            version_text, version = parse_version(archive_name)
            logical_key = (*local_parts, logical_base_name(original_name))
            files.append(
                RemoteFile(
                    source=self.source,
                    mission=mission,
                    spacecraft=spacecraft,
                    user_path=target.user_path,
                    resolved_remote_dir=self.tap_url,
                    remote_url=csa_download_url(dataset_id, file_start, file_end),
                    local_rel_path=Path(*local_parts) / archive_name,
                    file_name=archive_name,
                    year=target.year,
                    month=target.month,
                    version_text=version_text,
                    version=version,
                    size=None,
                    logical_key=logical_key,
                )
            )
        if not files:
            raise DateTargetUnavailable(f"CSA official 请求时间没有可下载文件: {target.user_path}")
        return files


def adapter_for(source: str, mission: str, options: Options, stats: ResolveStats,
                logger: logging.Logger):
    if source == "cdaweb":
        return CdawebSourceAdapter(options, stats, logger)
    if source == "official" and mission == "mms":
        return MmsOfficialSourceAdapter(options, stats, logger)
    if source == "official" and mission == "cluster":
        return EsaCsaSourceAdapter(options, stats, logger)
    raise SourceUnavailable(f"不支持的数据源/mission 组合: {source}/{mission}")


def select_latest_remote(files: list[RemoteFile], stats: ResolveStats) -> list[RemoteFile]:
    selected: dict[tuple[str, ...], RemoteFile] = {}
    passthrough: list[RemoteFile] = []
    for item in files:
        if item.version is None:
            passthrough.append(item)
            continue
        current = selected.get(item.logical_key)
        if current is None:
            selected[item.logical_key] = item
            continue
        if current.version is None or compare_versions(item.version, current.version) > 0:
            stats.remote_lower_versions_skipped += 1
            selected[item.logical_key] = item
        else:
            stats.remote_lower_versions_skipped += 1
    return sorted([*passthrough, *selected.values()], key=lambda item: str(item.local_rel_path))


def resolve_targets(
    targets: list[UserTarget],
    options: Options,
    logger: logging.Logger,
    console: Console | None = None,
    progress_start: int = 1,
    progress_total: int | None = None,
) -> tuple[list[RemoteFile], ResolveStats]:
    stats = ResolveStats()
    resolved: list[RemoteFile] = []
    total_targets = progress_total if progress_total is not None else len(targets)

    for local_index, target in enumerate(targets, 1):
        display_index = progress_start + local_index - 1
        prefix = f"[读取 {display_index}/{total_targets}] {target_label(target)}"
        mission = target.parts[0].lower()
        primary_files: list[RemoteFile] | None = None
        primary_source: str | None = None
        date_errors: list[str] = []
        resolve_errors: list[str] = []
        errors: list[str] = []

        # 先按 source_priority 找主数据源。默认顺序是 CDAWeb -> official。
        for source_index, source in enumerate(options.source_priority):
            if console is not None:
                console.print(f"{prefix}  尝试 {source_label(source)}...")
            try:
                adapter = adapter_for(source, mission, options, stats, logger)
                files = select_latest_remote(adapter.resolve_target(target), stats)
            except AmbiguityError:
                raise
            except DateTargetUnavailable as exc:
                date_errors.append(f"{source}: {exc}")
                errors.append(f"{source}: {exc}")
                if console is not None:
                    console.print(f"{prefix}  {source_label(source)} 无该时间数据: {short_message(exc)}")
                logger.warning("date target unavailable for %s via %s: %s", target.user_path, source, exc)
                continue
            except SourceUnavailable as exc:
                stats.source_unavailable += 1
                errors.append(f"{source}: {exc}")
                next_sources = options.source_priority[source_index + 1 :]
                fallback = "，改用 official" if source == "cdaweb" and "official" in next_sources else ""
                if console is not None:
                    console.print(f"{prefix}  {source_label(source)} 读取失败{fallback}: {short_message(exc)}")
                logger.warning("source unavailable for %s: %s", target.user_path, exc)
                continue
            except ResolveError as exc:
                resolve_errors.append(f"{source}: {exc}")
                errors.append(f"{source}: {exc}")
                if console is not None:
                    console.print(f"{prefix}  {source_label(source)} 路径解析失败: {short_message(exc)}")
                logger.warning("resolve failed for %s: %s", target.user_path, exc)
                continue

            if files:
                if console is not None:
                    console.print(f"{prefix}  {source_label(source)} 解析到 {len(files)} 个远程文件")
                primary_files = files
                primary_source = source
                break

        if primary_files is None or primary_source is None:
            if date_errors and not resolve_errors:
                stats.skipped_date_targets += 1
                message = f"请求时间超出远程实际可用范围，已跳过: {target.user_path}"
                if stats.skipped_date_targets <= 5:
                    stats.add_warning(message)
                if console is not None:
                    console.print(f"{prefix}  请求时间无可用数据，跳过")
                logger.warning("%s; %s", message, " | ".join(date_errors))
                continue
            details = "\n".join(errors)
            raise ResolveError(f"所有数据源都无法解析目标路径: {target.user_path}\n{details}")

        # 主数据源解析成功后，再解析后续数据源作为下载阶段备用 URL。
        priority_after_primary = options.source_priority[options.source_priority.index(primary_source) + 1 :]
        alternate_by_key: dict[tuple[str, ...], list[AlternateUrl]] = {}
        for source in priority_after_primary:
            if console is not None:
                console.print(f"{prefix}  读取备用 {source_label(source)}...")
            try:
                adapter = adapter_for(source, mission, options, stats, logger)
                alternate_files = select_latest_remote(adapter.resolve_target(target), stats)
            except (ResolveError, SourceUnavailable) as exc:
                stats.source_unavailable += 1
                if console is not None:
                    console.print(f"{prefix}  备用 {source_label(source)} 不可用: {short_message(exc)}")
                logger.warning("alternate source unavailable for %s via %s: %s", target.user_path, source, exc)
                continue
            if console is not None:
                console.print(f"{prefix}  备用 {source_label(source)} 解析到 {len(alternate_files)} 个远程文件")
            for item in alternate_files:
                alternate_by_key.setdefault(item.logical_key, []).append(
                    AlternateUrl(item.source, item.remote_url, item.size, item.local_rel_path, item.file_name)
                )

        for item in primary_files:
            resolved.append(replace(item, alternate_urls=tuple(alternate_by_key.get(item.logical_key, ()))))

    stats.remote_files = len(resolved)
    return resolved, stats


def local_file_from_path(download_dir: Path, path: Path) -> LocalFile | None:
    if path.name.endswith((".part", ".tmp")):
        return None
    lower = path.name.lower()
    if not lower.endswith(ALLOWED_FILE_SUFFIXES):
        return None
    try:
        rel_path = path.relative_to(download_dir)
    except ValueError:
        rel_path = path
    version_text, version = parse_version(path.name)
    logical_key = (*rel_path.parent.parts, logical_base_name(path.name))
    try:
        size = path.stat().st_size
    except OSError:
        return None
    return LocalFile(path, rel_path, path.name, version_text, version, size, logical_key)


def build_local_index(remote_files: list[RemoteFile], download_dir: Path) -> dict[tuple[str, ...], list[LocalFile]]:
    index: dict[tuple[str, ...], list[LocalFile]] = {}
    dirs = {download_dir / item.local_rel_path.parent for item in remote_files}
    for directory in dirs:
        if not directory.is_dir():
            continue
        for path in directory.iterdir():
            if not path.is_file():
                continue
            local_file = local_file_from_path(download_dir, path)
            if local_file is None:
                continue
            index.setdefault(local_file.logical_key, []).append(local_file)
    return index


def size_matches(local: LocalFile | Path, expected: int | None) -> bool:
    if expected is None:
        return True
    try:
        size = local.size if isinstance(local, LocalFile) else local.stat().st_size
    except OSError:
        return False
    return size == expected


def build_tasks(remote_files: list[RemoteFile], options: Options) -> tuple[list[DownloadTask], PlanSummary]:
    local_index = build_local_index(remote_files, options.download_dir)
    tasks: list[DownloadTask] = []
    skipped_existing = skipped_newer = skipped_policy = need_download = need_update = unknown_warnings = 0
    total_bytes = 0
    missing_size = False
    tasks_with_alternate = 0

    for remote in remote_files:
        local_path = options.download_dir / remote.local_rel_path
        temp_path = local_path.with_name(local_path.name + ".part")
        local_versions = tuple(local_index.get(remote.logical_key, ()))
        action = "download"
        reason = ""
        replace_candidates: tuple[LocalFile, ...] = ()

        if remote.version is None:
            exact = local_file_from_path(options.download_dir, local_path) if local_path.exists() else None
            if exact is not None and size_matches(exact, remote.size):
                action = "skip"
                reason = "已存在同名完整文件"
                skipped_existing += 1
            else:
                if local_versions:
                    unknown_warnings += 1
                need_download += 1
        else:
            newer = [
                item for item in local_versions
                if item.version is not None and compare_versions(item.version, remote.version) > 0 and size_matches(item, None)
            ]
            same = [
                item for item in local_versions
                if item.version is not None and compare_versions(item.version, remote.version) == 0 and size_matches(item, remote.size)
            ]
            older = [
                item for item in local_versions
                if item.version is not None and compare_versions(item.version, remote.version) < 0
            ]

            if newer:
                action = "skip"
                reason = "本地已有更高版本"
                skipped_newer += 1
                replace_candidates = tuple(older) if options.overwrite_lower_version else ()
            elif same:
                action = "skip"
                reason = "本地已有同版本完整文件"
                skipped_existing += 1
                replace_candidates = tuple(older) if options.overwrite_lower_version else ()
            elif older and not options.overwrite_lower_version:
                action = "skip"
                reason = "本地只有低版本，但 overwrite_lower_version=False"
                skipped_policy += 1
            else:
                replace_candidates = tuple(older)
                need_download += 1
                if older:
                    need_update += 1

        if action == "download":
            if remote.alternate_urls:
                tasks_with_alternate += 1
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
                alternate_urls=remote.alternate_urls,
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
        tasks_with_alternate=tasks_with_alternate,
    )


def remove_lower_versions(files: tuple[LocalFile, ...], logger: logging.Logger) -> int:
    removed = 0
    seen: set[Path] = set()
    for item in files:
        if item.path in seen:
            continue
        seen.add(item.path)
        try:
            item.path.unlink()
            removed += 1
            logger.info("removed lower version: %s", item.path)
        except FileNotFoundError:
            pass
        except OSError as exc:
            logger.warning("failed to remove lower version %s: %s", item.path, exc)
    return removed


class SourceHealth:
    def __init__(self, threshold: int) -> None:
        self.threshold = threshold
        self._lock = threading.Lock()
        self._failures: dict[str, int] = {}
        self._disabled: set[str] = set()

    def is_disabled(self, source: str) -> bool:
        with self._lock:
            return source in self._disabled

    def record_failure(self, source: str) -> bool:
        with self._lock:
            failures = self._failures.get(source, 0) + 1
            self._failures[source] = failures
            if failures >= self.threshold and source not in self._disabled:
                self._disabled.add(source)
                return True
            return False

    def record_success(self, source: str) -> None:
        with self._lock:
            if source not in self._disabled:
                self._failures[source] = 0


class ProgressState:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._active: dict[int, str] = {}

    def start(self, name: str) -> None:
        with self._lock:
            self._active[threading.get_ident()] = name

    def finish(self) -> None:
        with self._lock:
            self._active.pop(threading.get_ident(), None)

    def active_text(self, limit: int = 3) -> str:
        with self._lock:
            names = list(self._active.values())[:limit]
        return ", ".join(names) if names else "-"


def retry_wait(attempt: int, retry_after: str | None = None) -> float:
    if retry_after:
        try:
            return min(300.0, float(retry_after))
        except ValueError:
            pass
    return min(120.0, (2 ** attempt) + random.uniform(0.0, 1.0))


def is_retriable_http(code: int) -> bool:
    return code in {429, 500, 502, 503, 504}


def download_from_url(
    task: DownloadTask,
    url: str,
    expected_size: int | None,
    source: str,
    options: Options,
    console: Console,
    logger: logging.Logger,
    attempt_limit: int | None = None,
) -> int:
    task.local_path.parent.mkdir(parents=True, exist_ok=True)

    if task.local_path.exists() and size_matches(task.local_path, expected_size):
        return 0

    # 所有下载先写 .part；只有大小校验通过后才替换为最终文件。
    part_path = task.temp_path
    max_attempts = attempt_limit if attempt_limit is not None else options.max_retries
    for attempt in range(1, max_attempts + 1):
        resume_from = part_path.stat().st_size if options.resume and part_path.exists() else 0
        if expected_size is not None and resume_from > expected_size:
            resume_from = 0

        headers = {"User-Agent": USER_AGENT}
        if resume_from:
            headers["Range"] = f"bytes={resume_from}-"
        request = urllib.request.Request(url, headers=headers)
        mode = "ab" if resume_from else "wb"
        try:
            with urllib.request.urlopen(request, timeout=options.timeout_seconds) as response:
                status = response.getcode()
                if resume_from and status == 200:
                    mode = "wb"
                    resume_from = 0
                    console.print(f"[{now_text()}] 服务器不支持断点续传，重新下载  {task.file_name}")
                elif status not in (200, 206):
                    raise RuntimeError(f"HTTP {status}")

                content_type = response.headers.get("Content-Type", "").lower()
                if "text/html" in content_type:
                    preview = response.read(500).decode("utf-8", errors="replace")
                    raise RuntimeError(f"服务器返回 HTML，不是数据文件: {preview[:120]}")

                with part_path.open(mode) as handle:
                    for chunk in iter(lambda: response.read(CHUNK_SIZE), b""):
                        if not chunk:
                            break
                        handle.write(chunk)

            if expected_size is not None and part_path.stat().st_size != expected_size:
                raise RuntimeError(
                    f"大小校验失败: 本地 {part_path.stat().st_size} bytes, 远程 {expected_size} bytes"
                )

            part_path.replace(task.local_path)
            return task.local_path.stat().st_size

        except urllib.error.HTTPError as exc:
            message = f"HTTP {exc.code}"
            retriable = is_retriable_http(exc.code)
            wait = retry_wait(attempt, exc.headers.get("Retry-After") if exc.headers else None)
        except (urllib.error.URLError, TimeoutError, socket.timeout, ConnectionError) as exc:
            message = str(exc)
            retriable = True
            wait = retry_wait(attempt)
        except Exception as exc:
            message = str(exc)
            retriable = True
            wait = retry_wait(attempt)

        logger.warning("download failed source=%s attempt=%s file=%s error=%s", source, attempt, task.file_name, message)
        if attempt >= max_attempts or not retriable:
            raise RuntimeError(message)
        console.print(f"[{now_text()}] 重试 {attempt + 1}/{max_attempts}  {task.file_name}  {message}，等待 {wait:.0f}s")
        time.sleep(wait)

    raise RuntimeError("超过最大重试次数")


def execute_task(
    task: DownloadTask,
    options: Options,
    source_health: SourceHealth,
    progress: ProgressState,
    console: Console,
    logger: logging.Logger,
) -> DownloadResult:
    start = time.time()
    progress.start(task.file_name)
    try:
        if task.action == "skip":
            removed = remove_lower_versions(task.replace_candidates, logger) if options.overwrite_lower_version else 0
            size = task.local_path.stat().st_size if task.local_path.exists() else 0
            return DownloadResult(
                status="skipped",
                file_name=task.file_name,
                user_path=task.user_path,
                source=task.source,
                bytes_written=size,
                skipped=1,
                removed_lower=removed,
                duration_seconds=time.time() - start,
                message=task.skip_reason,
            )

        sources: list[AlternateUrl] = [AlternateUrl(task.source, task.remote_url, task.size)]
        sources.extend(task.alternate_urls)
        sources = [candidate for candidate in sources if not source_health.is_disabled(candidate.source)]
        if not sources:
            return DownloadResult(
                status="failed",
                file_name=task.file_name,
                user_path=task.user_path,
                source=task.source,
                failed=1,
                duration_seconds=time.time() - start,
                message="所有候选数据源都已被禁用",
            )

        last_error = ""
        switched = 1 if sources[0].source != task.source else 0
        for index, candidate in enumerate(sources):
            if index > 0:
                switched = 1
                console.print(f"[{now_text()}] 源切换  {sources[index - 1].source} -> {candidate.source}  原因: 前一数据源下载失败")
                logger.warning("source switch file=%s from=%s to=%s", task.file_name, sources[index - 1].source, candidate.source)
            candidate_task = task
            if candidate.local_rel_path is not None and candidate.file_name is not None:
                local_path = options.download_dir / candidate.local_rel_path
                candidate_task = replace(
                    task,
                    local_path=local_path,
                    temp_path=local_path.with_name(local_path.name + ".part"),
                    file_name=candidate.file_name,
                    size=candidate.size,
                )
            expected_size = candidate.size if candidate.size is not None else candidate_task.size
            try:
                written = download_from_url(
                    candidate_task,
                    candidate.url,
                    expected_size,
                    candidate.source,
                    options,
                    console,
                    logger,
                    1 if index < len(sources) - 1 else None,
                )
                source_health.record_success(candidate.source)
                removed = remove_lower_versions(candidate_task.replace_candidates, logger) if options.overwrite_lower_version else 0
                return DownloadResult(
                    status="downloaded",
                    file_name=candidate_task.file_name,
                    user_path=candidate_task.user_path,
                    source=candidate.source,
                    bytes_written=written,
                    downloaded=1,
                    replaced=1 if removed else 0,
                    removed_lower=removed,
                    switched_source=switched,
                    duration_seconds=time.time() - start,
                    message="下载完成",
                )
            except Exception as exc:
                last_error = str(exc)
                disabled_now = source_health.record_failure(candidate.source)
                if disabled_now:
                    console.print(f"[{now_text()}] 全局切源  {candidate.source} 已禁用，后续文件不再优先尝试该源")
                    logger.warning("source disabled globally source=%s file=%s error=%s", candidate.source, candidate_task.file_name, exc)
                logger.error("source failed file=%s source=%s error=%s", candidate_task.file_name, candidate.source, exc)
                continue

        return DownloadResult(
            status="failed",
            file_name=task.file_name,
            user_path=task.user_path,
            source=task.source,
            failed=1,
            switched_source=switched,
            duration_seconds=time.time() - start,
            message=last_error,
        )
    finally:
        progress.finish()


def print_config_summary(options: Options, console: Console) -> None:
    console.print("配置检查:")
    console.print(f"  download_dir = {options.download_dir}")
    console.print(f"  source_priority = {' -> '.join(options.source_priority)}")
    if options.max_concurrent_was_limited:
        console.print(
            f"  max_concurrent = {options.configured_max_concurrent}，"
            f"已按最高限制改为 {options.max_concurrent}"
        )
    else:
        console.print(f"  max_concurrent = {options.max_concurrent}")
    console.print(f"  resume = {options.resume}, overwrite_lower_version = {options.overwrite_lower_version}")
    console.print()


def print_target_summary(targets: list[UserTarget], console: Console) -> None:
    console.print("解析到以下下载目标:")
    for index, target in enumerate(targets, 1):
        console.print(f"  {index}. {target.user_path}")
    console.print()


def confirm_download(options: Options, dry_run: bool, yes: bool, console: Console) -> bool:
    if dry_run:
        console.print("dry-run：只解析和生成任务，不下载文件。")
        return False
    if yes or not options.confirm_before_download:
        return True
    answer = input("是否确认开始下载？[y/N] ").strip().lower()
    return answer in {"y", "yes"}


def execute_downloads(
    tasks: list[DownloadTask],
    options: Options,
    console: Console,
    logger: logging.Logger,
    source_health: SourceHealth | None = None,
    label: str | None = None,
) -> DownloadRunSummary:
    total = len(tasks)
    summary = DownloadRunSummary(total=total)
    if total == 0:
        console.print("没有需要处理的下载任务。")
        return summary

    prefix = f"[下载 {label}] " if label else ""
    console.print(f"{prefix}开始: {total} 个文件，{options.max_concurrent} 并发，每文件最多重试 {options.max_retries} 次")
    if source_health is None:
        source_health = SourceHealth(options.source_failover_threshold)
    progress = ProgressState()
    completed = 0

    task_iter = iter(tasks)

    def submit_next(pool: ThreadPoolExecutor, pending: dict) -> bool:
        try:
            task = next(task_iter)
        except StopIteration:
            return False
        future = pool.submit(execute_task, task, options, source_health, progress, console, logger)
        pending[future] = task
        return True

    with ThreadPoolExecutor(max_workers=options.max_concurrent) as pool:
        pending: dict = {}
        for _ in range(min(options.max_concurrent, total)):
            submit_next(pool, pending)

        while pending:
            done, _pending = wait(pending, return_when=FIRST_COMPLETED)
            for future in done:
                pending.pop(future)
                result = future.result()
                completed += 1
                summary.downloaded += result.downloaded
                summary.skipped += result.skipped
                summary.failed += result.failed
                summary.replaced += result.replaced
                summary.removed_lower += result.removed_lower
                summary.switched_source += result.switched_source
                if result.downloaded:
                    summary.bytes_written += result.bytes_written
                if result.failed:
                    summary.failures.append(result)

                current_speed = result.bytes_written / result.duration_seconds if result.duration_seconds > 0 and result.downloaded else 0.0

                if result.status == "downloaded":
                    console.print(
                        f"[{completed}/{total}] {now_text()}  下载完成  {result.file_name}  "
                        f"({human_bytes(result.bytes_written)}, {human_bytes(current_speed)}/s)"
                    )
                elif result.status == "skipped":
                    console.print(
                        f"[{completed}/{total}] {now_text()}  已存在跳过  {result.file_name}  "
                        f"({human_bytes(result.bytes_written)})"
                    )
                else:
                    console.print(
                        f"[{completed}/{total}] {now_text()}  下载失败  {result.file_name}  "
                        f"({result.message})"
                    )
                submit_next(pool, pending)

    return summary


def print_final_run_summary(
    summary: DownloadRunSummary,
    log_path: Path,
    console: Console,
    logger: logging.Logger,
) -> None:
    console.print()
    console.print("全部完成:")
    console.print(f"  远程文件: {summary.total}")
    console.print(f"  下载成功: {summary.downloaded}")
    console.print(f"  已存在跳过: {summary.skipped}")
    console.print(f"  高版本替换: {summary.replaced}")
    console.print(f"  失败: {summary.failed}")
    console.print(f"  清理低版本: {summary.removed_lower}")
    console.print(f"  CDAWeb -> official 切换: {summary.switched_source}")
    console.print(f"  日志: {log_path}")

    if summary.failures:
        console.print()
        console.print("失败文件:")
        for item in summary.failures:
            console.print(f"  {item.file_name}: {item.message}")
            logger.error("final failure file=%s user_path=%s error=%s", item.file_name, item.user_path, item.message)


def run_downloads(
    tasks: list[DownloadTask],
    options: Options,
    log_path: Path,
    console: Console,
    logger: logging.Logger,
) -> int:
    summary = execute_downloads(tasks, options, console, logger)
    print_final_run_summary(summary, log_path, console, logger)
    return 1 if summary.failed else 0


def skipped_plan_count(plan: PlanSummary) -> int:
    return plan.skipped_existing + plan.skipped_newer_exists + plan.skipped_lower_version_policy


def update_plan_totals(totals: dict[str, int], plan: PlanSummary) -> None:
    totals["remote"] += plan.total_remote_files
    totals["need_download"] += plan.need_download
    totals["need_update"] += plan.need_update
    totals["skipped"] += skipped_plan_count(plan)


def print_month_plan(
    index: int,
    total: int,
    target: UserTarget,
    plan: PlanSummary,
    sources: Iterable[str],
    console: Console,
) -> None:
    source_text = ", ".join(sorted(set(source_label(source) for source in sources))) or "无"
    console.print(
        f"[下载 {index}/{total}] {target_label(target)}  "
        f"远程 {plan.total_remote_files}，需要下载 {plan.need_download}，"
        f"跳过 {skipped_plan_count(plan)}，来源 {source_text}"
    )


def print_month_summary(
    target: UserTarget,
    plan: PlanSummary,
    summary: DownloadRunSummary,
    sources: Iterable[str],
    console: Console,
) -> None:
    source_text = ", ".join(sorted(set(source_label(source) for source in sources))) or "无"
    console.print(
        f"[完成 {target.year}-{target.month}] 远程 {plan.total_remote_files}，"
        f"下载 {summary.downloaded}，跳过 {summary.skipped}，失败 {summary.failed}，来源 {source_text}"
    )


def run_targets_monthly(
    targets: list[UserTarget],
    options: Options,
    should_download: bool,
    log_path: Path,
    console: Console,
    logger: logging.Logger,
) -> int:
    total_targets = len(targets)
    overall = DownloadRunSummary()
    source_health = SourceHealth(options.source_failover_threshold)
    plan_totals = {"remote": 0, "need_download": 0, "need_update": 0, "skipped": 0}

    for index, target in enumerate(targets, 1):
        remote_files, _stats = resolve_targets(
            [target],
            options,
            logger,
            console=console,
            progress_start=index,
            progress_total=total_targets,
        )
        if not remote_files:
            continue

        tasks, plan = build_tasks(remote_files, options)
        update_plan_totals(plan_totals, plan)
        sources = [item.source for item in remote_files]
        print_month_plan(index, total_targets, target, plan, sources, console)

        if not should_download:
            continue

        options.download_dir.mkdir(parents=True, exist_ok=True)
        summary = execute_downloads(
            tasks,
            options,
            console,
            logger,
            source_health=source_health,
            label=f"{index}/{total_targets} {target.year}-{target.month}",
        )
        overall.add(summary)
        print_month_summary(target, plan, summary, sources, console)

    if not should_download:
        console.print()
        console.print("dry-run 汇总:")
        console.print(f"  远程文件: {plan_totals['remote']}")
        console.print(f"  需要下载: {plan_totals['need_download']}")
        console.print(f"  需要用高版本替换: {plan_totals['need_update']}")
        console.print(f"  已存在/策略跳过: {plan_totals['skipped']}")
        console.print(f"  日志: {log_path}")
        return 0

    print_final_run_summary(overall, log_path, console, logger)
    return 1 if overall.failed else 0


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="按 config.py 下载 MMS / Cluster 科学数据。")
    parser.add_argument("--dry-run", action="store_true", help="只解析配置和远程文件，不下载。")
    parser.add_argument("--yes", action="store_true", help="跳过交互确认，直接开始下载。")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    console = Console()
    logger, log_path = setup_logger()

    try:
        options = validate_options(DOWNLOAD_OPTIONS)
        targets = validate_and_expand_request(DOWNLOAD_REQUEST)
        print_config_summary(options, console)
        print_target_summary(targets, console)

        logger.info("config parsed download_dir=%s sources=%s", options.download_dir, options.source_priority)
        for target in targets:
            logger.info("target %s", target.user_path)

        if args.dry_run:
            console.print("dry-run：按月解析和生成任务，不下载文件。")
            should_download = False
        elif not confirm_download(options, False, args.yes, console):
            console.print("已取消下载。")
            logger.info("download cancelled")
            return 0
        else:
            should_download = True

        return run_targets_monthly(targets, options, should_download, log_path, console, logger)

    except (ConfigError, ResolveError) as exc:
        console.print(f"ERROR: {exc}", file=sys.stderr)
        logger.error("fatal: %s", exc)
        return 2
    except KeyboardInterrupt:
        console.print("\n已中断。已完成文件保留，未完成 .part 文件下次会尝试续传。")
        logger.warning("interrupted by user")
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
