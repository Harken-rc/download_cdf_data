#!/usr/bin/env python3
"""
用 pyspedas 下载 MMS FPI 的 CDF 文件（只下文件，不加载到内存）。

为什么用 pyspedas 而不是手写 urllib：
  - 它内建了重试、断点续传、本地已存在文件自动跳过；
  - 默认从 LASP SDC（lasp.colorado.edu）下载——这跟你当初 443 的
    cdaweb.gsfc.nasa.gov 是不同主机，往往本身就绕开了那个 443；
  - 不需要任何"伪装/反封禁"手段——这是公开科学数据库。

注意：本脚本只用 SDC 路径。pyspedas 的 --spdf（gsfc）实现无法"只下文件"、
也不返回文件路径，没法支撑下面的逐文件失败日志，故不提供；联通性问题请用 --proxy。

用法：
    python mms_pyspedas_download.py                       # 按 CONFIG 下载
    python mms_pyspedas_download.py --dry-run             # 先看共多少文件、多大体积
    python mms_pyspedas_download.py --chunk-months 6      # 减少网络往返，适合十年跨度
    python mms_pyspedas_download.py --verify              # 下载后逐块核对 expected 清单
    python mms_pyspedas_download.py --estimate            # 正式下载前估算体积和磁盘空间
    python mms_pyspedas_download.py --dry-run --list-files# 顺便列出每个文件名
    python mms_pyspedas_download.py --proxy http://127.0.0.1:7890   # 走本地代理
    python mms_pyspedas_download.py --probe 1,2 --datatype des-moms,dis-moms
    python mms_pyspedas_download.py --all-versions        # 连旧版本一起下（默认只下最新版）
    python mms_pyspedas_download.py --log-file run.log    # 指定日志文件

控制台输出：每下完一个文件实时打印一行「完成时间 + 文件名 + 大小」，
    形如：  21:56:20  下载完成  mms1_fpi_..._v3.4.0.cdf  (3.2 MB)
    长时间不出新行即说明可能卡住。其余 pyspedas 刷屏已静音；--verbose 可恢复完整日志。

日志文件（--log-file，默认在当前目录自动命名）：
    - 默认快速模式：记录每个时间块 pyspedas 返回的文件数；
    - --verify 严格核对模式：失败的时间块会写出缺失的每一个具体文件名。
"""

from __future__ import annotations

import argparse
import logging
import os
import re
import shutil
import socket
import sys
import time
import urllib.error
from datetime import datetime
from pathlib import Path

from dateutil.relativedelta import relativedelta  # pyspedas 已依赖 python-dateutil

# =========================
# CONFIG: 按需修改
# =========================

PROBE      = "2"            # 卫星编号 1/2/3/4，可逗号分隔多个
DATA_RATE  = "brst"        # 'brst'（突发）或 'fast'
LEVEL      = "l2"
DATATYPE   = "des-moms"    # des-moms / dis-moms / des-dist / dis-dist ...，可逗号分隔

TIME_START = "2019-01-01"
TIME_END   = "2020-01-01"  # 不含

# 文件最终落地目录。设为 MMS_DATA_DIR，pyspedas 会在其下按
#   mms2/fpi/brst/l2/des-moms/2019/... 自动建目录
OUTPUT_DIR = "G:/database"

# 大时间跨度不要按 1 个月切得太碎；Windows 上每块都会有网络初始化成本。
CHUNK_MONTHS = 3

# 每个分批之间的礼貌延时（秒），以及失败重试
CHUNK_PAUSE_SEC = 0.5
CHUNK_RETRIES   = 4
SOCKET_TIMEOUT_SEC = 180

# 只对“网络类”异常重试；像 datatype 拼错这种程序错误应立即暴露、不要傻等重试。
# 注意：pyspedas 有时会内部吞掉网络错误并返回空列表而不抛异常，
#       那种情况靠下面“期望清单 - 已下载”的差集来识别具体失败文件。
try:
    import requests
    _REQUESTS_ERRORS: tuple = (requests.exceptions.RequestException,)
except Exception:  # requests 理论上随 pyspedas 装了，兜底而已
    _REQUESTS_ERRORS = ()

NETWORK_ERRORS = (
    urllib.error.URLError,
    ConnectionError,
    TimeoutError,
    socket.timeout,
) + _REQUESTS_ERRORS

# 专用文件日志器：只写我们自己的“月级成功 / 文件级失败”记录，
# 不接 pyspedas 的逐文件 INFO（否则成功月份也会被写满具体文件）。
log = logging.getLogger("mms_download")

_VER_RE = re.compile(r"^(?P<base>.+)_v(\d+)\.(\d+)\.(\d+)\.cdf$", re.IGNORECASE)


# =========================
# 小工具
# =========================

def parse_list(value: str) -> list[str]:
    """把 'a, b ,c' 解析成 ['a','b','c']。"""
    return [v.strip() for v in str(value).split(",") if v.strip()]


def human_bytes(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB", "PB"):
        if abs(n) < 1024.0:
            return f"{n:.1f} {unit}"
        n /= 1024.0
    return f"{n:.1f} EB"


def basename(path_or_url: str) -> str:
    return path_or_url.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]


def time_ranges(start: str, end: str, chunk_months: int) -> list[tuple[str, str]]:
    """把 [start, end) 切成 N 个月一块，减少长跨度下载的网络往返。"""
    if chunk_months < 1:
        raise ValueError("--chunk-months 必须 >= 1")
    fmt = "%Y-%m-%d"
    s = datetime.strptime(start, fmt)
    e = datetime.strptime(end, fmt)
    if e <= s:
        raise ValueError(f"--time-end ({end}) 必须晚于 --time-start ({start})")
    out: list[tuple[str, str]] = []
    cur = s
    while cur < e:
        nxt = min(cur + relativedelta(months=chunk_months), e)
        out.append((cur.strftime(fmt), nxt.strftime(fmt)))
        cur = nxt
    return out


def dataset_ids(probes: list[str], data_rate: str, level: str,
                datatypes: list[str]) -> list[str]:
    """由 probe/速率/级别/产品 组合出 CDAWeb 数据集 ID，用于 cdasws 体积估算。

    形如 MMS2_FPI_BRST_L2_DES-MOMS
    """
    return [
        f"MMS{p}_FPI_{data_rate.upper()}_{level.upper()}_{dt.upper()}"
        for p in probes for dt in datatypes
    ]


def _file_descriptions(result) -> list[dict]:
    """兼容 cdasws 不同返回形态：直接是列表，或包在 {'FileDescription': [...]} 里。"""
    if result is None:
        return []
    if isinstance(result, list):
        return result
    if isinstance(result, dict):
        fd = result.get("FileDescription")
        if isinstance(fd, list):
            return fd
    return []


def _reduce_latest(descs: list[dict]) -> list[dict]:
    """每个时段只保留版本号最高的 CDF（cdasws 会列出所有历史版本）。"""
    best: dict[str, tuple] = {}     # base -> (ver, desc)
    passthrough: list[dict] = []
    for d in descs:
        name = basename(d.get("Name", ""))
        m = _VER_RE.match(name)
        if not m:
            passthrough.append(d)
            continue
        base = m.group("base")
        ver = tuple(int(g) for g in m.groups()[1:])
        if base not in best or ver > best[base][0]:
            best[base] = (ver, d)
    return passthrough + [v[1] for v in best.values()]


def estimate(ds_ids: list[str], start: str, end: str,
             latest: bool, list_files: bool) -> tuple[int, int] | None:
    """用官方 cdasws 查 orig_data，返回 (文件数, 总字节)；失败返回 None。

    失败一般是国内连 cdaweb.gsfc.nasa.gov 的 443 不通——此时跳过体积/空间
    检查即可，不影响走 SDC/SPDF 的实际下载。
    """
    try:
        from cdasws import CdasWs
    except Exception as exc:
        print(f"  (未安装 cdasws，跳过体积估算: {exc})", file=sys.stderr)
        return None

    cdas = CdasWs()
    descs: list[dict] = []
    for ds in ds_ids:
        try:
            _status, result = cdas.get_original_files(ds, start, end)
        except Exception as exc:
            print(f"  估算 {ds} 失败（可能是 443/网络）: {exc}", file=sys.stderr)
            return None
        descs.extend(_file_descriptions(result))

    if latest:
        descs = _reduce_latest(descs)
    if list_files:
        for d in descs:
            print("   ", d.get("Name", "?"))
    return len(descs), sum(int(d.get("Length") or 0) for d in descs)


def free_bytes(path: str) -> int | None:
    """目标盘剩余空间。目录还没建时，向上找到第一个存在的祖先（如 G:\\）来查。"""
    p = Path(path)
    while not p.exists():
        if p.parent == p:        # 到了盘符根 / 文件系统锚点
            break
        p = p.parent
    try:
        return shutil.disk_usage(str(p)).free
    except Exception:
        return None


def enable_download_only() -> bool:
    """打开 MMS 的 download_only（只下文件、不解析进内存，fpi() 改为返回文件路径）。

    坑：pyspedas 1.7 里 pyspedas.mms 与 pyspedas.projects.mms 各有一份独立的
    CONFIG 字典，真正干活的加载器读的是 projects 那份。两份都设，保证生效。
    返回是否至少设到了一份。
    """
    import importlib
    done = False
    for modname in ("pyspedas.projects.mms.mms_config", "pyspedas.mms.mms_config"):
        try:
            importlib.import_module(modname).CONFIG["download_only"] = True
            done = True
        except Exception:
            pass
    return done


def setup_logging(log_path: Path) -> None:
    """专用文件日志器：只写“月级成功 / 文件级失败”，不接 pyspedas 的逐文件 INFO。"""
    log.setLevel(logging.INFO)
    log.propagate = False        # 不要把记录再灌给 root（避免重复打到控制台）
    fh = logging.FileHandler(log_path, mode="a", encoding="utf-8")
    fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    log.addHandler(fh)


class DownloadProgress(logging.Handler):
    """实时显示下载进度：每个文件下完就打印「完成时间 + 文件名 + 大小」。

    原理：pyspedas 在下载每个文件前会同步记录一条 'Downloading <名> to <目录>'。
    日志是同步调用，所以在 fpi() 执行期间本 handler 就能实时输出——无需开线程。
    由于它只在“开始下一个文件”时才知道“上一个已下完”，所以采用延迟一拍的方式：
    看到下一个开始时，打印上一个的完成信息；最后一个在 fpi() 返回后由 flush() 补打。
    """

    def __init__(self) -> None:
        super().__init__(level=logging.INFO)
        self._pending: tuple[str, str] | None = None   # (文件名, 本地完整路径)

    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = record.getMessage()
        except Exception:
            return
        if not msg.startswith("Downloading "):
            return
        name, _, outdir = msg[len("Downloading "):].partition(" to ")
        name = name.strip()
        self.flush()                                   # 上一个已下完，先打印它
        self._pending = (name, os.path.join(outdir.strip(), name))

    def flush(self) -> None:
        if not self._pending:
            return
        name, path = self._pending
        self._pending = None
        if os.path.exists(path):                        # 失败/中断的文件不打印，交由完整性核对记录
            ts = datetime.now().strftime("%H:%M:%S")
            print(f"  {ts}  下载完成  {name}  ({human_bytes(os.path.getsize(path))})",
                  flush=True)


def setup_console_progress() -> DownloadProgress:
    """把 pyspedas 的逐文件 INFO 重定向成我们的进度行，其余刷屏静音。

    必须在 import pyspedas 之后调用（pyspedas 导入会重置 logging）：
      - root logger 保持 INFO，保证 'Downloading' 记录会产生；
      - 把 pyspedas 默认的 stderr handler 提到 WARNING，挡掉其它刷屏；
      - 加上本进度 handler，只认 'Downloading' 那一类。
    """
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    for h in root.handlers:
        h.setLevel(logging.WARNING)
    handler = DownloadProgress()
    root.addHandler(handler)
    return handler


# =========================
# CLI
# =========================

def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="用 pyspedas 下载 MMS FPI CDF 文件")
    p.add_argument("--probe", default=PROBE, help="卫星编号，逗号分隔多个，如 1,2")
    p.add_argument("--data-rate", default=DATA_RATE)
    p.add_argument("--level", default=LEVEL)
    p.add_argument("--datatype", default=DATATYPE, help="产品，逗号分隔多个")
    p.add_argument("--time-start", default=TIME_START)
    p.add_argument("--time-end", default=TIME_END)
    p.add_argument("--output-dir", default=OUTPUT_DIR)
    p.add_argument("--proxy", default=None,
                   help="HTTP(S) 代理，例如 http://127.0.0.1:7890（国内访问慢/不通时用）")
    p.add_argument("--all-versions", action="store_true",
                   help="连旧版本 CDF 一起下；默认只下每个时段的最新版（省一大笔空间）")
    p.add_argument("--dry-run", action="store_true",
                   help="只统计文件数与总体积，不下载")
    p.add_argument("--list-files", action="store_true",
                   help="配合 --dry-run：逐个列出文件名")
    p.add_argument("--force", action="store_true",
                   help="即使估算体积超过磁盘剩余空间也照常开下")
    p.add_argument("--estimate", action="store_true",
                   help="正式下载前用 cdasws 估算文件数/体积并检查磁盘空间；默认跳过以减少等待")
    p.add_argument("--verify", action="store_true",
                   help="每个时间块下载前先查 expected 清单，下载后核对缺失文件；更严格但更慢")
    p.add_argument("--chunk-months", type=int, default=CHUNK_MONTHS,
                   help=f"每个下载分块包含几个月。默认 {CHUNK_MONTHS}，十年跨度可设 6 或 12")
    p.add_argument("--chunk-pause-sec", type=float, default=CHUNK_PAUSE_SEC,
                   help=f"分块之间暂停秒数。默认 {CHUNK_PAUSE_SEC}")
    p.add_argument("--socket-timeout", type=int, default=SOCKET_TIMEOUT_SEC,
                   help=f"全局 socket 超时秒数。默认 {SOCKET_TIMEOUT_SEC}")
    p.add_argument("--log-file", default=None,
                   help="日志文件路径。默认在当前目录自动命名 mms_download_<时间>.log")
    p.add_argument("--verbose", action="store_true",
                   help="不压制 pyspedas 控制台日志（排查问题时用）")
    return p.parse_args()


def month_available(fpi, common: dict, t0: str, t1: str) -> set[str] | None:
    """该月在所选数据源上“应有”的文件名集合（与下载同源、同版本策略）。

    用 pyspedas 自带的 available=True 查询，失败返回 None。
    """
    try:
        listing = fpi(trange=[t0, t1], available=True, **common)
    except NETWORK_ERRORS:
        return None
    except Exception:
        return None
    return {basename(x) for x in (listing or [])}


def main() -> int:
    args = parse_args()

    probes = parse_list(args.probe)
    datatypes = parse_list(args.datatype)
    if not probes or not datatypes:
        print("ERROR: --probe / --datatype 不能为空", file=sys.stderr)
        return 2

    try:
        chunks = time_ranges(args.time_start, args.time_end, args.chunk_months)
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    latest = not args.all_versions
    ds_ids = dataset_ids(probes, args.data_rate, args.level, datatypes)

    # 落地目录：必须在 import pyspedas 之前设置环境变量才生效
    os.environ["MMS_DATA_DIR"] = args.output_dir
    if args.proxy:
        os.environ["HTTP_PROXY"] = args.proxy
        os.environ["HTTPS_PROXY"] = args.proxy
    socket.setdefaulttimeout(args.socket_timeout)

    print(f"目标: MMS{probes} FPI {args.data_rate} {args.level} {datatypes}")
    print(f"时间: {args.time_start} → {args.time_end}"
          f"（每 {args.chunk_months} 个月一块，共 {len(chunks)} 块）")
    print(f"目录: {args.output_dir}")
    print(f"版本: {'全部版本' if args.all_versions else '仅最新版'}")
    print(f"模式: {'严格核对' if args.verify else '快速下载'}"
          f"{' + 体积预估' if args.estimate else ''}")
    print(f"数据源: LASP SDC（lasp.colorado.edu）"
          f"{'  代理='+args.proxy if args.proxy else ''}\n")

    # ---- dry-run：只估算 ----
    if args.dry_run:
        est = estimate(ds_ids, args.time_start, args.time_end, latest, args.list_files)
        if est is None:
            print("无法估算（cdasws 不可用或网络不通）。")
            return 1
        n_files, n_bytes = est
        print(f"\n将下载约 {n_files} 个文件，合计约 {human_bytes(n_bytes)}。")
        return 0

    # ---- 可选：体积 + 磁盘空间预检。长跨度下载时这一步可能很慢，所以默认关闭。----
    if args.estimate:
        est = estimate(ds_ids, args.time_start, args.time_end, latest, list_files=False)
        if est is not None:
            n_files, n_bytes = est
            print(f"预计 {n_files} 个文件 / 约 {human_bytes(n_bytes)}。")
            free = free_bytes(args.output_dir)
            if free is not None:
                print(f"目标盘剩余空间约 {human_bytes(free)}。")
                if n_bytes > free and not args.force:
                    print("ERROR: 估算体积超过磁盘剩余空间，已中止。"
                          "（确认要下就加 --force，或缩小时间范围）", file=sys.stderr)
                    return 1
        else:
            print("（体积/空间预检失败，继续直接下载）")
    else:
        print("（已跳过体积/空间预检；需要时加 --estimate）")

    # ---- 配置日志 ----
    if args.log_file:
        log_path = Path(args.log_file)
    else:
        log_path = Path.cwd() / f"mms_download_{datetime.now():%Y%m%d_%H%M%S}.log"
    setup_logging(log_path)
    print(f"日志: {log_path}\n")
    log.info(f"START MMS{probes} FPI {args.data_rate} {args.level} {datatypes} "
             f"{args.time_start}~{args.time_end} latest={latest} source=SDC "
             f"verify={args.verify} chunk_months={args.chunk_months}")

    # 延后到设置好环境变量后再导入
    from pyspedas.mms import fpi

    # 进度显示：把 pyspedas 的逐文件日志改成“完成时间+文件名+大小”，其余静音。
    # 必须在 import 之后（pyspedas 导入会重置 logging）。--verbose 则保留完整日志。
    progress = setup_console_progress() if not args.verbose else None

    # 开启“只下文件”模式，否则 fpi() 会把数据解析进内存并返回变量名而非文件路径。
    if not enable_download_only():
        print("ERROR: 无法定位 pyspedas MMS 配置以开启 download_only", file=sys.stderr)
        return 1

    common = dict(
        probe=probes,
        data_rate=args.data_rate,
        level=args.level,
        datatype=datatypes,
        time_clip=False,
    )
    if latest:
        # download_only 模式下 pyspedas 不再做版本过滤，但 SDC 接口本身默认只
        # 返回每个时段最新版，所以下到的就是最新版；此参数保留表意、无副作用。
        common["latest_version"] = True

    total = 0
    months_ok = months_failed = months_unverified = months_empty = 0
    try:
        for idx, (t0, t1) in enumerate(chunks):
            # 1) 可选严格核对。关闭时少一次 available=True 网络请求，长跨度会明显更快。
            expected = month_available(fpi, common, t0, t1) if args.verify else None

            # 2) 下载（仅对网络异常重试）
            files: list[str] = []
            last_exc = None
            for attempt in range(1, CHUNK_RETRIES + 1):
                try:
                    # download_only 已在全局 CONFIG 打开；no_update 保持默认 False，
                    # 这样会下载缺失文件、并按文件大小跳过本地已存在的（=断点续传）。
                    # 注意：pyspedas 内部会吞掉连接错误并返回部分结果，所以真正的
                    # 失败识别靠下面“应有清单 - 已下到”的差集，而不只靠这里的重试。
                    files = fpi(trange=[t0, t1], **common) or []
                    last_exc = None
                    if progress:
                        progress.flush()     # 补打本月最后一个文件的完成信息
                    break
                except NETWORK_ERRORS as exc:
                    last_exc = exc
                    wait = min(60, args.chunk_pause_sec * 2 ** attempt)
                    if attempt == CHUNK_RETRIES:
                        print(f"[{t0}~{t1}] 重试 {CHUNK_RETRIES} 次仍失败: {exc}",
                              file=sys.stderr)
                    else:
                        print(f"[{t0}~{t1}] 第 {attempt} 次网络失败，{wait:.0f}s 后重试: {exc}",
                              file=sys.stderr)
                        time.sleep(wait)

            obtained = {basename(p) for p in files}
            total += len(obtained)

            # 3) 核对并记日志
            if not args.verify:
                print(f"[{t0}~{t1}] 下载请求完成，pyspedas 返回 {len(obtained)} 个文件")
                log.info(f"OK chunk {t0}~{t1}: got {len(obtained)} files, verify=false")
                months_ok += 1
            elif expected is None:
                # 拿不到期望清单（网络/数据源问题）——无法逐一核对
                print(f"[{t0}~{t1}] 已获得 {len(obtained)} 个文件，但无法核对完整性（期望清单不可用）")
                log.warning(f"UNVERIFIED chunk {t0}~{t1}: got {len(obtained)} files, "
                            f"available-list unavailable"
                            + (f"; last error: {last_exc}" if last_exc else ""))
                months_unverified += 1
            elif not expected:
                # SDC 对该月没列出任何文件：可能是真空月（无 burst 触发），
                # 也可能是连接被 pyspedas 内部吞掉。单列计数、提醒留意上方输出。
                print(f"[{t0}~{t1}] 该月无文件（空月或源未返回，请留意上方 pyspedas 提示）")
                log.warning(f"EMPTY chunk {t0}~{t1}: source listed 0 files")
                months_empty += 1
            else:
                missing = sorted(expected - obtained)
                if not missing:
                    print(f"[{t0}~{t1}] 完成，{len(expected)} 个文件齐全")
                    log.info(f"OK chunk {t0}~{t1}: {len(expected)} files complete")
                    months_ok += 1
                else:
                    print(f"[{t0}~{t1}] 不完整：缺 {len(missing)}/{len(expected)} 个文件"
                          f"（具体见日志 {log_path.name}）")
                    log.error(f"FAIL chunk {t0}~{t1}: missing {len(missing)}/{len(expected)}"
                              + (f"; last error: {last_exc}" if last_exc else ""))
                    for name in missing:
                        log.error(f"  MISSING {name}")
                    months_failed += 1

            # 分批之间礼貌停顿（最后一个不停）
            if idx < len(chunks) - 1:
                time.sleep(args.chunk_pause_sec)
    except KeyboardInterrupt:
        print(f"\n已中断。已下载的文件保留，重跑本命令即可从断点续传。"
              f"（本次已处理 {total} 个文件，日志 {log_path}）")
        log.warning(f"INTERRUPTED after {total} files")
        return 130

    print(f"\n汇总: 完成块={months_ok}, 失败块={months_failed}, "
          f"未核对块={months_unverified}, 空块={months_empty}, 累计文件={total}")
    print(f"日志: {log_path}")
    log.info(f"END ok={months_ok} fail={months_failed} unverified={months_unverified} "
             f"empty={months_empty} files={total}")
    return 1 if (months_failed or months_unverified) else 0


if __name__ == "__main__":
    raise SystemExit(main())
