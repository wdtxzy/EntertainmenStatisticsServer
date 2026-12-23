# 首页剧集榜单接口

## 请求

`GET /v1/home/tv-shows` 返回首页可展示的剧集。请求携带登录后签发的 `activity_session` Cookie，无请求参数或请求体。示例中的 `COOKIE_JAR` 为登录时保存 Cookie 的文件。见 [会话 Cookie](../../README.md#会话-cookie)。

```bash
curl --fail-with-body -sS -b "$COOKIE_JAR" -c "$COOKIE_JAR" \
  "https://universe-dashboard.diqiong.de/v1/home/tv-shows"
```

服务读取最近一次成功发布的榜单快照。定时任务在每周日北京时间 09:00 刷新。首页展示四个分类当前各 20 条在榜剧，并额外展示本周确认完结的历史离榜剧。

## 成功响应

`200 OK`，响应体为 JSON。

| 顶层字段 | 类型 | 含义 |
| --- | --- | --- |
| `refreshed_at` | string 或 null | 最近一次成功发布榜单的时间，ISO 8601 格式，含时区。首次成功刷新前为 `null`。 |
| `categories` | array | 固定按国产剧、欧美剧、日剧、韩剧排列。分类为空时，`items` 为 `[]`。 |
| `ptgen_missing_douban_ids` | string[] | 当前响应中 `ptgen` 为 `null` 的豆瓣 ID，按分类和条目顺序取首次出现的 ID。同一剧跨分类只列一次。无缺失时为 `[]`。 |

每个分类包含 `category`、`title` 和 `items`。`category` 的可用值为 `domestic`、`western`、`japanese`、`korean`。每组先按榜单名次排列当前剧集，再列出当周确认完结且已离榜的剧集。

| 剧集字段 | 类型 | 含义 |
| --- | --- | --- |
| `douban_id` | string | 豆瓣条目 ID，可用于定位缺失资料的剧集。 |
| `douban_url` | string | 豆瓣条目地址。 |
| `title` | string | 剧名。 |
| `poster_url` | string 或 null | 海报地址。 |
| `rating` | number 或 null | 豆瓣评分。 |
| `episodes_info` | string | 豆瓣提供的剧集进度文本，可为空字符串。 |
| `rank` | integer 或 null | 在原榜单中的名次，从 1 开始。离榜后确认完结的剧集为 `null`。 |
| `newly_completed` | boolean | 服务是否在当前周确认了此前跟踪的剧集完结。 |
| `ptgen` | object、array、string 或 null | 缓存的 PTGen 资料。暂未取得时为 `null`，客户端仍可用其他字段展示剧集。 |
| `completed` | boolean | 明确完结证据。只有豆瓣明确文案或外部 TVMaze 目标季已完整播出时为 `true`。 |
| `episodes_count` | integer 或 null | 总集数。豆瓣无进度文本时客户端可显示 `共 N 集`，未知时显示连载中。 |
| `subscribed` | boolean | 当前普通账户是否存在该剧的 `pending` 完结订阅。PRD 会话固定为 `false`。 |

下面的示例包含一部暂缺 PTGen 资料的剧集。

```json
{
  "refreshed_at": "2026-12-08T18:25:25+08:00",
  "categories": [
    {
      "category": "domestic",
      "title": "国产剧",
      "items": [
        {
          "douban_id": "35235320",
          "douban_url": "https://movie.douban.com/subject/35235320/",
          "title": "两京十五日",
          "poster_url": null,
          "rating": 6.6,
          "episodes_info": "26集全",
          "rank": 2,
          "newly_completed": false,
          "ptgen": null,
          "completed": true,
          "episodes_count": 26,
          "subscribed": false
        }
      ]
    },
    {"category": "western", "title": "欧美剧", "items": []},
    {"category": "japanese", "title": "日剧", "items": []},
    {"category": "korean", "title": "韩剧", "items": []}
  ],
  "ptgen_missing_douban_ids": ["35235320"]
}
```

## 错误响应

- `401 Unauthorized` 表示会话 Cookie 缺失、无效或已失效。
- `503 Service Unavailable` 表示 SQLite 暂时忙，可按 `Retry-After` 响应头重试。上游榜单刷新失败时，接口继续读取上次成功发布的榜单。

未完结剧可以通过以下接口订阅完结通知。订阅要求先配置 Telegram Bot Token 和数字 Chat ID。

```text
GET    /v1/home/tv-subscriptions
PUT    /v1/home/tv-shows/{douban_id}/subscription
DELETE /v1/home/tv-shows/{douban_id}/subscription
```

未配置 Telegram 时，PUT 返回 `409` 和 `detail.code=telegram_not_configured`。已完结剧返回 `409` 和 `detail.code=show_already_completed`。订阅任务每天扫描全部 pending 豆瓣 ID，即使剧集已经离开热门榜也会继续检查。
