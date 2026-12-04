import json
import unittest
from contextlib import ExitStack, closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from src import api, config, db, dbutil, maintain, pairing, webapp
from tests.test_crawl_progress import _fake_http_get_json


class TestUpdateStatus(unittest.TestCase):
    previous_complete = "2026-11-01T10:00:00+0800"

    def setUp(self):
        contexts = ExitStack()
        self.addCleanup(contexts.close)
        root = Path(contexts.enter_context(TemporaryDirectory()))
        contexts.enter_context(patch.multiple(
            config, RAW_DIR=root / "raw", META_DIR=root / "meta",
            MANIFEST_PATH=root / "meta" / "manifest.json", DB_PATH=root / "gundam.db",
        ))
        contexts.enter_context(patch.object(maintain, "BACKUP_DIR", root / "backup"))
        contexts.enter_context(patch.object(api, "http_get_json", side_effect=_fake_http_get_json))
        self.addCleanup(pairing.reset_caches)

    def seed_old_db(self):
        self.assertEqual(maintain.run_update(report=False), maintain.UPDATE_COMPLETE)
        with closing(dbutil.connect_rw(config.DB_PATH)) as conn, conn:
            conn.execute("UPDATE meta SET value=? WHERE key='last_complete_update_at'",
                         (self.previous_complete,))

    def test_complete_records_time_in_db_and_overview(self):
        self.assertEqual(maintain.run_update(report=False), maintain.UPDATE_COMPLETE)
        summary = webapp.api_summary()
        status = summary["update_status"]
        self.assertEqual(status["state"], "complete")
        self.assertTrue(status["finished_at"])
        self.assertEqual(summary["last_complete_update_at"], status["finished_at"])

    def test_failed_item_applies_available_updates_without_advancing_complete_date(self):
        self.seed_old_db()

        def get_json(path, params=None):
            if path == "/unit/1":
                raise RuntimeError("模拟 HTTP 500")
            if path == "/unit/2":
                return {**_fake_http_get_json(path, params), "name": "U2 refreshed"}
            return _fake_http_get_json(path, params)

        with patch.object(api, "http_get_json", side_effect=get_json):
            rc = maintain.run_update(full=True, report=False)
        self.assertEqual(rc, maintain.UPDATE_PARTIAL)
        summary = webapp.api_summary()
        self.assertEqual(summary["last_complete_update_at"], self.previous_complete)
        self.assertEqual(summary["update_status"]["state"], "partial")
        self.assertEqual(summary["update_status"]["failure_count"], 1)
        self.assertEqual(summary["update_status"]["failures"], ["unit/1：模拟 HTTP 500"])
        with closing(dbutil.connect_ro(config.DB_PATH)) as conn:
            names = [row[0] for row in conn.execute("SELECT name FROM unit ORDER BY id")]
        self.assertEqual(names, ["U1", "U2 refreshed", "U3"])

        with patch.object(api, "http_get_json", side_effect=_fake_http_get_json) as retry:
            self.assertEqual(maintain.run_update(report=False), maintain.UPDATE_COMPLETE)
        self.assertIn("/unit/1", [call.args[0] for call in retry.call_args_list])
        self.assertNotEqual(webapp.api_summary()["last_complete_update_at"], self.previous_complete)

    def test_web_crawl_limit_abort_keeps_old_database(self):
        self.seed_old_db()
        old_summary = webapp.api_summary()

        def get_json(path, params=None):
            if path == "/character":
                raise api.RateLimitAbort("HTTP 429 (rate limited)")
            return _fake_http_get_json(path, params)

        with patch.object(api, "http_get_json", side_effect=get_json), \
             patch.object(maintain, "build_db") as build, \
             patch.object(webapp, "_crawl_state", {}):
            webapp._run_crawl_worker([])
            self.assertFalse(webapp.crawl_status()["running"])
            self.assertIn("HTTP 429", webapp.crawl_status()["error"])
        build.assert_not_called()
        summary = webapp.api_summary()
        self.assertEqual(summary["built_at"], old_summary["built_at"])
        self.assertEqual(summary["last_complete_update_at"], self.previous_complete)
        self.assertEqual(summary["update_status"]["state"], "failed")
        manifest = json.loads(config.MANIFEST_PATH.read_text(encoding="utf-8"))
        self.assertIn("HTTP 429", manifest["error"])

    def test_validation_failure_rolls_back_built_database(self):
        self.seed_old_db()

        def build_invalid(on_progress=None):
            db.build_db(on_progress=on_progress)
            with closing(dbutil.connect_rw(config.DB_PATH)) as conn, conn:
                conn.execute("DELETE FROM supporter")

        with patch.object(maintain, "build_db", side_effect=build_invalid):
            rc = maintain.run_update(report=False)
        self.assertEqual(rc, maintain.UPDATE_FAILED)
        summary = webapp.api_summary()
        self.assertEqual(summary["counts"]["supporter"], 1)
        self.assertEqual(summary["last_complete_update_at"], self.previous_complete)
        self.assertIn("支援角色数据为空", summary["update_status"]["message"])

    def test_limited_fetch_is_recorded_as_partial(self):
        self.assertEqual(maintain.run_update(limit=1, report=False), maintain.UPDATE_PARTIAL)
        summary = webapp.api_summary()
        self.assertIsNone(summary["last_complete_update_at"])
        self.assertEqual(summary["update_status"]["state"], "partial")
        self.assertEqual(summary["counts"]["unit"], 1)

    def test_second_update_does_not_touch_status_or_fetch(self):
        with maintain.update_lock(), patch.object(maintain, "fetch_all") as fetch:
            with self.assertRaises(maintain.UpdateInProgress):
                maintain.run_update(report=False)
        fetch.assert_not_called()
        self.assertEqual(maintain.read_update_status(), {})
