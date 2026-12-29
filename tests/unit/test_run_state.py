import os

from omnichest3d.execution.run_state import (
    RunMeta,
    UnitRecord,
    now_iso,
    read_current_run_pointer,
    read_run_meta,
    write_current_run_pointer,
    write_run_meta,
)


def test_write_and_read_run_meta_roundtrip(tmp_path):
    meta = RunMeta(
        run_id="run-1",
        status="in_progress",
        started_at=now_iso(),
        units=[
            UnitRecord(
                unit_id="u1",
                display_name="Pack A",
                kind="single_archive",
                sources=["/stl_dl/Pack A.zip"],
                destination_path="/stl_tmp/Pack A",
            )
        ],
    )
    write_run_meta(tmp_path, meta)

    loaded = read_run_meta(tmp_path, "run-1")
    assert loaded is not None
    assert loaded.run_id == "run-1"
    assert loaded.status == "in_progress"
    assert len(loaded.units) == 1
    assert loaded.units[0].display_name == "Pack A"
    assert loaded.units[0].outcome == "pending"


def test_read_missing_run_meta_returns_none(tmp_path):
    assert read_run_meta(tmp_path, "no-such-run") is None


def test_pointer_roundtrip(tmp_path):
    assert read_current_run_pointer(tmp_path) is None
    write_current_run_pointer(tmp_path, "run-42")
    assert read_current_run_pointer(tmp_path) == "run-42"


def test_meta_write_is_atomic_overwrite(tmp_path):
    meta = RunMeta(run_id="run-1", status="in_progress", started_at=now_iso())
    write_run_meta(tmp_path, meta)
    meta.status = "completed"
    write_run_meta(tmp_path, meta)

    loaded = read_run_meta(tmp_path, "run-1")
    assert loaded.status == "completed"


# --- A process known by its start too ---


def test_a_process_is_known_by_its_number_and_its_start():
    """In a container every start gives out the same low numbers, so a
    later process with the run's number is not the run's."""
    from tests.unit.other_process import another_omnichest3d
    from omnichest3d.execution.run_state import RunMeta, an_omnichest3d_process, cut_off, process_started

    assert isinstance(process_started(os.getpid()), int)
    other = another_omnichest3d()
    try:
        started = process_started(other.pid)
        # Its start, after this one's: the field that tells processes apart.
        assert started > process_started(os.getpid())
        assert an_omnichest3d_process(other.pid, started)
        assert an_omnichest3d_process(other.pid)
        assert not an_omnichest3d_process(other.pid, started + 1)
        meta = {"run_id": "r1", "status": "in_progress", "started_at": "2026-12-17T20:00:00+00:00", "pid": other.pid}
        assert not cut_off(RunMeta(**meta, pid_started=started))
        assert cut_off(RunMeta(**meta, pid_started=started + 1))
        # A meta written before the start was recorded goes by the number.
        assert not cut_off(RunMeta(**meta))
    finally:
        other.kill()
        other.wait()
    assert process_started(other.pid) is None


def test_the_start_is_written_and_read_back(tmp_path):
    from omnichest3d.execution.run_state import RunMeta

    meta = RunMeta(run_id="r1", status="in_progress", started_at="now", pid=7, pid_started=12345)

    assert RunMeta.from_dict(meta.to_dict()).pid_started == 12345
    assert RunMeta.from_dict({k: v for k, v in meta.to_dict().items() if k != "pid_started"}).pid_started is None


def test_a_record_in_hand_is_cut_off_when_its_number_belongs_to_a_later_process(tmp_path):
    """The same for what is done on the shares (execution/in_hand.py)."""
    import json

    from tests.unit.other_process import another_omnichest3d
    from omnichest3d.execution import in_hand
    from omnichest3d.execution.run_state import process_started

    record = in_hand.write_down(tmp_path, "moves", {"what": "a copy"})
    entry = json.loads(record.read_text())
    assert (entry["pid"], entry["started"]) == (os.getpid(), process_started(os.getpid()))
    other = another_omnichest3d()
    try:
        started = process_started(other.pid)
        record.write_text(json.dumps({**entry, "pid": other.pid, "started": started}))
        assert list(in_hand.cut_off(tmp_path, "moves", {"what": str})) == []
        record.write_text(json.dumps({**entry, "pid": other.pid, "started": started + 1}))
        assert [found for found, _ in in_hand.cut_off(tmp_path, "moves", {"what": str})] == [record]
        record.write_text(json.dumps({**{k: v for k, v in entry.items() if k != "started"}, "pid": other.pid}))
        assert list(in_hand.cut_off(tmp_path, "moves", {"what": str})) == []
    finally:
        other.kill()
        other.wait()
