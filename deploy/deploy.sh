#!/usr/bin/env bash
# GGE 资料库 · 部署到生产服务器
#
# 用法（SERVER 必填，脚本不硬编码 IP）：
#   SERVER=root@1.2.3.4 bash deploy/deploy.sh
#   SERVER=root@1.2.3.4 KEY=~/.ssh/id_ed25519_laroja bash deploy/deploy.sh
#   WITH_RAW=1 SERVER=root@1.2.3.4 bash deploy/deploy.sh    # 同时上传 data/raw 抓取缓存
#   WITH_DB=1  SERVER=root@1.2.3.4 bash deploy/deploy.sh    # 首次上线 / 强制重置才带数据库
#
# 做什么：打包代码（默认不含数据库）-> 上传 -> 解压 -> 重启 PM2 -> 健康检查
# 不做什么：不改 nginx、不动 cron（首次上线步骤见 deploy/README.md）
#
# 前提：本地已有 data/db/gundam.db（被 .gitignore 忽略，不进仓库）。
set -euo pipefail

SERVER="${SERVER:?用法: SERVER=root@IP bash deploy/deploy.sh}"
KEY="${KEY:-$HOME/.ssh/id_ed25519_laroja}"
APP=gget
REMOTE=/www/wwwroot/$APP
LOCAL="$(cd "$(dirname "$0")/.." && pwd)"

# 注意：Windows 的 Git Bash 里 python3 可能指向应用商店 stub，优先用 python
PYBIN="${PYTHON:-$(command -v python || command -v python3 || true)}"

# 数据库与 manifest 是「服务器运行时数据」：cron 每天 update 会写它们。
# 默认绝不能随部署覆盖，否则会把线上更新的新库冲回本地旧库（踩过这个坑）。
# 首次上线 / 需要强制重置时才用 WITH_DB=1。
if [ "${WITH_DB:-0}" = "1" ] && [ ! -f "$LOCAL/data/db/gundam.db" ]; then
  echo "WITH_DB=1 但缺少 data/db/gundam.db —— 先在本地跑 python scripts/pipeline.py build" >&2
  exit 1
fi

DB_PARTS=""
if [ "${WITH_DB:-0}" = "1" ]; then
  DB_PARTS="data/db/gundam.db data/meta/manifest.json"
fi

if [ -n "$PYBIN" ]; then
  echo "==> 语法检查"
  "$PYBIN" -m compileall -q "$LOCAL/src" "$LOCAL/scripts" >/dev/null \
    || echo "（解释器不可用，跳过语法检查；部署继续）"
fi

echo "==> 打包（排除 .env / raw / 备份 / 缓存；默认不含数据库）"
# shellcheck disable=SC2086
tar czf /tmp/$APP.tgz -C "$LOCAL" \
  --exclude='__pycache__' \
  --exclude='*.pyc' \
  --exclude='data/raw' \
  --exclude='data/backup' \
  --exclude='.env' \
  --exclude='.git' \
  --exclude='.workbuddy' \
  --exclude='.venv' \
  --exclude='tests' \
  --exclude='*.log' \
  --exclude='*.docx' \
  src web scripts deploy $DB_PARTS \
  ecosystem.gget.config.js README.md MAINTENANCE.md

if [ "${WITH_RAW:-0}" = "1" ]; then
  echo "==> 打包 data/raw 抓取缓存"
  tar czf /tmp/$APP-raw.tgz -C "$LOCAL" data/raw
fi

echo "==> 上传"
scp -i "$KEY" -o StrictHostKeyChecking=accept-new /tmp/$APP.tgz "$SERVER":/tmp/
if [ "${WITH_RAW:-0}" = "1" ]; then
  scp -i "$KEY" /tmp/$APP-raw.tgz "$SERVER":/tmp/
fi

echo "==> 解压到 $REMOTE"
# tar 会覆盖 deploy/*.sh，Windows 打包记录的权限可能是 644，必须补回执行位，
# 否则服务器 cron 调 update_cron.sh 会 permission denied。
ssh -i "$KEY" "$SERVER" "mkdir -p $REMOTE/logs && tar xzf /tmp/$APP.tgz -C $REMOTE && rm -f /tmp/$APP.tgz; chmod +x $REMOTE/deploy/*.sh 2>/dev/null || true"

if [ "${WITH_RAW:-0}" = "1" ]; then
  echo "==> 解压 data/raw"
  ssh -i "$KEY" "$SERVER" "tar xzf /tmp/$APP-raw.tgz -C $REMOTE && rm -f /tmp/$APP-raw.tgz"
fi

echo "==> 重启 PM2"
ssh -i "$KEY" "$SERVER" "cd $REMOTE && (pm2 describe $APP >/dev/null 2>&1 && pm2 restart $APP --update-env || pm2 start ecosystem.gget.config.js) && pm2 save"

echo "==> 健康检查"
ssh -i "$KEY" "$SERVER" "curl -s -o /dev/null -w 'local API %{http_code} %{time_total}s\n' --max-time 20 http://127.0.0.1:8765/api/summary"

rm -f /tmp/$APP.tgz /tmp/$APP-raw.tgz 2>/dev/null || true
echo "==> 完成"
