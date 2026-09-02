# 公共科学数据树形下载器

这个程序用于读取和下载公开科学数据。通用任务使用 CDAWeb/SPDF 归档树；MMS 任务优先通过 LASP MMS SDC REST API 精确发现文件，再从 LASP `public/data` 逐个下载 CDF。它不假定通用归档目录一定包含 spacecraft、instrument、year 和 month 等固定层级。

程序只依赖 Python 标准库，支持：

- 任意 CDAWeb 目录层级和文件类型；
- 单一树形配置；
- MMS SDC (LASP)、CDAWeb 与 SPDF 数据源回退；
- 日期目录和常见日期文件名过滤；
- 远程目录缓存、有限并发和重试；
- 带远程校验标识的安全断点续传；
- 原子落盘、已有文件复用和下载前 dry-run。

## 文件职责

- `config.py`：唯一需要用户修改的文件，配置下载目录、时间范围和数据树。
- `main.py`：唯一运行入口。
- `core.py`：数据模型、配置校验和公共函数。
- `sources.py`：CDAWeb/SPDF 目录读取、树遍历和日期过滤。
- `downloads.py`：本地计划、续传、校验和并发下载。
- `lasp_limiter.py`：LASP host 级单并发、请求启动间隔和 429 全局冷却。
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
    "$lasp_min_request_interval_seconds": 5,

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
- `$lasp_min_request_interval_seconds` 限制 LASP 新请求的启动频率，默认 5 秒；它只作用于 MMS SDC (LASP)。
- downloader 的默认全局并发仍为 5；LASP 的单活动请求限制由独立 limiter 实现，不会降低 CDAWeb、SPDF 或 Cluster official 的并发能力。
- 普通键必须对应 `/pub/data/` 下真实存在的目录或文件名。
- 嵌套关系就是远程文件夹关系。
- 空字典 `{}` 表示选中该节点：目录会递归读取，文件会直接下载。
- 本地完整保留 CDAWeb 相对路径，不重新组织目录。

`official` 会按 mission 路由：MMS 使用 MMS SDC (LASP)，Cluster 使用 ESA CSA，其他 mission 会跳过 `official` 并从 CDAWeb/SPDF 开始，不会误用 MMS 适配器。`$source_priority` 和 `$lasp_min_request_interval_seconds` 只能写在根节点。

上例文件会保存为：

```text
<download_dir>/mms/mms2/fgm/brst/l2/...
```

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

MMS official discovery 会在发送请求前把路径和 `$time_range` 转为 API 参数。配置中的结束日期是闭区间，而 MMS SDC 的 `end_date` 不包含当天 00:00 UTC，因此程序会向 API 传入“配置结束日期 + 1 天”。例如 `2020-08-01` 至 `2020-08-31` 会查询：

```text
sc_id=mms1&instrument_id=edp&data_rate_mode=brst&data_level=l2&descriptor=dce&start_date=2020-08-01&end_date=2020-09-01
```

MMS discovery 使用：

- `file_names/science` 获取准确的归档相对路径；
- `file_info/science` 获取文件大小等元数据；
- `public/data/<归档相对路径>` 作为单文件下载 URL。

LASP 当前线上 `file_names` 实际返回 `mms/data/mms1/.../<file.cdf>` 路径，而 `file_info` 只返回裸 `file_name` 和元数据，所以两次查询各有用途。程序要求两个接口返回的文件名集合完全一致；不一致时会拒绝生成可能不完整的计划。同时也兼容文档所描述的裸文件名响应，并根据 `file_info.timetag` 映射到 `public/data` 目录。

`files_were_truncated=true` 会在查询结果总大小超过批量下载上限时出现；实测此时 `file_names` 和 `file_info` 仍返回相同的文件名集合。程序不使用多文件 `download/science` ZIP，而是逐个访问 `public/data`，因此一个 CDF 仍对应一个 `RemoteFile` 和一个下载任务。显式 `YYYY/MM/DD` 和显式单个 CDF 路径也会转换为带日期或 `file=` 约束的 API 查询。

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

- MMS SDC (LASP) 的 `public/data` 文件传输使用 PATH 中的系统 `curl`；LASP `file_names`/`file_info` 发现以及 CDAWeb、SPDF、Cluster official 文件传输仍使用 Python urllib。
- 一个程序运行内，LASP `file_names/science`、`file_info/science` 和 `public/data` 共享同一个 host 级 limiter：无论全局下载并发设为多少，LASP 同时最多只有一个活动 HTTP 请求。
- limiter 约束 request start，而不是在请求完成后固定 sleep；若一个文件的传输时间已经超过最小间隔，下一个 LASP 请求可在槽位释放后立即开始。
- 任一 LASP 请求收到 429 后，会在释放活动请求槽之前发布全局 cooldown。合法 `Retry-After` 支持 delta-seconds 和 HTTP-date；缺失或异常时依次使用 30、60、120、240、300 秒退避，最大保持 300 秒。
- 429 后提高的请求启动间隔和 backoff pressure 都不会因一次成功立即清零；每累计两个成功请求才降低一级，直至恢复到配置的基础状态。cooldown 等待使用可取消事件，Ctrl+C 不需要等完整冷却时间。
- `cache_remote_listing=True` 时，完全相同且成功的 MMS API URL 会复用响应，避免重复 `file_names`/`file_info` 请求；查询参数和文件选择语义不变。
- LASP 的每次 Python 重试只启动一个 `curl --disable --retry 0` 进程；失败后保留本次新增的可信 `.part` 进度，下一次从最新断点继续，避免 curl 内部重试回退传输位置。
- `max_retries` 是每个文件的 Python 总尝试预算；例如设为 5 时最多启动 5 个 curl subprocess，429 会先在当前 LASP source 内冷却重试，耗尽预算后才沿用既有 source fallback。
- 文件先写入同目录的 `<filename>.part`，验证成功后再原子替换正式文件。
- 续传元数据保存在 `<filename>.part.meta`。
- 只有 URL 以及强 ETag 或 Last-Modified 与部分文件匹配时才会发送 `If-Range` 续传。
- 校验标识变化、Range 无效或服务器不支持续传时会从头下载，不会把不同远程对象拼接到一起。
- 每个目标都重新从自己的首选源开始。某个目标的临时故障只会让该目标依次回退，不会让后续目标永久跳过 MMS SDC (LASP)。

## 路径安全

树中的每个普通键必须是安全的单个路径名，不能是空值、绝对路径、`.`、`..`，也不能包含 `/`、`\`、空字符或盘符前缀。下载前和写文件时都会再次检查最终路径仍位于 `$download_dir` 内。

## 离线测试

```bash
python3 -m unittest discover -s tests -v
```

测试使用本机临时目录和 loopback HTTP 服务，不访问公开数据主机。

## MMS SDC 人工 smoke test

自动测试不访问公网。需要人工检查 LASP 时，可临时把 `config.py` 缩小为一天（burst 数据较多时还可缩短为实际有数据的一天）：

示例中的 `/tmp/mms-smoke` 可直接用于临时验证；正式在 WSL 下载时，应把 `$download_dir` 改成该电脑真实挂载点，例如 `/mnt/<盘符>/...`，不要照搬 macOS 的 `/Volumes/...`。

```python
DOWNLOAD_TREE = {
    "$download_dir": "/tmp/mms-smoke",
    "$time_range": ("2020-08-01", "2020-08-01"),
    "$source_priority": ["official"],
    "mms": {"mms1": {"fgm": {"brst": {"l2": {}}}}},
}
```

然后只生成计划：

```bash
python3 main.py --dry-run
```

日志应显示 `尝试 MMS SDC (LASP)...` 并快速生成逐文件计划；`--dry-run` 不下载数据。

## LASP 多文件 batch probe

`tools/lasp_batch_probe.py` 是独立诊断工具，不会接入 `main.py`，也不会写入
`DOWNLOAD_TREE` 配置的正式下载目录。它串行检查 LASP `download/science?files=...`
的最终响应头、ZIP entry/CRC/路径安全、两次完整响应的 SHA-256、真实 Range 响应，
以及前缀与剩余字节拼接后的 ZIP 和 SHA-256。所有文件只写到仓库下的
`probe_output/`，不会调用 `ZipFile.extractall()`。

在 WSL 的仓库根目录运行（文件名必须是至少两个已确认存在的裸 CDF 文件名）：

```bash
python3 tools/lasp_batch_probe.py --clean \
    mms1_edp_brst_l2_dce_20200801133613_v3.0.1.cdf \
    mms1_edp_brst_l2_dce_20200801134103_v3.0.1.cdf
```

默认每次 LASP 请求启动至少间隔 5 秒，前缀 Range 目标为 10 MiB；工具不重试
HTTP 429，也不并发或并行分段。只清理本工具已知输出时运行：

```bash
python3 tools/lasp_batch_probe.py --clean
```

未来若实现正式 batch downloader，ZIP entry 只能按 basename 映射回已经由
`RemoteFile.local_rel_path` 确定的 `DownloadTask`，再写入 task 自己的临时路径、
核对预期大小、调用 `validate_data_file()`，最后原子替换。ZIP 内目录不是正式
落盘位置的权威来源，禁止直接向下载根目录执行 `extractall()`。若 probe 判定
Range/resume 不安全，应采用较小 batch，并在 batch 失败时整体重下。
