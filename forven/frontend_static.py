"""Resolve SvelteKit adapter-static pages on the packaged FastAPI server."""

import os
import re
from urllib.parse import quote

from fastapi.staticfiles import StaticFiles
from starlette.datastructures import URL
from starlette.exceptions import HTTPException
from starlette.responses import RedirectResponse, Response
from starlette.types import Scope

from forven.navigation import is_recall_path

# The build emits <route>.html for fixed pages and an absolute-path shell
# for parameterized pages. Never turn missing API endpoints or assets into
# successful HTML responses with a catch-all SPA fallback.
_DYNAMIC = re.compile(
    r"(?:tasks|bot-factory|integrations/mcp|lab/strategy)/[^/]+|data/series/[^/]+/[^/]+"
)
_PAGE = re.compile(r"[a-z0-9-]+(?:/[a-z0-9-]+)*")


def _without_trailing_slash(scope: Scope) -> RedirectResponse:
    # ASGI has already decoded the path once. A literal %20 in a server
    # name must not become a space when the browser follows the redirect.
    raw = scope.get("raw_path", b"")
    if raw.endswith(b"/"):
        path = quote(raw.rstrip(b"/"), safe="/%:@!$&'()*+,;=")
    else:
        path = quote(scope["path"].rstrip("/"), safe="/:@!$&'()*+,;=")
    return RedirectResponse(URL(scope=scope).replace(path=path))


class PackagedFrontend(StaticFiles):
    async def get_response(self, path: str, scope: Scope) -> Response:
        route = path.replace(os.sep, "/")
        trimmed = route.rstrip("/")
        if scope["method"] in {"GET", "HEAD"} and trimmed:
            if _PAGE.fullmatch(trimmed) and trimmed.split("/", 1)[0] not in {"api", "ws"}:
                # Fixed pages such as bot-factory/editor take precedence
                # over the dynamic bot-factory/[id] route.
                try:
                    response = await super().get_response(f"{trimmed}.html", scope)
                except HTTPException as exc:
                    if exc.status_code != 404:
                        raise
                else:
                    if scope["path"].endswith("/"):
                        # Prerendered pages use relative asset paths.
                        return _without_trailing_slash(scope)
                    return response
            if _DYNAMIC.fullmatch(trimmed) or is_recall_path(f"/{trimmed}"):
                if scope["path"].endswith("/"):
                    return _without_trailing_slash(scope)
                return await super().get_response("index.html", scope)
        return await super().get_response(path, scope)
