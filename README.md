# Server Setup

为 Debian 12 / 13、Ubuntu 22.04 / 24.04 服务器准备的单文件 Python 初始化脚本。需要 systemd、OpenSSH 和 Python 3，无需 pip。

## 一条命令初始化

先确认商家控制台可用，并用 root 密钥直接登录。以下命令在 Bash 中执行。终端仍可用于输入 Komari 的注册密钥。

### 下载当前主分支并启动

```bash
cd /root && curl -fsSL https://raw.githubusercontent.com/speakway/server-setup/main/server-setup.py -o server-setup.py.new && mv -fT server-setup.py.new server-setup.py && python3 server-setup.py apply
```

### 校验 1.2 版本后启动（推荐）

以下命令在 SHA-256 校验通过后才替换 `/root/server-setup.py` 并启动。

```bash
cd /root && curl -fsSL https://raw.githubusercontent.com/speakway/server-setup/main/server-setup.py -o server-setup.py.new && echo 'a2cb4b6ff735af3cbeae42b97ca532099bb30d3daacb8bec547f4259e4b1b6f9  server-setup.py.new' | sha256sum -c - && mv -fT server-setup.py.new server-setup.py && python3 server-setup.py apply
```

默认带宽为 500 Mbps。首次只想预览时，把最后的 `apply` 换成 `check`。版本 1.2 的校验值已写在命令中，脚本升级后请重新复制对应版本的命令。

**执行前请留意**　默认禁止 root 密码登录、给当前 SSH 端口限频、关闭普通 Ping 应答，并对公网放行 TCP 443 和 2222。可用 `--panel 203.0.113.5` 指定实际面板出口 IP 或网段来限制 2222。保留已有自定义规则，请核对最终列表。默认升级软件，配置日常更新，清理无用依赖和 APT 缓存。成功后如有 `/run/reboot-required`，60 秒后自动重启。加 `--no-reboot` 可跳过本次重启。

## 常用命令

下载后可以直接使用本机副本。

```bash
python3 /root/server-setup.py check
python3 /root/server-setup.py apply --mbps 300 --hostname HK-EDGE-01
python3 /root/server-setup.py status
python3 /root/server-setup.py --help
```

- `check` 预览变更。默认从本机 443 连接估计延迟，无可用样本时尝试 Ping 223.5.5.5。经过中转时可用 `--rtt 50` 指定毫秒数。
- `apply` 配置 BBR、fq、Swap、SSH、UFW、系统日志及软件维护。主机名只在传入 `--hostname` 时修改。
- `status` 只读检查本机状态，不测延迟。可用 `status --panel 203.0.113.5` 复核管理端口来源。
- `rollback` 仅在中断或自动恢复失败且仍有备份时使用，恢复本次网络、SSH 和防火墙变更。不会降级软件、移除 Swap 或取消已配置的自动更新。成功后临时备份会删除。

## 可选的 Komari 探针

替换示例面板地址。自动发现首次注册时在终端隐藏输入 AD Key。不要把密钥写进命令、仓库或问题反馈。

```bash
python3 /root/server-setup.py apply --mbps 300 --hostname HK-EDGE-01 --komari https://monitor.example.com:4430 --komari-auto
```

只安装探针时使用下面的命令。

```bash
python3 /root/server-setup.py komari https://monitor.example.com:4430 --komari-auto
```

AD Key 不写入节点配置。节点独立 Token 存在 `/opt/komari/config.json`，供 Agent 持续运行。重复执行时复用同一面板的本地 Token。重装后若要接回旧节点，将 `--komari-auto` 换成 `--komari-token-file -`，按提示输入旧 Token。

脚本要读取自身文件并使用交互式终端。请采用先下载再运行的方式，避免直接将脚本通过管道传给 Python。
