"""What goes before it goes (webui/going.py, partials/deletion_macros.html):
a pack about to be deleted is one record, read once, and drawn by one set of
macros wherever a list shows it going. Tested here against one seeded pack,
rather than once per template that draws it."""

from __future__ import annotations

import html
import re
from pathlib import Path

import pytest

from tests.unit.test_print_jobs import _store
from tests.unit.test_webui_admin_packs import _config, _seed_pack
from omnichest3d import library_db
from omnichest3d.webui import going
from omnichest3d.webui.templating import build_templates

TEMPLATES = Path(__file__).resolve().parents[2] / "omnichest3d" / "webui" / "templates"
HOSTILE = '<script>alert("x")</script> & co'


@pytest.fixture
def config(tmp_path):
    return _config(tmp_path)


def _text(drawn: str) -> str:
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", drawn)).split())


def _macro(call: str, **values) -> str:
    env = build_templates(TEMPLATES).env
    return env.from_string('{% import "partials/deletion_macros.html" as gone %}' + call).render(**values)


def _everything_set(config, tmp_path):
    """A pack carrying one of everything a delete takes with it: two tags,
    marks by two people (one of them twice, on the pack and a model), a
    printed status, a printer, a turn and a print technology on its
    models, a print link, and a print recorded inside its folder."""
    pack_id, dest = _seed_pack(config, tmp_path, name="Dragon Pack", files=("a.stl", "sub/b.stl", "c.stl"))
    conn = library_db.connect(config.config_path)
    first, second, third = (m["id"] for m in library_db.list_models(conn, pack_id))
    owner = library_db.add_user(conn, "owner", role="admin")
    kid = library_db.add_user(conn, "kid", role="viewer")
    library_db.add_mark(conn, owner, "favorite", pack_id=pack_id)
    library_db.add_mark(conn, owner, "favorite", model_id=first)  # the same person again
    library_db.add_mark(conn, kid, "wishlist", model_id=second)
    for name in ("fantasy", "Dragons"):
        library_db.add_tag_to_packs(conn, [pack_id], name, user_id=owner)
    printer = library_db.add_printer(conn, "Bench", "fdm")
    with conn:
        conn.execute("UPDATE models SET printed_status = 'successful' WHERE id IN (?, ?)", (first, second))
        conn.execute("UPDATE models SET printer_id = ? WHERE id = ?", (printer, third))
        conn.execute("UPDATE models SET orientation = '0,-1,0,1,0,0,0,0,1' WHERE id = ?", (first,))
        # A model's own print technology goes with it too.
        conn.execute("UPDATE models SET print_technology = 'fdm' WHERE id = ?", (second,))
    job = _store(conn)
    plate = library_db.list_print_job_objects(conn, job)[0]["id"]
    library_db.set_print_job_object_link(conn, plate, model_id=first, pack_id=pack_id, link_state="unique")
    _store(conn, path=f"{dest}/sub/plate.gcode")
    conn.close()
    return pack_id


def test_a_pack_that_goes_carries_everything_that_goes_with_it(config, tmp_path):
    pack_id = _everything_set(config, tmp_path)
    conn = library_db.connect(config.config_path)

    found = going.packs(conn, [pack_id, 999999, pack_id])
    picture = going.picture_of(conn, pack_id)
    conn.close()

    assert list(found) == [pack_id]  # a pack with no row is left out, and one asked twice is one
    g = found[pack_id]
    assert (g.name, g.model_count, g.model_bytes, g.picture) == ("Dragon Pack", 3, 3, picture)
    assert g.tags == ("Dragons", "fantasy")  # every tag, in name order
    assert (g.favorited_by, g.wishlisted_by) == (1, 1)  # a person who marked twice is one person
    assert (g.printed, g.with_printer, g.turned, g.with_technology) == (2, 1, 1, 1)
    assert (g.print_jobs, g.prints_inside) == (1, 1)
    assert g.anything_with_it


def test_the_summary_counts_what_is_set_on_the_models_of_several_packs(config, tmp_path):
    """As model_deletion_summary counts it for some of one pack's models."""
    a = _everything_set(config, tmp_path)
    b, _ = _seed_pack(config, tmp_path, name="Other", files=("d.stl",))
    conn = library_db.connect(config.config_path)
    with conn:
        conn.execute("UPDATE models SET printed_status = 'successful' WHERE pack_id = ?", (b,))

    both = library_db.pack_deletion_summary(conn, [a, b])
    conn.close()

    assert (both["printed"], both["with_printer"], both["turned"], both["with_technology"]) == (3, 1, 1, 1)


def test_with_it_says_everything_that_goes_with_a_pack_in_one_line(config, tmp_path):
    pack_id = _everything_set(config, tmp_path)
    conn = library_db.connect(config.config_path)
    g = going.packs(conn, [pack_id])[pack_id]
    conn.close()

    drawn = _macro("{{ gone.with_it(g) }}", g=g)

    assert drawn.count('class="meta going-with"') == 1
    assert _text(drawn) == (
        "What goes with it: its tags Dragons, fantasy; favorited by 1 person, wishlisted by 1 person; "
        "a printed status on 2, a printer on 1, a turn on 1, a print technology on 1 of its models; "
        "1 print job loses its link; "
        "1 print job recorded in it is forgotten at the next print scan."
    )


def test_with_it_says_nothing_for_a_pack_nothing_goes_with(config, tmp_path):
    pack_id, _ = _seed_pack(config, tmp_path)
    conn = library_db.connect(config.config_path)
    g = going.packs(conn, [pack_id])[pack_id]
    conn.close()

    assert not g.anything_with_it
    assert _macro("{{ gone.with_it(g) }}", g=g) == ""


def test_the_pop_ups_rows_say_none_or_every_count(config, tmp_path):
    pack_id = _everything_set(config, tmp_path)
    plain, _ = _seed_pack(config, tmp_path, name="Plain")
    conn = library_db.connect(config.config_path)
    summary = library_db.pack_deletion_summary(conn, [pack_id])
    nothing = library_db.pack_deletion_summary(conn, [plain])
    conn.close()
    rows = '{{ gone.what_goes(s, "Set on its models", "to it", "in it") }}'

    assert _text(_macro(rows, s=summary)) == (
        "Marks Favorited by 1 person, wishlisted by 1 person "
        "Set on its models A printed status on 2, a printer on 1, a turn on 1, a print technology on 1 "
        "Prints 1 print job loses its link to it; 1 print job recorded in it is forgotten at the next print scan"
    )
    assert _text(_macro(rows, s=nothing)) == "Marks none Set on its models none Prints none"


def test_a_hostile_name_is_drawn_as_text(config, tmp_path):
    """The one place a pack going is drawn is the one place its name and
    its tags are escaped."""
    pack_id, _ = _seed_pack(config, tmp_path, name="Hostile")
    conn = library_db.connect(config.config_path)
    owner = library_db.add_user(conn, "owner", role="admin")
    library_db.add_tag_to_packs(conn, [pack_id], HOSTILE, user_id=owner)
    with conn:
        conn.execute("UPDATE packs SET display_name = ? WHERE id = ?", (HOSTILE, pack_id))
    g = going.packs(conn, [pack_id])[pack_id]
    conn.close()

    drawn = _macro("{% call gone.pack(g) %}{{ g.name }}{% endcall %}", g=g)

    assert "<script>" not in drawn
    assert drawn.count("&lt;script&gt;alert(&#34;x&#34;)&lt;/script&gt; &amp; co") == 3  # link, line, tag


def test_a_pack_that_goes_is_drawn_with_its_picture_or_says_it_has_none(config, tmp_path):
    pack_id, _ = _seed_pack(config, tmp_path)
    conn = library_db.connect(config.config_path)
    g = going.packs(conn, [pack_id])[pack_id]
    conn.close()
    call = "{% call gone.pack(g) %}what it holds{% endcall %}"

    without = _macro(call, g=g)
    with_one = _macro(call, g=going.Going(**{**g.__dict__, "picture": "/packs/1/cover?v=1"}))

    assert '<div class="pack-thumb-placeholder">No picture</div>' in without and "<img" not in without
    assert '<img src="/packs/1/cover?v=1" alt="doomed pack" loading="lazy">' in with_one
    assert f'<a href="/packs/{pack_id}">doomed pack</a>' in with_one
    assert '<span class="meta">what it holds</span>' in with_one


# --- the clean-up steps that delete a pack ---

FINDER = b"\x00\x00\x00\x01Bud1" + b"\0" * 40


@pytest.fixture
def steps(tmp_path):
    """A library where each step that deletes a pack deletes one, each with
    something set on it: a pack of pictures at Junk (its option at Delete
    them) with a tag; a pack holding only an archive that does not open,
    at Archives, with a tag; a pack whose model went after the import,
    leaving what a Mac left, at Mac leftovers, with a tag and a favorite.
    And one of each with nothing set, which says nothing."""
    from tests.unit.test_cleanup_frame import _stl
    from tests.unit.test_import_review import _import, _login
    from tests.unit.test_library_walks import _config as walk_config
    from tests.unit.test_library_walks import _conn
    from omnichest3d.execution import archives_in_packs, junk, macos_leftovers
    from omnichest3d.execution.reconcile import reconcile_library
    from omnichest3d.webui.app import create_app
    from omnichest3d.webui.auth import hash_password
    from fastapi.testclient import TestClient

    config = walk_config(tmp_path, "stl_lib")
    root = tmp_path / "stl_lib"
    files = {
        "Fantasy/Knight/knight.stl": _stl(1),
        "Fantasy/Pictures/1.jpg": b"\xff\xd8\xff\xe0 one",
        "Fantasy/Plain Pictures/2.jpg": b"\xff\xd8\xff\xe0 two",
        "Fantasy/Broken/broken.zip": b"PK\x03\x04 not really",
        "Fantasy/Plain Broken/broken.zip": b"PK\x03\x04 not either",
        "Fantasy/Mac Only/stand.stl": _stl(2),
        "Fantasy/Mac Only/.DS_Store": FINDER,
        "Fantasy/Plain Mac/base.stl": _stl(3),
        "Fantasy/Plain Mac/.DS_Store": FINDER,
    }
    for relative, data in files.items():
        (root / relative).parent.mkdir(parents=True, exist_ok=True)
        (root / relative).write_bytes(data)
    reconcile_library(config, folder_id=None)
    _import(config, 1)
    for gone in ("Fantasy/Mac Only/stand.stl", "Fantasy/Plain Mac/base.stl"):
        (root / gone).unlink()
    reconcile_library(config, folder_id=None)
    conn = _conn(config)
    try:
        admin = library_db.add_user(conn, "owner", "admin")
        library_db.set_user_password_hash(conn, admin, hash_password("testpass123"))
        ids = {
            name: library_db.find_pack_by_stl_out_path(conn, str(root / "Fantasy" / name))["id"]
            for name in ("Pictures", "Broken", "Mac Only")
        }
        library_db.add_tag_to_packs(conn, [ids["Pictures"]], "Scenery", user_id=admin)
        library_db.add_tag_to_packs(conn, [ids["Broken"]], "Needs fixing", user_id=admin)
        library_db.add_tag_to_packs(conn, [ids["Mac Only"]], "Terrain", user_id=admin)
        library_db.add_mark(conn, admin, "favorite", pack_id=ids["Mac Only"])
        with conn:
            conn.execute("UPDATE library_folders SET modelless_packs = 'delete' WHERE id = 1")
    finally:
        conn.close()
    junk.look_for_junk(config, 1)
    archives_in_packs.look_at_archives(config, 1)
    macos_leftovers.look_for_leftovers(config, 1)
    with TestClient(create_app(config)) as c:
        _login(c, "owner")
        yield c


def _figures(page: str, section: str) -> dict[str, str]:
    """Each figure of a step's list of packs that go, by its pack's name."""
    listed = page.split(f'id="{section}"', 1)[1].split("</section>", 1)[0]
    found = {}
    for figure in re.findall(r'<figure class="junk-pack">(.*?)</figure>', listed, re.S):
        caption = figure.split("<figcaption>", 1)[1]
        found[_text(caption.split("<span", 1)[0])] = _text(caption)
    return found


@pytest.mark.parametrize(
    ("page", "section", "pack", "plain", "with_it"),
    [
        ("junk", "junk-going", "Pictures", "Plain Pictures", "What goes with it: its tag Scenery."),
        ("archives", "archives-broken", "Broken", "Plain Broken", "What goes with it: its tag Needs fixing."),
        ("macos", "macos-going", "Mac Only", "Plain Mac", "What goes with it: its tag Terrain; favorited by 1 person."),
    ],
)
def test_a_pack_that_goes_at_a_step_says_what_goes_with_it(steps, page, section, pack, plain, with_it):
    figures = _figures(steps.get(f"/admin/libraries/1/{page}").text, section)

    assert figures[pack].endswith(with_it)
    assert "What goes with it" not in figures[plain]


def test_a_pack_whose_only_pictures_are_its_archives_in_img_is_drawn_by_them(config, tmp_path):
    """The archive's `_img_` pictures are the author's, as the cover
    rules, Choose cover, a download and the index count them; the admin
    pages drew a model's thumbnail instead. The tool's own previews never
    reach the index the picture is read from."""
    from omnichest3d.execution import content_index

    pack_id, dest = _seed_pack(
        config,
        tmp_path,
        name="Wyvern",
        files=("Wyvern.stl", "_img_/Wyvern.jpg", "_img_/box art.jpg", "Parts/Egg.stl", "Parts/_img_/Egg.jpg"),
    )
    conn = library_db.connect(config.config_path)
    library_db.record_pack_original_images(conn, pack_id, ["_img_/Wyvern.jpg", "_img_/box art.jpg"])
    content_index.index_pack(conn, pack_id, dest)
    for model in library_db.list_models(conn, pack_id):
        library_db.record_thumbnail(conn, model["id"], b"thumbnail")

    whole, its_img, parts = (going.picture_in(conn, pack_id, folder) for folder in ("", "_img_", "Parts"))
    conn.close()

    assert whole == its_img == f"/packs/{pack_id}/cover/candidate?path=_img_%2FWyvern.jpg&size=full"
    assert parts is not None and parts.startswith("/thumbnails/")  # Parts/_img_/Egg.jpg is the tool's


def test_a_pack_s_colour_templates_are_counted_in_every_list_of_what_goes(config, tmp_path):
    pack_id, _ = _seed_pack(config, tmp_path, name="Cats")
    conn = library_db.connect(config.config_path)
    model_id = conn.execute("SELECT id FROM models WHERE pack_id = ?", (pack_id,)).fetchone()[0]
    for name in ("One", "Two"):
        library_db.add_colour_template(conn, model_id, name, [library_db.TemplatePick(1, "#000000")], user_id=None)
    g = going.packs(conn, [pack_id])[pack_id]
    summary = library_db.pack_deletion_summary(conn, [pack_id])
    conn.close()

    assert g.colour_templates == 2 and g.anything_with_it
    assert _text(_macro("{{ gone.with_it(g) }}", g=g)) == "What goes with it: 2 color templates."
    rows = _macro('{{ gone.what_goes(s, "Set on its models", "to it", "in it") }}', s=summary)
    assert "Set on its models 2 color templates" in _text(rows)
