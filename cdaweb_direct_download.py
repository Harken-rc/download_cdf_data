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
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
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
#   G:/data/mms/mms2/fpi/brst/l2/des-moms/2019/01/...
OUTPUT_ROOT = Path("G:/data")

MAX_WORKERS = 5
RETRIES = 3
TIMEOUT = 60

DIR_PATTERN = re.compile(r'href="([^"/]+)/"', re.IGNORECASE)
FILE_PATTERN = re.compile(r'href="([^"/]+\.cdf)"', re.IGNORECASE)


@dataclass(frozen=True)
class DownloadJob:
    url: str
    out_path: Path
    label: str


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


def fetch_index(url: str) -> str:
    req = urllib.request.Request(url)
    for attempt in range(1, RETRIES + 1):
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT) as response:
                html = response.read().decode("utf-8", errors="replace")
            time.sleep(random.uniform(0.3, 0.5))  # 随机停顿，避免被判定为机器规律抓取
            return html
        except Exception as exc:
            if attempt == RETRIES:
                raise
            print(f"  -> 获取目录失败，正在重试 ({attempt}/{RETRIES}): {exc}")
            time.sleep(2)


def list_dirs(url: str) -> list[str]:
    html = fetch_index(url)
    return sorted(d for d in set(DIR_PATTERN.findall(html)) if d != "..")


def list_files(url: str) -> list[str]:
    html = fetch_index(url)
    return sorted(set(FILE_PATTERN.findall(html)))


def build_jobs() -> list[DownloadJob]:
    jobs: list[DownloadJob] = []
    root_url = data_root_url()
    root_dir = data_root_dir()

    for year in YEARS:
        year_url = f"{root_url}{year}/"
        for month in MONTHS:
            month_text = f"{month:02d}"
            month_url = f"{year_url}{month_text}/"
            print(f"读取月份目录: {month_url}")

            try:
                day_dirs = list_dirs(month_url)
            except Exception as exc:
                print(f"  -> 获取失败: {exc}")
                continue

            if not day_dirs:
                print("  -> 未找到日目录")
                continue

            for day in day_dirs:
                day_url = f"{month_url}{day}/"
                try:
                    filenames = list_files(day_url)
                except Exception as exc:
                    print(f"  -> 获取失败: {day_url} ({exc})")
                    continue

                if not filenames:
                    continue

                print(f"  -> {year}/{month_text}/{day}: {len(filenames)} 个文件")
                out_dir = root_dir / str(year) / month_text
                for filename in filenames:
                    jobs.append(
                        DownloadJob(
                            url=day_url + filename,
                            out_path=out_dir / filename,
                            label=f"{year}/{month_text}/{filename}",
                        )
                    )

    return jobs


def download_one(job: DownloadJob) -> tuple[str, str]:
    if job.out_path.exists():
        return "skipped", job.label

    job.out_path.parent.mkdir(parents=True, exist_ok=True)
    part_path = job.out_path.with_suffix(job.out_path.suffix + ".part")

    for attempt in range(1, RETRIES + 1):
        try:
            with urllib.request.urlopen(job.url, timeout=TIMEOUT) as response:
                with part_path.open("wb") as handle:
                    shutil.copyfileobj(response, handle)
            part_path.replace(job.out_path)
            return "downloaded", job.label
        except Exception as exc:
            if part_path.exists():
                part_path.unlink()
            if attempt == RETRIES:
                return "failed", f"{job.label} ({exc})"
            time.sleep(2)

    return "failed", job.label


def main() -> None:
    print("清理代理环境变量，确保直连 LASP SDC...")
    clear_proxy_env()

    print(f"官网目录: {data_root_url()}")
    print(f"保存根目录: {data_root_dir()}")

    jobs = build_jobs()
    if not jobs:
        print("没有可下载文件。")
        return

    print(f"共 {len(jobs)} 个文件任务，开始并行下载（最多 {MAX_WORKERS} 个同时下载）...")

    counts = {"downloaded": 0, "skipped": 0, "failed": 0}
    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
        futures = [pool.submit(download_one, job) for job in jobs]
        for index, future in enumerate(as_completed(futures), 1):
            status, message = future.result()
            counts[status] += 1
            print(f"[{index}/{len(jobs)}] {status}: {message}")

    print(
        "全部完成："
        f"下载 {counts['downloaded']}，"
        f"跳过 {counts['skipped']}，"
        f"失败 {counts['failed']}"
    )


if __name__ == "__main__":
    main()
