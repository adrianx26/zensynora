"""Offline runtime workloads. Run with ``python -m eval.runtime_benchmarks``."""

from __future__ import annotations

import argparse
import asyncio
import cProfile
import json
import logging
import os
import platform
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import patch


def summary(samples: list[float]) -> dict:
    ordered = sorted(samples)
    return {
        "samples": len(samples),
        "median_ms": round(statistics.median(samples) * 1000, 3),
        "p95_ms": round(ordered[min(len(ordered) - 1, int(len(ordered) * .95))] * 1000, 3),
    }


def measure(fn, repeats: int = 1) -> dict:
    samples = []
    for _ in range(repeats):
        started = time.perf_counter()
        fn()
        samples.append(time.perf_counter() - started)
    return summary(samples)


def knowledge_workload(notes: int) -> dict:
    from myclaw.knowledge import distill, storage
    from myclaw.knowledge.db import KnowledgeDB
    from myclaw.knowledge.path_reasoning import find_paths
    from myclaw.knowledge.sync import sync_knowledge

    distill.set_options(distill=False)
    folder = storage.get_knowledge_dir("default")
    for i in range(notes):
        links = "".join(
            f"- links_to [[note-{j}]]\n" for j in range(i + 1, min(i + 4, notes))
        )
        (folder / f"note-{i}.md").write_text(
            f"---\ntitle: Note {i}\npermalink: note-{i}\n---\n\n"
            f"# Note {i}\n\nDatabase indexing topic{i % 37} and backup operations.\n"
            + "A local knowledge workload with searchable Markdown evidence. " * 8
            + f"\n\n## Observations\n- [fact] Service {i} uses port {8000 + i}.\n"
            + f"\n## Relations\n{links}",
            encoding="utf-8",
        )
    out = {"notes": notes}
    print(f"Indexing {notes} notes", file=sys.stderr, flush=True)
    out["initial_index"] = measure(lambda: sync_knowledge())
    with KnowledgeDB() as db:
        assert db.get_stats()["entities"] == notes
    out["unchanged_sync"] = measure(lambda: sync_knowledge(), 3)
    print("Incremental indexing, search and graph", file=sys.stderr, flush=True)
    for i in range(min(250, notes)):
        path = folder / f"note-{i}.md"
        with path.open("a", encoding="utf-8") as file:
            file.write("\nIncrementally updated evidence.\n")
    updates = []
    out["incremental_index"] = measure(lambda: updates.append(sync_knowledge()))
    assert updates[-1]["updated"] == min(250, notes) and updates[-1]["errors"] == 0
    out["fts_search"] = measure(lambda: storage.search_notes("database topic7", limit=10), 20)
    lookups = 0
    original = KnowledgeDB.get_entities_by_permalinks

    def counted(self, permalinks):
        nonlocal lookups
        lookups += 1
        return original(self, permalinks)

    def paths():
        assert find_paths("note-0", f"note-{notes - 1}", max_hops=7) == []

    with patch.object(KnowledgeDB, "get_entities_by_permalinks", counted):
        out["converging_graph_paths"] = measure(paths, 3)
    out["graph_entity_batches_per_search"] = lookups // 3
    return out


def assimilation_workload() -> dict:
    from myclaw.knowledge.ingest import Document, Section, assimilate, write_document_notes

    print("Assimilating local documentation", file=sys.stderr, flush=True)
    source = Path(__file__).resolve().parents[1] / "docs" / "runtime_loops.md"
    text = source.read_text(encoding="utf-8")
    doc = Document(
        title="Local runtime documentation", source="benchmark-runtime.md", kind="text",
        sections=[Section(f"Runtime section {i}", text[:3500], key=f"part-{i}") for i in range(30)],
    )
    results = []
    initial = measure(lambda: results.append(write_document_notes(doc, max_notes=100)))
    assert results[-1].count("created") > 0
    unchanged = measure(lambda: results.append(write_document_notes(doc, max_notes=100)), 3)
    assert results[-1].count("created") == 0
    file_results = []
    source = Path.home() / "runtime-source.md"
    source.write_text(text, encoding="utf-8")

    def ingest_file():
        file_results.append(assimilate(str(source), max_notes=100, trusted=True))

    local_initial = measure(ingest_file)
    assert file_results[-1].count("created") > 0
    local_unchanged = measure(ingest_file, 3)
    assert file_results[-1].count("created") == 0
    return {
        "sections": 30, "initial": initial, "unchanged": unchanged,
        "local_file": {"bytes": source.stat().st_size, "notes": len(file_results[0].notes),
                       "initial": local_initial, "unchanged": local_unchanged},
    }


async def chat_workload(workers: int) -> dict:
    from myclaw.agent import Agent
    from myclaw.config import AppConfig
    from myclaw.memory import AsyncSQLitePool
    from myclaw.swarm.models import AggregationMethod, SwarmTask
    from myclaw.swarm.strategies import AggregationEngine, ParallelStrategy
    from myclaw.tools import TOOLS
    from myclaw.tools import core

    print("Multi-agent think and stream_think (fixture provider)", file=sys.stderr, flush=True)
    config = AppConfig()
    config.knowledge.auto_extract = False
    config.knowledge.extract_from_conversations = False
    config.agents.summarization_threshold = 10000
    active = peak = provider_calls = tool_calls = 0

    async def lookup(query: str) -> str:
        nonlocal tool_calls
        tool_calls += 1
        await asyncio.sleep(.01)
        return f"Local evidence for {query}."

    async def provider(messages, model, stream=False):
        nonlocal active, peak, provider_calls
        provider_calls += 1
        active += 1
        peak = max(peak, active)
        try:
            await asyncio.sleep(.02)
        finally:
            active -= 1
        if messages[-1]["role"] == "tool":
            return "The local evidence supports the indexing recommendation.", []
        calls = [
            {"id": f"call-{i}", "function": {
                "name": "benchmark_lookup", "arguments": {"query": f"topic-{i}"},
                "arguments_str": json.dumps({"query": f"topic-{i}"})}}
            for i in range(4)
        ]
        if stream:
            async def chunks():
                yield "Checking the local evidence."
            return chunks(), calls
        return "", calls

    registry = {}
    check = core._rate_limiter.acheck

    async def benchmark_limit(name):
        return await check(name, max_calls=100000)

    with patch("myclaw.backends.hardware.get_system_metrics", return_value={}), patch(
        "myclaw.backends.hardware.get_optimization_suggestions", return_value=[]
    ), patch.object(core._rate_limiter, "acheck", benchmark_limit), patch.dict(
        TOOLS, {"benchmark_lookup": {"func": lookup, "desc": "offline benchmark"}}
    ):
        for i in range(workers):
            agent = Agent(config, name=f"benchmark-{i}", system_prompt="Use the local tools.")
            agent._provider_chat = provider
            registry[agent.name] = agent
        strategy = ParallelStrategy(AggregationEngine(AggregationMethod.CONCATENATION), registry)
        durations = []
        timed_out = False
        try:
            for i in range(3):
                started = time.perf_counter()
                try:
                    result = await asyncio.wait_for(strategy.execute(
                        SwarmTask(f"bench-{i}", "bench", "Compare database indexing approaches."),
                        list(registry),
                    ), timeout=15)
                except asyncio.TimeoutError:
                    timed_out = True
                    print("Chat timed out after 15s", file=sys.stderr, flush=True)
                    break
                assert len(result.individual_results) == workers
                assert all(r.success for r in result.individual_results.values())
                durations.append(time.perf_counter() - started)
                print(f"Chat round {i + 1} finished", file=sys.stderr, flush=True)
            started = time.perf_counter()
            chunks = [c async for c in registry["benchmark-0"].stream_think(
                "Compare database indexing approaches.", user_id="benchmark-stream")]
            assert chunks
            streaming_ms = round((time.perf_counter() - started) * 1000, 3)
        finally:
            for agent in registry.values():
                if agent._pending_preloads:
                    await asyncio.gather(*agent._pending_preloads)
                await agent.close()
            await AsyncSQLitePool.close_all()
    return {
        "workers": workers, "think": summary(durations) if durations else None,
        "think_timed_out": timed_out, "timeout_seconds": 15, "stream_think_ms": streaming_ms,
        "peak_provider_calls": peak, "provider_calls": provider_calls, "tool_calls": tool_calls,
        "provider_latency_ms": 20, "tool_latency_ms": 10,
        "provider": "deterministic offline fixture; no inference or network",
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--notes", type=int, default=2000)
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--profile", type=Path, help="Optional cProfile output")
    parser.add_argument("--home", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.notes < 30 or args.workers < 1:
        parser.error("--notes must be >= 30 and --workers must be >= 1")
    logging.basicConfig(level=logging.ERROR)
    if args.home is None:
        # Cancellation deliberately retains lifecycle leases until process exit.
        # A parent owns the temporary home so Windows can remove it afterwards.
        with tempfile.TemporaryDirectory(prefix="zensynora-perf-") as home:
            command = [sys.executable, "-m", "eval.runtime_benchmarks", "--home", home,
                       "--notes", str(args.notes), "--workers", str(args.workers)]
            for name in ("output", "profile"):
                value = getattr(args, name)
                if value:
                    command.extend([f"--{name}", str(value.resolve())])
            subprocess.run(command, cwd=Path(__file__).resolve().parents[1], check=True)
        return
    home = str(args.home)
    os.environ.update(HOME=home, USERPROFILE=home, HF_HUB_OFFLINE="1",
                      TRANSFORMERS_OFFLINE="1", MYCLAW_ENV_FILE=str(args.home / "absent.env"))
    for name in ("MYCLAW_HOME", "ZENSYNORA_HOME", "MYCLAW_LOG_FILE", "MYCLAW_BACKUP_DIR"):
        os.environ.pop(name, None)
    profiler = cProfile.Profile()
    if args.profile:
        profiler.enable()
    with patch("myclaw.knowledge.semantic.enabled", return_value=False):
        results = {
            "python": platform.python_version(), "platform": platform.platform(),
            "sqlite": sqlite3.sqlite_version,
            "knowledge": knowledge_workload(args.notes),
            "assimilation": assimilation_workload(),
            "multi_agent": asyncio.run(chat_workload(args.workers)),
            "embeddings": "disabled; benchmark measures local lexical/index paths only",
        }
    if args.profile:
        profiler.disable()
        profiler.dump_stats(str(args.profile))
    from myclaw.agent import shutdown_kb_search_executor
    from myclaw.tools import core

    shutdown_kb_search_executor()
    if core._worker_pool_manager:
        asyncio.run(core._worker_pool_manager.shutdown())
    logging.shutdown()
    output = json.dumps(results, indent=2)
    if args.output:
        args.output.write_text(output + "\n", encoding="utf-8")
    print(output)


if __name__ == "__main__":
    main()
