#!/usr/bin/env bash
set -euo pipefail
umask 077

root=/opt/entertainmenstatistics
project=entertainmenstatistics
ref=origin/main
dry_run=false
prune=false
usage() { echo 'Usage: deploy.sh [--ref GIT_REF] [--dry-run] [--prune-backups]'; }
while (($#)); do
    case "$1" in
        --ref) [[ $# -ge 2 && -n $2 && $2 != -* ]] || { usage >&2; exit 2; }
               ref=$2; shift 2 ;;
        --dry-run) dry_run=true; shift ;;
        --prune-backups) prune=true; shift ;;
        -h|--help) usage; exit 0 ;;
        *) usage >&2; exit 2 ;;
    esac
done

if "$dry_run"; then
    printf '%s\n' \
        "1. Check $root, clean Git worktree and healthy api." \
        '2. Create private backups/<UTC timestamp> and record Git commit and image ID.' \
        '3. Tag current image for rollback and save Compose override.' \
        '4. Back up SQLite online and copy its cipher key. Verify integrity, hashes and counts.' \
        "5. Fetch origin, check out $ref detached, build and start api." \
        '6. Poll Docker health every 2s for up to 60s.' \
        '7. Check image, health, restarts, SQLite mode/integrity/counts, 6 healthz responses, readyz and logs.' \
        '8. On a failed release check, restore the saved image and verify health.' \
        "9. List backups older than 30 days. Delete listed backups: $prune."
    exit 0
fi

die() { echo "Deployment stopped: $*" >&2; exit 1; }
[[ $(pwd -P) == "$root" ]] || die "run in $root"
[[ $(git rev-parse --show-toplevel) == "$root" ]] || die "unexpected worktree"
[[ ! -L backups ]] || die 'backups must be a local directory'
# Keep two operators from changing checkout or Compose state at the same time.
exec 9<"$root"
flock -n 9 || die 'another deployment holds the lock'
dirty=$(git status --porcelain --untracked-files=normal -- . ':(exclude)backups')
[[ -z $dirty ]] || die 'working tree has changes'
compose=(docker compose --project-directory "$root" -p "$project" -f compose.yaml)
old_id=$("${compose[@]}" ps -q api)
health() { docker inspect -f '{{.State.Health.Status}}' "$1"; }
[[ -n $old_id && $(health "$old_id") == healthy ]] || die 'current api is not healthy'
old_image=$(docker inspect -f '{{.Image}}' "$old_id")
old_commit=$(git rev-parse HEAD)

ts=$(date -u +%Y%m%dT%H%M%SZ)
backup="$root/backups/$ts"
mkdir -p backups
mkdir -m 700 "$backup"
rollback_image="activity-statistics-service:rollback-$ts"
printf 'commit=%s\nimage=%s\n' "$old_commit" "$old_image" > "$backup/before.txt"
docker image tag "$old_image" "$rollback_image"
printf 'services:\n  api:\n    image: "%s"\n    pull_policy: never\n' "$rollback_image" > "$backup/rollback.override.yaml"
cp compose.yaml "$backup/compose.before.yaml"
rollback_compose=(docker compose --project-directory "$root" -p "$project" -f "$backup/compose.before.yaml"
                  -f "$backup/rollback.override.yaml")
rollback_cmd=("${rollback_compose[@]}" up -d --no-deps --no-build api)

wait_healthy() {
    local container=$1 deadline=$((SECONDS + 60))
    while ((SECONDS < deadline)); do
        [[ $(health "$container") == healthy ]] && return 0
        sleep 2
    done
    return 1
}

rollback() {
    local failed=$1 restored
    echo "Failed check: $failed" >&2
    echo "Rolling back to $rollback_image" >&2
    if "${rollback_cmd[@]}" && restored=$("${rollback_compose[@]}" ps -q api) &&
       wait_healthy "$restored" && [[ $(docker inspect -f '{{.Image}}' "$restored") == "$old_image" ]]; then
        echo 'Previous image is healthy.' >&2
    else
        echo "Rollback could not be verified. Inspect $backup and the api container." >&2
    fi
    exit 1
}

# The container writes only to its private temporary directory. Copy the
# snapshot and paired key without passing their contents through the terminal.
stage=$(docker exec -u activity "$old_id" python -c '
import hashlib, os, shutil, sqlite3, tempfile
from contextlib import closing
from pathlib import Path
db = Path(os.environ["ACTIVITY_DB_PATH"])
key = Path(os.environ.get("ACTIVITY_EMBY_SYNC_KEY_PATH") or db.with_suffix(".emby-sync.key"))
stage = Path(tempfile.mkdtemp(prefix="activity-deploy-"))
try:
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as src, closing(sqlite3.connect(stage / "activity.sqlite3")) as dst:
        src.backup(dst)
    shutil.copyfile(key, stage / "activity.emby-sync.key")
    with (stage / "SHA256SUMS").open("w") as manifest:
        for name in ("activity.sqlite3", "activity.emby-sync.key"):
            file = stage / name
            file.chmod(0o600)
            with file.open("rb") as stream:
                digest = hashlib.file_digest(stream, "sha256").hexdigest()
            print(digest, " " + name, file=manifest)
except BaseException:
    shutil.rmtree(stage)
    raise
print(stage)')
[[ $stage =~ ^/tmp/activity-deploy-[a-zA-Z0-9_]+$ ]] || die 'unexpected backup staging path'
clean_stage() { docker exec -u activity "$old_id" rm -rf -- "$stage"; }
trap clean_stage EXIT
for file in activity.sqlite3 activity.emby-sync.key SHA256SUMS; do
    docker cp "$old_id:$stage/$file" "$backup/$file"
    chmod 600 "$backup/$file"
done
clean_stage
trap - EXIT

# Run this same query against a consistent snapshot both before and after release.
check_db='
import json, os, sqlite3, stat, sys
from pathlib import Path
path = Path(sys.argv[1] if len(sys.argv) == 2 else os.environ["ACTIVITY_DB_PATH"])
if stat.S_IMODE(path.stat().st_mode) != 0o600:
    sys.exit("unexpected database mode")
with sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True) as db:
    db.execute("BEGIN")
    if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
        sys.exit("database integrity check failed")
    counts = {}
    for (name,) in db.execute("SELECT name FROM sqlite_schema WHERE type = ?", ("table",)):
        quoted = chr(34) + name.replace(chr(34), chr(34) * 2) + chr(34)
        counts[name] = db.execute("SELECT count(*) FROM " + quoted).fetchone()[0]
    print(json.dumps(counts, sort_keys=True, indent=2))'
python3 -c "$check_db" "$backup/activity.sqlite3" > "$backup/table_counts.txt"
(
    cd "$backup"
    sha256sum --check --status SHA256SUMS
    wc -c < activity.emby-sync.key > key.bytes
    [[ -s activity.emby-sync.key ]]
)

git fetch --prune origin || rollback 'git fetch'
commit=$(git rev-parse --verify --end-of-options "$ref^{commit}") || rollback 'resolve target ref'
git checkout --detach "$commit" || rollback 'checkout'
short=$(git rev-parse --short HEAD) || rollback 'read new commit'
new_image="activity-statistics-service:$short-$ts"
# Tag the exact image built for this project, including build-only services.
compose_image=$("${compose[@]}" config --images api) || rollback 'resolve Compose image'
"${compose[@]}" build api || rollback 'build image'
docker image tag "$compose_image" "$new_image" || rollback 'tag new image'
"${compose[@]}" up -d --no-deps api || rollback 'start api'
new_id=$("${compose[@]}" ps -q api) || rollback 'find new container'
wait_healthy "$new_id" || rollback '60-second health deadline'

image_id=$(docker image inspect -f '{{.Id}}' "$new_image") || rollback 'inspect release tag'
[[ $(docker inspect -f '{{.Image}}' "$new_id") == "$image_id" ]] || rollback 'running image ID'
[[ $(health "$new_id") == healthy ]] || rollback 'container health'
[[ $(docker inspect -f '{{.RestartCount}}' "$new_id") == 0 ]] || rollback 'restart count'
docker exec -u activity "$new_id" python -c "$check_db" > "$backup/table_counts.after.txt" || rollback 'database mode or integrity'
python3 -c '
import json, sys
from pathlib import Path
before, after = (json.loads(Path(p).read_text()) for p in sys.argv[1:])
# Cache replacement, logout, cleanup and lease release can shrink other
# tables. Preserve schema coverage and guard durable business history.
durable = {"users", "emby_profiles", "prd_users", "report_event", "user_daily_duration",
           "daily_reports", "emby_movie_days", "weread_reading_days", "prd_weread_reading_days",
           "emby_aliases", "emby_fingerprints", "merged_accounts",
           # Author deletion scrubs content in place and appends a tombstone.
           # Likes, blocks and other reversible interactions may legitimately shrink.
           "community_content", "community_deletions", "community_actions"}
changed = [table for table, count in before.items()
           if table not in after or (table in durable and after[table] < count)]
if changed:
    sys.exit("Changed or missing tables: " + ", ".join(changed))
' "$backup/table_counts.txt" "$backup/table_counts.after.txt" || rollback 'table row counts'
binding=$("${compose[@]}" port api 8000) || rollback 'resolve published port'
base_url="http://127.0.0.1:${binding##*:}"
check_http() { [[ $(curl --noproxy '*' -sS --max-time 5 -o /dev/null -w '%{http_code}' "$base_url/$1") == 200 ]]; }
for i in {1..6}; do
    check_http healthz || rollback "healthz request $i"
    if ((i < 6)); then sleep 1; fi
done
check_http readyz || rollback 'readyz'
started=$(docker inspect -f '{{.State.StartedAt}}' "$new_id") || rollback 'container start time'
logs=$(docker logs --since "$started" "$new_id" 2>&1) || rollback 'read startup logs'
if [[ $logs =~ (^|[^[:alnum:]_])(ERROR|CRITICAL|Traceback)([^[:alnum:]_]|$) ]]; then
    rollback 'startup error logs'
fi
printf 'Deployed %s\nBackup: %s\nRollback:' "$new_image" "$backup"
printf ' %q' "${rollback_cmd[@]}"
printf '\n'
old_backups=()
while IFS= read -r -d '' candidate; do
    [[ ${candidate##*/} =~ ^[0-9]{8}T[0-9]{6}Z$ ]] && old_backups+=("$candidate")
done < <(find "$root/backups" -mindepth 1 -maxdepth 1 -type d -mmin +43200 -print0)
for candidate in "${old_backups[@]}"; do
    echo "Backup older than 30 days: $candidate"
done
if "$prune"; then
    for candidate in "${old_backups[@]}"; do rm -rf -- "$candidate"; done
fi
