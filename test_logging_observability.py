"""可观测性日志回归测试（离线，不调用真实 API）。

覆盖：
1. goal 请求级日志字段（endpoint/status/耗时/重试序号/429）与批次汇总；
2. 429 计数与 quota 异常；
3. 超时重试计数；
4. LLM 单次用量日志与单场汇总，且日志中不出现密钥或 prompt 正文。
"""
import contextlib
import io
import json
import os
import sys
import unittest
from unittest import mock

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

import goal_client  # noqa: E402
import analyze  # noqa: E402

FAKE_KEY = "sk-" + "A" * 24


class _Resp:
    def __init__(self, payload, status_code=200):
        self._payload = payload
        self.status_code = status_code

    def raise_for_status(self):
        return None

    def json(self):
        return self._payload


class TestGoalRequestLogging(unittest.TestCase):
    def setUp(self):
        goal_client.reset_stats()
        goal_client.MIN_INTERVAL = 0
        goal_client.RETRY_BACKOFF = 0
        self._old_key = os.environ.get("GOAL_API_KEY")
        os.environ["GOAL_API_KEY"] = "verify-goal-key-1234567890"

    def tearDown(self):
        if self._old_key is None:
            os.environ.pop("GOAL_API_KEY", None)
        else:
            os.environ["GOAL_API_KEY"] = self._old_key

    def test_success_log_fields_and_summary(self):
        with mock.patch.object(goal_client.requests, "get",
                               return_value=_Resp({"success": True, "data": {}})):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                goal_client.goal_get("h2h/home/away")
                goal_client.log_summary()
        out = buf.getvalue()
        self.assertIn("[goal] GET /h2h/home/away status=200", out)
        self.assertIn("耗时=", out)
        self.assertIn("第1/3次", out)
        self.assertIn("429=no", out)
        self.assertIn("汇总 请求=1 429=0 超时=0 重试=0", out)
        self.assertNotIn("verify-goal-key", out)
        self.assertNotIn("Authorization", out)
        self.assertEqual(goal_client.stats()["requests"], 1)

    def test_429_counted_and_raises_quota(self):
        with mock.patch.object(goal_client.requests, "get",
                               return_value=_Resp({}, status_code=429)):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                with self.assertRaises(goal_client.GoalApiError) as ctx:
                    goal_client.goal_get("h2h/a/b")
                goal_client.log_summary()
        self.assertEqual(ctx.exception.kind, "quota")
        self.assertIn("status=429", buf.getvalue())
        self.assertIn("429=yes", buf.getvalue())
        self.assertIn("429=1", buf.getvalue())
        self.assertEqual(goal_client.stats()["status_429"], 1)

    def test_timeout_retry_counters(self):
        calls = {"n": 0}

        def side_effect(*args, **kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                raise goal_client.requests.Timeout()
            return _Resp({"success": True, "data": {}})

        with mock.patch.object(goal_client.requests, "get", side_effect=side_effect), \
                mock.patch.object(goal_client.time, "sleep"):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                goal_client.goal_get("h2h/a/b")
                goal_client.log_summary()
        out = buf.getvalue()
        self.assertIn("超时", out)
        self.assertIn("重试=yes", out)
        self.assertIn("退避=0s", out)
        stats = goal_client.stats()
        self.assertEqual(stats["timeouts"], 1)
        self.assertEqual(stats["retries"], 1)
        self.assertEqual(stats["requests"], 2)


class TestLLMUsageLogging(unittest.TestCase):
    def setUp(self):
        analyze.reset_llm_usage()

    def test_call_deepseek_logs_sizes_and_usage(self):
        payload = {
            "choices": [{"message": {"content": '{"胜平负推荐":"主胜"}'}}],
            "usage": {"prompt_tokens": 1234, "completion_tokens": 567, "total_tokens": 1801},
        }
        with mock.patch.object(analyze.requests, "post", return_value=_Resp(payload)):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                text = analyze.call_deepseek({"编号": "T1"}, FAKE_KEY)
        out = buf.getvalue()
        self.assertIn("[llm] 阶段二 ok", out)
        self.assertIn("system=", out)
        self.assertIn("user=", out)
        self.assertIn("lessons=", out)
        self.assertIn("resp=", out)
        self.assertIn("prompt_tokens=1234 completion_tokens=567 total_tokens=1801", out)
        self.assertIn("耗时=", out)
        self.assertNotIn(FAKE_KEY, out)
        self.assertNotIn('"胜平负推荐"', out)  # 不打印响应正文
        self.assertTrue(text.startswith("{"))
        self.assertEqual(analyze.llm_usage()["total_tokens"], 1801)

    def test_missing_usage_falls_back_to_zero(self):
        payload = {"choices": [{"message": {"content": "{}"}}]}
        with mock.patch.object(analyze.requests, "post", return_value=_Resp(payload)):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                analyze.call_deepseek_core_script({"编号": "T1"}, FAKE_KEY)
        self.assertIn("[llm] 阶段一 ok", buf.getvalue())
        self.assertIn("prompt_tokens=0 completion_tokens=0 total_tokens=0", buf.getvalue())

    def test_failure_logs_reason(self):
        with mock.patch.object(analyze.requests, "post",
                               side_effect=analyze.requests.Timeout("boom")):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                text = analyze.call_deepseek({"编号": "T1"}, FAKE_KEY)
        self.assertTrue(text.startswith("__API_ERROR__"))
        out = buf.getvalue()
        self.assertIn("阶段二 失败", out)
        self.assertIn("原因=Timeout", out)
        self.assertEqual(analyze.llm_usage()["failures"], 1)

    def test_match_summary_line(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            analyze._record_llm_call("一", 10, 20, 0, 30, (100, 50, 150), 5)
            analyze._log_match_llm_summary("甲队", "乙队", "成功")
        out = buf.getvalue()
        self.assertIn("[llm] 汇总 甲队 vs 乙队 调用=1", out)
        self.assertIn("total_tokens=150", out)
        self.assertIn("状态=成功", out)


if __name__ == "__main__":
    unittest.main()
