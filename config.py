"""Configuration for cdaweb_direct_download.py.

这个文件只写配置，不写下载逻辑。通常只需要改下面两个变量：
- DOWNLOAD_OPTIONS：怎么下载。
- DOWNLOAD_REQUEST：下载什么。
"""

from __future__ import annotations


DOWNLOAD_OPTIONS = {
    # 本地下载根目录；程序会在下面保留 mission/spacecraft/instrument/... 层级。
    # Windows 示例: r"G:\database\data"
    "download_dir": "/Volumes/KIOXIA/database/data",

    # 先尝试 CDAWeb。若 CDAWeb 解析失败，或下载阶段连续失败且有备用 URL，
    # 再切到 official。当前 official 备用源支持 MMS LASP SDC 公开目录。
    "source_priority": ["cdaweb", "official"],

    # 最高会被限制为 5，避免对公开数据服务器造成过高压力。
    "max_concurrent": 5,
    "max_retries": 5,
    "timeout_seconds": 60,

    # True 时：解析远程目录并打印摘要后，再询问是否开始下载。
    "confirm_before_download": True,

    # 使用 .part 文件断点续传；服务器不支持 Range 时会从头重下。
    "resume": True,

    # 本地已有低版本时，先下载高版本，成功后再清理低版本。
    "overwrite_lower_version": True,

    "progress": True,
    "cache_remote_listing": True,

    # CDAWeb 下载失败达到阈值后，本次运行的后续任务不再优先尝试 CDAWeb。
    "source_failover_threshold": 1,
}


# ============================================================
# 下载目标
# ============================================================
# 只保留一个入口，按需修改下面 5 个字段。
#
# mission:
#   例如 "cluster" 或 "mms"。
#
# spacecraft:
#   大多数情况下写一个字符串，例如 "c1" 或 "mms1"。
#   如确实要一次下载多个卫星，可以写列表，例如 ["c1", "c2"]。
#
# instrument:
#   写一次，不要在 data_tree 里重复写。
#
# time_range:
#   闭区间，格式为 ("YYYY-MM-DD", "YYYY-MM-DD")。
#   完整年份会按年份目录展开；非完整年份会按月份目录展开，并按文件名日期过滤。
#   如果结束时间超过远程实际数据范围，程序会下载能找到的部分，超出部分只记录 warning。
#
# data_tree:
#   只写 instrument 后面的产品目录层级。
#   层级可长可短，叶子节点必须是 {}。
#   不要把年份、月份写进 data_tree，时间统一写在 time_range。
DOWNLOAD_REQUEST = {
    "mission": "cluster",
    "spacecraft": "c1",
    "instrument": "efw",
    "time_range": ("2001-01-01", "2001-12-31"),
    "data_tree": {
        "efield_3dvect_spinreso_l3_inertialframe": {},
    },
}


# Cluster 示例：C1-C4，EFW 两个产品，2000-2009。
#
# DOWNLOAD_REQUEST = {
#     "mission": "cluster",
#     "spacecraft": ["c1", "c2", "c3", "c4"],
#     "instrument": "efw",
#     "time_range": ("2000-01-01", "2009-12-31"),
#     "data_tree": {
#         "driftvelo_3dvect_spinreso_l3_inertialframe": {},
#         "efield_3dvect_spinreso_l3_inertialframe": {},
#     },
# }


# MMS 示例：MMS1，FPI brst l2，两个产品，2016 年 1-2 月。
#
# DOWNLOAD_REQUEST = {
#     "mission": "mms",
#     "spacecraft": "mms1",
#     "instrument": "fpi",
#     "time_range": ("2016-01-01", "2016-02-29"),
#     "data_tree": {
#         "brst": {
#             "l2": {
#                 "dis-moms": {},
#                 "des-moms": {},
#             }
#         }
#     },
# }
