# A4 可观测性（Trace / Span）— Plan

设计：`docs/superpowers/specs/2026-12-07-a4-observability-design.md`
执行方式：主 agent 拆两个实现子 agent（数据层 → 采集层）+ 独立审查；主 agent 验收。

## 任务 1：数据层（子 agent A）

- `db/schema.py`：新增 `llm_calls`、`tool_calls` 表与 `ts`/`trace_id` 索引（IF NOT EXISTS）。
- 新建 `db/metrics.py`：
  - `record_llm_call(*, ts, trace_id="", openid="", purpose, model="", prompt_tokens=0, completion_tokens=0, latency_ms=0, ok=True, error="")`
  - `record_tool_call(*, ts, trace_id="", openid="", tool, latency_ms=0, ok=True, error="")`
  - `summary(since=None)`：llm{calls,failures,avg,p95,tokens}、tools{calls,failures,avg}、traces、by_purpose
  - `top_failing_tools(limit=3, since=None)`
  - `slowest_traces(limit=10, since=None)`
- `db/__init__.py`：`from . import metrics`，保证 `db.metrics` 可用。
- 测试 `tests/test_metrics.py`：临时 DB 建表、写入、summary p95、失败 TOP3、最慢 trace。
- 验证：`pytest -q tests/test_metrics.py`。

## 任务 2：采集层（子 agent B，依赖任务 1 的 API）

- 新建 `telemetry.py`：trace contextvar、`llm_create`、`MetricsCallbackHandler`、失败隔离的 record 包装。
- `tools/__init__.py`：`make_tools` 返回前包装每个工具（保留 name/description/args_schema）。
- `agents/fallback_agent.py`：6 个直接 LLM 调用改为 `llm_create`，purpose 分别为
  dispatch/classify/extract/query_params/summarize/chat。
- `agents/react_agent.py`：`agent.invoke` config 挂 callback。
- `router.py`：入口生成 trace、finally 重置并 log trace + elapsed。
- 新建 `scripts/metrics_report.py`。
- 测试 `tests/test_telemetry.py`：fake usage 落库、callback token、工具成功/失败、schema 不变、
  采集异常不影响业务、trace 关联。
- 验证：定向测试 + 全量 pytest。

## 任务 3：主 agent 验收

- 全量 `pytest -q` 全绿。
- 跑 evals（8/8），对 `evals/.eval_ledger.db` 跑 `metrics_report.py`，
  核对 avg/p95/token/失败工具 TOP3，LLM span ≥ 8。
- 检查 DB 中无消息正文/工具入参。

## 任务 4：独立审查（子 agent C）

- 盲审 trace 关联、token 提取、工具包装 schema、失败隔离、隐私面、测试缺口。
- HIGH/MEDIUM 必修；主 agent 自行修小问题后复验。

## 任务 5：文档与审计

- 回勾 `docs/待办.md` A4，记录完成日期与验证数据。
- 新建 `.delivery-gate-a4/`（state.json / verification.md / review.md），格式对齐 007。
- 未提交、未 push、未开 PR；等待用户授权。
