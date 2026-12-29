# Supabase 免费项目存档试点

2026-12-21 · [需求 §16、§29](../product/requirements.md) · [ADR-066](../adr/ADR-066-cloud-postgresql-transition.md)

本次负责人选择 Supabase Free 并创建东京测试项目，确认在专用区域保留模拟结果。范围仅为独立测速入口。正式 SQLite、任务登记、Worker、断点恢复与历史记录保持原状。未授权全量上传、生产切换或付费升级。

## 实测结果

每轮 21 局首关 Fake，首局预热，20 个不同 ID 串行计时。每局成功，8 次决策、8 次动作、59 个事件。运行和安全点在临时目录完成。SQLite 与同轮 PostgreSQL 用相同的 21 份新生成成品，连接池热连接下逐局写入、读取，检查完整对象一致。另关闭连接池，重连读取末局并核对。没有真实模型调用。

| 运行环境 | 写入 P50 / P95 ms | 读取 P50 / P95 ms | 重连并读取 ms |
|---|---:|---:|---:|
| 本机 SQLite，云测试同轮 | 7.45 / 10.20 | 1.88 / 2.47 | 5.76 |
| 本机 Docker PostgreSQL 17，临时内存盘，单独对照 | 9.52 / 20.61 | 4.96 / 5.40 | 21.26 |
| Supabase Free 东京 Session pooler | 194.53 / 201.62 | 186.86 / 188.43 | 683.08 |

东京首次连接含一条 SELECT 用时 1,210.34 ms。首次使用通用 CA 校验未通过，无云端写入。换用项目控制台下载的 CA，先验证主机名与 TLS 1.3，再运行成功。初版地址只识别短占位符，已补原始 [YOUR-DATABASE-PASSWORD] 格式并覆盖错误主机、端口、参数、密码和证书配置。16 个相关测试通过，Ruff 与两文件 Mypy 通过。Starlette 有一条上游弃用提示。

指标包含协议往返、事务与序列化或校验，不含生成过程。样本小，本地 PostgreSQL 对照用临时内存盘，不能归因于数据库引擎性能。没有测并发吞吐、跨设备认证或云端续跑。保留连接池，下一步先在同区域测 API 与数据库往返，再决定高频安全点的部署位置。

## 复测与排错

1. 在项目 Python 3.12 环境启用锁文件已有的 postgres 依赖。仅运行本地基线可执行 `uv run --locked python -m scripts.benchmark_supabase`。当前机器原虚拟环境的解释器路径失效，本次使用独立 Python 3.12、已有项目依赖和隔离安装的 psycopg 3.3.10。
2. 仅对专用测试项目操作。按 [Supabase 连接说明](https://supabase.com/docs/guides/database/connecting-to-postgres) 复制 Connect 中的 Session pooler URI 模板，端口 5432，保留密码占位符。在 Database → Settings → SSL Configuration 下载 [项目 CA](https://supabase.com/docs/guides/platform/ssl-enforcement)，无需系统安装。
3. 在交互终端执行下方命令，根据提示依次输入 URI 模板和数据库密码。凭据仅供本次进程使用。每次显式执行都会新增 21 局，失败时可能已有部分提交，先核对再决定是否重测。

```powershell
uv run --locked --extra postgres python -m scripts.benchmark_supabase --supabase --ca "$HOME\Downloads\prod-ca-2021.crt"
```

4. 在项目 SQL Editor 只读核对首轮应有 21 行 finished。后续运行会累加。测试表在专用 schema 下，启用 RLS，未给网页增加读取策略。

```sql
SELECT kind, count(*) AS runs, count(DISTINCT episode_id) AS distinct_runs
FROM agentlabyrinth_lab.episode_records
GROUP BY kind;
```

## 代码与边界

从 [试点入口](../../scripts/benchmark_supabase.py) 的 samples → [EpisodeService](../../apps/api/service.py) → [PostgresEpisodeStore](../../packages/infrastructure/postgres_episode_store.py) → [完整性回读](../../packages/infrastructure/sqlite_episode_store.py) 阅读。[离线测试](../../tests/unit/test_supabase_pilot.py) 不连接外部服务。项目密码仅供本次新建测试区域和测速使用，不能交给浏览器或常驻业务服务。后续接入需要按 ADR-066 拆出最小权限应用角色、工作区认证和备份恢复验证。关闭测试进程后没有后台同步，测试表保留。

## 2026-12-21 第二轮 · 连接往返和免输入复测

沿用东京独立测试项目。本次新增 21 局模拟成品，逐条回读一致，重连末局成功。库中核对到 42 个不同的成功模拟 ID。未上传历史、断点或真实模型记录。

### 同连接对照

[PostgresEpisodeStore](../../packages/infrastructure/postgres_episode_store.py) 的单行快照读取仅在本次连接借出期间启用 AUTOCOMMIT，省去单条 SELECT 前后的 BEGIN 与 ROLLBACK。读取仍检查摘要和 ID。单连接池依次读相同 ID，奇偶交替先后顺序，预热一对，计时 20 对，逐局检查完整对象相等。两轮使用同一批模拟记录，不能推断吞吐或并发收益。

| 测量 | 原事务读 P50 / P95 ms | 新单语句读 P50 / P95 ms | 更快次数 |
|---|---:|---:|---:|
| 东京临时对照 | 187.66 / 192.94 | 65.10 / 70.72 | 20/20 |
| 东京项目只读命令 | 191.66 / 192.87 | 66.58 / 67.67 | 20/20 |
| 本机临时 PostgreSQL 17 | 5.45 / 5.88 | 3.63 / 4.58 | 20/20 |

[试点入口](../../scripts/benchmark_supabase.py) 仅对首关 Fake 成功成品做不可覆盖的单条 INSERT。重复键先释放连接再复验记录，拒绝不同内容、场景和断点。普通 Worker 写入仍保留完整事务和行锁。临时库验证相同成品重复写不增行、不同内容被拒，原结果不变。[断点自检](../../scripts/verify_postgres_lab.py) 另测归还连接后恢复事务、并发首写、提交中断、分叉拒绝与恢复。

**写入未证实提速。** 第二轮东京写入 P50 / P95 为 642.46 / 814.13 ms，读取 178.86 / 180.29 ms，首次连接含查询 23,976.53 ms，重连读取 22,877.33 ms。上轮写入中位数为 194.53 ms。两次为不同时段的独立写入，没有同时间配对。随后独立只读连接含只读设置和检查约 1.56 秒。下轮应分段记录连接与提交耗时、交替对比新旧写入，保留失败样本。主站继续使用本地 SQLite。

### Windows 凭据和复测

在本机当前 Windows 用户下已选择保存并通过独立进程只读验证。使用系统凭据管理器的普通凭据 `AgentLabyrinth/Supabase/Pilot`，保存地址模板与密码，证书另提供。此选项仅适合可信个人电脑，同一用户运行的程序也可访问凭据。在控制面板 → 凭据管理器 → Windows 凭据可删除该项。换电脑需重新配置。CLI 首次保存或更新用 `--remember` 替换 `--saved`，仅成功后保存。默认不保存。试点使用项目管理账号，不能用作后续常驻应用账号。

下列命令只读现有测试成品，跳过建表、模拟生成与写入。**去掉 --compare-reads 会新增 21 局**。请在已配置项目环境的终端使用。

```powershell
uv run --locked --extra postgres python -m scripts.benchmark_supabase --supabase --saved --compare-reads --ca "$HOME\Downloads\prod-ca-2021.crt"
```

本机以可用的 Python 3.12 和已有依赖运行。首次凭据自测发现 pywin32 需要传入文本，读回为 UTF-16LE 字节，已修正并以虚拟口令和实际只读连接验证。临时目录受限导致的 5 项初始化错误已在可写目录重跑。最终 97 项相关测试通过，四文件 Ruff、格式和 Mypy 通过，保留一条 Starlette 上游弃用提示。未跑全量 CI。
