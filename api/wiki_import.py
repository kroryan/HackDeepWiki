"""Import a wiki back from any of HackDeepWiki's own export formats.

The inverse of ``api/exports.py`` (plus ``export_mediawiki_xml``): one
uploaded file is detected by content, parsed into the pages + section tree it
carries, and saved as a new wiki release via the same ``save_wiki_cache`` path
a freshly generated wiki uses, so it shows up in the processed-projects list,
gets its own version, search index and memory ingestion like any other wiki.

How faithful the round trip is depends on what each format keeps:

* ``.hdwreader`` -- lossless: manifest carries identity, sections, page
  metadata and raw Markdown; its optional Engraphis memory and the dependency /
  website security reports it may
  carry are restored too.
* ``.zim`` -- lossless for archives exported by this version (the source
  Markdown + metadata ride along as a hidden ``hdw/wiki.json`` item); older
  HackDeepWiki archives fall back to converting each rendered page's HTML back
  to Markdown (Mermaid diagrams are recovered from their source).
* JSON -- every page field is kept; no section tree or title.
* Obsidian vault -- page ids, importance and source files come from each
  note's frontmatter, related pages from its ``[[wikilinks]]``; the Security
  folder is Obsidian-only notes and is not turned back into a report.
* Markdown -- ids, titles and related pages are recovered from the anchors;
  source-file lists and importance are not in the file.
* MediaWiki XML -- titles and wikitext only, converted back to Markdown
  best-effort (the export itself was a lossy Markdown -> wikitext step).

Nothing in an upload is ever written to disk under a name it chooses: zip
members are read in memory (with size/count limits against zip bombs) and a
ZIM is copied to an anonymous temp file only because libzim needs a path.
"""

from __future__ import annotations

import html as html_lib
import io
import json
import logging
import os
import re
import tempfile
import zipfile
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

from api.models import WikiPage, WikiSection

logger = logging.getLogger(__name__)

MAX_UPLOAD_BYTES = 512 * 1024 * 1024
_MAX_ZIP_MEMBERS = 20_000
_MAX_ZIP_UNCOMPRESSED = 1024 * 1024 * 1024

# Name of the hidden item generate_zim_export embeds so a .zim round-trips
# exactly (see api.exports.generate_zim_export).
ZIM_SOURCE_ITEM_PATH = "hdw/wiki.json"

FORMATS = ("hdwreader", "obsidian", "zim", "mediawiki_xml", "json", "markdown")


class WikiImportError(ValueError):
    """The upload is not a wiki export this importer understands."""


@dataclass
class ImportedWiki:
    format: str
    repo_url: str
    repo_type: str
    owner: str
    repo: str
    title: str
    description: str
    language: Optional[str]
    provider: str
    model: str
    pages: List[WikiPage]
    sections: List[WikiSection] = field(default_factory=list)
    root_sections: List[str] = field(default_factory=list)
    vuln_report: Optional[Dict[str, Any]] = None
    web_vuln_report: Optional[Dict[str, Any]] = None
    engraphis_memory: Optional[Dict[str, Any]] = None
    notes: List[str] = field(default_factory=list)


# --------------------------------------------------------------------------
# Identity helpers
# --------------------------------------------------------------------------

_SAFE_SEGMENT_RE = re.compile(r"[^A-Za-z0-9._-]+")
_GIT_HOSTS = {
    "github.com": "github",
    "www.github.com": "github",
    "gitlab.com": "gitlab",
    "www.gitlab.com": "gitlab",
    "bitbucket.org": "bitbucket",
    "www.bitbucket.org": "bitbucket",
}


def _safe_segment(value: str, fallback: str) -> str:
    """Owner/repo end up in cache filenames and URL path segments."""
    cleaned = _SAFE_SEGMENT_RE.sub("-", (value or "").strip()).strip("-.")
    return cleaned[:100] or fallback


def slugify(text: str, fallback: str = "page") -> str:
    slug = re.sub(r"[^\w]+", "-", (text or "").lower(), flags=re.UNICODE).strip("-_")
    return slug[:80] or fallback


def identity_from_url(repo_url: str, title: str = "") -> Tuple[str, str, str]:
    """``(repo_type, owner, repo)`` for an export's repository URL/path."""
    url = (repo_url or "").strip()
    parsed = urlparse(url)
    if parsed.scheme in {"http", "https"} and parsed.netloc:
        host = parsed.netloc.lower()
        parts = [p for p in parsed.path.split("/") if p]
        repo_type = _GIT_HOSTS.get(host)
        if repo_type and len(parts) >= 2:
            repo = parts[-1].removesuffix(".git")
            return repo_type, _safe_segment(parts[0], "imported"), _safe_segment(repo, "wiki")
        return "website", "website", _safe_segment(host, "site")
    if url and (url.startswith(("/", "\\", "~")) or re.match(r"^[A-Za-z]:[\\/]", url)):
        name = re.split(r"[\\/]", url.rstrip("\\/"))[-1]
        return "local", "local", _safe_segment(name, "repo")
    return "imported", "imported", _safe_segment(slugify(title or url, "wiki"), "wiki")


def _unique_id(candidate: str, used: set) -> str:
    page_id = candidate
    n = 2
    while page_id in used:
        page_id = f"{candidate}-{n}"
        n += 1
    used.add(page_id)
    return page_id


def _page(
    page_id: str,
    title: str,
    content: str,
    file_paths: Optional[List[str]] = None,
    importance: str = "medium",
    related: Optional[List[str]] = None,
) -> WikiPage:
    if importance not in {"high", "medium", "low"}:
        importance = "medium"
    return WikiPage(
        id=page_id,
        title=title or page_id,
        content=content or "",
        filePaths=[str(p) for p in (file_paths or [])],
        importance=importance,
        relatedPages=[str(r) for r in (related or [])],
    )


def _drop_dangling_related(pages: List[WikiPage]) -> None:
    ids = {p.id for p in pages}
    for page in pages:
        page.relatedPages = [r for r in page.relatedPages if r in ids and r != page.id]


# --------------------------------------------------------------------------
# Format detection
# --------------------------------------------------------------------------

def detect_format(data: bytes, filename: str = "") -> str:
    if data[:4] == b"ZIM\x04":
        return "zim"
    if data[:4] == b"PK\x03\x04":
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as zf:
                names = zf.namelist()
        except zipfile.BadZipFile as exc:
            raise WikiImportError("The file looks like a zip archive but cannot be read") from exc
        if "manifest.json" in names:
            return "hdwreader"
        if any(n.endswith("/Home.md") or n == "Home.md" or "/.obsidian/" in n for n in names):
            return "obsidian"
        raise WikiImportError(
            "Zip archive is neither a HackDeepWikiReader bundle (manifest.json) "
            "nor an Obsidian vault export (Home.md)"
        )
    text = _decode_text(data)
    head = text.lstrip()[:4096]
    if head.startswith("<") and "<mediawiki" in head:
        return "mediawiki_xml"
    if head.startswith("{"):
        return "json"
    if text.strip():
        return "markdown"
    raise WikiImportError("The file is empty")


def _decode_text(data: bytes) -> str:
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise WikiImportError("Unrecognised file: not a zip, .zim or UTF-8 text export") from exc


# --------------------------------------------------------------------------
# JSON
# --------------------------------------------------------------------------

def parse_json_export(data: bytes) -> ImportedWiki:
    try:
        payload = json.loads(_decode_text(data))
    except json.JSONDecodeError as exc:
        raise WikiImportError(f"Invalid JSON: {exc.msg}") from exc
    if not isinstance(payload, dict) or not isinstance(payload.get("pages"), list):
        raise WikiImportError("JSON export must contain a 'pages' list")
    metadata = payload.get("metadata") if isinstance(payload.get("metadata"), dict) else {}
    repo_url = str(metadata.get("repository") or "")
    used: set = set()
    pages: List[WikiPage] = []
    for index, raw in enumerate(payload["pages"], start=1):
        if not isinstance(raw, dict):
            continue
        title = str(raw.get("title") or f"Page {index}")
        page_id = _unique_id(str(raw.get("id") or slugify(title, f"page-{index}")), used)
        pages.append(_page(
            page_id,
            title,
            str(raw.get("content") or ""),
            raw.get("filePaths") if isinstance(raw.get("filePaths"), list) else [],
            str(raw.get("importance") or "medium"),
            raw.get("relatedPages") if isinstance(raw.get("relatedPages"), list) else [],
        ))
    repo_type, owner, repo = identity_from_url(repo_url)
    return ImportedWiki(
        format="json", repo_url=repo_url, repo_type=repo_type, owner=owner, repo=repo,
        title=f"{repo} Wiki", description="", language=None, provider="", model="",
        pages=pages,
    )


# --------------------------------------------------------------------------
# Markdown
# --------------------------------------------------------------------------

_MD_HEADER_RE = re.compile(r"^# Wiki Documentation for (.+)$", re.MULTILINE)
_MD_TOC_ITEM_RE = re.compile(r"^- \[(.*)\]\(#([^)\s]+)\)$")
_MD_RELATED_RE = re.compile(r"^### Related Pages\n\nRelated topics: (.*)\n\n")
_MD_RELATED_LINK_RE = re.compile(r"\]\(#([^)\s]+)\)")
_MD_PAGE_SEPARATOR = "\n\n---\n\n"


def parse_markdown_export(data: bytes, filename: str = "") -> ImportedWiki:
    text = _decode_text(data).replace("\r\n", "\n")
    header = _MD_HEADER_RE.search(text)
    repo_url = header.group(1).strip() if header else ""

    toc: List[Tuple[str, str]] = []
    toc_start = text.find("## Table of Contents\n\n")
    if toc_start != -1:
        for line in text[toc_start + len("## Table of Contents\n\n"):].split("\n"):
            match = _MD_TOC_ITEM_RE.match(line)
            if not match:
                break
            toc.append((match.group(1), match.group(2)))

    # Locate each page's anchor block in TOC order, never searching backwards,
    # so an anchor-looking string inside an earlier page's body can't be
    # mistaken for a later page's start.
    starts: List[Tuple[str, str, int, int]] = []
    cursor = 0
    for title, page_id in toc:
        marker = f"<a id='{page_id}'></a>\n\n## {title}\n\n"
        pos = text.find(marker, cursor)
        if pos == -1:
            continue
        starts.append((page_id, title, pos, pos + len(marker)))
        cursor = pos + len(marker)

    pages: List[WikiPage] = []
    notes: List[str] = []
    if starts:
        for index, (page_id, title, _pos, body_start) in enumerate(starts):
            body_end = starts[index + 1][2] if index + 1 < len(starts) else len(text)
            body = text[body_start:body_end]
            if body.endswith(_MD_PAGE_SEPARATOR):
                body = body[: -len(_MD_PAGE_SEPARATOR)]
            related: List[str] = []
            rel = _MD_RELATED_RE.match(body)
            if rel:
                related = _MD_RELATED_LINK_RE.findall(rel.group(1))
                body = body[rel.end():]
            pages.append(_page(page_id, title, body, related=related))
        notes.append("Markdown exports do not carry source-file lists or page importance.")
    else:
        # Not a HackDeepWiki Markdown export: keep the whole document as one page.
        first_heading = re.search(r"^#{1,2}\s+(.+)$", text, re.MULTILINE)
        title = first_heading.group(1).strip() if first_heading else (
            os.path.splitext(os.path.basename(filename))[0] or "Imported page"
        )
        pages.append(_page(slugify(title, "page-1"), title, text.strip()))
        notes.append("No HackDeepWiki page anchors found; imported as a single page.")

    _drop_dangling_related(pages)
    repo_type, owner, repo = identity_from_url(repo_url, pages[0].title if pages else filename)
    return ImportedWiki(
        format="markdown", repo_url=repo_url, repo_type=repo_type, owner=owner, repo=repo,
        title=f"{repo} Wiki", description="", language=None, provider="", model="",
        pages=pages, notes=notes,
    )


# --------------------------------------------------------------------------
# Zip helpers (hdwreader / Obsidian)
# --------------------------------------------------------------------------

def _open_zip(data: bytes) -> zipfile.ZipFile:
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as exc:
        raise WikiImportError("Corrupt zip archive") from exc
    infos = zf.infolist()
    if len(infos) > _MAX_ZIP_MEMBERS:
        raise WikiImportError("Zip archive has too many entries")
    if sum(i.file_size for i in infos) > _MAX_ZIP_UNCOMPRESSED:
        raise WikiImportError("Zip archive expands to more than 1 GiB")
    return zf


def _zip_text(zf: zipfile.ZipFile, name: str) -> str:
    return zf.read(name).decode("utf-8-sig", errors="replace").replace("\r\n", "\n")


# --------------------------------------------------------------------------
# HackDeepWikiReader bundle
# --------------------------------------------------------------------------

def parse_hdwreader_export(data: bytes) -> ImportedWiki:
    with _open_zip(data) as zf:
        names = set(zf.namelist())
        try:
            manifest = json.loads(_zip_text(zf, "manifest.json"))
        except (KeyError, json.JSONDecodeError) as exc:
            raise WikiImportError("manifest.json is missing or invalid") from exc
        if not isinstance(manifest, dict) or not isinstance(manifest.get("pages"), list):
            raise WikiImportError("manifest.json has no 'pages' list")

        used: set = set()
        pages: List[WikiPage] = []
        missing = 0
        for index, entry in enumerate(manifest["pages"], start=1):
            if not isinstance(entry, dict):
                continue
            title = str(entry.get("title") or f"Page {index}")
            page_id = _unique_id(str(entry.get("id") or slugify(title, f"page-{index}")), used)
            member = str(entry.get("file") or f"pages/{page_id}.md")
            if member in names:
                content = _zip_text(zf, member)
            else:
                content = ""
                missing += 1
            pages.append(_page(
                page_id, title, content,
                entry.get("filePaths") if isinstance(entry.get("filePaths"), list) else [],
                str(entry.get("importance") or "medium"),
                entry.get("relatedPages") if isinstance(entry.get("relatedPages"), list) else [],
            ))

        def _report(member: str) -> Optional[Dict[str, Any]]:
            if member not in names:
                return None
            try:
                report = json.loads(_zip_text(zf, member))
            except json.JSONDecodeError:
                return None
            return report if isinstance(report, dict) else None

        vuln_report = _report("security/vuln_report.json")
        web_vuln_report = _report("security/web_vuln_report.json")
        engraphis_memory = _report("engraphis/memory.json")

    sections: List[WikiSection] = []
    for raw in manifest.get("sections") or []:
        try:
            sections.append(WikiSection(**raw))
        except (TypeError, ValueError):
            continue
    repo_url = str(manifest.get("repo_url") or "")
    title = str(manifest.get("title") or "")
    fallback_type, fallback_owner, fallback_repo = identity_from_url(repo_url, title)
    notes = [f"{missing} page file(s) listed in the manifest were missing."] if missing else []
    _drop_dangling_related(pages)
    return ImportedWiki(
        format="hdwreader",
        repo_url=repo_url,
        repo_type=_safe_segment(str(manifest.get("repo_type") or ""), fallback_type),
        owner=_safe_segment(str(manifest.get("owner") or ""), fallback_owner),
        repo=_safe_segment(str(manifest.get("repo") or ""), fallback_repo),
        title=title or f"{fallback_repo} Wiki",
        description=str(manifest.get("description") or ""),
        language=manifest.get("language") or None,
        provider=str(manifest.get("provider") or ""),
        model=str(manifest.get("model") or ""),
        pages=pages,
        sections=sections,
        root_sections=[str(s) for s in manifest.get("root_sections") or []],
        vuln_report=vuln_report,
        web_vuln_report=web_vuln_report,
        engraphis_memory=engraphis_memory,
        notes=notes,
    )


# --------------------------------------------------------------------------
# Obsidian vault
# --------------------------------------------------------------------------

_WIKILINK_RE = re.compile(r"\[\[([^\]|#]+)(?:[#|][^\]]*)?\]\]")
_RELATED_BLOCK_RE = re.compile(r"\n## Related\n\n((?:\[\[[^\]]+\]\](?: · )?)+)\n*$")


def _parse_frontmatter(note: str) -> Tuple[Dict[str, Any], str]:
    if not note.startswith("---\n"):
        return {}, note
    end = note.find("\n---\n", 4)
    if end == -1:
        return {}, note
    block, body = note[4:end], note[end + 5:]
    meta: Dict[str, Any] = {}
    current_list: Optional[str] = None
    for line in block.split("\n"):
        if current_list and line.startswith("  - "):
            meta[current_list].append(_frontmatter_value(line[4:]))
            continue
        current_list = None
        key, sep, value = line.partition(":")
        if not sep:
            continue
        key, value = key.strip(), value.strip()
        if value == "":
            meta[key] = []
            current_list = key
        else:
            meta[key] = _frontmatter_value(value)
    return meta, body


def _frontmatter_value(raw: str) -> Any:
    raw = raw.strip()
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return raw.strip("'\"")


def parse_obsidian_export(data: bytes) -> ImportedWiki:
    with _open_zip(data) as zf:
        names = zf.namelist()
        home_name = next((n for n in names if n == "Home.md" or n.endswith("/Home.md")), None)
        vault_prefix = home_name[: -len("Home.md")] if home_name else ""
        home = _zip_text(zf, home_name) if home_name else ""

        notes_by_name: Dict[str, str] = {}
        for name in names:
            if not name.startswith(vault_prefix) or not name.endswith(".md") or name == home_name:
                continue
            rel = name[len(vault_prefix):]
            # Only top-level notes are pages; the optional "🔐 Security/"
            # folder (and anything else nested) is Obsidian-only content.
            if "/" in rel or rel.startswith("."):
                continue
            notes_by_name[rel[:-3]] = _zip_text(zf, name)
        has_security = any(n[len(vault_prefix):].startswith("🔐 Security/") for n in names)

    title_match = re.search(r"^# (.+)$", home, re.MULTILINE)
    repo_match = re.search(r"^- \*\*Repository:\*\* (.+)$", home, re.MULTILINE)
    title = title_match.group(1).strip() if title_match else ""
    repo_url = repo_match.group(1).strip() if repo_match else ""

    # Page order: the Home note's "## Pages" list, then any other notes.
    order: List[str] = []
    pages_block = re.search(r"^## Pages\n\n((?:- \[\[[^\]]+\]\]\n?)+)", home, re.MULTILINE)
    if pages_block:
        order = [m.group(1) for m in _WIKILINK_RE.finditer(pages_block.group(1))]
    order = [n for n in order if n in notes_by_name]
    order += sorted(n for n in notes_by_name if n not in order)
    if not order:
        raise WikiImportError("The Obsidian vault contains no page notes")

    used: set = set()
    name_to_id: Dict[str, str] = {}
    parsed: List[Tuple[str, Dict[str, Any], str]] = []
    for note_name in order:
        meta, body = _parse_frontmatter(notes_by_name[note_name])
        page_id = _unique_id(str(meta.get("page_id") or slugify(note_name)), used)
        name_to_id[note_name] = page_id
        parsed.append((note_name, meta, body))

    pages: List[WikiPage] = []
    for note_name, meta, body in parsed:
        related_names: List[str] = []
        block = _RELATED_BLOCK_RE.search(body)
        if block:
            related_names = [m.group(1) for m in _WIKILINK_RE.finditer(block.group(1))]
            body = body[: block.start()]
        if body.startswith("\n"):
            body = body[1:]
        body = body.removesuffix("\n")
        source_files = meta.get("source_files")
        pages.append(_page(
            name_to_id[note_name],
            str(meta.get("title") or note_name),
            body,
            source_files if isinstance(source_files, list) else [],
            str(meta.get("importance") or "medium"),
            [name_to_id[n] for n in related_names if n in name_to_id],
        ))

    notes = []
    if has_security:
        notes.append(
            "The vault's 🔐 Security folder is Obsidian notes, not a scan report, "
            "so it was not restored (the .hdwreader export carries the report)."
        )
    _drop_dangling_related(pages)
    repo_type, owner, repo = identity_from_url(repo_url, title)
    return ImportedWiki(
        format="obsidian", repo_url=repo_url, repo_type=repo_type, owner=owner, repo=repo,
        title=title or f"{repo} Wiki", description="", language=None, provider="", model="",
        pages=pages, notes=notes,
    )


# --------------------------------------------------------------------------
# MediaWiki XML
# --------------------------------------------------------------------------

def parse_mediawiki_export(data: bytes) -> ImportedWiki:
    import xml.etree.ElementTree as ET

    from api.fanwiki_import import wikitext_to_markdown

    def local(tag: str) -> str:
        return tag.rsplit("}", 1)[-1]

    try:
        root = ET.fromstring(data)
    except ET.ParseError as exc:
        raise WikiImportError(f"Invalid MediaWiki XML: {exc}") from exc
    if local(root.tag) != "mediawiki":
        raise WikiImportError("XML root is not <mediawiki>")

    language = root.attrib.get("{http://www.w3.org/XML/1998/namespace}lang")
    sitename = base = ""
    used: set = set()
    pages: List[WikiPage] = []
    for child in root:
        tag = local(child.tag)
        if tag == "siteinfo":
            for item in child:
                if local(item.tag) == "sitename":
                    sitename = (item.text or "").strip()
                elif local(item.tag) == "base":
                    base = (item.text or "").strip()
        elif tag == "page":
            fields = {local(c.tag): c for c in child}
            if (fields.get("ns") is not None and (fields["ns"].text or "0").strip() != "0") or (
                "redirect" in fields
            ):
                continue
            title = (fields["title"].text or "").strip() if "title" in fields else ""
            revisions = [c for c in child if local(c.tag) == "revision"]
            wikitext = ""
            if revisions:
                text_el = next((c for c in revisions[-1] if local(c.tag) == "text"), None)
                wikitext = (text_el.text or "") if text_el is not None else ""
            markdown, _categories, _images = wikitext_to_markdown(wikitext)
            page_id = _unique_id(slugify(title, f"page-{len(pages) + 1}"), used)
            pages.append(_page(page_id, title, markdown.strip()))
    if not pages:
        raise WikiImportError("The MediaWiki XML has no main-namespace pages")

    repo_type, owner, repo = identity_from_url(base, sitename)
    return ImportedWiki(
        format="mediawiki_xml", repo_url=base, repo_type=repo_type, owner=owner, repo=repo,
        title=sitename or f"{repo} Wiki", description="", language=language, provider="", model="",
        pages=pages,
        notes=["MediaWiki XML is converted back from wikitext: formatting is best-effort "
               "and source-file lists, importance and related pages are not in the file."],
    )


# --------------------------------------------------------------------------
# ZIM
# --------------------------------------------------------------------------

_ZIM_INDEX_LINK_RE = re.compile(r'<a href="(pages/[^"]+\.html)">(.*?)</a>', re.DOTALL)
_ZIM_ARTICLE_RE = re.compile(r"<article>(.*)</article>", re.DOTALL)
_ZIM_MERMAID_RE = re.compile(r'<pre class="mermaid">(.*?)</pre>', re.DOTALL)
_ZIM_INTRO_LINK_RE = re.compile(r'<p><a href="([^"]+)">')


def _zim_html_to_markdown(page_html: str) -> str:
    from markdownify import markdownify

    article = _ZIM_ARTICLE_RE.search(page_html)
    body = article.group(1) if article else page_html
    body = re.sub(r"^\s*<h1>.*?</h1>", "", body, count=1, flags=re.DOTALL)

    diagrams: List[str] = []

    def stash(match: "re.Match") -> str:
        diagrams.append(html_lib.unescape(match.group(1)))
        return f"<p>HDWMERMAIDPLACEHOLDER{len(diagrams) - 1}</p>"

    body = _ZIM_MERMAID_RE.sub(stash, body)
    markdown = markdownify(body, heading_style="ATX", bullets="-", code_language_callback=_code_lang)
    for index, source in enumerate(diagrams):
        fence = f"```mermaid\n{source.strip()}\n```"
        markdown = markdown.replace(f"HDWMERMAIDPLACEHOLDER{index}", fence)
    return re.sub(r"\n{3,}", "\n\n", markdown).strip()


def _code_lang(el) -> Optional[str]:
    code = el.find("code") if hasattr(el, "find") else None
    classes = (code.get("class") if code is not None else None) or []
    for cls in classes:
        if cls.startswith("language-"):
            return cls[len("language-"):]
    return None


def parse_zim_export(data: bytes) -> ImportedWiki:
    from libzim.reader import Archive

    fd, tmp_path = tempfile.mkstemp(suffix=".zim")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        archive = Archive(tmp_path)
        try:
            return _parse_zim_archive(archive)
        finally:
            del archive
    finally:
        try:
            os.remove(tmp_path)
        except OSError:
            logger.debug("Could not remove temp ZIM %s", tmp_path)


def _zim_bytes(archive, path: str) -> Optional[bytes]:
    try:
        entry = archive.get_entry_by_path(path)
        if entry.is_redirect:
            entry = entry.get_redirect_entry()
        return bytes(entry.get_item().content)
    except KeyError:
        return None


def _zim_metadata(archive, key: str) -> str:
    try:
        return bytes(archive.get_metadata(key)).decode("utf-8", errors="replace")
    except (KeyError, RuntimeError):
        return ""


def _parse_zim_archive(archive) -> ImportedWiki:
    source = _zim_bytes(archive, ZIM_SOURCE_ITEM_PATH)
    if source is not None:
        try:
            wiki = parse_hdwreader_manifest_dict(json.loads(source.decode("utf-8")))
            wiki.format = "zim"
            return wiki
        except (ValueError, TypeError) as exc:
            logger.warning("Embedded %s unreadable, falling back to HTML: %s", ZIM_SOURCE_ITEM_PATH, exc)

    index_bytes = _zim_bytes(archive, "index.html")
    if index_bytes is None:
        raise WikiImportError(
            "This .zim was not exported by HackDeepWiki. Use “Import .zim archive” to browse it instead."
        )
    index_html = index_bytes.decode("utf-8", errors="replace")
    links = _ZIM_INDEX_LINK_RE.findall(index_html)
    if not links:
        raise WikiImportError(
            "This .zim has no HackDeepWiki page index. Use “Import .zim archive” to browse it instead."
        )
    intro = _ZIM_INTRO_LINK_RE.search(index_html)
    repo_url = html_lib.unescape(intro.group(1)) if intro else ""

    used: set = set()
    pages: List[WikiPage] = []
    for href, raw_title in links:
        page_html = _zim_bytes(archive, html_lib.unescape(href))
        if page_html is None:
            continue
        stem = html_lib.unescape(href)[len("pages/"):-len(".html")]
        title = html_lib.unescape(re.sub(r"<[^>]+>", "", raw_title)).strip()
        pages.append(_page(
            _unique_id(stem, used), title,
            _zim_html_to_markdown(page_html.decode("utf-8", errors="replace")),
        ))
    title = _zim_metadata(archive, "Title")
    description = _zim_metadata(archive, "Description")
    language = _zim_metadata(archive, "Language") or None
    repo_type, owner, repo = identity_from_url(repo_url, title)
    return ImportedWiki(
        format="zim", repo_url=repo_url, repo_type=repo_type, owner=owner, repo=repo,
        title=title or f"{repo} Wiki",
        description="" if description == title else description,
        language=language, provider="", model="", pages=pages,
        notes=["Older .zim export: pages were converted back from HTML, so formatting "
               "is best-effort and source-file lists / related pages are not restored."],
    )


def parse_hdwreader_manifest_dict(manifest: Dict[str, Any]) -> ImportedWiki:
    """The ``hdw/wiki.json`` item embedded in .zim exports: an hdwreader-style
    manifest whose page entries carry their Markdown inline as ``content``."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as zf:
        pages_meta = []
        for index, page in enumerate(manifest.get("pages") or []):
            member = f"pages/{index}.md"
            zf.writestr(member, str(page.get("content") or ""))
            pages_meta.append({**{k: v for k, v in page.items() if k != "content"}, "file": member})
        zf.writestr("manifest.json", json.dumps({**manifest, "pages": pages_meta}))
    return parse_hdwreader_export(buffer.getvalue())


# --------------------------------------------------------------------------
# Entry point
# --------------------------------------------------------------------------

_PARSERS = {
    "hdwreader": lambda data, name: parse_hdwreader_export(data),
    "obsidian": lambda data, name: parse_obsidian_export(data),
    "zim": lambda data, name: parse_zim_export(data),
    "mediawiki_xml": lambda data, name: parse_mediawiki_export(data),
    "json": lambda data, name: parse_json_export(data),
    "markdown": parse_markdown_export,
}


def parse_wiki_export(data: bytes, filename: str = "") -> ImportedWiki:
    if not data:
        raise WikiImportError("The file is empty")
    if len(data) > MAX_UPLOAD_BYTES:
        raise WikiImportError("The file is larger than 512 MiB")
    fmt = detect_format(data, filename)
    wiki = _PARSERS[fmt](data, filename)
    if not wiki.pages:
        raise WikiImportError("No wiki pages were found in the file")
    return wiki
