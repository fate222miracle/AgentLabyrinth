# 给 Gemini 的 V0.6 冷链对照开发交接

日期 2026-11-20。**本轮任务是评审并实施 ADR-061 的离线切片，随后提交新一组 DeepSeek 实跑的准入材料。** 唯一权威需求为 [项目需求 V0.6](../product/requirements.md)，从 [最新状态](current-state.md) 和 [ADR-061](../adr/ADR-061-cooperative-single-action-json.md) 开始。

## 接手位置

- 在 Antigravity 打开现有目录 `项目根目录`。本机分支为 `codex/v0.5-mcp-resources`，HEAD 为 `3a85789`，前序成果包含已修改和未跟踪文件。先查看 `git status --short --branch`，保留现有工作树。只按 Git HEAD 检出新目录会漏掉本轮所依赖的实现和记录。
- 先读仓库根目录 `AGENTS.md` 和需求 §0.3、§19、§29。ADR-061 仍为 Proposed。第一步是核查方案、整理实现和验收意见，由负责人确认后再动跨模块协议或结果格式。此次交接请先保存在本地，GitHub 提交、推送和新一组真实试跑按负责人后续确认执行。
- [ADR-060 首组实测](../adr/ADR-060-deepseek-cooperative-pilot.md#首组实测) 已结束。原始证据在 `artifacts/adr060-deepseek-pair-20261120/`，对照 ID `bc7ece35-6213-42f2-be10-2973107f57ae`。单 Agent 1 次请求、607／30 Token、零动作，错误 `MULTIPLE_TOOL_CALLS`。双 Agent 4 次请求、2,286／227 Token、1 条简报，交接成功，LOT-B 从 5 件变为 2 件。首组用量已齐，实际扣费未知。两边只有一边到达业务阶段，不能拿这组结果比较完成同一任务的效率。

## 开发顺序

| 顺序 | 工作 | 验收 |
| --- | --- | --- |
| 1 | 只读核对首组产物并固定修改前基线 | 使用现有 CLI `compare` 和 `replay` 对照两个 `run.json`，记录原文件摘要。跑冷链和 DeepSeek 定向用例，记录实际结果 |
| 2 | 在得到 ADR 确认后接入单动作 JSON | 新模式同时用于两侧，只改冷链 CLI 选中的 Provider 路径。测试实际请求结构、角色工具集合、前缀和失败分类。业务规则复用当前冷链环境 |
| 3 | 接入协议版本和回放证据 | 计划和结果冻结动作协议。CLI 回查能区分旧版与新版，拒绝跨协议比较。同一目录再次执行在调用模型前失败 |
| 4 | 离线验收并准备真实小样本 | 用通信与库存证据验收机制。汇报完整配置、最高调用次数、Token 口径、保存目录和新结果标识，待负责人确认一组新的付费请求 |
| 5 | 获准后执行并交付 | 一组单→双，沿 ADR 预算，保留失败和原产物。提交两侧 ID、规则结果、实际动作、消息、Token、耗时和资金披露，复核 CLI 回看零模型调用、零写入 |

工作范围聚焦首题的真实对照可靠性。新增任务、多轮协商、真实网页入口和付费恢复各自作为后续任务。

## 代码入口

| 位置 | 接手重点 |
| --- | --- |
| [deepseek.py](../../packages/providers/deepseek.py) | 现有官方直连与关闭思考模式，保留其他模块原生工具调用行为 |
| [aihubmix.py](../../packages/providers/aihubmix.py) | 现有传输、用量报告和错误包装。原生单工具校验会拒绝多条调用 |
| [cooperative_handoff.py](../../packages/application/cooperative_handoff.py) | 运行器、确认回合、角色投影、历史验证。继续由同一处决定预算和业务边界 |
| [cold_chain.py](../../packages/environments/cold_chain.py) | 角色许可、参数、简报和库存的权威规则 |
| [CLI cooperative_handoff.py](../../scripts/cooperative_handoff.py) | 冻结两组身份、开始／确认日志、独立产物、比较与回放 |
| [真实冷链离线用例](../../tests/integration/test_cooperative_deepseek.py) | 在实际 HTTP 请求层替换网络的模式，现有缺报、超时、预算和退出覆盖 |
| [Fake 网页用例](../../apps/web/e2e/cooperative.spec.ts) | 维持 Fake 对照、角色回放、刷新只读 |

## 如何验收

先在集成工作区跑离线 Python 定向套件。交接前复跑 25 项通过。只读对比并回放首组结果，6 份原始 JSON 的 SHA-256 摘要一致。新增测试后以实际输出计数。

```powershell
uv --cache-dir .uv-cache run --locked python -m pytest -q tests/integration/test_cooperative_deepseek.py tests/integration/test_cooperative_handoff.py tests/integration/test_cooperative_comparisons.py tests/integration/test_deepseek_product.py tests/integration/test_sqlite_migration.py
```

完成后检查改动文件的 Ruff、Mypy 与 `git diff --check`，用隔离 SQLite 跑 `cooperative.spec.ts`。如使用系统 Edge，从 `apps/web` 启动并设置 `AGENTLABYRINTH_E2E_SQLITE=1`、`AGENTLABYRINTH_E2E_CHANNEL=msedge`，端口使用空闲值。离线替身断言两侧走同一协议、错误响应零动作、单次允许执行和失败可复盘。进程中断以测试注入完成。回看时核对旧 CLI 产物摘要与已保存的 Fake 回放。

交付应包含实现变更、测试输出、实际结果和仍待决定的事项。将证据索引写回 [当前状态](current-state.md) 与 [系统优化记录](../learning/system-optimization-log.md)。如果两侧都达到交接条件，可报告该样本内的通信与开销差值。若一侧失败，保留失败并区分协议、权限、业务规则、预算和供应商故障。成功率和泛化收益需要多任务与重复样本。
