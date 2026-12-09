"""A4 采集层：trace 上下文、llm_create、LangChain callback、工具包装、失败隔离。"""
import uuid
from types import SimpleNamespace

import pytest
from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.outputs import ChatGeneration, LLMResult
from langchain_core.tools import StructuredTool

from ai_smartledger import db, router, telemetry
from ai_smartledger.agents import fallback_agent
from ai_smartledger.agents import react_agent as agent_mod
from ai_smartledger.tools import ask_clarify, instrument_tool, make_tools
from ai_smartledger.tools.builtin import admin, ledgers, members, transactions


@pytest.fixture
def iso(monkeypatch, tmp_path):
    """每个测试独立的临时库；禁止碰生产 ledger.db。"""
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "t.db")
    db.init()
    return tmp_path / "t.db"


@pytest.fixture(autouse=True)
def _clean_trace():
    token = telemetry.set_trace("", "")
    yield
    telemetry.reset_trace(token)


# ──────────────────────────── fake OpenAI ────────────────────────────

def _openai_response(content='{"intent": "chat"}', prompt=12, completion=5):
    message = SimpleNamespace(content=content, tool_calls=None)
    return SimpleNamespace(
        choices=[SimpleNamespace(message=message)],
        usage=SimpleNamespace(
            prompt_tokens=prompt, completion_tokens=completion
        ),
    )


def _fake_client(response=None, error=None):
    def create(**kwargs):
        if error is not None:
            raise error
        return response

    return SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=create))
    )


def _patch_llm(monkeypatch, client):
    monkeypatch.setattr(fallback_agent, "_get_client", lambda: client)
    monkeypatch.setattr(fallback_agent, "_model", lambda: "fake-model")


def _llm_rows():
    with db._connect() as conn:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM llm_calls ORDER BY id"
        ).fetchall()]


def _tool_rows():
    with db._connect() as conn:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM tool_calls ORDER BY id"
        ).fetchall()]


# ──────────────────────────── 1/2: llm_create via dispatch ────────────────────────────

def test_dispatch_message_records_tokens(iso, monkeypatch):
    client = _fake_client(_openai_response('{"intent": "chat"}', 12, 5))
    _patch_llm(monkeypatch, client)
    token = telemetry.set_trace("trace-1", "openid-1")

    assert fallback_agent.dispatch_message("你好", "status") == {"intent": "chat"}

    rows = _llm_rows()
    assert len(rows) == 1
    row = rows[0]
    assert row["purpose"] == "dispatch"
    assert row["model"] == "fake-model"
    assert row["prompt_tokens"] == 12
    assert row["completion_tokens"] == 5
    assert row["latency_ms"] >= 0
    assert row["ok"] == 1
    # trace context 自动注入
    assert row["trace_id"] == "trace-1"
    assert row["openid"] == "openid-1"
    assert row["ts"].endswith("+08:00")
    telemetry.reset_trace(token)


def test_dispatch_message_failure_recorded_and_still_returns_empty(iso, monkeypatch):
    _patch_llm(monkeypatch, _fake_client(error=RuntimeError("boom")))

    assert fallback_agent.dispatch_message("你好", "status") == {}

    rows = _llm_rows()
    assert len(rows) == 1
    assert rows[0]["purpose"] == "dispatch"
    assert rows[0]["ok"] == 0
    assert "RuntimeError: boom" in rows[0]["error"]
    assert rows[0]["prompt_tokens"] == 0


# ──────────────────────────── 3: callback ────────────────────────────

def test_callback_records_tokens_and_error(iso):
    handler = telemetry.MetricsCallbackHandler()

    run_id = uuid.uuid4()
    handler.on_chat_model_start(
        {"name": "ChatOpenAI", "kwargs": {"model": "lc-model"}},
        [[HumanMessage("hi")]],
        run_id=run_id,
    )
    response = LLMResult(
        generations=[[ChatGeneration(message=AIMessage(content="hey"))]],
        llm_output={
            "token_usage": {"prompt_tokens": 7, "completion_tokens": 3},
            "model_name": "lc-model",
        },
    )
    handler.on_llm_end(response, run_id=run_id)

    rows = _llm_rows()
    assert len(rows) == 1
    row = rows[0]
    assert row["purpose"] == "agent_llm"
    assert row["model"] == "lc-model"
    assert row["prompt_tokens"] == 7
    assert row["completion_tokens"] == 3
    assert row["latency_ms"] >= 0
    assert row["ok"] == 1

    err_run = uuid.uuid4()
    handler.on_llm_start({"kwargs": {"model": "lc-model"}}, ["x"], run_id=err_run)
    handler.on_llm_error(ValueError("kaboom"), run_id=err_run)

    rows = _llm_rows()
    assert len(rows) == 2
    assert rows[1]["purpose"] == "agent_llm"
    assert rows[1]["ok"] == 0
    assert "ValueError: kaboom" in rows[1]["error"]


def test_callback_usage_metadata_fallback(iso):
    """llm_output 缺失时从 generations[0][0].message.usage_metadata 取 token。"""
    handler = telemetry.MetricsCallbackHandler()
    run_id = uuid.uuid4()
    handler.on_chat_model_start({}, [[HumanMessage("hi")]], run_id=run_id)
    response = LLMResult(
        generations=[[ChatGeneration(message=AIMessage(
            content="hey",
            usage_metadata={
                "input_tokens": 9,
                "output_tokens": 4,
                "total_tokens": 13,
            },
        ))]],
        llm_output=None,
    )
    handler.on_llm_end(response, run_id=run_id)

    row = _llm_rows()[0]
    assert row["prompt_tokens"] == 9
    assert row["completion_tokens"] == 4
    assert row["ok"] == 1


# ──────────────────────────── 4: instrument_tool ────────────────────────────

def _make_tool(func, name="fake"):
    return StructuredTool.from_function(
        func=func, name=name, description="原始描述"
    )


def test_instrument_tool_ok_and_schema_preserved(iso):
    def ok(x: str) -> str:
        return "ok"

    original = _make_tool(ok)
    wrapped = instrument_tool(original, "o1")

    assert wrapped.name == original.name
    assert wrapped.description == original.description
    assert wrapped.args_schema is original.args_schema
    assert wrapped.args == original.args
    assert wrapped.invoke({"x": "a"}) == "ok"

    rows = _tool_rows()
    assert len(rows) == 1
    assert rows[0]["tool"] == "fake"
    assert rows[0]["openid"] == "o1"
    assert rows[0]["ok"] == 1
    assert rows[0]["latency_ms"] >= 0


def test_instrument_tool_failure_prefix(iso):
    def fail(x: str) -> str:
        return "操作失败：x"

    wrapped = instrument_tool(_make_tool(fail), "o1")
    assert wrapped.invoke({"x": "a"}) == "操作失败：x"
    assert _tool_rows()[0]["ok"] == 0


@pytest.mark.parametrize("text", [
    "记账失败：第 1 笔金额无效",
    "没记上，请重试",
    "没有要记的账目：transactions 为空。",
    "你还没有加入任何账本，请先创建或加入一个账本。",
    "昵称不能为空，请重新设置",
    "该昵称已被占用，请换一个",
    "该账本不存在",
    "请告诉我要切换到哪个账本",
    "没有编号为 #9 的账本",
    "你还没有加入叫「家用」的账本",
])
def test_instrument_tool_failure_markers(iso, text):
    wrapped = instrument_tool(_make_tool(lambda x: text), "o1")
    wrapped.invoke({"x": "a"})
    assert _tool_rows()[0]["ok"] == 0


def test_instrument_tool_candidate_list_is_not_failure(iso):
    """重名候选是正常澄清结果，不应计入失败。"""
    text = "你有 2 个叫「家用」的账本，回复编号选择：\n· #1 家用\n· #2 家用"
    wrapped = instrument_tool(_make_tool(lambda x: text), "o1")
    wrapped.invoke({"x": "a"})
    assert _tool_rows()[0]["ok"] == 1


def test_instrument_tool_preserves_non_default_attrs(iso):
    original = StructuredTool.from_function(
        func=lambda x: "ok", name="f", description="d",
        return_direct=True, tags=["t"], metadata={"k": 1},
    )
    wrapped = instrument_tool(original, "o")
    assert wrapped.return_direct is True
    assert wrapped.tags == ["t"]
    assert wrapped.metadata == {"k": 1}


def test_instrument_tool_exception_reraised(iso):
    def boom(x: str) -> str:
        raise ValueError("kaboom")

    wrapped = instrument_tool(_make_tool(boom), "o1")
    with pytest.raises(ValueError, match="kaboom"):
        wrapped.invoke({"x": "a"})

    rows = _tool_rows()
    assert len(rows) == 1
    assert rows[0]["ok"] == 0
    # 异常 message 可能带用户入参：只记类型，不记原文。
    assert rows[0]["error"] == "ValueError"


# ──────────────────────────── 5: make_tools ────────────────────────────

def test_make_tools_17_names_unchanged(iso):
    raw = [
        *transactions.build("x"),
        *ledgers.build("x"),
        *members.build("x"),
        *admin.build("x"),
        ask_clarify,
    ]
    wrapped = make_tools("x")

    assert len(raw) == 17
    assert len(wrapped) == 17
    assert [t.name for t in wrapped] == [t.name for t in raw]
    # 模块级共享工具不能被原地改写（否则多次 make_tools 会重复包装）
    assert ask_clarify.func is raw[-1].func
    assert make_tools("x")[-1].name == "ask_clarify"

    # 包装后的 ask_clarify 行为不变
    assert wrapped[-1].invoke({"question": "金额多少"}) == "<澄清> 金额多少"
    assert _tool_rows()[-1]["tool"] == "ask_clarify"
    assert _tool_rows()[-1]["ok"] == 1


# ──────────────────────────── 5b: trace 关联（LLM + 工具） ────────────────────────────

def test_trace_links_llm_and_tool_spans(iso):
    """set_trace 后，callback 与工具包装落库的 span 必须带同一个 trace_id。"""
    token = telemetry.set_trace("trace-link", "o-link")
    try:
        wrapped = instrument_tool(_make_tool(lambda x: "ok"), "o-link")
        wrapped.invoke({"x": "a"})

        handler = telemetry.MetricsCallbackHandler()
        run_id = uuid.uuid4()
        handler.on_chat_model_start({}, [[HumanMessage("hi")]], run_id=run_id)
        handler.on_llm_end(LLMResult(
            generations=[[ChatGeneration(message=AIMessage(content="hey"))]],
            llm_output={"token_usage": {"prompt_tokens": 1, "completion_tokens": 1}},
        ), run_id=run_id)
    finally:
        telemetry.reset_trace(token)

    assert _tool_rows()[0]["trace_id"] == "trace-link"
    assert _llm_rows()[0]["trace_id"] == "trace-link"


def test_process_message_tool_and_llm_share_one_trace(iso, monkeypatch):
    """同一条用户消息产生的工具 span 与 LLM span 共享同一个非空 trace_id。"""
    def fake_run(openid, content):
        instrument_tool(_make_tool(lambda x: "ok"), openid).invoke({"x": "a"})
        telemetry.record_llm_call(
            purpose="agent_llm", model="fake", prompt_tokens=1,
            completion_tokens=1, latency_ms=1, ok=True,
        )
        return "reply"

    monkeypatch.setattr(agent_mod, "run_agent", fake_run)

    assert router.process_message("o-e2e", "hi") == "reply"
    tool = _tool_rows()[0]
    llm = _llm_rows()[0]
    assert tool["trace_id"]
    assert tool["trace_id"] == llm["trace_id"]


# ──────────────────────────── 6: router trace ────────────────────────────

def test_router_sets_trace_during_run_and_resets_after(iso, monkeypatch):
    seen = {}

    def fake_run(openid, content):
        seen["trace_id"] = telemetry.get_trace_id()
        seen["openid"] = telemetry.get_openid()
        return "reply"

    monkeypatch.setattr(agent_mod, "run_agent", fake_run)

    assert router.process_message("o1", "hi") == "reply"
    assert seen["trace_id"]
    assert seen["openid"] == "o1"
    assert telemetry.get_trace_id() == ""
    assert telemetry.get_openid() == ""


def test_router_resets_trace_on_exception(iso, monkeypatch):
    def boom(openid, content):
        raise RuntimeError("agent crashed")

    monkeypatch.setattr(agent_mod, "run_agent", boom)

    with pytest.raises(RuntimeError, match="agent crashed"):
        router.process_message("o1", "hi")
    assert telemetry.get_trace_id() == ""
    assert telemetry.get_openid() == ""


# ──────────────────────────── 7: 采集失败隔离 ────────────────────────────

def test_metric_write_failure_does_not_break_business(iso, monkeypatch):
    def boom(**kwargs):
        raise RuntimeError("metrics db down")

    monkeypatch.setattr(db.metrics, "record_llm_call", boom)
    client = _fake_client(_openai_response('{"intent": "record"}'))
    _patch_llm(monkeypatch, client)

    # 采集写入必然抛异常，但 llm_create / record_llm_call 必须吞掉
    assert fallback_agent.dispatch_message("午饭35", "status") == {"intent": "record"}
