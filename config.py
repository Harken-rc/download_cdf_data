"""唯一需要用户修改的下载配置。

普通键严格对应 https://cdaweb.gsfc.nasa.gov/pub/data/ 下的目录或文件；
嵌套关系就是远程目录树，空字典表示选中并递归下载该节点。

通常只需要修改：
- $download_dir：本地下载根目录；
- $time_range：闭区间下载时间；
- $source_priority：数据源尝试顺序；
- $lasp_batch_*：MMS official 多文件 ZIP batch 开关与边界；
- 普通键组成的数据目录树。
"""

from __future__ import annotations


DOWNLOAD_TREE = {
    "$download_dir": "/Volumes/KIOXIA/data",
    "$time_range": ("2020-08-01", "2021-01-01"),
    "$source_priority": ["official", "cdaweb", "spdf"],
    "$lasp_min_request_interval_seconds": 5,
    "$lasp_batch_enabled": True,
    "$lasp_batch_target_mib": 300,
    "$lasp_batch_max_mib": 500,
    "$lasp_batch_max_files": 12,

    "mms": {
        "mms1": {"edp":{"brst": {"l2":{"dce":{}}}}},
        "mms2": {"edp":{"brst": {"l2":{"dce":{}}}}},
        "mms3": {"edp":{"brst": {"l2":{"dce":{}}}}},
        "mms4": {"edp":{"brst": {"l2":{"dce":{}}}}},
        }   
    }
