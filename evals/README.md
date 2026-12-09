# evals — MLflow GenAI 端到端评估

用 MLflow 3 的 `mlflow.genai.evaluate()` 跑机器人真实入口 `process_message()`，
断言「最终 DB 状态 + 最终回复硬规则」，并把每条用例的执行过程记录成 MLflow trace。

旧的 promptfoo 评估已移除（断言语义太弱、评分模型与被测同源、跨运行共享状态）。

## 文件

| 文件 | 作用 |
| --- | --- |
| `cases.py` | 用例 + 种子数据；每次运行用唯一 openid 隔离 |
| `scorers.py` | `db_state`（DB 最终状态）、`reply_rules`（回复硬规则）、可选 `judge` |
| `run_eval.py` | 入口：初始化独立 DB / MLflow tracing，跑 N 次并汇总 |

## 断言原则

- **主判据是确定性的**：记账是否落库、金额/分类是否正确、账本是否创建、有没有越权写入。
- **回复硬规则**：必须包含 / 禁止包含 / 正则；例如「缺金额必须反问，不能说已记」。
- **LLM judge 是可选的**：只有 `MLFLOW_JUDGE_MODEL` 已设置、且与被测 `LLM_MODEL` 不同源时才启用；
  否则跳过，避免同源评分偏见。

## 运行

```bash
cd /opt/ledger

# 默认重复 3 次（Pass^3 思路：三次都过才算稳定）
.venv/bin/python evals/run_eval.py

# 快速跑 1 次
.venv/bin/python evals/run_eval.py --repeat 1
```

想启用独立 judge：

```bash
# 必须填一个与被测模型不同的模型（否则脚本会跳过 judge）
MLFLOW_JUDGE_MODEL=deepseek-v4-pro .venv/bin/python evals/run_eval.py --repeat 1
```

## 看结果

终端会打印每个 repeat 的 metrics 和失败用例；MLflow 默认写到
`sqlite:///mlflow.db`、实验 `ai-smartledger-eval`（与线上 `ai-smartledger` 分开）。

```bash
.venv/bin/mlflow server \
  --backend-store-uri sqlite:////opt/ledger/mlflow.db \
  --artifacts-destination /opt/ledger/mlartifacts \
  --host 127.0.0.1 --port 5000
```

打开 `http://127.0.0.1:5000` → `ai-smartledger-eval` → 每次评估是一个 run，
点进 Traces 可以看到该用例的完整 span（根 `wechat_message` → LLM → tool），
以及 `db_state` / `reply_rules` 的逐条评分与理由。

## 隔离与边界

- 评测库：`evals/.eval_ledger.db`，已进 `.gitignore`。
- 每个 repeat / 每条用例的 openid 都带随机 run id，跨运行不共享状态，**不需要手动删库**。
- `MLFLOW_GENAI_EVAL_MAX_WORKERS=1`，避免 SQLite 并发写锁。
- LLM 调用仍走 `.env` 的 `LLM_BASE_URL` / `LLM_API_KEY` / `LLM_MODEL`，会产生真实 token 费用。
- 评估默认写入独立实验 `ai-smartledger-eval`，不和线上 `ai-smartledger` 混在一起。
- 若以 `ledger` 用户运行，确保 `evals/.eval_ledger.db` 与 `mlflow.db` 归 `ledger` 可写
  （`chown -R ledger:ledger`）；否则会报 SQLite readonly。
