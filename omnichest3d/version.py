"""The version of the tool, in the one place that holds it.

`pyproject.toml` reads the version from here. The pages and the log do too,
and not from the installed package: a checkout that pulled a new version
would show the old number until somebody installed the package again.
"""

#: `.dev0` stands after the number until that version is released.
VERSION = "0.2.0"


def shown() -> str:
    """The version as people read it, which is also the Docker image's tag:
    `0.2.0`, or `0.2.0-experimental` before the release."""
    return VERSION.replace(".dev0", "-experimental")
