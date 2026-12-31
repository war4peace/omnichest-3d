"""Help: the manual in the web interface (webui/manual.py). The ? at the right
of the top bar opens the page that fits, in a tab of its own.

Read without signing in, since the user who cannot sign in needs it too: the
manual says nothing of this installation, and is public."""

from __future__ import annotations

import sqlite3

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse

from omnichest3d import library_db
from omnichest3d.webui import manual
from omnichest3d.webui.auth import SESSION_COOKIE_NAME
from omnichest3d.webui.deps import get_db
from omnichest3d.webui.forms import FormRoute
from omnichest3d.webui.templating import render

router = APIRouter(route_class=FormRoute)


def reader(request: Request, conn: sqlite3.Connection = Depends(get_db)) -> sqlite3.Row | None:
    """The session, for the theme of its account, or None."""
    token = request.cookies.get(SESSION_COOKIE_NAME)
    return library_db.get_session_with_user(conn, token) if token else None


def _shown(request: Request, session, page: manual.Page | None, **more):
    read = manual.manual()
    return render(request, "help.html", {"reader": session, "manual": read, "page": page, "words": "", **more})


@router.get("/help")
def contents(request: Request, session=Depends(reader)):
    return _shown(request, session, manual.manual().contents)


@router.get("/help/search")
def search(request: Request, q: str = "", session=Depends(reader)):
    words = " ".join(q.split())[:200]
    if not words:
        return _shown(request, session, manual.manual().contents)
    return _shown(request, session, None, words=words, found=manual.search(words))


@router.get("/help/pictures/{name}")
def picture(name: str):
    path = manual.picture(name)
    if path is None:
        raise HTTPException(status_code=404, detail="No such picture")
    return FileResponse(path, headers={"Cache-Control": "no-cache"})


@router.get("/help/{key}")
def page(request: Request, key: str, session=Depends(reader)):
    read = manual.manual()
    if key not in read.pages:
        raise HTTPException(status_code=404, detail="The manual has no such page")
    return _shown(request, session, read.pages[key])
