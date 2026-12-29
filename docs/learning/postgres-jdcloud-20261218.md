# PostgreSQL 存档与京东云单次运行验收

2026-12-18 · 本地集成工作区。两个入口独立，未提交或推送 GitHub。

| 入口 | 能做什么 | 写入位置 |
| --- | --- | --- |
| [主站 GridWorld](http://127.0.0.1:19981/gridworld) 和 [执行工作台](http://127.0.0.1:19981/workbench?mode=single) | 展开「修改任务与配置」，在「运行模型」选择 GPT-6 Astra A/B 或 Claude Fable 5.1 B/C。点击开始才发请求，可能计费 | 保持原 SQLite |
| [离线实验栈](http://127.0.0.1:4177/gridworld) | 选择钥匙与门第一关、Fake、固定路线、本地工具。完成后刷新核对 ID | PostgreSQL 保存单局，Redis Streams 传递工作和进度，调度登记仍用独立 SQLite |

## 从源码定位

- 从 [lab_service](../../apps/api/gridworld_worker.py) 和 [EpisodeService](../../apps/api/service.py) 看存储注入。日常服务沿用原配置。实验 API 和执行进程同时显式启用两个实验开关才可使用 [PostgresEpisodeStore](../../packages/infrastructure/postgres_episode_store.py)。[队列计时](../../apps/api/gridworld_queue.py) 识别 PostgreSQL 行锁，首次插入冲突等待不包含在行锁计时内。
- [共享 SQL 存档校验](../../packages/infrastructure/sqlite_episode_store.py) 复用身份、摘要、历史前缀与终态不可覆盖规则。每个 ID 一行，首次插入冲突则在同一事务内锁行复查。相同记录重放不写入，旧版本和分叉拒绝。事务失败向上传递，禁止自动换库或补跑。每个进程最多三个连接，锁等待 5 秒，语句上限 15 秒。数据库故障后要先按 ID 核对完成状态。
- [Dockerfile](../../Dockerfile)、[pyproject.toml](../../pyproject.toml) 和 [uv.lock](../../uv.lock) 为实验镜像增加可选 psycopg 3.3.10。[Compose 覆盖文件](../../compose.postgres.yaml) 与[初始化脚本](../../scripts/init_postgres_lab.sql) 创建独立网络内的数据库、随机凭据卷和非超级用户。应用只读挂载凭据，数据库端口不发布到宿主机。开发账号有建表权限，正式环境需拆分建表与运行权限。
- 模型从 [App.tsx](../../apps/web/src/App.tsx) 的单次配置进入。[前端契约](../../apps/web/src/apiContracts.ts)、[请求校验](../../apps/api/schemas.py)、[模型配置](../../packages/domain/models.py) 约束来源与路由。服务端固定京东云域名，复用现有 JDCLOUD_API_KEY。JDCLOUD_MODEL 保持原 DeepSeek 选择。无 Key 或地址不匹配时隐藏新选项并拒绝调用。
- [京东云适配器](../../packages/providers/jdcloud.py) 把工具调用和结果按 ID 转换为两种原生历史。GPT 走 Responses，关闭存储并在迷宫要求工具。Claude 走 Messages，使用自动选工具，不转存思考块。Claude 仍可能只返回文本并提前停止。两条路径共用[请求异常与动作校验](../../packages/providers/aihubmix.py)。缺失用量、截断、参数无效均报错，不自动换线路。温度沿用网关默认，当前无法据此保证跨渠道采样条件一致。
- [运行会话](../../packages/runtime/session.py) 保留京东云来源和未知费用。EpisodeSummary、RunDelivery、traceSteps 更新结果与失败提示。新路由不进入固定四模型批次、审批、Judge、冷链和雾港。

## 证据与限制

[数据库自检](../../scripts/verify_postgres_lab.py) 使用同一 Fake Episode 并发首次保存，模拟提交前中断、拒绝旧进度与分叉、连接重建后从中段续跑、终态重放及摘要不匹配。续跑保留原事件前缀且模型调用总数相同。摘要故障用读回替身注入，未破坏数据库。续跑走内部执行路径，网页实验没有开放手动续跑。数据库重启前后核对 3b0a877c-caf6-4e26-aa96-33f0a096aae6 全部 artifact 内容一致，fsync 和 synchronous_commit 均开启。Edge 实跑 59 个事件，刷新合计仅一次 POST。

本机 8 并发，每组 24 局、100 次历史读取。下表按首轮和复测排列，单位分别为局/分钟和毫秒。首轮单进程有明显异常，原因未确定。压测期间使用初版隔离镜像，之后去掉了多余的 Fake 场景文件写入，最终镜像仅复验功能。

| 执行进程 | 吞吐 | 完成 P95 | 读取 P95 |
| --- | --- | --- | --- |
| 1 | 64.21 / 72.22 | 10435 / 7591 | 4065 / 59 |
| 2 | 106.93 / 91.54 | 4899 / 6838 | 53 / 46 |
| 4 | 117.98 / 152.52 | 6317 / 4367 | 65 / 64 |
| 8 | 74.91 | 8268 | 65 |

同日 SQLite 队列旧样本四进程 84.85 局/分钟、读取 P95 24 ms。两次环境与测量时段不同，未满足 ADR-065 的五轮交替比较条件。下一项建议固定四进程，在最终镜像交替测两种库五轮，分解读取排队和事务时间。没有正式迁移、双写或跨主机执行权保证。

[京东云测试](../../tests/integration/test_jdcloud_product.py) 对四条路由模拟完整八步迷宫，验证工具 ID 与用量、分叉配置拒绝、思考块隔离和落库。另用真实京东云 gt-6-as-a 与 cl-fa-5-1-b 各请求一次，均正确调用 record_check 并给出 318。报告输入/输出 Token 分别为 145/18、404/50。未用新适配器实跑整局或验证另两条线路的付费请求，网关回包不能独立证明上游模型身份。

后端专项 124 项、网页单元测试 60 项通过，Mypy 78 个源文件、修改范围 Ruff、前端类型检查和构建通过。Edge 在主站两页均见 10 个选项，默认 Fake，拦截 POST 核对 GPT A、Claude B 选型，未额外调用。保留 Starlette 弃用提示和前端分块体积提示。未执行完整 CI。

## 复验

在集成项目目录用 PowerShell 执行。初次下载中断时经宿主机逐层校验后导入官方 PostgreSQL 镜像，最终后端使用正常 Compose 构建。使用示例环境文件，勿把日常密钥注入实验栈。

```powershell
$env:LAB_PORT = '4177'
$lab = @('compose','--env-file','.env.example','-f','compose.worker.yaml','-f','compose.queue.yaml','-f','compose.postgres.yaml')
docker @lab build gridworker web
docker @lab up -d --wait --no-build
Get-Content -Raw scripts/verify_postgres_lab.py | docker @lab exec -T gridworker python -
.\.venv\Scripts\python.exe -m scripts.benchmark_worker_lab --port 4177 --runs 24 --concurrency 8
```

停止实验栈用 `docker @lab stop`。保留凭据和数据卷。日常主站不依赖实验栈。
