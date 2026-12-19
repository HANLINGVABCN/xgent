# Docker 部署

除宿主机脚本 `install.sh` 外，XGent 也提供非 root 容器镜像与单卷持久化部署方式。

## 设计要点

- **低权限运行**：镜像内默认使用 `uid 10001` 的非 root 用户 `xgent` 运行，缩小 Agent 工具执行权限边界。
- **单卷持久化**：源码位于只读目录 `/opt/xgent`，运行时实例目录位于 `/data`。启动入口 `tools/docker_entrypoint.py` 会把数据库（含 WAL/SHM）、附件、长期记忆、私有技能、工作区及用户自定义的 `prompts/` 与 `skill-public/` 统一留在 `/data` 卷内；更新镜像重建容器时，代码软链接自动指向新版本，不覆盖用户数据。
- **默认本地回环暴露**：容器内通过 `XGENT_WEB_HOST=0.0.0.0` 响应端口转发，`docker-compose.yml` 仅在宿主机绑定 `127.0.0.1:8790`，公网访问请继续前置 HTTPS 反向代理或使用 SSH 隧道。

## 快速启动

```bash
XGENT_WEB_PASSWORD='替换为你的强密码' docker compose up -d --build
```

首次启动且数据库尚无 Web 密码时，入口会自动写入该密码并启用 Web 服务；后续重启不会覆盖你在网页设置中改过的新密码（如需强制覆盖，可显式设置 `XGENT_FORCE_WEB_PASSWORD=1`）。启动进入主服务进程前，明文密码会从子进程环境变量中清除。

启动后在宿主机打开 `http://127.0.0.1:8790` 即可登录。如需同时启用 Telegram Bot，在 `.env` 或环境变量中补充 `BOT_TOKEN` 与 `AUTHORIZED_USER_ID`。

## 可选 Chromium 预览

Telegram 端 HTML/SVG 无头高清截图预览依赖 Playwright Chromium。默认构建不安装浏览器以保持镜像精简；需要启用时可在 `docker-compose.yml` 中把 `INSTALL_PLAYWRIGHT_BROWSER` 设为 `"1"` 后重新构建。

## 健康检查与日志

容器内置对 `http://127.0.0.1:${XGENT_WEB_PORT:-8790}/healthz` 的健康检查：

```bash
docker compose ps
docker compose logs -f xgent
```

进入容器使用本地 CLI：

```bash
docker compose exec xgent python /data/xgent_cli.py
```
