"""A4 数据层：llm_calls / tool_calls 写入与汇总查询。"""
import pathlib

import pytest

import ai_smartledger.db as db


TS = "2026-12-01T10:00:00+08:00"
OLD_TS = "2026-11-01T10:00:00+08:00"


@pytest.fixture
def iso(monkeypatch, tmp_path):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "t.db")
    db.init()


def _seed_main() -> None:
    """5 条 LLM（latency 10/20/30/40/50）+ 6 条工具。"""
    # llm: calls=5, failures=1, tokens 150/75
    db.metrics.record_llm_call(
        ts=TS, trace_id="t1", openid="o1", purpose="chat", model="m",
        prompt_tokens=10, completion_tokens=5, latency_ms=10, ok=True,
    )
    db.metrics.record_llm_call(
        ts=TS, trace_id="t1", openid="o1", purpose="chat", model="m",
        prompt_tokens=20, completion_tokens=10, latency_ms=20, ok=False,
        error="boom",
    )
    db.metrics.record_llm_call(
        ts=TS, trace_id="t2", openid="o1", purpose="extract", model="m",
        prompt_tokens=30, completion_tokens=15, latency_ms=30, ok=True,
    )
    db.metrics.record_llm_call(
        ts=TS, trace_id="", openid="o1", purpose="extract", model="m",
        prompt_tokens=40, completion_tokens=20, latency_ms=40, ok=True,
    )
    db.metrics.record_llm_call(
        ts=TS, trace_id="t3", openid="o1", purpose="dispatch", model="m",
        prompt_tokens=50, completion_tokens=25, latency_ms=50, ok=True,
    )

    # tools: calls=6, failures=3
    db.metrics.record_tool_call(ts=TS, trace_id="t1", openid="o1", tool="add",
                                latency_ms=5, ok=True)
    db.metrics.record_tool_call(ts=TS, trace_id="t1", openid="o1", tool="add",
                                latency_ms=7, ok=False, error="bad")
    db.metrics.record_tool_call(ts=TS, trace_id="t2", openid="o1", tool="query",
                                latency_ms=3, ok=True)
    db.metrics.record_tool_call(ts=TS, trace_id="t2", openid="o1", tool="query",
                                latency_ms=9, ok=False, error="bad")
    db.metrics.record_tool_call(ts=TS, trace_id="t2", openid="o1", tool="query",
                                latency_ms=11, ok=False, error="bad")
    db.metrics.record_tool_call(ts=TS, trace_id="", openid="o1", tool="other",
                                latency_ms=2, ok=True)


def test_summary_empty_db(iso):
    s = db.metrics.summary()
    assert s["llm"] == {
        "calls": 0, "failures": 0, "avg_latency_ms": 0.0,
        "p95_latency_ms": 0, "prompt_tokens": 0,
        "completion_tokens": 0, "total_tokens": 0,
    }
    assert s["tools"] == {"calls": 0, "failures": 0, "avg_latency_ms": 0.0}
    assert s["traces"] == 0
    assert s["by_purpose"] == []
    assert s["window"]["since"] is None
    assert s["window"]["until"].endswith("+08:00")


def test_summary_aggregates(iso):
    _seed_main()
    s = db.metrics.summary()

    llm = s["llm"]
    assert llm["calls"] == 5
    assert llm["failures"] == 1
    assert llm["avg_latency_ms"] == pytest.approx(30.0)
    assert llm["p95_latency_ms"] == 50  # nearest-rank: ceil(0.95*5)-1 = 4
    assert llm["prompt_tokens"] == 150
    assert llm["completion_tokens"] == 75
    assert llm["total_tokens"] == 225

    tools = s["tools"]
    assert tools["calls"] == 6
    assert tools["failures"] == 3
    assert tools["avg_latency_ms"] == pytest.approx(37 / 6)

    # t1/t2/t3；空 trace_id 不算一条真实 trace
    assert s["traces"] == 3

    assert s["by_purpose"] == [
        {"purpose": "chat", "calls": 2, "failures": 1,
         "avg_latency_ms": pytest.approx(15.0), "total_tokens": 45},
        {"purpose": "extract", "calls": 2, "failures": 0,
         "avg_latency_ms": pytest.approx(35.0), "total_tokens": 105},
        {"purpose": "dispatch", "calls": 1, "failures": 0,
         "avg_latency_ms": pytest.approx(50.0), "total_tokens": 75},
    ]


def test_p95_nearest_rank_single_and_two(iso):
    db.metrics.record_llm_call(ts=TS, purpose="chat", latency_ms=7)
    assert db.metrics.summary()["llm"]["p95_latency_ms"] == 7
    db.metrics.record_llm_call(ts=TS, purpose="chat", latency_ms=9)
    # n=2: ceil(1.9)-1 = 1 -> 9
    assert db.metrics.summary()["llm"]["p95_latency_ms"] == 9


def test_top_failing_tools(iso):
    _seed_main()
    rows = db.metrics.top_failing_tools()
    assert [r["tool"] for r in rows] == ["query", "add"]
    assert rows[0] == {
        "tool": "query", "calls": 3, "failures": 2,
        "failure_rate": pytest.approx(2 / 3),
    }
    assert rows[1] == {
        "tool": "add", "calls": 2, "failures": 1,
        "failure_rate": pytest.approx(0.5),
    }
    assert [r["tool"] for r in db.metrics.top_failing_tools(limit=1)] == ["query"]
    assert db.metrics.top_failing_tools(limit=0) == []


def test_slowest_traces(iso):
    _seed_main()
    rows = db.metrics.slowest_traces()
    # span 总耗时（LLM+工具）：t2=53, t3=50, t1=42；空 trace_id 不计入。
    assert [r["trace_id"] for r in rows] == ["t2", "t3", "t1"]
    assert rows[0] == {
        "trace_id": "t2", "calls": 4, "latency_ms": 53,
        "total_tokens": 45, "failures": 2,
    }
    assert rows[1] == {
        "trace_id": "t3", "calls": 1, "latency_ms": 50,
        "total_tokens": 75, "failures": 0,
    }
    assert rows[2] == {
        "trace_id": "t1", "calls": 4, "latency_ms": 42,
        "total_tokens": 45, "failures": 2,
    }
    assert [r["trace_id"] for r in db.metrics.slowest_traces(limit=2)] == ["t2", "t3"]


def test_read_queries_do_not_change_journal_mode(iso):
    """报告/汇总走只读连接：不得把目标库的 journal mode 改回 WAL。"""
    import gc
    import sqlite3

    # db.init() 的写连接可能在引用环里等待 GC；先回收，避免 journal_mode 切换被锁。
    gc.collect()
    with sqlite3.connect(str(db.DB_PATH)) as conn:
        conn.execute("PRAGMA journal_mode=DELETE")
        conn.commit()
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "delete"

    db.metrics.summary()
    db.metrics.top_failing_tools()
    db.metrics.slowest_traces()

    with sqlite3.connect(str(db.DB_PATH)) as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "delete"


def test_since_filter(iso):
    _seed_main()
    # 窗口外的旧数据：计入全量，不计入 since 之后
    db.metrics.record_llm_call(
        ts=OLD_TS, trace_id="old", purpose="chat", latency_ms=999, ok=False,
    )
    db.metrics.record_tool_call(
        ts=OLD_TS, trace_id="old", tool="add", latency_ms=999, ok=False,
    )

    assert db.metrics.summary()["llm"]["calls"] == 6
    assert db.metrics.summary()["tools"]["calls"] == 7

    s = db.metrics.summary(since="2026-12-01T00:00:00+08:00")
    assert s["llm"]["calls"] == 5
    assert s["llm"]["failures"] == 1
    assert s["tools"]["calls"] == 6
    assert s["traces"] == 3
    assert [r["trace_id"] for r in db.metrics.slowest_traces(
        since="2026-12-01T00:00:00+08:00")] == ["t2", "t3", "t1"]

    # 旧数据的唯一失败工具不能出现在窗口内
    assert [r["tool"] for r in db.metrics.top_failing_tools(
        since="2026-12-01T00:00:00+08:00")] == ["query", "add"]
