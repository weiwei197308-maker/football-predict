"""提示词变体影子运行（手动触发，默认不参与任何自动流程）。

用法示例：
  # 先看变体提示词长什么样、不调用 LLM
  python3 prompt_shadow.py --date 2026-12-14 --variant lessons --dry-run

  # 真实跑 3 场（每场阶段一+阶段二，最多 2 次 LLM 调用）
  python3 prompt_shadow.py --date 2026-12-14 --variant lessons --limit 3

产物只写 output/prompt_shadow/<date>/<variant>/，绝不写 output/ 生产文件，
不修改 run_all.sh，不接入自动流程。

变体由环境变量 PROMPT_VARIANT 驱动（见 prompt_variants.py）：
  lessons=最近10场去重 lessons；odds=松绑 1.40–1.50；all=两者同时；
  base=生产提示词（不启用任何变体），仅用于影子对照，产物目录记为 base_history。
"""
import argparse
import csv
import json
import os
import re
import sys

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_OUT_ROOT = os.path.join(BASE_DIR, "output", "prompt_shadow")

DIFF_FIELDS = ["胜平负推荐", "让球推荐", "比分推荐", "总进球推荐", "半全场推荐", "信心指数"]


def _load_api_key():
    return os.environ.get("DEEPSEEK_API_KEY", "").strip()


def _baseline_path(date_str):
    return os.path.join(BASE_DIR, "output", f"竞彩分析_{date_str}.csv")


def _load_baseline(date_str):
    path = _baseline_path(date_str)
    if not os.path.exists(path):
        return {}
    with open(path, "r", encoding="utf-8-sig") as f:
        return {str(r.get("编号", "")).strip(): r for r in csv.DictReader(f)}


def _reason_len(text):
    return len(str(text or "").strip())


def _diff_lines(match_num, baseline, variant_row):
    if not baseline:
        return [f"### {match_num}：无生产基线，只列变体结果 "
                f"（{variant_row.get('胜平负推荐', '')} / 让球 {variant_row.get('让球推荐', '')}）"]
    out = [f"### {match_num} {baseline.get('对阵', '')}"]
    for field in DIFF_FIELDS:
        old = str(baseline.get(field, "") or "").strip()
        new = str(variant_row.get(field, "") or "").strip()
        mark = "（相同）" if old == new else "（不同）"
        if old != new:
            out.append(f"- {field}{mark}：`{old or '空'}` → `{new or '空'}`")
    for field in ("胜平负理由", "让球理由", "比分理由"):
        old = str(baseline.get(field, "") or "").strip()
        new = str(variant_row.get(field, "") or "").strip()
        out.append(f"- {field} 字符数：{len(old)} → {len(new)}")
    return out


def _count_llm_calls(results):
    """从一致性检查文本里解析两阶段累计 LLM 调用次数。"""
    total = 0
    for r in results:
        text = str((r or {}).get("一致性检查", ""))
        for m in re.finditer(r"LLM 调用\s*(\d+)\s*次", text):
            total += int(m.group(1))
    return total


def _variant_dir_name(variant):
    """影子目录名：base 变体显式记为 base_history，其余与变体同名。"""
    return "base_history" if variant == "base" else variant


def main(argv=None):
    parser = argparse.ArgumentParser(description="提示词变体影子运行（手动触发）")
    parser.add_argument("--date", required=True, help="赛程日期 YYYY-MM-DD")
    parser.add_argument("--variant", required=True,
                        choices=["lessons", "odds", "all", "base"],
                        help="变体名；base=生产提示词（不启用变体），用于干净对照")
    parser.add_argument("--limit", type=int, default=3, help="最多跑几场（默认 3）")
    parser.add_argument("--csv", default="", help="指定赛程 CSV；默认 output/竞彩足球_<date>.csv")
    parser.add_argument("--out-root", default=DEFAULT_OUT_ROOT)
    parser.add_argument("--dry-run", action="store_true", help="只生成变体提示词，不调用 LLM")
    args = parser.parse_args(argv)

    out_dir = os.path.join(args.out_root, args.date, _variant_dir_name(args.variant))
    if not os.path.abspath(out_dir).startswith(os.path.abspath(args.out_root) + os.sep):
        print(f"拒绝写入：输出目录越界 {out_dir}")
        return 2
    os.makedirs(out_dir, exist_ok=True)

    # 必须在 import analyze 之前设置：base 变体显式清空，确保走生产提示词
    if args.variant == "base":
        os.environ.pop("PROMPT_VARIANT", None)
    else:
        os.environ["PROMPT_VARIANT"] = args.variant
    import analyze
    from prompt_variants import build_lessons_variant  # noqa: F401  (仅确认可导入)

    system_chars = len(analyze.SYSTEM_PROMPT)
    core_chars = len(analyze.CORE_SCRIPT_PROMPT)
    lessons_chars = len(analyze.LESSONS_TEXT or "")

    prompt_doc = [
        f"# 提示词变体 `{args.variant}`（{args.date}）"
        + ("：生产提示词，不启用任何变体" if args.variant == "base" else ""),
        "",
        f"- PROMPT_VARIANT={analyze.PROMPT_VARIANT!r}",
        f"- SYSTEM_PROMPT：{system_chars} 字符",
        f"- CORE_SCRIPT_PROMPT：{core_chars} 字符",
        f"- LESSONS_TEXT：{lessons_chars} 字符（空=未启用 lessons 变体或文件缺失）",
        "",
        "## SYSTEM_PROMPT",
        "",
        "```text",
        analyze.SYSTEM_PROMPT,
        "```",
        "",
        "## CORE_SCRIPT_PROMPT",
        "",
        "```text",
        analyze.CORE_SCRIPT_PROMPT,
        "```",
    ]
    if analyze.LESSONS_TEXT:
        prompt_doc += ["", "## LESSONS_TEXT", "", "```text", analyze.LESSONS_TEXT, "```"]
    with open(os.path.join(out_dir, "prompt_variant.md"), "w", encoding="utf-8") as f:
        f.write("\n".join(prompt_doc))

    csv_path = args.csv or os.path.join(BASE_DIR, "output", f"竞彩足球_{args.date}.csv")
    if not os.path.exists(csv_path):
        print(f"找不到赛程 CSV：{csv_path}")
        return 1

    rows = analyze.load_matches_from_csv(csv_path)[:max(0, args.limit)]
    if not rows:
        print("没有可运行的场次")
        return 1

    import history_provider
    import goal_client
    lookup = history_provider.build_history_for_match
    metas = []
    baseline = _load_baseline(args.date)
    goal_before = goal_client.request_count()

    if args.dry_run:
        preview = [f"# 变体 `{args.variant}` 离线预览（{args.date}）", ""]
        for row in rows:
            history = lookup(row.get("主队", ""), row.get("客队", ""))
            match_data = analyze.build_match_prompt_data(row, history)
            preview.append(f"- {row.get('编号')} {match_data['对阵']}：历史注入="
                           f"{'有' if match_data.get('历史数据') else '无'}，"
                           f"prompt 数据 {len(json.dumps(match_data, ensure_ascii=False))} 字符")
        preview.append("")
        preview.append("（dry-run 未调用 LLM，未写生产文件）")
        with open(os.path.join(out_dir, "dry_run_preview.md"), "w", encoding="utf-8") as f:
            f.write("\n".join(preview))
        with open(os.path.join(out_dir, "run_meta.json"), "w", encoding="utf-8") as f:
            json.dump({"date": args.date, "variant": args.variant, "dry_run": True,
                       "llm_calls": 0, "matches": len(rows)}, f, ensure_ascii=False, indent=1)
        print(f"[dry-run] 变体提示词已写入 {out_dir}，LLM 调用 0 次")
        return 0

    api_key = _load_api_key()
    if not api_key:
        print("未设置 DEEPSEEK_API_KEY，无法真实运行；可先用 --dry-run 预览变体提示词")
        return 1

    results = []
    snapshots = []
    stage1_calls = 0
    stage2_calls = 0
    compare = [f"# 变体 `{args.variant}` vs 生产（{args.date}）", "",
               "差异仅作影子观察，不写生产文件。", ""]
    for row in rows:
        history = lookup(row.get("主队", ""), row.get("客队", ""))
        match_data = analyze.build_match_prompt_data(row, history)
        handicap_line = str(row.get("让球数", "") or "").strip()
        stage1_calls += 1  # max_retries=0：每场阶段一固定 1 次
        parsed, report, err = analyze.analyze_match_two_stage(
            match_data, api_key, handicap_line,
            home=row.get("主队", ""), away=row.get("客队", ""), max_retries=0)
        if err or not parsed:
            row_out = analyze.build_failed_result_row(
                row.get("编号", ""), row.get("联赛", ""), match_data, history,
                handicap_line, err or "未知错误", report)
        else:
            stage2_calls += 1  # 阶段二仅在核心剧本通过后调用
            parsed["一致性检查"] = report
            row_out = analyze.build_result_row(
                parsed, match_data, row.get("编号", ""), row.get("联赛", ""),
                handicap_line, report, history)
            snapshots.append(analyze.build_snapshot_entry(
                parsed, match_data, row.get("编号", ""), handicap_line, report))
        results.append(row_out)
        compare.extend(_diff_lines(row.get("编号", ""),
                                   baseline.get(str(row.get("编号", "")).strip()), row_out))
        compare.append("")

    csv_out = os.path.join(out_dir, f"变体分析_{args.date}.csv")
    with open(csv_out, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=analyze.CSV_FIELDNAMES)
        writer.writeheader()
        for r in results:
            writer.writerow(r)
    if snapshots:
        with open(os.path.join(out_dir, f"变体快照_{args.date}.json"), "w", encoding="utf-8") as f:
            json.dump({"日期": args.date, "变体": args.variant, "场次": snapshots},
                      f, ensure_ascii=False, indent=1)
    with open(os.path.join(out_dir, "compare.md"), "w", encoding="utf-8") as f:
        f.write("\n".join(compare))

    calls = _count_llm_calls(results)
    goal_used = goal_client.request_count() - goal_before
    meta = {
        "date": args.date,
        "variant": args.variant,
        "dry_run": False,
        "matches": len(results),
        "llm_calls": calls,
        "llm_calls_stage1": stage1_calls,
        "llm_calls_stage2": stage2_calls,
        "llm_calls_total": stage1_calls + stage2_calls,
        "goal_requests": goal_used,
        "prompt_chars": {"system": system_chars, "core": core_chars, "lessons": lessons_chars},
        "outputs": sorted(os.listdir(out_dir)),
    }
    with open(os.path.join(out_dir, "run_meta.json"), "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False, indent=1)
    print(f"变体 {args.variant}：{len(results)} 场完成，"
          f"LLM 调用 {stage1_calls + stage2_calls} 次"
          f"（阶段一 {stage1_calls} + 阶段二 {stage2_calls}），"
          f"goal 请求 {goal_used} 次，产物 {out_dir}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
