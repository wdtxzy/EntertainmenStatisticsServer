# 发布与回滚

在生产机的 `/opt/entertainmenstatistics` 中使用 Bash、Git、Docker Compose v2、flock、Python 3、GNU coreutils 和 curl 执行。运行账号需要访问 Docker、工作区和备份目录。当前 api 容器须 healthy，服务须向本机发布 8000 容器端口。发布前安排停写窗口，暂停导入并避开定时任务。核对使用在线备份时刻的各表行数，合法的并发写入也会使核对失败。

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

## MusicOps 收听统计

部署时通过受管环境变量注入以下配置，也可在私有 TOML 的 `[musicops]` 段使用对应键。地址和密钥优先使用非空环境变量，设定 `MUSICOPS_SYNC_TIMES` 会覆盖 TOML 时间表。所有 API 实例须使用同一组配置。

| 环境变量 | TOML 键 | 取值 |
| --- | --- | --- |
| `MUSICOPS_BASE_URL` | `base_url` | HTTPS origin，例如 `https://musicops.example.invalid`。只含主机和可选端口。 |
| `MUSICOPS_ENCRYPTION_KEY` | `encryption_key` | 独立生成的 Fernet 密钥，使用 32 字节随机数据的 URL 安全 Base64 编码。 |
| `MUSICOPS_SYNC_TIMES` | `sync_times` | 上海时区的每日同步时间，默认 `06:00,12:00,18:00`。使用英文逗号分隔的两位 `HH:MM`。空值、重复时间或格式错误时记录一条警告并使用默认值。 |

地址或密钥缺失时禁用 MusicOps 路由和同步任务。无效配置的诊断仅记录通用错误。上游临时故障会在账号级退避，单账号结果可通过 `activity_musicops_sync_total{result=...}` 观察。`/readyz` 独立于 MusicOps 上游。

`MUSICOPS_SYNC_INTERVAL_SECONDS` 已废弃。所有实例按 `Asia/Shanghai` 调度，可使用 UTC 系统时钟。每个账号相对计划时间错开 0 至 300 秒，多个实例共享 SQLite 租约并逐账号执行。服务重启时，仅补跑最近一个距当前不足 1 小时的时间点。每个账号会在发送请求前持久记录该时间点，进程中断后可继续处理该轮剩余账号。429 遵循 `Retry-After`，503 和超时按指数退避；重试到达或超过下一计划时间时并入该轮。401 将绑定置为 `reauth_required`，重新绑定后恢复。

现有发布脚本备份 SQLite 与 Emby 文件密钥。MusicOps 密钥需在密钥管理系统中单独备份，并在数据库快照记录中关联对应的密钥版本。恢复时先匹配快照和密钥版本，再启动 API。生产地址、密钥与个人令牌均按私密配置管理。

轮换时先停止所有 API 实例及写入，备份数据库与旧密钥。在离线事务内逐行使用旧 Fernet 密钥解开非空的 `musicops_bindings.encrypted_token`，用新密钥加密并验证能解出同一值后更新；任一验证失败则回滚。提交后统一切换服务密钥并启动实例，验证绑定状态、手动同步与最近成功时间。保留旧密钥直至依赖它的快照过期。遗失旧密钥时，可用新密钥启用服务，请受影响用户重新绑定以替换密文。
