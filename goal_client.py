"""goal-api 取数客户端：鉴权、限速、重试、原始响应落盘。

只负责 HTTP 与落盘，不做任何解析；解析统一由 goal_history_local.parse_h2h 完成。
密钥只从环境变量 GOAL_API_KEY 读取，任何错误信息都不会包含密钥本身。
"""

import json
import os
import time

import requests

BASE_URL = os.environ.get("GOAL_API_BASE", "https://api.goal-api.com/v1").rstrip("/")
HTTP_TIMEOUT = float(os.environ.get("GOAL_HTTP_TIMEOUT", "30"))
HTTP_RETRIES = max(1, int(os.environ.get("GOAL_HTTP_RETRIES", "3")))
RETRY_BACKOFF = float(os.environ.get("GOAL_RETRY_BACKOFF", "2"))
# 两次请求之间的最小间隔（秒）；goal-api 单日无过滤查询很慢，保持限速避免触发限流
MIN_INTERVAL = float(os.environ.get("GOAL_MIN_INTERVAL", "0.35"))

_request_count = 0
_last_call = [0.0]


class GoalApiError(RuntimeError):
    """goal-api 调用/解析失败；kind 区分 config/auth/quota/http/timeout/network/parse。"""

    def __init__(self, message, kind="error"):
        super().__init__(message)
        self.kind = kind


def request_count():
    """本进程已发出的 goal-api 请求数（不含命中本地缓存的调用）。"""
    return _request_count


def get_api_key():
    key = os.environ.get("GOAL_API_KEY", "").strip()
    if not key:
        raise GoalApiError(
            "未设置 GOAL_API_KEY 环境变量：请在 ~/.zshrc 中 export 后重试", kind="config")
    if len(key) < 10 or any(c.isspace() for c in key):
        raise GoalApiError("GOAL_API_KEY 格式异常（过短或含空白字符）", kind="config")
    return key


def _throttle():
    wait = _last_call[0] + MIN_INTERVAL - time.monotonic()
    if wait > 0:
        time.sleep(wait)
    _last_call[0] = time.monotonic()


def goal_get(path, params=None, timeout=None):
    """GET goal-api，返回完整 JSON（含 data）；失败抛 GoalApiError。

    timeout/network 自动退避重试；鉴权、配额、其他 HTTP 错误不重试。
    """
    global _request_count
    key = get_api_key()
    url = f"{BASE_URL}/{path.lstrip('/')}"
    headers = {"Authorization": f"Bearer {key}", "Accept": "application/json"}

    resp = None
    last_error = None
    for attempt in range(HTTP_RETRIES):
        _throttle()
        try:
            resp = requests.get(url, params=params or {}, headers=headers,
                                timeout=timeout or HTTP_TIMEOUT)
            _request_count += 1
            break
        except requests.Timeout:
            _request_count += 1
            last_error = GoalApiError("goal-api 请求超时", kind="timeout")
        except requests.RequestException as e:
            _request_count += 1
            last_error = GoalApiError(f"goal-api 网络错误: {type(e).__name__}", kind="network")
        if attempt < HTTP_RETRIES - 1:
            time.sleep(RETRY_BACKOFF * (attempt + 1))
    if resp is None:
        raise last_error

    if resp.status_code in (401, 403):
        raise GoalApiError("goal-api 鉴权失败（401/403），请检查 GOAL_API_KEY", kind="auth")
    if resp.status_code == 429:
        raise GoalApiError("goal-api 超配额/限流（429）", kind="quota")
    if resp.status_code != 200:
        raise GoalApiError(f"goal-api HTTP {resp.status_code}", kind="http")

    try:
        payload = resp.json()
    except ValueError as e:
        raise GoalApiError("goal-api 返回非 JSON", kind="parse") from e
    if not isinstance(payload, dict) or payload.get("success") is False:
        raise GoalApiError("goal-api 返回 success=false 或结构异常", kind="parse")
    if "data" not in payload:
        raise GoalApiError("goal-api 响应缺少 data 字段", kind="parse")
    return payload


def read_raw(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def write_raw(path, payload):
    """原子写：先写同目录临时文件再 replace，避免中断留下半截 JSON。"""
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False)
    os.replace(tmp, path)


def fetch_h2h(home_team_id, away_team_id, raw_path=None, use_raw_cache=True,
              write_raw_cache=True):
    """拉取 /h2h/{home}/{away}；raw_path 存在时直接复用，避免重复请求。"""
    if not home_team_id or not away_team_id:
        raise GoalApiError("缺少 team id，无法请求 /h2h", kind="mapping")
    if raw_path and use_raw_cache and os.path.exists(raw_path):
        return read_raw(raw_path)
    payload = goal_get(f"h2h/{home_team_id}/{away_team_id}")
    if raw_path and write_raw_cache:
        write_raw(raw_path, payload)
    return payload
