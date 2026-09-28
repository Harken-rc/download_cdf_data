"""Shared models, validation, and pure helpers for the downloader."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Iterable


MAX_CONCURRENT_LIMIT = 5
USER_AGENT = "download-data-science-downloader/2.0 (public science data; polite limited concurrency)"
ALLOWED_FILE_SUFFIXES = (".cdf", ".cdf.gz", ".cef", ".cef.gz", ".tgz")
VERSION_RE = re.compile(r"(?P<prefix>[_-])[vV](?P<version>\d+(?:[._]\d+)*)")
DATE_RE = re.compile(r"(?<!\d)(20\d{2}|19\d{2})([01]\d)([0-3]\d)(?!\d)")
MMS_FILE_DATE_RE = re.compile(
    r"_(?P<timestamp>(?:19|20)\d{6}(?:\d{6})?)_[vV](?=\d)"
)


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
    lasp_min_request_interval_seconds: float
    nmdb_min_request_interval_seconds: float
    lasp_batch_enabled: bool
    lasp_batch_target_mib: int
    lasp_batch_max_mib: int
    lasp_batch_max_files: int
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
    file_glob: str | None = None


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
    skipped_time_files: int = 0
    skipped_undated_files: int = 0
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


def expand_targets_by_month(targets: Iterable[UserTarget]) -> list[UserTarget]:
    """Split eligible targets into monthly ranges and sort them month-first."""

    expanded: list[UserTarget] = []
    for target in targets:
        _path_parts, year, _month = split_target_date(target.parts)
        has_explicit_day = (
            len(target.parts) >= 3
            and is_year_key(target.parts[-3])
            and is_month_key(target.parts[-2])
            and re.fullmatch(r"0[1-9]|[12]\d|3[01]", target.parts[-1]) is not None
        )
        has_file_extension = bool(target.parts and Path(target.parts[-1]).suffix)
        if (
            target.start_date is None
            or target.end_date is None
            or year is not None
            or has_explicit_day
            or has_file_extension
        ):
            expanded.append(target)
            continue

        current = date(target.start_date.year, target.start_date.month, 1)
        while current <= target.end_date:
            next_month = (
                date(current.year + 1, 1, 1)
                if current.month == 12
                else date(current.year, current.month + 1, 1)
            )
            expanded.append(
                replace(
                    target,
                    start_date=max(target.start_date, current),
                    end_date=min(target.end_date, next_month - timedelta(days=1)),
                )
            )
            current = next_month
    expanded.sort(
        key=lambda target: (0, 0, 0)
        if target.start_date is None
        else (1, target.start_date.year, target.start_date.month)
    )
    return expanded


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


def mms_local_rel_path(dir_parts: tuple[str, ...], file_name: str) -> Path:
    """Return the source-independent local archive path for an MMS file."""

    product_parts = tuple(part.lower() for part in dir_parts)
    if (
        len(product_parts) >= 3
        and re.fullmatch(r"\d{4}", product_parts[-3])
        and re.fullmatch(r"\d{2}", product_parts[-2])
        and re.fullmatch(r"\d{2}", product_parts[-1])
    ):
        product_parts = product_parts[:-3]
    elif (
        len(product_parts) >= 2
        and re.fullmatch(r"\d{4}", product_parts[-2])
        and re.fullmatch(r"\d{2}", product_parts[-1])
    ):
        product_parts = product_parts[:-2]
    elif product_parts and re.fullmatch(r"\d{4}", product_parts[-1]):
        product_parts = product_parts[:-1]

    if not product_parts or product_parts[0] != "mms":
        product_parts = ("mms", *product_parts)

    match = MMS_FILE_DATE_RE.search(file_name)
    if match is None:
        raise ResolveError(f"MMS 文件名缺少 _YYYYMMDD_v 或 _YYYYMMDDhhmmss_v 日期: {file_name!r}")
    timestamp = match.group("timestamp")
    try:
        file_day = datetime.strptime(timestamp[:8], "%Y%m%d").date()
    except ValueError as exc:
        raise ResolveError(f"MMS 文件名包含无效日期: {file_name!r}") from exc

    return Path(*product_parts, f"{file_day.year:04d}", f"{file_day.month:02d}", file_name)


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


def _require_nonnegative_number(raw: dict, field: str) -> float:
    value = raw[field]
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ConfigError(f"DOWNLOAD_OPTIONS['{field}'] 必须是 >= 0 的有限数字。")
    parsed = float(value)
    if not math.isfinite(parsed) or parsed < 0:
        raise ConfigError(f"DOWNLOAD_OPTIONS['{field}'] 必须是 >= 0 的有限数字。")
    return parsed


def validate_options(raw: dict) -> Options:
    if not isinstance(raw, dict):
        raise ConfigError("DOWNLOAD_OPTIONS 必须是 dict。")
    required = {
        "download_dir", "source_priority", "max_concurrent", "max_retries", "timeout_seconds",
        "confirm_before_download", "resume", "overwrite_lower_version", "progress", "cache_remote_listing",
        "lasp_min_request_interval_seconds", "lasp_batch_enabled", "lasp_batch_target_mib",
        "lasp_batch_max_mib", "lasp_batch_max_files", "nmdb_min_request_interval_seconds",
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
    lasp_batch_target_mib = _require_positive_int(raw, "lasp_batch_target_mib")
    lasp_batch_max_mib = _require_positive_int(raw, "lasp_batch_max_mib")
    lasp_batch_max_files = _require_positive_int(raw, "lasp_batch_max_files")
    if lasp_batch_max_mib < lasp_batch_target_mib:
        raise ConfigError("DOWNLOAD_OPTIONS['lasp_batch_max_mib'] 必须 >= lasp_batch_target_mib。")
    if lasp_batch_max_files < 2:
        raise ConfigError("DOWNLOAD_OPTIONS['lasp_batch_max_files'] 必须是 >= 2 的整数。")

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
        lasp_min_request_interval_seconds=_require_nonnegative_number(
            raw, "lasp_min_request_interval_seconds"
        ),
        nmdb_min_request_interval_seconds=_require_nonnegative_number(
            raw, "nmdb_min_request_interval_seconds"
        ),
        lasp_batch_enabled=_require_bool(raw, "lasp_batch_enabled"),
        lasp_batch_target_mib=lasp_batch_target_mib,
        lasp_batch_max_mib=lasp_batch_max_mib,
        lasp_batch_max_files=lasp_batch_max_files,
        max_concurrent_was_limited=configured > MAX_CONCURRENT_LIMIT,
        configured_max_concurrent=configured,
    )


def parse_config_date(value: object, field: str) -> date:
    if not isinstance(value, str):
        raise ConfigError(f"{field} 必须是 'YYYY-MM-DD' 字符串。")
    try:
        return datetime.strptime(value, "%Y-%m-%d").date()
    except ValueError as exc:
        raise ConfigError(f"{field} 日期格式错误，应为 'YYYY-MM-DD': {value!r}") from exc


def parse_time_range(value: object) -> tuple[date, date]:
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        raise ConfigError("$time_range 必须写成 ('YYYY-MM-DD', 'YYYY-MM-DD')。")
    start = parse_config_date(value[0], "$time_range[0]")
    end = parse_config_date(value[1], "$time_range[1]")
    if start > end:
        raise ConfigError("$time_range 开始日期不能晚于结束日期。")
    return start, end


def parse_file_glob(value: object) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ConfigError("$file_glob 必须是非空字符串，或写 None 关闭文件名过滤。")
    clean = value.strip()
    if "/" in clean or "\\" in clean or "\x00" in clean or any(ord(char) < 32 for char in clean):
        raise ConfigError("$file_glob 只能匹配单个文件名，不能包含路径分隔符或控制字符。")
    return clean


def month_bounds(year: str, month: str | None) -> tuple[date, date]:
    year_int = int(year)
    if month is None:
        return date(year_int, 1, 1), date(year_int, 12, 31)
    month_int = int(month)
    start = date(year_int, month_int, 1)
    end = date(year_int, 12, 31) if month_int == 12 else date(year_int, month_int + 1, 1) - timedelta(days=1)
    return start, end




DEFAULT_TREE_OPTIONS = {
    "source_priority": ["official", "cdaweb", "spdf"],
    "max_concurrent": 5,
    "max_retries": 5,
    "lasp_min_request_interval_seconds": 5,
    "nmdb_min_request_interval_seconds": 3,
    "lasp_batch_enabled": True,
    "lasp_batch_target_mib": 300,
    "lasp_batch_max_mib": 500,
    "lasp_batch_max_files": 12,
    "timeout_seconds": 60,
    "confirm_before_download": True,
    "resume": True,
    "overwrite_lower_version": False,
    "progress": True,
    "cache_remote_listing": True,
}


def validate_download_tree(raw: dict) -> tuple[Options, list[UserTarget]]:
    """Validate the single user-facing folder tree and return leaf targets."""

    if not isinstance(raw, dict) or not raw:
        raise ConfigError("DOWNLOAD_TREE 必须是非空 dict。")

    allowed_controls = {
        "$download_dir",
        "$time_range",
        "$file_glob",
        "$source_priority",
        "$lasp_min_request_interval_seconds",
        "$nmdb_min_request_interval_seconds",
        "$lasp_batch_enabled",
        "$lasp_batch_target_mib",
        "$lasp_batch_max_mib",
        "$lasp_batch_max_files",
    }
    unknown_controls: list[str] = []

    raw_dir = raw.get("$download_dir")
    if not isinstance(raw_dir, (str, Path)) or not str(raw_dir).strip():
        raise ConfigError("DOWNLOAD_TREE['$download_dir'] 必须是非空路径。")

    options_raw = dict(DEFAULT_TREE_OPTIONS)
    options_raw["download_dir"] = raw_dir
    if "$source_priority" in raw:
        options_raw["source_priority"] = raw["$source_priority"]
    if "$lasp_min_request_interval_seconds" in raw:
        options_raw["lasp_min_request_interval_seconds"] = raw["$lasp_min_request_interval_seconds"]
    if "$nmdb_min_request_interval_seconds" in raw:
        options_raw["nmdb_min_request_interval_seconds"] = raw["$nmdb_min_request_interval_seconds"]
    for field in (
        "lasp_batch_enabled",
        "lasp_batch_target_mib",
        "lasp_batch_max_mib",
        "lasp_batch_max_files",
    ):
        control = f"${field}"
        if control in raw:
            options_raw[field] = raw[control]
    options = validate_options(options_raw)

    root_range = (
        (None, None)
        if raw.get("$time_range") is None
        else parse_time_range(raw["$time_range"])
    ) if "$time_range" in raw else (None, None)
    targets: list[UserTarget] = []

    def walk(
        node: object,
        parts: list[str],
        inherited_range: tuple[date | None, date | None],
        inherited_file_glob: str | None,
    ) -> None:
        if not isinstance(node, dict):
            path = "/".join(parts) or "<root>"
            raise ConfigError(f"DOWNLOAD_TREE 中 {path} 的值必须是 dict，选中节点请写 {{}}。")

        current_range = inherited_range
        if "$time_range" in node:
            current_range = (
                (None, None)
                if node["$time_range"] is None
                else parse_time_range(node["$time_range"])
            )
        current_file_glob = inherited_file_glob
        if "$file_glob" in node:
            current_file_glob = parse_file_glob(node["$file_glob"])

        children: list[tuple[str, object]] = []
        for key, child in node.items():
            if isinstance(key, str) and key.startswith("$"):
                if key not in allowed_controls:
                    unknown_controls.append(key)
                if key == "$download_dir" and parts:
                    raise ConfigError("$download_dir 只能写在 DOWNLOAD_TREE 根节点。")
                if key == "$source_priority" and parts:
                    raise ConfigError("$source_priority 只能写在 DOWNLOAD_TREE 根节点。")
                if key == "$lasp_min_request_interval_seconds" and parts:
                    raise ConfigError("$lasp_min_request_interval_seconds 只能写在 DOWNLOAD_TREE 根节点。")
                if key == "$nmdb_min_request_interval_seconds" and parts:
                    raise ConfigError("$nmdb_min_request_interval_seconds 只能写在 DOWNLOAD_TREE 根节点。")
                if key in {
                    "$lasp_batch_enabled",
                    "$lasp_batch_target_mib",
                    "$lasp_batch_max_mib",
                    "$lasp_batch_max_files",
                } and parts:
                    raise ConfigError(f"{key} 只能写在 DOWNLOAD_TREE 根节点。")
                continue
            clean = validate_path_segment(key, "DOWNLOAD_TREE 路径键")
            children.append((clean, child))

        if not children:
            if not parts:
                raise ConfigError("DOWNLOAD_TREE 必须至少选择一个 CDAWeb 目录或文件。")
            start, end = current_range
            path = tuple(parts)
            targets.append(UserTarget(path, "/".join(path), None, None, start, end, current_file_glob))
            return

        for key, child in children:
            walk(child, [*parts, key], current_range, current_file_glob)

    walk(raw, [], root_range, None)
    if unknown_controls:
        names = ", ".join(sorted(set(unknown_controls)))
        raise ConfigError(f"DOWNLOAD_TREE 包含未知控制项: {names}")
    return options, targets
