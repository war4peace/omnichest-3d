# Architecture

## Synopsis

These pages say how OmniChest 3D works and why, for whoever wants to change it. This
page shows how the parts fit together. Each subject has a page of its own. The page of a
subject states the rules of that part and the reason for each rule, and ends with the
modules that hold the code.

| Section | |
|---|---|
| [From a download to a print](#from-a-download-to-a-print) | The road a model follows through the tool |
| [General rules](#general-rules) | What every part relies on |
| [The subjects](#the-subjects) | Every page and its sections |

[The manual](docs/manual/README.md) says how to use the tool, and [the developer
notes](docs/developer-notes.md) how to run it from its source, test it and change it. If
a page disagrees with the code, the page is wrong: please report it.

## From a download to a print

1. **Prepare** reads the download folder. Prepare finds out which files belong together
   and if they are complete, and proposes a name and a place for each pack ([Archive
   intake](docs/architecture/intake.md)).
2. **A run** unpacks each download in a folder of its own, puts it in shape, moves it
   into a library and records it. Then the run deletes the download ([From download to
   pack](docs/architecture/pipeline.md)).
3. **A library** is a folder on a share, with a folder for each category and in it a
   folder for each pack. A previously-existing library is read where it is, and nothing
   in the library is moved ([Libraries](docs/architecture/libraries.md)).
4. **The database** remembers what is in the libraries and what people added, such as
   tags and marks ([The database](docs/architecture/database.md)).
5. **The thumbnails** are drawn in the background, one library after the other
   ([Thumbnails and models](docs/architecture/thumbnails.md)).
6. **The web interface** shows the libraries, the packs and the running jobs in a
   browser ([The web interface](docs/architecture/web-interface.md)).
7. **The helper** opens a model in the slicer on a user's own computer. The helper is
   optional ([The helper and its computers](docs/architecture/helper.md)).
8. **The printers** tell the tool what they printed, and the tool joins the prints to
   the models ([Printers and prints](docs/architecture/printers.md)).

The whole tool runs in one process, with SQLite files and no other service
([Deployment](docs/architecture/deployment.md)).

## General rules

- **Data on the disk is the source of truth.** The database follows the folders. People
  also change a share with other programs, and the tool has to agree with what it finds.
- **Nothing is deleted before its content is safe.** A run deletes a download only after
  its content is in a library. A page that deletes something first shows what will be
  deleted.
- **Nothing is overwritten.** If two files or two packs would have the same name, each
  gets a name of its own.
- **A file is what its content says.** Extensions of downloaded files could be
  incorrect.
- **What cannot be read is not missing.** A share can be unavailable for a minute. The
  tool then says that it could not look, and draws no conclusion.
- **A user's decision beats what the tool worked out**, and no later reading changes the
  decision.
- **Each process can be quickly and safely interrupted.** Each step is recorded as it is
  done, and the next start goes on after the last recorded step.
- **The web interface must remain responsive even when dealing with very large
  libraries.** A library can hold a million files, so a page loads only the packs and
  models that the page shows.
- **The tool needs no internet access and sends nothing out.** The tool works inside a
  home or a workshop network.
- **Every automatic rule is tested before it becomes part of the tool.** The tool
  follows rules to decide what a pack is called, what is junk and what is a duplicate.
  Downloaded files and archives may break existing rules, so each new rule is first
  tested on whole libraries of downloaded files.

## The subjects

The code cites these sections by name, as `architecture.md, "Pack covers"`.

| Page | What it covers | Sections |
|---|---|---|
| [Deployment](docs/architecture/deployment.md) | The container, its folders and settings, and what the tool may do on a share. | [One process](docs/architecture/deployment.md#one-process) · [The Docker image](docs/architecture/deployment.md#the-docker-image) · [The Unraid template](docs/architecture/deployment.md#the-unraid-template) · [The folders](docs/architecture/deployment.md#the-folders) · [Where libraries are](docs/architecture/deployment.md#where-libraries-are) · [Read-only libraries](docs/architecture/deployment.md#read-only-libraries) · [Library permissions](docs/architecture/deployment.md#library-permissions) · [Runtime constraints](docs/architecture/deployment.md#runtime-constraints) · [Settings](docs/architecture/deployment.md#settings) · [Logging](docs/architecture/deployment.md#logging) · [Dependencies](docs/architecture/deployment.md#dependencies) |
| [Accounts and security](docs/architecture/accounts.md) | Who may do what, and what protects a login. | [Authentication is mandatory](docs/architecture/accounts.md#authentication-is-mandatory) · [Two kinds of accounts](docs/architecture/accounts.md#two-kinds-of-accounts) · [Passwords and sessions](docs/architecture/accounts.md#passwords-and-sessions) · [Forms](docs/architecture/accounts.md#forms) · [HTTP only](docs/architecture/accounts.md#http-only) · [Secrets in backups](docs/architecture/accounts.md#secrets-in-backups) |
| [Archive intake](docs/architecture/intake.md) | How the tool finds out what is in the download folder, and what a pack will be called. | [Intake units](docs/architecture/intake.md#intake-units) · [Is the download finished?](docs/architecture/intake.md#is-the-download-finished) · [Archive formats and volumes](docs/architecture/intake.md#archive-formats-and-volumes) · [Sets their files deny](docs/architecture/intake.md#sets-their-files-deny) · [Volume sets the filename does not announce](docs/architecture/intake.md#volume-sets-the-filename-does-not-announce) · [The archive programs](docs/architecture/intake.md#the-archive-programs) · [Pictures and videos](docs/architecture/intake.md#pictures-and-videos) · [Naming](docs/architecture/intake.md#naming) |
| [From download to pack](docs/architecture/pipeline.md) | What a run does with a download, and when it may delete it. | [The processing workflow](docs/architecture/pipeline.md#the-processing-workflow) · [Extraction, nested archives and compaction](docs/architecture/pipeline.md#extraction-nested-archives-and-compaction) · [Partial extraction](docs/architecture/pipeline.md#partial-extraction) · [Categorization](docs/architecture/pipeline.md#categorization) · [Pack sets](docs/architecture/pipeline.md#pack-sets) · [Free space guard](docs/architecture/pipeline.md#free-space-guard) · [Collision avoidance](docs/architecture/pipeline.md#collision-avoidance) · [Content signatures](docs/architecture/pipeline.md#content-signatures) · [Change journal and stopped runs](docs/architecture/pipeline.md#change-journal-and-stopped-runs) · [Source deletion](docs/architecture/pipeline.md#source-deletion) |
| [Libraries](docs/architecture/libraries.md) | How a library is added, kept up to date and forgotten. | [Importing a library](docs/architecture/libraries.md#importing-a-library) · [Paused, stopped and resumed](docs/architecture/libraries.md#paused-stopped-and-resumed) · [Who may use a library](docs/architecture/libraries.md#who-may-use-a-library) · [Keeping up with a library](docs/architecture/libraries.md#keeping-up-with-a-library) · [Forgetting a library](docs/architecture/libraries.md#forgetting-a-library) · [The Categories page](docs/architecture/libraries.md#the-categories-page) · [Moving packs to another library](docs/architecture/libraries.md#moving-packs-to-another-library) · [A library's statistics](docs/architecture/libraries.md#a-librarys-statistics) |
| [The database](docs/architecture/database.md) | What the tool remembers, and how the database follows the disk. | [Two files](docs/architecture/database.md#two-files) · [Schema and what writes to it](docs/architecture/database.md#schema-and-what-writes-to-it) · [Writing](docs/architecture/database.md#writing) · [Reconcile](docs/architecture/database.md#reconcile) · [Packs and folders moved by hand](docs/architecture/database.md#packs-and-folders-moved-by-hand) · [Missing packs](docs/architecture/database.md#missing-packs) · [A move the tool makes carries its row with it](docs/architecture/database.md#a-move-the-tool-makes-carries-its-row-with-it) · [What users added](docs/architecture/database.md#what-users-added) · [Backups](docs/architecture/database.md#backups) · [Appdata retention](docs/architecture/database.md#appdata-retention) |
| [Cleaning up a library](docs/architecture/cleaning-up.md) | Junk, copies, wrong names, and packs that belong together. | [A step looks, and then acts](docs/architecture/cleaning-up.md#a-step-looks-and-then-acts) · [Deleting](docs/architecture/cleaning-up.md#deleting) · [Archives inside the packs](docs/architecture/cleaning-up.md#archives-inside-the-packs) · [Extensions and dates](docs/architecture/cleaning-up.md#extensions-and-dates) · [Junk](docs/architecture/cleaning-up.md#junk) · [Duplicates](docs/architecture/cleaning-up.md#duplicates) · [Names and paths](docs/architecture/cleaning-up.md#names-and-paths) · [Merging several packs into one](docs/architecture/cleaning-up.md#merging-several-packs-into-one) · [Moving folders out of a pack](docs/architecture/cleaning-up.md#moving-folders-out-of-a-pack) |
| [Thumbnails and models](docs/architecture/thumbnails.md) | How a model becomes a picture, and what happens to a damaged model. | [What counts as a model](docs/architecture/thumbnails.md#what-counts-as-a-model) · [STL reading and thumbnails](docs/architecture/thumbnails.md#stl-reading-and-thumbnails) · [Other formats](docs/architecture/thumbnails.md#other-formats) · [The drawing pass](docs/architecture/thumbnails.md#the-drawing-pass) · [Where the pictures are](docs/architecture/thumbnails.md#where-the-pictures-are) · [Mislabeled files](docs/architecture/thumbnails.md#mislabeled-files) · [Corrupted files](docs/architecture/thumbnails.md#corrupted-files) · [Pack covers](docs/architecture/thumbnails.md#pack-covers) · [The 3D view](docs/architecture/thumbnails.md#the-3d-view) · [Which way is up](docs/architecture/thumbnails.md#which-way-is-up) |
| [A project's colors](docs/architecture/project-colors.md) | The colors of a slicer's project, and the filaments that match them. | [What a print uses](docs/architecture/project-colors.md#what-a-print-uses) · [When a file is read](docs/architecture/project-colors.md#when-a-file-is-read) · [Matching with the filaments](docs/architecture/project-colors.md#matching-with-the-filaments) · [The colors window](docs/architecture/project-colors.md#the-colors-window) · [Color templates](docs/architecture/project-colors.md#color-templates) · [Colors from a saved print](docs/architecture/project-colors.md#colors-from-a-saved-print) · [The 3D view in color](docs/architecture/project-colors.md#the-3d-view-in-color) |
| [Finding and marking packs](docs/architecture/packs.md) | The search, the pack list, and what people set on packs. | [Search](docs/architecture/packs.md#search) · [The index behind the search](docs/architecture/packs.md#the-index-behind-the-search) · [The pack list](docs/architecture/packs.md#the-pack-list) · [The pack page](docs/architecture/packs.md#the-pack-page) · [Documents and sliced files](docs/architecture/packs.md#documents-and-sliced-files) · [A selection](docs/architecture/packs.md#a-selection) · [Print technology, printed status, marks](docs/architecture/packs.md#print-technology-printed-status-marks) · [Tags](docs/architecture/packs.md#tags) · [Hidden packs and categories](docs/architecture/packs.md#hidden-packs-and-categories) · [Downloads](docs/architecture/packs.md#downloads) |
| [Printers and prints](docs/architecture/printers.md) | What was printed, and what a printer is doing. | [Reading a printer](docs/architecture/printers.md#reading-a-printer) · [Live status](docs/architecture/printers.md#live-status) · [Print runs](docs/architecture/printers.md#print-runs) · [Reading a history](docs/architecture/printers.md#reading-a-history) · [Linking a run to the library](docs/architecture/printers.md#linking-a-run-to-the-library) · [The print archive](docs/architecture/printers.md#the-print-archive) · [Linking a print to its models](docs/architecture/printers.md#linking-a-print-to-its-models) · [The Printers page](docs/architecture/printers.md#the-printers-page) · [A retired printer's prints](docs/architecture/printers.md#a-retired-printers-prints) |
| [Filaments and Spoolman](docs/architecture/filaments.md) | What the tool reads from Spoolman. | [Reading Spoolman](docs/architecture/filaments.md#reading-spoolman) · [Spoolman's address](docs/architecture/filaments.md#spoolmans-address) · [The heartbeat](docs/architecture/filaments.md#the-heartbeat) · [The tool's warnings](docs/architecture/filaments.md#the-tools-warnings) · [The Filaments page](docs/architecture/filaments.md#the-filaments-page) |
| [The helper and its computers](docs/architecture/helper.md) | The program that opens a model in a slicer on a user's own computer. | [Client computers and API keys](docs/architecture/helper.md#client-computers-and-api-keys) · [The helper relay](docs/architecture/helper.md#the-helper-relay) · [What the server sends](docs/architecture/helper.md#what-the-server-sends) · [The helper](docs/architecture/helper.md#the-helper) · [Before anything is opened](docs/architecture/helper.md#before-anything-is-opened) · [Finding slicers and folders](docs/architecture/helper.md#finding-slicers-and-folders) · [The tray menu](docs/architecture/helper.md#the-tray-menu) · [Updates](docs/architecture/helper.md#updates) · [The calls](docs/architecture/helper.md#the-calls) |
| [The web interface](docs/architecture/web-interface.md) | How the pages are built, how jobs run, and what a restart does. | [How a page is built](docs/architecture/web-interface.md#how-a-page-is-built) · [The routes](docs/architecture/web-interface.md#the-routes) · [What the server refuses](docs/architecture/web-interface.md#what-the-server-refuses) · [Jobs](docs/architecture/web-interface.md#jobs) · [Keeping a page current](docs/architecture/web-interface.md#keeping-a-page-current) · [Editing](docs/architecture/web-interface.md#editing) · [Stopping and restarting](docs/architecture/web-interface.md#stopping-and-restarting) · [Caching](docs/architecture/web-interface.md#caching) · [Help](docs/architecture/web-interface.md#help) · [Words, dates and colors](docs/architecture/web-interface.md#words-dates-and-colors) |
