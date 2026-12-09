"""A4 可观测性：LLM / 工具调用指标的写入与汇总查询。

只记录元数据（purpose / model / token / 耗时 / 成败），不记录消息正文或工具入参。
所有查询使用参数化 SQL；`since` 也作为参数传入。
"""
import math
import sqlite3
from datetime import datetime
from pathlib import Path

from . import SHANGHAI, _connect


def _now_iso() -> str:
    """当前时间，ISO8601 带 +08:00。"""
    return datetime.now(SHANGHAI).isoformat()


def _connect_ro() -> sqlite3.Connection:
    """只读连接：不设 WAL、不改 journal mode，报告脚本不会修改目标库。

    DB_PATH 在调用时动态读取，保证测试 monkeypatch 生效。
    """
    from . import DB_PATH

    uri = Path(DB_PATH).resolve().as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only=ON")
    return conn


def _window(since: str | None) -> tuple[str, list]:
    """返回 WHERE 片段与参数列表（since 为空则不加过滤）。"""
    if since:
        return " WHERE ts >= ?", [since]
    return "", []


def _p95(sorted_latencies: list[int]) -> int:
    """nearest-rank p95：升序后取 max(0, ceil(0.95*n)-1)；空数据为 0。"""
    n = len(sorted_latencies)
    if n == 0:
        return 0
    idx = max(0, math.ceil(0.95 * n) - 1)
    return int(sorted_latencies[idx])


def record_llm_call(
    *,
    ts: str,
    trace_id: str = "",
    openid: str = "",
    purpose: str,
    model: str = "",
    prompt_tokens: int = 0,
    completion_tokens: int = 0,
    latency_ms: int = 0,
    ok: bool = True,
    error: str = "",
) -> None:
    """写入一条 LLM 调用 span。ok 以 1/0 落库。"""
    with _connect() as conn:
        conn.execute(
            "INSERT INTO llm_calls (ts, trace_id, openid, purpose, model, "
            "prompt_tokens, completion_tokens, latency_ms, ok, error) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                ts,
                trace_id or "",
                openid or "",
                purpose,
                model or "",
                int(prompt_tokens or 0),
                int(completion_tokens or 0),
                int(latency_ms or 0),
                int(bool(ok)),
                error or "",
            ),
        )


def record_tool_call(
    *,
    ts: str,
    trace_id: str = "",
    openid: str = "",
    tool: str,
    latency_ms: int = 0,
    ok: bool = True,
    error: str = "",
) -> None:
    """写入一条工具调用 span。ok 以 1/0 落库。"""
    with _connect() as conn:
        conn.execute(
            "INSERT INTO tool_calls (ts, trace_id, openid, tool, latency_ms, ok, error) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                ts,
                trace_id or "",
                openid or "",
                tool,
                int(latency_ms or 0),
                int(bool(ok)),
                error or "",
            ),
        )


def summary(since: str | None = None) -> dict:
    """汇总窗口内 LLM / 工具调用指标。空库返回全 0，不抛异常。"""
    where, where_args = _window(since)

    with _connect_ro() as conn:
        conn.execute("BEGIN")  # 读事务：多条 SELECT 使用同一快照
        llm = conn.execute(
            "SELECT COUNT(*) AS calls, "
            "COALESCE(SUM(CASE WHEN ok = 0 THEN 1 ELSE 0 END), 0) AS failures, "
            "COALESCE(AVG(latency_ms), 0) AS avg_latency_ms, "
            "COALESCE(SUM(prompt_tokens), 0) AS prompt_tokens, "
            "COALESCE(SUM(completion_tokens), 0) AS completion_tokens "
            "FROM llm_calls" + where,
            where_args,
        ).fetchone()

        latencies = [
            int(r["latency_ms"])
            for r in conn.execute(
                "SELECT latency_ms FROM llm_calls" + where + " ORDER BY latency_ms ASC",
                where_args,
            ).fetchall()
        ]

        tools = conn.execute(
            "SELECT COUNT(*) AS calls, "
            "COALESCE(SUM(CASE WHEN ok = 0 THEN 1 ELSE 0 END), 0) AS failures, "
            "COALESCE(AVG(latency_ms), 0) AS avg_latency_ms "
            "FROM tool_calls" + where,
            where_args,
        ).fetchone()

        # trace 数：LLM 与工具 span 的 trace_id 并集（空 trace_id 不算一条真实 trace）
        trace_cond = " WHERE COALESCE(trace_id, '') != ''"
        if since:
            trace_cond = (
                " WHERE ts >= ? AND COALESCE(trace_id, '') != ''"
            )
            trace_args = [since, since]
        else:
            trace_args = []
        traces = conn.execute(
            "SELECT COUNT(*) AS n FROM ("
            "SELECT trace_id FROM llm_calls" + trace_cond + " "
            "UNION "
            "SELECT trace_id FROM tool_calls" + trace_cond + ")",
            trace_args,
        ).fetchone()["n"]

        by_purpose = [
            {
                "purpose": r["purpose"],
                "calls": int(r["calls"]),
                "failures": int(r["failures"]),
                "avg_latency_ms": float(r["avg_latency_ms"] or 0.0),
                "total_tokens": int(r["total_tokens"] or 0),
            }
            for r in conn.execute(
                "SELECT purpose, COUNT(*) AS calls, "
                "COALESCE(SUM(CASE WHEN ok = 0 THEN 1 ELSE 0 END), 0) AS failures, "
                "COALESCE(AVG(latency_ms), 0) AS avg_latency_ms, "
                "COALESCE(SUM(COALESCE(prompt_tokens, 0) + "
                "COALESCE(completion_tokens, 0)), 0) AS total_tokens "
                "FROM llm_calls" + where + " "
                "GROUP BY purpose ORDER BY calls DESC, purpose ASC",
                where_args,
            ).fetchall()
        ]

    prompt_tokens = int(llm["prompt_tokens"] or 0)
    completion_tokens = int(llm["completion_tokens"] or 0)
    return {
        "window": {"since": since, "until": _now_iso()},
        "llm": {
            "calls": int(llm["calls"]),
            "failures": int(llm["failures"]),
            "avg_latency_ms": float(llm["avg_latency_ms"] or 0.0),
            "p95_latency_ms": _p95(latencies),
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": prompt_tokens + completion_tokens,
        },
        "tools": {
            "calls": int(tools["calls"]),
            "failures": int(tools["failures"]),
            "avg_latency_ms": float(tools["avg_latency_ms"] or 0.0),
        },
        "traces": int(traces or 0),
        "by_purpose": by_purpose,
    }


def top_failing_tools(limit: int = 3, since: str | None = None) -> list[dict]:
    """失败次数最多的工具（仅含至少一次失败），failures 降序。"""
    if limit is not None and limit <= 0:
        return []
    where, args = _window(since)
    sql = (
        "SELECT tool, COUNT(*) AS calls, "
        "COALESCE(SUM(CASE WHEN ok = 0 THEN 1 ELSE 0 END), 0) AS failures "
        "FROM tool_calls" + where + " "
        "GROUP BY tool "
        "HAVING SUM(CASE WHEN ok = 0 THEN 1 ELSE 0 END) > 0 "
        "ORDER BY failures DESC, tool ASC "
        "LIMIT ?"
    )
    with _connect_ro() as conn:
        rows = conn.execute(sql, [*args, int(limit)]).fetchall()
    out = []
    for r in rows:
        calls = int(r["calls"])
        failures = int(r["failures"])
        out.append({
            "tool": r["tool"],
            "calls": calls,
            "failures": failures,
            "failure_rate": (failures / calls) if calls else 0.0,
        })
    return out


def slowest_traces(limit: int = 10, since: str | None = None) -> list[dict]:
    """按 span 总耗时降序的 trace（LLM + 工具），空 trace_id 不计入。

    trace 表示一次完整用户消息，因此耗时/失败/token 聚合两类 span。
    """
    if limit is not None and limit <= 0:
        return []
    where, args = _window(since)
    sql = (
        "WITH spans AS ("
        " SELECT trace_id, latency_ms, "
        "COALESCE(prompt_tokens, 0) + COALESCE(completion_tokens, 0) AS tokens, ok "
        "FROM llm_calls" + where +
        " UNION ALL"
        " SELECT trace_id, latency_ms, 0 AS tokens, ok FROM tool_calls" + where +
        ") "
        "SELECT trace_id, COUNT(*) AS calls, "
        "COALESCE(SUM(latency_ms), 0) AS latency_ms, "
        "COALESCE(SUM(tokens), 0) AS total_tokens, "
        "COALESCE(SUM(CASE WHEN ok = 0 THEN 1 ELSE 0 END), 0) AS failures "
        "FROM spans WHERE COALESCE(trace_id, '') != '' "
        "GROUP BY trace_id "
        "ORDER BY latency_ms DESC, trace_id ASC "
        "LIMIT ?"
    )
    with _connect_ro() as conn:
        rows = conn.execute(sql, [*args, *args, int(limit)]).fetchall()
    return [
        {
            "trace_id": r["trace_id"],
            "calls": int(r["calls"]),
            "latency_ms": int(r["latency_ms"] or 0),
            "total_tokens": int(r["total_tokens"] or 0),
            "failures": int(r["failures"]),
        }
        for r in rows
    ]
