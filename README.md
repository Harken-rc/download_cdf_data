# download_data 脚本说明

这个目录放的是独立的数据下载、整理和解压脚本。各脚本主要通过文件顶部的配置常量控制默认任务，也可以用命令行参数覆盖部分路径或运行模式。

## 脚本列表

### `mms_pyspedas_download.py`

用 `pyspedas` 下载 MMS FPI CDF 文件。默认只下载文件，不把变量加载进内存；支持按探测器、数据率、level、datatype、时间范围和输出目录配置。

常用场景：

```bash
python mms_pyspedas_download.py --dry-run
python mms_pyspedas_download.py --probe 2 --datatype des-moms --time-start 2019-01-01 --time-end 2020-01-01
python mms_pyspedas_download.py --verify --chunk-months 6
```

### `cdaweb_direct_download.py`

直接从 LASP MMS SDC 公开目录下载 MMS 文件，不走 CDAWeb API。当前配置面向 `mms2/fpi/brst/l2/des-moms`，文件按官网目录结构保存到 `mms/<spacecraft>/<instrument>/<rate>/<level>/<product>/YYYY/MM/DD/`。

适合在已经确定 MMS SDC 目录结构可访问时使用。年份、月份、产品和保存根目录在脚本顶部配置。

### `mms_organize_by_filename.py`

按照 MMS 文件名中的探测器、仪器、数据率、level、产品和日期整理本地散放文件。目标路径为：

```text
<output-root>/<spacecraft>/<instrument>/<data-rate>/<level>/<datatype>/YYYY/MM/DD/<filename>
```

脚本会递归扫描 `--source-dir`，自动跳过无法识别的文件名；同一逻辑文件存在多个版本时，会保留高版本并清理低版本。

常用场景：

```bash
python mms_organize_by_filename.py --dry-run
python mms_organize_by_filename.py --source-dir /mnt/g/data/mms/mms2/fpi/brst/l2/des-moms/2019 --output-root /mnt/g/data/mms
```

### `cluster_csa_efw_gse_2008_download.py`

从 CDAWeb 公开目录下载 Cluster C1-C3 的 EDI spin-resolution CDF 文件。时间范围在脚本顶部 `START_DATE` 和 `END_DATE` 配置；命令行可覆盖输出根目录、并行数、重试次数和 dry-run 模式。

常用场景：

```bash
python cluster_csa_efw_gse_2008_download.py --dry-run
python cluster_csa_efw_gse_2008_download.py --output-root /Volumes/KIOXIA/database/data/cluster
```

### `unzip_cluster_data.py`

递归扫描目录下的 `.gz` 文件并并行解压。默认解压成功后删除原 `.gz` 文件；需要保留压缩包时加 `--keep`。

常用场景：

```bash
python unzip_cluster_data.py --source-dir /Volumes/KIOXIA/database/data/cluster
python unzip_cluster_data.py --source-dir /Volumes/KIOXIA/database/data/cluster --keep
```

## 建议流程

1. 先用下载脚本的 `--dry-run` 或小时间范围确认路径和文件清单。
2. 下载完成后，如果文件散落在年或月目录下，用 `mms_organize_by_filename.py --dry-run` 预览整理结果。
3. 确认无误后再取消 `--dry-run` 执行实际移动。
