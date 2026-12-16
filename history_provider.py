"""历史数据提供层：本地 cache 查询 + goal-api 实时兜底。

数据流：
    history_fetch.py 拉取 /h2h → goal_history_local.parse_h2h 解析
        → 写 output/history_cache_{date}.json
    analyze.main 调用 build_history_for_match(home, away)
        → 先查当日 cache；未命中再按 team_map 实时 /h2h 兜底；
        → 仍失败则返回 available=False（降级路径，绝不抛异常打断分析）。

环境变量（均可缺省）：
    HISTORY_DISABLE=1         完全关闭历史注入（强制 available=False）
    HISTORY_LIVE_FALLBACK=0   关闭实时兜底，只用本地 cache
    HISTORY_CACHE_DIR         cache 目录（默认 output/）
    HISTORY_RAW_DIR           原始响应目录（默认 output/history_raw/）
    HISTORY_TEAM_MAP          中文→goal 队名映射 CSV（默认按下列顺序取第一个存在的：
                              data/team_map.csv → output/team_map_validation/team_map_v2.csv
                              → output/team_map_validation/team_map.csv；
                              全部缺失时按 team_map_missing 降级并在 stderr 告警）
    HISTORY_CSV_PATH          指定赛程 CSV（默认 output/ 下最新 竞彩足球_*.csv）
"""

import csv
import json
import os
import re
import sys

import goal_client
from goal_history_local import parse_h2h

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_OUTPUT_DIR = os.path.join(BASE_DIR, "output")
# 仓库内固化映射表优先，其次是校验产物，最后才是旧的 v1 映射表。
REPO_TEAM_MAP = os.path.join(BASE_DIR, "data", "team_map.csv")
DEFAULT_TEAM_MAP = os.path.join(
    DEFAULT_OUTPUT_DIR, "team_map_validation", "team_map_v2.csv")
FALLBACK_TEAM_MAP = os.path.join(
    DEFAULT_OUTPUT_DIR, "team_map_validation", "team_map.csv")

_WARNED = set()


def _warn_once(key, message):
    """同一类告警只提示一次，避免逐场刷屏。"""
    if key in _WARNED:
        return
    _WARNED.add(key)
    print(f"[history_provider] {message}", file=sys.stderr)


EMPTY_TEXT_KEYS = ("home_recent_text", "away_recent_text", "h2h_text")


def _output_dir():
    return os.environ.get("HISTORY_CACHE_DIR") or DEFAULT_OUTPUT_DIR


def _raw_dir():
    return os.environ.get("HISTORY_RAW_DIR") or os.path.join(
        _output_dir(), "history_raw")


def _team_map_path():
    path = os.environ.get("HISTORY_TEAM_MAP")
    if path:
        return path
    for candidate in (REPO_TEAM_MAP, DEFAULT_TEAM_MAP, FALLBACK_TEAM_MAP):
        if os.path.exists(candidate):
            return candidate
    return None


def find_latest_csv(output_dir=None):
    """与 analyze.find_latest_csv 同口径：取最新 竞彩足球_*.csv（排除 _raw）。"""
    path = os.environ.get("HISTORY_CSV_PATH")
    if path and os.path.exists(path):
        return path
    out = output_dir or _output_dir()
    if not os.path.isdir(out):
        return None
    files = [f for f in os.listdir(out)
             if f.startswith("竞彩足球_") and f.endswith(".csv") and "_raw" not in f]
    if not files:
        return None
    files.sort(reverse=True)
    return os.path.join(out, files[0])


def date_from_csv(csv_path):
    m = re.search(r"(\d{4}-\d{2}-\d{2})", os.path.basename(csv_path))
    return m.group(1) if m else None


def cache_path_for(csv_path, out_dir=None):
    date_str = date_from_csv(csv_path)
    if not date_str:
        return None
    return os.path.join(out_dir or _output_dir(), f"history_cache_{date_str}.json")


def load_team_map(path=None):
    """中文队名 -> {goal_team_id, goal队名, 状态}；文件缺失时告警并返回空表。"""
    path = path or _team_map_path()
    if not path or not os.path.exists(path):
        _warn_once(
            f"team_map_missing:{path or '-'}",
            "队名映射表缺失（依次尝试 data/team_map.csv、"
            "output/team_map_validation/team_map_v2.csv、"
            "output/team_map_validation/team_map.csv），"
            "历史数据将按 team_map_missing 降级为不可用。")
        return {}
    with open(path, encoding="utf-8-sig") as f:
        rows = list(csv.DictReader(f))
    return {r["中文队名"]: {
        "goal_team_id": (r.get("goal_team_id") or "").strip(),
        "goal队名": (r.get("goal队名") or "").strip(),
        "状态": (r.get("状态") or "").strip(),
    } for r in rows if r.get("中文队名")}


def unavailable(reason):
    return {
        "home_recent": [], "away_recent": [], "h2h": [],
        "home_recent_text": "", "away_recent_text": "", "h2h_text": "",
        "available": False, "reason": reason,
    }


def normalize_entry(entry):
    """保证返回 dict 一定带齐 analyze.build_match_prompt_data 需要的键。"""
    if not isinstance(entry, dict):
        return unavailable("cache_entry_invalid")
    out = dict(entry)
    for key in ("home_recent", "away_recent", "h2h"):
        if not isinstance(out.get(key), list):
            out[key] = []
    for key in EMPTY_TEXT_KEYS:
        if not isinstance(out.get(key), str):
            out[key] = ""
    out["available"] = bool(out.get("available")) and any(
        out[k] for k in ("home_recent_text", "away_recent_text", "h2h_text"))
    out.setdefault("reason", "" if out["available"] else "cache_entry_empty")
    return out


def load_cache(csv_path, out_dir=None):
    path = cache_path_for(csv_path, out_dir)
    if not path or not os.path.exists(path):
        return {}
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def build_cache(csv_path=None, out_dir=None, raw_dir=None, refresh=False,
                allow_fetch=True, persist_raw=True, max_requests=None, logger=print):
    """拉取 → 解析 → 写 history_cache_{date}.json（幂等：已有条目直接复用）。

    Returns:
        dict：日期/场次/复用/拉取/降级/错误数/请求数/缓存路径/failures
    """
    csv_path = csv_path or find_latest_csv(out_dir)
    if not csv_path or not os.path.exists(csv_path):
        raise FileNotFoundError("找不到赛程 CSV，无法生成历史缓存")
    date_str = date_from_csv(csv_path)
    out_dir = out_dir or _output_dir()
    raw_dir = raw_dir or _raw_dir()
    cache_path = cache_path_for(csv_path, out_dir)
    if not cache_path:
        raise ValueError(f"赛程文件名缺少日期：{csv_path}")

    with open(csv_path, encoding="utf-8-sig") as f:
        rows = list(csv.DictReader(f))

    existing = {} if refresh else load_cache(csv_path, out_dir)
    team_map = load_team_map()
    cache = {}
    failures = []
    reused = fetched = 0
    requests_before = goal_client.request_count()
    goal_client.reset_stats()

    for row in rows:
        mid = str(row.get("matchId") or "").strip()
        if not mid:
            continue
        home, away = row.get("主队", ""), row.get("客队", "")
        if mid in existing:
            cache[mid] = normalize_entry(existing[mid])
            reused += 1
            continue

        home_info = team_map.get(home) or {}
        away_info = team_map.get(away) or {}
        hid = home_info.get("goal_team_id")
        aid = away_info.get("goal_team_id")
        entry = {"home_team": home, "away_team": away}
        if not hid or not aid:
            entry.update(unavailable(
                f"team_map_missing: home={home!r}({hid or '-'}) away={away!r}({aid or '-'})"))
            entry["source"] = "mapping_missing"
            failures.append({"matchId": mid, "对阵": f"{home} vs {away}",
                             "原因": entry["reason"]})
            cache[mid] = entry
            continue

        if max_requests is not None and goal_client.request_count() - requests_before >= max_requests:
            entry.update(unavailable("request_budget_exhausted"))
            entry["source"] = "budget"
            failures.append({"matchId": mid, "对阵": f"{home} vs {away}",
                             "原因": entry["reason"]})
            cache[mid] = entry
            continue

        raw_path = os.path.join(raw_dir, f"{mid}.json")
        if not allow_fetch and not os.path.exists(raw_path):
            entry.update(unavailable("offline_no_raw"))
            entry["source"] = "offline"
            failures.append({"matchId": mid, "对阵": f"{home} vs {away}",
                             "原因": entry["reason"]})
            cache[mid] = entry
            continue
        try:
            payload = goal_client.fetch_h2h(
                hid, aid, raw_path=raw_path,
                use_raw_cache=True,
                write_raw_cache=persist_raw)
            parsed = parse_h2h(payload, home_info.get("goal队名") or home,
                               away_info.get("goal队名") or away)
            entry.update({k: parsed.get(k) for k in (
                "home_recent", "away_recent", "h2h", *EMPTY_TEXT_KEYS,
                "available", "reason")})
            entry["source"] = "h2h"
            entry["goal_ids"] = {"home": hid, "away": aid}
            fetched += 1
            logger(f"  [history] {mid} {home} vs {away}："
                   f"主{len(entry['home_recent'])}/客{len(entry['away_recent'])}/"
                   f"交锋{len(entry['h2h'])} available={entry['available']}")
        except (goal_client.GoalApiError, ValueError, OSError) as e:
            kind = getattr(e, "kind", "error")
            entry.update(unavailable(f"{kind}: {e}"))
            entry["source"] = "error"
            failures.append({"matchId": mid, "对阵": f"{home} vs {away}",
                             "原因": entry["reason"]})
            logger(f"  [history] {mid} {home} vs {away} 失败：{kind}")
        cache[mid] = normalize_entry(entry)

    os.makedirs(out_dir, exist_ok=True)
    tmp = f"{cache_path}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cache, f, ensure_ascii=False, indent=1)
    os.replace(tmp, cache_path)

    summary = {
        "日期": date_str,
        "场次": len(cache),
        "复用缓存": reused,
        "本次拉取": fetched,
        "降级": sum(1 for e in cache.values() if not e.get("available")),
        "错误": len(failures),
        "请求数": goal_client.request_count() - requests_before,
        "缓存路径": cache_path,
        "failures": failures,
    }
    goal_client.log_summary()
    return summary


# ---------------- analyze 侧：cache 查询 + 实时兜底 ----------------

_STATE = {"csv": None, "lookup": None, "memo": {}}


def reset_state():
    """测试用：清空进程内 lookup 与 memo。"""
    _STATE["csv"] = None
    _STATE["lookup"] = None
    _STATE["memo"] = {}


def _pair_lookup():
    """(主队, 客队) -> cache 条目；只初始化一次。"""
    if _STATE["lookup"] is not None:
        return _STATE["lookup"]
    csv_path = find_latest_csv()
    lookup = {}
    if csv_path and os.path.exists(csv_path):
        cache = load_cache(csv_path)
        with open(csv_path, encoding="utf-8-sig") as f:
            for row in csv.DictReader(f):
                mid = str(row.get("matchId") or "").strip()
                if not mid:
                    continue
                entry = cache.get(mid)
                if isinstance(entry, dict):
                    lookup[(row.get("主队", ""), row.get("客队", ""))] = entry
    _STATE["csv"] = csv_path
    _STATE["lookup"] = lookup
    return lookup


def _live_fetch(home, away):
    """实时兜底：按 team_map 解析 id 后请求 /h2h；任何异常都降级。"""
    if os.environ.get("HISTORY_LIVE_FALLBACK", "1") == "0":
        return None
    team_map = load_team_map()
    home_info = team_map.get(home) or {}
    away_info = team_map.get(away) or {}
    hid = home_info.get("goal_team_id")
    aid = away_info.get("goal_team_id")
    if not hid or not aid:
        return unavailable(f"team_map_missing: home={home!r} away={away!r}")
    raw_path = os.path.join(_raw_dir(), f"live_{hid}_{aid}.json")
    payload = goal_client.fetch_h2h(hid, aid, raw_path=raw_path,
                                    use_raw_cache=True, write_raw_cache=False)
    entry = parse_h2h(payload, home_info.get("goal队名") or home,
                      away_info.get("goal队名") or away)
    entry["source"] = "live"
    return entry


def build_history_for_match(home_cn, away_cn):
    """analyze.build_history_for_match 的替换实现：cache 优先，live 兜底，绝不清空。"""
    if os.environ.get("HISTORY_DISABLE") == "1":
        return unavailable("history_disabled")
    memo_key = (home_cn, away_cn)
    if memo_key in _STATE["memo"]:
        return _STATE["memo"][memo_key]

    try:
        entry = _pair_lookup().get(memo_key)
        if entry is not None:
            result = normalize_entry(entry)
            result["source"] = result.get("source", "cache")
        else:
            result = _live_fetch(home_cn, away_cn) or unavailable("cache_miss")
            result = normalize_entry(result)
    except Exception as e:  # 兜底路径绝不让分析中断
        result = unavailable(f"history_error: {type(e).__name__}")

    _STATE["memo"][memo_key] = result
    return result
