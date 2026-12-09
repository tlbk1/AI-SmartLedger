# MLflow Tracing + GenAI Evaluation — Design

- 日期：2026-12-08
- 关联：`docs/待办.md` A4（可观测性）、A7（评估深度）
- 状态：已实现，待独立审查 / 用户验收

## 背景

A4 已有一层自建 SQLite trace/span（`llm_calls` / `tool_calls`），能回答聚合指标，
但没有 trace 树 UI，也不能和评估结果联动。A7 的旧 promptfoo 评估存在：

- 断言弱（`已记|成功` 这类词出现即过）；
- 种子数据少，抓不到 totals 被明细 `limit` 截断；
- LLM judge 与被测 agent 同源；
- 跨运行共享状态，必须手动删库。

用户决定：**Tracing 和评估都做，旧 promptfoo 评估废弃。**

## 目标

1. 接入 MLflow Tracing，本地 SQLite 存储，能在 UI 看到一条消息的完整 span 树。
2. 默认关闭（`MLFLOW_ENABLED=0`），不影响现有测试/生产；评估脚本内部强制开启。
3. 用 `mlflow.genai.evaluate()` 重建端到端评估：
   - DB 最终状态 + 回复硬规则为主判据；
   - 默认 repeat 3；
   - LLM judge 可选，且必须与被测模型不同源；
   - 每次运行/每条用例唯一 openid，不共享状态。
4. 不改变业务行为、工具签名、prompt。

## 非目标

- 不迁移到远程 MLflow / Databricks / OTel 后端。
- 不做生产 trace 回流（留作 A7 后续）。
- 不做跨 span 的「首个错误」因果链归因。
- 不替换 A4 的 `llm_calls` / `tool_calls` 聚合指标；两层共存。

## 方案

### 1. Tracing（`ai_smartledger/observability.py`）

- `MLFLOW_ENABLED=1` 才启用；未安装 mlflow 时应用仍可启动。
- `init()`：设置 tracking URI / experiment，调用 `mlflow.langchain.autolog()`
  （LangGraph 没有独立 autolog）与 `mlflow.openai.autolog()`。
- `trace_message` 装饰 `router.process_message`：
  - 根 span `wechat_message`（`SpanType.CHAIN`）；
  - 显式写 `openid`，不把消息正文写进根 span；
  - `mlflow.update_current_trace(user=openid, session_id=openid)`；
  - 关闭时原样返回函数，零开销。
- `main.py` lifespan 调用 `observability.init()`。

### 2. 评估（`evals/`）

- `cases.py`：9 条用例 + `seed_transactions`；openid 带 `run_id`。
- `scorers.py`：
  - `db_state`：读取最终账本状态，断言笔数/金额/分类/账本/邀请口令；
  - `reply_rules`：必须包含 / 禁止包含 / 正则；
  - `make_judge_scorer`：仅当 `MLFLOW_JUDGE_MODEL` 存在且 != `LLM_MODEL` 时启用。
- `run_eval.py`：
  - 独立 DB `evals/.eval_ledger.db`；
  - `MLFLOW_GENAI_EVAL_MAX_WORKERS=1` 避免 SQLite 写锁；
  - `MLFLOW_GENAI_EVAL_SKIP_TRACE_VALIDATION=true` 避免首条样本被 predict_fn 重复执行；
  - 默认 repeat 3；任一 scorer 失败则 exit 1，并打印用例、回复、scorer rationale。

## 验收

1. `pytest -q` 全绿（当前 219 passed）。
2. `python evals/run_eval.py --repeat 3` 三轮 9 用例全绿。
3. 至少一条 trace 能从 MLflow store 读回，span 树包含根 `wechat_message` + LLM + tool。
4. 旧 promptfoo 文件已删除；`evals/README.md` 说明新运行方式。
5. 未提交、未 push、未开 PR（等待用户授权）。

## 已知边界

- MLflow autolog 默认记录 prompt / 工具入参 / 回复到本地 SQLite，隐私边界比 A4 初版宽。
- LLM judge 默认关闭；当前环境只有一个网关模型，避免同源评分。
- 时间种子按「本月 1 号 + N 分钟」生成，跨月可运行，极端时区边界未专项覆盖。
