"""The pairing of omnichest3d.db and thumbnails.db.

The two files are joined by ids and nothing else, and the two things an
operator is told they may do - restore a `db backup`, delete the
regenerable `thumbnails.db` - each broke that for good: another model's
picture after a restore, and every cover a 404 after the delete.
library_db._reconcile_image_store repairs both on open. These tests do
what the operator would, with files, on a scratch appdata folder.
"""

from __future__ import annotations

import ast
import re
import shutil
import sqlite3
from collections.abc import Iterator
from pathlib import Path

import omnichest3d
from omnichest3d import library_db
from omnichest3d.execution.pack_scan import PackScan
from omnichest3d.execution.run_state import UnitRecord
from omnichest3d.library_db.schema import _COVER_BYTES_OF_ANOTHER_MOMENT, _PRINT_PICTURES_OF_ANOTHER_MOMENT
from omnichest3d.rendering.print_job_metadata import PrintJobMetadata


def _open(appdata: Path):
    conn = library_db.connect(appdata)
    library_db.initialize_schema(conn)
    return conn


def _pack(conn, appdata: Path, name: str, models: int = 3) -> tuple[int, list[int]]:
    rows = tuple((f"{name}_{i}.stl", "stl", 1) for i in range(models))
    scan = PackScan(
        entry_names=tuple(row[0] for row in rows),
        file_exts=("stl",) * models,
        model_rows=rows,
        manifest_entries=tuple((row[0], 1) for row in rows),
        unreadable_files=0,
    )
    record = UnitRecord(
        unit_id=name,
        display_name=name,
        kind="single_archive",
        sources=["/stl_dl/x.zip"],
        destination_path=str(appdata.parent / "stl_out" / "_UNSORTED" / name),
        outcome="extracted",
        marketing_strings_db_version=1,
    )
    pack_id = library_db.record_accepted_unit(conn, "run-1", record, scan)
    return pack_id, [model["id"] for model in library_db.list_models(conn, pack_id)]


def _restore(appdata: Path, backup: Path) -> None:
    """What an operator does: put the backup where the database was,
    and leave thumbnails.db alone."""
    for suffix in ("", "-wal", "-shm"):
        Path(str(library_db.db_path(appdata)) + suffix).unlink(missing_ok=True)
    shutil.copyfile(backup, library_db.db_path(appdata))


def _missing(conn) -> set[int]:
    return {row["id"] for row in library_db.list_models_missing_thumbnails(conn, ("stl",))}


def test_a_restore_does_not_hand_new_models_the_pictures_of_the_ones_it_forgot(tmp_path):
    """PackA was filed after the backup; the restore forgets it, PackB is
    filed and takes PackA's ids - and used to show PackA's pictures, which
    the backfill never replaced."""
    appdata = tmp_path / "config"
    conn = _open(appdata)
    backup = library_db.backup_to(conn, tmp_path / "backup.db")
    _pack_a, a_models = _pack(conn, appdata, "PackA")
    for model_id in a_models:
        library_db.record_thumbnail(conn, model_id, b"picture of PackA")
    conn.close()

    _restore(appdata, backup)
    conn = _open(appdata)
    _pack_b, b_models = _pack(conn, appdata, "PackB")

    assert b_models == a_models  # the ids really are reused
    assert [library_db.get_thumbnail_data(conn, model_id) for model_id in b_models] == [None] * 3
    assert _missing(conn) == set(b_models)
    assert library_db.count_orphaned_images(conn) == 0


def test_an_id_freed_and_reused_between_backup_and_restore_loses_its_newer_picture(tmp_path):
    """No orphan: the id exists on both sides of the
    restore, for two different models. Only the pairing metadata can
    tell - a thumbnail made after the backup is dropped, one made before
    is kept."""
    appdata = tmp_path / "config"
    conn = _open(appdata)
    _kept_pack, kept_models = _pack(conn, appdata, "Kept", models=1)
    library_db.record_thumbnail(conn, kept_models[0], b"picture made before the backup")
    doomed_pack, doomed_models = _pack(conn, appdata, "Doomed", models=1)
    backup = library_db.backup_to(conn, tmp_path / "backup.db")
    library_db.delete_pack(conn, doomed_pack)
    _new_pack, new_models = _pack(conn, appdata, "Newcomer", models=1)
    assert new_models == doomed_models
    library_db.record_thumbnail(conn, new_models[0], b"picture of Newcomer")
    conn.close()

    _restore(appdata, backup)
    conn = _open(appdata)

    assert library_db.get_thumbnail_data(conn, doomed_models[0]) is None
    assert doomed_models[0] in _missing(conn)
    assert library_db.get_thumbnail_data(conn, kept_models[0]) == b"picture made before the backup"


def test_restoring_the_same_backup_twice_is_caught_twice(tmp_path):
    appdata = tmp_path / "config"
    conn = _open(appdata)
    _pack(conn, appdata, "Doomed", models=1)
    backup = library_db.backup_to(conn, tmp_path / "backup.db")
    conn.close()

    for round_ in range(2):
        conn = _open(appdata)
        doomed = conn.execute("SELECT id FROM packs WHERE display_name = 'Doomed'").fetchone()[0]
        (model_id,) = [m["id"] for m in library_db.list_models(conn, doomed)]
        library_db.delete_pack(conn, doomed)
        _, reused = _pack(conn, appdata, f"Newcomer{round_}", models=1)
        assert reused == [model_id]
        library_db.record_thumbnail(conn, model_id, b"newer picture")
        conn.close()

        _restore(appdata, backup)
        conn = _open(appdata)
        assert library_db.get_thumbnail_data(conn, model_id) is None, f"round {round_}"
        conn.close()


def test_an_ordinary_reopen_keeps_every_thumbnail(tmp_path):
    """The check must cost nothing when nothing is wrong."""
    appdata = tmp_path / "config"
    conn = _open(appdata)
    _, models = _pack(conn, appdata, "Pack")
    for model_id in models:
        library_db.record_thumbnail(conn, model_id, b"picture")
    library_db.backup_to(conn, tmp_path / "backup.db")  # taking one changes nothing live
    conn.close()

    for _ in range(3):
        conn = _open(appdata)
        assert [library_db.get_thumbnail_data(conn, model_id) for model_id in models] == [b"picture"] * 3
        conn.close()


def test_a_backup_from_before_the_pairing_existed_drops_every_thumbnail(tmp_path):
    """Nothing says which thumbnails predate such a database, and a wrong
    picture is permanent where a re-render only takes time."""
    appdata = tmp_path / "config"
    conn = _open(appdata)
    _, models = _pack(conn, appdata, "Pack", models=2)
    library_db.record_thumbnail(conn, models[0], b"picture")
    backup = library_db.backup_to(conn, tmp_path / "backup.db")
    conn.close()
    stripped = sqlite3.connect(backup)
    with stripped:
        stripped.execute("DELETE FROM meta")
    stripped.close()

    _restore(appdata, backup)
    conn = _open(appdata)

    assert library_db.get_thumbnail_data(conn, models[0]) is None
    assert _missing(conn) == set(models)


def test_a_plain_copy_restored_beside_newer_thumbnails_drops_what_it_never_knew(tmp_path):
    """A `cp` of the database carries the store_id of the thumbnails
    beside it, so the pairing saw a matched pair, and the id freed and
    reused after the copy kept the newer model's picture for good. The
    copy's own stamp says which thumbnails it ever knew."""
    appdata = tmp_path / "config"
    conn = _open(appdata)
    _kept_pack, kept_models = _pack(conn, appdata, "Kept", models=1)
    library_db.record_thumbnail(conn, kept_models[0], b"picture made before the copy")
    doomed_pack, doomed_models = _pack(conn, appdata, "Doomed", models=1)
    conn.close()
    copy = tmp_path / "omnichest3d.db.copy"
    shutil.copyfile(library_db.db_path(appdata), copy)  # the operator's cp, not db backup

    conn = _open(appdata)
    library_db.delete_pack(conn, doomed_pack)
    _new_pack, new_models = _pack(conn, appdata, "Newcomer", models=1)
    assert new_models == doomed_models  # the id really is reused
    library_db.record_thumbnail(conn, new_models[0], b"picture of Newcomer")
    conn.close()

    _restore(appdata, copy)
    conn = _open(appdata)

    assert library_db.get_thumbnail_data(conn, doomed_models[0]) is None
    assert doomed_models[0] in _missing(conn)
    assert library_db.get_thumbnail_data(conn, kept_models[0]) == b"picture made before the copy"


def test_a_database_with_no_stamp_yet_keeps_every_thumbnail(tmp_path):
    """The first open after the upgrade: nothing says the pair was ever
    apart, so the stamp starts at the newest thumbnail, as the pairing's
    store_id starts on its first open."""
    appdata = tmp_path / "config"
    conn = _open(appdata)
    _, models = _pack(conn, appdata, "Pack", models=2)
    for model_id in models:
        library_db.record_thumbnail(conn, model_id, b"picture")
    with conn:
        conn.execute("DELETE FROM main.meta WHERE key = 'thumbnails_through'")
    newest = conn.execute("SELECT MAX(generated_at) FROM images.thumbnails").fetchone()[0]
    conn.close()

    conn = _open(appdata)

    assert [library_db.get_thumbnail_data(conn, model_id) for model_id in models] == [b"picture"] * 2
    assert conn.execute("SELECT value FROM main.meta WHERE key = 'thumbnails_through'").fetchone()[0] == newest


def test_every_thumbnail_write_moves_the_stamp_forward_only(tmp_path):
    appdata = tmp_path / "config"
    conn = _open(appdata)
    _, models = _pack(conn, appdata, "Pack", models=1)

    def stamp():
        return conn.execute("SELECT value FROM main.meta WHERE key = 'thumbnails_through'").fetchone()[0]

    library_db.record_thumbnail(conn, models[0], b"first")
    first = stamp()
    library_db.replace_thumbnail(conn, models[0], b"turned")  # an orientation save
    assert stamp() > first
    with conn:
        conn.execute("UPDATE main.meta SET value = '2999-01-01T00:00:00+00:00' WHERE key = 'thumbnails_through'")
    library_db.replace_thumbnail(conn, models[0], b"turned again")
    assert stamp() == "2999-01-01T00:00:00+00:00"


def test_orphans_planted_in_the_store_are_gone_after_an_open(tmp_path):
    appdata = tmp_path / "config"
    conn = _open(appdata)
    with conn:
        conn.execute(
            "INSERT INTO images.thumbnails (model_id, thumbnail_data, generated_at) "
            "VALUES (999, x'00', '2026-01-01T00:00:00+00:00')"
        )
        conn.execute("INSERT INTO images.pack_cover_images (pack_id, thumbnail_data) VALUES (999, x'00')")
        conn.execute("INSERT INTO images.print_job_previews VALUES (999, x'00', '2026-01-01T00:00:00+00:00')")
    assert library_db.count_orphaned_images(conn) == 2
    conn.close()

    conn = _open(appdata)

    assert library_db.count_orphaned_images(conn) == 0
    assert conn.execute("SELECT COUNT(*) FROM images.print_job_previews").fetchone()[0] == 0


def test_deleting_thumbnails_db_sends_every_cover_back_to_the_backfill(tmp_path):
    """After the delete, "is there a cover" still said yes
    (pack_covers.generated_at, in the file that survived), the card
    linked a 404, and the cover backfill saw nothing to do."""
    appdata = tmp_path / "config"
    conn = _open(appdata)
    pack_id, _ = _pack(conn, appdata, "Pack", models=1)
    library_db.set_pack_cover(conn, pack_id, "Pack_0.stl", "named", "hash")
    library_db.record_pack_cover_thumbnail(conn, pack_id, b"cover")
    assert library_db.pack_list_stats(conn, [pack_id])[pack_id]["has_cover"] == 1
    conn.close()

    for suffix in ("", "-wal", "-shm"):
        Path(str(library_db.images_db_path(appdata)) + suffix).unlink(missing_ok=True)
    conn = _open(appdata)

    assert [row["pack_id"] for row in library_db.list_pack_covers_missing_thumbnail(conn)] == [pack_id]
    assert library_db.pack_list_stats(conn, [pack_id])[pack_id]["has_cover"] == 0


# --- pictures restored with a library of their own ---


def _pair(conn, folder: Path) -> Path:
    """A copy with its pictures, as database_copies makes one: the
    library by backup_to, the pictures given its store_id."""
    folder.mkdir()
    library_db.backup_to(conn, folder / "omnichest3d.db")
    conn.execute("VACUUM images INTO ?", (str(folder / "thumbnails.db"),))
    store_id = (
        sqlite3.connect(folder / "omnichest3d.db")
        .execute("SELECT value FROM meta WHERE key = 'store_id'")
        .fetchone()[0]
    )
    pictures = sqlite3.connect(folder / "thumbnails.db")
    with pictures:
        pictures.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('store_id', ?)", (store_id,))
    pictures.close()
    return folder


def _restore_pair(appdata: Path, pair: Path) -> None:
    """Both files put where they were, by hand."""
    for name in ("omnichest3d.db", "thumbnails.db"):
        for suffix in ("", "-wal", "-shm"):
            (appdata / (name + suffix)).unlink(missing_ok=True)
        shutil.copyfile(pair / name, appdata / name)


def _id_reused_after_a_pair(tmp_path: Path) -> tuple[Path, Path, int, int]:
    """A pair made while model `doomed` is Doomed's, then Doomed deleted
    and Newcomer filed under its id."""
    appdata = tmp_path / "config"
    conn = _open(appdata)
    _kept, (kept,) = _pack(conn, appdata, "Kept", models=1)
    library_db.record_thumbnail(conn, kept, b"Kept")
    doomed_pack, (doomed,) = _pack(conn, appdata, "Doomed", models=1)
    library_db.record_thumbnail(conn, doomed, b"Doomed")
    pair = _pair(conn, tmp_path / "pair")
    library_db.delete_pack(conn, doomed_pack)
    _new, (newcomer,) = _pack(conn, appdata, "Newcomer", models=1)
    assert newcomer == doomed  # the id really is reused
    library_db.record_thumbnail(conn, newcomer, b"Newcomer")
    conn.close()
    return appdata, pair, kept, doomed


def test_a_copy_taken_before_the_pictures_were_restored_keeps_no_thumbnail(tmp_path):
    """The library alone, copied as it was before a pair was restored,
    then restored beside the pair's pictures. Every one of them was
    drawn before it was copied, so all were kept, and the reused id
    showed Doomed's picture for Newcomer, for good."""
    appdata, pair, kept, newcomer = _id_reused_after_a_pair(tmp_path)
    conn = _open(appdata)
    before = library_db.backup_to(conn, tmp_path / "before.db")  # as *Before a restore*
    conn.close()
    _restore_pair(appdata, pair)
    conn = _open(appdata)
    assert library_db.get_thumbnail_data(conn, newcomer) == b"Doomed"  # right: the pair's library
    assert conn.execute("SELECT value FROM images.meta WHERE key = 'restored_at'").fetchone() is not None
    conn.close()

    _restore(appdata, before)
    conn = _open(appdata)

    assert library_db.get_thumbnail_data(conn, newcomer) is None
    assert library_db.get_thumbnail_data(conn, kept) is None
    assert _missing(conn) == {kept, newcomer}


def test_a_copy_taken_after_the_pictures_were_restored_keeps_what_it_knew(tmp_path):
    """The library of these pictures: copied after their restore, it keeps
    every thumbnail made before it was taken, the pair's own included."""
    appdata, pair, kept, doomed = _id_reused_after_a_pair(tmp_path)
    _restore_pair(appdata, pair)
    conn = _open(appdata)
    later = library_db.backup_to(conn, tmp_path / "later.db")
    _also, (also,) = _pack(conn, appdata, "Also", models=1)
    library_db.record_thumbnail(conn, also, b"Also")  # drawn after the copy
    conn.close()

    _restore(appdata, later)
    conn = _open(appdata)

    assert library_db.get_thumbnail_data(conn, kept) == b"Kept"
    assert library_db.get_thumbnail_data(conn, doomed) == b"Doomed"
    assert also not in {row[0] for row in conn.execute("SELECT model_id FROM images.thumbnails")}


def _cover(conn, pack_id: int, name: str, data: bytes, source: str = "named") -> None:
    library_db.set_pack_cover(conn, pack_id, name, source, f"sha1 of {name}")
    library_db.record_pack_cover_thumbnail(conn, pack_id, data)


def test_a_cover_whose_bytes_were_made_at_another_moment_is_made_again(tmp_path):
    """The library alone restored after an admin chose another cover. Its
    row named the old file, marked rendered, while the bytes beside it were
    the new cover's, and the cover backfill had nothing to do. A cover
    unchanged since the copy keeps its bytes."""
    appdata = tmp_path / "config"
    conn = _open(appdata)
    changed, _ = _pack(conn, appdata, "Changed", models=1)
    unchanged, _ = _pack(conn, appdata, "Unchanged", models=1)
    _cover(conn, changed, "cover.jpg", b"cover.jpg")
    _cover(conn, unchanged, "only.jpg", b"only.jpg")
    copy = library_db.backup_to(conn, tmp_path / "copy.db")
    _cover(conn, changed, "back.jpg", b"back.jpg", source="admin")
    conn.close()

    _restore(appdata, copy)
    conn = _open(appdata)

    row = library_db.get_pack_cover(conn, changed)
    assert (row["relative_path"], row["generated_at"]) == ("cover.jpg", None)
    assert library_db.get_pack_cover_data(conn, changed) is None
    assert [row["pack_id"] for row in library_db.list_pack_covers_missing_thumbnail(conn)] == [changed]
    assert library_db.get_pack_cover_data(conn, unchanged) == b"only.jpg"


def _store_from_before_cover_times(appdata: Path) -> None:
    """thumbnails.db as an old version left it: no time beside a cover's
    bytes, and no index on it."""
    pictures = sqlite3.connect(appdata / "thumbnails.db")
    with pictures:
        pictures.execute("DROP INDEX idx_cover_images_made")
        pictures.execute("CREATE TABLE old (pack_id INTEGER PRIMARY KEY, thumbnail_data BLOB NOT NULL)")
        pictures.execute("INSERT INTO old SELECT pack_id, thumbnail_data FROM pack_cover_images")
        pictures.execute("DROP TABLE pack_cover_images")
        pictures.execute("ALTER TABLE old RENAME TO pack_cover_images")
    pictures.close()


def test_covers_drawn_before_their_bytes_said_when_keep_them(tmp_path):
    """The open that upgrades: the bytes are given their row's time, so
    no cover is made again for it."""
    appdata = tmp_path / "config"
    conn = _open(appdata)
    pack_id, _ = _pack(conn, appdata, "Old", models=1)
    _cover(conn, pack_id, "cover.jpg", b"cover.jpg")
    conn.close()
    _store_from_before_cover_times(appdata)

    conn = _open(appdata)

    assert library_db.get_pack_cover_data(conn, pack_id) == b"cover.jpg"
    assert library_db.list_pack_covers_missing_thumbnail(conn) == []
    assert (
        conn.execute(
            "SELECT i.generated_at = c.generated_at FROM images.pack_cover_images i JOIN pack_covers c USING (pack_id)"
        ).fetchone()[0]
        == 1
    )


def test_covers_beside_a_library_not_their_own_when_upgraded_are_made_again(tmp_path):
    """Upgraded beside a library restored without them, nothing vouches
    for the bytes."""
    appdata = tmp_path / "config"
    conn = _open(appdata)
    pack_id, _ = _pack(conn, appdata, "Old", models=1)
    _cover(conn, pack_id, "cover.jpg", b"cover.jpg")
    copy = library_db.backup_to(conn, tmp_path / "copy.db")
    conn.close()
    _store_from_before_cover_times(appdata)
    _restore(appdata, copy)

    conn = _open(appdata)

    assert library_db.get_pack_cover_data(conn, pack_id) is None
    assert [row["pack_id"] for row in library_db.list_pack_covers_missing_thumbnail(conn)] == [pack_id]


def test_the_cover_check_on_every_open_reads_the_index_alone(tmp_path):
    """The table holds each cover's bytes before their time: read
    through it, every open would take 95 MB off the disk to compare the
    times of 8,424 covers."""
    conn = _open(tmp_path / "config")

    plan = " ".join(row[3] for row in conn.execute(f"EXPLAIN QUERY PLAN {_COVER_BYTES_OF_ANOTHER_MOMENT}"))

    assert "COVERING INDEX idx_cover_images_made" in plan


# --- a print's picture is paired by its own time ---------------


def _print(conn, path: str, picture: bytes | None) -> int:
    job_id = library_db.upsert_print_job(
        conn, path=path, size_bytes=1, modified_at="2026-01-01T00:00:00+00:00", metadata=PrintJobMetadata()
    )
    library_db.record_print_job_preview(conn, job_id, picture)
    return job_id


def _made(conn, job_id: int, when: str) -> None:
    """The picture as made at `when`: two in one second would be equal."""
    with conn:
        conn.execute("UPDATE images.print_job_previews SET generated_at = ? WHERE print_job_id = ?", (when, job_id))
        conn.execute("UPDATE print_jobs SET picture_at = ? WHERE id = ?", (when, job_id))


def _is_current(conn, path: str) -> bool:
    return library_db.print_job_is_current(conn, path, 1, "2026-01-01T00:00:00+00:00")


def test_a_print_s_picture_made_since_the_backup_is_made_again(tmp_path):
    """The library restored without its pictures, beside the ones there:
    the print read again since has another moment, and may show another
    print, so its file is read again. The other keeps its picture."""
    appdata = tmp_path / "config"
    conn = _open(appdata)
    kept, since = _print(conn, "/p/kept.gcode", b"kept"), _print(conn, "/p/since.gcode", b"before")
    for job_id in (kept, since):
        _made(conn, job_id, "2026-02-01T00:00:00+00:00")
    copy = library_db.backup_to(conn, tmp_path / "copy.db")
    _print(conn, "/p/since.gcode", b"after")
    conn.close()

    _restore(appdata, copy)
    conn = _open(appdata)

    assert library_db.get_print_job_preview(conn, kept) == b"kept" and _is_current(conn, "/p/kept.gcode")
    assert library_db.get_print_job_preview(conn, since) is None and not _is_current(conn, "/p/since.gcode")


def _library_from_before_picture_times(database: Path) -> None:
    """omnichest3d.db as schema 102 left it."""
    conn = sqlite3.connect(database)
    with conn:
        conn.execute("ALTER TABLE print_jobs DROP COLUMN picture_at")
        conn.execute("PRAGMA user_version = 102")
    conn.close()


def test_the_upgrade_gives_each_print_the_time_of_its_picture(tmp_path):
    """So no file with a picture is read again for it. One without says
    nothing yet, and is read once more."""
    appdata = tmp_path / "config"
    conn = _open(appdata)
    pictured = _print(conn, "/p/pictured.gcode", b"picture")
    _print(conn, "/p/bare.gcode", None)
    conn.close()
    _library_from_before_picture_times(library_db.db_path(appdata))

    conn = _open(appdata)

    assert library_db.get_print_job_preview(conn, pictured) == b"picture"
    assert _is_current(conn, "/p/pictured.gcode") and not _is_current(conn, "/p/bare.gcode")


def test_an_older_backup_beside_pictures_not_its_own_has_every_print_read_again(tmp_path):
    appdata = tmp_path / "config"
    conn = _open(appdata)
    _print(conn, "/p/a.gcode", b"picture")
    copy = library_db.backup_to(conn, tmp_path / "copy.db")
    conn.close()
    _library_from_before_picture_times(copy)
    _restore(appdata, copy)

    conn = _open(appdata)

    assert not _is_current(conn, "/p/a.gcode")


def test_the_print_picture_check_on_every_open_reads_the_index_alone(tmp_path):
    conn = _open(tmp_path / "config")

    plan = " ".join(row[3] for row in conn.execute(f"EXPLAIN QUERY PLAN {_PRINT_PICTURES_OF_ANOTHER_MOMENT}"))

    assert "COVERING INDEX idx_print_previews_made" in plan


def test_a_backup_carries_a_store_id_of_its_own_and_when_it_was_taken(tmp_path):
    appdata = tmp_path / "config"
    conn = _open(appdata)
    live_id = conn.execute("SELECT value FROM main.meta WHERE key = 'store_id'").fetchone()[0]
    assert live_id == conn.execute("SELECT value FROM images.meta WHERE key = 'store_id'").fetchone()[0]

    backup = library_db.backup_to(conn, tmp_path / "backup.db")

    copy = sqlite3.connect(f"file:{backup}?mode=ro", uri=True)
    meta = dict(copy.execute("SELECT key, value FROM meta").fetchall())
    copy.close()
    assert meta["store_id"] != live_id
    assert meta["backup_taken_at"].startswith("20")
    assert "backup_taken_at" not in dict(conn.execute("SELECT key, value FROM main.meta").fetchall())


def test_a_database_is_given_an_id_once_and_every_copy_carries_it(tmp_path):
    """Which database a copy is of: `store_id` cannot say it, a copy
    being given one of its own, so the external folder's prune counted
    every server's copies against one number."""
    appdata = tmp_path / "config"
    conn = _open(appdata)
    given = library_db.get_meta(conn, library_db.DATABASE_ID)
    assert given is not None and len(given) == 32
    conn.close()
    conn = _open(appdata)
    assert library_db.get_meta(conn, library_db.DATABASE_ID) == given

    backup = library_db.backup_to(conn, tmp_path / "backup.db")

    copy = sqlite3.connect(f"file:{backup}?mode=ro", uri=True)
    meta = dict(copy.execute("SELECT key, value FROM meta").fetchall())
    copy.close()
    assert meta[library_db.DATABASE_ID] == given
    assert meta["store_id"] != library_db.get_meta(conn, "store_id")


# --- a render that lands after its pack was deleted ---
#
# The thumbnail backfill does not take the library lock, so Delete Pack
# can remove a pack while one of its models is still rendering. The
# cascade that frees the pack's pictures has already run by the time the
# render lands, and thumbnails.db has no foreign key back to `models` -
# so the late write used to stay, and the next model filed under the
# freed id showed the deleted one's picture for good.


def test_a_thumbnail_for_a_deleted_model_is_not_kept(tmp_path):
    appdata = tmp_path / "config"
    conn = _open(appdata)
    pack_id, models = _pack(conn, appdata, "Doomed", models=1)
    library_db.delete_pack(conn, pack_id)

    assert library_db.record_thumbnail(conn, models[0], b"picture of Doomed") is False
    assert library_db.replace_thumbnail(conn, models[0], b"picture of Doomed") is False

    assert library_db.count_orphaned_images(conn) == 0


def test_a_failure_for_a_deleted_model_is_not_recorded(tmp_path):
    """It used to raise FOREIGN KEY constraint failed, out of the
    backfill's loop."""
    appdata = tmp_path / "config"
    conn = _open(appdata)
    pack_id, models = _pack(conn, appdata, "Doomed", models=1)
    library_db.delete_pack(conn, pack_id)

    library_db.record_thumbnail_failure(conn, models[0], "render_error", "its file was deleted")

    assert conn.execute("SELECT COUNT(*) FROM thumbnail_failures").fetchone()[0] == 0


def test_a_late_render_does_not_hand_its_picture_to_the_next_model(tmp_path):
    """The whole way, end to end: the newest pack is the one the
    backfill is busy with, and it holds the highest ids - exactly the ones
    the next model filed takes."""
    appdata = tmp_path / "config"
    conn = _open(appdata)
    _pack(conn, appdata, "Kept", models=1)
    doomed_id, doomed_models = _pack(conn, appdata, "Doomed", models=1)
    library_db.delete_pack(conn, doomed_id)
    library_db.record_thumbnail(conn, doomed_models[0], b"picture of Doomed")

    _next_id, next_models = _pack(conn, appdata, "Next", models=1)

    assert next_models == doomed_models  # the id really is reused
    assert library_db.get_thumbnail_data(conn, next_models[0]) is None
    assert set(next_models) <= _missing(conn)


def test_a_live_model_still_gets_its_thumbnail(tmp_path):
    appdata = tmp_path / "config"
    conn = _open(appdata)
    _pack_id, models = _pack(conn, appdata, "Live", models=1)

    assert library_db.record_thumbnail(conn, models[0], b"first") is True
    assert library_db.record_thumbnail(conn, models[0], b"second") is False  # never redone
    assert library_db.replace_thumbnail(conn, models[0], b"turned") is True
    assert library_db.get_thumbnail_data(conn, models[0]) == b"turned"


# --- whether a model is drawn, asked of many ---

#: A join into `thumbnails` that does not go through idx_thumbnails_present.
_UNINDEXED_JOIN = re.compile(r"JOIN\s+(?:images\.)?thumbnails\b(?!\s+(?:\w+\s+)?INDEXED BY idx_thumbnails_present\b)")

#: Joins that may probe `thumbnails` by rowid, and why: each reads one
#: pack's models, or one model per pack of a page, so its cost is that
#: pack's, never the library's.
ONE_PACK = {
    "get_first_thumbnailed_model_id": "one pack's models, to its first drawn one",
    "thumbnailed_models": "one pack's models, for the cover picker",
    "pack_list_stats": "a page of packs, each to its first drawn model",
    "pack_merge_stats": "the packs a merge names",
    "models_shown_for_deletion": "one pack's models, or one folder of it",
    "list_models_with_marks": "one pack's models, for its page",
    "picture_in": "one folder of one pack, to its first drawn model",
}


def _sql_by_owner(node: ast.AST, owner: str) -> Iterator[tuple[str, str]]:
    """(function or module-level name, string) for every string in the
    code under `node`; a bare string statement, a docstring, is no SQL."""
    for child in ast.iter_child_nodes(node):
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
            yield from _sql_by_owner(child, child.name)
        elif isinstance(child, ast.Assign) and isinstance(node, ast.Module) and isinstance(child.targets[0], ast.Name):
            yield from _sql_by_owner(child, child.targets[0].id)
        elif isinstance(child, ast.Expr) and isinstance(child.value, ast.Constant):
            continue
        elif isinstance(child, ast.Constant) and isinstance(child.value, str):
            yield owner, child.value
        else:
            yield from _sql_by_owner(child, owner)


def test_every_join_into_thumbnails_over_a_library_goes_through_the_index():
    """A rowid probe into `thumbnails` lands on a page of pictures' bytes:
    one per model of a library is gigabytes read to learn which models are
    drawn, which idx_thumbnails_present answers in a fraction. The sorting
    of shared pictures was the one reader that forgot it, before every
    round of every backfill pass."""
    package = Path(omnichest3d.__file__).parent
    unindexed = {
        owner
        for path in package.rglob("*.py")
        for owner, sql in _sql_by_owner(ast.parse(path.read_text()), path.stem)
        if _UNINDEXED_JOIN.search(sql)
    }

    assert sorted(unindexed - set(ONE_PACK)) == []
    assert sorted(set(ONE_PACK) - unindexed) == [], "goes through the index now: take it off ONE_PACK"


def test_the_join_check_tells_a_join_through_the_index_from_one_without():
    """The guard's own guard: a pattern that matched nothing would pass
    for ever."""
    assert _UNINDEXED_JOIN.search("FROM models m JOIN images.thumbnails t ON t.model_id = m.id")
    assert _UNINDEXED_JOIN.search("LEFT JOIN thumbnails ON thumbnails.model_id = m.id")
    assert not _UNINDEXED_JOIN.search("JOIN images.thumbnails t INDEXED BY idx_thumbnails_present ON t.model_id = m.id")
    assert not _UNINDEXED_JOIN.search("LEFT JOIN thumbnails INDEXED BY idx_thumbnails_present ON x")
