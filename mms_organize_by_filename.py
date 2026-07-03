#!/usr/bin/env python3
"""
按照 MMS 文件名把同一目录（及其子目录）下的散放文件整理到 YYYY/MM 目录。

默认扫描:
  G:/data/mms/mms2/fpi/brst/l2/des-moms/2019

示例:
  mms2_fpi_brst_l2_des-moms_20190102001713_v3.4.0.cdf

会移动到:
  G:/data/mms/mms2/fpi/brst/l2/des-moms/2019/01/
"""

from __future__ import annotations

import argparse
import re
import shutil
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path


SOURCE_DIR = Path("G:/data/mms/mms2/fpi/brst/l2/des-moms/2019")
OUTPUT_ROOT = Path("G:/data/mms")

FILENAME_PATTERN = re.compile(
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
    year: str
    month: str
    day: str


def parse_mms_filename(filename: str) -> MmsFileInfo | None:
    match = FILENAME_PATTERN.match(filename)
    if not match:
        return None

    timestamp = match.group("timestamp")
    date_text = timestamp[:8]
    try:
        parsed_date = datetime.strptime(date_text, "%Y%m%d")
    except ValueError:
        return None

    return MmsFileInfo(
        spacecraft=match.group("spacecraft").lower(),
        instrument=match.group("instrument").lower(),
        data_rate=match.group("data_rate").lower(),
        level=match.group("level").lower(),
        datatype=match.group("datatype").lower(),
        year=f"{parsed_date.year:04d}",
        month=f"{parsed_date.month:02d}",
        day=f"{parsed_date.day:02d}",
    )


def target_path(output_root: Path, filename: str, info: MmsFileInfo) -> Path:
    return (
        output_root
        / info.spacecraft
        / info.instrument
        / info.data_rate
        / info.level
        / info.datatype
        / info.year
        / info.month
        / filename
    )


def organize_files(source_dir: Path, output_root: Path, dry_run: bool) -> None:
    if not source_dir.is_dir():
        raise FileNotFoundError(f"源目录不存在或不是文件夹: {source_dir}")

    counts = {
        "moved": 0,
        "would_move": 0,
        "skipped_dir": 0,
        "skipped_name": 0,
        "skipped_exists": 0,
    }

    for item in sorted(source_dir.rglob("*")):
        if not item.is_file():
            counts["skipped_dir"] += 1
            continue

        info = parse_mms_filename(item.name)
        if info is None:
            counts["skipped_name"] += 1
            print(f"跳过，文件名无法识别: {item.name}")
            continue

        destination = target_path(output_root, item.name, info)
        if destination == item:
            continue

        if destination.exists():
            counts["skipped_exists"] += 1
            print(f"跳过，目标已存在: {destination}")
            continue

        if dry_run:
            counts["would_move"] += 1
            print(f"[预览] {item} -> {destination}")
            continue

        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(item), str(destination))
        counts["moved"] += 1
        print(f"已移动: {item.name} -> {destination.parent}")

    print(
        "完成："
        f"移动 {counts['moved']}，"
        f"预览 {counts['would_move']}，"
        f"跳过文件夹 {counts['skipped_dir']}，"
        f"跳过无法识别 {counts['skipped_name']}，"
        f"跳过已存在 {counts['skipped_exists']}"
    )


def main() -> None:
    parser = argparse.ArgumentParser(
        description="按照 MMS 文件名把目录（及其子目录）内的文件整理到 YYYY/MM 目录。"
    )
    parser.add_argument(
        "--source-dir",
        type=Path,
        default=SOURCE_DIR,
        help=f"递归扫描该目录，默认: {SOURCE_DIR}",
    )
    parser.add_argument(
        "--output-root",
        type=Path,
        default=OUTPUT_ROOT,
        help=f"分类根目录，默认: {OUTPUT_ROOT}",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="只打印将要移动的文件，不实际移动。",
    )
    args = parser.parse_args()

    organize_files(args.source_dir, args.output_root, args.dry_run)


if __name__ == "__main__":
    main()
