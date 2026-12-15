"""history_provider / history_fetch 行为测试（全部离线，不写生产路径）。

运行（主环境根目录）：
    python3 -m unittest discover -s tests_history_provider -v
"""
import csv
import json
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import goal_client  # noqa: E402
import history_provider  # noqa: E402

MATCH_ID = "9990001"
HOME, AWAY = "主队甲", "客队乙"


def raw_payload(team1="Home FC", team2="Away FC"):
    def rec(date, home, away, hs, as_):
        return {
            "match_date": date, "match_time": "07:00", "match_status": "Finished",
            "match_hometeam_name": home, "match_awayteam_name": away,
            "match_hometeam_score": str(hs), "match_awayteam_score": str(as_),
        }
    return {"data": {
        "team1Name": team1, "team2Name": team2,
        "team1Recent": [rec("2026-12-01", "Home", "X FC", 2, 0),
                        rec("2026-12-05", "Y FC", "Home", 1, 1)],
        "team2Recent": [rec("2026-12-02", "Away", "Z FC", 0, 3)],
        "directMatches": [rec("2026-10-01", "Home", "Away", 1, 1)],
    }}


class ProviderTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="history_provider_test_")
        self.out_dir = os.path.join(self.tmp, "output")
        self.raw_dir = os.path.join(self.out_dir, "history_raw")
        os.makedirs(self.raw_dir, exist_ok=True)
        self.csv_path = os.path.join(self.out_dir, "竞彩足球_2026-12-20.csv")
        with open(self.csv_path, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.DictWriter(f, fieldnames=["编号", "主队", "客队", "matchId"])
            w.writeheader()
            w.writerow({"编号": "周六001", "主队": HOME, "客队": AWAY,
                        "matchId": MATCH_ID})
        self.team_map = os.path.join(self.tmp, "team_map.csv")
        with open(self.team_map, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.DictWriter(f, fieldnames=["中文队名", "goal队名", "goal_team_id", "状态"])
            w.writeheader()
            w.writerow({"中文队名": HOME, "goal队名": "Home FC",
                        "goal_team_id": "h1", "状态": "已确认"})
            w.writerow({"中文队名": AWAY, "goal队名": "Away FC",
                        "goal_team_id": "a1", "状态": "已确认"})
        self.env = mock.patch.dict(os.environ, {
            "HISTORY_CACHE_DIR": self.out_dir,
            "HISTORY_RAW_DIR": self.raw_dir,
            "HISTORY_TEAM_MAP": self.team_map,
            "HISTORY_CSV_PATH": self.csv_path,
            "HISTORY_LIVE_FALLBACK": "0",
        })
        self.env.start()
        history_provider.reset_state()
        goal_client._request_count = 0

    def tearDown(self):
        self.env.stop()
        history_provider.reset_state()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def write_raw(self, mid=MATCH_ID, payload=None):
        with open(os.path.join(self.raw_dir, f"{mid}.json"), "w", encoding="utf-8") as f:
            json.dump(payload or raw_payload(), f, ensure_ascii=False)

    def cache_file(self):
        return os.path.join(self.out_dir, "history_cache_2026-12-20.json")


class BuildCacheTest(ProviderTestBase):
    def test_offline_build_from_raw_and_contract(self):
        self.write_raw()
        s = history_provider.build_cache(self.csv_path, out_dir=self.out_dir,
                                         raw_dir=self.raw_dir, allow_fetch=False,
                                         logger=lambda *a, **k: None)
        self.assertEqual(s["场次"], 1)
        self.assertEqual(s["本次拉取"], 1)
        self.assertEqual(s["请求数"], 0)
        with open(self.cache_file(), encoding="utf-8") as f:
            entry = json.load(f)[MATCH_ID]
        self.assertTrue(entry["available"])
        self.assertIn("近2场", entry["home_recent_text"])
        self.assertIn("历史交锋", entry["h2h_text"])
        for key in ("home_recent", "away_recent", "h2h", "available", "reason"):
            self.assertIn(key, entry)

    def test_rerun_reuses_cache_without_requests(self):
        self.write_raw()
        history_provider.build_cache(self.csv_path, out_dir=self.out_dir,
                                     raw_dir=self.raw_dir, allow_fetch=False,
                                     logger=lambda *a, **k: None)
        s2 = history_provider.build_cache(self.csv_path, out_dir=self.out_dir,
                                          raw_dir=self.raw_dir, allow_fetch=False,
                                          logger=lambda *a, **k: None)
        self.assertEqual(s2["复用缓存"], 1)
        self.assertEqual(s2["本次拉取"], 0)
        self.assertEqual(s2["请求数"], 0)

    def test_mapping_missing_degrades(self):
        with open(self.team_map, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.DictWriter(f, fieldnames=["中文队名", "goal队名", "goal_team_id", "状态"])
            w.writeheader()
        s = history_provider.build_cache(self.csv_path, out_dir=self.out_dir,
                                         raw_dir=self.raw_dir, allow_fetch=False,
                                         logger=lambda *a, **k: None)
        self.assertEqual(s["降级"], 1)
        with open(self.cache_file(), encoding="utf-8") as f:
            entry = json.load(f)[MATCH_ID]
        self.assertFalse(entry["available"])
        self.assertIn("team_map_missing", entry["reason"])

    def test_offline_without_raw_degrades(self):
        s = history_provider.build_cache(self.csv_path, out_dir=self.out_dir,
                                         raw_dir=self.raw_dir, allow_fetch=False,
                                         logger=lambda *a, **k: None)
        self.assertEqual(s["降级"], 1)
        self.assertIn("offline_no_raw", s["failures"][0]["原因"])


class BuildHistoryForMatchTest(ProviderTestBase):
    def test_cache_hit_is_returned(self):
        self.write_raw()
        history_provider.build_cache(self.csv_path, out_dir=self.out_dir,
                                     raw_dir=self.raw_dir, allow_fetch=False,
                                     logger=lambda *a, **k: None)
        history_provider.reset_state()
        entry = history_provider.build_history_for_match(HOME, AWAY)
        self.assertTrue(entry["available"])
        self.assertIn("近2场", entry["home_recent_text"])

    def test_cache_miss_without_live_degrades(self):
        entry = history_provider.build_history_for_match(HOME, AWAY)
        self.assertFalse(entry["available"])
        self.assertEqual(entry["reason"], "cache_miss")
        self.assertEqual(entry["home_recent_text"], "")

    def test_live_fallback_used_on_miss(self):
        live = raw_payload()
        with mock.patch.dict(os.environ, {"HISTORY_LIVE_FALLBACK": "1"}), \
                mock.patch.object(goal_client, "fetch_h2h", return_value=live) as m:
            entry = history_provider.build_history_for_match(HOME, AWAY)
        self.assertTrue(m.called)
        self.assertTrue(entry["available"])
        self.assertEqual(entry["source"], "live")

    def test_live_fallback_error_never_raises(self):
        with mock.patch.dict(os.environ, {"HISTORY_LIVE_FALLBACK": "1"}), \
                mock.patch.object(goal_client, "fetch_h2h",
                                  side_effect=goal_client.GoalApiError("no key", kind="config")):
            entry = history_provider.build_history_for_match(HOME, AWAY)
        self.assertFalse(entry["available"])
        self.assertIn("history_error", entry["reason"])

    def test_disable_switch(self):
        with mock.patch.dict(os.environ, {"HISTORY_DISABLE": "1"}):
            entry = history_provider.build_history_for_match(HOME, AWAY)
        self.assertFalse(entry["available"])
        self.assertEqual(entry["reason"], "history_disabled")


if __name__ == "__main__":
    unittest.main()
