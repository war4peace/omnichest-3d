"""What a thumbnail renderer returns, and why it returned nothing.

Every renderer in this package used to return `Image | None`, and a bare
None is the whole of the defect: of 8,642 models processed by the first
backfill, 1,480 produced no thumbnail and nothing in the log, the
database or the WebUI said why any one of them failed. The distinction a
human actually needs - *this file is not a model* vs. *this model failed
to render* - was unavailable at every layer.

WHY A RETURNED VALUE AND NOT A LOG CALL. A log call where a failure is
caught produces nothing: renders run in `spawn` worker processes
(execution/thumbnailing.py's _render_in_parallel) and configure_logging
is only ever called in the parent, so a worker's root logger has no
handlers and an effective level of WARNING. logger.debug and logger.info
from a worker are discarded outright; logger.error escapes only via
logging.lastResort as bare text with no timestamp, no logger name and no
model path. The reason has to travel back to the parent, which is the
only process holding both a configured logger and the database
connection.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import Enum
from typing import TYPE_CHECKING

from PIL import Image

if TYPE_CHECKING:
    from omnichest3d.rendering.integrity import Verdict


class SkipReason(Enum):
    """Why no image came back. Ordered from "not our problem" to "ours"."""

    UNSUPPORTED_FORMAT = "unsupported_format"
    NOT_A_MODEL = "not_a_model"
    # Covers only (execution/covers.py): a file with an image extension
    # that Pillow cannot identify as an image. The model-side twin of
    # this is NOT_A_MODEL - both mean "the file is not what its
    # extension claims", which is a fact about the file and not a defect
    # in this tool.
    NOT_AN_IMAGE = "not_an_image"
    # rendering/embedded_preview.py: .skp, .c4d and .max have no
    # geometry route at all - no free library reads any of them - so
    # the image the authoring application saved is the whole route, and
    # a file without one is finished rather than broken. Distinct from
    # NO_GEOMETRY, which would be a lie: these files are full of
    # geometry that nothing here can reach.
    NO_PREVIEW = "no_preview"
    UNREADABLE = "unreadable"
    NO_GEOMETRY = "no_geometry"
    DEGENERATE_GEOMETRY = "degenerate_geometry"
    EMPTY_RENDER = "empty_render"
    # The one reason here that is a fact about the MACHINE rather than
    # about the file or the mesh: this model needs more memory to render
    # than this installation has, so the render would end as an OOM kill
    # rather than as an error. It is also the only reason for which
    # re-attempting is genuinely pointless until something changes -
    # which is why it names the size and the limit, both of which the
    # operator can act on.
    TOO_LARGE = "too_large"
    RENDER_ERROR = "render_error"

    @property
    def label(self) -> str:
        """Human phrasing, for the WebUI job panel and the CLI summary."""
        return _LABELS[self]


_LABELS = {
    SkipReason.UNSUPPORTED_FORMAT: "unsupported format",
    SkipReason.NOT_A_MODEL: "not a model",
    SkipReason.NOT_AN_IMAGE: "not an image",
    SkipReason.NO_PREVIEW: "no embedded preview",
    SkipReason.UNREADABLE: "unreadable",
    SkipReason.NO_GEOMETRY: "no geometry",
    SkipReason.DEGENERATE_GEOMETRY: "degenerate geometry",
    SkipReason.EMPTY_RENDER: "nothing rendered",
    SkipReason.TOO_LARGE: "too large to render",
    SkipReason.RENDER_ERROR: "render error",
}


@dataclass(frozen=True)
class RenderResult:
    """image is not None exactly when reason is None - use the two
    constructors rather than building one by hand, so that stays true.

    `note` is for a render that SUCCEEDED but had something worth saying,
    which is how "dropped 160 non-finite triangles" stops being invisible
    as well. It is deliberately not a reason: the thumbnail exists.

    `verdict` is what the file was found to be (integrity.py), drawn or
    not, from the bytes read to draw it - or None when it was not judged:
    a format the rule does not judge, or a file that could not be read.
    """

    image: Image.Image | None = None
    reason: SkipReason | None = None
    detail: str = ""
    note: str = ""
    verdict: Verdict | None = None

    @classmethod
    def rendered(cls, image: Image.Image, note: str = "", verdict: Verdict | None = None) -> RenderResult:
        return cls(image=image, note=note, verdict=verdict)

    @classmethod
    def skipped(cls, reason: SkipReason, detail: str = "", verdict: Verdict | None = None) -> RenderResult:
        return cls(reason=reason, detail=detail, verdict=verdict)

    @property
    def ok(self) -> bool:
        return self.image is not None

    def describe(self) -> str:
        """One phrase naming the skip, for a log line or a progress row.
        Empty for a successful render."""
        return describe_skip(self.reason, self.detail)


def describe_skip(reason: SkipReason | None, detail: str) -> str:
    """Shared by RenderResult and by execution/thumbnailing.py's
    ThumbnailRender, which carries the same pair across a process
    boundary with PNG bytes in place of the image."""
    if reason is None:
        return ""
    return f"{reason.label} ({detail})" if detail else reason.label


_ADDRESS = re.compile(r"<[^<>]* at 0x[0-9a-fA-F]+>")


def describe_exception(e: BaseException) -> str:
    """Exception text for a `detail`, kept to one line and bounded - some
    numpy/zipfile messages run to several hundred characters and this ends
    up in a database column and a progress panel. Less an object's address
    in memory, which Pillow's has: failures are listed by their detail, and
    the address made each one a line of its own."""
    text = " ".join(_ADDRESS.sub("", str(e)).split())
    name = type(e).__name__
    joined = f"{name}: {text}" if text else name
    return joined[:197] + "..." if len(joined) > 200 else joined


def format_gb(num_bytes: int) -> str:
    """A size for a sentence that compares it with a limit. One unit on
    purpose: such a sentence names two numbers, and report/render.py's
    adaptive format_size would give them different units. Shared by the
    thumbnail backfill's refusals and the 3D viewer's (webui/viewer.py)."""
    return f"{num_bytes / 1e9:.2f} GB"
