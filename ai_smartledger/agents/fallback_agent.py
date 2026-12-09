"""
agents/fallback_agent.py — 兜底 LLM 调用层（原 llm.py，spec 006 归入 agents 层）

封装对 LLM 网关的全部调用（网关地址见 core/llm.py gateway）。
给上层提供五个语义化函数。

设计依据：
- 需求文档 11.2: OpenAI SDK + base_url 指向中转站
- 需求文档 11.4: 分类清单 + 关键词写进 prompt
- 需求文档 14.6: LLM 格式错误重试1次
- 需求文档 14.6: 分类不确定归"其他"
- 技术方案 3.4: 用 tool calling 强制结构化输出
"""

import json
import logging
from dataclasses import dataclass
from typing import Literal, Optional

from dotenv import load_dotenv
from openai import OpenAI

from .. import telemetry
from ..core.llm import gateway
from ..core.prompts import DISPATCH_PROMPT, GREETING_TEXT, HELP_TEXT, SYSTEM_PROMPT

# QueryParams / TOOL_SCHEMA 定义在本文件：兜底查询的参数抽取是 llm 的职责


def _with_now(content: str, now_str: str) -> str:
    """把时间追加到 user 消息末尾，保持 system 前缀稳定。"""
    return (
        f"{content}\n\n"
        f"<agent_status>当前时间（Asia/Shanghai）：{now_str}</agent_status>"
    )

@dataclass
class QueryParams:
    """LLM 产出的结构化查询参数——工具 schema 只收这些。"""
    date_from: str               # ISO 日期 'YYYY-MM-DD'，必填
    date_to: str                 # ISO 日期 'YYYY-MM-DD'，必填
    category: Optional[str] = None  # 餐饮/交通/...；None = 不限
    type_filter: Optional[str] = None  # expense / income；None = 不限
    limit: int = 20              # 最多返回条数


# ──────────────────────────── 工具 schema（暴露给 LLM） ────────────────────────────

TOOL_SCHEMA = {
    "type": "function",
    "function": {
        "name": "query_transactions",
        "description": (
            "查询用户的账单记录。只能查（只读），不能修改/删除。"
            "时间范围必填；分类和类型可选。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "date_from": {
                    "type": "string",
                    "description": "查询起始日期，格式 YYYY-MM-DD，如 2026-08-01",
                },
                "date_to": {
                    "type": "string",
                    "description": "查询结束日期，格式 YYYY-MM-DD，如 2026-08-31",
                },
                "category": {
                    "type": "string",
                    "description": "分类名（可选），如：餐饮、交通、购物、居住、娱乐、医疗、其他、工资、外快",
                },
                "type_filter": {
                    "type": "string",
                    "enum": ["expense", "income"],
                    "description": "类型（可选）：expense=支出，income=收入",
                },
                "limit": {
                    "type": "integer",
                    "description": "最多返回条数，默认20",
                    "default": 20,
                },
            },
            "required": ["date_from", "date_to"],
        },
    },
}


# 与 wechat.py 同理：模块级就要读到 .env 里的 LLM_API_KEY / LLM_MODEL，
# 否则被其他模块先 import 时 os.environ 为空，直接 KeyError。
load_dotenv()

logger = logging.getLogger(__name__)

# ──────────────────────────── LLM 客户端 ────────────────────────────

_client: Optional[OpenAI] = None


def _get_client() -> OpenAI:
    """懒初始化 OpenAI 客户端（指向公司中转站）。"""
    global _client
    if _client is None:
        cfg = gateway()
        _client = OpenAI(base_url=cfg.base_url, api_key=cfg.api_key)
    return _client


def _model() -> str:
    return gateway().model


def dispatch_message(content: str, status: str) -> dict:
    """一次结构化调度：intent + 参数 + 回复；失败返回 {} 交给 Agent。"""
    client = _get_client()
    try:
        resp = telemetry.llm_create(
            purpose="dispatch",
            model=_model(),
            call=lambda: client.chat.completions.create(
                model=_model(),
                messages=[
                    {"role": "system", "content": DISPATCH_PROMPT},
                    {"role": "user", "content": f"{content}\n\n{status}"},
                ],
                temperature=0,
                response_format={"type": "json_object"},
            ),
        )
        data = json.loads(resp.choices[0].message.content)
        return data if isinstance(data, dict) else {}
    except Exception as e:
        logger.warning("调度失败，回退 Agent: %s", e)
        return {}


# ──────────────────────────── Prompt 常量 ────────────────────────────
# SYSTEM_PROMPT 已并入 core/prompts.py（spec 006），顶部导入保持调用点不变。


# ──────────────────────────── 数据结构 ────────────────────────────

@dataclass
class ExtractedTxn:
    """单笔抽取结果。"""
    type: str               # expense / income
    amount: float
    category: str
    note: str
    happened_at: str        # ISO 字符串


@dataclass
class ExtractionResult:
    """抽取整体结果。三种情况。"""
    ok: bool = False
    txns: list[ExtractedTxn] = None
    need_amount: bool = False       # 缺金额，需要反问
    question: str = ""              # 反问的问题
    draft: dict = None              # 半成品（配合反问）
    error: str = ""


# ──────────────────────────── ① 意图分类 ────────────────────────────

def classify_intent(content: str, now_str: str) -> Literal["record", "query", "chat"]:
    """
    让 LLM 判断用户消息属于哪种意图。
    用 tool calling 强制三选一，比纯文本输出稳。
    """
    client = _get_client()
    tools = [
        {
            "type": "function",
            "function": {
                "name": "set_intent",
                "description": "设置当前用户消息的意图分类",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "intent": {
                            "type": "string",
                            "enum": ["record", "query", "chat"],
                            "description": "record=记一笔账, query=查账, chat=闲聊/其他",
                        }
                    },
                    "required": ["intent"],
                },
            },
        }
    ]

    few_shot = (
        "示例判断：\n"
        '  "午饭35" → record\n'
        '  "打车12，奶茶15" → record\n'
        '  "这个月餐饮花了多少" → query\n'
        '  "最近5笔" → query\n'
        '  "你好" → chat\n'
        '  "今天花了好多" → record（无具体金额，会触发反问）\n'
    )

    try:
        resp = telemetry.llm_create(
            purpose="classify",
            model=_model(),
            call=lambda: client.chat.completions.create(
                model=_model(),
                messages=[
                    {"role": "system", "content": SYSTEM_PROMPT},
                    {"role": "system", "content": few_shot},
                    {"role": "user", "content": _with_now(content, now_str)},
                ],
                tools=tools,
                # 注意：deepseek-v4-flash/pro 是 thinking mode，
                # 不支持强制 tool_choice，只能给 tools 数组让模型自己决定。
                temperature=0,
            ),
        )
        msg = resp.choices[0].message
        if msg.tool_calls:
            args = json.loads(msg.tool_calls[0].function.arguments)
            return args.get("intent", "chat")
        # 模型没走 tool calling，尝试从文本解析 JSON
        text = msg.content or ""
        if text.strip():
            try:
                # 提取第一个 JSON 对象
                start, end = text.find("{"), text.rfind("}")
                if start >= 0 and end > start:
                    args = json.loads(text[start:end + 1])
                    return args.get("intent", "chat")
            except json.JSONDecodeError:
                pass
        return "chat"
    except Exception as e:
        logger.warning("意图分类失败，降级为 chat: %s", e)
        return "chat"


# ──────────────────────────── ② 结构化抽取 ────────────────────────────

def extract_transactions(content: str, now_str: str) -> ExtractionResult:
    """
    从用户消息抽取账单。
    返回三种情况：成功 / 缺金额需反问 / 错误。
    失败时重试 1 次（需求 14.6）。
    """
    for attempt in range(2):  # 最多 2 次（初始 + 1 次重试）
        result = _extract_once(content, now_str)
        if result.ok or result.need_amount:
            return result
        if attempt == 0:
            logger.warning("抽取失败，重试1次: %s", result.error)

    return result  # 两次都失败


def _extract_once(content: str, now_str: str) -> ExtractionResult:
    """单次抽取。"""
    client = _get_client()

    extract_prompt = (
        "请解析用户消息，提取所有账单记录。\n"
        "规则：\n"
        "1. 如果消息包含明确的金额，抽取为账单（一笔或多笔）\n"
        "2. 如果看起来要记账但没有具体金额，返回 need_amount=true\n"
        "3. 金额默认单位元\n"
        "4. happened_at 用 ISO 格式（如 2026-08-14T12:30:00+08:00）\n"
        "5. 分类只能用预设清单里的\n\n"
        "返回 JSON 格式：\n"
        '{"ok": true, "txns": [{"type":"expense","amount":35.0,"category":"餐饮",'
        '"note":"午饭","happened_at":"2026-08-14T12:30:00+08:00"}]}\n'
        "或：\n"
        '{"ok": false, "need_amount": true, "question": "金额是多少？",'
        ' "draft": {"type":"expense","category":"交通","note":"打车回家"}}\n'
    )

    try:
        resp = telemetry.llm_create(
            purpose="extract",
            model=_model(),
            call=lambda: client.chat.completions.create(
                model=_model(),
                messages=[
                    {"role": "system", "content": SYSTEM_PROMPT},
                    {"role": "system", "content": extract_prompt},
                    {"role": "user", "content": _with_now(content, now_str)},
                ],
                temperature=0,
                response_format={"type": "json_object"},
            ),
        )
        raw = resp.choices[0].message.content
        data = json.loads(raw)

        if data.get("ok"):
            txns = [
                ExtractedTxn(
                    type=t["type"],
                    amount=float(t["amount"]),
                    category=t["category"],
                    note=t.get("note", ""),
                    happened_at=t["happened_at"],
                )
                for t in data["txns"]
            ]
            return ExtractionResult(ok=True, txns=txns)

        elif data.get("need_amount"):
            return ExtractionResult(
                ok=False,
                need_amount=True,
                question=data.get("question", "金额是多少？"),
                draft=data.get("draft", {}),
            )

        else:
            return ExtractionResult(ok=False, error=data.get("error", "未知格式"))

    except (json.JSONDecodeError, KeyError) as e:
        return ExtractionResult(ok=False, error=f"格式错误: {e}")
    except Exception as e:
        return ExtractionResult(ok=False, error=f"LLM 调用失败: {e}")


# ──────────────────────────── ③ 查询参数提取 ────────────────────────────

def extract_query_params(content: str, now_str: str) -> Optional[QueryParams]:
    """
    用 tool calling 让 LLM 产出结构化查询参数（安全核心）。
    LLM 永远不写 SQL，只产出 date_from/date_to/category 等参数。
    """
    client = _get_client()

    guidance = (
        "请根据用户的查询消息，调用 query_transactions 工具。\n"
        "时间理解示例：\n"
        '  "这个月" → date_from=当月1日, date_to=当月最后一天\n'
        '  "上周" → 上周一到上周日\n'
        '  "最近5笔" → date_from=30天前, date_to=今天, limit=5\n'
        '  "本周花了多少" → 本周一到今天\n'
    )

    try:
        resp = telemetry.llm_create(
            purpose="query_params",
            model=_model(),
            call=lambda: client.chat.completions.create(
                model=_model(),
                messages=[
                    {"role": "system", "content": SYSTEM_PROMPT},
                    {"role": "system", "content": guidance},
                    {"role": "user", "content": _with_now(content, now_str)},
                ],
                tools=[TOOL_SCHEMA],
                # 同 classify：thinking mode 不支持 tool_choice 强制
                temperature=0,
            ),
        )
        msg = resp.choices[0].message
        if msg.tool_calls:
            args = json.loads(msg.tool_calls[0].function.arguments)
        else:
            # 兜底：从文本解析 JSON
            text = msg.content or ""
            start, end = text.find("{"), text.rfind("}")
            args = json.loads(text[start:end + 1]) if start >= 0 and end > start else {}
        return QueryParams(
            date_from=args["date_from"],
            date_to=args["date_to"],
            category=args.get("category"),
            type_filter=args.get("type_filter"),
            limit=args.get("limit", 20),
        )
    except Exception as e:
        logger.warning("查询参数提取失败: %s", e)
        return None


# ──────────────────────────── ④ 查询结果总结 ────────────────────────────

def summarize_query_result(
    rows: list[dict],
    original_question: str,
    now_str: str,
    totals: dict,
    ledger_deleted: bool = False,
) -> str:
    """
    把查询明细 + **SQL 聚合合计** + 用户原问题喂给 LLM，总结成自然语言。

    FR-010（spec 004）：合计**必须**来自 totals（SQL 聚合，无截断）——禁止从 rows 心算
    （rows 受 limit 截断，且收入/支出必须分开）。totals 为必填参数（防呆：漏传即报错，
    不会悄悄退回心算）。
    T050（FR-014）：ledger_deleted=True 时，明确提示"该账本已被删除（历史只读）"。
    """
    # T050：已删账本的提示语（两种分支都要带）
    deleted_note = (
        "\n【重要】该账本**已被删除**，以下是历史账目（只读，不能再记账）。"
        "请在回复开头或结尾明确提示用户「该账本已被删除」。"
    ) if ledger_deleted else ""

    exp = totals.get("expense") or {"count": 0, "total": 0.0}
    inc = totals.get("income") or {"count": 0, "total": 0.0}
    total_count = exp["count"] + inc["count"]

    if total_count == 0:
        if ledger_deleted:
            return "该账本已被删除，且没有查到相关历史记录。"
        return "没有查到相关记录。"

    client = _get_client()

    summary_prompt = (
        f"用户问了：「{original_question}」\n"
        f"聚合合计（**完整**，不受明细条数影响）：共 {total_count} 笔——"
        f"支出 ¥{exp['total']:.2f}（{exp['count']} 笔）、收入 ¥{inc['total']:.2f}（{inc['count']} 笔）。\n"
        f"明细（最多 {len(rows)} 笔，**仅供浏览**；只列了部分，与合计对不上是正常的）：\n"
        f"{json.dumps(rows, ensure_ascii=False, indent=2)}\n\n"
        "请用简洁的中文总结这些数据，给用户一个易读的回复。\n"
        "**支出与收入必须分开表述，禁止相加成一个数字**；"
        "**金额类结论必须引用上面的聚合合计，禁止根据明细自行求和**。\n"
        "格式参考：「本月支出 ¥820（12 笔），收入 ¥5,000（1 笔）」\n"
        "这是【共享账本】，明细里每条可能带 created_by_nickname（记账人昵称）："
        "如果用户问「谁记的/谁花的」，或不同记录是不同人记的，请在总结里点出记账人；"
        "否则不必逐条标注。\n"
        "微信不渲染 Markdown：不要使用 **、#、反引号，强调用「」或直接说。"
        f"{deleted_note}"
    )

    try:
        resp = telemetry.llm_create(
            purpose="summarize",
            model=_model(),
            call=lambda: client.chat.completions.create(
                model=_model(),
                messages=[
                    {"role": "system", "content": SYSTEM_PROMPT},
                    {"role": "user", "content": _with_now(summary_prompt, now_str)},
                ],
                temperature=0.3,  # 总结允许略微灵活
            ),
        )
        return resp.choices[0].message.content.strip()
    except Exception as e:
        logger.warning("查询结果总结失败: %s", e)
        # FR-013/SC-006 + FR-032：降级文案合计用 totals（收支分开），明细逐条带记账人昵称
        lines = []
        for r in rows[:10]:
            who = (r.get("created_by_nickname") or "").strip() or "未知"
            sign = "-" if r.get("type") == "expense" else "+"
            day = (r.get("happened_at") or "")[:10]
            lines.append(f"· {day} {r.get('category', '其他')} {sign}¥{abs(r['amount']):.2f}（{who}）")
        more = f"\n…另有 {len(rows) - 10} 条明细未列" if len(rows) > 10 else ""
        return (
            f"查到 {total_count} 笔（AI 总结暂时不可用）——"
            f"支出 ¥{exp['total']:.2f}（{exp['count']} 笔）、收入 ¥{inc['total']:.2f}（{inc['count']} 笔）\n"
            + "\n".join(lines) + more
        )


# ──────────────────────────── ⑤ 兜底闲聊 ────────────────────────────

def chat_reply(content: str, now_str: str) -> str:
    """兜底闲聊回复。"""
    if content.strip() in ("帮助", "怎么用", "有什么功能"):
        return HELP_TEXT
    client = _get_client()
    chat_prompt = (
        "你是一个友好的微信记账助手。用户没有说要记账也没有问账时，简短友好地回复。"
        "用户只是打招呼时，原样回复这句欢迎语，不要扩写：\n"
        f"{GREETING_TEXT}"
        "\n微信不渲染 Markdown：不要使用 **、#、反引号。"
    )

    try:
        resp = telemetry.llm_create(
            purpose="chat",
            model=_model(),
            call=lambda: client.chat.completions.create(
                model=_model(),
                messages=[
                    {"role": "system", "content": SYSTEM_PROMPT},
                    {"role": "system", "content": chat_prompt},
                    {"role": "user", "content": _with_now(content, now_str)},
                ],
                temperature=0.5,
            ),
        )
        return resp.choices[0].message.content.strip()
    except Exception as e:
        logger.warning("闲聊回复失败: %s", e)
        return GREETING_TEXT
