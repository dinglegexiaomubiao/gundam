# 部署说明

线上站：**https://gget.playerallocationsystem.online**（读公开；写操作需写入口令）

| 项 | 值 |
|---|---|
| 服务器目录 | `/www/wwwroot/gget` |
| 进程 | PM2 app `gget` → `python3 scripts/pipeline.py serve --port 8765` |
| 监听 | 仅 `127.0.0.1:8765`，对外由 nginx 反代 |
| 证书 | Let's Encrypt（`gget.playerallocationsystem.online`，certbot 自动续期） |
| 数据更新 | 服务器 cron：每日 05:00 增量、每月 1 日 01:30 全量 |

## 首次上线（已完成，换服务器时才需要）

```bash
# 1. 代码 + 数据库（首次必须 WITH_DB=1；本地先确保 data/db/gundam.db 存在）
WITH_DB=1 WITH_RAW=1 SERVER=root@47.115.130.170 bash deploy/deploy.sh
#    WITH_RAW 附带抓取缓存，避免第一次 cron 退化成全量重抓（约 40 分钟）

# 2. 写入口令（写接口鉴权；不配置则所有写接口 401）
ssh root@47.115.130.170
cat > /www/wwwroot/gget/.env <<'ENV'
GGET_WRITE_TOKEN=请替换为随机口令
ENV
chmod 600 /www/wwwroot/gget/.env
# 生成口令：python3 -c "import secrets; print(secrets.token_urlsafe(32))"

# 3. nginx + 证书
ssh root@47.115.130.170
cp /www/wwwroot/gget/deploy/nginx-gget.conf /etc/nginx/sites-available/gget
ln -sf /etc/nginx/sites-available/gget /etc/nginx/sites-enabled/gget
nginx -t && systemctl reload nginx
certbot certonly --webroot -w /var/www/html -d gget.playerallocationsystem.online --agree-tos -n
systemctl reload nginx

# 4. 定时更新（注意路径是 deploy/update_cron.sh）
crontab -l > /root/crontab.bak
( crontab -l; \
  echo "30 1 1 * * flock -n /tmp/gget-update.lock /www/wwwroot/gget/deploy/update_cron.sh --full"; \
  echo "0 5 * * * flock -n /tmp/gget-update.lock /www/wwwroot/gget/deploy/update_cron.sh" ) | crontab -

# 5. 持久化
pm2 save
```

## 日常改动后重新部署

```bash
SERVER=root@47.115.130.170 bash deploy/deploy.sh
```

只传代码，**不传数据库**，也不动 `data/raw`（285MB 抓取缓存留在服务器上）。

数据库由服务器 cron 维护：默认部署不会覆盖线上数据。
只有首次上线或需要强制重置时才加 `WITH_DB=1`。

## 手动触发一次线上更新

```bash
ssh root@47.115.130.170
pm2 start /www/wwwroot/gget/deploy/update_cron.sh --name gget-update --no-autorestart --interpreter bash
pm2 logs gget-update        # 或 tail -f /www/wwwroot/gget/logs/update.log
# 跑完清理
pm2 delete gget-update && pm2 save
```

## 安全约束

- nginx 默认只放行 `GET/HEAD`；仅下列写接口允许 `POST`，且后端强制校验写入口令：
  `/api/crawl`、`/api/sync`、`/api/import`、`/api/refetch-unit-apply`、`/api/refetch-char-apply`、
  `/api/unit-edit`、`/api/char-edit`、`/api/char-sync`、`/api/unit-sync`、`/api/unit-pilot/edit`、
  `/api/team/save`、`/api/team/delete`、`/api/team/config`。
  其余 POST/PUT/DELETE 仍由 nginx 返回 405；`/api/export` 单独封掉。
- 写入口令来自服务器 `.env` 的 `GGET_WRITE_TOKEN`，请求需带 `X-GGET-Token: <口令>`
  （或 `Authorization: Bearer <口令>`）；未配置口令或口令错误返回 401。
- 网页端在「概览 → 写入口令」输入并验证口令，保存在当前浏览器 localStorage（`gget.write.token`）；
  设置后公开站点的队伍会自动同步到服务器（`/api/team/save|delete|config`）。
- `.env`（含 `NEON_DB_URL` 数据库密码、`GGET_WRITE_TOKEN`）被 `.gitignore` 和打包规则双重排除，不会上传。
