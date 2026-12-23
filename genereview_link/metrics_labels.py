"""Bounded, PII-free label values for the Prometheus request metrics.

A label value an unauthenticated caller can choose is a time series the process keeps
forever, and may export caller text through ``/metrics``. Both labels here therefore draw
from fixed sets.
"""

from __future__ import annotations

from fastapi import Request
from starlette.applications import Starlette

_METHODS = frozenset({"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"})
UNMATCHED = "__unmatched__"


def method_label(request: Request) -> str:
    """Return a standard HTTP method, or ``OTHER`` for any other token."""
    return request.method if request.method in _METHODS else "OTHER"


def path_label(request: Request) -> str:
    """Return the matched path with each parameter replaced by its ``{name}`` token.

    The MCP app is mounted at ``/``, so an unknown path still matches that mount and has
    an endpoint: the mounted app itself. Only a route inside it replaces the endpoint.
    """
    endpoint = request.scope.get("endpoint")
    if endpoint is None or isinstance(endpoint, Starlette):
        return UNMATCHED
    names = {
        str(value): f"{{{name}}}"
        for name, value in (request.scope.get("path_params") or {}).items()
        if value is not None and str(value)
    }
    path = str(request.scope.get("path") or request.url.path)
    return "/".join(names.get(segment, segment) for segment in path.split("/"))


__all__ = ["UNMATCHED", "method_label", "path_label"]
