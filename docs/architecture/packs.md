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
| [A selection](#a-selection) | Acting on several packs or models |
| [Print technology, printed status, marks](#print-technology-printed-status-marks) | What people set |
| [Tags](#tags) | Shared words, and hiding one |
| [Hidden packs and categories](#hidden-packs-and-categories) | What viewers do not see |
| [Downloads](#downloads) | Files, and zips made on the way |
| [Where the code is](#where-the-code-is) | The modules |

## Search

**A plain word searches everything**: the names of packs, categories, tags and model
files. **A key narrows the search to one field**, such as `tag:` or `in:`. Someone who
types less finds more.

- **A term matches any part of a name.** `*` and `?` stand for letters in between, and
  do not tie the term to the start.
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
index answers the same question as a plain search for a part of a name, without reading
every path.

- **A very common word is searched without the index.** The plain search stops at the
  first model of a pack that fits, and is faster if almost every pack has such a model.
  The tool asks the index how common the word is, and then chooses.
- **A word of one or two letters does not search the model files.** The index has no
  fragment for such a short word.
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

## A selection

**The browser keeps the selection**, for each tab. The selection has to survive a filter
that takes the selected packs off the page, and the server does not see what a filter
takes off.

- **The selection is cleared only after the server has done the work.** Someone who
  turns back at a question keeps the selection, and packs that could not be moved stay
  selected.
- **Renaming and covers go pack by pack.** Each pack needs its own new name or its own
  cover.
- **Moving, merging and deleting change the disk.** All three take the library's lock,
  and a move that fails in part ends on a page that names what was not moved.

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
| `webui/model_selection.py`, `webui/downloads.py` | Selected models, and zips |
| `webui/going.py` | What a pop-up shows before a deletion |
