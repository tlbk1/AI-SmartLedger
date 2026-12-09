"""A4 可观测性采集层：trace 上下文、LLM / 工具 span 记录、LangChain callback。

设计原则（见 docs/superpowers/specs/2026-12-07-a4-observability-design.md）：
- 只记录元数据（purpose / model / token / 耗时 / 成败），不记录消息正文或工具入参。
- 采集失败绝不影响业务：所有 record_* 与 callback 方法内部吞掉异常（仅 debug 日志）。
- 一次用户消息 = 一条 trace；router.process_message 入口 set_trace，finally reset。
"""
import contextvars
import logging
import time
import uuid
from datetime import datetime
from typing import Any, Callable
from zoneinfo import ZoneInfo

from langchain_core.callbacks import BaseCallbackHandler

from . import db

logger = logging.getLogger(__name__)
SHANGHAI = ZoneInfo("Asia/Shanghai")

# (trace_id, openid) 放在同一个 contextvar 里：一次 set 只产生一个 Token，
# reset 时两者一起恢复，避免 set/reset 两个 contextvar 带来的半恢复状态。
_trace_ctx: contextvars.ContextVar[tuple[str, str]] = contextvars.ContextVar(
    "trace_ctx", default=("", "")
)


# ──────────────────────────── trace 上下文 ────────────────────────────

def new_trace_id() -> str:
    """生成一条新 trace 的 id（16 位 hex）。"""
    return uuid.uuid4().hex[:16]


def set_trace(trace_id: str, openid: str) -> contextvars.Token:
    """设置当前上下文的 trace_id / openid，返回可用于 reset_trace 的 Token。"""
    return _trace_ctx.set((trace_id or "", openid or ""))


def reset_trace(token: contextvars.Token) -> None:
    """恢复到 set_trace 之前的上下文。"""
    _trace_ctx.reset(token)


def get_trace_id() -> str:
    return _trace_ctx.get()[0]


def get_openid() -> str:
    return _trace_ctx.get()[1]


# ──────────────────────────── 安全写入（失败隔离） ────────────────────────────

def _now_iso() -> str:
    return datetime.now(SHANGHAI).isoformat()


def _latency_ms(start: float) -> int:
    return max(0, int(round((time.perf_counter() - start) * 1000)))


def _safe_error(error: BaseException, limit: int = 160) -> str:
    """异常类型 + 截断后的单行 message；避免长文本/换行把请求内容整段落库。"""
    message = " ".join(str(error).split())
    if len(message) > limit:
        message = message[:limit] + "…"
    return f"{type(error).__name__}: {message}" if message else type(error).__name__


def record_llm_call(**kwargs: Any) -> None:
    """转发 db.metrics.record_llm_call；自动补 ts / trace_id / openid。

    任何异常只记 debug 日志，绝不向调用方抛出。
    """
    try:
        kwargs.setdefault("ts", _now_iso())
        kwargs.setdefault("trace_id", get_trace_id())
        kwargs.setdefault("openid", get_openid())
        db.metrics.record_llm_call(**kwargs)
    except Exception as e:  # 采集失败隔离：指标问题不能拖垮业务
        logger.debug("记录 LLM 指标失败（已忽略）: %s", e)


def record_tool_call(**kwargs: Any) -> None:
    """转发 db.metrics.record_tool_call；自动补 ts / trace_id / openid。异常隔离。"""
    try:
        kwargs.setdefault("ts", _now_iso())
        kwargs.setdefault("trace_id", get_trace_id())
        kwargs.setdefault("openid", get_openid())
        db.metrics.record_tool_call(**kwargs)
    except Exception as e:
        logger.debug("记录工具指标失败（已忽略）: %s", e)


# ──────────────────────────── 底层取值工具 ────────────────────────────

def _get(obj: Any, key: str, default: Any = None) -> Any:
    """从 dict 或对象上取字段（OpenAI SDK 返回对象，测试常传 dict）。"""
    if obj is None:
        return default
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _response_tokens(resp: Any) -> tuple[int, int]:
    """从 OpenAI 响应提取 (prompt_tokens, completion_tokens)，缺失按 0。"""
    usage = _get(resp, "usage")
    return (
        int(_get(usage, "prompt_tokens", 0) or 0),
        int(_get(usage, "completion_tokens", 0) or 0),
    )


def _default_model() -> str:
    """gateway 配置兜底；配置缺失时返回空串（不能因此打断采集）。"""
    try:
        from .core.llm import gateway

        return gateway().model
    except Exception:
        return ""


def _serialized_model(serialized: Any) -> str:
    """从 callback 的 serialized 结构里尽力取模型名。"""
    if not isinstance(serialized, dict):
        return ""
    kwargs = serialized.get("kwargs")
    for source in (kwargs, serialized):
        if isinstance(source, dict):
            for key in ("model", "model_name"):
                value = source.get(key)
                if value:
                    return str(value)
    return ""


def _metadata_tokens(response: Any) -> tuple[int, int]:
    """从 LLMResult.generations[0][0].message.usage_metadata 提取 token。"""
    try:
        generation = response.generations[0][0]
        message = getattr(generation, "message", None)
        metadata = getattr(message, "usage_metadata", None)
        if isinstance(metadata, dict):
            return (
                int(metadata.get("input_tokens", 0) or 0),
                int(metadata.get("output_tokens", 0) or 0),
            )
    except Exception:
        pass
    return 0, 0


# ──────────────────────────── LLM 调用包装 ────────────────────────────

def llm_create(*, purpose: str, model: str, call: Callable[[], Any]) -> Any:
    """计时执行一次 OpenAI SDK 调用并落一条 llm_calls。

    成功：从响应 usage 提取 token，ok=True，返回响应。
    异常：先落 ok=False 再原样 raise（调用方已有的 except 逻辑保持不变）。
    落库异常由 record_llm_call 吞掉，不影响本次调用。
    """
    start = time.perf_counter()
    try:
        resp = call()
    except Exception as e:
        record_llm_call(
            purpose=purpose,
            model=model,
            latency_ms=_latency_ms(start),
            ok=False,
            error=_safe_error(e),
        )
        raise

    try:
        prompt_tokens, completion_tokens = _response_tokens(resp)
    except Exception:
        prompt_tokens, completion_tokens = 0, 0
    record_llm_call(
        purpose=purpose,
        model=model,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        latency_ms=_latency_ms(start),
        ok=True,
    )
    return resp


# ──────────────────────────── LangChain callback ────────────────────────────

class MetricsCallbackHandler(BaseCallbackHandler):
    """挂在 ReAct agent.invoke 上，记录循环内每次 ChatOpenAI 调用。

    所有方法都内部 try/except：callback 异常绝不能抛回 LangChain 打断对话。
    """

    def __init__(self) -> None:
        super().__init__()
        # run_id -> (perf_counter 起始时间, serialized)
        self._starts: dict[Any, tuple[float, dict]] = {}

    def _begin(self, serialized: Any, run_id: Any) -> None:
        try:
            self._starts[run_id] = (
                time.perf_counter(),
                serialized if isinstance(serialized, dict) else {},
            )
        except Exception as e:
            logger.debug("记录 LLM 起始时间失败（已忽略）: %s", e)

    def _finish(self, run_id: Any) -> tuple[int, dict]:
        """取出起始信息；找不到 start 时 latency=0（仍要记录这条 span）。"""
        try:
            start, serialized = self._starts.pop(run_id, (None, {}))
        except Exception:
            return 0, {}
        latency = _latency_ms(start) if start is not None else 0
        return latency, serialized

    def on_chat_model_start(self, serialized, messages, *, run_id, **kwargs) -> None:
        self._begin(serialized, run_id)

    def on_llm_start(self, serialized, prompts, *, run_id, **kwargs) -> None:
        # 兼容非 chat 模型；chat 模型走 on_chat_model_start。
        self._begin(serialized, run_id)

    def on_llm_end(self, response, *, run_id, **kwargs) -> None:
        try:
            latency, serialized = self._finish(run_id)
            llm_output = getattr(response, "llm_output", None)
            if not isinstance(llm_output, dict):
                llm_output = {}

            usage = llm_output.get("token_usage")
            if isinstance(usage, dict) and (
                "prompt_tokens" in usage or "completion_tokens" in usage
            ):
                prompt_tokens = int(usage.get("prompt_tokens") or 0)
                completion_tokens = int(usage.get("completion_tokens") or 0)
            else:
                prompt_tokens, completion_tokens = _metadata_tokens(response)

            model = (
                llm_output.get("model_name")
                or llm_output.get("model")
                or _serialized_model(serialized)
                or _default_model()
            )
            record_llm_call(
                purpose="agent_llm",
                model=str(model or ""),
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                latency_ms=latency,
                ok=True,
            )
        except Exception as e:
            logger.debug("记录 LLM 结束指标失败（已忽略）: %s", e)

    def on_llm_error(self, error, *, run_id, **kwargs) -> None:
        try:
            latency, serialized = self._finish(run_id)
            model = _serialized_model(serialized) or _default_model()
            record_llm_call(
                purpose="agent_llm",
                model=str(model or ""),
                latency_ms=latency,
                ok=False,
                error=_safe_error(error),
            )
        except Exception as e:
            logger.debug("记录 LLM 错误指标失败（已忽略）: %s", e)
