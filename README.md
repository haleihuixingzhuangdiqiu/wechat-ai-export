# wechat-ai-export

> macOS 微信（Apple Silicon / **4.2.1.99 build 270691**）一体化 AI 导出与无头读取工具：
> **一套安装，同时拥有「聊天窗口多选导出 AI ZIP」+「后台无头 CLI 静默获取消息与导出 AI ZIP」**。

[![macOS](https://img.shields.io/badge/macOS-Apple%20Silicon%20(arm64)-black)](#适用环境)
[![WeChat](https://img.shields.io/badge/WeChat-4.2.1.99%20(270691)-07C160)](#适用环境)
[![Mode](https://img.shields.io/badge/Mode-Read--Only%20Local%20IPC-blue)](#安全与只读边界)
[![License](https://img.shields.io/badge/License-MIT-green)](LICENSE)

---

## 核心能力一览

| 能力模式 | 使用方式 | 适用场景 | 核心特性 |
| :--- | :--- | :--- | :--- |
| **1. 窗口多选导出 AI ZIP** | 在微信聊天窗口多选消息，点击底部工具栏「**AI 导出**」 | 人工精选若干条消息打包喂给 AI | 实时预览、原图/WXGF 解码、语音/视频离线转文字、一键生成 AI 友好 ZIP |
| **2. 无头后台导出与白名单发送（CLI）** | 微信最小化/隐藏在后台，终端或 AI Agent 直接调用 `wxexport` | 定时日报/周报、群聊总结、大批量历史归档、接入 Claude/Codex/Antigravity 等 AI Agent | **不弹窗、不抢焦点、无需打开会话、不受 UI 多选条数上限**，毫秒级导出；默认严格只读，支持可选精确白名单发送文本/语音/歌曲/图片/视频/文件 |
| **3. 零轮询微信 ↔ AI 双向遥控桥（`WXRemoteBridge`）** | 给自己发微信消息即可触发本机 Antigravity 任务，并在微信内确认业务选项回调 | 离席手机遥控电脑干活、接收任务结果与入站看图/语音转写、单选审批回调续跑 | **基于 `kqueue + FSEvents` 零轮询事件驱动**（空闲 0 Token）、秒级回执、独立任务会话管理、SQLite 状态机与安全边界隔离，详见 [运维指南](docs/wxremote-ops.md) 与 [协议契约](docs/wxremote-p0-contracts.md) |

### 导出内容：源文件 + 转文字 + 全量溯源（专为分析与溯源设计）

- **图片**：自动调用微信官方逻辑文件接口（`0x40bd384`）透明解密微信 4.2 加密存储（`V2 .dat`）为标准明文 JPG/PNG/GIF/WEBP；若是微信专有 WXGF 格式，**同时保留原始 `.wxgf` 与解码后的 `.png`/`.jpg`**。
- **语音**：自动保留原始 `.silk`（或 `.opus`）+ 解码为标准 16kHz 可播放 `.wav` + **macOS 原生离线语音转文字**（`SpeechAnalyzer` / `SFSpeechRecognizer`，全程离线不上云）。
- **视频**：保留原始 `.mp4` + 自动提取音轨并离线转文字。
- **文件附件**：保留原始文件与原文件名（支持自动解密加密存储）。
- **完整溯源元数据**：每条消息带 `svr_id`、`local_id`、`sort_seq`、`sender_id`、`sender_name`、引用关系 `quote.refer_svr_id` 与 `raw_content`；`manifest.json` 记录 ZIP 内每个文件的 SHA-256 校验值及不可用附件清单。

---

## 工作原理

```mermaid
flowchart LR
    CLI["终端 / AI Agent\nwxexport CLI (Python 3)"] -->|"127.0.0.1 随机端口\n256-bit Bearer Token"| IPC["WXHeadlessExport.dylib\n只读 HTTP IPC 服务"]
    IPC -->|"BusinessLoop 线程派发"| WC["WeChat 4.2.1.99\nwechat.dylib + MultiMediaDyn"]
    WC -->|"BuildCompleteMessageWrapper\n0x40bd384 透明解密 / WXGF"| EXP["媒体处理 + 离线 ASR\nSILK→WAV / Apple Speech"]
    EXP -->|"沙盒临时区流式打包\nSHA-256 校验后自动清理"| ZIP["标准溯源 AI ZIP\nmanifest + md/json/jsonl + attachments"]
    UI["微信聊天窗口多选工具栏"] -->|"WXSelectionProbe + WXAIUI"| ZIP2["交互式多选 AI ZIP"]
```

---

## 适用环境

- **系统**：macOS（Apple Silicon `arm64`，建议 macOS 15+；macOS 26 可直接启用新版 `SpeechAnalyzer` 离线转文字，旧版自动回退 `SFSpeechRecognizer`）
- **微信版本**：macOS 微信 **4.2.1.99（Build `270691`，arm64）**
  - 核对本机微信版本与二进制 UUID：
    ```bash
    /usr/libexec/PlistBuddy -c "Print :CFBundleShortVersionString" -c "Print :CFBundleVersion" /Applications/WeChat.app/Contents/Info.plist
    dwarfdump --uuid /Applications/WeChat.app/Contents/Frameworks/wechat.dylib
    ```
  - 预期输出版本为 `4.2.1` / `270691`，`wechat.dylib` 的 `arm64` UUID 为 `79E0571F-ED41-4320-8A27-C9B8436147C3`（或同构变体 `4C4C4409-5555-3144-A187-FD6B93754F19`）；启动时还会额外核验 35 处指令指纹确保安全。
- **编译工具**：Xcode Command Line Tools（若未安装请先运行 `xcode-select --install`）与系统自带 `python3`。

---

## 快速开始（3 分钟直接跑通）

### 第 1 步：克隆仓库

```bash
git clone https://github.com/haleihuixingzhuangdiqiu/wechat-ai-export.git
cd wechat-ai-export
```

### 第 2 步：退出微信并一键安装

先彻底退出微信（`Cmd + Q`），再执行：

```bash
# 完整安装：窗口多选导出 AI ZIP + 无头后台导出 CLI（推荐）
bash scripts/install.sh
```

脚本会自动完成以下全部流程（无需手动改任何路径或签名）：
1. 检查本机环境与 `/Applications/WeChat.app` 版本及 `wechat.dylib` UUID；
2. 从源码编译 `WXHeadlessExport.dylib`（ARM64 汇编跳板 + ObjC++ 核心 + Swift 离线语音转文字）；
3. **自动备份原版微信**到 `~/WeChat-ai-export-backup/WeChat-4.2.1.99-original.app`（已有备份则保持不动）；
4. 注入多选插件（`WXSelectionProbe.dylib` + `WXAIUI.dylib`）与无头插件（`WXHeadlessExport.dylib`），保留微信所有内置子 Bundle 原签名，动态提取并清理 entitlements 后执行 ad-hoc 重签与 `codesign --verify --strict` 严格验签；
5. 原子替换 `/Applications/WeChat.app`，并将命令行工具软链至 `~/.local/bin/wxexport`。

> **可选模式**：
> - **仅预构建测试，不触碰 `/Applications/WeChat.app`**：`bash scripts/install.sh --stage-only`（产物在 `dist/WeChat-ai-export.app`）
> - **仅安装纯开源无头模块（不含预编译多选 UI）**：`bash scripts/install.sh --headless-only`

### 第 3 步：启动微信并验证

确保 `~/.local/bin` 在 `PATH` 中（可将下一行写入 `~/.zshrc`）：

```bash
export PATH="$HOME/.local/bin:$PATH"
```

打开微信并完成登录（之后可随时 `Cmd + H` 隐藏到后台）：

```bash
open -a /Applications/WeChat.app
```

验证安装成功：

```bash
# 1. 检查无头后台服务状态（logged_in: true 且 35 项指纹校验全绿即就绪）
wxexport status

# 2. 列出最近 20 个活跃会话
wxexport sessions -n 20

# 3. 后台静默导出某个群/好友最近 50 条消息（含原图解密 + 语音/视频转文字）
wxexport export --chat "群名或好友名" --last 50 -o ~/Downloads/chat.zip
```

同时，在任意微信聊天窗口内多选消息，底部工具栏即可直接使用「**AI 导出**」按钮。

---

## `wxexport` 命令行速查

```bash
# 查看服务、微信版本、解码器与登录状态
wxexport status
wxexport status --json

# 列出/搜索会话
wxexport sessions -n 30                       # 按最近消息时间倒序列出前 30 个会话
wxexport sessions -q "项目群" -n 20            # 按名称/ID 模糊搜索
wxexport sessions -n 100 --fast               # 极速列出（跳过最后一条消息预览）
wxexport sessions --include-system            # 包含公众号/系统会话

# 导出聊天记录为溯源 AI ZIP
wxexport export --chat "群名" --last 200 -o ~/Downloads/chat.zip
wxexport export --chat-id "123456@chatroom" --since "2026-12-29 12:00:00" -o ~/Downloads/afternoon.zip
wxexport export --chat "好友名" --since "2026-12-01" --until "2026-12-29" -o ~/Downloads/dec.zip
wxexport export --chat "群名" --since 7d -o ~/Downloads/week.zip

# 高级选项
wxexport export --chat "群名" --last 500 --no-media -o ~/Downloads/text_only.zip   # 纯文本极速导出（约 0.05 秒）
wxexport export --chat "群名" --last 100 --no-asr -o ~/Downloads/no_asr.zip        # 保留媒体源文件但跳过语音/视频转文字
wxexport export --chat "群名" --last 100 --no-download -o ~/Downloads/local.zip    # 仅导出本地已缓存媒体，不触发联网补拉
wxexport export --chat "群名" --last 100 --asr-locale en-US -o ~/Downloads/en.zip  # 指定离线转文字语言（默认 zh-CN）
wxexport export --chat "群名" --last 50 -o ~/Downloads/chat.zip --json             # 输出结构化 JSON 供脚本/Agent 消费

# 可选：后台无头发送纯文本消息（默认关闭，强制精确 chat_id 白名单 + 限流）
wxexport allowlist status                                                          # 查看开关、白名单与限流策略
wxexport allowlist add filehelper                                                  # 仅加入精确 chat_id（严禁模糊群名）
wxexport allowlist enable                                                          # 显式开启发送总开关
wxexport send --chat-id filehelper --text "测试" --dry-run                         # 预检白名单/登录态，不真发
wxexport send --chat-id filehelper --text "你好，来自无头微信"                      # 向白名单精确会话发送纯文本

# 可选：后台无头发送原生绿色语音条（type=34 SILK_V3，支持本机 Apple Silicon 离线声音克隆）
# 1) 一次性准备本机离线克隆环境（需 ffmpeg + uv）：
#    uv venv --python 3.11 ~/.local/share/wxexport-tts-venv
#    uv pip install --python ~/.local/share/wxexport-tts-venv/bin/python mlx-audio pilk soundfile
# 2) 配置你自己的 10~15 秒参考干声（保存在 ~/.config/wxexport/voice_profile/，0600 仅本机）：
wxexport voice-profile set --audio ~/Downloads/my_voice.wav --text "参考录音的对应台词"
wxexport voice-profile status                                                      # 检查声纹配置与环境
wxexport send-voice --chat-id filehelper --text "你好，这是本地克隆的语音" --dry-run # 仅合成+预检，不真发
wxexport send-voice --chat-id filehelper --text "你好，这是本地克隆的语音"          # 本机克隆并发送微信原生绿色语音条
wxexport send-voice --chat-id filehelper --audio ~/Downloads/clip.wav              # 也可直接将任意音频转码为语音条发出

# 可选：后台无头发送原生图片 / 视频 / 文件附件（均走沙盒上传区隔离 + 白名单 + 限流）
wxexport send-image --chat-id filehelper --file ~/Downloads/photo.png              # 发送原生图片（type=3，≤50MB）
wxexport send-video --chat-id filehelper --file ~/Downloads/demo.mp4               # 发送原生视频（type=43，自动探测时长与首帧封面，≤200MB）
wxexport send-file  --chat-id filehelper --file ~/Downloads/report.pdf             # 发送原生文件（type=49/subType=6，可 --name 自定义文件名，≤200MB）

# 可选：本机 ACE-Step 1.5 (Apple Silicon MLX) 生成大师级真旋律 AI 歌曲并发送
# （需预先安装 ACE-Step 1.5 至 ~/.local/share/ACE-Step-1.5，默认发语音条，加 --as-file 可发 48kHz 原声 WAV）
wxexport send-song --chat-id filehelper \
  --prompt "mandopop rock ballad, piano verse, soaring electric guitar chorus, emotional male vocal" \
  --lyrics $'[verse]\n夜色落在窗台\n[chorus]\n就让星河倾泻在这一刻绽放' --duration 48 --dry-run

wxexport allowlist disable                                                         # 一键恢复严格只读
```

> **提示**：当多个会话命中同一个 `--chat` 关键字时，工具会返回候选列表并提示改用唯一的 `--chat-id`，不会误导导出错误会话。

---

## 导出 ZIP 目录结构

```text
chat.zip
├── manifest.json            # 全局元数据、所有文件 SHA-256 校验清单、unavailable_attachments 缺失说明
├── messages.md              # 面向大模型与人类直接阅读的 Markdown（含时间、发送人、ID、引用与转文字）
├── messages.json            # 完整结构化 JSON（便于程序分析）
├── messages.jsonl           # 逐条 JSON Lines（便于流式处理与检索）
└── attachments/
    ├── images/
    │   ├── 00007_svr....jpg          # 已透明解密的标准原图
    │   ├── 00009_svr....wxgf         # WXGF 原文件（若原图是 WXGF）
    │   └── 00009_svr....png          # WXGF 解码后的可看标准图
    ├── voice/
    │   ├── 00003_svr....silk         # 原始 SILK v3（或 OPUS）语音文件
    │   └── 00003_svr....wav          # 解码后的标准 16kHz PCM WAV（同时在 JSON/MD 中附带离线转文字）
    ├── video/
    │   └── 00005_svr....mp4          # 原始 MP4 视频（音轨离线转文字写入对应消息记录）
    └── files/
        └── 00012_svr..._report.pdf   # 原始文件附件与原文件名
```

---

## 仓库目录结构

```text
├── src/                        # WXHeadlessExport.dylib 完整开源源码
│   ├── entry.mm                # 主进程检测、延迟初始化与安全退出析构
│   ├── offsets_42199.hpp       # 4.2.1.99 UUID、RVA 与 35 项 16 字节指令指纹 Guard
│   ├── native_trampolines.s    # ARM64 x8 sret ABI 汇编跳板
│   ├── wechat_bridge.hpp/.mm   # BusinessLoop 线程派发、会话/消息查询、MessageWrap 构造、V2 解密、WXGF/SILK 解码
│   ├── speech_swift.swift      # macOS 26 SpeechAnalyzer / SFSpeechRecognizer 离线转文字
│   ├── exporter.hpp/.mm        # 溯源导出编排、音轨提取与 1MB 流式 SHA-256
│   ├── zip_writer.hpp/.mm      # 零依赖 zlib ZIP64 打包器（含防路径穿越消毒）
│   └── ipc_server.hpp/.mm      # 仅限 127.0.0.1 的 Bearer Token 只读 HTTP IPC
├── cli/
│   ├── wxexport                # 零外部依赖 Python 3 CLI（导出 + 白名单文本/语音/歌曲/图片/视频/文件发送）
│   ├── wxremote                # 零轮询微信 ↔ Antigravity 双向遥控桥 CLI（health / doctor / reconcile / run）
│   └── wx-ask                  # 任务内发起微信业务选项询问与回调等待 CLI
├── remote/                     # WXRemoteBridge 零轮询守护进程、原生 kqueue+FSEvents 宿主、SQLite 状态机与入站媒体处理
├── integrations/antigravity/   # Antigravity 配套规则、Skill、Hook 与 wx_ask MCP 适配器
├── config/                     # WXRemoteBridge LaunchAgent 与配置模板（不含任何个人隐私）
├── docs/                       # WXRemoteBridge 架构契约（wxremote-p0-contracts.md）与运维手册（wxremote-ops.md）
├── tests/remote/               # WXRemoteBridge 完整自动化单测套件（121 项测试）
├── prebuilt/4.2.1.99/          # 4.2.1.99 聊天窗口多选导出 UI 插件（WXSelectionProbe + WXAIUI）
├── scripts/
│   ├── install.sh              # 一键环境检查、编译、备份、注入、验签与安装
│   ├── rollback.sh             # 一键还原原版微信
│   ├── build_dylib.sh          # 单独编译无头动态库
│   └── build_app.py            # 通用注入与签名脚本（支持原版微信与 --headless-only）
└── legacy/4.1.13/              # 历史 4.1.13 归档说明
```

---

## 安全与只读边界

1. **默认严格只读（发送能力显式 opt-in）**：无头模块默认仅开放只读查询与导出；可选的 `POST /v1/send`（纯文本）、`POST /v1/send-voice`（原生 SILK_V3 语音条）与 `POST /v1/send-media`（原生图片/视频/文件）默认关闭，强制精确 `chat_id` 白名单（拒绝模糊群名）、单会话冷却与全局滑动窗口限流、`dry_run` 预检。媒体上传文件先复制至微信沙盒临时区 `upload_dir`（`0700`），服务端通过 `lstat` + `realpath` 严格拦截任何沙盒外路径与软链穿越。本机声音克隆与 ACE-Step 1.5 唱歌完全离线运行，声纹参考音频默认存于 `~/.config/wxexport/voice_profile/`（`0600`），不上传第三方服务。
2. **本机最小暴露**：IPC 仅绑定 `127.0.0.1` 随机临时端口，鉴权使用每次启动随机生成的 256-bit CSPRNG Bearer Token，状态文件以 `0600` 权限保存在微信沙盒容器目录内，微信退出时自动清理。
3. **版本防崩保护**：启动时校验 `wechat.dylib` UUID 与 35 处入口 16 字节指令指纹；任意一项不匹配则自动静默停用无头模块，绝不拖崩微信。
4. **临时禁用**：无需卸载，启动微信时设置环境变量 `WXHEADLESS_DISABLE=1` 即可跳过加载无头模块。

---

## 卸载与一键回滚

先彻底退出微信（`Cmd + Q`），再执行：

```bash
bash scripts/rollback.sh
```

即可从 `~/WeChat-ai-export-backup/WeChat-4.2.1.99-original.app` 无损恢复原版微信。

---

## 常见问题

- **提示微信版本或 UUID 不匹配**：本项目的底层 RVA 绑定 macOS 微信 **4.2.1.99 (build 270691, arm64)**。若微信已自动升级到更新版本，可先回退到 4.2.1.99，或在 `src/offsets_42199.hpp` 中更新目标版本的 UUID、RVA 与 16 字节指纹后重新运行 `bash scripts/install.sh`。
- **重签后首次打开提示重新登录或需重新授权隐私权限**：因使用本机 ad-hoc 签名替换了腾讯原签名，首次启动可能需要手机扫码/确认登录一次，以及在「系统设置 → 隐私与安全性」重新勾选麦克风/录屏/文件权限，属正常现象。
- **语音转文字未产出文字**：
  - 首次运行离线转文字时，macOS 可能会在后台自动下载中文离线语音资产（约几百 MB，只需一次）；
  - 微信最新手机端发送的少量 `#!OPUS_RAW_V1` 格式语音目前会完整保留原始 `.opus` 文件并在清单中标注，经典 `#!SILK_V3` 语音会自动解码为 `.wav` 并完成离线转文字。
- **开启了系统代理导致 CLI 连不上 `127.0.0.1`**：`cli/wxexport` 已内置 `ProxyHandler({})` 自动绕过全部系统代理，无需关闭代理软件。

---

## 免责声明

本项目仅供个人对自己合法拥有的本地微信聊天数据进行备份、整理、个人知识管理与技术学习研究使用。请严格遵守相关法律法规及平台服务条款，切勿用于侵犯他人隐私或任何未授权的数据采集用途。
