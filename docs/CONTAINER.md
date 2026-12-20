# 本机容器运行与验收

使用 Docker Engine 的 Linux 容器和 Docker Compose **2.24+**（可选 `.env` 需要此版本）。运行环境需支持在非管理员进程中创建 Chromium 沙箱所需的嵌套用户命名空间。Compose 是受支持的容器入口；裸 `docker run` 没有这里的运行设置。

```sh
docker compose up --build --wait
docker compose ps
# 在本机打开 http://127.0.0.1:7860
docker compose down
```

绑定地址固定为宿主机回环地址，不是公网部署。端口占用时，给 Compose 设置 `SHIPREADY_HOST_PORT`（默认 `7860`）。容器始终用镜像内的 Chromium 和 `/app/var/shipready` 数据目录；宿主机的 Chromium 或数据路径配置不适用于容器。未设置 `.env` 仍可用 Mock 跑真实浏览器验收。Live 的密钥只应通过后端环境设置，不进镜像、前端或源码。不要公开包含密钥的 Compose 展开配置。

`docker compose down` 保留 `shipready-data` 命名卷，含 SQLite、离线项目和验收证据。用**同一个 Compose 项目名**重启可继续使用原数据；换文件夹或版本时，可用 `docker compose -p <原项目名> …` 固定项目名。不要为了更新或停机使用 `down -v`，它会删除命名卷。

## Docker 发布验收

在干净的 Linux Docker runner、空闲的 7860 端口做真实验收（仅 QA 自编页面和 Mock，不需 API Key）：

```sh
python -m qa.platform_smoke --mode docker --out docker-verified.json --log-dir docker-logs
```

应从工作台入口获得构建后的 HTML 与 JS，执行内置正负样例及离线导入项目，在同一命名卷上重建容器并复核历史报告和截图。健康检查只证明 API 和已构建工作台可用，**不是** Chromium 或任一项目的通过证明。

## Chromium 沙箱

容器以 UID/GID `10001` 启动，只跑一个服务进程；Compose 移除默认 capabilities，禁止提权，使用独立共享内存和 init。离线导入仍要求 Chromium 沙箱，不能开启沙箱的宿主机将得到 `BLOCKED`，而不是跳过沙箱或算作通过。遇到此结果请换到支持嵌套用户命名空间且保留其安全策略的 Linux Docker 环境。

- [`docker/chromium-seccomp.json`](../docker/chromium-seccomp.json) 的基础是 [Moby seccomp/v0.3.0 默认配置](https://github.com/moby/profiles/blob/4b8214fc4971e06172938a1f1554ccff6647ee80/seccomp/default.json)，按 [Playwright Docker 指南](https://playwright.dev/python/docs/docker) 增加 `clone`、`setns`、`unshare` 三项命名空间调用，保持默认拒绝。同时去掉旧 `socketcall` 条目，保留 Moby 对 `socket` 参数的限制，未增加 `io_uring` 权限。容器验收确认 Chromium 的 namespace sandbox 需要在自己的子用户命名空间执行 `chroot`：放行该系统调用，但不向容器进程添加 capability；内核仍核验调用者在其命名空间内的权限。
- Moby 原始配置的 SHA-256：`6416b47770785a41ac59073cdc77d9fe98517df2799dc83ef207e622de3053f6`。按上游 [Apache-2.0](../docker/LICENSE-MOBY-APACHE-2.0) 分发；规则参考 [Playwright v1.66.1](https://github.com/microsoft/playwright/blob/v1.66.1/utils/docker/seccomp_profile.json)。
