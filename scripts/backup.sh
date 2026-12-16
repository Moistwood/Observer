#!/usr/bin/env bash
# 备份本地 SQLite 数据库到 backups/ 并清理 14 天前的旧备份
set -euo pipefail
cd "$(dirname "$0")/.."

TS="$(date +%Y%m%d-%H%M%S)"
mkdir -p backups

if [ -f data/observer.db ]; then
  if command -v sqlite3 >/dev/null 2>&1; then
    sqlite3 data/observer.db ".backup 'backups/observer-${TS}.db'"
  else
    cp data/observer.db "backups/observer-${TS}.db"
  fi
  find backups -name 'observer-*.db' -mtime +14 -delete
  echo "已备份到 backups/observer-${TS}.db"
  exit 0
fi

if [ "${DATABASE_URL:-}" != "" ]; then
  echo "未找到 data/observer.db。若使用 PostgreSQL，请用：pg_dump \"\${DATABASE_URL}\" | gzip > backups/observer-${TS}.sql.gz" >&2
  exit 1
fi

echo "未找到 data/observer.db" >&2
exit 1
