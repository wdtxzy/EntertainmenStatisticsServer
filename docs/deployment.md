# 发布与回滚

在生产机的 `/opt/entertainmenstatistics` 中使用 Bash、Git、Docker Compose v2、flock、Python 3、GNU coreutils 和 curl 执行。运行账号需要访问 Docker、工作区和备份目录。当前 api 容器须 healthy，服务须向本机发布 8000 容器端口。发布前安排停写窗口，暂停导入并避开定时任务。核对要求原表仍存在，账号、日报和已入账事件等持久业务表行数不减少。允许新增记录以及会话、租约和缓存的正常增删。核对不能替代停写和备份。

```bash
scripts/deploy.sh --dry-run
scripts/deploy.sh
scripts/deploy.sh --ref origin/main
scripts/deploy.sh --ref <commit-or-tag> --prune-backups
```

`--dry-run` 可在任意目录打印步骤。正式发布先核对工作区、锁定发布流程，记录 Git 提交与当前镜像 ID，然后为镜像打 rollback 标签，并保存旧 Compose 定义和镜像覆盖文件。备份位于 `backups/<UTC timestamp>/`（700），含 SQLite 在线一致性快照、配对的加密密钥（600）、SHA256SUMS、密钥字节数与表行数。脚本从容器内 `activity` 用户读取数据库和密钥，SHA-256 会在复制后复核。请按敏感数据保管备份，并保留 rollback 标签。

默认获取 `origin/main`，把目标 ref 解析成提交后 detached checkout，使工作区精确对应发布版本。构建镜像并打上 `activity-statistics-service:<短SHA>-<UTC timestamp>`，只更新 api。等待 healthy 的上限为 60 秒；随后检查镜像 ID、重启次数、数据库权限和完整性、原有表行数、六次本机 healthz、一次 readyz 和本次启动日志。成功后会列出超过 30 天的时间戳备份目录，只有显式传入 `--prune-backups` 才删除。

切换阶段或逐项核对失败会加载备份中的 Compose 定义和 rollback 镜像，验证旧镜像 ID 和健康状态，并以非零状态退出。成功输出包含可复制的回滚命令。也可从备份目录手工执行（将时间戳替换为对应发布值）：

```bash
cd /opt/entertainmenstatistics
backup="$PWD/backups/20261224T103000Z"
docker compose --project-directory "$PWD" -p entertainmenstatistics \
  -f "$backup/compose.before.yaml" -f "$backup/rollback.override.yaml" \
  up -d --no-deps --no-build api
```

镜像回滚继续挂载原来的数据卷，工作区可能仍指向尝试发布的提交。下一次普通 Compose 更新前，根据 `before.txt` 核对并恢复目标提交。回退含不兼容迁移的版本前，应停写、另存当前数据并评估是否需要成对恢复 SQLite 和密钥；恢复快照会覆盖备份时刻之后的数据。

## 首页剧集刷新

| 环境变量 | Compose 默认值 | 用途 |
| --- | --- | --- |
| `ACTIVITY_TV_REFRESH_ENABLED` | `1` | 开启每日刷新和订阅扫描。设为 `0` 暂停。 |
| `ACTIVITY_TV_REFRESH_TIME` | `05:00` | 上海时区每日计划时点，24 小时制 `HH:MM`。格式错误会告警并使用默认值。 |
| `ACTIVITY_HOME_TV_PER_CATEGORY` | `10` | 首页和日历每类展示的剧集数量上限。小于 1 取 1，大于 20 取 20，非整数使用默认值。 |
| `ACTIVITY_TV_FETCH_WORKERS` | `4` | 每批并发数 1–4。单进程内所有 TVMaze 调用共享约每秒 1.5 次的额度，遇 429 暂停，遵守 Retry-After。 |

- 继续使用单 worker 和原 SQLite 卷。初始化为旧库增补 `refresh_day`、`is_released`、重试记录、目标季映射和分集表，无需 Redis。旧快照可直接读取，首次启动只补最近一个已到的计划时点。周日 09:00 仍划分「本周新完结」。
- 发布脚本会比对旧表行数。首次升级时补跑可能写入任务记录及榜单，应在核对期间用 `ACTIVITY_TV_REFRESH_ENABLED=0` 暂停，核对通过后恢复原开关并重建 api 容器。避免同时执行手工刷新。
- `daily_tv` 使用 SQLite 租约和文件锁。首轮失败后间隔 15 分钟、45 分钟各最多再试一次，默认约 05:15、06:00。遵守更长的 Retry-After。计划日和已成功的分类暂存于 `home_tv_attempts`，重启不会重置次数。下一计划日放弃旧重试。四榜齐全后在同一事务切换快照和有效分集，未成功前保留旧版。单剧排期不可用时保留上次有效数据。PTGen 在发布后补齐。
- 日志 `tv_refresh` 按 `charts`、`details`、`schedules`、`publish`、`ptgen` 记录阶段成功时间 `success_at`、耗时秒数 `seconds`、缺失比例 `missing_rate` 和 HTTP 429 次数 `rate_limited`。缺失包含无法唯一匹配的目标季。三次用尽或快照超过 26 小时会告警。查看 `/metrics` 的 `activity_job_consecutive_failures{job="daily_tv"}` 及阶段日志，核对来源限流和数据库可用性。
- 豆瓣四榜各请求 20 条，按名次截取后再去重、获取详情、匹配 TVMaze、更新分集和补齐 PTGen。调低上限后读取旧快照也会按新上限筛选。调高上限后，未收录的名次需等下次成功刷新才会出现。
- `/readyz` 的刷新任务名由 `weekly_tv` 改为 `daily_tv`，最近成功窗口为 26 小时。独立 `completion` 扫描保持 12 小时周期，照常查询超过展示上限及离榜的订阅，对 TVMaze 完结标志在推送前重新核验。每日发布后另跑 `current_completion` 检查可见剧的待通知项，不延后独立扫描。新排期字段不参与通知判定。

## MusicOps 收听统计

部署时通过受管环境变量注入以下配置，也可在私有 TOML 的 `[musicops]` 段使用对应键。地址和密钥优先使用非空环境变量，设定 `MUSICOPS_SYNC_TIMES` 会覆盖 TOML 时间表。所有 API 实例须使用同一组配置。

| 环境变量 | TOML 键 | 取值 |
| --- | --- | --- |
| `MUSICOPS_BASE_URL` | `base_url` | HTTPS origin，例如 `https://musicops.example.invalid`。只含主机和可选端口。 |
| `MUSICOPS_ENCRYPTION_KEY` | `encryption_key` | 独立生成的 Fernet 密钥，使用 32 字节随机数据的 URL 安全 Base64 编码。 |
| `MUSICOPS_SYNC_TIMES` | `sync_times` | 上海时区的每日同步时间，默认 `06:00,12:00,18:00`。使用英文逗号分隔的两位 `HH:MM`。空值、重复时间或格式错误时记录一条警告并使用默认值。 |

地址或密钥缺失时禁用 MusicOps 路由和同步任务。无效配置的诊断仅记录通用错误。上游临时故障会在账号级退避，单账号结果可通过 `activity_musicops_sync_total{result=...}` 观察。`/readyz` 独立于 MusicOps 上游。

以下三项仅通过环境变量生效，使用 Compose 时重新创建服务容器。所有实例同时切换，避免不同工作进程混用两种同步方式。

| 环境变量 | 默认值 | 行为 |
| --- | --- | --- |
| `ACTIVITY_MUSICOPS_INCREMENTAL` | 0 | 设为 1 启用变更日志、首日全量、近期榜及校准 |
| `ACTIVITY_MUSICOPS_ARTWORK` | 0 | 设为 1 在新生成的个人榜下发本人封面路径，可单独开启。现有榜待下次重算 |
| `ACTIVITY_MUSIC_MANUAL_CUTOFF_DATE` | 空 | 配置为负责人选定的 YYYY-MM-DD。上海当日零点起禁止音乐手填，统计只认对应日 MusicOps 值。格式错误拒绝启动。与上游是否可用无关 |

部署前备份数据库与独立密钥，核对工作区重建和 WAL 所需磁盘余量。先运行兼容迁移，开启增量后活跃绑定自动排队，无须用户重新绑定。确认日值、昨日榜、进度和队列正常再开启图片并设置统一切换日。反向代理对这些路由禁用缓存及原始 URL 日志。关闭封面立即停止下发和代理，关闭增量重启后清除重放工作区并恢复最近一年回填和八日刷新，已发布日值保留。重新开启会重新全量。撤销切换日会恢复手写入并重新纳入该日期以后的历史手填，需单独决定。

每个上游用户跨进程共享约一分钟最多 45 次、其中后台最多 30 次的预算。收到 429 后新功能开启时所有入口遵循更晚的退避时刻。关注 `activity_musicops_queue` 的 queued、dirty_age_seconds、sync_lag_seconds、yesterday_ready 与 active，以及 `activity_musicops_events_total` 的 page、rebuild、history_repair、unauthorized、rate_limited、local_limit、artwork_*，取图延迟使用 HTTP 路由模板指标。来源切换与合号后不得复用旧工作区或授权。原有 `ACTIVITY_MUSICOPS_CLEAR_ON_CHANGE` 行为见[接口说明](interfaces/musicops.md)。

取图使用 pyvips 及 pyvips-binary，限制 JPEG、PNG、WebP 专用解码器、输入 8 MiB 和每边 4096 像素，重编码移除原始元数据。维护时同步审查二进制包包含的 libvips 和原生编解码器安全公告、目标架构轮子可用性及依赖锁，Python 包审计不覆盖全部原生库。升级后在目标镜像验证三种格式和坏图拒绝。

`MUSICOPS_SYNC_INTERVAL_SECONDS` 已废弃。所有实例按 `Asia/Shanghai` 调度，可使用 UTC 系统时钟。每个账号相对计划时间错开 0 至 300 秒，多个实例共享 SQLite 租约并逐账号执行。服务重启时，仅补跑最近一个距当前不足 1 小时的时间点。每个账号会在发送请求前持久记录该时间点，进程中断后可继续处理该轮剩余账号。429 遵循 `Retry-After`，503 和超时按指数退避；常规故障重试到达或超过下一计划时间时并入该轮，限流遵循上述例外。401 将绑定置为 `reauth_required`，重新绑定后恢复。

现有发布脚本备份 SQLite 与 Emby 文件密钥。MusicOps 密钥需在密钥管理系统中单独备份，并在数据库快照记录中关联对应的密钥版本。恢复时先匹配快照和密钥版本，再启动 API。生产地址、密钥与个人令牌均按私密配置管理。

轮换时先停止所有 API 实例及写入，备份数据库与旧密钥。在离线事务内逐行使用旧 Fernet 密钥解开非空的 `musicops_bindings.encrypted_token`，用新密钥加密并验证能解出同一值后更新；任一验证失败则回滚。提交后统一切换服务密钥并启动实例，验证绑定状态、手动同步与最近成功时间。保留旧密钥直至依赖它的快照过期。遗失旧密钥时，可用新密钥启用服务，请受影响用户重新绑定以替换密文。

## Emby 身份核验与账号合并

登录仍要求客户端和统计服务核验到相同的上游用户 ID。服务从现有 Emby 同步密钥派生专用 HMAC-SHA256 子密钥，启动时为现有同步授权补录指纹。轮换同步密钥时需同时重加密同步授权，重新启动后会按当前授权重建指纹。旧密钥下已被替换的历史授权无法重新计算指纹。缺少密钥或无法解密时，Emby 登录返回 503。

每次登录在同一个 SQLite 写事务中查询主 ID、人工核验别名和授权指纹。多个主体冲突时登录返回 409，需人工核实。仅指纹匹配时沿用原账号，写入 UTC 审计和前缀警告。持续漂移也不改主 ID 或生成别名。登录响应保留本次验证的上游 ID，使用此 ID 作为本地缓存键的旧客户端可能仍会切换缓存。昵称不参与身份判断。

合并前由操作人员核实两个内部编号的归属，停止相关写入，确认无任务持有租约。使用 SQLite 在线备份 API 制作新的完整快照并检查完整性和各表行数。备份及其配套密钥按上文要求保管。下列命令从项目目录运行，先设置已确认的来源编号 SOURCE 和保留编号 TARGET。

```bash
umask 077
docker compose exec -T api python -m activity_service.merge_accounts \
  --from "$SOURCE" --into "$TARGET" --dry-run > reviewed-plan.json
# 人工核对所有行数、冲突、来源编号和保留编号后再执行
docker compose exec -T api python -m activity_service.merge_accounts \
  --from "$SOURCE" --into "$TARGET" --apply --expect-plan < reviewed-plan.json
```

试运行只读打开原库，在内存副本上执行全流程。每张表四列依次为合并前来源和目标行数、合并后来源和目标行数。存在未知账号列或活跃任务时中止。正式执行使用单个立即写事务，传入已审阅计划时会在提交前逐项比对报告，报告差异或外键错误都会回滚。计划只包含行数和冲突摘要，不能代替停写。

观影和阅读按日期取最大秒数，阅读镜像重建，书架取有记录的最新快照。运动按幂等键去重，手工上报按会话去重后重算事件日汇总。来源的有效音乐绑定优先于目标的停用或需重新授权绑定，来源待通知订阅优先于目标已取消订阅。这两种情况在 `prefer_source` 列出，其余唯一键冲突仍保留目标，已发送的通知不会重发。别名摘要属于第三个账号时整笔回滚。来源普通会话和 PRD 会话撤销，设备需重新登录。来源本地编号保留在 users 和 merged_accounts 中，禁止本地登录，移除来源 Emby 和 PRD 资料。合号时在 `emby_aliases` 同时保存经核验的来源 ID 原值及摘要，原值与主资料一样以文本保存，按个人资料保护数据库和备份。身份匹配仍使用摘要，报告和日志不输出完整别名。重复执行同一合并会返回已合并状态。提交后若需恢复，先停写并获得恢复批准，再按上文配对恢复快照并核对新增数据。

### 补录旧版合号别名

启动时为旧库增加可空的 `emby_aliases.external_user_id`。旧记录只有摘要，无法直接列出原值。该别名再次通过上游核验时，登录事务会按账号和摘要自动补录。若用户一直使用主 ID 登录，可在升级后使用原合并的来源编号、保留编号和可信的合号前 SQLite 快照补录。快照须能由容器内服务用户只读访问。示例中 `BACKUP` 为宿主机上的快照绝对路径。

```bash
umask 077
restore=(docker compose run --rm --no-deps -T -v "$BACKUP:/tmp/before.sqlite3:ro" api
  python -m activity_service.merge_accounts --from "$SOURCE" --into "$TARGET"
  --alias-backup /tmp/before.sqlite3)
"${restore[@]}" --dry-run > reviewed-alias.json
# 核对来源、目标与状态后执行
"${restore[@]}" --apply --expect-plan < reviewed-alias.json
```

`--alias-backup` 只补录已完成合号的别名。它核对 `merged_accounts` 的归属，按来源编号读取备份中的主 ID，核对目标账号已有的别名摘要后才填入空值。不会新增别名或重新合并账号。试运行和正式执行均不输出 ID 原值。

## 代理和注册

仅向宿主机回环端口发布 API。用 `docker inspect -f '{{range .NetworkSettings.Networks}}{{.Gateway}}{{end}}' "$(docker compose ps -q api)"` 核对实际来源网关，把回环与该地址以逗号分隔传给 `FORWARDED_ALLOW_IPS`，不要使用通配符。Nginx 须覆盖 `Host $host`、`X-Forwarded-For $remote_addr` 和 `X-Forwarded-Proto $scheme`，避免客户端伪造转发链。HTTPS 会话应带 Secure。若不提供本地注册，可设 `ACTIVITY_ALLOW_REGISTRATION=0`，已注册账号仍可登录。每个进程最多同时执行 3 个 Argon2 操作，增加 worker 时须重新核算内存。

运维端点和 API 文档仅允许回环、RFC 1918 或 IPv6 ULA 地址直连。反向代理必须覆盖转发头并限制访问。容器端口仍只发布到回环，避免未设置转发头的代理把公网访问伪装成内网直连。会话闲置 30 天失效，最近使用时间每 5 分钟至多续写一次，签发新会话时按索引清理两类过期记录。

## 复核旧 TVMaze 完结标记

运行 `docker compose exec -T api python -m activity_service.repair_tv_completion --dry-run` 只读检查本地快照，不请求上游。输出仅含需要复核的剧名、排期和集数异常。缺少缓存不能证明误判。核对豆瓣详情和目标季排期后，先备份，再用 `--title '待核对剧名' --dry-run` 确认唯一命中。只有经批准后将 `--dry-run` 换成 `--apply` 才会回退该剧的 TVMaze 完结标志。重名、未命中或未指定剧名时拒绝执行。脚本不改订阅、已发送通知或观影数据。
