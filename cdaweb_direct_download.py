#!/usr/bin/env python3
"""
直接从 MMS SDC 官网下载 MMS 文件，不走 NASA/CDAWeb 通道。

当前配置下载：
  https://lasp.colorado.edu/mms/sdc/public/data/mms2/fpi/brst/l2/des-moms/

本地目录按官网目录保存，例如：
  .../mms2/fpi/brst/l2/des-moms/2019/01/01/file.cdf
"""

from __future__ import annotations

import os
import random
import re
import shutil
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

# =========================
# CONFIG
# =========================

BASE_ROOT_URL = "https://lasp.colorado.edu/mms/sdc/public/data"

SPACECRAFT = "mms2"
INSTRUMENT = "fpi"
DATA_RATE = "brst"
LEVEL = "l2"
PRODUCT = "des-moms"

# 按需修改年份和月份。MONTHS = range(1, 13) 表示全年 1-12 月。
YEARS = [2019, 2020]
MONTHS = range(1, 13)

# 文件最终下载到:
#   /mnt/g/data/mms/mms2/fpi/brst/l2/des-moms/2019/01/01/...
OUTPUT_ROOT = Path("/mnt/g/data")

MAX_WORKERS = 5
RETRIES = 3
TIMEOUT = 60

DIR_PATTERN = re.compile(r'href="([^"/]+)/"', re.IGNORECASE)
FILE_PATTERN = re.compile(r'href="([^"/]+\.cdf)"', re.IGNORECASE)
MMS_FILE_PATTERN = re.compile(
    r"^(?P<spacecraft>mms[1-4])_"
    r"(?P<instrument>[^_]+)_"
    r"(?P<data_rate>[^_]+)_"
    r"(?P<level>l[0-9A-Za-z]+)_"
    r"(?P<datatype>[^_]+)_"
    r"(?P<timestamp>[0-9]{8,14})_"
    r"v(?P<version>[0-9]+(?:\.[0-9]+)*)"
    r"(?P<suffix>\..*)?$",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class MmsFileInfo:
    spacecraft: str
    instrument: str
    data_rate: str
    level: str
    datatype: str
    timestamp: str
    version_text: str
    version: tuple[int, ...]
    suffix: str
    year: str
    month: str
    day: str


@dataclass(frozen=True)
class DownloadJob:
    url: str
    out_path: Path
    out_path_key: str
    file_name: str
    info: MmsFileInfo


@dataclass(frozen=True)
class LocalFile:
    path: Path
    path_key: str
    info: MmsFileInfo


@dataclass(frozen=True)
class DownloadTask:
    job: DownloadJob
    local_versions: tuple[LocalFile, ...]


@dataclass
class BuildStats:
    directory_failed: int = 0
    cloud_lower_version_skipped: int = 0
    cloud_unrecognized: int = 0


@dataclass
class DownloadResult:
    status: str
    file_name: str
    downloaded: int = 0
    skipped: int = 0
    skipped_same_version: int = 0
    skipped_newer_exists: int = 0
    failed: int = 0
    replaced: int = 0
    removed_lower: int = 0
    error: str = ""


VersionIndex = dict[tuple[str, ...], dict[str, LocalFile]]


def clear_proxy_env() -> None:
    """清除本地代理环境变量，确保直连 LASP SDC。"""
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
        os.environ.pop(key, None)


def data_root_url() -> str:
    parts = [
        BASE_ROOT_URL.rstrip("/"),
        SPACECRAFT,
        INSTRUMENT,
        DATA_RATE,
        LEVEL,
        PRODUCT,
    ]
    return "/".join(parts) + "/"


def data_root_dir() -> Path:
    return OUTPUT_ROOT / "mms" / SPACECRAFT / INSTRUMENT / DATA_RATE / LEVEL / PRODUCT


def parse_mms_filename(filename: str) -> MmsFileInfo | None:
    match = MMS_FILE_PATTERN.match(filename)
    if not match:
        return None

    timestamp = match.group("timestamp")
    try:
        parsed_date = datetime.strptime(timestamp[:8], "%Y%m%d")
    except ValueError:
        return None

    return MmsFileInfo(
        spacecraft=match.group("spacecraft").lower(),
        instrument=match.group("instrument").lower(),
        data_rate=match.group("data_rate").lower(),
        level=match.group("level").lower(),
        datatype=match.group("datatype").lower(),
        timestamp=timestamp,
        version_text=match.group("version"),
        version=tuple(int(part) for part in match.group("version").split(".")),
        suffix=(match.group("suffix") or "").lower(),
        year=f"{parsed_date.year:04d}",
        month=f"{parsed_date.month:02d}",
        day=f"{parsed_date.day:02d}",
    )


def logical_file_key(info: MmsFileInfo) -> tuple[str, str, str, str, str, str, str]:
    return (
        info.spacecraft,
        info.instrument,
        info.data_rate,
        info.level,
        info.datatype,
        info.timestamp,
        info.suffix,
    )


def compare_versions(left: tuple[int, ...], right: tuple[int, ...]) -> int:
    max_len = max(len(left), len(right))
    for index in range(max_len):
        left_part = left[index] if index < len(left) else 0
        right_part = right[index] if index < len(right) else 0
        if left_part > right_part:
            return 1
        if left_part < right_part:
            return -1
    return 0


def path_key(path: Path) -> str:
    return str(path.absolute())


def target_path(filename: str, info: MmsFileInfo) -> Path:
    return data_root_dir() / info.year / info.month / info.day / filename


def fetch_index(url: str) -> str:
    request = urllib.request.Request(url)
    for attempt in range(1, RETRIES + 1):
        try:
            with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
                html = response.read().decode("utf-8", errors="replace")
            time.sleep(random.uniform(0.3, 0.5))
            return html
        except Exception:
            if attempt == RETRIES:
                raise
            time.sleep(2)
    raise RuntimeError(f"目录读取失败: {url}")


def list_dirs(url: str) -> list[str]:
    html = fetch_index(url)
    return sorted(
        urllib.parse.unquote(name)
        for name in set(DIR_PATTERN.findall(html))
        if name != ".."
    )


def list_files(url: str) -> list[str]:
    html = fetch_index(url)
    return sorted(
        urllib.parse.unquote(name)
        for name in set(FILE_PATTERN.findall(html))
    )


def select_latest_files(filenames: list[str], stats: BuildStats) -> list[tuple[str, MmsFileInfo]]:
    selected: dict[tuple[str, ...], tuple[str, MmsFileInfo]] = {}

    for filename in filenames:
        info = parse_mms_filename(filename)
        if info is None:
            stats.cloud_unrecognized += 1
            continue

        key = logical_file_key(info)
        current = selected.get(key)
        if current is None:
            selected[key] = (filename, info)
            continue

        if compare_versions(info.version, current[1].version) > 0:
            stats.cloud_lower_version_skipped += 1
            selected[key] = (filename, info)
        else:
            stats.cloud_lower_version_skipped += 1

    return sorted(selected.values(), key=lambda item: item[0])


def build_jobs() -> tuple[list[DownloadJob], BuildStats]:
    jobs: list[DownloadJob] = []
    stats = BuildStats()
    root_url = data_root_url()
    month_targets = [(year, month) for year in YEARS for month in MONTHS]
    total_months = len(month_targets)

    for month_index, (year, month) in enumerate(month_targets, start=1):
        year_url = f"{root_url}{year}/"
        month_text = f"{month:02d}"
        month_url = f"{year_url}{month_text}/"
        print(f"清单 {month_index}/{total_months} {year}/{month_text}", flush=True)

        try:
            day_dirs = list_dirs(month_url)
        except Exception:
            stats.directory_failed += 1
            continue

        for day in day_dirs:
            day_url = f"{month_url}{day}/"
            print(f"清单 {year}/{month_text}/{day}", flush=True)
            try:
                filenames = list_files(day_url)
            except Exception:
                stats.directory_failed += 1
                continue

            for filename, info in select_latest_files(filenames, stats):
                out_path = target_path(filename, info)
                jobs.append(
                    DownloadJob(
                        url=day_url + urllib.parse.quote(filename),
                        out_path=out_path,
                        out_path_key=path_key(out_path),
                        file_name=filename,
                        info=info,
                    )
                )

    return jobs, stats


def add_to_index(index: VersionIndex, path: Path, info: MmsFileInfo) -> None:
    record = LocalFile(path=path, path_key=path_key(path), info=info)
    index.setdefault(logical_file_key(info), {})[record.path_key] = record


def collect_index_dirs(jobs: list[DownloadJob]) -> list[Path]:
    dirs: dict[str, Path] = {}
    for job in jobs:
        dirs[job.out_path_key.rsplit("/", 1)[0]] = job.out_path.parent
    return list(dirs.values())


def build_local_index(jobs: list[DownloadJob]) -> VersionIndex:
    index: VersionIndex = {}
    for directory in sorted(collect_index_dirs(jobs), key=path_key):
        if not directory.is_dir():
            continue

        for path in directory.iterdir():
            if not path.is_file():
                continue

            info = parse_mms_filename(path.name)
            if info is None:
                continue
            add_to_index(index, path, info)

    return index


def build_tasks(jobs: list[DownloadJob], index: VersionIndex) -> list[DownloadTask]:
    tasks = []
    for job in jobs:
        local_versions = tuple(index.get(logical_file_key(job.info), {}).values())
        tasks.append(DownloadTask(job=job, local_versions=local_versions))
    return tasks


def remove_files(files: list[LocalFile]) -> int:
    removed = 0
    seen: set[str] = set()
    for local_file in files:
        if local_file.path_key in seen:
            continue
        seen.add(local_file.path_key)

        try:
            local_file.path.unlink()
            removed += 1
        except FileNotFoundError:
            pass
    return removed


def download_to_path(job: DownloadJob) -> None:
    job.out_path.parent.mkdir(parents=True, exist_ok=True)
    part_path = job.out_path.with_suffix(job.out_path.suffix + ".part")

    for attempt in range(1, RETRIES + 1):
        try:
            with urllib.request.urlopen(job.url, timeout=TIMEOUT) as response:
                with part_path.open("wb") as handle:
                    shutil.copyfileobj(response, handle)
            part_path.replace(job.out_path)
            return
        except Exception:
            if part_path.exists():
                part_path.unlink()
            if attempt == RETRIES:
                raise
            time.sleep(2)


def download_one(task: DownloadTask) -> DownloadResult:
    job = task.job
    local_versions = list(task.local_versions)

    try:
        newer = [
            record
            for record in local_versions
            if compare_versions(record.info.version, job.info.version) > 0
        ]
        same_version = [
            record
            for record in local_versions
            if compare_versions(record.info.version, job.info.version) == 0
        ]
        older = [
            record
            for record in local_versions
            if compare_versions(record.info.version, job.info.version) < 0
        ]

        if newer:
            newest = sorted(newer, key=lambda record: record.info.version, reverse=True)[0]
            removed = remove_files(
                [
                    record
                    for record in local_versions
                    if compare_versions(record.info.version, newest.info.version) < 0
                ]
            )
            return DownloadResult(
                status="skipped",
                file_name=job.file_name,
                skipped=1,
                skipped_newer_exists=1,
                removed_lower=removed,
            )

        if same_version:
            removed = remove_files(older)
            return DownloadResult(
                status="skipped",
                file_name=job.file_name,
                skipped=1,
                skipped_same_version=1,
                removed_lower=removed,
            )

        download_to_path(job)
        removed = remove_files(older)
        return DownloadResult(
            status="downloaded",
            file_name=job.file_name,
            downloaded=1,
            replaced=1 if removed else 0,
            removed_lower=removed,
        )
    except Exception as exc:
        return DownloadResult(
            status="failed",
            file_name=job.file_name,
            failed=1,
            error=str(exc),
        )


def status_text(status: str) -> str:
    if status == "downloaded":
        return "下载完成"
    if status == "skipped":
        return "跳过"
    return "失败"


def main() -> None:
    clear_proxy_env()

    jobs, build_stats = build_jobs()
    if not jobs:
        print(
            "全部完成："
            "已完成 0，"
            "未完成 0，"
            "下载完成 0，"
            "跳过 0，"
            "失败 0，"
            f"目录失败 {build_stats.directory_failed}，"
            f"云端低版本跳过 {build_stats.cloud_lower_version_skipped}，"
            f"云端无法识别 {build_stats.cloud_unrecognized}"
        )
        return

    local_index = build_local_index(jobs)
    tasks = build_tasks(jobs, local_index)
    total = len(tasks)
    counts = {
        "downloaded": 0,
        "skipped": 0,
        "skipped_same_version": 0,
        "skipped_newer_exists": 0,
        "failed": 0,
        "replaced": 0,
        "removed_lower": 0,
    }

    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
        futures = [pool.submit(download_one, task) for task in tasks]
        for index, future in enumerate(as_completed(futures), 1):
            result = future.result()
            counts["downloaded"] += result.downloaded
            counts["skipped"] += result.skipped
            counts["skipped_same_version"] += result.skipped_same_version
            counts["skipped_newer_exists"] += result.skipped_newer_exists
            counts["failed"] += result.failed
            counts["replaced"] += result.replaced
            counts["removed_lower"] += result.removed_lower

            suffix = f" {result.error}" if result.error else ""
            print(
                f"{index}/{total} {total - index} "
                f"{status_text(result.status)} {result.file_name}{suffix}",
                flush=True,
            )

    print(
        "全部完成："
        f"已完成 {total - counts['failed']}，"
        f"未完成 {counts['failed']}，"
        f"下载完成 {counts['downloaded']}，"
        f"跳过 {counts['skipped']}，"
        f"失败 {counts['failed']}，"
        f"替换低版本 {counts['replaced']}，"
        f"清理低版本 {counts['removed_lower']}，"
        f"跳过同版本 {counts['skipped_same_version']}，"
        f"跳过已有高版本 {counts['skipped_newer_exists']}，"
        f"目录失败 {build_stats.directory_failed}，"
        f"云端低版本跳过 {build_stats.cloud_lower_version_skipped}，"
        f"云端无法识别 {build_stats.cloud_unrecognized}"
    )


if __name__ == "__main__":
    main()
