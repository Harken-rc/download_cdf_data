"""唯一需要用户修改的下载配置。

普通键严格对应 https://cdaweb.gsfc.nasa.gov/pub/data/ 下的目录或文件；
嵌套关系就是远程目录树，空字典表示选中并递归下载该节点。

通常只需要修改：
- $download_dir：本地下载根目录；
- $time_range：闭区间下载时间；
- $source_priority：数据源尝试顺序；
- 普通键组成的数据目录树。
"""

from __future__ import annotations


DOWNLOAD_TREE = {
    "$download_dir": "/Volumes/KIOXIA/data",
    "$time_range": ("2022-10-01", "2026-08-01"),
    "$source_priority": ["official", "cdaweb", "spdf"],

    "mms": {
        "mms1": {"mec":{"srvy": {"l2":{"epht89q":{}}}}},
        "mms2": {"mec":{"srvy": {"l2":{"epht89q":{}}}}},
        "mms3": {"mec":{"srvy": {"l2":{"epht89q":{}}}}},
        "mms4": {"mec":{"srvy": {"l2":{"epht89q":{}}}}},
        }   
    }
