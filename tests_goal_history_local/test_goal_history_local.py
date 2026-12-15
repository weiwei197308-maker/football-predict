"""goal_history_local.parse_h2h 容错解析测试。

运行（在主环境根目录）：
    python3 -m unittest discover -s tests_goal_history_local -v
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from goal_history_local import name_score, parse_h2h, resolve_sides  # noqa: E402


def rec(date, home, away, hs, as_, time="07:00", status="Finished"):
    return {
        "match_date": date,
        "match_time": time,
        "match_status": status,
        "match_hometeam_name": home,
        "match_awayteam_name": away,
        "match_hometeam_score": str(hs),
        "match_awayteam_score": str(as_),
    }


def payload(team1, team2, recent1, recent2, direct=None):
    return {"data": {
        "team1Name": team1,
        "team2Name": team2,
        "team1Recent": recent1,
        "team2Recent": recent2,
        "directMatches": direct or [],
    }}


class SuffixToleranceTest(unittest.TestCase):
    """客队名带 FC 后缀：记录里没有 FC 也必须匹配上，且不能被丢条。"""

    def test_fc_suffix_records_are_kept(self):
        p = payload(
            "Adelaide United",
            "Brisbane Roar",
            [rec("2026-12-11", "Adelaide United", "Macarthur FC", 0, 1),
             rec("2026-12-06", "Wellington Phoenix", "Adelaide United", 2, 1)],
            [rec("2026-12-12", "Central Coast Mariners", "Brisbane Roar", 0, 1),
             rec("2026-11-21", "Brisbane Roar", "Sydney FC", 0, 0)],
        )
        out = parse_h2h(p, "Adelaide United FC", "Brisbane Roar FC")
        self.assertTrue(out["available"])
        self.assertEqual(len(out["home_recent"]), 2)
        self.assertEqual(len(out["away_recent"]), 2)
        self.assertEqual(out["home_recent"][0]["score"], "0-1")
        self.assertEqual(out["home_recent"][1]["home_away"], "A")
        self.assertEqual(out["away_recent"][1]["result"], "D")
        self.assertIn("近2场：0胜0平2负", out["home_recent_text"])


class Team1IsAwayTest(unittest.TestCase):
    """team1 是客队：主客归属必须按队名判定，不能按响应顺序。"""

    def test_team1_away_is_not_misattributed(self):
        p = payload(
            "Brisbane Roar FC",   # team1 = 本场客队
            "Adelaide United FC",  # team2 = 本场主队
            [rec("2026-12-12", "Brisbane Roar", "Central Coast Mariners", 1, 0)],
            [rec("2026-12-11", "Adelaide United", "Macarthur FC", 0, 1)],
        )
        out = parse_h2h(p, "Adelaide United FC", "Brisbane Roar FC")
        self.assertEqual(out["home_source_name"], "Adelaide United FC")
        self.assertEqual(out["away_source_name"], "Brisbane Roar FC")
        self.assertEqual([r["opponent"] for r in out["home_recent"]], ["Macarthur FC"])
        self.assertEqual([r["opponent"] for r in out["away_recent"]],
                         ["Central Coast Mariners"])
        # 主队近况里绝不能出现客队的对手
        self.assertNotIn("Central Coast Mariners",
                         [r["opponent"] for r in out["home_recent"]])


class AmbiguousNamesTest(unittest.TestCase):
    """两队名高度相似、主客无法唯一确定：不猜，整体降级。"""

    def test_ambiguous_names_degrade(self):
        p = payload(
            "Barcelona",
            "Barcelona",          # 两个 team 名都能同时匹配主客
            [rec("2026-12-01", "Barcelona", "Sevilla", 2, 0)],
            [rec("2026-12-02", "Barcelona", "Valencia", 1, 1)],
            [rec("2026-11-01", "Barcelona", "Valencia", 3, 0)],
        )
        mapping, reason = resolve_sides("Barcelona", "Barcelona", "Barcelona", "Barcelona B")
        self.assertIsNone(mapping)
        self.assertIn("歧义", reason)

        out = parse_h2h(p, "Barcelona", "Barcelona B")
        self.assertFalse(out["available"])
        self.assertIn("歧义", out["reason"])
        self.assertEqual(out["home_recent_text"], "")
        self.assertEqual(out["away_recent_text"], "")
        self.assertEqual(out["h2h_text"], "")
        self.assertEqual(out["home_recent"], [])


class NoMatchDegradeTest(unittest.TestCase):
    """双方都匹配不上：不猜，降级并记录原因。"""

    def test_no_name_match_degrades(self):
        p = payload(
            "Foo United",
            "Bar City",
            [rec("2026-12-01", "Foo United", "Bar City", 1, 0)],
            [rec("2026-12-02", "Bar City", "Foo United", 0, 2)],
        )
        out = parse_h2h(p, "Juventus FC", "AC Monza")
        self.assertFalse(out["available"])
        self.assertIn("无法匹配", out["reason"])
        self.assertEqual(out["home_recent"], [])
        self.assertEqual(out["away_recent"], [])
        self.assertEqual(out["home_source_name"], "")
        self.assertLess(name_score("Foo United", "Juventus FC"), 0.72)


class StraightAssignmentTest(unittest.TestCase):
    """正常直配：team1=主队、team2=客队时结果与旧契约一致（含 5 场截断）。"""

    def test_straight_order_contract(self):
        home_rows = [rec(f"2026-11-{d:02d}", "Juventus FC", "Inter", 2, 1) for d in range(1, 8)]
        away_rows = [rec(f"2026-10-{d:02d}", "Monza", "Juventus FC", 0, 1) for d in range(1, 4)]
        p = payload("Juventus FC", "Monza", home_rows, away_rows,
                    [rec("2026-09-01", "Juventus FC", "Monza", 1, 1),
                     rec("2026-09-01", "Juventus FC", "Monza", 1, 1)])  # 重复交锋去重
        out = parse_h2h(p, "Juventus FC", "Monza")
        self.assertTrue(out["available"])
        self.assertEqual(len(out["home_recent"]), 5)   # 截断到 5
        self.assertEqual(len(out["away_recent"]), 3)
        self.assertEqual(len(out["h2h"]), 1)           # 同日同比分去重
        self.assertEqual(out["home_recent"][0]["home_away"], "H")
        # 蒙扎在记录里是主场，0-1 负 → 主场、L、0-1
        self.assertEqual(out["away_recent"][0]["home_away"], "H")
        self.assertEqual(out["away_recent"][0]["result"], "L")
        self.assertIn("历史交锋", out["h2h_text"])

    def test_settled_scores_only(self):
        p = payload("Juventus FC", "Monza",
                    [rec("2026-11-01", "Juventus FC", "Inter", None, None)],
                    [])
        out = parse_h2h(p, "Juventus FC", "Monza")
        self.assertEqual(out["home_recent"], [])
        self.assertFalse(out["available"])


if __name__ == "__main__":
    unittest.main()
