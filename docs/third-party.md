# Third-party software

## Synopsis

**What the tool contains that other people wrote, and under which license.** The tool
itself is under the MIT license, in the [`LICENSE`](../LICENSE) file. Everything below
keeps its own license, and each license allows the use in OmniChest 3D.

| Section | |
|---|---|
| [In the source code](#in-the-source-code) | What is copied into this repository |
| [Python packages](#python-packages) | What the tool runs on |
| [In the Docker image](#in-the-docker-image) | The programs around the tool, and the parts under the GPL |
| [In the helpers](#in-the-helpers) | What is compiled into the programs for Windows, Linux and the Mac |

## In the source code

| Part | Used for | License |
|---|---|---|
| [three.js](https://threejs.org) | The 3D view | [MIT](../omnichest3d/webui/static/three/LICENSE) |
| [htmx](https://htmx.org) | The pages, updated without a reload | 0BSD |
| [ufbx](https://github.com/ufbx/ufbx) | Reading `.fbx` files | [MIT, or public domain](../omnichest3d/rendering/ufbx/LICENSE) |

## Python packages

These are the packages in `requirements.lock`, which are installed with the tool. The
license text of each package is installed beside the package.

| Package | License |
|---|---|
| annotated-doc | MIT |
| annotated-types | MIT |
| anyio | MIT |
| av | BSD-3-Clause, with [FFmpeg](#in-the-docker-image) inside |
| bcrypt | Apache-2.0 |
| cascadio | MIT, with [OpenCASCADE](#in-the-docker-image) inside |
| cffi | MIT-0 |
| click | BSD-3-Clause |
| contourpy | BSD-3-Clause |
| cycler | BSD-3-Clause |
| fastapi | MIT |
| fonttools | MIT |
| h11 | MIT |
| idna | BSD-3-Clause |
| impasse | BSD |
| jinja2 | BSD-3-Clause |
| kiwisolver | BSD-3-Clause |
| markdown-it-py | MIT |
| markupsafe | BSD-3-Clause |
| matplotlib | Matplotlib's own, based on the Python license |
| mdurl | MIT |
| numpy | BSD-3-Clause, with parts under 0BSD, MIT, Zlib and CC0-1.0 |
| numpy-stl | BSD-3-Clause |
| olefile | BSD |
| packaging | Apache-2.0 or BSD-2-Clause |
| pillow | MIT-CMU |
| pycparser | BSD-3-Clause |
| pydantic | MIT |
| pydantic-core | MIT |
| pyparsing | MIT |
| python-dateutil | Apache-2.0 or BSD-3-Clause |
| python-multipart | Apache-2.0 |
| python-utils | BSD-3-Clause |
| six | MIT |
| starlette | BSD-3-Clause |
| typing-extensions | PSF-2.0 |
| typing-inspection | MIT |
| uvicorn | BSD-3-Clause |
| vtk | BSD-3-Clause |

## In the Docker image

The image is built on Debian and Python's own image, `python:3.14-slim`. The license of
every Debian package is in the image, at `/usr/share/doc/<package>/copyright`, and its
source is at [sources.debian.org](https://sources.debian.org). The tool calls these
programs and libraries:

| Program | Used for | License |
|---|---|---|
| 7-Zip | Unpacking archives | LGPL-2.1 or later, with the unRAR restriction |
| UnRAR | Unpacking RAR archives | UnRAR's own: free to use and pass on, but not open source |
| UnZip | Unpacking ZIP archives | Info-ZIP |
| OSMesa | Drawing thumbnails without a graphics card | MIT, with parts under others |
| Assimp | Reading `.blend`, `.3ds` and other models | BSD-3-Clause, with parts under others |
| tini | Starting and stopping the container | MIT |

UnRAR's license asks for this paragraph to be passed on: UnRAR source code may be used
in any software to handle RAR archives without limitations free of charge, but cannot be
used to develop RAR (WinRAR) compatible archiver and to re-create RAR compression
algorithm, which is proprietary.

**FFmpeg, x264 and x265** come inside the Python package `av`, which takes a picture
from a video for a pack's cover. FFmpeg is under the LGPL, version 3 or later. x264 and
x265 are under the GPL, version 2 or later. The tool ships them unchanged, and their
source code is at:

- [FFmpeg](https://ffmpeg.org/download.html), as built by
  [PyAV](https://github.com/PyAV-Org/pyav-ffmpeg)
- [x264](https://www.videolan.org/developers/x264.html)
- [x265](https://www.videolan.org/developers/x265.html)

**OpenCASCADE** comes inside the Python package `cascadio`, which reads STEP and IGES
files. OpenCASCADE is under the LGPL, version 2.1, with an exception of its own. The
tool ships OpenCASCADE unchanged, and runs it as a separate program. The license text
is installed beside the package, and the source code is at:

- [OpenCASCADE](https://github.com/Open-Cascade-SAS/OCCT), as built by
  [cascadio](https://github.com/trimesh/cascadio)

## In the helpers

Each helper is one program with Go packages compiled into it. The licenses of those
packages are shown on the **Computers** page, as **Licenses** beside each helper.
