"""Fulltext endpoint for scraping complete GeneReview documents.

Provides REST API endpoint for retrieving comprehensive content from NCBI Bookshelf.
"""

import logging
import re
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Path, Query, Request
from rapidfuzz import fuzz, process

from genereview_link.api.client_manager import get_managed_client
from genereview_link.api.errors import StructuredHTTPException
from genereview_link.api.eutils_client import EutilsClient
from genereview_link.api.orchestration import (
    live_corpus_version,
    stamp_response_version,
)
from genereview_link.api.orchestration_errors import (
    fulltext_scrape_failed_error,
    invalid_nbk_id_error,
    upstream_ncbi_unavailable_error,
)
from genereview_link.api.untrusted_limits import collect_untrusted, guard_untrusted_limits
from genereview_link.mcp.untrusted_content import fence_untrusted_text
from genereview_link.models.genereview_models import (
    FullTextData,
    GeneReviewSection,
)
from genereview_link.models.sections import canonicalize_nbk_id
from genereview_link.services.genereview_service import (
    fence_fulltext_metadata,
    fence_section_prose,
)

router = APIRouter(prefix="/fulltext", tags=["Full Text"])

_SECTION_ALIASES: dict[str, str] = {
    "mgmt": "management",
    "tx": "management",
    "rx": "management",
    "dx": "diagnosis",
    "diag": "diagnosis",
    "cf": "clinical_features",
    "molgen": "molecular_genetics",
    "counseling": "genetic_counseling",
    "refs": "references",
}


def _build_section(section_data: dict[str, Any]) -> GeneReviewSection:
    """Recursively convert a raw section dict from the scraper into a GeneReviewSection.

    The scraper produces sections with optional ``level`` and ``subsections`` keys.
    Subsections are themselves raw dicts and must be converted recursively. Depth is
    bounded by the scraper (level 2 sections contain level 3 subsections whose
    ``subsections`` field is always an empty dict), so recursion terminates quickly.
    """
    raw_subsections = section_data.get("subsections") or {}
    subsections: dict[str, GeneReviewSection] = {
        key: _build_section(value) for key, value in raw_subsections.items()
    }
    return GeneReviewSection(
        title=section_data["title"],
        content=section_data["content"],
        level=section_data.get("level", 1),
        subsections=subsections,
    )


def _canonical_fulltext_nbk_id(raw: object, fallback_digits: str) -> str:
    value = str(raw or fallback_digits)
    if not value.upper().startswith("NBK"):
        value = f"NBK{value}"
    return canonicalize_nbk_id(value.upper())


def _filter_sections(
    sections: dict[str, GeneReviewSection], requested: str | None
) -> dict[str, GeneReviewSection]:
    """Filter ``sections`` by a comma-separated ``requested`` query string.

    Matching is fuzzy: a section is kept when its key (lowercased) equals any
    requested token OR contains a requested token as a substring. When
    ``requested`` is ``None`` or empty, all sections are returned unchanged.
    """
    if not requested:
        return sections
    tokens = [tok.strip().lower() for tok in requested.split(",") if tok.strip()]
    if not tokens:
        return sections

    matched: dict[str, GeneReviewSection] = {}
    keys = list(sections)
    for token in tokens:
        token_matched = False
        canonical = _SECTION_ALIASES.get(token, token)
        if canonical in sections:
            matched[canonical] = sections[canonical]
            token_matched = True

        for key in keys:
            if canonical in key.lower():
                matched[key] = sections[key]
                token_matched = True

        if not token_matched:
            result = process.extractOne(canonical, keys, scorer=fuzz.ratio, score_cutoff=70)
            if result is not None:
                matched[result[0]] = sections[result[0]]

    return matched


@router.get(
    "/{nbk_id}",
    response_model=FullTextData,
    summary="Fetch live NCBI Bookshelf full text when corpus passages are insufficient",
    description=(
        "Get a GeneReviews chapter's full text by NBK ID via a live Bookshelf scrape; "
        "returns title, url and text by section. Use it when corpus passages are "
        "insufficient. "
        "Use sections='management,diagnosis' to narrow the scrape; prefer corpus "
        "passage tools for indexed retrieval and citations. Returns structured "
        "errors/version stamping, with _meta.corpus_version for corpus context; "
        "fresh=true labels the response version as live:<timestamp>."
    ),
    operation_id="get_fulltext",
)
async def get_fulltext(
    request: Request,
    nbk_id: Annotated[
        str,
        Path(
            description="Bare NCBI Bookshelf ID, e.g. 'NBK1247'.",
            examples=["NBK1247"],
        ),
    ],
    client: Annotated[EutilsClient, Depends(get_managed_client)],
    sections: Annotated[
        str | None,
        Query(
            description=(
                "Optional comma-separated list of section keys to return "
                "(e.g. 'summary,diagnosis,management'). Matching is fuzzy: "
                "tokens match exact keys or any key containing the token as "
                "a substring. When omitted, all sections are returned."
            ),
            examples=["summary,diagnosis,management"],
        ),
    ] = None,
    fresh: bool = Query(
        False,
        description=(
            "Retained for backward compatibility; no longer affects versioning. "
            "Retrieval is ALWAYS a live Bookshelf scrape, so the response version "
            "is always live:<timestamp>."
        ),
    ),
) -> FullTextData:
    """Fetch live NCBI Bookshelf full text when corpus passages are insufficient."""
    try:
        nbk_id = canonicalize_nbk_id(nbk_id)
        # Clean up NBK ID - remove NBK prefix if present and ensure it's valid
        clean_id = re.sub(r"^NBK", "", nbk_id)
        if not clean_id.isdigit():
            raise invalid_nbk_id_error(nbk_id)

        # Construct the URL
        book_url = f"https://www.ncbi.nlm.nih.gov/books/NBK{clean_id}/"

        result = await client.scrape_genereview_comprehensive(book_url)

        if result.get("upstream_unavailable"):
            raise upstream_ncbi_unavailable_error("fetch full text")
        if result.get("error"):
            # Do NOT forward result["error"] -- it is upstream-influenceable; the
            # error text is severed at the client and here (fixed message only).
            raise fulltext_scrape_failed_error(nbk_id)

        # Convert sections to GeneReviewSection objects (propagating level/subsections)
        all_sections: dict[str, GeneReviewSection] = {
            key: _build_section(section_data)
            for key, section_data in result.get("sections", {}).items()
        }

        # Filter sections when the caller requested a specific subset
        filtered_sections = _filter_sections(all_sections, sections)

        canonical_nbk_id = _canonical_fulltext_nbk_id(result.get("nbk_id"), clean_id)
        # v1.1: fence every section's scraped prose (title + content), the scraped
        # metadata prose, AND the document title at the MCP serialization boundary.
        metadata = fence_fulltext_metadata(result.get("metadata", {}), doc_id=canonical_nbk_id)
        fenced_sections = {
            key: fence_section_prose(section, doc_id=canonical_nbk_id, record_path=key)
            for key, section in filtered_sections.items()
        }

        out = FullTextData(
            nbk_id=canonical_nbk_id,
            url=result.get("url", book_url),
            title=fence_untrusted_text(
                result.get("title", ""), source="genereviews", record_id=f"{canonical_nbk_id}#title"
            ),
            sections=fenced_sections,
            metadata=metadata,
        )
        # Aggregate the WHOLE response (recursive section tree + metadata refs)
        # into one limit check with the generous object ceiling.
        guard_untrusted_limits(collect_untrusted(out))
        stamp_response_version(
            out,
            # get_fulltext ALWAYS performs a live NCBI Bookshelf scrape, so the version must
            # reflect live provenance -- never the local corpus version (which was not used)
            # and never null. The retained ``fresh`` flag no longer changes this.
            corpus_version=live_corpus_version(),
        )
        return out
    except StructuredHTTPException:
        raise
    except Exception as e:
        logging.error("Error scraping NBK%s (%s)", nbk_id, type(e).__name__)
        raise upstream_ncbi_unavailable_error("fetch full text") from e
