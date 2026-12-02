#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""分玩法信心指数跟踪（独立只读分析，不修改任何生产逻辑与原始数据）。

背景：分玩法信心自 2026-11-26（commit 9e4deb8）起与整体信心分化，
此前各玩法信心列 == 胜平负整体信心，不能用于分玩法校准。
故本脚本只统计 CUTOFF 起、且已结算（命中列为 是/否）的样本。

用法：
    python3 track_play_confidence.py            # 终端摘要 + 刷新 分玩法信心跟踪.md
    python3 track_play_confidence.py --cutoff 11-26

产物：分玩法信心跟踪.md（当前状态快照，每次运行覆盖刷新；非历史报告）。
所有模拟盘 CSV 只读，不写入。
"""
import argparse
import csv
import math
import os
import re
from collections import defaultdict
from datetime import datetime

ROOT = os.path.dirname(os.path.abspath(__file__))
CUTOFF_DEFAULT = "11-26"  # 分玩法信心生效日（MM-DD，当前数据均在 2026 年）

PLAYS = [
    dict(name="胜平负", file="模拟30.csv", conf="信心指数", hit="胜平负命中", multi=False),
    dict(name="让球", file="模拟30.csv", conf="让球信心指数", hit="让球命中", multi=False),
    dict(name="总进球", file="竞彩总进球模拟盘.csv", conf="信心指数", hit="是否命中", multi=True),
    dict(name="半全场", file="竞彩半全场模拟盘.csv", conf="信心指数", hit="是否命中", multi=True),
]


def wilson(h, n):
    if n == 0:
        return (0.0, 0.0)
    z = 1.96
    p = h / n
    d = 1 + z * z / n
    c = (p + z * z / (2 * n)) / d
    hw = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return (c - hw, c + hw)


def parse_profit(s):
    s = (s or "").strip()
    if not s:
        return None
    m = re.sub(r"[^0-9.\-+]", "", s)
    try:
        return float(m)
    except ValueError:
        return None


def load_rows(fname):
    with open(os.path.join(ROOT, fname), encoding="utf-8-sig") as f:
        return list(csv.DictReader(f))


def analyze(play, cutoff):
    rows = load_rows(play["file"])
    # 桶: conf -> [n, hit, profit_sum, profit_n]
    buckets = defaultdict(lambda: [0, 0, 0.0, 0])
    total_settled = 0
    dates = set()
    for r in rows:
        d = (r.get("日期") or "").strip()
        if d < cutoff:
            continue
        hit = (r.get(play["hit"]) or "").strip()
        if hit not in ("是", "否"):
            continue  # 未结算 / 无预测 / 数据缺失 / 非法编码一律不计
        conf = (r.get(play["conf"]) or "").strip()
        if not conf.isdigit():
            continue  # 无分玩法信心，跳过
        c = int(conf)
        h = 1 if hit == "是" else 0
        buckets[c][0] += 1
        buckets[c][1] += h
        total_settled += 1
        dates.add(d)
        p = parse_profit(r.get("模拟盈亏"))
        if p is not None:
            buckets[c][2] += p
            buckets[c][3] += 1
    return buckets, total_settled, (min(dates) if dates else "-"), (max(dates) if dates else "-")


def band_stats(buckets, lo, hi):
    n = sum(buckets[c][0] for c in range(lo, hi + 1))
    h = sum(buckets[c][1] for c in range(lo, hi + 1))
    return h, n


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--cutoff", default=CUTOFF_DEFAULT)
    args = ap.parse_args()
    cutoff = args.cutoff

    lines = []
    lines.append("# 分玩法信心指数跟踪\n")
    lines.append(f"> 生成时间:{datetime.now().strftime('%Y-%m-%d %H:%M')}  ")
    lines.append(f"> 口径:仅统计 {cutoff} 起(分玩法信心生效后)且已结算样本;胜平负/让球为单选首选命中,总进球/半全场为多候选覆盖。")
    lines.append("> 本报告为持续跟踪快照,每次运行刷新;模拟盘 CSV 只读未改。\n")

    print("=" * 60)
    print(f"分玩法信心跟踪(自 {cutoff} 起,已结算样本)")
    print("=" * 60)

    for play in PLAYS:
        buckets, total, dmin, dmax = analyze(play, args.cutoff)
        if total == 0:
            lines.append(f"\n## {play['name']}\n\n暂无已结算样本。\n")
            print(f"\n【{play['name']}】暂无已结算样本")
            continue
        lines.append(f"\n## {play['name']}({dmin}~{dmax},已结算 {total} 场)\n")
        lines.append("| 信心 | 样本 | 命中 | 命中率 | 95%CI | 累计盈亏 |")
        lines.append("|---|---|---|---|---|---|")
        print(f"\n【{play['name']}】{dmin}~{dmax} 已结算 {total} 场")
        for c in sorted(buckets):
            n, h, prof, _ = buckets[c]
            lo, hi = wilson(h, n)
            flag = "" if n >= 30 else " ⚠️小样本"
            lines.append(f"| {c} | {n} | {h} | {h/n*100:.1f}% | {lo*100:.0f}-{hi*100:.0f}% | {prof:+.0f} |")
            print(f"  信心{c}: {h:3}/{n:3} = {h/n*100:5.1f}%  [{lo*100:.0f}-{hi*100:.0f}%]  盈亏{prof:+.0f}{flag}")
        # 区分度: 信心6 vs >=7
        h6, n6 = band_stats(buckets, 6, 6)
        h7, n7 = band_stats(buckets, 7, 9)
        if n6 >= 20 and n7 >= 20:
            r6, r7 = h6 / n6 * 100, h7 / n7 * 100
            lines.append(f"\n- 信心6: {r6:.1f}%({n6}场) → 信心≥7: {r7:.1f}%({n7}场),区分度 {r7-r6:+.1f}pp")
            print(f"  >> 区分度: 信心6 {r6:.1f}% vs ≥7 {r7:.1f}%  ({r7-r6:+.1f}pp)")
        else:
            lines.append("\n- 各信心档样本尚不足,暂不做区分度结论。")
            print("  >> 样本不足,暂不做区分度结论")

    lines.append("\n---\n")
    lines.append("**跟踪说明**:分玩法信心 11-26 上线,当前样本仍少(每玩法 <150 场),"
                 "仅作描述性观察。待每玩法累计 ≥100 场且信心≥7 档 ≥30 场后,"
                 "再评估其是否能像胜平负整体信心那样分离高命中场次。")
    out = os.path.join(ROOT, "分玩法信心跟踪.md")
    with open(out, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    print("\n已刷新:", out)


if __name__ == "__main__":
    main()
