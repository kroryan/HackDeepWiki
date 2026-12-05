"""Full-source page context, plus a contract test that pins the wiki export
formats (Markdown / JSON) consumed by external tools (e.g. a WordPress
importer): any change to their shape must be deliberate and show up here."""

import json
import os

from api.exports import generate_json_export, generate_markdown_export
from api.models import WikiPage
from api.page_context import build_page_file_context, page_context_budget


def test_page_context_whole_small_files_and_truncates_big(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "small.py").write_text("def a():\n    return 1\n")
    (tmp_path / "src" / "big.py").write_text("".join(f"x{i} = {i}\n" for i in range(20000)))
    (tmp_path / "bin.dat").write_bytes(b"\x00\x01\x02")
    text, complete, partial = build_page_file_context(
        str(tmp_path), ["src/small.py", "src/big.py", "bin.dat", "../etc/passwd", "missing.py"], 4000)
    assert complete == ["src/small.py"] and partial == ["src/big.py"]
    assert "## File: src/small.py (2 lines, complete)" in text
    assert "1| def a():" in text
    assert "rest not shown" in text and "bin.dat" not in text and "passwd" not in text
    assert len(text) < 4000 * 3.6 * 1.05


def test_page_context_refuses_symlink_escape(tmp_path):
    outside = tmp_path / "outside.txt"
    outside.write_text("secret")
    repo = tmp_path / "repo"
    repo.mkdir()
    os.symlink(outside, repo / "link.txt")
    text, complete, _ = build_page_file_context(str(repo), ["link.txt"], 4000)
    assert text == "" and complete == []


def test_page_context_budget():
    assert page_context_budget(8192, 3000) == 686  # below the minimum -> caller skips
    assert page_context_budget(200_000, 5000) == 60_000  # capped
    assert page_context_budget(128_000, 4000) == 53_600


def _pages():
    return [
        WikiPage(id="page-1", title="Overview", content="<details>\n<summary>Relevant source files</summary>\n\n- [a.py](a.py)\n</details>\n\n# Overview\n\nBody", filePaths=["a.py"], importance="high", relatedPages=["page-2"]),
        WikiPage(id="page-2", title="API", content="# API\n\nText", filePaths=["b.py"], importance="medium", relatedPages=[]),
    ]


def test_markdown_export_contract():
    md = generate_markdown_export("https://github.com/o/r", _pages())
    lines = md.split("\n")
    assert lines[0] == "# Wiki Documentation for https://github.com/o/r"
    assert lines[2].startswith("Generated on: ")
    assert "## Table of Contents\n\n- [Overview](#page-1)\n- [API](#page-2)\n\n" in md
    assert "<a id='page-1'></a>\n\n## Overview\n\n### Related Pages\n\nRelated topics: [API](#page-2)\n\n<details>" in md
    assert md.endswith("# API\n\nText\n\n---\n\n")


def test_json_export_contract():
    data = json.loads(generate_json_export("https://github.com/o/r", _pages()))
    assert set(data) == {"metadata", "pages"}
    assert set(data["metadata"]) == {"repository", "generated_at", "page_count"}
    assert data["metadata"]["page_count"] == 2
    assert set(data["pages"][0]) == set(WikiPage.model_fields)
    assert {"id", "title", "content", "filePaths", "importance", "relatedPages"} <= set(data["pages"][0])
