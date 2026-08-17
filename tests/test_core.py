from __future__ import annotations

import copy
import tempfile
from pathlib import Path

from config import DOWNLOAD_OPTIONS, DOWNLOAD_REQUEST
from core import (
    ConfigError,
    compare_versions,
    parse_size_text,
    validate_and_expand_request,
    validate_options,
)

from tests.support import OfflineTestCase


class OptionsValidationTests(OfflineTestCase):
    def valid_options(self, download_dir: Path) -> dict:
        raw = copy.deepcopy(DOWNLOAD_OPTIONS)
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
            ):
                for invalid in (0, 1, "False", "True", None):
                    with self.subTest(field=field, invalid=invalid):
                        raw = self.valid_options(Path(temp_dir))
                        raw[field] = invalid
                        with self.assertRaises(ConfigError):
                            validate_options(raw)

    def test_integer_options_reject_coercible_non_integers(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            for field in ("max_concurrent", "max_retries", "timeout_seconds"):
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


class RequestExpansionTests(OfflineTestCase):
    def test_default_request_expands_month_first(self) -> None:
        targets = validate_and_expand_request(copy.deepcopy(DOWNLOAD_REQUEST))

        self.assertEqual(123, len(targets))
        self.assertEqual(
            [
                ("mms2", "2022", "12"),
                ("mms3", "2022", "12"),
                ("mms4", "2022", "12"),
                ("mms2", "2023", "01"),
                ("mms3", "2023", "01"),
            ],
            [(target.parts[1], target.year, target.month) for target in targets[:5]],
        )

    def test_month_is_outer_loop_for_multiple_products(self) -> None:
        request = {
            "mission": "mms",
            "spacecraft": ["mms1", "mms2"],
            "instrument": "fpi",
            "time_range": ("2024-01-01", "2024-02-29"),
            "data_tree": {"brst": {"l2": {"dis-moms": {}, "des-moms": {}}}},
        }

        targets = validate_and_expand_request(request)
        self.assertEqual(["01"] * 4 + ["02"] * 4, [target.month for target in targets])

    def test_duplicate_spacecraft_are_rejected(self) -> None:
        request = copy.deepcopy(DOWNLOAD_REQUEST)
        request["spacecraft"] = ["mms1", "mms1"]
        with self.assertRaises(ConfigError):
            validate_and_expand_request(request)

    def test_path_components_cannot_escape_download_tree(self) -> None:
        cases = (
            ("mission", "../mms"),
            ("mission", "/absolute"),
            ("spacecraft", "mms1/../../escape"),
            ("spacecraft", r"mms1\..\escape"),
            ("instrument", "."),
            ("instrument", "fpi/subdir"),
        )
        for field, value in cases:
            with self.subTest(field=field, value=value):
                request = copy.deepcopy(DOWNLOAD_REQUEST)
                request[field] = value
                with self.assertRaises(ConfigError):
                    validate_and_expand_request(request)

    def test_data_tree_keys_must_be_safe_single_segments(self) -> None:
        for key in ("..", ".", "/absolute", "nested/product", r"nested\product", "C:escape"):
            with self.subTest(key=key):
                request = copy.deepcopy(DOWNLOAD_REQUEST)
                request["data_tree"] = {key: {}}
                with self.assertRaises(ConfigError):
                    validate_and_expand_request(request)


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
