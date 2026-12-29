# ADR-065 实验记录｜GridWorld 独立执行与 Redis 队列

2026-12-17 至 18 日，依据[需求 V0.6](../product/requirements.md)和 [ADR-065](../adr/ADR-065-gridworld-execution-services.md)。**保留原平台默认路径**。独立执行可以隔离历史读取，单个直连进程增加了等待第一步的时间。队列目前用于检验故障恢复，推广门槛尚未通过。

## 从网页到存档

只接受首关 `key-door-001-v1` 的 Fake 固定成功路线、本地工具和现有流式请求。没有向实验栈传入个人密钥。实验端口和卷独立，未用日常数据。

| 入口 | 分工 |
| --- | --- |
| [API](../../apps/api/main.py) | 实验模式限制写入口，模型列表只显示 Fake。直连、队列、线程开关互斥。浏览器仍收 trace、complete 或 error |
| [直连服务](../../apps/api/gridworld_worker.py) | 内部 HTTP 逐条传 Trace，最多接纳 16 局，一次运行一局。结果保存后发局 ID，API 复读终态并核对事件。失败不自动重发 |
| [队列](../../apps/api/gridworld_queue.py) | 独立 dispatch.sqlite3 保存请求指纹、预分配的局 ID、状态及待发送记录。API 派发和对账，Worker 按组领取。任务流只含局 ID。进度流立即发送首事件，再按动作批量发 |
| [EpisodeService](../../apps/api/service.py) | 接收已预留的局 ID。复用环境、运行时和评分，保留事件格式、提示词和角色可见范围 |
| [直连配置](../../compose.worker.yaml)与[队列叠加配置](../../compose.queue.yaml) | 两个 Compose 项目各用独立命名卷。仅发布本机 Web，Redis 开启 AOF，内部网络无宿主端口。Worker 和 API 共享本机实验卷 |
| [Dockerfile](../../Dockerfile)、[依赖](../../pyproject.toml)及[锁文件](../../uv.lock) | 已有 httpx 改为直接运行依赖。Redis 客户端锁定 5.3.1，仅队列镜像安装 worker 扩展 |

## 测量结果

用[独立负载客户端](../../scripts/benchmark_worker_lab.py)先检查 X-Worker-Lab，通过实际 Web 代理访问 HTTP/SSE。每轮预热一局，再以 8 并发跑 32 局，开始后每 25 ms 发起一次独立历史 GET，共 100 次。复用 [run_one](../../scripts/benchmark_gridworld.py) 校验成功、8 次决策、8 次动作及事件 ID 顺序，另校验同轮局 ID 不重复及历史内容。下表单位为局/分钟和毫秒，P95 指 95% 的请求在该时间内完成。

### 同机 Docker 对照

在同一台 Windows 主机上，容器 Python 3.12.16，三个项目独立卷，轮换顺序 ABC、BCA、CAB、ABC、BCA。每组 5 轮共计 480 局、1500 次 GET，表中是各轮指标的中位数及最小到最大范围，未固定总资源配额。不与此前宿主机直接运行的数字混算。

| 模式 | 吞吐 ↑ | 首事件 P95 ↓ | 整局 P95 ↓ | 历史 GET P95 ↓ |
| --- | ---: | ---: | ---: | ---: |
| A 同一事件循环 | 135.13 (110–139) | 940 (856–1107) | 4346 (4225–6877) | 3257 (3166–5892) |
| B 进程内独立线程 | 136.54 (117–141) | 566 (317–923) | 3955 (3689–5618) | 59.0 (52–81) |
| C 直连单 Worker | 138.61 (100–144) | 3368 (3104–5060) | 3771 (3478–5678) | 36.2 (30–60) |

C 相对 B 的历史查询 P95 降低约 38.6%，整局 P95 降低约 4.6%，吞吐只高约 1.5%，首事件等待增至约 5.95 倍。直连单进程按整局串行执行，后续请求需要排队。吞吐改善和首事件延迟都未达到 ADR 建议值。

### D 队列与多进程

初版 4 进程和第一次批量发送版 2 进程都出现过流式错误。后一次日志有 SQLite OperationalError，当时没有记录具体子码，无法据此认定根因。该次核对已接单 129 局均完成，客户端仍有失败。随后在 API 内串行化接单、保留 WAL 连接、批量回写消息编号并记录错误子码。12 月 17 日复测与 Python 回归重叠。18 日停止其他三个对照栈后尝试逆序复测，首组超时后修正等待逻辑，重新按 1、2、4 的顺序测试。表中每种规模每天各一轮，前后主机负载和初始库不同，不合并为可推广的性能基线。

| 时间 | Worker 数 | 吞吐 ↑ | 首事件 P95 ↓ | 整局 P95 ↓ | 历史 GET P95 ↓ |
| --- | ---: | ---: | ---: | ---: | ---: |
| 17 日 | 1 | 78.85 | 5924 | 6545 | 41.1 |
| 17 日 | 2 | 74.01 | 7099 | 8606 | 64.2 |
| 17 日 | 4 | 53.17 | 16596 | 18485 | 38.8 |
| 18 日修正等待后 | 1 | 92.45 | 4937 | 5558 | 27.1 |
| 18 日修正等待后 | 2 | 98.86 | 4845 | 6174 | 68.8 |
| 18 日修正等待后 | 4 | 59.24 | 13751 | 15162 | 27.3 |

修正后 96 个计时局、300 个 GET 均通过，三次抽查 XPENDING 为 0。四进程的吞吐和首事件都弱于两进程。下一步用同机关联的接单、领取、首事件、每次写锁等待、提交与回传耗时拆解长尾。暂不切换日常流量，不据此迁移 PostgreSQL。

本地证据目录 `artifacts/worker-direct-20261217/`。三组对照为 c8-轮号-模式号.json，模式 0/1/2 分别为 A/B/C。队列 17 日为 final-进程数.json。18 日失败在 dec18-4.err，修改后为 verify-进程数.json。文件中的计时数组和 ID 供本地复核，未上传。

## 故障复盘和保护范围

- 直连 Worker 停止时，新请求收到明确错误，无 trace 或 complete，没有自动回退重跑。已有局的 GET 仍返回相同结果。Edge 直连验收局 `ffdf98e9-1267-45de-be31-5672ae3b3f74`，刷新保持相同 ID。
- 17 日队列 4 个 Worker 压测结束瞬间曾有两条消息尚未确认。18 日复查，228 条调度记录与 228 条已结束记录数量一致，XPENDING 和 XLEN 都为 0。
- 18 日首次逆序复测的 4 个 Worker 组出现 SSE 错误，负载客户端提前结束，未计入吞吐。复核此时共 242 局完成，3 条 TimeoutError 对应的请求均有完整 59 条事件。下表由实验库的接单时间、首末事件时间戳和终态写入时间字段计算，跨容器时钟偏差未校准，单位秒。

| 请求 ID 前缀 | 接单到首事件 | 首事件至末事件 | 最大相邻事件间隔 | 接单到终态记录 |
| --- | ---: | ---: | ---: | ---: |
| 642f0eab | 13.46 | 55.37 | 54.81 | 68.84 |
| 7e2c2810 | 28.87 | 40.61 | 39.67 | 69.49 |
| 9e605b6e | 27.79 | 41.38 | 40.82 | 69.18 |

旧转发程序从接单后固定等 65 秒，即使已收到部分事件也会超时。修正后，只有通过本局 ID 和连续序号校验的新事件才可刷新 65 秒空闲倒计时，连接总等待最多 365 秒，原任务仍限 300 秒。压测客户端单次读取超时由 60 改为 75 秒，避免先于服务端断开。这解决了活跃任务被固定窗口切断的情形。**长达 55 秒的执行停顿仍需分段计时排查**，不能将相邻事件间隔直接当作数据库锁等待。

- 停 Worker、接单、确认 Redis 有一条待处理消息、重启 Redis、恢复 Worker 的实测局 `4ed3269e-8458-48e5-8253-c933334f5a27` 在旧窗口内通过。重发同一 request_id 和相同参数返回原局、相同 59 条事件。改参数重发触发校验错误，未开始新局。两个独立点击产生不同 ID，不在去重范围。
- 最多 32 条待执行任务，最老排队超 30 秒时拒绝新请求。先提交接单事务再派发。任务所有权依靠同机共享目录的排他文件锁，已提交结果可按 ID 对账。已标 running 又没有完整终态的孤儿局标为 interrupted，不自动重启。终态提交后确认消息，进度流末次写入后保留 120 秒。进度流缺失时只用同一局的已保存结果补齐后缀。
- 此实现只验证单机 Fake。仍缺跨主机租约和写入版本校验、完整崩溃矩阵、1/4/16 并发及 D 组交替五轮、统一 CPU/内存上限、分段写锁和提交耗时。执行进程数增加不保证性能提升。不能据此宣布外部操作恰好执行一次、浏览器自动续连、真实模型自动续跑或简历上的线上扩容收益。

## 最终版核对

- 最后一次改动前，完整 Python 测试 972 通过，见 full-final.log。修改等待机制后，[直连](../../tests/integration/test_gridworld_worker.py)和[队列](../../tests/integration/test_gridworld_queue.py)共 10 项专项通过，Ruff 和 Mypy 通过。保留一条 Starlette 依赖弃用提示。未将修改前的全套数字作为修改后全套。另用模拟时钟按上述三组首事件与终态时间运行转发器，三组均返回。13.46 秒后首次有进展、80.5 秒才再响应的负例触发空闲超时。该检查仅重现时间条件。
- 新镜像重启恢复验收局 `149338b3-88b7-40ea-a314-62e4e65dd581`。同参数重发返回同一局及完整事件，参数冲突被拒绝。最终 Edge 验收局 `352c8c34-9fd6-4f6e-a31f-31ac47e12cee`，首关成功，59 条事件，刷新按准确的详情 URL 回读同局，含刷新共一次 POST。前两次浏览器检查分别遇到导航时响应体失效、匹配到同前缀其他接口，已修正检查方式。最后一次清点为 346 条完成任务、346 条终态存档，XPENDING 和 XLEN 均为 0。已停三个对照项目，队列实验保留单 Worker。
- 本次无真实模型、MCP、日常数据迁移、Git 提交或推送。无最终全站浏览器回归或远端 CI。

<a id="queue-timing"></a>

## 12 月 18 日补测 · SQLite 接单与写入

**决策**　保留单机隔离实验，不向日常平台切流。先量化单写者成本。四个 Worker 之间会争用同一个 Episode 库，接单和终态标记还要写另一个调度库。没有调整 SQLite 同步级别、跳过安全点或增加新服务。

### 改动和量法

- [实验队列](../../apps/api/gridworld_queue.py)在同一台 Docker 主机上用高分辨率单调时钟记录 API 起点、接单完成、Worker 进入处理、运行权提交、执行与复核结束、调度终态提交、API 返回结果。只输出局 ID 和计时、数量，不输出事件正文。仅适用于共享时钟的单机容器。
- 以 SQLAlchemy 事件分别计量每局累计 BEGIN IMMEDIATE 和 commit 至连接归还。后者包含归还开销，不是纯磁盘时间。另测进度管道往返，包含最后通知。等待分派含排队及传输，API 返回点在组装最终 SSE 之前，最终用户侧时间以独立 HTTP 客户端为准。各子计时有嵌套，不能直接把各列 P95 相加。
- [基准客户端](../../scripts/benchmark_worker_lab.py)按局 ID 对齐两侧日志，剔除预热与无关局，拒绝重复、缺失和时间逆序。[回归](../../tests/integration/test_gridworld_queue.py)检查同一局仍有 10 次提交、冲突不影响合法邻项、存储异常整批回滚、满载与原请求重放、队列排空、进度和汇总边界。
- 撤回了取消 Redis 消息 ID 回写的方案。改用现有消息编号对账，接单时合并已经在等的请求，单个请求无需等待凑批。内存待接单队列有 32 项上限，持久队列仍按原 32 项和最老等待时间限制。提交前不发成功回执。入队等待不等于已接单，进程意外退出以持久记录为准。正常停机先排空待接单请求。
- 首次测试在 Windows 低精度时钟上读到 0 ms 写锁等待，已改用 perf_counter_ns，允许无等待的合法测量。首轮 4 进程基准每局平均执行与复核 2161 ms，进入写事务累计 1011 ms，提交至归还 928 ms，进度管道 30 ms。1、2 进程基准的平均进入写事务分别约 0.37、157 ms。写入竞争在这批样本中比进度推送更值得关注，不能据此确定前一天每次停顿的成因。

### 接单微基准

本机独立临时 SQLite 库，保持 WAL 连接，固定 24 个不同首关请求，按 1 条和 8 条分组，六轮交替先后，逐轮新库并检查 24 个不同局 ID 及 24 条 queued。只计调用 submit_batch 和提交事务的时间。24 条全部提交耗时中位数从 186.26 ms 降至 25.89 ms，约下降 86.1%。这是请求已同时就绪时的理想分组，未计排队、Redis、执行和网络。在线只合并已到达的请求，不能将这个百分比当作平台加速比。

### 同机 HTTP 测试

每轮 1 局预热，8 并发计时 24 局、100 次固定节奏 GET。每方案 1、2 个 Worker 各测一轮，4 个 Worker 各测三轮并取各轮中位数。共有 15 轮，360 个独立计时局、1500 个 GET。pre 是原单条提交，post 是已撤回的消息扫描，batch 是合并接单。4 进程前两种方案轮换，合并接单后测，最后两轮使用补上关闭排空的镜像。共享实验卷持续增长，未锁 CPU 和磁盘负载。以下只作诊断，尚未通过 ADR 推广门槛。除吞吐为局/分钟，耗时均为毫秒。

| 方案 | 进程 | 接单 P95 | 首事件 P95 | 整局 P95 | GET P95 | 吞吐 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| pre | 1 | 931 | 5501 | 6086 | 33 | 85.69 |
| batch | 1 | 298 | 7414 | 8017 | 56 | 77.29 |
| pre | 2 | 654 | 4594 | 5822 | 31 | 101.25 |
| batch | 2 | 295 | 3838 | 4862 | 46 | 110.79 |
| pre | 4 | 956 | 3869 | 6467 | 41 | 98.45 |
| post | 4 | 1458 | 4668 | 7278 | 34 | 84.85 |
| batch | 4 | 1504 | 3632 | 6250 | 48 | 100.79 |

4 进程 pre 与 batch 的吞吐范围分别为 75.01–107.15、97.56–105.71 局/分。相对原队列，合并后吞吐中位数只高约 2.4%，接单 P95 增加约 57%，历史 GET P95 增加约 18.5%。2 进程单轮看起来较好，1 进程整局变慢。这些观察不能证明稳定提速。合并策略只留在实验环境。下一步优先比较 2 进程与原线程路径，按每批实际请求数、接单等待、执行库写锁分组，控制初始库与资源。写锁仍占主要开销时再评估 ADR-064 的独立存储实验，不迁移日常库。

本地证据位于 `artifacts/queue-timing-20261218`，含 burst.txt、分轮 JSON 和对应的日志。以 pre-4、pre2-4、pre3-4 等命名，前缀后的数字为复测轮次，连字符后的数字是 Worker 数。使用对应日志复算时，请在集成根目录执行以下命令。

```powershell
$d = 'artifacts/queue-timing-20261218'
& .\.venv\Scripts\python.exe -m scripts.benchmark_worker_lab --summarize "$d/batch3-4.json" "$d/batch3-4.log"
```

复跑新一轮时，使用下方队列启动步骤，设置实验进程数后，在变更容器前保存日志。仅对当前实验端口使用。

```powershell
& .\.venv\Scripts\python.exe -m scripts.benchmark_worker_lab --port 4176 --runs 24 --concurrency 8 | Set-Content -Encoding utf8 "$d/recheck.json"
docker compose --env-file .env.example -f compose.worker.yaml -f compose.queue.yaml logs --no-log-prefix --no-color gridworker api | Select-String '^LAB_TIMING ' | ForEach-Object { $_.Line } | Set-Content -Encoding utf8 "$d/recheck.log"
& .\.venv\Scripts\python.exe -m scripts.benchmark_worker_lab --summarize "$d/recheck.json" "$d/recheck.log"
```

本轮 Ruff、Mypy 和 12 项专项通过，Starlette 一条弃用提示。未重跑全套或真实模型。最终恢复局 `02701113-aa1a-4c50-82b6-38d38c320cdb` 经过 Redis 重启、原请求重放及冲突验证。Edge 局 `61594c40-ab3f-4acf-bfe8-983c551bde1b` 收到 59 条事件，含刷新共一次 POST。实验库累计 723 个接单 ID 与完成存档逐一匹配，未确认数与队列长度均为零。实验栈恢复单 Worker，日常平台 19981 保持在线。

## 启停与复验

在集成项目根目录使用 PowerShell。使用 .env.example 隔离个人配置。首次启动队列用一个 Worker 初始化空卷，再扩容。只在实验栈空闲时运行[恢复检查](../../scripts/verify_worker_recovery.py)，它会短暂停掉该项目的执行进程并重启该项目的 Redis。

```powershell
# C 直连
$env:LAB_PORT = '4175'
docker compose --env-file .env.example -f compose.worker.yaml build gridworker web
docker compose --env-file .env.example -f compose.worker.yaml up -d --no-build --wait
& .\.venv\Scripts\python.exe -m scripts.benchmark_worker_lab --port 4175 --runs 32 --concurrency 8

# D 队列
$env:LAB_PORT = '4176'
docker compose --env-file .env.example -f compose.worker.yaml -f compose.queue.yaml build gridworker web
docker compose --env-file .env.example -f compose.worker.yaml -f compose.queue.yaml up -d --no-build --wait --scale gridworker=1
& .\.venv\Scripts\python.exe -m scripts.verify_worker_recovery
docker compose --env-file .env.example -f compose.worker.yaml -f compose.queue.yaml up -d --no-build --no-deps --wait --scale gridworker=2 gridworker
& .\.venv\Scripts\python.exe -m scripts.benchmark_worker_lab --port 4176 --runs 32 --concurrency 8
docker compose --env-file .env.example -f compose.worker.yaml -f compose.queue.yaml exec -T queue redis-cli XPENDING tutorial:v1 players
```

浏览器打开实验端口的 /gridworld，选择「钥匙与门 · 局部探索」、Fake、固定路线通关、本地工具。点一次开始，核对实时步骤，完成后刷新核对同一局。实验页共享原前端，其他菜单不代表实验栈开放相应写操作。A、B 对照使用直连配置，LAB_DIRECT 设为 0，LAB_THREAD 分别设为 0 和 1，用独立项目名与端口运行。

回退时先停发新任务，核对调度库 queued、running 以及 XPENDING 和 XLEN 均为零，随后停止对应实验栈。保留卷与日志，不复制到其他项目重跑。日常工作仍使用原平台。

```powershell
$env:LAB_PORT = '4175'
docker compose --env-file .env.example -f compose.worker.yaml stop
$env:LAB_PORT = '4176'
docker compose --env-file .env.example -f compose.worker.yaml -f compose.queue.yaml stop
```
