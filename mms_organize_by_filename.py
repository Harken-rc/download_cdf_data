#!/usr/bin/env python3
"""
按照 MMS 文件名把同一目录（及其子目录）下的散放文件整理到 YYYY/MM/DD 目录。

默认扫描:
  /mnt/g/data/mms/mms2/fpi/brst/l2/des-moms/2019

示例:
  mms2_fpi_brst_l2_des-moms_20190102001713_v3.4.0.cdf

会移动到:
  /mnt/g/data/mms/mms2/fpi/brst/l2/des-moms/2019/01/02/
"""

from __future__ import annotations

import argparse
import re
import shutil
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path


SOURCE_DIR = Path("/mnt/g/data/mms/mms2/fpi/brst/l2/des-moms/2019")
OUTPUT_ROOT = Path("/mnt/g/data/mms")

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
    timestamp: str
    version_text: str
    version: tuple[int, ...]
    suffix: str
    year: str
    month: str
    day: str


@dataclass(frozen=True)
class SourceFile:
    path: Path
    path_key: str
    info: MmsFileInfo
    destination: Path
    destination_key: str


@dataclass(frozen=True)
class IndexedFile:
    path: Path
    path_key: str
    info: MmsFileInfo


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


VersionIndex = dict[tuple[str, ...], dict[str, IndexedFile]]


def add_to_index(index: VersionIndex, path: Path, info: MmsFileInfo) -> IndexedFile:
    record = IndexedFile(path=path, path_key=path_key(path), info=info)
    index.setdefault(logical_file_key(info), {})[record.path_key] = record
    return record


def remove_from_index(index: VersionIndex, record: IndexedFile) -> None:
    records = index.get(logical_file_key(record.info))
    if records is None:
        return
    records.pop(record.path_key, None)
    if not records:
        index.pop(logical_file_key(record.info), None)


def index_matches(index: VersionIndex, source: SourceFile) -> list[IndexedFile]:
    return [
        record
        for record in index.get(logical_file_key(source.info), {}).values()
        if record.path_key != source.path_key
    ]


def source_sort_key(source: SourceFile) -> tuple:
    return (
        logical_file_key(source.info),
        tuple(-part for part in source.info.version),
        source.path_key,
    )


def print_file_status(processed: int, total: int, status: str, filename: str) -> None:
    print(f"{processed}/{total} {total - processed} {status} {filename}", flush=True)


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
        / info.day
        / filename
    )


def collect_source_files(
    source_dir: Path,
    output_root: Path,
    counts: dict[str, int],
) -> tuple[list[SourceFile], list[Path]]:
    source_files = []
    target_dirs: dict[str, Path] = {}

    for item in source_dir.rglob("*"):
        if not item.is_file():
            continue

        info = parse_mms_filename(item.name)
        if info is None:
            counts["skipped_name"] += 1
            continue

        destination = target_path(output_root, item.name, info)
        source_files.append(
            SourceFile(
                path=item,
                path_key=path_key(item),
                info=info,
                destination=destination,
                destination_key=path_key(destination),
            )
        )
        target_dirs[path_key(destination.parent)] = destination.parent

    source_files.sort(key=source_sort_key)
    return source_files, list(target_dirs.values())


def build_existing_index(target_dirs: list[Path]) -> VersionIndex:
    index: VersionIndex = {}

    for target_dir in sorted(target_dirs, key=path_key):
        if not target_dir.is_dir():
            continue

        for item in target_dir.iterdir():
            if not item.is_file():
                continue

            info = parse_mms_filename(item.name)
            if info is None:
                continue

            add_to_index(index, item, info)

    return index


def organize_files(
    source_dir: Path,
    output_root: Path,
    dry_run: bool,
) -> None:
    if not source_dir.is_dir():
        raise FileNotFoundError(f"源目录不存在或不是文件夹: {source_dir}")

    counts = {
        "moved": 0,
        "would_move": 0,
        "replaced": 0,
        "would_replace": 0,
        "skipped_in_place": 0,
        "skipped_name": 0,
        "skipped_same_version": 0,
        "skipped_newer_exists": 0,
        "skipped_removed": 0,
    }

    source_files, target_dirs = collect_source_files(source_dir, output_root, counts)
    index = build_existing_index(target_dirs)

    deleted_paths: set[str] = set()
    total = len(source_files)
    for processed, source in enumerate(source_files, start=1):
        if source.path_key in deleted_paths:
            counts["skipped_removed"] += 1
            print_file_status(processed, total, "跳过", source.path.name)
            continue

        existing = index_matches(index, source)
        newer = [
            record
            for record in existing
            if compare_versions(record.info.version, source.info.version) > 0
        ]
        same_version = [
            record
            for record in existing
            if compare_versions(record.info.version, source.info.version) == 0
        ]
        older = [
            record
            for record in existing
            if compare_versions(record.info.version, source.info.version) < 0
        ]

        if newer:
            counts["skipped_newer_exists"] += 1
            print_file_status(processed, total, "跳过", source.path.name)
        elif same_version:
            counts["skipped_same_version"] += 1
            print_file_status(processed, total, "跳过", source.path.name)
        elif older:
            if dry_run:
                counts["would_replace"] += 1
                for old_record in older:
                    remove_from_index(index, old_record)
                    deleted_paths.add(old_record.path_key)
                if source.destination_key != source.path_key:
                    add_to_index(index, source.destination, source.info)
                print_file_status(processed, total, "预览", source.path.name)
            else:
                source.destination.parent.mkdir(parents=True, exist_ok=True)
                if source.destination_key != source.path_key:
                    shutil.move(str(source.path), str(source.destination))
                    add_to_index(index, source.destination, source.info)

                for old_record in older:
                    old_record.path.unlink()
                    remove_from_index(index, old_record)
                    deleted_paths.add(old_record.path_key)

                counts["replaced"] += 1
                print_file_status(processed, total, "完成", source.path.name)
        elif source.destination_key == source.path_key:
            counts["skipped_in_place"] += 1
            print_file_status(processed, total, "跳过", source.path.name)
        elif dry_run:
            counts["would_move"] += 1
            add_to_index(index, source.destination, source.info)
            print_file_status(processed, total, "预览", source.path.name)
        else:
            source.destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(source.path), str(source.destination))
            add_to_index(index, source.destination, source.info)
            counts["moved"] += 1
            print_file_status(processed, total, "完成", source.path.name)

    print(
        "完成："
        f"已完成 {total}，"
        f"未完成 0，"
        f"移动 {counts['moved']}，"
        f"预览 {counts['would_move']}，"
        f"替换低版本 {counts['replaced']}，"
        f"预览替换 {counts['would_replace']}，"
        f"已在目标位置 {counts['skipped_in_place']}，"
        f"跳过无法识别 {counts['skipped_name']}，"
        f"跳过同版本 {counts['skipped_same_version']}，"
        f"跳过已有高版本 {counts['skipped_newer_exists']}，"
        f"跳过已清理低版本 {counts['skipped_removed']}"
    )


def main() -> None:
    parser = argparse.ArgumentParser(
        description="按照 MMS 文件名把目录（及其子目录）内的文件整理到 YYYY/MM/DD 目录。"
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
        help="只统计将要移动/替换的文件，不实际移动。",
    )
    args = parser.parse_args()

    organize_files(args.source_dir, args.output_root, args.dry_run)


if __name__ == "__main__":
    main()
