#!/usr/bin/env python3
from __future__ import annotations
"""
下载 ESA Cluster Science Archive 的 C1-C4 EFW 3D Electric field in GSE
(E.B=0, 4 sec resolution) 2008 年数据。

默认行为：
  - 数据集：C1-C4_CP_EFW_L3_E3D_GSE
  - 时间范围：直接在代码顶部 START_DATE 和 END_DATE 配置
  - 保存目录：/Volumes/KIOXIA/database/data/cluster/c1/efw/efield_GSE/2008 等（自动按年份分类）
  - 通道：官方 csa-sl-tap TAP 清单 + csa-sl-tap/data streamed 直连数据接口
  - 格式：只接受 CSA 清单中的真实 .cdf/.cdf.gz 文件
  - 并行：5 个文件同时下载
  - 已有最终文件自动跳过
  - 失败自动重试；下载中断时保留 .part 文件

重要：
  当前 ESA CSA 清单中 C*_CP_EFW_L3_E3D_GSE 是 CEF 数据集，不是 CDF。
  本脚本会拒绝把 .cef/.cef.gz 改名为 .cdf/.cdf.gz；如果 CSA 只提供
  CEF，会直接报错退出。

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
    "c1": "C1_CP_EFW_L3_E3D_GSE",
    "c2": "C2_CP_EFW_L3_E3D_GSE",
    "c3": "C3_CP_EFW_L3_E3D_GSE",
    "c4": "C4_CP_EFW_L3_E3D_GSE",
}

# 可在此处直接修改要下载的精确时间范围
START_DATE = "2008-01-01T00:00:00.000Z"
END_DATE = "2009-01-01T00:00:00.000Z"
DEFAULT_WORKERS = 5
DEFAULT_RETRIES = 5
DEFAULT_TIMEOUT = 180
CHUNK_SIZE = 1024 * 1024
USER_AGENT = "cluster-csa-efw-gse-cdf-downloader/2.0"
REQUIRED_FILE_TYPE = "cdf"


@dataclass(frozen=True)
class DownloadJob:
    dataset_id: str
    spacecraft: str
    file_name: str
    file_type: str
    start_time: str
    end_time: str
    expected_size: int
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


def cdf_inventory_filename(file_name: str, extension: str | None) -> str:
    name = str(file_name)
    ext = str(extension or "")
    if ext.endswith(".gz") and not name.lower().endswith(".gz"):
        name = name + ".gz"
    if not (name.lower().endswith(".cdf") or name.lower().endswith(".cdf.gz")):
        raise RuntimeError(f"CSA 清单文件不是 CDF: {name}")
    return name


def require_cdf_inventory(rows: list[dict]) -> None:
    non_cdf: dict[tuple[str, str, str], int] = {}
    examples: list[str] = []

    for row in rows:
        dataset_id = str(row.get("dataset_id") or "")
        file_name = str(row.get("file_name") or "")
        file_type = str(row.get("file_type") or "").strip().lower()
        extension = str(row.get("extension") or "").strip().lower()
        looks_like_cdf = (
            file_type == REQUIRED_FILE_TYPE
            and (file_name.lower().endswith(".cdf") or file_name.lower().endswith(".cdf.gz"))
            and ".cdf" in extension
        )
        if looks_like_cdf:
            continue

        key = (dataset_id, file_type or "<empty>", extension or "<empty>")
        non_cdf[key] = non_cdf.get(key, 0) + 1
        if len(examples) < 4:
            examples.append(f"{dataset_id}: {file_name} ({file_type}, {extension})")

    if not non_cdf:
        return

    summary = [
        f"{dataset_id}: file_type={file_type}, extension={extension}, files={count}"
        for (dataset_id, file_type, extension), count in sorted(non_cdf.items())
    ]
    raise RuntimeError(
        "ESA CSA 清单显示目标数据不是 CDF；拒绝下载 CEF 或把 CEF 改名为 CDF。\n"
        + "非 CDF 清单摘要:\n  "
        + "\n  ".join(summary[:12])
        + ("\n  ..." if len(summary) > 12 else "")
        + "\n示例:\n  "
        + "\n  ".join(examples)
        + "\n如果必须使用 CDF，需要选择 ESA CSA 中真实 file_extension='cdf' 的数据集，"
        + "或在单独流程里显式做 CEF 到 CDF 的格式转换。"
    )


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
    gzip_output: bool,
) -> str:
    params = {
        "RETRIEVAL_TYPE": "product",
        "RETRIEVAL_ACCESS": "streamed",
        "DATASET_ID": dataset_id,
        "START_DATE": normalize_csa_time(start_time),
        "END_DATE": normalize_csa_time(end_time),
        "DELIVERY_FORMAT": "CDF",
        "GZIP": "1" if gzip_output else "0",
    }
    return CSA_DATA_URL + "?" + urllib.parse.urlencode(params)


def build_jobs(start_date: str, end_date: str, output_root: Path, timeout: int) -> list[DownloadJob]:
    dataset_list = ", ".join(f"'{dataset_id}'" for dataset_id in DATASETS.values())
    jobs: list[DownloadJob] = []

    query = f"""
        SELECT dataset_id, file_name, file_size, file_start_date, file_end_date,
               file_type,
               extension, compressed
        FROM csa.file
        WHERE dataset_id IN ({dataset_list})
          AND file_start_date >= '{start_date}'
          AND file_start_date < '{end_date}'
        ORDER BY dataset_id, file_start_date
    """

    payload = tap_query(query, timeout=timeout)
    rows = rows_from_tap(payload)
    require_cdf_inventory(rows)

    for row in rows:
        dataset_id = str(row["dataset_id"])
        spacecraft = dataset_id.split("_", 1)[0].lower()
        file_type = str(row.get("file_type") or "").strip().lower()
        final_name = cdf_inventory_filename(str(row["file_name"]), row.get("extension"))
        gzip_output = final_name.lower().endswith(".gz")
        start_time = str(row["file_start_date"])
        end_time = str(row["file_end_date"])
        year_str = start_time[:4]
        output_path = output_root / spacecraft / "efw" / "efield_GSE" / year_str / final_name
        jobs.append(
            DownloadJob(
                dataset_id=dataset_id,
                spacecraft=spacecraft,
                file_name=final_name,
                file_type=file_type,
                start_time=start_time,
                end_time=end_time,
                expected_size=int(row.get("file_size") or 0),
                output_path=output_path,
                url=build_data_url(dataset_id, start_time, end_time, gzip_output),
            )
        )

    return jobs


def read_payload_prefix(path: Path, size: int = 4096) -> bytes:
    if path.suffix.lower() != ".gz":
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
    if expected_file_type.lower() != REQUIRED_FILE_TYPE:
        raise RuntimeError(f"内部错误：预期下载格式不是 CDF: {expected_file_type}")
    if response_filename and ".cdf" not in response_filename.lower():
        raise RuntimeError(f"服务器响应文件名不是 CDF: {response_filename}")

    prefix = read_payload_prefix(path)
    prefix_upper = prefix.upper()

    if b"CEF ASCII FILE" in prefix_upper or prefix_upper.startswith(b"!---- CSA MERGED CEF FILE"):
        raise RuntimeError("服务器返回 CEF 文件，不是 CDF 文件")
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

            validate_download(part_path, job.file_type, response_filename)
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
    total_size = sum(job.expected_size for job in jobs)
    print(f"保存根目录: {output_root}")
    print(f"清单文件数: {len(jobs)}，TAP 原始文件体积估计: {human_bytes(total_size)}")
    for spacecraft in sorted(DATASETS):
        count = sum(1 for job in jobs if job.spacecraft == spacecraft)
        target_dir = output_root / spacecraft / "efw" / "efield_GSE" / "[年份]"
        print(f"  {spacecraft}: {count} 个文件 -> {target_dir}")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="下载 ESA CSA Cluster C1-C4 2008 EFW GSE 4-sec electric field 数据。"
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

    print("CSA 数据集: " + ", ".join(DATASETS.values()))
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
            print(f"  {job.spacecraft} {job.start_time} -> {job.output_path}")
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
