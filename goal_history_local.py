"""goal-api /h2h 响应 -> history_cache 契约（主环境容错版）。

与 zucai_all/goal_history.parse_h2h_payload 的差异（仅此两点）：
1. 队名匹配容错：忽略 FC/CF/SC 等后缀、大小写、重音符与标点，再用相似度阈值兜底；
2. 主客归属不依赖 team1/team2 或请求顺序，而是把响应里的队名匹配到本场 home/away。

不猜：队名匹配不唯一（主客得分过于接近）或双方都匹配不上时，
直接 available=False、所有文本留空，并在 reason 中写明原因。

除上述差异外，输出键名与文本格式与 history_cache 完全一致，可直接替换查询函数。
"""

import difflib
import re
import unicodedata
from datetime import datetime, timedelta, timezone

try:
    from football_history import summarize_h2h, summarize_recent
except (ImportError, AttributeError):
    # 测试环境可能把 football_history 换成只有 build_history_for_match 的桩；
    # 此时用同格式的本地实现，保证文本契约不变。
    def summarize_recent(matches):
        if not matches:
            return ""
        results = [m["result"] for m in matches]
        w = results.count("W")
        d = results.count("D")
        l = results.count("L")
        gf = sum(int(m["score"].split("-")[0]) for m in matches)
        ga = sum(int(m["score"].split("-")[1]) for m in matches)
        summary = f"近{len(matches)}场：{w}胜{d}平{l}负，进{gf}球/失{ga}球\n"
        for m in matches:
            ra = "主场" if m["home_away"] == "H" else "客场"
            summary += f"  {m['date']} {ra} vs {m['opponent']} {m['score']} ({m['result']})\n"
        return summary.strip()

    def summarize_h2h(matches):
        if not matches:
            return ""
        summary = f"历史交锋（近{len(matches)}次）：\n"
        for m in matches:
            summary += f"  {m['date']} {m['home']} {m['score']} {m['away']}\n"
        return summary.strip()

# 队名相似度阈值：低于该值视为「不是同一支球队」
MATCH_THRESHOLD = 0.72
# 直配与交叉配的得分差小于该值，视为主客不唯一，直接降级不猜
AMBIGUITY_MARGIN = 0.08
# 单条近况记录里，队名与主/客两侧的最高相似度低于该值则跳过该条
# （goal 与 api-football 的队名缩写差异较大，如 Athletic Club / Ath Bilbao ≈ 0.47）
RECORD_FLOOR = 0.45
# 单条记录里主客两侧得分差小于该值，说明这条记录无法判断主客，跳过
RECORD_MARGIN = 0.10

CST = timezone(timedelta(hours=8))

# 常见俱乐部后缀；用词边界避免误伤队名正文（如 Schalke 不会被 SC 命中）
_SUFFIX_RE = re.compile(
    r"\b(?:fc|cf|afc|sc|ac|club|calcio|cd|ud|fk|sk)\b", re.IGNORECASE)


def normalize_name(name):
    """去重音、去俱乐部后缀、去标点，返回仅含小写字母数字的归一化队名。"""
    s = unicodedata.normalize("NFKD", str(name or ""))
    s = "".join(c for c in s if not unicodedata.combining(c))
    s = _SUFFIX_RE.sub(" ", s.casefold())
    return re.sub(r"[^a-z0-9]+", "", s)


def name_score(a, b):
    """队名相似度：归一化后相等 1.0；包含 0.9；其余用序列相似度。"""
    x, y = normalize_name(a), normalize_name(b)
    if not x or not y:
        return 0.0
    if x == y:
        return 1.0
    shorter, longer = (x, y) if len(x) <= len(y) else (y, x)
    if len(shorter) >= 4 and shorter in longer:
        return 0.9
    return difflib.SequenceMatcher(None, x, y).ratio()


def _scores(match):
    hs = str(match.get("match_hometeam_score") or "").strip()
    as_ = str(match.get("match_awayteam_score") or "").strip()
    if not (hs.isdigit() and as_.isdigit()):
        return None
    return int(hs), int(as_)


def _cst_date(match):
    """RawMatch 的 match_date/match_time 为 UTC，统一转 Asia/Shanghai 展示。"""
    d = str(match.get("match_date") or "")[:10]
    t = str(match.get("match_time") or "00:00")[:5]
    try:
        dt = datetime.fromisoformat(f"{d}T{t}:00").replace(tzinfo=timezone.utc)
        return dt.astimezone(CST).strftime("%Y-%m-%d")
    except ValueError:
        return d


def _recent_from(rows, team_name):
    """把一个 recent 列表转成 history_cache 的记录；主客由队名匹配判定。"""
    out = []
    for m in rows or []:
        sc = _scores(m)
        if sc is None:
            continue
        home_name = str(m.get("match_hometeam_name") or "").strip()
        away_name = str(m.get("match_awayteam_name") or "").strip()
        sh = name_score(team_name, home_name)
        sa = name_score(team_name, away_name)
        if max(sh, sa) < RECORD_FLOOR or abs(sh - sa) < RECORD_MARGIN:
            continue
        is_home = sh > sa
        our, opp = (sc[0], sc[1]) if is_home else (sc[1], sc[0])
        out.append({
            "date": _cst_date(m),
            "opponent": away_name if is_home else home_name,
            "home_away": "H" if is_home else "A",
            "score": f"{our}-{opp}",
            "result": "W" if our > opp else ("L" if our < opp else "D"),
        })
    out.sort(key=lambda x: x["date"], reverse=True)
    return out[:5]


def _direct(h2h_rows):
    records = []
    for m in h2h_rows or []:
        sc = _scores(m)
        if sc is None:
            continue
        records.append({
            "date": _cst_date(m),
            "home": str(m.get("match_hometeam_name") or "").strip(),
            "away": str(m.get("match_awayteam_name") or "").strip(),
            "score": f"{sc[0]}-{sc[1]}",
        })
    records.sort(key=lambda x: x["date"], reverse=True)
    seen, out = set(), []
    for r in records:
        key = (r["date"], r["score"])
        if key in seen:
            continue
        seen.add(key)
        out.append(r)
    return out[:5]


def _empty(reason):
    return {
        "home_recent": [], "away_recent": [], "h2h": [],
        "home_recent_text": "", "away_recent_text": "", "h2h_text": "",
        "available": False,
        "reason": reason,
        "home_source_name": "", "away_source_name": "",
    }


def resolve_sides(team1_name, team2_name, home_goal_name, away_goal_name):
    """把响应里的 team1/team2 映射到本场 home/away。

    返回 (映射, 原因)：映射为 {"home": "team1"/"team2", "away": ...}；
    无法唯一确定时映射为 None，原因说明歧义或全部不匹配。
    """
    s1h = name_score(team1_name, home_goal_name)
    s1a = name_score(team1_name, away_goal_name)
    s2h = name_score(team2_name, home_goal_name)
    s2a = name_score(team2_name, away_goal_name)

    straight = min(s1h, s2a)   # team1=home, team2=away
    swapped = min(s1a, s2h)    # team1=away, team2=home
    best = max(straight, swapped)
    if best < MATCH_THRESHOLD:
        return None, (f"队名均无法匹配：team1={team1_name!r}、team2={team2_name!r} "
                      f"与 {home_goal_name!r}/{away_goal_name!r} 最高相似度 {best:.2f} "
                      f"< {MATCH_THRESHOLD}")
    if abs(straight - swapped) < AMBIGUITY_MARGIN:
        return None, (f"主客匹配歧义：直配 {straight:.2f} 与交叉配 {swapped:.2f} "
                      f"差值 < {AMBIGUITY_MARGIN}，不猜")
    if straight > swapped:
        return {"home": "team1", "away": "team2"}, ""
    return {"home": "team2", "away": "team1"}, ""


def parse_h2h(payload, home_goal_name, away_goal_name):
    """goal-api /h2h 响应 -> history_cache 契约（含 reason 诊断字段）。

    Args:
        payload: goal_get('h2h/{homeTeamId}/{awayTeamId}') 返回的完整响应字典
        home_goal_name / away_goal_name: 本场主客队的 goal 英文名（来自 team_map）

    Returns:
        dict：home_recent/away_recent/h2h + 三个 *_text + available + reason；
        available=False 时所有列表与文本为空，reason 说明原因。
    """
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, dict):
        raise ValueError("goal-api h2h 响应 data 结构异常")
    if not any(k in data for k in ("directMatches", "team1Recent", "team2Recent")):
        raise ValueError("goal-api h2h 响应缺少交锋/近况字段")

    team1_name = str(data.get("team1Name") or "").strip()
    team2_name = str(data.get("team2Name") or "").strip()
    mapping, reason = resolve_sides(team1_name, team2_name,
                                    home_goal_name, away_goal_name)
    if mapping is None:
        return _empty(reason)

    blocks = {
        "team1": (team1_name, data.get("team1Recent") or []),
        "team2": (team2_name, data.get("team2Recent") or []),
    }
    home_name, home_rows = blocks[mapping["home"]]
    away_name, away_rows = blocks[mapping["away"]]

    home_recent = _recent_from(home_rows, home_name)
    away_recent = _recent_from(away_rows, away_name)
    h2h = _direct(data.get("directMatches") or [])

    if not home_recent:
        reason = (reason + "；" if reason else "") + f"主队近况为空（{home_name}）"
    if not away_recent:
        reason = (reason + "；" if reason else "") + f"客队近况为空（{away_name}）"

    return {
        "home_recent": home_recent,
        "away_recent": away_recent,
        "h2h": h2h,
        "home_recent_text": summarize_recent(home_recent),
        "away_recent_text": summarize_recent(away_recent),
        "h2h_text": summarize_h2h(h2h),
        "available": bool(home_recent or away_recent or h2h),
        "reason": reason,
        "home_source_name": home_name,
        "away_source_name": away_name,
    }
