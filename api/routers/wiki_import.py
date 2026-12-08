"""Import a wiki from any HackDeepWiki export file (see api/wiki_import.py)."""

from __future__ import annotations

import asyncio
import logging
from typing import Optional

from fastapi import APIRouter, HTTPException, Query, Request

from api.config import normalize_language
from api.models import RepoInfo, WikiCacheRequest, WikiStructureModel
from api.services.wiki_cache import save_wiki_cache
from api.wiki_import import MAX_UPLOAD_BYTES, WikiImportError, parse_wiki_export

logger = logging.getLogger(__name__)
router = APIRouter(tags=["wiki"])


def _restore_report(save, report: dict, owner: str, repo: str, repo_type: str, language: str) -> bool:
    """Re-key a bundled security report to the imported wiki's identity so the
    wiki page finds it, then store it as a new report version."""
    try:
        save({**report, "owner": owner, "repo": repo, "repo_type": repo_type, "language": language})
        return True
    except (OSError, TypeError, ValueError) as exc:
        logger.warning("Could not restore bundled security report: %s", exc)
        return False


@router.post("/api/wiki/import")
async def import_wiki_export(
    request: Request,
    filename: str = Query("", max_length=512, description="Original file name (format hint only)"),
    language: Optional[str] = Query(None, max_length=16, description="Override the wiki language"),
    restore_security: bool = Query(True, description="Restore bundled security reports (.hdwreader)"),
    restore_memory: bool = Query(True, description="Restore bundled Engraphis memory (.hdwreader)"),
):
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="The file is larger than 512 MiB")
    data = await request.body()
    try:
        wiki = await asyncio.to_thread(parse_wiki_export, data, filename)
    except WikiImportError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("Wiki import failed for %r", filename)
        raise HTTPException(status_code=400, detail="Could not read this export file") from exc

    lang = normalize_language(language or wiki.language)
    is_url = wiki.repo_url.startswith(("http://", "https://"))
    repo_info = RepoInfo(
        owner=wiki.owner,
        repo=wiki.repo,
        type=wiki.repo_type,
        repoUrl=wiki.repo_url if is_url else None,
        localPath=wiki.repo_url if wiki.repo_type == "local" else None,
    )
    cache_request = WikiCacheRequest(
        repo=repo_info,
        language=lang,
        wiki_structure=WikiStructureModel(
            id="wiki",
            title=wiki.title,
            description=wiki.description,
            pages=wiki.pages,
            sections=wiki.sections,
            rootSections=wiki.root_sections,
        ),
        generated_pages={page.id: page for page in wiki.pages},
        provider=wiki.provider,
        model=wiki.model,
        comprehensive=True,
        page_count=max(1, min(50, len(wiki.pages))),
    )
    version = await save_wiki_cache(cache_request)
    if version is None:
        raise HTTPException(status_code=500, detail="Failed to save the imported wiki")

    restored: list[str] = []
    if restore_security and (wiki.vuln_report or wiki.web_vuln_report):
        from api.services.security_cache import save_vuln_cache, save_web_vuln_cache

        if wiki.vuln_report and _restore_report(
            save_vuln_cache, wiki.vuln_report, wiki.owner, wiki.repo, wiki.repo_type, lang
        ):
            restored.append("dependency")
        if wiki.web_vuln_report and _restore_report(
            save_web_vuln_cache, wiki.web_vuln_report, wiki.owner, wiki.repo, wiki.repo_type, lang
        ):
            restored.append("website")

    memory: dict = {}
    if wiki.engraphis_memory:
        from api.memory.portable import summary

        memory = {"bundled": summary(wiki.engraphis_memory), "queued": False}
        if restore_memory:
            try:
                from api.jobs.queue import enqueue
                from api.storage import repo_key

                # Queued after the save's own engraphis.release/content jobs for
                # this repo, so the regenerated wiki pages land first.
                enqueue("engraphis.import", repo_key(wiki.owner, wiki.repo, wiki.repo_type), {
                    "bundle": wiki.engraphis_memory, "owner": wiki.owner,
                    "repo": wiki.repo, "version": version,
                })
                memory["queued"] = True
            except Exception as exc:  # noqa: BLE001 - the wiki itself is already saved
                logger.warning("Could not queue the Engraphis memory import: %s", exc)
                memory["error"] = str(exc)

    logger.info(
        "Imported %s wiki %s/%s (%s) as v%s with %d pages",
        wiki.format, wiki.owner, wiki.repo, wiki.repo_type, version, len(wiki.pages),
    )
    return {
        "format": wiki.format,
        "owner": wiki.owner,
        "repo": wiki.repo,
        "repo_type": wiki.repo_type,
        "repo_url": wiki.repo_url,
        "language": lang,
        "version": version,
        "title": wiki.title,
        "page_count": len(wiki.pages),
        "restored_reports": restored,
        "memory": memory,
        "notes": wiki.notes,
    }
