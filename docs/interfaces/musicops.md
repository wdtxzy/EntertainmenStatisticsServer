# MusicOps 音乐收听

五个接口都使用 Emby 登录后的 `activity_session` Cookie，账号取自当前会话。所有日期使用上海时区，日期范围包含首尾。用户可在 Telegram 私聊 `musicops-tgbot` 发送 `/token` 或 `/apikey` 获取个人只读令牌。

客户端访问本服务的 `/v1/musicops/` 路径。服务端从私有配置读取上游地址，配置示例使用 `https://musicops.example.invalid`。

## 绑定与结算

| 请求 | 成功响应 | 用途 |
| --- | --- | --- |
| `PUT /v1/musicops/binding` | 200，绑定状态 | JSON 请求体为 `{"token":"<个人只读令牌>"}`。服务端验证令牌、加密保存，然后排队回填。 |
| `GET /v1/musicops/binding` | 200，绑定状态 | 客户端根据 `bound` 决定是否停用手填，根据 `status` 提示重新授权。 |
| `POST /v1/musicops/sync` | 202，当前绑定状态 | 请求尽快同步。30 分钟冷却期内重复请求也返回 202，上游退避期间保留原有计划。 |
| `DELETE /v1/musicops/binding` | 204，空响应体 | 立即清除保存的令牌、停止后续拉取、释放上游账号绑定。可重复调用。已导入的日数据继续参与统计。 |

绑定成功后可能先看到如下状态。时间戳采用 ISO 8601 UTC 时间。

```json
{
  "bound": true,
  "status": "active",
  "display_name": "听众",
  "backfill_from": "2026-05-01",
  "backfill_done_through": null,
  "last_success_at": null,
  "next_attempt_at": "2026-05-31T04:00:00Z",
  "next_manual_sync_at": null
}
```

首次绑定和换绑后立即回填，从上游首日与上海今日前 365 天中较晚的一天开始，至今日结束。上游尚无记录时只回填绑定当天。`backfill_done_through` 是已完整写入的最后一个回填日。

默认每天北京时间 06:00、12:00 和 18:00 同步。每个活跃账号用一次 `days` 请求刷新上海今日前 7 天至今日的八个自然日。06:00 昨日已结算时立即计算 Top 10，尚未结算时在 12:00、18:00 再检查。客户端离线期间，服务端照常运行。

`next_attempt_at` 取下次计划时间和已排队的回填、手动同步或退避重试时间中的最早值。定时同步开始或手动请求被接受后，`next_manual_sync_at` 给出 30 分钟冷却结束的 UTC 时间；冷却结束或刚完成绑定回填时为 `null`。客户端可用这个字段控制「立即同步」按钮。

未绑定时 `bound=false`，其他字段为 `null`。绑定后 `bound=true`。同步或查询曲目发现上游令牌失效时进入 `reauth_required`，保留绑定并暂停拉取。用新令牌成功调用 PUT 后恢复 `active`。换绑验证失败时原绑定继续生效。

## 昨日曲目榜

`GET /v1/musicops/top-tracks` 接受可选的 `date`（`YYYY-MM-DD`），默认上海昨日，只允许「上海今日 −7 天」到「昨日」之间的日期，越界返回 422 `MUSICOPS_INVALID_REQUEST`（`detail.field=date`）。

日统计刷新成功后，若昨日已结算（`finalized`）且榜单缺失或早于最近一次日数据修订，则分页拉取上游 `history`（每页 200、最多 25 页、页间间隔至少 1 秒，超出置 `truncated=true`），按曲目分组统计播放次数与时长，取前 10 名存入 `musicops_top_tracks`，只保留最近 8 天。分组键优先使用上游 `artwork_url` 中的曲目摘要，无封面键时退回「标题＋歌手」归一化。任一页失败则丢弃本次分页结果，临时故障按账号退避重试。昨日无播放时写入空结果标记。

响应示例：

```json
{
  "date": "2026-12-23",
  "status": "ready",
  "truncated": false,
  "items": [
    {"rank": 1, "title": "歌曲", "artist": "歌手", "album": "专辑",
     "play_count": 5, "played_seconds": 1200, "artwork_url": null}
  ],
  "computed_at": "2026-12-24T07:00:00Z",
  "binding_status": "active"
}
```

`status=pending` 表示该日尚未算出（未结算或同步未运行），`items` 为空；已算出但无播放时 `status=ready` 且 `items` 为空。`computed_at` 为本服务计算时间（UTC）。`binding_status` 回显绑定状态；令牌失效（`reauth_required`）时仍返回已存结果，不返回 409。封面本期固定 `artwork_url=null`。解绑会同时删除该账号的榜单明细，日统计保留。

## 近期曲目

`GET /v1/musicops/history` 接受可选的 `from`、`to`、`limit`、`cursor`。日期严格使用 `YYYY-MM-DD`，同时给出起止日期时最多 366 天。`limit` 取 1 至 200，默认 50。下一页使用上一页的 `pagination.next_cursor`，按普通查询参数编码并保持原值。

响应含 `ok`、`timezone`、`items` 和 `pagination`。每条曲目含 `play_id`、`played_at`、`date`、`title`、`artist`、`album`、`played_seconds`、`track_duration_seconds`、`source` 和预留的 `artwork_url`。本期 `artwork_url` 固定为 `null`。曲目实时查询，不在服务端保存。末页返回 `has_more=false` 和 `next_cursor=null`。

## 错误

业务错误码位于 `detail.code`。缺少或过期的本服务会话返回 401，普通本地账号或独立 PRD 会话返回 403。

| HTTP | 业务错误码 | 客户端处理 |
| --- | --- | --- |
| 400 | `MUSICOPS_INVALID_REQUEST` | 上游拒绝查询参数，检查 `detail.field`。 |
| 404 | `MUSICOPS_NOT_BOUND` | 同步或查询曲目前先绑定。 |
| 409 | `MUSICOPS_ALREADY_BOUND` | 上游账号已被另一内部账号绑定。 |
| 409 | `MUSICOPS_REAUTH_REQUIRED` | 提示重新绑定 MusicOps，保留当前 Emby 会话。 |
| 409 | `MUSICOPS_BINDING_CHANGED` | 在途查询期间绑定发生变化，刷新绑定状态。 |
| 422 | `MUSICOPS_TOKEN_INVALID` | 令牌格式错误或验证失败。 |
| 422 | `MUSICOPS_INVALID_REQUEST` 或标准字段校验错误 | 检查起止日期、请求体和分页大小。 |
| 429 | `MUSICOPS_RATE_LIMITED` | 按 `Retry-After` 给出的秒数等待。 |
| 503 | `MUSICOPS_DISABLED` | 服务端尚未启用此功能。 |
| 503 | `MUSICOPS_UNAVAILABLE` | 上游暂不可用、数据校验失败或令牌暂时无法解密。 |

## 历史保留策略

默认按本地统计账号保留所有导入日数据，包括解绑时尚未结算的日期。这些日期的导入值仍优先于手填；换绑后回填范围之外的旧日期也保留。若明确选择清理策略，设置 `ACTIVITY_MUSICOPS_CLEAR_ON_CHANGE=1`，解绑时移除未结算日，直接换绑到不同上游账号时移除原日数据。先解绑再绑定无法识别旧账号，已结算日期仍保留。清理不可逆，启用前先备份。上游限流重试至少等待 60 秒，新的定时轮次独立调度。
