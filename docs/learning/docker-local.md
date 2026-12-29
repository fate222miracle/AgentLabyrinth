# Docker 本机演示

目标是在另一台电脑复现 GridWorld 首关、ToolLab 和浏览器里的流式执行。保留原来的 Windows 启动脚本。镜像只面向本机演示，使用 Vite Preview 和单进程 API。

## 启动与停止

先确保 Docker 引擎支持 Linux 容器，Docker Compose 可用，宿主机 4173 端口空闲。在包含 [compose.yaml](../../compose.yaml) 的项目根目录执行以下命令。

~~~powershell
docker compose config --quiet
docker compose up -d --build --wait
docker compose ps
~~~

已有镜像时，直接运行 `docker compose up -d --no-build --wait`。首次构建需要联网。Node 与 Python 默认从 AWS ECR Public 的 Docker 官方镜像仓库获取，uv 来自 GHCR。若本机能访问 Docker Hub，可用 `docker compose build --build-arg BASE_REPO=docker.io/library` 后再按已有镜像启动。构建缓存会复用已下载的包。

BFCL 优先读取 `.cache/bfcl` 中清单指定的四个原始文件。缺失文件从固定版本的上游下载，源文件或生成子集的 SHA-256 不符即停止。如果构建环境无法访问上游，可以在有网络的项目根目录先执行 `python -m scripts.import_bfcl_subset --suite python` 和 `python -m scripts.import_bfcl_subset --suite java`，再构建。缓存和含数据集的镜像仅在本机使用，不上传。
四个服务健康后，打开 [GridWorld](http://127.0.0.1:4173/gridworld)。用 Fake 选择「钥匙与门 · 局部探索」和固定路线，分别通过本地工具与 MCP HTTP 运行。两局应各通关一次，使用 8 个动作。复制其中一个 Episode ID，刷新后应可回看同一局。

若启动失败，先查看 `docker compose logs --tail 60 api toollab gridworld web`。运行 `docker compose down` 停止演示，保留命名卷。再运行 `docker compose up --wait`，使用原 ID 检查历史。需要保留历史时不要加 `-v`。

## 可选的执行线程

默认沿用单事件循环。若需在并发运行时查看已保存记录，可以在 PowerShell 里设置开关后重建这一组容器。先等正在运行的局完成。

~~~powershell
$env:AGENTLABYRINTH_FAKE_GRIDWORLD_THREAD = '1'
docker compose up --force-recreate --wait
~~~

改为 `'0'` 并重复启动命令即可回退。同一个开关也适用于直接启动的 API。只有新发起的 GridWorld Fake 流式请求会转到进程内的独立线程。真实模型、显式续跑、批次和其他任务保留原调度。该线程随 API 退出，不提供跨进程持久排队。

## 容器与数据边界

| 服务 | 监听位置 | 作用 |
| --- | --- | --- |
| web | 宿主机仅发布 127.0.0.1:4173 | 前端构建产物与同源 /api 代理 |
| api | 内部 127.0.0.1:8000 | 单进程执行、存档、查询与推送事件 |
| toollab | 内部 127.0.0.1:8765 | 公开资料与模拟审批工具 |
| gridworld | 内部 127.0.0.1:8766 | 固定迷宫预览工具 |

其他容器通过 [Compose 的 network_mode](https://docs.docker.com/reference/compose-file/container-spec/#network_mode) 加入 api 的网络命名空间，沿用既有的本机 MCP 地址。唯一的网页端口映射因此声明在 api 上。Web [等待其余服务健康](https://docs.docker.com/compose/how-tos/startup-order/) 后启动。MCP 健康检查只测端口，实际工具需通过任务验收。

[Dockerfile](../../Dockerfile) 使用项目锁文件。[构建排除规则](../../.dockerignore) 限制进入构建上下文的文件。容器默认不注入真实模型密钥，不挂载日常历史。API 和 ToolLab 共用独立的 `runs` 命名卷，存放主库、审批凭据和文件锁。雾港依赖本机额外的三维回放资源与开发服务器插件，当前镜像未提供该入口。

## 已验证范围

2026-12-15 在 Windows 10、WSL 2、Docker Engine 29.10.1 和 Compose 5.8.1 上完成本机构建和验收。首次拉取和下载多次超时，借助校验后的本机包缓存和 BFCL 原始文件，最终用正常的 Compose 配置构建四个服务。空缓存机器仍需验证网络。

从 [compose.yaml](../../compose.yaml) 读起。浏览器经 Web 代理请求 API，API 使用本地工具或调用内部 MCP，再将结果写入独立命名卷。两种模式的 Fake 首关分别产生 59 和 67 个 Trace 事件，均为 8 步，三维终点为 (5, 2)。ToolLab 的 order-status-007 通过 MCP 检索和阅读后提交成功。容器内 67 个 Python 包通过依赖检查。

复验时记录三局 ID，等运行结束后执行 `docker compose up -d --force-recreate --no-build --wait`。从 `GET /api/v1/episodes/{id}` 比较重建前后 `artifact` 的原始 JSON 字节。只比较该对象，外层 `request_id` 每次查询都会变化。实测三份存档 SHA-256 均保持不变。Edge 刷新两份 GridWorld 历史未产生 POST，重建后又实跑一局 Fake MCP 成功。
