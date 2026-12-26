# 首页更新日历

`GET /v1/home/tv-calendar?from=2026-12-21&to=2026-12-22`

## 日期范围

两个查询参数均可省略。日期格式为 `YYYY-MM-DD`，按 `Asia/Shanghai` 解释，包含 `from` 当天，排除 `to` 当天。默认起点为北京今天，默认终点为北京今天加 7 天。区间必须位于这个窗口内，至少 1 天、最多 7 天。格式错误、非法日期、空区间、倒置或越界返回 `422`。

只读[首页榜单](home-tv-shows.md)当前可见剧的 SQLite 分集快照。四个分类默认各取前 10 部，与首页共用 `ACTIVITY_HOME_TV_PER_CATEGORY`（1～20）。同一剧跨榜只列一次。超出展示范围的剧即使本周新完结或已有个人订阅，也不进入日历。日历排除特别篇。请求不访问上游。每天默认北京时间 05:00 刷新，改档以最近成功采集的分集为准。

## 响应

`200 OK` 示例假设北京今天为 2026-12-21，仅请求一天，剧名和排期为示例数据。

```json
{
  "timezone": "Asia/Shanghai",
  "from": "2026-12-21",
  "to": "2026-12-22",
  "refreshed_at": "2026-12-21T05:04:00+08:00",
  "days": [
    {
      "date": "2026-12-21",
      "items": [
        {
          "douban_id": "12345",
          "title": "示例 第四季",
          "poster_url": null,
          "season": 4,
          "number": 8,
          "airs_at": "2026-12-21T10:00:00+08:00",
          "precision": "time",
          "has_aired": true,
          "is_season_finale": true,
          "is_series_finale": null,
          "source": "tvmaze",
          "updated_at": "2026-12-21T05:04:00+08:00"
        }
      ]
    }
  ],
  "unscheduled_count": 0
}
```

- `refreshed_at` 为榜单发布时间。首次成功前为 null，仍返回整个区间，空日的 `items` 为 `[]`。`updated_at` 为这条分集证据最近一次成功采集时间，可能早于榜单发布时间。
- `days` 逐日升序，含今天全天。每集一条，按 `airs_at` 排序，同一时刻按豆瓣 ID、季、集排序。`precision=time` 的时刻为 ISO 8601 北京时间。`precision=date` 只知道北京日期，时刻为 null，排在当日末尾。
- `has_aired` 为 true 表示已播，false 表示待播，null 表示当天时刻未知。跨过已知播出时刻后，再次读取会更新状态。客户端也可依据 `airs_at` 在本地切换。
- `is_season_finale` 和 `is_series_finale` 均为可空布尔值。全剧大结局必须有明确结束状态，且日期符合最后一季末集。季终不代表整剧终结。
- `unscheduled_count` 只统计首页可见剧（默认每类前 10 部）的目标季中尚未确认已播且无法确定北京日期的正集条数。这些条目无法归日，按整个可见快照去重计数，不随查询子区间变化。没有任何分集资料的剧不计入。
- 客户端按字符串 `douban_id` 关联首页详情，`poster_url` 可为空。`source=tvmaze` 表示排期来自 [TVMaze](https://www.tvmaze.com/) 的[公开 API](https://www.tvmaze.com/api)，服务筛选目标季正集并转换时区。采用 [CC BY-SA](https://creativecommons.org/licenses/by-sa/4.0/) 许可，展示和再分发请保留署名、来源链接和相同许可。

## 会话与缓存

匿名请求省略会话和 Authorization，响应携带 `Cache-Control: public, max-age=300`、`Vary: Cookie, Authorization` 和弱 `ETag`。响应达到 1024 字节时，`Vary` 增加 `Accept-Encoding`，支持 gzip。使用同范围的 `If-None-Match` 命中返回无正文 `304`。每类的名次上限改变时，日历的 `ETag` 也会更新。完整榜单、精简榜单、单剧详情与日历合计每 IP 每分钟 30 次，条件请求也计数。超限返回 `429` 和 `Retry-After` 秒数。

登录请求不占用匿名额度，响应始终 `no-store`，不复用匿名 `304`，无个人订阅字段。无效或过期会话返回 `401`，SQLite 忙时返回 `503`。
