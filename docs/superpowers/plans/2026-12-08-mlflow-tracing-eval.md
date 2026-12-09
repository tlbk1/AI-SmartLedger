# MLflow Tracing + GenAI Evaluation — Plan

设计：`docs/superpowers/specs/2026-12-08-mlflow-tracing-eval-design.md`
执行方式：主 agent 实现；独立子 agent 盲审；主 agent 验收。

## 任务 1：安装与 tracing 接入

- `pip install "mlflow[genai]>=3.11,<4"`；`requirements.txt` 补依赖。
- 新建 `ai_smartledger/observability.py`：
  - `enabled()` / `init()` / `trace_message`；
  - 默认关闭；未安装 mlflow 不影响启动。
- `main.py` lifespan 调 `observability.init()`。
- `router.py` 的 `process_message` 加 `@trace_message`。
- 验证：开/关两种 `MLFLOW_ENABLED` 下 app 可导入；一条消息产生
  `wechat_message` → `ChatOpenAI` / `Completions` → tool 的 span 树，并能从 store 读回。

## 任务 2：评估迁移

- 删除 `evals/promptfooconfig.yaml`、`evals/provider.py`。
- 新建 `evals/cases.py`：9 条用例 + 本月种子 + 唯一 openid。
- 新建 `evals/scorers.py`：`db_state` / `reply_rules` / 可选非同源 judge。
- 新建 `evals/run_eval.py`：独立 DB、MLflow evaluate、repeat 3、失败打印、exit code。
- 更新 `evals/README.md`。
- 验证：`--repeat 1` 先跑通；再 `--repeat 3` 全绿。

## 任务 3：测试与文档

- `tests/test_observability.py`：默认关闭时 `trace_message` 为 no-op。
- 全量 `pytest -q`。
- 更新 `docs/待办.md` A4/A7、`docs/A4-可观测性讲解.md`，新增 `docs/A7-评估升级.md`。
- 更新 `docs/specs/baseline/system-map.md`、`docs/设计原则.md` 的旧 promptfoo 引用。

## 任务 4：独立审查与 delivery gate

- 子 agent 盲审：tracing 生命周期/上下文、评估隔离/断言、隐私、测试缺口。
- HIGH/MEDIUM 必修；LOW 记录处置。
- 新建 `.delivery-gate-mlflow/`（state.json / verification.md / review.md）。
- 未提交、未 push、未开 PR；等待用户授权。
