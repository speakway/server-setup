# 管理机应用部署 0.1.0-rc.1

本版用于已完成系统初始化的 Debian 13 全新管理机。首次安装先在可重建的机器或有快照的环境试跑。已做离线流程和配置规范测试，尚未在真实 Docker、Cloudflare 和各上游服务上联调。暂不提供旧数据迁移、镜像升级或一键还原。

## 先检查，再部署

用 root 密钥登录 SSH。在 Bash 中下载启动器并执行预检。启动器将校验过的 Python 脚本保存为 `/root/server-deploy.py`。预检不创建容器或 DNS 记录。

```bash
bash <(curl -fsSL https://raw.githubusercontent.com/speakway/server-setup/main/deploy.sh) check
```

确认 Docker 和 Compose 可用，443/TCP 已放行且端口空闲。19000 和 25774 只绑定本机，不需要放行。需要 HTTP 跳转时再开放 80。脚本不调整 UFW、SSH，不重启主机。Docker 发布端口前还应核对云防火墙。

```bash
python3 /root/server-deploy.py setup
```

- 只输入管理机专用的 Cloudflare 区域，如 `example.com`。另一个域名和家庭 DDNS 不在管理范围内。
- 在 Cloudflare 创建 API Token，权限为 Zone / Zone / Read 和 Zone / DNS / Edit，资源只选管理机区域。隐藏输入，不用 Global API Key。Token 需留在本机供 Traefik 续签，只由 root 及 Traefik 使用。不会提交到仓库。
- 默认单独创建 auth、panel、sub、monitor、code 五条 A 记录，可选 AAAA 和橙云代理。确认自动探测的公网地址。冲突的已有记录需自行核对，脚本不做覆盖或删除。关闭自动创建时，仍需 Token 做 DNS-01 验证，并在浏览器登录前自行完成解析。
- 证书覆盖 `*.example.com`，不覆盖根域或多级子域。脚本不创建泛解析。橙云需 Full (strict)，避免为动态页面和订阅启用全站缓存。默认仅 DNS。
- 不接受已有项目目录、同名网络或 Compose 项目。首次安装按镜像来源拉取并保存实际摘要，后续 setup 复用锁定值。确认计划前不进行写入。首次来源见 server-deploy.py 中的 TAGS。
- 出错或中断时保留已创建的记录、密钥和数据。修复外部问题后重跑 setup。不要删除 state.json、secrets.env 或数据目录。若是磁盘故障、容器数据丢失或手动改过正式配置，请先检查备份。
- 需要核对日志时，在对应的 /opt 项目目录运行 `docker compose -p app-项目名 logs --tail 60`，项目名见下表。日志可能含敏感数据，发给他人前先脱敏。

## 首次登录

1. 域名和证书就绪后访问向导给出的 auth 地址。管理员为 `akadmin`。在另一条 root SSH 连接中运行 `grep '^AUTHENTIK_BOOTSTRAP_PASSWORD=' /opt/authentik/bootstrap.env`，只读取初始密码，去掉外层单引号。请马上修改密码、绑定 TOTP、保存恢复方式，在无痕窗口验证登录后再输入 `MFA`。不要发出终端截图。
2. 脚本检查管理员已确认 TOTP，通过 Authentik API 绑定三个单应用 ForwardAuth 提供方、内置 Outpost 和管理员访问策略。默认认证流程将拒绝未配置 MFA 的账号。只用于新的独立 Authentik 实例。首次引导 Token 在配置后撤销，worker 移除引导变量。本阶段如中途暂停，请尽快继续完成，避免长时间保留引导凭据。
3. 在受保护的 panel 域名创建 Remnawave 管理员，在 monitor 域名完成 Komari 首次初始化。Komari 采用本机 SQLite，设置独立强密码，若不希望公开监控信息，开启 Komari 私有站点。请先验证登录再输入 `READY`。最终 monitor 域名由 Komari 自身认证，以允许远程探针上报。
4. 在 Remnawave 设置中为订阅页新建 API Token，需允许订阅操作及校验使用的系统统计读取。在 SSH 隐藏输入。订阅页通过内部网络连接面板。订阅地址需能被客户端直接请求，不挂 Authentik。请妥善保管订阅链接。
5. 默认安装宿主机 Komari Agent。先在 Komari 手动添加本机，把该节点专属 Token 输入向导。复用 Server Setup 1.8.3 的独立 komari 子命令，仅允许固定回环地址 `http://127.0.0.1:25774` 使用 HTTP。保留之前的每月稳定版更新及关闭远程控制设置。检测到已有服务或配置会跳过，需核对其上报目标。
6. code 域名先经过 Authentik，再输入 `/opt/code-server/secrets.env` 里的 PASSWORD。禁止给编辑器挂载宿主机 Docker Socket 或生产目录。编辑器本身可访问运行时注入给它自己的密码，其他服务的密钥不会注入其中。

## 服务与目录

| 项目名 | 路径 | 容器 |
|---|---|---|
| postgres | /opt/postgres | PostgreSQL 18，UTC，两个数据库和独立普通角色 |
| authentik | /opt/authentik | Server 和 Worker，使用 PostgreSQL |
| traefik | /opt/traefik | 文件配置、DNS-01、HTTPS |
| remnawave | /opt/remnawave | Panel 和仅用 Unix Socket 的 Valkey |
| subscription | /opt/remnawave/subscription | 订阅页面 |
| komari | /opt/komari-server | Komari Server |
| code | /opt/code-server | 非 root code-server，默认 1 核、1 GiB |

每个项目独立使用 `app-项目名`。正式配置由 root 持有，普通参数存放在 .env，敏感值在独立的 secrets.env。不要把密钥写入草稿。Traefik ACME 私钥位于 /opt/traefik/acme.json。部署状态及镜像摘要在 /opt/server-deploy。通过 root SSH 修改 secrets.env 后，需在相应目录使用正确项目名重建相关容器。数据库和应用主密钥轮换需要另行同步，直接改文件可能导致数据无法访问。

## 通过浏览器修改配置

浏览器中的 /workspace 是独立草稿区。YAML 使用 JSON 兼容格式，请保留双引号和括号。草稿只展示普通值及密钥文件引用。保存不会触发发布。使用 SSH 检查差异，输入 APPLY 才会备份原配置并重建目标项目，期间相关服务会短暂中断。若启动检查失败，脚本尝试恢复旧配置，不回滚业务数据。发布 PostgreSQL 或 Traefik 会影响其他项目，建议在维护窗口操作。

```bash
python3 /root/server-deploy.py apply remnawave
python3 /root/server-deploy.py apply traefik
```

首版支持修改容器 CPU、内存、进程数和日志大小及份数，Traefik 日志等级、浏览器 referrerPolicy 和 stsSeconds，面板 API_INSTANCES、METRICS_USER，订阅页 TRUST_PROXY，编辑器 DO_NOT_TRACK 及 Authentik 错误上报开关。变更镜像、命令、挂载、端口、网络、域名、认证规则或任意其他变量均会被拒绝。新增文件不会被读取。已发布配置以 state.json 为准，直接修改生产模板可能阻止重跑。

## 状态与备份

```bash
python3 /root/server-deploy.py status
python3 /root/server-deploy.py backup
systemctl list-timers server-deploy-backup.timer
```

- status 检查容器和本机 HTTPS。还要从外网验证证书、确认匿名用户不能访问面板和编辑器，实际拉取测试订阅、检查节点上报，在 Komari 中确认本机在线。
- 默认每天 UTC 03:15 起随机延迟最多 10 分钟备份。/opt/backups/server-deploy 保留最近 7 天成功生成的本地副本。包含两份 PostgreSQL 自定义格式转储、正式配置与密钥、部署状态及能识别到的 Komari 数据目录顶层 SQLite 数据库。历史草稿、Agent 文件、Authentik 上传文件、编辑器扩展以及非 SQLite 监控数据不在备份范围内。
- 备份包含明文敏感信息。请在上线前独立验证恢复，并另外制作加密异地备份。备份不替代宿主机快照。保留完整系统恢复需要的上传文件和其他数据卷。

## 离线验证

`python3 -B test_deploy.py` 运行本地模拟测试。可将 COMPOSE_SCHEMA 指向官方 compose-spec.json 并安装 jsonschema，额外验证 5 个阶段、两种 HTTP 入口组合的所有 Compose 配置。测试不创建真实容器、修改解析或重启主机。
