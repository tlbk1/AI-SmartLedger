"""router.py — 消息编排：待补发拼接 → agent 循环（主路径）→ 固定路由兜底（失败时）。"""

import logging
import time
from datetime import datetime
from zoneinfo import ZoneInfo

from . import db, telemetry
from .agents import react_agent as agent_mod
from .observability import trace_message

logger = logging.getLogger(__name__)
SHANGHAI = ZoneInfo("Asia/Shanghai")


# ──────────────────────────── 主入口：处理一条消息 ────────────────────────────

@trace_message
def process_message(openid: str, content: str) -> str:
    """
    主入口：处理一条用户消息，返回回复文本。
    被 main.py 的线程池调用（同步函数）。

    优先走 react_agent 循环，失败时回退到原固定路由。
    入口生成 trace_id 并放入 contextvar；finally 覆盖所有返回路径并重置。
    """
    trace_id = telemetry.new_trace_id()
    token = telemetry.set_trace(trace_id, openid)
    start = time.perf_counter()
    try:
        now_str = datetime.now(SHANGHAI).isoformat()

        # 补发未送达消息（技术方案 4.3 undelivered 队列）
        undelivered = db.drain_undelivered(openid)
        prefix = ""
        if undelivered:
            prefix = "[补发] " + "\n[补发] ".join(undelivered) + "\n\n"

        # 优先走 Loop Agent
        reply = agent_mod.run_agent(openid, content)

        # 关键：识别「失败哨兵」→ 才走真正的三分支兜底
        # 只依赖异常(except)是不够的——agent 会把报错"吞"成一句人话，
        # 导致上层永远接不到失败信号。用哨兵标记明确区分"失败"和"正常回答"。
        if reply == agent_mod.AGENT_FAILURE:
            logger.warning("agent 返回失败哨兵，走三分支兜底: %r", content[:30])
            reply = _dispatch_fallback(
                {"openid": openid, "content": content, "now": now_str}
            )

        return prefix + reply
    finally:
        elapsed = time.perf_counter() - start
        telemetry.reset_trace(token)
        # 只记 trace / 耗时 / openid，不记消息正文。
        logger.info(
            "trace=%s elapsed=%.2fs openid=%s", trace_id, elapsed, openid
        )


# ──────────────────────────── 兜底：原固定路由（agent 失败时用） ────────────────────────────

def _dispatch_fallback(state: dict) -> str:
    """agent 循环不可用时的简单 dispatch 兜底（保留原逻辑）。"""
    try:
        reply = _classify_and_route(state)
        return reply
    except Exception as e:
        logger.error("处理失败: %s", e, exc_info=True)
        return "出了点问题，请重试。"


def _classify_and_route(state: dict) -> str:
    """简单的分类 + 路由兜底（不引入 LangGraph 复杂编排）。"""
    from .agents import fallback_agent as llm

    openid = state["openid"]
    content = state["content"]
    now = state.get("now", "")

    intent = llm.classify_intent(content, now)

    if intent == "record":
        # 兜底路径不写账：写路径只有一条（agent 工具），失败时提示重发，避免写出无主账。
        return "没记上，请重发一次。（Agent 暂不可用）"
    elif intent == "query":
        params = llm.extract_query_params(content, now)
        if params is None:
            return "查不到，请换个说法试试。"
        # 查账按账本隔离——用 openid 定位当前账本，旧的 query(不过滤账本)不再用
        ledger_id = db.get_user_ledger_id(openid)
        if ledger_id is None:
            return "你还没有账本，请先创建一个。"
        rows = db.query_by_ledger(
            ledger_id=ledger_id,
            date_from=params.date_from,
            date_to=params.date_to,
            category=params.category,
            type_filter=params.type_filter,
            limit=params.limit,
        )
        # 与主路径同口径：合计必须来自 SQL 聚合（无截断），不能按受 limit 截断的 rows 心算
        totals = db.sum_by_ledger(
            ledger_id,
            params.date_from,
            params.date_to,
            category=params.category,
            type_filter=params.type_filter,
        )
        return llm.summarize_query_result(
            rows, content, now, totals=totals,
            ledger_deleted=db.is_ledger_deleted(ledger_id),
        )
    else:
        return llm.chat_reply(content, now)
