"""Give a wiki release's Engraphis memory the wiki's real shape and its security findings.

``record_wiki_content`` stores one memory per page, chained only by reading
order. A wiki is more than that, and so is what we know about the repo:

* **Sections** -- each section becomes a memory; its pages (and subsections)
  are ``part_of`` it, and top-level sections are ``part_of`` the release
  overview.
* **Related pages** -- the generator's own ``relatedPages`` become ``related``
  links between page memories.
* **Diagrams** -- Mermaid blocks are stripped from page excerpts (their raw
  syntax turns into junk entities), so each diagram is stored separately as a
  readable "A → B" summary of what it shows, ``part_of`` its page.
* **Security scans** -- a dependency scan becomes an overview memory plus one
  memory per vulnerable package (advisories, reachability, file:line evidence,
  the exact upgrade); website scans one memory per finding category. Package
  memories link to the wiki pages that document the files using them.

Everything is deterministic (no LLM calls) and idempotent per workspace via the
ingest-state file, and existing releases are upgraded in place: their page
memories are found by ``metadata.page_id`` and linked, never duplicated.
"""

from __future__ import annotations

import html
import logging
import os
import re
from typing import Any, Dict, Iterable, List, Optional, Tuple

logger = logging.getLogger(__name__)

# Bump the suffix when the structure memories change shape: releases marked
# with an older one get their section/diagram memories rewritten.
STRUCTURE_KIND = "wiki_structure_v2"
_OLD_STRUCTURE_KINDS = ("wiki_structure",)
_STRUCTURE_MEMORY_KINDS = ("wiki_section", "wiki_diagram")
_MAX_DIAGRAMS_PER_PAGE = 6
_MAX_DIAGRAM_EDGES = 30
_MAX_DIAGRAM_CHARS = 1200
_MAX_SECURITY_PACKAGES = 60
_MAX_SECURITY_CATEGORIES = 30


# --------------------------------------------------------------------------
# Mermaid -> readable text
# --------------------------------------------------------------------------

_MERMAID_BLOCK_RE = re.compile(r"```(?:mermaid|mermaidjs|mmd)[^\n]*\n(.*?)```", re.DOTALL | re.IGNORECASE)
_NODE_RE = re.compile(
    r"([\w\-.]+)\s*"
    r"(\[\[.*?\]\]|\[\(.*?\)\]|\(\(.*?\)\)|\(\[.*?\]\)|\[/.*?/\]|\[\\.*?\\\]|\[.*?\]|\(.*?\)|\{\{.*?\}\}|\{.*?\}|>.*?\])?"
)
_ARROW_RE = re.compile(r"(<?-{2,}>?|<?={2,}>?|-\.+->?|--[ox]|<-->)")


def _clean_label(raw: Optional[str]) -> str:
    if not raw:
        return ""
    text = raw.strip()
    while len(text) >= 2 and text[0] in "[({>/\\" and text[-1] in "])}/\\":
        text = text[1:-1].strip()
    text = text.strip("\"'` ")
    text = re.sub(r"<br\s*/?>", " ", text, flags=re.IGNORECASE)
    text = re.sub(r"<[^>]+>", "", html.unescape(text))
    return re.sub(r"\s+", " ", text).strip()


_QUOTED_RE = re.compile(r'"[^"]*"')
_INLINE_LABEL_RE = re.compile(r"(--|==|-\.)\s+([^\s>|-][^>|]*?)\s+(-->|==>|\.->|---)")


def _flowchart_summary(lines: List[str]) -> Tuple[List[str], Dict[str, str]]:
    labels: Dict[str, str] = {}
    edges: List[str] = []
    quoted: List[str] = []

    def mask(match: "re.Match[str]") -> str:
        # Quoted text may contain "--" or "==" (e.g. {"searched == true"}),
        # which must not be read as arrows.
        quoted.append(match.group(0))
        return f"\x00{len(quoted) - 1}\x00"

    def unmask(text: str) -> str:
        return re.sub(r"\x00(\d+)\x00", lambda m: quoted[int(m.group(1))], text)

    def node(token: str) -> Optional[str]:
        token = token.strip().strip(";")
        if not token:
            return None
        match = _NODE_RE.match(token)
        if not match:
            return None
        node_id, shape = match.group(1), match.group(2)
        label = _clean_label(unmask(shape or ""))
        if label:
            labels[node_id] = label
        return node_id

    for line in lines:
        line = line.strip().rstrip(";")
        if not line or line.startswith(("%%", "classDef", "class ", "style ", "linkStyle", "click ",
                                        "subgraph", "end", "direction")):
            if line.startswith("subgraph"):
                title = _clean_label(line[len("subgraph"):].strip())
                if title:
                    edges.append(f"[group: {title}]")
            continue
        line = _QUOTED_RE.sub(mask, line)
        # "A -- yes --> B" is the same edge as "A -->|yes| B".
        line = _INLINE_LABEL_RE.sub(lambda m: f"{m.group(3)}|{m.group(2)}|", line)
        if not _ARROW_RE.search(line):
            node(line)
            continue
        # Split "A -->|x| B --> C" into nodes and edge labels.
        parts = re.split(r"\s*(<?-{2,}>?|<?={2,}>?|-\.+->|-\.-|--[ox]|<-->)\s*", line)
        tokens: List[Tuple[str, str]] = []  # (node, label-of-edge-into-it)
        pending_label = ""
        for index, part in enumerate(parts):
            if index % 2 == 1:
                continue
            text = part
            label_match = re.match(r"^\|([^|]*)\|\s*(.*)$", text)
            if label_match:
                pending_label = _clean_label(unmask(label_match.group(1)))
                text = label_match.group(2)
            inline = re.match(r"^(.*?)\s+--\s+(.+)$", text)
            if inline and index == 0:
                text = inline.group(1)
            node_id = node(text)
            if node_id:
                tokens.append((node_id, pending_label))
                pending_label = ""
        for (a, _), (b, label) in zip(tokens, tokens[1:]):
            edges.append(f"{a} → {b}" + (f" ({label})" if label else ""))
    return edges, labels


def _sequence_summary(lines: List[str]) -> List[str]:
    aliases: Dict[str, str] = {}
    steps: List[str] = []
    for line in lines:
        line = line.strip()
        decl = re.match(r"^(?:participant|actor)\s+(\S+)(?:\s+as\s+(.+))?$", line)
        if decl:
            aliases[decl.group(1)] = _clean_label(decl.group(2) or decl.group(1))
            continue
        msg = re.match(r"^([^-\s>]+)\s*-{1,2}>{1,2}[+-]?\s*([^:]+):\s*(.*)$", line)
        if msg:
            a, b = msg.group(1).strip(), msg.group(2).strip()
            steps.append(f"{aliases.get(a, a)} → {aliases.get(b, b)}: {_clean_label(msg.group(3))}")
    return steps


def mermaid_summaries(markdown: str) -> List[Tuple[str, str]]:
    """``(diagram_type, readable summary)`` for each Mermaid block in a page."""
    out: List[Tuple[str, str]] = []
    for block in _MERMAID_BLOCK_RE.findall(markdown or "")[:_MAX_DIAGRAMS_PER_PAGE]:
        lines = [ln for ln in block.splitlines() if ln.strip() and not ln.strip().startswith("%%")]
        if not lines:
            continue
        head = lines[0].strip().split()[0]
        body = lines[1:]
        kind = head
        if head in ("graph", "flowchart"):
            edges, labels = _flowchart_summary(body)
            named = [e for e in edges[:_MAX_DIAGRAM_EDGES]]
            for node_id, label in labels.items():
                named = [re.sub(rf"(?<![\w.-]){re.escape(node_id)}(?![\w.-])", label, e) for e in named]
            text = "; ".join(named) if named else ", ".join(list(labels.values())[:_MAX_DIAGRAM_EDGES])
        elif head == "sequenceDiagram":
            text = "; ".join(_sequence_summary(body)[:_MAX_DIAGRAM_EDGES])
        elif head == "classDiagram":
            names = re.findall(r"^\s*class\s+([A-Za-z0-9_]+)", block, re.MULTILINE)
            rels = re.findall(r"^\s*([A-Za-z0-9_]+)\s*[<|*o.\-]+[>|*o.\-]*\s*([A-Za-z0-9_]+)", block, re.MULTILINE)
            text = "classes: " + ", ".join(dict.fromkeys(names)) if names else ""
            if rels:
                text += ("; " if text else "") + "; ".join(f"{a} — {b}" for a, b in rels[:_MAX_DIAGRAM_EDGES])
        elif head == "erDiagram":
            rels = re.findall(r"^\s*([A-Za-z0-9_\-]+)\s+[|}o{.\-]+\s+([A-Za-z0-9_\-]+)\s*:\s*(.+)$", block, re.MULTILINE)
            text = "; ".join(f"{a} — {b} ({_clean_label(c)})" for a, b, c in rels[:_MAX_DIAGRAM_EDGES])
        elif head.startswith("stateDiagram"):
            rels = re.findall(r"^\s*(\S+)\s*-->\s*(\S+?)(?:\s*:\s*(.+))?$", block, re.MULTILINE)
            text = "; ".join(f"{a} → {b}" + (f" ({c.strip()})" if c else "") for a, b, c in rels[:_MAX_DIAGRAM_EDGES])
        else:
            text = ""
        text = text.strip()
        if text:
            out.append((kind, text[:_MAX_DIAGRAM_CHARS]))
    return out


# --------------------------------------------------------------------------
# Existing memories of a workspace
# --------------------------------------------------------------------------

def _meta(memory: dict) -> dict:
    raw = memory.get("metadata")
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        try:
            import json

            value = json.loads(raw)
            return value if isinstance(value, dict) else {}
        except ValueError:
            return {}
    return {}


def existing_ids(workspace: str) -> Tuple[str, Dict[str, str]]:
    """``(overview_id, {page_id: memory_id})`` of the current wiki memories."""
    from api import engraphis_integration as eng

    svc = eng.get_service()
    if svc is None:
        return "", {}
    with eng._LOCK:
        try:
            dump = svc.export_workspace(workspace=workspace)
        except Exception as exc:  # noqa: BLE001 - a missing workspace is normal
            logger.debug("Engraphis export of %s failed: %s", workspace, exc)
            return "", {}
    overview_id = ""
    pages: Dict[str, str] = {}
    for memory in dump.get("memories") or []:
        if memory.get("expired_at") or memory.get("valid_to"):
            continue
        meta = _meta(memory)
        kind = meta.get("kind")
        if kind == "wiki_overview" and not overview_id:
            overview_id = str(memory.get("id") or "")
        elif kind == "wiki_page" and meta.get("page_id"):
            pages.setdefault(str(meta["page_id"]), str(memory.get("id") or ""))
    return overview_id, pages


# --------------------------------------------------------------------------
# Wiki structure
# --------------------------------------------------------------------------

def _as_dict(value: Any) -> dict:
    if isinstance(value, dict):
        return value
    dump = getattr(value, "model_dump", None)
    return dump() if callable(dump) else {}


def enrich_wiki_memory(*, owner: str, repo: str, version: int, wiki_structure: Any,
                       pages: List[dict], page_ids: Dict[str, str], overview_id: str) -> dict:
    """Add sections, related-page links and diagram memories to a release
    workspace whose page memories already exist (``page_ids``)."""
    from api import engraphis_integration as eng
    from api.memory.workspaces import workspace_for_version

    workspace = workspace_for_version(owner, repo, version)
    if eng._has_memory(workspace, STRUCTURE_KIND):
        return {"skipped": True}
    relinked = any(eng._has_memory(workspace, kind) for kind in _OLD_STRUCTURE_KINDS)
    if relinked:
        _forget_structure(workspace)
    structure = _as_dict(wiki_structure)
    titles = {str(p.get("id")): str(p.get("title") or p.get("id")) for p in pages}
    stats = {"sections": 0, "related": 0, "diagrams": 0}

    # Sections (and subsections) -------------------------------------------
    sections = {str(_as_dict(s).get("id")): _as_dict(s) for s in structure.get("sections") or []}
    roots = [str(r) for r in structure.get("rootSections") or structure.get("root_sections") or []]
    section_ids: Dict[str, str] = {}
    for sid, section in sections.items():
        page_list = [titles.get(str(p), str(p)) for p in section.get("pages") or []]
        subs = [str(_as_dict(sections.get(str(s), {})).get("title") or s) for s in section.get("subsections") or []]
        body = f"{owner}/{repo} -- wiki v{version} section \"{section.get('title') or sid}\"."
        if page_list:
            body += " Pages: " + ", ".join(page_list) + "."
        if subs:
            body += " Subsections: " + ", ".join(subs) + "."
        memory_id = eng.remember_detailed(
            workspace, body, mtype="semantic", source="hackdeepwiki",
            title=f"Section: {section.get('title') or sid}"[:120],
            metadata={"kind": "wiki_section", "version": version, "section_id": sid},
        )["id"]
        if memory_id:
            section_ids[sid] = memory_id
            stats["sections"] += 1
    in_parent: set = set()
    for sid, section in sections.items():
        mid = section_ids.get(sid)
        if not mid:
            continue
        for child in section.get("subsections") or []:
            child_id = section_ids.get(str(child))
            if child_id and child_id != mid:
                eng.link(workspace, child_id, mid, relation="part_of",
                         reason=f"subsection of '{section.get('title') or sid}'")
                in_parent.add(str(child))
        for page_id in section.get("pages") or []:
            page_mid = page_ids.get(str(page_id))
            if page_mid:
                eng.link(workspace, page_mid, mid, relation="part_of",
                         reason=f"page of section '{section.get('title') or sid}'")
    if overview_id:
        top = roots or [sid for sid in sections if sid not in in_parent]
        for sid in top:
            if section_ids.get(sid):
                eng.link(workspace, section_ids[sid], overview_id, relation="part_of",
                         reason=f"top-level section of wiki v{version}")

    # Related pages (already linked by an older structure pass) ------------
    for page in pages if not relinked else []:
        a = page_ids.get(str(page.get("id")))
        for rid in page.get("relatedPages") or []:
            b = page_ids.get(str(rid))
            if a and b and a != b and eng.link(
                workspace, a, b, relation="related",
                reason=f"the wiki lists '{titles.get(str(rid), rid)}' as related to '{page.get('title')}'",
            ):
                stats["related"] += 1

    # Diagrams ------------------------------------------------------------
    for page in pages:
        page_mid = page_ids.get(str(page.get("id")))
        title = str(page.get("title") or page.get("id") or "")
        for index, (kind, summary) in enumerate(mermaid_summaries(str(page.get("content") or "")), 1):
            body = (f"{owner}/{repo} -- {kind} diagram {index} in wiki page \"{title}\" "
                    f"(v{version}) shows: {summary}")
            memory_id = eng.remember_detailed(
                workspace, body, mtype="semantic", source="hackdeepwiki",
                title=f"Diagram {index}: {title}"[:120],
                metadata={"kind": "wiki_diagram", "version": version,
                          "page_id": str(page.get("id") or ""), "diagram": kind},
            )["id"]
            if memory_id:
                stats["diagrams"] += 1
                if page_mid:
                    eng.link(workspace, memory_id, page_mid, relation="part_of",
                             reason=f"diagram drawn in '{title}'")

    eng._mark_ingested(workspace, STRUCTURE_KIND, version=version, **stats)
    logger.info("Engraphis: wiki structure of %s/%s v%s -> %s", owner, repo, version, stats)
    return stats


def _forget_structure(workspace: str) -> int:
    """Forget the section/diagram memories an older structure pass wrote."""
    from api import engraphis_integration as eng

    svc = eng.get_service()
    if svc is None:
        return 0
    with eng._LOCK:
        try:
            dump = svc.export_workspace(workspace=workspace)
        except Exception:  # noqa: BLE001
            return 0
    forgotten = 0
    for memory in dump.get("memories") or []:
        if memory.get("expired_at") or memory.get("valid_to"):
            continue
        if _meta(memory).get("kind") in _STRUCTURE_MEMORY_KINDS:
            with eng._LOCK:
                try:
                    svc.forget(str(memory["id"]), workspace=workspace,
                               reason="rewritten by a newer wiki structure pass", actor="hackdeepwiki")
                    forgotten += 1
                except Exception as exc:  # noqa: BLE001
                    logger.debug("forget %s failed: %s", memory.get("id"), exc)
    return forgotten


def upgrade_release(*, owner: str, repo: str, repo_type: str, language: str, version: int) -> dict:
    """Bring an existing release's memory up to the structured shape without
    regenerating the wiki: page memories are reused, only what is missing is
    added. Releases never ingested at all get the full ingestion."""
    import asyncio

    from api import engraphis_integration as eng
    from api.memory.workspaces import workspace_for_version
    from api.services.wiki_cache import read_wiki_cache

    if eng.get_service() is None:
        return {"skipped": "engraphis unavailable"}
    cached = asyncio.run(read_wiki_cache(owner, repo, repo_type, language, version=version))
    if cached is None:
        return {"skipped": "no such release"}
    workspace = workspace_for_version(owner, repo, version)
    if not eng._has_memory(workspace, "wiki_content"):
        eng.record_wiki_content(owner=owner, repo=repo, version=version,
                                wiki_structure=cached.wiki_structure,
                                generated_pages=cached.generated_pages)
        return {"ingested": True}
    pages = eng._pages_from_structure(cached.wiki_structure, cached.generated_pages)
    overview_id, page_ids = existing_ids(workspace)
    return enrich_wiki_memory(owner=owner, repo=repo, version=version,
                              wiki_structure=cached.wiki_structure, pages=pages,
                              page_ids=page_ids, overview_id=overview_id)


# --------------------------------------------------------------------------
# Security scans
# --------------------------------------------------------------------------

_REACH_TEXT = {
    "vulnerable_symbol_used": "the code CALLS a function the advisory names as vulnerable (reachable)",
    "imported": "the package is imported by the code",
    "imported_symbol_not_seen": "imported, but the vulnerable function was not seen being called",
    "not_imported": "not imported anywhere in the code (lower risk)",
    "unknown": "reachability unknown",
}
_SEV_RANK = {"CRITICAL": 0, "HIGH": 1, "MEDIUM": 2, "LOW": 3, "UNKNOWN": 4}


def _latest_release(owner: str, repo: str, repo_type: str, language: str) -> Optional[int]:
    from api.services.wiki_cache import list_repo_cache_files, parse_cache_version

    versions = [parse_cache_version(os.path.basename(p))
                for p in list_repo_cache_files(repo_type, owner, repo, language)]
    return max(versions) if versions else None


def _page_files(owner: str, repo: str, repo_type: str, language: str, version: int) -> Dict[str, List[str]]:
    import asyncio

    from api.services.wiki_cache import read_wiki_cache

    cached = asyncio.run(read_wiki_cache(owner, repo, repo_type, language, version=version))
    if cached is None:
        return {}
    return {page.id: list(page.filePaths or []) for page in cached.wiki_structure.pages}


def record_security_report(*, report: dict, kind: str, scan_version: int) -> dict:
    """Store a saved dependency (``kind='dependency'``) or website
    (``kind='website'``) scan in the memory of the repo's latest wiki release."""
    from api import engraphis_integration as eng
    from api.memory.workspaces import workspace_for_version

    owner, repo = str(report.get("owner") or ""), str(report.get("repo") or "")
    repo_type = str(report.get("repo_type") or ("website" if kind == "website" else ""))
    language = str(report.get("language") or "en")
    if eng.get_service() is None or not owner or not repo:
        return {"skipped": "engraphis unavailable or no identity"}
    version = _latest_release(owner, repo, repo_type, language)
    if version is None:
        return {"skipped": "no wiki release to attach to"}
    workspace = workspace_for_version(owner, repo, version)
    marker = f"security_{kind}_v{scan_version}"
    if eng._has_memory(workspace, marker):
        return {"skipped": "already recorded"}
    eng.ensure_workspace(workspace)
    overview_id, page_ids = existing_ids(workspace)
    if kind == "dependency":
        stats = _record_dependency_scan(eng, workspace, report, scan_version, overview_id, page_ids,
                                        _page_files(owner, repo, repo_type, language, version))
    else:
        stats = _record_website_scan(eng, workspace, report, scan_version, overview_id)
    if stats.get("written"):
        eng._mark_ingested(workspace, marker, **stats)
    return stats


def _finding_line(f: dict) -> str:
    score = f" CVSS {f['cvss_score']}" if f.get("cvss_score") is not None else ""
    return f"{f.get('id')} ({f.get('severity', 'UNKNOWN')}{score}): {str(f.get('summary') or '').strip()[:160]}"


def _record_dependency_scan(eng, workspace: str, report: dict, scan_version: int,
                            overview_id: str, page_ids: Dict[str, str],
                            page_files: Dict[str, List[str]]) -> dict:
    from api.vuln_common.remediation import _version_key
    from api.vuln_scanner.models import worst_reachability

    findings = [f for f in report.get("all_findings") or [] if isinstance(f, dict) and f.get("package_name")]
    scanned = int(report.get("total_dependencies_scanned") or 0)
    if not findings and scanned == 0:
        return {"written": 0, "skipped": "scan found no dependency manifests"}
    owner, repo = report.get("owner"), report.get("repo")
    by_pkg: Dict[Tuple[str, str], List[dict]] = {}
    for f in findings:
        by_pkg.setdefault((f.get("package_ecosystem", ""), f["package_name"]), []).append(f)

    def urgency(item):
        items = item[1]
        sev = min(_SEV_RANK.get(i.get("severity") or "UNKNOWN", 4) for i in items)
        reach = 0 if any(i.get("reachability") == "vulnerable_symbol_used" for i in items) else 1
        return (reach, sev, -len(items))

    ranked = sorted(by_pkg.items(), key=urgency)
    counts = report.get("counts") or {}
    summary = (f"Dependency security scan v{scan_version} of {owner}/{repo} "
               f"({str(report.get('generated_at') or '')[:10]}): {scanned} dependencies scanned, "
               f"{len(findings)} known vulnerabilities in {len(by_pkg)} packages "
               f"(critical {counts.get('CRITICAL', 0)}, high {counts.get('HIGH', 0)}, "
               f"medium {counts.get('MEDIUM', 0)}, low {counts.get('LOW', 0)}).")
    if ranked:
        summary += " Most urgent: " + ", ".join(
            f"{name}@{items[0].get('installed_version', '')}" for (_, name), items in ranked[:5]) + "."
    else:
        summary += " No known vulnerable dependency."
    scan_id = eng.remember_detailed(
        workspace, summary, mtype="semantic", source="hackdeepwiki",
        title=f"Dependency security scan v{scan_version}",
        metadata={"kind": "security_overview", "scan": "dependency", "scan_version": scan_version},
    )["id"]
    written = 1 if scan_id else 0
    if scan_id and overview_id:
        eng.link(workspace, scan_id, overview_id, relation="references",
                 reason="security scan of the project this wiki documents")

    for (eco, name), items in ranked[:_MAX_SECURITY_PACKAGES]:
        first = items[0]
        traits = [eco, first.get("category") or ""]
        if not any(i.get("direct", True) for i in items):
            traits.append("transitive")
        if all(i.get("dev") for i in items):
            traits.append("dev-only")
        reach = worst_reachability(i.get("reachability") for i in items)
        lines = [f"{name}@{first.get('installed_version', '')} ({', '.join(t for t in traits if t)}) "
                 f"in {owner}/{repo} has {len(items)} known vulnerabilit{'y' if len(items) == 1 else 'ies'}:"]
        lines += [f"- {_finding_line(i)}" for i in items[:8]]
        lines.append(f"Reachability: {_REACH_TEXT.get(reach, reach)}.")
        evidence: List[str] = []
        files: set = set()
        for i in items:
            for hit in i.get("usage_evidence") or []:
                loc = f"{hit.get('file')}:{hit.get('line')}"
                files.add(str(hit.get("file")))
                if len(evidence) < 6 and loc not in evidence:
                    evidence.append(f"{loc} `{str(hit.get('code') or '').strip()[:100]}`")
            files.update(str(p) for p in i.get("usage_files") or [])
        if evidence:
            lines.append("Used at: " + "; ".join(evidence) + ".")
        fixed = [i.get("fixed_version") for i in items if i.get("fixed_version")]
        if fixed:
            target = max(fixed, key=_version_key)
            command = next((i.get("upgrade_command") for i in items if i.get("upgrade_command")), "")
            lines.append(f"Fix: upgrade to {target} or later" + (f" -- `{command}`" if command else "") + ".")
        else:
            lines.append("No fixed version published yet: apply the advisory workaround or replace it.")
        pkg_id = eng.remember_detailed(
            workspace, "\n".join(lines), mtype="semantic", source="hackdeepwiki",
            title=f"Vulnerable dependency: {name}@{first.get('installed_version', '')}"[:120],
            metadata={"kind": "security_package", "scan_version": scan_version,
                      "package": name, "ecosystem": eco, "reachability": reach},
        )["id"]
        if not pkg_id:
            continue
        written += 1
        if scan_id:
            eng.link(workspace, pkg_id, scan_id, relation="part_of", reason="finding of this scan")
        for page_id, page_paths in page_files.items():
            shared = files.intersection(page_paths)
            if shared and page_ids.get(page_id):
                eng.link(workspace, pkg_id, page_ids[page_id], relation="references",
                         reason=f"used in {sorted(shared)[0]}, which this page documents")
    return {"written": written, "packages": len(by_pkg)}


def _record_website_scan(eng, workspace: str, report: dict, scan_version: int, overview_id: str) -> dict:
    findings = [f for f in report.get("findings") or report.get("all_findings") or [] if isinstance(f, dict)]
    findings = [f for f in findings if not f.get("ai_dismissed")]
    site = report.get("site_url") or report.get("repo") or ""
    summary = (f"Website security scan v{scan_version} of {site} "
               f"({str(report.get('generated_at') or '')[:10]}): {len(findings)} findings.")
    scan_id = eng.remember_detailed(
        workspace, summary, mtype="semantic", source="hackdeepwiki",
        title=f"Website security scan v{scan_version}",
        metadata={"kind": "security_overview", "scan": "website", "scan_version": scan_version},
    )["id"]
    written = 1 if scan_id else 0
    if scan_id and overview_id:
        eng.link(workspace, scan_id, overview_id, relation="references", reason="security scan of this site")
    by_cat: Dict[str, List[dict]] = {}
    for f in findings:
        by_cat.setdefault(str(f.get("category") or "other"), []).append(f)
    for category, items in list(by_cat.items())[:_MAX_SECURITY_CATEGORIES]:
        items.sort(key=lambda i: _SEV_RANK.get(i.get("severity") or "UNKNOWN", 4))
        lines = [f"{site} -- {category} findings ({len(items)}):"]
        for i in items[:10]:
            where = f" at {i.get('url')}" if i.get("url") else ""
            fix = f" Fix: {str(i.get('remediation') or '').strip()[:160]}" if i.get("remediation") else ""
            lines.append(f"- [{i.get('severity', 'UNKNOWN')}] {i.get('title')}{where}.{fix}")
        cat_id = eng.remember_detailed(
            workspace, "\n".join(lines), mtype="semantic", source="hackdeepwiki",
            title=f"Website {category} findings"[:120],
            metadata={"kind": "security_category", "scan_version": scan_version, "category": category},
        )["id"]
        if cat_id:
            written += 1
            if scan_id:
                eng.link(workspace, cat_id, scan_id, relation="part_of", reason="finding of this scan")
    return {"written": written, "categories": len(by_cat)}


# --------------------------------------------------------------------------
# Startup backfill: upgrade what already exists, no regeneration
# --------------------------------------------------------------------------

def _iter_releases() -> Iterable[Tuple[str, str, str, str, int]]:
    import json

    from api.services.wiki_cache import parse_cache_version
    from api.wiki_cache_paths import WIKI_CACHE_DIR, WIKI_CACHE_FILE_PREFIX

    try:
        names = os.listdir(WIKI_CACHE_DIR)
    except OSError:
        return
    for name in names:
        if not (name.startswith(WIKI_CACHE_FILE_PREFIX) and name.endswith(".json")):
            continue
        try:
            with open(os.path.join(WIKI_CACHE_DIR, name), encoding="utf-8") as fh:
                payload = json.load(fh)
        except (OSError, ValueError):
            continue
        info = payload.get("repo") or {}
        if not (info.get("owner") and info.get("repo") and info.get("type")):
            continue
        # <prefix><type>_<owner>_<repo>_<lang>[_comprehensive_N][_vN].json
        stem = f"{WIKI_CACHE_FILE_PREFIX}{info['type']}_{info['owner']}_{info['repo']}_"
        if not name.startswith(stem):
            continue
        lang = re.split(r"[_.]", name[len(stem):], maxsplit=1)[0]
        if lang:
            yield info["owner"], info["repo"], info["type"], lang, parse_cache_version(name)


def enqueue_backfill() -> int:
    """Queue structure upgrades for releases ingested before this existed,
    and memory ingestion for the latest saved security scans. Cheap when
    everything is up to date (state-file lookups only)."""
    from api import engraphis_integration as eng
    from api.jobs.queue import enqueue
    from api.memory.workspaces import workspace_for_version
    from api.services.security_cache import (
        VULN_CACHE_PREFIX,
        WEB_VULN_CACHE_PREFIX,
        list_cache_files_for_prefix,
        parse_cache_version,
    )
    from api.storage import repo_key

    if eng.get_service() is None:
        return 0
    queued = 0
    for owner, repo, repo_type, language, version in _iter_releases():
        workspace = workspace_for_version(owner, repo, version)
        if eng._has_memory(workspace, "wiki_content") and not eng._has_memory(workspace, STRUCTURE_KIND):
            enqueue("engraphis.structure", repo_key(owner, repo, repo_type),
                    {"owner": owner, "repo": repo, "repo_type": repo_type,
                     "language": language, "version": version})
            queued += 1
    latest: Dict[Tuple[str, str], Tuple[int, str]] = {}
    for kind, prefix in (("dependency", VULN_CACHE_PREFIX + "_"), ("website", WEB_VULN_CACHE_PREFIX + "_")):
        for path in list_cache_files_for_prefix(prefix):
            identity = re.sub(r"_v\d+\.json$", "", os.path.basename(path))
            version = parse_cache_version(os.path.basename(path))
            if version > latest.get((kind, identity), (-1, ""))[0]:
                latest[(kind, identity)] = (version, path)
    for (kind, _identity), (version, path) in latest.items():
        if _security_recorded(path, kind, version):
            continue
        enqueue("engraphis.security", f"security:{os.path.basename(path)}",
                {"path": path, "kind": kind, "scan_version": version})
        queued += 1
    return queued


def _security_recorded(path: str, kind: str, version: int) -> bool:
    import json

    from api import engraphis_integration as eng
    from api.memory.workspaces import workspace_for_version

    try:
        with open(path, encoding="utf-8") as fh:
            report = json.load(fh)
    except (OSError, ValueError):
        return True  # unreadable: nothing to record
    owner, repo = str(report.get("owner") or ""), str(report.get("repo") or "")
    repo_type = str(report.get("repo_type") or ("website" if kind == "website" else ""))
    release = _latest_release(owner, repo, repo_type, str(report.get("language") or "en"))
    if release is None:
        return True
    return eng._has_memory(workspace_for_version(owner, repo, release), f"security_{kind}_v{version}")


def record_security_file(path: str, kind: str, scan_version: int) -> dict:
    import json

    with open(path, encoding="utf-8") as fh:
        report = json.load(fh)
    return record_security_report(report=report, kind=kind, scan_version=scan_version)
