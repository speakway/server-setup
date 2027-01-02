#!/usr/bin/env python3
"""服务器初始化 1.8.3
Debian 12 / 13 · Ubuntu 22.04 / 24.04 · systemd + OpenSSH

常用命令
    python3 server-setup.py setup              # 交互引导，预览后确认
    python3 server-setup.py setup --role manager  # 管理机，准备 Docker 与 Compose
    python3 server-setup.py check --role manager  # 只读预览管理机计划
    python3 server-setup.py status             # 只读查看当前状态
    python3 server-setup.py check              # 只读预览
    python3 server-setup.py apply              # 500 Mbps，不安装 Docker 或 Node
    python3 server-setup.py apply --node       # 部署或复用 Node，等待业务流量
    python3 server-setup.py apply --mbps 300   # 300 Mbps
    python3 server-setup.py apply --rtt ping   # 跳过 443，直接 Ping
    python3 server-setup.py check --ping-target 1.1.1.1  # 预览时指定 Ping 目标
    python3 server-setup.py apply --rtt 50     # 手动设为 50 ms
    python3 server-setup.py apply --no-reboot  # 本次不重启
    python3 server-setup.py --help             # 查看全部选项

Komari Agent（采集端，可选）
    python3 server-setup.py komari https://monitor.example.com:4430 --komari-auto
    python3 server-setup.py apply --hostname HK-EDGE-01 --komari https://monitor.example.com:4430 --komari-auto
    首次自动注册时隐藏输入面板 AD Key。无人值守可改用 --komari-ad-key-file 文件路径。
    省略自动发现参数时使用节点 Token。单独运行 komari 不初始化系统、不安排重启。

执行前
    1. 确认商家控制台可用。用 root 密钥登录，脚本放在 /root。
    2. 管理服务器跳过延迟测量。普通服务器或节点直连时让客户端通过 TCP 443 传输数据。无样本时自动 Ping 223.5.5.5。
    3. 经中转时，443 只测到上一跳。可用 --rtt ping 或填写实测毫秒数。

默认行为
    · 启用 BBR + fq，保留已有自定义队列。
    · 禁止 root 密码登录，限制 SSH 连接频率，关闭 Ping 应答。
    · 普通服务器默认 TCP 443，节点机 443、2222，管理服务器 80、443。
    · --tcp none 不新增公网 TCP，已有规则不会删除。
    · 检查 Swap，升级软件，解除 APT 更新任务屏蔽并启用安全更新，清理无用依赖。
    · 系统时区默认 UTC，检查时间同步和磁盘，限制 journald 日志。只有指定 --hostname 才改主机名。
    · 最终检查通过后删除临时备份。系统要求或本次切换 fq 仍需重建多队列时，成功后延迟 60 秒重启。
"""

import argparse
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from typing import NamedTuple
from collections import deque
import contextlib
import hashlib
import ipaddress
import json
import math
import os
import platform
from pathlib import Path
import re
import shlex
import shutil
from statistics import median
import subprocess
import sys
import tempfile
import threading
import unicodedata
import time
import uuid

BASE = Path("/var/lib/system-maintenance")
PENDING = BASE/"pending"
FQ_RETRY = Path("/run/fq-retry.sha256")
BOOT_ID = Path("/proc/sys/kernel/random/boot_id")
NET_CLASS = Path("/sys/class/net")
REBOOT_REQUIRED = Path("/run/reboot-required")
SHUTDOWN_PLAN = Path("/run/systemd/shutdown/scheduled")
REBOOT_UNIT = "maintenance-reboot"
REBOOT_PREVIEW = "系统要求或本次改为 fq 后多队列仍待切换时，成功后延迟 60 秒重启，SSH 将断开"
SSH = Path("/etc/ssh/sshd_config.d/00-00-root-login.conf")
TCP = Path("/etc/sysctl.d/99-zz-network-tuning.conf")
UFW_SYSCTL = Path("/etc/ufw/sysctl.conf")
MOD = Path("/etc/modules-load.d/tcp-congestion.conf")
FW = [Path("/etc/default/ufw"), Path("/etc/ufw/ufw.conf"),
      Path("/etc/ufw/user.rules"), Path("/etc/ufw/user6.rules")]
MARK = "# Managed host configuration 1\n"
QD = "net.core.default_qdisc"
CC = "net.ipv4.tcp_congestion_control"
RX, TX = "net.ipv4.tcp_rmem", "net.ipv4.tcp_wmem"
AUTO = "net.ipv4.tcp_moderate_rcvbuf"
KEYS = [CC, RX, TX, AUTO]
MIB = 1024 * 1024
SELF = Path(__file__).resolve()

STARTED = time.monotonic()
PHASE = "启动"

def log(*a):
    text = " ".join(map(str, a))
    if sys.stdout.isatty() and "NO_COLOR" not in os.environ:
        color = "31" if text.startswith(("失败", "已停止")) else (
            "36" if text.startswith("[") else "33" if text.startswith(
                ("注意", "跳过", "等待", "请", "已回滚", "提示")) else "32" if text.startswith(
                ("完成", "已核实", "初始化完成", "检查完成", "✓")) else "0")
        text = f"\033[{color}m{text}\033[0m"
    print(text, flush=True)

def step(n, title):
    global PHASE
    PHASE = title
    log("")
    log(f"[{n}/9] {title}")

def swap_mib():
    for line in read(Path("/proc/meminfo")).splitlines():
        if line.startswith("SwapTotal:"):
            return int(line.split()[1]) // 1024
    return 0

SWAPFILE = Path("/swapfile")
SWAPUNIT = Path("/etc/systemd/system")/(SWAPFILE.name+".swap")
SWAPS = Path("/proc/swaps")
FSTAB = Path("/etc/fstab")

def swap_target(ram):
    require(ram > 0, "无法确定内存容量。")
    return 1024 if ram <= 2048 else 2048

def disk_budget():
    disk = shutil.disk_usage(SWAPFILE.parent)
    return disk.free // MIB, max(2048, math.ceil(disk.total / (10*MIB)))

def swap_plan(ram, swap):
    if swap:
        return 0, "保留现有 Swap 或 ZRAM"
    size = swap_target(ram)
    rows = read(SWAPS).splitlines()
    if not rows or not rows[0].startswith("Filename"):
        return 0, "无法读取 /proc/swaps"
    if len(rows) > 1:
        return 0, "活动 Swap 列表与 SwapTotal 不一致，请复查 /proc/swaps"
    if any(len(cols) >= 3 and cols[2] == "swap" for cols in
           (line.partition("#")[0].split() for line in read(FSTAB).splitlines())):
        return 0, "fstab 已配置 Swap，请检查为何未启用"
    if any(os.path.lexists(path) for path in (SWAPFILE, SWAPUNIT, "/swap.img")):
        return 0, "已有同名文件、单元或常用 Swap 文件，保留原配置"
    if any(Path("/sys/block").glob("zram*")):
        return 0, "发现已有 zram 设备"
    if not all(shutil.which(tool) for tool in ("findmnt", "mkswap", "swapon", "systemctl")):
        return 0, "缺少 findmnt、mkswap、swapon 或 systemctl"
    cap = re.search(r"(?m)^CapEff:\s*([0-9a-fA-F]+)", read(Path("/proc/self/status")))
    if not cap or not int(cap[1], 16) & (1 << 21):
        return 0, "缺少启用 Swap 所需的 CAP_SYS_ADMIN 权限"
    fs = cmd("findmnt", "-n", "-o", "FSTYPE", "-T", "/", optional=True)
    if fs not in ("ext4", "xfs"):
        return 0, f"根文件系统 {fs or '未知'}，仅自动处理 ext4/XFS"
    # 不依赖按类型过滤后没有匹配项时的退出码。查询失败不能当成没有 Swap。
    units = cmd("systemctl", "list-unit-files", "--full", "--no-legend", "--no-pager")
    require(any(re.match(r"^\S+\.\w+\s+\S+", row) for row in units.splitlines()),
            "systemctl list-unit-files 未返回可识别的单元列表，无法核实 Swap 配置。")
    if re.search(r"(?m)^\S+\.swap\s+(enabled(?:-runtime)?|generated|linked(?:-runtime)?)\b", units):
        return 0, "发现已配置的 Swap 单元，保留原配置"
    free, reserve = disk_budget()
    info = f"磁盘可用 {free} MiB，需预留 {reserve} MiB"
    if free < 1024 + reserve:
        return 0, f"{info}，新建 1 GiB Swap 还需释放 {1024+reserve-free} MiB"
    if free < size + reserve:
        size = 1024
        info += "，改建 1 GiB 以保留磁盘余量"
    return size, f"{info}，分配后预计剩余 {free-size} MiB"

def ensure_swap():
    step(3, "检查并启用必需的 Swap")
    active = swap_mib()
    size, why = swap_plan(machine()[0], active)
    if active:
        log(f"✓ 已启用 {active} MiB，保留已有 Swap 或 ZRAM。")
    else:
        require(size > 0, f"无活动 Swap，无法创建。{why}")
        log(f"正在创建 {size//1024} GiB Swap 文件 {SWAPFILE} …")
        make_swap(size)
    require(swap_mib() > 0, "未检测到可用 Swap，停止初始化。")

def swap_active():
    lines = SWAPS.read_text().splitlines()
    require(lines and lines[0].startswith("Filename"), "无法核对 Swap 状态。")
    return any(row.split()[0] == str(SWAPFILE) for row in lines[1:] if row.strip())

def make_swap(size):
    # O_EXCL 防止覆盖既有路径。逐块写零，避免稀疏文件。
    file_id = unit_id = None
    body = (f"[Unit]\nDescription=System swap file\n\n[Swap]\nWhat={SWAPFILE}\n"
            "\n[Install]\nWantedBy=swap.target\n")
    try:
        with open(SWAPFILE, "xb", opener=lambda path, flags: os.open(path, flags, 0o600)) as out:
            file_id = os.fstat(out.fileno())
            os.fchmod(out.fileno(), 0o600)
            zeros = bytes(MIB)
            for i in range(size):
                if i % 128 == 0:
                    free, reserve = disk_budget()
                    require(free >= size-i+reserve, "创建期间磁盘余量不足。")
                out.write(zeros)
            out.flush()
            os.fsync(out.fileno())
        free, reserve = disk_budget()
        require(free >= reserve and SWAPFILE.stat().st_size == size*MIB, "Swap 文件或磁盘余量异常。")
        cmd("mkswap", str(SWAPFILE), timeout=90)
        with SWAPUNIT.open("x", encoding="utf8", newline="\n") as out:
            unit_id = os.fstat(out.fileno())
            out.write(body)
            out.flush()
            os.fsync(out.fileno())
        cmd("systemctl", "daemon-reload", timeout=60)
        cmd("systemctl", "enable", SWAPUNIT.name, timeout=60)
        require(cmd("systemctl", "is-enabled", SWAPUNIT.name) == "enabled", "Swap 开机配置失败。")
        cmd("swapon", str(SWAPFILE), timeout=90)
        require(swap_active(), "未在 /proc/swaps 中找到新 Swap。")
    except BaseException:
        # 只清理本次创建且未启用的文件。绝不强制 swapoff。
        if file_id is not None and not swap_active():
            if unit_id and SWAPUNIT.exists() and os.path.samestat(unit_id, SWAPUNIT.lstat()):
                cmd("systemctl", "disable", SWAPUNIT.name, optional=True, timeout=60)
                SWAPUNIT.unlink()
                cmd("systemctl", "daemon-reload", optional=True, timeout=60)
            if SWAPFILE.exists() and os.path.samestat(file_id, SWAPFILE.lstat()):
                SWAPFILE.unlink()
        raise
    log(f"✓ 已启用 {size//1024} GiB Swap 文件，权限 600，开机自动加载。")

def swap_policy(rows, zswap):
    # 节点型 服务器 的经验初值，不以容量代替设备 I/O 成本。
    names = [line.split()[0] for line in rows.splitlines()[1:] if line.strip()]
    if not names:
        return None, "未能识别活动 Swap，保持原值"
    count = sum(bool(re.fullmatch(r"/dev/zram\d+", name)) for name in names)
    if count == len(names):
        return 100, "纯 zram"
    if count or zswap.lower() in ("1", "y", "yes", "true"):
        return 60, "混合 Swap 或 zswap"
    return 10, "常规 Swap 文件或分区"

def optional_values(before, args, swap, old, planned=False):
    result = {}
    ping = getattr(args, "no_ping", None)
    if ping is not None:
        for k in ("net.ipv4.icmp_echo_ignore_all", "net.ipv6.icmp.echo_ignore_all"):
            if not Path("/proc/sys", *k.split(".")).is_file():
                log("跳过内核未提供的参数", k)
                continue
            before[k] = netval(k)
            result[k] = "1" if ping else "0"
    k = "vm.swappiness"
    if not swap:
        log("未启用 Swap，跳过 vm.swappiness。")
        return result
    if not Path("/proc/sys/vm/swappiness").is_file():
        log("跳过内核未提供的参数", k)
        return result
    target = getattr(args, "swappiness", None)
    if target is None:
        rows = f"Filename\n{SWAPFILE}" if planned else read(SWAPS)
        target, reason = swap_policy(rows,
                                     read(Path("/sys/module/zswap/parameters/enabled")))
    else:
        reason = "手动指定"
    before[k] = netval(k)
    if target is not None or k in old:
        result[k] = str(target) if target is not None else before[k]
    if hasattr(args, "action"):
        args.swap_reason = reason
    return result

def require(ok, msg):
    if not ok:
        raise RuntimeError(msg)

def cmd(*args, timeout=20, optional=False):
    p = subprocess.run(list(map(str, args)), text=True, errors="replace",
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
    if p.returncode and not optional:
        name = " ".join(map(str, args)) if args[0] == "systemctl" else args[0]
        detail = p.stderr.strip() or p.stdout.strip() or "没有错误详情"
        raise RuntimeError(f"{name} 返回 {p.returncode}，{detail[:450]}")
    return p.stdout.strip() if not p.returncode else ""

def atomic(path, data, mode=0o600):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o755)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        temp = Path(f.name)
        f.write(data.encode())
        f.flush()
        os.fsync(f.fileno())
    try:
        os.chmod(temp, mode)
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)

def read(path):
    return path.read_text().strip() if path.is_file() else ""

def owned(path):
    require(not path.is_symlink() and
            (not path.exists() or path.read_text().startswith(MARK)),
            f"已有外部配置 {path}，为避免覆盖已停止。")

@contextlib.contextmanager
def lock():
    import fcntl
    with (BASE/"lock").open("a") as fd:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield

def machine():
    info = {}
    for line in Path("/proc/meminfo").read_text().splitlines():
        if line.startswith(("MemTotal:", "MemAvailable:")):
            info[line.split(":")[0]] = int(line.split()[1]) // 1024
    return info["MemTotal"], info["MemAvailable"]

def normalize(s):
    return " ".join(s.split())

def netval(k):
    return normalize(cmd("sysctl", "-n", k))

def values():
    return {k: netval(k) for k in KEYS}

def tune(before, ram, mbps, rtt, use_bbr, available=None, fix=False):
    # 估算单流在途量并留 20% 余量，按 RAM 保守封顶，只升自动调节上限。
    mib = math.ceil(mbps * rtt * 1000 / 8 * 1.2 / MIB) if rtt is not None else None
    # 启发式预算，不预留内存。RAM 或当前可用量过低时不增加上限。
    limit = min(128, ram // 48, (available // 24) if available is not None else 128)
    size = 0 if mib is None else min(1 << (max(8, mib) - 1).bit_length(),
                                      1 << (max(1, limit).bit_length() - 1))
    result = {}
    if use_bbr:
        result[CC] = "bbr"
    for key in (RX, TX):
        low, default, high = map(int, before[key].split())
        if fix and (low, default, high) == (16384, 16 * MIB, 16 * MIB):
            low, default = 4096, (131072 if key == RX else 16384)
            result[key] = f"{low} {default} {max(size * MIB, high)}"
        elif size >= 8 and high <= size * MIB:
            result[key] = f"{low} {default} {size * MIB}"
    result[AUTO] = "1"
    return result

def connection():
    items = os.getenv("SSH_CONNECTION", "").split()
    if len(items) != 4:
        return None
    addr, remote, local, port = items
    ipaddress.ip_address(addr)
    ipaddress.ip_address(local)
    require(0 < int(remote) < 65536 and 0 < int(port) < 65536, "SSH 端口无效")
    return addr, int(remote), local, int(port)

ROUTE_TARGET = "223.5.5.5"  # ip route get 只查询本地出口。
PING_TARGET = "223.5.5.5"   # 仅自动回退或 --rtt ping 时发送 ICMP 探测包。
PING_AUTO_MIN_COUNT = 3
PING_AUTO_MIN_MS = 10
RTT_ROUNDS = 5
RTT_MAX_IDLE_MS = 30000

def host_or_ip(text):
    text=text.strip().lower()
    try:
        ip=ipaddress.ip_address(text)
    except ValueError:
        name=text.removesuffix(".")
        if (not 1<=len(name)<=253 or "." not in name or not re.search("[a-z]",name.split(".")[-1])
                or not all(re.fullmatch("[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?",part) for part in name.split("."))):
            raise ValueError("请填写 IP 或完整域名，不含协议、端口和路径。") from None
        return name
    if ("%" in text or ip.is_unspecified or ip.is_multicast or getattr(ip,"ipv4_mapped",None)
            or str(ip)=="255.255.255.255"):
        raise ValueError("需要单播 IPv4 或 IPv6 地址。")
    return str(ip)

def resolve_host(text):
    target=host_or_ip(text)
    try:
        return (ipaddress.ip_address(target),)
    except ValueError:
        pass
    # 独立进程限制 NSS/DNS 等待时间，一轮探测始终使用同一个解析结果。
    query=("import socket,sys\n"
           "for item in socket.getaddrinfo(sys.argv[1],None,0,socket.SOCK_STREAM): print(item[4][0])")
    try:
        answer=cmd(sys.executable,"-I","-c",query,target+".",timeout=10,optional=True)
        ips={ipaddress.ip_address(host_or_ip(row)) for row in answer.splitlines()}
    except (OSError,subprocess.TimeoutExpired,ValueError,RuntimeError):
        ips=set()
    require(ips,f"无法解析 {target}，请核对 DNS 记录。")
    return tuple(sorted(ips,key=lambda ip:(ip.version,int(ip))))

def ask_ping(args):
    if not getattr(args,"ping_target",None):
        args.ping_target=ask(f"Ping 目标 [{PING_TARGET}]  可填 IPv4、IPv6 或域名",PING_TARGET,host_or_ip)
    return args.ping_target


def traffic_batch(port):
    rows = cmd("ss","-HntOi","state","established",f"( sport = :{port} )",timeout=4)
    return dict(tcp_samples(rows,port))

def wait_rtt(args):
    global PHASE
    PHASE="等待业务流量与测量 RTT"
    mode, port, seconds = args.rtt_mode, args.rtt_port, args.wait_traffic
    target=getattr(args,"ping_target",None) or PING_TARGET
    if mode not in (None,"tcp","auto") or not seconds:
        return select_rtt(mode,port,target=target)
    import select
    log(f"\n[等待业务流量 · TCP {port}]")
    if args.node:
        log("请在面板确认节点在线并关联入站，然后让客户端选中此节点，打开网页或下载文件。")
    log("当前仅检查本机活跃的公网对端连接。已有防火墙和商家安全组仍可能影响连接。")
    while True:
        log(f"最长等待 {seconds} 秒，发现流量后立即采样。" +
            ("回车提前选择其他方式。" if args.guided else ""))
        end=time.monotonic()+seconds
        while True:
            try:
                first=traffic_batch(port)
            except (RuntimeError,OSError,subprocess.TimeoutExpired):
                log("读取连接失败，将按原模式重试。")
                return select_rtt(mode,port,target=target)
            if first:
                log(f"✓ 发现 {len(first)} 条有效连接。")
                return select_rtt(mode,port,first,target)
            remaining=end-time.monotonic()
            if remaining<=0:
                break
            if args.guided:
                if select.select([sys.stdin],[],[],min(2,remaining))[0]:
                    require(sys.stdin.readline(),"终端输入中断，已停止。")
                    break
            else:
                time.sleep(min(2,remaining))
        if not args.guided:
            log("等待结束，按指定模式继续采样。")
            return select_rtt(mode,port,target=target)
        choice=ask("未检测到有效流量。1 继续等待  2 Ping  3 手动填写 RTT  4 保留缓冲区上限 [1]",
                   "1",lambda x: x if x in ("1","2","3","4") else invalid_choice())
        if choice=="2":
            return select_rtt("ping",port,target=ask_ping(args))
        if choice=="3":
            value=ask("RTT 毫秒数（1–2000，回车返回等待）",None,manual_ms)
            if value is not None:
                return select_rtt(value,port)
        if choice=="4":
            return None

def invalid_choice():
    raise ValueError("请选择 1 至 4。")

def manual_ms(text):
    value=parse_rtt(text)
    require(isinstance(value,int),"请填写整数毫秒数。")
    return value

def tcp_samples(rows,port=443):
    # -O 保证每个套接字占一行。精确匹配 rtt，避免混入 minrtt、rcv_rtt 和 rttvar。
    for line in rows.splitlines():
        endpoints = re.search(rf"(?:^|\s)(\S+:{port})\s+(\S+):(\d+)(?=\s|$)", line)
        rtt = re.search(r"(?:^|\s)rtt:(\d+(?:\.\d+)?)/\d+(?:\.\d+)?(?=\s|$)", line)
        if not endpoints or not rtt:
            continue
        try:
            peer = ipaddress.ip_address(endpoints[2].strip("[]").split("%")[0])
        except ValueError:
            continue
        if peer.version == 6 and peer.ipv4_mapped:
            peer = peer.ipv4_mapped
        if not peer.is_global or peer.is_multicast:
            continue
        # 排除只有三次握手的连接和长时间无数据收发的空闲套接字。
        if not re.search(r"(?:^|\s)(?:bytes_received|bytes_sent|data_segs_in|data_segs_out):[1-9]\d*\b", line):
            continue
        ages = [int(x) for x in re.findall(r"(?:^|\s)(?:lastsnd|lastrcv):(\d+)\b", line)]
        if ages and min(ages) > RTT_MAX_IDLE_MS:
            continue
        value = float(rtt[1])
        if 0 < value <= 2000:
            yield endpoints.groups(), value

def tcp_rtt(port=443, first=None):
    log(f"正在读取 TCP {port} 活跃连接的往返延迟，共 {RTT_ROUNDS} 轮 …")
    samples = {}
    for i in range(1, RTT_ROUNDS + 1):
        try:
            batch = first if i==1 and first else traffic_batch(port)
        except FileNotFoundError:
            log("注意：找不到 ss，请检查 iproute2。")
            break
        except (RuntimeError, OSError, subprocess.TimeoutExpired):
            log(f"  第 {i}/{RTT_ROUNDS} 轮  读取连接失败，跳过本轮。")
        else:
            for socket, value in batch.items():
                samples.setdefault(socket, []).append(value)
            info = (f"{len(batch)} 条有效连接，中位数 {median(batch.values()):.2f} ms"
                    if batch else "暂无有效连接")
            log(f"  第 {i}/{RTT_ROUNDS} 轮  {info}")
        if i < RTT_ROUNDS:
            time.sleep(1)
    if not samples:
        return None
    # 每条连接先取时间中位数，再取连接间中位数。只在样本足够时剔除明显的极端值。
    values = [median(series) for series in samples.values()]
    accepted = values
    if len(values) >= 3:
        center = median(values)
        mad = median(abs(v - center) for v in values)
        radius = max(20, center * 0.75, 4.5 * mad)
        accepted = [v for v in values if abs(v - center) <= radius]
    middle = median(accepted)
    chosen = max(1, math.ceil(round(middle, 6)))
    log(f"TCP {port} 共 {len(values)} 条不同连接，排除 {len(values)-len(accepted)} 条离群值，"
        f"中位数 {middle:g} ms，采用 RTT {chosen} ms。")
    if len(accepted) < 3:
        log("提示：有效连接少于 3 条，结果仅代表当前少量连接。")
    return chosen

def ping_rtt(*, automatic, target=PING_TARGET):
    ping = shutil.which("ping")
    if not ping:
        log("提示：未安装 ping（iputils-ping），无法进行 ICMP 探测。")
        return None
    try:
        ip=resolve_host(target)[0]
    except RuntimeError as exc:
        log(f"提示：{exc} 本次跳过 Ping。")
        return None
    address=str(ip)
    if address!=target:
        field("Ping 解析结果",f"{target} → {address}")
    log(f"正在从服务器 Ping {address}，共 {RTT_ROUNDS} 次 …")
    pattern = re.compile(r"(?m)^\s*\d+\s+bytes from " + re.escape(address)
                         + r":.*?\btime([=<])\s*(\d+(?:\.\d+)?)\s*ms\b")
    samples = []
    for i in range(1, RTT_ROUNDS+1):
        try:
            result = cmd(ping, f"-{ip.version}", "-n", "-c", "1", "-W", "2", address, timeout=3, optional=True)
        except (OSError, subprocess.TimeoutExpired):
            result = ""
        reply = pattern.search(result)
        if reply and 0 < float(reply[2]) <= 2000:
            samples.append(float(reply[2]))
            status = ("<" if reply[1] == "<" else "") + reply[2] + " ms"
        else:
            status = "超时或无有效回复"
        log(f"  第 {i}/{RTT_ROUNDS} 次  {status}")
        if i < RTT_ROUNDS:
            time.sleep(0.25)
    if not samples:
        log(f"提示：未收到来自 {address} 的有效回复。")
        return None
    middle = median(samples)
    log(f"Ping 有效回复 {len(samples)}/{RTT_ROUNDS}，中位数 {middle:g} ms。")
    if len(samples) < PING_AUTO_MIN_COUNT or middle < PING_AUTO_MIN_MS:
        if len(samples) < PING_AUTO_MIN_COUNT:
            log(f"注意：有效回复不足 {PING_AUTO_MIN_COUNT} 个，样本较少。")
        if middle < PING_AUTO_MIN_MS:
            log(f"注意：延迟低于 {PING_AUTO_MIN_MS} ms，目标可能离服务器很近。")
        if automatic:
            log("自动模式跳过该结果。可用 --rtt 指定实际业务延迟（毫秒）。")
            return None
    chosen = max(1, math.ceil(round(middle, 6)))
    log(f"采用 Ping 估算的 RTT {chosen} ms，仅代表服务器到 {address} 的路径。")
    return chosen

def parse_rtt(value):
    mode = value.lower()
    if mode in ("auto", "tcp", "ping"):
        return mode
    if re.fullmatch(r"[0-9]{1,4}", mode) and 1 <= int(mode) <= 2000:
        return int(mode)
    raise argparse.ArgumentTypeError("请填写 auto、tcp、ping 或 1 至 2000 的整数毫秒数。")

def select_rtt(manual=None, port=443, first=None, target=PING_TARGET):
    # --no-ping 只控制本机的入站 Echo 应答，不参与出站 RTT 探测决策。
    if isinstance(manual, int):
        require(1 <= manual <= 2000, "RTT 需在 1 至 2000 ms 之间。")
        log(f"已指定 RTT {manual} ms，跳过 {port} 采样和 Ping 探测。")
        return manual
    require(manual in (None, "auto", "tcp", "ping"), "不支持的 RTT 模式。")
    automatic = manual in (None, "auto")
    if manual != "ping":
        value = tcp_rtt(port,first)
        if value is not None:
            return value
        if automatic:
            log(f"未取得 TCP {port} 业务 RTT，自动改用 Ping {target}。")
    else:
        log(f"已指定 Ping 探测，跳过 TCP {port} 采样。")
    if manual != "tcp":
        value = ping_rtt(automatic=automatic,target=target)
        if value is not None:
            return value
    log("提示：没有可用 RTT，保留 TCP 缓冲区上限，其他步骤继续。")
    return None

def sshcfg(conn=None):
    args = ["sshd", "-T"]
    if conn:
        addr, _, local, port = conn
        args += ["-C", f"user=root,addr={addr},host={addr},laddr={local},lport={port}"]
    return dict(line.split(" ", 1) for line in cmd(*args).splitlines() if " " in line)

def session_auth(conn):
    # 仅使用本次开机、root 的 OpenSSH 成功认证记录，不读私钥，不输出指纹。
    if not conn:
        return None, "未检测到 SSH_CONNECTION，请用 root 密钥登录"
    addr, port, _, _ = conn
    args = ["journalctl", "-b", "-q", "--no-pager", "-o", "json",
            "--grep=^Accepted .* for root from ", "-n", "500",
            "_UID=0", "_COMM=sshd", "_COMM=sshd-session", "_COMM=sshd-auth"]
    try:
        rows = cmd(*args, timeout=10)
    except (RuntimeError, OSError, subprocess.TimeoutExpired):
        return None, "未核实，读取本次开机的 SSH 认证日志失败，请检查 journalctl"
    latest = None
    for line in rows.splitlines():
        try:
            event = json.loads(line)
            message = event["MESSAGE"]
            if not isinstance(message, str):
                raise ValueError
            match = re.match(r"^Accepted (\S+) for root from (\S+) port (\d+)(?: (.*))?$", message)
            if not match or int(match[3]) != port or ipaddress.ip_address(match[2]) != ipaddress.ip_address(addr):
                continue
            # 不依赖日志输出方向，避免端口被复用时误认旧的公钥记录。
            stamp = int(event.get("__MONOTONIC_TIMESTAMP", event.get("__REALTIME_TIMESTAMP")))
        except (ValueError, KeyError, TypeError):
            return None, "未核实，SSH 认证日志格式异常"
        if latest is None or stamp > latest[0]:
            latest = (stamp, match)
        elif stamp == latest[0] and match[0] != latest[1][0]:
            return None, "未核实，同一时间存在不同的认证记录"
    if latest is None:
        return None, "未核实，日志中未找到匹配当前来源 IP 和端口的 root 登录记录"
    match = latest[1]
    if match[1] == "password":
        return None, "当前使用密码登录，请用 root 密钥重新连接"
    if match[1] != "publickey":
        return None, "未核实，当前认证方式不是公钥，请用 root 密钥重新连接"
    fp = re.search(r"SHA256:[A-Za-z0-9+/=]+", match[4] or "")
    if not fp:
        return None, "未核实，公钥登录记录缺少 SHA256 指纹"
    return fp[0], "已核实公钥登录"

def key_event(conn):
    return session_auth(conn)[0]

def ssh_ok(cfg):
    return (cfg.get("pubkeyauthentication") == "yes"
            and cfg.get("permitrootlogin") in ("without-password", "prohibit-password")
            and cfg.get("authenticationmethods") in ("any", "publickey"))

def preflight(conn):
    require(conn, "请从 root 密钥 SSH 会话执行，未检测到 SSH_CONNECTION。")
    sockets = cmd("ss", "-H", "-ltnp", f"sport = :{conn[3]}")
    require(re.search(r'"(?:sshd|systemd)"', sockets),
            "当前端口没有检测到 SSH 或 systemd 监听。请重新直连并复核端口。")
    require(os.getenv("SUDO_USER", "root") == "root" and
            os.getenv("USER", "root") == "root", "请直接使用 root 密钥登录。")
    require(cmd("systemctl", "is-active", "ssh.service", optional=True) == "active",
            "未检测到运行中的 Debian/Ubuntu ssh.service。")
    cmd("sshd", "-t")
    cfg = sshcfg(conn)
    require(cfg.get("permitrootlogin") in ("yes", "without-password", "prohibit-password")
            and cfg.get("pubkeyauthentication") == "yes"
            and cfg.get("authenticationmethods") in ("any", "publickey"),
            "检测到 root 已禁用、自定义认证或多因素认证，保留原策略并停止。")
    key, reason = session_auth(conn)
    require(key, f"{reason}。为避免失联，未修改 SSH 或防火墙。")
    return key

def source(value):
    try:
        net = ipaddress.ip_network(value, strict=True)
    except ValueError:
        raise ValueError("限制来源请填写 IP 或 CIDR 网段，不支持域名。") from None
    require(net.prefixlen > 0 and not net.is_multicast and not net.is_unspecified,
            "请指定有效的 IP 或网段。公网端口用 --tcp 或 --udp 设置。")
    return str(net.network_address) if net.num_addresses == 1 else str(net)

class PortRule(NamedTuple):
    proto: str
    first: int
    last: int
    origin: str = "any"

    def span(self, sep="-"):
        return str(self.first) if self.first == self.last else f"{self.first}{sep}{self.last}"

    def target(self):
        return f"{self.span(':')}/{self.proto}"

    def label(self):
        return f"{self.span()}/{self.proto.upper()}"

    def overlaps(self, other):
        return self.proto == other.proto and self.first <= other.last and other.first <= self.last

    def allow(self):
        if self.origin == "any":
            return ["allow", self.target()]
        return ["allow","proto",self.proto,"from",self.origin,"to","any","port",self.span(":")]

def parse_ports(value):
    value = value.strip().lower().replace("，", ",")
    if value == "none":
        return ()
    spans = []
    for item in value.split(","):
        m = re.fullmatch(r"([0-9]{1,5})(?:\s*-\s*([0-9]{1,5}))?", item.strip())
        if not m:
            raise argparse.ArgumentTypeError("填写端口、逗号列表或范围，如 443,8000-8010。none 只能单独输入。")
        lo, hi = int(m[1]), int(m[2] or m[1])
        if not 1 <= lo <= hi <= 65535:
            raise argparse.ArgumentTypeError("端口须在 1–65535 之间，范围从小到大填写。")
        spans.append((lo, hi))
    merged = []
    for lo, hi in sorted(spans):
        if merged and lo <= merged[-1][1]:
            merged[-1] = (merged[-1][0],max(hi, merged[-1][1]))
        else:
            merged.append((lo,hi))
    return tuple(merged)

def parse_restricted(value):
    m = re.fullmatch(r"([0-9]+(?:-[0-9]+)?)/(tcp|udp)=(.+)", value.strip(), re.I)
    if not m or m[3].lower() == "any" or "%" in m[3]:
        raise argparse.ArgumentTypeError("格式如 8443/tcp=203.0.113.5 或 5000-5010/udp=2001:db8::/64。")
    lo, hi = parse_ports(m[1])[0]
    try:
        addr = source(m[3])
    except (ValueError, RuntimeError) as e:
        raise argparse.ArgumentTypeError(str(e)) from None
    return PortRule(m[2].lower(),lo,hi,addr)

def default_tcp(args):
    if getattr(args, "role", None) == "manager":
        return ((80,80), (443,443))
    ports=[(443,443)]
    if getattr(args,"node_default",False) and not any(
            r.proto=="tcp" and r.first<=NODE_PORT<=r.last for r in args.allow_from):
        ports.append((NODE_PORT,NODE_PORT))
    return tuple(ports)

def port_plan(args, ssh=None):
    rules = []
    for proto, spans in (("tcp", args.tcp if args.tcp is not None else default_tcp(args)),
                         ("udp", args.udp or ())):
        for lo, hi in spans:
            if proto == "tcp" and ssh and lo <= ssh <= hi:
                log(f"提示：{ssh}/TCP 由 SSH 策略单独管理，已从公网端口中排除。")
                if lo < ssh:
                    rules.append(PortRule(proto,lo,ssh-1))
                if ssh < hi:
                    rules.append(PortRule(proto,ssh+1,hi))
            else:
                rules.append(PortRule(proto,lo,hi))
    for rule in dict.fromkeys(args.allow_from):
        require(not (rule.proto == "tcp" and ssh and rule.first <= ssh <= rule.last),
                "来源规则不能覆盖当前 SSH 端口。")
        for item in rules:
            if item.overlaps(rule):
                require(item.origin != "any", f"{rule.label()} 同时指定了公网和限制来源，请从 --{rule.proto} 移除该端口，无其他端口时填 none。")
                require(item[:3] == rule[:3], "来源限制的端口范围部分重叠，请拆分后再试。")
        rules.append(rule)
    return tuple(rules)

def print_ports(rules):
    for proto in ("tcp","udp"):
        spans = [r.span() for r in rules if r.proto==proto and r.origin=="any"]
        field(proto.upper()+" 公网放行", ", ".join(spans) if spans else "本次不新增")
    for r in rules:
        if r.origin != "any":
            field(r.label(), "仅允许 " + r.origin)
    field("已有规则","保留其他规则，none 不会关闭已开放的端口")

def ask(prompt, default, parse=str):
    while True:
        try:
            value = input("  " + prompt + "\n  › ").strip()
        except EOFError:
            raise RuntimeError("输入中断，取消初始化。") from None
        if not value:
            return default
        try:
            return parse(value)
        except (argparse.ArgumentTypeError, ValueError, RuntimeError) as exc:
            log("请重新输入，" + str(exc))

def yes_no(value):
    if value.lower() in ("y","yes","是"):
        return True
    if value.lower() in ("n","no","否"):
        return False
    raise ValueError("输入 y 或 n。")

def bandwidth(value):
    if not re.fullmatch(r"[0-9]{1,6}", value) or not 1 <= int(value) <= 100000:
        raise argparse.ArgumentTypeError("带宽须为 1–100000 之间的整数，单位 Mbps。")
    return int(value)

ROLES = {"general": "普通服务器", "node": "Remnawave 节点机", "manager": "管理服务器"}

def parse_role(value):
    names = {"1": "general", "2": "node", "3": "manager"}
    if value not in names:
        raise ValueError("请选择 1、2 或 3。")
    return names[value]

def configure_role(args, parser):
    # 保留带旧版 Docker / Node 开关的引导，以及无角色的非交互命令。
    if args.guided and args.role is None and args.node is None and args.docker is None:
        require(sys.stdin.isatty() and connection(), "请通过交互式 SSH 终端用 root 密钥登录，再运行 setup。")
        log("[选择服务器用途]")
        log("  1. 普通服务器         Docker 可选，默认 TCP 443")
        log("  2. Remnawave 节点机   Docker + Node，默认 TCP 443、2222")
        log("  3. 管理服务器         Docker + Compose，默认 TCP 80、443，跳过 RTT 探测")
        args.role = ask("服务器用途 [1]", "general", parse_role)
    if args.role is None:
        return
    if args.role == "node":
        if args.node is False:
            parser.error("节点机需要 Node，不能与 --no-node 同用。")
        args.node = True
        return
    if args.node:
        parser.error("部署 Node 请使用 --role node，或省略 --role。")
    args.node = False
    if args.role == "manager":
        if args.docker is False:
            parser.error("管理服务器需要 Docker，不能与 --no-docker 同用。")
        if args.fix_buffers or any(v is not None for v in (
                args.mbps, args.rtt, args.ping_target, args.rtt_port, args.wait_traffic)):
            parser.error("管理服务器跳过带宽和延迟调优，请移除 --mbps、--rtt、--ping-target、--rtt-port、--wait-traffic 或 --fix-buffers。")
        args.docker = True

def setup_questions(args, conn):
    require(sys.stdin.isatty(), "setup 需要交互终端。自动执行请使用 apply 和命令行参数。")
    require(conn, "请用 root 密钥直接 SSH 登录服务器再运行 setup。")
    log("[服务器初始化 1.8.3 · 回车采用方括号内的默认值]")
    field("当前主机名", os.uname().nodename)
    if not args.hostname:
        args.hostname = ask("主机名 [保持不变]", None, hostname_arg)
    if args.role == "manager":
        log("管理服务器将准备 Docker 与 Compose，跳过 Node 部署和 RTT 测量。")
    elif args.mbps is None:
        args.mbps = ask("套餐带宽 Mbps [500]", 500, bandwidth)
    if args.role != "manager" and args.rtt is None:
        args.rtt = ask("RTT [自动检测]  可填整数毫秒数、tcp 或 ping（下一步可填 IP 或域名）", "auto", parse_rtt)
    if args.rtt=="ping" and not args.ping_target:
        ask_ping(args)
    if args.docker is None:
        default = args.role != "general"
        hint = "Y/n" if default else "y/N"
        args.docker = ask(f"准备 Docker 和 Compose？[{hint}]  已安装则复用", default, yes_no)
    if args.docker and args.node is None:
        args.node = ask("部署或复用 Remnawave Node？[Y/n]  管理端口 2222/TCP",True,yes_no)
    args.node_default = args.node or (args.node is None and args.detected_node)
    log("\n[防火墙 · 公网端口，保留已有放行规则]")
    field("SSH 端口", f"{conn[3]}/TCP（自动识别，单独管理）")
    if args.tcp is None:
        ports = ",".join(str(lo) for lo,_ in default_tcp(args) if lo!=conn[3])
        hint = "回车采用默认值，none 不新增" if ports else "回车或 none 不新增"
        example = "例 443,2222,8000-8010"
        if args.role == "manager":
            example = "\n  仅 HTTPS 可填 443。需要 HTTP 跳转或 HTTP-01 验证时保留 80"
        args.tcp = ask(f"放行 TCP 端口 [{ports or '无'}]  {hint}。{example}", None, parse_ports)
    if args.udp is None:
        args.udp = ask("放行 UDP 端口 [无]  回车或 none 不新增。例 443,5000-5010", (), parse_ports)
    if args.komari is None:
        log("\n[可选监控]")
        agent_default = args.role != "manager"
        hint = "Y/n" if agent_default else "y/N"
        prompt = (f"安装 Komari Agent（采集端）？[{hint}]\n"
                  "  需要已有可用的 Komari 面板。可先跳过，等面板部署好后再单独安装。")
        if ask(prompt, agent_default, yes_no):
            args.komari = ask("Komari 面板 HTTPS 地址 [回车跳过]", None, komari_url)
    if args.komari and args.komari_token_file is None and args.komari_ad_key_file is None:
        args.komari_auto = True


def field(label, value):
    width = sum(2 if unicodedata.east_asian_width(c) in ("W", "F") else 1 for c in label)
    log("  " + label + " " * max(2, 18-width) + str(value))

def change(old, new):
    return f"{old}（保持）" if old == new else f"{old} → {new}"

def parse_tree(text):
    slots = {}
    for line in text.splitlines():
        m = re.match(r"^qdisc\s+(\S+)\s+(\S+)\s+(root\b|parent\s+(\S+))",line)
        if m and m[1] not in ("ingress","clsact"):
            slot = m[4] or "root"
            require(slot not in slots, "网卡队列层级不明确。")
            slots[slot] = [m[1],m[2]]
    require("root" in slots, "没有可识别的网卡根队列。")
    return slots

def read_tree(dev):
    return parse_tree(cmd("tc","qdisc","show","dev",dev,timeout=5))

def queue_signature(dev, expected):
    # 只保存摘要。核对完整参数，避免同一编号下的自定义配置被当作回滚结果。
    boot = read(BOOT_ID)
    index = read(NET_CLASS/dev/"ifindex")
    require(boot and index.isdecimal(), "无法确认本次启动或网卡编号。")
    raw = cmd("tc","qdisc","show","dev",dev,timeout=5)
    require(parse_tree(raw) == expected, "网卡队列在核对期间发生了变化。")
    rows = sorted(normalize(line) for line in raw.splitlines() if line.strip())
    data = json.dumps([boot,dev,index,rows],ensure_ascii=True).encode()
    return hashlib.sha256(data).hexdigest()

def matches_rollback(dev, tree):
    try:
        marker = FQ_RETRY
        if marker.is_symlink() or not marker.is_file():
            return False
        st = marker.stat()
        if st.st_uid != 0 or st.st_mode & 0o022 or st.st_size != 64:
            return False
        return read(marker) == queue_signature(dev,tree)
    except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired):
        return False

def remember_rollback(dev, expected):
    # 写入失败不影响已完成的网络恢复。缺少标记时保留非零句柄。
    try:
        atomic(FQ_RETRY, queue_signature(dev, expected))
        log("✓ 已记录本次恢复的队列特征，可直接重试，无需重启。")
    except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as e:
        log("提示：无法记录队列特征，下次将保留未识别的队列。", e)

def clear_queue_marker():
    try:
        FQ_RETRY.unlink(missing_ok=True)
    except OSError as e:
        log("提示：队列临时标记未清除，重启后失效。", e)

def outlet():
    try:
        if not shutil.which("ip") or not shutil.which("tc"):
            return None, {}
        route = cmd("ip", "-o", "-4", "route", "get", ROUTE_TARGET, optional=True, timeout=3)
        m = re.search(r"(?:^|\s)dev\s+([a-zA-Z0-9_.:-]+)(?:\s|$)", route)
        if m and m[1] != "lo":
            return m[1], read_tree(m[1])
    except (OSError, RuntimeError, subprocess.TimeoutExpired):
        pass
    return None, {}

def tree_label(dev, tree):
    if not dev:
        return "未获取（可用 tc qdisc show 查看）"
    kind = tree["root"][0]
    if kind == "mq":
        leaves = sorted({v[0] for k,v in tree.items() if k!="root"})
        if leaves:
            kind += "（子队列 " + " / ".join(leaves) + "）"
    return f"{dev}  {kind}"

def pending_mq(tree):
    if tree.get("root") != ["mq", "0:"]:
        return False
    leaves = [(slot, kind, handle) for slot, (kind, handle) in tree.items() if slot != "root"]
    return (all(re.fullmatch(r"(?:0)?:[0-9A-Fa-f]+", slot) and handle == "0:"
                and kind in ("fq", "fq_codel", "pfifo_fast") for slot, kind, handle in leaves)
            and any(kind != "fq" for _, kind, _ in leaves))

def queue_note(dev, tree, default):
    if default == "fq" and pending_mq(tree):
        log(f"提示：系统默认已是 fq，{dev} 仍有其他子队列。重启后用 tc qdisc show dev {dev} 复核。")

def fq_plan():
    default = netval(QD)
    dev, tree = outlet()
    # 非零句柄仅在与本次启动中由脚本恢复的完整队列一致时允许重试。
    policy = dict(default=default, dev=dev, tree=tree, changes={}, manage=False, reason="")
    if default not in ("fq_codel","pfifo_fast","fq"):
        policy["reason"] = "系统使用其他默认队列，保留原配置"
        return policy
    if not dev:
        policy["reason"] = "未识别出口网卡，仅设置系统默认值，无法确认网卡切换"
        policy["manage"] = True
        return policy
    root, handle = tree["root"]
    if root == "mq":
        slots = [k for k in tree if k!="root"]
        if handle!="0:" or not slots or not all(re.fullmatch(r"(?:0)?:[0-9A-Fa-f]+",k) for k in slots):
            policy["reason"] = "保留自定义或未识别的多队列结构"
            return policy
    elif len(tree)==1:
        slots = ["root"]
    else:
        policy["reason"] = "保留已有分层调度策略"
        return policy
    for slot in slots:
        kind, ident = tree[slot]
        if kind=="fq":
            continue
        if kind not in ("fq_codel","pfifo_fast"):
            policy["reason"] = f"保留 {dev} 上的 {kind} 队列"
            return policy
        if ident != "0:" and not policy.get("retry"):
            if not matches_rollback(dev, tree):
                policy["reason"] = f"{dev} 的 {kind} {ident} 无法确认为本脚本恢复的队列，保留原配置"
                return policy
            policy["retry"] = True
            policy["reason"] = f"已核实 {dev} 队列由上次回滚恢复，将重试切换到 fq"
    policy["manage"]=True
    if root == "mq":
        # mq 0: 的 :N 没有可供内核查找的非零父句柄。不能按 parent :N
        # 替换，也不重建正在承载 SSH 的根队列。只为新建的子队列设置默认值。
        if any(tree[key][0] != "fq" for key in slots):
            policy["reason"] = (f"保留 {dev} 的 mq 根队列和当前子队列，仅设置系统默认 fq。"
                                "新建子队列时使用默认值，重启后请复核。")
    elif root != "fq":
        policy["changes"] = {"root": tree["root"]}
    return policy

def queues(preview=False):
    if not preview:
        default = netval(QD)
        dev, tree = outlet()
        field("系统默认队列",default)
        field("出口网卡队列",tree_label(dev,tree))
        queue_note(dev, tree, default)
        return
    q=fq_plan()
    target="fq" if q["manage"] else q["default"]
    field("系统默认队列",change(q["default"],target))
    current=tree_label(q["dev"],q["tree"])
    if q["changes"]:
        current += " → fq"
    field("出口网卡队列",current)
    if q["reason"]:
        field("队列提示",q["reason"])

def replace_slot(dev, slot, kind):
    where = ["root"] if slot == "root" else ["parent",slot]
    try:
        cmd("tc","qdisc","replace","dev",dev,*where,kind,timeout=10)
    except RuntimeError as error:
        raise RuntimeError(f"切换 {dev} 的 {slot} 队列到 {kind} 失败。{error}") from error

def install_fq(q, d):
    if not q["changes"]:
        return
    dev = q["dev"]
    require(read_tree(dev)==q["tree"],"出口队列已发生变化，停止覆盖。")
    if q.get("retry"):
        require(matches_rollback(dev, q["tree"]), "回滚标记或队列参数已变更，停止覆盖。")
    installed = {}
    for slot in q["changes"]:
        installed[slot] = None
        atomic(d/"fq-installed.json", json.dumps(installed))
        replace_slot(dev,slot,"fq")
        current = read_tree(dev).get(slot)
        require(current and current[0]=="fq",f"{dev} {slot} 未切换到 fq。")
        installed[slot] = current
        atomic(d/"fq-installed.json", json.dumps(installed))
    after = read_tree(dev)
    require(all(after.get(k)==installed.get(k,v) for k,v in q["tree"].items()),
            f"{dev} 队列验证失败。")
    field("出口网卡队列",tree_label(dev,q["tree"])+" → "+tree_label(dev,after))
    log("✓ 已核对网卡实际队列。")

def undo_fq(q, d):
    if not q or not q.get("changes"):
        return
    dev=q["dev"]
    installed=json.loads(read(d/"fq-installed.json") or "{}")
    errors=[]
    # 只承认脚本实际替换并读回的句柄，不给其他同类型队列补发标记。
    expected = q["tree"].copy()
    restored_any = False
    for slot, previous in reversed(list(q["changes"].items())):
        if slot not in installed:
            continue
        try:
            current=read_tree(dev).get(slot)
            if current and current[0]==previous[0]:
                continue
            # 如果用户事后配置了其他队列，不覆盖它。
            require(current and current[0]=="fq" and
                    (current==installed.get(slot) or
                     (installed[slot] is None and read(PENDING)==d.name) or current[1]=="0:"),
                    f"{dev} {slot} 已被其他配置改变，请人工核对。")
            replace_slot(dev,slot,previous[0])
            restored=read_tree(dev).get(slot)
            require(restored and restored[0]==previous[0], f"{dev} {slot} 恢复失败。")
            expected[slot] = restored
            restored_any = True
        except Exception as error:
            errors.append(str(error))
    require(not errors," | ".join(errors))
    if restored_any and any(expected[k][1] != "0:" for k in q["changes"]):
        remember_rollback(dev, expected)

def root_policy(cfg):
    permit = cfg.get("permitrootlogin", "?")
    if permit in ("prohibit-password", "without-password", "forced-commands-only", "no"):
        return "已禁止"
    if permit == "yes" and cfg.get("passwordauthentication") == "yes" and cfg.get("authenticationmethods") == "any":
        return "配置允许"
    if cfg.get("passwordauthentication") == cfg.get("kbdinteractiveauthentication") == "no":
        return "已禁止"
    return "需核对 SSH 认证策略"

def fmt_limit(value):
    return f"{int(value.split()[2])/MIB:g} MiB"

PING4 = "net.ipv4.icmp_echo_ignore_all"
PING6 = "net.ipv6.icmp.echo_ignore_all"
LABELS = {QD:"系统默认队列",CC:"默认拥塞算法", RX:"TCP 接收上限", TX:"TCP 发送上限",
          AUTO:"接收自动调节", PING4:"IPv4 Ping 应答", PING6:"IPv6 Ping 应答",
          "vm.swappiness":"Swappiness"}

def fmt_value(key, value):
    if key in (RX,TX):
        return fmt_limit(value)
    if key in (PING4,PING6):
        return {"1":"关闭", "0":"开启"}.get(value, value)
    if key == AUTO:
        return {"1":"开启", "0":"关闭"}.get(value, value)
    return value

def print_change(k, old, new):
    field(LABELS.get(k,k), change(fmt_value(k,old), fmt_value(k,new)))
    if k in (RX,TX) and old.split()[:2] != new.split()[:2]:
        field("最小值 / 初始值", change(" / ".join(old.split()[:2])," / ".join(new.split()[:2]))+" 字节")

def show_rules(status):
    # 仅翻译能无歧义识别的规则，保留顺序和未识别的自定义规则。
    lines = status.splitlines()
    header = next((i for i,line in enumerate(lines) if re.match(r"^To\s+Action\s+From\s*$",line)),None)
    if header is None or not status.startswith("Status: active"):
        log(status)
        return
    policies = {"deny":"拒绝","reject":"拒绝并回应","allow":"允许","disabled":"关闭"}
    defaults = re.findall(r"(\w+) \((incoming|outgoing|routed)\)",status.split("\nTo",1)[0])
    names = {"incoming":"入站","outgoing":"出站","routed":"转发"}
    field("防火墙","已启用")
    if defaults:
        field("默认策略"," / ".join(names[key]+policies.get(val,val) for val,key in defaults))
    actions = {"LIMIT":"限频","ALLOW":"允许","DENY":"拒绝","REJECT":"拒绝并回应"}
    count=0
    for line in lines[header+1:]:
        if not line.strip() or re.fullmatch(r"[-\s]+",line):
            continue
        count+=1
        match=re.fullmatch(r"(\d+(?::\d+)?/(?:tcp|udp))( \(v6\))?\s+(ALLOW|DENY|LIMIT|REJECT) IN\s+(.+)",line)
        if not match:
            log("  "+line)
            continue
        origin=match[4].strip()
        if origin in ("Anywhere","Anywhere (v6)"):
            origin="所有来源"
        field(("IPv6 " if match[2] else "IPv4 ")+match[1],f"入站{actions[match[3]]}  {origin}")
    if not count:
        log("  未列出自定义规则。")

HOST_FILE = Path("/etc/hostname")
HOSTS = Path("/etc/hosts")
HOST_TAG = "# local hostname (managed)"
JOURNAL = Path("/etc/systemd/journald.conf.d/90-log-limits.conf")
JOURNAL_BODY = MARK + """[Journal]
SystemMaxUse=100M
RuntimeMaxUse=30M
MaxRetentionSec=7day
Compress=yes
"""

def hostname_arg(name):
    if (not re.fullmatch(r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,46}[a-zA-Z0-9])?", name)
            or name.isdigit() or name.lower() in {"localhost", "localhost4", "localhost6", "ip6-localhost"}):
        raise argparse.ArgumentTypeError("请用 1–48 位字母、数字或中划线，首尾不能是中划线，不能用纯数字或 localhost。")
    return name

def registration_name(args):
    return getattr(args, "hostname", None) or re.sub(r"[^A-Za-z0-9._-]", "-", os.uname().nodename)[:48] or "server"

def host_aliases(text, name):
    # 只更新自己写入的一行。保留原主机名、云厂商别名及其他地址。
    kept, mapped = [], False
    for line in text.splitlines(keepends=True):
        content, sep, comment = line.partition("#")
        row = content.lower().split()
        if len(row) == 2 and row[0] == "127.0.1.1" and sep + comment.rstrip() == HOST_TAG:
            continue
        kept.append(line)
        if name in row[1:]:
            mapped = True
    body = "".join(kept)
    if not mapped:
        if body and not body.endswith("\n"):
            body += "\n"
        body += f"127.0.1.1\t{name}\t{HOST_TAG}\n"
    return body

def timezone_arg(value):
    # 只接受单个 IANA 名称，避免路径穿越或向 timedatectl 传入选项。
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_+-]*(?:/[A-Za-z0-9_+-]+)*", value) \
            or value in ("localtime", "posixrules") or value.startswith(("right/", "posix/")):
        raise argparse.ArgumentTypeError("请填写 IANA 时区名，例如 UTC 或 Asia/Shanghai。")
    try:
        ZoneInfo(value)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        raise argparse.ArgumentTypeError("未知时区，请用 timedatectl list-timezones 核对，或检查 tzdata。") from None
    return value

def current_zone():
    try:
        return cmd("timedatectl", "show", "-p", "Timezone", "--value", timeout=5, optional=True)
    except (OSError, subprocess.TimeoutExpired):
        return ""

def same_zone(current, target):
    return current == target or {current, target} == {"Etc/UTC", "UTC"}

def set_host_zone(target):
    before = current_zone()
    require(before, "无法读取当前时区，请检查 timedatectl 和 systemd-timedated。")
    if same_zone(before, target):
        return before
    try:
        cmd("timedatectl", "set-timezone", target)
        actual = current_zone()
        require(same_zone(actual, target), f"时区复核失败，目标 {target}，实际 {actual or '未知'}。")
        return actual
    except BaseException:
        try:
            if current_zone() != before:
                cmd("timedatectl", "set-timezone", before)
                require(current_zone() == before, "恢复时区后复核失败。")
        except (RuntimeError, OSError, subprocess.TimeoutExpired):
            log(f"注意：未能确认时区已恢复，请核对 timedatectl，原时区为 {before}。")
        raise

def show_time(zone, target=None, report=None):
    log("\n[系统时间]")
    label = zone or "无法确认"
    if target:
        label = f"{zone}（保持）" if same_zone(zone, target) else change(label, target)
    sync = clock_status()
    if report:
        report("系统时区", label, "ok" if zone else "warn")
        report("时钟同步", sync, "ok" if sync == "已同步" else "warn")
    else:
        field("系统时区", label)
        field("时钟同步", sync + "（仅检查）")
    now = datetime.now(timezone.utc)
    field("UTC 时间", now.strftime("%Y-%m-%d %H:%M:%S"))
    field("北京时间", now.astimezone(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S"))


def host_plan(args):
    owned(JOURNAL)
    if args.hostname:
        for path in (HOST_FILE, HOSTS):
            require(not path.is_symlink() and (not path.exists() or path.is_file()),
                    f"{path} 不是普通文件，无法安全设置主机名。")
        require(shutil.which("hostnamectl"), "设置主机名需要 hostnamectl。")

def host_settings(args):
    global PHASE
    PHASE = "设置主机名、系统日志与时区"
    host_plan(args)
    log("\n[主机名与系统日志]")
    name = args.hostname.lower() if args.hostname else None
    before = os.uname().nodename
    changed = {}
    def remember(path):
        changed[path] = (path.read_text(), path.stat().st_mode & 0o777) if path.exists() else (None, 0o644)
    def write(path, data):
        if not path.exists() or path.read_text() != data:
            remember(path)
            atomic(path, data, changed[path][1])
    try:
        if name:
            write(HOSTS, host_aliases(HOSTS.read_text() if HOSTS.exists() else "", name))
            if read(HOST_FILE) != name or before != name:
                remember(HOST_FILE)
                cmd("hostnamectl", "--static", "--transient", "set-hostname", name)
            require(os.uname().nodename == name and read(HOST_FILE) == name, "运行中或持久化主机名不符合预期。")
        field("主机名", os.uname().nodename)
        write(JOURNAL, JOURNAL_BODY)
        if JOURNAL in changed:
            cmd("systemctl", "restart", "systemd-journald.service")
        require(cmd("systemctl","is-active","systemd-journald.service") == "active", "journald 未运行。")
        field("journald 配置", "磁盘 100 MiB，内存 30 MiB，保留 7 天，开启压缩")
        zone = set_host_zone(args.timezone or "UTC")
    except BaseException:
        for path, (data, mode) in reversed(changed.items()):
            try:
                if data is None:
                    path.unlink(missing_ok=True)
                else:
                    atomic(path, data, mode)
            except OSError:
                log(f"注意：无法自动恢复 {path}，请手动检查。")
        for path, command in [(HOST_FILE, ("hostnamectl","--transient","set-hostname",before)),
                              (JOURNAL, ("systemctl","restart","systemd-journald.service"))]:
            if path in changed:
                try:
                    cmd(*command)
                except (OSError, RuntimeError, subprocess.TimeoutExpired):
                    log(f"注意：请核实 {path} 的运行状态。")
        raise
    show_time(zone)

def clock_status():
    try:
        state = cmd("timedatectl", "show", "-p", "NTPSynchronized", "--value", timeout=4, optional=True)
    except (OSError, subprocess.TimeoutExpired):
        state = ""
    return {"yes":"已同步", "no":"尚未同步"}.get(state, "无法确认")

def filesystems():
    seen = set()
    for path, minimum in [("/",1024), ("/var",1024), ("/boot",150)]:
        if not Path(path).is_dir():
            continue
        device = os.stat(path).st_dev
        if device in seen:
            continue
        seen.add(device)
        fs = os.statvfs(path)
        free = fs.f_bavail * fs.f_frsize // MIB
        inode = fs.f_favail * 100 / fs.f_files if fs.f_files else None
        label = f"可用 {free:,} MiB"
        issues = []
        if free < minimum:
            issues.append(f"可用空间低于 {minimum} MiB")
        if inode is not None:
            label += f"，inode 剩余 {inode:.1f}%"
            if inode < 1:
                issues.append("可用 inode 低于 1%")
        yield path, label, "，".join(issues)

def apt_preflight(args):
    global PHASE
    PHASE = "检查软件包与磁盘空间"
    host_plan(args)
    if not (args.upgrade or args.cleanup or args.security_updates or getattr(args,"docker",False) or not shutil.which("ufw")):
        return
    issues = [f"{path} {problem}" for path, _, problem in filesystems() if problem]
    require(not issues, "为避免软件包安装中断，已停止。" + "，".join(issues))
    audit = cmd("dpkg","--audit", timeout=60)
    require(not audit, "发现未完成的软件包操作，请先检查 dpkg --audit。\n" + audit[:400])

NODE_DIR = Path("/opt/remnanode")
NODE_PORT = 2222
NODE_COMPOSE = """services:
  remnanode:
    container_name: remnanode
    hostname: remnanode
    image: remnawave/node:latest
    network_mode: host
    restart: always
    cap_add:
      - NET_ADMIN
    ulimits:
      nofile:
        soft: 1048576
        hard: 1048576
    environment:
      - NODE_PORT=2222
      - SECRET_KEY=${SECRET_KEY:?SECRET_KEY required}
    logging:
      driver: "json-file"
      options:
        max-size: "10m"
        max-file: "3"
"""

def local_docker(*args, timeout=15, optional=False):
    # 只操作本机。宿主机的同名变量不能覆盖 .env，Docker 错误也不能回显密钥。
    command = ["docker","--host","unix:///var/run/docker.sock",*map(str,args)]
    env = {k:v for k,v in os.environ.items() if k!="SECRET_KEY" and not k.startswith(("COMPOSE_","DOCKER_"))}
    try:
        p = subprocess.run(command,env=env,stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,
                           stderr=subprocess.DEVNULL,text=True,errors="replace",timeout=timeout)
    except (OSError,subprocess.TimeoutExpired):
        if optional:
            return None
        raise RuntimeError("本机 Docker 命令无法运行或超时，请检查服务和网络。") from None
    if p.returncode:
        if optional:
            return None
        raise RuntimeError(f"Docker {args[0]} 失败（退出码 {p.returncode}）。请核对本机服务、配置及镜像下载。")
    return p.stdout.strip()

def docker_active():
    return bool(shutil.which("docker") and
                cmd("systemctl","is-active","docker.service",optional=True)=="active")

def node_state():
    # 只取容器状态、镜像、网络类型、管理端口，不输出其余环境。
    names = local_docker("container","ls","-a","--filter","name=^/remnanode$","--format","{{.Names}}")
    if "remnanode" not in names.splitlines():
        return None
    info = local_docker("container","inspect","--format",
          '{{.State.Status}} {{.Config.Image}} {{.HostConfig.NetworkMode}} '
          '{{range .Config.Env}}{{if eq (index (split . "=") 0) "NODE_PORT"}}{{.}}{{end}}{{end}}',
          "remnanode").split()
    if (len(info)!=4 or not re.fullmatch(r"(?:(?:docker\.io|index\.docker\.io)/)?remnawave/node(?::[^ ]+|@[^ ]+)?",info[1])
            or info[2]!="host" or info[3]!=f"NODE_PORT={NODE_PORT}"):
        return "external"
    return info[0]

def node_files():
    # 未托管的项目只能复用正在运行的容器，不自动执行用户自定义的 Compose。
    if not os.path.lexists(NODE_DIR):
        return "new"
    require(NODE_DIR.is_dir() and not NODE_DIR.is_symlink() and NODE_DIR.stat().st_uid == 0
            and not NODE_DIR.stat().st_mode & 0o022, "Node 目录权限或类型异常，未修改。")
    if not any(NODE_DIR.iterdir()):
        return "new"
    compose, env = NODE_DIR/"docker-compose.yml", NODE_DIR/".env"
    for path in (compose,env):
        if path.is_symlink() or not path.is_file() or path.stat().st_uid != os.geteuid() or path.stat().st_mode & 0o022:
            return "external"
    if compose.read_bytes()!=NODE_COMPOSE.encode():
        return "external"
    require(not env.stat().st_mode & 0o077 and env.stat().st_size <= 65536
            and re.fullmatch(rb"SECRET_KEY='[A-Za-z0-9._~+/=-]+'\n?",env.read_bytes()),
            "已有 .env 内容或权限异常，请在本机核对并设置为 600，未覆盖。")
    return "saved"

def node_key(src):
    import stat
    if src and src!="-":
        with os.fdopen(os.open(src,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK),"rb") as f:
            st=os.fstat(f.fileno())
            require(stat.S_ISREG(st.st_mode) and st.st_uid == 0 and not st.st_mode & 0o077
                    and st.st_size<=65536,"Node 密钥文件须为 root 私有普通文件，建议权限 600。")
            raw=f.read(65537)
            require(raw.isascii(),"密钥应是单行 ASCII 文本。")
            value=raw.decode()
    elif src=="-" and not sys.stdin.isatty():
        value=sys.stdin.readline(65537)
    else:
        import getpass
        import warnings
        require(sys.stdin.isatty(),"首次部署需要终端隐藏输入 SECRET_KEY，或使用 --node-key-file - 从标准输入读取。")
        with warnings.catch_warnings():
            warnings.simplefilter("error",getpass.GetPassWarning)
            value=getpass.getpass("  粘贴 Node SECRET_KEY（不回显）  ")
    value=value.strip()
    if value.startswith("SECRET_KEY="):
        value=value[len("SECRET_KEY="):].strip()
    if len(value)>=2 and value[0]==value[-1] and value[0] in ("'",'"'):
        value=value[1:-1]
    require(re.fullmatch(r"[A-Za-z0-9._~+/=-]{1,65500}",value),
            "SECRET_KEY 为空或格式不正确，请只粘贴面板提供的单行密钥。")
    return value

def prepare_node(args):
    # 在锁内、确认前收集密钥。已存在的同名容器不因重跑而被重建。
    state = node_state() if docker_active() else None
    require(state!="external","同名容器的镜像、网络类型或管理端口与模板不一致，已保留。可用 --no-node 跳过。")
    if state=="running":
        log("✓ 本机 remnanode 正在运行，保留原配置和镜像。")
        return None
    files = node_files()
    require(files!="external","已有自定义 Node 配置，未覆盖。请先自行启动原容器或用 --no-node 跳过。")
    if state:
        require(files=="saved" and state in ("exited","created"),"已有容器状态异常或非本脚本管理，未自动重启。")
    if files=="saved":
        log("✓ 复用已有 Node 配置和 .env，不重新输入密钥。")
        return None
    return node_key(args.node_key_file)

APT_DIR = Path("/etc/apt")
DOCKER_CONFIG = Path("/etc/docker/daemon.json")

def manager_docker_source():
    info = platform.freedesktop_os_release()
    distro = info.get("ID")
    suite = info.get("UBUNTU_CODENAME") or info.get("VERSION_CODENAME")
    require(suite and suite in {"debian": ("bookworm", "trixie"),
                                "ubuntu": ("jammy", "noble")}.get(distro, ()),
            "无法确认 Docker 官方源对应的系统版本，请先手动安装 Docker。")
    repo = f"https://download.docker.com/linux/{distro}"
    folder = APT_DIR/"sources.list.d"
    sources = [APT_DIR/"sources.list", *folder.glob("*.list"), *folder.glob("*.sources")]
    if any(repo in line for path in sources for line in read(path).splitlines()
           if not line.lstrip().startswith("#")):
        log("✓ 检测到 Docker 软件源，保留已有配置。")
        return
    source_file = folder/"docker.sources"
    key = APT_DIR/"keyrings/docker.asc"
    require(not source_file.exists() and not source_file.is_symlink() and not key.is_symlink(),
            "已有其他 Docker 软件源配置或符号链接，请先检查。")
    arch = cmd("dpkg", "--print-architecture")
    require(re.fullmatch(r"[a-z0-9-]+", arch), "无法确认系统架构。")
    public_key = cmd("curl", "-q", "-fsSL", "--proto", "=https", "--proto-redir", "=https",
                     "--retry", "2", "--connect-timeout", "10", "--max-time", "60",
                     repo + "/gpg", timeout=210)
    require(public_key.startswith("-----BEGIN PGP PUBLIC KEY BLOCK-----") and
            public_key.endswith("-----END PGP PUBLIC KEY BLOCK-----"), "Docker 软件源公钥下载异常。")
    if key.exists():
        require(read(key) == public_key, f"已有不同的 {key}，请先核对，未覆盖。")
    else:
        atomic(key, public_key + "\n", 0o644)
    data = (f"Types: deb\nURIs: {repo}\nSuites: {suite}\nComponents: stable\n"
            f"Architectures: {arch}\nSigned-By: {key}\n")
    atomic(source_file, data, 0o644)
    try:
        packages("-o", "APT::Update::Error-Mode=any", "update")
    except BaseException:
        # 源不可达时，避免后续所有系统更新继续失败。
        if not source_file.is_symlink() and read(source_file) == data.strip():
            source_file.unlink()
        raise

def install_manager_docker():
    log("正在通过 Docker 官方 APT 源安装 Engine 和 Compose …")
    packages("-o", "APT::Update::Error-Mode=any", "update")
    packages("-y", "--no-remove", "install", "ca-certificates", "curl")
    manager_docker_source()
    # 在新服务首次启动前设置，已有配置一律保留，不额外重启 Docker。
    if DOCKER_CONFIG.exists() or DOCKER_CONFIG.is_symlink():
        log("已有 Docker 配置，保留原有日志策略。")
    else:
        config = {"log-driver": "json-file", "log-opts": {"max-size": "10m", "max-file": "3"}}
        atomic(DOCKER_CONFIG, json.dumps(config, indent=2) + "\n")
        log("✓ 已设置新容器默认日志轮转，每个容器 10 MiB × 3。")
    packages("-y", "--no-remove", "install", "docker-ce", "docker-ce-cli", "containerd.io",
             "docker-buildx-plugin", "docker-compose-plugin")

def ensure_docker(manager=False):
    global PHASE
    PHASE="Docker 与 Compose"
    log("\n[Docker Engine 与 Compose]")
    if not shutil.which("docker"):
        require(not shutil.which("dockerd") and not Path("/var/run/docker.sock").exists(),
                "已有 Docker 服务但缺少命令行工具，请先检查原安装。")
        if manager:
            install_manager_docker()
        else:
            require(shutil.which("curl"), "安装 Docker 需要 curl。")
            log("正在下载 Docker 官方安装脚本并安装，可能需要几分钟 …")
            with tempfile.TemporaryDirectory(dir=BASE) as tmp:
                installer = Path(tmp)/"get-docker.sh"
                cmd("curl","-q","-fsSL","--proto","=https","--proto-redir","=https","--retry","2",
                    "--connect-timeout","10","--max-time","60","-o",installer,"https://get.docker.com",timeout=210)
                require(installer.is_file() and installer.stat().st_size>0,"Docker 安装脚本下载为空。")
                cmd("sh",installer,timeout=1200)
        require(shutil.which("docker"),"安装后未找到 docker 命令。")
    else:
        log("✓ Docker 已安装，复用本机环境和日志策略。")
    if not docker_active() or cmd("systemctl","is-enabled","docker.service",optional=True)!="enabled":
        cmd("systemctl","enable","--now","docker.service",timeout=120)
    field("Docker Engine",local_docker("version","--format","{{.Server.Version}}"))
    if not local_docker("compose","version","--short",optional=True):
        log("正在补装 Compose 插件 …")
        packages("-o","APT::Update::Error-Mode=any","update")
        for pkg in ("docker-compose-plugin","docker-compose-v2"):
            if re.search(r"(?m)^\s*Candidate:\s+(?!\(none\))\S+",cmd("apt-cache","policy",pkg,optional=True)):
                packages("-y","--no-remove","install",pkg)
                break
        else:
            raise RuntimeError("现有软件源未提供 Compose 插件，已保留原 Docker。请检查安装源。")
    field("Docker Compose",local_docker("compose","version","--short"))

def save_node(key):
    require(key and node_files()=="new","未获得新节点密钥或 Node 目录已变化，未写入。")
    # 在同一文件系统内写好两份文件后再发布目录，不覆盖非空项目。
    NODE_DIR.parent.mkdir(exist_ok=True,mode=0o755)
    with tempfile.TemporaryDirectory(dir=NODE_DIR.parent) as tmp:
        project=Path(tmp)/"remnanode"
        project.mkdir(mode=0o700)
        atomic(project/"docker-compose.yml",NODE_COMPOSE,0o600)
        atomic(project/".env",f"SECRET_KEY='{key}'\n",0o600)
        project.rename(NODE_DIR)

def node_listening():
    return bool(cmd("ss","-H","-lnt",f"sport = :{NODE_PORT}",timeout=5))

def node_ready():
    for i in range(20):
        if node_state()=="running" and node_listening():
            log(f"✓ remnanode 运行中，{NODE_PORT}/TCP 正在监听。面板是否在线请在面板确认。")
            return
        if i<19:
            time.sleep(1)
    raise RuntimeError("未确认 remnanode 运行且 2222/TCP 监听。请检查密钥、容器状态和端口占用。")

def deploy_node(key):
    global PHASE
    PHASE="部署 Remnawave Node"
    log("\n[Remnawave Node · /opt/remnanode/]")
    state=node_state()
    if state=="running":
        log("✓ 保留运行中的容器，不拉取或重建。")
    else:
        require(state in (None,"exited","created"),"现有 remnanode 状态异常或配置不匹配，未接管。")
        require(not node_listening(),"2222/TCP 已被其他程序占用，未启动 Node。")
        files=node_files()
        if files=="new" and not state:
            save_node(key)
        require(node_files()=="saved","已有 Node 项目与模板不匹配，请检查后重试。")
        if state:
            log("正在启动已有 remnanode …")
            local_docker("container","start","remnanode",timeout=90)
        else:
            compose=("compose","--project-directory",NODE_DIR,"--env-file",NODE_DIR/".env",
                     "-f",NODE_DIR/"docker-compose.yml","-p","remnanode")
            local_docker(*compose,"config","--quiet")
            log("正在准备镜像并启动 Node，已有镜像不更新 …")
            if local_docker("image","inspect","--format","{{.Id}}","remnawave/node:latest",optional=True) is None:
                local_docker("pull","remnawave/node:latest",timeout=900)
            local_docker(*compose,"up","-d","--no-recreate","--pull","never","remnanode",timeout=180)
    node_ready()


def docker_info(report):
    unit = "docker.service"
    if not shutil.which("docker"):
        report("Docker", "未安装", "skip")
        return
    # 避免通过 socket 意外启动已停止的服务，也不访问远程 Docker 上下文。
    if cmd("systemctl","is-active",unit,optional=True) != "active":
        report("Docker", "本机服务未运行，跳过容器检查", "warn")
        return
    def query(*args):
        return cmd("docker","--host","unix:///var/run/docker.sock",*args,timeout=6)
    root = Path(query("info","--format","{{.DockerRootDir}}"))
    rows = query("ps","-a","--format","{{.Names}}\t{{.State}}\t{{.Ports}}")
    found = False
    for row in rows.splitlines():
        parts = row.split()
        if len(parts) < 2:
            continue
        name, state = parts[:2]
        if name == "remnanode":
            found = True
            report("Remnawave Node", state, "ok" if state == "running" else "warn")
        if "->" in row:
            report("Docker 端口映射", name + "  " + " ".join(parts[2:])[:200] + "，请另核对访问范围", "warn")
    if not found:
        report("Remnawave Node", "未找到 remnanode 容器，跳过", "skip")
    if not root.is_absolute() or root == Path("/") or not root.is_dir():
        report("Docker 磁盘", "无法确认数据目录", "warn")
        return
    size = int(cmd("du","-sx","-B1","--",root,timeout=8).split()[0])
    logs = sum(p.stat().st_blocks * 512 for p in (root/"containers").glob("*/*-json.log*")
               if p.is_file() and not p.is_symlink())
    report("Docker 数据目录", f"{size/MIB:.1f} MiB，含 JSON 日志 {logs/MIB:.1f} MiB",
           "warn" if logs >= 100*MIB else "ok")

def preview_system(args):
    current = os.uname().nodename
    field("主机名", change(current, args.hostname.lower() if args.hostname else current))
    field("journald 计划", "磁盘 100 MiB，内存 30 MiB，保留 7 天，开启压缩")
    for path, desc, issue in filesystems():
        field("磁盘 " + path, desc + ("，注意 " + issue if issue else ""))
    try:
        docker_info(lambda k,v,level: field(k, ("注意 " if level=="warn" else "") + v))
    except (OSError, ValueError, RuntimeError, IndexError, subprocess.TimeoutExpired):
        log("提示：未能完整读取本机 Docker 信息，不影响初始化。")


def incoming_rules(status):
    for line in status.splitlines():
        match = re.fullmatch(r"(.+?)\s+(ALLOW|LIMIT|DENY|REJECT)\s+IN\s+(.+)", line.partition("#")[0].strip())
        if not match:
            continue
        dest, action, origin = match.groups()
        family = 6 if "(v6)" in dest + origin or ":" in origin else 4
        dest, origin = (v.replace(" (v6)", "").strip() for v in (dest,origin))
        if origin == "Anywhere":
            origin = "any"
        else:
            try:
                origin = source(origin)
            except (ValueError, RuntimeError):
                pass
        yield family, dest, action, origin

def target_spans(dest, proto):
    # UFW 使用冒号表示范围。带接口约束的规则也可能覆盖目标端口。
    token = dest.split()[0]
    numbers, _, protocol = token.partition("/")
    if protocol and protocol != proto:
        return ()
    if numbers == "Anywhere":
        return ((1,65535),)
    try:
        return parse_ports(numbers.replace(":","-"))
    except argparse.ArgumentTypeError:
        return ()

def overlaps_target(dest, rule):
    return any(a<=rule.last and rule.first<=b for a,b in target_spans(dest,rule.proto))

def observed_ports(rows, ssh):
    found = {}
    for _, dest, action, _ in rows:
        if action not in ("ALLOW","LIMIT"):
            continue
        for proto in ("tcp","udp"):
            for lo, hi in target_spans(dest,proto):
                if (lo,hi)==(1,65535) or (proto=="tcp" and lo==hi==ssh):
                    continue
                found[PortRule(proto,lo,hi)] = None
    return tuple(found)

def audit_rules(status, ssh, rules=None, limit=True, ipv6=None):
    rows = list(incoming_rules(status))
    issues, notes = [], []
    if not status.startswith("Status: active") or "deny (incoming)" not in status.split("\nTo",1)[0]:
        return ["UFW 未启用或默认入站策略不是拒绝"], []
    if ipv6 is None:
        ipv6 = bool(read(Path("/proc/net/if_inet6"))) or any(row[0]==6 for row in rows)
    login = PortRule("tcp",ssh,ssh) if ssh else None
    targets = ([login] if login else []) + list(rules or ())
    if not ipv6 and any(r.origin != "any" and ipaddress.ip_network(r.origin).version==6 for r in targets):
        issues.append("指定了 IPv6 来源，但未检测到 IPv6 规则或接口")
    for family in ([4,6] if ipv6 else [4]):
        current = [(d,a,s) for f,d,a,s in rows if f==family]
        for rule in targets:
            tag = f"IPv{family} {rule.label()}"
            matches = [row for row in current if overlaps_target(row[0],rule)]
            if rule == login and not limit:
                if not any(a in ("LIMIT","ALLOW") for _,a,_ in matches):
                    notes.append(tag + " 未识别到 SSH 放行规则，请核对自定义策略")
                continue
            needed = "LIMIT" if rule==login else "ALLOW"
            wanted = rule.origin=="any" or ipaddress.ip_network(rule.origin).version==family
            correct = (rule.target(), needed, rule.origin)
            allowed = {r.origin for r in targets if r[:3]==rule[:3]}
            if wanted and correct not in matches:
                issues.append(tag + " 缺少" + ("限频" if needed=="LIMIT" else "放行") + "规则，来源 " + rule.origin)
            for i, row in enumerate(matches):
                dest, action, origin = row
                if row == correct:
                    continue
                if rule.origin!="any" and action in ("ALLOW","LIMIT") and origin not in allowed:
                    issues.append(tag + f" 存在额外放行 {dest} 来自 {origin}，请核对来源限制")
                if wanted and correct in matches and i < matches.index(correct):
                    if origin in ("any",rule.origin) and " on " not in dest and (
                            action in ("DENY","REJECT") or needed=="LIMIT" and action=="ALLOW"):
                        issues.append(tag + f" 的目标规则被前面的 {action} 规则覆盖")
                    elif action in ("DENY","REJECT") or origin not in allowed:
                        notes.append(tag + " 存在更靠前的自定义规则，请核对顺序")
        if rules is not None:
            known = {r.target() for r in targets}
            for dest,action,origin in current:
                if action in ("ALLOW","LIMIT") and dest not in known:
                    notes.append(f"已有额外入站规则 IPv{family} {dest} {action} 来自 {origin}")
    return list(dict.fromkeys(issues)), list(dict.fromkeys(notes))

def port_report(report, ssh, rules=None, limit=True, status=None):
    log("\n[本机端口与 UFW · 不测试公网连通性]")
    if status is None:
        status = cmd("ufw","status","verbose")
        show_rules(status)
    requested = observed_ports(incoming_rules(status),ssh) if rules is None else rules
    login = PortRule("tcp",ssh,ssh) if ssh else None
    targets = ([login] if login else []) + [r._replace(origin="any") for r in requested]
    sockets = {}
    for rule in dict.fromkeys(targets):
        proto, lo, hi, _ = rule
        label = rule.label()
        if proto not in sockets:
            try:
                sockets[proto] = cmd("ss","-H","-ltnp" if proto=="tcp" else "-lunp").splitlines()
            except (RuntimeError,OSError,subprocess.TimeoutExpired):
                sockets[proto] = None
        if sockets[proto] is None:
            report(label, "无法读取监听信息", "warn")
            continue
        addresses, processes, ports = set(), set(), set()
        for row in sockets[proto]:
            cells = row.split()
            if len(cells)<4:
                continue
            addr, _, number = cells[3].rpartition(":")
            if not number.isdigit() or not lo<=int(number)<=hi:
                continue
            addresses.add(addr.strip("[]"))
            ports.add(int(number))
            processes.update(re.findall(r'\("([\w.+-]+)"',row))
        if not addresses:
            report(label, "未监听" + ("" if rule==login else "，未部署业务时可忽略"), "fail" if rule==login else "warn")
        elif all(a=="::1" or a.startswith("127.") for a in addresses):
            report(label, "仅本机回环监听", "warn")
        elif rule==login and processes and not processes.intersection({"sshd","systemd","sshd-session"}):
            report(label, "监听进程不是 SSH 或 systemd，请核对端口", "fail")
        else:
            count = f"{len(ports)}/{hi-lo+1} 个端口" if lo!=hi else ""
            report(label, count+"监听中  " + ", ".join(sorted(processes)), "ok")
    issues, notes = audit_rules(status,ssh,rules,limit)
    for item in issues:
        report("UFW", item, "fail")
    for item in notes:
        report("UFW", item, "warn")
    if not issues:
        report("UFW", "已启用，默认拒绝入站" + ("，展示当前规则" if rules is None else "，已核对目标规则"), "ok")
    return issues

def system_status(options=None, limit=True):
    totals = dict(ok=0,warn=0,fail=0,skip=0)
    def report(key, value, level="ok"):
        totals[level] += 1
        field({"ok":"✓ ","warn":"注意 ","fail":"失败 ","skip":"跳过 "}[level]+key, value)
    @contextlib.contextmanager
    def probe(key, level="warn"):
        try:
            yield
        except (RuntimeError,OSError,subprocess.TimeoutExpired,ValueError,KeyError,IndexError):
            report(key, "未能核实，请检查命令及服务状态", level)
    log("[只读状态 · 当前主机]")
    field("主机名", os.uname().nodename)
    with probe("持久化主机名"):
        stored = read(HOST_FILE)
        if stored and stored != os.uname().nodename:
            report("持久化主机名", stored + "，与当前主机名不同", "warn")
    with probe("系统"):
        osinfo = dict(s.split("=",1) for s in read(Path("/etc/os-release")).splitlines() if "=" in s)
        field("系统 / 内核", osinfo.get("PRETTY_NAME","Linux").strip('"')+" / "+os.uname().release)
        minutes = int(float(read(Path("/proc/uptime")).split()[0])) // 60
        field("已运行", f"{minutes//1440} 天 {minutes//60%24} 小时 {minutes%60} 分钟")
        total, free = machine()
        field("CPU / 内存", f"{os.cpu_count()} 核 / {total} MiB（可用 {free} MiB）")
    with probe("Swap"):
        size = swap_mib()
        report("Swap", f"{size} MiB，swappiness {netval('vm.swappiness')}", "ok" if size else "warn")
    with probe("磁盘"):
        for path, desc, issue in filesystems():
            report("磁盘 " + path, desc + ("，" + issue if issue else ""), "warn" if issue else "ok")
    show_time(current_zone(), report=report)
    log("\n[网络与登录]")
    default_qdisc = None
    for key in (CC,QD,RX,TX,AUTO,PING4,PING6):
        with probe(LABELS[key]):
            if key==PING6 and not Path("/proc/sys",*key.split(".")).exists():
                report(LABELS[key], "内核无此开关", "skip")
                continue
            val = netval(key)
            if key == QD:
                default_qdisc = val
            target = {CC:"bbr",QD:"fq",AUTO:"1"}.get(key)
            report(LABELS[key], fmt_value(key,val), "warn" if target and val!=target else "ok")
    with probe("出口网卡队列"):
        dev, tree = outlet()
        leaves = [tree["root"][0]] if tree else []
        if leaves == ["mq"]:
            leaves = [v[0] for k,v in tree.items() if k!="root"]
        report("出口网卡队列", tree_label(dev,tree), "ok" if set(leaves)=={"fq"} else "warn")
        queue_note(dev, tree, default_qdisc)
    ssh = None
    with probe("SSH 认证", "fail"):
        conn = connection()
        ssh = conn[3] if conn else None
        cfg = sshcfg(conn)
        ssh = ssh or int(cfg["port"])
        desc = "root 密码登录" + root_policy(cfg) + "，公钥认证 " + cfg.get("pubkeyauthentication","?")
        report("SSH 认证", desc + ("" if conn else "（全局配置）"), "ok" if ssh_ok(cfg) else "warn")
    with probe("UFW 规则", "fail"):
        rules = port_plan(options, ssh) if options is not None else None
        port_report(report, ssh, rules, limit)
    log("\n[系统维护]")
    with probe("系统日志"):
        active = cmd("systemctl","is-active","systemd-journald.service",optional=True) == "active"
        configured = read(JOURNAL) == JOURNAL_BODY.strip()
        report("journald", ("运行中" if active else "未运行") + ("，已写入 100 MiB / 30 MiB / 7 天" if configured else "，未检测到本脚本的日志限制"),
               "ok" if active and configured else "warn")
    with probe("自动更新配置"):
        verify_periodic()
        report("安全更新", "每天检查，来源包含安全源，不自动重启")
    for unit in APT_UNITS:
        with probe(unit):
            load, enabled, active, masked = apt_unit_state(unit)
            ready = load=="loaded" and not masked and active!="failed"
            if unit in APT_TIMERS:
                ready = ready and enabled=="enabled" and active=="active"
            if unit in APT_TIMERS or not ready:
                report(unit, " / ".join([load,enabled,active]), "ok" if ready else "warn")
    report("重启标记", "系统建议重启" if REBOOT_REQUIRED.exists() else "未发现", "warn" if REBOOT_REQUIRED.exists() else "ok")
    if PENDING.exists():
        report("初始化", "存在未完成的配置备份，请核对", "warn")
    log("\n[节点与探针 · 本机状态，实际在线情况以面板为准]")
    with probe("Docker"):
        docker_info(report)
    for unit in (KUNIT, komari_paths()[2]):
        with probe(unit.name):
            st = komari_state(unit)
            if st.get("LoadState") == "not-found":
                report(unit.name, "未安装", "skip")
            else:
                active, enabled = st.get("ActiveState","?"), st.get("UnitFileState","?")
                report(unit.name, f"{active} / {enabled}", "ok" if active=="active" and enabled=="enabled" else "warn")
    log("\n检查完成  正常 {ok} 项  提醒 {warn} 项  失败 {fail} 项  跳过 {skip} 项".format(**totals))
    return int(totals["fail"] > 0)


def describe(conn, mbps, rtt, args):
    ram, free = machine()
    swap = swap_mib()
    cfg = sshcfg(conn)
    log("")
    log("[主机与登录]")
    preview_system(args)
    field("内核", os.uname().release)
    field("CPU / 内存", f"{os.cpu_count()} 核 / {ram} MiB（可用 {free} MiB）")
    field("SSH 端口", conn[3] if conn else "未检测到 SSH 会话")
    field("当前 root 会话", session_auth(conn)[1])
    field("root 密码登录", "已禁止（保持）" if ssh_ok(cfg) else root_policy(cfg) + " → 目标禁止")
    show_time(current_zone(), target=args.timezone)
    log("")
    log("[Swap 计划]")
    size, why = swap_plan(ram, swap)
    require(swap or size, f"无活动 Swap，无法创建。{why}")
    field("Swap 空间", f"未启用 → 创建 {size//1024} GiB" if size else f"{swap} MiB（保留）")
    if size:
        field("Swap 文件", SWAPFILE)
        field("磁盘检查", why)
    before = values()
    algs = netval("net.ipv4.tcp_available_congestion_control").split()
    ready = "bbr" in algs
    eligible = before[CC] in ("reno","cubic","bbr")
    plan = tune(before,ram,mbps,rtt,ready and eligible,free,args.fix_buffers)
    plan.update(optional_values(before, args, swap or size, read(TCP), planned=bool(size)))
    if "vm.swappiness" in plan:
        field("Swappiness", change(before["vm.swappiness"],plan["vm.swappiness"]) +
              f"  {getattr(args,'swap_reason','按设备类型')}")
    log("")
    log("[网络计划 · 当前 → 目标]")
    if getattr(args, "role", None) == "manager":
        field("带宽 / RTT", "跳过测量，保留 TCP 缓冲区上限")
    elif getattr(args,"defer_rtt",False):
        field("带宽 / RTT", f"{mbps} Mbps / 稍后测量，再计算 TCP 缓冲区上限")
    else:
        field("带宽 / RTT", f"{mbps} Mbps / " + (f"{rtt} ms" if rtt is not None else "未采集到，保留缓冲区上限"))
    field("可用拥塞算法", " / ".join(algs))
    if eligible and not ready and before[CC] != "bbr":
        field("默认拥塞算法", f"{before[CC]} → 尝试启用 bbr（模块加载失败则保持）")
    else:
        print_change(CC, before[CC], plan.get(CC,before[CC]))
    queues(preview=True)
    for k in (RX,TX,AUTO,PING4,PING6):
        if getattr(args,"defer_rtt",False) and k in (RX,TX):
            continue
        if k in before:
            print_change(k,before[k],plan.get(k,before[k]))
    if min(ram // 48, free // 24) < 8:
        log("提示：内存余量较低，保留当前 TCP 缓冲区上限。")
    if getattr(args, "role", None) != "manager" and any(int(before[k].split()[1]) >= 16 * MIB for k in (RX, TX)):
        log("提示：TCP 初始值达到 16 MiB。--fix-buffers 仅修正已知旧模板。")
    if shutil.which("ufw"):
        if ufw_echo_patch({k: plan[k] for k in (PING4, PING6) if k in plan}) is not None:
            field("Ping 配置冲突", f"将同步 {UFW_SYSCTL} 中的 Echo 开关，保留其他设置")
        status = cmd("ufw","status","verbose")
    else:
        status = None
    preview_ufw(args,conn,status)
    log("\n[系统维护计划]")
    if args.security_updates:
        preview_apt_units()
    if read(PENDING):
        log("注意：有尚未完成的网络配置。若前次执行中断，可使用 rollback 恢复。")

def final_summary(conn, args):
    global PHASE
    PHASE = "最终检查"
    log("")
    log("[执行后检查 · 当前生效值]")
    current = values()
    field("默认拥塞算法", "bbr（已启用）" if current[CC]=="bbr" else current[CC]+"（BBR 未启用）")
    queues()
    field("TCP 接收 / 发送", f"{fmt_limit(current[RX])} / {fmt_limit(current[TX])}（上限）")
    field("接收自动调节", fmt_value(AUTO,current[AUTO]))
    for k in (PING4,PING6):
        if Path("/proc/sys",*k.split(".")).is_file():
            field(LABELS[k],fmt_value(k,netval(k)))
    cfg = sshcfg(conn)
    field("SSH 端口", f"{conn[3]}/TCP")
    field("root 密码登录",root_policy(cfg))
    field("SSH 公钥认证",{"yes":"开启","no":"关闭"}.get(cfg.get("pubkeyauthentication"),"待核实"))
    total, available = machine()
    capacity = swap_mib()
    require(capacity > 0, "最终检查未发现活动 Swap，初始化未通过。")
    field("内存可用 / 总量", f"{available} / {total} MiB")
    field("Swap 总量",f"{capacity} MiB")
    if Path("/proc/sys/vm/swappiness").is_file():
        field("Swappiness",netval("vm.swappiness"))
    field("日常安全更新","已启用，日常更新不自动重启" if args.security_updates else "本次未配置")
    status = cmd("ufw","status","verbose")
    log("")
    log("[UFW 实际规则]")
    show_rules(status)
    require(ssh_ok(cfg),"当前 root 认证策略与预期不符，请保留窗口并检查 sshd -T。")
    def show(key, value, level):
        field(key, {"ok":"", "warn":"注意 ", "fail":"失败 "}[level] + value)
    errors = port_report(show, conn[3], args.rules, args.limit_ssh, status)
    require(not errors, "防火墙复核失败，" + "，".join(errors))
    log("")

def ufw_echo_patch(targets):
    """仅处理 UFW 默认文件中明确设置的 Echo 开关，保留注释和其他设置。"""
    if not targets:
        return None
    directives = re.findall(r"(?m)^[ \t]*IPT_SYSCTL[ \t]*=[ \t]*([^\n#]*)", read(FW[0]))
    if directives and directives[-1].strip().strip("\"'") != "/etc/ufw/sysctl.conf":
        log("提示：UFW 使用自定义内核配置路径，保留该文件，仅复核运行值。")
        return None
    if UFW_SYSCTL.is_symlink() or not UFW_SYSCTL.is_file():
        return None
    try:
        old = UFW_SYSCTL.read_bytes().decode("utf-8")
    except UnicodeDecodeError:
        log(f"提示：{UFW_SYSCTL} 不是 UTF-8，保留原文件，仅复核运行值。")
        return None
    def replace(m):
        key = m["key"].replace("/", ".")
        if key not in targets:
            return m[0]
        return m["prefix"] + targets[key]
    new = re.sub(r"(?m)^(?P<prefix>[ \t]*-?(?P<key>net[./]ipv[46][./]icmp[._/]echo_ignore_all)"
                 r"[ \t]*=[ \t]*)[01](?=[ \t]*(?:[#;][^\n]*)?\r?$)", replace, old)
    if old == new:
        return None
    st = UFW_SYSCTL.stat()
    require(st.st_uid == 0 and st.st_gid == 0 and st.st_nlink == 1 and not st.st_mode & 0o022,
            f"{UFW_SYSCTL} 权限或链接异常，保留原文件。")
    return new

def verify_echo(targets, phase, repair=True):
    """仅对计划中的 Ping 参数做一次有限纠正，拒绝放宽其他参数的校验。"""
    for key, want in targets.items():
        require(key in (PING4, PING6) and want in ("0","1"), "Ping 目标无效。")
        actual = netval(key)
        if actual != want and repair:
            log(f"注意：{phase}，{LABELS[key]} 目标为{fmt_value(key,want)}，"
                f"实际为{fmt_value(key,actual)}。正在重新应用一次 …")
            cmd("sysctl", "-q", "-w", key+"="+want)
            actual = netval(key)
            if actual == want:
                log(f"✓ {LABELS[key]} 已恢复为{fmt_value(key,want)}。")
        require(actual == want,
                f"{phase}，{key} 期望 {want}，实际 {actual}。请排查 UFW、sysctl.d 和主机商启动脚本。")

def ufw_prepare():
    for unit in ("firewalld.service", "nftables.service", "netfilter-persistent.service"):
        require(cmd("systemctl", "is-active", unit, optional=True) != "active",
                f"{unit} 已启用，避免与 UFW 混用。")
    if not shutil.which("ufw"):
        log("提示：未检测到 UFW，将先安装。")
        packages("-o","APT::Update::Error-Mode=any","update")
        packages("install", "-y", "--no-install-recommends", "--no-remove", "ufw")
    require(all(f.is_file() and not f.is_symlink() for f in FW), "UFW 文件布局异常。")
    status = cmd("ufw", "status")
    require(status.startswith(("Status: active", "Status: inactive")), "无法确认 UFW 状态。")
    return status.startswith("Status: active")

def added_destination(line):
    # 只读取入站规则的目标端口，不将源 IP、源端口或注释里的数字当成端口。
    words = shlex.split(line.split(" comment ",1)[0])
    if len(words)<3 or words[1] not in ("allow","limit","deny","reject") or words[2]=="out":
        return None
    if "to" in words:
        to = words.index("to")
        if "port" not in words[to:]:
            return "Anywhere" if words[to+1]=="any" else None
        dest = words[words.index("port",to)+1]
    else:
        dest = words[-1]
    if "proto" in words:
        dest += "/" + words[words.index("proto")+1]
    return dest

class UfwChange(NamedTuple):
    target: str
    before: str
    action: str
    origin: str

class UfwPlan(NamedTuple):
    active: bool | None
    commands: list
    changes: list
    conflicts: list
    restrict_output: bool

    def summary(self):
        kinds = [c.action for c in self.changes]
        new = sum(k.startswith("新增") for k in kinds)
        return (f"新增 {new}  调整 {kinds.count('改为限频')}  保持 {kinds.count('保持不变')}  "
                f"保留 {kinds.count('保留已有')}  删除 0  冲突 {len(self.conflicts)}")

def existing_change(line, dest):
    # 无法完整翻译的规则保留原命令，避免丢失接口、来源、方向和备注。
    words = shlex.split(line.split(" comment ",1)[0])
    action = {"allow":"放行","limit":"限频","deny":"拒绝","reject":"拒绝并回应"}.get(words[1])
    if (action and dest and re.fullmatch(r"\d+(?::\d+)?/(tcp|udp)",dest)
            and " comment " not in line and "on" not in words and "log" not in words
            and "log-all" not in words and words.count("port")<=1
            and ("to" not in words or words[words.index("to")+1]=="any")):
        src = words[words.index("from")+1] if "from" in words else "any"
        return UfwChange(dest.upper().replace(":","-"),action,"保留已有",
                         "所有来源" if src=="any" else src)
    return UfwChange("自定义规则","已配置","保留已有",line)

def build_ufw_plan(port, rules, active, limit_ssh, lines, config, ipv6):
    # active 为 None 表示还未安装 UFW，安装后须重新核对已有规则。
    login = PortRule("tcp",port,port) if port else None
    targets = ((login,) if login else ()) + tuple(rules)
    commands, changes, conflicts = [], [], []
    if login and any(r.overlaps(login) for r in rules):
        conflicts.append("业务端口与 SSH 冲突。")
    if active is not None and ipv6 and not re.search(r'(?mi)^IPV6=["\x27]?yes', config):
        conflicts.append("主机使用 IPv6 但 UFW 未管理 IPv6，请先检查 /etc/default/ufw。")
    added = [(line,added_destination(line)) for line in lines]
    used = set()

    def equivalents(r):
        return {"ufw " + " ".join(r.allow()),
                f"ufw allow proto {r.proto} from {r.origin} to any port {r.span(':')}",
                f"ufw allow from {r.origin} to any port {r.span(':')} proto {r.proto}"}

    for rule in targets:
        label = rule.label() + (" SSH" if rule == login else "")
        origin = "所有来源" if rule.origin=="any" else rule.origin
        related = [line for line,dest in added if dest and overlaps_target(dest,rule)]
        def record(before, action, src=origin):
            changes.append(UfwChange(label,before,action,src))
        def conflict(reason):
            record("已有规则","冲突")
            conflicts.append(f"{rule.label()} {reason}")
        if rule==login and limit_ssh:
            limit_line = f"ufw limit {login.target()}"
            if limit_line in related:
                used.add(limit_line)
                record("限频","保持不变")
            elif related == [f"ufw allow {login.target()}"]:
                used.update(related)
                commands.extend([["insert","1","limit",login.target()],
                                 ["--force","delete","allow",login.target()]])
                record("放行","改为限频")
            elif related:
                conflict("SSH 已有自定义规则，不能安全自动替换。若需保留现有策略，请用 --no-limit-ssh。")
            else:
                record("无匹配规则","新增限频")
                commands.append(["limit",login.target()])
            continue
        if rule.origin != "any":
            acceptable = set().union(*(equivalents(r) for r in rules if r[:3]==rule[:3]))
            if any(line not in acceptable for line in related):
                conflict("已有其他来源或自定义规则，无法保证访问范围，未覆盖。")
                continue
        exact = equivalents(rule).intersection(related)
        if exact:
            used.update(exact)
            record("放行","保持不变")
        elif related and rule.origin=="any":
            if rule==login and active:
                # 逐条列在已有规则中，避免将自定义 SSH 规则显示为全网放行。
                continue
            conflict("与已有规则重叠，不自动扩大访问范围。")
        else:
            record("无匹配规则","新增放行")
            commands.append(rule.allow())
    changes.extend(existing_change(line,dest) for line,dest in added if line not in used)
    if active is not None and not re.search(r'(?m)^DEFAULT_INPUT_POLICY=["\x27]?DROP\b',config):
        commands.append(["default","deny","incoming"])
    restricted = bool(re.search(r'(?m)^DEFAULT_OUTPUT_POLICY=["\x27]?(DROP|REJECT)\b',config))
    if not active:
        commands.append(["--force","enable"])
    return UfwPlan(active,commands,changes,conflicts,restricted)

def read_ufw_plan(port, rules, active, limit_ssh):
    if active is None:
        return build_ufw_plan(port,rules,None,limit_ssh,[],"",False)
    lines = [s.strip() for s in cmd("ufw","show","added").splitlines()
             if s.strip().startswith("ufw ")]
    return build_ufw_plan(port,rules,active,limit_ssh,lines,read(FW[0]),bool(read(Path("/proc/net/if_inet6"))))

def show_ufw_plan(plan):
    log("\n[防火墙变更计划 · UFW]")
    if plan.active is None:
        field("UFW","未安装，按空规则预估。安装后复核再启用")
    elif not plan.active:
        field("UFW","未启用，以下为已保存的规则和启用计划")
    else:
        field("UFW","已启用")
    field("默认入站","改为拒绝" if ["default","deny","incoming"] in plan.commands else
          "拒绝（安装后核对）" if plan.active is None else "拒绝（保持）")
    if plan.restrict_output:
        field("默认出站","保留现有限制")
    def pad(s, width):
        size = sum(2 if unicodedata.east_asian_width(c) in ("W","F") else 1 for c in s)
        return s + " "*max(2,width-size)
    log("")
    if plan.changes:
        log("  "+pad("端口 / 协议",20)+pad("已有配置",14)+pad("执行计划",12)+"来源或原规则")
        for target,before,action,origin in plan.changes:
            log("  "+pad(target,20)+pad(before,14)+pad(action,12)+origin)
    else:
        log("  未发现已有规则，本次不新增业务端口。")
    log("\n  "+plan.summary())
    if any(c.action=="保留已有" for c in plan.changes):
        log("提示：未选中的已有规则会保留，输入 none 不会关闭旧端口。")
    for reason in plan.conflicts:
        log("注意："+reason)

def preview_ufw(args, conn, status):
    if status is not None:
        require(status.startswith(("Status: active","Status: inactive")), "无法确认 UFW 状态。")
    active = status.startswith("Status: active") if status is not None else None
    plan = read_ufw_plan(conn[3] if conn else None,args.rules,active,args.limit_ssh)
    if (getattr(args,"node_default",False) and args.tcp is None
            and PortRule("tcp",NODE_PORT,NODE_PORT) in args.rules
            and any(c.startswith(f"{NODE_PORT}/TCP ") for c in plan.conflicts)):
        log("提示：已有 2222/TCP 自定义规则，保留原访问范围，不新增公网放行。")
        args.rules=tuple(r for r in args.rules if r!=PortRule("tcp",NODE_PORT,NODE_PORT))
        plan=read_ufw_plan(conn[3] if conn else None,args.rules,active,args.limit_ssh)
    show_ufw_plan(plan)
    if getattr(args,"node_default",False):
        matched=[r for r in args.rules if r.proto=="tcp" and r.first<=NODE_PORT<=r.last]
        if any(r.origin=="any" for r in matched):
            log("注意：Node 管理端口 2222/TCP 将向所有来源放行。")
        elif not matched:
            log("注意：本次不新增 2222/TCP 放行，请确认现有规则允许面板连接。")
    if not conn:
        log("提示：未检测到 SSH 会话，暂不预估 SSH 规则。")
    args.ufw_preview = plan
    require(not plan.conflicts, "防火墙计划存在冲突，请核对上方规则。本次未应用变更。")

def ufw_plan(port, rules, active, limit_ssh=False, expected=None):
    plan = read_ufw_plan(port,rules,active,limit_ssh)
    if expected is not None and expected.active is None:
        # 允许刚安装的 UFW 自带默认策略，不自动接受预览之外的端口规则。
        changed = bool(plan.active or plan.changes != expected.changes or plan.restrict_output)
    else:
        changed = expected is not None and plan != expected
    if changed or plan.conflicts:
        show_ufw_plan(plan)
        require(not plan.conflicts, "，".join(plan.conflicts))
        raise RuntimeError("预览后防火墙规则或策略已变化，未应用网络变更。请核对后重新运行。")
    return plan.commands


def save_files(d, paths):
    saved = {}
    for i, f in enumerate(paths):
        require(not f.is_symlink(), f"拒绝覆盖符号链接 {f}")
        saved[str(f)] = None
        if f.exists():
            name = "orig-" + str(i)
            shutil.copy2(f, d/name)
            saved[str(f)] = name
    return saved

def state(d):
    return json.loads((d/"snapshot.json").read_text())

def txdir(token):
    require(re.fullmatch(r"[0-9a-f]{32}", token), "无效的备份编号。")
    return BASE/token

def restore(d):
    s = state(d)
    failed = []
    def attempt(fn, *args):
        try:
            fn(*args)
        except Exception as e:
            failed.append(str(e))

    def putback(path, name):
        if name is None:
            path.unlink(missing_ok=True)
        else:
            f = d/name
            atomic(path, f.read_text(), f.stat().st_mode & 0o777)

    if s["fw"] and not s["active"]:
        attempt(cmd, "ufw", "--force", "disable")
    for fn, name in s["files"].items():
        attempt(putback, Path(fn), name)
    if s["fw"] and s["active"]:
        attempt(cmd, "ufw", "reload")
    if s["ssh"]:
        def reload_ssh():
            cmd("sshd", "-t")
            cmd("systemctl", "reload", "ssh.service")
        attempt(reload_ssh)
    for k, v in s["old"].items():
        attempt(cmd, "sysctl", "-q", "-w", k+"="+v)
    attempt(undo_fq, s.get("fq"), d)
    require(not failed, "回滚未完整执行，请查备份 " + str(d) + " " + " | ".join(failed))
    finish_snapshot(d)
    log("已恢复本次网络、SSH 和防火墙变更，临时备份已清理。")

def remove_snapshot(d):
    # 限于本次脚本生成的普通文件，不遍历或删除历史备份和其他目录。
    require(d == txdir(d.name) and not d.is_symlink() and d.is_dir(), "临时备份路径异常。")
    items = list(d.iterdir())
    for item in items:
        require(not item.is_symlink() and item.is_file() and
                re.fullmatch(r"(snapshot\.json|orig-\d+|fq-installed\.json|result)",item.name),
                f"发现未识别文件，暂停清理 {item}")
    for item in items:
        item.unlink()
    d.rmdir()

def finish_snapshot(d):
    require(read(PENDING)==d.name, "临时备份标记不一致，保留备份。")
    # 先结束事务，防止清理中断后误用不完整的快照恢复。
    PENDING.unlink()
    try:
        remove_snapshot(d)
    except Exception as exc:
        raise RuntimeError(f"本次事务已结束，清理临时文件失败 {d}，未安排重启。{exc}") from exc

def recover(d):
    log("正在恢复本次网络、SSH 和防火墙变更 …")
    try:
        restore(d)
    except BaseException:
        if read(PENDING)==d.name:
            log("注意：自动恢复未完成，已保留临时备份", d)
        raise

def start(args, conn, active, rules):
    fw = ufw_plan(conn[3],rules,active,getattr(args,"limit_ssh",False),getattr(args,"ufw_preview",None))
    before = values()
    ram, free = machine()
    alg = netval("net.ipv4.tcp_available_congestion_control").split()
    if before[CC] in ("cubic", "reno") and "bbr" not in alg:
        cmd("modprobe", "tcp_bbr", optional=True)
        alg = netval("net.ipv4.tcp_available_congestion_control").split()
    bbr = "bbr" in alg and before[CC] in ("cubic", "reno", "bbr")
    if not bbr:
        log("提示：BBR 未启用，保留", before[CC], "（当前算法为自定义算法或模块不可用）。")
    plan = tune(before, ram, args.mbps, args.rtt, bbr, free, getattr(args, "fix_buffers", False))
    old_tcp = read(TCP)
    plan.update(optional_values(before, args, swap_mib(), old_tcp))
    args.echo_targets = {k: plan[k] for k in (PING4, PING6) if k in plan}
    queue = fq_plan()
    if queue["reason"]:
        log("提示：",queue["reason"])
    if queue["manage"]:
        before[QD] = queue["default"]
        plan[QD] = "fq"
    updates = {k: v for k, v in plan.items() if before[k] != v}
    # 仅管理独立文件。保留用户原来的 BBR、TCP、SSH 文件。
    for k in (RX, TX):
        if k not in plan and k in old_tcp:
            plan[k] = before[k]
    if CC not in plan and CC in old_tcp:
        raise RuntimeError("已管理的拥塞算法发生变化，停止以保护自定义配置。")
    writes = {TCP: MARK + "".join(f"{k} = {v}\n" for k, v in plan.items())}
    modules = (["tcp_bbr"] if bbr else []) + (["sch_fq"] if queue["manage"] else [])
    if modules:
        writes[MOD] = MARK + "".join(name+"\n" for name in modules)
    change_ssh = not ssh_ok(sshcfg(conn)) or sshcfg().get("permitrootlogin") == "yes"
    if change_ssh:
        require(sshcfg().get("permitrootlogin") == "yes",
                "全局与 root 会话配置不一致，请检查 Match 规则。")
        writes[SSH] = MARK + "PermitRootLogin prohibit-password\n"
    for f in writes:
        owned(f)
    writes = {f: v for f, v in writes.items() if not f.is_file() or f.read_text() != v}
    # 不能把普通的 UFW 文件当作脚本独占的配置覆盖。
    echo_body = ufw_echo_patch(args.echo_targets)
    if echo_body is not None:
        writes[UFW_SYSCTL] = echo_body
        log("检测到 UFW 的 Ping 配置与计划不一致，将备份并只同步冲突的 Echo 开关。")
    change_ssh = SSH in writes
    if not change_ssh:
        require(ssh_ok(sshcfg(conn)), "已有 SSH 配置冲突，请先检查。")
    step(4, "临时备份本次将修改的网络配置")
    if not writes and not updates and not fw and not queue["changes"]:
        log("✓ 网络参数和 SSH 配置已符合要求，无需备份或重复写入。")
        log("跳过第 5 至 8 步，继续系统维护。")
        return None
    d = txdir(uuid.uuid4().hex)
    d.mkdir(mode=0o700)
    try:
        s = dict(active=active, fw=bool(fw), ssh=change_ssh, fq=queue,
                 old={k: before[k] for k in {**updates, **args.echo_targets}}, target=updates,
                 files=save_files(d, list(writes) + (FW if fw else [])))
        atomic(d/"snapshot.json", json.dumps(s, indent=2))
        saved = [title for enabled, title in (
            (change_ssh, "SSH 登录策略"), (fw, "UFW 配置和规则"),
            (TCP in writes, "内核参数配置"), (MOD in writes, "开机加载模块配置"),
            (UFW_SYSCTL in writes, "UFW Ping 设置"),
            (s["old"], f"{len(s['old'])} 项内核原值"), (queue["changes"], "网卡队列类型")
        ) if enabled]
        field("本次回滚范围"," / ".join(saved))
        field("回滚数据目录",d)
        atomic(PENDING, d.name)
    except BaseException:
        if read(PENDING) != d.name:
            remove_snapshot(d)
        raise
    try:
        step(5, "应用并核对内核参数和网卡队列")
        if queue["manage"] and (QD in updates or queue["changes"]) and shutil.which("modprobe"):
            cmd("modprobe","sch_fq",optional=True)
        for f, body in writes.items():
            mode = (f.stat().st_mode & 0o777) if f == UFW_SYSCTL else 0o644
            atomic(f, body, mode)
        for k, v in updates.items():
            cmd("sysctl", "-q", "-w", k+"="+v)
            require(netval(k) == v, f"{k} 验证未通过")
            print_change(k, before[k], v)
        if updates:
            log(f"✓ 已逐项核对 {len(updates)} 项变更。")
        if not updates:
            log("内核参数已符合要求，无需重复写入。")
        install_fq(queue,d)
        step(6, "验证 root 密钥策略及 SSH 配置")
        cmd("sshd", "-t")
        require(ssh_ok(sshcfg(conn)) and sshcfg().get("permitrootlogin") in
                ("prohibit-password", "without-password"), "SSH 配置未生效，可能有优先级冲突。")
        if change_ssh:
            cmd("systemctl", "reload", "ssh.service")
        log("✓ 已重载 SSH，root 密码登录已禁止，公钥认证开启。" if change_ssh else "✓ 已符合要求，保留原 SSH 配置。")
        step(7, "应用 UFW 并核对默认入站策略")
        for rule in fw:
            log("执行 ufw", *rule)
            cmd("ufw", *rule)
        status = cmd("ufw", "status", "verbose")
        require(status.startswith("Status: active") and "deny (incoming)" in status,
                "UFW 状态与预期不符。")
        log("✓ UFW 已启用，默认拒绝入站。完整规则见末尾。")
        require(cmd("systemctl", "is-active", "ssh.service") == "active", "SSH 服务未运行。")
        step(8, "复核网络配置")
        verify_echo(args.echo_targets, "应用 UFW 后")
        log("✓ SSH 和防火墙本机检查已通过。临时备份保留到本次初始化通过最终检查。")
        return d
    except BaseException:
        recover(d)
        raise

# APT 先按文件名顺序载入片段，再读 apt.conf。99-* 后可能还有镜像配置。
APTCONF = Path("/etc/apt/apt.conf.d/zzzz-periodic-upgrades")
APTMARK = "// Managed automatic upgrades 1.1\n"
APT_SETTINGS = {
    "ENABLE": ("APT::Periodic::Enable", "1"),
    "REFRESH": ("APT::Periodic::Update-Package-Lists", "1"),
    "INSTALL": ("APT::Periodic::Unattended-Upgrade", "1"),
    "REBOOT": ("Unattended-Upgrade::Automatic-Reboot", "false"),
}

def apt_conflict_hint(key):
    # 只列文件名和行号。嵌套配置或 include 可能无法定位，最终以 APT 的读取结果为准。
    parts = APTCONF.parent
    files = sorted(parts.glob("*")) + [parts.parent/"apt.conf"]
    hits = []
    for f in files:
        if f == APTCONF or f.is_symlink() or not f.is_file():
            continue
        if not re.fullmatch(r"[\w.-]+", f.name):
            continue
        try:
            for n,line in enumerate(f.read_text(errors="replace").splitlines(),1):
                if re.match(r"^\s*" + re.escape(key) + r"\s", line, re.I):
                    hits.append(f"{f}:{n}")
        except OSError:
            continue
    return "、".join(hits[-4:]) or "请检查 /etc/apt/apt.conf 和 apt.conf.d 中的嵌套配置"

def verify_periodic():
    # 读取合并后的标量值，不依赖 dump 的大小写、空格或引号，也不执行 shell 输出。
    query = [arg for name,(key,_) in APT_SETTINGS.items() for arg in (name,key)]
    effective = {}
    for line in cmd("apt-config","shell",*query).splitlines():
        if not line.strip():
            continue
        parts = shlex.split(line)
        require(len(parts)==1 and "=" in parts[0], "无法解析 apt-config shell 的返回值。")
        name, value = parts[0].split("=",1)
        effective[name] = value.strip().lower()
    conflicts = []
    for name,(key,want) in APT_SETTINGS.items():
        value = effective.get(name)
        # 两个执行间隔的 1 表示每天，不能把 true 或 2 当成相同的频率。
        allowed = {"ENABLE": {"1","yes","on","true"},
                   "REBOOT": {"0","no","off","false"}}.get(name,{want})
        if value not in allowed:
            actual = "未设置" if value is None else (value if re.fullmatch(r"[\w.-]{1,32}",value) else "非标准值")
            conflicts.append(f"{key} 期望 {want}，生效值 {actual}。相关配置 {apt_conflict_hint(key)}")
    require(not conflicts, "APT 配置冲突，" + " | ".join(conflicts))
    dump = cmd("apt-config","dump")
    require(any(line.strip().lower().startswith(("unattended-upgrade::origins-pattern::",
                                                  "unattended-upgrade::allowed-origins::"))
                and "security" in line.lower() for line in dump.splitlines()),
            "未检测到安全更新来源。请检查 50unattended-upgrades。")

APT_TIMERS = ("apt-daily.timer", "apt-daily-upgrade.timer")
APT_UNITS = APT_TIMERS + ("apt-daily.service", "apt-daily-upgrade.service")

def apt_unit_state(unit):
    # is-enabled 在 masked 和 disabled 时返回非零值。show 可分别取得加载和启用状态。
    require(unit in APT_UNITS, "不属于 APT 自动更新任务。")
    info = cmd("systemctl", "show", "--no-pager", "-p", "LoadState", "-p", "UnitFileState",
               "-p", "ActiveState", "-p", "FragmentPath", unit)
    fields = dict(line.split("=", 1) for line in info.splitlines() if "=" in line)
    load = fields.get("LoadState", "")
    state = fields.get("UnitFileState", "")
    scope = None
    if load == "masked" or state in ("masked", "masked-runtime"):
        path = fields.get("FragmentPath", "")
        scope = "runtime" if state == "masked-runtime" or path.startswith("/run/") else "persistent"
    return load, state, fields.get("ActiveState", ""), scope

def preview_apt_units():
    try:
        states = {u: apt_unit_state(u) for u in APT_UNITS}
    except (OSError, RuntimeError, subprocess.TimeoutExpired):
        field("APT 定时任务", "暂时无法读取，安装自动更新工具后复查")
        return
    blocked = [u for u,st in states.items() if st[3]]
    missing = [u for u,st in states.items() if st[0] != "loaded" and not st[3]]
    if blocked:
        field("APT 已屏蔽", "、".join(blocked))
        log("提示：apply 会解除上述屏蔽。--no-security-updates 可保留当前自动更新设置。")
    if missing:
        field("APT 待复查", "、".join(missing))
    if not blocked and not missing:
        ready = all(states[u][1:3] == ("enabled", "active") for u in APT_TIMERS)
        field("APT 定时任务", "两个定时器均已启用并运行" if ready else "将启用每日刷新和自动更新")

def enable_apt_timers():
    # 只处理 APT 自带的两个定时器及对应服务。服务由定时器触发，不手动启动。
    undo = []
    try:
        states = {u: apt_unit_state(u) for u in APT_UNITS}
        for u in APT_UNITS:
            seen = set()
            while states[u][3]:
                scope = states[u][3]
                require(scope not in seen, f"{u} 仍被屏蔽，请检查 systemctl cat {u}。")
                seen.add(scope)
                flags = ("--runtime",) if scope == "runtime" else ()
                label = "临时" if flags else "持久"
                log(f"检测到 {u} 被{label}屏蔽，正在解除 …")
                cmd("systemctl", "unmask", *flags, u, timeout=60)
                undo.append(("mask", *flags, u))
                states[u] = apt_unit_state(u)
        invalid = [f"{u}（{st[0] or '未知'}）" for u,st in states.items() if st[0] != "loaded"]
        require(not invalid, "APT 任务未能加载，请检查 apt 软件包。"+ "、".join(invalid))
        for timer in APT_TIMERS:
            _, enabled, active, _ = states[timer]
            if enabled != "enabled":
                require(enabled in ("disabled", "enabled-runtime"),
                        f"{timer} 启用状态异常（{enabled or '未知'}），请检查该定时器。")
                cmd("systemctl", "enable", timer, timeout=60)
                undo.append(("disable",timer))
            if active != "active":
                cmd("systemctl", "start", timer, timeout=60)
                undo.append(("stop",timer))
        for u in APT_UNITS:
            load, enabled, active, mask = apt_unit_state(u)
            require(load == "loaded" and not mask, f"APT 任务不可用 {u}（{load} / {enabled}）")
            if u in APT_TIMERS:
                require(enabled == "enabled" and active == "active",
                        f"定时器不可用 {u}（{enabled} / {active}）")
                log(f"✓ {u} 已启用并运行。")
    except BaseException:
        for action in reversed(undo):
            try:
                cmd("systemctl", *action, timeout=60)
            except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
                log("注意：未能完整恢复 APT 任务设置。", exc)
        raise

def periodic():
    tail = "".join(f'{k} "{v}";\n' for k,v in APT_SETTINGS.values())
    body = APTMARK + tail
    require(not APTCONF.is_symlink() and
            (not APTCONF.exists() or (APTCONF.is_file() and APTCONF.read_bytes()==body.encode())),
            f"已有自定义 APT 配置 {APTCONF}，保留并停止。")
    created = not APTCONF.exists()
    if created:
        atomic(APTCONF, body, 0o644)
    try:
        verify_periodic()
        log("✓ 已确认 APT 每天刷新索引、安装允许来源的更新，日常更新不自动重启。")
        enable_apt_timers()
    except BaseException:
        if created and not APTCONF.is_symlink() and APTCONF.is_file() and APTCONF.read_bytes()==body.encode():
            APTCONF.unlink()
        raise
    log("✓ 已启用日常自动更新，来源包含安全源。日常更新不自动重启。")

def packages(*options):
    labels = {"clean":"清理 APT 下载缓存","update":"刷新软件索引","upgrade":"升级系统软件包","autoremove":"清理无用依赖",
              "ufw":"安装 UFW","unattended-upgrades":"检查并安装自动更新工具"}
    title = labels.get(options[-1], "维护软件包")
    log(f"正在{title} …")
    command = ["apt-get","-o","DPkg::Lock::Timeout=120",
               "-o","Acquire::Retries=3","-o","Acquire::http::Timeout=15","-o","Acquire::https::Timeout=15",
               "-o","Dpkg::Options::=--force-confdef","-o","Dpkg::Options::=--force-confold",*options]
    started = time.monotonic()
    done = threading.Event()
    def progress():
        while not done.wait(20):
            log(f"  {title}仍在进行，已用 {int(time.monotonic()-started)} 秒。")
    # 只在内存暂存最近几行，发生错误时在终端显示，不创建日志文件。
    recent = deque(maxlen=8)
    try:
        with subprocess.Popen(command, umask=0o022, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, text=True, errors="replace") as proc:
            threading.Thread(target=progress, daemon=True).start()
            for raw in proc.stdout:
                line = raw.strip()[:500]
                if not line:
                    continue
                if line.startswith(("E:", "W:", "Error:", "Warning:", "dpkg: error", "dpkg: warning")):
                    log("  " + line)
                else:
                    recent.append(line)
            code = proc.wait()
    finally:
        done.set()
    if code:
        if recent:
            log("APT 退出前的输出（节选）")
            for line in recent:
                log("  "+line)
        raise RuntimeError(f"{title}失败（apt-get 返回 {code}），请检查上方输出。")
    log(f"✓ {title}完成")

def maintenance(args):
    step(9, "系统更新与软件包清理")
    if not (args.upgrade or args.security_updates or args.cleanup):
        log("跳过系统维护。按需启用 --upgrade、--security-updates、--cleanup。")
        return
    log("提示：自动恢复范围不含软件包、自动更新设置、Swap、Docker 和 Node。")
    if args.upgrade or args.security_updates:
        packages("-o","APT::Update::Error-Mode=any","update")
    if args.upgrade:
        packages("-y","--with-new-pkgs","--no-remove","upgrade")
    if args.cleanup:
        packages("-y", "autoremove")
    if args.security_updates:
        packages("-y","--no-remove","install","unattended-upgrades")
        periodic()
    if args.cleanup:
        packages("clean")

def check_access(conn):
    # 不要求用户再登录。这里只验证本机配置，不能代替公网连通性测试。
    cmd("sshd","-t")
    require(cmd("systemctl","is-active","ssh.service",optional=True)=="active",
            "系统维护后 SSH 服务未运行。")
    sockets=cmd("ss","-H","-ltnp",f"sport = :{conn[3]}")
    require(re.search(r'"(?:sshd|systemd)"',sockets),
            f"未检测到 SSH 继续监听 {conn[3]}/TCP。")

def reboot_pending():
    return SHUTDOWN_PLAN.exists() or cmd(
        "systemctl","is-active",REBOOT_UNIT+".timer",optional=True) in ("active","activating")

def mq_reboot_reason(q):
    # 只处理本次实际改变默认值的网卡，避免多次执行或重启后仍未切换时反复重启。
    if not (q and q.get("manage") and q.get("dev") and
            q.get("default") in ("fq_codel", "pfifo_fast") and pending_mq(q["tree"])):
        return ""
    dev, tree = outlet()
    if dev != q["dev"] or not tree:
        log("提示：未能复核原出口网卡，不因队列变更安排重启。")
        return ""
    if not pending_mq(tree):
        return ""
    if netval(QD) != "fq" or f"{QD} = fq" not in read(TCP).splitlines():
        log("提示：未确认 fq 默认值及持久化配置，不因队列变更安排重启。")
        return ""
    return f"{dev} 的多队列仍有子队列待切换到 fq"

def finish_reboot(args, q=None):
    global PHASE
    PHASE="初始化后重启"
    if args.action!="apply":
        return
    reasons = ["系统要求重启"] if REBOOT_REQUIRED.is_file() else []
    try:
        queue_reason = mq_reboot_reason(q)
    except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
        log("提示：队列复核失败，不因队列变更安排重启。", exc)
        queue_reason = ""
    if queue_reason:
        reasons.append(queue_reason)
    if not reasons:
        log("本次无需自动重启。")
        return
    field("重启原因", " / ".join(reasons))
    if args.no_reboot:
        log("提示：已按 --no-reboot 跳过，请在方便时手动重启。")
        return
    if reboot_pending():
        log("提示：已有重启或关机计划，本次不重复安排。")
        return
    # 由 systemd 在脚本退出后执行一次，断开 SSH 不影响计时；不会变更日常更新策略。
    ctl=shutil.which("systemctl")
    require(ctl and shutil.which("systemd-run"), "缺少 systemd-run 或 systemctl，未安排重启。")
    log("正在安排 60 秒后重启。届时 SSH 和节点连接将中断。")
    log(f"如需取消倒计时，请执行 systemctl stop {REBOOT_UNIT}.timer")
    cmd("systemd-run","--unit="+REBOOT_UNIT,"--on-active=60s",
        "--timer-property=AccuracySec=1s",ctl,"reboot")
    require(cmd("systemctl","is-active",REBOOT_UNIT+".timer",optional=True)=="active",
            f"重启定时器未确认生效，请检查 systemctl status {REBOOT_UNIT}.timer。")
    log("✓ 已安排本次重启，无需确认。")

# 可选的 Komari Agent。仅本脚本创建的服务由本脚本维护。
KDIR = Path("/opt/komari")
KUPMARK = "# Komari monthly update\n"
KUNIT = Path("/etc/systemd/system/komari-agent.service")
KCONF = KDIR/"config.json"
KREPO = "komari-monitor/komari-agent"

def komari_unit():
    return MARK + f"""[Unit]
Description=Komari monitoring agent
After=network-online.target
Wants=network-online.target

[Service]
Type=exec
DynamicUser=yes
LoadCredential=agent.json:{KCONF}
ExecStart={KDIR}/agent --config %d/agent.json
Restart=always
RestartSec=10
NoNewPrivileges=yes
PrivateTmp=yes
ProtectSystem=strict
ProtectHome=read-only
CapabilityBoundingSet=
UMask=0077

[Install]
WantedBy=multi-user.target
"""

LOCAL_KOMARI = "http://127.0.0.1:25774"

def komari_url(raw):
    if raw == LOCAL_KOMARI:
        return raw
    from urllib.parse import urlsplit
    error = "Komari 需要 HTTPS 根地址，可带端口，例如 https://monitor.example.com:4430"
    require(re.fullmatch(r"https://(?:[a-zA-Z0-9.-]+|\[[0-9A-Fa-f:]+\])(?::[0-9]{1,5})?/?", raw), error)
    try:
        url = urlsplit(raw)
        require(url.hostname and url.port != 0 and ".." not in url.hostname, error)
    except ValueError:
        raise RuntimeError(error) from None
    host = url.hostname
    if ":" in host:
        host = "[" + str(ipaddress.IPv6Address(host)) + "]"
    return "https://" + host + (f":{url.port}" if url.port not in (None,443) else "")

def komari_nic(explicit):
    dev = explicit
    if not dev:
        for family, target in [("-4", ROUTE_TARGET), ("-6", "2606:4700:4700::1111")]:
            route = cmd("ip", "-o", family, "route", "get", target, optional=True)
            match = re.search(r"(?:^|\s)dev\s+(\S+)", route)
            if match:
                dev = match[1]
                break
    require(dev and dev not in ("lo", ".", "..") and re.fullmatch(r"[a-zA-Z0-9_.:-]{1,15}", dev)
            and (NET_CLASS/dev).is_dir(), "未找到出口网卡。请通过 --komari-nic 指定实际网卡。")
    return dev

def komari_secret(src, ad=False):
    import stat
    label = "自动发现密钥（AD Key）" if ad else "节点 Token"
    opt = "--komari-ad-key-file" if ad else "--komari-token-file"
    if src and src != "-":
        with os.fdopen(os.open(src, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as f:
            st = os.fstat(f.fileno())
            require(stat.S_ISREG(st.st_mode) and st.st_uid == 0 and not st.st_mode & 0o077
                    and st.st_size <= 1024, f"{label}文件须为 root 私有的普通文件，建议 chmod 600。")
            raw = f.read(1025)
            require(raw.isascii(), f"{label}必须是单行 ASCII 文本。")
            val = raw.decode().strip()
    elif src == "-" and not sys.stdin.isatty():
        val = sys.stdin.readline(1025).strip()
    else:
        import getpass
        import warnings
        require(sys.stdin.isatty(), f"未提供{label}。无人值守请用 {opt} 文件路径或 -。")
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            val = getpass.getpass(f"粘贴 Komari {label}（不回显）  ").strip()
    if ad:
        require(re.fullmatch(r"[\x21-\x7e]{12,1024}", val), "AD Key 须为至少 12 位的可见 ASCII 字符。")
    return val

def komari_token(src, old, endpoint):
    if not src and old and komari_url(old.get("endpoint","")) == endpoint:
        token = old.get("token")
    else:
        token = komari_secret(src)
    require(isinstance(token, str) and re.fullmatch(r"[A-Za-z0-9._~-]{1,512}", token),
            "节点 Token 为空或格式异常，请只粘贴本机 Token。")
    return token

def komari_register(endpoint, key, name):
    # 每个 POST 都会创建新节点。不跟随跳转，不自动重试，不输出响应正文。
    import http.client
    from urllib.parse import urlsplit, urlencode
    require(endpoint != LOCAL_KOMARI, "本机回环地址仅支持手动节点 Token。")
    url = urlsplit(komari_url(endpoint))
    conn = http.client.HTTPSConnection(url.hostname, url.port, timeout=20)
    cache = BASE/"komari-registration.json"
    require(not os.path.lexists(cache), "存在未完成的注册，请先核实面板。")
    with contextlib.closing(conn):
        conn.connect()
        atomic(cache, json.dumps({"endpoint": endpoint}))
        try:
            conn.request("POST", "/api/clients/register?" + urlencode({"name": name}),
                         headers={"Authorization": "Bearer " + key, "Accept": "application/json"})
            response = conn.getresponse()
            if response.status in (401,403):
                cache.unlink()
                raise PermissionError()
            data = json.loads(response.read(65536)) if response.status == 200 else {}
            require(data.get("status") == "success", "注册失败")
            token = komari_token(None, {"endpoint":endpoint,"token":data["data"]["token"]}, endpoint)
            require(token != key, "面板返回了无效凭据。")
            atomic(cache, json.dumps(dict(endpoint=endpoint,token=token)))
        except PermissionError:
            if not cache.exists():
                raise RuntimeError("注册被拒绝，请检查面板是否启用自动发现以及 AD Key 是否正确。") from None
            raise RuntimeError("保存注册凭据失败，请核对面板中的节点和本机权限。") from None
        except Exception:
            raise RuntimeError("未能确认注册结果，已暂停重复注册。请先核对面板，若已有节点请使用其 Token 接入。") from None
    log("✓ 面板已分配独立节点 Token。")
    return token

def komari_state(unit=None):
    out = cmd("systemctl", "show", (unit or KUNIT).name, "--no-pager", "-p", "LoadState", "-p",
              "ActiveState", "-p", "UnitFileState", "-p", "FragmentPath", "-p", "DropInPaths")
    return dict(line.split("=", 1) for line in out.splitlines() if "=" in line)

def komari_paths():
    return (KDIR/"update.py", KUNIT.with_name("komari-update.service"),
            KUNIT.with_name("komari-update.timer"))

def komari_update_units():
    updater, svc, timer = komari_paths()
    return {svc: MARK + f"""[Unit]
Description=Check for stable Komari Agent updates
After=network-online.target
Wants=network-online.target
ConditionFileIsExecutable={KDIR}/agent

[Service]
Type=oneshot
ExecStart=/usr/bin/python3 -I -B {updater} komari-update
UMask=0077
NoNewPrivileges=yes
ProtectSystem=strict
ReadWritePaths={KDIR} {BASE}
ProtectHome=yes
PrivateTmp=yes
""", timer: MARK + """[Unit]
Description=Monthly Komari Agent update check

[Timer]
OnCalendar=*-*-01 04:00:00
RandomizedDelaySec=1h
Persistent=true

[Install]
WantedBy=timers.target
"""}

def komari_managed():
    st = komari_state()
    paths = (KDIR, KDIR/"agent", KUNIT, KCONF)
    managed = any(os.path.lexists(p) for p in paths)
    conflict = "发现不属于本脚本的 Komari 安装、服务覆盖项或残留文件，未覆盖。"
    require(not st.get("DropInPaths"), conflict)
    if managed:
        for path in paths:
            require(not path.is_symlink() and (path.is_dir() if path == KDIR else path.is_file())
                    and path.stat().st_uid == 0 and not path.stat().st_mode & 0o022, conflict)
        require(read(KUNIT) == komari_unit().strip() and not KCONF.stat().st_mode & 0o077
                and st.get("LoadState") == "loaded" and st.get("FragmentPath") == str(KUNIT)
                and st.get("UnitFileState") in ("enabled", "disabled"), conflict)
    else:
        require(st.get("LoadState") == "not-found" and not st.get("FragmentPath"), conflict)
    updater, svc, timer = komari_paths()
    for unit, expected in komari_update_units().items():
        info = komari_state(unit)
        require(not info.get("DropInPaths"), conflict)
        if os.path.lexists(unit):
            require(managed and not unit.is_symlink() and unit.is_file()
                    and unit.stat().st_uid == 0 and not unit.stat().st_mode & 0o022
                    and read(unit) == expected.strip() and info.get("FragmentPath") == str(unit)
                    and info.get("LoadState") == "loaded", conflict)
        else:
            require(info.get("LoadState") == "not-found" and not info.get("FragmentPath"), conflict)
        if unit == timer:
            st["timer_on"] = info.get("UnitFileState") == "enabled"
            st["timer_active"] = info.get("ActiveState") == "active"
    if os.path.lexists(updater):
        require(managed and updater.is_file() and not updater.is_symlink() and updater.stat().st_uid == 0
                and not updater.stat().st_mode & 0o022 and read(updater).startswith(KUPMARK), conflict)
    return st, managed

def komari_plan(args, preview=False):
    endpoint = komari_url(args.komari)
    st, managed = komari_managed()
    old = KCONF.read_text() if managed and not preview else None
    prior = json.loads(old) if old else {}
    if prior:
        prior["endpoint"] = komari_url(prior["endpoint"])
    if preview and managed and not args.komari_nic:
        dev = "沿用已保存的网卡"
    else:
        dev = komari_nic(args.komari_nic or prior.get("include_nics"))
    auto = args.komari_auto or args.komari_ad_key_file is not None
    require(not (auto and endpoint == LOCAL_KOMARI), "本机回环地址仅支持手动节点 Token。")
    field("Komari 面板", endpoint)
    field("统计网卡", dev + "，不增加入站规则")
    field("远程控制", "关闭 Web 终端和远程命令")
    field("Agent 目录", str(KDIR))
    field("注册方式", "自动发现，优先复用同面板 Token" if auto else "节点 Token")
    if auto:
        st["registration_name"] = registration_name(args)
        if preview or prior.get("endpoint") != endpoint:
            field("若首次注册", "Auto-" + st["registration_name"])
        if managed:
            field("已有节点", "复用同面板 Token 时保持原面板名称")
    field("定时更新", "每月 1 日 04:00–05:00（服务器本地时间），仅稳定版")
    if preview:
        return
    cache = BASE/"komari-registration.json"
    if os.path.lexists(cache):
        require(not cache.is_symlink() and cache.is_file() and cache.stat().st_uid == 0
                and not cache.stat().st_mode & 0o077, "注册缓存权限异常。")
        pending = json.loads(cache.read_text())
        require(pending.get("endpoint") == endpoint, "另一面板有未完成的注册，请先核对。")
        if not args.komari_token_file:
            require(pending.get("token"), f"上次注册结果未知。请核对面板，已有节点请用 --komari-token-file - 输入 Token。确认未注册才可移除 {cache} 重试。")
            prior = pending
    key = None
    if auto and prior.get("endpoint") != endpoint:
        log("提示：自动发现将新建节点。重装后若要接回旧节点，请改用 --komari-token-file - 输入原 Token。")
        key = komari_secret(args.komari_ad_key_file, ad=True)
        token = None
    else:
        token = komari_token(args.komari_token_file, prior, endpoint)
        if not args.komari_token_file:
            log("✓ 复用已保存的节点 Token，跳过注册。")
    settings = dict(endpoint=endpoint, token=token, include_nics=dev, disable_web_ssh=True,
                    disable_auto_update=True, ignore_unsafe_cert=False)
    st["cache"] = cache
    return st, old, settings, key

def komari_release():
    import urllib.request
    arch = cmd("dpkg", "--print-architecture")
    arch = {"i386":"386", "armhf":"arm"}.get(arch, arch)
    require(arch in ("amd64","arm64","386","arm","loong64"), "Komari 不支持当前架构。")
    name = "komari-agent-linux-" + arch
    with urllib.request.urlopen(f"https://api.github.com/repos/{KREPO}/releases/latest", timeout=20) as r:
        release = json.loads(r.read(2*MIB))
    tag = release["tag_name"]
    asset = next((a for a in release["assets"] if a["name"] == name), None)
    require(asset and re.fullmatch(r"[A-Za-z0-9._-]+", tag) and not release.get("prerelease")
            and re.fullmatch("sha256:[a-f0-9]{64}", asset.get("digest") or "")
            and 0 < asset["size"] <= 128*MIB, "官方稳定版缺少匹配的文件或 SHA-256，已停止安装。")
    return tag, f"https://github.com/{KREPO}/releases/download/{tag}/{name}", asset["size"], asset["digest"][7:]

def komari_matches(binary, size, digest):
    if binary.stat().st_size != size or not os.access(binary, os.X_OK):
        return False
    sha = hashlib.sha256()
    with binary.open("rb") as f:
        for block in iter(lambda: f.read(256*1024), b""):
            sha.update(block)
    return sha.hexdigest() == digest

def komari_download(path, url, size, digest):
    import urllib.request
    sha = hashlib.sha256()
    with urllib.request.urlopen(url, timeout=45) as response, path.open("xb") as out:
        require(response.geturl().startswith("https://"), "下载地址不安全。")
        while True:
            chunk = response.read(256*1024)
            if not chunk:
                break
            require(out.tell()+len(chunk) <= size, "Agent 文件长度异常。")
            sha.update(chunk)
            out.write(chunk)
        require(out.tell() == size and sha.hexdigest() == digest, "Agent 下载不完整或 SHA-256 校验失败。")
        out.flush()
        os.fsync(out.fileno())
    path.chmod(0o755)

def komari_asset(binary):
    log("正在查询 GitHub 官方稳定版 …")
    tag, url, size, digest = komari_release()
    field("官方版本", tag)
    if binary and komari_matches(binary, size, digest):
        log("✓ 当前版本已匹配，跳过下载。")
        return None
    require(shutil.disk_usage(KDIR if KDIR.exists() else KDIR.parent).free > size + 32*MIB,
            "Agent 下载空间不足，需额外保留 32 MiB。")
    return url, size, digest

def komari_running(restarted):
    if restarted:
        time.sleep(5)
    require(cmd("systemctl","is-active",KUNIT.name) == "active" and
            cmd("systemctl","is-enabled",KUNIT.name) == "enabled",
            "Agent 没有正常启动或未启用开机启动。")

def komari_monthly():
    # 定时任务只替换二进制，不读取 Token，不重新选网卡，也不启用已停用的服务。
    st, managed = komari_managed()
    require(managed, "找不到本脚本管理的 Agent。")
    if st.get("ActiveState") != "active" or st.get("UnitFileState") != "enabled":
        log("跳过未启用或未运行的 Agent。")
        return
    binary = KDIR/"agent"
    asset = komari_asset(binary)
    if not asset:
        return
    with tempfile.TemporaryDirectory(dir=KDIR) as tmp:
        new, backup = Path(tmp)/"new", Path(tmp)/"previous"
        komari_download(new, *asset)
        os.link(binary, backup)
        try:
            os.replace(new, binary)
            cmd("systemctl","restart",KUNIT.name)
            komari_running(True)
        except BaseException:
            os.replace(backup, binary)
            cmd("systemctl","restart",KUNIT.name)
            komari_running(True)
            log("已恢复更新前版本并重新启动。")
            raise
    log("✓ Agent 更新完成，本机检查通过。")

def komari_start(plan, update):
    global PHASE
    PHASE = "Komari Agent"
    st, old, settings, key = plan
    binary = KDIR/"agent"
    fresh = old is None
    was_running = st.get("ActiveState") == "active"
    was_enabled = st.get("UnitFileState") == "enabled"
    updater, svc, timer = komari_paths()
    log("\n[Komari Agent · 独立步骤]")
    release = komari_asset(None if fresh else binary) if fresh or update else None
    if fresh:
        KDIR.mkdir(mode=0o755)
    try:
        with tempfile.TemporaryDirectory(dir=KDIR) as tmp:
            new, backup = Path(tmp)/"agent", Path(tmp)/"previous"
            if release:
                log("正在下载并校验 Agent …")
                komari_download(new, *release)
                if not fresh:
                    os.link(binary, backup)
            if key:
                log("正在向面板注册本机 …")
                settings["token"] = komari_register(settings["endpoint"], key, st["registration_name"])
                field("新节点注册名", "Auto-" + st["registration_name"])
                key = None
            config = json.dumps(settings, indent=2) + "\n"
            helper = KUPMARK + SELF.read_text()
            files = {KCONF:config, KUNIT:komari_unit(), updater:helper, **komari_update_units()}
            prior = {p: p.read_text() if p.exists() else None for p in files}
            changed = [p for p in files if prior[p] != files[p]]
            restart = bool(release or KCONF in changed or not was_running)
            reload_units = any(p in changed for p in (KUNIT, svc, timer))
            try:
                if release:
                    os.replace(new, binary)
                for path in changed:
                    atomic(path, files[path], 0o600 if path in (KCONF,updater) else 0o644)
                if reload_units:
                    cmd("systemctl","daemon-reload")
                if not was_enabled:
                    cmd("systemctl","enable",KUNIT.name)
                if restart:
                    cmd("systemctl","restart" if was_running else "start",KUNIT.name)
                komari_running(restart)
                if not st["timer_on"]:
                    cmd("systemctl","enable",timer.name)
                if not st["timer_active"]:
                    cmd("systemctl","start",timer.name)
                require(cmd("systemctl","is-enabled",timer.name)=="enabled" and
                        cmd("systemctl","is-active",timer.name)=="active", "每月更新定时器启动失败。")
            except BaseException:
                log("注意：安装未完成，正在恢复本次 Agent 和定时器变更。")
                for unit, active, enabled in [(timer,st["timer_active"],st["timer_on"]),
                                               (KUNIT,was_running,was_enabled)]:
                    if not active:
                        cmd("systemctl","stop",unit.name,optional=True)
                    if not enabled:
                        cmd("systemctl","disable",unit.name,optional=True)
                if fresh:
                    binary.unlink(missing_ok=True)
                elif backup.exists():
                    os.replace(backup, binary)
                for path in reversed(changed):
                    if prior[path] is None:
                        path.unlink(missing_ok=True)
                    else:
                        atomic(path, prior[path], 0o600 if path in (KCONF,updater) else 0o644)
                if reload_units:
                    cmd("systemctl","daemon-reload")
                if was_running and restart:
                    cmd("systemctl","restart",KUNIT.name)
                raise
    finally:
        if fresh:
            with contextlib.suppress(OSError):
                KDIR.rmdir()
    st["cache"].unlink(missing_ok=True)
    log("✓ Komari Agent 本机运行正常，已启用开机启动和每月更新。")
    log("提示：请在 Komari 面板查看节点在线状态和流量。")


def apply_config(args,conn,key=None):
    global PHASE
    require(not read(PENDING), "存在未恢复的初始化，请先运行 rollback。")
    require(not reboot_pending(), "系统已有重启或关机计划，暂不修改配置。")
    apt_preflight(args)
    installing_ufw = not shutil.which("ufw")
    require(current_zone(), "无法读取系统时区，请先检查 timedatectl 和 systemd-timedated。")
    ensure_swap()
    if args.docker:
        ensure_docker(getattr(args, "role", None) == "manager")
    if args.node:
        deploy_node(key)
    if args.defer_rtt:
        args.rtt=wait_rtt(args)
        field("实际采用 RTT", f"{args.rtt} ms" if args.rtt else "无，保留 TCP 缓冲区上限")
    if args.docker or args.defer_rtt:
        require(not reboot_pending(),"系统已有重启或关机计划，停止后续操作。")
        if args.docker:
            apt_preflight(args)
    active=ufw_prepare()
    d=start(args,conn,active,args.rules)
    q = {}
    try:
        if installing_ufw:
            apt_preflight(args)
        maintenance(args)
        PHASE="最终检查"
        check_access(conn)
        verify_echo(args.echo_targets, "系统维护后")
        final_summary(conn,args)
        # 即使重复运行没有生成备份，仍需验证实际值和持久化配置。
        verify_echo(args.echo_targets, "最终检查", repair=False)
        if args.echo_targets:
            require(ufw_echo_patch(args.echo_targets) is None,
                    f"最终检查发现 {UFW_SYSCTL} 又出现 Ping 配置冲突。")
            persisted = read(TCP).splitlines()
            for k, want in args.echo_targets.items():
                require(f"{k} = {want}" in persisted, f"最终检查发现 {TCP} 中 {k} 未正确保存。")
        if d:
            planned=state(d)
            for k,want in planned.get("target",{}).items():
                if k in args.echo_targets:
                    continue  # 已在上面严格复核，包含开始时就符合目标的参数。
                actual = netval(k)
                require(actual==want, f"最终检查发现 {k} 期望 {want}，实际 {actual}。")
            q=planned.get("fq",{})
            if q.get("manage"):
                require(netval(QD) == "fq" and f"{QD} = fq" in read(TCP).splitlines(),
                        "最终检查发现系统默认队列或持久化配置已发生变化。")
            if q.get("changes"):
                tree=read_tree(q["dev"])
                require(all(tree.get(slot,[None])[0]=="fq" for slot in q["changes"]),
                        "最终检查发现出口网卡队列发生变化。")
        if args.node:
            node_ready()
        if getattr(args, "role", None) == "manager":
            field("Docker Engine", local_docker("version", "--format", "{{.Server.Version}}"))
            field("Docker Compose", local_docker("compose", "version", "--short"))
        host_settings(args)
    except BaseException:
        if d:
            recover(d)
        raise
    PHASE="清理临时备份"
    if d:
        finish_snapshot(d)
        log("✓ 最终检查通过，已删除本次临时备份。")
    else:
        log("✓ 最终检查通过，本次无需临时备份。")
    if q.get("changes"):
        clear_queue_marker()
    if getattr(args, "komari", None):
        log("✓ 服务器基础配置已生效。接下来独立安装探针，失败时保留基础配置。")
        komari_start(args.komari_plan, update=False)
    log(f"初始化完成，耗时 {time.monotonic()-STARTED:.1f} 秒。")
    finish_reboot(args, q)

HELP_DETAILS = """主机与状态
    · 默认将宿主机设为 UTC。自定义示例  --timezone Asia/Shanghai。重跑时请保留自定义参数。
    · 预览、执行后和 status 显示 UTC 与北京时间。仅检查时钟同步，不切换时间源。
    · 主机名示例  --hostname HK-EDGE-01  适用于 setup、check 和 apply。系统名转为小写。
    · 首次自动发现时，面板按输入大小写显示 Auto-HK-EDGE-01。复用 Token 不改面板名。
    · 省略 --hostname 保留系统名。单独运行 komari 时自动发现使用当前主机名。
    · 重装系统后同名不会复用旧节点。要接回旧节点，用 --komari-token-file - 输入原 Token。
    · status 只查本机，默认根据 UFW 实际放行规则检查监听。可传和 apply 相同的端口参数核对目标。
    · 默认核对 SSH 限频。如使用自定义 SSH 策略，status 可加 --no-limit-ssh。
    · 检查本机监听和 UFW，未部署业务仅提醒。公网连通性以外部实测为准。

网络
    · 自动分配的 mq 0: 只设置系统默认 fq，保留现有子队列，重启后请用 status 核对。
    · 保留自定义队列和限速策略。单队列回滚后会核对网卡和队列参数再重试。
    · 通过本机路由表识别出口网卡。带宽单位为 Mbps。

管理服务器（--role manager）
    · 首次安装使用 Docker 官方 APT 源，已有 Docker 直接复用。跳过带宽、RTT 和 Node 部署。
    · 新装且无 daemon.json 时设置日志轮转，每个容器最多 3 个文件，每个 10 MiB。
    · 只准备运行环境，不部署业务面板。已发布的容器端口可能绕过 UFW，请核对映射。

延迟来源（普通服务器和节点机）
    默认         采集 5 轮 TCP 443 连接，无有效样本才 Ping 223.5.5.5。
    --rtt tcp    仅采集指定业务端口，适合直连且不希望主动探测的机器。
    --rtt ping   直接 Ping 5 次，按有效回复的中位数估算 RTT。
    --rtt 50     使用指定的整数毫秒数（1 至 2000），不探测。

    · --ping-target 可填 IPv4、IPv6 或域名。域名优先 IPv4，5 次测量使用同一个地址。
    · 经过中转时，TCP 只反映上一跳。Ping 只反映到指定目标的路径。
    · 自动回退要求至少 3 个有效回复且中位数不低于 10 ms。
    · 显式选择 ping 时会提示低延迟或样本不足，仍采用有效结果。
    · 无可用 RTT 时保留 TCP 缓冲区上限。--no-ping 只控制入站应答。

登录与防火墙
    · setup、check 和 apply 均显示防火墙变更对比。按 UFW 规则统计，范围算一项，SSH 放行改限频算调整。
    · UFW 使用当前 SSH 端口，已有规则可能放行其他端口。
    · TCP 回车按服务器用途取默认值，UDP 回车不新增。输入 none 不新增对应协议的公网放行，保留已有规则。
    · 例如 --tcp 443,8443,8000-8010 --udp none。范围包含当前 SSH 端口时会单独排除该 TCP 端口。
    · 用 --allow-from 8443/tcp=203.0.113.5 限制访问，可重复。该端口不能同时出现在公网列表。
    · 若只允许特定来源访问 443，请显式指定 --tcp none --allow-from 443/tcp=203.0.113.5。
    · 同步 UFW 中冲突的 Ping 开关，保留 ICMP 错误报文。

Swap 与维护
    · 按实际 Swap 类型设置 swappiness，系统已有可用 Swap 时不重复创建。
    · 无 Swap 时在 ext4 / XFS 根分区创建 /swapfile，由 swapfile.swap 开机启用。
    · 内存不超过 2 GiB 时建 1 GiB，否则优先建 2 GiB。
    · 磁盘至少预留 2 GiB 和总容量 10% 中的较大值。无法建 1 GiB 时停止。
    · 软件维护前检查 dpkg、根分区和独立 /var（至少 1 GiB）、独立 /boot（至少 150 MiB）。
    · 可用 inode 需至少 1%。APT 下载超时 15 秒，临时下载失败最多重试 3 次。
    · 默认升级软件、启用安全更新、清理无用依赖和 APT 下载缓存。升级可能重启服务。
    · journald 片段 90-log-limits.conf 设置磁盘 100 MiB、内存 30 MiB、保留 7 天。
    · 只检查时间同步，不更换时间源。不会清理 Docker 镜像或更新已有 Node 镜像。

配置文件（按需创建）
    · 新建 Node 项目使用 /opt/remnanode/docker-compose.yml 和 .env（权限 600）。
    · SSH 的 00-00-root-login.conf 优先设置 root 登录策略，禁止密码，允许密钥。
    · 99-zz-network-tuning.conf 保存 TCP、队列、Ping 和 swappiness 等参数。
    · tcp-congestion.conf 指定开机加载的模块，如 tcp_bbr、sch_fq。
    · 自动更新使用独立的 zzzz-periodic-upgrades 片段，保留现有软件源。
    · 启用自动更新时会解除 apt-daily 和 apt-daily-upgrade 定时器及服务的屏蔽。
    · --no-security-updates 只跳过自动更新配置，不改变 APT 任务的屏蔽状态。

Komari Agent（可选）
    · 仅支持 HTTPS 根地址，允许非标准端口。探针不新增入站端口。
    · check --komari URL 只预览探针配置，不读 Token、不下载、不连接面板。
    · --komari-auto 首次输入自动发现密钥。--komari-ad-key-file 路径也可单独启用自动发现。
    · 注册名为 Auto-主机名。仅首次注册用 AD Key，脚本不会保存它，也不会删除用户的输入文件。
    · 已有同地址 Token 时跳过自动注册。可用 --komari-token-file - 手动指定或更换 Token。
    · 两种密钥文件均须为 root 私有，建议权限 0600。用 - 从标准输入读取。
    · /opt/komari/ 存放 agent、config.json（root 0600）和定时更新脚本 update.py。
    · 每月 1 日 04:00–05:00（系统本地时间）由 komari-update.timer 检查稳定版，错过会补跑。
    · 禁用远程控制和内置自更新。更新仅重启 Agent，启动检查失败会尝试切回旧版。
    · 需要访问 GitHub API 和 Releases。失败不回滚已完成的基础初始化，不安排重启。
    · 手工安装的同名服务不会被接管。仅检查本机服务，是否上报成功以面板为准。

重启
    · setup 或 apply 成功后，存在 /run/reboot-required 时安排重启。
    · 本次默认队列改为 fq 后，同一出口网卡仍有待切换的系统多队列时也会安排重启。
    · 两种原因共用一个 maintenance-reboot.timer。默认值已是 fq 时不会因队列重复重启。
    · 60 秒后重启，SSH 和节点会断开。--no-reboot 可跳过本次重启。
    · 如需取消倒计时，请在重启前执行
      systemctl stop maintenance-reboot.timer

异常恢复
    · 进度只在终端显示。/var/lib/system-maintenance/ 保存运行状态和临时备份。
    · 成功后删除本次备份，目录和并发锁文件保留。
    · 主机名与日志配置在最终复核后写入，写入失败时单独尝试恢复。
    · 失败时尝试恢复网络、SSH 和 UFW。保留 Swap、Docker、Node、软件和已加载模块。
    · 只有中断或自动恢复失败且仍有备份时，才可执行以下命令
      python3 server-setup.py rollback
"""

def parser():
    p = argparse.ArgumentParser(
        usage="%(prog)s [setup | check | status | apply | rollback | komari URL] [选项]",
        description=__doc__, epilog=HELP_DETAILS, formatter_class=argparse.RawDescriptionHelpFormatter,
        add_help=False)
    p._positionals.title = "操作"
    p.add_argument("action", choices=["setup", "check", "status", "apply", "rollback", "komari"], nargs="?",
                   default="check", help="默认 check。setup 交互配置，status 查看现状，apply 执行初始化，rollback 恢复未完成的变更")
    p.add_argument("agent_url", metavar="URL", nargs="?", help="仅 komari 操作使用，指定面板 HTTPS 地址")
    p._optionals.title = "帮助"
    p.add_argument("-h", "--help", action="help", help="显示使用说明并退出")

    host = p.add_argument_group("服务器用途、名称与时区")
    host.add_argument("--timezone", type=timezone_arg, metavar="时区", help="宿主机 IANA 时区，默认 UTC。例如 Asia/Shanghai")
    host.add_argument("--role", choices=ROLES, help="general 普通服务器，node 节点机，manager 管理服务器。用于 setup、check 和 apply")
    host.add_argument("--hostname", type=hostname_arg, metavar="名称", help="设置系统主机名，并用于 Komari 首次自动发现")
    net = p.add_argument_group("带宽与内存")
    net.add_argument("--mbps", type=bandwidth, default=None, metavar="Mbps", help="套餐带宽，默认 500")
    net.add_argument("--rtt", type=parse_rtt, metavar="模式或毫秒", help="auto（默认）、tcp、ping 或整数毫秒数")
    net.add_argument("--swappiness", type=int, choices=range(201), metavar="0..200",
                     help="覆盖根据 Swap 类型计算的建议值")
    net.add_argument("--fix-buffers", action="store_true", help="修正旧模板中 16 MiB 的 TCP 初始值")

    net.add_argument("--ping-target",type=host_or_ip,metavar="IP或域名",
                     help="指定 Ping 目标，默认 223.5.5.5。单独指定时直接 Ping，配合 --rtt auto 时用于回退")
    net.add_argument("--rtt-port",type=int,metavar="端口",help="采样业务 TCP 端口，默认 443，不修改 UFW 列表")
    net.add_argument("--wait-traffic",type=int,metavar="秒",help="采样前等待 0–3600 秒，部署 Node 默认 300，其余默认 0")
    node=p.add_argument_group("Docker 与 Remnawave Node")
    node.add_argument("--docker",action=argparse.BooleanOptionalAction,help="准备本机 Docker Engine 与 Compose")
    node.add_argument("--node",action=argparse.BooleanOptionalAction,help="部署或复用 Node，包含 Docker，管理端口 2222/TCP")
    node.add_argument("--node-key-file",metavar="文件",help="首次部署时读取 root 私有密钥文件，- 表示标准输入，隐含 --node")

    fw = p.add_argument_group("SSH 与防火墙")
    fw.add_argument("--tcp", type=parse_ports, metavar="端口", help="公网 TCP，普通 443，节点 443、2222，管理 80、443。none 不新增，支持 443,8000-8010")
    fw.add_argument("--udp", type=parse_ports, metavar="端口", help="公网 UDP，默认 none 不新增，支持 443,5000-5010")
    fw.add_argument("--allow-from", type=parse_restricted, action="append", default=[], metavar="端口/协议=IP或网段",
                    help="仅向指定来源放行，可重复。例如 8443/tcp=203.0.113.5")
    fw.add_argument("--limit-ssh", action=argparse.BooleanOptionalAction, default=True,
                    help="对 SSH 端口限频，默认开启")
    ping = fw.add_mutually_exclusive_group()
    ping.add_argument("--no-ping", dest="no_ping", action="store_true", help="关闭 Ping 应答（默认）")
    ping.add_argument("--allow-ping", dest="no_ping", action="store_false", help="恢复 Ping 应答")
    p.set_defaults(no_ping=True)

    agent = p.add_argument_group("Komari Agent（采集端）")
    agent.add_argument("--komari", metavar="URL", help="预览或初始化时一并接入此 HTTPS 面板")
    auth = agent.add_mutually_exclusive_group()
    agent.add_argument("--komari-auto", action="store_true", help="通过面板 AD Key 自动注册新节点")
    auth.add_argument("--komari-ad-key-file", metavar="文件", help="读取 root 私有 AD Key 文件并自动注册，- 表示标准输入")
    auth.add_argument("--komari-token-file", metavar="文件", help="读取 root 私有 Token 文件，- 表示标准输入")
    agent.add_argument("--komari-nic", metavar="网卡", help="只统计指定网卡，默认使用出口网卡")

    upkeep = p.add_argument_group("系统维护与重启", "跳过某项只影响本次执行，保留已启用的策略。")
    for opt,desc in (("--upgrade", "升级系统软件包"),
                     ("--security-updates", "配置自动安全更新"),
                     ("--cleanup", "自动清理无用依赖和 APT 下载缓存")):
        upkeep.add_argument(opt, action=argparse.BooleanOptionalAction, default=True,
                            help=desc + "（默认开启）")
    upkeep.add_argument("--no-reboot", action="store_true", help="本次不安排重启")
    return p

def main():
    global PHASE
    p = parser()
    os.environ.update(PATH="/usr/sbin:/usr/bin:/sbin:/bin", LC_ALL="C", DEBIAN_FRONTEND="noninteractive")
    os.umask(0o022)
    if SELF == komari_paths()[0] and sys.argv[1:] != ["komari-update"]:
        raise RuntimeError("该副本仅供定时器更新 Agent，请使用原初始化脚本。")
    if sys.argv[1:] == ["komari-update"]:
        PHASE = "Komari 每月更新"
        require(sys.platform == "linux" and os.geteuid() == 0 and SELF == komari_paths()[0]
                and BASE.is_dir() and not BASE.is_symlink() and BASE.stat().st_uid == 0
                and not BASE.stat().st_mode & 0o077, "定时更新环境异常。")
        with lock():
            require(not read(PENDING) and not reboot_pending(), "存在未完成的初始化或重启计划，暂不更新。")
            komari_monthly()
        return
    args = p.parse_args()
    require(sys.platform == "linux" and os.geteuid() == 0, "请在 Linux 服务器上用 root 运行。")
    args.guided = args.action == "setup"
    if args.action in ("setup", "apply", "check"):
        if args.timezone is None:
            args.timezone = "UTC"
    elif args.timezone is not None:
        p.error("--timezone 仅用于 setup、check 或 apply。")
    if args.action not in ("setup","apply","check") and any(x is not None for x in
            (args.role,args.docker,args.node,args.node_key_file,args.wait_traffic,args.rtt_port,args.ping_target)):
        p.error("服务器用途、Docker、Node 和采样参数仅用于 setup、check 或 apply。")
    if args.node_key_file is not None:
        if not args.node_key_file or args.node is False:
            p.error("--node-key-file 需有效路径且不能与 --no-node 同用。")
        if args.node_key_file=="-" and "-" in (args.komari_token_file,args.komari_ad_key_file):
            p.error("请只让一种凭据使用标准输入，另一种使用私有文件。")
        args.node=True
    configure_role(args, p)
    if args.node:
        if args.docker is False:
            p.error("--node 需要 Docker，不能与 --no-docker 同用。")
        args.docker=True
    if args.wait_traffic is not None and not 0<=args.wait_traffic<=3600:
        p.error("--wait-traffic 范围为 0–3600 秒。")
    if args.rtt_port is None:
        args.rtt_port=443
    if not 1<=args.rtt_port<=65535:
        p.error("--rtt-port 范围为 1–65535。")
    if args.ping_target:
        if args.rtt is None:
            args.rtt="ping"
        elif args.rtt not in ("auto","ping"):
            p.error("--ping-target 只能配合 --rtt ping 或 --rtt auto 使用。")
    args.detected_node=False
    if args.action in ("setup","apply","check") and args.node is None and args.tcp is None and docker_active():
        try:
            args.detected_node=node_state()=="running"
        except RuntimeError:
            log("未能确认本机 Node 状态，按普通主机预览端口。")
        if args.detected_node:
            log("检测到本机 remnanode 正在运行，管理端口为 2222/TCP。")
    specified_ports = args.tcp is not None or args.udp is not None or bool(args.allow_from)
    if specified_ports and args.action in ("komari","rollback"):
        p.error("端口参数仅用于 setup、check、apply 或 status。")
    if args.guided:
        PHASE = "交互配置"
        if args.agent_url:
            p.error("setup 请用 --komari 指定面板地址。")
        setup_questions(args, connection())
        args.action = "apply"
    if args.mbps is None:
        args.mbps = 500
    if args.hostname and args.action not in ("check","apply"):
        p.error("--hostname 仅用于 setup、check 或 apply。")
    if args.action == "status":
        PHASE = "只读状态检查"
        if args.agent_url or args.komari or args.komari_auto or any(v is not None for v in
                (args.komari_ad_key_file, args.komari_token_file, args.komari_nic)):
            p.error("status 只检查本机，不接收探针配置。")
        result = system_status(args if specified_ports else None, args.limit_ssh)
        if result:
            raise SystemExit(result)
        return
    if args.komari_auto and args.komari_token_file is not None:
        p.error("自动注册和手动指定节点 Token 不能同时使用。")
    if args.action == "komari":
        if not args.agent_url or args.komari:
            p.error("单独接入请使用 komari https://面板域名[:端口]")
        args.komari = args.agent_url
    elif args.agent_url:
        p.error("只有 komari 操作可以直接指定 URL。check 或 apply 请使用 --komari URL。")
    if args.komari is not None:
        if args.action == "rollback":
            p.error("rollback 不能同时配置探针。")
        args.komari = komari_url(args.komari)
    elif args.komari_token_file is not None or args.komari_nic is not None or args.komari_auto or args.komari_ad_key_file is not None:
        p.error("请指定 Komari 面板地址。")
    if args.action == "rollback":
        require(BASE.is_dir() and not BASE.is_symlink() and BASE.stat().st_uid == 0 and not BASE.stat().st_mode & 0o077, "没有可安全恢复的临时备份目录。")
        with lock():
            token = read(PENDING)
            require(token, "没有待恢复的变更。已成功的初始化不会保留备份。")
            d = txdir(token)
            require(d.is_dir() and not d.is_symlink(), "临时备份目录异常。")
            restore(d)
        return
    if args.action != "komari":
        conn = connection()
        args.node_default = args.node or (args.node is None and args.detected_node)
        if args.wait_traffic is None:
            args.wait_traffic=300 if args.node else 0
        require(not (args.node and conn and conn[3]==NODE_PORT),"SSH 正在使用 2222，无法部署 Node。")
        args.rules = port_plan(args, conn[3] if conn else None)
        require(1 <= args.mbps <= 100000, "带宽超出范围。")
    if args.action in ("apply", "komari"):
        BASE.mkdir(exist_ok=True, mode=0o700)
        require(not BASE.is_symlink() and BASE.stat().st_uid == 0 and BASE.stat().st_mode & 0o077 == 0,
                "备份目录权限不安全。")
    if args.action == "komari":
        PHASE = "Komari Agent"
        require(Path("/run/systemd/system").is_dir(), "需要运行 systemd 的 Linux 主机。")
        require(SELF.is_file() and SELF.stat().st_uid == 0 and not SELF.stat().st_mode & 0o022,
                "请将脚本放到 /root 并确保归 root 所有，且其他用户不可写。")
        log("[仅配置 Komari Agent · 不修改 SSH、UFW 或内核，不安排重启]")
        with lock():
            require(not read(PENDING), "存在未恢复的初始化，请先核实备份。")
            require(not reboot_pending(), "系统已有重启或关机计划，暂不安装。")
            komari_start(komari_plan(args), update=True)
        return
    if args.action == "apply":
        step(1, "检测主机并预览变更")
        field("完成后重启","本次跳过" if args.no_reboot else REBOOT_PREVIEW)
    else:
        log("[只读检查 · 不修改系统]")
    if args.role:
        field("服务器用途", ROLES[args.role])
    if args.role == "manager":
        field("Docker 安装", "复用现有安装，新装使用 Docker 官方 APT 源")
        field("容器日志", "仅新装且无 daemon.json 时设置 json-file，每个容器 10 MiB × 3")
        log("提示：Docker 发布的端口可能绕过 UFW。请仅公开必要的反向代理端口。")
        log("Docker、APT 源和 Swap 在后续网络回滚时会保留。")
    if args.docker:
        field("Docker / Compose","缺少时安装，启用 Docker 服务和开机启动")
    if args.node:
        field("Remnawave Node","复用或创建，host 网络，NET_ADMIN，2222/TCP")
        log("提示：安装的 Docker、Node 和 Swap 在后续失败时会保留。")
    mode="skip" if args.role=="manager" else args.rtt
    if mode in (None,"auto","tcp") and (args.rtt_port==(conn[3] if conn else None)
            or (args.node_default and args.rtt_port==NODE_PORT)):
        require(mode!="tcp","采样端口与 SSH 或 Node 管理端口重叠，请更换 --rtt-port。")
        log("采样端口与管理端口重叠，自动模式改用 Ping。")
        mode="ping"
    args.rtt_mode=mode
    args.defer_rtt=(args.action=="apply" and mode in (None,"auto","tcp")
                    and bool(args.docker or args.wait_traffic))
    if mode == "skip":
        args.rtt = None
    elif args.defer_rtt:
        field("业务 RTT",f"TCP {args.rtt_port}，最多等待 {args.wait_traffic} 秒后采样")
        args.rtt=None
    else:
        args.rtt=select_rtt(mode,args.rtt_port,target=args.ping_target or PING_TARGET)
    describe(conn, args.mbps, args.rtt, args)
    field("软件维护"," / ".join(label for label, enabled in [
        ("单次升级",args.upgrade),("自动安全更新",args.security_updates),("清理无用依赖和 APT 缓存",args.cleanup)] if enabled) or "跳过")
    if args.action == "check":
        if args.komari:
            komari_plan(args, preview=True)
        log("✓ 只读预览完成，尚未修改系统。执行时会重新核对防火墙计划。")
        return
    require(Path("/run/systemd/system").is_dir() and
            re.search(r'(?m)^ID=["\x27]?(debian|ubuntu)["\x27]?$', read(Path("/etc/os-release"))),
            "仅支持使用 systemd 的 Debian/Ubuntu 服务器。")
    require(SELF.is_file() and SELF.stat().st_uid == 0 and not SELF.stat().st_mode & 0o022,
            "请将脚本放到 /root 并确保归 root 所有，且其他用户不可写。")
    step(2, "核对 SSH 密钥与监听端口")
    require(conn, "请用 root 密钥直接 SSH 登录，未检测到当前 SSH 端口。")
    preflight(conn)
    log(f"✓ SSH 正在监听 {conn[3]}/TCP，root 公钥登录和配置语法检查通过。")
    with lock():
        key=None
        if args.node:
            PHASE="核对 Node 配置"
            key=prepare_node(args)
        if args.komari:
            PHASE = "检查 Komari 配置"
            log("\n[准备 Komari · 通过基础检查后才会安装]")
            args.komari_plan = komari_plan(args)
        if args.guided:
            PHASE = "确认初始化"
            log("\n[最后确认]")
            field("主机名", args.hostname.lower() if args.hostname else os.uname().nodename)
            field("目标时区", args.timezone)
            if args.role:
                field("服务器用途", ROLES[args.role])
            if args.role != "manager":
                field("带宽", f"{args.mbps} Mbps")
            field("SSH", f"{conn[3]}/TCP，禁止 root 密码登录" + ("，限制新连接频率" if args.limit_ssh else ""))
            if getattr(args,"ufw_preview",None):
                field("UFW 规则", args.ufw_preview.summary())
            print_ports(args.rules)
            field("Docker / Compose","安装或复用" if args.docker else "跳过")
            field("Remnawave Node","部署或复用（2222/TCP）" if args.node else "跳过")
            field("Komari Agent", args.komari or "跳过")
            field("自动重启", "本次跳过" if args.no_reboot else REBOOT_PREVIEW)
            if not ask("确认执行初始化？[Y/n]", True, yes_no):
                log("已取消，未应用配置，未安排重启。")
                return
        apply_config(args,conn,key)

if __name__ == "__main__":
    try:
        main()
    except (Exception, KeyboardInterrupt) as e:
        log("已停止 · " + PHASE)
        field("原因", str(e) or "用户中断")
        if PHASE in ("检测主机并预览变更", "核对 SSH 密钥与监听端口", "检查 Komari 配置"):
            log("本次尚未修改 Swap、SSH、防火墙或内核参数，也未安排重启。")
        elif PHASE in ("Docker 与 Compose","部署 Remnawave Node","等待业务流量与测量 RTT"):
            log("已安装的组件和 Swap 会保留。尚未应用本次 SSH、UFW 或网络调优，未安排重启。")
        elif PHASE == "Komari Agent":
            log("本次没有安排重启。可使用 komari 命令单独重试，无需重跑初始化。")
        elif PHASE == "初始化后重启":
            log("配置已经生效。请核对重启定时器状态，避免重复安排。")
        elif PHASE in ("最终检查","系统更新与软件包清理","设置主机名、系统日志与时区","检查软件包与磁盘空间"):
            log("本次未安排重启。已安装的软件包和已启用的 Swap 会保留。")
        if PENDING.is_file():
            log("配置未完成，请保留原连接，必要时执行 rollback。")
        sys.exit(1)
