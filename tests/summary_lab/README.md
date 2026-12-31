# AstrBot 内置摘要超限实验

这些脚本用于比较两份本地 AstrBot 源码，不接入插件启动流程，也不由 pytest 自动执行。使用装有宿主依赖的 Python 3.12，在插件仓库根目录运行。参数必须指向含有 `astrbot/` 的应用目录，保留 Python 断言。

```powershell
$python = 'E:/AstrBot/backend/python/python.exe'
$app = 'E:/AstrBot/backend/app'
foreach ($test in 'probe', 'matrix', 'quality', 'integration') {
    & $python -B -X utf8 "tests/summary_lab/$test.py" $app
    if ($LASTEXITCODE -ne 0) { throw "$test failed" }
}
```

对照仓库可将 `$app` 改为 `../AstrBot`。每个脚本单独运行，导入 probe 时会将当前进程的工作目录、宿主数据目录切到临时目录，结束时清理。不要在运行中的 Bot 内导入。

| 脚本 | 验证内容 |
| --- | --- |
| probe.py | 真实宿主调度与 runner，合成事件、假 CLI，识别主聊压缩、失效上下文、媒体重试和失败回退。预期会有故意制造的错误日志，以退出码和 PASS 为准。 |
| matrix.py | 唯一边界、工具闭合、纯占位拒绝、双字节预算、清理后单次摘要、两段覆盖、并发失败和取消。 |
| quality.py | 真实 ContextManager 和插件进程池，模拟 runner 绑定，合成读书会故事。默认使用假进程，分别跑并发上限 1、2，并核对 CLI 设置、Agent 定义和临时权限文件保存后的中止行为。 |
| integration.py | 正式插件入口与真实调度器、压缩器和进程池，假 CLI。检查禁搜环境、单轮超限和排队及写入前的权限变化。 |

恢复默认最多两段。C2 首段使用交接要求，仅后续段为前段摘要留出空间，单次完成或最后一段才使用宿主摘要要求。C1 用于实验对照。matrix 显式开放的三、四段仅测试规划器。

access.py 为隔离实验池施加只读权限限制。即使模型配置和原策略允许联网，执行摘要的 Agent 也采用空工具白名单，禁用网页读取、原生 MCP、搜索、媒体和 Bridge。不要在运行中的共享池上替换权限对象。正式接入需要在每次调用内收紧能力，保留共享并发和宿主策略。

只有给 quality.py 显式追加 `--live` 才调用已登录的本地 agy，使用 gemini-4-hydrogen-low，消耗额度。仅发送脚本生成的合成对话，只运行正式 C2。检查输出中活动代号、日期、最终时间地点、两人饮品、物资暗号、未决事项和干扰指令处理。PASS 只代表流程断言，语义需另行复核。

source.py 和 recovery.py 是实验模块。实验不验证正式插件生命周期、所有媒体来源、权限后端、暖续聊和真实群聊的最终答复。不要将实验脚本作为配置或安装补丁。
