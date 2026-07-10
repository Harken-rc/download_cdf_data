from __future__ import annotations

import contextlib
import copy
import io
import logging
from pathlib import Path
from unittest import mock

import main
from config import DOWNLOAD_OPTIONS, DOWNLOAD_REQUEST
from core import ConfigError, PlanSummary, validate_and_expand_request, validate_options

from tests.support import OfflineTestCase


class MainContractTests(OfflineTestCase):
    def test_default_target_summary_is_compact(self) -> None:
        targets = validate_and_expand_request(copy.deepcopy(DOWNLOAD_REQUEST))
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            main.print_target_summary(targets, main.Console())
        text = output.getvalue()
        self.assertIn("目标数: 180", text)
        self.assertIn("2022-10 -> 2026-06", text)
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
            seen_months.append([(item.year, item.month) for item in month_targets])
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
            [[("2024", "01"), ("2024", "01")], [("2024", "02"), ("2024", "02")]],
            seen_months,
        )
