def test_diagram_collection_excludes_environment_and_generated_trees(tmp_path, monkeypatch):
    from diagrams import generate

    source = "# Current architecture\n\n```mermaid\nflowchart LR\nA --> B\n```\n"
    (tmp_path / "README.md").write_text(source, encoding="utf-8")
    for directory in (".venv", "node_modules", "site", "diagrams"):
        folder = tmp_path / directory
        folder.mkdir()
        (folder / "dependency.md").write_text(source, encoding="utf-8")
    monkeypatch.setattr(generate, "ROOT", tmp_path)
    monkeypatch.setattr(generate, "OUT", tmp_path / "diagrams")

    sources = generate.collect_sources()

    assert [source.rel for source in sources] == ["README.md"]
    assert len(sources[0].diagrams) == 1
