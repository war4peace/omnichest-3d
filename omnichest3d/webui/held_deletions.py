"""Delete now: a download the library already holds, deleted from the
pre-check page instead of by the next run - and Delete…, a lone picture
nobody wants or a file the tool can't use.

WHAT IT DELETES, AND ON WHAT EVIDENCE. The two kinds the *Already in
library* table holds, each on the evidence a run would use, and two kinds
from *Attention required*:

- A download CONTAINED in a pack is proven first, by the run's own
  `containment.prove_contained` - the archive decompressed once, every
  file's SHA-256 found in the pack as it is on disk now - and deleted only
  if every file is. One not proven and it is kept, and the row says which.
  The same thing a run does, sooner.
- The very archive a pack was made from, which cannot be proven, only with
  the operator's confirmation - the pop-up that says nothing in it was
  proven file by file. Asked again first whether its bytes are still the
  ones that pack was made from (`check_already_in_library`, a cache lookup
  unless the file changed), so a download replaced since the pre-check is
  not deleted on an answer about the one before it. The confirmation is of
  the archive: each picture beside it is seen in the pack first, and copied
  in if the pack lacks it.
- A lone picture or clip that belongs to no download, from its *Attention
  required* row, only with the operator's confirmation - the pop-up shows
  the picture, which is the whole of the evidence. Asked first whether it is
  still the file the pre-check saw, by its size, so one still arriving under
  that name is not deleted half-way.
- An Unrecognized item, a file the tool can't use, the same way: the pop-up
  shows its name and size, and its size is asked again.

An archive goes with the pictures and clips beside it, as a run takes
them, and each deletion is written to `omnichest3d.deletions`
(deletions.py), which is where a deletion made from the WebUI is
recorded: a line before the first file goes, saying what goes and why,
and one after. The download's entries in the choice files are forgotten, and
its volumes' for a set the scan joined, as a run forgets a download it
has deleted (planning/spent_choices.py).

WHY A QUEUE OF ITS OWN, AND NOT A JOB SLOT. The pipeline slot holds the
pre-check report the page is drawn from, and a job started there would
replace it - every box on the page would stop answering. A proof is
seconds to minutes (Ramiro and Mubaro, 1.66 GB: 38 s), and an operator
with five such downloads presses five buttons, so the requests queue and
one worker takes them in turn. Each takes the library lock for as long
as it runs, so a run cannot start in the middle of a proof and delete
the same file out from under it, and a folder mover cannot make the pack
look changed half-way through reading it.

WHY THE ANSWERS ARE KEPT HERE AND NOT WRITTEN INTO THE REPORT. The
report is edited by every box on the page, each a read-modify-write of
the one payload; a worker thread writing into it as well would lose one
edit or the other whenever they met. So the row asks this module what
became of its download, and so does the Run confirmation. Each answer is
kept against the pre-check it was asked from (its `generated_at`), so a
later pre-check - which no longer lists a deleted download at all -
starts from nothing. Nothing here survives a restart, and nothing needs
to: the file is gone or it is not, and the next pre-check says which.
"""

from __future__ import annotations

import logging
import threading
from collections import deque
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from omnichest3d import library_db, locked_leftovers
from omnichest3d.config import Config
from omnichest3d.discovery.models import IntakeUnit
from omnichest3d.deletions import log as deletions_log
from omnichest3d.deletions import remove_file, remove_tree
from omnichest3d.execution import containment, library_moves, pictures_beside
from omnichest3d.execution.archive_tools import effective_timeout_seconds
from omnichest3d.naming.marketing_strings import load_with_override
from omnichest3d.paths import ensure_within
from omnichest3d.planning import spent_choices
from omnichest3d.planning.library_match import check_already_in_library
from omnichest3d.report.models import IntakeUnitPlan, NeedsAttentionReason, deleted_as_already_held
from omnichest3d.report.render import deletable_picture, deletable_unrecognized
from omnichest3d.webui import library_lock as library_lock_mod
from omnichest3d.webui.library_lock import LibraryLock

logger = logging.getLogger(__name__)

QUEUED = "queued"
CHECKING = "checking"
DELETED = "deleted"
KEPT = "kept"
FAILED = "failed"


@dataclass(frozen=True)
class DeletionState:
    """What has become of one download's Delete now, in words for its row."""

    status: str
    message: str
    #: The pre-check this was asked from - see the module docstring.
    report_at: datetime

    @property
    def working(self) -> bool:
        """Still waiting its turn or being proven: the row keeps asking."""
        return self.status in (QUEUED, CHECKING)


@dataclass(frozen=True)
class _Request:
    plan: IntakeUnitPlan
    report_at: datetime
    #: Who pressed it, for the deletion log.
    who: str


def can_be_deleted_now(plan: IntakeUnitPlan) -> bool:
    """Whether Delete now is offered for this row: one of the three kinds
    above, with nothing else wrong with it, and not in a pack set - whose
    set is held for as long as it is here."""
    return deleted_as_already_held(plan) or needs_confirmation(plan)


def needs_confirmation(plan: IntakeUnitPlan) -> bool:
    """The kinds nothing can be proven of, whose button asks first."""
    return is_the_packs_archive(plan) or is_alone(plan)


def is_alone(plan: IntakeUnitPlan) -> bool:
    """A lone picture or clip, or an Unrecognized item: a file left alone,
    whose button is Delete…"""
    return deletable_picture(plan) or deletable_unrecognized(plan)


def is_the_packs_archive(plan: IntakeUnitPlan) -> bool:
    """The archive a pack was made from: the one kind with a "Delete in
    the run" box as well."""
    return (
        plan.needs_attention_reasons == [NeedsAttentionReason.ALREADY_IN_LIBRARY]
        and plan.same_archive is not None
        and not plan.pack_set
    )


class DownloadDeletions:
    """The Delete now queue: one worker, started on the first request and
    ending when the queue is empty."""

    def __init__(self, config: Config, library_lock: LibraryLock) -> None:
        self._config = config
        self._library_lock = library_lock
        self._mutex = threading.Lock()
        self._queue: deque[_Request] = deque()
        self._states: dict[str, DeletionState] = {}
        self._worker: threading.Thread | None = None

    def states_for(self, report_at: datetime) -> dict[str, DeletionState]:
        """unit_id -> what has become of it, for the pre-check made at
        `report_at` only."""
        with self._mutex:
            return {unit_id: state for unit_id, state in self._states.items() if state.report_at == report_at}

    def state_of(self, unit_id: str, report_at: datetime) -> DeletionState | None:
        return self.states_for(report_at).get(unit_id)

    def request(self, plan: IntakeUnitPlan, *, report_at: datetime, who: str) -> DeletionState:
        """Queue this download's deletion and return its state. A second
        press while the first is still working, or after it deleted the
        download, changes nothing; one after a Kept or a failure tries
        again."""
        unit_id = plan.unit.unit_id
        with self._mutex:
            current = self._states.get(unit_id)
            if (
                current is not None
                and current.report_at == report_at
                and current.status in (QUEUED, CHECKING, DELETED)
            ):
                return current
            # Answers about an earlier pre-check's downloads are nobody's
            # business once a new one is on the page.
            stale = [uid for uid, other in self._states.items() if other.report_at != report_at and not other.working]
            for other_id in stale:
                del self._states[other_id]
            ahead = len(self._queue) + sum(1 for other in self._states.values() if other.status == CHECKING)
            state = DeletionState(QUEUED, "Waiting its turn…" if ahead else "Starting…", report_at)
            self._states[unit_id] = state
            self._queue.append(_Request(plan, report_at, who))
            if self._worker is None or not self._worker.is_alive():
                self._worker = threading.Thread(target=self._work, daemon=True, name="delete-now")
                self._worker.start()
            return state

    @property
    def busy(self) -> bool:
        """Whether a download is being deleted now, or waits its turn."""
        worker = self._worker
        return worker is not None and worker.is_alive()

    def wait(self, timeout: float = 30.0) -> bool:
        """Block until the queue is empty. For tests; True when it is."""
        worker = self._worker
        if worker is not None:
            worker.join(timeout)
            return not worker.is_alive()
        return True

    def _set(self, request: _Request, status: str, message: str) -> None:
        with self._mutex:
            self._states[request.plan.unit.unit_id] = DeletionState(status, message, request.report_at)

    def _work(self) -> None:
        while True:
            with self._mutex:
                if not self._queue:
                    self._worker = None
                    return
                request = self._queue.popleft()
            try:
                status, message = self._one(request)
            except Exception as exc:  # noqa: BLE001 - one download's failure is that download's
                logger.exception("Delete now failed for %s", request.plan.unit.display_name)
                self._log(request, "could not delete", str(exc), warning=True)
                status, message = FAILED, f"Not deleted: {exc}"
            self._set(request, status, message)

    def _log(self, request: _Request, did: str, detail: str, *, warning: bool = False) -> None:
        """Every press ends with a line in the deletions log, whatever
        came of it, as Delete Pack's do (deletions.py): a download still in
        stl_dl after a press is explained there as well as on its row."""
        (deletions_log.warning if warning else deletions_log.info)(
            "%s %s the download “%s”: %s", request.who, did, request.plan.unit.display_name, detail
        )

    def _one(self, request: _Request) -> tuple[str, str]:
        blocked_by = self._library_lock.take(library_lock_mod.DOWNLOAD_DELETION)
        if blocked_by is not None:
            self._log(request, "could not delete", f"the library was busy ({blocked_by})", warning=True)
            return FAILED, (
                f"Not deleted: another task is working on the library ({blocked_by}). "
                "Press the button again when that task is done."
            )
        try:
            conn = library_db.connect(self._config.database_path)
            try:
                if deleted_as_already_held(request.plan):
                    return self._prove_then_delete(conn, request)
                if deletable_picture(request.plan):
                    return self._delete_alone(request, "you confirmed that no download needs this file")
                if deletable_unrecognized(request.plan):
                    return self._delete_alone(request, "you confirmed that the tool can't use this file")
                return self._delete_as_confirmed(conn, request)
            finally:
                conn.close()
        finally:
            self._library_lock.release(library_lock_mod.DOWNLOAD_DELETION)

    def _prove_then_delete(self, conn, request: _Request) -> tuple[str, str]:
        plan = request.plan
        verdict = plan.content_verdict
        pack = verdict.pack
        self._set(request, CHECKING, "Checking every file by SHA-256…")
        proof = containment.prove_contained(
            conn,
            plan.unit,
            pack.pack_id,
            Path(pack.stl_out_path),
            timeout_seconds=effective_timeout_seconds(
                self._config.extraction_timeout_seconds, verdict.compared_bytes
            ),
        )
        if not proof.proven:
            self._log(request, "kept", f"not proven to be in the pack “{pack.name}” - {proof.why}")
            return KEPT, f"Kept: {proof.why}."
        held = "the one file is" if proof.files == 1 else f"all {proof.files} files are"
        return self._delete(request, f"{held} in the pack “{pack.name}”, confirmed by SHA-256")

    def _delete_as_confirmed(self, conn, request: _Request) -> tuple[str, str]:
        plan = request.plan
        pack = plan.same_archive
        self._set(request, CHECKING, "Checking whether the archive has changed…")
        match = check_already_in_library(plan.unit, conn)
        if not match.matched or match.pack_id != pack.pack_id:
            self._log(request, "kept", f"it is no longer the archive the pack “{pack.name}” was made from")
            return KEPT, (
                f"Kept: the download changed after Prepare, and is no longer the archive “{pack.name}” was made from. "
                "Press Prepare again."
            )
        try:
            pictures = pictures_beside.see_them_in_the_pack(
                conn,
                plan.unit,
                pack.pack_id,
                load_with_override(self._config.config_path),
                copy=lambda source, final: self._copy_into_the_pack(request, source, final),
            )
        except (RuntimeError, OSError) as exc:
            self._log(request, "kept", f"the pictures beside it could not be seen in the pack: {exc}", warning=True)
            return KEPT, f"Kept: {exc}."
        put = f"; {pictures.describe()}" if pictures.describe() else ""
        return self._delete(
            request,
            f"you confirmed that the pack “{pack.name}” was made from this archive, "
            f"and the files were not compared one by one{put}",
        )

    def _copy_into_the_pack(self, request: _Request, source: Path, final: Path) -> None:
        self._log(request, "is adding", f"{source.name} to the pack, as {final}")
        with library_moves.in_hand(self._config.config_path, final) as making:
            library_moves.copy_in(source, final, making=making)

    def _delete_alone(self, request: _Request, why: str) -> tuple[str, str]:
        """A lone picture or an Unrecognized item, once its size says it
        is still the file Prepare saw."""
        (source,) = request.plan.unit.sources
        self._set(request, CHECKING, "Checking whether the file has changed…")
        path = ensure_within(source.path, self._config.stl_dl_path, action="delete", root_label="the download folder")
        try:
            size = path.stat().st_size
        except OSError as exc:
            reason = exc.strerror or str(exc)
            self._log(request, "could not delete", f"{path.name}: {reason}", warning=True)
            return FAILED, f"Not deleted. {path.name} could not be read: {reason}. Press Prepare again."
        if size != source.size_bytes:
            self._log(request, "kept", f"it changed after the pre-check ({source.size_bytes} bytes, now {size})")
            return KEPT, (
                "Kept: the file changed after Prepare, and may still be arriving. Press Prepare again."
            )
        return self._delete(request, why)

    def _delete(self, request: _Request, why: str) -> tuple[str, str]:
        """The archive, then the pictures and clips beside it. The first
        failure stops it and says what is left.

        **What is about to go, and why, is logged BEFORE the first
        removal**, as a run journals each deletion before it makes it
        (runner._delete_source). Written only after, a kill between the
        unlink and the line left a download gone with nothing anywhere
        saying who removed it or why. Written first, the worst case is a
        line for a download that is still there, and the next pre-check
        lists it again."""
        unit = request.plan.unit
        doomed = [
            ensure_within(raw, self._config.stl_dl_path, action="delete", root_label="the download folder")
            for raw in (
                *(s.path for s in unit.sources),
                *(s.file.path for s in (*unit.cover_images, *unit.cover_videos)),
            )
        ]
        self._log(request, "is deleting", f"{', '.join(path.name for path in doomed)} from stl_dl - {why}")
        gone: list[str] = []
        for path in doomed:
            try:
                # Each removed again while the share shows another copy of
                # it, the same size and time; a different file of the same
                # name stays, and is logged.
                removal = (
                    remove_tree(path, whole=True) if path.is_dir() and not path.is_symlink() else remove_file(path)
                )
                if removal.locked and removal.done:
                    # Kept for a handle still open elsewhere: goes by itself,
                    # and the folder with it.
                    locked_leftovers.remember(self._config.config_path, path)
                elif removal.only_different:
                    self._log(request, "deleted", f"{path.name}, but {removal.describe()}", warning=True)
                elif not removal.gone:
                    raise OSError(removal.describe())
            except OSError as exc:
                reason = exc.strerror or str(exc)
                if not gone:
                    self._log(request, "could not delete", f"{path.name}: {reason}", warning=True)
                    return FAILED, f"Not deleted. {path.name} could not be: {reason}."
                # The archive is gone, so what was chosen for it is spent.
                self._forget(unit)
                went = ", ".join(gone)
                self._log(request, "only partly deleted", f"{went} went, {path.name} did not: {reason}", warning=True)
                return FAILED, f"Partly deleted. {', '.join(gone)} went, but {path.name} could not be: {reason}."
            gone.append(path.name)
        self._forget(unit)
        self._log(request, "deleted", f"{', '.join(gone)} from stl_dl")
        return DELETED, f"Deleted: {why}."

    def _forget(self, unit: IntakeUnit) -> None:
        """What was typed or chosen for the download - on the volumes'
        own rows too, for a set the scan joined - exactly as a run forgets
        it once the download is gone (planning/spent_choices.py)."""
        spent = spent_choices.spent_ids(unit.unit_id, (source.path for source in unit.sources))
        for what, count in spent_choices.forget(self._config.config_path, spent):
            logger.info("forgot %d %s of the download “%s”, now deleted", count, what, unit.display_name)
