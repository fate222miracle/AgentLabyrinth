# Gemini 交接：V0.6 数值边界与第二个协作任务

日期 2026-11-20。入口 [项目需求 V0.6](../product/requirements.md)、[当前状态](current-state.md) 和 [ADR-061](../adr/ADR-061-cooperative-single-action-json.md)。

在 Antigravity 打开 `项目根目录`。本机分支 `codex/v0.5-mcp-resources`，HEAD `3a85789`。前序交付包含未提交和未跟踪文件。先看工作树状态并读根目录 `AGENTS.md` 和需求 §0.3、§19、§29。

## 第一项 · 关闭 ADR-061 数值溢出缺口

原三项复验通过。带合法正文的 `content_filter` 在动作解析前终止，字面量 `NaN`、`Infinity` 和 `-Infinity` 被拒绝，CLI 回放可识别旧 1.1 和新 1.2。Python 36 项、隔离 Edge 2 项、Ruff 和 4 文件 Mypy 通过。旧原生协议与新 JSON 协议各 6 份文件在复核前后摘要一致。

**剩余复现。** 在离线 HTTP 替身中，令 DeepSeek 返回 `finish_reason=stop`，正常报告用量，正文为：

```json
{"action":"read_dispatch","arguments":{"extra":1e999}}
```

当前 `parse_constant` 只拦截非标准字面量。合法 JSON 数字 `1e999` 超过 Python 浮点范围，被解析成无穷值。当前程序将它记录为提议并交给环境拒绝，进度文件留下 `Infinity`，完结结果保存 `null`。负数 `-1e999` 和嵌套参数也可复现。

- 入口在 [DeepSeek 单动作解析](../../packages/providers/deepseek.py) 和 [冷链 HTTP 替身用例](../../tests/integration/test_cooperative_deepseek.py)。可在 `json.loads` 的 `parse_float` 回调检查转换结果是否有限，保留既有重复键和常量检查。
- 先在现有用例补正负指数溢出与嵌套参数，观察修前失败。修后应在解析阶段拒绝，错误为 `INVALID_MODEL_RESPONSE`，保留已报告用量。该轮无工具提议与环境反馈，进度和完结两次读取的确认回合一致，正常有限数字仍可解析。
- 复跑下方离线测试和原有 Fake 浏览器验收，核对历史摘要。该修复可以用离线替身验收。把复现、实际门禁结果和最终状态补到当前状态文档。

```powershell
uv --cache-dir .uv-cache run --locked python -m pytest -q tests/integration/test_cooperative_deepseek.py tests/integration/test_cooperative_handoff.py tests/integration/test_cooperative_comparisons.py tests/integration/test_deepseek_product.py tests/integration/test_sqlite_migration.py
```

## 第二项 · 设计冷链替代批次协商

第一项收口后，准备新任务的 Proposed ADR，提交负责人确认。它要补上首题只有单向简报的证据缺口。新任务检验 Agent 能否用分散信息提出可执行替代方案，并等待载明具体批次的批准。

- **业务设定。** 订单需要 3 件、交接点 D3、最少剩余效期 18 小时。常规批次只剩 11 小时，必须另选。库存里有满足数量和效期的可替代批次，也有库存充足但未列入替代范围的干扰批次。角色只通过各自的授权读取获取事实。
- **双 Agent。** 协调员读取订单和替代规则后送达简报。执行员读取库存后，提交带本局库存回执的候选批次。协调员收到提案后核对规则并向执行员送达绑定订单、批次和数量的决定。执行员收到批准后才能交接。回放要能验证简报、提案和批准三条定向消息及送达前后可见性。
- **单 Agent 对照。** 同一个订单、库存和规则。它可自行读取两处信息并调用同一替代规则核验，再执行交接。两侧采用同一业务成功条件和整臂预算，双侧角色共享该臂额度。允许有效的其他动作顺序，不把固定步数作为评分。
- **业务验收。** 两侧最终交接同一合法替代批次的 3 件，库存只扣一次。缺批准、过期／跨局／批次不匹配的回执、错误替代与重复交接都无库存变更。离线用例应证明，丢失提案或批准就无法完成该次双 Agent 交接。早期角色回放无法看到对方未送达的信息。
- **首个交付。** 负责人确认场景和消息契约后，先做隔离 Fake CLI 两组及只读回放。沿用固定轮转、预算和现有确认回合机制，旧冷链任务及历史照常读取。汇报两臂结果、动作、送达消息和失败类型。真实对照在离线机制验收后另定次数与费用范围，后续需要真实模型时优先用 DeepSeek。

验收交付物为修复说明和实跑证据、新任务 ADR 草案及其成功／失败夹具表。第二项获批后的实现须给出两臂可回放证据和可核对的业务终态。后续开放网页入口或持久化按对应协议确认。本交接保存在集成工作区，Git 操作沿项目既有授权流程。
