# 公共科学数据树形下载器

这个程序用于读取和下载公开科学数据。通用任务和 MMS 任务使用 CDAWeb/SPDF 归档树；Cluster 任务支持 ESA CSA 官方源。NMDB 任务则直接生成官方 NEST 查询 URL，不遍历不存在的远程目录。它不假定通用归档目录一定包含 spacecraft、instrument、year 和 month 等固定层级。

程序只依赖 Python 标准库，支持：

- 任意 CDAWeb 目录层级和文件类型；
- 单一树形配置；
- CDAWeb 与 SPDF 数据源回退；
- NMDB 官方 NEST ASCII 查询、按年切分和响应内容校验；
- 日期目录和常见日期文件名过滤；
- 远程目录缓存、有限并发和重试；
- 带远程校验标识的安全断点续传；
- 原子落盘、已有文件复用和下载前 dry-run。

## 文件职责

- `config.py`：唯一需要用户修改的文件，配置下载目录、时间范围和数据树。
- `main.py`：唯一运行入口。
- `core.py`：数据模型、配置校验和公共函数。
- `sources.py`：CDAWeb/SPDF 目录读取、树遍历、日期过滤及官方查询型适配器。
- `downloads.py`：本地计划、续传、校验和并发下载。
- `tests/`：不访问公网的离线回归测试。

不要单独执行 `core.py`、`sources.py` 或 `downloads.py`。

## 快速开始

1. 修改 `config.py` 中的 `DOWNLOAD_TREE`。
2. 建议先生成只读下载计划：

   ```bash
   python main.py --dry-run
   ```

3. 确认后下载：

   ```bash
   python main.py
   ```

程序会询问是否继续。无人值守时可以使用：

```bash
python main.py --yes
```

## 单一树形配置

`config.py` 只有一个配置入口：

```python
DOWNLOAD_TREE = {
    "$download_dir": "/Volumes/KIOXIA/data",
    "$time_range": ("2026-01-01", "2026-04-01"),
    "$source_priority": ["official", "cdaweb", "spdf"],
    "$nmdb_min_request_interval_seconds": 3,

    "mms": {
        "mms2": {
            "fgm": {
                "brst": {
                    "l2": {},
                },
            },
        },
    },
}
```

规则：

- `$download_dir` 是本地下载根目录。
- `$time_range` 是包含首尾日期的闭区间。
- `$source_priority` 是每个目标的数据源尝试顺序，可用值为 `official`、`cdaweb`、`spdf`；默认顺序相同。
- `$nmdb_min_request_interval_seconds` 限制 NMDB 新请求的启动频率，默认 3 秒；NMDB 下载始终串行。
- `$overwrite_lower_version` 允许用远端更高版本替换本地已有的更低版本，默认 `False`。
- 普通键必须对应 `/pub/data/` 下真实存在的目录或文件名。
- 嵌套关系就是远程文件夹关系。
- 空字典 `{}` 表示选中该节点：目录会递归读取，文件会直接下载。
- 本地完整保留 CDAWeb 相对路径，不重新组织目录。

`official` 会按 mission 路由：Cluster 使用 ESA CSA，NMDB 使用官方 NEST CGI；MMS 和其他 mission 会跳过 `official` 并从 CDAWeb/SPDF 开始。`$source_priority`、`$nmdb_min_request_interval_seconds` 和 `$overwrite_lower_version` 只能写在根节点。

上例文件会保存为：

```text
<download_dir>/mms/mms2/fgm/brst/l2/...
```

### NMDB 官方数据

NMDB 的树层级固定为 `nmdb/<tabchoice>/<dtype>/<station>`，例如：

```python
DOWNLOAD_TREE = {
    "$download_dir": "~/Downloads",
    "$time_range": ("2009-08-01", "2026-09-22"),
    "$source_priority": ["official"],
    "$nmdb_min_request_interval_seconds": 3,
    "nmdb": {
        "1h": {
            "corr_for_efficiency": {
                "OULU": {},
                "SOPO": {},
                "ATHN": {},
            },
        },
    },
}
```

`tabchoice` 可用 `1h`、`ori`、`revori`；`dtype` 可用 `corr_for_efficiency`、`corr_for_pressure`、`uncorrected`、`pressure_mbar`。台站代码必须是 3–6 位大写字母或数字。时间范围按自然年切分，首年和末年按实际边界裁剪；每个台站每年保存一个文件，例如：

```text
<download_dir>/nmdb/1h/corr_for_efficiency/OULU/nmdb_OULU_1h_corr_for_efficiency_2012.txt
```

NMDB 查询固定使用 `https://www.nmdb.eu/nest/draw_graph.php`、`wget=1`、`output=ascii` 和 `yunits=0`。下载完成后必须检测到 `QUERY RESULTS SUMMARY` 才会原子落盘；HTML 错误页会进入重试。只有查询头而没有数据行表示该台站该年无数据，文件仍会保留并记录 warning。

### 同时选择不同任务

不需要为不同任务建立多个配置字典：

```python
DOWNLOAD_TREE = {
    "$download_dir": "/data/cdaweb",
    "$time_range": ("2024-01-01", "2024-12-31"),

    "ace": {
        "mag": {
            "level_2_cdaweb": {
                "mfi_h0": {},
            },
        },
    },
    "wind": {
        "mfi": {
            "mfi_h0": {},
        },
    },
    "omni": {
        "high_res_omni": {
            "monthly_1min": {},
        },
    },
}
```

### 为某个分支覆盖时间

`$time_range` 可以写在任意目录节点，子节点会继承最近的时间范围：

```python
DOWNLOAD_TREE = {
    "$download_dir": "/data/cdaweb",
    "$time_range": ("2024-01-01", "2024-12-31"),

    "ace": {
        "mag": {},
    },
    "omni": {
        "$time_range": ("1981-01-01", "1981-12-31"),
        "high_res_omni": {
            "monthly_1min": {},
        },
    },
}
```

### 下载明确的单个文件

文件名也可以是树的叶子：

```python
"omni": {
    "high_res_omni": {
        "omni_5min2025.asc": {},
    },
},
```

明确选中的单个文件即使文件名不含日期也会下载。

### 按文件名通配筛选

目录叶子可以写 `$file_glob`，只保留匹配的文件名；该设置会随子目录继承：

```python
"omni": {
    "high_res_omni": {
        "sc_specific": {
            "$file_glob": "wind_min_b*.txt",
        },
    },
},
```

`$file_glob` 使用 Python 标准库的文件名通配语法，例如 `*`、`?` 和字符组。它只筛选文件，不改变 `$time_range` 的日期过滤。

## 时间过滤语义

程序从远程路径和文件名识别以下常见形式：

- `YYYY/MM/DD`；
- `YYYY/DDD`，其中 `DDD` 是年积日；
- `YYYYMMDD` 及其后续时分秒；
- `YYYYMM`；
- `YYYY`；
- `YYYY-MM-DD`。

对于目录叶子：

- 明确位于时间范围外的目录或文件会跳过；
- 在路径和文件名中都无法识别日期的文件会跳过，并计入“日期未知”；
- `--dry-run` 和最终摘要会分别报告时间范围外和日期未知的数量。

CDAWeb 全部历史目录并不存在唯一的日期命名规范，因此程序不会对无法识别的名字静默猜测。需要下载这类文件时，请把明确文件名写成树叶，或者在该分支写 `"$time_range": None` 关闭继承的时间过滤。

如果整个树都不写 `$time_range`，程序不会按时间过滤，会完整读取所选目录的全部文件。大型目录可能包含大量数据，务必先运行 `--dry-run`。

## 文件类型与完整性

远程发现不使用文件后缀白名单，因此 `.cdf`、`.cef`、`.asc`、`.txt`、`.dat`、`.nc`、`.hdf`、`.zip`、图片和其他普通文件都可以下载。

- CDF、CEF、gzip、tgz 和 zip 会执行对应的轻量结构检查。
- 其他格式至少要求文件非空，并在已知远程大小时严格匹配大小。
- HTML/JSON/XML 错误响应不能冒充其他数据文件。
- 明确选中的 `.html`、`.json` 或 `.xml` 文档可以正常保存。

这些检查用于发现中断传输和明显错误文档，不代替 CDF、NetCDF、HDF 等格式的科学级校验工具。

## 断点续传与换源

- 文件先写入同目录的 `<filename>.part`，验证成功后再原子替换正式文件。
- NMDB CGI 不支持 HTTP Range；NMDB 的旧 `.part` 不会续传，每次尝试都从零完整下载。
- 续传元数据保存在 `<filename>.part.meta`。
- 只有 URL 以及强 ETag 或 Last-Modified 与部分文件匹配时才会发送 `If-Range` 续传。
- 校验标识变化、Range 无效或服务器不支持续传时会从头下载，不会把不同远程对象拼接到一起。
- 每个目标都重新从自己的首选源开始。某个目标的临时故障只会让该目标依次回退，不会让后续目标永久跳过首选源。

## 路径安全

树中的每个普通键必须是安全的单个路径名，不能是空值、绝对路径、`.`、`..`，也不能包含 `/`、`\`、空字符或盘符前缀。下载前和写文件时都会再次检查最终路径仍位于 `$download_dir` 内。

## 离线测试

```bash
python3 -m unittest discover -s tests -v
```

测试使用本机临时目录和 loopback HTTP 服务，不访问公开数据主机。
