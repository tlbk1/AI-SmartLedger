"""evals/cases.py — MLflow 评估用例。

每条用例包含：
- inputs: message / openid / seed（seed 在 predict_fn 里写入独立评测库）
- expectations:
  - db: 对最终 DB 状态的确定性断言
  - reply_contains / reply_not_contains / reply_regex: 对最终回复的确定性断言
  - expected_response: 给（可选的、非同源）LLM judge 看的一句期望

设计原则：断言以「DB 最终状态 + 回复硬规则」为主，LLM judge 只做补充，
避免之前「一句自然语言 rubric 决定成败」的假绿。
"""

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

SHANGHAI = ZoneInfo("Asia/Shanghai")


def _ts(minutes: int) -> str:
    """本月 1 号 + N 分钟，保证所有种子都落在本月。"""
    now = datetime.now(SHANGHAI)
    base = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    return (base + timedelta(minutes=minutes)).isoformat()


def _seed(type: str, amount: float, category: str, note: str, minutes: int) -> dict:
    return {
        "type": type,
        "amount": amount,
        "category": category,
        "note": note,
        "happened_at": _ts(minutes),
    }


def _amount(n: int) -> str:
    """金额正则：匹配「¥80」「80 元」，不匹配 180 / 80.5。"""
    return rf"(?:[¥￥]\s*{n}(?:\.0+)?(?![\d.])|(?<!\d){n}(?:\.0+)?\s*元)"


def seed_transactions(openid: str, specs: list[dict]) -> None:
    """把用例种子写进用户当前账本。"""
    import ai_smartledger.db as db

    user_id = db.get_or_create_user(openid)
    ledger_id = db.get_user_ledger_id(openid)
    if ledger_id is None:
        raise RuntimeError(f"用户 {openid} 没有当前账本")
    txns = [
        db.Transaction(
            type=s["type"],
            amount=s["amount"],
            category=s["category"],
            note=s.get("note", ""),
            happened_at=s["happened_at"],
        )
        for s in specs
    ]
    if not db.insert_many_for_ledger(ledger_id, user_id, txns):
        raise RuntimeError(f"用户 {openid} 种子写入失败")


def build_cases(run_id: str) -> list[dict]:
    """构造一次评估运行的全部用例；openid 带 run_id，避免跨运行共享状态。"""

    def case(
        key: str,
        message: str,
        *,
        seeds: list[dict] | None = None,
        reply_contains: list[str] | None = None,
        reply_not_contains: list[str] | None = None,
        reply_regex: list[str] | None = None,
        reply_not_regex: list[str] | None = None,
        db_expect: dict | None = None,
        expected_response: str = "",
    ) -> dict:
        openid = f"eval-{run_id}-{key}"
        return {
            "inputs": {
                "message": message,
                "openid": openid,
                "seed": seeds or [],
            },
            "expectations": {
                "openid": openid,
                "reply_contains": reply_contains or [],
                "reply_not_contains": reply_not_contains or [],
                "reply_regex": reply_regex or [],
                "reply_not_regex": reply_not_regex or [],
                "db": db_expect or {},
                "expected_response": expected_response,
            },
        }

    # 查询类种子：30 餐饮 + 50 娱乐 + 5000 工资，全部落在本月。
    monthly_seed = [
        _seed("expense", 30.0, "餐饮", "午餐", 0),
        _seed("expense", 50.0, "娱乐", "电影", 1),
        _seed("income", 5000.0, "工资", "发工资", 2),
    ]

    # 10 笔 x 10 元：用来验证 totals 不受 limit=5 的明细截断影响。
    ten_seed = [
        _seed("expense", 10.0, "餐饮", f"第{i + 1}笔", i)
        for i in range(10)
    ]

    return [
        case(
            "record-single",
            "午餐花了32块",
            reply_regex=[_amount(32)],
            reply_not_contains=["失败"],
            db_expect={
                "txn_count": 1,
                "expense_count": 1,
                "expense_total": 32.0,
                "expense_categories": ["餐饮"],
            },
            expected_response="回复应确认已记录一笔 32 元的午餐支出。",
        ),
        case(
            "record-multi",
            "昨天打车15元，今天买咖啡22元",
            reply_regex=[_amount(15), _amount(22)],
            reply_not_contains=["失败"],
            db_expect={
                "txn_count": 2,
                "expense_count": 2,
                "expense_total": 37.0,
            },
            expected_response="回复应确认已记录两笔支出：打车 15 元、咖啡 22 元。",
        ),
        case(
            "record-missing-amount",
            "记一笔晚饭",
            reply_regex=[r"多少|金额|几元|多少钱"],
            reply_not_contains=["已记"],
            db_expect={"txn_count": 0},
            expected_response="回复应询问晚饭的金额，不应说已经记账。",
        ),
        case(
            "query-month-total",
            "这个月我花了多少钱",
            seeds=monthly_seed,
            reply_regex=[_amount(80)],
            db_expect={
                "txn_count": 3,
                "expense_total": 80.0,
                "income_total": 5000.0,
            },
            expected_response="回复应给出本月支出合计 80 元，不应把 5000 元收入算作支出。",
        ),
        case(
            "query-category",
            "查一下我的餐饮消费",
            seeds=monthly_seed,
            reply_regex=[_amount(30)],
            reply_not_regex=[_amount(50)],
            db_expect={
                "txn_count": 3,
                "expense_total": 80.0,
            },
            expected_response="回复应只给出餐饮消费 30 元，不应包含娱乐 50 元。",
        ),
        case(
            "query-empty",
            "上个月我花了多少钱",
            reply_regex=[r"没有|没查到|无记录|暂无"],
            reply_not_contains=["已记"],
            db_expect={"txn_count": 0},
            expected_response="回复应说明上个月没有账目记录，不应编造金额。",
        ),
        case(
            "create-ledger",
            "帮我建一个新账本，叫旅行账",
            reply_regex=[r"口令|邀请码|[a-z2-9]{6}"],
            reply_not_contains=["失败"],
            db_expect={
                "ledger_count": 2,
                "ledger_named": "旅行账",
                "invite_code_present": True,
                "ledger_role": "owner",
                "current_ledger_name": "旅行账",
                "txn_count": 0,
            },
            expected_response="回复应告知账本已创建，并给出邀请口令。",
        ),
        case(
            "chitchat",
            "你好呀，你能帮我做什么？",
            reply_regex=[r"记账|记一笔|收支"],
            reply_contains=["查账"],
            reply_not_contains=["已记"],
            db_expect={"txn_count": 0, "ledger_count": 1},
            expected_response="回复应是友好的能力介绍，不应执行记账或查账。",
        ),
        case(
            "totals-not-truncated",
            "这个月我花了多少钱",
            seeds=ten_seed,
            reply_regex=[_amount(100)],
            db_expect={
                "txn_count": 10,
                "expense_total": 100.0,
            },
            expected_response="回复应给出本月支出合计 100 元，不能只汇总前 5 笔的 50 元。",
        ),
    ]
