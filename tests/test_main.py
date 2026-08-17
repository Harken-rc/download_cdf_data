from __future__ import annotations

import contextlib
import copy
import io
import logging
from pathlib import Path
from unittest import mock

import main
from config import DOWNLOAD_OPTIONS, DOWNLOAD_REQUEST
from core import (
    ConfigError,
    DownloadRunSummary,
    PlanSummary,
    ResolveError,
    SourceGroupUnavailable,
    validate_and_expand_request,
    validate_options,
)
from downloads import DownloadSourceUnavailable

from tests.support import OfflineTestCase


class MainContractTests(OfflineTestCase):
    def test_default_target_summary_is_compact(self) -> None:
        targets = validate_and_expand_request(copy.deepcopy(DOWNLOAD_REQUEST))
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            main.print_target_summary(targets, main.Console())
        text = output.getvalue()
        self.assertIn("目标数: 123", text)
        self.assertIn("2022-12 -> 2026-04", text)
        self.assertLessEqual(len(text.splitlines()), 6)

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
            main, "load_config", return_value=(copy.deepcopy(DOWNLOAD_OPTIONS), copy.deepcopy(DOWNLOAD_REQUEST))
        ), mock.patch.object(main, "run_targets_monthly", return_value=0) as run, mock.patch(
            "builtins.input", side_effect=AssertionError("dry-run must not prompt")
        ), contextlib.redirect_stdout(output):
            code = main.main(["--dry-run"])
        self.assertEqual(0, code)
        self.assertFalse(run.call_args.args[2])

    def test_monthly_orchestrator_finishes_one_calendar_month_before_next(self) -> None:
        request = copy.deepcopy(DOWNLOAD_REQUEST)
        request["spacecraft"] = ["mms1", "mms2"]
        request["time_range"] = ("2024-01-01", "2024-02-29")
        targets = validate_and_expand_request(request)
        options_raw = copy.deepcopy(DOWNLOAD_OPTIONS)
        options_raw["download_dir"] = "/tmp/download-data-test-unused"
        options_raw["progress"] = False
        options = validate_options(options_raw)
        seen_months = []

        def fake_resolve(month_targets, *_args, **_kwargs):
            seen_months.append(([(item.year, item.month) for item in month_targets], _kwargs["source"]))
            session = _kwargs["session"]
            return [], session.stats

        empty_plan = PlanSummary(0, 0, 0, 0, 0, 0, 0, 0)
        logger = mock.Mock(spec=logging.Logger)
        with mock.patch.object(main, "resolve_targets", side_effect=fake_resolve), mock.patch.object(
            main, "build_tasks", return_value=([], empty_plan)
        ), contextlib.redirect_stdout(io.StringIO()):
            code = main.run_targets_monthly(
                targets,
                options,
                False,
                Path("test.log"),
                main.Console(),
                logger,
            )
        self.assertEqual(0, code)
        self.assertEqual(
            [
                ([("2024", "01"), ("2024", "01")], "spdf"),
                ([("2024", "02"), ("2024", "02")], "spdf"),
            ],
            seen_months,
        )

    def test_source_timeout_switches_the_whole_month_and_sticks_for_later_months(self) -> None:
        request = copy.deepcopy(DOWNLOAD_REQUEST)
        request["spacecraft"] = ["mms2", "mms3", "mms4"]
        request["time_range"] = ("2024-01-01", "2024-02-29")
        targets = validate_and_expand_request(request)
        raw = copy.deepcopy(DOWNLOAD_OPTIONS)
        raw["download_dir"] = "/tmp/download-data-test-unused"
        raw["progress"] = False
        options = validate_options(raw)
        calls = []

        def fake_resolve(month_targets, *_args, **kwargs):
            source = kwargs["source"]
            month = month_targets[0].month
            calls.append((month, source, [target.parts[1] for target in month_targets]))
            if month == "01" and source == "spdf":
                raise SourceGroupUnavailable(source, month_targets[1].user_path, "timeout")
            return [], kwargs["session"].stats

        empty = PlanSummary(0, 0, 0, 0, 0, 0, 0, 0)
        with mock.patch.object(main, "resolve_targets", side_effect=fake_resolve), mock.patch.object(
            main, "build_tasks", return_value=([], empty)
        ), contextlib.redirect_stdout(io.StringIO()):
            code = main.run_targets_monthly(
                targets, options, False, Path("test.log"), main.Console(), mock.Mock(spec=logging.Logger)
            )

        self.assertEqual(0, code)
        self.assertEqual(
            [
                ("01", "spdf", ["mms2", "mms3", "mms4"]),
                ("01", "cdaweb", ["mms2", "mms3", "mms4"]),
                ("02", "cdaweb", ["mms2", "mms3", "mms4"]),
            ],
            calls,
        )

    def test_download_timeout_re_resolves_the_whole_month_from_the_next_source(self) -> None:
        request = copy.deepcopy(DOWNLOAD_REQUEST)
        request["spacecraft"] = ["mms2", "mms3"]
        request["time_range"] = ("2024-01-01", "2024-01-31")
        targets = validate_and_expand_request(request)
        raw = copy.deepcopy(DOWNLOAD_OPTIONS)
        raw["download_dir"] = "/tmp/download-data-test-unused"
        raw["progress"] = False
        options = validate_options(raw)
        sources_seen = []

        def fake_resolve(_targets, *_args, **kwargs):
            sources_seen.append(kwargs["source"])
            return [mock.Mock(source=kwargs["source"])], kwargs["session"].stats

        empty = PlanSummary(1, 0, 0, 0, 1, 0, 0, 1)
        with mock.patch.object(main, "resolve_targets", side_effect=fake_resolve), mock.patch.object(
            main, "build_tasks", return_value=([mock.Mock()], empty)
        ), mock.patch.object(
            main,
            "execute_downloads",
            side_effect=[DownloadSourceUnavailable("spdf", "mms2", "timeout"), DownloadRunSummary(total=1)],
        ), contextlib.redirect_stdout(io.StringIO()):
            code = main.run_targets_monthly(
                targets, options, True, Path("test.log"), main.Console(), mock.Mock(spec=logging.Logger)
            )

        self.assertEqual(0, code)
        self.assertEqual(["spdf", "cdaweb"], sources_seen)

    def test_all_sources_exhausted_reports_each_source(self) -> None:
        request = copy.deepcopy(DOWNLOAD_REQUEST)
        request["spacecraft"] = ["mms2", "mms3"]
        request["time_range"] = ("2024-01-01", "2024-01-31")
        targets = validate_and_expand_request(request)
        raw = copy.deepcopy(DOWNLOAD_OPTIONS)
        raw["download_dir"] = "/tmp/download-data-test-unused"
        raw["progress"] = False
        options = validate_options(raw)

        def fail(month_targets, *_args, **kwargs):
            source = kwargs["source"]
            raise SourceGroupUnavailable(source, month_targets[0].user_path, "timeout")

        with mock.patch.object(main, "resolve_targets", side_effect=fail), contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(ResolveError) as caught:
                main.run_targets_monthly(
                    targets, options, False, Path("test.log"), main.Console(), mock.Mock(spec=logging.Logger)
                )
        message = str(caught.exception)
        for source in ("spdf", "cdaweb", "official"):
            self.assertIn(source, message)
