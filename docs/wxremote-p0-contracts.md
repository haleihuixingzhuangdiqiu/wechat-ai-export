# 微信 ↔ Antigravity 遥控桥 P0 契约与 P1–P4 实施蓝图

2026-12-29 · `wxremote-bridge-p0-contracts` · 主控 Antigravity · P0 只交付本文。**P1 离线开发可以开工，生产切换暂不放行。**

| 决策 | 可实施范围 | 放行边界 |
|---|---|---|
| 零新增 dylib 改动 | 两个版本都能事件唤醒、按时间窗导出、文本收发、接收语音并做任务与审批调度。运行版本另有图、视频、文件出站接口 | 只部署指定 main 无图、文件发送。当前运行版也无法同时保证可信账号、无条件 1 秒、原生语音双向绝对防回环和故障下恰好一次 |
| 输入 | `channels: ["<OWNER_WXID>"]`，仅本人「本人」自聊，普通文字和可确认来源的语音直接触发。`filehelper` 可另配，默认关 | `is_self` 是推断值。缺账号绑定、身份冲突、歧义回声一律隔离，不让模型猜 |
| 输出 | ACK 先入库，微信本地受理后才启动执行。每个文本气泡由唯一发送器强制加 `[AG] ` | 原生媒体没有统一文本字段。配套带前缀的说明消息不能标记媒体本身。字面要求每个气泡均带前缀时只放行文字，媒体验收保持未通过 |
| 零轮询 | 选 clang 编译的 Objective-C 监听器，统一持有 kqueue、FSEvents 和唤醒通知，NDJSON 推送给 Python 3.9 daemon | 空闲零周期微信 IPC。可测空闲 CPU 接近 0，不承诺系统唤醒、非目标写入或掉事件时恒为 0 |
| 部署 | 先在独立目录做 mock，再在真实启动身份下自检，最后同锁切换 | 当前未登录、白名单缺本人、launchd 探针 EPERM。旧桥继续独占，P0 不探活、不发信、不动进程及配置 |

## 1. 依据与复核口径

- **[源码]** 下文未加版本的 `路径:行号` 均相对 `<worktree>`，`feat/wxremote-bridge` 的 HEAD 与本地 `origin/main` 均为指定基线 `fe048d100a0239ba7754dc80f5e37cc93e0774ba`。`46a6bab:路径:行号` 指其直接子提交 `46a6bab997b4cbad1be6b91edc659332fd4cae5d`，只用本树 `git show` 读取。按指定提交冻结比较，未 fetch、未访问主工作树。本树没有 `.codegraph/codegraph.db`，按交接卡直接逐行核对指定文件及相关声明，不借索引。
- **[旧桥]** `~/.local/bin/wxremote-bridge` 即 `~/.local/bin/wxremote-bridge`，只读快照 SHA-256 `094eccb9618fe260ecb6ecc06415d04e8faee990a9f37ace9330d4c87902b672`。下文 `旧桥:行号` 均指此文件。
- **[主会话实测]** 采信交接卡第 4 节。macOS 26.4 (25E246) arm64，`/usr/bin/python3` 3.9.6、SQLite 3.51.0、kqueue、CoreServices、clang、swiftc 可用，无 PyObjC CoreServices，ffmpeg 在 `/usr/local/bin/ffmpeg`。微信 4.2.1 (270691) 当时 PID 81508，端口 57941，未登录，状态文件含 `upload_dir`，与媒体提交契约相符。该字段不能单独证明构建 SHA 或实发成功。PID、端口均不可写死。
- **[参考]** 已读 `<architecture-doc>`，关联审查 `01a2c225-5da6-7ea2-9847-67c78142d46f`。交接卡覆盖原稿双通道、`/ag` 必填、普通消息忽略、按任务号答审批及无条件 KeepAlive 的做法。下文参数、状态、DDL、CLI 和验收命令除标明实测或源码者均为**拟实施契约**。所有真实登录后行为均**待微信登录后实测**。

## 2. 读写路径的源码契约

### 2.1 发现服务和判定在线

`src/ipc_server.mm:217-269,298-325,328-333,398-446,458-484`、`cli/wxexport:20-68` 给出以下边界。

- IPv4 `127.0.0.1` 动态端口，Bearer 认证，最多 8 个活跃客户端，超出返回 503 `too_many_connections`。以 `~/Library/Containers/com.tencent.xinWeChat/Data/Library/Application Support/WXHeadlessExport/server.json` 为本机绑定路径。CLI 另支持非容器候选与环境变量，正式桥不自动跨根回退。状态文件临时写后 rename，停止时删除。字段为 `pid, host, port, token, wechat_version, ready, staging_dir, started_at`，媒体版另加 `upload_dir`。它只反映启动时状态，不发布登录变更。
- `GET /v1/status` 返回 `ok, pid, wechat_version, ready, logged_in, wechat_guards_ok, wxgf_decoder_ready, silk_decoder_ready, send_enabled, send_allowlist_count, send_policy_file, staging_dir, error`。无 `account_id`、名单明细、剩余额度或分片。`GET /v1/sessions` 是搜索，`sessions[]` 返回 `id, display_name, is_chatroom, is_system, last_create_time, last_preview`（`src/ipc_server.mm:486-518`）。禁止用预览变化当消息游标。`src/entry.mm:16-30`、`src/wechat_bridge.mm:324-362,401-403` 说明 guard 不通过也可能启动状态服务。
- `src/ipc_server.hpp:16-18` 的只读注释已落后。实际路由见 `src/ipc_server.mm:464-520,581,729,905-924` 和 `46a6bab:src/ipc_server.mm:918-922,1149-1168`。两版均无 `GET /v1/messages` 或订阅接口。

**为什么会出现约 8 秒或更长的超时日志。** `src/wechat_bridge.hpp:13-23,169-171,197-202`、`src/wechat_bridge.mm:573-593,510-537` 中 `status()` 短持递归锁复制状态，ready 时无论上次是否登录都派发一次 `getMessageCenter`。仅在账户服务、账户管理器、消息中心均取得后才置 true。调用显式传 **5000 ms**，忽略 dispatch 返回值。取不到服务可能马上返回，派发没跑起来也可能显示 false，无法用 false 定位退出登录的原因。

`src/wechat_bridge.mm:426-452,460-508` 中同业务线程直接执行，其他线程先取服务并提交，再开始 `wait_for`。到时未开始则取消并清空函数，已开始为了避免栈引用失效转为没有期限的 `wait(done)`。派发前开销也在计时外。旧桥每轮 `GET /v1/status` 的 socket timeout 恰为 5 秒，失败后循环再睡约 3 秒（`旧桥:585-599,656-664`）。这能解释时限相撞和约 8 秒的重复节奏。**没有证据证明每次未登录都卡住、发生死锁或 30 秒存在固定服务端定时器**。主会话只观察到偶发超时。P1 测量连接、首字节、完整响应、当时队列和 IPC 类型，必要时另开原生诊断区分派发前、排队和执行中。

### 2.2 `POST /v1/export` 是完整 ZIP 导出

请求采用以下最小热路径模板，秒数由窗口计算替换。

```json
{"chat_id":"<OWNER_WXID>","since":1798540000,"until":1798540122,"limit":512,"last":0,"include_media":false,"download_missing_media":false,"transcribe_voice":false,"transcribe_video":false,"speech_locale":"zh-CN","per_media_timeout_ms":15000}
```

- `src/ipc_server.mm:520-576`、`src/exporter.hpp:9-23`、`cli/wxexport:196-216,722-738`。时间、limit、last 读成 uint32。默认 since/until/last 为 0、limit 10000，四个媒体开关默认 true，语种 zh-CN，媒体 15000 ms、语音识别 45 秒，后者无 HTTP 入参。`旧桥:170-182` 的 `download_missing`、`asr_locale` 不匹配，不能照搬。只传精确 ID，`src/wechat_bridge.mm:761-804` 直接采用传入 ID，故回显目标不证明当前账户。
- `src/wechat_bridge.mm:827-845,853-888,1035-1048,1095-1102`。until 为 0 时取当前秒加 86400。last 非零覆盖 limit，limit 为 0 且无 last 用 10000，上限 50000。原生先限定行数，返回后再按 `(create_time, sort_seq, local_id)` 升序、取尾、从 1 编 index。端点是否包含、原生截断方向、同秒并列和迟到可见性待微信登录后实测。不能把 last 当稳定翻页。
- 200 成功 JSON 为 `ok, job_id, zip_path, zip_bytes, zip_sha256, chat_id, chat_display_name, message_count, media_total, media_exported, media_unavailable, voice_count, voice_transcribed, video_count, video_transcribed, first_message_time, last_message_time, elapsed_seconds`。400 非法请求，409 `another_export_in_progress`，422 `ok=false,error`（包括查询中未登录，见 `src/wechat_bridge.mm:856-861`）。消息在 ZIP 根 `messages.json`，同包有 `messages.md, messages.jsonl, manifest.json`。即使关闭媒体也要生成 ZIP、取 manifest 的 `bridge.status()`、算 SHA-256，参见 `src/exporter.mm:240-266,297-309,511-512,562-707`。
- **并发**。`src/ipc_server.hpp:55-63`、`src/ipc_server.mm:543-578,630-726,804-902` 使用两个锁。导出 try-lock 冲突即 409，发送串行阻塞，两类可同时进 HTTP 处理。`src/wechat_bridge.mm:596-622,815-821,1050-1069,1121-1162,1715-1738,1792-1797` 显示共同争用 BusinessLoop。查询派发 60 秒，processor 在派发返回后运行，释放 wrapper 再派发 15 秒。即便 `include_media=false`，有 processor 且窗口内有媒体可能仍建 wrapper。不要宣称导出完全不影响 ACK。

### 2.3 `messages.json` v1 的精确结构

`src/exporter.mm:580-615` 定义根对象。`schema_version` 是整数 1，`format` 固定 `wechat-headless-ai-export`，`job_id, exported_at` 为字符串。`conversation` 含 `id, display_name` 字符串和 `is_chatroom` 布尔。`query` 含四个数字 `since, until, limit, last` 和上面四个媒体布尔开关。`stats` 即成功响应中从 `message_count` 到 `last_message_time` 的十个数值字段。`unavailable_attachments` 和 `messages` 始终是数组。`messages.jsonl` 每行是单条对象，不带根信息。

下表来自 `src/wechat_bridge.hpp:34-69`、`src/wechat_bridge.mm:927-955` 和 `src/exporter.mm:474-512`。无问号为必有字段。数字宽度指序列化前类型。

| 字段 | JSON 类型 | 语义 |
|---|---|---|
| `index` | 整数 uint64 | 本次导出序号，不能去重 |
| `svr_id` | **十进制字符串** | int64 用 `%lld` 格式化，第 478 行。`"0"` 表示没有可用服务器键，保留负号并隔离未验证的负值 |
| `local_id` | 整数 uint32 | 局部 ID，0 不作键 |
| `sort_seq` | **整数 int64** | 排序，不是字符串，可能超 2⁵³−1 |
| `create_time, create_time_iso` | 整数 uint32、字符串 | Unix 秒、本地时间带偏移，零时间对应空串（`src/exporter.mm:41-49`） |
| `type, sub_type, status, real_sender_id` | 整数 uint32 | type 为 0 可从 localType 拆出，real_sender_id 不能充当账号 |
| `is_self, sender_id, sender_name` | 布尔、字符串、字符串 | 推断的本人标志、发送者标识、显示名 |
| `text, raw_content` | 字符串 | 规范显示内容与原始消息内容，后者可能是 XML，转串有 Latin-1 回退（`src/exporter.mm:104-110`） |
| `app_title?, app_url?, app_desc?, transcript?` | 字符串 | 非空才写，转写非空也不等价于审批 |
| `quote?` | 对象 | `refer_svr_id, refer_from_user, refer_display_name, refer_content` 是字符串，`refer_type` 为 int32，`refer_create_time` 为 uint32 |
| `attachments?` | 对象数组 | 有元素才出现，成功和缺失为两种形状，见下 |

**没有 `shard`，也没有逐消息 `account_id, chat_id, talker, local_type, msg_source`。** 会话取根 `conversation.id` 并与响应 `chat_id` 交叉检查。`src/wechat_bridge.mm:954-1028,190-242` 中，私聊发送者优先 `s18`，缺失时本人填 `self`、名称 `Me`，否则回退 sessionId。私聊 `is_self = (s30 == sessionId && s18 非空 && s18 != sessionId) || status ∈ {1,2,5}`。自己给自己发时若两端相同，前半条件失效，必须实测手机和电脑的 status、sender_id、is_self。type 1 取正文，3 图片、34 语音、43/44 视频、47 表情、49 复合、10000/10002 系统。49/57 的标题可看似纯命令，不参与解析。

**附件分支**（`src/exporter.mm:322-358,370-411,436-472,504-509`）。只在 include_media 且 3、34、43、44 或 49/6 时尝试提取。

- 成功有字符串 `kind, source_status, original_path, original_sha256, viewable_path, viewable_sha256` 与整数 `original_bytes, viewable_bytes`，两个路径均为 ZIP 内条目，可能相同。可选字符串 `original_filename, note`。语音或视频另有字符串 `transcript, transcript_status` 和可选 `transcript_error`。语音状态有 `skipped_by_option, decode_failed, ok, empty, error`，视频还可有 `no_audio_or_extract_failed`。
- 缺失项同时放入该条 attachments 和根 unavailable_attachments，只有数字 `index, svr_id, local_id` 和字符串 `kind, source_status, error`。**这里 `svr_id` 是 JSON 整数**（第 463 行）。Python 按整数解析，拒绝 bool 冒充数字、浮点、指数和越界，跨进程及 SQLite 将所有 64 位 ID 和 sort_seq 规范成十进制 TEXT，再按整数排序。避免经过 JS Number 或按字符串字典序排序。附件 ID 不覆盖主记录。

### 2.4 发送、冷却和两个提交的差异

`src/ipc_server.mm:581-674,705-726`、`cli/wxexport:359-393`。`POST /v1/send` 请求固定 `{"chat_id":"<OWNER_WXID>","text":"[AG] T7K 已收到，正在启动执行…","dry_run":false}`。禁止出现 chat_name，即使为空。chat_id 1–128 UTF-8 字节且无 ASCII 空白或控制字符，text 1–4000 UTF-8 字节且无 NUL。dry_run 可省，默认 false，必须是真布尔。下列两行分别为同一正文的发送和 dry-run 成功示例，时间为示意值。

```ndjson
{"ok":true,"dry_run":false,"sent":true,"chat_id":"<OWNER_WXID>","chat_display_name":"Owner","text_bytes":42,"sent_at":1798540120}
{"ok":true,"dry_run":true,"sent":false,"chat_id":"<OWNER_WXID>","chat_display_name":"Owner","text_bytes":42}
```

`sent_at` 为本地 Unix 秒。`src/wechat_bridge.mm:1712-1738,1762-1797` 仅检查原生 errType 和 errCode 都为零，释放 sentObj。**200 且 ok、sent 为真、dry_run 为假只表明本地接口受理**，无 local_id、svr_id、account_id、客户端幂等键、服务端投递确认。dry-run 在白名单、登录、解析显示名之后和限流之前返回，不能证明额度或投递成功。

| 响应 | 源码与处理 |
|---|---|
| 400、401、403 | `src/ipc_server.mm:451-461,581-649`。失败基本形状 `ok=false,error`。400 修请求，401 丢弃旧连接并只重读一次发现文件，403 `send_disabled` 附 policy_file 或 `chat_not_in_allowlist` 附 chat_id，停止新执行等待获授权配置变更 |
| 503 | `src/ipc_server.mm:427-434,651-659`。区分连接满、`not_logged_in`、`bridge_not_ready: …`。明确前置拒绝才允许恢复后重新排队 |
| 429 | `src/ipc_server.mm:675-703`。`rate_limited_per_chat` 或 `rate_limited_global_per_minute`，带整数 `retry_after_seconds`。按该值等待，不抢发 |
| 502、读超时、断电、破损或矛盾回执 | `src/ipc_server.mm:705-725`、`src/wechat_bridge.mm:490-507,1771-1797`。本地保守记 `UNKNOWN`，进入对账。只有能证明未提交的失败才重排，禁止自动重发未知请求 |

`src/ipc_server.hpp:32-37,60-63`、`src/ipc_server.mm:335-395,630-632,675-714,804-805,850-890`。每次在 sendMutex 内重读策略，默认关闭、3 秒、10 条。有效 min_interval_seconds 夹到 [1,60]，max_per_minute 夹到 [1,20]。成功完成时以 steady_clock 记账，经过时间向下取整秒，按会话冷却、全局滑动 60 秒，满 60 秒出窗。配置值全局共享，**无法只给 <OWNER_WXID> 设 1 秒**。外部客户端也占额度。语音与文本共锁共账，媒体版包括附件。

| 能力 | 指定 main | `46a6bab` 追加契约与证据 |
|---|---|---|
| 文字、语音、导出 | `src/wechat_bridge.hpp:146-159`、`src/ipc_server.mm:520-581,729-731,905-924` | `git show --stat 46a6bab` 仅六个文件，exporter 未动。`46a6bab:src/ipc_server.hpp:30,54,62-65` 与 `46a6bab:src/ipc_server.mm:265-275,313-323` 增加 upload_dir，沿用锁和账本 |
| 图片、视频、文件 | 无对应路由，CLI 只有文本与语音发送（`cli/wxexport:746-795`） | `46a6bab:cli/wxexport:760-825,925-947` 三个子命令 `send-image/send-video/send-file` **全部映射** `POST /v1/send-media`。`46a6bab:src/wechat_bridge.hpp:161-176`、`46a6bab:src/wechat_bridge.mm:1921-2004,2007-2117,2120-2219` 增加三种发送，派发等待分别 30/60/60 秒。`46a6bab:src/offsets_42199.hpp:55-57,119-131,162-164` 增加相应工厂、字段与校验 |
| 媒体入参 | 不可用 | `46a6bab:src/ipc_server.mm:918-1039`。`chat_id, kind, staged_path, dry_run`，kind 取 image/video/file，路径须在 upload_dir 内、非链接普通文件，非空，图片 ≤50 MiB，其余 ≤200 MiB。视频必传 duration_sec 整数 1–3600，可带 thumb_staged_path ≤10 MiB。文件可带 file_name，非空 ≤255 字节且无斜线、NUL |
| 媒体回执 | 不可用 | `46a6bab:src/ipc_server.mm:1041-1146`。沿用文本的策略、锁、限流与成功字段，用 `kind, media_bytes` 替换 text_bytes，dry-run 无 sent_at。无媒体消息 ID。上线须核实际能力并测目标类型 dry-run，不能只看本树 CLI 或 upload_dir |

### 2.5 语音和暂存边界

- `src/ipc_server.mm:729-804,825-848,879-902`、`src/wechat_bridge.mm:1816-1834,1879-1918`。`POST /v1/send-voice` 收 `chat_id, voice_silk_base64, duration_ms, dry_run`。Base64 最多 700000 字符，解码 12–524288 字节，`#!SILK_V3` 可带前导 0x02，1000–60000 ms 整毫秒。成功字段用 `voice_bytes, duration_ms` 替换 text_bytes，仍无 ID。`cli/wxexport:396-400,430-453,484-512,621-681` 的已有音频编码依赖 ffmpeg 和 pilk，合成还依赖 MLX 环境和参考音色。不能把有 ffmpeg 当作 TTS 已就绪。新桥不向 argv 传正文或参考台词，仅用已授权音源。
- `src/wechat_bridge.mm:1300-1397,1623-1650,1235-1297`、`src/exporter.mm:387-410`。收到 type 34 的 text 只是占位。原生语音按异步取数，`download_missing_media=false` 不能证明 VoiceBind 完全不联网。SILK 可得到 16 kHz PCM WAV，坏尾包可能留下局部 PCM，须复核帧完整性。OPUS_RAW_V1 仅保留原件，无 WAV，开启转写也可能 decode_failed。`src/speech_swift.swift:14-26,54-68,147-170` 含资产下载和旧识别器回退，仅支持本地识别时才强制 on-device，不能保证所有分支离线。
- **P2** 先确认来源、预登记并发文字 ACK「已收到语音，正在识别…」，再单独导出目标秒前后各 1 秒，include_media=true，禁自动下载、语音和视频 ASR。按唯一 svr_id 重定位，核对 kind、原件 SHA 与长度。`src/wechat_bridge.mm:1074-1089,1098-1116` 先按 localId 再按 svrId 找 wrapper，同窗 local_id 重复、未知或跨分片歧义时禁执行。SILK 验包后用 viewable WAV。OPUS 严格验完整 13 字节魔数和头长度，`旧桥:207-265` 从偏移 16 按小端 16 位长度 1–1500 分包、封 Ogg、ffmpeg 转 WAV。旧桥固定每包 960 采样属假设，先以实样核帧时长，非已验证格式拒绝。二者走独立本地 Speech helper，只用已装模型，识别失败、空白、截断、歧义时提示改文字，绝不以占位符启动任务。语音不解释成审批或控制词。原生出站限制见第 4 节。
- **ZIP 归属**。`src/exporter.mm:210-238,255-266,562-568,621-655,658-707`、`src/exporter.hpp:47-51`、`src/ipc_server.mm:549,905-921`、`cli/wxexport:224-255`。限定本次 job 的 `staging_dir/wechat_ai_<job_id>.zip`，核路径、所有者、普通文件、长度和 SHA-256，同一已打开 FD 校验后读取唯一根条目，拒绝绝对路径、穿越、链接、重复名、超限解压。热路径 ZIP 上限 32 MiB、JSON 解压 16 MiB，语音 ZIP 上限 128 MiB、单语音 32 MiB，超限缩窗或隔离。禁止整包解压。finally 对本次 basename 调 `POST /v1/cleanup {"filename":"wechat_ai_<job_id>.zip"}`，服务端忽略 unlink 结果，需核实际消失。失败计入清理账，未知归属不删。服务端下次启动或导出会尝试清理超过 24h 的暂存项，无定时保证。
- **上传归属**。`46a6bab:cli/wxexport:709-718,771-825` 在下次上传前清理超过 600 秒的子目录，dry-run、错误或异常立即清，成功保留。桥用 upload_dir 下独立随机批次 0700，文件 0600，按已授权任务产物 ID 从固定私有根复制并校验，禁止任意路径和链接。干跑或确定未提交立即清，受理或不确定时不立即删，记录租约、至少保留 600 秒，待确认不再读取后清，未知超过 24h 提醒人工核查。与独立 CLI 的 600 秒清理存在竞争，实测前避免并行上传。自有音频、Ogg、临时 ZIP 只用私有随机目录，正常、取消、异常 finally 删除，重启仅清本实例登记且不在用的残留，不扫公共 `/tmp`。

## 3. P1 事件、重连与补读

### 3.1 监听器只发变化提示

选 **`remote/native/watch.m` + /usr/bin/clang**，链接系统 Foundation、AppKit、CoreServices。一个 helper 同时管理 vnode FD 和 FSEvents，不装 PyObjC、不把原生回调塞进 Python。Python daemon 持有业务状态、IPC、定时截止点与唯一 SQLite 写队列。P4 用同一监听实现打入签名应用。参考 [Apple kqueue](https://developer.apple.com/library/archive/documentation/System/Conceptual/ManPages_iPhoneOS/man2/kqueue.2.html)、[FSEvents 丢事件处理](https://developer.apple.com/library/archive/documentation/Darwin/Conceptual/FSEvents_ProgGuide/UsingtheFSEventsFramework/UsingtheFSEventsFramework.html)、[SQLite WAL 复用](https://www.sqlite.org/wal.html)。本机 CLT SDK 根 `/Library/Developer/CommandLineTools/SDKs/MacOSX.sdk` 下 `usr/include/sys/event.h:232-244`、`System/Library/Frameworks/CoreServices.framework/Frameworks/FSEvents.framework/Headers/FSEvents.h:238-275,390-443,1192-1228` 已查。

1. 白名单根为 `~/Library/Containers/com.tencent.xinWeChat/Data/Documents/xwechat_files/<OWNER_WXID>_<hash>/db_storage/message/` 和第 2 节的 server.json 父目录。目录名来自架构稿，P4 对实际绑定复核。目录不存在则盯最近已授权存在的父级，只沿绑定路径逐级重建，禁止自动选最近更新账号。先建目录监视和 FSEvents，再枚举注册文件，再核一次拓扑，发 READY 后启动补读，注册期间排队的事件继续有效。
2. 专用线程 `kevent` 无限阻塞。目录和匹配文件以 `O_EVTONLY | O_CLOEXEC | O_NOFOLLOW` 打开，核 `fstat` 身份。`EVFILT_VNODE, EV_ADD | EV_CLEAR`，fflags 为 `NOTE_WRITE | NOTE_EXTEND | NOTE_ATTRIB | NOTE_DELETE | NOTE_RENAME | NOTE_REVOKE | NOTE_LINK`。用 `(dev,ino,注册代数)` 消除 FD 复用影响。普通消息 basename 全匹配 `^message_[0-9]+\.db(-wal)?$`。忽略 -shm、biz_message、media、fts、resource、weclaw。server.json 本身也挂 vnode，原子替换由父目录兜底，策略文件只触发策略重载。
3. WRITE 即置脏，即使大小不变。扩展、截短、checkpoint、WAL 重置均补读，不依赖 NOTE_TRUNCATE、mtime 或大小增长。目录写先重枚举比较目标集合，新增 `message_1.db-wal` 立即挂载并补读。DELETE/RENAME/REVOKE、身份变化、EV_ERROR 时撤销旧注册并 close，重开当前路径，丢失时保留父监视。无关目录项仅重核拓扑，避免自己读 ZIP 引发循环。
4. 主线程接收 NSWorkspace 唤醒通知，FSEvents 用串行 dispatch queue，`SinceNow, FileEvents | WatchRoot | NoDefer`，latency 0.10 秒。先判异常标志再过滤路径。`kFSEventStreamEventFlagMustScanSubDirs` 递归重扫受影响的受管子树，`UserDropped`、`KernelDropped`、`EventIdsWrapped` 及管道丢帧重扫全部受管根，`RootChanged` 停止、invalidate、释放并重建流。唤醒同样重建监听与服务身份，均从业务游标恢复。仅看文件元数据，不读数据库内容，不把 FSEvent ID 当作消息序号。
5. helper 的 stdout 是单一写端 NDJSON，每帧 ≤4 KiB，`{"v":1,"epoch":"w1","seq":7,"kind":"dirty","scope":"message","reason":"write"}`。kind 为 `ready|dirty|rescan|wake|denied|error`，scope 为 `message|server|policy|all`。只带类别和序号。背压时合并为一次 rescan 并在可写事件时发出，禁止阻塞回调。父端关管道则 helper 退出。EOF、坏帧、seq 断裂进入 degraded 并补扫，helper 异常仅自动重起一次，再失败停用并本地告警。无心跳或短超时循环。

### 3.2 IPC 状态机

**同一时间至多一条状态探测、一个 export、一个发送**，阻塞 I/O 移出收事件线程。Unix 控制口、事件管道、子进程输出与最近一个已登记 deadline 组成阻塞等待，无工作时 timeout 为空。0 轮询指新桥不定期请求微信，现有 dylib 自身 `poll(...,200)` 接受连接（`src/ipc_server.mm:398-414`）不由新桥改变。旧桥停用前不能用全机请求总量评估新桥。

| 状态或输入 | 转移和唤醒条件 |
|---|---|
| `DISCOVER / OFFLINE` | 只在启动、server 文件出现或替换、有效消息文件变化、唤醒、明确本机恢复时检查。固定父目录，拒绝链接、非本 UID、宽松可读的状态文件。校验 host、端口、存活进程与预期应用、启动时间、版本和目录。只连本机，禁代理、重定向和凭据日志。文件缺失停在目录等待 |
| `PROBING` | 用 `pid+started_at+port+令牌代次` 绑定请求，不持久化 token。单次 status 连接预算 300 ms、总截止 7 s。PID 需一致，ready、guards、logged_in 全真才进入身份核对。新代次立即撤销旧读结果，旧发送只作 UNKNOWN 对账，不跨代发 |
| `WAIT_LOGIN / UNVERIFIED` | false、明确 not_logged_in 不重试，只有新代次、实质消息库事件、唤醒或本机 `doctor --recheck` 可唤醒。无文件变化的静默登录只能等下一个事件。guard 不通过、账号不明或冲突时禁消费、执行和发送，等待新证据 |
| `ONLINE` | 热路径直接精确 export，无逐事件前置 status/sessions。文件丢失、401、登录错误、目标身份变化立即冻结。429 走发送队列。409/连接满合并 dirty，允许一次 300 ms 后补读，仍忙保留缺口等新事件。422 按错误类别分流，不把未知错误视为空窗 |
| `DEGRADED` | 超时、EOF、连接失败先关闭本次客户端，保留 dirty 和水位。首败仅给一次 2 s 后的只读恢复探测，连续两败熔断，无进一步定时器。相同代次噪声只合并，30 s 内不重新开启探测，之后仍须新有效外部事件。新服务代次或人工 recheck 可提前唤醒。成功才清失败计数。发送不确定另走对账 |
| `TCC_BLOCKED` | EPERM/EACCES 按第 8 节停机等待，重复事件不刷日志，不启动恢复计时器 |

读到可用服务只证明连通。P1 的身份门禁独立于上述状态。导出热窗总截止 10 s，媒体 90 s，文本 30 s，语音 45 s，附件 90 s，均为客户端上限，超时不代表服务端中止。1 秒 SLO 另计，超出不能直接取消重发。所有状态仅在转移时写一条脱敏日志。

### 3.3 窗口算法与首次接管

- 首次事件起 35 ms 合并，最迟 50 ms 分派。dirty 用递增 generation，读前快照 `g`，读中事件保留 `g'>g`，结束补一次，不能清空新事件。若事件早于提交、没有新 ID 或记录仍在变，合并为该批最后一次写后 200 ms 的一次尾读。尾读本身不触发尾读。出现连续无业务变化的写风暴，最多每秒两次**有新事件才触发**的合并读取，最后一批仍补读。禁止按每个 WAL 写调用导出。
- 首装先挂监听，记录冻结秒 B，导出从 `B−120` 到 `B+2` 的元数据，已见历史仅入 BASELINE。后到且时间 ≤B 的不执行，切换临界秒、遗留旧任务进本机待核清单。时间早于基线的延迟同步一律不自动执行。完成后立即消费注册以来 dirty。日常重启使用原库，不能重设 B。库损坏或丢失需重新封存基线，禁止当空库补执行。
- 保存最近完整扫描上界 H，正常读 `[max(0,H−120), now+2]`，恢复/丢事件读 `[max(0,H−3600), now+2]` 覆盖整个离线段并向前重叠。逻辑窗口两端各再扩 1 秒后请求以防原生开闭边界，按逻辑窗过滤。以 15 分钟分窗从旧到新补，H 只推进至本次已完整处理且不超过读前 now 的连续上界，空窗同理。入库保留同秒所有 ID。重扫时不把高水位以下的未见 ID 直接丢弃。超过 10 分钟的积压、未来时间、时钟倒退、切换不明项只隔离，不自动执行控制或批准。
- 返回行数 ≥ limit 从时间中点二分，外扩边界重叠去重。单秒饱和才将 limit 提高到 50000，仍满则 `GAP`，冻结该段及后续水位、列出范围待核。409、超时、ZIP 损坏、计数或身份不符都不推进。不可证实原生有无更低隐藏上限，P4 需对照多窗。**迟到超过重叠窗且无新事件、长期无通知、同秒饱和无法证明绝不漏**，提供受控 `reconcile --since … --until … --review-only`，只列差异。要硬保证须持久提交序列及重放接口。

## 4. 本人身份、互斥输入与出站对账

### 4.1 先验身份，再分配任务

1. 只接受本地安装时绑定的账号目录及真实路径，目录属当前用户，禁止跨账号搜索。目标在默认模式中必须同时满足配置唯一启用 `<OWNER_WXID>`、响应 `chat_id` 与根 `conversation.id` 完全相等、`is_chatroom == false`、`is_self is true` 且 `sender_id == "<OWNER_WXID>"`。昵称「本人」、`self/Me`、仅 status 或目录后缀均不够。空值、意外类型、群聊、他人、其他会话静默拒绝，不回复。filehelper 只保留显式配置入口，需另验发送者、单独来源和授权，不继承本人的任务或审批。
2. **v1 证据的限度**。P4 可在已确认的登录会话手工绑定当前真实目录及本人历史样本的非零 svr_id 作为锚点，跨重启重查锚点和真实发送者。目录变更、登出、PID/服务代次变化先撤销绑定，自动重连和补读只进入待核区。锚点、会话回显和 status 合起来仍无法原子证明发送时的账户。严格模式在不能证明当前账号时维持 `UNVERIFIED`，不把 `account_id` 填成 chat_id 假装已认证。v1 仅可在后续授权的受监督单账号验收中临时绑定当前代次，明确残余切号竞态。无人值守跨重登录自动放行依赖第 9 节或等价可信身份来源。
3. 先做出站对账和去重，再验解析资格。只允许 type 1 无 quote、无附件、text 与 raw_content 一致的非空整条文字，或第 2.5 节可证来源且未被 voice_fence 隔离的 type 34。类型 3、43、44、49、系统、转发、引用、卡片、附件均不启动任务。只解析正文一次，不逐行搜索、不从 XML、文件名、引用、转写提取控制动作。即使模型输出多行指令也保持在同一封装内。
4. 对 text、raw_content 分别跳过开头空白、BOM、零宽格式字符，仅用于否决匹配。任一路以 `[AG]`、`【AG】`、`[AI]`、`【AI】` 开头，无论有无空格均只作回声。禁止先剥前缀再执行。冲突、不完整或含混淆控制字符直接隔离。用户本人手写保留头也不会执行。所有文本出站，含 ACK、报错、控制结果、审批、告警、长文每段，均在最终发送边界分段后封装，例如 `[AG] T7K (2/3) … · r8H2P6S`。保留短随机对账标记和分段序号空间，按 UTF-8 码点切，逐段重验 ≤4000 字节、无 NUL、首五字节恰为 `[AG] `。模型不能选通道、构造信封、调用微信或更改授权。

### 4.2 身份合并和崩溃窗口

- 事务内优先查 `(account_id,chat_id,svr_id)`，其次查 `(account_id,chat_id,shard,local_id)`。服务器正整数 ID 为权威。只有生产者明确提供稳定分片才建本地唯一键，**绝不从哪一个 WAL 刚响、当前只有 0 号库或空串猜 shard**。v1 无分片又无服务器 ID 时，以观察记录保存 `local_id, sort_seq, create_time, type, 摘要` 待补，不执行、不 ACK。后续唯一稳定 ID 对应的完整记录才进入消费。弱摘要只关联观察，不授予资格。真实本地键可先建临时行，服务器键补齐后原行升级，双键指向不同已消费行、同键异内容或分片重建复用 ID 进冲突队列，不覆盖历史、不二次执行。
- 同一事务提交输入、任务/回合或审批变更、Outbox 以及扫描水位。每个执行输入仅一条 turn，每个逻辑输出/分段仅一条 outbox。已消费重读不再解析。不同 svr_id 的两条相同普通指令分别处理，正文哈希不去重。禁止先推进整批 max(local_id) 再运行。
- 先生成不可变完整载荷、out_id、标记、类型、字节数、SHA-256 和目标，`PENDING` 持久化。发送器以条件更新抢占 `SENDING`，提交 attempt 和时间后才发 HTTP，不跨网络持事务。明确成功转 `ACCEPTED`，读回精确回声转 `RECONCILED` 并绑定 inbox。回声可先于 HTTP，后到的结果不能回退状态。重启时 `SENDING → UNKNOWN`，包括落库后还没写 socket 的断电窗口，允许少发并提示核对，不能盲重发。
- 精确匹配用可信回执 ID 或本账号会话内唯一的预登记标记、分段和完整封装字节一致并取回非零 svr_id。前缀命中而无出站行仍拦截。仅时间接近（尝试前 5 秒到后 120 秒）、换行归一、缺前缀但含标记、摘要/长度、媒体指纹相似只标 `SUSPECT`，不可当作成功或释放执行。迟到的强键和标记永久保留到相应去重记录归档，模糊窗过期不将嫌疑项改成人类输入。未知发送事件触发一次窄窗核对，再等真实事件或本机核对，禁止永久查库。ACK 未核清不启动模型，结果未核清不重跑任务。
- **原生媒体的反例**。用户与机器人同账号发相同语音，发送后断电、编码被转码且未拿到 ID 时，两种来源可能给出相同的 type、is_self 和时间。任何按时间或转写猜来源的算法都会在某个样本中误判。v1 默认允许语音输入，原生语音回发不与该输入同时自动放行。可将语音结果作为带 `[AG] ` 文件名的音频文件附带文字摘要（需媒体版，明确显示为音频文件），或仅回文字并注明语音未投递。图、文件及可选视频由独立的带前缀说明和媒体两条 outbox 顺序发送，这些非语音媒体永不作指令。严格逐气泡前缀要求下保持禁发裸媒体。**这两种降级都不记为原生语音双向验收通过**。如单独验收原生语音，先在同一事务持久化语音隔离开关和出站意图，阻止所有 type 34 触发，直到能可靠区分回声，超时不可自动解除。完整双向需可信来源标志或可追踪的发送 ID，字面逐气泡前缀还需产品接受媒体例外或载体支持。

### 4.3 无前缀路由

每条指令单独处理，不合并突发。新编号用 T 或 A 加 6 位从 `23456789ABCDEFGHJKLMNPQRSTUVWXYZ` 随机选取的字符，数据库唯一冲突重抽，示例 T7K、A8K2 仅为缩写。任务号和审批号是引用，权限仍由来源和绑定决定。

| 顺序 | 完整语法与效果 |
|---|---|
| 1. 内置 | `/status` 显示连接、队列、暂停、离席、待核数，`/tasks` 列最近 10 个任务号和状态，`/help` 说明规则，均不调用模型。`/cancel [任务号]` 无号仅在恰有一个可取消任务时执行，否则列号。`/away` 默认 2h，支持 `15m`、`2h` 等正整数 m/h，最长 24h，`/away off` 立即关。`/pause` 持久暂停新执行、续跑和审批消费，清自动续聊窗口，运行中不强杀。暂停期间仍接收状态、帮助、取消、关闭离席和 `/resume`，普通输入记忽略，不补执行。恢复需重验身份和在途审批 |
| 2. 审批 | `#Axxxxxx 2` 或允许多选时 `#Axxxxxx 1,3`，只接受确切有效选项。未知、过期、重复、错账号、错版本不产生任务。裸数字和任务号均不能代答 |
| 3. 续聊 | `#Txxxxxx 内容` 只续明确、同来源、有会话且可续的任务，运行中按任务排队。等待审批、取消、状态待核或会话丢失则解释原因。未知斜杠命令、格式错误的保留号不降级为自然指令 |
| 4. 普通文字或语音 | **默认新建**。仅当同来源恰有一个刚发出明确「60 秒内可直接补充」提示的可续任务、没有其他活跃任务或待审批、当前仍在 60 秒内时，下一条无号普通消息自动续接一次。由桥根据本轮明确的补充请求（结构化结果 `followup=true` 且无审批）附加这条提示，不做语义猜测。窗口从提示本地受理起算，事务内消耗，另起任务、显式改选、重启、切号、暂停即失效。普通结束回复不自动开启窗口。出现多个候选时普通正文新建，纯选项式答复提示带审批号。离线补读不自动续接 |

## 5. 一秒 ACK 的调度边界

- **预算**。记录 `t_event`（首个有关写提示）、`t_valid`（首次解出合法稳定输入）、`t_commit`、`t_send`、`t_accepted`（有效本地回执）。主指标为在线且有额度时 `t_accepted−t_valid` 的 P99 ≤1000 ms，同时报告更严格的事件至受理、超时比例和手机可见往返。目标分配为事件合并 50、导出及校验 300、事务 30、发送 300、抖动 320 ms。没有实测数据前不作承诺。语音先确认收到音频，转写不占 ACK 预算。控制响应本身即确认，取消立即生效。合法指令在完成身份、前缀及去重检查后立即登记 ACK，不等批内语音识别、模型或慢速历史补读。
- **策略**。主会话当前策略 `{"enabled":true,"allowlist":["filehelper"],"min_interval_seconds":3,"max_per_minute":10}`。P4 获取明确授权并接管后才一次性加入 <OWNER_WXID>，建议调整为 1 秒、20 条/分钟。保留已有 filehelper 授权但桥不访问它，说明速率影响其他发送者。若未授权全局调整则按实际 3/10 限流并标记目标受限。`cli/wxexport:271-302,305-356,740-744` 仅提供名单和开关命令，未提供速率设置命令。部署时读取并校验旧值、备份、检查无并发修改、同目录 0600 临时文件 fsync 后原子替换并重读。daemon 只读，绝不临时 add/remove。
- **优先级**。单发件 worker，每次只取一条可发记录，ACK（0）优于控制/审批/安全提醒（1）、结果分段（2）、媒体（3），同级 FIFO，先满足同一输出依赖。ACK 到来要打断低优先级的等待并重新选队，不中断已开始的 HTTP。过去 60 秒总受理加未决尝试按保守口径计，20 中预留 4 给 ACK，非 ACK 仅在总计 <16 且无待发 ACK 时发。其他额度 M 预留 `max(1,ceil(M/5))`，M=1 时只在 ACK 队列为空才借空闲槽。预留是本桥行为，不能预留服务端时间或阻止别的客户端。
- **截止点**。冷却从收到上次成功响应时的单调时钟保守起算。最早发出时间取同聊上次完成加间隔、全局最早可用槽和服务端 retry 截止的最大值。即便只剩 250 ms 也用一次性 deadline 等完再发，不向上睡整秒。若已耗 200 ms、剩余冷却 800 ms，发送还需 300 ms，则记预计违约，按最早合法时刻发送。收到 429 按响应时刻加 retry_after_seconds 再排一次，连续第二次失败挂起并报告。重启按持久账保守重建，时钟异常冻结发送待核。ACK 无额度时保留排队，过期超过 10 分钟转待核。严禁伪造已收到。
- **顺序**。`ACK_PENDING → QUEUED → RUNNING` 仅由 ACK 被受理或精确对账成功触发。排队提示给出当时位置。任一在途媒体、业务线程拥堵、账号变化、休眠、网络同步、未知回执或连续指令都能打破硬 1 秒。记录全部样本及分桶原因，不能删除超标样本来计算总体指标。

## 6. SQLite v1 持久契约

`~/.local/share/wxremote-bridge/state.sqlite3`，父目录 0700，umask 077，库、WAL、SHM 与备份 0600。单写队列，连接开启 foreign_keys、busy_timeout、synchronous，文件库初始化检查 journal_mode 实际为 WAL。所有时间列后缀 `_ms` 为 UTC Unix 毫秒，`_s` 为 Unix 秒。进程内等待用单调钟，重启用落盘时间保守重建。外部 I/O 在事务外。依据 [SQLite 隔离](https://www.sqlite.org/isolation.html) 和 [部分唯一索引](https://www.sqlite.org/partialindex.html)。

```sql
PRAGMA foreign_keys=ON;
PRAGMA busy_timeout=2000;
PRAGMA journal_mode=WAL;
PRAGMA synchronous=FULL;
BEGIN IMMEDIATE;
CREATE TABLE sources(
  account_id TEXT NOT NULL, chat_id TEXT NOT NULL, bound_root TEXT NOT NULL,
  anchor_svr TEXT, epoch TEXT, auth_state TEXT NOT NULL DEFAULT 'UNVERIFIED',
  baseline_s INTEGER, scan_hi_s INTEGER, gap_s INTEGER, cursor TEXT,
  paused INTEGER NOT NULL DEFAULT 0 CHECK(paused IN (0,1)),
  voice_fence INTEGER NOT NULL DEFAULT 0 CHECK(voice_fence IN (0,1)),
  away_until_ms INTEGER, away_scope TEXT,
  PRIMARY KEY(account_id,chat_id)
);
CREATE TABLE inbox(
  msg_id INTEGER PRIMARY KEY, account_id TEXT NOT NULL, chat_id TEXT NOT NULL,
  svr_id TEXT CHECK(svr_id IS NULL OR (svr_id GLOB '[1-9]*'
    AND svr_id NOT GLOB '*[^0-9]*')),
  shard TEXT CHECK(shard IS NULL OR length(shard)>0),
  local_id INTEGER CHECK(local_id BETWEEN 1 AND 4294967295),
  sort_seq TEXT NOT NULL, create_s INTEGER NOT NULL, msg_type INTEGER NOT NULL,
  sender_id TEXT NOT NULL, is_self INTEGER NOT NULL CHECK(is_self IN (0,1)),
  body_sha TEXT NOT NULL, body_ref TEXT, disposition TEXT NOT NULL,
  seen_ms INTEGER NOT NULL, merged_into INTEGER REFERENCES inbox(msg_id),
  FOREIGN KEY(account_id,chat_id) REFERENCES sources(account_id,chat_id),
  CHECK(svr_id IS NOT NULL OR (shard IS NOT NULL AND local_id IS NOT NULL)
    OR disposition IN ('OBSERVED','QUARANTINE','BASELINE','MERGED','SUSPECT','ECHO'))
);
CREATE UNIQUE INDEX inbox_svr ON inbox(account_id,chat_id,svr_id)
  WHERE svr_id IS NOT NULL;
CREATE UNIQUE INDEX inbox_local ON inbox(account_id,chat_id,shard,local_id)
  WHERE shard IS NOT NULL AND local_id IS NOT NULL;
CREATE INDEX inbox_window ON inbox(account_id,chat_id,create_s,local_id);
CREATE TABLE tasks(
  task_id TEXT PRIMARY KEY NOT NULL, account_id TEXT NOT NULL, chat_id TEXT NOT NULL,
  origin_msg INTEGER UNIQUE REFERENCES inbox(msg_id), mode TEXT NOT NULL
    CHECK(mode IN ('remote','desktop','away')),
  cwd TEXT NOT NULL, workspace TEXT NOT NULL, model TEXT NOT NULL,
  conversation_id TEXT UNIQUE, state TEXT NOT NULL, cancel_ms INTEGER,
  focus_until_ms INTEGER, created_ms INTEGER NOT NULL, updated_ms INTEGER NOT NULL,
  FOREIGN KEY(account_id,chat_id) REFERENCES sources(account_id,chat_id)
);
CREATE UNIQUE INDEX one_focus ON tasks(account_id,chat_id) WHERE focus_until_ms IS NOT NULL;
CREATE TABLE turns(
  turn_id TEXT PRIMARY KEY NOT NULL, task_id TEXT NOT NULL REFERENCES tasks(task_id),
  seq INTEGER NOT NULL, input_msg INTEGER UNIQUE REFERENCES inbox(msg_id),
  callback_id TEXT UNIQUE REFERENCES decisions(decision_id),
  conversation_id TEXT, state TEXT NOT NULL, write_root TEXT,
  owner_epoch TEXT, pid INTEGER, pgid INTEGER, start_identity TEXT,
  started_ms INTEGER, deadline_ms INTEGER, exited_ms INTEGER, exit_code INTEGER,
  result_ref TEXT, UNIQUE(task_id,seq), UNIQUE(task_id,turn_id)
);
CREATE UNIQUE INDEX one_live_turn ON turns(task_id)
  WHERE state IN ('STARTING','RUNNING','STOPPING','UNCERTAIN');
CREATE UNIQUE INDEX one_writer ON turns(write_root)
  WHERE write_root IS NOT NULL AND state IN ('STARTING','RUNNING','STOPPING','UNCERTAIN');
CREATE TABLE decisions(
  decision_id TEXT PRIMARY KEY NOT NULL, request_id TEXT NOT NULL UNIQUE,
  task_id TEXT NOT NULL, turn_id TEXT NOT NULL, conversation_id TEXT NOT NULL,
  version INTEGER NOT NULL CHECK(version>0), question_ref TEXT NOT NULL,
  options_json TEXT NOT NULL, multiple INTEGER NOT NULL CHECK(multiple IN (0,1)),
  route TEXT NOT NULL CHECK(route IN ('SOCKET','HANDOFF','CALLBACK','HOLD')),
  state TEXT NOT NULL CHECK(state IN ('PENDING','ANSWERED','DELIVERING','CONSUMED',
    'EXPIRED','CANCELLED','REJECTED','UNCERTAIN')),
  wait_until_ms INTEGER, expires_ms INTEGER NOT NULL, handoff_ms INTEGER,
  answer_msg INTEGER UNIQUE REFERENCES inbox(msg_id), selected_json TEXT,
  delivery_id TEXT UNIQUE, consumed_ms INTEGER,
  FOREIGN KEY(task_id,turn_id) REFERENCES turns(task_id,turn_id),
  UNIQUE(turn_id,version)
);
CREATE TABLE outbox(
  out_id TEXT PRIMARY KEY NOT NULL, account_id TEXT NOT NULL, chat_id TEXT NOT NULL,
  task_id TEXT REFERENCES tasks(task_id), turn_id TEXT REFERENCES turns(turn_id),
  decision_id TEXT REFERENCES decisions(decision_id), cause_msg INTEGER REFERENCES inbox(msg_id),
  logical_key TEXT NOT NULL, part INTEGER NOT NULL CHECK(part>0),
  kind TEXT NOT NULL, priority INTEGER NOT NULL CHECK(priority BETWEEN 0 AND 3),
  depends_on TEXT REFERENCES outbox(out_id), marker TEXT NOT NULL UNIQUE,
  payload_ref TEXT NOT NULL, payload_sha TEXT NOT NULL, payload_bytes INTEGER NOT NULL,
  state TEXT NOT NULL CHECK(state IN ('PENDING','SENDING','ACCEPTED','RECONCILED',
    'UNKNOWN','BLOCKED','FAILED','CANCELLED')),
  created_ms INTEGER NOT NULL, due_ms INTEGER NOT NULL, accepted_ms INTEGER,
  echo_msg INTEGER UNIQUE REFERENCES inbox(msg_id), receipt_svr TEXT, error_code TEXT,
  FOREIGN KEY(account_id,chat_id) REFERENCES sources(account_id,chat_id),
  UNIQUE(account_id,chat_id,logical_key,part)
);
CREATE INDEX ready_out ON outbox(state,priority,due_ms,created_ms);
CREATE UNIQUE INDEX out_svr ON outbox(account_id,chat_id,receipt_svr)
  WHERE receipt_svr IS NOT NULL;
CREATE TABLE attempts(
  out_id TEXT NOT NULL REFERENCES outbox(out_id), attempt INTEGER NOT NULL,
  epoch TEXT NOT NULL, start_ms INTEGER NOT NULL, finish_ms INTEGER,
  outcome TEXT NOT NULL, retry_ms INTEGER, PRIMARY KEY(out_id,attempt)
);
CREATE TABLE leases(
  batch TEXT PRIMARY KEY NOT NULL, owner_epoch TEXT NOT NULL, kind TEXT NOT NULL,
  relative_path TEXT NOT NULL UNIQUE, out_id TEXT REFERENCES outbox(out_id),
  not_before_ms INTEGER NOT NULL, state TEXT NOT NULL
);
PRAGMA user_version=1;
COMMIT;
```

**实现约束**。迁移只在空库执行一次，未知版本只读停机。`*_ref` 是私有受控对象 ID，写对象先落盘、提交后按引用回收，禁止任意路径。正文、音频、问题详情与结果仅保留执行业务必需期，终态 24h 后清内容，保留最小身份、对账和消费墓碑。清理在启动、终态和已登记到期事件执行。没有 ID 的观察重读时只更新同批相同位置的候选集合，不为猜测的键建立唯一索引。合并只允许未消费临时行，先转移引用、释放被合并记录的唯一键并写 merged_into，再补全主行，任何冲突整笔回滚隔离。

- 写事务重验来源代次、暂停、任务归属、输入 disposition 和有效期。所有跨表 ID 必须回连相同 task、turn、source 和 conversation，不能只信外键存在。`logical_key` 分别取 `ack/<msg_id>`、`decision/<id>/<version>`、`result/<turn_id>`、`gate/<turn_id>/<类别>`、`control/<msg_id>`，后者含错误提示。多段用 part、depends_on 链接，前段未受理不发后段。等待中的媒体依赖说明消息。
- 单写事务 `BEGIN IMMEDIATE` 内以旧 state、route、version、expires_ms、cancel_ms 做条件更新，要求影响恰一行，再插入后续动作。崩溃恢复保留 STARTING/RUNNING/STOPPING 为 UNCERTAIN 并保留工作树占用，先核宿主状态。`DELIVERING` 未有明确消费证据转 UNCERTAIN，绝不能重新入队。已完成任务只恢复未投递 outbox。不得使用 REPLACE 覆写已执行输入。

## 7. P2 执行与 P3 决策闭环

### 7.1 任务和进程

**[主会话实测]** `agy` 1.6.5 的 models 含 Neon 和 Carbon。指定 Neon 组合首轮 RC 0、12.4 s、SUCCESS、request-review，第二轮指定原完整会话，RC 0、num_turns=2、正确回忆随机值。当轮约 5.15 s，报告 duration_seconds=32.46 为累计值，不能当本轮耗时。这里只采信此组合，不推断桌面会话能由 CLI 恢复。依据 [Antigravity 无头协议](https://antigravity.google/docs/cli/headless/)。

```sh
"$HOME/.local/bin/agy" --model gemini-pro-orchestrator-neon \
  --sandbox --settings '{"agentMode":"","toolPermission":"request-review"}' \
  --input-format stream-json --output-format stream-json \
  --print-timeout 60s --disable-slash-commands
```

- 上面是验证参数。正式轮次拟以 30m 替换 60s，另测超时。使用固定绝对程序、允许的工作树和参数数组，禁 shell、`-p`、`--continue`、自动换模型或续接失败新开。首轮无 conversation 参数，之后只加 `--conversation <已存完整 ID>`。stdin 一行 `{"event":"user","message":{"content":"检查授权目录中的测试结果"}}` 后关闭。敏感信息不进 argv、日志、例外正文或微信。规则以外还要在宿主权限层限制直接微信调用和文件外发，未能限制则不开放无人值守执行。
- 并发排干 stdout/stderr，有界逐行解码。顶层 `event=init` 的 `conversation_id` 立即写入，核 `init.model, init.permission_mode, cwd`，如具体构建另有嵌套 ID 则要求一致，实测样本留脱敏 fixture。`step_update` 只取主回合进度和拒绝信息。`result.conversation_id` 必须一致，检查 status、response、工具错误、stderr 的软拒绝、退出码和任务验收，不能仅凭 RC 0。缺 init/result、重复冲突、跨会话、执行结果未知一律停在待核。宿主门禁转 WAITING_DESKTOP，同回合同类只给一条脱敏提示。
- `QUEUED → STARTING → RUNNING → SUCCEEDED | FAILED | WAITING_USER | WAITING_DESKTOP | TIMED_OUT | CANCELLED | UNCERTAIN`。执行和投递分别显示。默认全局最多 2 轮、每会话 1 轮、同一规范化工作树最多 1 个写轮，权限不明按写算。每次调度重验取消与 ACK。保存可恢复业务摘要，不复制旧桥的全局 conversation。成功结果只采集脱敏最终文字或 `{"kind":"result","text":"完成","artifacts":[{"kind":"image","id":"artifact-1"}]}`，产物必须在本次受控清单内。
- [Python 3.9 subprocess](https://docs.python.org/3.9/library/subprocess.html) 启动 `Popen(start_new_session=True,close_fds=True)`，不继承桥锁、IPC 或敏感环境。写 STARTING 后启动，记本次归属、PID、PGID、进程启动身份。启动与 cancel 竞争时登记后立即重查。取消事务置 cancel_ms、取消未启动回合及未发执行通知、作废审批和回调、唤醒工具。仅对仍核实属于该轮的独立进程组发 SIGINT，5 秒后仍活发 SIGTERM，再等 5 秒才对已核验的残留组 SIGKILL，wait 回收并检查子进程。超时相同。进程身份不明、已脱组、共享服务仍可能运行或外部副作用未证实时报告停止未确认，禁重跑，绝不按名字杀进程。取消后的迟到输出不得恢复任务。

### 7.2 `wx-ask` 与 `wx_ask`

`~/.local/bin/wx-ask --json` 只从 stdin 读一个 UTF-8 JSON 对象。私有 `~/.local/share/wxremote-bridge/ask.sock` 用 AF_UNIX/SOCK_STREAM，目录 0700、socket 0600，同 UID peer 校验，单行 NDJSON ≤16 KiB，拒绝重复键、未知字段和超限值。持锁进程仅清自身已失活的 socket。一次连接一个请求，daemon 阻塞等事件时仍能处理其他连接和取消。**CLI 只收业务参数，下面的绑定字段由可信适配器补入**，不得从模型参数、微信正文或任意环境变量直接认领任务。会话环境如 `ANTIGRAVITY_CONVERSATION_ID` 只能作线索，需核已登记 peer、回合、完整会话以及宿主私有通道的每轮授权。不能验证、沙盒禁止访问或 MCP 共享进程无法绑定时禁用 A 路，使用 B 路或回桌面。不传递微信 token。

```ndjson
{"v":1,"op":"ask","request_id":"req-1","task_id":"T7K8R3P","turn_id":"turn-1","conversation_id":"00000000-0000-4000-8000-000000000001","version":1,"question":"是否执行本地测试？","scope":"当前工作树，仅离线测试","options":[{"id":"1","label":"执行"},{"id":"2","label":"停止","reject":true}],"multiple":false,"timeout_seconds":90}
{"v":1,"op":"pending","request_id":"req-1","decision_id":"A8K2M5Q","version":1,"expires_ms":1798626400000}
{"v":1,"op":"result","request_id":"req-1","decision_id":"A8K2M5Q","version":1,"status":"answered","selected":["1"],"delivery_id":"d-1"}
{"v":1,"op":"received","request_id":"req-1","delivery_id":"d-1"}
```

- 顺序为适配器请求、daemon 登记通知、daemon 最终答复、适配器确认收到。pending 不写到 CLI stdout。request_id 在同一绑定和相同载荷下幂等，内容不同报 conflict。每次重问递增 version 且换新审批号，旧号失效。question ≤500 字、scope ≤300 字、2–8 个唯一数字选项、label ≤80 字、无默认同意。拒绝项不能与其他选择并用。仅在问题已投递、版本合法、未取消未过期时认领答复。
- CLI stdout 仅最终 JSON。`answered` 退出 0，`rejected/cancelled` 退出 2，`timeout/expired/handoff` 退出 3，`unavailable/unauthorized/conflict/uncertain` 退出 4。非 answered 的 selected 为空，不能用于批准。封装器收到帧不证明模型已消费，回程断线或提交结果不明冻结在 HOLD，不能同时启用 Callback。
- 可选 MCP 以 [stdio 传输](https://modelcontextprotocol.io/specification/2025-11-25/basic/transports) 和 [tools/call](https://modelcontextprotocol.io/specification/2025-11-25/server/tools) 为基线，协商双方支持的协议版本，`initialize → notifications/initialized → tools/list → tools/call`。只暴露 `wx_ask`，inputSchema 是上述业务六字段对象，additionalProperties=false，绑定来自受信任宿主，stdout 只写 JSON-RPC。示例中的 content 与 structuredContent 传同一结果。拒绝属于业务结果，协议/工具执行错误按协议分别返回 error/isError，不当同意。

```ndjson
{"jsonrpc":"2.0","id":7,"method":"tools/call","params":{"name":"wx_ask","arguments":{"question":"是否执行本地测试？","scope":"当前工作树，仅离线测试","options":[{"id":"1","label":"执行"},{"id":"2","label":"停止","reject":true}],"multiple":false,"timeout_seconds":90}}}
{"jsonrpc":"2.0","id":7,"result":{"content":[{"type":"text","text":"{\"decision_id\":\"A8K2M5Q\",\"status\":\"answered\",\"selected\":[\"1\"]}"}],"structuredContent":{"decision_id":"A8K2M5Q","status":"answered","selected":["1"]},"isError":false}}
```

### 7.3 A 路阻塞与 B 路异步 Callback 互斥

1. A 路登记 `SOCKET/PENDING` 和问题 outbox 后挂起。阻塞时长取请求值、120 秒、实测宿主工具上限减 5 秒、回合剩余减 10 秒的最小值。上限未知或剩余不足，直接用 B 路。审批业务有效期独立，默认最多 24h，受任务和 away 过期时间限制。CANCEL、明确拒绝和业务过期均终结，不能转成同意。
2. 合法 `#A…` 在一个事务中把对应 PENDING 条件更新为 ANSWERED，写 answer_msg、已验证选项和回执。拒绝项改 REJECTED，不排续跑。重复答案更新 0 行。答复的确认消息也由桥排队，需执行续跑的答复先过第 5 节 ACK 门禁，冷却跨过工具截止点时走安全交接。A 路仅能以 `route=SOCKET AND state=ANSWERED` 抢占到 DELIVERING，先提交 delivery_id 才写 socket。收到 received 后记录消费，不再调第二个 agy。崩溃时不确定是否已发字节则 HOLD/UNCERTAIN。用户取消优先禁止后续执行，即使字节已送达也需中断在途轮次。
3. **工具等待截止不等于业务批准或过期**。截止处理只能把 `SOCKET + (PENDING 或 ANSWERED)` 条件改成 HANDOFF，失去竞争者不发帧、不建回合。仅在可证明从未向工具发送答案时通知 handoff，工具应停止本轮并输出绑定原 decision_id/version 的交接结果。尚无可靠交接协议的客户端返回 timeout 并冻结，禁止自动续跑。HANDOFF 期间收到的答案只落库。需同时具备原 CLI 输出明确交接、完整 ID、原轮已退出且无执行残留，才改 CALLBACK。意外断连、无终态、交接不一致或桌面会话无法证实可恢复则 HOLD。handoff 不新建第二个问题。
4. 直接 B 路只接受最终 response **完整**匹配限定结构，禁止扫描自由文本。示例 `{"kind":"needs_input","question":"是否继续测试？","scope":"本地离线测试","options":[{"id":"1","label":"继续"},{"id":"2","label":"停止","reject":true}],"multiple":false}`。原轮退出后在同一事务登记 CALLBACK/PENDING、问题和 WAITING_USER，释放执行槽。A 路交接使用 `{"kind":"handoff","decision_id":"A8K2M5Q","version":1}`，复用已有记录。不能同时发起两条路线。
5. B 路只在 `CALLBACK/ANSWERED`、原轮可恢复、账号有效、没有暂停取消且未过期时，一笔事务将其变为 DELIVERING、插入唯一 `turns.callback_id` 并登记消费。排队成功可置 CONSUMED，表示**续跑权已用**。未启动崩溃恢复同一 QUEUED，已 STARTING 则核查。启动前再查取消与到期。stdin 仅携带原问题、范围、版本、核验过的选项及「仅对此业务选择有效」，仍以同一 cwd、模型、完整会话 ID 和沙盒运行。用户答复不得变成 shell 或宿主授权。测试必须同时覆盖 A 赢、交接赢、交接期间答复、写出无确认、到期同刻和取消后迟到。

### 7.4 模式和全局文件

P4 才安装 `~/.gemini/config/rules/wx-remote.md`（`trigger: always_on`）与 `~/.gemini/config/skills/wx-remote/SKILL.md`。规则只声明边界，技能给出工具协议、错误码和回桌面文案。`remote` 默认推 ACK、必要业务决策和最终结果。`desktop` 保持原交互、零额外通知。`away` 仅用户显式开启，对登记且获准的桌面会话有效，以到期事件或 off 撤销，未登记会话不自动加入。桌面只用经验证 A 路，未证 CLI 可恢复前禁止 B 路接管。

现有 `~/.gemini/config/hooks.json` 内 `icard-safety-guard`、`codex-review-guard`、`swarm-guard` 全保留，默认不改。仅当有必要且获授权时，按 [官方 Hook 生命周期](https://antigravity.google/docs/hooks/) 增量注册 SessionStart、PreInvocation、Stop 观察器，核对原顺序、内容和失败语义。只做有界注册/通知，不能阻塞 Hook 等微信、改审批或输出自动批准。参见 [全局规则](https://antigravity.google/docs/rules/)。OS、沙盒、客户端工具权限等仅在可观测到阻塞时发一次 `[AG] T7K 需要你回电脑确认安全授权，任务已暂停。`，不能承诺捕获所有弹窗。微信回复不能解除这些门禁。禁发原始工具日志、授权材料、推理过程和未授权文件。

## 8. P4 部署、授权和同锁切换

### 8.1 先验证真正的启动身份

**[主会话实测]** launchctl submit 启动 /usr/bin/python3 读 server.json、列 message、读现有 WAL 全为 EPERM。旧桥 21:40:42 有同类记录，21:41:21 在已授权宿主正常。目录 0700 或交互 shell 成功均不能证明 launchd 获准。EPERM 是权限阻塞证据，单凭 errno 不能区分所有 TCC、容器与 POSIX 原因。参考 [Apple 的容器访问和签名身份说明](https://developer.apple.com/documentation/security/accessing-files-from-the-macos-app-sandbox)、[隐私与安全性授权说明](https://support.apple.com/en-us/149699)、[launchd 用户代理](https://developer.apple.com/library/archive/documentation/MacOSX/Conceptual/BPSystemStartup/Chapters/CreatingLaunchdJobs.html)。

1. 固定 `~/Applications/WXRemoteBridge.app`、bundle ID `com.wxexport.wxremote-bridge`、稳定签名身份和固定入口 `Contents/MacOS/WXRemoteBridge`。首选签名原生宿主持有受保护文件访问和监听，将受限操作封装在同一应用，Python 只收事件和必要业务数据。切勿假定签壳再 exec 系统 Python 会继承权限。若拆进程，原生端限定路径、请求类型和目标，持有发现文件与令牌，拒绝任意文件代理。P1 将 IPC 抽成 `status/export/cleanup/send` 四类操作，P4 通过私有继承管道连接宿主，受控 ZIP 以已验证的只读 FD 或限定数据流交付，Python 不再直接开容器路径。用独立的已授权执行上下文启动 agy，不把新增广泛文件权限扩散给模型或可替换脚本。未做到隔离前不要给通用解释器或整条执行链 FDA。
2. 在系统设置 → 隐私与安全性复核实际应用。先用系统允许的特定目录/应用数据访问，若不足且用户接受广泛访问的影响，由用户在「完全磁盘访问权限」点添加、选固定签名应用、启用并完成系统确认。退出、以**实际 LaunchAgent** 重启自检。签名、安装路径或子进程变化重验。签名和 FDA 都不能替代实测。严禁修改 TCC 数据库、代点、放宽沙盒或自动提升。
3. `~/Library/LaunchAgents/com.wxexport.wxremote-bridge.plist` 使用展开后的绝对 ProgramArguments，RunAtLoad=true，KeepAlive=false，ThrottleInterval=30，无 StartInterval/StartCalendarInterval。初次用同一可执行文件和启动方式进 `preflight-only`，不获生产锁、不读消息、不进行发送。部署健康检查的 `loaded` 只看 launchd 注册，`running` 另验本次 PID 与启动代次，`lock_owned` 另验生产锁，`access` 在真正执行访问的进程内测状态文件读取、目录枚举、已有 db/WAL 只读 open 后 close、vnode/FSEvents 启动和 staging/upload 可用性。WAL 尚未创建记 missing，不误报 EPERM。需要临时创建文件的写测试仅在后续获准 P4 中做。health 通过本机 socket 取，失败时另写 0600 原子状态快照，带本次启动 ID，拒绝陈旧成功记录。
4. `health --json` 分列 `loaded, running, lock_owned, access, watcher, ipc, identity, policy, last_error, checked_at`。`access=tcc_blocked` 或普通权限拒绝时关闭消费端，只在状态转移时本地提示一次，停在本地控制口等显式 recheck，或退出且不自动重启。`loaded=true` 不能推出 healthy。微信退出为 offline，未登录为 wait_login，名单未开为 policy_blocked。只有全部生产条件通过才标 ready。
5. 若独立授权仍失败，bootout 新代理并验证无持锁实例，在已有合法容器权限的宿主**前台**运行同一 `wxremote run --foreground`，先自检再争同一把锁。保留所有安全约束，明确依赖宿主存活，不能声称已实现独立常驻。两个入口都不通则保持停用。连续两败停止重试。

### 8.2 旧桥风险与接管顺序

| 已核旧行为 | 影响 |
|---|---|
| `旧桥:27-47,114-151,541-569` 两通道、全局 conversation、30 轮轮换，状态在 `~/.config/wxexport/remote_bridge_state.json` | 旧状态只备份参考，不直接迁移会话或执行历史 |
| `旧桥:307-344,347-351,404-429,585-620` 临时增删名单、先推 max local_id、回复后刷新水位、按预览判断、仅认两种 AI 头 | 同秒同文、执行期间来信、异常退出都有跳过风险。旧桥不认 `[AG]`，新桥开始输出后直接回滚会自触发 |
| `旧桥:354-396,431-478,527-529,557-582` 失败可能改新会话再跑，正文进 argv/日志，非文字也拼入提示 | 拒绝继承这些行为。旧桥 paused 也会读取和推进，不能拿它当安全交接锁 |
| `旧桥:623-666` `bridge.lock` 非阻塞排他 flock，SIGTERM/SIGINT 只置停止标志，锁冲突退出码也可为 0 | 检查真实锁主和在途任务，不能凭退出码、脚本名或历史 PID 断定已停 |

**仅供 P4 获准后执行，P0 不操作 PID 66231。**

1. 独立 mock 验收、真实启动身份只读预检、核对已有账号与媒体样本在先，需新发消息的验证移到接管后。旧桥仍活时不发送任何试验微信指令，不启动第二消费者。记录新旧文件校验和、服务启动来源、持锁进程启动身份和待执行工作，备份旧入口、状态、策略和受影响配置。新程序先装版本化位置，禁止就地改正在使用的入口。
2. 安排无新指令交接窗，记录起点，确认旧 agy、发送、临时名单操作及 finally 均结束。停旧自动拉起来源，复核同一 UID、可执行路径、启动时间、锁主后只对已核身份请求优雅停止。等待退出，未释放则中止切换，不强杀。绝不删除或替换 `~/.local/share/wxremote-bridge/bridge.lock` 的 inode。新程序持同文件非阻塞排他 flock 至全部 worker 停止，失败退出且不碰生产状态。前台与 launchd 使用同一锁，交接期间每时刻至多一个消费者。
3. 拿锁后再读旧状态终值、确认策略未被旧桥临时恢复。新桥先处于 disabled，挂监视、建基线、核对交接窗迟到项，仅列摘要待用户核对，既不丢弃未知项也不自动执行。按第 5 节在授权范围内一次性配置，先完成本人 dry-run 和身份核对，再开启消费及获准的真实收发。成功后才切换安装入口，核新锁主、单实例、零周期调用和三个 guard 保持。任一门禁失败维持停用。
4. 回滚先停新入口的自动启动和任务，排空或冻结待核，等待同锁释放。只在当前配置仍是本次写入值时恢复备份，保留外部新增修改、SQLite 与隔离清单。**已有 AG 文本或媒体发出后禁止直接重启旧桥**。先确认没有未知或迟到回声，按两通道重新核对水位与缺口，在获准维护窗口离线重建安全基线并复核。若无法证明不会误消费就保持双停，仅恢复文件。未产生新输出也需核对交接窗与旧入口授权后才恢复，绝不复用陈旧 PID。

## 9. 媒体提交合入后可选的原生增强

这些是**建议新增**的兼容能力。P1–P4 在进程外按 v1 可做离线闭环。若要求无人值守时强账户认证、可靠语音归属或可重放增量，对应增强即成为这些指标的放行前置。不能从现有内存对象或目录猜字段。后续独立变更限于 `src/ipc_server.hpp`、`src/ipc_server.mm`、`src/wechat_bridge.hpp`、`src/wechat_bridge.mm` 及 `cli/wxexport` 的能力展示，保留原有鉴权、guard、白名单和全局限流。

1. `GET /v1/status` 增加 `account_id:string|null, account_epoch:string|null, login_state:ready|logged_out|unknown, capabilities:string[]`。真实绑定从当前有效登录上下文取得，登录切换必须换代，探测超时为 unknown。每次读、导出和写请求携带期望账号及代次，在对应业务操作同一登录上下文内核验，错配返回 409 `account_changed` 且无发送副作用。仅提前查一次 status 仍有竞态。
2. `GET /v1/messages?chat_id=<OWNER_WXID>&limit=200&cursor=…`，首查可传 `since`，limit 1–500，只允许精确授权目标。返回示例中的 ID 均为字符串，缺失取 null。游标不透明，绑定账号、代次、会话和稳定提交顺序，必须覆盖迟到消息及 ID 回填，重复读取同一页可安全去重。失效返回 410 cursor_expired，退回重叠补读。若生产端仅能按时间排序，明确能力为 best_effort，不能承诺重放。无 ZIP、无媒体提取、无姓名解析的热路径。

```json
{"ok":true,"account_id":"<OWNER_WXID>","account_epoch":"e2","chat_id":"<OWNER_WXID>","messages":[{"svr_id":"9223372036854775806","shard":"message_1","local_id":"27","sort_seq":"9007199254740993","create_time":1798540012,"sender_id":"<OWNER_WXID>","is_self":true,"type":1,"sub_type":0,"text":"帮我检查测试结果","origin":"unknown","client_msg_id":null}],"next_cursor":"c2","has_more":false}
```

3. `/v1/send`、`/v1/send-voice`、`/v1/send-media` 接受 `client_msg_id`，同账号、会话、幂等键、相同载荷返回已有结果，不同载荷 409。保留既有字段，增加 `account_id, account_epoch, client_msg_id, shard, local_id, svr_id, delivery_state`，状态至少区分 accepted、confirmed、unknown。ID 未分配返回 null，借增量回填可信来源 origin（bridge/user/unknown）与 client_msg_id。若只能同步返回 null 且无后续关联，仍需隔离。幂等持久化与实际提交之间的未决窗口必须可查询或保守返回 unknown，不能凭 HTTP 重试声称恰好一次。
4. 独立 ACK 配额、轻量读接口和提交后通知只能改善延迟。是否增加必须由 P4 数据决定。即便回执增强也不会赋予图片、原生语音文本前缀，更不保证手机网络往返 1 秒。

## 10. P1–P4 文件与验收命令

以下为**待各阶段实现的文件与命令契约**，从独立工作树根执行。P0 不创建这些文件、不启动任何 daemon、launchctl 作业或真实 IPC。新代码支持系统 Python 3.9，监听器仅系统框架，媒体工具单独探测。P1–P3 全程可在微信未登录、旧桥运行时完成隔离验收。

### P1 事件、身份、持久化与 ACK

- `cli/wxremote` 负责 run、doctor、health、reconcile 和紧急停用。`remote/__init__.py`、`remote/daemon.py` 负责状态与生命周期，`remote/native/watch.m`、`remote/event_source.py` 负责事件与恢复。`remote/wechat_client.py` 实现服务发现、v1 HTTP、验证 ZIP 和能力判断，`remote/identity.py` 核对来源，`remote/protocol.py` 解析和封装，`remote/schema.sql`、`remote/store.py` 实现第 6 节，`remote/outbox.py` 实现限流和对账。`config/wxremote.example.json` 默认本人、禁发送。`scripts/build_remote_watch.sh` 只构建 helper。
- `tests/remote/mock_ipc.py`、`tests/remote/harness.py`、`tests/remote/test_p1_events.py`、`tests/remote/test_p1_store.py`、`tests/remote/test_p1_ipc.py`、`tests/remote/test_p1_ack.py`。mock 使用伪账号证明。严格 v1 必须有独立拒绝用例。

```sh
mkdir -p build/remote
/usr/bin/clang -arch arm64 -fobjc-arc -fblocks -Wall -Wextra \
  -framework Foundation -framework AppKit -framework CoreServices \
  remote/native/watch.m -o build/remote/wxremote-watch
WXREMOTE_TEST_ONLY=1 /usr/bin/python3 -B -m unittest discover -s tests/remote -p 'test_p1_*.py' -v
/usr/bin/python3 -B tests/remote/harness.py --mock-only --through p1 --watcher build/remote/wxremote-watch --idle-seconds 1800
```

**通过条件**。初始化完成后清计数，真实空闲 30 分钟新增微信请求 0、无周期醒来，报告 helper 与 daemon 进程 CPU 时间差及采样时长。写 mock WAL 原位等长覆盖、截断、rename、删除重建、SQLite checkpoint、新分片、server 原子换代、唤醒，注入 dropped、乱序、管道断裂，全部能补读或明确报 GAP。模拟 100 条带指令样式回声误执行 0，两条同文异 ID 各一次。首次历史、错误账号、群聊、filehelper、缺 shard 且服务器 ID 为零、破损 ZIP 不启动。校验限流边界、ACK 先于执行、迟到 HTTP 和断电无盲重发。

### P2 独立会话、语音、结果与取消

- `remote/scheduler.py`、`remote/agy_runner.py`、`remote/media.py`、`remote/native/speech.swift`、`scripts/build_remote_speech.sh`，复用 P1 出站和存储。`tests/remote/fake_agy.py`、`tests/remote/test_p2_runner.py`、`tests/remote/test_p2_media.py`、`tests/remote/test_p2_cancel.py`。

```sh
/bin/bash scripts/build_remote_speech.sh --output build/remote/wxremote-speech
WXREMOTE_TEST_ONLY=1 /usr/bin/python3 -B -m unittest discover -s tests/remote -p 'test_p2_*.py' -v
/usr/bin/python3 -B tests/remote/harness.py --mock-only --through p2 --watcher build/remote/wxremote-watch --faults runner,media,cancel
```

**通过条件**。假 agy 验参数、输入、双任务不同 ID、显式续聊和 60 秒边界不串线。模拟 stderr 洪流、RC 0 软拒绝、init 后崩溃、续接失败、无主进程残留的取消。SILK、OPUS、截断包、转写空、语音回声、无 upload_dir、附件越界、上传失败、媒体占槽和清理均有断言。发送失败不重跑已完成任务。

### P3 审批和异步交接

- `cli/wx-ask`、`remote/ask_server.py`、`remote/decisions.py`、`integrations/antigravity/wx_ask_mcp.py`（可选 stdio），`tests/remote/test_p3_socket.py`、`tests/remote/test_p3_callback.py`、`tests/remote/test_p3_mcp.py`。

```sh
WXREMOTE_TEST_ONLY=1 /usr/bin/python3 -B -m unittest discover -s tests/remote -p 'test_p3_*.py' -v
/usr/bin/python3 -B tests/remote/harness.py --mock-only --through p3 --watcher build/remote/wxremote-watch --faults socket,handoff,restart
```

**通过条件**。单选、多选、拒绝、无效审批号、跨会话、伪造绑定、问题换版、重复回复、两条路线同时抢占、取消与到期、socket 断连和恢复后，对同一决策 `工具获答次数 + Callback 启动次数 ≤ 1`。合法无故障答复恰为 1。不确定交付为 0 次新增执行并可见待核，验证全链路没有定时 IPC。

### P4 权限、全局集成与切换

- `remote/native/launcher.m`、`remote/native/container_access.m`、`remote/native/Info.plist`、`remote/health.py`、`remote/modes.py`、`config/com.wxexport.wxremote-bridge.plist`、`integrations/antigravity/wx-remote.md`、`integrations/antigravity/SKILL.md`、`integrations/antigravity/hook.py`（默认不注册）、`scripts/install_remote.sh`、`scripts/uninstall_remote.sh`、`scripts/cutover_remote.sh`。`tests/remote/test_p4_deploy.py`、`tests/remote/test_p4_modes.py`、`tests/remote/test_p4_cutover.py`。
- 安装映射按第 7、8 节。签名应用部署于 `~/Applications/WXRemoteBridge.app`，CLI 安装为 `~/.local/bin/wxremote`、`~/.local/bin/wx-ask`。旧 `~/.local/bin/wxremote-bridge` 只在成功切换后另行保存原件并原子切为新入口。卸载不删除状态和历史。dry-run 不写 HOME、不启动服务。

```sh
/usr/bin/plutil -lint config/com.wxexport.wxremote-bridge.plist remote/native/Info.plist
/bin/bash scripts/install_remote.sh --dry-run
/bin/bash scripts/cutover_remote.sh --dry-run
/bin/bash scripts/uninstall_remote.sh --dry-run
WXREMOTE_TEST_ONLY=1 /usr/bin/python3 -B -m unittest discover -s tests/remote -p 'test_p4_*.py' -v
/usr/bin/python3 -B tests/remote/harness.py --mock-only --through p4 --watcher build/remote/wxremote-watch --faults tcc,lock,rollback
```

**通过条件**。模拟 EPERM、无文件、loaded 但不可读、launcher 被拒、旧锁占用、交接中退出、回滚后有 AG 消息、已有 hooks 并发修改。重复事件不重复报错、不并行消费、不误清现有配置。desktop 通知 0，away 自动到期，宿主阻塞同类只告警一次。

**后续真实安装经授权后**，在最终启动上下文用以下只读入口核对。只看脱敏字段，不复制完整 launchctl 环境。第二条只查注册，第三条要求实际进程自检，当前 P0 不执行。

```sh
/usr/bin/codesign --verify --strict --deep "$HOME/Applications/WXRemoteBridge.app"
/bin/launchctl print "gui/$(id -u)/com.wxexport.wxremote-bridge" >/dev/null
"$HOME/.local/bin/wxremote" doctor --recheck --no-send --json
"$HOME/.local/bin/wxremote" health --json
```

### Mock IPC 端到端夹具必须可独立运行

1. 测试进程创建全新 0700 TemporaryDirectory，HOME、配置、运行库、锁、IPC、ask.sock、日志、staging、upload 和 mock message 全在此根。只允许测试生成的 server.json 和目标端点。未声明 mock、路径逃逸、真实 HOME、真实 agy/wxexport、非夹具连接一律使测试失败。允许本机监听时用 127.0.0.1 随机端口和随机测试凭据，禁代理。沙盒禁止 bind 时通过 socketpair/管道接同一 HTTP 编解码器与同一 fake server，另报真实监听与 peer 校验未覆盖，禁止绕过沙盒。
2. harness 启动 mock server、临时 daemon 和指定 helper。先通过合成旧数据建立基线，再更新内存消息账本并写临时 WAL。也能按脚本延迟可见、模拟未登录切登录、status 卡 5/8 秒、409、422、401、429、503、502、热替换端口、回执前回声、发送实际落地后断链。分别模拟 main、媒体版和未来具备账号回执版，断言 v1 不依赖未来字段。export 实际构造 v1 ZIP、manifest、计数和 SHA，cleanup 只删本 job。send 用假单调钟模拟按完成时刻记账及 60 秒窗，产出 type 1 或 type 34 等回声写回同一 mock 账本。
3. fake agy 是本地独立进程，只用合成回合，输出 init/step_update/result 和可控错误，可挂起、生成测试子进程或请求测试 socket。记录 `event → export → commit → send ACK → accepted → agy → result → echo → cleanup` 的单调时序，验证每次回复目标、前缀、编号、执行次数、业务状态和遗留文件。用事务前后、HTTP 前后、socket 写前后和 STARTING 状态边界注入故障，重启复用临时数据库。离线测试以进程退出状态、事件断言、请求计数和残留检查为准，无法绑定真实 socket 的覆盖缺口不得标绿。

## 11. 待微信登录后实测与上线门槛

以下全部待验。先做不发送的身份和权限检查。仅在用户授权且第 8 节已安全接管后做真实发信测试，唯一收件人 <OWNER_WXID>。不得给群、他人或 filehelper 发负例。

| 项目 | 验证证据与失败处置 |
|---|---|
| 身份与重启 | 手机、电脑各自发普通文字和语音，采集脱敏的 is_self、sender_id、status、大整数类型、ID 回填、同秒排序和目录绑定。复核未登录到登录、重启换端口/凭据、睡醒、身份变化。不能确定本人或自动重连身份则关闭执行，不放宽过滤 |
| 覆盖与空闲 | 在专用夹具测 WAL 覆写、checkpoint 和分片，真实微信只被动观察。空闲 30 分钟周期请求 0。对比两端可见消息与消费账，确认导出边界、迟到、忙锁恢复、无自激和临时清理 |
| ACK 与节流 | 先验证正确名单、1/20 的授权和 dry-run。测单条、突发、结果/媒体并发、冷却剩余 <1 秒和超过额度，按第 5 节记录分母、P50/P95/P99、最大值、违约原因和手机端往返。在线额度充足时本地 P99 目标 ≤1 秒，样本不足 100 先列逐条值，不能据少量样本宣称达标，不为凑数刷微信 |
| 消息与媒体 | 真实分段每段有头、普通同文两次、引用不触发、真实 OPUS/SILK 包参数和识别。图片/文件验收须先核 `46a6bab` 发送能力、可读性、回声、上传保留期与最终清理。原生语音必须实证归属且不误触发。前缀例外未定、身份未补强则该项保持阻塞 |
| 执行与审批 | Neon 两任务分别追问、取消和恢复，真实沙盒内验证 wx-ask 可达、peer 绑定、宿主等待上限、异步交接、拒绝和权限阻塞。未验证的桌面续跑或 MCP 不启用，不动现有 guard |
| 部署与回退 | 实际 launchd 上下文通过三个受保护路径和真实 ZIP 访问，核唯一锁主、旧桥不再消费、发信授权范围、离席过期、回滚演练。有阻塞只在已授权宿主运行或保持关闭，不能把 mock 当实机 |

**P0 验证范围**。已按固定版本复核源码及本机 SDK 声明，并在系统 Python/SQLite 内存库执行第 6 节 DDL。验证 64 位文本键保真、同文异 ID、无可靠键禁止消费、分片隔离与 ID 补齐、重复 ACK/回声拒绝、审批条件更新一次、交接后旧路失效、唯一 Callback、外键及完整性。内存库不验证文件 WAL 持久性、掉电恢复或真实进程并发。P1–P4 的文件、测试和安装仍待实施，当前未执行微信探测、模型调用、实发、切换或部署。
