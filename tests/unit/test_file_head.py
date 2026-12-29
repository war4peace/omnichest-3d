"""A file's first bytes, or a few from inside it, read without Python's
buffer: a buffered `read(4096)` asked the live NFS share for its 1 MB
block, 1.7 MB from the server for every 4 KB head the Extensions step's
look read."""

from __future__ import annotations

import io

import pytest

from omnichest3d import content_kinds, file_head
from omnichest3d.discovery import rar_volume_header
from omnichest3d.rendering import file_kind

DATA = bytes(range(256)) * 64  # 16 KB


@pytest.fixture
def path(tmp_path):
    p = tmp_path / "model.stl"
    p.write_bytes(DATA)
    return p


def test_the_head_is_the_bytes_asked_for(path):
    assert file_head.read_head(path, 4096) == DATA[:4096]


def test_a_file_shorter_than_asked_gives_what_it_holds(tmp_path):
    p = tmp_path / "tiny.url"
    p.write_bytes(b"[InternetShortcut]")

    assert file_head.read_head(p, 4096) == b"[InternetShortcut]"


def test_bytes_from_inside_and_both_ends(path):
    assert file_head.read_at(path, 1000, 24) == DATA[1000:1024]
    assert file_head.read_at(path, len(DATA) - 10, 64) == DATA[-10:]
    assert file_head.read_ends(path, 8, 100) == (DATA[:8], DATA[-100:])
    assert file_head.read_ends(path, 8, len(DATA) * 2) == (DATA[:8], DATA)


def test_a_short_read_is_asked_again(path, monkeypatch):
    """An unbuffered read may return less than it was asked for."""
    real_open = open

    class Dribbling(io.RawIOBase):
        def __init__(self, raw):
            self.raw = raw

        def read(self, size=-1):
            return self.raw.read(min(size, 100))

        def seek(self, *args):
            return self.raw.seek(*args)

        def close(self):
            self.raw.close()

    monkeypatch.setattr(file_head, "open", lambda *a, **k: Dribbling(real_open(*a, **k)), raising=False)

    assert file_head.read_head(path, 4096) == DATA[:4096]


def test_every_reader_of_a_head_opens_its_file_unbuffered(path, monkeypatch):
    """The readers that ask only a file's first bytes, or its two ends:
    what the bytes are, the extension check, a RAR volume's headers."""
    opened = []
    real_open = open

    def recording(file, mode="r", buffering=-1, *args, **kwargs):
        opened.append(buffering)
        return real_open(file, mode, buffering, *args, **kwargs)

    monkeypatch.setattr(file_head, "open", recording, raising=False)

    content_kinds.read_head(path)
    file_kind.sniff(path)
    rar_volume_header.is_rar(path)
    rar_volume_header.probe_rar_volume(path)
    rar_volume_header.probe_rar_end(path)

    # One open each, every one through file_head and unbuffered.
    assert opened == [0] * 5
