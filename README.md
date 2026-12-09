# 个人活动时长统计服务

客户端可以上报观影、阅读、健身、听歌的单次会话时长，并查询个人汇总和各周期排行榜。每日累计接口同样使用会话 Cookie。

## Docker 部署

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

客户端应保存登录响应的 Cookie，并在同一服务地址的后续请求中自动携带和更新。Cookie 的作用范围为 `/v1`，设置 `HttpOnly` 和 `SameSite=Lax`，HTTPS 下还设置 `Secure`。会话闲置满 30 天后失效，缺少、过期或失效的 Cookie 返回 `401`。浏览器写请求使用与 API 相同的来源。退出会撤销当前会话并清除 Cookie。

普通和 Emby 会话用于每日累计和健身接口。PRD 会话用于 PRD 上报、个人统计和排行榜。任意一种会话均可访问首页。

### 客户端升级

原先向业务接口发送 Bearer 令牌的客户端需要重新登录，并使用支持 Cookie 的 HTTP 客户端保存会话。登录成功后，客户端继续使用同一 Cookie 存储上报和查询。收到 `401` 时，重新登录获取会话，再重试原请求。Emby 个人密钥和 PRD 预发令牌继续用于各自的登录接口。

## PRD v1.0 接口

由集成方预先分配用户 ID，在服务端登记用户和令牌。已有令牌时使用 `--token-stdin` 从标准输入导入。省略该选项时，命令生成并一次性输出新的随机令牌。

```sh
TOKEN=$(docker compose exec -T api python -m activity_service.provision demo-prd)
```

使用 `POST /v1/auth/prd` 交换会话，登录请求携带 `X-User-Id` 和 `Authorization: Bearer <token>`，成功返回 `204` 并签发 Cookie。后续业务请求使用该 Cookie。用户 ID 区分大小写，长度为 1 至 64 个无空格 ASCII 可打印字符。服务端只保存令牌摘要。

| 方法和路径 | 结果 |
| --- | --- |
| `POST /v1/reports` | 接收 `type`、`durationSeconds`、`sessionId`、`clientTimestamp`，成功返回 `204`。 |
| `GET /v1/personal-stats` | 返回当前用户四类时长及总时长。省略 `period` 时统计全部已入账会话。 |
| `GET /v1/leaderboards?type=movie&period=this_week` | 返回一个榜单的 Top 20 和当前用户的名次及时长。 |

- `type` 可用值为 `movie`、`reading`、`fitness`、`music`。`durationSeconds` 为 1 至 86400 的整数。客户端为每次会话生成一个长度为 1 至 128 的 `sessionId`，并在重试时复用。相同用户和 `sessionId` 的有效上报均返回成功，时长只记一次。
- `clientTimestamp` 使用带时区的 RFC 3339 格式，供审计参考。入账日期取服务端接收时刻对应的北京时间。
- 周期统一采用 `Asia/Shanghai`。可用值为 `yesterday`、`this_week`、`this_month`、`last_month`、`last_180_days`、`year_to_date`。本周从周一开始，近 180 天按查询时刻向前滚动 180×24 小时。
- 榜单按时长降序、同分按 `userId` 升序排列。`rank` 是并列名次，例如 `1, 1, 3`。连续的 `position` 表示展示顺序，例如 `1, 2, 3`。自己的名次和顺序也随 `me` 返回。零时长用户没有展示顺序。榜单为空时，`me.rank` 返回 `null`。
- 现有 SQLite 数据库会在启动时增加会话、日汇总和外部分配用户表。PRD 查询统计由 `POST /v1/reports` 入账的会话。既有每日累计记录可通过 `GET /v1/daily-stats` 查询。

```sh
BASE=http://127.0.0.1:8000
COOKIE_JAR=$(mktemp)

curl --fail-with-body -sS -c "$COOKIE_JAR" -X POST "$BASE/v1/auth/prd" \
  -H 'X-User-Id: demo-prd' -H "Authorization: Bearer $TOKEN"

curl --fail-with-body -sS -b "$COOKIE_JAR" -c "$COOKIE_JAR" "$BASE/v1/reports" \
  -H 'Content-Type: application/json' \
  -d '{"type":"movie","durationSeconds":1200,"sessionId":"example-session-1","clientTimestamp":"2026-12-08T14:00:00+08:00"}'

curl --fail-with-body -sS -b "$COOKIE_JAR" -c "$COOKIE_JAR" "$BASE/v1/personal-stats"

curl --fail-with-body -sS -b "$COOKIE_JAR" -c "$COOKIE_JAR" "$BASE/v1/leaderboards?type=movie&period=this_week"
```

### 监控与核对

通过内部 `GET /metrics` 采集 Prometheus 请求计数和延迟直方图。按 `event` 和 `status` 计算上报成功率、接口错误率，按延迟直方图计算 P95。公网反向代理应限制 `/metrics` 的访问。

应用为 `report_received`、`personal_query`、`leaderboard_query` 输出结构化日志。日志中的用户标识使用摘要。SQLite 查询超时或数据库忙时返回 `503`，并记录警告。对账可用 `report_event` 按用户、类别、日期分组求和，再与 `user_daily_duration` 比对。

## 每日累计接口

| 方法和路径 | 结果 |
| --- | --- |
| `POST /v1/auth/register` | 创建账户，返回 `201`。用户名按不区分大小写的方式检查唯一性，重复时返回 `409`。 |
| `POST /v1/auth/login` | 签发会话 Cookie，返回账户统计时区。 |
| `POST /v1/auth/emby` | 核验宇宙服个人密钥，按 Emby 用户 ID 创建或查找账户，签发会话 Cookie 并返回用户资料。见 [Emby 接入](#emby-接入)。 |
| `POST /v1/workouts` | 上报一次运动的日期、时长、类型和卡路里。见 [健身上报接口](docs/interfaces/workouts.md)。 |
| `PUT /v1/daily-reports/{date}/{activity}` | 保存该设备在指定日期和类别的累计秒数，成功返回 `204`。 |
| `GET /v1/daily-stats?start_date=…&end_date=…` | 返回按日期升序排列的 `days` 和分类合计 `totals_seconds`。 |
| `POST /v1/auth/logout` | 撤销当前会话并清除 Cookie，返回 `204`。 |

- 用户名使用 3 至 32 个 ASCII 字母、数字、下划线或连字符。密码长度为 10 至 128 个字符。注册时的 `timezone` 默认为 `Asia/Shanghai`。
- 每个客户端安装时生成并持久保存一个 UUID，用作登录的 `installation_id`。上报、查询、退出请求携带会话 Cookie。同一账户的同一安装再次登录时会换发会话。
- 上报日期使用账户统计时区和 `YYYY-MM-DD` 格式，类别为 `movie`、`reading`、`exercise` 或 `music`。时长为整秒，通常以该自然日实际经过的秒数为上限。Emby 观影上报固定以 86400 秒为上限。
- 每台设备为每个日期和类别维护从 1 开始的 `revision`。累计值变化时使用更高版本，超时重试时发送原来的版本和值。版本较旧或同版本对应不同的秒数时返回 `409`。
- 查询包含起止日期，单次最多 366 天，缺失日期和类别补零。每日每类先取各设备上报的最大值，区间合计再将这些每日值相加。例如两台设备同一天上报听歌 50 分钟和 35 分钟，当天结果是 50 分钟。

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

统计服务独立向宇宙服核验密钥，并比对核验结果与请求体的 `user_id`。首次登录创建账号，后续登录沿用统计数据，并以核验后的资料更新用户信息。

成功返回 `200 OK`，通过 `Set-Cookie` 签发会话，并设置 `Cache-Control: no-store`。

```json
{
  "timezone": "Asia/Shanghai",
  "profile": {
    "user_id": "example-emby-user-id",
    "user_name": "example-user",
    "display_name": "示例用户",
    "avatar_url": null
  }
}
```

后续示例沿用登录时的 `COOKIE_JAR`。同一账号、同一安装重新登录时会替换旧会话。会话闲置满 30 天后失效，可用个人 API 密钥重新登录。

| 状态码 | 含义 |
| --- | --- |
| `401` | 个人 API 密钥缺失或无效。 |
| `403` | 密钥所属用户与请求的 `user_id` 不一致。 |
| `422` | 请求体校验失败，例如缺少必填字段、头像地址不合法或安装 ID 不是有效 UUID。 |
| `429` | 登录限流，按 `Retry-After` 指定的秒数等待后重试。 |
| `503` | 宇宙服暂时无法核验密钥，或统计服务暂时不可用。 |

### 上报每日观影时长

`PUT /v1/daily-reports/{date}/movie`

请求携带会话 Cookie 和 `Content-Type: application/json`。客户端从宇宙服的 `GET /api/v1/me/stats/daily?from={date}&to={next_date}` 拉取对应日期的数据。宇宙服的查询包含起始日，截止日为次日且不计入。客户端确认该日期的记录为 `finalized=true` 后，将其中的 `watch_seconds` 作为 `duration_seconds`。

| 字段 | 位置 | 说明 |
| --- | --- | --- |
| `date` | 路径 | 实际观影日期，按北京时间使用 `YYYY-MM-DD`，支持补报历史日期。 |
| `movie` | 路径 | 观影类别。该每日累计接口也支持 `reading`、`exercise`、`music`。 |
| `duration_seconds` | 必填请求体字段 | 当天有效观影的累计整秒数，范围为 0 至 86400。 |
| `revision` | 必填请求体字段 | 同一安装、日期和类别的版本号，从 1 开始。 |

超时重试时发送原版本和原累计秒数。修正时递增版本，并提交修正后的全天累计值。

```sh
curl --fail-with-body -sS -b "$COOKIE_JAR" -c "$COOKIE_JAR" \
  -X PUT "${ACTIVITY_BASE_URL:-http://127.0.0.1:8000}/v1/daily-reports/2026-12-07/movie" \
  -H 'Content-Type: application/json' \
  -d '{"duration_seconds":9154,"revision":1}'
```

| 状态码 | 含义 |
| --- | --- |
| `204` | 保存成功，或相同版本和秒数已保存。响应体为空。 |
| `401` | 会话 Cookie 缺失、无效或已失效。 |
| `409` | 版本低于已保存版本，或同一版本提交了不同的秒数。 |
| `422` | 日期、时长或版本校验失败，例如未来日期、时长越界或版本小于 1。 |
| `503` | 服务暂时不可用，稍后用原版本和原累计值重试。 |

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

`GET /v1/home/tv-shows` 返回客户端首页用的国产剧、欧美剧、日剧和韩剧。登录后携带会话 Cookie 调用，接口读取 SQLite 缓存。

Docker Compose 默认启用刷新任务，每周日北京时间 09:00 获取豆瓣「选剧集」页面的四个分类，每类最多 20 条。服务启动时会补跑最近一次遗漏的刷新。榜单拉取失败时保留上次成功的结果，并在 15 分钟后重试。

已确认完结的上榜剧按原榜单顺序显示。未完结或缺少明确进度的剧会保留并在后续刷新时复查。以前上榜的剧确认完结时，即使已离榜也会在当周展示。豆瓣提供全季集数但缺少实际更新进度时，剧集仍处于待确认状态。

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
