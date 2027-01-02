# Server Setup 1.8.3

Debian 12 / 13、Ubuntu 22.04 / 24.04 服务器初始化脚本。需要 systemd、OpenSSH 和 Python 3，无需 pip。

## 管理机应用部署（独立脚本，试用版）

已完成系统初始化的全新管理机可使用 [部署指南](DEPLOY.md)。先运行只读检查，确认环境后再交互安装。不要在已有业务的机器上直接执行部署。

```bash
bash <(curl -fsSL https://raw.githubusercontent.com/speakway/server-setup/main/deploy.sh) check
```

远程 Komari 仍要求 HTTPS。本机仅额外允许固定地址 `http://127.0.0.1:25774` 配合手动节点 Token，禁止 HTTP 自动发现。

## 一键交互初始化

确认商家控制台可用，然后用 root 密钥直接 SSH 登录，在 Bash 终端执行。需要 curl 和系统自带的 sha256sum。

```bash
bash <(curl -fsSL https://raw.githubusercontent.com/speakway/server-setup/main/install.sh)
```

启动器会下载并校验 Python 脚本。校验通过后更新 `/root/server-setup.py`，默认进入 `setup` 引导。先选择服务器用途，按提示填写配置，核对预览后确认。最后输入 `n` 取消初始化，本机保留已下载的脚本。只想预览可在命令末尾加 `check`。

| 用途 | Docker / Compose | 默认公网 TCP | 延迟测量 |
| --- | --- | --- | --- |
| 1 普通服务器 `general`（默认） | 可选，默认跳过 | 443 | 自动，可指定 |
| 2 Remnawave 节点机 `node` | 安装或复用，启动 Node | 443、2222 | 默认等待业务流量 |
| 3 管理服务器 `manager` | 安装或复用 | 80、443 | 跳过 |

SSH 单独管理，UDP 默认不新增。可用 `--role` 指定用途。没有指定用途时，`check`、`apply` 和带有 Docker 或 Node 开关的 `setup` 延续原有逻辑。

## 多队列网卡与 fq

使用 `tc qdisc show dev eth0` 时，请将 `eth0` 换成实际出口网卡名。

- 普通单队列网卡会尝试将自动分配的 `fq_codel` 或 `pfifo_fast` 在运行中切换为 `fq`。
- 对于 `mq 0:` 下由系统分配的上述子队列，脚本保留当前队列，设置并持久化 `net.core.default_qdisc=fq`。内核用这个默认值创建新的子队列。这样可避免旧版在 `parent :1` 等位置报 `Failed to find specified qdisc`。脚本保留网卡当前连接，等初始化成功后再判断是否需要重启。
- `status` 分别显示系统默认值和网卡实际队列。重启后请用 `python3 /root/server-setup.py status` 复核。看到 `mq` 根队列和 `fq` 子队列即符合预期。自定义队列和限速策略继续保留。

如果旧版在该步骤停止，并明确提示网络已恢复、临时备份已清理，可用上方命令重新下载并执行。使用原来的角色和端口选择即可，检查预览后再确认。

## 系统时区

三种角色都默认使用 `UTC`，无需额外回答问题。现有时区是 `UTC` 或 `Etc/UTC` 时跳过写入。需要其他时区，在每次初始化时指定 `--timezone`，例如 `Asia/Shanghai`。修改宿主机时区可能改变按本地时间触发的计划任务，脚本不修改容器环境变量、数据库或面板的时区设置。

```bash
python3 /root/server-setup.py check --role manager
python3 /root/server-setup.py setup --role manager --timezone Asia/Shanghai
python3 /root/server-setup.py status
```

`check` 只预览变化，`status` 只显示实际时区。执行时先读取原时区，写入后重新核对，失败会尝试恢复原时区。预览、执行后和状态检查均显示 UTC 时间、北京时间和 NTP 同步状态。脚本不会调整时间源。

## 管理服务器

准备好 Docker Engine、Compose 和系统基础环境，供后续部署反向代理、面板或订阅服务。安装阶段不部署业务容器、数据库、Remnawave Node 或 Docker 管理面板。Komari Agent 默认跳过，按需开启。

先下载脚本并预览管理机计划，第二条命令进入交互确认。

```bash
bash <(curl -fsSL https://raw.githubusercontent.com/speakway/server-setup/main/install.sh) check --role manager
python3 /root/server-setup.py setup --role manager
```

- 系统仍配置 SSH、UFW、BBR 和 fq、Swap、系统日志及安全更新。跳过带宽输入、连接采样与 Ping 测量，保留 TCP 缓冲区上限。管理模式不接受 Node 部署或带宽、RTT 调优参数。
- 默认开放 80、443 供反向代理使用。只提供 HTTPS 且使用 DNS-01 或 TLS-ALPN-01 验证时可填 `443`。需要 Traefik 在源站接收 HTTP 并跳转，或使用 HTTP-01 验证时保留 80。暂不对外提供服务可填 `none`。已有放行规则保留，不会自动关闭 80 或 2222。若只提供 HTTPS，也请取消 Traefik 的公网 80 端口映射。
- 新装使用 Docker 官方 APT 源（[Debian](https://docs.docker.com/engine/install/debian/) / [Ubuntu](https://docs.docker.com/engine/install/ubuntu/)）。安装时禁止 APT 移除冲突包。仅在新装且没有 `/etc/docker/daemon.json` 时写入 [json-file 日志轮转](https://docs.docker.com/engine/logging/drivers/json-file/)，默认每个容器最多保留 3 个 10 MiB 文件。已有 Docker 复用原日志配置，检查服务与 Compose，缺插件时尝试从现有软件源补装。
- [Docker 发布的端口可能绕过 UFW](https://docs.docker.com/engine/network/packet-filtering-firewalls/#docker-and-ufw)。建议只公开反向代理端口，数据库和缓存留在容器网络内。后续网络回滚会保留已安装的软件、Docker 软件源和日志配置。

## 自定义 Ping 目标

在 RTT 提示中输入 `ping`，下一步填写 IPv4、IPv6 或完整域名。直接回车沿用 `223.5.5.5`。等待业务流量时选择「2 Ping」也可指定目标。请只填地址，不含协议、端口和路径。

```bash
python3 /root/server-setup.py check --ping-target 1.1.1.1
python3 /root/server-setup.py check --ping-target 2606:4700:4700::1111
python3 /root/server-setup.py check --ping-target example.com
python3 /root/server-setup.py check --rtt auto --ping-target example.com
```

- 单独指定 `--ping-target` 会直接 Ping。配合 `--rtt auto` 时，先采集业务连接，只在没有有效 TCP 样本时使用指定目标。纯 TCP 模式和手填毫秒数不能与此参数同时使用。
- 域名每轮解析一次，优先 IPv4，五次探测使用同一 IP。若要测特定线路，直接填对应 IP。请将示例域名替换为允许 Ping 的实际目标。
- 解析失败或没有有效回复时，保留原 TCP 缓冲区上限。默认自动回退仍要求至少 3 个有效回复且中位数不低于 10 ms。手动选择 Ping 时会提示样本不足或延迟偏低，并使用有效结果。
- 测量的是服务器到指定目标的往返延迟。探测目标只在本次运行使用，不改变出口网卡识别、入站 Ping 应答或防火墙规则。

## Docker 和 Remnawave Node

引导中选择 2，或使用 `setup --role node`。仅需 Docker 的普通服务器可选择 1，然后选择安装 Docker。

1. 在面板准备节点，管理端口填 `2222`。首次部署按提示粘贴 `SECRET_KEY`，输入不回显。可直接粘贴密钥值或单行 `SECRET_KEY=...`。最后确认后才写入磁盘。
2. 脚本准备 Swap，复用本机 Docker 或下载并执行 [Docker 官方安装脚本](https://get.docker.com)，启用服务和开机启动，检查 Compose 插件。生产环境如需固定版本，可提前自行安装。
3. 启动 `remnanode`，检查容器运行且本机 2222/TCP 监听。**看到等待提示后，在面板确认在线、关联配置，客户端选中该节点并打开网页或下载文件。** 现有防火墙和商家安全组仍可能拦截连接。
4. 发现活跃的公网对端后采集 5 轮 TCP RTT，再应用网络、SSH 和 UFW 配置。连接样本只反映本机到上一跳，无法确认用户身份或验证面板在线。

每轮最多等 300 秒。引导中可按回车提前选择继续等待、Ping、手动填写 RTT 或保留缓冲区上限。非交互 `apply` 到时按所选模式继续，默认无样本时回退 Ping，`--rtt tcp` 不回退。指定 `--rtt 50` 或 `--rtt ping` 直接跳过等待。

### 文件和重跑

- 新项目在 `/opt/remnanode/`。目录权限 700，`docker-compose.yml` 和 `.env` 均为 600。密钥以明文保存在 `.env`，Compose 引用变量。具有 Docker 管理权限的用户可以查看容器环境，请勿分享完整 inspect 或 config 输出。
- 使用 `remnawave/node:latest`、host 网络、`NET_ADMIN`、`restart: always`，nofile 软硬上限均为 1048576。json-file 日志每份 10m，最多 3 份。管理端口默认对所有来源开放，未配置 DDNS。
- 复用匹配的运行中容器，不改其原配置。已有镜像不主动更新。同名容器配置不符或自定义项目需要接管时停止。拉取失败后保留已写入的配置，重跑可复用，无需再次输入密钥。重新指定密钥文件不会替换原密钥。
- 网络回滚不卸载 Docker 或 Node。已有节点若只想运行基础初始化，可加 `--no-docker --no-node`，自行指定需要的防火墙端口。

### 常用参数

`apply` 默认不安装 Docker 或 Node。`--docker` 只准备 Docker 和 Compose，`--node` 自动包含 Docker。`check --node` 只预览和测量当前连接，不读密钥文件、不等待、不安装。

```bash
python3 /root/server-setup.py check --node
python3 /root/server-setup.py apply --node --mbps 300
python3 /root/server-setup.py apply --node --rtt 50
python3 /root/server-setup.py apply --node --rtt-port 8443 --tcp 8443,2222
```

- `--rtt-port` 默认 443，只指定采样 TCP 端口。改变业务端口时需单独指定放行列表。
- `--wait-traffic` 可设 0 至 3600 秒，0 表示立即采样。未选择部署 Node 时默认不等待。
- 无人值守可用 `--node-key-file` 指定 root 私有文件（建议 600），或用 `--node-key-file -` 读取标准输入。两者均隐含 `--node`。不要将实际密钥放在命令行、GitHub 或日志中。

## 防火墙怎么填

| 输入项 | 直接回车 | 输入 `none` | 自定义示例 |
| --- | --- | --- | --- |
| 放行 TCP 端口 | 普通主机 443，节点机 443、2222，管理机 80、443 | 不新增公网 TCP 业务端口 | `443,8443,8000-8010` |
| 放行 UDP 端口 | 不新增 | 不新增 | `443,5000-5010` |

- **`none` 不会关闭以前放行的端口。** 如果已有 2222 规则，重新运行仍会保留。请核对预览和最终 UFW 列表。
- 自定义值会替代该项默认值。只填 `8443` 不会额外添加 443。列表接受中英文逗号，范围包含首尾，端口限 1–65535。重复或重叠端口会合并。
- 当前 SSH 端口自动识别，默认限制新连接频率。输入的 TCP 范围即使包含 SSH 端口，也会排除该端口，SSH 仍单独管理。同号 UDP 可独立配置。
- 填在公网列表里的端口会向所有来源放行。管理服务如需限制来源，使用下方的 `--allow-from`。脚本保留自定义规则，遇到冲突会提示核对。
- 部署 Node 或在未指定角色时识别到运行中的匹配容器时，默认公网 TCP 为 `443,2222`。已有 2222 自定义限制时保留原规则。指定 `--no-node` 会跳过自动添加 2222。输入 `none` 或仅填 `443` 后，请确认面板仍能连接。

### 执行前对比防火墙变更

在已经装好业务程序的机器上，可先让客户端通过 TCP 443 传输数据，再执行初始化，方便脚本采集连接 RTT。无需重新安装 Docker 或 Node。

用 `check` 可以只看计划。下面的示例假设已有 SSH 限频、TCP 443 和 8443 放行规则。

```bash
python3 /root/server-setup.py check --tcp 443,9443 --udp none
```

```text
[防火墙变更计划 · UFW]
  UFW               已启用
  默认入站          拒绝（保持）

  端口 / 协议         已有配置      执行计划    来源或原规则
  22/TCP SSH          限频          保持不变    所有来源
  443/TCP             放行          保持不变    所有来源
  9443/TCP            无匹配规则    新增放行    所有来源
  8443/TCP            放行          保留已有    所有来源

  新增 1  调整 0  保持 2  保留 1  删除 0  冲突 0
```

表格按 UFW 保存的规则统计，连续端口范围算一项。同一条规则的 IPv4、IPv6 实际生效情况在执行后复核。SSH 普通放行改成限频记为一次调整。未安装 UFW 时按空规则预估，停用时会列出已保存的规则。发现冲突会停止，执行前若计划变化也会提示重新核对。

### 仅允许指定来源

以下示例向公网开放 TCP 443，同时仅允许示例 IP 访问 2222/TCP。请替换为实际出口 IP。使用 `setup` 时仍会询问其他未指定的选项。

```bash
python3 /root/server-setup.py setup --tcp 443 --allow-from 2222/tcp=203.0.113.5
```

`--allow-from` 可重复，支持单个 IPv4 / IPv6 地址或 CIDR 网段。限制来源的端口不能同时列在对应的公网列表中。如只允许特定来源访问 443，请显式取消 TCP 默认值。

```bash
python3 /root/server-setup.py check --tcp none --allow-from 443/tcp=203.0.113.0/24
```

## 非交互模式和状态检查

下载后可直接使用本机副本。下列命令按需选择。

```bash
python3 /root/server-setup.py setup
python3 /root/server-setup.py check --tcp 443,8443 --udp none
python3 /root/server-setup.py apply --mbps 300 --hostname HK-EDGE-01 --tcp 443,8443 --udp none
python3 /root/server-setup.py status
python3 /root/server-setup.py --help
```

- `check` 只读预览。管理服务器跳过测量，其他用途默认从本机 443 连接估计延迟，无可用样本时尝试 Ping 223.5.5.5。采样独立于端口放行。经过中转时可用 `--rtt 50` 指定毫秒数。
- `apply` 直接执行，无交互确认。默认带宽 500 Mbps，保留主机名。配置 BBR、fq、Swap、日志限制、UFW 和 SSH，禁止 root 密码登录，关闭普通 Ping 应答。默认升级软件、配置日常安全更新、清理无用依赖和 APT 缓存。
- `status` 只读检查本机状态，默认根据 UFW 当前规则查看监听。要核对指定规则，可加与初始化相同的 `--tcp`、`--udp` 和 `--allow-from`。本机监听不代表外网一定可达。
- `rollback` 仅在中断或自动恢复失败且仍有备份时使用，恢复本次网络、SSH 和防火墙变更。不会降级软件、移除 Swap 或取消已配置的自动更新。成功后临时备份会删除。

## 初始化后自动重启

三个角色均适用。`setup` 或 `apply` 全部成功后，满足以下任一条件就安排 **60 秒后重启**，届时 SSH 和业务连接会断开。

- 系统存在 `/run/reboot-required` 标记。
- 本次把系统默认队列从 `fq_codel` 或 `pfifo_fast` 改为 `fq` 并持久化，结束时同一出口网卡的 `mq 0:` 下仍有待切换的系统子队列。

两项同时满足也只安排一次。单队列已在线切换、所有子队列已是 `fq`、无法确认网卡或默认值原本就是 `fq` 时，不会因网卡队列重启。初始化失败、取消或只读检查都不会新增重启计划。

- 如需留到维护窗口再手动重启，运行初始化命令时加 `--no-reboot`。
- 若已开始倒计时，在 60 秒内执行 `systemctl stop maintenance-reboot.timer` 可取消本次计划。
- 重启后请运行 `python3 /root/server-setup.py status`，检查系统默认队列和出口网卡实际子队列。

## Komari Agent（采集端）

这里仅安装本机采集端，需要已有可用的 Komari 面板。管理服务器默认跳过（[y/N]），普通服务器和节点机默认安装（[Y/n]）。如果打算在管理机上部署面板，可先跳过，等面板可用后再单独安装 Agent 监控本机。

自动发现首次注册时在终端隐藏输入 AD Key。不要把密钥写进命令、仓库或问题反馈。单独安装时替换示例面板地址。

```bash
python3 /root/server-setup.py komari https://monitor.example.com:4430 --komari-auto
```

AD Key 不写入节点配置。节点独立 Token 存在 `/opt/komari/config.json`，供 Agent 持续运行。重复执行时复用同一面板的本地 Token。重装后若要接回旧节点，将 `--komari-auto` 换成 `--komari-token-file -`，按提示输入旧 Token。

## 手动校验 1.8.3

如需固定 Python 脚本的 SHA-256，可复制下面的命令。下载内容变化时将停止，保留旧文件。

```bash
cd /root && curl -fsSL https://raw.githubusercontent.com/speakway/server-setup/main/server-setup.py -o server-setup.py.new && echo '0723d013ec38e46e4fe3683e082ca59fc1adec9769a17772bd5589423ea69473  server-setup.py.new' | sha256sum -c - && mv -fT server-setup.py.new server-setup.py && python3 server-setup.py setup
```
