"""Destination folder name/path resolution for an intake unit.

Applies naming rules 2 (filler chars -> spaces), 3 (marketing-string
stripping), 7 (generated-timestamp stripping), 8 (emoji stripping), 9
(trailing "stl"/"stls" suffix stripping), 10 (embedded
archive-format-word stripping), 11 (duplicated-title collapsing), 12
(trailing Windows-duplicate "(N)" suffix stripping) and 13 (trailing
upload-id stripping) to the unit's raw display_name to produce its
destination folder name — reused as-is for both the folder the run
extracts into, inside its own folder in stl_tmp, and the stl_out
categorized destination (one canonical location, one name,
architecture.md "Categorization"). Rule 4 (extract-flat-then-compact) is
an execution-time concern, not a naming-resolution one — this module only
decides target folder NAMEs and paths, not what ends up inside them.

A name the operator typed into the pre-check
(planning/name_overrides.py) short-circuits the whole chain — see
resolve_destination's `override`.

Whatever the chain produces, the resulting folder name is never
degenerate - never empty, "." or ".." - since all three make the
destination path the share root itself or its parent rather than a folder
inside it. See _is_degenerate below.
"""

from __future__ import annotations

from pathlib import Path

from omnichest3d.constants import UNSORTED_CATEGORY_NAME
from omnichest3d.discovery.models import IntakeUnit
from omnichest3d.naming.marketing_strings import MarketingStringDB
from omnichest3d.naming.sanitize import pack_key
from omnichest3d.naming.windows import windows_name
from omnichest3d.report.models import DestinationPlan


def _is_degenerate(name: str) -> bool:
    """A folder name that must never reach a path join. Empty (or
    whitespace-only) makes `root / name` equal to `root` itself; "." does
    the same; ".." makes it the root's PARENT - the directory that may
    hold stl_dl, stl_tmp and stl_out. All three are reachable from the
    strip chain: "@Paper_3D_STL" and "7z" reduce to "", "-.-" and "+.+"
    reduce to ".", "_.._" reduces to "..".
    """
    stripped = name.strip()
    return not stripped or stripped in (".", "..")


def resolve_destination(
    unit: IntakeUnit,
    stl_out_root: Path,
    marketing_db: MarketingStringDB,
    override: str | None = None,
    category: str | None = None,
) -> tuple[DestinationPlan, list[str]]:
    """Returns (DestinationPlan, notes) — notes record which marketing
    strings/generated timestamps/emoji/embedded archive-format words/
    duplicated title text/trailing stl-suffix/trailing Windows-duplicate
    suffix were stripped, for IntakeUnitPlan.notes.

    `override` is a name the operator typed into the pre-check
    (planning/name_overrides.py). It REPLACES the chain's answer rather
    than being fed through it: the whole chain exists to guess what a
    vendor meant by a filename, and a person who has typed a name is no
    longer guessing. Its notes go with it for the same reason - "stripped
    the marketing string X" describes a name that is no longer the one
    being used.

    The caller is expected to have validated the override
    (name_overrides.clean does it on both the write and the read path);
    the degenerate guard below still applies to it, so this function's
    "the folder name is never degenerate" invariant holds no matter what
    reaches it.

    `category` is one the operator chose in the pre-check
    (planning/pack_categories.py), and it only changes the stl_out half:
    the run's folder in `stl_tmp` is flat and has no categories, so the
    extraction folder is the same wherever the pack is headed. None - or anything degenerate,
    for the same reason as the name - files into `_UNSORTED`, which is
    where every pack went before categories could be chosen here.
    """
    resolved = pack_key(unit.display_name, marketing_db)
    folder_name = resolved.name
    notes: list[str] = list(resolved.notes)
    hand_set = False

    typed = (override or "").strip()
    if typed and not _is_degenerate(typed):
        hand_set = True
        if typed != folder_name:
            notes = [f"You typed this name. The proposed name was “{folder_name}”."]
        folder_name = typed

    if _is_degenerate(folder_name):
        # Fall back to the raw, pre-sanitization name. It is not
        # guaranteed collision-free the way a synthetic
        # `unnamed-<unit_id>` would be, but a collision surfaces as an
        # ordinary, already-handled DESTINATION_COLLISION_STL_OUT, whereas
        # an opaque synthetic name is unrecognizable to the admin who has
        # to deal with it. It is only ever the automatic answer: the
        # operator can type over it in the pre-check, which is the real
        # fix for a name the rules cannot get right. The synthetic second
        # fallback exists so "folder_name is never degenerate" holds
        # unconditionally rather than assuming no real filename can be
        # blank; planning/collision.py and execution/categorize.py guard
        # the same invariant again at the point of use. Without what
        # Windows drops from the end, as the chain's own last step: `...`
        # is no folder to keep; and as Windows can hold it, as the chain's
        # last step makes it.
        fallback = unit.display_name.strip().rstrip(" .")
        if fallback:
            fallback = windows_name(fallback)
        if _is_degenerate(fallback):
            fallback = f"unnamed-{unit.unit_id[:8]}"
            said = (
                f"Neither the naming rules nor the download's own name gave a usable name, "
                f"so the pack is called “{fallback}”."
            )
        else:
            said = f"The naming rules left no usable name, so the pack keeps the download's name, “{fallback}”."
        # In place of the rules' own notes: what they removed is back.
        notes = [said]
        folder_name = fallback

    filed_in = (category or "").strip()
    if _is_degenerate(filed_in):
        filed_in = UNSORTED_CATEGORY_NAME
    plan = DestinationPlan(
        stl_tmp_folder_name=folder_name,
        stl_out_path=stl_out_root / filed_in / folder_name,
        hand_set=hand_set,
    )
    return plan, notes
