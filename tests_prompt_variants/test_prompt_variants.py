"""提示词改动与变体的回归测试（离线，不调用 LLM）。

覆盖：
1. 生产提示词不再要求模型输出让球推荐/让球理由/分玩法信心.让球；
2. 阶段一 0.42 峰值约束已删除，保留“合计 1 + 最高桶同向”；
3. 模型缺少让球字段时，程序 v2/v1 两条路径都能生成非空让球推荐与理由；
4. prompt_variants 的 odds/lessons 变体只在显式启用时替换文本，默认恒等。
"""
import os
import sys
import tempfile
import unittest

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

import analyze  # noqa: E402
import prompt_variants  # noqa: E402


class TestProductionPromptNoHandicap(unittest.TestCase):
    def test_system_prompt_drops_handicap_output_fields(self):
        for key in ('"让球推荐":', '"让球理由":', '"让球": 6'):
            self.assertNotIn(key, analyze.SYSTEM_PROMPT, msg=key)
        self.assertIn('"分玩法信心": {"总进球": 7, "半全场": 5}', analyze.SYSTEM_PROMPT)

    def test_042_peak_rule_removed(self):
        self.assertNotIn("0.42", analyze.CORE_SCRIPT_PROMPT)
        self.assertNotIn("0.42", analyze.SYSTEM_PROMPT)

    def test_sum_one_and_top_bucket_direction_kept(self):
        self.assertIn("合计为 1.0", analyze.CORE_SCRIPT_PROMPT)
        self.assertIn("最高概率所在的桶必须与 net_goal_interval 赛果方向一致",
                      analyze.CORE_SCRIPT_PROMPT)

    def test_grounded_instruction_no_longer_asks_model_handicap(self):
        self.assertIn("不需要也不得输出让球推荐", analyze.GROUNDED_PLAY_INSTRUCTION)


class TestPostProcessWithoutModelHandicap(unittest.TestCase):
    def _parsed(self, probs="default"):
        p = {
            "胜平负推荐": "主胜", "净胜球分布": "主胜1",
            "比分推荐": ["2:1", "1:0"], "比分理由": "",
            "总进球推荐": ["3球"], "半全场推荐": ["HH"],
        }
        if probs == "default":
            p["_net_goal_probabilities"] = {
                "主胜2+": 0.15, "主胜1": 0.34, "平": 0.26, "客胜1": 0.18, "客胜2+": 0.07}
        return p

    def test_v2_derives_recommendation_and_reason(self):
        result, _ = analyze.post_process_prediction(self._parsed(), "-1")
        self.assertTrue(result["让球推荐"].strip())
        self.assertIn("程序规则推导", result["让球理由"])
        self.assertEqual(result["让球推导版本"], "v2_净胜球分布")

    def test_v1_derives_without_empty_ai_placeholder(self):
        result, _ = analyze.post_process_prediction(self._parsed(probs=None), "-1")
        self.assertTrue(result["让球推荐"].strip())
        self.assertIn("[程序校验修正]", result["让球理由"])
        self.assertNotIn("原 AI 推荐：空", result["让球理由"])

    def test_csv_row_keeps_handicap_fields_non_empty(self):
        parsed, _ = analyze.post_process_prediction(self._parsed(), "-1")
        md = {"对阵": "A vs B", "开赛": "2026-12-15 20:00"}
        row = analyze.build_result_row(parsed, md, "周二001", "澳超", "-1", "报告",
                                       {"available": False})
        self.assertTrue(str(row["让球推荐"]).strip())
        self.assertTrue(str(row["让球理由"]).strip())
        # 让球信心由场级信心兜底（既有 tracker 规则），不在 prompt 中伪造
        self.assertEqual(row["让球信心指数"], "")


class TestPromptVariants(unittest.TestCase):
    SYS = "前文\n" + prompt_variants._ODDS_SYSTEM_OLD + "\n后文"
    CORE = "前文\n" + prompt_variants._ODDS_CORE_OLD + "\n后文"

    def test_default_and_unknown_variant_are_identity(self):
        for v in ("", None, "unknown"):
            s, c = prompt_variants.apply_text_variant(v, self.SYS, self.CORE)
            self.assertEqual(s, self.SYS)
            self.assertEqual(c, self.CORE)
            self.assertIsNone(prompt_variants.build_lessons_variant(v, "/dev/null", []))

    def test_odds_variant_relaxes_without_touching_others(self):
        s, c = prompt_variants.apply_text_variant("odds", self.SYS, self.CORE)
        self.assertNotIn("历史薄弱区", s)
        self.assertNotIn("历史薄弱区", c)
        self.assertNotIn("不得空泛", s)
        self.assertIn("至少 1 条可验证的具体信号", s)
        self.assertIn("无需强制降低 confidence", c)
        self.assertTrue(s.startswith("前文") and s.endswith("后文"))
        self.assertTrue(c.startswith("前文") and c.endswith("后文"))

    def test_lessons_variant_window_dedup_and_cap(self):
        lines = []
        for i in range(8):
            lines.append(f"[2026-12-01] 周一{i:03d} 甲 vs 乙：AI高估了主队进攻。")
        lines.append("[2026-12-13] 周日001 丙 vs 丁：AI高估了主队进攻，低估了客队防守韧性。")
        lines.append("[2026-12-13] 周日001 丙 vs 丁：AI高估了主队进攻，低估了客队防守韧性。")
        lines.append("[2026-12-14] 周一005 戊 vs 己：AI低估了客队防守韧性。")
        with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False, encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
            path = f.name
        try:
            text = prompt_variants.build_lessons_variant(
                "lessons", path, analyze.ERROR_CATEGORIES, window=10, per_category=2)
        finally:
            os.unlink(path)
        self.assertIsNotNone(text)
        self.assertIn("最近 10 场", text)
        self.assertIn("近10场中", text)
        # 同一场比赛在同一类别只计一次：8 场老教训已落在窗口外
        self.assertNotIn("周一000", text)
        # 每类最多 2 条
        self.assertLessEqual(text.count("高估进攻类错误"), 1)
        self.assertLessEqual(text.count("\n  - "), 2 * len(analyze.ERROR_CATEGORIES))


if __name__ == "__main__":
    unittest.main()
