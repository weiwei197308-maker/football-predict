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

# 可观测性：仅统计与打印，不参与限速/重试决策
_STATS = {"requests": 0, "status_429": 0, "timeouts": 0, "retries": 0, "total_ms": 0.0}


def stats():
    """返回本进程 goal-api 请求统计的副本（供日志/验证使用）。"""
    return dict(_STATS)


def reset_stats():
    """清零请求统计（批次开始时调用，不影响 _request_count）。"""
    for key in _STATS:
        _STATS[key] = 0 if key != "total_ms" else 0.0


def _log(message):
    print(f"[goal] {message}")


def log_summary():
    """批次汇总：请求数 / 429 / 超时 / 重试 / 平均耗时。"""
    reqs = _STATS["requests"]
    avg_ms = int(_STATS["total_ms"] / reqs) if reqs else 0
    _log(f"汇总 请求={reqs} 429={_STATS['status_429']} 超时={_STATS['timeouts']} "
         f"重试={_STATS['retries']} 平均耗时={avg_ms}ms")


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
        started = time.monotonic()
        try:
            resp = requests.get(url, params=params or {}, headers=headers,
                                timeout=timeout or HTTP_TIMEOUT)
            elapsed_ms = int((time.monotonic() - started) * 1000)
            _request_count += 1
            _STATS["requests"] += 1
            _STATS["total_ms"] += elapsed_ms
            is_429 = resp.status_code == 429
            if is_429:
                _STATS["status_429"] += 1
            _log(f"GET /{path.lstrip('/')} status={resp.status_code} 耗时={elapsed_ms}ms "
                 f"第{attempt + 1}/{HTTP_RETRIES}次 429={'yes' if is_429 else 'no'}")
            break
        except requests.Timeout:
            elapsed_ms = int((time.monotonic() - started) * 1000)
            _request_count += 1
            _STATS["requests"] += 1
            _STATS["timeouts"] += 1
            _STATS["total_ms"] += elapsed_ms
            last_error = GoalApiError("goal-api 请求超时", kind="timeout")
            backoff = RETRY_BACKOFF * (attempt + 1)
            retrying = attempt < HTTP_RETRIES - 1
            if retrying:
                _STATS["retries"] += 1
            _log(f"GET /{path.lstrip('/')} 超时 耗时={elapsed_ms}ms "
                 f"第{attempt + 1}/{HTTP_RETRIES}次 重试={'yes' if retrying else 'no'} "
                 f"退避={backoff if retrying else 0}s")
        except requests.RequestException as e:
            elapsed_ms = int((time.monotonic() - started) * 1000)
            _request_count += 1
            _STATS["requests"] += 1
            _STATS["total_ms"] += elapsed_ms
            last_error = GoalApiError(f"goal-api 网络错误: {type(e).__name__}", kind="network")
            backoff = RETRY_BACKOFF * (attempt + 1)
            retrying = attempt < HTTP_RETRIES - 1
            if retrying:
                _STATS["retries"] += 1
            _log(f"GET /{path.lstrip('/')} 网络错误={type(e).__name__} 耗时={elapsed_ms}ms "
                 f"第{attempt + 1}/{HTTP_RETRIES}次 重试={'yes' if retrying else 'no'} "
                 f"退避={backoff if retrying else 0}s")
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
