# 微信 AI 导出：私有预构建恢复包

此仓库用于保存本人已修改的微信 **4.1.13（269602）** 的固定版本说明；完整预构建 App 位于私有 GitHub Release 的 DMG 中，不放入 Git 历史。仅支持 **Apple Silicon（arm64）、macOS 26+**。`release.json` 和 `SHA256SUMS` 记录最终包的大小、SHA-256、构建 source ID 及组件身份；未生成有效哈希的准备清单不能用于下载恢复。

## 快速恢复

1. 登录有权访问此私有仓库的 GitHub 账号，进入 [Releases](https://github.com/haleihuixingzhuangdiqiu/wechat-ai-export/releases)，下载标记为 `v4.1.13-ai.20261027` 的 `WeChat-AI-4.1.13-arm64-macOS26.dmg`。未来的 latest 如指向其他版本，请按该版本清单核验，不混用哈希。
2. 在当前 Mac 上自行**正常退出微信**。不要在微信运行时覆盖 App。
3. 按发布的 `SHA256SUMS` 检查下载文件，再打开 DMG，把 `WeChat.app` 拖到 `Applications`。这是手动恢复，未提供自动替换、自动退出或自动启动功能。
4. 在 Finder 推出镜像后，按 macOS 的正常安全确认流程首次打开。此修改版保留现有签名，没有新增 Apple 公证，不承诺新机器免安全提示。不要关闭 Gatekeeper/SIP、移除隔离标记或重新签名来跳过检查。

已安装并授权 GitHub CLI 的用户，也可在想要保存这个小仓库的目录中执行：

```bash
gh repo clone haleihuixingzhuangdiqiu/wechat-ai-export wechat-ai-export && bash ./wechat-ai-export/download.command
```

若本地已有同名目录，请在该仓库目录运行 `bash ./download.command`，不要覆盖已有目录。脚本只下载**固定 tag 和精确文件名**，按仓库内固定哈希与大小核验，再验证镜像并只读挂载、打开安装窗口；最终仍须手动拖入 Applications。它要求微信已退出，缺少 CLI/私有权限、清单未完成或哈希不符时会停止，不会覆盖以前下载的文件。

## 包含什么

- 现有 iShot 截图/窗口权限相关修复。
- AI 导出：文本、图片、语音、视频、引用回复和顺序保留；当前多选上限为 **4096**。
- App 内的完整已审查 WXGF provider 与 facade 均保留；无需重新编译。插件仍只使用微信已加载且 UUID/代码校验匹配的模块；打包本身不证明全新机器上该模块一定已加载。
- 语音识别首次使用可能需要 macOS 下载系统语音模型。**不承诺全新 Mac 完全离线可用**，也不附带当前用户的系统语音缓存。

已有实际归档样本覆盖文本、图像、视频、语音及引用回复；这只代表已核验样本，不是对所有媒体、识别准确率或所有系统版本的保证。微信自动更新或重新安装官方版本可能覆盖这些修改。本版本当前只验证 Apple Silicon/macOS 26 环境。

## 数据、登录和权限

包仅含 App 程序及许可说明；暂存副本排除 `Contents/_MASReceipt` 账号/设备收据。**不包含聊天数据库、账号登录态、AI 导出的聊天数据集、私钥、签名身份或用户语音模型缓存**。现有 Mac 的用户数据与 App 程序分开保存；手动替换 App 不是删除用户数据，但仍应自行保留正常备份。新 Mac/其他账号必须按微信正常流程登录，不保证免登录。

仓库和 Release 必须保持 **PRIVATE**。如需给他人使用，应由所有者另行明确授予指定协作者访问权限；当前未开放公共访问，不提供匿名镜像，也不授予额外人员权限。协作者同时须有权使用该软件。

微信及其内含组件的版权、商标和许可属于各自权利人，不因本仓库而改成 MIT 或其他开源许可。保留 App 内的 `Contents/Resources/WXAIExport-LICENSE.txt` 及其他第三方许可；此私有归档不重新授权腾讯程序。公开签名证书可能随既有签名保留，私钥不随包分发。
