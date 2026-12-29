# ADR-051 V0.5 固定只读 MCP 资源

## 状态

V0.5 首片按负责人 2026-11-16 指示启动。基线为已推送的 V0.4 提交 `3a85789`。依据需求 V0.6 §13、§19。

## 首片

复用 ADR-012 的 ToolLab MCP 服务、现有 Streamable HTTP 和锁定的 MCP Python SDK 2.2.0。服务新增一个静态 URI `agentlabyrinth://toollab/return-policy-v1`，内容为短篇模拟退货政策，类型为 `text/plain`。官方 SDK 客户端通过 `resources/list` 发现资源，再显式 `resources/read`。资源来自固定文本，URI 无参数，由 SDK 精确匹配。[MCP Resources 规范](https://modelcontextprotocol.io/specification/2026-07-28/server/resources)。

客户端本轮只查看资源。正文是外部资料，后续将由宿主明确决定何时提供给模型。现有文档工具、任务证据与评分继续走原调用链。服务仅监听本机，沿用原命令。Domain、Runtime、产品 API、SQLite、历史契约与依赖均无新增变更。

验收包括 SDK 可列出并读取固定资源，读取不存在的资源返回协议错误，原工具仍可发现及调用。验收不需要模型密钥。

## 验证

2026-11-16，独立客户端与服务进程经本机 Streamable HTTP 实测通过。SDK 列出一份资源，读取 `text/plain` 正文，未知 URI 返回 JSON-RPC `-32602`。客户端同时发现并调用原文档工具。18 项 MCP、关联证据与模型准入定向测试通过，Ruff 和 Mypy 通过。验收不消耗模型用量。

服务仍用 `uv run --locked python -m packages.environments.tool_lab.mcp` 启动。可运行 `uv run --locked python -m pytest tests/unit/test_mcp_tool_lab.py -q` 复验 SDK 目录、正文、错误与原工具兼容性。

## 后续切片

已由 [ADR-053](ADR-053-toollab-simulated-write-approval.md) 承接模拟写入、审批和审计首片。

用一项写入模拟订单备注的任务，串起风险分级、人工授权与 Tool Audit Log。审批前后用同一个固定工具及参数，拒绝、过期及重复确认时核对最终状态和审计记录。暂定由平台策略根据工具身份决定风险，模型和 MCP 返回只提供数据。策略、暂停恢复、授权绑定、失效规则及审计字段需要单独给出可验收的 ADR，确认后接入。随后用合成不可信文档检验文本无法授予工具权限，并报告任务完成、误拦截和未经授权写入次数。
