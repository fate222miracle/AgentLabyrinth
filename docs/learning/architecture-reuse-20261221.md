# 如何借用已有项目的架构经验

2026-12-21 · [需求 §16、§29](../product/requirements.md) · [云端迁移提案](../adr/ADR-066-cloud-postgresql-transition.md)

以后每项优化先记录一个可复现的症状，找到做过类似工作的项目，确认它解决问题的前提，再在本项目上只改一个变量。结论要回答能省什么、会多付出什么、出现哪种失败就回退。保留无效和变慢的结果。

## 先分清两个问题

1. **为什么东京一次连接加查询用了近 24 秒？** [当前脚本](../../scripts/benchmark_supabase.py) 的 connect_select_ms 包含连接获取、驱动和方言初始化、首次查询及归还。仅凭总耗时无法判定慢在连接池或网络。[HikariCP 的计时实现](https://github.com/brettwooldridge/HikariCP/blob/dev/src/main/java/com/zaxxer/hikari/metrics/micrometer/MicrometerMetricsTracker.java) 拆分创建连接、获取连接、占用和超时。下一轮沿用 [Worker 计时](../../apps/api/gridworld_queue.py) 的 SQLAlchemy 事件方式，另计连接获取和首次查询。新建连接可能发生在获取连接期间，两者不能相加。区分首次、复用和重连，保留异常次数，避免记录地址、密码、SQL 参数。先测再决定连接池大小。
2. **如果未来每步都存断点，会重复写多少内容？** [LangGraph PostgresSaver.put](https://github.com/langchain-ai/langgraph/blob/main/libs/checkpoint-postgres/langgraph/checkpoint/postgres/__init__.py) 按变化版本筛选独立保存的状态块。我们借用这个原则，针对只追加的 Trace，试验每步只带新增事件。东京试点只写最终成品，[此前 642.46 ms 的写入中位耗时](supabase-pilot-20261221.md) 无法用重复断点解释。

## 已验证的部分

在内存中运行 5 局首关 Fake，调用现有运行器、断点构造器和序列化函数，拦截实际落库。每局 9 个断点与 1 份成品分别带 2、9、16、23、30、37、44、51、58、59 条事件。累计打包 329 条，其中 270 条来自此前已经打包的前缀。每步保留其余字段，仅替换顶层 events，再逐步重建。

| 每局观测量 | 结果 |
| --- | ---: |
| 完整序列化累计 UTF-8 字节 | 483,469–483,471 |
| 只带新增事件的累计字节 | 189,369–189,371 |
| 相对减少 | 60.83% |
| 重建后逐字节相同 | 50 / 50 份 |

当前单局一行，更新会替换旧值。这里测的是累计序列化量。实际数据库容量、网络流量、执行耗时与恢复时间均需另测。增量持久化会引入顺序、原子提交和恢复链长度问题。先补缺段、重复、分叉、提交中断与中间断点续跑对照。任何一步还原不一致或恢复退化超出约定目标，保留原实现。涉及新增表或更改断点契约时按 §29 另行确认。

## 哪些经验可以沿用

[Langfuse 架构](https://langfuse.com/handbook/product-engineering/architecture) 先将事件放进对象存储，Redis 只传引用，Worker 异步处理。[我们的派发](../../apps/api/gridworld_queue.py) 已经用 Episode ID 发任务。后续可在评审统计或导出拖慢主流程时，复用已落库成品的 ID 和后台处理方式。实时事件继续按序推送，断点和最终结果仍需确认写入。暂不为此新增队列或数据库。

## 离线复验

在开发工作区根目录用项目 Python 3.12 运行下列代码。无需数据库地址或模型凭据。依次打印每份事件数、总事件出现次数、完整字节、重复事件对象字节、增量字节和减少百分比。重复对象统计不含数组分隔符。

```python
import asyncio
import json
import logging
from pathlib import Path
from unittest.mock import Mock
logging.disable(logging.INFO)
from apps.api.service import EpisodeService
from apps.api.schemas import CreateEpisodeRequest
from packages.infrastructure.sqlite_episode_store import RelationalEpisodeStore, _serialized

request = CreateEpisodeRequest(suite="gridworld", task_id="key-door-001-v1",
                               provider="fake", model="fake-model", scenario="success")


async def sample():
    store = Mock()
    store.save = RelationalEpisodeStore.save.__get__(store)
    service = EpisodeService(artifacts_dir=Path("artifacts/offline-size-probe"), episode_store=store)
    final = await service._execute_gridworld_episode(request, None)
    frames = [c.args[0] for c in store.save_checkpoint.call_args_list] + [final]
    assert store.save_completed.call_count == 1 and final.evaluation.success
    assert len(frames) == 10 and len(final.events) == 59

    previous = []
    total = repeated = occurrences = 0
    lengths = []
    deltas = []
    for frame in frames:
        payload, _ = _serialized(frame)
        events = json.loads(payload)["events"]
        assert events[:len(previous)] == previous
        occurrences += len(events)
        repeated += sum(len(json.dumps(e, ensure_ascii=False).encode()) for e in previous)
        part = json.loads(payload)
        part['events'] = events[len(previous):]
        deltas.append(json.dumps(part, ensure_ascii=False))
        previous = events
        total += len(payload.encode())
        lengths.append(len(events))
    history = []
    for delta, frame in zip(deltas, frames, strict=True):
        part = json.loads(delta)
        history.extend(part['events'])
        part['events'] = history
        assert json.dumps(part, ensure_ascii=False) == _serialized(frame)[0]
    n = sum(len(d.encode()) for d in deltas)
    print(lengths, occurrences, total, repeated, n, round(100*(1-n/total), 2))


for _ in range(5):
    asyncio.run(sample())
```
