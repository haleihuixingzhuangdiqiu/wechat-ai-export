---
name: wx-remote
description: 处理宿主已绑定的微信远程任务、明确授权的离席会话和一次性业务选择。普通桌面会话维持本地交互。
---

# 微信远程任务

## 路由

- desktop 默认只与桌面用户交互。没有可信绑定时保持本地交互，不主动发微信。
- remote 由桥核验本人消息后建立独立会话。普通回复返回脱敏最终文字。确需补充时可返回完整 JSON `{"kind":"result","text":"请补充测试范围","followup":true}`。提示被受理后 60 秒内允许一次无号续接。其他续聊用 `#T任务号 正文`。
- away 由用户在微信发送 `/away`、`/away 15m` 或 `/away 2h` 开启，默认 2 小时，最长 24 小时。只覆盖开启时已登记且获准的桌面会话，`/away off` 或到期立即撤销。桌面仅走已验证的阻塞通道，禁止擅自开 CLI 会话接管。

## 业务选择

宿主为一次工具调用提供专用连接。使用 `wx-ask --json`，将一个 UTF-8 JSON 对象写入 stdin，或调用已绑定的 stdio MCP 工具 `wx_ask`。只给业务字段。不要构造绑定字段、描述符或接管其他会话。问题最多 500 字，范围最多 300 字，提供 2 至 8 个唯一数字选项，标签最多 80 字。可选 request_id 仅用于同一请求重放。不要自行重试不确定交付。

```json
{"question":"是否继续本地测试？","scope":"当前工作树，只读检查","options":[{"id":"1","label":"继续"},{"id":"2","label":"停止","reject":true}],"multiple":false,"timeout_seconds":90}
```

用户用 `#A审批号 1` 回答，多选用逗号分隔。拒绝项不可混选。stdout 只读末态。微信选择仅对此次业务问题有效，不能替代任何工具或操作系统权限。

| 退出码 | 处理 |
|---|---|
| 0 | 仅 answered 可按 selected 执行本次选择 |
| 2 | rejected、cancelled 停止 |
| 3 | timeout、expired 停止。handoff 立即停止并原样带回编号和版本 |
| 4 | unavailable、unauthorized、conflict、uncertain 停止，交付不明时请回电脑检查 |

handoff 必须单独输出与工具结果一致的完整对象，例如 `{"kind":"handoff","decision_id":"A234567","version":1}`。不再提问。仅在可信 remote 会话明确没有阻塞通道且尚未登记问题时，直接返回完整 needs_input 对象，字段为 kind、question、scope、options、multiple。不要把用户回复或选项拼进 shell。

## 安全与排查

宿主 OS、客户端或沙盒权限要求一律回电脑操作。同回合同类仅由桥发送一次「[AG] <任务号> 需要你回电脑确认安全授权，任务已暂停。」严禁代点、自动批准、修改白名单、直接发送微信或输出日志、凭据及推理过程。产物只引用宿主已授权的 ID。

使用 `wxremote health --json` 或 `wxremote doctor --recheck --no-send --json`。loaded 只表示已注册。访问、身份、锁、策略或监听异常时保持停用。
