# 两台电脑接续开发

工位分支为 `codex/stage9-workstation-20261228`，基于 `main` 的 `88b2262`。快照包含异步执行实验、模型适配、工具审批、冷链协作、雾港和运行资产。第 9 阶段仍在验证历史查询 P95，主站保留原执行方式。下一步见[任务表](../tasks/async-execution-roadmap.md)。

## 家里已有未提交工作时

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
