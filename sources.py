"""Remote directory and archive-source adapters."""

from __future__ import annotations

import fnmatch
import html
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
    logical_base_name,
    mms_local_rel_path,
    normalize_key,
    parse_approx_size_text,
    parse_size_text,
    parse_version,
    validate_path_segment,
    compare_versions,
)


HREF_RE = re.compile(r'href=["\']([^"\']+)["\']', re.IGNORECASE)


def parse_size_from_listing_line(line: str, href: str, parser=parse_size_text) -> int | None:
    if href not in line:
        return None
    text = html.unescape(re.sub(r"<[^>]+>", " ", line))
    for token in reversed(text.split()):
        parsed = parser(token)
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
        entries: list[DirectoryEntry] = []
        lines = text.splitlines()
        size_by_href: dict[str, int] = {}
        approx_by_href: dict[str, int] = {}
        for line in lines:
            for line_href in HREF_RE.findall(line):
                parsed = parse_size_from_listing_line(line, line_href)
                if parsed is not None:
                    size_by_href[line_href] = parsed
                approx = parse_size_from_listing_line(line, line_href, parse_approx_size_text)
                if approx is not None:
                    approx_by_href[line_href] = approx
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
            approx_size = None if is_dir else approx_by_href.get(raw_href)
            entries.append(DirectoryEntry(parsed_name, absolute.rstrip("/") + "/" if is_dir else absolute, is_dir, size, approx_size=approx_size))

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
        is_mms = bool(target.parts) and target.parts[0].lower() == "mms"
        if is_mms:
            local_rel_path = mms_local_rel_path(rel_parts, entry.name)
            year, month = local_rel_path.parts[-3:-1]
            logical_key = (*local_rel_path.parts[:-1], logical_base_name(entry.name))
            version = parse_version(entry.name)[1]
        else:
            year = f"{interval[0].year:04d}" if interval is not None else None
            month = f"{interval[0].month:02d}" if interval is not None else None
            local_rel_path = Path(*rel_parts) / entry.name
            logical_key = (*rel_parts, entry.name)
            version = None
        return RemoteFile(
            source=self.source,
            mission=target.parts[0],
            user_path=target.user_path,
            remote_url=entry.url,
            local_rel_path=local_rel_path,
            file_name=entry.name,
            year=year,
            month=month,
            version=version,
            size=entry.size,
            logical_key=logical_key,
            approx_size=entry.approx_size,
        )


class CdawebSourceAdapter(ArchiveTreeSourceAdapter):
    source = "cdaweb"
    root_url = "https://cdaweb.gsfc.nasa.gov/pub/data"


class SpdfSourceAdapter(CdawebSourceAdapter):
    source = "spdf"
    root_url = "https://spdf.gsfc.nasa.gov/pub/data"


def adapter_for(
    source: str,
    mission: str,
    options: Options,
    stats: ResolveStats,
    logger: logging.Logger,
):
    if source == "spdf":
        return SpdfSourceAdapter(options, stats, logger)
    if source == "cdaweb":
        return CdawebSourceAdapter(options, stats, logger)
    raise SourceUnavailable(f"不支持的数据源/mission 组合: {source}/{mission}")


def select_latest_remote(files: list[RemoteFile]) -> list[RemoteFile]:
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
            selected[item.logical_key] = item
    return sorted([*passthrough, *selected.values()], key=lambda item: str(item.local_rel_path))


class ResolverSession:
    """Own adapters and successful directory caches for one program run."""

    def __init__(
        self,
        options: Options,
        logger: logging.Logger,
    ) -> None:
        self.options = options
        self.logger = logger
        self.stats = ResolveStats()
        self._adapters: dict[tuple[str, str], object] = {}

    def adapter(self, source: str, mission: str):
        key = (source, "archive")
        if key not in self._adapters:
            self._adapters[key] = adapter_for(
                source,
                mission,
                self.options,
                self.stats,
                self.logger,
            )
        return self._adapters[key]


def _short_message(message: object, limit: int = 180) -> str:
    text = " ".join(str(message).split())
    return text if len(text) <= limit else text[: limit - 3] + "..."


def source_label(source: str, mission: str | None = None) -> str:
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
            console.print(f"{prefix}  尝试 {source_label(source, mission)}...")
        try:
            adapter = resolver.adapter(source, mission)
            files = select_latest_remote(adapter.resolve_target(target))
        except AmbiguityError:
            raise
        except DateTargetUnavailable as exc:
            logger.warning("date target unavailable for %s via %s: %s", target.user_path, source, exc)
            if console is not None and options.progress:
                console.print(f"{prefix}  {source_label(source, mission)} 无该时间数据，跳过")
            continue
        except SourceUnavailable as exc:
            logger.warning("source unavailable for group target=%s source=%s: %s", target.user_path, source, exc)
            if console is not None and options.progress:
                console.print(f"{prefix}  {source_label(source, mission)} 读取失败: {_short_message(exc)}")
            raise SourceGroupUnavailable(source, target.user_path, exc) from exc
        except ResolveError:
            raise

        if not files:
            message = f"{source} 正常响应但没有返回文件: {target.user_path}"
            logger.warning(message)
            continue
        if console is not None and options.progress:
            console.print(f"{prefix}  {source_label(source, mission)} 解析到 {len(files)} 个远程文件")
        resolved.extend(files)

    return resolved, resolver.stats
