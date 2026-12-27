# 个人活动时长统计服务

观影由服务端每天北京时间 01:00 从宇宙服自动结算。客户端可以上报阅读、健身、听歌的单次会话时长，并查询个人汇总和各周期排行榜。每日累计接口同样使用会话 Cookie。

## Docker 部署

现有生产实例的一键发布、dry-run、核对和回滚见[部署手册](docs/deployment.md)。

安装并启动 Docker（含 Compose 插件），在项目目录运行以下命令。

```sh
docker compose up -d --build
docker compose ps
```

本地启动后可打开 [Swagger UI](http://127.0.0.1:8000/docs)，也可以查看 [OpenAPI JSON](http://127.0.0.1:8000/openapi.json) 和 [健康检查](http://127.0.0.1:8000/healthz)。

生产环境的 API 地址为 [https://universe-dashboard.diqiong.de](https://universe-dashboard.diqiong.de)。生产客户端应将 `ACTIVITY_BASE_URL` 配置为该地址，并在登录和后续请求中使用同一地址。

- 容器内使用 Python 3.12，以非 root 用户运行单个 Uvicorn worker。SQLite 数据保存在命名卷 `activity-data` 中，更新镜像、重建容器或执行 `docker compose down` 后都会保留。保留数据时使用 `docker compose down` 停机，`docker compose down -v` 会删除数据卷。
- Compose 默认将服务绑定到宿主机的 `127.0.0.1:8000`。可在项目目录的 `.env` 中设置 `ACTIVITY_BIND_HOST` 和 `ACTIVITY_PORT`，修改后重新运行 `docker compose up -d`。
- 面向公网时通过反向代理提供 HTTPS。代理应保留公网 `Host` 并设置 `X-Forwarded-Proto` 和 `X-Forwarded-For`。将 `FORWARDED_ALLOW_IPS` 设置为容器实际收到连接时看到的受信代理来源地址，以便服务识别 HTTPS、判断同源和按客户端 IP 限流。每个 IP 每分钟可注册 10 次、登录 30 次，达到上限时返回 `429` 和 `Retry-After`。
- 使用 `docker compose logs -f api` 查看日志。更新代码后重新运行 `docker compose up -d --build`。

## 会话 Cookie

上报、查询、首页和退出接口都通过 `activity_session` Cookie 识别用户。普通登录 `POST /v1/auth/login`、Emby 登录 `POST /v1/auth/emby` 和 PRD 登录 `POST /v1/auth/prd` 成功时通过 `Set-Cookie` 签发会话。注册和登录是建立会话的入口，可以在没有 Cookie 时调用。`/healthz`、`/metrics` 和 API 文档用于运维和调试。

客户端应保存登录响应的 Cookie，并在同一服务地址的后续请求中自动携带和更新。Cookie 的作用范围为 `/v1`，设置 `HttpOnly` 和 `SameSite=Lax`，HTTPS 下还设置 `Secure`。会话闲置满 30 天后失效。首页剧集榜单及更新日历允许匿名读取，其他需登录接口缺少 Cookie 时返回 `401`。包括榜单在内，提交无效或过期的会话都会返回 `401`。浏览器写请求使用与 API 相同的来源。退出会撤销当前会话并清除 Cookie。

普通和 Emby 会话用于每日累计和健身接口。PRD 会话用于 PRD 上报、个人统计和排行榜。任意一种会话均可访问首页。

### 客户端升级

原先向业务接口发送 Bearer 令牌的客户端需要重新登录，并使用支持 Cookie 的 HTTP 客户端保存会话。登录成功后，客户端继续使用同一 Cookie 存储上报和查询。收到 `401` 时，重新登录获取会话，再重试原请求。Emby 个人密钥和 PRD 预发令牌继续用于各自的登录接口。

## PRD v1.0 接口

由集成方预先分配用户 ID，在服务端登记用户和令牌。已有令牌时使用 `--token-stdin` 从标准输入导入。省略该选项时，命令生成并一次性输出新的随机令牌。可以用 `--display-name` 同时登记排行榜昵称，昵称为空时排行榜返回 `null`。

```sh
TOKEN=$(docker compose exec -T api python -m activity_service.provision demo-prd)
docker compose exec -T api python -m activity_service.provision demo-prd --display-name '示例用户'
```

首次发放已有令牌和昵称时使用 `--token-stdin --display-name '示例用户'`。昵称会去除首尾空白，长度为 1 至 32 个字符，控制字符和换行会被拒绝。对已登记的用户再次执行带 `--display-name` 的命令只更新昵称，不会生成或替换令牌，使用 `--clear-display-name` 可清空昵称；如果同时提供 `--token-stdin`，令牌必须与已登记令牌一致。管理员发放的用户编号和令牌只用于 PRD 登录，服务端只保存令牌摘要。

使用 `POST /v1/auth/prd` 交换会话，登录请求携带 `X-User-Id` 和 `Authorization: Bearer <token>`，成功返回 `204` 并签发 Cookie。后续业务请求使用该 Cookie。`emby:` 前缀仅用于内部映射。用户 ID 区分大小写，长度为 1 至 64 个无空格 ASCII 可打印字符。服务端只保存令牌摘要。

| 方法和路径 | 结果 |
| --- | --- |
| `POST /v1/reports` | 接收 `type`、`durationSeconds`、`sessionId`、`clientTimestamp`，成功返回 `204`。 |
| `GET /v1/personal-stats` | 返回当前用户四类时长及总时长。省略 `period` 时统计全部已入账会话。 |
| `GET /v1/leaderboards?type=movie&period=this_week` | 返回一个榜单的 Top 20 和当前用户的名次及时长。 |
| `PUT /v1/prd/weread/reading-days` | 使用 PRD 会话幂等覆盖微信读书每日阅读时长。 |

- 两个手动入口 `POST /v1/reports` 和 `PUT /v1/daily-reports/{date}/movie` 提交观影均返回 `422` 和 `detail.code=MOVIE_MANUAL_REPORT_DISABLED`。历史手动记录保留，统计优先级不变。会话上报只支持 `reading`、`fitness` 和 `music`。
- 榜单 `type` 可用值为 `movie`、`reading`、`fitness`、`music`、`total`。总榜合计前四类。每位用户、每个日期、每个分类最多计入 86400 秒，再跨日期或分类求和。Emby 观影日数据、微信读书日数据和同日锻炼合计分别覆盖对应的手动 PRD 上报。音乐优先采用 MusicOps 日数据（包括零）。[手填切换日](docs/interfaces/prd.md)起缺失日值计零，此前缺失时采用 `POST /v1/reports`，仅当日汇总和事件表均无该用户当天的音乐记录时，才采用 Emby 各设备每日音乐累计的最大值。
- 单次 `durationSeconds` 为 1 至 86400 的整数。客户端为每次会话生成长度为 1 至 128 的 `sessionId`，重试时复用。服务端按首次接收的时长保留事件，原子累加日汇总并截断到 86400 秒。相同用户重试同一 `sessionId` 时只计一次。
- `clientTimestamp` 使用带时区的 RFC 3339 格式，供审计参考。入账日期取服务端接收时刻对应的北京时间。
- 周期统一采用 `Asia/Shanghai`。可用值为 `yesterday`、`this_week`、`this_month`、`last_month`、`last_180_days`、`year_to_date`。本周从周一开始，近 180 天按查询时刻向前滚动 180×24 小时。
- 榜单按时长降序、同分按 `userId` 升序排列。`rank` 是并列名次，例如 `1, 1, 3`。连续的 `position` 表示展示顺序，例如 `1, 2, 3`。自己的名次和顺序也随 `me` 返回。零时长用户没有展示顺序。榜单为空时，`me.rank` 返回 `null`。
- `entries` 每项包含 `userId`、`displayName`、`rank`、`position` 和 `durationSeconds`。没有管理员设置昵称时 `displayName` 为 `null`。完整请求、响应和错误码见 [PRD 接口](docs/interfaces/prd.md)。
- 微信读书同步、主账号接口、PRD 阅读榜口径和覆盖规则见 [微信读书同步接口](docs/interfaces/weread.md)。
- 现有 SQLite 数据库会在启动时增加会话、日汇总和外部分配用户表。既有每日累计记录可通过 `GET /v1/daily-stats` 查询。

```sh
BASE=http://127.0.0.1:8000
COOKIE_JAR=$(mktemp)

curl --fail-with-body -sS -c "$COOKIE_JAR" -X POST "$BASE/v1/auth/prd" \
  -H 'X-User-Id: demo-prd' -H "Authorization: Bearer $TOKEN"

curl --fail-with-body -sS -b "$COOKIE_JAR" -c "$COOKIE_JAR" "$BASE/v1/reports" \
  -H 'Content-Type: application/json' \
  -d '{"type":"music","durationSeconds":1200,"sessionId":"example-session-1","clientTimestamp":"2026-12-08T14:00:00+08:00"}'

curl --fail-with-body -sS -b "$COOKIE_JAR" -c "$COOKIE_JAR" "$BASE/v1/personal-stats"

curl --fail-with-body -sS -b "$COOKIE_JAR" -c "$COOKIE_JAR" "$BASE/v1/leaderboards?type=movie&period=this_week"
```

### 监控与核对

通过内部 `GET /metrics` 采集 Prometheus 请求计数和延迟直方图。按 `event` 和 `status` 计算上报成功率、接口错误率，按延迟直方图计算 P95。所有业务接口另按路由模板和方法记录请求量和延迟。外部调用按 provider/outcome 记录每次尝试，后台任务记录最近成功、失败、连续失败次数和耗时。`/metrics`、`/readyz` 和 API 文档仅允许回环或内网直连，转发请求返回 404。

Docker 探针继续使用轻量的 `/healthz`。`/readyz` 返回数据库读写、cipher 和已启用任务的布尔状态，异常时返回 503。首次运行有 15 分钟启动宽限；之后每日剧集刷新、Emby 和完结扫描的成功窗口分别为 26 小时、1 小时（每 15 分钟检查待同步数据）和 13 小时。

应用为 `report_received`、`personal_query`、`leaderboard_query` 输出结构化日志。日志中的用户标识使用独立子密钥生成 HMAC-SHA256 摘要。SQLite 查询超时或数据库忙时返回 `503`，并记录警告。三类统计查询均设置 5 秒执行时限，超时返回 `Retry-After: 1`。对账时将事件按用户、类别、日期求和后截断到 86400 秒。历史日汇总可能仍保留超过上限的原值。

## 每日累计接口

| 方法和路径 | 结果 |
| --- | --- |
| `POST /v1/auth/register` | 创建账户，返回 `201`。用户名按不区分大小写的方式检查唯一性，重复时返回 `409`。 |
| `POST /v1/auth/login` | 签发会话 Cookie，返回账户统计时区。 |
| `POST /v1/auth/emby` | 核验宇宙服个人密钥，按 Emby 用户 ID 创建或查找账户，签发会话 Cookie 并返回用户资料。见 [Emby 接入](#emby-接入)。 |
| `POST /v1/workouts` | 上报一次运动的日期、时长、类型和卡路里。见 [健身上报接口](docs/interfaces/workouts.md)。 |
| `PUT /v1/daily-reports/{date}/{activity}` | 保存该设备在指定日期和类别的累计秒数，成功返回 `204`。 |
| `GET /v1/daily-stats?start_date=…&end_date=…` | 返回按日期升序排列的 `days` 和分类合计 `totals_seconds`。 |
| `PUT /v1/weread/reading-days` | 保存主账号微信读书每日阅读时长，按账户和日期覆盖。 |
| `PUT /v1/weread/books` / `GET /v1/weread/books` | 保存或查询主账号近期在读书目快照。 |
| `POST /v1/auth/logout` | 撤销当前会话并清除 Cookie，返回 `204`。 |

- 用户名使用 3 至 32 个 ASCII 字母、数字、下划线或连字符。密码长度为 10 至 128 个字符。注册时的 `timezone` 默认为 `Asia/Shanghai`。
- 每个客户端安装时生成并持久保存一个 UUID，用作登录的 `installation_id`。上报、查询、退出请求携带会话 Cookie。同一账户的同一安装再次登录时会换发会话。
- 上报日期使用账户统计时区和 `YYYY-MM-DD` 格式，手动类别为 `reading`、`exercise` 或 `music`。时长为整秒，以该自然日实际经过的秒数为上限。
- 每台设备为每个日期和类别维护从 1 开始的 `revision`。累计值变化时使用更高版本，超时重试时发送原来的版本和值。版本较旧或同版本对应不同的秒数时返回 `409`。
- 查询包含起止日期，单次最多 366 天，缺失日期和类别补零。每日手动累计取各设备最大值。观影和阅读分别优先采用主账号的 Emby 和微信读书日记录，包括同步值为零的日期。运动取锻炼合计与设备累计的较大值。音乐优先采用 MusicOps 日数据（包括零）。[手填切换日](docs/interfaces/prd.md)起缺失日值计零，此前缺失时采用同日 PRD 音乐上报，无音乐上报记录时取设备累计。各分类单日最多计入 86400 秒，区间合计再将这些每日值相加。

### 每日累计请求示例

```sh
BASE=http://127.0.0.1:8000
COOKIE_JAR=$(mktemp)

curl --fail-with-body -sS "$BASE/v1/auth/register" \
  -H 'Content-Type: application/json' \
  -d '{"username":"demo","password":"local-demo-password","timezone":"Asia/Shanghai"}'

curl --fail-with-body -sS -c "$COOKIE_JAR" "$BASE/v1/auth/login" \
  -H 'Content-Type: application/json' \
  -d '{"username":"demo","password":"local-demo-password","installation_id":"87513cfc-cd56-4941-896f-eb3c63ab0262"}'

curl --fail-with-body -sS -b "$COOKIE_JAR" -c "$COOKIE_JAR" \
  -X PUT "$BASE/v1/daily-reports/2025-01-01/music" \
  -H 'Content-Type: application/json' \
  -d '{"duration_seconds":3000,"revision":1}'

curl --fail-with-body -sS -b "$COOKIE_JAR" -c "$COOKIE_JAR" \
  "$BASE/v1/daily-stats?start_date=2025-01-01&end_date=2025-01-01"

curl --fail-with-body -sS -b "$COOKIE_JAR" -c "$COOKIE_JAR" -X POST "$BASE/v1/auth/logout"
```

## Emby 接入

客户端通过 `ACTIVITY_BASE_URL` 配置统计服务地址。本机联调可用 `http://127.0.0.1:8000`，远程服务使用 HTTPS。登录时使用 `LEMBY_API_KEY` 中的宇宙服个人 API 密钥，上报和查询使用统计服务签发的会话 Cookie。

### 登录

`POST /v1/auth/emby`

请求头携带 `Authorization: Bearer <宇宙服个人 API 密钥>` 和 `Content-Type: application/json`。客户端先用个人密钥调用宇宙服的 `GET /api/v1/me` 获取账号资料，再将以下字段提交给统计服务。

| 请求体字段 | 必填 | 说明 |
| --- | --- | --- |
| `user_id` | 是 | 宇宙服返回的用户 ID，用于匹配统计账号。 |
| `user_name` | 是 | 宇宙服用户名。 |
| `display_name` | 是 | 宇宙服展示昵称。 |
| `avatar_url` | 否 | 头像的 HTTP 或 HTTPS 地址，可传 `null`。 |
| `installation_id` | 是 | 安装实例的 UUID，同一次安装的后续登录沿用该值。 |

将示例中的账号资料替换为宇宙服返回的实际值。

```sh
COOKIE_JAR=$(mktemp)
curl --fail-with-body -sS -c "$COOKIE_JAR" \
  -X POST "${ACTIVITY_BASE_URL:-http://127.0.0.1:8000}/v1/auth/emby" \
  -H "Authorization: Bearer ${LEMBY_API_KEY}" \
  -H 'Content-Type: application/json' \
  -d '{
    "user_id": "example-emby-user-id",
    "user_name": "example-user",
    "display_name": "示例用户",
    "avatar_url": null,
    "installation_id": "87513cfc-cd56-4941-896f-eb3c63ab0262"
  }'
```

统计服务独立向宇宙服核验密钥，并比对核验结果与请求体的 `user_id`。首次登录创建账号，后续登录沿用统计数据。主 ID 登录时更新用户资料，别名登录或上游 ID 变化时保留主资料。已核验的 API 密钥会被加密保存，用于查询该账号的观影记录和执行启用的定时同步。

成功返回 `200 OK`，通过 `Set-Cookie` 签发会话，并设置 `Cache-Control: no-store`。

```json
{
  "timezone": "Asia/Shanghai",
  "account_id": "42",
  "alias_user_ids": ["example-emby-user-id", "example-previous-id"],
  "profile": {
    "user_id": "example-emby-user-id",
    "user_name": "example-user",
    "display_name": "示例用户",
    "avatar_url": null
  }
}
```

| 响应字段 | 含义 |
| --- | --- |
| `account_id` | 统计服务内部主键 `users.id` 的十进制字符串，非空。上游 ID 变化或换设备时保持稳定。合号后所有登录都返回保留账号的编号，被合并的编号停用。客户端按字符串比较，不能用它鉴权。 |
| `alias_user_ids` | 仅包含本人本次核验的 `profile.user_id`、主 ID 及已核验且有原值的历史别名，去重后返回。没有别名且 ID 未变化时只有一项。仅凭密钥指纹识别的临时 ID 只在本次返回，不会自动成为永久别名。 |
| `profile` | 本次从上游核验的资料。`profile.user_id` 可能与主 ID 不同。 |

豆瓣和微信读书等本机绑定优先按 `account_id` 判断归属。旧绑定只记录了上游 ID 时，可在该 ID 命中 `alias_user_ids` 后迁移。旧版合号只保留别名摘要，需该别名再次通过登录核验，或从[合号前备份补录](docs/deployment.md#补录旧版合号别名)。这两个新字段仅由 Emby 登录返回，本地登录仍只返回 `timezone`，PRD 登录仍返回 `204`。

后续示例沿用登录时的 `COOKIE_JAR`。同一账号、同一安装重新登录时会替换旧会话。会话闲置满 30 天后失效，可用个人 API 密钥重新登录。

| 状态码 | 含义 |
| --- | --- |
| `401` | 个人 API 密钥缺失或无效。 |
| `403` | 密钥所属用户与请求的 `user_id` 不一致。 |
| `409` | 已核验的 ID、别名或密钥指纹指向多个账号，需要人工核对。 |
| `422` | 请求体校验失败，例如缺少必填字段、头像地址不合法或安装 ID 不是有效 UUID。 |
| `429` | 登录限流，按 `Retry-After` 指定的秒数等待后重试。 |
| `503` | 宇宙服暂时无法核验密钥，或统计服务暂时不可用。 |

### 服务端每日观影同步

Docker Compose 默认启动 Emby 定时任务。直接运行 Uvicorn 时可设置 `ACTIVITY_EMBY_SYNC_ENABLED=1` 启用。新用户首次通过 `POST /v1/auth/emby` 注册和登录成功后，服务立即在后台补录从宇宙服可信历史起点（2026-04-01）到昨天的已结算观影时长，每批最多查询 366 天。已有 Emby 账号首次登记同步密钥时也会补录历史，需重新登录一次。

任务每天北京时间 **01:00** 查询昨天的观影时长。服务通过 `/me/stats/daily` 读取 `watch_seconds`，查询区间包含 `from`、截至但不包含 `to`，只写入 `finalized=true` 的记录。每日统计未返回的日期通过 `/me/rankings/daily` 核对，明示无观影的已结算日期记为 0。服务重启会补齐遗漏日期，未结算日期每 15 分钟复查，单账号暂时不可用时从 15 分钟开始指数退避，最长一天。密钥失效后需重新登录，随后任务从原进度继续。新版客户端通过 `GET /v1/emby/movie-days/{date}` 查看状态。同日有服务端同步记录时看板采用该记录，历史手动值保留，客户端不能再写入观影时长。

密钥默认由服务端生成，保存在数据库同目录的 `activity.emby-sync.key`（以默认库名为例）。备份和恢复时应同时保存数据库与加密密钥文件。需要从独立文件加载时可通过 `ACTIVITY_EMBY_SYNC_KEY_PATH` 指定 Fernet 密钥文件。

```sh
curl --fail-with-body -sS -b "$COOKIE_JAR" -c "$COOKIE_JAR" \
  "${ACTIVITY_BASE_URL:-http://127.0.0.1:8000}/v1/emby/movie-days/2026-12-07"
```

成功响应包含 `date`、`status` 和 `duration_seconds`。状态为 `synced`、`pending`、`reauthorize`、`not_enrolled` 或 `no_data`。未同步时 `duration_seconds` 为 `null`。

### 观影记录查询

`GET /v1/emby/history` 返回当前 Emby 用户的逐条观影记录。客户端携带 Emby 登录后的 `activity_session` Cookie。服务端用该账号在登录时登记的个人 API 密钥调用宇宙服 `/me/history`，每次查询直接读取上游数据。关闭每日同步任务时仍可查询观影记录。

| 参数 | 说明 |
| --- | --- |
| `from`、`to` | 可选，按北京时间使用 `YYYY-MM-DD`，包含起始日，截止日排除。均省略时查询最近 30 天。同时提供时区间最多 366 天。 |
| `media_kind` | 可选，`movie`、`episode` 或 `series`。 |
| `q` | 可选，按标题搜索，最多 256 字符。 |
| `include_untrusted` | 可选，传 `1` 时也返回低可信度记录，默认只返回可信记录。 |
| `limit` | 每页条数，默认 50，范围 1 至 200。 |
| `offset`、`cursor` | 可选，二选一。`offset` 为从 0 开始的偏移量，`cursor` 使用上一页的 `meta.next_cursor`。 |

```sh
curl --fail-with-body -sS -b "$COOKIE_JAR" -c "$COOKIE_JAR" \
  "${ACTIVITY_BASE_URL:-http://127.0.0.1:8000}/v1/emby/history?from=2026-12-01&to=2026-12-09&limit=20"
```

成功返回 `200 OK`。`data` 中每条记录包含 `session_id`、`watched_at`、`day_key`、`media` 和 `playback`。`media` 提供标题、季集和图片等资料，`playback` 包含 `effective_watch_seconds` 及可用的播放进度信息。`meta` 提供 `total`、`limit`、`offset`、`next_cursor` 和 `has_more`。`has_more=false` 时结束分页。每日观影时长仍通过 `GET /v1/daily-stats` 查询，逐条观影会话可能跨午夜。

`media.year` 和 `media.series.year` 分别处理。上游年份为零、负数或 `null` 时返回 `null`，正数保留，缺省字段仍省略。服务端不推测年份，也不在单集与系列间相互填充。

| 状态码 | 含义 |
| --- | --- |
| `401` | 会话 Cookie 缺失、无效或已过期。 |
| `403` | 当前会话没有 Emby 账号，或返回 `detail.code=emby_reauthorize` 提示重新登录 Emby。 |
| `422` | 日期、分页或搜索参数无效。 |
| `429` | 上游限流，按 `Retry-After` 指定的秒数等待。 |
| `503` | 观影记录暂时不可用。 |

### Dashboard 查询

`GET /v1/daily-stats?start_date={start_date}&end_date={end_date}`

请求携带会话 Cookie。起止日期都使用 `YYYY-MM-DD`，并包含在查询范围内。单次可查询 1 至 366 天。同一账户、同日同类别取各安装实例上报的最大值。结果按日期升序，缺失日期和类别补零，区间内每日值按类别相加。

```sh
curl --fail-with-body -sS -b "$COOKIE_JAR" -c "$COOKIE_JAR" \
  "${ACTIVITY_BASE_URL:-http://127.0.0.1:8000}/v1/daily-stats?start_date=2026-12-07&end_date=2026-12-07"
```

成功返回 `200 OK`。所有时长字段的单位都是秒。

```json
{
  "timezone": "Asia/Shanghai",
  "days": [
    {
      "date": "2026-12-07",
      "durations_seconds": {"movie": 9154, "reading": 0, "exercise": 0, "music": 0}
    }
  ],
  "totals_seconds": {"movie": 9154, "reading": 0, "exercise": 0, "music": 0}
}
```

| 状态码 | 含义 |
| --- | --- |
| `401` | 会话 Cookie 缺失、无效或已失效。 |
| `422` | 日期缺失、格式错误，或区间不在 1 至 366 天之内。 |
| `503` | 统计服务暂时不可用。 |

## 首页剧集榜单

首页推荐请求 `GET /v1/home/tv-shows/summary`，点入后再请求 `GET /v1/home/tv-shows/{douban_id}`。客户端可用 `Accept-Encoding: gzip` 获取压缩响应。

原接口 `GET /v1/home/tv-shows` 从 SQLite 缓存返回国产剧、欧美剧、日剧和韩剧及其详情。匿名访问时 `subscribed` 固定为 `false`，每个 IP 每分钟最多请求 30 次，超限返回 `429` 和 `Retry-After`。登录后携带会话 Cookie 可查看本人的订阅状态。

Docker Compose 默认每天北京时间 05:00 刷新豆瓣四榜和分集排期，首页和日历默认每榜只取前 10 部。可通过 `ACTIVITY_HOME_TV_PER_CATEGORY` 调整每榜上限（1～20），通过 `ACTIVITY_TV_REFRESH_TIME` 调整刷新时间。启动时只补最近一次遗漏的刷新，四榜未齐保留旧快照，每个计划日最多重试两次。详见[部署与告警](docs/deployment.md#首页剧集刷新)。

[更新日历](docs/interfaces/home-tv-calendar.md) `GET /v1/home/tv-calendar` 默认返回北京今天起七天的节目。首页和日历只读 SQLite，共用匿名 IP 额度，支持匿名 `ETag` 和 `304`。登录响应使用 `no-store`。本周新完结仍以周日 09:00 为界。

分集和播出信息来自 [TVMaze](https://www.tvmaze.com/) 的[公开 API](https://www.tvmaze.com/api)，采用 [CC BY-SA](https://creativecommons.org/licenses/by-sa/4.0/) 许可。服务匹配目标季、筛选正集并换算北京时间。客户端展示或再分发这些资料时请保留署名、来源链接和相同许可。

每榜按原名次升序显示，只为展示范围内的剧标记本周新完结。超出范围或已离榜的剧不再追加到首页，已有订阅仍由独立扫描检查并推送。豆瓣提供全季集数但缺少实际更新进度时，剧集仍处于待确认状态。

后台会按豆瓣 ID 调用 PTGen，并缓存成功的结果。PTGen 未配置或查询失败时，剧集仍可展示，`ptgen` 字段为 `null`。

```sh
curl --fail-with-body -sS -b "$COOKIE_JAR" -c "$COOKIE_JAR" \
  "${ACTIVITY_BASE_URL:-http://127.0.0.1:8000}/v1/home/tv-shows"
```

响应包含四个分类。`ptgen_missing_douban_ids` 汇总首页当前展示且 `ptgen` 为 `null` 的豆瓣 ID，全部齐全时返回空数组。字段、示例和错误响应见 [首页剧集榜单接口文档](docs/interfaces/home-tv-shows.md)。

### 配置 PTGen

首次配置时，将 `config/example.toml` 复制到 `config/local.toml`，再填入 `ptgen.key`。`config/local.toml` 已被 Git 忽略。

```toml
[ptgen]
key = ""
```

Docker Compose 将 `config/` 只读挂载到容器。Linux 生产服务器上的配置文件可用 `sudo chown 10001:10001 config/local.toml` 和 `sudo chmod 600 config/local.toml` 设置权限，使容器的服务用户能读取密钥。首次启用挂载时运行 `docker compose up -d --build`，之后修改密钥时运行 `docker compose restart api`。

直接运行 Python 时默认读取 `config/local.toml`，可通过 `ACTIVITY_CONFIG_PATH` 指定其他文件。配置文件缺失或 `ptgen.key` 为空时，会回退到旧的 `PTGEN_TOKEN` 环境变量。定时任务遇到无效配置时继续刷新豆瓣榜单，PTGen 保持停用。

设置 `ACTIVITY_TV_REFRESH_ENABLED=0` 可暂停定时任务。需要立即刷新时可以执行以下命令。

```sh
docker compose exec -T api python -m activity_service.home_tv
```

## 测试

在宿主机用 Python 3.12 或更新版本运行测试。

```sh
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -e '.[test]'
python -m pytest -q
```

首页刷新按剧集并发获取详情、TVMaze 状态和缺失的 PTGen 资料。`ACTIVITY_TV_FETCH_WORKERS` 默认为 4，可设为 1–4；写入顺序与榜单排名保持一致。

建议 Uvicorn 继续以单 worker 运行。共用同一 SQLite 文件的进程通过 5 分钟任务租约互斥，每 100 秒续租，完成后释放；成功时间用于避免错开启动的进程重复执行同一轮。TV 文件锁仍保护手工强制刷新与定时刷新之间的互斥。
