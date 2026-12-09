# A3 system prompt 工具清单去重 — Design

- 日期：2026-12-07
- 关联：`docs/待办.md` A3、`docs/A3-工具清单去重.md`
- 状态：已实现待验收

## 背景

`ai_smartledger/core/prompts.py` 的 `AGENT_SYSTEM_PROMPT`（30-47 行）手工罗列了全部
工具签名，与 `@tool` 装饰器自动生成的 schema **双份维护**，已经漂移：

- 清单写 `my_join_status()` 无参；真实工具是 `members.py` 的
  `my_join_status(show: str)`，`show` 为必填。
- 模型按错误说明选择工具/传参，属于正在造成错误的缺陷。

## 目标

工具信息唯一来源改为 `@tool` 签名 + docstring（由 `create_react_agent` /
`bind_tools` 自动进入模型上下文），彻底移除手工清单。

## 非目标

- 不改 `DISPATCH_PROMPT` 的结构块（网关只支持 `json_object`，没有真 schema）。
- 不改「工作方式」「规则」两段业务语义（schema/工具描述表达不了的决策规则）。
- 不引入 pydantic / strict structured output。
- 不改工具行为或签名。

## 方案

1. 删除 `AGENT_SYSTEM_PROMPT` 中「你有以下工具可用：」到 `ask_clarify(...)` 整段
   （`prompts.py:30-47`）。
2. 核对全部 `@tool` docstring：用途、参数（尤其必填参数）、返回结构、使用时机。
   业务规则若原本只存在于手工清单，必须确认 docstring 或「工作方式/规则」已覆盖：
   - `query_transactions`：totals 为完整合计、禁止对 records 求和、order_by 语义
   - `switch_ledger`：重名返回候选、原样转述、不替用户选
   - `admin_delete_ledger`：默认账本删除必须先确认，`confirm='yes'` 二次调用
   - `my_join_status`：`show` 必填（参数值固定 'y'）
   - `get_my_ledgers`：`show_invite` 仅在用户明确问口令/邀请码时传 True
3. 补回归测试：断言 `build_agent_prompt()` 不再含工具签名清单，且关键业务规则仍在。
4. 回勾 `docs/待办.md` 的 A1/A2/A3，生成 `.delivery-gate-a3/` 审计记录。

## 验收标准

1. `prompts.py` 的 `AGENT_SYSTEM_PROMPT` 中不再出现「你有以下工具可用」及
   `- 工具名(` 形式的签名列表。
2. `build_agent_prompt()` 首次与构造后逐字节稳定（沿用既有测试）。
3. 全量 `pytest -q` 通过（基线 179 passed）。
4. 关键业务规则仍可从 prompt 或 docstring 获得：totals、重名不猜、删默认账本确认、
   审批制、昵称唯一、Markdown 禁用。
5. 不修改任何工具行为/签名，不修改 `DISPATCH_PROMPT`。

## 风险

- 删除清单后若某条使用时机只存在于清单，模型工具选择可能退化 → 以 docstring 核对 +
  回归测试兜底；evals 工具选择用例作为外部验证（若环境可跑）。
