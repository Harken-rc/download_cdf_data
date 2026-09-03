#!/usr/bin/env python3
"""Controlled, manual probe for the LASP MMS SDC batch download endpoint.

This diagnostic is intentionally separate from the production downloader.  It
uses serial curl requests, writes only below ``probe_output/``, and never
extracts archive entries.
"""

from __future__ import annotations

import argparse
import hashlib
import math
import re
import shutil
import subprocess
import sys
import time
import urllib.parse
import zipfile
from collections import Counter
from dataclasses import dataclass
from email.message import Message
from pathlib import Path, PurePosixPath


BATCH_ENDPOINT = "https://lasp.colorado.edu/mms/sdc/public/files/api/v1/download/science"
DEFAULT_PARTIAL_BYTES = 10 * 1024 * 1024
DEFAULT_REQUEST_INTERVAL_SECONDS = 5.0
HTTP_STATUS_RE = re.compile(r"^HTTP/\S+\s+(\d{3})(?:\s|$)", re.IGNORECASE)
WRITE_OUT_STATUS_RE = re.compile(r"^PROBE_HTTP_CODE:(\d{3})$", re.MULTILINE)
WRITE_OUT_URL_RE = re.compile(r"^PROBE_EFFECTIVE_URL:(.*)$", re.MULTILINE)
CONTENT_RANGE_RE = re.compile(r"bytes\s+(\d+)-(\d+)/(\d+)", re.IGNORECASE)
CDF_MAGICS = {bytes.fromhex("cdf30001"), bytes.fromhex("cdf26002"), bytes.fromhex("0000ffff")}
PROBE_USER_AGENT = "download-data-lasp-batch-probe/1.0"
ARTIFACT_NAMES = (
    "head_response.bin",
    "head_response.headers",
    "batch_response.bin",
    "full_request1.headers",
    "repeat_response.bin",
    "full_request2.headers",
    "batch.part1",
    "range_part1.headers",
    "batch.part2",
    "range_part2.headers",
    "reconstructed.zip",
)


class ProbeError(RuntimeError):
    """The probe could not complete safely."""


@dataclass(frozen=True)
class HttpMetadata:
    status: int | None
    effective_url: str | None
    headers: dict[str, str]


@dataclass(frozen=True)
class CurlResult:
    returncode: int
    metadata: HttpMetadata
    stderr: str


@dataclass(frozen=True)
class ZipEntryReport:
    filename: str
    uncompressed_size: int
    compressed_size: int
    crc: int
    is_dir: bool


@dataclass(frozen=True)
class ZipInspection:
    entries: tuple[ZipEntryReport, ...]
    expected_set_match: bool
    missing_files: tuple[str, ...]
    unexpected_files: tuple[str, ...]
    duplicate_basenames: tuple[str, ...]
    duplicate_entries: tuple[str, ...]
    unsafe_paths: tuple[str, ...]
    crc_passed: bool
    bad_crc_entry: str | None
    error: str | None = None

    @property
    def suitable(self) -> bool:
        return (
            self.error is None
            and self.expected_set_match
            and not self.duplicate_basenames
            and not self.duplicate_entries
            and not self.unsafe_paths
            and self.crc_passed
        )

    @property
    def entry_name_form(self) -> str:
        file_names = [entry.filename for entry in self.entries if not entry.is_dir]
        if not file_names:
            return "NO_FILES"
        bare = ["/" not in name and "\\" not in name for name in file_names]
        if all(bare):
            return "BARE_FILENAMES"
        if any(bare):
            return "MIXED_BARE_AND_PATHS"
        return "PATHS_PRESENT"


def build_batch_url(file_names: list[str]) -> str:
    """Build the documented ``files=`` request with safe, unique basenames."""

    if len(file_names) < 2:
        raise ValueError("至少需要两个 MMS CDF 文件名。")
    cleaned: list[str] = []
    for raw_name in file_names:
        name = raw_name.strip()
        if (
            not name
            or name in {".", ".."}
            or "/" in name
            or "\\" in name
            or "\x00" in name
            or "," in name
            or re.match(r"^[A-Za-z]:", name)
        ):
            raise ValueError(f"必须传入不含路径和逗号的安全裸文件名: {raw_name!r}")
        if not name.lower().endswith((".cdf", ".cdf.gz")):
            raise ValueError(f"probe 仅接受 MMS CDF 文件名: {raw_name!r}")
        cleaned.append(name)
    if len(set(cleaned)) != len(cleaned):
        raise ValueError("请求文件名不能重复。")
    query = urllib.parse.urlencode({"files": ",".join(cleaned)}, safe=",")
    return f"{BATCH_ENDPOINT}?{query}"


def parse_http_header_blocks(raw_headers: str) -> list[tuple[int, dict[str, str]]]:
    """Parse all HTTP blocks produced by curl ``--dump-header``."""

    blocks: list[tuple[int, dict[str, str]]] = []
    status: int | None = None
    headers: dict[str, str] = {}
    last_name: str | None = None

    def finish() -> None:
        nonlocal status, headers, last_name
        if status is not None:
            blocks.append((status, headers))
        status = None
        headers = {}
        last_name = None

    for raw_line in raw_headers.splitlines():
        line = raw_line.rstrip("\r")
        match = HTTP_STATUS_RE.match(line)
        if match:
            finish()
            status = int(match.group(1))
            continue
        if status is None:
            continue
        if not line:
            finish()
            continue
        if line[:1].isspace() and last_name is not None:
            headers[last_name] = f"{headers[last_name]} {line.strip()}"
            continue
        if ":" not in line:
            continue
        name, value = line.split(":", 1)
        last_name = name.strip().lower()
        headers[last_name] = value.strip()
    finish()
    return blocks


def parse_write_out(stdout: str) -> tuple[int | None, str | None]:
    status_matches = WRITE_OUT_STATUS_RE.findall(stdout)
    url_matches = WRITE_OUT_URL_RE.findall(stdout)
    status = int(status_matches[-1]) if status_matches and int(status_matches[-1]) != 0 else None
    effective_url = url_matches[-1].strip() if url_matches and url_matches[-1].strip() else None
    return status, effective_url


def select_final_header_block(
    blocks: list[tuple[int, dict[str, str]]], final_status: int | None
) -> tuple[int, dict[str, str]] | None:
    """Select only the final non-informational response, never a redirect."""

    candidates = [block for block in blocks if not 100 <= block[0] < 200]
    if not candidates:
        return None
    final = candidates[-1]
    if final_status is not None and final[0] != final_status:
        return None
    return final


def parse_content_range(value: str | None) -> tuple[int, int, int] | None:
    match = CONTENT_RANGE_RE.fullmatch((value or "").strip())
    if not match:
        return None
    start, end, total = (int(match.group(index)) for index in (1, 2, 3))
    if start > end or end >= total:
        return None
    return start, end, total


def response_validator(headers: dict[str, str]) -> tuple[str, str] | None:
    etag = headers.get("etag", "").strip()
    if etag and not etag.lower().startswith("w/"):
        return "ETag", etag
    last_modified = headers.get("last-modified", "").strip()
    if last_modified:
        return "Last-Modified", last_modified
    return None


def content_disposition_filename(value: str | None) -> str | None:
    if not value:
        return None
    message = Message()
    message["content-disposition"] = value
    return message.get_filename()


def detect_response_type(path: Path, headers: dict[str, str]) -> str:
    """Classify from bytes plus server metadata, not the local extension."""

    try:
        with path.open("rb") as handle:
            prefix = handle.read(8)
    except OSError:
        return "OTHER"
    content_type = headers.get("content-type", "").lower()
    server_name = (content_disposition_filename(headers.get("content-disposition")) or "").lower()
    if zipfile.is_zipfile(path) or prefix.startswith((b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08")):
        return "ZIP"
    if "zip" in content_type or server_name.endswith(".zip"):
        return "ZIP"
    if len(prefix) >= 4 and prefix[:4] in CDF_MAGICS:
        return "CDF"
    if "cdf" in content_type or server_name.endswith((".cdf", ".cdf.gz")):
        return "CDF"
    return "OTHER"


def zip_entry_is_unsafe(filename: str) -> bool:
    normalized = filename.replace("\\", "/")
    if normalized.startswith(("/", "//")) or re.match(r"^[A-Za-z]:", normalized):
        return True
    return ".." in PurePosixPath(normalized).parts


def inspect_zip(path: Path, expected_files: list[str]) -> ZipInspection:
    """Inspect an archive without extracting any member."""

    try:
        with zipfile.ZipFile(path) as archive:
            infos = archive.infolist()
            entries = tuple(
                ZipEntryReport(
                    info.filename,
                    info.file_size,
                    info.compress_size,
                    info.CRC,
                    info.is_dir(),
                )
                for info in infos
            )
            file_names = [info.filename for info in infos if not info.is_dir()]
            basenames = [PurePosixPath(name.replace("\\", "/")).name for name in file_names]
            entry_counts = Counter(info.filename for info in infos)
            basename_counts = Counter(basenames)
            expected = set(expected_files)
            actual = set(basenames)
            unsafe = tuple(sorted({info.filename for info in infos if zip_entry_is_unsafe(info.filename)}))
            bad_crc_entry: str | None = None
            crc_passed = False
            error: str | None = None
            try:
                bad_crc_entry = archive.testzip()
                crc_passed = bad_crc_entry is None
            except (OSError, RuntimeError, zipfile.BadZipFile) as exc:
                error = f"CRC check failed: {exc}"
            return ZipInspection(
                entries=entries,
                expected_set_match=expected == actual,
                missing_files=tuple(sorted(expected - actual)),
                unexpected_files=tuple(sorted(actual - expected)),
                duplicate_basenames=tuple(sorted(name for name, count in basename_counts.items() if count > 1)),
                duplicate_entries=tuple(sorted(name for name, count in entry_counts.items() if count > 1)),
                unsafe_paths=unsafe,
                crc_passed=crc_passed,
                bad_crc_entry=bad_crc_entry,
                error=error,
            )
    except (OSError, zipfile.BadZipFile) as exc:
        return ZipInspection((), False, tuple(sorted(set(expected_files))), (), (), (), (), False, None, str(exc))


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def parse_nonnegative_int_header(headers: dict[str, str], name: str) -> int | None:
    raw = headers.get(name.lower())
    if raw is None:
        return None
    try:
        value = int(raw)
    except ValueError:
        return None
    return value if value >= 0 else None


class RequestPacer:
    def __init__(self, interval_seconds: float) -> None:
        self.interval_seconds = interval_seconds
        self.last_start: float | None = None

    def wait_for_slot(self) -> None:
        now = time.monotonic()
        if self.last_start is not None:
            delay = max(0.0, self.last_start + self.interval_seconds - now)
            if delay:
                print(f"Waiting {delay:.1f}s before the next LASP request...")
                time.sleep(delay)
        self.last_start = time.monotonic()


def run_curl(
    url: str,
    body_path: Path,
    header_path: Path,
    *,
    head_only: bool = False,
    byte_range: str | None = None,
    if_range: str | None = None,
) -> CurlResult:
    curl_path = shutil.which("curl")
    if curl_path is None:
        raise ProbeError("PATH 中未找到系统 curl。")
    args = [
        curl_path,
        "--disable",
        "--location",
        "--fail",
        "--retry",
        "0",
        "--connect-timeout",
        "60",
        "--speed-limit",
        "20480",
        "--speed-time",
        "120",
        "--silent",
        "--show-error",
        "--user-agent",
        PROBE_USER_AGENT,
        "--dump-header",
        str(header_path),
        "--output",
        str(body_path),
        "--write-out",
        "\nPROBE_HTTP_CODE:%{http_code}\nPROBE_EFFECTIVE_URL:%{url_effective}\n",
    ]
    if head_only:
        args.append("--head")
    if byte_range is not None:
        args.extend(("--range", byte_range))
    if if_range is not None:
        args.extend(("--header", f"If-Range: {if_range}"))
    args.append(url)
    completed = subprocess.run(args, capture_output=True, text=True, shell=False, check=False)
    try:
        raw_headers = header_path.read_text(encoding="iso-8859-1")
    except FileNotFoundError:
        raw_headers = ""
    except OSError as exc:
        raise ProbeError(f"无法读取 curl 响应头 {header_path}: {exc}") from exc
    status, effective_url = parse_write_out(completed.stdout)
    final_block = select_final_header_block(parse_http_header_blocks(raw_headers), status)
    headers = final_block[1] if final_block is not None else {}
    if status is None and final_block is not None:
        status = final_block[0]
    return CurlResult(completed.returncode, HttpMetadata(status, effective_url, headers), completed.stderr.strip())


def print_http_metadata(label: str, result: CurlResult, request_url: str) -> None:
    metadata = result.metadata
    print(f"\n=== {label} ===")
    print(f"Request URL: {request_url}")
    print(f"HTTP status: {metadata.status if metadata.status is not None else 'UNAVAILABLE'}")
    print(f"effective URL: {metadata.effective_url or 'UNAVAILABLE'}")
    for header, display_name in (
        ("content-type", "Content-Type"),
        ("content-length", "Content-Length"),
        ("content-disposition", "Content-Disposition"),
        ("accept-ranges", "Accept-Ranges"),
        ("etag", "ETag"),
        ("last-modified", "Last-Modified"),
        ("retry-after", "Retry-After"),
        ("content-range", "Content-Range"),
    ):
        print(f"{display_name}: {metadata.headers.get(header, 'UNAVAILABLE')}")
    if metadata.status == 429:
        print("HTTP 429")
        print(f"Retry-After: {metadata.headers.get('retry-after', 'UNAVAILABLE')}")
    if result.returncode != 0:
        print(f"curl exit: {result.returncode}")
        if result.stderr:
            print(f"curl stderr: {result.stderr}")


def print_zip_inspection(report: ZipInspection) -> None:
    print("\nZIP entries:")
    for entry in report.entries:
        print(
            f"  filename={entry.filename!r} uncompressed={entry.uncompressed_size} "
            f"compressed={entry.compressed_size} CRC={entry.crc:08X} is_dir={entry.is_dir}"
        )
    print(f"expected set match: {'YES' if report.expected_set_match else 'NO'}")
    print(f"entry filename form: {report.entry_name_form}")
    print(f"missing files: {', '.join(report.missing_files) if report.missing_files else 'NONE'}")
    print(f"unexpected files: {', '.join(report.unexpected_files) if report.unexpected_files else 'NONE'}")
    print(f"duplicate basename: {', '.join(report.duplicate_basenames) if report.duplicate_basenames else 'NONE'}")
    print(f"duplicate ZIP entry: {', '.join(report.duplicate_entries) if report.duplicate_entries else 'NONE'}")
    print(f"unsafe paths: {', '.join(report.unsafe_paths) if report.unsafe_paths else 'NONE'}")
    print(f"CRC: {'PASS' if report.crc_passed else 'FAIL'}")
    if report.bad_crc_entry:
        print(f"bad CRC entry: {report.bad_crc_entry}")
    if report.error:
        print(f"ZIP error: {report.error}")


def yes_no(value: bool | None) -> str:
    if value is None:
        return "NOT TESTED"
    return "YES" if value else "NO"


def require_success(result: CurlResult, phase: str) -> None:
    if result.metadata.status == 429:
        raise ProbeError(f"{phase} 收到 HTTP 429；未重试，避免高频请求。")
    if result.returncode != 0 or result.metadata.status not in {200, 206}:
        raise ProbeError(
            f"{phase} 失败: HTTP={result.metadata.status}, curl={result.returncode}, "
            f"stderr={result.stderr or 'none'}"
        )


def clean_artifacts(output_dir: Path) -> None:
    for name in ARTIFACT_NAMES:
        path = output_dir / name
        try:
            path.unlink()
        except FileNotFoundError:
            pass
    try:
        output_dir.rmdir()
    except (FileNotFoundError, OSError):
        pass


def ensure_fresh_output_dir(output_dir: Path) -> None:
    output_dir.mkdir(parents=True, exist_ok=True)
    stale = [name for name in ARTIFACT_NAMES if (output_dir / name).exists()]
    if stale:
        raise ProbeError(
            "probe_output 中存在上次的 probe 文件；请先使用 --clean，避免覆盖证据: "
            + ", ".join(stale)
        )


def reconstruct(part1: Path, part2: Path, destination: Path) -> None:
    with destination.open("wb") as output:
        for source in (part1, part2):
            with source.open("rb") as handle:
                shutil.copyfileobj(handle, output, length=1024 * 1024)


def print_summary(
    requested: list[str],
    full: CurlResult,
    response_type: str,
    archive: ZipInspection | None,
    first_sha: str,
    second_sha: str,
    metadata_stable: bool,
    range_result: CurlResult,
    range_start_correct: bool,
    range_validator_consistent: bool,
    reconstructed_valid: bool,
    reconstructed_crc: bool,
    reconstructed_sha_matches: bool,
    assessment: str,
) -> None:
    headers = full.metadata.headers
    print("\n=== LASP BATCH PROBE SUMMARY ===")
    print(f"\nrequested files: {len(requested)}")
    print("\nresponse:")
    print(f"  status: {full.metadata.status}")
    print(f"  content-type: {headers.get('content-type', 'UNAVAILABLE')}")
    print(f"  content-length: {headers.get('content-length', 'UNAVAILABLE')}")
    print(f"  content-disposition: {headers.get('content-disposition', 'UNAVAILABLE')}")
    print(f"  accept-ranges: {headers.get('accept-ranges', 'UNAVAILABLE')}")
    print(f"  etag: {headers.get('etag', 'UNAVAILABLE')}")
    print(f"  last-modified: {headers.get('last-modified', 'UNAVAILABLE')}")
    print("\narchive:")
    print(f"  type: {response_type}")
    print(f"  entries: {len(archive.entries) if archive else 0}")
    print(f"  entry filename form: {archive.entry_name_form if archive else 'NOT APPLICABLE'}")
    print(f"  expected set match: {yes_no(archive.expected_set_match if archive else False)}")
    print(f"  CRC: {'PASS' if archive and archive.crc_passed else 'FAIL'}")
    print(f"  unsafe paths: {', '.join(archive.unsafe_paths) if archive and archive.unsafe_paths else 'NONE'}")
    print("\nrepeatability:")
    print(f"  request1 sha256: {first_sha}")
    print(f"  request2 sha256: {second_sha}")
    print(f"  metadata stable: {yes_no(metadata_stable)}")
    print(f"  identical bytes: {yes_no(first_sha == second_sha)}")
    print("\nrange:")
    print(f"  supported: {yes_no(range_result.metadata.status == 206 and range_start_correct)}")
    print(f"  status: {range_result.metadata.status}")
    print(f"  content-range start correct: {yes_no(range_start_correct)}")
    print(f"  validator consistent: {yes_no(range_validator_consistent)}")
    print("\nresume reconstruction:")
    print(f"  valid ZIP: {yes_no(reconstructed_valid)}")
    print(f"  CRC: {'PASS' if reconstructed_crc else 'FAIL'}")
    print(f"  sha256 equals full ZIP: {yes_no(reconstructed_sha_matches)}")
    print(f"\nFINAL ASSESSMENT:\n\n{assessment}")


def run_probe(file_names: list[str], output_dir: Path, request_interval: float, partial_bytes: int) -> str:
    request_url = build_batch_url(file_names)
    ensure_fresh_output_dir(output_dir)
    pacer = RequestPacer(request_interval)

    pacer.wait_for_slot()
    head = run_curl(
        request_url,
        output_dir / "head_response.bin",
        output_dir / "head_response.headers",
        head_only=True,
    )
    print_http_metadata("PHASE 1: HEADER RESPONSE", head, request_url)
    if head.metadata.status == 429:
        raise ProbeError("header probe 收到 HTTP 429；未继续请求。")
    if head.metadata.status not in {200, 204, 405, 501}:
        require_success(head, "header probe")
    if head.metadata.status in {405, 501}:
        print("HEAD is not supported; continuing with the full GET response headers as authoritative evidence.")

    pacer.wait_for_slot()
    full_path = output_dir / "batch_response.bin"
    full = run_curl(request_url, full_path, output_dir / "full_request1.headers")
    print_http_metadata("PHASE 2: FULL REQUEST 1", full, request_url)
    require_success(full, "full request 1")
    response_type = detect_response_type(full_path, full.metadata.headers)
    print(f"Detected response type: {response_type}")
    archive = inspect_zip(full_path, file_names) if response_type == "ZIP" else None
    if archive is not None:
        print_zip_inspection(archive)
    first_sha = sha256_file(full_path)
    full_size = full_path.stat().st_size

    pacer.wait_for_slot()
    repeat_path = output_dir / "repeat_response.bin"
    repeat = run_curl(request_url, repeat_path, output_dir / "full_request2.headers")
    print_http_metadata("PHASE 3: FULL REQUEST 2", repeat, request_url)
    require_success(repeat, "full request 2")
    second_sha = sha256_file(repeat_path)
    repeat_size = repeat_path.stat().st_size
    compared_headers = ("content-length", "etag", "last-modified")
    metadata_stable = full_size == repeat_size and all(
        full.metadata.headers.get(name) == repeat.metadata.headers.get(name) for name in compared_headers
    )
    print(f"request 1 SHA256: {first_sha}")
    print(f"request 2 SHA256: {second_sha}")
    print(f"identical bytes: {yes_no(first_sha == second_sha)}")

    if full_size < 2:
        raise ProbeError("完整响应小于 2 bytes，无法进行有效 Range 实验。")
    requested_prefix = min(partial_bytes, max(1, full_size // 2))
    pacer.wait_for_slot()
    part1_path = output_dir / "batch.part1"
    part1 = run_curl(
        request_url,
        part1_path,
        output_dir / "range_part1.headers",
        byte_range=f"0-{requested_prefix - 1}",
    )
    print_http_metadata("PHASE 4: PREFIX RANGE", part1, request_url)
    require_success(part1, "prefix Range request")
    part1_size = part1_path.stat().st_size
    part1_range = parse_content_range(part1.metadata.headers.get("content-range"))
    prefix_correct = bool(
        part1.metadata.status == 206
        and part1_range is not None
        and part1_range[0] == 0
        and part1_range[1] == part1_size - 1
        and part1_range[2] == full_size
    )
    print(f"partial size: {part1_size}")

    validator = response_validator(full.metadata.headers)
    part2 = CurlResult(0, HttpMetadata(None, None, {}), "not requested")
    range_start_correct = False
    range_validator_consistent = False
    reconstructed_valid = False
    reconstructed_crc = False
    reconstructed_sha_matches = False
    if prefix_correct and 0 < part1_size < full_size:
        pacer.wait_for_slot()
        part2_path = output_dir / "batch.part2"
        part2 = run_curl(
            request_url,
            part2_path,
            output_dir / "range_part2.headers",
            byte_range=f"{part1_size}-",
            if_range=validator[1] if validator is not None else None,
        )
        print_http_metadata("PHASE 5: RESUME RANGE", part2, request_url)
        require_success(part2, "resume Range request")
        part2_range = parse_content_range(part2.metadata.headers.get("content-range"))
        range_start_correct = bool(
            part2.metadata.status == 206
            and part2_range is not None
            and part2_range[0] == part1_size
            and part2_range[1] == full_size - 1
            and part2_range[2] == full_size
            and part2_path.stat().st_size == full_size - part1_size
        )
        range_validator_consistent = bool(
            validator is not None
            and response_validator(part1.metadata.headers) == validator
            and response_validator(part2.metadata.headers) == validator
        )
        if range_start_correct:
            reconstructed_path = output_dir / "reconstructed.zip"
            reconstruct(part1_path, part2_path, reconstructed_path)
            reconstructed_valid = zipfile.is_zipfile(reconstructed_path)
            if reconstructed_valid:
                reconstructed_report = inspect_zip(reconstructed_path, file_names)
                reconstructed_crc = reconstructed_report.crc_passed
            reconstructed_sha_matches = sha256_file(reconstructed_path) == first_sha
        else:
            print("Resume response was not a valid 206 segment; reconstruction was not attempted.")
    else:
        print("Range prefix was not a valid 206 segment; resume reconstruction was not attempted.")

    archive_suitable = response_type == "ZIP" and archive is not None and archive.suitable
    repeatable = first_sha == second_sha and metadata_stable
    validator_available = validator is not None
    safe_resume = (
        archive_suitable
        and repeatable
        and validator_available
        and range_validator_consistent
        and prefix_correct
        and range_start_correct
        and reconstructed_valid
        and reconstructed_crc
        and reconstructed_sha_matches
    )
    if safe_resume:
        assessment = "SAFE_FOR_BATCH_RESUME"
    elif archive_suitable:
        assessment = "BATCH_DOWNLOAD_OK_BUT_RESUME_UNSAFE"
    else:
        assessment = "BATCH_ENDPOINT_NOT_SUITABLE"
    summary_range_result = part2 if part2.metadata.status is not None else part1
    summary_range_start_correct = range_start_correct if part2.metadata.status is not None else prefix_correct
    print_summary(
        file_names,
        full,
        response_type,
        archive,
        first_sha,
        second_sha,
        metadata_stable,
        summary_range_result,
        summary_range_start_correct,
        range_validator_consistent,
        reconstructed_valid,
        reconstructed_crc,
        reconstructed_sha_matches,
        assessment,
    )
    if not validator_available:
        print("NOTE: No strong ETag or Last-Modified was available; safe If-Range binding was impossible.")
    if assessment == "BATCH_DOWNLOAD_OK_BUT_RESUME_UNSAFE":
        print("RECOMMENDATION: use smaller batches and redownload the entire failed batch; do not force unsafe resume.")
    return assessment


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="受控检查 LASP MMS SDC 多文件 ZIP 与 byte-range resume 行为。"
    )
    parser.add_argument("files", nargs="*", help="至少两个已确认存在的 MMS CDF 裸文件名。")
    parser.add_argument("--clean", action="store_true", help="先删除本工具生成的已知 probe_output 文件。")
    parser.add_argument(
        "--partial-bytes",
        type=int,
        default=DEFAULT_PARTIAL_BYTES,
        help=f"前缀 Range 的目标字节数（默认 {DEFAULT_PARTIAL_BYTES}）。",
    )
    parser.add_argument(
        "--request-interval",
        type=float,
        default=DEFAULT_REQUEST_INTERVAL_SECONDS,
        help=(
            f"LASP 请求启动最小间隔秒数（默认且最小 {DEFAULT_REQUEST_INTERVAL_SECONDS:g}）。"
        ),
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    output_dir = Path(__file__).resolve().parents[1] / "probe_output"
    if args.clean:
        clean_artifacts(output_dir)
        print(f"Cleaned known probe artifacts below: {output_dir}")
        if not args.files:
            return 0
    if len(args.files) < 2:
        print("ERROR: 至少需要两个文件名；只清理输出可单独使用 --clean。", file=sys.stderr)
        return 2
    if args.partial_bytes < 1:
        print("ERROR: --partial-bytes 必须 >= 1。", file=sys.stderr)
        return 2
    if not math.isfinite(args.request_interval) or args.request_interval < DEFAULT_REQUEST_INTERVAL_SECONDS:
        print(
            f"ERROR: --request-interval 不能小于 {DEFAULT_REQUEST_INTERVAL_SECONDS:g} 秒。",
            file=sys.stderr,
        )
        return 2
    try:
        assessment = run_probe(args.files, output_dir, args.request_interval, args.partial_bytes)
    except (OSError, ValueError, ProbeError) as exc:
        print(f"\nFINAL ASSESSMENT:\n\nPROBE_INCONCLUSIVE\n\nERROR: {exc}", file=sys.stderr)
        return 1
    return 0 if assessment else 1


if __name__ == "__main__":
    raise SystemExit(main())
