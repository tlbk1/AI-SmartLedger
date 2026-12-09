# A3 system prompt 工具清单去重 — Plan

设计：`docs/superpowers/specs/2026-12-07-a3-tool-list-dedup-design.md`
执行方式：主 agent 派发实现子 agent，主 agent 负责验收。

## 任务 1：删除手工工具清单（实现）

- 文件：`ai_smartledger/core/prompts.py`
- 删除 `AGENT_SYSTEM_PROMPT` 中「你有以下工具可用：」到 `ask_clarify(question): ...`
  整段（约 30-47 行），保留前后文与空行规整。
- 不改 `SYSTEM_PROMPT`、`DISPATCH_PROMPT`、`build_agent_prompt()`。
- 验证：`pytest -q tests/test_prompts.py tests/test_prompt_cache.py`

## 任务 2：docstring 核对（实现）

- 文件：`ai_smartledger/tools/`、`ai_smartledger/tools/builtin/*.py`
- 只补 docstring 中缺失的用途/参数/使用时机；不改函数签名与行为。
- 重点：`my_join_status`、`get_my_ledgers`、`query_transactions`、
  `switch_ledger`、`admin_delete_ledger`。
- 若清单中的业务规则已由 prompt 规则段覆盖，则 docstring 不必重复。

## 任务 3：回归测试（实现，TDD 补充）

- 文件：`tests/test_prompts.py`
- 新增断言：
  - `"你有以下工具可用"` 不在 `build_agent_prompt()` 中；
  - 逐个工具名不出现 `- <name>(` 形式的签名行（工具名从 `make_tools` 获取）；
  - 既有关键规则仍存在（totals / 重名 / 确认删除 / 审批制）。
- 验证：单测 + 全量 pytest。

## 任务 4：全量验证（主 agent 验收）

- `/opt/ledger/.venv/bin/python -m pytest -q`：全绿（基线 179）。
- 可选：evals 工具选择用例（环境有 LLM key/promptfoo 时）。

## 任务 5：独立审查（子 agent）

- 独立 reviewer 按设计验收标准审查 diff，输出 findings；有 HIGH/MEDIUM 先修再审。

## 任务 6：文档与审计（子 agent + 主 agent 复核）

- 回勾 `docs/待办.md` A1/A2（已由 `4675748` 实现）与 A3。
- 新建 `.delivery-gate-a3/`：`state.json`、`verification.md`、`review.md`，
  格式对齐 `.delivery-gate-007/`。
- 注意：`gate.py` 本机不可用，指纹以手工 sha256 记录并注明。

## 任务 7：提交（需用户授权）

- 不 push / 不 PR / 不 merge。
- 本地提交需用户明确授权后执行（本计划执行阶段默认不提交）。
