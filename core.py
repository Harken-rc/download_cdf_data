"""Shared models, validation, and pure helpers for the downloader."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Iterable


MAX_CONCURRENT_LIMIT = 5
USER_AGENT = "download-data-science-downloader/2.0 (public science data; polite limited concurrency)"
ALLOWED_FILE_SUFFIXES = (".cdf", ".cdf.gz", ".cef", ".cef.gz", ".tgz")
VERSION_RE = re.compile(r"(?P<prefix>[_-])[vV](?P<version>\d+(?:[._]\d+)*)")
DATE_RE = re.compile(r"(?<!\d)(20\d{2}|19\d{2})([01]\d)([0-3]\d)(?!\d)")


class ConfigError(RuntimeError):
    """Configuration is invalid."""


class ResolveError(RuntimeError):
    """A configured target cannot be resolved."""


class AmbiguityError(ResolveError):
    """A target matches multiple remote paths."""


class DirectoryMatchError(ResolveError):
    """A directory listing succeeded but did not contain the requested child."""


class DateTargetUnavailable(ResolveError):
    """A source responded normally but has no data for the requested date."""


class SourceUnavailable(ResolveError):
    """A source cannot currently be read."""


class SourceGroupUnavailable(ResolveError):
    """One target made the selected source unusable for the whole target group."""

    def __init__(self, source: str, target: str, message: object) -> None:
        self.source = source
        self.target = target
        self.detail = str(message)
        super().__init__(f"{source} 在 {target} 读取失败: {message}")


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
    warnings: list[str] = field(default_factory=list)

    def add_warning(self, message: str) -> None:
        self.warnings.append(message)


@dataclass(frozen=True)
class PlanSummary:
    total_remote_files: int
    skipped_existing: int
    skipped_newer_exists: int
    skipped_lower_version_policy: int
    need_download: int
    need_update: int
    unknown_version_warnings: int
    total_download_bytes: int | None


@dataclass(frozen=True)
class DownloadResult:
    status: str
    file_name: str
    user_path: str
    source: str
    bytes_written: int = 0
    removed_lower: int = 0
    duration_seconds: float = 0.0
    message: str = ""


@dataclass
class DownloadRunSummary:
    total: int = 0
    downloaded: int = 0
    skipped: int = 0
    failed: int = 0
    removed_lower: int = 0
    bytes_written: int = 0
    failures: list[DownloadResult] = field(default_factory=list)

    def record(self, result: DownloadResult) -> None:
        if result.status == "downloaded":
            self.downloaded += 1
            self.bytes_written += result.bytes_written
        elif result.status == "skipped":
            self.skipped += 1
        else:
            self.failed += 1
            self.failures.append(result)
        self.removed_lower += result.removed_lower

    def add(self, other: "DownloadRunSummary") -> None:
        self.total += other.total
        self.downloaded += other.downloaded
        self.skipped += other.skipped
        self.failed += other.failed
        self.removed_lower += other.removed_lower
        self.bytes_written += other.bytes_written
        self.failures.extend(other.failures)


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


def validate_path_segment(value: object, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{field} 必须是非空字符串。")
    clean = value.strip()
    if (
        clean in {".", ".."}
        or "/" in clean
        or "\\" in clean
        or "\x00" in clean
        or re.match(r"^[A-Za-z]:", clean) is not None
    ):
        raise ConfigError(f"{field} 必须是安全的单个路径名，不能包含 '.', '..' 或路径分隔符: {value!r}")
    if any(ord(char) < 32 for char in clean):
        raise ConfigError(f"{field} 不能包含控制字符。")
    return clean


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
    return VERSION_RE.sub("", strip_data_suffix(filename))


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


def infer_year_month(
    filename: str,
    rel_parts: Iterable[str],
    fallback_year: str | None,
    fallback_month: str | None,
) -> tuple[str | None, str | None]:
    match = DATE_RE.search(filename)
    if match:
        return match.group(1), match.group(2)
    rel = tuple(rel_parts)
    for index, part in enumerate(rel):
        if is_year_key(part):
            month = rel[index + 1] if index + 1 < len(rel) and is_month_key(rel[index + 1]) else None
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
    start, end = target.start_date, target.end_date
    if target.year is None:
        return start, end
    year = int(target.year)
    if target.month is None:
        range_start, range_end = date(year, 1, 1), date(year, 12, 31)
    else:
        range_start, range_end = month_bounds(target.year, target.month)
    start = max(start, range_start) if start is not None else range_start
    end = min(end, range_end) if end is not None else range_end
    return start, end


def parse_size_text(value: str) -> int | None:
    text = value.strip()
    return int(text) if re.fullmatch(r"\d+", text) else None


def _require_bool(raw: dict, field: str) -> bool:
    value = raw[field]
    if type(value) is not bool:
        raise ConfigError(f"DOWNLOAD_OPTIONS['{field}'] 必须是 True 或 False。")
    return value


def _require_positive_int(raw: dict, field: str) -> int:
    value = raw[field]
    if type(value) is not int or value < 1:
        raise ConfigError(f"DOWNLOAD_OPTIONS['{field}'] 必须是 >= 1 的整数。")
    return value


def validate_options(raw: dict) -> Options:
    if not isinstance(raw, dict):
        raise ConfigError("DOWNLOAD_OPTIONS 必须是 dict。")
    required = {
        "download_dir", "source_priority", "max_concurrent", "max_retries", "timeout_seconds",
        "confirm_before_download", "resume", "overwrite_lower_version", "progress", "cache_remote_listing",
    }
    missing = sorted(required - set(raw))
    unknown = sorted(set(raw) - required)
    if missing:
        raise ConfigError(f"DOWNLOAD_OPTIONS 缺少字段: {', '.join(missing)}")
    if unknown:
        raise ConfigError(f"DOWNLOAD_OPTIONS 包含未知字段: {', '.join(unknown)}")

    raw_dir = raw["download_dir"]
    if not isinstance(raw_dir, (str, Path)) or not str(raw_dir).strip():
        raise ConfigError("DOWNLOAD_OPTIONS['download_dir'] 必须是非空路径。")

    priorities = raw["source_priority"]
    if not isinstance(priorities, (list, tuple)) or not priorities:
        raise ConfigError("source_priority 必须是非空 list，例如 ['cdaweb', 'official']。")
    if not all(isinstance(item, str) and item.strip() for item in priorities):
        raise ConfigError("source_priority 内必须都是非空字符串。")
    source_priority = tuple(item.strip().lower() for item in priorities)
    invalid = [item for item in source_priority if item not in {"spdf", "cdaweb", "official"}]
    if invalid:
        raise ConfigError(f"source_priority 包含不支持的数据源: {invalid}")
    if len(set(source_priority)) != len(source_priority):
        raise ConfigError("source_priority 不能包含重复数据源。")

    configured = _require_positive_int(raw, "max_concurrent")
    max_concurrent = min(configured, MAX_CONCURRENT_LIMIT)
    return Options(
        download_dir=Path(raw_dir).expanduser(),
        source_priority=source_priority,
        max_concurrent=max_concurrent,
        max_retries=_require_positive_int(raw, "max_retries"),
        timeout_seconds=_require_positive_int(raw, "timeout_seconds"),
        confirm_before_download=_require_bool(raw, "confirm_before_download"),
        resume=_require_bool(raw, "resume"),
        overwrite_lower_version=_require_bool(raw, "overwrite_lower_version"),
        progress=_require_bool(raw, "progress"),
        cache_remote_listing=_require_bool(raw, "cache_remote_listing"),
        max_concurrent_was_limited=configured > MAX_CONCURRENT_LIMIT,
        configured_max_concurrent=configured,
    )


def normalize_spacecraft(value: object, mission: str) -> tuple[str, ...]:
    values = (value,) if isinstance(value, str) else tuple(value) if isinstance(value, (list, tuple)) else ()
    if not values:
        raise ConfigError("DOWNLOAD_REQUEST['spacecraft'] 必须是字符串或非空字符串列表。")
    cleaned = tuple(validate_path_segment(item, "DOWNLOAD_REQUEST['spacecraft']") for item in values)
    lowered = tuple(item.lower() for item in cleaned)
    if len(set(lowered)) != len(lowered):
        raise ConfigError("DOWNLOAD_REQUEST['spacecraft'] 不能包含重复项。")
    pattern = r"mms[1-4]" if mission == "mms" else r"c[1-4]"
    invalid = [item for item in cleaned if re.fullmatch(pattern, item.lower()) is None]
    if invalid:
        raise ConfigError(f"mission={mission!r} 不支持这些 spacecraft: {invalid}")
    return cleaned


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
    cursor, last = date(start.year, start.month, 1), date(end.year, end.month, 1)
    months: list[tuple[str, str]] = []
    while cursor <= last:
        months.append((f"{cursor.year:04d}", f"{cursor.month:02d}"))
        cursor = date(cursor.year + 1, 1, 1) if cursor.month == 12 else date(cursor.year, cursor.month + 1, 1)
    return months


def month_bounds(year: str, month: str | None) -> tuple[date, date]:
    year_int = int(year)
    if month is None:
        return date(year_int, 1, 1), date(year_int, 12, 31)
    month_int = int(month)
    start = date(year_int, month_int, 1)
    end = date(year_int, 12, 31) if month_int == 12 else date(year_int, month_int + 1, 1) - timedelta(days=1)
    return start, end


def clipped_target_dates(start: date, end: date, year: str, month: str) -> tuple[date, date]:
    target_start, target_end = month_bounds(year, month)
    return max(start, target_start), min(end, target_end)


def validate_data_tree(tree: object) -> list[tuple[str, ...]]:
    if not isinstance(tree, dict) or not tree:
        raise ConfigError("DOWNLOAD_REQUEST['data_tree'] 必须是非空 dict。")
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
            clean = validate_path_segment(key, "DOWNLOAD_REQUEST['data_tree'] key")
            if is_year_key(clean) or is_month_key(clean) or clean.isdigit():
                raise ConfigError(f"data_tree 中不再写年份/月: {clean!r}；请使用 time_range。")
            walk(child, parts + [clean])

    walk(tree, [])
    return paths


def validate_and_expand_request(request: dict) -> list[UserTarget]:
    if not isinstance(request, dict):
        raise ConfigError("DOWNLOAD_REQUEST 必须是 dict。")
    required = {"mission", "spacecraft", "instrument", "time_range", "data_tree"}
    missing = sorted(required - set(request))
    unknown = sorted(set(request) - required)
    if missing:
        raise ConfigError(f"DOWNLOAD_REQUEST 缺少字段: {', '.join(missing)}")
    if unknown:
        raise ConfigError(f"DOWNLOAD_REQUEST 包含未知字段: {', '.join(unknown)}")

    mission = validate_path_segment(request["mission"], "DOWNLOAD_REQUEST['mission']").lower()
    if mission not in {"mms", "cluster"}:
        raise ConfigError("DOWNLOAD_REQUEST['mission'] 当前只支持 'mms' 或 'cluster'。")
    spacecrafts = normalize_spacecraft(request["spacecraft"], mission)
    instrument = validate_path_segment(request["instrument"], "DOWNLOAD_REQUEST['instrument']")
    start, end = parse_time_range(request["time_range"])
    product_paths = validate_data_tree(request["data_tree"])

    targets: list[UserTarget] = []
    for year, month in month_targets(start, end):
        target_start, target_end = clipped_target_dates(start, end, year, month)
        for spacecraft in spacecrafts:
            for product_path in product_paths:
                parts = (mission, spacecraft, instrument, *product_path, year, month)
                targets.append(UserTarget(parts, "/".join(parts), year, month, target_start, target_end))
    return targets
