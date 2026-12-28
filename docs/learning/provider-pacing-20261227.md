# 服务治理 · AIHubMix 排队取消与发送间隔

2026-12-27，基于本机 `fccf6d6`。这是微服务选型中适合在单个 Provider 内处理的问题。遵循 V0.6 与 [ADR-016](../adr/ADR-016-experiment-control-regression.md)、[ADR-019](../adr/ADR-019-episode-time-budget.md)、[ADR-025](../adr/ADR-025-experiment-token-budget.md)。不涉及另一台电脑上的监控、容器、Worker 调度和数据库实现。

## 从故障读源码

[EpisodeSession](../../packages/runtime/session.py) 先记录 MODEL_REQUESTED，再用本局剩余时间限制 Provider 的异步等待。[AIHubMixModelProvider.generate](../../packages/providers/aihubmix.py) 原来把等待发送间隔和 HTTP 请求一起交给后台线程。取消异步等待后，已经运行的线程仍会在睡眠结束后尝试发送。服务端若接受该请求，有额外调用风险。

本机复现时用替身拦截 urlopen，距下一次允许发送还有 250 ms，等待上限设置为 60 ms。退出事件循环时等待所有后台线程收尾，再核对模拟发送次数。

| 观察点 | 改动前 | 改动后 |
| --- | ---: | ---: |
| 协程报告超时 | 0 | 0 |
| 线程池结束后累计尝试发送 | 1 | 0 |

上述数字是离线探针观测。没有真实 HTTP 出站、供应商响应或计费证据。

## 调用链与状态

1. 普通单局、GridWorld、Judge 仍由原服务传入 13 秒间隔。未启用间隔的 DeepSeek 与京东云走原直达路径。
2. `generate → _RequestPacer.send`。按进入队列的顺序等待，进程中不同 Provider 实例和不同事件循环共享队列。只有队首获得最早发送时刻。等待阶段不占用 HTTP 线程。
3. 轮到当前请求后，异步等待单调时钟达到最早发送时刻，再把同步操作交给线程池。若线程池繁忙，以工作线程实际取得发送权的时刻计算下一次间隔。间隔控制请求启动，前一次 HTTP 响应无需先返回。
4. 取消和发送通过同一把锁移除同一张票。取消先发生时，等待者退出，下一项继承原有最早时刻。迟到的线程无法凭已失效的票发送。发送先取得票时，间隔已经生效，后续取消无法撤回在途 HTTP。锁内没有网络 I/O。
5. 超时后仍按原契约保留一次模型请求事件、无响应、用量未知。原始 Trace 不足以证明供应商收到了请求。没有新增重试、切换供应商、自动补跑、错误码或费用推断。

## 验证与复查

在项目根目录运行以下命令。全部模型网络请求使用替身。

~~~powershell
uv run --locked python -m pytest -q tests/unit/test_request_pacing.py tests/unit/test_aihubmix_provider.py tests/contract/test_execution_time.py tests/integration/test_episode_reviews.py tests/integration/test_tool_batches.py
uv run --locked python -m ruff format --check packages tests scripts apps/api
uv run --locked python -m ruff check packages tests scripts apps/api
uv run --locked python -m mypy
~~~

- [队列与取消测试](../../tests/unit/test_request_pacing.py)检查队首和队中取消、线程池延迟、在途取消、并发启动间隔。单线程执行池中积压 32 个限频请求，模拟 DeepSeek 仍完成一次，取消后 AIHubMix 发送数为 0。
- [Provider 测试](../../tests/unit/test_aihubmix_provider.py)跨两个实例和两个事件循环确认失败请求也占用一次间隔，无自动重试。
- [运行时契约测试](../../tests/contract/test_execution_time.py)对手写、LangGraph 和 PydanticAI 检查超时后没有 HTTP、没有工具执行、只有一个终态且用量未知。
- [评审集成测试](../../tests/integration/test_episode_reviews.py)为每个独立请求案例分配自己的限频器，避免模拟用例之间继承生产间隔。生产实例共享策略不变。

首次并发测试中模拟时钟在工作线程记录发送之前推进了下一轮。现用事件同步模拟时钟。另修正测试引入时钟的方式并按 Ruff 统一格式。

本机扩大回归覆盖 216 项，包括 GridWorld、实验控制、预算、评审与反思。测试用时 229.11 秒。调整评审测试隔离后重跑上方五文件含工具批次共 174 项，43.48 秒。两组有重叠且范围不同，不相加或换算性能改善。Ruff 格式、检查和 Mypy 146 文件通过。测试存在一条 Starlette 对 AnyIO 的弃用警告。

## 跨电脑合并注意事项

只需合并上述 5 个代码及测试文件和本文。若另一分支也改了 Provider，按 `generate` 到 HTTP 的调用链人工核对。若已接入出站追踪，应把排队等待和已派发请求分别记录。抽取 Worker 后每个进程各有一份限频器，不能承诺账号级总间隔。后续应在已确定的调度架构中指定唯一的全局准入责任方，避免多层等待和多层重试。

本次没有新增熔断策略或跨进程锁。回退时成组撤销限频实现与对应测试即可，不需要迁移数据。恢复旧实现会重新出现排队超时后迟发的风险。
