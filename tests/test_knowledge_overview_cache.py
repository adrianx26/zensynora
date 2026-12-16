from __future__ import annotations

from pathlib import Path


def _note(permalink: str):
    from myclaw.knowledge.parser import parse_note_text

    text = (
        "---\n"
        f'title: "{permalink.title()}"\n'
        f"permalink: {permalink}\n"
        "---\n\n"
        f"# {permalink.title()}\n\n"
        f"- [fact] A fact about {permalink}\n"
        f"- related_to [[Other]]\n"
    )
    return parse_note_text(text, Path(f"{permalink}.md"))


def test_materialized_overview_tracks_revision_and_counters(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr("myclaw.knowledge.overview_cache.schedule_refresh", lambda *a, **k: True)
    from myclaw.knowledge import overview_cache
    from myclaw.knowledge.db import KnowledgeDB

    with KnowledgeDB("default") as db:
        db.sync_entity_from_note(_note("one"))
        db.sync_entity_from_note(_note("other"))

    before = overview_cache.current_revision("default")
    snapshot = overview_cache.refresh_now("default")
    response, unchanged = overview_cache.get_overview("default")

    assert unchanged is False
    assert response["cache_status"] == "fresh"
    assert response["revision"] == before
    assert response["cached_revision"] == before
    assert response["generation_ms"] >= 0
    assert snapshot["totals"]["notes"] == 2
    assert overview_cache.counters("default")["notes"] == 2
    assert overview_cache.counters("default")["facts"] == 2
    assert overview_cache.counters("default")["links"] >= 1

    _empty, reuse = overview_cache.get_overview(
        "default",
        known_revision=before,
    )
    assert reuse is True

    with KnowledgeDB("default") as db:
        db.sync_entity_from_note(_note("third"))

    stale, reuse = overview_cache.get_overview("default")
    assert reuse is False
    assert stale["stale"] is True
    assert stale["cached_revision"] == before
    assert stale["revision"] > before
    assert overview_cache.counters("default")["notes"] == 3


def test_overview_sections_keep_metadata_small(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr("myclaw.knowledge.overview_cache.schedule_refresh", lambda *a, **k: True)
    from myclaw.knowledge import overview_cache
    from myclaw.knowledge.db import KnowledgeDB

    with KnowledgeDB("default") as db:
        db.sync_entity_from_note(_note("one"))
    overview_cache.refresh_now("default")

    summary, _ = overview_cache.get_overview("default", section="summary")
    analytics, _ = overview_cache.get_overview("default", section="analytics")

    assert "totals" in summary and "growth" not in summary
    assert "growth" in analytics and "totals" not in analytics
    assert summary["revision"] == analytics["revision"]
    assert "generation_ms" in summary
