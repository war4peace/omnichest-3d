# The web interface

## Synopsis

The web interface is a set of pages that the server draws. The sections below say how
the pages are built, how a page stays current while a job runs, and what happens when
the server stops. [Finding and marking packs](packs.md) covers what the pages show of
the library.

| Section | |
|---|---|
| [How a page is built](#how-a-page-is-built) | Templates, htmx, and no build step |
| [The routes](#the-routes) | One module for each subject |
| [What the server refuses](#what-the-server-refuses) | Errors as pages |
| [Jobs](#jobs) | Long work, one slot for each kind |
| [Keeping a page current](#keeping-a-page-current) | Polling without a flicker |
| [Editing](#editing) | A change saves itself |
| [Stopping and restarting](#stopping-and-restarting) | What resumes, and what does not |
| [Caching](#caching) | Pictures, scripts and the Back button |
| [Help](#help) | The manual inside the tool |
| [Words, dates and colors](#words-dates-and-colors) | What every page follows |
| [Where the code is](#where-the-code-is) | The modules |

## How a page is built

FastAPI answers the requests, in the same process as the pipeline. Jinja2 draws the
pages, and htmx replaces parts of a page.

- **There is no build step and no Node.** Whoever changes a page edits a template.
- **Nothing is loaded from the internet.** htmx and three.js are part of the tool,
  because it must work in a network without internet access.
- **Most pages work without JavaScript.** A button is an ordinary form, and htmx only
  saves the reader a reload. The 3D view needs JavaScript.
- **The pages are made for a desktop browser**, 1,280 pixels wide or more.
- **Templates are read once, when the server starts.** A template read later could ask
  for a value that the running program does not know, and the page would fail.

## The routes

- **The routes are split by subject**, one router in one module each: `routes_auth`,
  `routes_setup`, `routes_first_restore`, `routes_after_restore`, `routes_account`, `routes_activity`, `routes_library`, `routes_pack_files`, `routes_tags`,
  `routes_admin_jobs`, `routes_admin_libraries`, `routes_cleanup`,
  `routes_admin_precheck`, `routes_admin_categories`, `routes_admin_packs`,
  `routes_pack_moves`, `routes_admin_pack_files`, `routes_admin_system`, `routes_admin_settings`,
  `routes_library_settings`, `routes_folders`, `routes_admin_database`,
  `routes_admin_printers`, `routes_prints`, `routes_filaments`, `routes_printers`,
  `routes_computers`, `routes_open`, `routes_open_files`, `routes_help` and `routes_helper_api`.
- **Every route names who may use it**, in its own signature. A test reads all routes,
  and fails if a route has no guard and is not on the short list of open routes, such as
  the login. So a new route cannot be open by mistake.
- **No router catches an address of another router.** A test checks all addresses, so
  the order of the routers does not matter.
- **Programs have an address of their own**, `/api/helper/v1/`, with JSON, keys and no
  cookies. [The helper](helper.md) explains these calls.

## What the server refuses

- **A refused page is a page of the tool**, with the menu and a sentence that says what
  to do. A part of a page, a picture or a program gets the short answer that it can
  read.
- **A number too large for the database is a page that does not exist.** One handler
  answers such numbers for every route.
- **A fault of the tool is not hidden.** The server's log holds the details of the
  fault.
- **What a press led to is said once, on the page that follows.** The message is not in
  the address, where a reload would repeat the message and a copied link would show the
  message to someone else.

## Jobs

Work that takes longer than a request runs in a thread. Each kind of job has a slot, and
**a slot holds one job**: Prepare and Run; the thumbnails; adding, refreshing and
cleaning up a library; the print archive; the database; renaming a category; and looking
for changes.

- **A press on a busy slot is answered with a sentence** that names what is running. The
  buttons that need the slot are gray, and the server refuses all the same.
- **Every job can be stopped.** The job ends after the item in hand. Nothing is undone,
  since each item is saved as it ends, and the next press goes on after the last saved
  item.
- **A job keeps its log and its result** until the next job of its slot, or a restart.
- **The page does not decide what a job is for.** The job carries its library from the
  press on, and every page asks the job.

**One lock for each library keeps readers and movers apart.** A reading of the disk that
meets a folder in the middle of a move would take the folder for a second pack. No press
waits for this lock: the page says which job holds the library. The lock is the server's
own, and a command in a terminal does not see it.

**The time left comes from the last half hour of work.** An average since the start is
wrong when the large models come last. For thumbnails, the tool reckons with the size of
the files, and not with their number.

## Keeping a page current

A page asks for its changing part every three seconds while a job runs, and the control
in the top bar asks every thirty seconds while no job runs.

- **Only what changed is replaced.** Replacing the whole part took away selected text
  and made the page flicker.
- **One function writes every poll** (`webui/polling.py`), so no page can do it in
  another way. A test fails on a poll written by hand.
- **One snapshot serves everybody**: the top bar, its panel and the helpers' menus read
  the same summary from memory. An open page costs the database almost nothing.
- **A list shows where the packs are now.** Moving packs to another library runs in the
  background, and a pack is in no list until the pack has moved. A list, the Categories
  page and a pack's page carry a mark of the moment they were drawn, and the top bar
  carries the mark of now.
  When the marks differ, the page asks which packs have changed, and is drawn again if
  the page would show something else. The list keeps the place and the other selected
  packs.
- **A pop-up says how far its check is.** *Move to library…* asks the shares about every
  pack before anything moves, and the first look at a large category takes seconds. The
  pop-up opens before the check, and a line in the pop-up counts the packs and the
  categories that have been checked. The server keeps the count in memory, and only while
  the check runs.
- **A viewer sees that work is going on**, in plain words and percentages, but no
  library and no buttons.

## Editing

- **An edit saves itself** when the box is left or a choice is made. There is no button
  to confirm an edit.
- **An edit changes its own field and no other field.** When an edit used to redraw a
  whole table, names typed in other rows were lost.
- **What cannot be undone asks first**, in a pop-up that shows what goes. What one click
  undoes does not ask.
- **A running job locks what it works with.** The page shows the job's choices gray, and
  the server refuses a change.

## Stopping and restarting

- **Restart replaces the process** and keeps its number. If the replacement fails, the
  old process goes on working. A stop followed by a start could leave no server at all.
- **A restart is refused while a job runs that it would cut off**, or while folders are
  moved. Thumbnails and the reading of a library are no reason to refuse, because the
  next start resumes them.
- **A stop from outside does the same as a restart**, as far as the time allows. A
  container is stopped at every update and every shutdown. The tool closes the slots,
  waits 15 seconds for the item in hand, and ends its processes.
- **A stop can also come without any warning.** [Change journal and stopped
  runs](pipeline.md#change-journal-and-stopped-runs) says how a run survives such a
  stop.
- **The page waits for an answer from the new server**, since the old server still
  answers for a moment.

## Caching

- **The address of a picture holds the moment it was drawn.** A browser keeps the
  picture for a week. A new picture has a new address, so the browser shows a new
  picture at once.
- **The address of a script holds a digest of its content.** A browser keeps the script
  for a year, and never runs an old script on a new page.
- **Back returns to a page.** Some addresses answer htmx with a part of a page and a
  browser with the whole page. One middleware keeps the two answers apart, for every
  route.

## Help

The **?** at the right of the top bar opens Help in a new tab. Help shows the pages of
[the manual](../manual/README.md).

- **The manual is one text.** The build of the Docker image copies `docs/manual` into
  the tool, so Help needs no internet access and always describes the installed version.
  The build stops if the manual is missing.
- **The button opens the page of the manual that fits.** `webui/manual.py` holds a list
  of the tool's addresses and the matching sections of the manual. A test fails if a
  section in the list does not exist, or if a page of the menu is not in the list.
- **Help is readable without signing in**, because a user who cannot sign in needs Help
  too. The manual is public and says nothing about the installation.
- **The server turns the Markdown into a page**, once for each version of the file.
  Headings get the same anchors as on GitHub, so the links of the manual work in both
  places. HTML in a page of the manual would be shown as text.
- **The search looks for every word in each section**, in memory. A word in a heading
  counts more than a word in the text.

## Words, dates and colors

- **Texts are short, and explanations wait behind an (i) or a (?).** Details are in the
  manual.
- **Texts repeat the noun**, and do not say *it* or *one* for something in an earlier
  sentence. A text about a change also says what is not touched.
- **A test reads every text** for spelling and for long dashes.
- **Each account chooses its theme and its way of writing dates.** Colors have names in
  the stylesheet, and a theme is one list of colors. A test fails on a color written
  anywhere else.
- **The server sends dates in one form and the browser writes them**, because only the
  browser knows the reader's time zone.

## Where the code is

| Module | Holds |
|---|---|
| `webui/app.py` | The application, its slots and its routers |
| `webui/templating.py`, `webui/static_assets.py`, `webui/http_cache.py`, `webui/htmx_history.py` | Drawing pages, and caching |
| `webui/deps.py`, `webui/forms.py`, `webui/route_audit.py` | Guards, forms, and the check of the guards |
| `webui/error_pages.py`, `webui/errors.py`, `webui/notices.py` | Refusals, and what a press led to |
| `webui/pipeline_jobs.py`, `webui/job_payloads.py`, `webui/job_gate.py`, `webui/library_lock.py`, `cancellation.py`, `pace.py` | Jobs, their lock, stops and the time left |
| `webui/activity.py`, `webui/polling.py` | The control in the top bar, and polling |
| `webui/restart.py`, `webui/resume.py` | Restarts, and what resumes |
| `webui/manual.py`, `webui/routes_help.py` | Help |
| `webui/themes.py`, `webui/date_formats.py`, `webui/times_ago.py` | Themes and dates |
