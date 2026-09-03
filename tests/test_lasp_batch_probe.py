from __future__ import annotations

import tempfile
import warnings
import zipfile
from pathlib import Path

from tests.support import OfflineTestCase
from tools.lasp_batch_probe import (
    build_batch_url,
    detect_response_type,
    inspect_zip,
    parse_content_range,
    parse_http_header_blocks,
    select_final_header_block,
)


FILE_A = "mms1_edp_brst_l2_dce_20200801133613_v3.0.1.cdf"
FILE_B = "mms1_edp_brst_l2_dce_20200801134103_v3.0.1.cdf"


def write_zip(path: Path, entries: list[tuple[str, bytes]]) -> None:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)
        with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_STORED) as archive:
            for name, payload in entries:
                archive.writestr(name, payload)


class HttpParsingTests(OfflineTestCase):
    def test_200_header_block(self) -> None:
        blocks = parse_http_header_blocks(
            "HTTP/1.1 200 OK\r\nContent-Type: application/zip\r\nContent-Length: 10\r\n\r\n"
        )
        self.assertEqual(200, blocks[0][0])
        self.assertEqual("application/zip", blocks[0][1]["content-type"])

    def test_206_and_content_range(self) -> None:
        blocks = parse_http_header_blocks(
            "HTTP/2 206\r\nContent-Range: bytes 10-19/20\r\nContent-Length: 10\r\n\r\n"
        )
        self.assertEqual(206, blocks[0][0])
        self.assertEqual((10, 19, 20), parse_content_range(blocks[0][1]["content-range"]))
        for invalid in (None, "bytes 10-19/*", "bytes 20-19/30", "bytes 0-30/30"):
            with self.subTest(invalid=invalid):
                self.assertIsNone(parse_content_range(invalid))

    def test_429_retry_after(self) -> None:
        blocks = parse_http_header_blocks(
            "HTTP/1.1 429 Too Many Requests\r\nRetry-After: 120\r\nContent-Length: 0\r\n\r\n"
        )
        self.assertEqual(429, blocks[0][0])
        self.assertEqual("120", blocks[0][1]["retry-after"])

    def test_redirect_blocks_select_only_final_response(self) -> None:
        blocks = parse_http_header_blocks(
            "HTTP/1.1 302 Found\r\nETag: redirect\r\nLocation: /next\r\n\r\n"
            "HTTP/2 200\r\nETag: final\r\nContent-Type: application/zip\r\n\r\n"
        )
        self.assertEqual((200, {"etag": "final", "content-type": "application/zip"}), select_final_header_block(blocks, 200))
        self.assertIsNone(select_final_header_block(blocks, 206))

    def test_batch_url_uses_documented_files_parameter(self) -> None:
        url = build_batch_url([FILE_A, FILE_B])
        self.assertIn("/download/science?files=", url)
        self.assertIn(f"{FILE_A},{FILE_B}", url)
        with self.assertRaises(ValueError):
            build_batch_url([FILE_A])
        with self.assertRaises(ValueError):
            build_batch_url([FILE_A, "../evil.cdf"])


class ZipInspectionTests(OfflineTestCase):
    def inspect(self, entries: list[tuple[str, bytes]], expected: list[str] | None = None):
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        path = Path(temp_dir.name) / "response.bin"
        write_zip(path, entries)
        return path, inspect_zip(path, expected or [FILE_A, FILE_B])

    def test_normal_two_cdf_archive(self) -> None:
        path, report = self.inspect([(FILE_A, b"cdf-a"), (FILE_B, b"cdf-b")])
        self.assertEqual("ZIP", detect_response_type(path, {"content-type": "application/octet-stream"}))
        self.assertTrue(report.expected_set_match)
        self.assertTrue(report.crc_passed)
        self.assertEqual("BARE_FILENAMES", report.entry_name_form)
        self.assertTrue(report.suitable)

    def test_missing_expected_file(self) -> None:
        _path, report = self.inspect([(FILE_A, b"cdf-a")])
        self.assertFalse(report.expected_set_match)
        self.assertEqual((FILE_B,), report.missing_files)

    def test_unexpected_file(self) -> None:
        extra = "unexpected.cdf"
        _path, report = self.inspect([(FILE_A, b"a"), (FILE_B, b"b"), (extra, b"x")])
        self.assertFalse(report.expected_set_match)
        self.assertEqual((extra,), report.unexpected_files)

    def test_duplicate_basename_and_duplicate_entry(self) -> None:
        _path, report = self.inspect(
            [(f"first/{FILE_A}", b"a"), (f"second/{FILE_A}", b"a2"), (FILE_B, b"b")]
        )
        self.assertEqual((FILE_A,), report.duplicate_basenames)
        self.assertEqual("MIXED_BARE_AND_PATHS", report.entry_name_form)
        self.assertFalse(report.suitable)

        _path, duplicate = self.inspect([(FILE_A, b"a"), (FILE_A, b"a2"), (FILE_B, b"b")])
        self.assertEqual((FILE_A,), duplicate.duplicate_entries)

    def test_zip_slip_paths_are_reported_without_extraction(self) -> None:
        unsafe_names = (f"../{FILE_A}", f"/{FILE_B}", r"C:\escape.cdf")
        _path, report = self.inspect([(name, b"x") for name in unsafe_names], expected=[FILE_A, FILE_B])
        self.assertEqual(tuple(sorted(unsafe_names)), report.unsafe_paths)
        self.assertFalse(report.suitable)

    def test_unsafe_directory_entry_is_reported(self) -> None:
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        path = Path(temp_dir.name) / "unsafe-directory.zip"
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr("../escape/", b"")
            archive.writestr(FILE_A, b"a")
            archive.writestr(FILE_B, b"b")
        report = inspect_zip(path, [FILE_A, FILE_B])
        self.assertEqual(("../escape/",), report.unsafe_paths)
        self.assertFalse(report.suitable)

    def test_crc_failure_is_reported(self) -> None:
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        path = Path(temp_dir.name) / "corrupt.zip"
        marker = b"UNIQUE-CDF-CONTENT"
        write_zip(path, [(FILE_A, marker), (FILE_B, b"other")])
        raw = bytearray(path.read_bytes())
        raw[raw.index(marker)] ^= 0xFF
        path.write_bytes(raw)
        report = inspect_zip(path, [FILE_A, FILE_B])
        self.assertFalse(report.crc_passed)
        self.assertIsNotNone(report.error or report.bad_crc_entry)

    def test_non_zip_response(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "response.bin"
            path.write_bytes(b"not a zip response")
            self.assertEqual("OTHER", detect_response_type(path, {"content-type": "text/plain"}))
            report = inspect_zip(path, [FILE_A, FILE_B])
        self.assertFalse(report.crc_passed)
        self.assertIsNotNone(report.error)
