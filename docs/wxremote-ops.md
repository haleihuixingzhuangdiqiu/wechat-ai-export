# WXRemoteBridge 运维

## 上线条件

当前 v1 的 `/v1/status` 缺少可信 `account_id`。切换会在停止旧桥前中止。必须先证明当前登录账号为 <OWNER_WXID>，不能以目录名、聊天目标或旧消息代替。身份锚点在只读接管后另验。账号切换和每次发送间的竞态仍需服务端账号代次契约解决，见 [P0 §9](wxremote-p0-contracts.md)。

签名宿主直接监听容器，只对固定路径和本人通道提供受限操作。Python 经私有通道收事件和受限数据。当前签名通道只发带 `[AG] ` 的文本，检查上传目录不代表已启用媒体发送。独立执行上下文须由宿主证明，`--isolation-verified` 仅记录操作者确认，不能创建隔离。没有可信适配器时 wx-ask / MCP 不认领任务，桌面会话不自动登记。

## 构建与预演

从独立工作树执行。默认 ad-hoc 签名用于本地验证，部署时可用 `WXREMOTE_SIGN_IDENTITY` 指定稳定开发者身份。以下三条预演不读写生产状态、不发信号、不加载服务。

```sh
bash scripts/build_remote_app.sh
bash scripts/install_remote.sh --dry-run --with-global-config
bash scripts/cutover_remote.sh --dry-run
bash scripts/uninstall_remote.sh --dry-run
```

## 宿主安装与授权

以下实操仅限用户授权的宿主维护窗口。安装用 `bash scripts/install_remote.sh`。可加 `--with-global-config` 安装规则与技能，不注册 hook 或 MCP，不改三个已有 guard。安装器遇到已有目标会停下，保留原文件。首次只安装预检代理和两个 CLI，不自动启动。

在私有目录 `~/.local/share/wxremote-bridge`（0700）核对 `wxremote.json`（0600）。保留 `channels=["<OWNER_WXID>"]`、`send_enabled=false`，指定获准工作树绝对路径 `workspace`，用已人工核实的本人消息填写 `anchor_svr`（正十进制字符串）和 `anchor_time`（Unix 秒）。不要复制旧会话、令牌或历史正文。

确认安装的 plist 参数仍为 `preflight-only`，再用实际 LaunchAgent 做自检。首次 bootstrap，已注册时仅在修复问题后用一次 `launchctl kickstart "gui/$(id -u)/com.wxexport.wxremote-bridge"` 复检。不要对运行中的消费实例执行这一步。

```sh
launchctl bootstrap "gui/$(id -u)" "$HOME/Library/LaunchAgents/com.wxexport.wxremote-bridge.plist"
~/.local/bin/wxremote health --json
~/.local/bin/wxremote doctor --recheck --no-send --json
```

- 自检不占生产锁、不读消息正文、不发送。核对本次 `launcher-health.json` 的 launch_id、agent、checked_at、access 和 watcher。要求 `ok` 和 `kqueue+fsevents`。预检进程正常退出后 running 与 ready 均为 false。超过 60 秒的快照失效。前台 `wxremote preflight-only --json` 只能辅助定位。
- `tcc_blocked` 表示 EPERM，先核对系统允许的应用数据访问和签名。确需更广权限时，先确认权限不会扩散至模型、通用解释器或可替换脚本。由用户在「系统设置 → 隐私与安全性 → 完全磁盘访问权限」添加固定签名的 `~/Applications/WXRemoteBridge.app`，自行完成系统确认。切勿给通用 Python 或终端新增 FDA。签名、路径、执行链变化后重新验证。不得改 TCC 数据库或绕过沙盒。
- `missing` / `offline` 检查微信是否启动及实际目录。WAL 单独缺失可正常启动。`permission_denied` 检查所有者、权限或链接。`wait_login` 等用户登录。`policy_blocked` 核对显式授权。`loaded` 仅说明代理已注册。正式可用还要求实时进程、同锁、访问、监听、IPC、身份和策略全部通过。
- 禁止循环拉起。独立授权连续两次失败即停。只有在已停新代理、已核对旧桥停用与锁释放、宿主合法获准的前提下才可用 `wxremote run --foreground` 临时运行，仍受同一配置、激活标记和锁约束，依赖前台宿主存活。

## 同锁交接

1. 确认旧桥无运行任务、待发送或临时名单操作，关闭其自动拉起，约定无新指令窗口。重新核对锁主，禁止沿用历史 PID。运行 `bash scripts/cutover_remote.sh --old-pid "$VERIFIED_PID" --idle --autostart-off`。脚本先做实际代理预检及账号检查，备份旧入口、状态、名单、代理和配置至 `~/.local/share/wxremote-install/cutover-*`，复核 UID、进程路径、启动时间及锁主，只发一次 SIGTERM。未退出或未获原 inode 上的锁就停手，严禁删锁或强杀。
2. 新桥先只读建基线。按交接记录核对 `wxremote reconcile --review-only --since "$START" --until "$END"` 的 total、unseen、held。时间用 Unix 秒，单窗至多 24 小时。核实两通道迟到消息、旧状态终值和待处理项。待机及启用秒内迟到的输入保留待核，不自动执行。
3. 仅在上述检查和执行权限隔离均通过后运行 `bash scripts/cutover_remote.sh --activate --reviewed --isolation-verified`。默认不改策略。仅经用户明确授权可追加 `--authorize-policy`，保留 filehelper 和其他既有项，加入 <OWNER_WXID>，间隔 1 秒、每分钟 20 次，影响全局限流。保持其他写入方停用，摘要检查与替换之间无法排除不协作的并发写入。本人 dry-run 和新实例健康核验成功后才替换旧入口。核实旧自动拉起仍关闭，单实例、空闲零请求、三个 guard 完好，再另行授权实发。
4. `wxremote disable` 停止当前进程。持久停用须卸载代理或按下节办理回滚，不能只依靠进程退出。

## 回滚与卸载

先核对交接窗。用 `bash scripts/cutover_remote.sh --rollback --reviewed` 停新桥并复核锁，只在名单仍等于本次写入值时恢复。出现外部修改就停手。已发出、可能发出 [AG] 或缺失发送历史时禁止直接恢复旧入口。保持双停，核对两个通道的回声、水位和缺口，经授权离线重建安全基线。即使恢复文件成功也不会自动拉起旧桥。

`bash scripts/uninstall_remote.sh` 卸除已登记代理和安装文件，保留 SQLite、历史、配置和备份。卸载不自动回滚策略或启动旧桥。若已手工修改安装文件，先核对安装清单和保留项。

## 建议更新 wechat-wxexport/SKILL.md

建议将“不支持图片/文件”改为“发送能力取决于运行中的 dylib。main 文本版没有媒体发送接口。46a6bab 媒体版提供 send-image、send-video、send-file，对应 POST /v1/send-media。先核对 upload_dir、版本、登录、白名单和显式授权。dry-run 成功不等于真实送达。”本仓库未改外部技能。
