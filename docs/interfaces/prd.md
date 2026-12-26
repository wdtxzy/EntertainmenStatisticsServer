# PRD 统计接口

`emby:` 为内部保留前缀，不能人工发放或用作传统 PRD 登录。PRD 用户可以由管理员预先发放用户编号和令牌，也可以在 Emby 登录后自动开通。Emby 账号会映射为内部用户编号 `emby:<account_id>`，昵称取 Emby 的 `display_name`，为空时使用 `user_name`，并清理控制字符后截断为最多 32 个字符。服务端不会把 PRD 令牌写入日志或响应，只保存令牌摘要。

## Emby 登录自动开通

`POST /v1/auth/emby` 在验证 Emby API Key 后，会在同一事务内创建或更新对应的排行榜用户。主 ID 登录会同步最新昵称，首次创建时会把该 Emby 账号已有的主账号微信读书日时长回填到排行榜。响应包含 `timezone`、`profile`、稳定的字符串 `account_id` 和本人的 `alias_user_ids`，详见 [Emby 登录](../../README.md#登录)。响应不含排行榜令牌，PRD 登录仍返回空正文。

Emby 登录后的 `activity_session` Cookie 可以直接访问排行榜、个人统计和音乐上报接口。自动开通使用不可预测的随机占位令牌，因此不能通过猜测用户编号和调用 `POST /v1/auth/prd` 获取 PRD 会话。管理员发放的传统 PRD 用户和 Emby 自动开通用户可以同时出现在同一榜单中。

## 发放用户编号、令牌和昵称

生成新令牌并登记用户

```sh
python -m activity_service.provision demo-prd --display-name '示例用户'
```

导入集成方已有令牌

```sh
printf '%s\n' "$PRD_TOKEN" | python -m activity_service.provision demo-prd \
  --token-stdin --display-name '示例用户'
```

已登记用户再次执行带 `--display-name` 的命令只更新昵称，原令牌和已有会话继续有效。省略 `--display-name` 时，重复用户仍返回 `SystemExit(1)`。昵称会去除首尾空白，长度为 1 至 32 个字符，换行和控制字符会被拒绝。使用 `--clear-display-name` 可清空已有昵称。已登记用户同时使用 `--token-stdin` 时，输入令牌必须匹配原令牌，否则命令报错且昵称不变。没有昵称时省略该参数，排行榜返回 `displayName: null`。

## 排行榜

请求需要 PRD 登录后的 `activity_session` Cookie，或 Emby 登录后的 `activity_session` Cookie。普通本地账号会话不能访问这些接口。

```http
GET /v1/leaderboards?type=total&period=this_week
```

`type` 支持 `movie`、`reading`、`fitness`、`music` 和 `total`。`total` 合计 `movie`、`music`、`reading` 和 `fitness` 四类时长。Emby 登录用户的 Emby 观影同步和 HealthKit 运动记录会自动映射到对应的 PRD 用户，并进入观影榜、运动榜、总榜和个人统计。观影仅由服务端每天北京时间 01:00 从宇宙服自动结算。所有账号通过 `POST /v1/reports` 或 `PUT /v1/daily-reports/{date}/movie` 手动提交观影时，在通过相应接口鉴权后收到 `422` 和 `detail.code=MOVIE_MANUAL_REPORT_DISABLED`，请勿重试。历史手动观影不删除、不改写，原有统计规则保留。手动会话支持 `reading`、`fitness`，音乐按下文的全局切换日执行。`period` 支持 `yesterday`、`this_week`、`this_month`、`last_month`、`last_180_days` 和 `year_to_date`。分类榜和总榜都返回按时长降序、同分按 `userId` 升序排列的前 20 项。`rank` 使用并列名次，`position` 是连续展示顺序。

成功响应示例

```json
{
  "type": "total",
  "period": "this_week",
  "entries": [
    {
      "userId": "demo-prd",
      "displayName": "示例用户",
      "rank": 1,
      "position": 1,
      "durationSeconds": 3600
    },
    {
      "userId": "legacy-user",
      "displayName": null,
      "rank": 2,
      "position": 2,
      "durationSeconds": 2400
    }
  ],
  "me": {"rank": 1, "position": 1, "durationSeconds": 3600}
}
```

没有数据时 `entries` 为空，当前用户的 `me.rank` 和 `me.position` 为 `null`，`me.durationSeconds` 为 `0`。有数据但当前用户未进入前 20 项时，`me.position` 为 `null`，仍返回完整名次。

错误码

| 状态码 | 含义 |
| --- | --- |
| `401` | 缺少、无效或过期的会话 Cookie。 |
| `403` | 当前会话既不是 PRD 会话，也不是 Emby 会话。 |
| `422` | `type` 或 `period` 不支持。 |
| `503` | SQLite 暂时忙，请按 `Retry-After` 重试。 |

`movie`、`reading`、`fitness` 和 `music` 分类榜读取对应的 PRD 会话上报，并自动并入已开通 PRD 排行榜的 Emby 用户的同步数据。Emby 观影日数据覆盖同日手动 `movie` 上报，PRD 微信读书日数据覆盖同日手动 `reading` 上报（包括同步值为零），Emby 运动日聚合覆盖同日手动 `fitness` 上报。

若设置 `ACTIVITY_MUSIC_MANUAL_CUTOFF_DATE=YYYY-MM-DD`，从该上海自然日零点起，所有账号在 POST `/v1/reports` 提交 music 或 PUT `/v1/daily-reports/{date}/music`（含补报历史）均在鉴权及请求校验后返回 422 `detail.code=MUSIC_MANUAL_REPORT_DISABLED`，请勿重试。该日及以后缺少 MusicOps 日值时计零。切换日前的历史手填保留，未配置时继续接受旧写入。音乐榜、总榜和个人统计一起生效。

未切换或切换日前，Emby 用户的音乐按用户、上海自然日选取一个来源。已落库的 MusicOps 日行优先，包括 0 秒及今日的暂定值。缺少日行时使用原有 PRD 音乐规则，整日读 `user_daily_duration`，窗口边界按实际时间筛选 `report_event`。两者都缺失时，再取当日各安装的 `daily_reports` 音乐最大值。滚动窗口起始日不足整日时，当日 MusicOps 行会屏蔽手填事件，整日快照不计入该截断日。日统计、个人统计、音乐榜和总榜共用此规则。

各分类按用户和自然日分别截断到 86400 秒后，再跨日相加。原始事件完整保留，已有历史数据在读取时应用上限。总榜将 `movie`、`music`、`reading` 和 `fitness` 按用户汇总后相加。
