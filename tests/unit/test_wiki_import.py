"""Round trips: every /export/wiki format can be imported back (api.wiki_import)."""

from __future__ import annotations

import io
import json
import zipfile

import pytest
from fastapi.testclient import TestClient

from api.exports import (
    generate_hdwreader_export,
    generate_json_export,
    generate_markdown_export,
    generate_obsidian_vault_export,
    generate_zim_export,
)
from api.fanwiki_import import export_mediawiki_xml
from api.models import WikiPage, WikiSection
from api.wiki_import import (
    WikiImportError,
    detect_format,
    identity_from_url,
    parse_wiki_export,
)

REPO_URL = "https://github.com/acme/rocket"

MERMAID = "```mermaid\ngraph TD\n  A[Start] --> B{Ok?}\n```"


def _pages():
    return [
        WikiPage(
            id="page-1",
            title="Overview: the <core>",
            content=(
                "<details>\n<summary>Relevant source files</summary>\n\n- [a.py](a.py)\n</details>\n\n"
                "# Overview\n\nSome **bold** text.\n\n" + MERMAID + "\n\n---\n\nAfter a rule."
            ),
            filePaths=["a.py", "src/b.py"],
            importance="high",
            relatedPages=["page-2"],
        ),
        WikiPage(
            id="page-2",
            title="API",
            content="# API\n\n- one\n- two\n\nSee `call()`.",
            filePaths=["api.py"],
            importance="low",
            relatedPages=["page-1"],
        ),
    ]


SECTIONS = [WikiSection(id="s1", title="Basics", pages=["page-1", "page-2"])]


def _by_id(wiki):
    return {p.id: p for p in wiki.pages}


def test_identity_from_url():
    assert identity_from_url("https://github.com/acme/rocket.git") == ("github", "acme", "rocket")
    assert identity_from_url("https://gitlab.com/g/p") == ("gitlab", "g", "p")
    assert identity_from_url("https://docs.example.com/x") == ("website", "website", "docs.example.com")
    assert identity_from_url("C:\\code\\my repo") == ("local", "local", "my-repo")
    assert identity_from_url("", "My Wiki") == ("imported", "imported", "my-wiki")


def test_json_round_trip():
    wiki = parse_wiki_export(generate_json_export(REPO_URL, _pages()).encode(), "x.json")
    assert wiki.format == "json"
    assert (wiki.repo_type, wiki.owner, wiki.repo) == ("github", "acme", "rocket")
    assert [p.model_dump() for p in wiki.pages] == [p.model_dump() for p in _pages()]


def test_markdown_round_trip():
    data = generate_markdown_export(REPO_URL, _pages()).encode()
    wiki = parse_wiki_export(data, "x.md")
    assert wiki.format == "markdown"
    pages = _by_id(wiki)
    assert list(pages) == ["page-1", "page-2"]
    for original in _pages():
        assert pages[original.id].title == original.title
        assert pages[original.id].content == original.content
    assert pages["page-1"].relatedPages == ["page-2"]
    assert pages["page-2"].relatedPages == ["page-1"]


def test_markdown_without_anchors_becomes_one_page():
    wiki = parse_wiki_export(b"# Notes\n\nhello", "notes.md")
    assert len(wiki.pages) == 1 and wiki.pages[0].title == "Notes"


def test_obsidian_round_trip_skips_security_folder():
    report = {"summary": {}, "dependencies": [], "vulnerabilities": []}
    data = generate_obsidian_vault_export(
        REPO_URL, _pages(), title="Rocket Wiki", version=3,
        vuln_report=report, include_vulns=True,
    )
    wiki = parse_wiki_export(data, "vault.zip")
    assert wiki.format == "obsidian" and wiki.title == "Rocket Wiki"
    assert (wiki.owner, wiki.repo) == ("acme", "rocket")
    assert [p.model_dump() for p in wiki.pages] == [p.model_dump() for p in _pages()]


def test_hdwreader_round_trip_with_reports():
    data = generate_hdwreader_export(
        repo_url=REPO_URL, repo_type="github", owner="acme", repo="rocket",
        pages=_pages(), sections=SECTIONS, root_sections=["s1"], title="Rocket Wiki",
        description="desc", language="es", provider="ollama", model="qwen3.5:9b",
        version=2, vuln_report={"owner": "acme", "x": 1}, include_vulns=True,
        web_vuln_report={"site": "y"}, include_web_vulns=True,
    )
    wiki = parse_wiki_export(data, "x.hdwreader")
    assert wiki.format == "hdwreader"
    assert (wiki.language, wiki.provider, wiki.model, wiki.description) == ("es", "ollama", "qwen3.5:9b", "desc")
    assert wiki.sections == SECTIONS and wiki.root_sections == ["s1"]
    assert [p.model_dump() for p in wiki.pages] == [p.model_dump() for p in _pages()]
    assert wiki.vuln_report == {"owner": "acme", "x": 1}
    assert wiki.web_vuln_report == {"site": "y"}


def test_mediawiki_round_trip_is_best_effort():
    data = export_mediawiki_xml(_pages(), sitename="Rocket Wiki", base_url=REPO_URL, language="fr")
    wiki = parse_wiki_export(data, "x.xml")
    assert wiki.format == "mediawiki_xml" and wiki.title == "Rocket Wiki" and wiki.language == "fr"
    assert [p.title for p in wiki.pages] == ["Overview: the <core>", "API"]
    assert "bold" in wiki.pages[0].content and "one" in wiki.pages[1].content


def test_zim_round_trip_is_exact():
    data = generate_zim_export(
        repo_url=REPO_URL, pages=_pages(), title="Rocket Wiki", description="desc", language="en",
        source_manifest={"repo_type": "github", "owner": "acme", "repo": "rocket",
                         "provider": "ollama", "model": "m",
                         "sections": [s.model_dump() for s in SECTIONS], "root_sections": ["s1"]},
    )
    wiki = parse_wiki_export(data, "x.zim")
    assert wiki.format == "zim" and wiki.title == "Rocket Wiki"
    assert wiki.sections == SECTIONS and wiki.provider == "ollama"
    assert [p.model_dump() for p in wiki.pages] == [p.model_dump() for p in _pages()]


def test_legacy_zim_without_source_falls_back_to_html(monkeypatch):
    import api.zim_export as zim_export

    original_build = zim_export.build_zim

    def build_without_source(*args, **kwargs):
        kwargs["assets"] = []
        return original_build(*args, **kwargs)

    monkeypatch.setattr(zim_export, "build_zim", build_without_source)
    data = generate_zim_export(REPO_URL, _pages(), "Rocket Wiki", "desc", "en")
    wiki = parse_wiki_export(data, "old.zim")
    pages = _by_id(wiki)
    assert list(pages) == ["page-1", "page-2"]
    assert pages["page-1"].title == "Overview: the <core>"
    assert "```mermaid\ngraph TD" in pages["page-1"].content
    assert "A[Start] --> B{Ok?}" in pages["page-1"].content
    assert "**bold**" in pages["page-1"].content
    assert (wiki.owner, wiki.repo) == ("acme", "rocket")


@pytest.mark.parametrize("payload", [b"", b"\xff\xfe\x00garbage", b"PK\x03\x04broken"])
def test_rejects_unrecognised_files(payload):
    with pytest.raises(WikiImportError):
        parse_wiki_export(payload, "bad.bin")


def test_rejects_unrelated_zip():
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as zf:
        zf.writestr("random.txt", "x")
    with pytest.raises(WikiImportError):
        detect_format(buffer.getvalue())


def test_import_endpoint_saves_release(monkeypatch):
    import api.routers.wiki_import as route
    from api.api import app

    saved = {}

    async def fake_save(request):
        saved["request"] = request
        return 7

    monkeypatch.setattr(route, "save_wiki_cache", fake_save)
    client = TestClient(app)
    body = generate_json_export(REPO_URL, _pages()).encode()
    response = client.post(
        "/api/wiki/import?filename=x.json",
        content=body,
        headers={"Content-Type": "application/octet-stream"},
    )
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["version"] == 7 and result["format"] == "json"
    assert (result["owner"], result["repo"], result["repo_type"]) == ("acme", "rocket", "github")
    request = saved["request"]
    assert request.repo.repoUrl == REPO_URL
    assert set(request.generated_pages) == {"page-1", "page-2"}

    bad = client.post(
        "/api/wiki/import?filename=x.bin", content=b"\xff\xfe",
    )
    assert bad.status_code == 400
    assert json.loads(bad.text)["detail"]
