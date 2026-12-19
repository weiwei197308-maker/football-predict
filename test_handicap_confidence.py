"""让球信心回填测试：概率质量映射的分档、边界、降级与字段隔离。"""

import unittest

import analyze

# 12-19 周六003 的真实净胜球五桶概率（让球 -1 → 客胜 52%）
REAL_PROBS = {"主胜2+": 0.18, "主胜1": 0.30, "平": 0.26, "客胜1": 0.18, "客胜2+": 0.08}


def _pred(**updates):
    pred = {
        "胜平负推荐": "客胜",
        "总进球推荐": ["2球", "3球", "4球"],
        "半全场推荐": ["DA", "AA", "DD"],
        "比分推荐": ["1:2", "0:1", "0:2"],
        "净胜球分布": "客胜1",
        "信心指数": 7,
        "分玩法信心": {"总进球": 6, "半全场": 5},
        "_net_goal_probabilities": dict(REAL_PROBS),
    }
    pred.update(updates)
    return pred


class TestMassToConfidence(unittest.TestCase):
    def test_high_mid_low_bands(self):
        self.assertEqual(analyze.map_probability_mass_to_handicap_confidence(0.74), 8)
        self.assertEqual(analyze.map_probability_mass_to_handicap_confidence(0.52), 6)
        self.assertEqual(analyze.map_probability_mass_to_handicap_confidence(0.40), 5)
        self.assertEqual(analyze.map_probability_mass_to_handicap_confidence(0.30), 4)

    def test_band_boundaries_left_closed(self):
        self.assertEqual(analyze.map_probability_mass_to_handicap_confidence(0.65), 8)
        self.assertEqual(analyze.map_probability_mass_to_handicap_confidence(0.6499), 7)
        self.assertEqual(analyze.map_probability_mass_to_handicap_confidence(0.55), 7)
        self.assertEqual(analyze.map_probability_mass_to_handicap_confidence(0.5499), 6)
        self.assertEqual(analyze.map_probability_mass_to_handicap_confidence(0.45), 6)
        self.assertEqual(analyze.map_probability_mass_to_handicap_confidence(0.4499), 5)
        self.assertEqual(analyze.map_probability_mass_to_handicap_confidence(0.35), 5)
        self.assertEqual(analyze.map_probability_mass_to_handicap_confidence(0.3499), 4)

    def test_monotonic_and_in_range(self):
        vals = [analyze.map_probability_mass_to_handicap_confidence(i / 100) for i in range(0, 101)]
        self.assertTrue(all(1 <= v <= 10 for v in vals))
        self.assertEqual(vals, sorted(vals))

    def test_invalid_inputs_return_none(self):
        for bad in (None, "abc", float("nan"), float("inf"), -0.01, 1.01, True):
            self.assertIsNone(analyze.map_probability_mass_to_handicap_confidence(bad))


class TestPostProcessBackfill(unittest.TestCase):
    def test_v2_sets_confidence_and_keeps_other_fields(self):
        pred = _pred()
        result, _ = analyze.post_process_prediction(pred, "-1", {"主队": "A", "客队": "B"})
        self.assertEqual(result["分玩法信心"]["让球"], 6)
        self.assertEqual(result["分玩法信心"]["总进球"], 6)
        self.assertEqual(result["分玩法信心"]["半全场"], 5)
        self.assertEqual(result["让球推荐"], "让-1客胜")
        self.assertEqual(result["让球推导版本"], analyze.HANDICAP_VERSION_V2)
        self.assertEqual(result["净胜球分布"], "客胜1")
        self.assertEqual(result["信心指数"], 7)
        # 原始 dict 不被修改（post_process 深拷贝）
        self.assertNotIn("让球", pred["分玩法信心"])

    def test_high_mass_sets_top_band(self):
        probs = {"主胜2+": 0.74, "主胜1": 0.18, "平": 0.08, "客胜1": 0.0, "客胜2+": 0.0}
        result, _ = analyze.post_process_prediction(
            _pred(_net_goal_probabilities=probs), "-1", {"主队": "A", "客队": "B"})
        self.assertEqual(result["让球推荐"], "让-1主胜")
        self.assertEqual(result["分玩法信心"]["让球"], 8)

    def test_low_mass_sets_floor(self):
        # 近似均势：让球 -1 下 主胜33%/平34%/客胜33%，主推概率质量 0.34 < 0.35
        probs = {"主胜2+": 0.33, "主胜1": 0.34, "平": 0.13, "客胜1": 0.10, "客胜2+": 0.10}
        result, _ = analyze.post_process_prediction(
            _pred(_net_goal_probabilities=probs), "-1", {"主队": "A", "客队": "B"})
        self.assertEqual(result["让球推荐"], "让-1平")
        self.assertEqual(result["分玩法信心"]["让球"], 4)

    def test_missing_probabilities_leaves_empty_and_drops_model_value(self):
        pred = _pred(_net_goal_probabilities=None,
                     分玩法信心={"总进球": 6, "半全场": 5, "让球": 9})
        result, _ = analyze.post_process_prediction(pred, "-1", {"主队": "A", "客队": "B"})
        self.assertEqual(result["让球推导版本"], analyze.HANDICAP_VERSION_V1)
        self.assertNotIn("让球", result.get("分玩法信心", {}))

    def test_invalid_probabilities_leaves_empty(self):
        pred = _pred(_net_goal_probabilities={"主胜2+": 0.5})
        result, _ = analyze.post_process_prediction(pred, "-1", {"主队": "A", "客队": "B"})
        self.assertEqual(result["让球推导版本"], analyze.HANDICAP_VERSION_V1)
        self.assertNotIn("让球", result.get("分玩法信心", {}))

    def test_csv_field_populated_from_played_confidence(self):
        result, _ = analyze.post_process_prediction(
            _pred(), "-1", {"对阵": "A vs B", "开赛": "2026-12-19 20:00"})
        row = analyze.build_result_row(result, {"对阵": "A vs B", "开赛": "2026-12-19 20:00"},
                                       "周六003", "德甲", "-1", "", None)
        self.assertEqual(row["让球信心指数"], "6")


if __name__ == "__main__":
    unittest.main()
