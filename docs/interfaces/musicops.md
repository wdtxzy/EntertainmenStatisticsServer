# MusicOps 音乐收听

所有接口都使用 Emby 登录后的 `activity_session` Cookie，账号取自当前会话。所有日期使用上海时区，日期范围包含首尾。用户可在 Telegram 私聊 `musicops-tgbot` 发送 `/token` 或 `/apikey` 获取个人只读令牌。

客户端访问本服务的 `/v1/musicops/` 路径。服务端从私有配置读取上游地址，配置示例使用 `https://musicops.example.invalid`。

## 绑定与结算

| 请求 | 成功响应 | 用途 |
| --- | --- | --- |
| `PUT /v1/musicops/binding` | 200，绑定状态 | JSON 请求体为 `{"token":"<个人只读令牌>"}`。服务端验证令牌、加密保存，然后排队回填。 |
| `GET /v1/musicops/binding` | 200，绑定状态 | 未绑定显示连接入口，已绑定根据 `status` 和 `phase` 显示进度或重授权。 |
| `POST /v1/musicops/sync` | 202，当前绑定状态 | 请求尽快同步。30 分钟冷却期内重复请求也返回 202，上游退避期间保留原有计划。 |
| `DELETE /v1/musicops/binding` | 204，空响应体 | 立即清除保存的令牌、停止后续拉取、释放上游账号绑定。可重复调用。已导入的日数据继续参与统计。 |

绑定成功后可能先看到如下状态。时间戳采用 ISO 8601 UTC 时间。

```json
{
  "bound": true,
  "binding_version": 1,
  "phase": "backfill",
  "backfill_to": "2026-05-31",
  "status": "active",
  "display_name": "听众",
  "backfill_from": "2026-05-01",
  "backfill_done_through": null,
  "last_success_at": null,
  "next_attempt_at": "2026-05-31T04:00:00Z",
  "next_manual_sync_at": null
}
```

### 客户端判断进度

GET/PUT binding 和 POST sync 的成功响应共用同一结构。以下字段允许为空，客户端兼容缺字段的旧版本。

| 字段 | 含义 |
| --- | --- |
| `binding_version` | 账号内整数版本。变化时清除之前的榜、图片、在途请求与失败标志，按新版本加载 |
| `phase` | 未绑定 null，首次回填 backfill，保留旧结果重建 rebuilding，已发布 ready，待重授权 paused |
| `backfill_from`、`backfill_to`、`backfill_done_through` | 首尾日期和最后完成暂存的连续日，格式 YYYY-MM-DD。重放日志期间进度可为 null |
| `last_success_at` | 最近一次发布日统计的时间。重建期间可能仍指向旧快照 |

以 `bound=true`、`status=active`、`phase=ready` 判断回填完成，不能仅比较日期。POST sync 返回 202 只表示已接收请求或仍处于冷却期。日常增量期间 phase 仍可为 ready，刷新后检查 last_success_at 是否前进。曲目榜另有自己的 pending/ready 状态。

### 日数据来源

开启 `ACTIVITY_MUSICOPS_INCREMENTAL=1` 后，服务端从上游首个有效播放日至上海今天回填，无记录时从今天开始。同来源重建还核对原覆盖范围。按游标分页消费变更，合并新旧播放日，分段获取日值，每段含首尾最多 366 天。只按上游 days 确认的秒数、次数和结算标志入账，0 秒也覆盖同日手填。增量游标仅在服务端保存。上游返回 410 时另起一代重放，成功才切换已发布结果。

默认北京时间 06:00、12:00 和 18:00 同步。每日首轮在当前来源覆盖期内校准最近八日，停机后补齐空档，约每 30 天对账完整范围。其他轮次仅查变动和未结算日。关闭增量时恢复首次最多 366 天、每轮刷新最近八日的日同步方式。客户端离线不影响服务端调度。

`next_attempt_at` 取下次计划时间和已排队的回填、手动同步或退避重试时间中的最早值。定时同步开始或手动请求被接受后，`next_manual_sync_at` 给出 30 分钟冷却结束的 UTC 时间；冷却结束或刚完成绑定回填时为 `null`。客户端可用这个字段控制「立即同步」按钮。

未绑定时 `bound=false`，其他字段为 `null`。绑定后 `bound=true`。同步或查询曲目发现上游令牌失效时进入 `reauth_required`，保留绑定并暂停拉取。用新令牌成功调用 PUT 后恢复 `active`。换绑验证失败时原绑定继续生效。

## 昨日曲目榜

`GET /v1/musicops/top-tracks` 接受可选的 `date`（`YYYY-MM-DD`），默认上海昨日，只允许「上海今日 −7 天」到「昨日」之间的日期，越界返回 422 `MUSICOPS_INVALID_REQUEST`（`detail.field=date`）。

增量模式在日期结算后用最近八个自然日（含今天）的精简播放明细重算受影响的近七日榜。若非空日缺明细，或旧模式的昨日榜需要刷新，则分页拉取上游 `history`（每页 200、最多 25 页、页间间隔至少 1 秒，超出置 `truncated=true`），按曲目分组统计播放次数与时长，取前 10 名存入 `musicops_top_tracks`，只保留最近 8 天。分组键优先使用上游 `artwork_url` 中的曲目摘要，无封面键时退回「标题＋歌手」归一化。任一页失败则丢弃本次分页结果，临时故障按账号退避重试。昨日无播放时写入空结果标记。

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

`status=pending` 表示该日尚未算出（未结算或同步未运行），`items` 为空；已算出但无播放时 `status=ready` 且 `items` 为空。`computed_at` 为本服务计算时间（UTC）。`binding_status` 回显绑定状态；令牌失效（`reauth_required`）时仍返回已存结果，不返回 409。开启封面后 `artwork_url` 为本服务相对路径或 null，待重授权时固定为 null。解绑会同时删除该账号的榜单明细，日统计保留。

## 本人封面

`GET /v1/musicops/artwork/{key}` 只接受本服务下发的路径，key 为 32 位小写十六进制随机值。使用与榜单相同的本服务会话 Cookie。禁止拼接外部地址、跟随跳转或向第三方转发会话。仅当前绑定的本人可见榜项能取图，重算后旧路径可能失效。成功返回最长边不超过 256 像素的 image/jpeg 和 `Cache-Control: private, no-store`。客户端只在当前页面短期保留解码图，以服务器、用户、绑定版本及路径隔离，退出或版本改变时清除。

无路径、失败或限流时显示占位。404 MUSICOPS_ARTWORK_NOT_FOUND 可表示无图、他人图片、已过期、封面开关关闭或图片未通过校验。401 只表示本服务会话失效，409 MUSICOPS_REAUTH_REQUIRED 仅引导重新绑定。429 遵循 Retry-After，503 暂用占位。服务端只合并同一绑定和摘要的并发请求，不跨请求复用成功图片。失败退避只记录状态和时间。

## 近期曲目

`GET /v1/musicops/history` 接受可选的 `from`、`to`、`limit`、`cursor`。日期严格使用 `YYYY-MM-DD`，同时给出起止日期时最多 366 天。`limit` 取 1 至 200，默认 50。下一页使用上一页的 `pagination.next_cursor`，按普通查询参数编码并保持原值。

响应含 `ok`、`timezone`、`items` 和 `pagination`。每条曲目含 `play_id`、`played_at`、`date`、`title`、`artist`、`album`、`played_seconds`、`track_duration_seconds`、`source` 和预留的 `artwork_url`。本期 `artwork_url` 固定为 `null`。该接口实时查询，服务端不缓存分页响应。末页返回 `has_more=false` 和 `next_cursor=null`。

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

默认按本地统计账号保留所有导入日数据，包括解绑时尚未结算的日期。这些日期的导入值仍优先于手填；换绑后回填范围之外的旧日期也保留。若明确选择清理策略，设置 `ACTIVITY_MUSICOPS_CLEAR_ON_CHANGE=1`，解绑时移除未结算日，直接换绑到不同上游账号时移除原日数据。先解绑再绑定无法识别旧账号，已结算日期仍保留。清理不可逆，启用前先备份。开启增量或封面后，同一上游用户的各入口共享限额和退避，遇上游限流至少等 60 秒。

增量同步在绑定期间保留账号内播放标识摘要与日期。仅最近八日保留精简曲目明细，另存最多八天的个人曲目榜，排行榜只使用时长。解绑和换绑会清除旧同步工作区和个人曲目榜。授权失效时清除失效凭据、明细、标识索引、封面授权及工作游标，保留日值和正常期限内的文字榜。
