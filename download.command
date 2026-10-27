#!/bin/bash
# User-invoked downloader only: never quits, installs, signs, or launches WeChat.
set -euo pipefail
umask 077
HERE="$(cd "$(dirname "$0")" && pwd)"
readonly REPO='haleihuixingzhuangdiqiu/wechat-ai-export'
readonly TAG='v4.1.13-ai.20261027'
readonly ASSET='WeChat-AI-4.1.13-arm64-macOS26.dmg'
fail() { printf '%s\n' "$*" >&2; exit 1; }
for tool in gh plutil shasum hdiutil open pgrep sw_vers uname; do
    command -v "$tool" >/dev/null 2>&1 || fail "缺少本地工具：$tool。请先按该工具的官方方式安装。"
done
[[ "$(uname -s)" == Darwin && "$(uname -m)" == arm64 ]] || fail '此版本仅支持 Apple Silicon Mac。'
OS_VERSION="$(sw_vers -productVersion)"
[[ "${OS_VERSION%%.*}" =~ ^[0-9]+$ ]] || fail '无法确认 macOS 版本。'
(( ${OS_VERSION%%.*} >= 26 )) || fail '此预构建版本要求 macOS 26 或更新版本。'
if pgrep -x WeChat >/dev/null 2>&1; then
    fail '微信正在运行。请自行正常退出微信后重新运行；此脚本不会退出或替换应用。'
else
    process_status=$?
    [[ "$process_status" == 1 ]] || fail '无法安全确认微信是否已退出，已停止。'
fi
[[ -f "$HERE/release.json" && ! -L "$HERE/release.json" ]] || fail '缺少固定版本的本地 release.json。'
field() { plutil -extract "$1" raw -o - "$HERE/release.json"; }
[[ "$(field repository)" == "$REPO" && "$(field tag)" == "$TAG" && "$(field asset.name)" == "$ASSET" ]] || fail '本地清单与脚本的固定版本不一致。'
EXPECTED_SHA="$(field asset.sha256)"
EXPECTED_BYTES="$(field asset.bytes)"
[[ "$EXPECTED_SHA" =~ ^[a-f0-9]{64}$ ]] || fail '本地清单没有经过核验的 DMG SHA-256，已停止。'
[[ "$EXPECTED_BYTES" =~ ^[0-9]+$ && ${#EXPECTED_BYTES} -le 10 ]] || fail '本地清单没有有效的 DMG 大小。'
(( EXPECTED_BYTES > 0 && EXPECTED_BYTES < 2147483648 )) || fail 'DMG 大小超出此版本的允许范围。'
gh auth status --hostname github.com >/dev/null 2>&1 || fail 'GitHub CLI 尚未授权访问私有仓库。请先自行运行 gh auth login。'
mkdir -p "$HOME/Downloads"
OWNED="$(mktemp -d "$HOME/Downloads/WeChat-AI-4.1.13.XXXXXX")"
MOUNT="$OWNED/mount"
SUCCESS=0
ATTACH_ATTEMPTED=0
cleanup() {
    local status=$?
    trap - EXIT INT TERM
    if [[ "$SUCCESS" == 0 ]]; then
        if [[ "$ATTACH_ATTEMPTED" == 1 ]]; then
            if ! hdiutil detach "$MOUNT" >/dev/null 2>&1; then
                # An empty unmounted directory is safe to remove. Otherwise retain
                # the owned directory; never recurse into an unresolved mount.
                if ! rmdir "$MOUNT" 2>/dev/null; then
                    printf '未能确认镜像已卸载，保留本次目录：%s\n' "$OWNED" >&2
                    exit "$status"
                fi
            fi
        fi
        rm -rf "$OWNED"
    fi
    exit "$status"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
gh release download "$TAG" --repo "$REPO" --pattern "$ASSET" --dir "$OWNED"
IMAGE="$OWNED/$ASSET"
[[ -f "$IMAGE" && ! -L "$IMAGE" ]] || fail '下载未生成预期的普通 DMG 文件。'
ACTUAL_SHA="$(shasum -a 256 "$IMAGE")"
[[ "${ACTUAL_SHA%% *}" == "$EXPECTED_SHA" ]] || fail 'DMG SHA-256 不匹配，已停止。'
ACTUAL_BYTES="$(wc -c < "$IMAGE")"
[[ "$ACTUAL_BYTES" -eq "$EXPECTED_BYTES" ]] || fail 'DMG 大小不匹配，已停止。'
hdiutil verify "$IMAGE"
mkdir "$MOUNT"
ATTACH_ATTEMPTED=1
hdiutil attach "$IMAGE" -readonly -nobrowse -mountpoint "$MOUNT" -plist > "$OWNED/attach.plist"
open "$MOUNT"
SUCCESS=1
printf '镜像已校验并只读挂载。请手动将 WeChat.app 拖到 Applications；脚本不会安装或启动微信。\n下载保存在：%s\n使用后可在 Finder 推出该镜像。\n' "$OWNED"
