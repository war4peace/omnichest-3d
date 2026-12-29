"""A pack's size on disk: the sum of the content index, unknown until a pass
has finished the pack, kept on the pack's row by every writer of the index
and read from there by both the list's stats and the Size sort."""

from pathlib import Path

from omnichest3d import library_db
from omnichest3d.execution.content_index import index_pack
from omnichest3d.execution.pack_scan import scan_pack
from omnichest3d.execution.run_state import UnitRecord


def _conn(tmp_path):
    conn = library_db.connect(tmp_path / "config")
    library_db.initialize_schema(conn)
    return conn


def _pack(conn, tmp_path, name, files: dict[str, bytes]) -> tuple[int, Path]:
    """A recorded pack whose folder holds exactly `files`."""
    dest = tmp_path / "stl_out" / "_UNSORTED" / name
    for relative_path, data in files.items():
        (dest / relative_path).parent.mkdir(parents=True, exist_ok=True)
        (dest / relative_path).write_bytes(data)
    record = UnitRecord(
        unit_id=f"unit-{name}",
        display_name=name,
        kind="single_archive",
        sources=[f"/stl_dl/{name}.zip"],
        destination_path=str(dest),
        outcome="extracted",
        marketing_strings_db_version=1,
    )
    return library_db.record_accepted_unit(conn, "run-1", record, scan_pack(dest)), dest


def _size(conn, pack_id):
    return library_db.pack_list_stats(conn, [pack_id])[pack_id]["size_bytes"]


def _names(conn, sort):
    return [row["display_name"] for row in library_db.search_packs(conn, sort=sort)[0]]


def test_a_pack_is_the_size_of_every_file_it_holds_but_the_tools_own_renders(tmp_path):
    """Instructions and pictures count - they are what the pack holds -
    and a `_img_` render the tool made does not, by the content index's
    own rule. The models alone would have said 300."""
    conn = _conn(tmp_path)
    pack_id, dest = _pack(
        conn,
        tmp_path,
        "dragon",
        {
            "body.stl": b"x" * 200,
            "parts/wing.stl": b"x" * 100,
            "instructions.pdf": b"x" * 50,
            "_img_/body.jpg": b"x" * 7,
        },
    )
    index_pack(conn, pack_id, dest)

    assert _size(conn, pack_id) == 350


def test_a_pack_no_pass_has_finished_has_no_size_rather_than_a_small_one(tmp_path):
    """A pass commits its rows as it goes, so a pack mid-pass has a sum -
    of some of its files. Unknown, not wrong."""
    conn = _conn(tmp_path)
    never, _ = _pack(conn, tmp_path, "never", {"a.stl": b"x" * 10})
    halfway, _ = _pack(conn, tmp_path, "halfway", {"a.stl": b"x" * 10, "b.stl": b"x" * 20})
    library_db.write_pack_files(
        conn, halfway, [library_db.IndexedFile("a.stl", 10, 0, 0, b"\0" * 32)]
    )

    assert _size(conn, never) is None
    assert _size(conn, halfway) is None


def test_an_indexed_pack_with_no_files_is_zero_not_unknown(tmp_path):
    conn = _conn(tmp_path)
    pack_id, _ = _pack(conn, tmp_path, "empty", {})
    library_db.mark_pack_indexed(conn, pack_id)

    assert _size(conn, pack_id) == 0


def test_sorting_by_size_puts_the_unknown_ones_last_in_both_directions(tmp_path):
    """Largest first by default, like Models. Smallest first must not open
    on the packs an import has not indexed yet - there is no order among
    unknowns worth leading with."""
    conn = _conn(tmp_path)
    for name, size in (("small", 10), ("large", 1000), ("middle", 100)):
        pack_id, dest = _pack(conn, tmp_path, name, {"a.stl": b"x" * size})
        index_pack(conn, pack_id, dest)
    _pack(conn, tmp_path, "unknown", {"a.stl": b"x" * 5000})

    assert _names(conn, "size") == ["large", "middle", "small", "unknown"]
    assert _names(conn, "-size") == ["small", "middle", "large", "unknown"]


def test_equal_sizes_still_page_in_a_fixed_order(tmp_path):
    """The p.id tiebreak every sort ends in, which is what keeps a pack
    from appearing in two chunks while another is never shown."""
    conn = _conn(tmp_path)
    ids = []
    for name in ("b", "a", "c"):
        pack_id, dest = _pack(conn, tmp_path, name, {"a.stl": b"x" * 10})
        index_pack(conn, pack_id, dest)
        ids.append(pack_id)

    first = [row["id"] for row in library_db.search_packs(conn, sort="size", limit=2, offset=0)[0]]
    rest = [row["id"] for row in library_db.search_packs(conn, sort="size", limit=2, offset=2)[0]]
    assert first + rest == sorted(ids)


def test_the_stats_and_the_sort_read_the_kept_size_and_never_the_index(tmp_path):
    """Summed per pack where it was read, every page and every scrolled
    chunk of the Size sort added up the whole index - 1,035,034 rows and
    1.2 s on one library, against 0.05 s for the other sorts. The sort
    walks idx_packs_size instead, in both directions, with no sort of
    its own."""
    conn = _conn(tmp_path)
    pack_id, dest = _pack(conn, tmp_path, "dragon", {"a.stl": b"x"})
    index_pack(conn, pack_id, dest)
    statements = []
    conn.set_trace_callback(statements.append)
    library_db.pack_list_stats(conn, [pack_id])
    for sort in ("size", "-size"):
        library_db.search_packs(conn, sort=sort)
    conn.set_trace_callback(None)

    assert not [sql for sql in statements if "pack_files" in sql]
    sorted_by_size = [sql for sql in statements if "ORDER BY p.size_bytes" in sql]
    assert len(sorted_by_size) == 2
    for sql in sorted_by_size:
        plan = [row[3] for row in conn.execute("EXPLAIN QUERY PLAN " + sql)]
        assert any("USING INDEX idx_packs_size" in step for step in plan), (sql, plan)
        assert not any("TEMP B-TREE" in step for step in plan), (sql, plan)


def _kept(conn, pack_id):
    return conn.execute("SELECT size_bytes FROM packs WHERE id = ?", (pack_id,)).fetchone()[0]


def _rows_sum(conn, pack_id):
    return conn.execute(
        "SELECT COALESCE(SUM(size_bytes), 0) FROM pack_files WHERE pack_id = ?", (pack_id,)
    ).fetchone()[0]


def test_a_pack_s_size_is_stored_when_its_index_pass_finishes(tmp_path):
    """Not before: rows committed by a pass still running are some of the
    pack's files, and a size made of them is wrong and looks right."""
    conn = _conn(tmp_path)
    pack_id, _ = _pack(conn, tmp_path, "dragon", {"a.stl": b"x" * 10, "b.stl": b"x" * 20})
    library_db.write_pack_files(conn, pack_id, [library_db.IndexedFile("a.stl", 10, 0, 0, b"\0" * 32)])
    assert _kept(conn, pack_id) is None

    library_db.write_pack_files(conn, pack_id, [library_db.IndexedFile("b.stl", 20, 0, 0, b"\0" * 32)])
    library_db.mark_pack_indexed(conn, pack_id)

    assert _kept(conn, pack_id) == 30


def test_an_indexed_pack_s_size_follows_every_pass_that_changes_its_files(tmp_path):
    """Reconcile keeps an indexed pack's rows current as its files change,
    and a run copies a pack-set cover in after the pass (index_new_files).
    Each changes the size there and then, not at some later pass."""
    from omnichest3d.execution.content_index import index_new_files

    conn = _conn(tmp_path)
    pack_id, dest = _pack(conn, tmp_path, "dragon", {"a.stl": b"x" * 10, "b.stl": b"x" * 20})
    index_pack(conn, pack_id, dest)
    assert _kept(conn, pack_id) == 30

    (dest / "b.stl").write_bytes(b"x" * 25)
    (dest / "c.pdf").write_bytes(b"x" * 100)
    index_pack(conn, pack_id, dest)
    assert _kept(conn, pack_id) == 135

    (dest / "c.pdf").unlink()
    index_pack(conn, pack_id, dest)
    assert _kept(conn, pack_id) == 35

    (dest / "parts").mkdir()
    (dest / "a.stl").rename(dest / "parts" / "a.stl")
    index_pack(conn, pack_id, dest)
    assert _kept(conn, pack_id) == 35

    (dest / "cover.jpg").write_bytes(b"x" * 7)
    index_new_files(conn, pack_id, dest, ["cover.jpg"])
    assert _kept(conn, pack_id) == 42
    assert _size(conn, pack_id) == 42


def test_a_stopped_pass_over_an_indexed_pack_leaves_its_size_true_to_its_rows(tmp_path):
    """A stop flushes what it read and forgets what it found gone, and
    the pack keeps the date of the pass before: its size is what its rows
    now say, as the sum it replaced said."""
    import threading

    conn = _conn(tmp_path)
    pack_id, dest = _pack(conn, tmp_path, "dragon", {"a.stl": b"x" * 10, "b.stl": b"x" * 20})
    index_pack(conn, pack_id, dest)
    (dest / "b.stl").unlink()
    stop = threading.Event()
    stop.set()

    result = index_pack(conn, pack_id, dest, cancel=stop)

    assert not result.finished
    assert _kept(conn, pack_id) == _rows_sum(conn, pack_id) == 10


def test_a_merged_pack_is_the_size_of_the_packs_it_was_made_of(tmp_path):
    """Their rows are re-pointed, not read again. One pack no pass had
    finished leaves the merged pack without a size, as it leaves it
    without files_indexed_at: the next pass has files to read."""
    conn = _conn(tmp_path)

    def merge(name, sources):
        return library_db.merge_packs(
            conn,
            unit_id=name,
            display_name=name,
            stl_out_path=str(tmp_path / "stl_out" / name),
            source_names="[]",
            run_id="run-1",
            accepted_at="2026-10-12T00:00:00Z",
            print_technology=None,
            dest_manifest_hash=None,
            sources=[(pack_id, f"sub{pack_id}") for pack_id in sources],
            merged_by=None,
        ).pack_id

    first, first_dest = _pack(conn, tmp_path, "first", {"a.stl": b"x" * 10})
    second, second_dest = _pack(conn, tmp_path, "second", {"a.stl": b"x" * 20})
    unread, _ = _pack(conn, tmp_path, "unread", {"a.stl": b"x" * 40})
    third, third_dest = _pack(conn, tmp_path, "third", {"a.stl": b"x" * 80})
    for pack_id, dest in ((first, first_dest), (second, second_dest), (third, third_dest)):
        index_pack(conn, pack_id, dest)

    assert _kept(conn, merge("both", [first, second])) == 30
    assert _kept(conn, merge("partly", [third, unread])) is None


def test_a_pack_forgotten_a_step_at_a_time_keeps_a_size_true_to_its_rows(tmp_path):
    """A pack bigger than one step's budget loses its models and index
    rows over several steps, and is on the list until the last."""
    conn = _conn(tmp_path)
    pack_id, dest = _pack(
        conn, tmp_path, "big", {"a.stl": b"x" * 10, "b.pdf": b"x" * 20, "c.pdf": b"x" * 40, "d.pdf": b"x" * 80}
    )
    index_pack(conn, pack_id, dest)

    step = library_db.forget_next_of(conn, [pack_id], budget=3)

    assert step is not None and step.files == 2 and not step.forgotten
    assert _kept(conn, pack_id) == _rows_sum(conn, pack_id) < 150


def test_every_writer_of_the_index_keeps_the_size(tmp_path):
    """The size is only as true as the writers that keep it, and a new
    statement that inserts, updates or deletes `pack_files` rows without
    re-summing its pack would leave the list showing - and sorting by - a
    size the pack no longer has. Every function holding one calls
    keep_pack_size."""
    import ast
    import re

    package = Path(library_db.__file__).resolve().parents[1]
    writes = re.compile(r"\b(INSERT\s+(OR\s+\w+\s+)?INTO|UPDATE|DELETE\s+FROM)\s+pack_files\b", re.IGNORECASE)
    writers, forgetful = [], []
    for path in sorted(package.rglob("*.py")):
        source = path.read_text(encoding="utf-8")
        if not writes.search(source):
            continue
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.FunctionDef):
                body = ast.get_source_segment(source, node) or ""
                inner = [
                    ast.get_source_segment(source, n) or ""
                    for n in ast.walk(node)
                    if isinstance(n, ast.FunctionDef) and n is not node
                ]
                if writes.search(body) and not any(writes.search(segment) for segment in inner):
                    name = f"{path.relative_to(package)}:{node.name}"
                    writers.append(name)
                    if "keep_pack_size(" not in body and "PACK_SIZE_FROM_INDEX_SQL" not in body:
                        forgetful.append(name)

    assert forgetful == []
    # The ones there are today, so a writer the search stopped finding is
    # noticed too.
    assert set(writers) >= {
        "library_db/pack_files.py:write_pack_files",
        "library_db/pack_files.py:move_pack_files",
        "library_db/pack_files.py:forget_pack_files",
        "library_db/packs.py:merge_packs",
        "library_db/forget.py:_forget_part_of_pack",
    }, writers


def test_schema_51_keeps_the_size_of_every_pack_a_pass_has_finished(tmp_path):
    conn = _conn(tmp_path)
    indexed, dest = _pack(conn, tmp_path, "indexed", {"a.stl": b"x" * 10, "b.pdf": b"x" * 20})
    index_pack(conn, indexed, dest)
    empty, _ = _pack(conn, tmp_path, "empty", {})
    library_db.mark_pack_indexed(conn, empty)
    halfway, _ = _pack(conn, tmp_path, "halfway", {"a.stl": b"x" * 10})
    library_db.write_pack_files(conn, halfway, [library_db.IndexedFile("a.stl", 10, 0, 0, b"\0" * 32)])
    conn.execute("DROP INDEX idx_packs_size")
    conn.execute("ALTER TABLE packs DROP COLUMN size_bytes")
    conn.execute("PRAGMA user_version = 50")
    conn.commit()

    library_db.initialize_schema(conn)

    assert conn.execute("PRAGMA user_version").fetchone()[0] == library_db._SCHEMA_VERSION >= 51
    assert (_kept(conn, indexed), _kept(conn, empty), _kept(conn, halfway)) == (30, 0, None)
    names = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'")}
    assert "idx_packs_size" in names


def test_schema_37_gives_an_existing_database_the_index(tmp_path):
    conn = _conn(tmp_path)
    conn.execute("DROP INDEX idx_pack_files_pack_size")
    conn.execute("PRAGMA user_version = 36")
    conn.commit()

    library_db.initialize_schema(conn)

    assert conn.execute("PRAGMA user_version").fetchone()[0] == library_db._SCHEMA_VERSION >= 37
    names = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'")}
    assert "idx_pack_files_pack_size" in names
