"""observability.py — 可选 MLflow Tracing 接入（默认关闭）。

设计原则：
- MLFLOW_ENABLED 不为 1 时完全不介入业务流程；未安装 mlflow 也不影响启动。
- 开关惰性读取（不在 import 时定死），避免 main.py 先 import 后 load_dotenv() 的顺序问题。
- init() 失败只降级为关闭，绝不让可观测性打挂主服务。
- 根 span 只显式写 openid，不把微信消息正文塞进根 span；
  LLM/工具子 span 由 autolog 采集，隐私边界见 docs/A4-可观测性讲解.md。
"""

import functools
import logging
import os
from pathlib import Path

logger = logging.getLogger(__name__)

mlflow = None
SpanType = None
_READY = False

_DEFAULT_URI = f"sqlite:///{Path(__file__).resolve().parent.parent / 'mlflow.db'}"


def _wanted() -> bool:
    return os.getenv("MLFLOW_ENABLED", "0") == "1"


def enabled() -> bool:
    """只有显式开启且 init() 成功后才算启用。"""
    return _READY and _wanted()


def _load_mlflow() -> bool:
    """惰性导入：关闭时不付出 import mlflow 的启动成本。"""
    global mlflow, SpanType
    if mlflow is not None:
        return True
    try:
        import mlflow as _mlflow
        from mlflow.entities import SpanType as _SpanType
    except ImportError as exc:
        logger.warning("MLFLOW_ENABLED=1 但未安装 mlflow，tracing 已跳过: %s", exc)
        return False
    mlflow = _mlflow
    SpanType = _SpanType
    return True


def _sqlite_path(uri: str) -> Path | None:
    prefix = "sqlite:///"
    if not uri.startswith(prefix):
        return None
    return Path(uri[len(prefix):])


def _check_writable_file(uri: str) -> bool:
    """启动自检：文件不可写时明确告警并降级，避免「服务正常但 trace 全丢」。"""
    path = _sqlite_path(uri)
    if path is None:
        return True
    try:
        if path.exists():
            if not os.access(path, os.W_OK):
                logger.error("MLflow 存储不可写: %s（tracing 已降级为关闭）", path)
                return False
            os.chmod(path, 0o640)
            return True
        if not os.access(path.parent, os.W_OK):
            logger.error(
                "MLflow 存储目录不可写: %s（tracing 已降级为关闭）", path.parent
            )
            return False
        return True
    except OSError:
        logger.debug("MLflow 存储权限检查失败: %s", path, exc_info=True)
        return True


def init() -> None:
    """在应用启动时调用一次；重复调用安全，失败自动降级为关闭。"""
    global _READY
    if not _wanted():
        logger.info("MLflow tracing disabled")
        return
    if not _load_mlflow():
        _READY = False
        return

    uri = os.getenv("MLFLOW_TRACKING_URI", _DEFAULT_URI)
    experiment = os.getenv("MLFLOW_EXPERIMENT_NAME", "ai-smartledger")
    try:
        mlflow.set_tracking_uri(uri)
        mlflow.set_experiment(experiment_name=experiment)
        # LangGraph 没有单独的 mlflow.langgraph.autolog()，走 langchain 集成。
        mlflow.langchain.autolog()
        # 兜底链路直接使用 OpenAI SDK，单独开。
        mlflow.openai.autolog()
    except Exception:
        _READY = False
        logger.exception("MLflow tracing 初始化失败，已降级为关闭")
        return

    _READY = _check_writable_file(uri)
    if not _READY:
        return
    logger.info("MLflow tracing enabled: uri=%s experiment=%s", uri, experiment)


def trace_message(fn):
    """给 process_message 套一个根 span；未启用/初始化失败时直接透传。"""

    @functools.wraps(fn)
    def wrapper(openid: str, content: str) -> str:
        if not enabled():
            return fn(openid, content)

        try:
            span_ctx = mlflow.start_span(name="wechat_message", span_type=SpanType.CHAIN)
        except Exception:
            logger.exception("MLflow start_span 失败，降级为无 tracing")
            return fn(openid, content)

        with span_ctx as span:
            try:
                span.set_inputs({"openid": openid})
                # 一条用户消息 = 一个 session；openid 是稳定业务主键。
                mlflow.update_current_trace(user=openid, session_id=openid)
            except Exception:
                logger.exception("MLflow trace 元数据写入失败")
            reply = fn(openid, content)
            try:
                span.set_outputs({"reply": reply})
            except Exception:
                logger.exception("MLflow span 输出写入失败")
            return reply

    return wrapper
