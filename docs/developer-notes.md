# Developer notes

## Synopsis

These notes are for anyone who runs OmniChest 3D from its source or changes it. [The
manual](manual/README.md) says how to use the tool, and
[architecture.md](../architecture.md) says how the tool works and why.

| Section | |
|---|---|
| [Requirements](#requirements) | Python, the system libraries and the archive programs |
| [The four folders](#the-four-folders) | What each folder holds, and which folder must be on a local disk |
| [Getting it running](#getting-it-running) | From a checkout, as a service and in Docker |
| [Configuration](#configuration) | Every environment variable, with its default |
| [The command line](#the-command-line) | The commands a terminal offers |
| [Working on it](#working-on-it) | The dependencies, the checks, the browser tests, the helper and the pictures |
| [Versions](#versions) | What the tool's number and the helper's numbers say |
| [How texts are written](#how-texts-are-written) | The style of the documents, the pages and the comments |

## Requirements

| Needed | For |
|---|---|
| Python 3.14.4, or a newer 3.14 | The tool. `pip install` refuses any other version |
| OSMesa | Drawing thumbnails without a graphics card or a screen. Without OSMesa no thumbnail is drawn, and the tests fail |
| The Open Asset Import Library (assimp) | Reading `.blend`, `.x`, `.3ds`, `.lwo`, `.cob`, `.dae`, `.ply`, `.glb`, `.smd`, `.pmx`, `.vrm` and `.x3d`. Without assimp these formats have no thumbnail, and everything else works |
| 7-Zip, `unrar` and `unzip` | Unpacking archives |
| `gcc` | Building two readers in C, for `.fbx` and `.3mf` files. Without the readers, old `.fbx` files have no thumbnail, and large `.3mf` files open slowly |
| `zip` and `rar` | The tests, which build archives with them |
| Go 1.27 or newer | The helper, and `scripts/check.sh` |

On Debian and Ubuntu:

```bash
# Debian trixie, Ubuntu 24.04 and newer
sudo apt install libosmesa6 libassimp6 7zip unrar unzip gcc

# Debian bookworm and older
sudo apt install libosmesa6 libassimp5 p7zip-full unrar unzip gcc
```

Install the non-free `unrar`, which reads every kind of multi-part RAR. Debian keeps
this `unrar` in the `non-free` section, which you may have to enable.

Everything else comes with `pip install`, the video decoder included.

## The four folders

| Folder | Name in the code | Holds |
|---|---|---|
| Downloads | `stl_dl` | The archives to import. The tool **deletes** each archive once its pack is in the library |
| Unpacking | `stl_tmp` | Archives while they are unpacked. A fast disk helps. Each run works in a folder of its own, so other programs can use the disk too |
| Libraries | `stl_out` | The packs, in one library or several |
| App data | `config` | The database, the thumbnails, the settings and the log |

**The app data must be on a local disk, never on an NFS or SMB share.** The database
runs in SQLite's WAL mode, which needs file locks that a network share does not give
reliably. On a share, the database would be corrupted, and not only slow. The log warns
about a database on a share. The other three folders can be on shares.

## Getting it running

Most people install the [Docker image](manual/installing.md). The tool also runs from a
checkout:

```bash
git clone https://github.com/war4peace/omnichest-3d.git
cd omnichest-3d

python3.14 -m venv .venv
.venv/bin/pip install -r requirements.lock
.venv/bin/pip install --no-deps -e .
scripts/build-readers.sh  # the .fbx and .3mf readers; run it again when they change

export OMNICHEST_STL_DL_PATH=/path/to/downloads
export OMNICHEST_STL_TMP_PATH=/path/to/unpacking
export OMNICHEST_STL_OUT_PATH=/path/to/library
export OMNICHEST_CONFIG_PATH=/path/to/appdata     # a local disk

.venv/bin/omnichest3d serve
```

Then open `http://<address>:9791`. The server listens on every network interface.

### As a service

A systemd unit starts the tool with the machine, for example
`/etc/systemd/system/omnichest3d.service`:

```ini
[Unit]
Description=OmniChest 3D
Wants=network-online.target
After=network-online.target remote-fs.target
RequiresMountsFor=/path/to/downloads /path/to/unpacking /path/to/library

[Service]
WorkingDirectory=/path/to/omnichest-3d
Environment=OMNICHEST_STL_DL_PATH=/path/to/downloads
Environment=OMNICHEST_STL_TMP_PATH=/path/to/unpacking
Environment=OMNICHEST_STL_OUT_PATH=/path/to/library
Environment=OMNICHEST_CONFIG_PATH=/path/to/appdata
Environment=OMNICHEST_LOG_FILE=/path/to/appdata/server.log
ExecStart=/path/to/omnichest-3d/.venv/bin/omnichest3d serve
StandardOutput=append:/path/to/appdata/server.stderr.log
StandardError=inherit
Restart=on-failure
RestartSec=5
OOMPolicy=continue

[Install]
WantedBy=multi-user.target
```

Then run `systemctl daemon-reload && systemctl enable --now omnichest3d`.

- **`RequiresMountsFor`** makes the server wait for your shares. The mount point of a
  share that is not mounted is an empty folder, and a server started without the share
  would find an empty library.
- **`OOMPolicy=continue`** keeps the server up when the kernel ends a thumbnail worker
  that used too much memory. The tool records the model as failed and goes on. By
  default, systemd would stop the whole service.
- **`OMNICHEST_LOG_FILE`** is rotated at 10 MB, and five old files are kept. The file
  from `StandardOutput` is not rotated. That file gets only what bypasses the log, such
  as a message from a C library, and stays almost empty.
- **systemd reads a backslash in `Environment=` as an escape.** Double each backslash in
  a value.

The **Restart** button works under systemd too: the process replaces itself and keeps
its process ID.

On Ubuntu, `needrestart` restarts a service after an automatic update of a library that
the service uses, even in the middle of an import. The following line leaves the restart
to you:

```sh
echo '$nrconf{override_rc}{qr(^omnichest3d\.service$)} = 0;' \
  > /etc/needrestart/conf.d/omnichest3d.conf
```

### In Docker

[Installing](manual/installing.md) shows how to run the image. The image has these
folders:

| In the container | Holds |
|---|---|
| `/config` | The app data |
| `/database` | The database. If not mapped, the database is in `/config` |
| `/backups` | The daily backups. If not mapped, the backups are beside the database |
| `/external-backups` | Backups on another disk or share. If not mapped, no external backups are made |
| `/downloads` | The archives to import |
| `/scratch` | Archives while they are unpacked |
| `/libraries/<name>` | A library, one folder for each |
| `/prints/<name>` | Sliced files kept outside the libraries |

- **The tool runs as `PUID` and `PGID`**, 99 and 100 if you name no others. At the
  start, `/config` and `/database` are given to that user, and so are `/scratch` and
  `/backups` if the user cannot write to them. Every other folder keeps its user and
  group.
- **The container can be stopped at any time.** An import and the drawing of thumbnails
  stop at the item in hand, and the next start goes on from there.
- **The log goes to Docker's log and to `/config/server.log`.**
- **The released image holds the three helpers.**

To try a change in an image of your own, commit the change and run one of these. The
image is called `omnichest-3d:local`.

```bash
scripts/build-image.sh                      # with all three helpers, which takes a Mac
scripts/build-image.sh --without-mac        # with the helpers for Windows and Linux
scripts/build-image.sh --without-helpers    # without any helper, which needs no Go either
```

The script builds the helpers first, then runs the tests on the image's own Python. In
an image without a helper, only the download of that helper is missing on the
**Computers** page.

## Configuration

The tool is configured with environment variables and on **Admin / Settings**. A value
saved on the page wins over its variable, which gives only the value the page starts
from. [Settings](manual/settings.md) explains the page.

- **A name that starts with `OMNICHEST_` and is not in this table stops the program**,
  which says the name you probably meant. A misspelled name would otherwise be ignored.
- **The downloads and the unpacking folder must be set.** If one of the two variables is
  missing, the program stops and names the missing variable.
- **An empty variable counts as not set.**
- **A number that is not a number stops the program**, which names the variable.

| Variable | Default | What it does |
|---|---|---|
| `OMNICHEST_STL_DL_PATH` | None: must be set | The downloads |
| `OMNICHEST_STL_TMP_PATH` | None: must be set | Where archives are unpacked |
| `OMNICHEST_STL_OUT_PATH` | Not set: none | The libraries, separated by `\|`. The first library in the list is the default library until you choose another library. If the variable is not set, you add the libraries on the **Libraries** page. A library that the variable no longer names is set aside, and its packs are kept |
| `OMNICHEST_CONFIG_PATH` | `~/.local/share/omnichest3d` | The app data, on a local disk |
| `OMNICHEST_DATABASE_PATH` | Not set: in the app data | The folder of the database, on a local disk. To move the database, stop the server and move `omnichest3d.db` and `thumbnails.db`, each with its `-wal` and `-shm` files. The program does not start if this folder has no database and the app data still has one |
| `OMNICHEST_BACKUP_PATH` | Not set: `backups/` beside the database | The folder of the daily backups, which can be on a share. The tool removes only the backups it made |
| `OMNICHEST_EXTERNAL_BACKUP_PATH` | Not set: none | A second folder for backups, which must exist and be on another disk or share than the database |
| `OMNICHEST_WEBUI_PORT` | `9791` | The port of the web interface |
| `OMNICHEST_SECURE_COOKIES` | `false` | Marks the cookies `Secure`. Set to `true` only if you always open the tool with `https://` |
| `OMNICHEST_LOG_LEVEL` | `INFO` | How much is logged |
| `OMNICHEST_LOG_FILE` | Not set: the log goes to stderr | The log file of `serve`. The file replaces stderr |
| `OMNICHEST_LOG_TO_STDERR` | `false` | Writes the log to stderr as well as to the file. The Docker image sets this variable to `true` |
| `OMNICHEST_FREE_SPACE_FLOOR_GB` | `50.0` | The space, in GiB, that an import leaves free on the unpacking disk and on the library's disk |
| `OMNICHEST_FREE_SPACE_SAFETY_MARGIN` | `1.15` | The estimated size of an unpacked archive is multiplied by this number |
| `OMNICHEST_SAVE_FULL_SIZE_PREVIEWS` | `true` | Saves a large picture of each model in an `_img_` folder beside the model |
| `OMNICHEST_THUMBNAIL_WORKERS` | Computed from the processor and the memory | How many models are drawn at the same time |
| `OMNICHEST_RENDER_MEMORY_PERCENT` | `75` | The part of the free memory that a model may use while it is drawn. `0` means no limit. Settings page |
| `OMNICHEST_VIEWER_LARGE_MODEL_BYTES` | `100000000` | Above this size, the 3D view says that the model takes a while to load. `0` means never |
| `OMNICHEST_VIEWER_MAX_MODEL_BYTES` | `1000000000` | Above this size, the 3D view offers the download instead. The limit protects the memory of the browser, which uses two to two and a half times the size. `0` means no limit |
| `OMNICHEST_VIEWER_CACHE_BYTES` | `2147483648` | How much space the models converted for the 3D view may take in the app data. The model viewed longest ago is removed first. `0` means no limit |
| `OMNICHEST_EXTRACTION_TIMEOUT_SECONDS` | `600` | The shortest time after which unpacking an archive is given up. Large archives get more |
| `OMNICHEST_RENDER_AFTER_RUN` | `true` | Draws the thumbnails of new models after a run. Settings page |
| `OMNICHEST_PRINT_ARCHIVE_PATHS` | Not set: the libraries | The folders with sliced files, separated by `\|`. The tool only reads these folders. Settings page |
| `OMNICHEST_SPOOLMAN_URL` | Not set: none | The address of Spoolman, such as `http://192.0.2.10:7912`. Settings page |
| `OMNICHEST_DOWNLOAD_PROBE_SECONDS` | `3.0` | How long Prepare monitors an unfinished download for growth. `0` means not at all. Settings page |

The rows that end in *Settings page* give the value that **Admin / Settings** starts
from. The two sizes of the 3D view are sizes of a binary STL. For any other format, the
tool estimates the size of the STL the model becomes.

## The command line

The web interface does everything, with one exception: a new password for the only
admin. `omnichest3d user password NAME` asks for the new password twice and signs out
every browser that uses the account.

The other commands are for scripts. `omnichest3d --help` lists the commands, and each
command has a `--help` of its own. The most useful commands are:

| Command | What it does |
|---|---|
| `omnichest3d index` | Reads every file of each pack that is not in the content index yet. `--all` visits every pack, and reads only the files that changed |
| `omnichest3d thumbnails` | Draws the missing thumbnails of every library. The command is refused while the server draws thumbnails |
| `omnichest3d db backup` | Makes a backup of the database |

## Working on it

### The dependencies

Install the pinned versions, and the tools for the checks:

```bash
.venv/bin/pip install -r requirements.lock
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/pip install --no-deps -e .
```

`pip` checks a hash for each file in `requirements.lock`, so install the two lists with
two commands. In one command, `pip` would ask for the hashes of the second list too.

`requirements.txt` lists the direct dependencies, and is the file to edit.
`requirements.lock` lists everything, with the hash of each file, and the image installs
nothing else. After an edit, write the lock again with Python 3.14:

```bash
scripts/lock.sh                          # keeps every version
scripts/lock.sh --upgrade-package vtk    # moves one package, and what it needs
```

### The checks

One script runs all the checks: the linter, the unit tests, and the tests of the helper.
Go must be installed. If Go is not in `/usr/local/go/bin/go`, set `GO=/path/to/go`.

```bash
scripts/check.sh
```

To run the unit tests alone, or a single test file:

```bash
.venv/bin/python -m pytest tests/unit -n auto --dist worksteal
.venv/bin/python -m pytest tests/unit/test_dryrun.py
```

`tests/conftest.py` makes a few slow things faster for the tests, such as the hashing of
passwords. A test checks the value that the tool ships with.

A hook can run the checks before every push. Git does not install the hook by itself:

```bash
git config core.hooksPath .githooks
```

The hook checks the commit that is pushed, not the files on disk. The hook does not
repeat checks that the commit has already passed, and checks only the documents if only
documents have changed.

### The browser tests

The browser tests open the pages in Chromium. The browser tests are not part of
`scripts/check.sh`, and are skipped if Chromium is not installed. Run the browser tests
after a change to a page, a script or the 3D view:

```bash
.venv/bin/python -m playwright install chromium
.venv/bin/python -m pytest tests/browser -n 6 --dist loadfile
```

### The helper

The helper for Windows, Linux and the Mac is a Go module in `helper/`.
`scripts/build-helper.sh` builds the programs that the web interface offers for
download, into `omnichest3d/webui/helper/`:

```bash
scripts/build-helper.sh [windows|linux|mac|all]
```

The programs for Windows and Linux are built on Linux. The program for the Mac needs
Apple's compiler, so the script builds it on a Mac over SSH: `HELPER_MAC_HOST` names the
Mac (`helper-mac` if not set), which needs Go and Apple's command line tools. A checkout
works without the helpers. Only the downloads are missing.

Two programs test the helper's connection against a running server:

```bash
# the real helper; OMNICHEST_LIVE_USER names the account, if it is not "admin"
cd helper && OMNICHEST_E2E_PASSWORD=... go test -tags live -v ./internal/livecheck/

# a stand-in written in Python, which plays the helper and the browser
OMNICHEST_E2E_PASSWORD=... .venv/bin/python tools/fake_helper.py e2e --user admin --log-file server.log
```

Run the stand-in on the server itself.

### The pictures

The pictures in the setup wizard and in the manual show the tool's own pages, with a
library that a script invents. Take the pictures again when a page changes, and look at
the new pictures before you commit. The two scripts below need Chromium.

```bash
.venv/bin/python scripts/setup-pictures.py      # the setup wizard
.venv/bin/python scripts/manual-pictures.py     # the manual
```

## Versions

The version of the tool is in `omnichest3d/version.py`. `pyproject.toml`, the pages and
the log read the version from this file. Before a release, the number ends with `.dev0`,
and the pages show `0.2.0.dev0` as *0.2.0-experimental*.

| Version | What it holds |
|---|---|
| 0.x.0 | A major new feature |
| 0.x.1 to 0.x.4 | Improvements, optimizations, bug fixes and small features |
| 0.x.5 | A major new feature, or a large feature reworked or improved |
| 0.x.y.1 | An urgent fix of a broken release |
| 1.0.0 | A stable release with long-term support |

The helper has a version for each system, in `helper/VERSION.windows`,
`helper/VERSION.linux` and `helper/VERSION.darwin`. A helper that changes takes the
number of the release it changes in. A helper that does not change keeps its number, so
nobody is asked to update a helper for nothing.

## How texts are written

Every text follows Strunk and White's *The Elements of Style*: the documents, the pages,
the messages, the comments and the commit messages.

- **One topic in each paragraph**, and a first sentence that states it.
- **Active voice.** Say who does what.
- **Positive form.** Say what is, rather than what is not.
- **Definite, concrete words**: a number, a name, a path.
- **No needless words, and no lost facts.**
- **Related words together**, and the important words at the end of the sentence.
- **Parallel ideas in parallel form.** Comparable facts may become a table.
- **Dashes sparingly**, and none on a page of the tool.
- **American English.** `tests/unit/test_spelling.py` checks the spelling.
- **Every sentence stands alone.** People read sentence by sentence, and do not go back.
  Repeat the noun, and do not write *it*, *one*, *they* or *both* for something that an
  earlier sentence named: "An import that a restart cut off goes on by itself", and not
  "One that was cut off goes on by itself".

**A commit message** starts with a subject of about 72 characters that says what
changed, behind its type: `feat:`, `fix:`, `docs:`, `refactor:`, `test:` or `chore:`.
Short paragraphs follow: why the change was made, and how it was checked.

**The code cites a document by the name of a section**, such as `architecture.md, "Pack
covers"`. A test checks that the section exists, so change the citations when you rename
a heading.
