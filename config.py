"""唯一需要用户修改的下载配置。

普通键严格对应 https://cdaweb.gsfc.nasa.gov/pub/data/ 下的目录或文件；
嵌套关系就是远程目录树，空字典表示选中并递归下载该节点。

通常只需要修改：
- $download_dir：本地下载根目录；
- $time_range：闭区间下载时间；
- 普通键组成的数据目录树。
"""

from __future__ import annotations


DOWNLOAD_TREE = {
    "$download_dir": "/Volumes/KIOXIA/data",
    "$time_range": ("2026-01-01", "2026-04-01"),

    "mms": {
        "mms2": {
            "fgm": {
                "brst": {
                    "l2": {},
                },
            },
        },
        "mms3": {
            "fgm": {
                "brst": {
                    "l2": {},
                },
            },
        },
        "mms4": {
            "fgm": {
                "brst": {
                    "l2": {},
                },
            },
        },
    },
}
