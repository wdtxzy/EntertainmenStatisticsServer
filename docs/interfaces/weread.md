# 微信读书同步接口

客户端在手机本机读取微信读书数据，再使用对应的统计账号会话同步。普通本地账号只保存主账号阅读数据。Emby 登录后的会话在保存主账号数据的同一事务内自动同步排行榜阅读数据，因此只需调用一次主账号接口。

## 主账号接口

以下接口需要普通登录或 Emby 登录后的 `activity_session` Cookie。`source_account_hash` 是客户端对微信读书账号的稳定脱敏标识，服务端只保存该标识，不保存微信读书凭据。

### 每日阅读时长

```http
PUT /v1/weread/reading-days
```

请求体中的 `days` 数量为 1 至 366，日期使用 `YYYY-MM-DD`，同一次请求不能重复。时长是 0 至 86400 秒。微信读书按北京时间自然日分桶，日期不能晚于账户时区今日和北京时间今日中较晚的一天。

```json
{
  "source_account_hash": "hashed-weread-account",
  "days": [
    {"date": "2026-12-21", "duration_seconds": 1800},
    {"date": "2026-12-22", "duration_seconds": 900}
  ]
}
```

同一账户、同一天使用最新同步值覆盖，成功返回 `200`。

```json
{"upserted_days": 2}
```

使用 Emby 会话调用此接口时，日期不晚于北京时间当天的条目会同时写入对应的排行榜阅读用户 `emby:<account_id>`，并立即参与阅读榜和总榜。升级前已经保存的 `weread_reading_days` 会在 Emby 排行榜用户首次创建或懒加载时自动回填。普通本地账号不会因为此接口自动进入排行榜。

### 在读书目快照

```http
PUT /v1/weread/books
GET /v1/weread/books?limit=20
```

`PUT` 的 `books` 数量为 0 至 50。每个 `(item_type, book_id)` 只能出现一次，`item_type` 为 `ebook` 或 `album`，省略时为 `ebook`。URL 字段只能使用 `http` 或 `https`。提交是账户级快照，提交中缺少的旧书目会删除，提交空数组会清空快照。

```json
{
  "source_account_hash": "hashed-weread-account",
  "books": [
    {
      "book_id": "book-123",
      "item_type": "ebook",
      "title": "示例书",
      "author": "示例作者",
      "cover_url": "https://example.test/cover.jpg",
      "progress": 42,
      "finish_reading": false,
      "reading_seconds": 3600,
      "last_read_at": "2026-12-22T20:00:00+08:00",
      "reader_link": "https://weread.qq.com/web/reader/book-123"
    }
  ]
}
```

查询默认返回 20 项，`limit` 范围为 1 至 50。结果按 `last_read_at` 降序，空值靠后，再按 `reading_seconds` 降序和 `book_id` 升序排列。响应字段沿用请求体中的 snake_case 名称。

### 每日统计

`GET /v1/daily-stats` 的 `reading` 维度以微信读书日时长为唯一来源。某账户某日存在微信读书记录时，不再累加 `daily_reports` 的手动阅读值。没有微信读书记录的日期继续使用历史 `daily_reports` 值。

## PRD 接口

PRD 接口需要 PRD 登录后的 `activity_session` Cookie，或 Emby 登录后的 `activity_session` Cookie。普通本地账号会话不能使用 PRD 接口。

```http
PUT /v1/prd/weread/reading-days
```

请求体与主账号每日时长接口相同，日期不能晚于北京时间今日，同一用户同一天幂等覆盖。响应字段遵循 PRD 的 camelCase 约定。

```json
{"upsertedDays": 2}
```

PRD 的阅读榜、总榜和 `personal-stats` 使用微信读书日时长覆盖同一用户同一天的手动阅读上报。没有微信读书记录时回退历史 PRD 阅读记录。`total` 合计 `movie`、`music`、`reading` 和 `fitness` 四类时长。

书目快照的作者字段最长 2048 字符，封面和阅读链接各最长 4096 字符，超限返回 422。
