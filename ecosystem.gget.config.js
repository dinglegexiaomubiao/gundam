// PM2 进程配置：GGE 资料库线上服务
//
// 服务器（/www/wwwroot/gget）：
//   pm2 start ecosystem.gget.config.js
//   pm2 save
//
// 说明：Python 服务只绑 127.0.0.1:8765，对外由 nginx 反代
//      （见 deploy/nginx-gget.conf），不要把 host 改成 0.0.0.0。
module.exports = {
  apps: [
    {
      name: 'gget',
      script: '/usr/bin/python3',
      args: ['/www/wwwroot/gget/scripts/pipeline.py', 'serve', '--port', '8765'],
      cwd: '/www/wwwroot/gget',
      // PM2 默认会用 node 去解释 script，这里必须关掉
      interpreter: 'none',
      autorestart: true,
      max_restarts: 20,
      min_uptime: '5s',
      max_memory_restart: '400M',
      out_file: '/www/wwwroot/gget/logs/gget-out.log',
      error_file: '/www/wwwroot/gget/logs/gget-err.log',
      merge_logs: true,
      time: true,
    },
  ],
};
