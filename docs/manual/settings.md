# Settings

*Admins only.* **Admin / Settings** holds the settings for the whole tool. A change
is saved at once and needs no restart. Rest the pointer on an **(i)** to read what
a setting does.

The settings of a single library are on its tab: see
[Libraries](libraries.md#change-or-remove-a-library). The settings of the backups
are on **Admin / Database**: see [Backups](backups.md).

## On the Settings page

| Setting | Default | What it does |
|---|---|---|
| **Thumbnails** | | |
| Maximum rendering RAM usage | 75% | The part of the free memory that a model may use while it is drawn, or converted for the 3D view. Clear the check box to remove the limit. The tool measures the free memory before it draws each model, and skips a model that needs more. The next time the tool draws thumbnails, it tries the skipped models again, because more memory may be free then |
| Render thumbnails after a run | On | Draws the models a run brings in, immediately after the run finishes |
| **Prepare** | | |
| Monitor an unfinished download | 3 seconds | The amount of time Prepare monitors unfinished files for growth in size, which may help Prepare determine whether a file is still being downloaded |
| **Covers** | | |
| Prefer video covers | On | Uses a video as the cover if a pack has both a video and a picture |
| **Reading a library** | | |
| Concurrent pack readers | 16 | How many packs are read at the same time. Lower the value if this process uses up too much of the host's resources |
| Warn when a library is not monitored | 10 minutes | How long the tool waits before it warns you |
| **New libraries** | | |
| Draw thumbnails when a library is added | On | |
| Monitor new libraries for changes | On | Notices packs you change outside the tool |
| Rename the packs of a library when it is added | Off | Tidies the names of packs by the rules you check |
| Clean up a library when it is added | Every step off | Takes the checked steps of the [clean-up](cleaning-up.md) |
| **Printers** | | |
| Printer technologies | FDM, Resin | The technologies you can choose for a printer |
| Print folders | None | Where your sliced files are, if they are not in the libraries: see [Prints](prints.md) |
| **Spoolman** | | |
| Spoolman's address | None | See [Filaments](filaments.md) |
| **Color matches** | | |
| Color tolerance | Same: 2, Close: 10 | How different two colors may look. The value is a Delta E (CIEDE2000), the standard measure of color difference: 0 is an exact match, a difference below 1 is not visible, and 100 is black compared to white. Up to **Same**, a filament counts as having the project's color. Up to **Close**, the tool offers the nearest filaments if none has the same color |
| Interchangeable materials | PLA, PLA+, Silk; PETG, PET; TPU, FLEX | Materials that bond well together. Write one group on each line |
| **Libraries** | | |
| Default library | The first library | Where a new pack goes, unless exactly one library already has the pack's category |

The choices under **New libraries** apply to libraries you add from now on.

## In the container's settings

The folders are set in the container's settings: see
[Installing](installing.md#choose-the-folders). You can also set these variables
there. Restart the container after a change.

| Variable | Default | What it does |
|---|---|---|
| `PUID`, `PGID` | `99`, `100` | The user and the group that own the files the tool writes |
| `TZ` | `UTC` | The time zone of the clock, for the daily backup and the log, such as `Europe/Paris`. Unraid sets `TZ` by itself |
| `OMNICHEST_SPOOLMAN_URL` | None | The address of Spoolman, until you change it on the Settings page |
| `OMNICHEST_SECURE_COOKIES` | `false` | Set to `true` only if you always open the tool with `https://`. Nobody can sign in over `http://` then |
| `OMNICHEST_WEBUI_PORT` | `9791` | The port of the web interface inside the container |
| `OMNICHEST_LOG_LEVEL` | `INFO` | How much is logged. `DEBUG` logs more, `WARNING` less |
| `OMNICHEST_FREE_SPACE_FLOOR_GB` | `50` | The space, in GiB, that an import leaves free on the unpacking disk and on the library's disk |
| `OMNICHEST_THUMBNAIL_WORKERS` | Set by the processor and the memory | How many models are drawn at the same time |
| `OMNICHEST_EXTRACTION_TIMEOUT_SECONDS` | `600` | How long unpacking an archive may take at least. Raise the number if large archives fail on a slow disk |
| `OMNICHEST_SAVE_FULL_SIZE_PREVIEWS` | `true` | Saves a large picture of each model in its pack |
| `OMNICHEST_VIEWER_LARGE_MODEL_BYTES` | `100000000` | The size above which the 3D view warns that a model loads slowly |
| `OMNICHEST_VIEWER_MAX_MODEL_BYTES` | `1000000000` | The size above which the 3D view does not open a model. `0` sets no limit |
| `OMNICHEST_VIEWER_CACHE_BYTES` | `2147483648` | How much disk space the 3D view uses to keep converted models |

A name that starts with `OMNICHEST_` and is not a setting stops the tool. The
container's log then says which name is wrong.

---

Next page: [Troubleshooting](troubleshooting.md)
