# Printers and prints

## Synopsis

The tool keeps two records of printing. **The print archive** holds what was sliced: one
row for each print file in the folders that it reads. **A printer's history** holds what
was run: one row for each time a printer started a file, as the printer tells it through
[Moonraker](https://moonraker.readthedocs.io). The tool joins the print files to the
runs, and the prints to the packs, which no slicer or printer program can do.

| Section | |
|---|---|
| [Reading a printer](#reading-a-printer) | What the tool may ask a printer for, and what it believes |
| [Live status](#live-status) | How many pages and helpers share one look at a printer |
| [Print runs](#print-runs) | One row for each time a file was run |
| [Reading a history](#reading-a-history) | When a printer's history is read, and why all of it |
| [Linking a run to the library](#linking-a-run-to-the-library) | From a run to its file |
| [The print archive](#the-print-archive) | Which print files are read, and what is taken from them |
| [Linking a print to its models](#linking-a-print-to-its-models) | From a print file to the packs on its plate |
| [The Printers page](#the-printers-page) | Cards, states, places, and changes to printers |
| [A retired printer's prints](#a-retired-printers-prints) | How the prints are deleted, or given to another printer |
| [Where the code is](#where-the-code-is) | The modules |

## Reading a printer

**The tool reads printers and never controls them.** Moonraker cannot grant a part of
its control: the request that sets a temperature also runs any other command. And one
plain `GET`, `/printer/emergency_stop`, stops the machine and leaves no line in the
request log. Four rules follow:

- One module, `moonraker.py`, talks to printers. The module holds the list of the four
  paths that the tool may read, and refuses any other path before it opens a connection.
- No page of the tool holds a link to a printer's address, because a browser may follow
  a link before anybody clicks the link. The helper can open a printer's own web page.
  The server sends the helper only the scheme, the host and the port, and the helper
  refuses anything longer.
- A redirect is an error, and proxy settings of the machine are ignored. A mistyped
  address therefore cannot send the printer's API key to another host.
- An answer has a time limit as a whole and a size limit, so a slow or broken printer
  never holds up the server.

**The oldest supported API is Moonraker's 1.2.1.** The tool asks a printer which
components it runs, and does not decide by a version number. A field that an older
version does not send counts as unknown, not as *no*.

**Klipper's state is read before anything about a print.** Moonraker keeps answering
while Klipper is shut down, and then reports an idle printer without a file. Without
asking Klipper first, the tool would show a stopped printer as a healthy printer.

**An address is saved without a test.** Printers are often off, and an address that does
not answer now may be right. The tool adds `http://` if the address does not begin with
it, and never invents a port. A page shows only whether an API key is set, never the key
itself. No backup and no export holds a key either, because anybody with the key can
stop the machine.

**The settings of the webcams are never read**, since Moonraker sends any password in
these settings in clear text.

## Live status

A look at a printer is two small requests: the server's state, and, if Klipper is ready,
five objects of the printer. A third request is made once for each print, for the
slicer's own estimates.

**All pages and helpers share one look.** An answer is used for 5 seconds. A printer
that gave no useful answer is left alone for 60 seconds, because each attempt costs a
timeout. So ten open pages ask a printer no more often than a single page does. The tool
asks up to 32 printers at the same time, and no printer waits for another. When nobody
looks, the tool asks nothing.

**The page never waits for the slowest printer.** The page is drawn from what the tool
already knows. One request then fetches all cards, waits up to a second, and repeats
every five seconds. A card whose printer has not answered yet keeps its last look for up
to two minutes.

**The time left** is reckoned as Mainsail and Home Assistant reckon it. The share done
is the average of two numbers: the slicer's progress, and the filament used against the
file's total. The time already printed, divided by the share done, gives the whole time.
A paused print has no time left.

**The live status is not stored.** Moonraker already keeps the curves of the
temperatures, and a table of temperatures would grow by about a million rows a week for
two printers.

**What the panel adds is the pack.** Other programs show only the name of the file on
the bed. The tool finds the print file, and names the packs on the plate. A viewer is
never told the name of a hidden pack.

## Print runs

`print_runs` holds a row for each run, and not a row for each file, because the same
file is often run many times, and mostly because something went wrong before. How often
a file was run and how often it succeeded are two questions.

- **A run is known by its printer, its job number and its start.** Every printer counts
  its jobs from zero, and a printer whose history was cleared counts from zero again.
- **The outcome is stored as the printer words it**, with no fixed list, since printers
  differ in the outcomes they know. The end may be missing.
- **Each run keeps what the printer recorded about the file**: the slicer, the estimates
  and the first temperatures. The file may be deleted later, and the tool then has no
  other source for these facts.
- **No run ever marks a model as printed.** *Completed* means that the file reached its
  last line. The part may still have failed. Only a user marks a model as printed.
- **A printer with prints cannot be deleted**, because the prints are the record of what
  the printer did. Such a printer can be retired: the tool no longer contacts a retired
  printer, and its prints stay.

## Reading a history

Nobody presses a button to read a history. The live status sees when a printer comes on
and when a print ends, and the history is read then. The history is also read when a
printer answers after nobody had looked for ten minutes, since a print may have come and
gone. After a restart of the server, every history is read once.

- **The whole history is read each time.** Moonraker can send only what began after a
  given moment, but such an answer leaves out the print that matters most: the print
  that was running at the last reading. Only what is new or changed is written.
- **The number of runs is checked.** Moonraker sends 50 runs by default, but counts all
  runs, so a reader that does not compare the two numbers would lose the rest without a
  sign.
- **Four histories are read at a time.** A history that cannot be read is tried again
  after ten minutes, and the printer's page tells an admin why.
- **A change to a printer waits for its reading**, up to five seconds, and is then
  refused with a sentence. So a printer never changes while the tool reads its history.

A printer whose live status is off is not looked at, so its history is not read either.
The command `omnichest3d print-runs` reads the history of such a printer.

## Linking a run to the library

Moonraker names a file by its path in the printer's own folder. The same file often lies
in the print archive under a longer path. The tool therefore looks for a print file
whose path ends in the printer's path, and then for a print file with the same file
name. Each step accepts exactly one candidate. If several files fit, the run stays
*ambiguous* and names no file, because a wrong link looks exactly like a right link.

Upper and lower case count, since users upload the very same file. A run without a file
stays as a row: the print happened, whether or not the file still exists.

Linking needs no printer. The tool links runs after each reading of a history and after
each reading of print files, for all printers, because a file that arrives today can
belong to a run of last year.

A print keeps two facts apart, the machine it was *sliced for* and the machine it *ran
on*. The two machines can differ, and the difference may be the reason that a print was
canceled.

## The print archive

The tool reads three kinds of print files: `.gcode`, Bambu's sliced `.gcode.3mf` and
Anycubic's `.pwmx`. From each print file, the tool takes what the file states: the
machine, the time, the layers, the material and its cost, and the picture. All three
kinds go into one table. `technology` says which are filament prints and which are resin
prints.

- **The folders** come from **Admin / Settings**. If Settings lists no folder, the tool
  reads the print files in the libraries, because many people keep a print file in its
  pack.
- **A folder that cannot be reached removes nothing.** An unmounted folder looks like an
  empty folder. Prints leave the list only after a scan that reached every folder, and
  only for the folders that it could list.
- **A run reads the print files of its new packs** when it ends, if they lie in a folder
  that the archive reads. Nobody needs to scan again.
- **A print file follows its pack.** Everything that moves or renames a pack changes the
  paths of its print files in the same transaction, and their links stay.
- **A file with odd numbers is not trusted.** Some resin files carry leftover memory
  where the weight should be. The weight is kept only if it fits the volume.
- **The page of a print offers the file as a download**, and sends the file to no
  printer.
- **A viewer finds no print from the folder of a hidden pack**: not in the list, in the
  counts, in the filters, on a page or as a download.
- **The scan never adds a printer.** An archive names machines that were sold, or that
  belong to someone else.

## Linking a print to its models

A `.gcode` file names the objects on its plate. A resin file names no objects, because
its models are already pictures of layers. The tool decides in this order:

1. The pack in whose folder the print file lies. Nothing is compared, so nothing can go
   wrong.
2. The only pack that holds a model file of that name.
3. Otherwise, no pack. The print's page offers the packs that hold a file of that name.
   An admin chooses a pack, or says that no pack is right.

A name like `Base.stl` can occur in a thousand packs, which is why only a single match
counts. An admin's choice is stored apart from what was found, and no later pass changes
the choice. The other links are made anew on each pass, since packs come and go.

If a pack is deleted, a trigger in the database turns its links into *unmatched*. The
code that deletes packs needs to know nothing about prints.

## The Printers page

One page serves all accounts, for one printer or for hundreds. An admin sees the
controls on the same page.

**Six states**, each with its own shape as well as its own color: *Ready*, *Printing*,
*Paused*, *Needs attention*, *Off* and *No live status*. One function,
`printer_view.state_of`, decides which. A printer that is off is a normal state. A
printer whose Klipper is starting counts as off, because there is nothing to attend to.
Only an admin is told why a printer has no live status.

**A place is an area and a rack.** The area is optional. The cards are grouped by area
and by rack, and a heading that would tell nothing apart is left out.

**The search works like the search on the Library page**, with the keys of a printer.
The filters write into the search box, so the box always says what is shown. The address
of the page holds the search and the order. The account holds the view and the grouping.

**An admin edits in place.** Each box saves itself and changes only its own column, so
two admins never undo each other's work. In the list, an admin can change the area, the
rack, the purpose, the brand, the model and the live status of several printers in one
transaction. The check marks stay in the browser tab, because the list is drawn again
every five seconds.

**A technology that Settings no longer offers stays** with the printers that have it.
The list of technologies is in the code and not in the database, so a new technology
needs no change to the tables.

A printer's number is never used again. A page left open on a deleted printer therefore
cannot change a printer that is added later.

## A retired printer's prints

An admin can delete the prints of a retired printer, or give the prints to another
printer of the same technology. The prints of a printer in use cannot be deleted: the
next reading of its history would bring the prints back.

- **Nothing goes that was not shown.** The pop-up names the prints and carries their
  number. If the number has changed by the time of the answer, nothing is deleted or
  moved.
- **Only the records go.** The print files stay.
- **A print given away remembers who printed it.** If that printer is used again, its
  history updates the print where the print is now, and adds no second print.

## Where the code is

| Module | Holds |
|---|---|
| `moonraker.py`, `http_deadline.py` | The connection to a printer, its paths and its time limits |
| `webui/printer_glance.py` | The shared looks, the time left, and what the helper's menu shows |
| `webui/printer_history.py` | When a history is read |
| `execution/print_runs.py` | Reading a history, and linking its runs |
| `execution/print_archive.py`, `print_folders.py` | The scan of the print files, and its folders |
| `rendering/gcode_metadata.py`, `rendering/gcode3mf_metadata.py`, `rendering/pwmx_metadata.py` | The three readers |
| `webui/print_file.py` | The file of a print, for *Download* and *Open folder* |
| `execution/print_links.py` | Linking a print to its models |
| `webui/printer_view.py`, `webui/printer_list.py`, `webui/printer_search.py` | States, places, the list and the search |
| `webui/routes_printers.py`, `webui/routes_admin_printers.py`, `webui/routes_prints.py` | The pages |
| `library_db/printers.py` | The tables' rows |
