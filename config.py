"""Download configuration for cdaweb_direct_download.py.

这个文件只写配置，不写下载逻辑。

修改下载任务时，通常只需要改两处：
1. DOWNLOAD_OPTIONS：控制“怎么下载”。
2. dataNameDict：控制“下载什么”。
"""

from __future__ import annotations


# ============================================================
# 全局下载选项
# ============================================================
# 这里只控制“怎么下载”，不控制“下载什么”。
# 下载什么由下面的 dataNameDict 控制。
DOWNLOAD_OPTIONS = {
    # 本地下载根目录。
    # 所有文件都会下载到这个目录下面，并保留 mission/spacecraft/instrument/...
    # 这样的远程产品层级。
    #
    # macOS 示例：
    #   "/Volumes/KIOXIA/database/data"
    # Windows 示例：
    #   r"G:\database\data"
    # WSL/Linux 示例：
    #   "/mnt/g/database/data"
    "download_dir": "/Volumes/KIOXIA/database/data",

    # 数据源优先级。默认先用 CDAWeb。
    # 如果 CDAWeb 目录解析失败，会继续尝试 official。
    # 如果 CDAWeb 能解析，但下载阶段连续失败，且 official 已解析到同一文件，
    # 下载器会切换到 official URL。
    # 目前 official 备用源支持 MMS 的 LASP SDC 公开目录。
    "source_priority": ["cdaweb", "official"],

    # 最大并发下载数。
    # 最高只能为 5，这是为了降低公开科研数据服务器压力。
    # 如果写大于 5，程序会自动限制为 5 并打印提示。
    # 网络不稳定时建议改成 1、2 或 3。
    "max_concurrent": 5,

    # 单个文件最大重试次数。
    # 下载超时、连接中断、HTTP 429、HTTP 5xx、文件大小/校验失败时会重试。
    "max_retries": 5,

    # 单次网络请求超时时间，单位：秒。
    # 网络较差时可以调大，例如 120 或 180。
    "timeout_seconds": 60,

    # 下载前是否需要交互式确认。
    # True：先打印目标路径、远程文件数、跳过数量、预计大小等摘要，再询问。
    # False：仍打印摘要，但不询问，直接开始。
    "confirm_before_download": True,

    # 是否启用断点续传。
    # True：如果存在 filename.cdf.part，会用 HTTP Range 尝试续传。
    # 如果服务器不支持 Range，程序会自动从头重下该文件。
    "resume": True,

    # 是否用远程高版本替换本地低版本。
    # True：先下载远程高版本，下载和大小/校验确认成功后，再清理本地低版本。
    # False：本地已有低版本时不主动替换。
    "overwrite_lower_version": True,

    # 是否显示实时进度、速度、ETA 和活跃文件名。
    "progress": True,

    # 是否缓存远程目录解析结果。
    # True：同一个目录只请求一次，减少服务器压力。
    "cache_remote_listing": True,

    # CDAWeb 连续失败达到这个阈值后，后续有 official 备用 URL 的任务会优先切换。
    "source_failover_threshold": 3,
}


# ============================================================
# 配置辅助函数
# ============================================================
# 这些函数只用于生成配置字典，不能包含下载逻辑。

def year_dict(start: int, end: int) -> dict[str, dict]:
    """生成连续年份字典，包含 end 年。

    用法：
        year_dict(2000, 2009)

    返回：
        {
            "2000": {},
            "2001": {},
            ...
            "2009": {}
        }
    """
    return {str(year): {} for year in range(int(start), int(end) + 1)}


def month_dict(*months: int | str) -> dict[str, dict]:
    """生成月份字典。

    月份可以写整数或字符串，函数会转成两位字符串：
        month_dict(1, 2, 12)
        month_dict("01", "02", "12")

    返回：
        {
            "01": {},
            "02": {},
            "12": {}
        }
    """
    out: dict[str, dict] = {}
    for month in months:
        month_int = int(month)
        if month_int < 1 or month_int > 12:
            raise ValueError(f"月份必须在 1-12 之间: {month!r}")
        out[f"{month_int:02d}"] = {}
    return out


def year_month_dict(year: int | str, months: list[int | str]) -> dict[str, dict[str, dict]]:
    """生成指定年份下的指定月份字典。

    用法：
        year_month_dict(2016, [1, 2, 3])

    返回：
        {
            "2016": {
                "01": {},
                "02": {},
                "03": {}
            }
        }
    """
    return {str(year): month_dict(*months)}


# ============================================================
# 下载目标树 dataNameDict
# ============================================================
# dataNameDict 只控制“下载什么”。
#
# 基本规则：
# 1. 必须是嵌套 dict，不要改成扁平任务列表。
# 2. 每一层 key 表示远程目录或数据产品的匹配关键字。
# 3. 字典层级不固定：Cluster 路径可以短，MMS 路径可以长。
# 4. 空字典 {} 表示用户写到的目标层级。
# 5. 如果目标层级下面还有远程子目录，程序会继续递归解析。
# 6. 如果某条路径在远程网站上匹配到多个候选资源，程序会报歧义，
#    不会自动猜。
# 7. 年份必须写成四位字符串，例如 "2001"、"2016"。
# 8. 月份必须写成两位字符串，例如 "01"、"02"、"12"。
# 9. 只写年份，例如 "2001": {}，表示下载该年份下所有可用数据。
# 10. 写到月份，例如 "2016": {"01": {}}，表示只下载指定月份。
# 11. 叶子节点必须写 {}，不要写 None。
# 12. 不要把任何下载逻辑写进 config.py。
#
# 如何新增 spacecraft：
#   在 mission 下增加一个 key，例如 "c2" 或 "mms2"。
#
# 如何新增 dataset：
#   在 instrument 下增加一个产品 key，例如
#   "efield_3dvect_spinreso_l3_inertialframe" 或 "des-moms"。
#
# 如何下载连续多年：
#   使用 year_dict(2000, 2009)。
#
# 如何只下载几个月：
#   使用 year_month_dict(2016, [1, 2, 3]) 或手写
#   {"2016": {"01": {}, "02": {}, "03": {}}}。
#
# 哪些写法会造成歧义：
#   例如 MMS FPI 只写到 "fpi" -> "l2"，没有写 "brst" / "srvy"，
#   如果远程同时存在 brst/l2 和 srvy/l2，程序会报歧义。
#   解决方式：把 dataNameDict 写完整，例如加上 "brst"。


# 当前默认配置：一个较小的 Cluster 示例，适合先 dry-run 检查。
dataNameDict = {
    "cluster": {
        "c1": {
            "efw": {
                "efield_3dvect_spinreso_l3_inertialframe": {
                    "2001": {}
                }
            }
        }
    }
}


# ============================================================
# Cluster 配置示例
# ============================================================
# 下载 Cluster C1-C4 的 EFW 两个数据产品，年份 2000-2009：
#
# dataNameDict = {"cluster": {}}
# for i in range(1, 5):
#     dataNameDict["cluster"][f"c{i}"] = {
#         "efw": {
#             "driftvelo_3dvect_spinreso_l3_inertialframe": year_dict(2000, 2009),
#             "efield_3dvect_spinreso_l3_inertialframe": year_dict(2000, 2009),
#         }
#     }


# ============================================================
# MMS 配置示例
# ============================================================
# 下载 MMS1 FPI brst l2 的 dis-moms 和 des-moms，2016 年 1-2 月：
#
# dataNameDict = {
#     "mms": {
#         "mms1": {
#             "fpi": {
#                 "brst": {
#                     "l2": {
#                         "dis-moms": {"2016": {"01": {}, "02": {}}},
#                         "des-moms": {"2016": {"01": {}, "02": {}}},
#                     }
#                 }
#             }
#         }
#     }
# }
