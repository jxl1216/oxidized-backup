#!/usr/bin/env bash
# 兼容入口：旧版定时任务/文档调用 backup-oxidized.sh，实际逻辑统一在 deploy.sh。
# 新版请直接用：/opt/oxidized-backup/scripts/deploy.sh backup
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
exec "$HERE/deploy.sh" backup "$@"
