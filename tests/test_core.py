from __future__ import annotations

import copy
import tempfile
from datetime import date
from pathlib import Path

from core import (
    ConfigError,
    DEFAULT_TREE_OPTIONS,
    UserTarget,
    compare_versions,
    expand_targets_by_month,
    parse_size_text,
    validate_download_tree,
    validate_options,
)

from tests.support import OfflineTestCase


TEST_DOWNLOAD_TREE = {
    "$download_dir": "/tmp/data",
    "$time_range": ("2022-10-01", "2026-08-01"),
    "$source_priority": ["official", "cdaweb", "spdf"],
    "mms": {
        "mms1": {"mec": {"srvy": {"l2": {"epht89q": {}}}}},
        "mms2": {"mec": {"srvy": {"l2": {"epht89q": {}}}}},
        "mms3": {"mec": {"srvy": {"l2": {"epht89q": {}}}}},
        "mms4": {"mec": {"srvy": {"l2": {"epht89q": {}}}}},
    },
}


class OptionsValidationTests(OfflineTestCase):
    def valid_options(self, download_dir: Path) -> dict:
        raw = copy.deepcopy(DEFAULT_TREE_OPTIONS)
        raw["download_dir"] = str(download_dir)
        raw["source_priority"] = ["cdaweb", "official"]
        raw["max_concurrent"] = 2
        raw["max_retries"] = 2
        raw["timeout_seconds"] = 2
        raw["confirm_before_download"] = False
        raw["resume"] = True
        raw["overwrite_lower_version"] = True
        raw["progress"] = False
        raw["cache_remote_listing"] = True
        return raw

    def test_boolean_options_require_real_bool_values(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            for field in (
                "confirm_before_download",
                "resume",
                "overwrite_lower_version",
                "progress",
                "cache_remote_listing",
                "lasp_batch_enabled",
            ):
                for invalid in (0, 1, "False", "True", None):
                    with self.subTest(field=field, invalid=invalid):
                        raw = self.valid_options(Path(temp_dir))
                        raw[field] = invalid
                        with self.assertRaises(ConfigError):
                            validate_options(raw)

    def test_integer_options_reject_coercible_non_integers(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            for field in (
                "max_concurrent",
                "max_retries",
                "timeout_seconds",
                "lasp_batch_target_mib",
                "lasp_batch_max_mib",
                "lasp_batch_max_files",
            ):
                for invalid in (True, 2.0, "2"):
                    with self.subTest(field=field, invalid=invalid):
                        raw = self.valid_options(Path(temp_dir))
                        raw[field] = invalid
                        with self.assertRaises(ConfigError):
                            validate_options(raw)

    def test_duplicate_sources_are_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            raw = self.valid_options(Path(temp_dir))
            raw["source_priority"] = ["cdaweb", "cdaweb"]
            with self.assertRaises(ConfigError):
                validate_options(raw)

    def test_spdf_is_a_supported_source(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            raw = self.valid_options(Path(temp_dir))
            raw["source_priority"] = ["spdf", "cdaweb", "official"]
            options = validate_options(raw)
            self.assertEqual(("spdf", "cdaweb", "official"), options.source_priority)

    def test_lasp_request_interval_requires_a_nonnegative_finite_number(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            for invalid in (True, -1, float("inf"), float("nan"), "5"):
                with self.subTest(invalid=invalid):
                    raw = self.valid_options(Path(temp_dir))
                    raw["lasp_min_request_interval_seconds"] = invalid
                    with self.assertRaises(ConfigError):
                        validate_options(raw)

            raw = self.valid_options(Path(temp_dir))
            raw["lasp_min_request_interval_seconds"] = 2.5
            self.assertEqual(2.5, validate_options(raw).lasp_min_request_interval_seconds)

    def test_nmdb_request_interval_requires_a_nonnegative_finite_number(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            for invalid in (True, -1, float("inf"), float("nan"), "3"):
                with self.subTest(invalid=invalid):
                    raw = self.valid_options(Path(temp_dir))
                    raw["nmdb_min_request_interval_seconds"] = invalid
                    with self.assertRaises(ConfigError):
                        validate_options(raw)

            raw = self.valid_options(Path(temp_dir))
            raw["nmdb_min_request_interval_seconds"] = 1.5
            self.assertEqual(1.5, validate_options(raw).nmdb_min_request_interval_seconds)

    def test_lasp_batch_limits_are_validated_together(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            raw = self.valid_options(Path(temp_dir))
            raw["lasp_batch_target_mib"] = 0
            with self.assertRaises(ConfigError):
                validate_options(raw)

            raw = self.valid_options(Path(temp_dir))
            raw["lasp_batch_target_mib"] = 501
            raw["lasp_batch_max_mib"] = 500
            with self.assertRaises(ConfigError):
                validate_options(raw)

            raw = self.valid_options(Path(temp_dir))
            raw["lasp_batch_max_files"] = 1
            with self.assertRaises(ConfigError):
                validate_options(raw)


class DownloadTreeTests(OfflineTestCase):
    def test_fixture_tree_expands_to_folder_leaf_targets(self) -> None:
        options, targets = validate_download_tree(copy.deepcopy(TEST_DOWNLOAD_TREE))
        self.assertEqual("/tmp/data", str(options.download_dir))
        self.assertEqual(("official", "cdaweb", "spdf"), options.source_priority)
        self.assertEqual(5, options.max_concurrent)
        self.assertEqual(4, len(targets))
        self.assertEqual(
            ("mms", "mms1", "mec", "srvy", "l2", "epht89q"),
            targets[0].parts,
        )
        self.assertEqual("2022-10-01", str(targets[0].start_date))

    def test_tree_source_priority_can_be_configured_at_root(self) -> None:
        raw = {
            "$download_dir": "/tmp/data",
            "$source_priority": ["official", "spdf"],
            "mms": {"mms1": {"fgm": {"brst": {"l2": {}}}}},
        }
        options, _targets = validate_download_tree(raw)
        self.assertEqual(("official", "spdf"), options.source_priority)

    def test_tree_source_priority_reuses_strict_validation(self) -> None:
        for invalid in ([], "official", ["official", "official"], ["unknown"]):
            with self.subTest(invalid=invalid):
                raw = {"$download_dir": "/tmp/data", "$source_priority": invalid, "mms": {}}
                with self.assertRaises(ConfigError):
                    validate_download_tree(raw)

    def test_tree_source_priority_is_root_only(self) -> None:
        raw = {
            "$download_dir": "/tmp/data",
            "mms": {"$source_priority": ["official"], "mms1": {"fgm": {}}},
        }
        with self.assertRaises(ConfigError):
            validate_download_tree(raw)

    def test_lasp_batch_controls_are_root_only(self) -> None:
        for key, value in (
            ("$lasp_batch_enabled", True),
            ("$lasp_batch_target_mib", 300),
            ("$lasp_batch_max_mib", 500),
            ("$lasp_batch_max_files", 12),
        ):
            with self.subTest(key=key):
                raw = {"$download_dir": "/tmp/data", "mms": {key: value, "mms1": {}}}
                with self.assertRaises(ConfigError):
                    validate_download_tree(raw)

    def test_nmdb_request_interval_is_root_only(self) -> None:
        raw = {
            "$download_dir": "/tmp/data",
            "nmdb": {"$nmdb_min_request_interval_seconds": 1, "1h": {}},
        }
        with self.assertRaises(ConfigError):
            validate_download_tree(raw)

    def test_tree_supports_paths_without_spacecraft_or_instrument(self) -> None:
        raw = {
            "$download_dir": "/tmp/data",
            "$time_range": ("2024-01-01", "2024-12-31"),
            "omni": {"high_res_omni": {"monthly_1min": {}}},
            "aaa_groundbased": {"indices": {}},
        }
        _options, targets = validate_download_tree(raw)
        self.assertEqual(
            [("omni", "high_res_omni", "monthly_1min"), ("aaa_groundbased", "indices")],
            [target.parts for target in targets],
        )

    def test_branch_time_range_overrides_root(self) -> None:
        raw = {
            "$download_dir": "/tmp/data",
            "$time_range": ("2024-01-01", "2024-12-31"),
            "ace": {"mag": {}},
            "omni": {
                "$time_range": ("1981-01-01", "1981-02-28"),
                "high_res_omni": {"monthly_1min": {}},
            },
        }
        _options, targets = validate_download_tree(raw)
        self.assertEqual("2024-01-01", str(targets[0].start_date))
        self.assertEqual("1981-01-01", str(targets[1].start_date))

    def test_branch_can_disable_inherited_time_filter(self) -> None:
        raw = {
            "$download_dir": "/tmp/data",
            "$time_range": ("2024-01-01", "2024-12-31"),
            "ace": {"$time_range": None, "documents": {}},
        }
        _options, targets = validate_download_tree(raw)
        self.assertIsNone(targets[0].start_date)
        self.assertIsNone(targets[0].end_date)

    def test_tree_path_components_cannot_escape_download_root(self) -> None:
        for key in ("..", ".", "/absolute", "nested/product", r"nested\product", "C:escape"):
            with self.subTest(key=key):
                raw = {"$download_dir": "/tmp/data", key: {}}
                with self.assertRaises(ConfigError):
                    validate_download_tree(raw)

    def test_unknown_control_key_is_rejected(self) -> None:
        raw = {"$download_dir": "/tmp/data", "$mystery": True, "ace": {}}
        with self.assertRaises(ConfigError):
            validate_download_tree(raw)

    def test_targets_expand_by_month_without_changing_other_fields(self) -> None:
        target = UserTarget(
            parts=("ace", "mag"),
            user_path="ace/mag",
            year=None,
            month=None,
            start_date=date(2020, 8, 15),
            end_date=date(2020, 12, 10),
            file_glob="*.cdf",
        )

        expanded = expand_targets_by_month([target])

        self.assertEqual(
            [
                (date(2020, 8, 15), date(2020, 8, 31)),
                (date(2020, 9, 1), date(2020, 9, 30)),
                (date(2020, 10, 1), date(2020, 10, 31)),
                (date(2020, 11, 1), date(2020, 11, 30)),
                (date(2020, 12, 1), date(2020, 12, 10)),
            ],
            [(item.start_date, item.end_date) for item in expanded],
        )
        for item in expanded:
            self.assertEqual(target.parts, item.parts)
            self.assertEqual(target.user_path, item.user_path)
            self.assertEqual(target.year, item.year)
            self.assertEqual(target.month, item.month)
            self.assertEqual(target.file_glob, item.file_glob)

    def test_month_expansion_preserves_target_order(self) -> None:
        first = UserTarget(
            ("ace", "mag"), "ace/mag", None, None, date(2024, 1, 1), date(2024, 2, 29)
        )
        second = UserTarget(
            ("omni", "hourly"),
            "omni/hourly",
            None,
            None,
            date(2024, 3, 1),
            date(2024, 4, 30),
        )

        expanded = expand_targets_by_month([first, second])

        self.assertEqual(
            ["ace/mag", "ace/mag", "omni/hourly", "omni/hourly"],
            [item.user_path for item in expanded],
        )

    def test_month_expansion_sorts_targets_by_month(self) -> None:
        mms1 = UserTarget(
            ("mms", "mms1", "fgm", "srvy", "l2"),
            "mms/mms1/fgm/srvy/l2",
            None,
            None,
            date(2021, 7, 15),
            date(2021, 9, 30),
        )
        mms2 = UserTarget(
            ("mms", "mms2", "fgm", "srvy", "l2"),
            "mms/mms2/fgm/srvy/l2",
            None,
            None,
            date(2021, 6, 1),
            date(2021, 8, 31),
        )

        expanded = expand_targets_by_month([mms1, mms2])

        self.assertEqual(
            [
                ("mms/mms2/fgm/srvy/l2", date(2021, 6, 1), date(2021, 6, 30)),
                ("mms/mms1/fgm/srvy/l2", date(2021, 7, 15), date(2021, 7, 31)),
                ("mms/mms2/fgm/srvy/l2", date(2021, 7, 1), date(2021, 7, 31)),
                ("mms/mms1/fgm/srvy/l2", date(2021, 8, 1), date(2021, 8, 31)),
                ("mms/mms2/fgm/srvy/l2", date(2021, 8, 1), date(2021, 8, 31)),
                ("mms/mms1/fgm/srvy/l2", date(2021, 9, 1), date(2021, 9, 30)),
            ],
            [(item.user_path, item.start_date, item.end_date) for item in expanded],
        )

    def test_month_expansion_keeps_ineligible_targets_unchanged(self) -> None:
        targets = [
            UserTarget(("ace", "mag"), "ace/mag", None, None),
            UserTarget(
                ("ace", "mag", "2020"),
                "ace/mag/2020",
                None,
                None,
                date(2020, 1, 1),
                date(2020, 12, 31),
            ),
            UserTarget(
                ("ace", "mag", "2020", "08"),
                "ace/mag/2020/08",
                None,
                None,
                date(2020, 8, 1),
                date(2020, 8, 31),
            ),
            UserTarget(
                ("ace", "mag", "2020", "08", "15"),
                "ace/mag/2020/08/15",
                None,
                None,
                date(2020, 8, 1),
                date(2020, 9, 30),
            ),
            UserTarget(
                ("ace", "file.cdf.gz"),
                "ace/file.cdf.gz",
                None,
                None,
                date(2020, 8, 1),
                date(2020, 9, 30),
            ),
        ]

        expanded = expand_targets_by_month(targets)

        self.assertEqual(targets, expanded)
        for original, result in zip(targets, expanded):
            self.assertIs(original, result)


class ParsingTests(OfflineTestCase):
    def test_size_parser_accepts_only_plain_nonnegative_byte_counts(self) -> None:
        self.assertEqual(0, parse_size_text("0"))
        self.assertEqual(12345, parse_size_text(" 12345 "))
        for invalid in ("1K", "1.0", "-1", "1,024", "", "12 bytes"):
            with self.subTest(invalid=invalid):
                self.assertIsNone(parse_size_text(invalid))

    def test_version_comparison_pads_missing_components_with_zero(self) -> None:
        self.assertEqual(0, compare_versions((1,), (1, 0, 0)))
        self.assertEqual(1, compare_versions((1, 2), (1, 1, 99)))
        self.assertEqual(-1, compare_versions((2, 0, 9), (2, 1)))
