#!/usr/bin/env python3
"""Download public MMS / Cluster data described by config.py."""

from __future__ import annotations

import argparse
import importlib
import logging
import sys
import threading
from collections import OrderedDict
from datetime import datetime
from pathlib import Path
from types import ModuleType
from typing import Iterable

from core import (
    ConfigError,
    DownloadRunSummary,
    Options,
    PlanSummary,
    ResolveError,
    SourceGroupUnavailable,
    UserTarget,
    human_bytes,
    validate_and_expand_request,
    validate_options,
)
from downloads import DownloadError, DownloadSourceUnavailable, LocalFileError, build_tasks, execute_downloads
from sources import ResolverSession, resolve_targets


class Console:
    def __init__(self) -> None:
        self._lock = threading.Lock()

    def print(self, message: str = "", *, file=None) -> None:
        with self._lock:
            print(message, file=file or sys.stdout, flush=True)


def load_config() -> tuple[dict, dict]:
    try:
        module: ModuleType = importlib.import_module("config")
        options = getattr(module, "DOWNLOAD_OPTIONS")
        request = getattr(module, "DOWNLOAD_REQUEST")
    except Exception as exc:
        raise ConfigError(f"无法读取 config.py: {exc}") from exc
    return options, request


def setup_logger() -> tuple[logging.Logger, Path]:
    log_path = Path.cwd() / f"download_{datetime.now():%Y%m%d_%H%M%S}.log"
    logger = logging.getLogger("science_downloader")
    logger.setLevel(logging.INFO)
    for existing in logger.handlers:
        existing.close()
    logger.handlers.clear()
    logger.propagate = False
    try:
        handler = logging.FileHandler(log_path, mode="a", encoding="utf-8")
    except OSError as exc:
        raise ConfigError(f"无法创建日志文件 {log_path}: {exc}") from exc
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    logger.addHandler(handler)
    return logger, log_path


def source_label(source: str) -> str:
    return {"spdf": "SPDF", "cdaweb": "CDAWeb"}.get(source, source)


def print_config_summary(options: Options, console: Console) -> None:
    console.print("配置检查:")
    console.print(f"  下载目录: {options.download_dir}")
    console.print(f"  读取顺序: {' -> '.join(source_label(item) for item in options.source_priority)}")
    if options.max_concurrent_was_limited:
        console.print(f"  并发数: {options.configured_max_concurrent}，已限制为 {options.max_concurrent}")
    else:
        console.print(f"  并发数: {options.max_concurrent}")
    console.print(f"  断点续传: {options.resume}，更新低版本: {options.overwrite_lower_version}")


def _unique_in_order(values: Iterable) -> list:
    return list(dict.fromkeys(values))


def print_target_summary(targets: list[UserTarget], console: Console) -> None:
    spacecraft = _unique_in_order(target.parts[1] for target in targets)
    months = _unique_in_order((target.year, target.month) for target in targets)
    products = _unique_in_order(target.parts[2:-2] for target in targets)
    start = f"{months[0][0]}-{months[0][1]}" if months else "-"
    end = f"{months[-1][0]}-{months[-1][1]}" if months else "-"
    console.print("目标摘要:")
    console.print(f"  mission: {targets[0].parts[0] if targets else '-'}")
    console.print(f"  spacecraft: {', '.join(spacecraft)}")
    console.print(f"  产品数: {len(products)}，月份数: {len(months)}，目标数: {len(targets)}")
    console.print(f"  月份范围: {start} -> {end}")
    console.print()


def confirm_download(options: Options, yes: bool) -> bool:
    if yes or not options.confirm_before_download:
        return True
    return input("是否确认开始按月读取和下载？[y/N] ").strip().lower() in {"y", "yes"}


def group_targets_by_month(targets: list[UserTarget]) -> list[tuple[tuple[str, str], list[UserTarget]]]:
    groups: "OrderedDict[tuple[str, str], list[UserTarget]]" = OrderedDict()
    for target in targets:
        if target.year is None or target.month is None:
            raise ConfigError(f"目标缺少年月: {target.user_path}")
        groups.setdefault((target.year, target.month), []).append(target)
    return list(groups.items())


def skipped_plan_count(plan: PlanSummary) -> int:
    return plan.skipped_existing + plan.skipped_newer_exists + plan.skipped_lower_version_policy


def print_month_plan(
    index: int,
    total: int,
    month_key: tuple[str, str],
    plan: PlanSummary,
    sources: Iterable[str],
    no_data_targets: int,
    console: Console,
) -> None:
    source_text = ", ".join(_unique_in_order(source_label(source) for source in sources)) or "无"
    size_text = human_bytes(plan.total_download_bytes) if plan.total_download_bytes is not None else "未知"
    warning_text = f"，未知版本警告 {plan.unknown_version_warnings}" if plan.unknown_version_warnings else ""
    console.print(
        f"[计划 {index}/{total} {month_key[0]}-{month_key[1]}] "
        f"远程 {plan.total_remote_files}，下载 {plan.need_download}，跳过 {skipped_plan_count(plan)}，"
        f"预计大小 {size_text}，无数据目标 {no_data_targets}，来源 {source_text}{warning_text}"
    )


def print_month_summary(
    index: int,
    total: int,
    month_key: tuple[str, str],
    summary: DownloadRunSummary,
    no_data_targets: int,
    console: Console,
) -> None:
    console.print(
        f"[完成 {index}/{total} {month_key[0]}-{month_key[1]}] "
        f"下载 {summary.downloaded}，跳过 {summary.skipped}，失败 {summary.failed}，"
        f"无数据目标 {no_data_targets}"
    )


def print_final_summary(
    overall: DownloadRunSummary,
    no_data_targets: int,
    source_read_failures: int,
    log_path: Path,
    console: Console,
    logger: logging.Logger,
) -> None:
    console.print()
    console.print("全部完成:")
    console.print(f"  计划文件: {overall.total}")
    console.print(f"  下载成功: {overall.downloaded}")
    console.print(f"  已存在/策略跳过: {overall.skipped}")
    console.print(f"  下载失败: {overall.failed}")
    console.print(f"  下载数据量: {human_bytes(overall.bytes_written)}")
    console.print(f"  无数据目标: {no_data_targets}")
    console.print(f"  数据源切换: {source_read_failures}")
    console.print(f"  清理低版本: {overall.removed_lower}")
    console.print(f"  日志: {log_path}")
    if overall.failures:
        console.print("失败文件:")
        for item in overall.failures:
            console.print(f"  {item.file_name}: {item.message}")
            logger.error("final failure file=%s user_path=%s error=%s", item.file_name, item.user_path, item.message)


def print_dry_run_summary(
    totals: dict[str, int],
    no_data_targets: int,
    source_read_failures: int,
    log_path: Path,
    console: Console,
) -> None:
    console.print()
    console.print("dry-run 汇总:")
    console.print(f"  远程文件: {totals['remote']}")
    console.print(f"  需要下载: {totals['need_download']}")
    console.print(f"  需要高版本更新: {totals['need_update']}")
    console.print(f"  已存在/策略跳过: {totals['skipped']}")
    console.print(f"  无数据目标: {no_data_targets}")
    console.print(f"  数据源切换: {source_read_failures}")
    console.print(f"  日志: {log_path}")


def run_targets_monthly(
    targets: list[UserTarget],
    options: Options,
    should_download: bool,
    log_path: Path,
    console: Console,
    logger: logging.Logger,
) -> int:
    groups = group_targets_by_month(targets)
    session = ResolverSession(options, logger)
    overall = DownloadRunSummary()
    total_no_data = 0
    processed_targets = 0
    plan_totals = {"remote": 0, "need_download": 0, "need_update": 0, "skipped": 0}
    active_source_index = 0
    source_switches = 0

    for month_index, (month_key, month_targets) in enumerate(groups, 1):
        source_errors: list[str] = []
        while active_source_index < len(options.source_priority):
            source = options.source_priority[active_source_index]
            skipped_before = session.stats.skipped_date_targets
            warnings_before = len(session.stats.warnings)
            try:
                remote_files, _stats = resolve_targets(
                    month_targets,
                    options,
                    logger,
                    source=source,
                    console=console,
                    progress_start=processed_targets + 1,
                    progress_total=len(targets),
                    session=session,
                )
            except SourceGroupUnavailable as exc:
                session.stats.skipped_date_targets = skipped_before
                del session.stats.warnings[warnings_before:]
                source_errors.append(str(exc))
                active_source_index += 1
                if active_source_index >= len(options.source_priority):
                    details = "\n".join(source_errors)
                    raise ResolveError(
                        f"{month_key[0]}-{month_key[1]} 的全部数据源均不可用:\n{details}"
                    ) from exc
                source_switches += 1
                next_source = options.source_priority[active_source_index]
                console.print(
                    f"[{month_key[0]}-{month_key[1]}] {source_label(source)} 失败，"
                    f"全部卫星切换到 {source_label(next_source)}"
                )
                logger.warning(
                    "month source switch month=%s-%s from=%s to=%s reason=%s",
                    month_key[0], month_key[1], source, next_source, exc,
                )
                continue

            no_data = session.stats.skipped_date_targets - skipped_before
            tasks, plan = build_tasks(remote_files, options)
            print_month_plan(
                month_index, len(groups), month_key, plan,
                (item.source for item in remote_files), no_data, console,
            )

            if should_download:
                try:
                    options.download_dir.mkdir(parents=True, exist_ok=True)
                except OSError as exc:
                    raise LocalFileError(f"无法创建下载根目录 {options.download_dir}: {exc}") from exc
                try:
                    month_summary = execute_downloads(
                        tasks, options, console, logger, label=f"{month_key[0]}-{month_key[1]}"
                    )
                except DownloadSourceUnavailable as exc:
                    session.stats.skipped_date_targets = skipped_before
                    del session.stats.warnings[warnings_before:]
                    source_errors.append(str(exc))
                    active_source_index += 1
                    if active_source_index >= len(options.source_priority):
                        details = "\n".join(source_errors)
                        raise DownloadError(
                            f"{month_key[0]}-{month_key[1]} 的全部数据源均无法完成下载:\n{details}"
                        ) from exc
                    source_switches += 1
                    next_source = options.source_priority[active_source_index]
                    console.print(
                        f"[{month_key[0]}-{month_key[1]}] {source_label(source)} 下载超时，"
                        f"全部卫星切换到 {source_label(next_source)}"
                    )
                    logger.warning(
                        "month download source switch month=%s-%s from=%s to=%s reason=%s",
                        month_key[0], month_key[1], source, next_source, exc,
                    )
                    continue
                overall.add(month_summary)
                print_month_summary(month_index, len(groups), month_key, month_summary, no_data, console)

            plan_totals["remote"] += plan.total_remote_files
            plan_totals["need_download"] += plan.need_download
            plan_totals["need_update"] += plan.need_update
            plan_totals["skipped"] += skipped_plan_count(plan)
            total_no_data += no_data
            processed_targets += len(month_targets)
            break

    if not should_download:
        print_dry_run_summary(plan_totals, total_no_data, source_switches, log_path, console)
        return 0
    print_final_summary(overall, total_no_data, source_switches, log_path, console, logger)
    return 1 if overall.failed else 0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="按 config.py 下载 MMS / Cluster 科学数据。")
    parser.add_argument("--dry-run", action="store_true", help="联网解析配置和远程文件，但不下载。")
    parser.add_argument("--yes", action="store_true", help="跳过交互确认，直接开始下载。")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    console = Console()
    try:
        logger, log_path = setup_logger()
        raw_options, raw_request = load_config()
        options = validate_options(raw_options)
        targets = validate_and_expand_request(raw_request)
        print_config_summary(options, console)
        print_target_summary(targets, console)
        logger.info("config parsed download_dir=%s sources=%s targets=%s", options.download_dir, options.source_priority, len(targets))

        if args.dry_run:
            console.print("dry-run：将按月联网读取并生成任务，不下载、替换或删除数据文件。")
            should_download = False
        elif not confirm_download(options, args.yes):
            console.print("已取消下载。")
            logger.info("download cancelled")
            return 0
        else:
            should_download = True
        return run_targets_monthly(targets, options, should_download, log_path, console, logger)
    except (ConfigError, ResolveError) as exc:
        console.print(f"ERROR: {exc}", file=sys.stderr)
        if "logger" in locals():
            logger.error("fatal configuration/resolve error: %s", exc)
        return 2
    except LocalFileError as exc:
        console.print(f"ERROR: {exc}", file=sys.stderr)
        if "logger" in locals():
            logger.error("fatal local file error: %s", exc)
        return 1
    except DownloadError as exc:
        console.print(f"ERROR: {exc}", file=sys.stderr)
        if "logger" in locals():
            logger.error("fatal download error: %s", exc)
        return 1
    except KeyboardInterrupt:
        console.print("\n已中断。已完成文件保留；工作线程会在当前网络读取返回后停止。")
        if "logger" in locals():
            logger.warning("interrupted by user")
        return 130
    except Exception as exc:
        console.print(f"ERROR: 未预期错误，详见日志: {exc}", file=sys.stderr)
        if "logger" in locals():
            logger.exception("unexpected fatal error")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
