# Organizing packs

*Everyone can add and hide tags, and mark favorites. The rest of this page is for
admins only.*

## Categories and tags

- A **category** is the folder a pack is in. A pack has one category.
- A **tag** is a word you give a pack. A pack can have as many tags as you like,
  and a tag changes nothing on the disk.

Use the category for what a pack is, such as *Vases*, and tags for everything
else, such as *gift* or *vase mode*.

Everyone shares the same tags: a tag that you add to a pack is shown to everyone.
Removing a tag depends on the account:

- An admin can remove a tag from a pack, for everyone.
- A viewer can only hide a tag. The tag disappears from the pages and searches of
  that viewer, and stays for everyone else. To bring back a hidden tag, press
  **Show again** on the **Tags** page in the menu (☰).

A pack without a category is in `_UNSORTED`, which is where imported packs go if
you choose no category for them.

## Change several packs at once

![Three packs are selected, and the panel on the left shows what can be done with them](pictures/organizing-panel.webp)

Check the box on each pack in the list. The panel on the left acts on all of
them:

| Button | What it does |
|---|---|
| **★ Favorite** and **Unfavorite** | Sets or removes your favorite mark |
| **Tag…** | Adds or removes tags |
| **Pick covers…** | Shows the packs one after another, so you can choose a cover for each |
| **Change category…** | Moves the packs to another category, which can be new |
| **Move to library…** | Moves the packs to another library. The panel shows this button only if you have two or more libraries |
| **Change technology…** | Marks the packs as resin, FDM or neither. A model that has its own mark keeps it |
| **Rename…** | Shows the packs one after another, so you can type a new name for each |
| **Hide** and **Unhide** | Hides the packs from viewers, or shows them again |
| **Merge…** | Makes one pack of several |
| **Delete…** | Deletes the packs from the disk, after showing what goes |

When packs are moved, renamed or merged, they keep their tags, marks, covers,
thumbnails and prints.

## Rename a pack

Press **Rename** on the pack's page. The folder on the disk is renamed too. If
the category already has a pack of that name, the tool tells you so and changes
nothing.

### Tidy many names at once

Downloads often have names such as `Dragon_Vase-v2 (1)`. To tidy a whole library:

1. On the library's tab under **Admin / Libraries**, press **Rename packs…**.
2. Check [the rules](#the-naming-rules) you want. An example beside each rule shows
   what the rule changes by itself. The rename uses all checked rules together.
3. Press *… packs will be renamed* to see every new name. You can type another
   name for any pack.
4. Press **Rename … packs**.

The rules change only the names of packs. The names of the folders and files inside
a pack stay as they are.

The pack's page then shows its **Original name**. Press **Revert** beside the name
to give it back.

### The naming rules

The same rules name the packs that the tool makes from downloads. In the examples,
␣ stands for a space.

| Rule | Example | What to know |
|---|---|---|
| **Remove creator tags** | `Dragon Vase @modelshop` becomes `Dragon Vase` | Removes words that start with @, and other known advertising texts |
| **Remove export timestamps** | `Dragon Vase 20240305T102241Z` becomes `Dragon Vase` | Removes the date and time that some websites add to a download. A year or a date that somebody typed stays. |
| **Remove emoji** | `Dragon Vase 🐉` becomes `Dragon Vase` | Letters of every language stay |
| **Turn underscores and plus signs into spaces** | `Dragon_Vase+Tall` becomes `Dragon Vase Tall` | An underscore between two numbers becomes a hyphen, as in a scale or a date: `1_10` becomes `1-10`. Underscores at the start of a name stay, because they keep a folder at the top of the list. |
| **Smart hyphen adjustment** | `Dragon-vase-tall` becomes `Dragon vase tall` | Turns a hyphen between two words into a space. A hyphen with spaces around stays (`Maker - Vase`), and so does a hyphen between two numbers (`2023-05`). |
| **Remove doubled and trailing spaces** | `Dragon␣␣Vase␣` becomes `Dragon␣Vase` | Keeps a single space between words, and removes spaces at the start and at the end of a name |
| **Remove a zip, rar, 7z or .part1 left in a folder's name** | `Dragon Vase.zip` becomes `Dragon Vase` | Some programs unpack an archive into a folder with the full name of the archive. No archive is changed or deleted by this rule. |
| **Keep a title written twice once** | `Dragon Vase - Tall Dragon Vase` becomes `Dragon Vase - Tall` | Removes the second title from the name |
| **Remove a trailing stl or stls** | `Dragon Vase STL` becomes `Dragon Vase` | The `.stl` files inside the folder keep their names |
| **Remove a trailing (1), (2)…** | `Dragon Vase (1)` becomes `Dragon Vase` | Browsers add these numbers when a file is downloaded twice. If a folder with the shorter name exists, the folder keeps the number. |
| **Remove a trailing download id** | `Dragon Vase_8053859190` becomes `Dragon Vase` | Removes the 10-character code that some websites add at the end of a name. Shorter numbers, such as a scale or a version, stay. |
| **Write all-capitals names in ordinary capitals** | `DRAGON VASE` becomes `Dragon Vase` | Applies only when the whole name is in capitals |

## Merge packs

Some models come in several downloads, such as one for each size. To make them
one pack:

1. Select the packs and press **Merge…**.
2. Type a name, choose a category, and press **Continue**.
3. Check what will happen, then press the button to merge.

Each old pack becomes a folder in the new pack.

A merge cannot be undone in one step. To take the pack apart again, split it.

## Split a pack

Some downloads hold several models, each in its own folder. To make a pack of
each folder:

1. On the pack's page, check the folders, or press **Select all folders**.
2. Press **Move to category…** and choose a category. If the pack has tags, you
   can choose whether the new packs get them.
3. Press **Continue**, check what will happen, and press the button to move.

- A folder stays where it is if the category already has a pack of that name.
- If that pack already holds every file of the folder, the folder is a copy and
  is deleted. The pop-up says so first.
- A pack with nothing left in it is removed.

## Move packs to another library

If you have two or more libraries, you can move packs from one library to another:

1. Select the packs and press **Move to library…**. To move a single pack, you can
   also press **Move to library…** on the pack's page.
2. Choose the library. Each pack keeps its category, unless you choose a category
   for all the packs.
3. Check what will happen, then press **Move … packs**.

![The pop-up shows the library, a pack that needs another name, the free space, and where each pack goes](pictures/organizing-move.webp)

Each pack keeps its name, tags, marks, cover, thumbnails and prints. If something
prevents the move, the pop-up gives the reason:

| The reason | What to do |
|---|---|
| The other library already has a pack with the same name in the same category | Keep the new name that the pop-up proposes, type another name, or uncheck the pack to leave the pack where it is |
| Not enough free space | Free some space in the other library, or select fewer packs. The tool keeps 54 GB free in each library |
| The pack has no category | Choose a category for the packs. A pack in `_UNSORTED` moves only if you choose a category |
| A library is read-only, unavailable or still being added | Move the packs when the library can be written again |

### While packs move

The tool moves one pack at a time, and you can close the page. The packs leave the
lists when you press **Move … packs**. Each pack is listed again when the pack has
moved.

The task list in the top bar shows how far the move is. Press the name of the move
to open a page that lists the packs. If a pack was not moved, the page gives the
reason. The page has these buttons:

| Button | What it does |
|---|---|
| **Pause** | Cancels the copy of the current pack. The packs that are left wait until you press **Resume** |
| **Stop** | Cancels the copy of the current pack, and ends the move. Packs that have already moved stay in the other library. All other packs stay in their old library |
| **Remove** | Removes a move that has not started yet. The packs stay in their old library |

This table lists what else can happen during a move:

| The situation | What the tool does |
|---|---|
| You start another move | The new move waits in line |
| The tool restarts during a move | The move continues by itself. A paused move stays paused |
| The packs that are left no longer fit in the other library | The move pauses. After you free some space, press **Resume** |
| A file is damaged | The pack stays in its old library, and the page of the move names the file |

The old folder of a pack is deleted only after the whole pack is in the other
library.

### Move whole categories

On **Admin / Categories**, check one or more categories and press **Move to
library…**. The pop-up is the same as for selected packs, with these differences:

- If two or more libraries, besides the one you chose, have the categories, the pop-up
  shows a check box for each of these libraries. Uncheck a library to leave the packs
  of that library in place.
- A folder that the tool has not read yet moves too. The tool reads the folder first,
  and then moves the folder as a pack.
- An empty category folder is removed from the old library after the move. A category
  folder that still holds something stays.

## Rename, merge or move categories

**Admin / Categories** lists every category, with what it holds in each library.
Press a number to see the packs.

- **Rename…** gives the category another name, in every library that has it.
- **Merge…** makes one category of the ones you check. If two packs have the same
  name, both stay, and the one that moves gets its old category added to its
  name.
- **Move to library…** moves the categories you check to another library: see [Move
  whole categories](#move-whole-categories).

The pop-up shows what will move before anything does. **A merge of categories
cannot be undone.**

## Hide packs from viewers

**Hide** on **Admin / Categories** hides all packs of a category from viewers,
and every pack you add to the category later. **Hide** in the panel hides only
the selected packs. Admins still see hidden packs, marked *hidden*. Viewers do not
see the sliced files of a hidden pack on the **Prints** page either.

> Hiding works in the tool only. Anyone who can open the share can still open
> the files.

## Rename, merge and delete tags

The **Tags** page in the menu (☰) lists every tag.

- **Rename** changes a tag on every pack that has it.
- **Merge** turns a tag into another one, whose name you type. Use this when two
  tags mean the same.
- **Delete** removes a tag from every pack.

A viewer can rename a tag they made, as long as nobody else has used it.

---

Next page: [Cleaning up a library](cleaning-up.md)
