# 高达 G 世纪永恒资料库 · Code Wiki

> 本文档是对 `gundam` 仓库的完整代码梳理，覆盖项目整体架构、主要模块职责、关键类与函数说明、依赖关系、数据库设计、API 接口、运行方式以及核心业务规则。

---

## 目录

- [1. 项目概述](#1-项目概述)
- [2. 项目架构](#2-项目架构)
- [3. 目录结构](#3-目录结构)
- [4. 主要模块职责](#4-主要模块职责)
- [5. 关键类与函数说明](#5-关键类与函数说明)
- [6. 数据库设计](#6-数据库设计)
- [7. 依赖关系](#7-依赖关系)
- [8. API 接口参考](#8-api-接口参考)
- [9. 项目运行方式](#9-项目运行方式)
- [10. 核心业务规则](#10-核心业务规则)
- [11. 故障排查与维护](#11-故障排查与维护)

---

## 1. 项目概述

### 1.1 项目定位

**高达 G 世纪永恒资料库**（GGE 资料库）是一个面向个人研究的游戏资料库项目，用于抓取 [soshage.com/gget](https://soshage.com/gget/) 站点的数据（仅 `zh-CN` 语言），并提供机体 / 驾驶员 / 支援角色配对与伤害计算能力。

### 1.2 技术栈

| 层级 | 技术 |
|---|---|
| 语言 | Python 3.10+（使用 `from __future__ import annotations` 与类型注解） |
| 标准库依赖 | `urllib` / `http.client` / `sqlite3` / `concurrent.futures` / `http.server` / `ssl` / `threading` / `dataclasses` — **无任何第三方依赖** |
| 可选依赖 | `psycopg`（仅云端 PostgreSQL 同步时延迟导入） |
| 存储 | 本地 SQLite（`data/db/gundam.db`）+ 可选云端 PostgreSQL（Neon） |
| 前端 | 原生 HTML / CSS / JavaScript（无构建工具） |
| 入口 | `scripts/pipeline.py` 命令行 / `python -m src.cloud` 子进程 |

### 1.3 数据来源

- 站点自带 JSON API：`https://soshage.com/ggetapi/zh-CN/...`
- 覆盖范围：机体（1210）、驾驶员（568）、支援角色（84）、系列（108）、主线关卡（476）、剧情事件（14，含 78 个 Boss 关卡）、塔楼（4，40 层）。
- 敌人数据位于关卡详情 `stage/{id}` 的 `map.npcs` 中。

---

## 2. 项目架构

### 2.1 分层架构

```
┌─────────────────────────────────────────────────────────────┐
│                      命令行入口 / Web 入口                      │
│        scripts/pipeline.py        scripts/migrate_cloud.py    │
│        scripts/status.py          scripts/migrate_schema.py   │
│        scripts/damage_demo.py                                  │
└──────────────┬──────────────────────────────────┬────────────┘
               │                                  │
       ┌───────▼────────┐               ┌────────▼────────┐
       │  抓取/构建/校验  │               │   Web 服务层     │
       │  fetch/build/   │               │  src/webapp.py  │
       │  verify/maintain│               │ (HTTP + JSON)   │
       └───────┬────────┘               └────────┬────────┘
               │                                  │
   ┌───────────┴──────────────┐         ┌─────────┴──────────┐
   │  src/api.py  src/fetch.py│         │ src/pairing.py     │
   │  (HTTP 客户端 + 抓取编排) │         │ src/damage.py      │
   └───────────┬──────────────┘         │ (配对引擎+伤害计算) │
               │                        └─────────┬──────────┘
               │                                  │
       ┌───────▼────────┐               ┌──────────▼─────────┐
       │  src/db.py     │               │  src/labels.py     │
       │  (JSON→SQLite) │◄──────────────│  (标签/数值解析)    │
       └───────┬────────┘               └────────────────────┘
               │
       ┌───────▼────────┐
       │  src/cloud.py  │
       │  (PostgreSQL)   │
       └────────────────┘
               │
       ┌───────▼────────┐
       │  data/          │
       │  raw/ db/ meta/ │
       └────────────────┘
```

### 2.2 数据流

```
站点 API ──http_get_json──> 原始 JSON (data/raw/zh-CN/)
                                   │
                                   ▼
                            build_db() ──INSERT OR REPLACE──> SQLite (data/db/gundam.db)
                                   │
                                   ▼
                            verify() / diff_report()
                                   │
              ┌────────────────────┴────────────────────┐
              ▼                                         ▼
       Web 服务 (webapp.py)                      云端同步 (cloud.py)
       只读查询 + 配对 + 伤害计算                  上传 / 恢复 / 差异对比
```

### 2.3 启动兜底链

本地数据库（`data/db/gundam.db`）不进 git，新 clone 后没有数据。启动时按以下顺序兜底：

1. **本地已有数据库** → 直接使用；
2. **本地缺失** → 尝试从云端 PostgreSQL（Neon）恢复（设置 `NEON_DB_URL`，`pipeline.py serve` 自动恢复）；
3. **云端也没有/不可用** → 不自动爬取，直接在空库状态下启动，可在概览页「导入数据库」恢复，或点击「爬取数据」按钮手动全量抓取。

---

## 3. 目录结构

```
gundam/
├── src/                        # 代码库
│   ├── __init__.py             # 包标识
│   ├── config.py               # 路径与抓取配置（含 .env 读取）
│   ├── api.py                  # HTTP JSON 客户端（节流/限流/重试）
│   ├── fetch.py                # 全量抓取编排（断点续传）
│   ├── db.py                   # 原始 JSON → SQLite 规范化入库
│   ├── labels.py               # 显示标签映射与数值解析
│   ├── cloud.py                # 云端 PostgreSQL 数据源（Neon）
│   ├── verify.py               # 数量与抽样校验
│   ├── maintain.py             # 数据库快照 / 变更报告 / 一键 update
│   ├── damage.py               # 伤害计算器（formulas.docx 公式实现）
│   ├── pairing.py              # 配对推荐引擎（机体↔驾驶员）
│   └── webapp.py               # 本地 Web 查看器（HTTP 服务 + API）
├── scripts/                    # 命令行入口（8 个）
│   ├── pipeline.py             # 主流水线入口（fetch/build/verify/update/serve…）
│   ├── migrate_cloud.py        # 本地 → 云端迁移
│   ├── migrate_schema.py       # 本地数据库结构升级（幂等）
│   ├── migrate_ssp_fields.py   # 回填 unit 表 ssp_* 属性
│   ├── migrate_conditional_bonuses.py  # 重算 conditional_bonuses 派生列
│   ├── build_unit_pilot.py     # 机体 × 驾驶员组合数据构建
│   ├── status.py               # 查看抓取进度
│   ├── damage_demo.py          # 伤害计算命令行演示
│   └── _scratch/               # 25 个一次性调试脚本归档（非日常入口）
├── web/                        # 前端静态资源
│   ├── index.html              # 单页应用（10 个 Tab）
│   ├── app.js                  # 前端逻辑（~ 大量异步函数）
│   └── style.css               # 样式
├── data/                       # 运行时数据（git 忽略）
│   ├── raw/zh-CN/              # 原始 JSON 抓取产物
│   ├── db/gundam.db            # SQLite 规范化数据库
│   ├── meta/manifest.json      # 抓取元信息
│   └── backup/                 # 快照备份（滚动保留 3 份）
├── .env.example                # NEON_DB_URL 模板
├── .gitignore
├── README.md                   # 用户文档
├── MAINTENANCE.md              # 维护手册
├── formulas.docx               # 伤害公式原始文档
├── requirements.txt            # 仅说明：无第三方依赖
└── package.json                # npm 别名（仅 scripts）
```

---

## 4. 主要模块职责

### 4.1 `src/config.py` — 项目配置中心

- 读取项目根目录 `.env`（被 git 忽略），已存在的环境变量优先；
- 定义所有路径常量：`PROJECT_ROOT` / `DATA_DIR` / `RAW_DIR` / `META_DIR` / `DB_PATH` / `MANIFEST_PATH`；
- 定义抓取节流参数：`MIN_REQUEST_INTERVAL`（1.8s）、`JITTER_MAX`（0.4s）、`BATCH_SIZE`（200）、`BATCH_PAUSE`（120s）、`MAX_WORKERS`（1，单线程）、`MAX_RETRIES`（5）；
- 定义 API 基址与 UA。

### 4.2 `src/api.py` — 极简健壮的 HTTP JSON 客户端

- 基于 `http.client` 实现，每个线程一条 keep-alive 连接，避免重复 TLS 握手；
- 全局最小请求间隔节流（`_throttle`）+ 随机抖动；
- 403/429 视为限流：关闭连接、设置全局 `_rate_limit_hit` 标记，后续请求直接抛 `RateLimitAbort` 终止整个抓取任务；
- 5xx 与网络错误指数退避重试（`RETRY_BACKOFF = (3, 6, 12, 24, 48)`）；
- `atomic_write_json` 原子写 JSON（先写 `.tmp` 再 `replace`），避免中断产生半个文件。

### 4.3 `src/fetch.py` — 全量抓取编排

- 4 步抓取流程：系列与阵营 → 机体 → 驾驶员 → 支援角色；**关卡敌人（stage）与事件（event）不再抓取**（见 4.3.1）；
- `fetch_all(limit=None, refresh=False, on_progress=None)` / `build_db(on_progress=None)`：传入 `on_progress(phase_label, done, total)` 回调可上报进度（前端爬取进度条依赖此回调）；
- `_fetch_many` 分批并发抓取（实际单线程），已存在则跳过（断点续传），`refresh=True` 时全量重抓；
- 批次间长暂停（`BATCH_PAUSE`）让限流窗口计数回落；
- `write_manifest` 生成 `manifest.json` 记录抓取时间、各类计数与失败项；
- 限流终止时保留已完成部分，下次运行自动续传。

#### 4.3.1 爬取范围裁剪（2026-09-21 起）
- 「爬取数据」按钮仅重建 机体 / 驾驶员 / 支援角色 三类；其技能/能力/效果为子表，随主表一并入库，无需单独爬取。
- `fetch_all` 已移除 `fetch_events` / `fetch_stages` 调用，也不再调用 `collect_stage_ids`；
- `build_db` 已移除 `ingest_stages(conn)` / `ingest_events(conn)` 调用（这两函数仍保留在 `src/db.py` 中，仅供历史库 / 手动脚本使用，常规爬取不再触发）；
- 既有 `stage` / `story_event` / `tower_event` 等表数据仍保留在已构建的库中，stages 标签页可继续浏览，但重新爬取后不会被刷新。

### 4.4 `src/db.py` — 原始 JSON → SQLite 入库

- 定义全部表结构的 `SCHEMA` 字符串（20+ 张表，含外键、索引）；
- `build_db()` 主流程：建表 → 构建 `tag` 映射 → 逐类 ingest → 写入 `meta` 表（`built_at` / `star_multipliers` / `star_labels` / `star_formula`）；
- 各 `ingest_*` 函数解析原始 JSON 并 `INSERT OR REPLACE` / `INSERT OR IGNORE`；
- 解析能力（abilities）中的属性百分比加成，拆分为无条件加成（`stat_bonuses`）与条件加成（`conditional_bonuses`）；
- 解析武器最高级数值（`parse_weapon_max_level`）与最高级特效；
- 解析支援角色队长技条件（`parse_supporter_conditions`）；
- **技能/能力槽位展开**（`_slot_variants`）：原始 JSON 每个槽位可能同时带主对象
  （`skill`/`ability`）与 SP 对象（`skill_sp`/`ability_sp`）。id 相同视为同一实体的镜像
  （只入一行），id 不同则是两个实体（都入库）；两者皆空时用槽位自带 id 或 `-sort` 兜底，
  保证自然键永不为 NULL —— SQLite 的 UNIQUE / PRIMARY KEY **对 NULL 不生效**，
  键为 NULL 会让 `INSERT OR IGNORE` 形同虚设、重复行不断累积（见 [11.6](#116-子表重复与-null-自然键)）;
- 子表入库抽为 `ingest_character_children(conn, c)` + `_clear_character_children(conn, char_id)`，
  供 `ingest_one_character` 复用，也便于对既有库做定向回填（见 `scripts/migrate_character_sp.py`）;
- 连接统一走 `src/dbutil.py`：`connect_ro` / `connect_rw`（只读 URI / WAL + 外键 + busy_timeout）。

### 4.5 `src/labels.py` — 显示标签与数值解析辅助

- 稀有度、星级倍率、攻击属性、武器属性、角色类型等枚举映射；
- `star_value(base, pct, star)` 实现升星公式：`星级基础值 = floor(基础值 × 倍率)`，`最终值 = floor(星级基础值 × (1 + 能力加成%))`；
- `parse_ability_stat_bonuses` 从能力描述解析属性百分比加成（区分无条件 / 条件）；
- `parse_weapon_max_level` 计算武器最高级数值与最高级特效；
- `resolve_trait_text` 把效果文本里的「上述"标签/系列"」占位符替换为实际名称；
- `support_label` 生成支援次数标签（如「无条件支援防御2次」）。

### 4.6 `src/cloud.py` — 云端 PostgreSQL 数据源（Neon）

- 本地数据库缺失时的兜底链：本地 SQLite → 云端恢复 → 爬取；
- `TABLE_ORDER` 定义 21 张表的写入顺序（父表在前，外键依赖）；
- `_translate_ddl` / `_translate_index` 把 SQLite DDL 翻译为 PostgreSQL DDL（类型映射、引号包裹）；
- `upload_local_db_to_cloud` 把本地 SQLite 全量重建到云端（覆盖），逐表校验行数；
- `restore_local_db_from_cloud` 从云端重建本地 SQLite，**带断点续传**（已恢复表不重复下载，失败表最多重试 3 轮），每张表由独立子进程拉取并带 180s 硬超时；落库走 `dbutil.swap_db_file()`（先 `wal_checkpoint(TRUNCATE)` → 清 `-wal`/`-shm` → 替换），避免 Windows 下文件被占用报 `WinError 5`；
- `cloud_diff` 对比本地与云端各表行数、构建时间与本地完整性；
- `unit_sync_diff` / `unit_sync_push` 单机体级别的差异对比与推送；
- `direct_cloud_url` 把 Neon 池化地址转为直连地址（批量读写更快）；
- `_friendly_cloud_error` 把常见云端连接错误转为可操作的中文提示；
- 支持 `python -m src.cloud fetch-table <table> <outfile>` 子进程入口；
- 连接统一走 `dbutil.connect_ro` / `connect_rw`（原先的裸 `sqlite3.connect` 已全部替换）。

### 4.7 `src/verify.py` — 数量与抽样校验

- 统计原始 JSON 文件数与大小；
- 统计 SQLite 各表行数；
- 抽样检查机体、驾驶员（阿姆罗/夏亚）、支援角色、最强敌人；
- 检查敌方机体中不在机体表里的数量（外键完整性）；
- `manifest_summary` 读取 `manifest.json` 概要。

### 4.8 `src/maintain.py` — 定期维护

- `backup_db` 快照当前数据库到 `data/backup/`，滚动保留最近 `KEEP_BACKUPS`（3）份；快照走 **SQLite 在线备份 API**（`dbutil.backup_db_file`），保证含已提交但尚未 checkpoint 的 WAL 内容（直接 `copy2` 主库会漏掉这部分，回滚时表现为「丢最近的编辑」）；
- `rollback` 用快照覆盖当前数据库（`update` 失败时调用），走 `dbutil.swap_db_file` 安全换库；
- `diff_report` 对比更新前后的数据库：各表行数增减、新增机体名单、机体/驾驶员行级变更；
- `run_update` 一键更新：快照 → fetch → build → verify → 报告；**build 失败自动回滚**。

### 4.9 `src/damage.py` — 伤害计算器

- 实现 `formulas.docx` 中的 GGE 伤害公式链；
- 两个 dataclass：`CombatantStats`（参战者数值）、`DamageContext`（修正参数）；
- `calculate_damage` 按公式链逐段计算，返回每一步中间值（便于排查与展示）；
- 战意加成：`normal=0%` / `high=+10%` / `max=+20%` / `supercharged=+30%`；
- 暴击修正：`normal=+10%` / `high/max=+20%` / `supercharged=+30%`；
- 数值四舍五入按「向上取整」（`math.ceil`）。

### 4.10 `src/pairing.py` — 配对推荐引擎

- 机体 → 驾驶员推荐，支持攻击模式与防御模式；
- **攻击模式得分** = 六层伤害公式计算的单次伤害（非暴击）；武器有暴击率时同时给出暴击伤害；
- **防御模式得分** = 满级防御值 + 减伤% + 特殊机制加权，并通过逐次伤害模拟计算可承受攻击次数；
- 解析能力描述中的增伤/减伤/攻击/防御/暴击/属性百分比加成；
- 能力条件分类：`counted`（已触发）/ `potential`（可能触发）/ `impossible`（不能触发）；
- 同一 `group_id` 的多 trait 按「并集」处理：命中任一即触发，同效果只取最高，避免重复叠加；
- 驾驶员属性：UR 用默认形态满级；非 UR 用 SP 形态满级（100 级）；
- 支持「反击援防」「额外行动」「HP恢复」「叠层防御」等特殊机制识别；
- `_apply_pair_filters` 支持驾驶员搜索筛选（名称/稀有度/类型/系列/标签/技能/支援）与多字段排序；
- **组队评分** `team_score()`：一次评估多支队伍（详见 [10.9](#109-组队评分)）；
- **队伍状态摘要**：`team_score()` 额外返回 `insights`（攻击 / 支援 / 防御 / 匹配 + missing，
  详见 [10.9.2](#1092-队伍状态摘要insights)）；
- **驾驶员缓存指纹**：`_build_pilots()` 缓存按「库路径 + character 行数 + 最大 id」做指纹，
  库被重建 / 换库后自动失效（`reset_caches()` 可显式清空，webapp 在爬取结束、同步结束、
  导入换库后各调用一次）。原先「一次构建永不失效」会让爬取后评分配不到驾驶员。

### 4.11 `src/webapp.py` — 本地 Web 查看器

- 基于 `http.server.ThreadingHTTPServer`，默认监听 `127.0.0.1:8765`；
- 提供 40+ 个 JSON API 端点（详见 [第 8 节](#8-api-接口参考)）；
- 静态文件服务（`web/` 目录）；
- 手动爬取任务（`_crawl_lock` / `_crawl_state`，仅由概览页「爬取数据」按钮触发，禁止自动爬取）；
- 云端同步任务（`_sync_lock` / `_sync_state`，上传/下载方向）；
- 机体编辑（`api_unit_edit`，校验 + 差异对比 + 写库 + `unit_edit_log`）；
- 数据库导入（`/api/import`，流式写入临时文件 → 校验 → `dbutil.swap_db_file` 安全换库；被占用时返回「请先停掉其它 serve 进程」的可操作提示）；
- 数据库导出（`/api/export`，**在线备份**生成临时快照后下载，含最新提交；旧实现直接下发主库文件会丢失未 checkpoint 的写入）；
- 全部数据库连接收敛到 `_ro()` / `_rw()` 上下文管理器（`with _ro() as c:` 自动关闭），杜绝连接泄漏。

### 4.12 `scripts/` — 命令行入口

| 脚本 | 作用 |
|---|---|
| [pipeline.py](file:///e:/lzf/1_study/gundam/scripts/pipeline.py) | 主入口：`fetch` / `build` / `verify` / `manifest` / `update` / `backup` / `restore` / `serve` / `all` |
| [migrate_cloud.py](file:///e:/lzf/1_study/gundam/scripts/migrate_cloud.py) | 本地 → 云端全量迁移（依赖 `NEON_DB_URL`） |
| [migrate_schema.py](file:///e:/lzf/1_study/gundam/scripts/migrate_schema.py) | 本地数据库结构升级（武器 lv9 列、编辑历史表，幂等） |
| [status.py](file:///e:/lzf/1_study/gundam/scripts/status.py) | 查看抓取进度（进程状态 + 文件计数 + 日志尾部） |
| [damage_demo.py](file:///e:/lzf/1_study/gundam/scripts/damage_demo.py) | 伤害计算命令行演示 |
| [migrate_ssp_fields.py](file:///e:/lzf/1_study/gundam/scripts/migrate_ssp_fields.py) | 回填 unit 表 `ssp_*` 属性 + 补 `ssp_terrain` 列（见 10.10） |
| [migrate_drop_stage_map.py](file:///e:/lzf/1_study/gundam/scripts/migrate_drop_stage_map.py) | 丢弃 `stage.map` 列并 VACUUM（幂等，198MB→23.5MB，见 6.4） |
| [migrate_conditional_bonuses.py](file:///e:/lzf/1_study/gundam/scripts/migrate_conditional_bonuses.py) | 重算机体/驾驶员的 `conditional_bonuses` 派生列（见 10.11） |
| [migrate_weapon_attrs_v2.py](file:///e:/lzf/1_study/gundam/scripts/migrate_weapon_attrs_v2.py) | 按最新映射重算 `unit_weapon.weapon_attrs`（伤害类型集合），使既有库与「重新爬取重建」完全一致，含 `--dry-run`；执行前自动备份（见 10.1.1） |
| [migrate_character_sp.py](file:///e:/lzf/1_study/gundam/scripts/migrate_character_sp.py) | 回填驾驶员的 SP 技能/能力（`skill_sp` / `ability_sp`）并重算派生列，含 `--dry-run`；执行前自动备份（见 10.4） |
| [migrate_unit_pilot.py](file:///e:/lzf/1_study/gundam/scripts/migrate_unit_pilot.py) | 单独同步 `unit_pilot` 原作映射表到云端 / 拉回本地（默认上传，`--down` 反向） |
| [build_unit_pilot.py](file:///e:/lzf/1_study/gundam/scripts/build_unit_pilot.py) | 机体 × 驾驶员组合数据构建 |

> `scripts/_scratch/` 存放 25 个一次性调试脚本（`_analyze_*` / `_verify_*` / `_test_*` / `_check_ssp*`），
> 均为排查单个机体或验证公式时的临时产物，已从 `scripts/` 与仓库根目录归档至此，不属于日常使用入口。

### 4.13 `web/` — 前端单页应用

- `index.html`：**10 个 Tab**（概览 / 机体 / 驾驶员 / 支援角色 / 关卡敌人 / 技能·能力·效果 / 伤害计算 / 配对 / **组队** / **原作映射**）；
- `app.js`：原生 JavaScript，通过 `fetch` 调用后端 API，包含 `api(path)`、`apiPost(path, body)`、`loadSummary()`、`openSyncDiff(direction)` 等大量异步函数；
- `style.css`：样式表。

### 4.14 `src/dbutil.py` — 数据库读写工具（连接 / 换库 / 快照）

全项目数据库访问的唯一入口，解决三类系统性问题（详见 [11.6](#116-子表重复与-null-自然键)）：

| 函数 | 作用 |
|---|---|
| `connect_ro(db_path, timeout=30, row_factory=Row)` | 只读连接：`file:...?mode=ro` URI **物理防写** + 统一 `busy_timeout`；`row_factory=None` 时返回元组（兼容 `verify.py` 的打印） |
| `connect_rw(db_path, timeout=30)` | 读写连接：WAL + `foreign_keys=ON` + `busy_timeout` |
| `swap_db_file(src, dst)` | 安全换库：`wal_checkpoint(TRUNCATE)` → 清 `-wal`/`-shm` → `os.replace`；`PermissionError` 转为「请先停掉其它 serve 进程」的中文提示 |
| `backup_db_file(src, dst)` | 用 SQLite **在线备份 API**（`src.backup(dst)`）生成一致快照，含未 checkpoint 的 WAL 内容 |
| `checkpoint_and_clear(db_path)` | 仅 checkpoint 并清理边车文件（换库前置步骤，可单独调用） |
| `DEFAULT_TIMEOUT` | 默认 30 秒，`sqlite3.connect(timeout=)` 会映射为 `PRAGMA busy_timeout`（毫秒） |

> 设计要点：`timeout` 不是「连接超时」，而是**锁等待时长**。爬取/云端同步是长事务写入，
> 期间任何 `INSERT` 若无 busy_timeout 会立刻抛 `database is locked`。统一补 30s 后可自然等锁。

---

## 5. 关键类与函数说明

### 5.1 `src/damage.py`

#### `CombatantStats`（dataclass）
参战者数值，单位=机体，角色=驾驶员。

| 字段 | 类型 | 说明 |
|---|---|---|
| `unit_attack` | float | 机体攻击 |
| `unit_defense` | float | 机体防御 |
| `character_attack` | float | 驾驶员攻击（射击/格斗取与武器对应的一项） |
| `character_defense` | float | 驾驶员防御 |

#### `DamageContext`（dataclass）
伤害计算所需的修正参数。

| 字段 | 类型 | 默认 | 说明 |
|---|---|---|---|
| `weapon_power` | float | 1000.0 | 武器威力 |
| `terrain_correction` | float | 1.0 | 地形修正 |
| `defensive_correction` | float | 1.0 | 护盾时 0.8 |
| `attacker_damage_dealt_percent` | list[float] | [] | 攻击方增伤百分比列表 |
| `attacker_crit_damage_dealt_percent` | list[float] | [] | 攻击方暴击伤害增伤 |
| `defender_damage_taken_percent` | list[float] | [] | 防御方受伤百分比 |
| `attacker_vigor` | str | "normal" | 战意：normal/high/max/supercharged |
| `critical` | bool | False | 是否暴击 |
| `attacker_vigor_damage_bonus` | float \| None | None | 显式覆盖战意增伤 |
| `critical_correction_percent` | float \| None | None | 显式覆盖暴击修正 |

#### `calculate_damage(attacker, defender, ctx) -> dict`
按公式链逐段计算，返回包含 14 个中间值的字典：
`character_stat_ratio` / `unit_stat_ratio` / `character_sigmoid` / `unit_sigmoid` / `base_damage` / `attacker_combined_stat` / `target_combined_stat` / `damage_correction` / `battle_damage` / `total_damage_multiplier_percent` / `scaled_damage` / `combined_damage` / `critical_correction_percent` / `final_damage`。

**公式速览**（详见 `formulas.docx`）：
```
characterStatRatio = max(0, 攻角攻 - 防角防) / 5000
unitStatRatio      = max(0, roundUp(攻机攻/10 - 防机防/10)) / 5000
characterSigmoid   = 1 / (exp((250*(防角防-攻角攻))/100000) + 1)
unitSigmoid        = 1 / (exp((25*(防机防-攻机攻))/100000) + 1)
baseDamage         = roundUp((四者之和) × 武器威力)
… 攻击/防御修正、地形修正、战意/暴击/护盾修正 …
```

### 5.2 `src/pairing.py`

#### `match_pilot(unit_id, action, weapon_id, bench, enemy, filters) -> dict`
配对推荐主入口。

- `action`: `"attack"` 或 `"defense"`；
- `bench`: `"low"`（低防本）/ `"mid"`（中防本）；
- `enemy`: 敌方配置（攻击力、武器属性、标签、系列、战意、暴击率、护盾等）；
- `filters`: 驾驶员筛选与排序；
- 返回包含 `pilots`（前 50 名）、`unit`、`weapon`、`enemy_cfg`、`unit_mechanics` 等的字典。

#### `_score_attack(pilot, unit_ctx, weapon_row, bench, unit_row, unit_tot, cfg) -> dict`
攻击模式评分：计算单次伤害（非暴击）+ 暴击伤害；`crit_rate >= 100` 时取暴击伤害为得分。

#### `_score_defense(pilot, unit_ctx, unit_row, enemy_cfg, unit_abilities, ext) -> dict`
防御模式评分：通过 `run_sim(critical)` 逐次伤害模拟，计算可承受攻击次数（含叠层防御、HP 恢复），按敌方暴击率加权期望。

- 模拟带硬上限 `MAX_SIM_HITS = 999`：敌方单次伤害极小时逐次模拟会退化成几十万次循环；
- 单次伤害为 `0`（防御远高于敌方攻击）时立刻停止，结果标记 `unbreakable: true`，`survive` 取上限值；
- `match_pilot(action="defense")` 在敌方武器威力为 `0` 时直接返回
  `{"error": "请填写敌方武器威力…", "ok": false}`：此时单次伤害恒为 0，
  修复前会在此处死循环、永久占住 HTTP 请求线程（前端也在 `runPairMatch` 里做了同样的前置校验）。

#### `_parse_ability(name, traits_raw, tag_name, series_name) -> dict`
把一条能力的多个 trait 按 `group_id` 分组解析，多阶段能力按「效果结束时」拆分。

#### `_apply_ability(ability, unit_ctx, mode) -> tuple[dict, list, list, list]`
返回 `(效果合计, 触发项, 有可能触发, 不能触发)`。同一 group 内并集：命中任一即触发，同效果取最高。

#### `default_enemy() -> dict`
默认敌方：能天使高达(EX) 满星满级 + 刹那·F·清英 + GN剑 EX。

### 5.3 `src/db.py`

#### `SCHEMA`
完整的 SQLite 建表语句字符串，包含 `PRAGMA foreign_keys = ON` 与所有表/索引定义。

#### `build_db(on_progress=None) -> None`
主入库流程：
1. 连接 SQLite，开启 WAL 模式与外键；
2. 执行 `SCHEMA`；
3. 构建 `tag_id → tag_name` 映射（`_build_tag_map`）；
4. 依次调用 `ingest_series_faction` / `ingest_units` / `ingest_characters` / `ingest_supporters`（**不再调用 `ingest_stages` / `ingest_events`**，见 4.3.1）；
5. 写入 `meta` 表（`built_at` / `star_multipliers` / `star_labels` / `star_formula`）；
6. 末尾自动调用 `pairing.build_unit_pilot()` 生成机体→原作驾驶员映射表；
- `on_progress(phase_label, done, total)`：可选回调，用于上报构建进度（5 步：系列与阵营 0/1、机体 2、驾驶员 3、支援角色 4、收尾 5）。

#### `ingest_units(conn, tag_map)`
解析每个机体 JSON：
- 提取属性（基础/max/sp/ssp 形态）；
- 解析能力中的 `stat_bonuses`（无条件）与 `conditional_bonuses`（条件）；
- 入库 `unit` / `unit_weapon` / `unit_ability` / `unit_skill`；
- 武器最高级数值由 `parse_weapon_max_level` 计算。

#### `ingest_characters(conn, tag_map)`
解析驾驶员 JSON，额外计算 `_support_info`（支援防御/攻击/额外行动次数）。
每个 kind 记录 `count` 与拆分 `uncond_count` / `cond_count`，备注（`support_label`）据此把
「无条件 / 有条件」两部分分别展示并用 `+` 连接（旧数据缺拆分字段时退化为单一标签）。

技能/能力槽位用 `_char_slot_variants` 拆出**默认实体与 SP 实体**（`is_sp` 0/1）：
同一槽位的 SP 版本是默认版本的升级（覆盖，不是叠加），两者各自入库并打标记；SP 后未改动
（两者 id 相同）时只留默认一条。支援备注只按默认形态计一次，避免 LV2+LV3 各 +1 被算成 2 次。
驾驶员详情页的技能/能力表跟随「默认 / SP 形态」切换取数（`charRowsForForm`）。

#### `ingest_supporters(conn, tag_map)`
解析支援角色，使用 `parse_supporter_conditions` 解析队长技条件。

### 5.4 `src/api.py`

#### `http_get_json(path, params) -> obj`
GET 站点 JSON API 并解析为 Python 对象（带节流、限流冷却与重试）。

#### `RateLimitAbort(RuntimeError)`
连续触发限流时抛出，主动终止整个抓取任务，避免加剧封禁。

#### `atomic_write_json(path, obj) -> Path`
写 JSON 到临时文件后原子替换，避免中断产生半个文件。

### 5.5 `src/fetch.py`

#### `fetch_all(limit=None, refresh=False, on_progress=None) -> dict[str, list]`
全量抓取编排，返回各类失败项字典。4 步流程：系列与阵营 → 机体 → 驾驶员 → 支援角色（**不再抓取事件与关卡**，见 4.3.1）。
- `on_progress(phase_label, done, total)`：可选回调，用于上报抓取进度（phase_label 为「系列与阵营/机体/驾驶员/支援角色」）。

#### `_fetch_many(kind, ids, path_prefix, refresh=False, on_progress=None) -> list[tuple[int, str]]`
分批并发抓取某类详情，已存在则跳过；批次间长暂停；限流时整体终止；`on_progress` 在批内每 50 条及批末上报。

#### `collect_stage_ids() -> list[int]`（已弃用）
从系列 / 事件数据中汇总所有需要抓取详情的关卡 ID。**常规爬取流程已不再调用**（关卡敌人与事件自 2026-09-21 起不再抓取），函数保留仅供历史脚本参考。

### 5.6 `src/labels.py`

#### `star_value(base, pct, star) -> tuple[int, int]`
返回 `(最终值, 能力加成部分)`。
```
星级基础值 = floor(基础值 × 倍率)
最终值 = floor(星级基础值 × (1 + 能力加成%))
```

#### `STAR_MULT = {0: (1, 1), 1: (6, 5), 2: (13, 10), 3: (7, 5)}`
升星倍率（分子/分母）：0★=×1.0 / 1★=×1.2 / 2★=×1.3 / 3★=×1.4。

#### `parse_ability_stat_bonuses(desc, kind, active_condition, tag_map, series_by_id) -> tuple[dict, list[dict]]`
从能力效果描述解析属性百分比加成，返回 `(无条件加成 {stat: pct}, 条件加成 [{name, stat, pct, condition}])`。

#### `parse_weapon_max_level(weapon_status) -> dict`
从 `weapon_status` 计算武器最高级数值与最高级特效。属性取 `stats_change` 最高级修正（`floor(基础值 × 修正率 / 100)`），特效取最高级槽位。

#### `parse_supporter_conditions(skills, series_by_id, tag_by_id) -> tuple[list[dict], list[str]]`
解析支援角色队长技的 `trait_condition`，返回 `(条件描述列表, 可搜索标签列表)`。

### 5.7 `src/cloud.py`

#### `TABLE_ORDER`
27 张表的写入顺序列表（父表在前，外键依赖），恢复/迁移时按此顺序写入。

#### `upload_local_db_to_cloud(url) -> dict`
把本地 SQLite 全量重建到云端（覆盖），逐表校验行数后返回结果。

#### `restore_local_db_from_cloud(url, db_path) -> bool`
从云端 PostgreSQL 重建本地 SQLite。**带断点续传**：已恢复表不重复下载，失败表最多重试 3 轮；每张表由独立子进程拉取并带 180s 硬超时。

#### `cloud_diff(url) -> dict`
对比本地与云端的各表行数、构建时间与本地完整性（`PRAGMA quick_check`）。

#### `unit_sync_diff(unit_id) -> dict` / `unit_sync_push(unit_id) -> dict`
单机体级别的差异对比与推送（覆盖该机体的 unit / weapons / abilities）。

#### `push_unit_pilot_row(unit_id) -> dict`
原作映射单行 upsert/删除上云（本地存在则 upsert，本地已删则删云端行）。

#### `push_team_row(team_id) -> dict` / `push_team_config_row(gkey) -> dict`
组队单行 upsert/删除上云；`team_config` 仅 `gkey='default'` 一行。

#### `upload_unit_pilot_to_cloud() -> dict` / `restore_unit_pilot_from_cloud() -> dict`
原作映射表整体上传/拉回（`--down` 反向），按 `updated_at` 取较新方合并，保留本地独有行。

#### `direct_cloud_url(url) -> str`
把 Neon 池化地址（`-pooler.`）转为直连地址，批量读写更快。

### 5.8 `src/webapp.py`

#### `Handler(BaseHTTPRequestHandler)`
HTTP 请求处理器，实现：
- `_send_json(obj, status)` — 发送 JSON 响应；
- `_send_file_download(path, filename)` — 发送文件下载；
- `_read_upload(max_bytes)` — 流式读取上传内容到临时文件；
- `_handle_api(path, q)` — 路由 GET API；
- `_handle_static(path)` — 静态文件服务（带路径穿越防护）；
- `do_GET` / `do_POST` — 入口。

#### `run_server(port=8765) -> None`
启动 `ThreadingHTTPServer`，监听 `127.0.0.1:{port}`。

#### `start_crawl(preserve) -> dict` / `crawl_status() -> dict`
手动爬取任务（后台线程，保留指定机体编辑）。

#### `start_sync(direction) -> dict` / `sync_status() -> dict`
云端同步任务（`direction = "upload" | "download"`）。

#### `api_summary() -> dict`
概览数据：各表行数、构建时间、数据库大小、完整性。

#### `api_unit_edit(payload, preview) -> dict`
机体编辑：校验 + 差异对比；`preview=False` 时写库并记录 `unit_edit_log`。

#### `api_damage(q) -> dict` / `api_damage_sim(q) -> dict` / `api_damage_bonus(...) -> dict`
伤害计算接口：单次计算 / 多次模拟 / 含能力加成的完整计算。

### 5.9 `src/maintain.py`

#### `run_update(full, limit) -> int`
一键更新：快照 → fetch → build → verify → 报告；**build 失败自动回滚**。

#### `backup_db() -> str | None`
快照当前数据库到 `data/backup/`，滚动保留最近 3 份。

#### `diff_report(old_db, new_db) -> None`
对比更新前后的数据库：各表行数增减、新增机体名单、机体/驾驶员行级变更。

---

## 6. 数据库设计

数据库为 SQLite（`data/db/gundam.db`），开启 WAL 模式与外键。共 21 张表，按外键依赖排序：

### 6.1 字典表

| 表 | 主键 | 说明 |
|---|---|---|
| `meta` | `key` | 元信息（`built_at` / `star_multipliers` / `star_labels` / `star_formula`） |
| `tag` | `id` | 标签字典（`id → name`） |
| `faction` | `id` | 阵营字典 |
| `series` | `id` | 系列表（含 `scenario` 剧情信息） |

### 6.2 实体表

| 表 | 主键 | 外键 | 说明 |
|---|---|---|---|
| `unit` | `id` | `series_id → series` | 机体（含基础/max/sp/ssp 四形态属性、`stat_bonuses`、`conditional_bonuses`、`tags`、`terrain` 等） |
| `character` | `id` | `series_id → series` | 驾驶员（含四形态属性、`support_info`） |
| `supporter` | `id` | — | 支援角色（含 `tags`） |

### 6.3 实体子表

| 表 | 外键 | 说明 |
|---|---|---|
| `unit_weapon` | `unit_id → unit` | 机体武器（含 `power_lv5` / `power_lv9`、`weapon_effects`、`map_weapon_*`） |
| `unit_ability` | `unit_id → unit` | 机体能力 |
| `unit_skill` | `unit_id → unit` | 机体技能 |
| `character_skill` | `character_id → character` | 驾驶员技能（`is_sp` 标记默认/SP 形态） |
| `character_ability` | `character_id → character` | 驾驶员能力（`is_sp` 标记默认/SP 形态） |
| `supporter_growth` | — | 支援角色成长表 |
| `supporter_skill` | `supporter_id → supporter` | 支援角色技能（`leader` / `active`，含 `conditions`） |

### 6.4 关卡与事件表（已归档）

> **自 2026-09-21 起，「爬取数据」不再抓取关卡敌人与事件**（见 [4.3.1](#431-爬取范围裁剪2026-09-21-起)），
> 本组 7 张表为最后一次抓取的历史快照（合计约 2.7 万行），不再随爬取更新；前端关卡页与伤害计算
> 的「关卡敌人」来源均已标注「已归档」。保留是为让历史数据仍可用，非活跃数据。

| 表 | 主键 | 外键 | 说明 |
|---|---|---|---|
| `stage` | `id` | — | 关卡（地形/消耗等标量字段）。**整份地图 JSON 不再入库**：敌方数据在 `map.npcs` 入库时已抽取到下面两张派生表，`stage.map` 曾是数据库 84% 的体积（均 273KB/关）且无任何读取方，已由 `scripts/migrate_drop_stage_map.py` 移除（198MB→23.5MB） |
| `stage_map_npc` | `mid` | `stage_id → stage` | 关卡敌方机体实例（含坐标、阵营、等级与实例数值） |
| `stage_map_npc_character` | `id` | `stage_id → stage` | 关卡敌方驾驶员实例 |
| `story_event` | `event_id` | `series_id → series` | 剧情事件 |
| `story_event_boss` | `stage_id` | `event_id → story_event` | 剧情 Boss |
| `tower_event` | `event_id` | — | 塔楼事件 |
| `tower_stage` | `stage_id` | `tower_event_id → tower_event` | 塔楼关卡 |

### 6.5 编辑表

| 表 | 主键 | 说明 |
|---|---|---|
| `unit_edit_log` | `id` | 本地机体编辑历史（`unit_id` / `field` / `old_value` / `new_value` / `edited_at` / `source`），`build_db` 不会清空此表 |
| `team` | `team_id` | 用户保存的队伍，`payload` 为整队 JSON（5 个槽位的 `unit`/`star`/`weapon`/`pilot` + `supporter` + `breakStep` + **每队自带 `bench`/`customEnemy`**），`updated_at` 标记最后修改 |
| `team_config` | `gkey` | 组队全局配置（固定 `default`），`payload` 为 `{bench, customEnemy}`；每队基准下沉后仅作旧数据兜底默认值，`updated_at` 标记最后修改 |

### 6.6 关键索引

- `idx_unit_weapon_unit` / `idx_unit_ability_unit` / `idx_char_skill_char` / `idx_char_ability_char`
- `idx_map_npc_stage` / `idx_npc_char_stage`
- `idx_edit_log_unit`

### 6.7 JSON 存储字段

部分字段以 JSON 文本存储，需在应用层解析：
- `unit.tags` / `unit.series_ids` / `unit.terrain` / `unit.stat_bonuses` / `unit.conditional_bonuses` / `unit.transform_to`
- `unit_weapon.weapon_attrs` / `unit_weapon.weapon_effects` / `unit_weapon.map_weapon_range`
- `*_ability.traits` / `*_skill.traits`
- `supporter_skill.traits` / `supporter_skill.conditions`
- `stage.condition`（`stage.map` 已于 2026-09 移除，见 6.4；原始 JSON 仍在 `data/raw/zh-CN/stage/*.json`，需要时可跑 `build` 重建）
- `character.support_info` / `character.stat_bonuses` / `character.conditional_bonuses`

---

## 7. 依赖关系

### 7.1 模块间依赖

```
config.py            （无依赖，被所有模块导入）
dbutil.py            （无内部依赖，被所有需要连库的模块导入：连接 / 换库 / 快照）
   ↑
api.py               （依赖 config）
   ↑
fetch.py             （依赖 api, config）
   ↑
labels.py            （无内部依赖，纯解析）
   ↑
db.py                （依赖 config, labels）
   ↑
verify.py            （依赖 config）
maintain.py          （依赖 config, db, dbutil, fetch, labels, verify）
cloud.py             （依赖 config, db.SHEMA；延迟导入 psycopg）
damage.py            （无内部依赖，纯计算）
   ↑
pairing.py           （依赖 config, damage, labels）
   ↑
webapp.py            （依赖 config, cloud, damage, pairing, db, dbutil, fetch, labels）
   ↑
scripts/pipeline.py  （依赖 src.* 多个模块）
```

### 7.2 外部依赖

| 依赖 | 用途 | 必需性 |
|---|---|---|
| Python 3.10+ | 运行环境 | 必需 |
| `psycopg` | 云端 PostgreSQL 同步 | 可选（仅 `cloud.py` 延迟导入） |
| 站点 API | 数据来源 | 抓取时必需 |
| Neon PostgreSQL | 云端备份 | 可选 |

### 7.3 前端依赖

无任何前端依赖，纯原生 HTML/CSS/JS。

---

## 8. API 接口参考

Web 服务默认监听 `http://127.0.0.1:8765`。所有 API 返回 JSON，`Cache-Control: no-store`。

### 8.1 GET 接口

#### 概览与元信息
- `GET /api/summary` — 数据概览（各表行数、构建时间、数据库大小）
- `GET /api/series` — 系列列表
- `GET /api/tags?kind=unit|character|supporter` — 标签列表
- `GET /api/skillnames` — 驾驶员技能名列表
- `GET /api/support-labels` — 支援标签列表
- `GET /api/supporter-skillnames` — 支援角色主动技名列表
- `GET /api/weapon-effects` — 武器特效列表
- `GET /api/abilities` — 能力列表
- `GET /api/supporter-panel` — 支援角色面板

#### 列表查询
- `GET /api/units?q=&rarity=&acq=&series=&type=&tags=&tag_mode=&match=&wfx=&wfx_mode=&cond=&sort=&order=&limit=&offset=&facets=1`
- `GET /api/characters?q=&rarity=&series=&type=&tags=&tag_mode=&match=&skills=&skill_mode=&support=&sort=&order=&limit=&offset=&facets=1`
- `GET /api/supporters?q=&tags=&tag_mode=&skills=&skill_mode=&sort=&order=&limit=&offset=&exclude=&facets=1`
  - `sort` / `order` 支持**逗号分隔的多级键**（主 -> 次），长度一一对应，如
    `sort=rarity,role&order=desc,asc`（稀有度降序、同级内类型升序）；单个键时即原有行为。
  - **形态开关**（只切换列表显示与排序的数值，不筛选条目）：机体 `form=sp|ssp`、`fullcond=1`；
    驾驶员 `form=sp`。SP/SSP 独立、同传以 SSP 为准；`fullcond` 叠加该机体全部条件加成（含 HP 条件）。
    无该形态数据的按可用最高形态回退（UR 无 SP；无 SSP 数据回退 SP）。排序键（attack→`atk_f` 等）
    自动跟随所选形态。
  - `facets=1` 时响应额外含 `facets`：`{维度: {选项值: 数量, "__all__": 清空该维度后的数量}}`。
    - **单选维度**（`rarity/acq/type/series/support`）＝应用**除该维度以外**的全部筛选（含 `q`）后该选项的命中数，便于切换。
    - **多选维度**（`tags/wfx/skills`）＝**当前结果里也符合该项的条数**，便于在已有选择上继续叠加（会随选择收窄）。
    机体维度：`rarity/acq/type/series/tags/wfx`；驾驶员：`rarity/type/series/tags/skills/support`；
    支援角色：`tags/skills`。未传 `facets` 时不计算、不返回（选择器/配对页据此保持轻量）。
- `GET /api/stages?q=&limit=&offset=`
- `GET /api/search?type=&q=&kind=&sort=&order=&limit=&offset=` — 技能/能力/效果搜索
- `GET /api/picker/units?q=&source=library|enemy&rarity=&type=&series=&tags=&sort=&order=&limit=&offset=&exclude=&match=&cond=&form=&fullcond=1` — 伤害计算器/组队机体选择器（`exclude` 见 [10.9.1](#1091-选择器屏蔽参数-exclude)）
- `GET /api/picker/pilots?...&exclude=&match=&form=` — 驾驶员选择器
  - 与 `/api/units`、`/api/characters` 对齐：`sort`/`order` 支持逗号多级键；`match=and|or` 组合系列/类型/标签；
    机体另有 `cond`（词条对象 JSON）与形态开关 `form=sp|ssp`、`fullcond=1`，驾驶员有 `form=sp`（UR 无 SP）。

#### 详情
- `GET /api/units/{id}` — 机体详情
- `GET /api/characters/{id}` — 驾驶员详情
- `GET /api/supporters/{id}` — 支援角色详情
- `GET /api/stages/{id}` — 关卡详情（含敌方机体/驾驶员）

#### 配对与伤害
- `GET /api/pairing/match?unit_id=&action=attack|defense&weapon_id=&bench=low|mid&...` — 配对推荐
  - `action=attack` **必须带该机体的 `weapon_id`**，否则返回 `{"error": "请选择该机体的武器", "ok": false}`（设计如此，前端也已前置校验）；
  - `action=defense` 的敌方参数（`eua`/`epa`/`ewp`…）中 `ewp`（武器威力）必须 > 0，否则返回可操作错误而不是排名（见 5.2）。
  - **形态开关**（影响配对计算）：`uform=sp|ssp` + `ufullcond=1` 按形态改写机体数值与条件加成；
    `pform=sp` 让驾驶员按 SP 形态参与评分（基线为默认形态）。
  - 驾驶员筛选参数（`pq`/`prarity`/…/`pmatch`）与结果排序 `sort`/`order`（支持逗号多级键）同 `/api/characters`。
- `GET /api/pairing/default-enemy` — 默认敌方
- `POST /api/team/score` — 组队评分，body：`{pairs:[{unit_id,star,pilot_id,weapon_id}], supporter_id, break_step, bench, custom_enemy}`（详见 [10.9](#109-组队评分)）
- `GET /api/team/list` — 读取全部队伍与全局配置（返回 `{teams:[...], config:{bench,customEnemy}}`），组队 Tab 打开时优先拉取（详见 [10.13](#1013-组队持久化与云端同步)）
- `GET /api/damage?aua=&aca=&dud=&dcd=&wp=&terrain=&vigor=&critical=&buff=&debuff=...` — 单次伤害计算
- `GET /api/damage-sim?...` — 多次伤害模拟
- `GET /api/damage-bonus?atk_uid=&atk_pid=&def_uid=&def_pid=&weapon_attr=&attack_attr=...` — 含能力加成的完整伤害计算

#### 爬取与同步状态
- `GET /api/crawl-status` — 爬取任务状态
- `GET /api/crawl-edits` — 有本地编辑的机体列表
- `GET /api/edit-history?limit=` — 编辑历史
- `GET /api/sync-status` — 同步任务状态
- `GET /api/sync-diff` — 本地与云端差异对比
- `GET /api/unit-sync-diff?unit_id=` — 单机体云端差异

#### 导出
- `GET /api/export` — 下载 `gundam.db`（服务端先做一次**在线备份**生成临时快照再下发，保证快照含最新提交；临时文件用后即删）

### 8.2 POST 接口

- `POST /api/crawl` — 启动爬取任务（body: `{"preserve": [unit_id, ...]}`，保留指定机体编辑）
- `POST /api/sync` — 启动云端同步（body: `{"direction": "upload|download"}`）
- `POST /api/unit-edit?preview=0|1` — 机体编辑（`preview=1` 仅预览差异，`preview=0` 写库）
- `POST /api/unit-sync` — 单机体推送到云端（body: `{"unit_id": ...}`）
- `POST /api/import` — 导入数据库文件（流式上传，最大 512MB，校验后经 `dbutil.swap_db_file` 安全换库）
- `POST /api/refetch-unit-apply` — 把单机体「重新抓取」的结果覆盖到本地库（body：`{unit_id}`）。**写操作，故为 POST**；用 GET 调用会返回 405 并提示
- `POST /api/refetch-char-apply` — 同上的驾驶员版（body：`{char_id}`）
- `POST /api/team/save` — 保存/更新单支队伍（body: `{team_id, name, data:{supporter, breakStep, bench, customEnemy, slots:[{unit,star,weapon,pilot}×5]}}`），写本地库并自动单条上云（详见 [10.13](#1013-组队持久化与云端同步)）
- `POST /api/team/delete` — 删除队伍（body: `{team_id}`），删本地库并同步删除云端行，返回 `{ok, synced, sync_message}`
- `POST /api/team/config` — 保存全局配置（body: `{bench:"low"|"mid"|"high", customEnemy:{unit_defense,character_defense}}`），写本地库并自动单条上云

### 8.3 静态资源

- `GET /` → `web/index.html`
- `GET /style.css` / `/app.js` → `web/` 下文件（带路径穿越防护）

---

## 9. 项目运行方式

### 9.1 环境准备

```powershell
# 1. 克隆仓库
git clone <repo>
cd gundam

# 2. 无需安装依赖（仅使用 Python 标准库）
# 仅在需要云端同步时安装 psycopg：
pip install psycopg-binary  # 或 psycopg[binary]
```

### 9.2 环境变量

可选，仅云端同步需要。复制 `.env.example` 为 `.env` 并填入：

```
NEON_DB_URL=postgresql://user:password@host/database?sslmode=require
```

或在 PowerShell 临时设置：

```powershell
$env:NEON_DB_URL = "postgresql://user:pass@host/db?sslmode=require"
```

### 9.3 命令行入口

所有命令通过 `scripts/pipeline.py` 执行：

```powershell
python scripts/pipeline.py update           # 日常：快照+增量抓取+构建+校验+变更报告
python scripts/pipeline.py update --full    # 每月：全量重抓，刷新已有数值改动
python scripts/pipeline.py fetch            # 仅抓取（增量，断点续传）
python scripts/pipeline.py fetch --refresh  # 仅抓取（全量重抓已有详情）
python scripts/pipeline.py fetch --limit 10 # 冒烟测试：每类详情只抓 10 条
python scripts/pipeline.py build            # 原始 JSON → SQLite
python scripts/pipeline.py verify            # 数量与抽样校验
python scripts/pipeline.py backup           # 手动快照（data/backup/，保留 3 份）
python scripts/pipeline.py all              # fetch + build + verify
python scripts/pipeline.py restore          # 从云端 PostgreSQL 恢复本地数据库
python scripts/pipeline.py serve --port 8765 # 启动本地 Web 查看器
python scripts/pipeline.py manifest         # 查看 manifest.json 概要
```

### 9.4 npm 别名

```json
{
  "scripts": {
    "dev": "python scripts/pipeline.py serve --port 8765",
    "update": "python scripts/pipeline.py update",
    "update:full": "python scripts/pipeline.py update --full",
    "backup": "python scripts/pipeline.py backup",
    "build": "python scripts/pipeline.py build",
    "fetch": "python scripts/pipeline.py fetch",
    "verify": "python scripts/pipeline.py verify"
  }
}
```

使用：`npm run dev` / `npm run update` / `npm run update:full` 等。

### 9.5 启动 Web 服务

```powershell
# 方式 1：直接命令
python scripts/pipeline.py serve --port 8765

# 方式 2：npm 别名
npm run dev
```

启动后浏览器打开 <http://127.0.0.1:8765>，可浏览：
- 概览（数据概览、导入/导出、爬取、云端同步）
- 机体 / 驾驶员 / 支援角色 / 关卡敌人
- 技能·能力·效果搜索
- 伤害计算器（公式来自 `formulas.docx`）
- 配对（机体 → 驾驶员 / 驾驶员 → 机体）

**启动兜底**：本地无数据库时，`serve` 会自动尝试从云端恢复；失败则在空库状态下启动，可在概览页「导入数据库」或点击「爬取数据」。

### 9.6 云端同步

```powershell
# 上传本地到云端（重建全部表并覆盖）
python scripts/migrate_cloud.py

# 或在 Web 概览页点击「上传本地到服务器」
```

### 9.7 数据库结构升级

```powershell
# 幂等升级：补齐 unit_weapon 的 lv9 列、weapon_attrs 列、unit_edit_log 表
python scripts/migrate_schema.py
```

### 9.8 查看抓取进度

```powershell
python scripts/status.py
```

### 9.9 伤害计算演示

```powershell
python scripts/damage_demo.py
```

---

## 10. 核心业务规则

### 10.1 类型与稀有度

> **伤害类型映射（2026-09-21 修正）**：`weapon_attr` 单值 → `weapon_attrs` 集合的规则为
> `1/2/3 → 单类型`、`4 → 光束+物理[1,2]`、`5 → 物理+特殊[1,3]`、`6 → 光束+特殊[2,3]`
> （旧规则把 5/6 一律清空、4 记成 [3]，会让 4/5/6 类武器的多类型信息在重新爬取时丢失）。
> 常量见 `src/db.py: WEAPON_ATTR_EXPAND`，与 `scripts/migrate_weapon_attack_attr.py` 的回填规则一致。
> 展示名用 `labels.DAMAGE_TYPE_NAMES`（1=物理 —— 注意 `WEAPON_ATTR` 在伤害计算器里把 1 显示为
> 「实弹」，两者是同一属性的不同语境措辞）。

- **类型**（`role`）：1=攻击型、2=耐久型、3=支援型（依据属性分布推断）。
  UI 色彩身份：攻击型=红 `--type-atk`、耐久型=蓝 `--type-tank`、支援型=绿 `--type-sup`，
  敌方/未知=灰 `--type-unknown`（详见 [10.9](#109-组队评分)「类型视觉语言」）。
- **稀有度**（`rarity`）：5=UR、4=SSR、3=SR、2=R、1=N。
- **等级上限**：UR=100、SSR=90、SR=80、R=70、N=60。
- **多系列归属**：机体/驾驶员可同时属于多个系列（`series_set`），系列筛选按全量匹配。

### 10.2 星级计算

- **星级**：仅机体有星级（0/1/2/3 四档），驾驶员没有星级；
- **倍率**：0★=×1.0、1★=×1.2、2★=×1.3、3★=×1.4；
- **作用范围**：机体星级作用于 HP/EN/攻击力/防御力/机动力；驾驶员作用于射击/格斗/防御/反应/觉醒；
- **公式**：
  ```
  星级基础值 = floor(基础值 × 倍率)
  最终值 = floor(星级基础值 × (1 + 能力加成%))
  ```
  界面绿色 `+N` = `最终值 − 星级基础值`（即能力加成部分）。
- **终极标签机体**：带「终极」标签的机体不能 SP、不能升星，一律使用无 SP、0 星数据。
- **SP / SSP**：非 UR 机体需 SP 才能升到满级 100；SSP（以 SP 为前提）直接显示最终属性；数据未收录 SSP 时按 SP 数值显示并提示。
- 公式记录在数据库 `meta` 表（`star_multipliers` / `star_labels` / `star_formula`）。

### 10.3 武器等级

- 所有武器直接显示最高级（普通武器 LV5，SSP 武器特效到 LV9）；
- 属性取属性成长最高档（1~5 级）修正值：`floor(基础值 × 修正率 / 100)`；
- 特效取最高级对应槽位的特效名 + 完整效果文本。

### 10.4 能力加成

- **无条件能力加成**（如「最大HP提升15%」）直接并入属性显示（`stat_bonuses`）；
- **有条件能力加成**（需达成标签/系列/HP/战意等条件）存入 `conditional_bonuses`，可在属性栏点击「查看条件加成」查看；
- **主能力与 SP 能力都参与计算**：`ability_sp` 的加成此前被漏算，现已一并计入 `stat_bonuses` /
  `conditional_bonuses`（互为镜像的同 id 能力由 `_slot_variants` 去重，不会重复叠加）。
  既有库可用 `scripts/migrate_character_sp.py` 定向回填派生列。

### 10.5 配对评分（满分 100）

| 项 | 分值 | 说明 |
|---|---|---|
| 属性契合 | 30 | 驾驶员射击/格斗/觉醒属性与机体武器属性（`attack_attr` 1=射击、2=格斗、3=觉醒）匹配度 |
| 驾驶员加成 | 50 | 技能（0.7 权重）/能力（1.0 权重）中可作用于该机体的伤害与属性加成，含系列/标签条件 |
| 同系列 | 6 | 驾驶员与机体同属一个系列 |
| 支援加成 | 20 | 支援队长技对该机体系列/标签条件的加成 |

**新版本（`pairing.py`）** 改为基于伤害公式计算：
- **攻击模式**：单次伤害（非暴击）+ 暴击伤害；`crit_rate >= 100` 时取暴击伤害为得分；
- **防御模式**：满级防御值 + 减伤% + 特殊机制加权，通过逐次伤害模拟计算可承受攻击次数。

### 10.6 伤害公式链

详见 `formulas.docx` 与 [5.1 节](#51-srcdamagepy)。关键修正：
- **战意加成**：强势 +10%、超强势 +20%、超一击 +30%（战意不产生暴击）；
- **暴击修正**：一般 +10%、强势/超强势 +20%、超一击 +30%；
- **护盾修正**（`defensive_correction`）：默认 1.0，有护盾时 0.8；
- **防御模式**（`GUARD_CORRECTION`）：不防御=1.0、防御不带盾=0.8、防御且带盾=0.6。

### 10.7 抓取节流

- 全局最小请求间隔 1.8s（约 0.5 请求/秒）+ 0.4s 随机抖动；
- 单线程串行（`MAX_WORKERS=1`）；
- 每批次 200 条，批次间暂停 120s；
- 403/429 限流时关闭连接、设置全局标记，后续请求直接抛 `RateLimitAbort` 终止任务；
- 全量重抓 1800+ 详情约需 1~2 小时。

### 10.8 断点续传

- 抓取：已存在的详情文件自动跳过，可随时中断重跑；
- 云端恢复：已恢复表不重复下载，失败表最多重试 3 轮；
- 原子写：JSON 先写 `.tmp` 再 `replace`，避免中断产生半个文件。

### 10.9 组队评分

前端「组队」Tab 可新增多支队伍，每支队伍配置：机体 + 星级 + 驾驶员 + 武器，
并各自指定支援角色（`supporter_id`）与**独立的敌方基准**（`bench`，见下方「每队独立基准」），逐队提交算出各自队伍的最终数值。

- **接口**：`POST /api/team/score`（`src/webapp.py` 路由 → `pairing.team_score()`）
- **入参**

| 字段 | 类型 | 说明 |
|---|---|---|
| `pairs` | 数组 | 每项 `{unit_id, star, pilot_id, weapon_id}`，`star` 默认 3 |
| `supporter_id` | int | 可选，支援角色；省略则不计支援加成 |
| `break_step` | int | 突破档位，默认 3 |
| `bench` | str | `low` 低防本 / `mid` 中防本 / `custom` 自定义 |
| `custom_enemy` | obj | `bench=custom` 时提供 `{unit_defense, character_defense}` |

- **出参**：`pairs` 中每组返回机体攻/防/HP/机动、驾驶员五项有效值、所选武器对基准敌人的单次伤害
  （未选武器为 `null`）；机体不存在时该项返回 `{"error": "机体不存在"}`。
- **数值口径**
  - 攻击/防御/HP/机动 = 星级基础值 × (1 + 无条件% + 已命中条件% + 支援全能力%) + 支援固定值
  - 驾驶员五项 = 有效值（无条件% + 已命中条件%）
  - 武器伤害 = 对基准敌人的单次伤害，与配对页同一套伤害公式
  - 支援「全能力值」只对词条对象（系列/标签）命中的机体生效
- **特殊处理**：带「终极」标签的机体强制按 0 星计算（`ULTIMATE_TAG`）。
- **敌方基准档位**（`PAIR_BENCH`，`src/pairing.py`）：低防本 机体防御 1060 / 驾驶员防御 109；
  中防本 机体防御 25072 / 驾驶员防御 705。
- **每队独立基准**：`bench` / `customEnemy` 不再全局共享，而是**每支队伍各自持有**
  （`team.bench` / `team.customEnemy`）。前端 `teamBenchConfig(team)` 按队取值，
  `computeTeam(teamId)` 只用本队基准提交 `bench`/`custom_enemy`，切换某队基准只重算该队。
  顶部工具栏仅保留「＋ 新增队伍」；低防本 / 中防本 / 自定义按钮位于每张队伍卡片顶部的
  `.team-bench-bar` 一行内（自定义为该队专属输入）。
- **跨队伍唯一**：机体 / 驾驶员 / 支援角色**在全体队伍之间不可重复**（同一支队伍内更不允许）。
  前端 `usedIdsAcrossTeams(kind, skipTeamId, skipSlot)` 汇总所有队伍已占用的 id，
  `openTeam*Picker()` 把该集合通过 `opts.exclude` 交给选择器、并用 `opts.validate` 二次拦截
  （`pickerBlocked()`）。`skipSlot` 让「当前正在编辑的槽位」自身不计入排除集，
  因此重新打开选择器时自己的当前选择仍然可见；支援角色则跳过整支当前队伍。
  选择器顶部会提示「已自动屏蔽 N 个已被占用的…」。
  机体选择时的**原作驾驶员自动填入**同样会先检查冲突，已被占用则不自动填入。
  历史数据里已存在的跨队伍重复由 `collectTeamConflicts()` 检出，在 `#team-conflict` 横幅中列出队号。
- **类型视觉语言**：机体 / 驾驶员的 `role`（1 攻击型 / 2 耐久型 / 3 支援型）在 UI 上以
  统一色彩身份表达——攻击型红 `--type-atk`、耐久型蓝 `--type-tank`、支援型绿 `--type-sup`
  （另有未知/敌方 `--type-unknown`）。卡片用左侧色条（`.team-card[data-role]::before`）
  + 顶部色晕 + `roleChip()` 胶囊（含「攻/耐/援」字形）三重表达；选择器列表行同样带左侧色条
  （`.picker-row[data-role]`）；组队页工具栏提供图例 `.team-legend`。徽标 `.badge.role.r-*`
  已对齐到同一色系，正文对比度均 ≥ 4.5:1（WCAG AA）。

### 10.9.1 选择器屏蔽参数 `exclude`

组队页依赖 `exclude` 让选择器跳过已被占用的条目，避免「先选再弹窗报错」的糟糕体验。

- `GET /api/picker/units|pilots?...&exclude=1,2,3`（`api_picker(..., exclude="")`）
- `GET /api/supporters?...&exclude=1,2,3`（`api_supporters(..., exclude="")`）
- 语义：`exclude` 为逗号分隔 id，非数字项忽略（`_exclude_ids()`），
  在 WHERE 中追加 `NOT IN`（`_not_in_clause()`），因此 `total` 与分页同步收缩——
  不会出现「某页被过滤成空」的错位。机体库与关卡敌人（`source=enemy`）两条来源都支持。

### 10.9.2 队伍状态摘要（`insights`）

`POST /api/team/score` 的返回值除 `pairs` 外，还带一块 `insights`，
用于在队伍卡片底部渲染「这支队伍怎么打、支援有没有生效、能不能扛住」。
数值口径与 `pairs` **同源**（共用 `_weapon_damage()`），不存在两套算法漂移。

```
insights = {
  attack:  {unit, range:{max, max_nomap, map_count}, best_weapon:{…}},
  support: {units:[…], effects:[…], dmg_up_types:[…]},
  defense: {unit, pilot, movement, mitigations:[…], thresholds:[…],
            boosts:[…], unit_skill, pilot_synergy:[…]},
  match:   {attack_attrs, covered:[{type,by}], missed:[{type}], hit_count, total},
  missing: {attack, support, defense},     # 该角色缺失时 true，前端显示「本队缺少 X 型机体」
}
```

**攻击型（`role=1`）** —— ⚠️ **一支队伍可能有多台攻击型，全部都要展示**：
`insights.attacks` 是**列表**（按最高伤害武器伤害降序），`insights.attack` 保留为
「伤害最高的那台」以兼容旧调用/旧前端。`insights.match.groups` 与之一一对应，
下面单台口径的字段（`attack_attrs` / `rows` / `covered` / `hit_count` …）指的是 `attacks[0]`。
- `range.max_nomap`：全部武器的 `range_max` 最大值，**排除 MAP 武器**
  （判据 `IFNULL(map_weapon_range,'') NOT IN ('','null','0')`，与 webapp 的 `WFX_FILTERS` 一致）；
- `best_weapon`：**理论最高伤害**的武器 —— 遍历该机全部武器逐把算伤害取最大，
  `_weapon_power()` 已把武器特效里的「武装POWER提升（最高提升X%）」计入，
  因此是「武器伤害 + 武器特效」的口径（**不是**队伍里选中那一把）。

**支援型（`role=3`）**
- 扫描该机**非 MAP** 武器的 `weapon_effects`，归类为 `dmg_up`（损伤提升，按 物理/光束/特殊
  解析出 `types`）/ `def_down`（防御力减少），每条带来源武器与射程；
- 多台支援型时特效合并，`units` 列出全部来源；
- **支援次数**：`support_counts` = `{attack:{count,conditional}, defense:{…}, extra:{…}}`，
  取自 `character.support_info`（经 `_support_counts()` 归一），前端在支援段显示
  「支援攻击 N 次 / 支援防御 N 次 / 额外行动 N 次」；未选驾驶员时为 `{}`。
  `pilot_mechanics` 同时给出可读标签（如「无条件支援攻击2次」）。

**匹配判定（`match`）** — 以「攻击型最高伤害武器的伤害类型」为轴，**同时对上两侧**：

| 侧 | 判定内容 |
|---|---|
| 支援型 | 该伤害类型有没有对应的「损伤提升」特效（`support_hit` / `support_by` 记来源特效名） |
| 防御型 | 该伤害类型有没有对应的减伤（`defense_hit` / `defense_by` 记来源能力名与百分比） |

- `rows`：逐类型一行 `{type, support_hit, support_by, defense_hit, defense_by}`，
  前端渲染为 `物理 │ 支援命中 ← 特效名 │ 防御减伤 ← 能力名` 的双列对照；
- `groups`：**逐台攻击型一组**（多台时的主结构），每组含
  `{unit, pilot, weapon, damage, attrs, rows, covered, missed, hit_count, total,
    defense_hit_count, defense_total, missing_types}`；
- 全队口径字段：`attack_count`（攻击型台数）、`total_hit_count` / `total_types`
  （**合计命中 / 合计需求**，逐台相加 —— 同一类型在两台机体上会各算一次）、
  `union_attrs`（各台最高伤害武器类型并集）、`full_count` / `none_count`
  （完全覆盖 / 一条没命中的台数）、`defense_rows`（**按类型去重**的防御覆盖 ——
  防御减伤与"是哪台攻击型打出去的"无关）、`defense_hit_total` / `defense_types`；
- 兼容字段：`covered` / `missed` / `hit_count` / `total`（都指**支援侧**），
  另给 `support_hit_count` / `support_total` / `defense_hit_count` / `defense_total`
  与 `missing_types`（支援未覆盖的类型，供结论句点名）；
- 集合相交即算命中，因此双类型武器（如 洗牌同盟拳 EX = 物理+特殊）
  只要支援覆盖其中之一就会命中。

> **为什么把防御型也拉进来**：只看支援是否加成，只能回答"打得更痛吗"；
> 把同一批伤害类型对到防御型的减伤上，才能回答"这类伤害我扛得住吗"。
> 两者性质不同，所以**不混算**：支援覆盖度决定 `synergy.level`，
> 防御覆盖度单独放在 `synergy.defense_detail` + `synergy.defense_state`
> （`full` / `partial` / `none` / `na`，如「防御型对 物理 有减伤，未覆盖 特殊」）。
> **状态字段专供前端着色，前端不解析文案。**

**防御型（`role=2`）**
- `movement`：`unit.movement` / `max_movement` + 当前星级；
- `mitigations` / `thresholds`：从 `unit_ability.traits` 解析，
  **数值一律取自 `desc`**（实测 `trait_value` 与 `desc` 存在错位：GN力场 `trait_type=79` 的
  `trait_value` 是 4500，而 desc 写的是“减轻20%”）；
  `attrs` 从 desc 里的「物理/光束/特殊」字样解析，所以「物理、光束武装减伤 20%」能正确表达；
- `boosts` 每项带 `cond_ok` / `cond_text`：
  - `cond_ok` —— `True` 无条件（或**机体侧**条件已满足）/ `False` 机体侧条件明确不满足
    （这套搭配永远触发不了）/ `None` 只依赖战况或敌方（战意、HP·EN、距离、回合、
    敌方武器属性），**静态判不出，不能当成"未达成"**；
  - `cond_text` —— 从 `desc` 切出的条件子句（`_cond_clause()`：「…时，效果…」→「…时」），
    无条件条目为空串；
  - 判定入口 `_unit_cond_verdict()`：复用 `_cond_parse()` + `_unit_cond_ok()`，
    以 `active_condition_set_id` 为「这条带条件」的权威标志
    （**不能用「有没有 `active_condition` 对象」判断** —— 无条件条目也带一个字段全空的对象）；
  - 📌 **实测结论**：全库 801 条带条件的机体能力**全部**是「依赖战况/敌方」
    （`target` 为 Enemy/AttackTarget 或带 tension/HP 等阈值），**没有**一条针对自身标签/系列/类型
    —— 所以 `False`（未达成）在现有数据里不会出现，它是一条防御性分支而非死代码；
- `unit_skill`：`unit_skill` 表（目前仅 EX 机体有）；
- `pilot_mechanics`：驾驶员的**基础机制**（取自 `_build_pilots` 的 `base_mech`，剔除主动技能），
  即「能支援防御 / 支援攻击几次」「反击援防」「额外行动」等，如
  `[{"label": "无条件支援防御2次", "kind": "support"}]`；
- `pilot_synergy`：驾驶员条目中与生存相关的，给三个字段：
  - `unit_ok` —— **机体侧条件**是否满足（搭乘单位的 id / 标签 / 系列 / 类型，静态可判定）；
  - `verdict` —— 结论：`met`（条件已满足，本机体能触发）/ `unmet`（本机不满足 → 不能触发）
    / `enemy`（需视敌方配置而定）/ `always`（无条件，恒生效）；
  - `note` —— 直接给前端用的括号文案：`条件已满足` / `不能触发` / `视敌方而定` / 空字符串。
  - `status` 仅供样式着色（counted / potential / impossible）。

    > **判定口径**：只看「机体侧条件」——也就是这套机体+驾驶员的搭配本身能不能触发。
    > 战意、HP 百分比、特定行动等**时机类**条件不参与判定（它们写在条目正文里，
    > 如「自身进行支援防御时」「自身战意为超一击时」），否则会把「本机能触发」
    > 的能力误标成待定。

    例：刹那·F·清英(UR 耐久型) 搭乘 00强化模组(最后决战式样)(EX) 时，
    「搭乘单位为…且自身 HP 为 0% 时，自身 HP 恢复 7%(1次)」→ `verdict="met"` + `note="条件已满足"`；
    换成非 00 系的耐久机（如 神高达 R4）→ `verdict="unmet"` + `note="不能触发"`。

**整队协同结论（`synergy`）**

把「支援的损伤提升类型」与「攻击型最高伤害武器的伤害类型」对比，给出一句话结论。
**只要没覆盖全，就必须点名缺的是哪几类损伤提升**（不能只说"无法匹配"）：

| `level` | 含义 | `detail` 句式 |
|---|---|---|
| `full` | 完全覆盖 | `支援提供 物理、特殊损伤提升，完全覆盖攻击武器「洗牌同盟拳 EX」的 物理、特殊：2/2` |
| `partial` | 部分覆盖 | `支援提供 物理损伤提升，攻击武器「洗牌同盟拳 EX」为 物理、特殊；命中 物理，未命中 特殊：1/2` |
| `none` | 完全没命中 | `支援提供 光束损伤提升，但攻击型最高伤害武器「洗牌同盟拳 EX」为 物理、特殊，无法匹配：0/2（缺少 物理、特殊 损伤提升）` |
| `neutral` | 支援无增伤特效 | `支援型未提供「损伤提升」类特效；攻击型最高伤害武器「洗牌同盟拳 EX」为 物理、特殊，缺少 物理、特殊 损伤提升：0/2` |
| `unknown` | 缺机体/数据 | 缺少攻击型或支援型机体，无法判定协同 |

`synergy` = `{level, title, detail, defense_detail, defense_state, baseline}`。
**没覆盖全就算减分项**（`level` 非 `full`），前端据此着色。

多台攻击型时 `detail` 按台汇总并**点名有缺口的那几台**：
`支援提供 物理损伤提升；2 台攻击型中 0 台完全覆盖，2 台仍有缺口（「神高达 (EX)」缺少 特殊 损伤提升；「吉翁号 (EX)」缺少 光束、特殊 损伤提升）：合计 1/4`
（`_attack_gap_text()` 生成缺口说明，最多列 3 台）。单台时沿用原句式不变。

**队伍及格线（`baseline`）** — 阈值集中在 `src/pairing.py: TEAM_BASELINE`，改一处即全链路生效：

| 检查项 | 适用 | 及格线 | 超过即加分 | key |
|---|---|---|---|---|
| 移动力 | **任意类型，全队合并为一条**（逐台明细在 `units`） | 最差 ≥ 5 | 最高 ≥ 6 | `movement` |
| 支援型特效射程 | 支援型**对任一攻击型生效**的特效（不含 MAP） | ≥ 5 | > 5 | `support_range` |
| 支援攻击次数 | 支援型槽位的驾驶员 | ≥ 2 次 | > 2 次 | `support_attack` |
| UR 防御型 | UR（rarity 5）防御型槽位 | 支援防御 ≥ 2 次 **或** 能反击援防 | 两者兼具 | `defense_support` |

**两个容易搞错的点**：

1. **移动力是「全队一条」而非「每台一条」** —— 原先每台一条，卡片上会出现一排
   `移动力 5/5`，看不出"全队都达标"。现在合成一条，`actual` = 全队最差值（决定 `ok`）、
   `best` = 最高值（决定 `bonus`），逐台明细放 `units`；
2. **支援射程只看「对攻击型生效」的特效** —— 不是机体最大射程。
   射程再远但打不出对应伤害类型也没用（取 `used` 特效；没有则退回该机全部损伤提升特效，
   再没有才退回全部特效）。
   ⚠️ 判「生效」时 `want` 取**全部攻击型**最高伤害武器类型的**并集** ——
   否则多台攻击型时，只服务第二台的特效会被误判成「额外特效」（`_effect_used_for()` 的 used/extra 分组）。

`baseline` = `{items, bonuses, passed, total, bonus_count, ok}`：

- `items[].detail`：**可直接展示的说明句**（如「全队移动力均为 5，达到及格线」
  /「对攻击型生效的特效「物理损伤提升（1回合）LV4」射程 5，达到及格线」），
  前端优先渲染它而不是干巴巴的 `5/5`；
- `items[].bonus`：该项**超过**及格线（前端加 `★` 与金色边框）；
- `bonuses[]`：不参与及格线计数的纯加分项，目前有三类：
  | key | 内容 |
  |---|---|
  | `support_extra` | 攻击型之外的支援特效（列条数与名称） |
  | `support_extra_match` | 上述额外特效**能命中队伍里其它机体的伤害类型**（更进一步的加分项） |
  | `defense_mitigation` | 防御减伤覆盖哪些伤害类型 + 阈值无效 + **可触发的**特殊能力 + **需条件能力的名称与条件** |

  > `defense_mitigation` 的「可触发能力」只收 `cond_ok is True` 的条目；
  > 带条件的条目按判定结果分两段列出**名称 + 条件子句**：
  > `条件能力（可达成）：名称 ｜ 自身战意为“超一击”以上时`、
  > `条件能力（未达成）：名称 ｜ 需 搭乘单位为“独角兽高达”时`。
  > **不要再写「另有 N 条需条件的能力」** —— 用户明确要求列出具体是哪些能力。
  > 也不要用「名称里有没有『条件』二字」来判断：实测「（常态＆战意条件）攻击力提升 LV2」
  > 有无条件（`active_condition_set_id=0`）与需战意两个变体，按名称判会把无条件那条也误伤。

- `synergy` 与 `baseline` 在 `insights` 下各有一份（前端取 `insights.synergy.baseline`）。

前端渲染见 `web/app.js` 的 `renderTeamStatus()`（`.team-status` / `.ts-*` 样式，
复用 `--type-atk/tank/sup` 类型令牌）；匹配段逐类型双列渲染
（`物理 │ 支援命中 ←特效名 │ 防御减伤 ←能力名`）；
底部渲染「整队协同」块：结论句、防御覆盖句、及格线 chips、加分项 chips。

**配色语义（`web/style.css`，用语义令牌而非硬编码色值）**：

| 语义 | 令牌 | 用在 |
|---|---|---|
| 达标 / 命中 / 已满足 | `--success` / `--success-container` | `.ts-chip.ok`、`.ts-line.ok` |
| **减分项**（未达标 / 未命中 / 未覆盖 / 缺特效） | `--error` / `--error-container` | `.ts-chip.bad`、`.ts-line.bad` |
| 加分项（超出及格线、额外收益） | `--warning` / `--warning-container` | `.ts-chip.bonus`、`.ts-chip.bonusall` |
| 无法判定 / 中性 | `--surface-variant` | `.ts-line.na`、`.ts-chip.mut` |

> **减分项必须与及格线 chips、加分项 chips 一样有背景色填充**（用户明确要求，
> 2026-09-21）。协同结论句与防御覆盖句统一用 `.ts-line` 系列（带底色、圆角、`✓`/`✗` 前缀），
> 不再是裸文字。
> 另注：`.ts-chip.down`（敌方「防御力减少」特效标记）与 `.ts-chip.bad`（减分项）
> **曾共用一套琥珀色**，会让人把减分项误读成加分项，已拆成两套。

### 10.10 SSP 形态

SSP（Super SP）是部分机体在 SP 之上的最终形态，属性与技能均可能与 SP 不同。

- **数据位置**：原始 JSON 中 SSP 属性位于 `unit.ssp_config.stats`（字段名为 `ssp_hp` / `ssp_max_hp` …），
  **不在** `unit.stats` 里——早期 `ingest_units` 曾误从 `stats` 读取，导致低稀有度机体的 `ssp_*` 全为空，
  已由 `scripts/migrate_ssp_fields.py` 回填修正。
- **入库列**：`unit` 表 `ssp_hp/en/attack/defense/mobility/movement` 与 `ssp_max_*` 共 12 列，
  外加 `ssp_terrain`（JSON）。
- **派生逻辑**（`_collect_ssp_overrides()`，`src/db.py`）：除属性外，还从 `ssp_config` 提取
  地形适配、武器替换/新增、能力替换等覆盖项。
- **取值规则**：`ssp_st.get("ssp_hp") or st.get("ssp_hp")`，即优先用 SSP 覆盖值，缺失时回落到原字段；
  当前数据未收录 SSP 时按 SP 数值显示并在界面提示。
- **武器**：SSP 武器特效可到 LV9（普通武器上限 LV5）。

### 10.11 条件能力加成

- 能力与技能的触发条件来自原始 JSON 的 `active_condition`（标签/系列/HP/战意/防御姿态等）。
- 入库时由 `src/db.py` 解析并写入派生列 `conditional_bonuses`（JSON 数组，机体与驾驶员表均有），
  与无条件加成 `stat_bonuses` 分开存储。
- **前端判定**：`web/app.js` 按当前上下文过滤——机体侧按标签/系列匹配
  （`u.conditional_bonuses.filter(...)`），驾驶员侧按能力字段名命中
  （`charView.c.conditional_bonuses.filter(r => r.values?.[fk] != null)`）。
- 配对/组队/伤害计算中，条件加成只在条件成立时计入；
  界面「查看条件加成」展示达成后的数值。
- 需要全量重算该列时运行 `scripts/migrate_conditional_bonuses.py`（幂等）。

### 10.12 原作映射表 `unit_pilot` 与云端存储

`unit_pilot` 保存「机体 → 原作驾驶员」的映射，是原作映射 Tab 与机体/驾驶员模态框
`/api/canonical` 的数据源（详见 [10.9](#109-组队评分) 同节的 canonical 说明）。

- **字段**：`unit_id`（主键）/ `pilot_id` / `unit_name` / `pilot_name` / `score` / `signal`
  （`active` 主动驾驶 > `mention` 名字出现 > `role` 系列类型兜底 > `manual` 人工修正）
- **生成**：`scripts/build_unit_pilot.py`，`build_db()` 结尾也会自动调用一次；
  老库缺这张表时 `/api/canonical` 会自动回退纯启发式，不会 500。
- **云端存储**：该表已加入 `cloud.TABLE_ORDER`，整库迁移（`migrate_cloud.py`）会带上它；
  只想同步这一张表时用 `scripts/migrate_unit_pilot.py`（默认本地→云端，`--down` 反向），
  按 `unit_id` 覆盖写（upsert），无需重传 190MB 整库。
- **人工修正**：直接改本地 `unit_pilot` 行（建议 `signal='manual'` 标记），
  再跑一次 `migrate_unit_pilot.py` 即可同步到服务器；代码逻辑是显式表优先于启发式。

### 10.13 组队持久化与云端同步

组队数据原存于浏览器 `localStorage`（`gundam.teams.v1`），现已改为持久化到本地库
`team` / `team_config` 表，并随云端同步上云，实现多设备/换机可回拉。

- **本地表**：`team`（`team_id` 主键 + `name` + `payload`(整队 JSON，含 `bench`/`customEnemy`) + `updated_at`）、
  `team_config`（`gkey` 主键 + `payload`(`{bench, customEnemy}`) + `updated_at`；敌方基准已下沉到每队后，
  此表仅作**旧数据兜底默认值**保留），表结构见 [6.5](#65-编辑表)；`run_server()` 启动时会幂等补建这两张表，老库也能直接用。
- **后端接口**（`src/webapp.py`）：
  - `GET /api/team/list` — 读取全部队伍与全局配置；
  - `POST /api/team/save` — 保存/更新单支队伍，写本地库后自动调用 `push_team_row()` 单条上云；
  - `POST /api/team/delete` — 删除队伍，删本地库并同步删除云端行（body: `{team_id}`）；
    **前端删除按钮必须调用它**：`saveTeamState()` 只是 upsert（写入当前列表），
    不会删除后端已有的行，仅改内存+localStorage 会让队伍在刷新后被 `/api/team/list` 原样复原；
  - **`fetchTeamFromServer` 的「首次迁移」用一次性标记 `gundam.teams.migrated.v1` 守卫**：
    只有当「后端为空 + 本地有队伍 + 从未迁移过」三者同时成立时才把本地队伍推给后端。
    否则「把队伍全删光」会被误判成迁移场景，刚删掉的队伍又被写回后端；
  - `POST /api/team/config` — 保存全局配置（旧接口，现仅作每队基准缺失时的兜底默认值），自动单条上云。
  断网或云端未配置时不阻塞本地编辑（降级为仅本地成功）。
- **云端同步**（`src/cloud.py`）：`team` / `team_config` 已加入 `TABLE_ORDER`，
  整库迁移会带上它们；同时提供 `push_team_row(team_id)` / `push_team_config_row(gkey)`
  做单行 upsert/删除，编辑/删除队伍时毫秒级实时上云。
- **前端迁移**（`web/app.js`）：`saveTeamState()` 改为同时写后端（逐队 `save` + `config`）
  并保留 `localStorage` 作为离线降级；`loadTeamState()` 后端优先，后端为空时自动把
  浏览器里现有队伍迁移到后端并上云，不丢数据。
- **整队结构**：每支队伍 `{id, name, supporter(支援角色id|null), breakStep(突破阶), bench("low"|"mid"|"custom"), customEnemy({unit_defense,character_defense}), slots:[5×{unit,star,weapon,pilot}]}`；
  `payload` 以 JSON 文本存储，前端解析。`bench`/`customEnemy` 随队伍一起持久化，故每队基准独立可回拉。

### 10.14 选择器筛选记忆（按类型共用、跨刷新保留）

组队页一台队伍有 5 槽 ×（机体 + 驾驶员），过去每次 `openPicker()` 都把筛选整体重置，
导致每加一台都要重选稀有度/词条/形态。现按**类型**记住筛选条件，解决反复重选。

- **存储**：`localStorage` 键 `gundam.picker.filters.v1`，结构 `{ unit:{...}, pilot:{...}, supporter:{...} }`。
  只存 `PICKER_MEM_FIELDS` 列出的筛选字段（`q/source/rarity/type/series/tags/tag_mode/acq/wfx/
  wfx_mode/skills/skill_mode/support/affectedTags/match/cond/form/fullCond/sorts`），
  **不存** `page/exclude/onPick/validate/weaponUnit` 等临时项——每次打开仍按当次队伍重算屏蔽与回调。
- **读写时点**（`web/app.js`）：
  - `openPicker()`：先重置为默认值 → 有该类型记忆则恢复并标 `_fromMemory=true` →
    `applyPickerStateToForm()` 把状态同步回所有控件（与「重置」共用，避免漂移）；
  - `savePickerFilterMemory(kind)`：点「查询」、切形态、切来源、改排序（含 `+` 加次级排序）时写入；
  - 「重置」：调 `clearPickerFilterMemory(kind)` 清掉该类型记忆，其他类型不受影响；
  - 工具栏「已沿用上次筛选 ×」提示可一键清除（等同重置）。
- **与支援词条的关系**：`openTeamUnitPicker()` 传入的 `defaultTags`（该队支援角色词条）
  **只在没有记忆时**自动套用；已有记忆时尊重用户上次的标签，另提供「套用支援词条」按钮手动套用
  （只覆盖 tags，不清空其他条件）。
- **作用域**：按 kind 共用，因此组队 / 伤害计算 / 配对页的机体选择器共享同一份 `unit` 记忆
  （用户确认的口径）；`weapon`/`skill`/`uskill` 等非主类型选择器不参与记忆，仍每次全新。
- **回归测试**：`tests/js/picker_filter_memory_smoke.js`（21 项：分档存储、临时字段不落盘、
  恢复、重置、支援词条、cond 往返等）。运行：`node tests/js/picker_filter_memory_smoke.js web/app.js`。

### 10.15 伤害计算：多方案对比 / 简洁完整视图 / 公式分解

参考 `ggendb /cal` 的「预设 + 引导式参数」「依赖门控」「hover 帮助」与
`soshage /formula` 的「多配置并列」「完整/简洁切换」「Active Effects / 战斗报告」，
在不改伤害公式（`src/damage.py`）的前提下优化了交互层。

- **P0 多方案对比**（`web/app.js` + `web/index.html`）：
  - 结果区新增「＋ 保存为方案」，把当前表单快照和计算结果存入
    `localStorage['gundam.damage.scenarios.v1']`，结构
    `{ items: [{ id, name, snap, result }], baseId, activeId }`。
  - 快照只含纯数据：`DMG_FIELDS` 记录的输入值 + `DMG_SEL_FIELDS` 记录的选择对象 +
    `calcSel.lastAbilities`；不存 DOM、函数或 `onPick` 回调，可 JSON 往返、跨刷新保留。
  - 对比表按「首击伤害」计算差值，支持「设为基准 / 载入 / 删除」。
  - **坑**：方案的伤害在 `item.result.first`，不是 `item.first`。早期写成
    `Number(base.first)` 会静默产出 `+NaN`；已改成读取 `base.result.first`，
    并用显式 `+/-` 拼接差值（`toLocaleString('zh-CN', {signDisplay:'always'})` 在不同
    Intl 实现下表现不一致），正负分别加 `.up/.down` 高亮。
- **P1 简洁 / 完整视图**（`web/style.css` + `web/index.html`）：
  - 顶部 `.dmg-mode-bar` 两个按钮，状态写入 `localStorage['gundam.damage.mode.v1']`。
  - `initDamageViewMode()` 给支援/零件/能力/修正项等次要控件打 `.dmg-adv`；
    `#tab-damage.calc-compact .dmg-adv{display:none!important}` 只隐藏 UI，
    **不改变请求参数和公式**。
- **P2 伤害构成 / 公式分解**（`src/webapp.py` + `web/app.js`）：
  - `/api/damage-sim` 在循环里保留**首击** `calculate_damage()` 的完整中间值，
    返回 `steps: [[key, value], ...]`；错误路径统一返回 `steps: []`。
  - 前端 `DMG_STEP_LABELS` 把英文 key 映射为中文（驾驶员数值比 / S 曲线 /
    基础伤害 / 战斗伤害 / 总增伤倍率 / 增伤部分 / 合计伤害 / 暴击修正 / 最终伤害），
    结果区折叠展示为「伤害构成 · 公式分解」，末行 `final_damage` 与首击伤害一致。
- **回归测试**：
  - `tests/js/damage_scenarios_smoke.js`（20 项：快照往返、localStorage 方案增删基准、
    正差值/no NaN/高亮、公式分解中文与末行、模式切换持久化）；
  - `tests/test_damage.py::TestDamageSimSteps`（steps 与首击 `final_damage` 对齐、
    无 HP 时返回空 steps 且不破坏错误结构）。
  - 实测：Python 211 项、JS 10 个冒烟文件全部通过；`node --check web/app.js` 通过。

### 10.16 组队：按已拥有支援角色分堆组队

用户口径（已确认）：**每个支援角色一堆**；支援来源只取「我的收藏」中计划为
**已拥有 / 培养中 / 已毕业**的支援角色；各堆多选后**生成多支独立队伍草稿**，
自动避开跨队伍重复并计算评分。

- **入口与流程**（`web/index.html` + `web/app.js`）：
  - 组队页新增「按支援分堆组队」按钮，打开 `#support-bucket-modal`。
  - ① 关卡限定：机体系列 / 词条（`tag_mode` + `match`）、武器特效、**稀有度多选**（UR~N 切换芯片，
    请求体传 `rarities` 数组，后端用 `_rarity_where` 拼 `IN`）；
    **驾驶员限定**用 `pairing.canonical_assoc()` 反查机体，支持驾驶员系列 / 词条。
  - 结果汇总：按 `role_label` / `damage_types` / `effects` / **`tags` 词条分布**（后端 `summary.tags`）给出数量。
  - ② 再筛选：结果内按名称/词条、**稀有度多选**、类型、伤害类型、武器特效二次过滤；
    提供**词条分布**（基于当前再筛选结果，点击词条可切换过滤）；「清除再筛选」清空全部二级条件。
  - ② 直接选择：每台结果卡片带复选框，可直接勾选最多 5 台机体；
    已被现有队伍占用、或已在支援堆中选中的机体禁用；已选条形栏可一键
    「用已选机体生成队伍草稿」，自动匹配覆盖所选机体最多、加成最高的已拥有支援角色（无则留空），
    写入最强武器 + 原作驾驶员并保存。
  - ③ 分堆：每个收藏支援角色一张列表，列出其 `cond_groups` 能覆盖的机体；每堆最多 5 台。
    已被现有队伍占用、已在结果中直接选中、或已在其他支援堆选中的机体，会被禁用。
  - 「生成所选队伍草稿」：每个支援堆生成一支队伍，写入支援角色 + 机体 + 非 MAP 最强武器 +
    原作驾驶员；驾驶员也做跨队伍去重；生成后保存并触发 `/api/team/preview`。
- **后端**（`src/webapp.py`）：
  - `GET /api/team/support-buckets?payload=<URL 编码 JSON>` 与 `POST /api/team/support-buckets`
    均调用 `api_support_buckets(payload)`，不写库。生产站 nginx 是只读站点（只放行 GET/HEAD），
    前端默认走 GET + payload，保证公网可用；POST 保留给本地/内网。
  - 复用 `api_picker("units", ...)` 做机体限定，`exclude` 排除已占用机体；
    驾驶员限定先取 `canonical_assoc`，再按 `character.tags/series_ids` 过滤。
  - 批量读 `unit_weapon`，为每台机体补 `top_weapon`（含 `weapon_id`、威力、射程、伤害类型）、
    `max_range`、`damage_types`、`effects`。
  - 支援分堆用 `api_supporter_detail()` 的 `cond_groups`；`_support_group_hits_unit()`
    按 `mode=and|or` 判断标签/系列命中，无条件的支援视为通用。
  - `api_picker()` 的机体结果新增 `series_ids` 字段，供驾驶员/支援条件匹配使用（对旧调用兼容）；
    `rarity` 参数支持逗号分隔多值（`_rarity_where`），`api_support_buckets` 接收 `rarities` 数组。
- **回归测试**：
  - `tests/test_support_buckets.py`（13 项：条件分支、特效归一、稀有度 `_rarity_where`、
    汇总含词条分布、稀有度多选过滤、支援命中、驾驶员词条反查、exclude、HTTP GET/POST）；
  - `tests/js/team_support_buckets_smoke.js`（28 项：收藏口径、汇总、二级筛选与词条分布、
    结果卡片直接勾选与生成、稀有度多选、禁用规则、分堆生成、查询走 GET + payload）。
  - 实测：Python 224 项、JS 11 个冒烟文件全部通过；`node --check web/app.js` 通过。

### 10.17 收藏移除/重新收藏丢失「计划」与分堆提示

用户反馈：收藏机体与支援角色后移除过收藏，组队在「按支援分堆组队」里找不到收藏的支援角色。

- **原因 1（已修）**：`starRows` 重新收藏时固定写 `plan: '想要'`，而分堆只取
  「已拥有 / 培养中 / 已毕业」。移除后重新收藏会丢失原计划，从而从分堆消失。
  - `guide.js` 新增 `gget.shelf.plan.v1` 计划记忆：取消收藏 / 收藏页移除 / 修改计划时
    记录 `kind:id -> plan`，重新收藏恢复原计划。
- **原因 2（已改善）**：分堆来源会排除已被现有队伍占用的支援角色；
  收藏计划为「想要」的也不会纳入，此前界面只提示“未找到收藏支援角色”，没有说明原因。
  - `app.js` 新增 `sbShelfSupporters()`：每次直接读 `gget.shelf.v1`，避免多标签页/收藏页改动后
    内存 `shelf` 过期；`sbOwnedHint()` 在弹窗 `#sb-owned-info` 与底部消息里说明：
    哪些已拥有支援角色被现有队伍占用、哪些收藏支援角色计划为「想要」需要改计划。
- 测试：`tests/js/team_support_buckets_smoke.js` 补充提示、实时读取、口令头校验（共 35 项）。

### 10.18 写接口口令鉴权与公网 POST 放行

- **后端**（`src/webapp.py`）：
  - 新增 `WRITE_POST_PATHS`（crawl / sync / import / refetch-*-apply / unit-edit / char-edit /
    unit-sync / char-sync / unit-pilot/edit / team/save|delete|config）与 `_check_write_auth`：
    校验 `X-GGET-Token` 或 `Authorization: Bearer`，与服务器 `.env` 的 `GGET_WRITE_TOKEN`
    做常量时间比较（`hmac.compare_digest`）；未配置口令 / 缺失 / 错误一律 401。
  - `do_POST` 在读取请求体前统一鉴权；只读计算接口（`/api/team/support-buckets`、
    `/api/team/score`）不要求口令。新增 `GET /api/write-auth` 用于网页校验口令。
- **nginx**（`deploy/nginx-gget.conf`）：仅放行上述写接口的 POST（`limit_except GET POST`），
  其余仍 405；`/api/import` 单独放宽 `client_max_body_size 128m`；`/api/export` 保持 405。
- **前端**（`web/app.js`）：`apiPost` 自动附带 `X-GGET-Token`（localStorage `gget.write.token`）；
  概览页新增「写入口令」按钮（验证并保存口令）；设置口令后公开站点队伍会同步到服务器
  （`saveTeamState` / `loadTeamState` / 删除队伍不再跳过）。
- **测试**：`tests/test_write_auth.py` 10 项（口令校验、401/200、Bearer、只读计算免鉴权、
  `/api/write-auth`）；全量 Python 234 项通过。


---

## 11. 故障排查与维护

### 11.1 常见问题

| 症状 | 处理 |
|---|---|
| `update` 中途限流终止 | 正常，直接重跑同一命令，续传 |
| `build` 失败已回滚 | 看报错；多为原始 JSON 缺失，先重跑 `fetch` |
| 库被改坏 | `data/backup/` 里最近的快照复制回 `data/db/gundam.db` |
| Web 打开是空库 | 概览页「导入数据库」或「爬取数据」，或 `pipeline.py restore` 从云端恢复 |
| 云端连接被拦截（10013） | 在普通终端运行，或放行防火墙/安全软件后重试同步 |
| 云端连接超时 | 检查网络；`restore_local_db_from_cloud` 单表 180s 硬超时，超时直接杀子进程 |
| 机体/驾驶员模态框打不开、页面报 `API 500`；原作映射空白 | 缺 `unit_pilot` 映射表（老库未跑过构建）。执行 `python scripts/build_unit_pilot.py` 建表并填充；`build_db()` 结尾也会自动调用 |

### 11.2 维护节奏

| 频率 | 做什么 | 命令 |
|---|---|---|
| 每周（或版本更新后） | 增量更新 | `python scripts/pipeline.py update` |
| 每月一次 | 全量刷新 | `python scripts/pipeline.py update --full` |
| 随时 | 手动快照 | `python scripts/pipeline.py backup` |
| 随时 | 看抓取进度 | `python scripts/status.py` |

### 11.3 备份约定

- **本地**：`data/backup/` 滚动保留最近 3 份快照（`KEEP_BACKUPS`，单份约 190 MB）；快照经 **SQLite 在线备份 API** 生成，含未 checkpoint 的 WAL 写入；
- **网盘**：每月把最新快照上传到项目资产（tdrive）`gundam/backup/`，历史快照按 `gundam_YYYYmmdd.db` 命名，保留最近 2 份；
- **云端 Neon**：`update` 完成后可手动同步（Web 概览页「上传本地到服务器」，或 `python scripts/migrate_cloud.py`）。

### 11.4 `update` 命令做了什么

```
快照当前库 → data/backup/gundam_YYYYmmdd_HHMMSS.db（滚动保留最近 3 份）
  → fetch（增量：已存在的详情跳过；--full 则全部重抓）
  → build（INSERT OR REPLACE，手工编辑 unit_edit_log 不受影响）
  → verify（数量与抽样校验）
  → 变更报告（各表行数增减 / 新增机体名单 / 机体·驾驶员数值变更条目）
```

- **build 阶段抛异常会自动用快照回滚**，旧库不会丢；
- fetch 触发站点限流（403/429）会自动终止保护 IP，已完成部分保留，下次运行自动续传。

### 11.5 数据礼貌

- 来源：`https://soshage.com/ggetapi/zh-CN/...`（仅 zh-CN）；
- 保持低频访问，不要调大并发/降低间隔；限流终止是保护机制，别绕过；
- 数据仅供个人研究使用，请注明来源。

### 11.6 子表重复与 NULL 自然键

**现象**：点一次「爬取数据」，`unit_weapon` / `character_skill` / `supporter_skill` 等子表行数翻倍
（实测 `unit_weapon` 9206 行里 4559 组重复，每个武装恰好 2 份）。

**三层叠加成因**：

| 层 | 机制 |
|---|---|
| ① 表约束缺失 | `SCHEMA` 里其实有 `UNIQUE(unit_id, weapon_id)`，但旧版建的本地表没有；`CREATE TABLE IF NOT EXISTS` **不会给已存在的表补约束**，所以旧库一直没这把锁 |
| ② NULL 不参与唯一性 | SQLite 的 `UNIQUE` / `PRIMARY KEY` **对 NULL 完全不生效**（多个 NULL 互不相等） |
| ③ 重建不清空 | `build_db()` 是「建表 → ingest」，各 `ingest_*` 只 `INSERT OR IGNORE`，**从不先清空子表**；约束失效时 `OR IGNORE` 形同虚设 |

**修复（双保险）**：

1. **入库前先删**：`ingest_units` / `ingest_one_unit` / `ingest_one_character` / `ingest_supporters`
   在写入前 `DELETE` 对应子表（单条覆盖只删该实体的）；`supporter_skill` 的 SCHEMA 补上
   `UNIQUE(supporter_id, limit_break_step, skill_type)`；
2. **自然键永不为 NULL**：`_slot_variants` 在槽位两来源皆空时用 `sp_id` → `id` → `-sort` 兜底；
3. **唯一索引兜底**：对既有库补 `uq_unit_weapon` / `uq_character_skill` / `uq_character_ability` /
   `uq_supporter_skill` 四个唯一索引，即使旧表缺约束也能拦住重复。

> **教训**：不要指望用 UNIQUE 防重。真正兜住重复的是「**入库前先 DELETE 再 INSERT**」。
> 排查同类问题时，先跑 `SELECT <自然键>, COUNT(*) FROM <子表> GROUP BY 1 HAVING COUNT(*)>1` 看数量级。

### 11.7 数据库读写一致性（换库 / 并发锁 / 快照）

2026-09-21 的读写专项审计产出，对应 `src/dbutil.py`（见 [4.14](#414-srcdbutilpy--数据库读写工具连接--换库--快照)）：

| 问题 | 风险 | 处理 |
|---|---|---|
| 换库用裸 `os.replace` | Windows 下主库被任何连接占用即 `WinError 5`；**同进程另一线程持有连接也会失败**（不只别的进程）。替换后残留陈旧 `-wal` 还有脏读隐患 | 统一 `dbutil.swap_db_file`：`wal_checkpoint(TRUNCATE)` → 清 `-wal`/`-shm` → `os.replace`，失败给可操作提示 |
| 备份/导出直接复制主库 | 漏掉已提交未 checkpoint 的 WAL 写入 → 快照看似成功但丢最近编辑 | 改走 `backup_db_file`（SQLite 在线备份 API）/ `/api/export` 先备份再下发 |
| 连接未设 `timeout` | 吃默认 5s，爬取长事务与保存并发时抛 `database is locked` | `dbutil` 统一 30s（映射为 `PRAGMA busy_timeout`） |
| 3 处连接未 `close()` | 长期运行句柄泄漏 | 收敛到 `_ro()` / `_rw()` 上下文管理器 |
| `refetch-*-apply` 是写操作却走 GET | 浏览器预取 / 回退缓存可能**重复触发覆盖** | 改为 POST，GET 返回 405 并提示 |

完整回归测试见 `tests/test_dbutil.py`（连接行为 / 换库 / 备份 / 边车清理）与
`tests/test_character_sp.py`（SP 槽位展开 / 自然键非 NULL / 幂等 / 派生列）。

---

## 附录：关键文件快速索引

| 文件 | 行数 | 说明 |
|---|---|---|
| [src/webapp.py](file:///e:/lzf/1_study/gundam/src/webapp.py) | 4658 | Web 服务（最大文件） |
| [src/pairing.py](file:///e:/lzf/1_study/gundam/src/pairing.py) | 1976 | 配对推荐引擎 |
| [src/db.py](file:///e:/lzf/1_study/gundam/src/db.py) | 1271 | JSON → SQLite 入库 |
| [src/cloud.py](file:///e:/lzf/1_study/gundam/src/cloud.py) | 1334 | 云端 PostgreSQL |
| [src/labels.py](file:///e:/lzf/1_study/gundam/src/labels.py) | 470 | 标签与数值解析 |
| [src/fetch.py](file:///e:/lzf/1_study/gundam/src/fetch.py) | ~192 | 抓取编排 |
| [src/damage.py](file:///e:/lzf/1_study/gundam/src/damage.py) | 155 | 伤害计算 |
| [src/maintain.py](file:///e:/lzf/1_study/gundam/src/maintain.py) | ~162 | 维护流程 |
| [src/api.py](file:///e:/lzf/1_study/gundam/src/api.py) | ~135 | HTTP 客户端 |
| [src/verify.py](file:///e:/lzf/1_study/gundam/src/verify.py) | ~90 | 校验 |
| [src/config.py](file:///e:/lzf/1_study/gundam/src/config.py) | ~51 | 配置 |

---

*本文档由代码静态分析生成，最后更新于项目当前状态。如有疑问请参阅 [README.md](file:///e:/lzf/1_study/gundam/README.md) 与 [MAINTENANCE.md](file:///e:/lzf/1_study/gundam/MAINTENANCE.md)。*
