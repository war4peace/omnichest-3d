"""A pack's documents: one shown in the browser, one downloaded, and the
selected ones as one ZIP. The list itself is a tab of the pack page
(webui/routes_library.py, pack_detail).

Every route answers for a pack the account may see, and a hidden one is no
pack to a viewer, as on the pack page.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path, PurePosixPath

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import FileResponse, RedirectResponse, Response, StreamingResponse

from omnichest3d import library_db
from omnichest3d.paths import ensure_within
from omnichest3d.webui import downloads, file_checks, notices, pack_documents, routes_library
from omnichest3d.webui.deps import get_db, require_user, sees_hidden
from omnichest3d.webui.forms import FormRoute
from omnichest3d.webui.templating import render

router = APIRouter(route_class=FormRoute)

#: A file of a stranger is what its type says and nothing else: a browser that
#: guessed would run a page that is named as a PDF.
_AS_IT_SAYS = {"X-Content-Type-Options": "nosniff"}


def _pack(conn: sqlite3.Connection, pack_id: int, session) -> sqlite3.Row:
    pack = library_db.get_visible_pack(conn, pack_id, include_hidden=sees_hidden(session))
    if pack is None:
        raise HTTPException(status_code=404, detail="No such pack")
    return pack


def _document(conn: sqlite3.Connection, pack: sqlite3.Row, key: str) -> pack_documents.Document:
    found = pack_documents.with_keys(conn, pack["id"], {key})
    if not found:
        raise HTTPException(status_code=404, detail="No such document")
    return found[0]


def _file(pack: sqlite3.Row, relative_path: str) -> Path:
    """A file of the pack, known to be readable. Resolved, as a model's is: a
    link that an archive carried in and that leads out of the pack is refused."""
    root = Path(pack["stl_out_path"])
    try:
        path = ensure_within(root / relative_path, root, action="read", root_label="the pack folder")
    except RuntimeError, OSError:
        raise HTTPException(status_code=404, detail=file_checks.MISSING) from None
    _, problem = file_checks.readable_file(path)
    if problem is not None:
        raise HTTPException(status_code=problem.status, detail=problem.message)
    return path


@router.get("/packs/{pack_id}/documents/{key}/view/{name}")
def view_document(
    pack_id: int,
    key: str,
    name: str,
    request: Request,
    session=Depends(require_user),
    conn: sqlite3.Connection = Depends(get_db),
) -> Response:
    """A PDF for the browser to show, or a text for the pop-up over the list;
    a page of its own where nothing opened a pop-up. `name` is what a browser
    calls the tab, and the key alone says which document."""
    pack = _pack(conn, pack_id, session)
    document = _document(conn, pack, key)
    if (away := routes_library.out_of_reach(request, conn, pack)) is not None:
        return away
    path = _file(pack, document.path)
    if document.is_pdf:
        headers = {"Content-Disposition": downloads.content_disposition(document.name, "inline"), **_AS_IT_SAYS}
        return FileResponse(path, media_type="application/pdf", headers=headers)
    return render(
        request,
        "partials/document_text.html" if request.headers.get("hx-request") else "document_view.html",
        {"pack": pack, "document": document, "shown": pack_documents.shown(conn, document, path), "user": session},
    )


@router.get("/packs/{pack_id}/documents/{key}/picture/{number}")
def document_picture(
    pack_id: int,
    key: str,
    number: int,
    request: Request,
    session=Depends(require_user),
    conn: sqlite3.Connection = Depends(get_db),
) -> Response:
    """A picture that a Markdown file of the pack shows, by its number in the
    file: the file says where the picture is, and the browser does not."""
    pack = _pack(conn, pack_id, session)
    document = _document(conn, pack, key)
    if (away := routes_library.out_of_reach(request, conn, pack)) is not None:
        return away
    text, _problem = pack_documents.read_text(_file(pack, document.path)) if document.kind == "MD" else ("", "")
    sources = pack_documents.picture_sources(text)
    path = pack_documents.picture_path(conn, document, sources[number]) if 0 <= number < len(sources) else None
    if path is None:
        raise HTTPException(status_code=404, detail="No such picture")
    kind = pack_documents.PICTURE_TYPES[PurePosixPath(path).suffix.lower()]
    return FileResponse(_file(pack, path), media_type=kind, headers=_AS_IT_SAYS)


@router.get("/packs/{pack_id}/documents/{key}/download")
def download_document(
    pack_id: int,
    key: str,
    request: Request,
    session=Depends(require_user),
    conn: sqlite3.Connection = Depends(get_db),
) -> Response:
    pack = _pack(conn, pack_id, session)
    document = _document(conn, pack, key)
    if (away := routes_library.out_of_reach(request, conn, pack)) is not None:
        return away
    return FileResponse(
        _file(pack, document.path), filename=document.name, media_type="application/octet-stream", headers=_AS_IT_SAYS
    )


@router.get("/packs/{pack_id}/download-documents")
def download_documents(
    pack_id: int,
    request: Request,
    ids: list[str] = Query(default=[]),
    session=Depends(require_user),
    conn: sqlite3.Connection = Depends(get_db),
) -> Response:
    """The documents selected on the pack page as one ZIP, by the rules of the
    models' (routes_library.download_selected): each in its folder, what is no
    longer there left out, and the count in the name is what went in."""
    pack = _pack(conn, pack_id, session)

    def refuse(message: str) -> RedirectResponse:
        return notices.redirect(request, f"/packs/{pack_id}?tab={pack_documents.TAB}", error=message)

    wanted = set(ids)
    if not wanted:
        return refuse("Select the documents to download first.")
    if (away := routes_library.out_of_reach(request, conn, pack)) is not None:
        return away
    if len(wanted) > pack_documents.MAX_ZIP:
        return refuse(
            f"A ZIP of selected documents holds up to {pack_documents.MAX_ZIP}, and {len(wanted)} are selected. "
            "Deselect some, or download the pack or a folder instead."
        )
    files = []
    for document in pack_documents.with_keys(conn, pack_id, wanted):
        try:
            files.append((_file(pack, document.path), f"{pack['display_name']}/{document.path}"))
        except HTTPException:
            continue
    if not files:
        return refuse("None of the selected documents can be read on the server anymore.")
    name = f"{pack['display_name']} - {len(files)} documents.zip"
    headers = {"Content-Disposition": downloads.content_disposition(name)}
    return StreamingResponse(downloads.stream_zip(files), media_type="application/zip", headers=headers)
