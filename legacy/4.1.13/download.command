#!/bin/bash
# User-invoked downloader only: never quits, installs, signs, or launches WeChat.
set -euo pipefail
umask 077
HERE="$(cd "$(dirname "$0")" && pwd)"
readonly REPO='haleihuixingzhuangdiqiu/wechat-ai-export'
readonly TAG='v4.1.13-ai.20261027'
readonly ASSET='WeChat-AI-4.1.13-arm64-macOS26.dmg'
fail() { printf '%s\n' "$*" >&2; exit 1; }
for tool in gh plutil shasum hdiutil open pgrep sw_vers uname cat wc; do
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
field() { plutil -extract "$1" raw -expect "${2:-string}" -o - "$HERE/release.json"; }
[[ "$(field repository)" == "$REPO" && "$(field tag)" == "$TAG" && "$(field asset.name)" == "$ASSET" ]] || fail '本地清单与脚本的固定版本不一致。'
EXPECTED_SHA="$(field asset.sha256)"
EXPECTED_BYTES="$(field asset.bytes integer)"
[[ "$EXPECTED_SHA" =~ ^[a-f0-9]{64}$ ]] || fail '本地清单没有经过核验的 DMG SHA-256，已停止。'
[[ "$EXPECTED_BYTES" =~ ^[0-9]+$ && ${#EXPECTED_BYTES} -le 10 ]] || fail '本地清单没有有效的 DMG 大小。'
(( EXPECTED_BYTES > 0 && EXPECTED_BYTES < 2147483648 )) || fail 'DMG 大小超出此版本的允许范围。'
[[ "$(field transport)" == github-release-parts ]] || fail '本地清单不是支持的分片传输格式。'
# macOS plutil raw array extraction returns the number of elements.
PART_COUNT="$(field asset.parts array)"
[[ "$PART_COUNT" =~ ^[0-9]+$ && ${#PART_COUNT} -le 3 ]] || fail '分片数量无效。'
(( PART_COUNT >= 1 && PART_COUNT <= 128 )) || fail '分片数量必须在 1 到 128 之间。'
PART_NAMES=()
PART_BYTES=()
PART_HASHES=()
TOTAL_BYTES=0
for ((i=0; i<PART_COUNT; i++)); do
    NAME="$(field "asset.parts.$i.name")"
    printf -v REQUIRED_NAME '%s.part%03d' "$ASSET" "$((i+1))"
    [[ "$NAME" == "$REQUIRED_NAME" ]] || fail '分片名称或顺序与固定版本不一致。'
    BYTES="$(field "asset.parts.$i.bytes" integer)"
    HASH="$(field "asset.parts.$i.sha256")"
    [[ "$BYTES" =~ ^[0-9]+$ && ${#BYTES} -le 7 ]] || fail '分片大小无效。'
    (( BYTES > 0 && BYTES <= 8388608 )) || fail '分片大小超出 8 MiB 上限。'
    [[ "$HASH" =~ ^[a-f0-9]{64}$ ]] || fail '分片 SHA-256 无效。'
    PART_NAMES[i]="$NAME"
    PART_BYTES[i]="$BYTES"
    PART_HASHES[i]="$HASH"
    TOTAL_BYTES=$((TOTAL_BYTES+BYTES))
done
(( TOTAL_BYTES == EXPECTED_BYTES )) || fail '分片大小总和与完整 DMG 不一致。'
gh auth status --hostname github.com >/dev/null 2>&1 || fail 'GitHub CLI 尚未授权访问私有仓库。请先自行运行 gh auth login。'
mkdir -p "$HOME/Downloads"
OWNED="$(mktemp -d "$HOME/Downloads/WeChat-AI-4.1.13.XXXXXX")"
MOUNT="$OWNED/mount"
SUCCESS=0
ATTACH_ATTEMPTED=0
OWN_PIDS=''
OWN_COUNT=0
LAUNCHING=0
INTERRUPTED=0
interrupt() {
    # Defer exit only across launch + PID registration, so a signal cannot
    # leave a just-launched child outside the cleanup wait list.
    if [[ "$LAUNCHING" == 1 ]]; then INTERRUPTED="$1"; else exit "$1"; fi
}
wait_owned() {
    local result=0 pid
    # Numeric PIDs are recorded only from this script's direct gh children.
    for pid in $OWN_PIDS; do
        if wait "$pid"; then :; else result=1; fi
    done
    OWN_PIDS=''
    OWN_COUNT=0
    return "$result"
}
cleanup() {
    local status=$?
    trap - EXIT
    trap '' INT TERM
    # Even after a failed job/signal, join every launched gh before deleting
    # its destination. No process-group kill and no wait on unrelated jobs.
    wait_owned || true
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
trap 'interrupt 130' INT
trap 'interrupt 143' TERM
PART_PATHS=()
BATCH_START=0
for ((i=0; i<PART_COUNT; i++)); do
    LAUNCHING=1
    gh release download "$TAG" --repo "$REPO" --pattern "${PART_NAMES[i]}" --dir "$OWNED" &
    OWN_PIDS="$OWN_PIDS $!"
    OWN_COUNT=$((OWN_COUNT+1))
    LAUNCHING=0
    if [[ "$INTERRUPTED" != 0 ]]; then exit "$INTERRUPTED"; fi
    if (( OWN_COUNT == 4 || i+1 == PART_COUNT )); then
        if ! wait_owned; then fail '至少一个分片下载失败，已等待本批任务结束。'; fi
        for ((j=BATCH_START; j<=i; j++)); do
            PART="$OWNED/${PART_NAMES[j]}"
            [[ -f "$PART" && ! -L "$PART" ]] || fail '下载缺少预期的普通分片文件。'
            ACTUAL_BYTES="$(wc -c < "$PART")"
            [[ "$ACTUAL_BYTES" -eq "${PART_BYTES[j]}" ]] || fail '分片大小不匹配，已停止。'
            ACTUAL_SHA="$(shasum -a 256 "$PART")"
            [[ "${ACTUAL_SHA%% *}" == "${PART_HASHES[j]}" ]] || fail '分片 SHA-256 不匹配，已停止。'
            PART_PATHS[j]="$PART"
        done
        BATCH_START=$((i+1))
    fi
done
IMAGE="$OWNED/$ASSET"
# noclobber makes the new assembled output exclusive; only this private
# directory is used. The explicit array follows numeric manifest order.
( set -o noclobber; cat "${PART_PATHS[@]}" > "$IMAGE" )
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
printf '分片已自动合并，完整镜像已校验并只读挂载。请手动将 WeChat.app 拖到 Applications；脚本不会安装或启动微信。\n下载保存在：%s\n使用后可在 Finder 推出该镜像。\n' "$OWNED"
