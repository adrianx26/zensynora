"""Async tools behind lazy (sync) wrappers are awaited (2026-10-27).

`send_telegram_message` is registered lazily; the wrapper is a plain function,
so the executors ran it in a thread and returned the un-awaited coroutine:
nothing was sent and the agent saw "<coroutine object …>".
"""
import asyncio
import json

import pytest

from myclaw.tools import TOOLS
from myclaw.tools.core import ParallelToolExecutor


def test_parallel_executor_awaits_coroutine_from_sync_wrapper(monkeypatch):
    sent = []

    async def real(text: str) -> str:
        sent.append(text)
        return f"sent: {text}"

    def wrapper(**kw):  # like the lazy registry wrapper
        return real(**kw)

    monkeypatch.setitem(TOOLS, "fake_async_tool", {"func": wrapper, "desc": "test"})
    calls = [{"id": "1", "function": {"name": "fake_async_tool", "arguments": json.dumps({"text": "hi"})}}]
    out = asyncio.run(ParallelToolExecutor().execute_tools(calls))
    assert sent == ["hi"]
    assert "sent: hi" in str(out[0].get("result")) and "coroutine" not in str(out[0])


def test_send_telegram_message_wrapper_returns_awaitable_that_runs(monkeypatch):
    import inspect

    import myclaw.channels.telegram as tg

    async def fake(text: str, to: str = "") -> str:
        return "ok " + text

    monkeypatch.setattr(tg, "send_telegram_message", fake)
    res = TOOLS["send_telegram_message"]["func"](text="x")
    if inspect.isawaitable(res):
        res = asyncio.run(res)
    assert res == "ok x"


@pytest.mark.asyncio
async def test_parallel_reads_are_coalesced_only_within_one_dispatch(monkeypatch):
    executor = ParallelToolExecutor()
    seen = []

    async def run(call, user_id):
        seen.append((call["function"]["name"], user_id))
        await asyncio.sleep(0)
        return {"tool_name": call["function"]["name"], "success": True,
                "result": "evidence", "error": "", "duration": 0.0}

    monkeypatch.setattr(executor, "_execute_single_tool", run)
    calls = [
        {"function": {"name": name, "arguments": args}}
        for name, args in [("read_file", {"path": "a"}), ("read_file", '{"path":"a"}'),
                           ("write_file", {}), ("write_file", {})]
    ]
    out = await executor.execute_tools(calls, "alice")
    assert len(out) == 4 and all(r["success"] for r in out)
    assert seen.count(("read_file", "alice")) == 1
    assert seen.count(("write_file", "alice")) == 2
    await executor.execute_tools(calls[:1], "bob")
    await executor.execute_tools(calls[:1], "alice")
    assert len(seen) == 5


@pytest.mark.asyncio
async def test_parallel_timeout_keeps_completed_results_and_streams_progress(monkeypatch):
    import myclaw.events as events

    executor = ParallelToolExecutor(timeout=.05)
    ended = []
    cancelled = asyncio.Event()
    monkeypatch.setattr(events, "emit", lambda event: ended.append(event))

    async def run(call, user_id):
        name = call["function"]["name"]
        if name == "slow":
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()
        return {"tool_name": name, "success": True, "result": "done",
                "error": "", "duration": 0.0}

    monkeypatch.setattr(executor, "_execute_single_tool", run)
    task = asyncio.create_task(executor.execute_tools(
        [{"function": {"name": name}} for name in ("fast", "slow")]
    ))
    for _ in range(4):
        await asyncio.sleep(0)
    assert any(e["type"] == "tool_end" and e["tool"] == "fast" for e in ended)
    assert not task.done()
    results = await task
    assert results[0]["success"] and results[0]["result"] == "done"
    assert results[1]["tool_name"] == "slow" and "timed out" in results[1]["error"]
    assert cancelled.is_set()
