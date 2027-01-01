# Finding and marking packs

## Synopsis

This page covers what the web interface does with the packs of a library: the search,
the pack list and the pack page, what people set on packs and models, hidden packs, and
downloads. Search and lists have to work for packs with tens of thousands of models, and
for libraries with hundreds of thousands of models.

| Section | |
|---|---|
| [Search](#search) | One box, and keys that narrow the search |
| [The index behind the search](#the-index-behind-the-search) | Why the index is fast, and when the search does without the index |
| [The pack list](#the-pack-list) | Filters, order, and coming back |
| [The pack page](#the-pack-page) | Models, folders and editing |
| [Documents and sliced files](#documents-and-sliced-files) | The files of a pack that are not models: listed, shown safely, downloaded |
| [A selection](#a-selection) | Acting on several packs or models |
| [Print technology, printed status, marks](#print-technology-printed-status-marks) | What people set |
| [Tags](#tags) | Shared words, and hiding one |
| [Hidden packs and categories](#hidden-packs-and-categories) | What viewers do not see |
| [Downloads](#downloads) | Files, and zips made on the way |
| [Where the code is](#where-the-code-is) | The modules |

## Search

**A plain word searches everything**: the names of packs, categories, tags and all files
in a pack. **A key narrows the search to one field**, such as `tag:` or `file:`. Someone
who types less finds more.

- **A term matches any part of a name.** `*` and `?` stand for letters in between, and
  do not tie the term to the start. Only `ext:`, `in:` and `library:` take a whole name.
- **`!` turns any term around**, and a term and its opposite always make up the whole
  library. Otherwise a pack could exist that no search finds.
- **A key that the tool does not know changes nothing**, and the page says that the key
  was not understood.
- **The box takes 500 characters and twelve words.** A longer search would let one
  request hold the database for seconds. The page names the words it left out.
- **The filters write into the box.** There is one description of what is shown, so a
  filter and the box cannot disagree.

The manual lists [every key](../manual/finding-packs.md).

## The index behind the search

A full-text index holds the paths of all models, in fragments of three letters. The
index serves the key `model:`. The index answers the same question as a plain search for a
part of a name, without reading every path.

- **A very common word is searched without the index.** The plain search stops at the
  first model of a pack that fits, and is faster if almost every pack has such a model.
  The tool asks the index how common the word is, and then chooses.
- **A word of one or two letters is searched without the index.** The index has no
  fragment for such a short word.
- **The names of all files have no full-text index.** A word without a key, `file:` and
  `ext:` read the list of files that the tool keeps for each pack, and stop at the first
  file of a pack that fits. Reading 948,000 names took about 0.1 seconds. A full-text index
  for so many names would make the database larger, and every refresh slower.
- **A page reads the names once.** The list, the number of packs and the counts of the
  filters share the result.
- **The index is left out of backups**, and built again when a backup is restored.

## The pack list

- **The list grows as the reader scrolls.** The mark that asks for more is also a link,
  for a browser without JavaScript.
- **Every order ends with the pack's number.** Without the number, packs with the same
  date or size could appear twice, or never.
- **The order is kept for the session, the layout for the account, and filters are not
  kept.** The title of the page leads back to the whole library, which would not work if
  the list remembered the filters.
- **Coming back to the list returns to the same place in the list.** The browser
  remembers the place, since only the browser knows how far a reader has scrolled.
- **The size of a pack is unknown until all its files have been read.** Until then the
  list shows no size, and never a size that is too small. The size is stored with the
  pack: adding it up for each page took longer than everything else.
- **A large picture is loaded after the pointer has rested on a thumbnail for one
  second.** Twenty-four originals at once would be tens of megabytes that nobody asked
  for.

## The pack page

- **Models come 200 at a time**, as packs do in the list. A pack with 40,000 models,
  drawn whole, stops a browser.
- **The folders are shown one level at a time**, each with the number of models below
  it.
- **A row shows its values, and its controls only while it is edited.**
- **The search on this page has no keys.** Within one pack there is nothing for a key to
  narrow.
- **An admin sees more on the same page**, and not on a page of their own.
- **Models, documents and sliced files are three tabs of one list.** A click on a tab
  swaps the list and the bar of the selection above the list. Nothing else on the page
  moves. The search and the folder hold for every tab, and each tab shows how many files
  the search and the folder leave. A pack without documents has no tab for documents, and a
  pack without sliced files has no tab for sliced files.

## Documents and sliced files

A document is a `.pdf`, `.txt` or `.md` file in the folder of a pack. In the library that
the tab was measured on, one pack in five holds documents, and most of these packs hold
fewer than ten. A sliced file is ready for a printer, such as a `.gcode` or `.ctb` file.

- **Documents and sliced files have no table of their own.** The content index lists every
  file of every pack, and the end of the name says what a file is. The formats of sliced
  files are `PRINT_FILE_EXTS` in `constants.py`.
- **A `.gcode.3mf` file is a sliced file, and no model.** Bambu Studio saves a sliced plate
  in the container of a `.3mf` file: G-code, pictures of the plate and settings. The place
  for the model is empty. `content_kinds.counted_ext` says what a file is counted as, for
  every list of models and of sliced files. A `.3mf` file with any other name is a model,
  also if the file carries G-code beside the model.
- **The server looks up the end of a name in the list of sliced formats**, and does not
  compare the name with each format in turn. For a pack of 31,000 files, counting the
  sliced files took 26 ms instead of 52 ms.
- **PDFs come first in the list.** Instructions are usually PDFs, and most text files are
  credits and licenses.
- **The address of a file holds a key made from the file's path.** A document or a sliced
  file has no number, because each reading of a pack writes the index anew. The server
  looks the key up among the files of the tab, so no path ever comes from the browser.
- **A document opens in two ways.** A click on the name shows the document in the browser, and
  **Open** hands the document to [the helper](helper.md#what-the-server-sends), for a user with
  a paired computer. Only **Open** leads to the library's own file, which the user's program
  can change.
- **The browser shows a PDF, in a tab of its own.** The tool sends the file as a PDF and
  forbids the browser to guess another type.
- **The tool shows a text in a pop-up.** A text file does not say how its letters are
  stored. The tool reads the marks at the start of the file, then tries UTF-8, then the
  Windows code page of western Europe. In a sample of 3,000 text files, 352 were not
  UTF-8, and nearly all of them were written on such a Windows computer.
- **A Markdown file is drawn without its HTML.** A stranger wrote the file, so its HTML
  is shown as text. Web addresses, struck text and check lists are drawn as GitHub draws
  them.
- **A Markdown file shows the pictures of its pack, and no others.** A picture on the
  internet becomes a link, because showing the picture would ask a server on the
  internet. The address of a shown picture holds the picture's number in the file. The
  server reads the place of the picture from the file, and the browser never sends a path.
- **`.html` files are not documents.** Such a page can run scripts under the tool's
  address, and most of the pages in packs load pictures from the internet.

## A selection

**The browser keeps the selection**, for each tab. The selection has to survive a filter
that takes the selected packs off the page, and the server does not see what a filter
takes off.

- **The selection is cleared only after the server has done the work.** Someone who
  turns back at a question keeps the selection, and packs that could not be moved stay
  selected.
- **Renaming and covers go pack by pack.** Each pack needs its own new name or its own
  cover.
- **Changing the category, merging and deleting change the disk.** All three take the
  library's lock. A change of category that fails in part ends on a page that names the
  packs that were not moved.
- **Packs that move to another library leave the selection at the press.** The packs are in
  no list until they have moved, and a selection of packs that nobody can see would
  confuse. [Moving packs to another library](libraries.md#moving-packs-to-another-library)
  explains the move.

## Print technology, printed status, marks

- **Print technology is detected for resin only.** Some files exist only for resin
  printers, and a file or folder with *supported* in its name is also meant for resin.
  No file says FDM as clearly, so a user sets FDM.
- **A user's choice is never changed by a reading**, even if the choice is *None*.
- **Printed is set by users.** A printer knows that a print ended, not if the part was
  good.
- **A favorite belongs to one account. The wishlist is shared**, so that one user can
  ask another for a print.
- **Marks stay when a pack moves or merges.** [What users
  added](database.md#what-users-added) has the rules.

## Tags

A pack has one category, which is its folder, and any number of tags, which are only in
the database.

- **Everyone may add a tag, and invent one.** The user who knows most about a pack is
  not always an admin.
- **Only an admin removes a tag for everyone.** A viewer who removes a tag hides it from
  themselves, on the page and in the search. No account can destroy the work of another,
  and a hidden tag can be brought back.
- **A viewer may rename a tag as long as nobody else uses it.** A viewer can thus
  correct a typing error.
- **A new name that exists already joins the two tags.**
- **Commas separate tags**, unless the whole text is a tag that exists.
- **Tags are managed on their own page.** On a pack, a click changes that pack alone.

## Hidden packs and categories

- **An admin hides a pack or a category from viewers.** The pages and the search then
  answer as if it did not exist. A refusal would tell the viewer that something is
  hidden.
- **A category is hidden by its name**, so that a pack that comes later is hidden too.
- **A pack that leaves a hidden category stays hidden**, with a mark of its own.
- **The sliced files of a hidden pack are hidden too.** The path of a sliced file names
  the pack. The history of a printer keeps such a print, under the name that the printer
  knows, without a link to the file.
- **Everything else treats a hidden pack like any other pack.** The tool reads, draws
  and cleans up hidden packs too.
- **Hiding is no protection.** The share shows the files to everyone who may open it,
  and the manual says so.

## Downloads

- **A zip is made while it is sent.** A pack can hold gigabytes, and a finished zip
  would fill the memory or the disk.
- **The zip is not compressed.** Compressing took longer than sending the bytes that
  compressing saved.
- **A reader who closes the browser ends the work.** The thread that writes the zip
  checks for a closed browser while waiting.
- **Up to 200 selected models go into one zip**, each in its folder, so that two files
  with one name do not meet.
- **No path leads out of a pack.** Every file is checked against the pack's folder after
  links are followed.

## Where the code is

| Module | Holds |
|---|---|
| `webui/search_query.py`, `webui/keyed_search.py` | The language of the search |
| `library_db/` | The queries, the index, marks, tags and hidden packs |
| `webui/routes_library.py`, `webui/routes_tags.py` | The pack list, the pack page and the Tags page |
| `webui/routes_admin_packs.py`, `webui/routes_admin_pack_files.py`, `webui/queue_walk.py` | What an admin does to packs |
| `library_db/file_kinds.py`, `webui/pack_file_tabs.py`, `webui/pack_documents.py`, `webui/routes_pack_files.py` | The documents and the sliced files of a pack |
| `webui/model_selection.py`, `webui/downloads.py` | Selected models, and zips |
| `webui/going.py` | What a pop-up shows before a deletion |
