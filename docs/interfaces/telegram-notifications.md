# Telegram 完结通知配置接口

所有接口都要求普通 `activity_session` Cookie。PRD 会话只能读取首页，不能配置个人 Telegram 凭证。

用户填写的是从 `@BotFather` 获取的完整 Bot Token，不是只含数字的机器人 ID。格式为 `123456789:ABC...`。个人 Chat ID 必须是纯数字，群组或频道可以是 `-100...`，不能填写 `@username`。

## 当前配置

`GET /v1/notifications/telegram` 返回：

```json
{
  "configured": true,
  "bot_id": "123456789",
  "masked_token": "123456789:••••••••",
  "chat_id": "987654321",
  "status": "active",
  "verified_at": "2026-12-23T03:40:00.000000+00:00",
  "last_push_at": null,
  "last_error": null
}
```

`status` 为 `unconfigured`、`active` 或 `error`。完整 Token 只在 SQLite 中以 Fernet 密文保存，不会出现在响应、日志或异常中。

## 保存配置并发送测试

`PUT /v1/notifications/telegram`：

```json
{
  "bot_token": "123456789:ABC...",
  "chat_id": "987654321",
  "send_test": true
}
```

`bot_token` 可以留空以复用已保存 Token，适合只修改 Chat ID。新配置默认先发送测试消息，只有 Telegram 返回 HTTP 200 且 `ok=true` 才会替换数据库中的旧配置。

统一错误格式为 `{"detail":{"code":"...","message":"..."}}`。常见错误码为 `invalid_bot_token`、`invalid_chat_id`、`bot_not_started`、`telegram_rate_limited` 和 `telegram_unavailable`。403 或 Telegram 返回 `chat not found` 时，先在私聊里打开机器人并点击“开始（Start）”。

`POST /v1/notifications/telegram/test` 使用已保存凭证再次发送测试消息，未配置时返回 `409 telegram_not_configured`。

`DELETE /v1/notifications/telegram` 返回 204，只删除 Telegram 配置，保留已有的剧集完结订阅。
