# AgentLabyrinth 微服务组件选型与拆分边界

2026-12-27 · 技术调研 · 本机 `codex/run-diagnostics`，基线 `fccf6d6` 加工作区现有改动。本文不修改 [V0.6](../product/requirements.md) 或既有 ADR，不代表新基础设施已获批准。另一台电脑的数据库改动尚未在本机核对，不假设其技术选型、表结构和事务能力。

## 结论

**保留模块化单体，优先验证可观测性。第一个值得独立运行的候选是对照实验执行器。** Web 和 API 继续对接，单局实时运行继续走原路径，已有 MCP 文档服务充当真实跨进程样本。待有长任务必须跨 API 重启运行、用户并发导致排队、或执行环境需要隔离的证据，再拆执行进程。单独运行 Worker 也可以和 API 共用代码仓库、版本与发布流程，先验证进程隔离是否解决问题。

微软的[微服务架构说明](https://learn.microsoft.com/en-us/azure/architecture/guide/architecture-styles/microservices)与[领域边界分析](https://learn.microsoft.com/en-us/azure/architecture/microservices/model/domain-analysis)强调独立部署、业务能力和低耦合。按这个标准，评估拆分的关键是某个边界能否独立失败、恢复、扩容和演进。每多一个网络边界就要承担超时、版本兼容、身份校验和故障定位成本。

需求 §3.3 当前不追求大规模分布式调度。§16 对 V0.1 有明确限制，后续引入 Compose、OpenTelemetry、Prometheus / Grafana 仍要求有明确需求。§0.3 要求核心接口、数据或基础设施变化先走决策流程。以下路线按问题排序，不作为新的版本承诺。

## 1. 本机现状与证据

```mermaid
flowchart LR
    W["React 工作台"] -->|"HTTP 请求"| A["FastAPI"]
    A -->|"SSE 实时事件"| W
    subgraph P["同一 API 进程"]
      A --> S["单次 Episode"]
      A --> J["实验 Job 调度 · 2 个槽位"]
      A --> B["GridWorld 固定批次 · 本进程互斥"]
      S --> R["执行、预算与工具校验"]
      J --> R
      B --> R
      R --> E["环境与独立规则评分"]
    end
    R -->|"模型请求"| M["Fake 或供应商适配器"]
    E -->|"仅指定文档工具"| T["本机 ToolLab MCP 服务"]
    P --> H["已有计划、安全点、轨迹与结果"]
    A -->|"历史只读查询"| H
```

| 观察 | 代码依据 | 对选型的影响 |
| --- | --- | --- |
| 单次运行和浏览器连接已经分离，但事件队列与后台任务还在同一进程 | [stream_episode](../../apps/api/main.py#L239) 使用 asyncio.Queue、create_task 和 _stream_runs | 浏览器断线可凭已收到的 ID 查询。若迁出执行器，还需保证跨进程事件顺序、慢客户端处理、断流补读与终态查询 |
| 实验计划先保存，再启动任务。实验之间并行，每个实验内串行 | [调度入口](../../apps/api/main.py#L86)、[ADR-021](../adr/ADR-021-durable-experiment-acceptance.md)、[ADR-016](../adr/ADR-016-experiment-control-regression.md) | 已有异步任务语义，适合优先拿 Experiment Job 做隔离试验。保留每个 Episode 结束时才暂停或取消的行为 |
| 运行中任务字典、恢复集合、固定批次锁都只在进程内有效 | [任务控制](../../apps/api/main.py#L587)、[服务状态](../../apps/api/service.py#L239)、[批次启动](../../apps/api/service.py#L1181) | 多开 API 进程可能分别放行任务、误判中断、重复受理恢复。固定批次不能直接照搬实验调度 |
| MCP 为固定回环地址的只读工具 | [适配器与服务](../../packages/environments/tool_lab/mcp.py)、[ADR-012](../adr/ADR-012-mcp-network-pilot.md) | 搜索和阅读已有网络边界，提交与评分保留本地。可先测网络耗时、故障隔离和链路传播 |
| 模型目录已有线程锁和缓存，成功 300 秒、失败 30 秒 | [模型目录](../../apps/api/service.py#L406) | 当前缺少引入共享缓存的证据。目录可见性、模型许可和实际调用成功分别统计 |
| 已有业务事件和预算约束 | [Trace](../../packages/application/trace.py)、[预算](../../packages/runtime/handwritten/budget.py)、[ADR-025](../adr/ADR-025-experiment-token-budget.md) | 工程监控不能替代回放。单实验预算不能自动约束多执行器共用的模型账号 |

### 实测：为什么不直接增加 API 进程数

[已有集成测试](../../tests/integration/test_experiment_jobs.py#L319)覆盖单进程中两个实验执行、第三个等待。另用两个独立 Python 进程运行当前 `_run_experiment_job`，每个进程各提交三个模拟任务，在执行入口阻塞，等父进程读完两个结果后再释放。

| 本机观察 | 进程 A | 进程 B | 合计 |
| --- | ---: | ---: | ---: |
| 已进入执行函数 | 2 | 2 | 4 |
| 仍在等待 | 1 | 1 | 2 |

两个子进程均正常退出。探针只替换执行服务，不经过 HTTP、真实任务认领、持久化或模型。它验证了当前信号量的作用域，不能据此声称真实环境发生了重复执行或重复计费。[FastAPI 多进程说明](https://fastapi.tiangolo.com/deployment/concepts/)解释了不同进程的内存隔离。复现脚本见文末。

## 2. 微服务需要的能力与本项目选型

下表区分必需能力和可选产品。已有库能完成的工作，先沿用现有实现。

| 能力 | 常见选择 | AgentLabyrinth 的建议与触发条件 |
| --- | --- | --- |
| 服务边界与契约 | FastAPI、Pydantic、OpenAPI、契约测试 | **保留。** 把 Job 受理、执行、结果查询的责任写清楚。先验证旧请求和历史兼容，无需为内部函数引入 gRPC |
| 同步通信与推送 | HTTP、SSE、MCP、gRPC | **保留。** SSE 用于浏览器单向进度，MCP 用于工具调用。只有大量内部调用且测到序列化瓶颈时才评估 gRPC |
| 统一入口与负载均衡 | Nginx、Traefik、Kong | **按需。** 对外多入口、HTTPS、统一限流时先选一个反向代理。代理应透传 SSE，测试首帧、空闲超时与断流，避免自动重放付费 POST。[网关职责](https://learn.microsoft.com/en-us/azure/architecture/microservices/design/gateway)和 [Nginx 缓冲规则](https://nginx.org/en/docs/http/ngx_http_proxy_module.html) |
| 注册发现与配置 | 环境变量、Compose DNS、Nacos、Consul | **本机保持固定地址。** 少量容器可用 [Compose 服务名](https://docs.docker.com/compose/how-tos/networking/)。只有大量动态实例或跨机配置治理需求才考虑 [Nacos](https://nacos.io/en/) |
| 身份、授权和密钥 | 同源限制、OIDC、按资源授权、独立密钥管理 | **局域网或公网开放前必须补齐。** 现有 [Origin 检查](../../apps/api/main.py#L68) 只限制浏览器来源。用户身份、运行归属、费用权限须由服务端校验。密钥不放前端、队列和日志。[Compose 密钥](https://docs.docker.com/compose/how-tos/use-secrets/) |
| 后台执行与消息投递 | 单独 Worker、RabbitMQ、Celery、Redis Streams | **先评估单个实验执行器。** 需要跨进程排队、确认和削峰时优先对比 RabbitMQ。Celery 是任务框架，RabbitMQ 是消息代理，两者承担不同职责 |
| 工作流与事件流 | Temporal、Kafka | **暂缓。** 跨天审批和多服务补偿出现时再评估 [Temporal](https://docs.temporal.io/)。多个独立消费者需要长期订阅、回放大量事件时再评估 [Kafka](https://kafka.apache.org/intro)。现有轨迹回放不要求事件流集群 |
| 状态所有权与一致性 | 单一写入者、请求去重、租约、事务发件箱 | **拆前明确。** 运行计划、认领、结算、终态各自谁能写，旧执行器失效后谁能接管。只列跨模块要求，不给另一台电脑指定表结构 |
| 隔离、限流与重试 | 独立并发池、超时、熔断、退避 | **优先验证。** 控制与查询请求不应被慢模型堵住。按供应商控制并发，预算未知时保守停止，避免网关、任务框架、SDK 多层重试。[故障隔离](https://learn.microsoft.com/en-us/azure/architecture/patterns/bulkhead)及 [AWS 重试指南](https://aws.amazon.com/builders-library/timeouts-retries-and-backoff-with-jitter/) |
| 日志、指标与调用链 | OpenTelemetry、Prometheus、Grafana、Jaeger 或 Tempo | **最适合先做试验。** 先输出少量本地耗时和关联字段。需要跨进程查询时接入一个追踪后端，持续采集和看板再按需增加 |
| 构建、部署与服务治理 | GitHub Actions、Docker Compose、Kubernetes、服务网格 | **保留 CI，Compose 有条件采用。** 多机副本、滚动发布与动态伸缩成为实际需求后再评估 [Kubernetes Service](https://kubernetes.io/docs/concepts/services-networking/service/)。现阶段暂缓集群和服务网格 |

## 3. 建议按三个问题推进

### A. 一次运行慢在哪里？

现有 Trace 回答“模型做了什么、读到了什么、为什么失败”。工程监控要回答“在哪排队、哪个请求慢、哪个进程出错”。两者用已有的运行 ID 关联。业务事件按原顺序完整保存，监控数据可以采样和关闭。

1. 在隔离 Fake 环境比较同一任务、相同种子和预算下的本地调用与本机 MCP 调用。分别记录 Job 排队、模型等待、参数校验、工具往返、结果保存、API 到浏览器首帧，以及不含模型响应的 Runtime 调度开销。需求 §14 的 100 ms 目标只用于对应的调度口径，不能套到整次网络请求。
2. 先用现有日志记录基线。确需跨进程定位后再试 [OpenTelemetry Python](https://opentelemetry.io/docs/languages/python/instrumentation/) 的本地导出，在信任边界内验证 [traceparent 传播](https://opentelemetry.io/docs/concepts/context-propagation/)。浏览器 SSE 和 MCP Streamable HTTP 是两段独立通信。不能默认 SDK、异步队列或外部模型供应商会自动延续同一条调用链。
3. 若要聚合多进程数据，可试 [Collector](https://opentelemetry.io/docs/collector/) 转发到一个追踪后端。长时间观察趋势再用 [Prometheus](https://prometheus.io/docs/introduction/overview/) 与 Grafana。指标标签只用环境、操作类型、受控错误类别等有限集合。运行 UUID、调用 ID 进经筛选的日志或跨度，避免[标签数量膨胀](https://prometheus.io/docs/practices/naming/)。按[遥测敏感数据建议](https://opentelemetry.io/docs/security/handling-sensitive-data/)默认不采集密钥、请求正文、提示词、文档和答案。
4. 验收时比较开启和关闭观测后的相同任务，核对动作、评分、预算和业务事件顺序。关停采集端时主路径仍应完成。报告样本数、中位数、P95 和失败数，分别披露冷启动和稳定状态。

### B. 哪个进程值得先拆？

首选**后台对照实验**。它已经有长期任务 ID、已冻结计划、状态查询和显式暂停恢复。第一阶段只迁移异步实验 Job，保留单局 SSE、同步调用和 GridWorld 批次的原语义。

```mermaid
sequenceDiagram
    participant U as 浏览器
    participant A as API
    participant J as 任务状态与计划
    participant W as 实验执行器
    U->>A: 显式提交实验
    A->>J: 校验并保存冻结计划和任务
    J-->>A: 受理成功
    A-->>U: 202 与实验 ID
    W->>J: 认领一个可运行任务
    J-->>W: 冻结配置与执行权
    W->>W: 运行一个 Episode 并评分
    W->>J: 按执行权保存进度，检查暂停或取消
    U->>A: 只读查询
    A->>J: 查看已保存状态
    J-->>A: 当前状态或终态
    A-->>U: 展示进度与回放入口
```

以上是候选流程。任务状态与计划是逻辑职责，具体由现有存储接口或内部 API 提供，需与数据库工作同步。不要让 API 的原调度器和新 Worker 同时领取一份任务。切换回旧模式前先停止新认领并核对在途任务。

| 候选 | 收益 | 成本与选择条件 |
| --- | --- | --- |
| 进程内 asyncio | 当前最简单，复用已有暂停、预算和恢复 | 维持默认。依赖单进程生命周期，无法保证 API 重启时执行不中断 |
| 单个独立 Worker 主动认领 | 能隔离 API 重启，无额外消息代理 | 推荐首个原型。前提是能可靠认领、续期、识别旧执行器和处理未知结果。若底层不具备这些能力就先做故障测试 |
| RabbitMQ + Python 消费者 | 排队、背压、手动确认，支持多个消费者 | 多 Worker 与积压成为瓶颈时再比较。要处理发布确认、消费确认、重复投递、死信和监控。[可靠性](https://www.rabbitmq.com/docs/reliability)及[两种确认的区别](https://www.rabbitmq.com/docs/confirms) |
| Celery + RabbitMQ 或 Redis | 复用任务框架与运维工具 | [官方 FAQ](https://docs.celeryq.dev/en/stable/faq.html)明确不支持原生 Windows。若后续采用 Linux 执行环境，先验证现有 asyncio 执行器、[确认语义](https://docs.celeryq.dev/en/stable/userguide/tasks.html)和 [Redis 可见性超时](https://docs.celeryq.dev/en/stable/getting-started/backends-and-brokers/redis.html) |
| Temporal | 支持跨进程恢复长流程 | 现有检查点与工作流历史可能重复。确定需要长周期人工审批、定时等待或补偿后再评估。[Activity 仍需幂等](https://docs.temporal.io/activity-definition) |

**最关键的故障场景**是供应商可能已接受一次计费调用，执行器却在保存响应前退出。消息重新投递不能证明第一次没有执行。即使内部任务去重成功，外部调用也可能重复。应保留未知状态，优先查证，不能自动补跑并把未知用量按零处理。

如果引入消息代理，计划已提交却没有发出消息、消息已发出但任务尚不可读是两类故障。可评估[事务发件箱](https://docs.aws.amazon.com/prescriptive-guidance/latest/cloud-design-patterns/transactional-outbox.html)或从已保存任务对账补发。消息只携带必要 ID 和版本，消费者按任务 ID、执行代次和已保存结果校验。旧执行器恢复后不能覆盖新结果。

### C. 两台电脑如何复现同一环境？

若首次搭建、端口冲突或版本差异反复出现，优先比较现有锁文件启动与 Compose 启动的耗时和故障数。[Compose 健康检查](https://docs.docker.com/compose/how-tos/startup-order/)能区分进程启动和服务就绪。健康检查不得触发真实推理，模型供应商异常也不应让历史回放失效。

当前有两个实际障碍。

- [Vite 代理](../../apps/web/vite.config.ts)和 MCP 客户端都指向回环地址。独立容器中的 127.0.0.1 通常指向各自容器。Compose 的服务名 DNS 不会自动改写现有地址或通过 MCP 客户端白名单。
- [MCP 传输规范](https://modelcontextprotocol.io/specification/2025-11-25/basic/transports)和 ADR-012 要求认真处理本机绑定及来源检查。初次试验可先只容器化观测组件，应用和 MCP 保持本机。若要让 MCP 跨容器，先明确专用网络、允许端点、访问控制及 Origin 策略，禁止为了连通而开放任意 URL 或直接向公网发布工具端口。

## 4. 拆分前的验收清单

| 注入或对照 | 必须观察到的结果 |
| --- | --- |
| 相同任务被两个执行器同时认领 | 一次有效认领。另一方不调用模型。过期执行器写入被拒绝 |
| 计划已受理、执行前退出 | 原 ID 与冻结计划仍可查，无丢失和重复任务。恢复仍符合原有显式恢复协议 |
| 执行完成、确认消息前退出 | 重投后复用已保存终态，模拟模型调用计数不增加 |
| 请求已发出、响应未知 | 标记未知并停止自动重试，费用与用量不填零 |
| API 重启、执行器继续运行 | 新 API 正确识别运行中的任务，不能把它误认成已中断 |
| 暂停、取消、恢复交错 | 已完成 Episode 不重跑，预算与成对实验顺序保持。[现有测试](../../tests/integration/test_experiment_jobs.py)作为回归基线 |
| MCP 断开或模型端变慢 | 故障能定位到实际调用。历史查询和非依赖路径可用，保留原评测失败语义 |
| 浏览器中途刷新或代理开启缓冲 | 不重复提交。检查首帧到达、最终状态和原 ID 查询。[断流测试](../../apps/web/e2e/streamLookup.spec.ts) |

**对另一台电脑只需对齐三个问题。** 哪个组件是任务状态的唯一写入者？能否原子判断任务归属并拒绝过期执行器写入？计划已保存、结果已保存和外部调用状态未知分别如何判定？这些问题解决前不承诺跨进程调度可靠，也无需提前指定数据库产品。

## 附录 · 复现双进程探针

在仓库根目录、已安装锁定依赖的 Python 环境运行。两个子进程各自持有两个槽位，父进程读到两行后释放，进程退出码应均为 0。前两项编号代表替身任务，进程号每次不同。

```python
import subprocess, sys
child = """
import asyncio, json, os
from uuid import UUID
from apps.api.main import _run_experiment_job
class Probe:
    def __init__(self):
        self.entered = []
        self.stop = asyncio.Event()
    def get_experiment_job(self, job):
        return None
    def update_experiment_job(self, *args, **kwargs):
        pass
    async def resume_experiment_job(self, job):
        self.entered.append(job.int)
        await self.stop.wait()
async def check():
    probe = Probe()
    tasks = [asyncio.create_task(_run_experiment_job(probe, UUID(int=n))) for n in (1,2,3)]
    await asyncio.sleep(0)
    print(json.dumps([os.getpid(),list(probe.entered)]),flush=True)
    await asyncio.to_thread(input)
    probe.stop.set()
    await asyncio.gather(*tasks)
    assert sorted(probe.entered) == [1,2,3]
asyncio.run(check())
"""
children = [subprocess.Popen([sys.executable,'-B','-c',child], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) for _ in range(2)]
try:
    for p in children:
        print(p.stdout.readline().strip())
finally:
    for p in children:
        if p.poll() is None:
            p.communicate(input='done\n', timeout=15)
print('exit', [p.returncode for p in children])
```
