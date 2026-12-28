# 两台电脑接续开发

工位分支为 `codex/stage9-workstation-20261228`，基于 `main` 的 `88b2262`。快照包含异步执行实验、模型适配、工具审批、冷链协作、雾港和运行资产。第 9 阶段仍在验证历史查询 P95，主站保留原执行方式。下一步见[任务表](../tasks/async-execution-roadmap.md)。

## 双机整合版

从已有仓库运行 `git fetch origin`。在未检出该分支的电脑上，用全新目录执行下列命令，避免覆盖手头的修改。

~~~powershell
git worktree add -b codex/next-stage9 ../AgentLabyrinth-next origin/codex/home-integration
cd ../AgentLabyrinth-next
uv sync --locked --extra postgres --extra worker
npm --prefix apps/web ci
node assets/windpost-island/prepare.cjs
~~~

风邮岛现在可直接从 GridWorld 进入，地址为 `/gridworld/windpost`。最后一条命令仅用于额外生成可复制的离线网页。网页端和离线版共用 `apps/web/windpost` 下的模型与查看器。

保留工位分支的审批幂等、京东云分线路请求、GridWorld 恢复和协作工作区。只读回查沿用同一浏览历史项的 pendingEpisode，收到 ID 后加入最近访问，回查会验证已收到的事件前缀。流程图显示已归档的证据和规则版本，模型预算提示保留归档用量。数据库回读在没有旧 JSON 时仍核对单独注入的数据来源。两机的迷宫尤诺模型字节一致。风邮岛是独立预演，生成的网页在 `artifacts/windpost-island`。原有雾港入口保持。

工位 ADR-053 继续用于模拟写入审批。家里的评分输入提案改为 [ADR-067](../adr/ADR-067-tool-lab-evaluation-input.md)，仍为 Proposed。第 9 阶段尚未验收，当前不切换主站执行方式。下轮先按任务表复核历史查询 P95。

### 2026-12-28 Windows 本地验证

- 在独立工作树使用 Python 3.12。首次全套 5 项失败，其中 4 项缺 BFCL 本地缓存，另 1 项是父子进程的中文编码不一致。通过 `python -m scripts.import_bfcl_subset --suite python` 和同命令的 `--suite java` 校验 8 与 5 个样本。协作 CLI 测试统一使用 UTF-8。旧 DeepSeek 测试模型改用实例配置，仍模拟网络。雾港测试直接从定义模块导入类型。
- `python -m pytest -q --tb=short --basetemp artifacts/pytest-final` 在 PYTHONUTF8=1 下 1046 通过，16 跳过，1 条 Starlette 弃用警告。未运行需要独立 PostgreSQL、Redis 和真实授权的项目。Ruff 格式、检查和 Mypy 201 文件通过。四套 scripts.run_regression 共 22 格零退化，scripts.context_ablation 正常结束。
- Web 的 typecheck、build、70 项 Node 测试通过，npm audit 报告 0 个漏洞。构建存在大分包与注解警告。初次 Edge 有两个缺 BFCL 数据的失败，补齐后原组 20 项通过。最后运行 catalogAdmission、runDiagnostics、streamLookup、usability、modelComparison、cooperative、gridworld、interactiveApproval、jdcloud，34 通过，3 跳过。设置 AGENTLABYRINTH_E2E_SQLITE=1 单跑 cooperative，3 项协作及 1 项服务身份校验通过。两个批次包含重复身份检查。未跑整套浏览器测试。
- `node assets/windpost-island/check.cjs` 在 Edge 离线通过。未调用真实模型或迁移历史。上述为本地证据，远端 CI 另查。

## 首次整合前的操作记录

下方为原工位操作步骤，已有整合分支时无需重复创建它。

### 家里已有未提交工作时

在家里的原仓库运行以下命令。Git 会创建同级新目录，原目录和未提交内容保持原样。新目录和分支名须未占用。

~~~powershell
git status --short --branch
git fetch origin
git worktree add --no-track -b codex/home-integration ../AgentLabyrinth-sync origin/codex/stage9-workstation-20261228
~~~

在原目录用独立分支保存家里的改动。逐项选择源码、测试和文档，检查暂存差异，排除本机配置、密钥、数据库和实验记录后再提交。记下提交号。进入新目录后用 `git cherry-pick <家里的提交号>` 按从旧到新顺序整合自己的提交。若出现冲突，核对两边差异后再继续。可用 `git cherry-pick --abort` 回到整合前。验证后在新目录运行 `git push -u origin codex/home-integration`，通过 PR 审查，避免强制推送。

## 在新目录启动

需要 Windows、Python 3.12、uv 和 Node.js 22.21 或更高版本。首次安装需要网络。从家里原仓库进入刚建的目录。

~~~powershell
cd ../AgentLabyrinth-sync
uv sync --locked --extra postgres --extra worker
npm --prefix apps/web ci
.\scripts\start-platform.ps1
~~~

打开[雾港](http://127.0.0.1:19981/gridworld/harbor)。启动脚本使用 8765、8766、19980、19981 四个本机端口。没有密钥时可查看换班示例或启动离线演练。真实模型凭据在各自电脑上按根目录的 `.env.example` 配置，切勿提交。脚本不启动队列实验或云数据库，隔离测试参见[本机 Docker 说明](../learning/docker-local.md)。

雾港使用设计样例及专用尤诺、艾尔妲模型，复用冷链的林德薇恩模型。迷宫保留主分支的新版尤诺。单独运行 `node apps/web/scripts/prepare-harbor.mjs` 可更新默认离线演示，只生成查看器、模型副本和示例页，已有真实回放及个人历史保留在各自电脑。
