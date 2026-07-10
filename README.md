# MMS / Cluster 数据下载器

这是一个只依赖 Python 标准库的数据下载器，用于按日期范围读取并下载 MMS 或 Cluster 的公开科学数据。程序按日历月处理任务，支持远程目录缓存、有限并发、断点续传、文件完整性检查和版本更新。

## 运行环境

- Python 3.9 或更高版本
- 无需安装第三方包
- 需要能够访问所选数据源

仓库中的有效文件如下：

- `config.py`：下载选项和数据请求，通常只修改这个文件。
- `main.py`：命令行入口和运行编排。
- `core.py`：配置校验、目标展开、日期和版本等公共逻辑。
- `sources.py`：CDAWeb、MMS LASP SDC 和 Cluster ESA CSA 的远程读取适配器。
- `downloads.py`：本地任务规划、下载、续传、完整性校验和版本清理。

## 快速开始

1. 修改 `config.py` 中的 `DOWNLOAD_OPTIONS` 和 `DOWNLOAD_REQUEST`。
2. 先联网预检远程文件和本地下载计划：

   ```bash
   python main.py --dry-run
   ```

3. 确认计划后开始下载：

   ```bash
   python main.py
   ```

   如果 `confirm_before_download=True`，程序会先询问是否继续。无人值守运行时可跳过确认：

   ```bash
   python main.py --yes
   ```

`--dry-run` 不是离线模式。它会访问远程数据源、解析文件清单、检查本地文件并写入运行日志，但不会下载、替换或删除数据文件。

## 配置说明

### `DOWNLOAD_OPTIONS`

| 字段 | 含义 |
| --- | --- |
| `download_dir` | 本地下载根目录。程序会在其下保留 mission、spacecraft、instrument、产品和年月层级。 |
| `source_priority` | 远程**读取阶段**的数据源优先级，只支持 `cdaweb` 和 `official`。默认 `['cdaweb', 'official']`。 |
| `max_concurrent` | 同时下载的文件数，必须为正整数；为保护公共服务器，实际最高为 5。 |
| `max_retries` | 单个文件遇到超时、429 或 5xx 等瞬时错误时的最大尝试次数，必须为正整数。永久性错误不会反复重试。 |
| `timeout_seconds` | 每次远程请求的超时秒数，必须为正整数。 |
| `confirm_before_download` | 为 `True` 时，正式下载前要求交互确认；`--yes` 可跳过。 |
| `resume` | 为 `True` 时保留并尝试续传 `.part` 文件；服务器不支持 Range 时从头下载。 |
| `overwrite_lower_version` | 为 `True` 时允许用远程高版本更新本地低版本，并在新文件验证成功后清理低版本。为 `False` 时，本地已有低版本会按策略跳过。 |
| `progress` | 为 `True` 时显示逐目标读取、重试和逐文件完成等运行明细；为 `False` 时关闭这些明细，但仍显示错误、月度摘要和最终摘要。 |
| `cache_remote_listing` | 为 `True` 时在本次运行内复用相同远程目录的读取结果，减少重复请求。 |

配置类型会被严格校验。例如布尔字段必须写成 `True` 或 `False`，不能写成字符串 `"False"`；整数配置不能写成布尔值或小数。

`source_priority` 只决定如何取得某个月的远程文件清单。前一个源被判定为不可用时才尝试后一个源；如果 CDAWeb 已成功读取该目标，就不会再访问 official 来补充文件。文件清单一旦确定，下载阶段也不会临时改用另一个源。若要强制只读 official，可设置：

```python
"source_priority": ["official"],
```

### `DOWNLOAD_REQUEST`

| 字段 | 含义 |
| --- | --- |
| `mission` | `mms` 或 `cluster`。 |
| `spacecraft` | 一个卫星字符串，或不重复的卫星字符串列表，例如 `"mms1"` 或 `["c1", "c2"]`。 |
| `instrument` | 仪器目录名，只写一次，不要在 `data_tree` 中重复。 |
| `time_range` | 包含首尾日期的 `("YYYY-MM-DD", "YYYY-MM-DD")`。 |
| `data_tree` | instrument 后的产品目录树；叶子必须是 `{}`，不要写年份或月份。 |

例如：

```python
DOWNLOAD_REQUEST = {
    "mission": "mms",
    "spacecraft": ["mms1", "mms2", "mms3", "mms4"],
    "instrument": "mec",
    "time_range": ("2022-10-01", "2022-12-31"),
    "data_tree": {
        "srvy": {
            "l2": {
                "epht89q": {},
            },
        },
    },
}
```

所有 mission、spacecraft、instrument 和 `data_tree` 路径段都必须是安全的单个目录名，不能包含空值、绝对路径、`.`、`..` 或路径分隔符。

## 月度处理顺序

`time_range` 会展开为连续的日历月，首月和末月仍按实际起止日期过滤。程序先处理一个月内的全部 spacecraft 和 products，完成该月的读取、计划和下载后，再进入下一个月。这样可以限制单次远程清单和本地任务的规模，也便于从月度摘要定位问题。

典型保存路径为：

```text
<download_dir>/<mission>/<spacecraft>/<instrument>/<product...>/YYYY/MM/<filename>
```

## 数据源与 official 支持范围

| mission | `cdaweb` | `official` |
| --- | --- | --- |
| MMS | 读取 NASA CDAWeb 公共目录，`data_tree` 必须与远程目录一致。 | 读取 LASP MMS SDC 公共目录；适用于 MMS 公共目录中存在且路径与请求一致的产品。 |
| Cluster | 读取 NASA CDAWeb 公共目录，`data_tree` 必须与远程目录一致。 | 通过 ESA CSA 查询 C1-C4；当前只映射下面两个 EFW 产品，下载结果为 `.tgz`。 |

Cluster official 当前支持：

```text
efw/efield_3dvect_spinreso_l3_inertialframe
efw/driftvelo_3dvect_spinreso_l3_inertialframe
```

其他 Cluster official 产品会明确报“尚未配置产品映射”，不会猜测数据集名称。

## 续传、完整性和版本处理

- 文件始终先写入同目录的 `<filename>.part`，验证通过后再原子替换为正式文件。
- `resume=True` 时，程序只续传带有匹配 URL 和 ETag/Last-Modified 元数据的 `.part`；服务器不提供校验标识、标识变化、断点无效或不支持 Range 时会从头下载。
- 已知远程大小时，本地大小必须完全一致；0 字节文件永远不视为完整。
- 远程大小未知时，不会仅因“存在同名文件”就跳过，还会执行适合文件类型的轻量结构检查。
- HTTP 206 续传响应会核对 `Content-Range`；HTML、JSON 等错误响应不能冒充数据文件落盘。
- 同一逻辑文件存在多个远程版本时，只计划最高的已知版本。本地同版本或更高版本也必须通过完整性检查后才能跳过。
- 更新版本时先完整下载并验证高版本，再清理对应的低版本；失败或中断不会先删除旧文件。

## 不同系统的下载路径

路径写在 Python 配置文件中。建议使用以下形式：

```python
# Windows 原生 Python
"download_dir": "G:/data",
# 也可写成：r"G:\data"

# WSL 中的 Python
"download_dir": "/mnt/g/data",

# macOS
"download_dir": "/Volumes/KIOXIA/database/data",

# Linux
"download_dir": "/data/space",
```

Windows 原生 Python 不能直接使用 `/mnt/g/...`，WSL 中的 Python 也不应使用 `G:/...`。请按实际运行 Python 的环境选择路径。

## 日志和退出码

每次实际执行任务（不含 `--help` 或参数解析失败）都会在当前工作目录创建：

```text
download_YYYYMMDD_HHMMSS.log
```

dry-run 同样写日志。终端用于显示当前进度和摘要，日志用于保存配置解析、数据源回退或警告、重试及失败信息。

| 退出码 | 含义 |
| --- | --- |
| `0` | 下载全部成功、dry-run 成功，或用户在确认阶段取消。 |
| `1` | 文件下载失败，或本地目录、权限、磁盘及任务规划发生错误。 |
| `2` | 配置错误，或远程目标无法可靠解析。 |
| `130` | 用户按 Ctrl-C 中断；已完成文件保留，未完成 `.part` 可供下次续传。 |

## 故障排查

### CDAWeb 成功后没有访问 official

这是预期行为。official 是读取阶段的后备源，不是对 CDAWeb 成功结果的补集。先核对 `instrument`、`data_tree` 和日期；确认要改用 official 时，将 `source_priority` 改为 `["official"]` 后重新 dry-run。

### 报“请求日期无数据”

这表示数据源已正常响应，但该日期或产品没有匹配文件，不等同于网络故障。检查产品上线时间、首尾日期和目录名称。程序不会把另一个数据源的网络故障伪装成“正常无数据”。

### Cluster official 报产品未配置

当前仅支持上面列出的两个 EFW 产品。可改用 CDAWeb，或先在代码中明确新增正确的 CSA dataset 映射。

### `.part` 一直无法续传

查看日志中的 HTTP 状态、`Content-Range` 和大小校验信息。程序通常会自动丢弃无效断点并重下；确认磁盘空间足够后，也可以手动删除对应 `.part` 再运行。

### 文件反复下载或被判定不完整

检查文件是否为 0 字节、远程大小是否变化，以及扩展名对应的基本结构是否有效。不要把网页、JSON 错误响应或手工创建的空文件改名为 CDF、CEF 或 TGZ。

### 没有权限或磁盘空间不足

确认 `download_dir` 的父目录存在且当前用户可写，并检查数据盘剩余空间。权限、路径和磁盘错误属于本地永久性错误，不会通过网络重试解决。

### `progress=False` 后仍有输出

该选项只关闭逐目标、重试和逐文件完成等明细。错误以及月度和最终摘要始终保留；诊断信息仍可在日志中查看。

## 离线测试

回归测试只使用 Python 标准库、本地临时目录和 `127.0.0.1` HTTP 服务；测试基类会阻止访问公网：

```bash
python3 -m unittest discover -s tests -v
```

测试覆盖严格配置校验、月份优先展开、路径边界、版本规划、200/206/416、断点续传、截断响应、错误文档、重试、数据源回退和运行级目录缓存。这里的文件格式检查属于轻量结构检查，不替代 CDF/CEF 专用工具进行科学内容校验。
