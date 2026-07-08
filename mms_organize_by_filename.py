#!/usr/bin/env python3
r"""
把 MMS CDF 文件按文件名提取的日期递归整理到 YYYY/MM/DD 目录。

你的 Windows 路径:
  G:\data\mms\mms2\fpi\brst\l2\des-moms

在 WSL/Linux 里对应:
  /mnt/g/data/mms/mms2/fpi/brst/l2/des-moms

脚本会递归扫描该产品目录下的所有 CDF 文件（无视层级），例如:
  /mnt/g/data/mms/mms2/fpi/brst/l2/des-moms/2019/05/...

示例文件:
  mms2_fpi_brst_l2_des-moms_20190502151023_v3.4.0.cdf

会自动移动至:
  /mnt/g/data/mms/mms2/fpi/brst/l2/des-moms/2019/05/02/mms2_fpi_brst_l2_des-moms_20190502151023_v3.4.0.cdf

默认只预览；确认无误后加 --apply 才会实际移动。
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path


if os.name == "nt":
    DEFAULT_PRODUCT_DIR = Path(r"G:\data\mms\mms2\fpi\brst\l2\des-moms")
else:
    DEFAULT_PRODUCT_DIR = Path("/mnt/g/data/mms/mms2/fpi/brst/l2/des-moms")

FILENAME_DATE_RE = re.compile(
    r"_(?P<date>\d{8})\d{0,6}_.*\.cdf(?:\.gz)?$",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class MovePlan:
    source: Path
    destination: Path


def parse_filename_date(filename: str) -> datetime | None:
    match = FILENAME_DATE_RE.search(filename)
    if match is None:
        return None

    try:
        return datetime.strptime(match.group("date"), "%Y%m%d")
    except ValueError:
        return None


def collect_move_plans(product_dir: Path) -> tuple[list[MovePlan], int, int]:
    plans: list[MovePlan] = []
    scanned = 0
    skipped_bad_name = 0

    # 递归扫描所有匹配的文件
    for source in product_dir.rglob("*"):
        if not source.is_file():
            continue
            
        name_lower = source.name.lower()
        if not (name_lower.endswith(".cdf") or name_lower.endswith(".cdf.gz")):
            continue

        scanned += 1
        file_date = parse_filename_date(source.name)
        if file_date is None:
            skipped_bad_name += 1
            continue

        year_str = f"{file_date.year:04d}"
        month_str = f"{file_date.month:02d}"
        day_str = f"{file_date.day:02d}"
        
        destination = product_dir / year_str / month_str / day_str / source.name
        plans.append(MovePlan(source=source, destination=destination))

    return plans, scanned, skipped_bad_name


def organize(product_dir: Path, apply: bool) -> None:
    product_dir = product_dir.expanduser().resolve()
    if not product_dir.is_dir():
        raise FileNotFoundError(f"产品目录不存在或不是文件夹: {product_dir}")

    plans, scanned, skipped_bad_name = collect_move_plans(product_dir)
    moved = 0
    would_move = 0
    already_in_place = 0
    conflicts = 0

    print(f"产品目录: {product_dir}")
    print(f"运行模式: {'实际移动' if apply else '预览，不移动'}")

    for plan in plans:
        if plan.source == plan.destination:
            already_in_place += 1
            continue

        if plan.destination.exists():
            conflicts += 1
            print(f"[冲突] 目标已存在，跳过: {plan.source} -> {plan.destination}")
            continue

        if apply:
            plan.destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(plan.source), str(plan.destination))
            moved += 1
            print(f"[移动] {plan.source} -> {plan.destination}")
        else:
            would_move += 1
            print(f"[预览] {plan.source} -> {plan.destination}")

    print(
        "完成："
        f"扫描月目录文件 {scanned}，"
        f"识别 MMS 文件 {len(plans)}，"
        f"移动 {moved}，"
        f"预览移动 {would_move}，"
        f"已在目标位置 {already_in_place}，"
        f"目标冲突 {conflicts}，"
        f"跳过无法识别文件名 {skipped_bad_name}"
    )


def main() -> None:
    parser = argparse.ArgumentParser(
        description="遍历 MMS 产品目录下所有 YYYY/MM，把月目录里的文件整理到 DD 日目录。"
    )
    parser.add_argument(
        "--product-dir",
        type=Path,
        default=DEFAULT_PRODUCT_DIR,
        help=f"MMS 产品目录，默认: {DEFAULT_PRODUCT_DIR}",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="实际移动文件；不加该参数时只预览。",
    )
    args = parser.parse_args()

    organize(product_dir=args.product_dir, apply=args.apply)


if __name__ == "__main__":
    main()
