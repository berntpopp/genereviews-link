"""Request metrics must not grow with what a caller sends."""

from __future__ import annotations

import httpx
import pytest
from prometheus_client import generate_latest

from genereview_link import http_security
from genereview_link.config import ServerConfig
from genereview_link.server_manager import UnifiedServerManager


@pytest.mark.asyncio
async def test_unknown_paths_and_methods_share_one_label() -> None:
    manager = UnifiedServerManager()
    app = manager.create_fastapi_app(ServerConfig())
    mcp = await manager.create_mcp_server(app, ServerConfig())
    app.mount("/", http_security.create_mcp_http_app(mcp, "/mcp"))

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost"
    ) as client:
        await client.get("/scan-a/index.php")
        await client.get("/license")
        await client.request("MADEUP", "/license")
        await client.get("/search/HGNC:7", params={"fresh": "true"})

    exported = generate_latest().decode()
    assert "scan-a" not in exported
    assert "MADEUP" not in exported
    assert 'method="GET",path="__unmatched__",status="404"' in exported
    assert 'method="GET",path="/license",status="200"' in exported
    assert 'path="/search/{gene_symbol}"' in exported
