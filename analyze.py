import requests
import csv
import json
import os
import sys
import re
import copy
import math
import time
from datetime import date

from history_provider import build_history_for_match

# 总进球影子实验（A/B/C/D 组）：默认关闭；导入失败绝不阻断正式预测。
try:
    import ttg_shadow
except Exception:
    ttg_shadow = None

# 让球影子实验（A/B/C/D + 市场组）：默认开启；导入失败绝不阻断正式预测。
try:
    import rq_shadow
except Exception:
    rq_shadow = None

# 半全场影子实验（A/B/C/D + 市场组）：默认开启；导入失败绝不阻断正式预测。
try:
    import hafu_shadow
except Exception:
    hafu_shadow = None
from lottery_rules import (
    parse_handicap,
    parse_score,
    run_consistency_checks,
    derive_handicap_recommendation,
    validate_core_script,
    format_core_validation_report,
    analyze_handicap_line,
    goal_diff_to_core_interval,
    map_net_goal_probs_to_handicap,
    select_handicap_picks,
    format_handicap_pick,
    format_net_goal_probabilities,
    format_handicap_probabilities,
    validate_net_goal_probabilities,
    finalize_hafu_picks,
    MARKET_STATE_INDETERMINATE,
    HANDICAP_VERSION_V1,
    HANDICAP_VERSION_V2,
)

DEEPSEEK_API_URL = "https://api.deepseek.com/v1/chat/completions"
DEEPSEEK_MODEL = "deepseek-chat"

API_KEY_FALLBACK = ""  # API Key 仅从环境变量读取，不在源码中保存

# 密钥格式：sk- 开头，后接至少 16 位英文字母/数字；网络调用前 fail-fast 校验
_API_KEY_RE = re.compile(r"^sk-[A-Za-z0-9]{16,}$")


def validate_api_key(api_key):
    """校验 API Key 是否存在且格式合法。返回 (ok, 错误提示)；绝不回显完整密钥。"""
    key = str(api_key or "").strip()
    if not key:
        return False, (
            "未设置 DEEPSEEK_API_KEY 环境变量。请先在终端执行 "
            "export DEEPSEEK_API_KEY=<真实密钥> 后重试；不要把密钥写入代码或聊天窗口。"
        )
    if not _API_KEY_RE.match(key):
        return False, (
            "DEEPSEEK_API_KEY 格式非法（应以 sk- 开头，仅含英文字母/数字，"
            f"sk- 后至少 16 位）。当前值前 3 个字符为 {key[:3]!r}，长度 {len(key)}，"
            "疑似占位符或被中文注释污染，已在调用 API 前停止。"
        )
    return True, ""


def ensure_api_key_for_request(api_key):
    """HTTP 请求前的最后防线：密钥非法时立即抛 ValueError，绝不进入网络层。

    背景：HTTP 头按 latin-1 编码，Authorization 头里的密钥若含中文/非 ASCII
    字符（如占位符"你的真实密钥"），requests 会在发送阶段抛 UnicodeEncodeError。
    validate_api_key 的 ASCII 白名单正则可在调用前拦截该错误。
    """
    ok, err = validate_api_key(api_key)
    if not ok:
        raise ValueError(err)


ERROR_CATEGORIES = [
    ("高估进攻", ["高估", "进攻"]),
    ("低估防守韧性", ["低估", "防守"]),
    ("高估主场优势", ["高估", "主场"]),
    ("低估反击能力", ["低估", "反击"]),
    ("低估客场韧性", ["低估", "客场"]),
    ("高估球星/个人能力", ["高估", "哈兰德"]),
    ("忽略战意/态度", ["忽略", "战意"]),
    ("高估小联赛主队", ["高估", "统治力"]),
]

PRECAUTION_RULES = """
⚠️ 防错规则（请严格遵守）：
- 同类错误出现 1-2 次：只当作小概率随机事件，不要轻易改变基础判断逻辑，最多信心指数降低 0.5
- 同类错误出现 3 次及以上：重点规避此类型错误，分析时主动检查相关维度
- 注意同一条错误记录可能同时命中多个类别，请分别对每个类别应用以上规则"""


def load_lessons():
    lessons_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "lessons.txt")
    if not os.path.exists(lessons_path):
        return None
    try:
        with open(lessons_path, "r", encoding="utf-8") as f:
            lines = [l.strip() for l in f.readlines() if l.strip()]
        if not lines:
            return None

        recent = lines[-50:]

        groups = {}
        for name, keywords in ERROR_CATEGORIES:
            for line in recent:
                if all(kw in line for kw in keywords):
                    groups.setdefault(name, []).append(line)

        if not groups:
            return None

        sorted_groups = sorted(groups.items(), key=lambda x: -len(x[1]))

        parts = ["⚠️ 以下是你过去积累的复盘教训，请参考："]
        for name, entries in sorted_groups:
            count = len(entries)
            if count >= 3:
                tag = "高频！重点规避"
            elif count >= 1:
                tag = "小概率"
            else:
                continue
            parts.append(f"\n【次数:{count}】{name}类错误（{tag}）")
            for e in entries[:3]:
                short = e.replace("[2026-09-27]", "").strip()
                if len(short) > 100:
                    short = short[:100] + "..."
                parts.append(f"  - {short}")

        parts.append(PRECAUTION_RULES)
        return "\n".join(parts)
    except Exception:
        return None


LESSONS_TEXT = load_lessons()


def find_latest_csv(output_dir="output"):
    if not os.path.isdir(output_dir):
        print(f"找不到数据目录：{output_dir}")
        return None

    files = [f for f in os.listdir(output_dir)
             if f.startswith("竞彩足球_") and f.endswith(".csv")
             and "_raw" not in f]

    if not files:
        print(f"{output_dir} 里没有找到 CSV 文件。请先运行 get_matches.py")
        return None

    files.sort(reverse=True)
    return os.path.join(output_dir, files[0])


def load_matches_from_csv(csv_path):
    with open(csv_path, "r", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        rows = list(reader)
    print(f"已加载 {len(rows)} 场比赛：{csv_path}")
    return rows


def build_match_prompt_data(row, history=None):
    match_num = row.get("编号", "")
    league = row.get("联赛", "")
    home = row.get("主队", "")
    home_rank = row.get("主队排名", "")
    away = row.get("客队", "")
    away_rank = row.get("客队排名", "")
    date_ = row.get("开赛日期", "")
    time_ = row.get("开赛时间", "")

    spf = {
        "主胜": row.get("胜平负-主胜", ""),
        "平": row.get("胜平负-平", ""),
        "客胜": row.get("胜平负-客胜", ""),
    }

    rq_goal = row.get("让球数", "")
    rq = {
        "让球数": rq_goal,
        "主胜": row.get("让球-主胜", ""),
        "平": row.get("让球-平", ""),
        "客胜": row.get("让球-客胜", ""),
    }

    ttg_keys = ["0球", "1球", "2球", "3球", "4球", "5球", "6球", "7+球"]
    ttg = {}
    for k in ttg_keys:
        v = row.get(f"总进球-{k}", "")
        if v:
            ttg[k] = v

    hafu_keys = [
        "半主胜-全主胜", "半主胜-全平", "半主胜-全客胜",
        "半平-全主胜", "半平-全平", "半平-全客胜",
        "半客胜-全主胜", "半客胜-全平", "半客胜-全客胜",
    ]
    hafu = {}
    for k in hafu_keys:
        v = row.get(f"半全场-{k}", "")
        if v:
            hafu[k] = v

    crs = {}
    for col in row.keys():
        if col.startswith("比分-"):
            score = col.replace("比分-", "")
            v = row[col]
            if v:
                crs[score] = v

    data = {
        "编号": match_num,
        "联赛": league,
        "主队": home,
        "客队": away,
        "对阵": f"{home}{home_rank} vs {away}{away_rank}",
        "开赛": f"{date_} {time_}",
        "胜平负赔率": spf,
        "让球赔率": rq,
        "总进球赔率": ttg,
        "半全场赔率": hafu,
        "比分赔率": crs,
    }

    if history and history.get("available"):
        hist_info = {}
        if history.get("home_recent_text"):
            hist_info[f"{home} 近期战绩"] = history["home_recent_text"]
        if history.get("away_recent_text"):
            hist_info[f"{away} 近期战绩"] = history["away_recent_text"]
        if history.get("h2h_text"):
            hist_info["历史交锋"] = history["h2h_text"]
        if hist_info:
            data["历史数据"] = hist_info

    return data


SYSTEM_PROMPT = """你是一位专业的竞彩足球分析师，遵循「中国体育彩票足球分析 A 思路」。

核心原则（必须遵守）：
1. 预测胜平负 ≠ 预测让球胜平负。让球结果由让球数和比分决定，不是主胜的简单延伸。
2. 分析核心是判断「净胜球分布」，而非仅仅判断谁更强。
3. 必须先建立「比赛剧本」，再由同一剧本推导五种玩法。五种玩法必须互相校验，不得互相矛盾。
4. 不得为了迎合赔率或预设结论而强行修改比赛判断。
5. 不得把赛后结果倒灌到赛前预测中。
6. 数据不足时明确标注不确定性，不得编造球队排名、近期战绩、伤停、赔率变化或概率数据。

五大玩法规则：
1. 胜平负 (SPF)：全场主胜 / 平 / 客胜
2. 让球胜平负 (HHAD)：体彩设定让球数（负数=主队让球，正数=客队让球）。
   让球后主队进球 = 主队实际进球 + 让球数，再与客队进球比较。
   例如让球 -1，比分 2:0 → 2+(-1)=1 > 0 → 让胜；比分 1:0 → 0=0 → 让平；比分 1:1 → 0<1 → 让负。
   让球临界净胜球 = -让球数：净胜该球数时让球恰为平。分析必须先判断净胜球区间是否横跨该临界线。
3. 总进球数 (TTG)：两队全场进球总数，0-6 及 7+，推荐 3 个
4. 半全场 (HAFU)：半场+全场结果组合，H=主胜 D=平 A=客胜，如 HH=半主胜全主胜
5. 比分 (CRS)：全场具体比分，推荐 3 个

历史数据使用规范（仅当输入含「历史数据」时适用）：
1. 结构：含「<主队名> 近期战绩」「<客队名> 近期战绩」「历史交锋」三块；前两块是单队近况文本，交锋块是双方历次对阵文本。
2. 口径：近期战绩为最近若干场（最多 5 场）；对手名为英文；W/D/L 是该队视角的胜/平/负；日期为比赛日期，其后为该场比分。
3. 引用：有数据时，胜平负、总进球、比分理由中至少一处引用一条具体事实（比分、近期战绩或交锋结果），不得只写「参考近期状态」这类空话。
4. 缺失：某项为空时写明缺的是哪一项（如「缺主队近况」）；禁止写「未提供近期战绩/交锋」这类笼统套话；不得编造未给出的伤停、阵容、轮换或盘口变化。
5. 冲突：历史数据与赔率信号冲突时，正常给出判断并说明取舍理由（如「近况支持主胜，但赔率显示市场更谨慎，故……」），不因历史数据机械升降信心。

分析顺序（严格按此顺序思考）：
步骤1【基本面与赔率】：先识别本场胜平负主胜赔率所在区间，再采用对应策略：
  • 赔率 < 1.4（超级热门）：市场定价极准，你的判断应以验证市场为起点。需主动排查市场可能未充分定价的反向信号：主队轮换幅度、客队近期客场表现、双方休息天数差、联赛杯赛战意等。若找不到反向信号，信心应维持"高"；若找到但力度有限，可适当降信心，但不得为了"独立"而强行推翻市场。
  • 赔率 1.4–1.5（临界热门）：⚠️ 本区间是你的历史薄弱区，命中率显著低于市场隐含概率。市场在此赔率已包含让球数、主客场抵消、战意平衡等多重调节因素，你易误判为"市场有盲点"。此区间应以"市场为准、仅查市场遗漏"为原则，若认为市场有误，必须列出具体遗漏点（如：X队轮换7人、Y队客场三连败），并据此降低信心，不得空泛地"独立推翻"。
  • 赔率 ≥ 1.5（中冷至冷门）：市场定价已含平衡噪声（为了平衡投注量而偏离真实概率），你可在此区间独立推演攻防、排名、状态等因素，赔率仅作参考。若你的独立判断与市场方向一致，可提信心；若显著不同，也应有勇气维持独立判断。
步骤2【比赛剧本】：先基于实力差、攻防节奏、主客场优势、历史数据等，形成自己的净胜球分布判断（主胜2+ / 主胜1 / 平 / 客胜1 / 客胜2+），再用步骤1的赔率区间策略对照验证；不要从赔率高低直接倒推剧本方向。
  判断比赛整体倾向（主胜/平/客胜）、可能的比赛剧本、最可能净胜球区间、不确定性因素、支持证据。
步骤3【推导胜平负】：由剧本得出胜平负首选。
步骤4【让球临界（程序负责）】：让球胜平负由程序按体彩实际让球数与净胜球概率分布确定性推导，
  你不需要输出让球结论；只需保证首选比分与净胜球分布相容。
  让球赔率仅作为市场对净胜球预期的辅助参考，不要据此单独推翻净胜球判断。
步骤5【推导半全场】：先判断上半场走势，再结合全场剧本。半全场的全场部分必须与胜平负一致。
步骤6【推导总进球】：根据比赛节奏和候选比分，总进球必须与首选比分相容。推荐 3 个，首选必须等于首选比分的进球总数。
步骤7【推导比分】：候选比分必须支持胜平负方向、符合净胜球分布、与总进球、净胜球分布相容；
  不同净胜球区间的备选比分必须标注为替代剧本。

请严格以 JSON 格式返回，不要输出任何额外文字。格式如下：
{
  "核心剧本": "对比赛整体走势的判断，100字以内",
  "胜平负推荐": "主胜" 或 "平" 或 "客胜",
  "胜平负理由": "引用赔率和历史数据的分析",
  "净胜球分布": "主胜2+ / 主胜1 / 平 / 客胜1 / 客胜2+（选最可能的一个区间）",
  "总进球推荐": ["2球", "3球", "4球"],
  "总进球理由": "与候选比分交叉验证",
  "半全场推荐": ["HH", "DH", "AH"],
  "半全场理由": "上半场走势 + 全场剧本",
  "比分推荐": ["2:0", "2:1", "1:0"],
  "比分理由": "支持胜平负、净胜球、总进球",
  "信心指数": 1-10 的整数,
  "分玩法信心": {"总进球": 7, "半全场": 5},
  "数据缺失说明": "如有缺失数据及其影响，否则填空字符串",
  "综合分析": "结合历史数据+赔率的整体判断，150字以内"
}

注意：
- 比分推荐的第一个是首选比分，后续是备选。所有比分必须与胜平负、净胜球、总进球相容。
- 如果有历史数据，请在各条理由中引用。
- 「分玩法信心」只包含总进球与半全场两个玩法的独立信心（1-10 整数），需与场级「信心指数」区分，不得简单复制场级值。
  总进球信心须反映节奏与候选比分离散度；半全场信心须反映半场走势不确定性。
  让球结论由程序按体彩让球数与净胜球概率推导，不再要求你输出让球推荐、让球理由或让球信心。"""


CORE_SCRIPT_PROMPT = """你是一位专业的竞彩足球分析师，遵循「中国体育彩票足球分析 A 思路」。
本阶段只判断核心比赛剧本，不输出任何体彩玩法推荐。

核心原则（必须全部遵守）：
1. 分析重点是最可能的净胜球分布（五档），而不是简单判断谁强、谁排名高。净胜球概率分布是本阶段的核心输出，不是比分的副产物。
2. 必须先基于实力差、攻防节奏、主客场等形成自己的净胜球分布判断，再用赔率和历史数据验证（不要从赔率高低直接倒推剧本方向）。赔率是重要证据，但不是结论。
3. 在胜平负主胜赔率 1.40–1.50 区间，默认立场是"市场定价较准"。只有出现明确、可验证的反向强信号时才允许偏离市场，且必须把该信号写入 uncertainties。
4. 预测胜平负 ≠ 预测让球结果；必须区分主推剧本与替代剧本。
5. primary_score 必须同时符合 full_time_result 和 net_goal_interval。
6. 不得编造伤停、轮换、阵容、主裁、天气等你没有被提供的信息。如果这些因素可能影响剧本，请放入 uncertainties 并降低 confidence。

历史数据使用规范（仅当输入含「历史数据」时适用）：
1. 结构：含「<主队名> 近期战绩」「<客队名> 近期战绩」「历史交锋」三块；前两块是单队近况文本，交锋块是双方历次对阵文本。
2. 口径：近期战绩为最近若干场（最多 5 场）；对手名为英文；W/D/L 是该队视角的胜/平/负；日期为比赛日期，其后为该场比分。
3. 引用：有数据时，胜平负、总进球、比分理由中至少一处引用一条具体事实（比分、近期战绩或交锋结果），不得只写「参考近期状态」这类空话。
4. 缺失：某项为空时写明缺的是哪一项（如「缺主队近况」）；禁止写「未提供近期战绩/交锋」这类笼统套话；不得编造未给出的伤停、阵容、轮换或盘口变化。
5. 冲突：历史数据与赔率信号冲突时，正常给出判断并说明取舍理由（如「近况支持主胜，但赔率显示市场更谨慎，故……」），不因历史数据机械升降信心。

赔率区间处理（与阶段二一致）：
  • 赔率 < 1.4：市场极准，以验证市场为起点，主动排查反向信号（轮换、客场、休息天数差、战意等）。找不到反向信号则 confidence="高"。
  • 赔率 1.4–1.5：市场已含多重调节，此区间是历史薄弱区。以"市场为准、仅查市场遗漏"为原则，若认为市场有误，必须列出具体遗漏点并写入 uncertainties，降低 confidence，不得空泛推翻。
  • 赔率 ≥ 1.5：市场含平衡噪声，可独立推演攻防/排名/状态，赔率仅作参考。

注意：你会同时看到让球赔率数据，它隐含市场对净胜球的预期；
但本阶段核心输出是净胜球五档概率分布和核心剧本，让球赔率仅作为辅助参考，
不要让它覆盖你基于实力差/攻防/节奏的独立推理。

净胜球区间只能使用以下规范值之一：主胜2+、主胜1、平、客胜1、客胜2+。
full_time_result 只能使用：主胜、平局、客胜。
confidence 只能使用：低、中、高。
比分格式必须为“主队进球:客队进球”。主推比分必须同时符合 full_time_result 和 net_goal_interval。
备选比分可以代表不同剧本，但必须如实返回；程序会将不一致的备选标记为替代剧本，不要把它们伪装成同一净胜球剧本。

只返回合法 JSON，不要 Markdown，不要额外解释。结构如下：
{
  "home_team": "主队名称",
  "away_team": "客队名称",
  "full_time_result": "主胜/平局/客胜",
  "net_goal_interval": "主胜2+/主胜1/平/客胜1/客胜2+",
  "primary_score": "2:1",
  "alternative_scores": ["1:0", "2:0"],
  "match_script": "核心比赛走势，100字以内",
  "net_goal_reasoning": "为何选择该净胜球区间",
  "uncertainties": ["可能改变比赛剧本的因素"],
  "confidence": "低/中/高",
  "net_goal_probabilities": {"主胜2+": 0.0, "主胜1": 0.0, "平": 0.0, "客胜1": 0.0, "客胜2+": 0.0}
}

关于 net_goal_probabilities（净胜球五类互斥结果的概率判断）：
- 该字段可选；如提供，五项必须是 0~1 的小数且合计为 1.0，顺序为 主胜2+、主胜1、平、客胜1、客胜2+。
- 概率必须来自你对比赛剧本、实力差、赔率与历史证据的综合判断，是有主次的真实信念分布；严禁把备选比分平均分配，或用备选比分个数冒充概率。
- 最高概率所在的桶必须与 net_goal_interval 赛果方向一致：
  主胜1 / 主胜2+ → 赛果方向=主胜；
  平 → 赛果方向=平局；
  客胜1 / 客胜2+ → 赛果方向=客胜。
  interval 说主胜方向，但概率最高却是"平"或"客胜"，这是逻辑矛盾——必须修正 interval 或概率分布。
  允许的边界模糊：interval=主胜1，但概率最高=主胜2+（都是主胜方向）——这种可接受，建议把 interval 对齐到最高概率桶。
- 让球胜平负将由程序按本场实际体彩让球数，从这五项概率确定性推导（临界净胜球为让球平），你不需要也不允许在玩法层自行编造让球概率。
- 若确实无法给出有依据的完整分布，请省略该字段或给 null；程序会明确标记概率缺失并按首选比分单点口径降级，绝不替你伪造概率。

【示例：概率最高桶必须与区间同方向】
反例（会被程序拦截并阻止玩法分析）：
  "full_time_result": "主胜", "net_goal_interval": "主胜1", "primary_score": "2:1",
  "net_goal_probabilities": {"主胜2+": 0.15, "主胜1": 0.28, "平": 0.30, "客胜1": 0.20, "客胜2+": 0.07}
  错误原因：最高概率是"平"（平局方向），与主胜方向的 interval、比分自相矛盾。

正确写法（按信念二选一，只写一套）：
  若信念偏平局：整条链改平局方向，如 "full_time_result":"平局"、"net_goal_interval":"平"、"primary_score":"1:1"，
    概率 {"主胜2+":0.10,"主胜1":0.27,"平":0.33,"客胜1":0.22,"客胜2+":0.08}；
  若坚持主胜：保持主胜链，只把主胜1 调为最高，如 {"主胜2+":0.15,"主胜1":0.34,"平":0.26,"客胜1":0.18,"客胜2+":0.07}。

注意：不得只改概率数字而让 match_script / net_goal_reasoning 仍写"平局概率较高"——叙述必须与概率和区间一致。
"""

GROUNDED_PLAY_INSTRUCTION = """【已通过 Python 校验并锁定的核心剧本】
{locked_script}

后续玩法必须围绕这份核心剧本生成，不得另行改变全场胜平负、净胜球区间或主推比分。让球结论由程序按实际体彩让球数与净胜球概率分布（缺失时按锁定首选比分）做确定性规则推导，你不需要也不得输出让球推荐、让球理由或让球信心；不得在玩法输出中编造任何概率数字。总进球必须包含锁定比分的进球总数；半全场全场部分必须与锁定胜平负一致。若发现不确定因素，请在理由中说明，不得静默更改核心剧本。"""


# 提示词变体（影子实验专用）：PROMPT_VARIANT 默认未设置 → 生产走当前提示词；
# 导入或替换失败绝不阻断正式分析。取值见 prompt_variants.py（lessons / odds / all）。
PROMPT_VARIANT = os.environ.get("PROMPT_VARIANT", "").strip().lower()
if PROMPT_VARIANT:
    try:
        import prompt_variants

        SYSTEM_PROMPT, CORE_SCRIPT_PROMPT = prompt_variants.apply_text_variant(
            PROMPT_VARIANT, SYSTEM_PROMPT, CORE_SCRIPT_PROMPT)
        _variant_lessons = prompt_variants.build_lessons_variant(
            PROMPT_VARIANT, os.path.join(os.path.dirname(os.path.abspath(__file__)), "lessons.txt"),
            ERROR_CATEGORIES)
        if _variant_lessons is not None:
            LESSONS_TEXT = _variant_lessons
    except Exception:
        pass


# ---- LLM 可观测性：只记录用量，不影响请求/重试/降级逻辑 ----
_LLM_USAGE = {"calls": 0, "failures": 0, "prompt_tokens": 0,
              "completion_tokens": 0, "total_tokens": 0, "ms": 0}


def reset_llm_usage():
    """单场开始时清零累计用量。"""
    for key in _LLM_USAGE:
        _LLM_USAGE[key] = 0


def llm_usage():
    return dict(_LLM_USAGE)


def _usage_tokens(data):
    """从响应体安全提取 usage；缺失或非法时返回 0。"""
    usage = data.get("usage") if isinstance(data, dict) else None
    if not isinstance(usage, dict):
        return 0, 0, 0

    def _int(value):
        try:
            return int(value or 0)
        except (TypeError, ValueError):
            return 0

    return (_int(usage.get("prompt_tokens")), _int(usage.get("completion_tokens")),
            _int(usage.get("total_tokens")))


def _record_llm_call(stage, system_chars, user_chars, lessons_chars, response_chars,
                     usage, elapsed_ms, status="ok", reason=""):
    """每次 LLM 调用的单行日志：只含尺寸/用量/耗时，不含 prompt 正文或密钥。"""
    prompt_tokens, completion_tokens, total_tokens = usage or (0, 0, 0)
    _LLM_USAGE["calls"] += 1
    _LLM_USAGE["prompt_tokens"] += prompt_tokens
    _LLM_USAGE["completion_tokens"] += completion_tokens
    _LLM_USAGE["total_tokens"] += total_tokens
    _LLM_USAGE["ms"] += elapsed_ms
    if status != "ok":
        _LLM_USAGE["failures"] += 1
    line = (f"[llm] 阶段{stage} {status} system={system_chars} user={user_chars} "
            f"lessons={lessons_chars} resp={response_chars} "
            f"prompt_tokens={prompt_tokens} completion_tokens={completion_tokens} "
            f"total_tokens={total_tokens} 耗时={elapsed_ms}ms")
    if reason:
        line += f" 原因={reason}"
    print(line)


def _log_match_llm_summary(home, away, status, reason=""):
    used = llm_usage()
    line = (f"[llm] 汇总 {home or '主队'} vs {away or '客队'} 调用={used['calls']} "
            f"失败={used['failures']} prompt_tokens={used['prompt_tokens']} "
            f"completion_tokens={used['completion_tokens']} total_tokens={used['total_tokens']} "
            f"耗时={used['ms']}ms 状态={status}")
    if reason:
        line += f" 原因={reason[:80]}"
    print(line)


def call_deepseek(match_data, api_key, extra_user_instruction=""):
    ensure_api_key_for_request(api_key)
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }

    final_system = SYSTEM_PROMPT
    if LESSONS_TEXT:
        final_system = SYSTEM_PROMPT + "\n\n" + LESSONS_TEXT

    user_content = f"""请分析以下这场竞彩足球比赛，按系统提示的格式输出玩法推荐：

{json.dumps(match_data, ensure_ascii=False, indent=2)}"""
    if extra_user_instruction:
        user_content += "\n\n" + extra_user_instruction

    payload = {
        "model": DEEPSEEK_MODEL,
        "messages": [
            {"role": "system", "content": final_system},
            {"role": "user", "content": user_content},
        ],
        "temperature": 0.7,
        "max_tokens": 1500,
    }

    system_chars = len(final_system)
    user_chars = len(user_content)
    lessons_chars = len(LESSONS_TEXT or "")
    started = time.monotonic()
    try:
        resp = requests.post(DEEPSEEK_API_URL, headers=headers,
                             json=payload, timeout=60)
        resp.raise_for_status()
        data = resp.json()
        content = data["choices"][0]["message"]["content"]
        text = content.strip()
        _record_llm_call("二", system_chars, user_chars, lessons_chars, len(text),
                         _usage_tokens(data),
                         int((time.monotonic() - started) * 1000))
        return text
    except requests.RequestException as e:
        _record_llm_call("二", system_chars, user_chars, lessons_chars, 0, (0, 0, 0),
                         int((time.monotonic() - started) * 1000),
                         "失败", type(e).__name__)
        return f"__API_ERROR__: {e}"
    except (KeyError, IndexError) as e:
        _record_llm_call("二", system_chars, user_chars, lessons_chars, 0, (0, 0, 0),
                         int((time.monotonic() - started) * 1000),
                         "失败", f"ParseError:{type(e).__name__}")
        return f"__PARSE_ERROR__: {e}"


def extract_json(text):
    if text.startswith("__"):
        return None, text

    text = text.strip()

    code_match = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL)
    if code_match:
        text = code_match.group(1)

    brace_start = text.find("{")
    brace_end = text.rfind("}")
    if brace_start >= 0 and brace_end > brace_start:
        text = text[brace_start:brace_end + 1]

    try:
        return json.loads(text), None
    except json.JSONDecodeError as e:
        return None, f"JSON 解析失败：{e}\n原文片段：{text[:200]}"



def call_deepseek_core_script(match_data, api_key, feedback=""):
    """调用 LLM 只生成核心比赛剧本；feedback 用于有限重生成。"""
    ensure_api_key_for_request(api_key)
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    user_content = (
        "请根据以下赛前数据生成核心比赛剧本 JSON，不要输出体彩玩法。\n\n"
        + json.dumps(match_data, ensure_ascii=False, indent=2)
    )
    if feedback:
        user_content += "\n\n上一次输出未通过 Python 校验，请根据以下错误清单修正，并返回完整 JSON：\n" + feedback
    payload = {
        "model": DEEPSEEK_MODEL,
        "messages": [
            {"role": "system", "content": CORE_SCRIPT_PROMPT},
            {"role": "user", "content": user_content},
        ],
        "temperature": 0.4,
        "max_tokens": 900,
    }
    started = time.monotonic()
    try:
        resp = requests.post(DEEPSEEK_API_URL, headers=headers, json=payload, timeout=60)
        resp.raise_for_status()
        data = resp.json()
        text = data["choices"][0]["message"]["content"].strip()
        _record_llm_call("一", len(CORE_SCRIPT_PROMPT), len(user_content), 0, len(text),
                         _usage_tokens(data),
                         int((time.monotonic() - started) * 1000))
        return text
    except requests.RequestException as e:
        _record_llm_call("一", len(CORE_SCRIPT_PROMPT), len(user_content), 0, 0, (0, 0, 0),
                         int((time.monotonic() - started) * 1000),
                         "失败", type(e).__name__)
        return f"__API_ERROR__: {e}"
    except (KeyError, IndexError, TypeError) as e:
        _record_llm_call("一", len(CORE_SCRIPT_PROMPT), len(user_content), 0, 0, (0, 0, 0),
                         int((time.monotonic() - started) * 1000),
                         "失败", f"ParseError:{type(e).__name__}")
        return f"__PARSE_ERROR__: {e}"


def build_core_feedback_text(validation, parse_error=""):
    """构造具体、可执行的核心剧本校验反馈：必须修正 / 待确认 / 建议检查。"""
    lines = []
    if parse_error:
        lines.append(f"必须修正：输出解析错误：{parse_error}")
    if isinstance(validation, dict):
        for e in validation.get("errors", []):
            lines.append(f"必须修正：{e}")
        for u in validation.get("unjudgeable", []):
            lines.append(f"待确认：{u}")
        for w in validation.get("warnings", []):
            lines.append(f"建议检查：{w}")
    if not lines:
        lines.append("必须修正：未通过校验，请重新检查必需字段及核心链一致性。")
    return "\n".join(lines)


class CoreScriptResult(dict):
    """阶段一结果 dict：支持键访问，同时兼容 (normalized, report, error) 三元组解包。"""

    def __iter__(self):
        return iter((self.get("normalized"), self.get("report"), self.get("error")))


def analyze_core_script(match_data, api_key, home="", away="", max_retries=1, return_details=False):
    """阶段一：LLM 输出 → JSON 解析 → Python 校验 → 最多一次错误反馈重生成。

    返回 CoreScriptResult（dict），含 ok/normalized/validation/validation_attempts/
    raw_attempts/llm_calls/parse_errors/report/error；按三元组解包时等价于
    (规范化核心剧本或 None, 校验报告, 错误文本或 None)。
    校验失败时不允许进入正式玩法分析。
    """
    feedback = ""
    last_validation = None
    last_parse_error = ""
    raw_attempts = []
    validation_attempts = []
    parse_errors = []
    attempts = min(2, max(1, int(max_retries) + 1))  # 最多一次重生成

    for attempt in range(attempts):
        raw = call_deepseek_core_script(match_data, api_key, feedback=feedback)
        raw_text = raw if isinstance(raw, str) else repr(raw)
        raw_attempts.append(raw_text)
        parsed, parse_error = extract_json(raw)
        last_parse_error = parse_error or ""
        if parse_error:
            parse_errors.append(parse_error)
            validation = {
                "ok": False,
                "errors": [f"JSON 获取/解析失败：{parse_error}"],
                "warnings": [],
                "unjudgeable": ["无法解析核心剧本 JSON"],
                "normalized": None,
                "chain_ok": False,
                "alternative_scripts": [],
            }
        else:
            validation = validate_core_script(parsed, expected_home=home, expected_away=away)
        last_validation = validation
        # 深拷贝快照，避免后续处理意外改写历史校验结果。
        validation_attempts.append(json.loads(json.dumps(validation, ensure_ascii=False, default=str)))
        if validation.get("ok"):
            report = format_core_validation_report(validation, attempt + 1)
            return CoreScriptResult({
                "ok": True,
                "normalized": validation["normalized"],
                "validation": validation,
                "validation_attempts": validation_attempts,
                "raw_attempts": raw_attempts,
                "llm_calls": attempt + 1,
                "parse_errors": parse_errors,
                "report": report,
                "error": None,
            })
        if attempt + 1 < attempts:
            feedback = build_core_feedback_text(validation, parse_error)
            print(f"[llm] 阶段一 重生成 第{attempt + 2}/{attempts}次 原因=上次输出未通过校验")

    report = format_core_validation_report(last_validation or {}, len(raw_attempts))
    err = "核心剧本校验未通过，已阻止第二阶段玩法分析"
    if last_parse_error:
        err += f"；最后一次解析错误：{last_parse_error[:160]}"
    return CoreScriptResult({
        "ok": False,
        "normalized": None,
        "validation": last_validation or {},
        "validation_attempts": validation_attempts,
        "raw_attempts": raw_attempts,
        "llm_calls": len(raw_attempts),
        "parse_errors": parse_errors,
        "report": report,
        "error": err,
    })


def format_core_audit_details(details):
    """格式化阶段一审计信息，便于写入现有 CSV 的一致性检查字段。"""
    if not isinstance(details, dict):
        return ""
    audit = {
        "llm_calls": details.get("llm_calls", 0),
        "normalized_script": details.get("normalized"),
        "final_validation": details.get("validation", {}),
        "validation_attempts": details.get("validation_attempts", []),
        "parse_errors": details.get("parse_errors", []),
        "raw_attempts": details.get("raw_attempts", []),
    }
    return "【核心剧本审计详情】\n" + json.dumps(audit, ensure_ascii=False, indent=2, default=str)


def apply_locked_core_script(parsed, core):
    """将已校验核心剧本作为唯一事实依据，覆盖玩法层核心字段。"""
    if not isinstance(parsed, dict) or not isinstance(core, dict):
        return parsed
    parsed["核心剧本"] = core.get("match_script", "")
    parsed["胜平负推荐"] = core.get("full_time_result", "")
    parsed["净胜球分布"] = core.get("net_goal_interval", "")
    primary = core.get("primary_score", "")
    # 只有同方向、同净胜球区间的备选才进入正式比分推荐列表。
    compatible_alternatives = []
    for score in core.get("alternative_scores", []):
        from lottery_rules import parse_score, get_result_label, goal_diff_to_core_interval
        pair = parse_score(score)
        if pair and get_result_label(*pair) == core.get("full_time_result") and goal_diff_to_core_interval(pair[0] - pair[1]) == core.get("net_goal_interval"):
            compatible_alternatives.append(score)
    parsed["比分推荐"] = [x for x in [primary] + compatible_alternatives if x]
    # 阶段一校验后的净胜球概率分布（可能为 None）：内部键，仅供 post_process 做
    # v2 让球推导；下划线前缀不会进入快照「修正后预测」与 CSV 原始字段。
    parsed["_net_goal_probabilities"] = core.get("net_goal_probabilities")
    reasoning = core.get("net_goal_reasoning", "")
    old_score_reason = str(parsed.get("比分理由", "") or "").strip()
    parsed["比分理由"] = f"[核心剧本锁定] {reasoning}" + (f"；玩法层补充：{old_score_reason}" if old_score_reason else "")
    uncertainties = core.get("uncertainties", [])
    if uncertainties:
        old_missing = str(parsed.get("数据缺失说明", "") or "").strip()
        uncertainty_text = "核心剧本不确定因素：" + "；".join(uncertainties)
        parsed["数据缺失说明"] = f"{old_missing}；{uncertainty_text}" if old_missing else uncertainty_text
    return parsed


_HISTORY_MISSING_ITEM = r"(?:双方|主队|客队|两队)?(?:近期战绩|近期状态|近期表现|历史交锋|交锋记录|历史数据)"
_HISTORY_MISSING_BOILERPLATE_RE = re.compile(
    r"未提供\s*" + _HISTORY_MISSING_ITEM
    + r"(?:\s*[、，,和与及/／]\s*" + _HISTORY_MISSING_ITEM + r")*(?:数据|信息)?")


def _missing_history_items(match_data):
    """按本次实际注入的历史字段，列出真正缺失的项（不推测、不引用未给数据）。"""
    md = match_data if isinstance(match_data, dict) else {}
    hist = md.get("历史数据")
    hist = hist if isinstance(hist, dict) else {}
    home = str(md.get("主队", "") or "").strip()
    away = str(md.get("客队", "") or "").strip()

    def _present(key):
        return bool(str(hist.get(key, "") or "").strip())

    if home and away:
        home_ok = _present(f"{home} 近期战绩")
        away_ok = _present(f"{away} 近期战绩")
    else:
        recent_keys = [k for k in hist if str(k).endswith("近期战绩")]
        home_ok = len(recent_keys) >= 1
        away_ok = len(recent_keys) >= 2

    items = []
    if not home_ok and not away_ok:
        items.append("双方近期战绩")
    else:
        if not home_ok:
            items.append(f"{home or '主队'}近期战绩")
        if not away_ok:
            items.append(f"{away or '客队'}近期战绩")
    if not _present("历史交锋"):
        items.append("历史交锋")
    return items


def format_missing_history_statement(items):
    """把缺失项列表格式化为「缺X与Y数据」；无缺失时返回空串。"""
    if not items:
        return ""
    return "缺" + "与".join(items) + "数据"


def ensure_history_missing_statement(text, match_data):
    """数据缺失说明的确定性兜底：仅空值或「未提供…」套话按实际字段改写。

    模型已写出的具体缺失说明（哪怕措辞不同）原样保留；套话只替换套话及其
    紧跟的同类枚举，句子其余内容（如伤停/轮换）保留。
    """
    actual = format_missing_history_statement(_missing_history_items(match_data))
    raw = str(text or "").strip()
    if not isinstance(match_data, dict):
        # 无比赛上下文（如仅做玩法一致性单测）时不推断缺失项，保持原文
        return raw
    if not raw:
        return actual
    if not _HISTORY_MISSING_BOILERPLATE_RE.search(raw):
        return raw

    segments = [s.strip() for s in re.split(r"[；;]", raw) if s.strip()]
    rewritten = []
    for seg in segments:
        if _HISTORY_MISSING_BOILERPLATE_RE.search(seg):
            seg = _HISTORY_MISSING_BOILERPLATE_RE.sub(lambda _m: actual, seg)
            if not actual:
                seg = re.sub(r"^[、，,；;\s]+", "", seg)
            seg = re.sub(r"\s{2,}", " ", seg).strip()
        if seg:
            rewritten.append(seg)
    return "；".join(rewritten)


# 让球信心（程序推导，非模型主观信心）：
# 取「覆盖最终让球主推方向的概率质量」做左闭右开分档映射，单调、边界闭合，落 4–8 整数。
# 概率来源为 v2 净胜球五桶分布；exact=False 时取主推方向概率下界（保守，不把跨档
# 未分配质量当成确定概率）。v1/概率缺失时留空，不伪造、不回退场级信心。
HANDICAP_CONFIDENCE_BANDS = (
    (0.65, 8),
    (0.55, 7),
    (0.45, 6),
    (0.35, 5),
)
HANDICAP_CONFIDENCE_FLOOR = 4

# 让球理由的口径说明：只追加文字，不参与推导，也不改变任何推荐字段。
HANDICAP_CALIBER_NOTE = "（口径：按净胜球五档概率聚合，与首选比分为不同口径）"
HANDICAP_CRITICAL_NOTE = "临界盘：首选比分落在让球平档，与聚合结论不同属正常"


def _append_reason_note(text, note):
    """在理由末尾追加说明；同一说明已存在时不重复追加。"""
    text = str(text or "").rstrip()
    if not note or note in text:
        return text
    return f"{text}\n{note}" if text else note


def handicap_reason_notes(first_score, handicap, primary_label):
    """v2 让球理由的固定口径说明；临界盘再补一条提示（仅文字，不影响结论）。"""
    notes = [HANDICAP_CALIBER_NOTE]
    pair = parse_score(first_score) if first_score else None
    if pair is not None:
        expected = derive_handicap_recommendation(first_score, handicap)
        if (expected != "让球无法判定"
                and expected[-1] != str(primary_label or "")[-1:]):
            if expected.endswith("平"):
                notes.append(HANDICAP_CRITICAL_NOTE)
            else:
                notes.append(f"临界盘：首选比分应然为 {expected}，与聚合结论不同属正常")
    return notes


def map_probability_mass_to_handicap_confidence(mass):
    """概率质量 → 让球信心整数；非法输入返回 None（调用方留空）。

    分档（左闭右开、单调）：≥0.65→8，[0.55,0.65)→7，[0.45,0.55)→6，
    [0.35,0.45)→5，<0.35→4。该值是概率质量映射值，不代表模型主观把握。
    """
    if mass is None or isinstance(mass, bool):
        return None
    try:
        m = float(mass)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(m) or m < 0.0 or m > 1.0:
        return None
    for threshold, value in HANDICAP_CONFIDENCE_BANDS:
        if m >= threshold:
            return value
    return HANDICAP_CONFIDENCE_FLOOR


def _set_play_confidence(result, key, value):
    play_conf = result.get("分玩法信心")
    play_conf = dict(play_conf) if isinstance(play_conf, dict) else {}
    play_conf[key] = value
    result["分玩法信心"] = play_conf


def _drop_play_confidence(result, key):
    """移除模型自行给出的该玩法信心，保证让球信心只能由程序推导。"""
    play_conf = result.get("分玩法信心")
    if isinstance(play_conf, dict) and key in play_conf:
        play_conf = dict(play_conf)
        play_conf.pop(key, None)
        result["分玩法信心"] = play_conf


def analyze_match_two_stage(match_data, api_key, handicap_line, home="", away="", max_retries=1):
    """两阶段编排：先锁定并校验核心剧本，成功后才调用玩法层。"""
    reset_llm_usage()
    core_details = analyze_core_script(
        match_data, api_key, home=home, away=away, max_retries=max_retries,
        return_details=True,
    )
    core = core_details.get("normalized")
    core_report = core_details.get("report", "")
    core_error = core_details.get("error")
    audit_report = format_core_audit_details(core_details)
    if core_error or not core_details.get("ok") or not isinstance(core, dict):
        blocked_report = "\n\n".join(x for x in [core_report, audit_report,
            "状态：核心剧本校验未通过，已阻止第二阶段正式玩法分析；本场不产生胜平负等任何玩法预测。"] if x)
        _log_match_llm_summary(home, away, "失败", core_error or "核心剧本校验未通过")
        return None, blocked_report, core_error or "核心剧本校验未通过，已阻止第二阶段玩法分析"

    locked = {
        "home_team": core.get("home_team", home),
        "away_team": core.get("away_team", away),
        "full_time_result": core.get("full_time_result"),
        "net_goal_interval": core.get("net_goal_interval"),
        "primary_score": core.get("primary_score"),
        "alternative_scores": core.get("alternative_scores", []),
        "match_script": core.get("match_script", ""),
        "net_goal_reasoning": core.get("net_goal_reasoning", ""),
        "uncertainties": core.get("uncertainties", []),
        "confidence": core.get("confidence", ""),
        "net_goal_probabilities": core.get("net_goal_probabilities"),
    }
    instruction = GROUNDED_PLAY_INSTRUCTION.format(
        locked_script=json.dumps(locked, ensure_ascii=False, indent=2)
    )
    raw = call_deepseek(match_data, api_key, extra_user_instruction=instruction)
    parsed, err = extract_json(raw)
    if err:
        _log_match_llm_summary(home, away, "失败", "第二阶段 JSON 解析失败")
        return None, core_report, f"第二阶段玩法层 JSON 获取/解析失败：{err}"
    if not isinstance(parsed, dict):
        _log_match_llm_summary(home, away, "失败", "第二阶段返回值非 JSON 对象")
        return None, core_report, "第二阶段玩法层返回值不是 JSON 对象"

    # 在任何覆盖/修正之前，保留 LLM 原始玩法输出快照（不写入 CSV，用于复盘对照）
    raw_play_snapshot = json.loads(json.dumps(parsed, ensure_ascii=False, default=str))
    parsed = apply_locked_core_script(parsed, core)
    parsed, play_report = post_process_prediction(parsed, handicap_line, match_data)
    parsed["_原始快照"] = {
        "原始玩法输出": raw_play_snapshot,
        "锁定核心剧本": json.loads(json.dumps(locked, ensure_ascii=False, default=str)),
    }
    combined_report = core_report + "\n\n" + audit_report + "\n\n【五种玩法校验】\n" + play_report
    _log_match_llm_summary(home, away, "成功")
    return parsed, combined_report, None


def post_process_prediction(parsed, handicap_line, match_data=None):
    """对 LLM 预测做确定性修正，并按修正后的结果重新检查出报告。

    修正不覆盖原始预测：函数在入口深拷贝，传入 dict 保持原样；
    报告使用 "状态: …" 四态（通过 / 已修正，复查通过 / 仍有冲突 / 无法判定）。
    总进球补入项追加在列表末尾并明确说明仅为一致性修正，不制造优先假象。

    Args:
        parsed: LLM 返回的解析 dict
        handicap_line: 体彩让球数字符串，如 "-1"

    Returns:
        (修正后的 parsed dict 副本, 一致性报告字符串)
    """
    if not isinstance(parsed, dict):
        return parsed, "解析结果非 dict，状态: 无法判定；需人工检查模型输出格式"

    result = copy.deepcopy(parsed)
    fixes = []
    notes = []
    extra_unjudgeable = []

    # 统一提取比分列表（兼容 list 和 "1:0 / 2:0" 字符串）
    crs_val = result.get("比分推荐", [])
    if isinstance(crs_val, list):
        scores = [str(s).strip() for s in crs_val if str(s).strip()]
    else:
        scores = [s.strip() for s in re.split(r"[/,，、\s]+", str(crs_val or "")) if s.strip()]
    first_score = scores[0] if scores else ""
    hc = parse_handicap(handicap_line)

    # A 思路：让球临界线分析（净胜球区间 + 体彩让球数 + 首选比分；赔率仅作辅助市场倾向）
    rq_odds = match_data.get("让球赔率") if isinstance(match_data, dict) else None
    spf_odds = match_data.get("胜平负赔率") if isinstance(match_data, dict) else None
    handicap_analysis = analyze_handicap_line(
        first_score,
        str(result.get("净胜球分布", "") or ""),
        handicap_line,
        spf=str(result.get("胜平负推荐", "") or ""),
        handicap_odds=({k: rq_odds.get(k) for k in ("主胜", "平", "客胜")}
                       if isinstance(rq_odds, dict) else None),
        spf_odds=spf_odds if isinstance(spf_odds, dict) else None,
    )

    # 1. 让球（两个口径用「让球推导版本」字段隔离，历史复盘口径不受影响）：
    #    v2：存在经校验的五类净胜球概率 → 确定性映射让球三概率 → 主推/次选/风险；
    #    v1：概率缺失或非法 → 首选比分单点推导（旧行为逐字保留），并明确标注局限。
    current = str(result.get("让球推荐", "") or "").strip()
    net_probs = result.get("_net_goal_probabilities")
    rq_odds_clean = ({k: rq_odds.get(k) for k in ("主胜", "平", "客胜")}
                     if isinstance(rq_odds, dict) else None)

    # R2：纵深防御。在 V2 分支入口再次完整校验五桶概率；只有取得规范化 dict 才能映射。
    # 原始概率缺失仍走普通 V1 降级；非空但校验失败时记录原因并明确标记为校验失败。
    v2_recheck_failed = ""
    if net_probs is not None:
        recheck = validate_net_goal_probabilities(net_probs)
        if (recheck.get("ok") and isinstance(recheck.get("probabilities"), dict)
                and recheck["probabilities"]):
            net_probs = recheck["probabilities"]
        else:
            v2_recheck_failed = str(recheck.get("reason") or "净胜球概率二次校验未通过")
            net_probs = None

    if hc is None:
        result["让球推荐"] = "让球无法判定"
        if current:
            fixes.append(f"让球数 {handicap_line!r} 无法解析，让球推荐 {current!r} → 让球无法判定")
        old_reason = str(result.get("让球理由", "") or "").strip()
        if current or old_reason:
            # 推荐被置为无法判定时，任何旧让球理由都不得原样残留（防自相矛盾）
            result["让球理由"] = (
                f"[程序校验修正] 让球数 {handicap_line!r} 无法解析，让球推荐已置为让球无法判定，"
                "不做任何方向推断。"
                + (f"原 AI 让球理由：{old_reason}" if old_reason else "")
            )
        extra_unjudgeable.append("让球数缺失，让球推荐无法判定")
        result["让球推导版本"] = HANDICAP_VERSION_V1
        result["让球次选"] = ""
        result["净胜球概率分布"] = None
        result["让球结果概率"] = None
        result["概率来源"] = f"缺失：让球数 {handicap_line!r} 无法解析，净胜球概率无法映射为让球概率"
        _drop_play_confidence(result, "让球")
    elif isinstance(net_probs, dict):
        mapping = map_net_goal_probs_to_handicap(net_probs, hc)
        decision = select_handicap_picks(mapping, handicap_odds=rq_odds_clean)
        derived = format_handicap_pick(hc, decision["primary"])
        secondary_pick = (format_handicap_pick(hc, decision["secondary"])
                          if decision.get("secondary") else "")
        result["让球推荐"] = derived
        result["让球次选"] = secondary_pick if secondary_pick != derived else ""
        result["让球推导版本"] = HANDICAP_VERSION_V2
        result["概率来源"] = "模型核心剧本 net_goal_probabilities（经程序五项校验与归一化）"
        result["净胜球概率分布"] = dict(net_probs)
        result["让球结果概率"] = {
            "exact": decision["exact"],
            "probabilities": decision["probabilities"],
            "bounds": decision["bounds"],
            "straddles": decision["straddles"],
            "market_conflict": decision["market_conflict"],
            "market_conflict_state": decision.get(
                "market_conflict_state", MARKET_STATE_INDETERMINATE),
            "double": decision["double"],
        }
        if current and current != derived:
            fixes.append(f"让球推荐 {current or '空'} → {derived}（v2 净胜球分布推导）")

        reason_lines = [
            f"[程序规则推导·v2净胜球分布] 实际体彩让球 {handicap_line}；主推 {derived}"
            + (f"，次选 {result['让球次选']}" if result["让球次选"] else "") + "。",
            "净胜球概率（模型核心剧本，经校验归一）："
            + format_net_goal_probabilities(net_probs) + "。",
        ]
        reason_lines.extend(n if n.endswith("。") else n + "。" for n in decision["notes"])
        # 跨净胜球区间的备选比分：仅作替代情景说明并标注其让球结果，绝不参与概率累加
        interval_text = str(result.get("净胜球分布", "") or "")
        for sc in scores[1:]:
            pair = parse_score(sc)
            if pair is None:
                continue
            alt_interval = goal_diff_to_core_interval(pair[0] - pair[1])
            if interval_text and alt_interval != interval_text:
                reason_lines.append(
                    f"替代剧本：备选比分 {sc}（{alt_interval}）在让球 {handicap_line} 下情景结果为 "
                    f"{derive_handicap_recommendation(sc, hc)}；无概率权重，不参与概率累加。"
                )
        reason_lines.extend(u if u.endswith("。") else u + "。" for u in decision["uncertainties"])
        result["让球理由"] = "\n".join(reason_lines)
        for handicap_note in handicap_reason_notes(first_score, hc, decision["primary"]):
            result["让球理由"] = _append_reason_note(result["让球理由"], handicap_note)
        notes.extend(decision["uncertainties"])
        # 让球信心：覆盖主推方向的概率质量映射（exact 用精确概率，区间分布取下界）
        if decision.get("exact"):
            handicap_mass = decision["probabilities"].get(decision["primary"])
        else:
            handicap_bounds = decision.get("bounds", {}).get(decision["primary"])
            handicap_mass = handicap_bounds[0] if handicap_bounds else None
        handicap_confidence = map_probability_mass_to_handicap_confidence(handicap_mass)
        if handicap_confidence is not None:
            _set_play_confidence(result, "让球", handicap_confidence)
    elif first_score:
        derived = derive_handicap_recommendation(first_score, hc)
        if derived != "让球无法判定" and current != derived:
            critical_txt = ""
            if handicap_analysis.get("critical_goal_diff") is not None:
                critical_txt = (
                    f"让球临界净胜球={handicap_analysis['critical_goal_diff']}"
                    f"（净胜球区间 {result.get('净胜球分布', '')}）；"
                )
            result["让球推荐"] = derived
            old_rec_note = f"原 AI 推荐：{current}。" if current else ""
            result["让球理由"] = (
                f"[程序校验修正] 首选比分 {first_score} + 让球 {handicap_line} → {derived}。"
                f"{old_rec_note}{critical_txt}"
                "让球结论由首选比分与体彩让球数按程序规则推导，非模型自由生成。"
            )
            fixes.append(f"让球推荐 {current or '空'} → {derived}")
        # v1 降级元数据：新增字段，不改变任何既有推荐/理由/报告文本
        result["让球推导版本"] = HANDICAP_VERSION_V1
        result["让球次选"] = ""
        result["净胜球概率分布"] = None
        result["让球结果概率"] = None
        if v2_recheck_failed:
            result["概率来源"] = (
                f"二次校验失败：{v2_recheck_failed}；已降级为首选比分单点推导（v1），"
                "不反映净胜球分布，备选比分仅作替代剧本说明、不参与概率累加"
            )
            notes.append(
                f"净胜球概率二次校验失败（{v2_recheck_failed}），让球已降级 v1 单点推导；"
                "失败原因同时写入「概率来源」字段")
        else:
            result["概率来源"] = (
                "缺失：模型核心剧本未提供有效净胜球概率分布；让球按首选比分单点推导（v1），"
                "不反映净胜球分布，备选比分仅作替代剧本说明、不参与概率累加"
            )
        _drop_play_confidence(result, "让球")
    else:
        extra_unjudgeable.append("首选比分缺失，让球推荐无法核对")
        result["让球推导版本"] = HANDICAP_VERSION_V1
        result["让球次选"] = ""
        result["净胜球概率分布"] = None
        result["让球结果概率"] = None
        result["概率来源"] = (
            f"二次校验失败：{v2_recheck_failed}；首选比分缺失，让球无法核对"
            if v2_recheck_failed else "缺失：首选比分与净胜球概率均无，让球无法核对"
        )
        if v2_recheck_failed:
            notes.append(
                f"净胜球概率二次校验失败（{v2_recheck_failed}），且首选比分缺失，"
                "让球无法核对；失败原因同时写入「概率来源」字段")
        _drop_play_confidence(result, "让球")

    # 2. 总进球：规范化 + 去重；首选比分对应值缺失时补在末尾（不制造优先假象）
    if first_score:
        sc = parse_score(first_score)
        if sc is not None:
            total = sc[0] + sc[1]
            ttg_val = result.get("总进球推荐", [])
            if isinstance(ttg_val, list):
                tokens = [str(t).strip() for t in ttg_val if str(t).strip()]
            else:
                tokens = [t.strip() for t in re.split(r"[/,，、\s]+", str(ttg_val or "")) if t.strip()]
            canonical = []
            for t in tokens:
                m = re.match(r"^(\d+)", t)
                if m:
                    label = "7+球" if int(m.group(1)) >= 7 else f"{m.group(1)}球"
                else:
                    label = t
                if label not in canonical:
                    canonical.append(label)
            correct_label = "7+球" if total >= 7 else f"{total}球"
            if correct_label not in canonical:
                canonical.append(correct_label)
                old_reason = str(result.get("总进球理由", "") or "").strip()
                result["总进球理由"] = (
                    f"[程序校验修正] 首选比分 {first_score} 对应总进球 {total}，"
                    f"为满足一致性补入 {correct_label}；该补入仅为规则一致性修正，"
                    "不代表该选项概率更高。"
                    + (f"原理由：{old_reason}" if old_reason else "")
                )
                fixes.append(f"总进球推荐补入 {correct_label}")
            result["总进球推荐"] = canonical

    # 3. 半全场：中文转码 → 过滤不兼容 → 全不兼容/缺失时规则兜底
    # 规则集中在 lottery_rules.finalize_hafu_picks，与半全场模拟盘重算共用同一口径。
    hafu_outcome = finalize_hafu_picks(
        result.get("半全场推荐", []),
        result.get("胜平负推荐", ""),
        old_reason=str(result.get("半全场理由", "") or "").strip(),
    )
    # 推荐/理由为 None 表示该字段无需改写（模型原始输出直接可用）
    if hafu_outcome["推荐"] is not None:
        result["半全场推荐"] = hafu_outcome["推荐"]
    if hafu_outcome["理由"] is not None:
        result["半全场理由"] = hafu_outcome["理由"]
    fixes.extend(hafu_outcome["fixes"])
    extra_unjudgeable.extend(hafu_outcome["unjudgeable"])
    result["半全场来源"] = hafu_outcome["来源"]

    # A 思路：并入让球临界线分析说明与无法判定项（不改变已由程序推导的让球结论）
    handicap_notes = list(handicap_analysis.get("notes", []))
    extra_unjudgeable.extend(handicap_analysis.get("unjudgeable", []))

    # 4. 数据缺失说明：空值或「未提供…」套话按实际历史字段确定性改写
    old_missing = str(result.get("数据缺失说明", "") or "").strip()
    new_missing = ensure_history_missing_statement(old_missing, match_data)
    if new_missing != old_missing:
        result["数据缺失说明"] = new_missing
        fixes.append("数据缺失说明已由空值/通用套话改写为逐项缺失说明")

    # ---- 修正后重新检查：报告必须来自修正后的状态 ----
    recheck_hard, recheck_soft, recheck_unjudgeable = run_consistency_checks(result, handicap_line)
    all_unjudgeable = list(dict.fromkeys(extra_unjudgeable + recheck_unjudgeable))

    if recheck_hard:
        status = "状态: 仍有冲突"
    elif all_unjudgeable:
        status = "状态: 无法判定"
    elif fixes:
        status = "状态: 已修正，复查通过"
    else:
        status = "状态: 通过"

    report_parts = [status]
    if fixes:
        report_parts.append("修正项：")
        for f in fixes:
            report_parts.append(f"  - {f}")
    if notes:
        for n in notes:
            report_parts.append(f"  - {n}")
    report_parts.append("复查结果：")
    for e in recheck_hard:
        report_parts.append(f"  硬性错误：{e}")
    for w in recheck_soft:
        report_parts.append(f"  软性冲突：{w}")
    for u in all_unjudgeable:
        report_parts.append(f"  待确认：{u}")
    if not (recheck_hard or recheck_soft or all_unjudgeable):
        report_parts.append("  一致性检查通过，无硬性错误、软性冲突和待确认项。")
    if handicap_notes:
        report_parts.append("让球临界线分析（A 思路）：")
        for n in handicap_notes:
            report_parts.append(f"  - {n}")
    if recheck_hard or all_unjudgeable:
        report_parts.append("待处理（需模型重新生成）：")
        for item in list(recheck_hard) + all_unjudgeable:
            report_parts.append(f"  - 需模型重新生成：{item}")

    return result, "\n".join(report_parts)


def print_analysis(match_data, result):
    print()
    print("=" * 70)
    print(f"  {match_data['编号']}  {match_data['联赛']}")
    print(f"  {match_data['对阵']}")
    print(f"  开赛：{match_data['开赛']}")
    print("=" * 70)

    if result is None or (isinstance(result, str) and result.startswith("__")):
        print(f"  [分析失败] {result}")
        return

    script = result.get("核心剧本", "")
    if script:
        print(f"  📋 核心剧本：{script}")
    gd = result.get("净胜球分布", "")
    if gd:
        print(f"  📏 净胜球分布：{gd}")

    print(f"  胜平负：  {result.get('胜平负推荐', '?')}    理由：{result.get('胜平负理由', '')}")
    print(f"  让球：    {result.get('让球推荐', '?')}    理由：{result.get('让球理由', '')}")
    if result.get("让球推导版本") == HANDICAP_VERSION_V2:
        hp_text = format_handicap_probabilities(result.get("让球结果概率"))
        v2_extra = f"  次选：{result.get('让球次选') or '无'}"
        if hp_text:
            v2_extra += f"    让球概率：{hp_text}"
        print(v2_extra)
        bp_text = format_net_goal_probabilities(result.get("净胜球概率分布"))
        if bp_text:
            print(f"  净胜球概率：{bp_text}")

    ttg = result.get("总进球推荐", [])
    ttg_rec = " / ".join(ttg) if isinstance(ttg, list) else str(ttg)
    print(f"  总进球：  {ttg_rec}    理由：{result.get('总进球理由', '')}")

    hafu = result.get("半全场推荐", [])
    hafu_rec = " / ".join(hafu) if isinstance(hafu, list) else str(hafu)
    hafu_full = hafu_rec.replace("H", "主胜").replace("D", "平").replace("A", "客胜")
    print(f"  半全场：  {hafu_rec} ({hafu_full})    理由：{result.get('半全场理由', '')}")

    crs = result.get("比分推荐", [])
    crs_rec = " / ".join(crs) if isinstance(crs, list) else str(crs)
    print(f"  比分：    {crs_rec}    理由：{result.get('比分理由', '')}")

    print(f"  信心指数：{result.get('信心指数', '?')}/10")
    missing = result.get("数据缺失说明", "")
    if missing:
        print(f"  ⚠️ 数据缺失：{missing}")
    print(f"  综合分析：{result.get('综合分析', '')}")
    check_report = result.get("一致性检查", "")
    if check_report:
        print(f"  🔍 一致性检查：{check_report}")
    print("-" * 70)


CSV_FIELDNAMES = [
    "编号", "联赛", "对阵", "开赛",
    "胜平负推荐", "胜平负理由",
    "让球推荐", "让球理由",
    "总进球推荐", "总进球理由",
    "半全场推荐", "半全场理由",
    "比分推荐", "比分理由",
    "信心指数", "综合分析", "历史数据",
    "核心剧本", "净胜球分布", "体彩让球数",
    "数据缺失说明", "一致性检查",
    # v2 让球推导新增字段（尾部追加，前 22 列含义与顺序保持不变）
    "让球次选", "净胜球概率分布", "让球结果概率", "概率来源", "让球推导版本",
    # 半全场来源标记（尾部追加，用于区分模型原始/程序修正/程序兜底/非法清空/未输出）
    "半全场来源",
    # 分玩法信心（尾部追加）：让球信心=程序按 v2 净胜球概率质量映射的 4–8 整数
    # （非模型主观信心；v1/概率缺失时留空），总进球/半全场为模型独立信心
    "让球信心指数", "总进球信心指数", "半全场信心指数",
]


def build_failed_result_row(match_num, league, match_data, history, handicap_line, reason, check_report):
    """失败/阻止行保留既有 CSV 全部字段，但绝不伪造玩法预测。"""
    row = {field: "" for field in CSV_FIELDNAMES}
    row.update({
        "编号": match_num,
        "联赛": league,
        "对阵": match_data.get("对阵", ""),
        "开赛": match_data.get("开赛", ""),
        "综合分析": f"核心剧本校验未通过/分析失败：{str(reason)[:240]}",
        "历史数据": "有" if (history and history.get("available")) else "无",
        "体彩让球数": handicap_line,
        "一致性检查": check_report,
    })
    return row


def _validate_result_row_fields(row, fieldnames, row_index=0):
    """在写入 CSV 前校验单行字段与 CSV_FIELDNAMES 是否一致。

    返回 None 表示一致；返回字符串为诊断信息（缺失/多余/类型异常）。
    不静默忽略字段——所有异常必须显式诊断。
    """
    if not isinstance(row, dict):
        return f"第 {row_index} 行：不是 dict，类型={type(row).__name__}"
    missing = [f for f in fieldnames if f not in row]
    extra = [k for k in row.keys() if k not in fieldnames]
    problems = []
    if missing:
        problems.append(f"缺失字段 {missing}")
    if extra:
        problems.append(f"多余字段 {extra}")
    return "; ".join(problems) if problems else None


def build_snapshot_entry(parsed, match_data, match_num, handicap_line, check_report):
    """构造单场比赛的原始预测快照条目（从 main() 平移，行为不变）。"""
    snap = parsed.get("_原始快照") or {}
    return {
        "编号": match_num,
        "对阵": match_data["对阵"],
        "体彩让球数": handicap_line,
        "原始玩法输出": snap.get("原始玩法输出", {}),
        "锁定核心剧本": snap.get("锁定核心剧本", {}),
        "修正后预测": {k: v for k, v in parsed.items() if not k.startswith("_")},
        "一致性检查": check_report,
    }


def build_result_row(parsed, match_data, match_num, league, handicap_line, check_report, history):
    """构造单场正式 CSV 结果行（从 main() 平移，行为不变）。"""
    history_text = ""
    if history and history.get("available"):
        parts = []
        if history.get("home_recent_text"):
            parts.append(history["home_recent_text"])
        if history.get("away_recent_text"):
            parts.append(history["away_recent_text"])
        if history.get("h2h_text"):
            parts.append(history["h2h_text"])
        history_text = "\n".join(parts)

    # 推荐类字段统一转成 " / " 分隔字符串，兼容下游 CSV 读取
    def _join(val):
        if isinstance(val, list):
            return " / ".join(str(v) for v in val)
        return str(val or "")

    # 分玩法信心：让球为程序按概率质量映射（口径见 map_probability_mass_to_handicap_confidence），
    # 总进球/半全场为模型独立信心；缺失或非法时留空（不伪造、不回退场级）
    play_conf = parsed.get("分玩法信心")
    if not isinstance(play_conf, dict):
        play_conf = {}

    def _pconf(key):
        v = play_conf.get(key)
        if v is None or v == "":
            return ""
        return str(v)

    return {
        "编号": match_num,
        "联赛": league,
        "对阵": match_data["对阵"],
        "开赛": match_data["开赛"],
        "胜平负推荐": parsed.get("胜平负推荐", ""),
        "胜平负理由": parsed.get("胜平负理由", ""),
        "让球推荐": parsed.get("让球推荐", ""),
        "让球理由": parsed.get("让球理由", ""),
        "总进球推荐": _join(parsed.get("总进球推荐", [])),
        "总进球理由": parsed.get("总进球理由", ""),
        "半全场推荐": _join(parsed.get("半全场推荐", [])),
        "半全场理由": parsed.get("半全场理由", ""),
        "比分推荐": _join(parsed.get("比分推荐", [])),
        "比分理由": parsed.get("比分理由", ""),
        "信心指数": parsed.get("信心指数", ""),
        "综合分析": parsed.get("综合分析", ""),
        "历史数据": history_text,
        # 新增字段
        "核心剧本": parsed.get("核心剧本", ""),
        "净胜球分布": parsed.get("净胜球分布", ""),
        "体彩让球数": handicap_line,
        "数据缺失说明": parsed.get("数据缺失说明", ""),
        "一致性检查": check_report,
        # v2 让球推导：结构化概率转文本落 CSV（v1 降级时为标注文本/空，不伪造）
        "让球次选": parsed.get("让球次选", ""),
        "净胜球概率分布": format_net_goal_probabilities(parsed.get("净胜球概率分布")),
        "让球结果概率": format_handicap_probabilities(parsed.get("让球结果概率")),
        "概率来源": parsed.get("概率来源", ""),
        "让球推导版本": parsed.get("让球推导版本", ""),
        # 半全场来源：结构化标记，不改写原始快照中的模型原始输出
        "半全场来源": parsed.get("半全场来源", ""),
        # 分玩法信心：让球/总进球/半全场独立信心（胜平负/比分沿用场级信心指数）
        "让球信心指数": _pconf("让球"),
        "总进球信心指数": _pconf("总进球"),
        "半全场信心指数": _pconf("半全场"),
    }


def save_analysis_csv(all_results, target_date, output_dir="output"):
    """保存 CSV；写入前逐行校验字段一致性；失败返回 None 并打印诊断。"""
    os.makedirs(output_dir, exist_ok=True)
    filepath = os.path.join(output_dir, f"竞彩分析_{target_date}.csv")

    fieldnames = CSV_FIELDNAMES

    row_issues = []
    for i, item in enumerate(all_results):
        issue = _validate_result_row_fields(item, fieldnames, row_index=i + 1)
        if issue:
            row_issues.append(issue)
    if row_issues:
        print(f"CSV 字段校验失败（{len(row_issues)} 行异常）：")
        for iss in row_issues:
            print(f"  {iss}")
        # 仍尝试写入，但以 extrasaction='ignore' 防止崩溃——此时 extra 字段被丢弃，
        # 明确告知用户。缺失字段则 DictWriter 写空字符串，不会崩溃。
        try:
            with open(filepath, "w", newline="", encoding="utf-8-sig") as f:
                writer = csv.DictWriter(f, fieldnames=fieldnames, extrasaction="ignore")
                writer.writeheader()
                for item in all_results:
                    writer.writerow(item)
            print(f"（CSV 已写入，但多余字段被丢弃，缺失字段补空字符串）：{filepath}")
            return filepath
        except OSError as e:
            print(f"保存 CSV 失败：{e}")
            return None
        except ValueError as e:
            print(f"保存 CSV 时字段值异常：{e}")
            return None

    try:
        with open(filepath, "w", newline="", encoding="utf-8-sig") as f:
            writer = csv.DictWriter(f, fieldnames=fieldnames)
            writer.writeheader()
            for item in all_results:
                writer.writerow(item)
        print(f"\n分析结果已保存：{filepath}")
        return filepath
    except OSError as e:
        print(f"保存 CSV 失败：{e}")
        return None
    except ValueError as e:
        print(f"保存 CSV 时字段值异常：{e}")
        return None


def main():
    api_key = os.environ.get("DEEPSEEK_API_KEY") or API_KEY_FALLBACK
    key_ok, key_err = validate_api_key(api_key)
    if not key_ok:
        print(f"错误：{key_err}")
        sys.exit(1)

    # 销售日保护：只分析「今天」自己的赛程文件，绝不回退使用其它日期的数据。
    # 背景：2026-10-27 赛程抓取失败（体彩接口 SSL 中断）时，旧逻辑取到 10-26 的 CSV，
    # 并以其文件名作为 target_date，把 10-26 的分析 CSV 与原始预测快照整体覆写
    # （output/ 未纳入 Git，历史版本不可恢复）。日期不一致时直接终止，不写任何文件。
    today_str = date.today().strftime("%Y-%m-%d")
    csv_path = find_latest_csv()
    if not csv_path:
        sys.exit(1)

    target_date_match = re.search(r"(\d{4}-\d{2}-\d{2})", os.path.basename(csv_path))
    csv_date = target_date_match.group(1) if target_date_match else None
    if csv_date != today_str:
        print(f"错误：最新赛程文件不是今天（{today_str}）：{csv_path}")
        if csv_date:
            print(f"   该文件属于销售日 {csv_date}，继续分析会覆写 {csv_date} 的分析 CSV 与原始预测快照。")
        print("   已终止，未写入任何文件。请先运行 get_matches.py 获取今日赛程；")
        print("   若今天不是竞彩销售日，本步骤应跳过，不要用历史数据代替。")
        sys.exit(1)

    target_date = today_str
    rows = load_matches_from_csv(csv_path)

    print()
    print("DeepSeek 竞彩足球分析（两阶段核心剧本锁定 + 玩法校验）")
    print("=" * 50)

    all_results = []
    snapshots = []
    # 总进球影子实验：默认关闭；开启时仅在内存收集，正式产物写完后统一落盘
    shadow_on = ttg_shadow is not None and ttg_shadow.shadow_enabled()
    shadow_records = []
    shadow_collected = 0
    # 让球/半全场影子实验：默认开启；同样仅在内存收集，正式产物写完后统一落盘
    shadow_on_rq = rq_shadow is not None and rq_shadow.shadow_enabled()
    shadow_records_rq = []
    shadow_collected_rq = 0
    shadow_on_hafu = hafu_shadow is not None and hafu_shadow.shadow_enabled()
    shadow_records_hafu = []
    shadow_collected_hafu = 0

    for i, row in enumerate(rows, 1):
        home = row.get("主队", "")
        away = row.get("客队", "")
        match_num = row.get("编号", "")
        league = row.get("联赛", "")

        print(f"\n[{i}/{len(rows)}] 正在查询历史数据 {match_num} {home} vs {away} ...", end=" ", flush=True)
        try:
            history = build_history_for_match(home, away)
            hist_flag = "OK" if history.get("available") else "跳过"
            print(hist_flag)
        except Exception as e:
            print(f"失败: {e}")
            history = None

        match_data = build_match_prompt_data(row, history)
        print(f"  正在 AI 分析 {match_num} {match_data['对阵']} ...", end=" ", flush=True)

        handicap_line = row.get("让球数", "")
        parsed, check_report, err = analyze_match_two_stage(
            match_data, api_key, handicap_line, home=home, away=away, max_retries=1
        )

        if err:
            print("失败")
            print(f"  错误：{err}")
            result_row = build_failed_result_row(
                match_num, league, match_data, history, handicap_line, err, check_report
            )
            all_results.append(result_row)
            continue

        print("完成")
        parsed["一致性检查"] = check_report
        print_analysis(match_data, parsed)
        snapshots.append(build_snapshot_entry(
            parsed, match_data, match_num, handicap_line, check_report))
        all_results.append(build_result_row(
            parsed, match_data, match_num, league, handicap_line, check_report, history))

        # 影子实验采集：只读 match_data/parsed，任何失败仅打印，不影响正式产物
        if shadow_on:
            try:
                shadow_records.append(ttg_shadow.collect_shadow_record(
                    row, history, match_data, parsed, api_key, target_date))
                shadow_collected += 1
            except Exception as e:
                print(f"  [影子实验] 记录失败（不影响正式预测）：{e}")
        # 让球影子实验采集：只读 match_data/parsed，任何失败仅打印
        if shadow_on_rq:
            try:
                shadow_records_rq.append(rq_shadow.collect_shadow_record(
                    row, history, match_data, parsed, api_key, target_date))
                shadow_collected_rq += 1
            except Exception as e:
                print(f"  [让球影子实验] 记录失败（不影响正式预测）：{e}")
        # 半全场影子实验采集：只读 match_data/parsed，任何失败仅打印
        if shadow_on_hafu:
            try:
                shadow_records_hafu.append(hafu_shadow.collect_shadow_record(
                    row, history, match_data, parsed, api_key, target_date))
                shadow_collected_hafu += 1
            except Exception as e:
                print(f"  [半全场影子实验] 记录失败（不影响正式预测）：{e}")

    save_analysis_csv(all_results, target_date)

    if snapshots:
        os.makedirs("output", exist_ok=True)
        snap_path = os.path.join("output", f"原始预测快照_{target_date}.json")
        try:
            with open(snap_path, "w", encoding="utf-8") as f:
                json.dump({"复盘日期": target_date, "场次": snapshots}, f,
                          ensure_ascii=False, indent=2, allow_nan=False)
            print(f"原始预测快照已保存：{snap_path}（{len(snapshots)} 场）")
        except (OSError, ValueError, TypeError) as e:
            print(f"保存快照失败：{e}")
            print(f"原始玩法输出未丢失（{len(snapshots)} 场），可在内存检查后重试")

    # 影子实验落盘：在正式 CSV 与快照全部写完后执行；任何失败不影响正式产物
    if shadow_on:
        try:
            stats = ttg_shadow.write_shadow_file(
                shadow_records, target_date, collected_count=shadow_collected)
            print(f"[影子实验] {stats['状态']}：新增 {stats['新增数']}，"
                  f"重复跳过 {stats['重复跳过数']}，冲突 {stats['冲突数']}，"
                  f"合并后总记录 {stats['合并后总记录数']}（{stats['文件路径']}）")
        except Exception as e:
            print(f"[影子实验] 写入异常（不影响正式产物）：{e}")
    # 让球影子实验落盘
    if shadow_on_rq:
        try:
            stats = rq_shadow.write_shadow_file(
                shadow_records_rq, target_date, collected_count=shadow_collected_rq)
            print(f"[让球影子实验] {stats['状态']}：新增 {stats['新增数']}，"
                  f"重复跳过 {stats['重复跳过数']}，冲突 {stats['冲突数']}，"
                  f"合并后总记录 {stats['合并后总记录数']}（{stats['文件路径']}）")
        except Exception as e:
            print(f"[让球影子实验] 写入异常（不影响正式产物）：{e}")
    # 半全场影子实验落盘
    if shadow_on_hafu:
        try:
            stats = hafu_shadow.write_shadow_file(
                shadow_records_hafu, target_date, collected_count=shadow_collected_hafu)
            print(f"[半全场影子实验] {stats['状态']}：新增 {stats['新增数']}，"
                  f"重复跳过 {stats['重复跳过数']}，冲突 {stats['冲突数']}，"
                  f"合并后总记录 {stats['合并后总记录数']}（{stats['文件路径']}）")
        except Exception as e:
            print(f"[半全场影子实验] 写入异常（不影响正式产物）：{e}")


if __name__ == "__main__":
    main()
