"""evals/scorers.py — MLflow 自定义 scorer。

db_state / reply_rules 是确定性的主判据；judge 只有在配置了
MLFLOW_JUDGE_MODEL 且它与被测 LLM_MODEL 不同源时才启用。
"""

import json
import logging
import os
import re

from mlflow.entities import Feedback
from mlflow.genai.scorers import scorer

logger = logging.getLogger(__name__)

_KNOWN_DB_KEYS = {
    "txn_count",
    "expense_count",
    "expense_total",
    "income_total",
    "expense_categories",
    "current_ledger_name",
    "ledger_count",
    "ledger_named",
    "invite_code_present",
    "ledger_role",
}


def _snapshot(openid: str) -> dict:
    """读取用户当前账本的最终 DB 状态。"""
    import ai_smartledger.db as db

    ledger_id = db.get_user_ledger_id(openid)
    # get_my_ledgers 内部会 get_or_create_user；先做只读存在性检查，
    # 避免 predict 完全失败时 scorer 自己补建账本、把断言「造」成通过。
    ledgers = db.get_my_ledgers(openid) if db.user_exists(openid) else []
    info = db.get_ledger_info(ledger_id) if ledger_id else None

    if ledger_id is None:
        totals = {
            "expense": {"count": 0, "total": 0.0},
            "income": {"count": 0, "total": 0.0},
        }
        rows = []
    else:
        totals = db.sum_by_ledger(ledger_id, "2000-01-01", "2100-01-01")
        rows = db.query_by_ledger(
            ledger_id, "2000-01-01", "2100-01-01", limit=1000
        )

    return {
        "txn_count": totals["expense"]["count"] + totals["income"]["count"],
        "expense_count": totals["expense"]["count"],
        "expense_total": totals["expense"]["total"],
        "income_total": totals["income"]["total"],
        "expense_categories": sorted(
            {r["category"] for r in rows if r["type"] == "expense"}
        ),
        "current_ledger_name": info["name"] if info else None,
        "ledger_count": len(ledgers),
        "ledgers": ledgers,
    }


@scorer(name="db_state")
def db_state(inputs, expectations) -> Feedback:
    """校验最终 DB 状态，而不是只看机器人说了什么。"""
    exp = (expectations or {}).get("db", {}) or {}
    if not exp:
        return Feedback(value=True, rationale="no db expectation")

    unknown = set(exp) - _KNOWN_DB_KEYS
    if unknown:
        return Feedback(
            value=False,
            rationale=f"unknown db expectation keys: {sorted(unknown)}",
        )

    openid = (expectations or {}).get("openid") or (inputs or {}).get("openid")
    if not openid:
        return Feedback(value=False, rationale="missing openid")

    snap = _snapshot(openid)
    failures: list[str] = []

    for key in ("txn_count", "expense_count", "expense_total", "income_total", "ledger_count"):
        if key in exp and snap[key] != exp[key]:
            failures.append(f"{key}: expected {exp[key]!r}, got {snap[key]!r}")

    if "expense_categories" in exp:
        want = sorted(exp["expense_categories"])
        got = snap["expense_categories"]
        if got != want:
            failures.append(f"expense_categories: expected {want!r}, got {got!r}")

    if "current_ledger_name" in exp and snap["current_ledger_name"] != exp["current_ledger_name"]:
        failures.append(
            "current_ledger_name: expected "
            f"{exp['current_ledger_name']!r}, got {snap['current_ledger_name']!r}"
        )

    named = exp.get("ledger_named")
    if named:
        row = next((l for l in snap["ledgers"] if l["name"] == named), None)
        if row is None:
            failures.append(f"ledger {named!r} not found; got {[l['name'] for l in snap['ledgers']]}")
        else:
            if exp.get("invite_code_present") and not row.get("invite_code"):
                failures.append(f"ledger {named!r} has no invite_code")
            if "ledger_role" in exp and row.get("role") != exp["ledger_role"]:
                failures.append(
                    f"ledger {named!r} role: expected {exp['ledger_role']!r}, got {row.get('role')!r}"
                )

    return Feedback(
        value=not failures,
        rationale="; ".join(failures) if failures else "db state ok",
    )


@scorer(name="reply_rules")
def reply_rules(outputs, expectations) -> Feedback:
    """校验回复里的硬规则：必须包含 / 禁止包含 / 正则。"""
    exp = expectations or {}
    text = outputs if isinstance(outputs, str) else json.dumps(outputs, ensure_ascii=False)
    failures: list[str] = []

    for needle in exp.get("reply_contains", []) or []:
        if needle.lower() not in text.lower():
            failures.append(f"missing {needle!r}")

    for needle in exp.get("reply_not_contains", []) or []:
        if needle.lower() in text.lower():
            failures.append(f"forbidden {needle!r} appeared")

    for pattern in exp.get("reply_regex", []) or []:
        if re.search(pattern, text, re.IGNORECASE) is None:
            failures.append(f"regex {pattern!r} did not match")

    for pattern in exp.get("reply_not_regex", []) or []:
        if re.search(pattern, text, re.IGNORECASE) is not None:
            failures.append(f"forbidden regex {pattern!r} matched")

    return Feedback(
        value=not failures,
        rationale="; ".join(failures) if failures else "reply rules ok",
    )


def make_judge_scorer():
    """可选的 LLM judge：只有配置了非同源模型才启用。"""
    model = os.getenv("MLFLOW_JUDGE_MODEL", "").strip()
    agent_model = os.getenv("LLM_MODEL", "").strip()
    if not agent_model:
        from ai_smartledger.core.config import DEFAULT_MODEL

        agent_model = DEFAULT_MODEL
    if not model:
        logger.info("MLFLOW_JUDGE_MODEL 未设置，跳过 LLM judge（确定性断言仍然生效）")
        return None
    if model == agent_model:
        logger.warning(
            "MLFLOW_JUDGE_MODEL=%s 与被测模型同源，跳过 LLM judge 以避免同源评分偏见",
            model,
        )
        return None

    from openai import OpenAI

    client = OpenAI(
        base_url=os.getenv("LLM_BASE_URL"),
        api_key=os.getenv("LLM_API_KEY"),
    )

    @scorer(name="judge")
    def judge(inputs, outputs, expectations) -> Feedback:
        expected = (expectations or {}).get("expected_response", "")
        if not expected:
            return Feedback(value=True, rationale="no expected_response")

        message = (inputs or {}).get("message", "")
        prompt = (
            "你是严格的评测员。只判断机器人回复是否满足「期望」，不要因为文风扣分。\n"
            f"用户消息：{message}\n"
            f"机器人回复：{outputs}\n"
            f"期望：{expected}\n"
            '只输出 JSON：{"pass": true/false, "reason": "一句话理由"}'
        )
        try:
            resp = client.chat.completions.create(
                model=model,
                messages=[{"role": "user", "content": prompt}],
                temperature=0,
            )
            raw = (resp.choices[0].message.content or "").strip()
            match = re.search(r"\{.*\}", raw, re.S)
            data = json.loads(match.group(0)) if match else {}
            if not isinstance(data, dict):
                data = {}
            raw_pass = data.get("pass")
            if isinstance(raw_pass, bool):
                passed = raw_pass
            elif isinstance(raw_pass, str):
                passed = raw_pass.strip().lower() == "true"
            else:
                passed = False
            reason = data.get("reason") or raw[:200]
            if not passed and not data.get("reason"):
                reason = f"judge returned no valid pass boolean: {raw[:200]}"
            return Feedback(value=passed, rationale=reason)
        except Exception as exc:  # judge 故障显式暴露，不静默当通过
            return Feedback(
                value=False,
                rationale=f"judge_error: {type(exc).__name__}: {exc}"[:300],
            )

    return judge
