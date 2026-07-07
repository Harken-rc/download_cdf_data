#!/usr/bin/env python3
from __future__ import annotations
"""
下载 ESA Cluster Science Archive 的 Cluster EDI spin-resolution electron
drift velocity / electric field 数据。

默认行为：
  - 数据集：C1-C3_CE_EDI_PP_CDF，缺失时回退到 C1-C3_CP_EDI_SPIN
  - 时间范围：直接在代码顶部 START_DATE 和 END_DATE 配置
  - 保存目录：/Volumes/KIOXIA/database/data/cluster/c1/edi/electron_driftvelo_efield_3dvect_spinreso/2008 等（自动按年份分类）
  - 通道：官方 csa-sl-tap TAP 清单 + csa-sl-tap/data streamed 直连数据接口
  - 格式优先级：.cdf -> .cdf.gz -> .cef -> .cef.gz
  - 并行：5 个文件同时下载
  - 已有最终文件自动跳过
  - 失败自动重试；下载中断时保留 .part 文件

重要：
  CDF 侧使用 C*_CE_EDI_PP_CDF；CEF 回退侧使用 C*_CP_EDI_SPIN。两者都
  对应 GSE spin-resolution electron drift velocity / electric field 产品。
  ESA CSA 当前没有 C4 的该 EDI spin-resolution 数据集。

注意：CSA streamed 接口当前会忽略 HTTP Range，并返回 200 全文件。
脚本仍会在服务器返回 206 时续接 .part；如果服务器忽略 Range，则重下当前
.part 文件。这是该直连接口能提供的最稳妥断点策略。

用法：
    python cluster_csa_efw_gse_2008_download.py
    python cluster_csa_efw_gse_2008_download.py --dry-run
    python cluster_csa_efw_gse_2008_download.py --output-root /path/to/Downloads
"""

import argparse
import gzip
import json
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


CSA_TAP_SYNC_URL = "https://csa.esac.esa.int/csa-sl-tap/tap/sync"
CSA_DATA_URL = "https://csa.esac.esa.int/csa-sl-tap/data"

DATASETS = {
    "c1": ("C1_CE_EDI_PP_CDF", "C1_CP_EDI_SPIN"),
    "c2": ("C2_CE_EDI_PP_CDF", "C2_CP_EDI_SPIN"),
    "c3": ("C3_CE_EDI_PP_CDF", "C3_CP_EDI_SPIN"),
}
PRODUCT_DIR = "electron_driftvelo_efield_3dvect_spinreso"
FORMAT_PRIORITY = {
    ("cdf", False): 0,
    ("cdf", True): 1,
    ("cef", False): 2,
    ("cef", True): 3,
}

# 可在此处直接修改要下载的精确时间范围
START_DATE = "2001-01-01T00:00:00.000Z"
END_DATE = "2014-01-01T00:00:00.000Z"
DEFAULT_WORKERS = 5
DEFAULT_RETRIES = 5
DEFAULT_TIMEOUT = 180
CHUNK_SIZE = 1024 * 1024
USER_AGENT = "cluster-csa-edi-spin-cdf-downloader/1.0"
_VERSION_RE = re.compile(r"_V([0-9]+)(?=\.)", re.IGNORECASE)


@dataclass(frozen=True)
class DownloadAttempt:
    dataset_id: str
    file_name: str
    file_type: str
    output_path: Path
    url: str


@dataclass(frozen=True)
class DownloadJob:
    spacecraft: str
    start_time: str
    end_time: str
    expected_size: int
    attempts: tuple[DownloadAttempt, ...]


@dataclass(frozen=True)
class DownloadResult:
    status: str
    file_name: str
    output_path: Path
    bytes_written: int
    message: str


def clear_proxy_env() -> None:
    """清除代理环境变量，确保请求直连 CSA。"""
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


def normalize_csa_time(value: str) -> str:
    text = str(value).strip()
    if text.endswith("Z"):
        text = text[:-1]
    if "." in text:
        text = text.split(".", 1)[0]
    return text + "Z"


def parse_csa_time(value: str) -> datetime:
    text = str(value).strip()
    if text.endswith("Z"):
        text = text[:-1]
    if "." in text:
        text = text.split(".", 1)[0]
    return datetime.strptime(text, "%Y-%m-%dT%H:%M:%S")


def yearly_ranges(start_date: str, end_date: str) -> list[tuple[str, str]]:
    start = parse_csa_time(start_date)
    end = parse_csa_time(end_date)
    if end <= start:
        raise RuntimeError(f"END_DATE 必须晚于 START_DATE: {start_date} -> {end_date}")

    ranges: list[tuple[str, str]] = []
    cur = start
    while cur < end:
        next_year = datetime(cur.year + 1, 1, 1)
        nxt = min(next_year, end)
        ranges.append((cur.strftime("%Y-%m-%dT%H:%M:%S.000Z"), nxt.strftime("%Y-%m-%dT%H:%M:%S.000Z")))
        cur = nxt
    return ranges


def all_dataset_ids() -> list[str]:
    return [dataset_id for candidates in DATASETS.values() for dataset_id in candidates]


def base_inventory_filename(file_name: str, extension: str | None) -> str:
    name = str(file_name)
    if name.lower().endswith(".gz"):
        name = name[:-3]
    if not name.lower().endswith((".cdf", ".cdf.gz", ".cef", ".cef.gz")):
        raise RuntimeError(f"CSA 清单文件不是支持的 CDF/CEF: {name}")
    if not name.lower().endswith((".cdf", ".cef")):
        raise RuntimeError(f"CSA 清单文件不是支持的 CDF/CEF: {name} ({extension})")
    return name


def file_type_from_name(file_name: str, file_type: str) -> str:
    lower_name = file_name.lower()
    if lower_name.endswith(".cdf"):
        kind = "cdf"
    elif lower_name.endswith(".cef"):
        kind = "cef"
    else:
        raise RuntimeError(f"无法识别文件格式: {file_name}")

    declared = str(file_type or "").strip().lower()
    if declared and declared != kind:
        raise RuntimeError(f"CSA 清单格式字段与文件名不一致: {file_name} ({declared})")
    return kind


def row_is_compressed(row: dict, file_name: str, extension: str | None) -> bool:
    ext = str(extension or "").strip().lower()
    compressed = str(row.get("compressed") or "").strip()
    return file_name.lower().endswith(".gz") or ext.endswith(".gz") or compressed == "1"


def file_version(file_name: str) -> int:
    match = _VERSION_RE.search(file_name)
    if not match:
        return -1
    return int(match.group(1))


def row_attempt_choices(row: dict) -> list[tuple[int, int, dict, str, str, bool]]:
    source_name = str(row["file_name"])
    extension = row.get("extension")
    base_name = base_inventory_filename(source_name, extension)
    file_type = file_type_from_name(base_name, str(row.get("file_type") or ""))
    version = file_version(base_name)

    choices = [
        (FORMAT_PRIORITY[(file_type, False)], version, row, base_name, file_type, False)
    ]
    if row_is_compressed(row, source_name, extension):
        choices.append(
            (FORMAT_PRIORITY[(file_type, True)], version, row, base_name + ".gz", file_type, True)
        )
    return choices


def select_preferred_attempts(rows: list[dict]) -> list[list[tuple[dict, str, str, bool]]]:
    grouped: dict[tuple[str, str], dict[int, tuple[int, int, dict, str, str, bool]]] = {}

    for row in rows:
        dataset_id = str(row["dataset_id"])
        spacecraft = dataset_id.split("_", 1)[0].lower()
        start_time = normalize_csa_time(str(row["file_start_date"]))
        group_key = (spacecraft, start_time)
        candidates = grouped.setdefault(group_key, {})

        for priority, version, row, final_name, file_type, gzip_output in row_attempt_choices(row):
            current = candidates.get(priority)
            if current is None or version > current[1]:
                candidates[priority] = (priority, version, row, final_name, file_type, gzip_output)

    ordered_groups: list[list[tuple[dict, str, str, bool]]] = []
    for group_key in sorted(grouped):
        attempts = [
            (row, final_name, file_type, gzip_output)
            for _priority, _version, row, final_name, file_type, gzip_output
            in sorted(grouped[group_key].values(), key=lambda item: item[0])
        ]
        ordered_groups.append(attempts)
    return ordered_groups


def tap_query(query: str, timeout: int) -> dict:
    params = {
        "REQUEST": "doQuery",
        "LANG": "ADQL",
        "FORMAT": "JSON",
        "PHASE": "RUN",
        "QUERY": " ".join(query.split()),
    }
    url = CSA_TAP_SYNC_URL + "?" + urllib.parse.urlencode(params)
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})

    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = response.read()
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:1000]
        raise RuntimeError(f"TAP 查询失败: HTTP {exc.code}: {detail}") from exc

    try:
        payload = json.loads(body.decode("utf-8"))
    except json.JSONDecodeError as exc:
        preview = body[:1000].decode("utf-8", errors="replace")
        raise RuntimeError(f"TAP 返回内容不是 JSON: {preview}") from exc

    if "metadata" not in payload or "data" not in payload:
        raise RuntimeError(f"TAP 返回结构异常: {payload}")
    return payload


def rows_from_tap(payload: dict) -> list[dict]:
    names = [item["name"].lower() for item in payload["metadata"]]
    return [dict(zip(names, row)) for row in payload["data"]]


def build_data_url(
    dataset_id: str,
    start_time: str,
    end_time: str,
    delivery_format: str,
    gzip_output: bool,
) -> str:
    params = {
        "RETRIEVAL_TYPE": "product",
        "RETRIEVAL_ACCESS": "streamed",
        "DATASET_ID": dataset_id,
        "START_DATE": normalize_csa_time(start_time),
        "END_DATE": normalize_csa_time(end_time),
        "DELIVERY_FORMAT": delivery_format,
        "GZIP": "1" if gzip_output else "0",
    }
    return CSA_DATA_URL + "?" + urllib.parse.urlencode(params)


def build_jobs(start_date: str, end_date: str, output_root: Path, timeout: int) -> list[DownloadJob]:
    jobs: list[DownloadJob] = []
    rows: list[dict] = []
    ranges = yearly_ranges(start_date, end_date)

    # CSA TAP 会对十多年、多数据集的一次性清单查询返回 408，按数据集和年份拆小查询更稳。
    for dataset_id in all_dataset_ids():
        for chunk_start, chunk_end in ranges:
            print(f"  查询清单: {dataset_id} {chunk_start[:10]} -> {chunk_end[:10]}")
            sys.stdout.flush()
            query = f"""
                SELECT dataset_id, file_name, file_size, file_start_date, file_end_date,
                       file_type,
                       extension, compressed
                FROM csa.file
                WHERE dataset_id = '{dataset_id}'
                  AND file_start_date >= '{chunk_start}'
                  AND file_start_date < '{chunk_end}'
                ORDER BY file_start_date
            """

            payload = tap_query(query, timeout=timeout)
            rows.extend(rows_from_tap(payload))

    selected_groups = select_preferred_attempts(rows)

    for attempts_data in selected_groups:
        first_row = attempts_data[0][0]
        spacecraft = str(first_row["dataset_id"]).split("_", 1)[0].lower()
        start_time = str(first_row["file_start_date"])
        end_time = str(first_row["file_end_date"])
        year_str = start_time[:4]
        attempts: list[DownloadAttempt] = []
        for row, final_name, file_type, gzip_output in attempts_data:
            dataset_id = str(row["dataset_id"])
            row_start_time = str(row["file_start_date"])
            row_end_time = str(row["file_end_date"])
            output_path = output_root / spacecraft / "edi" / PRODUCT_DIR / year_str / final_name
            attempts.append(
                DownloadAttempt(
                    dataset_id=dataset_id,
                    file_name=final_name,
                    file_type=file_type,
                    output_path=output_path,
                    url=build_data_url(dataset_id, row_start_time, row_end_time, file_type.upper(), gzip_output),
                )
            )

        jobs.append(
            DownloadJob(
                spacecraft=spacecraft,
                start_time=start_time,
                end_time=end_time,
                expected_size=int(first_row.get("file_size") or 0),
                attempts=tuple(attempts),
            )
        )

    return jobs


def read_payload_prefix(path: Path, size: int = 4096) -> bytes:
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


def validate_download(path: Path, expected_file_type: str, response_filename: str | None = None) -> None:
    expected = expected_file_type.lower()
    if expected not in {"cdf", "cef"}:
        raise RuntimeError(f"内部错误：预期下载格式不是 CDF/CEF: {expected_file_type}")
    if response_filename and f".{expected}" not in response_filename.lower():
        raise RuntimeError(f"服务器响应文件名不是 {expected.upper()}: {response_filename}")

    prefix = read_payload_prefix(path)
    prefix_upper = prefix.upper()

    if prefix.lstrip().startswith((b"<html", b"<!doctype", b"<?xml")):
        raise RuntimeError(f"服务器返回错误页，不是 {expected.upper()} 文件")

    if expected == "cef":
        if not (
            b"CEF ASCII FILE" in prefix_upper
            or b"CSA MERGED CEF FILE" in prefix_upper
            or (b"FILE_FORMAT_VERSION" in prefix_upper and b"CEF" in prefix_upper)
        ):
            raise RuntimeError("服务器返回内容不像 CEF 文件")
    elif (
        b"CEF ASCII FILE" in prefix_upper
        or b"CSA MERGED CEF FILE" in prefix_upper
        or (b"FILE_FORMAT_VERSION" in prefix_upper and b"CEF" in prefix_upper)
    ):
        raise RuntimeError("服务器返回 CEF 文件，但当前任务期望 CDF")


def download_one(job: DownloadJob, retries: int, timeout: int) -> DownloadResult:
    for attempt in job.attempts:
        if attempt.output_path.exists():
            size = attempt.output_path.stat().st_size
            return DownloadResult("skipped", attempt.file_name, attempt.output_path, size, "已存在")

    first_attempt = job.attempts[0]
    last_error = ""

    for download_attempt in job.attempts:
        download_attempt.output_path.parent.mkdir(parents=True, exist_ok=True)
        part_path = download_attempt.output_path.with_name(download_attempt.output_path.name + ".part")

        for attempt_index in range(1, retries + 1):
            resume_from = part_path.stat().st_size if part_path.exists() else 0
            headers = {"User-Agent": USER_AGENT}
            if resume_from:
                headers["Range"] = f"bytes={resume_from}-"

            request = urllib.request.Request(download_attempt.url, headers=headers)
            mode = "ab" if resume_from else "wb"

            try:
                with urllib.request.urlopen(request, timeout=timeout) as response:
                    status = response.getcode()
                    content_type = response.headers.get("Content-Type", "")
                    response_filename = response.headers.get("Content-Disposition", "")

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

                validate_download(part_path, download_attempt.file_type, response_filename)
                part_path.replace(download_attempt.output_path)
                size = download_attempt.output_path.stat().st_size
                return DownloadResult(
                    "downloaded",
                    download_attempt.file_name,
                    download_attempt.output_path,
                    size,
                    "下载完成",
                )

            except Exception as exc:
                last_error = f"{download_attempt.file_name}: {exc}"
                if isinstance(exc, urllib.error.HTTPError) and exc.code in (400, 404):
                    break
                if attempt_index < retries:
                    sleep_s = min(60, 2 ** attempt_index) + random.uniform(0.0, 1.0)
                    time.sleep(sleep_s)

    return DownloadResult("failed", first_attempt.file_name, first_attempt.output_path, 0, last_error)


def print_inventory(jobs: list[DownloadJob], output_root: Path) -> None:
    total_size = sum(job.expected_size for job in jobs)
    print(f"保存根目录: {output_root}")
    print(f"清单文件数: {len(jobs)}，TAP 原始文件体积估计: {human_bytes(total_size)}")
    for spacecraft in sorted(DATASETS):
        count = sum(1 for job in jobs if job.spacecraft == spacecraft)
        target_dir = output_root / spacecraft / "edi" / PRODUCT_DIR / "[年份]"
        print(f"  {spacecraft}: {count} 个文件 -> {target_dir}")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="下载 ESA CSA Cluster EDI spin-resolution electron drift velocity/electric field 数据。"
    )
    # 时间范围在代码顶部配置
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
        help="保留 HTTP_PROXY/HTTPS_PROXY 等代理环境变量；默认清除以直连 CSA",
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
        print("代理环境变量已清除：直连 CSA")
    else:
        print("保留代理环境变量")

    print("CSA 数据集: " + ", ".join(all_dataset_ids()))
    print("格式优先级: .cdf -> .cdf.gz -> .cef -> .cef.gz")
    print(f"时间范围: {START_DATE} 至 {END_DATE}")
    print("正在查询 CSA TAP 文件清单...")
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
            print(f"  {job.spacecraft} {job.start_time} -> {job.attempts[0].output_path}")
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
