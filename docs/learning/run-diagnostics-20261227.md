# 运行诊断和断线查询

2026-12-27，分支 `codex/run-diagnostics`。这次处理[优化评审](../research/platform-optimization-review-20261212.md)中的 P0-A 和 P0-B。沿用 V0.6 与 ADR-012、013、014、022 的接口和评分规则。

## 课堂演示

1. 在任务库勾选「仅看支持 MCP 的任务」，或输入 MCP。结果取自当前目录中的 `supports_mcp`，还能与来源、任务编号一起筛选。选中任务后仍需在配置里选择传输和模型。
2. 用 007 看一次成功和一次故障注入。正常示例的检索与阅读各走一次 MCP，提交在平台本地完成。故障示例可点击「定位工具失败」查看返回。历史没有端点信息时界面显示「端点未记录」。只有明确的 `mcp_disconnect` 标志才显示故障注入。
3. 看 009 的失败回放。工具执行成功、本地提交成功和规则通过是三个独立结论。点击「定位提交」查看原始动作，展开「查看规则」核对归档判定。只有归档原因明确包含实际答案和预期答案，且前者在后者之后有额外说明，才显示多写说明的提示。没有重新评分。
4. 在 011 查看纠错策略与触发情况。完整记录中所有校验都通过时显示零次。开启一次纠错、出现无效参数并再次请求模型时显示一次。这不能单独证明因纠错获益。缺少边界或校验记录时保留未知。

## 源码阅读与状态变化

- 从 [TaskLibrary](../../apps/web/src/TaskLibrary.tsx) 和 [RunDelivery](../../apps/web/src/RunDelivery.tsx) 看展示，再读 [deliveryDiagnostics](../../apps/web/src/deliveryDiagnostics.ts) 如何复用已有事件投影。整局结果独立于游标，定位只改变当前查看位置。验收夹具位于 [runDiagnostics.spec.ts](../../apps/web/e2e/runDiagnostics.spec.ts)。
- [streamEpisode](../../apps/web/src/streamEpisode.ts) 校验第一条 Trace 后，[App](../../apps/web/src/App.tsx) 将 ID 写入最近访问和当前浏览器历史项。此时没有终态承诺。正常完成后使用最终产物，替换为详情地址。断线时保留已收轨迹，可主动查询。刷新带有待查 ID 的历史项会用原 ID 查询，成功才进入详情。浏览器限制存储时应保留屏幕上的 ID。
- 原 ID 查询只用 GET。暂未查到时保留未知状态；主动查询失败保留当前轨迹。首个 ID 前断线无法凭请求定位，不重发任务。最近访问仍仅保留本浏览器的 15 个 ID。测试见 [streamLookup.spec.ts](../../apps/web/e2e/streamLookup.spec.ts)。
- [本地 MCP 适配器](../../packages/environments/tool_lab/mcp.py) 和 [课程演示](../../scripts/course_demo.py) 共用受限的 HTTP 客户端。通过锁定的 MCP SDK 已依赖的 httpx2 关闭本次本机连接的环境代理，只允许固定服务地址和断线测试地址。系统代理与其他模型连接保持原样。没有修改依赖锁、SDK 版本、工具权限或任务规则。

## 实测记录

- Web 类型检查、生产构建与 59 项 Node 测试通过。构建仍提示较大分包。最终 Edge 8 项专项通过，包含首次参数合法（零次）及无效后再次请求（一次）两种情况。记录为 `85d74147-115d-4361-b39d-2b1898016e41`。
- 首次浏览器检查 7 通过、1 失败，原因是测试用标签精确匹配下拉框。改为按可访问角色定位后，Edge 7 个相关文件连同前置检查共 27 项通过，包含跨标签、键盘、窄屏、刷新、回放与断流。009 使用只读模拟历史验证文案，没有重跑真实 DeepSeek。
- 首次课程演示就绪检查超时。临时指定本机直连后成功。修复后只在测试进程中将 HTTP 和 HTTPS 代理指向不可用的本机端口、清空 NO_PROXY，运行 `uv --cache-dir .uv-cache run --locked python -m scripts.course_demo`，结果为 `mcp_http_verified=true`。本机目录 `artifacts/course-demo/8614078c-3c1c-4fe9-9c1e-502fff76d9aa`，正常示例 2/2，断线注入 0/1，参数纠错示例触发 1 次。模型均为 Fake。
- 三个 Python 文件通过 Ruff 和严格 Mypy。MCP、故障注入和课程演示 14 项测试通过。独立 Edge 宽范围回归早于本机直连修复。没有运行全仓门禁，也没有发起真实模型、Judge 或恢复用户历史的请求。

## 尚待处理

[小德蕾 PR](https://github.com/fate222miracle/AgentLabyrinth/pull/16) 和 [尤诺 PR](https://github.com/fate222miracle/AgentLabyrinth/pull/17) 的远端检查均停在 npm 审计。需确认 [Vite 修复版本](https://github.com/advisories/GHSA-p4f5-76q4-ffq7) 与 [semver 修复版本](https://github.com/advisories/GHSA-rfgr-cjwv-66j6) 后单独更新锁文件并重跑门禁。后续按评审推进任务目录缺失提示与批次准入。重评输入与历史索引留给后续设计。
