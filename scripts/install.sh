#!/usr/bin/env bash
set -euo pipefail

# One-click installer for macOS WeChat 4.2.1.99 (Apple Silicon):
#   - Multi-select in-window AI ZIP export (WXSelectionProbe.dylib + WXAIUI.dylib)
#   - Headless background message query & AI ZIP export (WXHeadlessExport.dylib + wxexport CLI)
#
# Usage:
#   bash scripts/install.sh                  # Full install (Multi-select UI + Headless CLI)
#   bash scripts/install.sh --headless-only  # Open-source headless CLI only
#   bash scripts/install.sh --stage-only     # Build dist/WeChat-ai-export.app without touching /Applications/WeChat.app

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
HEADLESS_ONLY=0
STAGE_ONLY=0
EXTRA_ARGS=()

for arg in "$@"; do
    case "$arg" in
        --headless-only) HEADLESS_ONLY=1; EXTRA_ARGS+=("--headless-only") ;;
        --stage-only)    STAGE_ONLY=1 ;;
        *)               EXTRA_ARGS+=("$arg") ;;
    esac
done

echo "==> [1/4] 检查本机环境..."
if [[ "$(uname -s)" != "Darwin" ]]; then
    echo "错误：仅支持 macOS。" >&2
    exit 1
fi
if [[ "$(uname -m)" != "arm64" ]]; then
    echo "错误：当前仅支持 Apple Silicon (arm64) Mac。" >&2
    exit 1
fi
for tool in clang++ swiftc python3 codesign lipo otool dwarfdump; do
    if ! command -v "$tool" >/dev/null 2>&1; then
        echo "错误：缺少命令行工具 $tool，请先运行：xcode-select --install" >&2
        exit 1
    fi
done

if [[ ! -d "/Applications/WeChat.app" ]]; then
    echo "错误：未找到 /Applications/WeChat.app，请先安装 macOS 微信 4.2.1.99。" >&2
    exit 1
fi

echo "==> [2/4] 编译开源无头导出动态库 WXHeadlessExport.dylib..."
bash "$ROOT/scripts/build_dylib.sh"

if [[ "$STAGE_ONLY" -eq 1 ]]; then
    echo "==> [3/4] 独立构建并验签 dist/WeChat-ai-export.app（不修改 /Applications/WeChat.app）..."
    python3 "$ROOT/scripts/build_app.py" "${EXTRA_ARGS[@]+"${EXTRA_ARGS[@]}"}"
    echo "[DONE] 构建完成：$ROOT/dist/WeChat-ai-export.app"
    exit 0
fi

if pgrep -x WeChat >/dev/null 2>&1; then
    echo "检测到微信正在运行。请先彻底退出微信（Cmd+Q），然后重新运行本脚本。" >&2
    exit 1
fi

echo "==> [3/4] 备份原版微信、注入插件、验签并原子安装到 /Applications/WeChat.app..."
python3 "$ROOT/scripts/build_app.py" --install "${EXTRA_ARGS[@]+"${EXTRA_ARGS[@]}"}"

echo "==> [4/4] 安装命令行工具 wxexport 到 ~/.local/bin/wxexport..."
mkdir -p "$HOME/.local/bin"
chmod +x "$ROOT/cli/wxexport"
ln -sf "$ROOT/cli/wxexport" "$HOME/.local/bin/wxexport"

cat <<'EOF'

======================================================================
安装完成！
======================================================================
1. 如果 ~/.local/bin 尚未加入 PATH，可运行：
     export PATH="$HOME/.local/bin:$PATH"
   （建议写入 ~/.zshrc 永久生效）

2. 现在可以打开微信并登录：
     open -a /Applications/WeChat.app

3. 登录完成后验证无头后台服务：
     wxexport status
     wxexport sessions -n 20
     wxexport export --chat "群名或好友名" --last 50 -o ~/Downloads/chat.zip

4. 聊天窗口内多选消息时，底部工具栏会直接出现「AI 导出」按钮。

5. 如需随时恢复原版微信，请先退出微信后执行：
     bash scripts/rollback.sh
======================================================================
EOF
