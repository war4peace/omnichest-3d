# Finding packs

**OmniChest 3D** in the top bar opens the pack list, with the newest packs
first. The list grows as you scroll.

![The pack list, with the search box, the filters and a card for each pack](pictures/finding-packs.webp)

Rest the pointer on a thumbnail to display its large image. If the pack's cover is
a video, the video plays.

## Search

Type a word in the search box. The tool looks for the word in the names of
packs, categories, tags and files. The files are all files in a pack: models,
sliced files, documents, pictures and any other file. The names of the folders
inside a pack count too. A pack that was found by one of its tags shows the tag
on its card.

To look in one place only, put its key before the word:

| Type | To find |
|---|---|
| `name:dragon` | Packs with *dragon* in their name |
| `name:"dragon egg"` | The same, for words with a space between them |
| `tag:gift` | Packs with a tag that holds *gift* |
| `file:assembly` | Packs with any file that has *assembly* in its name |
| `model:base` | Packs with a model file that has *base* in its name |
| `ext:ctb` | Packs with a `.ctb` file. Type the whole extension: `ext:ct` does not find `.ctb` files. |
| `in:Vases` | Packs in the category *Vases* |
| `library:Miniatures` | Packs in the library *Miniatures* |
| `type:resin` | Packs for resin printing. Also `fdm`, `both` and `none`. |
| `status:successful` | Packs with a model printed successfully. Also `failed` and `none`. |
| `fav:yes` | Your favorites |
| `wish:yes` | Packs on the wishlist |
| `preview:no` | Packs without a picture |
| `hasmodels:no` | Packs without a model, such as a folder of photos |
| `corrupted:yes` | Packs with a damaged model file |
| `tagged:no` | Packs without a tag |
| `starts:M` | Packs whose name begins with M |

- Several terms must all fit: `type:resin fav:yes dragon`.
- An exclamation mark turns a term around: `!dragon` finds every pack
  without *dragon*, and `in:!Vases` every pack outside *Vases*.
- An asterisk stands for any characters: `spiral*vase` finds *Spiral Garden
  Vase*. A question mark stands for a single character.

`type:!resin` finds every pack that `type:resin` does not, so it also finds the
packs with no technology configured. A pack or a model marked *both* is found by
`type:resin` and by `type:fdm`.

## Filter

The lists and buttons under the search box do the same without typing. Press a
button to toggle a filter on or off. The search box shows every filter in use.

A letter in the row **A** to **Z** shows the packs that begin with that letter.
**#** shows the packs that begin with a digit or a sign.

## Change how the list looks

- **View**: **Grid** shows a card with a thumbnail for each pack. **List** shows a
  row for each pack, with its category, tags, size, technology and the day it was
  added. Your account remembers the view.
- **Sort**: by name, date added, category, number of models or size. Press the
  same button again to reverse the order.

## Favorites and the wishlist

- **☆** marks a favorite. Your favorites are yours alone.
- **+** puts a pack on the wishlist. Everyone who uses the tool shares one
  wishlist.

A mark that is set shows a **✓**. Single models can be marked too, on the pack's
page. The menu (☰) has a link to each list.

## Act on several packs

Check the box on each pack you want. The panel on the left counts the packs, and
its buttons act on all of them. The selection stays while you search, filter and
scroll, so you can gather packs from several searches. **Show** lists the
selected packs, and **Clear** empties the selection.

What an admin can do with a selection is on the page [Organizing
packs](organizing.md).

---

Next page: [A pack's page](pack-page.md)
