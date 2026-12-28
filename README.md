<p align="center">
  <img src="apps/web/public/brand/fox-mark-512.png" alt="AgentLabyrinth 狐狸 Logo" width="88" height="88">
</p>

<h1 align="center">AgentLabyrinth</h1>

<p align="center"><strong>运行、回放和比较工具型 AI Agent</strong></p>

<p align="center">
  <a href="#快速开始">快速开始</a> ·
  <a href="#架构与执行流程">架构与执行流程</a> ·
  <a href="#复现实验">复现实验</a> ·
  <a href="#文档与贡献">文档与贡献</a>
</p>

AgentLabyrinth 是一个在本机运行的 Agent 测试台。逐步查看 Agent 读到了哪些资料、调用了什么工具，以及环境如何响应。用同一道任务比较模型或运行配置，核对一次改动是否改善了结果。

![AgentLabyrinth 的执行回放，显示工具调用、答案和引用证据](docs/design/ui-workspaces-20261103/fake-delivery.png)

## 快速开始

需要 **Python 3.12**、[uv](https://docs.astral.sh/uv/) 和 **Node.js 22.21+**。第一次运行使用 Fake 模型，无需 API Key。

~~~bash
git clone -b codex/home-integration https://github.com/fate222miracle/AgentLabyrinth.git
cd AgentLabyrinth
uv sync --locked
npm --prefix apps/web ci
~~~

在仓库根目录开两个终端，分别启动 API 和 Web。

~~~bash
uv run --locked python -m uvicorn apps.api.main:app --host 127.0.0.1 --port 8000
~~~

~~~bash
npm --prefix apps/web run dev -- --host 127.0.0.1 --port 5173 --strictPort
~~~

打开 [本机工作台](http://127.0.0.1:5173/)，从「任务库」挑一道 ToolLab 任务，在「执行工作台」选择 **Fake** 并开始运行。完成后点击执行路径中的任一步，检查当轮的工具调用和反馈，再回看提交的答案及证据。

也可以进入 [GridWorld](http://127.0.0.1:5173/gridworld)，回放 Agent 在局部视野下拾取钥匙、开门并走到目标的过程。

<details>
<summary>配置真实模型</summary>

参考 [.env.example](.env.example) 在仓库根目录创建 `.env`。使用 DeepSeek 官方接口时填写 `DEEPSEEK_API_KEY`，使用 AIHubMix 时填写 `AIHUBMIX_API_KEY`。只需填写自己使用的服务。

使用京东云时，保留示例中的 `JDCLOUD_BASE_URL` 和 `JDCLOUD_MODEL`，填写 `JDCLOUD_API_KEY`。重启 API 并刷新页面后，可手动选择 **京东云 · deepseek-v4.1-flash-1214-a** 或目录中其他已配置的线路。目录只检查配置，实际可用性及费用以京东云账户为准。

用以下命令启动或重启 API。

~~~bash
uv run --locked --env-file .env python -m uvicorn apps.api.main:app --host 127.0.0.1 --port 8000
~~~

在工作台或单 Agent GridWorld 的模型菜单中选择 **DeepSeek Flash · 官方按量计费**，点击「开始运行 Episode」。密钥由本机后端读取。选择模型和查看历史免费，启动运行或发起模型评审会产生官方 API 用量。

也可以在 PowerShell 中运行下面的示例，通过本机 API 让 DeepSeek 查询模拟订单。执行一次会启动一局付费运行，可能包含多次模型调用。

~~~powershell
$episode = Invoke-RestMethod -Method Post -Uri 'http://127.0.0.1:8000/api/v1/episodes' -ContentType 'application/json' -Body '{"provider":"deepseek","model":"deepseek-flash","task_id":"order-status-001","token_budget":8000}'
$episode.artifact.evaluation
~~~

</details>

## 功能

- **复盘执行。** 在 ToolLab 中追踪订单查询、文档阅读与证据提交，核对工具参数、环境反馈和规则评分。
- **比较结果。** 在同一任务上对照模型或运行配置，查看任务结果、已报告的 Token 和耗时。
- **观察环境。** 用二维或三维 GridWorld 回放迷宫动作。支持 MCP 的任务还可沿 Trace 查看工具调用与返回。
- **回查历史。** 重新打开保存的运行，在支持恢复的流程中从已确认的进度继续。

## 架构与执行流程

```mermaid
flowchart LR
    UI["React 工作台"] -->|"提交任务"| API["FastAPI"]
    API --> Run["单次运行与预算配置"]
    Run --> RT["Runtime"]
    RT <-->|"请求与动作"| Model["Fake 或模型服务"]
    RT --> Check["工具与参数校验"]
    Check -->|"本地或 MCP HTTP"| Env["任务环境"]
    Env -->|"可见反馈"| RT
    Run -->|"执行结束后独立评分"| Eval["Evaluator"]
    RT --> Trace["Trace 事件"]
    Eval --> Trace
    Trace -->|"SSE 实时事件"| UI
    Run -->|"安全点与结果"| DB[("SQLite")]
    DB -->|"只读回放"| API
```

从 [运行入口](apps/api/main.py) 进入 [单次任务编排](packages/application/runner.py)，再看 [Runtime 选择](packages/runtime/factory.py)。手写、LangGraph 和 PydanticAI 适配器共用任务与事件约定。MCP 用于支持该传输的工具，SSE 把执行事件送到浏览器。回放读取已经保存的轨迹，无需重新调用模型。

## 复现实验

安装依赖后，在仓库根目录运行以下两项实验。两者均无需密钥。

~~~bash
uv run --locked python -m scripts.context_ablation
uv run --locked python -m scripts.benchmark_batch_reads
~~~

**上下文越短，累计输入就越少吗？** 第一条命令在两个 Runtime、两道任务、两个种子和三种上下文策略下运行 24 局。下表展示固定 Fake 策略在 `order-status-007` 上的结果。四个 Runtime 与种子组合分别得到相同的单局数值。

| 可见工具历史 | 实际工具路径 | 步数 | 累计消息字节 | 规则判定 |
| --- | --- | ---: | ---: | --- |
| 完整历史 | 搜索 → 阅读 → 提交 | 3 | 2,984 | 通过 |
| 最近一轮 | 搜索 → 阅读 → 搜索 → 阅读 → 搜索 | 6 | 5,562 | 达到步数上限 |
| 最近两轮 | 搜索 → 阅读 → 提交 | 3 | 2,984 | 通过 |

窗口缩到一轮时，模拟策略无法同时看到检索和阅读结果，重复调用抵消了每轮裁剪的收益。字节按每次请求的消息 JSON 累加。实验没有测量真实模型能力或账单。运行后可按报告中的 Episode ID 查阅同目录下的完整 Trace。

第二条命令用临时 SQLite 数据库测量中断后的批次列表读取，报告 SQL 次数、中位数和 P95。[实验记录与复现边界](docs/learning/catalog-and-batch-reads-20261227.md)解释了为什么只在存在旧文件时才需要额外的冲突检查。

## 独立场景预览

打开 **GridWorld → 风邮岛**（`/gridworld/windpost`）即可全屏探索[风邮岛 · 暮色归航](assets/windpost-island/README.md)。九个视角支持昼夜切换和暂停。场景按需加载，与雾港的任务执行和回放相互独立。

## 文档与贡献

- [需求与路线图](docs/product/requirements.md)
- [工程成果与下一阶段验证计划](docs/research/engineering-evidence-20261227.md)
- [贡献指南与质量检查](CONTRIBUTING.md)
- [反馈问题](https://github.com/fate222miracle/AgentLabyrinth/issues)

本开发分支包含工具审批、双 Agent 冷链协作和三 Agent 雾港。参见[双机接续与雾港启动](docs/handoffs/workstation-sync.md)和[架构优化进度](docs/tasks/async-execution-roadmap.md)。
