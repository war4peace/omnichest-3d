from omnichest3d.discovery.models import ArchiveConvention, SourceFile
from omnichest3d.discovery.multipart import (
    build_multipart_group,
    classify_loose_rar_part,
    classify_multipart_candidate,
    group_and_verify,
    multipart_display_name,
)


def _sf(name: str, size: int = 100) -> SourceFile:
    return SourceFile(name=name, path=None, size_bytes=size, ext=name.rsplit(".", 1)[-1].lower())


def test_complete_part_n_rar_group():
    files = [_sf("Hornboy.part1.rar"), _sf("Hornboy.part2.rar")]
    groups, consumed = group_and_verify(files)
    assert len(groups) == 1
    ((conv, base), group), = groups.items()
    assert conv is ArchiveConvention.PART_N_RAR
    assert base == "Hornboy"
    assert group.is_complete
    assert group.part_numbers == (1, 2)
    assert consumed == {"Hornboy.part1.rar", "Hornboy.part2.rar"}


def test_incomplete_group_lone_high_numbered_part_is_not_complete():
    # Real case from the stl_dl reference dataset: only part09 present,
    # parts 1-8 missing. A naive "contiguous with itself" check would
    # wrongly call this complete.
    files = [_sf("WARDEN - LORELAS VS TROLL DIORAMA.part09.rar")]
    groups, consumed = group_and_verify(files)
    assert len(groups) == 1
    ((_conv, _base), group), = groups.items()
    assert not group.is_complete
    assert group.missing_numbers == (1, 2, 3, 4, 5, 6, 7, 8)


def test_dashdash_convention():
    files = [_sf("Derek Dalen--001.zip"), _sf("Derek Dalen--002.zip")]
    groups, consumed = group_and_verify(files)
    ((conv, base), group), = groups.items()
    assert conv is ArchiveConvention.DASH_DASH_NNN
    # base_name keeps its real extension on purpose - execution/concat.py
    # concatenates parts into a scratch file under this exact name, and
    # the extractor needs a real extension to recognize the format.
    assert base == "Derek Dalen.zip"
    assert group.is_complete


def test_dashdash_display_name_strips_extension():
    # Regression test for a real bug: base_name (which concat.py needs
    # WITH the extension) was also being used directly as the unit's
    # user-facing display_name, so "Derek Dalen--001.zip"/"--002.zip"
    # showed up in reports as "Derek Dalen.zip" instead of "Derek Dalen".
    files = [_sf("Derek Dalen--001.zip"), _sf("Derek Dalen--002.zip")]
    groups, _consumed = group_and_verify(files)
    (conv, base), group = next(iter(groups.items()))
    assert multipart_display_name(base, conv, group) == "Derek Dalen"


def test_display_name_is_a_no_op_for_other_conventions():
    files = [_sf("Hornboy.part1.rar"), _sf("Hornboy.part2.rar")]
    groups, _consumed = group_and_verify(files)
    (conv, base), group = next(iter(groups.items()))
    assert multipart_display_name(base, conv, group) == base == "Hornboy"


def test_display_name_does_not_mangle_a_title_with_a_literal_version_dot():
    # A generic "strip after the last dot" heuristic would wrongly eat
    # the ".2" here - multipart_display_name only strips a real,
    # known SourceFile.ext for DASH_DASH_NNN, never a generic suffix.
    files = [_sf("Overland v1.0.2--001.zip"), _sf("Overland v1.0.2--002.zip")]
    groups, _consumed = group_and_verify(files)
    (conv, base), group = next(iter(groups.items()))
    assert multipart_display_name(base, conv, group) == "Overland v1.0.2"


def test_seven_z_native_convention():
    files = [_sf("BigPack.001"), _sf("BigPack.002"), _sf("BigPack.003")]
    groups, consumed = group_and_verify(files)
    ((conv, base), group), = groups.items()
    assert conv is ArchiveConvention.SEVEN_Z_NATIVE
    assert base == "BigPack"
    assert group.is_complete


def test_classic_rnn_absorbs_base_rar():
    files = [_sf("Old Pack.rar"), _sf("Old Pack.r00"), _sf("Old Pack.r01")]
    groups, consumed = group_and_verify(files)
    ((conv, base), group), = groups.items()
    assert conv is ArchiveConvention.CLASSIC_RNN
    assert base == "Old Pack"
    assert group.part_numbers == (-1, 0, 1)
    assert group.is_complete
    assert consumed == {"Old Pack.rar", "Old Pack.r00", "Old Pack.r01"}


def test_classic_rnn_missing_base_is_incomplete():
    files = [_sf("Old Pack.r00"), _sf("Old Pack.r01")]
    groups, consumed = group_and_verify(files)
    ((_conv, _base), group), = groups.items()
    assert not group.is_complete
    assert group.missing_numbers == (-1,)


def test_unpadded_and_zero_padded_part_numbers_both_supported():
    files = [_sf("Set A.part1.rar"), _sf("Set A.part2.rar"), _sf("Set B.part09.rar")]
    groups, consumed = group_and_verify(files)
    assert len(groups) == 2


def test_non_multipart_file_is_not_grouped():
    files = [_sf("standalone.zip")]
    groups, consumed = group_and_verify(files)
    assert groups == {}
    assert consumed == set()


# --- PKZIP spanned volumes: name.z01, name.z02, ... name.zip ---


def test_split_zip_absorbs_its_final_zip_volume():
    """PKZIP writes the LAST volume of a spanned set as `.zip` - it is the
    one carrying the central directory - so the sentinel sorts it FIRST,
    which is the volume 7-Zip is documented to be opened at."""
    files = [_sf("Undead Army.z01"), _sf("Undead Army.z02"), _sf("Undead Army.zip")]

    groups, consumed = group_and_verify(files)

    ((conv, base), group), = groups.items()
    assert conv is ArchiveConvention.SPLIT_ZIP
    assert base == "Undead Army"
    assert group.is_complete
    assert [p.name for p in group.parts] == ["Undead Army.zip", "Undead Army.z01", "Undead Army.z02"]
    assert consumed == {"Undead Army.z01", "Undead Army.z02", "Undead Army.zip"}


def test_a_spanned_set_missing_only_its_zip_is_incomplete_but_still_extractable():
    """The real case: `All_Undead_Army_75mm.z01`/`.z02` on the library
    share, whose `.zip` was deleted years ago. `7z x` on the `.z01`
    recovers 201 of 201 files - so this is incomplete AND worth running,
    which no other convention here can say."""
    groups, _ = group_and_verify([_sf("All_Undead_Army_75mm.z01"), _sf("All_Undead_Army_75mm.z02")])

    (group,) = groups.values()
    assert not group.is_complete
    assert group.missing_numbers == (0,)
    assert group.only_the_final_volume_is_missing
    assert group.parts[0].name == "All_Undead_Army_75mm.z01"


def test_a_spanned_set_with_a_hole_in_the_middle_is_not_that():
    """Everything after the hole is genuinely unreadable, rather than
    just the tail, so this stays needs-attention."""
    groups, _ = group_and_verify([_sf("Pack.z01"), _sf("Pack.z03"), _sf("Pack.zip")])

    (group,) = groups.values()
    assert not group.is_complete
    assert group.missing_numbers == (2,)
    assert not group.only_the_final_volume_is_missing


def test_a_plain_zip_with_no_numbered_volumes_is_left_alone():
    """The absorption must claim nothing unless the volumes exist to
    claim it - otherwise every single-archive .zip in stl_dl would be
    swallowed as somebody's final volume."""
    groups, consumed = group_and_verify([_sf("Ordinary Pack.zip")])

    assert groups == {}
    assert consumed == set()


def test_the_three_numbered_conventions_do_not_collide():
    """`.z01`, `.r01` and `.001` differ only by the letter, and all three
    are live conventions in this library."""
    files = [_sf("A.z01"), _sf("A.z02"), _sf("B.rar"), _sf("B.r00"), _sf("C.001"), _sf("C.002")]

    groups, _ = group_and_verify(files)

    assert {conv for conv, _base in groups} == {
        ArchiveConvention.SPLIT_ZIP,
        ArchiveConvention.CLASSIC_RNN,
        ArchiveConvention.SEVEN_Z_NATIVE,
    }


def test_loose_part_names_are_classified_as_ordinary_part_n_rar():
    # The separator is not part of the base name, so it does not travel
    # into the pack's folder name.
    for name in ("Pack_part1.rar", "Pack part1.rar", "Pack-part1.rar", "Pack+part1.rar", "Pack - part 1.rar"):
        cand = classify_loose_rar_part(name)
        assert cand is not None, name
        assert cand.convention is ArchiveConvention.PART_N_RAR
        assert cand.base_name == "Pack", name
        assert cand.part_number == 1


def test_loose_part_needs_a_separator_and_something_before_it():
    # "Rampart1.rar" ends in the pattern by coincidence. Its header would
    # have to say "volume" before discovery/scanner.py looked at the name
    # at all, but leaving the base as "Ram" is not a useful answer even
    # then, so it is refused here.
    assert classify_loose_rar_part("Rampart1.rar") is None
    assert classify_loose_rar_part("part1.rar") is None
    assert classify_loose_rar_part("_part1.rar") is None
    assert classify_loose_rar_part("Pack_part.rar") is None
    assert classify_loose_rar_part("Pack_part1.zip") is None


def test_the_loose_pattern_is_not_reachable_from_name_only_classification():
    # THE load-bearing property of the whole design. This pattern is too
    # loose to act on from a filename: an ordinary archive whose title
    # ends in "_part1" would be swallowed into an imaginary set. It is
    # safe only because discovery/scanner.py reaches it exclusively for
    # a file whose own RAR header has already said it is a volume.
    assert classify_multipart_candidate("Pack_part1.rar") is None
    files = [_sf("Pack_part1.rar"), _sf("Pack_part2.rar")]
    groups, consumed = group_and_verify(files)
    assert groups == {}
    assert consumed == set()


def test_build_multipart_group_decides_completeness_from_expected_start():
    complete = build_multipart_group(
        ArchiveConvention.PART_N_RAR, "Pack", [(2, _sf("b.rar")), (1, _sf("a.rar"))]
    )
    assert complete.is_complete
    assert complete.missing_numbers == ()
    # Sorted by part number regardless of the order handed in - the
    # extractor is pointed at parts[0].
    assert [p.name for p in complete.parts] == ["a.rar", "b.rar"]
    assert complete.header_confirmed is False

    # A lone high-numbered part is contiguous with itself and still not
    # complete (the real WARDEN - LORELAS...part09.rar case).
    lone = build_multipart_group(ArchiveConvention.PART_N_RAR, "Pack", [(9, _sf("i.rar"))])
    assert not lone.is_complete
    assert lone.missing_numbers == (1, 2, 3, 4, 5, 6, 7, 8)
