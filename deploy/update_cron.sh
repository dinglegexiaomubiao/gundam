#!/usr/bin/env bash
# GGE 资料库定时更新（服务器 cron 调用）
#
#   update_cron.sh            增量：只抓新增 + 属性/标签有变的已有机体
#   update_cron.sh --full     全量：重抓全部详情（建议每月一次）
#
# pipeline update 返回 0（完整入库）或 2（部分入库）后重启只读服务。
# 返回 1 表示更新失败，详细原因写入日志和更新状态。
# 输出追加到 logs/update.log。
#
# 注意：cron 的 PATH 只有 /usr/bin:/bin，找不到 /usr/local/bin/pm2，
#      所以 pm2 必须写绝对路径（实测 command -v pm2 在 cron 环境下 NOT_FOUND）。
set -uo pipefail

APP=/www/wwwroot/gget
LOG=$APP/logs/update.log

cd "$APP" || exit 1
mkdir -p "$APP/logs"

{
  echo "===== $(date '+%F %T') start ${*:-incremental} ====="
  PYTHONUNBUFFERED=1 /usr/bin/python3 scripts/pipeline.py update "$@"
  rc=$?
  echo "pipeline rc=$rc"
  if [ "$rc" -eq 0 ] || [ "$rc" -eq 2 ]; then
    if [ "$rc" -eq 2 ]; then
      echo "update PARTIAL, restart to serve available data"
    fi
    if /usr/local/bin/pm2 restart gget; then
      echo "pm2 restarted gget"
    else
      echo "pm2 restart FAILED"
      rc=1
    fi
  else
    echo "update FAILED, service restart skipped"
  fi
  echo "===== $(date '+%F %T') end ====="
  echo
} >> "$LOG" 2>&1

exit "$rc"
