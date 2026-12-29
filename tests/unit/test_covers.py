"""Pack covers: which image is one, and what happens to the bytes.

Every rule here came out of a read-only survey of the real libraries
(execution/covers.py's docstring carries the numbers), so the fixtures
are shaped after real data rather than invented: `logo.jpeg` repeated
across packs is a vendor logo that really does sit in 46 of one
library's 246, and `cards/<pack> A.jpg` is really how Puzzles_Props
stores 194 playing-card images that must never win over the hero shot.
"""

from __future__ import annotations

import io
import threading
from pathlib import Path

import pytest
from PIL import Image

from omnichest3d import library_db
from omnichest3d.config import Config
from omnichest3d.execution import covers
from omnichest3d.execution.pack_scan import scan_pack
from omnichest3d.execution.reconcile import reconcile_library
from omnichest3d.execution.run_state import UnitRecord
from omnichest3d.naming.marketing_strings import load_default
from omnichest3d.rendering.result import SkipReason
from tests.unit.test_priority import background, in_a_thread, niceness_of_the_main_thread, niceness_of_this_thread


def _jpeg(path: Path, size=(600, 400), colour=(200, 60, 60)) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", size, colour).save(path, format="JPEG")
    return path


def _find(pack_dir: Path, name: str | None = None):
    return covers.find_cover(
        pack_dir, name or pack_dir.name, scan_pack(pack_dir).manifest_entries, load_default()
    )


# --- rule 1: named after the pack ---


def test_an_image_named_after_the_pack_is_the_cover(tmp_path):
    pack = tmp_path / "Herbalists Goblet"
    _jpeg(pack / "Herbalists Goblet.jpg")
    _jpeg(pack / "extra.jpg")

    found = _find(pack)

    assert found is not None
    assert found.relative_path == "Herbalists Goblet.jpg"
    assert found.source == covers.COVER_SOURCE_NAMED


def test_the_name_is_compared_through_the_projects_own_naming_chain(tmp_path):
    """`DemonwraithScyth @Plasttt3d.jpeg` is a real pack-root image in
    one library, beside a folder the tool named `DemonwraithScyth`. Raw
    string equality misses 53 covers in the big library and 10 in the
    live one; this is the entire reason normalization is used."""
    pack = tmp_path / "DemonwraithScyth"
    _jpeg(pack / "DemonwraithScyth @Plasttt3d.jpg")
    _jpeg(pack / "something else.jpg")

    found = _find(pack)

    assert found is not None
    assert found.relative_path == "DemonwraithScyth @Plasttt3d.jpg"
    assert found.source == covers.COVER_SOURCE_NAMED


def test_a_named_image_beats_being_the_only_other_image(tmp_path):
    pack = tmp_path / "Cryptex"
    _jpeg(pack / "Cryptex.jpg")

    assert _find(pack).source == covers.COVER_SOURCE_NAMED


# --- rule 2: the only image in the root ---


def test_the_only_image_in_the_pack_root_is_the_cover(tmp_path):
    """4,910 packs of the real 11,767 are in exactly this state, most
    of them with the image named `1.jpg`."""
    pack = tmp_path / "Some Pack"
    _jpeg(pack / "1.jpg")

    found = _find(pack)

    assert found is not None
    assert found.relative_path == "1.jpg"
    assert found.source == covers.COVER_SOURCE_ONLY_IMAGE


def test_several_root_images_take_the_first_alphabetically(tmp_path):
    """2,322 packs of the real 11,767 are in this state. This used to
    produce no cover at all, on the argument that an arbitrary pick
    looks deliberate while being wrong. The admin picker reverses that
    trade: a plausible cover someone can replace in two clicks beats a
    borrowed model thumbnail nobody can replace."""
    pack = tmp_path / "Some Pack"
    _jpeg(pack / "2.jpg")
    _jpeg(pack / "1.jpg")

    found = _find(pack)

    assert found is not None
    assert found.relative_path == "1.jpg"
    assert found.source == covers.COVER_SOURCE_FIRST_IMAGE


def test_alphabetical_ignores_case(tmp_path):
    """`sorted()` puts every uppercase name ahead of every lowercase
    one, so `Zebra.jpg` would beat `apple.jpg`. Measured over the 2,322
    multi-image packs, raw ASCII order picks a different image from this
    in 61 of them."""
    pack = tmp_path / "Some Pack"
    _jpeg(pack / "Zebra.jpg")
    _jpeg(pack / "apple.jpg")

    assert _find(pack).relative_path == "apple.jpg"


def test_alphabetical_compares_digit_runs_as_numbers(tmp_path):
    """Character by character `img10.jpg` comes before `img2.jpg`,
    because `1` < `2`. 98 of the 2,322 differ on this alone."""
    pack = tmp_path / "Some Pack"
    _jpeg(pack / "img10.jpg")
    _jpeg(pack / "img2.jpg")

    assert _find(pack).relative_path == "img2.jpg"


def test_names_differing_only_in_case_still_have_one_fixed_order(tmp_path):
    """Lowercasing alone makes `A.jpg` and `a.jpg` compare EQUAL, and
    the winner then falls out of whatever order the walk produced -
    which is directory order, the exact non-determinism the duplicate
    sweep exists to avoid elsewhere. The raw name is the final tiebreak
    for that reason."""
    assert sorted(["a.jpg", "A.jpg"], key=covers.human_sort_key) == sorted(
        ["A.jpg", "a.jpg"], key=covers.human_sort_key
    )


def test_a_pack_with_no_images_has_no_cover(tmp_path):
    pack = tmp_path / "Some Pack"
    (pack).mkdir()
    (pack / "model.stl").write_bytes(b"solid")

    assert _find(pack) is None


# --- rule 4: below the root, and only when the root holds nothing ---


def test_a_root_image_always_beats_a_deeper_one(tmp_path):
    """Puzzles_Props keeps 194 images under `cards/`, named after the
    pack they belong to - so the deep image here satisfies the NAME rule
    while the root image satisfies nothing but being where it is. The
    root still wins, and that ordering is what keeps a playing card from
    becoming the hero shot now that the search is no longer root-only."""
    pack = tmp_path / "Herbalists Goblet"
    _jpeg(pack / "cards" / "Herbalists Goblet.jpg")
    _jpeg(pack / "1.jpg")

    found = _find(pack)

    assert found.relative_path == "1.jpg"
    assert found.source == covers.COVER_SOURCE_ONLY_IMAGE


def test_a_pack_with_an_empty_root_uses_its_shallowest_image(tmp_path):
    """52 of one library's 246 packs are in exactly this state, with
    their images in folders really called `Renders`, `Final images`,
    `Photos` and `PIX`."""
    pack = tmp_path / "Ghoul Caravan"
    _jpeg(pack / "Renders" / "Ghoul Cover.jpg")
    (pack / "model.stl").write_bytes(b"solid")

    found = _find(pack)

    assert found is not None
    assert found.relative_path == "Renders/Ghoul Cover.jpg"
    assert found.source == covers.COVER_SOURCE_DEEP_IMAGE


def test_the_shallowest_depth_wins_before_the_name_is_consulted(tmp_path):
    """Depth is not one tiebreak among several. A promo shot one level
    down beats a pack-named image three levels down beside the STLs,
    which in the real library is a per-model render rather than the
    hero image."""
    pack = tmp_path / "Some Pack"
    _jpeg(pack / "Renders" / "zzz.jpg")
    _jpeg(pack / "files" / "supported" / "Some Pack.jpg")

    assert _find(pack).relative_path == "Renders/zzz.jpg"


def test_within_one_depth_a_pack_named_image_wins(tmp_path):
    """`January 2023 - The Badger's Den/The Badger's Den.jpg` is a
    cover, and alphabetical order alone would not have picked it."""
    pack = tmp_path / "The Badger's Den"
    _jpeg(pack / "January 2023" / "aaa.jpg")
    _jpeg(pack / "January 2023" / "The Badger's Den.jpg")

    found = _find(pack)

    assert found.relative_path == "January 2023/The Badger's Den.jpg"
    assert found.source == covers.COVER_SOURCE_DEEP_IMAGE


def test_a_model_previews_img_folder_is_never_a_cover(tmp_path):
    """`_img_/<stem>.png` is this tool's OWN full-size preview, written
    by the thumbnail backfill. It is in the pack, it is a PNG, and it
    is a model thumbnail - so a cover taken from it is the fallback
    dressed up as the thing that replaces the fallback.

    Measured, this is not an edge case: 80 of 154 packs whose root holds
    no image have their shallowest image inside `_img_`, so the
    exclusion is what turns those 154 into the 52 real ones. Here the
    `_img_` file is BOTH shallower than the real image and named after
    the pack, so it wins on every other rule in the file."""
    pack = tmp_path / "Some Pack"
    _jpeg(pack / "_img_" / "Some Pack.png")
    _jpeg(pack / "Renders" / "hero.jpg")

    found = _find(pack)

    assert found is not None
    assert found.relative_path == "Renders/hero.jpg"


def test_a_pack_holding_only_img_previews_has_no_cover(tmp_path):
    pack = tmp_path / "Some Pack"
    (pack / "_img_").mkdir(parents=True)
    _jpeg(pack / "_img_" / "model.png")

    assert _find(pack) is None


def test_macos_metadata_is_not_a_cover(tmp_path):
    pack = tmp_path / "Some Pack"
    pack.mkdir()
    (pack / "._1.jpg").write_bytes(b"AppleDouble fork")

    assert _find(pack) is None


def test_the_macosx_shadow_tree_is_not_a_cover(tmp_path):
    """`__MACOSX/` mirrors the real tree file for file, so every image
    in the pack appears there a second time - and its copy is one level
    shallower than the original whenever the original sits in a
    subfolder, which is precisely when rule 4 runs."""
    pack = tmp_path / "Some Pack"
    _jpeg(pack / "__MACOSX" / "hero.jpg")
    _jpeg(pack / "Renders" / "hero.jpg")

    assert _find(pack).relative_path == "Renders/hero.jpg"


# --- rendering ---


def _render(path: Path) -> covers.CoverRender:
    return covers.render_cover_thumbnail(path)


def test_a_cover_renders_to_a_jpeg_that_preserves_aspect_ratio(tmp_path):
    """Two decisions in one assertion.

    JPEG rather than PNG: a cover is a photograph, and over the real
    library's covers PNG averages 67.7 kB against JPEG's 12.3 kB - at
    the target 11,767 packs that is 816 MB of database blobs versus
    149 MB.

    Not squared off: style.css already gives `.pack-thumb`
    `aspect-ratio: 1/1; object-fit: contain`, so letterboxing here would
    bake grey bars in and then letterbox those.
    """
    render = _render(_jpeg(tmp_path / "wide.jpg", size=(1200, 400)))

    assert render.image is not None
    with Image.open(io.BytesIO(render.image)) as out:
        assert out.format == "JPEG"
        assert out.size == (256, 85)


def test_a_cmyk_jpeg_renders(tmp_path):
    """A real failure mode: PNG cannot hold CMYK, so a cover saved
    straight through raises instead of rendering."""
    path = tmp_path / "cmyk.jpg"
    Image.new("CMYK", (400, 400), (0, 0, 0, 0)).save(path, format="JPEG")

    assert _render(path).image is not None


def test_a_palette_png_renders(tmp_path):
    path = tmp_path / "palette.png"
    Image.new("P", (400, 400)).save(path, format="PNG")

    assert _render(path).image is not None


def test_transparency_becomes_white_rather_than_black(tmp_path):
    """JPEG cannot hold alpha, and a bare convert("RGB") leaves whatever
    was under it - for a cut-out render, solid black.

    No real cover in the library is actually transparent today (10 of
    600 sampled carry an alpha channel; all 10 are fully opaque), so
    this guards a case that has not arrived rather than one that has.
    A cover is exactly the kind of image people export cut out.
    """
    path = tmp_path / "cutout.png"
    Image.new("RGBA", (400, 400), (255, 0, 0, 0)).save(path, format="PNG")

    render = _render(path)

    assert render.image is not None
    with Image.open(io.BytesIO(render.image)) as out:
        assert out.convert("RGB").getpixel((10, 10)) == pytest.approx((255, 255, 255), abs=3)


def test_a_transparent_palette_png_also_becomes_white(tmp_path):
    """The palette case specifically, because it is the one that made
    Pillow warn during a real 5,111-cover pass: "Palette images with
    Transparency expressed in bytes should be converted to RGBA
    images". Routing it through RGBA is what silences that AND gets the
    pixels right."""
    path = tmp_path / "palette-alpha.png"
    image = Image.new("P", (400, 400))
    image.putpalette(b"".join(bytes([0, 0, 0]) for _ in range(256)))
    image.save(path, format="PNG", transparency=0)

    render = _render(path)

    assert render.image is not None
    with Image.open(io.BytesIO(render.image)) as out:
        assert out.convert("RGB").getpixel((10, 10)) == pytest.approx((255, 255, 255), abs=3)


def test_a_file_that_is_not_an_image_is_a_reason_not_an_exception(tmp_path):
    path = tmp_path / "not-really.jpg"
    path.write_bytes(b"this is not a JPEG at all")

    render = _render(path)

    assert render.image is None
    assert render.reason is SkipReason.NOT_AN_IMAGE
    assert "not an image" in render.describe()


def test_a_missing_file_is_a_reason_not_an_exception(tmp_path):
    render = _render(tmp_path / "gone.jpg")

    assert render.image is None
    assert render.reason is SkipReason.UNREADABLE


def test_an_oversized_image_is_a_reason_not_an_exception(tmp_path, monkeypatch):
    """Pillow's decompression-bomb guard has to surface as a skip with a
    reason, the same as every other render failure - the largest
    pack-root image in the real library is 42 MB."""
    monkeypatch.setattr(Image, "MAX_IMAGE_PIXELS", 16)
    path = _jpeg(tmp_path / "huge.jpg", size=(400, 400))

    render = _render(path)

    assert render.image is None
    assert render.reason is SkipReason.RENDER_ERROR
    assert "too large" in render.detail


# --- the duplicate sweep ---


def _config(tmp_path) -> Config:
    return Config(
        stl_dl_path=tmp_path / "stl_dl",
        stl_tmp_path=tmp_path / "stl_tmp",
        stl_out_path=tmp_path / "stl_out",
        config_path=tmp_path / "config",
        log_level="INFO",
        free_space_floor_gb=50.0,
        free_space_safety_margin=1.15,
    )


def _pack_on_disk(tmp_path, name: str, *, image: str | None = None, image_bytes: bytes | None = None) -> Path:
    """`image_bytes` is how a test says "these two packs hold the SAME
    file". Without it each pack gets a distinguishable image, because
    the sweep works on bytes and a fixture that accidentally writes one
    identical JPEG everywhere would sweep the whole library."""
    pack = tmp_path / "stl_out" / "_UNSORTED" / name
    pack.mkdir(parents=True)
    (pack / f"{name}.stl").write_bytes(b"solid")
    if image:
        if image_bytes is None:
            shade = sum(name.encode()) % 200
            _jpeg(pack / image, colour=(shade, 60, 60))
        else:
            (pack / image).write_bytes(image_bytes)
    return pack


def _covers_in(conn) -> dict[str, tuple[str, str]]:
    rows = conn.execute(
        "SELECT p.display_name, c.relative_path, c.source FROM pack_covers c JOIN packs p ON p.id = c.pack_id"
    ).fetchall()
    return {r["display_name"]: (r["relative_path"], r["source"]) for r in rows}


def test_reconcile_records_covers_and_sweeps_the_shared_one(tmp_path):
    """The vendor-logo case, end to end. 46 packs in one library share
    one byte-identical `logo.jpeg`; none of them should end up with it
    as their cover, while a pack whose image is its own keeps it."""
    config = _config(tmp_path)
    logo = _jpeg(tmp_path / "logo-source.jpg").read_bytes()
    _pack_on_disk(tmp_path, "Vendor Pack A", image="logo.jpg", image_bytes=logo)
    _pack_on_disk(tmp_path, "Vendor Pack B", image="logo.jpg", image_bytes=logo)
    _pack_on_disk(tmp_path, "Real Pack", image="Real Pack.jpg")
    _pack_on_disk(tmp_path, "Own Image Pack", image="1.jpg")

    result = reconcile_library(config)

    conn = library_db.connect(config.config_path)
    try:
        recorded = _covers_in(conn)
    finally:
        conn.close()

    assert set(recorded) == {"Real Pack", "Own Image Pack"}
    assert recorded["Real Pack"] == ("Real Pack.jpg", covers.COVER_SOURCE_NAMED)
    assert recorded["Own Image Pack"][1] == covers.COVER_SOURCE_ONLY_IMAGE
    assert result.covers_swept == 2
    # ONE only_image, not three. The count is of covers actually
    # recorded, and a shared candidate is rejected before it is written
    # rather than written and deleted again - so a pass that keeps one
    # cover no longer reports having recorded three.
    assert result.covers_by_source == {covers.COVER_SOURCE_NAMED: 1, covers.COVER_SOURCE_ONLY_IMAGE: 1}


def test_the_sweep_covers_the_two_new_rules_and_still_exempts_named(tmp_path):
    """Widening the automatic rules widens what can be shared, so the
    sweep had to widen with them - measured, 'first_image' and
    'deep_image' reach 4 more byte-identical images in one library
    beyond the 46 packs sharing `logo.jpeg`.

    The exemption is the real case that earned it: `… Supported
    files.jpg` and `… Unsupported files.jpg` are the same photograph
    sitting beside two archives that really are two separate packs, and
    something named them deliberately.
    """
    config = _config(tmp_path)
    shared = _jpeg(tmp_path / "shared-source.jpg").read_bytes()
    out = tmp_path / "stl_out" / "_UNSORTED"

    def _pack(name: str) -> Path:
        pack = out / name
        pack.mkdir(parents=True)
        (pack / f"{name}.stl").write_bytes(b"solid")
        return pack

    for name in ("Several A", "Several B"):
        pack = _pack(name)
        (pack / "logo.jpg").write_bytes(shared)
        _jpeg(pack / "zzz.jpg", colour=(sum(name.encode()) % 200, 60, 60))
    for name in ("Deep A", "Deep B"):
        pack = _pack(name)
        (pack / "Renders").mkdir()
        (pack / "Renders" / "promo.jpg").write_bytes(shared)
    for name in ("Named A", "Named B"):
        (_pack(name) / f"{name}.jpg").write_bytes(shared)

    result = reconcile_library(config)

    conn = library_db.connect(config.config_path)
    try:
        recorded = _covers_in(conn)
    finally:
        conn.close()

    assert set(recorded) == {"Named A", "Named B"}
    assert result.covers_swept == 4
    # Only what survived. The four swept candidates are never written,
    # so they are no longer counted as recorded either
    # - the pass used to report six covers and keep two.
    assert result.covers_by_source == {covers.COVER_SOURCE_NAMED: 2}


def test_the_sweep_never_touches_an_admin_cover(tmp_path):
    """An admin can legitimately choose an image two packs share - a
    studio's group shot for two halves of one release, say. The sweep is
    a rule about ARBITRARY picks, and a choice is not one."""
    conn = library_db.connect(tmp_path / "config")
    library_db.initialize_schema(conn)
    try:
        ids = []
        for name in ("Pack One", "Pack Two"):
            dest = tmp_path / "stl_out" / name
            dest.mkdir(parents=True)
            (dest / f"{name}.stl").write_bytes(b"solid")
            record = UnitRecord(
                unit_id=f"unit-{name}",
                display_name=name,
                kind="single_archive",
                sources=["/stl_dl/pack.zip"],
                destination_path=str(dest),
                outcome="extracted",
                marketing_strings_db_version=1,
            )
            ids.append(library_db.record_accepted_unit(conn, "run-1", record, scan_pack(dest)))
        for pack_id in ids:
            library_db.set_pack_cover(conn, pack_id, "group.jpg", covers.COVER_SOURCE_ADMIN, "sharedsha")

        assert library_db.delete_duplicate_automatic_covers(conn, covers.SWEEP_EXEMPT_SOURCES) == 0
        assert all(library_db.get_pack_cover(conn, pack_id) is not None for pack_id in ids)
    finally:
        conn.close()


def test_the_sweep_does_not_depend_on_the_order_packs_were_scanned(tmp_path, monkeypatch):
    """The reason it is a sweep and not an incremental check. An
    as-you-go 'is this already someone's cover?' test keeps whichever
    pack was walked first, so the answer would change with directory
    order - and on one library that means 1 of 46 packs keeps a vendor
    logo, chosen by chance."""
    logo = _jpeg(tmp_path / "logo-source.jpg").read_bytes()
    results = []
    for reverse in (False, True):
        root = tmp_path / ("b" if reverse else "a")
        config = Config(
            stl_dl_path=root / "stl_dl",
            stl_tmp_path=root / "stl_tmp",
            stl_out_path=root / "stl_out",
            config_path=root / "config",
            log_level="INFO",
            free_space_floor_gb=50.0,
            free_space_safety_margin=1.15,
        )
        for name in ("Pack One", "Pack Two"):
            pack = root / "stl_out" / "_UNSORTED" / name
            pack.mkdir(parents=True)
            (pack / f"{name}.stl").write_bytes(b"solid")
            (pack / "logo.jpg").write_bytes(logo)

        import omnichest3d.execution.reconcile as reconcile_mod

        real_iter = reconcile_mod.iter_pack_dirs
        monkeypatch.setattr(
            reconcile_mod,
            "iter_pack_dirs",
            lambda r, *rest, _real=real_iter, _rev=reverse: (
                sorted(_real(r, *rest)[0], reverse=_rev),
                _real(r, *rest)[1],
            ),
        )
        reconcile_library(config)
        conn = library_db.connect(config.config_path)
        try:
            results.append(_covers_in(conn))
        finally:
            conn.close()

    assert results[0] == results[1] == {}


def test_an_admin_cover_is_not_replaced_by_an_automatic_one(tmp_path):
    """Rule 5, in the case that actually tests it: the pack ALSO holds
    an image named after itself, so rule 1 produces a candidate on every
    pass. Without the guard in set_pack_cover, a person's choice would
    last exactly until the next reconcile."""
    config = _config(tmp_path)
    pack_dir = _pack_on_disk(tmp_path, "Some Pack", image="Some Pack.jpg")
    _jpeg(pack_dir / "chosen.jpg", colour=(10, 10, 200))
    reconcile_library(config)

    conn = library_db.connect(config.config_path)
    try:
        pack_id = library_db.find_pack_by_stl_out_path(conn, str(pack_dir))["id"]
        assert library_db.get_pack_cover(conn, pack_id)["relative_path"] == "Some Pack.jpg"
        library_db.set_pack_cover(conn, pack_id, "chosen.jpg", covers.COVER_SOURCE_ADMIN, "deadbeef")
        library_db.record_pack_cover_thumbnail(conn, pack_id, b"rendered")
    finally:
        conn.close()

    reconcile_library(config)

    conn = library_db.connect(config.config_path)
    try:
        row = library_db.get_pack_cover(conn, pack_id)
        assert row["relative_path"] == "chosen.jpg"
        assert row["source"] == covers.COVER_SOURCE_ADMIN
        # And its render survived: set_pack_cover only clears the blob
        # when it actually changes the row.
        assert library_db.get_pack_cover_data(conn, pack_id) == b"rendered"
    finally:
        conn.close()


def test_an_admin_cover_survives_a_pass_that_finds_nothing(tmp_path):
    """The other half of rule 5, in detect_cover rather than
    set_pack_cover: automatic detection giving up must not delete a
    choice a person made. Two unnamed root images is exactly the state
    the picker exists for, so it is also the state where this matters."""
    config = _config(tmp_path)
    pack_dir = _pack_on_disk(tmp_path, "Some Pack", image="1.jpg")
    _jpeg(pack_dir / "chosen.jpg", colour=(10, 10, 200))
    reconcile_library(config)

    conn = library_db.connect(config.config_path)
    try:
        pack_id = library_db.find_pack_by_stl_out_path(conn, str(pack_dir))["id"]
        library_db.set_pack_cover(conn, pack_id, "chosen.jpg", covers.COVER_SOURCE_ADMIN, "deadbeef")
        library_db.record_pack_cover_thumbnail(conn, pack_id, b"rendered")
    finally:
        conn.close()

    reconcile_library(config)

    conn = library_db.connect(config.config_path)
    try:
        row = library_db.get_pack_cover(conn, pack_id)
        assert row["relative_path"] == "chosen.jpg"
        assert row["source"] == covers.COVER_SOURCE_ADMIN
        # And its render survived too - set_pack_cover only clears the
        # blob when it actually changes the row.
        assert library_db.get_pack_cover_data(conn, pack_id) == b"rendered"
    finally:
        conn.close()


def test_a_cover_that_leaves_the_pack_leaves_the_database(tmp_path):
    config = _config(tmp_path)
    pack_dir = _pack_on_disk(tmp_path, "Some Pack", image="1.jpg")
    reconcile_library(config)
    (pack_dir / "1.jpg").unlink()

    reconcile_library(config)

    conn = library_db.connect(config.config_path)
    try:
        pack_id = library_db.find_pack_by_stl_out_path(conn, str(pack_dir))["id"]
        assert library_db.get_pack_cover(conn, pack_id) is None
    finally:
        conn.close()


def test_changing_the_cover_image_clears_the_rendered_thumbnail(tmp_path):
    """The blob is derived from the file. Leaving it in place would
    serve the old image from a row describing the new one, and the
    endpoint's ETag comes from generated_at, so no client would notice."""
    config = _config(tmp_path)
    pack_dir = _pack_on_disk(tmp_path, "Some Pack", image="1.jpg")
    reconcile_library(config)
    conn = library_db.connect(config.config_path)
    pack_id = library_db.find_pack_by_stl_out_path(conn, str(pack_dir))["id"]
    library_db.record_pack_cover_thumbnail(conn, pack_id, b"stale-render")
    conn.close()

    _jpeg(pack_dir / "1.jpg", size=(50, 50), colour=(10, 200, 10))
    reconcile_library(config)

    conn = library_db.connect(config.config_path)
    try:
        row = library_db.get_pack_cover(conn, pack_id)
        assert library_db.get_pack_cover_data(conn, pack_id) is None
        assert row["generated_at"] is None
    finally:
        conn.close()


def test_a_dry_run_reconcile_writes_no_covers(tmp_path):
    config = _config(tmp_path)
    _pack_on_disk(tmp_path, "Some Pack", image="1.jpg")

    reconcile_library(config, dry_run=True)

    conn = library_db.connect(config.config_path)
    try:
        assert conn.execute("SELECT COUNT(*) FROM pack_covers").fetchone()[0] == 0
    finally:
        conn.close()


# --- the backfill ---


def test_the_backfill_renders_what_reconcile_detected(tmp_path):
    config = _config(tmp_path)
    _pack_on_disk(tmp_path, "Some Pack", image="1.jpg")
    reconcile_library(config)

    result = covers.generate_missing_pack_covers(config)

    assert (result.processed, result.rendered) == (1, 1)
    conn = library_db.connect(config.config_path)
    try:
        pack_id = conn.execute("SELECT pack_id FROM pack_covers").fetchone()["pack_id"]
        assert library_db.get_pack_cover_data(conn, pack_id).startswith(b"\xff\xd8\xff")
        assert library_db.get_pack_cover_generated_at(conn, pack_id) is not None
    finally:
        conn.close()



class _NicenessAtEachCover:
    def __init__(self):
        self.seen = []

    def scan_started(self): ...

    def scan_finished(self, total_units): ...

    def unit_started(self, index, total, name):
        self.seen.append((niceness_of_this_thread(), niceness_of_the_main_thread()))

    def unit_finished(self, index, total, name, elapsed_seconds, rendered, skipped_as): ...


def test_the_backfill_renders_in_the_background(tmp_path):
    """A library-wide pass, which nobody is waiting on, runs below the pages."""
    config = _config(tmp_path)
    _pack_on_disk(tmp_path, "Some Pack", image="1.jpg")
    reconcile_library(config)
    progress = _NicenessAtEachCover()

    result = in_a_thread(lambda: covers.generate_missing_pack_covers(config, on_progress=progress))

    assert result.rendered == 1
    assert progress.seen == [(background(), niceness_of_the_main_thread())]

def test_the_backfill_makes_the_poster_a_video_cover_needs(tmp_path, make_video):
    """Found, repairing three real packs. A video cover's image does not
    exist until something extracts it, and only the accept path did -
    through render_and_record. So a video cover DETECTED BY RECONCILE
    could never be rendered: the backfill went straight for the poster
    it was waiting for and logged "unreadable" every single pass,
    forever."""
    config = _config(tmp_path)
    pack = _pack_on_disk(tmp_path, "Triceratops")
    make_video(pack / "Triceratops.mp4")
    reconcile_library(config)
    assert not (pack / "_img_" / "Triceratops.poster.jpg").exists()

    result = covers.generate_missing_pack_covers(config)

    assert (result.processed, result.rendered) == (1, 1)
    assert (pack / "_img_" / "Triceratops.poster.jpg").exists()
    # architecture.md, "Library permissions".
    assert (pack / "_img_").stat().st_mode & 0o777 == 0o777
    assert (pack / "_img_" / "Triceratops.poster.jpg").stat().st_mode & 0o777 == 0o666
    conn = library_db.connect(config.config_path)
    try:
        pack_id = conn.execute("SELECT pack_id FROM pack_covers").fetchone()["pack_id"]
        assert library_db.get_pack_cover_data(conn, pack_id).startswith(b"\xff\xd8\xff")
    finally:
        conn.close()


def test_a_video_that_yields_no_poster_is_counted_not_crashed(tmp_path):
    config = _config(tmp_path)
    pack = _pack_on_disk(tmp_path, "Broken Video")
    (pack / "Broken Video.mp4").write_bytes(b"not really a video")
    reconcile_library(config)

    result = covers.generate_missing_pack_covers(config)

    assert (result.processed, result.rendered) == (1, 0)
    assert result.skipped_by_reason == {SkipReason.UNREADABLE.value: 1}


def test_the_backfill_is_resumable_and_does_nothing_twice(tmp_path):
    config = _config(tmp_path)
    _pack_on_disk(tmp_path, "Some Pack", image="1.jpg")
    reconcile_library(config)
    covers.generate_missing_pack_covers(config)

    again = covers.generate_missing_pack_covers(config)

    assert (again.processed, again.rendered) == (0, 0)


def test_one_unrenderable_cover_does_not_stop_the_rest(tmp_path):
    config = _config(tmp_path)
    broken = _pack_on_disk(tmp_path, "Broken Pack")
    (broken / "1.jpg").write_bytes(b"not a jpeg")
    _pack_on_disk(tmp_path, "Fine Pack", image="1.jpg")
    reconcile_library(config)

    result = covers.generate_missing_pack_covers(config)

    assert result.processed == 2
    assert result.rendered == 1
    assert result.skipped_by_reason == {SkipReason.NOT_AN_IMAGE.value: 1}
    assert "1 not an image" in result.describe_skips()


@pytest.fixture(autouse=True)
def _quiet_cover_warnings(caplog):
    """The backfill logs a warning per unrenderable cover, by design.
    Kept out of the test output."""
    caplog.set_level("ERROR", logger="omnichest3d.execution.covers")


def test_a_pack_row_whose_record_is_gone_is_not_resurrected_by_a_render(tmp_path):
    """record_pack_cover_thumbnail is an UPDATE, not an INSERT: a cover
    swept (or a pack deleted) while a render was in flight must not come
    back as a row with a blob and no detection behind it."""
    config = _config(tmp_path)
    pack_dir = _pack_on_disk(tmp_path, "Some Pack", image="1.jpg")
    reconcile_library(config)

    conn = library_db.connect(config.config_path)
    try:
        pack_id = library_db.find_pack_by_stl_out_path(conn, str(pack_dir))["id"]
        library_db.clear_pack_cover(conn, pack_id)
        library_db.record_pack_cover_thumbnail(conn, pack_id, b"late-render")
        assert library_db.get_pack_cover(conn, pack_id) is None
    finally:
        conn.close()


def test_a_deleted_pack_takes_its_cover_with_it(tmp_path):
    """ON DELETE CASCADE, asserted rather than assumed - the WebUI's
    delete-pack path relies on it."""
    config = _config(tmp_path)
    pack_dir = _pack_on_disk(tmp_path, "Some Pack", image="1.jpg")
    reconcile_library(config)

    conn = library_db.connect(config.config_path)
    try:
        pack_id = library_db.find_pack_by_stl_out_path(conn, str(pack_dir))["id"]
        library_db.delete_pack(conn, pack_id)
        assert conn.execute("SELECT COUNT(*) FROM pack_covers").fetchone()[0] == 0
    finally:
        conn.close()


def test_running_reconcile_twice_writes_no_cover_the_second_time(tmp_path):
    """The churn this replaced: detection wrote the shared covers and the
    sweep deleted them again, on EVERY pass, for ever. Measured on one
    library, every reconcile reported "50 covers recorded" and "50 swept"
    with nothing changing - 50 image hashes, 50 inserts and 50 deletes
    per run, and a window in which a concurrent cover backfill would
    render 50 images about to be thrown away.

    The second pass must now be genuinely idle: nothing recorded, and the
    same set still rejected.
    """
    config = _config(tmp_path)
    logo = _jpeg(tmp_path / "logo-source.jpg").read_bytes()
    _pack_on_disk(tmp_path, "Vendor Pack A", image="logo.jpg", image_bytes=logo)
    _pack_on_disk(tmp_path, "Vendor Pack B", image="logo.jpg", image_bytes=logo)
    _pack_on_disk(tmp_path, "Own Image Pack", image="1.jpg")

    first = reconcile_library(config)
    second = reconcile_library(config)

    assert first.covers_by_source == {covers.COVER_SOURCE_ONLY_IMAGE: 1}
    assert second.covers_by_source == {}
    assert first.covers_swept == second.covers_swept == 2

    conn = library_db.connect(config.config_path)
    try:
        assert set(_covers_in(conn)) == {"Own Image Pack"}
    finally:
        conn.close()


def test_an_exempt_cover_does_not_make_another_packs_bytes_shared(tmp_path):
    """The exemption has two halves, and this is the one that is easy to
    miss: a `named` cover is not only spared the sweep, it does not COUNT
    towards whether anyone else's bytes are shared.

    So one deliberate photograph beside a pack that names it does not
    cost an unrelated pack its only image. Sharing takes two candidates
    the rule actually applies to.
    """
    config = _config(tmp_path)
    shot = _jpeg(tmp_path / "shot-source.jpg").read_bytes()
    _pack_on_disk(tmp_path, "Great War", image="Great War.jpg", image_bytes=shot)
    _pack_on_disk(tmp_path, "Other Pack", image="1.jpg", image_bytes=shot)

    result = reconcile_library(config)

    conn = library_db.connect(config.config_path)
    try:
        recorded = _covers_in(conn)
    finally:
        conn.close()

    assert set(recorded) == {"Great War", "Other Pack"}
    assert result.covers_swept == 0
    assert result.covers_by_source == {
        covers.COVER_SOURCE_NAMED: 1,
        covers.COVER_SOURCE_ONLY_IMAGE: 1,
    }


# --- the video rule (architecture.md, "Pack covers") ---


@pytest.fixture
def conn(tmp_path):
    connection = library_db.connect(tmp_path / "config")
    library_db.initialize_schema(connection)
    try:
        yield connection
    finally:
        connection.close()


def _pack(conn, pack_dir: Path) -> int:
    """A pack directory registered in the database, so the cover
    functions that take a pack_id have one to take."""
    (pack_dir / "model.stl").write_bytes(b"solid")
    record = UnitRecord(
        unit_id=f"unit-{pack_dir.name}",
        display_name=pack_dir.name,
        kind="single_archive",
        sources=["/stl_dl/pack.zip"],
        destination_path=str(pack_dir),
        outcome="extracted",
        marketing_strings_db_version=1,
    )
    return library_db.record_accepted_unit(conn, "run-1", record, scan_pack(pack_dir))



def test_a_root_video_named_after_the_pack_is_the_cover(tmp_path, make_video):
    """Packs whose zips hold no image at all - listed and confirmed, so
    the video is the only picture they will ever have."""
    pack = tmp_path / "Triceratops"
    make_video(pack / "Triceratops.mp4")

    found = _find(pack)

    assert found is not None
    assert found.source == covers.COVER_SOURCE_VIDEO
    assert found.video_path == "Triceratops.mp4"
    # The candidate names the POSTER, so everything downstream of it
    # carries on knowing only about images.
    assert found.relative_path == "_img_/Triceratops.poster.jpg"


def test_the_video_is_hashed_not_the_poster(tmp_path, make_video):
    """The sweep asks "did two packs get the same vendor file?", which
    is a question about the source. Hashing our own generated poster
    would let a re-render answer it differently."""
    pack = tmp_path / "Triceratops"
    video = make_video(pack / "Triceratops.mp4")

    found = _find(pack)

    assert found is not None
    assert found.sha1 == covers.sha1_of(video)


def test_a_video_beats_an_image_beside_it(tmp_path, make_video):
    """A moving turntable is a better answer than a still. Both files
    are in the pack - the runner carries both - and only the CHOICE
    prefers the video."""
    pack = tmp_path / "Triceratops"
    make_video(pack / "Triceratops.mp4")
    _jpeg(pack / "Triceratops.jpg")

    found = _find(pack)

    assert found is not None
    assert found.source == covers.COVER_SOURCE_VIDEO


def test_turning_the_preference_off_picks_the_image(tmp_path, make_video):
    """The seam a Settings toggle will use. It has to be observable, or
    it is not a seam - and the image has to still be on disk for it to
    have anything to fall back to, which is why the runner copies both
    sidecars rather than only the winner."""
    pack = tmp_path / "Triceratops"
    make_video(pack / "Triceratops.mp4")
    _jpeg(pack / "Triceratops.jpg")

    found = covers.find_cover(
        pack, pack.name, scan_pack(pack).manifest_entries, load_default(), prefer_video=False
    )

    assert found is not None
    assert found.source == covers.COVER_SOURCE_NAMED
    assert found.relative_path == "Triceratops.jpg"


def test_the_preference_reorders_the_rules_rather_than_dropping_one(tmp_path, make_video):
    """prefer_video=False on a pack with NO image must still find the
    video. Turning a preference off should change which answer wins, not
    throw an answer away."""
    pack = tmp_path / "Triceratops"
    make_video(pack / "Triceratops.mp4")

    found = covers.find_cover(
        pack, pack.name, scan_pack(pack).manifest_entries, load_default(), prefer_video=False
    )

    assert found is not None
    assert found.source == covers.COVER_SOURCE_VIDEO


def test_a_root_clip_wearing_an_image_name_is_still_a_video_cover(tmp_path, make_video):
    """The safety net for a pack reconcile ADOPTED from disk.

    A pack this tool ran itself never reaches here: execution/runner.py
    gives every sidecar its true extension on the way in, so the file
    that arrived as `Triceratops.gif` is sitting in the pack as
    `Triceratops.mp4`. This is the one a person filed by hand, where the
    mislabelled file would otherwise be picked as an IMAGE cover, fail
    to render, and leave the pack with no picture at all."""
    pack = tmp_path / "Triceratops"
    real_mp4 = make_video(pack / "Triceratops.mp4")
    real_mp4.rename(pack / "Triceratops.gif")

    found = _find(pack)

    assert found is not None
    assert found.source == covers.COVER_SOURCE_VIDEO
    assert found.video_path == "Triceratops.gif"
    assert found.relative_path == "_img_/Triceratops.poster.jpg"


def test_a_real_gif_in_a_pack_root_is_an_ordinary_image_cover(tmp_path):
    """The other half: positive evidence only. A genuine GIF is an image
    and is chosen by the ordinary named-after-the-pack rule."""
    pack = tmp_path / "Banner"
    pack.mkdir()
    Image.new("RGB", (60, 40), (30, 160, 30)).save(pack / "Banner.gif", format="GIF")

    found = _find(pack)

    assert found is not None
    assert found.source == covers.COVER_SOURCE_NAMED
    assert found.relative_path == "Banner.gif"
    assert found.video_path is None


def test_a_lying_gif_does_not_also_count_as_an_image(tmp_path, make_video):
    """It is excluded from BOTH rule sets, not promoted into one and
    left in the other - otherwise turning the video preference off would
    pick it as an image and be back where it started."""
    pack = tmp_path / "Triceratops"
    real_mp4 = make_video(pack / "Triceratops.mp4")
    real_mp4.rename(pack / "Triceratops.gif")

    found = covers.find_cover(
        pack, pack.name, scan_pack(pack).manifest_entries, load_default(), prefer_video=False
    )

    assert found is not None
    assert found.source == covers.COVER_SOURCE_VIDEO
    assert found.video_path == "Triceratops.gif"


def test_a_root_video_not_named_after_the_pack_is_not_a_cover(tmp_path, make_video):
    """Taken verbatim from one library, which holds 1,324 videos in 143
    packs - turntables, assembly guides, one 74-video ZBrush course.
    Twenty sit at a pack root and NOT ONE is named after its pack. A
    vendor names a video for what it IS; a download sidecar is named for
    the archive it arrived with, and that is the whole distinction the
    rule turns on."""
    pack = tmp_path / "Markova 2 Tank 124"
    make_video(pack / "How to Assemble - GAMBREL.mp4")

    assert _find(pack) is None


def test_a_video_below_the_pack_root_is_never_a_cover(tmp_path, make_video):
    """Not even one named after the pack. `Renders/`, `Videos/` and
    `Images/` are where one library's 1,304 non-root videos live, and a
    recursive rule would put a tutorial on 143 packs."""
    pack = tmp_path / "Triceratops"
    make_video(pack / "Renders" / "Triceratops.mp4")

    assert _find(pack) is None


def test_an_admin_cover_still_outranks_the_video(tmp_path, make_video, conn):
    """A stored default and an explicit choice are different kinds of
    statement, so `admin` stays above the video rule the way it stays
    above every image rule."""
    pack_dir = tmp_path / "Triceratops"
    make_video(pack_dir / "Triceratops.mp4")
    _jpeg(pack_dir / "chosen.jpg")
    pack_id = _pack(conn, pack_dir)

    library_db.set_pack_cover(conn, pack_id, "chosen.jpg", covers.COVER_SOURCE_ADMIN, "deadbeef")
    covers.detect_cover(
        conn, pack_id, pack_dir, pack_dir.name, scan_pack(pack_dir).manifest_entries, load_default()
    )

    row = library_db.get_pack_cover(conn, pack_id)
    assert row["source"] == covers.COVER_SOURCE_ADMIN
    assert row["relative_path"] == "chosen.jpg"


def test_rendering_a_video_cover_writes_its_poster_into_img(tmp_path, make_video, conn):
    """Poster generation lives at RENDER time, not detection time: this
    is already the one place that turns a cover row into bytes, so a
    poster deleted by hand heals on the next pass, and detection stays a
    reader that reconcile can run over a whole library without writing
    into every pack it looks at."""
    pack_dir = tmp_path / "Triceratops"
    make_video(pack_dir / "Triceratops.mp4")
    pack_id = _pack(conn, pack_dir)
    covers.detect_cover(
        conn, pack_id, pack_dir, pack_dir.name, scan_pack(pack_dir).manifest_entries, load_default()
    )

    assert covers.render_and_record(conn, pack_id, pack_dir) is True

    poster = pack_dir / "_img_" / "Triceratops.poster.jpg"
    assert poster.exists()
    assert Image.open(poster).size == (64, 64)
    assert library_db.get_pack_cover_data(conn, pack_id) is not None
    # Nothing half-written left behind by the atomic save.
    assert not list((pack_dir / "_img_").glob("*.partial"))


def test_no_poster_is_written_through_a_linked_img_folder(tmp_path, make_video, conn):
    """The staging-then-rename is safe against a linked FILE, which the
    rename replaces, but not against a linked FOLDER: the poster would
    have landed wherever `_img_` pointed."""
    pack_dir = tmp_path / "Triceratops"
    make_video(pack_dir / "Triceratops.mp4")
    pack_id = _pack(conn, pack_dir)
    covers.detect_cover(
        conn, pack_id, pack_dir, pack_dir.name, scan_pack(pack_dir).manifest_entries, load_default()
    )
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (pack_dir / "_img_").symlink_to(elsewhere)

    assert covers.render_and_record(conn, pack_id, pack_dir) is False
    assert list(elsewhere.iterdir()) == []


def test_a_poster_that_is_a_link_out_of_the_pack_is_not_read(tmp_path, make_video, conn):
    pack_dir = tmp_path / "Triceratops"
    make_video(pack_dir / "Triceratops.mp4")
    pack_id = _pack(conn, pack_dir)
    covers.detect_cover(
        conn, pack_id, pack_dir, pack_dir.name, scan_pack(pack_dir).manifest_entries, load_default()
    )
    outside = tmp_path / "outside.jpg"
    _jpeg(outside)
    (pack_dir / "_img_").mkdir()
    (pack_dir / "_img_" / "Triceratops.poster.jpg").symlink_to(outside)

    assert covers.render_and_record(conn, pack_id, pack_dir) is False
    assert library_db.get_pack_cover_data(conn, pack_id) is None


def test_a_deleted_poster_is_rebuilt_rather_than_404ing(tmp_path, make_video, conn):
    pack_dir = tmp_path / "Triceratops"
    make_video(pack_dir / "Triceratops.mp4")
    pack_id = _pack(conn, pack_dir)
    covers.detect_cover(
        conn, pack_id, pack_dir, pack_dir.name, scan_pack(pack_dir).manifest_entries, load_default()
    )
    covers.render_and_record(conn, pack_id, pack_dir)
    (pack_dir / "_img_" / "Triceratops.poster.jpg").unlink()

    assert covers.render_and_record(conn, pack_id, pack_dir) is True
    assert (pack_dir / "_img_" / "Triceratops.poster.jpg").exists()


def test_an_undecodable_video_leaves_the_pack_without_a_cover(tmp_path, make_video, conn):
    """A video that will not decode is a fact about the file, and must
    not turn a successfully-extracted pack into a failure."""
    pack_dir = tmp_path / "Triceratops"
    video = make_video(pack_dir / "Triceratops.mp4")
    pack_id = _pack(conn, pack_dir)
    covers.detect_cover(
        conn, pack_id, pack_dir, pack_dir.name, scan_pack(pack_dir).manifest_entries, load_default()
    )
    video.write_bytes(video.read_bytes()[:120])

    assert covers.render_and_record(conn, pack_id, pack_dir) is False
    assert library_db.get_pack_cover_data(conn, pack_id) is None


# --- stopping a backfill ---


class _StopAfter:
    """A CoverProgress that presses Stop once N packs have finished."""

    def __init__(self, cancel, after):
        self._cancel = cancel
        self._after = after
        self.finished = 0

    def scan_started(self): ...
    def scan_finished(self, total_units): ...
    def unit_started(self, index, total, name): ...

    def unit_finished(self, index, total, name, elapsed_seconds, rendered, skipped_as):
        self.finished += 1
        if self.finished == self._after:
            self._cancel.set()


def test_a_cancelled_cover_backfill_keeps_what_it_rendered(tmp_path):
    config = _config(tmp_path)
    for i, name in enumerate(("Pack A", "Pack B", "Pack C")):
        # Distinct images: byte-identical ones across packs are the
        # vendor logo the sweep drops, and then there is nothing to
        # render at all.
        _pack_on_disk(tmp_path, name, image=f"{i}.jpg")
    reconcile_library(config)
    cancel = threading.Event()

    first = covers.generate_missing_pack_covers(config, on_progress=_StopAfter(cancel, 2), cancel=cancel)

    assert (first.processed, first.rendered) == (2, 2)
    second = covers.generate_missing_pack_covers(config)
    assert (second.processed, second.rendered) == (1, 1)  # the remainder, once
    assert covers.generate_missing_pack_covers(config).processed == 0


def test_a_cover_backfill_cancelled_before_it_starts_renders_nothing(tmp_path):
    """At the TOP of the loop here, unlike the thumbnail backfill's: a
    cover is one image decode at ~12 ms, so there is no finished work to
    protect by checking at the bottom (cancellation.py)."""
    config = _config(tmp_path)
    _pack_on_disk(tmp_path, "Some Pack", image="1.jpg")
    reconcile_library(config)
    cancel = threading.Event()
    cancel.set()

    result = covers.generate_missing_pack_covers(config, cancel=cancel)

    assert (result.processed, result.rendered) == (0, 0)
