from __future__ import annotations

import contextlib
import io
import logging
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import main
from core import (
    ConfigError,
    DownloadRunSummary,
    PlanSummary,
    ResolveError,
    SourceGroupUnavailable,
    validate_download_tree,
)
from downloads import DownloadSourceUnavailable

from tests.support import OfflineTestCase


def _tree(*paths: tuple[str, ...]) -> dict:
    root: dict = {"$download_dir": "/tmp", "$time_range": ("2024-01-01", "2024-01-31")}
    for path in paths:
        node = root
        for part in path:
            node = node.setdefault(part, {})
    return root


class MainContractTests(OfflineTestCase):
    def test_target_summary_lists_fixture_tree_leaves(self) -> None:
        summary_tree = _tree(
            ("mms", "mms1", "mec", "srvy", "l2", "epht89q"),
            ("mms", "mms2", "mec", "srvy", "l2", "epht89q"),
            ("mms", "mms3", "mec", "srvy", "l2", "epht89q"),
            ("mms", "mms4", "mec", "srvy", "l2", "epht89q"),
        )
        _options, targets = validate_download_tree(summary_tree)
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            main.print_target_summary(targets, main.Console())
        text = output.getvalue()
        self.assertIn("树形目标: 4 个叶子", text)
        self.assertIn("mms/mms1/mec/srvy/l2/epht89q", text)

    def test_config_error_returns_2_without_console_traceback(self) -> None:
        logger = mock.Mock(spec=logging.Logger)
        stderr = io.StringIO()
        with mock.patch.object(main, "setup_logger", return_value=(logger, Path("test.log"))), mock.patch.object(
            main, "load_config", side_effect=ConfigError("bad config")
        ), contextlib.redirect_stderr(stderr):
            code = main.main([])
        self.assertEqual(2, code)
        self.assertIn("bad config", stderr.getvalue())
        self.assertNotIn("Traceback", stderr.getvalue())

    def test_dry_run_does_not_prompt_or_enable_downloads(self) -> None:
        logger = mock.Mock(spec=logging.Logger)
        output = io.StringIO()
        with mock.patch.object(main, "setup_logger", return_value=(logger, Path("test.log"))), mock.patch.object(
            main, "load_config", return_value=_tree(("ace", "mag"))
        ), mock.patch.object(main, "run_targets", return_value=0) as run, mock.patch(
            "builtins.input", side_effect=AssertionError("dry-run must not prompt")
        ), contextlib.redirect_stdout(output):
            code = main.main(["--dry-run"])
        self.assertEqual(0, code)
        self.assertFalse(run.call_args.args[2])

    def test_main_prints_original_targets_and_runs_monthly_targets(self) -> None:
        tree = _tree(("ace", "mag"))
        tree["$time_range"] = ("2024-01-15", "2024-03-10")
        logger = mock.Mock(spec=logging.Logger)
        with mock.patch.object(
            main, "setup_logger", return_value=(logger, Path("test.log"))
        ), mock.patch.object(main, "load_config", return_value=tree), mock.patch.object(
            main, "print_config_summary"
        ) as config_summary, mock.patch.object(
            main, "print_target_summary"
        ) as target_summary, mock.patch.object(
            main, "run_targets", return_value=0
        ) as run:
            code = main.main(["--dry-run"])

        self.assertEqual(0, code)
        original_targets = config_summary.call_args.args[1]
        self.assertIs(original_targets, target_summary.call_args.args[0])
        self.assertEqual(1, len(original_targets))
        monthly_targets = run.call_args.args[0]
        self.assertEqual(
            [
                (date(2024, 1, 15), date(2024, 1, 31)),
                (date(2024, 2, 1), date(2024, 2, 29)),
                (date(2024, 3, 1), date(2024, 3, 10)),
            ],
            [(item.start_date, item.end_date) for item in monthly_targets],
        )

    def test_dry_run_prints_batch_plan_without_starting_transfer(self) -> None:
        options, targets = validate_download_tree(_tree(("mms", "mms1", "edp", "brst", "l2", "dce")))
        tasks = [
            SimpleNamespace(
                action="download",
                source="official",
                mission="mms",
                size=200 * 1024 * 1024,
                file_name=f"file_{index}.cdf",
            )
            for index in range(2)
        ]
        plan = PlanSummary(2, 0, 0, 0, 2, 0, 0, 400 * 1024 * 1024)
        output = io.StringIO()
        with mock.patch.object(main, "resolve_targets", return_value=([mock.Mock()], mock.Mock())), mock.patch.object(
            main, "build_tasks", return_value=(tasks, plan)
        ), mock.patch.object(main, "execute_downloads", side_effect=AssertionError("dry-run must not transfer")), contextlib.redirect_stdout(output):
            code = main.run_targets(
                targets, options, False, Path("test.log"), main.Console(), mock.Mock(spec=logging.Logger)
            )
        self.assertEqual(0, code)
        self.assertIn("MMS LASP batch enabled", output.getvalue())
        self.assertIn("batch groups 1", output.getvalue())

    def test_tree_targets_are_processed_in_declared_order(self) -> None:
        options, targets = validate_download_tree(_tree(("ace", "mag"), ("omni", "high_res_omni")))
        calls: list[str] = []

        def fake_resolve(items, *_args, **kwargs):
            calls.append(items[0].user_path)
            return [], kwargs["session"].stats

        with mock.patch.object(main, "resolve_targets", side_effect=fake_resolve), contextlib.redirect_stdout(io.StringIO()):
            code = main.run_targets(
                targets, options, False, Path("test.log"), main.Console(), mock.Mock(spec=logging.Logger)
            )
        self.assertEqual(0, code)
        self.assertEqual(["ace/mag", "omni/high_res_omni"], calls)

    def test_source_timeout_does_not_pollute_later_targets(self) -> None:
        options, targets = validate_download_tree(_tree(("ace", "mag"), ("omni", "high_res_omni")))
        calls: list[tuple[str, str]] = []

        def fake_resolve(items, *_args, **kwargs):
            source = kwargs["source"]
            calls.append((items[0].user_path, source))
            if items[0] is targets[0] and source == "cdaweb":
                raise SourceGroupUnavailable(source, items[0].user_path, "timeout")
            return [], kwargs["session"].stats

        with mock.patch.object(main, "resolve_targets", side_effect=fake_resolve), contextlib.redirect_stdout(io.StringIO()):
            code = main.run_targets(
                targets, options, False, Path("test.log"), main.Console(), mock.Mock(spec=logging.Logger)
            )
        self.assertEqual(0, code)
        self.assertEqual(
            [("ace/mag", "cdaweb"), ("ace/mag", "spdf"), ("omni/high_res_omni", "cdaweb")],
            calls,
        )

    def test_each_mms_target_restarts_from_official(self) -> None:
        tree = _tree(
            ("mms", "mms1", "fgm", "brst", "l2"),
            ("mms", "mms2", "fgm", "brst", "l2"),
        )
        options, targets = validate_download_tree(tree)
        calls: list[tuple[str, str]] = []

        def fake_resolve(items, *_args, **kwargs):
            source = kwargs["source"]
            calls.append((items[0].user_path, source))
            if items[0] is targets[0] and source == "official":
                raise SourceGroupUnavailable(source, items[0].user_path, "temporary failure")
            return [], kwargs["session"].stats

        with mock.patch.object(main, "resolve_targets", side_effect=fake_resolve), contextlib.redirect_stdout(io.StringIO()):
            code = main.run_targets(
                targets, options, False, Path("test.log"), main.Console(), mock.Mock(spec=logging.Logger)
            )
        self.assertEqual(0, code)
        self.assertEqual(
            [
                (targets[0].user_path, "official"),
                (targets[0].user_path, "cdaweb"),
                (targets[1].user_path, "official"),
            ],
            calls,
        )

    def test_each_month_restarts_from_official_and_uses_expanded_plan_total(self) -> None:
        tree = _tree(("mms", "mms1", "fgm", "brst", "l2"))
        tree["$time_range"] = ("2024-01-01", "2024-02-29")
        options, targets = validate_download_tree(tree)
        monthly_targets = main.expand_targets_by_month(targets)
        calls: list[tuple[date, str]] = []

        def fake_resolve(items, *_args, **kwargs):
            target = items[0]
            source = kwargs["source"]
            calls.append((target.start_date, source))
            if target.start_date == date(2024, 1, 1) and source == "official":
                raise SourceGroupUnavailable(source, target.user_path, "temporary failure")
            return [], kwargs["session"].stats

        output = io.StringIO()
        with mock.patch.object(
            main, "resolve_targets", side_effect=fake_resolve
        ), contextlib.redirect_stdout(output):
            code = main.run_targets(
                monthly_targets,
                options,
                False,
                Path("test.log"),
                main.Console(),
                mock.Mock(spec=logging.Logger),
            )

        self.assertEqual(0, code)
        self.assertEqual(
            [
                (date(2024, 1, 1), "official"),
                (date(2024, 1, 1), "cdaweb"),
                (date(2024, 2, 1), "official"),
            ],
            calls,
        )
        self.assertIn("[计划 1/2]", output.getvalue())
        self.assertIn("[计划 2/2]", output.getvalue())

    def test_mms_official_success_does_not_probe_fallbacks(self) -> None:
        options, targets = validate_download_tree(_tree(("mms", "mms1", "fgm", "brst", "l2")))
        calls: list[str] = []

        def fake_resolve(_items, *_args, **kwargs):
            calls.append(kwargs["source"])
            return [], kwargs["session"].stats

        with mock.patch.object(main, "resolve_targets", side_effect=fake_resolve), contextlib.redirect_stdout(io.StringIO()):
            code = main.run_targets(
                targets, options, False, Path("test.log"), main.Console(), mock.Mock(spec=logging.Logger)
            )
        self.assertEqual(0, code)
        self.assertEqual(["official"], calls)

    def test_non_mms_targets_do_not_use_mms_official_adapter(self) -> None:
        options, targets = validate_download_tree(_tree(("ace", "mag")))
        self.assertEqual(("cdaweb", "spdf"), main.target_source_priority(targets[0], options))

    def test_download_timeout_re_resolves_target_from_next_source(self) -> None:
        options, targets = validate_download_tree(_tree(("ace", "mag")))
        sources_seen: list[str] = []

        def fake_resolve(_targets, *_args, **kwargs):
            sources_seen.append(kwargs["source"])
            return [mock.Mock(source=kwargs["source"])], kwargs["session"].stats

        plan = PlanSummary(1, 0, 0, 0, 1, 0, 0, 1)
        with mock.patch.object(main, "resolve_targets", side_effect=fake_resolve), mock.patch.object(
            main, "build_tasks", return_value=([mock.Mock()], plan)
        ), mock.patch.object(
            main,
            "execute_downloads",
            side_effect=[DownloadSourceUnavailable("cdaweb", "ace/mag", "timeout"), DownloadRunSummary(total=1)],
        ), contextlib.redirect_stdout(io.StringIO()):
            code = main.run_targets(
                targets, options, True, Path("test.log"), main.Console(), mock.Mock(spec=logging.Logger)
            )
        self.assertEqual(0, code)
        self.assertEqual(["cdaweb", "spdf"], sources_seen)

    def test_all_sources_exhausted_reports_each_source(self) -> None:
        options, targets = validate_download_tree(_tree(("ace", "mag")))

        def fail(items, *_args, **kwargs):
            source = kwargs["source"]
            raise SourceGroupUnavailable(source, items[0].user_path, "timeout")

        with mock.patch.object(main, "resolve_targets", side_effect=fail), contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(ResolveError) as caught:
                main.run_targets(
                    targets, options, False, Path("test.log"), main.Console(), mock.Mock(spec=logging.Logger)
                )
        message = str(caught.exception)
        for source in ("cdaweb", "spdf"):
            self.assertIn(source, message)
