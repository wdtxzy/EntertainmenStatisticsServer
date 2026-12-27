# 首页剧集榜单接口

## 请求

| GET 路径 | 用途 | 返回值 |
| --- | --- | --- |
| `/v1/home/tv-shows/summary` | 首页列表与焦点海报 | `refreshed_at`、`categories`。每项保留下面表格中的全部剧集和播出字段，但精简 `ptgen` 并增加 `poster_small_url`。 |
| `/v1/home/tv-shows/{douban_id}` | 点入详情时读取 | 直接返回一个完整剧集对象，与原榜单的单项一致。跨榜时按分类显示顺序取第一项，未上榜、已离榜或超出展示范围返回 `404`。 |
| `/v1/home/tv-shows` | 兼容原客户端 | 仍返回完整榜单和 `ptgen_missing_douban_ids`。 |

精简列表的 `ptgen` 为 `null` 或只含可选的 `year`（整数）和 `cast`（最多 8 个姓名字符串，每个最多 80 个字符）的小对象，例如 `{"year":2026,"cast":["甲","乙"]}`。年份用于匹配观看历史，姓名供没有排期文案时展示。详情接口原样返回 PTGen，简介可能存放在 `ptgen.introduction`。榜单在打开详情前刷新导致 `404` 时，客户端可继续展示已取得的列表信息。

`poster_small_url` 仅在精简列表中提供。已知豆瓣 `m_ratio_poster` 路径可对应宽约 270 像素的 `s_ratio_poster`。客户端沿用原海报请求的 Referer，小图地址为空或加载失败时回退到 `poster_url`，焦点大图直接使用原地址。

```bash
# 匿名浏览
curl --fail-with-body -sS "https://universe-dashboard.diqiong.de/v1/home/tv-shows"

# 登录后使用登录时保存的 Cookie 文件
curl --fail-with-body -sS -b "$COOKIE_JAR" -c "$COOKIE_JAR" \
  "https://universe-dashboard.diqiong.de/v1/home/tv-shows"
```

服务只读 SQLite 中最近一次成功发布的榜单快照。首次发布前返回四个空分类。请求不会触发刷新或调用豆瓣、TVMaze、PTGen、Emby 等上游。定时任务默认每天北京时间 05:00 刷新。

每个分类默认只展示原榜前 10 部，服务端可用 `ACTIVITY_HOME_TV_PER_CATEGORY` 调整上限（1～20）。榜单不足时按实际数量返回。每周日北京时间 09:00 划分「本周新完结」，只标记当前可见剧，不追加超出名次上限或已离榜的剧。

## 会话与缓存

榜单和剧集资料均公开，只有 `subscribed` 依赖当前用户。响应不包含观看记录、Telegram 配置或其他账户资料。

| 请求 | `subscribed` | 成功响应的 `Cache-Control` |
| --- | --- | --- |
| 匿名，省略 `activity_session` 和 `Authorization` | 固定为 `false`，不查询订阅，不设置 Cookie | `public, max-age=300` |
| 有效普通或 Emby 会话 | 仅当前账户对未完结剧有 `pending` 订阅时为 `true` | `no-store`，照常续期 |
| 有效 PRD 会话 | 固定为 `false` | `no-store`，照常续期 |

三个接口和日历共用缓存规则。客户端发送 `Accept-Encoding: gzip` 时，应用对至少 1024 字节的 JSON 启用 gzip。匿名响应使用 `Vary: Cookie, Authorization` 区分缓存，达到压缩阈值时增加 `Accept-Encoding`。弱 ETag 基于未压缩的 JSON 和每榜名次上限计算，gzip 与原文共用验证器。匿名客户端可携带之前的 `ETag` 作为 `If-None-Match`，命中返回 `304`，无正文。版本取决于每类的名次上限和实际响应，包含 PTGen 回填、完结更新和跨过播出时刻后的进度变化。即使 `refreshed_at` 不变，版本也可能变化。登录后重新取数，服务不复用匿名 `304`。

完整榜单、精简榜单、单剧详情与[更新日历](home-tv-calendar.md)的匿名访问合计按 IP 每分钟最多 30 次，含条件请求，登录请求不占用该额度。限流器按进程使用 60 秒固定窗口，读取 `request.client.host`。反向代理部署时由 Uvicorn 按 `FORWARDED_ALLOW_IPS` 识别受信代理，应用不直接读取 `X-Forwarded-For`。参见 [Docker 部署](../../README.md#docker-部署) 和 [会话 Cookie](../../README.md#会话-cookie)。

## 完整榜单成功响应

`200 OK`，响应体为 JSON。

| 顶层字段 | 类型 | 含义 |
| --- | --- | --- |
| `refreshed_at` | string 或 null | 最近一次成功发布榜单的时间，ISO 8601 格式，含时区。首次成功刷新前为 `null`。 |
| `categories` | array | 固定按国产剧、欧美剧、日剧、韩剧排列。分类为空时，`items` 为 `[]`。 |
| `ptgen_missing_douban_ids` | string[] | 当前响应中 `ptgen` 为 `null` 的豆瓣 ID，按分类和条目顺序取首次出现的 ID。同一剧跨分类只列一次。无缺失时为 `[]`。 |

每个分类包含 `category`、`title` 和 `items`。`category` 的可用值为 `domestic`、`western`、`japanese`、`korean`。每组的 `items` 按 `rank` 升序排列。

| 剧集字段 | 类型 | 含义 |
| --- | --- | --- |
| `douban_id` | string | 豆瓣条目 ID，可用于定位缺失资料的剧集。 |
| `douban_url` | string | 豆瓣条目地址。 |
| `title` | string | 剧名。 |
| `poster_url` | string 或 null | 海报地址。 |
| `rating` | number 或 null | 豆瓣评分。 |
| `episodes_info` | string | 豆瓣提供的剧集进度文本，可为空字符串。 |
| `rank` | integer | 在原榜单中的名次，从 1 开始，默认只返回 1～10。 |
| `newly_completed` | boolean | 服务是否在当前周确认了此前跟踪的剧集完结。 |
| `ptgen` | object、array、string 或 null | 缓存的 PTGen 资料。暂未取得时为 `null`，客户端仍可用其他字段展示剧集。 |
| `completed` | boolean | 现有完结订阅逻辑采用的条目完结标志。新排期字段独立核验，二者可能有差异。 |
| `episodes_count` | integer 或 null | 总集数。豆瓣无进度文本时客户端可显示 `共 N 集`，未知时显示连载中。 |
| `subscribed` | boolean | 当前账户是否已订阅该未完结剧。匿名、PRD 会话和已完结剧均为 `false`。 |

## 播出信息

以下六个剧集字段都允许 `null`。页面优先使用目标季的证据。多义、季号冲突或来源缺失时，保留能够确认的部分。

| 字段 | 类型 | 含义 |
| --- | --- | --- |
| `series_ended` | boolean | 整剧明确结束为 true，明确仍在制作、连载或停播为 false，未知为 null。 |
| `completed_on` | YYYY-MM-DD | 正集连续完整、总数有依据且末集已播，才给该集北京日期。未知时只显示「已完结」。 |
| `airing_status` | string | `upcoming` 未开播，`airing` 连载，`hiatus` 明确停播，`season_ended` 目标季完结，`ended` 有整剧大结局证据，`unknown` 证据不足。 |
| `aired_episode_count` | integer | 已播集数，仅从第 1 集开始连续无缺口才计数。确认未开播为 0。 |
| `latest_episode` | object | 最新已播正集，豆瓣明确的「更新至 N 集」也可补齐集号。 |
| `next_episode` | object | 目标季中已收录且集号大于最新集号的下一条正集。没有后续资料时为 null。 |

两个分集对象结构相同。示例为虚构排期。

```json
{
  "season": 4,
  "number": 8,
  "airs_at": "2026-12-21T10:00:00+08:00",
  "air_date": "2026-12-21",
  "source_air_date": "2026-12-20",
  "source_timezone": "America/New_York",
  "precision": "time"
}
```

- `number` 为集号，`season` 为季号，豆瓣只提供集号时季号可为 null。进度显示采用 `latest_episode.number`，避免用总集数代替已播集号。
- `precision=time` 表示来源同时提供有效播出时分和带偏移时间戳，`airs_at` 为带 `+08:00` 的 ISO 8601 时间。`air_date` 为北京日期，`source_air_date` 和 `source_timezone` 是可空的来源日期和 IANA 时区。
- `precision=date` 只有来源日期，`airs_at` 为空。只有整个来源日都映射到同一个北京日期时才给 `air_date`。跨日无法确定时，客户端可标明「当地日期」或显示「下集时间待定」。`precision=unknown` 没有可靠日期或时刻，不按周期推算。
- 已知精确时间的进度在读取时按当前时间判断。仅日期的分集等来源日过去后再视为已播。内部旧字段 `last_episode_airdate` 已过滤未来日期，未对外提供，也不参与完结日期计算。新排期不会触发订阅推送。

分集排期来源为 [TVMaze](https://www.tvmaze.com/) 的[公开 API](https://www.tvmaze.com/api)，按 [CC BY-SA](https://creativecommons.org/licenses/by-sa/4.0/) 提供。服务筛选目标季正集并转换时区。客户端使用这些数据请保留署名、来源链接和相同许可。

## 榜单示例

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
          "subscribed": false,
          "series_ended": null,
          "completed_on": null,
          "airing_status": "season_ended",
          "aired_episode_count": null,
          "latest_episode": null,
          "next_episode": null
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

- `401 Unauthorized` 表示提交了空值、格式错误、过期或已撤销的会话 Cookie，或仅提供了 `Authorization`。客户端应提示重新登录。服务不会自动切换为匿名响应。
- `404 Not Found` 表示单剧详情不在当前展示范围内。
- `429 Too Many Requests` 表示超出匿名访问额度。等待 `Retry-After` 指定的秒数后再试。
- `503 Service Unavailable` 表示 SQLite 暂时忙，可按 `Retry-After` 响应头重试。上游榜单刷新失败时，接口继续读取上次成功发布的榜单。

## 详情页的个人功能

匿名浏览无需请求以下接口。它们仍要求登录，缺少会话返回 `401`。个人观看记录来自 `GET /v1/emby/history`，需要 Emby 会话。订阅和 [Telegram 配置](telegram-notifications.md) 需要普通或 Emby 会话，PRD 会话返回 `403`。

```text
GET    /v1/home/tv-subscriptions
PUT    /v1/home/tv-shows/{douban_id}/subscription
DELETE /v1/home/tv-shows/{douban_id}/subscription
GET    /v1/notifications/telegram
PUT    /v1/notifications/telegram
POST   /v1/notifications/telegram/test
DELETE /v1/notifications/telegram
```

未配置 Telegram 时，PUT 返回 `409` 和 `detail.code=telegram_not_configured`。已完结剧返回 `409` 和 `detail.code=show_already_completed`。首页可见剧复用每日刷新结果并在刷新后检查待推送订阅。独立扫描每 12 小时复查超出名次上限和已离榜的订阅，并重试仍待发送的通知。

普通和 Emby 账号各自最多同时保留 100 条待推送订阅，超限返回 `409 subscription_limit_reached`。重复订阅同一部剧不占新名额。自填标题最多 256 字符，海报须为 HTTPS 地址且不超过 2048 字符。无效机器人或聊天配置会暂停推送，重新保存或测试成功后恢复。临时发送失败按 12、24、48、72 小时退避，最长 72 小时。

完结判定优先使用豆瓣明示信息。TVMaze 兜底需要豆瓣集数或目标季的 `episodeOrder`，每集必须有不晚于北京今天的有效播出日期，集号必须从 1 连续到总数。待定日期与只列出已播部分都不能证明完结。推送前会复核旧 TVMaze 标记，明确仍在连载时撤回完结状态，上游不可用时暂缓推送。
