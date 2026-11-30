"""The assimilation reads the whole source and keeps only what it says (2026-11-30).

These tests cover the review of the assimilation process:

* every fact keeps the place it was read from (``source#locator``), so a note
  can be checked against the text — a fact with no source is not a source of
  truth;
* the elements are capped per category, so a long document keeps all its dates
  instead of losing them to a handful of names;
* the dated events become a timeline, and the names become entity notes;
* the model sees every chunk of the source, not its first 6 000 characters;
* a number, date, version or address the sources do not contain is dropped
  from the summary instead of being written into the base.
"""

from __future__ import annotations

import asyncio
import json

import pytest


@pytest.fixture()
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    (tmp_path / ".myclaw" / "knowledge" / "default").mkdir(parents=True)
    return tmp_path


def note(permalink: str, base: str = "default"):
    from myclaw.knowledge.storage import read_note

    return read_note(permalink, base)


# ── provenance ───────────────────────────────────────────────────────────────
def test_every_fact_keeps_the_place_it_was_read_from(home):
    """A fact written by the ingester comes back with its source and locator."""
    from myclaw.knowledge.ingest import Document, Section, write_document_notes

    doc = Document(title="NAS", source="https://example.com/nas", kind="web", sections=[
        Section("Setup", "Installed on 2026-11-05 by Adrian Popescu. It has 32 GB RAM.",
                key="setup")])
    r = write_document_notes(doc, "default")
    facts = {(o.category, o.content): o.provenance_path for o in note(r.overview.permalink).observations}
    assert facts[("date", "2026-11-05")] == "https://example.com/nas#setup@13"
    assert facts[("number", "32 GB")].startswith("https://example.com/nas#setup@")
    assert facts[("name", "Adrian Popescu")].startswith("https://example.com/nas#setup@")


def test_the_same_element_twice_is_one_fact_with_both_places(home):
    from myclaw.knowledge.ingest import Document, Section, write_document_notes

    doc = Document(title="Two", source="https://example.com/two", kind="web", sections=[
        Section("A", "Released on 2026-01-02.", key="a"),
        Section("B", "The release of 2026-01-02 was late.", key="b")])
    r = write_document_notes(doc, "default")
    dates = [o for o in note(r.overview.permalink).observations if o.category == "date"]
    assert len(dates) == 1
    assert "+1 more" in (dates[0].provenance_path or "")


# ── elements ─────────────────────────────────────────────────────────────────
def test_a_long_document_keeps_all_its_dates(home):
    """The cap is per category: sixty dates are not lost to a few names."""
    from myclaw.knowledge.ingest import Document, Section
    from myclaw.knowledge.ingest.formats import extract_elements

    text = "\n".join(f"Event {i} happened on 2026-01-{i % 28 + 1:02d}." for i in range(60))
    doc = Document(title="Log", source="log.txt", kind="text",
                   sections=[Section("all", text, key="all")])
    dates = [e for e in extract_elements(doc) if e.category == "date"]
    assert len(dates) >= 28


def test_dates_written_differently_are_one_element(home):
    from myclaw.knowledge.ingest import Document, Section
    from myclaw.knowledge.ingest.formats import extract_elements

    doc = Document(title="D", source="d.txt", kind="text", sections=[Section(
        "all", "On 2026-01-02 it shipped. Later, 2 Jan 2026 was repeated. "
               "And Jan 2, 2026 again.", key="all")])
    dates = [e for e in extract_elements(doc) if e.category == "date"]
    assert len(dates) == 1 and dates[0].normalized == "2026-01-02"


def test_a_procedure_keeps_every_step(home):
    from myclaw.knowledge.ingest import Document, Section
    from myclaw.knowledge.ingest.formats import extract_elements

    steps = "\n".join(f"{i}. Do the thing number {i} carefully." for i in range(1, 21))
    doc = Document(title="How", source="how.txt", kind="text",
                   sections=[Section("all", steps, key="all")])
    found = [e for e in extract_elements(doc) if e.category == "step"]
    assert len(found) == 20


# ── timeline ─────────────────────────────────────────────────────────────────
def test_dated_events_become_a_timeline_in_order(home):
    from myclaw.knowledge.ingest import Document, Section, write_document_notes

    doc = Document(title="History", source="https://example.com/h", kind="web", sections=[
        Section("all", "The beta shipped on 2026-03-01. The first release was 2026-01-15. "
                       "A patch followed on 2026-02-10.", key="all")])
    r = write_document_notes(doc, "default")
    body = note(r.overview.permalink).content
    assert "## Timeline" in body
    timeline = body.split("## Timeline", 1)[1].split("## ", 1)[0]
    assert timeline.index("2026-01-15") < timeline.index("2026-02-10") < timeline.index("2026-03-01")
    assert r.timeline == 3


def test_a_bare_year_is_not_a_timeline_entry(home):
    from myclaw.knowledge.ingest import Document, Section, write_document_notes

    doc = Document(title="Y", source="y.txt", kind="text",
                   sections=[Section("all", "It was written in 2026 and revised later.", key="all")])
    r = write_document_notes(doc, "default")
    assert r.timeline == 0


# ── entities ─────────────────────────────────────────────────────────────────
def test_a_name_the_source_uses_becomes_an_entity_note(home):
    from myclaw.knowledge.ingest import Document, Section, write_document_notes

    doc = Document(title="E", source="https://example.com/e", kind="web", sections=[
        Section("all", "The guide was written by Adrian Popescu for the team.", key="all")])
    r = write_document_notes(doc, "default")
    assert r.entities == 1
    entity = [n for n in r.notes if n.permalink.startswith("entity-")]
    assert entity and "adrian-popescu" in entity[0].permalink
    over = note(r.overview.permalink)
    assert any(rel.relation_type == "mentions" and rel.target == entity[0].permalink
               for rel in over.relations)


def test_a_fragment_of_a_name_is_not_a_second_entity(home):
    from myclaw.knowledge.ingest import Document, Section, write_document_notes

    doc = Document(title="F", source="f.txt", kind="text", sections=[Section(
        "all", "Adrian Popescu wrote it. Popescu also reviewed it.", key="all")])
    r = write_document_notes(doc, "default")
    assert r.entities == 1


# ── the model sees the whole source ──────────────────────────────────────────
def test_the_model_sees_every_chunk_of_a_long_source(home, monkeypatch):
    from myclaw.config import AppConfig
    from myclaw.knowledge.assimilation import synthesise

    seen: list = []

    async def fake(config, messages, provider=None, model=None, **kwargs):
        seen.append(messages[-1]["content"])
        return "summary", "p", "m"

    monkeypatch.setattr("myclaw.provider.complete_with_fallback", fake)
    text = "\n\n".join(f"Paragraph {i} says something about 2026-01-{i % 28 + 1:02d}."
                       for i in range(400))
    asyncio.run(synthesise(AppConfig(), "topic", "", [{"url": "u", "text": text}]))
    prompt = seen[0]
    assert "Paragraph 0 " in prompt and "Paragraph 399 " in prompt
    assert "(part " in prompt          # the text was given in several chunks


def test_the_chunk_size_is_a_setting(home, monkeypatch):
    from myclaw.config import AppConfig
    from myclaw.knowledge.assimilation import _model_limits

    cfg = AppConfig()
    cfg.knowledge.assimilation_chunk_chars = 5_000
    cfg.knowledge.assimilation_max_chunks = 7
    assert _model_limits(cfg) == (5_000, 7)
    cfg.knowledge.assimilation_chunk_chars = 0
    cfg.knowledge.assimilation_max_chunks = 0
    size, limit = _model_limits(cfg)
    assert size > 6_000 and limit > 8


# ── no invented facts ────────────────────────────────────────────────────────
def test_a_number_the_sources_do_not_have_is_dropped(home):
    from myclaw.knowledge.assimilation import verify_against_source

    pages = [{"url": "u", "text": "The release 7.2.1 shipped on 2026-01-02 with 32 GB RAM."}]
    clean, dropped = verify_against_source(
        "It shipped 7.2.1 on 2026-01-02 with 32 GB RAM and 999 GB of cache.", pages)
    assert "999 GB" not in clean and "999 GB" in dropped
    assert "7.2.1" in clean and "2026-01-02" in clean and "32 GB" in clean


def test_an_invented_address_is_dropped(home):
    from myclaw.knowledge.assimilation import verify_against_source

    pages = [{"url": "u", "text": "Write to nas-admin@example.com."}]
    clean, dropped = verify_against_source(
        "Contact nas-admin@example.com or fake@nowhere.example.", pages)
    assert "nas-admin@example.com" in clean
    assert "fake@nowhere.example" not in clean and dropped


def test_the_run_reports_what_it_dropped(home, monkeypatch):
    from myclaw.config import AppConfig
    from myclaw.knowledge.assimilation import run
    from myclaw.knowledge.ingest import IngestResult, NoteRef

    async def fake(config, messages, provider=None, model=None, **kwargs):
        if "questions" in messages[-1]["content"]:
            return json.dumps({"questions": ["q"], "scope": ""}), "p", "m"
        if "enough" in messages[-1]["content"]:
            return json.dumps({"enough": True, "score": 9, "missing": []}), "p", "m"
        return "It shipped 7.2.1 on 2026-01-02 and 999 GB of cache.", "p", "m"

    monkeypatch.setattr("myclaw.provider.complete_with_fallback", fake)

    async def search(query, limit=5):
        return [{"url": "https://example.com/a", "title": "A"}]

    def ingest(url, base, max_notes, budget):
        r = IngestResult(base=base, source=url, kind="web")
        r.notes = [NoteRef("web-a", "A", "created")]
        return r

    monkeypatch.setattr("myclaw.knowledge.assimilation._page_text",
                        lambda _r: "The release 7.2.1 shipped on 2026-01-02.")
    r = asyncio.run(run(AppConfig(), "topic", "default", search=search, ingest=ingest, rounds=1))
    assert r.dropped_unsupported == 1
    assert any("not in the sources" in s for s in r.skipped)
    assert "999 GB" not in note(r.overview).content


# ── coverage ─────────────────────────────────────────────────────────────────
def test_the_questions_are_planned_from_what_the_source_says(home, monkeypatch):
    """2026-11-30: the planner sees the source's names/dates, not only its title."""
    from myclaw.config import AppConfig
    from myclaw.knowledge.assimilation import plan_questions

    seen: list = []

    async def fake(config, messages, provider=None, model=None, **kwargs):
        seen.append(messages[-1]["content"])
        return json.dumps({"questions": ["Which version of ZenSynora shipped?"], "scope": "s"}),
        "p", "m"

    monkeypatch.setattr("myclaw.provider.complete_with_fallback", fake)
    asyncio.run(plan_questions(AppConfig(), "read this report", 3,
                               evidence="name: ZenSynora\ndate: 2026-11-05"))
    assert "ZenSynora" in seen[0] and "2026-11-05" in seen[0]
    assert "<source>" in seen[0]


def test_a_partial_read_is_not_reported_as_success(home, monkeypatch):
    from myclaw.config import AppConfig
    from myclaw.knowledge.assimilation import run
    from myclaw.knowledge.ingest import IngestResult, NoteRef

    async def fake(config, messages, provider=None, model=None, **kwargs):
        return json.dumps({"questions": ["q"], "scope": ""}), "p", "m"

    monkeypatch.setattr("myclaw.provider.complete_with_fallback", fake)

    async def search(query, limit=5):
        return []

    def ingest(source, base, max_notes, budget):
        r = IngestResult(base=base, source=str(source), kind="text")
        r.notes = [NoteRef("part-1", "Part", "created")]
        r.unit, r.read_units, r.total_units = "bytes", 500, 2_000
        r.resume = 500
        return r

    target = home / "big.txt"
    target.write_text("x" * 2_000, encoding="utf-8")
    r = asyncio.run(run(AppConfig(), str(target), "default", search=search,
                        ingest=ingest, rounds=1))
    assert r.coverage == pytest.approx(0.25)
    assert r.success is False
    assert r.stopped

def test_a_complete_read_is_a_success(home, monkeypatch):
    from myclaw.config import AppConfig
    from myclaw.knowledge.assimilation import run
    from myclaw.knowledge.ingest import IngestResult, NoteRef

    async def fake(config, messages, provider=None, model=None, **kwargs):
        return json.dumps({"questions": ["q"], "scope": ""}), "p", "m"

    monkeypatch.setattr("myclaw.provider.complete_with_fallback", fake)

    async def search(query, limit=5):
        return []

    def ingest(source, base, max_notes, budget):
        r = IngestResult(base=base, source=str(source), kind="text")
        r.notes = [NoteRef("part-1", "Part", "created")]
        r.unit, r.read_units, r.total_units = "bytes", 2_000, 2_000
        return r

    target = home / "small.txt"
    target.write_text("x" * 2_000, encoding="utf-8")
    r = asyncio.run(run(AppConfig(), str(target), "default", search=search,
                        ingest=ingest, rounds=1))
    assert r.coverage == 1.0 and r.success is True
