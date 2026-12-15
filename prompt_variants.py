"""提示词变体（影子实验专用）：默认不启用。

- 生产运行不设置 `PROMPT_VARIANT` 时，analyze.py 使用原提示词，本模块不参与；
- 显式设置 `PROMPT_VARIANT=lessons|odds|all`（或由 prompt_shadow.py 手动触发）时才替换文本；
- 本模块只做**文本替换**与 lessons 重新选取，不改任何校验/映射/后处理逻辑。

变体含义：
- lessons：lessons 由“最近 50 条、按类别各取 3 条、全部标高频”改为
  “最近 10 场、按比赛去重、每类最多 2 条、按出现次数标注”。
- odds：1.40–1.50 区间从“历史薄弱区 + 市场为准 + 不得空泛推翻”改为
  “市场可作较强参考，偏离只需 1 条可验证信号，不强制降信心”。
- all：同时启用以上两项。
"""

VARIANT_LESSONS = "lessons"
VARIANT_ODDS = "odds"
VARIANT_ALL = "all"

_VALID = (VARIANT_LESSONS, VARIANT_ODDS, VARIANT_ALL)

# ---- 1.40–1.50 松绑：与 analyze.py 当前文本逐字对应的替换对 ----

_ODDS_SYSTEM_OLD = (
    '  • 赔率 1.4–1.5（临界热门）：⚠️ 本区间是你的历史薄弱区，命中率显著低于市场隐含概率。'
    '市场在此赔率已包含让球数、主客场抵消、战意平衡等多重调节因素，你易误判为"市场有盲点"。'
    '此区间应以"市场为准、仅查市场遗漏"为原则，若认为市场有误，必须列出具体遗漏点'
    '（如：X队轮换7人、Y队客场三连败），并据此降低信心，不得空泛地"独立推翻"。'
)
_ODDS_SYSTEM_NEW = (
    '  • 赔率 1.4–1.5（临界热门）：市场在此赔率已包含让球数、主客场抵消、战意平衡等多重调节，'
    '可作为较强参考。若你认为市场有误，只需列出至少 1 条可验证的具体信号'
    '（如：X队轮换7人、Y队客场三连败），即可独立判断并说明取舍，不要求因此降低信心。'
)

_ODDS_CORE_OLD = (
    '  • 赔率 1.4–1.5：市场已含多重调节，此区间是历史薄弱区。'
    '以"市场为准、仅查市场遗漏"为原则，若认为市场有误，必须列出具体遗漏点并写入 uncertainties，'
    '降低 confidence，不得空泛推翻。'
)
_ODDS_CORE_NEW = (
    '  • 赔率 1.4–1.5：市场已含多重调节，可作较强参考；若认为市场有误，'
    '列出至少 1 条可验证的具体信号并写入 uncertainties，无需强制降低 confidence。'
)

# lessons 变体参数
LESSONS_WINDOW = 10
LESSONS_PER_CATEGORY = 2


def normalize_variant(variant):
    """把环境变量值规范化为受支持的变体名；未知值返回空串（= 不启用）。"""
    v = str(variant or "").strip().lower()
    return v if v in _VALID else ""


def _replace(text, old, new):
    return text.replace(old, new) if old and old in text else text


def apply_text_variant(variant, system_prompt, core_prompt):
    """按变体替换提示词文本；未启用或替换失败时原样返回。"""
    v = normalize_variant(variant)
    if v in (VARIANT_ODDS, VARIANT_ALL):
        system_prompt = _replace(system_prompt, _ODDS_SYSTEM_OLD, _ODDS_SYSTEM_NEW)
        core_prompt = _replace(core_prompt, _ODDS_CORE_OLD, _ODDS_CORE_NEW)
    return system_prompt, core_prompt


def build_lessons_variant(variant, lessons_path, error_categories,
                          window=LESSONS_WINDOW, per_category=LESSONS_PER_CATEGORY):
    """按“最近 N 场 + 每类最多 M 条 + 按比赛去重”重建 lessons 文本。

    返回 None 表示该变体不涉及 lessons（调用方保留原 LESSONS_TEXT）。
    """
    v = normalize_variant(variant)
    if v not in (VARIANT_LESSONS, VARIANT_ALL):
        return None
    try:
        with open(lessons_path, "r", encoding="utf-8") as f:
            lines = [l.strip() for l in f.readlines() if l.strip()]
    except OSError:
        return None
    if not lines:
        return None

    recent = lines[-max(1, int(window)):]
    groups = {}
    for name, keywords in error_categories:
        for line in recent:
            if all(kw in line for kw in keywords):
                bucket = groups.setdefault(name, [])
                if line not in bucket:  # 同一场比赛在同一类别只计一次
                    bucket.append(line)
    if not groups:
        return None

    parts = [
        f"⚠️ 以下是你最近 {len(recent)} 场比赛的复盘教训"
        f"（按比赛去重，每类最多 {per_category} 条），请有选择地参考："
    ]
    for name, entries in sorted(groups.items(), key=lambda x: -len(x[1])):
        count = len(entries)
        tag = "重复出现" if count >= 2 else "个案"
        parts.append(f"\n【近{len(recent)}场中 {count} 场】{name}类错误（{tag}）")
        for e in entries[:max(1, int(per_category))]:
            short = e.replace("[2026-", "[").strip()
            if len(short) > 100:
                short = short[:100] + "..."
            parts.append(f"  - {short}")
    parts.append(
        "\n以上教训只覆盖最近窗口内的比赛；重复出现的类别优先参考，"
        "未重复的只作个案提示，不要据此整体转向保守。")
    return "\n".join(parts)
