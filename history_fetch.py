"""历史数据缓存生成 CLI：拉取 → 解析 → 写 history_cache_{date}.json。

用法：
    python3 history_fetch.py                     # 最新赛程，写 output/
    python3 history_fetch.py --date 2026-12-15   # 指定销售日
    python3 history_fetch.py --dry-run           # 写系统临时目录，不碰生产路径
    python3 history_fetch.py --offline           # 只用已落盘 raw，不发请求
    python3 history_fetch.py --refresh           # 忽略已有 cache，全部重拉

退出码：0 = 缓存已写出（允许部分场次降级）；1 = 致命错误（找不到赛程等）。
"""

import argparse
import json
import os
import sys
import tempfile

import history_provider

BASE_DIR = os.path.dirname(os.path.abspath(__file__))


def parse_args(argv=None):
    p = argparse.ArgumentParser(description="生成 history_cache_{date}.json")
    p.add_argument("--csv", help="赛程 CSV 路径（默认 output/ 最新 竞彩足球_*.csv）")
    p.add_argument("--date", help="销售日 YYYY-MM-DD（与 --csv 二选一）")
    p.add_argument("--out-dir", help="cache 输出目录（默认 output/）")
    p.add_argument("--raw-dir", help="原始 /h2h 响应目录（默认 output/history_raw/）")
    p.add_argument("--refresh", action="store_true", help="忽略已有 cache，全部重拉")
    p.add_argument("--offline", action="store_true", help="只复用已落盘 raw，不发网络请求")
    p.add_argument("--dry-run", action="store_true",
                   help="写系统临时目录且不回写 raw，用于端到端验证")
    p.add_argument("--max-requests", type=int, default=None, help="本次最多发起的请求数")
    p.add_argument("--quiet", action="store_true", help="只输出汇总 JSON")
    return p.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    csv_path = args.csv
    if not csv_path and args.date:
        csv_path = os.path.join(BASE_DIR, "output", f"竞彩足球_{args.date}.csv")

    out_dir = args.out_dir
    persist_raw = True
    if args.dry_run:
        out_dir = tempfile.mkdtemp(prefix="history_cache_dryrun_")
        persist_raw = False

    logger = (lambda *a, **k: None) if args.quiet else print
    try:
        summary = history_provider.build_cache(
            csv_path=csv_path,
            out_dir=out_dir,
            raw_dir=args.raw_dir,
            refresh=args.refresh,
            allow_fetch=not args.offline,
            persist_raw=persist_raw,
            max_requests=args.max_requests,
            logger=logger,
        )
    except (FileNotFoundError, ValueError) as e:
        print(f"[history] 生成失败：{e}", file=sys.stderr)
        return 1

    print(json.dumps(summary, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
