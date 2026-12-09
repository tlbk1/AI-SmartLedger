"""评估 scorer 的边界测试。"""

from evals.scorers import db_state, reply_rules


def test_db_state_rejects_unknown_keys():
    fb = db_state(
        inputs={"openid": "u"},
        expectations={"db": {"expense_totals": 32}},
    )
    assert fb.value is False
    assert "unknown" in fb.rationale


def test_reply_rules_amount_regex():
    ok = reply_rules(
        outputs="本月支出 ¥100（10 笔）",
        expectations={"reply_regex": [r"(?:[¥￥]\s*100(?:\.0+)?(?![\d.]))"]},
    )
    assert ok.value is True

    bad = reply_rules(
        outputs="本月支出 ¥50（5 笔）",
        expectations={"reply_regex": [r"(?:[¥￥]\s*100(?:\.0+)?(?![\d.]))"]},
    )
    assert bad.value is False


def test_reply_rules_not_regex():
    bad = reply_rules(
        outputs="餐饮 30 元，娱乐 50 元",
        expectations={"reply_not_regex": [r"(?<!\d)50(?:\.0+)?\s*元"]},
    )
    assert bad.value is False
