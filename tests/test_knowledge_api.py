"""Knowledge base explorer API: graph, note detail, create/edit/trash, search, bases."""
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

NOTE_A = """---
title: "Python"
permalink: python
tags: ["lang", "code"]
---

# Python

A programming language.

## Observations

- [fact] Created by Guido #history
- [tip] Use venvs #tooling

## Relations

- uses [[Pip]]
- related_to [[Rust Language]]
"""

NOTE_B = """---
title: "Pip"
permalink: pip
tags: ["tooling"]
---

# Pip

- [fact] Installs packages
"""

NOTE_C = """---
title: "Lonely"
permalink: lonely
---

# Lonely
nothing links here
"""


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    kdir = tmp_path / ".myclaw" / "knowledge" / "default"
    kdir.mkdir(parents=True)
    (kdir / "python.md").write_text(NOTE_A, encoding="utf-8")
    (kdir / "pip.md").write_text(NOTE_B, encoding="utf-8")
    (kdir / "lonely.md").write_text(NOTE_C, encoding="utf-8")
    (tmp_path / ".myclaw" / "knowledge" / "12345").mkdir()
    from myclaw.web import knowledge_api

    app = FastAPI()
    app.include_router(knowledge_api.router)
    return TestClient(app), kdir


def test_bases_lists_default_first(client):
    c, _ = client
    bases = c.get("/api/knowledge/bases").json()["bases"]
    assert bases[0] == {"name": "default", "notes": 3}
    assert {"name": "12345", "notes": 0} in bases


def test_graph_nodes_edges_and_missing_targets(client):
    c, _ = client
    g = c.get("/api/knowledge/graph").json()
    ids = {n["id"]: n for n in g["nodes"]}
    assert {"python", "pip", "lonely"} <= set(ids)
    # [[Pip]] resolves to the existing note by title; [[Rust Language]] does not exist yet.
    assert {"source": "python", "target": "pip", "type": "uses"} in g["edges"]
    missing = [n for n in g["nodes"] if n["missing"]]
    assert len(missing) == 1 and missing[0]["title"] == "Rust Language"
    assert ids["python"]["observations"] == 2 and ids["python"]["degree"] == 2
    assert g["stats"]["notes"] == 3 and g["stats"]["orphans"] == 1 and g["stats"]["missing"] == 1
    assert {t["name"] for t in g["tags"]} >= {"lang", "tooling", "history"}
    assert {c_["name"] for c_ in g["categories"]} == {"fact", "tip"}
    assert "A programming language" in ids["python"]["preview"]


def test_note_detail_has_links_and_backlinks(client):
    c, _ = client
    d = c.get("/api/knowledge/note/pip").json()
    assert d["title"] == "Pip" and d["observations"][0]["category"] == "fact"
    assert d["backlinks"] == [{"type": "uses", "source": "python", "label": "Python"}]
    p = c.get("/api/knowledge/note/python").json()
    assert {(x["target"], x["exists"]) for x in p["links"]} == {("pip", True), ("missing:rust-language", False)}
    assert c.get("/api/knowledge/note/nope").status_code == 404
    assert c.get("/api/knowledge/note/..%2Fetc").status_code in (400, 404)


def test_create_edit_and_trash_note(client):
    c, kdir = client
    r = c.post("/api/knowledge/note", json={"name": "Rust Language", "tags": ["lang"], "content": "Fast and safe."})
    assert r.status_code == 200, r.text
    assert r.json()["permalink"] == "rust-language" and r.json()["tags"] == ["lang"]
    assert c.post("/api/knowledge/note", json={"name": "rust language"}).status_code == 409
    # The missing node is now a real note.
    g = c.get("/api/knowledge/graph").json()
    assert not any(n["missing"] for n in g["nodes"])

    new = NOTE_C.replace("nothing links here", "- part_of [[Python]]")
    r = c.put("/api/knowledge/note/lonely", json={"content": new})
    assert r.status_code == 200 and r.json()["links"][0]["target"] == "python"
    assert c.put("/api/knowledge/note/lonely", json={"content": "  "}).status_code == 400

    r = c.delete("/api/knowledge/note/lonely")
    assert r.status_code == 200
    assert not (kdir / "lonely.md").exists()
    assert len(list((kdir / ".trash").glob("lonely-*.md"))) == 1


def test_create_preserves_valid_raw_markdown_and_utf8(client):
    c, kdir = client
    raw = (
        "---\n"
        'title: "Caf? ?"\n'
        "permalink: cafe\n"
        'tags: ["unicode"]\n'
        "---\n\n"
        "# Caf? ?\n\n"
        "Cr?me br?l?e, æ—¥æœ¬èªž, and ðŸ˜€ are preserved.\n"
    )

    response = c.post("/api/knowledge/note", json={"name": "Cafe", "content": raw})

    assert response.status_code == 200, response.text
    assert (kdir / "cafe.md").read_bytes() == raw.encode("utf-8")


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("tags", [f"tag-{n}" for n in range(7)], "maximum is 6"),
        (
            "content",
            "\n".join(f"- [fact] observation {n}" for n in range(11)),
            "maximum is 10",
        ),
        (
            "content",
            "\n".join(f"- relates_to [[Target {n}]]" for n in range(9)),
            "maximum is 8",
        ),
    ],
)
def test_create_rejects_excess_structured_note_fields(client, field, value, message):
    c, _ = client
    payload = {"name": "Invalid Note", "content": "A valid body."}
    payload[field] = value

    response = c.post("/api/knowledge/note", json=payload)

    assert response.status_code == 400
    assert message in response.json()["detail"]


def test_raw_update_validation_reports_malformed_and_oversized_content(client):
    c, kdir = client

    malformed = c.put(
        "/api/knowledge/note/lonely",
        json={"content": "---\ntitle: Broken\ntags: [oops\n---\n\n# Broken"},
    )
    assert malformed.status_code == 400
    assert "malformed YAML frontmatter" in malformed.json()["detail"]

    too_large = c.put(
        "/api/knowledge/note/lonely",
        json={"content": "€" * 70_000},
    )
    assert too_large.status_code == 413
    assert "UTF-8 bytes" in too_large.json()["detail"]
    assert b"Broken" not in (kdir / "lonely.md").read_bytes()


def test_raw_update_preserves_valid_markdown_exactly(client):
    c, kdir = client
    raw = (
        "---\n"
        'title: "Lonely Updated"\n'
        "permalink: lonely\n"
        'tags: ["caf?"]\n'
        "---\n\n"
        "# Lonely Updated\n\n"
        "- [fact] æ—¥æœ¬èªž is retained\n"
        "- related_to [[Python]]\n"
    )

    response = c.put("/api/knowledge/note/lonely", json={"content": raw})

    assert response.status_code == 200, response.text
    assert (kdir / "lonely.md").read_bytes() == raw.encode("utf-8")


def test_search_and_bad_base(client):
    c, _ = client
    assert "python" in c.get("/api/knowledge/search", params={"q": "Guido"}).json()["results"]
    assert c.get("/api/knowledge/search", params={"q": ""}).json()["results"] == []
    assert c.get("/api/knowledge/graph", params={"base": "../x"}).status_code == 400
    assert c.post("/api/knowledge/sync").json()["ok"] is True


def test_graph_shows_every_note_not_only_the_first_2000(client):
    """2026-11-06: the Knowledge page read only the first 2000 notes (MAX_NODES, since 2026-10-18)."""
    c, kdir = client
    before = len(c.get("/api/knowledge/graph").json()["nodes"])
    for i in range(2100):
        (kdir / f"bulk-{i}.md").write_text(f"---\ntitle: Bulk {i}\npermalink: bulk-{i}\n---\n# Bulk {i}\n",
                                           encoding="utf-8")
    g = c.get("/api/knowledge/graph").json()
    assert g["stats"]["notes"] >= 2100 and len(g["nodes"]) >= before + 2100
    assert "truncated" not in g


def test_graph_pagination_preserves_full_stats_and_cross_page_edges(client):
    c, kdir = client
    for i in range(105):
        (kdir / f"page-{i}.md").write_text(
            f"---\ntitle: Page {i}\npermalink: page-{i}\n---\n# Page {i}\n"
            f"- related_to [[Page 0]]\n",
            encoding="utf-8",
        )

    first = c.get("/api/knowledge/graph", params={"limit": 100, "cursor": 0}).json()
    second = c.get(
        "/api/knowledge/graph",
        params={"limit": 100, "cursor": first["page"]["next_cursor"]},
    ).json()

    assert len(first["nodes"]) == 100
    assert first["page"]["truncated"] is True
    assert first["stats"]["notes"] >= 108
    assert second["revision"] == first["revision"]
    assert second["nodes"] and second["page"]["next_cursor"] > 100
    assert len({node["id"] for node in first["nodes"] + second["nodes"]}) == len(first["nodes"]) + len(second["nodes"])
    assert any(edge["target"] in {"python", "pip", "lonely", "page-0"} for edge in first["edges"] + second["edges"])


def test_paginated_graph_uses_index_without_reparsing_markdown(client, monkeypatch):
    c, _ = client
    assert c.post("/api/knowledge/sync").json()["ok"] is True
    monkeypatch.setattr(
        "myclaw.web.knowledge_api._cached_graph",
        lambda _base: (_ for _ in ()).throw(AssertionError("file graph should not be rebuilt")),
    )

    first = c.get("/api/knowledge/graph", params={"limit": 100, "cursor": 0})

    assert first.status_code == 200, first.text
    data = first.json()
    assert {node["id"] for node in data["nodes"]} >= {"python", "pip", "lonely"}
    assert data["stats"]["notes"] == 3
    assert data["facets_partial"] is True


def test_knowledge_settings_get_and_ai_select(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    kdir = tmp_path / ".myclaw" / "knowledge" / "default"
    kdir.mkdir(parents=True)

    from myclaw.web import knowledge_tuning_api

    app = FastAPI()
    app.include_router(knowledge_tuning_api.router)
    c = TestClient(app)

    res = c.get("/api/knowledge/settings")
    assert res.status_code == 200, res.text
    body = res.json()
    assert "settings" in body and "defaults" in body and "providers" in body and "stats" in body
    assert set(body["stats"]) == {"notes", "facts", "distilled_facts"}
    assert body["defaults"]["hub_degree"] == 25
    assert body["defaults"]["decision_mode"] == "rules"
    assert body["defaults"]["max_facts_total"] == 50_000
    assert body["defaults"]["max_notes_per_run"] == 5_000
    assert body["defaults"]["max_facts_per_note"] == 10

    async def fake_complete(_config, _messages):
        return (
            '{"summary": "Small base; keep decay off and raise hub_degree.", '
            '"settings": {"hub_degree": 40, "knowledge_dir": "/tmp/evil", '
            '"decision_mode": "cloud", "evaluate_batch": 9999}, '
            '"why": {"hub_degree": "Allow slightly larger hubs."}}',
            None,
            None,
        )

    monkeypatch.setattr("myclaw.provider.complete_with_fallback", fake_complete)
    ai_res = c.post("/api/knowledge/settings/ai-select", headers={"X-ZenSynora-UI": "1"})
    assert ai_res.status_code == 200, ai_res.text
    ai_body = ai_res.json()
    assert ai_body["settings"] == {"hub_degree": 40}
    assert ai_body["why"] == {"hub_degree": "Allow slightly larger hubs."}
    assert "decision_mode" in ai_body["rejected"]
    assert "evaluate_batch" in ai_body["rejected"]
    assert "knowledge_dir" not in ai_body["settings"]
