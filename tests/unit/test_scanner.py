import logging
import os
import zipfile

from omnichest3d.discovery.models import ArchiveConvention, IntakeKind
from omnichest3d.discovery.scanner import scan_stl_dl


def _touch(path, size=0):
    path.write_bytes(b"x" * size)


# A unit holds every picture that arrived beside it, so these read the
# FIRST of each list - which is what the old single field always held.
# Tests about the rest of a list name the tuples directly.
def _image(unit):
    return unit.cover_images[0].file if unit.cover_images else None


def _video(unit):
    return unit.cover_videos[0].file if unit.cover_videos else None


def _image_normalised(unit):
    return unit.cover_images[0].normalised


def _video_normalised(unit):
    return unit.cover_videos[0].normalised


def test_single_archive(tmp_path):
    _touch(tmp_path / "couch_clamp.zip", size=10)
    units = scan_stl_dl(tmp_path)
    assert len(units) == 1
    assert units[0].kind is IntakeKind.SINGLE_ARCHIVE
    assert units[0].display_name == "couch_clamp"


def test_multipart_group_becomes_one_unit(tmp_path):
    _touch(tmp_path / "Hornboy.part1.rar", size=10)
    _touch(tmp_path / "Hornboy.part2.rar", size=10)
    units = scan_stl_dl(tmp_path)
    assert len(units) == 1
    assert units[0].kind is IntakeKind.MULTIPART_ARCHIVE_GROUP
    assert units[0].multipart.is_complete


def test_dashdash_multipart_display_name_has_no_extension(tmp_path):
    # Regression test for a real bug: "Derek Dalen--001.zip"/"--002.zip"
    # showed up in reports as "Derek Dalen.zip", not "Derek Dalen" -
    # multipart.py's base_name deliberately keeps the extension for
    # execution/concat.py's benefit, which scanner.py used to pass
    # straight through as the display_name too.
    _touch(tmp_path / "Derek Dalen--001.zip", size=10)
    _touch(tmp_path / "Derek Dalen--002.zip", size=10)
    units = scan_stl_dl(tmp_path)
    assert len(units) == 1
    assert units[0].kind is IntakeKind.MULTIPART_ARCHIVE_GROUP
    assert units[0].display_name == "Derek Dalen"
    # The group itself still needs the extension internally.
    assert units[0].multipart.base_name == "Derek Dalen.zip"


def test_dashdash_pattern_with_independently_valid_parts_becomes_two_single_archives(tmp_path):
    # Real bug found in stl_dl: Derek Dalen--001.zip / --002.zip are each
    # a complete, independent zip (different real content in each) that
    # happen to match the --NNN naming convention. Grouping and
    # concatenating them as DASH_DASH_NNN would silently discard all of
    # part 1's content (unzip only sees part 2's own valid central
    # directory, treats part 1 as "extra bytes"). Since each part
    # independently parses as a complete archive, they must NOT be
    # grouped as a split - each becomes its own SINGLE_ARCHIVE unit.
    with zipfile.ZipFile(tmp_path / "Pack--001.zip", "w") as zf:
        zf.writestr("model_a.stl", b"a" * 100)
    with zipfile.ZipFile(tmp_path / "Pack--002.zip", "w") as zf:
        zf.writestr("model_b.stl", b"b" * 100)

    units = scan_stl_dl(tmp_path)

    assert len(units) == 2
    assert all(u.kind is IntakeKind.SINGLE_ARCHIVE for u in units)
    assert sorted(u.display_name for u in units) == ["Pack--001", "Pack--002"]


def test_dashdash_genuine_byte_split_still_groups(tmp_path):
    # Contrast case: a real raw byte-split's first half is a truncated
    # fragment - it must NOT independently parse as a complete archive,
    # so the false-split check correctly leaves it grouped.
    ref = tmp_path / "_ref.zip"
    with zipfile.ZipFile(ref, "w") as zf:
        zf.writestr("model.stl", b"z" * 50000)
    raw = ref.read_bytes()
    ref.unlink()
    midpoint = len(raw) // 2
    (tmp_path / "Pack--001.zip").write_bytes(raw[:midpoint])
    (tmp_path / "Pack--002.zip").write_bytes(raw[midpoint:])

    units = scan_stl_dl(tmp_path)

    assert len(units) == 1
    assert units[0].kind is IntakeKind.MULTIPART_ARCHIVE_GROUP
    assert units[0].multipart.is_complete


def test_stem_grouping_pulls_sidecar_into_model_folder(tmp_path):
    _touch(tmp_path / "this_model.3mf", size=10)
    _touch(tmp_path / "this_model.png", size=5)
    units = scan_stl_dl(tmp_path)
    assert len(units) == 1
    assert units[0].kind is IntakeKind.LOOSE_FILE_GROUP
    assert len(units[0].sources) == 2


def test_stem_grouping_is_case_insensitive(tmp_path):
    # Real case from the stl_dl reference dataset: Part_holder.stl /
    # part_holder.step differ only in case.
    _touch(tmp_path / "Part_holder.stl", size=10)
    _touch(tmp_path / "part_holder.step", size=10)
    units = scan_stl_dl(tmp_path)
    assert len(units) == 1
    assert units[0].kind is IntakeKind.LOOSE_FILE_GROUP
    assert len(units[0].sources) == 2


def test_orphan_with_no_matching_model_stem(tmp_path):
    _touch(tmp_path / "image.png", size=5)
    units = scan_stl_dl(tmp_path)
    assert len(units) == 1
    assert units[0].kind is IntakeKind.ORPHAN


def test_a_download_whose_own_name_is_not_utf8_is_passed_over_and_named(tmp_path, caplog):
    """`T\\xeate.stl` raised out of the unit's id and stopped every
    pre-check and every run. A pre-check renames such a name first
    (planning/download_names.py); one the folder would not let it rename
    reaches the scan, which passes it over and names it."""
    _touch(tmp_path / "Sound.zip", size=10)
    with open(os.path.join(os.fsencode(tmp_path), b"T\xeate.stl"), "wb") as fh:
        fh.write(b"x")

    with caplog.at_level(logging.WARNING, logger="omnichest3d.access"):
        units = scan_stl_dl(tmp_path)

    assert [(u.kind, u.display_name) for u in units] == [(IntakeKind.SINGLE_ARCHIVE, "Sound")]
    assert "left out " in caplog.text
    assert "T\\xeate.stl in the download folder: its name is not UTF-8" in caplog.text


def test_a_renamed_download_carries_what_it_was_called(tmp_path):
    _touch(tmp_path / "TÛte.stl", size=10)
    _touch(tmp_path / "TÛte.png", size=10)

    [unit] = scan_stl_dl(tmp_path, names_read={"TÛte.stl": ("T\\xeate.stl", "850")})

    assert [(f.name, f.read_from, f.code_page) for f in unit.sources] == [
        ("TÛte.png", "", ""),
        ("TÛte.stl", "T\\xeate.stl", "850"),
    ]


def test_folder_archive_duplicate_pair(tmp_path):
    _touch(tmp_path / "Stillwood Forest Rose.zip", size=10)
    (tmp_path / "Stillwood Forest Rose").mkdir()
    _touch(tmp_path / "Stillwood Forest Rose" / "model.stl", size=1)
    units = scan_stl_dl(tmp_path)
    assert len(units) == 1
    assert units[0].kind is IntakeKind.DUPLICATE_PAIR


def test_loose_directory_without_matching_archive(tmp_path):
    (tmp_path / "Some Existing Folder").mkdir()
    units = scan_stl_dl(tmp_path)
    assert len(units) == 1
    assert units[0].kind is IntakeKind.LOOSE_DIRECTORY


def test_loose_directory_total_size_is_real_recursive_sum(tmp_path):
    folder = tmp_path / "Some Existing Folder"
    folder.mkdir()
    _touch(folder / "model.stl", size=100)
    sub = folder / "sub"
    sub.mkdir()
    _touch(sub / "sidecar.png", size=50)

    units = scan_stl_dl(tmp_path)

    assert len(units) == 1
    assert units[0].total_size_bytes == 150


def test_mixed_batch_unit_count(tmp_path):
    _touch(tmp_path / "single.zip", size=10)
    _touch(tmp_path / "Hornboy.part1.rar", size=10)
    _touch(tmp_path / "Hornboy.part2.rar", size=10)
    _touch(tmp_path / "loose_model.stl", size=10)
    _touch(tmp_path / "orphan.pdf", size=10)
    units = scan_stl_dl(tmp_path)
    kinds = {u.kind for u in units}
    assert IntakeKind.SINGLE_ARCHIVE in kinds
    assert IntakeKind.MULTIPART_ARCHIVE_GROUP in kinds
    assert IntakeKind.LOOSE_FILE_GROUP in kinds
    assert IntakeKind.ORPHAN in kinds
    assert len(units) == 4


def test_loose_resin_project_file_anchors_a_group_instead_of_being_an_orphan(tmp_path):
    """.lys/.chitubox are in MODEL_EXTS, so a loose resin project file
    in stl_dl is real content anchoring a LOOSE_FILE_GROUP rather than
    an ORPHAN."""
    _touch(tmp_path / "dragon.lys", size=10)
    units = scan_stl_dl(tmp_path)
    assert len(units) == 1
    assert units[0].kind is IntakeKind.LOOSE_FILE_GROUP
    assert units[0].display_name == "dragon"


def test_a_genuinely_unrecognized_loose_file_is_still_an_orphan(tmp_path):
    _touch(tmp_path / "poster.pdf", size=10)
    units = scan_stl_dl(tmp_path)
    assert len(units) == 1
    assert units[0].kind is IntakeKind.ORPHAN


# --- sidecar cover images (architecture.md, "Pack covers") ---


def test_an_image_beside_an_archive_is_that_units_cover(tmp_path):
    """The most common shape of a download. The image has no MODEL_EXTS
    anchor to join, and must not fall to rule 1 as an ORPHAN."""
    _touch(tmp_path / "Grasshopper+Balance.zip", size=10)
    _touch(tmp_path / "Grasshopper+Balance.jpg", size=5)

    units = scan_stl_dl(tmp_path)

    assert len(units) == 1
    assert units[0].kind is IntakeKind.SINGLE_ARCHIVE
    assert _image(units[0]).name == "Grasshopper+Balance.jpg"


def test_a_paired_image_produces_no_orphan_unit(tmp_path):
    """A paired image is no orphan."""
    _touch(tmp_path / "pack.zip", size=10)
    _touch(tmp_path / "pack.jpg", size=5)

    units = scan_stl_dl(tmp_path)

    assert [u.kind for u in units] == [IntakeKind.SINGLE_ARCHIVE]


def test_an_image_matching_nothing_is_still_an_orphan(tmp_path):
    _touch(tmp_path / "pack.zip", size=10)
    _touch(tmp_path / "unrelated.jpg", size=5)

    units = scan_stl_dl(tmp_path)

    orphans = [u for u in units if u.kind is IntakeKind.ORPHAN]
    assert [u.sources[0].name for u in orphans] == ["unrelated.jpg"]
    assert _image(next(u for u in units if u.kind is IntakeKind.SINGLE_ARCHIVE)) is None


def test_a_non_image_beside_an_archive_is_not_a_cover(tmp_path):
    """Only images are claimed. A same-stem PDF is still an orphan -
    rule 1's job, not this one's."""
    _touch(tmp_path / "pack.zip", size=10)
    _touch(tmp_path / "pack.pdf", size=5)

    units = scan_stl_dl(tmp_path)

    assert _image(next(u for u in units if u.kind is IntakeKind.SINGLE_ARCHIVE)) is None
    assert any(u.kind is IntakeKind.ORPHAN for u in units)


def test_a_multipart_group_takes_the_image_beside_the_set(tmp_path):
    """The image matches the group's BASE name, not any one volume's
    filename - real shape: `… Vol 7.jpg` beside `… Vol 7.part1.rar`."""
    _touch(tmp_path / "Monster Madness Vol 7.part1.rar", size=10)
    _touch(tmp_path / "Monster Madness Vol 7.part2.rar", size=10)
    _touch(tmp_path / "Monster Madness Vol 7.jpg", size=5)

    units = scan_stl_dl(tmp_path)

    assert len(units) == 1
    assert units[0].kind is IntakeKind.MULTIPART_ARCHIVE_GROUP
    assert _image(units[0]).name == "Monster Madness Vol 7.jpg"


def test_a_dashdash_group_pairs_on_the_extension_stripped_name(tmp_path):
    """DASH_DASH_NNN is the one convention whose base_name keeps the
    real archive extension - execution/concat.py needs it - so pairing
    on base_name would compare "Some Pack.zip" against "Some Pack" and
    never match. A synthetic example: in real downloads, two files named
    this way turned out to be two independent zips (see the test above)."""
    payload = b"PK\x03\x04" + b"y" * 40
    (tmp_path / "Some Pack--001.zip").write_bytes(payload)
    (tmp_path / "Some Pack--002.zip").write_bytes(payload)
    _touch(tmp_path / "Some Pack.jpg", size=5)

    units = scan_stl_dl(tmp_path)
    group = next(u for u in units if u.kind is IntakeKind.MULTIPART_ARCHIVE_GROUP)

    assert group.multipart.base_name == "Some Pack.zip"
    assert _image(group).name == "Some Pack.jpg"


def test_a_loose_directory_takes_the_image_beside_it(tmp_path):
    (tmp_path / "Some Pack").mkdir()
    _touch(tmp_path / "Some Pack" / "model.stl", size=10)
    _touch(tmp_path / "Some Pack.jpg", size=5)

    units = scan_stl_dl(tmp_path)

    assert len(units) == 1
    assert units[0].kind is IntakeKind.LOOSE_DIRECTORY
    assert _image(units[0]).name == "Some Pack.jpg"


def test_rule_6s_loose_model_grouping_is_untouched(tmp_path):
    """A loose model file with a same-stem image was ALREADY one unit
    with two sources, and stays one. The image must not be lifted out of
    `sources` into cover_images - dispatch copies every source for this
    kind, and covers.find_cover finds the image once it is in the pack."""
    _touch(tmp_path / "planter.stl", size=10)
    _touch(tmp_path / "planter.jpg", size=5)

    units = scan_stl_dl(tmp_path)

    assert len(units) == 1
    assert units[0].kind is IntakeKind.LOOSE_FILE_GROUP
    assert sorted(s.name for s in units[0].sources) == ["planter.jpg", "planter.stl"]
    assert _image(units[0]) is None


def test_two_images_with_one_stem_both_travel(tmp_path):
    """This used to keep `pack.jpg` and leave `pack.png` an orphan, on a
    first-by-filename tiebreak - so a run copied the loser into the
    shared dated `_orphaned_<date>/` folder and deleted it from stl_dl.
    Both are the archive's now, in filename order, and the order is
    still what makes the FIRST one deterministic rather than what makes
    the second one disappear."""
    _touch(tmp_path / "pack.zip", size=10)
    _touch(tmp_path / "pack.jpg", size=5)
    _touch(tmp_path / "pack.png", size=5)

    units = scan_stl_dl(tmp_path)

    archive = next(u for u in units if u.kind is IntakeKind.SINGLE_ARCHIVE)
    assert [s.file.name for s in archive.cover_images] == ["pack.jpg", "pack.png"]
    assert [u for u in units if u.kind is IntakeKind.ORPHAN] == []


def test_a_cover_does_not_change_a_units_identity(tmp_path, monkeypatch):
    """unit_id hashes the sorted source NAMES and hash_source
    concatenates the source BYTES - so a unit must be the same unit
    whether or not an image happens to be sitting beside it. This is why
    the cover is its own field rather than an extra source."""
    _touch(tmp_path / "pack.zip", size=10)
    without = scan_stl_dl(tmp_path)[0]
    _touch(tmp_path / "pack.jpg", size=5)
    with_cover = next(u for u in scan_stl_dl(tmp_path) if u.kind is IntakeKind.SINGLE_ARCHIVE)

    assert _image(with_cover) is not None
    assert with_cover.unit_id == without.unit_id
    assert with_cover.total_size_bytes == without.total_size_bytes


def test_a_loose_authoring_file_anchors_a_group_instead_of_being_an_orphan(tmp_path):
    """Rule 6's anchor test reads MODEL_EXTS, so a loose file of an
    authoring format in stl_dl is content that forms a pack rather than
    an orphan."""
    _touch(tmp_path / "dragon.blend", size=10)
    units = scan_stl_dl(tmp_path)
    assert len(units) == 1
    assert units[0].kind is IntakeKind.LOOSE_FILE_GROUP
    assert units[0].display_name == "dragon"


def test_a_spanned_zip_set_is_one_unit_and_not_a_pile_of_orphans(tmp_path):
    """The defect this convention was added for. `All_Undead_Army_75mm.z01`
    and `.z02` on the library share were classified `unrecognized_format`
    and would have been dumped in `_orphaned_` - 4 GB of models that never
    reached an extractor at all, because discovery did not know the
    convention rather than because anything was wrong with the files."""
    _touch(tmp_path / "Undead Army.z01", size=1000)
    _touch(tmp_path / "Undead Army.z02", size=1000)
    _touch(tmp_path / "Undead Army.zip", size=200)

    units = scan_stl_dl(tmp_path)

    assert len(units) == 1
    assert units[0].kind is IntakeKind.MULTIPART_ARCHIVE_GROUP
    assert units[0].display_name == "Undead Army"
    assert units[0].multipart.is_complete
    assert [s.name for s in units[0].sources] == ["Undead Army.zip", "Undead Army.z01", "Undead Army.z02"]


def test_an_ordinary_zip_is_not_swallowed_as_somebody_elses_final_volume(tmp_path):
    _touch(tmp_path / "Undead Army.z01", size=1000)
    _touch(tmp_path / "Undead Army.z02", size=1000)
    _touch(tmp_path / "A Different Pack.zip", size=200)

    kinds = {u.display_name: u.kind for u in scan_stl_dl(tmp_path)}

    assert kinds["A Different Pack"] is IntakeKind.SINGLE_ARCHIVE
    assert kinds["Undead Army"] is IntakeKind.MULTIPART_ARCHIVE_GROUP


def test_a_7z_volume_set_pairs_with_the_image_beside_it(tmp_path):
    """A `.7z.001` set's base name keeps the archive extension the way
    DASH_DASH_NNN's does, but inherits it from the filename instead of
    having it appended - so the display name is `… Dragon_2.7z` and the
    image beside it is `… Dragon_2.jpg`. Such a unit must not lose its
    cover."""
    _touch(tmp_path / "Emperor's Legacy - Dragon_2.7z.001", size=10)
    _touch(tmp_path / "Emperor's Legacy - Dragon_2.7z.002", size=10)
    _touch(tmp_path / "Emperor's Legacy - Dragon_2.jpg", size=5)

    units = scan_stl_dl(tmp_path)

    assert len(units) == 1
    group = units[0]
    assert group.kind is IntakeKind.MULTIPART_ARCHIVE_GROUP
    assert _image(group).name == "Emperor's Legacy - Dragon_2.jpg"
    assert _image_normalised(group) is True


def test_the_underscore_7z_shape_pairs_too(tmp_path):
    """one batch's third case, and the reason the fix cannot be "strip a
    trailing `.7z`": this vendor used no dot at all. The base name ends
    `_7z` and the image ends `_`, so the two only meet once both have
    been through the naming chain - rule 10 removes the format word and
    rule 2 turns the underscores into spaces."""
    _touch(tmp_path / "Topaz_Dragon_2_7z.001", size=10)
    _touch(tmp_path / "Topaz_Dragon_2_7z.002", size=10)
    _touch(tmp_path / "Topaz_Dragon_2_.jpg", size=5)

    units = scan_stl_dl(tmp_path)

    assert len(units) == 1
    assert _image(units[0]).name == "Topaz_Dragon_2_.jpg"
    assert _image_normalised(units[0]) is True


def test_an_exact_stem_match_never_reports_a_normalised_one(tmp_path):
    """The flag has to separate a fact from an inference, so the
    ordinary case must stay unflagged - the pre-check prints the
    difference and an operator reads it to decide whether to trust a
    pairing."""
    _touch(tmp_path / "couch_clamp.zip", size=10)
    _touch(tmp_path / "couch_clamp.jpg", size=5)

    units = scan_stl_dl(tmp_path)

    assert _image(units[0]).name == "couch_clamp.jpg"
    assert _image_normalised(units[0]) is False


def test_two_images_normalising_onto_one_unit_both_join_it(tmp_path):
    """The uniqueness gate is about the UNIT, not the file count.

    `Dragon_2.jpg` and `Dragon+2.png` both reduce to "dragon 2" and so
    does the only archive here, so there is no question of which pack
    they belong to - only, previously, of which of them was THE cover.
    That question is gone: the unit takes both and execution/covers.py
    picks between them once the pack exists. Refusing both, which is
    what the gate used to do, left two real pictures to be swept into
    the orphan bag and deleted."""
    _touch(tmp_path / "Dragon_2.7z.001", size=10)
    _touch(tmp_path / "Dragon_2.7z.002", size=10)
    _touch(tmp_path / "Dragon_2.jpg", size=5)
    _touch(tmp_path / "Dragon+2.png", size=5)

    units = scan_stl_dl(tmp_path)
    group = next(u for u in units if u.kind is IntakeKind.MULTIPART_ARCHIVE_GROUP)

    assert [s.file.name for s in group.cover_images] == ["Dragon+2.png", "Dragon_2.jpg"]
    assert all(s.normalised for s in group.cover_images)
    assert [u for u in units if u.kind is IntakeKind.ORPHAN] == []


def test_two_units_normalising_alike_claim_nothing(tmp_path):
    """The uniqueness gate from the other side: one image, two units
    whose names reduce to the same key. Handing it to either is a coin
    flip, and the one it lands on gets a cover belonging to the other
    half of the time."""
    _touch(tmp_path / "Dragon_2.7z.001", size=10)
    _touch(tmp_path / "Dragon_2.7z.002", size=10)
    _touch(tmp_path / "Dragon+2.rar.001", size=10)
    _touch(tmp_path / "Dragon+2.rar.002", size=10)
    _touch(tmp_path / "Dragon 2.jpg", size=5)

    units = scan_stl_dl(tmp_path)
    groups = [u for u in units if u.kind is IntakeKind.MULTIPART_ARCHIVE_GROUP]

    assert len(groups) == 2
    assert all(_image(g) is None for g in groups)
    assert [u.display_name for u in units if u.kind is IntakeKind.ORPHAN] == ["Dragon 2.jpg"]


def test_the_second_pass_cannot_steal_an_exactly_matched_image(tmp_path):
    """`Some Pack.zip` takes `Some Pack.jpg` exactly. `Some+Pack.7z.001`
    normalises to the same key, but the image is already spent - a
    second pass that reconsidered claimed images would move a cover off
    the unit whose name it actually matches."""
    _touch(tmp_path / "Some Pack.zip", size=10)
    _touch(tmp_path / "Some Pack.jpg", size=5)
    _touch(tmp_path / "Some+Pack.7z.001", size=10)
    _touch(tmp_path / "Some+Pack.7z.002", size=10)

    units = scan_stl_dl(tmp_path)
    single = next(u for u in units if u.kind is IntakeKind.SINGLE_ARCHIVE)
    group = next(u for u in units if u.kind is IntakeKind.MULTIPART_ARCHIVE_GROUP)

    assert _image(single).name == "Some Pack.jpg"
    assert _image_normalised(single) is False
    assert _image(group) is None


def test_a_video_beside_an_archive_is_claimed_like_an_image(tmp_path):
    """A unit can arrive with an .mp4 rather than a .jpg, and its zip
    hold no image at all - so without this the video is binned and the
    pack has no picture of any kind."""
    _touch(tmp_path / "Triceratops_f85c8126fe.zip", size=10)
    _touch(tmp_path / "Triceratops_f85c8126fe.mp4", size=5)

    units = scan_stl_dl(tmp_path)

    assert len(units) == 1
    assert units[0].kind is IntakeKind.SINGLE_ARCHIVE
    assert _video(units[0]).name == "Triceratops_f85c8126fe.mp4"
    assert _image(units[0]) is None


def test_a_unit_carries_both_sidecars_when_it_has_both(tmp_path):
    """The cover CHOICE prefers the video, but that preference is a
    default that an admin can reverse - and a preference is only
    reversible while the thing it falls back to is still on disk.
    Carrying only the winner would make the setting undoable without
    re-downloading."""
    _touch(tmp_path / "Pack.zip", size=10)
    _touch(tmp_path / "Pack.jpg", size=5)
    _touch(tmp_path / "Pack.mp4", size=5)

    units = scan_stl_dl(tmp_path)

    assert len(units) == 1
    assert _image(units[0]).name == "Pack.jpg"
    assert _video(units[0]).name == "Pack.mp4"
    assert [u for u in units if u.kind is IntakeKind.ORPHAN] == []


def test_a_video_pairs_through_the_naming_chain_too(tmp_path):
    _touch(tmp_path / "Topaz_Dragon_2_7z.001", size=10)
    _touch(tmp_path / "Topaz_Dragon_2_7z.002", size=10)
    _touch(tmp_path / "Topaz_Dragon_2_.mp4", size=5)

    units = scan_stl_dl(tmp_path)

    assert _video(units[0]).name == "Topaz_Dragon_2_.mp4"
    assert _video_normalised(units[0]) is True


def test_a_video_matching_no_unit_is_still_an_orphan(tmp_path):
    _touch(tmp_path / "Pack.zip", size=10)
    _touch(tmp_path / "somebody elses clip.mp4", size=5)

    units = scan_stl_dl(tmp_path)

    assert _video(next(u for u in units if u.kind is IntakeKind.SINGLE_ARCHIVE)) is None
    assert [u.display_name for u in units if u.kind is IntakeKind.ORPHAN] == ["somebody elses clip.mp4"]


# --- what a sidecar IS, read from its bytes ---
#
# _touch writes b"x" * size, which matches no signature at all - so
# every fixture above exercises the EXTENSION FALLBACK, which is the
# behaviour those tests were written for and still assert. The three
# below write real leading bytes, which is the only way to reach the
# sniff.

#: The head of a real file: an MP4 whose filename says `.gif`. `ftyp`
#: sits at byte 4, behind the length word.
_REAL_MP4_HEAD = b"\x00\x00\x00\x20ftypisom\x00\x00\x02\x00isomiso2avc1mp41"


def test_a_gif_that_is_really_an_mp4_is_treated_as_a_clip(tmp_path):
    """The real case, from the live download folder: one vendor serves an
    animated preview as an MP4 named `.gif`. Pillow cannot open it, so as
    an "image" it produced no picture anywhere - 404 in the pre-check,
    and a pack with no cover at all after a run."""
    _touch(tmp_path / "Pack.zip", size=10)
    (tmp_path / "Pack.gif").write_bytes(_REAL_MP4_HEAD + b"\x00" * 64)

    units = scan_stl_dl(tmp_path)

    assert [s.file.name for s in units[0].cover_videos] == ["Pack.gif"]
    assert units[0].cover_images == ()


def test_a_jpg_that_is_really_an_mp4_is_treated_as_a_clip(tmp_path):
    """A `.jpg` can be an MP4 too (these are the leading bytes of a real
    one). Every picture beside an archive is read, not only a `.gif`."""
    _touch(tmp_path / "ToothBrink+Dispenser.zip", size=10)
    (tmp_path / "ToothBrink+Dispenser.jpg").write_bytes(_REAL_MP4_HEAD + b"\x00" * 64)

    units = scan_stl_dl(tmp_path)

    assert [s.file.name for s in units[0].cover_videos] == ["ToothBrink+Dispenser.jpg"]
    assert units[0].cover_images == ()


def test_a_png_that_is_really_a_jpeg_is_still_a_picture(tmp_path):
    """Read, but a picture under the wrong picture extension is still a
    picture: only image against clip changes which list it is in."""
    _touch(tmp_path / "Pack.zip", size=10)
    (tmp_path / "Pack.png").write_bytes(b"\xff\xd8\xff\xe0" + b"\x00" * 64)

    units = scan_stl_dl(tmp_path)

    assert [s.file.name for s in units[0].cover_images] == ["Pack.png"]


def test_a_real_gif_is_still_an_image(tmp_path):
    """The other half, and the reason the sniff overrules a name only on
    positive evidence: a genuine GIF keeps every bit of its old
    behaviour."""
    _touch(tmp_path / "Pack.zip", size=10)
    (tmp_path / "Pack.gif").write_bytes(b"GIF89a" + b"\x00" * 64)

    units = scan_stl_dl(tmp_path)

    assert [s.file.name for s in units[0].cover_images] == ["Pack.gif"]
    assert units[0].cover_videos == ()


def test_a_sidecar_whose_bytes_say_nothing_falls_back_to_its_extension(tmp_path):
    """A sniff can only ever overrule a name with positive evidence. No
    evidence - bytes matching nothing known, or a file that will not open
    at all - leaves the extension in charge, which is what every other
    test in this file relies on.

    Only the no-signature half is exercised here: this suite runs as
    root on the dev box, where a chmod 000 file is still readable, so a
    test written round permissions would assert nothing. The unreadable
    half is `file_kind.sniff`'s own contract - it catches OSError and
    returns None - and `tests/unit/test_file_kind.py` covers it there."""
    _touch(tmp_path / "Pack.zip", size=10)
    (tmp_path / "Pack.gif").write_bytes(b"not a format anybody knows")

    units = scan_stl_dl(tmp_path)

    assert [s.file.name for s in units[0].cover_images] == ["Pack.gif"]
    assert units[0].cover_videos == ()


def test_an_image_and_a_clip_on_one_stem_both_travel(tmp_path):
    """An archive in miniature: a `.jpg` and a `.gif`-named MP4 beside
    one zip. Both belong to it, one in each list, and neither is an
    orphan."""
    _touch(tmp_path / "Pack.zip", size=10)
    _touch(tmp_path / "Pack.jpg", size=5)
    (tmp_path / "Pack.gif").write_bytes(_REAL_MP4_HEAD + b"\x00" * 64)

    units = scan_stl_dl(tmp_path)

    assert len(units) == 1
    assert [s.file.name for s in units[0].cover_images] == ["Pack.jpg"]
    assert [s.file.name for s in units[0].cover_videos] == ["Pack.gif"]


def test_a_gif_is_an_image_and_not_a_video(tmp_path):
    """`gif` is in COVER_IMAGE_EXTS and deliberately not in
    VIDEO_SIDECAR_EXTS: Pillow reads it, an <img> already animates it,
    and routing it through a video decoder would be work with nothing at
    the end of it. It also means no file can be claimed twice."""
    _touch(tmp_path / "Pack.zip", size=10)
    _touch(tmp_path / "Pack.gif", size=5)

    units = scan_stl_dl(tmp_path)

    assert _image(units[0]).name == "Pack.gif"
    assert _video(units[0]) is None


def test_an_upload_id_does_not_stop_a_sidecar_pairing(tmp_path):
    """Naming rule 13 strips the id from the pack NAME, and the pairing
    runs the same chain over both sides - so an archive and its sidecar
    still meet, whether they carry the id or not."""
    _touch(tmp_path / "Triceratops_f85c8126fe.zip", size=10)
    _touch(tmp_path / "Triceratops_f85c8126fe.mp4", size=5)

    units = scan_stl_dl(tmp_path)

    assert len(units) == 1
    assert _video(units[0]).name == "Triceratops_f85c8126fe.mp4"
    # Exact stems, so the first pass took it - the id never came into it.
    assert _video_normalised(units[0]) is False


def test_two_products_sharing_a_name_but_not_an_id_stay_separate(tmp_path):
    """The one real hazard of stripping an id: two of a vendor's
    products whose names differ only by it would now want the same
    folder. They stay two UNITS here - the id is part of the filename
    and the filename is what groups files - and the folder collision is
    reported as DESTINATION_COLLISION_STL_OUT rather than silently
    merging them. Measured before shipping: zero such pairs exist across
    the 12,009 real pack names in both libraries."""
    _touch(tmp_path / "Dragon_aaaaaaaaaa.zip", size=10)
    _touch(tmp_path / "Dragon_bbbbbbbbbb.zip", size=10)

    units = scan_stl_dl(tmp_path)

    assert sorted(u.display_name for u in units) == ["Dragon_aaaaaaaaaa", "Dragon_bbbbbbbbbb"]


def test_underscore_separated_rar_volumes_are_grouped_by_their_headers(tmp_path, make_rar_volume):
    # Real bug found in stl_dl:
    # `Copper_Lantern's_Lodge_..._+_stats_part1.rar` (exactly 3.000 GiB)
    # and its `_part2.rar` use an underscore where PART_N_RAR wants a
    # dot, so both fell through as independent SINGLE_ARCHIVE units.
    # Extracting either alone builds a pack out of a fraction of the
    # archive and then deletes both sources.
    make_rar_volume(tmp_path / "Pack_part1.rar", volume_number=1)
    make_rar_volume(tmp_path / "Pack_part2.rar", volume_number=2)

    units = scan_stl_dl(tmp_path)

    assert len(units) == 1
    assert units[0].kind is IntakeKind.MULTIPART_ARCHIVE_GROUP
    assert units[0].display_name == "Pack"
    assert units[0].multipart.header_confirmed is True
    assert units[0].multipart.is_complete
    # An ordinary PART_N_RAR group, because that is what it is: unrar
    # finds the next volume by incrementing the name's trailing digits,
    # so dispatch/freespace/completeness need no new branch.
    assert units[0].multipart.convention is ArchiveConvention.PART_N_RAR


def test_part_named_files_that_are_not_volumes_stay_two_single_archives(tmp_path, make_rar_volume):
    # The safety property, and the whole reason the header is asked
    # first: on names alone these two are indistinguishable from the
    # case above. Two ordinary archives whose titles merely end that way
    # must not be welded into a set that does not exist - the mistake
    # DASH_DASH_NNN made for real, in the other direction.
    make_rar_volume(tmp_path / "Pack_part1.rar")
    make_rar_volume(tmp_path / "Pack_part2.rar")

    units = scan_stl_dl(tmp_path)

    assert len(units) == 2
    assert all(u.kind is IntakeKind.SINGLE_ARCHIVE for u in units)


def test_a_header_disagreeing_with_the_name_blocks_the_group(tmp_path, make_rar_volume):
    # The name says part 2, the archive says volume 3. One of them is
    # wrong about a multi-gigabyte file, and neither is worth guessing
    # between - so nothing is grouped and the operator is left the two
    # files to look at.
    make_rar_volume(tmp_path / "Pack_part1.rar", volume_number=1)
    make_rar_volume(tmp_path / "Pack_part2.rar", volume_number=3)

    units = scan_stl_dl(tmp_path)

    assert len(units) == 2
    assert all(u.kind is IntakeKind.SINGLE_ARCHIVE for u in units)


def test_one_header_confirmed_volume_alone_is_not_a_group_of_one(tmp_path, make_rar_volume):
    # A group of one would report itself complete and be extracted. The
    # unit stays single so planning/dryrun.py can raise
    # UNGROUPED_RAR_VOLUME against it.
    make_rar_volume(tmp_path / "Pack_part2.rar", volume_number=2)

    units = scan_stl_dl(tmp_path)

    assert len(units) == 1
    assert units[0].kind is IntakeKind.SINGLE_ARCHIVE


def test_a_cover_named_after_one_volume_still_reaches_the_group(tmp_path, make_rar_volume):
    # Real, and a regression the grouping itself would have caused: the
    # image beside this set is `..._part1.jpg`, named after the volume
    # rather than the pack. Once the two volumes become one unit called
    # `Pack`, an exact-stem pairing no longer matches and the naming
    # chain does not strip a trailing `part1` either - so the cover
    # would have been binned as an orphan by the very fix that grouped
    # its archives.
    make_rar_volume(tmp_path / "Pack_part1.rar", volume_number=1)
    make_rar_volume(tmp_path / "Pack_part2.rar", volume_number=2)
    _touch(tmp_path / "Pack_part1.jpg", size=10)

    units = scan_stl_dl(tmp_path)

    assert len(units) == 1
    assert _image(units[0]).name == "Pack_part1.jpg"
    # An exact match on two filenames, not an inference through the
    # naming chain - the pre-check says which, so this matters.
    assert _image_normalised(units[0]) is False


def test_a_cover_named_after_the_pack_still_wins_over_a_volume_named_one(tmp_path, make_rar_volume):
    make_rar_volume(tmp_path / "Pack_part1.rar", volume_number=1)
    make_rar_volume(tmp_path / "Pack_part2.rar", volume_number=2)
    _touch(tmp_path / "Pack.jpg", size=10)
    _touch(tmp_path / "Pack_part1.jpg", size=10)

    units = scan_stl_dl(tmp_path)

    group = next(u for u in units if u.kind is IntakeKind.MULTIPART_ARCHIVE_GROUP)
    assert _image(group).name == "Pack.jpg"


# --- a unit's name plus a short tag ---


def test_a_picture_named_after_a_volume_plus_a_letter_joins_its_set(tmp_path):
    """A second picture named by adding a letter to the first's name:
    `…part1a` is neither the set's name nor a volume's, and must not be
    an orphan."""
    base = "League Miniatures October 2025"
    for n in (1, 2, 3):
        _touch(tmp_path / f"{base}.part{n}.rar", size=10)
    _touch(tmp_path / f"{base}.part1.jpg", size=5)
    _touch(tmp_path / f"{base}.part1a.jpg", size=5)

    units = scan_stl_dl(tmp_path)

    (group,) = units
    assert group.kind is IntakeKind.MULTIPART_ARCHIVE_GROUP
    assert [(s.file.name, s.tagged) for s in group.cover_images] == [
        (f"{base}.part1.jpg", False),
        (f"{base}.part1a.jpg", True),
    ]


def test_every_short_tag_joins_and_a_word_does_not(tmp_path):
    """A letter, up to three digits, or `(n)`, after at most one space,
    `_`, `-` or `.`. A word after the name could as well be another
    pack's picture, so it stays for the operator to place."""
    _touch(tmp_path / "Ostrand_Tower.zip", size=10)
    joins = ["Ostrand_Tower_2.jpg", "Ostrand_Tower (2).jpg", "Ostrand_Tower b.png", "Ostrand_Towerc.jpg",
             "Ostrand_Tower-003.webp"]
    stays = ["Ostrand_Tower - Rear.jpg", "Ostrand_Tower Painted.jpg", "Ostrand_Tower_1234.jpg"]
    for name in joins + stays:
        _touch(tmp_path / name, size=5)

    units = scan_stl_dl(tmp_path)

    tower = next(u for u in units if u.kind is IntakeKind.SINGLE_ARCHIVE)
    assert sorted(s.file.name for s in tower.cover_images) == sorted(joins)
    # `(2)` never needed this pass: the naming chain strips a browser's
    # duplicate marker, so the normalised pass places it first.
    how = {
        s.file.name: "tagged" if s.tagged else "normalised" if s.normalised else "exact"
        for s in tower.cover_images
    }
    assert how.pop("Ostrand_Tower (2).jpg") == "normalised"
    assert set(how.values()) == {"tagged"}
    assert sorted(u.display_name for u in units if u.kind is IntakeKind.ORPHAN) == sorted(stays)


def test_a_tag_two_units_fit_claims_nothing(tmp_path):
    """`Knight 12` is `Knight` plus `12` and `Knight 1` plus `2`. Two
    answers to an inference is none."""
    _touch(tmp_path / "Knight.zip", size=10)
    _touch(tmp_path / "Knight 1.zip", size=10)
    _touch(tmp_path / "Knight 12.jpg", size=5)

    units = scan_stl_dl(tmp_path)

    assert all(not u.cover_images for u in units if u.kind is IntakeKind.SINGLE_ARCHIVE)
    assert [u.display_name for u in units if u.kind is IntakeKind.ORPHAN] == ["Knight 12.jpg"]


def test_a_set_s_name_and_its_volume_s_both_fitting_is_one_answer(tmp_path):
    """`Knight.part1b` is the set's name plus nothing short, and volume
    one's plus `b` - both the same unit, so it joins."""
    _touch(tmp_path / "Knight.part1.rar", size=10)
    _touch(tmp_path / "Knight.part2.rar", size=10)
    _touch(tmp_path / "Knight.part1b.png", size=5)
    _touch(tmp_path / "Knight_2.png", size=5)

    (group,) = scan_stl_dl(tmp_path)

    assert sorted(s.file.name for s in group.cover_images) == ["Knight.part1b.png", "Knight_2.png"]


def test_a_picture_named_after_a_loose_model_stays_with_that_model(tmp_path):
    """`Dragon 2.jpg` beside `Dragon 2.stl` is that model's picture -
    rule 6 groups them into a pack of their own - not a second picture
    of `Dragon.zip`."""
    _touch(tmp_path / "Dragon.zip", size=10)
    _touch(tmp_path / "Dragon 2.stl", size=84)
    _touch(tmp_path / "Dragon 2.jpg", size=5)

    units = scan_stl_dl(tmp_path)

    dragon = next(u for u in units if u.kind is IntakeKind.SINGLE_ARCHIVE)
    loose = next(u for u in units if u.kind is IntakeKind.LOOSE_FILE_GROUP)
    assert dragon.cover_images == ()
    assert sorted(f.name for f in loose.sources) == ["Dragon 2.jpg", "Dragon 2.stl"]


def test_a_picture_placed_by_hand_is_not_taken_by_an_inference(tmp_path):
    """An admin has already put `…part1a.jpg` in a pack set with its
    archive. Taking it would leave that set one archive and nothing to
    join it - held. An admin's placement outranks the tool's reading of
    two filenames."""
    from omnichest3d.discovery.models import unit_id_of

    _touch(tmp_path / "League.part1.rar", size=10)
    _touch(tmp_path / "League.part2.rar", size=10)
    _touch(tmp_path / "League.part1a.jpg", size=5)
    placed = next(u for u in scan_stl_dl(tmp_path) if u.kind is IntakeKind.MULTIPART_ARCHIVE_GROUP)
    assert placed.cover_images  # unplaced, the tag pass takes it
    picture = placed.cover_images[0].file

    units = scan_stl_dl(tmp_path, hand_placed=frozenset({unit_id_of((picture,))}))

    group = next(u for u in units if u.kind is IntakeKind.MULTIPART_ARCHIVE_GROUP)
    assert group.cover_images == ()
    assert [u.display_name for u in units if u.kind is IntakeKind.ORPHAN] == ["League.part1a.jpg"]


def test_a_download_with_no_extension_is_classified_by_its_first_bytes(tmp_path):
    """`Belfort_v1`, a zip whose name lost its extension, and its
    picture were two orphans, binned and deleted from stl_dl. A name
    without a dot is named by its content now, as the library's Files
    without an extension page names one - and nothing is renamed in
    stl_dl."""
    import struct

    buffer = tmp_path / "Belfort_v1"
    with zipfile.ZipFile(buffer, "w") as zf:
        zf.writestr("a.stl", b"solid a\nendsolid a\n")
    (tmp_path / "Belfort_v1.jpg").write_bytes(b"\xff\xd8\xff\xe0" + b"\0" * 60)
    (tmp_path / "Muffler").write_bytes(b"solid Muffler".ljust(80, b" ") + struct.pack("<I", 1) + b"\0" * 50)
    (tmp_path / "LICENSE").write_bytes(b"MIT License\n")

    units = {u.display_name: u for u in scan_stl_dl(tmp_path)}

    belfort = units["Belfort_v1"]
    assert belfort.kind is IntakeKind.SINGLE_ARCHIVE and _image(belfort).name == "Belfort_v1.jpg"
    assert (belfort.sources[0].ext, belfort.sources[0].named_by) == ("zip", "a zip archive")
    assert units["Muffler"].kind is IntakeKind.LOOSE_FILE_GROUP
    assert units["Muffler"].sources[0].ext == "stl"
    # Text names no single format: it stays what it was.
    assert units["LICENSE"].kind is IntakeKind.ORPHAN and units["LICENSE"].sources[0].named_by == ""
    assert sorted(p.name for p in tmp_path.iterdir()) == ["Belfort_v1", "Belfort_v1.jpg", "LICENSE", "Muffler"]


# What a file manager leaves in the folder it shows: the Import page
# opens the download folder on the admin's own computer, and a Mac's
# Finder left two files there at the first try.
_FORK = b"\x00\x05\x16\x07\x00\x02\x00\x00"
_FINDER_STATE = b"\x00\x00\x00\x01Bud1\x00\x00"
_THUMBS = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"


def test_what_a_file_manager_left_is_passed_over_and_kept(tmp_path):
    left = {
        ".DS_Store": _FINDER_STATE,
        "._.DS_Store": _FORK,
        "._couch_clamp.zip": _FORK,
        "Thumbs.db": _THUMBS,
        "desktop.ini": b"[.ShellClassInfo]\r\n",
    }
    for name, content in left.items():
        (tmp_path / name).write_bytes(content)
    _touch(tmp_path / "couch_clamp.zip", size=10)

    units = scan_stl_dl(tmp_path)

    assert [(u.kind, u.display_name) for u in units] == [(IntakeKind.SINGLE_ARCHIVE, "couch_clamp")]
    assert all((tmp_path / name).exists() for name in left)


def test_a_download_only_named_like_such_a_file_is_still_listed(tmp_path):
    """The name says what to look at; the content decides."""
    for name in (".DS_Store", "._couch_clamp.stl", "Thumbs.db"):
        (tmp_path / name).write_bytes(b"solid something else")

    assert {s.name for u in scan_stl_dl(tmp_path) for s in u.sources} == {
        ".DS_Store",
        "._couch_clamp.stl",
        "Thumbs.db",
    }


def test_an_icloud_placeholder_is_listed(tmp_path):
    """It stands for a file that never arrived, which is worth seeing."""
    import plistlib

    (tmp_path / ".couch_clamp.zip.icloud").write_bytes(
        plistlib.dumps({"NSURLNameKey": "couch_clamp.zip"}, fmt=plistlib.FMT_BINARY)
    )

    assert [s.name for u in scan_stl_dl(tmp_path) for s in u.sources] == [".couch_clamp.zip.icloud"]
