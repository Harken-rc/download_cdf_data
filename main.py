"""Command-line entry point for the CDAWeb archive tree downloader."""

from __future__ import annotations

import argparse
import logging
import sys
from datetime import datetime
from pathlib import Path

from core import (
    ConfigError,
    DownloadRunSummary,
    DownloadTask,
    Options,
    PlanSummary,
    ResolveError,
    SourceGroupUnavailable,
    UserTarget,
    expand_targets_by_month,
    human_bytes,
    validate_download_tree,
)
from downloads import (
    DownloadError,
    DownloadSourceUnavailable,
    LocalFileError,
    NmdbRequestLimiter,
    build_tasks,
    execute_downloads,
    plan_lasp_batches,
)
from lasp_limiter import LASP_MAX_CONCURRENT_REQUESTS
from sources import ResolverSession, resolve_targets


class Console:
    def print(self, *args, **kwargs) -> None:
        print(*args, **kwargs)


def load_config() -> dict:
    try:
        from config import DOWNLOAD_TREE
    except ImportError as exc:
        raise ConfigError("config.py 必须定义 DOWNLOAD_TREE。") from exc
    return DOWNLOAD_TREE


def setup_logger() -> tuple[logging.Logger, Path]:
    log_dir = Path(__file__).resolve().parent / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / f"download_{datetime.now():%Y%m%d_%H%M%S}.log"
    logger = logging.getLogger("download_data")
    logger.setLevel(logging.INFO)
    logger.handlers.clear()
    handler = logging.FileHandler(log_path, mode="a", encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    logger.addHandler(handler)
    return logger, log_path


def source_label(source: str, mission: str | None = None) -> str:
    if source == "official" and mission == "mms":
        return "MMS SDC (LASP)"
    if source == "official" and mission == "cluster":
        return "ESA CSA"
    if source == "official" and mission == "nmdb":
        return "NMDB"
    return {"spdf": "SPDF", "cdaweb": "CDAWeb", "official": "Official"}.get(source, source)


def target_source_priority(target: UserTarget, options: Options) -> tuple[str, ...]:
    mission = target.parts[0].lower()
    if mission in {"mms", "cluster", "nmdb"}:
        return options.source_priority
    return tuple(source for source in options.source_priority if source != "official")


def print_config_summary(options: Options, targets: list[UserTarget], console: Console) -> None:
    console.print("下载配置:")
    console.print(f"  下载目录: {options.download_dir}")
    missions = {target.parts[0].lower() for target in targets}
    mission = next(iter(missions)) if len(missions) == 1 else None
    console.print(f"  数据源: {' -> '.join(source_label(item, mission) for item in options.source_priority)}")
    console.print(f"  并发数: {options.max_concurrent}，断点续传: {options.resume}")
    console.print(f"  MMS LASP individual 最大活动传输: {LASP_MAX_CONCURRENT_REQUESTS}")
    console.print(f"  LASP 请求启动最小间隔: {options.lasp_min_request_interval_seconds:g}s")
    if "nmdb" in missions:
        console.print(
            f"  NMDB 请求启动最小间隔: {options.nmdb_min_request_interval_seconds:g}s，强制串行"
        )
    if options.lasp_batch_enabled:
        console.print(
            f"  LASP MMS batch: 已启用，target {options.lasp_batch_target_mib} MiB，"
            f"hard max {options.lasp_batch_max_mib} MiB，max files {options.lasp_batch_max_files}"
        )
    else:
        console.print("  LASP MMS batch: 已禁用（使用 individual public/data）")
    ranges = list(dict.fromkeys((item.start_date, item.end_date) for item in targets))
    if len(ranges) == 1:
        start, end = ranges[0]
        text = f"{start} -> {end}" if start is not None and end is not None else "不按时间过滤"
        console.print(f"  时间范围: {text}")
    else:
        console.print(f"  时间范围: {len(ranges)} 组（树分支覆盖）")
    console.print()


def print_target_summary(targets: list[UserTarget], console: Console) -> None:
    console.print(f"树形目标: {len(targets)} 个叶子")
    for target in targets:
        console.print(f"  {target.user_path}")
    console.print()


def confirm_download(options: Options, yes: bool) -> bool:
    if yes or not options.confirm_before_download:
        return True
    return input("是否确认开始读取并下载？[y/N] ").strip().lower() in {"y", "yes"}


def skipped_plan_count(plan: PlanSummary) -> int:
    return plan.skipped_existing + plan.skipped_newer_exists + plan.skipped_lower_version_policy


def print_target_plan(
    index: int,
    total: int,
    target: UserTarget,
    plan: PlanSummary,
    source: str,
    skipped_time: int,
    skipped_undated: int,
    console: Console,
) -> None:
    size_text = human_bytes(plan.total_download_bytes) if plan.total_download_bytes is not None else "未知"
    console.print(
        f"[计划 {index}/{total}] {target.user_path}: 远程 {plan.total_remote_files}，"
        f"下载 {plan.need_download}，跳过 {skipped_plan_count(plan)}，预计 {size_text}，"
        f"时间外 {skipped_time}，日期未知 {skipped_undated}，来源 {source_label(source, target.parts[0].lower())}"
    )


def print_lasp_batch_plan(tasks: list[DownloadTask], options: Options, console: Console) -> None:
    plan = plan_lasp_batches(tasks, options)
    need_download = sum(task.action == "download" for task in tasks)
    individual_downloads = sum(task.action == "download" for task in plan.individual)
    console.print(
        f"  MMS LASP batch {'enabled' if options.lasp_batch_enabled else 'disabled'}: "
        f"need download {need_download} files，batch groups {len(plan.batches)}，"
        f"batch files {plan.batch_file_count}，individual fallback/planned files {individual_downloads}"
    )
    console.print(
        f"  batch limits: target {options.lasp_batch_target_mib} MiB，"
        f"hard max {options.lasp_batch_max_mib} MiB，max files {options.lasp_batch_max_files}"
    )
    for index, batch in enumerate(plan.batches[:5], 1):
        expected = sum(task.size or 0 for task in batch)
        console.print(f"    batch {index}: {len(batch)} files，expected {human_bytes(expected)}")
    if len(plan.batches) > 5:
        console.print(f"    ... 其余 {len(plan.batches) - 5} 个 batch")


def print_final_summary(
    overall: DownloadRunSummary,
    plan_totals: dict[str, int],
    source_switches: int,
    log_path: Path,
    should_download: bool,
    console: Console,
    logger: logging.Logger,
) -> None:
    console.print()
    console.print("全部完成:" if should_download else "dry-run 汇总:")
    console.print(f"  远程文件: {plan_totals['remote']}")
    console.print(f"  需要下载: {plan_totals['need_download']}")
    console.print(f"  已存在/策略跳过: {plan_totals['skipped']}")
    console.print(f"  时间范围外: {plan_totals['skipped_time']}")
    console.print(f"  日期未知且跳过: {plan_totals['skipped_undated']}")
    console.print(f"  数据源切换: {source_switches}")
    if should_download:
        console.print(f"  下载成功: {overall.downloaded}")
        console.print(f"  下载失败: {overall.failed}")
        console.print(f"  下载数据量: {human_bytes(overall.bytes_written)}")
    console.print(f"  日志: {log_path}")
    for item in overall.failures:
        console.print(f"  失败: {item.file_name}: {item.message}")
        logger.error("final failure file=%s user_path=%s error=%s", item.file_name, item.user_path, item.message)


def run_targets(
    targets: list[UserTarget],
    options: Options,
    should_download: bool,
    log_path: Path,
    console: Console,
    logger: logging.Logger,
) -> int:
    session = ResolverSession(options, logger, console)
    nmdb_limiter = NmdbRequestLimiter(options.nmdb_min_request_interval_seconds)
    overall = DownloadRunSummary()
    plan_totals = {
        "remote": 0,
        "need_download": 0,
        "skipped": 0,
        "skipped_time": 0,
        "skipped_undated": 0,
    }
    source_switches = 0

    for target_index, target in enumerate(targets, 1):
        target_sources = target_source_priority(target, options)
        if not target_sources:
            raise ResolveError(
                f"{target.user_path} 没有适用的数据源；Official 只支持 MMS、Cluster 和 NMDB。"
            )
        active_source_index = 0
        source_errors: list[str] = []
        completed = False
        while active_source_index < len(target_sources):
            source = target_sources[active_source_index]
            time_before = session.stats.skipped_time_files
            undated_before = session.stats.skipped_undated_files
            date_targets_before = session.stats.skipped_date_targets
            warnings_before = len(session.stats.warnings)
            try:
                remote_files, _ = resolve_targets(
                    [target],
                    options,
                    logger,
                    source=source,
                    console=console,
                    progress_start=target_index,
                    progress_total=len(targets),
                    session=session,
                )
            except SourceGroupUnavailable as exc:
                session.stats.skipped_time_files = time_before
                session.stats.skipped_undated_files = undated_before
                session.stats.skipped_date_targets = date_targets_before
                del session.stats.warnings[warnings_before:]
                source_errors.append(str(exc))
                active_source_index += 1
                source_switches += 1
                if active_source_index < len(target_sources):
                    console.print(
                        f"[{target.user_path}] {source_label(source, target.parts[0].lower())} 不可用，"
                        f"切换到 {source_label(target_sources[active_source_index], target.parts[0].lower())}"
                    )
                continue

            skipped_time = session.stats.skipped_time_files - time_before
            skipped_undated = session.stats.skipped_undated_files - undated_before
            if not remote_files:
                plan_totals["skipped_time"] += skipped_time
                plan_totals["skipped_undated"] += skipped_undated
                console.print(f"[计划 {target_index}/{len(targets)}] {target.user_path}: 请求时间内无数据")
                completed = True
                break

            tasks, plan = build_tasks(remote_files, options)
            print_target_plan(
                target_index,
                len(targets),
                target,
                plan,
                source,
                skipped_time,
                skipped_undated,
                console,
            )
            if source == "official" and target.parts[0].lower() == "mms":
                print_lasp_batch_plan(tasks, options, console)
            if should_download:
                try:
                    options.download_dir.mkdir(parents=True, exist_ok=True)
                    summary = execute_downloads(
                        tasks,
                        options,
                        console,
                        logger,
                        label=target.user_path,
                        lasp_limiter=session.lasp_limiter,
                        nmdb_limiter=nmdb_limiter,
                    )
                except OSError as exc:
                    raise LocalFileError(f"无法创建下载根目录 {options.download_dir}: {exc}") from exc
                except DownloadSourceUnavailable as exc:
                    session.stats.skipped_time_files = time_before
                    session.stats.skipped_undated_files = undated_before
                    session.stats.skipped_date_targets = date_targets_before
                    del session.stats.warnings[warnings_before:]
                    source_errors.append(str(exc))
                    active_source_index += 1
                    source_switches += 1
                    if active_source_index < len(target_sources):
                        console.print(
                            f"[{target.user_path}] {source_label(source, target.parts[0].lower())} 下载失败，"
                            f"切换到 {source_label(target_sources[active_source_index], target.parts[0].lower())}"
                        )
                    continue
                overall.add(summary)

            plan_totals["remote"] += plan.total_remote_files
            plan_totals["need_download"] += plan.need_download
            plan_totals["skipped"] += skipped_plan_count(plan)
            plan_totals["skipped_time"] += skipped_time
            plan_totals["skipped_undated"] += skipped_undated
            completed = True
            break

        if not completed:
            details = "\n".join(source_errors) or "没有可用数据源"
            raise ResolveError(f"{target.user_path} 的全部数据源均不可用:\n{details}")

    print_final_summary(overall, plan_totals, source_switches, log_path, should_download, console, logger)
    return 1 if should_download and overall.failed else 0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="按 config.py 的目录树下载 CDAWeb 公共归档数据。")
    parser.add_argument("--dry-run", action="store_true", help="联网解析远程文件，但不下载。")
    parser.add_argument("--yes", action="store_true", help="跳过交互确认，直接开始下载。")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    console = Console()
    try:
        logger, log_path = setup_logger()
        options, targets = validate_download_tree(load_config())
        monthly_targets = expand_targets_by_month(targets)
        print_config_summary(options, targets, console)
        print_target_summary(targets, console)
        logger.info("config parsed download_dir=%s sources=%s targets=%s", options.download_dir, options.source_priority, len(targets))

        if args.dry_run:
            console.print("dry-run：将联网读取目录并生成下载计划，不写入、替换或删除数据文件。")
            should_download = False
        elif not confirm_download(options, args.yes):
            console.print("已取消下载。")
            logger.info("download cancelled")
            return 0
        else:
            should_download = True
        return run_targets(monthly_targets, options, should_download, log_path, console, logger)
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
