# 目录缺项、批次准入和 SQLite 回读

2026-12-27 · 本地分支 `codex/run-diagnostics` · 基线 `fccf6d6`。对应[优化评审](../research/platform-optimization-review-20261212.md)的 P1-A 和 P1-C 中可沿用现有接口的部分。遵循 [ADR-050](../adr/ADR-050-gridworld-model-comparison.md)，没有变更请求、清单结构、评分或真实运行参数。

## 从一次点击开始读源码

1. [get_meta](../../apps/api/service.py) 分别读取 BFCL 子集。一个来源缺文件或校验失败时，其他来源仍会返回。现有响应不提供来源失败原因。[TaskLibrary](../../apps/web/src/TaskLibrary.tsx) 在完整目录中判断来源是否出现，再应用关键词和 MCP 筛选。缺项时禁用该来源，允许重新 GET，保留搜索词。整份目录加载失败沿用失败提示，不推断子集损坏。
2. [batchCandidates](../../apps/web/src/gridWorldAdmission.ts) 取回廊档案室的允许名单、当前 AIHubMix 候选和固定四个 ID 的交集。缺关卡、缺名单或交集为空时不允许创建。只匹配一部分时列出缺项。目录只是候选信息，无法证明调用权限或余额。
3. [GridWorldBatches](../../apps/web/src/GridWorldBatches.tsx) 展开时读取历史，读取失败、已有活动批次或正在提交时阻止创建。显式启动才发送 POST。服务端再次检查 SQLite、本地四席允许名单、活动批次和实际目录。若本地四席均允许且至少一席可用，可以只运行可用席位。其他席位记录为不可用。没有额外的模型探测请求。
4. [BatchPlan](../../apps/api/gridworld_batch.py) 使用固定的 v1 顺序验证历史。错序、重复 Episode ID、未知版本或坏 JSON 只增加跳过数。读取历史不依赖当前目录。未来更换阵容仍需单独的版本设计。
5. [gridworld_batches → _batch_view → get_episode](../../apps/api/service.py) 对已启动的席位读取原 Episode。无结果且服务已重启时显示中断。完成记录仍须核对模型与配置。无旧文件时直接返回 [load_completed](../../packages/infrastructure/sqlite_episode_store.py) 的结果，保留哈希和内容校验。只有旧文件存在时才需额外排查安全点冲突。

## 如何从提交引用回到评分依据

以 ToolLab 的 009 为例，打开保存结果，在“提交引用的证据”中选择标有阅读步骤的按钮。回放会暂停并定位到对应的工具返回帧。再点“定位提交”，可对照返回内容与实际提交。展开“交付要求与结果来源”查看归档评分器版本和原始理由。版本缺失时标为未记录。

[deliveryDiagnostics](../../apps/web/src/deliveryDiagnostics.ts) 在有首尾事件和提交步骤的历史中检查调用 ID 和执行开始事件。只关联提交前成功返回的查询记录或与目标文档 ID 一致的阅读结果。重复提议 ID、只有搜索命中、失败或缺少可核对的来源时不生成定位。相同证据多次获取时定位到首个可核对的返回。结果摘要只显示步骤，具有回放游标的页面才提供跳转。

这条路径说明引用出现在哪里。引用是否符合任务要求仍以归档判定为准。[Runner](../../packages/application/runner.py) 可能在评分后把执行成功但未通过的终态改为 FAILED。用这一终态再次喂给评分器会丢失原失败原因。页面没有反推评分前状态，没有发起重评或写入历史。

## 可复现实验

在仓库根目录运行。基准程序每次只创建临时数据库和合成清单，不读用户历史，不调用供应商。

~~~powershell
uv run --locked python -m scripts.benchmark_batch_reads
uv run --locked python -m pytest -q tests/integration/test_gridworld_product.py -k "batch or one_query"
npm --prefix apps/web test
npm --prefix apps/web run test:e2e -- catalogAdmission.spec.ts modelComparison.spec.ts runDiagnostics.spec.ts
~~~

[基准源码](../../scripts/benchmark_batch_reads.py) 使用同一套确定性 ID 和时间。每批四席已启动，但数据库没有终态，也没有旧 JSON。只计 `gridworld_batches()` 的一次完整调用。先用 SQLAlchemy 事件单独计数，再移除监听器，预热 5 次、采样 100 次，每轮核对结果一致。P95 取升序第 95 个观测值。

| 批数 | SQL 条数，改前 → 改后 | 中位数 ms，改前 → 改后 | P95 ms，改前 → 改后 |
| ---: | ---: | ---: | ---: |
| 1 | 8 → 4 | 6.90 → 5.70 | 8.68 → 7.27 |
| 5 | 40 → 20 | 24.11 → 18.11 | 28.23 → 22.79 |
| 20 | 160 → 80 | 93.30 → 72.07 | 104.86 → 92.20 |

前测在修改 `get_episode` 前执行，后测沿用同一脚本。本机 Windows 同时在运行质量检查，耗时仅为单次对照观测。查询减半的原因可以从代码和计数复核。每席仍要读一次数据库，目录扫描和 20 批窗口没有变化。此处没有测量 HTTP、浏览器绘制、完整长轨迹解析或生产吞吐量。

## 回归和边界

- [单元测试](../../apps/web/tests/gridWorldAdmission.test.mjs) 穷举 16 种候选子集，并覆盖重复 ID、错误提供方、名单缺失和任务限制。
- [浏览器测试](../../apps/web/e2e/catalogAdmission.spec.ts) 模拟 Java 缺项和恢复、无匹配、部分匹配和服务端拒绝。首轮有一处失败，浏览器显示 option 已有 disabled 属性，但通用断言返回可用。改为检查 option 的原生布尔属性，并验证恢复后能实际切换到 Java 题目。
- [服务集成测试](../../tests/integration/test_gridworld_product.py) 验证无 SQLite 时先拒绝、旧清单与四种异常清单共存时文件逐字节保持、完成和缺失记录各只查询一次、旧 JSON 与安全点冲突时仍拒绝读取。
- 旧目录不含关卡允许名单时，仍能查历史。区分“子集未安装”和“校验失败”、启动前确认 SQLite 及本地四席权限，都需要服务端提供更多信息。下一步先按需求走 ADR。
- 可独立回退 `get_episode` 的无旧文件分支并重跑基准。目录和按钮仅改变前端展示与启动条件。无数据库迁移，无需转换已保存清单。
