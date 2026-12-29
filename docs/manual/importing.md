# Importing downloads

*Admins only.* An import turns the files in your download folder into packs in a
library. An import has two steps, each with a tab on **Admin / Import**:

1. **Prepare** reads the download folder and lists what it found. Prepare
   changes nothing, so press it as often as you like.
2. **Run** unpacks the downloads, files each pack in its library and deletes
   the download.

> **A run cannot be undone.** Each download is deleted as soon as its pack is in
> the library. Read Prepare's list before you run.

## What can be imported

| In the download folder | Becomes |
|---|---|
| A `.zip`, `.rar` or `.7z` archive | One pack |
| A multi-volume archive, such as `.7z.001` or `.part1.rar` | One pack, once every volume is there |
| A folder of models | One pack |
| A model file in the root of the download folder | One pack |
| A picture or video named after a download | That pack's cover |

Any other file found in the root of the download folder, such as a document, is
not processed and remains untouched.

## Prepare

Press **Prepare**. When *Done.* appears, rest the pointer on the **(i)** for the
number of packs, their size and the number of downloads that need attention.
Click *Done.* itself to read the log.

The list has these sections, and leaves out the empty ones:

| Section | What the run does with it |
|---|---|
| **Still downloading or incomplete** | Nothing. Let the download finish, then press Prepare again. |
| **Already in library** | Deletes the download, after comparing every file with the pack that has it. **Delete now** does the same at once. |
| **Attention required** | Nothing, until you decide. See [below](#attention-required). |
| **Adding to packs already in the library** | Copies the new files into the pack you chose, then deletes the download. |
| **Holding no model** | Deletes the download, because its library is set to delete packs without a model. |
| **Pictures added to a pack** | Puts each picture in the pack you chose. |
| **Packs** and **Pack sets** | Makes these packs. |

## Change a pack before it is made

![The Packs section, with a name, a category and two tags typed in, and three downloads in one pack set](pictures/importing-packs.webp)

Some cells in the **Packs** section can be modified, and are saved when you leave
them. A modified cell is tinted. Your changes survive a restart of the tool.

- **Pack name**: the pack's folder. The tool proposes the download's name,
  cleaned up: `Spiral_Vase-by_Lumen+Forge-v2.zip` becomes *Spiral Vase by Lumen
  Forge v2*. The arrow (↺) brings the proposed name back.
- **Category**: the folder the pack is filed under. Pick a category or type a new
  name. A pack without a category goes to `_UNSORTED`.
- **Library**: shown when the tool has more than one library. The tool proposes
  the library that has the pack's category, or the default library if none or
  several have it. The default library is also proposed if the only library that
  has the category is read-only or unavailable. You can choose another library. If
  that library does not have the category, the run creates the category there.
- **Tech**: *Resin*, *FDM* or *None*. The tool proposes *Resin* when a file
  belongs to a resin slicer or has "supported" in its name.
- **Tags**: as many as you like. Type a tag, then press Enter or click outside the
  cell. To add several tags at once, type a comma between them.

A name that another pack in the same category already has is marked under its
cell, and the run skips that download.

## Make one pack from several downloads

A model often comes as several downloads: a bust, a supported version, a folder
of pictures. Type the same name in the **Pack set** cell of each, and the run
makes one pack with a folder for each download:

```
_UNSORTED/Moss Golem/
    Moss Golem Bust/
    Moss Golem Supported/
    Moss Golem.jpg
```

A picture in the set becomes the pack's cover. The set has a row of its own
under **Pack sets**, where you choose its category, tech and tags.

A set is made whole or not at all. While one of its downloads is still arriving
or needs attention, the set's row says *Held* and names the download it waits
for.

## Attention required

![Four downloads that need a decision: two pictures, a file the tool cannot use, and a download that shares a file with a pack](pictures/importing-attention.webp)

| Issue | What to do |
|---|---|
| **No matching download** | No download has the name of this picture or video. Choose the pack it belongs to, or press **Delete…**. |
| **Shares files with a pack** | The library has some of this download's files, but not all. Add the new files to that pack, or import the download as a pack of its own. |
| **Name already taken** | A pack in the library has this name and holds other models. Type another name. |
| **Same name as another download** | Two downloads on the list would make the same pack. Type another name for one. |
| **Missing volume** or **Part of a split archive** | A volume is missing. Download it, then press Prepare again. |
| **Volumes do not belong together** | Volumes of different archives have the same name. Give each archive's volumes a pack set of their own. |
| **Password-protected** | Unpack the archive yourself, put the folder in the download folder and delete the archive. |
| **Folder and archive differ** | A folder and an archive have the same name and hold different files. Keep the folder or the archive, and remove the other. |
| **Library cannot be written** | Choose another library, or make this library writable and press Prepare again. |
| **Not enough free space** | The description says how much space the download needs, and which folder is short of space. |
| **Document**, **Webpage** or **Unrecognized item** | The tool cannot use this file. The run ignores the file, which stays in the download folder. To delete the file, press **Delete…**. |

**Delete…** shows the file first and deletes it only when you confirm.

## Run

1. Wait until every download has finished. The tool recognizes an unfinished
   archive, but not a folder that is still being copied or a picture that has
   yet to arrive.
2. Open the **Run** tab, press **Run…**, then **Continue**.

The run makes one pack after another and shows its progress. One download that
fails does not stop the others. **Stop** ends the run after the download it is
working on, and the rest stay in the download folder.

A download that arrives after Prepare is left alone, and the report lists it under
*Not on Prepare's list*. Press Prepare again to import the new download.

When the run is done, its report says what became of every download. The new
packs are in the library at once, and their thumbnails follow.

If the server stops during a run, the next start cleans up: a pack that was only
half made is removed, and its download is still there for the next Prepare.

---

Next page: [Libraries](libraries.md)
