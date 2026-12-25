# 健身上报接口

`POST /v1/workouts` 用于上报一次运动。请求携带普通或 Emby 登录签发的 `activity_session` Cookie 和 `Content-Type: application/json`。示例中的 `COOKIE_JAR` 为登录时保存 Cookie 的文件。见 [会话 Cookie](../../README.md#会话-cookie)。

| 必填字段 | 类型 | 含义 |
| --- | --- | --- |
| `date` | string | 运动归属日期，格式为 `YYYY-MM-DD`，按账户统计时区解释。支持补报历史日期。 |
| `duration_seconds` | integer | 运动时长，单位为秒，范围为 1 至 2147483647。 |
| `activity_type` | integer | Apple HealthKit 的训练类型枚举值。iOS 客户端可直接传入 `workout.workoutActivityType.rawValue`。 |
| `calories_kcal` | number | 运动消耗的千卡，允许小数和 0。 |

例如跑步为 `37`，骑行是 `13`，游泳是 `46`，传统力量训练是 `50`，步行是 `52`，其他类型是 `3000`。完整枚举见本项目的 [WorkoutActivityType](../../activity_service/workouts.py) 和 [Apple HealthKit 文档](https://developer.apple.com/documentation/healthkit/hkworkoutactivitytype)。已有的 Apple 弃用类型可继续用于补报历史数据。

可选请求头 `Idempotency-Key` 用于跨设备重试和去重，建议使用 `HKWorkout.uuid.uuidString`。该键最多 128 个可打印 ASCII 字符，且不含空格。同一账户用同一键重传相同内容仍返回 `204`，但只记录一次。复用同一键提交不同内容时返回 `409`。省略请求头时，每次成功调用都会记为一条运动。

```sh
curl --fail-with-body -sS -b "$COOKIE_JAR" -c "$COOKIE_JAR" -X POST \
  "${ACTIVITY_BASE_URL:-http://127.0.0.1:8000}/v1/workouts" \
  -H 'Content-Type: application/json' \
  -H 'Idempotency-Key: 3fb5c8d4-fb05-4032-8e61-507478c5f44c' \
  -d '{"date":"2026-12-08","duration_seconds":1800,"activity_type":37,"calories_kcal":243.5}'
```

| 状态码 | 含义 |
| --- | --- |
| `204` | 记录成功，或相同键和内容已记录。响应体为空。 |
| `401` | 会话 Cookie 缺失、无效或已失效。 |
| `403` | 会话类型不支持健身上报，或浏览器从其他来源提交写请求。 |
| `409` | 同一账户的幂等键已用于不同的运动内容。 |
| `422` | 字段或幂等键校验失败，例如日期在账户时区的未来、运动类型无效、时长非正整数或热量为负。 |
| `503` | 统计服务暂时不可用。 |

`GET /v1/daily-stats` 的 `exercise` 会按日期累计单次运动时长。如果同一天还有客户端通过每日累计接口上报健身时长，统计取单次运动合计与各设备每日累计值中的最大值，避免两个接口提交的同一批运动重复计时。每个日期的运动统计最多计入 86400 秒。单次运动仍保存完整时长和卡路里。

## 撤回和重试

用相同的 `Idempotency-Key` 请求头调用 `DELETE /v1/workouts` 可撤回本账号对应运动。无记录或重复撤回也返回 204。缺少键返回 422。删除后可重新上报。客户端应始终复用训练自身的 UUID，未带键的旧记录不能按键撤回。为兼容旧版，默认仍允许无键 POST。所有 Emby 客户端升级后，可设置 `ACTIVITY_REQUIRE_WORKOUT_KEY=1`，届时 Emby 的无键 POST 返回 422。
