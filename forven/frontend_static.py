"""Resolve SvelteKit adapter-static pages on the packaged FastAPI server."""

import os
import re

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


class PackagedFrontend(StaticFiles):
    async def get_response(self, path: str, scope: Scope) -> Response:
        route = path.replace(os.sep, "/")
        if scope["method"] in {"GET", "HEAD"}:
            if _PAGE.fullmatch(route) and route.split("/", 1)[0] not in {"api", "ws"}:
                # Fixed pages such as bot-factory/editor take precedence
                # over the dynamic bot-factory/[id] route.
                try:
                    response = await super().get_response(f"{path}.html", scope)
                except HTTPException as exc:
                    if exc.status_code != 404:
                        raise
                else:
                    if scope["path"].endswith("/"):
                        # Prerendered pages use relative asset paths.
                        url = URL(scope=scope)
                        return RedirectResponse(url.replace(path=url.path.rstrip("/")))
                    return response
            if _DYNAMIC.fullmatch(route) or is_recall_path(f"/{route}"):
                return await super().get_response("index.html", scope)
        return await super().get_response(path, scope)
