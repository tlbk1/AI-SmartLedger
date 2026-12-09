#!/usr/bin/env python3
"""A4 指标报告 CLI（只读）。

用法：
    python scripts/metrics_report.py [--db PATH] [--since ISO] [--limit N]

默认读取 ai_smartledger/db/ledger.db（应用运行库），可用 --db 指向 eval 库，
如 `--db evals/.eval_ledger.db`。不调用 db.init()：只会读取已存在的表，
表不存在时给出友好提示并 exit 1，绝不改动数据库。
"""
import argparse
import json
import sqlite3
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

DEFAULT_DB = PROJECT_ROOT / "ai_smartledger" / "db" / "ledger.db"


def _parse_args(argv=None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="打印 A4 可观测性指标（summary / 失败工具 / 最慢 trace）"
    )
    parser.add_argument("--db", default=str(DEFAULT_DB), help="SQLite 数据库路径")
    parser.add_argument("--since", default=None,
                        help="只统计 ts >= 该 ISO 时间的数据（统一转 +08:00 比较）")
    parser.add_argument("--fail-limit", type=int, default=3,
                        help="失败工具 TOP N（默认 3）")
    parser.add_argument("--trace-limit", type=int, default=10,
                        help="最慢 trace TOP N（默认 10）")
    return parser.parse_args(argv)


def _normalize_since(value: str | None) -> str | None:
    """把 --since 归一化为 Asia/Shanghai ISO8601，避免 Z/+00:00 与 +08:00 字典序错比。"""
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        print(f"无法解析 --since：{value!r}（需要 ISO8601，如 2026-12-01T00:00:00+08:00）",
              file=sys.stderr)
        raise SystemExit(2)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=ZoneInfo("Asia/Shanghai"))
    return dt.astimezone(ZoneInfo("Asia/Shanghai")).isoformat()


def _check_tables(db_path: Path) -> None:
    """只读检查指标表是否存在；不建表。"""
    if not db_path.exists():
        print(f"数据库不存在：{db_path}", file=sys.stderr)
        raise SystemExit(1)
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            rows = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' "
                "AND name IN ('llm_calls', 'tool_calls')"
            ).fetchall()
        finally:
            conn.close()
    except sqlite3.Error as e:
        print(f"无法读取数据库 {db_path}: {e}", file=sys.stderr)
        raise SystemExit(1)
    names = {r[0] for r in rows}
    missing = {"llm_calls", "tool_calls"} - names
    if missing:
        print(
            f"数据库缺少指标表 {sorted(missing)}：{db_path}\n"
            "该库尚未产生 A4 指标（未初始化或为旧库）。",
            file=sys.stderr,
        )
        raise SystemExit(1)


def main(argv=None) -> int:
    args = _parse_args(argv)
    since = _normalize_since(args.since)

    # 先设置 DB_PATH，再使用 db.metrics（查询时 _connect 读取该路径）。
    from ai_smartledger import db as db_pkg

    db_pkg.DB_PATH = Path(args.db)
    _check_tables(db_pkg.DB_PATH)
    from ai_smartledger.db import metrics

    try:
        summary = metrics.summary(since=since)
        failing = metrics.top_failing_tools(limit=args.fail_limit, since=since)
        slowest = metrics.slowest_traces(limit=args.trace_limit, since=since)
    except sqlite3.Error as e:
        print(f"查询指标失败：{e}", file=sys.stderr)
        return 1

    print(json.dumps(summary, ensure_ascii=False, indent=2))

    print(f"\n失败工具 TOP{args.fail_limit}")
    if not failing:
        print("  （无失败工具）")
    for row in failing:
        print("  " + json.dumps(row, ensure_ascii=False))

    print(f"\n最慢 trace TOP{args.trace_limit}")
    if not slowest:
        print("  （无 trace）")
    for row in slowest:
        print("  " + json.dumps(row, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
