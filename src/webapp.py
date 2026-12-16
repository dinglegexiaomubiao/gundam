"""本地 Web 查看器：http.server + SQLite 只读查询 + 伤害计算 API。

启动：python scripts/pipeline.py serve --port 8765
页面：http://127.0.0.1:8765
"""
from __future__ import annotations

import hmac
import json
import os
from collections import Counter
from functools import lru_cache
from contextlib import closing
import mimetypes
import sqlite3
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import parse_qs, urlparse
import re

from . import config
from . import dbutil
from .cloud import (
    cloud_diff,
    character_sync_diff,
    character_sync_push,
    last_cloud_error,
    restore_local_db_from_cloud,
    unit_sync_diff,
    unit_sync_push,
    upload_local_db_to_cloud,
)
from .damage import CRITICAL_CORRECTION, CombatantStats, DamageContext, calculate_damage
from . import pairing
from .db import (
    ingest_one_character,
    recompute_character_derived,
)
from .fetch import collect_stage_ids
from .maintain import UPDATE_FAILED, read_update_status, run_update
from .labels import (
    ACQUISITION_ROUTE,
    ATK_UP_RE,
    ATTACK_ATTR,
    ATTACK_ATTR_DEP_LABEL,
    ATTACK_ATTR_STAT,
    ATTACK_ATTR_STATS,
    attack_attr_keys,
    attack_attr_labels,
    attack_attr_value,
    CRIT_DMG_RE,
    CRIT_RATE_RE,
    DEF_STACK_RE,
    DEF_UP_RE,
    DMG_DOWN_RE,
    DMG_UP_RE,
    HP_RECOVER_RE,
    RARITY,
    ROLE_NAMES,
    STAR_LABEL,
    STAR_MULT,
    STAT_ALIAS,
    STAT_COMBO_RE,
    SUPPORTER_SKILL_TYPE,
    ULTIMATE_TAG,
    WA_ID,
    WEAPON_ATTR,
    parse_ability_stat_bonuses,
    parse_weapon_max_level,
    resolve_trait_text,
    split_trait_stages,
    star_value,
    support_label,
)

WEB_DIR = config.PROJECT_ROOT / "web"

# 手动爬取任务状态（仅由概览页「爬取数据」按钮触发，禁止自动爬取）
_crawl_lock = threading.Lock()
_crawl_state: dict = {
    "running": False,
    "step": "",          # fetch | build | done
    "phase": "",         # 当前子阶段中文标签，如「抓取机体」「构建：机体」
    "done": 0,           # 当前阶段已完成数
    "total": 0,          # 当前阶段总数（0 表示无法量化，仅显示进行中）
    "detail": "",        # 明细文本，如「机体 500/1257」
    "steps": [],         # 本次爬取的主要阶段列表（前端用于进度步骤条）
    "step_index": -1,    # 当前处于 steps 中的索引
    "started_at": None,
    "error": None,
}
_sync_lock = threading.Lock()
_sync_state: dict = {
    "running": False,
    "direction": "",
    "step": "",
    "started_at": None,
    "error": None,
}


def _parse_preserve(items) -> tuple[list[int], list[int]]:
    """解析爬取保留列表：'U123' 为机体、'C456' 为驾驶员；纯数字按机体兼容。"""
    unit_ids: list[int] = []
    char_ids: list[int] = []
    for x in items or []:
        s = str(x).strip().upper()
        if s.startswith("C") and s[1:].isdigit():
            char_ids.append(int(s[1:]))
        elif s.startswith("U") and s[1:].isdigit():
            unit_ids.append(int(s[1:]))
        elif s.isdigit():
            unit_ids.append(int(s))
    return unit_ids, char_ids


def _run_crawl_worker(preserve: list | None) -> None:
    try:
        _crawl_state.update({
            "running": True,
            "step": "fetch",
            "phase": "",
            "done": 0,
            "total": 0,
            "detail": "",
            "steps": ["系列与阵营", "机体", "驾驶员", "支援角色", "构建数据库"],
            "step_index": 0,
            "started_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "error": None,
        })

        def prog(phase_label: str, done: int, total: int) -> None:
            """进度回调：更新爬取状态字典（线程安全）。"""
            with _crawl_lock:
                _crawl_state["phase"] = phase_label
                _crawl_state["done"] = done
                _crawl_state["total"] = total
                if total and total > 0:
                    _crawl_state["detail"] = f"{phase_label} {done}/{total}"
                else:
                    _crawl_state["detail"] = f"{phase_label} 进行中…"
                # 依据阶段标签定位主要步骤索引（用于前端步骤条高亮）
                if "构建" in phase_label:
                    _crawl_state["step"] = "build"
                    _crawl_state["step_index"] = 4
                elif phase_label == "系列与阵营":
                    _crawl_state["step_index"] = 0
                elif phase_label == "机体":
                    _crawl_state["step_index"] = 1
                elif phase_label == "驾驶员":
                    _crawl_state["step_index"] = 2
                elif phase_label == "支援角色":
                    _crawl_state["step_index"] = 3

        from .cloud import (
            _character_local,
            _unit_local,
            restore_character_locally,
            restore_unit_locally,
        )

        def prepare_build():
            unit_ids, char_ids = _parse_preserve(preserve)
            unit_snaps = [_unit_local(uid) for uid in unit_ids]
            char_snaps = [_character_local(cid) for cid in char_ids]

            def restore_edits():
                for snap in filter(None, unit_snaps):
                    restore_unit_locally(snap)
                for snap in filter(None, char_snaps):
                    restore_character_locally(snap)

            return restore_edits

        rc = run_update(on_progress=prog, prepare_build=prepare_build, report=False)
        if rc == UPDATE_FAILED:
            status = read_update_status()
            _crawl_state["error"] = (status.get("message") if status.get("state") == "failed" else None) or "数据更新失败，请查看服务日志。"
        _crawl_state["step"] = "done"
    except Exception as exc:  # noqa: BLE001
        _crawl_state["error"] = str(exc)
    finally:
        # 库已重建 → 清掉 pairing 的驾驶员/标签缓存
        pairing.reset_caches()
        _crawl_state["running"] = False


def start_crawl(preserve: list | None = None) -> dict:
    with _crawl_lock:
        if _crawl_state["running"] or _sync_state["running"]:
            return {"ok": False, "message": "爬取已在进行中"}
        unit_ids, char_ids = _parse_preserve(preserve)
        n = len(unit_ids) + len(char_ids)
        _crawl_state.update(running=True, error=None)
        threading.Thread(
            target=_run_crawl_worker, args=(preserve,), daemon=True
        ).start()
        return {
            "ok": True,
            "message": "已开始爬取，完成后自动构建数据库"
            + (f"（保留 {n} 台机体/驾驶员的编辑）" if n else ""),
        }


def crawl_status() -> dict:
    with _crawl_lock:
        return dict(_crawl_state)


def api_crawl_edits() -> list:
    """有本地编辑记录的机体/驾驶员列表（爬取前供用户勾选保留）。"""
    conn = _conn()
    out: list[dict] = []

    def _rows(sql: str):
        try:
            return [dict(r) for r in conn.execute(sql).fetchall()]
        except sqlite3.OperationalError:
            return []

    for r in _rows(
        "SELECT u.id, u.name, COUNT(e.id) AS edits, "
        "MAX(e.edited_at) AS last_edited "
        "FROM unit_edit_log e JOIN unit u ON u.id = e.unit_id "
        "GROUP BY u.id ORDER BY last_edited DESC"
    ):
        out.append({"kind": "unit", "id": r["id"], "name": r["name"],
                    "edits": r["edits"], "last_edited": r["last_edited"]})
    for r in _rows(
        "SELECT c.id, c.name, COUNT(e.id) AS edits, "
        "MAX(e.edited_at) AS last_edited "
        "FROM character_edit_log e JOIN character c ON c.id = e.character_id "
        "GROUP BY c.id ORDER BY last_edited DESC"
    ):
        out.append({"kind": "character", "id": r["id"], "name": r["name"],
                    "edits": r["edits"], "last_edited": r["last_edited"]})
    conn.close()
    out.sort(key=lambda r: r["last_edited"] or "", reverse=True)
    return out


def api_edit_history(limit: int = 500) -> list:
    """本地机体/驾驶员编辑历史详情（合并两类，按时间倒序）。"""
    conn = _conn()
    merged: list[dict] = []

    def _rows(sql: str, args=()):
        try:
            return [dict(r) for r in conn.execute(sql, args).fetchall()]
        except sqlite3.OperationalError:
            return []

    for r in _rows(
        "SELECT e.id, e.unit_id, COALESCE(u.name, '?') AS name, "
        "e.field, e.old_value, e.new_value, e.edited_at, e.source "
        "FROM unit_edit_log e LEFT JOIN unit u ON u.id = e.unit_id "
        "ORDER BY e.edited_at DESC, e.id DESC LIMIT ?",
        (int(limit),),
    ):
        r["kind"] = "机体"
        merged.append(r)
    for r in _rows(
        "SELECT e.id, e.character_id, COALESCE(c.name, '?') AS name, "
        "e.field, e.old_value, e.new_value, e.edited_at, e.source "
        "FROM character_edit_log e LEFT JOIN character c ON c.id = e.character_id "
        "ORDER BY e.edited_at DESC, e.id DESC LIMIT ?",
        (int(limit),),
    ):
        r["kind"] = "驾驶员"
        merged.append(r)
    conn.close()
    merged.sort(key=lambda r: (r["edited_at"] or "", r["id"] or 0), reverse=True)
    return merged[:int(limit)]


def refetch_unit_diff(unit_id: int) -> dict:
    """爬取单个机体最新数据 → 内存库规范化 → 与本地逐字段对比，返回差异列表。

    流程：http_get_json 抓最新 raw → :memory: 库执行 SCHEMA + ingest_one_unit
    规范化 → 读出新行 → 与主库现有行逐字段对比（机体/武器/能力/技能）。
    """
    from . import api
    from .db import SCHEMA, _build_tag_map, ingest_one_unit
    try:
        new_raw = api.http_get_json(f"/unit/{unit_id}")
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"爬取失败：{exc}"}
    src = _conn()
    try:
        tag_map = _build_tag_map()
        series_by_id = {
            r[0]: r[1] for r in src.execute("SELECT id, name FROM series").fetchall()
        }
        # 内存库规范化新数据
        mem = sqlite3.connect(":memory:")
        mem.row_factory = sqlite3.Row
        mem.executescript(SCHEMA)
        try:
            ingest_one_unit(mem, new_raw, tag_map, series_by_id, f"unit/{unit_id}.json")
            nrow = mem.execute("SELECT * FROM unit WHERE id = ?", (unit_id,)).fetchone()
            if not nrow:
                return {"ok": False, "error": "新数据规范化后未生成机体行"}
            nu = dict(nrow)
            n_weapons = [dict(w) for w in mem.execute(
                "SELECT * FROM unit_weapon WHERE unit_id = ? ORDER BY sort", (unit_id,)
            ).fetchall()]
            n_abilities = [dict(a) for a in mem.execute(
                "SELECT * FROM unit_ability WHERE unit_id = ? ORDER BY sort", (unit_id,)
            ).fetchall()]
            n_skill_count = mem.execute(
                "SELECT COUNT(*) FROM unit_skill WHERE unit_id = ?", (unit_id,)
            ).fetchone()[0]
        finally:
            mem.close()
        # 读本地现有数据
        lrow = src.execute("SELECT * FROM unit WHERE id = ?", (unit_id,)).fetchone()
        if not lrow:
            return {"ok": False, "error": "本地不存在该机体"}
        lu = dict(lrow)
        l_weapons = [dict(w) for w in src.execute(
            "SELECT * FROM unit_weapon WHERE unit_id = ? ORDER BY sort", (unit_id,)
        ).fetchall()]
        l_abilities = [dict(a) for a in src.execute(
            "SELECT * FROM unit_ability WHERE unit_id = ? ORDER BY sort", (unit_id,)
        ).fetchall()]
        l_skill_count = src.execute(
            "SELECT COUNT(*) FROM unit_skill WHERE unit_id = ?", (unit_id,)
        ).fetchone()[0]
    finally:
        src.close()

    diff: list[dict] = []
    skip_u = {"id", "raw_path"}
    for k, v in nu.items():
        if k in skip_u:
            continue
        cv = lu.get(k)
        if str(cv) != str(v):
            diff.append({"section": "机体", "field": k, "old": cv, "new": v})
    # 武器（按 weapon_id 配对）
    cw = {w.get("weapon_id"): w for w in l_weapons}
    nw = {w.get("weapon_id"): w for w in n_weapons}
    # 跳过 ingest 不写入的列（这些列由编辑/其他来源填充，对比会产生假差异）
    skip_w = {"id", "unit_id", "sort", "raw_path", "weapon_attrs",
              "power_lv9", "en_lv9", "hit_lv9", "crit_lv9"}
    for wid, w in nw.items():
        old = cw.get(wid)
        if old is None:
            diff.append({"section": "武器", "field": w.get("name") or wid,
                         "old": "本地缺失", "new": "新增"})
            continue
        for k, v in w.items():
            if k in skip_w:
                continue
            if str(old.get(k)) != str(v):
                diff.append({"section": "武器", "field": f"{w.get('name')}·{k}",
                             "old": old.get(k), "new": v})
    for wid in set(cw) - set(nw):
        diff.append({"section": "武器", "field": cw[wid].get("name") or wid,
                     "old": "本地存在", "new": "已移除"})
    # 能力（按 ability_id 配对）
    ca = {a.get("ability_id"): a for a in l_abilities}
    na = {a.get("ability_id"): a for a in n_abilities}
    skip_a = {"id", "unit_id", "sort"}
    for aid, a in na.items():
        old = ca.get(aid)
        if old is None:
            diff.append({"section": "能力", "field": a.get("name") or aid,
                         "old": "本地缺失", "new": "新增"})
            continue
        for k, v in a.items():
            if k in skip_a:
                continue
            if str(old.get(k)) != str(v):
                diff.append({"section": "能力", "field": f"{a.get('name')}·{k}",
                             "old": old.get(k), "new": v})
    for aid in set(ca) - set(na):
        diff.append({"section": "能力", "field": ca[aid].get("name") or aid,
                     "old": "本地存在", "new": "已移除"})
    # 技能（数量对比）
    if l_skill_count != n_skill_count:
        diff.append({"section": "技能", "field": "数量",
                     "old": l_skill_count, "new": n_skill_count})
    return {"ok": True, "name": nu.get("name"), "identical": not diff, "diff": diff}


def refetch_unit_apply(unit_id: int) -> dict:
    """重新爬取单个机体并以网页数据覆盖本地（保存 raw + 删旧子表 + 单条 ingest）。"""
    from . import api
    from .db import _build_tag_map, ingest_one_unit
    try:
        new_raw = api.http_get_json(f"/unit/{unit_id}")
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"爬取失败：{exc}"}
    # 保存 raw JSON（覆盖本地 raw 文件）
    api.atomic_write_json(config.RAW_DIR / "unit" / f"{unit_id}.json", new_raw)
    # 主库覆盖：先删旧子表行，再单条 ingest（主表 INSERT OR REPLACE，子表重插）
    conn = _write_conn()
    try:
        conn.execute("DELETE FROM unit_weapon WHERE unit_id = ?", (unit_id,))
        conn.execute("DELETE FROM unit_ability WHERE unit_id = ?", (unit_id,))
        conn.execute("DELETE FROM unit_skill WHERE unit_id = ?", (unit_id,))
        tag_map = _build_tag_map()
        series_by_id = {
            r[0]: r[1] for r in conn.execute("SELECT id, name FROM series").fetchall()
        }
        ingest_one_unit(conn, new_raw, tag_map, series_by_id, f"unit/{unit_id}.json")
        conn.commit()
    except Exception as exc:  # noqa: BLE001
        conn.rollback()
        conn.close()
        return {"ok": False, "error": f"覆盖失败：{exc}"}
    conn.close()
    return {"ok": True, "message": f"已用网页数据覆盖机体 {unit_id}",
            "name": new_raw.get("name")}


def _fetch_character_list():
    """重取整表驾驶员列表原始数据。"""
    from . import api

    try:
        return api.http_get_json("/character", {"order_by": "rarity:desc"}), None
    except Exception as exc:  # noqa: BLE001
        return None, f"爬取失败：{exc}"


def _find_character_entry(chars, char_id: int):
    for c in chars or []:
        try:
            if int(c.get("id")) == char_id:
                return c
        except (TypeError, ValueError):
            continue
    return None


def refetch_character_diff(char_id: int) -> dict:
    """重取单驾驶员最新数据 → 内存库规范化 → 与本地逐字段对比。"""
    from .db import SCHEMA, _build_tag_map, ingest_one_character

    chars, err = _fetch_character_list()
    if err:
        return {"ok": False, "error": err}
    new_raw = _find_character_entry(chars, char_id)
    if not new_raw:
        return {"ok": False, "error": "新数据中未找到该驾驶员"}
    src = _conn()
    try:
        tag_map = _build_tag_map()
        mem = sqlite3.connect(":memory:")
        mem.row_factory = sqlite3.Row
        mem.executescript(SCHEMA)
        try:
            series_by_id = {}
            ingest_one_character(mem, new_raw, tag_map, series_by_id,
                                 "character.json")
            nrow = mem.execute(
                "SELECT * FROM character WHERE id = ?", (char_id,)
            ).fetchone()
            if not nrow:
                return {"ok": False, "error": "新数据规范化后未生成驾驶员行"}
            nc = dict(nrow)
            n_skills = [dict(s) for s in mem.execute(
                "SELECT * FROM character_skill WHERE character_id = ? ORDER BY sort",
                (char_id,)).fetchall()]
            n_abilities = [dict(a) for a in mem.execute(
                "SELECT * FROM character_ability WHERE character_id = ? ORDER BY sort",
                (char_id,)).fetchall()]
        finally:
            mem.close()
        lrow = src.execute(
            "SELECT * FROM character WHERE id = ?", (char_id,)
        ).fetchone()
        if not lrow:
            return {"ok": False, "error": "本地不存在该驾驶员"}
        lc = dict(lrow)
        l_skills = [dict(s) for s in src.execute(
            "SELECT * FROM character_skill WHERE character_id = ? ORDER BY sort",
            (char_id,)).fetchall()]
        l_abilities = [dict(a) for a in src.execute(
            "SELECT * FROM character_ability WHERE character_id = ? ORDER BY sort",
            (char_id,)).fetchall()]
    finally:
        src.close()

    diff: list[dict] = []
    skip_c = {"id", "raw_path"}
    for k, v in nc.items():
        if k in skip_c:
            continue
        cv = lc.get(k)
        if str(cv) != str(v):
            diff.append({"section": "驾驶员", "field": k, "old": cv, "new": v})
    # 技能 / 能力按 id 配对
    def keyed(items, key):
        out = {}
        for i, it in enumerate(items):
            k = it.get(key)
            out[k if k not in (None, "") else f"#new{i}"] = it
        return out

    for section, key, n_list, l_list in (
        ("技能", "character_skill_id", n_skills, l_skills),
        ("能力", "ability_id", n_abilities, l_abilities),
    ):
        nm, lm = keyed(n_list, key), keyed(l_list, key)
        skip = {"id", "character_id", "sort"}
        for k in sorted(set(nm) | set(lm), key=lambda x: str(x)):
            nrow, lrow = nm.get(k), lm.get(k)
            label = (nrow or lrow).get("name") or k
            if nrow is None:
                diff.append({"section": section, "field": f"{label}",
                             "old": "本地存在", "new": "已移除"})
                continue
            if lrow is None:
                diff.append({"section": section, "field": f"{label}",
                             "old": "本地缺失", "new": "新增"})
                continue
            for f in nrow:
                if f in skip:
                    continue
                if str(lrow.get(f)) != str(nrow[f]):
                    diff.append({"section": section,
                                 "field": f"{label}·{f}",
                                 "old": lrow.get(f), "new": nrow[f]})
    return {"ok": True, "name": nc.get("name"),
            "identical": not diff, "diff": diff}


def refetch_character_apply(char_id: int) -> dict:
    """重新爬取单驾驶员并以网页数据覆盖本地。"""
    from . import api as _api
    from .db import _build_tag_map, ingest_one_character

    chars, err = _fetch_character_list()
    if err:
        return {"ok": False, "error": err}
    new_raw = _find_character_entry(chars, char_id)
    if not new_raw:
        return {"ok": False, "error": "新数据中未找到该驾驶员"}
    # 保存整表 raw JSON（覆盖本地 character.json，与 fetch_characters 一致）
    _api.atomic_write_json(config.RAW_DIR / "character.json", chars or [])
    conn = _write_conn()
    try:
        conn.execute("DELETE FROM character_skill WHERE character_id = ?", (char_id,))
        conn.execute("DELETE FROM character_ability WHERE character_id = ?", (char_id,))
        conn.execute("DELETE FROM character WHERE id = ?", (char_id,))
        tag_map = _build_tag_map()
        series_by_id = {
            r[0]: r[1] for r in conn.execute("SELECT id, name FROM series").fetchall()
        }
        ingest_one_character(conn, new_raw, tag_map, series_by_id, "character.json")
        conn.commit()
    except Exception as exc:  # noqa: BLE001
        conn.rollback()
        conn.close()
        return {"ok": False, "error": f"覆盖失败：{exc}"}
    conn.close()
    return {"ok": True, "message": f"已用网页数据覆盖驾驶员 {char_id}",
            "name": new_raw.get("name")}


def _run_sync_worker(direction: str) -> None:
    try:
        _sync_state.update({
            "running": True,
            "direction": direction,
            "step": "working",
            "started_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "error": None,
        })
        if direction == "upload":
            res = upload_local_db_to_cloud()
            if not res.get("ok"):
                _sync_state["error"] = res.get("message", "上传失败")
        else:
            if not restore_local_db_from_cloud():
                _sync_state["error"] = (
                    last_cloud_error or "同步失败（云端不可用或未配置 NEON_DB_URL）"
                )
        _sync_state["step"] = "done"
    except Exception as exc:  # noqa: BLE001
        _sync_state["error"] = str(exc)
    finally:
        # 同步可能整库替换（download 方向）→ 清缓存
        pairing.reset_caches()
        _sync_state["running"] = False


def start_sync(direction: str) -> dict:
    if direction not in ("upload", "download"):
        return {"ok": False, "message": "无效的同步方向"}
    with _sync_lock:
        if _sync_state["running"] or _crawl_state["running"]:
            return {"ok": False, "message": "已有任务在进行中"}
        threading.Thread(
            target=_run_sync_worker, args=(direction,), daemon=True
        ).start()
        label = "上传本地到服务器" if direction == "upload" else "服务器同步到本地"
        return {"ok": True, "message": f"已开始同步（{label}）"}


def sync_status() -> dict:
    with _sync_lock:
        return dict(_sync_state)

UNIT_STAR_STATS = ("hp", "en", "attack", "defense", "mobility")
CHAR_STAR_STATS = ("ranged", "melee", "defense", "reaction", "awaken")
CHAR_LEVEL_CAPS = {5: 100, 4: 90, 3: 80, 2: 70, 1: 60}
UNIT_LEVEL_CAPS = {5: 100, 4: 90, 3: 80, 2: 70, 1: 60}


def _parse_ability_effects(d: str) -> list[dict]:
    """从能力描述提取可应用的效果：增伤/减伤/攻击/防御百分比。

    正则来自 labels（与 pairing 算分共用同一套口径）。
    """
    effs: list[dict] = []
    m = DMG_UP_RE.search(d)
    if m:
        effs.append({"kind": "dmg_up", "pct": int(m.group(1))})
    m = DMG_DOWN_RE.search(d)
    if m:
        effs.append({"kind": "dmg_down", "pct": int(m.group(1))})
    m = DEF_UP_RE.search(d)
    if m:
        effs.append({"kind": "def_pct", "pct": int(m.group(1))})
    m = ATK_UP_RE.search(d)
    if m:
        effs.append({"kind": "atk_pct", "pct": int(m.group(1))})
    m = DEF_STACK_RE.search(d)
    if m:
        effs.append({
            "kind": "def_stack", "pct": int(m.group(1)), "max": int(m.group(2)),
        })
    m = HP_RECOVER_RE.search(d)
    if m:
        effs.append({
            "kind": "hp_recover", "threshold": int(m.group(1)), "pct": int(m.group(2)),
        })
    m = CRIT_DMG_RE.search(d)
    if m:
        effs.append({"kind": "crit_dmg", "pct": int(m.group(1))})
    m = CRIT_RATE_RE.search(d)
    if m:
        effs.append({"kind": "crit_rate", "pct": int(m.group(1))})
    m = STAT_COMBO_RE.search(d)
    if m:
        pct = int(m.group(2))
        for name in STAT_ALIAS:
            if name in m.group(1):
                effs.append({
                    "kind": "stat_pct", "stat": STAT_ALIAS[name], "pct": pct,
                })
    return effs


def _conn() -> sqlite3.Connection:
    """只读连接（统一 timeout，见 dbutil）。"""
    return dbutil.connect_ro(config.DB_PATH)


def _write_conn() -> sqlite3.Connection:
    """可写连接（编辑保存等写操作使用，WAL 模式避免读写锁）。"""
    return dbutil.connect_rw(config.DB_PATH)


@contextmanager
def _ro():
    """只读连接上下文：自动 close，避免漏关。"""
    conn = _conn()
    try:
        yield conn
    finally:
        conn.close()


@contextmanager
def _rw():
    """可写连接上下文：异常自动 rollback，退出自动 close。"""
    conn = _write_conn()
    try:
        yield conn
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _one(conn, sql, args=()):
    row = conn.execute(sql, args).fetchone()
    return dict(row) if row else None


def _all(conn, sql, args=()):
    return [dict(r) for r in conn.execute(sql, args).fetchall()]


def _json_list(raw):
    try:
        v = json.loads(raw or "[]")
        return v if isinstance(v, list) else []
    except (TypeError, json.JSONDecodeError):
        return []


def _trait_descs(traits_raw: str) -> list[str]:
    """从 traits JSON 中提取非空效果描述（traits[].desc 为完整效果文本）。"""
    out = []
    for t in _json_list(traits_raw):
        d = (t.get("desc") or "").strip()
        if d:
            out.append(d)
    return out


def _trait_effects(traits_raw: str, tag_by_id: dict, series_by_id: dict, unit_by_id: dict):
    """解析能力 traits：占位符替换 + 收集实际条件实体（标签/系列/类型/机体）。"""
    effects: list[str] = []
    entities: list[dict] = []
    seen: set[tuple] = set()
    for t in _json_list(traits_raw):
        d = (t.get("desc") or "").strip()
        if not d:
            continue
        resolved, ents = resolve_trait_text(
            d, t.get("active_condition"), tag_by_id, series_by_id, unit_by_id
        )
        effects.append(resolved)
        for ent in ents:
            key = (ent["kind"], ent.get("id"), ent["name"])
            if key not in seen:
                seen.add(key)
                entities.append(ent)
        cond = t.get("active_condition") or {}
        ser_ids = [
            int(x) for x in str(cond.get("unit_series") or "").split(",")
            if x.strip().isdigit()
        ]
        s_obj = cond.get("series")
        if isinstance(s_obj, dict) and s_obj.get("id"):
            sid = int(s_obj["id"])
            if sid not in ser_ids:
                ser_ids.append(sid)
        tag_names = [
            tag_by_id[int(tid)] for tid in str(cond.get("unit_tags") or "").split(",")
            if tid.strip().isdigit() and int(tid) in tag_by_id
        ]
        combo_mode = None
        if ser_ids and tag_names:
            combo_mode = "and"
        elif len(ser_ids) >= 2 or len(tag_names) >= 2:
            combo_mode = "or"
        if combo_mode:
            key = ("combo", tuple(ser_ids), tuple(tag_names))
            if key not in seen:
                seen.add(key)
                entities.append({
                    "kind": "combo",
                    "name": "词条对象",
                    "series": ser_ids,
                    "tags": tag_names,
                    "mode": combo_mode,
                })
    return effects, entities


def _json_dict(raw):
    try:
        v = json.loads(raw or "{}")
        return v if isinstance(v, dict) else {}
    except (TypeError, json.JSONDecodeError):
        return {}


def _apply_char_forms(row: dict, bonuses: dict, conditionals: list[dict]):
    """按驾驶员默认形态（稀有度等级上限）与 SP 形态（满级 100）计算属性。"""
    keys = CHAR_STAR_STATS
    cap = CHAR_LEVEL_CAPS.get(row.get("rarity"), 60)
    has_sp = (row.get("rarity") or 5) < 5

    def build(lv1_prefix, max_prefix, level_cap):
        form = {"level_cap": level_cap, "stats": {}}
        for key in keys:
            lv1 = row.get(lv1_prefix + key) or 0
            mx = row.get(max_prefix + key) or 0
            pct = bonuses.get(key, 0)
            v1, b1 = star_value(lv1, pct, 0)
            vm, bm = star_value(mx, pct, 0)
            form["stats"][key] = {"lv1": v1, "lv1_bonus": b1, "max": vm, "max_bonus": bm}
        return form

    forms = {
        "default": build("", "max_", cap),
    }
    if has_sp:
        forms["sp"] = build("sp_", "sp_max_", 100)

    cond_items = []
    for item in conditionals:
        key = item.get("stat")
        total_pct = bonuses.get(key, 0) + item.get("pct", 0)
        item = dict(item)
        item["values"] = {}
        for form_key, form in forms.items():
            lv1 = row.get(("sp_" if form_key == "sp" else "") + key) or 0
            mx = row.get(("sp_max_" if form_key == "sp" else "max_") + key) or 0
            item["values"][form_key] = {
                "lv1": lv1 * (100 + total_pct) // 100,
                "max": mx * (100 + total_pct) // 100,
            }
        cond_items.append(item)
    return forms, cond_items, cap, has_sp


def _apply_unit_forms(row: dict, bonuses: dict, conditionals: list[dict]):
    """机体形态：默认（稀有度等级上限）/ SP / SSP（均叠加 0~3 星）。

    SSP 属性 = SP 属性 + ssp_config.stats 增量（ssp_* 字段存的是增量，不是绝对值）。
    """
    keys = UNIT_STAR_STATS
    cap = UNIT_LEVEL_CAPS.get(row.get("rarity"), 60)
    has_sp = (row.get("rarity") or 5) < 5
    has_ssp = has_sp

    def build(lv1_prefix, max_prefix, level_cap):
        stars = []
        for star in range(4):
            stats = {}
            for key in keys:
                lv1 = row.get(lv1_prefix + key) or 0
                mx = row.get(max_prefix + key) or 0
                pct = bonuses.get(key, 0)
                v1, b1 = star_value(lv1, pct, star)
                vm, bm = star_value(mx, pct, star)
                stats[key] = {"lv1": v1, "lv1_bonus": b1, "max": vm, "max_bonus": bm}
            stars.append({
                "star": star,
                "label": STAR_LABEL[star],
                "stats": stats,
            })
        return {
            "level_cap": level_cap,
            "stars": stars,
            "movement": (
                row.get(lv1_prefix + "movement") or 0,
                row.get(max_prefix + "movement") or 0,
            ),
        }

    # SSP 形态：SP 基础值 + SSP 增量
    def build_ssp(level_cap):
        stars = []
        for star in range(4):
            stats = {}
            for key in keys:
                lv1 = (row.get("sp_" + key) or 0) + (row.get("ssp_" + key) or 0)
                mx = (row.get("sp_max_" + key) or 0) + (row.get("ssp_max_" + key) or 0)
                pct = bonuses.get(key, 0)
                v1, b1 = star_value(lv1, pct, star)
                vm, bm = star_value(mx, pct, star)
                stats[key] = {"lv1": v1, "lv1_bonus": b1, "max": vm, "max_bonus": bm}
            stars.append({
                "star": star,
                "label": STAR_LABEL[star],
                "stats": stats,
            })
        return {
            "level_cap": level_cap,
            "stars": stars,
            "movement": (
                (row.get("sp_movement") or 0) + (row.get("ssp_movement") or 0),
                (row.get("sp_max_movement") or 0) + (row.get("ssp_max_movement") or 0),
            ),
        }

    forms = {"default": build("", "max_", cap)}
    if has_sp:
        forms["sp"] = build("sp_", "sp_max_", 100)
    if has_ssp:
        forms["ssp"] = build_ssp(100)
        ssp_present = any(
            (row.get(f"ssp_{key}") or 0) or (row.get(f"ssp_max_{key}") or 0)
            for key in keys
        )
        if not ssp_present:
            forms["ssp"]["fallback"] = True

    cond_items = []
    for item in conditionals:
        key = item.get("stat")
        total_pct = bonuses.get(key, 0) + item.get("pct", 0)
        item = dict(item)
        item["forms"] = {}
        for form_key, lv1_prefix, max_prefix in (
            ("default", "", "max_"),
            ("sp", "sp_", "sp_max_"),
        ):
            if form_key not in forms:
                continue
            lv1 = row.get(lv1_prefix + key) or 0
            mx = row.get(max_prefix + key) or 0
            item["forms"][form_key] = {}
            for star in range(4):
                num, den = STAR_MULT[star]
                sb1 = lv1 * num // den
                sbm = mx * num // den
                item["forms"][form_key][star] = {
                    "lv1": sb1 * (100 + total_pct) // 100,
                    "max": sbm * (100 + total_pct) // 100,
                }
        # SSP: SP + SSP 增量
        if "ssp" in forms:
            lv1 = (row.get("sp_" + key) or 0) + (row.get("ssp_" + key) or 0)
            mx = (row.get("sp_max_" + key) or 0) + (row.get("ssp_max_" + key) or 0)
            item["forms"]["ssp"] = {}
            for star in range(4):
                num, den = STAR_MULT[star]
                sb1 = lv1 * num // den
                sbm = mx * num // den
                item["forms"]["ssp"][star] = {
                    "lv1": sb1 * (100 + total_pct) // 100,
                    "max": sbm * (100 + total_pct) // 100,
                }
        cond_items.append(item)
    return forms, cond_items, cap, has_sp, has_ssp


def _recalc_conditional_forms(row: dict, cond_items: list[dict], bonuses: dict) -> list[dict]:
    """重新计算条件加成的 forms 数值（含 SSP 新增条件）。

    必须传入 bonuses（无条件加成），因为 total_pct = 无条件加成 + 条件加成。
    SSP 条件加成 = SP基础值 + SSP增量 作为基数，再叠加条件加成%。
    """
    for item in cond_items:
        key = item.get("stat")
        cond_pct = item.get("pct", 0)
        total_pct = bonuses.get(key, 0) + cond_pct
        item["forms"] = {}
        for form_key in ("default", "sp", "ssp"):
            if form_key == "default":
                lv1 = row.get(key) or 0
                mx = row.get("max_" + key) or 0
            elif form_key == "sp":
                lv1 = row.get("sp_" + key) or 0
                mx = row.get("sp_max_" + key) or 0
            else:  # ssp
                lv1 = (row.get("sp_" + key) or 0) + (row.get("ssp_" + key) or 0)
                mx = (row.get("sp_max_" + key) or 0) + (row.get("ssp_max_" + key) or 0)
            item["forms"][form_key] = {}
            for star in range(4):
                num, den = STAR_MULT[star]
                sb1 = lv1 * num // den
                sbm = mx * num // den
                item["forms"][form_key][star] = {
                    "lv1": sb1 * (100 + total_pct) // 100,
                    "max": sbm * (100 + total_pct) // 100,
                }
    return cond_items


def _calc_all_conditions_met(row: dict) -> dict | None:
    """计算「全部条件达成」时的合计加成（按 stat 分组求和，排除互斥条件）。

    返回 {stat: pct} 或 None（无条件加成时）。
    """
    conds = row.get("conditional_bonuses") or []
    if not conds:
        return None

    # 按 stat 分组
    by_stat: dict[str, list[dict]] = {}
    for c in conds:
        stat = c.get("stat")
        if stat:
            by_stat.setdefault(stat, []).append(c)

    result: dict[str, int] = {}
    for stat, items in by_stat.items():
        # 检查同 stat 条件之间是否互斥
        # 两个 HP 条件互斥的条件：两者都有 HP 约束，且范围不重叠
        all_compatible = True
        for i in range(len(items)):
            for j in range(i + 1, len(items)):
                a, b = items[i], items[j]
                if _hp_conditions_mutually_exclusive(a, b):
                    all_compatible = False
                    break
            if not all_compatible:
                break
        if all_compatible:
            result[stat] = sum(c.get("pct", 0) for c in items)
        else:
            # 取最大的单个条件加成
            result[stat] = max(c.get("pct", 0) for c in items)
    return result if result else None


def _hp_conditions_mutually_exclusive(a: dict, b: dict) -> bool:
    """判断两个条件加成在 HP 范围上是否互斥。"""
    a_hp = a.get("has_hp_cond", False)
    b_hp = b.get("has_hp_cond", False)
    if not a_hp or not b_hp:
        return False  # 非HP条件不互斥
    a_gte = a.get("hp_gte", 0)
    a_lte = a.get("hp_lte", 0)
    b_gte = b.get("hp_gte", 0)
    b_lte = b.get("hp_lte", 0)
    # a 的下界 > b 的上界 或 b 的下界 > a 的上界
    a_upper = a_lte if a_lte > 0 else 100
    b_upper = b_lte if b_lte > 0 else 100
    if a_gte > b_upper:
        return True
    if b_gte > a_upper:
        return True
    return False


def _raw_weapon_to_row(unit_id: int, wep_raw: dict, sort: int = 0) -> dict:
    """把 raw JSON 中的 weapon 对象转换成 unit_weapon 查询出来的 dict 格式（字段对齐）。"""
    ws = wep_raw.get("weapon_status") or {}
    top = parse_weapon_max_level(ws)
    return {
        "unit_id": unit_id,
        "weapon_id": wep_raw.get("id") or ws.get("id"),
        "sort": sort,
        "name": wep_raw.get("name"),
        "type": wep_raw.get("type"),
        "work_type": wep_raw.get("work_type"),
        "attack_attr": wep_raw.get("attack_attr"),
        "weapon_attr": wep_raw.get("weapon_attr"),
        "weapon_capability": wep_raw.get("weapon_capability"),
        "weapon_effect": wep_raw.get("weapon_effect"),
        "weapon_level_up_material": wep_raw.get("weapon_level_up_material"),
        "range_min": ws.get("range_min"),
        "range_max": ws.get("range_max"),
        "power": ws.get("power"),
        "en": ws.get("en"),
        "hit_rate": ws.get("hit_rate"),
        "critical_rate": ws.get("critical_rate"),
        "power_lv5": top["power"] if top["level"] >= 5 else None,
        "en_lv5": top["en"] if top["level"] >= 5 else None,
        "hit_lv5": top["hit"] if top["level"] >= 5 else None,
        "crit_lv5": top["crit"] if top["level"] >= 5 else None,
        "power_lv9": top["power"] if top["level"] >= 9 else None,
        "en_lv9": top["en"] if top["level"] >= 9 else None,
        "hit_lv9": top["hit"] if top["level"] >= 9 else None,
        "crit_lv9": top["crit"] if top["level"] >= 9 else None,
        "weapon_attrs": None,
        "weapon_max_level": top["level"],
        "map_weapon_range": ws.get("map_weapon_effect_range"),
        "map_weapon_desc": ws.get("map_weapon_desc"),
        "map_weapon_trait": ws.get("map_weapon_trait"),
        "map_weapon_can_use_after_move": ws.get("map_weapon_can_use_after_move"),
        "is_full_animation": wep_raw.get("is_full_animation"),
        "weapon_effects": top["effects"],
    }


def _raw_ability_to_row(unit_id: int, ab_raw: dict, sort: int = 0) -> dict:
    """把 raw JSON 中的 ability 对象转换成 unit_ability 查询出来的格式。"""
    detail = ab_raw.get("detail") or {}
    traits = [t.get("trait") or t for t in ab_raw.get("traits") or []]
    return {
        "unit_id": unit_id,
        "ability_id": ab_raw.get("id"),
        "sort": sort,
        "name": (detail.get("name") or ab_raw.get("name") or ""),
        "desc": detail.get("desc"),
        "ability_type": ab_raw.get("ability_type"),
        "buff_debuff": detail.get("buff_debuff"),
        "is_stackable": detail.get("is_stackable"),
        "stack_limit": detail.get("stack_limit"),
        "traits": json.dumps(traits, ensure_ascii=False),
    }


def _build_unit_form_content(
    u: dict,
    default_weapons: list[dict],
    default_abilities: list[dict],
    default_terrain: dict,
) -> dict:
    """根据 raw_path 读取原始 JSON，构建按形态分组的 weapons / abilities / terrain。

    返回: { 'default': {...}, 'sp': {...}, 'ssp': {...} }，每个形态包含 weapons, abilities, terrain
    """
    has_ssp = (u.get("rarity") or 5) < 5

    # --- 先从 raw JSON 中识别 SSP 专属武器 id / 替换 id 集合，用于后续过滤 default 形态 ---
    ssp_only_ids: set[int] = set()
    raw_rel = u.get("raw_path")
    raw_obj = None
    try:
        if raw_rel and has_ssp:
            with open(config.RAW_DIR / raw_rel, encoding="utf-8") as fh:
                raw_obj = json.load(fh)
    except (OSError, json.JSONDecodeError):
        raw_obj = None

    if raw_obj and has_ssp:
        sc = raw_obj.get("ssp_config") or {}
        # 从 cores 的 weapon_change 中收集 after_weapon_id
        for core in sc.get("cores") or []:
            for rel in core.get("releases") or []:
                if rel.get("release_function_type_index") == 5:
                    wc = rel.get("weapon_change") or {}
                    after = wc.get("after_weapon_id") or 0
                    if after:
                        ssp_only_ids.add(int(after))
        # 从顶层 ssp_weapon 列表收集
        for sw in raw_obj.get("ssp_weapon") or []:
            wid = sw.get("weapon_id") or 0
            if wid:
                ssp_only_ids.add(int(wid))

    # 从 unit_weapon 中再补：名字以「 SSP」结尾且 id 末两位 >=90 的视为 SSP 专属（兜底 heuristic）
    for w in default_weapons:
        wname = (w.get("name") or "").strip()
        wid = w.get("weapon_id") or 0
        if wid and (wname.endswith("SSP") or wname.endswith("ssp")):
            try:
                if int(wid) % 100 >= 90:
                    ssp_only_ids.add(int(wid))
            except (TypeError, ValueError):
                pass

    # default/sp 形态移除 SSP 专属武器
    filtered_wp = [
        w for w in default_weapons
        if int(w.get("weapon_id") or 0) not in ssp_only_ids
    ]

    # SP 形态：武器/能力/地形和默认形态完全一致，仅属性不同（属性已由 forms 处理）
    result = {
        "default": {
            "weapons": filtered_wp,
            "abilities": default_abilities,
            "terrain": default_terrain,
        },
        "sp": {
            "weapons": filtered_wp,
            "abilities": default_abilities,
            "terrain": default_terrain,
        },
        "ssp": None,
    }
    if not has_ssp:
        return result

    ssp_weapons = [dict(w) for w in filtered_wp]
    ssp_abilities = list(default_abilities)
    ssp_terrain = _json_dict(u.get("ssp_terrain")) or dict(default_terrain)

    if raw_obj:
        sc = raw_obj.get("ssp_config") or {}

        # --- 收集 weapon_enhance (type=1) 和 weapon_effect (type=7) ---
        # weapon_enhance_type_index: 1=power, 2=en, 3=hit_rate, 4=range_max, 5=critical_rate
        enhances: dict[int, list[tuple[int, int]]] = {}
        effects_map: dict[int, list[dict]] = {}
        for core in sc.get("cores") or []:
            for rel in core.get("releases") or []:
                t = rel.get("release_function_type_index")
                if t == 1:
                    we = rel.get("weapon_enhance") or {}
                    tid = we.get("target_weapon_id") or 0
                    if tid:
                        enhances.setdefault(int(tid), []).append((
                            we.get("weapon_enhance_type_index") or 0,
                            we.get("effect_value") or 0,
                        ))
                elif t == 7:
                    wfe = rel.get("weapon_effect") or {}
                    tid = wfe.get("target_weapon_id") or 0
                    wt = wfe.get("weapon_trait") or {}
                    if tid and wt:
                        effects_map.setdefault(int(tid), []).append({
                            "slot": None,
                            "name": wt.get("name") or "",
                            "desc": wt.get("desc") or "",
                        })

        # --- 武器变更 (type=5): 新增/替换武器 ---
        for core in sc.get("cores") or []:
            for rel in core.get("releases") or []:
                if rel.get("release_function_type_index") == 5:
                    wc = rel.get("weapon_change") or {}
                    before = wc.get("before_weapon_id") or 0
                    after = wc.get("after_weapon_id") or 0
                    wep = wc.get("weapon")
                    if after and wep:
                        sort_val = (rel.get("sort_order") or 0) + len(default_weapons)
                        row = _raw_weapon_to_row(u["id"], wep, sort_val)
                        # before 非 0 → 替换：移除原武器
                        if before:
                            ssp_weapons = [
                                w for w in ssp_weapons
                                if (w.get("weapon_id") or 0) != before
                            ]
                        # 移除同 id 旧记录（避免重复）
                        ssp_weapons = [
                            w for w in ssp_weapons
                            if (w.get("weapon_id") or 0) != after
                        ]
                        ssp_weapons.append(row)

        # --- 补充 ssp_weapon 列表引用 ---
        for sw in raw_obj.get("ssp_weapon") or []:
            wid = sw.get("weapon_id") or 0
            if wid and not any((w.get("weapon_id") or 0) == wid for w in ssp_weapons):
                hit = next(
                    (w for w in default_weapons if (w.get("weapon_id") or 0) == wid),
                    None,
                )
                if hit:
                    ssp_weapons.append(dict(hit))

        # --- 应用 weapon_enhance 到 SSP 武器 ---
        # effect_value 加到满级数值字段（power_lv9/power_lv5），若都不存在则加到基础 power
        for w in ssp_weapons:
            wid = int(w.get("weapon_id") or 0)
            if wid not in enhances:
                continue
            for type_idx, val in enhances[wid]:
                if type_idx == 1:  # power
                    if w.get("power_lv9") is not None:
                        w["power_lv9"] = (w.get("power_lv9") or 0) + val
                    elif w.get("power_lv5") is not None:
                        w["power_lv5"] = (w.get("power_lv5") or 0) + val
                    else:
                        w["power"] = (w.get("power") or 0) + val
                elif type_idx == 2:  # en
                    if w.get("en_lv9") is not None:
                        w["en_lv9"] = (w.get("en_lv9") or 0) + val
                    elif w.get("en_lv5") is not None:
                        w["en_lv5"] = (w.get("en_lv5") or 0) + val
                    else:
                        w["en"] = (w.get("en") or 0) + val
                elif type_idx == 3:  # hit_rate
                    if w.get("hit_lv9") is not None:
                        w["hit_lv9"] = (w.get("hit_lv9") or 0) + val
                    elif w.get("hit_lv5") is not None:
                        w["hit_lv5"] = (w.get("hit_lv5") or 0) + val
                    else:
                        w["hit_rate"] = (w.get("hit_rate") or 0) + val
                elif type_idx == 4:  # range_max
                    w["range_max"] = (w.get("range_max") or 0) + val
                elif type_idx == 5:  # critical_rate
                    if w.get("crit_lv9") is not None:
                        w["crit_lv9"] = (w.get("crit_lv9") or 0) + val
                    elif w.get("crit_lv5") is not None:
                        w["crit_lv5"] = (w.get("crit_lv5") or 0) + val
                    else:
                        w["critical_rate"] = (w.get("critical_rate") or 0) + val

        # --- 应用 weapon_effect (type=7) 到 SSP 武器 ---
        for w in ssp_weapons:
            wid = int(w.get("weapon_id") or 0)
            if wid not in effects_map:
                continue
            if not isinstance(w.get("effects"), list):
                try:
                    w["effects"] = _json_list(w.get("weapon_effects") or "[]")
                except Exception:
                    w["effects"] = []
            w["effects"].extend(effects_map[wid])

        # --- 能力变更 ---
        ir = sc.get("initial_release") or {}
        ac = ir.get("ability_change") or {}
        after_ab = ac.get("after_ability_id") or 0
        before_ab = ac.get("before_ability_id") or 0
        ability_obj = ac.get("ability")
        # before=0 → 新增能力; before>0 → 替换能力
        if after_ab and ability_obj:
            if before_ab:
                ssp_abilities = [
                    a for a in ssp_abilities
                    if (a.get("ability_id") or 0) != before_ab
                ]
            if not any(
                (a.get("ability_id") or 0) == after_ab for a in ssp_abilities
            ):
                ssp_abilities.append(
                    _raw_ability_to_row(u["id"], ability_obj, len(ssp_abilities))
                )

        # --- 地形变更 (type=4) ---
        for core in sc.get("cores") or []:
            for rel in core.get("releases") or []:
                if rel.get("release_function_type_index") == 4:
                    tr = rel.get("terrain")
                    if tr and isinstance(tr, dict):
                        ssp_terrain = {
                            "space": tr.get("space"),
                            "atmospheric": tr.get("atmospheric"),
                            "ground": tr.get("ground"),
                            "surface": tr.get("surface"),
                            "underwater": tr.get("underwater"),
                        }

    # 对 SSP 的武器、能力补充 web 端展示需要的字段（attack_attr_label / attrs / effects 等）
    for w in ssp_weapons:
        aattr = w.get("attack_attr")
        wattr = w.get("weapon_attr")
        w.setdefault("attack_attr_label", attack_attr_labels(aattr))
        if wattr is not None:
            w.setdefault("weapon_attr_label", WEAPON_ATTR.get(wattr, "—"))
        w.setdefault("pilot_stat", attack_attr_labels(aattr))
        # attrs
        if "attrs" not in w:
            try:
                raw_attrs = _json_list(w.get("weapon_attrs") or "[]")
                attrs = (
                    [int(x) for x in raw_attrs]
                    if isinstance(raw_attrs, list) else []
                )
            except (TypeError, ValueError):
                attrs = []
            if not attrs and wattr:
                attrs = [wattr]
            w["attrs"] = attrs
        w.setdefault(
            "attrs_label",
            "、".join(WEAPON_ATTR.get(x, f"#{x}") for x in w["attrs"]) or "—",
        )
        if "effects" not in w:
            try:
                w["effects"] = _json_list(w.get("weapon_effects") or "[]")
            except Exception:
                w["effects"] = []

    # 对 SSP 的能力补充 effects / cond_entities（在 api_unit_detail 中遍历 abilities 时统一处理会更好，这里留空容器）
    for a in ssp_abilities:
        if "effects" not in a:
            a["effects"] = []
        if "cond_entities" not in a:
            a["cond_entities"] = []

    ssp_weapons.sort(key=lambda w: (w.get("sort") or 0, w.get("weapon_id") or 0))
    ssp_abilities.sort(key=lambda a: (a.get("sort") or 0, a.get("ability_id") or 0))

    result["ssp"] = {
        "weapons": ssp_weapons,
        "abilities": ssp_abilities,
        "terrain": ssp_terrain,
    }
    return result


SUMMARY_TABLES = (
    "unit", "character", "supporter", "stage", "stage_map_npc",
    "stage_map_npc_character", "unit_weapon", "unit_ability",
    "character_skill", "character_ability", "story_event",
    "story_event_boss", "tower_event", "tower_stage",
)

# 「抓取目标」基线缓存的键（原始抓取产物的 mtime 组合），避免每次打开概览页
# 都重新解析 1.7MB 的 unit/min.json。
_EXPECTED_BASELINE: dict = {"key": None, "value": {"unit": None, "stage": None}}


def _expected_counts() -> dict:
    """抓取目标基线，来自最近一次抓取的站点清单，而不是硬编码常量。

    - 机体：`unit/min.json`（站点 /unit/min 返回的机体 ID 列表）长度；
    - 关卡：`fetch.collect_stage_ids()` 汇总出的关卡 ID 数（主线 + 剧情 Boss + 塔楼）。

    任一来源缺失/损坏时对应值为 None，前端会退化成「不显示完成率」，
    不会出现「1237 / 1210」这种一改数据就失真的过期基线。
    """
    paths = (
        config.RAW_DIR / "unit" / "min.json",
        config.RAW_DIR / "series" / "v2.json",
        config.RAW_DIR / "event" / "story.json",
        config.RAW_DIR / "event" / "tower.json",
    )
    try:
        key = tuple(
            (str(p), p.stat().st_mtime_ns if p.exists() else None) for p in paths
        )
    except OSError:
        key = None
    if key is not None and key == _EXPECTED_BASELINE["key"]:
        return dict(_EXPECTED_BASELINE["value"])

    out: dict = {"unit": None, "stage": None}
    try:
        data = json.loads(paths[0].read_text(encoding="utf-8"))
        if isinstance(data, list) and data:
            out["unit"] = len(data)
    except (OSError, ValueError):
        pass
    try:
        ids = collect_stage_ids()
        if ids:
            out["stage"] = len(ids)
    except Exception:  # noqa: BLE001 - 概览页统计不应因原始数据缺失而 500
        pass

    _EXPECTED_BASELINE["key"], _EXPECTED_BASELINE["value"] = key, dict(out)
    return out


def recent_additions():
    """Last identifiable additions, measured against the oldest retained snapshot."""
    from .maintain import BACKUP_DIR
    backups = sorted(BACKUP_DIR.glob("gundam_*.db"))
    if not backups or not config.DB_PATH.exists():
        return {}
    try:
        with closing(dbutil.connect_ro(backups[0])) as old, closing(_conn()) as live:
            rows = []
            for table, kind in (("unit", "units"), ("character", "characters"), ("supporter", "supporters")):
                known = {r[0] for r in old.execute(f"SELECT id FROM {table}")}
                if known:
                    rows.extend({"kind": kind, "id": str(i), "name": name}
                                for i, name in live.execute(f"SELECT id,name FROM {table} ORDER BY id DESC")
                                if i not in known)
            return {"since": backups[0].stem[7:15], "rows": rows}
    except (OSError, sqlite3.Error):
        return {}


@lru_cache(maxsize=1)
def guide_index():
    """Only expose named acquisition sources. Cron restarts the service after updates."""
    result = {}
    for file in (config.RAW_DIR / "unit").glob("*.json"):
        if not file.stem.isdigit():
            continue
        try:
            unit = json.loads(file.read_text(encoding="utf-8"))
            sources = []
            for item in unit.get("get") or []:
                for kind, value in (("开发图", item.get("dev_diagram")),
                                    ("关卡", item.get("scenario")),
                                    ("补给", (item.get("gacha_entry") or {}).get("gacha"))):
                    label = value and (value.get("name") or value.get("title"))
                    if label and [kind, label] not in sources:
                        sources.append([kind, label])
            if sources:
                result[file.stem] = {"name": unit["name"], "sources": sources}
        except (OSError, ValueError, KeyError, AttributeError, TypeError):
            continue
    return result


def api_summary() -> dict:
    counts = {t: 0 for t in SUMMARY_TABLES}
    built = None
    last_complete_update_at = None
    db_ok = False
    if config.DB_PATH.exists():
        conn = None
        try:
            conn = _conn()
            for table in SUMMARY_TABLES:
                counts[table] = conn.execute(
                    f"SELECT COUNT(*) FROM {table}"
                ).fetchone()[0]
            row = conn.execute(
                "SELECT value FROM meta WHERE key='built_at'"
            ).fetchone()
            built = row[0] if row else None
            row = conn.execute(
                "SELECT value FROM meta WHERE key='last_complete_update_at'"
            ).fetchone()
            last_complete_update_at = row[0] if row else None
            db_ok = True
        except sqlite3.Error:
            db_ok = False
        finally:
            if conn is not None:
                conn.close()
    return {
        "counts": counts,
        "expected": _expected_counts(),
        "built_at": built,
        "last_complete_update_at": last_complete_update_at,
        "update_status": read_update_status(),
        "db_exists": config.DB_PATH.exists(),
        "db_has_data": sum(counts.values()) > 0,
        "db_size_mb": (
            round(config.DB_PATH.stat().st_size / 1048576, 1)
            if config.DB_PATH.exists() else None
        ),
        "db_ok": db_ok,
    }


def api_series() -> list:
    conn = _conn()
    rows = _all(conn, "SELECT id, name, world_id FROM series ORDER BY sort")
    conn.close()
    return rows


def api_tags(kind: str) -> list:
    conn = _conn()
    if kind == "unit":
        rows = conn.execute("SELECT tags FROM unit WHERE tags != '[]'")
    elif kind == "character":
        rows = conn.execute("SELECT tags FROM character WHERE tags != '[]'")
    elif kind == "supporter":
        rows = conn.execute("SELECT tags FROM supporter WHERE tags != '[]'")
    elif kind == "supporter_cond":
        # 队长技能「影响词条对象」用到的标签（来自 leader 条件的 unit_tags）
        tag_by_id = {r[0]: r[1] for r in conn.execute("SELECT id, name FROM tag")}
        rows = conn.execute(
            "SELECT traits FROM supporter_skill WHERE skill_type = 'leader'"
        )
        seen: set[str] = set()
        for (traits,) in rows:
            for t in _json_list(traits):
                for c in (t.get("trait_condition") or []):
                    for x in str(c.get("unit_tags") or "").split(","):
                        if x.strip().isdigit():
                            nm = tag_by_id.get(int(x))
                            if nm:
                                seen.add(nm)
        conn.close()
        return sorted(seen)
    else:
        conn.close()
        return []
    seen: set[str] = set()
    for (tags,) in rows:
        try:
            seen.update(json.loads(tags or "[]"))
        except (TypeError, json.JSONDecodeError):
            continue
    conn.close()
    return sorted(seen)


def api_skillnames() -> list:
    conn = _conn()
    rows = conn.execute(
        "SELECT DISTINCT name FROM character_skill WHERE name != '' ORDER BY name"
    ).fetchall()
    conn.close()
    return [r[0] for r in rows]


def _counter_guard_ids(conn) -> set[int]:
    """有「反击时支援防御」类能力的驾驶员 ID（反击援防）。"""
    ids: set[int] = set()
    for cid, name, traits in conn.execute(
        "SELECT character_id, name, traits FROM character_ability"
    ):
        texts = [
            (t.get("desc") or "") for t in _json_list(traits)
            if t.get("desc")
        ]
        joined = (name or "") + "".join(texts)
        if "反击" in joined and "支援防御" in joined:
            ids.add(cid)
    return ids


def api_support_labels() -> list:
    conn = _conn()
    rows = conn.execute("SELECT support_info FROM character").fetchall()
    labels: set[str] = set()
    for (si,) in rows:
        lbl = support_label(_json_dict(si))
        if lbl:
            labels.add(lbl)
    if _counter_guard_ids(conn):
        labels.add("反击援防")
    conn.close()
    return sorted(labels)


def api_supporter_skillnames() -> list:
    conn = _conn()
    rows = conn.execute(
        "SELECT DISTINCT name FROM supporter_skill "
        "WHERE skill_type = 'active' AND name != '' ORDER BY name"
    ).fetchall()
    conn.close()
    return [r[0] for r in rows]


PICKER_SORT_KEYS = {
    "name": "name",
    "rarity": "rarity",
    "type": "role",
    "tags": "tag_text",
    "series": "series_name",
    "attack": "atk",
    "defense": "defense",
}


def _exclude_ids(exclude: str) -> list[int]:
    """解析逗号分隔的排除 id 列表（组队页跨队伍去重用）。"""
    out: list[int] = []
    for part in (exclude or "").split(","):
        part = part.strip()
        if part.isdigit():
            out.append(int(part))
    return out


def _not_in_clause(col: str, ids: list[int]) -> str:
    return f"{col} NOT IN (" + ",".join("?" for _ in ids) + ")"


def _rarity_where(col: str, rarity: str) -> tuple[str, list[int]]:
    """稀有度过滤：支持单值 "5" 或逗号分隔多值 "5,4"（稀有度多选）。"""
    vals: list[int] = []
    for part in str(rarity or "").split(","):
        part = part.strip()
        if part.isdigit() and int(part) not in vals:
            vals.append(int(part))
    if not vals:
        return "", []
    if len(vals) == 1:
        return f"{col} = ?", [vals[0]]
    return f"{col} IN (" + ",".join("?" for _ in vals) + ")", vals


def api_picker(kind: str, q: str, source: str, rarity: str, type_: str,
               series: str, tags: str, tag_mode: str, sort: str, order: str,
               limit: int, offset: int,
               acq: str = "", wfx: str = "", wfx_mode: str = "any",
               skills: str = "", skill_mode: str = "any",
               support: str = "", exclude: str = "",
               match: str = "and", cond: str = "",
               form: str = "", full_cond: bool = False) -> dict:
    """伤害计算器的机体/驾驶员选择器：机体库 或 关卡敌人。

    支持筛选：稀有度、类型、系列、标签（多标签 tag_mode=any|all）、
    机体获取途径 acq、武器特效 wfx（仅机体）、
    驾驶员技能 skills（skill_mode）、支援次数 support（仅驾驶员）。
    exclude：逗号分隔的 id，用于排除已被其它队伍占用的机体 / 驾驶员。
    """
    like = f"%{_like_escape(q)}%" if q else "%"
    ex_ids = _exclude_ids(exclude)
    conn = _conn()
    items: list[dict] = []
    total = 0
    if kind == "units":
        if source == "enemy":
            ex_where, ex_args = ("", [])
            if ex_ids:
                ex_where = " AND " + _not_in_clause("unit_id", ex_ids)
                ex_args = list(ex_ids)
            total = conn.execute(
                "SELECT COUNT(DISTINCT unit_id) FROM stage_map_npc "
                "WHERE unit_name LIKE ? ESCAPE '\\'" + ex_where, (like, *ex_args)
            ).fetchone()[0]
            ex_where_n, ex_args_n = ("", [])
            if ex_ids:
                ex_where_n = " AND " + _not_in_clause("n.unit_id", ex_ids)
                ex_args_n = list(ex_ids)
            items = _all(
                conn,
                f"""SELECT n.unit_id AS id, n.unit_name AS name, n.level,
                           n.attack, n.defense, n.hp
                    FROM stage_map_npc n
                    JOIN (SELECT unit_id, MAX(level) AS ml FROM stage_map_npc
                          GROUP BY unit_id) m
                      ON n.unit_id = m.unit_id AND n.level = m.ml
                    WHERE n.unit_name LIKE ? ESCAPE '\\'{ex_where_n}
                    ORDER BY n.unit_name""",
                (like, *ex_args_n),
            )
            for r in items:
                r["source"] = "enemy"
                r["tags"] = []
                r["series_name"] = ""
                r["role_label"] = "—"
                r["role"] = 0
                r["attack_bonus"] = 0
                r["defense_bonus"] = 0
                r["atk_base"] = r.get("attack") or 0
                r["def_base"] = r.get("defense") or 0
                r["atk_pct"] = 0
                r["def_pct"] = 0
                r["hp_base"] = r.get("hp") or 0
                r["hp_pct"] = 0
        else:
            where = ["u.name LIKE ? ESCAPE '\\'"]
            args: list = [like]
            rarity_sql, rarity_args = _rarity_where("u.rarity", rarity)
            if rarity_sql:
                where.append(rarity_sql)
                args += rarity_args
            if acq:
                if acq == "other":
                    where.append("u.acquisition != 1")
                else:
                    where.append("u.acquisition = ?")
                    args.append(int(acq))
            wfx_sql, wfx_args = _wfx_where(wfx, wfx_mode)
            if wfx_sql:
                where.append(wfx_sql)
                args += wfx_args
            preds, f_args = _filter_predicates("u", series, type_, tags, tag_mode or "any")
            if preds:
                join = " OR " if match == "or" else " AND "
                where.append("(" + join.join(preds) + ")")
                args += f_args
            cond_sql, cond_args = _cond_where("u", cond)
            if cond_sql:
                where.append(cond_sql)
                args += cond_args
            if ex_ids:
                where.append(_not_in_clause("u.id", ex_ids))
                args += ex_ids
            w = "WHERE " + " AND ".join(where)
            total = conn.execute(f"SELECT COUNT(*) FROM unit u {w}", args).fetchone()[0]
            items = _all(
                conn,
                f"""SELECT u.id, u.name, u.rarity,
                           u.role,
                           u.max_attack, u.max_defense, u.max_hp,
                           u.sp_max_attack, u.sp_max_defense, u.sp_max_hp,
                           u.ssp_max_attack, u.ssp_max_defense, u.ssp_max_hp,
                           u.tags, u.series_id, u.series_ids, s.name AS series_name,
                           u.stat_bonuses, u.conditional_bonuses
                    FROM unit u LEFT JOIN series s ON s.id = u.series_id {w}
                    ORDER BY u.rarity DESC, u.id""",
                args,
            )
            for r in items:
                r["source"] = "library"
                r["tags"] = _json_list(r.get("tags"))
                r["series_ids"] = _json_list(r.get("series_ids"))
                if not r["series_ids"] and r.get("series_id"):
                    r["series_ids"] = [int(r["series_id"])]
                r["role_label"] = ROLE_NAMES.get(r.get("role"), "—")
                bonuses = _json_dict(r.pop("stat_bonuses", None))
                use, cond_pct = _unit_form_choice(r, form, full_cond)
                r["form_used"] = use
                for k, bkey in (("attack", "atk"), ("defense", "def")):
                    base = _unit_form_max(r, k, use)
                    pct = bonuses.get(k, 0) + cond_pct.get(k, 0)
                    r[f"{bkey}_base"] = base
                    r[f"{bkey}_pct"] = pct
                    v, b = star_value(base, pct, 0)
                    r[k] = v
                    r[f"{k}_bonus"] = b
                hp_base = _unit_form_max(r, "hp", use)
                r["hp_base"] = hp_base
                r["hp_pct"] = bonuses.get("hp", 0) + cond_pct.get("hp", 0)
                r["hp"] = hp_base
    elif kind == "pilots":
        if source == "enemy":
            ex_where, ex_args = ("", [])
            if ex_ids:
                ex_where = " AND " + _not_in_clause("character_id", ex_ids)
                ex_args = list(ex_ids)
            total = conn.execute(
                "SELECT COUNT(*) FROM (SELECT 1 FROM stage_map_npc_character "
                "WHERE IFNULL(character_name,'') LIKE ? ESCAPE '\\'" + ex_where +
                " GROUP BY character_id, IFNULL(character_name,''))", (like, *ex_args)
            ).fetchone()[0]
            ex_where_c, ex_args_c = ("", [])
            if ex_ids:
                ex_where_c = " AND " + _not_in_clause("c.character_id", ex_ids)
                ex_args_c = list(ex_ids)
            items = _all(
                conn,
                f"""SELECT c.character_id AS id, c.character_name AS name, c.level,
                           c.ranged, c.melee, c.awaken, c.defense
                    FROM stage_map_npc_character c
                    JOIN (SELECT character_id, character_name, MAX(level) AS ml
                          FROM stage_map_npc_character
                          GROUP BY character_id, IFNULL(character_name,'')) m
                      ON c.character_id = m.character_id
                     AND IFNULL(c.character_name,'') = IFNULL(m.character_name,'')
                     AND c.level = m.ml
                    WHERE IFNULL(c.character_name,'') LIKE ? ESCAPE '\\'{ex_where_c}
                    ORDER BY c.character_name""",
                (like, *ex_args_c),
            )
            for r in items:
                r["source"] = "enemy"
                r["tags"] = []
                r["series_name"] = ""
                r["role_label"] = "—"
                r["role"] = 0
                r["defense_bonus"] = 0
        else:
            where = ["c.name LIKE ? ESCAPE '\\'"]
            args: list = [like]
            rarity_sql, rarity_args = _rarity_where("c.rarity", rarity)
            if rarity_sql:
                where.append(rarity_sql)
                args += rarity_args
            preds, f_args = _filter_predicates("c", series, type_, tags, tag_mode or "any")
            if preds:
                join = " OR " if match == "or" else " AND "
                where.append("(" + join.join(preds) + ")")
                args += f_args
            skill_sql, skill_args = _skill_where(skills, skill_mode)
            if skill_sql:
                where.append(skill_sql)
                args += skill_args
            if ex_ids:
                where.append(_not_in_clause("c.id", ex_ids))
                args += ex_ids
            w = "WHERE " + " AND ".join(where)
            total = conn.execute(f"SELECT COUNT(*) FROM character c {w}", args).fetchone()[0]
            items = _all(
                conn,
                f"""SELECT c.id, c.name, c.rarity,
                           c.role,
                           c.max_ranged, c.max_melee, c.max_awaken, c.max_defense,
                           c.sp_max_ranged, c.sp_max_melee, c.sp_max_awaken, c.sp_max_defense,
                           c.tags, s.name AS series_name, c.stat_bonuses,
                           c.support_info
                    FROM character c LEFT JOIN series s ON s.id = c.series_id {w}
                    ORDER BY c.rarity DESC, c.id""",
                args,
            )
            for r in items:
                r["source"] = "library"
                r["tags"] = _json_list(r.get("tags"))
                r["role_label"] = ROLE_NAMES.get(r.get("role"), "—")
                r["support_label"] = support_label(_json_dict(r.get("support_info")))
                bonuses = _json_dict(r.pop("stat_bonuses", None))
                use_sp = _char_form_sp(r, form)
                r["form_used"] = "sp" if use_sp else "default"
                for k in ("ranged", "melee", "awaken", "defense"):
                    base = (r.get(f"sp_max_{k}") if use_sp else r.get(f"max_{k}")) or 0
                    v, b = star_value(base, bonuses.get(k, 0), 0)
                    r[k] = v
                    if k == "defense":
                        r["defense_bonus"] = b
    conn.close()
    if kind == "pilots" and support:
        if support == "反击援防":
            with _ro() as cg_conn:
                cg_ids = _counter_guard_ids(cg_conn)
            items = [r for r in items if r["id"] in cg_ids]
        else:
            items = [r for r in items if r.get("support_label") == support]
        total = len(items)
    for r in items:
        r["tag_text"] = "、".join(r.get("tags") or [])
        if kind == "pilots":
            r["atk"] = max(
                r.get("ranged") or 0, r.get("melee") or 0, r.get("awaken") or 0
            )
        else:
            r["atk"] = r.get("attack") or 0
    _apply_sort(
        items,
        _multi_sort_specs(sort, order, PICKER_SORT_KEYS),
        default_key=lambda x: (-(x.get("rarity") or 0), x.get("id") or 0),
        tiebreak=lambda x: x.get("id") or 0,
    )
    return {"total": total, "items": items[offset:offset + limit]}


def _skill_where(skills: str, skill_mode: str):
    names = [s for s in (skills or "").split(",") if s]
    if not names:
        return "", []
    if skill_mode == "all":
        clauses = [
            f"EXISTS (SELECT 1 FROM character_skill cs{i} "
            f"WHERE cs{i}.character_id = c.id AND cs{i}.name = ?)"
            for i in range(len(names))
        ]
        return "(" + " AND ".join(clauses) + ")", names
    ph = ",".join("?" for _ in names)
    return (
        f"EXISTS (SELECT 1 FROM character_skill cs "
        f"WHERE cs.character_id = c.id AND cs.name IN ({ph}))",
        names,
    )


def _supporter_active_skill_where(alias: str, skills: str, skill_mode: str):
    """支援角色主动技筛选：技能名称多选（任一 / 全部）。"""
    names = [s for s in (skills or "").split(",") if s]
    if not names:
        return "", []
    if skill_mode == "all":
        clauses = [
            f"EXISTS (SELECT 1 FROM supporter_skill ss{i} "
            f"WHERE ss{i}.supporter_id = {alias}.id "
            f"AND ss{i}.skill_type = 'active' AND ss{i}.name = ?)"
            for i in range(len(names))
        ]
        return "(" + " AND ".join(clauses) + ")", names
    ph = ",".join("?" for _ in names)
    return (
        f"EXISTS (SELECT 1 FROM supporter_skill ss "
        f"WHERE ss.supporter_id = {alias}.id "
        f"AND ss.skill_type = 'active' AND ss.name IN ({ph}))",
        names,
    )


def _tag_where(alias: str, tags: str, tag_mode: str):
    tag_list = [t for t in (tags or "").split(",") if t]
    if not tag_list:
        return "", []
    if tag_mode == "all":
        clauses = [
            f"EXISTS (SELECT 1 FROM json_each({alias}.tags) je{i} "
            f"WHERE je{i}.value = ?)"
            for i in range(len(tag_list))
        ]
        return "(" + " AND ".join(clauses) + ")", tag_list
    ph = ",".join("?" for _ in tag_list)
    return (
        f"EXISTS (SELECT 1 FROM json_each({alias}.tags) je "
        f"WHERE je.value IN ({ph}))",
        tag_list,
    )


def _filter_predicates(alias: str, series: str, type_: str, tags: str, tag_mode: str,
                       skip=()):
    """系列 / 类型 / 标签 三个筛选维度的条件谓词（供交集或并集组合）。

    skip 内的维度（"series"/"type"/"tags"）不生成谓词，供分面计数“剔除自身维度”使用。
    """
    preds: list[str] = []
    args: list = []
    if "series" not in skip:
        series_list = [s for s in (series or "").split(",") if s]
        if series_list:
            ph = ",".join("?" for _ in series_list)
            preds.append(
                f"EXISTS (SELECT 1 FROM json_each({alias}.series_ids) je "
                f"WHERE je.value IN ({ph}))"
            )
            args += [int(s) for s in series_list]
    if type_ and "type" not in skip:
        preds.append(f"{alias}.role = ?")
        args.append(int(type_))
    if "tags" not in skip:
        tag_list = [t for t in (tags or "").split(",") if t]
        if tag_list:
            t_sql, t_args = _tag_where(alias, tags, tag_mode)
            preds.append(t_sql)
            args += t_args
    return preds, args


UNIT_SORT_KEYS = {
    "name": "name",
    "rarity": "rarity",
    "role": "role",
    "attack": "atk_f",
    "defense": "def_f",
    "mobility": "mob_f",
    "hp": "hp_f",
    "en": "en_f",
    "movement": "mov",
}
CHAR_SORT_KEYS = {
    "name": "name",
    "rarity": "rarity",
    "role": "role",
    "ranged": "ranged_f",
    "melee": "melee_f",
    "defense": "defense_f",
    "reaction": "reaction_f",
    "awaken": "awaken_f",
    "support": "support_label",
}

# 文本类排序属性（缺失值时用 "" 兜底，数字类用 0）
_TEXT_SORT_ATTRS = {"name", "support_label", "active_skill", "series_name",
                    "effect_text", "owner_name"}


def _multi_sort_specs(sort: str, order: str, keymap: dict) -> list:
    """把 sort/order 逗号串解析成 [(属性名, 'asc'|'desc'), ...]（主 -> 次）。"""
    keys = [k.strip() for k in (sort or "").split(",") if k.strip()]
    orders = [o.strip() for o in (order or "").split(",")]
    specs: list = []
    for i, k in enumerate(keys):
        if k in keymap:
            o = orders[i] if i < len(orders) and orders[i] else "desc"
            specs.append((keymap[k], o))
    return specs


def _sort_val(row: dict, attr: str):
    v = row.get(attr)
    if v is None:
        return "" if attr in _TEXT_SORT_ATTRS else 0
    return v


def _apply_sort(rows: list, specs: list, default_key, tiebreak=None) -> None:
    """稳定多键排序：specs 主 -> 次；无有效键时用 default_key。

    先按 tiebreak（通常 id）打底，再从最次键到主键依次稳定排序，
    结果按 主键, 次键, …, tiebreak 排列。
    """
    if not specs:
        rows.sort(key=default_key)
        return
    if tiebreak is not None:
        rows.sort(key=tiebreak)
    for attr, order in reversed(specs):
        rows.sort(key=lambda x, a=attr: _sort_val(x, a), reverse=(order != "asc"))


_UNIT_FORM_STATS = ("attack", "defense", "mobility", "hp", "en")


def _unit_form_choice(row: dict, form: str, full_cond: bool):
    """机体形态选择 -> ("default"|"sp"|"ssp", {stat: 条件加成 pct})。

    UR（rarity>=5）无 SP；请求 ssp 但该机体无 SSP 数据时回退 sp；
    full_cond 时把全部条件加成的 pct 汇总（含 HP 条件）。
    """
    no_sp = (row.get("rarity") or 5) >= 5
    use = "default"
    if not no_sp and form == "ssp":
        has_ssp = any(row.get(f"ssp_max_{k}") for k in _UNIT_FORM_STATS)
        use = "ssp" if has_ssp else "sp"
    elif not no_sp and form == "sp":
        use = "sp"
    cond_pct: dict = {}
    if full_cond:
        for item in _json_list(row.get("conditional_bonuses")):
            key = item.get("stat")
            if key:
                cond_pct[key] = cond_pct.get(key, 0) + int(item.get("pct") or 0)
    return use, cond_pct


def _unit_form_max(row: dict, key: str, use: str) -> int:
    """按形态取某 stat 的满级基值（ssp = sp_max + ssp_max）。"""
    if use == "sp":
        return row.get(f"sp_max_{key}") or 0
    if use == "ssp":
        return (row.get(f"sp_max_{key}") or 0) + (row.get(f"ssp_max_{key}") or 0)
    return row.get(f"max_{key}") or 0


def _char_form_sp(row: dict, form: str) -> bool:
    """驾驶员是否用 SP 形态数值（UR 无 SP）。"""
    return form == "sp" and (row.get("rarity") or 5) < 5

WFX_FILTERS = {
    "map": (
        "EXISTS (SELECT 1 FROM unit_weapon w WHERE w.unit_id = u.id "
        "AND w.map_weapon_range NOT IN ('','null','0'))"
    ),
    "range5": (
        "EXISTS (SELECT 1 FROM unit_weapon w WHERE w.unit_id = u.id "
        "AND w.range_max = 5)"
    ),
    "range5plus": (
        "EXISTS (SELECT 1 FROM unit_weapon w WHERE w.unit_id = u.id "
        "AND w.range_max > 5)"
    ),
    "range5_nomap": (
        "EXISTS (SELECT 1 FROM unit_weapon w WHERE w.unit_id = u.id "
        "AND w.range_max = 5 AND w.map_weapon_range IN ('','null','0'))"
    ),
    "range5plus_nomap": (
        "EXISTS (SELECT 1 FROM unit_weapon w WHERE w.unit_id = u.id "
        "AND w.range_max > 5 AND w.map_weapon_range IN ('','null','0'))"
    ),
    "phys_r5": (
        "EXISTS (SELECT 1 FROM unit_weapon w WHERE w.unit_id = u.id "
        "AND w.weapon_effects LIKE '%物理损伤提升%' AND w.range_max >= 5)"
    ),
    "beam_r5": (
        "EXISTS (SELECT 1 FROM unit_weapon w WHERE w.unit_id = u.id "
        "AND w.weapon_effects LIKE '%光束损伤提升%' AND w.range_max >= 5)"
    ),
    "spec_r5": (
        "EXISTS (SELECT 1 FROM unit_weapon w WHERE w.unit_id = u.id "
        "AND w.weapon_effects LIKE '%特殊损伤提升%' AND w.range_max >= 5)"
    ),
    "defdown": (
        "EXISTS (SELECT 1 FROM unit_weapon w WHERE w.unit_id = u.id "
        "AND w.weapon_effects LIKE '%防御力减少%')"
    ),
    "defdown_r5": (
        "EXISTS (SELECT 1 FROM unit_weapon w WHERE w.unit_id = u.id "
        "AND w.weapon_effects LIKE '%防御力减少%' AND w.range_max >= 5)"
    ),
    "has_unit_skill": (
        "EXISTS (SELECT 1 FROM unit_skill us WHERE us.unit_id = u.id)"
    ),
    "phys": (
        "EXISTS (SELECT 1 FROM unit_weapon w WHERE w.unit_id = u.id "
        "AND w.weapon_effects LIKE '%物理损伤提升%')"
    ),
    "beam": (
        "EXISTS (SELECT 1 FROM unit_weapon w WHERE w.unit_id = u.id "
        "AND w.weapon_effects LIKE '%光束损伤提升%')"
    ),
    "spec": (
        "EXISTS (SELECT 1 FROM unit_weapon w WHERE w.unit_id = u.id "
        "AND w.weapon_effects LIKE '%特殊损伤提升%')"
    ),
}

# 备注显示优先级：命中了更具体的选项（射程5及以上 / 不含MAP）时，隐藏笼统项
WFX_SPECIFIC_REMOVE = {
    "range5_nomap": "range5",
    "range5plus_nomap": "range5plus",
    "phys_r5": "phys",
    "beam_r5": "beam",
    "spec_r5": "spec",
    "defdown_r5": "defdown",
}


def _wfx_where(wfx: str, wfx_mode: str):
    keys = [k for k in (wfx or "").split(",") if k in WFX_FILTERS]
    if not keys:
        return "", []
    preds = [WFX_FILTERS[k] for k in keys]
    join = " AND " if wfx_mode == "all" else " OR "
    return "(" + join.join(preds) + ")", []


def _facet_all(conn, table: str, alias: str, w: str, args: list) -> int:
    """分面里某维度“全部”选项的数量：清空该维度后剩余筛选的命中数。"""
    return conn.execute(
        f"SELECT COUNT(*) FROM {table} {alias} {w}", args
    ).fetchone()[0]


def _unit_facets(conn, build) -> dict:
    """机体各筛选维度在当前筛选下的选项数量（剔除该维度自身的选择）。

    键为字符串（与前端 option value 一致）；__all__ 为“清空该维度”后的总数。
    """
    facets: dict = {}
    for dim in ("rarity", "acq", "type"):
        w, args = build({dim})
        col = {"rarity": "u.rarity", "acq": "u.acquisition", "type": "u.role"}[dim]
        counts: dict = {}
        for v, n in conn.execute(
            f"SELECT {col} v, COUNT(*) n FROM unit u {w} GROUP BY {col}", args
        ):
            if v is None:
                continue
            key = "1" if (dim == "acq" and v == 1) else ("other" if dim == "acq" else str(v))
            counts[key] = counts.get(key, 0) + n
        counts["__all__"] = _facet_all(conn, "unit", "u", w, args)
        facets[dim] = counts
    # 系列：单选（可切换）-> 排除自身维度
    w, args = build({"series"})
    counts = {}
    for v, n in conn.execute(
        f"SELECT CAST(je.value AS TEXT) v, COUNT(DISTINCT u.id) n "
        f"FROM unit u, json_each(u.series_ids) je {w} GROUP BY je.value", args
    ):
        counts[str(v)] = n
    counts["__all__"] = _facet_all(conn, "unit", "u", w, args)
    facets["series"] = counts
    # 标签 / 武器特效：多选“继续叠加”-> 数量＝当前结果里也符合该项的条数，
    # 故用完整筛选（含该维度自身选择）；__all__ 仍为“清空该维度”。
    w_full, args_full = build(set())
    counts = {}
    for v, n in conn.execute(
        f"SELECT CAST(je.value AS TEXT) v, COUNT(DISTINCT u.id) n "
        f"FROM unit u, json_each(u.tags) je {w_full} GROUP BY je.value", args_full
    ):
        counts[str(v)] = n
    counts["__all__"] = _facet_all(conn, "unit", "u", *build({"tags"}))
    facets["tags"] = counts
    keys = list(WFX_FILTERS)
    sums = ", ".join(
        f"SUM(CASE WHEN ({WFX_FILTERS[k]}) THEN 1 ELSE 0 END)" for k in keys
    )
    row = conn.execute(f"SELECT {sums} FROM unit u {w_full}", args_full).fetchone()
    counts = {k: (row[i] or 0) for i, k in enumerate(keys)}
    counts["__all__"] = _facet_all(conn, "unit", "u", *build({"wfx"}))
    facets["wfx"] = counts
    return facets


def api_units(q: str, rarity: str, acq: str, series: str, type_: str,
              tags: str, tag_mode: str, match: str, wfx: str, wfx_mode: str,
              cond: str, sort: str, order: str, limit: int, offset: int,
              facets: bool = False, form: str = "", full_cond: bool = False) -> dict:
    def build(skip=()):
        where, args = [], []
        if q:
            where.append("(u.name LIKE ? OR u.short_name LIKE ?)")
            args += [f"%{q}%", f"%{q}%"]
        if rarity and "rarity" not in skip:
            where.append("u.rarity = ?")
            args.append(int(rarity))
        if acq and "acq" not in skip:
            if acq == "other":
                where.append("u.acquisition != 1")
            else:
                where.append("u.acquisition = ?")
                args.append(int(acq))
        if wfx and "wfx" not in skip:
            wfx_sql, wfx_args = _wfx_where(wfx, wfx_mode)
            if wfx_sql:
                where.append(wfx_sql)
                args += wfx_args
        cond_sql, cond_args = _cond_where("u", cond)
        if cond_sql:
            where.append(cond_sql)
            args += cond_args
        preds, f_args = _filter_predicates("u", series, type_, tags, tag_mode, skip)
        if preds:
            join = " OR " if match == "or" else " AND "
            where.append("(" + join.join(preds) + ")")
            args += f_args
        return (("WHERE " + " AND ".join(where)) if where else ""), args

    w, args = build()
    conn = _conn()
    rows = _all(
        conn,
        f"""SELECT u.id, u.rarity, u.name, u.icon, u.role, u.series_id, s.name AS series_name,
                   u.attack, u.defense, u.mobility, u.movement,
                   u.max_attack, u.max_defense, u.max_mobility,
                   u.max_hp, u.max_en, u.max_movement, u.stat_bonuses, u.tags,
                   u.sp_max_attack, u.sp_max_defense, u.sp_max_mobility,
                   u.sp_max_hp, u.sp_max_en, u.sp_max_movement,
                   u.ssp_max_attack, u.ssp_max_defense, u.ssp_max_mobility,
                   u.ssp_max_hp, u.ssp_max_en, u.ssp_max_movement,
                   u.conditional_bonuses
            FROM unit u LEFT JOIN series s ON s.id = u.series_id
            {w} ORDER BY u.id""",
        args,
    )
    facets_data = _unit_facets(conn, build) if facets else None
    conn.close()
    for r in rows:
        r["role_label"] = ROLE_NAMES.get(r.get("role"), "—")
        bonuses = _json_dict(r.get("stat_bonuses"))
        short = {"attack": "atk_f", "defense": "def_f", "mobility": "mob_f",
                 "hp": "hp_f", "en": "en_f"}
        star = 0 if ULTIMATE_TAG in _json_list(r.get("tags")) else 3
        use, cond_pct = _unit_form_choice(r, form, full_cond)
        for key, fname in short.items():
            base = _unit_form_max(r, key, use)
            pct = bonuses.get(key, 0) + cond_pct.get(key, 0)
            r[fname] = star_value(base, pct, star)[0]
        mov_pref = {"default": "max_", "sp": "sp_max_", "ssp": "ssp_max_"}[use]
        r["mov"] = (r.get(mov_pref + "movement") or 0) or (r.get("max_movement") or 0)
        r["form_used"] = use
    _apply_sort(
        rows,
        _multi_sort_specs(sort, order, UNIT_SORT_KEYS),
        default_key=lambda x: (-(x.get("rarity") or 0), x.get("id") or 0),
        tiebreak=lambda x: x.get("id") or 0,
    )
    total = len(rows)
    result = {"total": total, "items": rows[offset:offset + limit]}
    if facets_data is not None:
        result["facets"] = facets_data
    return result


def api_unit_detail(unit_id: int) -> dict | None:
    conn = _conn()
    u = _one(conn, "SELECT * FROM unit WHERE id = ?", (unit_id,))
    if not u:
        conn.close()
        return None
    weapons = _all(
        conn,
        "SELECT * FROM unit_weapon WHERE unit_id = ? ORDER BY sort",
        (unit_id,),
    )
    for w in weapons:
        aattr = w.get("attack_attr")
        wattr = w.get("weapon_attr")
        w["attack_attr_label"] = attack_attr_labels(aattr)
        if wattr is not None:
            w["weapon_attr_label"] = WEAPON_ATTR.get(wattr, "—")
        w["pilot_stat"] = attack_attr_labels(aattr)
        try:
            raw_attrs = json.loads(w.get("weapon_attrs") or "[]")
            attrs = (
                [int(x) for x in raw_attrs]
                if isinstance(raw_attrs, list) else []
            )
        except (TypeError, ValueError, json.JSONDecodeError):
            attrs = []
        if not attrs and wattr:
            attrs = [wattr]
        w["attrs"] = attrs
        w["attrs_label"] = "、".join(
            WEAPON_ATTR.get(x, f"#{x}") for x in attrs
        ) or "—"
        try:
            w["effects"] = json.loads(w.get("weapon_effects") or "[]")
        except (TypeError, json.JSONDecodeError):
            w["effects"] = []
    abilities = _all(
        conn,
        "SELECT * FROM unit_ability WHERE unit_id = ? ORDER BY sort",
        (unit_id,),
    )
    skills = _all(
        conn,
        "SELECT * FROM unit_skill WHERE unit_id = ? ORDER BY sort",
        (unit_id,),
    )
    wfx_matches: list[str] = []
    for key, pred in WFX_FILTERS.items():
        sql = (
            "SELECT EXISTS (SELECT 1 FROM unit u WHERE u.id = ? "
            f"AND ({pred}))"
        )
        try:
            hit = conn.execute(sql, (unit_id,)).fetchone()[0]
        except sqlite3.Error:
            hit = 0
        if hit:
            wfx_matches.append(key)
    matched = set(wfx_matches)
    for specific, general in WFX_SPECIFIC_REMOVE.items():
        if specific in matched:
            matched.discard(general)
    wfx_matches = [k for k in wfx_matches if k in matched]
    series = _one(conn, "SELECT name FROM series WHERE id = ?", (u.get("series_id"),))
    tag_by_id = {r[0]: r[1] for r in conn.execute("SELECT id, name FROM tag")}
    series_by_id = {r[0]: r[1] for r in conn.execute("SELECT id, name FROM series")}
    unit_by_id = {r[0]: r[1] for r in conn.execute("SELECT id, name FROM unit")}
    for a in abilities:
        a["effects"], a["cond_entities"] = _trait_effects(
            a.get("traits"), tag_by_id, series_by_id, unit_by_id
        )
    conn.close()
    u["series_name"] = series["name"] if series else None
    u["series_names"] = _series_names(
        u.get("series_ids"), u.get("series_id"), series_by_id
    )
    u["role_label"] = ROLE_NAMES.get(u.get("role"), "—")
    u["terrain"] = json.loads(u.get("terrain") or "{}")
    u["tags"] = json.loads(u.get("tags") or "[]")
    u["can_star"] = ULTIMATE_TAG not in (u.get("tags") or [])
    u["transform_to"] = json.loads(u.get("transform_to") or "[]")
    bonuses = _json_dict(u.get("stat_bonuses"))
    conditionals = _json_list(u.get("conditional_bonuses"))
    u["forms"], u["conditional_bonuses"], u["level_cap"], u["has_sp"], u["has_ssp"] = (
        _apply_unit_forms(u, bonuses, conditionals)
    )
    u["stat_bonuses"] = bonuses
    u["weapons"] = weapons
    u["abilities"] = abilities
    u["skills"] = skills
    u["wfx_matches"] = wfx_matches
    # 构建按形态分组的武器/能力/地形
    form_content = _build_unit_form_content(u, weapons, abilities, u["terrain"])
    # 补充 SSP 能力的 effects / cond_entities（_build_unit_form_content 里只是占位容器）
    if form_content.get("ssp"):
        for a in form_content["ssp"]["abilities"]:
            if a.get("effects") and a.get("cond_entities"):
                # 来自数据库处理过的保留
                if isinstance(a.get("effects"), list) and len(a["effects"]) > 0:
                    continue
            a["effects"], a["cond_entities"] = _trait_effects(
                a.get("traits"), tag_by_id, series_by_id, unit_by_id
            )
        # SSP 新增被动能力的条件加成追加到 conditional_bonuses
        # 收集 default 形态已有的能力名称，避免重复
        default_ab_names = set()
        for a in abilities:
            default_ab_names.add(a.get("name") or "")
        for a in form_content["ssp"]["abilities"]:
            if not a.get("ability_id"):
                continue
            # 跳过 default 形态已有的能力（非 SSP 新增的）
            ab_name = a.get("name") or ""
            if ab_name in default_ab_names:
                continue
            # 也跳过已存在于 conditional_bonuses 的同名称条件
            existing_names = {c.get("name") for c in u["conditional_bonuses"]}
            if ab_name in existing_names:
                continue
            traits_raw = a.get("traits") or "[]"
            traits_list = _json_list(traits_raw)
            for t in traits_list:
                tr = t.get("trait") or t
                ub, cb = parse_ability_stat_bonuses(
                    tr.get("desc") or "", "unit",
                    tr.get("active_condition"), tag_by_id, series_by_id,
                )
                for item in cb:
                    item["name"] = ab_name
                    u["conditional_bonuses"].append(item)

    # 重新计算 conditional_bonuses 的 forms 数值（SSP 新增的也需要）
    if u["conditional_bonuses"]:
        u["conditional_bonuses"] = _recalc_conditional_forms(
            u, u["conditional_bonuses"], bonuses
        )

    # 构建「全部条件达成」合计行（检查互斥）
    u["cond_all_met"] = _calc_all_conditions_met(u)
    # 标记哪些条件加成是 SSP 专属的（通过能力名称是否在 default abilities 中）
    default_ab_names = {a.get("name") or "" for a in abilities}
    for c in u["conditional_bonuses"]:
        cname = c.get("name") or ""
        c["_ssp_only"] = bool(cname and cname not in default_ab_names)
    u["form_content"] = form_content
    return u


def _series_names(series_ids_raw, primary_id, series_by_id) -> list[dict]:
    """机体/驾驶员所属系列列表（含主系列与多系列归属，按 id 去重）。"""
    seen: set[int] = set()
    out: list[dict] = []

    def add(sid):
        if sid in seen:
            return
        seen.add(sid)
        name = series_by_id.get(sid)
        if name:
            out.append({"id": sid, "name": name})

    if primary_id:
        try:
            add(int(primary_id))
        except (TypeError, ValueError):
            pass
    for sid in _json_list(series_ids_raw):
        try:
            add(int(sid))
        except (TypeError, ValueError):
            continue
    return out


def api_weapon_effects() -> list:
    """全库武器特效去重列表（名称 + 效果文本），供编辑选择器使用。"""
    conn = _conn()
    seen: dict[str, dict] = {}
    for (we,) in conn.execute(
        "SELECT weapon_effects FROM unit_weapon "
        "WHERE weapon_effects NOT IN ('', '[]')"
    ):
        for e in _json_list(we):
            name = (e.get("name") or "").strip()
            if name and name not in seen:
                seen[name] = {
                    "name": name,
                    "desc": (e.get("desc") or "").strip(),
                }
    conn.close()
    return sorted(seen.values(), key=lambda x: x["name"])


def api_abilities() -> list:
    """全库能力去重列表（按 ability_id），供编辑选择器使用。"""
    conn = _conn()
    seen: dict[int, dict] = {}
    for aid, name, desc, atype, traits in conn.execute(
        "SELECT ability_id, name, desc, ability_type, traits "
        "FROM unit_ability WHERE ability_id IS NOT NULL "
        "ORDER BY ability_id"
    ):
        if aid not in seen:
            seen[aid] = {
                "ability_id": aid,
                "name": name or "",
                "desc": desc or "",
                "ability_type": atype,
                "traits": traits or "[]",
            }
    conn.close()
    return sorted(seen.values(), key=lambda x: x["name"])


def api_supporter_panel() -> list:
    """支援角色面板数据：各突破阶段队长技加成% + 满星攻击/HP 固定值。"""
    conn = _conn()
    out = []
    for s in conn.execute(
        "SELECT id, rarity, name, max_attack_addition_value, "
        "max_hp_addition_value FROM supporter ORDER BY rarity DESC, name"
    ):
        pct = 0
        leader_pcts = [0, 0, 0, 0]
        for row in conn.execute(
            "SELECT limit_break_step, traits FROM supporter_skill "
            "WHERE supporter_id = ? AND skill_type = 'leader' "
            "ORDER BY limit_break_step",
            (s["id"],),
        ):
            step = min(max(int(row["limit_break_step"] or 0), 0), 3)
            step_pct = 0
            for t in _json_list(row["traits"]):
                tv = (t.get("trait_content") or {}).get("trait_value") or {}
                try:
                    step_pct = max(step_pct, int(tv.get("value") or 0))
                except (TypeError, ValueError):
                    pass
            leader_pcts[step] = step_pct
            pct = max(pct, step_pct)
        # 缺失的阶段用已有值回填
        last = 0
        for i in range(4):
            if leader_pcts[i]:
                last = leader_pcts[i]
            else:
                leader_pcts[i] = last
        mstep = max(range(4), key=lambda i: leader_pcts[i])
        conds: list[str] = []
        crow = conn.execute(
            "SELECT conditions FROM supporter_skill "
            "WHERE supporter_id = ? AND skill_type = 'leader' "
            "AND limit_break_step = ? LIMIT 1",
            (s["id"], mstep),
        ).fetchone()
        if crow:
            for c in _json_list(crow["conditions"]):
                t = (c.get("text") or "").strip()
                if t and t not in conds:
                    conds.append(t)
        out.append({
            "id": s["id"],
            "rarity": s["rarity"],
            "name": s["name"],
            "leader_pct": pct,
            "leader_pcts": leader_pcts,
            "conds": conds,
            "atk_add": s["max_attack_addition_value"] or 0,
            "hp_add": s["max_hp_addition_value"] or 0,
        })
    conn.close()
    return out


def _unit_pilot_ready(conn) -> bool:
    """unit_pilot 映射表是否已建好（老库或未跑构建脚本时为 False）。"""
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='unit_pilot'"
    ).fetchone()
    return bool(row)


def api_unit_pilot_list(signal: str = "", q: str = "", limit: int = 50,
                        offset: int = 0) -> dict:
    """原作映射表列表（可按 signal 筛选、按机体/驾驶员名搜索）。"""
    conn = _conn()
    if not _unit_pilot_ready(conn):
        conn.close()
        return {"total": 0, "items": [], "needs_build": True}
    where = []
    args = []
    if signal:
        where.append("signal = ?")
        args.append(signal)
    if q:
        like = f"%{_like_escape(q)}%"
        where.append("(unit_name LIKE ? OR pilot_name LIKE ?)")
        args.extend([like, like])
    wsql = (" WHERE " + " AND ".join(where)) if where else ""
    total = conn.execute(
        f"SELECT COUNT(*) FROM unit_pilot{wsql}", args
    ).fetchone()[0]
    rows = conn.execute(
        f"SELECT unit_id, pilot_id, unit_name, pilot_name, score, signal "
        f"FROM unit_pilot{wsql} "
        f"ORDER BY CASE signal WHEN 'manual' THEN -1 WHEN 'active' THEN 0 "
        f"WHEN 'mention' THEN 1 ELSE 2 END, score DESC, unit_id "
        f"LIMIT ? OFFSET ?",
        args + [limit, offset],
    ).fetchall()
    conn.close()
    return {"total": total, "items": [dict(r) for r in rows]}


def api_unit_pilot_edit(payload: dict) -> dict:
    """修正/删除某机体的原作驾驶员映射。pilot_id 为空/0 表示删除。"""
    try:
        unit_id = int(payload.get("unit_id") or 0)
    except (TypeError, ValueError):
        unit_id = 0
    if not unit_id:
        return {"ok": False, "error": "缺少 unit_id"}
    pilot_id = payload.get("pilot_id")
    conn = _write_conn()
    deleted = False
    if pilot_id in (None, 0, "", "0"):
        conn.execute("DELETE FROM unit_pilot WHERE unit_id = ?", (unit_id,))
        deleted = True
    else:
        try:
            pid = int(pilot_id)
        except (TypeError, ValueError):
            conn.close()
            return {"ok": False, "error": "pilot_id 无效"}
        pilot = _one(conn, "SELECT name FROM character WHERE id = ?", (pid,))
        unit = _one(conn, "SELECT name FROM unit WHERE id = ?", (unit_id,))
        if not pilot or not unit:
            conn.close()
            return {"ok": False, "error": "机体或驾驶员不存在"}
        conn.execute(
            "INSERT OR REPLACE INTO unit_pilot "
            "(unit_id, pilot_id, unit_name, pilot_name, score, signal, updated_at) "
            "VALUES (?,?,?,?,?,'manual',?)",
            (unit_id, pid, unit["name"], pilot["name"], 9999,
             time.strftime("%Y-%m-%dT%H:%M:%S%z")),
        )
    conn.commit()
    conn.close()

    # 自动同步这一条到云端（单行 upsert / 删除，毫秒级）；云端不可达不阻塞本地编辑
    synced, sync_msg = False, ""
    try:
        from .cloud import push_unit_pilot_row  # 延迟导入，避免循环依赖

        res = push_unit_pilot_row(unit_id)
        synced = bool(res.get("ok"))
        sync_msg = res.get("message", "")
        if not synced and str(res.get("message", "")).startswith("未设置"):
            sync_msg = ""  # 未配置云端属正常情况，不打扰用户
    except Exception as exc:
        sync_msg = f"云端同步失败：{exc}"
    return {"ok": True, "deleted": deleted, "synced": synced, "sync_message": sync_msg}


_UNIT_STAT_KEYS = ("hp", "en", "attack", "defense", "mobility", "movement")
_UNIT_STAT_LABELS = {
    "hp": "HP", "en": "EN", "attack": "攻击", "defense": "防御",
    "mobility": "机动", "movement": "移动",
}
_TERRAIN_KEYS = ("space", "atmospheric", "ground", "surface", "underwater")
_TERRAIN_LABELS = {
    "space": "宇宙", "atmospheric": "大气圈", "ground": "地面",
    "surface": "水面", "underwater": "水中",
}

_CHAR_STAT_KEYS = ("ranged", "melee", "defense", "reaction", "awaken")
_CHAR_STAT_LABELS = {
    "ranged": "射击", "melee": "格斗", "defense": "防御",
    "reaction": "反应", "awaken": "觉醒",
}


def _clean_int(value, field: str, minimum=0) -> int:
    try:
        v = int(value)
    except (TypeError, ValueError):
        raise ValueError(f"{field} 必须是整数") from None
    if v < minimum:
        raise ValueError(f"{field} 不能小于 {minimum}")
    return v


def _opt_int(value):
    """可空整数：None/空串 -> None，否则 int(value)。"""
    try:
        if value is None or str(value).strip() == "":
            return None
        return int(value)
    except (TypeError, ValueError):
        return None


def _opt_bool(value):
    """可空布尔：None/空串 -> None，否则 1/0。"""
    v = _opt_int(value)
    return None if v is None else (1 if v else 0)


def _trim_content(values) -> str:
    """把技能/能力一行字段压成展示文本（截断长描述）。"""
    parts = []
    for v in values:
        if v is None:
            continue
        s = str(v)
        if not s or s == "[]":
            continue
        parts.append(s[:80] + ("…" if len(s) > 80 else ""))
    return " · ".join(parts) if parts else "—"


def api_unit_edit(payload: dict, preview: bool = True) -> dict:
    """机体编辑：校验 + 差异对比；preview=False 时写库并记录 edit_log。"""
    unit_id = _clean_int(payload.get("unit_id"), "unit_id")
    conn = _write_conn()
    row = conn.execute("SELECT * FROM unit WHERE id = ?", (unit_id,)).fetchone()
    u = dict(row) if row else None
    if not u:
        conn.close()
        return {"ok": False, "error": "机体不存在"}
    weapons = [dict(w) for w in conn.execute(
        "SELECT * FROM unit_weapon WHERE unit_id = ? ORDER BY sort",
        (unit_id,),
    ).fetchall()]
    abilities = [dict(a) for a in conn.execute(
        "SELECT * FROM unit_ability WHERE unit_id = ? ORDER BY sort",
        (unit_id,),
    ).fetchall()]
    tags_now = _json_list(u["tags"])
    is_ult = ULTIMATE_TAG in tags_now
    rarity = u["rarity"] or 5

    diff: list[dict] = []

    def add_diff(section: str, field: str, old, new) -> None:
        diff.append({
            "section": section,
            "field": field,
            "old": old,
            "new": new,
        })

    # ---- 类型 ----
    role = _clean_int(payload.get("role"), "类型")
    if role not in (1, 2, 3):
        conn.close()
        return {"ok": False, "error": "类型只能为 1=攻击型 / 2=耐久型 / 3=支援型"}
    if role != (u["role"] or 0):
        add_diff("机体", "类型",
                 ROLE_NAMES.get(u["role"], u["role"]),
                 ROLE_NAMES.get(role, role))

    # ---- 0星满级属性 ----
    max_stats = payload.get("max_stats") or {}
    stats_new: dict[str, int] = {}
    for key in _UNIT_STAT_KEYS:
        if key not in max_stats:
            conn.close()
            return {"ok": False, "error": f"缺少属性 {key}"}
        stats_new[key] = _clean_int(max_stats[key], _UNIT_STAT_LABELS[key])
    for key in _UNIT_STAT_KEYS:
        old = u.get(f"max_{key}") or 0
        if stats_new[key] != old:
            add_diff("属性", f"{_UNIT_STAT_LABELS[key]}（0星满级）", old, stats_new[key])

    # ---- SP / SSP（仅非 UR 且非终极）----
    sp_new = ssp_new = None
    if rarity < 5 and not is_ult:
        if "sp_stats" in payload:
            sp_new = {}
            for key in _UNIT_STAT_KEYS:
                if key in payload["sp_stats"]:
                    sp_new[key] = _clean_int(
                        payload["sp_stats"][key], f"SP {_UNIT_STAT_LABELS[key]}"
                    )
                    old = u.get(f"sp_max_{key}")
                    if sp_new[key] != (old or 0):
                        add_diff("属性", f"SP {_UNIT_STAT_LABELS[key]}（满级）",
                                 old or 0, sp_new[key])
        if "ssp_stats" in payload:
            ssp_new = {}
            for key in _UNIT_STAT_KEYS:
                if key in payload["ssp_stats"]:
                    ssp_new[key] = _clean_int(
                        payload["ssp_stats"][key], f"SSP {_UNIT_STAT_LABELS[key]}"
                    )
                    old = u.get(f"ssp_max_{key}")
                    if ssp_new[key] != (old or 0):
                        add_diff("属性", f"SSP {_UNIT_STAT_LABELS[key]}（满级）",
                                 old or 0, ssp_new[key])

    # ---- 地形 ----
    terrain = payload.get("terrain") or {}
    terrain_new: dict[str, int] = {}
    for key in _TERRAIN_KEYS:
        if key not in terrain:
            conn.close()
            return {"ok": False, "error": f"缺少地形 {key}"}
        v = _clean_int(terrain[key], _TERRAIN_LABELS[key])
        if v > 5:
            conn.close()
            return {"ok": False, "error": f"{_TERRAIN_LABELS[key]} 适性不能超过 5"}
        terrain_new[key] = v
    terrain_old = _json_dict(u["terrain"])
    for key in _TERRAIN_KEYS:
        if terrain_new[key] != (terrain_old.get(key) or 0):
            add_diff("地形", _TERRAIN_LABELS[key],
                     terrain_old.get(key) or 0, terrain_new[key])

    # ---- 标签 ----
    tags_new = [str(t) for t in (payload.get("tags") or []) if str(t).strip()]
    tags_new = list(dict.fromkeys(tags_new))
    if is_ult and ULTIMATE_TAG not in tags_new:
        conn.close()
        return {"ok": False, "error": "「终极」标签不可删除"}
    removed = [t for t in tags_now if t not in tags_new]
    added = [t for t in tags_new if t not in tags_now]
    if removed:
        add_diff("标签", "删除", "、".join(removed), "")
    if added:
        add_diff("标签", "添加", "", "、".join(added))

    # ---- 武器 ----
    weapon_payload = {str(w.get("weapon_id")): w for w in (payload.get("weapons") or [])}
    weapon_rows = {str(w["weapon_id"]): w for w in weapons}
    missing_w = [wid for wid in weapon_payload if wid not in weapon_rows]
    if missing_w:
        conn.close()
        return {"ok": False, "error": f"包含不存在的武器: {missing_w}"}
    weapons_new: list[dict] = []
    for wid, wrow in weapon_rows.items():
        pw = weapon_payload.get(wid)
        if not pw:
            continue
        raw_aattr = pw.get("attack_attr")
        if isinstance(raw_aattr, list):
            attack_attr = [int(x) for x in raw_aattr if str(x).isdigit()]
        elif isinstance(raw_aattr, str) and raw_aattr.strip().startswith("["):
            try:
                attack_attr = [int(x) for x in json.loads(raw_aattr)]
            except (ValueError, json.JSONDecodeError):
                attack_attr = []
        elif raw_aattr in (None, "", 0, "0"):
            attack_attr = []
        else:
            attack_attr = [int(raw_aattr)]
        attack_attr = list(dict.fromkeys(attack_attr))
        if any(x not in (1, 2, 3, 7) for x in attack_attr):
            conn.close()
            return {"ok": False, "error": "类别只能包含 射击/格斗/特殊/EX"}
        attrs = [int(x) for x in (pw.get("weapon_attrs") or []) if str(x).isdigit()]
        attrs = list(dict.fromkeys(attrs))
        if any(x not in (1, 2, 3) for x in attrs):
            conn.close()
            return {"ok": False, "error": f"多伤害集合只能包含 实弹/光束/特殊"}
        rmin = _clean_int(pw.get("range_min"), "射程下限")
        rmax = _clean_int(pw.get("range_max"), "射程上限")
        if rmin > rmax:
            conn.close()
            return {"ok": False, "error": "射程下限不能大于上限"}
        fields = {
            "attack_attr": json.dumps(attack_attr, ensure_ascii=False),
            "weapon_attrs": json.dumps(attrs, ensure_ascii=False),
            "range_min": rmin, "range_max": rmax,
        }
        for base in ("power", "en", "hit", "crit"):
            lv5 = _clean_int(pw.get(f"{base}_lv5"), f"{base}_lv5")
            lv9 = None
            if pw.get(f"{base}_lv9") not in (None, ""):
                lv9 = _clean_int(pw[f"{base}_lv9"], f"{base}_lv9")
            fields[f"{base}_lv5"] = lv5
            if lv9 is not None:
                fields[f"{base}_lv9"] = lv9
            if base == "hit" and lv5 > 150:
                conn.close()
                return {"ok": False, "error": "命中不能超过 150"}
            if base == "crit" and lv5 > 100:
                conn.close()
                return {"ok": False, "error": "暴击不能超过 100"}
        effects = payload_effects = pw.get("weapon_effects") or []
        slots = []
        for i, e in enumerate(payload_effects, 1):
            slots.append({
                "slot": i,
                "name": (e.get("name") or "").strip(),
                "desc": (e.get("desc") or "").strip(),
            })
        fields["weapon_effects"] = json.dumps(slots, ensure_ascii=False)
        old_row = {k: wrow[k] for k in fields}
        old_row["weapon_attrs"] = (
            wrow["weapon_attrs"] or "[]"
        )
        old_effects = _json_list(wrow["weapon_effects"])
        changed = []
        for fk, fv in fields.items():
            ov = old_row.get(fk)
            if fk == "weapon_effects":
                ov = json.dumps(old_effects, ensure_ascii=False)
            elif fk == "weapon_attrs":
                pass
            if str(ov) != str(fv):
                changed.append((fk, ov, fv))
        if changed:
            add_diff("武器", f"{wrow['name']}", "、".join(
                f"{c[0]}: {c[1]}" for c in changed
            ), "、".join(f"{c[0]}: {c[2]}" for c in changed))
        weapons_new.append({"weapon_id": wid, **fields})

    # ---- 能力 ----
    # 能力是"全量替换"语义：payload 必须显式携带完整列表。
    # 若整个键缺失（而非空列表），说明调用方只发了部分字段，此时按空列表
    # 处理会把已有能力静默删光——直接拒绝，避免不可逆的数据丢失。
    if "abilities" not in payload:
        conn.close()
        return {"ok": False, "error": "缺少 abilities 字段：能力为全量替换，"
                                     "需显式提交完整列表（清空请传 []）"}
    abilities_new = payload["abilities"] or []
    seen_aids = set()
    for a in abilities_new:
        aid = _clean_int(a.get("ability_id"), "能力", minimum=0)
        if aid in seen_aids:
            conn.close()
            return {"ok": False, "error": f"能力重复: {aid}"}
        seen_aids.add(aid)
    old_aids = [a["ability_id"] for a in abilities]
    new_aids = [int(a["ability_id"]) for a in abilities_new]
    if set(old_aids) != set(new_aids):
        add_diff("能力", "列表",
                 f"{len(old_aids)} 个（{'、'.join(map(str, old_aids))}）",
                 f"{len(new_aids)} 个（{'、'.join(map(str, new_aids))}）")

    if preview:
        conn.close()
        return {"ok": True, "diff": diff, "changed": len(diff) > 0}

    # ---- 写库 ----
    try:
        conn.execute(
            "UPDATE unit SET role=?, max_hp=?, max_en=?, max_attack=?, "
            "max_defense=?, max_mobility=?, max_movement=?, terrain=?, tags=? "
            "WHERE id=?",
            (role, stats_new["hp"], stats_new["en"], stats_new["attack"],
             stats_new["defense"], stats_new["mobility"], stats_new["movement"],
             json.dumps(terrain_new, ensure_ascii=False),
             json.dumps(tags_new, ensure_ascii=False), unit_id),
        )
        if sp_new:
            conn.execute(
                "UPDATE unit SET sp_max_hp=?, sp_max_en=?, sp_max_attack=?, "
                "sp_max_defense=?, sp_max_mobility=?, sp_max_movement=? WHERE id=?",
                (sp_new["hp"], sp_new["en"], sp_new["attack"],
                 sp_new["defense"], sp_new["mobility"], sp_new["movement"],
                 unit_id),
            )
        if ssp_new:
            conn.execute(
                "UPDATE unit SET ssp_max_hp=?, ssp_max_en=?, ssp_max_attack=?, "
                "ssp_max_defense=?, ssp_max_mobility=?, ssp_max_movement=? WHERE id=?",
                (ssp_new["hp"], ssp_new["en"], ssp_new["attack"],
                 ssp_new["defense"], ssp_new["mobility"], ssp_new["movement"],
                 unit_id),
            )
        for w in weapons_new:
            conn.execute(
                "UPDATE unit_weapon SET attack_attr=?, "
                "weapon_attrs=?, range_min=?, range_max=?, power_lv5=?, en_lv5=?, "
                "hit_lv5=?, crit_lv5=?, power_lv9=?, en_lv9=?, hit_lv9=?, "
                "crit_lv9=?, weapon_effects=? WHERE weapon_id=?",
                (w["attack_attr"], w["weapon_attrs"],
                 w["range_min"], w["range_max"], w["power_lv5"], w["en_lv5"],
                 w["hit_lv5"], w["crit_lv5"], w.get("power_lv9"), w.get("en_lv9"),
                 w.get("hit_lv9"), w.get("crit_lv9"), w["weapon_effects"],
                 w["weapon_id"]),
            )
        conn.execute("DELETE FROM unit_ability WHERE unit_id = ?", (unit_id,))
        for i, a in enumerate(abilities_new):
            traits_raw = a.get("traits") or []
            if isinstance(traits_raw, str):
                try:
                    traits_raw = json.loads(traits_raw or "[]")
                except json.JSONDecodeError:
                    traits_raw = []
            conn.execute(
                "INSERT INTO unit_ability (unit_id, ability_id, sort, name, "
                "desc, ability_type, traits) VALUES (?,?,?,?,?,?,?)",
                (unit_id, a["ability_id"], i + 1, a.get("name") or "",
                 a.get("desc") or "", a.get("ability_type"),
                 json.dumps(traits_raw, ensure_ascii=False)),
            )
        now = time.strftime("%Y-%m-%d %H:%M:%S")
        for item in diff:
            conn.execute(
                "INSERT INTO unit_edit_log (unit_id, field, old_value, "
                "new_value, edited_at, source) VALUES (?,?,?,?,?,?)",
                (unit_id, f"{item['section']}·{item['field']}",
                 str(item["old"]), str(item["new"]), now, "web"),
            )
        conn.commit()
    except sqlite3.Error as exc:
        conn.rollback()
        conn.close()
        return {"ok": False, "error": f"写入失败: {exc}"}
    conn.close()
    return {"ok": True, "diff": diff, "message": "已保存到本地"}


def _ensure_team_tables(conn) -> None:
    """幂等补建组队相关表（老库不会自动跑 SCHEMA）。"""
    conn.executescript(
        "CREATE TABLE IF NOT EXISTS team ("
        "  team_id TEXT PRIMARY KEY,"
        "  name TEXT,"
        "  payload TEXT NOT NULL,"
        "  updated_at TEXT);"
        "CREATE INDEX IF NOT EXISTS idx_team_updated ON team(updated_at);"
        "CREATE TABLE IF NOT EXISTS team_config ("
        "  gkey TEXT PRIMARY KEY,"
        "  payload TEXT NOT NULL,"
        "  updated_at TEXT);"
    )


# ---------------------------------------------------------------------------
# 组队（team / team_config）读写：前端 localStorage 改为后端持久化 + 自动上云
# ---------------------------------------------------------------------------
def api_team_list() -> dict:
    """返回所有队伍 + 全局配置（bench/customEnemy）。"""
    conn = _write_conn()
    try:
        rows = conn.execute(
            "SELECT team_id, name, payload, updated_at FROM team ORDER BY updated_at"
        ).fetchall()
        cfg = conn.execute(
            "SELECT gkey, payload, updated_at FROM team_config WHERE gkey='default'"
        ).fetchone()
    finally:
        conn.close()
    teams = []
    for r in rows:
        try:
            payload = json.loads(r["payload"]) if r["payload"] else {}
        except (ValueError, TypeError):
            payload = {}
        teams.append({
            "team_id": r["team_id"], "name": r["name"] or "",
            "payload": payload, "updated_at": r["updated_at"],
        })
    config = None
    if cfg:
        try:
            cp = json.loads(cfg["payload"]) if cfg["payload"] else {}
        except (ValueError, TypeError):
            cp = {}
        config = {"gkey": cfg["gkey"], "payload": cp, "updated_at": cfg["updated_at"]}
    return {"ok": True, "teams": teams, "config": config}


def api_team_save(payload: dict) -> dict:
    """保存/更新一个队伍（upsert），并自动单条上云。"""
    team_id = (payload.get("team_id") or "").strip()
    if not team_id:
        return {"ok": False, "error": "缺少 team_id"}
    data = payload.get("data") or {}
    name = payload.get("name") or ""
    payload_json = json.dumps(data, ensure_ascii=False)
    now = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    conn = _write_conn()
    try:
        conn.execute(
            "INSERT OR REPLACE INTO team (team_id, name, payload, updated_at) "
            "VALUES (?,?,?,?)",
            (team_id, name, payload_json, now),
        )
        conn.commit()
    finally:
        conn.close()
    synced, sync_msg = False, ""
    try:
        from .cloud import push_team_row  # 延迟导入，避免循环依赖

        res = push_team_row(team_id)
        synced = bool(res.get("ok"))
        sync_msg = res.get("message", "")
    except Exception as exc:
        sync_msg = f"云端同步失败：{exc}"
    return {"ok": True, "synced": synced, "sync_message": sync_msg}


def api_team_delete(payload: dict) -> dict:
    """删除一个队伍，并同步从云端删除。"""
    team_id = (payload.get("team_id") or "").strip()
    if not team_id:
        return {"ok": False, "error": "缺少 team_id"}
    conn = _write_conn()
    try:
        conn.execute("DELETE FROM team WHERE team_id = ?", (team_id,))
        conn.commit()
    finally:
        conn.close()
    synced, sync_msg = False, ""
    try:
        from .cloud import push_team_row

        res = push_team_row(team_id)
        synced = bool(res.get("ok"))
        sync_msg = res.get("message", "")
    except Exception as exc:
        sync_msg = f"云端同步失败：{exc}"
    return {"ok": True, "synced": synced, "sync_message": sync_msg}


def api_team_config(payload: dict) -> dict:
    """保存全局配置（bench/customEnemy），并自动上云。"""
    cp = {
        "bench": payload.get("bench", "low"),
        "customEnemy": payload.get("customEnemy")
        or {"unit_defense": 1060, "character_defense": 109},
    }
    payload_json = json.dumps(cp, ensure_ascii=False)
    now = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    conn = _write_conn()
    try:
        conn.execute(
            "INSERT OR REPLACE INTO team_config (gkey, payload, updated_at) "
            "VALUES ('default',?,?)",
            (payload_json, now),
        )
        conn.commit()
    finally:
        conn.close()
    synced, sync_msg = False, ""
    try:
        from .cloud import push_team_config_row

        res = push_team_config_row("default")
        synced = bool(res.get("ok"))
        sync_msg = res.get("message", "")
    except Exception as exc:
        sync_msg = f"云端同步失败：{exc}"
    return {"ok": True, "synced": synced, "sync_message": sync_msg}


# ---------- 组队：按已拥有支援角色分堆选机体 ----------


def _bucket_csv(value) -> str:
    """把 list/tuple/set 或逗号串统一成逗号串，供既有筛选函数复用。"""
    if isinstance(value, (list, tuple, set)):
        return ",".join(str(x) for x in value if x not in (None, ""))
    return str(value or "").strip()


def _bucket_int(value, default=0) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


def _effect_base(name) -> str:
    """去掉等级尾缀，便于把 LV3/LV4 的同一种特效合并统计。"""
    return re.sub(r"\s*LV\d+\s*$", "", str(name or "")).strip()


def _support_group_hits_unit(unit: dict, groups: list[dict]) -> bool:
    """判断一台机体是否满足支援角色的某个队长技能条件分支。"""
    if not groups:
        return True
    unit_tags = set(unit.get("tags") or [])
    unit_series = {
        _bucket_int(x) for x in (unit.get("series_ids") or [])
        if str(x).strip().isdigit()
    }
    for group in groups:
        want_tags = {t for t in (group.get("tags") or []) if t}
        want_series = {
            _bucket_int(s.get("id"))
            for s in (group.get("series") or [])
            if str(s.get("id") or "").strip().isdigit()
        }
        if not want_tags and not want_series:
            return True
        mode = group.get("mode") or "single"
        if mode == "and":
            tag_ok = not want_tags or want_tags <= unit_tags
            series_ok = not want_series or want_series <= unit_series
            if tag_ok and series_ok:
                return True
        else:
            if (want_tags & unit_tags) or (want_series & unit_series):
                return True
    return False


def api_support_buckets(payload: dict) -> dict:
    """按关卡限定筛选机体，并按玩家已拥有的支援角色分堆返回可选机体。

    只做汇总与匹配，不写库。前端拿到结果后由用户多选并生成队伍草稿。
    """
    tags = _bucket_csv(payload.get("tags"))
    series = _bucket_csv(payload.get("series"))
    exclude = _bucket_csv(payload.get("exclude"))
    q = str(payload.get("q") or "").strip()
    type_ = str(payload.get("type") or "").strip()
    rarity = _bucket_csv(payload.get("rarities")) or str(payload.get("rarity") or "").strip()
    wfx = _bucket_csv(payload.get("wfx"))
    tag_mode = str(payload.get("tag_mode") or "any")
    wfx_mode = str(payload.get("wfx_mode") or "any")
    match = str(payload.get("match") or "and")
    limit = min(max(_bucket_int(payload.get("limit"), 120), 1), 200)

    base = api_picker(
        "units", q, "library", rarity, type_, series, tags, tag_mode,
        "rarity", "desc", limit, 0,
        acq="", wfx=wfx, wfx_mode=wfx_mode,
        skills="", skill_mode="any", support="",
        exclude=exclude, match=match, cond="", form="", full_cond=False,
    )
    units = [dict(u) for u in (base.get("items") or [])]

    # 可选：按关卡对驾驶员的系列/词条限制反查机体（使用原作/人工映射驾驶员）
    pilot_series = _bucket_csv(payload.get("pilot_series"))
    pilot_tags = _bucket_csv(payload.get("pilot_tags"))
    pilot_tag_mode = str(payload.get("pilot_tag_mode") or "any")
    if (pilot_series or pilot_tags) and units:
        wanted_series = {_bucket_int(x) for x in pilot_series.split(",") if x.strip().isdigit()}
        wanted_tags = {t for t in pilot_tags.split(",") if t.strip()}
        conn = _conn()
        try:
            pilot_rows = _all(
                conn,
                "SELECT id, tags, series_id, series_ids FROM character",
            )
        finally:
            conn.close()
        pilot_by_id = {_bucket_int(r.get("id")): dict(r) for r in pilot_rows}
        kept = []
        for unit in units:
            assoc = pairing.canonical_assoc(unit_id=_bucket_int(unit.get("id")))
            pilot = (assoc or {}).get("pilot") or {}
            row = pilot_by_id.get(_bucket_int(pilot.get("id")))
            if not row:
                continue
            tags = set(_json_list(row.get("tags")))
            series = {_bucket_int(x) for x in _json_list(row.get("series_ids"))}
            if not series and row.get("series_id"):
                series.add(_bucket_int(row["series_id"]))
            series_ok = not wanted_series or bool(wanted_series & series)
            if pilot_tag_mode == "all":
                tags_ok = not wanted_tags or wanted_tags <= tags
            else:
                tags_ok = not wanted_tags or bool(wanted_tags & tags)
            if series_ok and tags_ok:
                unit["canonical_pilot"] = {
                    "id": _bucket_int(pilot.get("id")),
                    "name": pilot.get("name") or "",
                    "rarity": pilot.get("rarity") or 0,
                    "role": pilot.get("role") or 0,
                    "role_label": pilot.get("role_label") or "",
                }
                kept.append(unit)
        units = kept

    # 批量取武器，避免逐台请求 /api/units/{id}
    weapon_rows: dict[int, list[dict]] = {}
    ids = [_bucket_int(u.get("id")) for u in units if u.get("id")]
    if ids:
        placeholders = ",".join("?" for _ in ids)
        conn = _conn()
        try:
            rows = _all(
                conn,
                f"SELECT * FROM unit_weapon WHERE unit_id IN ({placeholders}) "
                "ORDER BY unit_id, sort",
                ids,
            )
        finally:
            conn.close()
        for row in rows:
            weapon_rows.setdefault(_bucket_int(row.get("unit_id")), []).append(dict(row))

    for unit in units:
        uid = _bucket_int(unit.get("id"))
        weapons = []
        for row in weapon_rows.get(uid, []):
            try:
                effects = json.loads(row.get("weapon_effects") or "[]")
            except (TypeError, ValueError, json.JSONDecodeError):
                effects = []
            effect_names = [
                str(e.get("name")) for e in effects
                if isinstance(e, dict) and e.get("name")
            ]
            try:
                attrs = [
                    _bucket_int(x) for x in json.loads(row.get("weapon_attrs") or "[]")
                    if str(x).strip().isdigit()
                ]
            except (TypeError, ValueError, json.JSONDecodeError):
                attrs = []
            if not attrs and row.get("weapon_attr"):
                attrs = [_bucket_int(row["weapon_attr"])]
            is_map = str(row.get("map_weapon_range") or "") not in ("", "null", "0")
            weapons.append({
                "weapon_id": _bucket_int(row.get("weapon_id")),
                "name": row.get("name") or "—",
                "power": _bucket_int(row.get("power_lv5")) or _bucket_int(row.get("power")),
                "range": _bucket_int(row.get("range_max")),
                "attrs": attrs,
                "attrs_label": "、".join(WEAPON_ATTR.get(a, f"#{a}") for a in attrs) or "—",
                "effects": effect_names,
                "effect_names": [_effect_base(n) for n in effect_names],
                "is_map": is_map,
            })
        usable = [w for w in weapons if not w["is_map"]] or weapons
        top = max(usable, key=lambda w: (w["power"], w["range"])) if usable else None
        unit["top_weapon"] = top
        unit["max_range"] = max((w["range"] for w in usable), default=0)
        unit["damage_types"] = sorted({
            WEAPON_ATTR.get(a, f"#{a}") for w in usable for a in w["attrs"]
        })
        unit["effects"] = sorted({
            name for w in weapons for name in w["effect_names"]
        })

    role_counts = Counter(u.get("role_label") or "—" for u in units)
    effect_counts = Counter(name for u in units for name in u["effects"])
    damage_counts = Counter(t for u in units for t in u["damage_types"])
    tag_counts = Counter(t for u in units for t in (u.get("tags") or []) if t)
    role_order = [ROLE_NAMES[i] for i in (1, 2, 3) if ROLE_NAMES.get(i) in role_counts]
    role_order += sorted(k for k in role_counts if k not in role_order)
    summary = {
        "total": len(units),
        "roles": [{"name": k, "count": role_counts[k]} for k in role_order],
        "effects": [
            {"name": k, "count": v} for k, v in effect_counts.most_common(30)
        ],
        "damage_types": [
            {"name": k, "count": v} for k, v in damage_counts.most_common()
        ],
        "tags": [
            {"name": k, "count": v} for k, v in tag_counts.most_common(80)
        ],
    }

    buckets = []
    seen_supporters: set[int] = set()
    for raw_id in (payload.get("supporter_ids") or []):
        sid = _bucket_int(raw_id)
        if not sid or sid in seen_supporters:
            continue
        seen_supporters.add(sid)
        detail = api_supporter_detail(sid)
        if not detail:
            continue
        groups = detail.get("cond_groups") or []
        hit_ids = [
            _bucket_int(u["id"]) for u in units
            if _support_group_hits_unit(u, groups)
        ]
        buckets.append({
            "id": sid,
            "name": detail.get("name") or f"支援角色{sid}",
            "rarity": detail.get("rarity") or 0,
            "leader_pct": detail.get("leader_pct") or 0,
            "conditions": [{
                "text": g.get("text") or "",
                "mode": g.get("mode") or "single",
                "tags": g.get("tags") or [],
                "series": [s.get("name") for s in (g.get("series") or []) if s.get("name")],
            } for g in groups],
            "unit_ids": hit_ids,
            "count": len(hit_ids),
        })
    buckets.sort(key=lambda b: (-_bucket_int(b["leader_pct"]), -_bucket_int(b["rarity"]), b["id"]))

    return {
        "ok": True,
        "units": units,
        "summary": summary,
        "buckets": buckets,
        "total": len(units),
    }


def _ensure_char_edit_log(conn) -> None:
    conn.executescript(
        "CREATE TABLE IF NOT EXISTS character_edit_log ("
        "  id INTEGER PRIMARY KEY AUTOINCREMENT,"
        "  character_id INTEGER,"
        "  field TEXT,"
        "  old_value TEXT,"
        "  new_value TEXT,"
        "  edited_at TEXT,"
        "  source TEXT);"
        "CREATE INDEX IF NOT EXISTS idx_char_edit_log_char "
        "ON character_edit_log(character_id);"
    )


def api_character_edit(payload: dict, preview: bool = True) -> dict:
    """驾驶员编辑：校验 + 差异对比；preview=False 时写库并记录 edit_log。"""
    char_id = _clean_int(payload.get("character_id"), "character_id")
    conn = _write_conn()
    row = conn.execute(
        "SELECT * FROM character WHERE id = ?", (char_id,)
    ).fetchone()
    c = dict(row) if row else None
    if not c:
        conn.close()
        return {"ok": False, "error": "驾驶员不存在"}
    diff: list[dict] = []

    def add_diff(section: str, field: str, old, new) -> None:
        diff.append({"section": section, "field": field, "old": old, "new": new})

    # ---- 类型 / 稀有度 / 描述 ----
    role = _clean_int(payload.get("role"), "类型")
    if role not in (1, 2, 3):
        conn.close()
        return {"ok": False, "error": "类型只能为 1=攻击型 / 2=耐久型 / 3=支援型"}
    rarity = _clean_int(payload.get("rarity"), "稀有度", minimum=1)
    if rarity not in CHAR_LEVEL_CAPS:
        conn.close()
        return {"ok": False, "error": "稀有度只能为 1~5"}
    desc = str(payload.get("desc") or "")
    if role != (c["role"] or 0):
        add_diff("驾驶员", "类型",
                 ROLE_NAMES.get(c["role"], c["role"]),
                 ROLE_NAMES.get(role, role))
    if rarity != (c["rarity"] or 0):
        add_diff("驾驶员", "稀有度", c["rarity"] or 0, rarity)
    if str(c.get("desc") or "") != desc:
        add_diff("驾驶员", "描述", c.get("desc") or "", desc)

    # ---- 标签 ----
    tags_now = [str(t) for t in _json_list(c["tags"])]
    tags_new = [str(t).strip() for t in (payload.get("tags") or []) if str(t).strip()]
    tags_new = list(dict.fromkeys(tags_new))
    removed = [t for t in tags_now if t not in tags_new]
    added = [t for t in tags_new if t not in tags_now]
    if removed:
        add_diff("标签", "删除", "、".join(removed), "")
    if added:
        add_diff("标签", "添加", "", "、".join(added))

    # ---- 满级属性（默认形态 + SP 形态）----
    stats = payload.get("stats") or {}
    def_stats = stats.get("default") or {}
    sp_stats = stats.get("sp")
    max_new: dict[str, int] = {}
    for key in _CHAR_STAT_KEYS:
        if key not in def_stats:
            conn.close()
            return {"ok": False, "error": f"缺少属性 {_CHAR_STAT_LABELS[key]}"}
        max_new[key] = _clean_int(def_stats[key], _CHAR_STAT_LABELS[key])
    for key in _CHAR_STAT_KEYS:
        old = c.get(f"max_{key}") or 0
        if max_new[key] != old:
            add_diff("属性", f"{_CHAR_STAT_LABELS[key]}（满级）", old, max_new[key])
    has_sp = rarity < 5
    sp_new: dict[str, int] | None = None
    if has_sp:
        if sp_stats is None:
            conn.close()
            return {"ok": False, "error": "缺少 SP 满级属性"}
        sp_new = {}
        for key in _CHAR_STAT_KEYS:
            if key not in sp_stats:
                conn.close()
                return {"ok": False, "error": f"缺少 SP {_CHAR_STAT_LABELS[key]}"}
            sp_new[key] = _clean_int(sp_stats[key], f"SP {_CHAR_STAT_LABELS[key]}")
        for key in _CHAR_STAT_KEYS:
            old = c.get(f"sp_max_{key}") or 0
            if sp_new[key] != old:
                add_diff("属性", f"SP {_CHAR_STAT_LABELS[key]}（满级）",
                         old, sp_new[key])

    # ---- 技能 / 能力列表差异 ----
    def content_of(item: dict, fields) -> tuple:
        return tuple(item.get(f) for f in fields)

    def list_diff(section: str, old_items: list, new_items: list,
                  keyname: str, label: str, fields) -> None:
        def mapit(items):
            out: dict = {}
            n = 0
            for it in items:
                k = it.get(keyname)
                if k not in (None, ""):
                    out[f"id:{k}"] = it
                else:
                    n += 1
                    out[f"new:{n}"] = it
            return out

        om, nm = mapit(old_items), mapit(new_items)
        for k in om.keys() | nm.keys():
            o, nn = om.get(k), nm.get(k)
            if o is None:
                add_diff(section, f"新增「{label(nn)}」", "—", "新增")
            elif nn is None:
                add_diff(section, f"删除「{label(o)}」", "存在", "删除")
            elif content_of(o, fields) != content_of(nn, fields):
                add_diff(section, f"修改「{label(nn)}」",
                         _trim_content(content_of(o, fields)),
                         _trim_content(content_of(nn, fields)))

    old_skills = [dict(r) for r in conn.execute(
        "SELECT * FROM character_skill WHERE character_id = ? ORDER BY sort",
        (char_id,)).fetchall()]
    old_abilities = [dict(r) for r in conn.execute(
        "SELECT * FROM character_ability WHERE character_id = ? ORDER BY sort",
        (char_id,)).fetchall()]
    new_skills = [dict(s) for s in (payload.get("skills") or [])]
    new_abilities = [dict(a) for a in (payload.get("abilities") or [])]
    skill_fields = ("character_skill_id", "level", "name", "desc", "sp",
                    "duration", "is_auto_usage", "auto_usage_priority", "traits")
    ability_fields = ("ability_id", "level", "name", "desc", "ability_type",
                      "traits")
    list_diff("技能", old_skills, new_skills, "character_skill_id",
              lambda s: s.get("name") or s.get("character_skill_id") or "技能",
              skill_fields)
    list_diff("能力", old_abilities, new_abilities, "ability_id",
              lambda a: a.get("name") or a.get("ability_id") or "能力",
              ability_fields)

    if preview:
        conn.close()
        return {"ok": True, "diff": diff, "changed": len(diff) > 0}

    # ---- 写库 ----
    _ensure_char_edit_log(conn)  # 事务前补表，保证编辑写入原子提交
    try:
        conn.execute(
            "UPDATE character SET role=?, rarity=?, desc=?, tags=?, "
            "max_ranged=?, max_melee=?, max_defense=?, max_reaction=?, max_awaken=?, "
            "sp_max_ranged=?, sp_max_melee=?, sp_max_defense=?, "
            "sp_max_reaction=?, sp_max_awaken=? WHERE id=?",
            (role, rarity, desc,
             json.dumps(tags_new, ensure_ascii=False),
             max_new["ranged"], max_new["melee"], max_new["defense"],
             max_new["reaction"], max_new["awaken"],
             (sp_new["ranged"] if sp_new else c.get("sp_max_ranged")),
             (sp_new["melee"] if sp_new else c.get("sp_max_melee")),
             (sp_new["defense"] if sp_new else c.get("sp_max_defense")),
             (sp_new["reaction"] if sp_new else c.get("sp_max_reaction")),
             (sp_new["awaken"] if sp_new else c.get("sp_max_awaken")),
             char_id),
        )
        conn.execute("DELETE FROM character_skill WHERE character_id = ?", (char_id,))
        for i, sk in enumerate(new_skills):
            conn.execute(
                "INSERT INTO character_skill (character_id, character_skill_id, "
                "sort, level, name, desc, sp, duration, is_auto_usage, "
                "auto_usage_priority, traits, is_sp) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (char_id, _opt_int(sk.get("character_skill_id")), i + 1,
                 _opt_int(sk.get("level")), sk.get("name") or "",
                 sk.get("desc") or "", _opt_int(sk.get("sp")),
                 _opt_int(sk.get("duration")), _opt_bool(sk.get("is_auto_usage")),
                 _opt_int(sk.get("auto_usage_priority")), sk.get("traits") or "[]",
                 _opt_int(sk.get("is_sp")) if sk.get("is_sp") is not None else 0),
            )
        conn.execute("DELETE FROM character_ability WHERE character_id = ?", (char_id,))
        for i, ab in enumerate(new_abilities):
            conn.execute(
                "INSERT INTO character_ability (character_id, ability_id, sort, "
                "level, name, desc, ability_type, traits, is_sp) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (char_id, _opt_int(ab.get("ability_id")), i + 1,
                 _opt_int(ab.get("level")), ab.get("name") or "",
                 ab.get("desc") or "", _opt_int(ab.get("ability_type")),
                 ab.get("traits") or "[]",
                 _opt_int(ab.get("is_sp")) if ab.get("is_sp") is not None else 0),
            )
        recompute_character_derived(conn, char_id)
        now = time.strftime("%Y-%m-%d %H:%M:%S")
        for item in diff:
            conn.execute(
                "INSERT INTO character_edit_log (character_id, field, old_value, "
                "new_value, edited_at, source) VALUES (?,?,?,?,?,?)",
                (char_id, f"{item['section']}·{item['field']}",
                 str(item["old"]), str(item["new"]), now, "web"),
            )
        conn.commit()
    except sqlite3.Error as exc:
        conn.rollback()
        conn.close()
        return {"ok": False, "error": f"写入失败: {exc}"}
    conn.close()
    return {"ok": True, "diff": diff, "message": "已保存到本地"}


def _char_facets(conn, build, support: str, counter_guard: set) -> dict:
    """驾驶员各筛选维度选项数量（剔除该维度自身）。

    support 是 SQL 之后的 Python 过滤（支援次数标签），无法用 GROUP BY，故逐维度
    取候选行后在 Python 里套用同一过滤再计数（skills 维度再按候选 id 关联技能名）。
    """
    facets: dict = {}
    for dim in ("rarity", "type", "series", "tags", "skills", "support"):
        # 多选“继续叠加”维度（tags/skills）用完整筛选；单选维度排除自身
        w, args = build(set() if dim in ("tags", "skills") else {dim})
        rows = _all(
            conn,
            f"SELECT c.id, c.rarity, c.role, c.series_ids, c.tags, c.support_info "
            f"FROM character c {w}",
            args,
        )
        if support and dim != "support":
            if support == "反击援防":
                rows = [r for r in rows if r["id"] in counter_guard]
            else:
                rows = [r for r in rows
                        if support_label(_json_dict(r.get("support_info"))) == support]
        counts: dict = {}
        if dim == "rarity":
            for r in rows:
                if r.get("rarity") is not None:
                    k = str(r["rarity"])
                    counts[k] = counts.get(k, 0) + 1
        elif dim == "type":
            for r in rows:
                if r.get("role") is not None:
                    k = str(r["role"])
                    counts[k] = counts.get(k, 0) + 1
        elif dim == "series":
            for r in rows:
                for sid in _json_list(r.get("series_ids")):
                    k = str(sid)
                    counts[k] = counts.get(k, 0) + 1
        elif dim == "tags":
            for r in rows:
                for t in _json_list(r.get("tags")):
                    k = str(t)
                    counts[k] = counts.get(k, 0) + 1
        elif dim == "support":
            for r in rows:
                lbl = support_label(_json_dict(r.get("support_info")))
                if lbl:
                    counts[lbl] = counts.get(lbl, 0) + 1
            cg = sum(1 for r in rows if r["id"] in counter_guard)
            if cg:
                counts["反击援防"] = cg
        else:  # skills：按候选 id 关联技能名计数
            ids = [r["id"] for r in rows]
            if ids:
                ph = ",".join("?" for _ in ids)
                for name, n in conn.execute(
                    f"SELECT cs.name, COUNT(DISTINCT cs.character_id) FROM character_skill cs "
                    f"WHERE cs.character_id IN ({ph}) GROUP BY cs.name",
                    ids,
                ):
                    if name:
                        counts[name] = n
        counts["__all__"] = len(rows)
        facets[dim] = counts
    return facets


def api_characters(q: str, rarity: str, series: str, type_: str,
                   tags: str, tag_mode: str, match: str, skills: str, skill_mode: str,
                   support: str, sort: str, order: str,
                   limit: int, offset: int, facets: bool = False,
                   form: str = "") -> dict:
    def build(skip=()):
        where, args = [], []
        if q:
            where.append("c.name LIKE ?")
            args.append(f"%{q}%")
        if rarity and "rarity" not in skip:
            where.append("c.rarity = ?")
            args.append(int(rarity))
        preds, f_args = _filter_predicates("c", series, type_, tags, tag_mode, skip)
        if preds:
            join = " OR " if match == "or" else " AND "
            where.append("(" + join.join(preds) + ")")
            args += f_args
        if skills and "skills" not in skip:
            skill_sql, skill_args = _skill_where(skills, skill_mode)
            if skill_sql:
                where.append(skill_sql)
                args += skill_args
        return (("WHERE " + " AND ".join(where)) if where else ""), args

    w, args = build()
    conn = _conn()
    counter_guard = _counter_guard_ids(conn)
    rows = _all(
        conn,
        f"""SELECT c.id, c.rarity, c.name, c.icon, s.name AS series_name,
                   c.role, c.ranged, c.melee, c.defense, c.reaction, c.awaken,
                   max_ranged, max_melee, max_defense, max_reaction, max_awaken,
                   sp_max_ranged, sp_max_melee, sp_max_defense, sp_max_reaction, sp_max_awaken,
                   c.stat_bonuses, c.support_info
            FROM character c LEFT JOIN series s ON s.id = c.series_id
            {w} ORDER BY c.id""",
        args,
    )
    facets_data = _char_facets(conn, build, support, counter_guard) if facets else None
    conn.close()
    for r in rows:
        r["role_label"] = ROLE_NAMES.get(r.get("role"), "—")
        r["support_label"] = support_label(_json_dict(r.get("support_info")))
        bonuses = _json_dict(r.get("stat_bonuses"))
        use_sp = _char_form_sp(r, form)
        for key in ("ranged", "melee", "defense", "reaction", "awaken"):
            base = (r.get(f"sp_max_{key}") if use_sp else r.get(f"max_{key}")) or 0
            r[f"{key}_f"] = star_value(base, bonuses.get(key, 0), 0)[0]
        r["form_used"] = "sp" if use_sp else "default"
    if support:
        if support == "反击援防":
            rows = [r for r in rows if r["id"] in counter_guard]
        else:
            rows = [r for r in rows if r["support_label"] == support]
    _apply_sort(
        rows,
        _multi_sort_specs(sort, order, CHAR_SORT_KEYS),
        default_key=lambda x: (-(x.get("rarity") or 0), x.get("id") or 0),
        tiebreak=lambda x: x.get("id") or 0,
    )
    total = len(rows)
    result = {"total": total, "items": rows[offset:offset + limit]}
    if facets_data is not None:
        result["facets"] = facets_data
    return result


def api_character_detail(char_id: int) -> dict | None:
    conn = _conn()
    c = _one(conn, "SELECT * FROM character WHERE id = ?", (char_id,))
    if not c:
        conn.close()
        return None
    skills = _all(
        conn,
        "SELECT * FROM character_skill WHERE character_id = ? ORDER BY sort",
        (char_id,),
    )
    abilities = _all(
        conn,
        "SELECT * FROM character_ability WHERE character_id = ? ORDER BY sort",
        (char_id,),
    )
    tag_by_id = {r[0]: r[1] for r in conn.execute("SELECT id, name FROM tag")}
    series_by_id = {r[0]: r[1] for r in conn.execute("SELECT id, name FROM series")}
    unit_by_id = {r[0]: r[1] for r in conn.execute("SELECT id, name FROM unit")}
    for sk in skills:
        sk["effects"], sk["cond_entities"] = _trait_effects(
            sk.get("traits"), tag_by_id, series_by_id, unit_by_id
        )
    for a in abilities:
        a["effects"], a["cond_entities"] = _trait_effects(
            a.get("traits"), tag_by_id, series_by_id, unit_by_id
        )
    counter_guard_ids = _counter_guard_ids(conn)
    conn.close()
    c["tags"] = json.loads(c.get("tags") or "[]")
    c["role_label"] = ROLE_NAMES.get(c.get("role"), "—")
    c["series_names"] = _series_names(
        c.get("series_ids"), c.get("series_id"), series_by_id
    )
    c["support_label"] = support_label(_json_dict(c.get("support_info")))
    c["counter_guard"] = char_id in counter_guard_ids
    bonuses = _json_dict(c.get("stat_bonuses"))
    conditionals = _json_list(c.get("conditional_bonuses"))
    c["forms"], c["conditional_bonuses"], c["level_cap"], c["has_sp"] = (
        _apply_char_forms(c, bonuses, conditionals)
    )
    c["stat_bonuses"] = bonuses
    c["skills"] = skills
    c["abilities"] = abilities
    return c


def _cond_mode(series_ids: list[int], tags: list[str]) -> str:
    """一个条件分支内的组合语义：系列+标签=交集；多个系列/标签=并集。"""
    if series_ids and tags:
        return "and"
    if len(series_ids) >= 2 or len(tags) >= 2:
        return "or"
    return "single"


def _parse_id_list(raw) -> list[int]:
    """兼容 JSON 数组（[2300]）与逗号字符串（"2300,2400"）两种形式。"""
    if isinstance(raw, list):
        return [int(x) for x in raw if str(x).strip().isdigit()]
    return [
        int(x) for x in str(raw or "").split(",")
        if x.strip().isdigit()
    ]


def _cond_groups_from_conditions(conditions: list[dict], tag_by_id: dict,
                                 series_by_id: dict) -> list[dict]:
    """把支援角色队长技能的条件列表整理为“分支组”，保留并集/交集语义。

    每个 condition 记录代表一个可加成分支；多个分支之间取并集（任一满足）。
    """
    seen: set[tuple] = set()
    groups: list[dict] = []
    for c in conditions:
        series_ids = _parse_id_list(c.get("series_ids"))
        tags = [t for t in (c.get("tags") or []) if t]
        key = (tuple(sorted(series_ids)), tuple(sorted(tags)))
        if key in seen:
            continue
        seen.add(key)
        mode = _cond_mode(series_ids, tags)
        text = (c.get("text") or "").strip()
        if not text:
            parts = []
            if series_ids:
                parts.append("系列：" + "、".join(
                    series_by_id.get(s, f"#{s}") for s in series_ids
                ))
            if tags:
                parts.append("标签：" + "、".join(tags))
            text = "同组 · " + " · ".join(parts)
        groups.append({
            "text": text,
            "mode": mode,
            "series": [
                {"id": s, "name": series_by_id.get(s, f"系列{s}")}
                for s in series_ids
            ],
            "tags": tags,
        })
    return groups


def _cond_where(alias: str, cond_raw: str):
    """词条对象分支筛选：多个分支取并集，分支内系列/标签取交集。

    分支格式: {"series": [id...], "tags": [名称...], "tag_mode": "any"|"all"}
    """
    try:
        branches = json.loads(cond_raw or "[]")
    except (TypeError, json.JSONDecodeError):
        return "", []
    if not isinstance(branches, list) or not branches:
        return "", []
    ors: list[str] = []
    args: list = []
    for br in branches:
        if not isinstance(br, dict):
            continue
        parts: list[str] = []
        series = [s for s in (br.get("series") or []) if str(s).strip()]
        if series:
            ph = ",".join("?" for _ in series)
            parts.append(
                f"EXISTS (SELECT 1 FROM json_each({alias}.series_ids) je "
                f"WHERE je.value IN ({ph}))"
            )
            args += [int(s) for s in series]
        tags = [t for t in (br.get("tags") or []) if str(t).strip()]
        if tags:
            if br.get("tag_mode") == "all":
                clauses = [
                    f"EXISTS (SELECT 1 FROM json_each({alias}.tags) je{i} "
                    f"WHERE je{i}.value = ?)"
                    for i in range(len(tags))
                ]
                parts.append("(" + " AND ".join(clauses) + ")")
                args += tags
            else:
                ph = ",".join("?" for _ in tags)
                parts.append(
                    f"EXISTS (SELECT 1 FROM json_each({alias}.tags) je "
                    f"WHERE je.value IN ({ph}))"
                )
                args += tags
        if parts:
            ors.append("(" + " AND ".join(parts) + ")")
    if not ors:
        return "", []
    return "(" + " OR ".join(ors) + ")", args


SUPPORTER_SORT_KEYS = {
    "name": "name",
    "rarity": "rarity",
    "conds": "cond_key",
    "skill": "active_skill",
    "hp": "hp",
    "atk": "atk",
    "route": "route",
}


def _supporter_facets(conn, build) -> dict:
    """支援角色分面：词条标签 / 主动技 候选数量。

    两者都是多选“继续叠加”维度 -> 数量＝当前结果里也符合该项的条数（用完整筛选）；
    __all__ 为“清空该维度”。
    """
    facets: dict = {}
    w_full, args_full = build(set())
    counts: dict = {}
    for v, n in conn.execute(
        f"SELECT CAST(je.value AS TEXT) v, COUNT(DISTINCT s.id) n "
        f"FROM supporter s, json_each(s.tags) je {w_full} GROUP BY je.value", args_full
    ):
        counts[str(v)] = n
    counts["__all__"] = _facet_all(conn, "supporter", "s", *build({"tags"}))
    facets["tags"] = counts
    counts = {}
    for name, n in conn.execute(
        f"SELECT ss.name, COUNT(DISTINCT s.id) FROM supporter s "
        f"JOIN supporter_skill ss ON ss.supporter_id = s.id AND ss.skill_type = 'active' "
        f"{w_full} GROUP BY ss.name", args_full
    ):
        if name:
            counts[name] = n
    counts["__all__"] = _facet_all(conn, "supporter", "s", *build({"skills"}))
    facets["skills"] = counts
    return facets


def api_supporters(q: str, tags: str, tag_mode: str, skills: str, skill_mode: str,
                   sort: str, order: str, limit: int, offset: int,
                   affected_tags: str = "", exclude: str = "",
                   facets: bool = False) -> dict:
    def build(skip=()):
        where, args = [], []
        if q:
            where.append("(s.name LIKE ? OR s.tags LIKE ?)")
            args += [f"%{q}%", f"%{q}%"]
        ex_ids = _exclude_ids(exclude)
        if ex_ids:
            where.append(_not_in_clause("s.id", ex_ids))
            args += ex_ids
        if "tags" not in skip:
            tag_sql, tag_args = _tag_where("s", tags, tag_mode)
            if tag_sql:
                where.append(tag_sql)
                args += tag_args
        if "skills" not in skip:
            skill_sql, skill_args = _supporter_active_skill_where("s", skills, skill_mode)
            if skill_sql:
                where.append(skill_sql)
                args += skill_args
        return (("WHERE " + " AND ".join(where)) if where else ""), args

    w, args = build()
    conn = _conn()
    tag_by_id = {r[0]: r[1] for r in conn.execute("SELECT id, name FROM tag")}
    series_by_id = {r[0]: r[1] for r in conn.execute("SELECT id, name FROM series")}
    rows = _all(
        conn,
        f"""SELECT s.id, s.rarity, s.name, s.icon, s.tags,
                  s.max_hp_addition_value, s.max_attack_addition_value,
                  s.acquisition_route
           FROM supporter s {w} ORDER BY s.id""",
        args,
    )
    facets_data = _supporter_facets(conn, build) if facets else None
    for r in rows:
        try:
            r["tags"] = json.loads(r.get("tags") or "[]")
        except (TypeError, json.JSONDecodeError):
            r["tags"] = []
    leader_traits: dict[int, list[str]] = {}
    for sid, traits in conn.execute(
        "SELECT DISTINCT supporter_id, traits FROM supporter_skill "
        "WHERE skill_type = 'leader'"
    ):
        leader_traits.setdefault(sid, []).append(traits or "")
    active_skills: dict[int, list[str]] = {}
    for sid, name in conn.execute(
        "SELECT supporter_id, name FROM supporter_skill "
        "WHERE skill_type = 'active' AND name != ''"
    ):
        if name not in active_skills.setdefault(sid, []):
            active_skills[sid].append(name)
    # 各突破阶段队长技加成%（供选择器/伤害计算使用）
    panel_pcts: dict[int, list[int]] = {}
    for sid, step, traits in conn.execute(
        "SELECT supporter_id, limit_break_step, traits FROM supporter_skill "
        "WHERE skill_type = 'leader'"
    ):
        p = panel_pcts.setdefault(sid, [0, 0, 0, 0])
        si = min(max(int(step or 0), 0), 3)
        for t in _json_list(traits):
            tv = (t.get("trait_content") or {}).get("trait_value") or {}
            try:
                v = int(tv.get("value") or 0)
            except (TypeError, ValueError):
                v = 0
            if v > p[si]:
                p[si] = v
    for p in panel_pcts.values():
        last = 0
        for i in range(4):
            if p[i]:
                last = p[i]
            else:
                p[i] = last
    conn.close()

    def cond_groups_for(sid: int) -> list[dict]:
        all_branches: list[list[dict]] = []
        for traits in leader_traits.get(sid, []):
            all_branches.append(
                _leader_branches(traits, tag_by_id, series_by_id)
            )
        return _flatten_cond_groups(all_branches)

    for r in rows:
        r["condition_tags"] = cond_groups_for(r["id"])
        r["active_skill"] = "、".join(active_skills.get(r["id"], []))
        r["hp"] = r.get("max_hp_addition_value") or 0
        r["atk"] = r.get("max_attack_addition_value") or 0
        r["route"] = r.get("acquisition_route") or 0
        r["cond_key"] = (
            len(r["condition_tags"]),
            " ".join(c["text"] for c in r["condition_tags"]),
        )
        pcts = panel_pcts.get(r["id"], [0, 0, 0, 0])
        r["leader_pcts"] = pcts
        r["leader_pct"] = max(pcts)
        r["atk_add"] = r["atk"]
        r["conds"] = [c["text"] for c in r["condition_tags"]]
    # 影响词条对象（队长技能条件标签）过滤
    if affected_tags:
        wanted = {t.strip() for t in affected_tags.split(",") if t.strip()}
        if wanted:
            rows = [
                r for r in rows
                if wanted.intersection(
                    set().union(*[set(c.get("tags") or []) for c in r["condition_tags"]])
                    or set()
                )
            ]
    _apply_sort(
        rows,
        _multi_sort_specs(sort, order, SUPPORTER_SORT_KEYS),
        default_key=lambda x: (-(x.get("rarity") or 0), x.get("id") or 0),
        tiebreak=lambda x: x.get("id") or 0,
    )
    total = len(rows)
    result = {"total": total, "items": rows[offset:offset + limit]}
    if facets_data is not None:
        result["facets"] = facets_data
    return result


def api_supporter_detail(sup_id: int) -> dict | None:
    conn = _conn()
    s = _one(conn, "SELECT * FROM supporter WHERE id = ?", (sup_id,))
    if not s:
        conn.close()
        return None
    tag_by_id = {r[0]: r[1] for r in conn.execute("SELECT id, name FROM tag")}
    series_by_id = {r[0]: r[1] for r in conn.execute("SELECT id, name FROM series")}
    raw_skills = _all(
        conn,
        "SELECT * FROM supporter_skill WHERE supporter_id = ? ORDER BY limit_break_step, skill_type",
        (sup_id,),
    )
    conn.close()
    # 数据源存在同一 (突破阶段, 技能类型, traits) 的多份重复行，
    # 直接累积会让队长技能文案在模态框被无意义重复，先按关键列去重。
    seen_keys: set[tuple] = set()
    skills: list[dict] = []
    for sk in raw_skills:
        key = (sk.get("limit_break_step"), sk.get("skill_type"),
               sk.get("traits"), sk.get("name"), sk.get("desc"))
        if key in seen_keys:
            continue
        seen_keys.add(key)
        skills.append(sk)
    s["tags"] = _json_list(s.get("tags"))
    active: dict[str, dict] = {}
    leader: dict[int, dict] = {}
    for sk in skills:
        if (sk.get("skill_type") or "") == "active":
            name = (sk.get("name") or "").strip() or "主动技能"
            active.setdefault(name, {
                "name": name,
                "desc": sk.get("desc") or "",
                "range_type": sk.get("range_type"),
                "effect_range": sk.get("effect_range"),
                "is_auto_usage": sk.get("is_auto_usage"),
            })
        else:
            step = sk.get("limit_break_step") or 0
            branches = _leader_branches(
                sk.get("traits"), tag_by_id, series_by_id
            )
            prev = leader.get(step)
            if prev is None:
                leader[step] = {
                    "step": step,
                    "desc": sk.get("desc") or "",
                    "branches": branches,
                }
            else:
                prev["branches"].extend(branches)
    s["active_skills"] = list(active.values())
    s["leader_skills"] = [leader[k] for k in sorted(leader)]
    s["cond_groups"] = _flatten_cond_groups(
        [ls["branches"] for ls in leader.values()]
    )
    s["condition_tags"] = s["cond_groups"]
    # 按突破阶段计算满级 HP/ATK 加成：base × correction_rate[step, level=100] / 10000
    base_hp = s.get("max_hp_addition_value") or 0
    base_atk = s.get("max_attack_addition_value") or 0
    growth_rows = _all(
        conn2 := _conn(),
        "SELECT limit_break, correction_rate FROM supporter_growth "
        "WHERE level = 100",
    )
    conn2.close()
    rate_by_step = {int(r["limit_break"]): int(r["correction_rate"]) for r in growth_rows}
    add_by_step: dict[int, dict] = {}
    for step in sorted(rate_by_step):
        rate = rate_by_step[step]
        add_by_step[step] = {
            "step": step,
            "hp": round(base_hp * rate / 10000),
            "atk": round(base_atk * rate / 10000),
            "rate": rate,
        }
    s["add_by_step"] = [add_by_step[k] for k in sorted(add_by_step)]
    return s


def _leader_branches(traits_raw: str, tag_by_id: dict,
                     series_by_id: dict) -> list[dict]:
    """解析队长技能 traits → 各加成分支（效果描述 + 词条对象子分支）。

    一个 trait 内的 trait_condition 按 group_id 分组：
      - 共享同一非空 group_id 的多条条件 = 或（并集，各自是子分支）；
      - group_id 为空 = 且（交集，合并维度）；
      - 单条条件内的多个系列/多个标签 = 或（任一）。
    分支结果含 subs（子分支列表），词条对象由 subs 展平得到。
    """
    out: list[dict] = []
    for t in _json_list(traits_raw):
        entries = [
            c for c in (t.get("trait_condition") or [])
            if isinstance(c, dict)
        ]
        if not entries:
            continue
        groups: dict[str, list[tuple[list[int], list[str]]]] = {}
        for idx, c in enumerate(entries):
            g = (c.get("group_id") or "").strip()
            key = g if g else f"__and_{idx}"
            series_ids = _parse_id_list(c.get("unit_series"))
            tag_ids = [
                int(x) for x in str(c.get("unit_tags") or "").split(",")
                if x.strip().isdigit()
            ]
            tags = sorted({tag_by_id[tid] for tid in tag_ids if tid in tag_by_id})
            groups.setdefault(key, []).append((series_ids, tags))
        # 组间取且（交集），组内取或（并集）
        subs: list[tuple[set[int], set[str]]] = [(set(), set())]
        for items in groups.values():
            new_subs: list[tuple[set[int], set[str]]] = []
            for sids, tags in items:
                for a, b in subs:
                    merged = (a | set(sids), b | set(tags))
                    if merged not in new_subs:
                        new_subs.append(merged)
            subs = new_subs
        sub_list: list[dict] = []
        for sids, tags in subs:
            sids_sorted = sorted(sids)
            tags_sorted = sorted(tags)
            parts = []
            if sids_sorted:
                parts.append("系列：" + "、".join(
                    series_by_id.get(x, f"#{x}") for x in sids_sorted
                ))
            if tags_sorted:
                parts.append("标签：" + "、".join(tags_sorted))
            sub_list.append({
                "text": "同组 · " + " · ".join(parts),
                "mode": _cond_mode(sids_sorted, tags_sorted),
                "series": [
                    {"id": x, "name": series_by_id.get(x, f"系列{x}")}
                    for x in sids_sorted
                ],
                "tags": tags_sorted,
            })
        branch: dict = {"desc": (t.get("desc") or "").strip(), "subs": sub_list}
        if len(sub_list) == 1:
            branch["text"] = sub_list[0]["text"]
            branch["mode"] = sub_list[0]["mode"]
            branch["series"] = sub_list[0]["series"]
            branch["tags"] = sub_list[0]["tags"]
        out.append(branch)
    return out


def _flatten_cond_groups(branches_list: list[list[dict]]) -> list[dict]:
    """把各分支的 subs 展平成词条对象列表（去重）。"""
    seen: set[tuple] = set()
    groups: list[dict] = []
    for branches in branches_list:
        for br in branches:
            subs = br.get("subs") or [{
                "text": br.get("text"),
                "mode": br.get("mode"),
                "series": br.get("series") or [],
                "tags": br.get("tags") or [],
            }]
            for s in subs:
                key = (tuple(x["id"] for x in s["series"]), tuple(s["tags"]))
                if key in seen:
                    continue
                seen.add(key)
                groups.append(s)
    return groups


def _like_escape(q: str) -> str:
    return (q or "").replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


SEARCH_SORT_KEYS = {
    "name": "name",
    "owner": "owner_name",
    "rarity": "owner_rarity",
    "series": "series_name",
    "effect": "effect_text",
}


def api_search(type_: str, q: str, kind: str, sort: str, order: str,
               limit: int, offset: int) -> dict:
    """跨实体查询：技能 / 能力 / 武装效果。

    type_: skill | ability | weapon；kind: all | unit | character（武器仅机体）。
    """
    q = (q or "").strip()
    if type_ not in ("skill", "ability", "weapon"):
        return {"total": 0, "items": []}
    like = f"%{_like_escape(q)}%" if q else None
    conn = _conn()
    items: list[dict] = []

    if type_ in ("skill", "ability"):
        for owner in ("unit", "character"):
            if kind not in ("all", owner):
                continue
            tbl = f"{owner}_{type_}"
            oid = f"{owner}_id"
            where = ""
            args: tuple = ()
            if like is not None:
                where = (
                    "WHERE sk.name LIKE ? ESCAPE '\\' "
                    "OR sk.desc LIKE ? ESCAPE '\\' "
                    "OR sk.traits LIKE ? ESCAPE '\\'"
                )
                args = (like, like, like)
            rows = _all(
                conn,
                f"""SELECT o.id AS owner_id, o.rarity AS owner_rarity, o.name AS owner_name,
                           o.role, s.name AS series_name,
                           sk.name AS name, sk.desc AS detail_desc, sk.traits
                    FROM {tbl} sk
                    JOIN {owner} o ON o.id = sk.{oid}
                    LEFT JOIN series s ON s.id = o.series_id
                    {where}
                    ORDER BY o.rarity DESC, o.id, sk.sort""",
                args,
            )
            for r in rows:
                r["owner_type"] = owner
                r["effects"] = _trait_descs(r.pop("traits", None))
                items.append(r)
    else:
        where = "WHERE w.weapon_effects NOT IN ('[]','null','')"
        args: tuple = ()
        if like is not None:
            where = "WHERE w.weapon_effects LIKE ? ESCAPE '\\'"
            args = (like,)
        rows = _all(
            conn,
            f"""SELECT u.id AS owner_id, u.rarity AS owner_rarity, u.name AS owner_name,
                      u.role, s.name AS series_name,
                      w.name AS name, w.weapon_effects
               FROM unit_weapon w
               JOIN unit u ON u.id = w.unit_id
               LEFT JOIN series s ON s.id = u.series_id
               {where}
               ORDER BY u.rarity DESC, u.id, w.sort""",
            args,
        )
        for r in rows:
            r["owner_type"] = "unit"
            r["effects"] = _json_list(r.pop("weapon_effects", None))
            items.append(r)
    conn.close()

    items.sort(key=lambda x: (-(x.get("owner_rarity") or 0), x.get("owner_id") or 0))
    for r in items:
        eff = r.get("effects") or []
        first = eff[0] if eff else (r.get("detail_desc") or "")
        r["effect_text"] = (first.get("name") or first.get("desc") or first) if isinstance(first, dict) else (first or "")
        r["series_name"] = r.get("series_name") or ""
    _apply_sort(
        items,
        _multi_sort_specs(sort, order, SEARCH_SORT_KEYS),
        default_key=lambda x: (-(x.get("owner_rarity") or 0), x.get("owner_id") or 0),
        tiebreak=lambda x: x.get("owner_id") or 0,
    )
    total = len(items)
    for r in items:
        r["role_label"] = ROLE_NAMES.get(r.get("role"), "—")
        r["detail_desc"] = r.pop("detail_desc", None) or ""
    return {"total": total, "items": items[offset:offset + limit]}


def api_stages(q: str, limit: int, offset: int) -> dict:
    where, args = [], []
    if q:
        where.append("(name LIKE ? OR CAST(id AS TEXT) LIKE ?)")
        args += [f"%{q}%", f"%{q}%"]
    w = ("WHERE " + " AND ".join(where)) if where else ""
    conn = _conn()
    total = conn.execute(f"SELECT COUNT(*) FROM stage {w}", args).fetchone()[0]
    rows = _all(
        conn,
        f"""SELECT st.id, st.name, st.stage_type, st.cp, st.ap,
                   (SELECT COUNT(*) FROM stage_map_npc n WHERE n.stage_id = st.id) AS enemy_count
            FROM stage st {w} ORDER BY st.id LIMIT ? OFFSET ?""",
        args + [limit, offset],
    )
    conn.close()
    return {"total": total, "items": rows}


def api_stage_detail(stage_id: int) -> dict | None:
    conn = _conn()
    # 显式列：stage.map 是整份地图 JSON（实测均 273KB、最大 1.4MB），
    # 前端只用到下方 npcs / npc_characters，这里不再回传（见 P0 性能优化）。
    st = _one(
        conn,
        """SELECT id, stage_type, stage_category, icon, name,
                  is_space, is_atmospheric, is_ground, is_surface, is_underwater,
                  sortie_terrain, stage_terrain, has_guest, drop_set, drop_reward,
                  first_reward, first_pickup_reward, cp, ap, condition, raw_path
             FROM stage WHERE id = ?""",
        (stage_id,),
    )
    if not st:
        conn.close()
        return None
    npcs = _all(
        conn,
        "SELECT * FROM stage_map_npc WHERE stage_id = ? ORDER BY battle_side, y, x",
        (stage_id,),
    )
    chars = _all(
        conn,
        "SELECT * FROM stage_map_npc_character WHERE stage_id = ?",
        (stage_id,),
    )
    conn.close()
    st["condition"] = json.loads(st.get("condition") or "[]")
    st["npcs"] = npcs
    st["npc_characters"] = chars
    return st


def _defensive_correction(q: dict) -> float:
    """防御修正：无防御 1.0 / 防御·无盾 0.8 / 防御·有盾 0.6（兼容旧 shield 参数）。"""
    st = q.get("defend_state", [""])[0]
    if st == "defend":
        return 0.8
    if st == "defend_shield":
        return 0.6
    if q.get("shield", ["0"])[0] == "1":
        return 0.8
    return 1.0


def api_damage(q: dict) -> dict:
    def f(name: str, default: float = 0.0) -> float:
        try:
            return float(q.get(name, [str(default)])[0])
        except (TypeError, ValueError):
            return default

    attacker = CombatantStats(
        unit_attack=f("aua"),
        character_attack=f("aca"),
    )
    defender = CombatantStats(
        unit_defense=f("dud"),
        character_defense=f("dcd"),
    )
    ctx = DamageContext(
        weapon_power=f("wp", 1000),
        terrain_correction=f("terrain", 1.0),
        defensive_correction=_defensive_correction(q),
        attacker_vigor=q.get("vigor", ["normal"])[0],
        critical=q.get("critical", ["0"])[0] == "1",
        attacker_damage_dealt_percent=[f("buff", 0.0)],
        defender_damage_taken_percent=[f("debuff", 0.0)],
    )
    steps = calculate_damage(attacker, defender, ctx)
    return {"params": {"attacker": attacker.__dict__, "defender": defender.__dict__,
                       "context": {k: v for k, v in ctx.__dict__.items()
                                   if not isinstance(v, list)}},
            "steps": [[k, v] for k, v in steps.items()]}


def api_damage_sim(q: dict) -> dict:
    """多次攻击模拟：逐次计算伤害，随攻击叠防御、HP 低于阈值恢复，直到 HP 归零。"""
    def f(name, default=0.0):
        try:
            return float(q.get(name, [str(default)])[0])
        except (TypeError, ValueError):
            return default

    dhp = f("dhp", 0)
    if dhp <= 0:
        return {"hits": [], "steps": [], "error": "请先选择防御方机体以获取 HP"}
    aua = f("aua")
    aca = f("aca")
    dud = f("dud")
    dcd = f("dcd")
    wp = f("wp", 1000)
    terrain = f("terrain", 1.0)
    vigor = q.get("vigor", ["normal"])[0]
    buff = f("buff")
    debuff = f("debuff")
    crit = q.get("critical", ["0"])[0] == "1"
    defensive_correction = _defensive_correction(q)
    crit_damage_bonus = f("crit_damage_bonus")
    def_stack_pct = f("def_stack_pct")
    def_stack_max = f("def_stack_max")
    hp_recover_pct = f("hp_recover_pct")
    hp_recover_threshold = f("hp_recover_threshold")

    base_dud = dud
    hp = dhp
    max_hp = dhp
    hits = []
    recovered = False
    first_steps = []
    n = 0
    while hp > 0 and n < 300:
        n += 1
        attacker = CombatantStats(unit_attack=aua, character_attack=aca)
        defender = CombatantStats(unit_defense=dud, character_defense=dcd)
        ctx = DamageContext(
            weapon_power=wp,
            terrain_correction=terrain,
            defensive_correction=defensive_correction,
            attacker_vigor=vigor,
            critical=crit,
            critical_correction_percent=(
                CRITICAL_CORRECTION.get(vigor, 0) + crit_damage_bonus
            ) if crit else None,
            attacker_damage_dealt_percent=[buff],
            defender_damage_taken_percent=[debuff],
        )
        calc = calculate_damage(attacker, defender, ctx)
        dmg = calc["final_damage"]
        if n == 1:
            # 首击的公式链分解（供前端「伤害构成」展示；不影响 hits 计算）
            first_steps = [[k, v] for k, v in calc.items()]
        prev = hp
        hp = max(0.0, hp - dmg)
        recover_now = False
        if (
            not recovered and hp_recover_pct and hp_recover_threshold == 0
            and hp <= 0 and prev > 0 and max_hp > 0
        ):
            # 濒死恢复：HP 为 0% 时触发一次（1 次）
            hp = max_hp * hp_recover_pct / 100
            recovered = True
            recover_now = True
        elif (
            not recovered and hp > 0 and hp_recover_pct
            and hp_recover_threshold and max_hp > 0
            and hp / max_hp * 100 <= hp_recover_threshold
        ):
            hp = min(max_hp, hp + max_hp * hp_recover_pct / 100)
            recovered = True
            recover_now = True
        hits.append({
            "n": n,
            "defense": int(round(dud)),
            "damage": int(dmg),
            "hp": int(round(hp)),
            "hp_pct": round(hp / max_hp * 1000) / 10 if max_hp > 0 else 0,
            "recovered": recover_now,
        })
        if def_stack_pct and def_stack_max:
            stacks = min(n, int(def_stack_max // def_stack_pct))
            dud = base_dud * (1 + stacks * def_stack_pct / 100)
    return {"hits": hits, "steps": first_steps if hits else []}


def _cond_met(cond: dict, own_unit, enemy_unit, weapon_attrs,
              tag_by_id: dict, ignore_unknown: bool = False,
              vigor: str | None = None) -> bool:
    """评估能力条件的类型/标签/系列/武器属性是否满足。"""
    if not cond:
        return True
    target = cond.get("target") or "Owner"
    unit = enemy_unit if target in ("Enemy", "AttackTarget") else own_unit
    role = cond.get("unit_role")
    if role and str(role).isdigit():
        if not unit or int(role) != (unit.get("role") or 0):
            return False
    tag_ids = [int(t) for t in str(cond.get("unit_tags") or "").split(",") if t.strip().isdigit()]
    if tag_ids:
        if not unit:
            return False
        names = {tag_by_id.get(i) for i in tag_ids}
        names.discard(None)
        if names and not names <= set(unit.get("tags") or []):
            return False
    series = [int(s) for s in str(cond.get("unit_series") or "").split(",") if s.strip().isdigit()]
    if series:
        if not unit or not (set(series) & set(unit.get("series_ids") or [])):
            return False
    uids = [int(x) for x in str(cond.get("unit_ids") or "").split(",") if x.strip().isdigit()]
    if uids:
        if not unit or unit.get("id") not in uids:
            return False
    wa = cond.get("weapon_attribute")
    if wa:
        want = WA_ID.get(wa)
        # 多伤害集合：武器任一伤害属性与条件匹配即命中
        if want is None or not weapon_attrs or want not in weapon_attrs:
            return False
    # 其他无法静态判断的条件（HP阈值/战意/回合/距离等）视为未满足
    unknown = [
        "hp_type", "hp_rate_lte_threshold", "hp_rate_gte_threshold",
        "en_rate_lte_threshold", "en_rate_gte_threshold",
        "en_value_lte_threshold", "en_value_gte_threshold",
        "turn_number", "is_in_one_on_one",
        "attack_distance_gte_threshold", "attack_distance_lte_threshold",
        "is_in_chance_step",
    ]
    tension = cond.get("tension")
    if tension:
        if not vigor or vigor.lower() not in (
            x.lower() for x in str(tension).split(",")
        ):
            return False
    if not ignore_unknown and any(
        cond.get(k) not in (None, "", 0, False) for k in unknown
    ):
        return False
    return True


def api_damage_bonus(atk_uid, atk_usrc, atk_pid, atk_psrc,
                     def_uid, def_usrc, def_pid, def_psrc,
                     weapon_attr, attack_attr, attr_nullify,
                     atk_u_on, atk_p_on, def_u_on, def_p_on,
                     atk_star, def_star,
                     atk_unit_skill, def_unit_skill,
                     atk_ship, atk_support, atk_op, atk_fixed,
                     def_ship, def_support, def_op, def_fixed,
                     atk_skill_ranged, atk_skill_melee, atk_skill_awaken,
                     atk_vigor="normal", def_vigor="normal") -> dict:
    """根据已选机体/驾驶员/武器 + 能力开关，计算加成与数值。"""
    conn = _conn()
    tag_by_id = {r[0]: r[1] for r in conn.execute("SELECT id, name FROM tag")}
    series_by_id = {r[0]: r[1] for r in conn.execute("SELECT id, name FROM series")}
    unit_by_id = {r[0]: r[1] for r in conn.execute("SELECT id, name FROM unit")}

    def load_unit(uid, src):
        if not uid or src != "library":
            return None
        row = conn.execute(
            "SELECT id, role, tags, series_ids, stat_bonuses, "
            "max_attack, max_defense, max_hp FROM unit WHERE id=?", (uid,),
        ).fetchone()
        if not row:
            return None
        return {
            "id": row["id"], "role": row["role"],
            "tags": _json_list(row["tags"]),
            "series_ids": _json_list(row["series_ids"]),
            "bonuses": _json_dict(row["stat_bonuses"]),
            "max_attack": row["max_attack"] or 0,
            "max_defense": row["max_defense"] or 0,
            "max_hp": row["max_hp"] or 0,
        }

    def load_char(cid, src):
        if not cid or src != "library":
            return None
        row = conn.execute(
            "SELECT id, stat_bonuses, max_ranged, max_melee, max_awaken, max_defense "
            "FROM character WHERE id=?", (cid,),
        ).fetchone()
        if not row:
            return None
        return {
            "id": row["id"],
            "bonuses": _json_dict(row["stat_bonuses"]),
            "stats": {
                "ranged": row["max_ranged"] or 0,
                "melee": row["max_melee"] or 0,
                "awaken": row["max_awaken"] or 0,
                "defense": row["max_defense"] or 0,
            },
        }

    atk_unit = load_unit(atk_uid, atk_usrc)
    def_unit = load_unit(def_uid, def_usrc)
    atk_pilot = load_char(atk_pid, atk_psrc)
    def_pilot = load_char(def_pid, def_psrc)
    weapon_attrs = {
        int(x) for x in str(weapon_attr or "").split(",")
        if x.strip().isdigit()
    }
    attack_attr_keys_list = attack_attr_keys(attack_attr)
    nullify = attr_nullify == "1"
    atk_star_i = int(atk_star) if str(atk_star).isdigit() else 0
    def_star_i = int(def_star) if str(def_star).isdigit() else 0
    on = {
        "atk_u": set((atk_u_on or "").split(",")) if atk_u_on else set(),
        "atk_p": set((atk_p_on or "").split(",")) if atk_p_on else set(),
        "def_u": set((def_u_on or "").split(",")) if def_u_on else set(),
        "def_p": set((def_p_on or "").split(",")) if def_p_on else set(),
    }

    def ability_rows(table, owner_id, owner, own_unit, enemy_unit, vigor):
        if not owner:
            return [], 0, 0
        rows = conn.execute(
            f"SELECT id, name, traits FROM {table} WHERE {owner_id} = ?",
            (owner["id"],),
        )
        out = []
        auto_up = 0
        auto_down = 0
        for rid, rname, traits in rows:
            for t in _json_list(traits):
                cond = t.get("active_condition") or {}
                has_cond = any(
                    cond.get(k) not in (None, "", 0, False)
                    for k in (
                        "unit_role", "unit_tags", "unit_series", "weapon_attribute",
                        "map_battle_action", "hp_type", "tension", "turn_number",
                        "hp_rate_lte_threshold", "hp_rate_gte_threshold",
                    )
                )
                nullify_cond = bool(cond.get("weapon_attribute")) and nullify
                for si, seg in enumerate(split_trait_stages(t.get("desc") or "")):
                    effs = _parse_ability_effects(seg)
                    if not effs:
                        continue
                    if not has_cond:
                        auto_up += sum(
                            e["pct"] for e in effs if e["kind"] == "dmg_up"
                        )
                        auto_down += sum(
                            e["pct"] for e in effs if e["kind"] == "dmg_down"
                        )
                        effs = [
                            e for e in effs
                            if e["kind"] in ("def_stack", "hp_recover")
                        ]
                        if not effs:
                            continue
                    is_special = any(
                        e["kind"] in ("hp_recover", "def_stack") for e in effs
                    )
                    met = _cond_met(
                        cond, own_unit, enemy_unit, weapon_attrs, tag_by_id,
                        ignore_unknown=is_special,
                        vigor=vigor,
                    )
                    if nullify_cond:
                        met = False
                    desc, _ = resolve_trait_text(
                        seg, cond, tag_by_id, series_by_id, unit_by_id
                    )
                    out.append({
                        "row_id": f"{table}:{rid}:{t.get('id')}:{si}",
                        "name": rname or "",
                        "effects": effs,
                        "met": met,
                        "desc": desc.strip().replace("\n", " "),
                    })
        return out, auto_up, auto_down

    atk_unit_ab, auto_u_up, _ = ability_rows(
        "unit_ability", "unit_id", atk_unit, atk_unit, def_unit, atk_vigor
    )
    atk_pilot_ab, auto_p_up, _ = ability_rows(
        "character_ability", "character_id", atk_pilot, atk_unit, def_unit,
        atk_vigor,
    )
    def_unit_ab, _, auto_u_down = ability_rows(
        "unit_ability", "unit_id", def_unit, def_unit, atk_unit, def_vigor
    )
    def_pilot_ab, _, auto_p_down = ability_rows(
        "character_ability", "character_id", def_pilot, def_unit, atk_unit,
        def_vigor,
    )
    conn.close()

    def sum_kind(rows, onset, kind):
        return sum(
            e["pct"]
            for r in rows if r["row_id"] in onset
            for e in r["effects"] if e["kind"] == kind
        )

    def sum_stat(rows, onset, stat):
        return sum(
            e["pct"]
            for r in rows if r["row_id"] in onset
            for e in r["effects"]
            if e["kind"] == "stat_pct" and e.get("stat") == stat
        )

    atk_damage = (
        auto_u_up + auto_p_up +
        sum_kind(atk_pilot_ab, on["atk_p"], "dmg_up")
        + sum_kind(atk_unit_ab, on["atk_u"], "dmg_up")
    )
    def_taken = (
        auto_u_down + auto_p_down +
        sum_kind(def_pilot_ab, on["def_p"], "dmg_down")
        + sum_kind(def_unit_ab, on["def_u"], "dmg_down")
    )
    atk_unit_extra = sum_kind(atk_unit_ab, on["atk_u"], "atk_pct")
    # 驾驶员能力里的「防御力提升」（如支援防御时自身防御力提升20%）提升的是所搭乘
    # 机体的防御基础值，因此与机体能力一起累加进 def_unit_extra（机体防御）；
    # 驾驶员自身的守备值提升才计入其自身防御（def_pilot_defense，走 stat_pct）。
    def_unit_extra = (
        sum_kind(def_unit_ab, on["def_u"], "def_pct")
        + sum_kind(def_pilot_ab, on["def_p"], "def_pct")
    )
    def_pilot_stat_def = sum_stat(def_pilot_ab, on["def_p"], "defense")
    try:
        atk_us_pct = float(atk_unit_skill or 0)
    except (TypeError, ValueError):
        atk_us_pct = 0
    try:
        def_us_pct = float(def_unit_skill or 0)
    except (TypeError, ValueError):
        def_us_pct = 0
    try:
        atk_ship_pct = float(atk_ship or 0)
    except (TypeError, ValueError):
        atk_ship_pct = 0
    try:
        atk_support_pct = float(atk_support or 0)
    except (TypeError, ValueError):
        atk_support_pct = 0
    try:
        atk_op_pct = float(atk_op or 0)
    except (TypeError, ValueError):
        atk_op_pct = 0
    try:
        def_ship_pct = float(def_ship or 0)
    except (TypeError, ValueError):
        def_ship_pct = 0
    try:
        def_support_pct = float(def_support or 0)
    except (TypeError, ValueError):
        def_support_pct = 0
    try:
        def_op_pct = float(def_op or 0)
    except (TypeError, ValueError):
        def_op_pct = 0
    try:
        atk_fixed_v = int(atk_fixed or 0)
    except (TypeError, ValueError):
        atk_fixed_v = 0
    try:
        def_fixed_v = int(def_fixed or 0)
    except (TypeError, ValueError):
        def_fixed_v = 0

    atk_unit_attack = None
    if atk_unit:
        atk_unit_attack = star_value(
            atk_unit["max_attack"],
            atk_unit["bonuses"].get("attack", 0) + atk_unit_extra
            + atk_us_pct + atk_ship_pct + atk_support_pct + atk_op_pct,
            atk_star_i,
        )[0] + atk_fixed_v
    def_unit_defense = None
    if def_unit:
        def_unit_defense = star_value(
            def_unit["max_defense"],
            def_unit["bonuses"].get("defense", 0) + def_unit_extra
            + def_us_pct + def_ship_pct + def_support_pct + def_op_pct,
            def_star_i,
        )[0] + def_fixed_v
    def_unit_hp = None
    if def_unit:
        def_unit_hp = star_value(
            def_unit["max_hp"],
            def_unit["bonuses"].get("hp", 0),
            def_star_i,
        )[0]
    atk_pilot_attack = None
    if atk_pilot and attack_attr_keys_list:
        skill_pcts = {
            "ranged": atk_skill_ranged, "melee": atk_skill_melee, "awaken": atk_skill_awaken,
        }
        candidates = []
        for key in attack_attr_keys_list:
            if key not in atk_pilot["stats"]:
                continue
            try:
                skill_pct = float(skill_pcts.get(key, 0) or 0)
            except (TypeError, ValueError):
                skill_pct = 0
            ability_pct = sum_stat(atk_pilot_ab, on["atk_p"], key)
            candidates.append(star_value(
                atk_pilot["stats"][key],
                atk_pilot["bonuses"].get(key, 0) + ability_pct + skill_pct,
                0,
            )[0])
        if candidates:
            atk_pilot_attack = max(candidates)
    def_pilot_defense = None
    if def_pilot:
        def_pilot_defense = star_value(
            def_pilot["stats"]["defense"],
            def_pilot["bonuses"].get("defense", 0) + def_pilot_stat_def,
            0,
        )[0]

    return {
        "atk_unit_attack": atk_unit_attack,
        "atk_pilot_attack": atk_pilot_attack,
        "def_unit_defense": def_unit_defense,
        "def_unit_hp": def_unit_hp,
        "def_pilot_defense": def_pilot_defense,
        "attacker_damage_bonus": atk_damage,
        "defender_damage_taken": def_taken,
        "abilities": {
            "atk_unit": atk_unit_ab,
            "atk_pilot": atk_pilot_ab,
            "def_unit": def_unit_ab,
            "def_pilot": def_pilot_ab,
        },
    }


def _validate_sqlite_db(path: Path) -> bool:
    """校验上传文件是否为可用的 SQLite 资料库备份。"""
    try:
        with path.open("rb") as f:
            if f.read(16) != b"SQLite format 3\x00":
                return False
        conn = dbutil.connect_ro(path)
        try:
            tables = {
                r[0] for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
        finally:
            conn.close()
        return {"unit", "character", "supporter", "stage"}.issubset(tables)
    except (sqlite3.Error, OSError):
        return False


# 需要写入口令的 POST 接口（公开站点只读；配置 GGET_WRITE_TOKEN 后凭口令放行）
WRITE_POST_PATHS = frozenset({
    "/api/crawl",
    "/api/sync",
    "/api/refetch-unit-apply",
    "/api/refetch-char-apply",
    "/api/unit-edit",
    "/api/char-edit",
    "/api/char-sync",
    "/api/unit-sync",
    "/api/import",
    "/api/team/save",
    "/api/team/delete",
    "/api/team/config",
    "/api/unit-pilot/edit",
})


def _write_token() -> str:
    return (os.environ.get("GGET_WRITE_TOKEN") or "").strip()


def _check_write_auth(headers) -> tuple[bool, str]:
    """校验写入口令：请求头 X-GGET-Token 或 Authorization: Bearer <token>。"""
    expected = _write_token()
    if not expected:
        return False, "写接口未配置口令（服务端需设置 GGET_WRITE_TOKEN）"
    got = ""
    try:
        got = (headers.get("X-GGET-Token") or "").strip()
        if not got:
            auth = headers.get("Authorization") or ""
            if auth.lower().startswith("bearer "):
                got = auth[7:].strip()
    except Exception:
        got = ""
    if not got:
        return False, "缺少写入口令（请求头 X-GGET-Token）"
    if not hmac.compare_digest(got, expected):
        return False, "写入口令不正确"
    return True, ""


class Handler(BaseHTTPRequestHandler):
    server_version = "GundamDB/0.1"

    def log_message(self, fmt, *args):  # 保持安静，可自行取消注释
        pass

    def _send_json(self, obj, status=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_file_download(self, path: Path, filename: str):
        size = path.stat().st_size
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(size))
        self.send_header(
            "Content-Disposition", f'attachment; filename="{filename}"'
        )
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        with path.open("rb") as f:
            while True:
                chunk = f.read(1 << 20)
                if not chunk:
                    break
                self.wfile.write(chunk)

    def _read_upload(self, max_bytes: int) -> Path | None:
        """把上传内容流式写入临时文件；失败返回 None。"""
        try:
            content_length = int(self.headers.get("Content-Length") or 0)
        except (TypeError, ValueError):
            return None
        if content_length <= 0 or content_length > max_bytes:
            return None
        tmp = config.DB_PATH.with_name(config.DB_PATH.name + ".import.tmp")
        tmp.parent.mkdir(parents=True, exist_ok=True)
        remaining = content_length
        try:
            with tmp.open("wb") as out:
                while remaining > 0:
                    chunk = self.rfile.read(min(1 << 20, remaining))
                    if not chunk:
                        break
                    out.write(chunk)
                    remaining -= len(chunk)
        except OSError:
            tmp.unlink(missing_ok=True)
            return None
        if remaining > 0:
            tmp.unlink(missing_ok=True)
            return None
        return tmp

    @staticmethod
    def _cleanup_import_files(tmp: Path):
        for p in (tmp, Path(str(tmp) + "-shm"), Path(str(tmp) + "-wal")):
            try:
                p.unlink(missing_ok=True)
            except OSError:
                pass

    def _handle_api(self, path: str, q: dict):
        if path == "/api/write-auth":
            ok, err = _check_write_auth(self.headers)
            return self._send_json(
                {"ok": ok, "error": "" if ok else err, "auth_required": True},
                200 if ok else 401,
            )
        if path == "/api/team/preview":
            try:
                raw = q.get("data", [""])[0]
                if len(raw) > 3000:
                    raise ValueError()
                data = json.loads(raw)
                pairs = data["pairs"]
                if not isinstance(pairs, list) or not 1 <= len(pairs) <= 5:
                    raise ValueError()
                for p in pairs:
                    for k in ("unit_id", "pilot_id", "weapon_id", "star"):
                        if type(p[k]) is not int or not 0 <= p[k] <= 10**18:
                            raise ValueError()
                    if p["star"] > 3:
                        raise ValueError()
                supporter = data.get("supporter_id")
                if supporter is not None and (type(supporter) is not int or not 0 < supporter <= 10**18):
                    raise ValueError()
                step = data.get("break_step", 3)
                enemy = data.get("custom_enemy") or {}
                if type(step) is not int or not 0 <= step <= 10 or not isinstance(enemy, dict):
                    raise ValueError()
                for value in enemy.values():
                    if type(value) not in (int, float) or not 0 <= value <= 10000000:
                        raise ValueError()
                result = pairing.team_score(pairs, supporter_id=supporter, break_step=step,
                                            bench=str(data.get("bench", "low")), custom_enemy=enemy)
            except (TypeError, ValueError, KeyError, OverflowError):
                return self._send_json({"error": "请检查编队参数"}, 400)
            return self._send_json(result)
        if path == "/api/additions":
            return self._send_json(recent_additions())
        if path == "/api/guide":
            return self._send_json(guide_index())
        if path == "/api/summary":
            return self._send_json(api_summary())
        if path == "/api/crawl-status":
            return self._send_json(crawl_status())
        if path == "/api/crawl-edits":
            return self._send_json(api_crawl_edits())
        if path == "/api/edit-history":
            return self._send_json(api_edit_history())
        if path == "/api/sync-diff":
            return self._send_json(cloud_diff())
        if path == "/api/sync-status":
            return self._send_json(sync_status())
        if path == "/api/weapon-effects":
            return self._send_json(api_weapon_effects())
        if path == "/api/abilities":
            return self._send_json(api_abilities())
        if path == "/api/supporter-panel":
            return self._send_json(api_supporter_panel())
        if path == "/api/unit-sync-diff":
            try:
                uid = int(q.get("unit_id", ["0"])[0])
            except ValueError:
                uid = 0
            return self._send_json(unit_sync_diff(uid))
        if path == "/api/refetch-unit-diff":
            try:
                uid = int(q.get("unit_id", ["0"])[0])
            except ValueError:
                uid = 0
            return self._send_json(refetch_unit_diff(uid))
        # 这两个是写操作（会用网页数据覆盖本地），只接受 POST；
        # 旧版前端/缓存若仍以 GET 调用，给出明确提示而不是静默 404。
        if path in ("/api/refetch-unit-apply", "/api/refetch-char-apply"):
            return self._send_json(
                {"error": "该操作会覆盖本地数据，请改用 POST 调用"}, 405
            )
        if path == "/api/char-sync-diff":
            try:
                cid = int(q.get("char_id", ["0"])[0])
            except ValueError:
                cid = 0
            return self._send_json(character_sync_diff(cid))
        if path == "/api/refetch-char-diff":
            try:
                cid = int(q.get("char_id", ["0"])[0])
            except ValueError:
                cid = 0
            return self._send_json(refetch_character_diff(cid))
        if path == "/api/export":
            if not config.DB_PATH.exists():
                return self._send_json({"error": "数据库不存在"}, 404)
            # 导出前用在线备份 API 生成一致快照（含尚未 checkpoint 的 WAL 内容），
            # 避免直接下发主库时「库头已更新、WAL 未跟上」导致下载包不可用。
            try:
                with TemporaryDirectory(prefix="gge_export_") as td:
                    snap = Path(td) / "gundam.db"
                    dbutil.backup_db_file(config.DB_PATH, snap)
                    return self._send_file_download(snap, "gundam.db")
            except (sqlite3.Error, OSError) as exc:
                return self._send_json({"error": f"导出失败：{exc}"}, 500)
        if path == "/api/series":
            return self._send_json(api_series())
        if path == "/api/tags":
            return self._send_json(api_tags(q.get("kind", [""])[0]))
        if path == "/api/skillnames":
            return self._send_json(api_skillnames())
        if path == "/api/support-labels":
            return self._send_json(api_support_labels())
        if path == "/api/canonical":
            try:
                unit_id = int(q.get("unit_id", ["0"])[0])
            except ValueError:
                unit_id = 0
            try:
                pilot_id = int(q.get("pilot_id", ["0"])[0])
            except ValueError:
                pilot_id = 0
            return self._send_json(pairing.canonical_assoc(
                unit_id=unit_id, pilot_id=pilot_id
            ))
        if path == "/api/unit-pilot":
            limit = min(int(q.get("limit", ["50"])[0]), 200)
            offset = max(int(q.get("offset", ["0"])[0]), 0)
            return self._send_json(api_unit_pilot_list(
                q.get("signal", [""])[0], q.get("q", [""])[0], limit, offset
            ))
        if path == "/api/pairing/match":
            try:
                unit_id = int(q.get("unit_id", ["0"])[0])
            except ValueError:
                unit_id = 0
            action = q.get("action", ["attack"])[0]
            weapon_id = q.get("weapon_id", [""])[0]
            bench = q.get("bench", ["low"])[0]
            enemy = {}
            for key, param in (
                ("vigor", "evigor"), ("terrain", "eterrain"),
                ("crit_rate", "ecrit"),
                ("ext_pct", "ext_pct"), ("ext_fixed", "ext_fixed"),
                ("hp_pct", "hp_pct"), ("hp_fixed", "hp_fixed"),
                ("atk_us", "atk_us"),
                ("wp_ov", "wp_ov"), ("crit_ov", "crit_ov"),
                ("critdmg_ov", "critdmg_ov"),
            ):
                enemy[key] = q.get(param, [""])[0]
            filters = {}
            for key, param in (
                ("q", "pq"), ("rarity", "prarity"), ("acq", "pacq"),
                ("series", "pseries"), ("type", "ptype"), ("tags", "ptags"),
                ("tag_mode", "ptag_mode"), ("skills", "pskills"),
                ("skill_mode", "pskill_mode"), ("support", "psupport"),
                ("match", "pmatch"), ("sort", "sort"), ("order", "order"),
                # 形态开关：机体（uform/ufullcond）与驾驶员（pform）分别传入
                ("uform", "uform"), ("ufullcond", "ufullcond"), ("pform", "pform"),
            ):
                filters[key] = q.get(param, [""])[0]
            if action == "defense":
                for key, param in (
                    ("unit_attack", "eua"), ("pilot_attack", "epa"),
                    ("power", "ewp"), ("weapon_type", "ewt"),
                    ("weapon_attack", "ewaa"), ("tags", "etags"),
                    ("series", "eseries"), ("guard", "eguard"),
                    ("ignore_reduction", "eir"),
                ):
                    enemy[key] = q.get(param, [""])[0]
            return self._send_json(pairing.match_pilot(
                unit_id, action, weapon_id, bench, enemy, filters
            ))
        if path == "/api/pairing/default-enemy":
            return self._send_json(pairing.default_enemy())
        if path == "/api/supporter-skillnames":
            return self._send_json(api_supporter_skillnames())
        if path == "/api/units":
            limit = min(int(q.get("limit", ["25"])[0]), 100)
            offset = max(int(q.get("offset", ["0"])[0]), 0)
            return self._send_json(api_units(
                q.get("q", [""])[0], q.get("rarity", [""])[0],
                q.get("acq", [""])[0], q.get("series", [""])[0], q.get("type", [""])[0],
                q.get("tags", [""])[0], q.get("tag_mode", ["all"])[0],
                q.get("match", ["and"])[0], q.get("wfx", [""])[0],
                q.get("wfx_mode", ["any"])[0], q.get("cond", [""])[0],
                q.get("sort", [""])[0], q.get("order", ["desc"])[0],
                limit, offset, q.get("facets", ["0"])[0] == "1",
                q.get("form", [""])[0], q.get("fullcond", ["0"])[0] == "1"))
        if path == "/api/characters":
            limit = min(int(q.get("limit", ["25"])[0]), 100)
            offset = max(int(q.get("offset", ["0"])[0]), 0)
            return self._send_json(api_characters(
                q.get("q", [""])[0], q.get("rarity", [""])[0], q.get("series", [""])[0],
                q.get("type", [""])[0], q.get("tags", [""])[0],
                q.get("tag_mode", ["all"])[0], q.get("match", ["and"])[0],
                q.get("skills", [""])[0], q.get("skill_mode", ["any"])[0],
                q.get("support", [""])[0],
                q.get("sort", [""])[0],
                q.get("order", ["desc"])[0], limit, offset,
                q.get("facets", ["0"])[0] == "1", q.get("form", [""])[0]))
        if path == "/api/supporters":
            limit = min(int(q.get("limit", ["25"])[0]), 100)
            offset = max(int(q.get("offset", ["0"])[0]), 0)
            return self._send_json(api_supporters(
                q.get("q", [""])[0], q.get("tags", [""])[0],
                q.get("tag_mode", ["any"])[0],
                q.get("skills", [""])[0], q.get("skill_mode", ["any"])[0],
                q.get("sort", [""])[0], q.get("order", ["desc"])[0],
                limit, offset, q.get("affected_tags", [""])[0],
                q.get("exclude", [""])[0], q.get("facets", ["0"])[0] == "1"))
        if path == "/api/search":
            limit = min(int(q.get("limit", ["25"])[0]), 100)
            offset = max(int(q.get("offset", ["0"])[0]), 0)
            return self._send_json(api_search(
                q.get("type", [""])[0], q.get("q", [""])[0],
                q.get("kind", ["all"])[0],
                q.get("sort", [""])[0], q.get("order", ["desc"])[0],
                limit, offset))
        if path == "/api/picker/units" or path == "/api/picker/pilots":
            kind = path.split("/")[-1]
            limit = min(int(q.get("limit", ["20"])[0]), 100)
            offset = max(int(q.get("offset", ["0"])[0]), 0)
            return self._send_json(api_picker(
                kind, q.get("q", [""])[0], q.get("source", ["library"])[0],
                q.get("rarity", [""])[0], q.get("type", [""])[0],
                q.get("series", [""])[0], q.get("tags", [""])[0],
                q.get("tag_mode", ["any"])[0], q.get("sort", [""])[0],
                q.get("order", ["desc"])[0], limit, offset,
                acq=q.get("acq", [""])[0], wfx=q.get("wfx", [""])[0],
                wfx_mode=q.get("wfx_mode", ["any"])[0],
                skills=q.get("skills", [""])[0],
                skill_mode=q.get("skill_mode", ["any"])[0],
                support=q.get("support", [""])[0],
                exclude=q.get("exclude", [""])[0],
                match=q.get("match", ["and"])[0], cond=q.get("cond", [""])[0],
                form=q.get("form", [""])[0],
                full_cond=q.get("fullcond", ["0"])[0] == "1"))
        if path == "/api/stages":
            limit = min(int(q.get("limit", ["25"])[0]), 100)
            offset = max(int(q.get("offset", ["0"])[0]), 0)
            return self._send_json(api_stages(q.get("q", [""])[0], limit, offset))
        if path == "/api/damage":
            return self._send_json(api_damage(q))
        if path == "/api/damage-sim":
            return self._send_json(api_damage_sim(q))
        if path == "/api/damage-bonus":
            return self._send_json(api_damage_bonus(
                q.get("atk_uid", [""])[0], q.get("atk_usrc", [""])[0],
                q.get("atk_pid", [""])[0], q.get("atk_psrc", [""])[0],
                q.get("def_uid", [""])[0], q.get("def_usrc", [""])[0],
                q.get("def_pid", [""])[0], q.get("def_psrc", [""])[0],
                q.get("weapon_attr", [""])[0], q.get("attack_attr", [""])[0],
                q.get("attr_nullify", ["0"])[0],
                q.get("atk_u_on", [""])[0], q.get("atk_p_on", [""])[0],
                q.get("def_u_on", [""])[0], q.get("def_p_on", [""])[0],
                q.get("atk_star", ["0"])[0], q.get("def_star", ["0"])[0],
                q.get("atk_unit_skill", ["0"])[0],
                q.get("def_unit_skill", ["0"])[0],
                q.get("atk_ship", ["0"])[0], q.get("atk_support", ["0"])[0],
                q.get("atk_op", ["0"])[0],
                q.get("atk_fixed", ["0"])[0],
                q.get("def_ship", ["0"])[0], q.get("def_support", ["0"])[0],
                q.get("def_op", ["0"])[0],
                q.get("def_fixed", ["0"])[0],
                q.get("atk_skill_ranged", ["0"])[0],
                q.get("atk_skill_melee", ["0"])[0],
                q.get("atk_skill_awaken", ["0"])[0],
                q.get("atk_vigor", ["normal"])[0],
                q.get("def_vigor", ["normal"])[0]))
        if path == "/api/team/list":
            return self._send_json(api_team_list())
        if path == "/api/team/support-buckets":
            # 生产 nginx 是只读站点（只放行 GET/HEAD），这里提供 GET + payload JSON，
            # 让支援分堆筛选在公网站点也能用；POST 版本保留给本地/内网调用。
            payload: dict = {}
            raw = q.get("payload", [""])[0]
            if raw:
                try:
                    parsed = json.loads(raw)
                    if isinstance(parsed, dict):
                        payload = parsed
                except (ValueError, TypeError):
                    payload = {}
            return self._send_json(api_support_buckets(payload))
        parts = path.split("/")
        if len(parts) == 4 and parts[1] == "api":
            kind, item_id = parts[2], parts[3]
            try:
                item_id = int(item_id)
            except ValueError:
                return self._send_json({"error": "bad id"}, 400)
            data = None
            if kind == "units":
                data = api_unit_detail(item_id)
            elif kind == "characters":
                data = api_character_detail(item_id)
            elif kind == "supporters":
                data = api_supporter_detail(item_id)
            elif kind == "stages":
                data = api_stage_detail(item_id)
            if data is None:
                return self._send_json({"error": "not found"}, 404)
            return self._send_json(data)
        return self._send_json({"error": "unknown api"}, 404)

    def _handle_static(self, path: str):
        if path == "/":
            path = "/index.html"
        rel = Path(path.lstrip("/"))
        full = (WEB_DIR / rel).resolve()
        if not str(full).startswith(str(WEB_DIR.resolve())) or not full.is_file():
            self.send_error(404)
            return
        body = full.read_bytes()
        ctype = mimetypes.guess_type(full.name)[0] or "application/octet-stream"
        self.send_response(200)
        self.send_header("Content-Type", ctype + ("; charset=utf-8" if ctype.startswith("text/") else ""))
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _require_write(self) -> bool:
        ok, err = _check_write_auth(self.headers)
        if not ok:
            self._send_json(
                {"ok": False, "error": err, "auth_required": True}, 401
            )
            return False
        return True

    def do_GET(self):
        parsed = urlparse(self.path)
        try:
            if parsed.path.startswith("/api/"):
                self._handle_api(parsed.path, parse_qs(parsed.query))
            else:
                self._handle_static(parsed.path)
        except Exception as exc:  # 兜底：避免连接挂死
            try:
                self._send_json({"error": str(exc)}, 500)
            except Exception:
                pass

    def do_POST(self):
        try:
            api_path = self.path.split("?")[0]
            if api_path in WRITE_POST_PATHS and not self._require_write():
                return
            if api_path == "/api/team/support-buckets":
                length = int(self.headers.get("Content-Length") or 0)
                body: dict = {}
                if 0 < length <= 512 * 1024:
                    try:
                        parsed = json.loads(
                            self.rfile.read(length).decode("utf-8") or "{}"
                        )
                        if isinstance(parsed, dict):
                            body = parsed
                    except (ValueError, UnicodeDecodeError):
                        body = {}
                return self._send_json(api_support_buckets(body))
            if api_path == "/api/crawl":
                length = int(self.headers.get("Content-Length") or 0)
                body = {}
                if length > 0:
                    try:
                        parsed = json.loads(
                            self.rfile.read(length).decode("utf-8") or "{}"
                        )
                        if isinstance(parsed, dict):
                            body = parsed
                    except (ValueError, UnicodeDecodeError):
                        body = {}
                return self._send_json(start_crawl(body.get("preserve")))
            if api_path == "/api/sync":
                length = int(self.headers.get("Content-Length") or 0)
                body = {}
                if length > 0:
                    try:
                        body = json.loads(
                            self.rfile.read(length).decode("utf-8") or "{}"
                        )
                    except (ValueError, UnicodeDecodeError):
                        body = {}
                return self._send_json(start_sync(body.get("direction", "")))
            if api_path in ("/api/refetch-unit-apply", "/api/refetch-char-apply"):
                length = int(self.headers.get("Content-Length") or 0)
                body = {}
                if length > 0:
                    try:
                        parsed = json.loads(
                            self.rfile.read(length).decode("utf-8") or "{}"
                        )
                        if isinstance(parsed, dict):
                            body = parsed
                    except (ValueError, UnicodeDecodeError):
                        body = {}
                if api_path == "/api/refetch-unit-apply":
                    try:
                        uid = int(body.get("unit_id") or 0)
                    except (TypeError, ValueError):
                        uid = 0
                    return self._send_json(refetch_unit_apply(uid))
                try:
                    cid = int(body.get("char_id") or 0)
                except (TypeError, ValueError):
                    cid = 0
                return self._send_json(refetch_character_apply(cid))
            if api_path == "/api/unit-edit":
                length = int(self.headers.get("Content-Length") or 0)
                body = {}
                if length > 0:
                    try:
                        parsed = json.loads(
                            self.rfile.read(length).decode("utf-8") or "{}"
                        )
                        if isinstance(parsed, dict):
                            body = parsed
                    except (ValueError, UnicodeDecodeError):
                        body = {}
                preview = parse_qs(urlparse(self.path).query).get(
                    "preview", ["0"]
                )[0] == "1"
                return self._send_json(api_unit_edit(body, preview=preview))
            if api_path == "/api/char-edit":
                length = int(self.headers.get("Content-Length") or 0)
                body = {}
                if length > 0:
                    try:
                        parsed = json.loads(
                            self.rfile.read(length).decode("utf-8") or "{}"
                        )
                        if isinstance(parsed, dict):
                            body = parsed
                    except (ValueError, UnicodeDecodeError):
                        body = {}
                preview = parse_qs(urlparse(self.path).query).get(
                    "preview", ["0"]
                )[0] == "1"
                return self._send_json(api_character_edit(body, preview=preview))
            if api_path == "/api/char-sync":
                length = int(self.headers.get("Content-Length") or 0)
                body = {}
                if length > 0:
                    try:
                        parsed = json.loads(
                            self.rfile.read(length).decode("utf-8") or "{}"
                        )
                        if isinstance(parsed, dict):
                            body = parsed
                    except (ValueError, UnicodeDecodeError):
                        body = {}
                try:
                    cid = int(body.get("char_id") or 0)
                except (TypeError, ValueError):
                    cid = 0
                return self._send_json(character_sync_push(cid))
            if api_path == "/api/unit-sync":
                length = int(self.headers.get("Content-Length") or 0)
                body = {}
                if length > 0:
                    try:
                        parsed = json.loads(
                            self.rfile.read(length).decode("utf-8") or "{}"
                        )
                        if isinstance(parsed, dict):
                            body = parsed
                    except (ValueError, UnicodeDecodeError):
                        body = {}
                try:
                    uid = int(body.get("unit_id") or 0)
                except (TypeError, ValueError):
                    uid = 0
                return self._send_json(unit_sync_push(uid))
            if api_path == "/api/import":
                tmp = self._read_upload(max_bytes=512 * 1024 * 1024)
                if tmp is None:
                    return self._send_json(
                        {"error": "上传无效或文件超过 512MB"}, 400
                    )
                if not _validate_sqlite_db(tmp):
                    self._cleanup_import_files(tmp)
                    return self._send_json(
                        {"error": "文件不是有效的数据库备份"}, 400
                    )
                # 安全换库：先 checkpoint + 清边车，再 replace；被占用时给可读提示
                try:
                    dbutil.swap_db_file(tmp, config.DB_PATH)
                except PermissionError as exc:
                    self._cleanup_import_files(tmp)
                    return self._send_json({"error": str(exc)}, 409)
                self._cleanup_import_files(tmp)
                pairing.reset_caches()
                info = api_summary()
                return self._send_json({
                    "ok": True,
                    "message": "导入成功，数据库已保存到本地",
                    "counts": info["counts"],
                })
            if api_path in ("/api/team/save", "/api/team/delete",
                            "/api/team/config"):
                length = int(self.headers.get("Content-Length") or 0)
                body = {}
                if length > 0:
                    try:
                        parsed = json.loads(
                            self.rfile.read(length).decode("utf-8") or "{}"
                        )
                        if isinstance(parsed, dict):
                            body = parsed
                    except (ValueError, UnicodeDecodeError):
                        body = {}
                if api_path == "/api/team/save":
                    return self._send_json(api_team_save(body))
                if api_path == "/api/team/delete":
                    return self._send_json(api_team_delete(body))
                return self._send_json(api_team_config(body))
            if api_path == "/api/team/score":
                length = int(self.headers.get("Content-Length") or 0)
                body = {}
                if length > 0:
                    try:
                        parsed = json.loads(
                            self.rfile.read(length).decode("utf-8") or "{}"
                        )
                        if isinstance(parsed, dict):
                            body = parsed
                    except (ValueError, UnicodeDecodeError):
                        body = {}
                return self._send_json(pairing.team_score(
                    body.get("pairs") or [],
                    supporter_id=body.get("supporter_id"),
                    break_step=body.get("break_step", 3),
                    bench=body.get("bench", "low"),
                    custom_enemy=body.get("custom_enemy"),
                ))
            if api_path == "/api/unit-pilot/edit":
                length = int(self.headers.get("Content-Length") or 0)
                body = {}
                if length > 0:
                    try:
                        parsed = json.loads(
                            self.rfile.read(length).decode("utf-8") or "{}"
                        )
                        if isinstance(parsed, dict):
                            body = parsed
                    except (ValueError, UnicodeDecodeError):
                        body = {}
                return self._send_json(api_unit_pilot_edit(body))
            return self._send_json({"error": "unknown api"}, 404)
        except Exception as exc:  # 兜底：避免连接挂死
            try:
                self._send_json({"error": str(exc)}, 500)
            except Exception:
                pass


def run_server(port: int = 8765) -> None:
    if not config.DB_PATH.exists():
        print(f"提示：本地数据库不存在（{config.DB_PATH}），概览页可导入数据库文件。")
    else:
        # 幂等补建驾驶员编辑日志表（已有数据库不会自动跑 SCHEMA）
        try:
            with _rw() as c:
                _ensure_char_edit_log(c)
                c.commit()
        except Exception as exc:  # noqa: BLE001
            print(f"补建 character_edit_log 失败：{exc}")
        try:
            with _rw() as c:
                _ensure_team_tables(c)
                c.commit()
        except Exception as exc:  # noqa: BLE001
            print(f"补建 team 表失败：{exc}")
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    server.daemon_threads = True
    print(f"GGE 资料库已启动：http://127.0.0.1:{port}")
    print(f"按 Ctrl+C 停止（数据来自 {config.DB_PATH}）")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
