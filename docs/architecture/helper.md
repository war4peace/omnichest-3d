# The helper and its computers

## Synopsis

The helper is an optional program on a user's own computer. The helper opens a model or a
sliced file directly from the network share, in the user's slicer, and a document in the
computer's default program. A web page cannot do the same: a browser neither starts a
program nor opens a file on a share. Nothing basic needs the
helper, and every model can be downloaded without the helper.

| Section | |
|---|---|
| [Client computers and API keys](#client-computers-and-api-keys) | How a computer is paired |
| [The helper relay](#the-helper-relay) | How a click in the browser reaches the computer |
| [What the server sends](#what-the-server-sends) | A path in pieces, and never a program |
| [The helper](#the-helper) | One program for three systems |
| [Before anything is opened](#before-anything-is-opened) | The checks on the user's computer |
| [Finding slicers and folders](#finding-slicers-and-folders) | What the helper looks for by itself |
| [The tray menu](#the-tray-menu) | Printers, tasks and warnings |
| [Updates](#updates) | Why the helper never replaces itself unasked |
| [The calls](#the-calls) | Every address the helper uses |
| [Where the code is](#where-the-code-is) | The modules and packages |

## Client computers and API keys

A computer is paired once, and then has a key of its own.

1. The helper asks the server for a code and shows the code: eight letters, without
   vowels, so that no word appears.
2. A signed-in user types the code on the **Computers** page.
3. The page shows which computer is asking, and from which address. The user confirms.
4. The helper, which asks every two seconds, receives its key. The server gives the key
   out exactly once.

The confirmation comes before the key, because the helper collects the key within
seconds and a later *undo* would be too late.

- **The key works only for the helper's own calls**, and never as a login to the pages.
  A login to the pages does not work for the helper's calls either.
- **The server stores only a hash of the key.** The key is long and random, so a plain
  hash protects it, and the server can look the key up by its hash.
- **Nothing secret stands in an address**, because the log records every address.
- **A code lives ten minutes, and 20 can be open at once** on the whole server. A wrong
  code costs three seconds, as a wrong password does. Anybody on the network can ask for
  20 codes, and so block the pairing for a while. The tool accepts that risk.
- **Revoking a computer works at once.** A computer's number is never used again, so a
  browser's choice of a revoked computer cannot point at another computer.

## The helper relay

The server cannot call the helper, so the helper calls the server. The helper asks for
work, and the server holds the question open for up to 25 seconds. A click in the
browser becomes a request, and the server answers the held question with that request at
once. The helper does the work and reports the result, and the page shows the result in
one line.

**The relay is kept in memory.** Everything in the relay matters for seconds, and a
click must not wait for the database while a run writes. A restart loses the open
requests, and the page then says to try again. A relay in memory works because the tool
is [one process](deployment.md#one-process).

**Which computer is meant** is decided in this order:

1. The computer that the user chose for this browser.
2. The one running helper that has the same address as the browser, if it belongs to the
   user's own account.
3. If neither rule names a computer, nothing is opened, and the page says why.

The address only chooses among the user's own computers. The address never allows or
forbids anything, because behind a proxy all computers have the same address. An admin
cannot open anything on another user's computer either.

**A request that nobody picked up expires after 15 seconds.** A computer that wakes up
later must not open a window that nobody waits for.

**The relay also carries news.** Each answer holds a mark of the running tasks and of
the [warnings](filaments.md#the-tools-warnings). When the mark changes, the held
question is answered at once, and the helper's menu is up to date within a second.

## What the server sends

**The server never names a program.** The server names a slicer by a short name that the
helper itself reported, and only a slicer that opens the model's format. The computer
decides which program belongs to the name.

**The server never says where a file is on the computer.** The server sends two things:
the path of the library on the server, which serves only as a name for the library, and
the path inside the library as a list of names. The helper puts the list after its own
folder for that library. Each computer can therefore reach the share in its own way, by
a drive letter or by an address.

The server checks four things before asking the helper: the file exists and can be read,
the file lies inside its pack, the pack lies inside its library, and the helper has a
folder for that library. Each refusal is a sentence that names what to do.

- **Several models are one request**, up to ten, and one start of the slicer. Some
  slicers empty their plate at every start. If one of the files cannot be opened, the
  helper opens no file, because a user could take a part of the models for all of them.
- **A corrupted model is not offered to a slicer.** Some slicers crash on a corrupted
  model, or stop the whole computer. The folder of a corrupted model can still be shown.
- **The kind of printer hides nothing.** A model made for resin can be printed with
  filament, and the user decides.
- **A sliced file is a request of its own** (`open_sliced`), because a sliced file is no
  model and has no number. The request holds the name, the format and the size of the
  file. The file is in a library or in a print folder, and the helper then needs a folder
  for that print folder. One sliced file is opened at a time.
- **The server offers a sliced file only to a helper that knows the request.** To a user
  with an older helper, the menu says that the helper cannot open the file yet.
- **A document is a request without a program** (`open_document`). The computer's own
  settings decide which program opens a `.pdf`, `.txt` or `.md` file, and the server learns
  only whether the document was opened.

## The helper

The helper is written in Go, in `helper/`. The helper is an icon in the tray, or in the
menu bar on a Mac, and runs as the signed-in user. An administrator's program would not
even see the user's network drives.

**What is decided is kept apart from what calls the system.** One package decides what
the menu says, which question is asked and what is refused. Three packages, for Windows,
Linux and the Mac, only call the system. All decisions are therefore tested on the
server, against a pretended desktop.

**The key goes only to the server that issued it.** If the user changes the server's
address, the helper asks whether the new address leads to the same server. For another
server, the helper revokes its key on the old server and pairs with the new server.
Redirects are refused. Windows seals the key for the user's account. On Linux and on a
Mac the key is **not encrypted**, but in a file that only the user can read, as SSH
keeps its keys: a keyring would ask for a password at every start or after every update.

| System | Settings and key | How the key is kept |
|---|---|---|
| Windows | `%LOCALAPPDATA%\OmniChest 3D Helper\` | Sealed with DPAPI for the user's account |
| Linux | `~/.config/omnichest3d-helper/` | Folder mode `0700`, file mode `0600` (`linuxdesk.Secrets`) |
| Mac | `~/Library/Application Support/OmniChest 3D Helper/` | Folder mode `0700`, file mode `0600` (`macdesk.Secrets`) |

**Every text from the server is cleaned before it is shown.** A control character in a
name could otherwise stop the program.

## Before anything is opened

The helper does not trust the server's request, and checks, in this order:

1. The slicer was found on this computer, or added by the user.
2. The slicer opens this format, and the file's ending says the same. Some slicers read
   other files as settings. `.gcode.3mf` is a format apart from `.3mf`, because a slicer
   that opens a project may refuse a sliced plate.
3. This computer has a folder for the library, or for the print folder of a sliced file.
4. Each name in the path is a plain name: no `..`, no slash, no device of Windows.
5. The path, as the system itself resolves it, still lies in the library's folder and is
   a file.
6. On Windows, the name survives the conversion for older programs. A few characters
   turn into quotation marks in the conversion, and a file's name could then add options
   to the command.
7. No more than ten programs were started within the last minute.

**For a document, the ending of the file takes the place of the first two checks.** The
system's default program for an ending can be anything, and opening a script or a program
would run the script or the program. The helper therefore opens only `.pdf`, `.txt` and `.md` files this way,
whatever the server asks. The helper reads the ending of the requested name and the ending of
the file that the path leads to, because a link may lead to a file of another kind. A document
is opened only from a library's folder, never from a print folder.

**No shell is ever used**, and a test fails if the source mentions one. A folder is
shown and a file is selected with calls that cannot run anything, even if a program was
put in their place after the check.

## Finding slicers and folders

**The slicers** are found where each system records its programs. A recipe holds what is
known of each slicer: its names, the formats it opens, and how it takes a file. An
option that a slicer does not know can keep it from starting, so an untested recipe has
no options. The user can add any other program. On Windows the program must be an
`.exe`, because a batch file reads its command line a second time.

- **A sliced format is in a recipe only if the slicer showed such a file on a test
  computer, or if its maker documents the format.** The slicers made from OrcaSlicer open
  different sliced files, so none is taken to open what OrcaSlicer opens.
- **A viewer is a part of its slicer's recipe.** PrusaSlicer's G-code Viewer is
  PrusaSlicer itself, started with an option. The viewer has a name and a check mark of its
  own in the menu, and is always the same installation as the slicer.
- **Most Mac programs receive the file from macOS**, as if the user had opened the file in
  Finder. CHITUBOX ignores a file from macOS and reads only the files on its command line
  (`Recipe.MacArgs`), so each **Open…** starts one more CHITUBOX. UVtools, too, reads
  only the files on its command line.
- **UVtools opens the library's own file, and can change the file.** UVtools rewrites some
  older resin files while opening them, without a question. A copy for UVtools would keep the
  library unchanged, but the user would then save changes in a copy that the library never
  sees. The manual warns of the change instead.
- **The pack page lists every format that UVtools lists.** `uvtoolsFormats` in `recipes.go` and
  `PRINT_FILE_EXTS` in `constants.py` name the formats, and a test compares the two lists.
- **A format that an older server refuses is reported apart.** A server before 0.2.3
  refuses a whole report with a format of two words, such as `gcode.3mf`, or with more than
  32 formats for one slicer. The helper puts such formats into `more_formats`, which an
  older server ignores.

**A library's folder is found by its content.** The server's own paths mean nothing on
another computer. The server names a few packs of a library, and the helper looks for
these packs on the network drives that are open. The user confirms the folder that was
found.

**A share that only the server names is not tried on Windows without a question**,
unless the computer already uses that host. Windows signs in to a share with the user's
password, and whoever answers in the share's place could collect that attempt. On Linux
and on a Mac the helper offers to open the share, and the desktop asks for the password
in its own window. The helper never sees a password.

The folders for the downloads and for print files are found by themselves, and only when
every named file is there.

## The tray menu

The menu shows the printers, the running tasks and the tool's warnings. **The server
writes nearly every line**, and the helper only arranges them. The words can then change
with the server, without a new helper on each computer.

- **Nothing in the menu stops or changes a task.** The helper's key does not allow
  stopping or changing a task, and the menu leads to the page that does.
- **The helper holds the addresses of three pages itself**: the pack list, the
  **Computers** page and the manual. The menu can open these pages before the helper
  is paired.
- **Small dots on the icon** say that a task runs, that a print runs, or that there is a
  warning. Each computer is told once about a failure.
- **A time of day is written by the helper**, in the computer's own clock. The server
  sends times in universal time.

## Updates

The server carries the helper for each system and offers it on the **Computers** page.
When the server has a newer helper, the page and the helper's menu say so.

**The helper never replaces itself unasked.** Over plain HTTP, any computer on the
network could pretend to be the server. On Windows and Linux, the user downloads the new
version and starts it. On a Mac, the helper fetches the new version after a question,
because a Mac repeats all its warnings for a program that a browser downloaded.

**A version is a number and the last change to that helper.** A change to the helper for
Linux does not make the helper for Windows look new. Each helper is built with a fixed
time, so two builds of the same source are the same bytes. The hash is on the page, and
the licenses of all code in the helper are one click away.

## The calls

The helper's calls begin with `/api/helper/v1`. The version in the address stays as long
as an older helper can still use the call. A new field may be added, because a helper
ignores what it does not know.

| Call | Needs | What it does |
|---|---|---|
| `GET /hello` | none | Says that this is an OmniChest 3D server |
| `POST /pairings` | none | Starts a pairing and returns the code |
| `POST /pairings/poll` | the pairing's code | Returns the key after the confirmation |
| `GET /whoami` | key | The account, the libraries and other folders with their shares, and the newest helper |
| `GET /download` | key | The helper for the caller's system |
| `GET /library/samples` | key | A few packs of a library, to recognize the library's folder by |
| `GET /downloads/samples` | an admin's key | A few files of the download folder, to recognize the folder by |
| `GET /prints/samples` | key | A few files of a folder with print files, to recognize the folder by |
| `GET /printers` | key | The printers and what they are doing |
| `GET /activity` | key | The running tasks and the warnings |
| `POST /wait` | key | Reports what the computer can do, and holds the question open |
| `POST /requests/{request_id}/result` | key | Reports how a request ended |
| `DELETE /computer` | key | Revokes the caller's own key |

The programs come from the Computers page:

| Address | Needs | What it is |
|---|---|---|
| `GET /computers/helper/OmniChest3D-Helper.exe` | login | The helper for Windows |
| `GET /computers/helper/OmniChest3D-Helper` | login | The helper for Linux |
| `GET /computers/helper/OmniChest3D-Helper-Mac.zip` | none | The helper for a Mac. A command in the Mac's terminal fetches the helper, and a terminal has no login |
| `GET /computers/helper/{windows,linux,darwin}/THIRD-PARTY-NOTICES.txt` | login | The licenses of the code in a helper |

## Where the code is

| Module | Holds |
|---|---|
| `webui/routes_helper_api.py` | The helper's calls |
| `webui/relay.py` | The requests in memory, and which computer is meant |
| `webui/routes_open.py`, `webui/routes_open_files.py` | The menus for models and for sliced files, and **Open** for documents |
| `webui/routes_computers.py` | The Computers page |
| `webui/client_folders.py`, `share_address.py` | What a folder is found by, and the address of its share |
| `webui/helper_dist.py`, `webui/helper_updates.py` | The helpers that the server offers |
| `library_db/users.py` | Computers, keys and pairings |
| `helper/internal/app` | The menu, the questions and how all parts work together |
| `helper/internal/opener` | The checks, and the start of a program |
| `helper/internal/slicers`, `helper/internal/library` | What is found on the computer |
| `helper/internal/winapi`, `helper/internal/linuxdesk`, `helper/internal/macdesk` | The three systems |
| `tools/fake_helper.py` | A pretended helper, for tests against a server |
