#!/usr/bin/env python3
from __future__ import annotations
"""
直接从 CDAWeb 公开目录下载 Cluster C1-C3 EDI spin-resolution CDF 文件。

默认行为：
  - 目录：/pub/data/cluster/c*/edi/electron_driftvelo_efield_3dvect_spinreso/
  - 文件：c*_cp_edi_spin_YYYYMMDD_v*.cdf，缺失时才回退到 .cdf.gz
  - 时间范围：直接在代码顶部 START_DATE 和 END_DATE 配置
  - 保存目录：/Volumes/KIOXIA/database/data/cluster/c1/edi/electron_driftvelo_efield_3dvect_spinreso/2008 等
  - 并行：5 个文件同时下载
  - 已有最终文件自动跳过
  - 失败自动重试；下载中断时保留 .part 文件

用法：
    python cluster_csa_efw_gse_2008_download.py
    python cluster_csa_efw_gse_2008_download.py --dry-run
    python cluster_csa_efw_gse_2008_download.py --output-root /mnt/g/database
"""

import argparse
import gzip
import os
import random
import re
import shutil
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path


BASE_ROOT_URL = "https://cdaweb.gsfc.nasa.gov/pub/data/cluster"
SPACECRAFT = ("c1", "c2", "c3")
PRODUCT_DIR = "electron_driftvelo_efield_3dvect_spinreso"

# 可在此处直接修改要下载的精确时间范围，END_DATE 不含。
START_DATE = "2001-01-01"
END_DATE = "2014-01-01"
DEFAULT_WORKERS = 5
DEFAULT_RETRIES = 5
DEFAULT_TIMEOUT = 180
CHUNK_SIZE = 1024 * 1024
USER_AGENT = "cluster-cdaweb-edi-spin-cdf-downloader/1.0"

LINK_RE = re.compile(r'href="([^"]+)"', re.IGNORECASE)
FILENAME_RE = re.compile(
    r"^(?P<spacecraft>c[1-3])_cp_edi_spin_"
    r"(?P<date>[0-9]{8})_v(?P<version>[0-9]+)"
    r"(?P<suffix>\.cdf(?:\.gz)?)$",
    re.IGNORECASE,
)
FORMAT_PRIORITY = {".cdf": 0, ".cdf.gz": 1}


@dataclass(frozen=True)
class DownloadJob:
    spacecraft: str
    file_date: datetime
    file_name: str
    output_path: Path
    url: str


@dataclass(frozen=True)
class DownloadResult:
    status: str
    file_name: str
    output_path: Path
    bytes_written: int
    message: str


def clear_proxy_env() -> None:
    """清除代理环境变量，确保请求直连 CDAWeb。"""
    for key in (
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "http_proxy",
        "https_proxy",
        "all_proxy",
    ):
        os.environ.pop(key, None)


def human_bytes(n: int | float) -> str:
    value = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(value) < 1024.0:
            return f"{value:.1f} {unit}"
        value /= 1024.0
    return f"{value:.1f} PB"


def finish_time() -> str:
    return datetime.now().strftime("%H:%M:%S")


def parse_date(value: str) -> datetime:
    text = str(value).strip()
    if "T" in text:
        text = text.split("T", 1)[0]
    return datetime.strptime(text, "%Y-%m-%d")


def year_values(start_date: str, end_date: str) -> range:
    start = parse_date(start_date)
    end = parse_date(end_date)
    if end <= start:
        raise RuntimeError(f"END_DATE 必须晚于 START_DATE: {start_date} -> {end_date}")
    last_year = end.year - 1 if (end.month, end.day) == (1, 1) else end.year
    return range(start.year, last_year + 1)


def data_year_url(spacecraft: str, year: int) -> str:
    parts = [
        BASE_ROOT_URL.rstrip("/"),
        spacecraft,
        "edi",
        PRODUCT_DIR,
        str(year),
    ]
    return "/".join(parts) + "/"


def fetch_index(url: str, timeout: int) -> str | None:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None
        detail = exc.read().decode("utf-8", errors="replace")[:1000]
        raise RuntimeError(f"目录读取失败: HTTP {exc.code}: {detail}") from exc


def file_choice_key(filename: str) -> tuple[int, int]:
    match = FILENAME_RE.match(filename)
    if not match:
        raise RuntimeError(f"内部错误：无法解析文件名 {filename}")
    suffix = match.group("suffix").lower()
    return FORMAT_PRIORITY[suffix], -int(match.group("version"))


def parse_file_date(filename: str) -> datetime:
    match = FILENAME_RE.match(filename)
    if not match:
        raise RuntimeError(f"内部错误：无法解析文件名 {filename}")
    return datetime.strptime(match.group("date"), "%Y%m%d")


def build_jobs(start_date: str, end_date: str, output_root: Path, timeout: int) -> list[DownloadJob]:
    start = parse_date(start_date)
    end = parse_date(end_date)
    choices: dict[tuple[str, str], str] = {}

    for spacecraft in SPACECRAFT:
        for year in year_values(start_date, end_date):
            url = data_year_url(spacecraft, year)
            print(f"  读取目录: {url}")
            sys.stdout.flush()

            html = fetch_index(url, timeout)
            if html is None:
                print(f"  -> 目录不存在，跳过: {url}")
                continue

            for href in LINK_RE.findall(html):
                filename = urllib.parse.unquote(href.rsplit("/", 1)[-1])
                match = FILENAME_RE.match(filename)
                if not match:
                    continue
                if match.group("spacecraft").lower() != spacecraft:
                    continue

                file_date = parse_file_date(filename)
                if not (start <= file_date < end):
                    continue

                key = (spacecraft, file_date.strftime("%Y%m%d"))
                current = choices.get(key)
                if current is None or file_choice_key(filename) < file_choice_key(current):
                    choices[key] = filename

    jobs: list[DownloadJob] = []
    for (spacecraft, date_text), filename in sorted(choices.items()):
        year = date_text[:4]
        url = data_year_url(spacecraft, int(year)) + urllib.parse.quote(filename)
        output_path = output_root / spacecraft / "edi" / PRODUCT_DIR / year / filename
        jobs.append(
            DownloadJob(
                spacecraft=spacecraft,
                file_date=datetime.strptime(date_text, "%Y%m%d"),
                file_name=filename,
                output_path=output_path,
                url=url,
            )
        )

    return jobs


def read_payload_prefix(path: Path, size: int = 512) -> bytes:
    if not path.name.lower().endswith((".gz", ".gz.part")):
        with path.open("rb") as handle:
            return handle.read(size)

    with path.open("rb") as handle:
        magic = handle.read(2)
    if magic != b"\x1f\x8b":
        raise RuntimeError("返回内容不是 gzip 文件，可能是服务器错误页")

    try:
        with gzip.open(path, "rb") as handle:
            return handle.read(size)
    except OSError as exc:
        raise RuntimeError("返回内容不是有效 gzip 文件") from exc


def validate_download(path: Path) -> None:
    prefix = read_payload_prefix(path)
    if prefix.lstrip().startswith((b"<html", b"<!doctype", b"<?xml")):
        raise RuntimeError("服务器返回错误页，不是 CDF 文件")


def download_one(job: DownloadJob, retries: int, timeout: int) -> DownloadResult:
    if job.output_path.exists():
        size = job.output_path.stat().st_size
        return DownloadResult("skipped", job.file_name, job.output_path, size, "已存在")

    job.output_path.parent.mkdir(parents=True, exist_ok=True)
    part_path = job.output_path.with_name(job.output_path.name + ".part")
    last_error = ""

    for attempt in range(1, retries + 1):
        resume_from = part_path.stat().st_size if part_path.exists() else 0
        headers = {"User-Agent": USER_AGENT}
        if resume_from:
            headers["Range"] = f"bytes={resume_from}-"

        request = urllib.request.Request(job.url, headers=headers)
        mode = "ab" if resume_from else "wb"

        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                status = response.getcode()
                content_type = response.headers.get("Content-Type", "")

                if resume_from and status == 200:
                    mode = "wb"
                    resume_from = 0
                elif status not in (200, 206):
                    raise RuntimeError(f"HTTP {status}")

                if "text/html" in content_type.lower():
                    preview = response.read(1000).decode("utf-8", errors="replace")
                    raise RuntimeError(f"服务器返回 HTML: {preview[:200]}")

                with part_path.open(mode) as handle:
                    shutil.copyfileobj(response, handle, length=CHUNK_SIZE)

            validate_download(part_path)
            part_path.replace(job.output_path)
            size = job.output_path.stat().st_size
            return DownloadResult("downloaded", job.file_name, job.output_path, size, "下载完成")

        except Exception as exc:
            last_error = str(exc)
            if attempt < retries:
                sleep_s = min(60, 2 ** attempt) + random.uniform(0.0, 1.0)
                time.sleep(sleep_s)

    return DownloadResult("failed", job.file_name, job.output_path, 0, last_error)


def print_inventory(jobs: list[DownloadJob], output_root: Path) -> None:
    print(f"保存根目录: {output_root}")
    print(f"清单文件数: {len(jobs)}")
    for spacecraft in SPACECRAFT:
        count = sum(1 for job in jobs if job.spacecraft == spacecraft)
        target_dir = output_root / spacecraft / "edi" / PRODUCT_DIR / "[年份]"
        print(f"  {spacecraft}: {count} 个文件 -> {target_dir}")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="从 CDAWeb 下载 Cluster C1-C3 CP EDI SPIN CDF 文件。"
    )
    parser.add_argument(
        "--output-root",
        type=Path,
        default=Path("/Volumes/KIOXIA/database/data/cluster"),
        help="保存根目录，默认 /Volumes/KIOXIA/database/data/cluster",
    )
    parser.add_argument("--workers", type=int, default=DEFAULT_WORKERS, help="并行下载数，默认 5")
    parser.add_argument("--retries", type=int, default=DEFAULT_RETRIES, help="每个文件重试次数")
    parser.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT, help="单次请求超时秒数")
    parser.add_argument("--dry-run", action="store_true", help="只查询清单，不下载")
    parser.add_argument("--limit", type=int, default=0, help="只处理前 N 个任务，便于测试")
    parser.add_argument(
        "--keep-proxy-env",
        action="store_true",
        help="保留 HTTP_PROXY/HTTPS_PROXY 等代理环境变量；默认清除以直连 CDAWeb",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    if args.workers < 1:
        raise SystemExit("--workers 必须 >= 1")
    if args.retries < 1:
        raise SystemExit("--retries 必须 >= 1")

    if not args.keep_proxy_env:
        clear_proxy_env()
        print("代理环境变量已清除：直连 CDAWeb")
    else:
        print("保留代理环境变量")

    print("CDAWeb 目录: " + BASE_ROOT_URL + "/c*/edi/" + PRODUCT_DIR + "/")
    print("文件选择: c*_cp_edi_spin_*.cdf 优先，缺失时才用 .cdf.gz")
    print(f"时间范围: {START_DATE} 至 {END_DATE}")
    print("正在读取 CDAWeb 年目录...")
    sys.stdout.flush()

    try:
        jobs = build_jobs(START_DATE, END_DATE, args.output_root.expanduser(), timeout=args.timeout)
    except RuntimeError as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 1
    if args.limit > 0:
        jobs = jobs[: args.limit]
        print(f"测试限制: 只处理前 {len(jobs)} 个任务")

    if not jobs:
        print("没有找到可下载文件。")
        return 1

    print_inventory(jobs, args.output_root.expanduser())
    if args.dry_run:
        print("dry-run：不下载文件。")
        for job in jobs[:8]:
            print(f"  {job.spacecraft} {job.file_date:%Y-%m-%d} -> {job.output_path}")
        return 0

    print(f"开始下载：最多 {args.workers} 并行，每个文件最多重试 {args.retries} 次")
    counts = {"downloaded": 0, "skipped": 0, "failed": 0}
    failures: list[DownloadResult] = []

    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures = {pool.submit(download_one, job, args.retries, args.timeout): job for job in jobs}
        for index, future in enumerate(as_completed(futures), 1):
            result = future.result()
            counts[result.status] += 1
            if result.status == "failed":
                failures.append(result)
                print(
                    f"[{index}/{len(jobs)}] {finish_time()}  下载失败  "
                    f"{result.file_name}  ({result.message})"
                )
            elif result.status == "skipped":
                print(
                    f"[{index}/{len(jobs)}] {finish_time()}  已存在跳过  "
                    f"{result.file_name}  ({human_bytes(result.bytes_written)})"
                )
            else:
                print(
                    f"[{index}/{len(jobs)}] {finish_time()}  下载完成  "
                    f"{result.file_name}  ({human_bytes(result.bytes_written)})"
                )

    print(
        "全部完成："
        f"下载 {counts['downloaded']}，"
        f"跳过 {counts['skipped']}，"
        f"失败 {counts['failed']}"
    )

    if failures:
        print("失败文件：")
        for result in failures:
            print(f"  {result.file_name}: {result.message}")
        return 1

    return 0


if __name__ == "__main__":
    sys.exit(main())
