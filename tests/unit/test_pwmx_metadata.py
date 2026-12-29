"""What an Anycubic `.pwmx` says about itself.

The fixtures are built byte for byte from the real archive's shape -
including the two things about that shape that are easy to get wrong and
were got wrong: the length field means different things in different
sections, and the machine geometry sits at payload offset 120 and not
128. A fixture built from the reader's own assumptions would have agreed
with a reader that was eight bytes out on 263 real files.
"""

from __future__ import annotations

import struct
from pathlib import Path

import pytest

from omnichest3d.rendering.print_job_metadata import FDM, RESIN
from omnichest3d.rendering.pwmx_metadata import PwmxFormatError, read_pwmx_metadata

# The turtle plate from the real archive, word for word.
_REAL_HEADER = [
    ("f", 50.0),  # pixel size um
    ("f", 0.05),  # layer height
    ("f", 3.2),  # exposure
    ("f", 0.5),  # wait before cure
    ("f", 40.0),  # bottom exposure
    ("f", 8.0),  # bottom layers
    ("f", 10.0),  # lift height
    ("f", 1.0),  # lift speed
    ("f", 1.5),  # retract speed
    ("f", 5.5027852),  # volume ml
    ("I", 1),  # anti-aliasing
    ("I", 3840),  # resolution x
    ("I", 2400),  # resolution y
    ("f", 0.0),  # weight g - zero in every Photon Workshop file
    ("f", 0.1815919),  # price
    ("I", 36),  # currency, "$"
    ("I", 0),  # per-layer override
    ("I", 6525),  # print seconds
    ("I", 6),  # not read
    ("I", 0),  # not read
    ("I", 0),  # not read
]


def _words(header):
    return b"".join(struct.pack("<" + kind, value) for kind, value in header)


def _section(tag: bytes, payload: bytes, *, counts_itself: bool) -> bytes:
    """One section. `counts_itself` is the real container's
    inconsistency: HEADER states its payload's length, PREVIEW and
    MACHINE state the payload plus their own 16 bytes."""
    length = len(payload) + 16 if counts_itself else len(payload)
    return tag.ljust(12, b"\x00") + struct.pack("<I", length) + payload


def _machine_payload(name: str, display: tuple[float, float], machine_z: float) -> bytes:
    return (
        name.encode().ljust(96, b"\x00")
        + b"pw0Img".ljust(24, b"\x00")
        + struct.pack("<3f", display[0], display[1], machine_z)
        + struct.pack("<2I", 516, 6506241)
    )


def _preview_payload(width: int, height: int, *, pixels: bytes | None = None) -> bytes:
    body = pixels if pixels is not None else bytes(width * height * 2)
    return struct.pack("<3I", width, 120, height) + body


def pwmx(
    path: Path,
    *,
    header=None,
    machine: str | None = "Anycubic Photon Mono X",
    display: tuple[float, float] = (192.0, 120.0),
    machine_z: float = 245.0,
    layers: int | None = 221,
    preview: tuple[int, int] | None = (224, 168),
    preview_pixels: bytes | None = None,
    chitubox: bool = False,
    magic: bytes = b"ANYCUBIC",
    extra_offsets: tuple[int, ...] = (),
) -> Path:
    """A `.pwmx` shaped like the real ones: a prelude, a table of
    absolute offsets, and sections wherever the table says."""
    blocks: list[tuple[bytes, bytes]] = [
        (b"HEADER", _section(b"HEADER", _words(header if header is not None else _REAL_HEADER), counts_itself=False))
    ]
    if chitubox:
        blocks.append((b"CHITUBOX", _section(b"CHITUBOX", bytes(64), counts_itself=False)))
    if preview is not None:
        blocks.append(
            (b"PREVIEW", _section(b"PREVIEW", _preview_payload(*preview, pixels=preview_pixels), counts_itself=True))
        )
    if layers is not None:
        layerdef = struct.pack("<I", layers) + bytes(32 * 2)
        blocks.append((b"LAYERDEF", _section(b"LAYERDEF", layerdef, counts_itself=False)))
    if machine is not None:
        blocks.append(
            (b"MACHINE", _section(b"MACHINE", _machine_payload(machine, display, machine_z), counts_itself=True))
        )

    area_count = len(blocks) + len(extra_offsets)
    cursor = 20 + 4 * area_count
    offsets, body = [], b""
    for _tag, block in blocks:
        offsets.append(cursor)
        body += block
        cursor += len(block)
    offsets.extend(extra_offsets)

    head = magic.ljust(12, b"\x00") + struct.pack("<2I", 516, area_count)
    head += b"".join(struct.pack("<I", offset) for offset in offsets)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(head + body)
    return path


# --- a whole job --------------------------------------------------------


def test_it_reads_everything_the_turtle_plate_states(tmp_path):
    metadata = read_pwmx_metadata(pwmx(tmp_path / "turtle.pwmx"))

    assert metadata.technology == RESIN
    assert metadata.slicer == "Photon Workshop"
    assert metadata.printer_profile == "Anycubic Photon Mono X"
    assert metadata.print_seconds == 6525
    assert metadata.material_cm3 == pytest.approx(5.5027852)
    assert metadata.material_cost == pytest.approx(0.1815919)
    assert metadata.layer_height_mm == pytest.approx(0.05)
    assert metadata.max_print_height_mm == 245.0
    assert metadata.preview.size == (224, 168)


def test_the_machine_geometry_is_where_the_real_files_put_it(tmp_path):
    """Regression. The first draft read this eight bytes late, which
    made a Photon Mono X 245 mm wide and 7.2e-43 mm tall - the file
    version, 516, read as a float. Both numbers came back looking like
    numbers, and only the real archive said otherwise.
    """
    settings = read_pwmx_metadata(pwmx(tmp_path / "turtle.pwmx")).settings

    assert settings["display_width_mm"] == "192"
    assert settings["display_height_mm"] == "120"
    assert settings["machine_height_mm"] == "245"


def test_it_states_the_exposure_and_the_geometry_as_settings(tmp_path):
    settings = read_pwmx_metadata(pwmx(tmp_path / "turtle.pwmx")).settings

    assert settings["exposure_seconds"] == "3.2"
    assert settings["bottom_exposure_seconds"] == "40"
    assert settings["bottom_layers"] == "8"
    assert settings["layer_count"] == "221"
    assert settings["height_mm"] == "11.05"
    assert settings["resolution_x"] == "3840"
    assert settings["pixel_size_um"] == "50"
    assert settings["price_currency"] == "$"


def test_a_resin_job_never_says_what_was_on_the_plate(tmp_path):
    """Not "the plate was empty" - the file has no object list at all,
    and `objects_complete` says nothing was truncated to get there."""
    metadata = read_pwmx_metadata(pwmx(tmp_path / "turtle.pwmx"))

    assert metadata.objects == ()
    assert metadata.objects_complete is True


def test_chitubox_stamps_itself_and_photon_workshop_does_not(tmp_path):
    """The only evidence in the container about which slicer wrote it,
    so the 9 real ChituBox files are the only ones named as such."""
    assert read_pwmx_metadata(pwmx(tmp_path / "a.pwmx", chitubox=True)).slicer == "ChiTuBox"
    assert read_pwmx_metadata(pwmx(tmp_path / "b.pwmx")).slicer == "Photon Workshop"


def test_a_longer_chitubox_header_still_reads_its_first_words(tmp_path):
    """ChituBox writes 24 words where Photon Workshop writes 21. The
    three extra are not read; everything before them must still be."""
    metadata = read_pwmx_metadata(
        pwmx(tmp_path / "a.pwmx", header=_REAL_HEADER + [("I", 1), ("I", 131076), ("I", 10)], chitubox=True)
    )

    assert metadata.print_seconds == 6525
    assert metadata.material_cm3 == pytest.approx(5.5027852)


# --- what to believe ----------------------------------------------------


def _with(index: int, kind: str, value):
    header = list(_REAL_HEADER)
    header[index] = (kind, value)
    return header


def test_a_weight_that_agrees_with_the_volume_is_kept(tmp_path):
    """22.97 g of 20.88 ml is 1.1 g/ml, which is resin. All nine real
    weights in the archive are exactly that."""
    header = _with(13, "f", 22.968273)
    header[9] = ("f", 20.880247)

    assert read_pwmx_metadata(pwmx(tmp_path / "a.pwmx", header=header)).material_g == pytest.approx(22.9683, abs=1e-4)


@pytest.mark.parametrize("garbage", [1.92e31, 1.415e-43, 4.628e27, 0.0])
def test_a_weight_that_cannot_be_one_is_refused(tmp_path, garbage):
    """105 of the 263 real files carry uninitialised memory in this word
    while stating a good volume beside it. Written through, a 75 ml
    plate would claim to weigh nineteen quadrillion tonnes."""
    metadata = read_pwmx_metadata(pwmx(tmp_path / "a.pwmx", header=_with(13, "f", garbage)))

    assert metadata.material_g is None
    assert metadata.material_cm3 is not None, "the volume beside it is still good"
    assert "resin_weight_g" not in metadata.settings


def test_a_weight_with_no_volume_to_check_it_against_is_refused(tmp_path):
    header = _with(13, "f", 22.9)
    header[9] = ("f", 0.0)

    assert read_pwmx_metadata(pwmx(tmp_path / "a.pwmx", header=header)).material_g is None


@pytest.mark.parametrize(
    "index,value,field",
    [
        (9, 0.0, "material_cm3"),
        (14, 0.0, "material_cost"),
        (1, float("nan"), "layer_height_mm"),
        (1, float("inf"), "layer_height_mm"),
        (1, -0.05, "layer_height_mm"),
    ],
)
def test_a_number_that_cannot_be_one_comes_back_as_nothing(tmp_path, index, value, field):
    assert getattr(read_pwmx_metadata(pwmx(tmp_path / "a.pwmx", header=_with(index, "f", value))), field) is None


def test_a_print_time_of_zero_is_not_a_print_time(tmp_path):
    assert read_pwmx_metadata(pwmx(tmp_path / "a.pwmx", header=_with(17, "I", 0))).print_seconds is None


def test_an_impossible_print_time_is_refused(tmp_path):
    """A uint32 of uninitialised memory is 136 years of printing."""
    assert read_pwmx_metadata(pwmx(tmp_path / "a.pwmx", header=_with(17, "I", 4_000_000_000))).print_seconds is None


def test_an_unprintable_currency_is_left_out_rather_than_drawn(tmp_path):
    settings = read_pwmx_metadata(pwmx(tmp_path / "a.pwmx", header=_with(15, "I", 7))).settings

    assert "price_currency" not in settings
    assert settings["price"] == "0.181592", "the price itself is unaffected"


# --- the container ------------------------------------------------------


def test_a_file_that_is_not_a_pwmx_is_refused_by_name(tmp_path):
    """Refused rather than read as empty: a binary container whose magic
    is wrong is not a resin job, and the scanner reports it as
    unreadable instead of storing a row that says nothing."""
    with pytest.raises(PwmxFormatError):
        read_pwmx_metadata(pwmx(tmp_path / "a.pwmx", magic=b"CHITUBOX"))


def test_a_file_too_short_to_have_a_table_is_refused(tmp_path):
    (tmp_path / "a.pwmx").write_bytes(b"ANYCUBIC\x00\x00\x00\x00")

    with pytest.raises(PwmxFormatError):
        read_pwmx_metadata(tmp_path / "a.pwmx")


def test_a_container_with_no_header_section_is_refused(tmp_path):
    path = pwmx(tmp_path / "a.pwmx")
    data = bytearray(path.read_bytes())
    data[20:24] = struct.pack("<I", 0)  # the HEADER entry, blanked
    path.write_bytes(bytes(data))

    with pytest.raises(PwmxFormatError):
        read_pwmx_metadata(path)


def test_table_entries_pointing_at_untagged_data_are_skipped(tmp_path):
    """Two of the eight entries in every real file point straight at
    layer bitmaps: no tag, and a "length" of 0xFFFFFFFF."""
    path = tmp_path / "a.pwmx"
    pwmx(path, extra_offsets=(0,))
    body_offset = len(path.read_bytes())
    with path.open("ab") as handle:
        handle.write(b"\x0f\xff" * 64)
    data = bytearray(path.read_bytes())
    # Point the spare table entry at that binary tail.
    entry = 20 + 4 * (struct.unpack_from("<I", data, 16)[0] - 1)
    data[entry : entry + 4] = struct.pack("<I", body_offset)
    path.write_bytes(bytes(data))

    assert read_pwmx_metadata(path).print_seconds == 6525


def test_an_offset_past_the_end_of_the_file_is_skipped(tmp_path):
    path = tmp_path / "a.pwmx"
    pwmx(path, extra_offsets=(4_000_000_000,))

    assert read_pwmx_metadata(path).print_seconds == 6525


def test_an_absurd_section_count_is_refused_rather_than_allocated(tmp_path):
    path = pwmx(tmp_path / "a.pwmx")
    data = bytearray(path.read_bytes())
    data[16:20] = struct.pack("<I", 4_000_000_000)
    path.write_bytes(bytes(data))

    with pytest.raises(PwmxFormatError):
        read_pwmx_metadata(path)


# --- the picture --------------------------------------------------------


def test_the_preview_decodes_as_rgb565(tmp_path):
    """One red pixel, little-endian 5-6-5, and the rest black - so the
    channel order is asserted rather than assumed. Every real preview
    came out orange-on-grey, which is what Photon Workshop draws."""
    pixels = struct.pack("<H", 0xF800) + bytes(2 * (4 * 3 - 1))

    metadata = read_pwmx_metadata(pwmx(tmp_path / "a.pwmx", preview=(4, 3), preview_pixels=pixels))

    assert metadata.preview.size == (4, 3)
    assert metadata.preview.getpixel((0, 0)) == (255, 0, 0)
    assert metadata.preview.getpixel((1, 0)) == (0, 0, 0)


def test_a_job_with_no_preview_is_still_a_job(tmp_path):
    metadata = read_pwmx_metadata(pwmx(tmp_path / "a.pwmx", preview=None))

    assert metadata.preview is None
    assert metadata.print_seconds == 6525


def test_a_preview_whose_pixels_are_not_all_there_is_dropped(tmp_path):
    """A truncated file, not a bad one: the header promises 224x168 and
    the bytes stop early. No picture beats a picture of nothing."""
    metadata = read_pwmx_metadata(pwmx(tmp_path / "a.pwmx", preview=(224, 168), preview_pixels=bytes(64)))

    assert metadata.preview is None
    assert metadata.print_seconds == 6525


def test_an_impossible_preview_size_is_dropped_rather_than_allocated(tmp_path):
    metadata = read_pwmx_metadata(pwmx(tmp_path / "a.pwmx", preview=(70000, 70000), preview_pixels=b""))

    assert metadata.preview is None


# --- the shared shape ---------------------------------------------------


def test_a_resin_job_leaves_every_filament_field_alone(tmp_path):
    """The columns a `.pwmx` cannot speak to stay empty rather than
    being filled with something adjacent."""
    metadata = read_pwmx_metadata(pwmx(tmp_path / "a.pwmx"))

    assert metadata.filament_mm is None
    assert metadata.filament_type is None
    assert metadata.filament_colour is None
    assert metadata.nozzle_mm is None
    assert metadata.nozzle_temp_c is None
    assert metadata.bed_temp_c is None
    assert metadata.infill_percent is None
    assert metadata.technology != FDM


def test_a_word_that_is_really_an_integer_is_not_a_measurement(tmp_path):
    """The floor under every quantity, and the reason there is one.

    A uint32 read as a float is denormal dust - 516 comes out as
    7.2e-43 - which is positive, finite, and under every physical
    ceiling. It is what a misread offset and an unfilled field both look
    like, and it would have printed as "7.2e-43 mm" on the job page.
    """
    version_as_a_float = struct.unpack("<f", struct.pack("<I", 516))[0]

    metadata = read_pwmx_metadata(pwmx(tmp_path / "a.pwmx", display=(version_as_a_float, 120.0)))

    assert "display_width_mm" not in metadata.settings
    assert "display_height_mm" not in metadata.settings, "half a display size is not a display size"
    assert metadata.max_print_height_mm == 245.0, "the word after it is still good"


def test_a_32_bit_float_is_not_reported_to_17_digits(tmp_path):
    """The container stores 32-bit floats. Widened to a double and kept
    whole, the 0.05 mm layer height every real file was sliced at reads
    `0.05000000074505806 mm` on the job page - and disagrees with the
    settings table beside it, which rounds."""
    metadata = read_pwmx_metadata(pwmx(tmp_path / "a.pwmx"))

    assert metadata.layer_height_mm == 0.05
    assert metadata.settings["layer_height_mm"] == "0.05"
