"""Keep database passwords out of PostgreSQL client command lines.

A process's arguments are readable by every user on the host for as long as it runs;
its environment is readable only by the same user and root. So a client tool gets a
connection URL without the password, and the password through ``PGPASSWORD`` in the
environment of that one child process.
"""

from __future__ import annotations

import os
from urllib.parse import unquote, urlsplit, urlunsplit


def split_password(database_url: str) -> tuple[str, dict[str, str]]:
    """Return the URL without its password, and the child environment that carries it."""
    environment = dict(os.environ)
    parts = urlsplit(database_url)
    userinfo, at, endpoint = parts.netloc.rpartition("@")
    user, colon, password = userinfo.partition(":")
    parameters = parts.query.split("&") if parts.query else []
    kept = [item for item in parameters if item.partition("=")[0] != "password"]
    if colon:
        environment["PGPASSWORD"] = unquote(password)
    for item in parameters:
        if item not in kept:  # libpq lets a URI parameter override the userinfo
            environment["PGPASSWORD"] = unquote(item.partition("=")[2])
    if not colon and len(kept) == len(parameters):
        return database_url, environment
    netloc = f"{user}{at}{endpoint}"
    return urlunsplit(parts._replace(netloc=netloc, query="&".join(kept))), environment


__all__ = ["split_password"]
