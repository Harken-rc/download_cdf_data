#!/usr/bin/env python3
"""One-time migration from source-specific MMS layouts to one local layout."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from core import ResolveError, mms_local_rel_path


def _is_cdf(path: Path) -> bool:
    return path.is_file() and path.name.lower().endswith((".cdf", ".cdf.gz"))


def _case_only_same_file(source: Path, target: Path) -> bool:
    try:
        return source.samefile(target)
    except (FileNotFoundError, OSError):
        return False


def _temporary_sibling(path: Path) -> Path:
    index = 0
    while True:
        suffix = ".mms-layout-tmp" if index == 0 else f".mms-layout-tmp-{index}"
        candidate = path.with_name(path.name + suffix)
        if not candidate.exists():
            return candidate
        index += 1


def _normalize_case_only_parents(download_dir: Path, source: Path, target: Path) -> None:
    source_parts = source.relative_to(download_dir).parts[:-1]
    target_parts = target.relative_to(download_dir).parts[:-1]
    if len(source_parts) != len(target_parts):
        raise OSError("case-only path normalization changed directory depth")

    current = download_dir
    for source_part, target_part in zip(source_parts, target_parts):
        source_dir = current / source_part
        target_dir = current / target_part
        if source_part != target_part:
            if source_part.casefold() != target_part.casefold() or not source_dir.samefile(target_dir):
                raise OSError(f"not a case-only directory change: {source_dir} -> {target_dir}")
            temporary = _temporary_sibling(source_dir)
            source_dir.rename(temporary)
            try:
                temporary.rename(target_dir)
            except OSError:
                temporary.rename(source_dir)
                raise
        current = target_dir


def _prune_empty_directories(paths: set[Path], root: Path) -> int:
    removed = 0
    candidates = {
        parent
        for path in paths
        for parent in (path, *path.parents)
        if parent != root and root in parent.parents
    }
    for directory in sorted(candidates, key=lambda item: len(item.parts), reverse=True):
        try:
            directory.rmdir()
        except (FileNotFoundError, OSError):
            continue
        removed += 1
    return removed


def migrate(download_dir: Path, *, dry_run: bool = True) -> int:
    download_dir = download_dir.expanduser().resolve()
    mms_root = download_dir / "mms"
    if not mms_root.is_dir():
        print(f"ERROR MMS directory does not exist: {mms_root}")
        return 1

    files = sorted(path for path in mms_root.rglob("*") if _is_cdf(path))
    moved = deleted = conflicts = errors = 0
    prune_from: set[Path] = set()

    for source in files:
        try:
            dir_parts = source.relative_to(download_dir).parent.parts
            target = download_dir / mms_local_rel_path(dir_parts, source.name)
        except (OSError, ValueError, ResolveError) as exc:
            print(f"ERROR {source}: {exc}")
            errors += 1
            continue

        if source == target:
            continue

        if target.exists():
            if _case_only_same_file(source, target):
                print(f"MOVE  {source} -> {target}")
                if not dry_run:
                    try:
                        _normalize_case_only_parents(download_dir, source, target)
                    except OSError as exc:
                        print(f"ERROR {source}: {exc}")
                        errors += 1
                        continue
                moved += 1
            elif (
                target.is_file()
                and source.name == target.name
                and source.stat().st_size == target.stat().st_size
            ):
                print(f"DELETE duplicate {source} (target exists: {target})")
                if not dry_run:
                    try:
                        source.unlink()
                    except OSError as exc:
                        print(f"ERROR {source}: {exc}")
                        errors += 1
                        continue
                    prune_from.add(source.parent)
                deleted += 1
            else:
                print(f"CONFLICT {source} -> {target} (target exists; not overwritten)")
                conflicts += 1
            continue

        print(f"MOVE  {source} -> {target}")
        if not dry_run:
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
                source.rename(target)
            except OSError as exc:
                print(f"ERROR {source}: {exc}")
                errors += 1
                continue
            prune_from.add(source.parent)
        moved += 1

    removed_dirs = 0 if dry_run else _prune_empty_directories(prune_from, mms_root)
    mode = "DRY-RUN" if dry_run else "APPLY"
    print(
        f"{mode} summary: move={moved}, delete_duplicate={deleted}, "
        f"conflict={conflicts}, error={errors}, removed_empty_dirs={removed_dirs}"
    )
    return 1 if errors else 0


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("download_dir", type=Path)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", dest="dry_run", action="store_true", help="print the plan only")
    mode.add_argument("--apply", dest="dry_run", action="store_false", help="perform the migration")
    parser.set_defaults(dry_run=True)
    return parser.parse_args()


if __name__ == "__main__":
    arguments = parse_args()
    raise SystemExit(migrate(arguments.download_dir, dry_run=arguments.dry_run))
