# Server Setup 1.3

Debian 12 / 13、Ubuntu 22.04 / 24.04 服务器初始化脚本。需要 systemd、OpenSSH 和 Python 3，无需 pip。

## 一键交互初始化

确认商家控制台可用，然后用 root 密钥直接 SSH 登录，在 Bash 终端执行。需要 curl 和系统自带的 sha256sum。

```bash
bash <(curl -fsSL https://raw.githubusercontent.com/speakway/server-setup/main/install.sh)
```

启动器会下载并校验 Python 脚本。校验通过后更新 `/root/server-setup.py`，默认进入 `setup` 引导。按提示输入主机名、套餐带宽、延迟、端口和可选的 Komari 配置，核对预览后确认。最后输入 `n` 取消初始化，本机保留已下载的脚本。只想预览可在命令末尾加 `check`。

## 防火墙怎么填

| 输入项 | 直接回车 | 输入 `none` | 自定义示例 |
| --- | --- | --- | --- |
| 放行 TCP 端口 | 采用 443 | 不新增公网 TCP 业务端口 | `443,8443,8000-8010` |
| 放行 UDP 端口 | 不新增 | 不新增 | `443,5000-5010` |

- **`none` 不会关闭以前放行的端口。** 如果已有 2222 规则，重新运行仍会保留。请核对预览和最终 UFW 列表。
- 自定义值会替代该项默认值。只填 `8443` 不会额外添加 443。列表接受中英文逗号，范围包含首尾，端口限 1–65535。重复或重叠端口会合并。
- 当前 SSH 端口自动识别，默认限制新连接频率。输入的 TCP 范围即使包含 SSH 端口，也会排除该端口，SSH 仍单独管理。同号 UDP 可独立配置。
- 填在公网列表里的端口会向所有来源放行。管理服务如需限制来源，使用下方的 `--allow-from`。脚本保留自定义规则，遇到冲突会提示核对。
- 1.3 移除了 `--panel` 和固定的管理端口。全新机器不再默认开放 2222。使用该端口的节点，记得按实际需要添加放行。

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

- `check` 只读预览。默认从本机 443 连接估计延迟，无可用样本时尝试 Ping 223.5.5.5。采样独立于端口放行。经过中转时可用 `--rtt 50` 指定毫秒数。
- `apply` 直接执行，无交互确认。默认带宽 500 Mbps，保留主机名。配置 BBR、fq、Swap、日志限制、UFW 和 SSH，禁止 root 密码登录，关闭普通 Ping 应答。默认升级软件、配置日常安全更新、清理无用依赖和 APT 缓存。
- `status` 只读检查本机状态，默认根据 UFW 当前规则查看监听。要核对指定规则，可加与初始化相同的 `--tcp`、`--udp` 和 `--allow-from`。本机监听不代表外网一定可达。
- `rollback` 仅在中断或自动恢复失败且仍有备份时使用，恢复本次网络、SSH 和防火墙变更。不会降级软件、移除 Swap 或取消已配置的自动更新。成功后临时备份会删除。

**自动重启**　`setup` 或 `apply` 成功后如存在 `/run/reboot-required`，60 秒后自动重启。加 `--no-reboot` 可跳过本次重启。

## Komari 探针

交互引导可选择跳过探针。自动发现首次注册时在终端隐藏输入 AD Key。不要把密钥写进命令、仓库或问题反馈。单独安装时替换示例面板地址。

```bash
python3 /root/server-setup.py komari https://monitor.example.com:4430 --komari-auto
```

AD Key 不写入节点配置。节点独立 Token 存在 `/opt/komari/config.json`，供 Agent 持续运行。重复执行时复用同一面板的本地 Token。重装后若要接回旧节点，将 `--komari-auto` 换成 `--komari-token-file -`，按提示输入旧 Token。

## 手动校验 1.3

如需固定 Python 脚本的 SHA-256，可复制下面的命令。下载内容变化时将停止，保留旧文件。

```bash
cd /root && curl -fsSL https://raw.githubusercontent.com/speakway/server-setup/main/server-setup.py -o server-setup.py.new && echo '90260852ddf63babe797689e4172ad350a534be39441e01072548f94074f0b72  server-setup.py.new' | sha256sum -c - && mv -fT server-setup.py.new server-setup.py && python3 server-setup.py setup
```
