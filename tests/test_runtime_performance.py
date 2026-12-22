"""Bounded runtime work without changing graph or conversation results."""

import asyncio
from types import SimpleNamespace

import pytest

from myclaw.swarm.models import AggregationMethod, SwarmTask
from myclaw.swarm.strategies import AggregationEngine, ParallelStrategy


def test_graph_paths_reuse_converging_neighbors_and_stop_at_hop_limit(tmp_path, monkeypatch):
    from myclaw.knowledge.db import KnowledgeDB
    from myclaw.knowledge.parser import Note, Relation
    from myclaw.knowledge.path_reasoning import find_paths

    path = tmp_path / "paths.db"
    with KnowledgeDB(db_path=path) as db, db.batch():
        for name, targets in (("s", ["a", "b"]), ("a", ["c"]), ("b", ["c"]),
                              ("c", ["t", "s"]), ("t", [])):
            db.sync_entity_from_note(Note(name=name, permalink=name, title=name, content="",
                                          relations=[Relation("uses", t) for t in targets]))
    lookups = []
    original = KnowledgeDB.get_entities_by_permalinks

    def counted(self, permalinks):
        lookups.append(tuple(permalinks))
        return original(self, permalinks)

    monkeypatch.setattr(KnowledgeDB, "get_entities_by_permalinks", counted)
    paths = find_paths("s", "t", max_hops=3, db_path=path, relation_filter={"uses"})
    assert [[s.target_permalink for s in p.steps] for p in paths] == [
        ["a", "c", "t"], ["b", "c", "t"],
    ]
    assert len(lookups) == 3
    assert find_paths("s", "t", max_hops=2, db_path=path) == []
    assert find_paths("s", "t", relation_filter={"unrelated"}, db_path=path) == []


@pytest.mark.asyncio
async def test_context_search_and_prompt_loading_overlap():
    from myclaw.agent_internals import build_message_context

    searching, loading = asyncio.Event(), asyncio.Event()

    async def search(*args):
        searching.set()
        await loading.wait()
        return "Evidence"

    async def prompt():
        loading.set()
        await searching.wait()
        return "System"

    async def preload(*args):
        return None

    tasks = []
    agent = SimpleNamespace(
        name="default", _skill_preloader=SimpleNamespace(predict_and_preload=preload),
        _track_preload=tasks.append, _search_knowledge_context=search,
        _load_system_prompt=prompt, _kb_gap_hint=lambda *a: "", _current_task_id=None,
    )
    result = await asyncio.wait_for(
        build_message_context(agent, "question", "default", None, [], "model"), 2)
    await asyncio.gather(*tasks)
    assert result == ([{"role": "system", "content": "System\n\nEvidence"}], True, "")


@pytest.mark.asyncio
async def test_swarm_agents_do_not_exhaust_one_shared_memory_pool():
    from myclaw.agent import Agent, MEMORY_SCOPE

    class Worker:
        _get_memory = Agent._get_memory

        def __init__(self, name):
            self.name = name
            self._memories = {}

        async def think(self, prompt, user_id, _depth):
            memory = await self._get_memory(user_id)
            await memory.add("user", self.name)
            return self.name

    workers = {f"worker-{i}": Worker(f"worker-{i}") for i in range(8)}
    strategy = ParallelStrategy(AggregationEngine(AggregationMethod.CONCATENATION), workers)
    token = MEMORY_SCOPE.set("channel")
    try:
        result = await asyncio.wait_for(strategy.execute(
            SwarmTask("task", "swarm", "work"), list(workers)), 5)
        assert all(r.success for r in result.individual_results.values())
        memories = [next(iter(w._memories.values())) for w in workers.values()]
        assert len({m.db for m in memories}) == 8
        assert MEMORY_SCOPE.get() == "channel"
    finally:
        MEMORY_SCOPE.reset(token)
        for worker in workers.values():
            for memory in worker._memories.values():
                await memory.close()


@pytest.mark.asyncio
async def test_swarm_worker_limit_is_shared_and_released_after_cancellation():
    active = peak = 0
    started, release = asyncio.Event(), asyncio.Event()

    class Worker:
        async def think(self, *args, **kwargs):
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            if active == 2:
                started.set()
            try:
                await release.wait()
                return "done"
            finally:
                active -= 1

    registry = {str(i): Worker() for i in range(4)}
    semaphore = asyncio.Semaphore(2)
    strategies = [
        ParallelStrategy(AggregationEngine(AggregationMethod.CONCATENATION), registry,
                         worker_semaphore=semaphore) for _ in range(2)
    ]
    tasks = [asyncio.create_task(s.execute(SwarmTask(str(i), str(i), "work"), list(registry)))
             for i, s in enumerate(strategies)]
    await asyncio.wait_for(started.wait(), 2)
    assert peak == 2
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    assert active == 0
    release.set()
    result = await asyncio.wait_for(
        strategies[0].execute(SwarmTask("retry", "swarm", "work"), list(registry)), 2)
    assert len(result.individual_results) == 4 and peak == 2


@pytest.mark.asyncio
async def test_direct_and_background_swarm_calls_share_admission_limit(tmp_path, monkeypatch):
    from myclaw.config import AppConfig
    from myclaw.swarm.models import SwarmConfig, SwarmStrategy
    from myclaw.swarm.orchestrator import SwarmOrchestrator
    from myclaw.swarm.storage import SwarmStorage

    config = AppConfig()
    config.swarm.max_concurrent_swarms = 1
    entered, release = asyncio.Event(), asyncio.Event()

    class Worker:
        async def think(self, *args, **kwargs):
            entered.set()
            await release.wait()
            return "done"

    storage = SwarmStorage(db_path=tmp_path / "swarm.db")
    orchestrator = SwarmOrchestrator({"worker": Worker()}, config, storage)
    swarm = SwarmConfig("test", SwarmStrategy.PARALLEL, ["worker"])
    first = await orchestrator.create_swarm(swarm)
    # Creation has a separate active-swarm limit; use another owner's swarm.
    second = await orchestrator.create_swarm(swarm, user_id="other")
    direct = asyncio.create_task(orchestrator.execute_task(first, "work"))
    await asyncio.wait_for(entered.wait(), 2)
    background_id = await orchestrator.execute_task_async(second, "work")
    background = orchestrator._active_executions[background_id]
    await asyncio.sleep(0)
    assert storage.get_swarm(second).status.value == "pending"
    direct.cancel()
    with pytest.raises(asyncio.CancelledError):
        await direct
    assert storage.get_swarm(first).status.value == "terminated"
    release.set()
    result = await asyncio.wait_for(background, 2)
    assert result.final_result and storage.get_swarm(second).status.value == "completed"
