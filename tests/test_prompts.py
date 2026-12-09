import re

from ai_smartledger.core.prompts import GREETING_TEXT, HELP_TEXT, build_agent_prompt
from ai_smartledger.tools import make_tools


def test_agent_prompt_contains_greeting_and_help():
    prompt = build_agent_prompt()

    assert GREETING_TEXT in prompt
    assert HELP_TEXT in prompt
    assert "当前时间（Asia/Shanghai）" not in prompt
    assert "{now}" not in prompt
    assert "{greeting}" not in prompt
    assert "{help_text}" not in prompt


def test_agent_prompt_includes_copy_rules():
    prompt = build_agent_prompt()

    assert "结尾的建账本提示必须保留" in prompt
    assert "show_invite=True" in prompt
    assert "微信不渲染 Markdown" in prompt


def test_agent_prompt_has_no_manual_tool_signature_list():
    """工具信息唯一来源是 @tool 签名 + docstring，prompt 不再手工罗列签名。

    用格式无关的正则兜底：任何「列表符号 + 标识符 + 左括号」的行都视为手工签名清单，
    不依赖当前工具名，也不给回潮留 `*`、`•`、`工具：xxx(` 之类的变体口子。
    """
    prompt = build_agent_prompt()

    assert "你有以下工具可用" not in prompt
    assert re.search(r"^[-*•]\s*\w+\(", prompt, re.M) is None


def test_tool_descriptions_carry_critical_rules():
    """清单删除后，只落在 docstring 里的关键语义必须被测试锁住。"""
    descriptions = {t.name: t.description for t in make_tools("dummy_openid")}

    assert descriptions and all(descriptions.values())
    assert "根据 records 自行求和" in descriptions["query_transactions"]
    assert "整批事务，全成全不记" in descriptions["record_transactions"]
    assert "show 填 'y'" in descriptions["my_join_status"]
    assert "口令/邀请码" in descriptions["get_my_ledgers"]
    assert "不要替用户选" in descriptions["switch_ledger"]
    assert "旧申请作废" in descriptions["reset_invite_code"]
    assert "管理员不能退出" in descriptions["leave_ledger"]
    assert "不可被移除" in descriptions["admin_remove_member"]
    assert "confirm 填 'yes'" in descriptions["admin_delete_ledger"]


def test_agent_prompt_keeps_key_business_rules():
    """删除清单后，schema/docstring 表达不了的决策规则仍必须留在 prompt。"""
    prompt = build_agent_prompt()

    assert "totals" in prompt
    assert "禁止把 records 里的金额自己加起来" in prompt
    assert "重名不猜" in prompt
    assert "删默认账本必须先确认" in prompt
    assert "审批制" in prompt
    assert "昵称全局唯一" in prompt
    assert "微信不渲染 Markdown" in prompt
