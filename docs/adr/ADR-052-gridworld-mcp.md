# ADR-052 V0.5 GridWorld MCP 接入

## 范围

负责人要求将 GridWorld 纳入 V0.5 MCP 范围并启动开发。ToolLab 用于验证文档读取与后续受控业务操作，GridWorld 用于验证局部视野下的可执行动作、规则反馈与可复现回放。Blender MCP 继续承载独立的资产制作演示。[MCP Tools 规范](https://modelcontextprotocol.io/specification/2026-07-28/server/tools)。

## 首片

GridWorld 提供独立的本机 MCP Streamable HTTP 入口，沿用锁定的 SDK。固定 `key-door-001-v1` 和 Seed 1。客户端通过 `tools/list` 发现 `gridworld_preview`，再通过 `tools/call` 提交最多 16 个按顺序排列的现有 ToolCall。空前缀返回初始视野，客户端可每次追加一个动作推进演示。

每次请求在独立内存环境重放此前缀，复用 `GridWorldEnvironment.reset`、`step` 和工具参数校验。返回最后一帧 Agent 可见 Observation 及通关状态。撞墙等规则拒绝按原环境返回；无效动作、超过动作预算或通关后还有动作由服务拒绝。客户端只提交动作，不提交地图或快照。服务在本机端口 8766 运行，预览动作仅影响当次内存环境。

验收覆盖真实 HTTP 工具发现和调用、本地与 MCP 的公开观察逐步相等、撞墙、非法动作、通关和重读。ToolLab 原服务和 V0.4 产品运行继续沿用各自的入口与评测约束。

## 运行与验证

启动命令为 `uv run --locked python -m packages.environments.gridworld.mcp`。在 MCP 客户端连接 `http://127.0.0.1:8766/mcp`，调用 `gridworld_preview` 时先提交 `{"actions":[]}` 读取出生点视野。将 `{"call_id":"1","name":"move_up","arguments":{}}` 追加到数组并再次调用，即可读到第一步的反馈。保留动作前缀即可复现，每次调用以固定起点独立执行。

2026-11-16 本机真实 Streamable HTTP 已验证。客户端发现工具，首帧看不到出口，撞墙一步保持原坐标，随后拾钥匙、开门并在总计 9 个动作后到达出口。重复相同前缀结果一致，重新读取空前缀回到初始视野。ToolLab MCP 原工具目录在原端口正常返回。GridWorld MCP、ToolLab MCP、环境及产品相关 68 项 Python 回归通过，Ruff 和 Mypy 通过。

## 后续切片

产品运行另设可选 MCP 传输。保持同一地图、模型、预算、可见信息与 Evaluator，将传输纳入 Trace 和对照配置。优先验证 Fake 单局的实时通关与失败回放，再验证断线、幂等和恢复。普通迷宫动作属于模拟环境内操作。人工审批与审计以独立的模拟业务写操作验收。产品传输、动作归属、断线与恢复按已确认的 [ADR-056](ADR-056-gridworld-mcp-product.md) 实施。
