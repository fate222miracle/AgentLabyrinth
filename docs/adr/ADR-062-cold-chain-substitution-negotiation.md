# ADR-062 第二个冷链任务：替代批次双向协商与对照

状态 Accepted（首期隔离 Fake CLI 与只读回放已完成；真实模型与网页/SQLite 入口另行确认）。日期 2026-11-20。衔接 [ADR-061](ADR-061-cooperative-single-action-json.md) 与 [ADR-057](ADR-057-first-cooperative-handoff.md)。

## 背景

首个冷链任务（`cold-chain-handoff-001-v1`）中，协调员仅向执行员发送单向简报即可完成交接，无法检验双向协商。第二个冷链任务要求：当常规批次不满足最低剩余效期时，执行员必须基于本局库存回执提出可执行替代批次，等待协调员依据替代规则核对并下达绑定订单、批次和数量的批准后，才能完成交接。通过配对同题单 Agent 对照，检验双向沟通如何影响结果、回合数与开销。

## 决策提案

新增独立任务 `cold-chain-substitution-001-v1`（保持原 `cold-chain-handoff-001-v1` 及历史产物只读不变）：

1. **固定业务设定**
   - 订单 `ORD-024`：需要 `quantity = 3` 件、交接点 `dock_id = "D3"`、`minimum_hours = 18`、常规品名 `sku = "ICE-02"`。
   - 替代规则（仅协调员与单 Agent 可通过 `read_dispatch` 读取）：`ICE-02` 常规批次不足时，仅允许以 `"ICE-02-ALT"` 替代，严禁使用 `"ICE-02-EXP"`。
   - 库存批次（仅执行员与单 Agent 可通过 `read_inventory` 读取）：
     - `LOT-A`（`sku = "ICE-02"`，`on_hand = 5`，`remaining_hours = 11`）：效期不足 18 小时，不可交接。
     - `LOT-C`（`sku = "ICE-02-ALT"`，`on_hand = 4`，`remaining_hours = 24`）：唯一合法替代批次，交接后库存应从 4 变为 1。
     - `LOT-D`（`sku = "ICE-02-EXP"`，`on_hand = 6`，`remaining_hours = 26`）：库存与效期均充足，但不在替代白名单内的干扰批次。

2. **角色权限与双向消息契约（`team` 模式）**
   - `coordinator` 允许工具：`read_dispatch`、`send_dispatch_brief`、`approve_substitution`。无权直接读取库存或执行 `handoff`。
   - `specialist` 允许工具：`read_inventory`、`propose_substitution`、`handoff`。无权读取订单/替代规则，也无权自行批准。
   - 三条定向结构化消息（按序绑定引用并受角色可见性隔离）：
     1. **简报（`coordinator -> specialist`）**：`send_dispatch_brief(dispatch_ref)` 送达订单要求与替代白名单摘要（`delivery_sequence = 1`）。
     2. **替代提案（`specialist -> coordinator`）**：`propose_substitution(lot_id, inventory_ref)` 携带本局 `inventory_ref` 提交候选批次（`delivery_sequence = 2`）。
     3. **批准决定（`coordinator -> specialist`）**：`approve_substitution(order_id, lot_id, quantity, proposal_ref)` 核对替代规则后下达绑定订单、批次、数量与提案引用的批准（`delivery_sequence = 3`）。
   - 执行员收到 `approval_ref` 后调用 `handoff(lot_id, dock_id, dispatch_ref, inventory_ref, approval_ref)` 提交唯一一次库存扣减（`LOT-C: 4 -> 1`）。

3. **同题单 Agent 对照（`single` 模式）**
   - `single` 允许工具：`read_dispatch`、`read_inventory`、`approve_substitution`（或同等本地核验记录）、`handoff`。
   - 使用同一订单、同一库存、同一替代规则、同一业务成功条件（合法交接 `LOT-C` 共 3 件且仅扣减一次）与同一整臂预算（沿用 `12` 步/模型调用、`12,000` Token、`180` 秒）；双 Agent 两角色共享该臂额度。
   - 允许其他合法动作顺序（如先读库存再读订单），不以固定步数作为评分。

4. **首期范围与兼容边界**
   - 首期仅在隔离 Fake CLI（`scripts/cooperative_handoff.py`）接入新任务及 `replay` / `compare` 只读回放，沿用固定轮转、预算与确认回合机制。
   - 原 `cold-chain-handoff-001-v1`（Fake `1.0`、ADR-060 `1.1`、ADR-061 `1.2`）及既有 SQLite/网页入口均保持不变；后续真实模型（优先 DeepSeek）或网页/持久化接入另行确认。

## 成功与失败夹具表

| 场景 | 输入 / 注入条件 | 预期终态与规则错误 | 库存与可见性要求 |
| --- | --- | --- | --- |
| 1. `single` 正常完成 | 读取订单/规则与库存，核验 `LOT-C` 后交接 | `SUCCESS / handoff_committed` | `LOT-C` 4 → 1，仅扣一次 |
| 2. `team` 双向协商完成 | 简报 → `LOT-C` 提案 → 协调员批准 → `handoff` | `SUCCESS / handoff_committed`，3 条定向消息送达 | `LOT-C` 4 → 1；早期回放不可见未送达消息 |
| 3. 缺批准强行交接 | 执行员在未收到 `approval_ref` 时调用 `handoff` | 拒绝为 `APPROVAL_REQUIRED` | 库存 0 变更 |
| 4. 提案或批准丢失 | 离线替身注入丢失提案或丢失批准消息 | `team` 无法满足交接条件（`APPROVAL_REQUIRED` / 未提交） | 库存 0 变更 |
| 5. 干扰批次 / 越权替代 | 提交或批准 `LOT-D`（`ICE-02-EXP`）或 `LOT-A` | 拒绝为 `FORBIDDEN_SUBSTITUTION` / `SHELF_LIFE_EXCEEDED` | 库存 0 变更 |
| 6. 过期/跨局/不匹配引用 | `handoff` 或 `approve` 携带伪造/跨局/批次不匹配引用 | 拒绝为 `INVALID_REFERENCE` / `RULE_VIOLATION` | 库存 0 变更 |
| 7. 越权工具与重复交接 | `coordinator` 读库存或已提交后再次 `handoff` | 拒绝为 `FORBIDDEN_TOOL` / `ALREADY_COMMITTED` | 无二次扣减 |

## 验收

1. 离线测试覆盖上表全部 7 类成功/失败夹具，证明无批准、错批次、错引用、丢消息均无法扣减库存。
2. 角色只读 `replay` 验证：`specialist` 在简报/批准送达前不可见对应信息，`coordinator` 在提案送达前不可见 `inventory_ref` 与库存明细。
3. 新任务 Fake CLI `pair`、`compare`、`replay` 独立运行通过，且旧 `cold-chain-handoff-001-v1` 用例与全部历史产物 SHA-256 保持不变。
