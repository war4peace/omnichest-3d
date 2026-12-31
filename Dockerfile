# syntax=docker/dockerfile:1
#
# OmniChest 3D as a Docker image. scripts/build-image.sh builds it from a
# commit, with the three helpers it builds first in the context: Windows'
# and Linux' compiled on the build machine, the Mac's on a Mac. `docker
# build --build-arg HELPERS= .` builds one without helpers from a checkout.
# amd64 only.
#
# Four stages: `build` installs the locked dependencies, every file checked
# against its hash, compiles the FBX reader and builds the tool's wheel;
# `runtime` is the base image with the programs the tool runs and the venv;
# `test` runs the unit suite on that runtime (`--target test`); and the
# last, `image`, is what is shipped.

ARG PYTHON_IMAGE=python:3.14-slim

FROM ${PYTHON_IMAGE} AS build
RUN apt-get update \
 && apt-get install -y --no-install-recommends gcc libc6-dev \
 && rm -rf /var/lib/apt/lists/*
WORKDIR /src
COPY requirements.lock requirements-build.lock ./
# The runtime set in the venv the image keeps, wheels only; the backend
# that builds the tool's own wheel in a venv the image does not keep.
RUN python -m venv /opt/omnichest3d \
 && /opt/omnichest3d/bin/pip install --no-cache-dir --require-hashes --only-binary=:all: -r requirements.lock \
 && python -m venv /opt/build \
 && /opt/build/bin/pip install --no-cache-dir --require-hashes -r requirements-build.lock
COPY . .
# The readers in C, then the tool, with them and the helpers as package data. A
# server without a helper cannot offer it, so a build fails here when one it
# should hold is missing: each of HELPERS, by its folder in
# omnichest3d/webui/helper. All three, unless the build names fewer, or none
# (--build-arg HELPERS=).
ARG HELPERS="windows linux darwin"
# The manual, which Help shows (omnichest3d/webui/manual.py), goes in as
# package data too.
RUN scripts/build-readers.sh \
 && cp -r docs/manual omnichest3d/webui/manual_pages \
 && /opt/build/bin/pip wheel --no-cache-dir --no-deps --no-build-isolation --wheel-dir /wheel . \
 && /opt/omnichest3d/bin/pip install --no-cache-dir --no-deps /wheel/*.whl \
 && /opt/omnichest3d/bin/python - <<'CHECK'
import os

from omnichest3d.config import THREEMF_LIBRARY, UFBX_LIBRARY
from omnichest3d.webui import helper_dist, manual

helpers = os.environ["HELPERS"].split()
unknown = [p for p in helpers if p not in helper_dist.PLATFORMS]
if unknown:
    raise SystemExit(f"HELPERS names {', '.join(unknown)}; the helpers are {', '.join(helper_dist.PLATFORMS)}.")
missing = [p for p in helpers if helper_dist.shipped(p) is None]
missing += [
    f"{p}'s {helper_dist.NOTICES_NAME}"
    for p in helpers
    if not (helper_dist.HELPER_DIR / p / helper_dist.NOTICES_NAME).is_file()
]
missing += [str(library) for library in (UFBX_LIBRARY, THREEMF_LIBRARY) if not library.is_file()]
if not manual.manual().groups:
    missing.append("the manual")
if missing:
    raise SystemExit("the image lacks: " + ", ".join(missing)
        + ". Build it with scripts/build-image.sh, or name the helpers it holds with --build-arg HELPERS=.")
CHECK

FROM ${PYTHON_IMAGE} AS runtime
# What the tool runs, from Debian's own packages: OSMesa for the
# thumbnails, assimp for .blend, .3ds and the other formats it reads,
# 7-Zip, unzip and the non-free unrar (unrar-free cannot read RAR5), and
# tini, which reaps what the render workers and the archive tools leave.
RUN sed -i 's/^Components: main$/Components: main non-free/' /etc/apt/sources.list.d/debian.sources \
 && apt-get update \
 && apt-get install -y --no-install-recommends libosmesa6 libassimp5 7zip unrar unzip tini \
 && rm -rf /var/lib/apt/lists/*
COPY --from=build /opt/omnichest3d /opt/omnichest3d
# Every folder at its place in the container, and no library until one is
# added on the Libraries page. The backup folders are set by the entrypoint
# only when the template maps them. The log goes to its file in the app
# data and to Docker's log. HOME is a throwaway one, for libraries' caches:
# the user the tool runs as has none.
ENV PATH=/opt/omnichest3d/bin:$PATH \
    HOME=/tmp \
    PYTHONUNBUFFERED=1 \
    OMNICHEST_STL_OUT_PATH= \
    OMNICHEST_STL_DL_PATH=/downloads \
    OMNICHEST_STL_TMP_PATH=/scratch \
    OMNICHEST_CONFIG_PATH=/config \
    OMNICHEST_LOG_FILE=/config/server.log \
    OMNICHEST_LOG_TO_STDERR=true

FROM runtime AS test
# The unit suite on the image's own Python and programs. The tests' own
# tools, which the image does without: zip and rar build their archives,
# git their repositories. The tests are the build stage's tree, the FBX
# reader built in it. Their temporary files stay in memory.
RUN apt-get update \
 && apt-get install -y --no-install-recommends zip rar git \
 && rm -rf /var/lib/apt/lists/*
COPY --from=build /src /src
WORKDIR /src
RUN /opt/omnichest3d/bin/pip install --no-cache-dir -r requirements-dev.txt
RUN --mount=type=tmpfs,target=/tmp \
    python -m pytest tests/unit -n auto --dist worksteal -q -p no:cacheprovider

FROM runtime AS image
ARG VERSION=unknown
ARG REVISION=unknown
LABEL org.opencontainers.image.title="OmniChest 3D" \
      org.opencontainers.image.description="A library manager for 3D-printing models" \
      org.opencontainers.image.version="${VERSION}" \
      org.opencontainers.image.revision="${REVISION}"
COPY docker/entrypoint.sh /usr/local/bin/omnichest3d-entrypoint
# What a console's `omnichest3d` finds, before the program itself: the same
# user and the same folders as the server's (docker/omnichest3d.sh).
COPY docker/omnichest3d.sh /opt/omnichest3d/console/omnichest3d
ENV PATH=/opt/omnichest3d/console:$PATH
# Unraid's nobody:users unless the template says otherwise.
ENV PUID=99 \
    PGID=100
EXPOSE 9791
# -e 143: a stop is the tool ending on SIGTERM, as a restart does, and
# reads as the clean exit it is.
ENTRYPOINT ["tini", "-e", "143", "--", "omnichest3d-entrypoint"]
CMD ["/opt/omnichest3d/bin/omnichest3d", "serve"]
