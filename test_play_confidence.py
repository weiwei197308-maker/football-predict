"""分玩法信心指数：模型直接输出让球/总进球/半全场三个玩法独立信心。

覆盖三件事：
1. build_result_row 正确把「分玩法信心」拆成三列落 CSV；
2. 分玩法信心缺失或非 dict 时留空，绝不回退场级信心、绝不伪造；
3. 三个 tracker 在旧分析 CSV 无玩法级信心列时回退场级信心（历史兼容）。
"""
import unittest

import analyze
from update_goals_tracker import build_row as build_goals_row, CSV_HEADER as GOALS_HEADER
from update_half_full_tracker import build_row as build_hafu_row, CSV_HEADER as HAFU_HEADER
from update_sim_tracker import build_row as build_sim_row, CSV_HEADER as SIM_HEADER


class TestBuildResultRowPlayConfidence(unittest.TestCase):
    def _parsed(self, **over):
        p = {
            "胜平负推荐": "主胜", "让球推荐": "让-1主胜",
            "总进球推荐": ["2球", "3球"], "半全场推荐": ["HH", "DH"],
            "比分推荐": ["2:1"], "信心指数": 7,
            "让球次选": "", "净胜球概率分布": None, "让球结果概率": None,
            "概率来源": "", "让球推导版本": "", "半全场来源": "",
        }
        p.update(over)
        return p

    def _md(self):
        return {"对阵": "A vs B", "开赛": "2026-01-01 20:00"}

    def _row(self, parsed, num="周一001"):
        return analyze.build_result_row(
            parsed, self._md(), num, "英超", "-1", "报告", {"available": False})

    def test_split_into_three_columns(self):
        row = self._row(self._parsed(分玩法信心={"让球": 5, "总进球": 8, "半全场": 4}))
        self.assertEqual(row["让球信心指数"], "5")
        self.assertEqual(row["总进球信心指数"], "8")
        self.assertEqual(row["半全场信心指数"], "4")
        self.assertEqual(row["信心指数"], 7)  # 场级信心不受影响

    def test_missing_play_confidence_is_blank(self):
        row = self._row(self._parsed())
        self.assertEqual(row["让球信心指数"], "")
        self.assertEqual(row["总进球信心指数"], "")
        self.assertEqual(row["半全场信心指数"], "")
        self.assertEqual(row["信心指数"], 7)

    def test_non_dict_play_confidence_is_blank(self):
        row = self._row(self._parsed(分玩法信心="不是字典"))
        self.assertEqual(row["让球信心指数"], "")
        self.assertEqual(row["总进球信心指数"], "")
        self.assertEqual(row["半全场信心指数"], "")

    def test_partial_play_confidence(self):
        # 只给部分玩法：缺失的玩法留空，不互相污染
        row = self._row(self._parsed(分玩法信心={"让球": 5}))
        self.assertEqual(row["让球信心指数"], "5")
        self.assertEqual(row["总进球信心指数"], "")
        self.assertEqual(row["半全场信心指数"], "")


class TestTrackerPlayConfidenceFallback(unittest.TestCase):
    """旧分析 CSV 无玩法级信心列时，tracker 回退场级信心（历史兼容）。"""

    NUM = "周一001"

    def test_goals_fallback_to_field_level(self):
        arow = {"编号": self.NUM, "联赛": "英超", "对阵": "A vs B [1]",
                "信心指数": "7", "总进球推荐": "2球 / 3球"}
        row = build_goals_row(arow, [], {}, "01-01")
        self.assertEqual(dict(zip(GOALS_HEADER, row))["信心指数"], "7")

    def test_goals_uses_play_level(self):
        arow = {"编号": self.NUM, "联赛": "英超", "对阵": "A vs B [1]",
                "信心指数": "7", "总进球信心指数": "8", "总进球推荐": "2球 / 3球"}
        row = build_goals_row(arow, [], {}, "01-01")
        self.assertEqual(dict(zip(GOALS_HEADER, row))["信心指数"], "8")

    def test_hafu_fallback_to_field_level(self):
        arow = {"编号": self.NUM, "联赛": "英超", "对阵": "A vs B [1]",
                "信心指数": "7", "半全场推荐": "HH / DH", "胜平负推荐": "主胜"}
        row = build_hafu_row(arow, [], {}, "01-01")
        self.assertEqual(dict(zip(HAFU_HEADER, row))["信心指数"], "7")

    def test_hafu_uses_play_level(self):
        arow = {"编号": self.NUM, "联赛": "英超", "对阵": "A vs B [1]",
                "信心指数": "7", "半全场信心指数": "4", "半全场推荐": "HH / DH",
                "胜平负推荐": "主胜"}
        row = build_hafu_row(arow, [], {}, "01-01")
        self.assertEqual(dict(zip(HAFU_HEADER, row))["信心指数"], "4")

    def test_sim_fallback_to_field_level(self):
        arow = {"编号": self.NUM, "联赛": "英超", "对阵": "A vs B [1]",
                "信心指数": "7", "让球推荐": "让-1主胜", "胜平负推荐": "主胜"}
        row = build_sim_row(arow, [], {}, "01-01")
        rec = dict(zip(SIM_HEADER, row))
        self.assertEqual(rec["信心指数"], "7")        # 胜平负用场级
        self.assertEqual(rec["让球信心指数"], "7")    # 让球缺列回退场级

    def test_sim_uses_play_level_for_handicap(self):
        arow = {"编号": self.NUM, "联赛": "英超", "对阵": "A vs B [1]",
                "信心指数": "7", "让球信心指数": "5",
                "让球推荐": "让-1主胜", "胜平负推荐": "主胜"}
        row = build_sim_row(arow, [], {}, "01-01")
        rec = dict(zip(SIM_HEADER, row))
        self.assertEqual(rec["信心指数"], "7")        # 胜平负仍用场级
        self.assertEqual(rec["让球信心指数"], "5")    # 让球用玩法级


if __name__ == "__main__":
    unittest.main()
