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
