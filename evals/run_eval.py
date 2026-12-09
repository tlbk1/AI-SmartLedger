"""evals/run_eval.py — 用 MLflow GenAI Evaluation 跑端到端评估。

用法：
    .venv/bin/python evals/run_eval.py              # 默认 repeat=3
    .venv/bin/python evals/run_eval.py --repeat 1   # 快速跑一遍
    MLFLOW_JUDGE_MODEL=<另一个模型> ...              # 额外启用非同源 LLM judge

隔离：
- DB 重定向到 evals/.eval_ledger.db，不碰生产库。
- 每次运行/每条用例使用唯一 openid，跨运行不共享状态。
- MLFLOW_GENAI_EVAL_MAX_WORKERS=1，避免 SQLite 并发写锁。
"""

import argparse
import os
import sys
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(HERE))
os.chdir(ROOT)

from dotenv import load_dotenv  # noqa: E402

load_dotenv(ROOT / ".env")

# 评估时默认打开 tracing；可用环境变量覆盖 tracking URI / experiment。
os.environ["MLFLOW_ENABLED"] = "1"
os.environ.setdefault("MLFLOW_TRACKING_URI", f"sqlite:///{ROOT / 'mlflow.db'}")
# 评估默认用独立 experiment，避免和线上 trace 混在一起。
os.environ.setdefault("MLFLOW_EXPERIMENT_NAME", "ai-smartledger-eval")
os.environ.setdefault("MLFLOW_GENAI_EVAL_MAX_WORKERS", "1")
# 不做首条样本的预测校验：predict_fn 有 DB 写入副作用，校验会重复执行第一条。
os.environ.setdefault("MLFLOW_GENAI_EVAL_SKIP_TRACE_VALIDATION", "true")

import mlflow  # noqa: E402

import ai_smartledger.db as db  # noqa: E402
from ai_smartledger import observability  # noqa: E402
from ai_smartledger.router import process_message  # noqa: E402
from cases import build_cases, seed_transactions  # noqa: E402
from scorers import db_state, make_judge_scorer, reply_rules  # noqa: E402


def _predict_fn(message: str, openid: str, seed: list | None = None) -> str:
    """MLflow 会把 inputs 里的键作为 kwargs 传进来。"""
    db.get_or_create_user(openid)
    if seed:
        seed_transactions(openid, seed)
    return process_message(openid, message)


def _failed_rows(result, scorers, message_by_openid: dict[str, str]) -> list[str]:
    df = result.result_df
    if df is None:
        return ["result_df is None（评估结果缺失）"]

    failures: list[str] = []
    missing = [
        s.name
        for s in scorers
        if f"{s.name}/value" not in df.columns
        and f"{s.name}/error_message" not in df.columns
    ]
    if missing:
        failures.append(f"scorer 没有产出评分列: {missing}")

    for _, row in df.iterrows():
        reasons = []
        for s in scorers:
            value_col = f"{s.name}/value"
            error_col = f"{s.name}/error_message"

            error = row.get(error_col)
            if isinstance(error, str) and error.strip():
                reasons.append(f"{s.name}: scorer_error {error[:200]}")
                continue

            if value_col not in df.columns:
                continue
            value = row[value_col]
            if value is None or (isinstance(value, float) and value != value):
                reasons.append(f"{s.name}: missing score")
                continue
            if not bool(value):
                rationale = row.get(f"{s.name}/rationale", "")
                reasons.append(f"{s.name}: {rationale}")

        if reasons:
            request = row.get("request") or {}
            openid = request.get("openid") if isinstance(request, dict) else None
            message = message_by_openid.get(openid) or (
                request.get("message", "?") if isinstance(request, dict) else "?"
            )
            response = row.get("response", "")
            if isinstance(response, dict):
                response = response.get("reply", response)
            if not isinstance(response, str):
                response = str(response)
            failures.append(
                f"{message!r} reply={response[:160]!r} -> {'; '.join(reasons)}"
            )
    return failures


def main() -> int:
    parser = argparse.ArgumentParser(description="Run MLflow GenAI evaluation")
    parser.add_argument("--repeat", type=int, default=3, help="重复次数（默认 3）")
    parser.add_argument(
        "--db",
        default=str(HERE / ".eval_ledger.db"),
        help="评测用 SQLite 路径",
    )
    args = parser.parse_args()
    if args.repeat < 1:
        parser.error("--repeat 必须 >= 1")

    db.DB_PATH = Path(args.db)
    db.init()
    observability.init()

    judge = make_judge_scorer()
    scorers = [db_state, reply_rules]
    if judge is not None:
        scorers.append(judge)
    else:
        print("LLM judge 未启用（设置 MLFLOW_JUDGE_MODEL 且它 != LLM_MODEL 才会启用）")

    all_failures: list[str] = []
    run_ids: list[str] = []

    for i in range(1, args.repeat + 1):
        run_id = uuid.uuid4().hex[:8]
        data = build_cases(run_id)
        print(f"\n== repeat {i}/{args.repeat} (run={run_id}) ==")
        result = mlflow.genai.evaluate(
            data=data,
            predict_fn=_predict_fn,
            scorers=scorers,
        )
        run_ids.append(result.run_id)
        metrics = {k: round(float(v), 4) for k, v in result.metrics.items()}
        print("metrics:", metrics)
        message_by_openid = {
            c["inputs"]["openid"]: c["inputs"]["message"] for c in data
        }
        failures = _failed_rows(result, scorers, message_by_openid)
        if failures:
            all_failures.extend(f"[repeat {i}] {x}" for x in failures)
            print("FAILURES:")
            for f in failures:
                print("  -", f)
        else:
            print("all cases passed")

    print("\n== summary ==")
    print(f"repeat={args.repeat}, failed_cases={len(all_failures)}")
    if run_ids:
        print("runs:", ", ".join(str(x) for x in run_ids))
    print(f"open MLflow UI: mlflow server --backend-store-uri {os.environ['MLFLOW_TRACKING_URI']} --port 5000")

    return 1 if all_failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
