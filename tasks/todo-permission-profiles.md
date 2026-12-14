# Todo · AGY CLI 会话权限策略

[规格与验收矩阵](../SPEC-permission-profiles.md) · [依赖和实施计划](plan-permission-profiles.md)

2026-12-13 开始 G1 验证。基线 `v1.2.0`（`732817f`）。拟新增的文件名可随落地调整。每项完成时附测试命令、运行环境和结果。没有真实证据的功能不能勾选为通过。

**目标版本 v1.3.0**　下方 G1–G6 是原始计划，保留未按原计划逐项执行的复选框。实际覆盖范围以文末的验收矩阵、复验和发布前复核记录为准。

**现有基线**　设计阶段已执行规格 §9 第一条离线 pytest 命令，900 passed，5 deselected。排除真实 agy 和宿主兼容套件。此结果不覆盖下列新能力。

## G1 · 先确认能执行哪些限制

> 此处保留初测结果。后续确认采用方案 B，当前支持范围和剩余联调项以文末复验记录及[规格 §6.2](../SPEC-permission-profiles.md)为准。

### 01　原生搜索验证　S · 无前置 · A05

- [x] 在 `tests/test_live_agy_security.py` 同类隔离环境新增 `tests/test_live_agy_permissions.py`，显式标记 `live_agy`。记录版本、工作区、agent、`search_web` 实际事件和失败表现。避免真实群消息，使用合成请求。
- [ ] 比较允许、禁止、Hook 缺失或失败。覆盖网页与搜索组合、暖复用、并行不同策略、原工作区、无 MCP 和 Bridge 工作区。保留执行证据，区分未调用、已调用被拒绝和无法观测。
- [ ] 验证仅在实施阶段显式运行 `.\.venv\Scripts\python.exe -m pytest tests/test_live_agy_permissions.py -m live_agy -v --tb=short`。无证据或失败时将该组合标为不支持，记录替代路线待评审。

### 02　宿主能力探针　M · 无前置 · A03、A12

- [x] 以现有 `tests/test_host_compat_bridge_group.py` 和 `tests/test_host_compat_plugin.py` 为参照，增加 `tests/test_host_compat_permission_source.py` 与页面探针。真实调度器、假执行器，两群并发，捕获图说和压缩的来源及生命周期。
- [ ] 记录 4.30.3 和可取得的旧版宿主的配置管理器、作用域、工具标识、页面 SDK、鉴权、卸载行为。标明哪些是模拟覆盖。验证禁图时图说不会写入虚假描述。
- [ ] 验证使用规格 §9 宿主命令，将匹配模式缩为 `test_host_compat_permission*.py`。缺少新 API 也应能加载基础 Provider。

### 03　纯规则模型　M · 无前置 · A01、A02

- [x] 新建 `agy_provider/permissions.py`、`tests/test_permissions.py`，沿用 `config.py` 的有效配置解析。实现 16 项规则、三模板、空白入口、绑定和兜底选择。模型、策略及输入对象均不可被原地修改。
- [x] 表驱动断言布尔、交集、空数组、扩展名、空值、边界、零时长、乱序、冲突 ID、重复键和未知字段。对各能力逐项断言「最终权限不超过输入上限」。
- [x] 验证 `.\.venv\Scripts\python.exe -m pytest -q tests/test_permissions.py tests/test_config.py`。

**检查点 G1**　记录实际支持矩阵和未决项。可先推进独立的离线规则验证。未核验能力不进入正式可用列表。

### 2026-12-13 · G1 验证记录

Windows，`agy 1.5.30`，`gemini-4-neon-low`，默认主 Agent。隔离目录，公开合成查询。分组运行 01 的 pytest 命令，加 `-s` 查看脱敏结果。这里只核验工具状态，未对网络流量做独立测量。

| 工作区和设置 | 观察结果 | 结论 |
| --- | --- | --- |
| 基础工作区，网页读取关闭，Hook 返回 allow | Hook 有记录，搜索 ACTIVE → DONE | 关闭网页读取不等于禁止搜索 |
| 同上，Hook 返回 deny | 搜索 ACTIVE → ERROR，包含拒绝标记，整轮 SUCCESS | 正常 Hook 能拒绝，仍需区分工具状态和整轮状态 |
| 同上，Hook 已启动但退出码为 1 | 搜索 ACTIVE → DONE | 异常退出会放行，无法做唯一的禁搜保障 |
| 同上，无 Hook，单独设置 `permissions.deny` 中的 `search_web(*)` | 搜索 ACTIVE → DONE | 该版本实测不支持此规则 |
| Bridge 快照目录 deny 与无 MCP 目录 allow 并发，网页读取开启，各自同进程连续两轮 | 前者每轮有带标记的 ERROR，后者每轮 DONE，四轮均 SUCCESS | 验证工作区隔离与多轮行为，未调用真实 Bridge 业务工具 |

异常退出组初测按强制拒绝断言失败。探针将失败组与单独 deny 规则组实际出现 DONE 的情形报告为 XFAIL，代表已知不支持。没有调用、没有终态或缺失应有的 Hook 记录不算通过。未覆盖自定义 Agent、Hook 超时和其他 CLI 版本。A05 仍未通过，禁止将单一 Hook 作为强制禁搜方案。

候选替代方案为隔离工作区中的专用主 Agent，使用显式工具白名单。需要验证 CLI 实际可见工具、原生 MCP、Bridge、图片、启动失败回退及与现有 `--agent` 的冲突。未确认前不替换用户自定义 Agent，不以模型口头声称无法搜索作为证据。参考 [Hook 输入输出约定](https://antigravity.google/docs/hooks/) 和 [自定义 Agent 配置](https://antigravity.google/docs/subagents/)。

AstrBot 4.30.3 的 02 定向宿主测试 3 项通过。真实调度器、图说与压缩路径配合模拟 Provider 和配置管理器。两群并发的活动来源各自一致，父任务结束后继承对象仍在但已失效。另验证图说会直接采用错误响应的文本，以及 Dashboard 分发适配器的身份传递和同路由替换。尚未验证登录授权、禁图后的短路集成、旧版宿主和卸载。03 定向测试含原配置共 79 项通过，规则模块暂未接入实际 Provider。

本轮全量回归按规格 §9 执行。离线 pytest 943 passed，10 deselected（含新增的 5 个真实 CLI 用例）。AstrBot 4.30.3 宿主 unittest 44 项通过。Ruff 检查和格式检查通过。真实 CLI 按上表分组记录，未将已知不支持的两种情况计为通过。

### 2026-12-13 · 方案 B 专用主 Agent 试验

**结论**　在当前 CLI 和模型上，主 Agent 的工具名单可以改变搜索行为，保留显式允许的图片读取，且能与现有 MCP 权限配合。排除搜索后观察到的是没有工具调用，未取得独立的拒绝事件或有效工具清单。A05 的强制禁搜条件仍未满足，暂未接入 Provider。

**复测**　Windows，`agy 1.5.30`，`gemini-4-neon-low`，无搜索 Hook。使用临时工作区的 `.agents/agents/<name>.md`，指定 `mainAgent: true` 和 `subagent: false`，通过 `--agent` 选择。测试向同一个 `stream-json` 进程逐轮写入，等待上一轮终态后才开始下一轮。显式运行下列命令会使用真实模型和公开搜索。

```powershell
.\.venv\Scripts\python.exe -m pytest -m live_agy tests/test_live_agy_agent.py -vs --tb=short
```

| 探针 | 可观察结果 |
| --- | --- |
| `tools: []` | 对测试图和下一轮搜索均无工具步骤，两个请求都正常结束 |
| `tools: [read_file]` | `read_file` 完成并正确识别绿色测试图，下一轮相同搜索请求无工具步骤 |
| `tools: [read_file, search_web]` | 读图和搜索分别得到 DONE，作为正对照 |
| 指定不存在的 Agent | ERROR，进程非零退出，未执行工具。没有观察到自动改用默认 Agent |
| 默认 Agent、仅 read_file、空名单，settings 允许两项 MCP | 三组都从本地原生服务和 Bridge 拿回各自的随机标记。两组自定义 Agent 的后续搜索均无工具步骤 |
| 空名单，settings 拒绝 `mcp(*)`，保留测试服务以验证拒绝 | 观察到 `call_mcp_tool` ERROR，两端均未执行，回复未包含测试标记 |

上表共 8 项，按组运行通过。Bridge 组使用生产的工作区生成器、适配器、回环服务和临时授权，执行器替换成无业务副作用的标记工具。原生服务仅支持测试所需的 stdio 请求。初次尝试因虚拟环境 MCP 2.x 缺少 FastMCP 失败，改用标准库夹具后已重测。测试验证同进程多轮，尚未验证正式暖池在配置切换时的行为。

**额外隔离观察**（未纳入上述 8 项）

- 基础工作区中，默认、空名单、只读、读图加搜索的 `init.tools` 均列出 60 项，含 `search_web`。不能用此字段核验工具是否被剔除。可用 `init.agent` 核对选中了哪个 Agent。模型自述没有工具也不算拦截证据。
- 单独指定缺失的名称会失败。两个有效 `--agent` 交换顺序后，成功的初始化均选最后一个，无法叠加。不能覆盖用户配置。基础目录的 Agent 未被生成的 Bridge 或无 MCP 目录自动发现。测试显式写入各自隔离的最终目录。正式实现需要将 Agent 文件纳入工作区生成和进程兼容条件，不在共享快照上原地写入。
- 在 Agent 的 tools 里填写 `call_mcp_tool` 或 `read_url` 均观察到工具注册表报错。前者可通过现有 MCP 设置独立控制。`read_url_content` 能启动，但开启网页读取后，默认 Agent 和自定义 Agent 对公开页面均未产生读取步骤，网页兼容性未证实。不能将 settings 的动作名直接当作 Agent 工具名。
- 按下文的产品决定，后续以内部 Agent 为候选方案。保留现有 settings、Bridge 执行鉴权和媒体入口限制。需要强制禁搜而无可靠执行路径时，沿用规格 §6.2。

### 2026-12-13 · 移除用户侧 Agent 选择（A01）

- [x] 从全局 schema 和运行配置移除 `agent`。迁移清理旧的平铺与分组键，保留七组共 41 项配置。忽略单模型 `custom_extra_body.agent`，不改写宿主的模型配置。对非空旧值提供加载告警，不记录 Agent 名称。
- [x] 验证旧字段无法传入 CLI，思考强度等其他覆盖项仍生效。底层参数构造与暖进程签名保留 Agent 字段，供插件内部使用。中英文说明列出升级影响。
- [x] 规格 §9 的离线 pytest 948 项通过，18 项真实 CLI 测试未选中。AstrBot 4.30.3 宿主 unittest 44 项通过。Ruff 和 Git 差异检查通过。此次未启用内部 Agent，A05 仍待验证。

## G2 · 请求能否读到正确版本

### 04　可靠保存和恢复　M · 依赖 03 · A08、A10

- [x] 新建 `agy_provider/permission_store.py`、`tests/test_permission_store.py`，复用 `security.atomic_write_bytes`。校验完整草稿、并发修订、原子发布和提交标记。存储与权限判定解耦。
- [ ] 临时目录中模拟首装、主动清空、主文件丢失、旧备份、未知版本、磁盘失败、取消、提交点前后崩溃和修复。故障时不能获得比已知有效状态更宽的能力。
- [x] 验证 `.\.venv\Scripts\python.exe -m pytest -q tests/test_permission_store.py`。核对每个故障点的内存版本、磁盘版本和重启版本。

### 05　绑定来源和请求快照　M · 依赖 02、03、04 · A01、A03、A08

- [x] 在 `main.py` 管理共享实例及生命周期，新增 `agy_provider/permission_source.py`。在 `provider.py` 和 `runner.py` 统一捕获来源及决策。连接测试只走内部路径。保留无状态、进度和 Bridge 绑定契约。
- [ ] 在 `tests/test_permission_source.py` 核验主动回复、事件过期、来源冲突、裸 ID、随机 UUID、压缩、第三方直调、无来源以及两个 Provider 并发。流式与非流式保持一致，保存前后不同请求不串版本。
- [x] 验证 `.\.venv\Scripts\python.exe -m pytest -q tests/test_permission_source.py tests/test_provider.py tests/test_runner.py`，并复跑 02。

**检查点 G2**　用临时文件和假执行器走通「写入 → 读取 → 两个会话 → 更新 → 重启」。对照无策略基线。实际强制执行尚未完成。

## G3 · 实际请求受哪些限制

### 06　网页和搜索　M · 依赖 01、05 · A05、A10

- [x] 在 `security.py`、`runner.py` 与 `search_guard.py` 接入内部主 Agent、Hook、隔离工作区和发送前检查。仅开放通过验证的组合。
- [x] 验证 `.\.venv\Scripts\python.exe -m pytest -q tests/test_security.py tests/test_permission_search.py`。断言未验证路径不写入 CLI，对照 01 的实际事件。

### 07　原生 MCP 和 Bridge　M · 依赖 05 · A02、A04

- [x] 核对 `runner.py`、`security.py`、`bridge_service.py`、`bridge_executor.py` 的工作区、保留名称、进程名单、工具展示和执行路径。保留单一策略名单、宿主总开关、按会话取模型上限和调用时校验。
- [ ] 在 `tests/test_permission_tools.py` 验证四种工作区组合、空集合、禁用群聊、配置覆盖、工具消失或换来源、动态拒绝、无状态和取消。执行 `.\.venv\Scripts\python.exe -m pytest -q tests/test_permission_tools.py tests/test_bridge_integration.py tests/test_bridge_executor.py tests/test_bridge_service.py`。

### 08　图片预算与附件降级　M · 依赖 05 · A06

- [x] 在 `context_sync.py`、`attachments.py`、`media.py` 和 `bridge_executor.py` 接入当前限制。按实际来源校验，图说受限时不生成分析，压缩保留文字。计数不混用缓存容量、转发子上限和本轮预算。
- [ ] 在 `tests/test_permission_media.py` 为读取、下载、探测、拷贝、Bridge 回图加调用计数断言。覆盖直发、引用、转发、原图与预览、重试、历史重放和路径脱敏。执行 `.\.venv\Scripts\python.exe -m pytest -q tests/test_permission_media.py tests/test_context_sync.py tests/test_attachments.py tests/test_media.py`。

**检查点 G3**　以输入、实际访问记录和 CLI 事件为准。不能只检查模型回答。逐项复核规格 §3 的 16 个字段。

## G4 · 会话连续性与反馈

### 09　进程兼容和图片目录隔离　M · 依赖 06、07、08 · A07、A08、A10

- [ ] 核对 `config.py`、`security.py`、`runner.py`、`media.py` 的签名、目录和租约。等效变更不引发额外冷启，撤销权限后不可保留旧目录或工具。验证并发保存、锁等待倒序和重试。
- [ ] 在 `tests/test_permission_warm.py` 对比 PID、目录、实际参数、旧图访问及其他会话。执行 `.\.venv\Scripts\python.exe -m pytest -q tests/test_permission_warm.py tests/test_runner.py tests/test_media.py`。

### 10　自然回答和固定兜底　M · 依赖 09 · A09

- [x] 在 `context_sync.py`、`turn_stream.py`、`protocol.py` 与 `provider.py` 区分策略拒绝、CLI 无法确认权限、空成功、取消和未知故障。阻止权限拒绝触发额外解释调用或重复交付。
- [ ] 用 `tests/test_permission_feedback.py` 覆盖自然回复、部分流、进度、直发、后台图说、压缩和已有脱敏。执行 `.\.venv\Scripts\python.exe -m pytest -q tests/test_permission_feedback.py tests/test_protocol.py tests/test_output_delivery_and_sanitizer.py`。

**检查点 G4**　同一场景同时核验输出内容、调用次数、权限结果和暖进程状态。复跑规格 §9 的完整离线套件。

## G5 · 管理员能否完成配置

### 11　管理 API　M · 依赖 02、04、07 · A08、A11、A12

- [x] 在 `main.py`、`agy_provider/permission_web.py` 及目录适配模块接入状态、目录、模拟和保存。核对宿主传入的 Dashboard 用户名与 API Key 身份、修订冲突、无副作用预览、敏感字段裁剪和失效实例。仅使用隔离实例。
- [x] 验证 `.\.venv\Scripts\python.exe -m pytest -q tests/test_permission_web.py`，并在 `tests/test_host_compat_permission_source.py` 验证宿主分发适配器的拒绝、关闭旧实例和重新注册。

### 12　编辑、绑定与删除　M · 依赖 11 · A11

- [x] 在 `metadata.yaml` 与 `views/dashboard/` 注册 AGY CLI。实现空状态、模板、独立复制、重命名、编辑、统一草稿、撤销、绑定、删除替换和保存。跟随主题，支持中文与英文。
- [x] 用户实机确认保存和双页面冲突处理通过，旧草稿未覆盖新数据。复制宿主配置后新 ID 未绑定，按兜底处理。
- [x] 页面自动化验证删除同时承担绑定和兜底的策略必须处理两者。该项使用真实 SDK 和模拟父页面数据。

### 13　目录与生效预览　M · 依赖 12 · A02、A11、A12

- [x] 在 `views/dashboard/` 的目录和预览模块中接入真实数据。区分模型未允许、暂未发现和无法核验。支持按来源搜索、筛选批量操作、模拟未绑定策略、有效值原因及异常恢复提示。
- [ ] 验证 320、768、1024、1440 像素宽度，键盘、长名单、暗色、宿主重载、断开和重试。对照同一输入的 API 结果、真实请求和页面。模拟预览不得写入配置或启动进程。

**检查点 G5**　从空列表新建图文策略，绑定两个配置，预览、保存、切换会话、撤销绑定、恢复兜底。验证旧版无页面时基础 Provider 可用。

## G6 · 集成与交付

### 14　真实宿主与故障回归　M · 依赖 10、13 · A01–A12

- [ ] 增加 `tests/test_host_compat_permission_turn.py` 和缺失的故障夹具。验证群聊、私聊、直调、配置更换、压缩、图说、长流、热重载和权限故障切换。真实账号和聊天内容不进入夹具。
- [ ] 跑规格 §9 全部命令及隔离的 01 实测。按版本记录结果，分别列出真实主机、模拟能力、真实 CLI、未覆盖平台，附脱敏证据。

### 15　文档与交付记录　M · 依赖 14 · A12

- [x] 同步 `README.md`、`README_en.md`、`docs/configuration.md`、`docs/en/configuration.md`。补充快捷入口、继承规则、模态边界、禁搜实测结果、失效恢复、旧版支持和回退影响。
- [x] 同步 `docs/architecture.md`、`docs/en/architecture.md`、中英文 CHANGELOG 及本清单。核对 16 项与三模板，声明宿主和第三方边界。不要预填版本号、发布结果或未执行的测试。
- [x] 对照 [验收矩阵](../SPEC-permission-profiles.md) 逐条记录证据。核验 Markdown 链接，执行 `git diff --check` 和 `git status --short`，确保不包含权限实例数据、凭据或日志。

**检查点 G6**　有未通过、未验证或改变产品契约的项目时，明确列出影响和剩余工作。验收完成后再更新规格状态，发布操作单独处理。

## 2026-12-13 · G2–G6 集成验证记录

Windows，Python 3.14.2。按规格 §9 跑完整离线套件，977 passed，18 deselected。AstrBot 4.30.3 本地源码与宿主解释器运行 46 项 unittest 通过，其中 5 项为权限宿主测试。Ruff 检查及格式检查、Node 模块语法检查、Git 差异检查通过。未重新执行真实 agy 用例。未连接真实聊天账号或向在线实例写入权限。

实际落地将多项场景合并在 `tests/test_permission_turn.py`、`tests/test_host_compat_permission_source.py` 与原有专项套件中。清单中的独立文件名是最初计划。已勾选的验证命令由全量套件覆盖。

| 验收项 | 已有证据和边界 |
| --- | --- |
| A01 | 首次加载不创建策略文件。旧 Agent 选项迁移、模型覆盖和命令构造回归通过 |
| A02 | 纯规则覆盖全部 16 项、三个模板、空白、非法输入、继承与交集。管理预览和请求共用判定器 |
| A03 | 4.30.3 真实调度器配合模拟配置管理器和合成事件。两个并发群的图说、压缩与直调命中对应配置，事件过期后不继承。另有私聊、连接检查和无状态用例。未覆盖所有平台的主动回复 |
| A04 | 私聊 Bridge 在真实本机 HTTP 服务上验证放行、禁用和来源变更。原生 MCP 核验实际 settings 与来源迁移，未证明所有 CLI 工作区都不启动未授权服务 |
| A05 | R4 按 §6.2 取消型号和版本硬拦截。用户确认禁搜和改绑联网问答后的搜索切换通过，其他 CLI 版本使用模拟验证 |
| A06 | 禁图或数量超限时阻止新摄入，Bridge 回图共享额度，文件扩展名在读取文件头前校验，显式时长无法核验时跳过。宿主图说实测未调用进程池。历史与转发沿用专项测试，独立图说请求不共享预算 |
| A07 | 真实进程验证阈值变更复用同一 PID，禁图和恢复后更换 PID 与目录。旧目录测试文件读取得到 ERROR，历史文字可用 |
| A08 | 活动流跨保存、并发修订冲突、旧请求晚取锁、等待 init 时取消、版本检查跨重置、旧实例关闭均有测试。真实宿主热重载与活动消息交错仍待联调 |
| A09 | 禁图后有回答保留自然文本，空回答一次兜底，均只写一次 stdin。单测覆盖 Hook 拒绝、部分流、进度及直发后的空终态。待真实聊天确认平台最终交付 |
| A10 | 模拟提交前三个写入点失败、回读损坏、丢失主文件、丢失提交记录、首次提交中断、空列表与重启修复。无可信副本时禁止发送。单写入进程，未做真实断电测试 |
| A11 | Chrome 以真实页面 SDK 和模拟父页面数据测试四档宽度。覆盖中英文、明暗主题、100 项名单筛选、绑定、预览、复制、删除引用、保存冲突和撤销。用户确认登录后的双页面冲突、预览、保存、配置复制与兜底通过 |
| A12 | 用户确认管理员在 Dashboard 保存策略并在重载后核对绑定和兜底通过。其他用户、API Key、停用后拒绝、同路由重新注册由宿主分发适配器测试覆盖。旧版兼容复验见下 |

浏览器复测命令使用临时 Chrome 用户目录、临时回环端口和本机宿主 SDK。页面交互由合成事件触发，不涵盖真实键盘导航。

```powershell
.\.venv\Scripts\python.exe tests/dashboard_smoke.py "C:\Program Files\Google\Chrome\Application\chrome.exe" ..\AstrBot\astrbot\dashboard\plugin_page_bridge.js
```

## 2026-12-13 · 方案 B 复验

**产品取舍**　接受 CLI 缺少可独立核实的有效工具名单。以白名单、拒绝 Hook、发送前检查和限定支持范围共同验收。此决定取代 G1 的暂缓结论。首版只对 Windows agy 1.5.30、`gemini-4-neon-low`、网页读取关闭、未使用 CLI 沙箱且无原有工作区 Hook 的组合启用。其他组合要求禁搜时，阻止发送聊天内容。允许搜索的策略保持原行为。R3 的新增型号见下文。

| 对照 | 实测结果 |
| --- | --- |
| 白名单含搜索，允许或拒绝 | 允许时出现 `search_web DONE`。启用插件生成的拒绝 Hook 时出现 `ERROR`，包含预期标记 |
| 白名单排除搜索 | 未发生搜索调用。即使配置异常退出的测试 Hook，也未触发它。单独 Hook 异常退出仍可能放行，不能据此承诺能独立防护 |
| Provider 正常对话 | 纯文字模板算术回答正确，第二轮要求搜索仍无调用，PID 相同。切换图文后 `read_file DONE`，恢复继承后 `search_web DONE` |
| MCP 组合 | 仅原生、仅 Bridge、两者都关闭、两者都开启时两种原生工具白名单，共五组通过。仅核验测试工具和调用行为 |
| 媒体与历史 | TXT、PNG、WAV、AVI 有读取证据。仅改变阈值复用 PID，禁图更换进程，访问原目录的合成标记文件得到 ERROR。恢复图片再换目录，先前的文字答案可用 |
| 允许网页读取且禁止搜索 | 网页探针没有调用事件，记作 XFAIL，保留拦截。不得把模型文字当作网页访问凭证 |

真实 agy 仅执行下列选定的隔离探针，合计 14 项通过、1 项预期失败，重复运行同一用例不重复计数。会使用模型额度。合成样本不含用户会话。

```powershell
.\.venv\Scripts\python.exe -m pytest -q -s --tb=short -m live_agy tests/test_live_agy_agent.py -k "primary_agent_gates or explicit_page_read or text_audio_and_image or agent_video or (agent_mcp_compatibility and not default)"
.\.venv\Scripts\python.exe -m pytest -q -s --tb=short -m live_agy tests/test_live_agy_policy_turn.py
```

从本地 Git 历史导出 AstrBot 4.24.0（`afe99955`）和 4.29.4（`92dc829f`），用宿主解释器和临时目录复测。新版全量宿主夹具依赖旧版不存在的模块，两版各有 12 个测试模块导入失败。改用 `test_host_compat_plugin.py` 后两版各 5 项通过，覆盖基础加载、重载、停用和已有策略的路由与回退。4.24.0 缺少 `astrbot.api.web`，只验证升级提示，不开放写接口。4.29.4 和 4.30.3 的真实页面 SDK 使用模拟父页面数据，通过四档宽度交互验证。4.24.0 的浏览器脚本需附加 `legacy` 参数。

**并发和交付**　版本探测前捕获进程池代次。旧请求晚取锁时沿用自己的策略，跨重置时停止。等待 init 时取消不写入 stdin。策略拒绝时优先自然回复，确认已直发、已有进度或部分流输出时不重复补发，后台调用不注入聊天兜底。

**本轮回归**　按规格 §9，离线 998 passed，30 deselected。AstrBot 4.30.3 的 47 项宿主测试通过。Ruff、Node 语法和 Git 差异检查通过。联调包 `astrbot_plugin_agy_cli-permission-preview-20261213.zip` 包含 57 个文件，已核验 ZIP 完整性、与工作区逐文件一致、Python 编译和配置 JSON 解析。SHA-256 为 `98cb36d8fa4405ee15d47aff966ec7cf604a9c8dbefe0361aa4d123a9da2670d`。未安装到在线实例，未发布。

## 2026-12-13 · R3 修复 Hydrogen 普通聊天被拦截

- 两个绑定配置均指定 `gemini-4-hydrogen-high` 对话、`gemini-4-hydrogen-medium` 图说。旧版仅验证 Neon Low，因模型不在名单中，两次算术消息在进入 CLI 前均被拦截。记忆插件随后发起的无状态调用也受同一限制。
- 两个 Hydrogen 型号分别通过 13 项真实 CLI 测试。用 `AGY_TEST_MODEL` 选择确切型号，执行 `test_live_agy_agent.py` 的 `primary_agent_gates`、`agent_mcp_compatibility and not default`、`text_audio_and_image`、`agent_video` 及 `test_live_agy_policy_turn.py` 的 `production_guard_hook_denies_search`、`guarded_chat_then_unrestricted`。两种禁搜模板均回答 91，未出现搜索工具调用。允许搜索有 DONE，拒绝 Hook 有带标记的 ERROR。启动回报的模型必须和请求完全一致。
- 通过 AstrBot 4.30.3 解释器在临时工作区只读加载修订 4 的绑定。模拟配置来源，实际调用 Hydrogen High，图文普通请求和纯文字流式请求均正确。没有向 QQ 发消息。离线 1005 项、宿主 48 项、四档页面宽度通过。
- R3 已包含 R2 的预览弹窗调整，沿用 1.2.0 元数据。联调包 SHA-256 为 `207319f71130ddd59e401f1396a448cf68dfc936e0f3cdbb883504c9097b7729`。

## 2026-12-13 · R4 取消模型白名单和版本硬拦截

- 按方案 C 替代 R3 的型号和版本限制。保留内部 Agent 工具白名单、拒绝 Hook、实际模型一致性、工作区和文件校验。预览仅检查静态条件。CLI 版本与 1.5.30 不同或读取失败时写管理员告警。启动协议未变但工具语义变化的情况无法完全检测。
- Windows agy 1.5.30 使用原名单外的 `gemini-4-carbon-low`。实测纯文字与图文策略均回答 91，暖进程禁搜没有工具事件，读图成功。单独的 Hook 对照得到 ERROR 和拒绝标记，恢复继承后搜索 DONE。复验时设置 `AGY_TEST_MODEL`，在 `tests/test_live_agy_policy_turn.py` 选择 `guarded_chat or production_guard_hook`。
- 离线 1012 项、宿主 48 项和四档页面宽度通过。版本变化、版本探针超时、异常输出以及新版本启动信息不匹配使用模拟进程验证。未安装其他 CLI 版本，未更改在线实例。
- 联调包 `astrbot_plugin_agy_cli-permission-preview-20261213-r4.zip`，SHA-256 为 `bdb852ec5f4475c3b17f24199177c83cd95fd491a767431bb23c5ae6472611df`。

## 2026-12-13 · R5 审查修复与回归

- P1 已修复。Bridge 工具和钩子内的嵌套 AGY 调用可按活动事件重新解析策略，任务退出或取消后不再沿用该来源。禁搜按实际传给 CLI 的模型名核验。损坏记录须由当前管理页确认重建，重建后隔离旧草稿。
- P2 已修复。预览、启动和工具执行核对同名来源。已直发时，CLI 异常保留内部错误并回收进程，避免再次请求备用模型。权限反馈区分原生工具拒绝与第三方工具转述的报错。
- `stream_turn()` 从 705 行缩至 575 行，提取权限准备、启动校验、Bridge 工具筛选和绑定、附件通知记录与交付结果处理。保留原有进程池和会话锁。
- 按规格 §9 运行离线测试，1041 项通过，30 项 live_agy 未运行。AstrBot 4.30.3 宿主 48 项通过，包括模拟直发后的真实 runner 回退测试。Chrome 页面四档宽度、Ruff、Node 语法、Git 差异检查通过。Windows 本机 agy 以 `gemini-4-hydrogen-high` 覆盖 `effort=low`，实际启动校验通过，未写入聊天内容。未在真实群聊中制造异常。
- 联调包 `astrbot_plugin_agy_cli-permission-preview-20261213-r5.zip` 沿用 1.2.0 元数据，57 个文件经 CRC、源码比对、Python 编译与 JSON 解析检查。SHA-256 为 `35cc4236f271c1f144692cf8f2e305e6b5c1258f5016ac3c7dc79c78f20ad967`。未安装、未发布。

## 2026-12-14 · R6 权限拦截调用日志

排查时需要回答三个问题。哪一轮在发送前被拦截，原因和策略修订号是什么？自动图说是否在调用 CLI 前被跳过？拦截有没有影响成功率、暖命中率和耗时统计？沿用本机只读观测页和现有 SQLite 表。验证日志关闭、记录器故障、内容脱敏、重复提交与历史兼容。

- 已将 R5 单独提交为 `0416b14`。在此基础上新增 `blocked` 状态，支持按原因码、策略修订号搜索。发送前拦截只记录诊断元数据。总请求数包含拦截，成功率、冷暖统计与平均耗时排除拦截。
- 离线 1056 项通过，30 项真实 CLI 测试未运行。AstrBot 4.30.3 宿主 48 项通过。使用临时目录实测 SQLite 与本机 HTTP 接口，Chrome 无头浏览器确认只有拦截时的列表和汇总显示，Node 验证中英文列表及详情切换。Ruff 和 Git 差异检查通过。
- 联调包 `astrbot_plugin_agy_cli-permission-preview-20261214-r6.zip` 沿用 1.2.0 元数据，57 个文件通过 CRC、源码比对、Python 编译和 JSON 解析。SHA-256 为 `6617c8297b39799e244da17bedba09f2f0776f4be31740719cb9e96faf3d2408`。未安装到在线实例。

- 2026-12-14 用户实机反馈确认群聊图说拦截日志通过。截图中图说请求显示 `caption_disabled · revision=6`，Token 和工具次数均为 0。主对话正常返回文字，工具次数为 0，回复提及图片占位提示。后者与图片过滤逻辑一致，截图无法独立验证 CLI 可用工具列表或实际收到的完整输入。
- 同日只读核对两条调用详情。图说请求的发送消息数为 0。主对话的 `stdin_prompt` 长度与记录的字符数一致，历史图片和本轮图片均渲染为文字占位，工具事件为空。`image_count` 统计渲染前的图片项。系统提示词含工具使用建议，不能据此判断 CLI 最终授权。

## 2026-12-14 · R7 调用详情中的权限与能力

- 新调用记录请求当时的策略名称、来源、修订号和媒体开关，区分禁搜启动校验与暖进程复核。原生 MCP、Bridge 候选、Agent 白名单按实际插件配置分别展示，工具事件继续在原有轨迹区查看。旧记录不回填。两轮模型自述及 Prompt 内容差异无法独立验证内部工具定义。
- 图片计数区分收到、放行、拦截、放行后失败。分别验证历史与当前图片占位、转发去重和上限、Bridge 回图、自动图说及重试。保留原始 `image_count` 字段用于旧版兼容。详情新增 `capabilities`，不变更表结构。
- 离线 1060 项、AstrBot 4.30.3 宿主 48 项通过，30 项真实 CLI 测试未运行。Chrome 使用临时日志库及合成数据验证中英文详情和 365 像素窄栏，Node 验证语言切换及旧记录。Ruff、Git 差异检查通过。
- `astrbot_plugin_agy_cli-permission-preview-20261214-r7.zip` 的 57 个文件经 CRC、源码比对、Python 编译及 JSON 解析。SHA-256 为 `4e3a2e2bfec7c7ec3fc65f0c2cdf2c5aeee8365bb1beede54b5406734cce1210`。联调包仍沿用 1.2.0 元数据，未安装到在线实例。

## 2026-12-14 · R8 图片统计与 Agent 工具对照

- 调用详情增加「图片处理统计」标题和「张」单位。收到包含本轮直传与引用、历史、转发和 Bridge 回图。加载失败计入放行。修订 9 的抽样主请求收到 4 张（本轮 1、历史 3），放行 4 张，工具轨迹另有 2 次调用（`read_file`、`search_web`）。
- 在本机 AstrBot 4.30.3 用模拟群消息和替身 Provider 验证群聊上下文图说。开启群聊上下文感知、自动理解图片并指定图说模型后，未唤醒的直发图触发 1 次，唤醒时直发两图触发 2 次，仅引用旧图（含加文字唤醒）触发 0 次，引用加新图触发 1 次。已解析的指令、关闭图说、缺少图说模型或关闭上下文感知均为 0 次。主请求可另行提取引用图或使用先前群聊图说。
- Windows、agy 1.5.30、`gemini-4-hydrogen-high`。各组独立进程、新工作区、新会话，同一条不含工具名的合成提示词，仅要求列名，关闭网页读取，无 Bridge 或外部 MCP。校验 init 的模型与 Agent，前六组各跑两遍，最后两组使用插件实际生成的禁搜 Agent 和 Hook 各跑一遍。

| Agent 工具白名单 | 模型报告的工具（同组两次结果一致） |
| --- | --- |
| 空列表 | `manage_task` |
| 仅 `manage_task` | `manage_task` |
| 仅 `read_file` | `manage_task`、`read_file` |
| 仅 `search_web` | `manage_task`、`search_web` |
| `read_file`、`search_web` | `manage_task`、`read_file`、`search_web` |
| CLI 默认（未指定 Agent） | 15 项，见下文 |
| 插件禁搜 · 纯文字 | `manage_task` |
| 插件禁搜 · 图文 | `manage_task`、`read_file` |

默认组报告 `ask_question`、`define_subagent`、`edit_file`、`invoke_subagent`、`manage_subagents`、`manage_task`、`read_file`、`run_command`、`run_workflow`、`schedule`、`search_web`、`send_message`、`swarm`、`update_steps`、`write_file`。

14 次 `init.tools` 均为 60 项且含 `manage_task`，排序后 JSON 的 SHA-256 前缀均为 `a498cd2f151a`。模型报告随白名单变化，14 次均列出 `manage_task`，工具事件为 0。不能据此还原模型收到的完整工具定义、认定任务可执行或外推到所有版本和模型。

复现会消耗真实模型额度。以下两条命令依次执行 8 组并复测前 6 组，可用 `AGY_TEST_MODEL` 指定模型。

```powershell
.\.venv\Scripts\python.exe -m pytest -q -s -m live_agy tests/agy_tool_inventory_probe.py
.\.venv\Scripts\python.exe -m pytest -q -s -m live_agy tests/agy_tool_inventory_probe.py -k "not production"
```

离线回归 1060 项通过、30 项未选中。Chrome 已验证宽屏与窄屏布局。R8 联调包相对 R7 仅更新 `agy_provider/call_log_ui.html`。用户重新安装后确认日志界面调整生效。`manage_task` 的实测边界已写入中英文配置说明，暂不调整执行逻辑。

## 2026-12-14 · 发布前复核

- 调用日志已提交为 `82f4e9d`。按规格 §9 拆分测试环境，离线 1060 项通过，30 项真实 CLI 测试未运行。补充回归后，AstrBot 4.30.3 宿主测试 49 项通过，Ruff 与格式检查通过。
- [流式热重载](../tests/test_host_compat_permission_turn.py)使用模拟 CLI。在收到首个分片后保存禁图策略并重载，旧流返回错误终态，旧进程与池内句柄清理完毕。新实例恢复策略和当前 Provider，同一会话下一轮图片被替换为权限提示。单独保存策略不打断当前回复，见 [test_permission_turn.py](../tests/test_permission_turn.py)。
- [Bridge 直发](../tests/test_host_compat_rag.py)使用真实宿主 runner 和模拟已交付状态。CLI 随后报错或空成功均只写入一次请求，备用 Provider 调用为零，没有额外回复正文。未在真实群聊中注入异常。
- 在临时 AstrBot 插件目录加载 Git 归档，确认管理页可发现。使用 `732817f` 的配置 schema 与日志模块生成合成配置和 SQLite 数据。升级时移除旧 Agent 选择，告警一次且不含原值，保留思考强度和日志开关、端口。重复迁移无改动。旧记录保留图片数及记录开关，无权限快照。加入拦截记录后，平均耗时和暖命中率不变。
- 归档规则排除根目录开发规格文档。用临时 Git 索引验证 57 个文件与 R8 清单一致，忽略换行差异后仅中英文配置文档与更新记录变化。正式版本号待定，发布前仍需从最终提交构建并验证候选包。

## 2026-12-14 · R9 复核 Gemini Neon 的 R8 审查

以 `82f4e9d5ef6cf29be6edc7eea226be5276bcc440` 为基线，保留此前未提交的发布前测试和打包改动。以下编号与原报告一致。

| 项目 | 判定、反例与处理 |
| --- | --- |
| P1 #1 工具来源与复制 | **复现两处 400，部分建议不采纳。** 原配置文档已写明两次保存。旧测试还验证了已保存的 `first` 在目录变成 `replacement` 后可以原样保存。此时预览和执行都不会把权限转给新来源。保留这条路径，允许在同一草稿中明确改选当前唯一来源。复制会显示遗漏数并剔除不可用项，空名单仍禁止全部。 |
| P1 #2 原生 MCP | **成立。** 同一服务同时来自工作区和全局时，原继承与未绑定路径允许该服务，已有明确来源的路径拒绝。预览、settings 和日志现共用同一过滤结果。未发现或来源不唯一时排除，插件单独管理 Bridge。仅验证插件生成的配置，不据此推断 CLI 的所有子进程行为。 |
| P1 #3 存储 | **成立。** 旧实例缓存的正常状态让管理员反复遇到 409。打开或重新载入管理页、保存时重新核对磁盘，聊天仍读取内存。有效副本可以恢复。无法确认、版本回退或同修订标记被替换时阻止新请求并提供重建入口。合法外部更新使旧草稿冲突，重新载入能看到新修订。 |
| P1 #4 转发文本 | **成立。** 输入普通图片网址或助手转述的 QQ 链接，旧版可能改写文本。现仅在禁图时替换用户文本中可识别的 QQ 转发项并去重。正数上限和无限额都保留历史转发文本，不下载也不计作拦截。真正的历史图片组件仍检查上限。 |
| P1 #5 故障策略 | **规格与实现确实不一致。** 沿用已有管理页、测试和用户配置说明中的暂停行为，与规格 §5 和设计记录对齐。暂停限于本插件的新请求，不能据此推断其他 Provider 均被暂停。 |
| P2 #6 禁搜启动 | **成立，影响有条件。** 如果 result 也提供会话 ID，原流程能在终态补齐。现从已验证的 init 读取 ID。在原总超时内只容许最多四行短文本启动提示，每行最多 1024 字节。首条 JSON 仍须通过完整身份校验，截断事件、错误事件、超限或 EOF 均不发送聊天输入。 |
| P2 #7 损坏快照 | **可持续拦截，时限描述不准确。** 一小时是清理年龄条件，清理还要被触发且目录未被租用。重启后 Agent 名含新的进程随机值，通常会生成另一目录。命中已损坏的缓存时拒绝当轮并淘汰缓存，后续从可信输入构建新目录，重新校验后再用，不原地改动旧租约。 |
| P2 #8 未绑定 Bridge 拒绝 | **成立。** 模拟宿主明确拒绝，真实回环 HTTP 请求后 CLI 返回空成功。即使无绑定也仅给一次权限提示，不重试，不抛出空回复异常。若已有正常答复或直发，则保留原交付行为。 |
| P2 #9 Bridge 判定 | **可维护性建议，未发现绕过。** `is_group=None` 时仍在 `decision.options` 中分别计算私聊、群聊与策略名单的交集。待会话身份经核验后再选择。已共用候选名单选择函数，暂不改写进程池。 |
| Nit 1 保存摘要 | **成立，单改用 configs() 不足。** 当失效配置已从草稿解绑，它既不在目录也不在草稿。摘要改取原始绑定、草稿和目录的并集。区分兜底与字符串 ID `null`。失效配置只能保留或解除旧绑定。 |
| Nit 2 悬空 Hook | **两端都需要修复。** 工作区检查只看顶层目录，无法发现真实 `.agents` 内的悬空 `hooks.json`。预览和执行现共用路径判定。 |
| Nit 3 文档 | **属发布准备。** 更新进度指引，保留未按原计划完成的复选框。当前版本仍为 1.2.0，正式发布时再移除开发中标注。 |

### 验证结果

- 干净基线的原管理页与存储测试 22 项通过。在临时副本将原生 MCP 的有效来源条件反转，继承、指定来源、未绑定三组回归均按预期失败。测试副本独立于当前工作区。
- 按规格 §9 分开执行，离线 1082 项通过，30 项真实 CLI 测试未选中，AstrBot 4.30.3 宿主 49 项通过。直接在插件虚拟环境运行 `pytest -q` 会混入依赖真实宿主的用例，复验应使用规格中的分组命令。Chrome 四档宽度通过，覆盖重新选择、复制、失效绑定与冲突保留草稿。
- 主要用例见 [来源、恢复和转发](../tests/test_permission_r8.py)、[启动与快照](../tests/test_permission_search.py)、[Bridge 回环](../tests/test_bridge_integration.py)、[管理页](../tests/dashboard_smoke.py)。本次未使用真实聊天内容，未向在线实例写入，未进行真实 CLI 或 QQ 故障注入。

## 实机联调清单

**2026-12-13 用户实机验收通过（4/4）**　页面与保存、群聊与私聊、搜索与热切换、兜底与重载均由用户确认通过。下列步骤保留供回归使用。生成回复时重载的隔离验证见上文。

**正式打包**　核对 Git 文件清单，确保包含五个新增权限与禁搜模块以及四个管理页文件。确定版本后同步版本信息、更新记录和中英文文档，从正式候选包再次验证安装及升级。

请在独立测试实例操作。联调包沿用 1.2.0 元数据，安装前备份原插件、配置和插件数据。旧自定义 Agent 选择已移除。保留现有安全设置，遇到不支持的组合可直接验证拦截提示。暂时关闭测试配置的备用 Provider 可避免干扰判断。

1. **页面与保存**　登录 Dashboard，从「扩展功能 → AGY CLI」打开两个页面。建「纯文字聊天」「图文聊天」策略，分别绑定测试群与测试私聊的两个 AstrBot 配置。分别预览对话模型和图说模型，确认没有暂停提示后保存。在旧页面修改并保存，预期提示冲突且保留草稿。刷新确认已保存的绑定不被覆盖。
2. **群聊与私聊**　各发一次「13 × 7 等于多少」，再发一张新生成的纯色图询问颜色。支持禁搜的环境中，两边都能回复文字，只有图文策略且模型允许图片的一侧能读取图片。请用未出现过的颜色，避免历史文字影响判断。
3. **搜索与热切换**　在测试群要求搜索公开信息，确认禁搜策略下没有原生搜索成功事件。仅将该配置改绑到「联网问答」，再次明确要求搜索，观察是否有 `search_web DONE`。私聊的图片能力应保持不变。没有工具事件时记录为未观察到。
4. **兜底与重载**　将纯文字策略设为兜底。复制测试配置，确认新配置未绑定并使用兜底。重载插件后检查绑定与兜底。结束后还原测试映射及原设置。

反馈只需提供 AstrBot 和 agy 版本、模型、步骤编号、预期与实测差异、脱敏后的工具名和状态。请勿发送账号、群号、原始对话、令牌或完整日志。
