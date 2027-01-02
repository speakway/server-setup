#!/usr/bin/env bash
# 默认启动 check。校验通过后才替换本地副本，保留终端供交互输入。
set -euo pipefail

main() {
    if (( EUID != 0 )); then
        echo "请用 root 密钥直接登录服务器后执行。" >&2
        return 1
    fi
    local tool
    for tool in curl python3 sha256sum mktemp mv; do
        if ! command -v "$tool" >/dev/null; then
            echo "缺少 $tool，请先安装。" >&2
            return 1
        fi
    done
    if (( $# == 0 )); then
        set -- check
    fi
    local sha='2844f2eaf89e54bd59fbb98e8ebbd0fe93f785ef576208961573ef0d3438c00e'
    local url='https://raw.githubusercontent.com/speakway/server-setup/main/server-deploy.py'
    local path='/root/server-deploy.py'
    tmp=$(mktemp "$path.XXXXXXXX")
    trap 'rm -f -- "$tmp"' EXIT
    echo "正在下载 Server Deploy 0.1.0-rc.1 …"
    curl -q -fsSL --proto '=https' --proto-redir '=https' --connect-timeout 10 \
        --max-time 60 --retry 2 -o "$tmp" "$url?sha256=$sha"
    if ! printf '%s  %s\n' "$sha" "$tmp" | sha256sum -c --status -; then
        echo "脚本校验失败，已停止。原文件未替换，请稍后重试。" >&2
        return 1
    fi
    mv -fT -- "$tmp" "$path"
    trap - EXIT
    echo "✓ 校验通过，已保存到 $path"
    exec python3 "$path" "$@"
}

main "$@"
