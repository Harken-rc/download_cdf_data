"""Remote directory and official-source adapters."""

from __future__ import annotations

import csv
import fnmatch
import html
import io
import logging
import random
import re
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
from calendar import monthrange
from datetime import date, timedelta
from pathlib import Path

from core import (
    USER_AGENT,
    AmbiguityError,
    ConfigError,
    DateTargetUnavailable,
    DirectoryMatchError,
    DirectoryEntry,
    Options,
    RemoteFile,
    ResolveError,
    ResolveStats,
    SourceUnavailable,
    SourceGroupUnavailable,
    UserTarget,
    file_date_from_name,
    infer_year_month,
    is_month_key,
    logical_base_name,
    normalize_key,
    parse_size_text,
    parse_version,
    split_target_date,
    strip_data_suffix,
    target_date_bounds,
    validate_path_segment,
    compare_versions,
)


HREF_RE = re.compile(r'href=["\']([^"\']+)["\']', re.IGNORECASE)


def parse_size_from_listing_line(line: str, href: str) -> int | None:
    if href not in line:
        return None
    text = html.unescape(re.sub(r"<[^>]+>", " ", line))
    for token in reversed(text.split()):
        parsed = parse_size_text(token)
        if parsed is not None:
            return parsed
    return None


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
        for attempt in range(1, self.options.max_retries + 1):
            try:
                with urllib.request.urlopen(self.request(url), timeout=self.options.timeout_seconds) as response:
                    content_type = response.headers.get("Content-Type", "").lower()
                    if any(marker in content_type for marker in ("application/json", "application/xml", "text/xml")):
                        raise SourceUnavailable(
                            f"{self.source} 目录返回错误文档 Content-Type={content_type}: {url}"
                        )
                    return response.read().decode("utf-8", errors="replace")
            except urllib.error.HTTPError as exc:
                if exc.code == 404:
                    raise ResolveError(f"远程目录不存在: {url}") from exc
                if exc.code in {408, 425, 429} or 500 <= exc.code < 600:
                    error = SourceUnavailable(f"{self.source} 目录读取失败 HTTP {exc.code}: {url}")
                else:
                    raise ResolveError(f"远程目录读取被拒绝 HTTP {exc.code}: {url}") from exc
            except SourceUnavailable as exc:
                error = exc
            except (urllib.error.URLError, TimeoutError, socket.timeout, ConnectionError) as exc:
                error = SourceUnavailable(f"{self.source} 目录读取超时或网络失败: {url}: {exc}")

            self.logger.warning(
                "directory read failed source=%s attempt=%s/%s url=%s error=%s",
                self.source,
                attempt,
                self.options.max_retries,
                url,
                error,
            )
            if attempt >= self.options.max_retries:
                raise error
            time.sleep(min(2 ** (attempt - 1), 10) + random.uniform(0.0, 0.5))

        raise SourceUnavailable(f"{self.source} 目录读取超过最大尝试次数: {url}")

    def _safe_name(self, name: str, url: str) -> str | None:
        try:
            return validate_path_segment(name, "远程目录项")
        except ConfigError as exc:
            self.logger.warning("ignored unsafe remote entry url=%s name=%r error=%s", url, name, exc)
            return None

    def list_entries(self, url: str) -> tuple[DirectoryEntry, ...]:
        if self.options.cache_remote_listing and url in self._cache:
            return self._cache[url]

        text = self.fetch_text(url)
        self.stats.remote_dirs += 1
        entries: list[DirectoryEntry] = []
        lines = text.splitlines()
        size_by_href: dict[str, int] = {}
        for line in lines:
            for line_href in HREF_RE.findall(line):
                parsed = parse_size_from_listing_line(line, line_href)
                if parsed is not None:
                    size_by_href[line_href] = parsed
        current_url = url if url.endswith("/") else url + "/"
        for raw_href in HREF_RE.findall(text):
            href = html.unescape(raw_href.strip())
            if not href or href.startswith(("?", "#")) or href in {"../", "./", "/"}:
                continue
            absolute = urllib.parse.urljoin(url, href)
            if not absolute.startswith(current_url) or absolute.rstrip("/") == current_url.rstrip("/"):
                continue
            final_component = urllib.parse.urlparse(absolute).path.rstrip("/").rsplit("/", 1)[-1]
            parsed_name = urllib.parse.unquote(final_component)
            parsed_name = self._safe_name(parsed_name, absolute)
            if parsed_name is None:
                continue
            is_dir = href.endswith("/")
            size = None if is_dir else size_by_href.get(raw_href)
            entries.append(DirectoryEntry(parsed_name, absolute.rstrip("/") + "/" if is_dir else absolute, is_dir, size))

        result = tuple(sorted({entry.url: entry for entry in entries}.values(), key=lambda item: (not item.is_dir, item.name.lower())))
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
        matches = [entry for entry in dirs if entry.name.lower() == key.lower()]
        if not matches:
            key_norm = normalize_key(key)
            matches = [entry for entry in dirs if normalize_key(entry.name) == key_norm]
        if not matches:
            available = ", ".join(entry.name for entry in dirs[:20]) or "无子目录"
            raise DirectoryMatchError(
                f"目标路径匹配不到远程目录:\n用户配置路径: {user_path}\n当前远程目录: {url}\n"
                f"待匹配层级: {key}\n可用候选: {available}"
            )
        if len(matches) > 1:
            candidates = "\n".join(f"{index}. {entry.url}" for index, entry in enumerate(matches, 1))
            raise AmbiguityError(
                f"目标路径存在歧义:\n用户配置路径: {user_path}\n当前远程目录: {url}\n"
                f"待匹配层级: {key}\n远程匹配到多个候选路径:\n{candidates}\n"
                "请把 DOWNLOAD_TREE 中的目标路径写得更具体。"
            )
        return matches[0]

    def match_entry(self, url: str, key: str, user_path: str) -> DirectoryEntry:
        entries = self.list_entries(url)
        matches = [entry for entry in entries if entry.name == key]
        if not matches:
            matches = [entry for entry in entries if entry.name.lower() == key.lower()]
        if not matches:
            available = ", ".join(entry.name for entry in entries[:20]) or "无子项"
            raise DirectoryMatchError(
                f"目标路径匹配不到远程目录或文件:\n用户配置路径: {user_path}\n当前远程目录: {url}\n"
                f"待匹配层级: {key}\n可用候选: {available}"
            )
        if len(matches) > 1:
            candidates = "\n".join(f"{index}. {entry.url}" for index, entry in enumerate(matches, 1))
            raise AmbiguityError(
                f"目标路径存在歧义:\n用户配置路径: {user_path}\n当前远程目录: {url}\n"
                f"待匹配层级: {key}\n远程匹配到多个候选路径:\n{candidates}"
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
        except SourceUnavailable:
            raise
        except DirectoryMatchError as exc:
            raise DateTargetUnavailable(f"{self.source} 没有请求年份 {year} 的远程目录: {target.user_path}") from exc
        rel_parts.append(year_entry.name)
        year_url = year_entry.url

        if month is not None:
            dirs = self.list_dirs(year_url)
            month_dirs = [entry for entry in dirs if entry.name == month]
            if month_dirs:
                entry = month_dirs[0]
                files = self.collect_files_recursive(entry.url, mission, (*rel_parts, entry.name), target, year, month)
                if not files:
                    raise DateTargetUnavailable(f"{self.source} 请求月份没有可下载文件: {target.user_path}")
                return files

            direct_files = self.list_files(year_url)
            if direct_files:
                message = f"远程目录没有月份层级，改用文件名日期过滤: {target.user_path}"
                self.stats.add_warning(message)
                self.logger.warning(message)
                files = self.collect_files_recursive(year_url, mission, tuple(rel_parts), target, year, None)
                if not files:
                    raise DateTargetUnavailable(f"{self.source} 请求月份没有匹配到文件日期: {target.user_path}")
                return files

            available = ", ".join(entry.name for entry in dirs[:20]) or "无子目录"
            raise DateTargetUnavailable(
                f"远程月份目录不存在:\n用户配置路径: {target.user_path}\n年份目录: {year_url}\n"
                f"待匹配月份: {month}\n可用候选: {available}"
            )

        dirs = self.list_dirs(year_url)
        month_dirs = [entry for entry in dirs if is_month_key(entry.name)]
        if month_dirs:
            files: list[RemoteFile] = []
            for entry in month_dirs:
                files.extend(self.collect_files_recursive(entry.url, mission, (*rel_parts, entry.name), target, year, entry.name))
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
        files: list[RemoteFile] = []
        local_rel_parts = self.local_rel_parts(mission, target.parts[1:])
        for entry in self.list_entries(url):
            if entry.is_dir:
                files.extend(self.collect_files_recursive(entry.url, mission, (*rel_parts, entry.name), target, fallback_year, fallback_month))
                continue

            file_day = file_date_from_name(entry.name)
            if target.start_date is not None and target.end_date is not None:
                if file_day is not None and not (target.start_date <= file_day <= target.end_date):
                    continue
                if file_day is None and target.month is not None and fallback_month is None:
                    self.logger.warning("ignored undated file in year-only directory target=%s file=%s", target.user_path, entry.name)
                    continue

            year, month = infer_year_month(entry.name, rel_parts, fallback_year, fallback_month)
            version_text, version = parse_version(entry.name)
            logical_key = (*local_rel_parts, logical_base_name(entry.name))
            spacecraft = next((part for part in target.parts if re.fullmatch(r"(?:mms|c)\d+", part.lower())), None)
            files.append(
                RemoteFile(
                    source=self.source,
                    mission=mission,
                    spacecraft=spacecraft,
                    user_path=target.user_path,
                    resolved_remote_dir=url,
                    remote_url=entry.url,
                    local_rel_path=Path(*local_rel_parts) / entry.name,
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


def _safe_date(year: int, month: int = 1, day: int = 1) -> date | None:
    try:
        return date(year, month, day)
    except ValueError:
        return None


def _token_intervals(text: str) -> list[tuple[date, date]]:
    """Extract conservative calendar intervals from a path component or filename."""

    intervals: list[tuple[date, date]] = []
    occupied: list[tuple[int, int]] = []

    def free(start: int, end: int) -> bool:
        return not any(start < right and end > left for left, right in occupied)

    full_date_patterns = (
        r"(?<!\d)((?:19|20)\d{2})([01]\d)([0-3]\d)(?:T?\d{6}(?:\d{3})?)?(?!\d)",
        r"(?<!\d)((?:19|20)\d{2})-([01]\d)-([0-3]\d)(?:T\d{2}:?\d{2}:?\d{2})?(?!\d)",
    )
    for pattern in full_date_patterns:
        for match in re.finditer(pattern, text):
            value = _safe_date(int(match.group(1)), int(match.group(2)), int(match.group(3)))
            if value is not None:
                intervals.append((value, value))
                occupied.append(match.span())

    for match in re.finditer(r"(?<!\d)((?:19|20)\d{2})(\d{3})(?!\d)", text):
        if not free(*match.span()):
            continue
        year, day_of_year = int(match.group(1)), int(match.group(2))
        if 1 <= day_of_year <= (366 if monthrange(year, 2)[1] == 29 else 365):
            value = date(year, 1, 1) + timedelta(days=day_of_year - 1)
            intervals.append((value, value))
            occupied.append(match.span())

    for match in re.finditer(r"(?<!\d)((?:19|20)\d{2})(0[1-9]|1[0-2])(?!\d)", text):
        if not free(*match.span()):
            continue
        year, month = int(match.group(1)), int(match.group(2))
        intervals.append((date(year, month, 1), date(year, month, monthrange(year, month)[1])))
        occupied.append(match.span())

    for match in re.finditer(r"(?<!\d)((?:19|20)\d{2})(?!\d)", text):
        if not free(*match.span()):
            continue
        year = int(match.group(1))
        intervals.append((date(year, 1, 1), date(year, 12, 31)))
        occupied.append(match.span())
    return intervals


def _path_interval(parts: tuple[str, ...]) -> tuple[date, date] | None:
    for index, part in enumerate(parts):
        if re.fullmatch(r"(?:19|20)\d{2}", part) is None:
            continue
        year = int(part)
        if index + 1 < len(parts) and re.fullmatch(r"\d{3}", parts[index + 1]):
            day_of_year = int(parts[index + 1])
            max_day = 366 if monthrange(year, 2)[1] == 29 else 365
            if 1 <= day_of_year <= max_day:
                value = date(year, 1, 1) + timedelta(days=day_of_year - 1)
                return value, value
        if index + 1 < len(parts) and re.fullmatch(r"0[1-9]|1[0-2]", parts[index + 1]):
            month = int(parts[index + 1])
            if index + 2 < len(parts) and re.fullmatch(r"0[1-9]|[12]\d|3[01]", parts[index + 2]):
                value = _safe_date(year, month, int(parts[index + 2]))
                if value is not None:
                    return value, value
            return date(year, month, 1), date(year, month, monthrange(year, month)[1])
        return date(year, 1, 1), date(year, 12, 31)
    intervals: list[tuple[date, date]] = []
    for part in parts:
        intervals.extend(_token_intervals(part))
    if not intervals:
        return None
    return min(item[0] for item in intervals), max(item[1] for item in intervals)


def _file_interval(file_name: str, rel_parts: tuple[str, ...]) -> tuple[date, date] | None:
    intervals = _token_intervals(file_name)
    if intervals:
        return min(item[0] for item in intervals), max(item[1] for item in intervals)
    return _path_interval(rel_parts)


def _overlaps(interval: tuple[date, date] | None, target: UserTarget) -> bool | None:
    if target.start_date is None or target.end_date is None:
        return True
    if interval is None:
        return None
    return interval[0] <= target.end_date and interval[1] >= target.start_date


class ArchiveTreeSourceAdapter(HttpDirectoryAdapter):
    """Resolve arbitrary files and directories below a public archive root."""

    root_url = ""

    def resolve_target(self, target: UserTarget) -> list[RemoteFile]:
        current_url = self.root_url.rstrip("/") + "/"
        rel_parts: list[str] = []
        final_entry: DirectoryEntry | None = None

        for index, key in enumerate(target.parts):
            entry = self.match_entry(current_url, key, target.user_path)
            rel_parts.append(entry.name)
            final_entry = entry
            if index < len(target.parts) - 1:
                if not entry.is_dir:
                    raise ResolveError(f"目标路径在文件处提前结束: {target.user_path}")
                current_url = entry.url

        if final_entry is None:
            raise ResolveError("下载目标不能为空。")
        if not final_entry.is_dir:
            if target.file_glob is not None and not fnmatch.fnmatchcase(final_entry.name, target.file_glob):
                raise DateTargetUnavailable(
                    f"明确文件不匹配 $file_glob={target.file_glob!r}: {target.user_path}"
                )
            return [self._remote_file(final_entry, tuple(rel_parts[:-1]), target, explicit=True)]

        files = self.collect_tree(final_entry.url, tuple(rel_parts), target)
        if not files:
            raise DateTargetUnavailable(f"{self.source} 选中目录在请求时间内没有可下载文件: {target.user_path}")
        return files

    def collect_tree(self, url: str, rel_parts: tuple[str, ...], target: UserTarget) -> list[RemoteFile]:
        files: list[RemoteFile] = []
        for entry in self.list_entries(url):
            if entry.is_dir:
                child_parts = (*rel_parts, entry.name)
                overlap = _overlaps(_path_interval(child_parts), target)
                if overlap is False:
                    self.stats.skipped_time_files += 1
                    continue
                files.extend(self.collect_tree(entry.url, child_parts, target))
                continue

            if target.file_glob is not None and not fnmatch.fnmatchcase(entry.name, target.file_glob):
                continue

            interval = _file_interval(entry.name, rel_parts)
            overlap = _overlaps(interval, target)
            if overlap is False:
                self.stats.skipped_time_files += 1
                continue
            if overlap is None:
                self.stats.skipped_undated_files += 1
                continue
            files.append(self._remote_file(entry, rel_parts, target, explicit=False, interval=interval))
        return files

    def _remote_file(
        self,
        entry: DirectoryEntry,
        rel_parts: tuple[str, ...],
        target: UserTarget,
        *,
        explicit: bool,
        interval: tuple[date, date] | None = None,
    ) -> RemoteFile:
        if explicit:
            interval = _file_interval(entry.name, rel_parts)
        year = f"{interval[0].year:04d}" if interval is not None else None
        month = f"{interval[0].month:02d}" if interval is not None else None
        local_rel_path = Path(*rel_parts) / entry.name
        return RemoteFile(
            source=self.source,
            mission=target.parts[0],
            spacecraft=None,
            user_path=target.user_path,
            resolved_remote_dir=entry.url.rsplit("/", 1)[0] + "/",
            remote_url=entry.url,
            local_rel_path=local_rel_path,
            file_name=entry.name,
            year=year,
            month=month,
            version_text=None,
            version=None,
            size=entry.size,
            logical_key=(*rel_parts, entry.name),
        )


class CdawebSourceAdapter(ArchiveTreeSourceAdapter):
    source = "cdaweb"
    root_url = "https://cdaweb.gsfc.nasa.gov/pub/data"


class SpdfSourceAdapter(CdawebSourceAdapter):
    source = "spdf"
    root_url = "https://spdf.gsfc.nasa.gov/pub/data"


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
    return f"{match.group(1)}T{match.group(2)}.000Z" if match else value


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
        if re.fullmatch(r"c[1-4]", spacecraft.lower()) is None:
            raise SourceUnavailable(f"CSA official 只支持 Cluster C1-C4，当前是 {spacecraft!r}。")
        product_key = "/".join(product_parts).lower()
        suffix = CSA_PRODUCT_MAP.get((instrument.lower(), product_key))
        if suffix is None:
            raise SourceUnavailable(f"CSA official 尚未配置产品映射: {instrument}/{product_key}")
        return f"{spacecraft.upper()}_{suffix}"

    def fetch_csv(self, query: str) -> list[dict[str, str]]:
        url = f"{self.tap_url}?{urllib.parse.urlencode({'REQUEST': 'doQuery', 'LANG': 'ADQL', 'FORMAT': 'csv', 'QUERY': query})}"
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": USER_AGENT}), timeout=self.options.timeout_seconds) as response:
                content_type = response.headers.get("Content-Type", "").lower()
                if any(marker in content_type for marker in ("application/json", "application/xml", "text/xml")):
                    raise SourceUnavailable(f"CSA TAP 返回错误文档 Content-Type={content_type}")
                text = response.read().decode("utf-8", errors="replace")
        except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, socket.timeout) as exc:
            raise SourceUnavailable(f"CSA TAP 查询失败: {exc}") from exc
        if text.lstrip().startswith("<"):
            raise SourceUnavailable(f"CSA TAP 返回非 CSV 响应: {text[:160]}")
        reader = csv.DictReader(io.StringIO(text))
        required = {"dataset_id", "file_name", "file_start_date", "file_end_date"}
        if reader.fieldnames is None or not required.issubset(set(reader.fieldnames)):
            raise SourceUnavailable(f"CSA TAP CSV 字段不完整: {reader.fieldnames}")
        return list(reader)

    def resolve_target(self, target: UserTarget) -> list[RemoteFile]:
        mission = target.parts[0].lower()
        if mission != "cluster":
            raise SourceUnavailable("ESA CSA official 适配器只支持 cluster。")
        path_parts, _year, _month = split_target_date(target.parts[1:])
        if len(path_parts) < 3:
            raise ResolveError(f"CSA official 目标路径层级不足: {target.user_path}")
        spacecraft, instrument, product_parts = path_parts[0], path_parts[1], path_parts[2:]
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
        local_parts = (mission, *path_parts, *(part for part in (target.year, target.month) if part is not None))
        files: list[RemoteFile] = []
        for row in rows:
            original_name = row.get("file_name", "").strip()
            file_start = row.get("file_start_date", "").strip()
            file_end = row.get("file_end_date", "").strip()
            if not original_name or not file_start or not file_end:
                continue
            try:
                validate_path_segment(original_name, "CSA file_name")
            except ConfigError as exc:
                self.logger.warning("ignored unsafe CSA file name=%r error=%s", original_name, exc)
                continue
            archive_name = csa_archive_name(original_name)
            version_text, version = parse_version(archive_name)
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
                    logical_key=(*local_parts, logical_base_name(original_name)),
                )
            )
        if not files:
            raise DateTargetUnavailable(f"CSA official 请求时间没有可下载文件: {target.user_path}")
        return files


def adapter_for(source: str, mission: str, options: Options, stats: ResolveStats, logger: logging.Logger):
    if source == "spdf":
        return SpdfSourceAdapter(options, stats, logger)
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
        if current is None or current.version is None:
            selected[item.logical_key] = item
        elif compare_versions(item.version, current.version) > 0:
            stats.remote_lower_versions_skipped += 1
            selected[item.logical_key] = item
        else:
            stats.remote_lower_versions_skipped += 1
    return sorted([*passthrough, *selected.values()], key=lambda item: str(item.local_rel_path))


class ResolverSession:
    """Own adapters and successful directory caches for one program run."""

    def __init__(self, options: Options, logger: logging.Logger) -> None:
        self.options = options
        self.logger = logger
        self.stats = ResolveStats()
        self._adapters: dict[tuple[str, str], object] = {}

    def adapter(self, source: str, mission: str):
        key = (source, "archive") if source in {"cdaweb", "spdf"} else (source, mission)
        if key not in self._adapters:
            self._adapters[key] = adapter_for(source, mission, self.options, self.stats, self.logger)
        return self._adapters[key]


def _short_message(message: object, limit: int = 180) -> str:
    text = " ".join(str(message).split())
    return text if len(text) <= limit else text[: limit - 3] + "..."


def _source_label(source: str) -> str:
    return {"spdf": "SPDF", "cdaweb": "CDAWeb"}.get(source, source)


def resolve_targets(
    targets: list[UserTarget],
    options: Options,
    logger: logging.Logger,
    source: str,
    console=None,
    progress_start: int = 1,
    progress_total: int | None = None,
    session: ResolverSession | None = None,
) -> tuple[list[RemoteFile], ResolveStats]:
    resolver = session or ResolverSession(options, logger)
    resolved: list[RemoteFile] = []
    total_targets = progress_total if progress_total is not None else len(targets)

    for local_index, target in enumerate(targets, 1):
        display_index = progress_start + local_index - 1
        prefix = f"[读取 {display_index}/{total_targets}] {target.user_path}"
        mission = target.parts[0].lower()
        if console is not None and options.progress:
            console.print(f"{prefix}  尝试 {_source_label(source)}...")
        try:
            adapter = resolver.adapter(source, mission)
            files = select_latest_remote(adapter.resolve_target(target), resolver.stats)
        except AmbiguityError:
            raise
        except DateTargetUnavailable as exc:
            resolver.stats.skipped_date_targets += 1
            resolver.stats.add_warning(str(exc))
            logger.warning("date target unavailable for %s via %s: %s", target.user_path, source, exc)
            if console is not None and options.progress:
                console.print(f"{prefix}  {_source_label(source)} 无该时间数据，跳过")
            continue
        except SourceUnavailable as exc:
            resolver.stats.source_unavailable += 1
            logger.warning("source unavailable for group target=%s source=%s: %s", target.user_path, source, exc)
            if console is not None and options.progress:
                console.print(f"{prefix}  {_source_label(source)} 读取失败: {_short_message(exc)}")
            raise SourceGroupUnavailable(source, target.user_path, exc) from exc
        except ResolveError:
            raise

        if not files:
            resolver.stats.skipped_date_targets += 1
            message = f"{source} 正常响应但没有返回文件: {target.user_path}"
            resolver.stats.add_warning(message)
            logger.warning(message)
            continue
        if console is not None and options.progress:
            console.print(f"{prefix}  {_source_label(source)} 解析到 {len(files)} 个远程文件")
        resolved.extend(files)

    resolver.stats.remote_files += len(resolved)
    return resolved, resolver.stats
