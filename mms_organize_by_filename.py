#!/usr/bin/env python3
"""
把 MMS 月目录里的 CDF 文件按文件名日期整理到日目录。

你的 Windows 路径:
  G:\\data\\mms\\mms2\\fpi\\brst\\l2\\des-moms

在 WSL/Linux 里对应:
  /mnt/g/data/mms/mms2/fpi/brst/l2/des-moms

脚本会遍历该产品目录下所有年份和月份目录，例如:
  /mnt/g/data/mms/mms2/fpi/brst/l2/des-moms/2019/05
  /mnt/g/data/mms/mms2/fpi/brst/l2/des-moms/2020/12

示例文件:
  2019/05/mms2_fpi_brst_l2_des-moms_20190502151023_v3.4.0.cdf

会移动到:
  2019/05/02/mms2_fpi_brst_l2_des-moms_20190502151023_v3.4.0.cdf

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
    r"_(?P<date>\d{8})\d{0,6}_v\d+(?:\.\d+)*\.(?:cdf|cdf\.gz)$",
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


def is_year_dir(path: Path) -> bool:
    return path.is_dir() and re.fullmatch(r"\d{4}", path.name) is not None


def is_month_dir(path: Path) -> bool:
    if not path.is_dir() or re.fullmatch(r"\d{1,2}", path.name) is None:
        return False
    month = int(path.name)
    return 1 <= month <= 12


def collect_move_plans(product_dir: Path) -> tuple[list[MovePlan], int, int]:
    plans: list[MovePlan] = []
    scanned = 0
    skipped_bad_name = 0

    for year_dir in sorted(product_dir.iterdir()):
        if not is_year_dir(year_dir):
            continue

        for month_dir in sorted(year_dir.iterdir()):
            if not is_month_dir(month_dir):
                continue

            for source in sorted(month_dir.iterdir()):
                if not source.is_file():
                    continue

                scanned += 1
                file_date = parse_filename_date(source.name)
                if file_date is None:
                    skipped_bad_name += 1
                    continue

                destination = month_dir / f"{file_date.day:02d}" / source.name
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
