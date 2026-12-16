"""组队「按支援角色分堆组队」后端汇总接口回归测试。"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import src.config as config  # noqa: E402
from src.webapp import (  # noqa: E402
    _bucket_csv,
    _effect_base,
    _support_group_hits_unit,
    api_support_buckets,
)


def _db_ready() -> bool:
    try:
        p = Path(config.DB_PATH)
    except Exception:
        return False
    return p.exists() and p.stat().st_size > 0


class TestSupportBucketHelpers(unittest.TestCase):
    def test_bucket_csv_接受列表和逗号串(self):
        self.assertEqual(_bucket_csv([1, 2, "a"]), "1,2,a")
        self.assertEqual(_bucket_csv(" 3, 4 "), "3, 4")
        self.assertEqual(_bucket_csv(None), "")

    def test_effect_base_去掉等级尾缀(self):
        self.assertEqual(_effect_base("防御力减少（1回合）LV3"), "防御力减少（1回合）")
        self.assertEqual(_effect_base("绝对命中"), "绝对命中")

    def test_支援条件分支匹配_标签和系列(self):
        unit = {"tags": ["高达", "主角"], "series_ids": [10]}
        self.assertTrue(_support_group_hits_unit(unit, []))
        self.assertTrue(_support_group_hits_unit(
            unit, [{"mode": "single", "tags": ["高达"], "series": []}]))
        self.assertTrue(_support_group_hits_unit(
            unit, [{"mode": "single", "tags": [], "series": [{"id": 10}]}]))
        self.assertFalse(_support_group_hits_unit(
            unit, [{"mode": "single", "tags": ["吉翁"], "series": []}]))
        # mode=and 时系列与标签都要求命中
        self.assertTrue(_support_group_hits_unit(
            unit, [{"mode": "and", "tags": ["高达"], "series": [{"id": 10}]}]))
        self.assertFalse(_support_group_hits_unit(
            unit, [{"mode": "and", "tags": ["高达"], "series": [{"id": 99}]}]))

    def test_rarity_where_支持单值与多值(self):
        from src.webapp import _rarity_where

        self.assertEqual(_rarity_where("u.rarity", "5"), ("u.rarity = ?", [5]))
        self.assertEqual(
            _rarity_where("u.rarity", "5,4"), ("u.rarity IN (?,?)", [5, 4])
        )
        self.assertEqual(_rarity_where("u.rarity", ""), ("", []))


@unittest.skipUnless(_db_ready(), "本地库不存在，跳过支援分堆集成校验")
class TestSupportBucketsIntegration(unittest.TestCase):
    def test_汇总含机体类型伤害类型与武器特效(self):
        r = api_support_buckets({"limit": 10, "supporter_ids": []})
        self.assertTrue(r["ok"])
        self.assertEqual(r["total"], len(r["units"]))
        self.assertLessEqual(len(r["units"]), 10)
        self.assertTrue(r["units"])
        self.assertTrue(r["summary"]["roles"])
        self.assertTrue(r["summary"]["damage_types"])
        self.assertTrue(r["summary"]["effects"])
        u = r["units"][0]
        self.assertIn("role_label", u)
        self.assertIn("series_ids", u)
        self.assertIsInstance(u["damage_types"], list)
        self.assertIsInstance(u["effects"], list)
        self.assertIn("top_weapon", u)
        self.assertIn("weapon_id", u["top_weapon"] or {})

    def test_已拥有支援角色分堆返回命中机体(self):
        r = api_support_buckets({
            "limit": 20,
            "supporter_ids": [1001000250],  # 芙劳·宝：坚牢标签
        })
        buckets = [b for b in r["buckets"] if b["id"] == 1001000250]
        if not buckets:
            self.skipTest("本地库缺少该支援角色，跳过")
        bucket = buckets[0]
        self.assertEqual(bucket["count"], len(bucket["unit_ids"]))
        by_id = {int(u["id"]): u for u in r["units"]}
        for uid in bucket["unit_ids"]:
            self.assertIn("坚牢", by_id[uid]["tags"])

    def test_驾驶员词条限定反查机体(self):
        base = api_support_buckets({"limit": 30, "supporter_ids": []})
        got = api_support_buckets({
            "limit": 30,
            "pilot_tags": ["高达驾驶员"],
            "pilot_tag_mode": "any",
            "supporter_ids": [],
        })
        self.assertTrue(got["units"])
        self.assertLess(len(got["units"]), len(base["units"]) or 999)
        for u in got["units"]:
            self.assertTrue(u.get("canonical_pilot"))
            self.assertTrue(u["canonical_pilot"]["name"])

    def test_exclude_移除已占用机体(self):
        base = api_support_buckets({"limit": 10, "supporter_ids": []})
        uid = int(base["units"][0]["id"])
        got = api_support_buckets({
            "limit": 10, "supporter_ids": [], "exclude": [uid],
        })
        self.assertNotIn(uid, [int(u["id"]) for u in got["units"]])

    def test_稀有度多选_只返回指定稀有度(self):
        r = api_support_buckets({
            "limit": 100, "supporter_ids": [], "rarities": [4, 3],
        })
        self.assertTrue(r["units"])
        got = {int(u["rarity"]) for u in r["units"]}
        self.assertTrue(got <= {4, 3})
        self.assertTrue(got & {4, 3})

    def test_summary_含词条分布且计数与机体一致(self):
        r = api_support_buckets({"limit": 20, "supporter_ids": []})
        self.assertTrue(r["units"])
        tags = r["summary"].get("tags")
        self.assertTrue(tags)
        counts = {}
        for u in r["units"]:
            for t in (u.get("tags") or []):
                counts[t] = counts.get(t, 0) + 1
        for item in tags:
            self.assertIn(item["name"], counts)
            self.assertEqual(item["count"], counts[item["name"]])
        self.assertEqual(len(tags), len(counts))


@unittest.skipUnless(_db_ready(), "本地库不存在，跳过支援分堆集成校验")
class TestSupportBucketsHttp(unittest.TestCase):
    """生产 nginx 只放行 GET/HEAD，分堆筛选必须支持 GET + payload。"""

    @classmethod
    def setUpClass(cls):
        import threading
        from http.server import ThreadingHTTPServer
        from src.webapp import Handler

        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(
            target=cls.server.serve_forever, daemon=True
        )
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def test_get_payload_可用(self):
        import json
        import urllib.parse
        import urllib.request

        body = {"limit": 1, "supporter_ids": []}
        url = (
            f"http://127.0.0.1:{self.port}/api/team/support-buckets?payload="
            + urllib.parse.quote(json.dumps(body))
        )
        with urllib.request.urlopen(url, timeout=30) as resp:
            self.assertEqual(resp.status, 200)
            data = json.loads(resp.read().decode("utf-8"))
        self.assertTrue(data["ok"])
        self.assertLessEqual(len(data["units"]), 1)

    def test_get_payload_支持稀有度多选(self):
        import json
        import urllib.parse
        import urllib.request

        body = {"limit": 20, "supporter_ids": [], "rarities": [5]}
        url = (
            f"http://127.0.0.1:{self.port}/api/team/support-buckets?payload="
            + urllib.parse.quote(json.dumps(body))
        )
        with urllib.request.urlopen(url, timeout=30) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        self.assertTrue(data["ok"])
        self.assertTrue(data["units"])
        self.assertTrue(all(int(u["rarity"]) == 5 for u in data["units"]))

    def test_post_仍然可用(self):
        import json
        import urllib.request

        body = json.dumps({"limit": 1, "supporter_ids": []}).encode("utf-8")
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/api/team/support-buckets",
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=30) as resp:
            self.assertEqual(resp.status, 200)
            data = json.loads(resp.read().decode("utf-8"))
        self.assertTrue(data["ok"])


if __name__ == "__main__":
    unittest.main()
