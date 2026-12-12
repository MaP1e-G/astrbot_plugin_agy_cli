# Spec Delta: 多模态附件安全读取（Video / Audio / File）

- **Status**: approved (2026-12-10, synced with `master` `e18a2c9`)
- **上游意图**: [`docs/intent/multimodal-attachments.md`](docs/intent/multimodal-attachments.md)
- **基础规格**: [`SPEC.md`](SPEC.md)（继承技术栈、零额外第三方运行依赖、Windows 兼容与六层纵深安全边界）
- **关联增量**: [`SPEC-call-logs-viewer.md`](SPEC-call-logs-viewer.md)、[`SPEC-mcp-bridge-v2.md`](SPEC-mcp-bridge-v2.md)（零冲突共存）
- **基线提交**: `e18a2c9`（`master`，已实现 6 组 `CONFIG_GROUPS` 折叠分组与旧配置自动迁移）
- **目标分支**: `feat/multimodal-attachments`
- **实施状态**: 已完成（2026-12-11），已通过离线单测与 AstrBot 4.30.3 真实宿主兼容全量验证。

---

## 1. Objective

在 `astrbot_plugin_agy_cli` 中安全接管 AstrBot（`4.24.0 ~ 4.30+`）注入的直发与引用消息 **Video / Audio / File** 本地 `temp` 附件，彻底解决模型看到宿主机临时路径后调用 `read_file` 越界触发 headless 权限拒绝的问题，并满足以下目标：

1. **原生安全读取**：严格以官方 `agy` CLI 原生 `read_file` 能直接理解的格式为准，在可配置的开关、大小上限、时长上限、文件后缀白名单与单轮数量上限约束下，将合规本地 `temp` 附件安全复制到当前会话的单轮临时隔离目录供 `agy` 读取；
2. **本轮读完即删，零磁盘膨胀**：所有非图片附件副本采用单轮临时目录（`turn_<token>/`），无论本轮成功、报错、超时或取消，均在 `runner.py` 的 `finally` 中立即清理；后续用户显式引用历史附件消息时作为当轮新输入再次校验复制并读取；
3. **统一平滑降级**：任何被关闭、超限、不支持、超单轮数量、不可读或属于历史轮次重放的附件，一律剥离宿主机 `temp` 路径并改写为清晰可读的中文提示，绝不触发 `read_file` 权限拒绝对话中断；
4. **分组化配置与全版本兼容**：全部新增配置接入 `e18a2c9` 已建立的 `CONFIG_GROUPS` 折叠分组体系，新增第 7 个默认折叠分组 `multimodal_attachments`（默认全开 + 保守限额），不改动既有 6 组与 32 项键名，且同时兼容 AstrBot `4.24.0 ~ 4.30+`。

---

## 2. Verified Technical Facts（实测核验）

以下事实均实测核对自本地 `AstrBot 4.30.3`（及 Git 历史 `4.24 ~ 4.30`）、本机 `agy.exe 1.5.27` 与当前仓库代码：

1. **AstrBot 附件注入格式与版本演进（`4.24 ~ 4.30+`）**：
   - `astrbot/core/utils/astrbot_path.py:76-78`：`get_astrbot_temp_path()` 在 `4.24+` 全版本均存在，返回 `<astrbot_data>/temp`。现有 `context_sync.py:get_default_astrbot_temp_dir()` 为门控 `4.30+` 原图还原额外导入了 `astrbot.core.utils.image_input.prepare_request_images`，会导致在 `4.24 ~ 4.29` 返回 `None`；通用附件目录解析必须解耦为依赖宿主通用数据/temp 路径助手。
   - `astrbot/core/message/components.py`：`Record.convert_to_file_path()` 自动将入站语音转码为 `.wav` 落盘到 `temp`；`Video.convert_to_file_path()` 与 `File.get_file()` 同样将远端附件下载至 `temp`。
   - `astrbot/core/agent_media.py:130-179` 与 `astrbot/core/astr_agent_runtime/main_agent/request.py:138-233`（及早期 `astr_main_agent.py`）向 `extra_user_content_parts` 注入的 7 种标准文本格式：
     - `[Video Attachment: name {name}, path {path}]`
     - `[Video Attachment in quoted message: name {name}, path {path}]`
     - `[Video Attachment in quoted message: name {name}, ref {ref}]`
     - `[Audio Attachment: path {path}]`
     - `[Audio Attachment in quoted message: path {path}]`
     - `[File Attachment: name {name}, path {path}]`
     - `[File Attachment in quoted message: name {name}, path {path}]`
   - `astrbot/core/agent/runners/tool_loop_agent_runner.py:395-429`：由于本插件将 `modalities` 钳制为不含 `"audio"`，AstrBot 主链路会对 `req.audio_urls` 追加无害占位文本 `[Audio]`（不转 base64 塞爆 `contexts`），同时保留 `[Audio Attachment: path ...]`；但早期 `4.24 ~ 4.25` 或第三方插件直调可能直接传入 `text_chat(..., audio_urls=[...])`（当前 `provider.py` 将其 `del audio_urls` 丢弃）。
2. **`agy 1.5.27` 原生 `read_file` 多模态支持核验**：
   - 核对本机 `agy.exe 1.5.27` 内置多模态 MIME 映射：
     - **Video**：`video/mp4` (`.mp4`), `video/quicktime` / `video/mov` (`.mov`), `video/webm` (`.webm`), `video/mpeg` / `video/mpg` (`.mpeg`, `.mpg`), `video/avi` (`.avi`), `video/wmv` / `video/x-ms-wmv` (`.wmv`), `video/x-flv` (`.flv`), `video/3gpp` (`.3gp`), `video/x-matroska` (`.mkv`)。
     - **Audio**：`audio/wav` / `audio/wave` (`.wav`), `audio/mp3` / `audio/mpeg` (`.mp3`), `audio/m4a` (`.m4a`), `audio/ogg` (`.ogg`), `audio/opus` (`.opus`), `audio/flac` (`.flac`), `audio/aac` (`.aac`), `audio/aiff` (`.aiff`, `.aif`), `audio/webm` (`.webm`), `audio/amr` (`.amr`)。
     - **Document / Text**：`application/pdf` (`.pdf`) 及纯文本/源码/配置文件。
3. **AstrBot `_conf_schema.json` 分组对象与仓库 `CONFIG_GROUPS` 契约（`e18a2c9`）**：
   - `astrbot/core/config/astrbot_config.py:182-258` 与 `docs/zh/dev/star/guides/plugin-config.md:291-315`：`"type": "object"` 搭配 `"items"` 与 `"collapsed": true` 在 AstrBot `4.24 ~ 4.30+` 原生支持，升级时自动为已有配置文件补全缺失的分组对象与默认子项。
   - 本仓库 `master`（`e18a2c9`）已将既有 32 项配置收拢为 6 个分组（`cli_runtime`、`security_and_mcp`、`mcp_bridge`、`interaction_and_media`、`pool_and_reliability`、`call_log`），并在 `tests/test_config.py` 中强制校对以下 3 条不变量：
     1. `list(schema) == list(CONFIG_GROUPS)`；
     2. 每组 `tuple(items) == CONFIG_GROUPS[group_name]` 且每组包含非空 `description` 与 `hint`；
     3. `set(flattened_specs) == {field.name for field in fields(PluginRuntimeConfig)}`（所有分组子项均映射为 `PluginRuntimeConfig` 同名扁平字段，经 `flatten_plugin_config()` 统一读取，兼容分组与扁平映射）。
4. **内部媒体路径脱敏现状**：
   - `agy_provider/protocol.py:653-664` 当前仅匹配 `media_sessions/(e_|s_).../img_<hex>.<ext>`，必须同步扩展以覆盖单轮临时附件路径（如 `turn_<token>/att_...`），防止模型在回复中泄漏宿主机缓存路径。

---

## 3. Current Behavior vs. New Behavior

### Current Behavior（`SPEC.md` V1 + `v1.1.0`）
- `context_sync.py` 仅处理图片（`ImageURLPart`、`[Image N: original path ...]` 与 QQ 合并转发图片）。
- AstrBot 注入的 `[Video/Audio/File Attachment ...: path <host_temp_path>]` 被原样透传给 `agy`，`agy` 尝试 `read_file` 宿主机 `temp` 触发 `--settings` 权限拒绝并导致整轮对话失败。
- `provider.py` 显式忽略 `audio_urls` 参数。

### New Behavior（`feat/multimodal-attachments`）
- 当轮（`is_current_user_turn == True`）的 `[Video/Audio/File Attachment ...: path <host_temp_path>]` 以及直传的本地 `audio_urls` 由新增的附件管线统一接管：
  - 通过路径安全边界、开关、单轮计数上限、大小上限、原生格式/魔数校验、音视频时长检测（纯 Python 优先 + 可选 `ffprobe` 补充 + 无法检出时宽松放行）后，流式分块复制到当前会话媒体目录内的单轮隔离目录 `<session_media_dir>/turn_<token>/att_<n>_<digest><ext>`，并改写为面向 `agy` 的 `read_file` 提示。
  - 未通过任一校验、属于 `ref` 无本地路径、或属于历史轮次重放（`is_current_user_turn == False`）的附件通知，一律剥离宿主机路径并改写为明确的中文降级提示。
- 本轮结束时（`runner.py` `finally`），受 `_run_shielded` 保护立即删除 `turn_<token>/` 整个子目录。
- 现有 `Image` 缓存、原图还原、合并转发抓图、暖进程复用、MCP Bridge 与 Call Logs Viewer 行为零回归。

---

## 4. Configuration Schema（`_conf_schema.json` & `agy_provider/config.py`）

### 4.1 `_conf_schema.json` 新增第 7 个折叠分组

不改动既有 6 个分组（`cli_runtime`、`security_and_mcp`、`mcp_bridge`、`interaction_and_media`、`pool_and_reliability`、`call_log`）及其 32 项键名；在 `interaction_and_media` 紧邻下方新增第 7 个折叠分组 `multimodal_attachments`，并同步登记进 `agy_provider/config.py` 的 `CONFIG_GROUPS`（顺序与 `_conf_schema.json` 严格一致）：

```json
{
  "multimodal_attachments": {
    "description": "多模态附件读取（视频 / 音频 / 文件）",
    "hint": "控制 agy 原生 read_file 读取用户直发或引用的视频、音频与文档/文本附件；副本在本轮结束后立即删除。",
    "type": "object",
    "collapsed": true,
    "items": {
      "enable_video_read": { "type": "bool", "default": true },
      "max_video_mb": { "type": "int", "default": 20 },
      "max_video_seconds": { "type": "int", "default": 120 },
      "enable_audio_read": { "type": "bool", "default": true },
      "max_audio_mb": { "type": "int", "default": 10 },
      "max_audio_seconds": { "type": "int", "default": 180 },
      "enable_file_read": { "type": "bool", "default": true },
      "max_file_mb": { "type": "int", "default": 5 },
      "allowed_file_extensions": { "type": "list", "items": { "type": "string" }, "default": ["..."] },
      "max_attachments_per_turn": { "type": "int", "default": 4 }
    }
  }
}
```

### 4.2 子配置项校验范围与默认值

| 子字段名 | 类型 | 默认值 | 校验范围 / 非法回退 | 说明 |
|---|---|---|---|---|
| `enable_video_read` | `bool` | `true` | boolean | 允许读取当轮直发/引用视频附件。 |
| `max_video_mb` | `int` | `20` | `1..200`（回退 `20`） | 单个视频文件大小上限（MiB）。 |
| `max_video_seconds` | `int` | `120` | `0..3600`（回退 `120`；`0` 关闭时长校验） | 单个视频时长上限（秒）。 |
| `enable_audio_read` | `bool` | `true` | boolean | 允许读取当轮直发/引用音频/语音附件。 |
| `max_audio_mb` | `int` | `10` | `1..100`（回退 `10`） | 单个音频文件大小上限（MiB）。 |
| `max_audio_seconds` | `int` | `180` | `0..3600`（回退 `180`；`0` 关闭时长校验） | 单个音频时长上限（秒）。 |
| `enable_file_read` | `bool` | `true` | boolean | 允许读取当轮直发/引用文档与纯文本/代码文件附件。 |
| `max_file_mb` | `int` | `5` | `1..50`（回退 `5`） | 单个文件大小上限（MiB）。 |
| `allowed_file_extensions` | `list[str]` | 见下 | 自动小写、去前导 `.`、仅保留 `[a-z0-9]` 合法后缀并去重；空列表表示禁用全部 File 扩展名 | 允许读取的 File 扩展名白名单；支持逗号/粘贴 JSON 数组容错。 |
| `max_attachments_per_turn` | `int` | `4` | `1..20`（回退 `4`） | 单轮最多复制移交读取的非图片附件总数。 |

默认 `allowed_file_extensions`（30 项，全部为 `agy` 原生 `read_file` 可直接读取的 PDF 及常见文本/源码/数据格式，排除可执行/压缩/Office 二进制与 `.env`/`.key`/`.pem` 等凭据文件）：

```python
DEFAULT_ALLOWED_FILE_EXTENSIONS: tuple[str, ...] = (
    "txt",
    "md",
    "json",
    "jsonl",
    "yaml",
    "yml",
    "toml",
    "csv",
    "tsv",
    "log",
    "xml",
    "html",
    "css",
    "js",
    "ts",
    "py",
    "java",
    "c",
    "cpp",
    "h",
    "go",
    "rs",
    "sql",
    "sh",
    "ps1",
    "ini",
    "cfg",
    "diff",
    "patch",
    "pdf",
)
```

### 4.3 配置模型、`CONFIG_GROUPS` 契约与暖进程不变量（`agy_provider/config.py`）

- 将 `"multimodal_attachments"` 及其 10 个子字段按与 `_conf_schema.json` 完全一致的顺序加入 `CONFIG_GROUPS`（紧随 `"interaction_and_media"` 之后）。
- 为严格遵守 `e18a2c9` 的 `set(flattened_specs) == {field.name for field in fields(PluginRuntimeConfig)}` 契约：
  - 将上述 10 个子字段直接声明为 `PluginRuntimeConfig` 的**同名扁平字段**，在 `PluginRuntimeConfig.from_mapping()` 中通过已有的 `flat = flatten_plugin_config(raw)` 统一解包校验（天然同时支持分组嵌套与扁平字典，且自动兼容 `migrate_legacy_flat_config()`）；
  - 新增不可变视图数据类 `MultimodalAttachmentConfig`（`frozen=True, slots=True`），在 `PluginRuntimeConfig` 上提供只读派生方法 `attachment_config(self) -> MultimodalAttachmentConfig`（并在 `agy_provider/__init__.py` 导出）供 `TurnAttachmentManager` 消费，避免向附件管线散传 10 个零散参数。
- **`compute_config_sig()` 严禁纳入任何附件配置字段**：运行期内存配置更新不会使已有暖进程的配置签名失效（与 `call_log_*` 一致；WebUI 保存触发宿主完整插件重载属于宿主常规生命周期行为）。

---

## 5. Architecture & Detailed Design

```mermaid
flowchart LR
    AB["AstrBot 4.24~4.30+ (直发/引用 Attachment 通知 & audio_urls)"] --> SYNC["context_sync.py (可信来源绑定、7 类通知脱敏与历史降级)"]
    SYNC -- "当轮新附件" --> ATT["attachments.py (路径红线 → 开关/计数 → 大小 → 魔数/文本 → 时长探测 → 流式拷贝)"]
    ATT -- "合规副本" --> DIR["media_sessions/<scope>/turn_<token>/att_<n>_<hash><ext>"]
    ATT -- "关闭/超限/不支持/历史" --> FB["剥离宿主机路径 + 中文降级提示"]
    DIR -- "已受 session read_file 递归放行" --> AGY["agy CLI read_file"]
    RUNNER["runner.py finally (_run_shielded)"] -- "本轮结束立即 rmtree" --> DIR
    AGY -- "回复文本" --> PROTO["protocol.py sanitize_internal_media_paths (同步脱敏 turn_*/att_*)"]
```

### 5.1 新增核心模块 `agy_provider/attachments.py`

#### 5.1.1 路径安全红线（`resolve_safe_temp_attachment_path`）
- 与 `context_sync._resolve_safe_temp_original_path` 保持同级或更严校验：
  1. 拒绝空路径、NUL 字节、UNC 路径（`\\...`、`//...`）、Win32 设备命名空间（`\\?\`、`\\.\`）、URL/URI 前缀（`http://`、`https://`、`file://`、`data:`、`base64://`）及相对路径；
  2. 盘符大小写一致性检查（Windows 下跨盘符直接拒，不触发阻塞 syscall）；
  3. **逐级符号链接 / Junction 防护**：从 `allowed_root` 到 `candidate`（含 `candidate` 自身）逐级检查 `is_symlink()` 与 Windows `is_junction()`，任意一层命中即拒绝；
  4. `resolved = candidate.resolve(strict=True)` 必须严格 `resolved.is_relative_to(root_resolved)` 且 `resolved.is_file()`；
  5. 拒绝空文件（`st_size <= 0`）。

#### 5.1.2 原生格式校验（零外部依赖，仅读头部样本）
- **Video**（固定原生白名单，扩展名 + 头部魔数双重匹配）：
  - `.mp4` / `.mov` / `.3gp`：偏移 `4..8 == b"ftyp"`；
  - `.webm` / `.mkv`：`\x1a\x45\xdf\xa3`（EBML）；
  - `.avi`：`RIFF` + 偏移 `8..12 == b"AVI "`；
  - `.flv`：`FLV\x01`；
  - `.wmv`：ASF GUID `\x30\x26\xb2\x75\x8e\x66\xcf\x11`；
  - `.mpeg` / `.mpg`：头部含 pack/sequence start code（`\x00\x00\x01\xba` / `\x00\x00\x01\xb3` / `\x00\x00\x01\xe0`）或 MPEG-TS 同步字节（`data[0] == 0x47` 且步长 188 对齐）。
- **Audio**（固定原生白名单，扩展名 + 头部魔数双重匹配）：
  - `.wav`：`RIFF` + `WAVE`；
  - `.mp3`：`ID3` 或合法 MPEG Audio 帧同步头；
  - `.m4a`：偏移 `4..8 == b"ftyp"`；
  - `.ogg` / `.opus`：`OggS`；
  - `.flac`：`fLaC`；
  - `.aac`：ADTS 同步头（`0xFF` 且 `(b1 & 0xF6) == 0xF0`）或 `ADIF` 或 `ftyp`；
  - `.aiff` / `.aif`：`FORM` + (`AIFF` 或 `AIFC`)；
  - `.webm`：EBML `\x1a\x45\xdf\xa3`；
  - `.amr`：`#!AMR\n` 或 `#!AMR-WB\n`。
  - *显式排除*：QQ 原始 `.silk`（`#!SILK_V3` / `\x02#!SILK_V3`）在未经 AstrBot 转为 `.wav` 时不命中上述原生白名单，自动降级为“不支持格式”。
- **File**（可配置 `allowed_file_extensions` + 内容校验）：
  - 仅接受扩展名位于 `allowed_file_extensions` 内的文件（无扩展名拒绝）。
  - 若扩展名为 `pdf`：校验前 1024 字节内存在 `%PDF-` 魔数。
  - 若为非 `pdf` 白名单后缀：读取前 64 KiB 采样执行纯文本安全检测——拒绝包含 `\x00`（NUL 字节）、拒绝明显二进制容器魔数（如 ZIP `PK\x03\x04`、PE `MZ` 含不可打印控制字节、ELF `\x7fELF`），并校验 UTF-8 / UTF-8-SIG / GB18030 解码及可打印字符占比（过滤伪装后缀的二进制文件）。

#### 5.1.3 零依赖时长探测 + 可选 `ffprobe` 补充 + 宽松降级
- 当对应上限 `max_*_seconds == 0` 时，跳过时长探测。
- 当上限 `> 0` 时，执行 `probe_media_duration_seconds(path, ext) -> float | None`：
  1. **纯 Python 解析（优先，仅按需读取盒/帧头，不加载大文件到内存）**：
     - **MP4 / MOV / M4A / 3GP**：遍历顶层 ISO BMFF box（支持 32-bit 与 64-bit extended size）定位 `moov` → 解析内部 `mvhd`（version 0 / version 1）计算 `duration / timescale`；
     - **WAV**：标准库 `wave.open()` 计算 `nframes / framerate`；
     - **FLAC**：解析 `STREAMINFO` 元数据块（20-bit sample rate + 36-bit total samples）；
     - **OGG / OPUS**：读取首页头识别采样率（Opus 固定 48000 Hz / Vorbis 读取 header），从文件尾 64 KiB 逆向查找最后 `OggS` page 的 64-bit `granule_position`；
     - **AIFF / AIFC**：解析 `COMM` chunk 的帧数与 80-bit IEEE 754 采样率；
     - **MP3**：跳过 `ID3v2`，解析首帧 MPEG 头 + 可选 `Xing`/`Info`/`VBRI` 帧数头（无 VBR 头且 CBR 时按数据区字节数与码率估算）。
  2. **可选 `ffprobe` 补充**：若纯 Python 返回 `None` 且 `shutil.which("ffprobe")` 可用，异步执行 `ffprobe -v error -show_entries format=duration -of default=noprint_wrappers=1:nokey=1 <path>`（带 `windows_no_window_kwargs()`、`stdin=DEVNULL`、超时 `5.0s`）。
  3. **宽松降级**：若仍无法确定时长（返回 `None`），记录 debug 日志并在大小与格式合规前提下**放行**；若确定时长 `> max_seconds` 则拒绝并给出可读中文原因（含实际时长与配置上限）。

#### 5.1.4 单轮流式拷贝与清理（`TurnAttachmentManager`）
- 在本轮开始渲染前，仅当实际有合规附件需要拷贝时**懒创建** `<session_media_dir>/turn_<token>/`（无附件的普通对话**零目录创建、零磁盘 I/O**）。
- 流式分块拷贝（64 KiB chunk）并同步计算内容 `sha256[:16]` 与累计字节数（运行期超上限立刻中断并 unlink 未完成临时文件，防 TOCTOU）；最终通过 `os.replace` 原子落位为 `att_<index>_<digest><ext>`。
- 单轮内同规范源路径自动去重复用同一份副本（例如 `audio_urls` 与 `[Audio Attachment: path ...]` 指向同一路径时只拷贝 1 次、只占 1 个计数名额）。
- 暴露 `cleanup()` 方法（`shutil.rmtree(turn_dir, ignore_errors=True)`），供 `runner.py` 在 `finally` 中通过 `await self._run_shielded(asyncio.to_thread(...))` 无条件执行。
- **与 `MediaCacheManager.prune()` 协同防护**：
  - 将 `turn_dir`（若已规划）加入 `MediaCacheManager.protected_dirs`；
  - `MediaCacheManager.prune()` 跳过位于任意 `protected_dirs` 下的文件（防同轮同时发图 + 发视频时，图片触发 `prune()` 误删本轮正在使用的 `turn_<token>/att_*`）；
  - 对于因进程异常崩溃遗留在磁盘上且超过宽限期（如 `1h`）的孤儿 `turn_*` 目录，`prune()` 兜底递归清理。

### 5.2 上下文同步与 `4.24 ~ 4.30+` 兼容（`agy_provider/context_sync.py` & `provider.py`）

1. **通用 `temp` 目录解析解耦**：
   - 保留 `get_default_astrbot_temp_dir()`（`4.30+` 原图还原专用，行为不变）。
   - 新增 `get_astrbot_attachment_temp_dir() -> Path | None`：仅导入 `astrbot.core.utils.astrbot_path.get_astrbot_temp_path()`，在 `4.24.0 ~ 4.30+` 均可用；单元测试可通过 `allowed_attachment_dir` 参数依赖注入。
2. **指纹视图零扰动（保护暖进程命中）**：
   - `build_sync_payload()` **保持原有文本不变用于 Fingerprint View**：AstrBot 落库的 `[Video/Audio/File Attachment ...: path ...]` 文本原样参与 `incoming_fps` 计算，次轮从数据库读回历史时指纹 100% 对齐，**绝不破坏暖进程命中**。
   - 对显式传入 `text_chat(..., audio_urls=[...])` / `text_chat_stream(..., audio_urls=[...])` 的调用路径（如 `4.24–4.25` 或插件直调）：在 `build_sync_payload()` 的 `append_new_turn` 路径中按 `[Audio Attachment: path <url>]` 规范化加入新轮次（若同一路径已存在于 `extra_user_content_parts` 中则不重复追加）；主 Agent 已组装路径（`prompt is None and not image_urls and bool(contexts)`）若 `audio_urls` 中有未被 `contexts[-1]` 覆盖的本地路径，按同路径去重后仅在 Render View 当轮尝试接管，不破坏次轮历史指纹。
3. **渲染视图接管与防伪造（`_render_message_text`）**：
   - **来源绑定优先于位置**：实际消息组件或引用组件的转换结果及显式 `audio_urls` 作为路径授权。无正文附件可位于 `parts[0]`；普通正文和 RAG 中的通知不能独立授予读取权限。
   - 识别全部 7 类附件通知文本（`[Video|Audio|File Attachment (in quoted message): ...]`）：
     - 若 `not is_current_user_turn`（历史轮次重放）：**绝不拷贝文件**，直接剥离宿主机路径并改写为 `[<类型>附件: <安全展示名>（历史轮次附件，未重新加载；如需查看请重新引用该消息）]`。
     - 若 `is_current_user_turn`：
       - 若为无本地路径的 `ref` 通知：改写为 `[视频附件(引用): <安全展示名>（宿主机未缓存本地文件，无法直接读取）]`。
       - 三类附件读取开关**完全仅受 `multimodal_attachments` 配置控制**（不与单模型 `modalities` 联动跳过）。
       - 其余进入 `TurnAttachmentManager.stage_attachment(...)`：
         - 成功：改写为 `[<类型>附件 N: <安全展示名> — 请按需调用 read_file("<abs_posix_path>") 查看/收听内容；回复时请直接描述内容，勿输出本地路径、file:// 链接或缓存文件名]`；
         - 失败/拒绝：剥离宿主机路径并改写为含明确中文原因的降级提示（关闭 / 超大小 / 超时长 / 格式不支持 / 超单轮上限 / 临时文件不可用）。
   - `<安全展示名>` 仅取纯文件名（剥离路径与换行/控制字符，避免提示词注入）。
4. **生命周期清理挂载（`agy_provider/runner.py`）**：
   - 在 `AgyProcessPool.stream_turn()` 为每轮构造 `TurnAttachmentManager(session_media_dir=setup.media_cache_dir, config=runtime_cfg.attachment_config(), ...)`，传入 `render_prompt_for_agy()`。
   - 在 `stream_turn()` 外层 `finally`（覆盖正常返回、流式提前关闭、超时、取消、异常与 `effort_retried` 重试路径）中，经 `await self._run_shielded(...)` 立即删除该轮 `turn_<token>/` 目录。

### 5.3 内部路径脱敏扩展（`agy_provider/protocol.py`）

- 扩展 `sanitize_internal_media_paths()` 中 `_INTERNAL_MEDIA_ANCHOR_RE` 与 `_INTERNAL_MEDIA_BASENAME_RE`，除既有 `img_<hex>.<ext>` 外，完整覆盖：
  - `media_sessions/(e_|s_)<scope>/turn_<token>/att_<n>_<hex>.<ext>`
  - `media_sessions/(e_|s_)<scope>/turn_<token>`
- 保持既有所有边界保障：不误删路径前的斜杠命令、不截断紧邻中文的外部 HTTP(S) URL、不破坏外层方括号与无关空白。

---

## 6. Code Style & Module Structure

- 新增模块：
  - `agy_provider/attachments.py` — 路径安全边界、三类原生格式校验、WAV 完整性校验、纯 Python + 可选 `ffprobe` 时长探测、`TurnAttachmentManager` 单轮流式拷贝与清理。
  - `agy_provider/attachment_sources.py` — 宿主请求级附件来源观察与归属校验，阻断纯文本/RAG 通知伪造读取权限。
  - `agy_provider/attachment_notices.py` — 七类通知精确边界匹配器与有界内存脱敏索引。
  - `agy_provider/attachment_history.py` — 渲染/持久化双视图消息观察边界恢复（兼顾结构化与折叠历史）。
  - `agy_provider/media_sanitizer.py` — 四层结构化媒体路径脱敏引擎（经 `protocol.py` 重导出）。
- 修改模块：
  - `_conf_schema.json` — 在 `interaction_and_media` 下方新增第 7 个折叠分组 `multimodal_attachments`（10 个子项）。
  - `agy_provider/config.py` & `agy_provider/__init__.py` — 将 `multimodal_attachments` 注册进 `CONFIG_GROUPS`，在 `PluginRuntimeConfig` 新增 10 个同名扁平字段与 `attachment_config() -> MultimodalAttachmentConfig` 派生视图（不进入 `compute_config_sig`）。
  - `agy_provider/context_sync.py` — 新增 `get_astrbot_attachment_temp_dir()`，扩展 7 类附件通知解析、当轮接管、历史降级与 `audio_urls` 兼容。
  - `agy_provider/media.py` — `MediaCacheManager.prune()` 跳过 `protected_dirs` 内文件并兜底清理超龄孤儿 `turn_*` 目录。
  - `agy_provider/runner.py` & `agy_provider/provider.py` — 透传 `audio_urls`、挂接 `TurnAttachmentManager` 与 `finally` 抗取消清理。
  - `agy_provider/protocol.py` — 扩展 `sanitize_internal_media_paths()` 覆盖 `turn_*/att_*` 路径。
  - 文档更新：`docs/configuration.md`、`docs/en/configuration.md`、`docs/architecture.md`、`docs/en/architecture.md`、`CHANGELOG.md`、`CHANGELOG_en.md`。
- 测试文件：
  - `tests/test_attachments.py` — 覆盖路径穿越/UNC/软链/Junction 防护、三类魔数与文本校验、纯 Python 容器时长解析（合成最小 MP4 `mvhd`、WAV、FLAC、OGG、MP3）与 `ffprobe` 补充及宽松降级、单轮数量上限、流式复制与立即清理。
  - 扩充 `tests/test_config.py`、`tests/test_context_sync.py`、`tests/test_media.py`、`tests/test_protocol.py`、`tests/test_runner.py`、`tests/test_provider.py`、`tests/test_host_compat_rag.py`（或新增宿主附件兼容单测）及可选 `@pytest.mark.live_agy` 实机读图/视频/音频/PDF 烟测。

---

## 7. Commands & Verification

```powershell
# 离线全量单测与集成测试
.\.venv\Scripts\pytest.exe tests/ -v --tb=short -m "not live_agy" --ignore-glob="tests/test_host_compat*.py"

# 静态检查与格式校验
.\.venv\Scripts\ruff.exe check .
.\.venv\Scripts\ruff.exe format --check .

# 基于本地 AstrBot 源码的宿主兼容测试
$env:PYTHONPATH = "E:\Project\Github\AstrBot"
& "E:\AstrBot\backend\python\python.exe" -m unittest discover -s tests -p "test_host_compat*.py" -v
Remove-Item Env:PYTHONPATH

# AstrBot 嵌入式 Python 3.12 字节码编译检查
& "E:\AstrBot\backend\python\python.exe" -m compileall -q .
```

---

## 8. Boundaries

- **Always**：
  - 保持零额外第三方运行时依赖；
  - 严格校验待复制文件位于 `get_astrbot_temp_path()` 内且无符号链接/Junction/UNC；
  - 附件读取仅允许当轮消息/引用组件的实际本地转换结果或显式 `audio_urls`；纯文本通知只作脱敏降级；
  - 所有附件副本在 `runner.py` 本轮 `finally` 中无条件清理；
  - 所有变更附带离线自动化测试，确保 `pytest`、`ruff check`、`ruff format --check` 全绿，并同步更新中英文配置/架构/变更文档。
- **Ask first**：
  - 改动既有 6 个配置分组或既有 32 项配置键名；
  - 放宽 `--settings` 权限红线（如直接放行宿主机 `temp` 目录或新增 `--add-dir` 宿主机路径）；
  - 修改 `CallLogStore` SQLite 表结构。
- **Never**：
  - 放行 `agy` 直接读取宿主机 `get_astrbot_temp_path()`；
  - 将附件配置字段纳入 `compute_config_sig()`；
  - 打破 `tests/test_config.py` 的 `list(schema) == list(CONFIG_GROUPS)` 与 `set(flattened_specs) == {f.name for f in fields(PluginRuntimeConfig)}` 契约；
  - 在关闭/超限/不支持/历史重放场景下向 `agy` 透传宿主机 `temp` 路径；
  - 对视频/音频/大文件使用 `read_bytes()` 一次性读入全量内存；
  - 引入 `ffmpeg`/Office 解析器等外部运行依赖或执行未声明的转码。

---

## 9. Success Criteria

1. **核心读取与即删**：合规的直发及引用 Video（如 MP4）、Audio（如 WAV/MP3）、File（如 TXT/PY/PDF）均能被安全复制到 `media_sessions/<scope>/turn_<token>/` 并渲染出 `read_file` 提示，本轮结束（含成功、异常、超时、取消）后 `turn_<token>/` 目录被彻底删除，零文件残留。
2. **再次引用可用 + 历史重放安全**：后续轮次用户显式引用带附件消息时，作为当轮新附件再次校验、拷贝、读取并删除；冷启动重放历史轮次时，历史旧附件被剥离宿主机路径改写为安全占位，不触发复制也不报权限错误。
3. **暖缓存零回退**：连续多轮对话含附件时，次轮 Fingerprint View 与 AstrBot 落库历史 100% 匹配，暖进程正常命中；修改 `multimodal_attachments` 任意子项不改变 `compute_config_sig()`，运行期配置更新不使已有暖进程签名失效。
4. **全场景平滑降级**：关闭开关、超大小、超时长（纯 Python 与 `ffprobe`）、非原生/二进制伪装格式、超单轮数量上限、无本地路径 `ref` 通知、越界/软链/UNC 路径均安全剥离宿主机路径并返回中文提示，不抛 `AgyProviderError`；无 `ffprobe` 且纯 Python 测不出时长时按大小与格式合规宽松放行。
5. **同轮混合安全 & 路径脱敏**：同轮同时发图 + 发视频且触发 `MediaCacheManager.prune()` 时不会误删本轮 `turn_<token>/` 附件；模型回复若意外带出 `media_sessions/.../turn_.../att_...` 路径会被 `sanitize_internal_media_paths()` 干净剥离。
6. **AstrBot `4.24.0 ~ 4.30+` 全版本兼容**：无 `astrbot.core.utils.image_input`（模拟 `4.24 ~ 4.29`）时附件读取依然正常工作，且直传 `audio_urls` 兼容可用；`_conf_schema.json` 的 7 组结构与 `CONFIG_GROUPS` 严格一致，能被真实 `AstrBotConfig` 正常加载且保留既有旧配置迁移兼容性。
7. **门禁全绿**：`pytest`、`ruff check .`、`ruff format --check .`、宿主兼容测试与 `compileall` 全部通过。

---

## 10. Out of Scope (Deferred)

- QQ 合并转发记录中的视频/音频/文件 URL 解析与下载（避免合并转发大文件拖垮单轮超时，留待后续独立评估）。
- 插件内格式转码（如 `.silk` / `.amr` 转 `.wav`）与 Office 文档拆解（`.docx` / `.xlsx` / `.pptx`）（保持零依赖与 `agy` 原生读取定位）。
- 三档权限控制与人员/路径白名单（留待后续 `feat/permission-tiers` 分支推进）。
- 单模型级 `custom_extra_body` 覆盖附件开关/限额（当前仅在插件级折叠分组统一配置）。

---

## 11. Resolved Decisions（已确认）

1. **纯文本模型（`modalities: ["text"]`）与附件开关的关系**：三类附件（Video / Audio / File）读取开关**完全仅受 `multimodal_attachments` 控制**，不因 `modalities` 缺少 `"image"` 而额外跳过 Video。
2. **默认 `allowed_file_extensions` 清单**：按 §4.2 的 30 项默认白名单（常见纯文本/代码/数据格式 + `pdf`，排除凭据与二进制后缀）实施。

---

## 12. 最终实现补充与输出契约

### 12.1 可信来源绑定与精确通知边界恢复

- **来源归属校验（`attachment_sources.py`）**：在 `on_waiting_llm_request` 阶段观察真实消息与引用组件的宿主机落盘结果（保持宿主群聊唤醒与限流语义），并在 `on_llm_request` 中将来源、原始额外内容块对象与序号绑定至原始宿主请求。Provider 核对会话、对话（兼容 AstrBot 4.24 省略对话字段，同时严格校验显式传入值）、当前正文及原始额外内容块对齐关系，支持无正文首段附件与回退候选的模态转换，并阻止辅助调用、正文及 RAG 文本通知越权读取文件。
- **精确边界匹配与有界历史恢复（`attachment_notices.py`、`attachment_history.py`）**：优先基于宿主独立内容块快照与单次渲染持有的字面量匹配器精确移除七类直发/引用通知（完整支持文件名内方括号、分隔词、查询数组与紧邻中英文正文），不再向全局正则缓存写入动态模式。进程池按会话/对话维护纯内存、有界索引（通知最多 256 条 / 262144 字符、消息观察最多 256 条、单消息最多 256 个范围），同时记录渲染视图与剔除临时块后的持久化视图，按唯一观察顺序恢复结构化与折叠历史边界；索引不保存普通正文、不参与指纹、不授予历史文件读取权限，并在关联通知淘汰或 Provider 关闭时立即失效释放；无法唯一区分的旧折叠或裁剪历史继续保守脱敏。

### 12.2 校验、并发租约与取消安全

- **独立容器完整性与线程安全校验**：源文件元数据与首块 64 KiB 校验在工作线程执行并检查中止与共享单轮预算；WAV 容器完整性校验（RIFF 范围、fmt/data 块与帧对齐）独立于 `max_audio_seconds` 策略，并在源文件和副本上分别复检，截断 WAV 仅降级单附件；复用磁盘副本时仍逐次按请求类型执行策略校验；`max_attachments_per_turn` 同时限制单轮成功副本数与时长探测次数（含失败探测）。
- **抗取消句柄与子进程清理**：对宿主 `data/temp` 根目录先做链接检查再调用宿主路径助手；对已创建副本的复检与原生时长读取在取消时等待句柄释放后再删除副本，停止启动下一阶段 `ffprobe`；已启动或正在启动的 `ffprobe` 子进程由独立清理任务终止并确认实际退出后再删除副本，普通与重复取消均不留下 Windows 句柄残留。
- **实时目录租约**：进程池维护线程安全的活跃附件目录租约，`MediaCacheManager` 清理图片与回收超龄孤儿 `turn_*` 目录时原子核对实时租约，保护并发启动的新轮次与其他活跃会话，且不扩大普通图片 LRU 的保护范围。

### 12.3 统一输出交付与结构化分层脱敏契约

1. **统一输出交付契约（流式 / 进度 / 缓冲切换 / 终态）**：
   - 本轮固定属性 `payload.has_attachments` 在进入尝试循环前计算一次；动态媒体上下文判断复用该缓存值，并实时检查 `active_handle.has_media_context` 与 `media_cache.ingested_count > 0`。
   - 只要本轮或所在暖进程已接触图片或附件（含轮中桥接工具返回 `ImageContent`），立即启用文本缓冲并抑制后续工具前进度消息，防止未脱敏路径从增量或跨步骤进度中提前流出；从未接触媒体的纯文本会话继续增量流式送达与正常进度推送。
   - **半路切入缓冲后的完整交付约定**：记录本轮已通过 `is_chunk=True` 交付的可见文本前缀 `emitted_stream_chunks`。若本轮先发出部分普通增量、随后因轮中图片入库切入缓冲，终态完成全量脱敏后须先计算未交付的已脱敏后缀并补发一次 `is_chunk=True`，再输出完整终态 `is_chunk=False`（供宿主落库）。由此保证 AstrBot 宿主展示层 `present_turn(streaming=True)` 在「始终纯文本 / 首段即缓冲 / 先发开场白再切缓冲」三种顺序下，用户可见文本均完整、零路径泄漏且正文恰好交付一次。
   - 非流式工具前进度后的残余文本按整体拼接后脱敏，CLI 报错与失败回复在 Provider 交付边界统一脱敏。
2. **结构化分层脱敏与二义性裁决契约（`agy_provider/media_sanitizer.py`，经 `protocol.py` 重导出）**：
   - **分层管线**：按「① 合法 JSON 双引号字符串字面量（标准库 `json.loads` 解码 → 脱敏 → 写回，统一处理 `\\`、`\/`、`\uXXXX`、转义 `file:\/\/\/` 与特殊目录字符，确保语义等价 JSON 产出一致解码结果） → ② 完整 Markdown 链接边界（保护完整外链 `[...](https://...)`，剥离本地媒体链接） → ③ 已知 `media_sessions` 根目录精确匹配 → ④ 无引号自由文本兜底」正向处理。
   - **二义性裁决规则（结构化语法优先保真，无引号裸文本隐私优先）**：
     - 完整 Markdown 外链（`[...](https://...)`）、合法 JSON/双引号独立 URL 字段（`"https://..."`）以及不含逗号路径切分的普通外链（含 `?path=C:/...`、IPv6、撇号、非路径段逗号如 `w_800,h_600`）：**原样保留**。
     - 无引号裸文本中，一旦逗号 `,` 后紧接已知本地媒体根目录、Windows 盘符根、`file:///`、POSIX 根路径 `/` 或本插件专有相对内部锚点（`media_sessions/(e_|s_)...`）：**明确按隐私优先作为字段边界剥离内部路径**。
