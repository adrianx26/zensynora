"""Conversion must never register an executable placeholder as a working tool."""

import json
from pathlib import Path

import pytest

from myclaw.agents import skill_adapter


@pytest.fixture
def adapter(tmp_path, monkeypatch):
    toolbox = tmp_path / "TOOLBOX"
    monkeypatch.setattr(skill_adapter, "TOOLBOX_DIR", toolbox)
    monkeypatch.setattr(skill_adapter, "TOOLBOX_REG", toolbox / "toolbox_registry.json")
    return skill_adapter.SkillAdapter()


@pytest.mark.parametrize("implementation", ["", "# instructions only", "def execute():\n    return 'hello'", "print('hi')"])
def test_incomplete_or_unsupported_conversion_creates_no_tool(adapter, implementation):
    with pytest.raises(ValueError):
        adapter.convert_to_zensynora({"name": "hello", "function": implementation})
    assert not adapter.registry_path.exists()
    assert list(adapter.toolbox_dir.iterdir()) == []


def test_valid_conversion_compiles_runs_and_requires_review(adapter):
    path = Path(adapter.convert_to_zensynora({
        "name": "hello", "description": 'Quote """ and a newline\nare harmless.',
        "function": "result = 'hello ' + person",
        "parameters": [{"name": "person", "type": "string"}],
    }))
    namespace = {}
    exec(compile(path.read_text(encoding="utf-8"), str(path), "exec"), namespace)
    assert namespace["hello"]("world") == "hello world"
    assert json.loads(adapter.registry_path.read_text())["hello"]["enabled"] is False
    with pytest.raises(ValueError, match="already exists"):
        adapter.convert_to_zensynora({"name": "hello", "function": "result = 'replacement'"})
    assert namespace["hello"]("world") == "hello world"


def test_conversion_reports_disabled_and_rejects_wrong_format(adapter):
    source = json.dumps({"name": "hello", "function": "result = 'hi'"})
    assert "Saved disabled" in skill_adapter.convert_skill(source)
    assert "Error converting skill: Only the 'zensynora' target format" in skill_adapter.convert_skill(source, "unsupported")


def test_unsupported_wrapper_fails_explicitly(adapter, caplog):
    with pytest.raises(NotImplementedError, match="reviewed .py tool"):
        adapter.generate_wrapper("hello", "def execute(): return 'hi'")
    assert "Cannot generate wrapper" in caplog.text


@pytest.mark.parametrize("parameters", [
    [{"name": "class"}], [{"name": "value", "type": "__import__('os').getcwd()"}], "bad",
])
def test_invalid_parameters_do_not_write_tool(adapter, parameters):
    with pytest.raises(ValueError):
        adapter.convert_to_zensynora({"name": "hello", "function": "result = 'hi'", "parameters": parameters})
    assert not adapter.registry_path.exists()


def test_corrupt_registry_is_not_overwritten(adapter):
    adapter.registry_path.write_text("invalid json", encoding="utf-8")
    with pytest.raises(ValueError):
        adapter.convert_to_zensynora({"name": "hello", "function": "result = 'hi'"})
    assert adapter.registry_path.read_text() == "invalid json"
    assert not (adapter.toolbox_dir / "hello.py").exists()


def test_analysis_does_not_claim_unsupported_functions_are_convertible(adapter, tmp_path):
    source = tmp_path / "external.json"
    source.write_text(json.dumps({"name": "hello", "function": "def execute(): return 'hi'"}))
    report = skill_adapter.analyze_external_skill(str(source))
    assert "Convertible: No" in report and "not supported" in report
    assert not adapter.registry_path.exists()
