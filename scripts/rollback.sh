#!/usr/bin/env bash
set -euo pipefail

BACKUP_APP="${1:-$HOME/WeChat-ai-export-backup/WeChat-4.2.1.99-original.app}"

if pgrep -x WeChat >/dev/null 2>&1; then
    echo "错误：微信正在运行，请先彻底退出微信（Cmd+Q）后再回滚。" >&2
    exit 1
fi

if [[ ! -d "$BACKUP_APP" ]]; then
    echo "错误：未找到原版微信备份：$BACKUP_APP" >&2
    echo "可手动传入备份路径：bash scripts/rollback.sh /path/to/backup.app" >&2
    exit 1
fi

echo "==> 校验备份签名..."
codesign --verify --strict "$BACKUP_APP"

echo "==> 恢复原版微信到 /Applications/WeChat.app..."
rm -rf /Applications/WeChat.app.restore
ditto "$BACKUP_APP" /Applications/WeChat.app.restore
codesign --verify --strict /Applications/WeChat.app.restore
rm -rf /Applications/WeChat.app
mv /Applications/WeChat.app.restore /Applications/WeChat.app

echo "[OK] 已成功还原原版微信。"
