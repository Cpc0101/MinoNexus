# Nexus 发布与升级

Nexus 与 Workbench 独立构建、独立部署。Nexus 正式发布只产出腾讯云使用的 Linux AMD64 Docker 镜像；macOS wheel 仅在本地运行时按需构建。Nexus 的 wheel 和 Docker 镜像只包含服务端；Workbench 在自己的仓库构建静态文件并发布到静态站点或 CDN。Scout 继续使用自己的原生发布与安装能力。

Workbench 构建时用 `VITE_NEXUS_URL` 指向 Nexus。跨域部署时，Nexus 必须通过 `MINO_WORKBENCH_ORIGINS` 显式允许 Workbench 的完整 origin；不要信任任意来源。

## 构建和发布

- Nexus 的 main push、PR 和手动 CI：只运行 Nexus 自身的静态检查，不构建或上传发布包，不 checkout Workbench，也不需要读取 Workbench 私有仓库的令牌。
- Nexus 的 `v*` tag：先校验 tag 与 `mino_nexus/VERSION` 一致，再由 GitHub Actions 以精确 commit SHA 触发 CNB。CNB 构建并推送腾讯云 TCR 所需的 `linux/amd64` 镜像；不生成 wheel、sdist、ARM64 镜像、离线镜像包或 GitHub Release 附件。
- Workbench 的 main push、PR 和手动运行：在 Workbench 仓库执行前端检查、构建，并按自己的静态部署流程发布；v* tag 独立发布静态压缩包。
- Nexus 的 `BUILD.json` 只记录 Nexus 版本、源码 commit 与 dirty 状态，不记录 Workbench build ID。两端发布版本可独立演进，不要求 tag 同步。

普通 push 不发布 Nexus 镜像。修改工作流必须提交并推送后才在 GitHub 生效。

## macOS

```sh
python -m pip install build
python scripts/prepare_build.py
python -m build --wheel --outdir dist
pipx install ./dist/mino_nexus-X.Y.Z-py3-none-any.whl
mino-nexus service install
mino-nexus service status
```

升级前按运维安排停写并备份；执行 `mino-nexus service stop`，再 `pipx install --force ./新版.whl`，最后 `mino-nexus service start`。普通重启使用 `service restart`。

B4 启动前自动备份按用户要求暂缓；不存在“每次启动已自动备份”的保证。旧版无法读取迁移后的库时，恢复备份需要单独决定，可能丢失升级后写入的数据。

## Linux Docker

在 `docker-compose.yml` 所在目录设置实际发布的固定版本：

```sh
export MINO_NEXUS_IMAGE_TAG=X.Y.Z-<full-commit-sha>
# 默认仅向宿主本机发布 50104，由同机反向代理对外提供 HTTPS。
docker compose pull
docker compose up -d
```

只有确实需要绕过反向代理直接访问 Nexus 时，才显式设置 `MINO_BIND_ADDRESS=0.0.0.0`。

现场构建：执行 `docker compose build`，再 `docker compose up -d --pull never`。Dockerfile 的 `source-wheel` 阶段只构建 Nexus 服务端 wheel，运行镜像安装该 wheel。正式 CI 只构建并推送腾讯云所需的 `linux/amd64` 镜像。运行容器非 root，单进程、50104、数据卷 `/data`，禁用 mDNS。

反向代理需转发 Host、WebSocket Upgrade，并按 Workbench 的实际静态域名设置 `MINO_WORKBENCH_ORIGINS`。仅把真实代理在容器内可见的地址写入仓库变量或服务器 .env 的 `MINO_PROXY_IPS`（逗号分隔的单个 IP，不接受网段、通配符）。首次建网须显式配置；宿主机 Nginx + 已存在的默认 Compose 网络可从实际 bridge gateway 推导。发布脚本会验证运行中 Uvicorn 的 FORWARDED_ALLOW_IPS；边缘 Nginx 使用 $remote_addr 替换外来 XFF。Scout 连接 `ws://服务器:50104/node`，TLS 代理使用 `wss://域名/node`。

AI 配置通过 Workbench 按账号保存，不从 `MINO_AI_API_KEY` 等旧环境变量读取共享密钥，不把密钥写进镜像或 Compose。

升级：停写并备份数据卷，修改固定 tag，再 `docker compose pull && docker compose up -d`。回滚：只有数据库 schema 未改变时可改回原 tag 后重建容器。部署脚本会拒绝跨 schema 自动回滚，停止失败的新实例、保留升级后的数据并记录前后备份；恢复匹配的数据库与文档前须核对升级后写入，不能静默覆盖。不要执行 `docker compose down -v`，它会删除业务卷。同一卷只能供单个 Nexus 进程使用，启动锁会拒绝第二个新进程。

正式发布不再生成离线镜像包。腾讯云从 TCR 拉取固定且不可变的 `X.Y.Z-<full-commit-sha>` 标签；需要离线安装时应从该镜像自行执行 `docker save` 并在目标机 `docker load`。

## 旧安装迁移

旧安装先停止 Nexus 与历史 Workbench 进程，备份后复制到新的目录，显式用新数据根启动并验收登录、历史记录和 Scout 重连。保留原目录和原版本安装包；源码移除旧安装器不意味着现场已经迁移。不要把运行中的 SQLite 主文件直接复制成备份。
