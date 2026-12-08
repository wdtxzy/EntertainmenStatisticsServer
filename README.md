# 个人活动时长统计服务

客户端可以上报观影、阅读、锻炼、听歌的每日累计秒数，并查询指定范围内的每日统计和分类合计。数据按账户隔离。

## Docker 部署

安装并启动 Docker（含 Compose 插件），在项目目录运行以下命令。

```sh
docker compose up -d --build
docker compose ps
```

本地启动后可打开 [Swagger UI](http://127.0.0.1:8000/docs)，也可以查看 [OpenAPI JSON](http://127.0.0.1:8000/openapi.json) 和 [健康检查](http://127.0.0.1:8000/healthz)。

- 容器内使用 Python 3.12，以非 root 用户运行单个 Uvicorn worker。SQLite 数据保存在命名卷 `activity-data` 中，更新镜像、重建容器或执行 `docker compose down` 后都会保留。保留数据时使用 `docker compose down` 停机，`docker compose down -v` 会删除数据卷。
- Compose 默认将服务绑定到宿主机的 `127.0.0.1:8000`。可在项目目录的 `.env` 中设置 `ACTIVITY_BIND_HOST` 和 `ACTIVITY_PORT`，修改后重新运行 `docker compose up -d`。
- 面向公网时通过反向代理提供 HTTPS。代理将请求转发到服务端口并设置转发头。将 `FORWARDED_ALLOW_IPS` 设置为容器实际收到连接时看到的受信代理来源地址，以便按客户端 IP 限流。每个 IP 每分钟可注册 10 次、登录 30 次，达到上限时返回 `429` 和 `Retry-After`。
- 使用 `docker compose logs -f api` 查看日志。更新代码后重新运行 `docker compose up -d --build`。

## 客户端接入

| 方法和路径 | 结果 |
| --- | --- |
| `POST /v1/auth/register` | 创建账户，返回 `201`。用户名按不区分大小写的方式检查唯一性，重复时返回 `409`。 |
| `POST /v1/auth/login` | 返回 `access_token` 和账户统计时区。 |
| `PUT /v1/daily-reports/{date}/{activity}` | 保存该设备在指定日期和类别的累计秒数，成功返回 `204`。 |
| `GET /v1/daily-stats?start_date=…&end_date=…` | 返回按日期升序排列的 `days` 和分类合计 `totals_seconds`。 |
| `POST /v1/auth/logout` | 撤销当前设备的令牌，返回 `204`。 |

- 用户名使用 3 至 32 个 ASCII 字母、数字、下划线或连字符。密码长度为 10 至 128 个字符。注册时的 `timezone` 默认为 `Asia/Shanghai`。
- 每个客户端安装时生成并持久保存一个 UUID，用作登录的 `installation_id`。上报、查询、退出请求携带 `Authorization: Bearer <access_token>`。同一账户的同一安装再次登录时会换发令牌。令牌闲置满 30 天后需要重新登录。
- 上报日期使用账户统计时区和 `YYYY-MM-DD` 格式，类别为 `movie`、`reading`、`exercise` 或 `music`。时长为整秒，最大值取该日期在统计时区实际经过的秒数。
- 每台设备为每个日期和类别维护从 1 开始的 `revision`。累计值变化时使用更高版本，超时重试时发送原来的版本和值。版本较旧或同版本对应不同的秒数时返回 `409`。
- 查询包含起止日期，单次最多 366 天，缺失日期和类别补零。每日每类先取各设备上报的最大值，区间合计再将这些每日值相加。例如两台设备同一天上报听歌 50 分钟和 35 分钟，当天结果是 50 分钟。

## 请求示例

```sh
BASE=http://127.0.0.1:8000

curl --fail-with-body -sS "$BASE/v1/auth/register" \
  -H 'Content-Type: application/json' \
  -d '{"username":"demo","password":"local-demo-password","timezone":"Asia/Shanghai"}'

TOKEN=$(curl --fail-with-body -sS "$BASE/v1/auth/login" \
  -H 'Content-Type: application/json' \
  -d '{"username":"demo","password":"local-demo-password","installation_id":"87513cfc-cd56-4941-896f-eb3c63ab0262"}' \
  | docker compose exec -T api python -c 'import json, sys; print(json.load(sys.stdin)["access_token"])')

curl --fail-with-body -sS -X PUT "$BASE/v1/daily-reports/2025-01-01/music" \
  -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"duration_seconds":3000,"revision":1}'

curl --fail-with-body -sS \
  "$BASE/v1/daily-stats?start_date=2025-01-01&end_date=2025-01-01" \
  -H "Authorization: Bearer $TOKEN"

curl --fail-with-body -sS -X POST "$BASE/v1/auth/logout" \
  -H "Authorization: Bearer $TOKEN"
```

## 测试

在宿主机用 Python 3.12 或更新版本运行测试。

```sh
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -e '.[test]'
python -m pytest -q
```
