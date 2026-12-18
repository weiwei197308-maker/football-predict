"""数据缺失说明确定性兜底测试：只改空值/套话，不覆盖模型的具体说明。"""

import unittest

import analyze


def _match_data(hist=None, home="纽伦堡", away="奥斯纳布吕克"):
    md = {"主队": home, "客队": away}
    if hist is not None:
        md["历史数据"] = hist
    return md


def _pred(**updates):
    pred = {
        "胜平负推荐": "主胜",
        "让球推荐": "让-1主胜",
        "总进球推荐": ["2球", "3球", "4球"],
        "半全场推荐": ["HH", "DH", "AH"],
        "比分推荐": ["2:0", "2:1", "1:0"],
        "净胜球分布": "主胜2+",
        "数据缺失说明": "",
    }
    pred.update(updates)
    return pred


class TestFormatMissingHistory(unittest.TestCase):
    def test_all_history_missing_outputs_both_items(self):
        text = analyze.ensure_history_missing_statement("", _match_data())
        self.assertEqual(text, "缺双方近期战绩与历史交锋数据")

    def test_complete_history_keeps_empty(self):
        hist = {
            "纽伦堡 近期战绩": "近5场：2胜2平1负",
            "奥斯纳布吕克 近期战绩": "近5场：1胜1平3负",
            "历史交锋": "近2次：1胜1平",
        }
        self.assertEqual(analyze.ensure_history_missing_statement("", _match_data(hist)), "")

    def test_single_side_missing_uses_actual_name(self):
        hist = {
            "纽伦堡 近期战绩": "近5场：2胜2平1负",
            "历史交锋": "近2次：1胜1平",
        }
        text = analyze.ensure_history_missing_statement("", _match_data(hist))
        self.assertEqual(text, "缺奥斯纳布吕克近期战绩数据")

    def test_h2h_only_missing(self):
        hist = {
            "纽伦堡 近期战绩": "近5场：2胜2平1负",
            "奥斯纳布吕克 近期战绩": "近5场：1胜1平3负",
        }
        text = analyze.ensure_history_missing_statement("", _match_data(hist))
        self.assertEqual(text, "缺历史交锋数据")


class TestBoilerplateRewrite(unittest.TestCase):
    def test_boilerplate_replaced_and_other_clause_kept(self):
        old = ("未提供双方近期战绩、历史交锋、伤停与阵容信息，"
               "无法验证纽伦堡防守稳定性及奥斯纳布吕克客场韧性，故信心维持中等。")
        new = analyze.ensure_history_missing_statement(old, _match_data())
        self.assertNotIn("未提供", new)
        self.assertTrue(new.startswith("缺双方近期战绩与历史交锋数据"))
        self.assertIn("伤停与阵容信息", new)
        self.assertIn("信心维持中等", new)

    def test_boilerplate_inside_uncertainty_segment(self):
        old = ("核心剧本不确定因素：未提供双方近期战绩与历史交锋数据，"
               "无法验证状态与对赛倾向")
        new = analyze.ensure_history_missing_statement(old, _match_data())
        self.assertEqual(
            new, "核心剧本不确定因素：缺双方近期战绩与历史交锋数据，无法验证状态与对赛倾向")

    def test_boilerplate_removed_when_history_complete(self):
        hist = {
            "纽伦堡 近期战绩": "近5场：2胜2平1负",
            "奥斯纳布吕克 近期战绩": "近5场：1胜1平3负",
            "历史交锋": "近2次：1胜1平",
        }
        new = analyze.ensure_history_missing_statement("未提供双方近期战绩与历史交锋。", _match_data(hist))
        self.assertNotIn("未提供", new)
        self.assertNotIn("缺双方", new)


class TestSpecificStatementNotOverwritten(unittest.TestCase):
    def test_itemized_model_text_is_kept_verbatim(self):
        old = ("缺主队近况数据、客队近况数据、历史交锋数据，无法验证格拉夫夏普近期攻防状态，"
               "对信心指数构成一定制约。")
        self.assertEqual(analyze.ensure_history_missing_statement(old, _match_data()), old)

    def test_unrelated_specific_missing_is_kept(self):
        old = "未提供伤停、轮换与休息天数信息，若拜仁轮换主力可能影响进攻效率。"
        self.assertEqual(analyze.ensure_history_missing_statement(old, _match_data()), old)


class TestPostProcessIntegration(unittest.TestCase):
    def test_empty_statement_is_filled_and_reported(self):
        result, report = analyze.post_process_prediction(
            _pred(), "-1", _match_data())
        self.assertEqual(result["数据缺失说明"], "缺双方近期战绩与历史交锋数据")
        self.assertIn("数据缺失说明", report)

    def test_specific_statement_untouched(self):
        old = "缺主队近况数据、历史交锋数据，无法验证近期攻防状态。"
        result, _ = analyze.post_process_prediction(
            _pred(数据缺失说明=old), "-1", _match_data())
        self.assertEqual(result["数据缺失说明"], old)

    def test_boilerplate_replaced_in_pipeline(self):
        result, _ = analyze.post_process_prediction(
            _pred(数据缺失说明="未提供双方近期战绩与历史交锋，判断以赔率为主。"), "-1", _match_data())
        self.assertNotIn("未提供", result["数据缺失说明"])
        self.assertTrue(result["数据缺失说明"].startswith("缺双方近期战绩与历史交锋数据"))
        self.assertIn("判断以赔率为主", result["数据缺失说明"])


if __name__ == "__main__":
    unittest.main()
