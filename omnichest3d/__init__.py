"""Importing the package turns CPython's `copy_file_range` fast path off,
process-wide, for the CLI, the WebUI and the spawned thumbnail workers
alike. It has to happen here rather than at each entry point, because the
one thing that reintroduces the `.fuse_hidden*` problem is somebody
forgetting. See omnichest3d/copying.py for what it costs and why."""

from omnichest3d import copying as _copying  # noqa: F401
