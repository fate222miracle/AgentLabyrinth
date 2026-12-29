# ADR-059 DeepSeek 官方接口准入

状态：GridWorld 探索性验证已获授权。正式扩展以试运行结果为准。
日期：2026-11-19

2026-12-17 实施补充。负责人指定京东云作为当前 DeepSeek 通道。下文记录原官方方案。京东云请求使用固定域名和独立凭据，平台沿用 deepseek 适配器并以带 jdcloud/ 前缀的模型 ID 区分来源。不同来源不互相替换或重试，预算、评测协议和免费批次保持原样。详见[系统优化记录](../learning/system-optimization-log.md)。

第一步只发起一局 DeepSeek Flash 真实第一关，固定本地工具、Seed 1、16 轮、300 秒、累计 160,000 Token、单次输出 2,048 Token。复用 Reference Runtime、局部观察和规则判定。模型调用官方 Chat Completions，Key 只从后端环境读取。采用官方支持的非思考模式和工具必选，以便每轮提供可校验动作。模型自己选择动作，平台不提供路线、访问记忆或隐藏布局。报告实际 Provider、用量和规则结果，隔离保存；费用未知时标为未知。无自动重试或换模型。

若通关，接入 DeepSeek Flash 直连作为明确选择的付费模型，复用既有模型传输、校验、回放和预算。产品入口按能力核对 ToolLab、GridWorld、实验和评审。能力、付费身份和来源从后端到页面一致。现有四个免费模型的固定批次和安全点权限边界继续按原协议。API Key 保持在本机环境。未获单独授权的真实评审或其他额外付费运行使用隔离替身验证。

来源：[DeepSeek Chat Completions](https://api-docs.deepseek.com/api/create-chat-completion/) 与 [Thinking Mode](https://api-docs.deepseek.com/guides/thinking_mode/)。

## 已实施和验收

真实试跑 7aac739d-1f48-457f-9916-3b767056e8e0 在第一关达到规则目标 [5,2]，8 次模型请求、8 个环境动作、0 次拒绝，耗时 8.353 秒，输入 26,512、输出 146 Token。原始试跑由既有 Runner 和评估器生成，校验后追加到正常 SQLite 回放。实际费用由 DeepSeek 账户记录确认，项目保存报告用量并标记未知费用。

配置存在时，正常目录显示 DeepSeek Flash · 官方按量计费。GridWorld 两关单次、首关 MCP 和有确认动作的恢复，ToolLab/BFCL、人工审批、成对实验和两种 Judge 路由均接入同一官方适配器。显式选择模型才发请求，仍按原权限、预算和动作校验。现有四模型批次保留固定名单。对照键仍包含供应商和配置，官方直连的模型结果与 AIHubMix 配置分组一致性规则照旧。

现有后端启动读取主项目 .env。手动启动时使用 uv run --env-file .env，或从启动进程环境提供 DEEPSEEK_API_KEY。密钥不进入模型元数据、日志、历史及网页。单轮工具调用禁用 DeepSeek 的思考模式，避免跨轮携带推理原文。GridWorld 和审批明确要求工具调用。DeepSeek HTTP 402 认作余额不足。

最终全量 Python 890 项，Web 单测 58 项，隔离 Edge 验收 11 项（含隔离 API 身份检查），前端类型检查、构建、定向 Mypy 与 Ruff 通过。Edge 证据 artifacts/playwright/eb983322-9d09-4acc-8f18-61768778bae9/results。正式网页只读验收核对模型选项、保存回放及零写请求。
