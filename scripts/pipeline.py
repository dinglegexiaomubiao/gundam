"""命令行入口：fetch / build / verify / update / backup / all。"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src import config  # noqa: E402
from src.cloud import restore_local_db_from_cloud  # noqa: E402
from src.db import build_db  # noqa: E402
from src.fetch import fetch_all  # noqa: E402
from src.maintain import (  # noqa: E402
    UPDATE_FAILED, UPDATE_PARTIAL, UpdateInProgress, backup_db, run_update, update_lock,
)
from src.verify import manifest_summary, verify  # noqa: E402
from src.webapp import run_server  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description="高达 G 世纪永恒资料库流水线")
    parser.add_argument(
        "step",
        choices=[
            "fetch", "build", "verify", "manifest",
            "update", "backup", "restore", "serve", "all",
        ],
        help="执行步骤（update = 备份+抓取+构建+校验+变更报告）",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="冒烟测试：机体详情最多抓 N 条",
    )
    parser.add_argument(
        "--refresh",
        action="store_true",
        help="fetch：已存在的详情也重新抓取（全量刷新）",
    )
    parser.add_argument(
        "--full",
        action="store_true",
        help="update：全量重抓所有详情（建议每月一次，刷新数值改动）",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=8765,
        help="本地 Web 端口（serve 步骤）",
    )
    args = parser.parse_args()

    if args.step == "fetch":
        try:
            with update_lock():
                failures = fetch_all(limit=args.limit, refresh=args.refresh)
        except Exception as exc:
            print(f"抓取失败：{exc}", file=sys.stderr)
            return UPDATE_FAILED
        return UPDATE_PARTIAL if any(failures.values()) or args.limit else 0
    if args.step in ("build", "update", "all"):
        try:
            if args.step == "build":
                with update_lock():
                    build_db()
                return 0
            full = args.full if args.step == "update" else args.refresh
            return run_update(full=full, limit=args.limit)
        except UpdateInProgress as exc:
            print(str(exc), file=sys.stderr)
            return UPDATE_FAILED
    if args.step == "verify":
        verify()
    if args.step == "manifest":
        manifest_summary()
    if args.step == "backup":
        backup_db()
        return 0
    if args.step == "restore":
        if restore_local_db_from_cloud():
            print("云端恢复完成。")
            return 0
        print("云端恢复失败（未设置 NEON_DB_URL 或云端不可用）。")
        return 1
    if args.step == "serve":
        if not config.DB_PATH.exists():
            print("本地数据库不存在：先尝试从云端恢复…")
            if restore_local_db_from_cloud():
                print("云端恢复成功。")
            else:
                print("云端恢复失败或未配置 NEON_DB_URL，不自动爬取；")
                print("将在空库状态下启动，可在概览页「导入数据库」或点击「爬取数据」。")
        run_server(port=args.port)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
