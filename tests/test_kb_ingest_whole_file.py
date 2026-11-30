"""2026-11-30: a file is read whole, not just its beginning.

Covers the truncation caps that were removed from the file readers: a CSV is
no longer cut at 200 rows, a .jsonl at 300 lines, a .json at 60 000
characters, and a file of a repository/folder at 10 500 characters. Also
checks the coverage ledger (``unit``/``read_units``/``total_units``).
"""

from __future__ import annotations

import json

from myclaw.knowledge.ingest import Budget
from myclaw.knowledge.ingest.documents import read_document
from myclaw.knowledge.ingest.repo import TreeEntry, analyze_repo


def _text(doc) -> str:
    return "\n".join(s.text for s in doc.norm_sections())


def test_csv_of_5000_rows_is_read_whole_and_a_second_pass_continues(tmp_path):
    path = tmp_path / "big.csv"
    rows = [f"row{i:04d},value{i:04d}" for i in range(1, 5001)]
    path.write_text("id,value\n" + "\n".join(rows) + "\n", encoding="utf-8")

    first = read_document(path, Budget(max_bytes=60_000))
    assert first.resume > 0 and first.stopped
    assert len(first.norm_sections()) > 1          # several sections, not one cut table
    assert first.norm_sections()[0].key == "rows-1"
    assert "| id | value |" in first.norm_sections()[0].text   # the header row is kept

    second = read_document(path, Budget(), resume=first.resume)
    assert not second.stopped and second.resume == 0

    seen = _text(first) + "\n" + _text(second)
    missing = [r for r in rows if r.split(",")[0] not in seen]
    assert not missing, f"{len(missing)} rows were never read (e.g. {missing[:3]})"
    # the second pass continues where the first stopped, it does not start over
    assert "row0001," not in _text(second)


def test_jsonl_of_2000_lines_is_read_whole(tmp_path):
    path = tmp_path / "records.jsonl"
    lines = [json.dumps({"id": i, "name": f"rec-{i:04d}"}) for i in range(1, 2001)]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    doc = read_document(path)
    assert ("records", "2000 lines") in doc.facts
    sections = doc.norm_sections()
    assert len(sections) == 4                       # 500 records per section
    assert sections[0].key == "jsonl-1" and sections[0].heading.endswith("records 1–500")
    body = _text(doc)
    missing = [i for i in range(1, 2001) if f"rec-{i:04d}" not in body]
    assert not missing, f"{len(missing)} records were never read (e.g. {missing[:3]})"


def test_jsonl_second_pass_continues_without_repeating_a_key(tmp_path):
    path = tmp_path / "many.jsonl"
    lines = [json.dumps({"id": i, "pad": "p" * 60}) for i in range(1, 3001)]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    first = read_document(path, Budget(max_bytes=60_000))
    assert first.resume > 0 and first.stopped
    second = read_document(path, Budget(), resume=first.resume)
    assert not second.stopped
    keys = {s.key for s in first.norm_sections()}
    assert not (keys & {s.key for s in second.norm_sections()})   # no repeated key
    body = _text(first) + "\n" + _text(second)
    missing = [i for i in range(1, 3001) if f'"id": {i},' not in body and f'"id": {i}}}' not in body]
    assert not missing, f"{len(missing)} records were never read (e.g. {missing[:3]})"


def test_json_larger_than_240000_chars_is_not_cut(tmp_path):
    path = tmp_path / "big.json"
    data = {f"key{i:03d}": f"value-{i:03d}-" + "x" * 4000 for i in range(80)}
    path.write_text(json.dumps(data), encoding="utf-8")
    assert len(json.dumps(data, indent=2)) > 240_000

    doc = read_document(path)
    sections = doc.norm_sections()
    assert len(sections) > 1                        # split into parts, not cut
    assert all(s.key.startswith("json-") for s in sections)
    body = _text(doc)
    missing = [k for k in data if f'"{k}"' not in body]
    assert not missing, f"{len(missing)} top-level keys were dropped (e.g. {missing[:3]})"
    assert "… (cut)" not in body


def test_repo_file_larger_than_10500_chars_is_kept_in_several_parts(tmp_path):
    body = "".join(f"line {i:05d} " + "y" * 40 + "\n" for i in range(1, 601))
    assert len(body) > 10_500
    path = tmp_path / "big.py"
    path.write_text(body, encoding="utf-8")

    doc = analyze_repo(
        title="proj", source=str(tmp_path), kind="folder", permalink_hint="folder-proj",
        entries=[TreeEntry("big.py", len(body))],
        read=lambda rel: (tmp_path / rel).read_text(encoding="utf-8"),
        budget=Budget(), max_files=5)

    sections = doc.norm_sections()
    assert len(sections) > 1
    assert all(s.heading.startswith("big.py") for s in sections)
    joined = "\n".join(s.text for s in sections)
    assert "line 00001" in joined and "line 00600" in joined   # the end is kept too
    assert "only the first" not in joined


def test_coverage_ledger_grows_until_the_file_is_read_to_the_end(tmp_path):
    path = tmp_path / "log.txt"
    path.write_text("".join(f"entry {i:05d} " + "z" * 40 + "\n" for i in range(1, 1201)),
                    encoding="utf-8")
    total = path.stat().st_size

    first = read_document(path, Budget(max_bytes=60_000))
    assert first.unit == "bytes" and first.total_units == total
    assert 0 < first.read_units < first.total_units
    assert first.coverage() < 1.0

    second = read_document(path, Budget(), resume=first.resume)
    assert second.read_units == second.total_units == total
    assert second.coverage() == 1.0
