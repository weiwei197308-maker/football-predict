"""让球理由口径标注测试：普通盘只加口径，临界盘加提示，且不改任何推荐字段。"""

import unittest

import analyze

CALIBER = analyze.HANDICAP_CALIBER_NOTE
CRITICAL = analyze.HANDICAP_CRITICAL_NOTE

# 12-19 周六019 的真实五桶：让 -1 → 主胜18% / 平34% / 客胜48%
CRITICAL_PROBS = {"主胜2+": 0.18, "主胜1": 0.34, "平": 0.28, "客胜1": 0.14, "客胜2+": 0.06}
# 让 -1 → 客胜 52%，与 1:2 首选比分同向（非临界）
NORMAL_PROBS = {"主胜2+": 0.18, "主胜1": 0.30, "平": 0.26, "客胜1": 0.18, "客胜2+": 0.08}


def _pred(probs, scores, hc_reason=""):
    return {
        "胜平负推荐": "主胜",
        "总进球推荐": ["2球", "3球", "4球"],
        "半全场推荐": ["HH", "DH", "AH"],
        "比分推荐": scores,
        "净胜球分布": "主胜1",
        "信心指数": 7,
        "分玩法信心": {"总进球": 6, "半全场": 5},
        "_net_goal_probabilities": probs,
        "让球理由": hc_reason,
    }


class TestHandicapNote(unittest.TestCase):
    def test_normal_play_only_caliber_note(self):
        result, _ = analyze.post_process_prediction(
            _pred(NORMAL_PROBS, ["1:2", "0:1"]), "-1", {"主队": "A", "客队": "B"})
        self.assertEqual(result["让球推荐"], "让-1客胜")
        self.assertIn(CALIBER, result["让球理由"])
        self.assertNotIn("临界盘", result["让球理由"])
        self.assertTrue(result["让球理由"].endswith(CALIBER))

    def test_critical_play_adds_critical_note(self):
        result, _ = analyze.post_process_prediction(
            _pred(CRITICAL_PROBS, ["2:1", "1:0"]), "-1", {"主队": "A", "客队": "B"})
        self.assertEqual(result["让球推荐"], "让-1客胜")
        self.assertIn(CALIBER, result["让球理由"])
        self.assertIn(CRITICAL, result["让球理由"])
        lines = result["让球理由"].splitlines()
        self.assertEqual(lines[-2], CALIBER)
        self.assertEqual(lines[-1], CRITICAL)

    def test_repeated_post_process_does_not_duplicate_notes(self):
        result, _ = analyze.post_process_prediction(
            _pred(CRITICAL_PROBS, ["2:1", "1:0"]), "-1", {"主队": "A", "客队": "B"})
        again, _ = analyze.post_process_prediction(result, "-1", {"主队": "A", "客队": "B"})
        self.assertEqual(again["让球理由"].count(CALIBER), 1)
        self.assertEqual(again["让球理由"].count(CRITICAL), 1)
        self.assertEqual(again["让球推荐"], "让-1客胜")

    def test_append_helper_is_idempotent(self):
        text = f"原有理由\n{CALIBER}"
        self.assertEqual(analyze._append_reason_note(text, CALIBER), text)
        self.assertEqual(analyze._append_reason_note("", CALIBER), CALIBER)

    def test_v1_without_probabilities_has_no_note(self):
        pred = _pred(None, ["2:1", "1:0"], hc_reason="[程序校验修正] 原让球理由")
        result, _ = analyze.post_process_prediction(pred, "-1", {"主队": "A", "客队": "B"})
        self.assertEqual(result["让球推导版本"], analyze.HANDICAP_VERSION_V1)
        self.assertNotIn(CALIBER, result["让球理由"])
        self.assertNotIn("临界盘", result["让球理由"])

    def test_invalid_probabilities_have_no_note(self):
        result, _ = analyze.post_process_prediction(
            _pred({"主胜2+": 0.5}, ["2:1", "1:0"]), "-1", {"主队": "A", "客队": "B"})
        self.assertEqual(result["让球推导版本"], analyze.HANDICAP_VERSION_V1)
        self.assertNotIn(CALIBER, result["让球理由"])
        self.assertNotIn("临界盘", result["让球理由"])

    def test_recommendation_fields_unchanged_by_note(self):
        result, _ = analyze.post_process_prediction(
            _pred(CRITICAL_PROBS, ["2:1", "1:0"]), "-1", {"主队": "A", "客队": "B"})
        self.assertEqual(result["让球推荐"], "让-1客胜")
        self.assertEqual(result["让球次选"], "让-1平")
        self.assertEqual(result["分玩法信心"]["让球"], 6)
        self.assertEqual(result["净胜球分布"], "主胜1")
        self.assertEqual(result["净胜球概率分布"], dict(CRITICAL_PROBS))
        probs = result["让球结果概率"]["probabilities"]
        self.assertAlmostEqual(probs["主胜"], 0.18)
        self.assertAlmostEqual(probs["平"], 0.34)
        self.assertAlmostEqual(probs["客胜"], 0.48)
        self.assertEqual(result["信心指数"], 7)
        # 理由正文仍保留原有概率说明，标注只追加在末尾
        self.assertIn("让球结果概率：", result["让球理由"])


if __name__ == "__main__":
    unittest.main()
