"""A live NCBI failure is reported as one, and is not remembered as the answer."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI

from genereview_link.api.client_manager import ClientManager, get_managed_client
from genereview_link.api.eutils_client import EutilsClient
from genereview_link.api.routes import fulltext
from genereview_link.api.routes.chapters import _strip_overlap
from genereview_link.services.genereview_service import GeneReviewService

BOOK_URL = "https://www.ncbi.nlm.nih.gov/books/NBK1247/"
CHAPTER_HTML = (Path(__file__).parents[1] / "fixtures" / "NBK1247_BRCA1.html").read_text(
    encoding="utf-8"
)
REQUEST = httpx.Request("GET", BOOK_URL)


def _status_error(status: int) -> httpx.HTTPStatusError:
    response = httpx.Response(status, request=REQUEST)
    return httpx.HTTPStatusError("upstream", request=REQUEST, response=response)


def _client(monkeypatch: pytest.MonkeyPatch, *pages: Any) -> tuple[EutilsClient, AsyncMock]:
    client = EutilsClient()
    web = AsyncMock(side_effect=pages)
    monkeypatch.setattr(client, "_make_web_request", web)
    monkeypatch.setattr(
        client, "search_genereviews", AsyncMock(return_value={"ids": ["20301425"], "count": 1})
    )
    monkeypatch.setattr(client, "get_book_url_from_pmid", AsyncMock(return_value=BOOK_URL))
    return client, web


@pytest.mark.asyncio
async def test_second_scrape_attempt_is_used(monkeypatch: pytest.MonkeyPatch) -> None:
    page = httpx.Response(200, text=CHAPTER_HTML)
    client, _ = _client(monkeypatch, httpx.ReadTimeout("slow"), page)
    service = GeneReviewService(client=client)

    review = await service.get_genereview_comprehensive(
        "BRCA1", include_abstract=False, include_links=False
    )

    assert "BRCA1" in review.title.text
    assert review.management is not None
    await service.close()


@pytest.mark.asyncio
async def test_incomplete_review_is_served_but_not_cached(monkeypatch: pytest.MonkeyPatch) -> None:
    page = httpx.Response(200, text=CHAPTER_HTML)
    client, web = _client(monkeypatch, page, page, page)
    abstract = AsyncMock(
        side_effect=[httpx.ReadTimeout("slow"), {"pmid": "20301425", "title": "T", "abstract": "A"}]
    )
    monkeypatch.setattr(client, "fetch_abstract", abstract)
    service = GeneReviewService(client=client)

    first = await service.get_genereview_comprehensive("BRCA1", include_links=False)
    second = await service.get_genereview_comprehensive("BRCA1", include_links=False)
    third = await service.get_genereview_comprehensive("BRCA1", include_links=False)

    assert first.abstract_data is None
    assert second.abstract_data is not None
    assert third.abstract_data is not None
    assert abstract.await_count == 2  # the complete review is cached
    assert web.await_count == 2
    await service.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failure", "status", "code"),
    [
        (httpx.ConnectTimeout("slow"), 502, "upstream_ncbi_unavailable"),
        (_status_error(503), 502, "upstream_ncbi_unavailable"),
        (_status_error(404), 404, "fulltext_scrape_failed"),
    ],
)
async def test_fulltext_tells_an_outage_from_an_absent_chapter(
    monkeypatch: pytest.MonkeyPatch, failure: Exception, status: int, code: str
) -> None:
    client, _ = _client(monkeypatch, failure)
    app = FastAPI()
    app.include_router(fulltext.router)
    app.dependency_overrides[get_managed_client] = lambda: client

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://t"
    ) as http:
        response = await http.get("/fulltext/NBK1247")

    assert response.status_code == status
    assert response.json()["detail"]["code"] == code
    await client.close()


def test_blocks_without_overlap_stay_separate() -> None:
    assert _strip_overlap(["Ends here.", "Starts here."]) == "Ends here.\n\nStarts here."


@pytest.mark.asyncio
async def test_health_probe_takes_a_rate_limit_slot(monkeypatch: pytest.MonkeyPatch) -> None:
    manager = ClientManager()
    client = await manager.get_client()
    wait = AsyncMock()
    monkeypatch.setattr(manager._rate_limiter, "wait_if_needed", wait)
    monkeypatch.setattr(
        client.client, "get", AsyncMock(return_value=httpx.Response(200, request=REQUEST))
    )

    health = await manager.health_check(test_connection=True)

    assert health["status"] == "healthy"
    wait.assert_awaited_once()
