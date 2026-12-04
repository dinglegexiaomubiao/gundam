"""soshage gget 全量抓取编排（zh-CN，断点续传）。"""
from __future__ import annotations

import json
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from . import api, config
from .api import RateLimitAbort


def _save(rel: str, obj) -> Path:
    return api.atomic_write_json(config.RAW_DIR / rel, obj)


def _load(rel: str):
    with open(config.RAW_DIR / rel, encoding="utf-8") as fh:
        return json.load(fh)


def _fetch_many(kind: str, ids: list, path_prefix: str, refresh: bool = False,
                force_ids: "set[int] | None" = None,
                on_progress=None) -> list[tuple[int, str]]:
    """分批并发抓取某类详情，已存在则跳过；批次间长暂停；限流时整体终止。

    refresh=True 时已存在的文件也重新抓取（用于周期性全量刷新旧数据）。
    force_ids 内的条目即使详情文件已存在也重新抓取（用于增量模式下刷新变更项）。
    on_progress(kind, done, total) 用于上报当前类别的抓取进度（done 为累计完成数）。
    """
    failures: list[tuple[int, str]] = []
    total_done = 0
    total = len(ids)
    if on_progress:
        on_progress(kind, 0, total)

    for batch_start in range(0, total, config.BATCH_SIZE):
        batch = ids[batch_start:batch_start + config.BATCH_SIZE]
        print(f"  [{kind}] 批次 {batch_start // config.BATCH_SIZE + 1} "
              f"({len(batch)} 条)，已累计 {total_done}/{total}")
        done = 0
        abort_reason = None
        force = force_ids or ()

        def one(item_id: int):
            rel = Path(kind) / f"{item_id}.json"
            if not refresh and item_id not in force and (config.RAW_DIR / rel).exists():
                return "skip", item_id
            data = api.http_get_json(f"{path_prefix}/{item_id}")
            if kind == "unit" and (not isinstance(data, dict) or data.get("id") != item_id):
                raise ValueError("返回的详情格式或 ID 与请求不符")
            _save(rel, data)
            return "ok", item_id

        with ThreadPoolExecutor(max_workers=config.MAX_WORKERS) as pool:
            futures = {pool.submit(one, item_id): item_id for item_id in batch}
            for fut in as_completed(futures):
                done += 1
                item_id = futures[fut]
                try:
                    status, _ = fut.result()
                    if status == "ok":
                        total_done += 1
                except RateLimitAbort as exc:
                    if abort_reason is None:
                        abort_reason = f"{path_prefix}/{item_id}: {exc}"
                    total_done += 1
                except Exception as exc:
                    failures.append((item_id, str(exc)))
                    total_done += 1
                if done % 50 == 0 or done == len(batch):
                    print(f"  [{kind}] 本批 {done}/{len(batch)}")
                    if on_progress:
                        on_progress(kind, batch_start + done, total)

        if abort_reason:
            raise RateLimitAbort(
                f"触发站点限流，已终止抓取：{abort_reason}"
            )

        if batch_start + config.BATCH_SIZE < total:
            print(f"  [{kind}] 批次间暂停 {config.BATCH_PAUSE}s…")
            time.sleep(config.BATCH_PAUSE)

    return failures


def _fetch_list(path: str, params: dict | None = None, *, allow_empty: bool = False) -> list:
    data = api.http_get_json(path, params) if params else api.http_get_json(path)
    if not isinstance(data, list) or (not allow_empty and not data):
        raise ValueError(f"{path} 返回空列表或数据格式异常")
    return data


def fetch_dictionaries():
    series = _fetch_list("/series/v2", allow_empty=True)
    _save("series/v2.json", series)
    faction = _fetch_list("/faction", allow_empty=True)
    _save("faction.json", faction)
    print(f"系列 {len(series)}，阵营 {len(faction)}")
    return series, faction


# unit/min.json 与机体详情文件在 stats 中共同包含的字段（用于变更检测）
_UNIT_STAT_FIELDS = (
    "hp", "en", "attack", "defense", "mobility", "movement",
    "max_hp", "max_en", "max_attack", "max_defense", "max_mobility", "max_movement",
    "sp_hp", "sp_en", "sp_attack", "sp_defense", "sp_mobility", "sp_movement",
    "sp_max_hp", "sp_max_en", "sp_max_attack", "sp_max_defense",
    "sp_max_mobility", "sp_max_movement",
)


def _unit_tag_names(u: dict) -> set:
    return {t["tag"]["name"] for t in u.get("tags") or [] if t.get("tag")}


def _stale_unit_ids(units_min: list) -> set:
    """对比新下载的 /unit/min 与本地详情文件，找出属性或标签发生变化的机体 id。

    build_db 只读详情文件（unit/{id}.json），而增量模式会跳过已存在的详情文件，
    导致游戏对旧机体的数值/标签改动永远抓不到。min.json 每次爬取都会重新下载，
    且其 stats/tags 与同一时刻的详情文件严格一致，用它做变更检测：命中者强制重抓。
    详情文件缺失的机体也视为需抓取（与既有「新机体」逻辑一致）。
    """
    stale: set = set()
    for m in units_min:
        uid = m.get("id")
        if uid is None:
            continue
        path = config.RAW_DIR / "unit" / f"{uid}.json"
        if not path.exists():
            stale.add(uid)
            continue
        try:
            u = _load(f"unit/{uid}.json")
        except (OSError, ValueError):
            stale.add(uid)
            continue
        ms = m.get("stats") or {}
        us = u.get("stats") or {}
        if any(ms[f] != us.get(f) for f in _UNIT_STAT_FIELDS if f in ms):
            stale.add(uid)
            continue
        if _unit_tag_names(m) != _unit_tag_names(u):
            stale.add(uid)
    return stale


def fetch_units(limit: int | None = None, refresh: bool = False, on_progress=None,
                *, retry_ids: set[int] | None = None):
    units_min = _fetch_list("/unit/min", {"order_by": "rarity:desc"})
    _save("unit/min.json", units_min)
    force_ids: set = set()
    if not refresh:
        force_ids = _stale_unit_ids(units_min)
        if force_ids:
            print(f"检测到 {len(force_ids)} 台机体属性/标签有变更，将在本次增量中一并刷新")
        force_ids.update(retry_ids or ())
    ids = [u["id"] for u in units_min]
    print(f"机体列表 {len(ids)} 台")
    if limit:
        ids = ids[:limit]
    failed = _fetch_many("unit", ids, "/unit", refresh=refresh,
                         force_ids=force_ids, on_progress=on_progress)
    if retry_ids is not None:
        retry_ids.intersection_update(u["id"] for u in units_min)
        retry_ids.difference_update(ids)
        retry_ids.update(item_id for item_id, _ in failed)
    return failed


def fetch_characters(on_progress=None):
    chars = _fetch_list("/character", {"order_by": "rarity:desc"})
    _save("character.json", chars)
    print(f"驾驶员 {len(chars)} 人")
    if on_progress:
        on_progress("character", len(chars), len(chars))
    return chars


def fetch_supporters(on_progress=None):
    supporters = _fetch_list("/supporter", {"order_by": "rarity:desc"})
    _save("supporter.json", supporters)
    growth = _fetch_list("/supporter/growth")
    _save("supporter_growth.json", growth)
    print(f"支援角色 {len(supporters)} 个，成长记录 {len(growth)} 条")
    if on_progress:
        on_progress("supporter", len(supporters), len(supporters))
    return supporters, growth


def fetch_events(refresh: bool = False):
    story = api.http_get_json("/event/story")
    _save("event/story.json", story)
    ids = [e["event_id"] for e in story]
    failed = _fetch_many("event/story", ids, "/event/story", refresh=refresh)
    tower = api.http_get_json("/event/tower")
    _save("event/tower.json", tower)
    print(f"剧情事件 {len(story)} 个，塔楼事件 {len(tower)} 个")
    return story, tower, failed


def collect_stage_ids() -> list[int]:
    """从系列 / 事件数据中汇总所有需要抓取详情的关卡 ID。"""
    ids: set[int] = set()
    for s in _load("series/v2.json"):
        for st in s.get("scenario_stages") or []:
            ids.add(st["id"])
    for e in _load("event/story.json"):
        for b in e.get("boss") or []:
            ids.add(b["stage_id"])
    for e in _load("event/tower.json"):
        for st in (e.get("stage_group") or {}).get("stages") or []:
            ids.add(st["stage_id"])
    return sorted(ids)


def fetch_stages(limit: int | None = None, refresh: bool = False):
    ids = collect_stage_ids()
    print(f"关卡合计 {len(ids)} 个（主线 + 剧情 Boss + 塔楼）")
    if limit:
        ids = ids[:limit]
    return _fetch_many("stage", ids, "/stage", refresh=refresh)


def _pending_unit_ids() -> set[int]:
    try:
        previous = json.loads(config.MANIFEST_PATH.read_text(encoding="utf-8"))
        if "retry_unit_ids" in previous:
            return {int(item_id) for item_id in previous["retry_unit_ids"]}
        return {int(item_id) for item_id, _ in previous.get("failures", {}).get("unit", [])}
    except (OSError, ValueError, TypeError, AttributeError):
        return set()


def write_manifest(failures: dict[str, list], *, retry_ids: set[int], error: str | None = None) -> None:
    counts = {}
    for kind in ("series", "faction", "unit", "event/story", "stage"):
        base = config.RAW_DIR / kind
        counts[kind] = sum(1 for _ in base.glob("*.json"))
    for rel in ("character.json", "supporter.json", "supporter_growth.json",
                "event/story.json", "event/tower.json", "unit/min.json",
                "series/v2.json", "faction.json"):
        counts[rel] = (config.RAW_DIR / rel).exists()
    manifest = {
        "lang": config.LANG,
        "base": config.API_BASE,
        "fetched_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "counts": counts,
        "failures": {k: v for k, v in failures.items() if v},
        "retry_unit_ids": sorted(retry_ids),
    }
    if error:
        manifest["error"] = error
    api.atomic_write_json(config.MANIFEST_PATH, manifest)


def fetch_all(limit: int | None = None, refresh: bool = False,
              on_progress=None) -> dict[str, list]:
    """全量抓取编排。

    仅抓取四类核心数据：系列/阵营、机体、驾驶员、支援角色（其技能/能力/效果为子表，
    随上述三类一并入库）；关卡敌人（stage）及其数据源事件（event）不再抓取，以缩减内容与时长。
    on_progress(phase_label, done, total) 用于上报进度；done/total 为当前类别累计完成数。
    """
    failures: dict[str, list] = {}
    retry_ids = _pending_unit_ids()
    # 类别标签映射（kind -> 中文），供进度上报展示
    label_of = {
        "series": "系列与阵营", "faction": "系列与阵营",
        "unit": "机体", "character": "驾驶员", "supporter": "支援角色",
        "event/story": "剧情事件", "stage": "关卡敌人",
    }

    def prog(kind_or_label, done, total):
        if on_progress:
            on_progress(label_of.get(kind_or_label, kind_or_label), done, total)

    try:
        if on_progress:
            on_progress("系列与阵营", 0, 1)
        print("== 1/4 系列与阵营 ==")
        fetch_dictionaries()
        if on_progress:
            on_progress("系列与阵营", 1, 1)

        print("== 2/4 机体 ==")
        failures["unit"] = fetch_units(limit, refresh=refresh, on_progress=prog, retry_ids=retry_ids)

        print("== 3/4 驾驶员 ==")
        fetch_characters(on_progress=prog)

        print("== 4/4 支援角色 ==")
        fetch_supporters(on_progress=prog)
    except Exception as exc:
        write_manifest(failures, retry_ids=retry_ids, error=str(exc))
        raise
    write_manifest(failures, retry_ids=retry_ids)
    total_fail = sum(len(v) for v in failures.values())
    mode = "全量刷新" if refresh else "增量（跳过已有）"
    print(f"抓取完成（{mode}，已跳过关卡敌人与事件），共 {total_fail} 个失败项")
    return failures
