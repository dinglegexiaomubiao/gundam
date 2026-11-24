# 部署说明

线上站：**https://gget.playerallocationsystem.online**（只读）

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

# 2. nginx + 证书
ssh root@47.115.130.170
cp /www/wwwroot/gget/deploy/nginx-gget.conf /etc/nginx/sites-available/gget
ln -sf /etc/nginx/sites-available/gget /etc/nginx/sites-enabled/gget
nginx -t && systemctl reload nginx
certbot certonly --webroot -w /var/www/html -d gget.playerallocationsystem.online --agree-tos -n
systemctl reload nginx

# 3. 定时更新（注意路径是 deploy/update_cron.sh）
crontab -l > /root/crontab.bak
( crontab -l; \
  echo "30 1 1 * * flock -n /tmp/gget-update.lock /www/wwwroot/gget/deploy/update_cron.sh --full"; \
  echo "0 5 * * * flock -n /tmp/gget-update.lock /www/wwwroot/gget/deploy/update_cron.sh" ) | crontab -

# 4. 持久化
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

- nginx 只放行 `GET/HEAD`，其余方法 405；`/api/export` 单独封掉。
- `webapp.py` 的写接口**没有鉴权**，不要因为调试把只读限制去掉。
- `.env`（含 `NEON_DB_URL` 数据库密码）被 `.gitignore` 和打包规则双重排除，不会上传。
