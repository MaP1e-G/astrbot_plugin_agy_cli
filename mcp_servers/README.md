# V1-B Local stdio MCP Servers (`mcp_servers/`)

本目录包含两个**零额外第三方依赖**的本地 `stdio` MCP Server（直接运行于 AstrBot 内置 Python 3.12 环境，兼容 `mcp 1.x` 与 `mcp 2.x`），通过工作区 `.agents/mcp_config.json` 与插件配置 `enabled_mcp_servers` 热挂接入 `agy`，无需修改 V1-A 核心 Provider 代码。

- **`google_lens_server.py`**：暴露 `search_image_by_lens(image_ref, search_type="all", language="zh-cn", max_results=5)`。运行期优先按 `agy` 子进程自动注入的每会话隔离目录 `AGY_MEDIA_SESSION_DIR`（由 `agy_provider` 为每个会话独立分配并写入 `--add-dir` / `--settings`）校验本地图片边界，未设置时回退到 `AGY_MEDIA_CACHE_DIR`；自动通过 Pillow 将 `> 500 KB` 或非 JPEG/PNG/WebP 栅格图压缩转码为 `<= 500 KB` JPEG（拒绝 SVG 等无法解码格式且不发起上传），通过 `SERPAPI_API_KEYS` 多 Key 轮换调用 SerpAPI。
- **`memewiki_server.py`**：暴露 `query_meme(term, limit=5)`。优先使用短连接只读 SQLite（`?mode=ro` 并在 `finally` 立即 `close()`，避免 Windows `WinError 32` 文件锁）查询本地 `MEMEWIKI_DB_PATH`；未命中或未配置本地库时自动降级查询 `https://cnmeme.wiki/api/v1/public/memes`（总超时 `3.0s`）。

---

## 1. 脱敏工作区配置模板（`<workspace_dir>/.agents/mcp_config.json`）

将以下模板写入插件隔离工作区下的 `.agents/mcp_config.json`（请替换为实际路径，**严禁将真实 SerpAPI Key 提交至 git 仓库**）：

### Windows（AstrBot Desktop 内置 Python 3.12，推荐 `pythonw.exe` 防弹黑框）

> Windows 下 `agy` 以无控制台窗口模式运行时，若 MCP 配置使用 `python.exe`，每次冷启动或恢复会话都会弹出命令行黑框；改用同目录下的 **`pythonw.exe`** 可在保持 stdio 管道完全可用的同时彻底消除弹窗。

```json
{
  "mcpServers": {
    "google_lens": {
      "command": "<ASTRBOT_DIR>\\backend\\python\\pythonw.exe",
      "args": [
        "<PLUGIN_DIR>\\mcp_servers\\google_lens_server.py"
      ],
      "env": {
        "AGY_MEDIA_CACHE_DIR": "<YOUR_WORKSPACE_DIR>\\.media_cache",
        "SERPAPI_API_KEYS": "<YOUR_SERPAPI_KEY_1>,<YOUR_SERPAPI_KEY_2>"
      }
    },
    "memewiki": {
      "command": "<ASTRBOT_DIR>\\backend\\python\\pythonw.exe",
      "args": [
        "<PLUGIN_DIR>\\mcp_servers\\memewiki_server.py"
      ],
      "env": {
        "MEMEWIKI_DB_PATH": "<ASTRBOT_DATA_DIR>\\plugin_data\\astrbot_plugin_memewiki\\memes.db"
      }
    }
  }
}
```

### Linux / macOS

将 `"command"` 改为对应 AstrBot / 系统虚拟环境下的 `"python3"`，`"args"` 改为对应绝对路径（其余环境变量语义一致）：

```json
{
  "mcpServers": {
    "google_lens": {
      "command": "python3",
      "args": ["/path/to/astrbot_plugin_agy_cli/mcp_servers/google_lens_server.py"],
      "env": {
        "AGY_MEDIA_CACHE_DIR": "/path/to/workspace/.media_cache",
        "SERPAPI_API_KEYS": "<YOUR_SERPAPI_KEY_1>"
      }
    },
    "memewiki": {
      "command": "python3",
      "args": ["/path/to/astrbot_plugin_agy_cli/mcp_servers/memewiki_server.py"],
      "env": {
        "MEMEWIKI_DB_PATH": "/path/to/astrbot/data/plugin_data/astrbot_plugin_memewiki/memes.db"
      }
    }
  }
}
```

> **开启 AstrBot Bridge 时的配置快照与密钥隔离**：
> - **含非空 `env` 的本地 stdio MCP**：在托管 `workspace_bridges` 快照中会改用 `native_stdio_launcher.py` 引用上述原始配置，不再把 `command` / `args` / `env` 中的密钥复制到快照里。每个服务器启动时只读取并注入自己的配置（例如 Google Lens 的 `SERPAPI_API_KEYS` 不会注入 MemeWiki），密钥轮换后下一轮会按配置摘要自动重建进程。
> - **其余类型**：无 `env`、空或 `null` `env` 的本地 stdio，以及远程 MCP，仍保留 CLI 原生启动方式，其配置（包括直接写在 `command`/`args` 或远程配置里的凭据）依然会写入快照。
> - **旧快照清理与迁移**：插件启动时会立即退休含 `astrbot_bridge` 且仍直接复制非空 stdio `env` 的旧托管快照（不依赖旧 Python/插件路径或目录内容摘要；活跃引用会在释放后清理，符号链接/Junction 目录除外）。常规 TTL 清理则按托管目录的修改时间回收，包含其中的媒体及其他文件。

> **环境变量说明**：
> - `AGY_MEDIA_SESSION_DIR`（运行期自动注入，**勿在 `.agents/mcp_config.json` 中硬编码**）：`agy_provider` 为每个会话在 `<plugin_data_dir>/media_sessions/<scope>/` 下创建的独立图片缓存目录；`google_lens_server.py` 会优先以此作为唯一可读边界，避免不同群聊/私聊跨会话读取图片。
> - `AGY_MEDIA_CACHE_DIR`（可选兜底）：仅在脱离 `agy_provider` 独立调试 `google_lens_server.py` 且未设置 `AGY_MEDIA_SESSION_DIR` 时生效，锁定允许读取的根目录绝对路径（防止 `..` 或绝对路径越界）。
> - `SERPAPI_API_KEYS`：逗号分隔的 SerpAPI Key（支持多 Key 遇限流/耗尽自动轮换）；未配置时返回 `{"ok": false, "error_code": "missing_api_key"}`。
> - `MEMEWIKI_DB_PATH`（可选）：本地 `memes.db` 绝对路径；未配置或文件不存在时自动降级请求 `cnmeme.wiki` 公开 API。

---

## 2. AstrBot 插件配置白名单切换（`enabled_mcp_servers`）

在 AstrBot WebUI 插件配置中调整 `enabled_mcp_servers` 列表即可控制**全局默认**权限放行（在列表框中逐项输入纯服务器名，**无需中括号或引号**；保存配置触发热重载后立即生效，未入白名单的服务器会被 `--settings` 写入 `mcp(<id>/*)` 拒绝或 `mcp(*)` 全体拦截）。单个模型也可通过自身 `custom_extra_body.enabled_mcp_servers` 覆盖该全局默认值：

- **默认安全态（未配置单模型覆盖时全部禁用）**：留空
- **仅启用热梗词典**：添加 `memewiki`
- **同时启用识图与热梗**：分别添加 `google_lens`、`memewiki`

---

## 3. AstrBot Desktop Windows Junction 挂载与联调验证

1. 在管理员或具备权限的终端为 AstrBot Desktop 插件目录创建 Junction 挂载（目标目录需预先不存在）：

   ```powershell
   mklink /J "%USERPROFILE%\.astrbot\data\plugins\astrbot_plugin_agy_cli" "<PATH_TO_REPO>\astrbot_plugin_agy_cli"
   ```

2. 在 WebUI 启用插件并添加 `agy_cli_chat_completion` 服务商，保存包含上述白名单的插件配置。
3. 由管理员向 Bot 发送 `/agy status` 核对：
   - 受管 Provider 列表与运行期 `modalities` 正常（仅 `["text", "image"]` 或子集）；
   - `enabled_mcp_servers` 显示当前已放行列表（如 `['memewiki', 'google_lens']`）；
   - 熔断器状态正常，暖进程池计数随对话更新。

---

## 4. 回滚与排错步骤

- **快速禁用全部 MCP（无需改 `.agents/mcp_config.json`）**：在 AstrBot 插件配置中将全局 `enabled_mcp_servers` 改回 `[]` 并保存，同时检查并清除各单模型 `custom_extra_body.enabled_mcp_servers` 中的非空覆盖（可发送 `/agy status` 核对各受管实例是否仍带有 `mcp=...` 覆盖）；`/agy reset` 仅用于立即关闭现有暖进程并触发按新配置重建，不会清除单模型配置里的非空覆盖。
- **卸载插件热挂载**：在 AstrBot Desktop 禁用插件后执行 `rmdir "%USERPROFILE%\.astrbot\data\plugins\astrbot_plugin_agy_cli"`（仅移除 Junction 链接，不删除源仓库代码）。
- **常见排错**：
  - `path_denied` / `file_not_found`：确认传给 `google_lens` 的文件名（如 `img_xxx.png`）来自当前会话附图提示且位于本会话的 `AGY_MEDIA_SESSION_DIR`（或独立调试时的 `AGY_MEDIA_CACHE_DIR`）内，不得包含 `..`、跨会话路径或共享 `.media_cache` 路径。
  - `missing_api_key` / `quota_exhausted`：检查 `SERPAPI_API_KEYS` 是否正确写入 `.agents/mcp_config.json` 的 `env` 段或额度是否耗尽。
  - 脏工作区拒启报错：确保 `<workspace_dir>` 根目录仅存在 `.media_cache` 与 `.agents` 两个目录，不要将其他文件直接放入工作区根目录。
  - SQLite 词库更新失败：确认未手工使用第三方客户端长驻锁定 `memes.db`；`memewiki_server.py` 每次查询均以 `?mode=ro` 短连接打开并在 `finally` 关闭，不会阻止原插件每日同步替换。
