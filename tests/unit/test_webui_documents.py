"""The Documents tab of the pack page (architecture.md, "Documents and sliced files"): the
list, a document shown or downloaded, and the selected ones as one ZIP."""

import codecs
import io
import re
import zipfile
from pathlib import Path

import pytest

from omnichest3d import library_db
from omnichest3d.execution import content_index
from omnichest3d.webui import pack_documents, pack_file_tabs
from omnichest3d.webui.auth import hash_password
from tests.unit.test_webui_model_selection import _seed_pack as _models_only
from tests.unit.test_webui_model_selection import client, config  # noqa: F401

HTMX = {"HX-Request": "true"}


def _conn(config):  # noqa: F811
    return library_db.connect(config.config_path)


def _pack(config, files: dict[str, bytes], name="castle") -> int:  # noqa: F811
    """A pack with one model, in `parts`, and these files, as its reading
    leaves it: the content index lists all of them."""
    pack_id, _models = _models_only(config, name, ("parts/tower.stl",))
    root = Path(config.stl_out_path) / name
    for relative, content in files.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
    conn = _conn(config)
    content_index.index_pack(conn, pack_id, root)
    conn.close()
    return pack_id


def _tab(client, pack_id, headers=None, **params):  # noqa: F811
    answer = client.get(f"/packs/{pack_id}", params={"tab": "documents", **params}, headers=headers)
    assert answer.status_code == 200
    return answer.text


def _listed(page) -> list[str]:
    return re.findall(r'aria-label="Select ([^"]+)" autocomplete', page)


def _links(page, name) -> tuple[str, str]:
    """Where the document's name leads, and its Download."""
    row = next(row for row in page.split("<tr>") if f'aria-label="Select {name}"' in row)
    view, download = re.findall(r'<a href="([^"]+)"', row)
    return view, download


def test_a_pack_with_documents_has_a_second_tab(client, config):  # noqa: F811
    with_some = _pack(config, {"README.TXT": b"Hello", "docs/Guide.pdf": b"%PDF-1.4", "notes.md": b"# Hi"})
    without = _pack(config, {"photo.jpg": b"\xff\xd8", "card.html": b"<p>", "list.csv": b"a,b"}, name="plain")

    page = client.get(f"/packs/{with_some}").text
    assert ">Models (1)</a>" in page and ">Documents (3)</a>" in page
    assert _listed(page) == ["parts/tower.stl"], "the models are what the page opens with"

    page = client.get(f"/packs/{without}").text
    assert ">Models (1)</a>" in page and "Documents (" not in page
    # An address kept from before the last document was deleted.
    assert _listed(_tab(client, without)) == ["parts/tower.stl"]


def test_the_documents_are_listed_with_the_pdfs_first(client, config):  # noqa: F811
    pack_id = _pack(
        config, {"a.txt": b"x" * 2048, "docs/z.PDF": b"%PDF-1.4", "docs/b.pdf": b"%PDF-1.4", "b.md": b"# Hi"}
    )

    page = _tab(client, pack_id)

    assert _listed(page) == ["docs/b.pdf", "docs/z.PDF", "a.txt", "b.md"]
    assert '<td class="size-cell">2 KB</td>' in page
    pdf, text = _links(page, "docs/b.pdf")[0], _links(page, "a.txt")[0]
    assert f'<a href="{pdf}" target="_blank"' in page and f'<a href="{text}" data-fetch-modal="a.txt"' in page


def test_the_search_and_the_folder_hold_for_both_tabs(client, config):  # noqa: F811
    pack_id = _pack(
        config, {"docs/tower.pdf": b"%PDF-1.4", "docs/license.txt": b"L", "docs/fr/tower.txt": b"T", "r.txt": b"R"}
    )

    page = client.get(f"/packs/{pack_id}", params={"q": "tower"}).text
    assert ">Models (1 of 1)</a>" in page and ">Documents (2 of 4)</a>" in page
    page = _tab(client, pack_id, q="tower")
    assert _listed(page) == ["docs/tower.pdf", "docs/fr/tower.txt"]
    assert '<input type="hidden" name="tab" value="documents" form="pack-filter">' in page

    page = _tab(client, pack_id, folder="docs")
    assert _listed(page) == ["docs/tower.pdf", "docs/fr/tower.txt", "docs/license.txt"]
    assert f'href="/packs/{pack_id}?folder=docs"' in page, "the other tab keeps the folder"
    assert 'name="folder" value="docs" form="pack-filter"' in page
    # A folder leads to its documents, with how many there are below it, and
    # no more: what is done with a whole folder is on the Models tab.
    assert re.search(r'folder=docs%2Ffr"[^>]*>fr</a>\s*<span class="folder-count">1</span>', page)
    assert "download-folder" not in page and "folder-select" not in page

    assert "No documents in this folder." in _tab(client, pack_id, folder="parts")
    assert "No documents in this pack match" in _tab(client, pack_id, q="nothing")


def test_a_long_list_arrives_in_parts_and_a_tab_brings_its_bar(client, config, monkeypatch):  # noqa: F811
    monkeypatch.setattr(pack_file_tabs, "PAGE_SIZE", 2)
    pack_id = _pack(config, {f"{letter}.txt": b"x" for letter in "abcde"})
    page = _tab(client, pack_id)
    assert _listed(page) == ["a.txt", "b.txt"]

    asked = re.search(r'hx-get="([^"]*chunk=1[^"]*)"', page)[1].replace("&amp;", "&")
    rows = client.get(asked, headers=HTMX).text
    assert _listed(rows) == ["c.txt", "d.txt"] and "pack-tabs" not in rows
    assert "chunk=1" not in _tab(client, pack_id, page=3), "the last part asks for no other"

    # A search swaps the list alone; a click on a tab takes the bar with it.
    assert "file-selection" not in _tab(client, pack_id, HTMX, q="a").split("<table")[0]
    swapped = _tab(client, pack_id, HTMX | {"HX-Target": "pack-files"})
    assert 'id="file-selection"' in swapped
    assert "<html" not in swapped and 'id="model-selection"' not in swapped


def test_a_pdf_is_shown_by_the_browser_and_the_rest_in_the_pop_up(client, config):  # noqa: F811
    pack_id = _pack(config, {"docs/Bau #1.pdf": b"%PDF-1.4 x", "r\u00e9ad.txt": "caf\u00e9 <b>".encode()})
    page = _tab(client, pack_id)

    view, download = _links(page, "docs/Bau #1.pdf")
    assert view.endswith("/view/Bau%20%231.pdf")
    answer = client.get(view)
    assert (answer.content, answer.headers["content-type"]) == (b"%PDF-1.4 x", "application/pdf")
    assert answer.headers["content-disposition"].startswith("inline")
    assert answer.headers["x-content-type-options"] == "nosniff"
    # A reader of a long PDF asks for a part of the file at a time.
    assert client.get(view, headers={"Range": "bytes=0-3"}).content == b"%PDF"
    answer = client.get(download)
    assert answer.content == b"%PDF-1.4 x" and answer.headers["content-disposition"].startswith("attachment")
    assert answer.headers["content-type"] == "application/octet-stream"

    view, download = _links(page, "r\u00e9ad.txt")
    in_pop_up = client.get(view, headers=HTMX).text
    assert "caf\u00e9 &lt;b&gt;</pre>" in in_pop_up and "<html" not in in_pop_up and download in in_pop_up
    whole = client.get(view).text
    assert "caf\u00e9 &lt;b&gt;</pre>" in whole and f'href="/packs/{pack_id}?tab=documents"' in whole


@pytest.mark.parametrize(
    "written, read",
    [
        ("\u201cBen\u00e9\u201d".encode(), "\u201cBen\u00e9\u201d"),
        (codecs.BOM_UTF8 + "\u00e9".encode(), "\u00e9"),
        (codecs.BOM_UTF16_LE + "\u00e9".encode("utf-16-le"), "\u00e9"),
        (codecs.BOM_UTF16_BE + "\u00e9".encode("utf-16-be"), "\u00e9"),
        ("\u201cBen\u00e9\u201d".encode("cp1252"), "\u201cBen\u00e9\u201d"),
        (b"\x81 is no letter", "\ufffd is no letter"),
        (b"one\r\ntwo\rthree", "one\ntwo\nthree"),
        (b"\x00\x01\x02", None),
    ],
)
def test_a_text_is_read_however_it_was_written(written, read):
    assert pack_documents.decoded(written) == read


def test_what_cannot_be_shown_says_so(client, config, monkeypatch):  # noqa: F811
    monkeypatch.setattr(pack_documents, "MAX_SHOWN", 10)
    pack_id = _pack(config, {"long.txt": b"x" * 11, "fits.txt": b"y" * 10, "none.txt": b" \n", "odd.txt": b"\x00" * 5})
    page = _tab(client, pack_id)

    def said(name):
        return client.get(_links(page, name)[0], headers=HTMX).text

    assert pack_documents.TOO_LONG in said("long.txt") and "y" * 10 in said("fits.txt")
    assert pack_documents.EMPTY in said("none.txt")
    assert pack_documents.NOT_TEXT in said("odd.txt")


def test_a_markdown_file_is_drawn_and_asks_no_one_for_anything():
    """The file is a stranger's: no HTML of its own, no picture from the
    internet, and no link to an address of the tool."""
    drawn = pack_documents.drawn(
        "# Hi\n\n<script>alert(1)</script>\n\n![A *tower*](https://example.org/t.png) and ![](/logout)\n\n"
        "[shop](https://example.org/s) [part](../b.stl) [bad](javascript:alert(1)) [out](/logout)\n\n"
        "[![pic](https://example.org/p.png)](https://example.org/q)\n\n| a | b |\n|---|---|\n| 1 | 2 |\n"
    )

    assert "<h1>Hi</h1>" in drawn and "<td>2</td>" in drawn
    assert "<script" not in drawn and "<img" not in drawn
    assert re.findall(r'<a href="([^"]*)" target="_blank" rel="noopener noreferrer">([^<]*)</a>', drawn) == [
        # A picture that is not shown is not lost: a click asks for it.
        ("https://example.org/t.png", "Picture: A *tower*"),
        ("https://example.org/s", "shop"),
        ("https://example.org/q", "Picture: pic"),
    ]
    assert drawn.count("<a ") == drawn.count("</a>") == 3
    assert "and Picture</p>" in drawn and "part" in drawn and "logout" not in drawn


@pytest.mark.parametrize(
    "written, drawn",
    [
        ("~~old~~ **new**", "<p><s>old</s> <strong>new</strong></p>"),
        ("- [ ] sand\n- [x] print", "<ul>\n<li>\u2610 sand</li>\n<li>\u2611 print</li>\n</ul>"),
        ("- [x](https://e.org) print", "<ul>\n<li>{https://e.org|x} print</li>\n</ul>"),
        ("See https://e.org/a_b_c?d=1&e=2.", "<p>See {https://e.org/a_b_c?d=1&amp;e=2|https://e.org/a_b_c?d=1&amp;e=2}.</p>"),
        ("(https://e.org/a) https://e.org/b_(c)", "<p>({https://e.org/a|https://e.org/a}) "
         "{https://e.org/b_(c)|https://e.org/b_(c)}</p>"),
        ("[https://e.org](https://e.org/a) `https://e.org`",
         "<p>{https://e.org/a|https://e.org} <code>https://e.org</code></p>"),
        ("one<br>two<BR/>`<br>`", "<p>one<br />\ntwo<br />\n<code>&lt;br&gt;</code></p>"),
        ("Serial <Arduino.h>", "<p>Serial &lt;Arduino.h&gt;</p>"),
    ],
)
def test_what_people_write_in_markdown_is_drawn(written, drawn):
    wanted = re.sub(r"{([^|]*)\|([^}]*)}", r'<a href="\1" target="_blank" rel="noopener noreferrer">\2</a>', drawn)
    assert pack_documents.drawn(written).strip() == wanted


def test_a_markdown_file_shows_the_pictures_of_its_pack(client, config):  # noqa: F811
    """Only those: the file says where a picture is, and the address holds
    its number in the file, never a path."""
    named = [
        "../img/one.png", "two%20b.JPG", "..\\img\\one.png", "missing.png", "../../other/their.png", "/etc/x.png",
        "../parts/tower.stl", "drawing.svg", "https://example.org/t.png", "//example.org/t.png",
    ]
    pack_id = _pack(config, {
        "docs/guide.md": "".join(f"![p{n}]({name})\n\n" for n, name in enumerate(named)).encode(),
        "img/one.png": b"one", "docs/two b.JPG": b"two", "docs/drawing.svg": b"<svg/>",
        "docs/read.txt": b"![](../img/one.png)",
    })
    _pack(config, {"their.png": b"theirs"}, name="other")
    page = _tab(client, pack_id)
    view, download = _links(page, "docs/guide.md")
    shown = client.get(view, headers=HTMX).text

    pictures = re.findall(r'<img src="([^"]+)" alt="(p\d)" loading="lazy"', shown)
    # The third is the first again, written as Windows writes a path.
    assert [alt for _, alt in pictures] == ["p0", "p1", "p2"] and shown.count("<img") == 3
    answers = [client.get(address) for address, _ in pictures]
    assert [answer.content for answer in answers] == [b"one", b"two", b"one"]
    assert [answer.headers["content-type"] for answer in answers] == ["image/png", "image/jpeg", "image/png"]
    assert {answer.headers["x-content-type-options"] for answer in answers} == {"nosniff"}

    address = download.replace("/download", "/picture/")
    assert {client.get(f"{address}{n}").status_code for n in (*range(3, len(named)), 99, -1)} == {404}
    text = _links(page, "docs/read.txt")[1].replace("/download", "/picture/0")
    assert client.get(text).status_code == 404
    # A picture that was exchanged for a link out of the pack.
    one = Path(config.stl_out_path) / "castle" / "img" / "one.png"
    one.unlink()
    one.symlink_to(Path(config.stl_out_path) / "other" / "their.png")
    assert client.get(pictures[0][0]).status_code == 404


def test_the_selected_documents_come_as_one_zip(client, config, monkeypatch):  # noqa: F811
    pack_id = _pack(config, {"docs/a.pdf": b"%PDF-1.4", "a.txt": b"text", "b.txt": b"other"})
    page = _tab(client, pack_id)
    keys = dict(zip(_listed(page), re.findall(r'name="ids"\s+value="([^"]+)"', page), strict=True))

    def ask(*ids):
        return client.get(f"/packs/{pack_id}/download-documents", params={"ids": ids})

    answer = ask(keys["docs/a.pdf"], keys["a.txt"], "0123456789abcdef")
    with zipfile.ZipFile(io.BytesIO(answer.content)) as z:
        assert {name: z.read(name) for name in z.namelist()} == {
            "castle/docs/a.pdf": b"%PDF-1.4", "castle/a.txt": b"text",
        }
    assert "castle%20-%202%20documents.zip" in answer.headers["content-disposition"]

    # Each refusal comes back to the tab, in a sentence.
    (Path(config.stl_out_path) / "castle" / "b.txt").unlink()
    for ids, said in (((), "Select the documents to download first."), ((keys["b.txt"],), "can be read")):
        page = ask(*ids).text
        assert said in page and "file-selection" in page
    monkeypatch.setattr(pack_file_tabs, "MAX_ZIP", 1)
    assert "holds up to 1, and 2 are selected" in ask(keys["a.txt"], keys["b.txt"]).text


def test_a_document_that_is_not_there_or_not_the_pack_s_is_not_handed_over(client, config):  # noqa: F811
    pack_id = _pack(config, {"a.txt": b"text", "gone.txt": b"x", "link.txt": b"x"})
    other = _pack(config, {"b.txt": b"theirs"}, name="other")
    page = _tab(client, pack_id)
    root = Path(config.stl_out_path) / "castle"
    (root / "gone.txt").unlink()
    (root / "link.txt").unlink()
    (root / "link.txt").symlink_to(Path(config.stl_out_path) / "other" / "b.txt")

    for name in ("gone.txt", "link.txt"):
        assert {client.get(address).status_code for address in _links(page, name)} == {404}
    view, download = _links(page, "a.txt")
    assert client.get(view).status_code == client.get(download).status_code == 200
    for address in (view, download):
        assert client.get(address.replace(f"/packs/{pack_id}/", f"/packs/{other}/")).status_code == 404


def test_a_viewer_reads_documents_but_none_of_a_hidden_pack(client, config):  # noqa: F811
    shown = _pack(config, {"a.txt": b"text"})
    secret = _pack(config, {"b.txt": b"quiet", "c.pdf": b"%PDF", "d.md": b"![](e.png)", "e.png": b"x"}, name="secret")
    page = _tab(client, secret)
    theirs = [*_links(page, "b.txt"), *_links(page, "c.pdf"), _links(page, "d.md")[1].replace("download", "picture/0")]
    assert {client.get(address).status_code for address in theirs} == {200}, "an admin's"
    conn = _conn(config)
    library_db.set_pack_hidden(conn, [secret], hidden=True)
    library_db.set_user_password_hash(
        conn, library_db.add_user(conn, "family", role="viewer"), hash_password("familypass123")
    )
    conn.commit()
    client.cookies.clear()
    csrf = re.search(r'name="csrf_token" value="([^"]+)"', client.get("/login").text)[1]
    client.post("/login", data={"display_name": "family", "password": "familypass123", "csrf_token": csrf})

    view, download = _links(_tab(client, shown), "a.txt")
    assert client.get(view).status_code == client.get(download).status_code == 200
    for address in (*theirs, f"/packs/{secret}/download-documents?ids=x", f"/packs/{secret}?tab=documents"):
        assert client.get(address, follow_redirects=False).status_code == 404, address

    client.cookies.clear()
    assert client.get(view, follow_redirects=False).headers["location"].startswith("/login")
