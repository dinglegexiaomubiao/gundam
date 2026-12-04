"""定期维护：数据库快照备份、变更报告、一键更新（update）。

维护流程（手动触发）：
- 日常更新：python scripts/pipeline.py update          （增量：抓新增条目 + 自动刷新属性/标签有变的已有机体）
- 每月全量：python scripts/pipeline.py update --full   （重抓全部详情，刷新 min.json 未覆盖的内容）
- 手动备份：python scripts/pipeline.py backup

增量模式的变更检测见 fetch._stale_unit_ids：用每次重新下载的 /unit/min 与本地详情
比对 stats/tags，命中者强制重抓；武器/能力/技能/SSP 等 min.json 未包含的内容仍需 --full。

update 步骤：快照当前库 -> fetch -> build -> verify -> 新旧库对比报告；
build 阶段抛异常时自动用快照回滚。
"""
from __future__ import annotations

import json
import sqlite3
import time
from contextlib import closing, contextmanager

from . import api, config
from . import dbutil
from .db import build_db
from .fetch import fetch_all
from .labels import RARITY
from .verify import verify

BACKUP_DIR = config.DATA_DIR / "backup"
KEEP_BACKUPS = 3  # 本地滚动保留份数
UPDATE_COMPLETE = 0
UPDATE_FAILED = 1
UPDATE_PARTIAL = 2


class UpdateInProgress(RuntimeError):
    """已有进程正在写入抓取文件或更新数据库。"""

# 参与对比的表（与 verify.py 保持一致）
DIFF_TABLES = [
    "series", "faction", "unit", "unit_weapon", "unit_ability",
    "character", "character_skill", "character_ability",
    "supporter", "supporter_skill",
    "stage", "stage_map_npc", "stage_map_npc_character",
    "story_event", "story_event_boss", "tower_event", "tower_stage",
]


def backup_db() -> "str | None":
    """快照当前数据库到 data/backup/，滚动保留最近 KEEP_BACKUPS 份。返回快照路径。"""
    if not config.DB_PATH.exists():
        print("本地无数据库，跳过快照。")
        return None
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d_%H%M%S") + f"_{time.time_ns() % 1_000_000_000:09d}"
    dest = BACKUP_DIR / f"gundam_{stamp}.db"
    # 用在线备份 API：快照一定包含已提交但尚未 checkpoint 的 WAL 内容，
    # 直接 copy2 主库会漏掉这部分（回滚时表现为「丢最近的编辑」）。
    dbutil.backup_db_file(config.DB_PATH, dest)
    print(f"已快照数据库 -> {dest.name}（{dest.stat().st_size / 1024 / 1024:.1f} MB）")
    prune_backups()
    return str(dest)


def prune_backups() -> None:
    """只保留最近 KEEP_BACKUPS 份快照。"""
    if not BACKUP_DIR.exists():
        return
    backups = sorted(BACKUP_DIR.glob("gundam_*.db"))
    for old in backups[:-KEEP_BACKUPS]:
        old.unlink()
        print(f"清理旧快照 {old.name}")


def rollback(snapshot: str) -> None:
    """用快照覆盖当前数据库（update 失败时调用）。"""
    # 走统一的安全换库：checkpoint + 清边车，避免残留陈旧 WAL 造成脏读。
    dbutil.swap_db_file(snapshot, config.DB_PATH)
    print(f"!! 已回滚数据库到快照 {snapshot}")


def _table_counts(db_path) -> dict[str, int]:
    conn = dbutil.connect_ro(db_path, row_factory=None)
    counts = {}
    for t in DIFF_TABLES:
        try:
            counts[t] = conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
        except sqlite3.OperationalError:
            counts[t] = -1
    conn.close()
    return counts


def _rows(db_path, table: str, cols: str = "*") -> dict:
    conn = dbutil.connect_ro(db_path, row_factory=None)
    try:
        cur = conn.execute(f"SELECT {cols} FROM {table}")
        names = [d[0] for d in cur.description]
        rows = {r[0]: r for r in cur.fetchall()}
    except sqlite3.OperationalError:
        names, rows = [], {}
    conn.close()
    return names, rows


def diff_report(old_db: "str | None", new_db=None) -> None:
    """对比更新前后的数据库，输出变更摘要。"""
    new_db = new_db or config.DB_PATH
    print("\n========== 变更报告 ==========")
    if not old_db or not __import__("pathlib").Path(old_db).exists():
        print("（无更新前快照，跳过对比）")
        return
    old_counts, new_counts = _table_counts(old_db), _table_counts(new_db)
    changed_any = False
    for t in DIFF_TABLES:
        o, n = old_counts.get(t, -1), new_counts.get(t, -1)
        if o != n:
            changed_any = True
            sign = "+" if n > o else ""
            print(f"[{t}] {o} -> {n}（{sign}{n - o}）")

    # 新增机体名单
    _, old_units = _rows(old_db, "unit", "id, name, rarity")
    _, new_units = _rows(new_db, "unit", "id, name, rarity")
    added = sorted(set(new_units) - set(old_units))
    if added:
        changed_any = True
        print(f"\n新增机体 {len(added)} 台：")
        for uid in added[:30]:
            name, rarity = new_units[uid][1], new_units[uid][2]
            print(f"  [{RARITY.get(rarity, rarity)}] {name}（id={uid}）")
        if len(added) > 30:
            print(f"  …等共 {len(added)} 台")

    # 机体/驾驶员行级变更（数值调整）
    for table, label in (("unit", "机体"), ("character", "驾驶员")):
        _, old_rows = _rows(old_db, table)
        _, new_rows = _rows(new_db, table)
        common = set(old_rows) & set(new_rows)
        name_rows = _rows(new_db, table, "id, name")[1]
        changed = [i for i in common if old_rows[i] != new_rows[i]]
        if changed:
            changed_any = True
            print(f"\n{label}数值/内容变更 {len(changed)} 条，例如：")
            for i in sorted(changed)[:10]:
                print(f"  {name_rows.get(i, (None, f'id={i}'))[1]}")
            if len(changed) > 10:
                print(f"  …等共 {len(changed)} 条")

    if not changed_any:
        print("本次更新无数据变化。")


def read_update_status() -> dict:
    try:
        status = json.loads((config.META_DIR / "update_status.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return status if isinstance(status, dict) else {}


def _validate_updated_db() -> None:
    with closing(dbutil.connect_ro(config.DB_PATH)) as conn:
        result = conn.execute("PRAGMA quick_check(1)").fetchone()[0]
        if result != "ok":
            raise ValueError(f"SQLite 完整性检查失败：{result}")
        for table, label in (("unit", "机体"), ("character", "驾驶员"), ("supporter", "支援角色")):
            if conn.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone() is None:
                raise ValueError(f"更新后的{label}数据为空")


@contextmanager
def update_lock():
    """跨进程串行更新。SQLite 在退出或崩溃时释放锁。"""
    config.META_DIR.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(config.META_DIR / "update.lock", timeout=0)) as conn:
        try:
            conn.execute("BEGIN EXCLUSIVE")
        except sqlite3.OperationalError as exc:
            if "locked" not in str(exc):
                raise
            raise UpdateInProgress("另一次资料更新正在进行，请稍后重试。") from exc
        yield


def run_update(full: bool = False, limit: int | None = None, *,
               on_progress=None, prepare_build=None, report: bool = True) -> int:
    """完整更新返回 0，部分入库返回 2，失败返回 1。构建或校验失败时恢复旧库。"""
    with update_lock():
        return _run_update(full, limit, on_progress, prepare_build, report)


def _run_update(full, limit, on_progress, prepare_build, report) -> int:
    snapshot = None
    build_started = False
    stage = "抓取"
    attempted_at = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    status = {"attempted_at": attempted_at, "mode": "full" if full else "incremental",
              "failure_count": 0, "failures": []}
    try:
        print(f"\n>>>> 抓取（{'全量刷新' if full else '增量'}）开始 {attempted_at}")
        failures = fetch_all(limit=limit, refresh=full, on_progress=on_progress)
        status["failure_count"] = sum(len(items) for items in failures.values())
        for kind, items in failures.items():
            for item_id, reason in items[:max(0, 5 - len(status["failures"]))]:
                status["failures"].append(f"{kind}/{item_id}：{reason}")

        stage = "备份及构建"
        snapshot = backup_db()
        restore_edits = prepare_build() if prepare_build else None
        print(f"\n>>>> 构建数据库 {time.strftime('%F %T')}")
        build_started = True
        build_db(on_progress=on_progress)
        if restore_edits:
            restore_edits()

        stage = "校验"
        print(f"\n>>>> 校验 {time.strftime('%F %T')}")
        _validate_updated_db()
        if report:
            verify()

        status["finished_at"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
        if status["failure_count"] or limit:
            status["state"] = "partial"
            status["message"] = (
                f"{status['failure_count']} 个条目抓取失败，已入库可用数据。"
                if status["failure_count"] else f"本次限制抓取 {limit} 条机体详情，已入库可用数据。"
            )
        else:
            status.update(state="complete", message="完整更新成功。")
            with closing(dbutil.connect_rw(config.DB_PATH)) as conn, conn:
                conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                             ("last_complete_update_at", status["finished_at"]))
        stage = "记录更新结果"
        api.atomic_write_json(config.META_DIR / "update_status.json", status)
    except Exception as exc:
        message = f"{stage}失败：{exc}"
        if build_started:
            try:
                if snapshot:
                    rollback(snapshot)
                else:
                    dbutil.checkpoint_and_clear(config.DB_PATH)
                    config.DB_PATH.unlink(missing_ok=True)
            except OSError as rollback_error:
                message += f"；恢复旧库失败：{rollback_error}"
        status.update(state="failed", message=message,
                      finished_at=time.strftime("%Y-%m-%dT%H:%M:%S%z"))
        print(f"!! {message}")
        try:
            api.atomic_write_json(config.META_DIR / "update_status.json", status)
        except OSError as status_error:
            print(f"!! 无法保存更新状态：{status_error}")
        return UPDATE_FAILED

    if report:
        try:
            diff_report(snapshot)
        except (OSError, sqlite3.Error) as exc:
            print(f"!! 生成变更报告失败：{exc}")
    print(status["message"])
    for failure in status["failures"]:
        print(f"  {failure}")
    if status["failure_count"]:
        print("完整失败清单见 data/meta/manifest.json。")
    return UPDATE_PARTIAL if status["state"] == "partial" else UPDATE_COMPLETE
