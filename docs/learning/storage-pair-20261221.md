# 同镜像四进程对照与 PostgreSQL 迁移准备

2026-12-21 · [需求 V0.6](../product/requirements.md) §16、§29 · [存储评估](../adr/ADR-064-postgresql-storage-evaluation.md) · [执行服务](../adr/ADR-065-gridworld-execution-services.md)

**建议下一步在隔离栈验证 PostgreSQL 调度登记。** 本轮只替换单局存储，调度登记依旧在共享 SQLite，另有同机文件锁。云端目标及审批边界见 [ADR-066](../adr/ADR-066-cloud-postgresql-transition.md)。

## 冷启动故障与修复

首次从空卷同时启动四个 Worker，仅一个启动成功。两个在 dispatch.sqlite3 切 WAL 时退出，一个在 runs.sqlite3 首次配置连接时退出，均报 database is locked。失败栈未接受任务，已停止活动容器，旧卷保留。

- [初始化锁](../../apps/api/episode_lock.py)沿用已有 Windows 和 Linux 文件锁实现，每 50 ms 尝试一次，上限 15 秒。持有者退出或异常时由系统释放。锁等待超时显式失败。单局执行权仍立即拒绝重复领取。
- [调度](../../apps/api/gridworld_queue.py)与[存档](../../apps/api/gridworld_worker.py)各自使用一个共享目录锁，只保护初始化，避免空库 WAL 和迁移竞争。调度器等锁通过线程完成。PostgreSQL 单局建表仍沿用事务级 advisory lock。
- [历史读取](../../apps/api/service.py)在同一 SQLite 来源且无同名旧文件时跳过第二次状态查询。保留摘要校验、旧文件碰撞、独立存储冲突与安全点判断。[SQL 计数测试](../../tests/integration/test_sqlite_episode_product.py)断言正常单局读取只发一次 episode_records 查询。未单独测这条改动的时间收益。

## 固定条件

同一 Docker 引擎，12 个逻辑处理器，约 7.7 GiB 可用内存。以现有 PostgreSQL 实验后端镜像为底，覆盖当前 packages 与 apps/api 源码，两个实验共用同一构建。各自空卷、4 个 Worker、Redis 7.4、相同 Web 代理、首关 Fake 固定本地路线。两组保持在线，每次只向一组发压。每轮 1 局预热，8 并发 24 局计时，另以 25 ms 间隔安排 100 次对预热局的历史 GET。奇数轮先 SQLite，偶数轮先 PostgreSQL，各自跨轮保留数据。

[独立客户端](../../scripts/benchmark_worker_lab.py)检查实验标记、完成事件与 Trace ID 一致性、8 次模型决策、8 次动作、成功及查询与执行重叠。240 个不同的计时局 ID，1,000 次历史查询。两组调度库各 125 个唯一 completed，Redis 待确认数和任务流长度均为零。独立进程从各自存储逐一回读含预热在内的 250 局，每局成功、8 次决策与动作、59 个不重复事件 ID。8 个 Worker 的镜像 ID 均为 e67f52588102，重启计数均为 0。完成核对后已停止本轮新建的两个测试栈，保留卷。

| 轮 | 单局存储 | 局/分 | 首事件 P95 ms | 整局 P95 ms | GET P95 ms |
|---|---|---:|---:|---:|---:|
| 1 | SQLite | 59.41 | 6594.94 | 10495.31 | 57.19 |
| 1 | PostgreSQL | 79.10 | 4648.96 | 7566.26 | 35.00 |
| 2 | PostgreSQL | 87.35 | 4637.89 | 7884.55 | 279.53 |
| 2 | SQLite | 54.55 | 6268.96 | 11165.32 | 43.84 |
| 3 | SQLite | 68.48 | 7265.17 | 9475.15 | 60.30 |
| 3 | PostgreSQL | 112.65 | 3553.76 | 4982.80 | 43.33 |
| 4 | PostgreSQL | 114.40 | 3800.65 | 5989.24 | 30.91 |
| 4 | SQLite | 85.74 | 4239.34 | 6980.24 | 33.92 |
| 5 | SQLite | 72.34 | 5355.63 | 7730.67 | 44.06 |
| 5 | PostgreSQL | 106.98 | 3952.99 | 7172.79 | 29.49 |

按五个轮次各自指标的中位数比较。吞吐 68.48 → 106.98 局/分，提高 56.22%。首事件 6268.96 → 3952.99 ms，整局 9475.15 → 7172.79 ms，三项均 5/5 轮同方向。GET 44.06 → 35.00 ms，4/5 轮改善。PostgreSQL 组 500 次读取中有 22 次超过 150 ms，其中 21 次集中在第二轮，SQLite 组为 0 次。未捕获足够的读连接池和事件循环分段计时，不能确定尖峰成因。

## 时间花在哪里

按同机单调时钟，以每轮客户端 ID 关联 API 与 Worker 日志。单位为每轮 P95 的中位数，毫秒。不同阶段的 P95 不可相加。

| 阶段 | SQLite | PostgreSQL |
|---|---:|---:|
| 收到请求至调度登记 | 1987.51 | 2060.41 |
| 登记至 Worker 收到 | 4089.45 | 3197.02 |
| 收到至完成领取登记 | 1515.05 | 1716.62 |
| 领取至执行并回读终态 | 3508.85 | 1157.87 |
| 执行完至写回调度状态 | 1402.57 | 2421.17 |
| 登记完成至 API 准备返回 | 33.57 | 39.54 |

执行后写回仍包含打开调度库、更新和提交，无法把整段时间归因于单个锁。下一轮先把调度事务的等待、写入与提交分开计时，再比较两种调度后端。PostgreSQL 的 SELECT FOR UPDATE 和 SQLite 的 BEGIN IMMEDIATE 范围不同，不直接比较这两项作为纯锁等待。现有主站、其他容器和宿主机负载未锁定。未测实际云端往返、真实推理、CPU 秒/局、峰值内存或与线程模式的全部并发档位。不能由此推断主站或云端提速。

## 复验与证据

本地原始数据位于 `artifacts/storage-pair-20261221/`，含 shared.yaml、启动日志、run-{1..5}-{sq,pg}.json 和 sq.log、pg.log。原始数据不进 Git。按[上一轮实验启动步骤](postgres-jdcloud-20261218.md)为两组使用不同的新项目名、独立卷和端口。基础组合均为 compose.worker.yaml 与 compose.queue.yaml，PostgreSQL 组再加 compose.postgres.yaml。两边最后叠加同一份镜像覆盖文件，将 api 与 gridworker 指向同一包含 worker 和 postgres 扩展的后端镜像。使用 .env.example，启动加 `--scale gridworker=4`。逐轮调用下列命令，按实际轮次换端口与文件名。Docker 日志用 `compose logs --no-color --no-log-prefix api gridworker` 导出，保留 LAB_TIMING 开头的行。

```powershell
python -m scripts.benchmark_worker_lab --port 4286 --runs 24 --concurrency 8
python -m scripts.benchmark_worker_lab --port 4287 --runs 24 --concurrency 8
python -m scripts.benchmark_worker_lab --summarize artifacts/storage-pair-20261221/run-1-pg.json artifacts/storage-pair-20261221/pg.log
python -m pytest -q tests/integration/test_gridworld_queue.py tests/integration/test_gridworld_worker.py tests/integration/test_sqlite_episode_product.py tests/integration/test_checkpoint_resume.py tests/integration/test_extended_checkpoint.py tests/integration/test_gridworld_product.py tests/integration/test_gridworld_mcp_product.py
```

实际集成目录使用 Python 3.12.16 和已有项目依赖，83 项通过，保留 Starlette 弃用提示。六个修改文件通过 Ruff、格式检查和 Mypy（follow-imports=silent）。另在隔离副本用四个独立进程同步启动五轮，十份空库均通过 WAL、表和完整性检查。没有跑全量 CI、真实模型或正式迁移。
