"""tools — 工具系统层：make_tools(openid) 组装入口。

安全关键：openid 只存在于闭包里（各 builtin 工厂捕获），LLM 的工具 schema
不暴露 openid 参数——用户再怎么注入"把 openid 改成 xxx"都没用，
工具用的永远是运行时注入的真实身份。
"""
import time

from langchain_core.tools import StructuredTool, tool

from .. import telemetry
from .builtin import admin, ledgers, members, transactions

# 工具返回值以这些前缀开头视为业务失败（工具内部 swallow 掉异常后返回的话术）。
# 新增失败话术时必须同步补到这里，否则「失败工具 TOP3」会低估。
_FAILURE_PREFIXES = (
    "操作失败",
    "创建失败",
    "申请失败",
    "记账失败",
    "没记上",
    "不能记账",
    "没有要记的账目",
    "你还没有加入任何账本",
    "昵称不能",            # 空/换行/超长
    "该昵称已被占用",
    "该账本不存在",
    "请告诉我要切换",
    "请指定账本",
    "没有编号为",          # resolve_ledger_selector
    "你还没有加入叫",      # resolve_ledger_selector
)


@tool
def ask_clarify(question: str) -> str:
    """当信息不足（缺金额、分类不明、口令没给全）时，向用户反问澄清。传入要问的话。"""
    return f"<澄清> {question}"


def instrument_tool(tool: StructuredTool, openid: str) -> StructuredTool:
    """返回一个带计时的工具副本，保留原 name / description / args_schema。

    重要：ask_clarify 是模块级共享工具，绝不能原地改它的 .func
    （会随 make_tools 调用次数重复包装），因此这里始终用 from_function 造副本。
    """
    original_func = tool.func
    name = tool.name
    description = tool.description
    args_schema = tool.args_schema
    if original_func is None:
        # async-only 工具没有同步 func；不要静默返回未计时的副本。
        raise TypeError(f"工具 {name} 没有同步 func，instrument_tool 暂不支持 async-only 工具")
    if tool.coroutine is not None:
        # 同步/异步双实现时，异步路径会绕过计时；当前项目无此情况，显式拒绝。
        raise TypeError(f"工具 {name} 含异步实现，instrument_tool 暂不支持")

    def wrapped(*args, **kwargs):
        start = time.perf_counter()
        try:
            result = original_func(*args, **kwargs)
        except Exception as e:
            telemetry.record_tool_call(
                tool=name,
                openid=openid,
                latency_ms=max(0, int(round((time.perf_counter() - start) * 1000))),
                ok=False,
                # 只记异常类型：异常 message 可能带用户入参，避免隐私泄漏。
                error=type(e).__name__,
            )
            raise
        ok = not (
            isinstance(result, str) and result.startswith(_FAILURE_PREFIXES)
        )
        telemetry.record_tool_call(
            tool=name,
            openid=openid,
            latency_ms=max(0, int(round((time.perf_counter() - start) * 1000))),
            ok=ok,
        )
        return result

    return StructuredTool.from_function(
        func=wrapped,
        name=name,
        description=description,
        args_schema=args_schema,
        # 透传非默认属性，避免未来工具被静默改行为。
        return_direct=tool.return_direct,
        response_format=tool.response_format,
        tags=tool.tags,
        metadata=tool.metadata,
        handle_tool_error=tool.handle_tool_error,
    )


def make_tools(openid: str) -> list:
    """生成本次 agent 循环用的工具集，openid 通过闭包捕获。
    LLM 只能看到不带 openid 参数的 schema，身份由运行时注入，无法被篡改。

    返回前统一包装计时（见 instrument_tool），不改变工具行为与 schema。"""
    tools = [
        *transactions.build(openid),
        *ledgers.build(openid),
        *members.build(openid),
        *admin.build(openid),
        ask_clarify,
    ]
    return [instrument_tool(t, openid) for t in tools]
