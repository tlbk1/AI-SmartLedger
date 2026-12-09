# A4 可观测性（Trace / Span）— Design

- 日期：2026-12-07
- 关联：`docs/待办.md` A4、书 Ch7「Agent 的可观测性」
- 状态：已实现，验收通过（2026-12-07）

## 背景

全仓只有 `logging`，没有 token / 耗时 / 工具成败统计。回答不了：
「哪条消息最慢最贵、哪个工具失败率最高、token 总量多少」。

书（`ai-agent-book/book/chapter7.md:687-704`）的模型：

- 一次任务 = 一条 **Trace**；每次模型调用 / 工具调用 = 一个 **Span**。
- span 记录：操作名、起止时间、状态/错误，可附带模型版本、token 用量、处理过的输入输出。
- 采集要非侵入：异步缓冲、批量发送、采样、丢弃统计；输入输出脱敏。

## 目标

1. 每条用户消息一个 `trace_id`，串起本次所有 LLM / 工具 span。
2. `llm_calls` 表：每次模型调用记录 purpose、model、prompt/completion tokens、耗时、成败。
3. `tool_calls` 表：每次工具调用记录工具名、耗时、成败。
4. 汇总查询：平均耗时、p95、token 总量、失败工具 TOP3、最慢 trace。
5. 采集失败不影响业务；不记录消息正文/工具入参（只记元数据，降低隐私面）。

## 非目标

- 不引入 OpenTelemetry / Langfuse / 外部后端（MVP 用 SQLite + 脚本）。
- 不做采样与异步批量队列（单用户量级，同步写入 + 失败隔离足够；留作后续）。
- 不记录 LLM 输入输出正文（只记 openid + purpose + 用量）。
- 不改业务行为、工具签名、prompt。

## 方案

### 1. 数据层（`db/schema.py` + 新 `db/metrics.py`）

```sql
CREATE TABLE IF NOT EXISTS llm_calls (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,              -- ISO8601 +08:00
    trace_id TEXT,                 -- 一次用户消息的关联 id
    openid TEXT,
    purpose TEXT NOT NULL,         -- dispatch/classify/extract/query_params/summarize/chat/agent_llm
    model TEXT,
    prompt_tokens INTEGER,
    completion_tokens INTEGER,
    latency_ms INTEGER NOT NULL,
    ok INTEGER NOT NULL,           -- 1/0
    error TEXT
);

CREATE TABLE IF NOT EXISTS tool_calls (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    trace_id TEXT,
    openid TEXT,
    tool TEXT NOT NULL,
    latency_ms INTEGER NOT NULL,
    ok INTEGER NOT NULL,
    error TEXT
);
```

索引：`ts`、`trace_id`。建表用 `CREATE TABLE IF NOT EXISTS`，幂等。

`db/metrics.py` 提供：

- `record_llm_call(...)` / `record_tool_call(...)`
- `summary(since=None)` → LLM 调用数/失败数/均值/p95/ token 总量、工具调用数/失败数/均值、trace 数、按 purpose 分解
- `top_failing_tools(limit=3, since=None)` → 失败数排序
- `slowest_traces(limit=10, since=None)` → 按 trace 汇总 `SUM(latency_ms)`、token、失败数

p95 用 nearest-rank：排序后取 `ceil(0.95*n)-1`。

### 2. 采集层（新 `telemetry.py`）

- contextvar 保存 `trace_id` / `openid`；`router.process_message` 入口生成并设置，`finally` 重置。
- `record_*` 包装 db 写入，任何异常只 debug 日志，绝不影响业务。
- `llm_create(purpose, model, call)`：计时 + 调用 + 从 `resp.usage` 提取 token + 落库；异常先落库再抛出（调用方原有 except 不变）。
- `MetricsCallbackHandler(BaseCallbackHandler)`：挂在 `agent.invoke(config={"callbacks": [...]})` 上，
  捕获 ReAct 循环内部每次 ChatOpenAI 调用的 `on_chat_model_start` / `on_llm_end` / `on_llm_error`，
  从 `llm_output.token_usage` 或 `usage_metadata` 取 token，purpose=`agent_llm`。
- 工具包装：`make_tools` 返回前用 `StructuredTool.from_function(..., args_schema=原 schema)` 包一层，
  记录工具名/耗时/成败。失败判定：抛异常，或返回值以「操作失败 / 创建失败 / 申请失败 / 不能记账」开头。
  不修改原工具行为与 schema（已验证 `from_function` 保留 args schema）。

### 3. 接入点

- `agents/fallback_agent.py`：6 个 `client.chat.completions.create` 改为 `telemetry.llm_create(...)`：
  `dispatch` / `classify` / `extract` / `query_params` / `summarize` / `chat`。
- `agents/react_agent.py`：`agent.invoke` 的 config 增加 `callbacks=[MetricsCallbackHandler()]`。
- `router.py`：入口设置 trace，结束时 log `trace=... elapsed=...`（main.py 已有 fast/slow 路径耗时日志）。
- 新 `scripts/metrics_report.py`：`--db/--since/--limit`，打印 summary、失败工具 TOP3、最慢 trace。

## 验收标准

1. 全量 `pytest -q` 通过，且新增测试覆盖：两表写入、summary/p95、callback 取 token、
   工具包装保留 schema 与行为、采集失败不影响业务、trace 串起同一条消息的 span。
2. 真实跑一轮 evals（8 条消息，ReAct 多次 LLM 调用），然后：
   `python scripts/metrics_report.py --db evals/.eval_ledger.db` 能输出
   平均耗时、p95、token 总量、失败工具 TOP3；LLM span 数 ≥ 8。
3. 数据库无消息正文/工具入参，只有元数据。
4. 不改变任何用户可见回复；evals 仍 8/8。

## 风险

- LangChain callback 版本差异：以 `langchain-openai>=1.8` 实际 API 为准，测试用真实 `LLMResult` 形状兜底。
- 工具包装若改变 schema：用测试断言 `args` 与描述逐项不变。
- SQLite 同步写入增加 ms 级开销：写入失败隔离；量级可接受。
