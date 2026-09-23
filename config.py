"""唯一需要用户修改的下载配置。

本次配置用于从 NMDB 官方 NEST 接口下载八个中子监测台站的小时计数率。
NMDB 没有可遍历目录，因此树叶只描述 tabchoice、dtype 和台站代码；程序会把
根级闭区间按自然年裁剪成独立请求和文件。官方 CGI 不支持安全断点续传，下载器
会对 NMDB 强制串行、限制请求间隔，并在原子落盘前验证查询结果头。
"""

from __future__ import annotations

DOWNLOAD_TREE = {
    "$download_dir": "/Volumes/KIOXIA/data",
    "$time_range": None,
    "$source_priority": ["spdf"],
    "omni": {"low_res_omni": {
        "omni2_2024.dat": {},
        "omni2_2025.dat": {},
        "omni2_2026.dat": {},
    }},
}